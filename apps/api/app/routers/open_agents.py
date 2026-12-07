from __future__ import annotations

import codecs
import ipaddress
import re
import socket
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select

from app.core.audit import write_event
from app.core.config import Settings
from app.core.deps import (
    SESSION_COOKIE,
    Actor,
    DbSession,
    _bearer_token,
    authenticate_actor,
    require_min_role,
)
from app.core.job_blobs import set_job_bodies
from app.core.json import dumps_json, loads_json
from app.core.resource_access import (
    _bound_projects,
    _member,
    _path_parts,
    _worker_allows_workspace_root,
    inference_only_worker,
    load_delegated_actor,
    require_project_access,
    require_session_access,
    require_worker_access,
)
from app.core.secrets import (
    assert_secret_controls_authorized,
    decrypt_secret_value,
    encrypt_secret_value,
    has_secret_controls,
)
from app.core.session_state import set_session_status
from app.core.spaces import require_space_role, resolve_actor_space
from app.models import AgentSession, AgentTimeline, Job, SettingEntry, Worker, new_id, utcnow
from app.privacy_deletion import guard_session_content
from app.routers.sessions import (
    _active_subagent_bubble_approval,
    _assert_subagent_controls_ceiling,
    _clamp_subagent_override_controls,
    _consume_subagent_bubble_approval_turn,
    _controls_for_reply_mode,
    _normalize_controls,
    _plan_prompt,
    _reject_subagent_direct_mutation,
    _reject_unsupported_virtual_session,
    _workspace_label,
    upsert_session,
)
from app.schemas import ConnectorWorkspaceContextIn, RuntimeStatus, SessionCreateIn, TimelineItemType, TimelineRole
from app.services import (
    BACKEND_SLUG_RE,
    NON_BACKEND_CAPABILITY_KEYS,
    SESSION_STATES,
    session_out,
    sync_session_from_timeline,
    timeline_item_out,
    upsert_timeline_items,
)

router = APIRouter(prefix="/api/open-agents/v1", tags=["open-agents"])

CONNECTOR_KEY_PREFIX = "open_agent_connector:"
CONNECTOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,179}$")
MAX_CONNECTOR_RESPONSE_BYTES = 2 * 1024 * 1024
ConnectorTransport = Literal["http-sse", "openai-chat", "webhook"]

BLOCKED_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)
BLOCKED_HOSTNAMES = frozenset({"metadata", "metadata.google.internal", "instance-data"})
BLOCKED_REBINDING_SUFFIXES = (".nip.io", ".sslip.io", ".xip.io", ".localtest.me", ".lvh.me")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)


def _ssrf_rejected(message: str, code: str = "OPEN_AGENT_ENDPOINT_SSRF_BLOCKED") -> HTTPException:
    return HTTPException(status_code=400, detail={"code": code, "message": message})


def redact_url_for_error(text: str) -> str:
    def _strip_sensitive(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parts = urlsplit(raw)
            host = parts.hostname or "endpoint"
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"{host}:{parts.port}" if parts.port else host
            return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        except ValueError:
            return "[REDACTED_URL]"

    return _URL_IN_TEXT_RE.sub(_strip_sensitive, text)


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _ip_is_blocked(ip.ipv4_mapped):
            return True
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return any(ip in net for net in BLOCKED_NETWORKS)


def _verify_resolved_addresses(host: str, port: int, *, fail_on_unresolvable: bool) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        if fail_on_unresolvable:
            raise _ssrf_rejected(
                "Connector endpoint hostname could not be resolved",
                "OPEN_AGENT_ENDPOINT_UNRESOLVABLE",
            ) from exc
        return []
    if not infos:
        if fail_on_unresolvable:
            raise _ssrf_rejected(
                "Connector endpoint hostname could not be resolved",
                "OPEN_AGENT_ENDPOINT_UNRESOLVABLE",
            )
        return []

    verified: list[str] = []
    seen: set[str] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise _ssrf_rejected("Connector hostname resolved to an invalid IP address") from exc
        if _ip_is_blocked(ip_obj):
            raise _ssrf_rejected(
                "Connector hostname resolved to a blocked private, loopback, link-local, or metadata IP"
            )
        canonical = str(ip_obj)
        if canonical not in seen:
            seen.add(canonical)
            verified.append(canonical)
    return verified


def validate_connector_endpoint_url(
    raw_url: str,
    *,
    allow_local_dev: bool = False,
    is_production: bool = False,
) -> str:
    url = raw_url.strip()
    if not url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise _ssrf_rejected("Connector endpoint_url is invalid", "OPEN_AGENT_ENDPOINT_INVALID")
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"https", "http"}:
        raise _ssrf_rejected(
            "Connector endpoint_url must use https://",
            "OPEN_AGENT_ENDPOINT_HTTPS_REQUIRED",
        )
    if parsed.username or parsed.password or not parsed.hostname:
        raise _ssrf_rejected("Connector endpoint_url host is invalid", "OPEN_AGENT_ENDPOINT_INVALID")
    try:
        port = parsed.port
    except ValueError as exc:
        raise _ssrf_rejected("Connector endpoint_url port is invalid", "OPEN_AGENT_ENDPOINT_INVALID") from exc

    host = parsed.hostname.strip().lower().rstrip(".")
    if not host:
        raise _ssrf_rejected("Connector endpoint_url host is required", "OPEN_AGENT_ENDPOINT_INVALID")
    if host == "::1":
        raise _ssrf_rejected("Loopback IPv6 address ::1 is blocked")
    if (
        host in BLOCKED_HOSTNAMES
        or host.endswith((".internal", ".local", ".localhost"))
        or host.endswith(BLOCKED_REBINDING_SUFFIXES)
    ):
        raise _ssrf_rejected("Internal, metadata, or DNS-rebinding hostnames are blocked")

    explicit_local_http_allowed = (
        scheme == "http"
        and allow_local_dev
        and not is_production
        and host in {"127.0.0.1", "localhost"}
    )
    if host == "localhost":
        if explicit_local_http_allowed:
            return url
        raise _ssrf_rejected(
            "localhost requires explicit local-dev http:// configuration in non-production environments"
        )

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if all(part.isdigit() or part.startswith("0x") for part in labels if part):
            raise _ssrf_rejected("Non-canonical numeric IP literals are blocked")
        ip_obj = None

    if ip_obj is not None:
        if (
            explicit_local_http_allowed
            and isinstance(ip_obj, ipaddress.IPv4Address)
            and ip_obj == ipaddress.IPv4Address("127.0.0.1")
        ):
            return url
        if _ip_is_blocked(ip_obj):
            raise _ssrf_rejected("Private, loopback, link-local, and metadata IPs are blocked")

    if scheme != "https":
        raise _ssrf_rejected(
            "Connector endpoint_url must use https://",
            "OPEN_AGENT_ENDPOINT_HTTPS_REQUIRED",
        )

    return url


