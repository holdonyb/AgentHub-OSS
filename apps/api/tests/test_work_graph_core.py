from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import FrozenInstanceError, asdict

import pytest

from app.core.work_graph import (
    ATTENTION_STATES,
    EXECUTION_STATES,
    RELATION_KINDS,
    REVIEW_STATES,
    RUN_STATES,
    STEP_KINDS,
    TASK_LIFECYCLE_STATES,
    WorkGraphContractError,
    WorkGraphLimits,
    canonical_relation,
    canonical_sha256,
    derive_attention,
    project_legacy_task_status,
    project_run_execution,
    validate_directed_edge,
)


def test_contract_enums_are_exact_and_immutable() -> None:
    assert RELATION_KINDS == frozenset({"parent", "blocks", "related"})
    assert STEP_KINDS == frozenset(
        {"plan", "research", "implement", "test", "review", "release", "custom"}
    )
    assert TASK_LIFECYCLE_STATES == frozenset({"active", "archived"})
    assert EXECUTION_STATES == frozenset(
        {
            "not_started",
            "queued",
            "running",
            "blocked",
            "succeeded",
            "failed",
            "cancelled",
        }
    )
    assert REVIEW_STATES == frozenset(
        {"not_requested", "pending", "changes_requested", "accepted", "rejected"}
    )
    assert ATTENTION_STATES == frozenset(
        {"none", "blocked", "approval_required", "review_required"}
    )
    assert RUN_STATES == frozenset(
        {"draft", "active", "succeeded", "failed", "cancelled", "superseded"}
    )

    with pytest.raises(AttributeError):
        RELATION_KINDS.add("unknown")  # type: ignore[attr-defined]


def test_work_graph_limits_have_frozen_protocol_defaults() -> None:
    limits = WorkGraphLimits()
    assert asdict(limits) == {
        "max_tasks_per_project": 1000,
        "max_relations_per_project": 2000,
        "max_steps_per_run": 128,
        "max_dependencies_per_run": 512,
        "max_checkpoint_bytes": 64 * 1024,
        "max_handoff_bytes": 128 * 1024,
        "max_artifacts_per_proposal": 256,
        "max_review_note_bytes": 20 * 1024,
        "max_receipt_response_bytes": 64 * 1024,
    }

    with pytest.raises(FrozenInstanceError):
        limits.max_steps_per_run = 256  # type: ignore[misc]


@pytest.mark.parametrize(
    "field_name",
    [
        "max_tasks_per_project",
        "max_relations_per_project",
        "max_steps_per_run",
        "max_dependencies_per_run",
        "max_checkpoint_bytes",
        "max_handoff_bytes",
        "max_artifacts_per_proposal",
        "max_review_note_bytes",
        "max_receipt_response_bytes",
    ],
)
@pytest.mark.parametrize("invalid_value", [0, -1, 1.5, True, "1"])
def test_work_graph_limits_reject_non_positive_or_non_integer_values(
    field_name: str, invalid_value: object
) -> None:
    with pytest.raises(WorkGraphContractError, match="invalid work graph limit"):
        WorkGraphLimits(**{field_name: invalid_value})  # type: ignore[arg-type]


def test_canonical_envelope_hash_is_key_order_independent_and_unicode_stable() -> None:
    left = {"message": "任务完成", "nested": {"b": 2, "a": 1}}
    right = {"nested": {"a": 1, "b": 2}, "message": "任务完成"}
    expected_body = '{"message":"任务完成","nested":{"a":1,"b":2}}'
    expected = hashlib.sha256(expected_body.encode("utf-8")).hexdigest()

    assert canonical_sha256(left) == expected
    assert canonical_sha256(right) == expected


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_canonical_envelope_hash_rejects_non_finite_numbers(value: float) -> None:
    with pytest.raises(WorkGraphContractError, match="canonical JSON"):
        canonical_sha256({"value": value})


