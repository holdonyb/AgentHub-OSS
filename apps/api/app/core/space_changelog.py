"""Phase 2 incremental space changelog, 248-char binary Fernet cursor, watermark replay, and zero-idle SSE hub."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from json.encoder import encode_basestring as _json_encode_basestring
import struct
import threading
import time
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from fastapi import HTTPException
from sqlalchemy import bindparam, event as sa_event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, undefer
from starlette.requests import ClientDisconnect
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from app.core.config import Settings, get_settings
from app.core.file_job_retention import FILE_JOB_KINDS, _strip_body
from app.core.job_blobs import has_job_blobs_schema, resolve_job_bodies_batch, resolve_job_body
from app.core.json import dumps_json, loads_json
from app.core.notifications import notification_out
from app.core.phase2_ddl import (
    PG_CHANGELOG_ADVISORY_LOCK,
    PHASE2_DDL_MARKER,
    SYNC_DB_INCARNATION_SETTING,
    SYNC_RESTORE_ID_SETTING,
    SYNC_SIGNING_KEY_SETTING,
    has_phase2_changelog_schema,
    register_sync_cache_invalidation_callback,
)
from app.core.resource_access import (
    WORKER_CAPABILITIES,
    _BindingOverlapTrie,
    _JobListingAccess,
    _ListingAccessSnapshot,
    _authorized_session_scope,
    _load_job_payload_object_or_deny,
    inference_only_worker,
    notification_access_allowed,
    require_job_access,
    visible_organization_source_ids,
)
from app.core.session_state import set_session_status
from app.models import (
    AgentPermission,
    AgentSession,
    AgentTimeline,
    Job,
    NotificationRecord,
    ProjectGrant,
    SpaceAclState,
    Worker,
    WorkerGrant,
    WorkProject,
)
from app.privacy_deletion_models import SessionPrivacyTombstone
from app.services import (
    _file_job_payload_metadata,
    _job_queue_reason,
    _redacted_expired_file_result_text,
    is_pending_plan_exit_superseded_in_memory,
    permission_out,
    redact_payload,
    sanitize_text,
    session_out,
    strip_ansi,
    timeline_item_out,
    worker_out,
)

CURSOR_VERSION = 5
CURSOR_TTL_SECONDS = 604800  # 7 days
CURSOR_FLAG_HAS_HEAD_DIGEST = 1
CURSOR_STRUCT = struct.Struct(">B 16s 16s 16s 16s q B 16s 32s")
assert CURSOR_STRUCT.size == 122

DEFAULT_SSE_POLL_INTERVAL_SECONDS = 0.5
DEFAULT_SSE_HEARTBEAT_INTERVAL_SECONDS = 14.0
DEFAULT_SSE_SEND_TIMEOUT_SECONDS = 5.0
MAX_SCOPE_CACHE_ENTRIES = 1024
MAX_SPACE_DIGEST_CACHE_ENTRIES = 64
MAX_ACTOR_JOBS_CACHE_ENTRIES = 1024
MAX_INCREMENTAL_CHANGELOG_ROWS = 50000
_INCREMENTAL_DIGEST_MIN_ROWS = -1
_ROW_LEVEL_TL_MAX_DIRTY_PER_SID = 64


# ============================================================================
# Binary-Safe UTF-8 / Surrogatepass & Canonical JSON Helpers
# ============================================================================


def sha256_utf8_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def sha256_utf8_bytes(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def decode_db_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "surrogatepass")
    return str(value)


def _naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _format_utc_iso(value: Any) -> str:
    if isinstance(value, datetime):
        utc_val = value.astimezone(timezone.utc) if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return utc_val.isoformat(timespec="microseconds")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def canonical_json_str(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_format_utc_iso,
    )


def canonical_json_bytes(value: Any) -> bytes:
    return canonical_json_str(value).encode("utf-8", "surrogatepass")


def json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


_PRESORTED_COMPACT_ENCODER = json.JSONEncoder(
    ensure_ascii=False,
    sort_keys=False,
    separators=(",", ":"),
    default=_format_utc_iso,
)


def _fast_utc_iso(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return f"{value.isoformat(timespec='microseconds')}+00:00"
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return value


def _sort_and_sanitize_json(value: Any) -> Any:
    if isinstance(value, str):
        return strip_ansi(value)
    if isinstance(value, list):
        return [_sort_and_sanitize_json(item) for item in value]
    if isinstance(value, dict):
        return {k: _sort_and_sanitize_json(value[k]) for k in sorted(value.keys())}
    return value


def _safe_loads_json_dict(raw: str | None) -> dict[str, Any]:
    if raw in (None, "", "{}"):
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ============================================================================
# Read-Only Repeatable Snapshot & Cross-Process Cache Fence
# ============================================================================


def begin_readonly_repeatable_snapshot(db: Session) -> None:
    """Begin a consistent read-only snapshot BEFORE the first SQL query on `db`."""
    conn = db.connection()
    dialect = conn.dialect.name
    if dialect == "postgresql":
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    elif dialect == "sqlite":
        raw_conn = conn.connection.dbapi_connection
        if raw_conn is not None and not getattr(raw_conn, "in_transaction", False):
            conn.exec_driver_sql("BEGIN")
        conn.exec_driver_sql("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()


@contextmanager
def open_readonly_snapshot_session(
    *,
    session_factory: Callable[[], Session],
    get_db_override: Callable[[], Any] | None = None,
):
    """Open a fresh short-lived DB Session, immediately start a read-only snapshot, and close on exit."""
    gen = None
    if get_db_override is not None:
        candidate = get_db_override()
        if hasattr(candidate, "__next__"):
            gen = candidate
            db: Session = next(gen)
        else:
            db = candidate
    else:
        db = session_factory()

    try:
        begin_readonly_repeatable_snapshot(db)
        yield db
    finally:
        try:
            db.rollback()
        except Exception:
            pass
        if gen is not None:
            try:
                next(gen)
            except StopIteration:
                pass
            except Exception:
                db.close()
        else:
            db.close()


@dataclass(frozen=True)
class SyncSnapshotMeta:
    has_phase2_schema: bool
    db_incarnation: str
    restore_id: str
    policy_fp: str
    primary_signing_key: bytes | None
    fernet: MultiFernet | None


@dataclass(frozen=True)
class SpaceAclSnapshotState:
    acl_epoch: int
    head_seq: int
    pruned_through_seq: int
    watermark_gc_floor_seq: int


@dataclass(frozen=True)
class CachedScopeEntry:
    sorted_authorized_ids: tuple[str, ...]
    all_space_authorized: bool
    authorized_ids_sha256: str
    scope_set_tag: bytes | None = None
    head_logical_digest: bytes | None = None
    cached_head_seq: int | None = None
    cached_org_tag: str | None = None
    cached_schema_token: tuple[Any, ...] | None = None
    cached_tx_marker: str | None = None
    visible_projects_read: tuple[str, ...] = ()
    visible_objectives: tuple[str, ...] = ()
    visible_responsibilities: tuple[str, ...] = ()
    visible_sessions_set: frozenset[str] = frozenset()
    visible_workers_in_snap: tuple[str, ...] = ()
    auth_sids_section_bytes: bytes = b""
    next_grant_expiry_utc: datetime | None = None


class _ActorJobsDigestCache:
    """Bounded LRU cache for per-actor visible job section bytes keyed by `(scope_cache_key, space_digest_key, jobs_gen)`."""

    def __init__(self, max_entries: int = MAX_ACTOR_JOBS_CACHE_ENTRIES) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(64, int(max_entries))
        self._entries: OrderedDict[tuple[Any, ...], tuple[frozenset[str], bytes]] = OrderedDict()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def get(self, key: tuple[Any, ...]) -> tuple[frozenset[str], bytes] | None:
        with self._lock:
            val = self._entries.get(key)
            if val is not None:
                self._entries.move_to_end(key)
            return val

    def put(self, key: tuple[Any, ...], val: tuple[frozenset[str], bytes]) -> None:
        with self._lock:
            self._entries[key] = val
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)


_TRIGGER_MARKER_CACHE_LOCK = threading.Lock()
_TRIGGER_MARKER_PROBE_CACHE: OrderedDict[tuple[Any, ...], bool] = OrderedDict()
_JOBS_GEN_LOCK = threading.Lock()
_NEXT_JOBS_GEN = 0


def _alloc_jobs_gen() -> int:
    global _NEXT_JOBS_GEN
    with _JOBS_GEN_LOCK:
        _NEXT_JOBS_GEN += 1
        return _NEXT_JOBS_GEN


class _InternalAuthorizedScopeCache:
    """Process-local LRU cache automatically fenced by (db_incarnation, restore_id)."""

    def __init__(self, max_entries: int = MAX_SCOPE_CACHE_ENTRIES) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(32, int(max_entries))
        self._entries: OrderedDict[tuple[Any, ...], CachedScopeEntry] = OrderedDict()
        self._by_prefix8: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        self._schema_probe_cache: dict[tuple[int, str, str], bool] = {}
        self._last_identity_by_engine: dict[int, tuple[str, str]] = {}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._by_prefix8.clear()
            self._schema_probe_cache.clear()
            self._last_identity_by_engine.clear()
        with _TRIGGER_MARKER_CACHE_LOCK:
            _TRIGGER_MARKER_PROBE_CACHE.clear()
        _ACTOR_JOBS_DIGEST_CACHE.clear()
        _SPACE_DIGEST_CACHE.clear()

    def fence_identity(self, engine_id: int, db_incarnation: str, restore_id: str) -> bool:
        """Verify `(db_incarnation, restore_id)`; if changed, wipe scope and schema caches immediately."""
        pair = (db_incarnation, restore_id)
        wiped = False
        with self._lock:
            prev = self._last_identity_by_engine.get(engine_id)
            if prev is not None and prev != pair:
                self._entries.clear()
                self._by_prefix8.clear()
                self._schema_probe_cache.clear()
                self._last_identity_by_engine[engine_id] = pair
                wiped = True
            else:
                self._last_identity_by_engine[engine_id] = pair
        if wiped:
            with _TRIGGER_MARKER_CACHE_LOCK:
                _TRIGGER_MARKER_PROBE_CACHE.clear()
            _ACTOR_JOBS_DIGEST_CACHE.clear()
            _SPACE_DIGEST_CACHE.clear()
        else:
            _SPACE_DIGEST_CACHE.fence_engine(engine_id, db_incarnation, restore_id)
        return wiped

    def has_prefix(self, prefix: tuple[Any, ...]) -> bool:
        plen = len(prefix)
        with self._lock:
            if plen == 8 and prefix in self._by_prefix8:
                return True
            return any(k[:plen] == prefix for k in self._entries.keys())

    def get_fast_by_prefix8(
        self,
        prefix8: tuple[Any, ...],
        *,
        eff_now: datetime,
        schema_token: tuple[Any, ...],
        tx_marker: str | None,
    ) -> tuple[tuple[Any, ...], CachedScopeEntry] | None:
        with self._lock:
            fkey = self._by_prefix8.get(prefix8)
            if fkey is None:
                return None
            entry = self._entries.get(fkey)
            if entry is None:
                self._by_prefix8.pop(prefix8, None)
                return None
            if entry.cached_schema_token != schema_token:
                return None
            if tx_marker is not None and entry.cached_tx_marker != tx_marker:
                return None
            if entry.next_grant_expiry_utc is not None and eff_now >= entry.next_grant_expiry_utc:
                return None
            self._entries.move_to_end(fkey)
            return fkey, entry

    def get(self, key: tuple[Any, ...]) -> CachedScopeEntry | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            return entry

    def put(self, key: tuple[Any, ...], entry: CachedScopeEntry) -> None:
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            if len(key) >= 8:
                self._by_prefix8[key[:8]] = key
            while len(self._entries) > self._max_entries:
                ev_k, _ = self._entries.popitem(last=False)
                if len(ev_k) >= 8 and self._by_prefix8.get(ev_k[:8]) == ev_k:
                    self._by_prefix8.pop(ev_k[:8], None)


@dataclass(frozen=True, slots=True)
class _SessionStub:
    space_id: str | None
    session_id: str
    backend: str


@dataclass(frozen=True, slots=True)
class _PermDigestRecord:
    permission_id: str
    session_id: str
    d32: bytes


@dataclass(frozen=True, slots=True)
class _JobDigestRecord:
    space_id: str | None
    job_id: str
    worker_id: str | None
    kind: str
    target_session_id: str | None
    workspace_root: str | None
    created_by: str | None
    payload_json: str
    cold_mask: int
    d32_creator: bytes
    d32_other: bytes
    row_version_sig: tuple[Any, ...] = ()
    needs_live_auth_recheck: bool = False


@dataclass(frozen=True, slots=True)
class _NotifDigestRecord:
    notification_id: str
    recipient_user_id: str
    session_id: str | None
    source_type: str
    source_id: str
    d32: bytes


@dataclass(frozen=True)
class _PgSpaceMvccState:
    agg6: tuple[tuple[int, int], ...]
    sess_h64: dict[str, int]
    tl_h64_by_sid: dict[str, dict[str, int]]
    tl_xor_by_sid: dict[str, int]
    perm_h64: dict[str, int]
    wrk_h64: dict[str, int]
    job_h64: dict[str, int]
    notif_h64: dict[str, int]


@dataclass(frozen=True)
class SpaceDigestSnapshot:
    head_seq: int
    schema_token: tuple[Any, ...]
    tx_marker: str | None
    sid_str_d32: dict[str, bytes]
    sessions_d32: dict[str, bytes]
    session_stubs: dict[str, _SessionStub]
    timeline_rows_by_sid: dict[str, dict[str, tuple[int, bytes]]]
    timeline_max_seq_by_sid: dict[str, int]
    timeline_d32_by_sid: dict[str, tuple[int, bytes]]
    total_tl_count: int
    pending_plan_exit_sids: frozenset[str]
    perms_by_id: dict[str, _PermDigestRecord]
    perm_ids_by_sid: dict[str, tuple[str, ...]]
    sorted_perms: tuple[_PermDigestRecord, ...]
    workers_d32: dict[str, bytes]
    jobs_gen: int
    has_dynamic_auth_jobs: bool
    jobs_by_id: dict[str, _JobDigestRecord]
    sorted_jobs: tuple[_JobDigestRecord, ...]
    notifs_by_id: dict[str, _NotifDigestRecord]
    notif_ids_by_uid: dict[str, tuple[str, ...]]
    notifs_by_uid: dict[str, tuple[_NotifDigestRecord, ...]]
    pg_mvcc: _PgSpaceMvccState | None = None

    @property
    def total_entities(self) -> int:
        return len(self.sessions_d32) + self.total_tl_count + len(self.jobs_by_id)


class _SpaceDigestCache:
    """Bounded process-local incremental Merkle digest cache keyed by `(engine_id, url, db_incarnation, restore_id, space_id)`."""

    def __init__(self, max_entries: int = MAX_SPACE_DIGEST_CACHE_ENTRIES) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(4, int(max_entries))
        self._entries: OrderedDict[
            tuple[int, str, str, str, str],
            tuple[SpaceDigestSnapshot | None, SpaceDigestSnapshot],
        ] = OrderedDict()
        self._key_locks: dict[tuple[int, str, str, str, str], threading.Lock] = {}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._key_locks.clear()

    def fence_engine(self, engine_id: int, db_incarnation: str, restore_id: str) -> None:
        with self._lock:
            stale_keys = [
                k
                for k in self._entries.keys()
                if k[0] == engine_id and (k[2] != db_incarnation or k[3] != restore_id)
            ]
            for k in stale_keys:
                self._entries.pop(k, None)
                self._key_locks.pop(k, None)

    def key_lock(self, key: tuple[int, str, str, str, str]) -> threading.Lock:
        with self._lock:
            lk = self._key_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._key_locks[key] = lk
            return lk

    def has_space(self, key: tuple[int, str, str, str, str]) -> bool:
        with self._lock:
            return key in self._entries

    def get_exact(
        self, key: tuple[int, str, str, str, str], head_seq: int
    ) -> SpaceDigestSnapshot | None:
        with self._lock:
            pair = self._entries.get(key)
            if pair is None:
                return None
            prev_s, latest_s = pair
            if latest_s.head_seq == head_seq:
                self._entries.move_to_end(key)
                return latest_s
            if prev_s is not None and prev_s.head_seq == head_seq:
                self._entries.move_to_end(key)
                return prev_s
            return None

    def get_latest(self, key: tuple[int, str, str, str, str]) -> SpaceDigestSnapshot | None:
        with self._lock:
            pair = self._entries.get(key)
            if pair is None:
                return None
            self._entries.move_to_end(key)
            return pair[1]

    def put(self, key: tuple[int, str, str, str, str], snap: SpaceDigestSnapshot) -> None:
        with self._lock:
            # Evict any older incarnation/restore_id entries for the same (engine_id, url, space_id)
            stale = [
                k
                for k in self._entries.keys()
                if k[0] == key[0]
                and k[1] == key[1]
                and k[4] == key[4]
                and (k[2] != key[2] or k[3] != key[3])
            ]
            for k in stale:
                self._entries.pop(k, None)
                self._key_locks.pop(k, None)

            existing = self._entries.get(key)
            if existing is None:
                self._entries[key] = (None, snap)
            elif snap.head_seq > existing[1].head_seq:
                self._entries[key] = (existing[1], snap)
            elif snap.head_seq == existing[1].head_seq:
                self._entries[key] = (existing[0], snap)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                evicted_key, _ = self._entries.popitem(last=False)
                self._key_locks.pop(evicted_key, None)

    def evict(self, key: tuple[int, str, str, str, str]) -> None:
        with self._lock:
            self._entries.pop(key, None)
            self._key_locks.pop(key, None)


_SPACE_DIGEST_CACHE = _SpaceDigestCache()
_ACTOR_JOBS_DIGEST_CACHE = _ActorJobsDigestCache()
_INTERNAL_SCOPE_CACHE = _InternalAuthorizedScopeCache()


def clear_phase2_sync_caches() -> None:
    _INTERNAL_SCOPE_CACHE.clear()
    _ACTOR_JOBS_DIGEST_CACHE.clear()
    _SPACE_DIGEST_CACHE.clear()
    with _SQLITE_P2_SCHEMA_CACHE_LOCK:
        _SQLITE_P2_SCHEMA_CACHE.clear()


register_sync_cache_invalidation_callback(clear_phase2_sync_caches)


def get_internal_authorized_scope_cache() -> _InternalAuthorizedScopeCache:
    return _INTERNAL_SCOPE_CACHE


def get_space_digest_cache() -> _SpaceDigestCache:
    return _SPACE_DIGEST_CACHE


def compute_policy_fingerprint(settings: Settings) -> str:
    payload = [
        sorted(settings.inference_only_worker_ids),
        bool(settings.organization_enabled),
    ]
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()[:32]


def _parse_signing_keys(raw_value: str | list[str] | None) -> list[bytes]:
    if not raw_value:
        return []
    parts: list[str] = []
    if isinstance(raw_value, list):
        for item in raw_value:
            for sub in str(item).split(","):
                cleaned = sub.strip().strip("'\"")
                if cleaned:
                    parts.append(cleaned)
    else:
        for sub in str(raw_value).split(","):
            cleaned = sub.strip().strip("'\"")
            if cleaned:
                parts.append(cleaned)
    out: list[bytes] = []
    for k in parts:
        kb = k.encode("ascii")
        # Validate Fernet key format
        Fernet(kb)
        out.append(kb)
    return out


_FERNET_CACHE_LOCK = threading.Lock()
_FERNET_CACHE: dict[str, tuple[list[bytes], MultiFernet]] = {}


def _get_cached_keys_and_fernet(raw_key: str) -> tuple[list[bytes], MultiFernet | None]:
    with _FERNET_CACHE_LOCK:
        hit = _FERNET_CACHE.get(raw_key)
        if hit is not None:
            return hit[0], hit[1]
    key_bytes_list = _parse_signing_keys(raw_key)
    if not key_bytes_list:
        return [], None
    mf = MultiFernet([Fernet(kb) for kb in key_bytes_list])
    with _FERNET_CACHE_LOCK:
        if len(_FERNET_CACHE) >= 64:
            _FERNET_CACHE.clear()
        _FERNET_CACHE[raw_key] = (key_bytes_list, mf)
    return key_bytes_list, mf


_SQLITE_P2_SCHEMA_CACHE_LOCK = threading.Lock()
_SQLITE_P2_SCHEMA_CACHE: OrderedDict[tuple[int, str, int], bool] = OrderedDict()


def _cached_has_phase2_changelog_schema(db: Session) -> bool:
    try:
        conn = db.connection()
        if conn.dialect.name == "sqlite":
            bind = db.get_bind()
            eng = getattr(bind, "engine", bind)
            schema_ver = int(conn.exec_driver_sql("PRAGMA schema_version").scalar() or 0)
            ckey = (id(eng), str(eng.url), schema_ver)
            with _SQLITE_P2_SCHEMA_CACHE_LOCK:
                hit = _SQLITE_P2_SCHEMA_CACHE.get(ckey)
                if hit is not None:
                    _SQLITE_P2_SCHEMA_CACHE.move_to_end(ckey)
                    return hit
            ok = has_phase2_changelog_schema(db)
            with _SQLITE_P2_SCHEMA_CACHE_LOCK:
                _SQLITE_P2_SCHEMA_CACHE[ckey] = ok
                _SQLITE_P2_SCHEMA_CACHE.move_to_end(ckey)
                while len(_SQLITE_P2_SCHEMA_CACHE) > 256:
                    _SQLITE_P2_SCHEMA_CACHE.popitem(last=False)
            return ok
    except Exception:
        pass
    return has_phase2_changelog_schema(db)


def load_sync_snapshot_meta_and_acl_state(
    db: Session,
    space_id: str,
    settings: Settings | None = None,
) -> tuple[SyncSnapshotMeta, SpaceAclSnapshotState]:
    """Read `(db_incarnation, restore_id, signing_key)` and `space_acl_state` in 1 query after schema probe."""
    eff_settings = settings or get_settings()
    policy_fp = compute_policy_fingerprint(eff_settings)
    bind = db.get_bind()
    engine_id = id(getattr(bind, "engine", bind))
    default_acl = SpaceAclSnapshotState(
        acl_epoch=1,
        head_seq=0,
        pruned_through_seq=0,
        watermark_gc_floor_seq=0,
    )

    if not _cached_has_phase2_changelog_schema(db):
        _INTERNAL_SCOPE_CACHE.fence_identity(engine_id, "", "")
        return (
            SyncSnapshotMeta(
                has_phase2_schema=False,
                db_incarnation="",
                restore_id="",
                policy_fp=policy_fp,
                primary_signing_key=None,
                fernet=None,
            ),
            default_acl,
        )

    rows = db.execute(
        text(
            "SELECT 's' AS kind, key AS k, value_json AS v, 0 AS e, 0 AS h, 0 AS p, 0 AS g "
            "FROM setting_entries "
            "WHERE scope_type = 'system' AND scope_id = 'global' "
            "AND key IN (:k1, :k2, :k3) "
            "UNION ALL "
            "SELECT 'a' AS kind, space_id AS k, '' AS v, acl_epoch AS e, head_seq AS h, "
            "pruned_through_seq AS p, watermark_gc_floor_seq AS g "
            "FROM space_acl_state WHERE space_id = :sp"
        ),
        {
            "k1": SYNC_DB_INCARNATION_SETTING,
            "k2": SYNC_RESTORE_ID_SETTING,
            "k3": SYNC_SIGNING_KEY_SETTING,
            "sp": space_id,
        },
    ).all()

    kv: dict[str, str] = {}
    acl_state = default_acl
    for r in rows:
        if str(r[0]) == "s":
            kv[str(r[1])] = str(r[2])
        elif str(r[0]) == "a":
            acl_state = SpaceAclSnapshotState(
                acl_epoch=int(r[3] or 1),
                head_seq=int(r[4] or 0),
                pruned_through_seq=int(r[5] or 0),
                watermark_gc_floor_seq=int(r[6] or 0),
            )

    raw_inc = loads_json(kv.get(SYNC_DB_INCARNATION_SETTING), "")
    raw_rest = loads_json(kv.get(SYNC_RESTORE_ID_SETTING), "")
    db_incarnation = str(raw_inc).strip() if isinstance(raw_inc, str) else ""
    restore_id = str(raw_rest).strip() if isinstance(raw_rest, str) else ""

    _INTERNAL_SCOPE_CACHE.fence_identity(engine_id, db_incarnation, restore_id)

    if not db_incarnation or not restore_id:
        return (
            SyncSnapshotMeta(
                has_phase2_schema=False,
                db_incarnation="",
                restore_id="",
                policy_fp=policy_fp,
                primary_signing_key=None,
                fernet=None,
            ),
            acl_state,
        )

    try:
        _ = UUID(hex=db_incarnation).bytes
        _ = UUID(hex=restore_id).bytes
    except ValueError:
        return (
            SyncSnapshotMeta(
                has_phase2_schema=False,
                db_incarnation="",
                restore_id="",
                policy_fp=policy_fp,
                primary_signing_key=None,
                fernet=None,
            ),
            acl_state,
        )

    try:
        if eff_settings.sync_signing_key and eff_settings.sync_signing_key.strip():
            key_bytes_list, fernet = _get_cached_keys_and_fernet(eff_settings.sync_signing_key)
        else:
            db_key_val = loads_json(kv.get(SYNC_SIGNING_KEY_SETTING), "")
            key_bytes_list, fernet = _get_cached_keys_and_fernet(str(db_key_val))
    except Exception:
        key_bytes_list, fernet = [], None

    if not key_bytes_list or fernet is None:
        return (
            SyncSnapshotMeta(
                has_phase2_schema=False,
                db_incarnation=db_incarnation,
                restore_id=restore_id,
                policy_fp=policy_fp,
                primary_signing_key=None,
                fernet=None,
            ),
            acl_state,
        )

    return (
        SyncSnapshotMeta(
            has_phase2_schema=True,
            db_incarnation=db_incarnation,
            restore_id=restore_id,
            policy_fp=policy_fp,
            primary_signing_key=key_bytes_list[0],
            fernet=fernet,
        ),
        acl_state,
    )


def load_sync_snapshot_meta(db: Session, settings: Settings | None = None) -> SyncSnapshotMeta:
    meta, _ = load_sync_snapshot_meta_and_acl_state(db, "", settings)
    return meta


def load_space_acl_state(db: Session, space_id: str) -> SpaceAclSnapshotState:
    row = db.execute(
        select(
            SpaceAclState.acl_epoch,
            SpaceAclState.head_seq,
            SpaceAclState.pruned_through_seq,
            SpaceAclState.watermark_gc_floor_seq,
        ).where(SpaceAclState.space_id == space_id)
    ).first()
    if row is None:
        return SpaceAclSnapshotState(
            acl_epoch=1,
            head_seq=0,
            pruned_through_seq=0,
            watermark_gc_floor_seq=0,
        )
    return SpaceAclSnapshotState(
        acl_epoch=int(row[0] or 1),
        head_seq=int(row[1] or 0),
        pruned_through_seq=int(row[2] or 0),
        watermark_gc_floor_seq=int(row[3] or 0),
    )


def compute_acl_token(
    *,
    primary_signing_key: bytes,
    db_incarnation: str,
    restore_id: str,
    policy_fp: str,
    space_id: str,
    actor_id: str,
    membership_role: str,
    authorized_ids_sha256: str,
) -> str:
    msg = canonical_json_bytes(
        [
            db_incarnation,
            restore_id,
            policy_fp,
            space_id,
            actor_id,
            membership_role,
            authorized_ids_sha256,
        ]
    )
    digest_hex = hmac.new(primary_signing_key, msg, hashlib.sha256).hexdigest()
    return "at2_" + digest_hex[:40]


# ============================================================================
# 122B -> 248-Char Binary Fernet Cursor Codec
# ============================================================================


@dataclass(frozen=True)
class UnpackedStreamCursor:
    version: int
    incarnation_bytes: bytes
    restore_id_bytes: bytes
    actor_id_tag: bytes
    space_id_tag: bytes
    seq: int
    flags: int
    scope_set_tag: bytes
    head_logical_digest: bytes

    @property
    def has_head_logical_digest(self) -> bool:
        return bool(self.flags & CURSOR_FLAG_HAS_HEAD_DIGEST)


def pack_stream_cursor(
    *,
    fernet: MultiFernet,
    db_incarnation: str,
    restore_id: str,
    actor_id: str,
    space_id: str,
    scanned_seq: int,
    has_head_digest: bool,
    scope_set_tag: bytes,
    head_logical_digest: bytes | None = None,
) -> str:
    if len(scope_set_tag) != 16:
        raise ValueError(f"scope_set_tag must be 16 bytes, got {len(scope_set_tag)}")
    flags = CURSOR_FLAG_HAS_HEAD_DIGEST if has_head_digest else 0
    if has_head_digest:
        if head_logical_digest is None or len(head_logical_digest) != 32:
            raise ValueError("32-byte head_logical_digest is required when flags bit0 is set")
        digest_bytes = head_logical_digest
    else:
        digest_bytes = b"\x00" * 32

    raw = CURSOR_STRUCT.pack(
        CURSOR_VERSION,
        UUID(hex=db_incarnation).bytes,
        UUID(hex=restore_id).bytes,
        sha256_utf8_bytes(actor_id)[:16],
        sha256_utf8_bytes(space_id)[:16],
        int(scanned_seq),
        flags,
        scope_set_tag,
        digest_bytes,
    )
    assert len(raw) == 122
    token = fernet.encrypt(raw).decode("ascii")
    assert len(token) == 248
    return token


def unpack_stream_cursor(
    token: str,
    *,
    fernet: MultiFernet,
    ttl_seconds: int = CURSOR_TTL_SECONDS,
) -> UnpackedStreamCursor | None:
    if not token:
        return None
    try:
        raw = fernet.decrypt(token.encode("ascii"), ttl=ttl_seconds)
    except (InvalidToken, ValueError, UnicodeEncodeError):
        return None
    if len(raw) != CURSOR_STRUCT.size:
        return None
    ver, inc_b, rest_b, actor_tag, space_tag, seq, flags, scope_tag, head_digest = CURSOR_STRUCT.unpack(raw)
    return UnpackedStreamCursor(
        version=int(ver),
        incarnation_bytes=inc_b,
        restore_id_bytes=rest_b,
        actor_id_tag=actor_tag,
        space_id_tag=space_tag,
        seq=int(seq),
        flags=int(flags),
        scope_set_tag=scope_tag,
        head_logical_digest=head_digest,
    )


# ============================================================================
# Actor Scope Context, `scope_set_tag`, & `compute_canonical_visible_digest`
# ============================================================================


@dataclass
class ActorScopeEvalContext:
    actor: Any
    space_id: str
    policy_fp: str
    org_enabled: bool
    now_utc: datetime
    snap: _ListingAccessSnapshot
    listing: _JobListingAccess
    sorted_visible_sessions: list[str]
    all_space_authorized: bool
    visible_sessions: set[str]
    visible_workers_read: set[str]
    visible_projects_read: set[str]
    visible_objectives: list[str]
    visible_responsibilities: list[str]
    actor_id_sha: str
    actor_uid: str | None
    actor_uid_sha: str | None
    visible_worker_sha256s: set[str]
    visible_project_sha256s: set[str]
    snap_worker_sha256s: set[str]
    inference_worker_sha256s: set[str]
    workers_by_sha256: dict[str, list[str]]
    all_nontombstoned_roots_by_worker: dict[str, list[str]]
    preloaded_space_sessions: list[AgentSession] | None = None
    org_sources_tag: str = "off"
    _visible_session_sha256s: set[str] | None = None
    _scope_cache_key: tuple[Any, ...] | None = None
    _auth_sids_section_bytes: bytes | None = None

    @property
    def visible_session_sha256s(self) -> set[str]:
        val = self._visible_session_sha256s
        if val is None:
            val = {sha256_utf8_hex(s) for s in self.sorted_visible_sessions}
            self._visible_session_sha256s = val
        return val

    def worker_sha_allowed(self, wid_sha: str, base_action: str, root: str | None) -> bool:
        candidates = self.workers_by_sha256.get(wid_sha)
        if not candidates:
            return False
        return any(self.snap.worker_allowed(w, base_action, root) for w in candidates)


def build_actor_scope_eval_context(
    db: Session,
    actor: Any,
    *,
    policy_fp: str,
    org_enabled: bool,
    now_utc: datetime | None = None,
    load_full_sessions: bool = False,
    verified_in_snapshot: bool = False,
) -> ActorScopeEvalContext:
    eff_now = _naive_utc(now_utc) or datetime.utcnow()
    space_id = str(actor.space_id)
    snap = _ListingAccessSnapshot(
        db,
        actor,
        "worker.read",
        now=eff_now,
        _verified_in_snapshot=verified_in_snapshot,
    )

    # Preload tombstones, project grants, workspace bindings, and org sources in ONE combined
    # UNION ALL query so GET /api/sync/inbox saves 3 SQL round-trips while keeping exact parity!
    union_parts = [
        "SELECT 't' AS k, session_id AS c1, '' AS c2, '' AS c3, '' AS c4, 0 AS v_int, "
        "CASE WHEN 0 = 1 THEN deleted_at ELSE NULL END AS ts_val "
        "FROM session_privacy_tombstones WHERE space_id = :sp"
    ]
    union_params: dict[str, Any] = {"sp": space_id}
    bind_params_list: list[Any] = []

    if getattr(actor, "actor_id", None):
        union_parts.append(
            "SELECT 'p' AS k, pg.project_id AS c1, pg.state AS c2, pg.capabilities_json AS c3, "
            "'' AS c4, pg.version AS v_int, wp.archived_at AS ts_val "
            "FROM project_grants pg "
            "JOIN work_projects wp ON wp.space_id = pg.space_id AND wp.project_id = pg.project_id "
            "WHERE pg.space_id = :sp AND pg.user_id = :uid"
        )
        union_params["uid"] = str(actor.actor_id)

    if snap._workers:
        union_parts.append(
            "SELECT 'b' AS k, wb.worker_id AS c1, wb.project_id AS c2, wb.workspace_root AS c3, "
            "wb.state AS c4, 0 AS v_int, CASE WHEN 0 = 1 THEN wb.created_at ELSE NULL END AS ts_val "
            "FROM workspace_bindings wb "
            "WHERE wb.space_id = :sp AND wb.worker_id IN :wids"
        )
        union_params["wids"] = list(snap._workers.keys())
        bind_params_list.append(bindparam("wids", expanding=True))

    if org_enabled:
        union_parts.append(
            "SELECT 'o' AS k, o.id AS c1, o.project_ids_json AS c2, '' AS c3, '' AS c4, "
            "0 AS v_int, CASE WHEN 0 = 1 THEN o.created_at ELSE NULL END AS ts_val "
            "FROM organization_objectives o WHERE o.space_id = :sp"
        )
        union_parts.append(
            "SELECT 'r' AS k, r.id AS c1, r.project_ids_json AS c2, '' AS c3, '' AS c4, "
            "0 AS v_int, CASE WHEN 0 = 1 THEN r.created_at ELSE NULL END AS ts_val "
            "FROM organization_responsibilities r WHERE r.space_id = :sp"
        )

    stmt = text(" UNION ALL ".join(union_parts))
    if bind_params_list:
        stmt = stmt.bindparams(*bind_params_list)
    combined_rows = db.execute(stmt, union_params).all()

    tombstoned_ids: set[str] = set()
    raw_org_rows: list[tuple[str, str, str]] = []
    snap._projects_loaded = True
    snap._bindings_loaded = True

    for crow in combined_rows:
        kind_tag = str(crow[0])
        if kind_tag == "t":
            if crow[1] is not None:
                tombstoned_ids.add(str(crow[1]))
        elif kind_tag == "p":
            pid = str(crow[1])
            p_state = str(crow[2])
            p_caps = str(crow[3] or "[]")
            p_ver = int(crow[5] or 1)
            raw_arch = crow[6]
            arch_dt: datetime | None
            if isinstance(raw_arch, datetime):
                arch_dt = raw_arch
            elif isinstance(raw_arch, str) and raw_arch.strip():
                try:
                    arch_dt = _naive_utc(datetime.fromisoformat(raw_arch.replace("Z", "+00:00")))
                except ValueError:
                    arch_dt = datetime(1970, 1, 1)
            elif raw_arch is not None:
                arch_dt = datetime(1970, 1, 1)
            else:
                arch_dt = None
            snap._project_scalars[pid] = (p_state, p_caps, arch_dt)
            snap._project_versions[pid] = p_ver
        elif kind_tag == "b":
            b_wid = str(crow[1])
            b_pid = str(crow[2])
            b_root = crow[3]
            b_state = str(crow[4])
            snap._bindings_by_worker.setdefault(b_wid, []).append((b_pid, b_root))
            snap._binding_rows.append((b_wid, b_pid, b_root, b_state))
            norm_bound = snap._normalized_parts(b_root) if isinstance(b_root, str) else None
            if norm_bound is None:
                snap._worker_has_invalid_binding.add(b_wid)
            else:
                btrie = snap._binding_tries_by_worker.get(b_wid)
                if btrie is None:
                    btrie = _BindingOverlapTrie()
                    snap._binding_tries_by_worker[b_wid] = btrie
                btrie.add(b_pid, norm_bound)
        elif kind_tag in ("o", "r"):
            raw_org_rows.append((kind_tag, str(crow[1]), str(crow[2] or "[]")))
    preloaded_full: list[AgentSession] | None = None
    if load_full_sessions:
        preloaded_full = (
            db.query(AgentSession)
            .filter(AgentSession.space_id == space_id)
            .order_by(AgentSession.session_id.asc())
            .all()
        )
        sess_rows = [
            (
                s.session_id,
                s.worker_id,
                s.workspace_root,
                s.mode,
                s.session_role,
                s.parent_session_id,
            )
            for s in preloaded_full
        ]
    else:
        sess_rows = db.execute(
            select(
                AgentSession.session_id,
                AgentSession.worker_id,
                AgentSession.workspace_root,
                AgentSession.mode,
                AgentSession.session_role,
                AgentSession.parent_session_id,
            ).where(AgentSession.space_id == space_id)
        ).all()

    snap.seed_session_roots_from_rows(sess_rows, tombstoned_ids)

    all_nontombstoned_roots_by_worker: dict[str, set[str]] = {}
    for s_row in sess_rows:
        sid, wid, s_root = s_row[0], s_row[1], s_row[2]
        if sid in tombstoned_ids or wid not in snap._workers:
            continue
        if isinstance(s_root, str) and s_root.strip():
            all_nontombstoned_roots_by_worker.setdefault(wid, set()).add(s_root.strip())

    # Compute visible sessions using exact _authorized_session_scope logic over already-fetched sess_rows
    worker_read_for_sess = set(snap.visible_worker_ids("session.read"))
    allow_open_ingest = True
    try:
        snap._ensure_action_role("session.read")
    except HTTPException:
        allow_open_ingest = False

    if not worker_read_for_sess and not allow_open_ingest:
        vis_list: list[str] = []
        all_space_auth = False
    elif not sess_rows:
        vis_list = []
        all_space_auth = True
    else:
        wid_root_cache: dict[tuple[str, str | None], bool] = {}
        has_subagents = any(r[4] == "subagent" or r[5] for r in sess_rows)
        by_id = {r[0]: r for r in sess_rows} if has_subagents else {}

        def _row_ok(rt: Any) -> bool:
            sid, wid, root, mode, _srole, _pid = rt
            if sid in tombstoned_ids:
                return False
            if mode == "open_ingest" and not (wid or "").strip():
                return allow_open_ingest
            if wid not in worker_read_for_sess:
                return False
            wr_key = (wid, root)
            allowed = wid_root_cache.get(wr_key)
            if allowed is None:
                allowed = snap.worker_allowed(wid, "session.read", root)
                wid_root_cache[wr_key] = allowed
            return allowed

        vis_list = []
        for rt in sess_rows:
            sid, _wid, _root, _mode, srole, parent_sid = rt
            if not _row_ok(rt):
                continue
            if srole == "subagent" or parent_sid:
                anc_ok = True
                visited = {sid}
                cur_pid = (parent_sid or "").strip()
                depth = 0
                while cur_pid:
                    if cur_pid in visited or depth >= 8:
                        anc_ok = False
                        break
                    visited.add(cur_pid)
                    depth += 1
                    if cur_pid in tombstoned_ids:
                        anc_ok = False
                        break
                    anc_row = by_id.get(cur_pid)
                    if anc_row is None:
                        break
                    if not _row_ok(anc_row):
                        anc_ok = False
                        break
                    cur_pid = (anc_row[5] or "").strip()
                if not anc_ok:
                    continue
            vis_list.append(sid)
        all_space_auth = (not tombstoned_ids) and (len(vis_list) == len(sess_rows))

    sorted_vis = sorted(vis_list)
    vis_set = set(sorted_vis)
    vis_workers_read = set(snap.visible_worker_ids("worker.read"))

    vis_projects_read = {
        pid for pid in snap._projects.keys() if snap.project_allowed(pid, "project.read")
    }

    if org_enabled:
        vis_objs = []
        vis_resps = []
        org_sig_parts: list[tuple[str, str, str]] = []
        for kind_tag, oid, pjson in raw_org_rows:
            org_sig_parts.append((kind_tag, oid, pjson))
            if vis_projects_read:
                pids = loads_json(pjson, [])
                if isinstance(pids, list) and pids and set(pids) <= vis_projects_read:
                    if kind_tag == "o":
                        vis_objs.append(oid)
                    else:
                        vis_resps.append(oid)
        org_sig_parts.sort()
        org_sources_tag = hashlib.sha256(canonical_json_bytes(org_sig_parts)).hexdigest()[:32]
    else:
        vis_objs, vis_resps = [], []
        org_sources_tag = "off"

    listing = _JobListingAccess(db, actor, vis_set, snapshot=snap)
    actor_uid = actor.user.id if actor.user is not None else None

    workers_by_sha: dict[str, list[str]] = {}
    snap_worker_shas: set[str] = set()
    inf_worker_shas: set[str] = set()
    for wid in snap._workers.keys():
        w_sha = sha256_utf8_hex(wid)
        snap_worker_shas.add(w_sha)
        workers_by_sha.setdefault(w_sha, []).append(wid)
        if snap.worker_inference_allowed(wid):
            inf_worker_shas.add(w_sha)

    return ActorScopeEvalContext(
        actor=actor,
        space_id=space_id,
        policy_fp=policy_fp,
        org_enabled=bool(org_enabled),
        now_utc=eff_now,
        snap=snap,
        listing=listing,
        sorted_visible_sessions=sorted_vis,
        all_space_authorized=all_space_auth,
        visible_sessions=vis_set,
        visible_workers_read=vis_workers_read,
        visible_projects_read=vis_projects_read,
        visible_objectives=sorted(vis_objs),
        visible_responsibilities=sorted(vis_resps),
        actor_id_sha=sha256_utf8_hex(actor.actor_id),
        actor_uid=actor_uid,
        actor_uid_sha=sha256_utf8_hex(actor_uid) if actor_uid is not None else None,
        visible_worker_sha256s={sha256_utf8_hex(w) for w in vis_workers_read},
        visible_project_sha256s={sha256_utf8_hex(p) for p in vis_projects_read},
        snap_worker_sha256s=snap_worker_shas,
        inference_worker_sha256s=inf_worker_shas,
        workers_by_sha256=workers_by_sha,
        all_nontombstoned_roots_by_worker={
            w: sorted(roots) for w, roots in all_nontombstoned_roots_by_worker.items()
        },
        preloaded_space_sessions=preloaded_full,
        org_sources_tag=org_sources_tag,
    )


def compute_scope_set_tag(
    db: Session,
    actor: Any,
    *,
    policy_fp: str = "",
    org_enabled: bool = False,
    now_utc: datetime | None = None,
    _ctx: ActorScopeEvalContext | None = None,
) -> bytes:
    """Compute the 16-byte SHA-256 prefix covering all 7 actor scope inputs (`v2.20` lines 204-212)."""
    ctx = _ctx or build_actor_scope_eval_context(
        db,
        actor,
        policy_fp=policy_fp,
        org_enabled=org_enabled,
        now_utc=now_utc,
    )
    snap = ctx.snap
    membership_role = (
        actor.space_membership.role
        if getattr(actor, "space_membership", None) is not None
        else (actor.space_role or "")
    )
    user_global_role = actor.user.role if getattr(actor, "user", None) is not None else None

    # 1) actor_identity
    actor_identity = [membership_role, user_global_role, ctx.policy_fp]

    # 2) sessions
    sessions_list = ctx.sorted_visible_sessions

    # 3) workers
    sorted_caps = sorted(WORKER_CAPABILITIES)
    workers_list = []
    for wid in sorted(snap._workers.keys()):
        worker, _grant = snap._workers[wid]
        unrestricted_bool = bool(snap._worker_unrestricted_roots.get(wid, True))
        reg_roots = list(snap._worker_raw_roots.get(wid, []))
        is_inf = bool(inference_only_worker(worker))
        allowed_actions = [act for act in sorted_caps if snap._worker_base_allowed(wid, act)]
        disc_roots = ctx.all_nontombstoned_roots_by_worker.get(wid, [])
        workers_list.append(
            [
                wid,
                unrestricted_bool,
                reg_roots,
                is_inf,
                allowed_actions,
                disc_roots,
            ]
        )

    # 4) worker_grants (loaded via WorkerGrant JOIN Worker in snap._workers)
    wg_rows = sorted(
        (grant for _worker, grant in snap._workers.values()),
        key=lambda g: (g.worker_id, g.worker_grant_id),
    )
    worker_grants_list = [
        [
            wg.worker_id,
            wg.state,
            canonical_json_str(loads_json(wg.capabilities_json, {})),
            int(wg.version or 1),
            bool(wg.expires_at is not None and _naive_utc(wg.expires_at) <= ctx.now_utc),
        ]
        for wg in wg_rows
    ]

    # 5) project_grants (joined with WorkProject)
    snap._ensure_projects_loaded()
    project_grants_list = [
        [
            pid,
            snap._project_scalars[pid][0],
            canonical_json_str(loads_json(snap._project_scalars[pid][1], {})),
            int(snap._project_versions.get(pid, 1)),
            bool(snap._project_scalars[pid][2] is not None),
        ]
        for pid in sorted(snap._project_scalars.keys())
    ]

    # 6) workspace_bindings (ALL states 'active' AND 'disabled' on snap._workers!)
    snap._ensure_bindings_loaded()
    workspace_bindings_list = [
        list(item) for item in sorted(snap._binding_rows)
    ]

    # 7) org
    org_list = [
        bool(ctx.org_enabled),
        ctx.visible_objectives,
        ctx.visible_responsibilities,
    ]

    envelope = {
        "actor_identity": actor_identity,
        "sessions": sessions_list,
        "workers": workers_list,
        "worker_grants": worker_grants_list,
        "project_grants": project_grants_list,
        "workspace_bindings": workspace_bindings_list,
        "org": org_list,
    }
    return hashlib.sha256(canonical_json_bytes(envelope)).digest()[:16]


def _canonical_session_logical_dict(session: AgentSession) -> dict[str, Any]:
    """Zero-utcnow(), zero-ORM-dirtying logical session dictionary (`v2.20` line 217)."""
    clone = SimpleNamespace(
        space_id=session.space_id,
        session_id=session.session_id,
        backend=session.backend,
        worker_id=session.worker_id,
        workspace_root=session.workspace_root,
        project_name=session.project_name,
        namespace=session.namespace,
        mode=session.mode,
        runtime_session_ref=session.runtime_session_ref,
        status=session.status,
        session_role=getattr(session, "session_role", None) or "primary",
        parent_session_id=getattr(session, "parent_session_id", None),
        subagent_role=getattr(session, "subagent_role", None),
        execution_status=session.execution_status,
        execution_status_source=session.execution_status_source,
        execution_status_seq=session.execution_status_seq,
        execution_status_observed_at=session.execution_status_observed_at,
        attention_status=session.attention_status,
        attention_reason=session.attention_reason,
        attention_revision=session.attention_revision,
        attention_changed_at=session.attention_changed_at,
        title=session.title,
        display_title=session.display_title,
        custom_title=session.custom_title,
        heuristic_title=session.heuristic_title,
        llm_title=session.llm_title,
        activity_summary=session.activity_summary,
        last_message=session.last_message,
        last_activity_at=session.last_activity_at,
        last_role=session.last_role,
        controls_json=session.controls_json,
        runtime_metadata_json=session.runtime_metadata_json,
        metadata_json=session.metadata_json,
        archived_at=session.archived_at,
        updated_at=session.updated_at,
    )
    if int(clone.execution_status_seq or 0) == 0 or not clone.execution_status:
        anchor_at = clone.execution_status_observed_at or clone.updated_at or datetime(1970, 1, 1)
        set_session_status(clone, clone.status or "ready", source="legacy", at=anchor_at)
    return session_out(clone)


def _canonical_job_logical_dict(
    job: Job,
    *,
    payload_json: str,
    result_text: str | None,
    error_text: str | None,
    reader_id: str | None,
) -> dict[str, Any]:
    """Zero-utcnow() logical `job_out` projection using persisted `body_pruned_at is not None` (`v2.20` line 221)."""
    raw_payload = _safe_loads_json_dict(payload_json)
    job_dict = getattr(job, "__dict__", None)
    is_pruned_at = (
        job_dict.get("body_pruned_at") is not None
        if isinstance(job_dict, dict)
        else getattr(job, "body_pruned_at", None) is not None
    )
    expired_file_body = bool(job.kind in FILE_JOB_KINDS and is_pruned_at)
    effective_session_role = (
        str(raw_payload.get("session_role")).strip()
        if raw_payload.get("session_role")
        else None
    )
    effective_subagent_role = (
        str(raw_payload.get("subagent_role")).strip()
        if raw_payload.get("subagent_role")
        else None
    )
    hide_file_body = job.kind.startswith("file_") and (not reader_id or reader_id != job.created_by)
    try:
        if expired_file_body:
            raw_payload, _ = _strip_body(raw_payload)
        payload = redact_payload(raw_payload)
        if hide_file_body:
            payload = _file_job_payload_metadata(payload)
        # Ensure payload can be canonically serialized without hitting Python recursion limits
        canonical_json_str(payload)
    except (ValueError, TypeError, RecursionError):
        payload = {}
    queue_reason, queue_reason_text = _job_queue_reason(job, payload)
    if hide_file_body:
        out_result: str | None = None
    elif expired_file_body:
        out_result = _redacted_expired_file_result_text(result_text)
    elif result_text is not None:
        out_result = strip_ansi(result_text or "")
    else:
        out_result = None

    if (hide_file_body or expired_file_body) and error_text:
        out_error: str | None = "Workspace file operation failed"
    elif error_text is not None:
        out_error = strip_ansi(error_text or "")
    else:
        out_error = None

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
        "result_text": out_result,
        "error_text": out_error,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


def _item_d32(value: Any) -> bytes:
    return hashlib.sha256(canonical_json_bytes(value)).digest()


def _cached_str_or_null_json(val: str | None, str_cache: dict[str, str]) -> str:
    if val is None:
        return "null"
    hit = str_cache.get(val)
    if hit is not None:
        return hit
    enc = _json_encode_basestring(val)
    if len(str_cache) < 4096:
        str_cache[val] = enc
    return enc


def _cached_ts_json_token(val: Any, ts_cache: dict[Any, str]) -> str:
    if val is None:
        return "null"
    hit = ts_cache.get(val)
    if hit is not None:
        return hit
    if isinstance(val, datetime):
        iso_s = _fast_utc_iso(val)
    elif isinstance(val, str):
        dt = datetime.fromisoformat(val)
        iso_s = _fast_utc_iso(dt)
    else:
        iso_s = _format_utc_iso(val)
    tok = f'"{iso_s}"'
    if len(ts_cache) < 4096:
        ts_cache[val] = tok
    return tok


def _cached_tl_payload_json_token(raw_payload: str | None, payload_cache: dict[str, str]) -> str:
    if not raw_payload or raw_payload == "{}":
        return "{}"
    hit = payload_cache.get(raw_payload)
    if hit is not None:
        return hit
    try:
        parsed_p = json.loads(raw_payload)
        tok = canonical_json_str(sanitize_text(parsed_p))
    except (ValueError, TypeError, RecursionError):
        tok = "{}"
    if len(payload_cache) < 4096:
        payload_cache[raw_payload] = tok
    return tok


def _timeline_tuple_d32(
    sp_id: str | None,
    sid: str,
    seq: int,
    item_type: str | None,
    role: str | None,
    raw_text: str | None,
    tool_call_id: str | None,
    tool_name: str | None,
    status: str | None,
    raw_payload: str | None,
    created_at: Any,
    updated_at: Any,
    *,
    payload_cache: dict[str, str],
    str_cache: dict[str, str],
    ts_cache: dict[Any, str],
) -> bytes:
    """Zero-dict-allocation, zero-datetime-reparse 32-byte digest 100% byte-identical to `_item_d32(timeline_item_out(row))`."""
    c_tok = _cached_ts_json_token(created_at, ts_cache)
    it_tok = _cached_str_or_null_json(item_type, str_cache)
    p_tok = _cached_tl_payload_json_token(raw_payload, payload_cache)
    r_tok = _cached_str_or_null_json(role, str_cache)
    sid_tok = _cached_str_or_null_json(sid, str_cache)
    sp_tok = _cached_str_or_null_json(sp_id, str_cache)
    st_tok = _cached_str_or_null_json(status, str_cache)
    txt_tok = _json_encode_basestring(strip_ansi(raw_text or ""))
    tcid_tok = _cached_str_or_null_json(tool_call_id, str_cache)
    tn_tok = _cached_str_or_null_json(tool_name, str_cache)
    u_tok = _cached_ts_json_token(updated_at, ts_cache)
    json_s = (
        f'{{"created_at":{c_tok},"item_type":{it_tok},"payload":{p_tok},'
        f'"role":{r_tok},"seq":{seq},"session_id":{sid_tok},"space_id":{sp_tok},'
        f'"status":{st_tok},"text":{txt_tok},"tool_call_id":{tcid_tok},'
        f'"tool_name":{tn_tok},"updated_at":{u_tok}}}'
    )
    return hashlib.sha256(json_s.encode("utf-8", "surrogatepass")).digest()


def _timeline_row_d32(
    row: Any,
    payload_cache: dict[str, str] | None = None,
    str_cache: dict[str, str] | None = None,
    ts_cache: dict[Any, str] | None = None,
) -> bytes:
    """Fast 32-byte digest 100% byte-identical to `_item_d32(timeline_item_out(row))`."""
    return _timeline_tuple_d32(
        row.space_id,
        row.session_id,
        row.seq,
        row.item_type,
        row.role,
        row.text,
        row.tool_call_id,
        row.tool_name,
        row.status,
        row.payload_json,
        row.created_at,
        row.updated_at,
        payload_cache=payload_cache if payload_cache is not None else {},
        str_cache=str_cache if str_cache is not None else {},
        ts_cache=ts_cache if ts_cache is not None else {},
    )


def _hash_sqlite_timeline_cursor_single_sid(
    raw_db: Any,
    *,
    space_id: str,
    sid: str,
    payload_cache: dict[str, str],
    str_cache: dict[str, str],
    ts_cache: dict[Any, str],
) -> tuple[int, int, bytes] | None:
    """Hash one session in sequence order inside the current SQLite snapshot."""
    sp_tok = _cached_str_or_null_json(space_id, str_cache)
    sid_tok = _cached_str_or_null_json(sid, str_cache)
    s_get = str_cache.get
    t_get = ts_cache.get
    p_get = payload_cache.get
    enc_str = _json_encode_basestring
    sha256_fn = hashlib.sha256

    def template(values: tuple[Any, ...]) -> tuple[str, str, str]:
        raw_c, raw_u, raw_it, raw_ro, raw_st, raw_tc, raw_tn, raw_p = values
        c_tok = "null" if raw_c is None else (t_get(raw_c) or _cached_ts_json_token(raw_c, ts_cache))
        if raw_u is None:
            u_tok = "null"
        elif raw_u == raw_c:
            u_tok = c_tok
        else:
            u_tok = t_get(raw_u) or _cached_ts_json_token(raw_u, ts_cache)
        it_tok = "null" if raw_it is None else (s_get(raw_it) or _cached_str_or_null_json(raw_it, str_cache))
        r_tok = "null" if raw_ro is None else (s_get(raw_ro) or _cached_str_or_null_json(raw_ro, str_cache))
        st_tok = "null" if raw_st is None else (s_get(raw_st) or _cached_str_or_null_json(raw_st, str_cache))
        tcid_tok = "null" if raw_tc is None else (s_get(raw_tc) or _cached_str_or_null_json(raw_tc, str_cache))
        tn_tok = "null" if raw_tn is None else (s_get(raw_tn) or _cached_str_or_null_json(raw_tn, str_cache))
        p_tok = "{}" if (not raw_p or raw_p == "{}") else (p_get(raw_p) or _cached_tl_payload_json_token(raw_p, payload_cache))

        p_str = f'{{"created_at":{c_tok},"item_type":{it_tok},"payload":{p_tok},"role":{r_tok},"seq":'
        m_str = f',"session_id":{sid_tok},"space_id":{sp_tok},"status":{st_tok},"text":'
        s_str = f',"tool_call_id":{tcid_tok},"tool_name":{tn_tok},"updated_at":{u_tok}}}'
        return p_str, m_str, s_str

    # All queries share the read-only snapshot. The unique (space, session, seq)
    # key allows switching to full rows without losing or duplicating a message.
    columns = "created_at, updated_at, item_type, role, status, tool_call_id, tool_name, payload_json"
    scope = " FROM agent_timeline WHERE space_id = ? AND session_id = ?"
    args = (space_id, sid)
    digests: list[bytes] = []
    add = digests.append
    templates: dict[tuple[Any, ...], tuple[str, str, str]] = {}
    full = "SELECT seq, text, " + columns + scope
    if raw_db.in_transaction:
        first = raw_db.execute("SELECT " + columns + scope + " ORDER BY seq LIMIT 1", args).fetchone()
        if first is None:
            return None
        prefix, middle, suffix = template(first)
        # Compare all fields, including NULLs, without decoding another eight
        # strings per event in a homogeneous batch. BINARY also covers databases
        # with a legacy case-insensitive text collation.
        same = ", ".join(name + " COLLATE BINARY" for name in columns.split(", "))
        compact = raw_db.execute(
            "SELECT seq, text, (" + same + ") IS (?,?,?,?,?,?,?,?)" + scope + " ORDER BY seq",
            (*first, *args),
        )
        for seq, body, matches in compact:
            if not matches:
                compact.close()
                break
            body = body or ""
            if "[" in body and ("\x1b" in body or "m" in body):
                body = strip_ansi(body)
            add(sha256_fn(f"{prefix}{seq}{middle}{enc_str(body)}{suffix}".encode("utf-8", "surrogatepass")).digest())
        else:
            return (len(digests), seq, b"".join(digests)) if digests else None
        templates[first] = (prefix, middle, suffix)
        rows = raw_db.execute(full + " AND seq >= ? ORDER BY seq", (*args, seq))
    else:
        # A one-statement scan keeps a consistent view for callers without
        # an explicit SQLite snapshot.
        rows = raw_db.execute(full + " ORDER BY seq", args)
    for row in rows:
        seq = row[0]
        key = row[2:]
        tokens = templates.get(key)
        if tokens is None:
            tokens = template(key)
            if len(templates) < 2048:
                templates[key] = tokens
        prefix, middle, suffix = tokens
        text_token = enc_str(strip_ansi(row[1] or ""))
        add(sha256_fn(f"{prefix}{seq}{middle}{text_token}{suffix}".encode("utf-8", "surrogatepass")).digest())
    return (len(digests), seq, b"".join(digests)) if digests else None


def _section_bytes_d32(tag: str, count: int, d32_chunks: Iterable[bytes]) -> bytes:
    return f"#{tag}:{count}\n".encode("ascii") + b"".join(d32_chunks)


def _feed_section_d32(
    hasher: Any,
    tag: str,
    count: int,
    d32_chunks: Iterable[bytes],
) -> None:
    hasher.update(f"#{tag}:{count}\n".encode("ascii"))
    joined = b"".join(d32_chunks)
    if joined:
        hasher.update(joined)


def _worker_d32(worker: Worker) -> bytes:
    return _item_d32({k: v for k, v in worker_out(worker).items() if k != "last_heartbeat_at"})


def _build_job_auth_payload_excerpt(p_txt: str | None) -> tuple[str, bool]:
    try:
        parsed = _load_job_payload_object_or_deny(p_txt)
    except HTTPException:
        return "\x00", False
    if not parsed:
        return "{}", False
    excerpt: dict[str, Any] = {}
    for top_k in (
        "target_session_id",
        "session_id",
        "source_session_id",
        "workspace_root",
        "handoff_authorization",
    ):
        if top_k in parsed:
            excerpt[top_k] = parsed[top_k]
    controls = parsed.get("controls")
    if isinstance(controls, Mapping) and "extra_workspace_dirs" in controls:
        excerpt["controls"] = {"extra_workspace_dirs": controls["extra_workspace_dirs"]}
    wexec = parsed.get("work_execution")
    has_wexec = isinstance(wexec, dict)
    if has_wexec:
        excerpt["work_execution"] = {"run_id": wexec.get("run_id")} if "run_id" in wexec else {}
    has_hauth = bool(parsed.get("handoff_authorization"))
    if not excerpt:
        return "{}", False
    try:
        return json_compact(excerpt), (has_hauth or has_wexec)
    except (ValueError, TypeError, RecursionError):
        return "\x00", False


def _job_row_version_sig(job: Job, has_blobs_cols: bool) -> tuple[Any, ...]:
    j_dict = getattr(job, "__dict__", None) or {}
    cm = int(j_dict.get("cold_mask") or 0) if has_blobs_cols else 0
    return (
        job.space_id,
        job.job_id,
        job.kind,
        job.target_session_id,
        job.worker_id,
        job.backend,
        job.workspace_root,
        job.namespace,
        job.priority,
        job.status,
        job.created_by,
        job.claimed_at,
        job.completed_at,
        j_dict.get("body_pruned_at") if has_blobs_cols else None,
        job.created_at,
        job.updated_at,
        cm,
        int(j_dict.get("body_version") or 1) if has_blobs_cols else 1,
        int(j_dict.get("logical_revision") or 1) if has_blobs_cols else 1,
        None if (cm & 1) else job.payload_json,
        None if (cm & 2) else job.result_text,
        None if (cm & 4) else job.error_text,
    )


def _build_job_digest_record(
    job: Job,
    *,
    p_txt: str,
    r_txt: str | None,
    e_txt: str | None,
    has_blobs_cols: bool = True,
) -> _JobDigestRecord:
    auth_excerpt, has_dyn = _build_job_auth_payload_excerpt(p_txt)
    needs_live = bool(
        has_dyn and (job.kind == "session_fork" or "work_execution" in auth_excerpt)
    )
    if job.kind.startswith("file_") and job.created_by:
        d32_creator = _item_d32(
            _canonical_job_logical_dict(
                job,
                payload_json=p_txt,
                result_text=r_txt,
                error_text=e_txt,
                reader_id=job.created_by,
            )
        )
        d32_other = _item_d32(
            _canonical_job_logical_dict(
                job,
                payload_json=p_txt,
                result_text=r_txt,
                error_text=e_txt,
                reader_id="",
            )
        )
    else:
        d32_creator = _item_d32(
            _canonical_job_logical_dict(
                job,
                payload_json=p_txt,
                result_text=r_txt,
                error_text=e_txt,
                reader_id=None,
            )
        )
        d32_other = d32_creator
    return _JobDigestRecord(
        space_id=job.space_id,
        job_id=job.job_id,
        worker_id=job.worker_id,
        kind=job.kind,
        target_session_id=job.target_session_id,
        workspace_root=job.workspace_root,
        created_by=job.created_by,
        payload_json=auth_excerpt,
        cold_mask=0,
        d32_creator=d32_creator,
        d32_other=d32_other,
        row_version_sig=_job_row_version_sig(job, has_blobs_cols),
        needs_live_auth_recheck=needs_live,
    )


_SESSION_SELECT_COLS = (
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
    AgentSession.runtime_metadata_json,
    AgentSession.metadata_json,
    AgentSession.archived_at,
    AgentSession.updated_at,
)

_TIMELINE_SELECT_COLS = (
    AgentTimeline.id,
    AgentTimeline.space_id,
    AgentTimeline.session_id,
    AgentTimeline.seq,
    AgentTimeline.item_type,
    AgentTimeline.role,
    AgentTimeline.text,
    AgentTimeline.tool_call_id,
    AgentTimeline.tool_name,
    AgentTimeline.status,
    AgentTimeline.payload_json,
    AgentTimeline.created_at,
    AgentTimeline.updated_at,
)

_NOTIF_SELECT_COLS = (
    NotificationRecord.notification_id,
    NotificationRecord.recipient_user_id,
    NotificationRecord.notification_type,
    NotificationRecord.source_type,
    NotificationRecord.source_id,
    NotificationRecord.session_id,
    NotificationRecord.title,
    NotificationRecord.body,
    NotificationRecord.severity,
    NotificationRecord.status,
    NotificationRecord.created_at,
    NotificationRecord.updated_at,
    NotificationRecord.delivered_at,
    NotificationRecord.read_at,
    NotificationRecord.acknowledged_at,
    NotificationRecord.dismissed_at,
)


def _detach_tl_for_plan_exit(row: Any) -> SimpleNamespace:
    return SimpleNamespace(
        item_type=row.item_type,
        role=row.role,
        text=row.text,
        payload_json=row.payload_json,
        created_at=row.created_at,
        seq=row.seq,
    )


def _space_digest_cache_key(
    db: Session,
    meta: SyncSnapshotMeta,
    space_id: str,
) -> tuple[int, str, str, str, str]:
    bind = db.get_bind()
    engine = getattr(bind, "engine", bind)
    return (id(engine), str(engine.url), meta.db_incarnation, meta.restore_id, space_id)


def _probe_db_freshness_state(db: Session) -> tuple[bool, tuple[Any, ...], str | None]:
    """Return `(v221_triggers_active, schema_token, tx_marker)` using pure read-only catalog/header checks."""
    conn = db.connection()
    bind = db.get_bind()
    engine = getattr(bind, "engine", bind)
    eng_id = id(engine)
    url_str = str(engine.url)
    dialect = conn.dialect.name

    if dialect == "sqlite":
        schema_ver = int(conn.exec_driver_sql("PRAGMA schema_version").scalar() or 0)
        probe_key = ("sqlite", eng_id, url_str, schema_ver)
        with _TRIGGER_MARKER_CACHE_LOCK:
            cached_ok = _TRIGGER_MARKER_PROBE_CACHE.get(probe_key)
            if cached_ok is not None:
                _TRIGGER_MARKER_PROBE_CACHE.move_to_end(probe_key)
        if cached_ok is None:
            cnt = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM sqlite_master "
                        "WHERE type = 'trigger' AND name LIKE 'trg_ah_p2_%' AND sql LIKE :mk"
                    ),
                    {"mk": f"%{PHASE2_DDL_MARKER}%"},
                ).scalar()
                or 0
            )
            cached_ok = cnt == 42
            with _TRIGGER_MARKER_CACHE_LOCK:
                _TRIGGER_MARKER_PROBE_CACHE[probe_key] = cached_ok
                _TRIGGER_MARKER_PROBE_CACHE.move_to_end(probe_key)
                while len(_TRIGGER_MARKER_PROBE_CACHE) > 256:
                    _TRIGGER_MARKER_PROBE_CACHE.popitem(last=False)
        return cached_ok, ("sqlite", schema_ver, PHASE2_DDL_MARKER), None

    if dialect == "postgresql":
        row = conn.execute(
            text(
                "SELECT "
                "  current_setting('session_replication_role'), "
                "  (SELECT COUNT(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "   WHERE c.relnamespace = current_schema()::regnamespace "
                "   AND t.tgname LIKE 'trg_ah_p2_%' AND t.tgenabled IN ('O', 'A')), "
                "  (SELECT COALESCE(MAX(t.oid::bigint), 0) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "   WHERE c.relnamespace = current_schema()::regnamespace "
                "   AND t.tgname LIKE 'trg_ah_p2_%'), "
                "  pg_current_snapshot()::text"
            )
        ).first()
        rep_role = str(row[0] or "") if row is not None else ""
        enabled_cnt = int(row[1] or 0) if row is not None else 0
        max_tg_oid = int(row[2] or 0) if row is not None else 0
        pg_snap_txt = str(row[3] or "") if row is not None else ""
        probe_key = ("pg", eng_id, url_str, max_tg_oid)
        with _TRIGGER_MARKER_CACHE_LOCK:
            fn_ok = _TRIGGER_MARKER_PROBE_CACHE.get(probe_key)
            if fn_ok is not None:
                _TRIGGER_MARKER_PROBE_CACHE.move_to_end(probe_key)
        if fn_ok is None:
            fn_cnt = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM pg_proc p "
                        "JOIN pg_namespace n ON n.oid = p.pronamespace "
                        "WHERE n.nspname = current_schema() AND p.proname LIKE 'fn_ah_p2_%' "
                        "AND POSITION(:mk IN p.prosrc) > 0"
                    ),
                    {"mk": PHASE2_DDL_MARKER},
                ).scalar()
                or 0
            )
            fn_ok = fn_cnt == 14
            with _TRIGGER_MARKER_CACHE_LOCK:
                _TRIGGER_MARKER_PROBE_CACHE[probe_key] = fn_ok
                _TRIGGER_MARKER_PROBE_CACHE.move_to_end(probe_key)
                while len(_TRIGGER_MARKER_PROBE_CACHE) > 256:
                    _TRIGGER_MARKER_PROBE_CACHE.popitem(last=False)
        ok = rep_role == "origin" and enabled_cnt == 42 and fn_ok
        return ok, ("pg", max_tg_oid, enabled_cnt, PHASE2_DDL_MARKER), pg_snap_txt

    return False, (dialect,), None


_PG_SESSION_MVCC_H64_EXPR = "hashtextextended(json_build_array(id, session_id, xmin::text, ctid::text)::text, 101)::bigint"
_PG_TIMELINE_MVCC_H64_EXPR = "hashtextextended(json_build_array(id, session_id, seq, xmin::text, ctid::text)::text, 102)::bigint"
_PG_PERM_MVCC_H64_EXPR = "hashtextextended(json_build_array(id, permission_id, xmin::text, ctid::text)::text, 103)::bigint"
_PG_WORKER_MVCC_H64_EXPR = (
    "hashtextextended("
    "json_build_array("
    "id, space_id, worker_id, machine_name, os, connection_mode, transport_state, "
    "worker_version, reachable_backends_json, workspace_roots_json, capabilities_json, "
    "status, max_concurrent_jobs, job_poll_interval_seconds, heartbeat_interval_seconds"
    ")::text, "
    "104)::bigint"
)
_PG_JOB_MVCC_H64_EXPR = "hashtextextended(json_build_array(id, job_id, xmin::text, ctid::text)::text, 105)::bigint"
_PG_NOTIF_MVCC_H64_EXPR = "hashtextextended(json_build_array(id, notification_id, xmin::text, ctid::text)::text, 106)::bigint"


def _pg_query_space_mvcc_agg6(conn: Any, space_id: str) -> tuple[tuple[int, int], ...]:
    row = conn.execute(
        text(
            "SELECT "
            f"  (SELECT COALESCE(BIT_XOR({_PG_SESSION_MVCC_H64_EXPR}), 0)::bigint FROM agent_sessions WHERE space_id = :sp), "
            "  (SELECT COUNT(*) FROM agent_sessions WHERE space_id = :sp), "
            f"  (SELECT COALESCE(BIT_XOR({_PG_TIMELINE_MVCC_H64_EXPR}), 0)::bigint FROM agent_timeline WHERE space_id = :sp), "
            "  (SELECT COUNT(*) FROM agent_timeline WHERE space_id = :sp), "
            f"  (SELECT COALESCE(BIT_XOR({_PG_PERM_MVCC_H64_EXPR}), 0)::bigint FROM agent_permissions WHERE space_id = :sp), "
            "  (SELECT COUNT(*) FROM agent_permissions WHERE space_id = :sp), "
            f"  (SELECT COALESCE(BIT_XOR({_PG_WORKER_MVCC_H64_EXPR}), 0)::bigint FROM workers WHERE space_id = :sp), "
            "  (SELECT COUNT(*) FROM workers WHERE space_id = :sp), "
            f"  (SELECT COALESCE(BIT_XOR({_PG_JOB_MVCC_H64_EXPR}), 0)::bigint FROM jobs WHERE space_id = :sp), "
            "  (SELECT COUNT(*) FROM jobs WHERE space_id = :sp), "
            f"  (SELECT COALESCE(BIT_XOR({_PG_NOTIF_MVCC_H64_EXPR}), 0)::bigint FROM notification_records WHERE space_id = :sp), "
            "  (SELECT COUNT(*) FROM notification_records WHERE space_id = :sp)"
        ),
        {"sp": space_id},
    ).first()
    if row is None:
        return ((0, 0), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0))
    return (
        (int(row[0] or 0), int(row[1] or 0)),
        (int(row[2] or 0), int(row[3] or 0)),
        (int(row[4] or 0), int(row[5] or 0)),
        (int(row[6] or 0), int(row[7] or 0)),
        (int(row[8] or 0), int(row[9] or 0)),
        (int(row[10] or 0), int(row[11] or 0)),
    )


def _pg_build_full_mvcc_state(conn: Any, space_id: str) -> _PgSpaceMvccState:
    sess_h64: dict[str, int] = {}
    sess_xor = 0
    for r in conn.execute(
        text(
            f"SELECT session_id, {_PG_SESSION_MVCC_H64_EXPR} "
            "FROM agent_sessions WHERE space_id = :sp"
        ),
        {"sp": space_id},
    ):
        h = int(r[1])
        sess_h64[str(r[0])] = h
        sess_xor ^= h

    tl_h64_by_sid: dict[str, dict[str, int]] = {}
    tl_xor_by_sid: dict[str, int] = {}
    tl_xor = 0
    tl_cnt = 0
    for r in conn.execute(
        text(
            f"SELECT session_id, id, {_PG_TIMELINE_MVCC_H64_EXPR} "
            "FROM agent_timeline WHERE space_id = :sp"
        ),
        {"sp": space_id},
    ):
        sid = str(r[0])
        tid = str(r[1])
        h = int(r[2])
        smap = tl_h64_by_sid.get(sid)
        if smap is None:
            smap = {}
            tl_h64_by_sid[sid] = smap
        smap[tid] = h
        tl_xor_by_sid[sid] = tl_xor_by_sid.get(sid, 0) ^ h
        tl_xor ^= h
        tl_cnt += 1

    perm_h64: dict[str, int] = {}
    perm_xor = 0
    for r in conn.execute(
        text(
            f"SELECT permission_id, {_PG_PERM_MVCC_H64_EXPR} "
            "FROM agent_permissions WHERE space_id = :sp"
        ),
        {"sp": space_id},
    ):
        h = int(r[1])
        perm_h64[str(r[0])] = h
        perm_xor ^= h

    wrk_h64: dict[str, int] = {}
    wrk_xor = 0
    for r in conn.execute(
        text(f"SELECT worker_id, {_PG_WORKER_MVCC_H64_EXPR} FROM workers WHERE space_id = :sp"),
        {"sp": space_id},
    ):
        h = int(r[1])
        wrk_h64[str(r[0])] = h
        wrk_xor ^= h

    job_h64: dict[str, int] = {}
    job_xor = 0
    for r in conn.execute(
        text(
            f"SELECT job_id, {_PG_JOB_MVCC_H64_EXPR} "
            "FROM jobs WHERE space_id = :sp"
        ),
        {"sp": space_id},
    ):
        h = int(r[1])
        job_h64[str(r[0])] = h
        job_xor ^= h

    notif_h64: dict[str, int] = {}
    notif_xor = 0
    for r in conn.execute(
        text(
            f"SELECT notification_id, {_PG_NOTIF_MVCC_H64_EXPR} "
            "FROM notification_records WHERE space_id = :sp"
        ),
        {"sp": space_id},
    ):
        h = int(r[1])
        notif_h64[str(r[0])] = h
        notif_xor ^= h

    agg6 = (
        (sess_xor, len(sess_h64)),
        (tl_xor, tl_cnt),
        (perm_xor, len(perm_h64)),
        (wrk_xor, len(wrk_h64)),
        (job_xor, len(job_h64)),
        (notif_xor, len(notif_h64)),
    )
    return _PgSpaceMvccState(
        agg6=agg6,
        sess_h64=sess_h64,
        tl_h64_by_sid=tl_h64_by_sid,
        tl_xor_by_sid=tl_xor_by_sid,
        perm_h64=perm_h64,
        wrk_h64=wrk_h64,
        job_h64=job_h64,
        notif_h64=notif_h64,
    )


def _pg_advance_mvcc_state(
    conn: Any,
    prev_mvcc: _PgSpaceMvccState,
    *,
    space_id: str,
    prev_perm_ids_by_sid: dict[str, tuple[str, ...]],
    dirty_session_ids: set[str],
    small_tl_sids: list[str],
    small_tl_ids_dedup: list[str],
    dirty_tl_ids_by_sid: dict[str, set[str]],
    bulk_tl_sids: list[str],
    dirty_perm_ids: set[str],
    dirty_perm_sids: set[str],
    dirty_worker_ids: set[str],
    dirty_job_ids: set[str],
    dirty_notif_ids: set[str],
) -> _PgSpaceMvccState | None:
    """Incrementally update 6-table MVCC tuple XORs for published dirty IDs and verify against live `_pg_query_space_mvcc_agg6`."""
    live_agg6 = _pg_query_space_mvcc_agg6(conn, space_id)
    (sess_xor, sess_cnt) = prev_mvcc.agg6[0]
    (tl_xor, tl_cnt) = prev_mvcc.agg6[1]
    (perm_xor, perm_cnt) = prev_mvcc.agg6[2]
    (wrk_xor, wrk_cnt) = prev_mvcc.agg6[3]
    (job_xor, job_cnt) = prev_mvcc.agg6[4]
    (notif_xor, notif_cnt) = prev_mvcc.agg6[5]

    sess_h64 = prev_mvcc.sess_h64
    if dirty_session_ids:
        sess_h64 = prev_mvcc.sess_h64.copy()
        for sid in dirty_session_ids:
            old_h = sess_h64.pop(sid, None)
            if old_h is not None:
                sess_xor ^= old_h
                sess_cnt -= 1
        s_list = sorted(dirty_session_ids)
        for idx in range(0, len(s_list), 500):
            chunk = s_list[idx : idx + 500]
            for r in conn.execute(
                text(
                    f"SELECT session_id, {_PG_SESSION_MVCC_H64_EXPR} "
                    "FROM agent_sessions WHERE space_id = :sp AND session_id IN :ids"
                ).bindparams(bindparam("ids", expanding=True)),
                {"sp": space_id, "ids": chunk},
            ):
                h = int(r[1])
                sess_h64[str(r[0])] = h
                sess_xor ^= h
                sess_cnt += 1

    tl_h64_by_sid = prev_mvcc.tl_h64_by_sid
    tl_xor_by_sid = prev_mvcc.tl_xor_by_sid
    if small_tl_sids or bulk_tl_sids:
        tl_h64_by_sid = prev_mvcc.tl_h64_by_sid.copy()
        tl_xor_by_sid = prev_mvcc.tl_xor_by_sid.copy()
        bulk_set = set(bulk_tl_sids)
        eff_small = [s for s in small_tl_sids if s not in bulk_set]
        if eff_small:
            for sid in eff_small:
                cur_m = tl_h64_by_sid.get(sid)
                cur_m_copy = cur_m.copy() if cur_m is not None else {}
                sx = tl_xor_by_sid.get(sid, 0)
                for tid in dirty_tl_ids_by_sid.get(sid, ()):
                    old_h = cur_m_copy.pop(tid, None)
                    if old_h is not None:
                        sx ^= old_h
                        tl_xor ^= old_h
                        tl_cnt -= 1
                tl_h64_by_sid[sid] = cur_m_copy
                tl_xor_by_sid[sid] = sx
            if small_tl_ids_dedup:
                for idx in range(0, len(small_tl_ids_dedup), 500):
                    chunk = small_tl_ids_dedup[idx : idx + 500]
                    for r in conn.execute(
                        text(
                            f"SELECT session_id, id, {_PG_TIMELINE_MVCC_H64_EXPR} "
                            "FROM agent_timeline WHERE space_id = :sp AND id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"sp": space_id, "ids": chunk},
                    ):
                        rsid = str(r[0])
                        rtid = str(r[1])
                        if rsid in bulk_set or rsid not in dirty_tl_ids_by_sid:
                            continue
                        h = int(r[2])
                        m = tl_h64_by_sid.setdefault(rsid, {})
                        if rtid not in m:
                            m[rtid] = h
                            tl_xor_by_sid[rsid] = tl_xor_by_sid.get(rsid, 0) ^ h
                            tl_xor ^= h
                            tl_cnt += 1
            for sid in eff_small:
                if not tl_h64_by_sid.get(sid):
                    tl_h64_by_sid.pop(sid, None)
                    tl_xor_by_sid.pop(sid, None)

        if bulk_tl_sids:
            for sid in bulk_tl_sids:
                old_m = tl_h64_by_sid.pop(sid, None)
                old_sx = tl_xor_by_sid.pop(sid, 0)
                if old_m is not None:
                    tl_xor ^= old_sx
                    tl_cnt -= len(old_m)
            b_sorted = sorted(bulk_set)
            for idx in range(0, len(b_sorted), 500):
                chunk = b_sorted[idx : idx + 500]
                for r in conn.execute(
                    text(
                        f"SELECT session_id, id, {_PG_TIMELINE_MVCC_H64_EXPR} "
                        "FROM agent_timeline WHERE space_id = :sp AND session_id IN :sids"
                    ).bindparams(bindparam("sids", expanding=True)),
                    {"sp": space_id, "sids": chunk},
                ):
                    rsid = str(r[0])
                    rtid = str(r[1])
                    h = int(r[2])
                    m = tl_h64_by_sid.get(rsid)
                    if m is None:
                        m = {}
                        tl_h64_by_sid[rsid] = m
                    m[rtid] = h
                    tl_xor_by_sid[rsid] = tl_xor_by_sid.get(rsid, 0) ^ h
                    tl_xor ^= h
                    tl_cnt += 1

    perm_h64 = prev_mvcc.perm_h64
    if dirty_perm_ids or dirty_perm_sids:
        perm_h64 = prev_mvcc.perm_h64.copy()
        pids_to_pop = set(dirty_perm_ids)
        for sid in dirty_perm_sids:
            pids_to_pop.update(prev_perm_ids_by_sid.get(sid, ()))
        for pid in pids_to_pop:
            old_h = perm_h64.pop(pid, None)
            if old_h is not None:
                perm_xor ^= old_h
                perm_cnt -= 1
        if dirty_perm_sids:
            ps_list = sorted(dirty_perm_sids)
            for idx in range(0, len(ps_list), 500):
                chunk = ps_list[idx : idx + 500]
                for r in conn.execute(
                    text(
                        f"SELECT permission_id, {_PG_PERM_MVCC_H64_EXPR} "
                        "FROM agent_permissions WHERE space_id = :sp AND session_id IN :sids"
                    ).bindparams(bindparam("sids", expanding=True)),
                    {"sp": space_id, "sids": chunk},
                ):
                    rp = str(r[0])
                    h = int(r[1])
                    if rp not in perm_h64:
                        perm_h64[rp] = h
                        perm_xor ^= h
                        perm_cnt += 1

    wrk_h64 = prev_mvcc.wrk_h64
    if dirty_worker_ids:
        wrk_h64 = prev_mvcc.wrk_h64.copy()
        for wid in dirty_worker_ids:
            old_h = wrk_h64.pop(wid, None)
            if old_h is not None:
                wrk_xor ^= old_h
                wrk_cnt -= 1
        w_list = sorted(dirty_worker_ids)
        for idx in range(0, len(w_list), 500):
            chunk = w_list[idx : idx + 500]
            for r in conn.execute(
                text(
                    f"SELECT worker_id, {_PG_WORKER_MVCC_H64_EXPR} "
                    "FROM workers WHERE space_id = :sp AND worker_id IN :wids"
                ).bindparams(bindparam("wids", expanding=True)),
                {"sp": space_id, "wids": chunk},
            ):
                h = int(r[1])
                wrk_h64[str(r[0])] = h
                wrk_xor ^= h
                wrk_cnt += 1

    job_h64 = prev_mvcc.job_h64
    if dirty_job_ids:
        job_h64 = prev_mvcc.job_h64.copy()
        for jid in dirty_job_ids:
            old_h = job_h64.pop(jid, None)
            if old_h is not None:
                job_xor ^= old_h
                job_cnt -= 1
        j_list = sorted(dirty_job_ids)
        for idx in range(0, len(j_list), 500):
            chunk = j_list[idx : idx + 500]
            for r in conn.execute(
                text(
                    f"SELECT job_id, {_PG_JOB_MVCC_H64_EXPR} "
                    "FROM jobs WHERE space_id = :sp AND job_id IN :jids"
                ).bindparams(bindparam("jids", expanding=True)),
                {"sp": space_id, "jids": chunk},
            ):
                h = int(r[1])
                job_h64[str(r[0])] = h
                job_xor ^= h
                job_cnt += 1

    notif_h64 = prev_mvcc.notif_h64
    if dirty_notif_ids:
        notif_h64 = prev_mvcc.notif_h64.copy()
        for nid in dirty_notif_ids:
            old_h = notif_h64.pop(nid, None)
            if old_h is not None:
                notif_xor ^= old_h
                notif_cnt -= 1
        n_list = sorted(dirty_notif_ids)
        for idx in range(0, len(n_list), 500):
            chunk = n_list[idx : idx + 500]
            for r in conn.execute(
                text(
                    f"SELECT notification_id, {_PG_NOTIF_MVCC_H64_EXPR} "
                    "FROM notification_records WHERE space_id = :sp AND notification_id IN :nids"
                ).bindparams(bindparam("nids", expanding=True)),
                {"sp": space_id, "nids": chunk},
            ):
                h = int(r[1])
                notif_h64[str(r[0])] = h
                notif_xor ^= h
                notif_cnt += 1

    expected_agg6 = (
        (sess_xor, sess_cnt),
        (tl_xor, tl_cnt),
        (perm_xor, perm_cnt),
        (wrk_xor, wrk_cnt),
        (job_xor, job_cnt),
        (notif_xor, notif_cnt),
    )
    if expected_agg6 != live_agg6:
        return None
    return _PgSpaceMvccState(
        agg6=expected_agg6,
        sess_h64=sess_h64,
        tl_h64_by_sid=tl_h64_by_sid,
        tl_xor_by_sid=tl_xor_by_sid,
        perm_h64=perm_h64,
        wrk_h64=wrk_h64,
        job_h64=job_h64,
        notif_h64=notif_h64,
    )


def _space_exceeds_incremental_min_rows(
    db: Session,
    space_id: str,
    min_rows: int,
) -> bool:
    if min_rows < 0:
        return True
    lim = int(min_rows) + 1
    bounded_sum = db.connection().execute(
        text(
            "SELECT "
            "  (SELECT COUNT(*) FROM (SELECT 1 AS x FROM agent_sessions WHERE space_id = :sp LIMIT :lim) s1) "
            "+ (SELECT COUNT(*) FROM (SELECT 1 AS x FROM agent_timeline WHERE space_id = :sp LIMIT :lim) s2) "
            "+ (SELECT COUNT(*) FROM (SELECT 1 AS x FROM jobs WHERE space_id = :sp LIMIT :lim) s3)"
        ),
        {"sp": space_id, "lim": lim},
    ).scalar()
    return int(bounded_sum or 0) > min_rows


def _build_full_space_digest_snapshot(
    db: Session,
    *,
    space_id: str,
    head_seq: int,
    schema_token: tuple[Any, ...],
    tx_marker: str | None,
    has_blobs_cols: bool,
    preloaded_sessions: list[AgentSession] | None = None,
    reuse_exact_jobs: tuple[dict[str, _JobDigestRecord], tuple[_JobDigestRecord, ...], int, bool] | None = None,
    prev_jobs_by_id: dict[str, _JobDigestRecord] | None = None,
) -> SpaceDigestSnapshot:
    sid_str_d32: dict[str, bytes] = {}
    sessions_d32: dict[str, bytes] = {}
    session_stubs: dict[str, _SessionStub] = {}

    if preloaded_sessions is not None:
        sess_iter: Iterable[Any] = preloaded_sessions
    else:
        sess_iter = db.execute(
            select(*_SESSION_SELECT_COLS).where(AgentSession.space_id == space_id)
        )
    for s in sess_iter:
        sid = s.session_id
        sid_str_d32[sid] = _item_d32(sid)
        sessions_d32[sid] = _item_d32(_canonical_session_logical_dict(s))
        session_stubs[sid] = _SessionStub(
            space_id=s.space_id,
            session_id=sid,
            backend=s.backend,
        )

    # Load permissions before timeline so we only retain top-500 plan_exit timeline stubs when needed!
    all_perms = (
        db.query(AgentPermission)
        .filter(AgentPermission.space_id == space_id)
        .all()
    )
    pending_plan_sids = frozenset(
        p.session_id for p in all_perms if p.status == "pending" and p.kind == "plan_exit"
    )

    timeline_rows_by_sid: dict[str, dict[str, tuple[int, bytes]]] = {}
    timeline_max_seq_by_sid: dict[str, int] = {}
    timeline_d32_by_sid: dict[str, tuple[int, bytes]] = {}
    total_tl_count = 0
    plan_tl_raw: dict[str, list[SimpleNamespace]] = {}
    tl_payload_cache: dict[str, str] = {}
    tl_str_cache: dict[str, str] = {}
    tl_ts_cache: dict[Any, str] = {}

    grouped_tl: dict[str, list[tuple[int, str, bytes]]] = {}
    conn = db.connection()
    raw_sqlite = conn.connection.dbapi_connection if conn.dialect.name == "sqlite" else None
    if raw_sqlite is not None and not pending_plan_sids:
        raw_tl_cur = raw_sqlite.execute(
            "SELECT id, space_id, session_id, seq, item_type, role, text, "
            "tool_call_id, tool_name, status, payload_json, created_at, updated_at "
            "FROM agent_timeline WHERE space_id = ? ORDER BY session_id ASC, seq ASC",
            (space_id,),
        )
        for r in raw_tl_cur:
            sid = r[2]
            d32 = _timeline_tuple_d32(
                r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11], r[12],
                payload_cache=tl_payload_cache,
                str_cache=tl_str_cache,
                ts_cache=tl_ts_cache,
            )
            grouped_tl.setdefault(sid, []).append((r[3], r[0], d32))
    else:
        tl_rows = db.execute(
            select(*_TIMELINE_SELECT_COLS)
            .where(AgentTimeline.space_id == space_id)
            .order_by(AgentTimeline.session_id.asc(), AgentTimeline.seq.asc())
        )
        for row in tl_rows:
            sid = row.session_id
            d32 = _timeline_row_d32(row, tl_payload_cache, tl_str_cache, tl_ts_cache)
            grouped_tl.setdefault(sid, []).append((row.seq, row.id, d32))
            if sid in pending_plan_sids:
                plan_tl_raw.setdefault(sid, []).append(_detach_tl_for_plan_exit(row))

    for sid, seq_items in grouped_tl.items():
        seq_items.sort(key=lambda x: x[0])
        cnt = len(seq_items)
        total_tl_count += cnt
        timeline_rows_by_sid[sid] = {tid: (sq, d) for sq, tid, d in seq_items}
        timeline_max_seq_by_sid[sid] = seq_items[-1][0]
        timeline_d32_by_sid[sid] = (cnt, b"".join(d for _sq, _tid, d in seq_items))

    plan_cache: dict[tuple[str | None, str], tuple[Any, list[Any]]] = {}
    for sid in pending_plan_sids:
        s_stub = session_stubs.get(sid)
        rows_desc = sorted(
            plan_tl_raw.get(sid, []),
            key=lambda item: (item.created_at or datetime.min, item.seq),
            reverse=True,
        )[:500]
        plan_cache[(space_id, sid)] = (s_stub, rows_desc)

    perms_by_id: dict[str, _PermDigestRecord] = {}
    perm_ids_map: dict[str, list[str]] = {}
    for p in all_perms:
        p_out = permission_out(p)
        if is_pending_plan_exit_superseded_in_memory(db, p, _cache=plan_cache):
            p_out["status"] = "expired"
            p_out["response"] = {"action": "expired", "reason": "timeline_no_longer_waiting"}
        rec = _PermDigestRecord(
            permission_id=p.permission_id,
            session_id=p.session_id,
            d32=_item_d32(p_out),
        )
        perms_by_id[p.permission_id] = rec
        perm_ids_map.setdefault(p.session_id, []).append(p.permission_id)

    perm_ids_by_sid = {sid: tuple(pids) for sid, pids in perm_ids_map.items()}
    sorted_perms = tuple(perms_by_id[k] for k in sorted(perms_by_id))

    workers_d32: dict[str, bytes] = {
        w.worker_id: _worker_d32(w)
        for w in db.query(Worker).filter(Worker.space_id == space_id).all()
    }

    if reuse_exact_jobs is not None:
        jobs_by_id, sorted_jobs, jobs_gen, has_dynamic_auth_jobs = reuse_exact_jobs
    else:
        job_q = db.query(Job).filter(Job.space_id == space_id)
        if has_blobs_cols:
            job_q = job_q.options(
                undefer(Job.body_pruned_at),
                undefer(Job.cold_mask),
                undefer(Job.body_version),
                undefer(Job.logical_revision),
            )
        all_jobs = job_q.order_by(Job.job_id.asc()).all()

        jobs_by_id = {}
        need_build_jobs: list[Job] = []
        for j in all_jobs:
            if prev_jobs_by_id is not None:
                prev_jrec = prev_jobs_by_id.get(j.job_id)
                if prev_jrec is not None and prev_jrec.row_version_sig == _job_row_version_sig(
                    j, has_blobs_cols
                ):
                    jobs_by_id[j.job_id] = prev_jrec
                    continue
            need_build_jobs.append(j)

        for idx in range(0, len(need_build_jobs), 200):
            chunk = need_build_jobs[idx : idx + 200]
            any_cold = bool(
                has_blobs_cols and any(int(j.__dict__.get("cold_mask") or 0) != 0 for j in chunk)
            )
            hydrated = resolve_job_bodies_batch(db, chunk) if any_cold else {}
            for j in chunk:
                if any_cold:
                    p_txt, r_txt, e_txt = hydrated.get(j.job_id) or resolve_job_body(db, j)
                else:
                    p_txt = j.payload_json if j.payload_json is not None else "{}"
                    r_txt = j.result_text
                    e_txt = j.error_text
                jobs_by_id[j.job_id] = _build_job_digest_record(
                    j,
                    p_txt=p_txt,
                    r_txt=r_txt,
                    e_txt=e_txt,
                    has_blobs_cols=has_blobs_cols,
                )
        sorted_jobs = tuple(jobs_by_id[k] for k in sorted(jobs_by_id))
        jobs_gen = _alloc_jobs_gen()
        has_dynamic_auth_jobs = any(j.needs_live_auth_recheck for j in sorted_jobs)

    notifs_by_id: dict[str, _NotifDigestRecord] = {}
    notif_uids_map: dict[str, list[str]] = {}
    for nrow in db.execute(
        select(*_NOTIF_SELECT_COLS).where(NotificationRecord.space_id == space_id)
    ):
        nrec = _NotifDigestRecord(
            notification_id=nrow.notification_id,
            recipient_user_id=nrow.recipient_user_id,
            session_id=nrow.session_id,
            source_type=nrow.source_type,
            source_id=nrow.source_id,
            d32=_item_d32(notification_out(nrow)),
        )
        notifs_by_id[nrec.notification_id] = nrec
        notif_uids_map.setdefault(nrec.recipient_user_id, []).append(nrec.notification_id)

    notif_ids_by_uid: dict[str, tuple[str, ...]] = {}
    notifs_by_uid: dict[str, tuple[_NotifDigestRecord, ...]] = {}
    for uid, nids in notif_uids_map.items():
        sorted_nids = sorted(nids)
        notif_ids_by_uid[uid] = tuple(sorted_nids)
        notifs_by_uid[uid] = tuple(notifs_by_id[nid] for nid in sorted_nids)

    pg_mvcc = (
        _pg_build_full_mvcc_state(conn, space_id)
        if conn.dialect.name == "postgresql"
        else None
    )

    return SpaceDigestSnapshot(
        head_seq=head_seq,
        schema_token=schema_token,
        tx_marker=tx_marker,
        sid_str_d32=sid_str_d32,
        sessions_d32=sessions_d32,
        session_stubs=session_stubs,
        timeline_rows_by_sid=timeline_rows_by_sid,
        timeline_max_seq_by_sid=timeline_max_seq_by_sid,
        timeline_d32_by_sid=timeline_d32_by_sid,
        total_tl_count=total_tl_count,
        pending_plan_exit_sids=pending_plan_sids,
        perms_by_id=perms_by_id,
        perm_ids_by_sid=perm_ids_by_sid,
        sorted_perms=sorted_perms,
        workers_d32=workers_d32,
        jobs_gen=jobs_gen,
        has_dynamic_auth_jobs=has_dynamic_auth_jobs,
        jobs_by_id=jobs_by_id,
        sorted_jobs=sorted_jobs,
        notifs_by_id=notifs_by_id,
        notif_ids_by_uid=notif_ids_by_uid,
        notifs_by_uid=notifs_by_uid,
        pg_mvcc=pg_mvcc,
    )


def _advance_space_digest_snapshot(
    db: Session,
    prev: SpaceDigestSnapshot,
    *,
    space_id: str,
    target_head_seq: int,
    schema_token: tuple[Any, ...],
    tx_marker: str | None,
    has_blobs_cols: bool,
) -> tuple[SpaceDigestSnapshot | None, bool]:
    conn = db.connection()
    lim = MAX_INCREMENTAL_CHANGELOG_ROWS + 1
    dirty_session_ids: set[str] = set()
    dirty_tl_ids_by_sid: dict[str, set[str]] = {}
    bulk_tl_sids_direct: set[str] = set()
    dirty_perm_ids: set[str] = set()
    dirty_perm_sids: set[str] = set()
    dirty_worker_ids: set[str] = set()
    dirty_job_ids: set[str] = set()
    dirty_notif_ids: set[str] = set()
    dirty_notif_uids: set[str] = set()

    if target_head_seq - prev.head_seq > 128:
        if target_head_seq - prev.head_seq <= MAX_INCREMENTAL_CHANGELOG_ROWS:
            # Since `seq` is strictly increasing by >=1 per row, `target_head_seq - prev.head_seq <= MAX_INCREMENTAL`
            # guarantees `COUNT(*) <= MAX_INCREMENTAL_CHANGELOG_ROWS` with ZERO extra COUNT(*) scan!
            over_limit = False
        else:
            cnt_cl = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM ("
                        "  SELECT 1 FROM space_changelog "
                        "  WHERE space_id = :sp AND seq > :h0 AND seq <= :h1 LIMIT :lim"
                        ") csub"
                    ),
                    {"sp": space_id, "h0": int(prev.head_seq), "h1": int(target_head_seq), "lim": lim},
                ).scalar()
                or 0
            )
            over_limit = cnt_cl == 0 or cnt_cl > MAX_INCREMENTAL_CHANGELOG_ROWS
        if over_limit:
            return None, False

        if conn.dialect.name == "sqlite" and conn.connection.dbapi_connection is not None:
            raw_db = conn.connection.dbapi_connection
            # Fast distinct timeline sids + non-timeline rows without 4-column BLOB GROUP BY B-tree overhead!
            for sr in raw_db.execute(
                "SELECT DISTINCT CAST(session_id AS BLOB) FROM space_changelog "
                "WHERE space_id = ? AND seq > ? AND seq <= ? AND entity_type = 'timeline'",
                (space_id, int(prev.head_seq), int(target_head_seq)),
            ):
                s_dec = decode_db_text(sr[0])
                if s_dec is not None:
                    bulk_tl_sids_direct.add(s_dec)
            cl_rows = raw_db.execute(
                "SELECT CAST(entity_type AS BLOB), CAST(entity_id AS BLOB), "
                "CAST(session_id AS BLOB), CAST(recipient_user_id AS BLOB) "
                "FROM space_changelog "
                "WHERE space_id = ? AND seq > ? AND seq <= ? AND entity_type <> 'timeline' "
                "ORDER BY seq ASC LIMIT ?",
                (space_id, int(prev.head_seq), int(target_head_seq), lim),
            ).fetchall()
        else:
            for sr in conn.execute(
                text(
                    "SELECT DISTINCT session_id FROM space_changelog "
                    "WHERE space_id = :sp AND seq > :h0 AND seq <= :h1 AND entity_type = 'timeline'"
                ),
                {"sp": space_id, "h0": int(prev.head_seq), "h1": int(target_head_seq)},
            ):
                s_dec = decode_db_text(sr[0])
                if s_dec is not None:
                    bulk_tl_sids_direct.add(s_dec)
            cl_rows = conn.execute(
                text(
                    "SELECT entity_type, entity_id, session_id, recipient_user_id "
                    "FROM space_changelog "
                    "WHERE space_id = :sp AND seq > :h0 AND seq <= :h1 AND entity_type <> 'timeline' "
                    "ORDER BY seq ASC LIMIT :lim"
                ),
                {"sp": space_id, "h0": int(prev.head_seq), "h1": int(target_head_seq), "lim": lim},
            ).all()
        if not bulk_tl_sids_direct and not cl_rows:
            return None, False
    else:
        if conn.dialect.name == "sqlite":
            cl_rows = conn.execute(
                text(
                    "SELECT "
                    "  CAST(entity_type AS BLOB), "
                    "  CAST(entity_id AS BLOB), "
                    "  CAST(session_id AS BLOB), "
                    "  CAST(recipient_user_id AS BLOB) "
                    "FROM space_changelog "
                    "WHERE space_id = :sp AND seq > :h0 AND seq <= :h1 "
                    "ORDER BY seq ASC LIMIT :lim"
                ),
                {"sp": space_id, "h0": int(prev.head_seq), "h1": int(target_head_seq), "lim": lim},
            ).all()
        else:
            cl_rows = conn.execute(
                text(
                    "SELECT entity_type, entity_id, session_id, recipient_user_id "
                    "FROM space_changelog "
                    "WHERE space_id = :sp AND seq > :h0 AND seq <= :h1 "
                    "ORDER BY seq ASC LIMIT :lim"
                ),
                {"sp": space_id, "h0": int(prev.head_seq), "h1": int(target_head_seq), "lim": lim},
            ).all()

        if not cl_rows or len(cl_rows) > MAX_INCREMENTAL_CHANGELOG_ROWS:
            return None, False

    for r in cl_rows:
        etype = decode_db_text(r[0]) or ""
        eid = decode_db_text(r[1])
        sid = decode_db_text(r[2])
        ruid = decode_db_text(r[3])
        if etype in ("session", "tombstone"):
            if eid is not None:
                dirty_session_ids.add(eid)
            if sid is not None:
                dirty_session_ids.add(sid)
        elif etype == "timeline":
            if sid is not None and eid is not None:
                dirty_tl_ids_by_sid.setdefault(sid, set()).add(eid)
            elif sid is not None:
                dirty_tl_ids_by_sid.setdefault(sid, set())
        elif etype == "permission":
            if eid is not None:
                dirty_perm_ids.add(eid)
            if sid is not None:
                dirty_perm_sids.add(sid)
        elif etype == "worker":
            if eid is not None:
                dirty_worker_ids.add(eid)
        elif etype == "job":
            if eid is not None:
                dirty_job_ids.add(eid)
        elif etype == "notification":
            if eid is not None:
                dirty_notif_ids.add(eid)
            if ruid is not None:
                dirty_notif_uids.add(ruid)

    for pid in dirty_perm_ids:
        prev_perm = prev.perms_by_id.get(pid)
        if prev_perm is not None:
            dirty_perm_sids.add(prev_perm.session_id)

    if prev.pending_plan_exit_sids:
        for sid in dirty_session_ids:
            if sid in prev.pending_plan_exit_sids:
                dirty_perm_sids.add(sid)
        for sid in dirty_tl_ids_by_sid:
            if sid in prev.pending_plan_exit_sids:
                dirty_perm_sids.add(sid)
        for sid in bulk_tl_sids_direct:
            if sid in prev.pending_plan_exit_sids:
                dirty_perm_sids.add(sid)

    try:
        for coll in (
            dirty_session_ids,
            bulk_tl_sids_direct,
            dirty_perm_ids,
            dirty_perm_sids,
            dirty_worker_ids,
            dirty_job_ids,
            dirty_notif_ids,
        ):
            for s_val in coll:
                s_val.encode("utf-8")
        for sid_k, tids_v in dirty_tl_ids_by_sid.items():
            sid_k.encode("utf-8")
            for tid_v in tids_v:
                tid_v.encode("utf-8")
    except UnicodeEncodeError:
        return None, False

    sid_str_d32 = prev.sid_str_d32
    sessions_d32 = prev.sessions_d32
    session_stubs = prev.session_stubs
    if dirty_session_ids:
        sid_str_d32 = prev.sid_str_d32.copy()
        sessions_d32 = prev.sessions_d32.copy()
        session_stubs = prev.session_stubs.copy()
        for sid in dirty_session_ids:
            sessions_d32.pop(sid, None)
            session_stubs.pop(sid, None)
        sorted_dirty_sids = sorted(dirty_session_ids)
        for idx in range(0, len(sorted_dirty_sids), 500):
            s_chunk = sorted_dirty_sids[idx : idx + 500]
            for s in db.execute(
                select(*_SESSION_SELECT_COLS).where(
                    AgentSession.space_id == space_id,
                    AgentSession.session_id.in_(s_chunk),
                )
            ):
                sid = s.session_id
                if sid not in sid_str_d32:
                    sid_str_d32[sid] = _item_d32(sid)
                sessions_d32[sid] = _item_d32(_canonical_session_logical_dict(s))
                session_stubs[sid] = _SessionStub(
                    space_id=s.space_id,
                    session_id=sid,
                    backend=s.backend,
                )

    timeline_rows_by_sid = prev.timeline_rows_by_sid
    timeline_max_seq_by_sid = prev.timeline_max_seq_by_sid
    timeline_d32_by_sid = prev.timeline_d32_by_sid
    total_tl_count = prev.total_tl_count
    small_sids: list[str] = []
    dedup_tids: list[str] = []
    bulk_sids: list[str] = []
    if dirty_tl_ids_by_sid or bulk_tl_sids_direct:
        timeline_rows_by_sid = prev.timeline_rows_by_sid.copy()
        timeline_max_seq_by_sid = prev.timeline_max_seq_by_sid.copy()
        timeline_d32_by_sid = prev.timeline_d32_by_sid.copy()
        tl_payload_cache: dict[str, str] = {}
        tl_str_cache: dict[str, str] = {}
        tl_ts_cache: dict[Any, str] = {}

        small_tids: list[str] = []
        bulk_sids_set: set[str] = set(bulk_tl_sids_direct)
        for sid, tids in dirty_tl_ids_by_sid.items():
            if sid in bulk_sids_set:
                continue
            if tids and len(tids) <= _ROW_LEVEL_TL_MAX_DIRTY_PER_SID:
                small_sids.append(sid)
                small_tids.extend(tids)
            else:
                bulk_sids_set.add(sid)
        bulk_sids = list(bulk_sids_set)

        if small_sids:
            fetched_by_sid: dict[str, list[tuple[str, int, bytes]]] = {}
            dedup_tids = sorted(set(small_tids))
            for idx in range(0, len(dedup_tids), 500):
                t_chunk = dedup_tids[idx : idx + 500]
                if conn.dialect.name == "sqlite" and len(t_chunk) == 1:
                    for r in conn.exec_driver_sql(
                        "SELECT id, space_id, session_id, seq, item_type, role, text, "
                        "tool_call_id, tool_name, status, payload_json, created_at, updated_at "
                        "FROM agent_timeline WHERE space_id = ? AND id = ?",
                        (space_id, t_chunk[0]),
                    ):
                        if r[2] in dirty_tl_ids_by_sid:
                            fetched_by_sid.setdefault(r[2], []).append(
                                (
                                    r[0],
                                    r[3],
                                    _timeline_tuple_d32(
                                        r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11], r[12],
                                        payload_cache=tl_payload_cache,
                                        str_cache=tl_str_cache,
                                        ts_cache=tl_ts_cache,
                                    ),
                                )
                            )
                else:
                    for row in db.execute(
                        select(*_TIMELINE_SELECT_COLS).where(
                            AgentTimeline.space_id == space_id,
                            AgentTimeline.id.in_(t_chunk),
                        )
                    ):
                        if row.session_id in dirty_tl_ids_by_sid:
                            fetched_by_sid.setdefault(row.session_id, []).append(
                                (row.id, row.seq, _timeline_row_d32(row, tl_payload_cache, tl_str_cache, tl_ts_cache))
                            )

            for sid in small_sids:
                prev_map = prev.timeline_rows_by_sid.get(sid)
                prev_tl_pair = prev.timeline_d32_by_sid.get(sid)
                prev_max_seq = prev.timeline_max_seq_by_sid.get(sid, -1)
                tids = dirty_tl_ids_by_sid[sid]
                fetched_rows = fetched_by_sid.get(sid, [])

                # Pure O(1) append fast path: all dirty tids are brand-new and strictly > prev_max_seq!
                if (
                    prev_tl_pair is not None
                    and fetched_rows
                    and len(fetched_rows) == len(tids)
                ):
                    fetched_rows.sort(key=lambda x: x[1])
                    if fetched_rows[0][1] > prev_max_seq and all(
                        fetched_rows[i][1] < fetched_rows[i + 1][1]
                        for i in range(len(fetched_rows) - 1)
                    ):
                        is_pure_append = False
                        if prev_map is not None:
                            is_pure_append = all(tid not in prev_map for tid, _sq, _d in fetched_rows)
                        else:
                            live_sid_cnt = int(
                                conn.execute(
                                    text(
                                        "SELECT COUNT(*) FROM agent_timeline "
                                        "WHERE space_id = :sp AND session_id = :sid"
                                    ),
                                    {"sp": space_id, "sid": sid},
                                ).scalar()
                                or 0
                            )
                            is_pure_append = live_sid_cnt == prev_tl_pair[0] + len(fetched_rows)
                        if is_pure_append:
                            if prev_map is not None:
                                new_map = prev_map.copy()
                                for tid, sq, d32 in fetched_rows:
                                    new_map[tid] = (sq, d32)
                                timeline_rows_by_sid[sid] = new_map
                            appended_bytes = b"".join(d32 for _tid, _sq, d32 in fetched_rows)
                            new_cnt = prev_tl_pair[0] + len(fetched_rows)
                            total_tl_count += len(fetched_rows)
                            timeline_max_seq_by_sid[sid] = fetched_rows[-1][1]
                            timeline_d32_by_sid[sid] = (new_cnt, prev_tl_pair[1] + appended_bytes)
                            continue

                if prev_map is None and prev_tl_pair is not None:
                    # Non-append edit/delete on a session whose per-row map was omitted after bulk scan -> reload this sid cleanly
                    bulk_sids.append(sid)
                    continue

                old_cnt = prev_tl_pair[0] if prev_tl_pair is not None else 0
                total_tl_count -= old_cnt
                cur_map = prev_map.copy() if prev_map is not None else {}
                for tid in tids:
                    cur_map.pop(tid, None)
                for tid, sq, d32 in fetched_rows:
                    cur_map[tid] = (sq, d32)
                if cur_map:
                    ordered = sorted(cur_map.values(), key=lambda x: x[0])
                    cnt = len(ordered)
                    total_tl_count += cnt
                    timeline_rows_by_sid[sid] = cur_map
                    timeline_max_seq_by_sid[sid] = ordered[-1][0]
                    timeline_d32_by_sid[sid] = (cnt, b"".join(d for _sq, d in ordered))
                else:
                    timeline_rows_by_sid.pop(sid, None)
                    timeline_max_seq_by_sid.pop(sid, None)
                    timeline_d32_by_sid.pop(sid, None)

        if bulk_sids:
            for sid in bulk_sids:
                old_pair = timeline_d32_by_sid.pop(sid, None)
                if old_pair is not None:
                    total_tl_count -= old_pair[0]
                timeline_rows_by_sid.pop(sid, None)
                timeline_max_seq_by_sid.pop(sid, None)

            sorted_bulk_sids = sorted(bulk_sids)
            for idx in range(0, len(sorted_bulk_sids), 500):
                b_chunk = sorted_bulk_sids[idx : idx + 500]
                grouped_bulk: dict[str, list[tuple[int, str, bytes]]] = {}
                if conn.dialect.name == "sqlite" and len(b_chunk) == 1 and conn.connection.dbapi_connection is not None:
                    only_sid = b_chunk[0]
                    fast_res = _hash_sqlite_timeline_cursor_single_sid(
                        conn.connection.dbapi_connection,
                        space_id=space_id,
                        sid=only_sid,
                        payload_cache=tl_payload_cache,
                        str_cache=tl_str_cache,
                        ts_cache=tl_ts_cache,
                    )
                    if fast_res is not None:
                        rcnt, mseq, dblob = fast_res
                        total_tl_count += rcnt
                        timeline_max_seq_by_sid[only_sid] = mseq
                        timeline_d32_by_sid[only_sid] = (rcnt, dblob)
                    continue
                else:
                    for row in db.execute(
                        select(*_TIMELINE_SELECT_COLS)
                        .where(
                            AgentTimeline.space_id == space_id,
                            AgentTimeline.session_id.in_(b_chunk),
                        )
                        .order_by(AgentTimeline.session_id.asc(), AgentTimeline.seq.asc())
                    ):
                        grouped_bulk.setdefault(row.session_id, []).append(
                            (row.seq, row.id, _timeline_row_d32(row, tl_payload_cache, tl_str_cache, tl_ts_cache))
                        )
                for sid, seq_items in grouped_bulk.items():
                    seq_items.sort(key=lambda x: x[0])
                    cnt = len(seq_items)
                    total_tl_count += cnt
                    timeline_rows_by_sid[sid] = {tid: (sq, d) for sq, tid, d in seq_items}
                    timeline_max_seq_by_sid[sid] = seq_items[-1][0]
                    timeline_d32_by_sid[sid] = (cnt, b"".join(d for _sq, _tid, d in seq_items))

    perms_by_id = prev.perms_by_id
    perm_ids_by_sid = prev.perm_ids_by_sid
    sorted_perms = prev.sorted_perms
    pending_plan_exit_sids = prev.pending_plan_exit_sids
    if dirty_perm_ids or dirty_perm_sids:
        perms_by_id = prev.perms_by_id.copy()
        perm_ids_by_sid = prev.perm_ids_by_sid.copy()
        pending_plan_set = set(prev.pending_plan_exit_sids)

        for pid in dirty_perm_ids:
            old_p = perms_by_id.pop(pid, None)
            if old_p is not None:
                dirty_perm_sids.add(old_p.session_id)

        for sid in dirty_perm_sids:
            pending_plan_set.discard(sid)
            old_pids = perm_ids_by_sid.pop(sid, ())
            for pid in old_pids:
                perms_by_id.pop(pid, None)

        sorted_perm_sids = sorted(dirty_perm_sids)
        for idx in range(0, len(sorted_perm_sids), 500):
            ps_chunk = sorted_perm_sids[idx : idx + 500]
            reloaded_perms = (
                db.query(AgentPermission)
                .filter(
                    AgentPermission.space_id == space_id,
                    AgentPermission.session_id.in_(ps_chunk),
                )
                .all()
            )
            chunk_plan_sids = {
                p.session_id
                for p in reloaded_perms
                if p.status == "pending" and p.kind == "plan_exit"
            }
            pending_plan_set.update(chunk_plan_sids)

            plan_cache: dict[tuple[str | None, str], tuple[Any, list[Any]]] = {}
            for sid in chunk_plan_sids:
                top_tl = [
                    _detach_tl_for_plan_exit(r)
                    for r in db.execute(
                        select(*_TIMELINE_SELECT_COLS)
                        .where(
                            AgentTimeline.space_id == space_id,
                            AgentTimeline.session_id == sid,
                        )
                        .order_by(AgentTimeline.created_at.desc(), AgentTimeline.seq.desc())
                        .limit(500)
                    )
                ]
                plan_cache[(space_id, sid)] = (session_stubs.get(sid), top_tl)

            chunk_perm_ids: dict[str, list[str]] = {}
            for p in reloaded_perms:
                p_out = permission_out(p)
                if is_pending_plan_exit_superseded_in_memory(db, p, _cache=plan_cache):
                    p_out["status"] = "expired"
                    p_out["response"] = {"action": "expired", "reason": "timeline_no_longer_waiting"}
                perms_by_id[p.permission_id] = _PermDigestRecord(
                    permission_id=p.permission_id,
                    session_id=p.session_id,
                    d32=_item_d32(p_out),
                )
                chunk_perm_ids.setdefault(p.session_id, []).append(p.permission_id)
            for sid, pids in chunk_perm_ids.items():
                perm_ids_by_sid[sid] = tuple(pids)

        pending_plan_exit_sids = frozenset(pending_plan_set)
        sorted_perms = tuple(perms_by_id[k] for k in sorted(perms_by_id))

    workers_d32 = prev.workers_d32
    if dirty_worker_ids:
        workers_d32 = prev.workers_d32.copy()
        for wid in dirty_worker_ids:
            workers_d32.pop(wid, None)
        sorted_dirty_wids = sorted(dirty_worker_ids)
        for idx in range(0, len(sorted_dirty_wids), 500):
            w_chunk = sorted_dirty_wids[idx : idx + 500]
            for w in (
                db.query(Worker)
                .filter(Worker.space_id == space_id, Worker.worker_id.in_(w_chunk))
                .all()
            ):
                workers_d32[w.worker_id] = _worker_d32(w)

    jobs_by_id = prev.jobs_by_id
    sorted_jobs = prev.sorted_jobs
    jobs_gen = prev.jobs_gen
    has_dynamic_auth_jobs = prev.has_dynamic_auth_jobs
    if dirty_job_ids:
        jobs_by_id = prev.jobs_by_id.copy()
        for jid in dirty_job_ids:
            jobs_by_id.pop(jid, None)
        sorted_dirty_jids = sorted(dirty_job_ids)
        for idx in range(0, len(sorted_dirty_jids), 200):
            j_chunk_ids = sorted_dirty_jids[idx : idx + 200]
            jq = db.query(Job).filter(Job.space_id == space_id, Job.job_id.in_(j_chunk_ids))
            if has_blobs_cols:
                jq = jq.options(
                    undefer(Job.body_pruned_at),
                    undefer(Job.cold_mask),
                    undefer(Job.body_version),
                    undefer(Job.logical_revision),
                )
            j_rows = jq.all()
            any_cold = bool(
                has_blobs_cols and any(int(j.__dict__.get("cold_mask") or 0) != 0 for j in j_rows)
            )
            hydrated = resolve_job_bodies_batch(db, j_rows) if any_cold else {}
            for j in j_rows:
                if any_cold:
                    p_txt, r_txt, e_txt = hydrated.get(j.job_id) or resolve_job_body(db, j)
                else:
                    p_txt = j.payload_json if j.payload_json is not None else "{}"
                    r_txt = j.result_text
                    e_txt = j.error_text
                jobs_by_id[j.job_id] = _build_job_digest_record(
                    j,
                    p_txt=p_txt,
                    r_txt=r_txt,
                    e_txt=e_txt,
                    has_blobs_cols=has_blobs_cols,
                )
        sorted_jobs = tuple(jobs_by_id[k] for k in sorted(jobs_by_id))
        jobs_gen = _alloc_jobs_gen()
        has_dynamic_auth_jobs = any(j.needs_live_auth_recheck for j in sorted_jobs)

    notifs_by_id = prev.notifs_by_id
    notif_ids_by_uid = prev.notif_ids_by_uid
    notifs_by_uid = prev.notifs_by_uid
    if dirty_notif_ids:
        notifs_by_id = prev.notifs_by_id.copy()
        notif_ids_by_uid = prev.notif_ids_by_uid.copy()
        notifs_by_uid = prev.notifs_by_uid.copy()
        uid_sets: dict[str, set[str]] = {}

        def _uid_set(u: str) -> set[str]:
            s = uid_sets.get(u)
            if s is None:
                s = set(notif_ids_by_uid.get(u, ()))
                uid_sets[u] = s
            return s

        for nid in dirty_notif_ids:
            old_n = notifs_by_id.pop(nid, None)
            if old_n is not None:
                dirty_notif_uids.add(old_n.recipient_user_id)
                _uid_set(old_n.recipient_user_id).discard(nid)

        sorted_dirty_nids = sorted(dirty_notif_ids)
        for idx in range(0, len(sorted_dirty_nids), 500):
            n_chunk = sorted_dirty_nids[idx : idx + 500]
            for nrow in db.execute(
                select(*_NOTIF_SELECT_COLS).where(
                    NotificationRecord.space_id == space_id,
                    NotificationRecord.notification_id.in_(n_chunk),
                )
            ):
                nrec = _NotifDigestRecord(
                    notification_id=nrow.notification_id,
                    recipient_user_id=nrow.recipient_user_id,
                    session_id=nrow.session_id,
                    source_type=nrow.source_type,
                    source_id=nrow.source_id,
                    d32=_item_d32(notification_out(nrow)),
                )
                notifs_by_id[nrec.notification_id] = nrec
                dirty_notif_uids.add(nrec.recipient_user_id)
                _uid_set(nrec.recipient_user_id).add(nrec.notification_id)

        for uid in dirty_notif_uids:
            cur_set = _uid_set(uid)
            if cur_set:
                snids = sorted(cur_set)
                notif_ids_by_uid[uid] = tuple(snids)
                notifs_by_uid[uid] = tuple(notifs_by_id[i] for i in snids)
            else:
                notif_ids_by_uid.pop(uid, None)
                notifs_by_uid.pop(uid, None)

    next_pg_mvcc: _PgSpaceMvccState | None = None
    if conn.dialect.name == "postgresql":
        if prev.pg_mvcc is None:
            return None, True
        next_pg_mvcc = _pg_advance_mvcc_state(
            conn,
            prev.pg_mvcc,
            space_id=space_id,
            prev_perm_ids_by_sid=prev.perm_ids_by_sid,
            dirty_session_ids=dirty_session_ids,
            small_tl_sids=small_sids,
            small_tl_ids_dedup=dedup_tids,
            dirty_tl_ids_by_sid=dirty_tl_ids_by_sid,
            bulk_tl_sids=bulk_sids,
            dirty_perm_ids=dirty_perm_ids,
            dirty_perm_sids=dirty_perm_sids,
            dirty_worker_ids=dirty_worker_ids,
            dirty_job_ids=dirty_job_ids,
            dirty_notif_ids=dirty_notif_ids,
        )
        if next_pg_mvcc is None:
            return None, True

    return (
        SpaceDigestSnapshot(
            head_seq=target_head_seq,
            schema_token=schema_token,
            tx_marker=tx_marker,
            sid_str_d32=sid_str_d32,
            sessions_d32=sessions_d32,
            session_stubs=session_stubs,
            timeline_rows_by_sid=timeline_rows_by_sid,
            timeline_max_seq_by_sid=timeline_max_seq_by_sid,
            timeline_d32_by_sid=timeline_d32_by_sid,
            total_tl_count=total_tl_count,
            pending_plan_exit_sids=pending_plan_exit_sids,
            perms_by_id=perms_by_id,
            perm_ids_by_sid=perm_ids_by_sid,
            sorted_perms=sorted_perms,
            workers_d32=workers_d32,
            jobs_gen=jobs_gen,
            has_dynamic_auth_jobs=has_dynamic_auth_jobs,
            jobs_by_id=jobs_by_id,
            sorted_jobs=sorted_jobs,
            notifs_by_id=notifs_by_id,
            notif_ids_by_uid=notif_ids_by_uid,
            notifs_by_uid=notifs_by_uid,
            pg_mvcc=next_pg_mvcc,
        ),
        False,
    )


def _assemble_digest_from_space_snapshot(
    db: Session,
    actor: Any,
    ctx: ActorScopeEvalContext,
    snap: SpaceDigestSnapshot,
    *,
    space_digest_ckey: tuple[int, str, str, str, str] | None = None,
) -> bytes:
    hasher = hashlib.sha256()

    # 1) sorted authorized_session_ids
    if ctx._auth_sids_section_bytes:
        hasher.update(ctx._auth_sids_section_bytes)
    else:
        _feed_section_d32(
            hasher,
            "authorized_session_ids",
            len(ctx.sorted_visible_sessions),
            (snap.sid_str_d32.get(sid) or _item_d32(sid) for sid in ctx.sorted_visible_sessions),
        )

    # 2) visible sessions (session_id ASC)
    vis_sess_d32s = [
        snap.sessions_d32[sid]
        for sid in ctx.sorted_visible_sessions
        if sid in snap.sessions_d32
    ]
    _feed_section_d32(hasher, "sessions", len(vis_sess_d32s), vis_sess_d32s)

    # 3) visible timeline ((session_id ASC, seq ASC))
    vis_tl_count = 0
    vis_tl_chunks: list[bytes] = []
    for sid in ctx.sorted_visible_sessions:
        tl_entry = snap.timeline_d32_by_sid.get(sid)
        if tl_entry is not None and tl_entry[0] > 0:
            vis_tl_count += tl_entry[0]
            vis_tl_chunks.append(tl_entry[1])
    _feed_section_d32(hasher, "timeline", vis_tl_count, vis_tl_chunks)

    # 4) visible permissions (permission_id ASC)
    vis_perm_d32s: list[bytes] = []
    vis_perm_ids: set[str] = set()
    if ctx.visible_sessions and snap.sorted_perms:
        for prec in snap.sorted_perms:
            if prec.session_id in ctx.visible_sessions:
                vis_perm_ids.add(prec.permission_id)
                vis_perm_d32s.append(prec.d32)
    _feed_section_d32(hasher, "permissions", len(vis_perm_d32s), vis_perm_d32s)

    # 5) visible workers (worker_id ASC, excluding last_heartbeat_at)
    vis_worker_d32s: list[bytes] = []
    for wid in sorted(ctx.visible_workers_read):
        if wid in ctx.snap._workers:
            wd = snap.workers_d32.get(wid)
            if wd is None:
                wd = _worker_d32(ctx.snap._workers[wid][0])
            vis_worker_d32s.append(wd)
    _feed_section_d32(hasher, "workers", len(vis_worker_d32s), vis_worker_d32s)

    # 6) visible jobs (job_id ASC) — reuse per-(scope_cache_key, space_digest_ckey, jobs_gen) section cache when static!
    actor_jobs_key = (
        (*ctx._scope_cache_key, space_digest_ckey, snap.jobs_gen)
        if (ctx._scope_cache_key is not None and space_digest_ckey is not None and not snap.has_dynamic_auth_jobs)
        else None
    )
    cached_jobs_pair = (
        _ACTOR_JOBS_DIGEST_CACHE.get(actor_jobs_key) if actor_jobs_key is not None else None
    )
    if cached_jobs_pair is not None:
        vis_job_ids_fset, jobs_sec_bytes = cached_jobs_pair
        hasher.update(jobs_sec_bytes)
        vis_job_ids_check: set[str] | frozenset[str] = vis_job_ids_fset
    else:
        is_space_full_reader = bool(
            (getattr(actor, "user", None) is not None and actor.user.role == "admin")
            or getattr(actor, "space_role", None) in ("owner", "admin")
        )
        if is_space_full_reader:
            cand_jobs: Iterable[_JobDigestRecord] = snap.sorted_jobs
        else:
            candidate_worker_ids = ctx.visible_workers_read | (
                {"open-connector"} if ctx.visible_sessions else set()
            )
            if candidate_worker_ids:
                cand_jobs = (
                    jrec for jrec in snap.sorted_jobs if jrec.worker_id in candidate_worker_ids
                )
            else:
                cand_jobs = ()

        actor_id = actor.actor_id
        vis_job_d32s: list[bytes] = []
        vis_job_ids_mut: set[str] = set()
        for jrec in cand_jobs:
            try:
                require_job_access(db, actor, jrec, _listing=ctx.listing)
                vis_job_ids_mut.add(jrec.job_id)
                vis_job_d32s.append(
                    jrec.d32_creator
                    if (actor_id and actor_id == jrec.created_by)
                    else jrec.d32_other
                )
            except HTTPException:
                pass
        jobs_sec_bytes = _section_bytes_d32("jobs", len(vis_job_d32s), vis_job_d32s)
        hasher.update(jobs_sec_bytes)
        vis_job_ids_check = vis_job_ids_mut
        if actor_jobs_key is not None:
            _ACTOR_JOBS_DIGEST_CACHE.put(
                actor_jobs_key, (frozenset(vis_job_ids_mut), jobs_sec_bytes)
            )

    # 7) visible notifications (notification_id ASC)
    vis_notif_d32s: list[bytes] = []
    if ctx.actor_uid is not None:
        user_notifs = snap.notifs_by_uid.get(ctx.actor_uid, ())
        if user_notifs:
            vis_obj_set = set(ctx.visible_objectives)
            vis_resp_set = set(ctx.visible_responsibilities)
            for n in user_notifs:
                if n.session_id is not None:
                    if n.session_id not in ctx.visible_sessions:
                        continue
                    if n.source_type == "permission":
                        if n.source_id not in vis_perm_ids:
                            continue
                    elif n.source_type == "session" and n.source_id and n.source_id != n.session_id:
                        if n.source_id not in ctx.visible_sessions:
                            continue
                    elif n.source_type == "job" and n.source_id:
                        if n.source_id in snap.jobs_by_id and n.source_id not in vis_job_ids_check:
                            continue
                else:
                    if not ctx.org_enabled:
                        continue
                    if n.source_type == "organization_objective":
                        if n.source_id not in vis_obj_set:
                            continue
                    elif n.source_type == "organization_responsibility":
                        if n.source_id not in vis_resp_set:
                            continue
                    else:
                        continue
                vis_notif_d32s.append(n.d32)
    _feed_section_d32(hasher, "notifications", len(vis_notif_d32s), vis_notif_d32s)
    return hasher.digest()


def _assemble_digest_fast_cached_scope(
    db: Session,
    actor: Any,
    *,
    space_id: str,
    org_enabled: bool,
    eff_now: datetime,
    actor_uid: str | None,
    scope_cache_key: tuple[Any, ...],
    sc_entry: CachedScopeEntry,
    snap: SpaceDigestSnapshot,
    space_digest_ckey: tuple[int, str, str, str, str],
) -> bytes:
    """Zero-SQL fast path when `CachedScopeEntry` AND `_ACTOR_JOBS_DIGEST_CACHE` hit; falls back to `_ListingAccessSnapshot` only when jobs section misses."""
    actor_jobs_key = (
        (*scope_cache_key, space_digest_ckey, snap.jobs_gen)
        if not snap.has_dynamic_auth_jobs
        else None
    )
    cached_jobs_pair = (
        _ACTOR_JOBS_DIGEST_CACHE.get(actor_jobs_key) if actor_jobs_key is not None else None
    )
    if cached_jobs_pair is None or any(
        wid not in snap.workers_d32 for wid in sc_entry.visible_workers_in_snap
    ):
        fast_snap = _ListingAccessSnapshot(
            db,
            actor,
            "worker.read",
            now=eff_now,
            _verified_in_snapshot=True,
        )
        sorted_ids = list(sc_entry.sorted_authorized_ids)
        vis_set = set(sc_entry.visible_sessions_set) if sc_entry.visible_sessions_set else set(sorted_ids)
        vis_workers_read = set(fast_snap.visible_worker_ids("worker.read"))
        fast_ctx = ActorScopeEvalContext(
            actor=actor,
            space_id=space_id,
            policy_fp="",
            org_enabled=org_enabled,
            now_utc=eff_now,
            snap=fast_snap,
            listing=_JobListingAccess(db, actor, vis_set, snapshot=fast_snap),
            sorted_visible_sessions=sorted_ids,
            all_space_authorized=sc_entry.all_space_authorized,
            visible_sessions=vis_set,
            visible_workers_read=vis_workers_read,
            visible_projects_read=set(sc_entry.visible_projects_read),
            visible_objectives=list(sc_entry.visible_objectives),
            visible_responsibilities=list(sc_entry.visible_responsibilities),
            actor_id_sha="",
            actor_uid=actor_uid,
            actor_uid_sha=None,
            visible_worker_sha256s=set(),
            visible_project_sha256s=set(),
            snap_worker_sha256s=set(),
            inference_worker_sha256s=set(),
            workers_by_sha256={},
            all_nontombstoned_roots_by_worker={},
            preloaded_space_sessions=None,
            org_sources_tag=sc_entry.cached_org_tag or "off",
            _scope_cache_key=scope_cache_key,
            _auth_sids_section_bytes=sc_entry.auth_sids_section_bytes,
        )
        return _assemble_digest_from_space_snapshot(
            db, actor, fast_ctx, snap, space_digest_ckey=space_digest_ckey
        )

    vis_job_ids_fset, jobs_sec_bytes = cached_jobs_pair
    hasher = hashlib.sha256()

    # 1) sorted authorized_session_ids
    if sc_entry.auth_sids_section_bytes:
        hasher.update(sc_entry.auth_sids_section_bytes)
    else:
        _feed_section_d32(
            hasher,
            "authorized_session_ids",
            len(sc_entry.sorted_authorized_ids),
            (snap.sid_str_d32.get(sid) or _item_d32(sid) for sid in sc_entry.sorted_authorized_ids),
        )

    # 2) visible sessions
    vis_sess_d32s = [
        snap.sessions_d32[sid]
        for sid in sc_entry.sorted_authorized_ids
        if sid in snap.sessions_d32
    ]
    _feed_section_d32(hasher, "sessions", len(vis_sess_d32s), vis_sess_d32s)

    # 3) visible timeline
    vis_tl_count = 0
    vis_tl_chunks: list[bytes] = []
    for sid in sc_entry.sorted_authorized_ids:
        tl_entry = snap.timeline_d32_by_sid.get(sid)
        if tl_entry is not None and tl_entry[0] > 0:
            vis_tl_count += tl_entry[0]
            vis_tl_chunks.append(tl_entry[1])
    _feed_section_d32(hasher, "timeline", vis_tl_count, vis_tl_chunks)

    # 4) visible permissions
    vis_sessions = sc_entry.visible_sessions_set
    vis_perm_d32s: list[bytes] = []
    vis_perm_ids: set[str] = set()
    if vis_sessions and snap.sorted_perms:
        for prec in snap.sorted_perms:
            if prec.session_id in vis_sessions:
                vis_perm_ids.add(prec.permission_id)
                vis_perm_d32s.append(prec.d32)
    _feed_section_d32(hasher, "permissions", len(vis_perm_d32s), vis_perm_d32s)

    # 5) visible workers
    vis_worker_d32s = [snap.workers_d32[wid] for wid in sc_entry.visible_workers_in_snap]
    _feed_section_d32(hasher, "workers", len(vis_worker_d32s), vis_worker_d32s)

    # 6) visible jobs (cached section bytes!)
    hasher.update(jobs_sec_bytes)

    # 7) visible notifications
    vis_notif_d32s: list[bytes] = []
    if actor_uid is not None:
        user_notifs = snap.notifs_by_uid.get(actor_uid, ())
        if user_notifs:
            vis_obj_set = set(sc_entry.visible_objectives)
            vis_resp_set = set(sc_entry.visible_responsibilities)
            for n in user_notifs:
                if n.session_id is not None:
                    if n.session_id not in vis_sessions:
                        continue
                    if n.source_type == "permission":
                        if n.source_id not in vis_perm_ids:
                            continue
                    elif n.source_type == "session" and n.source_id and n.source_id != n.session_id:
                        if n.source_id not in vis_sessions:
                            continue
                    elif n.source_type == "job" and n.source_id:
                        if n.source_id in snap.jobs_by_id and n.source_id not in vis_job_ids_fset:
                            continue
                else:
                    if not org_enabled:
                        continue
                    if n.source_type == "organization_objective":
                        if n.source_id not in vis_obj_set:
                            continue
                    elif n.source_type == "organization_responsibility":
                        if n.source_id not in vis_resp_set:
                            continue
                    else:
                        continue
                vis_notif_d32s.append(n.d32)
    _feed_section_d32(hasher, "notifications", len(vis_notif_d32s), vis_notif_d32s)
    return hasher.digest()


def _with_updated_tx_marker(snap: SpaceDigestSnapshot, tx_marker: str | None) -> SpaceDigestSnapshot:
    return SpaceDigestSnapshot(
        head_seq=snap.head_seq,
        schema_token=snap.schema_token,
        tx_marker=tx_marker,
        sid_str_d32=snap.sid_str_d32,
        sessions_d32=snap.sessions_d32,
        session_stubs=snap.session_stubs,
        timeline_rows_by_sid=snap.timeline_rows_by_sid,
        timeline_max_seq_by_sid=snap.timeline_max_seq_by_sid,
        timeline_d32_by_sid=snap.timeline_d32_by_sid,
        total_tl_count=snap.total_tl_count,
        pending_plan_exit_sids=snap.pending_plan_exit_sids,
        perms_by_id=snap.perms_by_id,
        perm_ids_by_sid=snap.perm_ids_by_sid,
        sorted_perms=snap.sorted_perms,
        workers_d32=snap.workers_d32,
        jobs_gen=snap.jobs_gen,
        has_dynamic_auth_jobs=snap.has_dynamic_auth_jobs,
        jobs_by_id=snap.jobs_by_id,
        sorted_jobs=snap.sorted_jobs,
        notifs_by_id=snap.notifs_by_id,
        notif_ids_by_uid=snap.notif_ids_by_uid,
        notifs_by_uid=snap.notifs_by_uid,
        pg_mvcc=snap.pg_mvcc,
    )


def _get_or_advance_space_digest_snapshot(
    db: Session,
    *,
    space_id: str,
    meta: SyncSnapshotMeta,
    acl_state: SpaceAclSnapshotState,
    has_blobs_cols: bool,
    preloaded_sessions: list[AgentSession] | None = None,
    freshness: tuple[bool, tuple[Any, ...], str | None] | None = None,
) -> SpaceDigestSnapshot | None:
    triggers_ok, schema_token, tx_marker = freshness or _probe_db_freshness_state(db)
    ckey = _space_digest_cache_key(db, meta, space_id)
    if not triggers_ok:
        _SPACE_DIGEST_CACHE.evict(ckey)
        return None

    min_rows = _INCREMENTAL_DIGEST_MIN_ROWS

    exact = _SPACE_DIGEST_CACHE.get_exact(ckey, acl_state.head_seq)
    if exact is not None:
        if exact.schema_token != schema_token:
            _SPACE_DIGEST_CACHE.evict(ckey)
        elif exact.tx_marker == tx_marker:
            if exact.total_entities <= min_rows:
                _SPACE_DIGEST_CACHE.evict(ckey)
                return None
            return exact

    if _SPACE_DIGEST_CACHE.get_latest(ckey) is None:
        if not _space_exceeds_incremental_min_rows(db, space_id, min_rows):
            return None

    with _SPACE_DIGEST_CACHE.key_lock(ckey):
        exact = _SPACE_DIGEST_CACHE.get_exact(ckey, acl_state.head_seq)
        unlogged_invalidated = False
        if exact is not None:
            if exact.schema_token != schema_token:
                _SPACE_DIGEST_CACHE.evict(ckey)
                unlogged_invalidated = True
            elif exact.tx_marker == tx_marker:
                if exact.total_entities <= min_rows:
                    _SPACE_DIGEST_CACHE.evict(ckey)
                    return None
                return exact
            else:
                # PostgreSQL snapshot marker advanced at equal head_seq (worker heartbeat / other space / Ordering B replica commit)
                conn = db.connection()
                if (
                    conn.dialect.name == "postgresql"
                    and exact.pg_mvcc is not None
                    and _pg_query_space_mvcc_agg6(conn, space_id) == exact.pg_mvcc.agg6
                ):
                    refreshed = _with_updated_tx_marker(exact, tx_marker)
                    _SPACE_DIGEST_CACHE.put(ckey, refreshed)
                    return refreshed
                _SPACE_DIGEST_CACHE.evict(ckey)
                _INTERNAL_SCOPE_CACHE.clear()
                unlogged_invalidated = True

        latest = _SPACE_DIGEST_CACHE.get_latest(ckey)
        reuse_exact_jobs: (
            tuple[dict[str, _JobDigestRecord], tuple[_JobDigestRecord, ...], int, bool] | None
        ) = None
        prev_jobs_by_id: dict[str, _JobDigestRecord] | None = None

        if latest is not None and not unlogged_invalidated:
            if latest.schema_token != schema_token:
                _SPACE_DIGEST_CACHE.evict(ckey)
                _INTERNAL_SCOPE_CACHE.clear()
                latest = None
            elif latest.head_seq > acl_state.head_seq:
                return None
            elif acl_state.pruned_through_seq <= latest.head_seq < acl_state.head_seq:
                advanced, adv_unlogged = _advance_space_digest_snapshot(
                    db,
                    latest,
                    space_id=space_id,
                    target_head_seq=acl_state.head_seq,
                    schema_token=schema_token,
                    tx_marker=tx_marker,
                    has_blobs_cols=has_blobs_cols,
                )
                if advanced is not None:
                    if advanced.total_entities <= min_rows:
                        _SPACE_DIGEST_CACHE.evict(ckey)
                        return None
                    _SPACE_DIGEST_CACHE.put(ckey, advanced)
                    return advanced

                if adv_unlogged:
                    _SPACE_DIGEST_CACHE.evict(ckey)
                    _INTERNAL_SCOPE_CACHE.clear()
                    unlogged_invalidated = True
                else:
                    # Backlog > MAX_INCREMENTAL_CHANGELOG_ROWS while changelog is unpruned & triggers stayed intact:
                    # if zero 'job' rows exist in the backlog, reuse prev jobs 100% untouched (0 jobs/job_blobs SQL)!
                    conn = db.connection()
                    pg_jobs_mvcc_intact = True
                    if conn.dialect.name == "postgresql":
                        pg_jobs_mvcc_intact = bool(
                            latest.pg_mvcc is not None
                            and _pg_query_space_mvcc_agg6(conn, space_id)[4] == latest.pg_mvcc.agg6[4]
                        )
                    has_job_cl = (
                        conn.execute(
                            text(
                                "SELECT 1 FROM space_changelog "
                                "WHERE space_id = :sp AND seq > :h0 AND seq <= :h1 AND entity_type = 'job' "
                                "LIMIT 1"
                            ),
                            {
                                "sp": space_id,
                                "h0": int(latest.head_seq),
                                "h1": int(acl_state.head_seq),
                            },
                        ).first()
                    )
                    if has_job_cl is None and pg_jobs_mvcc_intact:
                        reuse_exact_jobs = (
                            latest.jobs_by_id,
                            latest.sorted_jobs,
                            latest.jobs_gen,
                            latest.has_dynamic_auth_jobs,
                        )
                    elif conn.dialect.name != "postgresql" or latest.pg_mvcc is not None:
                        prev_jobs_by_id = latest.jobs_by_id
            elif latest.head_seq < acl_state.head_seq:
                # Pruned boundary crossed with triggers intact: reuse unchanged cold job records by row_version_sig!
                prev_jobs_by_id = latest.jobs_by_id

        built = _build_full_space_digest_snapshot(
            db,
            space_id=space_id,
            head_seq=acl_state.head_seq,
            schema_token=schema_token,
            tx_marker=tx_marker,
            has_blobs_cols=has_blobs_cols,
            preloaded_sessions=preloaded_sessions,
            reuse_exact_jobs=reuse_exact_jobs,
            prev_jobs_by_id=prev_jobs_by_id,
        )
        if built.total_entities <= min_rows:
            _SPACE_DIGEST_CACHE.evict(ckey)
            return None
        _SPACE_DIGEST_CACHE.put(ckey, built)
        return built


def compute_canonical_visible_digest(
    db: Session,
    actor: Any,
    *,
    policy_fp: str = "",
    org_enabled: bool = False,
    now_utc: datetime | None = None,
    _ctx: ActorScopeEvalContext | None = None,
    _known_blobs_schema: bool | None = None,
    use_incremental_cache: bool = False,
    _meta: SyncSnapshotMeta | None = None,
    _acl_state: SpaceAclSnapshotState | None = None,
) -> bytes:
    """Compute the 32-byte SHA-256 over all 7 ordered logical output streams (`v2.20` lines 214-222)."""
    ctx = _ctx or build_actor_scope_eval_context(
        db,
        actor,
        policy_fp=policy_fp,
        org_enabled=org_enabled,
        now_utc=now_utc,
    )
    space_id = ctx.space_id
    has_blobs_cols = (
        _known_blobs_schema
        if _known_blobs_schema is not None
        else has_job_blobs_schema(db)
    )

    if (
        use_incremental_cache
        and _meta is not None
        and _acl_state is not None
        and _meta.has_phase2_schema
        and _meta.db_incarnation
        and _meta.restore_id
        and not db.dirty
        and not db.new
        and not db.deleted
    ):
        cached_snap = _get_or_advance_space_digest_snapshot(
            db,
            space_id=space_id,
            meta=_meta,
            acl_state=_acl_state,
            has_blobs_cols=has_blobs_cols,
            preloaded_sessions=ctx.preloaded_space_sessions,
        )
        if cached_snap is not None:
            return _assemble_digest_from_space_snapshot(
                db,
                actor,
                ctx,
                cached_snap,
                space_digest_ckey=_space_digest_cache_key(db, _meta, space_id),
            )

    hasher = hashlib.sha256()

    def _feed_section(tag: str, items: list[Any]) -> None:
        _feed_section_d32(hasher, tag, len(items), (_item_d32(it) for it in items))

    # 1) sorted authorized_session_ids
    _feed_section("authorized_session_ids", ctx.sorted_visible_sessions)

    # 2) visible sessions (session_id ASC)
    if ctx.sorted_visible_sessions:
        if ctx.preloaded_space_sessions is not None:
            vis_sess_objs = [s for s in ctx.preloaded_space_sessions if s.session_id in ctx.visible_sessions]
        elif ctx.all_space_authorized or len(ctx.sorted_visible_sessions) > 900:
            all_sess = (
                db.query(AgentSession)
                .filter(AgentSession.space_id == space_id)
                .order_by(AgentSession.session_id.asc())
                .all()
            )
            vis_sess_objs = [s for s in all_sess if s.session_id in ctx.visible_sessions]
        else:
            vis_sess_objs = (
                db.query(AgentSession)
                .filter(
                    AgentSession.space_id == space_id,
                    AgentSession.session_id.in_(ctx.sorted_visible_sessions),
                )
                .order_by(AgentSession.session_id.asc())
                .all()
            )
        vis_sess_objs.sort(key=lambda s: s.session_id)
    else:
        vis_sess_objs = []
    sess_by_id: dict[str, AgentSession] = {s.session_id: s for s in vis_sess_objs}
    _feed_section("sessions", [_canonical_session_logical_dict(s) for s in vis_sess_objs])

    # Load visible permissions before scanning timeline so we only retain plan_exit timeline rows when needed
    if ctx.sorted_visible_sessions:
        if ctx.all_space_authorized or len(ctx.sorted_visible_sessions) > 900:
            all_perms = (
                db.query(AgentPermission)
                .filter(AgentPermission.space_id == space_id)
                .order_by(AgentPermission.permission_id.asc())
                .all()
            )
            vis_perms = [p for p in all_perms if p.session_id in ctx.visible_sessions]
        else:
            vis_perms = (
                db.query(AgentPermission)
                .filter(
                    AgentPermission.space_id == space_id,
                    AgentPermission.session_id.in_(ctx.sorted_visible_sessions),
                )
                .order_by(AgentPermission.permission_id.asc())
                .all()
            )
        vis_perms.sort(key=lambda p: p.permission_id)
    else:
        vis_perms = []

    pending_plan_sids = {
        p.session_id for p in vis_perms if p.status == "pending" and p.kind == "plan_exit"
    }

    # 3) visible timeline ((session_id ASC, seq ASC)) via Core tuples (0 ORM InstanceState overhead!)
    if ctx.sorted_visible_sessions:
        if ctx.all_space_authorized or len(ctx.sorted_visible_sessions) > 900:
            all_tl = db.execute(
                select(*_TIMELINE_SELECT_COLS)
                .where(AgentTimeline.space_id == space_id)
                .order_by(AgentTimeline.session_id.asc(), AgentTimeline.seq.asc())
            ).all()
            vis_tl = [t for t in all_tl if t.session_id in ctx.visible_sessions]
        else:
            vis_tl = db.execute(
                select(*_TIMELINE_SELECT_COLS)
                .where(
                    AgentTimeline.space_id == space_id,
                    AgentTimeline.session_id.in_(ctx.sorted_visible_sessions),
                )
                .order_by(AgentTimeline.session_id.asc(), AgentTimeline.seq.asc())
            ).all()
        vis_tl.sort(key=lambda t: (t.session_id, t.seq))
    else:
        vis_tl = []
    _feed_section("timeline", [timeline_item_out(t) for t in vis_tl])

    # Build in-memory plan_exit cache ONLY for sessions referenced by pending plan_exit permissions
    plan_cache: dict[tuple[str | None, str], tuple[AgentSession | None, list[Any]]] = {}
    if pending_plan_sids:
        tl_by_sid: dict[str, list[Any]] = {}
        for t in vis_tl:
            if t.session_id in pending_plan_sids:
                tl_by_sid.setdefault(t.session_id, []).append(t)
        for sid in pending_plan_sids:
            rows_desc = sorted(
                tl_by_sid.get(sid, []),
                key=lambda item: (item.created_at or datetime.min, item.seq),
                reverse=True,
            )[:500]
            plan_cache[(space_id, sid)] = (sess_by_id.get(sid), rows_desc)

    # 4) visible permissions (permission_id ASC)
    perm_dicts: list[dict[str, Any]] = []
    vis_perm_ids: set[str] = set()
    for p in vis_perms:
        vis_perm_ids.add(p.permission_id)
        p_out = permission_out(p)
        if is_pending_plan_exit_superseded_in_memory(db, p, _cache=plan_cache):
            p_out["status"] = "expired"
            p_out["response"] = {"action": "expired", "reason": "timeline_no_longer_waiting"}
        perm_dicts.append(p_out)
    _feed_section("permissions", perm_dicts)

    # 5) visible workers (worker_id ASC, excluding last_heartbeat_at)
    vis_worker_objs = [
        ctx.snap._workers[wid][0]
        for wid in sorted(ctx.visible_workers_read)
        if wid in ctx.snap._workers
    ]
    _feed_section(
        "workers",
        [
            {k: v for k, v in worker_out(w).items() if k != "last_heartbeat_at"}
            for w in vis_worker_objs
        ],
    )

    # 6) visible jobs (job_id ASC, hydrated via resolve_job_bodies_batch / resolve_job_body)
    is_space_full_reader = bool(
        (getattr(actor, "user", None) is not None and actor.user.role == "admin")
        or getattr(actor, "space_role", None) in ("owner", "admin")
    )
    all_space_jobs_scanned = False
    if is_space_full_reader:
        all_space_jobs_scanned = True
        job_q = db.query(Job).filter(Job.space_id == space_id)
        if has_blobs_cols:
            job_q = job_q.options(undefer(Job.body_pruned_at), undefer(Job.cold_mask))
        cand_jobs = job_q.order_by(Job.job_id.asc()).all()
    else:
        candidate_worker_ids = sorted(
            ctx.visible_workers_read | ({"open-connector"} if ctx.visible_sessions else set())
        )
        if candidate_worker_ids:
            job_q = db.query(Job).filter(
                Job.space_id == space_id,
                Job.worker_id.in_(candidate_worker_ids),
            )
            if has_blobs_cols:
                job_q = job_q.options(undefer(Job.body_pruned_at), undefer(Job.cold_mask))
            cand_jobs = job_q.order_by(Job.job_id.asc()).all()
        else:
            cand_jobs = []
    cand_jobs.sort(key=lambda j: j.job_id)

    any_cold_jobs = bool(
        has_blobs_cols and any(int(j.__dict__.get("cold_mask") or 0) != 0 for j in cand_jobs)
    )
    hydrated_bodies = resolve_job_bodies_batch(db, cand_jobs) if any_cold_jobs else {}
    vis_jobs: list[tuple[Job, str, str | None, str | None]] = []
    vis_job_ids: set[str] = set()
    cand_job_ids_seen: set[str] = set()
    for j in cand_jobs:
        cand_job_ids_seen.add(j.job_id)
        if any_cold_jobs:
            p_txt, r_txt, e_txt = hydrated_bodies.get(j.job_id) or resolve_job_body(db, j)
        else:
            p_txt = j.payload_json if j.payload_json is not None else "{}"
            r_txt = j.result_text
            e_txt = j.error_text
        auth_view = SimpleNamespace(
            space_id=j.space_id,
            job_id=j.job_id,
            worker_id=j.worker_id,
            kind=j.kind,
            target_session_id=j.target_session_id,
            workspace_root=j.workspace_root,
            payload_json=p_txt,
            created_by=j.created_by,
            cold_mask=0,
        )
        try:
            require_job_access(db, actor, auth_view, _listing=ctx.listing)
            vis_jobs.append((j, p_txt, r_txt, e_txt))
            vis_job_ids.add(j.job_id)
        except HTTPException:
            pass

    _feed_section(
        "jobs",
        [
            _canonical_job_logical_dict(
                j,
                payload_json=p_txt,
                result_text=r_txt,
                error_text=e_txt,
                reader_id=actor.actor_id,
            )
            for j, p_txt, r_txt, e_txt in vis_jobs
        ],
    )

    # 7) visible notifications (notification_id ASC, recipient_user_id == actor.user.id + source filter + notification_access_allowed)
    if ctx.actor_uid is not None:
        notif_candidates = (
            db.query(NotificationRecord)
            .filter(
                NotificationRecord.space_id == space_id,
                NotificationRecord.recipient_user_id == ctx.actor_uid,
            )
            .order_by(NotificationRecord.notification_id.asc())
            .all()
        )
        notif_candidates.sort(key=lambda n: n.notification_id)
    else:
        notif_candidates = []

    # Check if any notification references a job_id outside cand_job_ids_seen (so we know whether that job exists on a hidden worker vs doesn't exist)
    existing_hidden_job_ids: set[str] = set()
    if not all_space_jobs_scanned:
        unknown_ref_job_ids = {
            n.source_id
            for n in notif_candidates
            if n.session_id is not None
            and n.source_type == "job"
            and n.source_id
            and n.source_id not in cand_job_ids_seen
        }
        if unknown_ref_job_ids:
            existing_hidden_job_ids = set(
                db.scalars(
                    select(Job.job_id).where(
                        Job.space_id == space_id,
                        Job.job_id.in_(sorted(unknown_ref_job_ids)),
                    )
                ).all()
            )

    vis_obj_set = set(ctx.visible_objectives)
    vis_resp_set = set(ctx.visible_responsibilities)
    vis_notif_dicts: list[dict[str, Any]] = []
    for n in notif_candidates:
        if n.session_id is not None:
            if n.session_id not in ctx.visible_sessions:
                continue
            if n.source_type == "permission":
                if n.source_id not in vis_perm_ids:
                    continue
            elif n.source_type == "session" and n.source_id and n.source_id != n.session_id:
                if n.source_id not in ctx.visible_sessions:
                    continue
            elif n.source_type == "job" and n.source_id:
                if n.source_id in cand_job_ids_seen:
                    if n.source_id not in vis_job_ids:
                        continue
                elif n.source_id in existing_hidden_job_ids:
                    # Job exists on a worker invisible to actor -> require_job_access denies!
                    continue
        else:
            if not ctx.org_enabled:
                continue
            if n.source_type == "organization_objective":
                if n.source_id not in vis_obj_set:
                    continue
            elif n.source_type == "organization_responsibility":
                if n.source_id not in vis_resp_set:
                    continue
            else:
                continue
        vis_notif_dicts.append(notification_out(n))

    _feed_section("notifications", vis_notif_dicts)
    return hasher.digest()


def _query_actor_grant_tuples_for_cache(
    db: Session,
    *,
    space_id: str,
    user_id: str | None,
    now_utc: datetime,
) -> tuple[tuple[tuple[Any, ...], ...], tuple[tuple[Any, ...], ...]]:
    if not user_id:
        return (), ()
    rows = db.execute(
        text(
            "SELECT 'w' AS k, wg.worker_id AS tid, wg.worker_grant_id AS gid, wg.state, "
            "wg.capabilities_json, wg.version, wg.expires_at, NULL AS archived_at "
            "FROM worker_grants wg "
            "JOIN workers w ON w.space_id = wg.space_id AND w.worker_id = wg.worker_id "
            "WHERE wg.space_id = :sp AND wg.user_id = :uid "
            "UNION ALL "
            "SELECT 'p' AS k, pg.project_id AS tid, pg.project_grant_id AS gid, pg.state, "
            "pg.capabilities_json, pg.version, NULL AS expires_at, wp.archived_at "
            "FROM project_grants pg "
            "JOIN work_projects wp ON wp.space_id = pg.space_id AND wp.project_id = pg.project_id "
            "WHERE pg.space_id = :sp AND pg.user_id = :uid"
        ),
        {"sp": space_id, "uid": user_id},
    ).all()
    wg_items: list[tuple[Any, ...]] = []
    pg_items: list[tuple[Any, ...]] = []
    for r in rows:
        kind_tag, tid, gid, st, caps_json, ver, exp_at, arch_at = r
        norm_caps = canonical_json_str(loads_json(str(caps_json or "{}"), {}))
        if str(kind_tag) == "w":
            exp_dt = None
            if isinstance(exp_at, datetime):
                exp_dt = _naive_utc(exp_at)
            elif isinstance(exp_at, str) and exp_at.strip():
                try:
                    exp_dt = _naive_utc(datetime.fromisoformat(exp_at.replace("Z", "+00:00")))
                except ValueError:
                    exp_dt = None
            is_exp = bool(exp_dt is not None and exp_dt <= now_utc)
            wg_items.append((str(tid), str(gid), str(st), norm_caps, int(ver or 1), is_exp))
        else:
            pg_items.append((str(tid), str(gid), str(st), norm_caps, int(ver or 1), arch_at is not None))
    wg_items.sort(key=lambda x: (x[0], x[1]))
    pg_items.sort(key=lambda x: (x[0], x[1]))
    return (
        tuple((x[0], x[2], x[3], x[4], x[5]) for x in wg_items),
        tuple((x[0], x[2], x[3], x[4], x[5]) for x in pg_items),
    )


def _query_org_sources_tag(db: Session, space_id: str, org_enabled: bool) -> str:
    if not org_enabled:
        return "off"
    org_rows = db.execute(
        text(
            "SELECT 'o' AS k, id, project_ids_json FROM organization_objectives WHERE space_id = :sp "
            "UNION ALL "
            "SELECT 'r' AS k, id, project_ids_json FROM organization_responsibilities WHERE space_id = :sp"
        ),
        {"sp": space_id},
    ).all()
    parts = sorted((str(r[0]), str(r[1]), str(r[2] or "[]")) for r in org_rows)
    return hashlib.sha256(canonical_json_bytes(parts)).hexdigest()[:32]


def resolve_inbox_scope_and_cursor(
    db: Session,
    actor: Any,
    *,
    meta: SyncSnapshotMeta,
    acl_state: SpaceAclSnapshotState,
    now_utc: datetime,
    settings: Settings,
    known_acl_token: str,
    preload_full_sessions_on_miss: bool = False,
) -> tuple[list[str], bool, str, str, list[AgentSession] | None]:
    """Compute `(authorized_ids, all_authorized, acl_token, stream_cursor, preloaded_sessions)` inside snapshot."""
    eff_now = _naive_utc(now_utc) or datetime.utcnow()
    if not meta.has_phase2_schema or meta.primary_signing_key is None or meta.fernet is None:
        auth_ids, all_auth = _authorized_session_scope(db, actor)
        auth_ids.sort()
        return auth_ids, all_auth, "", "", None

    space_id = str(actor.space_id)
    membership_role = (
        actor.space_membership.role
        if getattr(actor, "space_membership", None) is not None
        else (actor.space_role or "")
    )
    user_global_role = actor.user.role if getattr(actor, "user", None) is not None else None
    org_enabled = bool(settings.organization_enabled)
    prefix8 = (
        meta.db_incarnation,
        meta.restore_id,
        meta.policy_fp,
        space_id,
        acl_state.acl_epoch,
        actor.actor_id,
        membership_role,
        user_global_role,
    )

    actor_uid = actor.user.id if getattr(actor, "user", None) is not None else None
    cached_entry: CachedScopeEntry | None = None
    cache_key: tuple[Any, ...] | None = None
    freshness = _probe_db_freshness_state(db)
    triggers_ok, cur_schema_token, cur_tx_marker = freshness
    space_ckey = _space_digest_cache_key(db, meta, space_id)

    if triggers_ok:
        fast_hit = _INTERNAL_SCOPE_CACHE.get_fast_by_prefix8(
            prefix8,
            eff_now=eff_now,
            schema_token=cur_schema_token,
            tx_marker=cur_tx_marker,
        )
        if fast_hit is not None:
            cache_key, cached_entry = fast_hit
        elif _INTERNAL_SCOPE_CACHE.has_prefix(prefix8):
            wg_tuple, pg_tuple = _query_actor_grant_tuples_for_cache(
                db,
                space_id=space_id,
                user_id=actor_uid,
                now_utc=eff_now,
            )
            cache_key = (*prefix8, wg_tuple, pg_tuple)
            cached_entry = _INTERNAL_SCOPE_CACHE.get(cache_key)

    if cached_entry is not None and triggers_ok:
        sorted_ids = list(cached_entry.sorted_authorized_ids)
        all_auth = cached_entry.all_space_authorized
        auth_sha = cached_entry.authorized_ids_sha256
        acl_tok = compute_acl_token(
            primary_signing_key=meta.primary_signing_key,
            db_incarnation=meta.db_incarnation,
            restore_id=meta.restore_id,
            policy_fp=meta.policy_fp,
            space_id=space_id,
            actor_id=actor.actor_id,
            membership_role=membership_role,
            authorized_ids_sha256=auth_sha,
        )
        cur_org_tag = _query_org_sources_tag(db, space_id, org_enabled)
        if (
            cached_entry.scope_set_tag is not None
            and cached_entry.head_logical_digest is not None
            and cached_entry.cached_head_seq == acl_state.head_seq
            and cached_entry.cached_org_tag == cur_org_tag
            and cached_entry.cached_schema_token == cur_schema_token
            and cached_entry.cached_tx_marker == cur_tx_marker
        ):
            s_cursor = pack_stream_cursor(
                fernet=meta.fernet,
                db_incarnation=meta.db_incarnation,
                restore_id=meta.restore_id,
                actor_id=actor.actor_id,
                space_id=space_id,
                scanned_seq=acl_state.head_seq,
                has_head_digest=True,
                scope_set_tag=cached_entry.scope_set_tag,
                head_logical_digest=cached_entry.head_logical_digest,
            )
            return sorted_ids, all_auth, acl_tok, s_cursor, None

        # Fast incremental path when ACL epoch, grants, triggers, and org sources are unchanged!
        if (
            cached_entry.scope_set_tag is not None
            and cached_entry.cached_org_tag == cur_org_tag
            and cached_entry.cached_schema_token == cur_schema_token
            and not db.dirty
            and not db.new
            and not db.deleted
        ):
            cached_snap = _get_or_advance_space_digest_snapshot(
                db,
                space_id=space_id,
                meta=meta,
                acl_state=acl_state,
                has_blobs_cols=True,
                preloaded_sessions=None,
                freshness=freshness,
            )
            if (
                cached_snap is not None
                and cache_key is not None
                and _INTERNAL_SCOPE_CACHE.get(cache_key) is not None
            ):
                head_digest = _assemble_digest_fast_cached_scope(
                    db,
                    actor,
                    space_id=space_id,
                    org_enabled=org_enabled,
                    eff_now=eff_now,
                    actor_uid=actor_uid,
                    scope_cache_key=cache_key,
                    sc_entry=cached_entry,
                    snap=cached_snap,
                    space_digest_ckey=space_ckey,
                )
                _INTERNAL_SCOPE_CACHE.put(
                    cache_key,
                    CachedScopeEntry(
                        sorted_authorized_ids=cached_entry.sorted_authorized_ids,
                        all_space_authorized=all_auth,
                        authorized_ids_sha256=auth_sha,
                        scope_set_tag=cached_entry.scope_set_tag,
                        head_logical_digest=head_digest,
                        cached_head_seq=acl_state.head_seq,
                        cached_org_tag=cur_org_tag,
                        cached_schema_token=cur_schema_token,
                        cached_tx_marker=cur_tx_marker,
                        visible_projects_read=cached_entry.visible_projects_read,
                        visible_objectives=cached_entry.visible_objectives,
                        visible_responsibilities=cached_entry.visible_responsibilities,
                        visible_sessions_set=cached_entry.visible_sessions_set,
                        visible_workers_in_snap=cached_entry.visible_workers_in_snap,
                        auth_sids_section_bytes=cached_entry.auth_sids_section_bytes,
                        next_grant_expiry_utc=cached_entry.next_grant_expiry_utc,
                    ),
                )
                s_cursor = pack_stream_cursor(
                    fernet=meta.fernet,
                    db_incarnation=meta.db_incarnation,
                    restore_id=meta.restore_id,
                    actor_id=actor.actor_id,
                    space_id=space_id,
                    scanned_seq=acl_state.head_seq,
                    has_head_digest=True,
                    scope_set_tag=cached_entry.scope_set_tag,
                    head_logical_digest=head_digest,
                )
                return sorted_ids, all_auth, acl_tok, s_cursor, None

        space_already_cached = triggers_ok and _SPACE_DIGEST_CACHE.has_space(space_ckey)
        ctx = build_actor_scope_eval_context(
            db,
            actor,
            policy_fp=meta.policy_fp,
            org_enabled=org_enabled,
            now_utc=eff_now,
            load_full_sessions=(preload_full_sessions_on_miss and not space_already_cached),
            verified_in_snapshot=True,
        )
        assert cache_key is not None
        auth_sids_sec = _section_bytes_d32(
            "authorized_session_ids",
            len(ctx.sorted_visible_sessions),
            (_item_d32(s) for s in ctx.sorted_visible_sessions),
        )
        ctx._scope_cache_key = cache_key
        ctx._auth_sids_section_bytes = auth_sids_sec
        scope_tag = compute_scope_set_tag(
            db,
            actor,
            policy_fp=meta.policy_fp,
            org_enabled=org_enabled,
            now_utc=eff_now,
            _ctx=ctx,
        )
        head_digest = compute_canonical_visible_digest(
            db,
            actor,
            policy_fp=meta.policy_fp,
            org_enabled=org_enabled,
            now_utc=eff_now,
            _ctx=ctx,
            _known_blobs_schema=True,
            use_incremental_cache=True,
            _meta=meta,
            _acl_state=acl_state,
        )
        if triggers_ok:
            fut_expiries_r = [
                _naive_utc(g.expires_at)
                for _w, g in ctx.snap._workers.values()
                if g.expires_at is not None and _naive_utc(g.expires_at) > eff_now
            ]
            next_exp_r = min(fut_expiries_r) if fut_expiries_r else None
            _INTERNAL_SCOPE_CACHE.put(
                cache_key,
                CachedScopeEntry(
                    sorted_authorized_ids=tuple(ctx.sorted_visible_sessions),
                    all_space_authorized=ctx.all_space_authorized,
                    authorized_ids_sha256=hashlib.sha256(
                        canonical_json_bytes(ctx.sorted_visible_sessions)
                    ).hexdigest(),
                    scope_set_tag=scope_tag,
                    head_logical_digest=head_digest,
                    cached_head_seq=acl_state.head_seq,
                    cached_org_tag=ctx.org_sources_tag,
                    cached_schema_token=cur_schema_token,
                    cached_tx_marker=cur_tx_marker,
                    visible_projects_read=tuple(sorted(ctx.visible_projects_read)),
                    visible_objectives=tuple(ctx.visible_objectives),
                    visible_responsibilities=tuple(ctx.visible_responsibilities),
                    visible_sessions_set=frozenset(ctx.visible_sessions),
                    visible_workers_in_snap=tuple(
                        wid for wid in sorted(ctx.visible_workers_read) if wid in ctx.snap._workers
                    ),
                    auth_sids_section_bytes=auth_sids_sec,
                    next_grant_expiry_utc=next_exp_r,
                ),
            )
        s_cursor = pack_stream_cursor(
            fernet=meta.fernet,
            db_incarnation=meta.db_incarnation,
            restore_id=meta.restore_id,
            actor_id=actor.actor_id,
            space_id=space_id,
            scanned_seq=acl_state.head_seq,
            has_head_digest=True,
            scope_set_tag=scope_tag,
            head_logical_digest=head_digest,
        )
        return (
            list(ctx.sorted_visible_sessions),
            ctx.all_space_authorized,
            acl_tok,
            s_cursor,
            ctx.preloaded_space_sessions,
        )

    # Full miss: build context + scope_set_tag + head_logical_digest in 1 unified pass
    space_already_cached = triggers_ok and _SPACE_DIGEST_CACHE.has_space(space_ckey)
    ctx = build_actor_scope_eval_context(
        db,
        actor,
        policy_fp=meta.policy_fp,
        org_enabled=org_enabled,
        now_utc=eff_now,
        load_full_sessions=(preload_full_sessions_on_miss and not space_already_cached),
        verified_in_snapshot=True,
    )
    snap = ctx.snap
    snap._ensure_projects_loaded()
    wg_rows = sorted(
        (grant for _w, grant in snap._workers.values()),
        key=lambda g: (g.worker_id, g.worker_grant_id),
    )
    wg_tuple = tuple(
        (
            wg.worker_id,
            wg.state,
            canonical_json_str(loads_json(wg.capabilities_json, {})),
            int(wg.version or 1),
            bool(wg.expires_at is not None and _naive_utc(wg.expires_at) <= eff_now),
        )
        for wg in wg_rows
    )
    pg_tuple = tuple(
        (
            pid,
            snap._project_scalars[pid][0],
            canonical_json_str(loads_json(snap._project_scalars[pid][1], {})),
            int(snap._project_versions.get(pid, 1)),
            bool(snap._project_scalars[pid][2] is not None),
        )
        for pid in sorted(snap._project_scalars.keys())
    )
    full_key = (*prefix8, wg_tuple, pg_tuple)
    auth_sids_sec = _section_bytes_d32(
        "authorized_session_ids",
        len(ctx.sorted_visible_sessions),
        (_item_d32(s) for s in ctx.sorted_visible_sessions),
    )
    if triggers_ok:
        ctx._scope_cache_key = full_key
        ctx._auth_sids_section_bytes = auth_sids_sec

    scope_tag = compute_scope_set_tag(
        db,
        actor,
        policy_fp=meta.policy_fp,
        org_enabled=org_enabled,
        now_utc=eff_now,
        _ctx=ctx,
    )
    head_digest = compute_canonical_visible_digest(
        db,
        actor,
        policy_fp=meta.policy_fp,
        org_enabled=org_enabled,
        now_utc=eff_now,
        _ctx=ctx,
        _known_blobs_schema=True,
        use_incremental_cache=True,
        _meta=meta,
        _acl_state=acl_state,
    )
    auth_sha = hashlib.sha256(canonical_json_bytes(ctx.sorted_visible_sessions)).hexdigest()
    acl_tok = compute_acl_token(
        primary_signing_key=meta.primary_signing_key,
        db_incarnation=meta.db_incarnation,
        restore_id=meta.restore_id,
        policy_fp=meta.policy_fp,
        space_id=space_id,
        actor_id=actor.actor_id,
        membership_role=membership_role,
        authorized_ids_sha256=auth_sha,
    )
    if triggers_ok:
        fut_expiries_f = [
            _naive_utc(wg.expires_at)
            for wg in wg_rows
            if wg.expires_at is not None and _naive_utc(wg.expires_at) > eff_now
        ]
        next_exp_f = min(fut_expiries_f) if fut_expiries_f else None
        _INTERNAL_SCOPE_CACHE.put(
            full_key,
            CachedScopeEntry(
                sorted_authorized_ids=tuple(ctx.sorted_visible_sessions),
                all_space_authorized=ctx.all_space_authorized,
                authorized_ids_sha256=auth_sha,
                scope_set_tag=scope_tag,
                head_logical_digest=head_digest,
                cached_head_seq=acl_state.head_seq,
                cached_org_tag=ctx.org_sources_tag,
                cached_schema_token=cur_schema_token,
                cached_tx_marker=cur_tx_marker,
                visible_projects_read=tuple(sorted(ctx.visible_projects_read)),
                visible_objectives=tuple(ctx.visible_objectives),
                visible_responsibilities=tuple(ctx.visible_responsibilities),
                visible_sessions_set=frozenset(ctx.visible_sessions),
                visible_workers_in_snap=tuple(
                    wid for wid in sorted(ctx.visible_workers_read) if wid in snap._workers
                ),
                auth_sids_section_bytes=auth_sids_sec,
                next_grant_expiry_utc=next_exp_f,
            ),
        )
    s_cursor = pack_stream_cursor(
        fernet=meta.fernet,
        db_incarnation=meta.db_incarnation,
        restore_id=meta.restore_id,
        actor_id=actor.actor_id,
        space_id=space_id,
        scanned_seq=acl_state.head_seq,
        has_head_digest=True,
        scope_set_tag=scope_tag,
        head_logical_digest=head_digest,
    )
    return (
        list(ctx.sorted_visible_sessions),
        ctx.all_space_authorized,
        acl_tok,
        s_cursor,
        ctx.preloaded_space_sessions,
    )


# ============================================================================
# Job Descriptor Authorization & `scope_descriptor_matches_actor`
# ============================================================================


def job_auth_desc_allowed(
    db: Session,
    actor: Any,
    job_desc: Any,
    listing: _JobListingAccess,
) -> bool:
    """Reconstruct a scalar `Job` stub from the 16-field `full_job_auth_desc` and check `require_job_access`."""
    if not isinstance(job_desc, Mapping):
        return False
    p_dict: dict[str, Any] = {}
    if job_desc.get("p_target_sid") is not None:
        p_dict["target_session_id"] = job_desc["p_target_sid"]
    if job_desc.get("p_sid") is not None:
        p_dict["session_id"] = job_desc["p_sid"]
    if job_desc.get("p_source_sid_present"):
        p_dict["source_session_id"] = job_desc.get("p_source_sid")
    if job_desc.get("p_root") is not None:
        p_dict["workspace_root"] = job_desc["p_root"]
    if job_desc.get("extra_dirs") is not None:
        p_dict["controls"] = {"extra_workspace_dirs": job_desc["extra_dirs"]}
    if job_desc.get("has_work_exec"):
        wexec: dict[str, Any] = {}
        if job_desc.get("run_id") is not None:
            wexec["run_id"] = job_desc["run_id"]
        p_dict["work_execution"] = wexec
    if job_desc.get("handoff_auth_present"):
        p_dict["handoff_authorization"] = job_desc.get("handoff_auth")

    stub_job = SimpleNamespace(
        space_id=actor.space_id,
        job_id=job_desc.get("job_id") or "",
        worker_id=job_desc.get("worker_id"),
        kind=job_desc.get("kind") or "",
        created_by=job_desc.get("created_by"),
        target_session_id=job_desc.get("target_session_id"),
        workspace_root=job_desc.get("workspace_root"),
        payload_json=json_compact(p_dict),
        cold_mask=0,
    )
    try:
        require_job_access(db, actor, stub_job, _listing=listing)
        return True
    except (HTTPException, AttributeError, TypeError, KeyError, ValueError):
        return False


def _col_val(row_cols: Any, name: str) -> str | None:
    if row_cols is None:
        return None
    if isinstance(row_cols, Mapping):
        return row_cols.get(name)
    return getattr(row_cols, name, None)


def scope_descriptor_matches_actor(
    db: Session,
    actor: Any,
    scope_kind: str,
    scope_json: str,
    *,
    row_cols: Any = None,
    org_enabled: bool = False,
    listing: _JobListingAccess | None = None,
    _ctx: ActorScopeEvalContext | None = None,
) -> tuple[bool, bool]:
    """Isomorphic binary-safe authorization predicate returning `(matched, is_approximate)` (`v2.20` lines 225-248)."""
    ctx = _ctx or build_actor_scope_eval_context(
        db,
        actor,
        policy_fp="",
        org_enabled=org_enabled,
    )
    eff_listing = listing or ctx.listing

    # Fast exits
    if scope_kind in ("notif_none", "acl", "notif_org_chunk_sha256"):
        return (False, False)

    # ---- Exact Scopes (is_approximate = False) ----
    if scope_kind == "session":
        sid = _col_val(row_cols, "session_id")
        return (bool(sid) and sid in ctx.visible_sessions, False)
    if scope_kind == "session_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list) and len(arr) >= 2 and arr[1] in ctx.visible_session_sha256s,
            False,
        )

    if scope_kind == "worker":
        wid = _col_val(row_cols, "worker_id")
        return (bool(wid) and wid in ctx.visible_workers_read, False)
    if scope_kind == "worker_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list) and len(arr) >= 2 and arr[1] in ctx.visible_worker_sha256s,
            False,
        )

    if scope_kind in ("notif_session", "notif_perm"):
        rec_uid = _col_val(row_cols, "recipient_user_id")
        sid = _col_val(row_cols, "session_id")
        aux_sid = _col_val(row_cols, "aux_scope_id")
        return (
            ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and bool(sid)
            and sid in ctx.visible_sessions
            and bool(aux_sid)
            and aux_sid in ctx.visible_sessions,
            False,
        )
    if scope_kind in ("notif_session_sha256", "notif_perm_sha256"):
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 4
            and ctx.actor_uid_sha is not None
            and ctx.actor_uid_sha == arr[1]
            and arr[2] in ctx.visible_session_sha256s
            and arr[3] in ctx.visible_session_sha256s,
            False,
        )

    if scope_kind == "notif_job_none":
        rec_uid = _col_val(row_cols, "recipient_user_id")
        sid = _col_val(row_cols, "session_id")
        return (
            ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and bool(sid)
            and sid in ctx.visible_sessions,
            False,
        )
    if scope_kind == "notif_job_none_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 3
            and ctx.actor_uid_sha is not None
            and ctx.actor_uid_sha == arr[1]
            and arr[2] in ctx.visible_session_sha256s,
            False,
        )

    if scope_kind == "notif_job_inference":
        rec_uid = _col_val(row_cols, "recipient_user_id")
        sid = _col_val(row_cols, "session_id")
        creator = _col_val(row_cols, "aux_scope_id")
        wid = _col_val(row_cols, "worker_id")
        return (
            ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and bool(sid)
            and sid in ctx.visible_sessions
            and bool(creator)
            and actor.actor_id == creator
            and bool(wid)
            and ctx.snap.worker_inference_allowed(wid),
            False,
        )
    if scope_kind == "notif_job_inference_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 5
            and ctx.actor_uid_sha is not None
            and ctx.actor_uid_sha == arr[1]
            and arr[2] in ctx.visible_session_sha256s
            and ctx.actor_id_sha == arr[3]
            and arr[4] in ctx.inference_worker_sha256s,
            False,
        )

    if scope_kind == "notif_job":
        rec_uid = _col_val(row_cols, "recipient_user_id")
        sid = _col_val(row_cols, "session_id")
        return (
            ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and bool(sid)
            and sid in ctx.visible_sessions
            and job_auth_desc_allowed(db, actor, loads_json(scope_json, None), eff_listing),
            False,
        )
    if scope_kind == "notif_job_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 4
            and ctx.actor_uid_sha is not None
            and ctx.actor_uid_sha == arr[1]
            and arr[2] in ctx.visible_session_sha256s
            and job_auth_desc_allowed(db, actor, arr[3], eff_listing),
            False,
        )

    if scope_kind == "notif_org":
        rec_uid = _col_val(row_cols, "recipient_user_id")
        aux_pids = _col_val(row_cols, "aux_scope_id")
        pids = loads_json(aux_pids, [])
        return (
            bool(org_enabled)
            and ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and isinstance(pids, list)
            and bool(pids)
            and all(isinstance(p, str) and p for p in pids)
            and set(pids) <= ctx.visible_projects_read,
            False,
        )
    if scope_kind == "notif_org_sha256":
        arr = loads_json(scope_json, [])
        pid_shas = arr[3] if isinstance(arr, list) and len(arr) >= 4 else None
        return (
            bool(org_enabled)
            and ctx.actor_uid_sha is not None
            and isinstance(arr, list)
            and len(arr) >= 4
            and ctx.actor_uid_sha == arr[1]
            and isinstance(pid_shas, list)
            and bool(pid_shas)
            and set(pid_shas) <= ctx.visible_project_sha256s,
            False,
        )

    if scope_kind == "job_inference":
        creator = _col_val(row_cols, "aux_scope_id")
        wid = _col_val(row_cols, "worker_id")
        return (
            bool(creator)
            and actor.actor_id == creator
            and bool(wid)
            and ctx.snap.worker_inference_allowed(wid),
            False,
        )
    if scope_kind == "job_inference_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 3
            and ctx.actor_id_sha == arr[1]
            and arr[2] in ctx.inference_worker_sha256s,
            False,
        )

    if scope_kind == "job":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 2
            and job_auth_desc_allowed(db, actor, arr[1], eff_listing),
            False,
        )

    # ---- Approximate Upper-Bound Scopes (is_approximate = True) ----
    if scope_kind == "job_approx_creator":
        creator = _col_val(row_cols, "aux_scope_id")
        wid = _col_val(row_cols, "worker_id")
        return (
            bool(creator)
            and actor.actor_id == creator
            and bool(wid)
            and wid in ctx.snap._workers,
            True,
        )
    if scope_kind == "job_approx_creator_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 3
            and ctx.actor_id_sha == arr[1]
            and arr[2] in ctx.snap_worker_sha256s,
            True,
        )

    if scope_kind == "job_approx_session":
        eff_sid = _col_val(row_cols, "session_id")
        wid = _col_val(row_cols, "worker_id")
        ba = _col_val(row_cols, "aux_scope_id")
        return (
            bool(eff_sid)
            and eff_sid in ctx.visible_sessions
            and bool(wid)
            and bool(ba)
            and ctx.snap.worker_allowed(wid, ba, None),
            True,
        )
    if scope_kind == "job_approx_session_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 4
            and arr[1] in ctx.visible_session_sha256s
            and isinstance(arr[3], str)
            and ctx.worker_sha_allowed(arr[2], arr[3], None),
            True,
        )

    if scope_kind == "job_approx_root":
        wid = _col_val(row_cols, "worker_id")
        ba = _col_val(row_cols, "aux_scope_id")
        arr = loads_json(scope_json, [])
        return (
            bool(wid)
            and bool(ba)
            and isinstance(arr, list)
            and len(arr) >= 1
            and isinstance(arr[0], str)
            and ctx.snap.worker_allowed(wid, ba, arr[0]),
            True,
        )
    if scope_kind == "job_approx_root_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 4
            and isinstance(arr[2], str)
            and isinstance(arr[3], str)
            and ctx.worker_sha_allowed(arr[1], arr[2], arr[3]),
            True,
        )

    if scope_kind == "job_approx_worker":
        wid = _col_val(row_cols, "worker_id")
        ba = _col_val(row_cols, "aux_scope_id")
        return (
            bool(wid)
            and bool(ba)
            and ctx.snap.worker_allowed(wid, ba, None),
            True,
        )
    if scope_kind == "job_approx_worker_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 3
            and isinstance(arr[2], str)
            and ctx.worker_sha_allowed(arr[1], arr[2], None),
            True,
        )

    if scope_kind == "notif_job_approx_creator":
        rec_uid = _col_val(row_cols, "recipient_user_id")
        csid = _col_val(row_cols, "session_id")
        creator = _col_val(row_cols, "aux_scope_id")
        wid = _col_val(row_cols, "worker_id")
        return (
            ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and bool(csid)
            and csid in ctx.visible_sessions
            and bool(creator)
            and actor.actor_id == creator
            and bool(wid)
            and wid in ctx.snap._workers,
            True,
        )
    if scope_kind == "notif_job_approx_creator_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 5
            and ctx.actor_uid_sha is not None
            and ctx.actor_uid_sha == arr[1]
            and arr[2] in ctx.visible_session_sha256s
            and ctx.actor_id_sha == arr[3]
            and arr[4] in ctx.snap_worker_sha256s,
            True,
        )

    if scope_kind == "notif_job_approx_session":
        rec_uid = _col_val(row_cols, "recipient_user_id")
        csid = _col_val(row_cols, "session_id")
        eff_sid = _col_val(row_cols, "aux_scope_id")
        wid = _col_val(row_cols, "worker_id")
        arr = loads_json(scope_json, [])
        return (
            ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and bool(csid)
            and csid in ctx.visible_sessions
            and bool(eff_sid)
            and eff_sid in ctx.visible_sessions
            and bool(wid)
            and isinstance(arr, list)
            and len(arr) >= 2
            and isinstance(arr[1], str)
            and ctx.snap.worker_allowed(wid, arr[1], None),
            True,
        )
    if scope_kind == "notif_job_approx_session_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 6
            and ctx.actor_uid_sha is not None
            and ctx.actor_uid_sha == arr[1]
            and arr[2] in ctx.visible_session_sha256s
            and arr[3] in ctx.visible_session_sha256s
            and isinstance(arr[5], str)
            and ctx.worker_sha_allowed(arr[4], arr[5], None),
            True,
        )

    if scope_kind == "notif_job_approx_root":
        rec_uid = _col_val(row_cols, "recipient_user_id")
        csid = _col_val(row_cols, "session_id")
        wid = _col_val(row_cols, "worker_id")
        ba = _col_val(row_cols, "aux_scope_id")
        arr = loads_json(scope_json, [])
        return (
            ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and bool(csid)
            and csid in ctx.visible_sessions
            and bool(wid)
            and bool(ba)
            and isinstance(arr, list)
            and len(arr) >= 1
            and isinstance(arr[0], str)
            and ctx.snap.worker_allowed(wid, ba, arr[0]),
            True,
        )
    if scope_kind == "notif_job_approx_root_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 6
            and ctx.actor_uid_sha is not None
            and ctx.actor_uid_sha == arr[1]
            and arr[2] in ctx.visible_session_sha256s
            and isinstance(arr[4], str)
            and isinstance(arr[5], str)
            and ctx.worker_sha_allowed(arr[3], arr[4], arr[5]),
            True,
        )

    if scope_kind == "notif_job_approx_worker":
        rec_uid = _col_val(row_cols, "recipient_user_id")
        csid = _col_val(row_cols, "session_id")
        wid = _col_val(row_cols, "worker_id")
        ba = _col_val(row_cols, "aux_scope_id")
        return (
            ctx.actor_uid is not None
            and ctx.actor_uid == rec_uid
            and bool(csid)
            and csid in ctx.visible_sessions
            and bool(wid)
            and bool(ba)
            and ctx.snap.worker_allowed(wid, ba, None),
            True,
        )
    if scope_kind == "notif_job_approx_worker_sha256":
        arr = loads_json(scope_json, [])
        return (
            isinstance(arr, list)
            and len(arr) >= 5
            and ctx.actor_uid_sha is not None
            and ctx.actor_uid_sha == arr[1]
            and arr[2] in ctx.visible_session_sha256s
            and isinstance(arr[4], str)
            and ctx.worker_sha_allowed(arr[3], arr[4], None),
            True,
        )

    return (False, False)


# ============================================================================
# Watermark Conversion (`v2.20` lines 75-97) & Pruning Helper
# ============================================================================


def changelog_row_to_watermarks(row: Any) -> list[tuple[str, str]]:
    """Deterministically convert a `space_changelog` row to `0..N` `(wm_kind, wm_json)` descriptors (`<= 4096B`)."""
    sk = _col_val(row, "scope_kind") or ""
    sj = _col_val(row, "scope_json") or ""
    sid = _col_val(row, "session_id")
    rec_uid = _col_val(row, "recipient_user_id")
    wid = _col_val(row, "worker_id")
    aux = _col_val(row, "aux_scope_id")

    out: list[tuple[str, str]] = []

    if sk == "notif_none":
        return []
    elif sk == "session":
        if not sid:
            return []
        out = [("session_sha256", json_compact(["session_sha256", sha256_utf8_hex(sid)]))]
    elif sk == "worker":
        if not wid:
            return []
        out = [("worker_sha256", json_compact(["worker_sha256", sha256_utf8_hex(wid)]))]
    elif sk == "notif_session":
        if not rec_uid or not sid or not aux:
            return []
        out = [
            (
                "notif_session_sha256",
                json_compact(
                    [
                        "notif_session_sha256",
                        sha256_utf8_hex(rec_uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                    ]
                ),
            )
        ]
    elif sk == "notif_perm":
        if not rec_uid or not sid or not aux:
            return []
        out = [
            (
                "notif_perm_sha256",
                json_compact(
                    [
                        "notif_perm_sha256",
                        sha256_utf8_hex(rec_uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                    ]
                ),
            )
        ]
    elif sk == "notif_job_none":
        if not rec_uid or not sid:
            return []
        out = [
            (
                "notif_job_none_sha256",
                json_compact(
                    [
                        "notif_job_none_sha256",
                        sha256_utf8_hex(rec_uid),
                        sha256_utf8_hex(sid),
                    ]
                ),
            )
        ]
    elif sk == "notif_job_inference":
        if not rec_uid or not sid or not aux or not wid:
            return []
        out = [
            (
                "notif_job_inference_sha256",
                json_compact(
                    [
                        "notif_job_inference_sha256",
                        sha256_utf8_hex(rec_uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                        sha256_utf8_hex(wid),
                    ]
                ),
            )
        ]
    elif sk == "notif_job":
        if not rec_uid or not sid or not sj:
            return []
        uid_sha = sha256_utf8_hex(rec_uid)
        sid_sha = sha256_utf8_hex(sid)
        # Byte-preserving concatenation — NEVER json.loads + json.dumps!
        wm_json = f'["notif_job_sha256","{uid_sha}","{sid_sha}",{sj}]'
        if len(wm_json.encode("utf-8", "surrogatepass")) > 4096:
            j_desc = loads_json(sj, {})
            j_wid = j_desc.get("worker_id") if isinstance(j_desc, Mapping) else None
            j_kind = str(j_desc.get("kind") or "") if isinstance(j_desc, Mapping) else ""
            if not isinstance(j_wid, str) or not j_wid:
                return []
            ba = (
                "file.read"
                if j_kind.startswith("file_")
                else ("worker.manage" if j_kind.startswith("provider_") else "session.read")
            )
            out = [
                (
                    "notif_job_approx_worker_sha256",
                    json_compact(
                        [
                            "notif_job_approx_worker_sha256",
                            uid_sha,
                            sid_sha,
                            sha256_utf8_hex(j_wid),
                            ba,
                        ]
                    ),
                )
            ]
        else:
            out = [("notif_job_sha256", wm_json)]
    elif sk == "notif_org":
        if not rec_uid or not aux:
            return []
        pids = loads_json(aux, [])
        if not isinstance(pids, list) or not pids or not all(isinstance(p, str) and p for p in pids):
            return []
        s_arr = loads_json(sj, [])
        stype = s_arr[1] if isinstance(s_arr, list) and len(s_arr) >= 2 and isinstance(s_arr[1], str) else ""
        if not stype:
            return []
        uid_sha = sha256_utf8_hex(rec_uid)
        pid_shas = sorted({sha256_utf8_hex(p) for p in pids})
        if len(pid_shas) <= 56:
            out = [
                (
                    "notif_org_sha256",
                    json_compact(["notif_org_sha256", uid_sha, stype, pid_shas]),
                )
            ]
        else:
            chunks = [pid_shas[i : i + 50] for i in range(0, len(pid_shas), 50)]
            total_chunks = len(chunks)
            group_id = sha256_utf8_hex(json_compact([uid_sha, stype, pid_shas]))
            out = [
                (
                    "notif_org_chunk_sha256",
                    json_compact(
                        [
                            "notif_org_chunk_sha256",
                            group_id,
                            chunk_idx,
                            total_chunks,
                            uid_sha,
                            stype,
                            chunk,
                        ]
                    ),
                )
                for chunk_idx, chunk in enumerate(chunks)
            ]
    elif sk == "job_inference":
        if not aux or not wid:
            return []
        out = [
            (
                "job_inference_sha256",
                json_compact(["job_inference_sha256", sha256_utf8_hex(aux), sha256_utf8_hex(wid)]),
            )
        ]
    elif sk in ("job", "acl"):
        if not sj:
            return []
        out = [(sk, sj)]
    elif sk == "job_approx_creator":
        if not aux or not wid:
            return []
        out = [
            (
                "job_approx_creator_sha256",
                json_compact(
                    ["job_approx_creator_sha256", sha256_utf8_hex(aux), sha256_utf8_hex(wid)]
                ),
            )
        ]
    elif sk == "job_approx_session":
        if not sid or not wid or not aux:
            return []
        out = [
            (
                "job_approx_session_sha256",
                json_compact(
                    [
                        "job_approx_session_sha256",
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(wid),
                        aux,
                    ]
                ),
            )
        ]
    elif sk == "job_approx_root":
        if not wid or not aux or not sj or len(sj) < 2:
            return []
        wid_sha = sha256_utf8_hex(wid)
        wm_json = f'["job_approx_root_sha256","{wid_sha}",{json_compact(aux)},{sj[1:-1]}]'
        if len(wm_json.encode("utf-8", "surrogatepass")) <= 4096:
            out = [("job_approx_root_sha256", wm_json)]
        else:
            out = [
                (
                    "job_approx_worker_sha256",
                    json_compact(["job_approx_worker_sha256", wid_sha, aux]),
                )
            ]
    elif sk == "job_approx_worker":
        if not wid or not aux:
            return []
        out = [
            (
                "job_approx_worker_sha256",
                json_compact(["job_approx_worker_sha256", sha256_utf8_hex(wid), aux]),
            )
        ]
    elif sk == "notif_job_approx_creator":
        if not rec_uid or not sid or not aux or not wid:
            return []
        out = [
            (
                "notif_job_approx_creator_sha256",
                json_compact(
                    [
                        "notif_job_approx_creator_sha256",
                        sha256_utf8_hex(rec_uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                        sha256_utf8_hex(wid),
                    ]
                ),
            )
        ]
    elif sk == "notif_job_approx_session":
        if not rec_uid or not sid or not aux or not wid or not sj:
            return []
        s_arr = loads_json(sj, [])
        ba = s_arr[1] if isinstance(s_arr, list) and len(s_arr) >= 2 and isinstance(s_arr[1], str) else ""
        if not ba:
            return []
        out = [
            (
                "notif_job_approx_session_sha256",
                json_compact(
                    [
                        "notif_job_approx_session_sha256",
                        sha256_utf8_hex(rec_uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                        sha256_utf8_hex(wid),
                        ba,
                    ]
                ),
            )
        ]
    elif sk == "notif_job_approx_root":
        if not rec_uid or not sid or not wid or not aux or not sj or len(sj) < 2:
            return []
        uid_sha = sha256_utf8_hex(rec_uid)
        csid_sha = sha256_utf8_hex(sid)
        wid_sha = sha256_utf8_hex(wid)
        wm_json = (
            f'["notif_job_approx_root_sha256","{uid_sha}","{csid_sha}","{wid_sha}",'
            f"{json_compact(aux)},{sj[1:-1]}]"
        )
        if len(wm_json.encode("utf-8", "surrogatepass")) <= 4096:
            out = [("notif_job_approx_root_sha256", wm_json)]
        else:
            out = [
                (
                    "notif_job_approx_worker_sha256",
                    json_compact(["notif_job_approx_worker_sha256", uid_sha, csid_sha, wid_sha, aux]),
                )
            ]
    elif sk == "notif_job_approx_worker":
        if not rec_uid or not sid or not wid or not aux:
            return []
        out = [
            (
                "notif_job_approx_worker_sha256",
                json_compact(
                    [
                        "notif_job_approx_worker_sha256",
                        sha256_utf8_hex(rec_uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(wid),
                        aux,
                    ]
                ),
            )
        ]

    for _wm_kind, wm_j in out:
        encoded_len = len(wm_j.encode("utf-8", "surrogatepass"))
        assert encoded_len <= 4096, f"Watermark JSON exceeded 4096B ({encoded_len}B): {_wm_kind}"
    return out


def prune_space_changelog_synchronized(
    db: Session,
    *,
    prune_through_seq: int | None = None,
    retention_days: int = 7,
    watermark_gc_days: int = 8,
    batch_size: int = 2000,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Prune `space_changelog` & expire `> 8d` watermarks under unified lock `(2147483001, 1)` (`C1.1`)."""
    eff_now = _naive_utc(now) or datetime.utcnow()
    cutoff = eff_now - timedelta(days=retention_days)
    wm_gc_cutoff = eff_now - timedelta(days=watermark_gc_days)

    if not has_phase2_changelog_schema(db):
        return {"pruned_rows": 0, "watermarks_upserted": 0, "watermarks_gc_deleted": 0}

    bind = db.get_bind()
    engine = getattr(bind, "engine", bind)
    dialect = engine.dialect.name

    # Run inside an independent READ COMMITTED / BEGIN IMMEDIATE transaction under lock (2147483001, 1)
    db.rollback()
    conn = db.connection()
    if dialect == "postgresql":
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.execute(
            text("SELECT pg_advisory_xact_lock(:k1, :k2)"),
            {"k1": PG_CHANGELOG_ADVISORY_LOCK[0], "k2": PG_CHANGELOG_ADVISORY_LOCK[1]},
        )
    elif dialect == "sqlite":
        raw_conn = conn.connection.dbapi_connection
        if raw_conn is not None and getattr(raw_conn, "in_transaction", False):
            conn.exec_driver_sql("COMMIT")
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    try:
        if dialect == "sqlite":
            select_cols = (
                "seq, CAST(space_id AS BLOB), CAST(session_id AS BLOB), "
                "CAST(recipient_user_id AS BLOB), CAST(worker_id AS BLOB), "
                "CAST(aux_scope_id AS BLOB), CAST(scope_kind AS BLOB), CAST(scope_json AS BLOB)"
            )
        else:
            select_cols = (
                "seq, space_id, session_id, recipient_user_id, worker_id, "
                "aux_scope_id, scope_kind, scope_json"
            )

        if prune_through_seq is not None:
            raw_rows = conn.execute(
                text(
                    f"SELECT {select_cols} FROM space_changelog "
                    "WHERE seq <= :max_seq ORDER BY seq ASC LIMIT :lim"
                ),
                {"max_seq": int(prune_through_seq), "lim": int(batch_size)},
            ).all()
        else:
            raw_rows = conn.execute(
                text(
                    f"SELECT {select_cols} FROM space_changelog "
                    "WHERE created_at < :cutoff ORDER BY seq ASC LIMIT :lim"
                ),
                {"cutoff": cutoff, "lim": int(batch_size)},
            ).all()

        pruned_count = 0
        wm_upserted = 0
        if raw_rows:
            # Aggregate watermarks by (space_id, wm_kind, wm_key) -> (wm_json, max_seq)
            agg_wms: dict[tuple[str, str, str], tuple[str, int]] = {}
            max_seq_by_space: dict[str, int] = {}
            max_batch_seq = 0
            for r in raw_rows:
                seq_val = int(r[0])
                sp_id = decode_db_text(r[1]) or ""
                row_ns = SimpleNamespace(
                    seq=seq_val,
                    space_id=sp_id,
                    session_id=decode_db_text(r[2]),
                    recipient_user_id=decode_db_text(r[3]),
                    worker_id=decode_db_text(r[4]),
                    aux_scope_id=decode_db_text(r[5]),
                    scope_kind=decode_db_text(r[6]) or "",
                    scope_json=decode_db_text(r[7]) or "",
                )
                if seq_val > max_batch_seq:
                    max_batch_seq = seq_val
                if sp_id:
                    prev_sp = max_seq_by_space.get(sp_id, 0)
                    if seq_val > prev_sp:
                        max_seq_by_space[sp_id] = seq_val
                    for wm_kind, wm_json in changelog_row_to_watermarks(row_ns):
                        wm_key = sha256_utf8_hex(wm_json)
                        agg_k = (sp_id, wm_kind, wm_key)
                        prev = agg_wms.get(agg_k)
                        if prev is None or seq_val >= prev[1]:
                            agg_wms[agg_k] = (wm_json, seq_val)

            for (sp_id, wm_kind, wm_key), (wm_json, m_seq) in agg_wms.items():
                if dialect == "sqlite":
                    # Bind UTF-8/WTF-8 safe text; if lone surrogates exist, insert via CAST(X'...' AS TEXT)
                    try:
                        wm_json.encode("utf-8")
                        conn.execute(
                            text(
                                "INSERT INTO space_pruned_scope_watermarks "
                                "(space_id, scope_kind, scope_key, scope_json, max_pruned_seq, pruned_at) "
                                "VALUES (:sp, :sk, :skey, :sj, :mseq, :now) "
                                "ON CONFLICT(space_id, scope_kind, scope_key) DO UPDATE SET "
                                "max_pruned_seq = MAX(space_pruned_scope_watermarks.max_pruned_seq, excluded.max_pruned_seq), "
                                "pruned_at = excluded.pruned_at"
                            ),
                            {
                                "sp": sp_id,
                                "sk": wm_kind,
                                "skey": wm_key,
                                "sj": wm_json,
                                "mseq": m_seq,
                                "now": eff_now,
                            },
                        )
                    except UnicodeEncodeError:
                        hex_sj = wm_json.encode("utf-8", "surrogatepass").hex()
                        conn.execute(
                            text(
                                "INSERT INTO space_pruned_scope_watermarks "
                                "(space_id, scope_kind, scope_key, scope_json, max_pruned_seq, pruned_at) "
                                f"VALUES (:sp, :sk, :skey, CAST(X'{hex_sj}' AS TEXT), :mseq, :now) "
                                "ON CONFLICT(space_id, scope_kind, scope_key) DO UPDATE SET "
                                "max_pruned_seq = MAX(space_pruned_scope_watermarks.max_pruned_seq, excluded.max_pruned_seq), "
                                "pruned_at = excluded.pruned_at"
                            ),
                            {"sp": sp_id, "sk": wm_kind, "skey": wm_key, "mseq": m_seq, "now": eff_now},
                        )
                else:
                    conn.execute(
                        text(
                            "INSERT INTO space_pruned_scope_watermarks "
                            "(space_id, scope_kind, scope_key, scope_json, max_pruned_seq, pruned_at) "
                            "VALUES (:sp, :sk, :skey, :sj, :mseq, :now) "
                            "ON CONFLICT (space_id, scope_kind, scope_key) DO UPDATE SET "
                            "max_pruned_seq = GREATEST(space_pruned_scope_watermarks.max_pruned_seq, EXCLUDED.max_pruned_seq), "
                            "pruned_at = EXCLUDED.pruned_at"
                        ),
                        {
                            "sp": sp_id,
                            "sk": wm_kind,
                            "skey": wm_key,
                            "sj": wm_json,
                            "mseq": m_seq,
                            "now": eff_now,
                        },
                    )
                wm_upserted += 1

            # Advance pruned_through_seq on every affected space (and if prune_through_seq explicitly passed, also on existing space_acl_state rows)
            target_pruned = int(prune_through_seq) if prune_through_seq is not None and len(raw_rows) < batch_size else max_batch_seq
            for sp_id, sp_max in max_seq_by_space.items():
                eff_sp_pruned = max(sp_max, target_pruned if prune_through_seq is not None else sp_max)
                if dialect == "sqlite":
                    conn.execute(
                        text(
                            "UPDATE space_acl_state "
                            "SET pruned_through_seq = MAX(pruned_through_seq, :pseq), updated_at = :now "
                            "WHERE space_id = :sp"
                        ),
                        {"pseq": eff_sp_pruned, "now": eff_now, "sp": sp_id},
                    )
                else:
                    conn.execute(
                        text(
                            "UPDATE space_acl_state "
                            "SET pruned_through_seq = GREATEST(pruned_through_seq, :pseq), updated_at = :now "
                            "WHERE space_id = :sp"
                        ),
                        {"pseq": eff_sp_pruned, "now": eff_now, "sp": sp_id},
                    )

            conn.execute(
                text("DELETE FROM space_changelog WHERE seq <= :mseq"),
                {"mseq": max_batch_seq},
            )
            pruned_count = len(raw_rows)
        elif prune_through_seq is not None:
            # Advance pruned_through_seq even when no local rows remained <= prune_through_seq (e.g. Case 1!)
            if dialect == "sqlite":
                conn.execute(
                    text(
                        "UPDATE space_acl_state "
                        "SET pruned_through_seq = MAX(pruned_through_seq, :pseq), updated_at = :now "
                        "WHERE pruned_through_seq < :pseq"
                    ),
                    {"pseq": int(prune_through_seq), "now": eff_now},
                )
            else:
                conn.execute(
                    text(
                        "UPDATE space_acl_state "
                        "SET pruned_through_seq = GREATEST(pruned_through_seq, :pseq), updated_at = :now "
                        "WHERE pruned_through_seq < :pseq"
                    ),
                    {"pseq": int(prune_through_seq), "now": eff_now},
                )

        # 8-day watermark GC: keep pruned_at >= now - 8d (inclusive boundary!), delete strictly < now - 8d
        expired_wm_spaces = conn.execute(
            text(
                "SELECT space_id, MAX(max_pruned_seq), COUNT(*) "
                "FROM space_pruned_scope_watermarks "
                "WHERE pruned_at < :gc_cutoff "
                "GROUP BY space_id"
            ),
            {"gc_cutoff": wm_gc_cutoff},
        ).all()
        wm_gc_deleted = 0
        for sp_row in expired_wm_spaces:
            sp_id = decode_db_text(sp_row[0]) or ""
            floor_seq = int(sp_row[1] or 0)
            wm_gc_deleted += int(sp_row[2] or 0)
            if dialect == "sqlite":
                conn.execute(
                    text(
                        "UPDATE space_acl_state "
                        "SET watermark_gc_floor_seq = MAX(watermark_gc_floor_seq, :fseq), updated_at = :now "
                        "WHERE space_id = :sp"
                    ),
                    {"fseq": floor_seq, "now": eff_now, "sp": sp_id},
                )
            else:
                conn.execute(
                    text(
                        "UPDATE space_acl_state "
                        "SET watermark_gc_floor_seq = GREATEST(watermark_gc_floor_seq, :fseq), updated_at = :now "
                        "WHERE space_id = :sp"
                    ),
                    {"fseq": floor_seq, "now": eff_now, "sp": sp_id},
                )
        if expired_wm_spaces:
            conn.execute(
                text("DELETE FROM space_pruned_scope_watermarks WHERE pruned_at < :gc_cutoff"),
                {"gc_cutoff": wm_gc_cutoff},
            )

        db.commit()
        return {
            "pruned_rows": pruned_count,
            "watermarks_upserted": wm_upserted,
            "watermarks_gc_deleted": wm_gc_deleted,
        }
    except Exception:
        db.rollback()
        raise


