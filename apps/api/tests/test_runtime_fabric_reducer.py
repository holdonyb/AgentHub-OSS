from __future__ import annotations

from datetime import datetime, timedelta
import importlib
import inspect
from itertools import combinations

import pytest


NOW = datetime(2026, 8, 12, 0, 0, 0)
EXECUTION_PRECEDENCE = [
    "provider_structured",
    "agenthub_managed",
    "provider_hook",
    "transcript_tail",
    "process_probe",
    "legacy_discovery",
]
EXECUTION_SOURCE_PAIRS = list(combinations(EXECUTION_PRECEDENCE, 2))
CONTROL_PRECEDENCE = ["human_control", "server_policy", "orchestration"]
CONTROL_SOURCE_PAIRS = list(combinations(CONTROL_PRECEDENCE, 2))
ATTENTION_PRECEDENCE = [
    "server_request",
    "provider_structured",
    "provider_hook",
    "transcript_tail",
    "legacy_discovery",
]
ATTENTION_SOURCE_PAIRS = list(combinations(ATTENTION_PRECEDENCE, 2))


def runtime_fabric():
    try:
        return importlib.import_module("app.core.runtime_fabric")
    except ModuleNotFoundError:
        pytest.fail("Runtime Fabric reducer module is not implemented")


def test_fresh_structured_execution_cannot_be_overwritten_by_legacy_discovery() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=3, writer_producer_epoch="producer-current")
    structured = runtime.RuntimeEvent(
        event_id="evt-structured-running",
        generation=3,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=90),
    )
    legacy = runtime.RuntimeEvent(
        event_id="evt-legacy-idle",
        generation=3,
        producer_epoch="legacy-producer",
        stream_id="legacy-discovery",
        producer_seq=1,
        field="execution",
        value="idle",
        source="legacy_discovery",
        received_at=NOW + timedelta(seconds=10),
        valid_until=NOW + timedelta(seconds=130),
    )

    first = runtime.reduce_event(projection, structured, now=NOW)
    second = runtime.reduce_event(first.projection, legacy, now=NOW + timedelta(seconds=10))

    assert first.decision == "applied"
    assert first.projection.execution.value == "running"
    assert first.projection.revision == 1
    assert second.decision == "ignored_lower_authority"
    assert second.projection == first.projection


def test_event_from_an_old_generation_is_fenced_without_a_revision_change() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=4, writer_producer_epoch="producer-current")
    stale = runtime.RuntimeEvent(
        event_id="evt-old-generation",
        generation=3,
        producer_epoch="producer-old",
        stream_id="provider-events",
        producer_seq=9,
        field="execution",
        value="failed",
        source="provider_structured",
        received_at=NOW,
    )

    result = runtime.reduce_event(projection, stale, now=NOW)

    assert result.decision == "generation_fenced"
    assert result.projection == projection


def test_structured_event_from_an_old_producer_epoch_is_fenced() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=4, writer_producer_epoch="producer-current")
    stale = runtime.RuntimeEvent(
        event_id="evt-old-producer",
        generation=4,
        producer_epoch="producer-old",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
    )

    result = runtime.reduce_event(projection, stale, now=NOW)

    assert result.decision == "producer_epoch_fenced"
    assert result.projection == projection


def test_unregistered_source_is_rejected_without_mutating_projection() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    untrusted = runtime.RuntimeEvent(
        event_id="evt-untrusted-source",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="running",
        source="worker_claims_it_is_authoritative",
        received_at=NOW,
    )

    try:
        result = runtime.reduce_event(projection, untrusted, now=NOW)
    except KeyError:
        pytest.fail("Reducer does not fail closed for an unregistered source")

    assert result.decision == "source_not_allowed"
    assert result.projection == projection


@pytest.mark.parametrize(("higher", "lower"), EXECUTION_SOURCE_PAIRS)
def test_every_fresh_lower_execution_source_is_ignored(higher: str, lower: str) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    higher_event = runtime.RuntimeEvent(
        event_id=f"evt-{higher}",
        generation=1,
        producer_epoch="producer-current",
        stream_id=higher,
        producer_seq=1,
        field="execution",
        value="running",
        source=higher,
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=90),
    )
    lower_event = runtime.RuntimeEvent(
        event_id=f"evt-{lower}",
        generation=1,
        producer_epoch="producer-current",
        stream_id=lower,
        producer_seq=1,
        field="execution",
        value="idle",
        source=lower,
        received_at=NOW + timedelta(seconds=1),
        valid_until=NOW + timedelta(seconds=91),
    )

    current = runtime.reduce_event(projection, higher_event, now=NOW)
    result = runtime.reduce_event(current.projection, lower_event, now=NOW + timedelta(seconds=1))

    assert current.decision == "applied"
    assert result.decision == "ignored_lower_authority"
    assert result.projection == current.projection


@pytest.mark.parametrize(("higher", "lower"), EXECUTION_SOURCE_PAIRS)
def test_every_higher_execution_source_can_correct_lower_evidence(higher: str, lower: str) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    lower_event = runtime.RuntimeEvent(
        event_id=f"evt-{lower}",
        generation=1,
        producer_epoch="producer-current",
        stream_id=lower,
        producer_seq=1,
        field="execution",
        value="idle",
        source=lower,
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=90),
    )
    higher_event = runtime.RuntimeEvent(
        event_id=f"evt-{higher}",
        generation=1,
        producer_epoch="producer-current",
        stream_id=higher,
        producer_seq=1,
        field="execution",
        value="running",
        source=higher,
        received_at=NOW + timedelta(seconds=1),
        valid_until=NOW + timedelta(seconds=91),
    )

    current = runtime.reduce_event(projection, lower_event, now=NOW)
    result = runtime.reduce_event(current.projection, higher_event, now=NOW + timedelta(seconds=1))

    assert current.decision == "applied"
    assert result.decision == "applied"
    assert result.projection.execution.value == "running"
    assert result.projection.revision == 2