def resolve_and_verify_public_endpoint(
    raw_url: str,
    *,
    allow_local_dev: bool = False,
    is_production: bool = False,
) -> tuple[str, str, int, list[str]]:
    validated_url = validate_connector_endpoint_url(
        raw_url,
        allow_local_dev=allow_local_dev,
        is_production=is_production,
    )
    parsed = urlsplit(validated_url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)

    explicit_local_http_allowed = (
        scheme == "http"
        and allow_local_dev
        and not is_production
        and host in {"127.0.0.1", "localhost"}
    )
    if explicit_local_http_allowed:
        return validated_url, host, port, ["127.0.0.1"]

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _ip_is_blocked(ip_obj):
            raise _ssrf_rejected("Private, loopback, link-local, and metadata IPs are blocked")
        return validated_url, host, port, [str(ip_obj)]

    verified_ips = _verify_resolved_addresses(host, port, fail_on_unresolvable=True)
    return validated_url, host, port, verified_ips


def _derive_open_backend_id(display_name: str, connector_id: str | None = None) -> str:
    seed = (display_name or connector_id or "").strip().lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", seed).strip("-._")[:56]
    if not slug or not slug[0].isalnum():
        slug = f"agent-{new_id('oac')[-8:].lower()}"
    return f"open:{slug}"


class OpenAgentConnectorIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connector_id: str | None = Field(default=None, min_length=1, max_length=64)
    backend_id: str | None = Field(default=None, max_length=64)
    display_name: str = Field(min_length=1, max_length=160)
    transport: ConnectorTransport
    endpoint_url: str = Field(min_length=1, max_length=2048)
    default_model: str = Field(default="", max_length=160)
    api_key: str | None = Field(default=None, max_length=4096)
    enabled: bool = True
    allow_local_dev: bool = False

    @field_validator("connector_id")
    @classmethod
    def _validate_connector_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if not CONNECTOR_ID_RE.fullmatch(normalized):
            raise ValueError("Invalid connector_id slug")
        return normalized

    @model_validator(mode="after")
    def _ensure_backend_id(self) -> "OpenAgentConnectorIn":
        raw = (self.backend_id or "").strip().lower()
        if not raw:
            raw = _derive_open_backend_id(self.display_name, self.connector_id)
        if not BACKEND_SLUG_RE.fullmatch(raw) or raw in NON_BACKEND_CAPABILITY_KEYS:
            raise ValueError("Invalid backend_id slug")
        self.backend_id = raw
        return self


class OpenAgentTimelineItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seq: int | None = Field(default=None, ge=1)
    item_type: TimelineItemType
    role: TimelineRole | None = None
    text: str = Field(default="", max_length=128_000)
    tool_call_id: str | None = Field(default=None, max_length=160)
    tool_name: str | None = Field(default=None, max_length=160)
    status: RuntimeStatus | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class OpenAgentIngestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=180)
    backend: str = Field(min_length=1, max_length=64)
    worker_id: str | None = Field(default=None, max_length=160)
    workspace_root: str = Field(default="", max_length=4096)
    project_name: str = Field(default="", max_length=240)
    namespace: str = Field(default="default", min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=240)
    session_role: Literal["primary", "subagent"] = "primary"
    parent_session_id: str | None = Field(default=None, max_length=180)
    subagent_role: str | None = Field(default=None, max_length=64)
    status: str = Field(default="ready", max_length=32)
    activity_summary: str = Field(default="", max_length=4000)
    last_message: str = Field(default="", max_length=32_000)
    timeline_items: list[OpenAgentTimelineItemIn] = Field(default_factory=list, max_length=500)

    @field_validator("session_id")
    @classmethod
    def _validate_session_id(cls, value: str) -> str:
        normalized = value.strip()
        if not SESSION_ID_RE.fullmatch(normalized):
            raise ValueError("Invalid session_id")
        return normalized

    @field_validator("parent_session_id")
    @classmethod
    def _validate_parent_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        if not SESSION_ID_RE.fullmatch(normalized):
            raise ValueError("Invalid parent_session_id")
        return normalized

    @field_validator("backend")
    @classmethod
    def _validate_backend(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not BACKEND_SLUG_RE.fullmatch(normalized) or normalized in NON_BACKEND_CAPABILITY_KEYS:
            raise ValueError("Invalid backend slug")
        return normalized


def _connector_out(entry: SettingEntry) -> dict[str, Any]:
    stored = loads_json(entry.value_json, {})
    if not isinstance(stored, dict):
        stored = {}
    connector_id = str(
        stored.get("connector_id") or entry.key.removeprefix(CONNECTOR_KEY_PREFIX)
    )
    created_at = stored.get("created_at") or (
        entry.created_at.isoformat() if entry.created_at else None
    )
    return {
        "connector_id": connector_id,
        "backend_id": str(stored.get("backend_id") or ""),
        "display_name": str(stored.get("display_name") or connector_id),
        "transport": str(stored.get("transport") or "http-sse"),
        "endpoint_url": str(stored.get("endpoint_url") or ""),
        "default_model": str(stored.get("default_model") or ""),
        "has_api_key": bool(stored.get("api_key_ciphertext")),
        "enabled": bool(stored.get("enabled", True)),
        "created_at": created_at,
    }


def list_enabled_space_connectors(db: Any, space_id: str | None) -> list[tuple[SettingEntry, dict[str, Any]]]:
    if not space_id:
        return []
    rows = (
        db.query(SettingEntry)
        .filter(
            SettingEntry.scope_type == "space",
            SettingEntry.scope_id == str(space_id),
            SettingEntry.key.like(f"{CONNECTOR_KEY_PREFIX}%"),
        )
        .order_by(SettingEntry.created_at.asc(), SettingEntry.key.asc())
        .all()
    )
    enabled: list[tuple[SettingEntry, dict[str, Any]]] = []
    for row in rows:
        stored = loads_json(row.value_json, {})
        if not isinstance(stored, dict) or not bool(stored.get("enabled", True)):
            continue
        backend_id = str(stored.get("backend_id") or "").strip().lower()
        if not backend_id or not BACKEND_SLUG_RE.fullmatch(backend_id) or backend_id in NON_BACKEND_CAPABILITY_KEYS:
            continue
        enabled.append((row, stored))
    return enabled


def get_enabled_open_agent_connector(
    db: Any,
    space_id: str | None,
    backend_id: str,
) -> dict[str, Any] | None:
    normalized = backend_id.strip().lower()
    if not normalized:
        return None
    for _entry, stored in list_enabled_space_connectors(db, space_id):
        if str(stored.get("backend_id") or "").strip().lower() == normalized:
            return stored
    return None


def _parse_connector_response_text(transport: str, raw_text: str, content_type: str) -> str:
    stripped = raw_text.strip()
    if not stripped:
        return "Webhook delivered" if transport == "webhook" else ""

    if "text/event-stream" in content_type.lower() or stripped.startswith("data:"):
        chunks: list[str] = []
        final_text = ""
        for raw_line in stripped.splitlines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            data_part = line[5:].strip()
            if not data_part or data_part == "[DONE]":
                continue
            try:
                ev = loads_json(data_part, None)
            except Exception:
                ev = None
            if isinstance(ev, dict):
                choices = ev.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or choices[0].get("message") or {}
                    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                        chunks.append(delta["content"])
                        continue
                ev_type = str(ev.get("type") or "").lower()
                if ev_type in {"delta", "chunk", "assistant_delta"} and isinstance(ev.get("text"), str):
                    chunks.append(ev["text"])
                    continue
                for key in ("reply", "result", "text", "content", "message"):
                    if isinstance(ev.get(key), str) and ev[key].strip():
                        final_text = ev[key].strip()
                        break
            else:
                chunks.append(data_part)
        if final_text:
            return final_text
        if chunks:
            return "".join(chunks).strip()

    parsed = loads_json(stripped, None)
    if isinstance(parsed, dict):
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"].strip()
        for key in ("reply", "result", "text", "content", "message", "output"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return stripped


class OpenAgentConnectorTurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=32_000)
    session_id: str | None = Field(default=None, max_length=180)
    title: str | None = Field(default=None, max_length=240)
    project_name: str | None = Field(default=None, max_length=240)
    namespace: str = Field(default="default", min_length=1, max_length=120)
    reply_mode: Literal["direct", "plan"] = "direct"
    allow_subagent_override: bool = False
    allow_subagent_direct: bool = False
    controls: dict[str, Any] = Field(default_factory=dict)
    workspace_context: ConnectorWorkspaceContextIn | None = None

    @field_validator("session_id")
    @classmethod
    def _validate_optional_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        if not SESSION_ID_RE.fullmatch(normalized):
            raise ValueError("Invalid session_id")
        return normalized


def resolve_authorized_workspace_context(
    db: DbSession,
    actor: Actor,
    workspace_context: ConnectorWorkspaceContextIn | dict[str, Any] | None,
) -> dict[str, str] | None:
    if workspace_context is None:
        return None
    if isinstance(workspace_context, ConnectorWorkspaceContextIn):
        worker_id = workspace_context.worker_id.strip()
        workspace_root = workspace_context.workspace_root.strip()
    elif isinstance(workspace_context, dict):
        worker_id = str(workspace_context.get("worker_id") or "").strip()
        workspace_root = str(workspace_context.get("workspace_root") or "").strip()
    else:
        raise HTTPException(
            status_code=403,
            detail={"code": "RESOURCE_ACCESS_DENIED", "message": "Invalid workspace_context"},
        )
    if not worker_id or not workspace_root:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "RESOURCE_ACCESS_DENIED",
                "message": "worker_id and workspace_root are required for workspace_context",
            },
        )
    try:
        require_worker_access(db, actor, worker_id, "file.read")
        _path_parts(workspace_root)
    except HTTPException as exc:
        if exc.status_code in {400, 403, 404}:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "RESOURCE_ACCESS_DENIED",
                    "message": "Unauthorized workspace_context for worker or workspace_root",
                },
            ) from exc
        raise
    worker = db.scalar(
        select(Worker).where(
            Worker.space_id == actor.space_id,
            Worker.worker_id == worker_id,
        )
    )
    if worker is None or not _worker_allows_workspace_root(worker, workspace_root):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "RESOURCE_ACCESS_DENIED",
                "message": "Workspace root is not authorized on this worker",
            },
        )
    for project_id in _bound_projects(db, str(actor.space_id), worker_id, workspace_root):
        try:
            require_project_access(db, actor, project_id, "file.read")
        except HTTPException as exc:
            if exc.status_code in {403, 404}:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "RESOURCE_ACCESS_DENIED",
                        "message": "Unauthorized project workspace_root",
                    },
                ) from exc
            raise
    return {
        "project_name": _workspace_label(workspace_root),
        "workspace_root": workspace_root,
    }


