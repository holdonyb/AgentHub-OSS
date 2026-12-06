"""Native Remote Assistance control plane, step-up auth, and zero-persistence WSS relay."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import PurePosixPath, PureWindowsPath
import threading
import time
import re
from typing import Annotated, Any, Literal
from urllib.parse import unquote
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.core.audit import write_event
from app.core.deps import (
    ROLE_RANK,
    Actor,
    DbSession,
    _bearer_token,
    _require_csrf,
    authenticate_actor,
    require_worker,
)
from app.core.json import loads_json
from app.core.resource_access import (
    inference_only_worker,
    require_session_access,
    require_worker_access,
    visible_worker_ids,
)
from app.core.security import (
    constant_time_equal,
    dummy_verify_password,
    generate_token,
    hash_token,
    verify_password,
)
from app.core.spaces import resolve_actor_space
from app.models import (
    AgentSession,
    RemoteAssistSession,
    RemoteAssistTicket,
    Space,
    SpaceMembership,
    User,
    Worker,
    WorkerGrant,
    utcnow,
)

router = APIRouter(tags=["remote-assist"])

STEP_UP_TTL = timedelta(minutes=15)
CONSENT_TIMEOUT = timedelta(seconds=120)
WS_TICKET_TTL = timedelta(seconds=30)
MAX_CONCURRENT_SESSIONS_PER_WORKER = 2
MAX_CLIENTS_PER_ROOM = 4
MAX_WORKER_BINARY_BYTES = 4 * 1024 * 1024
MAX_WORKER_TEXT_BYTES = 96 * 1024
MAX_CLIENT_TEXT_BYTES = 96_000
MAX_CLIENT_CONTROL_BYTES = 8_192
MAX_FILE_DROP_BYTES = 50 * 1024 * 1024
FILE_DROP_CHUNK_BYTES = 256 * 1024
DEFAULT_FILE_DROP_TIMEOUT_SECONDS = 30.0
WATCHDOG_INTERVAL_SECONDS = 0.35

AHRF_MAGIC = b"AHRF"
VALID_QUALITY_MODES = frozenset({"auto", "sharp", "smooth"})
WINDOWS_RESERVED_DEVICE_NAMES = frozenset({
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{idx}" for idx in range(10)),
    *(f"LPT{idx}" for idx in range(10)),
})


def sanitize_remote_drop_filename(raw_name: str | None) -> str:
    """Strictly validate and normalize a remote file-drop basename."""
    if not isinstance(raw_name, str) or not raw_name:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_NAME", "message": "File name is required"},
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_NAME", "message": "File name contains control characters"},
        )
    if raw_name.endswith((".", " ")):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_NAME", "message": "File name cannot end with a dot or space"},
        )
    name = raw_name.strip()
    if not name or len(name) > 200 or name in {".", ".."}:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_NAME", "message": "Invalid file name"},
        )
    if any(ch in name for ch in ("/", "\\", ":", "<", ">", '"', "|", "?", "*")):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_NAME", "message": "File name contains forbidden path or stream characters"},
        )
    if PurePosixPath(name).name != name or PureWindowsPath(name).name != name:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_NAME", "message": "Only a single basename is permitted"},
        )
    stem = name.split(".", 1)[0].strip().upper()
    if not stem or stem in WINDOWS_RESERVED_DEVICE_NAMES:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_NAME", "message": "Reserved system device names are forbidden"},
        )
    return name

WORKER_ALLOWED_TEXT_TYPES = frozenset({
    "hello",
    "desktop_changed",
    "clipboard_data",
    "error",
    "pong",
    "webrtc_offer",
    "webrtc_answer",
    "webrtc_ice",
})

CLIENT_ALWAYS_ALLOWED_TYPES = frozenset({
    "ack",
    "request_keyframe",
    "select_monitor",
    "set_quality",
    "ping",
    "webrtc_offer",
    "webrtc_answer",
    "webrtc_ice",
})

CLIENT_CONTROLLER_ONLY_TYPES = frozenset({
    "mouse_move",
    "mouse_button",
    "mouse_wheel",
    "key_event",
    "key_combo",
    "text_input",
})

CLIENT_CLIPBOARD_TYPES = frozenset({
    "clipboard_set",
    "clipboard_get",
})


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _enqueue_dict_nowait(queue: asyncio.Queue[dict[str, Any] | None], payload: dict[str, Any]) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(payload)
    except asyncio.QueueFull:
        pass


def _enqueue_frame_nowait(
    queue: asyncio.Queue[tuple[str, bytes | str] | None],
    item: tuple[str, bytes | str],
) -> None:
    if queue.full():
        kind, _ = item
        if kind == "bytes":
            raw_deque = getattr(queue, "_queue", None)
            if raw_deque is not None:
                for idx, existing in enumerate(raw_deque):
                    if existing is not None and existing[0] == "bytes":
                        del raw_deque[idx]
                        break
                else:
                    return
            else:
                return
        else:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass


@dataclass(eq=False)
class _StandbyConn:
    conn_id: str
    space_id: str
    worker_id: str
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[dict[str, Any] | None]
    stop_event: asyncio.Event


@dataclass(eq=False)
class _RoomParticipant:
    conn_id: str
    role: Literal["worker", "client"]
    actor_id: str
    actor_email: str
    client_mode: Literal["controller", "viewer"]
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[tuple[str, bytes | str] | None]
    stop_event: asyncio.Event
    grant_id: str | None = None
    grant_version: int | None = None
    close_code: int = 1000

    def send_frame(self, kind: Literal["bytes", "text"], payload: bytes | str) -> None:
        item = (kind, payload)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            _enqueue_frame_nowait(self.queue, item)
        else:
            self.loop.call_soon_threadsafe(_enqueue_frame_nowait, self.queue, item)

    def signal_close(self, code: int) -> None:
        self.close_code = code
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.stop_event.set()
        else:
            self.loop.call_soon_threadsafe(self.stop_event.set)


@dataclass
class _RelayRoom:
    assist_session_id: str
    space_id: str
    worker_id: str
    session_mode: str
    clipboard_enabled: bool
    is_secure_desktop: bool = False
    worker: _RoomParticipant | None = None
    clients: set[_RoomParticipant] = field(default_factory=set)
    last_hello_json: str | None = None
    last_watchdog_monotonic: float = 0.0
    closed: bool = False
    close_code: int = 1000


class RemoteAssistHub:
    """In-memory zero-persistence paired WebSocket relay and standby wake hub."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rooms: dict[str, _RelayRoom] = {}
        self._standby: dict[tuple[str, str], set[_StandbyConn]] = {}
        self._requested_ttl_minutes: dict[str, int] = {}
        self._pending_file_drops: dict[
            str,
            tuple[str, str, str, asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]],
        ] = {}
        self.file_drop_timeout_seconds: float = DEFAULT_FILE_DROP_TIMEOUT_SECONDS

    def remember_requested_ttl(self, assist_session_id: str, ttl_minutes: int) -> None:
        with self._lock:
            self._requested_ttl_minutes[assist_session_id] = ttl_minutes

    def pop_requested_ttl(self, assist_session_id: str, default: int = 30) -> int:
        with self._lock:
            return self._requested_ttl_minutes.pop(assist_session_id, default)

    def is_worker_connected(self, assist_session_id: str) -> bool:
        with self._lock:
            room = self._rooms.get(assist_session_id)
            return bool(room is not None and room.worker is not None and not room.closed)

    def is_worker_standby_connected(self, space_id: str, worker_id: str) -> bool:
        with self._lock:
            return bool(self._standby.get((space_id, worker_id)))

    def register_standby(self, space_id: str, worker_id: str) -> _StandbyConn:
        loop = asyncio.get_running_loop()
        conn = _StandbyConn(
            conn_id=uuid4().hex,
            space_id=space_id,
            worker_id=worker_id,
            loop=loop,
            queue=asyncio.Queue(maxsize=128),
            stop_event=asyncio.Event(),
        )
        with self._lock:
            self._standby.setdefault((space_id, worker_id), set()).add(conn)
        return conn

    def unregister_standby(self, conn: _StandbyConn) -> None:
        with self._lock:
            key = (conn.space_id, conn.worker_id)
            conns = self._standby.get(key)
            if conns is not None:
                conns.discard(conn)
                if not conns:
                    self._standby.pop(key, None)

    def push_worker_standby(self, space_id: str, worker_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            conns = list(self._standby.get((space_id, worker_id), ()))
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for conn in conns:
            if running is conn.loop:
                _enqueue_dict_nowait(conn.queue, payload)
            else:
                conn.loop.call_soon_threadsafe(_enqueue_dict_nowait, conn.queue, payload)

    def attach_participant(
        self,
        *,
        assist_session_id: str,
        space_id: str,
        worker_id: str,
        session_mode: str,
        clipboard_enabled: bool,
        role: Literal["worker", "client"],
        actor_id: str,
        actor_email: str,
        client_mode: Literal["controller", "viewer"],
        grant_id: str | None = None,
        grant_version: int | None = None,
    ) -> tuple[_RelayRoom, _RoomParticipant] | None:
        loop = asyncio.get_running_loop()
        participant = _RoomParticipant(
            conn_id=uuid4().hex,
            role=role,
            actor_id=actor_id,
            actor_email=actor_email,
            client_mode=client_mode,
            loop=loop,
            queue=asyncio.Queue(maxsize=128),
            stop_event=asyncio.Event(),
            grant_id=grant_id,
            grant_version=grant_version,
        )
        evicted: list[_RoomParticipant] = []
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is None or room.closed:
                room = _RelayRoom(
                    assist_session_id=assist_session_id,
                    space_id=space_id,
                    worker_id=worker_id,
                    session_mode=session_mode,
                    clipboard_enabled=clipboard_enabled,
                )
                self._rooms[assist_session_id] = room
            else:
                room.session_mode = session_mode
                room.clipboard_enabled = clipboard_enabled

            cached_hello: str | None = None
            active_worker: _RoomParticipant | None = None
            if role == "worker":
                if room.worker is not None:
                    evicted.append(room.worker)
                room.worker = participant
            else:
                if client_mode == "controller":
                    for existing in list(room.clients):
                        if existing.client_mode == "controller":
                            room.clients.discard(existing)
                            evicted.append(existing)
                if len(room.clients) >= MAX_CLIENTS_PER_ROOM:
                    return None
                room.clients.add(participant)
                cached_hello = room.last_hello_json
                active_worker = room.worker

        for old in evicted:
            old.signal_close(4001)
        if role == "client":
            if cached_hello:
                participant.send_frame("text", cached_hello)
            if active_worker is not None:
                active_worker.send_frame("text", '{"type":"request_keyframe"}')
        return room, participant

    def remember_worker_hello(self, assist_session_id: str, hello_json: str) -> None:
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is not None and not room.closed:
                room.last_hello_json = hello_json

    def detach_participant(self, assist_session_id: str, participant: _RoomParticipant) -> None:
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is None:
                return
            if participant.role == "worker":
                if room.worker is participant:
                    room.worker = None
            else:
                room.clients.discard(participant)
            if room.worker is None and not room.clients:
                self._rooms.pop(assist_session_id, None)

    def update_room_policy(
        self,
        assist_session_id: str,
        *,
        clipboard_enabled: bool,
        session_mode: str | None = None,
    ) -> None:
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is not None:
                room.clipboard_enabled = clipboard_enabled
                if session_mode is not None:
                    room.session_mode = session_mode

    def set_room_secure_desktop(self, assist_session_id: str, is_secure: bool) -> None:
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is not None and not room.closed:
                room.is_secure_desktop = bool(is_secure)

    def is_room_secure_desktop(self, assist_session_id: str) -> bool:
        with self._lock:
            room = self._rooms.get(assist_session_id)
            return bool(room is not None and not room.closed and room.is_secure_desktop)

    def pick_file_drop_target(
        self,
        space_id: str,
        worker_id: str,
        assist_session_id: str = "",
    ) -> tuple[Literal["standby"], _StandbyConn] | None:
        _ = assist_session_id
        with self._lock:
            standby_group = self._standby.get((space_id, worker_id))
            if standby_group:
                for conn in standby_group:
                    if not conn.stop_event.is_set():
                        return ("standby", conn)
            return None

    async def send_file_drop_message(
        self,
        target_kind: Literal["standby", "room"],
        target: _StandbyConn | _RoomParticipant,
        payload: dict[str, Any],
    ) -> None:
        running = asyncio.get_running_loop()
        if target_kind == "standby":
            assert isinstance(target, _StandbyConn)
            if running is target.loop:
                await asyncio.wait_for(target.queue.put(payload), timeout=10.0)
            else:
                fut = asyncio.run_coroutine_threadsafe(target.queue.put(payload), target.loop)
                await asyncio.wait_for(asyncio.wrap_future(fut), timeout=10.0)
            return

        assert isinstance(target, _RoomParticipant)
        serialized = ("text", json.dumps(payload, ensure_ascii=False))
        if running is target.loop:
            await asyncio.wait_for(target.queue.put(serialized), timeout=10.0)
        else:
            fut2 = asyncio.run_coroutine_threadsafe(target.queue.put(serialized), target.loop)
            await asyncio.wait_for(asyncio.wrap_future(fut2), timeout=10.0)

    def register_file_drop(
        self,
        transfer_id: str,
        space_id: str,
        worker_id: str,
        assist_session_id: str,
    ) -> asyncio.Future[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        with self._lock:
            self._pending_file_drops[transfer_id] = (space_id, worker_id, assist_session_id, loop, fut)
        return fut

    def pop_file_drop(self, transfer_id: str) -> None:
        with self._lock:
            self._pending_file_drops.pop(transfer_id, None)

    def resolve_file_drop(
        self,
        *,
        space_id: str | None = None,
        worker_id: str | None = None,
        assist_session_id: str | None = None,
        payload: dict[str, Any],
    ) -> None:
        transfer_id = str(payload.get("transfer_id") or "").strip()
        if not transfer_id:
            return
        with self._lock:
            entry = self._pending_file_drops.get(transfer_id)
            if entry is None:
                return
            exp_space, exp_worker, exp_sid, loop, fut = entry
            if space_id is not None and exp_space != space_id:
                return
            if worker_id is not None and exp_worker != worker_id:
                return
            if assist_session_id is not None and exp_sid != assist_session_id:
                return
            self._pending_file_drops.pop(transfer_id, None)

        def _complete() -> None:
            if not fut.done():
                fut.set_result(payload)

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _complete()
        else:
            try:
                loop.call_soon_threadsafe(_complete)
            except RuntimeError:
                pass

    def list_viewer_participants(self, assist_session_id: str) -> list[_RoomParticipant]:
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is None or room.closed:
                return []
            return [c for c in room.clients if c.client_mode == "viewer"]

    def evict_participant(
        self,
        assist_session_id: str,
        participant: _RoomParticipant,
        *,
        code: int = 4403,
    ) -> None:
        removed = False
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is not None and participant in room.clients:
                room.clients.discard(participant)
                removed = True
        if removed:
            participant.signal_close(code)

    def should_run_watchdog(self, assist_session_id: str, interval: float = WATCHDOG_INTERVAL_SECONDS) -> bool:
        now = time.monotonic()
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is None or room.closed:
                return False
            if now - room.last_watchdog_monotonic < interval:
                return False
            room.last_watchdog_monotonic = now
            return True

    def terminate_session(self, assist_session_id: str, *, code: int = 4000) -> None:
        targets: list[_RoomParticipant] = []
        with self._lock:
            self._requested_ttl_minutes.pop(assist_session_id, None)
            room = self._rooms.pop(assist_session_id, None)
            if room is None:
                return
            room.closed = True
            room.close_code = code
            if room.worker is not None:
                targets.append(room.worker)
                room.worker = None
            targets.extend(room.clients)
            room.clients.clear()
        for participant in targets:
            participant.signal_close(code)

    def snapshot_room_targets(
        self,
        assist_session_id: str,
    ) -> tuple[_RoomParticipant | None, list[_RoomParticipant], bool, str, bool] | None:
        with self._lock:
            room = self._rooms.get(assist_session_id)
            if room is None or room.closed:
                return None
            return (
                room.worker,
                list(room.clients),
                room.clipboard_enabled,
                room.session_mode,
                room.is_secure_desktop,
            )

    def shutdown(self) -> None:
        with self._lock:
            session_ids = list(self._rooms.keys())
            standby_conns = [conn for group in self._standby.values() for conn in group]
            pending_drops = list(self._pending_file_drops.values())
            self._standby.clear()
            self._requested_ttl_minutes.clear()
            self._pending_file_drops.clear()
        for sid in session_ids:
            self.terminate_session(sid, code=1001)
        for _sp, _wk, _sid, drop_loop, drop_fut in pending_drops:
            try:
                drop_loop.call_soon_threadsafe(drop_fut.cancel)
            except RuntimeError:
                pass
        for conn in standby_conns:
            try:
                conn.loop.call_soon_threadsafe(conn.stop_event.set)
            except RuntimeError:
                pass


def get_remote_assist_hub(app: Any) -> RemoteAssistHub:
    state = getattr(app, "state", None)
    if state is None:
        return RemoteAssistHub()
    hub = getattr(state, "remote_assist_hub", None)
    if hub is None:
        hub = RemoteAssistHub()
        setattr(state, "remote_assist_hub", hub)
    return hub


def _reject_non_human_session() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            "code": "REMOTE_ASSIST_HUMAN_SESSION_REQUIRED",
            "message": "Remote assistance requires an interactive human browser/desktop session",
        },
    )


