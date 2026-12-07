from __future__ import annotations

from datetime import datetime, timedelta
from threading import Lock
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, undefer

from app.core.job_blobs import (
    has_job_blobs_schema,
    is_job_privacy_erased,
    resolve_job_bodies_batch,
    resolve_job_body,
)
from app.core.json import dumps_json, loads_json
from app.models import Job, utcnow


_BODY_PRUNED_COL_LOCK = Lock()
_BODY_PRUNED_COL_CACHE: WeakKeyDictionary[Engine, bool] = WeakKeyDictionary()


def _jobs_has_body_pruned_at(db: Session) -> bool:
    bind = db.get_bind()
    if bind is None:
        return True
    engine = bind.engine if isinstance(bind, Connection) else bind
    with _BODY_PRUNED_COL_LOCK:
        cached = _BODY_PRUNED_COL_CACHE.get(engine)
    if cached is True:
        return True
    try:
        conn = db.connection()
        if conn.dialect.name == "sqlite":
            cols = {str(r[1]) for r in conn.execute(text("PRAGMA table_info('jobs')")).all()}
        elif conn.dialect.name == "postgresql":
            cols = {
                str(r[0])
                for r in conn.execute(
                    text(
                        "SELECT att.attname FROM pg_attribute att "
                        "JOIN pg_class cls ON cls.oid = att.attrelid "
                        "JOIN pg_namespace ns ON ns.oid = cls.relnamespace "
                        "WHERE ns.nspname = current_schema() AND cls.relname = 'jobs' "
                        "AND att.attnum > 0 AND NOT att.attisdropped"
                    )
                ).all()
            }
        else:
            cols = {str(col["name"]) for col in inspect(bind).get_columns("jobs")}
        present = "body_pruned_at" in cols
    except Exception:
        present = False
    if present and isinstance(engine, Engine):
        with _BODY_PRUNED_COL_LOCK:
            _BODY_PRUNED_COL_CACHE[engine] = True
    return present


FILE_JOB_KINDS = {
    "file_create",
    "file_list",
    "file_search",
    "file_mkdir",
    "file_read",
    "file_rename",
    "file_upload",
    "file_write",
}
BODY_FIELDS = {"content", "data_base64", "text"}


def _strip_body(value: Any) -> tuple[dict[str, Any], bool]:
    if not isinstance(value, dict):
        return {}, False
    stripped = {}
    changed = False
    for key, item in value.items():
        if key in BODY_FIELDS:
            changed = True
            continue
        if isinstance(item, dict):
            item, nested_changed = _strip_body(item)
            changed = changed or nested_changed
        elif isinstance(item, list):
            entries = []
            for entry in item:
                if isinstance(entry, dict):
                    entry, nested_changed = _strip_body(entry)
                    changed = changed or nested_changed
                entries.append(entry)
            item = entries
        stripped[key] = item
    if changed:
        stripped["body_expired"] = True
    return stripped, changed


def _compute_exact_retention_scrub(
    raw_payload_json: str | None,
    raw_result_text: str | None,
    raw_error_text: str | None,
) -> tuple[str, str | None, str | None, bool]:
    """Character-for-character 48-combination scrub (`v2.20` Contract C3.2 lines 297–304)."""
    eff_payload = raw_payload_json if raw_payload_json is not None else "{}"
    payload, payload_changed = _strip_body(loads_json(eff_payload, {}))
    parsed_result = loads_json(raw_result_text, [])
    result, result_changed = _strip_body(parsed_result)
    unstructured_result = bool(raw_result_text) and not isinstance(parsed_result, dict)
    error_changed = bool(raw_error_text) and raw_error_text != "Workspace file operation failed"

    new_payload_json = dumps_json(payload) if payload_changed else eff_payload
    new_result_text = (
        None
        if unstructured_result
        else (dumps_json(result) if result_changed else raw_result_text)
    )
    new_error_text = "Workspace file operation failed" if error_changed else raw_error_text
    any_changed = bool(payload_changed or result_changed or unstructured_result or error_changed)
    return new_payload_json, new_result_text, new_error_text, any_changed


