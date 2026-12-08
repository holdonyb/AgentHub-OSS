from __future__ import annotations

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from threading import RLock
import time
from typing import Any, Iterator
from uuid import uuid4


STATE_VERSION = 1
MAX_QUARANTINE_ARCHIVE_BYTES = 262_144
QUARANTINE_RING_MAX_KEYS = 512
OUTBOX_BACKENDS = frozenset({"sqlite", "json"})
TERMINAL_EXECUTION_VALUES = frozenset({"succeeded", "failed", "cancelled", "terminated"})
PERMANENT_CONFLICT_REASON_BY_CODE: dict[str, str] = {
    "RUNTIME_GENERATION_FENCED": "runtime_generation_fenced",
    "RUNTIME_PRODUCER_EPOCH_FENCED": "runtime_producer_epoch_fenced",
    "RUNTIME_CONVERSATION_IDENTITY_CONFLICT": "runtime_conversation_identity_conflict",
    "RUNTIME_COMPAT_MAPPING_CONFLICT": "runtime_compat_mapping_conflict",
    "RUNTIME_OPEN_REPLAY_UNAVAILABLE": "runtime_open_replay_unavailable",
    "RUNTIME_EVENT_DUPLICATE_CONFLICT": "runtime_event_duplicate_conflict",
    "SESSION_CONTENT_DELETED": "session_content_deleted",
}
QUARANTINE_DEGRADED_REASONS = frozenset(
    {
        "generation_continuity_unproven",
        "generation_changed_with_pending_events",
        *PERMANENT_CONFLICT_REASON_BY_CODE.values(),
    }
)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_outbox_backend(explicit: str | None = None) -> str:
    raw = explicit if explicit is not None else os.getenv("AGENTHUB_OUTBOX_BACKEND", "sqlite")
    normalized = str(raw or "").strip().lower() or "sqlite"
    if normalized not in OUTBOX_BACKENDS:
        raise ValueError(f"Unsupported runtime outbox backend: {raw!r}")
    return normalized


class RuntimeOutboxError(RuntimeError):
    pass


class RuntimeOutboxFull(RuntimeOutboxError):
    pass


class RuntimeConflictQuarantined(RuntimeOutboxError):
    pass


class RuntimePreparationDeferred(RuntimeOutboxError):
    pass


class _StaleBindingRetry(RuntimeOutboxError):
    pass


class _StaleConflictSuperseded(RuntimeOutboxError):
    pass


@dataclass
class _TickFlushScope:
    max_entry_seq: int
    acked_count: int = 0


class _JsonOutboxEntry(dict):
    _local_entry_seq: int = 0

    def __deepcopy__(self, memo: dict[int, Any]) -> "_JsonOutboxEntry":
        copied = _JsonOutboxEntry({k: deepcopy(v, memo) for k, v in self.items()})
        copied._local_entry_seq = self._local_entry_seq
        memo[id(self)] = copied
        return copied


def _json_entry_seq(entry: Any) -> int:
    return int(getattr(entry, "_local_entry_seq", 0))


@dataclass(frozen=True)
class RuntimeOutboxBounds:
    max_events: int = 4096
    max_disk_bytes: int = 16 * 1024 * 1024
    max_event_bytes: int = 64 * 1024

    def __post_init__(self) -> None:
        if self.max_events < 1 or self.max_disk_bytes < 1024 or self.max_event_bytes < 256:
            raise ValueError("Runtime outbox bounds must be positive and operationally usable")
        if self.max_event_bytes > self.max_disk_bytes:
            raise ValueError("Runtime outbox event bound cannot exceed its disk bound")


