from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, fields
from itertools import chain
from typing import Final


class WorkGraphContractError(ValueError):
    """Raised when an in-memory Work Graph contract fails closed."""


RELATION_KINDS: Final[frozenset[str]] = frozenset({"parent", "blocks", "related"})
STEP_KINDS: Final[frozenset[str]] = frozenset(
    {"plan", "research", "implement", "test", "review", "release", "custom"}
)
TASK_LIFECYCLE_STATES: Final[frozenset[str]] = frozenset({"active", "archived"})
EXECUTION_STATES: Final[frozenset[str]] = frozenset(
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
REVIEW_STATES: Final[frozenset[str]] = frozenset(
    {"not_requested", "pending", "changes_requested", "accepted", "rejected"}
)
ATTENTION_STATES: Final[frozenset[str]] = frozenset(
    {"none", "blocked", "approval_required", "review_required"}
)
RUN_STATES: Final[frozenset[str]] = frozenset(
    {"draft", "active", "succeeded", "failed", "cancelled", "superseded"}
)


@dataclass(frozen=True)
class WorkGraphLimits:
    max_tasks_per_project: int = 1000
    max_relations_per_project: int = 2000
    max_steps_per_run: int = 128
    max_dependencies_per_run: int = 512
    max_checkpoint_bytes: int = 64 * 1024
    max_handoff_bytes: int = 128 * 1024
    max_artifacts_per_proposal: int = 256
    max_review_note_bytes: int = 20 * 1024
    max_receipt_response_bytes: int = 64 * 1024

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0:
                raise WorkGraphContractError(f"invalid work graph limit: {field.name}")


def canonical_sha256(value: object) -> str:
    """Hash a value using the Work Graph canonical JSON encoding."""

    try:
        _reject_non_string_object_keys(value)
        body = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(body.encode("utf-8")).hexdigest()
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise WorkGraphContractError("value is not canonical JSON") from exc


def _reject_non_string_object_keys(value: object, seen: set[int] | None = None) -> None:
    if seen is None:
        seen = set()
    if isinstance(value, dict):
        identity = id(value)
        if identity in seen:
            return
        seen.add(identity)
        if any(type(key) is not str for key in value):
            raise WorkGraphContractError("value is not canonical JSON")
        for nested in value.values():
            _reject_non_string_object_keys(nested, seen)
        seen.remove(identity)
    elif isinstance(value, (list, tuple)):
        identity = id(value)
        if identity in seen:
            return
        seen.add(identity)
        for nested in value:
            _reject_non_string_object_keys(nested, seen)
        seen.remove(identity)


def canonical_relation(kind: str, source: str, target: str) -> tuple[str, str]:
    _require_enum(kind, RELATION_KINDS, "relation")
    if (
        not isinstance(source, str)
        or not source
        or not isinstance(target, str)
        or not target
    ):
        raise WorkGraphContractError("invalid relation endpoint")
    if source == target:
        raise WorkGraphContractError("self relation")
    if kind == "related" and target < source:
        return target, source
    return source, target


def validate_directed_edge(
    existing_edges: Iterable[tuple[str, str]],
    candidate: tuple[str, str],
    node_limit: int,
) -> None:
    """Validate the complete directed graph after adding one candidate edge."""

    if type(node_limit) is not int or node_limit <= 0:
        raise WorkGraphContractError("node_limit must be a positive integer")

    adjacency: dict[str, set[str]] = {}
    nodes: set[str] = set()
    for edge in chain(existing_edges, (candidate,)):
        source, target = _validated_edge(edge)
        if source == target:
            raise WorkGraphContractError("self edge")
        nodes.update((source, target))
        if len(nodes) > node_limit:
            raise WorkGraphContractError("graph node limit exceeded")
        adjacency.setdefault(source, set()).add(target)
        adjacency.setdefault(target, set())

    colors: dict[str, int] = {}
    for start in adjacency:
        if colors.get(start, 0) != 0:
            continue
        colors[start] = 1
        stack: list[tuple[str, Iterator[str]]] = [(start, iter(adjacency[start]))]
        while stack:
            node, children = stack[-1]
            try:
                child = next(children)
            except StopIteration:
                colors[node] = 2
                stack.pop()
                continue
            child_color = colors.get(child, 0)
            if child_color == 1:
                raise WorkGraphContractError("directed graph contains a cycle")
            if child_color == 0:
                colors[child] = 1
                stack.append((child, iter(adjacency[child])))


def _validated_edge(edge: object) -> tuple[str, str]:
    if not isinstance(edge, (tuple, list)) or len(edge) != 2:
        raise WorkGraphContractError("invalid directed edge")
    source, target = edge
    if (
        not isinstance(source, str)
        or not source
        or not isinstance(target, str)
        or not target
    ):
        raise WorkGraphContractError("invalid directed edge")
    return source, target


def project_run_execution(
    step_states: Iterable[str], explicit_run_state: str | None = None
) -> str:
    states = tuple(step_states)
    _require_enums(states, EXECUTION_STATES, "execution")
    if explicit_run_state is not None:
        _require_enum(explicit_run_state, RUN_STATES, "run")
        if explicit_run_state == "cancelled":
            return "cancelled"

    if states and all(state == "succeeded" for state in states):
        projected = "succeeded"
    elif "running" in states:
        projected = "running"
    elif "failed" in states:
        projected = "failed"
    elif "blocked" in states:
        projected = "blocked"
    elif "queued" in states:
        projected = "queued"
    else:
        projected = "not_started"

    if (
        explicit_run_state in {"succeeded", "failed"}
        and projected != explicit_run_state
    ):
        raise WorkGraphContractError("inconsistent run state")
    return projected


def derive_attention(
    review_state: str,
    step_states: Iterable[str],
    permission_required: bool = False,
    handoff_pending: bool = False,
) -> str:
    _require_enum(review_state, REVIEW_STATES, "review")
    states = tuple(step_states)
    _require_enums(states, EXECUTION_STATES, "execution")
    if type(permission_required) is not bool or type(handoff_pending) is not bool:
        raise WorkGraphContractError("invalid attention derivation flag")

    if permission_required:
        return "approval_required"
    if "failed" in states or "blocked" in states:
        return "blocked"
    if review_state in {"pending", "changes_requested"} or handoff_pending:
        return "review_required"
    return "none"


def project_legacy_task_status(
    lifecycle: str,
    execution: str,
    review: str,
    attention: str,
) -> str:
    _require_enum(lifecycle, TASK_LIFECYCLE_STATES, "lifecycle")
    _require_enum(execution, EXECUTION_STATES, "execution")
    _require_enum(review, REVIEW_STATES, "review")
    _require_enum(attention, ATTENTION_STATES, "attention")

    if lifecycle == "archived":
        return "archived"
    if review == "accepted":
        return "accepted"
    if review == "rejected":
        return "rejected"
    if attention == "approval_required":
        return "needs_approval"
    if execution == "blocked" or attention == "blocked":
        return "blocked"
    if execution == "running":
        return "working"
    if execution == "queued":
        return "queued"
    if execution == "succeeded" and review == "pending":
        return "ready_to_review"
    if execution == "failed":
        return "failed"
    if execution == "cancelled":
        return "cancelled"
    return "draft"


def _require_enum(value: object, allowed: frozenset[str], label: str) -> None:
    if not isinstance(value, str) or value not in allowed:
        message = (
            "unknown relation kind" if label == "relation" else f"unknown {label} state"
        )
        raise WorkGraphContractError(message)


def _require_enums(
    values: Iterable[object], allowed: frozenset[str], label: str
) -> None:
    for value in values:
        _require_enum(value, allowed, label)


__all__ = [
    "ATTENTION_STATES",
    "EXECUTION_STATES",
    "RELATION_KINDS",
    "REVIEW_STATES",
    "RUN_STATES",
    "STEP_KINDS",
    "TASK_LIFECYCLE_STATES",
    "WorkGraphContractError",
    "WorkGraphLimits",
    "canonical_relation",
    "canonical_sha256",
    "derive_attention",
    "project_legacy_task_status",
    "project_run_execution",
    "validate_directed_edge",
]

def frozen_automated_checks(revision, expected_digest: str | None = None) -> dict[str, str]:
    """A v2 revision cannot silently become manual after a corrupted or stale read."""
    from agenthub_protocol.verification import automated_checks

    try:
        criteria = json.loads(revision.acceptance_criteria_json)
        checks = automated_checks(criteria)
        if revision.criterion_schema_version == 1 and not checks:
            return {}
        if (revision.criterion_schema_version != 2 or not checks
                or canonical_sha256(criteria) != revision.criterion_digest
                or (expected_digest is not None and revision.criterion_digest != expected_digest)
                or canonical_sha256({"title": revision.canonical_title, "brief": revision.canonical_brief_markdown,
                                     "criteria": criteria}) != revision.envelope_sha256):
            raise ValueError("Frozen acceptance criteria changed")
        return checks
    except (AttributeError, TypeError, KeyError, RecursionError, ValueError) as error:
        raise ValueError("Invalid frozen acceptance criteria") from error
