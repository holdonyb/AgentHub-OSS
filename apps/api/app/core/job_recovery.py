from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect as sa_inspect, or_, text, update
from sqlalchemy.orm import Session, object_session

from app.core.audit import write_event
from app.core.config import get_settings
from app.core.job_blobs import (
    has_job_blobs_schema,
    is_job_privacy_erased,
    resolve_job_payload_json,
    update_job_bodies,
)
from app.core.json import loads_json
from app.core.session_state import set_session_status
from app.core.snapshot_job_retry import (
    RETRYABLE_SNAPSHOT_JOB_KINDS,
    SNAPSHOT_JOB_MAX_ATTEMPTS,
    schedule_snapshot_job_retry,
)
from app.models import AgentPermission, AgentSession, Job, Worker, utcnow
from app.task_lifecycle import project_task_job_lifecycle


def _job_updates_target_session(job: Job) -> bool:
    return job.kind == "session_input"


def _session_has_queued_job(db: Session, session_id: str, space_id: str | None) -> bool:
    return (
        db.query(Job.job_id)
        .filter(Job.space_id == space_id)
        .filter(Job.target_session_id == session_id)
        .filter(Job.status == "queued")
        .first()
        is not None
    )


def _session_has_pending_permission(db: Session, session_id: str, space_id: str | None) -> bool:
    return (
        db.query(AgentPermission.permission_id)
        .filter(AgentPermission.space_id == space_id)
        .filter(AgentPermission.session_id == session_id)
        .filter(AgentPermission.status == "pending")
        .first()
        is not None
    )


def _session_status_after_stale_job(db: Session, session: AgentSession) -> str:
    if _session_has_pending_permission(db, session.session_id, session.space_id):
        return "needs_reply"
    if _session_has_queued_job(db, session.session_id, session.space_id):
        return "queued"
    return "ready"


def job_stale_after_seconds(job: Job, db: Session | None = None) -> int:
    settings = get_settings()
    sess = db if db is not None else object_session(job)
    raw_payload = resolve_job_payload_json(sess, job) if sess is not None else job.payload_json
    payload = loads_json(raw_payload, {})
    timeout_value = payload.get("timeout_seconds") if isinstance(payload, dict) else None
    try:
        payload_timeout = int(timeout_value) if timeout_value is not None else settings.claimed_job_stale_seconds
    except (TypeError, ValueError):
        payload_timeout = settings.claimed_job_stale_seconds
    return max(settings.claimed_job_stale_seconds, payload_timeout + 60)


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _cas_guard_running_job_for_recovery(
    db: Session,
    job: Job,
    *,
    stale_cutoff: datetime | None = None,
) -> bool:
    if is_job_privacy_erased(db, job):
        return False
    if not sa_inspect(job).persistent or not job.id:
        return True
    expected_bv: int | None = None
    if has_job_blobs_schema(db):
        if "body_version" in job.__dict__:
            expected_bv = int(job.__dict__["body_version"] or 1)
        else:
            row = db.connection().execute(
                text("SELECT body_version FROM jobs WHERE id = :id"),
                {"id": job.id},
            ).first()
            if row is None:
                return False
            expected_bv = int(row[0] or 1)
            job.__dict__["body_version"] = expected_bv
    stmt = update(Job).where(
        Job.id == job.id,
        Job.status == "running",
        Job.claimed_at.is_not(None),
    )
    if expected_bv is not None:
        stmt = stmt.where(Job.body_version == expected_bv)
    if stale_cutoff is not None:
        cutoff_naive = _naive_utc(stale_cutoff)
        stmt = stmt.where(Job.claimed_at <= cutoff_naive)
        if job.kind == "workspace_prepare":
            stmt = stmt.where(or_(Job.updated_at.is_(None), Job.updated_at <= cutoff_naive))
    cas = db.execute(
        stmt.values(updated_at=Job.updated_at),
        execution_options={"synchronize_session": False},
    )
    if cas.rowcount != 1:
        db.expire(job)
        return False
    if is_job_privacy_erased(db, job):
        return False
    return True


