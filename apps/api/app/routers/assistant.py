from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update

from app.assistant_models import AssistantThread
from app.assistant_provider import provider_ready
from app.assistant_work import WorkScopeIn
from app import assistant_service as service
from app.core.deps import Actor, DbSession, require_min_role
from app.core.resource_access import load_delegated_actor
from app.routers.cloud_runtime import router as cloud_runtime_router

router = APIRouter(prefix="/api/assistant", tags=["assistant"])


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ThreadIn(StrictInput):
    title: str = Field(default="管家对话", min_length=1, max_length=160)


class ReadingIn(StrictInput):
    source_type: Literal["pasted", "session_message", "workspace_file"]
    source_id: str | None = Field(default=None, max_length=180)
    session_id: str | None = Field(default=None, max_length=180)
    title: str = Field(default="阅读内容", max_length=240)
    content: str = Field(default="", max_length=32000)
    selection: str | None = Field(default=None, max_length=12000)
    anchor: str | None = Field(default=None, max_length=240)
    version: str | None = Field(default=None, max_length=128)


class TurnIn(StrictInput):
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    text: str = Field(min_length=1, max_length=8000)
    reading: ReadingIn | None = None
    target_session_id: str | None = Field(default=None, max_length=180)
    allow_dispatch: bool = False
    runtime: "RuntimeIn | None" = None
    cloud_runtime: "CloudRuntimeIn | None" = None
    work: WorkScopeIn | None = None


class RuntimeIn(StrictInput):
    worker_id: str = Field(min_length=1, max_length=160)
    backend: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9._:-]{0,63}$")
    model: str = Field(default="", max_length=160, pattern=r"^([A-Za-z0-9][A-Za-z0-9._:/-]{0,159})?$")


