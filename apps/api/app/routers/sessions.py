from __future__ import annotations

from app.core.resource_access import (
    _path_parts,
    capture_job_authorization,
    filter_sessions_query,
    require_extra_workspace_dirs_access,
    require_session_access,
    require_worker_access,
)
from app.core.secrets import (
    assert_secret_controls_authorized,
    has_secret_controls,
    secret_controls_signature,
)

import base64
import binascii
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import load_only, object_session
from sqlalchemy.orm.attributes import set_committed_value

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role
from app.core.config import get_settings
from app.core.job_blobs import set_job_bodies, update_job_bodies
from app.core.json import dumps_json, loads_json
from app.core.session_state import mark_session_attention_seen, set_session_status
from app.models import (
    AgentPermission,
    AgentSession,
    AgentTimeline,
    Job,
    ProviderSnapshot,
    RuntimeCapability,
    RuntimeConversation,
    RuntimeProjectionRecord,
    Worker,
    utcnow,
)
from app.routers.workspace_files import _require_workspace
from app.schemas import (
    RuntimeProjectionEnvelopeOut,
    SessionBtwIn,
    SessionControlsIn,
    SessionCreateIn,
    SessionFastToggleIn,
    SessionFileListIn,
    SessionFileCreateIn,
    SessionFileMkdirIn,
    SessionFileReadIn,
    SessionFileRenameIn,
    SessionFileSearchIn,
    SessionFileUploadIn,
    SessionFileWriteIn,
    SessionForkIn,
    SessionInputIn,
    SessionRenameIn,
    SessionStartIn,
    SubagentBubbleApprovalIn,
    WorkspaceFileTargetIn,
)
from app.runtime_fabric_service import RuntimeFabricService
from app.services import (
    EMPTY_ACTIVITY_SUMMARIES,
    NON_BACKEND_CAPABILITY_KEYS,
    SESSION_STATES,
    ensure_codex_plan_exit_permission_from_timeline,
    ensure_missing_codex_plan_exit_permission_from_session_timeline,
    ensure_session_summary_timeline_row,
    expire_pending_permissions_superseded_by_timeline,
    expire_superseded_pending_permissions,
    job_out,
    reachable_agent_backends,
    session_summary_out,
    session_out,
    strip_ansi,
    sync_session_from_timeline,
    upsert_timeline_items,
)
from app.task_lifecycle import project_task_job_lifecycle

router = APIRouter()
ACK_TITLES = {"ok", "okay", "好", "好的", "可以", "行", "继续", "继续吧", "收到", "回复了"}
HANDOFF_TIMELINE_TYPES = {"user_message", "assistant_message", "compaction", "error"}
HANDOFF_CONTEXT_LIMIT = 16
PLAN_OPTIONS_MARKER = "AGENTHUB_OPTIONS:"
ALLOWED_IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
ALLOWED_ATTACHMENT_TYPES = {
    *ALLOWED_IMAGE_TYPES.keys(),
    "application/json",
    "application/octet-stream",
    "application/pdf",
    "application/x-zip-compressed",
    "application/xml",
    "application/zip",
    "text/csv",
    "text/markdown",
    "text/plain",
    "text/xml",
}
UNSUPPORTED_VIRTUAL_SESSION_SOURCES = {"autopilot_cockpit"}
READONLY_SUBAGENT_ROLES = frozenset(
    {"research", "explore", "explorer", "guardian", "plan", "auditor", "readonly"}
)

SESSION_LIST_LOAD_ONLY = (
    AgentSession.space_id,
    AgentSession.session_id,
    AgentSession.backend,
    AgentSession.worker_id,
    AgentSession.workspace_root,
    AgentSession.project_name,
    AgentSession.namespace,
    AgentSession.mode,
    AgentSession.runtime_session_ref,
    AgentSession.status,
    AgentSession.session_role,
    AgentSession.parent_session_id,
    AgentSession.subagent_role,
    AgentSession.execution_status,
    AgentSession.execution_status_source,
    AgentSession.execution_status_seq,
    AgentSession.execution_status_observed_at,
    AgentSession.attention_status,
    AgentSession.attention_reason,
    AgentSession.attention_revision,
    AgentSession.attention_changed_at,
    AgentSession.title,
    AgentSession.display_title,
    AgentSession.custom_title,
    AgentSession.heuristic_title,
    AgentSession.llm_title,
    AgentSession.activity_summary,
    AgentSession.last_message,
    AgentSession.last_activity_at,
    AgentSession.last_role,
    AgentSession.controls_json,
    AgentSession.archived_at,
    AgentSession.updated_at,
)


def _is_machine_title(value: str) -> bool:
    normalized = value.strip().lower().replace("rollout-", "")
    if not normalized:
        return True
    if normalized in ACK_TITLES:
        return True
    # Ordinary names such as "Database refresh" contain many hex letters too.
    # Require the complete value to look like a runtime identifier.
    return re.fullmatch(r"[0-9a-f][0-9a-f_:t.\-]{7,}", normalized) is not None


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _is_idle_discovery_payload(payload: SessionCreateIn) -> bool:
    activity_summary = str(payload.activity_summary or "").strip()
    last_message = str(payload.last_message or "").strip()
    last_role = str(payload.last_role or "").strip()
    return not last_message and activity_summary in EMPTY_ACTIVITY_SUMMARIES and last_role in {"", "system"}


def _has_visible_session_activity(session: AgentSession) -> bool:
    last_message = str(session.last_message or "").strip()
    last_role = str(session.last_role or "").strip()
    return bool(last_message) and last_role not in {"", "system"}


def _payload_would_degrade_visible_activity(
    session: AgentSession,
    payload: SessionCreateIn,
    incoming_activity_at: datetime | None,
    previous_activity_at: datetime | None,
) -> bool:
    if not _has_visible_session_activity(session):
        return False
    if _is_idle_discovery_payload(payload):
        return True
    existing_message = str(session.last_message or "").strip()
    incoming_message = str(payload.last_message or "").strip()
    incoming_role = str(payload.last_role or "").strip()
    if incoming_role in {"", "system"}:
        return True
    if (
        incoming_activity_at is not None
        and previous_activity_at is not None
        and incoming_activity_at <= previous_activity_at
        and existing_message
        and incoming_message
        and incoming_message != existing_message
        and len(incoming_message) <= len(existing_message)
    ):
        return True
    return bool(
        existing_message
        and incoming_message
        and len(incoming_message) < len(existing_message)
        and existing_message.startswith(incoming_message)
    )


def _workspace_label(workspace_root: str) -> str:
    normalized = workspace_root.rstrip("/\\")
    if not normalized:
        return "workspace"
    return normalized.replace("\\", "/").split("/")[-1] or "workspace"


def _session_runtime_source(session: AgentSession) -> str:
    runtime_metadata = loads_json(session.runtime_metadata_json, {})
    if isinstance(runtime_metadata, dict):
        source = str(runtime_metadata.get("source") or "").strip()
        if source:
            return source
    metadata = loads_json(session.metadata_json, {})
    if isinstance(metadata, dict):
        source = str(metadata.get("source") or "").strip()
        if source:
            return source
    return ""


def _reject_unsupported_virtual_session(session: AgentSession, *, action: str) -> None:
    source = _session_runtime_source(session)
    if source not in UNSUPPORTED_VIRTUAL_SESSION_SOURCES:
        return
    raise HTTPException(
        status_code=409,
        detail={
            "message": f"This {action} target is a virtual AgentHub session and cannot be resumed from the OSS runtime",
            "code": "UNSUPPORTED_VIRTUAL_SESSION",
            "source": source,
            "action": action,
        },
    )


def _runtime_title(payload: SessionCreateIn) -> str | None:
    source = f"{payload.runtime_session_ref} {payload.session_id}"
    match = re.search(r"(?:rollout-)?(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})T(?P<hour>\d{2})-(?P<minute>\d{2})", source)
    if not match:
        return None
    backend = payload.backend.strip().title() or "Agent"
    return f"{backend} · {match.group('month')}-{match.group('day')} {match.group('hour')}:{match.group('minute')}"


def _readable_title(payload: SessionCreateIn) -> str:
    for value in (payload.heuristic_title, payload.display_title, payload.title, payload.last_message):
        title = " ".join(value.strip().split())
        if title and not _is_machine_title(title):
            return title[:120]
    runtime_title = _runtime_title(payload)
    if runtime_title:
        return runtime_title
    project = payload.project_name.strip() or _workspace_label(payload.workspace_root)
    backend = payload.backend.strip() or "agent"
    return f"{project} · {backend}"


def _session_visibility_fingerprint(session: AgentSession) -> tuple[object, ...]:
    return (
        session.space_id,
        session.backend,
        session.worker_id,
        session.workspace_root,
        session.project_name,
        session.namespace,
        session.mode,
        session.runtime_session_ref,
        session.status,
        session.session_role,
        session.parent_session_id,
        session.subagent_role,
        session.title,
        session.display_title,
        session.custom_title,
        session.heuristic_title,
        session.llm_title,
        session.activity_summary,
        session.last_message,
        session.last_activity_at,
        session.last_role,
        session.controls_json,
        session.archived_at,
    )


def _session_ordering():
    attention_rank = case(
        (AgentSession.status == "needs_reply", 0),
        (AgentSession.status == "running", 1),
        (AgentSession.status == "queued", 2),
        else_=3,
    )
    return (
        attention_rank.asc(),
        AgentSession.last_activity_at.is_(None).asc(),
        AgentSession.last_activity_at.desc(),
        AgentSession.updated_at.desc(),
    )


def _require_worker_backend_available(db: DbSession, space_id: str | None, worker_id: str, backend: str) -> Worker:
    worker = db.query(Worker).filter(Worker.space_id == space_id, Worker.worker_id == worker_id).one_or_none()
    if worker is None:
        raise HTTPException(
            status_code=409,
            detail={"message": "Worker is not registered", "code": "WORKER_UNAVAILABLE"},
        )
    if worker.status == "offline":
        raise HTTPException(status_code=409, detail={"message": "Worker is offline", "code": "WORKER_OFFLINE"})
    reachable_backends = set(reachable_agent_backends(loads_json(worker.reachable_backends_json, [])))
    normalized_backend = backend.strip().lower()
    if normalized_backend in NON_BACKEND_CAPABILITY_KEYS or normalized_backend not in reachable_backends:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"Worker {worker_id} cannot run {backend}",
                "code": "WORKER_BACKEND_UNAVAILABLE",
            },
        )
    return worker


def _require_worker_backend(db: DbSession, session: AgentSession) -> None:
    _require_worker_backend_available(db, session.space_id, session.worker_id, session.backend)


def _require_codex_native_fast(db: DbSession, session: AgentSession) -> None:
    _require_worker_backend(db, session)
    if session.backend.strip().lower() != "codex":
        raise HTTPException(
            status_code=409,
            detail={"message": "Native fast mode is only available for Codex sessions", "code": "FAST_MODE_UNAVAILABLE"},
        )


def _active_session_input_job_status(db: DbSession, session_id: str, space_id: str | None) -> str | None:
    row = (
        db.query(Job.status)
        .filter(Job.space_id == space_id)
        .filter(Job.target_session_id == session_id)
        .filter(Job.kind == "session_input")
        .filter(Job.status.in_(["running", "queued"]))
        .order_by(case((Job.status == "running", 0), else_=1).asc(), Job.updated_at.desc())
        .first()
    )
    return row[0] if row is not None else None

def _session_has_pending_permission(db: DbSession, session_id: str, space_id: str | None) -> bool:
    return (
        db.query(AgentPermission.permission_id)
        .filter(AgentPermission.space_id == space_id)
        .filter(AgentPermission.session_id == session_id)
        .filter(AgentPermission.status == "pending")
        .first()
        is not None
    )


def _merged_discovered_status(db: DbSession, session: AgentSession, discovered_status: str) -> str:
    if _session_has_pending_permission(db, session.session_id, session.space_id):
        return "needs_reply"
    active_input_status = _active_session_input_job_status(db, session.session_id, session.space_id)
    if active_input_status:
        return active_input_status
    return discovered_status


def _session_runtime_busy(session: AgentSession) -> bool:
    if session.status != "running":
        return False
    if session.last_activity_at is None:
        return True
    runtime_busy_seconds = max(get_settings().claimed_job_stale_seconds * 2, 1800)
    return session.last_activity_at + timedelta(seconds=runtime_busy_seconds) > utcnow()


def _handoff_text(value: str, limit: int = 1200) -> str:
    compacted = " ".join(strip_ansi(value).split())
    return f"{compacted[: limit - 3]}..." if len(compacted) > limit else compacted


def _session_handoff_context(db: DbSession, session: AgentSession) -> dict[str, object]:
    rows = (
        db.query(AgentTimeline)
        .filter(AgentTimeline.space_id == session.space_id)
        .filter(AgentTimeline.session_id == session.session_id)
        .filter(AgentTimeline.item_type.in_(HANDOFF_TIMELINE_TYPES))
        .filter(AgentTimeline.text != "")
        .order_by(AgentTimeline.seq.desc())
        .limit(HANDOFF_CONTEXT_LIMIT)
        .all()
    )
    timeline: list[dict[str, object]] = []
    seen: set[tuple[str, str, str]] = set()
    for row in reversed(rows):
        text = _handoff_text(row.text)
        if not text:
            continue
        role = row.role or ("assistant" if row.item_type == "assistant_message" else "user" if row.item_type == "user_message" else "system")
        key = (row.item_type, role, text)
        if key in seen:
            continue
        seen.add(key)
        timeline.append(
            {
                "seq": row.seq,
                "item_type": row.item_type,
                "role": role,
                "text": text,
            }
        )
    return {
        "session_id": session.session_id,
        "backend": session.backend,
        "worker_id": session.worker_id,
        "workspace_root": session.workspace_root,
        "project_name": session.project_name,
        "session_role": session.session_role,
        "subagent_role": session.subagent_role,
        "title": _handoff_text(session.custom_title or session.display_title or session.heuristic_title or session.title or session.session_id, 160),
        "activity_summary": _handoff_text(session.activity_summary or session.last_message or "", 1200),
        "last_message": _handoff_text(session.last_message or "", 1200),
        "timeline": timeline,
    }


def _plan_prompt(raw_prompt: str, backend: str) -> str:
    backend_label = backend.strip() or "agent"
    return (
        f"进入 AgentHub 计划模式。你正在控制 {backend_label} session。\n"
        "要求：不要修改文件，不要运行会写入的命令，不要直接执行方案。\n"
        "先用简洁步骤列出计划、风险和需要用户选择的选项。\n"
        "如果有多个可执行方向，最后必须输出下面这个标记和编号选项：\n"
        f"{PLAN_OPTIONS_MARKER}\n"
        "1. <选项一>\n"
        "2. <选项二>\n"
        "如果只有一个自然下一步，也输出：\n"
        f"{PLAN_OPTIONS_MARKER}\n"
        "1. 按这个计划执行\n"
        "2. 调整计划\n\n"
        f"用户目标：{raw_prompt}"
    )


def _is_goal_command(prompt: str) -> bool:
    text = prompt.lstrip()
    if not text.lower().startswith("/goal"):
        return False
    return len(text) == 5 or text[5].isspace()


def _goal_prompt(raw_prompt: str, backend: str) -> str:
    goal_text = raw_prompt.lstrip()[5:].strip()
    backend_label = backend.strip() or "agent"
    if not goal_text:
        return raw_prompt
    return (
        f"进入 AgentHub 目标推进模式。你正在控制 {backend_label} session。\n"
        "要求：围绕下面这个目标持续推进，优先自己完成，只有在确实缺少信息、权限或需要用户决策时再停下来。\n"
        "如果需要用户决策，明确列出你需要的选择；如果可以直接做，就直接开始做并持续推进。\n\n"
        f"目标：{goal_text}"
    )


def _controls_for_reply_mode(backend: str, controls: dict[str, object], reply_mode: str) -> dict[str, object]:
    next_controls = dict(controls)
    if reply_mode != "plan":
        return next_controls
    backend_name = backend.strip().lower()
    base_backend = backend_name.split(":", 1)[0]
    if base_backend == "codex":
        return next_controls
    next_controls.pop("yolo", None)
    if str(next_controls.get("sandbox_mode") or "").strip().lower() == "danger-full-access":
        next_controls["sandbox_mode"] = "read-only"
    if base_backend in {"claude", "grok", "gemini", "agy", "qwen", "codebuddy", "workbuddy", "zai", "qcode"}:
        next_controls["permission_mode"] = "plan"
    elif base_backend == "opencode":
        next_controls["agent"] = "plan"
    else:
        next_controls.setdefault("permission_mode", "plan")
    return next_controls

NATIVE_GOAL_BACKENDS = {"codex"}


def _provider_native_goal_command(
    db: DbSession,
    *,
    space_id: str | None,
    worker_id: str,
    backend: str,
) -> bool | None:
    snapshot = (
        db.query(ProviderSnapshot)
        .filter(
            ProviderSnapshot.space_id == space_id,
            ProviderSnapshot.worker_id == worker_id,
            ProviderSnapshot.backend == backend.strip().lower(),
        )
        .one_or_none()
    )
    if snapshot is None:
        return None
    features = loads_json(snapshot.features_json, {})
    value = features.get("native_goal_command") if isinstance(features, dict) else None
    return value if isinstance(value, bool) else None


def _is_native_goal_command(db: DbSession, session: AgentSession, prompt: str) -> bool:
    if not _is_goal_command(prompt):
        return False
    runtime_value = _provider_native_goal_command(
        db,
        space_id=session.space_id,
        worker_id=session.worker_id,
        backend=session.backend,
    )
    if runtime_value is not None:
        return runtime_value
    return session.backend.strip().lower() in NATIVE_GOAL_BACKENDS


ELEVATED_SUBAGENT_PERMISSION_MODES = frozenset({"bypasspermissions", "dontask", "auto"})
ELEVATED_SUBAGENT_APPROVAL_MODES = frozenset({"yolo", "never"})


def _normalize_controls(value: Mapping[str, object] | None, *, backend: str | None = None) -> dict[str, object]:
    controls = (
        {
            k: v
            for k, v in value.items()
            if isinstance(k, str) and not k.startswith("_")
        }
        if isinstance(value, Mapping)
        else {}
    )
    backend_name = (backend or "").strip().lower()
    base_backend = backend_name.split(":", 1)[0]
    if base_backend == "claude":
        permission = str(controls.get("permission_mode") or "").strip()
        legacy_approval = str(controls.get("approval_mode") or "").strip()
        if not permission and legacy_approval.lower() == "never":
            controls["permission_mode"] = "bypassPermissions"
        controls.pop("approval_mode", None)
    return controls


def _has_elevated_subagent_controls(controls: Mapping[str, object] | None) -> bool:
    if not isinstance(controls, Mapping):
        return False
    raw_refs = controls.get("secret_refs")
    has_refs = (
        bool([item for item in raw_refs if str(item).strip()])
        if isinstance(raw_refs, list)
        else bool(raw_refs and str(raw_refs).strip())
    )
    if has_refs or has_secret_controls(controls):
        return True
    if controls.get("yolo") is True or controls.get("always_approve") is True:
        return True
    if str(controls.get("sandbox_mode") or "").strip().lower() == "danger-full-access":
        return True
    if str(controls.get("permission_mode") or "").strip().lower() in ELEVATED_SUBAGENT_PERMISSION_MODES:
        return True
    if str(controls.get("mode") or "").strip().lower() == "auto":
        return True
    if str(controls.get("approval_mode") or "").strip().lower() in ELEVATED_SUBAGENT_APPROVAL_MODES:
        return True
    return False


def _assert_subagent_controls_ceiling(controls: Mapping[str, object] | None) -> None:
    if _has_elevated_subagent_controls(controls):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN",
                "message": "Subagent sessions cannot attach secret references or bypass sandbox/permission controls",
            },
        )


def _sanitize_subagent_controls(controls: Mapping[str, object] | None) -> dict[str, object]:
    cleaned = (
        {
            k: v
            for k, v in controls.items()
            if isinstance(k, str) and not k.startswith("_")
        }
        if isinstance(controls, Mapping)
        else {}
    )
    cleaned.pop("secret_refs", None)
    cleaned.pop("secret_environment", None)
    cleaned.pop("secret_namespace", None)
    cleaned.pop("always_approve", None)
    if "yolo" in cleaned:
        cleaned["yolo"] = False
    if str(cleaned.get("sandbox_mode") or "").strip().lower() == "danger-full-access":
        cleaned["sandbox_mode"] = "workspace-write"
    if str(cleaned.get("permission_mode") or "").strip().lower() in ELEVATED_SUBAGENT_PERMISSION_MODES:
        cleaned.pop("permission_mode", None)
    if str(cleaned.get("mode") or "").strip().lower() == "auto":
        cleaned.pop("mode", None)
    if str(cleaned.get("approval_mode") or "").strip().lower() in ELEVATED_SUBAGENT_APPROVAL_MODES:
        cleaned.pop("approval_mode", None)
    return cleaned


def _is_readonly_controls(controls: Mapping[str, object] | None) -> bool:
    if not isinstance(controls, Mapping):
        return False
    return (
        str(controls.get("sandbox_mode") or "").strip().lower() == "read-only"
        or str(controls.get("permission_mode") or "").strip().lower() == "plan"
        or str(controls.get("mode") or "").strip().lower() == "plan"
        or str(controls.get("agent") or "").strip().lower() == "plan"
    )


def _bubble_approval_available(session: AgentSession, db: DbSession | None = None) -> bool:
    parent_id = (session.parent_session_id or "").strip()
    if not parent_id:
        return False
    if db is None:
        return True
    parent = (
        db.query(AgentSession)
        .filter(
            AgentSession.space_id == session.space_id,
            AgentSession.session_id == parent_id,
        )
        .one_or_none()
    )
    return parent is not None and (parent.session_role or "primary") == "primary"


def _parse_iso_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _naive_utc(parsed)