def _recover_job_rows(db: Session, jobs: list[Job], *, worker_id_for_event: str) -> int:
    now = _naive_utc(utcnow())
    recovered = 0
    for job in jobs:
        if job.status != "running" or job.claimed_at is None:
            continue
        # Snapshot jobs are recovered only from heartbeat/orphan evidence. A long but
        # still active capture/apply must never run concurrently with a second claim.
        if job.kind in RETRYABLE_SNAPSHOT_JOB_KINDS:
            continue
        stale_after = job_stale_after_seconds(job, db=db)
        last_attested_at = (
            max(job.claimed_at, job.updated_at)
            if job.kind == "workspace_prepare" and job.updated_at is not None
            else job.claimed_at
        )
        if last_attested_at + timedelta(seconds=stale_after) > now:
            continue
        guard_now = _naive_utc(utcnow())
        stale_cutoff = guard_now - timedelta(seconds=stale_after)
        if not _cas_guard_running_job_for_recovery(db, job, stale_cutoff=stale_cutoff):
            continue
        error_text = f"Worker job timed out after {stale_after} seconds and was released to unblock queued input."
        retried, attempt = schedule_snapshot_job_retry(
            job, error_text=error_text, at=now, db=db
        )
        if retried:
            recovered += 1
            write_event(
                db,
                space_id=job.space_id,
                actor_type="system",
                actor_id="stale-job-recovery",
                source_type="job",
                source_id=job.job_id,
                event_type="job.retry_scheduled",
                level="warning",
                payload={
                    "worker_id": job.worker_id or worker_id_for_event,
                    "reason": "claimed_job_timeout",
                    "attempt": attempt,
                    "max_attempts": SNAPSHOT_JOB_MAX_ATTEMPTS,
                },
            )
            continue
        job.status = "failed"
        update_job_bodies(db, job, error_text=error_text)
        job.completed_at = now
        job.updated_at = now
        project_task_job_lifecycle(
            db,
            job,
            state="failed",
            at=now,
            detail_text=error_text,
            work_graph_enabled=get_settings().work_graph_canonical_projection_enabled,
            work_graph_shadow_enabled=get_settings().work_graph_shadow_projection_enabled,
        )
        recovered += 1
        if job.target_session_id and _job_updates_target_session(job):
            session = (
                db.query(AgentSession)
                .filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id)
                .one_or_none()
            )
            if session:
                set_session_status(
                    session,
                    _session_status_after_stale_job(db, session),
                    source="recovery",
                )
                session.updated_at = now
        write_event(
            db,
            space_id=job.space_id,
            actor_type="system",
            actor_id="stale-job-recovery",
            source_type="job",
            source_id=job.job_id,
            event_type="job.fail_stale",
            level="warning",
            payload={
                "worker_id": job.worker_id or worker_id_for_event,
                "job_id": job.job_id,
                "kind": job.kind,
                "reason": "claimed_job_timeout",
                "recovery_action": "failed_unblock_queued_input",
                "stale_after_seconds": stale_after,
            },
        )
    return recovered


def recover_orphaned_running_jobs(
    db: Session,
    worker_id: str,
    space_id: str | None,
    active_job_ids: list[str],
) -> int:
    settings = get_settings()
    active_ids = {str(job_id) for job_id in active_job_ids if str(job_id).strip()}
    now = utcnow()
    running_jobs = (
        db.query(Job)
        .filter(Job.space_id == space_id)
        .filter(Job.status == "running")
        .filter(Job.claimed_at.is_not(None))
        .filter(Job.worker_id == worker_id)
        .all()
    )
    recovered = 0
    for job in running_jobs:
        assert job.claimed_at is not None
        if job.job_id in active_ids:
            continue
        if job.claimed_at + timedelta(seconds=settings.orphaned_claimed_job_grace_seconds) > now:
            continue
        if not _cas_guard_running_job_for_recovery(db, job):
            continue
        error_text = (
            "Worker job orphaned after worker heartbeat no longer reported it as active; "
            "released to unblock queued input."
        )
        retried, attempt = schedule_snapshot_job_retry(
            job, error_text=error_text, at=now, db=db
        )
        if retried:
            recovered += 1
            write_event(
                db,
                space_id=job.space_id,
                actor_type="system",
                actor_id="orphaned-job-recovery",
                source_type="job",
                source_id=job.job_id,
                event_type="job.retry_scheduled",
                level="warning",
                payload={
                    "worker_id": worker_id,
                    "reason": "worker_restart_without_active_job",
                    "attempt": attempt,
                    "max_attempts": SNAPSHOT_JOB_MAX_ATTEMPTS,
                },
            )
            continue
        job.status = "failed"
        update_job_bodies(db, job, error_text=error_text)
        job.completed_at = now
        job.updated_at = now
        project_task_job_lifecycle(
            db,
            job,
            state="failed",
            at=now,
            detail_text=error_text,
            work_graph_enabled=get_settings().work_graph_canonical_projection_enabled,
            work_graph_shadow_enabled=get_settings().work_graph_shadow_projection_enabled,
        )
        recovered += 1
        if job.target_session_id and _job_updates_target_session(job):
            session = (
                db.query(AgentSession)
                .filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id)
                .one_or_none()
            )
            if session:
                set_session_status(
                    session,
                    _session_status_after_stale_job(db, session),
                    source="recovery",
                )
                session.updated_at = now
        write_event(
            db,
            space_id=job.space_id,
            actor_type="system",
            actor_id="orphaned-job-recovery",
            source_type="job",
            source_id=job.job_id,
            event_type="job.fail_orphaned",
            level="warning",
            payload={
                "worker_id": worker_id,
                "job_id": job.job_id,
                "kind": job.kind,
                "reason": "worker_restart_without_active_job",
                "recovery_action": "failed_unblock_queued_input",
                "grace_seconds": settings.orphaned_claimed_job_grace_seconds,
                "active_job_count": len(active_ids),
            },
        )
    return recovered


