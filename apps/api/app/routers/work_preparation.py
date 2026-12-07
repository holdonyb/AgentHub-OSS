from fastapi import APIRouter, Depends, HTTPException, Request, Response
from hashlib import sha256
from datetime import timedelta
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from app.core.deps import Actor, DbSession, require_min_role
from app.core.job_blobs import resolve_job_bodies_batch
from app.core.json import dumps_json, loads_json
from app.core.work_capabilities import supports_strict_work
from app.models import AgentSession, Job, Worker, WorkspaceBinding, WorkMutationReceipt, utcnow
from app.routers.workspace_graph import _require_api
from app.work_preparation_service import (job_summary, prepare_workspace, project_for_preparation, session_runtime)

router = APIRouter(prefix="/api/work-graph/v2", tags=["work-preparation"])


class PreparationIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mutation_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=180)


@router.get("/projects/{project_id}/execution-environments")
def environments(project_id: str, request: Request, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    from app.core.resource_access import filter_sessions_query
    _require_api(request)
    response.headers["Cache-Control"] = "no-store"
    project_for_preparation(db, actor, project_id)
    sessions = filter_sessions_query(db, actor, db.query(AgentSession).filter(
        AgentSession.space_id == actor.space_id, AgentSession.archived_at.is_(None),
        AgentSession.backend.in_(["codex", "claude"]))).order_by(AgentSession.updated_at.desc()).limit(200).all()
    items = []
    for session in sessions:
        worker = db.query(Worker).filter_by(space_id=actor.space_id, worker_id=session.worker_id).one_or_none()
        runtime = session_runtime(db, actor.space_id, session)
        bindings = db.query(WorkspaceBinding).filter_by(space_id=actor.space_id, project_id=project_id,
            worker_id=session.worker_id, state="active").all()
        def normalized(value):
            value = value.replace("\\", "/").rstrip("/")
            return value.casefold() if worker and worker.os.lower().startswith("win") else value
        binding = next((item for item in bindings if normalized(item.workspace_root) == normalized(session.workspace_root)), None)
        reason = "worker_offline" if not worker or worker.status != "online" or not worker.last_heartbeat_at or worker.last_heartbeat_at < utcnow() - timedelta(seconds=request.app.state.settings.heartbeat_offline_seconds) else "worker_upgrade_required" if not supports_strict_work(worker, preparation=True) else "workspace_unbound" if not binding else "workspace_ambiguous" if len(bindings) != 1 else "runtime_unavailable" if not runtime else None
        items.append({"session_id": session.session_id, "title": session.display_title or session.title,
            "worker_id": session.worker_id, "worker_name": worker.machine_name if worker else "",
            "backend": session.backend, "workspace_root": session.workspace_root, "ready": reason is None,
            "reason": reason, "binding_id": binding.workspace_binding_id if binding else None,
            "runtime_id": runtime.runtime_id if runtime else None})
    jobs = db.query(Job).filter(Job.space_id == actor.space_id, Job.kind == "workspace_prepare",
        Job.created_by == actor.actor_id).order_by(Job.created_at.desc()).limit(200).all()
    resolved_bodies = resolve_job_bodies_batch(db, jobs)
    return {"schema": "work-graph.execution-environments.v1", "items": items,
        "pending_jobs": [
            job_summary(job, db=db)
            for job in jobs
            if loads_json(resolved_bodies.get(job.job_id, (job.payload_json or "{}", None, None))[0], {}).get("project_id") == project_id
        ]}


@router.post("/projects/{project_id}/execution-environments/prepare")
def prepare(project_id: str, payload: PreparationIn, request: Request, db: DbSession,
            actor: Actor = Depends(require_min_role("operator"))):
    _require_api(request, writes=True)
    settings = request.app.state.settings
    if not settings.runtime_fabric_enabled or not settings.orchestration_v1_writes_enabled:
        raise HTTPException(status_code=409, detail={"code": "WORK_EXECUTION_DISABLED", "message": "Enable Runtime Fabric and orchestration before preparing execution"})
    job = prepare_workspace(db, actor, project_id, payload.mutation_id, payload.session_id,
                            heartbeat_offline_seconds=settings.heartbeat_offline_seconds)
    db.commit()
    return {"schema": "work-graph.execution-preparation.v1", **job_summary(job, db=db)}


@router.get("/mutations/{mutation_id}/status")
def mutation_status(mutation_id: str, request: Request, response: Response, db: DbSession,
                    actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    if len(mutation_id) > 128:
        raise HTTPException(status_code=422, detail={"code": "MUTATION_ID_INVALID"})
    receipt = db.query(WorkMutationReceipt).filter_by(space_id=actor.space_id,
        mutation_id=mutation_id, actor_class="user", actor_id=actor.actor_id).first()
    job_id = "prep_" + sha256(dumps_json([actor.space_id, actor.actor_id, mutation_id]).encode()).hexdigest()[:55]
    preparation = db.query(Job.job_id).filter_by(space_id=actor.space_id, job_id=job_id,
        kind="workspace_prepare", created_by=actor.actor_id).first()
    return {"schema": "work-graph.mutation-status.v1", "mutation_id": mutation_id,
            "status": "abandoned" if receipt and receipt.operation == "abandon_mutation" else "committed" if receipt or preparation else "unconfirmed"}


@router.post("/mutations/{mutation_id}/abandon")
def abandon_mutation(mutation_id: str, request: Request, response: Response, db: DbSession,
                     actor: Actor = Depends(require_min_role("viewer"))):
    """Fence an uncertain request without replaying its private body or undoing work."""
    current = mutation_status(mutation_id, request, response, db, actor)
    if current["status"] != "unconfirmed":
        return current
    # All participating writes atomically insert this same unique Space/mutation
    # key. A late write either wins before this fence, or rolls back completely.
    body = dumps_json({"code": "MUTATION_ABANDONED"})
    db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=mutation_id,
        actor_class="user", actor_id=actor.actor_id, operation="abandon_mutation",
        request_sha256=sha256(mutation_id.encode()).hexdigest(), response_json=body,
        response_bytes=len(body.encode()), http_status=409, target_type="mutation",
        target_id=mutation_id, target_version=None))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        winner = mutation_status(mutation_id, request, response, db, actor)
        if winner["status"] == "unconfirmed":
            raise HTTPException(status_code=409, detail={"code": "MUTATION_ID_UNAVAILABLE"})
        return winner
    return {**current, "status": "abandoned"}
