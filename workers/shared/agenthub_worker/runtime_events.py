from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import RLock
from typing import Any
from uuid import uuid4


STATE_VERSION = 1
MAX_QUARANTINE_ARCHIVE_BYTES = 262_144
QUARANTINE_DEGRADED_REASONS = frozenset(
    {
        "generation_continuity_unproven",
        "generation_changed_with_pending_events",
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


class RuntimeOutboxError(RuntimeError):
    pass


class RuntimeOutboxFull(RuntimeOutboxError):
    pass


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


def _synchronized(method: Any) -> Any:
    @wraps(method)
    def guarded(self: "RuntimeEventOutbox", *args: Any, **kwargs: Any) -> Any:
        with self._state_lock:
            return method(self, *args, **kwargs)

    return guarded


class RuntimeEventOutbox:
    def __init__(self, root: Path, *, bounds: RuntimeOutboxBounds = RuntimeOutboxBounds()) -> None:
        self._state_lock = RLock()
        self.root = Path(root)
        self.bounds = bounds
        self.state_path = self.root / "outbox-v1.json"
        self.lock_path = self.root / "outbox-v1.lock"
        self.quarantine_archive_path = self.root / "quarantine-archive-v1.jsonl"
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.root.chmod(0o700)
        except OSError:
            pass
        self._lock_handle = self.lock_path.open("a+b")
        self._acquire_lock()
        self._closed = False
        self._read_only = False
        self._degraded_reason: str | None = None
        self.producer_epoch = str(uuid4())
        self._state: dict[str, Any] = self._empty_state()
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
            except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
                self._read_only = True
                self._degraded_reason = "state_corrupt"
                return
        self._state["previous_producer_epoch"] = self._state.get("producer_epoch")
        self._state["producer_epoch"] = self.producer_epoch
        self._state["streams"] = {}
        for entry in self._state["entries"]:
            entry["assignment"] = None
        self._persist(self._state)

    @property
    @_synchronized
    def pending_count(self) -> int:
        return len(self._state["entries"])

    @_synchronized
    def enqueue(
        self,
        conversation_key: str,
        stream_id: str,
        event: dict[str, Any],
    ) -> None:
        self._ensure_writable()
        conversation_key = conversation_key.strip()
        stream_id = stream_id.strip()
        if not conversation_key or not stream_id:
            raise ValueError("Runtime outbox conversation and stream identities are required")
        event_copy = deepcopy(event)
        required = {"event_id", "event_type", "source", "payload_schema", "payload"}
        if not required.issubset(event_copy) or not str(event_copy.get("event_id") or "").strip():
            raise ValueError("Runtime outbox event envelope is incomplete")
        if len(_canonical_bytes(event_copy)) > self.bounds.max_event_bytes:
            self._degrade_and_raise("event_bound")
        if len(self._state["entries"]) >= self.bounds.max_events:
            self._degrade_and_raise("event_count_bound")
        candidate = deepcopy(self._state)
        candidate["entries"].append(
            {
                "conversation_key": conversation_key,
                "stream_id": stream_id,
                "event": event_copy,
                "assignment": None,
            }
        )
        self._persist_candidate(candidate)

    @_synchronized
    def prepare_batch(
        self,
        conversation_key: str,
        stream_id: str,
        *,
        max_events: int,
        max_bytes: int,
    ) -> dict[str, Any] | None:
        self._ensure_writable()
        if max_events < 1 or max_bytes < 256:
            raise ValueError("Runtime batch bounds are invalid")
        matching = [
            entry
            for entry in self._state["entries"]
            if entry["conversation_key"] == conversation_key and entry["stream_id"] == stream_id
        ]
        if not matching:
            return None
        assigned = [
            entry
            for entry in matching
            if isinstance(entry.get("assignment"), dict)
            and entry["assignment"].get("producer_epoch") == self.producer_epoch
        ]
        if not assigned:
            candidate = deepcopy(self._state)
            candidate_matching = [
                entry
                for entry in candidate["entries"]
                if entry["conversation_key"] == conversation_key and entry["stream_id"] == stream_id
            ]
            stream_key = self._stream_key(conversation_key, stream_id)
            next_seq = int(candidate["streams"].get(stream_key, 1))
            selected: list[dict[str, Any]] = []
            selected_bytes = 0
            for entry in candidate_matching:
                if len(selected) >= max_events:
                    break
                event_bytes = len(_canonical_bytes(entry["event"]))
                if selected and selected_bytes + event_bytes > max_bytes:
                    break
                if not selected and event_bytes > max_bytes:
                    self._degrade_and_raise("server_batch_bound")
                entry["assignment"] = {
                    "producer_epoch": self.producer_epoch,
                    "seq": next_seq,
                }
                next_seq += 1
                selected_bytes += event_bytes
                selected.append(entry)
            candidate["streams"][stream_key] = next_seq
            self._persist_candidate(candidate)
            assigned = selected
        assigned.sort(key=lambda entry: int(entry["assignment"]["seq"]))
        events: list[dict[str, Any]] = []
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
    ) -> None:
        self._ensure_writable()
        if producer_epoch != self.producer_epoch or acked_through < 0:
            return
        candidate = deepcopy(self._state)
        candidate["entries"] = [
            entry
            for entry in candidate["entries"]
            if not (
                entry["conversation_key"] == conversation_key
                and entry["stream_id"] == stream_id
                and isinstance(entry.get("assignment"), dict)
                and entry["assignment"].get("producer_epoch") == producer_epoch
                and int(entry["assignment"].get("seq", 0)) <= acked_through
            )
        ]
        self._persist_candidate(candidate)

    @_synchronized
    def pending_streams(self) -> list[tuple[str, str]]:
        return sorted(
            {
                (str(entry["conversation_key"]), str(entry["stream_id"]))
                for entry in self._state["entries"]
            }
        )

    @_synchronized
    def set_runtime_binding(self, conversation_key: str, binding: dict[str, Any]) -> None:
        self._ensure_writable()
        required = {"runtime_id", "generation", "lease_token", "provider_runtime_ref"}
        if not required.issubset(binding):
            raise ValueError("Runtime binding is incomplete")
        candidate = deepcopy(self._state)
        candidate["bindings"][conversation_key] = deepcopy(binding)
        self._persist_candidate(candidate)

    @_synchronized
    def runtime_binding(self, conversation_key: str) -> dict[str, Any] | None:
        binding = self._state["bindings"].get(conversation_key)
        return deepcopy(binding) if isinstance(binding, dict) else None

    @_synchronized
    def set_conversation_identity(self, identity: RuntimeConversationIdentity) -> None:
        self._ensure_writable()
        candidate = deepcopy(self._state)
        candidate["identities"][identity.conversation_key] = identity.to_dict()
        self._persist_candidate(candidate)

    @_synchronized
    def ensure_conversation_identity(self, identity: RuntimeConversationIdentity) -> None:
        """Preparation may reuse an identity, never retarget pending events."""
        previous = self._state["identities"].get(identity.conversation_key)
        if previous is not None and previous != identity.to_dict():
            raise RuntimeOutboxError("Runtime preparation cannot replace an existing conversation identity")
        if previous is None:
            self.set_conversation_identity(identity)

    @_synchronized
    def pending_identities(self) -> list[RuntimeConversationIdentity]:
        keys = {str(entry["conversation_key"]) for entry in self._state["entries"]}
        identities: list[RuntimeConversationIdentity] = []
        for key in sorted(keys):
            value = self._state["identities"].get(key)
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
        self._degraded_reason = reason[:64]
        if self._read_only:
            return
        candidate = deepcopy(self._state)
        candidate["degraded_reason"] = self._degraded_reason
        try:
            self._persist(candidate)
        except (OSError, RuntimeOutboxError):
            return
        self._state = candidate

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

        bindings = self._state.get("bindings", {})
        expired_keys: list[str] = []
        for key in sorted(bindings):
            binding = bindings.get(key)
            if not isinstance(binding, dict) or binding.get("quarantined") is not True:
                continue
            ts = _parse_iso_utc(binding.get("quarantined_at")) or _parse_iso_utc(binding.get("lease_expires_at"))
            if grace_seconds <= 0:
                expired_keys.append(key)
            elif ts is not None and (effective_now - ts).total_seconds() >= grace_seconds:
                expired_keys.append(key)

        candidate = deepcopy(self._state)
        audit_records: list[dict[str, Any]] = []
        archived_at_iso = effective_now.isoformat()
        for key in expired_keys:
            binding = candidate["bindings"].get(key) or {}
            matching_entries = [
                entry for entry in candidate["entries"] if entry.get("conversation_key") == key
            ]
            for entry in matching_entries:
                stream_id = str(entry.get("stream_id") or "")
                if stream_id:
                    candidate["streams"].pop(self._stream_key(key, stream_id), None)
            candidate["entries"] = [
                entry for entry in candidate["entries"] if entry.get("conversation_key") != key
            ]
            candidate["bindings"].pop(key, None)
            if not any(entry.get("conversation_key") == key for entry in candidate["entries"]):
                candidate["identities"].pop(key, None)
            audit_records.append(
                {
                    "conversation_key": str(key),
                    "runtime_id": binding.get("runtime_id"),
                    "generation": binding.get("generation"),
                    "quarantine_reason": str(
                        binding.get("quarantine_reason") or "generation_continuity_unproven"
                    ),
                    "dropped_event_count": len(matching_entries),
                    "archived_at": archived_at_iso,
                }
            )

        remaining_quarantined = any(
            isinstance(binding, dict) and binding.get("quarantined") is True
            for binding in candidate["bindings"].values()
        )
        archived_count = len(expired_keys)
        should_heal_degraded = not remaining_quarantined and (
            archived_count > 0 or self._degraded_reason in QUARANTINE_DEGRADED_REASONS
        )
        if archived_count == 0 and not should_heal_degraded:
            return 0

        if audit_records:
            self._append_quarantine_archive(audit_records)
        if should_heal_degraded:
            candidate["degraded_reason"] = None
        self._persist_candidate(candidate)
        if should_heal_degraded:
            self._degraded_reason = None
        return archived_count

    def _append_quarantine_archive(self, records: list[dict[str, Any]]) -> None:
        existing_lines: list[bytes] = []
        if self.quarantine_archive_path.is_file():
            try:
                raw_existing = self.quarantine_archive_path.read_bytes()
                existing_lines = [line + b"\n" for line in raw_existing.splitlines() if line.strip()]
            except OSError:
                existing_lines = []
        for record in records:
            encoded_line = _canonical_bytes(record) + b"\n"
            if len(encoded_line) <= MAX_QUARANTINE_ARCHIVE_BYTES:
                existing_lines.append(encoded_line)
        total_bytes = sum(len(line) for line in existing_lines)
        while total_bytes > MAX_QUARANTINE_ARCHIVE_BYTES and existing_lines:
            removed = existing_lines.pop(0)
            total_bytes -= len(removed)
        payload = b"".join(existing_lines)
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

    @_synchronized
    def close(self) -> None:
        if self._closed:
            return
        self._release_lock()
        self._lock_handle.close()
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
        self.mark_degraded(reason)
        raise RuntimeOutboxFull(f"Runtime outbox rejected an event at the {reason}")

    def _persist_candidate(self, candidate: dict[str, Any]) -> None:
        self._validate_state(candidate)
        if len(_canonical_bytes(candidate)) > self.bounds.max_disk_bytes:
            self._degrade_and_raise("disk_bound")
        try:
            self._persist(candidate)
        except OSError as exc:
            self._degraded_reason = "persistence_failure"
            raise RuntimeOutboxError("Runtime outbox could not persist its next state") from exc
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
            raise RuntimeOutboxError("Another worker process owns the Runtime outbox") from exc

    def _release_lock(self) -> None:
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

    def prepare(self, identity: RuntimeConversationIdentity) -> str:
        """Open through the existing durable producer without emitting events."""
        self.outbox.ensure_conversation_identity(identity)
        return str(self._ensure_open(identity)["runtime_id"])

    def enqueue(
        self,
        identity: RuntimeConversationIdentity,
        stream_id: str,
        event: dict[str, Any],
    ) -> None:
        self.outbox.set_conversation_identity(identity)
        self.outbox.enqueue(identity.conversation_key, stream_id, event)

    def flush(
        self,
        identity: RuntimeConversationIdentity,
        advertisement: dict[str, Any],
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
        pending_streams = [
            stream_id
            for conversation_key, stream_id in self.outbox.pending_streams()
            if conversation_key == identity.conversation_key
        ]
        if not pending_streams:
            return 0
        binding = self._ensure_open(identity)
        sent = 0
        batch_bound = min(int(limits["max_batch_bytes"]), 262_144)
        event_budget = batch_bound - 4096
        if event_budget < 256:
            self.outbox.mark_degraded("server_batch_bound")
            raise RuntimeOutboxError("Runtime server batch bound leaves no safe envelope budget")
        for stream_id in pending_streams:
            while True:
                batch = self.outbox.prepare_batch(
                    identity.conversation_key,
                    stream_id,
                    max_events=min(int(limits["max_events_per_batch"]), 100),
                    max_bytes=event_budget,
                )
                if batch is None:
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
                request = {
                    **batch,
                    "worker_id": self.worker_id,
                    "runtime_id": binding["runtime_id"],
                    "generation": binding["generation"],
                }
                if len(_canonical_bytes(request)) > batch_bound:
                    self.outbox.mark_degraded("server_batch_bound")
                    raise RuntimeOutboxError("Runtime batch exceeds the negotiated server bound")
                try:
                    response = self.client.publish_runtime_events(
                        request,
                        lease_token=binding["lease_token"],
                    )
                except Exception as exc:
                    self._handle_transport_exception(exc)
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
                self.outbox.acknowledge(
                    identity.conversation_key,
                    stream_id,
                    self.outbox.producer_epoch,
                    acked_through=acked_through,
                )
                sent += len(batch["events"])
        return sent

    @_synchronized
    def _ensure_open(self, identity: RuntimeConversationIdentity) -> dict[str, Any]:
        previous = self.outbox.runtime_binding(identity.conversation_key)
        if previous is not None and previous.get("quarantined") is True:
            self.outbox.mark_degraded("generation_continuity_unproven")
            raise RuntimeOutboxError(
                "Pending Runtime events are quarantined after an unproven generation change"
            )
        if (
            previous is not None
            and previous.get("producer_epoch") == self.outbox.producer_epoch
            and not self._renewal_due(previous)
        ):
            return previous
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
        try:
            opened = self.client.open_runtime(
                payload,
                previous_lease_token=(
                    str(previous.get("lease_token"))
                    if previous is not None and previous.get("lease_token")
                    else None
                ),
            )
        except Exception as exc:
            self._handle_transport_exception(exc)
            raise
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
        if previous is not None and opened.get("reattached") is not True:
            binding["quarantined"] = True
            binding["quarantine_reason"] = "generation_continuity_unproven"
            binding["quarantined_at"] = self.clock().isoformat()
            self.outbox.set_runtime_binding(identity.conversation_key, binding)
            self.outbox.mark_degraded("generation_changed_with_pending_events")
            raise RuntimeOutboxError("Pending Runtime events cannot cross an unproven generation")
        self.outbox.set_runtime_binding(identity.conversation_key, binding)
        return binding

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

    def _handle_transport_exception(self, exc: Exception) -> None:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        if status_code in {404, 426} and callable(self.unsupported_callback):
            self.unsupported_callback(int(status_code))