def _active_subagent_bubble_approval(
    session: AgentSession,
    *,
    now: datetime | None = None,
) -> dict[str, object] | None:
    if (session.session_role or "primary") != "subagent":
        return None
    parent_id = (session.parent_session_id or "").strip()
    if not parent_id:
        return None
    metadata = loads_json(session.metadata_json, {})
    if not isinstance(metadata, dict):
        return None
    approval = metadata.get("subagent_bubble_approval")
    if not isinstance(approval, dict):
        return None
    if str(approval.get("parent_session_id") or "").strip() != parent_id:
        return None
    expires_at = _parse_iso_utc(approval.get("expires_at"))
    current_now = _naive_utc(now) or utcnow()
    if expires_at is None or expires_at <= current_now:
        return None
    scope = str(approval.get("scope") or "single_turn").strip()
    remaining_turns = approval.get("remaining_turns")
    if scope == "single_turn":
        if not isinstance(remaining_turns, int) or isinstance(remaining_turns, bool) or remaining_turns <= 0:
            return None
    elif remaining_turns is not None:
        if not isinstance(remaining_turns, int) or isinstance(remaining_turns, bool) or remaining_turns <= 0:
            return None
    return dict(approval)


def _consume_subagent_bubble_approval_turn(
    session: AgentSession,
    *,
    db: DbSession | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    active_db = db or object_session(session)
    if active_db is None:
        raise RuntimeError("Database session required to consume subagent bubble approval")
    current_now = _naive_utc(now) or utcnow()

    for _attempt in range(3):
        space_pred = (
            AgentSession.space_id.is_(None)
            if session.space_id is None
            else (AgentSession.space_id == session.space_id)
        )
        row = active_db.execute(
            select(
                AgentSession.session_role,
                AgentSession.parent_session_id,
                AgentSession.metadata_json,
            ).where(
                space_pred,
                AgentSession.session_id == session.session_id,
            )
        ).first()
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"},
            )
        set_committed_value(session, "session_role", row.session_role)
        set_committed_value(session, "parent_session_id", row.parent_session_id)
        expected_meta = row.metadata_json
        set_committed_value(session, "metadata_json", expected_meta)

        approval = _active_subagent_bubble_approval(session, now=current_now)
        if approval is None:
            _reject_subagent_direct_mutation(session, db=active_db)

        scope = str(approval.get("scope") or "single_turn").strip()
        remaining_turns = approval.get("remaining_turns")
        needs_decrement = scope == "single_turn" or (
            isinstance(remaining_turns, int) and not isinstance(remaining_turns, bool)
        )
        if not needs_decrement:
            return approval

        next_remaining = max(0, int(remaining_turns or 0) - 1)
        next_approval = dict(approval)
        next_approval["remaining_turns"] = next_remaining
        metadata = loads_json(expected_meta, {})
        next_metadata = dict(metadata) if isinstance(metadata, dict) else {}
        next_metadata["subagent_bubble_approval"] = next_approval
        next_meta_json = dumps_json(next_metadata)

        res = active_db.execute(
            update(AgentSession)
            .where(
                space_pred,
                AgentSession.session_id == session.session_id,
                AgentSession.metadata_json == expected_meta,
            )
            .values(metadata_json=next_meta_json, updated_at=current_now)
            .execution_options(synchronize_session=False)
        )
        if res.rowcount == 1:
            set_committed_value(session, "metadata_json", next_meta_json)
            set_committed_value(session, "updated_at", current_now)
            return approval

    _reject_subagent_direct_mutation(session, db=active_db)
    raise AssertionError("unreachable")


def _reject_subagent_direct_mutation(
    session: AgentSession,
    *,
    db: DbSession | None = None,
) -> None:
    if session.session_role == "subagent":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SUBAGENT_DIRECT_MUTATION_FORBIDDEN",
                "message": "Subagent is subordinate to its primary session; interact with the primary session or enable explicit override.",
                "parent_session_id": session.parent_session_id,
                "bubble_approval_available": _bubble_approval_available(session, db),
            },
        )


def _apply_readonly_controls(backend: str, controls: dict[str, object]) -> dict[str, object]:
    base_backend = backend.strip().lower().split(":", 1)[0]
    if base_backend == "codex":
        controls["sandbox_mode"] = "read-only"
    elif base_backend == "opencode":
        controls["agent"] = "plan"
    elif base_backend in {"claude", "grok", "gemini", "agy", "qwen", "codebuddy", "workbuddy", "zai", "qcode"}:
        controls["permission_mode"] = "plan"
        if base_backend == "agy":
            controls["mode"] = "plan"
    else:
        controls["sandbox_mode"] = "read-only"
        controls["permission_mode"] = "plan"
    return controls


def _apply_workspace_write_controls(backend: str, controls: dict[str, object]) -> dict[str, object]:
    base_backend = backend.strip().lower().split(":", 1)[0]
    if base_backend == "codex":
        controls["sandbox_mode"] = "workspace-write"
    elif base_backend == "agy":
        if str(controls.get("permission_mode") or "").strip().lower() == "plan":
            controls.pop("permission_mode", None)
        controls["mode"] = "accept-edits"
    elif base_backend in {"gemini", "qwen"}:
        if str(controls.get("permission_mode") or "").strip().lower() == "plan":
            controls.pop("permission_mode", None)
        controls["approval_mode"] = "auto_edit"
    elif base_backend == "opencode":
        if str(controls.get("agent") or "").strip().lower() == "plan":
            controls.pop("agent", None)
    elif base_backend in {"claude", "grok", "codebuddy", "workbuddy", "zai", "qcode"}:
        controls["permission_mode"] = "acceptEdits"
    else:
        controls["sandbox_mode"] = "workspace-write"
    return controls


def _clamp_subagent_override_controls(
    db: DbSession,
    session: AgentSession,
    controls: dict[str, object],
    *,
    allow_workspace_write: bool | None = None,
) -> dict[str, object]:
    clamped = {
        k: v
        for k, v in controls.items()
        if isinstance(k, str) and not k.startswith("_")
    }
    clamped.pop("secret_refs", None)
    clamped.pop("secret_environment", None)
    clamped.pop("secret_namespace", None)
    clamped.pop("always_approve", None)
    clamped["yolo"] = False
    base_backend = (session.backend or "").strip().lower().split(":", 1)[0]
    if str(clamped.get("sandbox_mode") or "").strip().lower() == "danger-full-access":
        clamped["sandbox_mode"] = "workspace-write"
    if str(clamped.get("permission_mode") or "").strip().lower() in ELEVATED_SUBAGENT_PERMISSION_MODES:
        if base_backend == "agy":
            clamped.pop("permission_mode", None)
        else:
            clamped["permission_mode"] = "default"
    if str(clamped.get("mode") or "").strip().lower() == "auto":
        clamped["mode"] = "accept-edits" if base_backend == "agy" else "default"
    if str(clamped.get("approval_mode") or "").strip().lower() in ELEVATED_SUBAGENT_APPROVAL_MODES:
        if base_backend in {"gemini", "qwen"}:
            clamped["approval_mode"] = "default"
        else:
            clamped.pop("approval_mode", None)

    parent_readonly = False
    if session.parent_session_id:
        parent = (
            db.query(AgentSession)
            .filter(
                AgentSession.space_id == session.space_id,
                AgentSession.session_id == session.parent_session_id,
            )
            .one_or_none()
        )
        if parent is not None:
            parent_controls = _normalize_controls(
                loads_json(parent.controls_json, {}), backend=parent.backend
            )
            if _is_readonly_controls(parent_controls):
                parent_readonly = True
            parent_approval = str(parent_controls.get("approval_mode") or "").strip()
            if parent_approval in {"untrusted", "on-request", "on-failure"} and (
                str(clamped.get("approval_mode") or "").strip().lower() in {"", "never", "yolo"}
            ):
                clamped["approval_mode"] = parent_approval

    role_readonly = (session.subagent_role or "").strip().lower() in READONLY_SUBAGENT_ROLES
    force_readonly = parent_readonly or role_readonly

    if allow_workspace_write is True:
        if force_readonly:
            _apply_readonly_controls(session.backend, clamped)
        else:
            _apply_workspace_write_controls(session.backend, clamped)
        return clamped

    if allow_workspace_write is False or force_readonly:
        _apply_readonly_controls(session.backend, clamped)
        return clamped

    return clamped


def _job_project_name(workspace_root: str, project_name: str | None) -> str:
    return (project_name or "").strip() or _workspace_label(workspace_root)


def _create_worker_job(
    *,
    db: DbSession,
    actor: Actor,
    kind: str,
    worker_id: str,
    backend: str,
    workspace_root: str,
    namespace: str,
    payload: dict[str, object],
    target_session_id: str | None = None,
) -> Job:
    if kind.startswith("file_"):
        _, workspace_root = _require_workspace(db, actor, WorkspaceFileTargetIn(
            worker_id=worker_id, workspace_root=workspace_root,
        ), allow_descendant=True)
    job = Job(
        space_id=actor.space_id,
        kind=kind,
        target_session_id=target_session_id,
        worker_id=worker_id,
        backend=backend,
        workspace_root=workspace_root,
        namespace=namespace,
        created_by=actor.actor_id,
    )
    set_job_bodies(db, job, payload_json=dumps_json(payload))
    db.add(job)
    db.flush()
    capture_job_authorization(db, job, actor)
    return job


