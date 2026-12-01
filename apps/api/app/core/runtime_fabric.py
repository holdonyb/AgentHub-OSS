from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
from typing import Any


EXECUTION_SOURCE_AUTHORITY = {
    "legacy_discovery": 100,
    "process_probe": 200,
    "transcript_tail": 300,
    "provider_hook": 400,
    "agenthub_managed": 500,
    "provider_structured": 600,
}
CONTROL_SOURCE_AUTHORITY = {
    "orchestration": 400,
    "server_policy": 500,
    "human_control": 600,
}
ATTENTION_KIND_SOURCE_AUTHORITY = {
    "legacy_discovery": 100,
    "transcript_tail": 300,
    "provider_hook": 400,
    "provider_structured": 500,
    "server_request": 600,
}
ATTENTION_ACK_SOURCE_AUTHORITY = {"human_ack": 600}
CONNECTIVITY_SOURCE_AUTHORITY = {
    "legacy_discovery": 100,
    "process_probe": 300,
    "runtime_heartbeat": 600,
}
HEALTH_SOURCE_AUTHORITY = {
    "validation_failure": 400,
    "adapter_diagnostic": 600,
}
CAPABILITY_SOURCE_AUTHORITY = {
    "configured_fallback": 100,
    "worker_snapshot": 300,
    "provider_structured": 600,
}
TIMELINE_SOURCE_AUTHORITY = {
    "legacy_replace": 100,
    "transcript_backfill": 300,
    "provider_structured": 600,
}
FIELD_SOURCE_AUTHORITY = {
    "attention_ack": ATTENTION_ACK_SOURCE_AUTHORITY,
    "attention_kind": ATTENTION_KIND_SOURCE_AUTHORITY,
    "control": CONTROL_SOURCE_AUTHORITY,
    "connectivity": CONNECTIVITY_SOURCE_AUTHORITY,
    "execution": EXECUTION_SOURCE_AUTHORITY,
    "health": HEALTH_SOURCE_AUTHORITY,
}
FIELD_VALUES = {
    "attention_ack": {"none", "unseen", "seen", "resolved"},
    "attention_kind": {"none", "permission", "user_input", "review", "completion", "failure"},
    "control": {"none", "start_requested", "cancel_requested", "revoke_requested", "fenced", "failed"},
    "connectivity": {"unknown", "online", "degraded", "offline", "exited"},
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
    "health": {"unknown", "healthy", "degraded", "error"},
}
WRITER_BOUND_SOURCES = (set(EXECUTION_SOURCE_AUTHORITY) - {"legacy_discovery"}) | {
    "adapter_diagnostic",
    "runtime_heartbeat",
    "transcript_backfill",
    "worker_snapshot",
}
TERMINAL_EXECUTION_VALUES = {"succeeded", "failed", "cancelled", "terminated"}
TERMINAL_EXECUTION_SOURCES = {
    "agenthub_managed",
    "process_probe",
    "provider_hook",
    "provider_structured",
}


@dataclass(frozen=True)
class FieldState:
    value: str = "unknown"
    event_id: str | None = None
    source: str | None = None
    producer_epoch: str | None = None
    stream_id: str | None = None
    producer_seq: int = 0
    received_at: datetime | None = None
    observed_at: datetime | None = None
    valid_until: datetime | None = None
    request_id: str | None = None


@dataclass(frozen=True)
class CapabilityState:
    capability_key: str
    value: Any
    availability: str
    event_id: str
    source: str
    producer_epoch: str
    stream_id: str
    producer_seq: int
    received_at: datetime
    observed_at: datetime | None = None
    valid_until: datetime | None = None


@dataclass(frozen=True)
class RuntimeProjection:
    generation: int
    writer_producer_epoch: str
    revision: int = 0
    attention_ack: FieldState = FieldState(value="none")
    attention_kind: FieldState = FieldState(value="none")
    capabilities: tuple[CapabilityState, ...] = ()
    control: FieldState = FieldState()
    connectivity: FieldState = FieldState()
    execution: FieldState = FieldState()
    health: FieldState = FieldState()

    @classmethod
    def initial(cls, *, generation: int, writer_producer_epoch: str) -> RuntimeProjection:
        return cls(generation=generation, writer_producer_epoch=writer_producer_epoch)


