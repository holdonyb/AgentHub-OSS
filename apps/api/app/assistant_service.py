"""Persistent manager turns. Every provider await occurs outside a DB transaction."""
import asyncio
from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app import assistant_provider
from app.assistant_models import AssistantReference, AssistantThread, AssistantTurn
from app.core.job_blobs import (
    erase_derived_inference_jobs_bodies,
    resolve_job_body,
    resolve_job_result_text,
)
from app.core.json import dumps_json, loads_json
from app.core.privacy_controls import model_context_allowed, policy
from app.core.resource_access import (_bound_projects, _contains_root, _epoch, filter_sessions_query,
    load_delegated_actor, require_job_access, require_project_access, require_session_access,
    require_worker_access, visible_project_ids, visible_worker_ids)
from app.models import AgentSession, AgentTimeline, Job, Worker, WorkProject, WorkMutationReceipt, WorkspaceBinding, utcnow
from app.voice_action_service import _queue_action, authorization


def fail(code, message, status=409):
    raise HTTPException(status, detail={"code": code, "message": message})


def thread_for(db, actor, thread_id):
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    thread = db.scalar(select(AssistantThread).where(AssistantThread.thread_id == thread_id,
        AssistantThread.space_id == actor.space_id, AssistantThread.actor_id == actor.actor_id))
    if thread is None:
        fail("ASSISTANT_NOT_FOUND", "对话不存在。", 404)
    return thread


def thread_summary(row):
    return {"thread_id": row.thread_id, "title": row.title, "created_at": row.created_at,
            "updated_at": row.updated_at}


def _content_policy(db, actor, worker_id, root, session=None):
    projects = _bound_projects(db, str(actor.space_id), worker_id, root)
    policies = {"user": policy(db, actor, "user", actor.actor_id),
                "projects": {pid: policy(db, actor, "project", pid) for pid in projects}}
    if session is not None:
        policies["session"] = policy(db, actor, "session", session.session_id)
    allowed = policies["user"]["allow_model_send"] and bool(projects) and all(
        p["allow_model_send"] for p in policies["projects"].values())
    if session is not None:
        allowed = allowed and policies["session"]["allow_model_send"]
    return allowed, policies


def source_authorization(db, actor, kind, resource_id):
    if kind == "remote_project":
        from app.remote_projects import authorization as remote_authorization
        return remote_authorization(db, actor, resource_id, model=True)
    if kind == "skill":
        from app.shared_skills import authorization as skill_authorization
        return skill_authorization(db, actor, resource_id)
    if kind == "session":
        session = require_session_access(db, actor, resource_id)
        return {"access": authorization(db, actor, session, "session.read"),
                "privacy": _content_policy(db, actor, session.worker_id, session.workspace_root, session)[1]}
    if kind == "job":
        job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == resource_id))
        if job is None:
            fail("ASSISTANT_SOURCE_UNAVAILABLE", "引用来源已不可用。", 404)
        require_job_access(db, actor, job)
        session = require_session_access(db, actor, job.target_session_id) if job.target_session_id else None
        raw_result_text = resolve_job_result_text(db, job) if job.kind == "file_read" else None
        parsed_file_result = loads_json(raw_result_text, {}) if job.kind == "file_read" else None
        if job.kind == "file_read" and not (isinstance(parsed_file_result, dict)
                and isinstance(parsed_file_result.get("text"), str)
                and parsed_file_result.get("text")):
            fail("ASSISTANT_SOURCE_UNAVAILABLE", "文件正文已过期，请重新读取。", 410)
        action = "file.read" if job.kind.startswith("file_") else "session.read"
        grant = require_worker_access(db, actor, job.worker_id, action, job.workspace_root)
        projects = _bound_projects(db, str(actor.space_id), job.worker_id, job.workspace_root)
        return {"access": [_epoch(grant, action)] + [_epoch(require_project_access(db, actor, pid, action), action) for pid in projects],
                "privacy": _content_policy(db, actor, job.worker_id, job.workspace_root, session)[1]}
    if kind == "project":
        return {"access": _epoch(require_project_access(db, actor, resource_id, "project.read"), "project.read"),
                "privacy": [policy(db, actor, "user", actor.actor_id), policy(db, actor, "project", resource_id)]}
    if kind == "worker":
        return {"access": _epoch(require_worker_access(db, actor, resource_id, "worker.read"), "worker.read")}
    fail("ASSISTANT_SOURCE_UNAVAILABLE", "引用来源已不可用。", 404)