@dataclass(frozen=True)
class RuntimeConversationIdentity:
    conversation_key: str
    provider: str
    provider_scope_ref: str
    provider_conversation_ref: str
    provider_runtime_ref: str | None
    compat_session_id: str
    adapter_name: str
    adapter_version: str
    mode: str = "attach"

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_key": self.conversation_key,
            "provider": self.provider,
            "provider_scope_ref": self.provider_scope_ref,
            "provider_conversation_ref": self.provider_conversation_ref,
            "provider_runtime_ref": self.provider_runtime_ref,
            "compat_session_id": self.compat_session_id,
            "adapter_name": self.adapter_name,
            "adapter_version": self.adapter_version,
            "mode": self.mode,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "RuntimeConversationIdentity":
        return cls(
            conversation_key=str(value["conversation_key"]),
            provider=str(value["provider"]),
            provider_scope_ref=str(value["provider_scope_ref"]),
            provider_conversation_ref=str(value["provider_conversation_ref"]),
            provider_runtime_ref=(
                str(value["provider_runtime_ref"])
                if value.get("provider_runtime_ref") is not None
                else None
            ),
            compat_session_id=str(value["compat_session_id"]),
            adapter_name=str(value["adapter_name"]),
            adapter_version=str(value["adapter_version"]),
            mode=str(value.get("mode") or "attach"),
        )


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _canonical_text(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _canonical_event_without_seq(event: dict[str, Any]) -> str:
    return _canonical_text({k: v for k, v in event.items() if k != "seq"})


def _normalize_canonical_event_text(raw_text: str) -> str:
    try:
        parsed = json.loads(raw_text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return raw_text
    if isinstance(parsed, dict):
        return _canonical_event_without_seq(parsed)
    return raw_text


def _is_terminal_execution_event(event: Any) -> bool:
    return (
        isinstance(event, dict)
        and event.get("event_type") == "execution.changed"
        and isinstance(event.get("payload"), dict)
        and event["payload"].get("execution") in TERMINAL_EXECUTION_VALUES
    )


def _parse_digest_archive_key(archive_key: str) -> tuple[str, int, int] | None:
    if "@" not in archive_key:
        return None
    left, seq_part = archive_key.rsplit("@", 1)
    if not seq_part.isdigit() or ":" not in left:
        return None
    left2, count_part = left.rsplit(":", 1)
    if not count_part.isdigit() or "|" not in left2:
        return None
    _, digest_part = left2.rsplit("|", 1)
    if len(digest_part) != 24 or any(ch not in "0123456789abcdef" for ch in digest_part):
        return None
    return digest_part, int(count_part), int(seq_part)


def _synchronized(method: Any) -> Any:
    @wraps(method)
    def guarded(self: "RuntimeEventOutbox", *args: Any, **kwargs: Any) -> Any:
        with self._state_lock:
            return method(self, *args, **kwargs)

    return guarded


class RuntimeEventOutbox:
    def __init__(
        self,
        root: Path,
        *,
        bounds: RuntimeOutboxBounds = RuntimeOutboxBounds(),
        backend: str | None = None,
    ) -> None:
        self._state_lock = RLock()
        self._conn: sqlite3.Connection | None = None
        self._lock_handle: Any = None
        self._lock_acquired = False
        self._closed = True
        self._read_only = False
        self._degraded_reason: str | None = None
        self.backend = _resolve_outbox_backend(backend)
        self.root = Path(root)
        self.bounds = bounds
        self.state_path = self.root / "outbox-v1.json"
        self.migrated_state_path = self.root / "outbox-v1.json.migrated"
        self.sqlite_path = self.root / "outbox-v1.sqlite3"
        self.retired_sqlite_path = self.root / "outbox-v1.sqlite3.retired"
        self.lock_path = self.root / "outbox-v1.lock"
        self.quarantine_archive_path = self.root / "quarantine-archive-v1.jsonl"
        self.sticky_degraded_path = self.root / "outbox-v1.degraded"
        self.producer_epoch = str(uuid4())
        self.previous_producer_epoch: str | None = None
        self._last_imported_json_sha256: str | None = None
        self._archived_quarantine_keys_ring: list[str] = []
        self._committed_purge_seq: int = 0
        self._last_committed_archive_key: str | None = None
        self._maybe_uncommitted_archive_tail: bool = False
        self._transient_prep_disk_bound: bool = False
        self._sticky_degraded_reason: str | None = None
        self._active_http_streams: dict[tuple[str, str], int] = {}
        self._entry_bound_local = threading.local()
        self._next_json_entry_seq: int = 1
        self._entry_count = 0
        self._stream_next_seq: dict[tuple[str, str], int] = {}
        self._json_stream_owners: dict[str, str] = {}
        self._logical_bytes = 145
        self._bindings_cache: dict[str, dict[str, Any]] = {}
        self._identities_cache: dict[str, dict[str, Any]] = {}
        self._state: dict[str, Any] = self._empty_state()

        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.root.chmod(0o700)
        except OSError:
            pass
        self._lock_handle = self.lock_path.open("a+b")
        self._acquire_lock()
        self._lock_acquired = True
        self._closed = False
        try:
            if self.backend == "sqlite":
                self._init_sqlite_backend()
            else:
                self._init_json_backend()
            self._maybe_uncommitted_archive_tail = self.quarantine_archive_path.exists()
        except BaseException:
            self._close_handles_unlocked()
            self._closed = True
            raise

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Backend initialization & dual migration
    # ------------------------------------------------------------------

    def _read_sticky_degraded_file_unlocked(self) -> str | None:
        try:
            raw = self.sticky_degraded_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return raw[:64] if raw else None

    def _write_sticky_degraded_file_locked(self, reason: str | None) -> bool:
        if not reason:
            for attempt in range(3):
                try:
                    self.sticky_degraded_path.unlink(missing_ok=True)
                    return True
                except OSError:
                    if attempt < 2:
                        time.sleep(0.002)
            return not self.sticky_degraded_path.exists()
        payload = (reason[:64] + "\n").encode("utf-8")
        for attempt in range(3):
            temp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=self.root,
                    prefix=".outbox-degraded-",
                    suffix=".tmp",
                    delete=False,
                ) as stream:
                    temp_path = Path(stream.name)
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    temp_path.chmod(0o600)
                except OSError:
                    pass
                if attempt > 0:
                    try:
                        self.sticky_degraded_path.chmod(0o600)
                    except OSError:
                        pass
                os.replace(temp_path, self.sticky_degraded_path)
                temp_path = None
                return True
            except OSError:
                if attempt < 2:
                    time.sleep(0.002)
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
        return False

    def _init_sqlite_backend(self) -> None:
        json_exists = self.state_path.exists()
        raw_json_bytes: bytes | None = None
        json_sha256: str | None = None
        loaded_json: dict[str, Any] | None = None

        if json_exists:
            try:
                raw_json_bytes = self.state_path.read_bytes()
                if len(raw_json_bytes) > self.bounds.max_disk_bytes:
                    raise ValueError("Runtime outbox state exceeds its configured bound")
                json_sha256 = hashlib.sha256(raw_json_bytes).hexdigest()
                parsed = json.loads(raw_json_bytes.decode("utf-8"))
                if isinstance(parsed, dict) and parsed.get("version") == STATE_VERSION:
                    parsed.setdefault("identities", {})
                self._validate_state(parsed)
                loaded_json = parsed
            except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
                self._read_only = True
                self._degraded_reason = "state_corrupt"
                return

        try:
            conn = self._open_sqlite_connection(self.sqlite_path)
            self._conn = conn
            self._ensure_sqlite_schema(conn)
            meta = self._load_sqlite_meta(conn)
        except (OSError, sqlite3.Error, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
            self._close_sqlite_unlocked()
            self._read_only = True
            self._degraded_reason = "state_corrupt"
            return

        persisted_ring = meta.get("archived_quarantine_keys_ring")
        if isinstance(persisted_ring, list):
            self._archived_quarantine_keys_ring = [
                str(item) for item in persisted_ring if isinstance(item, str) and item
            ][-QUARANTINE_RING_MAX_KEYS:]
        else:
            self._archived_quarantine_keys_ring = []
        raw_purge_seq = meta.get("committed_purge_seq")
        self._committed_purge_seq = (
            int(raw_purge_seq)
            if isinstance(raw_purge_seq, int) and not isinstance(raw_purge_seq, bool) and raw_purge_seq >= 0
            else 0
        )
        raw_last_arch = meta.get("last_committed_archive_key")
        self._last_committed_archive_key = (
            str(raw_last_arch) if isinstance(raw_last_arch, str) and raw_last_arch else None
        )

        if loaded_json is not None and json_sha256 is not None:
            last_imported_sha = meta.get("last_imported_json_sha256")
            if isinstance(last_imported_sha, str) and last_imported_sha == json_sha256:
                # Crash recovery strictly AFTER SQLite COMMIT and BEFORE `.migrated` rename:
                # complete the rename without re-importing, then rotate epoch normally.
                os.replace(self.state_path, self.migrated_state_path)
                self._last_imported_json_sha256 = last_imported_sha
                old_epoch = meta.get("producer_epoch")
                self.previous_producer_epoch = (
                    str(old_epoch) if isinstance(old_epoch, str) and old_epoch else None
                )
                persisted_reason = meta.get("degraded_reason")
                self._degraded_reason = (
                    persisted_reason[:64]
                    if isinstance(persisted_reason, str) and persisted_reason
                    else None
                )
                raw_sticky = meta.get("sticky_degraded_reason")
                if isinstance(raw_sticky, str) and raw_sticky:
                    self._sticky_degraded_reason = raw_sticky[:64]
                elif (
                    self._degraded_reason is not None
                    and self._degraded_reason not in QUARANTINE_DEGRADED_REASONS
                ):
                    self._sticky_degraded_reason = self._degraded_reason
                with self._sqlite_tx():
                    conn.execute("DELETE FROM outbox_streams")
                    conn.execute("UPDATE outbox_entries SET assigned_epoch = NULL, assigned_seq = NULL")
                    self._write_sqlite_meta_locked(conn)
            else:
                # Initial migration OR rollback to legacy JSON which modified `outbox-v1.json`:
                # rebuild SQLite state atomically, COMMIT SQLite FIRST, then rename `.migrated`.
                old_json_epoch = loaded_json.get("producer_epoch")
                self.previous_producer_epoch = (
                    str(old_json_epoch) if isinstance(old_json_epoch, str) and old_json_epoch else None
                )
                persisted_reason = loaded_json.get("degraded_reason")
                self._degraded_reason = (
                    persisted_reason[:64]
                    if isinstance(persisted_reason, str) and persisted_reason
                    else None
                )
                raw_j_sticky = loaded_json.get("sticky_degraded_reason")
                if isinstance(raw_j_sticky, str) and raw_j_sticky:
                    self._sticky_degraded_reason = raw_j_sticky[:64]
                elif (
                    self._degraded_reason is not None
                    and self._degraded_reason not in QUARANTINE_DEGRADED_REASONS
                ):
                    self._sticky_degraded_reason = self._degraded_reason
                if self._degraded_reason is None and self._sticky_degraded_reason is not None:
                    self._degraded_reason = self._sticky_degraded_reason
                self._last_imported_json_sha256 = json_sha256
                json_ring = loaded_json.get("archived_quarantine_keys_ring")
                if isinstance(json_ring, list):
                    self._archived_quarantine_keys_ring = [
                        str(item) for item in json_ring if isinstance(item, str) and item
                    ][-QUARANTINE_RING_MAX_KEYS:]
                json_pseq = loaded_json.get("committed_purge_seq")
                if isinstance(json_pseq, int) and not isinstance(json_pseq, bool) and json_pseq > self._committed_purge_seq:
                    self._committed_purge_seq = int(json_pseq)
                json_last_arch = loaded_json.get("last_committed_archive_key")
                if isinstance(json_last_arch, str) and json_last_arch:
                    self._last_committed_archive_key = json_last_arch
                with self._sqlite_tx():
                    conn.execute("DELETE FROM outbox_streams")
                    conn.execute("DELETE FROM outbox_entries")
                    conn.execute("DELETE FROM outbox_bindings")
                    conn.execute("DELETE FROM outbox_identities")
                    for entry in loaded_json["entries"]:
                        conv_key = str(entry["conversation_key"])
                        stream_id = str(entry["stream_id"])
                        ev = entry["event"]
                        ev_text = _canonical_text(ev)
                        ev_bytes = len(ev_text.encode("utf-8"))
                        conn.execute(
                            """
                            INSERT INTO outbox_entries(
                                conversation_key, stream_id, event_id, event_json, event_bytes,
                                assigned_epoch, assigned_seq
                            )
                            VALUES(?, ?, ?, ?, ?, NULL, NULL)
                            """,
                            (conv_key, stream_id, str(ev.get("event_id") or ""), ev_text, ev_bytes),
                        )
                    for conv_key, binding in loaded_json["bindings"].items():
                        if not isinstance(binding, dict):
                            continue
                        b_text = _canonical_text(binding)
                        conn.execute(
                            """
                            INSERT INTO outbox_bindings(conversation_key, binding_json, byte_size)
                            VALUES(?, ?, ?)
                            """,
                            (str(conv_key), b_text, len(b_text.encode("utf-8"))),
                        )
                    for conv_key, ident in loaded_json["identities"].items():
                        if not isinstance(ident, dict):
                            continue
                        i_text = _canonical_text(ident)
                        conn.execute(
                            """
                            INSERT INTO outbox_identities(conversation_key, identity_json, byte_size)
                            VALUES(?, ?, ?)
                            """,
                            (str(conv_key), i_text, len(i_text.encode("utf-8"))),
                        )
                    self._write_sqlite_meta_locked(conn)
                # SQLite COMMIT completed above; ONLY NOW rename `outbox-v1.json` -> `.migrated`.
                os.replace(self.state_path, self.migrated_state_path)
        else:
            last_sha = meta.get("last_imported_json_sha256")
            self._last_imported_json_sha256 = (
                str(last_sha) if isinstance(last_sha, str) and last_sha else None
            )
            if "producer_epoch" in meta:
                old_epoch = meta.get("producer_epoch")
                self.previous_producer_epoch = (
                    str(old_epoch) if isinstance(old_epoch, str) and old_epoch else None
                )
                persisted_reason = meta.get("degraded_reason")
                self._degraded_reason = (
                    persisted_reason[:64]
                    if isinstance(persisted_reason, str) and persisted_reason
                    else None
                )
                raw_sticky = meta.get("sticky_degraded_reason")
                if isinstance(raw_sticky, str) and raw_sticky:
                    self._sticky_degraded_reason = raw_sticky[:64]
                elif (
                    self._degraded_reason is not None
                    and self._degraded_reason not in QUARANTINE_DEGRADED_REASONS
                ):
                    self._sticky_degraded_reason = self._degraded_reason
            else:
                self.previous_producer_epoch = None
                self._degraded_reason = None
                self._sticky_degraded_reason = None

            if self._degraded_reason is None and self._sticky_degraded_reason is not None:
                self._degraded_reason = self._sticky_degraded_reason

            with self._sqlite_tx():
                conn.execute("DELETE FROM outbox_streams")
                conn.execute("UPDATE outbox_entries SET assigned_epoch = NULL, assigned_seq = NULL")
                self._write_sqlite_meta_locked(conn)

        try:
            self._load_sqlite_caches_and_counters_locked(conn)
            if self._sticky_degraded_reason is None:
                file_sticky = self._read_sticky_degraded_file_unlocked()
                if file_sticky:
                    self._sticky_degraded_reason = file_sticky
                    if self._degraded_reason is None:
                        self._degraded_reason = file_sticky
                    with self._sqlite_tx() as s_conn:
                        self._upsert_sqlite_meta_key_locked(s_conn, "degraded_reason", self._degraded_reason)
                        self._upsert_sqlite_meta_key_locked(s_conn, "sticky_degraded_reason", file_sticky)
            else:
                self._write_sticky_degraded_file_locked(self._sticky_degraded_reason)
        except (sqlite3.Error, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
            self._close_sqlite_unlocked()
            self._read_only = True
            self._degraded_reason = "state_corrupt"

    def _init_json_backend(self) -> None:
        if not self.state_path.exists() and self.sqlite_path.exists():
            # Automatic downgrade migration when switched to `AGENTHUB_OUTBOX_BACKEND=json`
            try:
                exported, ring = self._read_full_state_from_sqlite_file(self.sqlite_path)
                self._persist(exported)
                self._archived_quarantine_keys_ring = ring
                self._retire_sqlite_files_unlocked()
            except (OSError, sqlite3.Error, UnicodeError, ValueError, TypeError, json.JSONDecodeError, RuntimeOutboxError):
                self._read_only = True
                self._degraded_reason = "state_corrupt"
                return
        elif self.state_path.exists() and self.sqlite_path.exists():
            # Recover from interrupted `export_legacy_json` after `outbox-v1.json` was replaced
            self._retire_sqlite_files_unlocked()

        if self.state_path.exists():
            try:
                if self.state_path.stat().st_size > self.bounds.max_disk_bytes:
                    raise ValueError("Runtime outbox state exceeds its configured bound")
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("version") == STATE_VERSION:
                    loaded.setdefault("identities", {})
                self._validate_state(loaded)
                self._state = loaded
                persisted_reason = loaded.get("degraded_reason")
                self._degraded_reason = (
                    persisted_reason[:64]
                    if isinstance(persisted_reason, str) and persisted_reason
                    else None
                )
                raw_sticky_j = loaded.get("sticky_degraded_reason")
                if isinstance(raw_sticky_j, str) and raw_sticky_j:
                    self._sticky_degraded_reason = raw_sticky_j[:64]
                elif (
                    self._degraded_reason is not None
                    and self._degraded_reason not in QUARANTINE_DEGRADED_REASONS
                ):
                    self._sticky_degraded_reason = self._degraded_reason
                if self._sticky_degraded_reason is None:
                    file_sticky_j = self._read_sticky_degraded_file_unlocked()
                    if file_sticky_j:
                        self._sticky_degraded_reason = file_sticky_j
                if self._degraded_reason is None and self._sticky_degraded_reason is not None:
                    self._degraded_reason = self._sticky_degraded_reason
                    self._state["degraded_reason"] = self._degraded_reason
                ring_raw = loaded.get("archived_quarantine_keys_ring")
                if isinstance(ring_raw, list):
                    self._archived_quarantine_keys_ring = [
                        str(k) for k in ring_raw if isinstance(k, str) and k
                    ][-QUARANTINE_RING_MAX_KEYS:]
                raw_pseq = loaded.get("committed_purge_seq")
                if isinstance(raw_pseq, int) and not isinstance(raw_pseq, bool) and raw_pseq >= 0:
                    self._committed_purge_seq = int(raw_pseq)
                raw_last_arch = loaded.get("last_committed_archive_key")
                if isinstance(raw_last_arch, str) and raw_last_arch:
                    self._last_committed_archive_key = raw_last_arch
            except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
                self._read_only = True
                self._degraded_reason = "state_corrupt"
                return
            old_epoch = self._state.get("producer_epoch")
            self.previous_producer_epoch = (
                str(old_epoch) if isinstance(old_epoch, str) and old_epoch else None
            )
        else:
            self.previous_producer_epoch = None

        self._state["previous_producer_epoch"] = self.previous_producer_epoch
        self._state["producer_epoch"] = self.producer_epoch
        self._state["streams"] = {}
        for entry in self._state["entries"]:
            entry["assignment"] = None
        if len(_canonical_bytes(self._state)) > self.bounds.max_disk_bytes:
            self._state["previous_producer_epoch"] = None
            self.previous_producer_epoch = None
        if (
            len(_canonical_bytes(self._state)) > self.bounds.max_disk_bytes
            and self._sticky_degraded_reason is not None
        ):
            self._state.pop("sticky_degraded_reason", None)
            if len(_canonical_bytes(self._state)) > self.bounds.max_disk_bytes:
                self._state["degraded_reason"] = None
        if self._sticky_degraded_reason is not None:
            marker_ok = (
                self._read_sticky_degraded_file_unlocked() == self._sticky_degraded_reason
                or self._write_sticky_degraded_file_locked(self._sticky_degraded_reason)
            )
            if not marker_ok and self._state.get("degraded_reason") is None:
                raise RuntimeOutboxError("Runtime outbox could not persist its degraded health warning")
        self._persist(self._state)
        self._ensure_json_entries_sequenced_locked(self._state)
        self._json_stream_owners.clear()

    @staticmethod
    def _open_sqlite_connection(db_path: Path) -> sqlite3.Connection:
        try:
            created = not db_path.exists() or db_path.stat().st_size == 0
        except OSError:
            created = not db_path.exists()
        conn = sqlite3.connect(
            str(db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            if created:
                conn.execute("PRAGMA page_size = 512")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA wal_autocheckpoint = 8000")
            conn.execute("PRAGMA schema_version").fetchone()
        except BaseException:
            conn.close()
            raise
        if created:
            try:
                db_path.chmod(0o600)
            except OSError:
                pass
        return conn

    @staticmethod
    def _ensure_sqlite_schema(conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox_meta (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox_entries (
                    entry_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_key TEXT NOT NULL,
                    stream_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    event_json TEXT NOT NULL,
                    event_bytes INTEGER NOT NULL,
                    assigned_epoch TEXT NULL,
                    assigned_seq INTEGER NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS ix_outbox_entries_conv_stream_seq
                ON outbox_entries(conversation_key, stream_id, entry_seq ASC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox_bindings (
                    conversation_key TEXT PRIMARY KEY,
                    binding_json TEXT NOT NULL,
                    byte_size INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox_identities (
                    conversation_key TEXT PRIMARY KEY,
                    identity_json TEXT NOT NULL,
                    byte_size INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox_streams (
                    stream_key TEXT PRIMARY KEY,
                    conversation_key TEXT NOT NULL,
                    stream_id TEXT NOT NULL,
                    next_seq INTEGER NOT NULL
                )
                """
            )
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    @staticmethod
    def _load_sqlite_meta(conn: sqlite3.Connection) -> dict[str, Any]:
        rows = conn.execute("SELECT key, value_json FROM outbox_meta").fetchall()
        meta: dict[str, Any] = {}
        for row in rows:
            meta[str(row["key"])] = json.loads(str(row["value_json"]))
        if "version" in meta and meta["version"] != STATE_VERSION:
            raise ValueError("unsupported Runtime outbox SQLite version")
        return meta

    def _write_sqlite_meta_locked(self, conn: sqlite3.Connection) -> None:
        items = (
            ("version", STATE_VERSION),
            ("producer_epoch", self.producer_epoch),
            ("previous_producer_epoch", self.previous_producer_epoch),
            ("degraded_reason", self._degraded_reason),
            ("sticky_degraded_reason", self._sticky_degraded_reason),
            ("last_imported_json_sha256", self._last_imported_json_sha256),
            ("archived_quarantine_keys_ring", self._archived_quarantine_keys_ring[-QUARANTINE_RING_MAX_KEYS:]),
            ("committed_purge_seq", self._committed_purge_seq),
            ("last_committed_archive_key", self._last_committed_archive_key),
        )
        conn.executemany(
            """
            INSERT INTO outbox_meta(key, value_json)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
            """,
            [(key, _canonical_text(val)) for key, val in items],
        )

    def _upsert_sqlite_meta_key_locked(self, conn: sqlite3.Connection, key: str, val: Any) -> None:
        conn.execute(
            """
            INSERT INTO outbox_meta(key, value_json)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
            """,
            (key, _canonical_text(val)),
        )

    def _load_sqlite_caches_and_counters_locked(self, conn: sqlite3.Connection) -> None:
        bindings: dict[str, dict[str, Any]] = {}
        for row in conn.execute("SELECT conversation_key, binding_json FROM outbox_bindings").fetchall():
            parsed_b = json.loads(str(row["binding_json"]))
            if not isinstance(parsed_b, dict):
                raise ValueError("invalid Runtime outbox binding")
            bindings[str(row["conversation_key"])] = parsed_b

        identities: dict[str, dict[str, Any]] = {}
        for row in conn.execute("SELECT conversation_key, identity_json FROM outbox_identities").fetchall():
            parsed_i = json.loads(str(row["identity_json"]))
            if not isinstance(parsed_i, dict):
                raise ValueError("invalid Runtime outbox identity")
            identities[str(row["conversation_key"])] = parsed_i

        self._bindings_cache = bindings
        self._identities_cache = identities
        self._stream_next_seq = {}
        for row in conn.execute(
            "SELECT conversation_key, stream_id, next_seq FROM outbox_streams"
        ).fetchall():
            self._stream_next_seq[(str(row["conversation_key"]), str(row["stream_id"]))] = int(
                row["next_seq"]
            )
        for row in conn.execute(
            """
            SELECT conversation_key, stream_id, MAX(assigned_seq) AS max_seq
            FROM outbox_entries
            WHERE assigned_epoch = ? AND assigned_seq IS NOT NULL
            GROUP BY conversation_key, stream_id
            """,
            (self.producer_epoch,),
        ).fetchall():
            pair = (str(row["conversation_key"]), str(row["stream_id"]))
            candidate_next = int(row["max_seq"]) + 1
            if candidate_next > self._stream_next_seq.get(pair, 1):
                self._stream_next_seq[pair] = candidate_next
        self._recompute_sqlite_counters_locked(conn)

    def _recompute_sqlite_counters_locked(self, conn: sqlite3.Connection) -> None:
        entry_row = conn.execute(
            """
            SELECT COUNT(*),
                   COALESCE(
                       SUM(
                           event_bytes
                           + LENGTH(CAST(conversation_key AS BLOB))
                           + LENGTH(CAST(stream_id AS BLOB))
                           + 62
                       ),
                       0
                   )
            FROM outbox_entries
            """
        ).fetchone()
        binding_bytes = int(
            conn.execute(
                """
                SELECT COALESCE(SUM(byte_size + LENGTH(CAST(conversation_key AS BLOB)) + 4), 0)
                FROM outbox_bindings
                """
            ).fetchone()[0]
        )
        identity_bytes = int(
            conn.execute(
                """
                SELECT COALESCE(SUM(byte_size + LENGTH(CAST(conversation_key AS BLOB)) + 4), 0)
                FROM outbox_identities
                """
            ).fetchone()[0]
        )
        self._entry_count = int(entry_row[0]) if entry_row is not None else 0
        entries_bytes = int(entry_row[1]) if entry_row is not None else 0
        self._logical_bytes = 145 + entries_bytes + binding_bytes + identity_bytes

    @contextmanager
    def _sqlite_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn
        if conn is None:
            raise RuntimeOutboxError("Runtime outbox SQLite connection is unavailable")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except (OSError, sqlite3.Error) as exc:
            self._degraded_reason = "persistence_failure"
            raise RuntimeOutboxError("Runtime outbox could not start transaction") from exc
        try:
            yield conn
            conn.execute("COMMIT")
        except RuntimeOutboxError:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except (OSError, sqlite3.Error) as exc:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            self._degraded_reason = "persistence_failure"
            raise RuntimeOutboxError("Runtime outbox could not persist its next state") from exc
        except BaseException:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    @staticmethod
    def _read_full_state_from_sqlite_file(db_path: Path) -> tuple[dict[str, Any], list[str]]:
        conn = RuntimeEventOutbox._open_sqlite_connection(db_path)
        try:
            meta = RuntimeEventOutbox._load_sqlite_meta(conn)
            streams: dict[str, int] = {}
            for row in conn.execute("SELECT stream_key, next_seq FROM outbox_streams").fetchall():
                streams[str(row["stream_key"])] = int(row["next_seq"])
            bindings: dict[str, dict[str, Any]] = {}
            for row in conn.execute("SELECT conversation_key, binding_json FROM outbox_bindings").fetchall():
                bindings[str(row["conversation_key"])] = json.loads(str(row["binding_json"]))
            identities: dict[str, dict[str, Any]] = {}
            for row in conn.execute("SELECT conversation_key, identity_json FROM outbox_identities").fetchall():
                identities[str(row["conversation_key"])] = json.loads(str(row["identity_json"]))
            entries: list[dict[str, Any]] = []
            for row in conn.execute(
                """
                SELECT conversation_key, stream_id, event_json, assigned_epoch, assigned_seq
                FROM outbox_entries
                ORDER BY entry_seq ASC
                """
            ).fetchall():
                assigned_epoch = row["assigned_epoch"]
                assigned_seq = row["assigned_seq"]
                assignment = (
                    {"producer_epoch": str(assigned_epoch), "seq": int(assigned_seq)}
                    if assigned_epoch is not None and assigned_seq is not None
                    else None
                )
                entries.append(
                    {
                        "conversation_key": str(row["conversation_key"]),
                        "stream_id": str(row["stream_id"]),
                        "event": json.loads(str(row["event_json"])),
                        "assignment": assignment,
                    }
                )
            ring_raw = meta.get("archived_quarantine_keys_ring")
            ring = (
                [str(k) for k in ring_raw if isinstance(k, str) and k][-QUARANTINE_RING_MAX_KEYS:]
                if isinstance(ring_raw, list)
                else []
            )
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        finally:
            conn.close()

        state: dict[str, Any] = {
            "version": STATE_VERSION,
            "producer_epoch": meta.get("producer_epoch"),
            "previous_producer_epoch": meta.get("previous_producer_epoch"),
            "streams": streams,
            "bindings": bindings,
            "identities": identities,
            "entries": entries,
            "degraded_reason": meta.get("degraded_reason"),
        }
        if ring:
            state["archived_quarantine_keys_ring"] = ring
        raw_pseq = meta.get("committed_purge_seq")
        if isinstance(raw_pseq, int) and not isinstance(raw_pseq, bool) and raw_pseq > 0:
            state["committed_purge_seq"] = int(raw_pseq)
        raw_last_arch = meta.get("last_committed_archive_key")
        if isinstance(raw_last_arch, str) and raw_last_arch:
            state["last_committed_archive_key"] = raw_last_arch
        raw_sticky_meta = meta.get("sticky_degraded_reason")
        if isinstance(raw_sticky_meta, str) and raw_sticky_meta:
            state["sticky_degraded_reason"] = raw_sticky_meta[:64]
        RuntimeEventOutbox._validate_state(state)
        return state, ring

    def _retire_sqlite_files_unlocked(self) -> None:
        self._close_sqlite_unlocked()
        if self.sqlite_path.exists():
            os.replace(self.sqlite_path, self.retired_sqlite_path)
        for sidecar in (
            Path(f"{self.sqlite_path}-wal"),
            Path(f"{self.sqlite_path}-shm"),
        ):
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass

    @_synchronized
    def export_legacy_json(self) -> Path:
        """Cleanly export SQLite state to `outbox-v1.json`, closing all SQLite/WAL handles first and retiring `.sqlite3`."""
        self._ensure_writable()
        if self.backend == "json":
            self._persist(self._state)
            self.close()
            return self.state_path

        conn = self._conn
        if conn is None:
            raise RuntimeOutboxError("Runtime outbox SQLite connection is unavailable")

        streams: dict[str, int] = {}
        for row in conn.execute("SELECT stream_key, next_seq FROM outbox_streams").fetchall():
            streams[str(row["stream_key"])] = int(row["next_seq"])
        for (ckey, sid), nseq in self._stream_next_seq.items():
            skey = self._stream_key(ckey, sid)
            if int(nseq) > streams.get(skey, 0):
                streams[skey] = int(nseq)
        entries: list[dict[str, Any]] = []
        for row in conn.execute(
            """
            SELECT conversation_key, stream_id, event_json, assigned_epoch, assigned_seq
            FROM outbox_entries
            ORDER BY entry_seq ASC
            """
        ).fetchall():
            assigned_epoch = row["assigned_epoch"]
            assigned_seq = row["assigned_seq"]
            assignment = (
                {"producer_epoch": str(assigned_epoch), "seq": int(assigned_seq)}
                if assigned_epoch is not None and assigned_seq is not None
                else None
            )
            entries.append(
                {
                    "conversation_key": str(row["conversation_key"]),
                    "stream_id": str(row["stream_id"]),
                    "event": json.loads(str(row["event_json"])),
                    "assignment": assignment,
                }
            )
        exported_state: dict[str, Any] = {
            "version": STATE_VERSION,
            "producer_epoch": self.producer_epoch,
            "previous_producer_epoch": self.previous_producer_epoch,
            "streams": streams,
            "bindings": deepcopy(self._bindings_cache),
            "identities": deepcopy(self._identities_cache),
            "entries": entries,
            "degraded_reason": self._degraded_reason,
        }
        if self._archived_quarantine_keys_ring:
            exported_state["archived_quarantine_keys_ring"] = list(
                self._archived_quarantine_keys_ring[-QUARANTINE_RING_MAX_KEYS:]
            )
        if self._committed_purge_seq > 0:
            exported_state["committed_purge_seq"] = self._committed_purge_seq
        if self._last_committed_archive_key:
            exported_state["last_committed_archive_key"] = self._last_committed_archive_key
        if self._sticky_degraded_reason:
            exported_state["sticky_degraded_reason"] = self._sticky_degraded_reason
        self._validate_state(exported_state)
        payload = _canonical_bytes(exported_state)
        if len(payload) > self.bounds.max_disk_bytes:
            raise RuntimeOutboxFull("Runtime outbox state exceeds its disk bound")

        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        # Step 1: Explicitly close ALL SQLite/WAL handles before touching files on disk.
        self._close_sqlite_unlocked()
        try:
            # Step 2: Atomically write `outbox-v1.json` (`tmp + fsync + os.replace`).
            self._persist(exported_state)
            # Step 3: Retire `outbox-v1.sqlite3` -> `.retired` and cleanup `-wal`/`-shm`.
            self._retire_sqlite_files_unlocked()
        finally:
            self._close_handles_unlocked()
            self._closed = True
        return self.state_path

    # ------------------------------------------------------------------
    # Public Outbox Operations
    # ------------------------------------------------------------------

    @property
    @_synchronized
    def pending_count(self) -> int:
        if self.backend == "sqlite":
            return self._entry_count
        return len(self._state["entries"])

    @_synchronized
    def meta_snapshot(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "producer_epoch": self.producer_epoch,
            "previous_producer_epoch": self.previous_producer_epoch,
            "degraded_reason": self._degraded_reason,
            "last_imported_json_sha256": self._last_imported_json_sha256,
            "archived_quarantine_keys_ring": list(self._archived_quarantine_keys_ring),
            "committed_purge_seq": self._committed_purge_seq,
        }

    @_synchronized
    def enqueue(
        self,
        conversation_key: str,
        stream_id: str,
        event: dict[str, Any],
        *,
        identity: RuntimeConversationIdentity | None = None,
    ) -> None:
        self._ensure_writable()
        conversation_key = conversation_key.strip()
        stream_id = stream_id.strip()
        if not conversation_key or not stream_id:
            raise ValueError("Runtime outbox conversation and stream identities are required")
        if identity is not None and identity.conversation_key != conversation_key:
            raise ValueError("Runtime outbox conversation identity key mismatch")
        event_copy = deepcopy(event)
        required = {"event_id", "event_type", "source", "payload_schema", "payload"}
        if not required.issubset(event_copy) or not str(event_copy.get("event_id") or "").strip():
            raise ValueError("Runtime outbox event envelope is incomplete")
        event_text = _canonical_text(event_copy)
        event_bytes = len(event_text.encode("utf-8"))
        if event_bytes > self.bounds.max_event_bytes:
            self._degrade_and_raise("event_bound")

        if self.backend == "sqlite":
            if self._entry_count >= self.bounds.max_events:
                self._degrade_and_raise("event_count_bound")
            entry_overhead = (
                event_bytes
                + len(conversation_key.encode("utf-8"))
                + len(stream_id.encode("utf-8"))
                + 62
            )
            ident_dict: dict[str, Any] | None = identity.to_dict() if identity is not None else None
            ident_needs_upsert = False
            ident_text = ""
            ident_bytes = 0
            ident_delta = 0
            if ident_dict is not None and self._identities_cache.get(conversation_key) != ident_dict:
                ident_needs_upsert = True
                ident_text = _canonical_text(ident_dict)
                ident_bytes = len(ident_text.encode("utf-8"))
                key_bytes = len(conversation_key.encode("utf-8")) + 4
                prev_ident = self._identities_cache.get(conversation_key)
                prev_bytes = (
                    (len(_canonical_bytes(prev_ident)) + key_bytes) if prev_ident is not None else 0
                )
                ident_delta = (ident_bytes + key_bytes) - prev_bytes
            if self._logical_bytes + entry_overhead + ident_delta > self.bounds.max_disk_bytes:
                self._degrade_and_raise("disk_bound")
            with self._sqlite_tx() as conn:
                if ident_needs_upsert:
                    conn.execute(
                        """
                        INSERT INTO outbox_identities(conversation_key, identity_json, byte_size)
                        VALUES(?, ?, ?)
                        ON CONFLICT(conversation_key) DO UPDATE SET
                            identity_json = excluded.identity_json,
                            byte_size = excluded.byte_size
                        """,
                        (conversation_key, ident_text, ident_bytes),
                    )
                conn.execute(
                    """
                    INSERT INTO outbox_entries(
                        conversation_key, stream_id, event_id, event_json, event_bytes,
                        assigned_epoch, assigned_seq
                    )
                    VALUES(?, ?, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        conversation_key,
                        stream_id,
                        str(event_copy["event_id"]),
                        event_text,
                        event_bytes,
                    ),
                )
            if ident_dict is not None:
                self._identities_cache[conversation_key] = ident_dict
            self._entry_count += 1
            self._logical_bytes += entry_overhead + ident_delta
            return

        if len(self._state["entries"]) >= self.bounds.max_events:
            self._degrade_and_raise("event_count_bound")
        candidate = deepcopy(self._state)
        if identity is not None:
            candidate["identities"][conversation_key] = identity.to_dict()
        new_json_entry = _JsonOutboxEntry(
            {
                "conversation_key": conversation_key,
                "stream_id": stream_id,
                "event": event_copy,
                "assignment": None,
            }
        )
        new_json_entry._local_entry_seq = self._next_json_entry_seq
        self._next_json_entry_seq += 1
        candidate["entries"].append(new_json_entry)
        self._persist_candidate(candidate)

    @_synchronized
    def _enter_stream_send(self, conversation_key: str, stream_id: str) -> None:
        pair = (conversation_key, stream_id)
        self._active_http_streams[pair] = self._active_http_streams.get(pair, 0) + 1

    @_synchronized
    def _exit_stream_send(self, conversation_key: str, stream_id: str) -> None:
        pair = (conversation_key, stream_id)
        nxt = self._active_http_streams.get(pair, 0) - 1
        if nxt > 0:
            self._active_http_streams[pair] = nxt
        else:
            self._active_http_streams.pop(pair, None)

    @_synchronized
    def _is_stream_send_active(self, conversation_key: str, stream_id: str) -> bool:
        return self._active_http_streams.get((conversation_key, stream_id), 0) > 0

    def _ensure_json_entries_sequenced_locked(self, state: dict[str, Any]) -> None:
        entries = state.get("entries")
        if not isinstance(entries, list):
            return
        for idx, raw_entry in enumerate(entries):
            if isinstance(raw_entry, _JsonOutboxEntry) and raw_entry._local_entry_seq > 0:
                if raw_entry._local_entry_seq >= self._next_json_entry_seq:
                    self._next_json_entry_seq = raw_entry._local_entry_seq + 1
                continue
            wrapped = _JsonOutboxEntry(raw_entry)
            wrapped._local_entry_seq = self._next_json_entry_seq
            self._next_json_entry_seq += 1
            entries[idx] = wrapped

    def _current_entry_bound(self) -> int | None:
        stack = getattr(self._entry_bound_local, "stack", None)
        if not stack:
            return None
        return stack[-1]

    @contextmanager
    def _use_entry_bound(self, max_entry_seq: int | None) -> Iterator[None]:
        stack = getattr(self._entry_bound_local, "stack", None)
        if stack is None:
            stack = []
            self._entry_bound_local.stack = stack
        stack.append(max_entry_seq)
        try:
            yield
        finally:
            stack.pop()

    @_synchronized
    def prepare_batch(
        self,
        conversation_key: str,
        stream_id: str,
        *,
        max_events: int,
        max_bytes: int,
        expected_runtime_id: str | None = None,
        expected_generation: int | None = None,
        max_entry_seq: int | None = None,
    ) -> dict[str, Any] | None:
        self._ensure_writable()
        if max_events < 1 or max_bytes < 256:
            raise ValueError("Runtime batch bounds are invalid")
        eff_max_entry_seq = (
            max_entry_seq if max_entry_seq is not None else self._current_entry_bound()
        )
        retiring_limit: int | None = None
        live_binding: dict[str, Any] | None = None
        is_closing_binding = False
        if expected_runtime_id is not None or expected_generation is not None:
            live_binding = (
                self._bindings_cache.get(conversation_key)
                if self.backend == "sqlite"
                else self._state["bindings"].get(conversation_key)
            )
            if (
                not isinstance(live_binding, dict)
                or live_binding.get("quarantined") is True
                or live_binding.get("producer_epoch") != self.producer_epoch
                or (
                    expected_runtime_id is not None
                    and str(live_binding.get("runtime_id")) != expected_runtime_id
                )
                or (
                    expected_generation is not None
                    and int(live_binding.get("generation", -1)) != int(expected_generation)
                )
            ):
                raise _StaleBindingRetry("Runtime binding changed before batch preparation")
            is_closing_binding = (
                live_binding.get("terminal_retiring") is True
                or live_binding.get("terminal_batch_prepared") is True
            )
            if is_closing_binding and isinstance(
                live_binding.get("retiring_stream_counts"), dict
            ):
                allowed = int(live_binding["retiring_stream_counts"].get(stream_id, 0))
                if allowed <= 0:
                    return None
                retiring_limit = allowed
        effective_max_events = (
            min(int(max_events), retiring_limit) if retiring_limit is not None else int(max_events)
        )

        if self.backend == "sqlite":
            conn = self._conn
            if conn is None:
                raise RuntimeOutboxError("Runtime outbox SQLite connection is unavailable")
            conv_rows: list[sqlite3.Row] = []
            min_seq_by_stream: dict[str, int] = {}
            stream_has_terminal: dict[str, bool] = {}
            first_term_seq: int | None = None
            if isinstance(live_binding, dict):
                conv_rows = conn.execute(
                    """
                    SELECT entry_seq, stream_id, event_json, event_bytes
                    FROM outbox_entries
                    WHERE conversation_key = ?
                    ORDER BY entry_seq ASC
                    """,
                    (conversation_key,),
                ).fetchall()
                ret_caps = (
                    live_binding.get("retiring_stream_counts")
                    if is_closing_binding and isinstance(live_binding.get("retiring_stream_counts"), dict)
                    else None
                )
                seen_per_stream: dict[str, int] = {}
                for r in conv_rows:
                    r_seq = int(r["entry_seq"])
                    r_sk = str(r["stream_id"])
                    if r_sk not in min_seq_by_stream:
                        min_seq_by_stream[r_sk] = r_seq
                    ev_parsed = json.loads(str(r["event_json"]))
                    is_term_ev = _is_terminal_execution_event(ev_parsed)
                    if is_term_ev and first_term_seq is None:
                        first_term_seq = r_seq
                    seen_cnt = seen_per_stream.get(r_sk, 0) + 1
                    seen_per_stream[r_sk] = seen_cnt
                    within_gen = (
                        seen_cnt <= int(ret_caps.get(r_sk, 0))
                        if ret_caps is not None
                        else (first_term_seq is None or r_seq <= first_term_seq)
                    )
                    if within_gen and is_term_ev:
                        stream_has_terminal[r_sk] = True

            def _has_unresolved_sibling_sqlite() -> bool:
                if not isinstance(live_binding, dict):
                    return False
                my_min = min_seq_by_stream.get(stream_id, 0)
                if is_closing_binding:
                    ret_map = live_binding.get("retiring_stream_counts")
                    if not isinstance(ret_map, dict):
                        return False
                    for sk_raw, sv_raw in ret_map.items():
                        sk_o = str(sk_raw)
                        if (
                            sk_o != stream_id
                            and int(sv_raw) > 0
                            and sk_o in min_seq_by_stream
                            and (not stream_has_terminal.get(sk_o, False) or min_seq_by_stream[sk_o] < my_min)
                        ):
                            return True
                    return False
                inflight_prev = live_binding.get("inflight_stream_counts") or {}
                for sk_o, sk_min in min_seq_by_stream.items():
                    if sk_o == stream_id:
                        continue
                    older_or_prepared = (
                        (first_term_seq is not None and sk_min < first_term_seq)
                        or int(inflight_prev.get(sk_o, 0)) > 0
                    )
                    if older_or_prepared and (
                        not stream_has_terminal.get(sk_o, False) or sk_min < my_min
                    ):
                        return True
                return False

            assigned_rows = conn.execute(
                """
                SELECT entry_seq, event_json, assigned_seq
                FROM outbox_entries
                WHERE conversation_key = ?
                  AND stream_id = ?
                  AND assigned_epoch = ?
                  AND assigned_seq IS NOT NULL
                ORDER BY assigned_seq ASC, entry_seq ASC
                """,
                (conversation_key, stream_id, self.producer_epoch),
            ).fetchall()

            events: list[dict[str, Any]] = []
            assignments: list[tuple[str, int, int]] = []
            stream_pair = (conversation_key, stream_id)
            next_seq_sqlite: int | None = None
            if assigned_rows:
                selected_assigned = (
                    assigned_rows[:retiring_limit] if retiring_limit is not None else assigned_rows
                )
                if eff_max_entry_seq is not None and any(
                    int(row["entry_seq"]) > eff_max_entry_seq for row in selected_assigned
                ):
                    return None
                for row in selected_assigned:
                    ev = json.loads(str(row["event_json"]))
                    ev["seq"] = int(row["assigned_seq"])
                    events.append(ev)
                if not events:
                    return None
                if any(_is_terminal_execution_event(ev) for ev in events) and _has_unresolved_sibling_sqlite():
                    return None
            else:
                if isinstance(live_binding, dict) and not is_closing_binding:
                    candidate_rows = [
                        r
                        for r in conv_rows
                        if str(r["stream_id"]) == stream_id
                        and (first_term_seq is None or int(r["entry_seq"]) <= first_term_seq)
                        and (eff_max_entry_seq is None or int(r["entry_seq"]) <= eff_max_entry_seq)
                    ][:effective_max_events]
                elif eff_max_entry_seq is not None:
                    candidate_rows = conn.execute(
                        """
                        SELECT entry_seq, event_json, event_bytes
                        FROM outbox_entries
                        WHERE conversation_key = ? AND stream_id = ? AND entry_seq <= ?
                        ORDER BY entry_seq ASC
                        LIMIT ?
                        """,
                        (conversation_key, stream_id, int(eff_max_entry_seq), effective_max_events),
                    ).fetchall()
                else:
                    candidate_rows = conn.execute(
                        """
                        SELECT entry_seq, event_json, event_bytes
                        FROM outbox_entries
                        WHERE conversation_key = ? AND stream_id = ?
                        ORDER BY entry_seq ASC
                        LIMIT ?
                        """,
                        (conversation_key, stream_id, effective_max_events),
                    ).fetchall()
                if not candidate_rows:
                    return None
                next_seq = self._stream_next_seq.get(stream_pair)
                if next_seq is None:
                    stream_key = self._stream_key(conversation_key, stream_id)
                    stream_row = conn.execute(
                        "SELECT next_seq FROM outbox_streams WHERE stream_key = ?",
                        (stream_key,),
                    ).fetchone()
                    next_seq = int(stream_row["next_seq"]) if stream_row is not None else 1
                selected_bytes = 0
                unresolved_sib_sq = _has_unresolved_sibling_sqlite()
                for row in candidate_rows:
                    if len(events) >= effective_max_events:
                        break
                    ev_bytes = int(row["event_bytes"])
                    if events and selected_bytes + ev_bytes > max_bytes:
                        break
                    if not events and ev_bytes > max_bytes:
                        self._degrade_and_raise("server_batch_bound")
                    ev = json.loads(str(row["event_json"]))
                    if _is_terminal_execution_event(ev) and unresolved_sib_sq:
                        break
                    ev["seq"] = next_seq
                    events.append(ev)
                    assignments.append((self.producer_epoch, next_seq, int(row["entry_seq"])))
                    next_seq += 1
                    selected_bytes += ev_bytes
                if not events:
                    return None
                next_seq_sqlite = next_seq

            updated_sqlite_binding: dict[str, Any] | None = None
            if isinstance(live_binding, dict) and not is_closing_binding:
                actual_rows = conn.execute(
                    """
                    SELECT stream_id, COUNT(*) AS cnt
                    FROM outbox_entries
                    WHERE conversation_key = ?
                    GROUP BY stream_id
                    """,
                    (conversation_key,),
                ).fetchall()
                actual_map = {str(r["stream_id"]): int(r["cnt"]) for r in actual_rows}
                inflight = {
                    str(k): min(int(v), actual_map.get(str(k), 0))
                    for k, v in (live_binding.get("inflight_stream_counts") or {}).items()
                    if min(int(v), actual_map.get(str(k), 0)) > 0
                }
                inflight[stream_id] = max(inflight.get(stream_id, 0), len(events))
                cand_b = {**deepcopy(live_binding), "inflight_stream_counts": inflight}
                if any(_is_terminal_execution_event(ev) for ev in events):
                    cand_b["terminal_batch_prepared"] = True
                    cand_b["retiring_stream_counts"] = dict(inflight)
                if cand_b != live_binding:
                    b_text_new = _canonical_text(cand_b)
                    b_bytes_new = len(b_text_new.encode("utf-8"))
                    key_bytes = len(conversation_key.encode("utf-8")) + 4
                    prev_b_bytes = len(_canonical_bytes(live_binding)) + key_bytes
                    if self._logical_bytes + (b_bytes_new + key_bytes - prev_b_bytes) > self.bounds.max_disk_bytes:
                        self._degrade_transient_prep_and_raise()
                    updated_sqlite_binding = cand_b

            if assignments or updated_sqlite_binding is not None:
                with self._sqlite_tx() as tx_conn:
                    if assignments:
                        tx_conn.executemany(
                            """
                            UPDATE outbox_entries
                            SET assigned_epoch = ?, assigned_seq = ?
                            WHERE entry_seq = ?
                            """,
                            assignments,
                        )
                    if updated_sqlite_binding is not None:
                        ub_text = _canonical_text(updated_sqlite_binding)
                        ub_bytes = len(ub_text.encode("utf-8"))
                        tx_conn.execute(
                            """
                            INSERT INTO outbox_bindings(conversation_key, binding_json, byte_size)
                            VALUES(?, ?, ?)
                            ON CONFLICT(conversation_key) DO UPDATE SET
                                binding_json = excluded.binding_json,
                                byte_size = excluded.byte_size
                            """,
                            (conversation_key, ub_text, ub_bytes),
                        )
                if next_seq_sqlite is not None:
                    self._stream_next_seq[stream_pair] = next_seq_sqlite
                if updated_sqlite_binding is not None:
                    self._bindings_cache[conversation_key] = updated_sqlite_binding
                    self._recompute_sqlite_counters_locked(conn)

            first_seq = int(events[0]["seq"])
            last_seq = int(events[-1]["seq"])
            identity = "|".join(
                [self.producer_epoch, conversation_key, stream_id, *[str(ev["event_id"]) for ev in events]]
            )
            return {
                "batch_id": f"batch-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:48]}",
                "producer_epoch": self.producer_epoch,
                "stream_id": stream_id,
                "first_seq": first_seq,
                "last_seq": last_seq,
                "events": events,
            }

        self._ensure_json_entries_sequenced_locked(self._state)
        conv_entries_j = [
            entry for entry in self._state["entries"] if entry["conversation_key"] == conversation_key
        ]
        min_idx_by_stream_j: dict[str, int] = {}
        stream_has_term_j: dict[str, bool] = {}
        first_term_idx_j: int | None = None
        if isinstance(live_binding, dict):
            ret_caps_j = (
                live_binding.get("retiring_stream_counts")
                if is_closing_binding and isinstance(live_binding.get("retiring_stream_counts"), dict)
                else None
            )
            seen_per_j: dict[str, int] = {}
            for idx_j, e_j in enumerate(conv_entries_j):
                sk_j = str(e_j["stream_id"])
                if sk_j not in min_idx_by_stream_j:
                    min_idx_by_stream_j[sk_j] = idx_j
                is_term_j = _is_terminal_execution_event(e_j.get("event"))
                if is_term_j and first_term_idx_j is None:
                    first_term_idx_j = idx_j
                sc_j = seen_per_j.get(sk_j, 0) + 1
                seen_per_j[sk_j] = sc_j
                within_gen_j = (
                    sc_j <= int(ret_caps_j.get(sk_j, 0))
                    if ret_caps_j is not None
                    else (first_term_idx_j is None or idx_j <= first_term_idx_j)
                )
                if within_gen_j and is_term_j:
                    stream_has_term_j[sk_j] = True

        def _has_unresolved_sibling_json() -> bool:
            if not isinstance(live_binding, dict):
                return False
            my_min_j = min_idx_by_stream_j.get(stream_id, 0)
            if is_closing_binding:
                ret_map_j = live_binding.get("retiring_stream_counts")
                if not isinstance(ret_map_j, dict):
                    return False
                for sk_raw, sv_raw in ret_map_j.items():
                    sk_o = str(sk_raw)
                    if (
                        sk_o != stream_id
                        and int(sv_raw) > 0
                        and sk_o in min_idx_by_stream_j
                        and (not stream_has_term_j.get(sk_o, False) or min_idx_by_stream_j[sk_o] < my_min_j)
                    ):
                        return True
                return False
            inflight_prev_j = live_binding.get("inflight_stream_counts") or {}
            for sk_o, sk_min in min_idx_by_stream_j.items():
                if sk_o == stream_id:
                    continue
                older_or_prep_j = (
                    (first_term_idx_j is not None and sk_min < first_term_idx_j)
                    or int(inflight_prev_j.get(sk_o, 0)) > 0
                )
                if older_or_prep_j and (
                    not stream_has_term_j.get(sk_o, False) or sk_min < my_min_j
                ):
                    return True
            return False

        matching = [entry for entry in conv_entries_j if entry["stream_id"] == stream_id]
        if not matching:
            return None
        assigned = [
            entry
            for entry in matching
            if isinstance(entry.get("assignment"), dict)
            and entry["assignment"].get("producer_epoch") == self.producer_epoch
        ]
        candidate_json: dict[str, Any] | None = None
        stream_key_json: str | None = None
        if assigned:
            assigned.sort(key=lambda entry: int(entry["assignment"]["seq"]))
            if retiring_limit is not None:
                assigned = assigned[:retiring_limit]
            if eff_max_entry_seq is not None and any(
                _json_entry_seq(entry) > eff_max_entry_seq for entry in assigned
            ):
                return None
        else:
            candidate_json = deepcopy(self._state)
            cand_conv_entries = [
                entry
                for entry in candidate_json["entries"]
                if entry["conversation_key"] == conversation_key
            ]
            if isinstance(live_binding, dict) and not is_closing_binding:
                candidate_matching = [
                    entry
                    for idx_c, entry in enumerate(cand_conv_entries)
                    if entry["stream_id"] == stream_id
                    and (first_term_idx_j is None or idx_c <= first_term_idx_j)
                    and (eff_max_entry_seq is None or _json_entry_seq(entry) <= eff_max_entry_seq)
                ]
            else:
                candidate_matching = [
                    entry
                    for entry in cand_conv_entries
                    if entry["stream_id"] == stream_id
                    and (eff_max_entry_seq is None or _json_entry_seq(entry) <= eff_max_entry_seq)
                ]
            if not candidate_matching:
                return None
            stream_key_json = self._stream_key(conversation_key, stream_id)
            next_seq = int(candidate_json["streams"].get(stream_key_json, 1))
            selected: list[dict[str, Any]] = []
            selected_bytes = 0
            unresolved_sib_j = _has_unresolved_sibling_json()
            for entry in candidate_matching:
                if len(selected) >= effective_max_events:
                    break
                event_bytes = len(_canonical_bytes(entry["event"]))
                if selected and selected_bytes + event_bytes > max_bytes:
                    break
                if not selected and event_bytes > max_bytes:
                    self._degrade_and_raise("server_batch_bound")
                if _is_terminal_execution_event(entry["event"]) and unresolved_sib_j:
                    break
                entry["assignment"] = {
                    "producer_epoch": self.producer_epoch,
                    "seq": next_seq,
                }
                next_seq += 1
                selected_bytes += event_bytes
                selected.append(entry)
            if not selected:
                return None
            candidate_json["streams"][stream_key_json] = next_seq
            assigned = selected
            if retiring_limit is not None:
                assigned = assigned[:retiring_limit]
        if not assigned:
            return None
        if (
            any(_is_terminal_execution_event(e.get("event")) for e in assigned)
            and _has_unresolved_sibling_json()
        ):
            return None

        if isinstance(live_binding, dict) and not is_closing_binding:
            base_state_for_counts = candidate_json if candidate_json is not None else self._state
            actual_j_map: dict[str, int] = {}
            for entry in base_state_for_counts["entries"]:
                if entry.get("conversation_key") == conversation_key:
                    sk_j = str(entry.get("stream_id") or "")
                    actual_j_map[sk_j] = actual_j_map.get(sk_j, 0) + 1
            inflight_j = {
                str(k): min(int(v), actual_j_map.get(str(k), 0))
                for k, v in (live_binding.get("inflight_stream_counts") or {}).items()
                if min(int(v), actual_j_map.get(str(k), 0)) > 0
            }
            inflight_j[stream_id] = max(inflight_j.get(stream_id, 0), len(assigned))
            cand_jb = {**deepcopy(live_binding), "inflight_stream_counts": inflight_j}
            if any(_is_terminal_execution_event(e.get("event")) for e in assigned):
                cand_jb["terminal_batch_prepared"] = True
                cand_jb["retiring_stream_counts"] = dict(inflight_j)
            if cand_jb != live_binding:
                if candidate_json is None:
                    candidate_json = deepcopy(self._state)
                candidate_json["bindings"][conversation_key] = cand_jb
                if isinstance(candidate_json.get("archived_quarantine_keys_ring"), list):
                    while (
                        candidate_json["archived_quarantine_keys_ring"]
                        and len(_canonical_bytes(candidate_json)) > self.bounds.max_disk_bytes
                    ):
                        candidate_json["archived_quarantine_keys_ring"] = candidate_json[
                            "archived_quarantine_keys_ring"
                        ][1:]

        if candidate_json is not None:
            if len(_canonical_bytes(candidate_json)) > self.bounds.max_disk_bytes:
                self._degrade_transient_prep_and_raise()
            self._persist_candidate(candidate_json)
            if isinstance(candidate_json.get("archived_quarantine_keys_ring"), list):
                self._archived_quarantine_keys_ring = list(
                    candidate_json["archived_quarantine_keys_ring"]
                )
            if stream_key_json is not None:
                self._json_stream_owners[stream_key_json] = conversation_key
        events = []
        for entry in assigned:
            event = deepcopy(entry["event"])
            event["seq"] = int(entry["assignment"]["seq"])
            events.append(event)
        first_seq = int(events[0]["seq"])
        last_seq = int(events[-1]["seq"])
        identity = "|".join(
            [self.producer_epoch, conversation_key, stream_id, *[str(event["event_id"]) for event in events]]
        )
        return {
            "batch_id": f"batch-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:48]}",
            "producer_epoch": self.producer_epoch,
            "stream_id": stream_id,
            "first_seq": first_seq,
            "last_seq": last_seq,
            "events": events,
        }

    @_synchronized
    def acknowledge(
        self,
        conversation_key: str,
        stream_id: str,
        producer_epoch: str,
        *,
        acked_through: int,
        retire_generation: bool = False,
        expected_runtime_id: str | None = None,
        expected_generation: int | None = None,
        acked_canonical_by_seq: dict[int, str] | None = None,
        _deleted_out: list[int] | None = None,
    ) -> bool:
        self._ensure_writable()
        if producer_epoch != self.producer_epoch or acked_through < 0:
            return False

        normalized_ack_map: dict[int, str] | None = None
        if acked_canonical_by_seq is not None:
            normalized_ack_map = {
                int(seq): _normalize_canonical_event_text(str(canon))
                for seq, canon in acked_canonical_by_seq.items()
                if int(seq) <= int(acked_through)
            }
            if not normalized_ack_map:
                return False

        if self.backend == "sqlite":
            existing_binding = self._bindings_cache.get(conversation_key)
            if expected_runtime_id is not None or expected_generation is not None:
                if not isinstance(existing_binding, dict) or existing_binding.get("quarantined") is True:
                    return False
                if (
                    expected_runtime_id is not None
                    and str(existing_binding.get("runtime_id")) != expected_runtime_id
                ):
                    return False
                if (
                    expected_generation is not None
                    and int(existing_binding.get("generation", -1)) != int(expected_generation)
                ):
                    return False

            already_retiring = (
                isinstance(existing_binding, dict)
                and existing_binding.get("terminal_retiring") is True
            )
            retired_completely = False
            staged_binding: dict[str, Any] | None = None
            deleted_count = 0

            with self._sqlite_tx() as conn:
                if normalized_ack_map is not None:
                    cand_rows = conn.execute(
                        """
                        SELECT entry_seq, assigned_seq, event_json
                        FROM outbox_entries
                        WHERE conversation_key = ?
                          AND stream_id = ?
                          AND assigned_epoch = ?
                          AND assigned_seq IS NOT NULL
                          AND assigned_seq <= ?
                        ORDER BY assigned_seq ASC, entry_seq ASC
                        """,
                        (conversation_key, stream_id, producer_epoch, int(acked_through)),
                    ).fetchall()
                    if not cand_rows:
                        return False
                    cand_seqs: set[int] = set()
                    matched_entry_seqs: list[int] = []
                    matched_events: list[dict[str, Any]] = []
                    for r in cand_rows:
                        seq_val = int(r["assigned_seq"])
                        if seq_val in cand_seqs or seq_val not in normalized_ack_map:
                            return False
                        stored_ev = json.loads(str(r["event_json"]))
                        if not isinstance(stored_ev, dict):
                            return False
                        if _canonical_event_without_seq(stored_ev) != normalized_ack_map[seq_val]:
                            return False
                        cand_seqs.add(seq_val)
                        matched_entry_seqs.append(int(r["entry_seq"]))
                        matched_events.append(stored_ev)
                    min_cand_seq = min(cand_seqs)
                    if any(seq >= min_cand_seq and seq not in cand_seqs for seq in normalized_ack_map):
                        return False
                    placeholders = ",".join("?" for _ in matched_entry_seqs)
                    conn.execute(
                        f"DELETE FROM outbox_entries WHERE entry_seq IN ({placeholders})",
                        matched_entry_seqs,
                    )
                    deleted_count = len(matched_entry_seqs)
                    matched_has_terminal = any(
                        _is_terminal_execution_event(ev) for ev in matched_events
                    )
                    effective_retire = already_retiring or (
                        bool(retire_generation) and matched_has_terminal
                    )
                else:
                    cur = conn.execute(
                        """
                        DELETE FROM outbox_entries
                        WHERE conversation_key = ?
                          AND stream_id = ?
                          AND assigned_epoch = ?
                          AND assigned_seq IS NOT NULL
                          AND assigned_seq <= ?
                        """,
                        (conversation_key, stream_id, producer_epoch, int(acked_through)),
                    )
                    deleted_count = max(0, int(cur.rowcount or 0))
                    effective_retire = already_retiring or bool(retire_generation)

                stream_cnt_rows = (
                    conn.execute(
                        """
                        SELECT stream_id,
                               COUNT(*) AS total_cnt,
                               SUM(
                                   CASE
                                       WHEN assigned_epoch = ? AND assigned_seq IS NOT NULL THEN 1
                                       ELSE 0
                                   END
                               ) AS assigned_cnt
                        FROM outbox_entries
                        WHERE conversation_key = ?
                        GROUP BY stream_id
                        """,
                        (producer_epoch, conversation_key),
                    ).fetchall()
                    if effective_retire or isinstance(existing_binding, dict)
                    else []
                )
                actual_by_stream = {
                    str(r["stream_id"]): int(r["total_cnt"]) for r in stream_cnt_rows
                }

                if effective_retire:
                    if isinstance(existing_binding, dict) and isinstance(
                        existing_binding.get("retiring_stream_counts"), dict
                    ):
                        next_retiring_counts: dict[str, int] = {}
                        for sk, sv in existing_binding["retiring_stream_counts"].items():
                            sk_str = str(sk)
                            rem_val = int(sv) - (deleted_count if sk_str == stream_id else 0)
                            rem_val = min(rem_val, actual_by_stream.get(sk_str, 0))
                            if rem_val > 0:
                                next_retiring_counts[sk_str] = rem_val
                    elif already_retiring:
                        next_retiring_counts = {
                            sk: cnt for sk, cnt in actual_by_stream.items() if cnt > 0
                        }
                    else:
                        next_retiring_counts = {}
                        for r in stream_cnt_rows:
                            sk_str = str(r["stream_id"])
                            cnt_val = (
                                int(r["assigned_cnt"] or 0)
                                if sk_str == stream_id
                                else int(r["total_cnt"] or 0)
                            )
                            if cnt_val > 0:
                                next_retiring_counts[sk_str] = cnt_val

                    if not next_retiring_counts:
                        conn.execute(
                            "DELETE FROM outbox_bindings WHERE conversation_key = ?",
                            (conversation_key,),
                        )
                        conn.execute(
                            "DELETE FROM outbox_streams WHERE conversation_key = ?",
                            (conversation_key,),
                        )
                        conn.execute(
                            """
                            UPDATE outbox_entries
                            SET assigned_epoch = NULL, assigned_seq = NULL
                            WHERE conversation_key = ?
                            """,
                            (conversation_key,),
                        )
                        retired_completely = True
                    elif isinstance(existing_binding, dict):
                        staged_candidate = {
                            **deepcopy(existing_binding),
                            "terminal_retiring": True,
                            "retiring_stream_counts": next_retiring_counts,
                            "inflight_stream_counts": dict(next_retiring_counts),
                        }
                        if staged_candidate != existing_binding:
                            b_text = _canonical_text(staged_candidate)
                            b_bytes = len(b_text.encode("utf-8"))
                            conn.execute(
                                """
                                INSERT INTO outbox_bindings(conversation_key, binding_json, byte_size)
                                VALUES(?, ?, ?)
                                ON CONFLICT(conversation_key) DO UPDATE SET
                                    binding_json = excluded.binding_json,
                                    byte_size = excluded.byte_size
                                """,
                                (conversation_key, b_text, b_bytes),
                            )
                            staged_binding = staged_candidate
                elif deleted_count > 0 and isinstance(existing_binding, dict):
                    cand_inf = deepcopy(existing_binding)
                    if isinstance(existing_binding.get("inflight_stream_counts"), dict):
                        next_inflight: dict[str, int] = {}
                        for sk, sv in existing_binding["inflight_stream_counts"].items():
                            sk_str = str(sk)
                            rem_val = int(sv) - (deleted_count if sk_str == stream_id else 0)
                            rem_val = min(rem_val, actual_by_stream.get(sk_str, 0))
                            if rem_val > 0:
                                next_inflight[sk_str] = rem_val
                        if next_inflight:
                            cand_inf["inflight_stream_counts"] = next_inflight
                        else:
                            cand_inf.pop("inflight_stream_counts", None)
                    if isinstance(existing_binding.get("retiring_stream_counts"), dict):
                        next_ret_sub: dict[str, int] = {}
                        for sk, sv in existing_binding["retiring_stream_counts"].items():
                            sk_str = str(sk)
                            rem_val = int(sv) - (deleted_count if sk_str == stream_id else 0)
                            rem_val = min(rem_val, actual_by_stream.get(sk_str, 0))
                            if rem_val > 0:
                                next_ret_sub[sk_str] = rem_val
                        cand_inf["retiring_stream_counts"] = next_ret_sub
                    if cand_inf != existing_binding:
                        b_text = _canonical_text(cand_inf)
                        b_bytes = len(b_text.encode("utf-8"))
                        conn.execute(
                            """
                            INSERT INTO outbox_bindings(conversation_key, binding_json, byte_size)
                            VALUES(?, ?, ?)
                            ON CONFLICT(conversation_key) DO UPDATE SET
                                binding_json = excluded.binding_json,
                                byte_size = excluded.byte_size
                            """,
                            (conversation_key, b_text, b_bytes),
                        )
                        staged_binding = cand_inf

                heal_bound_sqlite = False
                if (
                    (deleted_count > 0 or retired_completely)
                    and self._transient_prep_disk_bound
                    and self._degraded_reason == "disk_bound"
                ):
                    any_q = any(
                        (other_k != conversation_key or not retired_completely)
                        and isinstance(b_val, dict)
                        and b_val.get("quarantined") is True
                        for other_k, b_val in self._bindings_cache.items()
                    )
                    if not any_q:
                        self._upsert_sqlite_meta_key_locked(
                            conn, "degraded_reason", self._sticky_degraded_reason
                        )
                        heal_bound_sqlite = True

            if retired_completely:
                self._bindings_cache.pop(conversation_key, None)
                for pair in [pair for pair in self._stream_next_seq if pair[0] == conversation_key]:
                    del self._stream_next_seq[pair]
            elif staged_binding is not None:
                self._bindings_cache[conversation_key] = staged_binding
            if heal_bound_sqlite:
                self._degraded_reason = self._sticky_degraded_reason
                self._transient_prep_disk_bound = False
            if self._conn is not None:
                self._recompute_sqlite_counters_locked(self._conn)
            if _deleted_out is not None:
                _deleted_out.append(deleted_count)
            return True

        existing_binding = self._state["bindings"].get(conversation_key)
        if expected_runtime_id is not None or expected_generation is not None:
            if not isinstance(existing_binding, dict) or existing_binding.get("quarantined") is True:
                return False
            if (
                expected_runtime_id is not None
                and str(existing_binding.get("runtime_id")) != expected_runtime_id
            ):
                return False
            if (
                expected_generation is not None
                and int(existing_binding.get("generation", -1)) != int(expected_generation)
            ):
                return False

        current_skey = self._stream_key(conversation_key, stream_id)
        already_retiring = (
            isinstance(existing_binding, dict)
            and existing_binding.get("terminal_retiring") is True
        )
        known_skeys: set[str] = {current_skey}
        for entry in self._state["entries"]:
            if entry.get("conversation_key") == conversation_key and entry.get("stream_id"):
                known_skeys.add(self._stream_key(conversation_key, str(entry["stream_id"])))
        for skey, owner in self._json_stream_owners.items():
            if owner == conversation_key:
                known_skeys.add(skey)

        candidate = deepcopy(self._state)
        kept_entries: list[dict[str, Any]] = []
        target_entries: list[dict[str, Any]] = []
        for entry in candidate["entries"]:
            is_target_stream = (
                entry["conversation_key"] == conversation_key
                and entry["stream_id"] == stream_id
                and isinstance(entry.get("assignment"), dict)
                and entry["assignment"].get("producer_epoch") == producer_epoch
                and int(entry["assignment"].get("seq", 0)) <= acked_through
            )
            if is_target_stream:
                target_entries.append(entry)
            else:
                kept_entries.append(entry)

        if normalized_ack_map is not None:
            if not target_entries:
                return False
            seen_seqs: set[int] = set()
            for entry in target_entries:
                seq_val = int(entry["assignment"]["seq"])
                if seq_val in seen_seqs or seq_val not in normalized_ack_map:
                    return False
                ev_obj = entry.get("event")
                if not isinstance(ev_obj, dict):
                    return False
                if _canonical_event_without_seq(ev_obj) != normalized_ack_map[seq_val]:
                    return False
                seen_seqs.add(seq_val)
            min_seen_seq = min(seen_seqs)
            if any(seq >= min_seen_seq and seq not in seen_seqs for seq in normalized_ack_map):
                return False
            matched_has_terminal = any(
                _is_terminal_execution_event(entry.get("event")) for entry in target_entries
            )
            effective_retire = already_retiring or (
                bool(retire_generation) and matched_has_terminal
            )
        else:
            effective_retire = already_retiring or bool(retire_generation)

        deleted_count_json = len(target_entries)
        candidate["entries"] = kept_entries
        retired_json = False
        rem_for_conv = [
            entry
            for entry in candidate["entries"]
            if entry.get("conversation_key") == conversation_key
        ]
        actual_json_by_stream: dict[str, int] = {}
        assigned_json_by_stream: dict[str, int] = {}
        for entry in rem_for_conv:
            sk_str = str(entry.get("stream_id") or "")
            actual_json_by_stream[sk_str] = actual_json_by_stream.get(sk_str, 0) + 1
            if (
                isinstance(entry.get("assignment"), dict)
                and entry["assignment"].get("producer_epoch") == producer_epoch
            ):
                assigned_json_by_stream[sk_str] = assigned_json_by_stream.get(sk_str, 0) + 1

        if effective_retire:
            if isinstance(existing_binding, dict) and isinstance(
                existing_binding.get("retiring_stream_counts"), dict
            ):
                next_json_counts: dict[str, int] = {}
                for sk, sv in existing_binding["retiring_stream_counts"].items():
                    sk_str = str(sk)
                    rem_val = int(sv) - (deleted_count_json if sk_str == stream_id else 0)
                    rem_val = min(rem_val, actual_json_by_stream.get(sk_str, 0))
                    if rem_val > 0:
                        next_json_counts[sk_str] = rem_val
            elif already_retiring:
                next_json_counts = {
                    sk: cnt for sk, cnt in actual_json_by_stream.items() if cnt > 0
                }
            else:
                next_json_counts = {}
                for sk_str, total_cnt in actual_json_by_stream.items():
                    cnt_val = (
                        assigned_json_by_stream.get(sk_str, 0)
                        if sk_str == stream_id
                        else total_cnt
                    )
                    if cnt_val > 0:
                        next_json_counts[sk_str] = cnt_val

            if not next_json_counts:
                candidate["bindings"].pop(conversation_key, None)
                for skey in known_skeys:
                    candidate["streams"].pop(skey, None)
                for entry in rem_for_conv:
                    entry["assignment"] = None
                retired_json = True
            elif isinstance(candidate["bindings"].get(conversation_key), dict):
                candidate["bindings"][conversation_key]["terminal_retiring"] = True
                candidate["bindings"][conversation_key]["retiring_stream_counts"] = next_json_counts
                candidate["bindings"][conversation_key]["inflight_stream_counts"] = dict(next_json_counts)
        elif deleted_count_json > 0 and isinstance(
            candidate["bindings"].get(conversation_key), dict
        ):
            cur_jb_ack = candidate["bindings"][conversation_key]
            if isinstance(cur_jb_ack.get("inflight_stream_counts"), dict):
                next_j_inf: dict[str, int] = {}
                for sk, sv in cur_jb_ack["inflight_stream_counts"].items():
                    sk_str = str(sk)
                    rem_val = int(sv) - (deleted_count_json if sk_str == stream_id else 0)
                    rem_val = min(rem_val, actual_json_by_stream.get(sk_str, 0))
                    if rem_val > 0:
                        next_j_inf[sk_str] = rem_val
                if next_j_inf:
                    cur_jb_ack["inflight_stream_counts"] = next_j_inf
                else:
                    cur_jb_ack.pop("inflight_stream_counts", None)
            if isinstance(cur_jb_ack.get("retiring_stream_counts"), dict):
                next_j_ret: dict[str, int] = {}
                for sk, sv in cur_jb_ack["retiring_stream_counts"].items():
                    sk_str = str(sk)
                    rem_val = int(sv) - (deleted_count_json if sk_str == stream_id else 0)
                    rem_val = min(rem_val, actual_json_by_stream.get(sk_str, 0))
                    if rem_val > 0:
                        next_j_ret[sk_str] = rem_val
                cur_jb_ack["retiring_stream_counts"] = next_j_ret

        heal_bound_json = False
        if (
            (deleted_count_json > 0 or retired_json)
            and self._transient_prep_disk_bound
            and self._degraded_reason == "disk_bound"
        ):
            any_qj = any(
                isinstance(b_val, dict) and b_val.get("quarantined") is True
                for b_val in candidate["bindings"].values()
            )
            if not any_qj:
                candidate["degraded_reason"] = self._sticky_degraded_reason
                heal_bound_json = True
        if self._sticky_degraded_reason is not None:
            if candidate.get("degraded_reason") is None:
                candidate["degraded_reason"] = self._sticky_degraded_reason
            candidate["sticky_degraded_reason"] = self._sticky_degraded_reason
            if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
                candidate.pop("sticky_degraded_reason", None)

        self._persist_candidate(candidate)
        if heal_bound_json:
            self._degraded_reason = self._sticky_degraded_reason
            self._transient_prep_disk_bound = False
        if retired_json:
            for skey in known_skeys:
                self._json_stream_owners.pop(skey, None)
        elif current_skey in self._state["streams"]:
            self._json_stream_owners[current_skey] = conversation_key
        if _deleted_out is not None:
            _deleted_out.append(deleted_count_json)
        return True

    @_synchronized
    def pending_streams(self) -> list[tuple[str, str]]:
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None or self._entry_count == 0:
                return []
            rows = conn.execute(
                """
                SELECT conversation_key, stream_id
                FROM outbox_entries
                GROUP BY conversation_key, stream_id
                ORDER BY conversation_key ASC, MIN(entry_seq) ASC, stream_id ASC
                """
            ).fetchall()
            return [(str(row["conversation_key"]), str(row["stream_id"])) for row in rows]
        first_seen: dict[tuple[str, str], int] = {}
        for idx, entry in enumerate(self._state["entries"]):
            pair = (str(entry["conversation_key"]), str(entry["stream_id"]))
            if pair not in first_seen:
                first_seen[pair] = idx
        return sorted(first_seen, key=lambda pair: (pair[0], first_seen[pair], pair[1]))

    @_synchronized
    def pending_counts_by_stream(self) -> dict[tuple[str, str], int]:
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None or self._entry_count == 0:
                return {}
            rows = conn.execute(
                """
                SELECT conversation_key, stream_id, COUNT(*) AS cnt
                FROM outbox_entries
                GROUP BY conversation_key, stream_id
                """
            ).fetchall()
            return {
                (str(row["conversation_key"]), str(row["stream_id"])): int(row["cnt"])
                for row in rows
                if int(row["cnt"]) > 0
            }
        counts: dict[tuple[str, str], int] = {}
        for entry in self._state["entries"]:
            pair = (str(entry["conversation_key"]), str(entry["stream_id"]))
            counts[pair] = counts.get(pair, 0) + 1
        return counts

    @_synchronized
    def snapshot_pending_tick(
        self,
    ) -> tuple[list[RuntimeConversationIdentity], int]:
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None or self._entry_count == 0:
                return [], 0
            row = conn.execute(
                "SELECT COALESCE(MAX(entry_seq), 0) AS max_seq FROM outbox_entries"
            ).fetchone()
            max_seq = int(row["max_seq"]) if row is not None else 0
            return self.pending_identities(), max_seq
        self._ensure_json_entries_sequenced_locked(self._state)
        if not self._state["entries"]:
            return [], 0
        max_seq = max(_json_entry_seq(entry) for entry in self._state["entries"])
        return self.pending_identities(), max_seq

    def _eligible_streams_for_tick_locked(
        self,
        conversation_key: str,
        *,
        max_entry_seq: int,
    ) -> list[str]:
        if max_entry_seq <= 0:
            return []
        live_binding = (
            self._bindings_cache.get(conversation_key)
            if self.backend == "sqlite"
            else self._state["bindings"].get(conversation_key)
        )
        ret_counts: dict[str, Any] | None = None
        if (
            isinstance(live_binding, dict)
            and live_binding.get("quarantined") is not True
            and live_binding.get("producer_epoch") == self.producer_epoch
            and (
                live_binding.get("terminal_retiring") is True
                or live_binding.get("terminal_batch_prepared") is True
            )
            and isinstance(live_binding.get("retiring_stream_counts"), dict)
        ):
            ret_counts = live_binding["retiring_stream_counts"]

        if self.backend == "sqlite":
            conn = self._conn
            if conn is None or self._entry_count == 0:
                return []
            rows = conn.execute(
                """
                SELECT entry_seq, stream_id, assigned_epoch, assigned_seq
                FROM outbox_entries
                WHERE conversation_key = ?
                ORDER BY entry_seq ASC
                """,
                (conversation_key,),
            ).fetchall()
            if not rows:
                return []
            first_seq_by_s: dict[str, int] = {}
            has_eligible_by_s: dict[str, bool] = {}
            assigned_by_s: dict[str, list[tuple[int, int]]] = {}
            for r in rows:
                sid = str(r["stream_id"])
                eseq = int(r["entry_seq"])
                if sid not in first_seq_by_s:
                    first_seq_by_s[sid] = eseq
                if eseq <= max_entry_seq:
                    has_eligible_by_s[sid] = True
                if r["assigned_epoch"] == self.producer_epoch and r["assigned_seq"] is not None:
                    assigned_by_s.setdefault(sid, []).append((int(r["assigned_seq"]), eseq))
            eligible_sids: list[str] = []
            for sid in sorted(first_seq_by_s, key=lambda s: (first_seq_by_s[s], s)):
                if not has_eligible_by_s.get(sid, False):
                    continue
                assigned_list = sorted(assigned_by_s.get(sid, []))
                if ret_counts is not None:
                    allowed = int(ret_counts.get(sid, 0))
                    if allowed > 0:
                        assigned_list = assigned_list[:allowed]
                if assigned_list and any(eseq > max_entry_seq for _aseq, eseq in assigned_list):
                    continue
                eligible_sids.append(sid)
            return eligible_sids

        self._ensure_json_entries_sequenced_locked(self._state)
        first_idx_by_s: dict[str, int] = {}
        has_eligible_j: dict[str, bool] = {}
        assigned_by_j: dict[str, list[tuple[int, int]]] = {}
        for idx, entry in enumerate(self._state["entries"]):
            if entry.get("conversation_key") != conversation_key:
                continue
            sid = str(entry["stream_id"])
            eseq = _json_entry_seq(entry)
            if sid not in first_idx_by_s:
                first_idx_by_s[sid] = idx
            if eseq <= max_entry_seq:
                has_eligible_j[sid] = True
            asg = entry.get("assignment")
            if isinstance(asg, dict) and asg.get("producer_epoch") == self.producer_epoch:
                assigned_by_j.setdefault(sid, []).append((int(asg["seq"]), eseq))
        eligible_j_sids: list[str] = []
        for sid in sorted(first_idx_by_s, key=lambda s: (first_idx_by_s[s], s)):
            if not has_eligible_j.get(sid, False):
                continue
            assigned_list_j = sorted(assigned_by_j.get(sid, []))
            if ret_counts is not None:
                allowed = int(ret_counts.get(sid, 0))
                if allowed > 0:
                    assigned_list_j = assigned_list_j[:allowed]
            if assigned_list_j and any(eseq > max_entry_seq for _aseq, eseq in assigned_list_j):
                continue
            eligible_j_sids.append(sid)
        return eligible_j_sids

    @_synchronized
    def eligible_streams_for_tick(
        self,
        conversation_key: str,
        *,
        max_entry_seq: int,
    ) -> list[str]:
        return self._eligible_streams_for_tick_locked(
            conversation_key,
            max_entry_seq=max_entry_seq,
        )

    @_synchronized
    def snapshot_open_decision(
        self,
        conversation_key: str,
        *,
        max_entry_seq: int | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        eff_bound = max_entry_seq if max_entry_seq is not None else self._current_entry_bound()
        raw_binding = (
            self._bindings_cache.get(conversation_key)
            if self.backend == "sqlite"
            else self._state["bindings"].get(conversation_key)
        )
        binding_copy = deepcopy(raw_binding) if isinstance(raw_binding, dict) else None
        if eff_bound is not None:
            has_eligible = bool(
                self._eligible_streams_for_tick_locked(
                    conversation_key,
                    max_entry_seq=eff_bound,
                )
            )
        else:
            has_eligible = self._count_entries_for_key_locked(conversation_key) > 0
        return binding_copy, has_eligible

    @_synchronized
    def _verify_open_dispatch_coherent(
        self,
        conversation_key: str,
        *,
        expected_previous: dict[str, Any] | None,
        max_entry_seq: int | None = None,
    ) -> bool:
        raw_binding = (
            self._bindings_cache.get(conversation_key)
            if self.backend == "sqlite"
            else self._state["bindings"].get(conversation_key)
        )
        if raw_binding != expected_previous:
            return False
        eff_bound = max_entry_seq if max_entry_seq is not None else self._current_entry_bound()
        if eff_bound is not None:
            return bool(
                self._eligible_streams_for_tick_locked(
                    conversation_key,
                    max_entry_seq=eff_bound,
                )
            )
        return self._count_entries_for_key_locked(conversation_key) > 0

    def _has_unsettled_terminal_state_locked(self, conversation_key: str) -> bool:
        raw_binding = (
            self._bindings_cache.get(conversation_key)
            if self.backend == "sqlite"
            else self._state["bindings"].get(conversation_key)
        )
        if isinstance(raw_binding, dict) and (
            raw_binding.get("terminal_retiring") is True
            or raw_binding.get("terminal_batch_prepared") is True
        ):
            return True
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None or self._entry_count == 0:
                return False
            rows = conn.execute(
                "SELECT event_json FROM outbox_entries WHERE conversation_key = ?",
                (conversation_key,),
            ).fetchall()
            for r in rows:
                try:
                    ev = json.loads(str(r["event_json"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if _is_terminal_execution_event(ev):
                    return True
            return False
        for entry in self._state["entries"]:
            if entry.get("conversation_key") == conversation_key and _is_terminal_execution_event(
                entry.get("event")
            ):
                return True
        return False

    @_synchronized
    def has_unsettled_terminal_state(self, conversation_key: str) -> bool:
        return self._has_unsettled_terminal_state_locked(conversation_key)

    @_synchronized
    def set_runtime_binding(self, conversation_key: str, binding: dict[str, Any]) -> None:
        self._ensure_writable()
        required = {"runtime_id", "generation", "lease_token", "provider_runtime_ref"}
        if not required.issubset(binding):
            raise ValueError("Runtime binding is incomplete")
        binding_copy = deepcopy(binding)

        if self.backend == "sqlite":
            if self._bindings_cache.get(conversation_key) == binding_copy:
                return
            b_text = _canonical_text(binding_copy)
            b_bytes = len(b_text.encode("utf-8"))
            key_bytes = len(conversation_key.encode("utf-8")) + 4
            prev = self._bindings_cache.get(conversation_key)
            prev_bytes = (len(_canonical_bytes(prev)) + key_bytes) if prev is not None else 0
            delta = (b_bytes + key_bytes) - prev_bytes
            if self._logical_bytes + delta > self.bounds.max_disk_bytes:
                self._degrade_transient_prep_and_raise()
            with self._sqlite_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO outbox_bindings(conversation_key, binding_json, byte_size)
                    VALUES(?, ?, ?)
                    ON CONFLICT(conversation_key) DO UPDATE SET
                        binding_json = excluded.binding_json,
                        byte_size = excluded.byte_size
                    """,
                    (conversation_key, b_text, b_bytes),
                )
            self._bindings_cache[conversation_key] = binding_copy
            self._logical_bytes += delta
            return

        candidate = deepcopy(self._state)
        candidate["bindings"][conversation_key] = binding_copy
        if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
            self._degrade_transient_prep_and_raise()
        self._persist_candidate(candidate)

    @_synchronized
    def compare_and_set_runtime_binding(
        self,
        conversation_key: str,
        binding: dict[str, Any],
        *,
        expected_previous: dict[str, Any] | None,
        carry_terminal_retiring_on_reattach: bool = False,
    ) -> dict[str, Any] | None:
        self._ensure_writable()
        required = {"runtime_id", "generation", "lease_token", "provider_runtime_ref"}
        if not required.issubset(binding):
            raise ValueError("Runtime binding is incomplete")
        live = (
            self._bindings_cache.get(conversation_key)
            if self.backend == "sqlite"
            else self._state["bindings"].get(conversation_key)
        )
        if expected_previous is None:
            if live is not None:
                return None
        else:
            if (
                not isinstance(live, dict)
                or live.get("quarantined") is True
                or live.get("runtime_id") != expected_previous.get("runtime_id")
                or live.get("generation") != expected_previous.get("generation")
            ):
                return None
        binding_copy = deepcopy(binding)
        if binding_copy.get("quarantined") is True and "quarantined_entry_count" not in binding_copy:
            binding_copy["quarantined_entry_count"] = self._count_entries_for_key_locked(
                conversation_key
            )
        if carry_terminal_retiring_on_reattach and isinstance(live, dict):
            if live.get("terminal_retiring") is True:
                binding_copy["terminal_retiring"] = True
            if live.get("terminal_batch_prepared") is True:
                binding_copy["terminal_batch_prepared"] = True
            if isinstance(live.get("retiring_stream_counts"), dict):
                binding_copy["retiring_stream_counts"] = deepcopy(live["retiring_stream_counts"])
            if isinstance(live.get("inflight_stream_counts"), dict):
                binding_copy["inflight_stream_counts"] = deepcopy(live["inflight_stream_counts"])
        self.set_runtime_binding(conversation_key, binding_copy)
        return deepcopy(binding_copy)

    @_synchronized
    def pending_count_for_conversation(self, conversation_key: str) -> int:
        return self._count_entries_for_key_locked(conversation_key)

    @_synchronized
    def runtime_binding(self, conversation_key: str) -> dict[str, Any] | None:
        if self.backend == "sqlite":
            binding = self._bindings_cache.get(conversation_key)
            return deepcopy(binding) if isinstance(binding, dict) else None
        binding = self._state["bindings"].get(conversation_key)
        return deepcopy(binding) if isinstance(binding, dict) else None

    @_synchronized
    def clear_runtime_binding(self, conversation_key: str) -> None:
        self._ensure_writable()
        if self.backend == "sqlite":
            has_stream = any(pair[0] == conversation_key for pair in self._stream_next_seq)
            if conversation_key not in self._bindings_cache and not has_stream:
                if self._conn is None:
                    return
                row = self._conn.execute(
                    "SELECT 1 FROM outbox_streams WHERE conversation_key = ? LIMIT 1",
                    (conversation_key,),
                ).fetchone()
                if row is None:
                    return
            with self._sqlite_tx() as conn:
                conn.execute(
                    "DELETE FROM outbox_bindings WHERE conversation_key = ?",
                    (conversation_key,),
                )
                conn.execute(
                    "DELETE FROM outbox_streams WHERE conversation_key = ?",
                    (conversation_key,),
                )
            self._bindings_cache.pop(conversation_key, None)
            for pair in [pair for pair in self._stream_next_seq if pair[0] == conversation_key]:
                del self._stream_next_seq[pair]
            if self._transient_prep_disk_bound and self._degraded_reason == "disk_bound":
                if not any(
                    isinstance(b_val, dict) and b_val.get("quarantined") is True
                    for b_val in self._bindings_cache.values()
                ):
                    self._degraded_reason = self._sticky_degraded_reason
                    self._transient_prep_disk_bound = False
            if self._conn is not None:
                self._recompute_sqlite_counters_locked(self._conn)
            return

        known_skeys = {
            skey for skey, owner in self._json_stream_owners.items() if owner == conversation_key
        }
        for entry in self._state["entries"]:
            if entry.get("conversation_key") == conversation_key and entry.get("stream_id"):
                known_skeys.add(self._stream_key(conversation_key, str(entry["stream_id"])))
        has_json_streams = any(skey in self._state["streams"] for skey in known_skeys)
        if conversation_key not in self._state["bindings"] and not has_json_streams:
            return
        candidate = deepcopy(self._state)
        candidate["bindings"].pop(conversation_key, None)
        for skey in known_skeys:
            candidate["streams"].pop(skey, None)
        heal_clear_json = False
        if self._transient_prep_disk_bound and self._degraded_reason == "disk_bound":
            if not any(
                isinstance(b_val, dict) and b_val.get("quarantined") is True
                for b_val in candidate["bindings"].values()
            ):
                candidate["degraded_reason"] = self._sticky_degraded_reason
                heal_clear_json = True
        if self._sticky_degraded_reason is not None:
            if candidate.get("degraded_reason") is None:
                candidate["degraded_reason"] = self._sticky_degraded_reason
            candidate["sticky_degraded_reason"] = self._sticky_degraded_reason
            if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
                candidate.pop("sticky_degraded_reason", None)
        self._persist_candidate(candidate)
        if heal_clear_json:
            self._degraded_reason = self._sticky_degraded_reason
            self._transient_prep_disk_bound = False
        for skey in known_skeys:
            self._json_stream_owners.pop(skey, None)

    def _count_entries_for_key_locked(self, conversation_key: str) -> int:
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None:
                return 0
            row = conn.execute(
                "SELECT COUNT(*) FROM outbox_entries WHERE conversation_key = ?",
                (conversation_key,),
            ).fetchone()
            return int(row[0]) if row is not None else 0
        return sum(
            1 for entry in self._state["entries"] if entry.get("conversation_key") == conversation_key
        )

    def _compute_pending_entries_digest_locked(
        self,
        conversation_key: str,
        *,
        limit: int | None = None,
    ) -> str:
        hasher = hashlib.sha256()
        hasher.update(conversation_key.encode("utf-8"))
        hasher.update(b"\0")
        if self.backend == "sqlite":
            conn = self._conn
            if conn is not None:
                if limit is not None:
                    rows = conn.execute(
                        """
                        SELECT stream_id, event_json
                        FROM outbox_entries
                        WHERE conversation_key = ?
                        ORDER BY entry_seq ASC
                        LIMIT ?
                        """,
                        (conversation_key, max(0, int(limit))),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT stream_id, event_json
                        FROM outbox_entries
                        WHERE conversation_key = ?
                        ORDER BY entry_seq ASC
                        """,
                        (conversation_key,),
                    ).fetchall()
                for row in rows:
                    hasher.update(str(row["stream_id"]).encode("utf-8"))
                    hasher.update(b"\0")
                    hasher.update(_normalize_canonical_event_text(str(row["event_json"])).encode("utf-8"))
                    hasher.update(b"\n")
            return hasher.hexdigest()[:24]

        seen = 0
        for entry in self._state["entries"]:
            if entry.get("conversation_key") == conversation_key:
                if limit is not None and seen >= limit:
                    break
                hasher.update(str(entry.get("stream_id") or "").encode("utf-8"))
                hasher.update(b"\0")
                ev_obj = entry.get("event")
                ev_canon = _canonical_event_without_seq(ev_obj) if isinstance(ev_obj, dict) else _canonical_text(ev_obj)
                hasher.update(ev_canon.encode("utf-8"))
                hasher.update(b"\n")
                seen += 1
        return hasher.hexdigest()[:24]

    def _read_archive_lines_and_records_locked(
        self,
    ) -> tuple[list[bytes], list[dict[str, Any]], set[str]]:
        try:
            raw_existing = self.quarantine_archive_path.read_bytes()
        except FileNotFoundError:
            return [], [], set()
        except OSError as exc:
            self._degraded_reason = "persistence_failure"
            raise RuntimeOutboxError("Runtime outbox could not persist quarantine archive") from exc
        existing_lines: list[bytes] = []
        parsed_records: list[dict[str, Any]] = []
        file_keys: set[str] = set()
        if raw_existing:
            for raw_line in raw_existing.splitlines():
                if not raw_line.strip():
                    continue
                existing_lines.append(raw_line + b"\n")
                try:
                    parsed = json.loads(raw_line.decode("utf-8"))
                    if isinstance(parsed, dict):
                        parsed_records.append(parsed)
                        ak = parsed.get("archive_key")
                        if isinstance(ak, str) and ak:
                            file_keys.add(ak)
                except (UnicodeError, ValueError, TypeError):
                    pass
        return existing_lines, parsed_records, file_keys

    def _allocate_archive_key_locked(
        self,
        key: str,
        binding: dict[str, Any],
        *,
        dropped_count: int,
        existing_file_keys: set[str],
    ) -> str:
        runtime_id = binding.get("runtime_id")
        next_seq = self._committed_purge_seq + 1
        purge_digest = binding.get("purge_entry_digest")
        if isinstance(purge_digest, str) and purge_digest:
            return f"{key}|{runtime_id}|{purge_digest}:{int(dropped_count)}@{next_seq}"
        raw_qat = binding.get("quarantined_at")
        raw_lexp = binding.get("lease_expires_at")
        quarantined_at: str | None = (
            raw_qat
            if isinstance(raw_qat, str) and raw_qat
            else (raw_lexp if isinstance(raw_lexp, str) and raw_lexp else None)
        )
        base_key = f"{key}|{runtime_id}|{quarantined_at}"
        if base_key not in self._archived_quarantine_keys_ring and base_key not in existing_file_keys:
            return base_key
        return f"{base_key}@{next_seq}"

    def _recover_uncommitted_archive_tail_locked(self) -> tuple[set[str], set[str]]:
        _, parsed_records, _ = self._read_archive_lines_and_records_locked()
        if not parsed_records:
            self._maybe_uncommitted_archive_tail = False
            return set(), set()
        last_rec = parsed_records[-1]
        arch_key = last_rec.get("archive_key")
        target_key = last_rec.get("conversation_key")
        if (
            not isinstance(arch_key, str)
            or not arch_key
            or not isinstance(target_key, str)
            or not target_key
        ):
            self._maybe_uncommitted_archive_tail = False
            return set(), set()
        if arch_key == self._last_committed_archive_key or arch_key in self._archived_quarantine_keys_ring:
            self._maybe_uncommitted_archive_tail = False
            return set(), set()

        total_for_key = self._count_entries_for_key_locked(target_key)
        digest_info = _parse_digest_archive_key(arch_key)
        limit_k: int | None = None
        if digest_info is not None:
            digest_part, k_val, seq_num = digest_info
            if (
                seq_num == self._committed_purge_seq + 1
                and total_for_key >= k_val
                and self._compute_pending_entries_digest_locked(target_key, limit=k_val) == digest_part
            ):
                limit_k = k_val
        else:
            bindings_map = (
                self._bindings_cache if self.backend == "sqlite" else self._state["bindings"]
            )
            cur_b = bindings_map.get(target_key)
            raw_dropped = last_rec.get("dropped_event_count")
            if (
                isinstance(cur_b, dict)
                and cur_b.get("quarantined") is True
                and "purge_entry_digest" not in cur_b
                and isinstance(raw_dropped, int)
                and not isinstance(raw_dropped, bool)
                and 0 <= raw_dropped <= total_for_key
            ):
                cur_qat = cur_b.get("quarantined_at") or cur_b.get("lease_expires_at")
                seq_ok = True
                if "@" in arch_key:
                    _, tail_seq = arch_key.rsplit("@", 1)
                    if tail_seq.isdigit() and int(tail_seq) != self._committed_purge_seq + 1:
                        seq_ok = False
                if (
                    seq_ok
                    and cur_b.get("runtime_id") == last_rec.get("runtime_id")
                    and cur_qat == last_rec.get("quarantined_at")
                ):
                    limit_k = int(raw_dropped)

        if limit_k is None:
            self._maybe_uncommitted_archive_tail = False
            return set(), set()

        fully_purged = self._commit_prefix_quarantined_key_locked(
            target_key,
            limit=limit_k,
            archive_key=arch_key,
            effective_now=_parse_iso_utc(last_rec.get("archived_at")) or datetime.now(timezone.utc),
        )
        return {target_key}, ({target_key} if fully_purged else set())

    @staticmethod
    def _compute_next_quarantine_slice_from_events(
        events: list[dict[str, Any]],
        *,
        effective_now: datetime,
    ) -> tuple[str, int]:
        if not events:
            return effective_now.isoformat(), 0
        first_ev = events[0]
        obs0 = _parse_iso_utc(first_ev.get("observed_at")) if isinstance(first_ev, dict) else None
        anchor_dt = min(effective_now, obs0) if obs0 is not None else effective_now
        count = 1
        for ev in events[1:]:
            obs_i = _parse_iso_utc(ev.get("observed_at")) if isinstance(ev, dict) else None
            ev_dt = min(effective_now, obs_i) if obs_i is not None else effective_now
            if ev_dt <= anchor_dt:
                count += 1
            else:
                break
        return anchor_dt.isoformat(), count

    def _expired_slice_count_locked(
        self,
        key: str,
        binding: dict[str, Any],
        *,
        effective_now: datetime,
        grace_seconds: int,
    ) -> int:
        total_cnt = self._count_entries_for_key_locked(key)
        if total_cnt <= 0 or grace_seconds <= 0:
            return total_cnt
        raw_covered = binding.get("quarantined_entry_count")
        if isinstance(raw_covered, int) and not isinstance(raw_covered, bool):
            return min(total_cnt, max(0, int(raw_covered)))
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None:
                return total_cnt
            rows = conn.execute(
                """
                SELECT event_json
                FROM outbox_entries
                WHERE conversation_key = ?
                ORDER BY entry_seq ASC
                """,
                (key,),
            ).fetchall()
            events_list: list[Any] = [json.loads(str(r["event_json"])) for r in rows]
        else:
            events_list = [
                entry.get("event")
                for entry in self._state["entries"]
                if entry.get("conversation_key") == key
            ]
        expired_prefix = 0
        for ev in events_list:
            obs = _parse_iso_utc(ev.get("observed_at")) if isinstance(ev, dict) else None
            if obs is not None and (effective_now - min(effective_now, obs)).total_seconds() < grace_seconds:
                break
            expired_prefix += 1
        return expired_prefix

    def _commit_prefix_quarantined_key_locked(
        self,
        key: str,
        *,
        limit: int,
        archive_key: str,
        effective_now: datetime | None = None,
    ) -> bool:
        eff_now = effective_now or datetime.now(timezone.utc)
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=timezone.utc)
        else:
            eff_now = eff_now.astimezone(timezone.utc)
        next_ring = self._next_quarantine_ring(archive_key)
        next_seq = self._committed_purge_seq + 1
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None:
                raise RuntimeOutboxError("Runtime outbox SQLite connection is unavailable")
            all_rows = conn.execute(
                """
                SELECT entry_seq, stream_id, event_json
                FROM outbox_entries
                WHERE conversation_key = ?
                ORDER BY entry_seq ASC
                """,
                (key,),
            ).fetchall()
            del_rows = all_rows[: max(0, int(limit))] if limit > 0 else []
            rem_rows = all_rows[len(del_rows) :]
            del_seqs = [int(r["entry_seq"]) for r in del_rows]
            rem_after = len(rem_rows)
            fully_purged = rem_after == 0

            existing_b = self._bindings_cache.get(key)
            reanchored_sqlite_b: dict[str, Any] | None = None
            if (
                not fully_purged
                and isinstance(existing_b, dict)
                and existing_b.get("quarantined") is True
            ):
                rem_events = [json.loads(str(r["event_json"])) for r in rem_rows]
                next_qat_iso, next_cov = self._compute_next_quarantine_slice_from_events(
                    rem_events,
                    effective_now=eff_now,
                )
                reanchored_sqlite_b = deepcopy(existing_b)
                reanchored_sqlite_b["quarantined"] = True
                reanchored_sqlite_b["quarantined_at"] = next_qat_iso
                reanchored_sqlite_b["quarantined_entry_count"] = next_cov
                if "purge_entry_digest" in reanchored_sqlite_b:
                    h = hashlib.sha256()
                    h.update(key.encode("utf-8"))
                    h.update(b"\0")
                    for r in rem_rows[:next_cov]:
                        h.update(str(r["stream_id"]).encode("utf-8"))
                        h.update(b"\0")
                        h.update(_normalize_canonical_event_text(str(r["event_json"])).encode("utf-8"))
                        h.update(b"\n")
                    reanchored_sqlite_b["purge_entry_digest"] = h.hexdigest()[:24]

            other_quarantined = any(
                (other_key != key or not fully_purged)
                and isinstance(b, dict)
                and b.get("quarantined") is True
                for other_key, b in self._bindings_cache.items()
            )
            should_heal = not other_quarantined and (
                self._degraded_reason in QUARANTINE_DEGRADED_REASONS
                or self._degraded_reason in {None, "persistence_failure"}
                or (self._transient_prep_disk_bound and self._degraded_reason == "disk_bound")
            )
            next_reason = self._sticky_degraded_reason if should_heal else self._degraded_reason

            with self._sqlite_tx() as tx_conn:
                tx_conn.execute("DELETE FROM outbox_streams WHERE conversation_key = ?", (key,))
                if del_seqs:
                    placeholders = ",".join("?" for _ in del_seqs)
                    tx_conn.execute(
                        f"DELETE FROM outbox_entries WHERE entry_seq IN ({placeholders})",
                        del_seqs,
                    )
                if fully_purged:
                    tx_conn.execute("DELETE FROM outbox_bindings WHERE conversation_key = ?", (key,))
                    tx_conn.execute(
                        """
                        DELETE FROM outbox_identities
                        WHERE conversation_key = ?
                          AND NOT EXISTS (SELECT 1 FROM outbox_entries WHERE conversation_key = ?)
                        """,
                        (key, key),
                    )
                else:
                    tx_conn.execute(
                        """
                        UPDATE outbox_entries
                        SET assigned_epoch = NULL, assigned_seq = NULL
                        WHERE conversation_key = ?
                        """,
                        (key,),
                    )
                    if reanchored_sqlite_b is not None:
                        rb_text = _canonical_text(reanchored_sqlite_b)
                        rb_bytes = len(rb_text.encode("utf-8"))
                        tx_conn.execute(
                            """
                            INSERT INTO outbox_bindings(conversation_key, binding_json, byte_size)
                            VALUES(?, ?, ?)
                            ON CONFLICT(conversation_key) DO UPDATE SET
                                binding_json = excluded.binding_json,
                                byte_size = excluded.byte_size
                            """,
                            (key, rb_text, rb_bytes),
                        )
                self._upsert_sqlite_meta_key_locked(tx_conn, "archived_quarantine_keys_ring", next_ring)
                self._upsert_sqlite_meta_key_locked(tx_conn, "committed_purge_seq", next_seq)
                self._upsert_sqlite_meta_key_locked(tx_conn, "last_committed_archive_key", archive_key)
                if should_heal:
                    self._upsert_sqlite_meta_key_locked(tx_conn, "degraded_reason", next_reason)
                if self._sticky_degraded_reason is not None:
                    self._upsert_sqlite_meta_key_locked(
                        tx_conn, "sticky_degraded_reason", self._sticky_degraded_reason
                    )

            for pair in [pair for pair in self._stream_next_seq if pair[0] == key]:
                del self._stream_next_seq[pair]
            if fully_purged:
                self._bindings_cache.pop(key, None)
                self._identities_cache.pop(key, None)
            elif reanchored_sqlite_b is not None:
                self._bindings_cache[key] = reanchored_sqlite_b
            self._archived_quarantine_keys_ring = next_ring
            self._committed_purge_seq = next_seq
            self._last_committed_archive_key = archive_key
            self._maybe_uncommitted_archive_tail = False
            self._degraded_reason = next_reason
            if should_heal:
                self._transient_prep_disk_bound = False
            if self._conn is not None:
                self._recompute_sqlite_counters_locked(self._conn)
            return fully_purged

        candidate = deepcopy(self._state)
        staged_removed_stream_keys: set[str] = set()
        kept_entries: list[dict[str, Any]] = []
        rem_entries_for_key: list[dict[str, Any]] = []
        removed_for_key = 0
        for entry in candidate["entries"]:
            if entry.get("conversation_key") == key:
                sid = str(entry.get("stream_id") or "")
                if sid:
                    skey = self._stream_key(key, sid)
                    candidate["streams"].pop(skey, None)
                    staged_removed_stream_keys.add(skey)
                if removed_for_key < limit:
                    removed_for_key += 1
                    continue
                entry["assignment"] = None
                rem_entries_for_key.append(entry)
            kept_entries.append(entry)
        for skey, owner in self._json_stream_owners.items():
            if owner == key:
                candidate["streams"].pop(skey, None)
                staged_removed_stream_keys.add(skey)
        candidate["entries"] = kept_entries
        fully_purged_json = len(rem_entries_for_key) == 0
        if fully_purged_json:
            candidate["bindings"].pop(key, None)
            candidate["identities"].pop(key, None)
        else:
            cur_jb = candidate["bindings"].get(key)
            if isinstance(cur_jb, dict) and cur_jb.get("quarantined") is True:
                rem_ev_json = [e.get("event") for e in rem_entries_for_key]
                next_qat_j, next_cov_j = self._compute_next_quarantine_slice_from_events(
                    rem_ev_json,
                    effective_now=eff_now,
                )
                cur_jb["quarantined_at"] = next_qat_j
                cur_jb["quarantined_entry_count"] = next_cov_j
                if "purge_entry_digest" in cur_jb:
                    hj = hashlib.sha256()
                    hj.update(key.encode("utf-8"))
                    hj.update(b"\0")
                    for e in rem_entries_for_key[:next_cov_j]:
                        hj.update(str(e.get("stream_id") or "").encode("utf-8"))
                        hj.update(b"\0")
                        ev_o = e.get("event")
                        ev_c = (
                            _canonical_event_without_seq(ev_o)
                            if isinstance(ev_o, dict)
                            else _canonical_text(ev_o)
                        )
                        hj.update(ev_c.encode("utf-8"))
                        hj.update(b"\n")
                    cur_jb["purge_entry_digest"] = hj.hexdigest()[:24]
        trimmed_ring = list(next_ring)
        candidate["archived_quarantine_keys_ring"] = trimmed_ring
        candidate["committed_purge_seq"] = next_seq
        candidate["last_committed_archive_key"] = archive_key
        other_quarantined_json = any(
            isinstance(b, dict) and b.get("quarantined") is True
            for b in candidate["bindings"].values()
        )
        should_heal_json = not other_quarantined_json and (
            self._degraded_reason in QUARANTINE_DEGRADED_REASONS
            or self._degraded_reason in {None, "persistence_failure"}
            or (self._transient_prep_disk_bound and self._degraded_reason == "disk_bound")
        )
        if should_heal_json:
            candidate["degraded_reason"] = self._sticky_degraded_reason
        if self._sticky_degraded_reason is not None:
            candidate["sticky_degraded_reason"] = self._sticky_degraded_reason
        while trimmed_ring and len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
            trimmed_ring = trimmed_ring[1:]
            candidate["archived_quarantine_keys_ring"] = trimmed_ring
        if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
            candidate.pop("last_committed_archive_key", None)
        if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes and candidate.get(
            "degraded_reason"
        ) == self._sticky_degraded_reason:
            candidate.pop("sticky_degraded_reason", None)
        self._persist_candidate(candidate)
        for skey in staged_removed_stream_keys:
            self._json_stream_owners.pop(skey, None)
        self._archived_quarantine_keys_ring = trimmed_ring
        self._committed_purge_seq = next_seq
        self._last_committed_archive_key = candidate.get("last_committed_archive_key")
        self._maybe_uncommitted_archive_tail = False
        if should_heal_json:
            self._degraded_reason = self._sticky_degraded_reason
            self._transient_prep_disk_bound = False
        return fully_purged_json

    def _verify_conflict_fence_locked(
        self,
        conversation_key: str,
        *,
        expected_unopened: bool,
        expected_runtime_id: str | None,
        expected_generation: int | None,
        rejected_stream_id: str | None,
        rejected_canonical_by_seq: dict[int, str] | None,
    ) -> bool:
        """Return True if already quarantined for the same target; raise _StaleConflictSuperseded if superseded."""
        live_binding = (
            self._bindings_cache.get(conversation_key)
            if self.backend == "sqlite"
            else self._state["bindings"].get(conversation_key)
        )
        if expected_unopened:
            if live_binding is not None:
                if (
                    isinstance(live_binding, dict)
                    and live_binding.get("quarantined") is True
                    and live_binding.get("runtime_id") is None
                ):
                    return True
                raise _StaleConflictSuperseded("Runtime opened concurrently before open conflict")
            if self._count_entries_for_key_locked(conversation_key) == 0:
                raise _StaleConflictSuperseded("Pending entries already drained before open conflict")
            return False

        if expected_runtime_id is not None or expected_generation is not None:
            if not isinstance(live_binding, dict):
                raise _StaleConflictSuperseded("Runtime binding already retired before conflict")
            if (
                expected_runtime_id is not None
                and str(live_binding.get("runtime_id")) != expected_runtime_id
            ):
                raise _StaleConflictSuperseded("Runtime ID superseded before conflict")
            if (
                expected_generation is not None
                and int(live_binding.get("generation", -1)) != int(expected_generation)
            ):
                raise _StaleConflictSuperseded("Runtime generation superseded before conflict")
            if live_binding.get("quarantined") is True:
                return True

        if rejected_canonical_by_seq is not None and rejected_stream_id is not None:
            norm_rejected = {
                int(seq): _normalize_canonical_event_text(str(canon))
                for seq, canon in rejected_canonical_by_seq.items()
            }
            if not norm_rejected:
                raise _StaleConflictSuperseded("Empty rejected batch")
            if self.backend == "sqlite":
                conn = self._conn
                if conn is None:
                    raise RuntimeOutboxError("Runtime outbox SQLite connection is unavailable")
                rows = conn.execute(
                    """
                    SELECT assigned_seq, event_json
                    FROM outbox_entries
                    WHERE conversation_key = ?
                      AND stream_id = ?
                      AND assigned_epoch = ?
                      AND assigned_seq IS NOT NULL
                    """,
                    (conversation_key, rejected_stream_id, self.producer_epoch),
                ).fetchall()
                matched_any = False
                for r in rows:
                    s_val = int(r["assigned_seq"])
                    if s_val in norm_rejected:
                        ev_obj = json.loads(str(r["event_json"]))
                        if not isinstance(ev_obj, dict) or _canonical_event_without_seq(ev_obj) != norm_rejected[s_val]:
                            raise _StaleConflictSuperseded("Rejected batch row superseded")
                        matched_any = True
                if not matched_any:
                    raise _StaleConflictSuperseded("Rejected batch already drained")
            else:
                matched_any_json = False
                for entry in self._state["entries"]:
                    if (
                        entry.get("conversation_key") == conversation_key
                        and entry.get("stream_id") == rejected_stream_id
                        and isinstance(entry.get("assignment"), dict)
                        and entry["assignment"].get("producer_epoch") == self.producer_epoch
                    ):
                        s_val = int(entry["assignment"]["seq"])
                        if s_val in norm_rejected:
                            ev_obj = entry.get("event")
                            if not isinstance(ev_obj, dict) or _canonical_event_without_seq(ev_obj) != norm_rejected[s_val]:
                                raise _StaleConflictSuperseded("Rejected batch row superseded")
                            matched_any_json = True
                if not matched_any_json:
                    raise _StaleConflictSuperseded("Rejected batch already drained")
        return False

    @_synchronized
    def quarantine_permanent_conflict(
        self,
        conversation_key: str,
        binding: dict[str, Any],
        *,
        reason: str,
        now_utc: datetime,
        grace_seconds: int = 3600,
        expected_unopened: bool = False,
        expected_runtime_id: str | None = None,
        expected_generation: int | None = None,
        rejected_stream_id: str | None = None,
        rejected_canonical_by_seq: dict[int, str] | None = None,
        derive_quarantined_at_from_queue: bool = False,
    ) -> bool:
        self._ensure_writable()
        required = {"runtime_id", "generation", "lease_token", "provider_runtime_ref"}
        if not required.issubset(binding):
            raise ValueError("Runtime binding is incomplete")
        already_quarantined_same_gen = self._verify_conflict_fence_locked(
            conversation_key,
            expected_unopened=expected_unopened,
            expected_runtime_id=expected_runtime_id,
            expected_generation=expected_generation,
            rejected_stream_id=rejected_stream_id,
            rejected_canonical_by_seq=rejected_canonical_by_seq,
        )
        recovered_any: set[str] = set()
        if self._maybe_uncommitted_archive_tail:
            recovered_any, _ = self._recover_uncommitted_archive_tail_locked()
        remaining_for_conv = self._count_entries_for_key_locked(conversation_key)
        if conversation_key in recovered_any and remaining_for_conv == 0:
            return True
        if already_quarantined_same_gen:
            return False

        binding_copy = deepcopy(binding)
        if derive_quarantined_at_from_queue or (
            conversation_key in recovered_any and remaining_for_conv > 0
        ):
            rem_obs = self._latest_pending_observed_at_locked(conversation_key)
            eff_qat = min(now_utc, rem_obs) if rem_obs is not None else now_utc
            binding_copy["quarantined_at"] = eff_qat.isoformat()
        covered_now = self._count_entries_for_key_locked(conversation_key)
        binding_copy["quarantined_entry_count"] = covered_now
        binding_copy["purge_entry_digest"] = self._compute_pending_entries_digest_locked(
            conversation_key,
            limit=covered_now,
        )
        ts = _parse_iso_utc(binding_copy.get("quarantined_at"))
        already_expired = (grace_seconds <= 0) or (
            ts is not None and (now_utc - ts).total_seconds() >= grace_seconds
        )

        if not already_expired:
            if self.backend == "sqlite":
                b_text = _canonical_text(binding_copy)
                b_bytes = len(b_text.encode("utf-8"))
                key_bytes = len(conversation_key.encode("utf-8")) + 4
                prev = self._bindings_cache.get(conversation_key)
                prev_bytes = (len(_canonical_bytes(prev)) + key_bytes) if prev is not None else 0
                delta = (b_bytes + key_bytes) - prev_bytes
                if self._logical_bytes + delta > self.bounds.max_disk_bytes:
                    self.archive_expired_quarantined(now=now_utc, grace_seconds=grace_seconds)
                    prev = self._bindings_cache.get(conversation_key)
                    prev_bytes = (len(_canonical_bytes(prev)) + key_bytes) if prev is not None else 0
                    delta = (b_bytes + key_bytes) - prev_bytes
                if self._logical_bytes + delta <= self.bounds.max_disk_bytes:
                    safe_reason = reason[:64]
                    eff_reason = self._sticky_degraded_reason or safe_reason
                    with self._sqlite_tx() as conn:
                        conn.execute(
                            """
                            INSERT INTO outbox_bindings(conversation_key, binding_json, byte_size)
                            VALUES(?, ?, ?)
                            ON CONFLICT(conversation_key) DO UPDATE SET
                                binding_json = excluded.binding_json,
                                byte_size = excluded.byte_size
                            """,
                            (conversation_key, b_text, b_bytes),
                        )
                        self._upsert_sqlite_meta_key_locked(conn, "degraded_reason", eff_reason)
                        if self._sticky_degraded_reason is not None:
                            self._upsert_sqlite_meta_key_locked(
                                conn, "sticky_degraded_reason", self._sticky_degraded_reason
                            )
                    self._bindings_cache[conversation_key] = binding_copy
                    self._degraded_reason = eff_reason
                    if self._conn is not None:
                        self._recompute_sqlite_counters_locked(self._conn)
                    return False
            else:
                safe_reason = reason[:64]
                eff_reason = self._sticky_degraded_reason or safe_reason
                candidate = deepcopy(self._state)
                candidate["bindings"][conversation_key] = binding_copy
                candidate["degraded_reason"] = eff_reason
                if self._sticky_degraded_reason is not None:
                    candidate["sticky_degraded_reason"] = self._sticky_degraded_reason
                    if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
                        candidate.pop("sticky_degraded_reason", None)
                if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
                    self.archive_expired_quarantined(now=now_utc, grace_seconds=grace_seconds)
                    candidate = deepcopy(self._state)
                    candidate["bindings"][conversation_key] = binding_copy
                    candidate["degraded_reason"] = eff_reason
                    if self._sticky_degraded_reason is not None:
                        candidate["sticky_degraded_reason"] = self._sticky_degraded_reason
                        if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
                            candidate.pop("sticky_degraded_reason", None)
                if len(_canonical_bytes(candidate)) <= self.bounds.max_disk_bytes:
                    self._persist_candidate(candidate)
                    self._degraded_reason = eff_reason
                    return False

        # Direct durable archive-and-purge when already expired OR when outbox is at max_disk_bytes capacity:
        # Step ①: Make archive metadata durable FIRST while pending events remain untouched on disk.
        archived_at_iso = now_utc.isoformat()
        existing_lines, _, existing_file_keys = self._read_archive_lines_and_records_locked()
        dropped_count = self._count_entries_for_key_locked(conversation_key)
        binding_copy["purge_entry_digest"] = self._compute_pending_entries_digest_locked(
            conversation_key,
            limit=dropped_count,
        )
        record = self._build_quarantine_archive_record(
            conversation_key,
            binding_copy,
            dropped_event_count=dropped_count,
            archived_at_iso=archived_at_iso,
        )
        record["archive_key"] = self._allocate_archive_key_locked(
            conversation_key,
            binding_copy,
            dropped_count=dropped_count,
            existing_file_keys=existing_file_keys,
        )
        archive_key = str(record["archive_key"])
        try:
            self._write_quarantine_archive_record_locked(record, existing_lines)
        except OSError as exc:
            self._degraded_reason = "persistence_failure"
            raise RuntimeOutboxError("Runtime outbox could not persist quarantine archive") from exc
        self._commit_prefix_quarantined_key_locked(
            conversation_key,
            limit=dropped_count,
            archive_key=archive_key,
            effective_now=now_utc,
        )
        return True

    def _latest_pending_observed_at_locked(self, conversation_key: str) -> datetime | None:
        parsed_timestamps: list[datetime] = []
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None or self._entry_count == 0:
                return None
            rows = conn.execute(
                "SELECT event_json FROM outbox_entries WHERE conversation_key = ?",
                (conversation_key,),
            ).fetchall()
            if not rows:
                return None
            for row in rows:
                try:
                    ev = json.loads(str(row["event_json"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    return None
                if not isinstance(ev, dict):
                    return None
                ts = _parse_iso_utc(ev.get("observed_at"))
                if ts is None:
                    return None
                parsed_timestamps.append(ts)
            return max(parsed_timestamps) if parsed_timestamps else None

        entries = [
            entry.get("event")
            for entry in self._state["entries"]
            if entry.get("conversation_key") == conversation_key
        ]
        if not entries:
            return None
        for ev in entries:
            if not isinstance(ev, dict):
                return None
            ts = _parse_iso_utc(ev.get("observed_at"))
            if ts is None:
                return None
            parsed_timestamps.append(ts)
        return max(parsed_timestamps) if parsed_timestamps else None

    @_synchronized
    def latest_pending_observed_at(self, conversation_key: str) -> datetime | None:
        return self._latest_pending_observed_at_locked(conversation_key)

    @_synchronized
    def set_conversation_identity(self, identity: RuntimeConversationIdentity) -> None:
        self._ensure_writable()
        ident_dict = identity.to_dict()

        if self.backend == "sqlite":
            if self._identities_cache.get(identity.conversation_key) == ident_dict:
                return
            i_text = _canonical_text(ident_dict)
            i_bytes = len(i_text.encode("utf-8"))
            key_bytes = len(identity.conversation_key.encode("utf-8")) + 4
            prev = self._identities_cache.get(identity.conversation_key)
            prev_bytes = (len(_canonical_bytes(prev)) + key_bytes) if prev is not None else 0
            delta = (i_bytes + key_bytes) - prev_bytes
            if self._logical_bytes + delta > self.bounds.max_disk_bytes:
                self._degrade_and_raise("disk_bound")
            with self._sqlite_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO outbox_identities(conversation_key, identity_json, byte_size)
                    VALUES(?, ?, ?)
                    ON CONFLICT(conversation_key) DO UPDATE SET
                        identity_json = excluded.identity_json,
                        byte_size = excluded.byte_size
                    """,
                    (identity.conversation_key, i_text, i_bytes),
                )
            self._identities_cache[identity.conversation_key] = ident_dict
            self._logical_bytes += delta
            return

        if self._state["identities"].get(identity.conversation_key) == ident_dict:
            return
        candidate = deepcopy(self._state)
        candidate["identities"][identity.conversation_key] = ident_dict
        self._persist_candidate(candidate)

    @_synchronized
    def ensure_conversation_identity(self, identity: RuntimeConversationIdentity) -> None:
        """Preparation may reuse an identity, never retarget pending events."""
        ident_map = self._identities_cache if self.backend == "sqlite" else self._state["identities"]
        previous = ident_map.get(identity.conversation_key)
        if previous is not None and previous != identity.to_dict():
            raise RuntimeOutboxError("Runtime preparation cannot replace an existing conversation identity")
        if previous is None:
            self.set_conversation_identity(identity)

    @_synchronized
    def pending_identities(self) -> list[RuntimeConversationIdentity]:
        if self.backend == "sqlite":
            conn = self._conn
            if conn is None or self._entry_count == 0:
                return []
            rows = conn.execute(
                """
                SELECT DISTINCT conversation_key
                FROM outbox_entries
                ORDER BY conversation_key ASC
                """
            ).fetchall()
            keys = [str(row["conversation_key"]) for row in rows]
            ident_map = self._identities_cache
        else:
            keys = sorted({str(entry["conversation_key"]) for entry in self._state["entries"]})
            ident_map = self._state["identities"]

        identities: list[RuntimeConversationIdentity] = []
        for key in keys:
            value = ident_map.get(key)
            if not isinstance(value, dict):
                self.mark_degraded("missing_conversation_identity")
                continue
            try:
                identities.append(RuntimeConversationIdentity.from_dict(value))
            except (KeyError, TypeError, ValueError):
                self.mark_degraded("invalid_conversation_identity")
        return identities

    @_synchronized
    def health(self) -> dict[str, Any]:
        if self.backend == "sqlite":
            return {
                "status": "degraded" if self._degraded_reason is not None else "healthy",
                "reason": self._degraded_reason,
                "pending_events": self._entry_count,
                "persisted_bytes": self._logical_bytes,
                "max_events": self.bounds.max_events,
                "max_disk_bytes": self.bounds.max_disk_bytes,
            }
        serialized_bytes = len(_canonical_bytes(self._state))
        return {
            "status": "degraded" if self._degraded_reason is not None else "healthy",
            "reason": self._degraded_reason,
            "pending_events": len(self._state["entries"]),
            "persisted_bytes": serialized_bytes,
            "max_events": self.bounds.max_events,
            "max_disk_bytes": self.bounds.max_disk_bytes,
        }

    @_synchronized
    def mark_degraded(self, reason: str) -> None:
        self._transient_prep_disk_bound = False
        safe_reason = reason[:64]
        if safe_reason not in QUARANTINE_DEGRADED_REASONS:
            self._sticky_degraded_reason = safe_reason
            self._degraded_reason = safe_reason
        else:
            self._degraded_reason = self._sticky_degraded_reason or safe_reason
        if self._read_only:
            return
        marker_saved = False
        primary_saved = False
        storage_exc: BaseException | None = None
        if self._sticky_degraded_reason is not None:
            marker_saved = self._write_sticky_degraded_file_locked(self._sticky_degraded_reason)
        if self.backend == "sqlite":
            if self._conn is not None:
                try:
                    with self._sqlite_tx() as conn:
                        self._upsert_sqlite_meta_key_locked(conn, "degraded_reason", self._degraded_reason)
                        if self._sticky_degraded_reason is not None:
                            self._upsert_sqlite_meta_key_locked(
                                conn, "sticky_degraded_reason", self._sticky_degraded_reason
                            )
                    primary_saved = True
                except (OSError, sqlite3.Error, RuntimeOutboxError) as exc:
                    storage_exc = exc
            if self._sticky_degraded_reason is not None:
                if not marker_saved and not primary_saved:
                    self._degraded_reason = "persistence_failure"
                    raise RuntimeOutboxError(
                        "Runtime outbox could not persist its degraded health warning"
                    ) from storage_exc
            elif not primary_saved:
                self._degraded_reason = "persistence_failure"
                raise RuntimeOutboxError(
                    "Runtime outbox could not persist its degraded health warning"
                ) from storage_exc
            return
        candidate = deepcopy(self._state)
        candidate["degraded_reason"] = self._degraded_reason
        if self._sticky_degraded_reason is not None:
            candidate["sticky_degraded_reason"] = self._sticky_degraded_reason
            if (
                len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes
                and candidate.get("degraded_reason") == self._sticky_degraded_reason
            ):
                candidate.pop("sticky_degraded_reason", None)
        if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes and isinstance(
            candidate.get("archived_quarantine_keys_ring"), list
        ):
            while (
                candidate["archived_quarantine_keys_ring"]
                and len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes
            ):
                candidate["archived_quarantine_keys_ring"] = candidate[
                    "archived_quarantine_keys_ring"
                ][1:]
        if (
            len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes
            and candidate.get("previous_producer_epoch") is not None
        ):
            candidate["previous_producer_epoch"] = None
        try:
            self._persist(candidate)
            primary_saved = True
        except (OSError, RuntimeOutboxError) as exc:
            storage_exc = exc
        if primary_saved:
            self._state = candidate
            if candidate.get("previous_producer_epoch") is None:
                self.previous_producer_epoch = None
            if isinstance(candidate.get("archived_quarantine_keys_ring"), list):
                self._archived_quarantine_keys_ring = list(candidate["archived_quarantine_keys_ring"])
            return
        if self._sticky_degraded_reason is not None:
            if not marker_saved:
                self._degraded_reason = "persistence_failure"
                raise RuntimeOutboxError(
                    "Runtime outbox could not persist its degraded health warning"
                ) from storage_exc
        elif isinstance(storage_exc, OSError):
            self._degraded_reason = "persistence_failure"
            raise RuntimeOutboxError(
                "Runtime outbox could not persist its degraded health warning"
            ) from storage_exc

    @_synchronized
    def archive_expired_quarantined(
        self,
        *,
        now: datetime | None = None,
        grace_seconds: int = 3600,
    ) -> int:
        if self._closed:
            raise RuntimeOutboxError("Runtime outbox is closed")
        if self._read_only:
            return 0
        effective_now = now if now is not None else datetime.now(timezone.utc)
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=timezone.utc)
        else:
            effective_now = effective_now.astimezone(timezone.utc)

        recovered_any_keys: set[str] = set()
        if self._maybe_uncommitted_archive_tail:
            recovered_any_keys, _ = self._recover_uncommitted_archive_tail_locked()
        bindings_source = self._bindings_cache if self.backend == "sqlite" else self._state.get("bindings", {})
        expired_keys: list[str] = []
        for key in sorted(bindings_source):
            binding = bindings_source.get(key)
            if not isinstance(binding, dict) or binding.get("quarantined") is not True:
                continue
            ts = _parse_iso_utc(binding.get("quarantined_at")) or _parse_iso_utc(binding.get("lease_expires_at"))
            if grace_seconds <= 0:
                expired_keys.append(key)
            elif ts is not None and (effective_now - ts).total_seconds() >= grace_seconds:
                expired_keys.append(key)

        if not expired_keys:
            remaining_quarantined = any(
                isinstance(b, dict) and b.get("quarantined") is True
                for b in bindings_source.values()
            )
            if not remaining_quarantined and self._degraded_reason in QUARANTINE_DEGRADED_REASONS:
                self._heal_quarantine_degraded_locked()
            return len(recovered_any_keys)

        archived_at_iso = effective_now.isoformat()
        archived_keys: set[str] = set()
        for key in expired_keys:
            if self._archive_single_quarantined_key_locked(
                key,
                archived_at_iso,
                effective_now=effective_now,
                grace_seconds=grace_seconds,
            ):
                archived_keys.add(key)
        return len(recovered_any_keys | archived_keys)

    @staticmethod
    def _build_quarantine_archive_record(
        key: str,
        binding: dict[str, Any],
        *,
        dropped_event_count: int,
        archived_at_iso: str,
    ) -> dict[str, Any]:
        raw_qat = binding.get("quarantined_at")
        raw_lexp = binding.get("lease_expires_at")
        quarantined_at: str | None = (
            raw_qat
            if isinstance(raw_qat, str) and raw_qat
            else (raw_lexp if isinstance(raw_lexp, str) and raw_lexp else None)
        )
        runtime_id = binding.get("runtime_id")
        purge_digest = binding.get("purge_entry_digest")
        discriminator = (
            str(purge_digest)
            if isinstance(purge_digest, str) and purge_digest
            else quarantined_at
        )
        archive_key = f"{key}|{runtime_id}|{discriminator}"
        return {
            "conversation_key": str(key),
            "runtime_id": runtime_id,
            "generation": binding.get("generation"),
            "quarantine_reason": str(
                binding.get("quarantine_reason") or "generation_continuity_unproven"
            ),
            "quarantined_at": quarantined_at,
            "dropped_event_count": int(dropped_event_count),
            "archived_at": archived_at_iso,
            "archive_key": archive_key,
        }

    def _write_quarantine_archive_record_locked(
        self,
        record: dict[str, Any],
        existing_lines: list[bytes],
    ) -> None:
        encoded_line = _canonical_bytes(record) + b"\n"
        lines_to_write = list(existing_lines)
        if len(encoded_line) <= MAX_QUARANTINE_ARCHIVE_BYTES:
            lines_to_write.append(encoded_line)
        total_bytes = sum(len(line) for line in lines_to_write)
        while total_bytes > MAX_QUARANTINE_ARCHIVE_BYTES and lines_to_write:
            removed = lines_to_write.pop(0)
            total_bytes -= len(removed)
        payload = b"".join(lines_to_write)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.root,
                prefix=".quarantine-archive-v1-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temp_path = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                temp_path.chmod(0o600)
            except OSError:
                pass
            self._maybe_uncommitted_archive_tail = True
            os.replace(temp_path, self.quarantine_archive_path)
            temp_path = None
            try:
                self.quarantine_archive_path.chmod(0o600)
            except OSError:
                pass
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _next_quarantine_ring(self, archive_key: str) -> list[str]:
        ring = [k for k in self._archived_quarantine_keys_ring if k != archive_key]
        ring.append(archive_key)
        return ring[-QUARANTINE_RING_MAX_KEYS:]

    def _archive_single_quarantined_key_locked(
        self,
        key: str,
        archived_at_iso: str,
        *,
        effective_now: datetime,
        grace_seconds: int,
    ) -> bool:
        archived_any = False
        while True:
            bindings_map = (
                self._bindings_cache if self.backend == "sqlite" else self._state["bindings"]
            )
            binding = bindings_map.get(key)
            if not isinstance(binding, dict) or binding.get("quarantined") is not True:
                break
            ts = _parse_iso_utc(binding.get("quarantined_at")) or _parse_iso_utc(
                binding.get("lease_expires_at")
            )
            is_expired = (grace_seconds <= 0) or (
                ts is not None and (effective_now - ts).total_seconds() >= grace_seconds
            )
            if not is_expired:
                break
            dropped_count = self._expired_slice_count_locked(
                key,
                binding,
                effective_now=effective_now,
                grace_seconds=grace_seconds,
            )
            total_for_key = self._count_entries_for_key_locked(key)
            if dropped_count == 0 and total_for_key > 0:
                # Re-anchor directly to the young head entry without emitting a 0-drop record
                if self.backend == "sqlite":
                    conn = self._conn
                    if conn is None:
                        break
                    rows = conn.execute(
                        "SELECT event_json FROM outbox_entries WHERE conversation_key = ? ORDER BY entry_seq ASC",
                        (key,),
                    ).fetchall()
                    rem_evs = [json.loads(str(r["event_json"])) for r in rows]
                    nqat, ncov = self._compute_next_quarantine_slice_from_events(
                        rem_evs, effective_now=effective_now
                    )
                    upd_b = {**deepcopy(binding), "quarantined_at": nqat, "quarantined_entry_count": ncov}
                    if "purge_entry_digest" in upd_b:
                        upd_b["purge_entry_digest"] = self._compute_pending_entries_digest_locked(
                            key, limit=ncov
                        )
                    self.set_runtime_binding(key, upd_b)
                else:
                    rem_evs_j = [
                        e.get("event")
                        for e in self._state["entries"]
                        if e.get("conversation_key") == key
                    ]
                    nqat, ncov = self._compute_next_quarantine_slice_from_events(
                        rem_evs_j, effective_now=effective_now
                    )
                    upd_bj = {**deepcopy(binding), "quarantined_at": nqat, "quarantined_entry_count": ncov}
                    if "purge_entry_digest" in upd_bj:
                        upd_bj["purge_entry_digest"] = self._compute_pending_entries_digest_locked(
                            key, limit=ncov
                        )
                    self.set_runtime_binding(key, upd_bj)
                break
            existing_lines, _, existing_file_keys = self._read_archive_lines_and_records_locked()
            binding_for_record = (
                {
                    **binding,
                    "purge_entry_digest": self._compute_pending_entries_digest_locked(
                        key,
                        limit=dropped_count,
                    ),
                }
                if "purge_entry_digest" in binding
                else binding
            )
            record = self._build_quarantine_archive_record(
                key,
                binding_for_record,
                dropped_event_count=dropped_count,
                archived_at_iso=archived_at_iso,
            )
            record["archive_key"] = self._allocate_archive_key_locked(
                key,
                binding_for_record,
                dropped_count=dropped_count,
                existing_file_keys=existing_file_keys,
            )
            archive_key = str(record["archive_key"])
            try:
                self._write_quarantine_archive_record_locked(record, existing_lines)
            except OSError as exc:
                self._degraded_reason = "persistence_failure"
                raise RuntimeOutboxError(
                    "Runtime outbox could not persist quarantine archive"
                ) from exc
            fully_purged = self._commit_prefix_quarantined_key_locked(
                key,
                limit=dropped_count,
                archive_key=archive_key,
                effective_now=effective_now,
            )
            archived_any = True
            if fully_purged:
                break
        return archived_any

    def _heal_quarantine_degraded_locked(self) -> None:
        next_reason = self._sticky_degraded_reason
        if self.backend == "sqlite":
            if self._conn is None:
                return
            with self._sqlite_tx() as conn:
                self._upsert_sqlite_meta_key_locked(conn, "degraded_reason", next_reason)
            self._degraded_reason = next_reason
            return
        candidate = deepcopy(self._state)
        candidate["degraded_reason"] = next_reason
        if next_reason is not None:
            candidate["sticky_degraded_reason"] = next_reason
            if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
                candidate.pop("sticky_degraded_reason", None)
            if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
                marker_ok = (
                    self._read_sticky_degraded_file_unlocked() == next_reason
                    or self._write_sticky_degraded_file_locked(next_reason)
                )
                if not marker_ok:
                    self._degraded_reason = "persistence_failure"
                    raise RuntimeOutboxError(
                        "Runtime outbox could not persist its degraded health warning"
                    )
                candidate["degraded_reason"] = None
        self._persist_candidate(candidate)
        self._degraded_reason = next_reason

    def _close_sqlite_unlocked(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _close_handles_unlocked(self) -> None:
        self._close_sqlite_unlocked()
        if self._lock_acquired:
            self._release_lock()
            self._lock_acquired = False
        if self._lock_handle is not None:
            try:
                self._lock_handle.close()
            except Exception:
                pass
            self._lock_handle = None

    @_synchronized
    def close(self) -> None:
        if self._closed:
            return
        self._close_handles_unlocked()
        self._closed = True

    def _empty_state(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "producer_epoch": self.producer_epoch,
            "previous_producer_epoch": None,
            "streams": {},
            "bindings": {},
            "identities": {},
            "entries": [],
            "degraded_reason": None,
        }

    @staticmethod
    def _stream_key(conversation_key: str, stream_id: str) -> str:
        return hashlib.sha256(f"{conversation_key}\0{stream_id}".encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_state(state: Any) -> None:
        if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
            raise ValueError("unsupported Runtime outbox state")
        if not isinstance(state.get("entries"), list):
            raise ValueError("invalid Runtime outbox entries")
        if (
            not isinstance(state.get("streams"), dict)
            or not isinstance(state.get("bindings"), dict)
            or not isinstance(state.get("identities"), dict)
        ):
            raise ValueError("invalid Runtime outbox maps")
        for entry in state["entries"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("event"), dict):
                raise ValueError("invalid Runtime outbox entry")

    def _ensure_writable(self) -> None:
        if self._closed:
            raise RuntimeOutboxError("Runtime outbox is closed")
        if self._read_only:
            raise RuntimeOutboxFull("Runtime outbox state is unavailable; existing data was preserved")

    def _degrade_and_raise(self, reason: str) -> None:
        self._transient_prep_disk_bound = False
        self.mark_degraded(reason)
        raise RuntimeOutboxFull(f"Runtime outbox rejected an event at the {reason}")

    def _degrade_transient_prep_and_raise(self) -> None:
        if self._degraded_reason is None:
            self._degraded_reason = "disk_bound"
            self._transient_prep_disk_bound = True
        raise RuntimeOutboxFull("Runtime outbox withheld batch preparation at the disk_bound")

    def _persist_candidate(self, candidate: dict[str, Any]) -> None:
        self._validate_state(candidate)
        if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
            self._degrade_and_raise("disk_bound")
        try:
            self._persist(candidate)
        except OSError as exc:
            self._degraded_reason = "persistence_failure"
            raise RuntimeOutboxError("Runtime outbox could not persist its next state") from exc
        self._ensure_json_entries_sequenced_locked(candidate)
        self._state = candidate

    def _persist(self, state: dict[str, Any]) -> None:
        payload = _canonical_bytes(state)
        if len(payload) > self.bounds.max_disk_bytes:
            raise RuntimeOutboxFull("Runtime outbox state exceeds its disk bound")
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.root,
                prefix=".outbox-v1-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temp_path = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                temp_path.chmod(0o600)
            except OSError:
                pass
            os.replace(temp_path, self.state_path)
            temp_path = None
            try:
                self.state_path.chmod(0o600)
            except OSError:
                pass
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _acquire_lock(self) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                self._lock_handle.seek(0)
                if not self._lock_handle.read(1):
                    self._lock_handle.write(b"0")
                    self._lock_handle.flush()
                self._lock_handle.seek(0)
                msvcrt.locking(self._lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ImportError) as exc:
            self._lock_handle.close()
            self._lock_handle = None
            raise RuntimeOutboxError("Another worker process owns the Runtime outbox") from exc

    def _release_lock(self) -> None:
        if self._lock_handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._lock_handle.seek(0)
                msvcrt.locking(self._lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
        except (OSError, ImportError):
            pass


class RuntimeEventPublisher:
    def __init__(
        self,
        client: Any,
        outbox: RuntimeEventOutbox,
        *,
        worker_id: str,
        unsupported_callback: Any = None,
        clock: Any = None,
    ) -> None:
        self.client = client
        self.outbox = outbox
        self.worker_id = worker_id
        self.unsupported_callback = unsupported_callback
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._state_lock = RLock()
        self._conv_locks_guard = RLock()
        self._conv_open_ack_locks: dict[str, RLock] = {}
        self._terminal_sends_in_flight: dict[str, int] = {}
        self._tick_scope_local = threading.local()

    def _conv_open_ack_lock(self, conversation_key: str) -> RLock:
        with self._conv_locks_guard:
            lock = self._conv_open_ack_locks.get(conversation_key)
            if lock is None:
                lock = RLock()
                self._conv_open_ack_locks[conversation_key] = lock
            return lock

    def _enter_terminal_send(self, conversation_key: str) -> None:
        with self._conv_open_ack_lock(conversation_key):
            self._terminal_sends_in_flight[conversation_key] = (
                self._terminal_sends_in_flight.get(conversation_key, 0) + 1
            )

    def _exit_terminal_send(self, conversation_key: str) -> None:
        with self._conv_open_ack_lock(conversation_key):
            nxt = self._terminal_sends_in_flight.get(conversation_key, 0) - 1
            if nxt > 0:
                self._terminal_sends_in_flight[conversation_key] = nxt
            else:
                self._terminal_sends_in_flight.pop(conversation_key, None)

    def _is_terminal_send_in_flight(self, conversation_key: str) -> bool:
        with self._conv_open_ack_lock(conversation_key):
            return self._terminal_sends_in_flight.get(conversation_key, 0) > 0

    def _current_tick_scope(self) -> _TickFlushScope | None:
        stack = getattr(self._tick_scope_local, "stack", None)
        if not stack:
            return None
        return stack[-1]

    @contextmanager
    def _use_tick_scope(self, scope: _TickFlushScope | None) -> Iterator[None]:
        stack = getattr(self._tick_scope_local, "stack", None)
        if stack is None:
            stack = []
            self._tick_scope_local.stack = stack
        stack.append(scope)
        use_entry_bound = getattr(self.outbox, "_use_entry_bound", None)
        bound_val = scope.max_entry_seq if scope is not None else None
        try:
            if callable(use_entry_bound):
                with use_entry_bound(bound_val):
                    yield
            else:
                yield
        finally:
            stack.pop()

    def prepare(self, identity: RuntimeConversationIdentity) -> str:
        """Open through the existing durable producer without emitting events."""
        self.outbox.ensure_conversation_identity(identity)
        unsettled_fn = getattr(self.outbox, "has_unsettled_terminal_state", None)
        if self._is_terminal_send_in_flight(identity.conversation_key) or (
            callable(unsettled_fn) and unsettled_fn(identity.conversation_key)
        ):
            raise RuntimePreparationDeferred(
                "Runtime terminal delivery is still settling; retry workspace preparation"
            )
        return str(self._ensure_open(identity, require_pending=False)["runtime_id"])

    def enqueue(
        self,
        identity: RuntimeConversationIdentity,
        stream_id: str,
        event: dict[str, Any],
    ) -> None:
        if "set_conversation_identity" in self.outbox.__dict__:
            self.outbox.set_conversation_identity(identity)
        self.outbox.enqueue(
            identity.conversation_key,
            stream_id,
            event,
            identity=identity,
        )

    def flush(
        self,
        identity: RuntimeConversationIdentity,
        advertisement: dict[str, Any],
        *,
        max_events_to_send: int | None = None,
    ) -> int:
        if advertisement.get("enabled") is not True or advertisement.get("protocol_version") != "1":
            return 0
        limits = advertisement.get("limits")
        schemas = advertisement.get("supported_payload_schemas")
        required_limits = {
            "max_events_per_batch",
            "max_event_bytes",
            "max_batch_bytes",
            "max_pending_events",
            "max_pending_bytes",
        }
        if (
            not isinstance(limits, dict)
            or not required_limits.issubset(limits)
            or any(not isinstance(limits[key], int) or limits[key] < 1 for key in required_limits)
            or not isinstance(schemas, list)
        ):
            self.outbox.mark_degraded("invalid_server_advertisement")
            raise RuntimeOutboxError("Runtime server advertisement is invalid")
        tick_scope = self._current_tick_scope() if max_events_to_send is None else None
        elig_fn = getattr(self.outbox, "eligible_streams_for_tick", None)
        all_pending_streams = [
            stream_id
            for conversation_key, stream_id in self.outbox.pending_streams()
            if conversation_key == identity.conversation_key
        ]
        if not all_pending_streams:
            return 0
        if tick_scope is not None and callable(elig_fn):
            elig_set = set(
                elig_fn(identity.conversation_key, max_entry_seq=tick_scope.max_entry_seq)
            )
            pending_streams = [s for s in all_pending_streams if s in elig_set]
            if not pending_streams:
                return 0
        else:
            pending_streams = all_pending_streams
        binding: dict[str, Any] | None = None
        sent = 0
        batch_bound = min(int(limits["max_batch_bytes"]), 262_144)
        event_budget = batch_bound - 4096
        if event_budget < 256:
            self.outbox.mark_degraded("server_batch_bound")
            raise RuntimeOutboxError("Runtime server batch bound leaves no safe envelope budget")
        while True:
            raw_all_streams = [
                stream_id
                for conversation_key, stream_id in self.outbox.pending_streams()
                if conversation_key == identity.conversation_key
            ]
            if tick_scope is not None and callable(elig_fn):
                elig_loop_set = set(
                    elig_fn(identity.conversation_key, max_entry_seq=tick_scope.max_entry_seq)
                )
                raw_pending_streams = [s for s in raw_all_streams if s in elig_loop_set]
            else:
                raw_pending_streams = raw_all_streams
            if not raw_pending_streams:
                break
            is_send_active_fn = getattr(self.outbox, "_is_stream_send_active", None)
            if callable(is_send_active_fn):
                idle_streams = [
                    s for s in raw_pending_streams if not is_send_active_fn(identity.conversation_key, s)
                ]
                pending_streams = idle_streams if idle_streams else raw_pending_streams
            else:
                pending_streams = raw_pending_streams
            made_progress = False
            skipped_for_retiring = False
            for stream_id in pending_streams:
                while True:
                    if tick_scope is not None and callable(elig_fn):
                        if stream_id not in elig_fn(
                            identity.conversation_key, max_entry_seq=tick_scope.max_entry_seq
                        ):
                            break
                    if (identity.conversation_key, stream_id) not in self.outbox.pending_streams():
                        break
                    current_binding = self.outbox.runtime_binding(identity.conversation_key)
                    if (
                        binding is None
                        or current_binding is None
                        or current_binding.get("quarantined") is True
                        or current_binding.get("producer_epoch") != self.outbox.producer_epoch
                        or current_binding.get("runtime_id") != binding["runtime_id"]
                        or current_binding.get("generation") != binding["generation"]
                        or self._renewal_due(current_binding)
                    ):
                        try:
                            binding = self._ensure_open(identity, require_pending=True)
                        except _StaleBindingRetry:
                            break
                    else:
                        binding = current_binding
                    submitted_runtime_id = str(binding["runtime_id"])
                    submitted_generation = int(binding["generation"])
                    batch_max_ev = min(int(limits["max_events_per_batch"]), 100)
                    if max_events_to_send is not None:
                        rem_budget = max_events_to_send - sent
                        if rem_budget <= 0:
                            return sent
                        batch_max_ev = min(batch_max_ev, rem_budget)
                    try:
                        batch = self.outbox.prepare_batch(
                            identity.conversation_key,
                            stream_id,
                            max_events=batch_max_ev,
                            max_bytes=event_budget,
                            expected_runtime_id=submitted_runtime_id,
                            expected_generation=submitted_generation,
                        )
                    except _StaleBindingRetry:
                        continue
                    if batch is None:
                        if tick_scope is not None and callable(elig_fn):
                            if stream_id in elig_fn(
                                identity.conversation_key, max_entry_seq=tick_scope.max_entry_seq
                            ):
                                skipped_for_retiring = True
                        elif (identity.conversation_key, stream_id) in self.outbox.pending_streams():
                            skipped_for_retiring = True
                        break
                    if any(event.get("payload_schema") not in schemas for event in batch["events"]):
                        self.outbox.mark_degraded("schema_not_negotiated")
                        raise RuntimeOutboxError("Runtime event schema was not negotiated")
                    if any(
                        len(_canonical_bytes(event.get("payload"))) > int(limits["max_event_bytes"])
                        for event in batch["events"]
                    ):
                        self.outbox.mark_degraded("server_event_bound")
                        raise RuntimeOutboxError("Runtime event exceeds the negotiated server bound")
                    batch_canonical_by_seq = {
                        int(ev["seq"]): _canonical_event_without_seq(ev)
                        for ev in batch["events"]
                    }
                    request = {
                        **batch,
                        "worker_id": self.worker_id,
                        "runtime_id": submitted_runtime_id,
                        "generation": submitted_generation,
                    }
                    if len(_canonical_bytes(request)) > batch_bound:
                        self.outbox.mark_degraded("server_batch_bound")
                        raise RuntimeOutboxError("Runtime batch exceeds the negotiated server bound")
                    batch_has_terminal = any(
                        _is_terminal_execution_event(ev) for ev in batch["events"]
                    )
                    enter_send_fn = getattr(self.outbox, "_enter_stream_send", None)
                    exit_send_fn = getattr(self.outbox, "_exit_stream_send", None)
                    outbox_lock = getattr(self.outbox, "_state_lock", nullcontext())
                    with self._conv_open_ack_lock(identity.conversation_key):
                        if hasattr(self.outbox, "backend") and hasattr(self.outbox, "_state_lock"):
                            with outbox_lock:
                                live_before_send = (
                                    self.outbox._bindings_cache.get(identity.conversation_key)
                                    if self.outbox.backend == "sqlite"
                                    else self.outbox._state["bindings"].get(identity.conversation_key)
                                )
                        else:
                            live_before_send = self.outbox.runtime_binding(identity.conversation_key)
                        if (
                            not isinstance(live_before_send, dict)
                            or live_before_send.get("quarantined") is True
                            or live_before_send.get("producer_epoch") != self.outbox.producer_epoch
                            or str(live_before_send.get("runtime_id")) != submitted_runtime_id
                            or int(live_before_send.get("generation", -1)) != submitted_generation
                            or live_before_send.get("lease_token") != binding.get("lease_token")
                        ):
                            binding = None
                            continue
                        if callable(enter_send_fn):
                            enter_send_fn(identity.conversation_key, stream_id)
                        if batch_has_terminal:
                            self._terminal_sends_in_flight[identity.conversation_key] = (
                                self._terminal_sends_in_flight.get(identity.conversation_key, 0) + 1
                            )
                    try:
                        try:
                            response = self.client.publish_runtime_events(
                                request,
                                lease_token=binding["lease_token"],
                            )
                        except Exception as exc:
                            self._handle_transport_exception(exc)
                            conflict_code = self._extract_conflict_code(exc)
                            if conflict_code in PERMANENT_CONFLICT_REASON_BY_CODE:
                                try:
                                    self._quarantine_permanent_conflict(
                                        identity,
                                        previous=binding,
                                        conflict_code=conflict_code,
                                        expected_unopened=False,
                                        expected_runtime_id=submitted_runtime_id,
                                        expected_generation=submitted_generation,
                                        rejected_stream_id=stream_id,
                                        rejected_canonical_by_seq=batch_canonical_by_seq,
                                    )
                                except _StaleConflictSuperseded:
                                    continue
                            raise
                        if not isinstance(response, dict):
                            self.outbox.mark_degraded("invalid_ack")
                            raise RuntimeOutboxError("Runtime event acknowledgement is invalid")
                        if response.get("status") == "resync_required":
                            self.outbox.mark_degraded("server_resync_required")
                            raise RuntimeOutboxError("Runtime server requested a bounded resync")
                        acked_through = response.get("acked_through")
                        if not isinstance(acked_through, int) or acked_through < batch["first_seq"]:
                            self.outbox.mark_degraded("invalid_ack")
                            raise RuntimeOutboxError("Runtime event acknowledgement is not contiguous")
                        acked_canonical_subset = {
                            seq: canon
                            for seq, canon in batch_canonical_by_seq.items()
                            if seq <= acked_through
                        }
                        acked_terminal = any(
                            int(ev.get("seq", 0)) <= acked_through
                            and _is_terminal_execution_event(ev)
                            for ev in batch["events"]
                        )
                        deleted_out: list[int] = []
                        with self._conv_open_ack_lock(identity.conversation_key):
                            applied = self.outbox.acknowledge(
                                identity.conversation_key,
                                stream_id,
                                self.outbox.producer_epoch,
                                acked_through=acked_through,
                                retire_generation=acked_terminal,
                                expected_runtime_id=submitted_runtime_id,
                                expected_generation=submitted_generation,
                                acked_canonical_by_seq=acked_canonical_subset,
                                _deleted_out=deleted_out,
                            )
                    finally:
                        with self._conv_open_ack_lock(identity.conversation_key):
                            if batch_has_terminal:
                                nxt_t = (
                                    self._terminal_sends_in_flight.get(
                                        identity.conversation_key, 0
                                    )
                                    - 1
                                )
                                if nxt_t > 0:
                                    self._terminal_sends_in_flight[identity.conversation_key] = nxt_t
                                else:
                                    self._terminal_sends_in_flight.pop(
                                        identity.conversation_key, None
                                    )
                            if callable(exit_send_fn):
                                exit_send_fn(identity.conversation_key, stream_id)
                    if applied:
                        made_progress = True
                        n_acked = deleted_out[0] if deleted_out else len(acked_canonical_subset)
                        sent += n_acked
                        if tick_scope is not None and n_acked > 0:
                            tick_scope.acked_count += n_acked
                        if max_events_to_send is not None and sent >= max_events_to_send:
                            return sent
                    else:
                        break
            if not (skipped_for_retiring and made_progress):
                break
        return sent

    @_synchronized
    def _ensure_open(
        self,
        identity: RuntimeConversationIdentity,
        *,
        require_pending: bool = True,
    ) -> dict[str, Any]:
        tick_scope = self._current_tick_scope() if require_pending else None
        eff_max_entry_seq = tick_scope.max_entry_seq if tick_scope is not None else None
        snap_open_fn = getattr(self.outbox, "snapshot_open_decision", None)
        while True:
            if callable(snap_open_fn):
                snap_prev_1, snap_elig_1 = snap_open_fn(
                    identity.conversation_key,
                    max_entry_seq=eff_max_entry_seq,
                )
            else:
                snap_prev_1 = self.outbox.runtime_binding(identity.conversation_key)
                snap_elig_1 = True
            pending_total = self.outbox.pending_count_for_conversation(identity.conversation_key)
            had_pending_before = snap_elig_1 and (pending_total > 0)
            if require_pending and not had_pending_before:
                raise _StaleBindingRetry("Pending entries drained before runtime open")
            previous = self.outbox.runtime_binding(identity.conversation_key)
            if callable(snap_open_fn):
                snap_prev_2, snap_elig_2 = snap_open_fn(
                    identity.conversation_key,
                    max_entry_seq=eff_max_entry_seq,
                )
                if (
                    (require_pending and not snap_elig_2)
                    or snap_prev_2 != snap_prev_1
                    or previous != snap_prev_1
                ):
                    continue
            if previous is not None and previous.get("quarantined") is True:
                self.outbox.mark_degraded("generation_continuity_unproven")
                raise RuntimeOutboxError(
                    "Pending Runtime events are quarantined after an unproven generation change"
                )
            unsettled_term_fn = getattr(self.outbox, "has_unsettled_terminal_state", None)
            if not require_pending and (
                self._is_terminal_send_in_flight(identity.conversation_key)
                or (callable(unsettled_term_fn) and unsettled_term_fn(identity.conversation_key))
            ):
                raise RuntimePreparationDeferred(
                    "Runtime terminal delivery is still settling; retry workspace preparation"
                )
            if (
                previous is not None
                and previous.get("producer_epoch") == self.outbox.producer_epoch
                and not self._renewal_due(previous)
            ):
                with self._conv_open_ack_lock(identity.conversation_key):
                    if not require_pending and self._terminal_sends_in_flight.get(
                        identity.conversation_key, 0
                    ) > 0:
                        raise RuntimePreparationDeferred(
                            "Runtime terminal delivery is still settling; retry workspace preparation"
                        )
                    if hasattr(self.outbox, "backend") and hasattr(self.outbox, "_state_lock"):
                        with self.outbox._state_lock:
                            live_cached = (
                                self.outbox._bindings_cache.get(identity.conversation_key)
                                if self.outbox.backend == "sqlite"
                                else self.outbox._state["bindings"].get(identity.conversation_key)
                            )
                            if live_cached != previous:
                                continue
                            if (
                                not require_pending
                                and self.outbox._has_unsettled_terminal_state_locked(
                                    identity.conversation_key
                                )
                            ):
                                raise RuntimePreparationDeferred(
                                    "Runtime terminal delivery is still settling; retry workspace preparation"
                                )
                return previous
            if callable(snap_open_fn):
                snap_prev_3, snap_elig_3 = snap_open_fn(
                    identity.conversation_key,
                    max_entry_seq=eff_max_entry_seq,
                )
                if (require_pending and not snap_elig_3) or snap_prev_3 != previous:
                    continue
            open_identity = "|".join(
                [self.outbox.producer_epoch, identity.conversation_key, identity.provider_runtime_ref or ""]
            )
            payload = {
                "worker_id": self.worker_id,
                "producer_epoch": self.outbox.producer_epoch,
                "provider": identity.provider,
                "provider_scope_ref": identity.provider_scope_ref,
                "provider_conversation_ref": identity.provider_conversation_ref,
                "provider_runtime_ref": identity.provider_runtime_ref,
                "compat_session_id": identity.compat_session_id,
                "adapter": {"name": identity.adapter_name, "version": identity.adapter_version},
                "protocol_version": "1",
                "mode": identity.mode,
                "open_idempotency_key": f"open-{hashlib.sha256(open_identity.encode('utf-8')).hexdigest()[:48]}",
                "previous": {
                    "runtime_id": previous.get("runtime_id") if previous else None,
                    "generation": previous.get("generation") if previous else None,
                },
            }
            verify_dispatch_fn = getattr(self.outbox, "_verify_open_dispatch_coherent", None)
            if self._is_terminal_send_in_flight(identity.conversation_key):
                if require_pending and previous is not None:
                    raise _StaleBindingRetry("Terminal event delivery is already in flight")
                if not require_pending:
                    raise RuntimePreparationDeferred(
                        "Runtime terminal delivery is still settling; retry workspace preparation"
                    )
            if require_pending and callable(verify_dispatch_fn):
                if not verify_dispatch_fn(
                    identity.conversation_key,
                    expected_previous=previous,
                    max_entry_seq=eff_max_entry_seq,
                ):
                    continue
            try:
                with self._conv_open_ack_lock(identity.conversation_key):
                    if self._terminal_sends_in_flight.get(identity.conversation_key, 0) > 0:
                        if require_pending and previous is not None:
                            raise _StaleBindingRetry(
                                "Terminal event delivery is already in flight"
                            )
                        if not require_pending:
                            raise RuntimePreparationDeferred(
                                "Runtime terminal delivery is still settling; retry workspace preparation"
                            )
                    if hasattr(self.outbox, "backend") and hasattr(self.outbox, "_state_lock"):
                        with self.outbox._state_lock:
                            raw_b_final = (
                                self.outbox._bindings_cache.get(identity.conversation_key)
                                if self.outbox.backend == "sqlite"
                                else self.outbox._state["bindings"].get(identity.conversation_key)
                            )
                            binding_unchanged = raw_b_final == previous
                            if not binding_unchanged:
                                still_ok = False
                            elif require_pending:
                                if eff_max_entry_seq is not None:
                                    still_ok = bool(
                                        self.outbox._eligible_streams_for_tick_locked(
                                            identity.conversation_key,
                                            max_entry_seq=eff_max_entry_seq,
                                        )
                                    )
                                else:
                                    still_ok = (
                                        self.outbox._count_entries_for_key_locked(
                                            identity.conversation_key
                                        )
                                        > 0
                                    )
                            else:
                                still_ok = not self.outbox._has_unsettled_terminal_state_locked(
                                    identity.conversation_key
                                )
                        if not binding_unchanged:
                            continue
                        if not still_ok:
                            if require_pending:
                                continue
                            raise RuntimePreparationDeferred(
                                "Runtime terminal delivery is still settling; retry workspace preparation"
                            )
                    opened = self.client.open_runtime(
                        payload,
                        previous_lease_token=(
                            str(previous.get("lease_token"))
                            if previous is not None and previous.get("lease_token")
                            else None
                        ),
                    )
                    required = {"runtime_id", "generation", "lease_token", "producer_epoch"}
                    if not isinstance(opened, dict) or not required.issubset(opened):
                        self.outbox.mark_degraded("invalid_open_response")
                        raise RuntimeOutboxError("Runtime open response is invalid")
                    if opened.get("producer_epoch") != self.outbox.producer_epoch:
                        self.outbox.mark_degraded("producer_epoch_mismatch")
                        raise RuntimeOutboxError("Runtime server returned a different producer epoch")
                    binding = {
                        "runtime_id": str(opened["runtime_id"]),
                        "generation": int(opened["generation"]),
                        "lease_token": str(opened["lease_token"]),
                        "provider_runtime_ref": identity.provider_runtime_ref,
                        "producer_epoch": self.outbox.producer_epoch,
                        "lease_renew_by": opened.get("lease_renew_by"),
                        "lease_expires_at": opened.get("lease_expires_at"),
                    }
                    if previous is not None and opened.get("reattached") is True:
                        if previous.get("terminal_retiring") is True:
                            binding["terminal_retiring"] = True
                        if previous.get("terminal_batch_prepared") is True:
                            binding["terminal_batch_prepared"] = True
                        if isinstance(previous.get("retiring_stream_counts"), dict):
                            binding["retiring_stream_counts"] = deepcopy(
                                previous["retiring_stream_counts"]
                            )
                        if isinstance(previous.get("inflight_stream_counts"), dict):
                            binding["inflight_stream_counts"] = deepcopy(
                                previous["inflight_stream_counts"]
                            )
                    if previous is not None and opened.get("reattached") is not True:
                        binding["quarantined"] = True
                        binding["quarantine_reason"] = "generation_continuity_unproven"
                        binding["quarantined_at"] = self.clock().isoformat()
                        installed_q = self.outbox.compare_and_set_runtime_binding(
                            identity.conversation_key,
                            binding,
                            expected_previous=previous,
                        )
                        if installed_q is None:
                            continue
                        self.outbox.mark_degraded("generation_changed_with_pending_events")
                        raise RuntimeOutboxError(
                            "Pending Runtime events cannot cross an unproven generation"
                        )
                    installed = self.outbox.compare_and_set_runtime_binding(
                        identity.conversation_key,
                        binding,
                        expected_previous=previous,
                        carry_terminal_retiring_on_reattach=opened.get("reattached") is True,
                    )
                    if installed is not None:
                        return installed
                    continue
            except (_StaleBindingRetry, RuntimeOutboxError):
                raise
            except Exception as exc:
                self._handle_transport_exception(exc)
                conflict_code = self._extract_conflict_code(exc)
                if conflict_code in PERMANENT_CONFLICT_REASON_BY_CODE:
                    if (
                        not require_pending
                        and not had_pending_before
                        and self.outbox.pending_count_for_conversation(identity.conversation_key) == 0
                    ):
                        live_after = self.outbox.runtime_binding(identity.conversation_key)
                        if previous is None and live_after is None:
                            raise
                        if (
                            previous is not None
                            and isinstance(live_after, dict)
                            and live_after.get("runtime_id") == previous.get("runtime_id")
                            and live_after.get("generation") == previous.get("generation")
                        ):
                            raise
                    try:
                        self._quarantine_permanent_conflict(
                            identity,
                            previous=previous,
                            conflict_code=conflict_code,
                            expected_unopened=previous is None,
                            expected_runtime_id=(
                                str(previous["runtime_id"])
                                if isinstance(previous, dict) and previous.get("runtime_id") is not None
                                else None
                            ),
                            expected_generation=(
                                int(previous["generation"])
                                if isinstance(previous, dict) and isinstance(previous.get("generation"), int)
                                else None
                            ),
                        )
                    except _StaleConflictSuperseded:
                        if require_pending:
                            if callable(snap_open_fn):
                                if not snap_open_fn(
                                    identity.conversation_key,
                                    max_entry_seq=eff_max_entry_seq,
                                )[1]:
                                    raise _StaleBindingRetry(
                                        "Pending entries drained during open conflict"
                                    ) from None
                            elif self.outbox.pending_count_for_conversation(identity.conversation_key) == 0:
                                raise _StaleBindingRetry(
                                    "Pending entries drained during open conflict"
                                ) from None
                        continue
                raise

    def _renewal_due(self, binding: dict[str, Any]) -> bool:
        raw = binding.get("lease_renew_by")
        if not isinstance(raw, str) or not raw.strip():
            return False
        try:
            renew_by = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return True
        if renew_by.tzinfo is None:
            return True
        return renew_by <= self.clock()

    @staticmethod
    def _extract_conflict_code(exc: Exception) -> str | None:
        response = getattr(exc, "response", None)
        if getattr(response, "status_code", None) != 409:
            return None
        try:
            payload = response.json()
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        detail = payload.get("detail")
        if isinstance(detail, dict) and isinstance(detail.get("code"), str):
            return detail["code"].strip() or None
        if isinstance(payload.get("code"), str):
            return payload["code"].strip() or None
        return None

    def _quarantine_permanent_conflict(
        self,
        identity: RuntimeConversationIdentity,
        *,
        previous: dict[str, Any] | None,
        conflict_code: str,
        expected_unopened: bool = False,
        expected_runtime_id: str | None = None,
        expected_generation: int | None = None,
        rejected_stream_id: str | None = None,
        rejected_canonical_by_seq: dict[int, str] | None = None,
    ) -> None:
        reason = PERMANENT_CONFLICT_REASON_BY_CODE.get(conflict_code)
        if reason is None:
            return
        now_utc = self.clock()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            now_utc = now_utc.astimezone(timezone.utc)
        latest_obs = self.outbox.latest_pending_observed_at(identity.conversation_key)
        effective_qat = min(now_utc, latest_obs) if latest_obs is not None else now_utc
        binding = {
            "runtime_id": (
                str(previous["runtime_id"])
                if isinstance(previous, dict) and previous.get("runtime_id") is not None
                else None
            ),
            "generation": (
                int(previous["generation"])
                if isinstance(previous, dict) and isinstance(previous.get("generation"), int)
                else 0
            ),
            "lease_token": "",
            "provider_runtime_ref": identity.provider_runtime_ref,
            "producer_epoch": self.outbox.producer_epoch,
            "quarantined": True,
            "quarantine_reason": reason,
            "quarantined_at": effective_qat.isoformat(),
        }
        self.outbox.quarantine_permanent_conflict(
            identity.conversation_key,
            binding,
            reason=reason,
            now_utc=now_utc,
            expected_unopened=expected_unopened,
            expected_runtime_id=expected_runtime_id,
            expected_generation=expected_generation,
            rejected_stream_id=rejected_stream_id,
            rejected_canonical_by_seq=rejected_canonical_by_seq,
            derive_quarantined_at_from_queue=True,
        )
        raise RuntimeConflictQuarantined(
            f"Pending Runtime events quarantined due to permanent server conflict ({conflict_code})"
        )

    def _handle_transport_exception(self, exc: Exception) -> None:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        if status_code in {404, 426} and callable(self.unsupported_callback):
            self.unsupported_callback(int(status_code))