def require_human_cookie_actor(request: Request, db: DbSession) -> Actor:
    if _bearer_token(request):
        raise _reject_non_human_session()
    actor = authenticate_actor(request, db)
    if actor is None:
        raise HTTPException(
            status_code=401,
            detail={"message": "Authentication required", "code": "AUTH_REQUIRED"},
        )
    if (
        actor.actor_type != "user"
        or actor.auth_method != "cookie"
        or actor.user is None
        or actor.session_token is None
    ):
        raise _reject_non_human_session()
    _require_csrf(request, actor)
    resolved = resolve_actor_space(request, db, actor, required=True)
    if (
        resolved.actor_type != "user"
        or resolved.auth_method != "cookie"
        or resolved.session_token is None
    ):
        raise _reject_non_human_session()
    return resolved


HumanCookieActor = Annotated[Actor, Depends(require_human_cookie_actor)]


def _step_up_status(
    session_token: Any,
    now: datetime | None = None,
) -> tuple[bool, datetime | None, datetime | None]:
    current = now or utcnow()
    verified_at = getattr(session_token, "step_up_verified_at", None) if session_token is not None else None
    if verified_at is None:
        return False, None, None
    expires_at = verified_at + STEP_UP_TTL
    if expires_at <= current:
        return False, None, None
    return True, verified_at, expires_at


def _effective_session_state_fields(
    session: RemoteAssistSession,
    *,
    now: datetime | None = None,
) -> tuple[str, str, datetime | None]:
    current = now or utcnow()
    if session.state in {"active", "pending_consent"}:
        consent_cutoff = current - CONSENT_TIMEOUT
        consent_timed_out = session.state == "pending_consent" and session.created_at <= consent_cutoff
        if session.expires_at <= current or consent_timed_out:
            effective_reason = "consent_timeout" if consent_timed_out else "expired"
            effective_stopped_at = session.stopped_at or (
                session.created_at + CONSENT_TIMEOUT if consent_timed_out else session.expires_at
            )
            return "expired", effective_reason, effective_stopped_at
    return session.state, session.stop_reason, session.stopped_at


def expire_stale_remote_assist_sessions(
    db: Session,
    *,
    space_id: str | None = None,
    worker_id: str | None = None,
    hub: RemoteAssistHub | None = None,
) -> int:
    now = utcnow()
    ticket_cutoff = now - timedelta(hours=1)
    deleted_tickets = int(
        db.query(RemoteAssistTicket)
        .filter(RemoteAssistTicket.expires_at < ticket_cutoff)
        .delete(synchronize_session=False)
        or 0
    )
    consent_cutoff = now - CONSENT_TIMEOUT
    query = db.query(RemoteAssistSession).filter(
        RemoteAssistSession.state.in_(("active", "pending_consent"))
    )
    if space_id is not None:
        query = query.filter(RemoteAssistSession.space_id == space_id)
    if worker_id is not None:
        query = query.filter(RemoteAssistSession.worker_id == worker_id)
    expired_rows: list[RemoteAssistSession] = []
    for row in query.all():
        consent_timed_out = row.state == "pending_consent" and row.created_at <= consent_cutoff
        if row.expires_at <= now or consent_timed_out:
            row.state = "expired"
            row.stopped_at = now
            row.stop_reason = "consent_timeout" if consent_timed_out else "expired"
            expired_rows.append(row)
    if expired_rows or deleted_tickets:
        db.flush()
    if expired_rows and hub is not None:
        for row in expired_rows:
            hub.terminate_session(row.assist_session_id, code=4403)
            hub.push_worker_standby(
                row.space_id,
                row.worker_id,
                {
                    "type": "stop_assist",
                    "assist_session_id": row.assist_session_id,
                    "reason": row.stop_reason,
                },
            )
    return len(expired_rows) + deleted_tickets


