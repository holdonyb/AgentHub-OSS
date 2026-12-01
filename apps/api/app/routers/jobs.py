from __future__ import annotations

from app.core.resource_access import capture_job_authorization, filter_jobs_query, require_job_access, RESERVED_JOB_KINDS

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import load_only

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role
from app.core.file_job_retention import prune_expired_file_job_bodies
from app.core.job_recovery import recover_stale_running_jobs_for_space
from app.core.json import dumps_json
from app.core.session_state import set_session_status
from app.models import AgentPermission, AgentSession, Job, utcnow
from app.schemas import JobCreateIn, WorkspaceFileTargetIn
from app.routers.workspace_files import _require_workspace
from app.services import ALLOWED_JOB_KINDS, job_out, job_summary_out
from app.task_lifecycle import project_task_job_lifecycle

router = APIRouter()
JOB_LIST_LOAD_ONLY = (
    Job.space_id,
    Job.job_id,
    Job.kind,
    Job.target_session_id,
    Job.worker_id,
    Job.backend,
    Job.workspace_root,
    Job.namespace,
    Job.priority,
    Job.status,
    Job.payload_json,
    Job.created_by,
    Job.error_text,
    Job.created_at,
    Job.updated_at,
)


def _session_has_job_status(db: DbSession, session: AgentSession, status: str) -> bool:
    return (
        db.query(Job.job_id)
        .filter(Job.space_id == session.space_id)
        .filter(Job.target_session_id == session.session_id)
        .filter(Job.status == status)
        .first()
        is not None
    )


def _session_has_pending_permission(db: DbSession, session: AgentSession) -> bool:
    return (
        db.query(AgentPermission.permission_id)
        .filter(AgentPermission.space_id == session.space_id)
        .filter(AgentPermission.session_id == session.session_id)
        .filter(AgentPermission.status == "pending")
        .first()
        is not None
    )


def _session_status_after_job_cancel(db: DbSession, session: AgentSession) -> str:
    if _session_has_pending_permission(db, session):
        return "needs_reply"
    if _session_has_job_status(db, session, "running"):
        return "running"
    if _session_has_job_status(db, session, "queued"):
        return "queued"
    return "ready"


@router.post("/api/jobs")
def create_job(payload: JobCreateIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    if payload.kind in RESERVED_JOB_KINDS or "work_execution" in payload.payload:
        raise HTTPException(400, detail={"code": "WORK_EXECUTION_ENDPOINT_REQUIRED", "message": "Use the Work execution endpoint"})
    if payload.kind not in ALLOWED_JOB_KINDS:
        raise HTTPException(status_code=400, detail={"message": "Job kind is not allowed", "code": "JOB_KIND_NOT_ALLOWED"})
    workspace_root = payload.workspace_root
    if payload.kind in {"file_transfer_prepare", "file_transfer_apply"}:
        raise HTTPException(status_code=400, detail={"message": "Create a managed file transfer through the workspace transfer endpoint", "code": "FILE_TRANSFER_ENDPOINT_REQUIRED"})
    if payload.kind.startswith("file_"):
        if not payload.worker_id or not workspace_root:
            raise HTTPException(status_code=400, detail={"message": "File jobs require a worker and registered workspace root", "code": "WORKSPACE_TARGET_REQUIRED"})
        _, workspace_root = _require_workspace(db, actor, WorkspaceFileTargetIn(
            worker_id=payload.worker_id, workspace_root=workspace_root,
        ))
    job = Job(
        space_id=actor.space_id,
        kind=payload.kind,
        target_session_id=payload.target_session_id,
        worker_id=payload.worker_id,
        backend=payload.backend,
        workspace_root=workspace_root,
        namespace=payload.namespace,
        priority=payload.priority,
        payload_json=dumps_json(payload.payload),
        created_by=actor.actor_id,
    )
    db.add(job)
    db.flush()
    capture_job_authorization(db, job, actor)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="job.create",
        payload={"kind": job.kind},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.get("/api/jobs")
def list_jobs(
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
    limit: int = 120,
    session_id: str | None = None,
):
    if prune_expired_file_job_bodies(
        db,
        ttl_seconds=request.app.state.settings.legacy_file_job_body_ttl_seconds,
        space_id=actor.space_id,
    ):
        db.commit()
    if recover_stale_running_jobs_for_space(db, actor.space_id):
        db.commit()
    bounded_limit = max(1, min(limit, 500))
    jobs = (
        filter_jobs_query(
            db,
            actor,
            db.query(Job),
            target_session_id=session_id,
            limit=bounded_limit,
            order_by=(Job.created_at.desc(),),
        )
        .options(load_only(*JOB_LIST_LOAD_ONLY))
        .filter(Job.space_id == actor.space_id)
        .order_by(Job.created_at.desc())
        .limit(bounded_limit)
        .all()
    )
    return {"items": [job_summary_out(job) for job in jobs]}


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str, request: Request, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    if prune_expired_file_job_bodies(
        db,
        ttl_seconds=request.app.state.settings.legacy_file_job_body_ttl_seconds,
        space_id=actor.space_id,
    ):
        db.commit()
    job = db.query(Job).filter(Job.space_id == actor.space_id, Job.job_id == job_id).one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail={"message": "Job not found", "code": "JOB_NOT_FOUND"})
    require_job_access(db, actor, job)
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    job = db.query(Job).filter(Job.space_id == actor.space_id, Job.job_id == job_id).one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail={"message": "Job not found", "code": "JOB_NOT_FOUND"})
    require_job_access(db, actor, job, write=True)
    if job.status not in {"queued", "running"}:
        raise HTTPException(status_code=409, detail={"message": "Job cannot be cancelled", "code": "JOB_STATE_INVALID"})
    now = utcnow()
    job.status = "cancelled"
    job.error_text = f"Cancelled by {actor.actor_id}"
    job.completed_at = now
    job.updated_at = now
    project_task_job_lifecycle(
        db,
        job,
        state="cancelled",
        at=now,
        detail_text=job.error_text or "",
        work_graph_enabled=request.app.state.settings.work_graph_canonical_projection_enabled,
        work_graph_shadow_enabled=request.app.state.settings.work_graph_shadow_projection_enabled,
    )
    db.flush()
    if job.kind == "session_input" and job.target_session_id:
        session = (
            db.query(AgentSession)
            .filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id)
            .one_or_none()
        )
        if session:
            set_session_status(
                session,
                _session_status_after_job_cancel(db, session),
                source="job",
            )
            session.updated_at = now
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="job.cancel",
        payload={"kind": job.kind, "session_id": job.target_session_id},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}
