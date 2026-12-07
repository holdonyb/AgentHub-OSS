from __future__ import annotations

from datetime import datetime

from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.orm import Session, object_session

from app.core.job_blobs import (
    has_job_blobs_schema,
    is_job_privacy_erased,
    resolve_job_payload_json,
    update_job_bodies,
)
from app.core.json import dumps_json, loads_json
from app.models import Job


RETRYABLE_SNAPSHOT_JOB_KINDS = frozenset(
    {"workspace_snapshot_prepare", "workspace_snapshot_apply"}
)
SNAPSHOT_JOB_MAX_ATTEMPTS = 5


def schedule_snapshot_job_retry(
    job: Job,
    *,
    error_text: str,
    at: datetime,
    db: Session | None = None,
) -> tuple[bool, int]:
    """Record an attempt and requeue an internal snapshot job when budget remains.
    Enforces CAS `body_version` and in-transaction privacy tombstone / deleted-turn checks.
    """
    if job.kind not in RETRYABLE_SNAPSHOT_JOB_KINDS:
        return False, 0

    sess = db if db is not None else object_session(job)
    if sess is None:
        payload = loads_json(job.payload_json, {})
        prior_attempts = payload.get("_snapshot_retry_attempt", 0)
        if type(prior_attempts) is not int or prior_attempts < 0:
            prior_attempts = 0
        attempt = prior_attempts + 1
        payload["_snapshot_retry_attempt"] = attempt
        job.payload_json = dumps_json(payload)
        job.error_text = error_text
        job.updated_at = at
        if attempt >= SNAPSHOT_JOB_MAX_ATTEMPTS:
            return False, attempt
        job.status = "queued"
        job.claimed_at = None
        job.completed_at = None
        return True, attempt

    state = sa_inspect(job)
    has_blobs = has_job_blobs_schema(sess)
    expected_bv: int | None = None
    if has_blobs and state.persistent and job.id:
        if "body_version" in job.__dict__:
            expected_bv = int(job.__dict__["body_version"] or 1)
        else:
            bv_row = sess.connection().execute(
                text("SELECT body_version FROM jobs WHERE id = :id"),
                {"id": job.id},
            ).first()
            if bv_row is None:
                return False, 0
            expected_bv = int(bv_row[0] or 1)
            job.__dict__["body_version"] = expected_bv

    raw_payload_json = resolve_job_payload_json(sess, job)
    if is_job_privacy_erased(sess, job, raw_payload_json=raw_payload_json):
        return False, 0

    if expected_bv is not None:
        # CAS lock/check ensuring `body_version` was not concurrently bumped by privacy deletion
        cas_chk = sess.connection().execute(
            text(
                "UPDATE jobs SET updated_at = updated_at "
                "WHERE id = :id AND body_version = :bv AND status = 'running'"
            ),
            {"id": job.id, "bv": expected_bv},
        )
        if cas_chk.rowcount != 1:
            sess.expire(job)
            return False, 0
        if is_job_privacy_erased(sess, job, raw_payload_json=raw_payload_json):
            return False, 0

    payload = loads_json(raw_payload_json, {})
    prior_attempts = payload.get("_snapshot_retry_attempt", 0)
    if type(prior_attempts) is not int or prior_attempts < 0:
        prior_attempts = 0
    attempt = prior_attempts + 1
    payload["_snapshot_retry_attempt"] = attempt

    update_job_bodies(
        sess,
        job,
        payload_json=dumps_json(payload),
        error_text=error_text,
    )
    job.updated_at = at
    if attempt >= SNAPSHOT_JOB_MAX_ATTEMPTS:
        return False, attempt
    job.status = "queued"
    job.claimed_at = None
    job.completed_at = None
    return True, attempt