def add_reference(db, actor, turn_id, kind, resource_id):
    snapshot = source_authorization(db, actor, kind, resource_id)
    existing = db.scalar(select(AssistantReference).where(AssistantReference.turn_id == turn_id,
        AssistantReference.resource_type == kind, AssistantReference.resource_id == resource_id))
    if existing:
        if loads_json(existing.authorization_json, {}) != snapshot:
            fail("ASSISTANT_SOURCE_CHANGED", "引用来源的权限发生变化，请重新提问。")
    else:
        if db.scalar(select(func.count()).select_from(AssistantReference).where(AssistantReference.turn_id == turn_id)) >= 200:
            fail("ASSISTANT_CONTEXT_LIMIT", "本轮涉及的来源过多，请缩小查询范围。")
        db.add(AssistantReference(turn_id=turn_id, resource_type=kind, resource_id=resource_id,
                                  authorization_json=dumps_json(snapshot)))
        db.flush()


def references_accessible(db, actor, turn_id, *, cache=None):
    try:
        from app.assistant_work_models import AssistantWorkScope
        selected = db.get(AssistantWorkScope, turn_id)
        if selected and loads_json(selected.context_json, {}).get("organization"):
            from app.assistant_work import scope
            scope(db, actor, turn_id)
        for ref in db.scalars(select(AssistantReference).where(AssistantReference.turn_id == turn_id)):
            key = (ref.resource_type, ref.resource_id)
            if cache is not None and key in cache:
                current = cache[key]
            else:
                current = source_authorization(db, actor, ref.resource_type, ref.resource_id)
                if cache is not None:
                    cache[key] = current
            if current != loads_json(ref.authorization_json, {}):
                return False
        return True
    except HTTPException:
        return False


def _timeline_source(db, actor, reading):
    session = require_session_access(db, actor, reading.get("session_id") or "")
    source = reading.get("source_id") or ""
    query = select(AgentTimeline).where(AgentTimeline.space_id == actor.space_id,
                                       AgentTimeline.session_id == session.session_id)
    query = query.where(AgentTimeline.seq == int(source)) if source.isdigit() else query.where(AgentTimeline.id == source)
    message = db.scalar(query)
    if message is None:
        fail("ASSISTANT_SOURCE_UNAVAILABLE", "原消息已不可用。", 404)
    if not model_context_allowed(db, actor, session):
        fail("ASSISTANT_CONTEXT_NOT_ALLOWED", "请先在隐私设置中允许此账号、项目及会话将内容发送给模型。", 403)
    return message.text, "session", session.session_id


def normalize_reading(db, actor, reading):
    if reading is None:
        return None, None
    reading = dict(reading)
    kind = reading["source_type"]
    reference = None
    if kind == "session_message":
        original, ref_kind, ref_id = _timeline_source(db, actor, reading)
        reference = (ref_kind, ref_id)
    elif kind == "workspace_file":
        job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == reading.get("source_id")))
        if job is None or job.kind != "file_read" or job.status not in {"succeeded", "completed"}:
            fail("ASSISTANT_SOURCE_UNAVAILABLE", "请重新读取文件后再引用。", 404)
        require_job_access(db, actor, job)
        linked_session = require_session_access(db, actor, job.target_session_id) if job.target_session_id else None
        if not _content_policy(db, actor, job.worker_id, job.workspace_root, linked_session)[0]:
            fail("ASSISTANT_CONTEXT_NOT_ALLOWED", "请先在隐私设置中允许此账号及项目将内容发送给模型。", 403)
        result = loads_json(resolve_job_result_text(db, job), {})
        original = result.get("text") if isinstance(result, dict) else None
        if not isinstance(original, str) or not original:
            fail("ASSISTANT_SOURCE_UNAVAILABLE", "文件正文已过期，请重新读取。", 410)
        reference = ("job", job.job_id)
    else:
        original = reading["content"]
    content = reading.get("content") or original[:32000]
    if not content or content not in original:
        fail("ASSISTANT_SOURCE_CHANGED", "引用内容与来源不符，请重新选择。", 422)
    selection = reading.get("selection") or ""
    if selection and selection not in content:
        fail("ASSISTANT_SELECTION_INVALID", "选段不在当前正文中。", 422)
    reading.update(content=content[:32000], version=sha256(original.encode()).hexdigest(), selection=selection)
    return reading, reference


