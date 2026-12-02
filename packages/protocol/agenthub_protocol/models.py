from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


BACKEND_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")


JobKind = Literal[
    "session_input",
    "session_start",
    "session_fork",
    "session_btw",
    "session_discovery",
    "observer",
    "reflector",
    "memory_extract",
    "health_check",
    "provider_login",
    "provider_logout",
    "file_list",
    "file_search",
    "file_read",
    "file_write",
    "file_upload",
    "file_create",
    "file_mkdir",
    "file_rename",
]
TimelineItemType = Literal[
    "user_message",
    "assistant_message",
    "reasoning",
    "tool_call",
    "todo",
    "goal",
    "error",
    "compaction",
]


class AgentTimelineItem(BaseModel):
    seq: int | None = None
    item_type: TimelineItemType
    role: str | None = None
    text: str = ""
    tool_call_id: str | None = None
    tool_name: str | None = None
    status: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class WorkerRegistration(BaseModel):
    worker_id: str
    machine_name: str
    os: str
    reachable_backends: list[str] = Field(default_factory=list)
    workspace_roots: list[str] = Field(default_factory=list)
    capabilities: dict[str, Any] = Field(default_factory=dict)


class WorkerRuntimeSettings(BaseModel):
    max_concurrent_jobs: int = Field(default=2, ge=1, le=32)
    job_poll_interval_seconds: float = Field(default=5.0, ge=1.0, le=300.0)
    heartbeat_interval_seconds: float = Field(default=30.0, ge=1.0, le=300.0)