def test_canonical_envelope_hash_rejects_invalid_unicode() -> None:
    value = json.loads('{"unicode":"\\ud800"}')

    with pytest.raises(WorkGraphContractError, match="canonical JSON"):
        canonical_sha256(value)


def test_canonical_envelope_hash_rejects_excessively_deep_json() -> None:
    value: object = None
    for _ in range(sys.getrecursionlimit() + 50):
        value = [value]

    with pytest.raises(WorkGraphContractError, match="canonical JSON"):
        canonical_sha256(value)


@pytest.mark.parametrize(
    "value",
    [
        {"value": object()},
        {"value": {"not", "json"}},
        {1: "non-string key"},
    ],
)
def test_canonical_envelope_hash_rejects_unserializable_or_ambiguous_values(
    value: object,
) -> None:
    with pytest.raises(WorkGraphContractError, match="canonical JSON"):
        canonical_sha256(value)


def test_related_relation_canonicalizes_endpoint_order() -> None:
    assert canonical_relation("related", "tsk_z", "tsk_a") == ("tsk_a", "tsk_z")


@pytest.mark.parametrize("kind", ["parent", "blocks"])
def test_directed_relation_preserves_endpoint_order(kind: str) -> None:
    assert canonical_relation(kind, "tsk_z", "tsk_a") == ("tsk_z", "tsk_a")


def test_relation_rejects_unknown_kind_and_self_relation() -> None:
    with pytest.raises(WorkGraphContractError, match="unknown relation kind"):
        canonical_relation("depends_on", "tsk_a", "tsk_b")
    with pytest.raises(WorkGraphContractError, match="self relation"):
        canonical_relation("related", "tsk_a", "tsk_a")


def test_directed_cycle_is_rejected() -> None:
    edges = (("a", "b"), ("b", "c"))
    with pytest.raises(WorkGraphContractError, match="cycle"):
        validate_directed_edge(edges, ("c", "a"), node_limit=1000)


def test_existing_directed_cycle_is_rejected_even_when_candidate_is_unrelated() -> None:
    edges = (("a", "b"), ("b", "a"))
    with pytest.raises(WorkGraphContractError, match="cycle"):
        validate_directed_edge(edges, ("c", "d"), node_limit=1000)


def test_directed_edge_accepts_acyclic_graph_at_exact_node_bound() -> None:
    validate_directed_edge((("a", "b"),), ("b", "c"), node_limit=3)


def test_directed_edge_rejects_self_edges_and_node_bound_overflow() -> None:
    with pytest.raises(WorkGraphContractError, match="self edge"):
        validate_directed_edge((), ("a", "a"), node_limit=1)
    with pytest.raises(WorkGraphContractError, match="node limit exceeded"):
        validate_directed_edge((("a", "b"),), ("b", "c"), node_limit=2)


@pytest.mark.parametrize("node_limit", [0, -1, 1.5, True, "3"])
def test_directed_edge_rejects_invalid_node_limit(node_limit: object) -> None:
    with pytest.raises(WorkGraphContractError, match="positive integer"):
        validate_directed_edge(
            (), ("a", "b"), node_limit=node_limit  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("step_states", "explicit_run_state", "expected"),
    [
        (("succeeded", "succeeded"), None, "succeeded"),
        (("failed", "running"), None, "running"),
        (("blocked", "failed"), None, "failed"),
        (("queued", "blocked"), None, "blocked"),
        (("not_started", "queued"), None, "queued"),
        (("not_started",), None, "not_started"),
        ((), None, "not_started"),
        (("running", "failed"), "cancelled", "cancelled"),
        (("succeeded",), "succeeded", "succeeded"),
        (("failed",), "failed", "failed"),
    ],
)
def test_run_execution_projection_follows_contract_precedence(
    step_states: tuple[str, ...], explicit_run_state: str | None, expected: str
) -> None:
    assert project_run_execution(step_states, explicit_run_state) == expected