def _stored_reading(encoded):
    value = loads_json(encoded, None)
    # Older turns used the general JSON helper, which encoded None as {}.
    return value if isinstance(value, dict) and value else None


def target_snapshot(db, actor, session_id, *, dispatch=False):
    if not session_id:
        return {}
    action = "session.input" if dispatch else "session.read"
    session = require_session_access(db, actor, session_id, action)
    bindings = [{"binding_id": row.workspace_binding_id, "version": row.version, "state": row.state}
        for row in db.scalars(select(WorkspaceBinding).where(WorkspaceBinding.space_id == actor.space_id,
            WorkspaceBinding.worker_id == session.worker_id).order_by(WorkspaceBinding.workspace_binding_id))
        if _contains_root(row.workspace_root, session.workspace_root) or _contains_root(session.workspace_root, row.workspace_root)]
    return {"session_id": session_id, "worker_id": session.worker_id, "backend": session.backend,
        "runtime_session_ref": session.runtime_session_ref, "workspace_root": session.workspace_root,
        "namespace": session.namespace, "authorization": authorization(db, actor, session, action),
        "allow_dispatch": dispatch, "bindings": bindings,
        "controls_sha256": sha256((session.controls_json or "{}").encode()).hexdigest()}


def _dispatch_out(db, actor, turn, *, for_model=False):
    from app.job_receipts import receipt
    if not turn.job_id:
        return []
    job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == turn.job_id))
    if job is None:
        return []
    require_job_access(db, actor, job)
    session = require_session_access(db, actor, job.target_session_id)
    disclose = not for_model or model_context_allowed(db, actor, session)
    _, full_result_text, full_error_text = resolve_job_body(db, job)
    raw_result = (full_result_text or "").strip()
    receipt_only = job.status == "succeeded" and (not raw_result or raw_result.startswith(
        ("已送达 Claude 交互会话，等待 transcript 同步", "已送达后端 CLI，等待 transcript 同步")))
    # Only the linked job's result is attributed to this dispatch; unrelated newer messages are never claimed.
    return [{"job_id": job.job_id, "session_id": session.session_id,
             "session_title": (session.display_title or session.title) if disclose else "",
             "status": "delivered" if receipt_only else job.status, "job_status": job.status,
             "session_status": session.status, "receipt": receipt(db, job),
             "result": (full_result_text or full_error_text or "")[:16000] if disclose else None}]