def _expire_stale_sessions(
    db: Session,
    *,
    space_id: str | None = None,
    worker_id: str | None = None,
    hub: RemoteAssistHub | None = None,
) -> bool:
    return expire_stale_remote_assist_sessions(
        db,
        space_id=space_id,
        worker_id=worker_id,
        hub=hub,
    ) > 0


def _serialize_session(
    db: Session,
    session: RemoteAssistSession,
    hub: RemoteAssistHub | None = None,
    *,
    email_cache: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    effective_state, effective_stop_reason, effective_stopped_at = _effective_session_state_fields(
        session,
        now=now,
    )
    initiator_email = ""
    if email_cache is not None and session.initiator_user_id in email_cache:
        initiator_email = email_cache[session.initiator_user_id]
    else:
        initiator = db.get(User, session.initiator_user_id)
        if initiator is not None:
            initiator_email = initiator.email
            if email_cache is not None:
                email_cache[session.initiator_user_id] = initiator_email
    worker_connected = (
        hub.is_worker_connected(session.assist_session_id)
        if hub is not None and effective_state in {"active", "pending_consent"}
        else False
    )
    worker_standby_connected = (
        hub.is_worker_standby_connected(session.space_id, session.worker_id)
        if hub is not None
        else False
    )
    return {
        "assist_session_id": session.assist_session_id,
        "space_id": session.space_id,
        "worker_id": session.worker_id,
        "mode": session.mode,
        "state": effective_state,
        "clipboard_enabled": bool(session.clipboard_enabled),
        "initiator_user_id": session.initiator_user_id,
        "initiator_email": initiator_email,
        "approved_by_user_id": session.approved_by_user_id,
        "linked_session_id": session.linked_session_id,
        "reason": session.reason,
        "stop_reason": effective_stop_reason,
        "created_at": _iso(session.created_at),
        "started_at": _iso(session.started_at),
        "expires_at": _iso(session.expires_at),
        "stopped_at": _iso(effective_stopped_at),
        "last_activity_at": _iso(session.last_activity_at),
        "worker_connected": worker_connected,
        "worker_standby_connected": worker_standby_connected,
        "ws_path": f"/api/remote-assist/ws/{session.assist_session_id}",
    }


def active_worker_remote_assist_directives(
    db: Session,
    worker: Worker,
    hub: RemoteAssistHub | None = None,
    *,
    mutate: bool = True,
) -> list[dict[str, Any]]:
    if not worker.space_id:
        return []
    try:
        if mutate:
            _expire_stale_sessions(db, space_id=worker.space_id, worker_id=worker.worker_id, hub=hub)
        now = utcnow()
        consent_cutoff = now - CONSENT_TIMEOUT
        rows = (
            db.query(RemoteAssistSession)
            .filter(
                RemoteAssistSession.space_id == worker.space_id,
                RemoteAssistSession.worker_id == worker.worker_id,
                RemoteAssistSession.state.in_(("active", "pending_consent")),
                RemoteAssistSession.expires_at > now,
            )
            .order_by(RemoteAssistSession.created_at.asc())
            .all()
        )
        live_rows = [
            row
            for row in rows
            if not (row.state == "pending_consent" and row.created_at <= consent_cutoff)
        ]
        email_cache: dict[str, str] = {}
        return [_serialize_session(db, row, hub, email_cache=email_cache, now=now) for row in live_rows]
    except OperationalError:
        return []


class StepUpIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=256)


class RemoteAssistSessionCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    worker_id: str = Field(min_length=1, max_length=160)
    mode: Literal["unattended", "control", "view"]
    ttl_minutes: int = 30
    reason: str = Field(default="", max_length=240)
    linked_session_id: str | None = Field(default=None, max_length=180)
    share_offer: bool = False


class RemoteAssistClipboardIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class WorkerLocalConsentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "deny", "emergency_stop"]


@router.post("/api/remote-assist/step-up")
def verify_step_up(
    payload: StepUpIn,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.user is not None and actor.session_token is not None
    if not actor.user.is_active:
        dummy_verify_password(payload.password)
        password_ok = False
    else:
        password_ok = verify_password(payload.password, actor.user.password_hash)
    if not password_ok:
        write_event(
            db,
            space_id=actor.space_id,
            actor_type="user",
            actor_id=actor.actor_id,
            source_type="auth",
            source_id=actor.actor_id,
            event_type="remote_assist.step_up_failed",
            level="warning",
        )
        db.commit()
        raise HTTPException(
            status_code=401,
            detail={
                "code": "STEP_UP_INVALID_PASSWORD",
                "message": "Invalid password for step-up verification",
            },
        )
    now = utcnow()
    actor.session_token.step_up_verified_at = now
    expires_at = now + STEP_UP_TTL
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="auth",
        source_id=actor.actor_id,
        event_type="remote_assist.step_up",
    )
    db.commit()
    return {
        "verified": True,
        "verified_at": _iso(now),
        "expires_at": _iso(expires_at),
    }


@router.get("/api/remote-assist/step-up/status")
def get_step_up_status(
    response: Response,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    verified, _verified_at, expires_at = _step_up_status(actor.session_token)
    return {
        "verified": verified,
        "expires_at": _iso(expires_at),
    }


@router.post("/api/remote-assist/sessions")
def create_remote_assist_session(
    payload: RemoteAssistSessionCreateIn,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None and actor.session_token is not None
    hub = get_remote_assist_hub(request.app)
    worker_id = payload.worker_id.strip()
    if not worker_id:
        raise HTTPException(
            status_code=422,
            detail={"code": "REMOTE_ASSIST_WORKER_REQUIRED", "message": "worker_id is required"},
        )

    _expire_stale_sessions(db, space_id=actor.space_id, worker_id=worker_id, hub=hub)

    worker = db.scalar(
        select(Worker).where(Worker.space_id == actor.space_id, Worker.worker_id == worker_id)
    )
    if worker is not None and inference_only_worker(worker):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "RESOURCE_ACCESS_DENIED",
                "message": "This worker only runs model inference",
            },
        )

    ttl_minutes = max(5, min(120, int(payload.ttl_minutes)))
    now = utcnow()
    step_up_ok, _, _ = _step_up_status(actor.session_token, now=now)

    if payload.mode == "unattended":
        grant = require_worker_access(db, actor, worker_id, "worker.remote_unattended")
        if not step_up_ok:
            db.commit()
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "STEP_UP_AUTH_REQUIRED",
                    "message": "Step-up password verification is required for unattended remote access",
                },
            )
        initial_state = "active"
        started_at: datetime | None = now
        expires_at = now + timedelta(minutes=ttl_minutes)
    else:
        action = "worker.remote_control" if payload.mode == "control" else "worker.remote_view"
        grant = require_worker_access(db, actor, worker_id, action)
        has_unattended_with_step_up = False
        if step_up_ok:
            try:
                require_worker_access(db, actor, worker_id, "worker.remote_unattended")
                has_unattended_with_step_up = True
            except HTTPException:
                has_unattended_with_step_up = False

        share_offer_authorized = False
        if payload.share_offer:
            require_worker_access(db, actor, worker_id, "worker.manage")
            if payload.mode == "view":
                share_offer_authorized = True
            else:
                require_worker_access(db, actor, worker_id, "worker.remote_unattended")
                if not step_up_ok:
                    db.commit()
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "STEP_UP_AUTH_REQUIRED",
                            "message": "Step-up password verification is required for unattended remote access",
                        },
                    )
                share_offer_authorized = True

        if share_offer_authorized or has_unattended_with_step_up:
            initial_state = "active"
            started_at = now
            expires_at = now + timedelta(minutes=ttl_minutes)
        else:
            initial_state = "pending_consent"
            started_at = None
            expires_at = now + CONSENT_TIMEOUT

    linked_sid = payload.linked_session_id.strip() if payload.linked_session_id else None
    if linked_sid:
        existing_agent_session = db.scalar(
            select(AgentSession.session_id).where(
                AgentSession.space_id == actor.space_id,
                AgentSession.session_id == linked_sid,
            )
        )
        if existing_agent_session is not None:
            require_session_access(db, actor, linked_sid, "session.read")

    active_count = (
        db.query(RemoteAssistSession)
        .filter(
            RemoteAssistSession.space_id == actor.space_id,
            RemoteAssistSession.worker_id == worker_id,
            RemoteAssistSession.state.in_(("active", "pending_consent")),
            RemoteAssistSession.expires_at > now,
        )
        .count()
    )
    if active_count >= MAX_CONCURRENT_SESSIONS_PER_WORKER:
        db.commit()
        raise HTTPException(
            status_code=429,
            detail={
                "code": "REMOTE_ASSIST_CONCURRENCY_LIMIT",
                "message": "Maximum concurrent remote assistance sessions reached for this worker",
            },
        )

    session = RemoteAssistSession(
        space_id=str(actor.space_id),
        worker_id=worker_id,
        initiator_user_id=actor.actor_id,
        approved_by_user_id=actor.actor_id if initial_state == "active" and payload.share_offer else None,
        mode=payload.mode,
        state=initial_state,
        grant_id=grant.worker_grant_id,
        grant_version=grant.version,
        clipboard_enabled=False,
        linked_session_id=linked_sid,
        reason=payload.reason.strip(),
        stop_reason="",
        created_at=now,
        started_at=started_at,
        expires_at=expires_at,
    )
    db.add(session)
    db.flush()

    if initial_state == "pending_consent":
        hub.remember_requested_ttl(session.assist_session_id, ttl_minutes)

    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="worker",
        source_id=worker_id,
        event_type="remote_assist.start",
        payload={
            "assist_session_id": session.assist_session_id,
            "worker_id": worker_id,
            "mode": session.mode,
            "state": session.state,
        },
    )
    serialized = _serialize_session(db, session, hub)
    directives = active_worker_remote_assist_directives(db, worker, hub) if worker is not None else []
    db.commit()

    if initial_state == "active":
        hub.push_worker_standby(
            str(actor.space_id),
            worker_id,
            {"type": "start_assist", "session": serialized},
        )
    else:
        hub.push_worker_standby(
            str(actor.space_id),
            worker_id,
            {"type": "directives", "items": directives},
        )
    return serialized


