"""Durable, bounded API inference rounds with immediate HTTP acknowledgement.

A lost in-flight provider response is never automatically purchased again.
Queued rounds resume; an expired calling round requires an explicit user retry.
"""
import asyncio
from datetime import timedelta
from hashlib import sha256
import json
import logging
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, update

from app import assistant_provider as provider, assistant_service as service
from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantThread, AssistantTurn
from app.core.json import dumps_json, loads_json
from app.core.resource_access import load_delegated_actor
from app.models import utcnow

logger = logging.getLogger("agenthub.assistant")


def fingerprint(settings):
    return sha256(dumps_json([settings.voice_agent_provider, settings.voice_agent_base_url,
                             settings.voice_agent_model]).encode()).hexdigest()


def start(db, actor, thread_id, turn_id, token, settings):
    messages = service._messages(db, actor, thread_id, turn_id, token)
    turn = service._lock_turn(db, actor, thread_id, turn_id, token)
    run = db.get(AssistantExecution, turn_id)
    route = {"kind": "api", "model": settings.voice_agent_model, "configuration": fingerprint(settings), "state": "queued"}
    if run is None:
        run = AssistantExecution(turn_id=turn_id, route_json=dumps_json(route), messages_json=dumps_json(messages),
            deadline=utcnow() + timedelta(minutes=15))
        db.add(run)
    else:
        old_route = loads_json(run.route_json, {})
        if old_route.get("kind") != "api" or old_route.get("configuration") != route["configuration"]:
            service.fail("ASSISTANT_ROUTE_CHANGED", "原模型配置已改变，请新建一条消息。")
        # Retain committed tool results on an explicit retry.
        run.route_json = dumps_json(route)
        run.deadline = utcnow() + timedelta(minutes=15)
    turn.lease_until = run.deadline
    run.updated_at = utcnow()
    db.commit()


def claim(app, turn_id):
    with app.state.SessionLocal() as db:
        changed = db.execute(update(AssistantTurn).where(AssistantTurn.turn_id == turn_id,
            AssistantTurn.status == "processing").values(updated_at=AssistantTurn.updated_at))
        if not changed.rowcount:
            return None
        turn, run = db.get(AssistantTurn, turn_id), db.get(AssistantExecution, turn_id)
        if not run:
            return None
        route = loads_json(run.route_json, {})
        if route.get("kind") != "api":
            return None
        stale = run.deadline <= utcnow() or (route.get("state") == "calling" and run.updated_at < utcnow() - timedelta(seconds=120))
        if stale:
            turn.status, turn.error = "failed", "本轮处理已中断，请核对结果后重试。"
            turn.updated_at = utcnow()
            db.commit()
            return None
        if route.get("state") != "queued":
            return None
        thread = db.get(AssistantThread, turn.thread_id)
        try:
            actor = load_delegated_actor(db, thread.space_id, thread.actor_id)
            from app.organization_runtime import reserve_manager_round
            reserve_manager_round(db, actor, turn_id, run.round_number)
            if (route.get("configuration") != fingerprint(app.state.settings)
                    or not provider.provider_ready(app.state.settings)
                    or not service.references_accessible(db, actor, turn_id)):
                raise ValueError("source changed")
        except Exception as error:
            message = error.detail.get("message") if isinstance(error, HTTPException) and isinstance(error.detail, dict) else None
            turn.status, turn.error = "failed", message or "模型配置或来源权限已改变，本轮已停止。"
            db.commit()
            return None
        token = uuid4().hex
        turn.lease_token, turn.lease_until = token, utcnow() + timedelta(seconds=120)
        route["state"] = "calling"
        run.route_json, run.updated_at = dumps_json(route), utcnow()
        values = (turn.thread_id, token, loads_json(run.messages_json, []), run.round_number < 4 and run.tool_count < 8)
        db.commit()
        return values