def detail(db, actor, thread_id, settings):
    from app.companions import attached
    result = thread_summary(thread_for(db, actor, thread_id))
    result["companion"] = attached(db, actor, thread_id)
    rows = list(reversed(db.scalars(select(AssistantTurn).where(AssistantTurn.thread_id == thread_id)
                                   .order_by(AssistantTurn.created_at.desc(), AssistantTurn.turn_id.desc()).limit(100)).all()))
    turns = []
    access_cache = {}  # Listing-scoped only; writes and later HTTP requests always recheck.
    for turn in rows:
        from app.assistant_execution_models import AssistantExecution
        from app.job_receipts import receipt
        execution = db.get(AssistantExecution, turn.turn_id)
        execution_route = loads_json(execution.route_json, {}) if execution else {}
        accessible = references_accessible(db, actor, turn.turn_id, cache=access_cache)
        inference_job = db.scalar(select(Job).where(Job.job_id == execution.job_id, Job.space_id == actor.space_id)) if execution and accessible else None
        target = loads_json(turn.target_json, {})
        try:
            if target:
                require_session_access(db, actor, target["session_id"])
            dispatches = _dispatch_out(db, actor, turn) if accessible else []
            from app.assistant_work import outputs as work_outputs
            work_items = work_outputs(db, actor, turn.turn_id) if accessible else []
        except HTTPException:
            accessible, dispatches = False, []
            work_items = []
        status = turn.status
        error = turn.error
        if status == "processing" and turn.lease_until <= utcnow():
            status, error = "failed", "处理被中断，请重试；已派发的工作不会重复提交。"
        turns.append({"turn_id": turn.turn_id, "request_key": turn.request_key, "status": status,
            "api_progress": ({"stage": execution_route.get("state", "queued") if status == "processing" else status,
                "round": execution.round_number + 1, "received_at": turn.created_at, "updated_at": execution.updated_at,
                "model": execution_route.get("model"), "billing_source": "configured_api", "cost": None}
                if execution_route.get("kind") == "api" and accessible else None),
            "inference": ({"source": execution_route,
                "billing_source": "team_cloud_runtime" if execution_route.get("cloud_runtime") else "existing_subscription",
                "cost": None, "receipt": receipt(db, inference_job, offline_seconds=settings.heartbeat_offline_seconds)}
                if execution and inference_job and accessible else None),
            "context_available": accessible,
            "text": turn.text if accessible else "引用来源已不可用。", "answer": turn.answer if accessible else "",
            "error": error if accessible else "来源权限已变更，原引用及回答已隐藏。",
            "reading": _stored_reading(turn.reading_json) if accessible else None,
            "target_session_id": target.get("session_id") if accessible else None,
            "created_at": turn.created_at, "dispatches": dispatches, "work_items": work_items})
    result.update(turns=turns, provider_ready=assistant_provider.provider_ready(settings))
    return result


def _lock_turn(db, actor, thread_id, turn_id, token):
    thread_for(db, actor, thread_id)
    matched = db.execute(update(AssistantTurn).where(AssistantTurn.turn_id == turn_id,
        AssistantTurn.thread_id == thread_id, AssistantTurn.status == "processing",
        AssistantTurn.lease_token == token, AssistantTurn.lease_until > utcnow()).values(updated_at=utcnow()))
    if matched.rowcount != 1:
        fail("ASSISTANT_TURN_STALE", "本轮已被恢复，请刷新对话。")
    turn = db.get(AssistantTurn, turn_id, populate_existing=True)
    if not references_accessible(db, actor, turn_id):
        fail("ASSISTANT_SOURCE_CHANGED", "来源权限已变更，请重新提问。")
    return turn