def test_older_sequence_from_the_same_source_cannot_roll_execution_back() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    current_event = runtime.RuntimeEvent(
        event_id="evt-seq-9",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=9,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=90),
    )
    older_event = runtime.RuntimeEvent(
        event_id="evt-seq-8",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=8,
        field="execution",
        value="idle",
        source="provider_structured",
        received_at=NOW + timedelta(seconds=10),
        valid_until=NOW + timedelta(seconds=100),
    )

    current = runtime.reduce_event(projection, current_event, now=NOW)
    result = runtime.reduce_event(current.projection, older_event, now=NOW + timedelta(seconds=10))

    assert result.decision == "ignored_out_of_order"
    assert result.projection == current.projection


def test_same_event_retry_does_not_increment_projection_revision() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    event = runtime.RuntimeEvent(
        event_id="evt-idempotent",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=90),
    )

    current = runtime.reduce_event(projection, event, now=NOW)
    result = runtime.reduce_event(current.projection, event, now=NOW)

    assert result.decision == "duplicate"
    assert result.projection == current.projection


def test_different_event_reusing_the_same_stream_sequence_is_rejected() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    first_event = runtime.RuntimeEvent(
        event_id="evt-original",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
    )
    conflicting_event = runtime.RuntimeEvent(
        event_id="evt-conflict",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="failed",
        source="provider_structured",
        received_at=NOW + timedelta(seconds=1),
    )

    current = runtime.reduce_event(projection, first_event, now=NOW)
    result = runtime.reduce_event(current.projection, conflicting_event, now=NOW + timedelta(seconds=1))

    assert result.decision == "sequence_conflict"
    assert result.projection == current.projection


@pytest.mark.parametrize("terminal", ["succeeded", "failed", "cancelled", "terminated"])
def test_terminal_execution_cannot_resume_within_the_same_generation(terminal: str) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=7, writer_producer_epoch="producer-current")
    terminal_event = runtime.RuntimeEvent(
        event_id=f"evt-{terminal}",
        generation=7,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value=terminal,
        source="provider_structured",
        received_at=NOW,
    )
    resume_event = runtime.RuntimeEvent(
        event_id="evt-impossible-resume",
        generation=7,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=2,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW + timedelta(seconds=1),
    )

    current = runtime.reduce_event(projection, terminal_event, now=NOW)
    result = runtime.reduce_event(current.projection, resume_event, now=NOW + timedelta(seconds=1))

    assert result.decision == "generation_terminal"
    assert result.projection == current.projection


@pytest.mark.parametrize("source", ["transcript_tail", "legacy_discovery"])
@pytest.mark.parametrize("terminal", ["succeeded", "failed", "cancelled", "terminated"])
def test_observational_sources_cannot_close_a_generation(source: str, terminal: str) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=7, writer_producer_epoch="producer-current")
    event = runtime.RuntimeEvent(
        event_id=f"evt-{source}-{terminal}",
        generation=7,
        producer_epoch="producer-current" if source == "transcript_tail" else "legacy-producer",
        stream_id=source,
        producer_seq=1,
        field="execution",
        value=terminal,
        source=source,
        received_at=NOW,
    )

    result = runtime.reduce_event(projection, event, now=NOW)

    assert result.decision == "terminal_source_not_allowed"
    assert result.projection == projection


def test_lower_authority_can_fill_execution_after_the_winner_expires() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    structured = runtime.RuntimeEvent(
        event_id="evt-expiring-structured",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=1),
    )
    legacy = runtime.RuntimeEvent(
        event_id="evt-legacy-after-expiry",
        generation=1,
        producer_epoch="legacy-producer",
        stream_id="legacy-discovery",
        producer_seq=1,
        field="execution",
        value="idle",
        source="legacy_discovery",
        received_at=NOW + timedelta(seconds=2),
        valid_until=NOW + timedelta(seconds=122),
    )

    current = runtime.reduce_event(projection, structured, now=NOW)
    result = runtime.reduce_event(current.projection, legacy, now=NOW + timedelta(seconds=2))

    assert result.decision == "applied"
    assert result.projection.execution.value == "idle"
    assert result.projection.revision == 2


def test_expiry_materializes_unknown_and_increments_projection_revision() -> None:
    runtime = runtime_fabric()
    assert hasattr(runtime, "expire_projection"), "Expiry reducer is not implemented"
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    running = runtime.RuntimeEvent(
        event_id="evt-running",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=90),
    )
    current = runtime.reduce_event(projection, running, now=NOW).projection

    before_expiry = runtime.expire_projection(current, now=NOW + timedelta(seconds=89))
    expired = runtime.expire_projection(current, now=NOW + timedelta(seconds=90))

    assert before_expiry.decision == "no_expiry"
    assert before_expiry.projection == current
    assert expired.decision == "expired"
    assert expired.projection.execution.value == "unknown"
    assert expired.projection.execution.event_id is not None
    assert expired.projection.execution.event_id.startswith("expiry:")
    assert len(expired.projection.execution.event_id) <= 64
    assert expired.projection.execution.source == "server_expiry"
    assert expired.projection.revision == current.revision + 1