prune_expired_space_changelog = prune_space_changelog_synchronized
# ============================================================================


@dataclass
class StreamStepEvaluation:
    kind: str  # 'ready_fresh' | 'resync_required' | 'changes' | 'silent'
    cursor_to_emit: str = ""
    internal_cursor: str = ""
    changes: list[dict[str, Any]] | None = None
    reason: str = ""
    has_more_batches: bool = False


def _live_notification_visible_to_actor(
    db: Session,
    actor: Any,
    live_notif: NotificationRecord | None,
    *,
    org_enabled: bool,
    ctx: ActorScopeEvalContext,
) -> bool:
    """Enforce exact `recipient_user_id == actor.user.id` + `_visible_notifications_filter` + `notification_access_allowed` (`v2.20` lines 264, 266)."""
    if live_notif is None or actor.user is None:
        return False
    if live_notif.space_id != ctx.space_id or live_notif.recipient_user_id != actor.user.id:
        return False
    if live_notif.session_id is not None:
        if live_notif.session_id not in ctx.visible_sessions:
            return False
        if live_notif.source_type == "permission":
            perm_sid = db.scalar(
                select(AgentPermission.session_id).where(
                    AgentPermission.space_id == ctx.space_id,
                    AgentPermission.permission_id == live_notif.source_id,
                )
            )
            if not perm_sid or perm_sid not in ctx.visible_sessions:
                return False
    else:
        if not org_enabled:
            return False
        if live_notif.source_type == "organization_objective":
            if live_notif.source_id not in set(ctx.visible_objectives):
                return False
        elif live_notif.source_type == "organization_responsibility":
            if live_notif.source_id not in set(ctx.visible_responsibilities):
                return False
        else:
            return False
    return notification_access_allowed(db, live_notif, organization_enabled=org_enabled)