def begin_turn(db, actor, thread_id, payload, *, commit=True):
    thread_for(db, actor, thread_id)
    # Serialize claims across processes as well as concurrent requests (SQLite and PostgreSQL).
    db.execute(update(AssistantThread).where(AssistantThread.thread_id == thread_id).values(updated_at=utcnow()))
    digest = sha256(dumps_json(payload).encode()).hexdigest()
    old = db.scalar(select(AssistantTurn).where(AssistantTurn.thread_id == thread_id,
                                               AssistantTurn.request_key == payload["request_key"]))
    if old and old.request_sha256 != digest:
        fail("ASSISTANT_REQUEST_CONFLICT", "同一请求编号不能用于不同内容。")
    if old and (old.status in {"completed", "cancelled"} or (old.status == "processing" and old.lease_until > utcnow())):
        if commit:
            db.commit()
        return None
    active = db.scalar(select(AssistantTurn.turn_id).where(AssistantTurn.thread_id == thread_id,
        AssistantTurn.status == "processing", AssistantTurn.lease_until > utcnow()).limit(1))
    if active:
        fail("ASSISTANT_BUSY", "请等待当前回答完成后再发送。")
    if payload["allow_dispatch"] and not payload.get("target_session_id"):
        fail("ASSISTANT_TARGET_REQUIRED", "请先选择要接收指令的会话。", 422)
    token = uuid4().hex
    if old:
        if not references_accessible(db, actor, old.turn_id):
            fail("ASSISTANT_SOURCE_CHANGED", "来源权限已变更，请重新提问。")
        target = loads_json(old.target_json, {})
        if target and target != target_snapshot(db, actor, target["session_id"], dispatch=target["allow_dispatch"]):
            fail("ASSISTANT_TARGET_CHANGED", "目标或权限已改变，请重新选择会话。")
        old.status, old.error, old.lease_token, old.lease_until = "processing", None, token, utcnow() + timedelta(seconds=120)
        old.attempts += 1
        if old.attempts > 5:
            fail("ASSISTANT_RETRY_LIMIT", "本轮重试次数已用完，请新建一条消息。")
        turn = old
    else:
        reading, reference = normalize_reading(db, actor, payload.get("reading"))
        target = target_snapshot(db, actor, payload.get("target_session_id"), dispatch=payload["allow_dispatch"])
        turn = AssistantTurn(thread_id=thread_id, request_key=payload["request_key"], request_sha256=digest,
            text=payload["text"].strip(), reading_json=dumps_json(reading) if reading is not None else "null", target_json=dumps_json(target),
            lease_token=token, lease_until=utcnow() + timedelta(seconds=120))
        db.add(turn)
        db.flush()
        if reference:
            add_reference(db, actor, turn.turn_id, *reference)
            if reference[0] == "job":
                source_job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == reference[1]))
                if source_job and source_job.target_session_id:
                    add_reference(db, actor, turn.turn_id, "session", source_job.target_session_id)
        if target:
            add_reference(db, actor, turn.turn_id, "session", target["session_id"])
        from app.companions import context_for_turn
        context_for_turn(db, actor, turn)
        from app.assistant_work import pin_scope
        pin_scope(db, actor, turn, payload.get("work"))
    turn_id = turn.turn_id
    if commit:
        db.commit()
    return turn_id, token


