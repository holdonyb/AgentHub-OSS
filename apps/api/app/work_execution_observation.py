"""Bounded Work Graph read model. Never return prompts, raw errors or authorization bodies."""
from __future__ import annotations

from sqlalchemy.orm import Session

from agenthub_protocol.verification import validate_report
from app.core.job_blobs import resolve_job_bodies_batch
from app.core.json import loads_json
from app.core.resource_access import visible_session_ids
from app.models import Job, ResourceAccessDelegation, WorkStepLease


def _failure(status, error):
    if status not in {"failed", "cancelled"}:
        return None
    message = str(error or "")[:4096].casefold()
    for category, markers in (
        ("verification_failed", ("work_verification_failed",)),
        ("workspace_changed", ("clean committed", "repository identity", "candidate or authority")),
        ("authorization_required", ("explicit local authorization", "grant revoked", "authorization revoked")),
        ("provider_busy", ("work_provider_at_capacity", "selected model is at capacity")),
        ("provider_quota", ("quota", "insufficient credits", "usage limit", "out of credits")),
        ("provider_rate_limit", ("rate limit", "rate_limit", "too many requests", "http 429")),
        ("provider_login", ("login required", "not logged in", "unauthorized", "authentication required",
                            "token expired", "please sign in", "http 401")),
        ("worker_incompatible", ("unsupported", "requires git", "containment", "not supported")),
        ("timeout", ("timed out", "timeout", "expired lease", "lease expired")),
        ("cancelled", ("cancelled", "canceled")),
    ):
        if any(marker in message for marker in markers):
            return category
    return status


def _report(payload, result_text):
    """Only fields revalidated against the contract may enter team-visible output."""
    spec = payload.get("verification")
    report = loads_json(result_text, {})
    if not isinstance(spec, dict) or not isinstance(report, dict):
        return None
    try:
        return validate_report({k: report[k] for k in ("candidate", "spec_sha256", "results")}, spec)
    except (KeyError, TypeError, ValueError):
        return None


def execution_observations(db: Session, actor, run, links) -> dict:
    if not run or not links:
        return {}
    space = actor.space_id
    visible = set(visible_session_ids(db, actor)) if any(link.session_id for link in links) else set()
    ids = [link.job_id for link in links if link.job_id]
    jobs = db.query(Job).filter(Job.space_id == space, Job.job_id.in_(ids)).all()
    bodies = resolve_job_bodies_batch(db, jobs)
    jobs_by_id = {job.job_id: job for job in jobs}
    grants = {
        row.resource_id: [
            {"kind": g["kind"], "action": g["action"], "version": g["version"]}
            for g in loads_json(row.context_json, {}).get("grants", [])
            if isinstance(g, dict) and {"kind", "action", "version"}.issubset(g)
        ]
        for row in db.query(ResourceAccessDelegation).filter(
            ResourceAccessDelegation.space_id == space, ResourceAccessDelegation.resource_type == "job",
            ResourceAccessDelegation.resource_id.in_(ids),
        )
    }
    leases = {(row.step_id, row.attempt_number): row for row in db.query(WorkStepLease).filter(
        WorkStepLease.space_id == space, WorkStepLease.run_id == run.run_id,
    )}
    observed = {}
    for link in links:
        job = jobs_by_id.get(link.job_id)
        lease = leases.get((link.step_id, link.attempt_number))
        record = {"session_id": link.session_id if link.session_id in visible else None}
        if lease:
            record.update(
                role=lease.role, profile_id=lease.profile_id, worker_id=lease.worker_id,
                lease_state=lease.state, lease_epoch=lease.lease_epoch, lease_version=lease.version,
                terminal_reason=lease.terminal_reason, expires_at=lease.expires_at,
            )
        if job and lease:
            payload_json, result, error = bodies[job.job_id]
            payload = loads_json(payload_json, {})
            payload = payload if isinstance(payload, dict) else {}
            controls = payload.get("controls")
            envelope = payload.get("work_execution")
            record.update(
                job_kind=job.kind, job_status=job.status, worker_id=job.worker_id,
                provider=job.backend if job.kind != "workspace_verify" else None,
                selected_model=controls.get("model") if isinstance(controls, dict) else None,
                authority_ceiling=envelope.get("authority_ceiling") if isinstance(envelope, dict) else None,
                grants=grants.get(job.job_id, []), failure_category=_failure(job.status, error),
                claimed_at=job.claimed_at, completed_at=job.completed_at,
                verification=_report(payload, result) if job.kind == "workspace_verify" else None,
            )
        observed[link.execution_link_id] = record
    return observed
