"""Resume native manager rounds from durable job results, without occupying a worker slot."""
import asyncio
from datetime import datetime, timedelta
import json
import logging
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, update

from app import assistant_provider, assistant_service as service, cloud_runtime
from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantThread, AssistantTurn
from app.core.job_blobs import (
    resolve_job_error_text,
    resolve_job_result_text,
    set_job_bodies,
)
from app.core.json import dumps_json, loads_json
from app.core.resource_access import (
    capture_job_authorization,
    inference_only_worker,
    load_delegated_actor,
    require_worker_inference,
    revalidate_job_authorization,
)
from app.models import Job, Worker, utcnow
from app.services import BACKEND_SLUG_RE, NON_BACKEND_CAPABILITY_KEYS, reachable_agent_backends

logger = logging.getLogger("agenthub.assistant")

ROUND_DEADLINE = timedelta(minutes=15)
TURN_LEASE = timedelta(seconds=120)
COLD_START_MARGIN = timedelta(seconds=120)


def _settings(db):
    settings = db.info.get("agenthub_settings")
    if settings is None:
        from app.core.config import get_settings
        settings = get_settings()
    return settings


def _cloud_route(route):
    cloud_route = route.get("cloud_runtime") if isinstance(route, dict) else None
    return cloud_route if isinstance(cloud_route, dict) else None


def _cold_start_budget(settings):
    return timedelta(seconds=settings.cloud_runtime_provision_timeout_seconds) + COLD_START_MARGIN


def inference_supported(worker):
    capabilities = loads_json(worker.capabilities_json, {})
    return bool(capabilities.get("assistant_inference_v1")) and (
        not inference_only_worker(worker) or capabilities.get("assistant_inference_only_v1") is True
    )


def validate_route(db, actor, route):
    if not isinstance(route, dict):
        service.fail("ASSISTANT_INFERENCE_STALE", "推理请求已失效。")
    worker_id, backend = route.get("worker_id"), route.get("backend")
    if not isinstance(worker_id, str) or not worker_id or not isinstance(backend, str) or not backend:
        service.fail("ASSISTANT_INFERENCE_STALE", "推理请求已失效。")
    cloud_route = _cloud_route(route)
    if cloud_route:
        lease = cloud_runtime.lease_for(db, str(actor.space_id), actor.actor_id, cloud_runtime.route_profile(cloud_route))
        if (lease is None or lease.backend != backend or lease.worker_id != worker_id
                or lease.lifecycle_state not in cloud_runtime.ROUTABLE_STATES):
            service.fail("ASSISTANT_RUNTIME_UNAVAILABLE", "这台云端执行环境不存在或已被回收。")
    else:
        if cloud_runtime.managed_worker(db, str(actor.space_id), worker_id):
            service.fail("ASSISTANT_RUNTIME_UNAVAILABLE", "这台执行机由云端执行环境托管，请改选“云端弹性执行机”。")
        require_worker_inference(db, actor, worker_id)
    worker = db.scalar(select(Worker).where(Worker.space_id == actor.space_id, Worker.worker_id == worker_id))
    if cloud_route and worker is None:
        return None
    if worker is not None and worker.transport_state == cloud_runtime.RETIRED_TRANSPORT:
        service.fail("ASSISTANT_RUNTIME_UNAVAILABLE", "这台云端执行环境已被回收。")
    normalized_backend = backend.strip().lower()
    reachable = set(reachable_agent_backends(loads_json(worker.reachable_backends_json, []))) if worker is not None else set()
    if (
        not BACKEND_SLUG_RE.fullmatch(normalized_backend)
        or normalized_backend in NON_BACKEND_CAPABILITY_KEYS
        or normalized_backend not in reachable
    ):
        service.fail("ASSISTANT_RUNTIME_UNAVAILABLE", "这台电脑暂不能运行所选执行端。")
    if not inference_supported(worker):
        service.fail("ASSISTANT_WORKER_UPGRADE_REQUIRED", "请更新这台电脑上的 AgentHub，再使用已有订阅作为管家。")
    return worker


