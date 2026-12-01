from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import hashlib
import json
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.audit import write_event
from app.core.runtime_fabric import (
    CapabilityEvent,
    CapabilityState,
    FieldState,
    Reduction,
    RuntimeEvent,
    RuntimeProjection,
    TimelineItemEvent,
    TimelineItemState,
    expire_projection,
    reduce_capability,
    reduce_event,
    reduce_timeline_item,
)
from app.core.security import constant_time_equal, generate_token, hash_token
from app.models import (
    AgentSession,
    Event,
    RuntimeCapability,
    RuntimeConversation,
    RuntimeEventRecord,
    RuntimeInstance,
    RuntimeProjectionRecord,
    RuntimeStreamCursor,
    RuntimeWriterLease,
    Worker,
    new_id,
    utcnow,
)


STATE_SCHEMAS = {
    "execution.changed.v1": ("execution.changed", "execution", "execution", {"provider_structured"}),
    "attention.changed.v1": (
        "attention.changed",
        "attention_kind",
        "attention_kind",
        {"provider_structured"},
    ),
    "connectivity.changed.v1": (
        "connectivity.changed",
        "connectivity",
        "connectivity",
        {"runtime_heartbeat"},
    ),
    "health.changed.v1": ("health.changed", "health", "health", {"adapter_diagnostic"}),
}
CAPABILITY_SCHEMA = "capability.changed.v1"
TIMELINE_SCHEMA = "timeline.item.v1"
SERVER_CONTROL_SCHEMA = "server.control.v1"
SERVER_ATTENTION_ACK_SCHEMA = "server.attention_ack.v1"
CAPABILITY_REGISTRY = {
    "permission_events": "boolean",
    "runtime_heartbeat": "boolean",
    "timeline_revisions": "boolean",
}


@dataclass(frozen=True)
class RuntimeOpenCommand:
    space_id: str
    worker_id: str
    producer_epoch: str
    provider: str
    provider_scope_ref: str
    provider_conversation_ref: str
    provider_runtime_ref: str | None
    compat_session_id: str
    adapter_name: str
    adapter_version: str
    protocol_version: str
    mode: str
    open_idempotency_key: str
    previous_runtime_id: str | None = None
    previous_generation: int | None = None


@dataclass(frozen=True)
class RuntimeOpenResult:
    conversation_id: str
    runtime_id: str
    generation: int
    producer_epoch: str
    lease_token: str
    lease_revision: int
    lease_renew_by: datetime
    lease_expires_at: datetime
    projection_revision: int
    reattached: bool


@dataclass(frozen=True)
class RuntimeEventInput:
    seq: int
    event_id: str
    provider_event_id: str | None
    event_type: str
    source: str
    payload_schema: str
    provider_at: datetime | None
    observed_at: datetime | None
    payload: dict[str, Any]


@dataclass(frozen=True)
class RuntimeEventBatch:
    batch_id: str
    space_id: str
    worker_id: str
    runtime_id: str
    generation: int
    producer_epoch: str
    stream_id: str
    first_seq: int
    last_seq: int
    events: tuple[RuntimeEventInput, ...]


@dataclass(frozen=True)
class RuntimeEventBatchResult:
    status: str
    acked_through: int
    duplicate_sequences: tuple[int, ...]
    pending_sequences: tuple[int, ...]
    missing_sequences: tuple[int, ...]
    current_generation: int
    projection_revision: int


@dataclass(frozen=True)
class RuntimeFabricLimits:
    max_events_per_batch: int = 100
    max_event_bytes: int = 65_536
    max_batch_bytes: int = 262_144
    max_pending_events: int = 256
    max_pending_bytes: int = 1_048_576
    state_ttl_seconds: int = 90
    capability_ttl_seconds: int = 300
    provenance_skew_seconds: int = 86_400
    lease_renew_seconds: int = 180
    lease_ttl_seconds: int = 300