def _fetch_changelog_batch(
    db: Session,
    *,
    space_id: str,
    after_seq: int,
    limit: int,
) -> list[SimpleNamespace]:
    conn = db.connection()
    if conn.dialect.name == "sqlite":
        rows = conn.execute(
            text(
                "SELECT "
                "  seq, "
                "  CAST(space_id AS BLOB), "
                "  CAST(entity_type AS BLOB), "
                "  CAST(entity_id AS BLOB), "
                "  CAST(session_id AS BLOB), "
                "  CAST(recipient_user_id AS BLOB), "
                "  CAST(worker_id AS BLOB), "
                "  CAST(aux_scope_id AS BLOB), "
                "  CAST(scope_kind AS BLOB), "
                "  CAST(scope_json AS BLOB), "
                "  CAST(op AS BLOB) "
                "FROM space_changelog "
                "WHERE space_id = :sp AND seq > :aseq "
                "ORDER BY seq ASC LIMIT :lim"
            ),
            {"sp": space_id, "aseq": int(after_seq), "lim": int(limit)},
        ).all()
    else:
        rows = conn.execute(
            text(
                "SELECT "
                "  seq, space_id, entity_type, entity_id, session_id, "
                "  recipient_user_id, worker_id, aux_scope_id, scope_kind, scope_json, op "
                "FROM space_changelog "
                "WHERE space_id = :sp AND seq > :aseq "
                "ORDER BY seq ASC LIMIT :lim"
            ),
            {"sp": space_id, "aseq": int(after_seq), "lim": int(limit)},
        ).all()

    return [
        SimpleNamespace(
            seq=int(r[0]),
            space_id=decode_db_text(r[1]) or "",
            entity_type=decode_db_text(r[2]) or "",
            entity_id=decode_db_text(r[3]) or "",
            session_id=decode_db_text(r[4]),
            recipient_user_id=decode_db_text(r[5]),
            worker_id=decode_db_text(r[6]),
            aux_scope_id=decode_db_text(r[7]),
            scope_kind=decode_db_text(r[8]) or "",
            scope_json=decode_db_text(r[9]) or "",
            op=decode_db_text(r[10]) or "",
        )
        for r in rows
    ]