def upsert_session(
    db: DbSession,
    payload: SessionCreateIn,
    *,
    space_id: str | None,
    sanitize_subagent_privileges: bool = False,
    defer_summary_materialization: bool = False,
) -> AgentSession:
    from app.privacy_deletion import guard_session_content
    guard_session_content(db, space_id, payload.session_id, lock=True)
    if payload.status not in SESSION_STATES:
        raise HTTPException(status_code=400, detail={"message": "Invalid session status", "code": "SESSION_STATUS_INVALID"})
    if payload.parent_session_id and payload.parent_session_id == payload.session_id:
        raise HTTPException(status_code=422, detail={"message": "parent_session_id cannot equal session_id", "code": "SESSION_PARENT_SELF"})
    session = db.query(AgentSession).filter(AgentSession.space_id == space_id, AgentSession.session_id == payload.session_id).one_or_none()
    if session is not None and session.worker_id != payload.worker_id:
        raise HTTPException(409, detail={"code": "SESSION_WORKER_MISMATCH", "message": "Session belongs to another worker"})
    is_new_session = session is None
    if session is None:
        session = AgentSession(space_id=space_id, session_id=payload.session_id)
        db.add(session)
    elif session.space_id is None:
        session.space_id = space_id
    previous_visibility = None if is_new_session else _session_visibility_fingerprint(session)
    previous_activity_at = session.last_activity_at
    effective_role = (
        "subagent"
        if payload.session_role == "subagent"
        or (not is_new_session and session.session_role == "subagent")
        else "primary"
    )
    existing_controls = _normalize_controls(loads_json(session.controls_json, {}), backend=payload.backend)
    incoming_controls = _normalize_controls(payload.controls, backend=payload.backend)
    transitioning_to_subagent = (
        not is_new_session and session.session_role != "subagent" and effective_role == "subagent"
    )
    if effective_role == "subagent" and (sanitize_subagent_privileges or transitioning_to_subagent):
        existing_controls = _sanitize_subagent_controls(existing_controls)
        if sanitize_subagent_privileges:
            incoming_controls = _sanitize_subagent_controls(incoming_controls)
    runtime_metadata = dict(payload.runtime_metadata)
    timeline_items = runtime_metadata.pop("timeline", [])
    session.backend = payload.backend
    session.worker_id = payload.worker_id
    session.workspace_root = payload.workspace_root
    session.project_name = payload.project_name
    session.namespace = payload.namespace
    session.mode = payload.mode
    session.runtime_session_ref = payload.runtime_session_ref
    session.session_role = effective_role
    if payload.parent_session_id is not None:
        if (
            not is_new_session
            and session.parent_session_id
            and payload.parent_session_id != session.parent_session_id
        ):
            if not sanitize_subagent_privileges:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "SUBAGENT_REPARENT_FORBIDDEN",
                        "message": "Cannot change parent_session_id of an existing session",
                    },
                )
        else:
            session.parent_session_id = payload.parent_session_id
    if payload.subagent_role is not None:
        session.subagent_role = payload.subagent_role
    set_session_status(
        session,
        _merged_discovered_status(db, session, payload.status),
        source="worker",
    )
    heuristic_title = _readable_title(payload)
    display_title = session.custom_title or payload.custom_title or payload.llm_title or heuristic_title
    if payload.custom_title:
        session.custom_title = payload.custom_title
    session.heuristic_title = heuristic_title
    session.llm_title = payload.llm_title
    session.display_title = display_title
    session.title = display_title
    incoming_activity_at = _naive_utc(payload.last_activity_at)
    should_accept_activity = previous_activity_at is None or (
        incoming_activity_at is not None and incoming_activity_at >= previous_activity_at
    )
    should_preserve_visible_activity = (
        not is_new_session
        and should_accept_activity
        and _payload_would_degrade_visible_activity(session, payload, incoming_activity_at, previous_activity_at)
    )
    if should_accept_activity and not should_preserve_visible_activity:
        session.activity_summary = payload.activity_summary or payload.last_message or "当前空闲"
        session.last_message = payload.last_message
        session.last_activity_at = incoming_activity_at
        session.last_role = payload.last_role or session.last_role
    elif not session.activity_summary:
        session.activity_summary = payload.activity_summary or payload.last_message or "当前空闲"
    session.controls_json = dumps_json(_normalize_controls(existing_controls or incoming_controls, backend=payload.backend))
    session.runtime_metadata_json = dumps_json(runtime_metadata)
    merged_metadata = dict(payload.metadata)
    if (
        not is_new_session
        and effective_role == "subagent"
        and "subagent_bubble_approval" not in merged_metadata
    ):
        prev_metadata = loads_json(session.metadata_json, {})
        if isinstance(prev_metadata, dict) and isinstance(prev_metadata.get("subagent_bubble_approval"), dict):
            prev_approval = prev_metadata["subagent_bubble_approval"]
            if str(prev_approval.get("parent_session_id") or "").strip() == (session.parent_session_id or "").strip():
                merged_metadata["subagent_bubble_approval"] = prev_approval
    session.metadata_json = dumps_json(merged_metadata)
    if isinstance(timeline_items, list) and timeline_items:
        saved_items = upsert_timeline_items(db, session.session_id, timeline_items, replace=True, space_id=session.space_id)
        sync_session_from_timeline(db, session)
        expire_pending_permissions_superseded_by_timeline(db, session, saved_items)
        ensure_codex_plan_exit_permission_from_timeline(db, session, saved_items)
        if (session.backend or "").strip().lower() == "codex" and session.archived_at is None:
            ensure_missing_codex_plan_exit_permission_from_session_timeline(
                db,
                session,
                source_type="timeline",
            )
    elif is_new_session or previous_visibility != _session_visibility_fingerprint(session):
        session.updated_at = utcnow()
    is_aoap_connector_turn = (
        isinstance(payload.metadata, dict)
        and payload.metadata.get("source") == "aoap.connector.v1"
    )
    if not defer_summary_materialization and not is_aoap_connector_turn:
        ensure_session_summary_timeline_row(db, session)
        if (
            (session.backend or "").strip().lower() == "codex"
            and session.archived_at is None
            and (session.last_role or "").strip() != "user"
            and re.search(r"</?\s*proposed_plan\b", strip_ansi(session.last_message or ""), flags=re.IGNORECASE)
        ):
            ensure_missing_codex_plan_exit_permission_from_session_timeline(
                db,
                session,
                source_type="session_upsert",
            )
    return session


@router.post("/api/sessions")
def create_session(
    payload: SessionCreateIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_worker_access(db, actor, payload.worker_id, "worker.execute", payload.workspace_root)
    existing = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == payload.session_id).one_or_none()
    effective_role = (
        "subagent"
        if payload.session_role == "subagent"
        or (existing is not None and existing.session_role == "subagent")
        else "primary"
    )
    normalized_payload_controls = _normalize_controls(payload.controls, backend=payload.backend)
    if effective_role == "subagent":
        _assert_subagent_controls_ceiling(normalized_payload_controls)
    if payload.parent_session_id:
        from app.privacy_deletion import guard_session_content
        from app.routers.open_agents import _assert_no_parent_cycle
        _assert_no_parent_cycle(db, actor.space_id, payload.session_id, payload.parent_session_id)
        parent_row = (
            db.query(AgentSession)
            .filter(
                AgentSession.space_id == actor.space_id,
                AgentSession.session_id == payload.parent_session_id,
            )
            .one_or_none()
        )
        if parent_row is not None:
            require_session_access(db, actor, payload.parent_session_id, "session.control")
        else:
            guard_session_content(db, actor.space_id, payload.parent_session_id, lock=False)
    assert_secret_controls_authorized(actor, normalized_payload_controls, job_kind="session_start")
    require_extra_workspace_dirs_access(db, actor, payload.worker_id, "worker.execute", normalized_payload_controls)
    if existing is not None:
        require_session_access(db, actor, payload.session_id, "session.control")
        if (
            existing.parent_session_id
            and payload.parent_session_id is not None
            and payload.parent_session_id != existing.parent_session_id
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "SUBAGENT_REPARENT_FORBIDDEN",
                    "message": "Cannot change parent_session_id of an existing session",
                },
            )
        existing_controls = _normalize_controls(loads_json(existing.controls_json, {}), backend=existing.backend)
        if has_secret_controls(existing_controls) and actor.space_role not in {"admin", "owner"}:
            incoming_ns = (payload.namespace or "default").strip() or "default"
            existing_ns = (existing.namespace or "default").strip() or "default"
            if (
                payload.worker_id != existing.worker_id
                or payload.backend.strip().lower() != (existing.backend or "").strip().lower()
                or _path_parts(payload.workspace_root) != _path_parts(existing.workspace_root)
                or incoming_ns != existing_ns
                or (payload.runtime_session_ref or "") != (existing.runtime_session_ref or "")
            ):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "message": "Admin role required to retarget or rescope a session with secret references",
                        "code": "SECRET_ADMIN_REQUIRED",
                    },
                )
    defer_initial_stub_summary = (
        existing is None
        and not (payload.last_role or "").strip()
        and not (payload.metadata or {}).get("timeline")
    )
    session = upsert_session(
        db,
        payload,
        space_id=actor.space_id,
        defer_summary_materialization=defer_initial_stub_summary,
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="session",
        source_id=session.session_id,
        event_type="session.upsert",
    )
    db.commit()
    return {"session": session_out(session)}


def _encode_sessions_page_cursor(value: datetime | None, session_id: str) -> str:
    ts = value or datetime.fromtimestamp(0, tz=timezone.utc).replace(tzinfo=None)
    aware = ts.astimezone(timezone.utc) if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
    return f"{aware.isoformat()}|{session_id}"


def _decode_sessions_page_cursor(cursor: str) -> tuple[datetime, str]:
    raw_ts, sep, raw_sid = cursor.partition("|")
    if not sep or not raw_sid.strip():
        raise HTTPException(
            status_code=400,
            detail={"message": "Invalid session pagination cursor", "code": "SESSION_CURSOR_INVALID"},
        )
    try:
        parsed = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"message": "Invalid session pagination cursor", "code": "SESSION_CURSOR_INVALID"},
        ) from exc
    naive_utc = parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
    return naive_utc, raw_sid.strip()