def validate_job(db, job):
    run = db.scalar(select(AssistantExecution).where(AssistantExecution.job_id == job.job_id))
    if run is None:
        service.fail("ASSISTANT_INFERENCE_STALE", "推理请求已失效。")
    turn = db.get(AssistantTurn, run.turn_id)
    if turn is None:
        service.fail("ASSISTANT_INFERENCE_STALE", "推理请求已失效。")
    thread = db.get(AssistantThread, turn.thread_id)
    if thread is None:
        service.fail("ASSISTANT_INFERENCE_STALE", "推理请求已失效。")
    actor = load_delegated_actor(db, thread.space_id, thread.actor_id)
    route = loads_json(run.route_json, {})
    validate_route(db, actor, route)
    if (job.worker_id and route.get("worker_id") != job.worker_id) or (job.backend and route.get("backend") != job.backend):
        service.fail("ASSISTANT_INFERENCE_STALE", "推理请求已失效。")
    if turn.status != "processing" or run.deadline <= utcnow() or not service.references_accessible(db, actor, turn.turn_id):
        service.fail("ASSISTANT_INFERENCE_STALE", "本轮已停止或来源权限已改变。")
    from app.assistant_work import scope
    scope(db, actor, turn.turn_id)
    return actor


def _round_tools(route, round_number, tool_count):
    if route.get("followup_only") or round_number >= 4 or tool_count >= 8:
        return []
    if route.get("followup_mode") == "bounded_replan":
        from app.organization_followup import FOLLOWUP_REPLAN_TOOLS
        return [t for t in assistant_provider.TOOLS if t["function"]["name"] in FOLLOWUP_REPLAN_TOOLS]
    return assistant_provider.TOOLS


def queue_round(db, actor, turn, run):
    route = loads_json(run.route_json, {})
    cloud_route = _cloud_route(route)
    if cloud_route:
        now, settings = utcnow(), _settings(db)
        lease = cloud_runtime.ready_lease(db, str(actor.space_id), actor.actor_id,
            cloud_runtime.route_profile(cloud_route), settings, now)
        if lease is None:
            run.job_id = None
            run.deadline = max(run.deadline, now + _cold_start_budget(settings))
            run.updated_at = now
            turn.lease_until = now + TURN_LEASE
            return
        if run.job_id is None:
            run.deadline = now + ROUND_DEADLINE
        if route.get("worker_id") != lease.worker_id:
            route["worker_id"] = lease.worker_id
            run.route_json = dumps_json(route)
    worker = validate_route(db, actor, route)
    if cloud_route and worker is None:
        service.fail("ASSISTANT_RUNTIME_UNAVAILABLE", "这台云端执行环境不存在或已被回收。")
    from app.organization_runtime import reserve_manager_round
    reserve_manager_round(db, actor, turn.turn_id, run.round_number)
    job = Job(space_id=actor.space_id, kind="assistant_inference", worker_id=route["worker_id"],
        backend=route["backend"], created_by=actor.actor_id, namespace=turn.turn_id)
    set_job_bodies(db, job, payload_json=dumps_json({
        "schema": "assistant-inference.v1", "turn_id": turn.turn_id, "round": run.round_number,
        "messages": loads_json(run.messages_json, []), "model": route.get("model", ""),
        "tools": _round_tools(route, run.round_number, run.tool_count),
        "timeout_seconds": 180, "billing_source": "team_cloud_runtime" if cloud_route else "existing_subscription"}))
    db.add(job)
    db.flush()
    run.job_id = job.job_id
    db.flush()
    capture_job_authorization(db, job, actor)
    turn.lease_until = utcnow() + timedelta(seconds=120)
    run.updated_at = utcnow()


def start(db, actor, thread_id, turn_id, token, route, *, commit=True):
    # _messages checks the source epochs and builds authorized context only.
    messages = service._messages(db, actor, thread_id, turn_id, token, commit=commit)
    turn = service._lock_turn(db, actor, thread_id, turn_id, token)
    run = db.get(AssistantExecution, turn_id)
    if run:
        if {key: value for key, value in loads_json(run.route_json, {}).items() if key != "_remote_round"} != route:
            service.fail("ASSISTANT_ROUTE_CHANGED", "重试必须使用原模型来源。")
        run.deadline = utcnow() + timedelta(minutes=15)
        job = db.scalar(select(Job).where(Job.job_id == run.job_id, Job.space_id == actor.space_id))
        if job and job.status in {"queued", "running", "succeeded"}:
            if commit:
                db.commit()
            return
        run.deadline = utcnow() + timedelta(minutes=15)
    else:
        run = AssistantExecution(turn_id=turn_id, route_json=dumps_json(route), messages_json=dumps_json(messages),
            round_number=0, tool_count=0, deadline=utcnow() + timedelta(minutes=15))
        db.add(run)
    queue_round(db, actor, turn, run)
    if commit:
        db.commit()