def touch_deferred_running_jobs(
    db: Session,
    worker_id: str,
    space_id: str | None,
    deferred_job_ids: list[str] | None,
) -> int:
    if not deferred_job_ids:
        return 0
    deferred_ids = {
        str(job_id).strip()
        for job_id in deferred_job_ids[:64]
        if isinstance(job_id, str) and str(job_id).strip()
    }
    if not deferred_ids:
        return 0
    now = _naive_utc(utcnow())
    jobs = (
        db.query(Job)
        .filter(Job.space_id == space_id)
        .filter(Job.worker_id == worker_id)
        .filter(Job.kind == "workspace_prepare")
        .filter(Job.status == "running")
        .filter(Job.claimed_at.is_not(None))
        .filter(Job.job_id.in_(sorted(deferred_ids)))
        .all()
    )
    has_blobs = has_job_blobs_schema(db)
    touched = 0
    for job in jobs:
        if is_job_privacy_erased(db, job):
            continue
        expected_bv: int | None = None
        if has_blobs and sa_inspect(job).persistent and job.id:
            if "body_version" in job.__dict__:
                expected_bv = int(job.__dict__["body_version"] or 1)
            else:
                bv_row = db.connection().execute(
                    text("SELECT body_version FROM jobs WHERE id = :id"),
                    {"id": job.id},
                ).first()
                if bv_row is None:
                    continue
                expected_bv = int(bv_row[0] or 1)
        stmt = update(Job).where(
            Job.id == job.id,
            Job.space_id == space_id,
            Job.worker_id == worker_id,
            Job.kind == "workspace_prepare",
            Job.status == "running",
            Job.claimed_at.is_not(None),
            or_(Job.updated_at.is_(None), Job.updated_at < now),
        )
        if expected_bv is not None:
            stmt = stmt.where(Job.body_version == expected_bv)
        res = db.execute(
            stmt.values(updated_at=now),
            execution_options={"synchronize_session": False},
        )
        db.expire(job)
        if res.rowcount == 1:
            touched += 1
    return touched


def recover_stale_running_jobs(db: Session, worker_id: str, space_id: str | None = None) -> int:
    worker_query = db.query(Worker).filter(Worker.worker_id == worker_id)
    if space_id is not None:
        worker_query = worker_query.filter(Worker.space_id == space_id)
    worker = worker_query.one_or_none()
    worker_space_id = space_id if space_id is not None else worker.space_id if worker is not None else None
    running_jobs = (
        db.query(Job)
        .filter(Job.space_id == worker_space_id)
        .filter(Job.status == "running")
        .filter(Job.claimed_at.is_not(None))
        .filter((Job.worker_id == worker_id) | (Job.worker_id.is_(None)))
        .all()
    )
    return _recover_job_rows(db, running_jobs, worker_id_for_event=worker_id)


def _recover_disconnected_worker_jobs(db: Session, worker: Worker, now: datetime) -> int:
    settings = get_settings()
    running_jobs = (
        db.query(Job)
        .filter(Job.space_id == worker.space_id)
        .filter(Job.status == "running")
        .filter(Job.claimed_at.is_not(None))
        .filter(Job.worker_id == worker.worker_id)
        .all()
    )
    recovered = 0
    for job in running_jobs:
        assert job.claimed_at is not None
        if job.claimed_at + timedelta(seconds=settings.orphaned_claimed_job_grace_seconds) > now:
            continue
        if not _cas_guard_running_job_for_recovery(db, job):
            continue
        error_text = (
            f"Worker heartbeat expired after {settings.heartbeat_offline_seconds} seconds; "
            "released to unblock queued input."
        )
        retried, attempt = schedule_snapshot_job_retry(
            job, error_text=error_text, at=now, db=db
        )
        if retried:
            recovered += 1
            write_event(
                db,
                space_id=job.space_id,
                actor_type="system",
                actor_id="worker-heartbeat-recovery",
                source_type="job",
                source_id=job.job_id,
                event_type="job.retry_scheduled",
                level="warning",
                payload={
                    "worker_id": worker.worker_id,
                    "reason": "worker_heartbeat_expired",
                    "attempt": attempt,
                    "max_attempts": SNAPSHOT_JOB_MAX_ATTEMPTS,
                },
            )
            continue
        job.status = "failed"
        update_job_bodies(db, job, error_text=error_text)
        job.completed_at = now
        job.updated_at = now
        project_task_job_lifecycle(
            db,
            job,
            state="failed",
            at=now,
            detail_text=error_text,
            work_graph_enabled=get_settings().work_graph_canonical_projection_enabled,
            work_graph_shadow_enabled=get_settings().work_graph_shadow_projection_enabled,
        )
        recovered += 1
        if job.target_session_id and _job_updates_target_session(job):
            session = (
                db.query(AgentSession)
                .filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id)
                .one_or_none()
            )
            if session:
                set_session_status(
                    session,
                    _session_status_after_stale_job(db, session),
                    source="recovery",
                )
                session.updated_at = now
        write_event(
            db,
            space_id=job.space_id,
            actor_type="system",
            actor_id="worker-heartbeat-recovery",
            source_type="job",
            source_id=job.job_id,
            event_type="job.fail_worker_offline",
            level="warning",
            payload={
                "worker_id": worker.worker_id,
                "job_id": job.job_id,
                "kind": job.kind,
                "reason": "worker_heartbeat_expired",
                "recovery_action": "failed_unblock_queued_input",
                "heartbeat_offline_seconds": settings.heartbeat_offline_seconds,
            },
        )
    return recovered


