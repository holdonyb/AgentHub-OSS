"""Observed progress: claiming, execution, delivery and acceptance are distinct."""
from datetime import timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, select, update

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role, require_worker
from app.core.job_blobs import resolve_job_payload_json, resolve_job_result_text
from app.core.json import loads_json
from app.core.resource_access import require_job_access, revalidate_job_authorization
from app.models import AgentPermission, Event, Job, Worker, utcnow

router = APIRouter(tags=["command-receipts"])
DELIVERY_PREFIXES = ("已送达 Claude 交互会话，等待 transcript 同步", "已送达后端 CLI，等待 transcript 同步")


def timestamp(value):
    return value.isoformat(timespec="microseconds") + "Z" if value else None


def _events(db, job):
    return db.scalars(select(Event).where(Event.space_id == job.space_id, Event.source_type == "job",
        Event.source_id == job.job_id, Event.event_type == "job.progress").order_by(Event.created_at)).all()


def receipt(db, job, *, offline_seconds=180):
    worker = db.scalar(select(Worker).where(Worker.space_id == job.space_id, Worker.worker_id == job.worker_id))
    online = bool(worker and worker.status == "online" and worker.last_heartbeat_at
                  and worker.last_heartbeat_at >= utcnow() - timedelta(seconds=offline_seconds))
    attempt = timestamp(job.claimed_at)
    observed = [(event, loads_json(event.payload_json, {})) for event in _events(db, job)]
    observed = [(event, data) for event, data in observed if data.get("attempt") == attempt]
    milestones = [{"stage": "received", "at": timestamp(job.created_at)}]
    if job.claimed_at:
        milestones.append({"stage": "claimed", "at": attempt})
    milestones.extend({"stage": data["stage"], "at": timestamp(event.created_at)} for event, data in observed)
    stage = observed[-1][1]["stage"] if observed else "claimed" if job.claimed_at else "queued"
    reason = None
    if job.status == "queued":
        stage = "queued"
        payload = loads_json(resolve_job_payload_json(db, job), {})
        reason = "worker_offline" if not online else "session_busy" if payload.get("defer_until_session_ready") else "worker_queue"
    elif job.status == "running":
        waiting = job.target_session_id and db.scalar(select(AgentPermission.permission_id).where(
            AgentPermission.space_id == job.space_id, AgentPermission.session_id == job.target_session_id,
            AgentPermission.status == "pending", AgentPermission.created_at >= (job.claimed_at or job.created_at)).limit(1))
        if waiting:
            stage, reason = "awaiting_input", "permission_required"
        elif not online:
            reason = "worker_disconnected"
    elif job.status == "succeeded":
        full_result = resolve_job_result_text(db, job) or ""
        stage = "delivered" if job.kind == "session_input" and (not full_result.strip()
            or full_result.startswith(DELIVERY_PREFIXES)) else "result_received"
    elif job.status in {"failed", "cancelled", "canceled"}:
        stage = "cancelled" if job.status != "failed" else "failed"
    if job.completed_at:
        milestones.append({"stage": stage, "at": timestamp(job.completed_at)})
    return {"job_id": job.job_id, "stage": stage, "reason": reason, "status": job.status,
        "worker_id": job.worker_id, "worker_name": worker.machine_name if worker else job.worker_id,
        "worker_online": online, "backend": job.backend, "milestones": milestones,
        "last_observed_at": milestones[-1]["at"], "worker_last_seen_at": timestamp(worker.last_heartbeat_at) if worker else None,
        "completion_verified": False}


class ProgressIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    worker_id: str = Field(min_length=1, max_length=160)
    attempt: str = Field(min_length=1, max_length=64)
    stage: Literal["executing", "returning_result"]


@router.get("/api/internal/jobs/{job_id}/assistant-lease")
@router.get("/api/worker/jobs/{job_id}/assistant-lease")
def assistant_lease(job_id: str, attempt: str, response: Response, db: DbSession, actor: Actor = Depends(require_worker)):
    response.headers["Cache-Control"] = "no-store"
    job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == job_id,
        Job.worker_id == actor.actor_id, Job.kind == "assistant_inference", Job.status == "running"))
    if job is None:
        raise HTTPException(404, detail={"code": "JOB_NOT_FOUND"})
    if timestamp(job.claimed_at) != attempt:
        raise HTTPException(409, detail={"code": "JOB_ATTEMPT_STALE"})
    revalidate_job_authorization(db, job)
    return {"active": True}


@router.post("/api/worker/jobs/{job_id}/progress")
@router.post("/api/internal/jobs/{job_id}/progress")
def progress(job_id: str, payload: ProgressIn, db: DbSession, actor: Actor = Depends(require_worker)):
    job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == job_id))
    if not job or payload.worker_id != actor.actor_id or job.worker_id != actor.actor_id:
        raise HTTPException(404, detail={"code": "JOB_NOT_FOUND"})
    if job.status != "running" or timestamp(job.claimed_at) != payload.attempt:
        raise HTTPException(409, detail={"code": "JOB_ATTEMPT_STALE"})
    now = utcnow()
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    changed = db.execute(
        update(Job)
        .where(Job.id == job.id, Job.status == "running", Job.claimed_at == job.claimed_at)
        .values(
            updated_at=case(
                (Job.updated_at.is_(None), now),
                (Job.updated_at < now, now),
                else_=Job.updated_at,
            )
        ),
        execution_options={"synchronize_session": False},
    )
    if changed.rowcount != 1:
        raise HTTPException(409, detail={"code": "JOB_ATTEMPT_STALE"})
    db.expire(job, ["updated_at"])
    revalidate_job_authorization(db, job)
    previous = [loads_json(event.payload_json, {}) for event in _events(db, job)]
    previous = [data["stage"] for data in previous if data.get("attempt") == payload.attempt]
    if payload.stage not in previous and "returning_result" not in previous:
        write_event(db, space_id=job.space_id, actor_type="worker", actor_id=actor.actor_id,
            source_type="job", source_id=job.job_id, event_type="job.progress",
            payload={"stage": payload.stage, "attempt": payload.attempt})
    db.commit()
    return {"accepted": True}


@router.get("/api/jobs/{job_id}/receipt")
def read_receipt(job_id: str, request: Request, response: Response, db: DbSession,
                 actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == job_id))
    if not job:
        raise HTTPException(404, detail={"code": "JOB_NOT_FOUND"})
    require_job_access(db, actor, job)
    return receipt(db, job, offline_seconds=request.app.state.settings.heartbeat_offline_seconds)