def _extract_sse_line_delta(raw_line: str) -> tuple[str | None, str | None]:
    line = raw_line.strip()
    if not line.startswith("data:"):
        return None, None
    data_part = line[5:].strip()
    if not data_part or data_part == "[DONE]":
        return None, None
    try:
        ev = loads_json(data_part, None)
    except Exception:
        ev = None
    if isinstance(ev, dict):
        choices = ev.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            delta = choices[0].get("delta") or choices[0].get("message") or {}
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                return delta["content"], None
        ev_type = str(ev.get("type") or "").lower()
        if ev_type in {"delta", "chunk", "assistant_delta"} and isinstance(ev.get("text"), str):
            return ev["text"], None
        for key in ("reply", "result", "text", "content", "message"):
            if isinstance(ev.get(key), str) and ev[key].strip():
                return None, ev[key].strip()
        return None, None
    return data_part, None


def _prepare_connector_http_request(
    connector: dict[str, Any],
    *,
    settings: Settings,
    session_id: str,
    prompt: str,
    history: list[dict[str, str]] | None = None,
    controls: dict[str, Any] | None = None,
    workspace_context: dict[str, str] | None = None,
    stream: bool = False,
) -> tuple[str, str, dict[str, str], dict[str, Any], dict[str, Any]]:
    is_production = settings.environment.strip().lower() == "production"
    allow_local_dev = bool(connector.get("allow_local_dev", False)) and not is_production
    endpoint_url = str(connector.get("endpoint_url") or "").strip()
    transport = str(connector.get("transport") or "openai-chat").strip().lower()

    validated_url, host, port, verified_ips = resolve_and_verify_public_endpoint(
        endpoint_url,
        allow_local_dev=allow_local_dev,
        is_production=is_production,
    )
    parsed = urlsplit(validated_url)
    scheme = parsed.scheme.lower()
    path = parsed.path or "/"
    if transport == "openai-chat" and not path.rstrip("/").endswith("/chat/completions"):
        path = f"{path.rstrip('/')}/chat/completions"

    pinned_ip = verified_ips[0]
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip and not pinned_ip.startswith("[") else pinned_ip
    default_port = 443 if scheme == "https" else 80
    pinned_netloc = f"{ip_host}:{port}" if port != default_port else ip_host
    bracketed_host = f"[{host}]" if ":" in host and not bracketed_host_already(host) else host
    host_header = f"{bracketed_host}:{port}" if port != default_port else bracketed_host
    pinned_target_url = urlunsplit((scheme, pinned_netloc, path, parsed.query, ""))

    headers: dict[str, str] = {
        "Host": host_header,
        "Content-Type": "application/json",
    }
    if transport == "http-sse" or stream:
        headers["Accept"] = "text/event-stream, application/json"

    ciphertext = str(connector.get("api_key_ciphertext") or "").strip()
    if ciphertext:
        api_key = decrypt_secret_value(ciphertext, settings)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

    ctrl = dict(controls) if isinstance(controls, dict) else {}
    chosen_model = (
        str(ctrl.get("model") or "").strip()
        or str(connector.get("default_model") or "").strip()
        or "default"
    )
    prior_messages = [
        {"role": str(item.get("role") or "user"), "content": str(item.get("content") or "")}
        for item in (history or [])
        if str(item.get("content") or "").strip()
    ]
    safe_ws_meta = (
        {
            "project_name": str(workspace_context["project_name"]),
            "workspace_root": str(workspace_context["workspace_root"]),
        }
        if isinstance(workspace_context, dict)
        and workspace_context.get("project_name")
        and workspace_context.get("workspace_root")
        else None
    )

    if transport == "openai-chat":
        system_messages: list[dict[str, str]] = []
        if safe_ws_meta is not None:
            system_messages.append(
                {
                    "role": "system",
                    "content": (
                        "Authorized read-only workspace context: "
                        f"project_name={safe_ws_meta['project_name']}, "
                        f"workspace_root={safe_ws_meta['workspace_root']}"
                    ),
                }
            )
        body: dict[str, Any] = {
            "model": chosen_model,
            "messages": [*system_messages, *prior_messages, {"role": "user", "content": prompt}],
        }
        if stream:
            body["stream"] = True
    elif transport == "http-sse":
        body = {
            "protocol": "aoap.v1",
            "type": "turn.start",
            "action": "resume" if prior_messages else "start",
            "session_id": session_id,
            "model": chosen_model,
            "prompt": prompt,
            "controls": ctrl,
            **({"system_context": {"workspace": safe_ws_meta}} if safe_ws_meta is not None else {}),
        }
    else:
        body = {
            "protocol": "aoap.v1",
            "type": "session.input",
            "session_id": session_id,
            "backend": str(connector.get("backend_id") or ""),
            "model": chosen_model,
            "prompt": prompt,
            **({"system_context": {"workspace": safe_ws_meta}} if safe_ws_meta is not None else {}),
        }

    is_ip_literal_host = False
    try:
        ipaddress.ip_address(host)
        is_ip_literal_host = True
    except ValueError:
        is_ip_literal_host = False
    extensions = {"sni_hostname": host} if scheme == "https" and not is_ip_literal_host else {}
    return transport, pinned_target_url, headers, body, extensions


