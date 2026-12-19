export type Role = 'owner' | 'admin' | 'operator' | 'viewer';
export type ConnectionMode = 'private' | 'public_relay';

export type JobKind =
  | 'session_input'
  | 'session_start'
  | 'session_fork'
  | 'session_btw'
  | 'session_discovery'
  | 'observer'
  | 'reflector'
  | 'memory_extract'
  | 'health_check'
  | 'provider_login'
  | 'provider_logout'
  | 'file_list'
  | 'file_search'
  | 'file_read'
  | 'file_write'
  | 'file_upload'
  | 'file_create'
  | 'file_mkdir'
  | 'file_rename';

export interface User {
  id?: string;
  email: string;
  role: Role;
}

export interface Worker {
  space_id?: string | null;
  worker_id: string;
  machine_name: string;
  os: string;
  connection_mode?: ConnectionMode;
  transport_state?: string;
  worker_version?: string | null;
  reachable_backends: string[];
  workspace_roots: string[];
  capabilities: Record<string, unknown>;
  status: 'registered' | 'online' | 'degraded' | 'offline';
  last_heartbeat_at: string | null;
  runtime_settings: WorkerRuntimeSettings;
}

export interface WorkerRuntimeSettings {
  max_concurrent_jobs: number;
  job_poll_interval_seconds: number;
  heartbeat_interval_seconds: number;
}

export type BuiltinAgentBackend =
  | 'codex' | 'claude' | 'kimi' | 'opencode'
  | 'agy' | 'dsh' | 'grok' | 'gemini' | 'qwen' | 'pi'
  | 'workbuddy' | 'codebuddy' | 'zai' | 'qcode'
  | 'cursor' | 'copilot' | 'goose' | 'aider' | 'droid' | 'crush';
export type OrchestrationAgentProvider = BuiltinAgentBackend | (string & {});

export interface AgentSession {
  session_id: string;
  backend: string;
  worker_id: string;
  workspace_root: string;
  project_name: string;
  namespace: string;
  mode: string;
  runtime_session_ref: string;
  status: 'ready' | 'queued' | 'running' | 'needs_reply' | 'failed' | 'terminated';
  session_role?: 'primary' | 'subagent';
  parent_session_id?: string | null;
  subagent_role?: string | null;
  execution_status?: 'unknown' | 'idle' | 'queued' | 'running' | 'waiting_input' | 'failed' | 'terminated';
  execution_status_source?: string;
  execution_status_seq?: number;
  execution_status_observed_at?: string | null;
  attention_status?: 'none' | 'unseen' | 'seen';
  attention_reason?: '' | 'completion' | 'approval' | 'failure';
  attention_revision?: number;
  attention_changed_at?: string | null;
  title: string;
  display_title: string;
  custom_title: string | null;
  heuristic_title: string;
  llm_title: string | null;
  activity_summary: string;
  last_message: string;
  last_activity_at: string | null;
  last_role: string;
  controls: Record<string, unknown>;
  runtime_metadata: Record<string, unknown>;
  metadata: Record<string, unknown>;
  archived_at: string | null;
  updated_at?: string;
}

export interface RuntimeProjectionField {
  state: string;
  event_id?: string | null;
  source?: string | null;
  observed_at?: string | null;
  valid_until?: string | null;
  request_id?: string | null;
}

export interface RuntimeCapabilityProjection {
  capability_key: string;
  value?: unknown;
  availability: 'known' | 'unavailable' | 'unknown';
  event_id?: string | null;
  source?: string | null;
  observed_at?: string | null;
  valid_until?: string | null;
}

export interface RuntimeProjectionV1 {
  protocol_version: '1';
  conversation_id: string;
  runtime_id: string;
  compat_session_id: string;
  provider: string;
  generation: number;
  revision: number;
  control: RuntimeProjectionField;
  execution: RuntimeProjectionField;
  attention_kind: RuntimeProjectionField;
  attention_ack: RuntimeProjectionField;
  connectivity: RuntimeProjectionField;
  health: RuntimeProjectionField;
  capabilities: RuntimeCapabilityProjection[];
}