class CloudRuntimeIn(StrictInput):
    profile: str = Field(default="default", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")
    backend: str = Field(default="", max_length=64, pattern=r"^([a-z0-9][a-z0-9._:-]{0,63})?$")


TurnIn.model_rebuild()


@router.get("/threads")
def list_threads(request: Request, response: Response, db: DbSession,
                 actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    rows = db.scalars(select(AssistantThread).where(AssistantThread.space_id == actor.space_id,
        AssistantThread.actor_id == actor.actor_id).order_by(AssistantThread.updated_at.desc()).limit(50))
    return {"threads": [service.thread_summary(row) for row in rows], "provider_ready": provider_ready(request.app.state.settings)}


@router.post("/threads")
def create_thread(payload: ThreadIn, response: Response, db: DbSession,
                  actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    thread = AssistantThread(space_id=actor.space_id, actor_id=actor.actor_id, title=payload.title.strip() or "管家对话")
    db.add(thread)
    db.commit()
    return service.thread_summary(thread)


@router.get("/threads/{thread_id}")
def get_thread(thread_id: str, request: Request, response: Response, db: DbSession,
               actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    return service.detail(db, actor, thread_id, request.app.state.settings)


@router.post("/threads/{thread_id}/turns")
async def turn(thread_id: str, payload: TurnIn, request: Request, response: Response, db: DbSession,
               actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    service.thread_for(db, actor, thread_id)
    if not payload.text.strip():
        service.fail("ASSISTANT_TEXT_REQUIRED", "请输入问题或指令。", 422)
    settings = request.app.state.settings
    cloud = None
    if payload.cloud_runtime:
        if not settings.cloud_runtime_enabled:
            service.fail("CLOUD_RUNTIME_DISABLED", "云端执行环境尚未启用，请联系空间管理员。", 503)
        if payload.runtime:
            service.fail("CLOUD_RUNTIME_ROUTE_CONFLICT", "云端执行环境和现有 Worker 不能同时指定。", 422)
        from app.cloud_runtime import resolve_request
        cloud = resolve_request(settings, profile=payload.cloud_runtime.profile, backend=payload.cloud_runtime.backend)
    elif payload.runtime:
        from app.assistant_execution import validate_route
        validate_route(db, actor, payload.runtime.model_dump())
    elif not provider_ready(settings):
        service.fail("ASSISTANT_PROVIDER_UNAVAILABLE", "管家模型尚未配置，请在服务器配置模型地址、名称及密钥。", 503)
    values = payload.model_dump()
    if not payload.work:
        values.pop("work")
    elif not payload.work.file_read_only:
        values["work"].pop("file_read_only")  # Preserve older request digests.
    if not payload.runtime:
        values.pop("runtime")  # Preserve idempotency hashes of pre-runtime requests.
    if cloud:
        values["cloud_runtime"] = cloud
    else:
        values.pop("cloud_runtime", None)
    if cloud:
        from app.assistant_execution import start_cloud
        from app.cloud_runtime import request_reconcile
        claimed = service.begin_turn(db, actor, thread_id, values, commit=False)
        if claimed:
            start_cloud(db, actor, thread_id, *claimed, cloud, settings)
        db.commit()
        if claimed:
            request_reconcile(request.app)
        return service.detail(db, actor, thread_id, settings)
    claimed = service.begin_turn(db, actor, thread_id, values)
    if claimed:
        if payload.runtime:
            from app.assistant_execution import start
            start(db, actor, thread_id, *claimed, payload.runtime.model_dump())
        else:
            if "respond-async" in request.headers.get("prefer", "").lower():
                from app.assistant_api_execution import start
                start(db, actor, thread_id, *claimed, settings)
                response.headers["Preference-Applied"] = "respond-async"
            else:
                # Existing clients can retain their synchronous response contract.
                await service.process_turn(db, actor, thread_id, *claimed, settings)
    return service.detail(db, actor, thread_id, settings)


@router.get("/runtimes")
def runtimes(request: Request, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    from datetime import timedelta
    from app.core.json import loads_json
    from app.assistant_execution import inference_supported
    from app.core.resource_access import visible_worker_ids, require_worker_inference
    from app.models import Worker, utcnow
    from fastapi import HTTPException
    from app import cloud_runtime
    response.headers["Cache-Control"] = "no-store"
    result = []
    managed = cloud_runtime.managed_worker_ids(db, str(actor.space_id))
    for worker in db.scalars(select(Worker).where(Worker.space_id == actor.space_id,
            Worker.worker_id.in_(visible_worker_ids(db, actor)))):
        if worker.worker_id in managed or worker.transport_state == cloud_runtime.RETIRED_TRANSPORT:
            continue
        try:
            require_worker_inference(db, actor, worker.worker_id)
        except HTTPException:
            continue
        from app.services import reachable_agent_backends
        for backend in reachable_agent_backends(loads_json(worker.reachable_backends_json, [])):
            result.append({"worker_id": worker.worker_id, "worker_name": worker.machine_name,
                "backend": backend, "status": worker.status if worker.last_heartbeat_at and worker.last_heartbeat_at >= utcnow() - timedelta(seconds=request.app.state.settings.heartbeat_offline_seconds) else "offline",
                "supported": inference_supported(worker),
                "billing_source": "existing_subscription", "cost": None})
    settings = request.app.state.settings
    from app.hosted_quota import cloud_available
    available_cloud = cloud_available(settings) if settings.hosted_enabled else settings.cloud_runtime_enabled
    if available_cloud and actor.user is not None:
        lease = cloud_runtime.lease_for(db, str(actor.space_id), actor.user.id, "default")
        cloud = cloud_runtime.lease_summary(lease) if lease else {"profile": "default", "lifecycle_state": "available"}
        worker_id = lease.worker_id if lease else "cloud:default"
        backend = lease.backend if lease else settings.cloud_runtime_backend
        cloud_status = ("online" if lease.lifecycle_state == "ready" else lease.lifecycle_state) if lease else "available"
        result.append({
            "worker_id": worker_id,
            "worker_name": "云端弹性执行机",
            # Enrollment backend and inference model are independent. Only the
            # server chooses the model and it is already recorded on each turn.
            **({"model": settings.hosted_gateway_model} if settings.hosted_enabled else {}),
            "backend": backend,
            "status": cloud_status,
            "supported": True,
            "billing_source": "team_cloud_runtime",
            "cost": None,
            "cloud_runtime": cloud,
        })
    from app.assistant_work import available
    return {"items": result, "api_available": provider_ready(request.app.state.settings),
        "work_available": available(request.app.state.settings),
        "cloud_runtime_available": available_cloud}


@router.post("/threads/{thread_id}/turns/{turn_id}/cancel")
def cancel_turn(thread_id: str, turn_id: str, request: Request, response: Response, db: DbSession,
                actor: Actor = Depends(require_min_role("operator"))):
    from app.assistant_models import AssistantTurn
    from app.assistant_execution_models import AssistantExecution
    from app.models import Job, utcnow
    response.headers["Cache-Control"] = "no-store"
    service.thread_for(db, actor, thread_id)
    turn = db.scalar(select(AssistantTurn).where(AssistantTurn.thread_id == thread_id, AssistantTurn.turn_id == turn_id))
    if not turn:
        service.fail("ASSISTANT_TURN_NOT_FOUND", "这条消息不存在。", 404)
    changed = db.execute(update(AssistantTurn).where(AssistantTurn.turn_id == turn_id,
        AssistantTurn.status == "processing").values(status="cancelled", error="已停止本轮推理。", updated_at=utcnow()))
    if changed.rowcount:
        run = db.get(AssistantExecution, turn_id)
        if run and run.job_id:
            db.execute(update(Job).where(Job.job_id == run.job_id, Job.space_id == actor.space_id,
                Job.status.in_(["queued", "running"])).values(status="cancelled", completed_at=utcnow(), updated_at=utcnow()))
    db.commit()
    return service.detail(db, actor, thread_id, request.app.state.settings)


router.include_router(cloud_runtime_router)