class SessionSnapshot(BaseModel):
    session_id: str
    backend: str = Field(min_length=1, max_length=64)
    worker_id: str = ""
    workspace_root: str
    project_name: str
    namespace: str = "default"
    mode: str = "handoff_required"
    runtime_session_ref: str
    status: str = "ready"
    session_role: Literal["primary", "subagent"] = "primary"
    parent_session_id: str | None = Field(default=None, max_length=180)
    subagent_role: str | None = Field(default=None, max_length=64)
    title: str = ""
    display_title: str = ""
    custom_title: str | None = None
    heuristic_title: str = ""
    llm_title: str | None = None
    activity_summary: str = ""
    last_message: str = ""
    last_activity_at: datetime | None = None
    last_role: str = ""
    controls: dict[str, Any] = Field(default_factory=dict)
    runtime_metadata: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    timeline: list[AgentTimelineItem] = Field(default_factory=list)

    @field_validator("backend", mode="before")
    @classmethod
    def _validate_backend_slug(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("backend must be a string")
        normalized = value.strip().lower()
        if not BACKEND_SLUG_RE.fullmatch(normalized):
            raise ValueError(f"Invalid backend identifier: {value!r}")
        return normalized

    def model_post_init(self, __context: Any) -> None:
        if self.parent_session_id is not None and self.parent_session_id == self.session_id:
            raise ValueError("parent_session_id cannot equal session_id")
        if self.timeline:
            self.runtime_metadata["timeline"] = [item.model_dump(mode="json") for item in self.timeline]


class RuntimeProjectionField(BaseModel):
    state: str
    event_id: str | None = None
    source: str | None = None
    observed_at: datetime | None = None
    valid_until: datetime | None = None
    request_id: str | None = None


class RuntimeCapabilityProjection(BaseModel):
    capability_key: str
    value: Any = None
    availability: Literal["known", "unavailable", "unknown"]
    event_id: str | None = None
    source: str | None = None
    observed_at: datetime | None = None
    valid_until: datetime | None = None


class RuntimeProjectionV1(BaseModel):
    protocol_version: Literal["1"] = "1"
    conversation_id: str
    runtime_id: str
    compat_session_id: str
    provider: str
    generation: int
    revision: int
    control: RuntimeProjectionField = Field(default_factory=lambda: RuntimeProjectionField(state="none"))
    execution: RuntimeProjectionField = Field(default_factory=lambda: RuntimeProjectionField(state="unknown"))
    attention_kind: RuntimeProjectionField = Field(default_factory=lambda: RuntimeProjectionField(state="none"))
    attention_ack: RuntimeProjectionField = Field(default_factory=lambda: RuntimeProjectionField(state="none"))
    connectivity: RuntimeProjectionField = Field(default_factory=lambda: RuntimeProjectionField(state="unknown"))
    health: RuntimeProjectionField = Field(default_factory=lambda: RuntimeProjectionField(state="unknown"))
    capabilities: list[RuntimeCapabilityProjection] = Field(default_factory=list)


class JobEnvelope(BaseModel):
    job_id: str
    kind: JobKind
    payload: dict[str, Any] = Field(default_factory=dict)
    target_session_id: str | None = None
    worker_id: str | None = None
    backend: str | None = None
    workspace_root: str | None = None
    namespace: str = "default"


class JobResult(BaseModel):
    job_id: str
    ok: bool
    result_text: str = ""
    error_text: str = ""


TaskStatus = Literal[
    "draft",
    "queued",
    "working",
    "blocked",
    "needs_approval",
    "ready_to_review",
    "accepted",
    "rejected",
    "archived",
    "cancelled",
    "failed",
]
ArtifactKind = Literal[
    "report",
    "diff",
    "test_result",
    "screenshot",
    "log",
    "document",
    "patch",
    "build_output",
    "review_note",
]
TaskTemplateKey = Literal["fix_bug", "implement_feature", "code_review", "release_assistant"]
TaskAuthorityPreset = Literal["read_only", "code_fix", "feature", "review_only"]


class TaskAuthorityBoundary(BaseModel):
    read_paths: list[str] = Field(default_factory=list)
    write_paths: list[str] = Field(default_factory=list)
    runtime_controls: dict[str, Any] = Field(default_factory=dict)
    enforcement: dict[str, Literal["mapped", "declared_only"]] = Field(default_factory=dict)


class TaskWorkspaceConfig(BaseModel):
    schema_version: int = 1
    task_id: str
    relative_path: str
    title: str
    brief_markdown: str
    success_criteria_markdown: str = ""
    template_key: TaskTemplateKey = "implement_feature"
    authority_preset: TaskAuthorityPreset = "feature"
    relevant_paths: list[str] = Field(default_factory=list)
    attempt_number: int = Field(default=1, ge=1)
    review_note: str = ""
    authority: TaskAuthorityBoundary


class AgentTask(BaseModel):
    task_id: str
    title: str
    brief_markdown: str
    success_criteria_markdown: str
    status: TaskStatus
    priority: int = 100
    target_worker_id: str | None = None
    backend: str | None = None
    workspace_root: str | None = None
    namespace: str = "default"
    latest_job_id: str | None = None
    latest_session_id: str | None = None
    artifact_count: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class AgentTaskExecution(BaseModel):
    execution_id: str
    task_id: str
    job_id: str | None = None
    session_id: str | None = None
    attempt_number: int = Field(default=1, ge=1)
    kind: str
    status: str
    created_at: datetime
    updated_at: datetime


WorkLifecycleState = Literal["active", "archived"]
WorkExecutionState = Literal[
    "not_started", "queued", "running", "blocked", "succeeded", "failed", "cancelled"
]
WorkReviewState = Literal[
    "not_requested", "pending", "changes_requested", "accepted", "rejected"
]
WorkAttentionState = Literal[
    "none", "blocked", "approval_required", "review_required"
]
WorkRelationKind = Literal["parent", "blocks", "related"]
WorkRunState = Literal["draft", "active", "succeeded", "failed", "cancelled", "superseded"]
WorkStepKind = Literal["plan", "research", "implement", "test", "review", "release", "custom"]


class WorkGraphVersionedRef(BaseModel):
    id: str
    version: int = Field(ge=1)


class RepositoryRefV2(BaseModel):
    repository_ref_id: str
    project_id: str
    remote_fingerprint: str = Field(min_length=64, max_length=64)
    base_commit: str = Field(min_length=40, max_length=64)
    version: int = Field(ge=1)


class WorkspaceBindingV2(BaseModel):
    workspace_binding_id: str
    project_id: str
    repository_ref_id: str
    worker_id: str
    remote_fingerprint: str = Field(min_length=64, max_length=64)
    observed_base_commit: str = Field(min_length=40, max_length=64)
    state: Literal["active", "disabled"]
    version: int = Field(ge=1)


class FileRefV2(BaseModel):
    file_ref_id: str
    project_id: str
    repository_ref_id: str
    workspace_binding_id: str
    worker_id: str
    relative_path: str
    captured_base_commit: str = Field(min_length=40, max_length=64)
    sha256: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(ge=0)
    producer_kind: Literal["worker_capture", "attempt", "transfer"]
    producer_id: str
    version: int = Field(ge=1)


class WorkspaceSnapshotV2(BaseModel):
    snapshot_id: str
    project_id: str
    repository_ref_id: str
    source_worker_id: str
    source_execution_link_id: str
    handoff_id: str
    base_commit: str = Field(min_length=40, max_length=64)
    head_commit: str = Field(min_length=40, max_length=64)
    manifest_sha256: str = Field(min_length=64, max_length=64)
    object_count: int = Field(ge=1)
    total_size_bytes: int = Field(ge=0)
    version: int = Field(ge=1)


class WorkspaceSnapshotReceiptV2(BaseModel):
    workspace_snapshot_receipt_id: str
    snapshot_id: str
    handoff_id: str
    receiver_worker_id: str
    observed_manifest_sha256: str = Field(min_length=64, max_length=64)
    receiver_base_commit: str = Field(min_length=40, max_length=64)
    decision: Literal["accepted", "rejected"]
    reason_classification: str


class WorkspaceSnapshotPullObjectV1(BaseModel):
    object_id: str
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)
    download_url: str
    expires_at: int