def test_terminal_execution_does_not_expire_within_its_generation() -> None:
    runtime = runtime_fabric()
    assert hasattr(runtime, "expire_projection"), "Expiry reducer is not implemented"
    projection = runtime.RuntimeProjection.initial(generation=1, writer_producer_epoch="producer-current")
    terminal = runtime.RuntimeEvent(
        event_id="evt-terminal",
        generation=1,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="failed",
        source="provider_structured",
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=1),
    )
    current = runtime.reduce_event(projection, terminal, now=NOW).projection

    result = runtime.expire_projection(current, now=NOW + timedelta(days=1))

    assert result.decision == "no_expiry"
    assert result.projection == current


def test_cancel_intent_does_not_claim_that_runtime_execution_stopped() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    running = runtime.RuntimeEvent(
        event_id="evt-running-before-cancel",
        generation=2,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=1,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=90),
    )
    cancel = runtime.RuntimeEvent(
        event_id="evt-cancel-request",
        generation=2,
        producer_epoch="server",
        stream_id="control",
        producer_seq=1,
        field="control",
        value="cancel_requested",
        source="human_control",
        received_at=NOW + timedelta(seconds=1),
        valid_until=NOW + timedelta(seconds=61),
    )

    current = runtime.reduce_event(projection, running, now=NOW)
    result = runtime.reduce_event(current.projection, cancel, now=NOW + timedelta(seconds=1))

    assert result.decision == "applied"
    assert result.projection.control.value == "cancel_requested"
    assert result.projection.execution.value == "running"
    assert result.projection.revision == 2


@pytest.mark.parametrize(("higher", "lower"), CONTROL_SOURCE_PAIRS)
def test_control_intent_uses_field_specific_source_precedence(higher: str, lower: str) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    lower_event = runtime.RuntimeEvent(
        event_id=f"evt-{lower}",
        generation=2,
        producer_epoch="server",
        stream_id=lower,
        producer_seq=1,
        field="control",
        value="start_requested",
        source=lower,
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=60),
    )
    higher_event = runtime.RuntimeEvent(
        event_id=f"evt-{higher}",
        generation=2,
        producer_epoch="server",
        stream_id=higher,
        producer_seq=1,
        field="control",
        value="cancel_requested",
        source=higher,
        received_at=NOW + timedelta(seconds=1),
        valid_until=NOW + timedelta(seconds=61),
    )

    lower_result = runtime.reduce_event(projection, lower_event, now=NOW)
    higher_result = runtime.reduce_event(lower_result.projection, higher_event, now=NOW + timedelta(seconds=1))
    rollback = runtime.reduce_event(higher_result.projection, lower_event, now=NOW + timedelta(seconds=2))

    assert lower_result.decision == "applied"
    assert higher_result.decision == "applied"
    assert higher_result.projection.control.value == "cancel_requested"
    assert rollback.decision == "ignored_lower_authority"
    assert rollback.projection == higher_result.projection


def test_permission_attention_and_acknowledgement_are_separate_fields() -> None:
    runtime = runtime_fabric()
    assert "request_id" in inspect.signature(runtime.RuntimeEvent).parameters
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    requested = runtime.RuntimeEvent(
        event_id="evt-permission-request",
        generation=2,
        producer_epoch="server",
        stream_id="permissions",
        producer_seq=1,
        field="attention_kind",
        value="permission",
        source="server_request",
        received_at=NOW,
        request_id="permission-1",
    )
    seen = runtime.RuntimeEvent(
        event_id="evt-permission-seen",
        generation=2,
        producer_epoch="server",
        stream_id="attention-ack",
        producer_seq=1,
        field="attention_ack",
        value="seen",
        source="human_ack",
        received_at=NOW + timedelta(seconds=1),
        request_id="permission-1",
    )

    pending = runtime.reduce_event(projection, requested, now=NOW)
    acknowledged = runtime.reduce_event(pending.projection, seen, now=NOW + timedelta(seconds=1))

    assert pending.decision == "applied"
    assert pending.projection.attention_kind.value == "permission"
    assert pending.projection.attention_kind.request_id == "permission-1"
    assert pending.projection.attention_ack.value == "unseen"
    assert pending.projection.execution.value == "unknown"
    assert pending.projection.revision == 1
    assert acknowledged.decision == "applied"
    assert acknowledged.projection.attention_kind.value == "permission"
    assert acknowledged.projection.attention_ack.value == "seen"
    assert acknowledged.projection.attention_ack.request_id == "permission-1"
    assert acknowledged.projection.revision == 2


def test_acknowledgement_for_another_request_cannot_resolve_active_attention() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    requested = runtime.RuntimeEvent(
        event_id="evt-active-permission",
        generation=2,
        producer_epoch="server",
        stream_id="permissions",
        producer_seq=1,
        field="attention_kind",
        value="permission",
        source="server_request",
        received_at=NOW,
        request_id="permission-active",
    )
    wrong_ack = runtime.RuntimeEvent(
        event_id="evt-wrong-ack",
        generation=2,
        producer_epoch="server",
        stream_id="attention-ack",
        producer_seq=1,
        field="attention_ack",
        value="resolved",
        source="human_ack",
        received_at=NOW + timedelta(seconds=1),
        request_id="permission-old",
    )

    current = runtime.reduce_event(projection, requested, now=NOW)
    result = runtime.reduce_event(current.projection, wrong_ack, now=NOW + timedelta(seconds=1))

    assert result.decision == "attention_request_mismatch"
    assert result.projection == current.projection