@dataclass(frozen=True)
class RuntimeEvent:
    event_id: str
    generation: int
    producer_epoch: str
    stream_id: str
    producer_seq: int
    field: str
    value: str
    source: str
    received_at: datetime
    observed_at: datetime | None = None
    valid_until: datetime | None = None
    request_id: str | None = None


@dataclass(frozen=True)
class CapabilityEvent:
    event_id: str
    generation: int
    producer_epoch: str
    stream_id: str
    producer_seq: int
    capability_key: str
    value: Any
    availability: str
    source: str
    received_at: datetime
    observed_at: datetime | None = None
    valid_until: datetime | None = None


@dataclass(frozen=True)
class TimelineItemState:
    provider_item_id: str
    provider_revision: int | None
    text: str
    event_id: str
    source: str
    producer_epoch: str
    stream_id: str
    producer_seq: int
    received_at: datetime
    observed_at: datetime | None = None


@dataclass(frozen=True)
class TimelineItemEvent:
    event_id: str
    generation: int
    producer_epoch: str
    stream_id: str
    producer_seq: int
    provider_item_id: str
    provider_revision: int | None
    text: str
    source: str
    received_at: datetime
    observed_at: datetime | None = None


@dataclass(frozen=True)
class Reduction:
    projection: RuntimeProjection
    decision: str


@dataclass(frozen=True)
class TimelineReduction:
    item: TimelineItemState | None
    decision: str


@dataclass(frozen=True)
class SequenceAnalysis:
    acked_through: int
    missing: tuple[int, ...]
    pending: tuple[int, ...]


def analyze_sequences(
    *,
    acked_through: int,
    sequences: list[int],
    max_window: int = 256,
) -> SequenceAnalysis:
    if acked_through < 0:
        raise ValueError("acked_through must be non-negative")
    if any(sequence < 1 for sequence in sequences):
        raise ValueError("producer sequences must be positive")
    unseen = {sequence for sequence in sequences if sequence > acked_through}
    if max_window < 1 or (unseen and max(unseen) - acked_through > max_window):
        raise ValueError("producer sequence window exceeded")
    contiguous = acked_through
    while contiguous + 1 in unseen:
        contiguous += 1
    pending = tuple(sorted(sequence for sequence in unseen if sequence > contiguous))
    missing = (
        tuple(sequence for sequence in range(contiguous + 1, max(pending) + 1) if sequence not in unseen)
        if pending
        else ()
    )
    return SequenceAnalysis(acked_through=contiguous, missing=missing, pending=pending)


def reduce_event(projection: RuntimeProjection, event: RuntimeEvent, *, now: datetime) -> Reduction:
    if event.generation != projection.generation:
        return Reduction(projection, "generation_fenced")
    if event.producer_seq < 1:
        return Reduction(projection, "invalid_sequence")
    if event.source in WRITER_BOUND_SOURCES and event.producer_epoch != projection.writer_producer_epoch:
        return Reduction(projection, "producer_epoch_fenced")
    source_authority = FIELD_SOURCE_AUTHORITY.get(event.field)
    if source_authority is None or event.source not in source_authority:
        return Reduction(projection, "source_not_allowed")
    if event.value not in FIELD_VALUES[event.field]:
        return Reduction(projection, "invalid_value")
    if (
        event.field == "execution"
        and event.value in TERMINAL_EXECUTION_VALUES
        and event.source not in TERMINAL_EXECUTION_SOURCES
    ):
        return Reduction(projection, "terminal_source_not_allowed")
    if event.field in {"attention_ack", "attention_kind"} and not (event.request_id or "").strip():
        return Reduction(projection, "attention_request_required")

    current = getattr(projection, event.field)
    same_stream = (
        current.source == event.source
        and current.producer_epoch == event.producer_epoch
        and current.stream_id == event.stream_id
    )
    if same_stream and event.producer_seq == current.producer_seq and event.event_id == current.event_id:
        return Reduction(projection, "duplicate")
    if same_stream and event.producer_seq == current.producer_seq:
        return Reduction(projection, "sequence_conflict")
    if same_stream and event.producer_seq < current.producer_seq:
        return Reduction(projection, "ignored_out_of_order")
    if event.field == "execution" and current.value in TERMINAL_EXECUTION_VALUES:
        return Reduction(projection, "generation_terminal")
    if event.field == "attention_ack" and event.request_id != projection.attention_kind.request_id:
        return Reduction(projection, "attention_request_mismatch")
    if event.field == "attention_ack" and (
        projection.attention_kind.value == "none"
        or projection.attention_ack.value != "unseen"
    ):
        return Reduction(projection, "attention_request_inactive")
    if (
        event.field == "attention_kind"
        and event.value == "none"
        and event.request_id != current.request_id
    ):
        return Reduction(projection, "attention_request_mismatch")
    current_expired = current.valid_until is not None and current.valid_until <= now
    current_authority = source_authority.get(current.source or "", -1)
    incoming_authority = source_authority[event.source]
    if not current_expired and incoming_authority < current_authority:
        return Reduction(projection, "ignored_lower_authority")

    next_state = FieldState(
        value=event.value,
        event_id=event.event_id,
        source=event.source,
        producer_epoch=event.producer_epoch,
        stream_id=event.stream_id,
        producer_seq=event.producer_seq,
        received_at=event.received_at,
        observed_at=event.observed_at,
        valid_until=event.valid_until,
        request_id=event.request_id,
    )
    updates = {event.field: next_state}
    if (
        event.field == "attention_kind"
        and event.value != "none"
        and event.request_id != projection.attention_kind.request_id
    ):
        updates["attention_ack"] = FieldState(
            value="unseen",
            event_id=event.event_id,
            source=event.source,
            received_at=event.received_at,
            observed_at=event.observed_at,
            valid_until=event.valid_until,
            request_id=event.request_id,
        )
    if (
        event.field == "attention_kind"
        and event.value == "none"
        and event.request_id == projection.attention_kind.request_id
    ):
        updates["attention_ack"] = FieldState(
            value="resolved",
            event_id=event.event_id,
            source=event.source,
            received_at=event.received_at,
            observed_at=event.observed_at,
            valid_until=event.valid_until,
            request_id=event.request_id,
        )
    return Reduction(
        replace(projection, revision=projection.revision + 1, **updates),
        "applied",
    )