export interface AgentTimelineItem {
  session_id: string;
  seq: number;
  item_type: 'user_message' | 'assistant_message' | 'reasoning' | 'tool_call' | 'todo' | 'goal' | 'error' | 'compaction';
  role: 'user' | 'assistant' | 'system' | 'tool' | null;
  text: string;
  tool_call_id: string | null;
  tool_name: string | null;
  status: 'started' | 'running' | 'completed' | 'failed' | null;
  payload: Record<string, unknown>;
  created_at: string;
  updated_at?: string;
}

export interface AgentPermission {
  permission_id: string;
  session_id: string;
  worker_id: string;
  backend: string;
  kind: 'tool' | 'tool_approval' | 'command_approval' | 'plan' | 'plan_exit' | 'question' | 'mode' | 'other';
  title: string;
  description: string;
  detail: Record<string, unknown>;
  actions: Record<string, unknown>;
  status: 'pending' | 'allowed' | 'denied' | 'answered' | 'expired';
  response: Record<string, unknown>;
  created_at: string;
  resolved_at: string | null;
}

export interface NotificationRecord {
  notification_id: string;
  notification_type: 'approval' | 'completion' | 'failure' | string;
  source_type: string;
  source_id: string;
  session_id: string | null;
  title: string;
  body: string;
  severity: 'info' | 'warning' | 'error' | string;
  status: 'pending' | 'delivered' | 'read' | 'acknowledged' | 'dismissed' | 'superseded';
  created_at: string;
  updated_at: string;
  delivered_at: string | null;
  read_at: string | null;
  acknowledged_at: string | null;
  dismissed_at: string | null;
}

export interface ProviderSnapshot {
  worker_id: string;
  backend: string;
  status: 'ready' | 'loading' | 'unavailable' | 'error';
  auth_status: 'ready' | 'auth_required' | 'handoff_required' | 'unknown';
  models: Array<{ id: string; label?: string } & Record<string, unknown>>;
  modes: Array<{ id: string; label?: string; kind?: string } & Record<string, unknown>>;
  features: Record<string, unknown>;
  diagnostics: Record<string, unknown>;
  fetched_at: string;
  updated_at: string;
}