@router.get("/api/remote-assist/sessions")
def list_remote_assist_sessions(
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
    worker_id: str | None = Query(default=None),
    active_only: bool = Query(default=True),
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None
    hub = get_remote_assist_hub(request.app)
    allowed_workers = set(visible_worker_ids(db, actor, "worker.read"))
    if not allowed_workers:
        return {"items": []}
    if worker_id is not None:
        cleaned_worker = worker_id.strip()
        if cleaned_worker not in allowed_workers:
            return {"items": []}
        target_workers = {cleaned_worker}
    else:
        target_workers = allowed_workers

    now = utcnow()
    query = db.query(RemoteAssistSession).filter(
        RemoteAssistSession.space_id == actor.space_id,
        RemoteAssistSession.worker_id.in_(target_workers),
    )
    if active_only:
        consent_cutoff = now - CONSENT_TIMEOUT
        query = query.filter(
            RemoteAssistSession.state.in_(("active", "pending_consent")),
            RemoteAssistSession.expires_at > now,
            or_(
                RemoteAssistSession.state != "pending_consent",
                RemoteAssistSession.created_at > consent_cutoff,
            ),
        )
    rows = query.order_by(RemoteAssistSession.created_at.desc()).limit(100).all()
    email_cache: dict[str, str] = {}
    return {"items": [_serialize_session(db, row, hub, email_cache=email_cache, now=now) for row in rows]}


def _get_space_assist_session(
    db: Session,
    space_id: str,
    assist_session_id: str,
) -> RemoteAssistSession:
    session = (
        db.query(RemoteAssistSession)
        .filter(
            RemoteAssistSession.space_id == space_id,
            RemoteAssistSession.assist_session_id == assist_session_id,
        )
        .one_or_none()
    )
    if session is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "REMOTE_ASSIST_NOT_FOUND",
                "message": "Remote assistance session not found",
            },
        )
    return session


@router.get("/api/remote-assist/sessions/{assist_session_id}")
def get_remote_assist_session(
    assist_session_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None
    hub = get_remote_assist_hub(request.app)
    session = _get_space_assist_session(db, str(actor.space_id), assist_session_id)
    require_worker_access(db, actor, session.worker_id, "worker.read")
    return _serialize_session(db, session, hub, now=utcnow())


@router.post("/api/remote-assist/sessions/{assist_session_id}/approve")
def approve_remote_assist_session(
    assist_session_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None
    hub = get_remote_assist_hub(request.app)
    _expire_stale_sessions(db, space_id=actor.space_id, hub=hub)
    session = _get_space_assist_session(db, str(actor.space_id), assist_session_id)
    require_worker_access(db, actor, session.worker_id, "worker.manage")
    now = utcnow()
    if session.mode == "control" and actor.actor_id == session.initiator_user_id:
        require_worker_access(db, actor, session.worker_id, "worker.remote_unattended")
        step_up_ok, _, _ = _step_up_status(actor.session_token, now=now)
        if not step_up_ok:
            db.commit()
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "STEP_UP_AUTH_REQUIRED",
                    "message": "Step-up password verification is required for unattended remote access",
                },
            )
    if session.state != "pending_consent":
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REMOTE_ASSIST_INVALID_STATE",
                "message": f"Session is in state '{session.state}' and cannot be approved",
            },
        )
    ttl_minutes = hub.pop_requested_ttl(session.assist_session_id, default=30)
    session.state = "active"
    session.approved_by_user_id = actor.actor_id
    session.started_at = now
    session.expires_at = now + timedelta(minutes=ttl_minutes)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="worker",
        source_id=session.worker_id,
        event_type="remote_assist.approve",
        payload={
            "assist_session_id": session.assist_session_id,
            "worker_id": session.worker_id,
            "mode": session.mode,
        },
    )
    serialized = _serialize_session(db, session, hub)
    db.commit()
    hub.push_worker_standby(
        session.space_id,
        session.worker_id,
        {"type": "start_assist", "session": serialized},
    )
    return serialized


@router.post("/api/remote-assist/sessions/{assist_session_id}/deny")
def deny_remote_assist_session(
    assist_session_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None
    hub = get_remote_assist_hub(request.app)
    _expire_stale_sessions(db, space_id=actor.space_id, hub=hub)
    session = _get_space_assist_session(db, str(actor.space_id), assist_session_id)
    require_worker_access(db, actor, session.worker_id, "worker.manage")
    if session.state != "pending_consent":
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REMOTE_ASSIST_INVALID_STATE",
                "message": f"Session is in state '{session.state}' and cannot be denied",
            },
        )
    now = utcnow()
    hub.pop_requested_ttl(session.assist_session_id, default=30)
    session.state = "denied"
    session.stopped_at = now
    session.stop_reason = "user_denied"
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="worker",
        source_id=session.worker_id,
        event_type="remote_assist.deny",
        payload={
            "assist_session_id": session.assist_session_id,
            "worker_id": session.worker_id,
        },
    )
    serialized = _serialize_session(db, session, hub)
    db.commit()
    hub.push_worker_standby(
        session.space_id,
        session.worker_id,
        {
            "type": "stop_assist",
            "assist_session_id": session.assist_session_id,
            "reason": "user_denied",
        },
    )
    return serialized


@router.post("/api/remote-assist/sessions/{assist_session_id}/clipboard")
def update_remote_assist_clipboard(
    assist_session_id: str,
    payload: RemoteAssistClipboardIn,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None
    hub = get_remote_assist_hub(request.app)
    _expire_stale_sessions(db, space_id=actor.space_id, hub=hub)
    session = _get_space_assist_session(db, str(actor.space_id), assist_session_id)
    if session.initiator_user_id != actor.actor_id:
        db.commit()
        raise HTTPException(
            status_code=403,
            detail={
                "code": "REMOTE_ASSIST_FORBIDDEN",
                "message": "Only the session initiator can update clipboard synchronization",
            },
        )
    if session.mode not in {"unattended", "control"}:
        db.commit()
        raise HTTPException(
            status_code=403,
            detail={
                "code": "REMOTE_ASSIST_CLIPBOARD_FORBIDDEN",
                "message": "Clipboard synchronization is forbidden in view-only mode",
            },
        )
    now = utcnow()
    if session.state != "active" or session.expires_at <= now:
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REMOTE_ASSIST_NOT_ACTIVE",
                "message": "Remote assistance session is not active",
            },
        )
    required_action = (
        "worker.remote_unattended" if session.mode == "unattended" else "worker.remote_control"
    )
    require_worker_access(db, actor, session.worker_id, required_action)
    session.clipboard_enabled = bool(payload.enabled)
    session.last_activity_at = now
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="worker",
        source_id=session.worker_id,
        event_type="remote_assist.clipboard",
        payload={
            "assist_session_id": session.assist_session_id,
            "worker_id": session.worker_id,
            "clipboard_enabled": session.clipboard_enabled,
        },
    )
    serialized = _serialize_session(db, session, hub)
    db.commit()
    hub.update_room_policy(
        session.assist_session_id,
        clipboard_enabled=session.clipboard_enabled,
        session_mode=session.mode,
    )
    return serialized


def _extract_multipart_boundary(content_type: str) -> bytes:
    for segment in content_type.split(";")[1:]:
        part = segment.strip()
        if part.lower().startswith("boundary="):
            val = part.split("=", 1)[1].strip()
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                val = val[1:-1]
            if val and len(val) <= 200:
                return val.encode("latin-1", errors="strict")
    raise HTTPException(
        status_code=400,
        detail={"code": "INVALID_MULTIPART", "message": "Missing multipart boundary"},
    )


def _parse_multipart_file_payload(
    raw_body: bytes | bytearray,
    boundary: bytes,
) -> tuple[str | None, memoryview]:
    delimiter = b"--" + boundary
    delim_len = len(delimiter)
    pos = raw_body.find(delimiter)
    if pos < 0:
        raise HTTPException(
            status_code=400,
            detail={"code": "FILE_REQUIRED", "message": "Multipart upload requires a file field"},
        )

    mv = memoryview(raw_body)
    found_file_view: memoryview | None = None
    found_filename: str | None = None
    explicit_name_field: str | None = None

    while True:
        part_start = pos + delim_len
        if raw_body[part_start : part_start + 2] == b"--":
            break
        next_delim = raw_body.find(delimiter, part_start)
        if next_delim < 0:
            break

        s = part_start
        e = next_delim
        if e - s >= 2 and raw_body[s : s + 2] == b"\r\n":
            s += 2
        elif e - s >= 1 and raw_body[s : s + 1] == b"\n":
            s += 1
        if e - s >= 2 and raw_body[e - 2 : e] == b"\r\n":
            e -= 2
        elif e - s >= 1 and raw_body[e - 1 : e] == b"\n":
            e -= 1

        pos = next_delim

        sep_idx = raw_body.find(b"\r\n\r\n", s, e)
        sep_len = 4
        if sep_idx < 0:
            sep_idx = raw_body.find(b"\n\n", s, e)
            sep_len = 2
        if sep_idx < 0:
            continue

        header_text = bytes(mv[s:sep_idx]).decode("utf-8", errors="replace")
        body_view = mv[sep_idx + sep_len : e]
        disp_line = ""
        for hline in header_text.splitlines():
            if hline.lower().startswith("content-disposition:"):
                disp_line = hline
                break
        if not disp_line:
            body_view.release()
            continue

        name_match = re.search(r'(?:^|;)\s*name="([^"]*)"', disp_line, flags=re.IGNORECASE)
        field_name = name_match.group(1) if name_match else ""
        fn_star = re.search(r"(?:^|;)\s*filename\*=UTF-8''([^;\r\n]+)", disp_line, flags=re.IGNORECASE)
        fn_plain = re.search(r'(?:^|;)\s*filename="([^"]*)"', disp_line, flags=re.IGNORECASE)
        part_filename: str | None = None
        if fn_star:
            part_filename = unquote(fn_star.group(1).strip())
        elif fn_plain:
            part_filename = fn_plain.group(1)

        if part_filename is not None or field_name == "file":
            if found_file_view is None:
                found_file_view = body_view
                found_filename = part_filename
            else:
                body_view.release()
        elif field_name in {"file_name", "filename"} and not explicit_name_field:
            explicit_name_field = bytes(body_view).decode("utf-8", errors="replace")
            body_view.release()
        else:
            body_view.release()

    mv.release()
    if found_file_view is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "FILE_REQUIRED", "message": "Multipart upload requires a file field"},
        )
    return (explicit_name_field or found_filename), found_file_view