def start_cloud(db, actor, thread_id, turn_id, token, cloud, settings):
    """Admit an accepted turn and record its demand for an elastic machine. Database only, no commit."""
    lease = cloud_runtime.admit_turn(db, actor, settings, turn_id=turn_id,
        profile=cloud["profile"], backend=cloud["backend"])
    messages = service._messages(db, actor, thread_id, turn_id, token, commit=False)
    turn = service._lock_turn(db, actor, thread_id, turn_id, token)
    route = {"worker_id": lease.worker_id, "backend": cloud["backend"],
             "model": settings.hosted_gateway_model if settings.hosted_enabled else "", "cloud_runtime": dict(cloud)}
    now = utcnow()
    run = db.get(AssistantExecution, turn_id)
    if run:
        previous = loads_json(run.route_json, {})
        if previous.get("cloud_runtime") != route["cloud_runtime"] or previous.get("backend") != route["backend"]:
            service.fail("ASSISTANT_ROUTE_CHANGED", "重试必须使用原模型来源。")
        job = db.scalar(select(Job).where(Job.job_id == run.job_id, Job.space_id == actor.space_id)) if run.job_id else None
        if job and job.worker_id == lease.worker_id and job.status in {"queued", "running", "succeeded"}:
            run.deadline = now + ROUND_DEADLINE
            return
        run.route_json = dumps_json(route)
        run.job_id = None
        run.deadline = now + _cold_start_budget(settings)
    else:
        run = AssistantExecution(turn_id=turn_id, route_json=dumps_json(route), messages_json=dumps_json(messages),
            round_number=0, tool_count=0, deadline=now + _cold_start_budget(settings))
        db.add(run)
    queue_round(db, actor, turn, run)


def _resume_cloud_turn(db, turn_id, settings):
    changed = db.execute(update(AssistantTurn).where(AssistantTurn.turn_id == turn_id,
        AssistantTurn.status == "processing").values(updated_at=AssistantTurn.updated_at))
    if changed.rowcount != 1:
        return False, False
    turn = db.get(AssistantTurn, turn_id, populate_existing=True)
    run = db.get(AssistantExecution, turn_id, populate_existing=True)
    cloud_route = _cloud_route(loads_json(run.route_json, {})) if run else None
    thread = db.get(AssistantThread, turn.thread_id)
    if run is None or run.job_id is not None or cloud_route is None or thread is None:
        return False, False
    now = utcnow()
    lease = cloud_runtime.lock_lease(db, thread.space_id, thread.actor_id, cloud_runtime.route_profile(cloud_route))
    state = lease.lifecycle_state if lease else None
    verdict = cloud_runtime.await_runtime(db, lease, settings, now)
    if verdict == "failed" or (verdict == "wait" and run.deadline <= now):
        turn.status, turn.updated_at = "failed", now
        turn.error = cloud_runtime.MESSAGE_STARTUP_FAILED if verdict == "failed" else cloud_runtime.MESSAGE_STARTUP_TIMEOUT
        return False, False
    if verdict == "wait":
        turn.lease_until = now + TURN_LEASE
        run.updated_at = now
        return False, bool(lease and lease.lifecycle_state != state)
    try:
        with db.begin_nested():
            queue_round(db, load_delegated_actor(db, thread.space_id, thread.actor_id), turn, run)
    except HTTPException:
        turn.status, turn.updated_at = "failed", now
        turn.error = "执行端或来源权限发生变化。本轮已停止；已提交的工作不会重复派发。"
        return False, False
    return bool(run.job_id), False


