"""Resume native manager rounds from durable job results, without occupying a worker slot."""
import asyncio
from datetime import timedelta
import json
import logging

from fastapi import HTTPException
from sqlalchemy import select, update

from app import assistant_provider, assistant_service as service
from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantThread, AssistantTurn
from app.core.json import dumps_json, loads_json
from app.core.resource_access import capture_job_authorization, load_delegated_actor, require_worker_access
from app.models import Job, Worker, utcnow

logger = logging.getLogger("agenthub.assistant")


def validate_route(db, actor, route):
    worker_id, backend = route["worker_id"], route["backend"]
    require_worker_access(db, actor, worker_id, "worker.execute")
    worker = db.scalar(select(Worker).where(Worker.space_id == actor.space_id, Worker.worker_id == worker_id))
    if backend not in {"claude", "codex"} or backend not in loads_json(worker.reachable_backends_json, []):
        service.fail("ASSISTANT_RUNTIME_UNAVAILABLE", "这台电脑暂不能运行所选执行端。")
    if not loads_json(worker.capabilities_json, {}).get("assistant_inference_v1"):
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
    if turn.status != "processing" or run.deadline <= utcnow() or not service.references_accessible(db, actor, turn.turn_id):
        service.fail("ASSISTANT_INFERENCE_STALE", "本轮已停止或来源权限已改变。")
    return actor


def queue_round(db, actor, turn, run):
    route = loads_json(run.route_json, {})
    validate_route(db, actor, route)
    job = Job(space_id=actor.space_id, kind="assistant_inference", worker_id=route["worker_id"],
        backend=route["backend"], created_by=actor.actor_id, namespace=turn.turn_id, payload_json=dumps_json({
            "schema": "assistant-inference.v1", "turn_id": turn.turn_id, "round": run.round_number,
            "messages": loads_json(run.messages_json, []), "model": route.get("model", ""),
            "tools": assistant_provider.TOOLS if run.round_number < 4 and run.tool_count < 8 else [],
            "timeout_seconds": 180, "billing_source": "existing_subscription"}))
    db.add(job)
    db.flush()
    run.job_id = job.job_id
    db.flush()
    capture_job_authorization(db, job, actor)
    turn.lease_until = utcnow() + timedelta(seconds=120)
    run.updated_at = utcnow()


def start(db, actor, thread_id, turn_id, token, route):
    # _messages checks the source epochs and builds authorized context only.
    messages = service._messages(db, actor, thread_id, turn_id, token)
    turn = service._lock_turn(db, actor, thread_id, turn_id, token)
    run = db.get(AssistantExecution, turn_id)
    if run:
        if loads_json(run.route_json, {}) != route:
            service.fail("ASSISTANT_ROUTE_CHANGED", "重试必须使用原模型来源。")
        run.deadline = utcnow() + timedelta(minutes=15)
        job = db.scalar(select(Job).where(Job.job_id == run.job_id, Job.space_id == actor.space_id))
        if job and job.status in {"queued", "running", "succeeded"}:
            db.commit()
            return
        run.deadline = utcnow() + timedelta(minutes=15)
    else:
        run = AssistantExecution(turn_id=turn_id, route_json=dumps_json(route), messages_json=dumps_json(messages),
            round_number=0, tool_count=0, deadline=utcnow() + timedelta(minutes=15))
        db.add(run)
    queue_round(db, actor, turn, run)
    db.commit()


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
    # Rotate queued runs through the bounded scheduler page as well.
    run.updated_at = utcnow()
    db.flush()
    try:
        # Keep the outer turn lock when a tool fails. Rolling back the entire
        # transaction here would let an old scheduler fail a newer round.
        with db.begin_nested():
            consume_result(db, turn, run)
    except (HTTPException, assistant_provider.AssistantProviderError, ValueError, TypeError) as exc:
        db.refresh(turn)
        turn.status, turn.error = "failed", "执行端或来源权限发生变化。本轮已停止；已提交的工作不会重复派发。"
        if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) and exc.detail.get("code") in {
            "ASSISTANT_AUTH_EXPIRED", "ASSISTANT_AUTH_CONTEXT_MISMATCH", "ASSISTANT_QUOTA_EXHAUSTED",
            "ASSISTANT_SUBSCRIPTION_LOGIN_REQUIRED", "ASSISTANT_RUNTIME_FAILED", "ASSISTANT_TOOL_LIMIT"}:
            turn.error = exc.detail["message"]
        turn.updated_at = utcnow()


def consume_result(db, turn, run):
    turn_id = turn.turn_id
    job = db.scalar(select(Job).where(Job.job_id == run.job_id))
    if job is None:
        service.fail("ASSISTANT_INFERENCE_MISSING", "推理回执不可用，请重新提问。")
    actor = validate_job(db, job)
    if job.status in {"queued", "running"}:
        return
    if job.status != "succeeded":
        if (job.error_text or "").startswith("ASSISTANT_AUTH_CONTEXT_MISMATCH"):
            service.fail("ASSISTANT_AUTH_CONTEXT_MISMATCH", "这台电脑的 AgentHub 使用了单独的登录目录。请让它使用已登录的 CLI 配置后重试。")
        if (job.error_text or "").startswith("ASSISTANT_AUTH_EXPIRED"):
            service.fail("ASSISTANT_AUTH_EXPIRED", "这台电脑的订阅登录已过期，请重新登录后重试。")
        if (job.error_text or "").startswith("ASSISTANT_QUOTA_EXHAUSTED"):
            service.fail("ASSISTANT_QUOTA_EXHAUSTED", "所选订阅暂时限流或额度不足，请等待恢复或主动选择其他来源。")
        if (job.error_text or "").startswith("ASSISTANT_SUBSCRIPTION_LOGIN_REQUIRED"):
            service.fail("ASSISTANT_SUBSCRIPTION_LOGIN_REQUIRED", "请先在所选电脑登录 Claude 或 Codex 订阅。")
        service.fail("ASSISTANT_RUNTIME_FAILED", "所选执行端未能完成推理。请检查电脑连接、登录状态和订阅额度。")
    result = loads_json(job.result_text, {})
    message = assistant_provider.normalize_message(result.get("message", {}))
    calls = message.get("tool_calls", [])
    if not calls:
        turn.answer, turn.status, turn.error = message["content"], "completed", None
        turn.updated_at = run.updated_at = utcnow()
        return
    if run.round_number >= 4 or run.tool_count + len(calls) > 8:
        service.fail("ASSISTANT_TOOL_LIMIT", "本轮步骤较多，请根据已返回的结果继续提问。")
    messages = loads_json(run.messages_json, [])
    messages.append(message)
    for call in calls:
        name, arguments = call["function"]["name"], json.loads(call["function"]["arguments"])
        # All side effects and the next-round receipt commit atomically.
        output = service._tool(db, actor, turn.thread_id, turn_id, turn.lease_token, name, arguments)
        messages.append({"role": "tool", "tool_call_id": call["id"], "content": dumps_json(output)})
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
            await asyncio.to_thread(tick, app)
        except Exception:
            logger.exception("Manager recovery tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass
