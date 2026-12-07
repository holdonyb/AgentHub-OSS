from __future__ import annotations

import json
import hashlib
import hmac
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from agenthub_worker.cli_resolver import (
    _STDLIB_WHICH,
    _find_native_exe_on_path,
    build_sanitized_child_env,
    resolve_windows_shim_command,
)
from agenthub_worker.codex_warm_pool import (
    CodexDispatchTracker,
    CodexTurnLeaseContext,
    CodexWarmPoolIsolationError,
    CodexWarmProcessPool,
    ContainedProcessHandle,
    evaluate_warm_pool_candidate,
    spawn_contained_app_server_process,
)
from agenthub_worker.runtime_events import RuntimeConversationIdentity
from agenthub_worker.strict_process import WorkExecutionCancelled

_REAL_TIME_SLEEP = time.sleep


ALLOWED_SANDBOX = {"read-only", "workspace-write", "danger-full-access"}
ALLOWED_APPROVAL = {"never", "on-request", "on-failure", "untrusted"}
ALLOWED_EFFORT = {"none", "minimal", "low", "medium", "high", "xhigh"}
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$")
DEFAULT_PLAN_MODEL = "gpt-5.4"
NATIVE_PERMISSION_SOURCE = "codex_request_user_input"
CODEX_APPROVAL_SOURCES = {
    "item/commandExecution/requestApproval": "codex_command_approval",
    "execCommandApproval": "codex_command_approval",
    "item/fileChange/requestApproval": "codex_file_change_approval",
    "applyPatchApproval": "codex_file_change_approval",
    "item/permissions/requestApproval": "codex_permission_approval",
}
APPROVAL_DECISIONS = {"approved", "approved_for_session", "denied", "abort"}
RUNTIME_EVENT_STREAM = "codex-app-server"
TRANSCRIPT_EVENT_STREAM = "codex-transcript-backfill"
MAX_RUNTIME_TIMELINE_TEXT = 20_000


class PermissionClient(Protocol):
    def request_permission(self, permission: dict[str, Any]) -> dict[str, Any]: ...

    def get_permission(self, permission_id: str) -> dict[str, Any]: ...

    def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None: ...

    @property
    def runtime_fabric_enabled(self) -> bool: ...

    @property
    def runtime_event_state_dir(self) -> Path | None: ...

    @property
    def runtime_fabric_supported_schemas(self) -> frozenset[str]: ...

    def queue_runtime_event(
        self,
        identity: RuntimeConversationIdentity,
        stream_id: str,
        event: dict[str, Any],
    ) -> None: ...

    def flush_runtime_events(self, identity: RuntimeConversationIdentity) -> int: ...


def _payload(job: dict[str, Any]) -> dict[str, Any]:
    payload = job.get("payload") or {}
    return payload if isinstance(payload, dict) else {}


def _controls(job: dict[str, Any]) -> dict[str, Any]:
    controls = _payload(job).get("controls") or {}
    return controls if isinstance(controls, dict) else {}


def _session_id(job: dict[str, Any]) -> str:
    session_id = str(job.get("target_session_id") or "").strip()
    if not session_id:
        raise ValueError("codex plan target_session_id is required")
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("Invalid target_session_id")
    return session_id