def bracketed_host_already(host: str) -> bool:
    return host.startswith("[")


def execute_open_agent_connector_turn(
    connector: dict[str, Any],
    *,
    settings: Settings,
    session_id: str,
    prompt: str,
    history: list[dict[str, str]] | None = None,
    controls: dict[str, Any] | None = None,
    workspace_context: dict[str, str] | None = None,
) -> str:
    transport, pinned_target_url, headers, body, extensions = _prepare_connector_http_request(
        connector,
        settings=settings,
        session_id=session_id,
        prompt=prompt,
        history=history,
        controls=controls,
        workspace_context=workspace_context,
        stream=False,
    )
    try:
        with httpx.Client(follow_redirects=False, trust_env=False, timeout=30.0) as client:
            request = client.build_request(
                "POST",
                pinned_target_url,
                headers=headers,
                json=body,
                extensions=extensions,
            )
            response = client.send(request, stream=True)
            try:
                if 300 <= response.status_code < 400:
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "code": "OPEN_AGENT_REDIRECT_BLOCKED",
                            "message": "Open Agent connector redirects are not allowed",
                        },
                    )
                if response.status_code >= 400:
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "code": "OPEN_AGENT_UPSTREAM_ERROR",
                            "message": f"Open Agent connector returned HTTP {response.status_code}",
                        },
                    )
                content_type = response.headers.get("content-type", "")
                raw_buf = bytearray()
                for byte_chunk in response.iter_bytes():
                    if not byte_chunk:
                        continue
                    if len(raw_buf) + len(byte_chunk) > MAX_CONNECTOR_RESPONSE_BYTES:
                        raise HTTPException(
                            status_code=502,
                            detail={
                                "code": "OPEN_AGENT_RESPONSE_TOO_LARGE",
                                "message": "Open Agent connector response exceeded maximum size of 2 MiB",
                            },
                        )
                    raw_buf.extend(byte_chunk)
                raw_text = bytes(raw_buf).decode("utf-8", errors="replace")
            finally:
                response.close()
    except httpx.HTTPError as exc:
        safe_detail = redact_url_for_error(str(exc))[:240]
        raise HTTPException(
            status_code=502,
            detail={
                "code": "OPEN_AGENT_UPSTREAM_UNAVAILABLE",
                "message": f"Open Agent connector request failed: {safe_detail or type(exc).__name__}",
            },
        ) from exc

    reply_text = _parse_connector_response_text(
        transport,
        raw_text,
        content_type,
    )
    return reply_text or ("Webhook delivered" if transport == "webhook" else "Completed.")


def require_open_agent_ingest_actor(request: Request, db: DbSession) -> Actor:
    bearer = _bearer_token(request)
    if not bearer:
        if request.cookies.get(SESSION_COOKIE):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "BEARER_TOKEN_REQUIRED",
                    "message": "Open Agent ingest requires a Space-scoped Bearer PAT or Worker token",
                },
            )
        raise HTTPException(
            status_code=401,
            detail={"code": "AUTH_REQUIRED", "message": "Bearer authentication required"},
        )
    actor = authenticate_actor(request, db)
    if actor is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "AUTH_INVALID", "message": "Invalid or expired Bearer token"},
        )
    if actor.auth_mode == "worker" and actor.worker is not None:
        if not actor.worker.space_id:
            raise HTTPException(
                status_code=409,
                detail={"code": "WORKER_SPACE_REQUIRED", "message": "Worker has no Space binding"},
            )
        if inference_only_worker(actor.worker):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "RESOURCE_ACCESS_DENIED",
                    "message": "This worker only runs model inference",
                },
            )
        return actor
    if actor.auth_mode == "pat" and actor.access_token is not None:
        if not actor.access_token.space_id:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "SPACE_SCOPED_TOKEN_REQUIRED",
                    "message": "Access token must be bound to a Space",
                },
            )
        scopes = loads_json(actor.access_token.scopes_json, [])
        if not isinstance(scopes, list) or (
            "*" not in scopes and "sessions:write" not in scopes
        ):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "TOKEN_SCOPE_INSUFFICIENT",
                    "message": "Access token requires sessions:write or * scope",
                },
            )
        resolved = resolve_actor_space(request, db, actor, required=True)
        return require_space_role(resolved, "operator")
    raise HTTPException(
        status_code=403,
        detail={"code": "BEARER_TOKEN_REQUIRED", "message": "Unsupported authentication mode"},
    )