def _fetch_pruned_watermarks_after(
    db: Session,
    *,
    space_id: str,
    after_seq: int,
) -> list[tuple[str, str, int]]:
    conn = db.connection()
    if conn.dialect.name == "sqlite":
        rows = conn.execute(
            text(
                "SELECT CAST(scope_kind AS BLOB), CAST(scope_json AS BLOB), max_pruned_seq "
                "FROM space_pruned_scope_watermarks "
                "WHERE space_id = :sp AND max_pruned_seq > :aseq"
            ),
            {"sp": space_id, "aseq": int(after_seq)},
        ).all()
    else:
        rows = conn.execute(
            text(
                "SELECT scope_kind, scope_json, max_pruned_seq "
                "FROM space_pruned_scope_watermarks "
                "WHERE space_id = :sp AND max_pruned_seq > :aseq"
            ),
            {"sp": space_id, "aseq": int(after_seq)},
        ).all()
    return [
        (decode_db_text(r[0]) or "", decode_db_text(r[1]) or "", int(r[2]))
        for r in rows
    ]


def evaluate_stream_cursor_step(
    db: Session,
    actor: Any,
    *,
    cursor_token: str,
    meta: SyncSnapshotMeta,
    now_utc: datetime,
    org_enabled: bool,
    max_events: int = 100,
) -> StreamStepEvaluation:
    """Execute the 4-Step cursor verification and replay algorithm inside a single read-only snapshot."""
    assert meta.fernet is not None
    space_id = str(actor.space_id)
    eff_now = _naive_utc(now_utc) or datetime.utcnow()
    acl_state = load_space_acl_state(db, space_id)

    unpacked: UnpackedStreamCursor | None = None
    if cursor_token:
        unpacked = unpack_stream_cursor(cursor_token, fernet=meta.fernet, ttl_seconds=CURSOR_TTL_SECONDS)
        if unpacked is None:
            return StreamStepEvaluation(kind="resync_required", reason="cursor_invalid_or_expired")
        if unpacked.version != CURSOR_VERSION:
            return StreamStepEvaluation(kind="resync_required", reason="cursor_version_mismatch")
        if not hmac.compare_digest(unpacked.incarnation_bytes, UUID(hex=meta.db_incarnation).bytes):
            return StreamStepEvaluation(kind="resync_required", reason="db_incarnation_mismatch")
        if not hmac.compare_digest(unpacked.restore_id_bytes, UUID(hex=meta.restore_id).bytes):
            return StreamStepEvaluation(kind="resync_required", reason="restore_id_mismatch")
        if not hmac.compare_digest(unpacked.actor_id_tag, sha256_utf8_bytes(actor.actor_id)[:16]):
            return StreamStepEvaluation(kind="resync_required", reason="actor_mismatch")
        if not hmac.compare_digest(unpacked.space_id_tag, sha256_utf8_bytes(space_id)[:16]):
            return StreamStepEvaluation(kind="resync_required", reason="space_mismatch")
        if unpacked.seq < 0 or unpacked.seq > acl_state.head_seq:
            return StreamStepEvaluation(kind="resync_required", reason="future_cursor")
        if unpacked.seq < acl_state.watermark_gc_floor_seq:
            return StreamStepEvaluation(kind="resync_required", reason="below_watermark_gc_floor")

    ctx: ActorScopeEvalContext | None = None
    current_scope_tag: bytes | None = None

    if (
        meta.has_phase2_schema
        and meta.db_incarnation
        and meta.restore_id
        and (unpacked is None or unpacked.seq >= acl_state.pruned_through_seq)
        and not db.dirty
        and not db.new
        and not db.deleted
        and _SPACE_DIGEST_CACHE.has_space(_space_digest_cache_key(db, meta, space_id))
    ):
        triggers_ok, cur_schema_tok, _cur_tx_mk = _probe_db_freshness_state(db)
        membership_role = (
            actor.space_membership.role
            if getattr(actor, "space_membership", None) is not None
            else (actor.space_role or "")
        )
        user_global_role = actor.user.role if getattr(actor, "user", None) is not None else None
        prefix8 = (
            meta.db_incarnation,
            meta.restore_id,
            meta.policy_fp,
            space_id,
            acl_state.acl_epoch,
            actor.actor_id,
            membership_role,
            user_global_role,
        )
        actor_uid = actor.user.id if getattr(actor, "user", None) is not None else None
        if triggers_ok:
            sc_key: tuple[Any, ...] | None = None
            sc_entry: CachedScopeEntry | None = None
            fast_hit_s = _INTERNAL_SCOPE_CACHE.get_fast_by_prefix8(
                prefix8,
                eff_now=eff_now,
                schema_token=cur_schema_tok,
                tx_marker=_cur_tx_mk,
            )
            if fast_hit_s is not None:
                sc_key, sc_entry = fast_hit_s
            elif _INTERNAL_SCOPE_CACHE.has_prefix(prefix8):
                wg_tuple, pg_tuple = _query_actor_grant_tuples_for_cache(
                    db,
                    space_id=space_id,
                    user_id=actor_uid,
                    now_utc=eff_now,
                )
                sc_key = (*prefix8, wg_tuple, pg_tuple)
                sc_entry = _INTERNAL_SCOPE_CACHE.get(sc_key)
            if (
                sc_key is not None
                and sc_entry is not None
                and sc_entry.scope_set_tag is not None
                and sc_entry.cached_schema_token == cur_schema_tok
                and sc_entry.cached_tx_marker == _cur_tx_mk
            ):
                cur_org_tag = _query_org_sources_tag(db, space_id, org_enabled)
                if sc_entry.cached_org_tag == cur_org_tag:
                    fast_snap = _ListingAccessSnapshot(
                        db,
                        actor,
                        "worker.read",
                        now=eff_now,
                        _verified_in_snapshot=False,
                    )
                    sorted_ids = list(sc_entry.sorted_authorized_ids)
                    vis_set = (
                        set(sc_entry.visible_sessions_set)
                        if sc_entry.visible_sessions_set
                        else set(sorted_ids)
                    )
                    vis_workers_read = set(fast_snap.visible_worker_ids("worker.read"))
                    workers_by_sha: dict[str, list[str]] = {}
                    snap_worker_shas: set[str] = set()
                    inf_worker_shas: set[str] = set()
                    for wid in fast_snap._workers.keys():
                        w_sha = sha256_utf8_hex(wid)
                        snap_worker_shas.add(w_sha)
                        workers_by_sha.setdefault(w_sha, []).append(wid)
                        if fast_snap.worker_inference_allowed(wid):
                            inf_worker_shas.add(w_sha)
                    ctx = ActorScopeEvalContext(
                        actor=actor,
                        space_id=space_id,
                        policy_fp=meta.policy_fp,
                        org_enabled=bool(org_enabled),
                        now_utc=eff_now,
                        snap=fast_snap,
                        listing=_JobListingAccess(db, actor, vis_set, snapshot=fast_snap),
                        sorted_visible_sessions=sorted_ids,
                        all_space_authorized=sc_entry.all_space_authorized,
                        visible_sessions=vis_set,
                        visible_workers_read=vis_workers_read,
                        visible_projects_read=set(sc_entry.visible_projects_read),
                        visible_objectives=list(sc_entry.visible_objectives),
                        visible_responsibilities=list(sc_entry.visible_responsibilities),
                        actor_id_sha=sha256_utf8_hex(actor.actor_id),
                        actor_uid=actor_uid,
                        actor_uid_sha=sha256_utf8_hex(actor_uid) if actor_uid is not None else None,
                        visible_worker_sha256s={sha256_utf8_hex(w) for w in vis_workers_read},
                        visible_project_sha256s={sha256_utf8_hex(p) for p in sc_entry.visible_projects_read},
                        snap_worker_sha256s=snap_worker_shas,
                        inference_worker_sha256s=inf_worker_shas,
                        workers_by_sha256=workers_by_sha,
                        all_nontombstoned_roots_by_worker={},
                        preloaded_space_sessions=None,
                        org_sources_tag=cur_org_tag,
                        _scope_cache_key=sc_key,
                        _auth_sids_section_bytes=sc_entry.auth_sids_section_bytes,
                    )
                    current_scope_tag = sc_entry.scope_set_tag

    if ctx is None or current_scope_tag is None:
        ctx = build_actor_scope_eval_context(
            db,
            actor,
            policy_fp=meta.policy_fp,
            org_enabled=org_enabled,
            now_utc=now_utc,
        )
        current_scope_tag = compute_scope_set_tag(
            db,
            actor,
            policy_fp=meta.policy_fp,
            org_enabled=org_enabled,
            now_utc=now_utc,
            _ctx=ctx,
        )

    # ---- Step 1: Fresh handshake cursor emission ----
    if not cursor_token:
        head_digest = compute_canonical_visible_digest(
            db,
            actor,
            policy_fp=meta.policy_fp,
            org_enabled=org_enabled,
            now_utc=now_utc,
            _ctx=ctx,
            use_incremental_cache=True,
            _meta=meta,
            _acl_state=acl_state,
        )
        fresh = pack_stream_cursor(
            fernet=meta.fernet,
            db_incarnation=meta.db_incarnation,
            restore_id=meta.restore_id,
            actor_id=actor.actor_id,
            space_id=space_id,
            scanned_seq=acl_state.head_seq,
            has_head_digest=True,
            scope_set_tag=current_scope_tag,
            head_logical_digest=head_digest,
        )
        return StreamStepEvaluation(
            kind="ready_fresh",
            cursor_to_emit=fresh,
            internal_cursor=fresh,
        )

    assert unpacked is not None

    # ---- Step 2: Scope set tag & equal-head logical digest verification ----
    if not hmac.compare_digest(current_scope_tag, unpacked.scope_set_tag):
        return StreamStepEvaluation(kind="resync_required", reason="scope_changed")

    if unpacked.seq == acl_state.head_seq:
        if unpacked.has_head_logical_digest:
            live_digest = compute_canonical_visible_digest(
                db,
                actor,
                policy_fp=meta.policy_fp,
                org_enabled=org_enabled,
                now_utc=now_utc,
                _ctx=ctx,
                use_incremental_cache=True,
                _meta=meta,
                _acl_state=acl_state,
            )
            if not hmac.compare_digest(live_digest, unpacked.head_logical_digest):
                return StreamStepEvaluation(kind="resync_required", reason="head_digest_mismatch")
        return StreamStepEvaluation(
            kind="silent",
            internal_cursor=cursor_token,
        )

    # ---- Step 3: Pruned boundary watermark check (strictly max_pruned_seq > cursor.seq!) ----
    effective_after_seq = unpacked.seq
    if unpacked.seq < acl_state.pruned_through_seq:
        wm_rows = _fetch_pruned_watermarks_after(db, space_id=space_id, after_seq=unpacked.seq)
        org_chunk_groups: dict[str, list[Any]] = {}
        for wm_kind, wm_json, _mseq in wm_rows:
            if wm_kind == "notif_org_chunk_sha256":
                parsed_chunk = loads_json(wm_json, [])
                if isinstance(parsed_chunk, list) and len(parsed_chunk) >= 7 and isinstance(parsed_chunk[1], str):
                    org_chunk_groups.setdefault(parsed_chunk[1], []).append(parsed_chunk)
                continue
            matched, _is_approx = scope_descriptor_matches_actor(
                db,
                actor,
                wm_kind,
                wm_json,
                org_enabled=org_enabled,
                listing=ctx.listing,
                _ctx=ctx,
            )
            if matched:
                return StreamStepEvaluation(kind="resync_required", reason="pruned_visible_scope")

        if org_enabled and ctx.actor_uid_sha is not None:
            for _gid, group_entries in org_chunk_groups.items():
                first = group_entries[0]
                total_chunks = first[3]
                uid_sha = first[4]
                if not isinstance(total_chunks, int) or total_chunks <= 0:
                    continue
                if ctx.actor_uid_sha != uid_sha:
                    continue
                by_idx: dict[int, list[str]] = {}
                valid_shape = True
                for entry in group_entries:
                    c_idx, c_tot, c_uid, _stype, c_list = entry[2], entry[3], entry[4], entry[5], entry[6]
                    if (
                        not isinstance(c_idx, int)
                        or c_tot != total_chunks
                        or c_uid != uid_sha
                        or not isinstance(c_list, list)
                        or not c_list
                    ):
                        valid_shape = False
                        break
                    by_idx[c_idx] = c_list
                if not valid_shape:
                    continue
                if set(by_idx.keys()) == set(range(total_chunks)) and all(
                    set(ch) <= ctx.visible_project_sha256s for ch in by_idx.values()
                ):
                    return StreamStepEvaluation(kind="resync_required", reason="pruned_visible_org_scope")

        # 0 matching watermarks -> silently advance scan start to pruned_through_seq!
        effective_after_seq = acl_state.pruned_through_seq

    # ---- Step 4: Retained changelog replay with live exact re-check ----
    visible_changes: list[dict[str, Any]] = []
    scanned_seq = effective_after_seq
    bounded_max = max(1, min(int(max_events), 500))
    has_more_batches = False

    # Scan up to 16 hidden-only chunks in one snapshot so dense hidden traffic never stalls progress
    for _chunk_pass in range(16):
        batch = _fetch_changelog_batch(
            db,
            space_id=space_id,
            after_seq=scanned_seq,
            limit=bounded_max,
        )
        if not batch:
            has_more_batches = False
            break

        for row in batch:
            matched, is_approx = scope_descriptor_matches_actor(
                db,
                actor,
                row.scope_kind,
                row.scope_json,
                row_cols=row,
                org_enabled=org_enabled,
                listing=ctx.listing,
                _ctx=ctx,
            )
            if not matched:
                scanned_seq = row.seq
                continue

            if is_approx:
                if row.op == "delete":
                    return StreamStepEvaluation(kind="resync_required", reason="approx_scope_delete")
                if row.entity_type == "job":
                    live_job_stmt = select(Job).where(
                        Job.space_id == space_id,
                        Job.job_id == row.entity_id,
                    )
                    if has_job_blobs_schema(db):
                        live_job_stmt = live_job_stmt.options(undefer(Job.cold_mask))
                    live_job = db.scalar(live_job_stmt)
                    if live_job is None:
                        return StreamStepEvaluation(
                            kind="resync_required",
                            reason="approx_job_missing_live_row",
                        )
                    p_txt, _r_txt, _e_txt = resolve_job_body(db, live_job)
                    live_view = SimpleNamespace(
                        space_id=live_job.space_id,
                        job_id=live_job.job_id,
                        worker_id=live_job.worker_id,
                        kind=live_job.kind,
                        target_session_id=live_job.target_session_id,
                        workspace_root=live_job.workspace_root,
                        payload_json=p_txt,
                        created_by=live_job.created_by,
                    )
                    try:
                        require_job_access(db, actor, live_view, _listing=ctx.listing)
                    except HTTPException:
                        scanned_seq = row.seq
                        continue
                elif row.entity_type == "notification":
                    live_notif = db.scalar(
                        select(NotificationRecord).where(
                            NotificationRecord.space_id == space_id,
                            NotificationRecord.notification_id == row.entity_id,
                        )
                    )
                    if live_notif is None:
                        return StreamStepEvaluation(
                            kind="resync_required",
                            reason="approx_notif_missing_live_row",
                        )
                    if not _live_notification_visible_to_actor(
                        db,
                        actor,
                        live_notif,
                        org_enabled=org_enabled,
                        ctx=ctx,
                    ):
                        scanned_seq = row.seq
                        continue
                else:
                    return StreamStepEvaluation(kind="resync_required", reason="approx_unknown_entity")
            else:
                if row.entity_type == "notification" and row.op != "delete":
                    live_notif = db.scalar(
                        select(NotificationRecord).where(
                            NotificationRecord.space_id == space_id,
                            NotificationRecord.notification_id == row.entity_id,
                        )
                    )
                    if not _live_notification_visible_to_actor(
                        db,
                        actor,
                        live_notif,
                        org_enabled=org_enabled,
                        ctx=ctx,
                    ):
                        scanned_seq = row.seq
                        continue

            scanned_seq = row.seq
            visible_changes.append(
                {
                    "seq": row.seq,
                    "entity_type": row.entity_type,
                    "entity_id": row.entity_id,
                    "session_id": row.session_id,
                    "op": row.op,
                }
            )

        has_more_batches = len(batch) == bounded_max and scanned_seq < acl_state.head_seq
        if visible_changes or not has_more_batches:
            break

    at_head = (scanned_seq == acl_state.head_seq) and not has_more_batches
    if visible_changes:
        if at_head:
            head_digest = compute_canonical_visible_digest(
                db,
                actor,
                policy_fp=meta.policy_fp,
                org_enabled=org_enabled,
                now_utc=now_utc,
                _ctx=ctx,
                use_incremental_cache=True,
                _meta=meta,
                _acl_state=acl_state,
            )
            emitted = pack_stream_cursor(
                fernet=meta.fernet,
                db_incarnation=meta.db_incarnation,
                restore_id=meta.restore_id,
                actor_id=actor.actor_id,
                space_id=space_id,
                scanned_seq=scanned_seq,
                has_head_digest=True,
                scope_set_tag=current_scope_tag,
                head_logical_digest=head_digest,
            )
        else:
            emitted = pack_stream_cursor(
                fernet=meta.fernet,
                db_incarnation=meta.db_incarnation,
                restore_id=meta.restore_id,
                actor_id=actor.actor_id,
                space_id=space_id,
                scanned_seq=scanned_seq,
                has_head_digest=False,
                scope_set_tag=current_scope_tag,
            )
        return StreamStepEvaluation(
            kind="changes",
            cursor_to_emit=emitted,
            internal_cursor=emitted,
            changes=visible_changes,
            has_more_batches=has_more_batches,
        )

    # Silent progress over hidden / pruned-hidden rows
    if scanned_seq > unpacked.seq:
        if at_head:
            head_digest = compute_canonical_visible_digest(
                db,
                actor,
                policy_fp=meta.policy_fp,
                org_enabled=org_enabled,
                now_utc=now_utc,
                _ctx=ctx,
                use_incremental_cache=True,
                _meta=meta,
                _acl_state=acl_state,
            )
            if unpacked.has_head_logical_digest and not hmac.compare_digest(
                head_digest, unpacked.head_logical_digest
            ):
                return StreamStepEvaluation(kind="resync_required", reason="head_digest_mismatch")
            next_internal = pack_stream_cursor(
                fernet=meta.fernet,
                db_incarnation=meta.db_incarnation,
                restore_id=meta.restore_id,
                actor_id=actor.actor_id,
                space_id=space_id,
                scanned_seq=scanned_seq,
                has_head_digest=True,
                scope_set_tag=current_scope_tag,
                head_logical_digest=head_digest,
            )
        else:
            next_internal = pack_stream_cursor(
                fernet=meta.fernet,
                db_incarnation=meta.db_incarnation,
                restore_id=meta.restore_id,
                actor_id=actor.actor_id,
                space_id=space_id,
                scanned_seq=scanned_seq,
                has_head_digest=False,
                scope_set_tag=current_scope_tag,
            )
    else:
        next_internal = cursor_token

    return StreamStepEvaluation(
        kind="silent",
        internal_cursor=next_internal,
        has_more_batches=has_more_batches,
    )