def _extract_header_filename(request: Request) -> str | None:
    raw_header = request.headers.get("x-file-name")
    if raw_header is not None:
        return unquote(raw_header)
    query_name = request.query_params.get("file_name")
    if query_name is not None:
        return query_name
    return None


@router.post("/api/remote-assist/sessions/{assist_session_id}/files")
async def upload_remote_assist_file(
    assist_session_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None
    hub = get_remote_assist_hub(request.app)
    _expire_stale_sessions(db, space_id=actor.space_id, hub=hub)
    session = _get_space_assist_session(db, str(actor.space_id), assist_session_id)

    if session.mode not in {"unattended", "control"}:
        db.commit()
        raise HTTPException(
            status_code=403,
            detail={
                "code": "REMOTE_ASSIST_FILE_DROP_FORBIDDEN",
                "message": "File transfer is forbidden in view-only sessions",
            },
        )
    if session.initiator_user_id != actor.actor_id:
        db.commit()
        raise HTTPException(
            status_code=403,
            detail={
                "code": "REMOTE_ASSIST_FORBIDDEN",
                "message": "Only the active session controller can transfer files",
            },
        )

    now = utcnow()
    if session.state != "active" or session.expires_at <= now:
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REMOTE_ASSIST_NOT_ACTIVE",
                "message": "Remote assistance session is not active",
            },
        )

    required_action = (
        "worker.remote_unattended" if session.mode == "unattended" else "worker.remote_control"
    )
    grant = require_worker_access(db, actor, session.worker_id, required_action)
    if (
        not _check_session_authorization_live(db, session, now)
        or grant.worker_grant_id != session.grant_id
        or grant.version != session.grant_version
    ):
        session.state = "stopped"
        session.stopped_at = now
        session.stop_reason = "grant_revoked_or_expired"
        db.commit()
        hub.terminate_session(session.assist_session_id, code=4403)
        raise HTTPException(
            status_code=403,
            detail={
                "code": "RESOURCE_ACCESS_DENIED",
                "message": "Worker grant is no longer active for this remote assistance session",
            },
        )

    if hub.is_room_secure_desktop(session.assist_session_id):
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REMOTE_ASSIST_DESKTOP_LOCKED",
                "message": "远端桌面当前处于锁屏或 Winlogon 安全桌面，无法投递文件",
            },
        )

    space_id = str(actor.space_id)
    actor_id = actor.actor_id
    worker_id = session.worker_id
    sid = session.assist_session_id
    db.commit()

    content_type = (request.headers.get("content-type") or "").lower()
    is_multipart = content_type.startswith("multipart/form-data")
    raw_cl = (request.headers.get("content-length") or "").strip()
    if raw_cl.isdigit():
        cl_val = int(raw_cl)
        max_wire = MAX_FILE_DROP_BYTES + (2 * 1024 * 1024 if is_multipart else 0)
        if cl_val > max_wire:
            raise HTTPException(
                status_code=413,
                detail={"code": "FILE_TOO_LARGE", "message": "File exceeds maximum allowed size of 50 MB"},
            )

    target_pair = hub.pick_file_drop_target(space_id, worker_id, sid)
    if target_pair is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "REMOTE_ASSIST_WORKER_OFFLINE",
                "message": "目标机器远控通道未连接，无法投递文件",
            },
        )
    target_kind, target_conn = target_pair
    transfer_id = uuid4().hex
    digest = hashlib.sha256()
    total_bytes = 0
    chunk_seq = 0
    drop_started = False

    async def _abort_remote_drop() -> None:
        if not drop_started:
            return
        try:
            await hub.send_file_drop_message(
                target_kind,
                target_conn,
                {"type": "file_drop_abort", "transfer_id": transfer_id},
            )
        except Exception:
            pass

    result_future = hub.register_file_drop(transfer_id, space_id, worker_id, sid)
    try:
        if is_multipart:
            raw_content_type = request.headers.get("content-type") or ""
            boundary = _extract_multipart_boundary(raw_content_type)
            mp_wire_limit = MAX_FILE_DROP_BYTES + 2 * 1024 * 1024
            mp_buf = bytearray()
            async for raw_chunk in request.stream():
                if not raw_chunk:
                    continue
                if len(mp_buf) + len(raw_chunk) > mp_wire_limit:
                    raise HTTPException(
                        status_code=413,
                        detail={
                            "code": "FILE_TOO_LARGE",
                            "message": "File exceeds maximum allowed size of 50 MB",
                        },
                    )
                mp_buf.extend(raw_chunk)

            mp_filename, file_view = _parse_multipart_file_payload(mp_buf, boundary)
            try:
                if len(file_view) > MAX_FILE_DROP_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail={
                            "code": "FILE_TOO_LARGE",
                            "message": "File exceeds maximum allowed size of 50 MB",
                        },
                    )
                safe_name = sanitize_remote_drop_filename(mp_filename or _extract_header_filename(request))

                await hub.send_file_drop_message(
                    target_kind,
                    target_conn,
                    {
                        "type": "file_drop_begin",
                        "transfer_id": transfer_id,
                        "assist_session_id": sid,
                        "file_name": safe_name,
                    },
                )
                drop_started = True

                total_bytes = len(file_view)
                digest.update(file_view)
                for offset in range(0, total_bytes, FILE_DROP_CHUNK_BYTES):
                    chunk_view = file_view[offset : offset + FILE_DROP_CHUNK_BYTES]
                    try:
                        data_b64 = base64.b64encode(chunk_view).decode("ascii")
                    finally:
                        chunk_view.release()
                    await hub.send_file_drop_message(
                        target_kind,
                        target_conn,
                        {
                            "type": "file_drop_chunk",
                            "transfer_id": transfer_id,
                            "seq": chunk_seq,
                            "data_b64": data_b64,
                        },
                    )
                    chunk_seq += 1
            finally:
                file_view.release()
                del mp_buf
        else:
            safe_name = sanitize_remote_drop_filename(_extract_header_filename(request))
            await hub.send_file_drop_message(
                target_kind,
                target_conn,
                {
                    "type": "file_drop_begin",
                    "transfer_id": transfer_id,
                    "assist_session_id": sid,
                    "file_name": safe_name,
                },
            )
            drop_started = True

            pending_buf = bytearray()
            async for raw_chunk in request.stream():
                if not raw_chunk:
                    continue
                total_bytes += len(raw_chunk)
                if total_bytes > MAX_FILE_DROP_BYTES:
                    await _abort_remote_drop()
                    raise HTTPException(
                        status_code=413,
                        detail={
                            "code": "FILE_TOO_LARGE",
                            "message": "File exceeds maximum allowed size of 50 MB",
                        },
                    )
                digest.update(raw_chunk)
                pending_buf.extend(raw_chunk)
                while len(pending_buf) >= FILE_DROP_CHUNK_BYTES:
                    slice_bytes = bytes(pending_buf[:FILE_DROP_CHUNK_BYTES])
                    del pending_buf[:FILE_DROP_CHUNK_BYTES]
                    await hub.send_file_drop_message(
                        target_kind,
                        target_conn,
                        {
                            "type": "file_drop_chunk",
                            "transfer_id": transfer_id,
                            "seq": chunk_seq,
                            "data_b64": base64.b64encode(slice_bytes).decode("ascii"),
                        },
                    )
                    chunk_seq += 1
            if pending_buf:
                await hub.send_file_drop_message(
                    target_kind,
                    target_conn,
                    {
                        "type": "file_drop_chunk",
                        "transfer_id": transfer_id,
                        "seq": chunk_seq,
                        "data_b64": base64.b64encode(bytes(pending_buf)).decode("ascii"),
                    },
                )
                chunk_seq += 1

        expected_sha256 = digest.hexdigest()
        await hub.send_file_drop_message(
            target_kind,
            target_conn,
            {
                "type": "file_drop_commit",
                "transfer_id": transfer_id,
                "assist_session_id": sid,
                "file_name": safe_name,
                "chunk_count": chunk_seq,
                "size_bytes": total_bytes,
                "expected_sha256": expected_sha256,
            },
        )

        try:
            worker_reply = await asyncio.wait_for(
                result_future,
                timeout=max(0.5, float(hub.file_drop_timeout_seconds)),
            )
        except TimeoutError as exc:
            await _abort_remote_drop()
            raise HTTPException(
                status_code=504,
                detail={
                    "code": "REMOTE_ASSIST_FILE_DROP_TIMEOUT",
                    "message": "等待目标机器确认文件落盘超时",
                },
            ) from exc
    finally:
        hub.pop_file_drop(transfer_id)

    if worker_reply.get("ok") is not True:
        err_code = str(worker_reply.get("code") or "REMOTE_ASSIST_FILE_DROP_FAILED")
        err_msg = str(worker_reply.get("message") or "目标机器拒绝接收文件")
        status_code = 409 if "LOCK" in err_code.upper() or "SECURE" in err_code.upper() else 400
        raise HTTPException(
            status_code=status_code,
            detail={"code": err_code, "message": err_msg},
        )

    final_sha256 = str(worker_reply.get("sha256") or expected_sha256).strip().lower()
    final_size = int(worker_reply.get("size_bytes") if worker_reply.get("size_bytes") is not None else total_bytes)
    saved_path = str(worker_reply.get("saved_path") or "")
    final_name = str(worker_reply.get("file_name") or safe_name)

    live_session = (
        db.query(RemoteAssistSession)
        .filter(
            RemoteAssistSession.space_id == space_id,
            RemoteAssistSession.assist_session_id == sid,
        )
        .one_or_none()
    )
    if live_session is not None:
        live_session.last_activity_at = utcnow()
    write_event(
        db,
        space_id=space_id,
        actor_type="user",
        actor_id=actor_id,
        source_type="worker",
        source_id=worker_id,
        event_type="remote_assist.file_transfer",
        payload={
            "action": "remote_assist.file_transfer",
            "assist_session_id": sid,
            "worker_id": worker_id,
            "file_name": final_name,
            "size_bytes": final_size,
            "sha256": final_sha256,
        },
    )
    db.commit()
    return {
        "file_name": final_name,
        "saved_path": saved_path,
        "size_bytes": final_size,
        "sha256": final_sha256,
    }