def test_new_evidence_for_the_same_request_does_not_make_seen_attention_unseen() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    requested = runtime.RuntimeEvent(
        event_id="evt-request",
        generation=2,
        producer_epoch="server",
        stream_id="permissions",
        producer_seq=1,
        field="attention_kind",
        value="permission",
        source="server_request",
        received_at=NOW,
        request_id="permission-1",
    )
    seen = runtime.RuntimeEvent(
        event_id="evt-seen",
        generation=2,
        producer_epoch="server",
        stream_id="attention-ack",
        producer_seq=1,
        field="attention_ack",
        value="seen",
        source="human_ack",
        received_at=NOW + timedelta(seconds=1),
        request_id="permission-1",
    )
    refreshed = runtime.RuntimeEvent(
        event_id="evt-request-refreshed",
        generation=2,
        producer_epoch="server",
        stream_id="permissions",
        producer_seq=2,
        field="attention_kind",
        value="permission",
        source="server_request",
        received_at=NOW + timedelta(seconds=2),
        request_id="permission-1",
    )

    current = runtime.reduce_event(projection, requested, now=NOW).projection
    current = runtime.reduce_event(current, seen, now=NOW + timedelta(seconds=1)).projection
    result = runtime.reduce_event(current, refreshed, now=NOW + timedelta(seconds=2))

    assert result.decision == "applied"
    assert result.projection.attention_ack.value == "seen"
    assert result.projection.attention_ack.request_id == "permission-1"


def test_matching_permission_resolution_closes_only_attention_not_execution() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    requested = runtime.RuntimeEvent(
        event_id="evt-request",
        generation=2,
        producer_epoch="server",
        stream_id="permissions",
        producer_seq=1,
        field="attention_kind",
        value="permission",
        source="server_request",
        received_at=NOW,
        request_id="permission-1",
    )
    resolved = runtime.RuntimeEvent(
        event_id="evt-resolved",
        generation=2,
        producer_epoch="server",
        stream_id="permissions",
        producer_seq=2,
        field="attention_kind",
        value="none",
        source="server_request",
        received_at=NOW + timedelta(seconds=1),
        request_id="permission-1",
    )

    current = runtime.reduce_event(projection, requested, now=NOW)
    result = runtime.reduce_event(current.projection, resolved, now=NOW + timedelta(seconds=1))

    assert result.decision == "applied"
    assert result.projection.attention_kind.value == "none"
    assert result.projection.attention_ack.value == "resolved"
    assert result.projection.attention_ack.request_id == "permission-1"
    assert result.projection.execution.value == "unknown"
    assert result.projection.revision == 2


def test_resolution_for_an_old_request_cannot_close_active_attention() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    requested = runtime.RuntimeEvent(
        event_id="evt-active-request",
        generation=2,
        producer_epoch="server",
        stream_id="permissions",
        producer_seq=2,
        field="attention_kind",
        value="permission",
        source="server_request",
        received_at=NOW,
        request_id="permission-active",
    )
    stale_resolution = runtime.RuntimeEvent(
        event_id="evt-stale-resolution",
        generation=2,
        producer_epoch="server",
        stream_id="permissions",
        producer_seq=3,
        field="attention_kind",
        value="none",
        source="server_request",
        received_at=NOW + timedelta(seconds=1),
        request_id="permission-old",
    )

    current = runtime.reduce_event(projection, requested, now=NOW)
    result = runtime.reduce_event(current.projection, stale_resolution, now=NOW + timedelta(seconds=1))

    assert result.decision == "attention_request_mismatch"
    assert result.projection == current.projection


@pytest.mark.parametrize(("higher", "lower"), ATTENTION_SOURCE_PAIRS)
def test_attention_kind_uses_field_specific_source_precedence(higher: str, lower: str) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")

    def producer(source: str) -> str:
        if source == "server_request":
            return "server"
        if source == "legacy_discovery":
            return "legacy-producer"
        return "producer-current"

    lower_event = runtime.RuntimeEvent(
        event_id=f"evt-{lower}",
        generation=2,
        producer_epoch=producer(lower),
        stream_id=lower,
        producer_seq=1,
        field="attention_kind",
        value="user_input",
        source=lower,
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=60),
        request_id="request-lower",
    )
    higher_event = runtime.RuntimeEvent(
        event_id=f"evt-{higher}",
        generation=2,
        producer_epoch=producer(higher),
        stream_id=higher,
        producer_seq=1,
        field="attention_kind",
        value="permission",
        source=higher,
        received_at=NOW + timedelta(seconds=1),
        valid_until=NOW + timedelta(seconds=61),
        request_id="request-higher",
    )

    lower_result = runtime.reduce_event(projection, lower_event, now=NOW)
    higher_result = runtime.reduce_event(lower_result.projection, higher_event, now=NOW + timedelta(seconds=1))
    rollback = runtime.reduce_event(higher_result.projection, lower_event, now=NOW + timedelta(seconds=2))

    assert lower_result.decision == "applied"
    assert higher_result.decision == "applied"
    assert higher_result.projection.attention_kind.value == "permission"
    assert higher_result.projection.attention_ack.value == "unseen"
    assert rollback.decision == "ignored_lower_authority"
    assert rollback.projection == higher_result.projection