def prune_expired_file_job_bodies(
    db: Session,
    *,
    ttl_seconds: int,
    space_id: str | None = None,
    now: datetime | None = None,
    batch_limit: int | None = 500,
) -> int:
    if not _jobs_has_body_pruned_at(db):
        return 0
    conn = db.connection()
    if conn.dialect.name == "sqlite":
        qo = conn.execute(text("PRAGMA query_only")).first()
        if qo is not None and int(qo[0] or 0) == 1:
            return 0

    has_blobs = has_job_blobs_schema(db)
    scrub_time = now or utcnow()
    cutoff = scrub_time - timedelta(seconds=max(60, ttl_seconds))

    query = db.query(Job).options(undefer(Job.body_pruned_at))
    if has_blobs:
        query = query.options(
            undefer(Job.cold_mask),
            undefer(Job.body_version),
            undefer(Job.logical_revision),
        )
    query = query.filter(
        Job.kind.in_(FILE_JOB_KINDS),
        Job.body_pruned_at.is_(None),
        Job.completed_at.is_not(None),
        Job.completed_at < cutoff,
    )
    if space_id is not None:
        query = query.filter(Job.space_id == space_id)
    query = query.order_by(Job.completed_at.asc())
    if batch_limit is not None:
        query = query.limit(max(1, int(batch_limit)))

    candidates = query.all()
    if not candidates:
        return 0

    if not has_blobs:
        pruned_count = 0
        for job in candidates:
            if is_job_privacy_erased(db, job):
                continue
            new_p, new_r, new_e, any_changed = _compute_exact_retention_scrub(
                job.payload_json,
                job.result_text,
                job.error_text,
            )
            if new_p != job.payload_json:
                job.payload_json = new_p
            if new_r != job.result_text:
                job.result_text = new_r
            if new_e != job.error_text:
                job.error_text = new_e
            if any_changed:
                job.updated_at = scrub_time
            job.body_pruned_at = scrub_time
            pruned_count += 1
        return pruned_count

    hydrated = resolve_job_bodies_batch(db, candidates)
    is_sqlite = conn.dialect.name == "sqlite"
    pruned_count = 0

    for job in candidates:
        raw_p, raw_r, raw_e = hydrated.get(
            job.job_id,
            (job.payload_json, job.result_text, job.error_text),
        )
        for attempt in range(2):
            if attempt > 0:
                db.expire(job)
                refreshed = (
                    db.query(Job)
                    .options(
                        undefer(Job.body_pruned_at),
                        undefer(Job.cold_mask),
                        undefer(Job.body_version),
                        undefer(Job.logical_revision),
                    )
                    .filter(Job.id == job.id)
                    .one_or_none()
                )
                if refreshed is None or refreshed.body_pruned_at is not None:
                    break
                job = refreshed
                raw_p, raw_r, raw_e = resolve_job_body(db, job)

            if is_job_privacy_erased(db, job, raw_payload_json=raw_p):
                break

            expected_bv = int(job.__dict__.get("body_version") or 1)
            new_p, new_r, new_e, any_changed = _compute_exact_retention_scrub(
                raw_p,
                raw_r,
                raw_e,
            )

            if is_sqlite:
                upd_tail = (
                    ", updated_at = :scrub_time, logical_revision = logical_revision + 1 "
                    if any_changed
                    else " "
                )
                cas = conn.execute(
                    text(
                        "UPDATE jobs SET "
                        "payload_json = CAST(:np AS TEXT), "
                        "result_text = CASE WHEN :nr_null THEN NULL ELSE CAST(:nr AS TEXT) END, "
                        "error_text = CASE WHEN :ne_null THEN NULL ELSE CAST(:ne AS TEXT) END, "
                        "body_pruned_at = :scrub_time, "
                        "cold_mask = 0, "
                        "body_version = body_version + 1"
                        f"{upd_tail}"
                        "WHERE id = :id AND body_version = :bv AND body_pruned_at IS NULL"
                    ),
                    {
                        "np": new_p.encode("utf-8", "surrogatepass"),
                        "nr_null": 1 if new_r is None else 0,
                        "nr": b"" if new_r is None else new_r.encode("utf-8", "surrogatepass"),
                        "ne_null": 1 if new_e is None else 0,
                        "ne": b"" if new_e is None else new_e.encode("utf-8", "surrogatepass"),
                        "scrub_time": scrub_time,
                        "id": job.id,
                        "bv": expected_bv,
                    },
                )
            else:
                upd_tail = (
                    ", updated_at = :scrub_time, logical_revision = logical_revision + 1 "
                    if any_changed
                    else " "
                )
                cas = conn.execute(
                    text(
                        "UPDATE jobs SET "
                        "payload_json = :np, "
                        "result_text = :nr, "
                        "error_text = :ne, "
                        "body_pruned_at = :scrub_time, "
                        "cold_mask = 0, "
                        "body_version = body_version + 1"
                        f"{upd_tail}"
                        "WHERE id = :id AND body_version = :bv AND body_pruned_at IS NULL"
                    ),
                    {
                        "np": new_p,
                        "nr": new_r,
                        "ne": new_e,
                        "scrub_time": scrub_time,
                        "id": job.id,
                        "bv": expected_bv,
                    },
                )

            if cas.rowcount == 1:
                conn.execute(
                    text("DELETE FROM job_blobs WHERE job_id = :jid"),
                    {"jid": job.job_id},
                )
                db.expire(job)
                pruned_count += 1
                break

    return pruned_count
