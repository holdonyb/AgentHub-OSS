from __future__ import annotations

from datetime import datetime

from app.core.json import dumps_json, loads_json
from app.models import Job


RETRYABLE_SNAPSHOT_JOB_KINDS = frozenset(
    {"workspace_snapshot_prepare", "workspace_snapshot_apply"}
)
SNAPSHOT_JOB_MAX_ATTEMPTS = 5


def schedule_snapshot_job_retry(
    job: Job, *, error_text: str, at: datetime
) -> tuple[bool, int]:
    """Record an attempt and requeue an internal snapshot job when budget remains."""
    if job.kind not in RETRYABLE_SNAPSHOT_JOB_KINDS:
        return False, 0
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