def recover_disconnected_workers_for_space(db: Session, space_id: str | None) -> int:
    settings = get_settings()
    now = utcnow()
    cutoff = now - timedelta(seconds=settings.heartbeat_offline_seconds)
    stale_workers = (
        db.query(Worker)
        .filter(Worker.space_id == space_id)
        .filter(Worker.status != "offline")
        .filter(Worker.last_heartbeat_at.is_not(None))
        .filter(Worker.last_heartbeat_at < cutoff)
        .all()
    )
    changed = 0
    for worker in stale_workers:
        worker.status = "offline"
        worker.updated_at = now
        changed += 1
        changed += _recover_disconnected_worker_jobs(db, worker, now)
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="system",
            actor_id="worker-heartbeat-recovery",
            source_type="worker",
            source_id=worker.worker_id,
            event_type="worker.offline_heartbeat_expired",
            level="warning",
            payload={
                "worker_id": worker.worker_id,
                "reason": "heartbeat_expired",
                "heartbeat_offline_seconds": settings.heartbeat_offline_seconds,
            },
        )
    return changed


def recover_stale_running_jobs_for_space(db: Session, space_id: str | None) -> int:
    recovered = recover_disconnected_workers_for_space(db, space_id)
    if recovered:
        # SessionLocal disables autoflush, so persist offline recovery before the stale-job query.
        db.flush()
    worker_ids = [
        row[0]
        for row in db.query(Worker.worker_id)
        .filter(Worker.space_id == space_id)
        .filter(Worker.worker_id.is_not(None))
        .all()
    ]
    query = (
        db.query(Job)
        .filter(Job.space_id == space_id)
        .filter(Job.status == "running")
        .filter(Job.claimed_at.is_not(None))
    )
    if worker_ids:
        query = query.filter((Job.worker_id.in_(worker_ids)) | (Job.worker_id.is_(None)))
    else:
        query = query.filter(Job.worker_id.is_(None))
    return recovered + _recover_job_rows(db, query.all(), worker_id_for_event="unassigned")


def recover_disconnected_workers_all_spaces(db: Session) -> int:
    settings = get_settings()
    now = utcnow()
    cutoff = now - timedelta(seconds=settings.heartbeat_offline_seconds)
    stale_workers = (
        db.query(Worker)
        .filter(Worker.status != "offline")
        .filter(Worker.last_heartbeat_at.is_not(None))
        .filter(Worker.last_heartbeat_at < cutoff)
        .all()
    )
    changed = 0
    for worker in stale_workers:
        worker.status = "offline"
        worker.updated_at = now
        changed += 1
        changed += _recover_disconnected_worker_jobs(db, worker, now)
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="system",
            actor_id="worker-heartbeat-recovery",
            source_type="worker",
            source_id=worker.worker_id,
            event_type="worker.offline_heartbeat_expired",
            level="warning",
            payload={
                "worker_id": worker.worker_id,
                "reason": "heartbeat_expired",
                "heartbeat_offline_seconds": settings.heartbeat_offline_seconds,
            },
        )
    return changed


def recover_stale_running_jobs_all_spaces(db: Session) -> int:
    recovered = recover_disconnected_workers_all_spaces(db)
    if recovered:
        db.flush()
    running_jobs = (
        db.query(Job)
        .filter(Job.status == "running")
        .filter(Job.claimed_at.is_not(None))
        .all()
    )
    return recovered + _recover_job_rows(db, running_jobs, worker_id_for_event="unassigned")