@router.get("/spec")
def get_open_agent_spec(
    response: Response,
    actor: Actor = Depends(require_min_role("viewer")),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _ = actor
    return {
        "protocol": "aoap",
        "version": "v1",
        "protocol_version": "aoap.v1",
        "supported_transports": [
            "aoap-jsonl",
            "acp",
            "stream-json",
            "http-sse",
            "openai-chat",
            "webhook",
        ],
        "connector_transports": ["openai-chat", "http-sse", "webhook"],
        "manifest_example": {
            "path": "~/.agenthub/adapters/my-agent.json",
            "id": "open:my-agent",
            "display_name": "My Local Agent",
            "protocol": "aoap-jsonl",
            "command": ["my-agent"],
            "start_args": ["run", "--format", "aoap-jsonl", "--workspace", "{workspace_root}"],
            "resume_args": ["resume", "{session_id}", "--workspace", "{workspace_root}"],
            "models": ["default"],
        },
        "stdio_example": {
            "request": {
                "protocol": "aoap.v1",
                "action": "start",
                "session_id": "sess-demo-1",
                "workspace_root": "/workspace/project",
                "prompt": "Summarize recent test failures",
                "controls": {"effort": "medium", "yolo": False},
            },
            "events": [
                {
                    "type": "session",
                    "session_id": "sess-demo-1",
                },
                {
                    "type": "delta",
                    "text": "Investigating test suite...",
                },
                {
                    "type": "result",
                    "reply": "Summarized test failures.",
                },
            ],
        },
        "ingest_example": {
            "method": "POST",
            "path": "/api/open-agents/v1/ingest",
            "headers": {
                "Authorization": "Bearer ahp_<space_pat_with_sessions_write>",
                "Content-Type": "application/json",
            },
            "body": {
                "session_id": "ext-agent-001",
                "backend": "open:my-agent",
                "project_name": "my-service",
                "title": "Nightly triage run",
                "session_role": "primary",
                "status": "ready",
                "activity_summary": "Completed triage",
                "last_message": "All 12 checks passed.",
                "timeline_items": [
                    {
                        "seq": 1,
                        "item_type": "assistant_message",
                        "role": "assistant",
                        "text": "All 12 checks passed.",
                        "status": "completed",
                    }
                ],
            },
        },
    }


@router.get("/connectors")
def list_open_agent_connectors(
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    rows = (
        db.query(SettingEntry)
        .filter(
            SettingEntry.scope_type == "space",
            SettingEntry.scope_id == str(actor.space_id),
            SettingEntry.key.like(f"{CONNECTOR_KEY_PREFIX}%"),
        )
        .order_by(SettingEntry.created_at.asc(), SettingEntry.key.asc())
        .all()
    )
    return {"items": [_connector_out(row) for row in rows]}


@router.post("/connectors")
def upsert_open_agent_connector(
    payload: OpenAgentConnectorIn,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    settings = request.app.state.settings
    is_production = settings.environment.strip().lower() == "production"
    validated_url = validate_connector_endpoint_url(
        payload.endpoint_url,
        allow_local_dev=payload.allow_local_dev,
        is_production=is_production,
    )
    assert payload.backend_id is not None
    derived_slug = re.sub(r"[^a-z0-9._-]+", "-", payload.backend_id.lower()).strip("-")[:64]
    connector_id = payload.connector_id or (
        derived_slug if CONNECTOR_ID_RE.fullmatch(derived_slug) else new_id("oac")
    )
    setting_key = f"{CONNECTOR_KEY_PREFIX}{connector_id}"
    entry = (
        db.query(SettingEntry)
        .filter(
            SettingEntry.scope_type == "space",
            SettingEntry.scope_id == str(actor.space_id),
            SettingEntry.key == setting_key,
        )
        .one_or_none()
    )
    now = utcnow()
    existing_value = loads_json(entry.value_json, {}) if entry is not None else {}
    if not isinstance(existing_value, dict):
        existing_value = {}
    if entry is None:
        entry = SettingEntry(
            scope_type="space",
            scope_id=str(actor.space_id),
            key=setting_key,
            created_at=now,
            updated_at=now,
        )
        db.add(entry)

    api_key_ciphertext = existing_value.get("api_key_ciphertext")
    if payload.api_key is not None:
        cleaned_key = payload.api_key.strip()
        api_key_ciphertext = (
            encrypt_secret_value(cleaned_key, settings) if cleaned_key else None
        )

    created_at_iso = str(existing_value.get("created_at") or now.isoformat())
    stored_payload: dict[str, Any] = {
        "connector_id": connector_id,
        "backend_id": payload.backend_id,
        "display_name": payload.display_name.strip(),
        "transport": payload.transport,
        "endpoint_url": validated_url,
        "default_model": payload.default_model.strip(),
        "enabled": payload.enabled,
        "allow_local_dev": bool(payload.allow_local_dev and not is_production),
        "created_at": created_at_iso,
    }
    if api_key_ciphertext:
        stored_payload["api_key_ciphertext"] = api_key_ciphertext
    entry.value_json = dumps_json(stored_payload)
    entry.updated_at = now
    db.flush()

    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="open_agent_connector",
        source_id=connector_id,
        event_type="open_agent.connector.upsert",
        payload={
            "backend_id": payload.backend_id,
            "transport": payload.transport,
            "enabled": payload.enabled,
        },
    )
    db.commit()
    return {"connector": _connector_out(entry)}


@router.delete("/connectors/{connector_id}")
def delete_open_agent_connector(
    connector_id: str,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    normalized_id = connector_id.strip().lower()
    if not CONNECTOR_ID_RE.fullmatch(normalized_id):
        raise HTTPException(
            status_code=404,
            detail={"code": "OPEN_AGENT_CONNECTOR_NOT_FOUND", "message": "Connector not found"},
        )
    setting_key = f"{CONNECTOR_KEY_PREFIX}{normalized_id}"
    entry = (
        db.query(SettingEntry)
        .filter(
            SettingEntry.scope_type == "space",
            SettingEntry.scope_id == str(actor.space_id),
            SettingEntry.key == setting_key,
        )
        .one_or_none()
    )
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "OPEN_AGENT_CONNECTOR_NOT_FOUND", "message": "Connector not found"},
        )
    db.delete(entry)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="open_agent_connector",
        source_id=normalized_id,
        event_type="open_agent.connector.delete",
    )
    db.commit()
    return {"deleted": True, "connector_id": normalized_id}