def reduce_capability(projection: RuntimeProjection, event: CapabilityEvent, *, now: datetime) -> Reduction:
    if event.generation != projection.generation:
        return Reduction(projection, "generation_fenced")
    if event.producer_seq < 1:
        return Reduction(projection, "invalid_sequence")
    if event.source in WRITER_BOUND_SOURCES and event.producer_epoch != projection.writer_producer_epoch:
        return Reduction(projection, "producer_epoch_fenced")
    if event.source not in CAPABILITY_SOURCE_AUTHORITY:
        return Reduction(projection, "source_not_allowed")
    if not event.capability_key.strip() or event.availability not in {"known", "unavailable", "unknown"}:
        return Reduction(projection, "invalid_capability")

    current = next(
        (capability for capability in projection.capabilities if capability.capability_key == event.capability_key),
        None,
    )
    if current is not None:
        same_stream = (
            current.source == event.source
            and current.producer_epoch == event.producer_epoch
            and current.stream_id == event.stream_id
        )
        if same_stream and event.producer_seq == current.producer_seq and event.event_id == current.event_id:
            return Reduction(projection, "duplicate")
        if same_stream and event.producer_seq == current.producer_seq:
            return Reduction(projection, "sequence_conflict")
        if same_stream and event.producer_seq < current.producer_seq:
            return Reduction(projection, "ignored_out_of_order")
        current_expired = current.valid_until is not None and current.valid_until <= now
        if (
            not current_expired
            and CAPABILITY_SOURCE_AUTHORITY[event.source] < CAPABILITY_SOURCE_AUTHORITY[current.source]
        ):
            return Reduction(projection, "ignored_lower_authority")

    next_capability = CapabilityState(
        capability_key=event.capability_key,
        value=deepcopy(event.value),
        availability=event.availability,
        event_id=event.event_id,
        source=event.source,
        producer_epoch=event.producer_epoch,
        stream_id=event.stream_id,
        producer_seq=event.producer_seq,
        received_at=event.received_at,
        observed_at=event.observed_at,
        valid_until=event.valid_until,
    )
    capabilities = tuple(
        sorted(
            [
                capability
                for capability in projection.capabilities
                if capability.capability_key != event.capability_key
            ]
            + [next_capability],
            key=lambda capability: capability.capability_key,
        )
    )
    return Reduction(
        replace(projection, revision=projection.revision + 1, capabilities=capabilities),
        "applied",
    )