@pytest.mark.parametrize(
    ("step_states", "explicit_run_state"),
    [
        ((), "succeeded"),
        (("running",), "succeeded"),
        ((), "failed"),
        (("blocked",), "failed"),
    ],
)
def test_run_execution_rejects_inconsistent_explicit_terminal_state(
    step_states: tuple[str, ...], explicit_run_state: str
) -> None:
    with pytest.raises(WorkGraphContractError, match="inconsistent run state"):
        project_run_execution(step_states, explicit_run_state)


def test_run_execution_rejects_unknown_step_or_run_state() -> None:
    with pytest.raises(WorkGraphContractError, match="unknown execution state"):
        project_run_execution(("working",))
    with pytest.raises(WorkGraphContractError, match="unknown run state"):
        project_run_execution(("queued",), "complete")


@pytest.mark.parametrize(
    (
        "review_state",
        "step_states",
        "permission_required",
        "handoff_pending",
        "expected",
    ),
    [
        ("pending", ("failed",), True, True, "approval_required"),
        ("pending", ("running", "failed"), False, True, "blocked"),
        ("not_requested", ("blocked",), False, False, "blocked"),
        ("pending", ("succeeded",), False, False, "review_required"),
        ("changes_requested", ("succeeded",), False, False, "review_required"),
        ("not_requested", ("succeeded",), False, True, "review_required"),
        ("accepted", ("succeeded",), False, False, "none"),
    ],
)
def test_attention_is_server_derived_with_stable_precedence(
    review_state: str,
    step_states: tuple[str, ...],
    permission_required: bool,
    handoff_pending: bool,
    expected: str,
) -> None:
    assert (
        derive_attention(
            review_state,
            step_states,
            permission_required=permission_required,
            handoff_pending=handoff_pending,
        )
        == expected
    )


def test_attention_rejects_unknown_review_or_step_state() -> None:
    with pytest.raises(WorkGraphContractError, match="unknown review state"):
        derive_attention("waiting", ())
    with pytest.raises(WorkGraphContractError, match="unknown execution state"):
        derive_attention("pending", ("working",))


@pytest.mark.parametrize(
    ("lifecycle", "execution", "review", "attention", "expected"),
    [
        ("archived", "running", "accepted", "approval_required", "archived"),
        ("active", "running", "accepted", "approval_required", "accepted"),
        ("active", "running", "rejected", "approval_required", "rejected"),
        ("active", "running", "pending", "approval_required", "needs_approval"),
        ("active", "blocked", "pending", "review_required", "blocked"),
        ("active", "succeeded", "not_requested", "blocked", "blocked"),
        ("active", "running", "pending", "review_required", "working"),
        ("active", "queued", "pending", "review_required", "queued"),
        ("active", "succeeded", "pending", "review_required", "ready_to_review"),
        ("active", "failed", "pending", "review_required", "failed"),
        ("active", "cancelled", "pending", "review_required", "cancelled"),
        ("active", "not_started", "not_requested", "none", "draft"),
    ],
)
def test_legacy_status_projection_uses_exact_precedence(
    lifecycle: str,
    execution: str,
    review: str,
    attention: str,
    expected: str,
) -> None:
    assert project_legacy_task_status(lifecycle, execution, review, attention) == expected


@pytest.mark.parametrize(
    ("lifecycle", "execution", "review", "attention", "message"),
    [
        ("deleted", "queued", "pending", "none", "unknown lifecycle state"),
        ("active", "working", "pending", "none", "unknown execution state"),
        ("active", "queued", "waiting", "none", "unknown review state"),
        ("active", "queued", "pending", "urgent", "unknown attention state"),
    ],
)
def test_legacy_status_projection_rejects_unknown_enums(
    lifecycle: str,
    execution: str,
    review: str,
    attention: str,
    message: str,
) -> None:
    with pytest.raises(WorkGraphContractError, match=message):
        project_legacy_task_status(lifecycle, execution, review, attention)