def _sse_frame(event_name: str, data: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {dumps_json(jsonable_encoder(data))}\n\n"


@router.post("/connectors/{connector_id}/turns/stream")
def stream_open_agent_connector_turn(
    connector_id: str,
    payload: OpenAgentConnectorTurnIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
) -> StreamingResponse:
    normalized_id = connector_id.strip().lower()
    if not CONNECTOR_ID_RE.fullmatch(normalized_id):
        raise HTTPException(
            status_code=404,
            detail={"code": "OPEN_AGENT_CONNECTOR_NOT_FOUND", "message": "Connector not found"},
        )
    setting_key = f"{CONNECTOR_KEY_PREFIX}{normalized_id}"
    entry = (
        db.query(SettingEntry)
        .filter(
            SettingEntry.scope_type == "space",
            SettingEntry.scope_id == str(actor.space_id),
            SettingEntry.key == setting_key,
        )
        .one_or_none()
    )
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "OPEN_AGENT_CONNECTOR_NOT_FOUND", "message": "Connector not found"},
        )
    connector = loads_json(entry.value_json, {})
    if not isinstance(connector, dict) or not bool(connector.get("enabled", True)):
        raise HTTPException(
            status_code=409,
            detail={"code": "OPEN_AGENT_CONNECTOR_DISABLED", "message": "Connector is disabled"},
        )

    backend_id = str(connector.get("backend_id") or f"open:{normalized_id}").strip().lower()
    raw_prompt = payload.prompt.strip()
    if not raw_prompt:
        raise HTTPException(
            status_code=400,
            detail={"code": "PROMPT_EMPTY", "message": "Prompt cannot be empty"},
        )

    authorized_ws_ctx = resolve_authorized_workspace_context(
        db, actor, payload.workspace_context
    )
    normalized_payload_controls = _normalize_controls(payload.controls, backend=backend_id)
    controls = _controls_for_reply_mode(
        backend_id,
        normalized_payload_controls,
        payload.reply_mode,
    )

    target_sid = payload.session_id or new_id("oas")
    existing_session = db.scalar(
        select(AgentSession).where(
            AgentSession.space_id == actor.space_id,
            AgentSession.session_id == target_sid,
        )
    )
    session_existed = existing_session is not None
    history_msgs: list[dict[str, str]] = []
    explicit_override = bool(payload.allow_subagent_override or payload.allow_subagent_direct)

    if existing_session is not None:
        existing_session = require_session_access(db, actor, target_sid, "session.input")
        if (existing_session.backend or "").strip().lower() != backend_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "SESSION_BACKEND_MISMATCH",
                    "message": "Session backend does not match this Open Agent connector",
                },
            )
        if (existing_session.worker_id or "").strip():
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "SESSION_WORKER_MISMATCH",
                    "message": "Session is bound to a local Worker rather than an Open Connector",
                },
            )
        _reject_unsupported_virtual_session(existing_session, action="session_input")
        if existing_session.session_role == "subagent":
            _assert_subagent_controls_ceiling(payload.controls)
            _assert_subagent_controls_ceiling(normalized_payload_controls)
            if not explicit_override and _active_subagent_bubble_approval(existing_session) is None:
                _reject_subagent_direct_mutation(existing_session, db=db)
        assert_secret_controls_authorized(actor, controls, job_kind="session_input")
    else:
        assert_secret_controls_authorized(actor, controls, job_kind="session_input")
        _member(db, actor, "session.input")
        guard_session_content(db, actor.space_id, target_sid, lock=False)

    settings = request.app.state.settings
    is_production = settings.environment.strip().lower() == "production"
    resolve_and_verify_public_endpoint(
        str(connector.get("endpoint_url") or "").strip(),
        allow_local_dev=bool(connector.get("allow_local_dev", False)) and not is_production,
        is_production=is_production,
    )

    if existing_session is not None:
        if existing_session.session_role == "subagent":
            bubble_approval: dict[str, object] | None = None
            if not explicit_override:
                bubble_approval = _consume_subagent_bubble_approval_turn(existing_session, db=db)
            bubble_write_flag = (
                bool(bubble_approval.get("allow_workspace_write"))
                if bubble_approval is not None and payload.reply_mode != "plan"
                else (False if bubble_approval is not None else None)
            )
            merged_existing_controls = _normalize_controls(
                {**loads_json(existing_session.controls_json, {}), **controls},
                backend=existing_session.backend,
            )
            controls = _clamp_subagent_override_controls(
                db,
                existing_session,
                merged_existing_controls,
                allow_workspace_write=bubble_write_flag,
            )
        history_rows = (
            db.query(AgentTimeline)
            .filter(
                AgentTimeline.space_id == existing_session.space_id,
                AgentTimeline.session_id == existing_session.session_id,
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
        if existing_session.session_role == "subagent" and not explicit_override:
            db.commit()

    turn_prompt = (
        _plan_prompt(raw_prompt, backend_id)
        if payload.reply_mode == "plan"
        else raw_prompt
    )
    transport, pinned_target_url, req_headers, req_body, req_extensions = _prepare_connector_http_request(
        connector,
        settings=settings,
        session_id=target_sid,
        prompt=turn_prompt,
        history=history_msgs,
        controls=controls,
        workspace_context=authorized_ws_ctx,
        stream=True,
    )

    space_id_snapshot = actor.space_id
    actor_id_snapshot = actor.actor_id
    connector_display_name = str(connector.get("display_name") or normalized_id)[:240]
    title_snapshot = (payload.title or "").strip() or raw_prompt[:120]
    project_snapshot = (
        (payload.project_name or "").strip()
        or (authorized_ws_ctx["project_name"] if authorized_ws_ctx else "")
        or connector_display_name
    )
    namespace_snapshot = payload.namespace.strip() or "default"
    reply_mode_snapshot = payload.reply_mode
    session_factory = request.app.state.SessionLocal

    # Release any SQLite transaction/write-lock BEFORE opening the outbound httpx stream.
    db.rollback()

    def _iter_sse():
        chunks: list[str] = []
        final_override_text = ""
        stream_failed = False
        http_client: httpx.Client | None = None
        upstream_response: httpx.Response | None = None
        try:
            http_client = httpx.Client(follow_redirects=False, trust_env=False, timeout=30.0)
            outbound_request = http_client.build_request(
                "POST",
                pinned_target_url,
                headers=req_headers,
                json=req_body,
                extensions=req_extensions,
            )
            upstream_response = http_client.send(outbound_request, stream=True)
            if 300 <= upstream_response.status_code < 400:
                stream_failed = True
                yield _sse_frame(
                    "error",
                    {
                        "code": "OPEN_AGENT_REDIRECT_BLOCKED",
                        "message": "Open Agent connector redirects are not allowed",
                    },
                )
            elif upstream_response.status_code >= 400:
                stream_failed = True
                yield _sse_frame(
                    "error",
                    {
                        "code": "OPEN_AGENT_UPSTREAM_ERROR",
                        "message": f"Open Agent connector returned HTTP {upstream_response.status_code}",
                    },
                )
            else:
                content_type = upstream_response.headers.get("content-type", "")
                is_sse_upstream = "text/event-stream" in content_type.lower()
                total_upstream_bytes = 0
                if is_sse_upstream:
                    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    line_buf = ""
                    emitted_bytes = 0
                    for byte_chunk in upstream_response.iter_bytes():
                        if not byte_chunk:
                            continue
                        total_upstream_bytes += len(byte_chunk)
                        if total_upstream_bytes > MAX_CONNECTOR_RESPONSE_BYTES:
                            stream_failed = True
                            yield _sse_frame(
                                "error",
                                {
                                    "code": "OPEN_AGENT_RESPONSE_TOO_LARGE",
                                    "message": "Open Agent connector response exceeded maximum size of 2 MiB",
                                },
                            )
                            break
                        line_buf += decoder.decode(byte_chunk, final=False)
                        while "\n" in line_buf:
                            raw_line, line_buf = line_buf.split("\n", 1)
                            piece, final_candidate = _extract_sse_line_delta(raw_line)
                            if piece:
                                emitted_bytes += len(piece.encode("utf-8", errors="replace"))
                                if emitted_bytes > MAX_CONNECTOR_RESPONSE_BYTES:
                                    stream_failed = True
                                    yield _sse_frame(
                                        "error",
                                        {
                                            "code": "OPEN_AGENT_RESPONSE_TOO_LARGE",
                                            "message": "Open Agent connector response exceeded maximum size of 2 MiB",
                                        },
                                    )
                                    break
                                chunks.append(piece)
                                yield _sse_frame("delta", {"text": piece})
                            elif final_candidate:
                                final_override_text = final_candidate
                        if stream_failed:
                            break
                    if not stream_failed:
                        line_buf += decoder.decode(b"", final=True)
                        if line_buf.strip():
                            piece, final_candidate = _extract_sse_line_delta(line_buf)
                            if piece:
                                chunks.append(piece)
                                yield _sse_frame("delta", {"text": piece})
                            elif final_candidate:
                                final_override_text = final_candidate
                        if not chunks and final_override_text:
                            if len(final_override_text.encode("utf-8", errors="replace")) > MAX_CONNECTOR_RESPONSE_BYTES:
                                stream_failed = True
                                yield _sse_frame(
                                    "error",
                                    {
                                        "code": "OPEN_AGENT_RESPONSE_TOO_LARGE",
                                        "message": "Open Agent connector response exceeded maximum size of 2 MiB",
                                    },
                                )
                            else:
                                chunks.append(final_override_text)
                                yield _sse_frame("delta", {"text": final_override_text})
                else:
                    raw_buf = bytearray()
                    for byte_chunk in upstream_response.iter_bytes():
                        if not byte_chunk:
                            continue
                        if len(raw_buf) + len(byte_chunk) > MAX_CONNECTOR_RESPONSE_BYTES:
                            stream_failed = True
                            yield _sse_frame(
                                "error",
                                {
                                    "code": "OPEN_AGENT_RESPONSE_TOO_LARGE",
                                    "message": "Open Agent connector response exceeded maximum size of 2 MiB",
                                },
                            )
                            break
                        raw_buf.extend(byte_chunk)
                    if not stream_failed:
                        raw_text = bytes(raw_buf).decode("utf-8", errors="replace")
                        parsed_reply = _parse_connector_response_text(transport, raw_text, content_type)
                        effective = parsed_reply or ("Webhook delivered" if transport == "webhook" else "Completed.")
                        chunks.append(effective)
                        yield _sse_frame("delta", {"text": effective})
        except httpx.HTTPError as exc:
            stream_failed = True
            safe_detail = redact_url_for_error(str(exc))[:240]
            yield _sse_frame(
                "error",
                {
                    "code": "OPEN_AGENT_UPSTREAM_STREAM_ERROR",
                    "message": f"Open Agent stream interrupted: {safe_detail or type(exc).__name__}",
                },
            )
        finally:
            if upstream_response is not None:
                upstream_response.close()
            if http_client is not None:
                http_client.close()

        if stream_failed:
            return

        completed_text = "".join(chunks).strip() or final_override_text or (
            "Webhook delivered" if transport == "webhook" else "Completed."
        )

        try:
            with session_factory() as write_db:
                live_actor = load_delegated_actor(write_db, str(space_id_snapshot), actor_id_snapshot)
                now = utcnow()
                if session_existed:
                    session_row = require_session_access(write_db, live_actor, target_sid, "session.input")
                    if (session_row.backend or "").strip().lower() != backend_id:
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "code": "SESSION_BACKEND_MISMATCH",
                                "message": "Session backend does not match this Open Agent connector",
                            },
                        )
                    if (session_row.worker_id or "").strip():
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "code": "SESSION_WORKER_MISMATCH",
                                "message": "Session is bound to a local Worker rather than an Open Connector",
                            },
                        )
                else:
                    _member(write_db, live_actor, "session.input")
                    guard_session_content(write_db, space_id_snapshot, target_sid, lock=True)
                    session_in = SessionCreateIn(
                        session_id=target_sid,
                        backend=backend_id,
                        worker_id="",
                        workspace_root="",
                        project_name=project_snapshot,
                        namespace=namespace_snapshot,
                        mode="open_ingest",
                        runtime_session_ref=f"{backend_id}/{target_sid}"[:240],
                        status="ready",
                        session_role="primary",
                        title=title_snapshot,
                        display_title=title_snapshot,
                        heuristic_title=title_snapshot,
                        activity_summary=completed_text[:400],
                        last_message=completed_text,
                        last_activity_at=now,
                        last_role="assistant",
                        controls=controls,
                        metadata={
                            "source": "aoap.connector.v1",
                            "connector_id": normalized_id,
                            **({"workspace_context": authorized_ws_ctx} if authorized_ws_ctx else {}),
                        },
                    )
                    session_row = upsert_session(write_db, session_in, space_id=space_id_snapshot)

                job = Job(
                    space_id=space_id_snapshot,
                    kind="session_input" if session_existed else "session_start",
                    target_session_id=session_row.session_id,
                    worker_id="open-connector",
                    backend=session_row.backend,
                    workspace_root="",
                    namespace=session_row.namespace,
                    status="succeeded",
                    claimed_at=now,
                    completed_at=now,
                    created_by=actor_id_snapshot,
                )
                set_job_bodies(
                    write_db,
                    job,
                    payload_json=dumps_json(
                        {
                            "prompt": turn_prompt,
                            "raw_prompt": raw_prompt,
                            "reply_mode": reply_mode_snapshot,
                            "controls": controls,
                            **({"workspace_context": authorized_ws_ctx} if authorized_ws_ctx else {}),
                        }
                    ),
                    result_text=completed_text,
                )
                write_db.add(job)
                write_db.flush()

                saved_timeline = upsert_timeline_items(
                    write_db,
                    session_row.session_id,
                    [
                        {
                            "item_type": "user_message",
                            "role": "user",
                            "text": raw_prompt,
                            "status": "completed",
                            "payload": {
                                "source": "open_connector_stream",
                                "job_id": job.job_id,
                                "reply_mode": reply_mode_snapshot,
                            },
                        },
                        {
                            "item_type": "assistant_message",
                            "role": "assistant",
                            "text": completed_text,
                            "status": "completed",
                            "payload": {
                                "source": "open_connector_stream",
                                "connector_id": normalized_id,
                                "job_id": job.job_id,
                            },
                        },
                    ],
                    space_id=space_id_snapshot,
                )
                set_session_status(session_row, "ready", source="job", at=now)
                session_row.last_message = completed_text
                session_row.last_role = "assistant"
                session_row.activity_summary = completed_text[:400]
                session_row.last_activity_at = now
                session_row.updated_at = now
                sync_session_from_timeline(write_db, session_row)

                write_event(
                    write_db,
                    space_id=space_id_snapshot,
                    actor_type="user",
                    actor_id=actor_id_snapshot,
                    source_type="session",
                    source_id=session_row.session_id,
                    event_type="open_agent.connector.turn_stream",
                    payload={
                        "connector_id": normalized_id,
                        "backend": session_row.backend,
                        "job_id": job.job_id,
                    },
                )
                write_db.commit()
                assistant_item = saved_timeline[-1] if saved_timeline else None
                done_payload: dict[str, Any] = {
                    "connector_id": normalized_id,
                    "session_id": session_row.session_id,
                    "job_id": job.job_id,
                    "text": completed_text,
                    "session": session_out(session_row),
                }
                if assistant_item is not None:
                    done_payload["timeline_item"] = timeline_item_out(assistant_item)
        except HTTPException as exc:
            detail = exc.detail
            if isinstance(detail, dict):
                err_code = str(detail.get("code") or f"HTTP_{exc.status_code}")
                err_msg = str(detail.get("message") or "Session persistence rejected")
            else:
                err_code = f"HTTP_{exc.status_code}"
                err_msg = str(detail or "Session persistence rejected")
            yield _sse_frame("error", {"code": err_code, "message": err_msg})
            return

        yield _sse_frame("done", done_payload)

    from starlette.concurrency import iterate_in_threadpool

    sync_gen = _iter_sse()

    def _safe_close_sync_gen() -> None:
        try:
            sync_gen.close()
        except ValueError:
            # Threadpool worker is still returning from next(sync_gen); GC/thread exit will finalize.
            pass

    async def _aiter_sse():
        try:
            async for frame in iterate_in_threadpool(sync_gen):
                yield frame
        finally:
            _safe_close_sync_gen()

    class _DeterministicStreamingResponse(StreamingResponse):
        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                _safe_close_sync_gen()

    return _DeterministicStreamingResponse(
        _aiter_sse(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


def _assert_no_parent_cycle(
    db: DbSession,
    space_id: str | None,
    session_id: str,
    candidate_parent_id: str,
) -> None:
    visited: set[str] = {session_id}
    current = candidate_parent_id.strip()
    depth = 0
    while current:
        if current in visited or depth >= 8:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "SUBAGENT_REPARENT_FORBIDDEN",
                    "message": "Subagent hierarchy cycle or depth limit exceeded",
                },
            )
        visited.add(current)
        depth += 1
        row = db.scalar(
            select(AgentSession).where(
                AgentSession.space_id == space_id,
                AgentSession.session_id == current,
            )
        )
        if row is None:
            break
        current = (row.parent_session_id or "").strip()


