from __future__ import annotations

import json
import hashlib
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.audit import write_event
from app.core.work_graph import (
    WorkGraphContractError,
    WorkGraphLimits,
    STEP_KINDS,
    canonical_relation,
    canonical_sha256,
    validate_directed_edge,
)
from app.models import (
    AgentTask,
    WorkAdoptionItem,
    WorkAdoptionRun,
    WorkMutationReceipt,
    WorkProject,
    WorkRun,
    WorkStep,
    WorkStepDependency,
    WorkTaskHead,
    WorkTaskRelation,
    WorkTaskRevision,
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


def _is_bounded_utf8(value: object, maximum_bytes: int, *, allow_empty: bool = False) -> bool:
    if not isinstance(value, str) or (not allow_empty and not value):
        return False
    try:
        return len(value.encode("utf-8")) <= maximum_bytes
    except UnicodeEncodeError:
        return False


def _legacy_dimensions(source: AgentTask) -> tuple[str, str, str, str]:
    dimensions = _LEGACY_STATUS_DIMENSIONS[source.status]
    if source.archived_at is not None:
        return ("archived", *dimensions[1:])
    return dimensions


class WorkGraphServiceError(ValueError):
    """A stable, non-disclosing Work Graph domain failure."""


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
        result: WorkProjectResult | WorkAdoptionStartResult | WorkAdoptionBatchResult | WorkTaskRelationResult | WorkRunResult,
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
                    result.project_id
                    if isinstance(result, WorkProjectResult)
                    else result.relation_id
                    if isinstance(result, WorkTaskRelationResult)
                    else result.step_id or result.dependency_id or result.run_id
                    if isinstance(result, WorkRunResult)
                    else result.adoption_run_id
                ),
                target_version=(
                    result.version
                    if isinstance(result, WorkProjectResult)
                    else result.graph_version
                    if isinstance(result, WorkTaskRelationResult)
                    else result.version
                    if isinstance(result, WorkRunResult)
                    else result.run_version
                    if isinstance(result, WorkAdoptionBatchResult)
                    else None
                ),
            )
        )


__all__ = [
    "AdoptWorkAdoptionBatchCommand",
    "ActivateWorkRunCommand",
    "AddWorkStepCommand",
    "AddWorkStepDependencyCommand",
    "CreateWorkTaskRelationCommand",
    "CreateWorkProjectCommand",
    "CreateWorkRunCommand",
    "DeleteWorkTaskRelationCommand",
    "ArchiveWorkProjectCommand",
    "RestoreWorkProjectCommand",
    "RequestWorkRunChangesCommand",
    "StartWorkAdoptionCommand",
    "UpdateWorkProjectCommand",
    "WorkGraphActor",
    "WorkGraphService",
    "WorkGraphServiceError",
    "WorkProjectResult",
    "WorkRunResult",
    "WorkTaskRelationResult",
    "WorkAdoptionStartResult",
    "WorkAdoptionBatchResult",
]