@router.post("/api/remote-assist/workers/{worker_id}/enable-system-bridge")
def enable_worker_system_bridge(
    worker_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None and actor.session_token is not None
    cleaned_worker = worker_id.strip()
    if not cleaned_worker:
        raise HTTPException(
            status_code=422,
            detail={"code": "REMOTE_ASSIST_WORKER_REQUIRED", "message": "worker_id is required"},
        )
    require_worker_access(db, actor, cleaned_worker, "worker.manage")
    require_worker_access(db, actor, cleaned_worker, "worker.remote_unattended")
    step_up_ok, _, _ = _step_up_status(actor.session_token, now=utcnow())
    if not step_up_ok:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "STEP_UP_AUTH_REQUIRED",
                "message": "Step-up password verification is required to enable the system desktop service",
            },
        )
    worker = db.scalar(
        select(Worker).where(Worker.space_id == actor.space_id, Worker.worker_id == cleaned_worker)
    )
    if worker is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "WORKER_NOT_FOUND", "message": "Worker not found"},
        )
    if inference_only_worker(worker):
        raise HTTPException(
            status_code=403,
            detail={"code": "RESOURCE_ACCESS_DENIED", "message": "This worker only runs model inference"},
        )
    hub = get_remote_assist_hub(request.app)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="worker",
        source_id=cleaned_worker,
        event_type="remote_assist.enable_system_bridge",
        payload={"worker_id": cleaned_worker},
    )
    db.commit()
    hub.push_worker_standby(
        str(actor.space_id),
        cleaned_worker,
        {"type": "enable_system_bridge", "requested_by": actor.actor_id},
    )
    return {
        "dispatched": True,
        "worker_id": cleaned_worker,
        "standby_connected": hub.is_worker_standby_connected(str(actor.space_id), cleaned_worker),
    }


@router.post("/api/remote-assist/sessions/{assist_session_id}/stop")
def stop_remote_assist_session(
    assist_session_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None
    hub = get_remote_assist_hub(request.app)
    session = _get_space_assist_session(db, str(actor.space_id), assist_session_id)
    if actor.actor_id != session.initiator_user_id:
        require_worker_access(db, actor, session.worker_id, "worker.manage")
    if session.state in {"active", "pending_consent"}:
        now = utcnow()
        session.state = "stopped"
        session.stopped_at = now
        session.stop_reason = "user_stopped"
        write_event(
            db,
            space_id=actor.space_id,
            actor_type="user",
            actor_id=actor.actor_id,
            source_type="worker",
            source_id=session.worker_id,
            event_type="remote_assist.stop",
            payload={
                "assist_session_id": session.assist_session_id,
                "worker_id": session.worker_id,
                "stop_reason": "user_stopped",
            },
        )
        db.commit()
        hub.terminate_session(session.assist_session_id, code=4000)
        hub.push_worker_standby(
            session.space_id,
            session.worker_id,
            {
                "type": "stop_assist",
                "assist_session_id": session.assist_session_id,
                "reason": "user_stopped",
            },
        )
    return _serialize_session(db, session, hub)


@router.post("/api/remote-assist/sessions/{assist_session_id}/ws-ticket")
def issue_client_ws_ticket(
    assist_session_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: HumanCookieActor,
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.space_id is not None
    hub = get_remote_assist_hub(request.app)
    _expire_stale_sessions(db, space_id=actor.space_id, hub=hub)
    session = _get_space_assist_session(db, str(actor.space_id), assist_session_id)
    now = utcnow()
    if session.state != "active" or session.expires_at <= now:
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REMOTE_ASSIST_NOT_ACTIVE",
                "message": "Remote assistance session is not active",
            },
        )

    if actor.actor_id == session.initiator_user_id and session.mode in {"unattended", "control"}:
        required_action = (
            "worker.remote_unattended" if session.mode == "unattended" else "worker.remote_control"
        )
        require_worker_access(db, actor, session.worker_id, required_action)
        client_mode: Literal["controller", "viewer"] = "controller"
        ticket_grant_id = session.grant_id
        ticket_grant_version = session.grant_version
    elif actor.actor_id == session.initiator_user_id:
        require_worker_access(db, actor, session.worker_id, "worker.remote_view")
        client_mode = "viewer"
        ticket_grant_id = session.grant_id
        ticket_grant_version = session.grant_version
    else:
        viewer_grant = require_worker_access(db, actor, session.worker_id, "worker.remote_view")
        client_mode = "viewer"
        ticket_grant_id = viewer_grant.worker_grant_id
        ticket_grant_version = viewer_grant.version

    raw_ticket = generate_token("rat")
    db.add(
        RemoteAssistTicket(
            ticket_hash=hash_token(raw_ticket),
            assist_session_id=session.assist_session_id,
            space_id=str(actor.space_id),
            role="client",
            actor_id=actor.actor_id,
            client_mode=client_mode,
            grant_id=ticket_grant_id,
            grant_version=ticket_grant_version,
            created_at=now,
            expires_at=now + WS_TICKET_TTL,
        )
    )
    db.commit()
    return {
        "ticket": raw_ticket,
        "expires_in_seconds": int(WS_TICKET_TTL.total_seconds()),
        "client_mode": client_mode,
        "ws_path": f"/api/remote-assist/ws/{session.assist_session_id}",
    }


@router.get("/api/worker/remote-assist/directives")
def get_worker_remote_assist_directives(
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.worker is not None
    hub = get_remote_assist_hub(request.app)
    items = active_worker_remote_assist_directives(db, actor.worker, hub, mutate=False)
    return {"items": items}


@router.post("/api/worker/remote-assist/{assist_session_id}/ws-ticket")
def issue_worker_ws_ticket(
    assist_session_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    response.headers["Cache-Control"] = "no-store"
    worker = actor.worker
    assert worker is not None
    if not worker.space_id:
        raise HTTPException(
            status_code=403,
            detail={"code": "SPACE_REQUIRED", "message": "Worker is not bound to a space"},
        )
    hub = get_remote_assist_hub(request.app)
    _expire_stale_sessions(db, space_id=worker.space_id, worker_id=worker.worker_id, hub=hub)
    session = (
        db.query(RemoteAssistSession)
        .filter(
            RemoteAssistSession.assist_session_id == assist_session_id,
            RemoteAssistSession.space_id == worker.space_id,
            RemoteAssistSession.worker_id == worker.worker_id,
        )
        .one_or_none()
    )
    if session is None:
        db.commit()
        raise HTTPException(
            status_code=404,
            detail={
                "code": "REMOTE_ASSIST_NOT_FOUND",
                "message": "Remote assistance session not found",
            },
        )
    now = utcnow()
    if session.state != "active" or session.expires_at <= now:
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REMOTE_ASSIST_NOT_ACTIVE",
                "message": "Remote assistance session is not active",
            },
        )
    raw_ticket = generate_token("rat")
    db.add(
        RemoteAssistTicket(
            ticket_hash=hash_token(raw_ticket),
            assist_session_id=session.assist_session_id,
            space_id=str(worker.space_id),
            role="worker",
            actor_id=worker.worker_id,
            client_mode="viewer",
            created_at=now,
            expires_at=now + WS_TICKET_TTL,
        )
    )
    db.commit()
    return {
        "ticket": raw_ticket,
        "expires_in_seconds": int(WS_TICKET_TTL.total_seconds()),
        "role": "worker",
        "ws_path": f"/api/remote-assist/ws/{session.assist_session_id}",
    }


@router.post("/api/worker/remote-assist/{assist_session_id}/local-consent")
def worker_local_consent(
    assist_session_id: str,
    payload: WorkerLocalConsentIn,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    response.headers["Cache-Control"] = "no-store"
    worker = actor.worker
    assert worker is not None
    if not worker.space_id:
        raise HTTPException(
            status_code=403,
            detail={"code": "SPACE_REQUIRED", "message": "Worker is not bound to a space"},
        )
    hub = get_remote_assist_hub(request.app)
    _expire_stale_sessions(db, space_id=worker.space_id, worker_id=worker.worker_id, hub=hub)
    session = (
        db.query(RemoteAssistSession)
        .filter(
            RemoteAssistSession.assist_session_id == assist_session_id,
            RemoteAssistSession.space_id == worker.space_id,
            RemoteAssistSession.worker_id == worker.worker_id,
        )
        .one_or_none()
    )
    if session is None:
        db.commit()
        raise HTTPException(
            status_code=404,
            detail={
                "code": "REMOTE_ASSIST_NOT_FOUND",
                "message": "Remote assistance session not found",
            },
        )

    now = utcnow()
    if payload.action == "approve":
        if session.state != "pending_consent":
            db.commit()
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "REMOTE_ASSIST_INVALID_STATE",
                    "message": f"Session is in state '{session.state}' and cannot be approved",
                },
            )
        ttl_minutes = hub.pop_requested_ttl(session.assist_session_id, default=30)
        session.state = "active"
        session.started_at = now
        session.expires_at = now + timedelta(minutes=ttl_minutes)
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="worker",
            actor_id=worker.worker_id,
            source_type="worker",
            source_id=worker.worker_id,
            event_type="remote_assist.local_approve",
            payload={
                "assist_session_id": session.assist_session_id,
                "worker_id": worker.worker_id,
                "mode": session.mode,
            },
        )
        serialized = _serialize_session(db, session, hub)
        db.commit()
        hub.push_worker_standby(
            worker.space_id,
            worker.worker_id,
            {"type": "start_assist", "session": serialized},
        )
        return serialized

    if payload.action == "deny":
        if session.state != "pending_consent":
            db.commit()
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "REMOTE_ASSIST_INVALID_STATE",
                    "message": f"Session is in state '{session.state}' and cannot be denied",
                },
            )
        hub.pop_requested_ttl(session.assist_session_id, default=30)
        session.state = "denied"
        session.stopped_at = now
        session.stop_reason = "local_denied"
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="worker",
            actor_id=worker.worker_id,
            source_type="worker",
            source_id=worker.worker_id,
            event_type="remote_assist.local_deny",
            payload={
                "assist_session_id": session.assist_session_id,
                "worker_id": worker.worker_id,
            },
        )
        serialized = _serialize_session(db, session, hub)
        db.commit()
        hub.push_worker_standby(
            worker.space_id,
            worker.worker_id,
            {
                "type": "stop_assist",
                "assist_session_id": session.assist_session_id,
                "reason": "local_denied",
            },
        )
        return serialized

    # emergency_stop (e.g. local Ctrl+Alt+End)
    if session.state in {"active", "pending_consent"}:
        session.state = "stopped"
        session.stopped_at = now
        session.stop_reason = "local_emergency_stop"
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="worker",
            actor_id=worker.worker_id,
            source_type="worker",
            source_id=worker.worker_id,
            event_type="remote_assist.emergency_stop",
            payload={
                "assist_session_id": session.assist_session_id,
                "worker_id": worker.worker_id,
                "stop_reason": "local_emergency_stop",
            },
        )
        db.commit()
        hub.terminate_session(session.assist_session_id, code=4000)
        hub.push_worker_standby(
            worker.space_id,
            worker.worker_id,
            {
                "type": "stop_assist",
                "assist_session_id": session.assist_session_id,
                "reason": "local_emergency_stop",
            },
        )
    return _serialize_session(db, session, hub)