@pytest.mark.parametrize(
    ("field", "higher_source", "lower_source", "higher_value", "lower_value"),
    [
        ("connectivity", "runtime_heartbeat", "legacy_discovery", "online", "offline"),
        ("health", "adapter_diagnostic", "validation_failure", "healthy", "error"),
    ],
)
def test_connectivity_and_health_use_their_own_source_precedence(
    field: str,
    higher_source: str,
    lower_source: str,
    higher_value: str,
    lower_value: str,
) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    higher = runtime.RuntimeEvent(
        event_id=f"evt-{higher_source}",
        generation=2,
        producer_epoch="producer-current",
        stream_id=field,
        producer_seq=1,
        field=field,
        value=higher_value,
        source=higher_source,
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=90),
    )
    lower = runtime.RuntimeEvent(
        event_id=f"evt-{lower_source}",
        generation=2,
        producer_epoch="producer-current",
        stream_id=f"{field}-fallback",
        producer_seq=1,
        field=field,
        value=lower_value,
        source=lower_source,
        received_at=NOW + timedelta(seconds=1),
        valid_until=NOW + timedelta(seconds=91),
    )

    current = runtime.reduce_event(projection, higher, now=NOW)
    result = runtime.reduce_event(current.projection, lower, now=NOW + timedelta(seconds=1))

    assert current.decision == "applied"
    assert result.decision == "ignored_lower_authority"
    assert getattr(result.projection, field).value == higher_value
    assert result.projection == current.projection


def test_expiry_materializes_each_expired_non_terminal_field_in_one_revision() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    events = [
        runtime.RuntimeEvent(
            event_id="evt-control",
            generation=2,
            producer_epoch="server",
            stream_id="control",
            producer_seq=1,
            field="control",
            value="cancel_requested",
            source="human_control",
            received_at=NOW,
            valid_until=NOW + timedelta(seconds=1),
        ),
        runtime.RuntimeEvent(
            event_id="evt-execution",
            generation=2,
            producer_epoch="producer-current",
            stream_id="provider-events",
            producer_seq=1,
            field="execution",
            value="running",
            source="provider_structured",
            received_at=NOW,
            valid_until=NOW + timedelta(seconds=1),
        ),
        runtime.RuntimeEvent(
            event_id="evt-connectivity",
            generation=2,
            producer_epoch="producer-current",
            stream_id="connectivity",
            producer_seq=1,
            field="connectivity",
            value="online",
            source="runtime_heartbeat",
            received_at=NOW,
            valid_until=NOW + timedelta(seconds=1),
        ),
        runtime.RuntimeEvent(
            event_id="evt-health",
            generation=2,
            producer_epoch="producer-current",
            stream_id="health",
            producer_seq=1,
            field="health",
            value="healthy",
            source="adapter_diagnostic",
            received_at=NOW,
            valid_until=NOW + timedelta(seconds=1),
        ),
    ]
    current = projection
    for event in events:
        current = runtime.reduce_event(current, event, now=NOW).projection

    result = runtime.expire_projection(current, now=NOW + timedelta(seconds=1))

    assert result.decision == "expired"
    assert result.projection.control.value == "unknown"
    assert result.projection.execution.value == "unknown"
    assert result.projection.connectivity.value == "unknown"
    assert result.projection.health.value == "unknown"
    assert result.projection.revision == current.revision + 1


def test_expiry_materializes_attention_ack_instead_of_leaving_seen_stale() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    requested = runtime.reduce_event(
        projection,
        runtime.RuntimeEvent(
            event_id="evt-attention-request",
            generation=2,
            producer_epoch="producer-current",
            stream_id="provider-events",
            producer_seq=1,
            field="attention_kind",
            value="permission",
            source="provider_structured",
            received_at=NOW,
            valid_until=NOW + timedelta(seconds=1),
            request_id="permission-1",
        ),
        now=NOW,
    ).projection
    assert requested.attention_ack.value == "unseen"
    assert requested.attention_ack.valid_until == NOW + timedelta(seconds=1)
    unseen_expired = runtime.expire_projection(
        requested,
        now=NOW + timedelta(seconds=1),
    )
    assert unseen_expired.projection.attention_ack.value == "unknown"
    acknowledged = runtime.reduce_event(
        requested,
        runtime.RuntimeEvent(
            event_id="evt-attention-ack",
            generation=2,
            producer_epoch="server",
            stream_id="attention-ack",
            producer_seq=1,
            field="attention_ack",
            value="seen",
            source="human_ack",
            received_at=NOW,
            valid_until=NOW + timedelta(seconds=1),
            request_id="permission-1",
        ),
        now=NOW,
    ).projection

    result = runtime.expire_projection(acknowledged, now=NOW + timedelta(seconds=1))

    assert result.decision == "expired"
    assert result.projection.attention_kind.value == "unknown"
    assert result.projection.attention_ack.value == "unknown"
    assert result.projection.attention_ack.request_id == "permission-1"