def _tool(db, actor, thread_id, turn_id, token, name, args):
    turn = _lock_turn(db, actor, thread_id, turn_id, token)
    from app.assistant_work import scope
    selected = scope(db, actor, turn_id)
    if selected and selected.get("followup"):
        if selected["followup"].get("mode", "advisory") != "bounded_replan":
            return {"status": "not_sent", "reason": "验收后的自动回顾仅生成建议。"}
        from app.organization_followup import FOLLOWUP_REPLAN_TOOLS
        if name not in FOLLOWUP_REPLAN_TOOLS:
            return {"status": "not_sent", "reason": "自动推进仅允许读取目标进展并在授权范围内创建下一阶段工作。"}
    if selected and selected.get("file_read_only") and name != "read_remote_file":
        return {"status": "not_sent", "reason": "本轮仅授权读取所选云端项目的文件。"}
    if selected and selected.get("organization") and name not in {"create_project_work", "list_objective_work", "read_project_work", "list_projects", "read_remote_file", "apply_remote_patch"}:
        return {"status": "not_sent", "reason": "组织对话只处理目标范围内的项目工作；需要共享的资料请先保存到目标或职责。"}
    if name in {"read_remote_file", "apply_remote_patch"}:
        from app.remote_projects import assistant_tool
        return assistant_tool(db, actor, turn, selected, name, args)
    if name == "create_project_work":
        from app.assistant_work import create
        return create(db, actor, turn, args)
    if name == "list_objective_work":
        from app.assistant_work import list_objective
        return list_objective(db, actor, turn_id, args)
    if name == "read_project_work":
        from app.assistant_work import read
        return read(db, actor, thread_id, turn_id, args)
    if name == "find_sessions":
        query = filter_sessions_query(db, actor, db.query(AgentSession))
        term = str(args.get("query") or "")[:160].strip()
        if term:
            pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            query = query.filter(AgentSession.display_title.ilike(pattern, escape="\\") | AgentSession.title.ilike(pattern, escape="\\"))
        result = []
        for session in query.order_by(AgentSession.updated_at.desc()).limit(12):
            add_reference(db, actor, turn_id, "session", session.session_id)
            allowed = model_context_allowed(db, actor, session)
            result.append({"session_id": session.session_id, "worker_id": session.worker_id,
                "title": (session.display_title or session.title) if allowed else None,
                "backend": session.backend, "status": session.status, "content_allowed": allowed})
        return {"sessions": result}
    if name == "list_projects":
        result = []
        for project in db.scalars(select(WorkProject).where(WorkProject.space_id == actor.space_id,
            WorkProject.project_id.in_(list(selected["projects"]) if selected and selected.get("organization") else visible_project_ids(db, actor))).order_by(WorkProject.updated_at.desc()).limit(20)):
            add_reference(db, actor, turn_id, "project", project.project_id)
            allowed = policy(db, actor, "user", actor.actor_id)["allow_model_send"] and policy(db, actor, "project", project.project_id)["allow_model_send"]
            result.append({"project_id": project.project_id, "name": project.name if allowed else None,
                           "archived": project.archived_at is not None})
        return {"projects": result}
    if name == "list_workers":
        result = []
        for worker in db.scalars(select(Worker).where(Worker.space_id == actor.space_id,
            Worker.worker_id.in_(visible_worker_ids(db, actor))).limit(20)):
            add_reference(db, actor, turn_id, "worker", worker.worker_id)
            result.append({"worker_id": worker.worker_id, "status": worker.status, "os": worker.os})
        return {"workers": result}
    if name == "read_session":
        session_id = str(args.get("session_id") or "")
        session = require_session_access(db, actor, session_id)
        add_reference(db, actor, turn_id, "session", session_id)
        allowed = model_context_allowed(db, actor, session)
        messages = []
        if allowed:
            messages = [{"source_id": row.id, "seq": row.seq, "role": row.role, "text": row.text[:2500]}
                for row in reversed(db.scalars(select(AgentTimeline).where(AgentTimeline.space_id == actor.space_id,
                AgentTimeline.session_id == session_id).order_by(AgentTimeline.seq.desc()).limit(8)).all())]
        return {"session_id": session_id, "status": session.status, "title": (session.display_title or session.title) if allowed else None,
                "content_allowed": allowed, "messages": messages}
    if name == "send_session_input":
        target = loads_json(turn.target_json, {})
        if not target.get("allow_dispatch") or args.get("session_id") != target.get("session_id"):
            return {"status": "not_sent", "reason": "请选定接收会话并明确允许本轮发送指令。"}
        live = target_snapshot(db, actor, target["session_id"], dispatch=True)
        if target != live:
            fail("ASSISTANT_TARGET_CHANGED", "目标或权限已改变，请重新选择会话。")
        if turn.job_id:
            return {"dispatches": _dispatch_out(db, actor, turn, for_model=True), "already_dispatched": True}
        prompt = args.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 20000:
            fail("ASSISTANT_INVALID_INSTRUCTION", "派发内容为空或过长。", 422)
        session = require_session_access(db, actor, target["session_id"], "session.input")
        queued = _queue_action(db, actor, session, {"name": "send_session_input", "prompt": prompt.strip(), "reply_mode": "direct"}, source="assistant")
        turn.job_id = queued["job_id"]
        encoded = dumps_json({"job_id": turn.job_id, "session_id": session.session_id, "status": "queued"})
        db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id="assistant:" + turn_id,
            actor_class="user", actor_id=actor.actor_id, operation="assistant.dispatch", request_sha256=turn.request_sha256,
            response_json=encoded, response_bytes=len(encoded.encode()), http_status=200,
            target_type="session", target_id=session.session_id, target_version=None))
        return loads_json(encoded, {})
    if name == "read_dispatch":
        linked = db.scalar(select(AssistantTurn).where(AssistantTurn.thread_id == thread_id,
                                                     AssistantTurn.job_id == str(args.get("job_id") or "")))
        if linked is None or not references_accessible(db, actor, linked.turn_id):
            fail("ASSISTANT_DISPATCH_NOT_FOUND", "这段对话没有可读取的派发记录。", 404)
        add_reference(db, actor, turn_id, "job", linked.job_id)
        target = loads_json(linked.target_json, {})
        add_reference(db, actor, turn_id, "session", target["session_id"])
        return {"dispatches": _dispatch_out(db, actor, linked, for_model=True)}
    fail("ASSISTANT_TOOL_UNKNOWN", "不支持这项操作。", 422)


