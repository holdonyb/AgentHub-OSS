from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.json import dumps_json, loads_json
from app.models import Job, utcnow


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
BODY_FIELDS = {"data_base64", "text"}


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
) -> int:
    cutoff = (now or utcnow()) - timedelta(seconds=max(60, ttl_seconds))
    query = db.query(Job).filter(
        Job.kind.in_(FILE_JOB_KINDS),
        Job.completed_at.is_not(None),
        Job.completed_at < cutoff,
    )
    if space_id is not None:
        query = query.filter(Job.space_id == space_id)

    changed_count = 0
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
            job.updated_at = now or utcnow()
            changed_count += 1
    return changed_count