def resume_pending_cloud_turns(app) -> int:
    """Attach queued inference jobs after an elastic Worker has heartbeated."""
    settings = app.state.settings
    if not settings.cloud_runtime_enabled:
        return 0
    with app.state.SessionLocal() as db:
        turn_ids = db.scalars(
            select(AssistantExecution.turn_id)
            .join(AssistantTurn, AssistantTurn.turn_id == AssistantExecution.turn_id)
            .where(
                AssistantTurn.status == "processing",
                AssistantExecution.job_id.is_(None),
                AssistantExecution.route_json.contains('"cloud_runtime"'),
            )
            .order_by(AssistantExecution.updated_at)
            .limit(64)
        ).all()
    count, woke = 0, False
    for turn_id in turn_ids:
        with app.state.SessionLocal() as db:
            try:
                queued, changed = _resume_cloud_turn(db, turn_id, settings)
                db.commit()
                count += queued
                woke = woke or changed
            except Exception:
                db.rollback()
                logger.exception("Could not resume pending cloud runtime turn %s", turn_id)
    if woke:
        cloud_runtime.request_reconcile(app)
    return count


def advance(db, turn_id):
    run = db.get(AssistantExecution, turn_id)
    turn = db.get(AssistantTurn, turn_id)
    if not run or not turn or turn.status != "processing":
        return
    if loads_json(run.route_json, {}).get("kind") == "api":
        return
    # A conditional write serializes schedulers across API processes.
    changed = db.execute(update(AssistantTurn).where(AssistantTurn.turn_id == turn_id,
        AssistantTurn.status == "processing").values(lease_until=utcnow() + timedelta(seconds=120)))
    if changed.rowcount != 1:
        return
    db.refresh(run)
    db.refresh(turn)
    if run.job_id is None and _cloud_route(loads_json(run.route_json, {})):
        return
    # Rotate queued runs through the bounded scheduler page as well.
    run.updated_at = utcnow()
    db.flush()
    job = db.scalar(select(Job).where(Job.job_id == run.job_id))
    message = loads_json(resolve_job_result_text(db, job), {}).get("message", {}) if job and job.status == "succeeded" else {}
    remote_calls = isinstance(message, dict) and any(
        isinstance(call, dict) and (call.get("function") or {}).get("name") in {"read_remote_file", "apply_remote_patch"}
        for call in (message.get("tool_calls") or []))
    remote_token = None
    try:
        if remote_calls:
            route = loads_json(run.route_json, {})
            previous = route.get("_remote_round", {})
            if previous.get("job_id") == run.job_id and datetime.fromisoformat(previous["lease_until"]) > utcnow():
                return
            # Remote tools commit a receipt BEFORE network I/O. They cannot run
            # inside a savepoint context that Session.commit() would close.
            # Persist ownership first so another API process cannot consume the
            # temporary unknown receipt and queue a competing model round.
            remote_token = uuid4().hex
            until = utcnow() + timedelta(seconds=120)
            route["_remote_round"] = {"job_id": run.job_id, "token": remote_token, "lease_until": until.isoformat()}
            run.route_json = dumps_json(route)
            turn.lease_token, turn.lease_until = remote_token, until
            db.commit()
            consume_result(db, turn, run)
        else:
            # Keep the outer turn lock and atomic local side effects on failure.
            with db.begin_nested():
                consume_result(db, turn, run)
    except (HTTPException, assistant_provider.AssistantProviderError, ValueError, TypeError) as exc:
        if remote_token:
            db.rollback()  # Already committed remote receipts remain durable.
        db.refresh(turn)
        if remote_token and (turn.lease_token != remote_token or turn.status != "processing"):
            return
        turn.status, turn.error = "failed", "执行端或来源权限发生变化。本轮已停止；已提交的工作不会重复派发。"
        if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) and exc.detail.get("code") in {
            "ASSISTANT_AUTH_EXPIRED", "ASSISTANT_AUTH_CONTEXT_MISMATCH", "ASSISTANT_QUOTA_EXHAUSTED",
            "ASSISTANT_GATEWAY_UNAVAILABLE",
            "ASSISTANT_SUBSCRIPTION_LOGIN_REQUIRED", "ASSISTANT_RUNTIME_FAILED", "ASSISTANT_TOOL_LIMIT"}:
            turn.error = exc.detail["message"]
        turn.updated_at = utcnow()
    if remote_token:
        route = loads_json(run.route_json, {})
        if route.get("_remote_round", {}).get("token") == remote_token:
            route.pop("_remote_round")
            run.route_json = dumps_json(route)


