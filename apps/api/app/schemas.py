from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator


Role = Literal["owner", "admin", "operator", "viewer"]
ConnectionMode = Literal["private", "public_relay"]
JobKind = Literal[
    "session_input",
    "session_start",
    "session_fork",
    "session_btw",
    "session_fast_state_refresh",
    "session_fast_toggle",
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
TimelineRole = Literal["user", "assistant", "system", "tool"]
RuntimeStatus = Literal["started", "running", "completed", "failed"]
PermissionKind = Literal["tool", "tool_approval", "command_approval", "plan", "plan_exit", "question", "mode", "other"]
PermissionAction = Literal["allow", "deny", "answer", "edit_and_allow"]
PermissionStatus = Literal["pending", "allowed", "denied", "answered", "expired"]


class RuntimeStrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkGraphStrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepositoryRefCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    remote_url: str = Field(min_length=1, max_length=2048)
    base_commit: str = Field(min_length=40, max_length=64)


class WorkspaceBindingCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    repository_ref_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)
    workspace_root: str = Field(min_length=1, max_length=4096)
    observed_base_commit: str = Field(min_length=40, max_length=64)
    dirty: bool


class FileRefCaptureIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    repository_ref_id: str = Field(min_length=1, max_length=64)
    workspace_binding_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)
    relative_path: str = Field(min_length=1, max_length=4096)
    captured_base_commit: str = Field(min_length=40, max_length=64)
    expected_sha256: str = Field(min_length=64, max_length=64)
    observed_sha256: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(ge=0)
    producer_kind: Literal["worker_capture", "attempt", "transfer"]
    producer_id: str = Field(min_length=1, max_length=160)


class WorkspaceSnapshotObjectIn(WorkGraphStrictModel):
    object_id: str = Field(min_length=1, max_length=128)
    kind: Literal["commit_bundle", "patch_bundle", "untracked_file"]
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)
    relative_path: str | None = Field(default=None, min_length=1, max_length=4096)
    file_ref_id: str | None = Field(default=None, min_length=1, max_length=64)


class WorkspaceSnapshotTransferSpecIn(WorkGraphStrictModel):
    capture_id: str = Field(min_length=1, max_length=128)
    kind: Literal["commit_bundle", "patch_bundle", "untracked_file"]
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)
    relative_path: str | None = Field(default=None, min_length=1, max_length=4096)
    file_ref_id: str | None = Field(default=None, min_length=1, max_length=64)


class WorkspaceSnapshotTransferAllocateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    repository_ref_id: str = Field(min_length=1, max_length=64)
    source_workspace_binding_id: str = Field(min_length=1, max_length=64)
    handoff_id: str = Field(min_length=1, max_length=64)
    source_execution_link_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)
    objects: list[WorkspaceSnapshotTransferSpecIn] = Field(
        min_length=1, max_length=4096
    )


class WorkspaceSnapshotRegisterIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    repository_ref_id: str = Field(min_length=1, max_length=64)
    source_workspace_binding_id: str = Field(min_length=1, max_length=64)
    handoff_id: str = Field(min_length=1, max_length=64)
    source_execution_link_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)
    base_commit: str = Field(min_length=40, max_length=64)
    head_commit: str = Field(min_length=40, max_length=64)
    objects: list[WorkspaceSnapshotObjectIn] = Field(min_length=1, max_length=4096)


class WorkspaceSnapshotObservationIn(WorkGraphStrictModel):
    object_id: str = Field(min_length=1, max_length=128)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)
    complete: bool


class WorkspaceSnapshotAcknowledgeIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    snapshot_id: str = Field(min_length=1, max_length=64)
    handoff_id: str = Field(min_length=1, max_length=64)
    receiver_workspace_binding_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)
    observed_manifest_sha256: str = Field(min_length=64, max_length=64)
    receiver_base_commit: str = Field(min_length=40, max_length=64)
    observations: list[WorkspaceSnapshotObservationIn] = Field(
        min_length=1, max_length=4096
    )


class WorkProjectCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=240)
    description_markdown: str = Field(default="", max_length=64 * 1024)


class WorkTaskCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=240)
    brief_markdown: str = Field(min_length=1, max_length=64 * 1024)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=64)
    verification_contract: dict[str, str] | None = None


class WorkProjectUpdateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=240)
    description_markdown: str = Field(default="", max_length=64 * 1024)


class WorkVersionMutationIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)


class WorkExecutionBindIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=64)
    step_id: str = Field(min_length=1, max_length=64)
    expected_step_version: int = Field(ge=1)
    attempt_number: int = Field(ge=1)
    execution_id: str | None = Field(default=None, min_length=1, max_length=64)
    job_id: str | None = Field(default=None, min_length=1, max_length=64)
    runtime_id: str | None = Field(default=None, min_length=1, max_length=64)
    runtime_generation: int | None = Field(default=None, ge=1)
    link_reason: str = Field(min_length=1, max_length=120)


class WorkAdoptionStartIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    source_task_ids: list[str] = Field(min_length=1, max_length=1000)


class WorkAdoptionBatchIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    batch_size: int = Field(ge=1, le=1000)


class WorkStepTransitionIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    execution_id: str = Field(min_length=1, max_length=64)
    expected_step_version: int = Field(ge=1)
    state: Literal["queued", "running", "blocked", "succeeded", "failed", "cancelled"]
    runtime_id: str | None = Field(default=None, min_length=1, max_length=64)
    runtime_generation: int | None = Field(default=None, ge=1)


class WorkCheckpointCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=64)
    step_id: str = Field(min_length=1, max_length=64)
    expected_task_version: int = Field(ge=1)
    expected_run_version: int = Field(ge=1)
    expected_step_version: int = Field(ge=1)
    predecessor_checkpoint_id: str | None = Field(default=None, min_length=1, max_length=64)
    execution_link_id: str = Field(min_length=1, max_length=64)
    runtime_id: str | None = Field(default=None, min_length=1, max_length=64)
    runtime_generation: int | None = Field(default=None, ge=1)
    summary_markdown: str = Field(default="", max_length=48 * 1024)
    state: dict[str, Any]
    payload_schema: str = Field(min_length=1, max_length=120)


class WorkHandoffCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=64)
    step_id: str = Field(min_length=1, max_length=64)
    expected_task_version: int = Field(ge=1)
    expected_run_version: int = Field(ge=1)
    expected_step_version: int = Field(ge=1)
    source_checkpoint_id: str = Field(min_length=1, max_length=64)
    execution_link_id: str = Field(min_length=1, max_length=64)
    runtime_id: str | None = Field(default=None, min_length=1, max_length=64)
    runtime_generation: int | None = Field(default=None, ge=1)
    objective_markdown: str = Field(min_length=1, max_length=64 * 1024)
    constraints: dict[str, Any] = Field(default_factory=dict)
    acceptance_criteria: list[Any] = Field(default_factory=list, max_length=256)
    unresolved_risks: list[Any] = Field(default_factory=list, max_length=256)
    artifact_refs: list[str] = Field(default_factory=list, max_length=256)
    checkpoint_refs: list[str] = Field(min_length=1, max_length=256)
    workspace_context: dict[str, Any] = Field(default_factory=dict)
    requested_role: str = Field(min_length=1, max_length=120)
    authority_policy: dict[str, Any] = Field(default_factory=dict)
    required_capabilities: list[str] = Field(default_factory=list, max_length=256)
    receiver_worker_selector: str | None = Field(default=None, min_length=1, max_length=160)
    receiver_provider_selector: str | None = Field(default=None, min_length=1, max_length=64)
    receiver_runtime_selector: str | None = Field(default=None, min_length=1, max_length=160)
    envelope_schema: str = Field(min_length=1, max_length=120)


class WorkHandoffAcknowledgeIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    observed_envelope_sha256: str = Field(min_length=64, max_length=64)
    decision: Literal["accepted", "rejected"]
    reason_classification: str = Field(min_length=1, max_length=120)
    receiver_runtime_id: str | None = Field(default=None, min_length=1, max_length=64)
    receiver_runtime_generation: int | None = Field(default=None, ge=1)


class WorkArtifactEvidenceCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    artifact_id: str = Field(min_length=1, max_length=64)
    run_id: str = Field(min_length=1, max_length=64)
    step_id: str = Field(min_length=1, max_length=64)
    checkpoint_id: str | None = Field(default=None, min_length=1, max_length=64)
    execution_link_id: str = Field(min_length=1, max_length=64)
    runtime_id: str | None = Field(default=None, min_length=1, max_length=64)
    runtime_generation: int | None = Field(default=None, ge=1)
    content_kind: str = Field(min_length=1, max_length=64)
    source_kind: str = Field(min_length=1, max_length=64)
    mime_type: str = Field(min_length=1, max_length=160)
    byte_size: int = Field(ge=0)
    sha256: str = Field(min_length=64, max_length=64)
    criterion_keys: list[str] = Field(default_factory=list, max_length=256)


class WorkArtifactVerificationIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    criterion_key: str = Field(min_length=1, max_length=120)
    predecessor_artifact_verification_id: str | None = Field(
        default=None, min_length=1, max_length=64
    )
    sequence: int = Field(ge=1)
    decision: Literal["criterion_verified", "rejected"]
    reason_classification: str = Field(min_length=1, max_length=120)


class WorkCompletionProposalIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=64)
    expected_task_version: int = Field(ge=1)
    expected_run_revision: int = Field(ge=1)
    artifact_evidence_ids: list[str] = Field(min_length=1, max_length=256)
    note_markdown: str = Field(default="", max_length=20 * 1024)


class WorkReviewDecisionIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_task_version: int = Field(ge=1)
    expected_run_revision: int = Field(ge=1)
    decision: Literal["accept", "reject"]
    note_markdown: str = Field(default="", max_length=20 * 1024)


class WorkReviewChangesIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_task_version: int = Field(ge=1)
    expected_run_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=20 * 1024)


class WorkExecutionPlanStepIn(WorkGraphStrictModel):
    key: str = Field(min_length=1, max_length=120)
    kind: Literal["plan", "research", "implement", "test", "review"]
    title: str = Field(min_length=1, max_length=240)
    objective_markdown: str = Field(min_length=1, max_length=64 * 1024)
    required_capabilities: list[str] = Field(default_factory=list, max_length=128)
    authority_ceiling: Literal["read_workspace", "write_workspace"]
    depends_on: list[str] = Field(default_factory=list, max_length=31)


class WorkExecutionPlanCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_task_version: int = Field(ge=1)
    steps: list[WorkExecutionPlanStepIn] = Field(min_length=1, max_length=32)


class WorkRunCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    task_head_id: str = Field(min_length=1, max_length=64)
    expected_task_version: int = Field(ge=1)


class WorkStepCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_run_version: int = Field(ge=1)
    key: str = Field(min_length=1, max_length=120)
    kind: Literal["plan", "research", "implement", "test", "review", "release", "custom"]
    custom_subtype: str | None = Field(default=None, min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=240)
    objective_markdown: str = Field(min_length=1, max_length=64 * 1024)
    sequence_hint: int = Field(ge=0)
    required_capabilities: list[str] = Field(default_factory=list, max_length=256)
    authority_policy: dict[str, Any] = Field(default_factory=dict)


class WorkStepDependencyCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_run_version: int = Field(ge=1)
    prerequisite_step_id: str = Field(min_length=1, max_length=64)
    dependent_step_id: str = Field(min_length=1, max_length=64)


class WorkTaskRelationCreateIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_graph_version: int = Field(ge=1)
    kind: Literal["parent", "blocks", "related"]
    source_task_head_id: str = Field(min_length=1, max_length=64)
    target_task_head_id: str = Field(min_length=1, max_length=64)


class WorkTaskRelationDeleteIn(WorkGraphStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_graph_version: int = Field(ge=1)


class RuntimeAdapterIn(RuntimeStrictModel):
    name: str = Field(min_length=1, max_length=80)
    version: str = Field(min_length=1, max_length=64)


class RuntimePreviousIn(RuntimeStrictModel):
    runtime_id: str | None = Field(default=None, min_length=1, max_length=64)
    generation: int | None = Field(default=None, ge=1)


class RuntimeOpenIn(RuntimeStrictModel):
    worker_id: str = Field(min_length=1, max_length=160)
    producer_epoch: str = Field(min_length=36, max_length=36)
    provider: str = Field(min_length=1, max_length=64)
    provider_scope_ref: str = Field(min_length=1, max_length=180)
    provider_conversation_ref: str = Field(min_length=1, max_length=320)
    provider_runtime_ref: str | None = Field(default=None, min_length=1, max_length=320)
    compat_session_id: str = Field(min_length=1, max_length=180)
    adapter: RuntimeAdapterIn
    protocol_version: Literal["1"] = "1"
    mode: Literal["attach", "start", "handoff"]
    open_idempotency_key: str = Field(min_length=1, max_length=128)
    previous: RuntimePreviousIn = Field(default_factory=RuntimePreviousIn)


class RuntimeEventIn(RuntimeStrictModel):
    seq: int = Field(ge=1)
    event_id: str = Field(min_length=1, max_length=128)
    provider_event_id: str | None = Field(default=None, min_length=1, max_length=320)
    event_type: str = Field(min_length=1, max_length=120)
    source: str = Field(min_length=1, max_length=64)
    payload_schema: str = Field(min_length=1, max_length=120)
    provider_at: datetime | None = None
    observed_at: datetime | None = None
    payload: dict[str, Any]

    @field_validator("provider_at", "observed_at")
    @classmethod
    def require_timestamp_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("RUNTIME_TIMESTAMP_TIMEZONE_REQUIRED")
        return value


class RuntimeEventBatchIn(RuntimeStrictModel):
    batch_id: str = Field(min_length=1, max_length=128)
    worker_id: str = Field(min_length=1, max_length=160)
    runtime_id: str = Field(min_length=1, max_length=64)
    generation: int = Field(ge=1)
    producer_epoch: str = Field(min_length=36, max_length=36)
    stream_id: str = Field(min_length=1, max_length=80)
    first_seq: int = Field(ge=1)
    last_seq: int = Field(ge=1)
    events: list[RuntimeEventIn] = Field(min_length=1, max_length=1000)


class UserOut(BaseModel):
    id: str
    email: str
    role: Role
    created_at: datetime


class SpaceOut(BaseModel):
    space_id: str
    name: str
    slug: str
    mode: str
    role: str | None = None


class WorkerEnrollmentCreateIn(BaseModel):
    label: str = Field(min_length=1, max_length=160)
    expires_in_hours: int = Field(default=24, ge=1, le=24 * 30)


class WorkerEnrollmentOut(BaseModel):
    enrollment_id: str
    space_id: str
    label: str
    expires_at: datetime
    created_at: datetime


class WorkerEnrollmentCreatedOut(WorkerEnrollmentOut):
    enrollment_token: str


class BootstrapIn(BaseModel):
    bootstrap_token: str
    email: EmailStr
    password: str = Field(min_length=12)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class LogoutIn(BaseModel):
    device_id: str | None = Field(default=None, min_length=8, max_length=160)


class AuthOut(BaseModel):
    user: UserOut
    csrf_token: str
    space: SpaceOut | None = None


class InviteCreateIn(BaseModel):
    email: EmailStr
    role: Role
    expires_in_hours: int = 24


class InviteOut(BaseModel):
    invite_id: str
    invite_token: str
    email: str
    role: Role
    expires_at: datetime


class InviteAcceptIn(BaseModel):
    invite_token: str
    email: EmailStr
    password: str = Field(min_length=12)


class TokenCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    scopes: list[str] = Field(default_factory=list)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class TokenOut(BaseModel):
    token_id: str
    space_id: str | None
    name: str
    scopes: list[str]
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None


class TokenCreatedOut(BaseModel):
    token_id: str
    token: str
    space_id: str | None = None
    expires_at: datetime | None = None


class WorkerRegisterIn(BaseModel):
    worker_id: str
    machine_name: str
    os: str
    connection_mode: ConnectionMode = "private"
    transport_state: str = "polling"
    worker_version: str | None = None
    reachable_backends: list[str] = Field(default_factory=list)
    workspace_roots: list[str] = Field(default_factory=list)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    worker_token: str | None = None


class WorkerEnrollIn(WorkerRegisterIn):
    enrollment_token: str


class WorkerRelayAuthIn(BaseModel):
    worker_id: str | None = None


class WorkerHeartbeatIn(BaseModel):
    status: Literal["online", "degraded"] = "online"
    transport_state: str | None = None
    worker_version: str | None = None
    reachable_backends: list[str] | None = None
    workspace_roots: list[str] | None = None
    capabilities: dict[str, Any] | None = None
    active_job_ids: list[str] | None = None
    deferred_job_ids: list[str] | None = None


class WorkerRuntimeSettings(BaseModel):
    max_concurrent_jobs: int = Field(default=2, ge=1, le=32)
    job_poll_interval_seconds: int = Field(default=5, ge=1, le=300)
    heartbeat_interval_seconds: int = Field(default=30, ge=1, le=300)


class WorkerRuntimeSettingsPatchIn(BaseModel):
    max_concurrent_jobs: int | None = Field(default=None, ge=1, le=32)
    job_poll_interval_seconds: int | None = Field(default=None, ge=1, le=300)
    heartbeat_interval_seconds: int | None = Field(default=None, ge=1, le=300)


class WorkerOut(BaseModel):
    space_id: str | None
    worker_id: str
    machine_name: str
    os: str
    connection_mode: ConnectionMode
    transport_state: str
    worker_version: str | None = None
    reachable_backends: list[str]
    workspace_roots: list[str]
    capabilities: dict[str, Any]
    status: str
    last_heartbeat_at: datetime | None
    runtime_settings: WorkerRuntimeSettings


class WorkerRuntimeSettingsOut(BaseModel):
    max_concurrent_jobs: int = Field(ge=1, le=32)
    job_poll_interval_seconds: float = Field(ge=1, le=300)
    heartbeat_interval_seconds: float = Field(ge=1, le=300)


class UserPreferencesOut(BaseModel):
    locale: Literal["zh-CN", "zh-TW", "en-US"]
    theme_mode: Literal["dark", "light"]
    voice_mode: Literal["streaming", "standard"]
    voice_language: str = Field(min_length=2, max_length=20)
    quick_replies: list[str] = Field(default_factory=list, max_length=12)


class UserPreferencesIn(BaseModel):
    locale: Literal["zh-CN", "zh-TW", "en-US"] | None = None
    theme_mode: Literal["dark", "light"] | None = None
    voice_mode: Literal["streaming", "standard"] | None = None
    voice_language: str | None = Field(default=None, min_length=2, max_length=20)
    quick_replies: list[str] | None = Field(default=None, max_length=12)

    @field_validator("quick_replies")
    @classmethod
    def normalize_quick_replies(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        normalized: list[str] = []
        seen: set[str] = set()
        for item in value:
            text = item.strip()
            if not text:
                raise ValueError("quick replies cannot be empty")
            if len(text) > 80:
                raise ValueError("quick replies must be 80 characters or fewer")
            if text not in seen:
                normalized.append(text)
                seen.add(text)
        return normalized


class WorkerRuntimeSettingsIn(BaseModel):
    max_concurrent_jobs: int | None = Field(default=None, ge=1, le=32)
    job_poll_interval_seconds: float | None = Field(default=None, ge=1, le=300)
    heartbeat_interval_seconds: float | None = Field(default=None, ge=1, le=300)


class SettingsOut(BaseModel):
    preferences: UserPreferencesOut
    worker_runtime_defaults: WorkerRuntimeSettingsOut
    features: dict[str, bool] = Field(default_factory=dict)
    options: dict[str, Any] = Field(default_factory=dict)
    limits: dict[str, Any] = Field(default_factory=dict)


class WorkerRegisterOut(BaseModel):
    worker: WorkerOut
    worker_token: str | None = None
    runtime_settings: WorkerRuntimeSettingsOut | None = None


class SessionCreateIn(BaseModel):
    session_id: str
    backend: str
    worker_id: str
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

    @model_validator(mode="after")
    def _validate_parent_not_self(self) -> "SessionCreateIn":
        if self.parent_session_id is not None:
            cleaned = self.parent_session_id.strip()
            self.parent_session_id = cleaned or None
        if self.subagent_role is not None:
            cleaned_role = self.subagent_role.strip()
            self.subagent_role = cleaned_role or None
        if self.parent_session_id is not None and self.parent_session_id == self.session_id.strip():
            raise ValueError("parent_session_id cannot equal session_id")
        return self


class SessionOut(BaseModel):
    space_id: str | None
    session_id: str
    backend: str
    worker_id: str
    workspace_root: str
    project_name: str
    namespace: str
    mode: str
    runtime_session_ref: str
    status: str
    session_role: Literal["primary", "subagent"] = "primary"
    parent_session_id: str | None = Field(default=None, max_length=180)
    subagent_role: str | None = Field(default=None, max_length=64)
    execution_status: str
    execution_status_source: str
    execution_status_seq: int
    execution_status_observed_at: datetime | None
    attention_status: str
    attention_reason: str
    attention_revision: int
    attention_changed_at: datetime | None
    title: str
    display_title: str
    custom_title: str | None
    heuristic_title: str | None = ""
    llm_title: str | None
    activity_summary: str
    last_message: str
    last_activity_at: datetime | None
    last_role: str
    controls: dict[str, Any]
    runtime_metadata: dict[str, Any]
    metadata: dict[str, Any]
    archived_at: datetime | None
    updated_at: datetime

    @model_validator(mode="after")
    def _validate_parent_not_self(self) -> "SessionOut":
        if self.parent_session_id is not None and self.parent_session_id == self.session_id:
            raise ValueError("parent_session_id cannot equal session_id")
        return self


class AgentTimelineItemIn(BaseModel):
    seq: int | None = None
    item_type: TimelineItemType
    role: TimelineRole | None = None
    text: str = ""
    tool_call_id: str | None = None
    tool_name: str | None = None
    status: RuntimeStatus | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class AgentTimelineItemOut(BaseModel):
    space_id: str | None = None
    session_id: str
    seq: int
    item_type: str
    role: str | None
    text: str
    tool_call_id: str | None
    tool_name: str | None
    status: str | None
    payload: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class RuntimeProjectionFieldOut(BaseModel):
    state: str
    event_id: str | None = None
    source: str | None = None
    observed_at: str | None = None
    valid_until: str | None = None
    request_id: str | None = None


class RuntimeCapabilityProjectionOut(BaseModel):
    capability_key: str
    value: Any = None
    availability: Literal["known", "unavailable", "unknown"]
    event_id: str
    source: str
    observed_at: str | None = None
    valid_until: str | None = None


class RuntimeProjectionV1Out(BaseModel):
    protocol_version: Literal["1"] = "1"
    conversation_id: str
    runtime_id: str
    compat_session_id: str
    provider: str
    generation: int
    revision: int
    control: RuntimeProjectionFieldOut
    execution: RuntimeProjectionFieldOut
    attention_kind: RuntimeProjectionFieldOut
    attention_ack: RuntimeProjectionFieldOut
    connectivity: RuntimeProjectionFieldOut
    health: RuntimeProjectionFieldOut
    capabilities: list[RuntimeCapabilityProjectionOut] = Field(default_factory=list)


class RuntimeProjectionEnvelopeOut(BaseModel):
    projection: RuntimeProjectionV1Out


class TimelinePublishIn(BaseModel):
    worker_id: str
    items: list[AgentTimelineItemIn]
    replace: bool = False


class SessionRenameIn(BaseModel):
    custom_title: str = Field(min_length=1, max_length=120)


class SessionControlsIn(BaseModel):
    model: str | None = None
    mode: str | None = None
    approval_mode: str | None = None
    sandbox_mode: str | None = None
    permission_mode: str | None = None
    interaction_bridge: str | None = None
    yolo: bool | None = None
    thinking: bool | None = None
    effort: str | None = Field(default=None, max_length=32)
    agent: str | None = None
    adapter_options: dict[str, str | bool | int] | None = None
    extra_workspace_dirs: list[str] | None = None
    secret_refs: list[str] | None = None
    secret_environment: str | None = None
    secret_namespace: str | None = None


class SessionFastToggleIn(BaseModel):
    enabled: bool


class SessionAttachmentIn(BaseModel):
    filename: str = Field(min_length=1, max_length=180)
    content_type: str = Field(min_length=1, max_length=100)
    data_base64: str = Field(min_length=1, max_length=24_000_000)


class ConnectorWorkspaceContextIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    worker_id: str = Field(min_length=1, max_length=160)
    workspace_root: str = Field(min_length=1, max_length=4096)


class SubagentBubbleApprovalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subagent_session_id: str = Field(min_length=1, max_length=180)
    scope: Literal["single_turn", "ttl_15m"] = "single_turn"
    allow_workspace_write: bool = False
    reason: str | None = Field(default=None, max_length=500)


class SessionInputIn(BaseModel):
    prompt: str = ""
    reply_mode: Literal["direct", "plan"] = "direct"
    allow_subagent_override: bool = False
    allow_subagent_direct: bool = False
    attachments: list[SessionAttachmentIn] = Field(default_factory=list)
    workspace_context: ConnectorWorkspaceContextIn | None = None


class SessionStartIn(BaseModel):
    worker_id: str = Field(default="", max_length=160)
    backend: str = Field(min_length=1, max_length=64)
    workspace_root: str = Field(default="")
    project_name: str | None = Field(default=None, max_length=240)
    namespace: str = Field(default="default", max_length=120)
    prompt: str = Field(min_length=1)
    title: str | None = Field(default=None, max_length=160)
    controls: dict[str, Any] = Field(default_factory=dict)
    workspace_context: ConnectorWorkspaceContextIn | None = None

    @model_validator(mode="after")
    def _validate_worker_fields(self) -> "SessionStartIn":
        if not self.backend.strip().lower().startswith("open:"):
            if not self.worker_id.strip():
                raise ValueError("worker_id is required")
            if not self.workspace_root.strip():
                raise ValueError("workspace_root is required")
        return self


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


class TaskCreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    brief_markdown: str = Field(min_length=1, max_length=80_000)
    success_criteria_markdown: str = Field(default="", max_length=40_000)
    target_worker_id: str | None = Field(default=None, max_length=160)
    backend: str | None = Field(default=None, max_length=64)
    workspace_root: str | None = None
    namespace: str = Field(default="default", max_length=120)
    priority: int = Field(default=100, ge=0, le=1000)
    template_key: TaskTemplateKey = "implement_feature"
    authority_preset: TaskAuthorityPreset = "feature"
    relevant_paths: list[str] = Field(default_factory=list, max_length=80)
    controls: dict[str, Any] = Field(default_factory=dict)
    submit: bool = False

    @field_validator("relevant_paths")
    @classmethod
    def normalize_relevant_paths(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for value in values:
            raw = str(value or "").strip().replace("\\", "/")
            if not raw or "\x00" in raw or raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
                raise ValueError("relevant_paths must contain workspace-relative paths")
            parts = [part for part in raw.split("/") if part not in {"", "."}]
            if any(part == ".." or ":" in part for part in parts):
                raise ValueError("relevant_paths must stay inside the workspace")
            path = "/".join(parts) or "."
            if len(path) > 1024:
                raise ValueError("relevant path is too long")
            if path not in seen:
                normalized.append(path)
                seen.add(path)
        return normalized


class TaskReviewIn(BaseModel):
    action: Literal["accept", "reject", "archive", "restore", "request_changes"]
    note_markdown: str = Field(default="", max_length=20_000)


class AgentTaskOut(BaseModel):
    space_id: str | None
    task_id: str
    title: str
    brief_markdown: str
    success_criteria_markdown: str
    status: str
    priority: int
    target_worker_id: str | None
    backend: str | None
    workspace_root: str | None
    namespace: str
    latest_job_id: str | None
    latest_session_id: str | None
    artifact_count: int
    created_by: str | None
    created_at: datetime
    updated_at: datetime
    due_at: datetime | None
    archived_at: datetime | None
    metadata: dict[str, Any]


class NotificationOut(BaseModel):
    notification_id: str
    notification_type: str
    source_type: str
    source_id: str
    session_id: str | None
    title: str
    body: str
    severity: str
    status: str
    created_at: datetime
    updated_at: datetime
    delivered_at: datetime | None
    read_at: datetime | None
    acknowledged_at: datetime | None
    dismissed_at: datetime | None


class NotificationListOut(BaseModel):
    items: list[NotificationOut]


class NotificationTransitionOut(BaseModel):
    notification: NotificationOut
    claimed: bool = False


class PushDeviceUpsertIn(BaseModel):
    device_id: str = Field(min_length=8, max_length=160)
    platform: Literal["android", "ios"]
    transport: Literal["expo"] = "expo"
    push_token: str = Field(min_length=8, max_length=512)
    app_version: str = Field(default="", max_length=64)


class PushDeviceOut(BaseModel):
    device_id: str
    platform: str
    transport: str
    app_version: str
    enabled: bool
    created_at: datetime
    updated_at: datetime
    last_seen_at: datetime


class PushDeviceListOut(BaseModel):
    items: list[PushDeviceOut]


class PushDeviceUpsertOut(BaseModel):
    device: PushDeviceOut


class AgentTaskExecutionOut(BaseModel):
    execution_id: str
    task_id: str
    job_id: str | None
    session_id: str | None
    attempt_number: int = Field(ge=1)
    kind: str
    status: str
    created_at: datetime
    updated_at: datetime


class AgentArtifactOut(BaseModel):
    artifact_id: str
    task_id: str
    kind: str
    title: str
    path: str | None
    content_markdown: str | None
    mime_type: str | None
    created_by: str
    created_at: datetime
    version: int


class SessionForkIn(BaseModel):
    worker_id: str | None = Field(default=None, max_length=160)
    backend: str | None = Field(default=None, max_length=64)
    workspace_root: str | None = None
    project_name: str | None = Field(default=None, max_length=240)
    namespace: str | None = Field(default=None, max_length=120)
    prompt: str = Field(min_length=1)
    title: str | None = Field(default=None, max_length=160)
    controls: dict[str, Any] | None = None


class SessionBtwIn(BaseModel):
    prompt: str = Field(min_length=1)
    title: str | None = Field(default=None, max_length=160)
    controls: dict[str, Any] | None = None


def validate_relative_file_path(value: str, *, allow_root: bool = True) -> str:
    if "\x00" in value:
        raise ValueError("File path cannot contain NUL bytes")
    stripped = value.strip()
    if not stripped:
        raise ValueError("File path cannot be empty")
    normalized = stripped.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise ValueError("File path must be workspace-relative")
    parts = [part for part in normalized.split("/") if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise ValueError("File path cannot contain '..' traversal segments")
    if not allow_root and not parts:
        raise ValueError("File path must reference a specific workspace entry")
    return value


class _RelativeFilePathModel(BaseModel):
    @field_validator("path", "new_path", check_fields=False)
    @classmethod
    def _check_relative_path(cls, value: str) -> str:
        return validate_relative_file_path(value)


class SessionFileListIn(_RelativeFilePathModel):
    path: str = Field(default=".", min_length=1, max_length=1000)


class SessionFileSearchIn(_RelativeFilePathModel):
    path: str = Field(default=".", min_length=1, max_length=1000)
    query: str = Field(min_length=1, max_length=200)
    max_results: int = Field(default=100, ge=1, le=200)
    include_hidden: bool = False


class SessionFileReadIn(_RelativeFilePathModel):
    path: str = Field(min_length=1, max_length=1000)
    max_bytes: int = Field(default=200_000, ge=1, le=5_000_000)
    reveal_sensitive: bool = False


class SessionFileWriteIn(_RelativeFilePathModel):
    path: str = Field(min_length=1, max_length=1000)
    text: str = Field(max_length=1_000_000)
    expected_modified_at: str | None = Field(default=None, max_length=80)


class SessionFileUploadIn(_RelativeFilePathModel):
    path: str = Field(default=".", min_length=1, max_length=1000)
    filename: str = Field(min_length=1, max_length=180)
    content_type: str = Field(min_length=1, max_length=120)
    data_base64: str = Field(min_length=1, max_length=24_000_000)
    overwrite: bool = False


class SessionFileCreateIn(_RelativeFilePathModel):
    path: str = Field(min_length=1, max_length=1000)
    text: str = Field(default="", max_length=1_000_000)
    overwrite: bool = False


class SessionFileMkdirIn(_RelativeFilePathModel):
    path: str = Field(min_length=1, max_length=1000)


class SessionFileRenameIn(_RelativeFilePathModel):
    path: str = Field(min_length=1, max_length=1000)
    new_path: str = Field(min_length=1, max_length=1000)
    expected_modified_at: str | None = Field(default=None, max_length=80)


class WorkspaceFileTargetIn(BaseModel):
    worker_id: str = Field(min_length=1, max_length=160)
    workspace_root: str = Field(min_length=1, max_length=1000)


class _WorkspaceRelativeFileTargetIn(WorkspaceFileTargetIn):
    @field_validator("path", "new_path", check_fields=False)
    @classmethod
    def _check_relative_path(cls, value: str) -> str:
        return validate_relative_file_path(value)


class WorkspaceFileListIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(default=".", min_length=1, max_length=1000)


class WorkspaceFileSearchIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(default=".", min_length=1, max_length=1000)
    query: str = Field(min_length=1, max_length=200)
    max_results: int = Field(default=100, ge=1, le=200)
    include_hidden: bool = False


class WorkspaceFileReadIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(min_length=1, max_length=1000)
    offset_bytes: int = Field(default=0, ge=0)
    max_bytes: int = Field(default=200_000, ge=1, le=5_000_000)
    reveal_sensitive: bool = False


class WorkspaceFileTransferCreateIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(min_length=1, max_length=1000)
    reveal_sensitive: bool = False


class WorkspaceFileTransferUploadCreateIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(default=".", min_length=1, max_length=1000)
    filename: str = Field(min_length=1, max_length=180)
    content_type: str = Field(default="application/octet-stream", min_length=1, max_length=120)
    overwrite: bool = False


class WorkspaceFileWriteIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(min_length=1, max_length=1000)
    text: str = Field(max_length=1_000_000)
    expected_modified_at: str | None = Field(default=None, max_length=80)


class WorkspaceFileUploadIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(default=".", min_length=1, max_length=1000)
    filename: str = Field(min_length=1, max_length=180)
    content_type: str = Field(min_length=1, max_length=120)
    data_base64: str = Field(min_length=1, max_length=24_000_000)
    overwrite: bool = False


class WorkspaceFileCreateIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(min_length=1, max_length=1000)
    text: str = Field(default="", max_length=1_000_000)
    overwrite: bool = False


class WorkspaceFileMkdirIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(min_length=1, max_length=1000)


class WorkspaceFileRenameIn(_WorkspaceRelativeFileTargetIn):
    path: str = Field(min_length=1, max_length=1000)
    new_path: str = Field(min_length=1, max_length=1000)
    expected_modified_at: str | None = Field(default=None, max_length=80)


class VoiceTranscribeIn(BaseModel):
    filename: str = Field(min_length=1, max_length=180)
    content_type: str = Field(min_length=1, max_length=100)
    data_base64: str = Field(min_length=1, max_length=24_000_000)
    language: str | None = Field(default=None, max_length=20)
    duration_ms: int | None = Field(default=None, ge=0, le=60 * 60 * 1000)
    chunk_count: int | None = Field(default=None, ge=0, le=100_000)


class VoiceTranscribeDiagnostics(BaseModel):
    filename: str
    content_type: str
    input_format: str
    asr_format: str
    input_bytes: int
    prepared_bytes: int
    gain_applied_db: float | None = None
    duration_ms: int | None = None
    chunk_count: int | None = None


class VoiceTranscribeOut(BaseModel):
    text: str
    diagnostics: VoiceTranscribeDiagnostics


class VoiceStreamAuthOut(BaseModel):
    url: str
    auth: dict[str, str]
    config: dict[str, Any]
    expires_in_seconds: int


class VoiceTurnIn(BaseModel):
    session_id: str | None = Field(default=None, max_length=180)
    utterance: str = Field(min_length=1, max_length=6000)
    source: Literal["web", "android"] = "web"
    mode: Literal["assistant"] = "assistant"


class VoiceTurnOut(BaseModel):
    spoken_text: str
    actions: list[dict[str, Any]] = Field(default_factory=list)
    status: Literal["ok", "partial", "failed"]


class SyncStatusOut(BaseModel):
    archived: bool
    selected_session_id: str | None = None
    sessions_digest: str
    workers_digest: str
    jobs_digest: str
    schedules_digest: str
    providers_digest: str
    permissions_digest: str
    selected_timeline_digest: str
    generated_at: datetime


class InboxSyncOut(BaseModel):
    archived: bool
    cursor: str
    has_more: bool = False
    items: list[SessionOut]
    removed_session_ids: list[str] = Field(default_factory=list)
    # Complete current read scope, independent of the delta cursor or archive tab.
    # Older clients ignore this additive field; no session content is included.
    authorized_session_ids: list[str] | None = None
    acl_token: str = ""
    authorized_session_ids_omitted: bool = False
    stream_cursor: str = ""
    next_session_after: str | None = None


class SessionSyncOut(BaseModel):
    session: SessionOut
    items: list[AgentTimelineItemOut]
    jobs: list["JobOut"] = Field(default_factory=list)
    next_after_seq: int = 0
    next_after_cursor: str = ""
    has_more: bool = False
    timeline_digest: str = ""


class PermissionSyncOut(BaseModel):
    cursor: str
    items: list[PermissionOut]


class JobCreateIn(BaseModel):
    kind: str
    target_session_id: str | None = None
    worker_id: str | None = None
    backend: str | None = None
    workspace_root: str | None = None
    namespace: str = "default"
    priority: int = 100
    payload: dict[str, Any] = Field(default_factory=dict)


class JobOut(BaseModel):
    space_id: str | None
    job_id: str
    kind: str
    target_session_id: str | None
    session_role: str | None = None
    subagent_role: str | None = None
    worker_id: str | None
    backend: str | None
    workspace_root: str | None
    namespace: str
    priority: int
    status: str
    queue_reason: str | None = None
    queue_reason_text: str | None = None
    payload: dict[str, Any]
    result_text: str | None
    error_text: str | None
    created_at: datetime
    updated_at: datetime


class EventOut(BaseModel):
    space_id: str | None
    event_id: str
    actor_type: str
    actor_id: str
    source_type: str
    source_id: str
    event_type: str
    level: str
    payload: dict[str, Any]
    created_at: datetime


class MemoryExtractIn(BaseModel):
    namespace: str = "default"
    observation: str = Field(min_length=1, max_length=64_000)
    source: str = "manual"
    project_name: str | None = None
    backend: str | None = None


class MemoryQueryIn(BaseModel):
    namespace: str = "default"
    query: str = ""


class MemoryOut(BaseModel):
    space_id: str | None
    namespace: str
    observation: str
    source: str
    project_name: str | None
    backend: str | None
    created_by: str
    created_at: datetime


class ClaimJobIn(BaseModel):
    worker_id: str
    deferred_job_ids: list[str] | None = None


class WorkerRelayClaimJobIn(BaseModel):
    worker_id: str | None = None
    deferred_job_ids: list[str] | None = None


class CompleteJobIn(BaseModel):
    worker_id: str
    result_text: str = ""


class FailJobIn(BaseModel):
    worker_id: str
    error_text: str


class DiscoveredSessionsIn(BaseModel):
    worker_id: str
    sessions: list[SessionCreateIn]


class PermissionPayloadIn(BaseModel):
    permission_id: str | None = None
    session_id: str
    backend: str
    kind: PermissionKind
    title: str = Field(min_length=1, max_length=240)
    description: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)
    actions: dict[str, Any] = Field(default_factory=dict)


class PermissionRequestedIn(BaseModel):
    worker_id: str
    permission: PermissionPayloadIn


class PermissionRespondIn(BaseModel):
    action: PermissionAction
    response: dict[str, Any] = Field(default_factory=dict)


class PermissionResolvedIn(BaseModel):
    worker_id: str
    status: PermissionStatus
    response: dict[str, Any] = Field(default_factory=dict)


class PermissionOut(BaseModel):
    space_id: str | None
    permission_id: str
    session_id: str
    worker_id: str
    backend: str
    kind: str
    title: str
    description: str
    detail: dict[str, Any]
    actions: dict[str, Any]
    status: str
    response: dict[str, Any]
    created_at: datetime
    resolved_at: datetime | None


class SecretCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    value: str = Field(min_length=1)
    namespace: str = Field(default="default", min_length=1, max_length=120)
    environment: str = Field(default="default", min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)


class SecretOut(BaseModel):
    secret_id: str
    namespace: str
    environment: str
    name: str
    description: str
    has_value: bool
    created_at: datetime
    updated_at: datetime


class SecretResolveIn(BaseModel):
    worker_id: str
    job_id: str | None = Field(default=None, max_length=64)
    names: list[str] = Field(default_factory=list)
    namespace: str = Field(default="default", min_length=1, max_length=120)
    environment: str = Field(default="default", min_length=1, max_length=80)


class SecretResolveOut(BaseModel):
    secrets: dict[str, str]


class ProviderSnapshotItemIn(BaseModel):
    backend: str
    status: Literal["ready", "loading", "unavailable", "error"] = "unavailable"
    auth_status: Literal["ready", "auth_required", "handoff_required", "unknown"] = "unknown"
    models: list[dict[str, Any]] = Field(default_factory=list)
    modes: list[dict[str, Any]] = Field(default_factory=list)
    features: dict[str, Any] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    fetched_at: datetime | None = None


class ProviderSnapshotsIn(BaseModel):
    worker_id: str
    providers: list[ProviderSnapshotItemIn]


class ProviderSnapshotOut(BaseModel):
    space_id: str | None
    worker_id: str
    backend: str
    status: str
    auth_status: str
    models: list[dict[str, Any]]
    modes: list[dict[str, Any]]
    features: dict[str, Any]
    diagnostics: dict[str, Any]
    fetched_at: datetime
    updated_at: datetime


class ScheduleCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    job_kind: str
    enabled: bool = True
    interval_seconds: int = Field(ge=30)
    target_worker_id: str | None = None
    backend: str | None = None
    namespace: str = "default"
    payload: dict[str, Any] = Field(default_factory=dict)


class SchedulePatchIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    enabled: bool | None = None
    interval_seconds: int | None = Field(default=None, ge=30)
    target_worker_id: str | None = None
    backend: str | None = None
    namespace: str | None = None
    payload: dict[str, Any] | None = None


class ScheduleOut(BaseModel):
    space_id: str | None
    schedule_id: str
    name: str
    job_kind: str
    enabled: bool
    interval_seconds: int
    target_worker_id: str | None
    backend: str | None
    namespace: str
    payload: dict[str, Any]
    last_run_at: datetime | None
    next_run_at: datetime | None
    created_at: datetime
    updated_at: datetime
