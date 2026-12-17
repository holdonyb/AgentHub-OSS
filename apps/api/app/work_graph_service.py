from __future__ import annotations

import json
import hashlib
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, defer

from app.core.audit import write_event
from app.core.job_blobs import resolve_job_payload_json, set_job_bodies
from app.core.work_graph import (
    WorkGraphContractError,
    WorkGraphLimits,
    STEP_KINDS,
    canonical_relation,
    canonical_sha256,
    frozen_automated_checks,
    derive_attention,
    project_legacy_task_status,
    project_run_execution,
    validate_directed_edge,
)
from agenthub_protocol.verification import CONTRACT_KIND, normalize_contract
from app.models import (
    AgentArtifact,
    AgentTask,
    AgentTaskExecution,
    Job,
    RuntimeConversation,
    RuntimeInstance,
    WorkAdoptionItem,
    WorkAdoptionRun,
    WorkArtifactEvidence,
    WorkArtifactVerification,
    WorkCheckpoint,
    WorkExecutionLink,
    WorkHandoff,
    WorkHandoffReceipt,
    WorkMutationReceipt,
    WorkProject,
    WorkRun,
    WorkReviewDecision,
    WorkStep,
    WorkStepDependency,
    WorkTaskHead,
    WorkTaskRelation,
    WorkTaskRevision,
    Worker,
    WorkspaceBinding,
    WorkspaceSnapshot,
    WorkspaceSnapshotReceipt,
    new_id,
    utcnow,
)


_LEGACY_STATUS_DIMENSIONS: dict[str, tuple[str, str, str, str]] = {
    "draft": ("active", "not_started", "not_requested", "none"),
    "queued": ("active", "queued", "not_requested", "none"),
    "working": ("active", "running", "not_requested", "none"),
    "blocked": ("active", "blocked", "not_requested", "blocked"),
    "ready_to_review": ("active", "succeeded", "pending", "review_required"),
    "accepted": ("active", "succeeded", "accepted", "none"),
    "rejected": ("active", "succeeded", "rejected", "none"),
    "failed": ("active", "failed", "not_requested", "blocked"),
    "cancelled": ("active", "cancelled", "not_requested", "none"),
    "needs_approval": ("active", "not_started", "not_requested", "approval_required"),
    "archived": ("archived", "not_started", "not_requested", "none"),
}

_MAX_PROJECT_DESCRIPTION_BYTES = 64 * 1024
_MAX_EVIDENCE_CONTENT_BYTES = 1024 * 1024
_EVIDENCE_PREVIEW_MIME_TYPES = frozenset({
    "text/plain", "text/markdown", "text/x-markdown", "text/x-diff",
    "text/x-patch", "application/json", "application/diff", "application/x-diff",
})


def _is_bounded_utf8(value: object, maximum_bytes: int, *, allow_empty: bool = False) -> bool:
    if not isinstance(value, str) or (not allow_empty and not value):
        return False
    try:
        return len(value.encode("utf-8")) <= maximum_bytes
    except UnicodeEncodeError:
        return False


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _canonical_json(value: object, maximum_bytes: int) -> tuple[str, int]:
    try:
        body = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        )
        canonical_sha256(value)
    except (TypeError, ValueError, OverflowError, RecursionError, WorkGraphContractError) as exc:
        raise WorkGraphServiceError("WORK_GRAPH_INVALID_PAYLOAD") from exc
    size = len(body.encode("utf-8"))
    if size > maximum_bytes:
        raise WorkGraphServiceError("WORK_GRAPH_LIMIT_EXCEEDED")
    return body, size


def _legacy_dimensions(source: AgentTask) -> tuple[str, str, str, str]:
    dimensions = _LEGACY_STATUS_DIMENSIONS[source.status]
    if source.archived_at is not None:
        return ("archived", *dimensions[1:])
    return dimensions


class WorkGraphServiceError(ValueError):
    """A stable, non-disclosing Work Graph domain failure."""


def _required_checks(revision, expected_digest):
    try:
        return frozen_automated_checks(revision, expected_digest)
    except ValueError as error:
        raise WorkGraphServiceError("WORK_GRAPH_TASK_VERSION_CONFLICT") from error


@dataclass(frozen=True)
class WorkGraphActor:
    space_id: str
    actor_class: str
    actor_id: str

    def __post_init__(self) -> None:
        if not (
            _is_bounded_utf8(self.space_id, 64)
            and _is_bounded_utf8(self.actor_class, 32)
            and _is_bounded_utf8(self.actor_id, 160)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ACTOR")


@dataclass(frozen=True)
class CreateWorkProjectCommand:
    mutation_id: str
    name: str
    description_markdown: str = ""

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.name, 240) or not _is_bounded_utf8(
            self.description_markdown, _MAX_PROJECT_DESCRIPTION_BYTES, allow_empty=True
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_PROJECT")

    def to_canonical_request(self) -> dict[str, object]:
        """The mutation ID is transport idempotency metadata, never request content."""

        return {
            "schema": "work-graph.create-project.v1",
            "name": self.name,
            "description_markdown": self.description_markdown,
        }


@dataclass(frozen=True)
class CreateWorkTaskCommand:
    mutation_id: str
    project_id: str
    expected_version: int
    title: str
    brief_markdown: str
    acceptance_criteria: tuple[str, ...]
    verification_contract: dict[str, str] | None = None

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.project_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_PROJECT")
        if type(self.expected_version) is not int or self.expected_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if (
            not _is_bounded_utf8(self.title, 240) or not self.title.strip()
            or not _is_bounded_utf8(self.brief_markdown, 64 * 1024)
            or not self.brief_markdown.strip()
            or not isinstance(self.acceptance_criteria, tuple)
            or not 1 <= len(self.acceptance_criteria) <= 64
            or any(not _is_bounded_utf8(item, 4096) or not item.strip()
                   for item in self.acceptance_criteria)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_TASK")
        if self.verification_contract is not None:
            try:
                normalized = normalize_contract(self.verification_contract, len(self.acceptance_criteria))
            except ValueError as exc:
                raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERIFICATION_CONTRACT") from exc
            object.__setattr__(self, "verification_contract", normalized)
        _canonical_json(self.to_canonical_request(), 64 * 1024)

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.create-task.v1", "project_id": self.project_id,
            "expected_version": self.expected_version, "title": self.title,
            "brief_markdown": self.brief_markdown,
            "acceptance_criteria": list(self.acceptance_criteria),
            **({"verification_contract": self.verification_contract} if self.verification_contract else {}),
        }


@dataclass(frozen=True)
class UpdateWorkProjectCommand:
    mutation_id: str
    project_id: str
    expected_version: int
    name: str
    description_markdown: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.project_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_PROJECT")
        if type(self.expected_version) is not int or self.expected_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if not _is_bounded_utf8(self.name, 240) or not _is_bounded_utf8(
            self.description_markdown, _MAX_PROJECT_DESCRIPTION_BYTES, allow_empty=True
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_PROJECT")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.update-project.v1",
            "project_id": self.project_id,
            "expected_version": self.expected_version,
            "name": self.name,
            "description_markdown": self.description_markdown,
        }


@dataclass(frozen=True)
class ArchiveWorkProjectCommand:
    mutation_id: str
    project_id: str
    expected_version: int

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.project_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_PROJECT")
        if type(self.expected_version) is not int or self.expected_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.archive-project.v1",
            "project_id": self.project_id,
            "expected_version": self.expected_version,
        }


@dataclass(frozen=True)
class RestoreWorkProjectCommand:
    mutation_id: str
    project_id: str
    expected_version: int

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.project_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_PROJECT")
        if type(self.expected_version) is not int or self.expected_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")

    def to_canonical_request(self) -> dict[str, object]:
        return {"schema": "work-graph.restore-project.v1", "project_id": self.project_id, "expected_version": self.expected_version}


@dataclass(frozen=True)
class StartWorkAdoptionCommand:
    mutation_id: str
    source_task_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if (
            not isinstance(self.source_task_ids, tuple)
            or not self.source_task_ids
            or len(self.source_task_ids) > WorkGraphLimits().max_tasks_per_project
            or any(not _is_bounded_utf8(task_id, 64) for task_id in self.source_task_ids)
            or tuple(sorted(self.source_task_ids, key=lambda value: value.encode("utf-8"))) != self.source_task_ids
            or len(set(self.source_task_ids)) != len(self.source_task_ids)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ADOPTION_SELECTION")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.start-adoption.v1",
            "source_task_ids": list(self.source_task_ids),
        }


@dataclass(frozen=True)
class AdoptWorkAdoptionBatchCommand:
    mutation_id: str
    adoption_run_id: str
    expected_version: int
    batch_size: int

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.adoption_run_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ADOPTION")
        if type(self.expected_version) is not int or self.expected_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if type(self.batch_size) is not int or self.batch_size < 1 or self.batch_size > WorkGraphLimits().max_tasks_per_project:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ADOPTION_BATCH")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.adopt-next-batch.v1",
            "adoption_run_id": self.adoption_run_id,
            "expected_version": self.expected_version,
            "batch_size": self.batch_size,
        }


@dataclass(frozen=True)
class CreateWorkTaskRelationCommand:
    mutation_id: str
    project_id: str
    expected_graph_version: int
    kind: str
    source_task_head_id: str
    target_task_head_id: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.project_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_PROJECT")
        if type(self.expected_graph_version) is not int or self.expected_graph_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if not (
            _is_bounded_utf8(self.source_task_head_id, 64)
            and _is_bounded_utf8(self.target_task_head_id, 64)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RELATION")
        try:
            canonical_relation(
                self.kind, self.source_task_head_id, self.target_task_head_id
            )
        except WorkGraphContractError as exc:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RELATION") from exc

    def normalized_endpoints(self) -> tuple[str, str]:
        try:
            return canonical_relation(
                self.kind, self.source_task_head_id, self.target_task_head_id
            )
        except WorkGraphContractError as exc:  # pragma: no cover - guarded at construction
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RELATION") from exc

    def to_canonical_request(self) -> dict[str, object]:
        source, target = self.normalized_endpoints()
        return {
            "schema": "work-graph.create-task-relation.v1",
            "project_id": self.project_id,
            "expected_graph_version": self.expected_graph_version,
            "kind": self.kind,
            "source_task_head_id": source,
            "target_task_head_id": target,
        }


@dataclass(frozen=True)
class DeleteWorkTaskRelationCommand:
    mutation_id: str
    project_id: str
    relation_id: str
    expected_graph_version: int

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.project_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_PROJECT")
        if not _is_bounded_utf8(self.relation_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RELATION")
        if type(self.expected_graph_version) is not int or self.expected_graph_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.delete-task-relation.v1",
            "project_id": self.project_id,
            "relation_id": self.relation_id,
            "expected_graph_version": self.expected_graph_version,
        }


def _canonical_json_snapshot(value: str, expected_type: type, code: str) -> str:
    if not _is_bounded_utf8(value, 64 * 1024, allow_empty=False):
        raise WorkGraphServiceError(code)
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise WorkGraphServiceError(code) from exc
    if type(decoded) is not expected_type:
        raise WorkGraphServiceError(code)
    try:
        return json.dumps(
            decoded,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise WorkGraphServiceError(code) from exc


@dataclass(frozen=True)
class WorkExecutionPlanStep:
    key: str
    kind: str
    title: str
    objective_markdown: str
    required_capabilities: tuple[str, ...]
    authority_ceiling: str
    depends_on: tuple[str, ...]

    def __post_init__(self) -> None:
        if any(
            not _is_bounded_utf8(value, bound) or not value.strip()
            for value, bound in (
                (self.key, 120), (self.title, 240),
                (self.objective_markdown, 64 * 1024),
            )
        ) or self.kind not in {"plan", "research", "implement", "test", "review"}:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_PLAN")
        if self.authority_ceiling not in {"read_workspace", "write_workspace"}:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_STEP_POLICY")
        for values, limit in ((self.required_capabilities, 128), (self.depends_on, 31)):
            if (
                not isinstance(values, tuple) or len(values) > limit
                or any(not _is_bounded_utf8(value, 120) or not value.strip() for value in values)
                or len(set(values)) != len(values)
            ):
                raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_PLAN")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "key": self.key, "kind": self.kind, "title": self.title,
            "objective_markdown": self.objective_markdown,
            "required_capabilities": list(self.required_capabilities),
            "authority_ceiling": self.authority_ceiling,
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True)
class CreateWorkExecutionPlanCommand:
    mutation_id: str
    task_head_id: str
    expected_task_version: int
    steps: tuple[WorkExecutionPlanStep, ...]

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.task_head_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_TASK")
        if type(self.expected_task_version) is not int or self.expected_task_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if (
            not isinstance(self.steps, tuple) or not 1 <= len(self.steps) <= 32
            or any(not isinstance(step, WorkExecutionPlanStep) for step in self.steps)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_PLAN")
        keys = {step.key for step in self.steps}
        if len(keys) != len(self.steps):
            raise WorkGraphServiceError("WORK_GRAPH_STEP_KEY_EXISTS")
        edges: list[tuple[str, str]] = []
        for step in self.steps:
            for prerequisite in step.depends_on:
                if prerequisite not in keys:
                    raise WorkGraphServiceError("WORK_GRAPH_DEPENDENCY_INVALID")
                edge = (prerequisite, step.key)
                try:
                    validate_directed_edge(edges, edge, 32)
                except WorkGraphContractError as error:
                    raise WorkGraphServiceError("WORK_GRAPH_DEPENDENCY_CYCLE") from error
                edges.append(edge)
        _canonical_json(self.to_canonical_request(), 64 * 1024)

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.create-execution-plan.v1",
            "task_head_id": self.task_head_id,
            "expected_task_version": self.expected_task_version,
            "steps": [step.to_canonical_request() for step in self.steps],
        }


@dataclass(frozen=True)
class CreateWorkRunCommand:
    mutation_id: str
    task_head_id: str
    expected_task_version: int

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.task_head_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_TASK")
        if type(self.expected_task_version) is not int or self.expected_task_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.create-run.v1",
            "task_head_id": self.task_head_id,
            "expected_task_version": self.expected_task_version,
        }


@dataclass(frozen=True)
class AddWorkStepCommand:
    mutation_id: str
    run_id: str
    expected_run_version: int
    key: str
    kind: str
    title: str
    objective_markdown: str
    sequence_hint: int
    required_capabilities_json: str
    authority_policy_json: str
    custom_subtype: str | None = None

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.run_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUN")
        if type(self.expected_run_version) is not int or self.expected_run_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if not _is_bounded_utf8(self.key, 120) or not _is_bounded_utf8(self.title, 240):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_STEP")
        if not _is_bounded_utf8(self.objective_markdown, 64 * 1024, allow_empty=True):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_STEP")
        if self.kind not in STEP_KINDS:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_STEP")
        if (
            self.kind == "custom"
            and not _is_bounded_utf8(self.custom_subtype, 120)
        ) or (self.kind != "custom" and self.custom_subtype is not None):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_STEP")
        if type(self.sequence_hint) is not int or self.sequence_hint < 0:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_STEP")
        self.canonical_capabilities_json()
        self.canonical_authority_json()

    def canonical_capabilities_json(self) -> str:
        return _canonical_json_snapshot(
            self.required_capabilities_json, list, "WORK_GRAPH_INVALID_STEP_POLICY"
        )

    def canonical_authority_json(self) -> str:
        return _canonical_json_snapshot(
            self.authority_policy_json, dict, "WORK_GRAPH_INVALID_STEP_POLICY"
        )

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.add-step.v1",
            "run_id": self.run_id,
            "expected_run_version": self.expected_run_version,
            "key": self.key,
            "kind": self.kind,
            "custom_subtype": self.custom_subtype,
            "title": self.title,
            "objective_markdown": self.objective_markdown,
            "sequence_hint": self.sequence_hint,
            "required_capabilities": json.loads(self.canonical_capabilities_json()),
            "authority_policy": json.loads(self.canonical_authority_json()),
        }


@dataclass(frozen=True)
class AddWorkStepDependencyCommand:
    mutation_id: str
    run_id: str
    expected_run_version: int
    prerequisite_step_id: str
    dependent_step_id: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.run_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUN")
        if type(self.expected_run_version) is not int or self.expected_run_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if not (
            _is_bounded_utf8(self.prerequisite_step_id, 64)
            and _is_bounded_utf8(self.dependent_step_id, 64)
            and self.prerequisite_step_id != self.dependent_step_id
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_DEPENDENCY")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.add-step-dependency.v1",
            "run_id": self.run_id,
            "expected_run_version": self.expected_run_version,
            "prerequisite_step_id": self.prerequisite_step_id,
            "dependent_step_id": self.dependent_step_id,
        }


@dataclass(frozen=True)
class ActivateWorkRunCommand:
    mutation_id: str
    run_id: str
    expected_run_version: int

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.run_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUN")
        if type(self.expected_run_version) is not int or self.expected_run_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.activate-run.v1",
            "run_id": self.run_id,
            "expected_run_version": self.expected_run_version,
        }