def _check_session_authorization_live(db: Session, session: RemoteAssistSession, now: datetime) -> bool:
    if session.state != "active" or session.expires_at <= now:
        return False
    user = db.get(User, session.initiator_user_id)
    space = db.get(Space, session.space_id)
    membership = (
        db.query(SpaceMembership)
        .filter(
            SpaceMembership.space_id == session.space_id,
            SpaceMembership.user_id == session.initiator_user_id,
        )
        .one_or_none()
    )
    if (
        user is None
        or not user.is_active
        or space is None
        or space.archived_at is not None
        or membership is None
    ):
        return False
    rank = ROLE_RANK.get(membership.role or "", 0)
    min_rank = 30 if session.mode == "unattended" else 20
    if rank < min_rank:
        return False

    grant = db.get(WorkerGrant, session.grant_id)
    if (
        grant is None
        or grant.state != "active"
        or grant.version != session.grant_version
        or (grant.expires_at is not None and grant.expires_at <= now)
    ):
        return False
    caps = set(loads_json(grant.capabilities_json, []))
    required_cap = (
        "worker.remote_unattended"
        if session.mode == "unattended"
        else "worker.remote_control"
        if session.mode == "control"
        else "worker.remote_view"
    )
    return required_cap in caps


def _check_viewer_authorization_live(
    db: Session,
    space_id: str,
    user_id: str,
    grant_id: str | None,
    grant_version: int | None,
    now: datetime,
) -> bool:
    if not grant_id or grant_version is None:
        return False
    user = db.get(User, user_id)
    space = db.get(Space, space_id)
    membership = (
        db.query(SpaceMembership)
        .filter(
            SpaceMembership.space_id == space_id,
            SpaceMembership.user_id == user_id,
        )
        .one_or_none()
    )
    if (
        user is None
        or not user.is_active
        or space is None
        or space.archived_at is not None
        or membership is None
    ):
        return False
    if ROLE_RANK.get(membership.role or "", 0) < 20:
        return False
    grant = db.get(WorkerGrant, grant_id)
    if (
        grant is None
        or grant.state != "active"
        or grant.version != grant_version
        or (grant.expires_at is not None and grant.expires_at <= now)
    ):
        return False
    caps = set(loads_json(grant.capabilities_json, []))
    return "worker.remote_view" in caps


def _verify_room_or_revoke_sync(
    SessionLocal: Any,
    hub: RemoteAssistHub,
    assist_session_id: str,
) -> bool:
    with SessionLocal() as db:
        now = utcnow()
        session = (
            db.query(RemoteAssistSession)
            .filter(RemoteAssistSession.assist_session_id == assist_session_id)
            .one_or_none()
        )
        if session is None:
            return False
        if session.state != "active":
            return False
        if _check_session_authorization_live(db, session, now):
            hub.update_room_policy(
                assist_session_id,
                clipboard_enabled=bool(session.clipboard_enabled),
                session_mode=session.mode,
            )
            for viewer in hub.list_viewer_participants(assist_session_id):
                if not _check_viewer_authorization_live(
                    db,
                    session.space_id,
                    viewer.actor_id,
                    viewer.grant_id,
                    viewer.grant_version,
                    now,
                ):
                    hub.evict_participant(assist_session_id, viewer, code=4403)
            return True

        session.state = "stopped"
        session.stopped_at = now
        session.stop_reason = "grant_revoked_or_expired"
        write_event(
            db,
            space_id=session.space_id,
            actor_type="system",
            actor_id="remote-assist-watchdog",
            source_type="worker",
            source_id=session.worker_id,
            event_type="remote_assist.revoked",
            level="warning",
            payload={
                "assist_session_id": session.assist_session_id,
                "worker_id": session.worker_id,
                "reason": "grant_revoked_or_expired",
            },
        )
        db.commit()
        hub.push_worker_standby(
            session.space_id,
            session.worker_id,
            {
                "type": "stop_assist",
                "assist_session_id": session.assist_session_id,
                "reason": "grant_revoked_or_expired",
            },
        )
        return False


def _origin_allowed(websocket: WebSocket) -> bool:
    settings = websocket.app.state.settings
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    normalized_origin = origin.strip().rstrip("/").lower()
    allowed = {o.strip().rstrip("/").lower() for o in settings.cors_origins if o and o.strip()}
    host = (websocket.headers.get("host") or "").strip().lower()
    if host:
        allowed.add(f"http://{host}")
        allowed.add(f"https://{host}")
    if websocket.url.netloc:
        netloc = websocket.url.netloc.strip().lower()
        allowed.add(f"http://{netloc}")
        allowed.add(f"https://{netloc}")
    return normalized_origin in allowed


