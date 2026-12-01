"""Preview first, then commit exactly once against the same target and grant epochs."""
from datetime import timedelta
from hashlib import sha256
import hmac
import secrets

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.deps import Actor
from app.core.json import dumps_json, loads_json
from app.core.resource_access import (
    _bound_projects, _contains_root, _epoch, load_delegated_actor,
    require_project_access, require_session_access, require_worker_access,
)
from app.models import AgentSession, Worker, WorkProject, WorkspaceBinding, WorkMutationReceipt, utcnow
from app.routers import sessions as session_routes
from app.voice_action_models import VoiceActionContext, VoiceActionPreview


def fail(code: str, message: str, status: int = 409):
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


def _context_query(actor: Actor, context_id: str):
    return select(VoiceActionContext).where(VoiceActionContext.space_id == actor.space_id,
        VoiceActionContext.actor_id == actor.actor_id, VoiceActionContext.context_id == context_id)


def lock_context(db: Session, actor: Actor, context_id: str, revision: int, session_id: str | None,
                 *, invalidate: bool = False) -> VoiceActionContext:
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    row = db.scalar(_context_query(actor, context_id).execution_options(populate_existing=True))
    if row is None:
        row = VoiceActionContext(space_id=actor.space_id, actor_id=actor.actor_id, context_id=context_id,
            target_revision=revision, session_id=None if invalidate else session_id)
        db.add(row)
        db.flush()
        return row
    if revision < row.target_revision or (not invalidate and revision == row.target_revision
            and row.session_id is not None and row.session_id != session_id):
        fail("VOICE_TARGET_CHANGED", "The voice target changed. Create a new preview.")
    # This conditional write serializes invalidation and commit on the same context.
    old_revision = row.target_revision
    next_session = None if invalidate else session_id
    changed = db.execute(update(VoiceActionContext).where(VoiceActionContext.id == row.id,
        VoiceActionContext.target_revision == old_revision).values(target_revision=revision,
        session_id=next_session, updated_at=utcnow()).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        fail("VOICE_TARGET_CHANGED", "The voice target changed. Create a new preview.")
    db.refresh(row)
    return row


def resolve_target(db: Session, actor: Actor, session_id: str, project_id: str | None = None,
                   *, action: str = "session.read"):
    session = require_session_access(db, actor, session_id, action)
    db.refresh(session)
    bindings = [binding for binding in db.scalars(select(WorkspaceBinding).where(
        WorkspaceBinding.space_id == actor.space_id, WorkspaceBinding.worker_id == session.worker_id,
        WorkspaceBinding.state == "active")) if _contains_root(binding.workspace_root, session.workspace_root)]
    if project_id:
        bindings = [binding for binding in bindings if binding.project_id == project_id]
    if len(bindings) != 1:
        fail("VOICE_TARGET_AMBIGUOUS", "Select a session with one prepared project workspace before using voice actions.")
    binding = bindings[0]
    require_project_access(db, actor, binding.project_id, action)
    project = db.scalar(select(WorkProject).where(WorkProject.space_id == actor.space_id,
        WorkProject.project_id == binding.project_id))
    worker = db.scalar(select(Worker).where(Worker.space_id == actor.space_id, Worker.worker_id == session.worker_id))
    current = load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    target = {"space_id": actor.space_id, "space_name": current.space.name,
        "worker_id": session.worker_id, "worker_name": worker.machine_name,
        "project_id": project.project_id, "project_name": project.name,
        "session_id": session.session_id, "session_title": session.display_title or session.title,
        "binding_id": binding.workspace_binding_id, "binding_version": binding.version,
        "workspace_root": session.workspace_root, "backend": session.backend,
        "namespace": session.namespace, "runtime_session_ref": session.runtime_session_ref}
    return session, target


def authorization(db: Session, actor: Actor, session: AgentSession, action: str) -> dict:
    current = load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    worker = require_worker_access(db, actor, session.worker_id, action, session.workspace_root)
    grants = [_epoch(worker, action)]
    for project_id in _bound_projects(db, str(actor.space_id), session.worker_id, session.workspace_root):
        grants.append(_epoch(require_project_access(db, actor, project_id, action), action))
    return {"role": current.space_role, "membership_id": current.space_membership.id, "grants": grants}


def public_target(target: dict) -> dict:
    return {key: target[key] for key in ("space_id", "space_name", "worker_id", "worker_name",
        "project_id", "project_name", "session_id", "session_title")}


def normalize_actions(decision: object, session_id: str) -> list[dict]:
    calls = decision.get("tool_calls", []) if isinstance(decision, dict) else []
    if not isinstance(calls, list) or len(calls) > 4:
        fail("VOICE_PLAN_INVALID", "The voice plan could not be validated.", 422)
    actions = []
    for call in calls:
        if not isinstance(call, dict) or call.get("name") not in {"read_session_state", "send_session_input", "create_btw"}:
            fail("VOICE_MANUAL_APPROVAL_REQUIRED", "Open the session approval to review and answer it yourself.", 422)
        name, args = call["name"], call.get("arguments", {})
        allowed = {"session_id"} | ({"prompt", "reply_mode"} if name == "send_session_input" else {"prompt", "title"} if name == "create_btw" else set())
        if not isinstance(args, dict) or set(args) - allowed or args.get("session_id", session_id) != session_id:
            fail("VOICE_TARGET_CHANGED", "The proposed action does not match the selected session.", 422)
        action = {"name": name, "session_id": session_id}
        if name != "read_session_state":
            prompt = args.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 20000:
                fail("VOICE_PLAN_INVALID", "The proposed message is empty or too long.", 422)
            action["prompt"] = prompt.strip()
        if name == "send_session_input":
            mode = args.get("reply_mode", "direct")
            if mode not in {"direct", "plan"}:
                fail("VOICE_PLAN_INVALID", "The proposed reply mode is invalid.", 422)
            action["reply_mode"] = mode
        if name == "create_btw":
            title = args.get("title", "")
            if not isinstance(title, str) or len(title) > 240:
                fail("VOICE_PLAN_INVALID", "The proposed title is invalid.", 422)
            action["title"] = title
        actions.append(action)
    return actions


def save_preview(db: Session, actor: Actor, *, context_id: str, target_revision: int,
                 session_id: str, project_id: str | None, decision: object, initial_authorization: dict,
                 initial_target: dict) -> dict:
    actions = normalize_actions(decision, session_id)
    writes = any(action["name"] != "read_session_state" for action in actions)
    lock_context(db, actor, context_id, target_revision, session_id)
    session, target = resolve_target(db, actor, session_id, project_id,
        action="session.input" if writes else "session.read")
    # Recheck the pre-provider read epoch too: revoke/regrant while planning must fail.
    if initial_authorization != authorization(db, actor, session, "session.read") or initial_target != target:
        fail("VOICE_PREVIEW_STALE", "The target or its permissions changed. Create a new preview.")
    epoch = authorization(db, actor, session, "session.input" if writes else "session.read")
    db.execute(delete(VoiceActionPreview).where(VoiceActionPreview.expires_at < utcnow(),
        VoiceActionPreview.committed_mutation_id.is_(None)))
    token = secrets.token_urlsafe(32)
    preview = VoiceActionPreview(space_id=actor.space_id, actor_id=actor.actor_id,
        context_id=context_id, target_revision=target_revision, target_json=dumps_json(target),
        authorization_json=dumps_json(epoch), actions_json=dumps_json(actions),
        confirmation_sha256=sha256(token.encode()).hexdigest(), expires_at=utcnow() + timedelta(minutes=5))
    db.add(preview)
    db.flush()
    result = {"schema": "voice-actions.preview.v1", "preview_id": preview.preview_id,
        "context_id": context_id, "target_revision": target_revision, "target": public_target(target),
        "actions": actions, "requires_confirmation": writes, "confirmation_token": token if writes else None,
        "expires_at": preview.expires_at.isoformat() + "Z",
        "spoken_text": "请核对目标和操作内容，确认后才会提交。" if writes else
            f"当前会话状态：{session.status}。" if actions else "请说明要对当前会话执行的操作。"}
    db.commit()
    return result


def _queue_action(db: Session, actor: Actor, session: AgentSession, action: dict, *, source: str = "voice_action"):
    r = session_routes
    r._reject_unsupported_virtual_session(session, action="btw" if action["name"] == "create_btw" else "session_input")
    r._require_worker_backend(db, session)
    prompt = action["prompt"]
    controls = r._normalize_controls(loads_json(session.controls_json, {}), backend=session.backend)
    payload = {"prompt": prompt, "controls": controls, "runtime_session_ref": session.runtime_session_ref,
        "handoff_context": r._session_handoff_context(db, session),
        "timeout_seconds": r.get_settings().default_session_job_timeout_seconds}
    if action["name"] == "create_btw":
        kind = "session_btw"
        payload.update(title=action["title"], source_session_id=session.session_id,
                       source_title=payload["handoff_context"]["title"])
    else:
        kind = "session_input"
        mode, backend = action["reply_mode"], session.backend.strip().lower()
        busy = r._session_runtime_busy(session)
        native_plan = mode == "plan" and backend == "codex"
        native_goal = r._is_native_goal_command(db, session, prompt)
        if not native_goal:
            payload["prompt"] = r._goal_prompt(prompt, session.backend) if r._is_goal_command(prompt) and mode != "plan" else prompt if native_plan or mode != "plan" else r._plan_prompt(prompt, session.backend)
        payload.update(raw_prompt=prompt, reply_mode=mode, native_plan_mode=native_plan,
            controls=r._controls_for_reply_mode(session.backend, controls, mode),
            defer_until_session_ready=busy, attachments=[])
        if backend == "codex" and (mode == "direct" or native_goal):
            payload["native_turn_mode"] = "default"
        if native_goal:
            payload["native_goal_command"] = True
    job = r._create_worker_job(db=db, actor=actor, kind=kind, target_session_id=session.session_id,
        worker_id=session.worker_id, backend=session.backend, workspace_root=session.workspace_root,
        namespace=session.namespace, payload=payload)
    if kind == "session_input":
        if not busy:
            r.set_session_status(session, "queued", source="job")
        session.updated_at = utcnow()
        r.expire_superseded_pending_permissions(db, session, reason="new_session_input", superseded_by_job_id=job.job_id)
        r.upsert_timeline_items(db, session.session_id, [{"item_type": "user_message", "role": "user",
            "text": prompt, "payload": {"source": source, "job_id": job.job_id,
                "reply_mode": mode, "native_plan_mode": native_plan, "attachments": []}}], space_id=session.space_id)
        r.sync_session_from_timeline(db, session)
    r.write_event(db, space_id=actor.space_id, actor_type="user", actor_id=actor.actor_id,
        source_type="job", source_id=job.job_id, event_type="assistant.action.queued" if source == "assistant" else "voice.action.queued",
        payload={"kind": kind, "session_id": session.session_id})
    return {"name": action["name"], "status": "queued", "job_id": job.job_id}


def commit_preview(db: Session, actor: Actor, preview_id: str, payload: dict, *, retry: bool = False) -> dict:
    preview = db.scalar(select(VoiceActionPreview).where(VoiceActionPreview.preview_id == preview_id,
        VoiceActionPreview.space_id == actor.space_id, VoiceActionPreview.actor_id == actor.actor_id))
    if preview is None:
        fail("VOICE_PREVIEW_NOT_FOUND", "Voice preview not found.", 404)
    target, actions = loads_json(preview.target_json, {}), loads_json(preview.actions_json, [])
    if payload["context_id"] != preview.context_id or payload["target_revision"] != preview.target_revision or not hmac.compare_digest(
        sha256(payload["confirmation_token"].encode()).hexdigest(), preview.confirmation_sha256):
        fail("VOICE_CONFIRMATION_INVALID", "The confirmation does not match this preview.")
    # Authorization always precedes receipt replay. The receipt contains only job IDs.
    session, live_target = resolve_target(db, actor, target["session_id"], target["project_id"], action="session.input")
    current_epoch = authorization(db, actor, session, "session.input")
    digest = sha256(dumps_json({"preview_id": preview_id, **payload}).encode()).hexdigest()
    receipt = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.space_id == actor.space_id,
        WorkMutationReceipt.mutation_id == payload["mutation_id"]))
    if receipt is not None:
        if receipt.operation == "abandon_mutation":
            fail("MUTATION_ABANDONED", "This request was stopped before it committed.")
        if receipt.actor_class != "user" or receipt.actor_id != actor.actor_id or receipt.operation != "voice_actions.commit" or receipt.request_sha256 != digest:
            fail("MUTATION_ID_CONFLICT", "The request ID is already in use.")
        return loads_json(receipt.response_json, {})
    context = db.scalar(_context_query(actor, preview.context_id).execution_options(populate_existing=True))
    if context is None or context.target_revision != preview.target_revision or context.session_id != target["session_id"]:
        fail("VOICE_TARGET_CHANGED", "The voice target changed. Create a new preview.")
    lock_context(db, actor, preview.context_id, preview.target_revision, target["session_id"])
    db.refresh(preview)
    if preview.committed_mutation_id == payload["mutation_id"]:
        # Another request may have committed while this request waited on the context lock.
        db.rollback()
        return commit_preview(db, actor, preview_id, payload, retry=True)
    # Re-read ACL after acquiring the context write lock.
    session, live_target = resolve_target(db, actor, target["session_id"], target["project_id"], action="session.input")
    current_epoch = authorization(db, actor, session, "session.input")
    if live_target != target or current_epoch != loads_json(preview.authorization_json, {}):
        fail("VOICE_PREVIEW_STALE", "The target or its permissions changed. Create a new preview.")
    if preview.expires_at <= utcnow() or preview.committed_mutation_id:
        fail("VOICE_PREVIEW_EXPIRED", "This preview expired or was already confirmed. Create a new preview.")
    if not any(action["name"] != "read_session_state" for action in actions):
        fail("VOICE_CONFIRMATION_INVALID", "This preview has no action to submit.")
    results = [_queue_action(db, actor, session, action) if action["name"] != "read_session_state" else
        {"name": "read_session_state", "status": "read", "session_status": session.status} for action in actions]
    result = {"schema": "voice-actions.commit.v1", "preview_id": preview_id,
        "mutation_id": payload["mutation_id"], "status": "queued", "actions": results,
        "spoken_text": "操作已排队。请在会话中查看执行结果。"}
    encoded = dumps_json(result)
    preview.committed_mutation_id = payload["mutation_id"]
    # Once committed, retain only the target/epoch/token needed to check a replay.
    preview.actions_json = "[]"
    db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=payload["mutation_id"],
        actor_class="user", actor_id=actor.actor_id, operation="voice_actions.commit", request_sha256=digest,
        response_json=encoded, response_bytes=len(encoded.encode()), http_status=200,
        target_type="voice_preview", target_id=preview_id, target_version=preview.target_revision))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # A competing commit or abandonment won; no queued job survives this rollback.
        if retry:
            raise
        return commit_preview(db, actor, preview_id, payload, retry=True)
    return result