def still_active(app, turn_id, token):
    with app.state.SessionLocal() as db:
        turn = db.get(AssistantTurn, turn_id)
        if not turn or turn.status != "processing" or turn.lease_token != token or turn.lease_until <= utcnow():
            return False
        thread = db.get(AssistantThread, turn.thread_id)
        try:
            actor = load_delegated_actor(db, thread.space_id, thread.actor_id)
            return service.references_accessible(db, actor, turn_id)
        except Exception:
            return False


def accept(app, thread_id, turn_id, token, message):
    with app.state.SessionLocal() as db:
        thread = db.get(AssistantThread, thread_id)
        actor = load_delegated_actor(db, thread.space_id, thread.actor_id)
        turn = service._lock_turn(db, actor, thread_id, turn_id, token)
        run = db.get(AssistantExecution, turn_id)
        route = loads_json(run.route_json, {})
        calls = message.get("tool_calls", [])
        if not calls:
            turn.answer, turn.status, turn.error = message["content"], "completed", None
            route["state"] = "completed"
        else:
            if run.round_number >= 4 or run.tool_count + len(calls) > 8:
                raise ValueError("tool limit")
            messages = loads_json(run.messages_json, [])
            messages.append(message)
            for call in calls:
                result = service._tool(db, actor, thread_id, turn_id, token, call["function"]["name"], json.loads(call["function"]["arguments"]))
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": dumps_json(result)})
            run.round_number += 1
            run.tool_count += len(calls)
            run.messages_json = dumps_json(messages)
            route["state"] = "queued"
            turn.lease_until = run.deadline
        run.route_json = dumps_json(route)
        turn.updated_at = run.updated_at = thread.updated_at = utcnow()
        db.commit()


def fail(app, turn_id, token):
    with app.state.SessionLocal() as db:
        db.execute(update(AssistantTurn).where(AssistantTurn.turn_id == turn_id, AssistantTurn.lease_token == token,
            AssistantTurn.status == "processing").values(status="failed", updated_at=utcnow(),
                error="本轮未能完成，请核对结果后重试；已派发的工作不会重复提交。"))
        db.commit()


async def process(app, turn_id):
    values = await asyncio.to_thread(claim, app, turn_id)
    if not values:
        return
    thread_id, token, messages, allow_tools = values
    request = asyncio.create_task(provider.complete(app.state.settings, messages, allow_tools=allow_tools))
    try:
        async with asyncio.timeout(90):
            while not request.done():
                await asyncio.wait({request}, timeout=1)
                if not await asyncio.to_thread(still_active, app, turn_id, token):
                    raise ValueError("turn stopped")
            message = provider.normalize_message(request.result())
            await asyncio.to_thread(accept, app, thread_id, turn_id, token, message)
    except asyncio.CancelledError:
        await asyncio.to_thread(fail, app, turn_id, token)
        raise
    except Exception as error:
        logger.warning("API manager round stopped (%s)", type(error).__name__)
        await asyncio.to_thread(fail, app, turn_id, token)
    finally:
        if not request.done():
            request.cancel()
        await asyncio.gather(request, return_exceptions=True)


def candidates(app):
    with app.state.SessionLocal() as db:
        rows = db.scalars(select(AssistantExecution).join(AssistantTurn).where(AssistantTurn.status == "processing")
            .where(AssistantExecution.job_id.is_(None)).order_by(AssistantExecution.updated_at).limit(64))
        return [row.turn_id for row in rows if loads_json(row.route_json, {}).get("kind") == "api"
            and (loads_json(row.route_json, {}).get("state") == "queued" or row.updated_at < utcnow() - timedelta(seconds=120))]


async def loop(app, stop):
    tasks = {}
    try:
        while not stop.is_set():
            for key, task in list(tasks.items()):
                if task.done():
                    await asyncio.gather(task, return_exceptions=True)
                    tasks.pop(key)
            try:
                for turn_id in await asyncio.to_thread(candidates, app):
                    if len(tasks) >= 4:
                        break
                    if turn_id not in tasks:
                        tasks[turn_id] = asyncio.create_task(process(app, turn_id))
            except Exception:
                logger.exception("API manager queue recovery failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.5)
            except TimeoutError:
                pass
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