def test_resolved_attention_cannot_be_downgraded_by_a_late_seen_ack() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    requested = runtime.reduce_event(
        projection,
        runtime.RuntimeEvent(
            event_id="evt-request",
            generation=2,
            producer_epoch="producer-current",
            stream_id="provider-events",
            producer_seq=1,
            field="attention_kind",
            value="permission",
            source="provider_structured",
            received_at=NOW,
            request_id="permission-1",
        ),
        now=NOW,
    ).projection
    resolved = runtime.reduce_event(
        requested,
        runtime.RuntimeEvent(
            event_id="evt-resolved",
            generation=2,
            producer_epoch="producer-current",
            stream_id="provider-events",
            producer_seq=2,
            field="attention_kind",
            value="none",
            source="provider_structured",
            received_at=NOW + timedelta(seconds=1),
            request_id="permission-1",
        ),
        now=NOW + timedelta(seconds=1),
    ).projection

    late_seen = runtime.reduce_event(
        resolved,
        runtime.RuntimeEvent(
            event_id="evt-late-seen",
            generation=2,
            producer_epoch="server",
            stream_id="attention-ack",
            producer_seq=1,
            field="attention_ack",
            value="seen",
            source="human_ack",
            received_at=NOW + timedelta(seconds=2),
            request_id="permission-1",
        ),
        now=NOW + timedelta(seconds=2),
    )

    assert resolved.attention_kind.value == "none"
    assert resolved.attention_ack.value == "resolved"
    assert late_seen.decision == "attention_request_inactive"
    assert late_seen.projection == resolved


@pytest.mark.parametrize(
    ("acked_through", "sequences", "expected_contiguous", "expected_missing", "expected_pending"),
    [
        (0, [1, 2], 2, [], []),
        (9, [10, 12], 10, [11], [12]),
        (9, [12, 10], 10, [11], [12]),
        (9, [9, 10, 10], 10, [], []),
    ],
)
def test_sequence_gap_analysis_is_deterministic(
    acked_through: int,
    sequences: list[int],
    expected_contiguous: int,
    expected_missing: list[int],
    expected_pending: list[int],
) -> None:
    runtime = runtime_fabric()
    assert hasattr(runtime, "analyze_sequences"), "Sequence gap analysis is not implemented"

    result = runtime.analyze_sequences(acked_through=acked_through, sequences=sequences)

    assert result.acked_through == expected_contiguous
    assert result.missing == tuple(expected_missing)
    assert result.pending == tuple(expected_pending)


def test_sequence_gap_analysis_rejects_negative_cursor_or_sequence() -> None:
    runtime = runtime_fabric()

    with pytest.raises(ValueError, match="non-negative"):
        runtime.analyze_sequences(acked_through=-1, sequences=[1])
    with pytest.raises(ValueError, match="positive"):
        runtime.analyze_sequences(acked_through=0, sequences=[0])


def test_sequence_gap_analysis_rejects_an_unbounded_pending_window() -> None:
    runtime = runtime_fabric()

    with pytest.raises(ValueError, match="window"):
        runtime.analyze_sequences(acked_through=0, sequences=[1_000_000], max_window=256)


CAPABILITY_PRECEDENCE = ["provider_structured", "worker_snapshot", "configured_fallback"]


@pytest.mark.parametrize(("higher", "lower"), list(combinations(CAPABILITY_PRECEDENCE, 2)))
def test_capability_values_use_live_field_specific_precedence(higher: str, lower: str) -> None:
    runtime = runtime_fabric()
    assert hasattr(runtime, "reduce_capability"), "Capability reducer is not implemented"
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    lower_event = runtime.CapabilityEvent(
        event_id=f"evt-{lower}",
        generation=2,
        producer_epoch="server" if lower == "configured_fallback" else "producer-current",
        stream_id=lower,
        producer_seq=1,
        capability_key="model.gpt-5",
        value={"available": False},
        availability="known",
        source=lower,
        received_at=NOW,
        valid_until=NOW + timedelta(minutes=5),
    )
    higher_event = runtime.CapabilityEvent(
        event_id=f"evt-{higher}",
        generation=2,
        producer_epoch="producer-current",
        stream_id=higher,
        producer_seq=1,
        capability_key="model.gpt-5",
        value={"available": True, "modes": ["plan", "default"]},
        availability="known",
        source=higher,
        received_at=NOW + timedelta(seconds=1),
        valid_until=NOW + timedelta(minutes=5, seconds=1),
    )

    current = runtime.reduce_capability(projection, lower_event, now=NOW)
    upgraded = runtime.reduce_capability(current.projection, higher_event, now=NOW + timedelta(seconds=1))
    rollback = runtime.reduce_capability(upgraded.projection, lower_event, now=NOW + timedelta(seconds=2))

    assert current.decision == "applied"
    assert upgraded.decision == "applied"
    assert upgraded.projection.capabilities[0].value["available"] is True
    assert rollback.decision == "ignored_lower_authority"
    assert rollback.projection == upgraded.projection


def test_expired_capability_becomes_unknown_without_reusing_configured_value() -> None:
    runtime = runtime_fabric()
    assert hasattr(runtime, "reduce_capability"), "Capability reducer is not implemented"
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    event = runtime.CapabilityEvent(
        event_id="evt-capability",
        generation=2,
        producer_epoch="producer-current",
        stream_id="capabilities",
        producer_seq=1,
        capability_key="permission.native",
        value=True,
        availability="known",
        source="provider_structured",
        received_at=NOW,
        valid_until=NOW + timedelta(seconds=1),
    )
    current = runtime.reduce_capability(projection, event, now=NOW).projection

    expired = runtime.expire_projection(current, now=NOW + timedelta(seconds=1))

    assert expired.decision == "expired"
    assert expired.projection.capabilities[0].capability_key == "permission.native"
    assert expired.projection.capabilities[0].availability == "unknown"
    assert expired.projection.capabilities[0].value is None
    assert expired.projection.capabilities[0].source == "server_expiry"
    assert expired.projection.revision == current.revision + 1