@router.websocket("/api/worker/remote-assist/standby")
async def worker_remote_assist_standby_ws(websocket: WebSocket) -> None:
    auth_header = websocket.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        await websocket.close(code=4403)
        return
    raw_token = auth_header.split(" ", 1)[1].strip()
    if not raw_token:
        await websocket.close(code=4403)
        return

    token_hash = hash_token(raw_token)
    SessionLocal = websocket.app.state.SessionLocal
    hub = get_remote_assist_hub(websocket.app)

    with SessionLocal() as db:
        worker = db.query(Worker).filter(Worker.token_hash == token_hash).one_or_none()
        if (
            worker is None
            or not constant_time_equal(worker.token_hash, token_hash)
            or not worker.space_id
        ):
            await websocket.close(code=4403)
            return
        space_id = str(worker.space_id)
        worker_id = worker.worker_id
        initial_directives = active_worker_remote_assist_directives(db, worker, hub)
        db.commit()

    await websocket.accept()
    conn = hub.register_standby(space_id, worker_id)

    async def _standby_sender() -> None:
        while not conn.stop_event.is_set():
            item = await conn.queue.get()
            if item is None:
                return
            await websocket.send_json(item)

    sender_task = asyncio.create_task(_standby_sender())
    stop_task = asyncio.create_task(conn.stop_event.wait())
    recv_task: asyncio.Task[Any] | None = None
    try:
        await websocket.send_json({"type": "directives", "items": initial_directives})
        while not conn.stop_event.is_set():
            recv_task = asyncio.create_task(websocket.receive())
            done, _ = await asyncio.wait(
                {recv_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task in done:
                recv_task.cancel()
                await asyncio.gather(recv_task, return_exceptions=True)
                break
            msg = recv_task.result()
            if msg.get("type") == "websocket.disconnect":
                break
            raw_text = msg.get("text")
            if isinstance(raw_text, str) and len(raw_text) <= 16_384:
                try:
                    parsed = json.loads(raw_text)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    msg_type = parsed.get("type")
                    if msg_type == "ping":
                        _enqueue_dict_nowait(conn.queue, {"type": "pong", "ts": parsed.get("ts")})
                    elif msg_type == "file_drop_result":
                        hub.resolve_file_drop(space_id=space_id, worker_id=worker_id, payload=parsed)
                    elif msg_type == "sync":
                        with SessionLocal() as db:
                            w = (
                                db.query(Worker)
                                .filter(Worker.space_id == space_id, Worker.worker_id == worker_id)
                                .one_or_none()
                            )
                            items = (
                                active_worker_remote_assist_directives(db, w, hub)
                                if w is not None
                                else []
                            )
                            db.commit()
                        _enqueue_dict_nowait(conn.queue, {"type": "directives", "items": items})
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        hub.unregister_standby(conn)
        if recv_task is not None and not recv_task.done():
            recv_task.cancel()
        sender_task.cancel()
        stop_task.cancel()
        try:
            await asyncio.gather(
                *(t for t in (recv_task, sender_task, stop_task) if t is not None),
                return_exceptions=True,
            )
            if (
                websocket.application_state == WebSocketState.CONNECTED
                and websocket.client_state == WebSocketState.CONNECTED
            ):
                await websocket.close(code=1000)
        except (Exception, asyncio.CancelledError):
            pass


def _route_worker_message(
    hub: RemoteAssistHub,
    assist_session_id: str,
    msg: dict[str, Any],
) -> None:
    raw_bytes = msg.get("bytes")
    if raw_bytes is not None:
        if 4 <= len(raw_bytes) <= MAX_WORKER_BINARY_BYTES and raw_bytes[:4] == AHRF_MAGIC:
            if len(raw_bytes) >= 26:
                hub.set_room_secure_desktop(assist_session_id, bool(raw_bytes[6] & 0x02))
            snapshot = hub.snapshot_room_targets(assist_session_id)
            if snapshot is None:
                return
            _worker, clients, _clipboard_enabled, _session_mode, _is_secure_desktop = snapshot
            for client in clients:
                client.send_frame("bytes", raw_bytes)
        return

    raw_text = msg.get("text")
    if not isinstance(raw_text, str):
        return
    if len(raw_text.encode("utf-8")) > MAX_WORKER_TEXT_BYTES:
        return
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    msg_type = parsed.get("type")
    if msg_type == "ping":
        snapshot = hub.snapshot_room_targets(assist_session_id)
        if snapshot is not None and snapshot[0] is not None:
            snapshot[0].send_frame("text", json.dumps({"type": "pong", "ts": parsed.get("ts")}))
        return
    if msg_type == "file_drop_result":
        hub.resolve_file_drop(assist_session_id=assist_session_id, payload=parsed)
        return
    if not isinstance(msg_type, str) or msg_type not in WORKER_ALLOWED_TEXT_TYPES:
        return

    if msg_type in {"hello", "desktop_changed"}:
        is_secure = (
            bool(parsed.get("is_secure_desktop"))
            or str(parsed.get("desktop_name") or "").strip().lower() == "winlogon"
            or str(parsed.get("desktop") or "").strip().lower() == "winlogon"
        )
        hub.set_room_secure_desktop(assist_session_id, is_secure)

    snapshot = hub.snapshot_room_targets(assist_session_id)
    if snapshot is None:
        return
    _worker, clients, clipboard_enabled, _session_mode, is_secure_desktop = snapshot

    if msg_type == "clipboard_data":
        if not clipboard_enabled or is_secure_desktop:
            return
        for client in clients:
            if client.client_mode == "controller":
                client.send_frame("text", raw_text)
        return

    if msg_type == "hello":
        hub.remember_worker_hello(assist_session_id, raw_text)

    for client in clients:
        client.send_frame("text", raw_text)


def _route_client_message(
    hub: RemoteAssistHub,
    assist_session_id: str,
    sender: _RoomParticipant,
    msg: dict[str, Any],
) -> None:
    if msg.get("bytes") is not None:
        # Clients are strictly prohibited from sending binary frames.
        return
    raw_text = msg.get("text")
    if not isinstance(raw_text, str):
        return
    encoded_len = len(raw_text.encode("utf-8"))
    if encoded_len > MAX_CLIENT_TEXT_BYTES:
        return
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    msg_type = parsed.get("type")
    if not isinstance(msg_type, str):
        return
    if msg_type != "clipboard_set" and encoded_len > MAX_CLIENT_CONTROL_BYTES:
        return

    snapshot = hub.snapshot_room_targets(assist_session_id)
    if snapshot is None:
        return
    worker, clients, clipboard_enabled, session_mode, is_secure_desktop = snapshot

    if msg_type in CLIENT_ALWAYS_ALLOWED_TYPES:
        if worker is not None:
            worker.send_frame("text", raw_text)
        return

    if msg_type == "quality_mode":
        mode_val = parsed.get("mode")
        if isinstance(mode_val, str) and mode_val in VALID_QUALITY_MODES:
            if worker is not None:
                worker.send_frame(
                    "text",
                    json.dumps({"type": "quality_mode", "mode": mode_val}, separators=(",", ":")),
                )
        return

    if msg_type == "client_profile":
        full_frame_tiles = parsed.get("full_frame_tiles")
        client_tag = parsed.get("client")
        if isinstance(full_frame_tiles, bool):
            out_profile: dict[str, Any] = {
                "type": "client_profile",
                "full_frame_tiles": full_frame_tiles,
            }
            if isinstance(client_tag, str) and 0 < len(client_tag) <= 64:
                out_profile["client"] = client_tag
            if worker is not None:
                worker.send_frame("text", json.dumps(out_profile, separators=(",", ":")))
        return

    if msg_type == "pointer_laser":
        nx = parsed.get("nx")
        ny = parsed.get("ny")
        active = parsed.get("active", True)
        click_ripple = parsed.get("click_ripple", False)
        if (
            not isinstance(nx, (int, float))
            or isinstance(nx, bool)
            or not math.isfinite(nx)
            or not (0.0 <= float(nx) <= 1.0)
            or not isinstance(ny, (int, float))
            or isinstance(ny, bool)
            or not math.isfinite(ny)
            or not (0.0 <= float(ny) <= 1.0)
            or not isinstance(active, bool)
            or not isinstance(click_ripple, bool)
        ):
            return
        laser_payload = json.dumps(
            {
                "type": "peer_laser",
                "actor_id": sender.actor_id,
                "actor_email": sender.actor_email,
                "nx": float(nx),
                "ny": float(ny),
                "active": active,
                "click_ripple": click_ripple,
            },
            separators=(",", ":"),
        )
        if worker is not None:
            worker.send_frame("text", laser_payload)
        for other in clients:
            if other is not sender:
                other.send_frame("text", laser_payload)
        return

    if msg_type in CLIENT_CONTROLLER_ONLY_TYPES:
        if sender.client_mode == "controller" and session_mode in {"unattended", "control"}:
            if worker is not None:
                worker.send_frame("text", raw_text)
        return

    if msg_type in CLIENT_CLIPBOARD_TYPES:
        if (
            sender.client_mode == "controller"
            and session_mode in {"unattended", "control"}
            and clipboard_enabled
            and not is_secure_desktop
        ):
            if worker is not None:
                worker.send_frame("text", raw_text)
        return


@router.websocket("/api/remote-assist/ws/{assist_session_id}")
async def remote_assist_relay_ws(
    websocket: WebSocket,
    assist_session_id: str,
    role: str = Query(...),
    ticket: str = Query(...),
) -> None:
    if role not in {"client", "worker"} or not ticket:
        await websocket.close(code=4403)
        return

    if role == "client" and not _origin_allowed(websocket):
        await websocket.close(code=4403)
        return

    SessionLocal = websocket.app.state.SessionLocal
    hub = get_remote_assist_hub(websocket.app)
    ticket_hash = hash_token(ticket)

    with SessionLocal() as db:
        now = utcnow()
        consumed = db.execute(
            update(RemoteAssistTicket)
            .where(
                RemoteAssistTicket.ticket_hash == ticket_hash,
                RemoteAssistTicket.assist_session_id == assist_session_id,
                RemoteAssistTicket.role == role,
                RemoteAssistTicket.used_at.is_(None),
                RemoteAssistTicket.expires_at > now,
            )
            .values(used_at=now)
            .execution_options(synchronize_session=False)
        )
        if consumed.rowcount != 1:
            db.rollback()
            await websocket.close(code=4403)
            return

        ticket_row = (
            db.query(RemoteAssistTicket)
            .filter(RemoteAssistTicket.ticket_hash == ticket_hash)
            .one_or_none()
        )
        session = (
            db.query(RemoteAssistSession)
            .filter(
                RemoteAssistSession.assist_session_id == assist_session_id,
                RemoteAssistSession.space_id == (ticket_row.space_id if ticket_row else ""),
            )
            .one_or_none()
        )
        if ticket_row is None or session is None or not _check_session_authorization_live(db, session, now):
            db.commit()
            await websocket.close(code=4403)
            return

        client_mode: Literal["controller", "viewer"] = (
            "controller" if ticket_row.client_mode == "controller" else "viewer"
        )
        ticket_grant_id = ticket_row.grant_id
        ticket_grant_version = ticket_row.grant_version
        if role == "client" and client_mode == "viewer":
            if not _check_viewer_authorization_live(
                db,
                session.space_id,
                ticket_row.actor_id,
                ticket_grant_id,
                ticket_grant_version,
                now,
            ):
                db.commit()
                await websocket.close(code=4403)
                return

        actor_email = ""
        if role == "client":
            user = db.get(User, ticket_row.actor_id)
            actor_email = user.email if user is not None else ""
        space_id = session.space_id
        worker_id = session.worker_id
        session_mode = session.mode
        clipboard_enabled = bool(session.clipboard_enabled)
        actor_id = ticket_row.actor_id
        db.commit()

    attached = hub.attach_participant(
        assist_session_id=assist_session_id,
        space_id=space_id,
        worker_id=worker_id,
        session_mode=session_mode,
        clipboard_enabled=clipboard_enabled,
        role="worker" if role == "worker" else "client",
        actor_id=actor_id,
        actor_email=actor_email,
        client_mode=client_mode,
        grant_id=ticket_grant_id,
        grant_version=ticket_grant_version,
    )
    if attached is None:
        await websocket.close(code=4429)
        return

    _room, participant = attached
    await websocket.accept()

    async def _sender_loop() -> None:
        while not participant.stop_event.is_set():
            item = await participant.queue.get()
            if item is None:
                return
            kind, payload = item
            if kind == "bytes":
                await websocket.send_bytes(payload)  # type: ignore[arg-type]
            else:
                await websocket.send_text(payload)  # type: ignore[arg-type]

    async def _watchdog_loop() -> None:
        while not participant.stop_event.is_set():
            try:
                await asyncio.wait_for(
                    participant.stop_event.wait(),
                    timeout=WATCHDOG_INTERVAL_SECONDS,
                )
                return
            except TimeoutError:
                pass
            if not hub.should_run_watchdog(assist_session_id, WATCHDOG_INTERVAL_SECONDS):
                continue
            still_valid = _verify_room_or_revoke_sync(
                SessionLocal,
                hub,
                assist_session_id,
            )
            if not still_valid:
                hub.terminate_session(assist_session_id, code=4403)
                return

    sender_task = asyncio.create_task(_sender_loop())
    watchdog_task = asyncio.create_task(_watchdog_loop())
    stop_task = asyncio.create_task(participant.stop_event.wait())
    recv_task: asyncio.Task[Any] | None = None
    client_disconnected = False

    try:
        while not participant.stop_event.is_set():
            recv_task = asyncio.create_task(websocket.receive())
            done, _ = await asyncio.wait(
                {recv_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task in done:
                recv_task.cancel()
                await asyncio.gather(recv_task, return_exceptions=True)
                break
            msg = recv_task.result()
            if msg.get("type") == "websocket.disconnect":
                client_disconnected = True
                break
            if role == "worker":
                _route_worker_message(hub, assist_session_id, msg)
            else:
                _route_client_message(hub, assist_session_id, participant, msg)
    except (WebSocketDisconnect, asyncio.CancelledError):
        client_disconnected = True
    finally:
        hub.detach_participant(assist_session_id, participant)
        if recv_task is not None and not recv_task.done():
            recv_task.cancel()
        sender_task.cancel()
        watchdog_task.cancel()
        stop_task.cancel()
        try:
            await asyncio.gather(
                *(t for t in (recv_task, sender_task, watchdog_task, stop_task) if t is not None),
                return_exceptions=True,
            )
            if (
                not client_disconnected
                and websocket.application_state == WebSocketState.CONNECTED
                and websocket.client_state == WebSocketState.CONNECTED
            ):
                await websocket.close(code=participant.close_code or 1000)
        except (Exception, asyncio.CancelledError):
            pass
