from __future__ import annotations

from datetime import datetime, timedelta
from threading import Lock
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import inspect
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, undefer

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
    if cached is not None:
        return cached
    try:
        cols = {str(col["name"]) for col in inspect(bind).get_columns("jobs")}
        present = "body_pruned_at" in cols
    except Exception:
        present = False
    if isinstance(engine, Engine):
        with _BODY_PRUNED_COL_LOCK:
            _BODY_PRUNED_COL_CACHE[engine] = present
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
    scrub_time = now or utcnow()
    cutoff = scrub_time - timedelta(seconds=max(60, ttl_seconds))
    query = (
        db.query(Job)
        .options(undefer(Job.body_pruned_at))
        .filter(
            Job.kind.in_(FILE_JOB_KINDS),
            Job.body_pruned_at.is_(None),
            Job.completed_at.is_not(None),
            Job.completed_at < cutoff,
        )
    )
    if space_id is not None:
        query = query.filter(Job.space_id == space_id)
    query = query.order_by(Job.completed_at.asc())
    if batch_limit is not None:
        query = query.limit(max(1, int(batch_limit)))

    pruned_count = 0
    for job in query.all():
        payload, payload_changed = _strip_body(loads_json(job.payload_json, {}))
        parsed_result = loads_json(job.result_text, [])
        result, result_changed = _strip_body(parsed_result)
        unstructured_result = bool(job.result_text) and not isinstance(parsed_result, dict)
        error_changed = bool(job.error_text) and job.error_text != "Workspace file operation failed"
        if payload_changed:
            job.payload_json = dumps_json(payload)
        if unstructured_result:
            job.result_text = None
        elif result_changed:
            job.result_text = dumps_json(result)
        if error_changed:
            job.error_text = "Workspace file operation failed"
        if payload_changed or result_changed or unstructured_result or error_changed:
            job.updated_at = scrub_time
        job.body_pruned_at = scrub_time
        pruned_count += 1
    return pruned_count