export interface Schedule {
  schedule_id: string;
  name: string;
  job_kind: JobKind;
  enabled: boolean;
  interval_seconds: number;
  target_worker_id: string | null;
  backend: string | null;
  namespace: string;
  payload: Record<string, unknown>;
  last_run_at: string | null;
  next_run_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface Job {
  job_id: string;
  kind: JobKind;
  target_session_id: string | null;
  worker_id: string | null;
  backend: string | null;
  workspace_root: string | null;
  namespace: string;
  priority: number;
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled';
  queue_reason?: string | null;
  queue_reason_text?: string | null;
  payload: Record<string, unknown>;
  result_text: string | null;
  error_text: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface Event {
  event_id: string;
  actor_type: string;
  actor_id: string;
  source_type: string;
  source_id: string;
  event_type: string;
  level: 'debug' | 'info' | 'warning' | 'error';
  payload: Record<string, unknown>;
  created_at: string;
}

export type TaskStatus =
  | 'draft'
  | 'queued'
  | 'working'
  | 'blocked'
  | 'needs_approval'
  | 'ready_to_review'
  | 'accepted'
  | 'rejected'
  | 'archived'
  | 'cancelled'
  | 'failed';

export type ArtifactKind =
  | 'report'
  | 'diff'
  | 'test_result'
  | 'screenshot'
  | 'log'
  | 'document'
  | 'patch'
  | 'build_output'
  | 'review_note';

export type TaskTemplateKey = 'fix_bug' | 'implement_feature' | 'code_review' | 'release_assistant';
export type TaskAuthorityPreset = 'read_only' | 'code_fix' | 'feature' | 'review_only';

export interface TaskAuthorityBoundary {
  read_paths: string[];
  write_paths: string[];
  runtime_controls: Record<string, unknown>;
  enforcement: {
    runtime_controls: 'mapped';
    command_level: 'declared_only';
  };
}

export interface TaskWorkspaceConfig {
  schema_version: 1;
  task_id: string;
  relative_path: string;
  title: string;
  brief_markdown: string;
  success_criteria_markdown: string;
  template_key: TaskTemplateKey;
  authority_preset: TaskAuthorityPreset;
  relevant_paths: string[];
  attempt_number: number;
  review_note: string;
  authority: TaskAuthorityBoundary;
}

export interface AgentTask {
  task_id: string;
  space_id: string | null;
  title: string;
  brief_markdown: string;
  success_criteria_markdown: string;
  status: TaskStatus;
  priority: number;
  target_worker_id: string | null;
  backend: string | null;
  workspace_root: string | null;
  namespace: string;
  latest_job_id: string | null;
  latest_session_id: string | null;
  artifact_count: number;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  due_at: string | null;
  archived_at: string | null;
  metadata: Record<string, unknown>;
}

export interface AgentTaskExecution {
  execution_id: string;
  task_id: string;
  job_id: string | null;
  session_id: string | null;
  attempt_number: number;
  kind: string;
  status: string;
  created_at: string;
  updated_at: string;
}

export interface AgentArtifact {
  artifact_id: string;
  task_id: string;
  kind: ArtifactKind;
  title: string;
  path: string | null;
  content_markdown: string | null;
  mime_type: string | null;
  created_by: 'agent' | 'human' | 'system';
  created_at: string;
  version: number;
}

export type WorkLifecycleState = 'active' | 'archived';
export type WorkExecutionState =
  | 'not_started' | 'queued' | 'running' | 'blocked'
  | 'succeeded' | 'failed' | 'cancelled';
export type WorkReviewState =
  | 'not_requested' | 'pending' | 'changes_requested' | 'accepted' | 'rejected';
export type WorkAttentionState =
  | 'none' | 'blocked' | 'approval_required' | 'review_required';
export type WorkRelationKind = 'parent' | 'blocks' | 'related';
export type WorkRunState = 'draft' | 'active' | 'succeeded' | 'failed' | 'cancelled' | 'superseded';
export type WorkStepKind = 'plan' | 'research' | 'implement' | 'test' | 'review' | 'release' | 'custom';

export interface WorkGraphVersionedRef { id: string; version: number }

export interface RepositoryRefV2 {
  repository_ref_id: string;
  project_id: string;
  remote_fingerprint: string;
  base_commit: string;
  version: number;
}

export interface WorkspaceBindingV2 {
  workspace_binding_id: string;
  project_id: string;
  repository_ref_id: string;
  worker_id: string;
  remote_fingerprint: string;
  observed_base_commit: string;
  state: 'active' | 'disabled';
  version: number;
}

export interface FileRefV2 {
  file_ref_id: string;
  project_id: string;
  repository_ref_id: string;
  workspace_binding_id: string;
  worker_id: string;
  relative_path: string;
  captured_base_commit: string;
  sha256: string;
  byte_size: number;
  producer_kind: 'worker_capture' | 'attempt' | 'transfer';
  producer_id: string;
  version: number;
}

export type WorkspaceSnapshotObjectKind =
  | 'commit_bundle' | 'patch_bundle' | 'untracked_file';

export interface WorkspaceSnapshotObjectV1 {
  object_id: string;
  kind: WorkspaceSnapshotObjectKind;
  sha256: string;
  size_bytes: number;
  relative_path?: string;
  file_ref_id?: string;
}

export interface WorkspaceSnapshotManifestV1 {
  schema: 'workspace-snapshot.v1';
  repository_ref_id: string;
  remote_fingerprint: string;
  base_commit: string;
  head_commit: string;
  source_execution_link_id: string;
  objects: WorkspaceSnapshotObjectV1[];
  total_size_bytes: number;
}

export interface WorkspaceSnapshotV2 {
  snapshot_id: string;
  project_id: string;
  repository_ref_id: string;
  source_worker_id: string;
  source_execution_link_id: string;
  handoff_id: string;
  base_commit: string;
  head_commit: string;
  manifest_sha256: string;
  object_count: number;
  total_size_bytes: number;
  version: number;
}

export interface WorkspaceSnapshotReceiptV2 {
  workspace_snapshot_receipt_id: string;
  snapshot_id: string;
  handoff_id: string;
  receiver_worker_id: string;
  observed_manifest_sha256: string;
  receiver_base_commit: string;
  decision: 'accepted' | 'rejected';
  reason_classification: string;
}

export interface WorkspaceSnapshotPullObjectV1 {
  object_id: string;
  sha256: string;
  size_bytes: number;
  download_url: string;
  expires_at: number;
}

export interface WorkspaceSnapshotPullV1 {
  schema: 'workspace-graph.workspace-snapshot-pull.v1';
  snapshot_id: string;
  manifest_version: number;
  canonical_manifest_json: string;
  manifest_sha256: string;
  objects: WorkspaceSnapshotPullObjectV1[];
}

export interface WorkProjectV2 {
  project_id: string;
  name: string;
  description_markdown: string;
  version: number;
  graph_version: number;
  archived: boolean;
}

export interface WorkTaskCreateV2 {
  mutation_id: string;
  project_id: string;
  /** The selected project's graph_version. Creation never starts execution. */
  expected_version: number;
  title: string;
  brief_markdown: string;
  acceptance_criteria: string[];
}

export interface WorkTaskCreatedV2 {
  schema: 'work-graph.task-created.v2';
  task_head_id: string;
  task_id: string;
  task_revision_id: string;
  version: number;
  graph_version: number;
}

export interface WorkExecutionPlanStepV2 {
  key: string;
  kind: 'plan' | 'research' | 'implement' | 'test' | 'review';
  title: string;
  objective_markdown: string;
  required_capabilities: string[];
  authority_ceiling: 'read_workspace' | 'write_workspace';
  depends_on: string[];
}

export interface WorkExecutionPlanCreateV2 {
  mutation_id: string;
  expected_task_version: number;
  /** Saves and activates the graph; scheduling remains a separate action. */
  steps: WorkExecutionPlanStepV2[];
}

export interface WorkRunMutationResultV2 {
  schema: 'work-graph.run.v2';
  run_id: string;
  version: number;
  topology_revision: number;
  state: WorkRunState;
  revision: number;
  predecessor_run_id: string | null;
  step_id: string | null;
  dependency_id: string | null;
}

export interface WorkTaskHeadV2 {
  task_head_id: string;
  task_id: string;
  project_id: string;
  version: number;
  projection_revision: number;
  lifecycle_state: WorkLifecycleState;
  execution_state: WorkExecutionState;
  review_state: WorkReviewState;
  attention_state: WorkAttentionState;
  current_run_id: string | null;
  title: string;
}

export type WorkInboxLens = 'my_work' | 'needs_attention' | 'needs_review' | 'team_queue';

export type WorkInboxStateFilter =
  | 'all' | 'not_started' | 'queued' | 'running' | 'blocked' | 'succeeded'
  | 'failed' | 'cancelled' | 'review' | 'accepted' | 'changes_requested'
  | 'rejected' | 'attention';

export interface WorkInboxItemV2 extends WorkTaskHeadV2 {
  project_name: string;
  brief_markdown: string;
  updated_at: string;
}

export interface WorkInboxV2 {
  schema: 'work-graph.inbox.v2';
  lens: WorkInboxLens;
  filters?: {
    q: string;
    project_id: string | null;
    state: WorkInboxStateFilter;
  };
  projects?: Array<{ project_id: string; name: string }>;
  unfiltered_counts?: Record<WorkInboxLens, number>;
  counts: Record<WorkInboxLens, number>;
  items: WorkInboxItemV2[];
  truncated: boolean;
}

export interface WorkTaskRelationV2 {
  relation_id: string;
  kind: WorkRelationKind;
  source_task_head_id: string;
  target_task_head_id: string;
}

export interface WorkRunV2 {
  run_id: string;
  revision: number;
  version: number;
  topology_revision: number;
  state: WorkRunState;
  predecessor_run_id: string | null;
  criterion_snapshot_digest: string;
}

export interface WorkStepV2 {
  step_id: string;
  key: string;
  kind: WorkStepKind;
  title: string;
  objective_markdown: string;
  version: number;
  sequence_hint: number;
  execution_state: WorkExecutionState;
}

export interface WorkArtifactEvidenceV2 {
  execution_link_id?: string | null;
  artifact_evidence_id: string;
  artifact_id: string;
  step_id?: string | null;
  title: string;
  content_kind: string;
  mime_type: string;
  byte_size: number;
  sha256: string;
  criterion_keys: string[];
  criterion_verifications: Array<{
    artifact_verification_id?: string;
    verifier_actor_class?: string;
    verifier_actor_id?: string;
    criterion_key: string;
    decision: 'criterion_verified' | 'rejected';
    sequence: number;
    reason_classification?: string;
  }>;
  verification_state: 'unverified' | 'hash_verified' | 'criterion_verified' | 'rejected';
}

export interface WorkProjectGraphV2 {
  schema: 'work-graph.project-graph.v2';
  project: WorkProjectV2;
  graph_version: number;
  items: WorkTaskHeadV2[];
  relations: WorkTaskRelationV2[];
  next_cursor: string | null;
}

export interface WorkTaskDetailHeadV2 extends WorkTaskHeadV2 {
  task_revision_id?: string;
  task_revision_digest?: string;
  latest_review_decision_id?: string | null;
  brief_markdown: string;
  acceptance_criteria: Array<Record<string, unknown>>;
  criterion_digest: string;
}

export interface WorkStepDependencyV2 {
  step_dependency_id: string;
  prerequisite_step_id: string;
  dependent_step_id: string;
}

export interface WorkVerificationReport {
  spec_sha256: string;
  base: string;
  candidate: string;
  passed: boolean;
  checks: Record<string, string>;
  verdicts: Record<string, boolean>;
  results: Array<{ preset: string; exit_code: number; duration_ms: number; timed_out: boolean; output_sha256: string }>;
}

export interface WorkExecutionLinkSummaryV2 {
  role?: string;
  profile_id?: string;
  worker_id?: string;
  lease_state?: string;
  lease_epoch?: number;
  lease_version?: number;
  terminal_reason?: string | null;
  expires_at?: string;
  job_kind?: string;
  job_status?: string;
  provider?: string | null;
  selected_model?: string | null;
  authority_ceiling?: string | null;
  grants?: Array<{ kind: string; action: string; version: number }>;
  failure_category?: string | null;
  claimed_at?: string | null;
  completed_at?: string | null;
  verification?: WorkVerificationReport | null;
  execution_link_id: string;
  step_id: string;
  attempt_number: number;
  execution_id: string | null;
  job_id: string | null;
  session_id: string | null;
  runtime_id: string | null;
  runtime_generation: number | null;
  linked_at: string;
  link_reason: string;
}

export interface WorkCheckpointSummaryV2 {
  checkpoint_id: string;
  step_id: string;
  predecessor_checkpoint_id: string | null;
  summary_markdown: string;
  envelope_sha256: string;
  created_at: string;
}

export interface WorkHandoffSummaryV2 {
  handoff_id: string;
  step_id: string;
  requested_role: string;
  envelope_sha256: string;
  receipt_decision: 'accepted' | 'rejected' | null;
}

export interface WorkReviewDecisionV2 {
  reviewer_actor_id?: string;
  review_decision_id: string;
  run_id?: string;
  proposal_id: string | null;
  decision: 'propose_completion' | 'request_changes' | 'accept' | 'reject';
  task_version: number;
  run_revision: number;
  artifact_set_digest: string;
  note_markdown: string;
  reviewer_actor_class: string;
  created_at: string;
}

export interface WorkTaskDetailV2 {
  observed_run_id?: string | null;
  schema: 'work-graph.task-detail.v2';
  completion_submission_available?: boolean;
  task: WorkTaskDetailHeadV2;
  runs: WorkRunV2[];
  steps: WorkStepV2[];
  dependencies: WorkStepDependencyV2[];
  executions: WorkExecutionLinkSummaryV2[];
  checkpoints: WorkCheckpointSummaryV2[];
  handoffs: WorkHandoffSummaryV2[];
  evidence: WorkArtifactEvidenceV2[];
  reviews: WorkReviewDecisionV2[];
  current_proposal?: WorkCurrentProposalV2 | null;
}

export interface WorkCurrentProposalV2 {
  proposal_id: string;
  run_id: string;
  task_version: number;
  run_revision: number;
  artifact_set_digest: string;
  artifact_evidence_ids: string[];
  note_markdown: string;
  is_current: boolean;
}

export interface WorkEvidenceContentV2 {
  schema: 'work-graph.evidence-content.v2';
  task_head_id: string;
  run_id: string;
  artifact_evidence_id: string;
  artifact_id: string;
  content_kind: string;
  mime_type: string;
  byte_size: number;
  sha256: string;
  content_markdown: string;
}

export type OrchestrationAgentRole = 'planner' | 'implementer' | 'verifier' | 'reviewer';
export interface AgentModelPolicyV1 {
  default_model?: string | null;
  role_models: Partial<Record<OrchestrationAgentRole, string>>;
  fallback_models: string[];
}
export type AgentProfileStatus = 'ready' | 'paused' | 'offline' | 'disabled';
export type AgentAuthorityCeiling =
  | 'read_workspace' | 'write_workspace' | 'elevated' | 'external_publish';
export type ProjectGrantCapability =
  | 'work.create' | 'work.dispatch' | 'work.review' | 'agent.use' | 'project.manage';

export interface AgentProfileV1 {
  schema: 'orchestration.agent-profile.v1';
  profile_id: string;
  display_name: string;
  owner_type: 'space' | 'user';
  owner_user_id: string | null;
  provider: OrchestrationAgentProvider;
  worker_selector: { worker_ids: string[] };
  capabilities: string[];
  allowed_roles: OrchestrationAgentRole[];
  model_policy?: AgentModelPolicyV1;
  max_concurrency: number;
  cost_priority: number;
  status: AgentProfileStatus;
  version: number;
}

export interface AgentGrantV1 {
  schema: 'orchestration.agent-grant.v1';
  grant_id: string;
  profile_id: string;
  scope_type: 'project' | 'work';
  project_id: string;
  task_head_id: string | null;
  allowed_roles: OrchestrationAgentRole[];
  authority_ceiling: AgentAuthorityCeiling;
  expires_at: string | null;
  state: 'active' | 'revoked';
  version: number;
}

export interface ProjectGrantV1 {
  schema: 'orchestration.project-grant.v1';
  project_grant_id: string;
  project_id: string;
  user_id: string;
  capabilities: ProjectGrantCapability[];
  state: 'active' | 'revoked';
  version: number;
}

export interface AssignmentCandidateExplanationV1 {
  profile_id: string;
  provider: OrchestrationAgentProvider;
  eligible: boolean;
  score: number | null;
  selected_worker_id: string | null;
  authorization_scope: 'space' | 'project' | 'work' | null;
  reason_codes: string[];
  selected_model?: string | null;
}

export interface AssignmentExplanationV1 {
  schema: 'orchestration.assignment-explanation.v1';
  selected_profile_id: string | null;
  selected_worker_id: string | null;
  selected_model?: string | null;
  candidates: AssignmentCandidateExplanationV1[];
}

export type WorkStepLeaseState = 'active' | 'released' | 'expired' | 'revoked';

export interface WorkStepLeaseV1 {
  schema: 'orchestration.work-step-lease.v1';
  lease_id: string;
  run_id: string;
  step_id: string;
  attempt_number: number;
  profile_id: string;
  worker_id: string;
  runtime_id: string;
  runtime_generation: number;
  role: OrchestrationAgentRole;
  lease_epoch: number;
  acquired_step_version: number;
  resulting_step_version: number;
  handoff_id: string | null;
  budget_cost_units?: number;
  state: WorkStepLeaseState;
  terminal_reason: string | null;
  version: number;
  issued_at: string;
  expires_at: string;
  job_id?: string | null;
  execution_id?: string | null;
  execution_link_id?: string | null;
  session_id?: string | null;
}

export interface WorkStepLeaseListV1 {
  schema: 'orchestration.work-step-lease-list.v1';
  items: WorkStepLeaseV1[];
}

export interface ReassignmentCandidateV1 {
  profile_id: string;
  display_name: string;
  provider: OrchestrationAgentProvider;
  selected_model?: string | null;
  eligible: boolean;
  score: number | null;
  worker_id: string | null;
  runtime_id: string | null;
  runtime_generation: number | null;
  session_id: string | null;
  authorization_scope: 'space' | 'project' | 'work' | null;
  handoff_id: string | null;
  handoff_sha256: string | null;
  reason_codes: string[];
}

export interface ReassignmentImpactV1 {
  cancel_source_job: boolean;
  preserve_work_step_identity: boolean;
  create_attempt_number: number;
  requires_exact_handoff_ack: boolean;
}

export interface WorkStepReassignmentPreviewV1 {
  schema: 'orchestration.reassignment-preview.v1';
  source_lease_id: string;
  source_lease_version: number;
  step_id: string;
  step_version: number;
  next_attempt_number: number;
  role: OrchestrationAgentRole;
  required_capabilities: string[];
  selected_profile_id: string | null;
  can_reassign: boolean;
  impact: ReassignmentImpactV1;
  candidates: ReassignmentCandidateV1[];
}

export interface WorkStepReadinessV1 {
  step_id: string;
  step_version: number;
  execution_state: WorkExecutionState;
  status: 'ready' | 'waiting' | 'in_progress' | 'terminal' | 'blocked';
  reason_codes: string[];
  blocking_step_ids: string[];
}

export interface WorkRunReadinessV1 {
  schema: 'orchestration.run-readiness.v1';
  run_id: string;
  run_version: number;
  run_state: WorkRunState;
  dispatchable: boolean;
  reason_codes: string[];
  ready_step_ids: string[];
  steps: WorkStepReadinessV1[];
}

export interface WorkRunControlV1 {
  schema: 'orchestration.run-control.v1';
  control_id: string;
  run_id: string;
  state: 'running' | 'paused' | 'cancelled';
  version: number;
  max_attempts?: number | null;
  max_cost_units?: number | null;
  reserved_attempts?: number;
  reserved_cost_units?: number;
  budget_revision?: number;
  last_transition_reason: string | null;
  started_at: string;
  paused_at: string | null;
  resumed_at: string | null;
  cancelled_at: string | null;
}

export interface WorkRunDispatchDecisionV1 {
  selected_model?: string | null;
  step_id: string;
  step_version: number;
  role: OrchestrationAgentRole;
  state: 'dispatched' | 'unassigned';
  selected_profile_id: string | null;
  selected_worker_id: string | null;
  selected_runtime_id: string | null;
  selected_runtime_generation: number | null;
  lease_id: string | null;
  reason_codes: string[];
}

export interface WorkRunDispatchV1 {
  schema: 'orchestration.run-dispatch.v1';
  run_id: string;
  run_version: number;
  control_version: number;
  state: 'idle' | 'blocked' | 'partial' | 'dispatched';
  ready_step_count: number;
  evaluated_step_count: number;
  dispatched_count: number;
  decisions: WorkRunDispatchDecisionV1[];
}
export interface ObjectiveHandoff {
  decision: {
    id: string;
    note: string;
    created_by: string;
    created_at: string;
    kind?: string;
    status?: string;
    target_decision_id?: string | null;
    replaced_by_decision_id?: string | null;
  } | null;
  responsibilities: {
    id: string;
    title: string;
    state: string;
    version: number;
    assignments: { id: string; user_id: string; state: string; checkpoint: string }[];
  }[];
}

export interface ObjectiveHandoffWork {
  task_head_id: string;
  responsibility_id: string;
  title?: string | null;
  execution_state: string;
  review_state: string;
  objective_version: number;
  current_run_id: string | null;
  superseded_by: string | null;
  blocked_reason?: string | null;
  evidence?: { id: string; kind: string; captured_at: string }[];
}