class WorkspaceSnapshotPullV1(BaseModel):
    schema_name: Literal["workspace-graph.workspace-snapshot-pull.v1"] = Field(
        alias="schema", serialization_alias="schema"
    )
    snapshot_id: str
    manifest_version: int = Field(ge=1)
    canonical_manifest_json: str
    manifest_sha256: str = Field(min_length=64, max_length=64)
    objects: list[WorkspaceSnapshotPullObjectV1]


class WorkProjectV2(BaseModel):
    project_id: str
    name: str
    description_markdown: str
    version: int = Field(ge=1)
    graph_version: int = Field(ge=1)
    archived: bool


class WorkTaskHeadV2(BaseModel):
    task_head_id: str
    task_id: str
    project_id: str
    version: int = Field(ge=1)
    projection_revision: int = Field(ge=0)
    lifecycle_state: WorkLifecycleState
    execution_state: WorkExecutionState
    review_state: WorkReviewState
    attention_state: WorkAttentionState
    current_run_id: str | None
    title: str


class WorkTaskDetailHeadV2(WorkTaskHeadV2):
    brief_markdown: str
    acceptance_criteria: list[dict[str, Any]] = Field(default_factory=list)
    criterion_digest: str


class WorkTaskRelationV2(BaseModel):
    relation_id: str
    kind: WorkRelationKind
    source_task_head_id: str
    target_task_head_id: str


class WorkRunV2(BaseModel):
    run_id: str
    revision: int = Field(ge=1)
    version: int = Field(ge=1)
    topology_revision: int = Field(ge=0)
    state: WorkRunState
    predecessor_run_id: str | None
    criterion_snapshot_digest: str


class WorkStepV2(BaseModel):
    step_id: str
    key: str
    kind: WorkStepKind
    title: str
    objective_markdown: str
    version: int = Field(ge=1)
    sequence_hint: int = Field(ge=0)
    execution_state: WorkExecutionState