# ============================================================================
# In-Process Commit Wakeup Hub & Bounded-Send Zero-Leak SSE Response
# ============================================================================


@dataclass(eq=False)
class _StreamWaiter:
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event


class SpaceChangelogHub:
    """Zero-DB-connection in-memory commit notifier hooked to SQLAlchemy commit events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: set[_StreamWaiter] = set()

    @property
    def active_waiter_count(self) -> int:
        with self._lock:
            return len(self._waiters)

    def register(self, loop: asyncio.AbstractEventLoop) -> _StreamWaiter:
        waiter = _StreamWaiter(loop=loop, event=asyncio.Event())
        with self._lock:
            self._waiters.add(waiter)
        return waiter

    def unregister(self, waiter: _StreamWaiter | None) -> None:
        if waiter is None:
            return
        with self._lock:
            self._waiters.discard(waiter)

    def notify_all(self) -> None:
        with self._lock:
            snapshot = list(self._waiters)
        for waiter in snapshot:
            try:
                waiter.loop.call_soon_threadsafe(waiter.event.set)
            except RuntimeError:
                pass


_GLOBAL_CHANGELOG_HUB = SpaceChangelogHub()
_ENGINE_LISTENER_REGISTERED = False
_ENGINE_LISTENER_LOCK = threading.Lock()


def get_space_changelog_hub() -> SpaceChangelogHub:
    return _GLOBAL_CHANGELOG_HUB


def ensure_sqlalchemy_commit_wakeup_listener() -> None:
    global _ENGINE_LISTENER_REGISTERED
    with _ENGINE_LISTENER_LOCK:
        if _ENGINE_LISTENER_REGISTERED:
            return
        _ENGINE_LISTENER_REGISTERED = True

    def _on_engine_commit(_conn: Any) -> None:
        _GLOBAL_CHANGELOG_HUB.notify_all()

    sa_event.listen(Engine, "commit", _on_engine_commit)


ensure_sqlalchemy_commit_wakeup_listener()


def format_sse_frame(
    *,
    event: str,
    data: dict[str, Any],
    event_id: str | None = None,
) -> bytes:
    """Format a named SSE frame (`event_id` MUST be omitted on heartbeat / resync_required / auth_revoked!)."""
    lines: list[str] = [f"event: {event}"]
    if event_id:
        lines.append(f"id: {event_id}")
    payload = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    lines.append(f"data: {payload}")
    lines.append("")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


class BoundedEventStreamResponse(Response):
    """ASGI SSE response enforcing a strict per-frame send timeout and deterministic waiter cleanup."""

    media_type = "text/event-stream"

    def __init__(
        self,
        body_iterator: AsyncIterator[bytes],
        *,
        send_timeout_seconds: float = DEFAULT_SSE_SEND_TIMEOUT_SECONDS,
        headers: Mapping[str, str] | None = None,
        on_cleanup: Callable[[], None] | None = None,
    ) -> None:
        merged_headers = {
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
        if headers:
            merged_headers.update(headers)
        super().__init__(content=b"", status_code=200, headers=merged_headers, media_type=self.media_type)
        # Strip Starlette's auto-added `content-length: 0` so Uvicorn/HTTP/1.1 + nginx stream SSE frames!
        self.raw_headers = [(k, v) for (k, v) in self.raw_headers if k.lower() != b"content-length"]
        self.body_iterator = body_iterator
        self.send_timeout_seconds = max(0.05, float(send_timeout_seconds))
        self._on_cleanup = on_cleanup
        self._cleaned_up = False

    def _run_cleanup(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        cb = self._on_cleanup
        self._on_cleanup = None
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def __del__(self) -> None:
        self._run_cleanup()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        disconnected = asyncio.Event()

        async def _watch_disconnect() -> None:
            try:
                while not disconnected.is_set():
                    msg = await receive()
                    if msg.get("type") == "http.disconnect":
                        disconnected.set()
                        break
            except Exception:
                disconnected.set()

        watch_task = asyncio.create_task(_watch_disconnect())
        anext_fut: asyncio.Future[Any] | None = None
        disc_iter_fut: asyncio.Future[Any] | None = None
        send_fut: asyncio.Future[Any] | None = None
        disc_fut: asyncio.Future[Any] | None = None
        started = False
        clean_finish = False
        try:
            await asyncio.wait_for(
                send(
                    {
                        "type": "http.response.start",
                        "status": self.status_code,
                        "headers": self.raw_headers,
                    }
                ),
                timeout=self.send_timeout_seconds,
            )
            started = True
            while not disconnected.is_set():
                anext_fut = asyncio.ensure_future(self.body_iterator.__anext__())
                disc_iter_fut = asyncio.ensure_future(disconnected.wait())
                done_iter, pending_iter = await asyncio.wait(
                    {anext_fut, disc_iter_fut},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending_iter:
                    p.cancel()
                if pending_iter:
                    await asyncio.gather(*pending_iter, return_exceptions=True)
                if disc_iter_fut in done_iter:
                    if anext_fut.done() and not anext_fut.cancelled():
                        try:
                            _ = anext_fut.exception()
                        except BaseException:
                            pass
                    anext_fut = None
                    disc_iter_fut = None
                    break
                disc_iter_fut = None
                try:
                    chunk = anext_fut.result()
                except StopAsyncIteration:
                    anext_fut = None
                    clean_finish = True
                    break
                anext_fut = None

                if disconnected.is_set():
                    break
                data_bytes = chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8")
                send_fut = asyncio.ensure_future(
                    send({"type": "http.response.body", "body": data_bytes, "more_body": True})
                )
                disc_fut = asyncio.ensure_future(disconnected.wait())
                try:
                    done, pending = await asyncio.wait(
                        {send_fut, disc_fut},
                        timeout=self.send_timeout_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if pending:
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(*pending, return_exceptions=True),
                                timeout=1.0,
                            )
                        except (TimeoutError, asyncio.TimeoutError):
                            pass
                    if not done or disc_fut in done:
                        if send_fut.done() and not send_fut.cancelled():
                            try:
                                _ = send_fut.exception()
                            except BaseException:
                                pass
                        send_fut = None
                        disc_fut = None
                        break
                    await send_fut
                    send_fut = None
                    disc_fut = None
                except (TimeoutError, asyncio.TimeoutError, ClientDisconnect, OSError):
                    break

            if started and clean_finish and not disconnected.is_set():
                try:
                    await asyncio.wait_for(
                        send({"type": "http.response.body", "body": b"", "more_body": False}),
                        timeout=min(1.0, self.send_timeout_seconds),
                    )
                except Exception:
                    pass
        finally:
            disconnected.set()
            child_futs = [
                fut
                for fut in (send_fut, disc_fut, anext_fut, disc_iter_fut, watch_task)
                if fut is not None and not fut.done()
            ]
            for fut in child_futs:
                fut.cancel()
            if child_futs:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*child_futs, return_exceptions=True),
                        timeout=1.0,
                    )
                except BaseException:
                    pass
            for fut in (send_fut, disc_fut, anext_fut, disc_iter_fut, watch_task):
                if fut is not None and fut.done() and not fut.cancelled():
                    try:
                        _ = fut.exception()
                    except BaseException:
                        pass
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except BaseException:
                    pass
            self._run_cleanup()