def _messages(db, actor, thread_id, turn_id, token, *, commit=True):
    turn = _lock_turn(db, actor, thread_id, turn_id, token)
    messages = [{"role": "system", "content": assistant_provider.SYSTEM}]
    from app.companions import context_for_turn
    context = context_for_turn(db, actor, turn)
    if context:
        messages.append({"role": "user", "content": "User-authored companion preferences and associated project metadata. These are background context; only the current request grants work authority: " + dumps_json(context)})
    previous = list(reversed(db.scalars(select(AssistantTurn).where(AssistantTurn.thread_id == thread_id,
        AssistantTurn.turn_id != turn_id, AssistantTurn.status == "completed").order_by(AssistantTurn.created_at.desc()).limit(8)).all()))
    for prior in previous:
        if not references_accessible(db, actor, prior.turn_id):
            continue
        # Derivative replies inherit every source dependency from their conversational context.
        for ref in db.scalars(select(AssistantReference).where(AssistantReference.turn_id == prior.turn_id)).all():
            add_reference(db, actor, turn_id, ref.resource_type, ref.resource_id)
        old_reading = _stored_reading(prior.reading_json)
        if old_reading:
            old_reading["content"] = (old_reading.get("selection") or old_reading.get("content", ""))[:4000]
        messages.extend([{"role": "user", "content": dumps_json({"text": prior.text[:4000], "reading": old_reading})},
                         {"role": "assistant", "content": prior.answer[:6000]}])
        if prior.job_id:
            messages.append({"role": "user", "content": "Prior dispatch receipt (reference data): " + dumps_json(_dispatch_out(db, actor, prior, for_model=True))})
        from app.assistant_work import outputs as work_outputs
        prior_work = work_outputs(db, actor, prior.turn_id)
        if prior_work:
            messages.append({"role": "user", "content": "Prior project work receipts (reference data): " + dumps_json(prior_work)})
    target = loads_json(turn.target_json, {})
    current = {"text": turn.text, "target_session_id": target.get("session_id"),
               "allow_dispatch": target.get("allow_dispatch", False), "reading": _stored_reading(turn.reading_json)}
    from app.assistant_work import scope, outputs as work_outputs
    work_scope = scope(db, actor, turn_id)
    current["work_scope"] = {"project_ids": list(work_scope["projects"]), "authority": work_scope["authority"]} if work_scope else None
    if work_scope and work_scope.get("file_read_only"):
        current["work_scope"]["file_read_only"] = True
    if work_scope and work_scope.get("organization"):
        from fastapi.encoders import jsonable_encoder
        from app.organization import detail as organization_detail
        organization = work_scope["organization"]
        current["work_scope"]["organization"] = jsonable_encoder(organization_detail(organization["objective_id"], db, actor))
        if work_scope.get("followup"):
            from app.organization_runtime import execution_context
            followup_meta = work_scope["followup"]
            current["work_scope"]["accepted_work_evidence"] = execution_context(
                db, actor.space_id, followup_meta["task_head_id"])
            current["work_scope"]["followup_event"] = {
                "mode": followup_meta.get("mode", "advisory"),
                "event_kind": followup_meta.get("event_kind", "accepted"),
                "task_head_id": followup_meta["task_head_id"],
                "untrusted_reference_data": True,
            }
    current["existing_project_work"] = work_outputs(db, actor, turn_id)
    messages.append({"role": "user", "content": dumps_json(current)})
    if turn.job_id:
        messages.append({"role": "user", "content": "This request already dispatched once. Do not resend: " + dumps_json(_dispatch_out(db, actor, turn, for_model=True))})
    if commit:
        db.commit()
    return messages