@router.get("/api/sessions")
def list_sessions(
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
    backend: str | None = None,
    project: str | None = None,
    worker: str | None = None,
    status: str | None = None,
    search: str = "",
    archived: bool = False,
    include_subagents: bool = Query(default=False),
    parent_session_id: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=500),
    cursor: str | None = Query(default=None),
):
    query = db.query(AgentSession).options(load_only(*SESSION_LIST_LOAD_ONLY)).filter(AgentSession.space_id == actor.space_id)
    query = filter_sessions_query(db, actor, query)
    query = query.filter(AgentSession.archived_at.is_not(None) if archived else AgentSession.archived_at.is_(None))
    if parent_session_id is not None:
        query = query.filter(AgentSession.parent_session_id == parent_session_id)
    elif not include_subagents:
        query = query.filter(AgentSession.session_role == "primary")
    if backend:
        query = query.filter(AgentSession.backend == backend)
    if project:
        query = query.filter(AgentSession.project_name == project)
    if worker:
        query = query.filter(AgentSession.worker_id == worker)
    if status:
        query = query.filter(AgentSession.status == status)

    if limit is None:
        sessions = query.order_by(*_session_ordering()).all()
        if search.strip():
            needle = search.strip().lower()
            sessions = [
                session
                for session in sessions
                if needle
                in " ".join(
                    [
                        session.custom_title or "",
                        session.display_title,
                        session.heuristic_title,
                        session.activity_summary,
                        session.project_name,
                        session.backend,
                        session.last_message,
                    ]
                ).lower()
            ]
        return {"items": [session_summary_out(session) for session in sessions]}

    page_limit = limit if limit is not None else 200
    sort_ts = func.coalesce(AgentSession.last_activity_at, AgentSession.updated_at)
    if cursor:
        cursor_ts, cursor_sid = _decode_sessions_page_cursor(cursor)
        query = query.filter(
            or_(
                sort_ts < cursor_ts,
                and_(sort_ts == cursor_ts, AgentSession.session_id < cursor_sid),
            )
        )
    ordered = query.order_by(sort_ts.desc(), AgentSession.session_id.desc())
    if search.strip():
        needle = search.strip().lower()
        matched = [
            session
            for session in ordered.all()
            if needle
            in " ".join(
                [
                    session.custom_title or "",
                    session.display_title,
                    session.heuristic_title,
                    session.activity_summary,
                    session.project_name,
                    session.backend,
                    session.last_message,
                ]
            ).lower()
        ]
        raw_page = matched[: page_limit + 1]
    else:
        raw_page = ordered.limit(page_limit + 1).all()

    has_more = len(raw_page) > page_limit
    page_rows = raw_page[:page_limit]
    next_cursor = (
        _encode_sessions_page_cursor(
            page_rows[-1].last_activity_at or page_rows[-1].updated_at,
            page_rows[-1].session_id,
        )
        if has_more and page_rows
        else None
    )
    return {
        "items": [session_summary_out(session) for session in page_rows],
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


def _require_session(db: DbSession, space_id: str | None, session_id: str) -> AgentSession:
    session = db.query(AgentSession).filter(AgentSession.space_id == space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    return session


def _descendant_subagents(
    db: DbSession,
    space_id: str | None,
    root_session_id: str,
    *,
    actor: Actor | None = None,
    action: str = "session.control",
) -> list[AgentSession]:
    from app.core.resource_access import _authorized_session_ids
    from app.privacy_deletion_models import SessionPrivacyTombstone

    authorized_ids: set[str] | None = (
        set(_authorized_session_ids(db, actor, action))
        if actor is not None
        else None
    )
    tombstoned_subquery = select(SessionPrivacyTombstone.session_id).where(
        SessionPrivacyTombstone.space_id == space_id
    )
    descendants: list[AgentSession] = []
    visited: set[str] = {root_session_id}
    frontier: list[str] = [root_session_id]
    depth = 0
    while frontier and depth < 8:
        depth += 1
        children = (
            db.query(AgentSession)
            .filter(
                AgentSession.space_id == space_id,
                AgentSession.parent_session_id.in_(frontier),
                AgentSession.session_role == "subagent",
                ~AgentSession.session_id.in_(tombstoned_subquery),
            )
            .all()
        )
        next_frontier: list[str] = []
        for child in children:
            if child.session_id in visited:
                continue
            visited.add(child.session_id)
            if authorized_ids is not None and child.session_id not in authorized_ids:
                continue
            descendants.append(child)
            next_frontier.append(child.session_id)
        frontier = next_frontier
    return descendants


def _set_session_archive(
    *,
    session_id: str,
    archived: bool,
    db: DbSession,
    actor: Actor,
) -> dict[str, object]:
    session = _require_session(db, actor.space_id, session_id)
    now = utcnow()
    session.archived_at = now if archived else None
    session.updated_at = now
    if session.session_role != "subagent":
        for child in _descendant_subagents(db, actor.space_id, session.session_id, actor=actor):
            child.archived_at = now if archived else None
            child.updated_at = now
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="session",
        source_id=session.session_id,
        event_type="session.archive" if archived else "session.unarchive",
    )
    db.commit()
    return {"session": session_out(session)}


class SessionBatchArchiveIn(BaseModel):
    session_ids: list[str] = Field(min_length=1, max_length=200)
    archived: bool = True


@router.post("/api/sessions/archive-batch")
def archive_sessions_batch(
    payload: SessionBatchArchiveIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    now = utcnow()
    updated_sessions: list[AgentSession] = []
    seen_ids: set[str] = set()
    for raw_sid in payload.session_ids:
        sid = raw_sid.strip()
        if not sid or sid in seen_ids:
            continue
        seen_ids.add(sid)
        require_session_access(db, actor, sid, "session.control")
        session = _require_session(db, actor.space_id, sid)
        session.archived_at = now if payload.archived else None
        session.updated_at = now
        if session.session_role != "subagent":
            for child in _descendant_subagents(db, actor.space_id, session.session_id, actor=actor):
                child.archived_at = now if payload.archived else None
                child.updated_at = now
        write_event(
            db,
            space_id=actor.space_id,
            actor_type="user",
            actor_id=actor.actor_id,
            source_type="session",
            source_id=session.session_id,
            event_type="session.archive" if payload.archived else "session.unarchive",
        )
        updated_sessions.append(session)
    db.commit()
    return {"items": [session_out(session) for session in updated_sessions]}


@router.post("/api/sessions/start")
def start_session(
    payload: SessionStartIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    backend = payload.backend.strip().lower()
    workspace_root = payload.workspace_root.strip()
    worker_id = payload.worker_id.strip()
    controls = _normalize_controls(payload.controls, backend=backend)

    # Check if backend is backed by an enabled Space Open Agent Connector when no worker owns it
    worker_row = (
        db.query(Worker)
        .filter(Worker.space_id == actor.space_id, Worker.worker_id == worker_id)
        .one_or_none()
        if worker_id
        else None
    )
    worker_has_backend = bool(
        worker_row is not None
        and worker_row.status != "offline"
        and backend in set(reachable_agent_backends(loads_json(worker_row.reachable_backends_json, [])))
    )
    if not worker_has_backend:
        from app.models import new_id
        from app.routers.open_agents import (
            execute_open_agent_connector_turn,
            get_enabled_open_agent_connector,
            resolve_authorized_workspace_context,
        )

        connector = get_enabled_open_agent_connector(db, actor.space_id, backend)
        if connector is not None:
            from app.core.resource_access import _member

            _member(db, actor, "session.input")
            assert_secret_controls_authorized(actor, controls, job_kind="session_start")
            authorized_ws_ctx = resolve_authorized_workspace_context(
                db, actor, payload.workspace_context
            )
            now = utcnow()
            new_sid = new_id("oas")
            prompt_text = payload.prompt.strip()
            db.rollback()
            reply_text = execute_open_agent_connector_turn(
                connector,
                settings=request.app.state.settings,
                session_id=new_sid,
                prompt=prompt_text,
                history=[],
                controls=controls,
                workspace_context=authorized_ws_ctx,
            )
            title_text = (payload.title or "").strip() or prompt_text[:120]
            project_label = (payload.project_name or "").strip() or str(
                connector.get("display_name") or "open-connector"
            )[:240]
            session_in = SessionCreateIn(
                session_id=new_sid,
                backend=backend,
                worker_id="",
                workspace_root="",
                project_name=project_label,
                namespace=payload.namespace or "default",
                mode="open_ingest",
                runtime_session_ref=f"{backend}/{new_sid}"[:240],
                status="ready",
                session_role="primary",
                title=title_text,
                display_title=title_text,
                heuristic_title=title_text,
                activity_summary=reply_text[:400],
                last_message=reply_text,
                last_activity_at=now,
                last_role="assistant",
                controls=controls,
                metadata={"source": "aoap.connector.v1", "connector_id": connector.get("connector_id")},
            )
            session = upsert_session(
                db,
                session_in,
                space_id=actor.space_id,
                defer_summary_materialization=True,
            )
            upsert_timeline_items(
                db,
                session.session_id,
                [
                    {
                        "seq": 1,
                        "item_type": "user_message",
                        "role": "user",
                        "text": prompt_text,
                        "status": "completed",
                    },
                    {
                        "seq": 2,
                        "item_type": "assistant_message",
                        "role": "assistant",
                        "text": reply_text,
                        "status": "completed",
                    },
                ],
                space_id=actor.space_id,
            )
            sync_session_from_timeline(db, session)
            job = Job(
                space_id=actor.space_id,
                kind="session_start",
                target_session_id=session.session_id,
                worker_id="open-connector",
                backend=backend,
                workspace_root="",
                namespace=payload.namespace or "default",
                status="succeeded",
                claimed_at=now,
                completed_at=now,
                created_by=actor.actor_id,
            )
            set_job_bodies(
                db,
                job,
                payload_json=dumps_json(
                    {
                        "prompt": prompt_text,
                        "title": title_text,
                        "controls": controls,
                        "project_name": project_label,
                        "namespace": payload.namespace or "default",
                        "start_mode": "new",
                    }
                ),
                result_text=f"created_session_id={session.session_id}\n{reply_text}",
            )
            db.add(job)
            db.flush()
            write_event(
                db,
                space_id=actor.space_id,
                actor_type="user",
                actor_id=actor.actor_id,
                source_type="job",
                source_id=job.job_id,
                event_type="session.start",
                payload={"worker_id": "open-connector", "backend": backend, "session_id": session.session_id},
            )
            db.commit()
            return {"job": job_out(job, reader_id=actor.actor_id), "session": session_out(session)}

    if not worker_id or not workspace_root:
        raise HTTPException(
            status_code=422,
            detail={"message": "worker_id and workspace_root are required", "code": "WORKSPACE_TARGET_REQUIRED"},
        )
    require_worker_access(db, actor, worker_id, "worker.execute", workspace_root)
    _require_worker_backend_available(db, actor.space_id, worker_id, backend)
    assert_secret_controls_authorized(actor, controls, job_kind="session_start")
    require_extra_workspace_dirs_access(db, actor, worker_id, "worker.execute", controls)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="session_start",
        worker_id=worker_id,
        backend=backend,
        workspace_root=workspace_root,
        namespace=payload.namespace or "default",
        payload={
            "prompt": payload.prompt.strip(),
            "title": (payload.title or "").strip(),
            "controls": controls,
            "project_name": _job_project_name(workspace_root, payload.project_name),
            "namespace": payload.namespace or "default",
            "start_mode": "new",
            "timeout_seconds": get_settings().default_session_job_timeout_seconds,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="session.start",
        payload={"worker_id": worker_id, "backend": backend},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.get("/api/sessions/{session_id}")
def get_session(session_id: str, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    require_session_access(db, actor, session_id, "session.read")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    return {"session": session_out(session)}


@router.post("/api/sessions/{parent_session_id}/subagent-approvals")
def approve_subagent_bubble(
    parent_session_id: str,
    payload: SubagentBubbleApprovalIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    required_action = "session.control" if payload.allow_workspace_write else "session.input"
    parent_session = _require_session(db, actor.space_id, parent_session_id)
    require_session_access(db, actor, parent_session.session_id, "session.input")
    if payload.allow_workspace_write:
        require_session_access(db, actor, parent_session.session_id, "session.control")
    if (parent_session.session_role or "primary") != "primary":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SUBAGENT_APPROVAL_PARENT_INVALID",
                "message": "Only a primary session can approve subagent execution",
            },
        )

    subagent_id = payload.subagent_session_id.strip()
    subagent_session = _require_session(db, actor.space_id, subagent_id)
    if (
        (subagent_session.session_role or "primary") != "subagent"
        or (subagent_session.parent_session_id or "").strip() != parent_session.session_id
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SUBAGENT_PARENT_MISMATCH",
                "message": "Target session is not a subagent of this primary session",
            },
        )
    require_session_access(db, actor, subagent_session.session_id, required_action)
    _reject_unsupported_virtual_session(subagent_session, action="subagent_approval")

    parent_controls = _normalize_controls(
        loads_json(parent_session.controls_json, {}),
        backend=parent_session.backend,
    )
    parent_readonly = _is_readonly_controls(parent_controls)
    role_readonly = (subagent_session.subagent_role or "").strip().lower() in READONLY_SUBAGENT_ROLES
    effective_allow_workspace_write = bool(
        payload.allow_workspace_write and not (parent_readonly or role_readonly)
    )

    existing_sub_controls = _normalize_controls(
        loads_json(subagent_session.controls_json, {}),
        backend=subagent_session.backend,
    )
    clamped_controls = _clamp_subagent_override_controls(
        db,
        subagent_session,
        existing_sub_controls,
        allow_workspace_write=effective_allow_workspace_write,
    )
    subagent_session.controls_json = dumps_json(clamped_controls)

    now = utcnow()
    expires_at = now + timedelta(minutes=15)
    cleaned_reason = payload.reason.strip() if isinstance(payload.reason, str) and payload.reason.strip() else None
    approval_grant: dict[str, object] = {
        "scope": payload.scope,
        "approved_by": actor.actor_id,
        "approved_at": _runtime_timestamp(now),
        "expires_at": _runtime_timestamp(expires_at),
        "remaining_turns": 1 if payload.scope == "single_turn" else None,
        "allow_workspace_write": effective_allow_workspace_write,
        "parent_session_id": parent_session.session_id,
    }
    if cleaned_reason:
        approval_grant["reason"] = cleaned_reason

    raw_metadata = loads_json(subagent_session.metadata_json, {})
    metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
    metadata["subagent_bubble_approval"] = approval_grant
    subagent_session.metadata_json = dumps_json(metadata)
    subagent_session.updated_at = now

    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="session",
        source_id=parent_session.session_id,
        event_type="session.subagent_bubble_approved",
        payload={
            "subagent_session_id": subagent_session.session_id,
            "scope": payload.scope,
            "allow_workspace_write": effective_allow_workspace_write,
            "expires_at": approval_grant["expires_at"],
            "remaining_turns": approval_grant["remaining_turns"],
        },
    )
    db.commit()
    return {"session": session_out(subagent_session)}


def _runtime_timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    aware = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return aware.isoformat().replace("+00:00", "Z")


def _runtime_projection_field(projection: RuntimeProjectionRecord, field: str) -> dict[str, object]:
    return {
        "state": getattr(projection, f"{field}_state"),
        "event_id": getattr(projection, f"{field}_event_id"),
        "source": getattr(projection, f"{field}_source"),
        "observed_at": _runtime_timestamp(getattr(projection, f"{field}_observed_at")),
        "valid_until": _runtime_timestamp(getattr(projection, f"{field}_valid_until")),
        "request_id": projection.attention_request_id if field.startswith("attention_") else None,
    }


@router.get(
    "/api/sessions/{session_id}/runtime-projection/v1",
    response_model=RuntimeProjectionEnvelopeOut,
)
def get_runtime_projection(
    session_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    require_session_access(db, actor, session_id, "session.read")
    if not request.app.state.settings.runtime_fabric_enabled:
        raise HTTPException(
            status_code=404,
            detail={
                "message": "Runtime projection is not enabled",
                "code": "RUNTIME_PROJECTION_UNAVAILABLE",
            },
        )
    conversation = (
        db.query(RuntimeConversation)
        .filter(
            RuntimeConversation.space_id == actor.space_id,
            RuntimeConversation.compat_session_id == session_id,
        )
        .one_or_none()
    )
    if conversation is None:
        raise HTTPException(
            status_code=404,
            detail={
                "message": "Runtime projection is not available for this session",
                "code": "RUNTIME_PROJECTION_UNAVAILABLE",
            },
        )
    projection = (
        db.query(RuntimeProjectionRecord)
        .filter(
            RuntimeProjectionRecord.space_id == actor.space_id,
            RuntimeProjectionRecord.conversation_id == conversation.conversation_id,
        )
        .one_or_none()
    )
    if projection is None:
        raise HTTPException(
            status_code=404,
            detail={
                "message": "Runtime projection is not available for this session",
                "code": "RUNTIME_PROJECTION_UNAVAILABLE",
            },
        )
    projection_view: Any = projection
    now = utcnow()
    if projection.next_expiry_at is not None and projection.next_expiry_at <= now:
        from types import SimpleNamespace
        from app.core.runtime_fabric import expire_projection
        from app.models import RuntimeWriterLease

        svc = RuntimeFabricService(db)
        lease = db.scalar(
            select(RuntimeWriterLease).where(
                RuntimeWriterLease.space_id == projection.space_id,
                RuntimeWriterLease.runtime_id == projection.runtime_id,
                RuntimeWriterLease.revoked_at.is_(None),
            )
        )
        writer_epoch = lease.owner_producer_epoch if lease is not None else "server"
        domain_projection = svc._load_domain_projection(projection, writer_epoch)
        reduction = expire_projection(domain_projection, now=now)
        if reduction.decision == "expired":
            base_fields = {
                col: getattr(projection, col)
                for col in RuntimeProjectionRecord.__table__.columns.keys()
            }
            base_fields.update(svc._projection_values(reduction.projection, now))
            projection_view = SimpleNamespace(**base_fields)
    capabilities = (
        db.query(RuntimeCapability)
        .filter(
            RuntimeCapability.space_id == actor.space_id,
            RuntimeCapability.runtime_id == projection.runtime_id,
            RuntimeCapability.generation == projection.generation,
        )
        .order_by(RuntimeCapability.capability_key)
        .all()
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "projection": {
            "protocol_version": "1",
            "conversation_id": conversation.conversation_id,
            "runtime_id": projection.runtime_id,
            "compat_session_id": conversation.compat_session_id,
            "provider": conversation.provider,
            "generation": projection_view.generation,
            "revision": projection_view.revision,
            **{
                field: _runtime_projection_field(projection_view, field)
                for field in (
                    "control",
                    "execution",
                    "attention_kind",
                    "attention_ack",
                    "connectivity",
                    "health",
                )
            },
            "capabilities": [
                {
                    "capability_key": capability.capability_key,
                    "value": loads_json(capability.value_json, None),
                    "availability": capability.availability,
                    "event_id": capability.winning_event_id,
                    "source": capability.winning_source,
                    "observed_at": _runtime_timestamp(capability.observed_at),
                    "valid_until": _runtime_timestamp(capability.valid_until),
                }
                for capability in capabilities
            ],
        }
    }


@router.post("/api/sessions/{session_id}/attention/seen")
def mark_attention_seen(
    session_id: str,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    require_session_access(db, actor, session_id, "session.read")
    session = _require_session(db, actor.space_id, session_id)
    mark_session_attention_seen(session)
    if request.app.state.settings.runtime_fabric_enabled:
        projection = db.scalar(
            select(RuntimeProjectionRecord).where(
                RuntimeProjectionRecord.space_id == actor.space_id,
                RuntimeProjectionRecord.conversation_id
                == select(RuntimeConversation.conversation_id)
                .where(
                    RuntimeConversation.space_id == actor.space_id,
                    RuntimeConversation.compat_session_id == session_id,
                )
                .scalar_subquery(),
            )
        )
        if projection is not None and projection.attention_request_id:
            RuntimeFabricService(db).record_server_state(
                space_id=actor.space_id,
                compat_session_id=session_id,
                actor_id=actor.actor_id,
                field="attention_ack",
                value="seen",
                source="human_ack",
                request_id=projection.attention_request_id,
            )
    db.commit()
    return {"session": session_out(session)}


@router.post("/api/sessions/{session_id}/fork")
def fork_session(
    session_id: str,
    payload: SessionForkIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.input")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    fork_bubble_approval: dict[str, object] | None = None
    if session.session_role == "subagent":
        if _active_subagent_bubble_approval(session) is None:
            _reject_subagent_direct_mutation(session, db=db)
    _reject_unsupported_virtual_session(session, action="fork")
    worker_id = (payload.worker_id or session.worker_id).strip()
    backend = (payload.backend or session.backend).strip().lower()
    workspace_root = (payload.workspace_root or session.workspace_root).strip()
    namespace = (payload.namespace or session.namespace or "default").strip() or "default"
    require_worker_access(db, actor, worker_id, "worker.execute", workspace_root)
    _require_worker_backend_available(db, actor.space_id, worker_id, backend)
    existing_controls = _normalize_controls(loads_json(session.controls_json, {}), backend=backend)
    controls = (
        _normalize_controls(payload.controls, backend=backend)
        if payload.controls is not None
        else existing_controls
    )
    if session.session_role == "subagent":
        _assert_subagent_controls_ceiling(payload.controls)
        _assert_subagent_controls_ceiling(controls)
        fork_bubble_approval = _consume_subagent_bubble_approval_turn(session, db=db)
        controls = _clamp_subagent_override_controls(
            db,
            session,
            controls,
            allow_workspace_write=bool(fork_bubble_approval and fork_bubble_approval.get("allow_workspace_write")),
        )
    if payload.controls is not None and secret_controls_signature(controls) != secret_controls_signature(existing_controls):
        assert_secret_controls_authorized(actor, controls, job_kind="session_fork")
        if actor.space_role not in {"admin", "owner"}:
            raise HTTPException(
                status_code=403,
                detail={"message": "Admin role required to modify secret references", "code": "SECRET_ADMIN_REQUIRED"},
            )
    existing_ns = (session.namespace or "default").strip() or "default"
    if (
        worker_id != session.worker_id
        or _path_parts(workspace_root) != _path_parts(session.workspace_root)
        or namespace != existing_ns
    ) and has_secret_controls(controls):
        assert_secret_controls_authorized(actor, controls, job_kind="session_fork")
    require_extra_workspace_dirs_access(db, actor, worker_id, "worker.execute", controls)
    handoff_context = _session_handoff_context(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="session_fork",
        target_session_id=session.session_id,
        worker_id=worker_id,
        backend=backend,
        workspace_root=workspace_root,
        namespace=namespace,
        payload={
            "prompt": payload.prompt.strip(),
            "title": (payload.title or "").strip(),
            "controls": controls,
            "project_name": _job_project_name(workspace_root, payload.project_name or session.project_name),
            "namespace": namespace,
            "source_session_id": session.session_id,
            "source_title": handoff_context["title"],
            "runtime_session_ref": session.runtime_session_ref,
            "handoff_context": handoff_context,
            "start_mode": "fork",
            "timeout_seconds": get_settings().default_session_job_timeout_seconds,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="session.fork",
        payload={"source_session_id": session.session_id, "worker_id": worker_id, "backend": backend},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/btw")
def btw_session(
    session_id: str,
    payload: SessionBtwIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.input")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    btw_bubble_approval: dict[str, object] | None = None
    if session.session_role == "subagent":
        if _active_subagent_bubble_approval(session) is None:
            _reject_subagent_direct_mutation(session, db=db)
    _reject_unsupported_virtual_session(session, action="btw")
    _require_worker_backend(db, session)
    existing_controls = _normalize_controls(loads_json(session.controls_json, {}), backend=session.backend)
    controls = (
        _normalize_controls(payload.controls, backend=session.backend)
        if payload.controls is not None
        else existing_controls
    )
    if session.session_role == "subagent":
        _assert_subagent_controls_ceiling(payload.controls)
        _assert_subagent_controls_ceiling(controls)
        btw_bubble_approval = _consume_subagent_bubble_approval_turn(session, db=db)
        controls = _clamp_subagent_override_controls(
            db,
            session,
            controls,
            allow_workspace_write=bool(btw_bubble_approval and btw_bubble_approval.get("allow_workspace_write")),
        )
    if payload.controls is not None and secret_controls_signature(controls) != secret_controls_signature(existing_controls):
        assert_secret_controls_authorized(actor, controls, job_kind="session_btw")
        if actor.space_role not in {"admin", "owner"}:
            raise HTTPException(
                status_code=403,
                detail={"message": "Admin role required to modify secret references", "code": "SECRET_ADMIN_REQUIRED"},
            )
    require_extra_workspace_dirs_access(db, actor, session.worker_id, "session.input", controls)
    handoff_context = _session_handoff_context(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="session_btw",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={
            "prompt": payload.prompt.strip(),
            "title": (payload.title or "").strip(),
            "controls": controls,
            "source_session_id": session.session_id,
            "source_title": handoff_context["title"],
            "runtime_session_ref": session.runtime_session_ref,
            "handoff_context": handoff_context,
            "timeout_seconds": get_settings().default_session_job_timeout_seconds,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="session.btw",
        payload={"source_session_id": session.session_id, "worker_id": session.worker_id, "backend": session.backend},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/files/list")
def list_session_files(
    session_id: str,
    payload: SessionFileListIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "file.read")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    _require_worker_backend(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="file_list",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={"path": payload.path.strip() or "."},
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="file.list",
        payload={"session_id": session.session_id, "path": payload.path},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/files/read")
def read_session_file(
    session_id: str,
    payload: SessionFileReadIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "file.read")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    _require_worker_backend(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="file_read",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={
            "path": payload.path.strip(),
            "max_bytes": payload.max_bytes,
            **({"reveal_sensitive": True} if payload.reveal_sensitive else {}),
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="file.read",
        payload={
            "session_id": session.session_id,
            "path": payload.path,
            "max_bytes": payload.max_bytes,
            **({"reveal_sensitive": True} if payload.reveal_sensitive else {}),
        },
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/files/search")
def search_session_files(
    session_id: str,
    payload: SessionFileSearchIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "file.read")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    _require_worker_backend(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="file_search",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={
            "path": payload.path.strip() or ".",
            "query": payload.query.strip(),
            "max_results": payload.max_results,
            "include_hidden": payload.include_hidden,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="file.search",
        payload={"session_id": session.session_id, "path": payload.path, "query": payload.query},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/files/write")
def write_session_file(
    session_id: str,
    payload: SessionFileWriteIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "file.write")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    _require_worker_backend(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="file_write",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={
            "path": payload.path.strip(),
            "text": payload.text,
            "expected_modified_at": payload.expected_modified_at,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="file.write",
        payload={"session_id": session.session_id, "path": payload.path},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/files/upload")
def upload_session_file(
    session_id: str,
    payload: SessionFileUploadIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "file.write")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    _require_worker_backend(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="file_upload",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={
            "path": payload.path.strip() or ".",
            "filename": payload.filename.strip(),
            "content_type": payload.content_type.strip(),
            "data_base64": payload.data_base64,
            "overwrite": payload.overwrite,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="file.upload",
        payload={"session_id": session.session_id, "path": payload.path, "filename": payload.filename},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/files/create")
def create_session_file(
    session_id: str,
    payload: SessionFileCreateIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "file.write")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    _require_worker_backend(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="file_create",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={"path": payload.path.strip(), "text": payload.text, "overwrite": payload.overwrite},
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="file.create",
        payload={"session_id": session.session_id, "path": payload.path},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/files/mkdir")
def mkdir_session_file(
    session_id: str,
    payload: SessionFileMkdirIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "file.write")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    _require_worker_backend(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="file_mkdir",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={"path": payload.path.strip()},
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="file.mkdir",
        payload={"session_id": session.session_id, "path": payload.path},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/files/rename")
def rename_session_file(
    session_id: str,
    payload: SessionFileRenameIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "file.write")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    _require_worker_backend(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="file_rename",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={
            "path": payload.path.strip(),
            "new_path": payload.new_path.strip(),
            "expected_modified_at": payload.expected_modified_at,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="file.rename",
        payload={"session_id": session.session_id, "path": payload.path, "new_path": payload.new_path},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


def _safe_attachment_filename(value: str, content_type: str) -> str:
    filename = value.replace("\\", "/").split("/")[-1].strip().strip(".")
    if not filename:
        filename = "upload"
    suffix = ALLOWED_IMAGE_TYPES.get(content_type, "")
    if suffix and "." not in filename:
        filename = f"{filename}{suffix}"
    return filename[:180]


def _is_valid_image_data(content_type: str, data: bytes) -> bool:
    if content_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if content_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if content_type == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    return False


def _is_allowed_attachment_type(content_type: str) -> bool:
    return content_type in ALLOWED_ATTACHMENT_TYPES or content_type.startswith("text/")


def _attachment_summaries(attachments: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        {
            "filename": str(item["filename"]),
            "content_type": str(item["content_type"]),
            "size_bytes": int(item["size_bytes"]),
        }
        for item in attachments
    ]


def _normalize_session_attachments(payload: SessionInputIn) -> list[dict[str, object]]:
    settings = get_settings()
    if len(payload.attachments) > settings.max_session_attachments:
        raise HTTPException(
            status_code=400,
            detail={
                "message": f"At most {settings.max_session_attachments} attachments are supported",
                "code": "ATTACHMENT_LIMIT",
            },
        )
    normalized: list[dict[str, object]] = []
    for attachment in payload.attachments:
        content_type = attachment.content_type.split(";", 1)[0].strip().lower()
        if not _is_allowed_attachment_type(content_type):
            raise HTTPException(status_code=400, detail={"message": "Unsupported attachment type", "code": "ATTACHMENT_TYPE"})
        try:
            data = base64.b64decode(attachment.data_base64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail={"message": "Invalid attachment data", "code": "ATTACHMENT_INVALID"}) from None
        if not data:
            raise HTTPException(status_code=400, detail={"message": "Attachment cannot be empty", "code": "ATTACHMENT_EMPTY"})
        if content_type in ALLOWED_IMAGE_TYPES and not _is_valid_image_data(content_type, data):
            raise HTTPException(status_code=400, detail={"message": "Invalid attachment data", "code": "ATTACHMENT_INVALID"})
        if len(data) > settings.max_session_attachment_bytes:
            raise HTTPException(status_code=413, detail={"message": "Attachment is too large", "code": "ATTACHMENT_TOO_LARGE"})
        normalized.append(
            {
                "filename": _safe_attachment_filename(attachment.filename, content_type),
                "content_type": content_type,
                "size_bytes": len(data),
                "data_base64": base64.b64encode(data).decode("ascii"),
            }
        )
    return normalized


@router.post("/api/sessions/{session_id}/input")
def send_session_input(
    session_id: str,
    payload: SessionInputIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.input")
    attachments = _normalize_session_attachments(payload)
    raw_prompt = payload.prompt.strip()
    if not raw_prompt and not attachments:
        raise HTTPException(status_code=400, detail={"message": "Prompt cannot be empty", "code": "PROMPT_EMPTY"})
    if not raw_prompt:
        image_count = sum(1 for item in attachments if str(item.get("content_type") or "").startswith("image/"))
        if image_count == len(attachments) == 1:
            raw_prompt = "请看这张图片。"
        elif image_count == len(attachments):
            raw_prompt = "请看这些图片。"
        else:
            raw_prompt = "请看这些附件。"
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    explicit_subagent_override = bool(payload.allow_subagent_override or payload.allow_subagent_direct)
    active_bubble_approval: dict[str, object] | None = None
    if session.session_role == "subagent":
        active_bubble_approval = _active_subagent_bubble_approval(session)
        if not explicit_subagent_override and active_bubble_approval is None:
            _reject_subagent_direct_mutation(session, db=db)
    _reject_unsupported_virtual_session(session, action="session_input")

    if not (session.worker_id or "").strip():
        from app.routers.open_agents import (
            execute_open_agent_connector_turn,
            get_enabled_open_agent_connector,
            resolve_authorized_workspace_context,
        )

        connector = get_enabled_open_agent_connector(db, actor.space_id, session.backend)
        if connector is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Read-only session pushed via Open Ingest API",
                    "code": "OPEN_INGEST_READ_ONLY",
                },
            )
        authorized_ws_ctx = resolve_authorized_workspace_context(
            db, actor, payload.workspace_context
        )
        controls = _controls_for_reply_mode(
            session.backend,
            _normalize_controls(loads_json(session.controls_json, {}), backend=session.backend),
            payload.reply_mode,
        )
        if session.session_role == "subagent":
            if not explicit_subagent_override:
                active_bubble_approval = _consume_subagent_bubble_approval_turn(session, db=db)
            else:
                active_bubble_approval = None
            bubble_write_flag = (
                bool(active_bubble_approval.get("allow_workspace_write"))
                if active_bubble_approval is not None and payload.reply_mode != "plan"
                else (False if active_bubble_approval is not None else None)
            )
            controls = _clamp_subagent_override_controls(
                db, session, controls, allow_workspace_write=bubble_write_flag
            )
        history_rows = (
            db.query(AgentTimeline)
            .filter(
                AgentTimeline.space_id == session.space_id,
                AgentTimeline.session_id == session.session_id,
                AgentTimeline.item_type.in_(["user_message", "assistant_message"]),
            )
            .order_by(AgentTimeline.seq.asc())
            .all()
        )[-20:]
        history_msgs = [
            {
                "role": row.role or ("assistant" if row.item_type == "assistant_message" else "user"),
                "content": row.text,
            }
            for row in history_rows
            if (row.text or "").strip()
        ]
        session_id_Snapshot = session.session_id
        session_backend_snapshot = session.backend
        turn_prompt = (
            _plan_prompt(raw_prompt, session_backend_snapshot)
            if payload.reply_mode == "plan"
            else raw_prompt
        )
        if session.session_role == "subagent" and not explicit_subagent_override:
            db.commit()
        # Release any SQLite row-lock write transaction acquired by guard_session_content
        # before making the outbound connector HTTP call, then re-verify live access & tombstone after.
        db.rollback()
        reply_text = execute_open_agent_connector_turn(
            connector,
            settings=request.app.state.settings,
            session_id=session_id_Snapshot,
            prompt=turn_prompt,
            history=history_msgs,
            controls=controls,
            workspace_context=authorized_ws_ctx,
        )
        session = require_session_access(db, actor, session_id_Snapshot, "session.input")
        now = utcnow()
        job = Job(
            space_id=session.space_id,
            kind="session_input",
            target_session_id=session.session_id,
            worker_id="open-connector",
            backend=session.backend,
            workspace_root="",
            namespace=session.namespace,
            status="succeeded",
            claimed_at=now,
            completed_at=now,
            created_by=actor.actor_id,
        )
        set_job_bodies(
            db,
            job,
            payload_json=dumps_json(
                {
                    "prompt": turn_prompt,
                    "raw_prompt": raw_prompt,
                    "reply_mode": payload.reply_mode,
                    "session_role": session.session_role,
                    "subagent_role": session.subagent_role,
                    "controls": controls,
                }
            ),
            result_text=reply_text,
        )
        db.add(job)
        db.flush()
        expire_superseded_pending_permissions(
            db,
            session,
            reason="new_session_input",
            superseded_by_job_id=job.job_id,
        )
        upsert_timeline_items(
            db,
            session.session_id,
            [
                {
                    "item_type": "user_message",
                    "role": "user",
                    "text": raw_prompt,
                    "status": "completed",
                    "payload": {
                        "source": "session_input",
                        "job_id": job.job_id,
                        "reply_mode": payload.reply_mode,
                        "attachments": _attachment_summaries(attachments),
                    },
                },
                {
                    "item_type": "assistant_message",
                    "role": "assistant",
                    "text": reply_text,
                    "status": "completed",
                    "payload": {
                        "source": "open_connector",
                        "job_id": job.job_id,
                    },
                },
            ],
            space_id=session.space_id,
        )
        set_session_status(session, "ready", source="job", at=now)
        session.last_message = reply_text
        session.last_role = "assistant"
        session.activity_summary = reply_text[:400]
        session.last_activity_at = now
        session.updated_at = now
        sync_session_from_timeline(db, session)
        write_event(
            db,
            space_id=session.space_id,
            actor_type="user",
            actor_id=actor.actor_id,
            source_type="job",
            source_id=job.job_id,
            event_type="job.create",
            payload={"kind": job.kind, "session_id": session.session_id, "connector": True},
        )
        db.commit()
        return {"job": job_out(job, reader_id=actor.actor_id), "session": session_out(session)}

    _require_worker_backend(db, session)
    session_was_running = _session_runtime_busy(session)
    reply_mode = payload.reply_mode
    backend_name = session.backend.strip().lower()
    native_plan_mode = reply_mode == "plan" and backend_name == "codex"
    goal_command = _is_goal_command(raw_prompt)
    native_goal_command = _is_native_goal_command(db, session, raw_prompt)
    native_default_turn = backend_name == "codex" and reply_mode == "direct" and not attachments
    native_turn_mode = "default" if native_default_turn or (backend_name == "codex" and native_goal_command) else None
    if native_goal_command:
        job_prompt = raw_prompt
    elif goal_command and reply_mode != "plan":
        job_prompt = _goal_prompt(raw_prompt, session.backend)
    else:
        job_prompt = raw_prompt if native_plan_mode or reply_mode != "plan" else _plan_prompt(raw_prompt, session.backend)
    controls = _controls_for_reply_mode(
        session.backend,
        _normalize_controls(loads_json(session.controls_json, {}), backend=session.backend),
        reply_mode,
    )
    if session.session_role == "subagent":
        if not explicit_subagent_override:
            active_bubble_approval = _consume_subagent_bubble_approval_turn(session, db=db)
        else:
            active_bubble_approval = None
        bubble_write_flag = (
            bool(active_bubble_approval.get("allow_workspace_write"))
            if active_bubble_approval is not None and reply_mode != "plan"
            else (False if active_bubble_approval is not None else None)
        )
        controls = _clamp_subagent_override_controls(
            db, session, controls, allow_workspace_write=bubble_write_flag
        )
    job_payload = {
        "prompt": job_prompt,
        "raw_prompt": raw_prompt,
        "reply_mode": reply_mode,
        "native_plan_mode": native_plan_mode,
        "session_role": session.session_role,
        "subagent_role": session.subagent_role,
        "timeout_seconds": get_settings().default_session_job_timeout_seconds,
        "controls": controls,
        "handoff_context": _session_handoff_context(db, session),
        "runtime_session_ref": session.runtime_session_ref,
        "defer_until_session_ready": session_was_running,
        "attachments": attachments,
    }
    if native_turn_mode:
        job_payload["native_turn_mode"] = native_turn_mode
    if native_goal_command:
        job_payload["native_goal_command"] = True
    job = Job(
        space_id=session.space_id,
        kind="session_input",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        created_by=actor.actor_id,
    )
    set_job_bodies(db, job, payload_json=dumps_json(job_payload))
    if not session_was_running:
        set_session_status(session, "queued", source="job")
    session.updated_at = utcnow()
    db.add(job)
    db.flush()
    capture_job_authorization(db, job, actor)
    expire_superseded_pending_permissions(
        db,
        session,
        reason="new_session_input",
        superseded_by_job_id=job.job_id,
    )
    upsert_timeline_items(
        db,
        session.session_id,
        [
            {
                "item_type": "user_message",
                "role": "user",
                "text": raw_prompt,
                "payload": {
                    "source": "session_input",
                    "job_id": job.job_id,
                    "reply_mode": reply_mode,
                    "native_plan_mode": native_plan_mode,
                    "attachments": _attachment_summaries(attachments),
                },
            }
        ],
        space_id=session.space_id,
    )
    sync_session_from_timeline(db, session)
    write_event(
        db,
        space_id=session.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="job.create",
        payload={"kind": job.kind, "session_id": session.session_id},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}


@router.post("/api/sessions/{session_id}/fast/refresh")
def refresh_session_fast_mode(
    session_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.control")
    session = _require_session(db, actor.space_id, session_id)
    _require_codex_native_fast(db, session)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="session_fast_state_refresh",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={
            "timeout_seconds": get_settings().default_session_job_timeout_seconds,
            "runtime_session_ref": session.runtime_session_ref,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="session.fast_refresh",
        payload={"session_id": session.session_id},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id), "session": session_out(session)}


@router.post("/api/sessions/{session_id}/fast")
def toggle_session_fast_mode(
    session_id: str,
    payload: SessionFastToggleIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.control")
    session = _require_session(db, actor.space_id, session_id)
    if session.session_role == "subagent" and _active_subagent_bubble_approval(session) is None:
        _reject_subagent_direct_mutation(session, db=db)
    _require_codex_native_fast(db, session)
    if session.session_role == "subagent":
        _consume_subagent_bubble_approval_turn(session, db=db)
    job = _create_worker_job(
        db=db,
        actor=actor,
        kind="session_fast_toggle",
        target_session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        workspace_root=session.workspace_root,
        namespace=session.namespace,
        payload={
            "enabled": payload.enabled,
            "timeout_seconds": get_settings().default_session_job_timeout_seconds,
            "runtime_session_ref": session.runtime_session_ref,
        },
    )
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type="session.fast_toggle",
        payload={"session_id": session.session_id, "enabled": payload.enabled},
    )
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id), "session": session_out(session)}


@router.post("/api/sessions/{session_id}/rename")
def rename_session(
    session_id: str,
    payload: SessionRenameIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.control")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    session.custom_title = payload.custom_title.strip()
    session.display_title = session.custom_title
    session.title = session.custom_title
    session.updated_at = utcnow()
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="session",
        source_id=session.session_id,
        event_type="session.rename",
    )
    db.commit()
    return {"session": session_out(session)}


@router.patch("/api/sessions/{session_id}/controls")
def update_session_controls(
    session_id: str,
    payload: SessionControlsIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.control")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    existing_controls = _normalize_controls(loads_json(session.controls_json, {}), backend=session.backend)
    controls = dict(existing_controls)
    changes = payload.model_dump(exclude_unset=True)
    for key, value in changes.items():
        if value is None:
            controls.pop(key, None)
        else:
            controls[key] = value
    controls = _normalize_controls(controls, backend=session.backend)
    if session.session_role == "subagent":
        _assert_subagent_controls_ceiling(changes)
        _assert_subagent_controls_ceiling(controls)
        ctrl_bubble_approval = _consume_subagent_bubble_approval_turn(session, db=db)
        controls = _clamp_subagent_override_controls(
            db,
            session,
            controls,
            allow_workspace_write=bool(ctrl_bubble_approval.get("allow_workspace_write")),
        )
    if any(key in changes for key in ("secret_refs", "secret_environment", "secret_namespace")):
        assert_secret_controls_authorized(actor, controls, job_kind="session_control")
        if secret_controls_signature(controls) != secret_controls_signature(existing_controls) and actor.space_role not in {"admin", "owner"}:
            raise HTTPException(
                status_code=403,
                detail={"message": "Admin role required to modify secret references", "code": "SECRET_ADMIN_REQUIRED"},
            )
    require_extra_workspace_dirs_access(db, actor, session.worker_id, "session.control", controls)
    session.controls_json = dumps_json(controls)
    session.updated_at = utcnow()
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="session",
        source_id=session.session_id,
        event_type="session.controls_update",
        payload={"keys": sorted(controls.keys())},
    )
    db.commit()
    return {"session": session_out(session)}


@router.post("/api/sessions/{session_id}/archive")
def archive_session(
    session_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.control")
    return _set_session_archive(session_id=session_id, archived=True, db=db, actor=actor)


@router.post("/api/sessions/{session_id}/unarchive")
def unarchive_session(
    session_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.control")
    return _set_session_archive(session_id=session_id, archived=False, db=db, actor=actor)


def _cancel_active_jobs_for_sessions(
    db: DbSession,
    request: Request,
    *,
    space_id: str | None,
    actor_id: str,
    sessions_to_stop: list[AgentSession],
    reason_label: str,
    now: datetime,
) -> list[str]:
    if not sessions_to_stop:
        return []
    target_ids = [s.session_id for s in sessions_to_stop]
    active_jobs = (
        db.query(Job)
        .filter(
            Job.space_id == space_id,
            Job.target_session_id.in_(target_ids),
            Job.status.in_(["queued", "running"]),
        )
        .all()
    )
    cancelled_ids: list[str] = []
    settings = request.app.state.settings
    for job in active_jobs:
        cancel_reason = f"{reason_label} by {actor_id}"
        job.status = "cancelled"
        update_job_bodies(db, job, error_text=cancel_reason)
        job.completed_at = now
        job.updated_at = now
        cancelled_ids.append(job.job_id)
        project_task_job_lifecycle(
            db,
            job,
            state="cancelled",
            at=now,
            detail_text=cancel_reason,
            work_graph_enabled=settings.work_graph_canonical_projection_enabled,
            work_graph_shadow_enabled=settings.work_graph_shadow_projection_enabled,
        )
        write_event(
            db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="job",
            source_id=job.job_id,
            event_type="job.cancel",
            payload={"kind": job.kind, "session_id": job.target_session_id},
        )
    db.flush()
    return cancelled_ids


@router.post("/api/sessions/{session_id}/stop")
def stop_session(
    session_id: str,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_session_access(db, actor, session_id, "session.control")
    session = _require_session(db, actor.space_id, session_id)
    now = utcnow()
    children = (
        _descendant_subagents(db, actor.space_id, session.session_id, actor=actor)
        if session.session_role != "subagent"
        else []
    )
    targets = [session, *children]
    cancelled_job_ids = _cancel_active_jobs_for_sessions(
        db,
        request,
        space_id=actor.space_id,
        actor_id=actor.actor_id,
        sessions_to_stop=targets,
        reason_label="Stopped",
        now=now,
    )
    if request.app.state.settings.runtime_fabric_enabled:
        for target in targets:
            RuntimeFabricService(db).record_server_state(
                space_id=actor.space_id,
                compat_session_id=target.session_id,
                actor_id=actor.actor_id,
                field="control",
                value="cancel_requested",
                source="human_control",
            )
    for target in targets:
        if target.status in {"running", "queued"}:
            set_session_status(target, "ready", source="user")
            target.updated_at = now
    session.updated_at = now
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="session",
        source_id=session.session_id,
        event_type="session.stop",
        payload={"cancelled_job_count": len(cancelled_job_ids)},
    )
    db.commit()
    return {"session": session_out(session), "cancelled_job_ids": cancelled_job_ids}


@router.post("/api/sessions/{session_id}/terminate")
def terminate_session(
    session_id: str,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
):
    require_session_access(db, actor, session_id, "session.control")
    session = db.query(AgentSession).filter(AgentSession.space_id == actor.space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail={"message": "Session not found", "code": "SESSION_NOT_FOUND"})
    now = utcnow()
    children = (
        _descendant_subagents(db, actor.space_id, session.session_id, actor=actor)
        if session.session_role != "subagent"
        else []
    )
    if children:
        _cancel_active_jobs_for_sessions(
            db,
            request,
            space_id=actor.space_id,
            actor_id=actor.actor_id,
            sessions_to_stop=children,
            reason_label="Terminated",
            now=now,
        )
    if request.app.state.settings.runtime_fabric_enabled:
        RuntimeFabricService(db).record_server_state(
            space_id=actor.space_id,
            compat_session_id=session_id,
            actor_id=actor.actor_id,
            field="control",
            value="cancel_requested",
            source="human_control",
        )
        for child in children:
            RuntimeFabricService(db).record_server_state(
                space_id=actor.space_id,
                compat_session_id=child.session_id,
                actor_id=actor.actor_id,
                field="control",
                value="cancel_requested",
                source="human_control",
            )
    for child in children:
        if child.status in {"running", "queued", "needs_reply"}:
            set_session_status(child, "terminated", source="user")
            child.updated_at = now
    set_session_status(session, "terminated", source="user")
    session.updated_at = now
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="session",
        source_id=session.session_id,
        event_type="session.terminate",
    )
    db.commit()
    return {"session": session_out(session)}