@router.post("/ingest")
def ingest_open_agent_session(
    payload: OpenAgentIngestIn,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_open_agent_ingest_actor),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if payload.status not in SESSION_STATES:
        raise HTTPException(
            status_code=400,
            detail={"code": "SESSION_STATUS_INVALID", "message": "Invalid session status"},
        )
    cleaned_parent_id = (payload.parent_session_id or "").strip() or None
    if cleaned_parent_id and cleaned_parent_id == payload.session_id:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "SESSION_PARENT_SELF",
                "message": "parent_session_id cannot equal session_id",
            },
        )

    existing = db.scalar(
        select(AgentSession).where(
            AgentSession.space_id == actor.space_id,
            AgentSession.session_id == payload.session_id,
        )
    )
    guard_session_content(db, actor.space_id, payload.session_id, lock=True)
    if cleaned_parent_id:
        guard_session_content(db, actor.space_id, cleaned_parent_id, lock=False)
        _assert_no_parent_cycle(db, actor.space_id, payload.session_id, cleaned_parent_id)

    requested_worker_id = (payload.worker_id or "").strip()
    workspace_root = payload.workspace_root.strip()
    if actor.actor_type == "worker":
        assert actor.worker is not None
        if requested_worker_id and requested_worker_id != actor.worker.worker_id:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "WORKER_ID_MISMATCH",
                    "message": "Worker token is bound to another worker",
                },
            )
        bound_worker_id = actor.worker.worker_id
        if not workspace_root:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "WORKSPACE_ROOT_REQUIRED",
                    "message": "workspace_root is required for worker ingest",
                },
            )
        _path_parts(workspace_root)
        if not _worker_allows_workspace_root(actor.worker, workspace_root):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "RESOURCE_ACCESS_DENIED",
                    "message": "Workspace root is not registered for this worker",
                },
            )
    else:
        bound_worker_id = requested_worker_id
        if bound_worker_id:
            if not workspace_root:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "WORKSPACE_ROOT_REQUIRED",
                        "message": "workspace_root is required when worker_id is specified",
                    },
                )
            require_worker_access(
                db,
                actor,
                bound_worker_id,
                "session.control",
                workspace_root,
            )
        if cleaned_parent_id:
            parent_row = db.scalar(
                select(AgentSession).where(
                    AgentSession.space_id == actor.space_id,
                    AgentSession.session_id == cleaned_parent_id,
                )
            )
            if parent_row is not None:
                require_session_access(db, actor, cleaned_parent_id, "session.control")

    incoming_ns = payload.namespace.strip() or "default"
    if existing is not None:
        if actor.actor_type != "worker":
            require_session_access(db, actor, existing.session_id, "session.control")
        existing_controls = _normalize_controls(
            loads_json(existing.controls_json, {}),
            backend=existing.backend,
        )
        if has_secret_controls(existing_controls) and actor.space_role not in {"admin", "owner"}:
            existing_ns = (existing.namespace or "default").strip() or "default"
            existing_root = (existing.workspace_root or "").strip()
            same_root = (
                _path_parts(workspace_root) == _path_parts(existing_root)
                if workspace_root and existing_root
                else workspace_root == existing_root
            )
            if (
                bound_worker_id != (existing.worker_id or "")
                or payload.backend.strip().lower() != (existing.backend or "").strip().lower()
                or not same_root
                or incoming_ns != existing_ns
            ):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "message": "Admin role required to retarget or rescope a session with secret references",
                        "code": "SECRET_ADMIN_REQUIRED",
                    },
                )
        if (
            existing.parent_session_id
            and cleaned_parent_id is not None
            and cleaned_parent_id != existing.parent_session_id
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "SUBAGENT_REPARENT_FORBIDDEN",
                    "message": "Cannot change parent_session_id of an existing session",
                },
            )

    mode = "handoff_required" if bound_worker_id else "open_ingest"
    project_name = payload.project_name.strip() or (
        _workspace_label(workspace_root) if workspace_root else "open-agent"
    )
    now = utcnow()
    session_in = SessionCreateIn(
        session_id=payload.session_id,
        backend=payload.backend,
        worker_id=bound_worker_id,
        workspace_root=workspace_root,
        project_name=project_name,
        namespace=incoming_ns,
        mode=mode,
        runtime_session_ref=(
            existing.runtime_session_ref
            if existing is not None and (existing.runtime_session_ref or "").strip()
            else f"{payload.backend}/{payload.session_id}"[:240]
        ),
        status=payload.status,
        session_role=payload.session_role,
        parent_session_id=cleaned_parent_id,
        subagent_role=(payload.subagent_role or "").strip() or None,
        title=payload.title.strip(),
        display_title=payload.title.strip(),
        heuristic_title=payload.title.strip(),
        activity_summary=payload.activity_summary.strip(),
        last_message=payload.last_message.strip(),
        last_activity_at=now,
        last_role="assistant" if payload.last_message.strip() else "",
        metadata={"source": "aoap.v1"},
    )
    session = upsert_session(
        db,
        session_in,
        space_id=actor.space_id,
        sanitize_subagent_privileges=True,
    )
    saved_items = []
    if payload.timeline_items:
        saved_items = upsert_timeline_items(
            db,
            session.session_id,
            payload.timeline_items,
            replace=False,
            space_id=actor.space_id,
        )
        sync_session_from_timeline(db, session)
    session.updated_at = utcnow()

    write_event(
        db,
        space_id=actor.space_id,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        source_type="session",
        source_id=session.session_id,
        event_type="open_agent.ingest",
        payload={
            "backend": payload.backend,
            "session_role": session.session_role,
            "mode": session.mode,
            "timeline_count": len(saved_items),
        },
    )
    db.commit()
    return {
        "session": session_out(session),
        "items": [timeline_item_out(item) for item in saved_items],
    }