@dataclass(frozen=True)
class RequestWorkRunChangesCommand:
    mutation_id: str
    run_id: str
    expected_run_version: int
    reason: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.run_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUN")
        if type(self.expected_run_version) is not int or self.expected_run_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if not _is_bounded_utf8(self.reason, 120):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW_NOTE")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.request-run-changes.v1",
            "run_id": self.run_id,
            "expected_run_version": self.expected_run_version,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BindExistingExecutionCommand:
    mutation_id: str
    run_id: str
    step_id: str
    expected_step_version: int
    attempt_number: int
    execution_id: str | None
    job_id: str | None
    runtime_id: str | None
    runtime_generation: int | None
    link_reason: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.run_id, 64) or not _is_bounded_utf8(self.step_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_LINK")
        if type(self.expected_step_version) is not int or self.expected_step_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if type(self.attempt_number) is not int or self.attempt_number < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_LINK")
        if self.execution_id is None and self.job_id is None:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_LINK")
        for value in (self.execution_id, self.job_id):
            if value is not None and not _is_bounded_utf8(value, 64):
                raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_LINK")
        if (self.runtime_id is None) != (self.runtime_generation is None):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_id is not None and not _is_bounded_utf8(self.runtime_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_generation is not None and (
            type(self.runtime_generation) is not int or self.runtime_generation < 1
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if not _is_bounded_utf8(self.link_reason, 120):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_LINK")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.bind-existing-execution.v1",
            "run_id": self.run_id, "step_id": self.step_id,
            "expected_step_version": self.expected_step_version,
            "attempt_number": self.attempt_number,
            "execution_id": self.execution_id, "job_id": self.job_id,
            "runtime_id": self.runtime_id,
            "runtime_generation": self.runtime_generation,
            "link_reason": self.link_reason,
        }


@dataclass(frozen=True)
class TransitionLinkedStepCommand:
    mutation_id: str
    execution_id: str
    expected_step_version: int
    state: str
    runtime_id: str | None
    runtime_generation: int | None

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.execution_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_EXECUTION_LINK")
        if type(self.expected_step_version) is not int or self.expected_step_version < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if self.state not in {
            "queued", "running", "blocked", "succeeded", "failed", "cancelled"
        }:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_STEP_STATE")
        if (self.runtime_id is None) != (self.runtime_generation is None):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_id is not None and not _is_bounded_utf8(self.runtime_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_generation is not None and (
            type(self.runtime_generation) is not int or self.runtime_generation < 1
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.transition-linked-step.v1",
            "execution_id": self.execution_id,
            "expected_step_version": self.expected_step_version,
            "state": self.state,
            "runtime_id": self.runtime_id,
            "runtime_generation": self.runtime_generation,
        }


@dataclass(frozen=True)
class CreateWorkCheckpointCommand:
    mutation_id: str
    run_id: str
    step_id: str
    expected_task_version: int
    expected_run_version: int
    expected_step_version: int
    predecessor_checkpoint_id: str | None
    execution_link_id: str
    runtime_id: str | None
    runtime_generation: int | None
    summary_markdown: str
    state: object
    payload_schema: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if any(not _is_bounded_utf8(value, 64) for value in (
            self.run_id, self.step_id, self.execution_link_id
        )):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_CHECKPOINT")
        if self.predecessor_checkpoint_id is not None and not _is_bounded_utf8(
            self.predecessor_checkpoint_id, 64
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_CHECKPOINT")
        if any(type(value) is not int or value < 1 for value in (
            self.expected_task_version, self.expected_run_version,
            self.expected_step_version,
        )):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if (self.runtime_id is None) != (self.runtime_generation is None):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_id is not None and not _is_bounded_utf8(self.runtime_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_generation is not None and (
            type(self.runtime_generation) is not int or self.runtime_generation < 1
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if not _is_bounded_utf8(self.summary_markdown, 48 * 1024, allow_empty=True):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_CHECKPOINT")
        if not _is_bounded_utf8(self.payload_schema, 120):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_CHECKPOINT")
        _canonical_json(self.state, WorkGraphLimits().max_checkpoint_bytes)

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.create-checkpoint.v1",
            "run_id": self.run_id, "step_id": self.step_id,
            "expected_task_version": self.expected_task_version,
            "expected_run_version": self.expected_run_version,
            "expected_step_version": self.expected_step_version,
            "predecessor_checkpoint_id": self.predecessor_checkpoint_id,
            "execution_link_id": self.execution_link_id,
            "runtime_id": self.runtime_id,
            "runtime_generation": self.runtime_generation,
            "summary_markdown": self.summary_markdown,
            "state": self.state, "payload_schema": self.payload_schema,
        }


@dataclass(frozen=True)
class CreateWorkHandoffCommand:
    mutation_id: str
    run_id: str
    step_id: str
    expected_task_version: int
    expected_run_version: int
    expected_step_version: int
    source_checkpoint_id: str
    execution_link_id: str
    runtime_id: str | None
    runtime_generation: int | None
    objective_markdown: str
    constraints: object
    acceptance_criteria: object
    unresolved_risks: object
    artifact_refs: object
    checkpoint_refs: object
    workspace_context: object
    requested_role: str
    authority_policy: object
    required_capabilities: object
    receiver_worker_selector: str | None
    receiver_provider_selector: str | None
    receiver_runtime_selector: str | None
    envelope_schema: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if any(not _is_bounded_utf8(value, 64) for value in (
            self.run_id, self.step_id, self.source_checkpoint_id,
            self.execution_link_id,
        )):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_HANDOFF")
        if any(type(value) is not int or value < 1 for value in (
            self.expected_task_version, self.expected_run_version,
            self.expected_step_version,
        )):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if (self.runtime_id is None) != (self.runtime_generation is None):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_id is not None and not _is_bounded_utf8(self.runtime_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_generation is not None and (
            type(self.runtime_generation) is not int or self.runtime_generation < 1
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if not _is_bounded_utf8(self.objective_markdown, 64 * 1024):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_HANDOFF")
        if not _is_bounded_utf8(self.requested_role, 120) or not _is_bounded_utf8(
            self.envelope_schema, 120
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_HANDOFF")
        if (
            not isinstance(self.constraints, dict)
            or not isinstance(self.acceptance_criteria, list)
            or not isinstance(self.unresolved_risks, list)
            or not isinstance(self.artifact_refs, list)
            or not isinstance(self.checkpoint_refs, list)
            or not isinstance(self.workspace_context, dict)
            or not isinstance(self.authority_policy, dict)
            or not isinstance(self.required_capabilities, list)
            or any(
                not _is_bounded_utf8(value, 64)
                for value in (*self.artifact_refs, *self.checkpoint_refs)
            )
            or len(set(self.artifact_refs)) != len(self.artifact_refs)
            or len(set(self.checkpoint_refs)) != len(self.checkpoint_refs)
            or any(
                not _is_bounded_utf8(value, 120)
                for value in self.required_capabilities
            )
            or len(set(self.required_capabilities)) != len(self.required_capabilities)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_HANDOFF")
        for selector, maximum in (
            (self.receiver_worker_selector, 160),
            (self.receiver_provider_selector, 64),
            (self.receiver_runtime_selector, 160),
        ):
            if selector is not None and not _is_bounded_utf8(selector, maximum):
                raise WorkGraphServiceError("WORK_GRAPH_INVALID_HANDOFF")
        _canonical_json(self.to_canonical_request(), WorkGraphLimits().max_handoff_bytes)

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.create-handoff.v1",
            "run_id": self.run_id, "step_id": self.step_id,
            "expected_task_version": self.expected_task_version,
            "expected_run_version": self.expected_run_version,
            "expected_step_version": self.expected_step_version,
            "source_checkpoint_id": self.source_checkpoint_id,
            "execution_link_id": self.execution_link_id,
            "runtime_id": self.runtime_id,
            "runtime_generation": self.runtime_generation,
            "objective_markdown": self.objective_markdown,
            "constraints": self.constraints,
            "acceptance_criteria": self.acceptance_criteria,
            "unresolved_risks": self.unresolved_risks,
            "artifact_refs": self.artifact_refs,
            "checkpoint_refs": self.checkpoint_refs,
            "workspace_context": self.workspace_context,
            "requested_role": self.requested_role,
            "authority_policy": self.authority_policy,
            "required_capabilities": self.required_capabilities,
            "receiver_worker_selector": self.receiver_worker_selector,
            "receiver_provider_selector": self.receiver_provider_selector,
            "receiver_runtime_selector": self.receiver_runtime_selector,
            "envelope_schema": self.envelope_schema,
        }


@dataclass(frozen=True)
class AcknowledgeWorkHandoffCommand:
    mutation_id: str
    handoff_id: str
    observed_envelope_sha256: str
    decision: str
    reason_classification: str
    receiver_runtime_id: str | None
    receiver_runtime_generation: int | None

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.handoff_id, 64) or not _is_sha256(
            self.observed_envelope_sha256
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_HANDOFF_RECEIPT")
        if self.decision not in {"accepted", "rejected"} or not _is_bounded_utf8(
            self.reason_classification, 120
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_HANDOFF_RECEIPT")
        if (self.receiver_runtime_id is None) != (
            self.receiver_runtime_generation is None
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.receiver_runtime_id is not None and not _is_bounded_utf8(
            self.receiver_runtime_id, 64
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.receiver_runtime_generation is not None and (
            type(self.receiver_runtime_generation) is not int
            or self.receiver_runtime_generation < 1
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.acknowledge-handoff.v1",
            "handoff_id": self.handoff_id,
            "observed_envelope_sha256": self.observed_envelope_sha256,
            "decision": self.decision,
            "reason_classification": self.reason_classification,
            "receiver_runtime_id": self.receiver_runtime_id,
            "receiver_runtime_generation": self.receiver_runtime_generation,
        }


@dataclass(frozen=True)
class AttachArtifactEvidenceCommand:
    mutation_id: str
    artifact_id: str
    run_id: str
    step_id: str
    checkpoint_id: str | None
    execution_link_id: str
    runtime_id: str | None
    runtime_generation: int | None
    content_kind: str
    source_kind: str
    mime_type: str
    byte_size: int
    sha256: str
    criterion_keys: tuple[str, ...]

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if any(not _is_bounded_utf8(value, 64) for value in (
            self.artifact_id, self.run_id, self.step_id, self.execution_link_id,
            self.content_kind, self.source_kind,
        )) or not _is_bounded_utf8(self.mime_type, 160):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_EVIDENCE")
        if self.checkpoint_id is not None and not _is_bounded_utf8(
            self.checkpoint_id, 64
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_EVIDENCE")
        if type(self.byte_size) is not int or self.byte_size < 0 or not _is_sha256(
            self.sha256
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_EVIDENCE")
        if (
            not isinstance(self.criterion_keys, tuple)
            or len(self.criterion_keys) > 256
            or any(not _is_bounded_utf8(key, 120) for key in self.criterion_keys)
            or tuple(sorted(self.criterion_keys, key=lambda key: key.encode("utf-8")))
            != self.criterion_keys
            or len(set(self.criterion_keys)) != len(self.criterion_keys)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_EVIDENCE")
        if (self.runtime_id is None) != (self.runtime_generation is None):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_id is not None and not _is_bounded_utf8(self.runtime_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")
        if self.runtime_generation is not None and (
            type(self.runtime_generation) is not int or self.runtime_generation < 1
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_RUNTIME_IDENTITY")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.attach-artifact-evidence.v1",
            "artifact_id": self.artifact_id, "run_id": self.run_id,
            "step_id": self.step_id, "checkpoint_id": self.checkpoint_id,
            "execution_link_id": self.execution_link_id,
            "runtime_id": self.runtime_id,
            "runtime_generation": self.runtime_generation,
            "content_kind": self.content_kind, "source_kind": self.source_kind,
            "mime_type": self.mime_type, "byte_size": self.byte_size,
            "sha256": self.sha256, "criterion_keys": list(self.criterion_keys),
        }


@dataclass(frozen=True)
class VerifyArtifactEvidenceCommand:
    mutation_id: str
    artifact_evidence_id: str
    criterion_key: str
    predecessor_artifact_verification_id: str | None
    sequence: int
    decision: str
    reason_classification: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.artifact_evidence_id, 64) or not _is_bounded_utf8(
            self.criterion_key, 120
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_VERIFICATION")
        if self.predecessor_artifact_verification_id is not None and not _is_bounded_utf8(
            self.predecessor_artifact_verification_id, 64
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_VERIFICATION")
        if type(self.sequence) is not int or self.sequence < 1:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_VERIFICATION")
        if self.decision not in {"criterion_verified", "rejected"} or not _is_bounded_utf8(
            self.reason_classification, 120
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_VERIFICATION")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.verify-artifact-evidence.v1",
            "artifact_evidence_id": self.artifact_evidence_id,
            "criterion_key": self.criterion_key,
            "predecessor_artifact_verification_id": self.predecessor_artifact_verification_id,
            "sequence": self.sequence, "decision": self.decision,
            "reason_classification": self.reason_classification,
        }


@dataclass(frozen=True)
class ProposeWorkCompletionCommand:
    mutation_id: str
    run_id: str
    expected_task_version: int
    expected_run_revision: int
    artifact_evidence_ids: tuple[str, ...]
    note_markdown: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.run_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")
        if any(type(value) is not int or value < 1 for value in (
            self.expected_task_version, self.expected_run_revision
        )):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if (
            not isinstance(self.artifact_evidence_ids, tuple)
            or not self.artifact_evidence_ids
            or len(self.artifact_evidence_ids) > WorkGraphLimits().max_artifacts_per_proposal
            or any(not _is_bounded_utf8(value, 64) for value in self.artifact_evidence_ids)
            or tuple(sorted(self.artifact_evidence_ids, key=lambda value: value.encode("utf-8")))
            != self.artifact_evidence_ids
            or len(set(self.artifact_evidence_ids)) != len(self.artifact_evidence_ids)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")
        if not _is_bounded_utf8(
            self.note_markdown, WorkGraphLimits().max_review_note_bytes,
            allow_empty=True,
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.propose-completion.v1", "run_id": self.run_id,
            "expected_task_version": self.expected_task_version,
            "expected_run_revision": self.expected_run_revision,
            "artifact_evidence_ids": list(self.artifact_evidence_ids),
            "note_markdown": self.note_markdown,
        }


@dataclass(frozen=True)
class ReplaceWorkCompletionCommand(ProposeWorkCompletionCommand):
    proposal_id: str

    def __post_init__(self) -> None:
        super().__post_init__()
        if not _is_bounded_utf8(self.proposal_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")

    def to_canonical_request(self) -> dict[str, object]:
        return super().to_canonical_request() | {
            "schema": "work-graph.replace-completion-proposal.v1", "proposal_id": self.proposal_id,
        }


@dataclass(frozen=True)
class DecideWorkReviewCommand:
    mutation_id: str
    proposal_id: str
    expected_task_version: int
    expected_run_revision: int
    decision: str
    note_markdown: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.proposal_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")
        if any(type(value) is not int or value < 1 for value in (
            self.expected_task_version, self.expected_run_revision
        )):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if self.decision not in {"accept", "reject"}:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")
        if not _is_bounded_utf8(
            self.note_markdown, WorkGraphLimits().max_review_note_bytes,
            allow_empty=True,
        ):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.decide-review.v1",
            "proposal_id": self.proposal_id,
            "expected_task_version": self.expected_task_version,
            "expected_run_revision": self.expected_run_revision,
            "decision": self.decision, "note_markdown": self.note_markdown,
        }


@dataclass(frozen=True)
class RequestWorkReviewChangesCommand:
    mutation_id: str
    proposal_id: str
    expected_task_version: int
    expected_run_revision: int
    reason: str

    def __post_init__(self) -> None:
        if not _is_bounded_utf8(self.mutation_id, 128):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_MUTATION")
        if not _is_bounded_utf8(self.proposal_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")
        if any(type(value) is not int or value < 1 for value in (
            self.expected_task_version, self.expected_run_revision
        )):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_VERSION")
        if not _is_bounded_utf8(
            self.reason, WorkGraphLimits().max_review_note_bytes
        ) or not self.reason.strip():
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_REVIEW")

    def to_canonical_request(self) -> dict[str, object]:
        return {
            "schema": "work-graph.request-review-changes.v1",
            "proposal_id": self.proposal_id,
            "expected_task_version": self.expected_task_version,
            "expected_run_revision": self.expected_run_revision,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class WorkProjectResult:
    project_id: str
    version: int
    graph_version: int

    def to_receipt_response(self) -> dict[str, object]:
        return {
            "schema": "work-graph.project-result.v1",
            "project_id": self.project_id,
            "version": self.version,
            "graph_version": self.graph_version,
        }

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkProjectResult":
        if not isinstance(value, dict) or set(value) != {"schema", "project_id", "version", "graph_version"}:
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        if value["schema"] != "work-graph.project-result.v1":
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        project_id = value["project_id"]
        version = value["version"]
        graph_version = value["graph_version"]
        if (
            not isinstance(project_id, str)
            or not project_id
            or type(version) is not int
            or version < 1
            or type(graph_version) is not int
            or graph_version < 1
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(project_id=project_id, version=version, graph_version=graph_version)


@dataclass(frozen=True)
class WorkTaskCreateResult:
    task_head_id: str
    task_id: str
    task_revision_id: str
    version: int
    graph_version: int

    def to_receipt_response(self) -> dict[str, object]:
        return {"schema": "work-graph.task-created.v2", **self.__dict__}

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkTaskCreateResult":
        if (
            not isinstance(value, dict)
            or set(value) != {"schema", "task_head_id", "task_id", "task_revision_id", "version", "graph_version"}
            or value.get("schema") != "work-graph.task-created.v2"
            or any(not _is_bounded_utf8(value.get(key), 64)
                   for key in ("task_head_id", "task_id", "task_revision_id"))
            or any(type(value.get(key)) is not int or value[key] < 1
                   for key in ("version", "graph_version"))
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(value["task_head_id"], value["task_id"], value["task_revision_id"],
                   value["version"], value["graph_version"])


@dataclass(frozen=True)
class WorkAdoptionStartResult:
    adoption_run_id: str
    project_id: str
    selected_count: int

    def to_receipt_response(self) -> dict[str, object]:
        return {
            "schema": "work-graph.adoption-start-result.v1",
            "adoption_run_id": self.adoption_run_id,
            "project_id": self.project_id,
            "selected_count": self.selected_count,
        }

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkAdoptionStartResult":
        if not isinstance(value, dict) or set(value) != {"schema", "adoption_run_id", "project_id", "selected_count"}:
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        if value["schema"] != "work-graph.adoption-start-result.v1":
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        run_id, project_id, selected_count = value["adoption_run_id"], value["project_id"], value["selected_count"]
        if not isinstance(run_id, str) or not run_id or not isinstance(project_id, str) or not project_id or type(selected_count) is not int or selected_count < 0:
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(run_id, project_id, selected_count)


@dataclass(frozen=True)
class WorkAdoptionBatchResult:
    adoption_run_id: str
    run_version: int
    processed_count: int
    adopted_count: int
    no_op_count: int
    quarantined_count: int
    state: str

    def to_receipt_response(self) -> dict[str, object]:
        return {
            "schema": "work-graph.adoption-batch-result.v1",
            "adoption_run_id": self.adoption_run_id,
            "run_version": self.run_version,
            "processed_count": self.processed_count,
            "adopted_count": self.adopted_count,
            "no_op_count": self.no_op_count,
            "quarantined_count": self.quarantined_count,
            "state": self.state,
        }

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkAdoptionBatchResult":
        expected = {
            "schema", "adoption_run_id", "run_version", "processed_count", "adopted_count",
            "no_op_count", "quarantined_count", "state",
        }
        if not isinstance(value, dict) or set(value) != expected or value.get("schema") != "work-graph.adoption-batch-result.v1":
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        identifiers = value["adoption_run_id"]
        counters = tuple(value[key] for key in ("run_version", "processed_count", "adopted_count", "no_op_count", "quarantined_count"))
        if (
            not _is_bounded_utf8(identifiers, 64)
            or any(type(counter) is not int or counter < 0 for counter in counters)
            or value["run_version"] < 1
            or value["state"] not in {"pending", "running", "completed", "failed", "cancelled"}
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(identifiers, *counters, value["state"])


@dataclass(frozen=True)
class WorkTaskRelationResult:
    relation_id: str
    project_id: str
    graph_version: int
    deleted: bool

    def to_receipt_response(self) -> dict[str, object]:
        return {
            "schema": "work-graph.task-relation-result.v1",
            "relation_id": self.relation_id,
            "project_id": self.project_id,
            "graph_version": self.graph_version,
            "deleted": self.deleted,
        }

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkTaskRelationResult":
        expected = {
            "schema",
            "relation_id",
            "project_id",
            "graph_version",
            "deleted",
        }
        if (
            not isinstance(value, dict)
            or set(value) != expected
            or value.get("schema") != "work-graph.task-relation-result.v1"
            or not _is_bounded_utf8(value.get("relation_id"), 64)
            or not _is_bounded_utf8(value.get("project_id"), 64)
            or type(value.get("graph_version")) is not int
            or value["graph_version"] < 1
            or type(value.get("deleted")) is not bool
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(
            relation_id=value["relation_id"],
            project_id=value["project_id"],
            graph_version=value["graph_version"],
            deleted=value["deleted"],
        )


@dataclass(frozen=True)
class WorkRunResult:
    run_id: str
    version: int
    topology_revision: int
    state: str
    revision: int
    predecessor_run_id: str | None
    step_id: str | None = None
    dependency_id: str | None = None

    def to_receipt_response(self) -> dict[str, object]:
        return {
            "schema": "work-graph.run-result.v1",
            "run_id": self.run_id,
            "version": self.version,
            "topology_revision": self.topology_revision,
            "state": self.state,
            "revision": self.revision,
            "predecessor_run_id": self.predecessor_run_id,
            "step_id": self.step_id,
            "dependency_id": self.dependency_id,
        }

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkRunResult":
        expected = {
            "schema", "run_id", "version", "topology_revision", "state",
            "revision", "predecessor_run_id", "step_id", "dependency_id",
        }
        if (
            not isinstance(value, dict)
            or set(value) != expected
            or value.get("schema") != "work-graph.run-result.v1"
            or not _is_bounded_utf8(value.get("run_id"), 64)
            or type(value.get("version")) is not int
            or value["version"] < 1
            or type(value.get("topology_revision")) is not int
            or value["topology_revision"] < 0
            or value.get("state") not in {
                "draft", "active", "succeeded", "failed", "cancelled", "superseded"
            }
            or type(value.get("revision")) is not int
            or value["revision"] < 1
            or (
                value.get("predecessor_run_id") is not None
                and not _is_bounded_utf8(value.get("predecessor_run_id"), 64)
            )
            or (
                value.get("step_id") is not None
                and not _is_bounded_utf8(value.get("step_id"), 64)
            )
            or (
                value.get("dependency_id") is not None
                and not _is_bounded_utf8(value.get("dependency_id"), 64)
            )
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(
            run_id=value["run_id"],
            version=value["version"],
            topology_revision=value["topology_revision"],
            state=value["state"],
            revision=value["revision"],
            predecessor_run_id=value["predecessor_run_id"],
            step_id=value["step_id"],
            dependency_id=value["dependency_id"],
        )


@dataclass(frozen=True)
class WorkExecutionResult:
    execution_link_id: str
    run_id: str
    step_id: str
    attempt_number: int
    step_version: int
    state: str
    projection_revision: int | None = None

    def to_receipt_response(self) -> dict[str, object]:
        return {
            "schema": "work-graph.execution-result.v1",
            "execution_link_id": self.execution_link_id,
            "run_id": self.run_id, "step_id": self.step_id,
            "attempt_number": self.attempt_number,
            "step_version": self.step_version, "state": self.state,
            "projection_revision": self.projection_revision,
        }

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkExecutionResult":
        expected = {
            "schema", "execution_link_id", "run_id", "step_id", "attempt_number",
            "step_version", "state", "projection_revision",
        }
        if (
            not isinstance(value, dict) or set(value) != expected
            or value.get("schema") != "work-graph.execution-result.v1"
            or any(not _is_bounded_utf8(value.get(key), 64) for key in (
                "execution_link_id", "run_id", "step_id"
            ))
            or type(value.get("attempt_number")) is not int or value["attempt_number"] < 1
            or type(value.get("step_version")) is not int or value["step_version"] < 1
            or value.get("state") not in {
                "not_started", "queued", "running", "blocked", "succeeded", "failed", "cancelled"
            }
            or (
                value.get("projection_revision") is not None
                and (type(value["projection_revision"]) is not int or value["projection_revision"] < 1)
            )
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(
            execution_link_id=value["execution_link_id"], run_id=value["run_id"],
            step_id=value["step_id"], attempt_number=value["attempt_number"],
            step_version=value["step_version"], state=value["state"],
            projection_revision=value["projection_revision"],
        )


@dataclass(frozen=True)
class WorkCheckpointResult:
    checkpoint_id: str
    envelope_sha256: str
    step_version: int

    def to_receipt_response(self) -> dict[str, object]:
        return {"schema": "work-graph.checkpoint-result.v1", **self.__dict__}

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkCheckpointResult":
        if (
            not isinstance(value, dict)
            or set(value) != {
                "schema", "checkpoint_id", "envelope_sha256", "step_version"
            }
            or value.get("schema") != "work-graph.checkpoint-result.v1"
            or not _is_bounded_utf8(value.get("checkpoint_id"), 64)
            or not _is_sha256(value.get("envelope_sha256"))
            or type(value.get("step_version")) is not int
            or value["step_version"] < 1
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(
            value["checkpoint_id"], value["envelope_sha256"], value["step_version"]
        )


@dataclass(frozen=True)
class WorkHandoffResult:
    handoff_id: str
    envelope_sha256: str

    def to_receipt_response(self) -> dict[str, object]:
        return {"schema": "work-graph.handoff-result.v1", **self.__dict__}

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkHandoffResult":
        if (
            not isinstance(value, dict)
            or set(value) != {"schema", "handoff_id", "envelope_sha256"}
            or value.get("schema") != "work-graph.handoff-result.v1"
            or not _is_bounded_utf8(value.get("handoff_id"), 64)
            or not _is_sha256(value.get("envelope_sha256"))
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(value["handoff_id"], value["envelope_sha256"])


@dataclass(frozen=True)
class WorkHandoffReceiptResult:
    handoff_receipt_id: str
    handoff_id: str
    decision: str

    def to_receipt_response(self) -> dict[str, object]:
        return {"schema": "work-graph.handoff-receipt-result.v1", **self.__dict__}

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkHandoffReceiptResult":
        if (
            not isinstance(value, dict)
            or set(value) != {"schema", "handoff_receipt_id", "handoff_id", "decision"}
            or value.get("schema") != "work-graph.handoff-receipt-result.v1"
            or not _is_bounded_utf8(value.get("handoff_receipt_id"), 64)
            or not _is_bounded_utf8(value.get("handoff_id"), 64)
            or value.get("decision") not in {"accepted", "rejected"}
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(value["handoff_receipt_id"], value["handoff_id"], value["decision"])


@dataclass(frozen=True)
class WorkArtifactEvidenceResult:
    artifact_evidence_id: str
    artifact_id: str
    sha256: str
    verification_state: str

    def to_receipt_response(self) -> dict[str, object]:
        return {"schema": "work-graph.artifact-evidence-result.v1", **self.__dict__}

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkArtifactEvidenceResult":
        if (
            not isinstance(value, dict)
            or set(value) != {
                "schema", "artifact_evidence_id", "artifact_id", "sha256",
                "verification_state",
            }
            or value.get("schema") != "work-graph.artifact-evidence-result.v1"
            or not _is_bounded_utf8(value.get("artifact_evidence_id"), 64)
            or not _is_bounded_utf8(value.get("artifact_id"), 64)
            or not _is_sha256(value.get("sha256"))
            or value.get("verification_state") not in {"hash_verified", "unverified"}
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(
            value["artifact_evidence_id"], value["artifact_id"], value["sha256"],
            value["verification_state"],
        )


@dataclass(frozen=True)
class WorkArtifactVerificationResult:
    artifact_verification_id: str
    artifact_evidence_id: str
    sequence: int
    verification_state: str

    def to_receipt_response(self) -> dict[str, object]:
        return {"schema": "work-graph.artifact-verification-result.v1", **self.__dict__}

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkArtifactVerificationResult":
        if (
            not isinstance(value, dict)
            or set(value) != {
                "schema", "artifact_verification_id", "artifact_evidence_id",
                "sequence", "verification_state",
            }
            or value.get("schema") != "work-graph.artifact-verification-result.v1"
            or not _is_bounded_utf8(value.get("artifact_verification_id"), 64)
            or not _is_bounded_utf8(value.get("artifact_evidence_id"), 64)
            or type(value.get("sequence")) is not int or value["sequence"] < 1
            or value.get("verification_state") not in {"criterion_verified", "rejected"}
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(
            value["artifact_verification_id"], value["artifact_evidence_id"],
            value["sequence"], value["verification_state"],
        )


@dataclass(frozen=True)
class WorkReviewResult:
    review_decision_id: str
    task_version: int
    review_state: str
    artifact_set_digest: str
    successor_run_id: str | None = None

    def to_receipt_response(self) -> dict[str, object]:
        return {"schema": "work-graph.review-result.v1", **self.__dict__}

    @classmethod
    def from_receipt_response(cls, value: object) -> "WorkReviewResult":
        if (
            not isinstance(value, dict)
            or set(value) != {
                "schema", "review_decision_id", "task_version", "review_state",
                "artifact_set_digest", "successor_run_id",
            }
            or value.get("schema") != "work-graph.review-result.v1"
            or not _is_bounded_utf8(value.get("review_decision_id"), 64)
            or type(value.get("task_version")) is not int or value["task_version"] < 1
            or value.get("review_state") not in {
                "pending", "changes_requested", "accepted", "rejected"
            }
            or not _is_sha256(value.get("artifact_set_digest"))
            or (
                value.get("successor_run_id") is not None
                and not _is_bounded_utf8(value.get("successor_run_id"), 64)
            )
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_INVALID")
        return cls(
            value["review_decision_id"], value["task_version"],
            value["review_state"], value["artifact_set_digest"],
            value["successor_run_id"],
        )


@dataclass(frozen=True)
class WorkArtifactSummary:
    artifact_id: str
    artifact_evidence_id: str | None
    verification_state: str
    sha256: str | None


class WorkGraphService:
    """Transactional P2A graph mutations. Routing and legacy projection stay external."""

    def __init__(self, db: Session, *, limits: WorkGraphLimits | None = None) -> None:
        self.db = db
        self.limits = limits or WorkGraphLimits()

    def create_project(
        self, actor: WorkGraphActor, command: CreateWorkProjectCommand
    ) -> WorkProjectResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay,
                actor=actor,
                operation="create_project",
                request_sha256=request_sha256,
            )
            return WorkProjectResult.from_receipt_response(json.loads(replay.response_json))

        project = WorkProject(
            project_id=new_id("wpr"),
            space_id=actor.space_id,
            name=command.name,
            description_markdown=command.description_markdown,
            version=1,
            graph_version=1,
            created_by=actor.actor_id,
        )
        self.db.add(project)
        self.db.flush()
        result = WorkProjectResult(
            project_id=project.project_id,
            version=project.version,
            graph_version=project.graph_version,
        )
        self._store_receipt(
            actor=actor,
            mutation_id=command.mutation_id,
            operation="create_project",
            request_sha256=request_sha256,
            result=result,
            target_type="project",
        )
        write_event(
            self.db,
            space_id=actor.space_id,
            actor_type=actor.actor_class,
            actor_id=actor.actor_id,
            source_type="work_project",
            source_id=project.project_id,
            event_type="work_graph.project.created",
            payload={"project_id": project.project_id, "version": project.version},
        )
        return result

    def create_task(
        self, actor: WorkGraphActor, command: CreateWorkTaskCommand
    ) -> WorkTaskCreateResult:
        if actor.actor_class != "user":
            raise WorkGraphServiceError("WORK_GRAPH_TASK_FORBIDDEN")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(replay, actor=actor, operation="create_task", request_sha256=request_sha256)
            return WorkTaskCreateResult.from_receipt_response(json.loads(replay.response_json))

        self._require_mutable_project(actor, command.project_id)
        project = self._acquire_graph_revision(
            actor, project_id=command.project_id, expected_graph_version=command.expected_version,
        )
        count = self.db.scalar(select(func.count()).select_from(WorkTaskHead).where(
            WorkTaskHead.space_id == actor.space_id, WorkTaskHead.project_id == command.project_id,
        ))
        if count >= self.limits.max_tasks_per_project:
            raise WorkGraphServiceError("WORK_GRAPH_LIMIT_EXCEEDED")
        task_id, head_id, revision_id = new_id("tsk"), new_id("wth"), new_id("wtr")
        criteria = [
            {"key": f"criterion-{index}", "text": text, "verification_contract": "manual_review"}
            for index, text in enumerate(command.acceptance_criteria, start=1)
        ]
        for criterion in criteria:
            preset = (command.verification_contract or {}).get(criterion["key"])
            if preset:
                criterion.update(verification_contract=CONTRACT_KIND, check=preset)
        now = utcnow()
        self.db.add(AgentTask(
            task_id=task_id, space_id=actor.space_id, title=command.title,
            brief_markdown=command.brief_markdown,
            success_criteria_markdown="\n".join(f"- {text}" for text in command.acceptance_criteria),
            status="draft", created_by=actor.actor_id, created_at=now, updated_at=now,
        ))
        self.db.add(WorkTaskHead(
            task_head_id=head_id, space_id=actor.space_id, project_id=command.project_id,
            task_id=task_id, current_task_revision_id=revision_id,
            compat_source_updated_at=now, compat_projected_at=now,
        ))
        self.db.add(WorkTaskRevision(
            task_revision_id=revision_id, space_id=actor.space_id, task_head_id=head_id,
            project_id=command.project_id, task_id=task_id, revision_number=1,
            canonical_title=command.title, canonical_brief_markdown=command.brief_markdown,
            acceptance_criteria_json=json.dumps(criteria, ensure_ascii=False, separators=(",", ":")),
            criterion_schema_version=2 if command.verification_contract else 1, criterion_digest=canonical_sha256(criteria),
            envelope_sha256=canonical_sha256({"title": command.title, "brief": command.brief_markdown, "criteria": criteria}),
            source_classification="created", created_by_actor_class=actor.actor_class,
            created_by_actor_id=actor.actor_id,
        ))
        self.db.flush()
        result = WorkTaskCreateResult(head_id, task_id, revision_id, 1, project.graph_version)
        self._store_receipt(actor=actor, mutation_id=command.mutation_id, operation="create_task",
                            request_sha256=request_sha256, result=result, target_type="task")
        write_event(self.db, space_id=actor.space_id, actor_type=actor.actor_class,
                    actor_id=actor.actor_id, source_type="work_task", source_id=head_id,
                    event_type="work_graph.task.created",
                    payload={"task_head_id": head_id, "project_id": command.project_id,
                             "version": 1, "criterion_digest": canonical_sha256(criteria)})
        return result

    def update_project(
        self, actor: WorkGraphActor, command: UpdateWorkProjectCommand
    ) -> WorkProjectResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay,
                actor=actor,
                operation="update_project",
                request_sha256=request_sha256,
            )
            return WorkProjectResult.from_receipt_response(json.loads(replay.response_json))

        now = utcnow()
        changed = self.db.execute(
            update(WorkProject)
            .where(
                WorkProject.space_id == actor.space_id,
                WorkProject.project_id == command.project_id,
                WorkProject.version == command.expected_version,
                WorkProject.archived_at.is_(None),
            )
            .values(
                name=command.name,
                description_markdown=command.description_markdown,
                version=WorkProject.version + 1,
                updated_at=now,
            )
        )
        if changed.rowcount != 1:
            project = self.db.scalar(select(WorkProject).where(WorkProject.space_id == actor.space_id, WorkProject.project_id == command.project_id))
            if project is not None and project.archived_at is not None and project.version == command.expected_version:
                raise WorkGraphServiceError("WORK_GRAPH_PROJECT_ARCHIVED")
            raise WorkGraphServiceError("WORK_GRAPH_VERSION_CONFLICT")
        project = self.db.scalar(select(WorkProject).where(WorkProject.space_id == actor.space_id, WorkProject.project_id == command.project_id))
        assert project is not None
        self.db.flush()
        result = WorkProjectResult(
            project_id=project.project_id,
            version=project.version,
            graph_version=project.graph_version,
        )
        self._store_receipt(
            actor=actor,
            mutation_id=command.mutation_id,
            operation="update_project",
            request_sha256=request_sha256,
            result=result,
            target_type="project",
        )
        write_event(
            self.db,
            space_id=actor.space_id,
            actor_type=actor.actor_class,
            actor_id=actor.actor_id,
            source_type="work_project",
            source_id=project.project_id,
            event_type="work_graph.project.updated",
            payload={"project_id": project.project_id, "version": project.version},
        )
        return result

    def archive_project(
        self, actor: WorkGraphActor, command: ArchiveWorkProjectCommand
    ) -> WorkProjectResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay,
                actor=actor,
                operation="archive_project",
                request_sha256=request_sha256,
            )
            return WorkProjectResult.from_receipt_response(json.loads(replay.response_json))

        now: datetime = utcnow()
        changed = self.db.execute(
            update(WorkProject)
            .where(WorkProject.space_id == actor.space_id, WorkProject.project_id == command.project_id, WorkProject.version == command.expected_version, WorkProject.archived_at.is_(None))
            .values(archived_at=now, version=WorkProject.version + 1, updated_at=now)
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_VERSION_CONFLICT")
        project = self.db.scalar(select(WorkProject).where(WorkProject.space_id == actor.space_id, WorkProject.project_id == command.project_id))
        assert project is not None
        self.db.flush()
        result = WorkProjectResult(
            project_id=project.project_id,
            version=project.version,
            graph_version=project.graph_version,
        )
        self._store_receipt(
            actor=actor,
            mutation_id=command.mutation_id,
            operation="archive_project",
            request_sha256=request_sha256,
            result=result,
            target_type="project",
        )
        write_event(
            self.db,
            space_id=actor.space_id,
            actor_type=actor.actor_class,
            actor_id=actor.actor_id,
            source_type="work_project",
            source_id=project.project_id,
            event_type="work_graph.project.archived",
            payload={"project_id": project.project_id, "version": project.version},
        )
        return result

    def restore_project(self, actor: WorkGraphActor, command: RestoreWorkProjectCommand) -> WorkProjectResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(replay, actor=actor, operation="restore_project", request_sha256=request_sha256)
            return WorkProjectResult.from_receipt_response(json.loads(replay.response_json))
        changed = self.db.execute(
            update(WorkProject)
            .where(WorkProject.space_id == actor.space_id, WorkProject.project_id == command.project_id, WorkProject.version == command.expected_version, WorkProject.archived_at.is_not(None))
            .values(archived_at=None, version=WorkProject.version + 1, updated_at=utcnow())
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_VERSION_CONFLICT")
        project = self.db.scalar(select(WorkProject).where(WorkProject.space_id == actor.space_id, WorkProject.project_id == command.project_id))
        assert project is not None
        self.db.flush()
        result = WorkProjectResult(project.project_id, project.version, project.graph_version)
        self._store_receipt(actor=actor, mutation_id=command.mutation_id, operation="restore_project", request_sha256=request_sha256, result=result, target_type="project")
        write_event(self.db, space_id=actor.space_id, actor_type=actor.actor_class, actor_id=actor.actor_id, source_type="work_project", source_id=project.project_id, event_type="work_graph.project.restored", payload={"project_id": project.project_id, "version": project.version})
        return result

    def create_task_relation(
        self, actor: WorkGraphActor, command: CreateWorkTaskRelationCommand
    ) -> WorkTaskRelationResult:
        if command.kind == "blocks":
            from app.models import Space
            from app.organization_models import OrganizationSettings
            if self.db.get(OrganizationSettings, actor.space_id) is not None:
                self.db.execute(update(Space).where(Space.space_id == actor.space_id).values(name=Space.name))
                from app.organization_runtime import check_dependency_cycle
                from fastapi import HTTPException
                try:
                    check_dependency_cycle(self.db, actor.space_id, command.source_task_head_id, command.target_task_head_id)
                except HTTPException as exc:
                    raise WorkGraphServiceError("WORK_GRAPH_CYCLE_DETECTED") from exc
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay,
                actor=actor,
                operation="create_task_relation",
                request_sha256=request_sha256,
            )
            return WorkTaskRelationResult.from_receipt_response(
                json.loads(replay.response_json)
            )

        project = self._acquire_graph_revision(
            actor,
            project_id=command.project_id,
            expected_graph_version=command.expected_graph_version,
        )
        source_task_head_id, target_task_head_id = command.normalized_endpoints()
        heads = list(
            self.db.scalars(
                select(WorkTaskHead).where(
                    WorkTaskHead.space_id == actor.space_id,
                    WorkTaskHead.project_id == command.project_id,
                    WorkTaskHead.task_head_id.in_(
                        (source_task_head_id, target_task_head_id)
                    ),
                )
            )
        )
        if {head.task_head_id for head in heads} != {
            source_task_head_id,
            target_task_head_id,
        }:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_NOT_FOUND")

        relations = list(
            self.db.scalars(
                select(WorkTaskRelation).where(
                    WorkTaskRelation.space_id == actor.space_id,
                    WorkTaskRelation.project_id == command.project_id,
                )
            )
        )
        if len(relations) >= self.limits.max_relations_per_project:
            raise WorkGraphServiceError("WORK_GRAPH_RELATION_LIMIT")
        if any(
            relation.kind == command.kind
            and relation.source_task_head_id == source_task_head_id
            and relation.target_task_head_id == target_task_head_id
            for relation in relations
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RELATION_EXISTS")
        if command.kind == "parent" and any(
            relation.kind == "parent"
            and relation.target_task_head_id == target_task_head_id
            for relation in relations
        ):
            raise WorkGraphServiceError("WORK_GRAPH_PARENT_EXISTS")
        if command.kind in {"parent", "blocks"}:
            try:
                validate_directed_edge(
                    (
                        (
                            relation.source_task_head_id,
                            relation.target_task_head_id,
                        )
                        for relation in relations
                        if relation.kind == command.kind
                    ),
                    (source_task_head_id, target_task_head_id),
                    self.limits.max_tasks_per_project,
                )
            except WorkGraphContractError as exc:
                raise WorkGraphServiceError("WORK_GRAPH_CYCLE_DETECTED") from exc

        relation = WorkTaskRelation(
            relation_id=new_id("wrl"),
            space_id=actor.space_id,
            project_id=command.project_id,
            source_task_head_id=source_task_head_id,
            target_task_head_id=target_task_head_id,
            kind=command.kind,
            created_by=actor.actor_id,
        )
        self.db.add(relation)
        self.db.flush()
        result = WorkTaskRelationResult(
            relation_id=relation.relation_id,
            project_id=command.project_id,
            graph_version=project.graph_version,
            deleted=False,
        )
        self._store_receipt(
            actor=actor,
            mutation_id=command.mutation_id,
            operation="create_task_relation",
            request_sha256=request_sha256,
            result=result,
            target_type="task_relation",
        )
        write_event(
            self.db,
            space_id=actor.space_id,
            actor_type=actor.actor_class,
            actor_id=actor.actor_id,
            source_type="work_task_relation",
            source_id=relation.relation_id,
            event_type="work_graph.task_relation.created",
            payload={
                "relation_id": relation.relation_id,
                "project_id": command.project_id,
                "kind": relation.kind,
                "graph_version": project.graph_version,
            },
        )
        return result

    def delete_task_relation(
        self, actor: WorkGraphActor, command: DeleteWorkTaskRelationCommand
    ) -> WorkTaskRelationResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay,
                actor=actor,
                operation="delete_task_relation",
                request_sha256=request_sha256,
            )
            return WorkTaskRelationResult.from_receipt_response(
                json.loads(replay.response_json)
            )

        project = self._acquire_graph_revision(
            actor,
            project_id=command.project_id,
            expected_graph_version=command.expected_graph_version,
        )
        relation = self.db.scalar(
            select(WorkTaskRelation).where(
                WorkTaskRelation.space_id == actor.space_id,
                WorkTaskRelation.project_id == command.project_id,
                WorkTaskRelation.relation_id == command.relation_id,
            )
        )
        if relation is None:
            raise WorkGraphServiceError("WORK_GRAPH_RELATION_NOT_FOUND")
        self.db.delete(relation)
        self.db.flush()
        result = WorkTaskRelationResult(
            relation_id=command.relation_id,
            project_id=command.project_id,
            graph_version=project.graph_version,
            deleted=True,
        )
        self._store_receipt(
            actor=actor,
            mutation_id=command.mutation_id,
            operation="delete_task_relation",
            request_sha256=request_sha256,
            result=result,
            target_type="task_relation",
        )
        write_event(
            self.db,
            space_id=actor.space_id,
            actor_type=actor.actor_class,
            actor_id=actor.actor_id,
            source_type="work_task_relation",
            source_id=command.relation_id,
            event_type="work_graph.task_relation.deleted",
            payload={
                "relation_id": command.relation_id,
                "project_id": command.project_id,
                "graph_version": project.graph_version,
            },
        )
        return result

    def create_execution_plan(
        self, actor: WorkGraphActor, command: CreateWorkExecutionPlanCommand
    ) -> WorkRunResult:
        if actor.actor_class not in {"user", "server", "system"}:
            raise WorkGraphServiceError("WORK_GRAPH_EXECUTION_PLAN_FORBIDDEN")
        request_sha256 = self._request_sha256(command.to_canonical_request())

        def replay_result() -> WorkRunResult | None:
            receipt = self._load_receipt(actor, command.mutation_id)
            if receipt is None:
                return None
            self._require_exact_replay(
                receipt, actor=actor, operation="create_execution_plan",
                request_sha256=request_sha256,
            )
            return WorkRunResult.from_receipt_response(json.loads(receipt.response_json))

        replay = replay_result()
        if replay is not None:
            return replay
        # Serialize plan creation on the head without changing the frozen contract.
        acquired = self.db.execute(
            update(WorkTaskHead)
            .where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == command.task_head_id,
                WorkTaskHead.version == command.expected_task_version,
            )
            .values(updated_at=utcnow())
        )
        if acquired.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_VERSION_CONFLICT")
        # A competing identical request may have committed while acquiring the row.
        replay = replay_result()
        if replay is not None:
            return replay
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == command.task_head_id,
            ).execution_options(populate_existing=True)
        )
        assert head is not None
        if head.current_run_id is not None:
            raise WorkGraphServiceError("WORK_GRAPH_ACTIVE_RUN_EXISTS")
        if len(command.steps) > self.limits.max_steps_per_run or sum(
            len(step.depends_on) for step in command.steps
        ) > self.limits.max_dependencies_per_run:
            raise WorkGraphServiceError("WORK_GRAPH_LIMIT_EXCEEDED")

        def child_mutation(label: str) -> str:
            material = f"execution-plan:{command.mutation_id}:{label}".encode("utf-8")
            return "execution_plan_" + hashlib.sha256(material).hexdigest()

        run = self.create_run(actor, CreateWorkRunCommand(
            child_mutation("run"), command.task_head_id, command.expected_task_version,
        ))
        step_ids: dict[str, str] = {}
        for index, step in enumerate(command.steps):
            run = self.add_step(actor, AddWorkStepCommand(
                child_mutation(f"step:{index}"), run.run_id, run.version,
                step.key, step.kind, step.title, step.objective_markdown, index,
                json.dumps(step.required_capabilities, ensure_ascii=False),
                json.dumps({"ceiling": step.authority_ceiling, "enforce_workspace_controls": True}),
            ))
            assert run.step_id is not None
            step_ids[step.key] = run.step_id
        for index, step in enumerate(command.steps):
            for dependency_index, prerequisite in enumerate(step.depends_on):
                run = self.add_step_dependency(actor, AddWorkStepDependencyCommand(
                    child_mutation(f"dependency:{index}:{dependency_index}"),
                    run.run_id, run.version, step_ids[prerequisite], step_ids[step.key],
                ))
        result = self.activate_run(actor, ActivateWorkRunCommand(
            child_mutation("activate"), run.run_id, run.version,
        ))
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="create_execution_plan", request_sha256=request_sha256,
            result=result, target_type="run",
        )
        return result

    def create_run(
        self, actor: WorkGraphActor, command: CreateWorkRunCommand
    ) -> WorkRunResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="create_run", request_sha256=request_sha256
            )
            return WorkRunResult.from_receipt_response(json.loads(replay.response_json))

        # A no-version-bump row write serializes run revision allocation while keeping
        # task content/version semantics independent from plan creation.
        acquired = self.db.execute(
            update(WorkTaskHead)
            .where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == command.task_head_id,
                WorkTaskHead.version == command.expected_task_version,
            )
            .values(updated_at=utcnow())
        )
        if acquired.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_VERSION_CONFLICT")
        head = self.db.scalar(
            select(WorkTaskHead)
            .where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == command.task_head_id,
            )
            .execution_options(populate_existing=True)
        )
        assert head is not None
        if head.lifecycle_state != "active":
            raise WorkGraphServiceError("WORK_GRAPH_TASK_ARCHIVED")
        project = self.db.scalar(
            select(WorkProject).where(
                WorkProject.space_id == actor.space_id,
                WorkProject.project_id == head.project_id,
            )
        )
        if project is None:
            raise WorkGraphServiceError("WORK_GRAPH_PROJECT_NOT_FOUND")
        if project.archived_at is not None:
            raise WorkGraphServiceError("WORK_GRAPH_PROJECT_ARCHIVED")
        revision = self.db.scalar(
            select(WorkTaskRevision).where(
                WorkTaskRevision.space_id == actor.space_id,
                WorkTaskRevision.task_head_id == head.task_head_id,
                WorkTaskRevision.task_revision_id == head.current_task_revision_id,
            )
        )
        if revision is None:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_REVISION_NOT_FOUND")
        latest_revision = self.db.scalar(
            select(func.max(WorkRun.revision)).where(
                WorkRun.space_id == actor.space_id,
                WorkRun.task_head_id == head.task_head_id,
            )
        )
        run = WorkRun(
            run_id=new_id("wrn"),
            space_id=actor.space_id,
            project_id=head.project_id,
            task_head_id=head.task_head_id,
            task_id=head.task_id,
            based_on_task_version=head.version,
            task_revision_id=revision.task_revision_id,
            task_revision_digest=revision.envelope_sha256,
            criterion_snapshot_digest=revision.criterion_digest,
            revision=(latest_revision or 0) + 1,
            version=1,
            topology_revision=0,
            state="draft",
        )
        self.db.add(run)
        self.db.flush()
        result = self._run_result(run)
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id, operation="create_run",
            request_sha256=request_sha256, result=result, target_type="run",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_run", source_id=run.run_id,
            event_type="work_graph.run.created",
            payload={"run_id": run.run_id, "revision": run.revision},
        )
        return result

    def add_step(
        self, actor: WorkGraphActor, command: AddWorkStepCommand
    ) -> WorkRunResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="add_step", request_sha256=request_sha256
            )
            return WorkRunResult.from_receipt_response(json.loads(replay.response_json))
        run = self._acquire_draft_run(
            actor, command.run_id, command.expected_run_version, topology_change=True
        )
        steps = list(
            self.db.scalars(
                select(WorkStep).where(
                    WorkStep.space_id == actor.space_id, WorkStep.run_id == run.run_id
                )
            )
        )
        if len(steps) >= self.limits.max_steps_per_run:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_LIMIT")
        if any(step.key == command.key for step in steps):
            raise WorkGraphServiceError("WORK_GRAPH_STEP_KEY_EXISTS")
        step = WorkStep(
            step_id=new_id("wst"), space_id=actor.space_id, run_id=run.run_id,
            key=command.key, kind=command.kind, custom_subtype=command.custom_subtype,
            title=command.title, objective_markdown=command.objective_markdown,
            version=1, sequence_hint=command.sequence_hint, execution_state="not_started",
            required_capabilities_json=command.canonical_capabilities_json(),
            authority_policy_json=command.canonical_authority_json(),
        )
        self.db.add(step)
        self.db.flush()
        result = self._run_result(run, step_id=step.step_id)
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id, operation="add_step",
            request_sha256=request_sha256, result=result, target_type="step",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_step", source_id=step.step_id,
            event_type="work_graph.step.created",
            payload={"run_id": run.run_id, "step_id": step.step_id, "run_version": run.version},
        )
        return result

    def add_step_dependency(
        self, actor: WorkGraphActor, command: AddWorkStepDependencyCommand
    ) -> WorkRunResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="add_step_dependency",
                request_sha256=request_sha256,
            )
            return WorkRunResult.from_receipt_response(json.loads(replay.response_json))
        run = self._acquire_draft_run(
            actor, command.run_id, command.expected_run_version, topology_change=True
        )
        endpoint_ids = {command.prerequisite_step_id, command.dependent_step_id}
        endpoints = list(
            self.db.scalars(
                select(WorkStep).where(
                    WorkStep.space_id == actor.space_id,
                    WorkStep.run_id == run.run_id,
                    WorkStep.step_id.in_(endpoint_ids),
                )
            )
        )
        if {step.step_id for step in endpoints} != endpoint_ids:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_NOT_FOUND")
        dependencies = list(
            self.db.scalars(
                select(WorkStepDependency).where(
                    WorkStepDependency.space_id == actor.space_id,
                    WorkStepDependency.run_id == run.run_id,
                )
            )
        )
        if len(dependencies) >= self.limits.max_dependencies_per_run:
            raise WorkGraphServiceError("WORK_GRAPH_DEPENDENCY_LIMIT")
        candidate = (command.prerequisite_step_id, command.dependent_step_id)
        if any(
            (item.prerequisite_step_id, item.dependent_step_id) == candidate
            for item in dependencies
        ):
            raise WorkGraphServiceError("WORK_GRAPH_DEPENDENCY_EXISTS")
        try:
            validate_directed_edge(
                (
                    (item.prerequisite_step_id, item.dependent_step_id)
                    for item in dependencies
                ),
                candidate,
                self.limits.max_steps_per_run,
            )
        except WorkGraphContractError as exc:
            raise WorkGraphServiceError("WORK_GRAPH_DEPENDENCY_CYCLE") from exc
        dependency = WorkStepDependency(
            step_dependency_id=new_id("wsd"), space_id=actor.space_id,
            run_id=run.run_id, prerequisite_step_id=command.prerequisite_step_id,
            dependent_step_id=command.dependent_step_id,
        )
        self.db.add(dependency)
        self.db.flush()
        result = self._run_result(run, dependency_id=dependency.step_dependency_id)
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="add_step_dependency", request_sha256=request_sha256,
            result=result, target_type="step_dependency",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_step_dependency",
            source_id=dependency.step_dependency_id,
            event_type="work_graph.step_dependency.created",
            payload={"run_id": run.run_id, "dependency_id": dependency.step_dependency_id},
        )
        return result

    def activate_run(
        self, actor: WorkGraphActor, command: ActivateWorkRunCommand
    ) -> WorkRunResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="activate_run", request_sha256=request_sha256
            )
            return WorkRunResult.from_receipt_response(json.loads(replay.response_json))
        run = self._acquire_draft_run(
            actor, command.run_id, command.expected_run_version, topology_change=False
        )
        steps = list(
            self.db.scalars(
                select(WorkStep).where(
                    WorkStep.space_id == actor.space_id, WorkStep.run_id == run.run_id
                )
            )
        )
        if not steps:
            raise WorkGraphServiceError("WORK_GRAPH_RUN_EMPTY")
        step_ids = {step.step_id for step in steps}
        dependencies = list(
            self.db.scalars(
                select(WorkStepDependency).where(
                    WorkStepDependency.space_id == actor.space_id,
                    WorkStepDependency.run_id == run.run_id,
                )
            )
        )
        if any(
            item.prerequisite_step_id not in step_ids
            or item.dependent_step_id not in step_ids
            for item in dependencies
        ):
            raise WorkGraphServiceError("WORK_GRAPH_DEPENDENCY_INVALID")
        self._validate_dependency_dag(dependencies)
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == run.task_head_id,
            )
        )
        revision = self.db.scalar(
            select(WorkTaskRevision).where(
                WorkTaskRevision.space_id == actor.space_id,
                WorkTaskRevision.task_revision_id == run.task_revision_id,
                WorkTaskRevision.task_head_id == run.task_head_id,
            )
        )
        if (
            head is None
            or revision is None
            or head.version != run.based_on_task_version
            or head.current_task_revision_id != run.task_revision_id
            or revision.envelope_sha256 != run.task_revision_digest
            or revision.criterion_digest != run.criterion_snapshot_digest
        ):
            raise WorkGraphServiceError("WORK_GRAPH_TASK_VERSION_CONFLICT")
        if _required_checks(revision, run.criterion_snapshot_digest):
            tests = [step for step in steps if step.kind == "test"]
            if len(tests) != 1:
                raise WorkGraphServiceError("WORK_GRAPH_VERIFICATION_STEP_REQUIRED")
            test = tests[0]
            policy = json.loads(test.authority_policy_json)
            if policy.get("ceiling") != "read_workspace" or policy.get("enforce_workspace_controls") is not True:
                raise WorkGraphServiceError("WORK_GRAPH_VERIFICATION_STEP_INVALID")
            # Only controlled steps can contribute to an automated run. Every
            # writer must finish and submit its commit before verification.
            ancestors = {test.step_id}
            while True:
                previous = len(ancestors)
                ancestors.update(edge.prerequisite_step_id for edge in dependencies
                                 if edge.dependent_step_id in ancestors)
                if len(ancestors) == previous:
                    break
            for step in steps:
                other = json.loads(step.authority_policy_json)
                if (other.get("ceiling") not in {"read_workspace", "write_workspace"}
                        or other.get("enforce_workspace_controls") is not True):
                    raise WorkGraphServiceError("WORK_GRAPH_VERIFICATION_STEP_INVALID")
                if step.step_id not in ancestors and other["ceiling"] == "write_workspace":
                    raise WorkGraphServiceError("WORK_GRAPH_VERIFICATION_DEPENDENCY_REQUIRED")
        acquired_head = self.db.execute(
            update(WorkTaskHead)
            .where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == run.task_head_id,
                WorkTaskHead.version == run.based_on_task_version,
                WorkTaskHead.current_task_revision_id == run.task_revision_id,
                or_(
                    WorkTaskHead.current_run_id.is_(None),
                    WorkTaskHead.current_run_id == run.run_id,
                ),
            )
            .values(current_run_id=run.run_id, updated_at=utcnow())
        )
        if acquired_head.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_ACTIVE_RUN_EXISTS")
        run.state = "active"
        run.activated_at = utcnow()
        run.updated_at = run.activated_at
        self.db.flush()
        result = self._run_result(run)
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id, operation="activate_run",
            request_sha256=request_sha256, result=result, target_type="run",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_run", source_id=run.run_id,
            event_type="work_graph.run.activated",
            payload={"run_id": run.run_id, "version": run.version},
        )
        return result

    def request_run_changes(
        self, actor: WorkGraphActor, command: RequestWorkRunChangesCommand
    ) -> WorkRunResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="request_run_changes",
                request_sha256=request_sha256,
            )
            return WorkRunResult.from_receipt_response(json.loads(replay.response_json))
        changed = self.db.execute(
            update(WorkRun)
            .where(
                WorkRun.space_id == actor.space_id,
                WorkRun.run_id == command.run_id,
                WorkRun.version == command.expected_run_version,
                WorkRun.state.in_(("active", "succeeded")),
            )
            .values(
                version=WorkRun.version + 1, state="superseded",
                terminal_at=utcnow(), terminal_reason=command.reason, updated_at=utcnow(),
            )
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_RUN_VERSION_CONFLICT")
        predecessor = self.db.scalar(
            select(WorkRun)
            .where(WorkRun.space_id == actor.space_id, WorkRun.run_id == command.run_id)
            .execution_options(populate_existing=True)
        )
        assert predecessor is not None
        self._require_mutable_project(actor, predecessor.project_id)
        old_steps = list(
            self.db.scalars(
                select(WorkStep).where(
                    WorkStep.space_id == actor.space_id,
                    WorkStep.run_id == predecessor.run_id,
                )
            )
        )
        old_dependencies = list(
            self.db.scalars(
                select(WorkStepDependency).where(
                    WorkStepDependency.space_id == actor.space_id,
                    WorkStepDependency.run_id == predecessor.run_id,
                )
            )
        )
        successor = WorkRun(
            run_id=new_id("wrn"), space_id=actor.space_id,
            project_id=predecessor.project_id, task_head_id=predecessor.task_head_id,
            task_id=predecessor.task_id,
            based_on_task_version=predecessor.based_on_task_version,
            task_revision_id=predecessor.task_revision_id,
            task_revision_digest=predecessor.task_revision_digest,
            criterion_snapshot_digest=predecessor.criterion_snapshot_digest,
            revision=predecessor.revision + 1, predecessor_run_id=predecessor.run_id,
            version=1, topology_revision=predecessor.topology_revision, state="draft",
        )
        self.db.add(successor)
        self.db.flush()
        step_id_map: dict[str, str] = {}
        for old in old_steps:
            step_id_map[old.step_id] = new_id("wst")
            self.db.add(
                WorkStep(
                    step_id=step_id_map[old.step_id], space_id=actor.space_id,
                    run_id=successor.run_id, key=old.key, kind=old.kind,
                    custom_subtype=old.custom_subtype, title=old.title,
                    objective_markdown=old.objective_markdown, version=1,
                    sequence_hint=old.sequence_hint, execution_state="not_started",
                    required_capabilities_json=old.required_capabilities_json,
                    authority_policy_json=old.authority_policy_json,
                )
            )
        self.db.flush()
        for old in old_dependencies:
            self.db.add(
                WorkStepDependency(
                    step_dependency_id=new_id("wsd"), space_id=actor.space_id,
                    run_id=successor.run_id,
                    prerequisite_step_id=step_id_map[old.prerequisite_step_id],
                    dependent_step_id=step_id_map[old.dependent_step_id],
                )
            )
        moved = self.db.execute(
            update(WorkTaskHead)
            .where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == predecessor.task_head_id,
                WorkTaskHead.current_run_id == predecessor.run_id,
            )
            .values(current_run_id=successor.run_id, updated_at=utcnow())
        )
        if moved.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_ACTIVE_RUN_EXISTS")
        self.db.flush()
        result = self._run_result(successor)
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="request_run_changes", request_sha256=request_sha256,
            result=result, target_type="run",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_run", source_id=successor.run_id,
            event_type="work_graph.run.changes_requested",
            payload={"run_id": successor.run_id, "predecessor_run_id": predecessor.run_id},
        )
        return result

    def bind_existing_execution(
        self, actor: WorkGraphActor, command: BindExistingExecutionCommand
    ) -> WorkExecutionResult:
        if actor.actor_class not in {"user", "server", "compat_adapter", "system"}:
            raise WorkGraphServiceError("WORK_GRAPH_BIND_FORBIDDEN")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="bind_existing_execution",
                request_sha256=request_sha256,
            )
            return WorkExecutionResult.from_receipt_response(json.loads(replay.response_json))
        run = self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id, WorkRun.run_id == command.run_id,
            )
        )
        step = self.db.scalar(
            select(WorkStep).where(
                WorkStep.space_id == actor.space_id, WorkStep.run_id == command.run_id,
                WorkStep.step_id == command.step_id,
            )
        )
        if run is None or step is None:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_NOT_FOUND")
        if run.state != "active":
            raise WorkGraphServiceError("WORK_GRAPH_RUN_NOT_ACTIVE")
        if step.version != command.expected_step_version:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_VERSION_CONFLICT")
        execution = (
            self.db.scalar(
                select(AgentTaskExecution).where(
                    AgentTaskExecution.space_id == actor.space_id,
                    AgentTaskExecution.execution_id == command.execution_id,
                )
            )
            if command.execution_id is not None else None
        )
        job = (
            self.db.scalar(
                select(Job).where(
                    Job.space_id == actor.space_id, Job.job_id == command.job_id,
                )
            )
            if command.job_id is not None else None
        )
        if command.execution_id is not None and execution is None:
            raise WorkGraphServiceError("WORK_GRAPH_EXECUTION_NOT_FOUND")
        if command.job_id is not None and job is None:
            raise WorkGraphServiceError("WORK_GRAPH_JOB_NOT_FOUND")
        if execution is not None and (
            execution.task_id != run.task_id
            or (job is not None and execution.job_id != job.job_id)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_EXECUTION_MISMATCH")
        if job is not None:
            try:
                payload = json.loads(resolve_job_payload_json(self.db, job))
            except (TypeError, ValueError, RecursionError) as exc:
                raise WorkGraphServiceError("WORK_GRAPH_JOB_MISMATCH") from exc
            if not isinstance(payload, dict) or payload.get("task_id") != run.task_id:
                raise WorkGraphServiceError("WORK_GRAPH_JOB_MISMATCH")
        self._verify_runtime_identity(
            actor.space_id, command.runtime_id, command.runtime_generation,
            job.worker_id if job is not None else None,
        )
        existing = self.db.scalar(
            select(WorkExecutionLink).where(
                WorkExecutionLink.space_id == actor.space_id,
                WorkExecutionLink.step_id == step.step_id,
                WorkExecutionLink.attempt_number == command.attempt_number,
            )
        )
        if existing is not None:
            raise WorkGraphServiceError("WORK_GRAPH_ATTEMPT_EXISTS")
        predecessor = None
        if command.attempt_number > 1:
            predecessor = self.db.scalar(
                select(WorkExecutionLink).where(
                    WorkExecutionLink.space_id == actor.space_id,
                    WorkExecutionLink.step_id == step.step_id,
                    WorkExecutionLink.attempt_number == command.attempt_number - 1,
                )
            )
            if predecessor is None:
                raise WorkGraphServiceError("WORK_GRAPH_ATTEMPT_PREDECESSOR_MISSING")
        changed = self.db.execute(
            update(WorkStep)
            .where(
                WorkStep.space_id == actor.space_id, WorkStep.step_id == step.step_id,
                WorkStep.version == command.expected_step_version,
            )
            .values(version=WorkStep.version + 1, updated_at=utcnow())
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_VERSION_CONFLICT")
        step = self.db.scalar(
            select(WorkStep).where(
                WorkStep.space_id == actor.space_id, WorkStep.step_id == step.step_id,
            ).execution_options(populate_existing=True)
        )
        assert step is not None
        link = WorkExecutionLink(
            execution_link_id=new_id("wel"), space_id=actor.space_id,
            run_id=run.run_id, step_id=step.step_id,
            attempt_number=command.attempt_number, execution_id=command.execution_id,
            job_id=command.job_id, session_id=execution.session_id if execution else None,
            runtime_id=command.runtime_id, runtime_generation=command.runtime_generation,
            predecessor_execution_link_id=(
                predecessor.execution_link_id if predecessor is not None else None
            ),
            supersession_reason="retry" if predecessor is not None else None,
            link_reason=command.link_reason,
        )
        self.db.add(link)
        self.db.flush()
        result = WorkExecutionResult(
            link.execution_link_id, run.run_id, step.step_id, link.attempt_number,
            step.version, step.execution_state,
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="bind_existing_execution", request_sha256=request_sha256,
            result=result, target_type="execution_link",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_execution_link",
            source_id=link.execution_link_id, event_type="work_graph.execution.bound",
            payload={"run_id": run.run_id, "step_id": step.step_id, "attempt_number": link.attempt_number},
        )
        return result

    def transition_linked_step(
        self, actor: WorkGraphActor, command: TransitionLinkedStepCommand
    ) -> WorkExecutionResult:
        if actor.actor_class not in {"worker", "server", "compat_adapter", "system"}:
            raise WorkGraphServiceError("WORK_GRAPH_TRANSITION_FORBIDDEN")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="transition_linked_step",
                request_sha256=request_sha256,
            )
            return WorkExecutionResult.from_receipt_response(json.loads(replay.response_json))
        link = self.db.scalar(
            select(WorkExecutionLink).where(
                WorkExecutionLink.space_id == actor.space_id,
                WorkExecutionLink.execution_id == command.execution_id,
            )
        )
        if link is None:
            raise WorkGraphServiceError("WORK_GRAPH_EXECUTION_LINK_NOT_FOUND")
        if (
            link.runtime_id != command.runtime_id
            or link.runtime_generation != command.runtime_generation
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RUNTIME_GENERATION_STALE")
        execution = self.db.scalar(
            select(AgentTaskExecution).where(
                AgentTaskExecution.space_id == actor.space_id,
                AgentTaskExecution.execution_id == command.execution_id,
            )
        )
        job = (
            self.db.scalar(
                select(Job).where(
                    Job.space_id == actor.space_id, Job.job_id == link.job_id,
                )
            ) if link.job_id is not None else None
        )
        if execution is None:
            raise WorkGraphServiceError("WORK_GRAPH_EXECUTION_NOT_FOUND")
        self._verify_runtime_identity(
            actor.space_id, command.runtime_id, command.runtime_generation,
            job.worker_id if job is not None else None,
            actor_worker_id=actor.actor_id if actor.actor_class == "worker" else None,
        )
        latest_attempt = self.db.scalar(
            select(func.max(WorkExecutionLink.attempt_number)).where(
                WorkExecutionLink.space_id == actor.space_id,
                WorkExecutionLink.step_id == link.step_id,
            )
        )
        if latest_attempt != link.attempt_number:
            raise WorkGraphServiceError("WORK_GRAPH_ATTEMPT_STALE")
        run = self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id, WorkRun.run_id == link.run_id,
            )
        )
        if run is None or run.state != "active":
            raise WorkGraphServiceError("WORK_GRAPH_RUN_NOT_ACTIVE")
        current_step = self.db.scalar(
            select(WorkStep).where(
                WorkStep.space_id == actor.space_id,
                WorkStep.step_id == link.step_id,
                WorkStep.run_id == link.run_id,
            )
        )
        if current_step is None:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_NOT_FOUND")
        allowed_transitions = {
            "not_started": {"queued", "running", "blocked", "succeeded", "failed", "cancelled"},
            "queued": {"running", "blocked", "succeeded", "failed", "cancelled"},
            "running": {"blocked", "succeeded", "failed", "cancelled"},
            "blocked": {"queued", "running", "succeeded", "failed", "cancelled"},
            "succeeded": set(), "failed": set(), "cancelled": set(),
        }
        if command.state not in allowed_transitions[current_step.execution_state]:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_TRANSITION_INVALID")
        changed = self.db.execute(
            update(WorkStep)
            .where(
                WorkStep.space_id == actor.space_id, WorkStep.step_id == link.step_id,
                WorkStep.run_id == link.run_id,
                WorkStep.version == command.expected_step_version,
            )
            .values(
                version=WorkStep.version + 1, execution_state=command.state,
                terminal_reason=None, updated_at=utcnow(),
            )
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_VERSION_CONFLICT")
        step = self.db.scalar(
            select(WorkStep).where(
                WorkStep.space_id == actor.space_id, WorkStep.step_id == link.step_id,
            ).execution_options(populate_existing=True)
        )
        assert step is not None
        execution.status = command.state
        execution.updated_at = utcnow()
        if job is not None:
            job.status = command.state
            job.updated_at = execution.updated_at
        head = self._acquire_projection_head(actor.space_id, run)
        step_states = tuple(
            self.db.scalars(
                select(WorkStep.execution_state).where(
                    WorkStep.space_id == actor.space_id, WorkStep.run_id == run.run_id,
                )
            )
        )
        execution_state = project_run_execution(step_states)
        attention_state = derive_attention(head.review_state, step_states)
        head.execution_state = execution_state
        head.attention_state = attention_state
        head.updated_at = utcnow()
        legacy = self.db.scalar(
            select(AgentTask).where(
                AgentTask.space_id == actor.space_id, AgentTask.task_id == run.task_id,
            )
        )
        if legacy is not None:
            legacy.status = project_legacy_task_status(
                head.lifecycle_state, execution_state, head.review_state, attention_state
            )
            legacy.latest_job_id = link.job_id
            if execution.session_id:
                legacy.latest_session_id = execution.session_id
            legacy.updated_at = head.updated_at
        self.db.flush()
        result = WorkExecutionResult(
            link.execution_link_id, run.run_id, step.step_id, link.attempt_number,
            step.version, step.execution_state, head.projection_revision,
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="transition_linked_step", request_sha256=request_sha256,
            result=result, target_type="step",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_step", source_id=step.step_id,
            event_type="work_graph.step.transitioned",
            payload={"run_id": run.run_id, "step_id": step.step_id, "state": step.execution_state,
                     "projection_revision": head.projection_revision},
        )
        return result

    def create_checkpoint(
        self, actor: WorkGraphActor, command: CreateWorkCheckpointCommand
    ) -> WorkCheckpointResult:
        if actor.actor_class != "worker":
            raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="create_checkpoint",
                request_sha256=request_sha256,
            )
            return WorkCheckpointResult.from_receipt_response(
                json.loads(replay.response_json)
            )
        head, run, step, link = self._execution_context(
            actor, run_id=command.run_id, step_id=command.step_id,
            execution_link_id=command.execution_link_id,
            runtime_id=command.runtime_id,
            runtime_generation=command.runtime_generation,
        )
        if (
            head.version != command.expected_task_version
            or run.version != command.expected_run_version
            or step.version != command.expected_step_version
        ):
            raise WorkGraphServiceError("WORK_GRAPH_VERSION_CONFLICT")
        latest = self.db.scalar(
            select(WorkCheckpoint)
            .where(
                WorkCheckpoint.space_id == actor.space_id,
                WorkCheckpoint.run_id == run.run_id,
                WorkCheckpoint.step_id == step.step_id,
            )
            .order_by(WorkCheckpoint.created_at.desc(), WorkCheckpoint.checkpoint_id.desc())
        )
        expected_predecessor = latest.checkpoint_id if latest is not None else None
        if command.predecessor_checkpoint_id != expected_predecessor:
            raise WorkGraphServiceError("WORK_GRAPH_CHECKPOINT_PREDECESSOR_STALE")
        changed = self.db.execute(
            update(WorkStep)
            .where(
                WorkStep.space_id == actor.space_id,
                WorkStep.run_id == run.run_id,
                WorkStep.step_id == step.step_id,
                WorkStep.version == command.expected_step_version,
            )
            .values(version=WorkStep.version + 1, updated_at=utcnow())
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_VERSION_CONFLICT")
        step = self.db.scalar(
            select(WorkStep).where(
                WorkStep.space_id == actor.space_id,
                WorkStep.step_id == step.step_id,
            ).execution_options(populate_existing=True)
        )
        assert step is not None
        state_json, _ = _canonical_json(command.state, self.limits.max_checkpoint_bytes)
        envelope = {
            "schema": "work-graph.checkpoint-envelope.v1",
            "task_head_id": head.task_head_id, "run_id": run.run_id,
            "step_id": step.step_id, "task_version": head.version,
            "run_version": run.version, "step_version": step.version,
            "predecessor_checkpoint_id": command.predecessor_checkpoint_id,
            "execution_link_id": link.execution_link_id,
            "execution_id": link.execution_id, "runtime_id": command.runtime_id,
            "runtime_generation": command.runtime_generation,
            "summary_markdown": command.summary_markdown,
            "state": command.state, "payload_schema": command.payload_schema,
        }
        _canonical_json(envelope, self.limits.max_checkpoint_bytes)
        envelope_sha256 = canonical_sha256(envelope)
        checkpoint = WorkCheckpoint(
            checkpoint_id=new_id("wcp"), space_id=actor.space_id,
            task_head_id=head.task_head_id, run_id=run.run_id, step_id=step.step_id,
            task_version=head.version, run_version=run.version,
            step_version=step.version,
            predecessor_checkpoint_id=command.predecessor_checkpoint_id,
            execution_link_id=link.execution_link_id,
            execution_id=link.execution_id, runtime_id=command.runtime_id,
            runtime_generation=command.runtime_generation,
            summary_markdown=command.summary_markdown, state_json=state_json,
            payload_schema=command.payload_schema,
            envelope_sha256=envelope_sha256,
        )
        self.db.add(checkpoint)
        self.db.flush()
        result = WorkCheckpointResult(
            checkpoint.checkpoint_id, envelope_sha256, step.version
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="create_checkpoint", request_sha256=request_sha256,
            result=result, target_type="checkpoint",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_checkpoint",
            source_id=checkpoint.checkpoint_id,
            event_type="work_graph.checkpoint.created",
            payload={"run_id": run.run_id, "step_id": step.step_id,
                     "envelope_sha256": envelope_sha256},
        )
        return result

    def create_handoff(
        self, actor: WorkGraphActor, command: CreateWorkHandoffCommand
    ) -> WorkHandoffResult:
        if actor.actor_class != "worker":
            raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="create_handoff",
                request_sha256=request_sha256,
            )
            return WorkHandoffResult.from_receipt_response(
                json.loads(replay.response_json)
            )
        head, run, step, link = self._execution_context(
            actor, run_id=command.run_id, step_id=command.step_id,
            execution_link_id=command.execution_link_id,
            runtime_id=command.runtime_id,
            runtime_generation=command.runtime_generation,
        )
        if (
            head.version != command.expected_task_version
            or run.version != command.expected_run_version
            or step.version != command.expected_step_version
        ):
            raise WorkGraphServiceError("WORK_GRAPH_VERSION_CONFLICT")
        checkpoint = self.db.scalar(
            select(WorkCheckpoint).where(
                WorkCheckpoint.space_id == actor.space_id,
                WorkCheckpoint.checkpoint_id == command.source_checkpoint_id,
                WorkCheckpoint.run_id == run.run_id,
                WorkCheckpoint.step_id == step.step_id,
                WorkCheckpoint.execution_link_id == link.execution_link_id,
            )
        )
        if checkpoint is None:
            raise WorkGraphServiceError("WORK_GRAPH_CHECKPOINT_NOT_FOUND")
        checkpoint_ref_ids = set(command.checkpoint_refs)
        if checkpoint.checkpoint_id not in checkpoint_ref_ids:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_HANDOFF")
        referenced_checkpoints = set(self.db.scalars(
            select(WorkCheckpoint.checkpoint_id).where(
                WorkCheckpoint.space_id == actor.space_id,
                WorkCheckpoint.run_id == run.run_id,
                WorkCheckpoint.checkpoint_id.in_(checkpoint_ref_ids),
            )
        ))
        if referenced_checkpoints != checkpoint_ref_ids:
            raise WorkGraphServiceError("WORK_GRAPH_CHECKPOINT_NOT_FOUND")
        artifact_ref_ids = set(command.artifact_refs)
        if artifact_ref_ids:
            referenced_artifacts = set(self.db.scalars(
                select(WorkArtifactEvidence.artifact_evidence_id).where(
                    WorkArtifactEvidence.space_id == actor.space_id,
                    WorkArtifactEvidence.run_id == run.run_id,
                    WorkArtifactEvidence.artifact_evidence_id.in_(artifact_ref_ids),
                )
            ))
            if referenced_artifacts != artifact_ref_ids:
                raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_NOT_FOUND")
        workspace_context = (
            command.workspace_context
            if isinstance(command.workspace_context, dict)
            else {}
        )
        receiver_worker = command.receiver_worker_selector
        source_binding_id = workspace_context.get("source_workspace_binding_id")
        receiver_binding_id = workspace_context.get("receiver_workspace_binding_id")
        repository_ref_id = workspace_context.get("repository_ref_id")
        snapshot_required = workspace_context.get("workspace_snapshot_required") is True
        is_cross_worker = (
            isinstance(receiver_worker, str)
            and bool(receiver_worker)
            and receiver_worker != actor.actor_id
        )
        if snapshot_required and not is_cross_worker:
            raise WorkGraphServiceError("WORK_GRAPH_WORKSPACE_ROUTE_REQUIRED")
        source_binding = None
        if is_cross_worker:
            if (
                not isinstance(source_binding_id, str)
                or not source_binding_id
                or not isinstance(receiver_binding_id, str)
                or not receiver_binding_id
                or not isinstance(repository_ref_id, str)
                or not repository_ref_id
            ):
                raise WorkGraphServiceError("WORK_GRAPH_WORKSPACE_ROUTE_REQUIRED")
            source_binding = self.db.scalar(
                select(WorkspaceBinding).where(
                    WorkspaceBinding.space_id == actor.space_id,
                    WorkspaceBinding.project_id == run.project_id,
                    WorkspaceBinding.repository_ref_id == repository_ref_id,
                    WorkspaceBinding.workspace_binding_id == source_binding_id,
                    WorkspaceBinding.worker_id == actor.actor_id,
                    WorkspaceBinding.state == "active",
                )
            )
            if source_binding is None:
                raise WorkGraphServiceError("WORK_GRAPH_WORKSPACE_BINDING_INVALID")
            receiver_binding = self.db.scalar(
                select(WorkspaceBinding).where(
                    WorkspaceBinding.space_id == actor.space_id,
                    WorkspaceBinding.project_id == run.project_id,
                    WorkspaceBinding.repository_ref_id == repository_ref_id,
                    WorkspaceBinding.workspace_binding_id == receiver_binding_id,
                    WorkspaceBinding.worker_id == receiver_worker,
                    WorkspaceBinding.state == "active",
                )
            )
            if (
                receiver_binding is None
                or receiver_binding.remote_fingerprint
                != source_binding.remote_fingerprint
                or receiver_binding.observed_base_commit
                != source_binding.observed_base_commit
            ):
                raise WorkGraphServiceError("WORK_GRAPH_WORKSPACE_BINDING_INVALID")
            workers = {
                worker.worker_id: worker
                for worker in self.db.scalars(
                    select(Worker).where(
                        Worker.space_id == actor.space_id,
                        Worker.worker_id.in_((actor.actor_id, receiver_worker)),
                    )
                )
            }
            for required_worker_id in (actor.actor_id, receiver_worker):
                worker = workers.get(required_worker_id)
                try:
                    capabilities = (
                        {} if worker is None else json.loads(worker.capabilities_json)
                    )
                except (TypeError, ValueError):
                    capabilities = {}
                if (
                    not isinstance(capabilities, dict)
                    or capabilities.get("file_transfer_v2") is not True
                    or capabilities.get("workspace_snapshot_v1") is not True
                ):
                    raise WorkGraphServiceError(
                        "WORK_GRAPH_WORKSPACE_SNAPSHOT_UNSUPPORTED"
                    )
        envelope = {
            key: value for key, value in command.to_canonical_request().items()
            if not key.startswith("expected_")
        }
        envelope.update({
            "task_head_id": head.task_head_id, "task_version": head.version,
            "run_version": run.version, "step_version": step.version,
            "source_checkpoint_sha256": checkpoint.envelope_sha256,
        })
        _canonical_json(envelope, self.limits.max_handoff_bytes)
        envelope_sha256 = canonical_sha256(envelope)
        handoff = WorkHandoff(
            handoff_id=new_id("who"), space_id=actor.space_id,
            task_head_id=head.task_head_id, run_id=run.run_id, step_id=step.step_id,
            task_version=head.version, run_version=run.version,
            step_version=step.version,
            source_checkpoint_id=checkpoint.checkpoint_id,
            execution_link_id=link.execution_link_id,
            runtime_id=command.runtime_id,
            runtime_generation=command.runtime_generation,
            objective_markdown=command.objective_markdown,
            constraints_json=_canonical_json(command.constraints, self.limits.max_handoff_bytes)[0],
            acceptance_criteria_json=_canonical_json(
                command.acceptance_criteria, self.limits.max_handoff_bytes
            )[0],
            unresolved_risks_json=_canonical_json(
                command.unresolved_risks, self.limits.max_handoff_bytes
            )[0],
            artifact_refs_json=_canonical_json(
                command.artifact_refs, self.limits.max_handoff_bytes
            )[0],
            checkpoint_refs_json=_canonical_json(
                command.checkpoint_refs, self.limits.max_handoff_bytes
            )[0],
            workspace_context_json=_canonical_json(
                command.workspace_context, self.limits.max_handoff_bytes
            )[0],
            requested_role=command.requested_role,
            authority_policy_json=_canonical_json(
                command.authority_policy, self.limits.max_handoff_bytes
            )[0],
            required_capabilities_json=_canonical_json(
                command.required_capabilities, self.limits.max_handoff_bytes
            )[0],
            receiver_worker_selector=command.receiver_worker_selector,
            receiver_provider_selector=command.receiver_provider_selector,
            receiver_runtime_selector=command.receiver_runtime_selector,
            envelope_schema=command.envelope_schema,
            envelope_sha256=envelope_sha256,
        )
        self.db.add(handoff)
        self.db.flush()
        result = WorkHandoffResult(handoff.handoff_id, envelope_sha256)
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="create_handoff", request_sha256=request_sha256,
            result=result, target_type="handoff",
        )
        if is_cross_worker:
            assert source_binding is not None
            assert isinstance(repository_ref_id, str)
            snapshot_job_id = (
                "job_"
                + hashlib.sha256(
                    f"workspace-snapshot:{handoff.handoff_id}".encode("utf-8")
                ).hexdigest()[:32]
            )
            snapshot_payload = {
                "project_id": run.project_id,
                "repository_ref_id": repository_ref_id,
                "source_workspace_binding_id": source_binding.workspace_binding_id,
                "receiver_workspace_binding_id": receiver_binding.workspace_binding_id,
                "handoff_id": handoff.handoff_id,
                "source_execution_link_id": link.execution_link_id,
                "expected_version": source_binding.version,
                "base_commit": source_binding.observed_base_commit,
            }
            snap_job = Job(
                job_id=snapshot_job_id,
                space_id=actor.space_id,
                kind="workspace_snapshot_prepare",
                worker_id=actor.actor_id,
                workspace_root=source_binding.workspace_root,
                namespace="default",
                status="queued",
                created_by=actor.actor_id,
            )
            set_job_bodies(
                self.db,
                snap_job,
                payload_json=_canonical_json(
                    snapshot_payload, self.limits.max_handoff_bytes
                )[0],
            )
            self.db.add(snap_job)
            self.db.flush()
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_handoff",
            source_id=handoff.handoff_id, event_type="work_graph.handoff.created",
            payload={"run_id": run.run_id, "step_id": step.step_id,
                     "envelope_sha256": envelope_sha256},
        )
        return result

    def acknowledge_handoff(
        self, actor: WorkGraphActor, command: AcknowledgeWorkHandoffCommand
    ) -> WorkHandoffReceiptResult:
        if actor.actor_class != "worker":
            raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="acknowledge_handoff",
                request_sha256=request_sha256,
            )
            return WorkHandoffReceiptResult.from_receipt_response(
                json.loads(replay.response_json)
            )
        handoff = self.db.scalar(
            select(WorkHandoff).where(
                WorkHandoff.space_id == actor.space_id,
                WorkHandoff.handoff_id == command.handoff_id,
            ).with_for_update()
        )
        if handoff is None:
            raise WorkGraphServiceError("WORK_GRAPH_HANDOFF_NOT_FOUND")
        if handoff.envelope_sha256 != command.observed_envelope_sha256:
            raise WorkGraphServiceError("WORK_GRAPH_HANDOFF_DIGEST_MISMATCH")
        if (
            handoff.receiver_worker_selector is not None
            and handoff.receiver_worker_selector != actor.actor_id
        ):
            raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        if (
            handoff.receiver_runtime_selector is not None
            and handoff.receiver_runtime_selector != command.receiver_runtime_id
        ):
            raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        self._verify_runtime_identity(
            actor.space_id, command.receiver_runtime_id,
            command.receiver_runtime_generation, actor.actor_id,
            actor_worker_id=actor.actor_id,
        )
        receiver_provider = None
        if command.receiver_runtime_id is not None:
            receiver_provider = self.db.scalar(
                select(RuntimeConversation.provider)
                .join(
                    RuntimeInstance,
                    RuntimeInstance.conversation_id == RuntimeConversation.conversation_id,
                )
                .where(
                    RuntimeConversation.space_id == actor.space_id,
                    RuntimeInstance.space_id == actor.space_id,
                    RuntimeInstance.runtime_id == command.receiver_runtime_id,
                )
            )
        if (
            handoff.receiver_provider_selector is not None
            and handoff.receiver_provider_selector != receiver_provider
        ):
            raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        try:
            workspace_context = json.loads(handoff.workspace_context_json)
        except (TypeError, ValueError):
            workspace_context = {}
        snapshot_required = (
            isinstance(workspace_context, dict)
            and workspace_context.get("workspace_snapshot_required") is True
        )
        handoff_source = self.db.scalar(
            select(WorkMutationReceipt).where(
                WorkMutationReceipt.space_id == actor.space_id,
                WorkMutationReceipt.operation == "create_handoff",
                WorkMutationReceipt.target_type == "handoff",
                WorkMutationReceipt.target_id == handoff.handoff_id,
                WorkMutationReceipt.actor_class == "worker",
            )
        )
        if (
            handoff.receiver_worker_selector is None
            and handoff_source is not None
            and handoff_source.actor_id != actor.actor_id
        ):
            raise WorkGraphServiceError("WORK_GRAPH_WORKSPACE_ROUTE_REQUIRED")
        snapshot_required = snapshot_required or (
            handoff_source is not None
            and handoff_source.actor_id != actor.actor_id
        )
        if command.decision == "accepted":
            workspace_snapshot = self.db.scalar(
                select(WorkspaceSnapshot).where(
                    WorkspaceSnapshot.space_id == actor.space_id,
                    WorkspaceSnapshot.handoff_id == handoff.handoff_id,
                )
            )
            if snapshot_required or workspace_snapshot is not None:
                if workspace_snapshot is None:
                    raise WorkGraphServiceError(
                        "WORK_GRAPH_WORKSPACE_SNAPSHOT_UNCONFIRMED"
                    )
                snapshot_receipt = self.db.scalar(
                    select(WorkspaceSnapshotReceipt).where(
                        WorkspaceSnapshotReceipt.space_id == actor.space_id,
                        WorkspaceSnapshotReceipt.snapshot_id
                        == workspace_snapshot.snapshot_id,
                        WorkspaceSnapshotReceipt.handoff_id == handoff.handoff_id,
                        WorkspaceSnapshotReceipt.receiver_worker_id == actor.actor_id,
                        WorkspaceSnapshotReceipt.observed_manifest_sha256
                        == workspace_snapshot.manifest_sha256,
                        WorkspaceSnapshotReceipt.decision == "accepted",
                    )
                )
                if snapshot_receipt is None:
                    raise WorkGraphServiceError(
                        "WORK_GRAPH_WORKSPACE_SNAPSHOT_UNCONFIRMED"
                    )
        receipt = WorkHandoffReceipt(
            handoff_receipt_id=new_id("whr"), space_id=actor.space_id,
            handoff_id=handoff.handoff_id, receiver_worker_id=actor.actor_id,
            receiver_provider=receiver_provider,
            receiver_runtime_id=command.receiver_runtime_id,
            receiver_runtime_generation=command.receiver_runtime_generation,
            mutation_id=command.mutation_id,
            observed_envelope_sha256=command.observed_envelope_sha256,
            decision=command.decision,
            reason_classification=command.reason_classification,
        )
        self.db.add(receipt)
        self.db.flush()
        result = WorkHandoffReceiptResult(
            receipt.handoff_receipt_id, handoff.handoff_id, receipt.decision
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="acknowledge_handoff", request_sha256=request_sha256,
            result=result, target_type="handoff_receipt",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_handoff",
            source_id=handoff.handoff_id,
            event_type="work_graph.handoff.acknowledged",
            payload={"decision": receipt.decision,
                     "envelope_sha256": handoff.envelope_sha256},
        )
        return result

    def attach_artifact_evidence(
        self, actor: WorkGraphActor, command: AttachArtifactEvidenceCommand
    ) -> WorkArtifactEvidenceResult:
        if actor.actor_class != "worker":
            raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="attach_artifact_evidence",
                request_sha256=request_sha256,
            )
            return WorkArtifactEvidenceResult.from_receipt_response(
                json.loads(replay.response_json)
            )
        head, run, step, link = self._execution_context(
            actor, run_id=command.run_id, step_id=command.step_id,
            execution_link_id=command.execution_link_id,
            runtime_id=command.runtime_id,
            runtime_generation=command.runtime_generation,
        )
        artifact = self.db.scalar(
            select(AgentArtifact).where(
                AgentArtifact.space_id == actor.space_id,
                AgentArtifact.artifact_id == command.artifact_id,
                AgentArtifact.task_id == head.task_id,
            )
        )
        if artifact is None:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_NOT_FOUND")
        if self.db.scalar(
            select(WorkArtifactEvidence.artifact_evidence_id).where(
                WorkArtifactEvidence.space_id == actor.space_id,
                WorkArtifactEvidence.artifact_id == artifact.artifact_id,
            )
        ) is not None:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_EVIDENCE_EXISTS")
        if command.source_kind != "inline" or artifact.content_markdown is None:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_UNVERIFIED")
        content = artifact.content_markdown.encode("utf-8")
        if len(content) != command.byte_size or hashlib.sha256(content).hexdigest() != command.sha256:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_DIGEST_MISMATCH")
        revision = self.db.scalar(
            select(WorkTaskRevision).where(
                WorkTaskRevision.space_id == actor.space_id,
                WorkTaskRevision.task_revision_id == run.task_revision_id,
            )
        )
        if revision is None:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_NOT_FOUND")
        criteria = json.loads(revision.acceptance_criteria_json)
        criterion_keys = {
            criterion.get("key") for criterion in criteria if isinstance(criterion, dict)
        }
        if not set(command.criterion_keys).issubset(criterion_keys):
            raise WorkGraphServiceError("WORK_GRAPH_CRITERION_NOT_FOUND")
        if command.checkpoint_id is not None:
            checkpoint = self.db.scalar(
                select(WorkCheckpoint).where(
                    WorkCheckpoint.space_id == actor.space_id,
                    WorkCheckpoint.checkpoint_id == command.checkpoint_id,
                    WorkCheckpoint.run_id == run.run_id,
                    WorkCheckpoint.step_id == step.step_id,
                    WorkCheckpoint.execution_link_id == link.execution_link_id,
                )
            )
            if checkpoint is None:
                raise WorkGraphServiceError("WORK_GRAPH_CHECKPOINT_NOT_FOUND")
        evidence = WorkArtifactEvidence(
            artifact_evidence_id=new_id("wae"), space_id=actor.space_id,
            artifact_id=artifact.artifact_id, task_head_id=head.task_head_id,
            run_id=run.run_id, step_id=step.step_id,
            checkpoint_id=command.checkpoint_id,
            execution_link_id=link.execution_link_id,
            execution_id=link.execution_id, runtime_id=command.runtime_id,
            runtime_generation=command.runtime_generation,
            content_kind=command.content_kind, source_kind=command.source_kind,
            mime_type=command.mime_type, byte_size=command.byte_size,
            sha256=command.sha256, captured_at=utcnow(),
            hash_verified_at_creation=True,
            criterion_snapshot_digest=run.criterion_snapshot_digest,
            criterion_keys_json=json.dumps(
                list(command.criterion_keys), separators=(",", ":"), ensure_ascii=False
            ),
        )
        self.db.add(evidence)
        self.db.flush()
        result = WorkArtifactEvidenceResult(
            evidence.artifact_evidence_id, artifact.artifact_id, evidence.sha256,
            "hash_verified",
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="attach_artifact_evidence", request_sha256=request_sha256,
            result=result, target_type="artifact_evidence",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_artifact_evidence",
            source_id=evidence.artifact_evidence_id,
            event_type="work_graph.artifact_evidence.attached",
            payload={"run_id": run.run_id, "step_id": step.step_id,
                     "sha256": evidence.sha256},
        )
        return result

    def verify_artifact_evidence(
        self, actor: WorkGraphActor, command: VerifyArtifactEvidenceCommand
    ) -> WorkArtifactVerificationResult:
        if actor.actor_class not in {"user", "server", "system"}:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_FORBIDDEN")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="verify_artifact_evidence",
                request_sha256=request_sha256,
            )
            return WorkArtifactVerificationResult.from_receipt_response(
                json.loads(replay.response_json)
            )
        evidence = self.db.scalar(
            select(WorkArtifactEvidence).where(
                WorkArtifactEvidence.space_id == actor.space_id,
                WorkArtifactEvidence.artifact_evidence_id == command.artifact_evidence_id,
            )
        )
        if evidence is None:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_NOT_FOUND")
        if command.criterion_key not in set(json.loads(evidence.criterion_keys_json)):
            raise WorkGraphServiceError("WORK_GRAPH_CRITERION_NOT_FOUND")
        revision = self.db.scalar(
            select(WorkTaskRevision).join(WorkRun, WorkRun.task_revision_id == WorkTaskRevision.task_revision_id)
            .where(WorkRun.run_id == evidence.run_id, WorkRun.space_id == actor.space_id,
                   WorkTaskRevision.space_id == actor.space_id)
        )
        if revision is None:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_NOT_FOUND")
        if command.criterion_key in _required_checks(revision, evidence.criterion_snapshot_digest):
            link = self.db.get(WorkExecutionLink, evidence.execution_link_id) if evidence.execution_link_id else None
            job = self.db.scalar(select(Job).where(Job.job_id == link.job_id)) if link and link.job_id else None
            if (actor.actor_class != "server" or job is None or job.space_id != actor.space_id
                    or job.kind != "workspace_verify" or job.job_id != actor.actor_id
                    or job.status != "running" or evidence.content_kind != "verification"):
                raise WorkGraphServiceError("WORK_GRAPH_AUTOMATED_VERIFICATION_FORBIDDEN")
        latest = self.db.scalar(
            select(WorkArtifactVerification)
            .where(
                WorkArtifactVerification.space_id == actor.space_id,
                WorkArtifactVerification.artifact_evidence_id == evidence.artifact_evidence_id,
                WorkArtifactVerification.criterion_key == command.criterion_key,
            )
            .order_by(WorkArtifactVerification.sequence.desc())
        )
        expected_predecessor = (
            latest.artifact_verification_id if latest is not None else None
        )
        expected_sequence = latest.sequence + 1 if latest is not None else 1
        if (
            command.predecessor_artifact_verification_id != expected_predecessor
            or command.sequence != expected_sequence
        ):
            raise WorkGraphServiceError("WORK_GRAPH_VERIFICATION_PREDECESSOR_STALE")
        if not evidence.hash_verified_at_creation:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_UNVERIFIED")
        self._require_evidence_content(evidence)
        verification = WorkArtifactVerification(
            artifact_verification_id=new_id("wav"), space_id=actor.space_id,
            artifact_evidence_id=evidence.artifact_evidence_id,
            artifact_sha256=evidence.sha256,
            criterion_snapshot_digest=evidence.criterion_snapshot_digest,
            criterion_key=command.criterion_key,
            predecessor_artifact_verification_id=expected_predecessor,
            sequence=command.sequence, decision=command.decision,
            verifier_actor_class=actor.actor_class,
            verifier_actor_id=actor.actor_id,
            reason_classification=command.reason_classification,
        )
        self.db.add(verification)
        self.db.flush()
        result = WorkArtifactVerificationResult(
            verification.artifact_verification_id, evidence.artifact_evidence_id,
            verification.sequence, verification.decision,
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="verify_artifact_evidence", request_sha256=request_sha256,
            result=result, target_type="artifact_verification",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_artifact_evidence",
            source_id=evidence.artifact_evidence_id,
            event_type="work_graph.artifact_evidence.verified",
            payload={"criterion_key": command.criterion_key,
                     "decision": command.decision, "sequence": command.sequence},
        )
        return result

    def replace_completion_proposal(
        self, actor: WorkGraphActor, command: ReplaceWorkCompletionCommand,
    ) -> WorkReviewResult:
        if actor.actor_class != "user":
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_FORBIDDEN")
        return self.propose_completion(actor, command)

    def propose_completion(
        self, actor: WorkGraphActor, command: ProposeWorkCompletionCommand
    ) -> WorkReviewResult:
        replacement_id = command.proposal_id if isinstance(command, ReplaceWorkCompletionCommand) else None
        operation = "replace_completion_proposal" if replacement_id is not None else "propose_completion"
        if replacement_id is not None and actor.actor_class != "user":
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_FORBIDDEN")
        if actor.actor_class not in {"user", "worker", "server", "compat_adapter", "system"}:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_FORBIDDEN")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation=operation,
                request_sha256=request_sha256,
            )
            return WorkReviewResult.from_receipt_response(json.loads(replay.response_json))
        run = self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id, WorkRun.run_id == command.run_id,
            )
        )
        if run is None or run.state != "active":
            raise WorkGraphServiceError("WORK_GRAPH_RUN_NOT_ACTIVE")
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == run.task_head_id,
                WorkTaskHead.current_run_id == run.run_id,
            )
        )
        if head is None:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_NOT_FOUND")
        if replacement_id is not None:
            # Serialize replacement with other head transitions, without exposing
            # an intermediate non-pending state or editing the old decision.
            locked = self.db.execute(update(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == head.task_head_id,
                WorkTaskHead.version == command.expected_task_version,
                WorkTaskHead.current_run_id == run.run_id,
                WorkTaskHead.latest_review_decision_id == replacement_id,
                WorkTaskHead.review_state == "pending",
                WorkTaskHead.lifecycle_state == "active",
            ).values(updated_at=utcnow()))
            if locked.rowcount != 1:
                replay = self._load_receipt(actor, command.mutation_id)
                if replay is not None:
                    self._require_exact_replay(replay, actor=actor, operation=operation, request_sha256=request_sha256)
                    return WorkReviewResult.from_receipt_response(json.loads(replay.response_json))
                raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
            self.db.refresh(head)
            self.db.refresh(run)
            project = self.db.scalar(select(WorkProject).where(
                WorkProject.space_id == actor.space_id, WorkProject.project_id == head.project_id,
            ))
            if run.state != "active" or project is None or project.archived_at is not None:
                raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        if (
            head.version != command.expected_task_version
            or run.revision != command.expected_run_revision
        ):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        if replacement_id is None and head.review_state not in {"not_requested", "changes_requested"}:
            raise WorkGraphServiceError("WORK_GRAPH_STATE_INVALID")
        step_states = tuple(self.db.scalars(
            select(WorkStep.execution_state).where(
                WorkStep.space_id == actor.space_id, WorkStep.run_id == run.run_id,
            )
        ))
        if not step_states or any(state != "succeeded" for state in step_states):
            raise WorkGraphServiceError("WORK_GRAPH_STATE_INVALID")
        evidence = list(self.db.scalars(
            select(WorkArtifactEvidence).where(
                WorkArtifactEvidence.space_id == actor.space_id,
                WorkArtifactEvidence.run_id == run.run_id,
            )
        ))
        current_ids = tuple(sorted(
            (item.artifact_evidence_id for item in evidence), key=lambda value: value.encode("utf-8")
        ))
        if current_ids != command.artifact_evidence_ids:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        if replacement_id is not None:
            previous = self.db.scalar(select(WorkReviewDecision).where(
                WorkReviewDecision.space_id == actor.space_id,
                WorkReviewDecision.review_decision_id == replacement_id,
                WorkReviewDecision.task_head_id == head.task_head_id,
                WorkReviewDecision.run_id == run.run_id,
                WorkReviewDecision.decision == "propose_completion",
            ))
            if previous is None:
                raise WorkGraphServiceError("WORK_GRAPH_REVIEW_NOT_FOUND")
            if self.review_proposal_is_current(head, run, previous, evidence):
                raise WorkGraphServiceError("WORK_GRAPH_STATE_INVALID")
        if actor.actor_class == "worker":
            owns_proposal_evidence = any(
                item.runtime_id is not None
                and self.db.scalar(
                    select(RuntimeInstance.runtime_id).where(
                        RuntimeInstance.space_id == actor.space_id,
                        RuntimeInstance.runtime_id == item.runtime_id,
                        RuntimeInstance.generation == item.runtime_generation,
                        RuntimeInstance.owner_worker_id == actor.actor_id,
                        RuntimeInstance.lifecycle_state == "active",
                    )
                ) is not None
                for item in evidence
            )
            if not owns_proposal_evidence:
                raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        self._require_verified_criteria(actor.space_id, run, evidence)
        artifact_set_digest = self._artifact_set_digest(evidence)
        revision = self.db.scalar(
            select(WorkTaskRevision).where(
                WorkTaskRevision.space_id == actor.space_id,
                WorkTaskRevision.task_revision_id == run.task_revision_id,
            )
        )
        assert revision is not None
        if replacement_id is not None and (
            head.current_task_revision_id != run.task_revision_id
            or revision.criterion_digest != run.criterion_snapshot_digest
        ):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        changed = self.db.execute(
            update(WorkTaskHead)
            .where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == head.task_head_id,
                WorkTaskHead.version == command.expected_task_version,
                WorkTaskHead.current_run_id == run.run_id,
            )
            .values(
                version=WorkTaskHead.version + 1, review_state="pending",
                attention_state="review_required", updated_at=utcnow(),
            )
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == run.task_head_id,
            ).execution_options(populate_existing=True)
        )
        assert head is not None
        decision = WorkReviewDecision(
            review_decision_id=new_id("wrd"), space_id=actor.space_id,
            task_head_id=head.task_head_id, run_id=run.run_id,
            proposal_id=replacement_id,
            predecessor_review_decision_id=head.latest_review_decision_id,
            decision="propose_completion", task_version=head.version,
            run_revision=run.revision,
            task_revision_id=revision.task_revision_id,
            task_revision_digest=revision.envelope_sha256,
            criterion_snapshot_digest=run.criterion_snapshot_digest,
            artifact_evidence_ids_json=json.dumps(list(current_ids), separators=(",", ":")),
            artifact_set_digest=artifact_set_digest,
            note_markdown=command.note_markdown,
            reviewer_actor_class=actor.actor_class,
            reviewer_actor_id=actor.actor_id,
        )
        self.db.add(decision)
        self.db.flush()
        head.latest_review_decision_id = decision.review_decision_id
        self._project_review_to_legacy(head, run.task_id)
        result = WorkReviewResult(
            decision.review_decision_id, head.version, "pending", artifact_set_digest
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation=operation, request_sha256=request_sha256,
            result=result, target_type="review_decision",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_review_decision",
            source_id=decision.review_decision_id,
            event_type="work_graph.review.replaced" if replacement_id is not None else "work_graph.review.proposed",
            payload={"run_id": run.run_id, "artifact_set_digest": artifact_set_digest,
                     **({"replaced_proposal_id": replacement_id} if replacement_id is not None else {})},
        )
        return result

    def decide_review(
        self, actor: WorkGraphActor, command: DecideWorkReviewCommand
    ) -> WorkReviewResult:
        if actor.actor_class != "user":
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_FORBIDDEN")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="decide_review",
                request_sha256=request_sha256,
            )
            return WorkReviewResult.from_receipt_response(json.loads(replay.response_json))
        proposal = self.db.scalar(
            select(WorkReviewDecision).where(
                WorkReviewDecision.space_id == actor.space_id,
                WorkReviewDecision.review_decision_id == command.proposal_id,
                WorkReviewDecision.decision == "propose_completion",
            )
        )
        if proposal is None:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_NOT_FOUND")
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == proposal.task_head_id,
            )
        )
        run = self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id, WorkRun.run_id == proposal.run_id,
            )
        )
        if head is None or run is None:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_NOT_FOUND")
        if (
            head.version != command.expected_task_version
            or proposal.task_version != command.expected_task_version
            or run.revision != command.expected_run_revision
            or proposal.run_revision != command.expected_run_revision
            or head.current_run_id != run.run_id
            or head.review_state != "pending"
            or head.latest_review_decision_id != proposal.review_decision_id
        ):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        evidence = list(self.db.scalars(
            select(WorkArtifactEvidence).where(
                WorkArtifactEvidence.space_id == actor.space_id,
                WorkArtifactEvidence.run_id == run.run_id,
            )
        ))
        current_ids = tuple(sorted(
            (item.artifact_evidence_id for item in evidence), key=lambda value: value.encode("utf-8")
        ))
        if (
            json.loads(proposal.artifact_evidence_ids_json) != list(current_ids)
            or self._artifact_set_digest(evidence) != proposal.artifact_set_digest
        ):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        self._require_review_snapshot(head, run, proposal, evidence)
        self._require_verified_criteria(actor.space_id, run, evidence)
        review_state = "accepted" if command.decision == "accept" else "rejected"
        changed = self.db.execute(
            update(WorkTaskHead)
            .where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == head.task_head_id,
                WorkTaskHead.version == command.expected_task_version,
                WorkTaskHead.review_state == "pending",
            )
            .values(
                version=WorkTaskHead.version + 1, review_state=review_state,
                attention_state="none", updated_at=utcnow(),
            )
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        run.state = "succeeded"
        run.version += 1
        run.terminal_at = utcnow()
        run.terminal_reason = f"review_{command.decision}"
        run.updated_at = run.terminal_at
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == proposal.task_head_id,
            ).execution_options(populate_existing=True)
        )
        assert head is not None
        decision = WorkReviewDecision(
            review_decision_id=new_id("wrd"), space_id=actor.space_id,
            task_head_id=head.task_head_id, run_id=run.run_id,
            proposal_id=proposal.review_decision_id,
            predecessor_review_decision_id=proposal.review_decision_id,
            decision=command.decision, task_version=head.version,
            run_revision=run.revision,
            task_revision_id=proposal.task_revision_id,
            task_revision_digest=proposal.task_revision_digest,
            criterion_snapshot_digest=proposal.criterion_snapshot_digest,
            artifact_evidence_ids_json=proposal.artifact_evidence_ids_json,
            artifact_set_digest=proposal.artifact_set_digest,
            note_markdown=command.note_markdown,
            reviewer_actor_class=actor.actor_class,
            reviewer_actor_id=actor.actor_id,
        )
        self.db.add(decision)
        self.db.flush()
        head.latest_review_decision_id = decision.review_decision_id
        self._project_review_to_legacy(head, run.task_id)
        result = WorkReviewResult(
            decision.review_decision_id, head.version, review_state,
            proposal.artifact_set_digest,
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="decide_review", request_sha256=request_sha256,
            result=result, target_type="review_decision",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_review_decision",
            source_id=decision.review_decision_id,
            event_type=f"work_graph.review.{command.decision}",
            payload={"proposal_id": proposal.review_decision_id,
                     "artifact_set_digest": proposal.artifact_set_digest},
        )
        return result

    def request_review_changes(
        self, actor: WorkGraphActor, command: RequestWorkReviewChangesCommand
    ) -> WorkReviewResult:
        if actor.actor_class != "user":
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_FORBIDDEN")
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor=actor, operation="request_review_changes",
                request_sha256=request_sha256,
            )
            return WorkReviewResult.from_receipt_response(json.loads(replay.response_json))
        proposal = self.db.scalar(
            select(WorkReviewDecision).where(
                WorkReviewDecision.space_id == actor.space_id,
                WorkReviewDecision.review_decision_id == command.proposal_id,
                WorkReviewDecision.decision == "propose_completion",
            )
        )
        if proposal is None:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_NOT_FOUND")
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == proposal.task_head_id,
            )
        )
        run = self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id, WorkRun.run_id == proposal.run_id,
            )
        )
        if head is None or run is None:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_NOT_FOUND")
        if (
            head.version != command.expected_task_version
            or proposal.task_version != command.expected_task_version
            or run.revision != command.expected_run_revision
            or proposal.run_revision != command.expected_run_revision
            or head.current_run_id != run.run_id
            or head.review_state != "pending"
            or head.latest_review_decision_id != proposal.review_decision_id
        ):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        evidence = list(self.db.scalars(
            select(WorkArtifactEvidence).where(
                WorkArtifactEvidence.space_id == actor.space_id,
                WorkArtifactEvidence.run_id == run.run_id,
            )
        ))
        current_ids = tuple(sorted(
            (item.artifact_evidence_id for item in evidence), key=lambda value: value.encode("utf-8")
        ))
        if (
            json.loads(proposal.artifact_evidence_ids_json) != list(current_ids)
            or self._artifact_set_digest(evidence) != proposal.artifact_set_digest
        ):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        self._require_review_snapshot(head, run, proposal, evidence)
        successor = self.request_run_changes(
            actor,
            RequestWorkRunChangesCommand(
                mutation_id="review_successor_" + hashlib.sha256(
                    command.mutation_id.encode("utf-8")
                ).hexdigest(),
                run_id=run.run_id, expected_run_version=run.version,
                reason=command.reason[:120],
            ),
        )
        successor_row = self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id,
                WorkRun.run_id == successor.run_id,
            )
        )
        assert successor_row is not None
        successor_row.based_on_task_version = command.expected_task_version + 1
        changed = self.db.execute(
            update(WorkTaskHead)
            .where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == head.task_head_id,
                WorkTaskHead.version == command.expected_task_version,
                WorkTaskHead.current_run_id == successor.run_id,
            )
            .values(
                version=WorkTaskHead.version + 1,
                review_state="changes_requested",
                execution_state="not_started",
                attention_state="review_required", updated_at=utcnow(),
            )
        )
        if changed.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == proposal.task_head_id,
            ).execution_options(populate_existing=True)
        )
        assert head is not None
        decision = WorkReviewDecision(
            review_decision_id=new_id("wrd"), space_id=actor.space_id,
            task_head_id=head.task_head_id, run_id=run.run_id,
            proposal_id=proposal.review_decision_id,
            predecessor_review_decision_id=proposal.review_decision_id,
            decision="request_changes", task_version=head.version,
            run_revision=run.revision,
            task_revision_id=proposal.task_revision_id,
            task_revision_digest=proposal.task_revision_digest,
            criterion_snapshot_digest=proposal.criterion_snapshot_digest,
            artifact_evidence_ids_json=proposal.artifact_evidence_ids_json,
            artifact_set_digest=proposal.artifact_set_digest,
            note_markdown=command.reason,
            reviewer_actor_class=actor.actor_class,
            reviewer_actor_id=actor.actor_id,
        )
        self.db.add(decision)
        self.db.flush()
        head.latest_review_decision_id = decision.review_decision_id
        self._project_review_to_legacy(head, run.task_id)
        result = WorkReviewResult(
            decision.review_decision_id, head.version, "changes_requested",
            proposal.artifact_set_digest, successor.run_id,
        )
        self._store_receipt(
            actor=actor, mutation_id=command.mutation_id,
            operation="request_review_changes", request_sha256=request_sha256,
            result=result, target_type="review_decision",
        )
        write_event(
            self.db, space_id=actor.space_id, actor_type=actor.actor_class,
            actor_id=actor.actor_id, source_type="work_review_decision",
            source_id=decision.review_decision_id,
            event_type="work_graph.review.changes_requested",
            payload={"proposal_id": proposal.review_decision_id,
                     "successor_run_id": successor.run_id},
        )
        return result

    def evidence_content(
        self, actor: WorkGraphActor, task_head_id: str, artifact_evidence_id: str,
    ) -> dict[str, object]:
        evidence = self.db.scalar(select(WorkArtifactEvidence).where(
            WorkArtifactEvidence.space_id == actor.space_id,
            WorkArtifactEvidence.task_head_id == task_head_id,
            WorkArtifactEvidence.artifact_evidence_id == artifact_evidence_id,
        ))
        if evidence is None:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_NOT_FOUND")
        if evidence.mime_type.split(";", 1)[0].strip().lower() not in _EVIDENCE_PREVIEW_MIME_TYPES:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_PREVIEW_UNSUPPORTED")
        artifact = self._require_evidence_content(evidence)
        return {
            "schema": "work-graph.evidence-content.v2",
            "task_head_id": evidence.task_head_id,
            "run_id": evidence.run_id,
            "artifact_evidence_id": evidence.artifact_evidence_id,
            "artifact_id": evidence.artifact_id,
            "content_kind": evidence.content_kind,
            "mime_type": evidence.mime_type,
            "byte_size": evidence.byte_size,
            "sha256": evidence.sha256,
            "content_markdown": artifact.content_markdown,
        }

    def _require_evidence_content(
        self, evidence: WorkArtifactEvidence,
    ) -> AgentArtifact:
        # Never dereference artifact.path. The captured bytes and full task/run
        # identity are authoritative even when an old artifact row is modified.
        if evidence.byte_size > _MAX_EVIDENCE_CONTENT_BYTES:
            raise WorkGraphServiceError("WORK_GRAPH_LIMIT_EXCEEDED")
        artifact = self.db.scalar(
            select(AgentArtifact)
            .options(defer(AgentArtifact.content_markdown))
            .join(WorkTaskHead, (
                (WorkTaskHead.space_id == AgentArtifact.space_id)
                & (WorkTaskHead.task_id == AgentArtifact.task_id)
            ))
            .join(WorkRun, (
                (WorkRun.space_id == WorkTaskHead.space_id)
                & (WorkRun.task_head_id == WorkTaskHead.task_head_id)
                & (WorkRun.task_id == WorkTaskHead.task_id)
            ))
            .where(
                AgentArtifact.space_id == evidence.space_id,
                AgentArtifact.artifact_id == evidence.artifact_id,
                WorkTaskHead.task_head_id == evidence.task_head_id,
                WorkRun.run_id == evidence.run_id,
                WorkRun.criterion_snapshot_digest == evidence.criterion_snapshot_digest,
            )
        )
        if artifact is not None:
            stored_length = self.db.scalar(select(func.length(AgentArtifact.content_markdown)).where(
                AgentArtifact.id == artifact.id,
                AgentArtifact.space_id == evidence.space_id,
            ))
            if stored_length is not None and stored_length > _MAX_EVIDENCE_CONTENT_BYTES:
                raise WorkGraphServiceError("WORK_GRAPH_LIMIT_EXCEEDED")
        if (
            artifact is None or evidence.source_kind != "inline"
            or not evidence.hash_verified_at_creation
            or not isinstance(artifact.content_markdown, str)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_CONTENT_STALE")
        if (
            len(artifact.content_markdown) > _MAX_EVIDENCE_CONTENT_BYTES
        ):
            raise WorkGraphServiceError("WORK_GRAPH_LIMIT_EXCEEDED")
        try:
            content = artifact.content_markdown.encode("utf-8")
        except UnicodeEncodeError as error:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_CONTENT_STALE") from error
        if len(content) > _MAX_EVIDENCE_CONTENT_BYTES:
            raise WorkGraphServiceError("WORK_GRAPH_LIMIT_EXCEEDED")
        if len(content) != evidence.byte_size or hashlib.sha256(content).hexdigest() != evidence.sha256:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_CONTENT_STALE")
        return artifact

    def _require_review_snapshot(
        self, head: WorkTaskHead, run: WorkRun, proposal: WorkReviewDecision,
        evidence: list[WorkArtifactEvidence], *, accepted: bool = False,
    ) -> None:
        revision = self.db.scalar(select(WorkTaskRevision).where(
            WorkTaskRevision.space_id == proposal.space_id,
            WorkTaskRevision.task_revision_id == proposal.task_revision_id,
            WorkTaskRevision.task_head_id == head.task_head_id,
        ))
        if (
            revision is None
            or head.current_task_revision_id != proposal.task_revision_id
            or run.task_revision_id != proposal.task_revision_id
            or revision.envelope_sha256 != proposal.task_revision_digest
            or revision.criterion_digest != run.criterion_snapshot_digest
            or run.criterion_snapshot_digest != proposal.criterion_snapshot_digest
            or run.task_head_id != head.task_head_id
            or run.state != ("succeeded" if accepted else "active") or head.lifecycle_state != "active"
        ):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        try:
            for item in evidence:
                self._require_evidence_content(item)
        except WorkGraphServiceError as error:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE") from error

    def approved_merge_snapshot(self, space_id: str, task_head_id: str):
        """Revalidate the accepted revision and every reviewed artifact, including manual decisions."""
        head = self.db.scalar(select(WorkTaskHead).where(
            WorkTaskHead.space_id == space_id, WorkTaskHead.task_head_id == task_head_id,
        ))
        if not head or head.review_state != "accepted" or not head.latest_review_decision_id or not head.current_run_id:
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        decision = self.db.get(WorkReviewDecision, head.latest_review_decision_id)
        run = self.db.get(WorkRun, head.current_run_id)
        if (not decision or not run or decision.space_id != space_id or run.space_id != space_id
                or decision.task_head_id != task_head_id or decision.run_id != run.run_id
                or decision.decision != "accept" or decision.task_version != head.version
                or decision.run_revision != run.revision or decision.task_revision_digest != run.task_revision_digest):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        evidence = list(self.db.scalars(select(WorkArtifactEvidence).where(
            WorkArtifactEvidence.space_id == space_id, WorkArtifactEvidence.run_id == run.run_id,
        )))
        if (json.loads(decision.artifact_evidence_ids_json) != sorted(item.artifact_evidence_id for item in evidence)
                or self._artifact_set_digest(evidence) != decision.artifact_set_digest):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        self._require_review_snapshot(head, run, decision, evidence, accepted=True)
        self._require_verified_criteria(space_id, run, evidence)
        return run, decision, evidence

    def review_proposal_is_current(
        self, head: WorkTaskHead, run: WorkRun | None,
        proposal: WorkReviewDecision, evidence: list[WorkArtifactEvidence],
    ) -> bool:
        if (
            run is None or proposal.decision != "propose_completion"
            or head.review_state != "pending"
            or head.latest_review_decision_id != proposal.review_decision_id
            or head.current_run_id != proposal.run_id or run.run_id != proposal.run_id
            or head.version != proposal.task_version or run.revision != proposal.run_revision
        ):
            return False
        try:
            self._require_review_snapshot(head, run, proposal, evidence)
            return (
                sorted(json.loads(proposal.artifact_evidence_ids_json))
                == sorted(item.artifact_evidence_id for item in evidence)
                and self._artifact_set_digest(evidence) == proposal.artifact_set_digest
            )
        except WorkGraphServiceError:
            return False

    def artifact_summary(
        self, actor: WorkGraphActor, artifact_id: str
    ) -> WorkArtifactSummary:
        if not _is_bounded_utf8(artifact_id, 64):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ARTIFACT_EVIDENCE")
        artifact = self.db.scalar(
            select(AgentArtifact).where(
                AgentArtifact.space_id == actor.space_id,
                AgentArtifact.artifact_id == artifact_id,
            )
        )
        if artifact is None:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_NOT_FOUND")
        evidence = self.db.scalar(
            select(WorkArtifactEvidence).where(
                WorkArtifactEvidence.space_id == actor.space_id,
                WorkArtifactEvidence.artifact_id == artifact.artifact_id,
            )
        )
        if evidence is None:
            return WorkArtifactSummary(artifact.artifact_id, None, "unverified", None)
        verification = self.db.scalar(
            select(WorkArtifactVerification)
            .where(
                WorkArtifactVerification.space_id == actor.space_id,
                WorkArtifactVerification.artifact_evidence_id == evidence.artifact_evidence_id,
            )
            .order_by(WorkArtifactVerification.created_at.desc())
        )
        state = (
            verification.decision if verification is not None
            else "hash_verified" if evidence.hash_verified_at_creation else "unverified"
        )
        return WorkArtifactSummary(
            artifact.artifact_id, evidence.artifact_evidence_id, state, evidence.sha256
        )

    def start_adoption(
        self, actor: WorkGraphActor, command: StartWorkAdoptionCommand
    ) -> WorkAdoptionStartResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(replay, actor=actor, operation="start_adoption", request_sha256=request_sha256)
            return WorkAdoptionStartResult.from_receipt_response(json.loads(replay.response_json))
        self.db.flush()
        sources = list(
            self.db.scalars(
                select(AgentTask).where(
                    AgentTask.space_id == actor.space_id,
                    AgentTask.task_id.in_(command.source_task_ids),
                )
            )
        )
        if {source.task_id for source in sources} != set(command.source_task_ids):
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_ADOPTION_SELECTION")
        source_snapshots = {
            source.task_id: self._source_sha256(source)
            for source in sources
        }
        project = self._imported_project(actor)
        selection_json = json.dumps(
            {"schema": "work-graph.adoption-selection.v1", "task_ids": list(command.source_task_ids), "source_snapshots": source_snapshots},
            separators=(",", ":"), sort_keys=True,
        )
        run = WorkAdoptionRun(
            adoption_run_id=new_id("war"), space_id=actor.space_id, project_id=project.project_id,
            selection_schema_version=1, selection_json=selection_json,
            selection_sha256=canonical_sha256(json.loads(selection_json)),
            classifier_name="legacy-task-v1", classifier_version=1,
            classifier_sha256=canonical_sha256({"name": "legacy-task-v1", "version": 1}),
            state="pending", selected_count=len(command.source_task_ids),
        )
        self.db.add(run)
        self.db.flush()
        result = WorkAdoptionStartResult(run.adoption_run_id, project.project_id, run.selected_count)
        self._store_receipt(actor=actor, mutation_id=command.mutation_id, operation="start_adoption", request_sha256=request_sha256, result=result, target_type="adoption_run")
        write_event(self.db, space_id=actor.space_id, actor_type=actor.actor_class, actor_id=actor.actor_id, source_type="work_adoption_run", source_id=run.adoption_run_id, event_type="work_graph.adoption.started", payload={"adoption_run_id": run.adoption_run_id, "selected_count": run.selected_count})
        return result

    def _acquire_graph_revision(
        self,
        actor: WorkGraphActor,
        *,
        project_id: str,
        expected_graph_version: int,
    ) -> WorkProject:
        changed = self.db.execute(
            update(WorkProject)
            .where(
                WorkProject.space_id == actor.space_id,
                WorkProject.project_id == project_id,
                WorkProject.graph_version == expected_graph_version,
                WorkProject.archived_at.is_(None),
            )
            .values(
                graph_version=WorkProject.graph_version + 1,
                updated_at=utcnow(),
            )
        )
        if changed.rowcount != 1:
            project = self.db.scalar(
                select(WorkProject).where(
                    WorkProject.space_id == actor.space_id,
                    WorkProject.project_id == project_id,
                )
            )
            if project is not None and project.archived_at is not None:
                raise WorkGraphServiceError("WORK_GRAPH_PROJECT_ARCHIVED")
            raise WorkGraphServiceError("WORK_GRAPH_VERSION_CONFLICT")
        project = self.db.scalar(
            select(WorkProject)
            .where(
                WorkProject.space_id == actor.space_id,
                WorkProject.project_id == project_id,
            )
            .execution_options(populate_existing=True)
        )
        assert project is not None
        return project

    def _acquire_draft_run(
        self,
        actor: WorkGraphActor,
        run_id: str,
        expected_version: int,
        *,
        topology_change: bool,
    ) -> WorkRun:
        values: dict[str, object] = {
            "version": WorkRun.version + 1,
            "updated_at": utcnow(),
        }
        if topology_change:
            values["topology_revision"] = WorkRun.topology_revision + 1
        changed = self.db.execute(
            update(WorkRun)
            .where(
                WorkRun.space_id == actor.space_id,
                WorkRun.run_id == run_id,
                WorkRun.version == expected_version,
                WorkRun.state == "draft",
            )
            .values(**values)
        )
        if changed.rowcount != 1:
            run = self.db.scalar(
                select(WorkRun).where(
                    WorkRun.space_id == actor.space_id, WorkRun.run_id == run_id
                )
            )
            if run is not None and run.state != "draft":
                raise WorkGraphServiceError("WORK_GRAPH_RUN_FROZEN")
            raise WorkGraphServiceError("WORK_GRAPH_RUN_VERSION_CONFLICT")
        run = self.db.scalar(
            select(WorkRun)
            .where(WorkRun.space_id == actor.space_id, WorkRun.run_id == run_id)
            .execution_options(populate_existing=True)
        )
        assert run is not None
        self._require_mutable_project(actor, run.project_id)
        return run

    def _require_mutable_project(
        self, actor: WorkGraphActor, project_id: str
    ) -> WorkProject:
        project = self.db.scalar(
            select(WorkProject).where(
                WorkProject.space_id == actor.space_id,
                WorkProject.project_id == project_id,
            )
        )
        if project is None:
            raise WorkGraphServiceError("WORK_GRAPH_PROJECT_NOT_FOUND")
        if project.archived_at is not None:
            raise WorkGraphServiceError("WORK_GRAPH_PROJECT_ARCHIVED")
        return project

    def _execution_context(
        self,
        actor: WorkGraphActor,
        *,
        run_id: str,
        step_id: str,
        execution_link_id: str,
        runtime_id: str | None,
        runtime_generation: int | None,
    ) -> tuple[WorkTaskHead, WorkRun, WorkStep, WorkExecutionLink]:
        link = self.db.scalar(
            select(WorkExecutionLink).where(
                WorkExecutionLink.space_id == actor.space_id,
                WorkExecutionLink.execution_link_id == execution_link_id,
                WorkExecutionLink.run_id == run_id,
                WorkExecutionLink.step_id == step_id,
            )
        )
        if link is None:
            raise WorkGraphServiceError("WORK_GRAPH_EXECUTION_LINK_NOT_FOUND")
        if link.runtime_id != runtime_id or link.runtime_generation != runtime_generation:
            raise WorkGraphServiceError("WORK_GRAPH_PRODUCER_FENCED")
        latest_attempt = self.db.scalar(
            select(func.max(WorkExecutionLink.attempt_number)).where(
                WorkExecutionLink.space_id == actor.space_id,
                WorkExecutionLink.step_id == step_id,
            )
        )
        if latest_attempt != link.attempt_number:
            raise WorkGraphServiceError("WORK_GRAPH_ATTEMPT_STALE")
        run = self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id, WorkRun.run_id == run_id,
            )
        )
        step = self.db.scalar(
            select(WorkStep).where(
                WorkStep.space_id == actor.space_id, WorkStep.run_id == run_id,
                WorkStep.step_id == step_id,
            )
        )
        if run is None or step is None:
            raise WorkGraphServiceError("WORK_GRAPH_STEP_NOT_FOUND")
        if run.state != "active":
            raise WorkGraphServiceError("WORK_GRAPH_RUN_NOT_ACTIVE")
        head = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == run.task_head_id,
                WorkTaskHead.current_run_id == run.run_id,
            )
        )
        if head is None:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_NOT_FOUND")
        job = self.db.scalar(
            select(Job).where(
                Job.space_id == actor.space_id, Job.job_id == link.job_id,
            )
        ) if link.job_id is not None else None
        self._verify_runtime_identity(
            actor.space_id, runtime_id, runtime_generation,
            job.worker_id if job is not None else None,
            actor_worker_id=actor.actor_id if actor.actor_class == "worker" else None,
        )
        return head, run, step, link

    def _require_verified_criteria(
        self,
        space_id: str,
        run: WorkRun,
        evidence: list[WorkArtifactEvidence],
    ) -> None:
        revision = self.db.scalar(
            select(WorkTaskRevision).where(
                WorkTaskRevision.space_id == space_id,
                WorkTaskRevision.task_revision_id == run.task_revision_id,
            )
        )
        if revision is None:
            raise WorkGraphServiceError("WORK_GRAPH_TASK_NOT_FOUND")
        automatic = _required_checks(revision, run.criterion_snapshot_digest)
        criteria = json.loads(revision.acceptance_criteria_json)
        required_keys = {
            criterion.get("key") for criterion in criteria if isinstance(criterion, dict)
        }
        verified_keys: set[str] = set()
        latest_verifications = self._latest_artifact_verifications(evidence)
        for item in evidence:
            self._require_evidence_content(item)
            if (
                not item.hash_verified_at_creation
                or item.criterion_snapshot_digest != run.criterion_snapshot_digest
            ):
                continue
            for criterion_key in json.loads(item.criterion_keys_json):
                latest = latest_verifications.get(
                    (item.artifact_evidence_id, criterion_key)
                )
                if (
                    latest is not None
                    and latest.artifact_sha256 == item.sha256
                    and latest.criterion_snapshot_digest
                    == run.criterion_snapshot_digest
                    and latest.decision == "criterion_verified"
                ):
                    if criterion_key in automatic:
                        link = self.db.get(WorkExecutionLink, item.execution_link_id) if item.execution_link_id else None
                        job = self.db.scalar(select(Job).where(Job.job_id == link.job_id)) if link and link.job_id else None
                        if (not job or job.kind != "workspace_verify" or job.status != "succeeded"
                                or job.space_id != space_id or link.run_id != run.run_id
                                or latest.verifier_actor_class != "server" or latest.verifier_actor_id != job.job_id
                                or item.content_kind != "verification"
                                or link.attempt_number != self.db.scalar(select(func.max(WorkExecutionLink.attempt_number)).where(
                                    WorkExecutionLink.space_id == space_id, WorkExecutionLink.step_id == link.step_id,
                                ))):
                            continue
                    verified_keys.add(criterion_key)
        if not required_keys.issubset(verified_keys):
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_UNVERIFIED")

    def _artifact_set_digest(self, evidence: list[WorkArtifactEvidence]) -> str:
        material: list[dict[str, object]] = []
        latest_verifications = self._latest_artifact_verifications(evidence)
        for item in sorted(
            evidence, key=lambda value: value.artifact_evidence_id.encode("utf-8")
        ):
            decisions: list[dict[str, object]] = []
            for criterion_key in json.loads(item.criterion_keys_json):
                latest = latest_verifications.get(
                    (item.artifact_evidence_id, criterion_key)
                )
                if latest is not None:
                    decisions.append({
                        "artifact_verification_id": latest.artifact_verification_id,
                        "criterion_key": criterion_key,
                        "sequence": latest.sequence,
                        "decision": latest.decision,
                    })
            material.append({
                "artifact_evidence_id": item.artifact_evidence_id,
                "sha256": item.sha256,
                "effective_verifications": decisions,
            })
        return canonical_sha256(material)

    def _latest_artifact_verifications(
        self, evidence: list[WorkArtifactEvidence]
    ) -> dict[tuple[str, str], WorkArtifactVerification]:
        if not evidence:
            return {}
        space_ids = {item.space_id for item in evidence}
        if len(space_ids) != 1:
            raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_MISMATCH")
        evidence_ids = [item.artifact_evidence_id for item in evidence]
        latest: dict[tuple[str, str], WorkArtifactVerification] = {}
        for verification in self.db.scalars(
            select(WorkArtifactVerification)
            .where(
                WorkArtifactVerification.space_id == evidence[0].space_id,
                WorkArtifactVerification.artifact_evidence_id.in_(evidence_ids),
            )
            .order_by(
                WorkArtifactVerification.sequence.asc(),
                WorkArtifactVerification.created_at.asc(),
                WorkArtifactVerification.artifact_verification_id.asc(),
            )
        ):
            latest[
                (verification.artifact_evidence_id, verification.criterion_key)
            ] = verification
        return latest

    def _project_review_to_legacy(self, head: WorkTaskHead, task_id: str) -> None:
        legacy = self.db.scalar(
            select(AgentTask).where(
                AgentTask.space_id == head.space_id, AgentTask.task_id == task_id,
            )
        )
        if legacy is None:
            return
        legacy.status = project_legacy_task_status(
            head.lifecycle_state, head.execution_state,
            head.review_state, head.attention_state,
        )
        legacy.updated_at = head.updated_at

    def _verify_runtime_identity(
        self,
        space_id: str,
        runtime_id: str | None,
        runtime_generation: int | None,
        job_worker_id: str | None,
        *,
        actor_worker_id: str | None = None,
    ) -> None:
        if runtime_id is None:
            if actor_worker_id is not None and job_worker_id != actor_worker_id:
                raise WorkGraphServiceError("WORK_GRAPH_RUNTIME_WORKER_MISMATCH")
            return
        runtime = self.db.scalar(
            select(RuntimeInstance).where(
                RuntimeInstance.space_id == space_id,
                RuntimeInstance.runtime_id == runtime_id,
            )
        )
        if runtime is None:
            raise WorkGraphServiceError("WORK_GRAPH_RUNTIME_NOT_FOUND")
        if runtime.generation != runtime_generation or runtime.lifecycle_state != "active":
            raise WorkGraphServiceError("WORK_GRAPH_RUNTIME_GENERATION_STALE")
        if (
            (job_worker_id is not None and runtime.owner_worker_id != job_worker_id)
            or (actor_worker_id is not None and runtime.owner_worker_id != actor_worker_id)
        ):
            raise WorkGraphServiceError("WORK_GRAPH_RUNTIME_WORKER_MISMATCH")

    def _acquire_projection_head(
        self, space_id: str, run: WorkRun
    ) -> WorkTaskHead:
        for _ in range(3):
            head = self.db.scalar(
                select(WorkTaskHead)
                .where(
                    WorkTaskHead.space_id == space_id,
                    WorkTaskHead.task_head_id == run.task_head_id,
                )
                .execution_options(populate_existing=True)
            )
            if head is None:
                raise WorkGraphServiceError("WORK_GRAPH_TASK_NOT_FOUND")
            if head.current_run_id != run.run_id:
                raise WorkGraphServiceError("WORK_GRAPH_RUN_STALE")
            changed = self.db.execute(
                update(WorkTaskHead)
                .where(
                    WorkTaskHead.space_id == space_id,
                    WorkTaskHead.task_head_id == head.task_head_id,
                    WorkTaskHead.projection_revision == head.projection_revision,
                    WorkTaskHead.current_run_id == run.run_id,
                )
                .values(
                    projection_revision=WorkTaskHead.projection_revision + 1,
                    updated_at=utcnow(),
                )
            )
            if changed.rowcount == 1:
                refreshed = self.db.scalar(
                    select(WorkTaskHead)
                    .where(
                        WorkTaskHead.space_id == space_id,
                        WorkTaskHead.task_head_id == head.task_head_id,
                    )
                    .execution_options(populate_existing=True)
                )
                assert refreshed is not None
                return refreshed
            self.db.expire_all()
        raise WorkGraphServiceError("WORK_GRAPH_PROJECTION_CONFLICT")

    def _validate_dependency_dag(
        self, dependencies: list[WorkStepDependency]
    ) -> None:
        accepted: list[tuple[str, str]] = []
        for dependency in dependencies:
            candidate = (
                dependency.prerequisite_step_id,
                dependency.dependent_step_id,
            )
            try:
                validate_directed_edge(
                    accepted,
                    candidate,
                    self.limits.max_steps_per_run,
                )
            except WorkGraphContractError as exc:
                raise WorkGraphServiceError("WORK_GRAPH_DEPENDENCY_CYCLE") from exc
            accepted.append(candidate)

    @staticmethod
    def _run_result(
        run: WorkRun,
        *,
        step_id: str | None = None,
        dependency_id: str | None = None,
    ) -> WorkRunResult:
        return WorkRunResult(
            run_id=run.run_id,
            version=run.version,
            topology_revision=run.topology_revision,
            state=run.state,
            revision=run.revision,
            predecessor_run_id=run.predecessor_run_id,
            step_id=step_id,
            dependency_id=dependency_id,
        )

    def adopt_next_batch(
        self, actor: WorkGraphActor, command: AdoptWorkAdoptionBatchCommand
    ) -> WorkAdoptionBatchResult:
        request_sha256 = self._request_sha256(command.to_canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(replay, actor=actor, operation="adopt_next_batch", request_sha256=request_sha256)
            return WorkAdoptionBatchResult.from_receipt_response(json.loads(replay.response_json))
        acquired = self.db.execute(
            update(WorkAdoptionRun)
            .where(
                WorkAdoptionRun.space_id == actor.space_id,
                WorkAdoptionRun.adoption_run_id == command.adoption_run_id,
                WorkAdoptionRun.version == command.expected_version,
                WorkAdoptionRun.state.in_(("pending", "running")),
            )
            .values(version=WorkAdoptionRun.version + 1, updated_at=utcnow())
        )
        if acquired.rowcount != 1:
            raise WorkGraphServiceError("WORK_GRAPH_VERSION_CONFLICT")
        run = self.db.scalar(
            select(WorkAdoptionRun)
            .where(
                WorkAdoptionRun.space_id == actor.space_id,
                WorkAdoptionRun.adoption_run_id == command.adoption_run_id,
            )
            .execution_options(populate_existing=True)
        )
        assert run is not None
        selection_document = json.loads(run.selection_json)
        if not isinstance(selection_document, dict) or selection_document.get("schema") != "work-graph.adoption-selection.v1":
            raise WorkGraphServiceError("WORK_GRAPH_ADOPTION_INVALID")
        selection = selection_document.get("task_ids")
        source_snapshots = selection_document.get("source_snapshots")
        if (
            not isinstance(selection, list)
            or any(not isinstance(value, str) for value in selection)
            or not isinstance(source_snapshots, dict)
            or set(source_snapshots) != set(selection)
            or any(not isinstance(value, str) or len(value) != 64 for value in source_snapshots.values())
        ):
            raise WorkGraphServiceError("WORK_GRAPH_ADOPTION_INVALID")
        start = 0 if run.cursor_after_task_id is None else selection.index(run.cursor_after_task_id) + 1
        for task_id in selection[start : start + command.batch_size]:
            source = self.db.scalar(select(AgentTask).where(AgentTask.space_id == actor.space_id, AgentTask.task_id == task_id))
            if source is None:
                self._record_quarantine(run, task_id, "source_missing")
                continue
            source_sha = self._source_sha256(source)
            if source_sha != source_snapshots[task_id]:
                self._record_quarantine(run, task_id, "source_changed", source=source, source_sha=source_sha)
                continue
            if source.status not in _LEGACY_STATUS_DIMENSIONS:
                self._record_quarantine(run, task_id, "legacy_status_unknown", source=source, source_sha=source_sha)
                continue
            self._adopt_source(run, source, source_sha, actor)
        if start + command.batch_size >= len(selection):
            run.state = "completed"
            run.completed_at = utcnow()
        elif run.state == "pending":
            run.state = "running"
        self.db.flush()
        result = WorkAdoptionBatchResult(
            adoption_run_id=run.adoption_run_id,
            run_version=run.version,
            processed_count=run.processed_count,
            adopted_count=run.adopted_count,
            no_op_count=run.no_op_count,
            quarantined_count=run.quarantined_count,
            state=run.state,
        )
        self._store_receipt(
            actor=actor,
            mutation_id=command.mutation_id,
            operation="adopt_next_batch",
            request_sha256=request_sha256,
            result=result,
            target_type="adoption_run",
        )
        write_event(
            self.db,
            space_id=actor.space_id,
            actor_type=actor.actor_class,
            actor_id=actor.actor_id,
            source_type="work_adoption_run",
            source_id=run.adoption_run_id,
            event_type="work_graph.adoption.batch_completed",
            payload={"adoption_run_id": run.adoption_run_id, "run_version": run.version},
        )
        return result

    @staticmethod
    def _imported_project_id(space_id: str) -> str:
        return "wprimp_" + hashlib.sha256(f"work-graph-import-v1:{space_id}".encode("utf-8")).hexdigest()[:48]

    def _imported_project(self, actor: WorkGraphActor) -> WorkProject:
        project_id = self._imported_project_id(actor.space_id)
        project = self.db.scalar(select(WorkProject).where(WorkProject.space_id == actor.space_id, WorkProject.project_id == project_id))
        if project is None:
            project = WorkProject(project_id=project_id, space_id=actor.space_id, name="Imported Workbench", description_markdown="", version=1, graph_version=1, created_by=actor.actor_id)
            self.db.add(project)
            self.db.flush()
        if project.archived_at is not None:
            raise WorkGraphServiceError("WORK_GRAPH_PROJECT_ARCHIVED")
        return project

    def _adopt_source(self, run: WorkAdoptionRun, source: AgentTask, source_sha: str, actor: WorkGraphActor) -> None:
        criteria = [] if not source.success_criteria_markdown else [{"key": "legacy-success-criteria", "text": source.success_criteria_markdown, "verification_contract": "manual_review"}]
        criteria_json = json.dumps(criteria, separators=(",", ":"), ensure_ascii=False)
        lifecycle, execution, review, attention = _legacy_dimensions(source)
        existing = self.db.scalar(
            select(WorkTaskHead).where(
                WorkTaskHead.space_id == run.space_id,
                WorkTaskHead.task_id == source.task_id,
            )
        )
        if existing is not None:
            revision = self.db.scalar(
                select(WorkTaskRevision).where(
                    WorkTaskRevision.space_id == run.space_id,
                    WorkTaskRevision.task_revision_id == existing.current_task_revision_id,
                )
            )
            if self._matches_adopted_source(
                existing,
                revision,
                source,
                criteria,
                lifecycle,
                execution,
                review,
                attention,
            ):
                self._record_no_op(run, source, source_sha, existing.task_head_id)
                return
            self._record_quarantine(
                run,
                source.task_id,
                "existing_head_changed",
                source=source,
                source_sha=source_sha,
            )
            return
        task_head_id, revision_id = new_id("wth"), new_id("wtr")
        head = WorkTaskHead(task_head_id=task_head_id, space_id=run.space_id, project_id=run.project_id, task_id=source.task_id, lifecycle_state=lifecycle, execution_state=execution, review_state=review, attention_state=attention, current_task_revision_id=revision_id, compat_source_updated_at=source.updated_at)
        revision = WorkTaskRevision(task_revision_id=revision_id, space_id=run.space_id, task_head_id=task_head_id, project_id=run.project_id, task_id=source.task_id, revision_number=1, canonical_title=source.title, canonical_brief_markdown=source.brief_markdown, acceptance_criteria_json=criteria_json, criterion_schema_version=1, criterion_digest=canonical_sha256(criteria), envelope_sha256=canonical_sha256({"title": source.title, "brief": source.brief_markdown, "criteria": criteria}), source_classification="adopted", created_by_actor_class=actor.actor_class, created_by_actor_id=actor.actor_id)
        self.db.add_all((head, revision))
        # The model deliberately has no ORM relationship for its tenant-scoped
        # composite keys, so establish the referenced head before its item.
        self.db.flush()
        self.db.add(WorkAdoptionItem(space_id=run.space_id, adoption_run_id=run.adoption_run_id, source_task_id=source.task_id, source_updated_at=source.updated_at, source_sha256=source_sha, adoption_revision=1, task_head_id=task_head_id, outcome="adopted", classification_code="legacy_v1"))
        run.cursor_after_task_id, run.processed_count, run.adopted_count = source.task_id, run.processed_count + 1, run.adopted_count + 1

    @staticmethod
    def _matches_adopted_source(
        head: WorkTaskHead,
        revision: WorkTaskRevision | None,
        source: AgentTask,
        criteria: list[dict[str, str]],
        lifecycle: str,
        execution: str,
        review: str,
        attention: str,
    ) -> bool:
        return (
            revision is not None
            and head.compat_source_updated_at == source.updated_at
            and (head.lifecycle_state, head.execution_state, head.review_state, head.attention_state)
            == (lifecycle, execution, review, attention)
            and revision.canonical_title == source.title
            and revision.canonical_brief_markdown == source.brief_markdown
            and revision.criterion_digest == canonical_sha256(criteria)
            and revision.envelope_sha256
            == canonical_sha256({"title": source.title, "brief": source.brief_markdown, "criteria": criteria})
        )

    def _record_no_op(
        self,
        run: WorkAdoptionRun,
        source: AgentTask,
        source_sha: str,
        task_head_id: str,
    ) -> None:
        self.db.add(
            WorkAdoptionItem(
                space_id=run.space_id,
                adoption_run_id=run.adoption_run_id,
                source_task_id=source.task_id,
                source_updated_at=source.updated_at,
                source_sha256=source_sha,
                adoption_revision=1,
                task_head_id=task_head_id,
                outcome="no_op",
                classification_code="source_already_adopted",
            )
        )
        run.cursor_after_task_id, run.processed_count, run.no_op_count = (
            source.task_id,
            run.processed_count + 1,
            run.no_op_count + 1,
        )

    def _record_quarantine(self, run: WorkAdoptionRun, task_id: str, code: str, *, source: AgentTask | None = None, source_sha: str | None = None) -> None:
        now = utcnow()
        self.db.add(WorkAdoptionItem(space_id=run.space_id, adoption_run_id=run.adoption_run_id, source_task_id=task_id, source_updated_at=source.updated_at if source else now, source_sha256=source_sha or canonical_sha256({"task_id": task_id, "missing": True}), adoption_revision=1, outcome="quarantined", classification_code=code))
        run.cursor_after_task_id, run.processed_count, run.quarantined_count = task_id, run.processed_count + 1, run.quarantined_count + 1

    @staticmethod
    def _source_sha256(source: AgentTask) -> str:
        return canonical_sha256({"task_id": source.task_id, "title": source.title, "brief_markdown": source.brief_markdown, "success_criteria_markdown": source.success_criteria_markdown, "status": source.status, "archived_at": source.archived_at.isoformat() if source.archived_at else None, "updated_at": source.updated_at.isoformat()})

    def _load_receipt(self, actor: WorkGraphActor, mutation_id: str) -> WorkMutationReceipt | None:
        return self.db.scalar(
            select(WorkMutationReceipt).where(
                WorkMutationReceipt.space_id == actor.space_id,
                WorkMutationReceipt.mutation_id == mutation_id,
            )
        )

    @staticmethod
    def _request_sha256(request: dict[str, object]) -> str:
        try:
            return canonical_sha256(request)
        except WorkGraphContractError as exc:
            raise WorkGraphServiceError("WORK_GRAPH_INVALID_COMMAND") from exc

    @staticmethod
    def _require_exact_replay(
        receipt: WorkMutationReceipt,
        *,
        actor: WorkGraphActor,
        operation: str,
        request_sha256: str,
    ) -> None:
        if (
            receipt.actor_class != actor.actor_class
            or receipt.actor_id != actor.actor_id
            or receipt.operation != operation
            or receipt.request_sha256 != request_sha256
        ):
            raise WorkGraphServiceError("WORK_GRAPH_MUTATION_ID_REUSED")

    def _store_receipt(
        self,
        *,
        actor: WorkGraphActor,
        mutation_id: str,
        operation: str,
        request_sha256: str,
        result: (
            WorkProjectResult | WorkAdoptionStartResult | WorkAdoptionBatchResult
            | WorkTaskRelationResult | WorkRunResult | WorkExecutionResult
            | WorkCheckpointResult | WorkHandoffResult | WorkHandoffReceiptResult
            | WorkArtifactEvidenceResult | WorkArtifactVerificationResult
            | WorkReviewResult | WorkTaskCreateResult
        ),
        target_type: str,
    ) -> None:
        response_json = json.dumps(
            result.to_receipt_response(), separators=(",", ":"), sort_keys=True
        )
        response_bytes = len(response_json.encode("utf-8"))
        if response_bytes > self.limits.max_receipt_response_bytes:
            raise WorkGraphServiceError("WORK_GRAPH_RECEIPT_TOO_LARGE")
        self.db.add(
            WorkMutationReceipt(
                receipt_id=new_id("wmr"),
                space_id=actor.space_id,
                mutation_id=mutation_id,
                actor_class=actor.actor_class,
                actor_id=actor.actor_id,
                operation=operation,
                request_sha256=request_sha256,
                response_json=response_json,
                response_bytes=response_bytes,
                http_status=200,
                target_type=target_type,
                target_id=(
                    result.task_head_id
                    if isinstance(result, WorkTaskCreateResult)
                    else result.project_id
                    if isinstance(result, WorkProjectResult)
                    else result.relation_id
                    if isinstance(result, WorkTaskRelationResult)
                    else result.step_id or result.dependency_id or result.run_id
                    if isinstance(result, WorkRunResult)
                    else result.execution_link_id
                    if isinstance(result, WorkExecutionResult)
                    else result.checkpoint_id
                    if isinstance(result, WorkCheckpointResult)
                    else result.handoff_id
                    if isinstance(result, WorkHandoffResult)
                    else result.handoff_receipt_id
                    if isinstance(result, WorkHandoffReceiptResult)
                    else result.artifact_evidence_id
                    if isinstance(result, WorkArtifactEvidenceResult)
                    else result.artifact_verification_id
                    if isinstance(result, WorkArtifactVerificationResult)
                    else result.review_decision_id
                    if isinstance(result, WorkReviewResult)
                    else result.adoption_run_id
                ),
                target_version=(
                    result.version
                    if isinstance(result, (WorkProjectResult, WorkTaskCreateResult))
                    else result.graph_version
                    if isinstance(result, WorkTaskRelationResult)
                    else result.version
                    if isinstance(result, WorkRunResult)
                    else result.step_version
                    if isinstance(result, WorkExecutionResult)
                    else result.step_version
                    if isinstance(result, WorkCheckpointResult)
                    else result.task_version
                    if isinstance(result, WorkReviewResult)
                    else result.run_version
                    if isinstance(result, WorkAdoptionBatchResult)
                    else None
                ),
            )
        )
        self.db.flush()


__all__ = [
    "AcknowledgeWorkHandoffCommand",
    "AdoptWorkAdoptionBatchCommand",
    "ActivateWorkRunCommand",
    "AddWorkStepCommand",
    "AddWorkStepDependencyCommand",
    "BindExistingExecutionCommand",
    "AttachArtifactEvidenceCommand",
    "CreateWorkCheckpointCommand",
    "CreateWorkHandoffCommand",
    "CreateWorkTaskRelationCommand",
    "CreateWorkProjectCommand",
    "CreateWorkRunCommand",
    "DeleteWorkTaskRelationCommand",
    "DecideWorkReviewCommand",
    "ArchiveWorkProjectCommand",
    "RestoreWorkProjectCommand",
    "RequestWorkRunChangesCommand",
    "RequestWorkReviewChangesCommand",
    "ProposeWorkCompletionCommand",
    "StartWorkAdoptionCommand",
    "TransitionLinkedStepCommand",
    "UpdateWorkProjectCommand",
    "VerifyArtifactEvidenceCommand",
    "WorkGraphActor",
    "WorkGraphService",
    "WorkGraphServiceError",
    "WorkExecutionResult",
    "WorkArtifactEvidenceResult",
    "WorkArtifactSummary",
    "WorkArtifactVerificationResult",
    "WorkCheckpointResult",
    "WorkHandoffReceiptResult",
    "WorkHandoffResult",
    "WorkProjectResult",
    "WorkRunResult",
    "WorkReviewResult",
    "WorkTaskRelationResult",
    "WorkAdoptionStartResult",
    "WorkAdoptionBatchResult",
]