class RuntimeFabricError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class RuntimeFabricService:
    def __init__(
        self,
        db: Session,
        *,
        clock: Callable[[], datetime] = utcnow,
        token_factory: Callable[[str], str] = generate_token,
        token_deriver: Callable[[str], str] | None = None,
        limits: RuntimeFabricLimits = RuntimeFabricLimits(),
    ) -> None:
        self.db = db
        self.clock = clock
        self.token_factory = token_factory
        self.token_deriver = token_deriver
        self.limits = limits

    def open(
        self,
        command: RuntimeOpenCommand,
        *,
        previous_lease_token: str | None = None,
    ) -> RuntimeOpenResult:
        try:
            self._validate_open(command)
            worker = self.db.scalar(
                select(Worker).where(
                    Worker.space_id == command.space_id,
                    Worker.worker_id == command.worker_id,
                )
            )
            if worker is None:
                self._reject_open(command, "RUNTIME_WORKER_NOT_FOUND", "Worker is not registered in this space")
            compat_session = self.db.scalar(
                select(AgentSession).where(
                    AgentSession.space_id == command.space_id,
                    AgentSession.session_id == command.compat_session_id,
                )
            )
            if compat_session is None:
                self._reject_open(
                    command,
                    "RUNTIME_COMPAT_SESSION_NOT_FOUND",
                    "Compatibility session is not registered in this space",
                )
            if compat_session.worker_id != command.worker_id or compat_session.backend.lower() != command.provider.lower():
                self._reject_open(
                    command,
                    "RUNTIME_COMPAT_MAPPING_CONFLICT",
                    "Compatibility session does not match the authenticated worker and provider",
                )

            provider = command.provider.strip().lower()
            conversation = self.db.scalar(
                select(RuntimeConversation).where(
                    RuntimeConversation.space_id == command.space_id,
                    RuntimeConversation.provider == provider,
                    RuntimeConversation.provider_scope_ref == command.provider_scope_ref,
                    RuntimeConversation.provider_conversation_ref == command.provider_conversation_ref,
                )
            )
            compat_conversation = self.db.scalar(
                select(RuntimeConversation).where(
                    RuntimeConversation.space_id == command.space_id,
                    RuntimeConversation.compat_session_id == command.compat_session_id,
                )
            )
            if conversation is not None and compat_conversation is not None and conversation is not compat_conversation:
                self._reject_open(
                    command,
                    "RUNTIME_CONVERSATION_IDENTITY_CONFLICT",
                    "Provider and compatibility identities resolve to different conversations",
                )
            if conversation is None and compat_conversation is not None:
                compat_matches_provider = (
                    compat_conversation.provider == provider
                    and compat_conversation.provider_scope_ref == command.provider_scope_ref
                    and compat_conversation.provider_conversation_ref
                    == command.provider_conversation_ref
                )
                if compat_matches_provider:
                    # Under PostgreSQL READ COMMITTED, a concurrent opener can
                    # promote the compatibility row between the provider lookup
                    # and this compatibility lookup. Continue with the now-
                    # canonical row so the normal generation/idempotency checks
                    # decide the race.
                    conversation = compat_conversation
                else:
                    legacy_runtime = self.db.scalar(
                        select(RuntimeInstance).where(
                            RuntimeInstance.space_id == command.space_id,
                            RuntimeInstance.conversation_id == compat_conversation.conversation_id,
                            RuntimeInstance.lifecycle_state == "active",
                        )
                    )
                    can_adopt_legacy_shadow = (
                        compat_conversation.provider == provider
                        and legacy_runtime is not None
                        and legacy_runtime.adapter_name == "legacy-compat"
                        and legacy_runtime.owner_worker_id == command.worker_id
                    )
                    if not can_adopt_legacy_shadow:
                        self._reject_open(
                            command,
                            "RUNTIME_CONVERSATION_IDENTITY_CONFLICT",
                            "Compatibility identity is already bound to another provider conversation",
                        )
                    conversation = compat_conversation
                    # The synthetic legacy scope is deliberately conservative. Once
                    # the same authenticated worker proves the same compatibility
                    # session through a structured adapter, promote the canonical
                    # identity in place. The structured ref can intentionally be an
                    # opaque worker-local digest while legacy discovery still holds a
                    # local path;
                    # the legacy runtime is fenced below and its ledger stays intact.
                    conversation.provider_scope_ref = command.provider_scope_ref
                    conversation.provider_conversation_ref = command.provider_conversation_ref
            now = self.clock()
            if conversation is None:
                conversation = RuntimeConversation(
                    conversation_id=new_id("cnv"),
                    space_id=command.space_id,
                    provider=provider,
                    provider_scope_ref=command.provider_scope_ref,
                    provider_conversation_ref=command.provider_conversation_ref,
                    compat_session_id=command.compat_session_id,
                    active_generation=0,
                    projection_revision=0,
                    created_at=now,
                    updated_at=now,
                )
                self.db.add(conversation)
                self.db.flush()

            active_runtime = self.db.scalar(
                select(RuntimeInstance).where(
                    RuntimeInstance.space_id == command.space_id,
                    RuntimeInstance.conversation_id == conversation.conversation_id,
                    RuntimeInstance.lifecycle_state == "active",
                )
            )
            active_lease = (
                self.db.scalar(
                    select(RuntimeWriterLease).where(
                        RuntimeWriterLease.space_id == command.space_id,
                        RuntimeWriterLease.runtime_id == active_runtime.runtime_id,
                        RuntimeWriterLease.revoked_at.is_(None),
                    )
                )
                if active_runtime is not None
                else None
            )
            same_runtime_evidence = (
                active_runtime is not None
                and active_runtime.owner_worker_id == command.worker_id
                and active_runtime.provider_runtime_ref == command.provider_runtime_ref
            )
            same_epoch = (
                same_runtime_evidence
                and active_lease is not None
                and active_lease.owner_producer_epoch == command.producer_epoch
                and active_lease.expires_at > now
            )
            open_key_hash = hash_token(command.open_idempotency_key)
            same_open_request = (
                same_epoch
                and active_lease is not None
                and constant_time_equal(
                    active_lease.open_idempotency_key_hash,
                    open_key_hash,
                )
            )
            current_token_proven = (
                active_lease is not None
                and previous_lease_token is not None
                and constant_time_equal(active_lease.token_hash, hash_token(previous_lease_token))
            )
            previous_revision_lease = (
                self.db.scalar(
                    select(RuntimeWriterLease).where(
                        RuntimeWriterLease.space_id == command.space_id,
                        RuntimeWriterLease.runtime_id == active_runtime.runtime_id,
                        RuntimeWriterLease.lease_revision == active_lease.lease_revision - 1,
                        RuntimeWriterLease.token_hash == hash_token(previous_lease_token),
                        RuntimeWriterLease.revoked_at.is_not(None),
                    )
                )
                if (
                    same_open_request
                    and active_runtime is not None
                    and active_lease is not None
                    and active_lease.lease_revision > 1
                    and previous_lease_token is not None
                )
                else None
            )
            lost_open_response_proven = (
                previous_revision_lease is not None
                and (
                    (
                        previous_revision_lease.revocation_reason == "lease_renewal"
                        and previous_revision_lease.owner_producer_epoch == command.producer_epoch
                    )
                    or (
                        previous_revision_lease.revocation_reason == "producer_reattach"
                        and command.previous_runtime_id == active_runtime.runtime_id
                        and command.previous_generation == active_runtime.generation
                    )
                )
            )
            proven_reattach = (
                same_runtime_evidence
                and active_lease is not None
                and command.previous_runtime_id == active_runtime.runtime_id
                and command.previous_generation == active_runtime.generation
                and previous_lease_token is not None
                and constant_time_equal(active_lease.token_hash, hash_token(previous_lease_token))
                and active_lease.expires_at > now
            )

            if same_open_request and (
                previous_lease_token is None or lost_open_response_proven
            ):
                assert active_runtime is not None
                assert active_lease is not None
                lease_token = self._derive_lease_token(
                    command,
                    active_runtime,
                    active_lease.lease_revision,
                )
                if lease_token is None or not constant_time_equal(
                    active_lease.token_hash,
                    hash_token(lease_token),
                ):
                    self._reject_open(
                        command,
                        "RUNTIME_OPEN_REPLAY_UNAVAILABLE",
                        "Runtime open replay cannot recover the active writer lease",
                    )
                active_runtime.last_seen_at = now
                self.db.commit()
                projection = self.db.get(RuntimeProjectionRecord, conversation.conversation_id)
                assert projection is not None
                return self._open_result(
                    conversation,
                    active_runtime,
                    active_lease,
                    lease_token,
                    projection,
                    reattached=True,
                )

            if same_epoch and not current_token_proven:
                self._reject_open(
                    command,
                    "RUNTIME_LEASE_INVALID",
                    "The current writer lease is required to renew this runtime",
                )

            if (same_epoch and current_token_proven) or proven_reattach:
                assert active_runtime is not None
                assert active_lease is not None
                active_runtime.last_seen_at = now
                active_lease.revoked_at = now
                active_lease.revocation_reason = (
                    "lease_renewal" if same_epoch else "producer_reattach"
                )
                lease, lease_token = self._issue_lease(
                    command,
                    conversation,
                    active_runtime,
                    now,
                )
                self.db.commit()
                projection = self.db.get(RuntimeProjectionRecord, conversation.conversation_id)
                assert projection is not None
                return self._open_result(
                    conversation,
                    active_runtime,
                    lease,
                    lease_token,
                    projection,
                    reattached=True,
                )

            terminal_runtime = (
                self.db.scalar(
                    select(RuntimeInstance).where(
                        RuntimeInstance.space_id == command.space_id,
                        RuntimeInstance.conversation_id == conversation.conversation_id,
                        RuntimeInstance.runtime_id == command.previous_runtime_id,
                        RuntimeInstance.generation == command.previous_generation,
                        RuntimeInstance.owner_worker_id == command.worker_id,
                        RuntimeInstance.provider_runtime_ref == command.provider_runtime_ref,
                        RuntimeInstance.lifecycle_state == "terminal",
                    )
                )
                if command.previous_runtime_id is not None
                and command.previous_generation is not None
                and previous_lease_token is not None
                else None
            )
            terminal_proof = (
                self.db.scalar(
                    select(RuntimeWriterLease).where(
                        RuntimeWriterLease.space_id == command.space_id,
                        RuntimeWriterLease.runtime_id == terminal_runtime.runtime_id,
                        RuntimeWriterLease.owner_worker_id == command.worker_id,
                        RuntimeWriterLease.token_hash == hash_token(previous_lease_token),
                    )
                )
                if terminal_runtime is not None
                else None
            )
            if terminal_runtime is not None and terminal_proof is not None:
                replay_lease = self.db.scalar(
                    select(RuntimeWriterLease)
                    .where(
                        RuntimeWriterLease.space_id == command.space_id,
                        RuntimeWriterLease.runtime_id == terminal_runtime.runtime_id,
                        RuntimeWriterLease.owner_worker_id == command.worker_id,
                        RuntimeWriterLease.owner_producer_epoch == command.producer_epoch,
                        RuntimeWriterLease.open_idempotency_key_hash == open_key_hash,
                        RuntimeWriterLease.revocation_reason == "terminal_replay",
                    )
                    .order_by(RuntimeWriterLease.lease_revision.desc())
                )
                if replay_lease is None:
                    replay_lease, replay_token = self._issue_lease(
                        command,
                        conversation,
                        terminal_runtime,
                        now,
                    )
                    replay_lease.revoked_at = now
                    replay_lease.revocation_reason = "terminal_replay"
                else:
                    replay_token = self._derive_lease_token(
                        command,
                        terminal_runtime,
                        replay_lease.lease_revision,
                    )
                    if replay_token is None or not constant_time_equal(
                        replay_lease.token_hash,
                        hash_token(replay_token),
                    ):
                        self._reject_open(
                            command,
                            "RUNTIME_OPEN_REPLAY_UNAVAILABLE",
                            "Terminal replay proof cannot recover its bounded replay token",
                        )
                self.db.commit()
                projection = self.db.get(RuntimeProjectionRecord, conversation.conversation_id)
                assert projection is not None
                return self._open_result(
                    conversation,
                    terminal_runtime,
                    replay_lease,
                    replay_token,
                    projection,
                    reattached=True,
                )

            if active_runtime is not None:
                active_runtime.lifecycle_state = "fenced"
                active_runtime.fenced_at = now
                active_runtime.fence_reason = "continuity_unproven"
                if active_lease is not None:
                    active_lease.revoked_at = now
                    active_lease.revocation_reason = "generation_fenced"

            generation = conversation.active_generation + 1
            generation_update = self.db.execute(
                update(RuntimeConversation)
                .where(
                    RuntimeConversation.space_id == command.space_id,
                    RuntimeConversation.conversation_id == conversation.conversation_id,
                    RuntimeConversation.active_generation == conversation.active_generation,
                )
                .values(active_generation=generation, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if generation_update.rowcount != 1:
                raise RuntimeFabricError(
                    "RUNTIME_OPEN_CONFLICT",
                    "Conversation generation changed during runtime open",
                )
            runtime = RuntimeInstance(
                runtime_id=new_id("rtm"),
                space_id=command.space_id,
                conversation_id=conversation.conversation_id,
                generation=generation,
                owner_worker_id=command.worker_id,
                provider_runtime_ref=command.provider_runtime_ref,
                adapter_name=command.adapter_name,
                adapter_version=command.adapter_version,
                protocol_version=command.protocol_version,
                lifecycle_state="active",
                started_at=now,
                last_seen_at=now,
            )
            self.db.add(runtime)
            projection = self.db.get(RuntimeProjectionRecord, conversation.conversation_id)
            if projection is None:
                projection = RuntimeProjectionRecord(
                    conversation_id=conversation.conversation_id,
                    space_id=command.space_id,
                    runtime_id=runtime.runtime_id,
                    generation=generation,
                    revision=0,
                    created_at=now,
                    updated_at=now,
                )
                self.db.add(projection)
            else:
                self._reset_projection(projection, runtime, now)
            conversation.projection_revision = projection.revision
            lease, lease_token = self._issue_lease(command, conversation, runtime, now)
            self.db.commit()
            return self._open_result(
                conversation,
                runtime,
                lease,
                lease_token,
                projection,
                reattached=False,
            )
        except RuntimeFabricError:
            if self.db.in_transaction():
                self.db.rollback()
            raise
        except IntegrityError:
            self.db.rollback()
            self._reject_open(
                command,
                "RUNTIME_OPEN_CONFLICT",
                "A concurrent runtime open won this conversation",
            )
            raise AssertionError("unreachable")
        except OperationalError as exc:
            self.db.rollback()
            if "locked" in str(exc).lower():
                raise RuntimeFabricError(
                    "RUNTIME_OPEN_CONFLICT",
                    "A concurrent runtime open is still committing",
                ) from exc
            raise
        except Exception:
            self.db.rollback()
            raise

    def accept_events(
        self,
        batch: RuntimeEventBatch,
        *,
        lease_token: str,
        _attempt: int = 0,
    ) -> RuntimeEventBatchResult:
        try:
            runtime, conversation, projection, lease, replay_only = self._validate_event_authority(
                batch,
                lease_token,
            )
            canonical_events = self._validate_event_batch(batch, runtime)
            cursor = self.db.scalar(
                select(RuntimeStreamCursor).where(
                    RuntimeStreamCursor.space_id == batch.space_id,
                    RuntimeStreamCursor.runtime_id == batch.runtime_id,
                    RuntimeStreamCursor.producer_epoch == batch.producer_epoch,
                    RuntimeStreamCursor.stream_id == batch.stream_id,
                )
            )
            if replay_only:
                duplicate_sequences = []
                for event, (_, payload_sha256, _) in zip(
                    batch.events,
                    canonical_events,
                    strict=True,
                ):
                    if not self._classify_duplicate(
                        batch,
                        conversation.conversation_id,
                        event,
                        payload_sha256,
                    ):
                        self._reject_events(
                            batch,
                            "RUNTIME_GENERATION_FENCED",
                            "Terminal runtime accepts only an exact committed batch replay",
                        )
                    duplicate_sequences.append(event.seq)
                if cursor is None:
                    acked_through = batch.last_seq
                    pending: tuple[int, ...] = ()
                    missing: tuple[int, ...] = ()
                else:
                    acked_through = max(cursor.acked_through, batch.last_seq)
                    pending, missing = self._pending_state(cursor)
                return RuntimeEventBatchResult(
                    status="duplicate",
                    acked_through=acked_through,
                    duplicate_sequences=tuple(sorted(duplicate_sequences)),
                    pending_sequences=pending,
                    missing_sequences=missing,
                    current_generation=runtime.generation,
                    projection_revision=projection.revision,
                )
            if cursor is None:
                now = self.clock()
                cursor = RuntimeStreamCursor(
                    cursor_id=new_id("rsc"),
                    space_id=batch.space_id,
                    runtime_id=batch.runtime_id,
                    producer_epoch=batch.producer_epoch,
                    stream_id=batch.stream_id,
                    acked_through=0,
                    highest_seen=0,
                    pending_count=0,
                    pending_bytes=0,
                    cursor_revision=0,
                    created_at=now,
                    updated_at=now,
                )
                self.db.add(cursor)
                self.db.flush()
            if batch.last_seq - cursor.acked_through > self.limits.max_pending_events:
                acked_through = cursor.acked_through
                projection_revision = projection.revision
                generation = runtime.generation
                self.db.rollback()
                return RuntimeEventBatchResult(
                    status="resync_required",
                    acked_through=acked_through,
                    duplicate_sequences=(),
                    pending_sequences=(),
                    missing_sequences=(),
                    current_generation=generation,
                    projection_revision=projection_revision,
                )

            duplicate_sequences: list[int] = []
            accepted_rows: list[RuntimeEventRecord] = []
            received_at = self.clock()
            for event, (payload_json, payload_sha256, payload_bytes) in zip(
                batch.events,
                canonical_events,
                strict=True,
            ):
                duplicate = self._classify_duplicate(
                    batch,
                    conversation.conversation_id,
                    event,
                    payload_sha256,
                )
                if duplicate:
                    duplicate_sequences.append(event.seq)
                    continue
                expires_at = self._event_expiry(event, received_at)
                row = RuntimeEventRecord(
                    runtime_event_id=new_id("rte"),
                    producer_event_id=event.event_id,
                    space_id=batch.space_id,
                    conversation_id=conversation.conversation_id,
                    runtime_id=batch.runtime_id,
                    generation=batch.generation,
                    producer_epoch=batch.producer_epoch,
                    stream_id=batch.stream_id,
                    producer_seq=event.seq,
                    provider_event_id=event.provider_event_id,
                    event_type=event.event_type,
                    source=event.source,
                    payload_schema=event.payload_schema,
                    provider_at=event.provider_at,
                    observed_at=event.observed_at,
                    received_at=received_at,
                    expires_at=expires_at,
                    payload_json=payload_json,
                    payload_sha256=payload_sha256,
                    payload_bytes=payload_bytes,
                    clock_skewed=self._clock_skewed(event, received_at),
                    fold_status="pending_gap",
                )
                self.db.add(row)
                accepted_rows.append(row)

            if accepted_rows:
                self.db.flush()
            old_cursor_revision = cursor.cursor_revision
            new_highest_seen = max(
                cursor.highest_seen,
                *(event.seq for event in batch.events),
            )
            stream_rows = self.db.scalars(
                select(RuntimeEventRecord)
                .where(
                    RuntimeEventRecord.space_id == batch.space_id,
                    RuntimeEventRecord.runtime_id == batch.runtime_id,
                    RuntimeEventRecord.producer_epoch == batch.producer_epoch,
                    RuntimeEventRecord.stream_id == batch.stream_id,
                    RuntimeEventRecord.producer_seq > cursor.acked_through,
                )
                .order_by(RuntimeEventRecord.producer_seq)
            ).all()
            by_sequence: dict[int, RuntimeEventRecord | None] = {
                row.producer_seq: row for row in stream_rows
            }
            for sequence in duplicate_sequences:
                if sequence > cursor.acked_through:
                    by_sequence.setdefault(sequence, None)
            contiguous_rows: list[RuntimeEventRecord] = []
            next_sequence = cursor.acked_through + 1
            while next_sequence in by_sequence:
                row = by_sequence[next_sequence]
                if row is not None:
                    contiguous_rows.append(row)
                next_sequence += 1
            new_acked_through = next_sequence - 1

            if not accepted_rows and new_acked_through == cursor.acked_through:
                pending, missing = self._pending_state(cursor)
                return RuntimeEventBatchResult(
                    status="duplicate",
                    acked_through=cursor.acked_through,
                    duplicate_sequences=tuple(sorted(duplicate_sequences)),
                    pending_sequences=pending,
                    missing_sequences=missing,
                    current_generation=runtime.generation,
                    projection_revision=projection.revision,
                )

            domain_projection = self._load_domain_projection(projection, lease.owner_producer_epoch)
            domain_rows = [(row, self._domain_event(row)) for row in contiguous_rows]
            timeline_item_ids = {
                event.provider_item_id
                for _, event in domain_rows
                if isinstance(event, TimelineItemEvent)
            }
            timeline_winners = (
                self._load_timeline_winners(runtime, timeline_item_ids)
                if timeline_item_ids
                else {}
            )
            for row, domain_event in domain_rows:
                if isinstance(domain_event, CapabilityEvent):
                    reduction = reduce_capability(domain_projection, domain_event, now=received_at)
                elif isinstance(domain_event, TimelineItemEvent):
                    timeline_reduction = reduce_timeline_item(
                        timeline_winners.get(domain_event.provider_item_id),
                        domain_event,
                        generation=runtime.generation,
                        writer_producer_epoch=lease.owner_producer_epoch,
                    )
                    timeline_winners[domain_event.provider_item_id] = timeline_reduction.item
                    reduction = Reduction(
                        projection=(
                            replace(domain_projection, revision=domain_projection.revision + 1)
                            if timeline_reduction.decision == "applied"
                            else domain_projection
                        ),
                        decision=timeline_reduction.decision,
                    )
                else:
                    reduction = reduce_event(domain_projection, domain_event, now=received_at)
                if reduction.decision == "applied":
                    domain_projection = reduction.projection
                    row.fold_status = "folded"
                    row.projection_revision_applied = domain_projection.revision
                else:
                    row.fold_status = "no_projection_change"

            pending_rows = [
                row for row in stream_rows if row.producer_seq > new_acked_through
            ]
            pending_count = len(pending_rows)
            pending_bytes = sum(row.payload_bytes for row in pending_rows)
            if (
                pending_count > self.limits.max_pending_events
                or pending_bytes > self.limits.max_pending_bytes
            ):
                acked_through = cursor.acked_through
                projection_revision = projection.revision
                generation = runtime.generation
                self.db.rollback()
                return RuntimeEventBatchResult(
                    status="resync_required",
                    acked_through=acked_through,
                    duplicate_sequences=tuple(sorted(duplicate_sequences)),
                    pending_sequences=(),
                    missing_sequences=(),
                    current_generation=generation,
                    projection_revision=projection_revision,
                )

            old_projection_revision = projection.revision
            if domain_projection.revision != old_projection_revision:
                projection_values = self._projection_values(domain_projection, received_at)
                projection_update = self.db.execute(
                    update(RuntimeProjectionRecord)
                    .where(
                        RuntimeProjectionRecord.space_id == batch.space_id,
                        RuntimeProjectionRecord.conversation_id == conversation.conversation_id,
                        RuntimeProjectionRecord.revision == old_projection_revision,
                    )
                    .values(**projection_values)
                    .execution_options(synchronize_session=False)
                )
                if projection_update.rowcount != 1:
                    raise RuntimeFabricError(
                        "RUNTIME_PROJECTION_CONFLICT",
                        "Projection revision changed during event acceptance",
                    )
                conversation_update = self.db.execute(
                    update(RuntimeConversation)
                    .where(
                        RuntimeConversation.space_id == batch.space_id,
                        RuntimeConversation.conversation_id == conversation.conversation_id,
                        RuntimeConversation.projection_revision == old_projection_revision,
                    )
                    .values(
                        projection_revision=domain_projection.revision,
                        updated_at=received_at,
                    )
                    .execution_options(synchronize_session=False)
                )
                if conversation_update.rowcount != 1:
                    raise RuntimeFabricError(
                        "RUNTIME_PROJECTION_CONFLICT",
                        "Conversation projection revision changed during event acceptance",
                    )
                self._sync_capabilities(
                    domain_projection,
                    space_id=batch.space_id,
                    runtime_id=batch.runtime_id,
                    generation=batch.generation,
                    updated_at=received_at,
                )
            if domain_projection.execution.value in {
                "succeeded",
                "failed",
                "cancelled",
                "terminated",
            }:
                runtime.lifecycle_state = "terminal"
                runtime.ended_at = received_at
                runtime.terminal_reason = f"provider_{domain_projection.execution.value}"
                lease.revoked_at = received_at
                lease.revocation_reason = "runtime_terminal"

            cursor_update = self.db.execute(
                update(RuntimeStreamCursor)
                .where(
                    RuntimeStreamCursor.cursor_id == cursor.cursor_id,
                    RuntimeStreamCursor.cursor_revision == old_cursor_revision,
                )
                .values(
                    acked_through=new_acked_through,
                    highest_seen=new_highest_seen,
                    pending_count=pending_count,
                    pending_bytes=pending_bytes,
                    cursor_revision=old_cursor_revision + 1,
                    updated_at=received_at,
                )
                .execution_options(synchronize_session=False)
            )
            if cursor_update.rowcount != 1:
                raise RuntimeFabricError(
                    "RUNTIME_CURSOR_CONFLICT",
                    "Stream cursor revision changed during event acceptance",
                )
            if lease.revoked_at is None:
                lease.renew_by = received_at + timedelta(seconds=self.limits.lease_renew_seconds)
                lease.expires_at = received_at + timedelta(seconds=self.limits.lease_ttl_seconds)
            self.db.commit()
            self.db.expire_all()
            projection = self.db.get(RuntimeProjectionRecord, conversation.conversation_id)
            cursor = self.db.get(RuntimeStreamCursor, cursor.cursor_id)
            assert projection is not None
            assert cursor is not None
            pending, missing = self._pending_state(cursor)
            virtual_pending = tuple(
                sequence
                for sequence in sorted(duplicate_sequences)
                if sequence > cursor.acked_through
            )
            if virtual_pending:
                pending = tuple(sorted(set(pending) | set(virtual_pending)))
                missing = tuple(
                    sequence
                    for sequence in range(cursor.acked_through + 1, max(pending) + 1)
                    if sequence not in pending
                )
            return RuntimeEventBatchResult(
                status=(
                    "pending_gap"
                    if pending
                    else "duplicate"
                    if not accepted_rows
                    else "accepted"
                ),
                acked_through=cursor.acked_through,
                duplicate_sequences=tuple(sorted(duplicate_sequences)),
                pending_sequences=pending,
                missing_sequences=missing,
                current_generation=runtime.generation,
                projection_revision=projection.revision,
            )
        except RuntimeFabricError as exc:
            self.db.rollback()
            if exc.code in {"RUNTIME_PROJECTION_CONFLICT", "RUNTIME_CURSOR_CONFLICT"} and _attempt < 2:
                return self.accept_events(
                    batch,
                    lease_token=lease_token,
                    _attempt=_attempt + 1,
                )
            raise
        except IntegrityError:
            self.db.rollback()
            if _attempt < 2:
                return self.accept_events(
                    batch,
                    lease_token=lease_token,
                    _attempt=_attempt + 1,
                )
            raise RuntimeFabricError(
                "RUNTIME_INGEST_CONFLICT",
                "Concurrent event acceptance did not converge",
            )
        except OperationalError as exc:
            self.db.rollback()
            if "locked" in str(exc).lower() and _attempt < 2:
                return self.accept_events(
                    batch,
                    lease_token=lease_token,
                    _attempt=_attempt + 1,
                )
            raise
        except Exception:
            self.db.rollback()
            raise

    def record_server_state(
        self,
        *,
        space_id: str,
        compat_session_id: str,
        actor_id: str,
        field: str,
        value: str,
        source: str,
        request_id: str | None = None,
        _attempt: int = 0,
    ) -> bool:
        if (field, source) not in {
            ("control", "human_control"),
            ("attention_ack", "human_ack"),
        }:
            raise ValueError("Unsupported server-owned Runtime state mutation")
        try:
            conversation = self.db.scalar(
                select(RuntimeConversation).where(
                    RuntimeConversation.space_id == space_id,
                    RuntimeConversation.compat_session_id == compat_session_id,
                )
            )
            if conversation is None:
                return False
            projection = self.db.scalar(
                select(RuntimeProjectionRecord).where(
                    RuntimeProjectionRecord.space_id == space_id,
                    RuntimeProjectionRecord.conversation_id == conversation.conversation_id,
                )
            )
            if projection is None:
                return False
            runtime = self.db.scalar(
                select(RuntimeInstance).where(
                    RuntimeInstance.space_id == space_id,
                    RuntimeInstance.runtime_id == projection.runtime_id,
                    RuntimeInstance.generation == projection.generation,
                    RuntimeInstance.lifecycle_state == "active",
                )
            )
            if runtime is None:
                return False
            lease = self.db.scalar(
                select(RuntimeWriterLease).where(
                    RuntimeWriterLease.space_id == space_id,
                    RuntimeWriterLease.runtime_id == runtime.runtime_id,
                    RuntimeWriterLease.revoked_at.is_(None),
                )
            )
            writer_epoch = lease.owner_producer_epoch if lease is not None else "server"
            now = self.clock()
            stream_id = f"server-{field}"
            sequence = (
                self.db.scalar(
                    select(func.max(RuntimeEventRecord.producer_seq)).where(
                        RuntimeEventRecord.space_id == space_id,
                        RuntimeEventRecord.runtime_id == runtime.runtime_id,
                        RuntimeEventRecord.producer_epoch == "server",
                        RuntimeEventRecord.stream_id == stream_id,
                    )
                )
                or 0
            ) + 1
            event_id = new_id("rte")
            domain_event = RuntimeEvent(
                event_id=event_id,
                generation=runtime.generation,
                producer_epoch="server",
                stream_id=stream_id,
                producer_seq=sequence,
                field=field,
                value=value,
                source=source,
                received_at=now,
                observed_at=now,
                valid_until=now + timedelta(seconds=self.limits.state_ttl_seconds),
                request_id=request_id,
            )
            domain_projection = self._load_domain_projection(projection, writer_epoch)
            if field == "control" and domain_projection.control.value == value:
                return False
            if field == "attention_ack" and (
                domain_projection.attention_kind.value == "none"
                or domain_projection.attention_ack.value != "unseen"
                or domain_projection.attention_kind.request_id != request_id
            ):
                return False
            reduction = reduce_event(domain_projection, domain_event, now=now)
            if reduction.decision != "applied":
                raise RuntimeFabricError(
                    "RUNTIME_SERVER_STATE_REJECTED",
                    f"Server-owned state mutation was rejected: {reduction.decision}",
                )
            payload = {field: value}
            if request_id is not None:
                payload["request_id"] = request_id
            payload_json = json.dumps(payload, separators=(",", ":"), sort_keys=True)
            self.db.add(
                RuntimeEventRecord(
                    runtime_event_id=event_id,
                    producer_event_id=f"server-{new_id('evt')}",
                    space_id=space_id,
                    conversation_id=conversation.conversation_id,
                    runtime_id=runtime.runtime_id,
                    generation=runtime.generation,
                    producer_epoch="server",
                    stream_id=stream_id,
                    producer_seq=sequence,
                    provider_event_id=None,
                    event_type=f"{field}.changed",
                    source=source,
                    payload_schema=(
                        SERVER_CONTROL_SCHEMA
                        if field == "control"
                        else SERVER_ATTENTION_ACK_SCHEMA
                    ),
                    provider_at=None,
                    observed_at=now,
                    received_at=now,
                    expires_at=domain_event.valid_until,
                    payload_json=payload_json,
                    payload_sha256=hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
                    payload_bytes=len(payload_json.encode("utf-8")),
                    fold_status="folded",
                    projection_revision_applied=reduction.projection.revision,
                )
            )
            old_revision = projection.revision
            projection_update = self.db.execute(
                update(RuntimeProjectionRecord)
                .where(
                    RuntimeProjectionRecord.space_id == space_id,
                    RuntimeProjectionRecord.conversation_id == conversation.conversation_id,
                    RuntimeProjectionRecord.revision == old_revision,
                )
                .values(**self._projection_values(reduction.projection, now))
                .execution_options(synchronize_session=False)
            )
            conversation_update = self.db.execute(
                update(RuntimeConversation)
                .where(
                    RuntimeConversation.space_id == space_id,
                    RuntimeConversation.conversation_id == conversation.conversation_id,
                    RuntimeConversation.projection_revision == old_revision,
                )
                .values(
                    projection_revision=reduction.projection.revision,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if projection_update.rowcount != 1 or conversation_update.rowcount != 1:
                raise RuntimeFabricError(
                    "RUNTIME_PROJECTION_CONFLICT",
                    "Projection changed during server-owned mutation",
                )
            write_event(
                self.db,
                space_id=space_id,
                actor_type="user",
                actor_id=actor_id,
                source_type="runtime",
                source_id=conversation.conversation_id,
                event_type="runtime.server_state.changed",
                payload={
                    "runtime_id": runtime.runtime_id,
                    "generation": runtime.generation,
                    "field": field,
                    "value": value,
                    "request_id": request_id,
                },
            )
            self.db.flush()
            return True
        except RuntimeFabricError as exc:
            self.db.rollback()
            self.db.expire_all()
            if exc.code == "RUNTIME_PROJECTION_CONFLICT" and _attempt < 2:
                return self.record_server_state(
                    space_id=space_id,
                    compat_session_id=compat_session_id,
                    actor_id=actor_id,
                    field=field,
                    value=value,
                    source=source,
                    request_id=request_id,
                    _attempt=_attempt + 1,
                )
            raise
        except IntegrityError:
            self.db.rollback()
            self.db.expire_all()
            if _attempt < 2:
                return self.record_server_state(
                    space_id=space_id,
                    compat_session_id=compat_session_id,
                    actor_id=actor_id,
                    field=field,
                    value=value,
                    source=source,
                    request_id=request_id,
                    _attempt=_attempt + 1,
                )
            raise RuntimeFabricError(
                "RUNTIME_SERVER_STATE_CONFLICT",
                "Concurrent server-owned state mutation did not converge",
            )
        except OperationalError as exc:
            self.db.rollback()
            self.db.expire_all()
            if "locked" in str(exc).lower() and _attempt < 2:
                return self.record_server_state(
                    space_id=space_id,
                    compat_session_id=compat_session_id,
                    actor_id=actor_id,
                    field=field,
                    value=value,
                    source=source,
                    request_id=request_id,
                    _attempt=_attempt + 1,
                )
            raise
        except Exception:
            self.db.rollback()
            raise

    def expire_due(
        self,
        *,
        now: datetime | None = None,
        limit: int = 100,
        space_id: str | None = None,
        conversation_id: str | None = None,
        _attempt: int = 0,
    ) -> int:
        effective_now = now or self.clock()
        if limit < 1 or limit > 1000:
            raise ValueError("expiry limit must be between 1 and 1000")
        try:
            query = select(RuntimeProjectionRecord).where(
                RuntimeProjectionRecord.next_expiry_at.is_not(None),
                RuntimeProjectionRecord.next_expiry_at <= effective_now,
            )
            if space_id is not None:
                query = query.where(RuntimeProjectionRecord.space_id == space_id)
            if conversation_id is not None:
                query = query.where(
                    RuntimeProjectionRecord.conversation_id == conversation_id
                )
            projections = self.db.scalars(
                query
                .order_by(
                    RuntimeProjectionRecord.next_expiry_at,
                    RuntimeProjectionRecord.conversation_id,
                )
                .limit(limit)
            ).all()
            changed = 0
            for projection in projections:
                lease = self.db.scalar(
                    select(RuntimeWriterLease).where(
                        RuntimeWriterLease.space_id == projection.space_id,
                        RuntimeWriterLease.runtime_id == projection.runtime_id,
                        RuntimeWriterLease.revoked_at.is_(None),
                    )
                )
                writer_epoch = lease.owner_producer_epoch if lease is not None else "server"
                domain_projection = self._load_domain_projection(projection, writer_epoch)
                reduction = expire_projection(domain_projection, now=effective_now)
                if reduction.decision != "expired":
                    continue
                values = self._projection_values(reduction.projection, effective_now)
                result = self.db.execute(
                    update(RuntimeProjectionRecord)
                    .where(
                        RuntimeProjectionRecord.space_id == projection.space_id,
                        RuntimeProjectionRecord.conversation_id == projection.conversation_id,
                        RuntimeProjectionRecord.revision == projection.revision,
                    )
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount != 1:
                    raise RuntimeFabricError(
                        "RUNTIME_PROJECTION_CONFLICT",
                        "Projection revision changed during expiry",
                    )
                conversation_result = self.db.execute(
                    update(RuntimeConversation)
                    .where(
                        RuntimeConversation.space_id == projection.space_id,
                        RuntimeConversation.conversation_id == projection.conversation_id,
                        RuntimeConversation.projection_revision == projection.revision,
                    )
                    .values(
                        projection_revision=reduction.projection.revision,
                        updated_at=effective_now,
                    )
                    .execution_options(synchronize_session=False)
                )
                if conversation_result.rowcount != 1:
                    raise RuntimeFabricError(
                        "RUNTIME_PROJECTION_CONFLICT",
                        "Conversation revision changed during expiry",
                    )
                self._sync_capabilities(
                    reduction.projection,
                    space_id=projection.space_id,
                    runtime_id=projection.runtime_id,
                    generation=projection.generation,
                    updated_at=effective_now,
                )
                write_event(
                    self.db,
                    space_id=projection.space_id,
                    actor_type="system",
                    actor_id="runtime-expiry",
                    source_type="runtime",
                    source_id=projection.conversation_id,
                    event_type="runtime.projection.expired",
                    payload={
                        "conversation_id": projection.conversation_id,
                        "runtime_id": projection.runtime_id,
                        "generation": projection.generation,
                        "from_revision": projection.revision,
                        "to_revision": reduction.projection.revision,
                    },
                )
                changed += 1
            self.db.commit()
            self.db.expire_all()
            return changed
        except RuntimeFabricError as exc:
            self.db.rollback()
            self.db.expire_all()
            if exc.code == "RUNTIME_PROJECTION_CONFLICT" and _attempt < 2:
                return self.expire_due(
                    now=effective_now,
                    limit=limit,
                    space_id=space_id,
                    conversation_id=conversation_id,
                    _attempt=_attempt + 1,
                )
            raise
        except Exception:
            self.db.rollback()
            raise

    def _validate_event_authority(
        self,
        batch: RuntimeEventBatch,
        lease_token: str,
    ) -> tuple[
        RuntimeInstance,
        RuntimeConversation,
        RuntimeProjectionRecord,
        RuntimeWriterLease,
        bool,
    ]:
        runtime = self.db.scalar(
            select(RuntimeInstance).where(
                RuntimeInstance.space_id == batch.space_id,
                RuntimeInstance.runtime_id == batch.runtime_id,
            )
        )
        if runtime is None:
            self._reject_events(batch, "RUNTIME_NOT_FOUND", "Runtime is not registered in this space")
        assert runtime is not None
        if runtime.owner_worker_id != batch.worker_id:
            self._reject_events(
                batch,
                "RUNTIME_LEASE_OWNER_MISMATCH",
                "Worker does not own this runtime generation",
            )
        if runtime.generation != batch.generation:
            self._reject_events(
                batch,
                "RUNTIME_GENERATION_FENCED",
                "Runtime generation is not active",
            )
        replay_only = runtime.lifecycle_state == "terminal"
        if runtime.lifecycle_state not in {"active", "terminal"}:
            self._reject_events(
                batch,
                "RUNTIME_GENERATION_FENCED",
                "Runtime generation is not active",
            )
        if replay_only:
            lease = self.db.scalar(
                select(RuntimeWriterLease).where(
                    RuntimeWriterLease.space_id == batch.space_id,
                    RuntimeWriterLease.runtime_id == batch.runtime_id,
                    RuntimeWriterLease.token_hash == hash_token(lease_token),
                    RuntimeWriterLease.revocation_reason.in_(
                        ("runtime_terminal", "terminal_replay")
                    ),
                )
            )
        else:
            lease = self.db.scalar(
                select(RuntimeWriterLease).where(
                    RuntimeWriterLease.space_id == batch.space_id,
                    RuntimeWriterLease.runtime_id == batch.runtime_id,
                    RuntimeWriterLease.revoked_at.is_(None),
                )
            )
        if lease is None or not constant_time_equal(lease.token_hash, hash_token(lease_token)):
            self._reject_events(batch, "RUNTIME_LEASE_INVALID", "Runtime writer lease is invalid")
        assert lease is not None
        now = self.clock()
        if not replay_only and lease.expires_at <= now:
            self._reject_events(batch, "RUNTIME_LEASE_EXPIRED", "Runtime writer lease has expired")
        if lease.owner_producer_epoch != batch.producer_epoch:
            self._reject_events(
                batch,
                "RUNTIME_PRODUCER_EPOCH_FENCED",
                "Producer epoch does not own this writer lease",
            )
        conversation = self.db.scalar(
            select(RuntimeConversation).where(
                RuntimeConversation.space_id == batch.space_id,
                RuntimeConversation.conversation_id == runtime.conversation_id,
            )
        )
        projection = self.db.scalar(
            select(RuntimeProjectionRecord).where(
                RuntimeProjectionRecord.space_id == batch.space_id,
                RuntimeProjectionRecord.conversation_id == runtime.conversation_id,
            )
        )
        assert conversation is not None
        assert projection is not None
        return runtime, conversation, projection, lease, replay_only

    def _validate_event_batch(
        self,
        batch: RuntimeEventBatch,
        runtime: RuntimeInstance,
    ) -> tuple[tuple[str, str, int], ...]:
        if not batch.events or len(batch.events) > self.limits.max_events_per_batch:
            self._reject_events(batch, "RUNTIME_BATCH_COUNT_INVALID", "Event batch count is outside bounds")
        sequences = tuple(event.seq for event in batch.events)
        expected = tuple(range(batch.first_seq, batch.last_seq + 1))
        if sequences != expected or any(sequence < 1 for sequence in sequences):
            self._reject_events(
                batch,
                "RUNTIME_BATCH_SEQUENCE_INVALID",
                "Batch sequence envelope must be contiguous and match its events",
            )
        canonical: list[tuple[str, str, int]] = []
        total_bytes = 0
        for event in batch.events:
            state_schema = STATE_SCHEMAS.get(event.payload_schema)
            if state_schema is None and event.payload_schema not in {CAPABILITY_SCHEMA, TIMELINE_SCHEMA}:
                self._reject_events(batch, "RUNTIME_SCHEMA_UNSUPPORTED", "Payload schema is not negotiated")
            if runtime.adapter_name != "codex-app-server":
                self._reject_events(batch, "RUNTIME_SOURCE_NOT_GRANTED", "Source is not granted to this adapter")
            if state_schema is not None:
                expected_event_type, field, payload_key, allowed_sources = state_schema
                if event.source not in allowed_sources:
                    self._reject_events(
                        batch,
                        "RUNTIME_SOURCE_NOT_GRANTED",
                        "Source is not granted to this adapter schema",
                    )
                if event.event_type != expected_event_type:
                    self._reject_events(
                        batch,
                        "RUNTIME_EVENT_TYPE_MISMATCH",
                        "Event type does not match its schema",
                    )
                expected_keys = (
                    {payload_key, "request_id"} if field == "attention_kind" else {payload_key}
                )
                allowed_values = {
                    "execution": {
                        "unknown",
                        "idle",
                        "queued",
                        "running",
                        "waiting_input",
                        "succeeded",
                        "failed",
                        "cancelled",
                        "terminated",
                    },
                    "attention_kind": {
                        "none",
                        "permission",
                        "user_input",
                        "review",
                        "completion",
                        "failure",
                    },
                    "connectivity": {"unknown", "online", "degraded", "offline", "exited"},
                    "health": {"unknown", "healthy", "degraded", "error"},
                }[field]
                if set(event.payload) != expected_keys or event.payload.get(payload_key) not in allowed_values:
                    self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "State payload is invalid")
                if field == "attention_kind" and not str(event.payload.get("request_id", "")).strip():
                    self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "Attention request ID is required")
            elif event.payload_schema == CAPABILITY_SCHEMA:
                if event.source != "provider_structured":
                    self._reject_events(
                        batch,
                        "RUNTIME_SOURCE_NOT_GRANTED",
                        "Source is not granted to this adapter schema",
                    )
                if event.event_type != "capability.changed":
                    self._reject_events(
                        batch,
                        "RUNTIME_EVENT_TYPE_MISMATCH",
                        "Event type does not match its schema",
                    )
                if set(event.payload) != {"capability_key", "availability", "value"}:
                    self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "Capability payload is invalid")
                capability_key = event.payload.get("capability_key")
                if capability_key not in CAPABILITY_REGISTRY:
                    self._reject_events(
                        batch,
                        "RUNTIME_CAPABILITY_UNREGISTERED",
                        "Capability key is not registered",
                    )
                availability = event.payload.get("availability")
                value = event.payload.get("value")
                if availability not in {"known", "unavailable", "unknown"}:
                    self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "Capability availability is invalid")
                if availability == "known" and not isinstance(value, bool):
                    self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "Capability value type is invalid")
                if availability != "known" and value is not None:
                    self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "Unknown capability must not retain a value")
            else:
                if event.source not in {"provider_structured", "transcript_backfill"}:
                    self._reject_events(
                        batch,
                        "RUNTIME_SOURCE_NOT_GRANTED",
                        "Source is not granted to this adapter schema",
                    )
                if event.event_type != "timeline.item":
                    self._reject_events(
                        batch,
                        "RUNTIME_EVENT_TYPE_MISMATCH",
                        "Event type does not match its schema",
                    )
                if set(event.payload) != {"provider_item_id", "provider_revision", "text"}:
                    self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "Timeline payload is invalid")
                provider_item_id = event.payload.get("provider_item_id")
                provider_revision = event.payload.get("provider_revision")
                text_value = event.payload.get("text")
                if (
                    not isinstance(provider_item_id, str)
                    or not provider_item_id.strip()
                    or len(provider_item_id) > 320
                    or not isinstance(text_value, str)
                    or (
                        provider_revision is not None
                        and (not isinstance(provider_revision, int) or provider_revision < 0)
                    )
                    or (event.source == "provider_structured" and provider_revision is None)
                ):
                    self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "Timeline payload is invalid")
            try:
                payload_json = json.dumps(
                    event.payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
            except (TypeError, ValueError):
                self._reject_events(batch, "RUNTIME_PAYLOAD_INVALID", "Payload is not canonical JSON")
                raise AssertionError("unreachable")
            payload_bytes = len(payload_json.encode("utf-8"))
            if payload_bytes > self.limits.max_event_bytes:
                self._reject_events(batch, "RUNTIME_EVENT_TOO_LARGE", "Event payload exceeds the configured bound")
            total_bytes += payload_bytes
            canonical.append(
                (
                    payload_json,
                    hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
                    payload_bytes,
                )
            )
        if total_bytes > self.limits.max_batch_bytes:
            self._reject_events(batch, "RUNTIME_BATCH_TOO_LARGE", "Event batch exceeds the configured bound")
        return tuple(canonical)

    def _clock_skewed(self, event: RuntimeEventInput, received_at: datetime) -> bool:
        bound = timedelta(seconds=self.limits.provenance_skew_seconds)
        return any(
            timestamp is not None and abs(timestamp - received_at) > bound
            for timestamp in (event.provider_at, event.observed_at)
        )

    def _classify_duplicate(
        self,
        batch: RuntimeEventBatch,
        conversation_id: str,
        event: RuntimeEventInput,
        payload_sha256: str,
    ) -> bool:
        stream_existing = self.db.scalar(
            select(RuntimeEventRecord).where(
                RuntimeEventRecord.space_id == batch.space_id,
                RuntimeEventRecord.runtime_id == batch.runtime_id,
                RuntimeEventRecord.producer_epoch == batch.producer_epoch,
                RuntimeEventRecord.stream_id == batch.stream_id,
                RuntimeEventRecord.producer_seq == event.seq,
            )
        )
        if stream_existing is not None:
            if self._same_event(stream_existing, event, payload_sha256, require_producer_id=True):
                return True
            self._reject_idempotency_conflict(batch)

        producer_existing = self.db.scalar(
            select(RuntimeEventRecord).where(
                RuntimeEventRecord.space_id == batch.space_id,
                RuntimeEventRecord.runtime_id == batch.runtime_id,
                RuntimeEventRecord.producer_event_id == event.event_id,
            )
        )
        if producer_existing is not None:
            if self._same_event(
                producer_existing,
                event,
                payload_sha256,
                require_producer_id=True,
            ):
                return True
            self._reject_idempotency_conflict(batch)

        if event.provider_event_id is not None:
            provider_existing = self.db.scalar(
                select(RuntimeEventRecord).where(
                    RuntimeEventRecord.space_id == batch.space_id,
                    RuntimeEventRecord.conversation_id == conversation_id,
                    RuntimeEventRecord.provider_event_id == event.provider_event_id,
                )
            )
            if provider_existing is not None:
                if self._same_event(
                    provider_existing,
                    event,
                    payload_sha256,
                    require_producer_id=False,
                ):
                    return True
                self._reject_idempotency_conflict(batch)
        return False

    @staticmethod
    def _same_event(
        existing: RuntimeEventRecord,
        event: RuntimeEventInput,
        payload_sha256: str,
        *,
        require_producer_id: bool,
    ) -> bool:
        return (
            (not require_producer_id or existing.producer_event_id == event.event_id)
            and existing.payload_sha256 == payload_sha256
            and existing.payload_schema == event.payload_schema
            and existing.event_type == event.event_type
            and existing.source == event.source
            and (
                not require_producer_id
                or (
                    existing.provider_event_id == event.provider_event_id
                    and existing.provider_at == event.provider_at
                    and existing.observed_at == event.observed_at
                )
            )
        )

    def _reject_idempotency_conflict(self, batch: RuntimeEventBatch) -> None:
        self._reject_events(
            batch,
            "RUNTIME_IDEMPOTENCY_CONFLICT",
            "An event idempotency key was reused with different content",
        )

    def _event_expiry(self, event: RuntimeEventInput, received_at: datetime) -> datetime | None:
        if event.payload.get("execution") in {"succeeded", "failed", "cancelled", "terminated"}:
            return None
        if event.payload_schema == CAPABILITY_SCHEMA:
            return received_at + timedelta(seconds=self.limits.capability_ttl_seconds)
        if event.payload_schema == TIMELINE_SCHEMA:
            return None
        return received_at + timedelta(seconds=self.limits.state_ttl_seconds)

    def _load_domain_projection(
        self,
        projection: RuntimeProjectionRecord,
        writer_producer_epoch: str,
    ) -> RuntimeProjection:
        fields: dict[str, FieldState] = {}
        for field in (
            "control",
            "execution",
            "attention_kind",
            "attention_ack",
            "connectivity",
            "health",
        ):
            event_id = getattr(projection, f"{field}_event_id")
            row = self.db.get(RuntimeEventRecord, event_id) if event_id else None
            fields[field] = FieldState(
                value=getattr(projection, f"{field}_state"),
                event_id=event_id,
                source=getattr(projection, f"{field}_source"),
                producer_epoch=row.producer_epoch if row is not None else None,
                stream_id=row.stream_id if row is not None else None,
                producer_seq=row.producer_seq if row is not None else 0,
                received_at=row.received_at if row is not None else None,
                observed_at=getattr(projection, f"{field}_observed_at"),
                valid_until=getattr(projection, f"{field}_valid_until"),
                request_id=(
                    projection.attention_request_id if field.startswith("attention_") else None
                ),
            )
        capabilities = tuple(
            CapabilityState(
                capability_key=row.capability_key,
                value=json.loads(row.value_json),
                availability=row.availability,
                event_id=row.winning_event_id,
                source=row.winning_source,
                producer_epoch=(
                    event_row.producer_epoch
                    if (event_row := self.db.get(RuntimeEventRecord, row.winning_event_id)) is not None
                    else "server"
                ),
                stream_id=event_row.stream_id if event_row is not None else "expiry",
                producer_seq=event_row.producer_seq if event_row is not None else 0,
                received_at=event_row.received_at if event_row is not None else row.updated_at,
                observed_at=row.observed_at,
                valid_until=row.valid_until,
            )
            for row in self.db.scalars(
                select(RuntimeCapability)
                .where(
                    RuntimeCapability.space_id == projection.space_id,
                    RuntimeCapability.runtime_id == projection.runtime_id,
                    RuntimeCapability.generation == projection.generation,
                )
                .order_by(RuntimeCapability.capability_key)
            ).all()
        )
        return RuntimeProjection(
            generation=projection.generation,
            writer_producer_epoch=writer_producer_epoch,
            revision=projection.revision,
            capabilities=capabilities,
            **fields,
        )

    @staticmethod
    def _domain_event(row: RuntimeEventRecord) -> RuntimeEvent | CapabilityEvent | TimelineItemEvent:
        payload = json.loads(row.payload_json)
        if row.payload_schema == CAPABILITY_SCHEMA:
            return CapabilityEvent(
                event_id=row.runtime_event_id,
                generation=row.generation,
                producer_epoch=row.producer_epoch,
                stream_id=row.stream_id,
                producer_seq=row.producer_seq,
                capability_key=payload["capability_key"],
                value=payload["value"],
                availability=payload["availability"],
                source=row.source,
                received_at=row.received_at,
                observed_at=row.observed_at,
                valid_until=row.expires_at,
            )
        if row.payload_schema == TIMELINE_SCHEMA:
            return TimelineItemEvent(
                event_id=row.runtime_event_id,
                generation=row.generation,
                producer_epoch=row.producer_epoch,
                stream_id=row.stream_id,
                producer_seq=row.producer_seq,
                provider_item_id=payload["provider_item_id"],
                provider_revision=payload["provider_revision"],
                text=payload["text"],
                source=row.source,
                received_at=row.received_at,
                observed_at=row.observed_at,
            )
        _, field, payload_key, _ = STATE_SCHEMAS[row.payload_schema]
        return RuntimeEvent(
            event_id=row.runtime_event_id,
            generation=row.generation,
            producer_epoch=row.producer_epoch,
            stream_id=row.stream_id,
            producer_seq=row.producer_seq,
            field=field,
            value=payload[payload_key],
            source=row.source,
            received_at=row.received_at,
            observed_at=row.observed_at,
            valid_until=row.expires_at,
            request_id=payload.get("request_id"),
        )

    def _load_timeline_winners(
        self,
        runtime: RuntimeInstance,
        provider_item_ids: set[str],
    ) -> dict[str, TimelineItemState | None]:
        winners: dict[str, TimelineItemState | None] = {
            provider_item_id: None for provider_item_id in provider_item_ids
        }
        rows = self.db.scalars(
            select(RuntimeEventRecord)
            .where(
                RuntimeEventRecord.space_id == runtime.space_id,
                RuntimeEventRecord.runtime_id == runtime.runtime_id,
                RuntimeEventRecord.generation == runtime.generation,
                RuntimeEventRecord.payload_schema == TIMELINE_SCHEMA,
                RuntimeEventRecord.fold_status != "pending_gap",
            )
            .order_by(RuntimeEventRecord.received_at, RuntimeEventRecord.runtime_event_id)
        ).all()
        for row in rows:
            payload = json.loads(row.payload_json)
            provider_item_id = payload.get("provider_item_id")
            if provider_item_id not in winners:
                continue
            reduction = reduce_timeline_item(
                winners[provider_item_id],
                TimelineItemEvent(
                    event_id=row.runtime_event_id,
                    generation=row.generation,
                    producer_epoch=row.producer_epoch,
                    stream_id=row.stream_id,
                    producer_seq=row.producer_seq,
                    provider_item_id=provider_item_id,
                    provider_revision=payload.get("provider_revision"),
                    text=str(payload.get("text") or ""),
                    source=row.source,
                    received_at=row.received_at,
                    observed_at=row.observed_at,
                ),
                generation=runtime.generation,
                # These rows were already accepted while their epoch held the
                # lease. Replaying history must not erase the winner merely
                # because a proven restart rotated the current producer epoch.
                writer_producer_epoch=row.producer_epoch,
            )
            winners[provider_item_id] = reduction.item
        return winners

    def _load_timeline_winner(
        self,
        runtime: RuntimeInstance,
        provider_item_id: str,
    ) -> TimelineItemState | None:
        return self._load_timeline_winners(runtime, {provider_item_id})[provider_item_id]

    @staticmethod
    def _projection_values(
        projection: RuntimeProjection,
        updated_at: datetime,
    ) -> dict[str, Any]:
        values: dict[str, Any] = {
            "revision": projection.revision,
            "attention_request_id": projection.attention_kind.request_id,
            "updated_at": updated_at,
        }
        next_expiries: list[datetime] = []
        for field in (
            "control",
            "execution",
            "attention_kind",
            "attention_ack",
            "connectivity",
            "health",
        ):
            state = getattr(projection, field)
            values.update(
                {
                    f"{field}_state": state.value,
                    f"{field}_event_id": state.event_id,
                    f"{field}_source": state.source,
                    f"{field}_observed_at": state.observed_at,
                    f"{field}_valid_until": state.valid_until,
                }
            )
            if state.valid_until is not None:
                next_expiries.append(state.valid_until)
        next_expiries.extend(
            capability.valid_until
            for capability in projection.capabilities
            if capability.valid_until is not None
        )
        values["next_expiry_at"] = min(next_expiries) if next_expiries else None
        return values

    def _sync_capabilities(
        self,
        projection: RuntimeProjection,
        *,
        space_id: str,
        runtime_id: str,
        generation: int,
        updated_at: datetime,
    ) -> None:
        for capability in projection.capabilities:
            row = self.db.get(
                RuntimeCapability,
                (space_id, runtime_id, generation, capability.capability_key),
            )
            if row is None:
                row = RuntimeCapability(
                    space_id=space_id,
                    runtime_id=runtime_id,
                    generation=generation,
                    capability_key=capability.capability_key,
                    value_json="null",
                    value_type=CAPABILITY_REGISTRY[capability.capability_key],
                    availability="unknown",
                    winning_event_id=capability.event_id,
                    winning_source=capability.source,
                    updated_at=updated_at,
                )
                self.db.add(row)
            row.value_json = json.dumps(
                capability.value,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            row.value_type = CAPABILITY_REGISTRY[capability.capability_key]
            row.availability = capability.availability
            row.winning_event_id = capability.event_id
            row.winning_source = capability.source
            row.observed_at = capability.observed_at
            row.valid_until = capability.valid_until
            row.updated_at = updated_at

    def _pending_state(
        self,
        cursor: RuntimeStreamCursor,
    ) -> tuple[tuple[int, ...], tuple[int, ...]]:
        pending = tuple(
            self.db.scalars(
                select(RuntimeEventRecord.producer_seq)
                .where(
                    RuntimeEventRecord.space_id == cursor.space_id,
                    RuntimeEventRecord.runtime_id == cursor.runtime_id,
                    RuntimeEventRecord.producer_epoch == cursor.producer_epoch,
                    RuntimeEventRecord.stream_id == cursor.stream_id,
                    RuntimeEventRecord.producer_seq > cursor.acked_through,
                    RuntimeEventRecord.fold_status == "pending_gap",
                )
                .order_by(RuntimeEventRecord.producer_seq)
            ).all()
        )
        missing = (
            tuple(
                sequence
                for sequence in range(cursor.acked_through + 1, max(pending) + 1)
                if sequence not in pending
            )
            if pending
            else ()
        )
        return pending, missing

    def _reject_events(self, batch: RuntimeEventBatch, code: str, message: str) -> None:
        try:
            payload_material = json.dumps(
                [event.payload for event in batch.events],
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        except (TypeError, ValueError):
            payload_material = b""
        self.db.rollback()
        self._record_rejection_audit(
            space_id=batch.space_id or None,
            actor_type="worker",
            actor_id=batch.worker_id or "unknown",
            source_id=batch.runtime_id or "events",
            event_type="runtime.events.rejected",
            payload={
                "reason": code,
                "runtime_id": batch.runtime_id[:64],
                "generation": batch.generation,
                "producer_epoch": batch.producer_epoch[:64],
                "first_seq": batch.first_seq,
                "last_seq": batch.last_seq,
                "event_count": len(batch.events),
                "payload_bytes": len(payload_material),
                "payload_sha256": hashlib.sha256(payload_material).hexdigest(),
            },
        )
        self.db.commit()
        raise RuntimeFabricError(code, message)

    def _validate_open(self, command: RuntimeOpenCommand) -> None:
        required = {
            "space_id": command.space_id,
            "worker_id": command.worker_id,
            "provider": command.provider,
            "provider_scope_ref": command.provider_scope_ref,
            "provider_conversation_ref": command.provider_conversation_ref,
            "compat_session_id": command.compat_session_id,
            "adapter_name": command.adapter_name,
            "adapter_version": command.adapter_version,
            "protocol_version": command.protocol_version,
            "open_idempotency_key": command.open_idempotency_key,
        }
        if any(not value.strip() for value in required.values()):
            self._reject_open(command, "RUNTIME_OPEN_INVALID", "Runtime open identity fields are required")
        try:
            parsed_epoch = UUID(command.producer_epoch)
        except ValueError:
            self._reject_open(command, "RUNTIME_PRODUCER_EPOCH_INVALID", "Producer epoch must be a UUID")
            return
        if parsed_epoch.version != 4:
            self._reject_open(command, "RUNTIME_PRODUCER_EPOCH_INVALID", "Producer epoch must be a UUIDv4")
        if command.mode not in {"attach", "start", "handoff"}:
            self._reject_open(command, "RUNTIME_OPEN_MODE_INVALID", "Runtime open mode is not supported")

    def _reject_open(self, command: RuntimeOpenCommand, code: str, message: str) -> None:
        self.db.rollback()
        self._record_rejection_audit(
            space_id=command.space_id or None,
            actor_type="worker",
            actor_id=command.worker_id or "unknown",
            source_id="open",
            event_type="runtime.open.rejected",
            payload={
                "reason": code,
                "provider": command.provider.strip().lower()[:32],
                "producer_epoch": command.producer_epoch[:64],
            },
        )
        self.db.commit()
        raise RuntimeFabricError(code, message, status_code=404 if code.endswith("NOT_FOUND") else 409)

    def _record_rejection_audit(
        self,
        *,
        space_id: str | None,
        actor_type: str,
        actor_id: str,
        source_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> Event:
        now = self.clock()
        reason = str(payload.get("reason") or "unknown")[:120]
        fingerprint = hashlib.sha256(
            f"{event_type}\0{actor_id}\0{source_id}\0{reason}".encode("utf-8")
        ).hexdigest()[:16]
        aggregate_source_id = f"{source_id[:150]}:{fingerprint}"
        existing = self.db.scalar(
            select(Event)
            .where(
                Event.space_id == space_id,
                Event.actor_type == actor_type,
                Event.actor_id == actor_id,
                Event.source_type == "runtime",
                Event.source_id == aggregate_source_id,
                Event.event_type == event_type,
                Event.created_at >= now - timedelta(seconds=60),
            )
            .order_by(Event.created_at.desc(), Event.event_id.desc())
        )
        if existing is not None:
            try:
                aggregate_payload = json.loads(existing.payload_json)
            except (TypeError, ValueError, json.JSONDecodeError):
                aggregate_payload = {}
            aggregate_payload["rejection_count"] = int(
                aggregate_payload.get("rejection_count") or 1
            ) + 1
            aggregate_payload["last_rejected_at"] = now.isoformat()
            existing.payload_json = json.dumps(
                aggregate_payload,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            return existing
        audit_payload = dict(payload)
        audit_payload.update(
            {
                "rejection_count": 1,
                "first_rejected_at": now.isoformat(),
                "last_rejected_at": now.isoformat(),
            }
        )
        event = write_event(
            self.db,
            space_id=space_id,
            actor_type=actor_type,
            actor_id=actor_id,
            source_type="runtime",
            source_id=aggregate_source_id,
            event_type=event_type,
            level="warning",
            payload=audit_payload,
        )
        event.created_at = now
        return event

    def _issue_lease(
        self,
        command: RuntimeOpenCommand,
        conversation: RuntimeConversation,
        runtime: RuntimeInstance,
        now: datetime,
    ) -> tuple[RuntimeWriterLease, str]:
        lease_revision = (
            self.db.scalar(
                select(func.max(RuntimeWriterLease.lease_revision)).where(
                    RuntimeWriterLease.space_id == command.space_id,
                    RuntimeWriterLease.runtime_id == runtime.runtime_id,
                )
            )
            or 0
        ) + 1
        token = self._derive_lease_token(command, runtime, lease_revision) or self.token_factory("rwl")
        lease = RuntimeWriterLease(
            lease_id=new_id("rwl"),
            space_id=command.space_id,
            conversation_id=conversation.conversation_id,
            runtime_id=runtime.runtime_id,
            generation=runtime.generation,
            owner_worker_id=command.worker_id,
            owner_producer_epoch=command.producer_epoch,
            lease_revision=lease_revision,
            open_idempotency_key_hash=hash_token(command.open_idempotency_key),
            token_hash=hash_token(token),
            issued_at=now,
            renew_by=now + timedelta(seconds=self.limits.lease_renew_seconds),
            expires_at=now + timedelta(seconds=self.limits.lease_ttl_seconds),
        )
        self.db.add(lease)
        return lease, token

    def _derive_lease_token(
        self,
        command: RuntimeOpenCommand,
        runtime: RuntimeInstance,
        lease_revision: int,
    ) -> str | None:
        if self.token_deriver is None:
            return None
        material = "\0".join(
            (
                command.space_id,
                runtime.runtime_id,
                str(runtime.generation),
                command.producer_epoch,
                command.open_idempotency_key,
                str(lease_revision),
            )
        )
        derived = self.token_deriver(material)
        return derived if derived.startswith("rwl_") else f"rwl_{derived}"

    @staticmethod
    def _reset_projection(
        projection: RuntimeProjectionRecord,
        runtime: RuntimeInstance,
        now: datetime,
    ) -> None:
        projection.runtime_id = runtime.runtime_id
        projection.generation = runtime.generation
        projection.revision += 1
        for field, value in {
            "control": "none",
            "execution": "unknown",
            "attention_kind": "none",
            "attention_ack": "none",
            "connectivity": "unknown",
            "health": "unknown",
        }.items():
            setattr(projection, f"{field}_state", value)
            setattr(projection, f"{field}_event_id", None)
            setattr(projection, f"{field}_source", None)
            setattr(projection, f"{field}_observed_at", None)
            setattr(projection, f"{field}_valid_until", None)
        projection.attention_request_id = None
        projection.next_expiry_at = None
        projection.updated_at = now

    @staticmethod
    def _open_result(
        conversation: RuntimeConversation,
        runtime: RuntimeInstance,
        lease: RuntimeWriterLease,
        lease_token: str,
        projection: RuntimeProjectionRecord,
        *,
        reattached: bool,
    ) -> RuntimeOpenResult:
        return RuntimeOpenResult(
            conversation_id=conversation.conversation_id,
            runtime_id=runtime.runtime_id,
            generation=runtime.generation,
            producer_epoch=lease.owner_producer_epoch,
            lease_token=lease_token,
            lease_revision=lease.lease_revision,
            lease_renew_by=lease.renew_by,
            lease_expires_at=lease.expires_at,
            projection_revision=projection.revision,
            reattached=reattached,
        )