def reduce_timeline_item(
    current: TimelineItemState | None,
    event: TimelineItemEvent,
    *,
    generation: int,
    writer_producer_epoch: str,
) -> TimelineReduction:
    if event.generation != generation:
        return TimelineReduction(current, "generation_fenced")
    if event.producer_seq < 1:
        return TimelineReduction(current, "invalid_sequence")
    if event.source in WRITER_BOUND_SOURCES and event.producer_epoch != writer_producer_epoch:
        return TimelineReduction(current, "producer_epoch_fenced")
    if event.source not in TIMELINE_SOURCE_AUTHORITY:
        return TimelineReduction(current, "source_not_allowed")
    if not event.provider_item_id.strip() or (
        event.provider_revision is not None and event.provider_revision < 0
    ):
        return TimelineReduction(current, "invalid_item_identity")
    if event.source == "provider_structured" and event.provider_revision is None:
        return TimelineReduction(current, "provider_revision_required")
    if current is not None:
        if current.provider_item_id != event.provider_item_id:
            return TimelineReduction(current, "item_identity_mismatch")
        same_stream = (
            current.source == event.source
            and current.producer_epoch == event.producer_epoch
            and current.stream_id == event.stream_id
        )
        if same_stream and event.producer_seq == current.producer_seq and event.event_id == current.event_id:
            return TimelineReduction(current, "duplicate")
        if same_stream and event.producer_seq == current.producer_seq:
            return TimelineReduction(current, "sequence_conflict")
        if same_stream and event.producer_seq < current.producer_seq:
            return TimelineReduction(current, "ignored_out_of_order")
        if current.source == event.source == "provider_structured":
            assert current.provider_revision is not None
            assert event.provider_revision is not None
            if event.provider_revision <= current.provider_revision:
                return TimelineReduction(current, "ignored_provider_revision")
        if TIMELINE_SOURCE_AUTHORITY[event.source] < TIMELINE_SOURCE_AUTHORITY[current.source]:
            return TimelineReduction(current, "ignored_lower_authority")

    return TimelineReduction(
        TimelineItemState(
            provider_item_id=event.provider_item_id,
            provider_revision=event.provider_revision,
            text=event.text,
            event_id=event.event_id,
            source=event.source,
            producer_epoch=event.producer_epoch,
            stream_id=event.stream_id,
            producer_seq=event.producer_seq,
            received_at=event.received_at,
            observed_at=event.observed_at,
        ),
        "applied",
    )


def expire_projection(projection: RuntimeProjection, *, now: datetime) -> Reduction:
    updates: dict[str, FieldState] = {}
    for field_name in (
        "control",
        "execution",
        "attention_kind",
        "attention_ack",
        "connectivity",
        "health",
    ):
        current = getattr(projection, field_name)
        if (
            (field_name == "execution" and current.value in TERMINAL_EXECUTION_VALUES)
            or current.valid_until is None
            or current.valid_until > now
        ):
            continue
        updates[field_name] = FieldState(
            value="unknown",
            event_id=_expiry_event_id(field_name, current.event_id, current.valid_until),
            source="server_expiry",
            received_at=now,
            observed_at=now,
            request_id=current.request_id,
        )
    capabilities_changed = False
    capabilities: list[CapabilityState] = []
    for current in projection.capabilities:
        if current.valid_until is None or current.valid_until > now or current.availability == "unknown":
            capabilities.append(current)
            continue
        capabilities_changed = True
        capabilities.append(
            replace(
                current,
                value=None,
                availability="unknown",
                event_id=_expiry_event_id(
                    f"capability:{current.capability_key}",
                    current.event_id,
                    current.valid_until,
                ),
                source="server_expiry",
                producer_epoch="server",
                stream_id="expiry",
                producer_seq=0,
                received_at=now,
                observed_at=now,
                valid_until=None,
            )
        )
    if capabilities_changed:
        updates["capabilities"] = tuple(capabilities)
    if not updates:
        return Reduction(projection, "no_expiry")
    return Reduction(
        replace(projection, revision=projection.revision + 1, **updates),
        "expired",
    )


def _expiry_event_id(kind: str, event_id: str | None, valid_until: datetime) -> str:
    material = f"{kind}\0{event_id or ''}\0{valid_until.isoformat()}".encode("utf-8")
    return f"expiry:{hashlib.sha256(material).hexdigest()[:56]}"