def consume_result(db, turn, run):
    turn_id = turn.turn_id
    token = turn.lease_token
    job = db.scalar(select(Job).where(Job.job_id == run.job_id))
    if job is None:
        service.fail("ASSISTANT_INFERENCE_MISSING", "推理回执不可用，请重新提问。")
    actor = revalidate_job_authorization(db, job)
    if job.status in {"queued", "running"}:
        return
    if job.status != "succeeded":
        full_err = resolve_job_error_text(db, job) or ""
        if full_err.startswith("ASSISTANT_GATEWAY_UNAVAILABLE"):
            service.fail("ASSISTANT_GATEWAY_UNAVAILABLE", "云端模型服务暂时不可用，本轮已停止。请稍后重试。")
        if full_err.startswith("ASSISTANT_AUTH_CONTEXT_MISMATCH"):
            service.fail("ASSISTANT_AUTH_CONTEXT_MISMATCH", "这台电脑的 AgentHub 使用了单独的登录目录。请让它使用已登录的 CLI 配置后重试。")
        if full_err.startswith("ASSISTANT_AUTH_EXPIRED"):
            service.fail("ASSISTANT_AUTH_EXPIRED", "这台电脑的订阅登录已过期，请重新登录后重试。")
        if full_err.startswith("ASSISTANT_QUOTA_EXHAUSTED"):
            service.fail("ASSISTANT_QUOTA_EXHAUSTED", "所选订阅暂时限流或额度不足，请等待恢复或主动选择其他来源。")
        if full_err.startswith("ASSISTANT_SUBSCRIPTION_LOGIN_REQUIRED"):
            service.fail("ASSISTANT_SUBSCRIPTION_LOGIN_REQUIRED", "请先在所选电脑登录 Claude 或 Codex 订阅。")
        service.fail("ASSISTANT_RUNTIME_FAILED", "所选执行端未能完成推理。请检查电脑连接、登录状态和订阅额度。")
    result = loads_json(resolve_job_result_text(db, job), {})
    message = assistant_provider.normalize_message(result.get("message", {}))
    calls = message.get("tool_calls", [])
    if not calls:
        turn.answer, turn.status, turn.error = message["content"], "completed", None
        turn.updated_at = run.updated_at = utcnow()
        cloud_route = _cloud_route(loads_json(run.route_json, {}))
        if cloud_route:
            cloud_runtime.note_activity(db, str(actor.space_id), actor.actor_id,
                cloud_runtime.route_profile(cloud_route), _settings(db))
        return
    route_state = loads_json(run.route_json, {})
    if route_state.get("followup_only") or run.round_number >= 4 or run.tool_count + len(calls) > 8:
        service.fail("ASSISTANT_TOOL_LIMIT", "本轮步骤较多，请根据已返回的结果继续提问。")
    if route_state.get("followup_mode") == "bounded_replan":
        from app.organization_followup import FOLLOWUP_REPLAN_TOOLS
        if any(call["function"]["name"] not in FOLLOWUP_REPLAN_TOOLS for call in calls):
            service.fail("ASSISTANT_TOOL_LIMIT", "自动推进仅允许读取目标进展并在授权范围内创建下一阶段工作。")
    messages = loads_json(run.messages_json, [])
    messages.append(message)
    for call in calls:
        name, arguments = call["function"]["name"], json.loads(call["function"]["arguments"])
        # Local effects use the round transaction; remote operations persist
        # their own receipts before and after network I/O.
        output = service._tool(db, actor, turn.thread_id, turn_id, token, name, arguments)
        messages.append({"role": "tool", "tool_call_id": call["id"], "content": dumps_json(output)})
    db.flush()  # Preserve local tool links before _lock_turn refreshes the row.
    service._lock_turn(db, actor, turn.thread_id, turn_id, token)
    revalidate_job_authorization(db, job)
    run.round_number += 1
    run.tool_count += len(calls)
    run.messages_json = dumps_json(messages)
    queue_round(db, actor, turn, run)


def tick(app):
    with app.state.SessionLocal() as db:
        ids = db.scalars(select(AssistantExecution.turn_id).join(AssistantTurn).where(
            AssistantTurn.status == "processing", AssistantExecution.job_id.is_not(None)).order_by(AssistantExecution.updated_at).limit(32)).all()
    for turn_id in ids:
        with app.state.SessionLocal() as db:
            try:
                advance(db, turn_id)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("Manager round recovery failed")


async def loop(app, stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(resume_pending_cloud_turns, app)
        except Exception:
            logger.exception("Cloud runtime turn recovery failed")
        try:
            await asyncio.to_thread(tick, app)
        except Exception:
            logger.exception("Manager recovery tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass
