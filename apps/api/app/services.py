from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import threading
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import object_session

from app.core.audit import write_event
from app.core.config import get_settings
from app.core.file_job_retention import FILE_JOB_KINDS, _jobs_has_body_pruned_at, _strip_body
from app.core.job_blobs import (
    COLD_MASK_ERROR,
    _extract_known_cold_mask,
    resolve_job_body,
)
from app.core.json import dumps_json, loads_json
from app.core.session_state import ensure_session_state, set_session_status
from app.models import AgentArtifact, AgentPermission, AgentSession, AgentTask, AgentTaskExecution, AgentTimeline, Event, Job, Memory, ProviderSnapshot, Schedule, User, Worker, new_id, utcnow


ALLOWED_JOB_KINDS = {
    "workspace_prepare",
    "session_input",
    "session_start",
    "session_fork",
    "session_btw",
    "session_fast_state_refresh",
    "session_fast_toggle",
    "session_discovery",
    "observer",
    "reflector",
    "memory_extract",
    "health_check",
    "provider_login",
    "provider_logout",
    "file_list",
    "file_search",
    "file_read",
    "file_write",
    "file_upload",
    "file_create",
    "file_mkdir",
    "file_rename",
    "file_transfer_prepare",
    "file_transfer_apply",
    "workspace_snapshot_prepare",
    "workspace_snapshot_apply",
}
TIMELINE_ACTIVITY_SKEW_TOLERANCE = timedelta(hours=14)
EMPTY_ACTIVITY_SUMMARIES = {"", "当前空闲"}

SESSION_STATES = {"ready", "queued", "running", "needs_reply", "failed", "terminated"}
JOB_STATES = {"queued", "running", "succeeded", "failed", "cancelled"}
WORKER_STATES = {"registered", "online", "degraded", "offline"}
TIMELINE_ITEM_TYPES = {"user_message", "assistant_message", "reasoning", "tool_call", "todo", "goal", "error", "compaction"}
ACK_TITLES = {"ok", "okay", "好", "好的", "可以", "行", "继续", "继续吧", "收到", "回复了"}
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\[(?:\d{1,3}(?:;\d{1,3})*)m")
CODEX_PLAN_EXIT_SOURCE = "codex_plan_exit"
CODEX_PLAN_TIMELINE_SOURCES = {"codex_app_server", "job_complete_plan_result"}
INTERACTION_PERMISSION_KINDS = {"question", "plan", "plan_exit", "mode"}
CODEX_PLAN_EXIT_CHOICES = [
    {"id": "implement", "label": "执行计划", "description": "退出计划模式，并按当前计划继续执行。"},
    {
        "id": "clear_context_implement",
        "label": "清空上下文并执行",
        "description": "要求后端尽量清理上下文后再按当前计划执行。",
    },
    {"id": "keep_planning", "label": "继续规划", "description": "继续留在计划模式，补充或调整计划。"},
    {"id": "cancel", "label": "暂不处理", "description": "保留计划，不继续投递。"},
]


def strip_ansi(value: str) -> str:
    if not value or "[" not in value or ("\x1b" not in value and "m" not in value):
        return value
    return ANSI_ESCAPE_RE.sub("", value)


def sanitize_text(value: Any) -> Any:
    if isinstance(value, str):
        return strip_ansi(value)
    if isinstance(value, list):
        return [sanitize_text(item) for item in value]
    if isinstance(value, dict):
        return {key: sanitize_text(item) for key, item in value.items()}
    return value


def redact_payload(value: Any) -> Any:
    sanitized = sanitize_text(value)
    if isinstance(sanitized, list):
        return [redact_payload(item) for item in sanitized]
    if isinstance(sanitized, dict):
        redacted: dict[str, Any] = {}
        for key, item in sanitized.items():
            if key == "data_base64":
                continue
            redacted[key] = redact_payload(item)
        return redacted
    return sanitized


def _compact(value: str, limit: int = 120) -> str:
    compacted = " ".join(strip_ansi(value).split())
    return f"{compacted[: limit - 3]}..." if len(compacted) > limit else compacted


def _is_machine_title(value: str) -> bool:
    normalized = value.strip().lower().replace("rollout-", "")
    if not normalized:
        return True
    if normalized in ACK_TITLES:
        return True
    # Match identifiers, rather than counting hex letters in a human name.
    return re.fullmatch(r"[0-9a-f][0-9a-f_:t.\-]{7,}", normalized) is not None


BACKEND_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
NON_BACKEND_CAPABILITY_KEYS = frozenset(
    {
        "psmux",
        "tmux",
        "file_transfer_v2",
        "workspace_snapshot_v1",
        "assistant_inference_v1",
        "assistant_inference_only_v1",
        "work_execution_workspace_controls_v1",
        "work_execution_cancellation_v1",
        "work_execution_verification_v1",
        "work_execution_project_tests_v1",
        "work_execution_lease_watchdog_v1",
        "work_execution_preparation_v1",
        "work_execution_process_containment_v1",
        "remote_assist_v1",
        "remote_desktop_v1",
        "remote_uac_bridge_v1",
        "runtime_events_v1",
    }
)
BACKEND_LABELS = {
    "codex": "Codex",
    "claude": "Claude",
    "kimi": "Kimi",
    "opencode": "OpenCode",
    "agy": "Antigravity",
    "dsh": "DeepSeek DSH",
    "grok": "Grok",
    "gemini": "Gemini",
    "qwen": "Qwen Code",
    "pi": "Pi",
    "workbuddy": "WorkBuddy",
    "codebuddy": "CodeBuddy",
    "zai": "Z.AI",
    "qcode": "QCode",
    "cursor": "Cursor",
    "copilot": "Copilot",
    "goose": "Goose",
    "aider": "Aider",
    "droid": "Droid",
    "crush": "Crush",
}


def reachable_agent_backends(raw_backends: Any) -> list[str]:
    if not isinstance(raw_backends, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_backends:
        slug = str(item or "").strip().lower()
        if not slug or slug in NON_BACKEND_CAPABILITY_KEYS or slug in seen:
            continue
        if BACKEND_SLUG_RE.fullmatch(slug):
            seen.add(slug)
            result.append(slug)
    return result


def _single_backend_label(slug: str) -> str:
    cleaned = slug.strip()
    lowered = cleaned.lower()
    if lowered in BACKEND_LABELS:
        return BACKEND_LABELS[lowered]
    return cleaned.replace("-", " ").replace("_", " ").title() or "Agent"


def _backend_label(backend: str) -> str:
    cleaned = backend.strip()
    if not cleaned:
        return "Agent"
    lowered = cleaned.lower()
    if lowered in BACKEND_LABELS:
        return BACKEND_LABELS[lowered]
    if ":" in cleaned:
        base, profile = cleaned.split(":", 1)
        return f"{_single_backend_label(base)} ({_single_backend_label(profile)})"
    return _single_backend_label(cleaned)


def _title_from_runtime_ref(session: AgentSession) -> str:
    source = f"{session.runtime_session_ref} {session.session_id}"
    match = re.search(r"(?:rollout-)?(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})T(?P<hour>\d{2})-(?P<minute>\d{2})", source)
    if match:
        return f"{_backend_label(session.backend)} · {match.group('month')}-{match.group('day')} {match.group('hour')}:{match.group('minute')}"
    for value in (session.project_name, session.workspace_root.rstrip("/\\").replace("\\", "/").split("/")[-1]):
        label = value.strip()
        if label and not label.isdigit() and not _is_machine_title(label):
            return f"{label} · {session.backend}"
    return f"{_backend_label(session.backend)} session"


def _safe_session_title(session: AgentSession, preferred: str) -> str:
    if preferred and preferred != session.session_id and not _is_machine_title(preferred):
        return _compact(preferred, 120)
    for value in (session.activity_summary, session.last_message):
        if value and not _is_machine_title(value):
            return _compact(value, 80)
    return _title_from_runtime_ref(session)


def user_out(user: User) -> dict[str, Any]:
    return {"id": user.id, "email": user.email, "role": user.role, "created_at": user.created_at}


def worker_out(worker: Worker) -> dict[str, Any]:
    return {
        "space_id": worker.space_id,
        "worker_id": worker.worker_id,
        "machine_name": worker.machine_name,
        "os": worker.os,
        "connection_mode": worker.connection_mode,
        "transport_state": worker.transport_state,
        "worker_version": worker.worker_version,
        "reachable_backends": [item for item in loads_json(worker.reachable_backends_json, []) if str(item).strip().lower() not in NON_BACKEND_CAPABILITY_KEYS],
        "workspace_roots": loads_json(worker.workspace_roots_json, []),
        "capabilities": loads_json(worker.capabilities_json, {}),
        "status": worker.status,
        "last_heartbeat_at": worker.last_heartbeat_at,
        "runtime_settings": {
            "max_concurrent_jobs": worker.max_concurrent_jobs,
            "job_poll_interval_seconds": worker.job_poll_interval_seconds,
            "heartbeat_interval_seconds": worker.heartbeat_interval_seconds,
        },
    }


def session_out(session: AgentSession) -> dict[str, Any]:
    ensure_session_state(session)
    preferred_title = session.custom_title or session.llm_title or session.display_title or session.heuristic_title or session.title
    display_title = _safe_session_title(session, preferred_title)
    activity_summary = session.activity_summary or session.last_message or "当前空闲"
    return {
        "space_id": session.space_id,
        "session_id": session.session_id,
        "backend": session.backend,
        "worker_id": session.worker_id,
        "workspace_root": session.workspace_root,
        "project_name": session.project_name,
        "namespace": session.namespace,
        "mode": session.mode,
        "runtime_session_ref": session.runtime_session_ref,
        "status": session.status,
        "session_role": getattr(session, "session_role", None) or "primary",
        "parent_session_id": getattr(session, "parent_session_id", None),
        "subagent_role": getattr(session, "subagent_role", None),
        "execution_status": session.execution_status,
        "execution_status_source": session.execution_status_source,
        "execution_status_seq": session.execution_status_seq,
        "execution_status_observed_at": session.execution_status_observed_at,
        "attention_status": session.attention_status,
        "attention_reason": session.attention_reason,
        "attention_revision": session.attention_revision,
        "attention_changed_at": session.attention_changed_at,
        "title": display_title,
        "display_title": display_title,
        "custom_title": session.custom_title,
        "heuristic_title": session.heuristic_title,
        "llm_title": session.llm_title,
        "activity_summary": strip_ansi(activity_summary),
        "last_message": strip_ansi(session.last_message),
        "last_activity_at": session.last_activity_at,
        "last_role": session.last_role,
        "controls": loads_json(session.controls_json, {}),
        "runtime_metadata": sanitize_text(loads_json(session.runtime_metadata_json, {})),
        "metadata": sanitize_text(loads_json(session.metadata_json, {})),
        "archived_at": session.archived_at,
        "updated_at": session.updated_at,
    }


def session_summary_out(session: AgentSession) -> dict[str, Any]:
    ensure_session_state(session)
    preferred_title = session.custom_title or session.llm_title or session.display_title or session.heuristic_title or session.title
    display_title = _safe_session_title(session, preferred_title)
    activity_summary = session.activity_summary or session.last_message or "当前空闲"
    return {
        "space_id": session.space_id,
        "session_id": session.session_id,
        "backend": session.backend,
        "worker_id": session.worker_id,
        "workspace_root": session.workspace_root,
        "project_name": session.project_name,
        "namespace": session.namespace,
        "mode": session.mode,
        "runtime_session_ref": session.runtime_session_ref,
        "status": session.status,
        "session_role": getattr(session, "session_role", None) or "primary",
        "parent_session_id": getattr(session, "parent_session_id", None),
        "subagent_role": getattr(session, "subagent_role", None),
        "execution_status": session.execution_status,
        "execution_status_source": session.execution_status_source,
        "execution_status_seq": session.execution_status_seq,
        "execution_status_observed_at": session.execution_status_observed_at,
        "attention_status": session.attention_status,
        "attention_reason": session.attention_reason,
        "attention_revision": session.attention_revision,
        "attention_changed_at": session.attention_changed_at,
        "title": display_title,
        "display_title": display_title,
        "custom_title": session.custom_title,
        "heuristic_title": session.heuristic_title,
        "llm_title": session.llm_title,
        "activity_summary": strip_ansi(activity_summary),
        "last_message": strip_ansi(session.last_message),
        "last_activity_at": session.last_activity_at,
        "last_role": session.last_role,
        "controls": loads_json(session.controls_json, {}),
        "runtime_metadata": {},
        "metadata": {},
        "archived_at": session.archived_at,
        "updated_at": session.updated_at,
    }


def timeline_item_out(item: Any) -> dict[str, Any]:
    raw_text = item.text or ""
    clean_text = strip_ansi(raw_text)
    raw_payload = item.payload_json
    if not raw_payload or raw_payload == "{}":
        payload: Any = {}
    else:
        payload = sanitize_text(loads_json(raw_payload, {}))
    return {
        "space_id": item.space_id,
        "session_id": item.session_id,
        "seq": item.seq,
        "item_type": item.item_type,
        "role": item.role,
        "text": clean_text,
        "tool_call_id": item.tool_call_id,
        "tool_name": item.tool_name,
        "status": item.status,
        "payload": payload,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def permission_out(permission: AgentPermission) -> dict[str, Any]:
    return {
        "space_id": permission.space_id,
        "permission_id": permission.permission_id,
        "session_id": permission.session_id,
        "worker_id": permission.worker_id,
        "backend": permission.backend,
        "kind": permission.kind,
        "title": permission.title,
        "description": permission.description,
        "detail": loads_json(permission.detail_json, {}),
        "actions": loads_json(permission.actions_json, {}),
        "status": permission.status,
        "response": loads_json(permission.response_json, {}),
        "created_at": permission.created_at,
        "resolved_at": permission.resolved_at,
    }


def task_out(task: AgentTask, *, artifact_count: int = 0) -> dict[str, Any]:
    return {
        "space_id": task.space_id,
        "task_id": task.task_id,
        "title": strip_ansi(task.title),
        "brief_markdown": strip_ansi(task.brief_markdown),
        "success_criteria_markdown": strip_ansi(task.success_criteria_markdown),
        "status": task.status,
        "priority": task.priority,
        "target_worker_id": task.target_worker_id,
        "backend": task.backend,
        "workspace_root": task.workspace_root,
        "namespace": task.namespace,
        "latest_job_id": task.latest_job_id,
        "latest_session_id": task.latest_session_id,
        "artifact_count": artifact_count,
        "created_by": task.created_by,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "due_at": task.due_at,
        "archived_at": task.archived_at,
        "metadata": sanitize_text(loads_json(task.metadata_json, {})),
    }


def task_execution_out(execution: AgentTaskExecution) -> dict[str, Any]:
    return {
        "execution_id": execution.execution_id,
        "task_id": execution.task_id,
        "job_id": execution.job_id,
        "session_id": execution.session_id,
        "attempt_number": execution.attempt_number,
        "kind": execution.kind,
        "status": execution.status,
        "created_at": execution.created_at,
        "updated_at": execution.updated_at,
    }


def artifact_out(artifact: AgentArtifact) -> dict[str, Any]:
    return {
        "artifact_id": artifact.artifact_id,
        "task_id": artifact.task_id,
        "kind": artifact.kind,
        "title": strip_ansi(artifact.title),
        "path": artifact.path,
        "content_markdown": strip_ansi(artifact.content_markdown or "") if artifact.content_markdown is not None else None,
        "mime_type": artifact.mime_type,
        "created_by": artifact.created_by,
        "created_at": artifact.created_at,
        "version": artifact.version,
    }


def _plan_hash(plan_text: str) -> str:
    return hashlib.sha256(strip_ansi(plan_text).strip().encode("utf-8")).hexdigest()


def _matching_plan_exit_permission(db: Any, session: AgentSession, plan_text: str) -> AgentPermission | None:
    plan_hash = _plan_hash(plan_text)
    rows = (
        db.query(AgentPermission)
        .filter(AgentPermission.space_id == session.space_id)
        .filter(AgentPermission.session_id == session.session_id)
        .filter(AgentPermission.kind == "plan_exit")
        .order_by(AgentPermission.created_at.desc())
        .limit(50)
        .all()
    )
    for permission in rows:
        detail = loads_json(permission.detail_json, {})
        if not isinstance(detail, dict) or detail.get("source") != CODEX_PLAN_EXIT_SOURCE:
            continue
        if detail.get("plan_hash") == plan_hash or detail.get("plan_text") == plan_text:
            if permission.status == "expired" and detail.get("source_type") == "timeline_backfill":
                continue
            return permission
    return None


def ensure_codex_plan_exit_permission(
    db: Any,
    session: AgentSession,
    *,
    plan_text: str,
    source_type: str,
    job_id: str | None = None,
    raw_prompt: str = "",
    timeline_seq: int | None = None,
) -> AgentPermission | None:
    if session.backend.strip().lower() != "codex" or not plan_text.strip():
        return None
    existing = _matching_plan_exit_permission(db, session, plan_text)
    if existing is not None:
        if existing.status == "pending":
            from app.privacy_deletion import guard_session_content
            guard_session_content(db, session.space_id, session.session_id, lock=True)
            set_session_status(session, "needs_reply", source="permission")
            session.last_activity_at = utcnow()
            session.updated_at = session.last_activity_at
            session.last_message = plan_text or session.last_message
            session.last_role = "assistant"
            session.activity_summary = "等待你处理计划审批"
        return existing

    from app.privacy_deletion import guard_session_content
    guard_session_content(db, session.space_id, session.session_id, lock=True)

    detail: dict[str, Any] = {
        "source": CODEX_PLAN_EXIT_SOURCE,
        "source_type": source_type,
        "raw_prompt": raw_prompt,
        "plan_text": plan_text,
        "plan_hash": _plan_hash(plan_text),
    }
    if job_id:
        detail["job_id"] = job_id
    if timeline_seq is not None:
        detail["timeline_seq"] = timeline_seq
    permission = AgentPermission(
        space_id=session.space_id,
        session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        kind="plan_exit",
        title="计划已生成",
        description="选择下一步，AgentHub 会投递到当前 Codex session。",
        detail_json=dumps_json(detail),
        actions_json=dumps_json({"choices": CODEX_PLAN_EXIT_CHOICES}),
        status="pending",
        response_json=dumps_json({}),
    )
    db.add(permission)
    db.flush()
    now = utcnow()
    set_session_status(session, "needs_reply", source="permission", at=now)
    session.last_activity_at = now
    session.updated_at = now
    session.last_message = plan_text or session.last_message
    session.last_role = "assistant"
    session.activity_summary = "等待你处理计划审批"
    write_event(
        db,
        space_id=session.space_id,
        actor_type="system",
        actor_id="codex-plan-mode",
        source_type="permission",
        source_id=permission.permission_id,
        event_type="permission.request",
        payload={"session_id": session.session_id, "kind": permission.kind, "job_id": job_id, "source_type": source_type},
    )
    return permission


def _is_codex_plan_timeline_item(session: AgentSession, item: AgentTimeline) -> bool:
    if session.backend.strip().lower() != "codex":
        return False
    if item.item_type != "assistant_message":
        return False
    if item.role not in {None, "assistant"}:
        return False
    text = strip_ansi(item.text or "").strip()
    if not text:
        return False
    if re.search(r"</?\s*proposed_plan\b", text, flags=re.IGNORECASE):
        return True
    payload = loads_json(item.payload_json, {})
    if not isinstance(payload, dict):
        return False
    source = str(payload.get("source") or "").strip()
    return source in CODEX_PLAN_TIMELINE_SOURCES and (
        payload.get("reply_mode") == "plan" or payload.get("native_turn_mode") == "plan"
    )


def _timeline_sort_key(item: AgentTimeline) -> tuple[datetime, int]:
    return (item.created_at or datetime.min, item.seq)


def _timeline_item_supersedes_plan(session: AgentSession, item: AgentTimeline, plan_item: AgentTimeline) -> bool:
    if _timeline_sort_key(item) <= _timeline_sort_key(plan_item):
        return False
    if item.item_type in {"user_message", "tool_call", "error", "compaction"}:
        return True
    if item.item_type == "assistant_message" and not _is_codex_plan_timeline_item(session, item):
        return bool(strip_ansi(item.text or "").strip())
    return False


def _latest_live_codex_plan_item(session: AgentSession, items: list[AgentTimeline]) -> AgentTimeline | None:
    plans = [item for item in items if _is_codex_plan_timeline_item(session, item)]
    for plan_item in sorted(plans, key=_timeline_sort_key, reverse=True):
        if any(_timeline_item_supersedes_plan(session, item, plan_item) for item in items):
            continue
        return plan_item
    return None


def expire_superseded_pending_permissions(
    db: Any,
    session: AgentSession,
    *,
    reason: str,
    superseded_by_job_id: str | None = None,
) -> int:
    permissions = (
        db.query(AgentPermission)
        .filter(AgentPermission.space_id == session.space_id)
        .filter(AgentPermission.session_id == session.session_id)
        .filter(AgentPermission.status == "pending")
        .filter(AgentPermission.kind.in_(INTERACTION_PERMISSION_KINDS))
        .all()
    )
    if not permissions:
        return 0
    now = utcnow()
    response = {"action": "expired", "reason": reason}
    if superseded_by_job_id:
        response["superseded_by_job_id"] = superseded_by_job_id
    for permission in permissions:
        permission.status = "expired"
        permission.response_json = dumps_json(response)
        permission.resolved_at = now
        write_event(
            db,
            space_id=session.space_id,
            actor_type="system",
            actor_id="interaction-state",
            source_type="permission",
            source_id=permission.permission_id,
            event_type="permission.expire",
            payload={
                "session_id": session.session_id,
                "kind": permission.kind,
                "reason": reason,
                "superseded_by_job_id": superseded_by_job_id,
            },
        )
    return len(permissions)


def _timeline_item_supersedes_pending_interaction(session: AgentSession, item: AgentTimeline) -> bool:
    if item.item_type in {"user_message", "error"}:
        return True
    if item.item_type == "assistant_message" and not _is_codex_plan_timeline_item(session, item):
        payload = loads_json(item.payload_json, {})
        source = str(payload.get("source") or "").strip() if isinstance(payload, dict) else ""
        return source in CODEX_PLAN_TIMELINE_SOURCES and bool(strip_ansi(item.text or "").strip())
    return False


def expire_pending_permissions_superseded_by_timeline(
    db: Any,
    session: AgentSession,
    items: list[AgentTimeline],
) -> int:
    superseding_items = [item for item in items if _timeline_item_supersedes_pending_interaction(session, item)]
    if not superseding_items:
        return 0
    permissions = (
        db.query(AgentPermission)
        .filter(AgentPermission.space_id == session.space_id)
        .filter(AgentPermission.session_id == session.session_id)
        .filter(AgentPermission.status == "pending")
        .filter(AgentPermission.kind.in_(INTERACTION_PERMISSION_KINDS))
        .all()
    )
    expired = 0
    now = utcnow()
    for permission in permissions:
        if not any((item.created_at or datetime.min) >= permission.created_at for item in superseding_items):
            continue
        permission.status = "expired"
        permission.response_json = dumps_json({"action": "expired", "reason": "timeline_superseded"})
        permission.resolved_at = now
        expired += 1
        write_event(
            db,
            space_id=session.space_id,
            actor_type="system",
            actor_id="interaction-state",
            source_type="permission",
            source_id=permission.permission_id,
            event_type="permission.expire",
            payload={"session_id": session.session_id, "kind": permission.kind, "reason": "timeline_superseded"},
        )
    return expired


def _plan_exit_permission_plan_item(
    session: AgentSession,
    permission: AgentPermission,
    items: list[AgentTimeline],
) -> AgentTimeline | None:
    detail = loads_json(permission.detail_json, {})
    if not isinstance(detail, dict) or detail.get("source") != CODEX_PLAN_EXIT_SOURCE:
        return None
    timeline_seq = detail.get("timeline_seq")
    if isinstance(timeline_seq, int):
        for item in items:
            if item.seq == timeline_seq and _is_codex_plan_timeline_item(session, item):
                return item
    plan_text = str(detail.get("plan_text") or "")
    plan_hash = str(detail.get("plan_hash") or "")
    if not plan_text and not plan_hash:
        return None
    for item in items:
        if not _is_codex_plan_timeline_item(session, item):
            continue
        if plan_text and item.text == plan_text:
            return item
        if plan_hash and _plan_hash(item.text) == plan_hash:
            return item
    return None


def expire_pending_plan_exit_permissions_no_longer_waiting_on_timeline(
    db: Any,
    session: AgentSession,
    items: list[AgentTimeline],
) -> int:
    if not items:
        return 0
    permissions = (
        db.query(AgentPermission)
        .filter(AgentPermission.space_id == session.space_id)
        .filter(AgentPermission.session_id == session.session_id)
        .filter(AgentPermission.status == "pending")
        .filter(AgentPermission.kind == "plan_exit")
        .all()
    )
    if not permissions:
        return 0
    now = utcnow()
    expired = 0
    guarded = False
    for permission in permissions:
        plan_item = _plan_exit_permission_plan_item(session, permission, items)
        if plan_item is None:
            continue
        if not any(_timeline_item_supersedes_plan(session, item, plan_item) for item in items):
            continue
        if not guarded:
            from app.privacy_deletion import guard_session_content
            guard_session_content(db, session.space_id, session.session_id, lock=True)
            guarded = True
        permission.status = "expired"
        permission.response_json = dumps_json({"action": "expired", "reason": "timeline_no_longer_waiting"})
        permission.resolved_at = now
        expired += 1
        write_event(
            db,
            space_id=session.space_id,
            actor_type="system",
            actor_id="interaction-state",
            source_type="permission",
            source_id=permission.permission_id,
            event_type="permission.expire",
            payload={"session_id": session.session_id, "kind": permission.kind, "reason": "timeline_no_longer_waiting"},
        )
    if expired and not _session_has_pending_interaction_permission(db, session):
        set_session_status(session, "ready", source="permission", at=now)
        session.updated_at = now
        session.activity_summary = session.activity_summary if session.activity_summary != "等待你处理计划审批" else "当前空闲"
    return expired


def _session_has_pending_interaction_permission(db: Any, session: AgentSession) -> bool:
    return (
        db.query(AgentPermission.permission_id)
        .filter(AgentPermission.space_id == session.space_id)
        .filter(AgentPermission.session_id == session.session_id)
        .filter(AgentPermission.status == "pending")
        .filter(AgentPermission.kind.in_(INTERACTION_PERMISSION_KINDS))
        .first()
        is not None
    )


def reconcile_stale_plan_exit_permissions(
    db: Any,
    *,
    space_id: str | None = None,
    session_id: str | None = None,
    limit: int = 200,
) -> int:
    query = (
        db.query(AgentPermission)
        .filter(AgentPermission.status == "pending")
        .filter(AgentPermission.kind == "plan_exit")
    )
    if space_id is not None:
        query = query.filter(AgentPermission.space_id == space_id)
    if session_id:
        query = query.filter(AgentPermission.session_id == session_id)
    query = query.order_by(AgentPermission.created_at.desc()).limit(max(1, min(limit, 500)))
    permissions = query.all()
    expired = 0
    checked_sessions: set[tuple[str | None, str]] = set()
    for permission in permissions:
        key = (permission.space_id, permission.session_id)
        if key in checked_sessions:
            continue
        checked_sessions.add(key)
        session = (
            db.query(AgentSession)
            .filter(AgentSession.space_id == permission.space_id)
            .filter(AgentSession.session_id == permission.session_id)
            .one_or_none()
        )
        if session is None:
            continue
        rows = (
            db.query(AgentTimeline)
            .filter(AgentTimeline.space_id == session.space_id)
            .filter(AgentTimeline.session_id == session.session_id)
            .order_by(AgentTimeline.created_at.desc(), AgentTimeline.seq.desc())
            .limit(500)
            .all()
        )
        expired += expire_pending_plan_exit_permissions_no_longer_waiting_on_timeline(db, session, rows)
    return expired


def is_pending_plan_exit_superseded_in_memory(
    db: Any,
    permission: AgentPermission,
    *,
    _cache: dict[tuple[str | None, str], tuple[AgentSession | None, list[AgentTimeline]]] | None = None,
) -> bool:
    if permission.status != "pending" or permission.kind != "plan_exit":
        return False
    key = (permission.space_id, permission.session_id)
    if _cache is not None and key in _cache:
        session, rows = _cache[key]
    else:
        session = (
            db.query(AgentSession)
            .filter(
                AgentSession.space_id == permission.space_id,
                AgentSession.session_id == permission.session_id,
            )
            .one_or_none()
        )
        rows = (
            db.query(AgentTimeline)
            .filter(
                AgentTimeline.space_id == permission.space_id,
                AgentTimeline.session_id == permission.session_id,
            )
            .order_by(AgentTimeline.created_at.desc(), AgentTimeline.seq.desc())
            .limit(500)
            .all()
            if session is not None
            else []
        )
        if _cache is not None:
            _cache[key] = (session, rows)
    if session is None or not rows:
        return False
    plan_item = _plan_exit_permission_plan_item(session, permission, rows)
    if plan_item is None:
        return False
    return any(_timeline_item_supersedes_plan(session, item, plan_item) for item in rows)


def reconcile_missing_codex_plan_exit_permissions(
    db: Any,
    *,
    space_id: str | None = None,
    session_id: str | None = None,
    source_type: str = "timeline_reconcile",
    limit: int = 200,
) -> int:
    from app.privacy_deletion import session_content_deleted

    changed = reconcile_stale_plan_exit_permissions(
        db,
        space_id=space_id,
        session_id=session_id,
        limit=limit,
    )
    query = db.query(AgentSession).filter(
        AgentSession.backend.in_(("codex", "Codex", "CODEX")),
        AgentSession.archived_at.is_(None),
    )
    if space_id is not None:
        query = query.filter(AgentSession.space_id == space_id)
    if session_id is not None:
        query = query.filter(AgentSession.session_id == session_id)
    else:
        query = query.filter(
            AgentSession.last_message.is_not(None),
            AgentSession.last_message != "",
            AgentSession.last_role != "user",
        )
    sessions = query.order_by(AgentSession.updated_at.desc()).limit(max(1, min(limit, 500))).all()
    for session in sessions:
        if session_content_deleted(db, session.space_id, session.session_id):
            continue
        perm, expired = ensure_missing_codex_plan_exit_permission_from_session_timeline(
            db,
            session,
            source_type=source_type,
        )
        if perm is not None:
            changed += 1
        changed += expired
    return changed


def ensure_codex_plan_exit_permission_from_timeline(
    db: Any,
    session: AgentSession,
    items: list[AgentTimeline],
) -> AgentPermission | None:
    latest = _latest_live_codex_plan_item(session, items)
    if latest is None:
        return None
    return ensure_codex_plan_exit_permission(
        db,
        session,
        plan_text=latest.text,
        source_type="timeline",
        timeline_seq=latest.seq,
    )


def ensure_missing_codex_plan_exit_permission_from_session_timeline(
    db: Any,
    session: AgentSession,
    *,
    source_type: str = "timeline_open",
    limit: int = 300,
    rows: list[AgentTimeline] | None = None,
) -> tuple[AgentPermission | None, int]:
    if (session.backend or "").strip().lower() != "codex" or session.archived_at is not None:
        return None, 0
    if rows is None:
        rows = (
            db.query(AgentTimeline)
            .filter(AgentTimeline.space_id == session.space_id)
            .filter(AgentTimeline.session_id == session.session_id)
            .order_by(AgentTimeline.created_at.desc(), AgentTimeline.seq.desc())
            .limit(max(1, min(limit, 500)))
            .all()
        )
    latest = _latest_live_codex_plan_item(session, rows)
    if latest is None:
        expired = expire_pending_plan_exit_permissions_no_longer_waiting_on_timeline(db, session, rows)
        return None, expired
    if _matching_plan_exit_permission(db, session, latest.text) is not None:
        return None, 0
    return ensure_codex_plan_exit_permission(
        db,
        session,
        plan_text=latest.text,
        source_type=source_type,
        timeline_seq=latest.seq,
    ), 0


def provider_snapshot_out(snapshot: ProviderSnapshot) -> dict[str, Any]:
    diagnostics = loads_json(snapshot.diagnostics_json, {})
    return {
        "space_id": snapshot.space_id,
        "worker_id": snapshot.worker_id,
        "backend": snapshot.backend,
        "status": snapshot.status,
        "auth_status": diagnostics.get("auth_status", "unknown") if isinstance(diagnostics, dict) else "unknown",
        "models": loads_json(snapshot.models_json, []),
        "modes": loads_json(snapshot.modes_json, []),
        "features": loads_json(snapshot.features_json, {}),
        "diagnostics": diagnostics,
        "fetched_at": snapshot.fetched_at,
        "updated_at": snapshot.updated_at,
    }


def _timeline_write_time(now: datetime, previous: datetime | None) -> datetime:
    """Keep updates strictly beyond a previously issued (updated_at, seq) cursor."""
    if previous is None or now > previous:
        return now
    return previous + timedelta(microseconds=1)


def _timeline_payload(item: Any) -> dict[str, Any]:
    if hasattr(item, "model_dump"):
        return item.model_dump()
    return item if isinstance(item, dict) else {}


def _timeline_text_key(value: Any) -> str:
    return strip_ansi(str(value or "")).strip()


def _optional_created_at(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            return None
    return None


def _timeline_job_id(payload: dict[str, Any]) -> str:
    raw_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    job_id = (raw_payload.get("job_id") or raw_payload.get("agenthub_job_id")) if isinstance(raw_payload, dict) else ""
    return str(job_id or "")


def _timeline_created_at(payload: dict[str, Any]) -> datetime | None:
    return _optional_created_at(payload.get("created_at"))


def _created_at_close_enough(left: datetime | None, right: datetime | None) -> bool:
    if left is None or right is None:
        return False
    return abs((left - right).total_seconds()) <= 600


def _preserved_session_input_rows(existing_rows: list[AgentTimeline]) -> list[dict[str, Any]]:
    preserved: list[dict[str, Any]] = []
    for row in existing_rows:
        payload = loads_json(row.payload_json, {})
        if row.item_type != "user_message":
            continue
        if not isinstance(payload, dict) or payload.get("source") != "session_input":
            continue
        preserved.append(
            {
                "item_type": row.item_type,
                "role": row.role,
                "text": row.text,
                "tool_call_id": row.tool_call_id,
                "tool_name": row.tool_name,
                "status": row.status,
                "payload": payload,
                "created_at": row.created_at,
            }
        )
    return preserved


def _pop_matching_preserved_row(payload: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    incoming_job_id = _timeline_job_id(payload)
    if incoming_job_id:
        for index, candidate in enumerate(candidates):
            if _timeline_job_id(candidate) == incoming_job_id:
                return candidates.pop(index)

    incoming_created_at = _timeline_created_at(payload)
    for index, candidate in enumerate(candidates):
        if _created_at_close_enough(incoming_created_at, _timeline_created_at(candidate)):
            return candidates.pop(index)
    return None


def _merge_replace_timeline_with_local_inputs(existing_rows: list[AgentTimeline], incoming_items: list[Any]) -> list[dict[str, Any]]:
    preserved_rows = _preserved_session_input_rows(existing_rows)
    if not preserved_rows:
        return [_timeline_payload(item) for item in incoming_items]

    preserved_by_text: dict[str, list[dict[str, Any]]] = {}
    for row in preserved_rows:
        preserved_by_text.setdefault(_timeline_text_key(row.get("text")), []).append(row)

    merged: list[dict[str, Any]] = []
    for incoming in incoming_items:
        payload = _timeline_payload(incoming)
        item_type = str(payload.get("item_type") or "")
        if item_type == "user_message":
            text_key = _timeline_text_key(payload.get("text"))
            candidates = preserved_by_text.get(text_key) or []
            preserved = _pop_matching_preserved_row(payload, candidates)
            if preserved:
                preserved_payload = preserved.get("payload") if isinstance(preserved.get("payload"), dict) else {}
                incoming_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
                payload["payload"] = {**preserved_payload, **incoming_payload}
                if not payload.get("created_at") and preserved.get("created_at") is not None:
                    payload["created_at"] = preserved["created_at"]
        merged.append(payload)

    for remaining in preserved_by_text.values():
        remaining.sort(key=lambda item: _timeline_created_at(item) or datetime.min)
        merged.extend(remaining)
    return merged


def upsert_timeline_items(
    db: Any,
    session_id: str,
    items: list[Any],
    *,
    replace: bool = False,
    space_id: str | None = None,
) -> list[AgentTimeline]:
    from app.privacy_deletion import guard_session_content
    guard_session_content(db, space_id, session_id, lock=True)
    existing_query = db.query(AgentTimeline).filter(AgentTimeline.session_id == session_id)
    if space_id is not None:
        existing_query = existing_query.filter(AgentTimeline.space_id == space_id)
    existing_rows = existing_query.all()
    # Read the server watermark under the session lock, before replacement or
    # reconciliation can delete it. Imported created_at values are event times.
    previous_update = max((row.updated_at for row in existing_rows), default=None)
    if replace:
        items = _merge_replace_timeline_with_local_inputs(existing_rows, items)
        existing_query.delete()
        db.flush()
        existing_rows = []
    elif existing_rows and items:
        # If the current highest-seq row is a provisional session_summary_reconciliation row
        # and auto-sequenced incoming items carry the real turn containing that text, supersede it
        # instead of leaving a duplicate summary row ahead of the user prompt.
        tail_row = max(existing_rows, key=lambda r: r.seq)
        tail_payload = loads_json(tail_row.payload_json, {})
        if isinstance(tail_payload, dict) and tail_payload.get("source") == "session_summary_reconciliation":
            incoming_payloads = [_timeline_payload(raw) for raw in items]
            has_auto_seq = any(
                not (isinstance(p.get("seq"), int) or (isinstance(p.get("seq"), str) and str(p.get("seq")).isdigit()))
                for p in incoming_payloads
            )
            tail_key = _timeline_text_key(tail_row.text)
            incoming_covers_tail = bool(tail_key) and any(
                str(p.get("item_type") or "") != "user_message"
                and _timeline_text_key(p.get("text")) == tail_key
                for p in incoming_payloads
            )
            if has_auto_seq and incoming_covers_tail:
                db.delete(tail_row)
                db.flush()
                existing_rows = [r for r in existing_rows if r.id != tail_row.id]
    existing = {item.seq: item for item in existing_rows}
    next_seq = (max(existing) + 1) if existing else 1
    saved: list[AgentTimeline] = []
    now = _timeline_write_time(utcnow(), previous_update)
    for raw in items:
        payload = _timeline_payload(raw)
        item_type = str(payload.get("item_type") or "")
        if item_type not in TIMELINE_ITEM_TYPES:
            continue
        seq_value = payload.get("seq")
        seq = int(seq_value) if isinstance(seq_value, int) or (isinstance(seq_value, str) and seq_value.isdigit()) else next_seq
        next_seq = max(next_seq, seq + 1)
        item = existing.get(seq)
        is_new_item = item is None
        if item is None:
            item = AgentTimeline(space_id=space_id, session_id=session_id, seq=seq)
            db.add(item)
            existing[seq] = item
        elif item.space_id is None and space_id is not None:
            item.space_id = space_id
        item.item_type = item_type
        item.role = payload.get("role") if isinstance(payload.get("role"), str) else None
        item.text = strip_ansi(str(payload.get("text") or ""))
        item.tool_call_id = payload.get("tool_call_id") if isinstance(payload.get("tool_call_id"), str) else None
        item.tool_name = payload.get("tool_name") if isinstance(payload.get("tool_name"), str) else None
        item.status = payload.get("status") if isinstance(payload.get("status"), str) else None
        item.payload_json = dumps_json(payload.get("payload") if isinstance(payload.get("payload"), dict) else {})
        if is_new_item or payload.get("created_at") is not None:
            item.created_at = _timeline_created_at(payload) or now
        item.updated_at = now
        saved.append(item)
    db.flush()
    return saved


def _message_from_timeline(item: AgentTimeline) -> dict[str, Any] | None:
    if not item.text.strip():
        return None
    role = item.role
    if role is None:
        role = "assistant" if item.item_type == "assistant_message" else "user" if item.item_type == "user_message" else "system"
    return {
        "session_id": item.session_id,
        "seq": item.seq,
        "role": role,
        "text": strip_ansi(item.text),
        "created_at": item.created_at.isoformat(),
        "kind": item.item_type,
    }


def sync_session_from_timeline(db: Any, session: AgentSession) -> None:
    rows = (
        db.query(AgentTimeline)
        .filter(AgentTimeline.session_id == session.session_id)
        .filter(AgentTimeline.space_id == session.space_id)
        .order_by(AgentTimeline.seq.asc())
        .all()
    )
    if not rows:
        return
    previous_visible = (
        session.activity_summary,
        session.last_message,
        session.last_activity_at,
        session.last_role,
    )
    messages = [message for row in rows if (message := _message_from_timeline(row))]
    metadata = loads_json(session.runtime_metadata_json, {})
    metadata.pop("timeline", None)
    metadata["messages"] = messages[-20:]
    session.runtime_metadata_json = dumps_json(metadata)
    last_activity = max(rows, key=lambda row: (row.created_at, row.seq))
    last_conversation = next(
        (
            message
            for message in sorted(messages, key=lambda item: (str(item.get("created_at") or ""), int(item.get("seq") or 0)), reverse=True)
            if message["role"] in {"assistant", "user"} and str(message["text"]).strip()
        ),
        messages[-1] if messages else None,
    )
    current_activity = session.last_activity_at
    latest_timeline_update = max((row.updated_at for row in rows if row.updated_at is not None), default=None)
    visible_summary_is_empty = (
        not str(session.last_message or "").strip()
        or session.last_role == "system"
        or str(session.activity_summary or "").strip() in EMPTY_ACTIVITY_SUMMARIES
    )
    timeline_updated_after_session = latest_timeline_update is not None and (
        session.updated_at is None or latest_timeline_update >= session.updated_at
    )
    timeline_within_skew_window = (
        current_activity is not None
        and last_activity.created_at >= current_activity - TIMELINE_ACTIVITY_SKEW_TOLERANCE
    )
    timeline_is_current = (
        current_activity is None
        or last_activity.created_at >= current_activity
        or (visible_summary_is_empty and timeline_updated_after_session and timeline_within_skew_window)
    )
    if timeline_is_current and last_conversation:
        session.last_message = str(last_conversation["text"])
        session.last_role = str(last_conversation["role"])
    if timeline_is_current:
        session.last_activity_at = last_activity.created_at
    if (
        timeline_is_current
        and str(session.activity_summary or "").strip() in EMPTY_ACTIVITY_SUMMARIES
        and session.last_message
    ):
        session.activity_summary = f"最近上下文：{_compact(session.last_message)}"
    next_visible = (
        session.activity_summary,
        session.last_message,
        session.last_activity_at,
        session.last_role,
    )
    if next_visible != previous_visible:
        session.updated_at = max(utcnow(), session.updated_at or datetime.min, latest_timeline_update or datetime.min)


def _timeline_type_for_summary_role(role: str) -> str:
    if role == "system":
        return "error"
    return "assistant_message"


def ensure_session_summary_timeline_row(
    db: Any,
    session: AgentSession,
) -> AgentTimeline | None:
    """Write-side idempotent allocation of a real seq row for summary-only non-user messages."""
    last_message = (session.last_message or "").strip()
    if not last_message:
        return None
    if (session.last_role or "").strip() == "user":
        return None
    from app.privacy_deletion import guard_session_content

    stripped_target = strip_ansi(last_message).strip()
    if not stripped_target:
        return None

    space_pred = (
        AgentTimeline.space_id.is_(None)
        if session.space_id is None
        else (AgentTimeline.space_id == session.space_id)
    )
    top_by_seq = (
        db.query(AgentTimeline)
        .filter(space_pred, AgentTimeline.session_id == session.session_id)
        .order_by(AgentTimeline.seq.desc())
        .first()
    )
    if (
        top_by_seq is not None
        and top_by_seq.item_type != "user_message"
        and (
            (top_by_seq.text or "").strip() == last_message
            or strip_ansi(top_by_seq.text or "").strip() == stripped_target
        )
    ):
        return None

    role = (session.last_role or "").strip() or "assistant"
    created_at = session.last_activity_at or session.updated_at or utcnow()
    updated_at = session.updated_at or session.last_activity_at or utcnow()
    payload_str = dumps_json({"source": "session_summary_reconciliation"})

    for _ in range(2):
        current_max_seq, previous_update = (
            db.query(func.max(AgentTimeline.seq), func.max(AgentTimeline.updated_at))
            .filter(space_pred, AgentTimeline.session_id == session.session_id)
            .one()
        )
        row = AgentTimeline(
            space_id=session.space_id,
            session_id=session.session_id,
            seq=int(current_max_seq or 0) + 1,
            item_type=_timeline_type_for_summary_role(role),
            role=role,
            text=last_message,
            status="completed",
            payload_json=payload_str,
            created_at=created_at,
            updated_at=_timeline_write_time(updated_at, previous_update),
        )
        try:
            with db.begin_nested():
                guard_session_content(db, session.space_id, session.session_id, lock=True)
                db.add(row)
                db.flush()
            return row
        except IntegrityError:
            latest_row = (
                db.query(AgentTimeline)
                .filter(space_pred, AgentTimeline.session_id == session.session_id)
                .order_by(AgentTimeline.seq.desc())
                .first()
            )
            if (
                latest_row is not None
                and latest_row.item_type != "user_message"
                and (
                    (latest_row.text or "").strip() == last_message
                    or strip_ansi(latest_row.text or "").strip() == stripped_target
                )
            ):
                return latest_row
    return None


SUMMARY_REPAIR_MAX_BATCH = 500
SUMMARY_REPAIR_MAX_INSPECTED = 2500
_SUMMARY_REPAIR_WATERMARK_LOCK = threading.Lock()
_SUMMARY_REPAIR_WATERMARKS: weakref.WeakKeyDictionary[Any, dict[str, tuple[str, str]]] = (
    weakref.WeakKeyDictionary()
)


def _resolve_repair_watermark_engine(bind: Any) -> Any:
    if bind is None:
        return None
    return getattr(bind, "engine", bind)


def _get_summary_repair_watermark(bind: Any, scope_key: str) -> tuple[str, str] | None:
    eng = _resolve_repair_watermark_engine(bind)
    if eng is None:
        return None
    with _SUMMARY_REPAIR_WATERMARK_LOCK:
        per_scope = _SUMMARY_REPAIR_WATERMARKS.get(eng)
        return per_scope.get(scope_key) if per_scope is not None else None


def _set_summary_repair_watermark(
    bind: Any,
    scope_key: str,
    cursor: tuple[str, str] | None,
) -> None:
    eng = _resolve_repair_watermark_engine(bind)
    if eng is None:
        return
    with _SUMMARY_REPAIR_WATERMARK_LOCK:
        if cursor is None:
            per_scope = _SUMMARY_REPAIR_WATERMARKS.get(eng)
            if per_scope is not None:
                per_scope.pop(scope_key, None)
        else:
            per_scope = _SUMMARY_REPAIR_WATERMARKS.get(eng)
            if per_scope is None:
                per_scope = {}
                _SUMMARY_REPAIR_WATERMARKS[eng] = per_scope
            per_scope[scope_key] = cursor


def reconcile_missing_summary_timeline_rows(
    db: Any,
    *,
    space_id: str | None = None,
    limit: int = SUMMARY_REPAIR_MAX_BATCH,
    max_inspected: int = SUMMARY_REPAIR_MAX_INSPECTED,
) -> int:
    """Bounded, keyset-advancing, tombstone-fenced summary timeline repair.

    Advances deterministically by ``(COALESCE(space_id, ''), session_id)`` both within a single
    call and across calls via a per-Engine resume watermark so ANSI-normalized matches never
    stall subsequent sessions past the first 500 candidates.
    """
    from fastapi import HTTPException
    from sqlalchemy import and_, func, or_
    from app.privacy_deletion import session_content_deleted

    effective_limit = max(1, min(int(limit or SUMMARY_REPAIR_MAX_BATCH), SUMMARY_REPAIR_MAX_BATCH))
    effective_max_inspected = max(1, int(max_inspected or SUMMARY_REPAIR_MAX_INSPECTED))
    bind = db.get_bind()
    scope_key = f"space:{space_id}" if space_id is not None else "*"
    initial_watermark = _get_summary_repair_watermark(bind, scope_key)
    cursor: tuple[str, str] | None = initial_watermark
    started_with_watermark = initial_watermark is not None
    wrapped = False

    if bind is not None and bind.dialect.name == "sqlite":
        sess_cols = {
            str(r[1])
            for r in db.execute(text("PRAGMA table_info('agent_sessions')")).all()
        }
        tl_cols = {
            str(r[1])
            for r in db.execute(text("PRAGMA table_info('agent_timeline')")).all()
        }
        required_sess_cols = {
            "id",
            "space_id",
            "session_id",
            "last_message",
            "last_role",
            "last_activity_at",
            "updated_at",
        }
        required_tl_cols = {"id", "space_id", "session_id", "seq", "item_type", "role", "text", "updated_at"}
        if not required_sess_cols.issubset(sess_cols) or not required_tl_cols.issubset(tl_cols):
            return 0
        has_tombstones = bool(
            db.execute(
                text(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'session_privacy_tombstones'"
                )
            ).first()
        )
        tombstone_clause = (
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM session_privacy_tombstones AS t "
            "    WHERE t.space_id IS s.space_id AND t.session_id = s.session_id"
            "  ) "
            if has_tombstones
            else ""
        )
        space_clause = "AND s.space_id = :space_id " if space_id is not None else ""

        repaired = 0
        inspected = 0
        reached_end = False

        while repaired < effective_limit and inspected < effective_max_inspected:
            chunk_limit = min(SUMMARY_REPAIR_MAX_BATCH, effective_max_inspected - inspected)
            params: dict[str, Any] = {"limit_rows": chunk_limit}
            if space_id is not None:
                params["space_id"] = space_id
            keyset_clause = ""
            if cursor is not None:
                params["after_space"] = cursor[0]
                params["after_sid"] = cursor[1]
                keyset_clause = (
                    "  AND ("
                    "    COALESCE(s.space_id, '') > :after_space "
                    "    OR (COALESCE(s.space_id, '') = :after_space AND s.session_id > :after_sid)"
                    "  ) "
                )
            rows = db.execute(
                text(
                    "SELECT "
                    "  s.id AS id, "
                    "  COALESCE(s.space_id, '') AS space_key, "
                    "  s.session_id AS session_id, "
                    "  s.last_message AS last_message, "
                    "  ("
                    "    SELECT tl_top.item_type FROM agent_timeline AS tl_top "
                    "    WHERE tl_top.space_id IS s.space_id AND tl_top.session_id = s.session_id "
                    "    ORDER BY tl_top.seq DESC LIMIT 1"
                    "  ) AS top_item_type, "
                    "  ("
                    "    SELECT tl_top2.text FROM agent_timeline AS tl_top2 "
                    "    WHERE tl_top2.space_id IS s.space_id AND tl_top2.session_id = s.session_id "
                    "    ORDER BY tl_top2.seq DESC LIMIT 1"
                    "  ) AS top_text "
                    "FROM agent_sessions AS s "
                    "WHERE s.last_message IS NOT NULL "
                    "  AND trim(s.last_message) != '' "
                    "  AND COALESCE(s.last_role, '') != 'user' "
                    f"  {space_clause}"
                    f"{tombstone_clause}"
                    f"{keyset_clause}"
                    "  AND NOT EXISTS ("
                    "    SELECT 1 FROM agent_timeline AS tl "
                    "    WHERE tl.space_id IS s.space_id "
                    "      AND tl.session_id = s.session_id "
                    "      AND tl.item_type != 'user_message' "
                    "      AND trim(tl.text) = trim(s.last_message) "
                    "      AND tl.seq = ("
                    "        SELECT MAX(tl2.seq) FROM agent_timeline AS tl2 "
                    "        WHERE tl2.space_id IS s.space_id AND tl2.session_id = s.session_id"
                    "      )"
                    "  ) "
                    "ORDER BY COALESCE(s.space_id, '') ASC, s.session_id ASC "
                    "LIMIT :limit_rows"
                ),
                params,
            ).mappings().all()

            if not rows:
                if started_with_watermark and not wrapped:
                    cursor = None
                    wrapped = True
                    continue
                reached_end = True
                break

            actionable: list[tuple[str, str, str]] = []
            for r in rows:
                r_space = str(r["space_key"] or "")
                r_sid = str(r["session_id"])
                cursor = (r_space, r_sid)
                inspected += 1
                raw_last = str(r["last_message"] or "").strip()
                stripped_last = strip_ansi(raw_last).strip()
                if not raw_last or not stripped_last:
                    continue
                top_type = r["top_item_type"]
                top_text = r["top_text"]
                if (
                    top_type is not None
                    and str(top_type) != "user_message"
                    and (
                        str(top_text or "").strip() == raw_last
                        or strip_ansi(str(top_text or "")).strip() == stripped_last
                    )
                ):
                    continue
                actionable.append((str(r["id"]), r_space, r_sid))

            if actionable:
                needed_ids = [item[0] for item in actionable]
                sessions_by_id = {
                    sess.id: sess
                    for sess in db.query(AgentSession).filter(AgentSession.id.in_(needed_ids)).all()
                }
                stop_early_cursor: tuple[str, str] | None = None
                for idx, (row_id, r_space, r_sid) in enumerate(actionable):
                    sess_obj = sessions_by_id.get(row_id)
                    if sess_obj is not None:
                        try:
                            if ensure_session_summary_timeline_row(db, sess_obj) is not None:
                                repaired += 1
                        except HTTPException as exc:
                            if exc.status_code != 410:
                                raise
                    if repaired >= effective_limit and idx + 1 < len(actionable):
                        stop_early_cursor = (r_space, r_sid)
                        break
                if stop_early_cursor is not None:
                    cursor = stop_early_cursor
                    break

            if len(rows) < chunk_limit:
                if started_with_watermark and not wrapped and repaired < effective_limit and inspected < effective_max_inspected:
                    cursor = None
                    wrapped = True
                    continue
                if not started_with_watermark or wrapped:
                    reached_end = True
                break

        _set_summary_repair_watermark(bind, scope_key, None if reached_end else cursor)
        return repaired

    repaired = 0
    inspected = 0
    reached_end = False
    space_col = func.coalesce(AgentSession.space_id, "")
    while repaired < effective_limit and inspected < effective_max_inspected:
        chunk_limit = min(SUMMARY_REPAIR_MAX_BATCH, effective_max_inspected - inspected)
        query = db.query(AgentSession).filter(
            AgentSession.last_message.is_not(None),
            AgentSession.last_message != "",
            AgentSession.last_role != "user",
        )
        if space_id is not None:
            query = query.filter(AgentSession.space_id == space_id)
        if cursor is not None:
            query = query.filter(
                or_(
                    space_col > cursor[0],
                    and_(space_col == cursor[0], AgentSession.session_id > cursor[1]),
                )
            )
        batch = (
            query.order_by(space_col.asc(), AgentSession.session_id.asc())
            .limit(chunk_limit)
            .all()
        )
        if not batch:
            if started_with_watermark and not wrapped:
                cursor = None
                wrapped = True
                continue
            reached_end = True
            break
        for idx, session in enumerate(batch):
            cursor = (session.space_id or "", session.session_id)
            inspected += 1
            if session_content_deleted(db, session.space_id, session.session_id):
                continue
            try:
                if ensure_session_summary_timeline_row(db, session) is not None:
                    repaired += 1
            except HTTPException as exc:
                if exc.status_code != 410:
                    raise
            if repaired >= effective_limit:
                break
        if len(batch) < chunk_limit and repaired < effective_limit:
            if started_with_watermark and not wrapped and inspected < effective_max_inspected:
                cursor = None
                wrapped = True
                continue
            if not started_with_watermark or wrapped:
                reached_end = True
            break
    _set_summary_repair_watermark(bind, scope_key, None if reached_end else cursor)
    return repaired


def _job_queue_reason(job: Job, payload: dict[str, Any]) -> tuple[str | None, str | None]:
    if job.status != "queued":
        return None, None
    if payload.get("defer_until_session_ready") is True:
        return "waiting_for_session_idle", "等待当前会话空闲后自动执行"
    if job.worker_id:
        return "waiting_for_worker", "等待目标 worker 领取"
    return "waiting_for_available_worker", "等待可用 worker 领取"


FILE_JOB_METADATA_FIELDS = {
    "path", "new_path", "filename", "content_type", "offset_bytes", "max_bytes",
    "max_results", "include_hidden", "expected_modified_at", "overwrite",
    "reveal_sensitive", "transfer_id", "body_expired", "workspace_root",
}


def _file_job_payload_metadata(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    return {key: value for key, value in payload.items() if key in FILE_JOB_METADATA_FIELDS}


def _is_expired_file_job(job: Any, *, now: datetime | None = None) -> bool:
    if job.kind not in FILE_JOB_KINDS:
        return False
    job_dict = getattr(job, "__dict__", None)
    if isinstance(job_dict, dict):
        if job_dict.get("body_pruned_at") is not None:
            return True
    elif getattr(job, "body_pruned_at", None) is not None:
        return True
    completed_at = job.completed_at
    if completed_at is None:
        return False
    if completed_at.tzinfo is not None:
        completed_at = completed_at.astimezone(timezone.utc).replace(tzinfo=None)
    ttl_seconds = max(60, int(get_settings().legacy_file_job_body_ttl_seconds))
    cutoff = (now or utcnow()) - timedelta(seconds=ttl_seconds)
    if completed_at < cutoff:
        return True
    if isinstance(job, Job) and isinstance(job_dict, dict) and "body_pruned_at" not in job_dict and job.id:
        sess = object_session(job)
        if sess is not None and _jobs_has_body_pruned_at(sess):
            row = sess.connection().execute(
                text("SELECT body_pruned_at FROM jobs WHERE id = :id"),
                {"id": job.id},
            ).first()
            pruned_val = row[0] if row is not None else None
            job_dict["body_pruned_at"] = pruned_val
            if pruned_val is not None:
                return True
    return False


def _redacted_expired_file_result_text(raw_result: str | None) -> str | None:
    if raw_result is None:
        return None
    if not raw_result:
        return ""
    parsed_result = loads_json(raw_result, [])
    if not isinstance(parsed_result, dict):
        return None
    stripped, changed = _strip_body(parsed_result)
    if changed:
        return dumps_json(sanitize_text(stripped))
    return strip_ansi(raw_result)


def job_out(
    job: Any,
    *,
    include_private_payload: bool = False,
    reader_id: str | None = None,
    session_role: str | None = None,
    subagent_role: str | None = None,
    resolved_body: tuple[str, str | None, str | None] | None = None,
) -> dict[str, Any]:
    if resolved_body is not None:
        raw_payload_json, raw_result_text, raw_error_text = resolved_body
    elif isinstance(job, Job) and (sess := object_session(job)) is not None:
        raw_payload_json, raw_result_text, raw_error_text = resolve_job_body(sess, job)
    else:
        raw_payload_json = job.payload_json if job.payload_json is not None else "{}"
        raw_result_text = job.result_text
        raw_error_text = job.error_text
    raw_payload = loads_json(raw_payload_json, {})
    expired_file_body = _is_expired_file_job(job)
    effective_session_role = session_role or (
        str(raw_payload.get("session_role")).strip()
        if isinstance(raw_payload, dict) and raw_payload.get("session_role")
        else None
    )
    effective_subagent_role = subagent_role or (
        str(raw_payload.get("subagent_role")).strip()
        if isinstance(raw_payload, dict) and raw_payload.get("subagent_role")
        else None
    )
    if expired_file_body and isinstance(raw_payload, dict):
        raw_payload, _ = _strip_body(raw_payload)
    payload = sanitize_text(raw_payload) if include_private_payload else redact_payload(raw_payload)
    hide_file_body = job.kind.startswith("file_") and not include_private_payload and (
        not reader_id or reader_id != job.created_by
    )
    if hide_file_body:
        payload = _file_job_payload_metadata(payload)
    queue_reason, queue_reason_text = _job_queue_reason(job, payload)
    if hide_file_body:
        result_text = None
    elif expired_file_body:
        result_text = _redacted_expired_file_result_text(raw_result_text)
    elif raw_result_text is not None:
        result_text = strip_ansi(raw_result_text or "")
    else:
        result_text = None
    if (hide_file_body or expired_file_body) and raw_error_text:
        error_text: str | None = "Workspace file operation failed"
    elif raw_error_text is not None:
        error_text = strip_ansi(raw_error_text or "")
    else:
        error_text = None
    return {
        "space_id": job.space_id,
        "job_id": job.job_id,
        "kind": job.kind,
        "target_session_id": job.target_session_id,
        "session_role": effective_session_role,
        "subagent_role": effective_subagent_role,
        "worker_id": job.worker_id,
        "backend": job.backend,
        "workspace_root": job.workspace_root,
        "namespace": job.namespace,
        "priority": job.priority,
        "status": job.status,
        "claimed_at": job.claimed_at,
        "completed_at": job.completed_at,
        "queue_reason": queue_reason,
        "queue_reason_text": queue_reason_text,
        "payload": payload,
        "result_text": result_text,
        "error_text": error_text,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


def job_summary_out(job: Job, *, include_private_payload: bool = False) -> dict[str, Any]:
    raw_payload = loads_json(job.payload_json, {})
    had_cold_file_body = (
        isinstance(raw_payload, dict) and bool(raw_payload.pop("_cold_has_file_body", False))
    )
    expired_file_body = _is_expired_file_job(job)
    if expired_file_body and isinstance(raw_payload, dict):
        raw_payload, stripped_changed = _strip_body(raw_payload)
        if had_cold_file_body and not stripped_changed:
            raw_payload = {**raw_payload, "body_expired": True}
    payload = sanitize_text(raw_payload) if include_private_payload else redact_payload(raw_payload)
    hide_file_body = job.kind.startswith("file_") and not include_private_payload
    if hide_file_body:
        payload = _file_job_payload_metadata(payload)
    queue_reason, queue_reason_text = _job_queue_reason(job, payload)
    known_cm = _extract_known_cold_mask(job)
    if (hide_file_body or expired_file_body) and job.error_text:
        error_preview: str | None = "Workspace file operation failed"
    elif job.error_text is None:
        error_preview = None
    elif known_cm is not None and (known_cm & COLD_MASK_ERROR) != 0:
        error_preview = "" if job.error_text == " " else job.error_text
    else:
        error_preview = _compact(job.error_text or "", 400)
    return {
        "space_id": job.space_id,
        "job_id": job.job_id,
        "kind": job.kind,
        "target_session_id": job.target_session_id,
        "worker_id": job.worker_id,
        "backend": job.backend,
        "workspace_root": job.workspace_root,
        "namespace": job.namespace,
        "priority": job.priority,
        "status": job.status,
        "queue_reason": queue_reason,
        "queue_reason_text": queue_reason_text,
        "payload": payload,
        "result_text": None,
        "error_text": error_preview,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


def event_out(event: Event) -> dict[str, Any]:
    from app.core.audit_privacy import audit_payload
    return {
        "space_id": event.space_id,
        "event_id": event.event_id,
        "actor_type": event.actor_type,
        "actor_id": event.actor_id,
        "source_type": event.source_type,
        "source_id": event.source_id,
        "event_type": event.event_type,
        "level": event.level,
        "payload": audit_payload(loads_json(event.payload_json, {}), source_type=event.source_type,
                                 event_type=event.event_type, level=event.level),
        "created_at": event.created_at,
    }


def memory_out(memory: Memory) -> dict[str, Any]:
    return {
        "space_id": memory.space_id,
        "namespace": memory.namespace,
        "observation": memory.observation,
        "source": memory.source,
        "project_name": memory.project_name,
        "backend": memory.backend,
        "created_by": memory.created_by,
        "created_at": memory.created_at,
    }


def secret_out(secret: Any) -> dict[str, Any]:
    return {
        "secret_id": secret.secret_id,
        "namespace": secret.namespace,
        "environment": secret.environment,
        "name": secret.name,
        "description": secret.description,
        "has_value": secret.revoked_at is None and bool(secret.value_ciphertext),
        "created_at": secret.created_at,
        "updated_at": secret.updated_at,
        "revoked_at": secret.revoked_at,
    }


class DoubaoAsrFacade:
    SUBMIT_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
    QUERY_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"
    FLASH_RESOURCE_ID = "volc.bigasr.auc_turbo"
    STS_SUCCESS_KEYS = ("jwt_token", "token")
    PENDING_STATUS_CODES = {"20000001", "20000002"}
    SUCCESS_STATUS_CODES = {"", "0", "20000000"}

    async def transcribe_audio_bytes(
        self,
        audio_bytes: bytes,
        *,
        audio_format: str,
        language: str | None = None,
    ) -> str:
        settings = get_settings()
        api_key = settings.doubao_asr_api_key.strip()
        app_key = settings.doubao_asr_app_key.strip()
        access_key = settings.doubao_asr_access_key.strip()
        resource_id = settings.doubao_asr_resource_id.strip() or "volc.seedasr.auc"
        if not api_key and not (app_key and access_key):
            raise RuntimeError("Doubao ASR credentials are not configured")
        if resource_id == self.FLASH_RESOURCE_ID:
            try:
                return await self._transcribe_flash(
                    audio_bytes,
                    audio_format=audio_format,
                    language=language,
                    api_key=api_key,
                    app_key=app_key,
                    access_key=access_key,
                    endpoint=settings.doubao_asr_endpoint,
                    resource_id=resource_id,
                )
            except Exception:
                if not (app_key and access_key):
                    raise
                return await self._transcribe_submit_query(
                    audio_bytes,
                    audio_format=audio_format,
                    language=language,
                    api_key="",
                    app_key=app_key,
                    access_key=access_key,
                    resource_id="volc.bigasr.auc",
                )
        return await self._transcribe_submit_query(
            audio_bytes,
            audio_format=audio_format,
            language=language,
            api_key=api_key,
            app_key=app_key,
            access_key=access_key,
            resource_id=resource_id,
        )

    def _auth_headers(self, *, api_key: str, app_key: str, access_key: str) -> dict[str, str]:
        if api_key:
            return {"X-Api-Key": api_key}
        return {"X-Api-App-Key": app_key, "X-Api-Access-Key": access_key}

    def _raise_for_provider_status(self, response: httpx.Response, *, action: str) -> None:
        api_status = response.headers.get("X-Api-Status-Code", "")
        if api_status in self.SUCCESS_STATUS_CODES:
            return
        api_message = response.headers.get("X-Api-Message", "").strip()
        suffix = f": {api_message}" if api_message else ""
        raise RuntimeError(f"Doubao ASR {action} status: {api_status}{suffix}")

    async def _transcribe_flash(
        self,
        audio_bytes: bytes,
        *,
        audio_format: str,
        language: str | None,
        api_key: str,
        app_key: str,
        access_key: str,
        endpoint: str,
        resource_id: str,
    ) -> str:
        request_id = str(uuid.uuid4())
        headers = {
            "Content-Type": "application/json",
            "X-Api-Request-Id": request_id,
            "X-Api-Resource-Id": resource_id,
            "X-Api-Sequence": "-1",
        }
        if api_key:
            headers["X-Api-Key"] = api_key
        else:
            headers["X-Api-App-Key"] = app_key
            headers["X-Api-Access-Key"] = access_key
        audio: dict[str, str] = {
            "format": audio_format,
            "data": base64.b64encode(audio_bytes).decode("ascii"),
        }
        if language:
            audio["language"] = language
        payload = {
            "user": {"uid": api_key or app_key or "agenthub"},
            "audio": audio,
            "request": {"model_name": "bigmodel", "enable_itn": True, "enable_punc": True, "enable_ddc": True},
        }
        async with httpx.AsyncClient(timeout=90.0) as client:
            response = await client.post(endpoint, json=payload, headers=headers)
            response.raise_for_status()
        api_status = response.headers.get("X-Api-Status-Code")
        if api_status and api_status not in {"0", "20000000"}:
            raise RuntimeError(f"Doubao ASR status: {api_status}")
        return self._extract_text(response.json())

    async def _transcribe_submit_query(
        self,
        audio_bytes: bytes,
        *,
        audio_format: str,
        language: str | None,
        api_key: str,
        app_key: str,
        access_key: str,
        resource_id: str,
    ) -> str:
        request_id = str(uuid.uuid4())
        headers = {
            "Content-Type": "application/json",
            "X-Api-Resource-Id": resource_id,
            "X-Api-Request-Id": request_id,
            "X-Api-Sequence": "-1",
        }
        headers.update(self._auth_headers(api_key=api_key, app_key=app_key, access_key=access_key))
        audio: dict[str, str] = {
            "format": audio_format,
            "data": base64.b64encode(audio_bytes).decode("ascii"),
        }
        if language:
            audio["language"] = language
        payload = {
            "user": {"uid": "agenthub"},
            "audio": audio,
            "request": {"model_name": "bigmodel", "enable_itn": True, "enable_punc": True},
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=60, write=60, pool=30)) as client:
            submit_response = await client.post(self.SUBMIT_URL, json=payload, headers=headers)
            submit_response.raise_for_status()
            self._raise_for_provider_status(submit_response, action="submit")
            query_headers = {
                "Content-Type": "application/json",
                "X-Api-Resource-Id": resource_id,
                "X-Api-Request-Id": request_id,
            }
            query_headers.update(self._auth_headers(api_key=api_key, app_key=app_key, access_key=access_key))
            for _ in range(60):
                await asyncio.sleep(3)
                query_response = await client.post(self.QUERY_URL, json={}, headers=query_headers)
                query_response.raise_for_status()
                api_status = query_response.headers.get("X-Api-Status-Code", "")
                if api_status in self.PENDING_STATUS_CODES:
                    continue
                self._raise_for_provider_status(query_response, action="query")
                return self._extract_text(query_response.json())
        raise RuntimeError("Doubao ASR timed out")

    def _extract_text(self, payload: dict[str, Any]) -> str:
        result = payload.get("result") if isinstance(payload, dict) else {}
        result = result if isinstance(result, dict) else {}
        utterances = result.get("utterances")
        if isinstance(utterances, list):
            text = "".join(str(item.get("text") or "") for item in utterances if isinstance(item, dict)).strip()
            if text:
                return text
        text = str(result.get("text") or payload.get("text") or "").strip()
        if not text:
            raise RuntimeError("Doubao ASR returned empty text")
        return text

    async def issue_stream_auth(self, *, uid: str) -> dict[str, Any]:
        settings = get_settings()
        app_key = settings.doubao_asr_app_key.strip()
        access_key = settings.doubao_asr_access_key.strip()
        if not app_key or not access_key:
            raise RuntimeError("Doubao streaming ASR credentials are not configured")
        headers = {
            "Authorization": f"Bearer; {access_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "appid": app_key,
            "duration": settings.doubao_stream_token_duration_seconds,
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(settings.doubao_asr_sts_endpoint, json=payload, headers=headers)
            response.raise_for_status()
        body = response.json() if response.content else {}
        token = ""
        if isinstance(body, dict):
            for key in self.STS_SUCCESS_KEYS:
                value = body.get(key)
                if isinstance(value, str) and value.strip():
                    token = value.strip()
                    break
        if not token:
            raise RuntimeError("Doubao streaming ASR token response was empty")
        return {
            "url": settings.doubao_stream_asr_url,
            "auth": {
                "api_resource_id": settings.doubao_stream_asr_resource_id.strip() or "volc.bigasr.sauc.duration",
                "api_app_key": app_key,
                "api_access_key": f"Jwt; {token}",
            },
            "config": {
                "user": {"uid": uid},
                "audio": {
                    "format": "pcm",
                    "rate": 16000,
                    "bits": 16,
                    "channel": 1,
                },
                "request": {
                    "model_name": "bigmodel",
                    "show_utterances": True,
                    "enable_itn": True,
                    "enable_punc": True,
                    "enable_ddc": True,
                },
            },
            "expires_in_seconds": settings.doubao_stream_token_duration_seconds,
        }


doubao_asr = DoubaoAsrFacade()


class OpenAIWhisperAsrFacade:
    async def transcribe_audio_bytes(
        self,
        audio_bytes: bytes,
        *,
        filename: str,
        content_type: str,
        language: str | None = None,
        api_key: str,
        base_url: str,
        model: str,
    ) -> str:
        key = api_key.strip()
        if not key:
            raise RuntimeError("OpenAI-compatible ASR credentials are not configured")
        normalized_base_url = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
        url = f"{normalized_base_url}/audio/transcriptions"
        data = {"model": (model or "whisper-1").strip() or "whisper-1"}
        if language:
            data["language"] = language
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=90, write=90, pool=30)) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                files={"file": (filename, audio_bytes, content_type)},
                data=data,
            )
            response.raise_for_status()
        payload = response.json() if response.content else {}
        text = str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""
        if not text:
            raise RuntimeError("OpenAI-compatible ASR returned empty text")
        return text


openai_asr = OpenAIWhisperAsrFacade()


def schedule_out(schedule: Schedule) -> dict[str, Any]:
    payload = loads_json(schedule.payload_json, {})
    if schedule.job_kind.startswith("file_"):
        payload = _file_job_payload_metadata(payload)
    return {
        "space_id": schedule.space_id,
        "schedule_id": schedule.schedule_id,
        "name": schedule.name,
        "job_kind": schedule.job_kind,
        "enabled": schedule.enabled,
        "interval_seconds": schedule.interval_seconds,
        "target_worker_id": schedule.target_worker_id,
        "backend": schedule.backend,
        "namespace": schedule.namespace,
        "payload": payload,
        "last_run_at": schedule.last_run_at,
        "next_run_at": schedule.next_run_at,
        "created_at": schedule.created_at,
        "updated_at": schedule.updated_at,
    }