@pytest.mark.parametrize(("capability_key", "availability"), [("", "known"), ("permission.native", "maybe")])
def test_capability_reducer_rejects_unregistered_shape(capability_key: str, availability: str) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    event = runtime.CapabilityEvent(
        event_id="evt-invalid-capability",
        generation=2,
        producer_epoch="producer-current",
        stream_id="capabilities",
        producer_seq=1,
        capability_key=capability_key,
        value=True,
        availability=availability,
        source="provider_structured",
        received_at=NOW,
    )

    result = runtime.reduce_capability(projection, event, now=NOW)

    assert result.decision == "invalid_capability"
    assert result.projection == projection


def test_structured_timeline_item_cannot_be_downgraded_by_transcript_or_legacy_replace() -> None:
    runtime = runtime_fabric()
    assert hasattr(runtime, "reduce_timeline_item"), "Timeline reducer is not implemented"
    structured = runtime.TimelineItemEvent(
        event_id="evt-item-structured",
        generation=3,
        producer_epoch="producer-current",
        stream_id="timeline",
        producer_seq=1,
        provider_item_id="provider-item-1",
        provider_revision=3,
        text="authoritative content",
        source="provider_structured",
        received_at=NOW,
    )
    transcript = runtime.TimelineItemEvent(
        event_id="evt-item-transcript",
        generation=3,
        producer_epoch="producer-current",
        stream_id="transcript",
        producer_seq=1,
        provider_item_id="provider-item-1",
        provider_revision=None,
        text="older transcript content",
        source="transcript_backfill",
        received_at=NOW + timedelta(seconds=1),
    )
    legacy = runtime.TimelineItemEvent(
        event_id="evt-item-legacy",
        generation=3,
        producer_epoch="legacy-producer",
        stream_id="legacy-timeline",
        producer_seq=1,
        provider_item_id="provider-item-1",
        provider_revision=None,
        text="legacy replacement content",
        source="legacy_replace",
        received_at=NOW + timedelta(seconds=2),
    )

    current = runtime.reduce_timeline_item(
        None,
        structured,
        generation=3,
        writer_producer_epoch="producer-current",
    )
    transcript_result = runtime.reduce_timeline_item(
        current.item,
        transcript,
        generation=3,
        writer_producer_epoch="producer-current",
    )
    legacy_result = runtime.reduce_timeline_item(
        current.item,
        legacy,
        generation=3,
        writer_producer_epoch="producer-current",
    )

    assert current.decision == "applied"
    assert transcript_result.decision == "ignored_lower_authority"
    assert legacy_result.decision == "ignored_lower_authority"
    assert transcript_result.item == current.item
    assert legacy_result.item == current.item


def test_transcript_can_fill_a_missing_timeline_item() -> None:
    runtime = runtime_fabric()
    assert hasattr(runtime, "reduce_timeline_item"), "Timeline reducer is not implemented"
    transcript = runtime.TimelineItemEvent(
        event_id="evt-backfill",
        generation=3,
        producer_epoch="producer-current",
        stream_id="transcript",
        producer_seq=4,
        provider_item_id="provider-item-missing",
        provider_revision=None,
        text="bounded backfill",
        source="transcript_backfill",
        received_at=NOW,
    )

    result = runtime.reduce_timeline_item(
        None,
        transcript,
        generation=3,
        writer_producer_epoch="producer-current",
    )

    assert result.decision == "applied"
    assert result.item.provider_item_id == "provider-item-missing"
    assert result.item.text == "bounded backfill"
    assert result.item.source == "transcript_backfill"


def test_structured_timeline_requires_a_higher_provider_revision_to_edit_an_item() -> None:
    runtime = runtime_fabric()
    assert hasattr(runtime, "reduce_timeline_item"), "Timeline reducer is not implemented"

    def event(event_id: str, revision: int, text: str, sequence: int) -> object:
        return runtime.TimelineItemEvent(
            event_id=event_id,
            generation=3,
            producer_epoch="producer-current",
            stream_id="timeline",
            producer_seq=sequence,
            provider_item_id="provider-item-1",
            provider_revision=revision,
            text=text,
            source="provider_structured",
            received_at=NOW + timedelta(seconds=sequence),
        )

    current = runtime.reduce_timeline_item(
        None,
        event("evt-rev-3", 3, "revision 3", 1),
        generation=3,
        writer_producer_epoch="producer-current",
    )
    older = runtime.reduce_timeline_item(
        current.item,
        event("evt-rev-2", 2, "revision 2", 2),
        generation=3,
        writer_producer_epoch="producer-current",
    )
    newer = runtime.reduce_timeline_item(
        current.item,
        event("evt-rev-4", 4, "revision 4", 3),
        generation=3,
        writer_producer_epoch="producer-current",
    )

    assert older.decision == "ignored_provider_revision"
    assert older.item == current.item
    assert newer.decision == "applied"
    assert newer.item.provider_revision == 4
    assert newer.item.text == "revision 4"


@pytest.mark.parametrize(("provider_item_id", "provider_revision"), [("", 1), ("provider-item", -1)])
def test_timeline_reducer_rejects_invalid_provider_identity(
    provider_item_id: str,
    provider_revision: int,
) -> None:
    runtime = runtime_fabric()
    event = runtime.TimelineItemEvent(
        event_id="evt-invalid-timeline",
        generation=3,
        producer_epoch="producer-current",
        stream_id="timeline",
        producer_seq=1,
        provider_item_id=provider_item_id,
        provider_revision=provider_revision,
        text="content",
        source="provider_structured",
        received_at=NOW,
    )

    result = runtime.reduce_timeline_item(
        None,
        event,
        generation=3,
        writer_producer_epoch="producer-current",
    )

    assert result.decision == "invalid_item_identity"
    assert result.item is None