def _runtime_session_ref(job: dict[str, Any]) -> str:
    payload = _payload(job)
    return str(payload.get("runtime_session_ref") or "").strip()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _runtime_identity_salt(state_root: Path) -> bytes:
    state_root.mkdir(parents=True, exist_ok=True)
    try:
        state_root.chmod(0o700)
    except OSError:
        pass
    salt_path = state_root / "provider-identity-salt-v1"
    try:
        salt = salt_path.read_bytes()
    except FileNotFoundError:
        candidate = secrets.token_bytes(32)
        try:
            descriptor = os.open(salt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            salt = salt_path.read_bytes()
        else:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(candidate)
                stream.flush()
                os.fsync(stream.fileno())
            salt = candidate
    if len(salt) != 32:
        raise ValueError("Codex Runtime identity salt is invalid")
    return salt


def _runtime_identity(
    job: dict[str, Any],
    *,
    state_root: Path | None,
) -> RuntimeConversationIdentity:
    compat_session_id = _session_id(job)
    local_provider_ref = _runtime_session_ref(job) or compat_session_id
    identity_material = f"codex\0default\0{local_provider_ref}".encode("utf-8")
    digest = (
        hmac.new(_runtime_identity_salt(state_root), identity_material, hashlib.sha256).hexdigest()
        if state_root is not None
        else hashlib.sha256(identity_material).hexdigest()
    )
    provider_ref = f"codex_ref_{digest}"
    conversation_key = f"codex:{digest}"
    return RuntimeConversationIdentity(
        conversation_key=conversation_key,
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref=provider_ref,
        provider_runtime_ref=provider_ref,
        compat_session_id=compat_session_id,
        adapter_name="codex-app-server",
        adapter_version="1",
    )


def _provider_event_id(message: dict[str, Any]) -> str | None:
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    item = params.get("item") if isinstance(params.get("item"), dict) else {}
    for candidate in (
        params.get("eventId"),
        params.get("event_id"),
        item.get("eventId"),
        item.get("event_id"),
    ):
        value = str(candidate or "").strip()
        if value:
            return value[:320]
    return None


def _timeline_text(item: dict[str, Any]) -> str:
    for candidate in (item.get("text"), item.get("message"), item.get("outputText")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate[:MAX_RUNTIME_TIMELINE_TEXT]
    content = item.get("content")
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            candidate = part.get("text") or part.get("output_text")
            if isinstance(candidate, str):
                chunks.append(candidate)
        return "".join(chunks)[:MAX_RUNTIME_TIMELINE_TEXT]
    return ""


def _turn_execution(params: dict[str, Any]) -> str:
    turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
    status = str(turn.get("status") or params.get("status") or "completed").strip().lower()
    if status in {"cancelled", "canceled", "aborted", "interrupted"}:
        return "cancelled"
    if status in {"failed", "error"}:
        return "failed"
    return "succeeded"


class CodexRuntimeEventAdapter:
    """Maps Codex app-server evidence into the negotiated Runtime Fabric schemas."""

    def __init__(self, job: dict[str, Any], *, client: PermissionClient | None) -> None:
        self.job = job
        self.client = client
        state_root_value = getattr(client, "runtime_event_state_dir", None) if client is not None else None
        self.identity = _runtime_identity(
            job,
            state_root=Path(state_root_value) if state_root_value is not None else None,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.client is not None and getattr(self.client, "runtime_fabric_enabled", False))

    def _schema_enabled(self, payload_schema: str) -> bool:
        if not self.enabled or self.client is None:
            return False
        schemas = getattr(self.client, "runtime_fabric_supported_schemas", None)
        return schemas is None or payload_schema in schemas

    def _emit(
        self,
        *,
        event_type: str,
        source: str,
        payload_schema: str,
        payload: dict[str, Any],
        provider_event_id: str | None = None,
        stream_id: str = RUNTIME_EVENT_STREAM,
        flush: bool = False,
    ) -> None:
        if not self._schema_enabled(payload_schema) or self.client is None:
            return
        event = {
            "event_id": str(uuid4()),
            "provider_event_id": provider_event_id,
            "event_type": event_type,
            "source": source,
            "payload_schema": payload_schema,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        }
        self.client.queue_runtime_event(self.identity, stream_id, event)
        if flush:
            self._flush_deferred()

    def _flush_deferred(self) -> None:
        if not self.enabled or self.client is None:
            return
        try:
            self.client.flush_runtime_events(self.identity)
        except Exception:
            # The durable outbox remains authoritative; the worker heartbeat retries it.
            return

    def started(self) -> None:
        self._emit(
            event_type="connectivity.changed",
            source="runtime_heartbeat",
            payload_schema="connectivity.changed.v1",
            payload={"connectivity": "online"},
        )
        for capability in ("permission_events", "timeline_revisions"):
            self._emit(
                event_type="capability.changed",
                source="provider_structured",
                payload_schema="capability.changed.v1",
                payload={"capability_key": capability, "availability": "known", "value": True},
            )
        self._emit(
            event_type="execution.changed",
            source="provider_structured",
            payload_schema="execution.changed.v1",
            payload={"execution": "running"},
            flush=True,
        )

    def permission_requested(
        self,
        request_id: str,
        *,
        kind: str,
        provider_event_id: str | None = None,
    ) -> None:
        attention_kind = "user_input" if kind == "user_input" else "permission"
        self._emit(
            event_type="attention.changed",
            source="provider_structured",
            payload_schema="attention.changed.v1",
            payload={"attention_kind": attention_kind, "request_id": request_id},
            provider_event_id=provider_event_id,
            flush=True,
        )

    def permission_resolved(self, request_id: str, *, provider_event_id: str | None = None) -> None:
        self._emit(
            event_type="attention.changed",
            source="provider_structured",
            payload_schema="attention.changed.v1",
            payload={"attention_kind": "none", "request_id": request_id},
            provider_event_id=provider_event_id,
            flush=True,
        )

    def observe(self, message: dict[str, Any]) -> None:
        if not self.enabled:
            return
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        provider_event_id = _provider_event_id(message)
        if method in {"item/started", "item/updated", "item/completed"}:
            item = params.get("item") if isinstance(params.get("item"), dict) else params
            provider_item_id = str(item.get("id") or item.get("itemId") or "").strip()
            revision = item.get("revision", item.get("version"))
            if provider_item_id and isinstance(revision, int) and not isinstance(revision, bool) and revision >= 0:
                self._emit(
                    event_type="timeline.item",
                    source="provider_structured",
                    payload_schema="timeline.item.v1",
                    payload={
                        "provider_item_id": provider_item_id[:320],
                        "provider_revision": revision,
                        "text": _timeline_text(item),
                    },
                    provider_event_id=provider_event_id,
                )
            return
        if method == "turn/completed":
            self._emit(
                event_type="execution.changed",
                source="provider_structured",
                payload_schema="execution.changed.v1",
                payload={"execution": _turn_execution(params)},
                provider_event_id=provider_event_id,
                flush=True,
            )
            return
        if method == "error" and not _is_retryable_app_server_error(params):
            self._emit(
                event_type="health.changed",
                source="adapter_diagnostic",
                payload_schema="health.changed.v1",
                payload={"health": "error"},
                provider_event_id=provider_event_id,
                flush=True,
            )

    def explicit_transcript_backfill(self) -> int:
        if not self.enabled or self.client is None:
            return 0
        transcript_ref = _runtime_session_ref(self.job)
        state_root = getattr(self.client, "runtime_event_state_dir", None)
        if not transcript_ref or state_root is None:
            return 0
        rows = read_codex_transcript_backfill(Path(transcript_ref), Path(state_root) / "transcript-cursors")
        for row in rows:
            provider_item_id = row["provider_item_id"]
            self._emit(
                event_type="timeline.item",
                source="transcript_backfill",
                payload_schema="timeline.item.v1",
                payload={
                    "provider_item_id": provider_item_id,
                    "provider_revision": None,
                    "text": row["text"],
                },
                provider_event_id=None,
                stream_id=TRANSCRIPT_EVENT_STREAM,
            )
        if rows:
            self._flush_deferred()
        return len(rows)


def _transcript_cursor_path(transcript_path: Path, cursor_root: Path) -> Path:
    digest = hashlib.sha256(str(transcript_path.resolve()).encode("utf-8")).hexdigest()
    return cursor_root / f"codex-transcript-{digest}.json"


def _transcript_file_identity(transcript_path: Path) -> dict[str, Any]:
    stat = transcript_path.stat()
    return {
        "path_sha256": hashlib.sha256(str(transcript_path.resolve()).encode("utf-8")).hexdigest(),
        "device": int(stat.st_dev),
        "inode": int(stat.st_ino),
    }


def _persist_transcript_cursor(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    payload = _canonical_json(state).encode("utf-8")
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=".codex-transcript-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        os.replace(temporary, path)
        temporary = None
        try:
            path.chmod(0o600)
        except OSError:
            pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _transcript_record(row: Any, *, identity: dict[str, Any], offset: int, raw: bytes) -> dict[str, str] | None:
    if not isinstance(row, dict):
        return None
    item = row.get("item") if isinstance(row.get("item"), dict) else row
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    provider_item_id = str(
        item.get("id")
        or item.get("itemId")
        or payload.get("id")
        or payload.get("item_id")
        or ""
    ).strip()
    text = _timeline_text(item)
    if not text:
        text = _timeline_text(payload)
    if not text:
        message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        text = _timeline_text(message)
    if not text:
        return None
    if not provider_item_id:
        seed = f"{identity['path_sha256']}:{offset}:".encode("utf-8") + raw
        provider_item_id = "transcript-" + hashlib.sha256(seed).hexdigest()
    return {"provider_item_id": provider_item_id[:320], "text": text}


def read_codex_transcript_backfill(
    transcript_path: Path,
    cursor_root: Path,
    *,
    max_bytes: int = 64 * 1024,
) -> list[dict[str, str]]:
    """Read only a bounded append window and persist a protected local cursor."""

    if max_bytes < 256:
        raise ValueError("Codex transcript backfill bound is too small")
    transcript_path = Path(transcript_path)
    cursor_root = Path(cursor_root)
    if not transcript_path.is_file():
        return []
    identity = _transcript_file_identity(transcript_path)
    file_size = transcript_path.stat().st_size
    cursor_path = _transcript_cursor_path(transcript_path, cursor_root)
    previous: dict[str, Any] = {}
    if cursor_path.exists():
        loaded = json.loads(cursor_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("Codex transcript cursor is invalid")
        previous = loaded
    same_file = previous.get("file_identity") == identity
    previous_offset = previous.get("offset")
    if same_file and isinstance(previous_offset, int) and 0 <= previous_offset <= file_size:
        start = previous_offset
        discard_prefix = False
    else:
        start = max(0, file_size - max_bytes)
        discard_prefix = start > 0

    with transcript_path.open("rb") as stream:
        stream.seek(start)
        data = stream.read(min(max_bytes, file_size - start))
    last_newline = data.rfind(b"\n")
    if last_newline < 0:
        # Preserve an ordinary partial append for the next poll. A single record
        # larger than the hard read bound is intentionally skipped in bounded
        # chunks so it cannot stall ingestion forever.
        consumed = len(data) if len(data) == max_bytes else 0
        complete = b""
    else:
        consumed = last_newline + 1
        complete = data[:consumed]
    lines = complete.splitlines()
    if discard_prefix and lines:
        lines = lines[1:]

    rows: list[dict[str, str]] = []
    last_hash = previous.get("last_record_sha256") if same_file else None
    running_offset = start
    for index, raw in enumerate(complete.splitlines(keepends=True)):
        line_offset = running_offset
        running_offset += len(raw)
        if discard_prefix and index == 0:
            continue
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            decoded = json.loads(stripped)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        record = _transcript_record(decoded, identity=identity, offset=line_offset, raw=stripped)
        if record is not None:
            rows.append(record)
            last_hash = hashlib.sha256(stripped).hexdigest()

    _persist_transcript_cursor(
        cursor_path,
        {
            "version": 1,
            "file_identity": identity,
            "offset": start + consumed,
            "last_record_sha256": last_hash,
        },
    )
    return rows


def _workspace_root(job: dict[str, Any]) -> str:
    return str(job.get("workspace_root") or ".").strip() or "."


def _prompt(job: dict[str, Any]) -> str:
    prompt = str(_payload(job).get("prompt") or "").strip()
    if not prompt:
        raise ValueError("codex plan prompt cannot be empty")
    return prompt


def _validate_model_id(value: str) -> str:
    cleaned = str(value or "").strip()
    if cleaned and not MODEL_ID_RE.fullmatch(cleaned):
        raise ValueError("Invalid model identifier")
    return cleaned


def _model(controls: dict[str, Any]) -> str:
    explicit = _validate_model_id(str(controls.get("model") or ""))
    if explicit:
        return explicit
    return (
        _validate_model_id(
            os.getenv("AGENTHUB_CODEX_PLAN_MODEL")
            or os.getenv("AGENTHUB_CODEX_DEFAULT_MODEL")
            or DEFAULT_PLAN_MODEL
        )
        or DEFAULT_PLAN_MODEL
    )


def _reasoning_effort(controls: dict[str, Any]) -> str:
    value = str(controls.get("reasoning_effort") or controls.get("model_reasoning_effort") or "medium").strip()
    return value if value in ALLOWED_EFFORT else "medium"


def _approval_policy(controls: dict[str, Any]) -> str | None:
    if controls.get("yolo") is True:
        return "never"
    approval = str(controls.get("approval_mode") or "").strip()
    if not approval:
        policy_fallback = str(controls.get("approval_policy") or "").strip()
        if policy_fallback in ALLOWED_APPROVAL:
            return policy_fallback
        return None
    if approval not in ALLOWED_APPROVAL:
        raise ValueError("Unsupported codex approval_mode")
    return approval


def _sandbox_mode(controls: dict[str, Any]) -> str | None:
    if controls.get("yolo") is True:
        return "danger-full-access"
    sandbox = str(controls.get("sandbox_mode") or "").strip()
    if not sandbox:
        return None
    if sandbox not in ALLOWED_SANDBOX:
        raise ValueError("Unsupported codex sandbox_mode")
    return sandbox


def _sandbox_policy(sandbox: str | None) -> dict[str, Any] | None:
    if sandbox == "danger-full-access":
        return {"type": "dangerFullAccess"}
    if sandbox == "read-only":
        return {"type": "readOnly", "networkAccess": True}
    if sandbox == "workspace-write":
        return {
            "type": "workspaceWrite",
            "writableRoots": [],
            "networkAccess": True,
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": False,
        }
    return None


def build_collaboration_mode(job: dict[str, Any], *, collaboration_mode: str = "plan") -> dict[str, Any]:
    controls = _controls(job)
    return {
        "mode": collaboration_mode,
        "settings": {
            "model": _model(controls),
            "reasoning_effort": _reasoning_effort(controls),
            "developer_instructions": None,
        },
    }


def build_thread_resume_params(job: dict[str, Any], *, thread_id: str | None = None) -> dict[str, Any]:
    controls = _controls(job)
    params: dict[str, Any] = {
        "threadId": thread_id or _session_id(job),
        "cwd": _workspace_root(job),
        "persistExtendedHistory": True,
    }
    model = _validate_model_id(str(controls.get("model") or ""))
    if model:
        params["model"] = model
    approval = _approval_policy(controls)
    if approval:
        params["approvalPolicy"] = approval
    sandbox = _sandbox_mode(controls)
    if sandbox:
        params["sandbox"] = sandbox
    return params


def _extract_thread_settings(result: dict[str, Any]) -> dict[str, Any]:
    candidates: list[Any] = [result.get("settings"), result.get("threadSettings")]
    thread = result.get("thread")
    if isinstance(thread, dict):
        candidates.extend([thread.get("settings"), thread.get("threadSettings"), thread])
    candidates.append(result)
    for candidate in candidates:
        if isinstance(candidate, dict):
            return candidate
    return {}


def _extract_thread_id(result: dict[str, Any]) -> str | None:
    candidates: list[Any] = [
        result.get("threadId"),
        result.get("conversationId"),
        result.get("id"),
    ]
    thread = result.get("thread")
    if isinstance(thread, dict):
        candidates.extend([thread.get("threadId"), thread.get("conversationId"), thread.get("id")])
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value:
            return value
    return None


def _extract_turn_id(result: dict[str, Any]) -> str | None:
    if not isinstance(result, dict):
        return None
    candidates: list[Any] = [result.get("turnId")]
    turn = result.get("turn")
    if isinstance(turn, dict):
        candidates.extend([turn.get("id"), turn.get("turnId")])
    candidates.append(result.get("id"))
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value:
            return value
    return None


def _extract_message_thread_and_turn_id(message: dict[str, Any]) -> tuple[str | None, str | None]:
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    raw_thread = params.get("threadId") or params.get("conversationId")
    msg_thread_id = str(raw_thread).strip() if raw_thread is not None and str(raw_thread).strip() else None
    turn_obj = params.get("turn") if isinstance(params.get("turn"), dict) else None
    raw_turn = params.get("turnId") or (turn_obj.get("id") if turn_obj is not None else None)
    if not raw_turn and turn_obj is not None:
        raw_turn = turn_obj.get("turnId")
    msg_turn_id = str(raw_turn).strip() if raw_turn is not None and str(raw_turn).strip() else None
    return msg_thread_id, msg_turn_id


def _expected_provider_thread_id(job: dict[str, Any]) -> str:
    payload = _payload(job)
    if "provider_thread_id" in payload:
        explicit = str(payload.get("provider_thread_id") or "").strip()
        if explicit:
            return explicit
    return _session_id(job)


def _normalize_fast_state(result: dict[str, Any]) -> dict[str, Any]:
    settings = _extract_thread_settings(result)
    service_tier_raw = settings.get("serviceTier")
    reasoning_effort_raw = settings.get("reasoningEffort")
    service_tier = str(service_tier_raw).strip() if service_tier_raw is not None else None
    reasoning_effort = str(reasoning_effort_raw).strip() if reasoning_effort_raw is not None else None
    normalized_service_tier = service_tier.lower() if service_tier else None
    if normalized_service_tier == "priority":
        state = "enabled"
    elif normalized_service_tier in {"default", "standard", ""} or service_tier is None:
        state = "disabled"
    else:
        state = "unknown"
    return {
        "state": state,
        "service_tier": service_tier,
        "reasoning_effort": reasoning_effort,
        "raw": result,
    }


def build_turn_start_params(
    job: dict[str, Any],
    *,
    collaboration_mode: str = "plan",
    thread_id: str | None = None,
) -> dict[str, Any]:
    controls = _controls(job)
    params: dict[str, Any] = {
        "threadId": thread_id or _session_id(job),
        "input": [{"type": "text", "text": _prompt(job), "text_elements": []}],
        "cwd": _workspace_root(job),
        "collaborationMode": build_collaboration_mode(job, collaboration_mode=collaboration_mode),
    }
    approval = _approval_policy(controls)
    if approval:
        params["approvalPolicy"] = approval
    sandbox = _sandbox_policy(_sandbox_mode(controls))
    if sandbox:
        params["sandboxPolicy"] = sandbox
    return params


def _candidate_native_codex(shim_path: str) -> str | None:
    if os.name != "nt":
        return None
    path = Path(shim_path)
    if path.suffix.lower() not in {".cmd", ".bat", ".ps1"} and path.name.lower() != "codex":
        return shim_path if path.name.lower() == "codex.exe" else None
    sibling_exe = path.with_suffix(".exe")
    if sibling_exe.is_file():
        return str(sibling_exe)
    npm_dir = path.parent
    for pattern in (
        "node_modules/@openai/codex/node_modules/@openai/codex-win32-*/vendor/**/codex.exe",
        "node_modules/@openai/codex-win32-*/vendor/**/codex.exe",
    ):
        for candidate in npm_dir.glob(pattern):
            if candidate.is_file():
                return str(candidate)
    return None


def resolve_codex_executable() -> str:
    if os.name == "nt" and shutil.which is _STDLIB_WHICH:
        native_exe = _find_native_exe_on_path("codex.exe")
        if native_exe:
            return native_exe
    executable = shutil.which("codex")
    if executable is None:
        raise RuntimeError("Backend CLI not found: codex")
    return _candidate_native_codex(executable) or executable


def _safe_fragment(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "").strip())[:28].strip("-") or "request"


def _permission_id(job: dict[str, Any], request_id: Any, params: dict[str, Any]) -> str:
    job_id = _safe_fragment(job.get("job_id") or "job")
    item_id = _safe_fragment(params.get("itemId") or request_id)
    return f"prm_codex_{job_id}_{item_id}"[:64]


def _approval_permission_id(job: dict[str, Any], request_id: Any, params: dict[str, Any]) -> str:
    job_id = _safe_fragment(job.get("job_id") or "job")
    approval_id = _safe_fragment(params.get("approvalId") or params.get("callId") or params.get("itemId") or request_id)
    return f"prm_codex_{job_id}_{approval_id}"[:64]


def _choice_options(questions: list[dict[str, Any]]) -> list[dict[str, str]]:
    choices: list[dict[str, str]] = []
    for question in questions:
        question_id = str(question.get("id") or "question")
        options = question.get("options") if isinstance(question.get("options"), list) else []
        for index, option in enumerate(options):
            if not isinstance(option, dict):
                continue
            label = str(option.get("label") or "").strip()
            if not label:
                continue
            choice: dict[str, str] = {"id": f"{question_id}:{index}", "label": label, "question_id": question_id}
            description = str(option.get("description") or "").strip()
            if description:
                choice["description"] = description
            choices.append(choice)
    return choices


def _request_title(questions: list[dict[str, Any]]) -> str:
    if not questions:
        return "Codex Plan needs input"
    header = str(questions[0].get("header") or "").strip()
    question = str(questions[0].get("question") or "").strip()
    return (header or question or "Codex Plan needs input")[:240]


def _request_description(questions: list[dict[str, Any]]) -> str:
    if not questions:
        return "Codex app-server requested user input."
    return str(questions[0].get("question") or "").strip()


def _answer_label(permission: dict[str, Any], questions: list[dict[str, Any]]) -> str:
    response = permission.get("response") if isinstance(permission.get("response"), dict) else {}
    action = str(response.get("action") or permission.get("status") or "")
    if action in {"deny", "denied"}:
        raise RuntimeError("User denied Codex plan input request")
    answer = response.get("response") if isinstance(response.get("response"), dict) else {}
    label = str(answer.get("label") or answer.get("text") or answer.get("value") or "").strip()
    if label:
        return label
    choice_id = str(answer.get("choice") or "").strip()
    choices = _choice_options(questions)
    for choice in choices:
        if choice.get("id") == choice_id:
            return str(choice.get("label") or "").strip()
    return choice_id or "继续执行"


def _answer_labels_by_question(permission: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, str]:
    response = permission.get("response") if isinstance(permission.get("response"), dict) else {}
    answer = response.get("response") if isinstance(response.get("response"), dict) else {}
    answers = answer.get("answers") if isinstance(answer.get("answers"), dict) else {}
    choices = _choice_options(questions)
    labels: dict[str, str] = {}
    for question in questions:
        question_id = str(question.get("id") or "").strip()
        if not question_id:
            continue
        value = answers.get(question_id) if isinstance(answers.get(question_id), dict) else {}
        raw_label = str(value.get("label") or "").strip()
        freeform_text = str(value.get("text") or "").strip()
        choice_id = str(value.get("choice") or "").strip()
        if freeform_text and (choice_id.endswith(":other") or raw_label.lower().startswith("other") or raw_label.startswith("其他")):
            label = freeform_text
        else:
            label = str(value.get("label") or value.get("text") or value.get("value") or "").strip()
        if not label:
            for choice in choices:
                if choice.get("id") == choice_id:
                    label = str(choice.get("label") or "").strip()
                    break
        labels[question_id] = label or _answer_label(permission, [question])
    return labels


def _tool_user_input_response(permission: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
    labels_by_question = _answer_labels_by_question(permission, questions)
    answers: dict[str, Any] = {}
    for question in questions:
        question_id = str(question.get("id") or "").strip()
        if question_id:
            answers[question_id] = {"answers": [labels_by_question.get(question_id) or _answer_label(permission, [question])]}
    return {"answers": answers}


def _approval_choices() -> list[dict[str, str]]:
    return [
        {"id": "approved", "label": "批准", "description": "允许这一次请求。"},
        {"id": "approved_for_session", "label": "本会话批准", "description": "本次会话后续同类请求尽量直接允许。"},
        {"id": "denied", "label": "拒绝", "description": "拒绝本次请求，让 agent 尝试其他方式。"},
        {"id": "abort", "label": "中止", "description": "拒绝并让 agent 停下等待下一条指令。"},
    ]


def _approval_title(method: str) -> str:
    if "commandExecution" in method or "execCommand" in method:
        return "批准执行命令"
    if "fileChange" in method or "applyPatch" in method:
        return "批准修改文件"
    return "批准权限请求"


def _approval_kind(method: str) -> str:
    return "command_approval" if "commandExecution" in method or "execCommand" in method else "tool_approval"


def _approval_description(params: dict[str, Any]) -> str:
    reason = str(params.get("reason") or "").strip()
    if reason:
        return reason
    command = params.get("command")
    if isinstance(command, list) and command:
        return " ".join(str(item) for item in command)
    return "Codex 请求用户批准后继续。"


def _approval_decision(permission: dict[str, Any]) -> str:
    response = permission.get("response") if isinstance(permission.get("response"), dict) else {}
    action = str(response.get("action") or permission.get("status") or "").strip()
    answer = response.get("response") if isinstance(response.get("response"), dict) else {}
    choice = str(answer.get("choice") or answer.get("decision") or "").strip()
    if choice in APPROVAL_DECISIONS:
        return choice
    if action in {"allow", "allowed"}:
        return "approved"
    if action in {"deny", "denied"}:
        return "denied"
    return "approved"


def _is_retryable_app_server_error(params: dict[str, Any]) -> bool:
    if params.get("willRetry") is True:
        return True
    error = params.get("error") if isinstance(params.get("error"), dict) else {}
    info = error.get("codexErrorInfo") if isinstance(error.get("codexErrorInfo"), dict) else {}
    return "responseStreamDisconnected" in info


@dataclass
class CodexTurnResult:
    text: str
    timeline_items: list[dict[str, Any]] = field(default_factory=list)


class CodexAppServerClient:
    def __init__(
        self,
        executable: str | None = None,
        *,
        launched_argv: Sequence[str] | None = None,
        use_contained_process: bool = False,
        child_env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        early_correlation_window_seconds: float = 5.0,
    ) -> None:
        self.executable = executable or resolve_codex_executable()
        self._launched_argv = tuple(str(x) for x in launched_argv) if launched_argv is not None else None
        self._use_contained_process = bool(use_contained_process)
        self._child_env = dict(child_env) if child_env is not None else None
        self._cwd = cwd
        self._early_correlation_window_seconds = max(0.05, float(early_correlation_window_seconds))
        self._process: subprocess.Popen[str] | ContainedProcessHandle | None = None
        self._stdout: queue.Queue[str] = queue.Queue()
        self._stderr: list[str] = []
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._backlog: list[dict[str, Any]] = []
        self._next_id = 1
        self._active_lease: CodexTurnLeaseContext | None = None
        self._known_past_turn_ids: set[str] = set()
        self._pending_turn_lease: CodexTurnLeaseContext | None = None
        self._pending_dispatch_tracker: CodexDispatchTracker | None = None
        self._pending_require_turn_id: bool = False
        self._last_confirmed_turn_id: str | None = None
        self._pending_server_requests: int = 0
        self._poisoned: bool = False
        self._cancel_events: tuple[threading.Event, ...] = ()

    def __enter__(self) -> "CodexAppServerClient":
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def set_cancel_events(self, events: Sequence[threading.Event]) -> None:
        self._cancel_events = tuple(ev for ev in events if ev is not None)

    def clear_cancel_events(self) -> None:
        self._cancel_events = ()

    def register_turn_lease(
        self,
        lease: CodexTurnLeaseContext,
        *,
        dispatch_tracker: CodexDispatchTracker | None = None,
    ) -> None:
        self._active_lease = lease
        self._known_past_turn_ids.update(lease.known_past_turn_ids)
        if dispatch_tracker is not None:
            dispatch_tracker.may_have_dispatched = True

    def clear_active_lease(self) -> None:
        self._active_lease = None
        self._pending_turn_lease = None
        self._pending_dispatch_tracker = None
        self._pending_require_turn_id = False
        self._last_confirmed_turn_id = None

    def is_alive(self) -> bool:
        return self._process is not None and not self._poisoned and self._process.poll() is None

    def is_clean_for_pool_return(self) -> bool:
        return (
            self.is_alive()
            and self._pending_server_requests == 0
            and len(self._backlog) == 0
            and self._stdout.empty()
        )

    def _is_cancelled(self) -> bool:
        return any(ev.is_set() for ev in self._cancel_events)

    def _check_cancelled(self) -> None:
        if self._is_cancelled():
            self.force_kill()
            raise WorkExecutionCancelled("Codex app-server execution was cancelled")

    def _wait_with_cancellation(self, seconds: float, deadline: float) -> None:
        self._check_cancelled()
        wait_total = max(0.0, min(float(seconds), deadline - time.monotonic()))
        if wait_total <= 0:
            return
        if not self._cancel_events or time.sleep is not _REAL_TIME_SLEEP:
            time.sleep(wait_total)
            self._check_cancelled()
            return
        if len(self._cancel_events) == 1:
            if self._cancel_events[0].wait(timeout=wait_total):
                self._check_cancelled()
            return
        slice_end = time.monotonic() + wait_total
        while True:
            self._check_cancelled()
            rem = slice_end - time.monotonic()
            if rem <= 0:
                break
            if self._cancel_events[0].wait(timeout=min(0.05, rem)):
                self._check_cancelled()
        self._check_cancelled()

    def start(self) -> None:
        if self._process is not None:
            return
        self._check_cancelled()
        argv = (
            list(self._launched_argv)
            if self._launched_argv is not None
            else [*resolve_windows_shim_command(self.executable), "app-server", "--listen", "stdio://", "--enable", "goals"]
        )
        env = dict(self._child_env) if self._child_env is not None else build_sanitized_child_env()
        if self._use_contained_process:
            self._process = spawn_contained_app_server_process(argv, env=env, cwd=self._cwd)
        else:
            self._process = subprocess.Popen(
                argv,
                cwd=self._cwd if (self._cwd and os.path.isdir(self._cwd)) else None,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        assert self._process.stdout is not None
        assert self._process.stderr is not None
        stdout_thread = threading.Thread(
            target=self._read_stdout,
            args=(self._process.stdout,),
            name="codex-app-server-stdout",
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=self._read_stderr,
            args=(self._process.stderr,),
            name="codex-app-server-stderr",
            daemon=True,
        )
        self._stdout_thread = stdout_thread
        self._stderr_thread = stderr_thread
        stdout_thread.start()
        stderr_thread.start()

    def force_kill(self) -> None:
        self._poisoned = True
        process = self._process
        self._process = None
        readers = [t for t in (self._stdout_thread, self._stderr_thread) if t is not None]
        self._stdout_thread = None
        self._stderr_thread = None
        if process is None:
            return
        if isinstance(process, ContainedProcessHandle):
            process.destroy(reader_threads=readers, join_timeout=2.0)
            return
        try:
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except Exception:
                    pass
            if process.poll() is None:
                if os.name == "nt" and isinstance(process, subprocess.Popen):
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True,
                        check=False,
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                if process.poll() is None:
                    process.kill()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
        finally:
            current = threading.current_thread()
            for reader in readers:
                if reader is not current and reader.is_alive():
                    reader.join(timeout=2.0)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def close(self) -> None:
        process = self._process
        if process is None:
            return
        if isinstance(process, ContainedProcessHandle) or self._poisoned:
            self.force_kill()
            return
        self._process = None
        readers = [t for t in (self._stdout_thread, self._stderr_thread) if t is not None]
        self._stdout_thread = None
        self._stderr_thread = None
        try:
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except Exception:
                    pass
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                            capture_output=True,
                            check=False,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    else:
                        process.kill()
        finally:
            current = threading.current_thread()
            for reader in readers:
                if reader is not current and reader.is_alive():
                    reader.join(timeout=2.0)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def initialize(self) -> dict[str, Any]:
        return self.request(
            "initialize",
            {
                "clientInfo": {"name": "AgentHub Worker", "title": "AgentHub Worker", "version": "1.4.1"},
                "capabilities": {"experimentalApi": True},
            },
            timeout_seconds=30,
        )

    def _request_turn_start(
        self,
        params: dict[str, Any] | None,
        *,
        lease: CodexTurnLeaseContext,
        dispatch_tracker: CodexDispatchTracker | None,
        timeout_seconds: int,
        require_turn_id: bool,
    ) -> tuple[dict[str, Any], str | None]:
        self._check_cancelled()
        request_id = self._next_id
        self._next_id += 1
        self._last_confirmed_turn_id = None
        # Contract C5: Pre-write lease registration + zero-replay dispatch flag BEFORE stdin write!
        self.register_turn_lease(lease, dispatch_tracker=dispatch_tracker)
        self._write({"jsonrpc": "2.0", "id": request_id, "method": "turn/start", "params": params or {}})

        overall_deadline = time.monotonic() + timeout_seconds
        early_request_deadline: float | None = None
        while True:
            self._check_cancelled()
            effective_deadline = (
                overall_deadline
                if early_request_deadline is None
                else min(overall_deadline, early_request_deadline)
            )
            if time.monotonic() >= effective_deadline:
                self.force_kill()
                if early_request_deadline is not None and early_request_deadline <= overall_deadline:
                    raise CodexWarmPoolIsolationError(
                        "codex app-server turn/start did not confirm actual_turn_id within bounded correlation window after early server request"
                    )
                raise TimeoutError("codex app-server turn/start timed out")

            message = self._read_message(effective_deadline, use_backlog=False)
            if message is None:
                continue

            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    self.force_kill()
                    raise RuntimeError(f"codex app-server turn/start failed: {message['error']}")
                result = message.get("result")
                result_dict = result if isinstance(result, dict) else {}
                res_thread_id = _extract_thread_id(result_dict)
                if res_thread_id and res_thread_id != lease.expected_provider_thread_id:
                    self.force_kill()
                    raise CodexWarmPoolIsolationError(
                        f"codex app-server turn/start thread_id mismatch: expected {lease.expected_provider_thread_id!r}, got {res_thread_id!r}"
                    )
                actual_turn_id = _extract_turn_id(result_dict)
                if actual_turn_id and actual_turn_id in lease.known_past_turn_ids:
                    self.force_kill()
                    raise CodexWarmPoolIsolationError(
                        f"codex app-server turn/start returned past turn_id {actual_turn_id!r}"
                    )
                has_buffered_early_request = any("id" in item for item in self._backlog)
                has_buffered_turn_tag = any(
                    _extract_message_thread_and_turn_id(item)[1] is not None for item in self._backlog
                )
                if not actual_turn_id and (require_turn_id or has_buffered_early_request or has_buffered_turn_tag):
                    self.force_kill()
                    raise CodexWarmPoolIsolationError(
                        "codex app-server turn/start returned empty actual_turn_id"
                    )
                self._last_confirmed_turn_id = actual_turn_id
                return result_dict, actual_turn_id

            if "method" not in message:
                self.force_kill()
                raise CodexWarmPoolIsolationError(
                    f"codex app-server emitted unexpected JSON-RPC response id={message.get('id')!r} during turn/start"
                )

            msg_thread_id, msg_turn_id = _extract_message_thread_and_turn_id(message)
            is_server_request = "id" in message
            if is_server_request and (not msg_thread_id or not msg_turn_id):
                self.force_kill()
                raise CodexWarmPoolIsolationError(
                    "codex app-server sent untagged early server request missing threadId or turnId before turn/start confirmation"
                )
            if (msg_thread_id and msg_thread_id != lease.expected_provider_thread_id) or (
                msg_turn_id and msg_turn_id in lease.known_past_turn_ids
            ):
                self.force_kill()
                raise CodexWarmPoolIsolationError(
                    f"codex app-server sent cross-thread or past-turn early message (thread={msg_thread_id!r}, turn={msg_turn_id!r})"
                )

            self._backlog.append(message)
            if is_server_request and early_request_deadline is None:
                early_request_deadline = min(
                    overall_deadline,
                    time.monotonic() + self._early_correlation_window_seconds,
                )

    def request(self, method: str, params: dict[str, Any] | None, *, timeout_seconds: int) -> dict[str, Any]:
        if method == "turn/start":
            pending_lease = self._pending_turn_lease
            pending_tracker = self._pending_dispatch_tracker
            require_tid = self._pending_require_turn_id
            self._pending_turn_lease = None
            self._pending_dispatch_tracker = None
            self._pending_require_turn_id = False
            if pending_lease is None:
                req_tid = str((params or {}).get("threadId") or "").strip()
                pending_lease = CodexTurnLeaseContext(
                    lease_epoch=uuid4().hex,
                    expected_provider_thread_id=req_tid,
                    known_past_turn_ids=frozenset(self._known_past_turn_ids),
                )
            result_dict, _ = self._request_turn_start(
                params,
                lease=pending_lease,
                dispatch_tracker=pending_tracker,
                timeout_seconds=timeout_seconds,
                require_turn_id=require_tid,
            )
            return result_dict

        self._check_cancelled()
        request_id = self._next_id
        self._next_id += 1
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            self._check_cancelled()
            message = self._read_message(deadline, use_backlog=False)
            if message is None:
                continue
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise RuntimeError(f"codex app-server {method} failed: {message['error']}")
                result = message.get("result")
                return result if isinstance(result, dict) else {}
            if "id" in message and "method" in message:
                self.force_kill()
                raise CodexWarmPoolIsolationError(
                    f"codex app-server emitted unexpected server request {message.get('method')!r} during {method}"
                )
            if "method" in message and self._known_past_turn_ids:
                _, msg_turn_id = _extract_message_thread_and_turn_id(message)
                if msg_turn_id and msg_turn_id in self._known_past_turn_ids:
                    self.force_kill()
                    raise CodexWarmPoolIsolationError(
                        f"codex app-server emitted stale past-turn notification {msg_turn_id!r} during {method}"
                    )
        self.force_kill()
        raise TimeoutError(f"codex app-server {method} timed out")

    def run_warm_leased_turn(
        self,
        job: dict[str, Any],
        *,
        collaboration_mode: str,
        client: PermissionClient | None,
        worker_id: str,
        timeout_seconds: int,
        expected_provider_thread_id: str,
        lease_epoch: str,
        known_past_turn_ids: frozenset[str],
        dispatch_tracker: CodexDispatchTracker | None = None,
    ) -> tuple[CodexTurnResult, str]:
        self._check_cancelled()
        # 1. Verify resumed thread identity BEFORE registering turn lease or sending turn/start!
        resume_result = self.request(
            "thread/resume",
            build_thread_resume_params(job, thread_id=expected_provider_thread_id),
            timeout_seconds=timeout_seconds,
        )
        resumed_thread_id = _extract_thread_id(resume_result)
        if not resumed_thread_id or resumed_thread_id != expected_provider_thread_id:
            self.force_kill()
            raise CodexWarmPoolIsolationError(
                f"codex app-server thread/resume thread_id mismatch: expected {expected_provider_thread_id!r}, got {resumed_thread_id!r}"
            )

        # 2. Pre-write lease registration + may_have_dispatched=True inside turn/start!
        self._pending_turn_lease = CodexTurnLeaseContext(
            lease_epoch=lease_epoch,
            expected_provider_thread_id=expected_provider_thread_id,
            known_past_turn_ids=frozenset(known_past_turn_ids),
        )
        self._pending_dispatch_tracker = dispatch_tracker
        self._pending_require_turn_id = True
        start_result = self.request(
            "turn/start",
            build_turn_start_params(
                job,
                collaboration_mode=collaboration_mode,
                thread_id=expected_provider_thread_id,
            ),
            timeout_seconds=timeout_seconds,
        )
        actual_turn_id = self._last_confirmed_turn_id or _extract_turn_id(start_result)
        if not actual_turn_id or actual_turn_id in known_past_turn_ids:
            self.force_kill()
            raise CodexWarmPoolIsolationError(
                f"codex app-server turn/start failed to confirm fresh actual_turn_id: {actual_turn_id!r}"
            )

        turn_result = self._wait_for_turn(
            job,
            collaboration_mode=collaboration_mode,
            client=client,
            worker_id=worker_id,
            timeout_seconds=timeout_seconds,
            expected_provider_thread_id=expected_provider_thread_id,
            actual_turn_id=actual_turn_id,
            known_past_turn_ids=frozenset(known_past_turn_ids),
            strict_turn_isolation=True,
        )
        self._known_past_turn_ids.add(actual_turn_id)
        return turn_result, actual_turn_id

    def run_turn(
        self,
        job: dict[str, Any],
        *,
        collaboration_mode: str,
        client: PermissionClient | None,
        worker_id: str,
        timeout_seconds: int,
        dispatch_tracker: CodexDispatchTracker | None = None,
    ) -> CodexTurnResult:
        self.initialize()
        expected_tid = _expected_provider_thread_id(job)
        resume_result = self.request(
            "thread/resume",
            build_thread_resume_params(job, thread_id=expected_tid),
            timeout_seconds=timeout_seconds,
        )
        resumed_tid = _extract_thread_id(resume_result)
        if resumed_tid and resumed_tid != expected_tid:
            self.force_kill()
            raise CodexWarmPoolIsolationError(
                f"codex app-server thread/resume thread_id mismatch: expected {expected_tid!r}, got {resumed_tid!r}"
            )
        self._pending_turn_lease = CodexTurnLeaseContext(
            lease_epoch=uuid4().hex,
            expected_provider_thread_id=expected_tid,
            known_past_turn_ids=frozenset(self._known_past_turn_ids),
        )
        self._pending_dispatch_tracker = dispatch_tracker
        self._pending_require_turn_id = False
        start_result = self.request(
            "turn/start",
            build_turn_start_params(job, collaboration_mode=collaboration_mode, thread_id=expected_tid),
            timeout_seconds=timeout_seconds,
        )
        # If a test monkeypatched self.request directly, ensure pending state is cleared.
        if self._pending_dispatch_tracker is not None:
            dispatch_tracker_ref = self._pending_dispatch_tracker
            self._pending_turn_lease = None
            self._pending_dispatch_tracker = None
            self._pending_require_turn_id = False
            dispatch_tracker_ref.may_have_dispatched = True
        actual_turn_id = self._last_confirmed_turn_id or _extract_turn_id(start_result)
        return self._wait_for_turn(
            job,
            collaboration_mode=collaboration_mode,
            client=client,
            worker_id=worker_id,
            timeout_seconds=timeout_seconds,
            expected_provider_thread_id=expected_tid,
            actual_turn_id=actual_turn_id,
            known_past_turn_ids=frozenset(self._known_past_turn_ids),
            strict_turn_isolation=bool(actual_turn_id),
        )

    def read_fast_mode(self, job: dict[str, Any], *, timeout_seconds: int) -> dict[str, Any]:
        self.initialize()
        result = self.request("thread/resume", build_thread_resume_params(job), timeout_seconds=timeout_seconds)
        return _normalize_fast_state(result)

    def toggle_fast_mode(self, job: dict[str, Any], *, enabled: bool, timeout_seconds: int) -> dict[str, Any]:
        self.initialize()
        resume_result = self.request("thread/resume", build_thread_resume_params(job), timeout_seconds=timeout_seconds)
        resolved_thread_id = _extract_thread_id(resume_result) or _runtime_session_ref(job) or _session_id(job)
        update_params: dict[str, Any] = {
            "threadId": resolved_thread_id,
            "cwd": _workspace_root(job),
            "serviceTier": "fast" if enabled else None,
        }
        if not enabled:
            update_params["reasoningEffort"] = None
        self.request("thread/settings/update", update_params, timeout_seconds=timeout_seconds)
        result = self.request(
            "thread/resume",
            build_thread_resume_params(job, thread_id=resolved_thread_id),
            timeout_seconds=timeout_seconds,
        )
        return _normalize_fast_state(result)

    def run_plan_turn(
        self,
        job: dict[str, Any],
        *,
        client: PermissionClient | None,
        worker_id: str,
        timeout_seconds: int,
        dispatch_tracker: CodexDispatchTracker | None = None,
    ) -> CodexTurnResult:
        return self.run_turn(
            job,
            collaboration_mode="plan",
            client=client,
            worker_id=worker_id,
            timeout_seconds=timeout_seconds,
            dispatch_tracker=dispatch_tracker,
        )

    def _verify_turn_message_isolation(
        self,
        message: dict[str, Any],
        *,
        expected_provider_thread_id: str | None,
        actual_turn_id: str | None,
        known_past_turn_ids: frozenset[str],
        strict_turn_isolation: bool,
    ) -> None:
        if "method" not in message:
            self.force_kill()
            raise CodexWarmPoolIsolationError(
                f"codex app-server emitted unexpected JSON-RPC response id={message.get('id')!r} during active turn"
            )
        method = str(message.get("method") or "")
        is_server_request = "id" in message
        msg_thread_id, msg_turn_id = _extract_message_thread_and_turn_id(message)

        if msg_turn_id and msg_turn_id in known_past_turn_ids:
            self.force_kill()
            raise CodexWarmPoolIsolationError(
                f"codex app-server emitted past-turn message {msg_turn_id!r} on active turn"
            )
        if expected_provider_thread_id and msg_thread_id and msg_thread_id != expected_provider_thread_id:
            self.force_kill()
            raise CodexWarmPoolIsolationError(
                f"codex app-server emitted cross-thread message: expected {expected_provider_thread_id!r}, got {msg_thread_id!r}"
            )

        if is_server_request:
            if strict_turn_isolation or actual_turn_id is not None:
                if (
                    not msg_thread_id
                    or (expected_provider_thread_id and msg_thread_id != expected_provider_thread_id)
                    or not msg_turn_id
                    or msg_turn_id != actual_turn_id
                ):
                    self.force_kill()
                    raise CodexWarmPoolIsolationError(
                        f"codex app-server server request {method!r} failed turn correlation: "
                        f"expected=({expected_provider_thread_id!r}, {actual_turn_id!r}), got=({msg_thread_id!r}, {msg_turn_id!r})"
                    )
            return

        if strict_turn_isolation or actual_turn_id is not None:
            if msg_turn_id is not None:
                if msg_turn_id != actual_turn_id or (
                    expected_provider_thread_id and msg_thread_id != expected_provider_thread_id
                ):
                    self.force_kill()
                    raise CodexWarmPoolIsolationError(
                        f"codex app-server turn notification {method!r} failed correlation: "
                        f"expected=({expected_provider_thread_id!r}, {actual_turn_id!r}), got=({msg_thread_id!r}, {msg_turn_id!r})"
                    )
            elif method == "turn/completed" and strict_turn_isolation:
                self.force_kill()
                raise CodexWarmPoolIsolationError(
                    "codex app-server turn/completed missing matching threadId or turnId"
                )

    def _wait_for_turn(
        self,
        job: dict[str, Any],
        *,
        collaboration_mode: str,
        client: PermissionClient | None,
        worker_id: str,
        timeout_seconds: int,
        expected_provider_thread_id: str | None = None,
        actual_turn_id: str | None = None,
        known_past_turn_ids: frozenset[str] = frozenset(),
        strict_turn_isolation: bool = False,
    ) -> CodexTurnResult:
        deadline = time.monotonic() + timeout_seconds
        plan_chunks: list[str] = []
        assistant_chunks: list[str] = []
        event_items: list[dict[str, Any]] = []
        latest_plan = ""

        # Pre-validate all buffered early messages BEFORE emitting any external runtime_events or permissions!
        if self._backlog:
            for buffered_msg in list(self._backlog):
                self._verify_turn_message_isolation(
                    buffered_msg,
                    expected_provider_thread_id=expected_provider_thread_id,
                    actual_turn_id=actual_turn_id,
                    known_past_turn_ids=known_past_turn_ids,
                    strict_turn_isolation=strict_turn_isolation,
                )

        runtime_events = CodexRuntimeEventAdapter(job, client=client)
        runtime_events.started()
        while time.monotonic() < deadline:
            self._check_cancelled()
            message = self._read_message(deadline)
            if message is None:
                continue
            self._verify_turn_message_isolation(
                message,
                expected_provider_thread_id=expected_provider_thread_id,
                actual_turn_id=actual_turn_id,
                known_past_turn_ids=known_past_turn_ids,
                strict_turn_isolation=strict_turn_isolation,
            )
            method = str(message.get("method") or "")
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if "id" in message and method == "item/tool/requestUserInput":
                self._handle_user_input_request(
                    job,
                    message,
                    params,
                    client=client,
                    worker_id=worker_id,
                    deadline=deadline,
                    runtime_events=runtime_events,
                )
                continue
            if "id" in message and method in CODEX_APPROVAL_SOURCES:
                self._handle_approval_request(
                    job,
                    message,
                    params,
                    client=client,
                    worker_id=worker_id,
                    deadline=deadline,
                    runtime_events=runtime_events,
                )
                continue
            if "id" in message:
                self.force_kill()
                raise CodexWarmPoolIsolationError(
                    f"codex app-server sent unsupported server request method: {method!r}"
                )
            runtime_events.observe(message)
            if method == "item/plan/delta":
                plan_chunks.append(str(params.get("delta") or ""))
                continue
            if method == "item/agentMessage/delta":
                assistant_chunks.append(str(params.get("delta") or ""))
                continue
            if method == "turn/plan/updated":
                latest_plan = _format_plan_update(params)
                continue
            if method in {"thread/goal/updated", "thread/goal/cleared"}:
                event_items.append(_format_goal_event(method, params))
                continue
            if method == "error":
                if _is_retryable_app_server_error(params):
                    continue
                self.force_kill()
                raise RuntimeError(f"codex app-server error: {params}")
            if method == "turn/completed":
                break
        else:
            self.force_kill()
            raise TimeoutError("codex app-server plan turn timed out")

        if collaboration_mode == "plan":
            text = (latest_plan or "".join(plan_chunks) or "".join(assistant_chunks)).strip()
        else:
            text = ("".join(assistant_chunks) or latest_plan or "".join(plan_chunks)).strip()
        if not text:
            goal_text = str(event_items[-1].get("text") or "").strip() if event_items else ""
            text = goal_text or ("Codex Plan turn completed." if collaboration_mode == "plan" else "Codex turn completed.")
        reply_mode = "plan" if collaboration_mode == "plan" else "direct"
        if _payload(job).get("runtime_transcript_backfill") is True:
            runtime_events.explicit_transcript_backfill()
        return CodexTurnResult(
            text=text,
            timeline_items=[
                *event_items,
                {
                    "item_type": "assistant_message",
                    "role": "assistant",
                    "text": text,
                    "status": "completed",
                    "payload": {
                        "source": "codex_app_server",
                        "reply_mode": reply_mode,
                        "native_turn_mode": collaboration_mode,
                    },
                },
            ],
        )

    def _handle_user_input_request(
        self,
        job: dict[str, Any],
        request: dict[str, Any],
        params: dict[str, Any],
        *,
        client: PermissionClient | None,
        worker_id: str,
        deadline: float,
        runtime_events: CodexRuntimeEventAdapter | None = None,
    ) -> None:
        self._check_cancelled()
        questions = [item for item in params.get("questions", []) if isinstance(item, dict)]
        request_id = request.get("id")
        if client is None:
            self._write_error(request_id, "AgentHub worker is not connected to the control plane")
            raise RuntimeError("Codex Plan requested user input but no AgentHub client is available")
        self._pending_server_requests += 1
        resolved_cleanly = False
        try:
            permission_id = _permission_id(job, request_id, params)
            if runtime_events is not None:
                runtime_events.permission_requested(
                    permission_id,
                    kind="user_input",
                    provider_event_id=str(params.get("itemId") or request_id),
                )
            requested = client.request_permission(
                {
                    "permission_id": permission_id,
                    "session_id": _session_id(job),
                    "backend": "codex",
                    "kind": "question",
                    "title": _request_title(questions),
                    "description": _request_description(questions),
                    "detail": {
                        "source": NATIVE_PERMISSION_SOURCE,
                        "server_request_id": request_id,
                        "thread_id": params.get("threadId"),
                        "turn_id": params.get("turnId"),
                        "item_id": params.get("itemId"),
                        "questions": questions,
                    },
                    "actions": {"choices": _choice_options(questions)},
                }
            )
            permission = requested
            while time.monotonic() < deadline:
                self._check_cancelled()
                if permission.get("status") != "pending":
                    self._write(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": _tool_user_input_response(permission, questions),
                        }
                    )
                    resolved_cleanly = True
                    if runtime_events is not None:
                        runtime_events.permission_resolved(permission_id)
                    return
                self._wait_with_cancellation(2.0, deadline)
                permission = client.get_permission(permission_id)
            self._write_error(request_id, "Timed out waiting for AgentHub user input")
            raise TimeoutError("Timed out waiting for AgentHub user input")
        finally:
            if resolved_cleanly:
                self._pending_server_requests -= 1

    def _handle_approval_request(
        self,
        job: dict[str, Any],
        request: dict[str, Any],
        params: dict[str, Any],
        *,
        client: PermissionClient | None,
        worker_id: str,
        deadline: float,
        runtime_events: CodexRuntimeEventAdapter | None = None,
    ) -> None:
        self._check_cancelled()
        request_id = request.get("id")
        method = str(request.get("method") or "")
        if client is None:
            self._write_error(request_id, "AgentHub worker is not connected to the control plane")
            raise RuntimeError("Codex requested approval but no AgentHub client is available")
        self._pending_server_requests += 1
        resolved_cleanly = False
        try:
            permission_id = _approval_permission_id(job, request_id, params)
            if runtime_events is not None:
                runtime_events.permission_requested(
                    permission_id,
                    kind="permission",
                    provider_event_id=str(
                        params.get("approvalId") or params.get("callId") or params.get("itemId") or request_id
                    ),
                )
            requested = client.request_permission(
                {
                    "permission_id": permission_id,
                    "session_id": str(params.get("conversationId") or params.get("threadId") or _session_id(job)),
                    "backend": "codex",
                    "kind": _approval_kind(method),
                    "title": _approval_title(method),
                    "description": _approval_description(params),
                    "detail": {
                        "source": CODEX_APPROVAL_SOURCES.get(method, "codex_approval"),
                        "method": method,
                        "server_request_id": request_id,
                        "approval_id": params.get("approvalId"),
                        "call_id": params.get("callId"),
                        "item_id": params.get("itemId"),
                        "command": params.get("command"),
                        "cwd": params.get("cwd"),
                        "reason": params.get("reason"),
                        "raw_params": params,
                    },
                    "actions": {"choices": _approval_choices()},
                }
            )
            permission = requested
            while time.monotonic() < deadline:
                self._check_cancelled()
                if permission.get("status") != "pending":
                    self._write(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": {"decision": _approval_decision(permission)},
                        }
                    )
                    resolved_cleanly = True
                    if runtime_events is not None:
                        runtime_events.permission_resolved(permission_id)
                    return
                self._wait_with_cancellation(2.0, deadline)
                permission = client.get_permission(permission_id)
            self._write_error(request_id, "Timed out waiting for AgentHub approval")
            raise TimeoutError("Timed out waiting for AgentHub approval")
        finally:
            if resolved_cleanly:
                self._pending_server_requests -= 1

    def _write_error(self, request_id: Any, message: str) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": message}})

    def _write(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise RuntimeError("codex app-server is not running")
        process.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
        process.stdin.flush()

    def _read_message(self, deadline: float, *, use_backlog: bool = True) -> dict[str, Any] | None:
        self._check_cancelled()
        if use_backlog and self._backlog:
            return self._backlog.pop(0)
        process = self._process
        if process is None:
            raise RuntimeError("codex app-server is not running")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        slice_cap = 0.05 if self._cancel_events else 0.5
        timeout = max(0.01, min(slice_cap, remaining))
        try:
            line = self._stdout.get(timeout=timeout)
        except queue.Empty:
            self._check_cancelled()
            if process.poll() is not None and self._stdout.empty():
                raise RuntimeError(f"codex app-server exited {process.returncode}: {self._stderr_text()}")
            return None
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            return {"method": "warning", "params": {"message": line.strip()}}
        return message if isinstance(message, dict) else None

    def _stderr_text(self) -> str:
        return "\n".join(self._stderr)[-2000:].strip()

    def _read_stdout(self, pipe: Any) -> None:
        try:
            for line in pipe:
                self._stdout.put(line)
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _read_stderr(self, pipe: Any) -> None:
        try:
            for line in pipe:
                self._stderr.append(line.rstrip())
                if len(self._stderr) > 80:
                    del self._stderr[:20]
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass


def _format_plan_update(params: dict[str, Any]) -> str:
    lines: list[str] = []
    explanation = str(params.get("explanation") or "").strip()
    if explanation:
        lines.append(explanation)
    plan = params.get("plan") if isinstance(params.get("plan"), list) else []
    for index, step in enumerate(plan, start=1):
        if not isinstance(step, dict):
            continue
        text = str(step.get("step") or step.get("text") or "").strip()
        status = str(step.get("status") or "").strip()
        if not text:
            continue
        prefix = f"{index}. "
        suffix = f" [{status}]" if status else ""
        lines.append(f"{prefix}{text}{suffix}")
    return "\n".join(lines).strip()


def _format_goal_event(method: str, params: dict[str, Any]) -> dict[str, Any]:
    goal = params.get("goal") if isinstance(params.get("goal"), dict) else {}
    objective = str(goal.get("objective") or "").strip()
    status = str(goal.get("status") or ("cleared" if method == "thread/goal/cleared" else "active")).strip()
    if method == "thread/goal/cleared":
        text = "目标已清除。"
    else:
        text = f"目标：{objective or '未命名目标'}"
        if status:
            text = f"{text}\n状态：{status}"
        token_budget = goal.get("tokenBudget")
        tokens_used = goal.get("tokensUsed")
        if token_budget is not None:
            text = f"{text}\nToken：{tokens_used or 0}/{token_budget}"
        elif tokens_used is not None:
            text = f"{text}\nToken：{tokens_used}"
        time_used = goal.get("timeUsedSeconds")
        if time_used is not None:
            text = f"{text}\n耗时：{time_used}s"
    return {
        "item_type": "goal",
        "role": "system",
        "text": text,
        "status": status or None,
        "payload": {
            "source": "codex_goal",
            "method": method,
            "thread_id": params.get("threadId"),
            "turn_id": params.get("turnId"),
            "goal": goal,
        },
    }


def _publish_plan_timeline(client: PermissionClient | None, session_id: str, result: CodexTurnResult) -> None:
    if client is None or not result.timeline_items:
        return
    try:
        client.publish_timeline(session_id, result.timeline_items, replace=False)
    except Exception:
        return


def _execute_codex_app_server_turn(
    job: dict[str, Any],
    *,
    collaboration_mode: str,
    client: PermissionClient | None = None,
    worker_id: str = "",
    timeout_seconds: int = 3600,
    warm_pool: CodexWarmProcessPool | None = None,
    dispatch_tracker: CodexDispatchTracker | None = None,
    cancellation_event: threading.Event | None = None,
    secret_env: Mapping[str, str] | None = None,
) -> str:
    if cancellation_event is not None and cancellation_event.is_set():
        raise WorkExecutionCancelled("Codex execution was cancelled before starting")

    pool_cancel_event: threading.Event | None = None
    if warm_pool is not None:
        pool_cancel_event = threading.Event()
        warm_pool.register_cancel_event(pool_cancel_event)

    try:
        active_events = [ev for ev in (cancellation_event, pool_cancel_event) if ev is not None]
        if any(ev.is_set() for ev in active_events):
            raise WorkExecutionCancelled("Codex execution was cancelled before starting")

        executable = resolve_codex_executable()
        candidate, _reason = evaluate_warm_pool_candidate(
            job,
            worker_id=worker_id,
            warm_pool=warm_pool,
            secret_env=secret_env,
            executable=executable,
        )

        lease_handle = None
        if candidate is not None and warm_pool is not None:
            combined_cancel = cancellation_event
            if pool_cancel_event is not None and pool_cancel_event.is_set():
                raise WorkExecutionCancelled("Codex warm pool closed before borrowing")
            lease_handle = warm_pool.borrow(candidate, cancellation_event=combined_cancel)

        if lease_handle is not None and candidate is not None and warm_pool is not None:
            leased_client = lease_handle.client
            returned_cleanly = False
            completed_turn_id: str | None = None
            set_events_fn = getattr(leased_client, "set_cancel_events", None)
            clear_events_fn = getattr(leased_client, "clear_cancel_events", None)
            if callable(set_events_fn):
                set_events_fn(active_events)
            try:
                result, completed_turn_id = leased_client.run_warm_leased_turn(
                    job,
                    collaboration_mode=collaboration_mode,
                    client=client,
                    worker_id=worker_id,
                    timeout_seconds=timeout_seconds,
                    expected_provider_thread_id=candidate.expected_provider_thread_id,
                    lease_epoch=lease_handle.lease_epoch,
                    known_past_turn_ids=lease_handle.known_past_turn_ids,
                    dispatch_tracker=dispatch_tracker,
                )
                returned_cleanly = True
            finally:
                if callable(clear_events_fn):
                    clear_events_fn()
                warm_pool.release(
                    lease_handle,
                    clean=returned_cleanly,
                    completed_turn_id=completed_turn_id if returned_cleanly else None,
                )
            _publish_plan_timeline(client, _session_id(job), result)
            return result.text

        cold_env = build_sanitized_child_env(secret_env) if secret_env else None
        app_server = CodexAppServerClient(
            executable=executable,
            child_env=cold_env,
        )
        app_server.set_cancel_events(active_events)
        with app_server:
            if collaboration_mode == "plan":
                try:
                    result = app_server.run_plan_turn(
                        job,
                        client=client,
                        worker_id=worker_id,
                        timeout_seconds=timeout_seconds,
                        dispatch_tracker=dispatch_tracker,
                    )
                except TypeError:
                    result = app_server.run_plan_turn(
                        job,
                        client=client,
                        worker_id=worker_id,
                        timeout_seconds=timeout_seconds,
                    )
            else:
                try:
                    result = app_server.run_turn(
                        job,
                        collaboration_mode=collaboration_mode,
                        client=client,
                        worker_id=worker_id,
                        timeout_seconds=timeout_seconds,
                        dispatch_tracker=dispatch_tracker,
                    )
                except TypeError:
                    result = app_server.run_turn(
                        job,
                        collaboration_mode=collaboration_mode,
                        client=client,
                        worker_id=worker_id,
                        timeout_seconds=timeout_seconds,
                    )
        _publish_plan_timeline(client, _session_id(job), result)
        return result.text
    finally:
        if warm_pool is not None and pool_cancel_event is not None:
            warm_pool.unregister_cancel_event(pool_cancel_event)


def run_codex_plan_turn(
    job: dict[str, Any],
    *,
    client: PermissionClient | None = None,
    worker_id: str = "",
    timeout_seconds: int = 3600,
    warm_pool: CodexWarmProcessPool | None = None,
    dispatch_tracker: CodexDispatchTracker | None = None,
    cancellation_event: threading.Event | None = None,
    secret_env: Mapping[str, str] | None = None,
) -> str:
    return _execute_codex_app_server_turn(
        job,
        collaboration_mode="plan",
        client=client,
        worker_id=worker_id,
        timeout_seconds=timeout_seconds,
        warm_pool=warm_pool,
        dispatch_tracker=dispatch_tracker,
        cancellation_event=cancellation_event,
        secret_env=secret_env,
    )


def run_codex_turn(
    job: dict[str, Any],
    *,
    collaboration_mode: str,
    client: PermissionClient | None = None,
    worker_id: str = "",
    timeout_seconds: int = 3600,
    warm_pool: CodexWarmProcessPool | None = None,
    dispatch_tracker: CodexDispatchTracker | None = None,
    cancellation_event: threading.Event | None = None,
    secret_env: Mapping[str, str] | None = None,
) -> str:
    return _execute_codex_app_server_turn(
        job,
        collaboration_mode=collaboration_mode,
        client=client,
        worker_id=worker_id,
        timeout_seconds=timeout_seconds,
        warm_pool=warm_pool,
        dispatch_tracker=dispatch_tracker,
        cancellation_event=cancellation_event,
        secret_env=secret_env,
    )


def read_codex_fast_mode(job: dict[str, Any], *, timeout_seconds: int = 3600) -> dict[str, Any]:
    with CodexAppServerClient() as app_server:
        return app_server.read_fast_mode(job, timeout_seconds=timeout_seconds)


def toggle_codex_fast_mode(job: dict[str, Any], *, enabled: bool, timeout_seconds: int = 3600) -> dict[str, Any]:
    with CodexAppServerClient() as app_server:
        return app_server.toggle_fast_mode(job, enabled=enabled, timeout_seconds=timeout_seconds)