class WorkStepLeaseV1(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: Literal["orchestration.work-step-lease.v1"] = Field(alias="schema")
    lease_id: str
    run_id: str
    step_id: str
    attempt_number: int = Field(ge=1)
    profile_id: str
    worker_id: str
    runtime_id: str
    runtime_generation: int = Field(ge=1)
    role: Literal["planner", "implementer", "verifier", "reviewer"]
    lease_epoch: int = Field(ge=1)
    acquired_step_version: int = Field(ge=1)
    resulting_step_version: int = Field(ge=1)
    handoff_id: str | None
    budget_cost_units: int = Field(default=0, ge=0)
    state: Literal["active", "released", "expired", "revoked"]
    terminal_reason: str | None
    version: int = Field(ge=1)
    issued_at: datetime
    expires_at: datetime
    job_id: str | None = None
    execution_id: str | None = None
    execution_link_id: str | None = None
    session_id: str | None = None


class WorkStepLeaseListV1(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: Literal["orchestration.work-step-lease-list.v1"] = Field(alias="schema")
    items: list[WorkStepLeaseV1] = Field(default_factory=list)


class ReassignmentCandidateV1(BaseModel):
    profile_id: str
    display_name: str
    provider: str = Field(min_length=1, max_length=64)
    eligible: bool
    score: int | None
    worker_id: str | None
    runtime_id: str | None
    runtime_generation: int | None
    session_id: str | None
    authorization_scope: Literal["space", "project", "work"] | None
    handoff_id: str | None
    handoff_sha256: str | None
    reason_codes: list[str] = Field(default_factory=list)


class ReassignmentImpactV1(BaseModel):
    cancel_source_job: bool
    preserve_work_step_identity: bool
    create_attempt_number: int = Field(ge=2)
    requires_exact_handoff_ack: bool


class WorkStepReassignmentPreviewV1(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: Literal["orchestration.reassignment-preview.v1"] = Field(alias="schema")
    source_lease_id: str
    source_lease_version: int = Field(ge=1)
    step_id: str
    step_version: int = Field(ge=1)
    next_attempt_number: int = Field(ge=2)
    role: Literal["planner", "implementer", "verifier", "reviewer"]
    required_capabilities: list[str] = Field(default_factory=list)
    selected_profile_id: str | None
    can_reassign: bool
    impact: ReassignmentImpactV1
    candidates: list[ReassignmentCandidateV1] = Field(default_factory=list)


class WorkStepReadinessV1(BaseModel):
    step_id: str
    step_version: int = Field(ge=1)
    execution_state: Literal[
        "not_started", "queued", "running", "blocked", "succeeded", "failed", "cancelled"
    ]
    status: Literal["ready", "waiting", "in_progress", "terminal", "blocked"]
    reason_codes: list[str] = Field(default_factory=list)
    blocking_step_ids: list[str] = Field(default_factory=list)


class WorkRunReadinessV1(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: Literal["orchestration.run-readiness.v1"] = Field(alias="schema")
    run_id: str
    run_version: int = Field(ge=1)
    run_state: Literal[
        "draft", "active", "succeeded", "failed", "cancelled", "superseded"
    ]
    dispatchable: bool
    reason_codes: list[str] = Field(default_factory=list)
    ready_step_ids: list[str] = Field(default_factory=list)
    steps: list[WorkStepReadinessV1] = Field(default_factory=list)


class WorkRunControlV1(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: Literal["orchestration.run-control.v1"] = Field(alias="schema")
    control_id: str
    run_id: str
    state: Literal["running", "paused", "cancelled"]
    version: int = Field(ge=1)
    max_attempts: int | None = Field(default=None, ge=1)
    max_cost_units: int | None = Field(default=None, ge=0)
    reserved_attempts: int = Field(default=0, ge=0)
    reserved_cost_units: int = Field(default=0, ge=0)
    budget_revision: int = Field(default=0, ge=0)
    last_transition_reason: str | None
    started_at: datetime
    paused_at: datetime | None
    resumed_at: datetime | None
    cancelled_at: datetime | None


class WorkRunDispatchDecisionV1(BaseModel):
    step_id: str
    step_version: int = Field(ge=1)
    role: Literal["planner", "implementer", "verifier", "reviewer"]
    state: Literal["dispatched", "unassigned"]
    selected_profile_id: str | None
    selected_worker_id: str | None
    selected_runtime_id: str | None
    selected_runtime_generation: int | None
    lease_id: str | None
    reason_codes: list[str] = Field(default_factory=list)


class WorkRunDispatchV1(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: Literal["orchestration.run-dispatch.v1"] = Field(alias="schema")
    run_id: str
    run_version: int = Field(ge=1)
    control_version: int = Field(ge=1)
    state: Literal["idle", "blocked", "partial", "dispatched"]
    ready_step_count: int = Field(ge=0)
    evaluated_step_count: int = Field(ge=0)
    dispatched_count: int = Field(ge=0)
    decisions: list[WorkRunDispatchDecisionV1] = Field(default_factory=list)


class WorkStepDependencyV2(BaseModel):
    step_dependency_id: str
    prerequisite_step_id: str
    dependent_step_id: str


class WorkCheckpointSummaryV2(BaseModel):
    checkpoint_id: str
    step_id: str
    predecessor_checkpoint_id: str | None
    summary_markdown: str
    envelope_sha256: str
    created_at: datetime


class WorkHandoffSummaryV2(BaseModel):
    handoff_id: str
    step_id: str
    requested_role: str
    envelope_sha256: str
    receipt_decision: Literal["accepted", "rejected"] | None


class WorkArtifactEvidenceV2(BaseModel):
    artifact_evidence_id: str
    artifact_id: str
    title: str
    content_kind: str
    mime_type: str
    byte_size: int = Field(ge=0)
    sha256: str
    criterion_keys: list[str] = Field(default_factory=list)
    criterion_verifications: list[dict[str, Any]] = Field(default_factory=list)
    verification_state: Literal[
        "unverified", "hash_verified", "criterion_verified", "rejected"
    ]


class WorkReviewDecisionV2(BaseModel):
    review_decision_id: str
    proposal_id: str | None
    decision: Literal["propose_completion", "request_changes", "accept", "reject"]
    task_version: int = Field(ge=1)
    run_revision: int = Field(ge=1)
    artifact_set_digest: str
    note_markdown: str
    reviewer_actor_class: str
    created_at: datetime


class WorkProjectGraphV2(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: Literal["work-graph.project-graph.v2"] = Field(alias="schema")
    project: WorkProjectV2
    graph_version: int = Field(ge=1)
    items: list[WorkTaskHeadV2] = Field(default_factory=list)
    relations: list[WorkTaskRelationV2] = Field(default_factory=list)
    next_cursor: str | None


class WorkTaskDetailV2(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: Literal["work-graph.task-detail.v2"] = Field(alias="schema")
    task: WorkTaskDetailHeadV2
    runs: list[WorkRunV2] = Field(default_factory=list)
    steps: list[WorkStepV2] = Field(default_factory=list)
    dependencies: list[WorkStepDependencyV2] = Field(default_factory=list)
    checkpoints: list[WorkCheckpointSummaryV2] = Field(default_factory=list)
    handoffs: list[WorkHandoffSummaryV2] = Field(default_factory=list)
    evidence: list[WorkArtifactEvidenceV2] = Field(default_factory=list)
    reviews: list[WorkReviewDecisionV2] = Field(default_factory=list)