@pytest.mark.parametrize(
    ("field", "value", "source"),
    [
        ("control", "running", "human_control"),
        ("execution", "cancel_requested", "provider_structured"),
        ("attention_kind", "running", "server_request"),
        ("attention_ack", "permission", "human_ack"),
        ("connectivity", "running", "runtime_heartbeat"),
        ("health", "online", "adapter_diagnostic"),
    ],
)
def test_runtime_fields_reject_values_from_another_state_dimension(
    field: str,
    value: str,
    source: str,
) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    event = runtime.RuntimeEvent(
        event_id="evt-invalid-value",
        generation=2,
        producer_epoch="server" if source in {"human_control", "server_request", "human_ack"} else "producer-current",
        stream_id=field,
        producer_seq=1,
        field=field,
        value=value,
        source=source,
        received_at=NOW,
        request_id="request-1" if field.startswith("attention_") else None,
    )

    result = runtime.reduce_event(projection, event, now=NOW)

    assert result.decision == "invalid_value"
    assert result.projection == projection


@pytest.mark.parametrize("producer_seq", [0, -1])
def test_runtime_events_require_positive_producer_sequence(producer_seq: int) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    event = runtime.RuntimeEvent(
        event_id="evt-invalid-sequence",
        generation=2,
        producer_epoch="producer-current",
        stream_id="provider-events",
        producer_seq=producer_seq,
        field="execution",
        value="running",
        source="provider_structured",
        received_at=NOW,
    )

    result = runtime.reduce_event(projection, event, now=NOW)

    assert result.decision == "invalid_sequence"
    assert result.projection == projection


def test_capability_events_require_positive_producer_sequence() -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    event = runtime.CapabilityEvent(
        event_id="evt-invalid-capability-sequence",
        generation=2,
        producer_epoch="producer-current",
        stream_id="capabilities",
        producer_seq=0,
        capability_key="permission_events",
        value=True,
        availability="known",
        source="provider_structured",
        received_at=NOW,
    )

    result = runtime.reduce_capability(projection, event, now=NOW)

    assert result.decision == "invalid_sequence"
    assert result.projection == projection


def test_timeline_events_require_positive_producer_sequence() -> None:
    runtime = runtime_fabric()
    event = runtime.TimelineItemEvent(
        event_id="evt-invalid-timeline-sequence",
        generation=2,
        producer_epoch="producer-current",
        stream_id="timeline",
        producer_seq=0,
        provider_item_id="item-1",
        provider_revision=1,
        text="hello",
        source="provider_structured",
        received_at=NOW,
    )

    result = runtime.reduce_timeline_item(
        None,
        event,
        generation=2,
        writer_producer_epoch="producer-current",
    )

    assert result.decision == "invalid_sequence"
    assert result.item is None


def test_reducers_preserve_normalized_observation_provenance() -> None:
    runtime = runtime_fabric()
    observed_at = NOW - timedelta(seconds=3)
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    field_result = runtime.reduce_event(
        projection,
        runtime.RuntimeEvent(
            event_id="evt-field-provenance",
            generation=2,
            producer_epoch="producer-current",
            stream_id="provider-events",
            producer_seq=1,
            field="execution",
            value="running",
            source="provider_structured",
            received_at=NOW,
            observed_at=observed_at,
        ),
        now=NOW,
    )
    capability_result = runtime.reduce_capability(
        projection,
        runtime.CapabilityEvent(
            event_id="evt-capability-provenance",
            generation=2,
            producer_epoch="producer-current",
            stream_id="capabilities",
            producer_seq=1,
            capability_key="permission_events",
            value=True,
            availability="known",
            source="provider_structured",
            received_at=NOW,
            observed_at=observed_at,
        ),
        now=NOW,
    )
    timeline_result = runtime.reduce_timeline_item(
        None,
        runtime.TimelineItemEvent(
            event_id="evt-timeline-provenance",
            generation=2,
            producer_epoch="producer-current",
            stream_id="timeline",
            producer_seq=1,
            provider_item_id="item-1",
            provider_revision=1,
            text="hello",
            source="provider_structured",
            received_at=NOW,
            observed_at=observed_at,
        ),
        generation=2,
        writer_producer_epoch="producer-current",
    )

    assert field_result.projection.execution.observed_at == observed_at
    assert capability_result.projection.capabilities[0].observed_at == observed_at
    assert timeline_result.item is not None
    assert timeline_result.item.observed_at == observed_at


@pytest.mark.parametrize(("field", "value", "source"), [("attention_kind", "permission", "server_request"), ("attention_ack", "seen", "human_ack")])
def test_attention_events_require_a_non_empty_request_id(field: str, value: str, source: str) -> None:
    runtime = runtime_fabric()
    projection = runtime.RuntimeProjection.initial(generation=2, writer_producer_epoch="producer-current")
    event = runtime.RuntimeEvent(
        event_id="evt-missing-request",
        generation=2,
        producer_epoch="server",
        stream_id=field,
        producer_seq=1,
        field=field,
        value=value,
        source=source,
        received_at=NOW,
        request_id=None,
    )

    result = runtime.reduce_event(projection, event, now=NOW)

    assert result.decision == "attention_request_required"
    assert result.projection == projection