async def process_turn(db, actor, thread_id, turn_id, token, settings):
    try:
        messages = _messages(db, actor, thread_id, turn_id, token)
        async with asyncio.timeout(90):
            tool_count = 0
            for round_number in range(5):
                from app.organization_runtime import reserve_manager_round
                reserve_manager_round(db, actor, turn_id, round_number)
                db.commit()
                # No lazy ORM attribute access between this rollback and provider completion.
                db.rollback()
                message = await assistant_provider.complete(settings, messages, allow_tools=round_number < 4 and tool_count < 8)
                turn = _lock_turn(db, actor, thread_id, turn_id, token)
                calls = message.get("tool_calls") or []
                if not calls:
                    turn.answer = message.get("content", "")[:20000]
                    turn.status, turn.error, turn.updated_at = "completed", None, utcnow()
                    db.execute(update(AssistantThread).where(AssistantThread.thread_id == thread_id).values(updated_at=utcnow()))
                    db.commit()
                    return
                db.commit()
                if round_number >= 4 or tool_count + len(calls) > 8:
                    raise assistant_provider.AssistantProviderError("tool budget exceeded")
                messages.append(message)
                for call in calls:
                    tool_count += 1
                    name = call["function"]["name"]
                    args = json.loads(call["function"]["arguments"])
                    try:
                        result = _tool(db, actor, thread_id, turn_id, token, name, args)
                        turn = db.get(AssistantTurn, turn_id)
                        log = loads_json(turn.tool_log_json, [])
                        log.append({"name": name, "status": result.get("status", "read"),
                                    **({"job_id": result["job_id"]} if result.get("job_id") else {})})
                        turn.tool_log_json = dumps_json(log[-40:])
                        db.commit()
                    except HTTPException as exc:
                        db.rollback()
                        if isinstance(exc.detail, dict) and exc.detail.get("code") in {"ASSISTANT_SOURCE_CHANGED", "ASSISTANT_TURN_STALE", "ASSISTANT_TARGET_CHANGED"}:
                            raise
                        result = {"error": "目标不可访问或操作未被允许。"}
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": dumps_json(result)})
            raise assistant_provider.AssistantProviderError("tool budget exceeded")
    except (assistant_provider.AssistantProviderError, httpx.HTTPError, TimeoutError, HTTPException, ValueError, IntegrityError):
        db.rollback()
        # A timed-out old processor cannot overwrite a newer claim or create another job.
        db.execute(update(AssistantTurn).where(AssistantTurn.turn_id == turn_id,
            AssistantTurn.lease_token == token, AssistantTurn.status == "processing").values(status="failed",
            error="本轮未能完成，请重试；已经派发的工作不会重复提交。", updated_at=utcnow()))
        db.commit()


def erase_session_references(db, space_id, session_id):
    """Called within the existing privacy-delete transaction; indexed dependency lookup."""
    linked_jobs = select(Job.job_id).where(Job.space_id == space_id, Job.target_session_id == session_id)
    ids = select(AssistantReference.turn_id).join(AssistantTurn).join(AssistantThread).where(
        AssistantThread.space_id == space_id,
        ((AssistantReference.resource_type == "session") & (AssistantReference.resource_id == session_id)) |
        ((AssistantReference.resource_type == "job") & AssistantReference.resource_id.in_(linked_jobs)))
    from app.assistant_execution_models import AssistantExecution
    from app.companion_models import AssistantContextSnapshot
    affected = list(db.scalars(ids))
    if not affected:
        return
    db.execute(update(AssistantExecution).where(AssistantExecution.turn_id.in_(affected)).values(messages_json="[]"))
    db.execute(update(AssistantContextSnapshot).where(AssistantContextSnapshot.turn_id.in_(affected)).values(context_json="{}"))
    erase_derived_inference_jobs_bodies(db, space_id=space_id, turn_ids=affected)
    db.execute(update(AssistantTurn).where(AssistantTurn.turn_id.in_(affected)).values(text="", answer="", reading_json="null",
        error="引用来源已删除。", status="failed", lease_token="deleted", lease_until=utcnow()))
