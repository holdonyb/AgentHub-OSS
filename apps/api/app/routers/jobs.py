from __future__ import annotations

from app.core.resource_access import (
    RESERVED_JOB_KINDS,
    TARGET_SESSION_REQUIRED_JOB_KINDS,
    WORKSPACE_ROOT_REQUIRED_JOB_KINDS,
    _path_parts,
    capture_job_authorization,
    filter_jobs_query,
    require_job_access,
)
from app.core.secrets import assert_secret_controls_authorized

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import load_only

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role
from app.core.file_job_retention import prune_expired_file_job_bodies
from app.core.job_recovery import recover_stale_running_jobs_for_space
from app.core.json import dumps_json
from app.core.session_state import set_session_status
from app.models import AgentPermission, AgentSession, Job, utcnow
from app.schemas import JobCreateIn, WorkspaceFileTargetIn, validate_relative_file_path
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


FILE_ROOT_ALLOWED_JOB_KINDS = frozenset({"file_list", "file_search", "file_upload"})


def _validate_file_job_payload_paths(kind: str, body: dict[str, object]) -> None:
    allow_root = kind in FILE_ROOT_ALLOWED_JOB_KINDS
    raw_path = body.get("path")
    if raw_path is None:
        if not allow_root:
            raise HTTPException(status_code=422, detail={"message": "File path is required", "code": "INVALID_FILE_PATH"})
    elif not isinstance(raw_path, str):
        raise HTTPException(status_code=422, detail={"message": "File path must be a string", "code": "INVALID_FILE_PATH"})
    else:
        normalized_raw = (raw_path.strip() or ".") if allow_root else raw_path
        try:
            validate_relative_file_path(normalized_raw, allow_root=allow_root)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc), "code": "INVALID_FILE_PATH"}) from exc

    if kind == "file_rename" or "new_path" in body:
        raw_new = body.get("new_path")
        if not isinstance(raw_new, str):
            raise HTTPException(status_code=422, detail={"message": "Destination file path is required", "code": "INVALID_FILE_PATH"})
        try:
            validate_relative_file_path(raw_new, allow_root=False)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc), "code": "INVALID_FILE_PATH"}) from exc


@router.post("/api/jobs")
def create_job(payload: JobCreateIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    if payload.kind in RESERVED_JOB_KINDS or "work_execution" in payload.payload:
        raise HTTPException(400, detail={"code": "WORK_EXECUTION_ENDPOINT_REQUIRED", "message": "Use the Work execution endpoint"})
    if payload.kind not in ALLOWED_JOB_KINDS:
        raise HTTPException(status_code=400, detail={"message": "Job kind is not allowed", "code": "JOB_KIND_NOT_ALLOWED"})

    top_root = payload.workspace_root.strip() if isinstance(payload.workspace_root, str) and payload.workspace_root.strip() else None
    raw_payload_root = payload.payload.get("workspace_root")
    payload_root = raw_payload_root.strip() if isinstance(raw_payload_root, str) and raw_payload_root.strip() else None
    if top_root and payload_root and _path_parts(top_root) != _path_parts(payload_root):
        raise HTTPException(status_code=400, detail={"message": "Job workspace_root does not match payload", "code": "WORKSPACE_ROOT_MISMATCH"})
    workspace_root = top_root or payload_root

    top_sid = payload.target_session_id.strip() if isinstance(payload.target_session_id, str) and payload.target_session_id.strip() else None
    raw_payload_sid = payload.payload.get("target_session_id") or payload.payload.get("session_id")
    payload_sid = raw_payload_sid.strip() if isinstance(raw_payload_sid, str) and raw_payload_sid.strip() else None
    if top_sid and payload_sid and top_sid != payload_sid:
        raise HTTPException(status_code=400, detail={"message": "Job target_session_id does not match payload", "code": "TARGET_SESSION_MISMATCH"})
    target_session_id = top_sid or payload_sid

    if payload.kind in {"file_transfer_prepare", "file_transfer_apply"}:
        raise HTTPException(status_code=400, detail={"message": "Create a managed file transfer through the workspace transfer endpoint", "code": "FILE_TRANSFER_ENDPOINT_REQUIRED"})
    if payload.kind in WORKSPACE_ROOT_REQUIRED_JOB_KINDS and not workspace_root:
        raise HTTPException(status_code=400, detail={"message": f"{payload.kind} requires workspace_root", "code": "WORKSPACE_ROOT_REQUIRED"})
    if payload.kind in TARGET_SESSION_REQUIRED_JOB_KINDS and not target_session_id:
        raise HTTPException(status_code=400, detail={"message": f"{payload.kind} requires target_session_id", "code": "TARGET_SESSION_REQUIRED"})
    if "source_session_id" in payload.payload and payload.payload.get("source_session_id") is not None:
        raw_source_sid = payload.payload.get("source_session_id")
        if not isinstance(raw_source_sid, str) or not raw_source_sid.strip() or raw_source_sid.strip() != target_session_id:
            raise HTTPException(
                status_code=400,
                detail={"message": "Job source_session_id does not match target_session_id", "code": "SOURCE_SESSION_MISMATCH"},
            )

    job_payload = dict(payload.payload)
    payload_controls = job_payload.get("controls") if isinstance(job_payload.get("controls"), dict) else None
    if target_session_id:
        from app.core.resource_access import require_session_access
        session_check_action = (
            "session.control"
            if payload.kind in {"session_interrupt", "session_terminate", "session_control", "session_fast_state_refresh", "session_fast_toggle"}
            else "session.input"
            if payload.kind in {"send_input", "session_input", "session_btw"}
            else "session.read"
        )
        target_session = require_session_access(db, actor, target_session_id, session_check_action)
        job_payload["session_role"] = target_session.session_role
        job_payload["subagent_role"] = target_session.subagent_role
        if target_session.session_role == "subagent":
            from app.routers.sessions import _assert_subagent_controls_ceiling, _reject_subagent_direct_mutation
            if payload.kind in {"session_input", "send_input", "session_fork", "session_btw"}:
                _reject_subagent_direct_mutation(target_session)
            _assert_subagent_controls_ceiling(payload_controls)
    assert_secret_controls_authorized(actor, payload_controls, job_kind=payload.kind, payload=job_payload)

    if payload.kind.startswith("file_"):
        if not payload.worker_id or not workspace_root:
            raise HTTPException(status_code=400, detail={"message": "File jobs require a worker and registered workspace root", "code": "WORKSPACE_TARGET_REQUIRED"})
        _, workspace_root = _require_workspace(db, actor, WorkspaceFileTargetIn(
            worker_id=payload.worker_id, workspace_root=workspace_root,
        ))
        _validate_file_job_payload_paths(payload.kind, job_payload)
    job = Job(
        space_id=actor.space_id,
        kind=payload.kind,
        target_session_id=target_session_id,
        worker_id=payload.worker_id,
        backend=payload.backend,
        workspace_root=workspace_root,
        namespace=payload.namespace,
        priority=payload.priority,
        payload_json=dumps_json(job_payload),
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
