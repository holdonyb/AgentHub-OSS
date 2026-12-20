import { AgentHubApiError, createAgentHubClient, type FetchLike } from '@agenthub/client-core';
import type { ObjectiveHandoff, ObjectiveHandoffWork, WorkTaskDetailV2 } from '@agenthub/protocol';

export interface NativeUser {
  id: string;
  email: string;
  role: 'owner' | 'admin' | 'operator' | 'viewer';
  created_at?: string;
}

export interface NativeAuthPayload {
  user: NativeUser;
  csrf_token: string;
  space?: {
    space_id: string;
    name: string;
    slug: string;
    mode: string;
    role?: string | null;
  } | null;
}

export type NativeSessionStatus =
  | 'ready'
  | 'queued'
  | 'running'
  | 'needs_reply'
  | 'failed'
  | 'terminated';

export interface NativeSessionControls {
  model?: string;
  approval_mode?: string;
  sandbox_mode?: string;
  permission_mode?: string;
  interaction_bridge?: string;
  effort?: string;
  yolo?: boolean;
  thinking?: boolean;
  agent?: string;
  extra_workspace_dirs?: string[];
  secret_refs?: string[];
  secret_environment?: string;
  secret_namespace?: string;
}

export interface NativeSessionSummary {
  session_id: string;
  title: string;
  backend: string;
  worker_id: string;
  session_role?: 'primary' | 'subagent';
  parent_session_id?: string | null;
  subagent_role?: string | null;
  status: NativeSessionStatus;
  last_activity_at: string | null;
  updated_at?: string | null;
  execution_status?: 'unknown' | 'idle' | 'queued' | 'running' | 'waiting_input' | 'failed' | 'terminated';
  execution_status_observed_at?: string | null;
  attention_status?: 'none' | 'unseen' | 'seen';
  attention_reason?: '' | 'completion' | 'approval' | 'failure';
  project_name?: string;
  workspace_root?: string;
  namespace?: string;
  latest_session_id?: string | null;
  activity_summary?: string;
  last_message?: string;
  controls?: NativeSessionControls;
  runtime_metadata?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
  archived_at?: string | null;
}

export interface NativeSessionStartInput {
  worker_id: string;
  backend: string;
  workspace_root: string;
  project_name?: string;
  namespace?: string;
  prompt: string;
  title?: string;
  controls?: NativeSessionControls;
}

export interface NativeSessionForkInput {
  worker_id?: string;
  backend?: string;
  workspace_root?: string;
  project_name?: string;
  namespace?: string;
  prompt: string;
  title?: string;
  controls?: NativeSessionControls;
}

export interface NativeSessionBtwInput {
  prompt: string;
  title?: string;
  controls?: NativeSessionControls;
}

export interface NativeTimelineItem {
  session_id: string;
  seq: number;
  item_type:
    | 'user_message'
    | 'assistant_message'
    | 'reasoning'
    | 'tool_call'
    | 'todo'
    | 'goal'
    | 'error'
    | 'compaction';
  role: 'user' | 'assistant' | 'system' | 'tool' | null;
  text: string;
  tool_call_id: string | null;
  tool_name: string | null;
  status: 'started' | 'running' | 'completed' | 'failed' | null;
  payload: Record<string, unknown>;
  created_at: string;
  updated_at?: string;
}

export type NativePermissionAction = 'allow' | 'deny' | 'answer' | 'edit_and_allow';

export interface NativePermission {
  permission_id: string;
  session_id: string;
  worker_id: string;
  backend: string;
  kind:
    | 'tool'
    | 'tool_approval'
    | 'command_approval'
    | 'plan'
    | 'plan_exit'
    | 'question'
    | 'mode'
    | 'other';
  title: string;
  description: string;
  detail: Record<string, unknown>;
  actions: Record<string, unknown>;
  status: 'pending' | 'allowed' | 'denied' | 'answered' | 'expired';
  response: Record<string, unknown>;
  created_at: string;
  resolved_at: string | null;
}

export interface NativeJob {
  job_id: string;
  kind: string;
  target_session_id: string | null;
  worker_id: string | null;
  backend: string | null;
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled';
  queue_reason?: string | null;
  queue_reason_text?: string | null;
  error_text: string | null;
  result_text?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface NativeNotificationRecord {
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

export interface NativeNotificationTransitionPayload {
  notification: NativeNotificationRecord;
  claimed: boolean;
}

export interface NativeSessionAttachmentInput {
  filename: string;
  content_type: string;
  data_base64: string;
}

export interface NativeVoiceTranscribeInput {
  filename: string;
  content_type: string;
  data_base64: string;
  language?: string;
  duration_ms?: number;
  chunk_count?: number;
}

export interface NativeVoiceTranscribePayload {
  text: string;
  diagnostics: Record<string, unknown>;
}

export interface NativeTimelinePayload {
  items: NativeTimelineItem[];
  has_more: boolean;
  next_after_seq?: number;
  next_after_cursor?: string;
}

export interface NativeInboxSyncInput {
  archived?: boolean;
  include_archived?: boolean;
  cursor?: string;
  updated_after?: string;
  session_after?: string;
  known_acl_token?: string;
  limit?: number;
  signal?: AbortSignal;
}

export interface NativeInboxSyncPayload {
  archived: boolean;
  cursor: string;
  has_more?: boolean;
  items: NativeSessionSummary[];
  sessions?: NativeSessionSummary[];
  removed_session_ids: string[];
  authorized_session_ids?: string[] | null;
  authorized_session_ids_omitted?: boolean;
  acl_token?: string;
  stream_cursor?: string;
  next_updated_after?: string | null;
  next_session_after?: string | null;
  server_time?: string | null;
}

export type InboxSyncOut = NativeInboxSyncPayload;

export interface NativeSessionSyncPayload {
  session: NativeSessionSummary;
  items: NativeTimelineItem[];
  jobs: NativeJob[];
  next_after_seq?: number;
  next_after_cursor?: string;
  has_more: boolean;
}

export type NativeWorkspacePreviewCapability =
  | 'directory'
  | 'text'
  | 'markdown'
  | 'image'
  | 'audio'
  | 'video'
  | 'download';

export interface NativeWorkspaceFileEntry {
  name: string;
  path: string;
  kind: 'directory' | 'file';
  content_type?: string | null;
  extension?: string | null;
  preview_capability?: NativeWorkspacePreviewCapability;
  is_editable?: boolean;
  size_bytes?: number | null;
  modified_at?: string | null;
}

export interface NativeWorkspaceFileListResult {
  path: string;
  workspace_root?: string;
  entries: NativeWorkspaceFileEntry[];
  truncated?: boolean;
}

export interface NativeWorkspaceFileReadResult {
  path: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  truncated: boolean;
  modified_at?: string | null;
  preview_kind?: 'text' | 'image' | 'audio' | 'video' | 'download';
  downloadable?: boolean;
  is_editable?: boolean;
  data_base64?: string;
  text?: string;
}

export interface NativeWorkspaceFileTransfer {
  transfer_id: string;
  worker_id: string;
  workspace_root: string;
  path: string;
  direction: 'download' | 'upload';
  status: 'queued' | 'uploading' | 'awaiting_upload' | 'ready' | 'failed' | 'expired';
  filename: string;
  content_type: string;
  size_bytes: number | null;
  sha256: string;
  expires_at: string;
  content_url: string;
}

export interface NativeWorkspaceFileDownloadTicket {
  download_url: string;
  expires_at: number;
}

export interface NativeWorkspaceTargetInput {
  worker_id: string;
  workspace_root: string;
}

export interface NativeTimelinePageOptions {
  beforeCreatedAt?: string;
  beforeSeq?: number;
  limit?: number;
}

export type NativeTaskStatus =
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

export interface NativeTaskSummary {
  task_id: string;
  title: string;
  brief_markdown: string;
  success_criteria_markdown: string;
  status: NativeTaskStatus;
  priority: number;
  target_worker_id: string | null;
  backend: string | null;
  workspace_root: string | null;
  latest_session_id?: string | null;
  artifact_count: number;
  created_at: string;
  updated_at: string;
}

export interface NativeTaskArtifact {
  artifact_id: string;
  kind: string;
  title: string;
  path: string | null;
  content_markdown: string | null;
  created_at: string;
}

export interface NativeTaskExecution {
  execution_id: string;
  attempt_number: number;
  kind: string;
  status: string;
  updated_at: string;
}

export interface NativeTaskDetail {
  task: NativeTaskSummary;
  artifacts: NativeTaskArtifact[];
  executions: NativeTaskExecution[];
}

export type NativeTaskTemplateKey =
  | 'fix_bug'
  | 'implement_feature'
  | 'code_review'
  | 'release_assistant';

export type NativeTaskAuthorityPreset = 'read_only' | 'code_fix' | 'feature' | 'review_only';

export type NativeTaskReviewAction =
  | 'accept'
  | 'reject'
  | 'archive'
  | 'restore'
  | 'request_changes';

export interface NativeTaskCreateInput {
  title: string;
  brief_markdown: string;
  success_criteria_markdown: string;
  target_worker_id: string | null;
  backend: string | null;
  workspace_root: string | null;
  namespace: string;
  priority: number;
  template_key: NativeTaskTemplateKey;
  authority_preset: NativeTaskAuthorityPreset;
  relevant_paths: string[];
  submit: boolean;
}

export interface NativeTaskReviewInput {
  action: NativeTaskReviewAction;
  note_markdown: string;
}

export interface NativeTaskMutationPayload {
  task: NativeTaskSummary;
  job?: NativeJob;
}

export type NativeWorkerStatus = 'registered' | 'online' | 'degraded' | 'offline';

export interface NativeWorkerSummary {
  worker_id: string;
  machine_name: string;
  os: string;
  connection_mode?: string;
  transport_state?: string;
  worker_version?: string | null;
  reachable_backends: string[];
  workspace_roots?: string[];
  capabilities: Record<string, unknown>;
  status: NativeWorkerStatus;
  last_heartbeat_at: string | null;
  runtime_settings?: NativeWorkerRuntimeDefaults;
}

export interface NativeUserPreferences {
  locale: 'zh-CN' | 'zh-TW' | 'en-US';
  theme_mode: 'dark' | 'light';
  voice_mode: 'streaming' | 'standard';
  voice_language: string;
  quick_replies: string[];
}

export interface NativeWorkerRuntimeDefaults {
  max_concurrent_jobs: number;
  job_poll_interval_seconds: number;
  heartbeat_interval_seconds: number;
}

export interface NativeSettings {
  features?: { organization_enabled?: boolean };
  preferences: NativeUserPreferences;
  worker_runtime_defaults: NativeWorkerRuntimeDefaults;
  options: Record<string, unknown>;
  limits: Record<string, unknown>;
}

export interface NativeProviderSnapshot {
  worker_id: string;
  backend: string;
  status: 'ready' | 'loading' | 'unavailable' | 'error' | string;
  auth_status: 'ready' | 'auth_required' | 'handoff_required' | 'unknown' | string;
  models: Array<Record<string, unknown>>;
  modes: Array<Record<string, unknown>>;
  features: Record<string, unknown>;
  diagnostics: Record<string, unknown>;
  fetched_at: string;
  updated_at: string;
}

export interface NativeReleaseMetadata {
  version: string | null;
  publishedAt: string | null;
  releaseUrl: string;
  downloadUrl: string;
  source: 'github' | 'server';
}

export interface NativeHostedStatus {
  enabled: boolean;
  registration_enabled: boolean;
  cloud_enabled: boolean;
  verification_required: boolean;
  username_registration?: boolean;
}

export type NativeRegistrationInput =
  | { email: string; password: string; code?: string }
  | { username: string; password: string };

export interface NativeRegistrationReceipt {
  resend_after_seconds: number | null;
}

const HOSTED_AUTH_PATH = '/api/auth/hosted';
const REGISTRATION_REQUEST_PATH = '/api/auth/register/request';
const REGISTRATION_PATH = '/api/auth/register';
const ACCOUNT_ACTION_PATHS = new Set([
  '/api/auth/login',
  '/api/auth/logout',
  HOSTED_AUTH_PATH,
  REGISTRATION_REQUEST_PATH,
  REGISTRATION_PATH,
]);

function normalizeHostedStatus(payload: unknown): NativeHostedStatus {
  const record = payload && typeof payload === 'object' ? payload as Record<string, unknown> : {};
  const enabled = record.enabled === true;
  return {
    enabled,
    registration_enabled: enabled && record.registration_enabled === true,
    cloud_enabled: enabled && record.cloud_enabled === true,
    verification_required: record.verification_required !== false,
    ...(enabled && record.username_registration === true && record.verification_required === false
      ? { username_registration: true } : {}),
  };
}

function normalizeRegistrationReceipt(payload: unknown): NativeRegistrationReceipt {
  const seconds = payload && typeof payload === 'object'
    ? (payload as { resend_after_seconds?: unknown }).resend_after_seconds
    : null;
  return {
    resend_after_seconds: typeof seconds === 'number' && Number.isFinite(seconds) && seconds > 0 ? seconds : null,
  };
}

export const NATIVE_ANDROID_APK_PATH = '/downloads/agenthub-native-android-release.apk';
export const SERVER_RELEASE_MANIFEST_PATH = '/downloads/desktop/desktop-updates-manifest.json';
export const AGENTHUB_LATEST_RELEASE_URL = 'https://github.com/holdonyb/AgentHub-OSS/releases/latest';
const AGENTHUB_GITHUB_LATEST_RELEASE_API =
  'https://api.github.com/repos/holdonyb/AgentHub-OSS/releases/latest';

interface ServerReleaseManifestPayload {
  version?: unknown;
  tag?: unknown;
  published_at?: unknown;
}

interface GitHubReleaseAsset {
  name?: unknown;
  browser_download_url?: unknown;
}

interface GitHubReleasePayload {
  tag_name?: unknown;
  html_url?: unknown;
  published_at?: unknown;
  assets?: unknown;
}

function releaseFallback(downloadUrl: string): NativeReleaseMetadata {
  return {
    version: null,
    publishedAt: null,
    releaseUrl: AGENTHUB_LATEST_RELEASE_URL,
    downloadUrl,
    source: 'server',
  };
}

function asNonEmptyString(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function extractHttpServerOrigin(url: string | undefined): string | null {
  if (!url || !/^https?:\/\//i.test(url.trim())) return null;
  try {
    const parsed = new URL(url.trim());
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

function normalizeReleaseTag(rawVersion: string | null): string | null {
  if (!rawVersion) return null;
  const trimmed = rawVersion.trim();
  if (!/^v?\d+\.\d+\.\d+/i.test(trimmed)) return null;
  return /^v/i.test(trimmed) ? `v${trimmed.slice(1)}` : `v${trimmed}`;
}

export async function getLatestReleaseMetadata(
  fetcher?: FetchLike,
  serverDownloadUrl?: string,
): Promise<NativeReleaseMetadata> {
  const request: FetchLike = fetcher ?? ((input, init) => globalThis.fetch(input, init));
  const fallbackDownloadUrl = serverDownloadUrl ?? NATIVE_ANDROID_APK_PATH;
  const serverOrigin = extractHttpServerOrigin(serverDownloadUrl);
  if (serverOrigin) {
    try {
      const manifestResponse = await request(`${serverOrigin}${SERVER_RELEASE_MANIFEST_PATH}`, {
        headers: { Accept: 'application/json' },
      });
      if (manifestResponse.ok) {
        const payload = await manifestResponse.json() as ServerReleaseManifestPayload;
        const normalizedVer = normalizeReleaseTag(
          asNonEmptyString(payload.tag) ?? asNonEmptyString(payload.version),
        );
        if (normalizedVer) {
          return {
            version: normalizedVer,
            publishedAt: asNonEmptyString(payload.published_at),
            releaseUrl: `${serverOrigin}/updates/`,
            downloadUrl: fallbackDownloadUrl,
            source: 'server',
          };
        }
      }
    } catch {
      // Fall through to GitHub release API when server manifest is unavailable.
    }
  }
  try {
    const response = await request(AGENTHUB_GITHUB_LATEST_RELEASE_API, {
      headers: { Accept: 'application/vnd.github+json' },
    });
    if (!response.ok) return releaseFallback(fallbackDownloadUrl);
    const payload = await response.json() as GitHubReleasePayload;
    const assets = Array.isArray(payload.assets) ? payload.assets as GitHubReleaseAsset[] : [];
    void assets;
    return {
      version: asNonEmptyString(payload.tag_name),
      publishedAt: asNonEmptyString(payload.published_at),
      releaseUrl: asNonEmptyString(payload.html_url) ?? AGENTHUB_LATEST_RELEASE_URL,
      downloadUrl: fallbackDownloadUrl,
      source: 'github',
    };
  } catch {
    return releaseFallback(fallbackDownloadUrl);
  }
}

export interface NativePushDeviceInput {
  device_id: string;
  platform: 'android' | 'ios';
  transport: 'expo';
  push_token: string;
  app_version: string;
}

export interface NativePushDevice {
  device_id: string;
  platform: 'android' | 'ios';
  transport: 'expo';
  app_version: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
  last_seen_at: string;
}

export interface NativeListPayload<T> {
  items: T[];
}

export interface NativeTeamObjective {
  id: string;
  title: string;
  description: string;
  criteria: string[];
  state: string;
}

export interface NativeTeamObjectiveDetail extends NativeTeamObjective {
  content_version: number;
  handoff?: ObjectiveHandoff;
  work: ObjectiveHandoffWork[];
}

export interface NativeTeamResponsibility {
  id: string;
  title: string;
  description: string;
  state: string;
  version: number;
  assignments: { id: string; user_id: string; state: string; checkpoint: string }[];
}

export interface NativeTeamOverview {
  settings: { purpose: string; state: string };
  objectives: NativeTeamObjective[];
  responsibilities: NativeTeamResponsibility[];
  members: { user_id: string; label: string; role: string }[];
}

export interface NativeSharedSession {
  id: string;
  kind: 'native' | 'assistant';
  title: string;
  shared: boolean;
  automatic?: boolean;
}

export interface NativeSharedSessions {
  enabled: boolean;
  sessions: NativeSharedSession[];
}

export interface NativeSharedSessionItem {
  seq: number;
  role?: string | null;
  item_type: string;
  text: string;
  answer?: string;
  tool_name?: string | null;
  error?: string;
  payload?: unknown;
  tools?: unknown;
}

export interface NativeSharedSessionPage {
  items: NativeSharedSessionItem[];
  next_after: number;
  has_more: boolean;
}

export interface NativeCloudTurn {
  turn_id: string;
  request_key: string;
  text: string;
  answer: string;
  error?: string | null;
  context_available?: boolean;
  status: 'processing' | 'completed' | 'failed' | 'cancelled';
  inference?: { source?: { model?: string; cloud_runtime?: unknown } } | null;
}

export interface NativeCloudThreadSummary {
  thread_id: string;
  title: string;
}

export interface NativeCloudThread extends NativeCloudThreadSummary {
  turns: NativeCloudTurn[];
}

export interface NativeCloudRuntime {
  enabled: boolean;
  lease: { lifecycle_state: string; idle_deadline?: string | null; retention_deadline?: string | null } | null;
}

export interface NativeCloudUsage {
  turns_used: number;
  turn_limit: number;
}

export interface NativeCloudApi {
  listCloudThreads(signal?: AbortSignal): Promise<{ threads: NativeCloudThreadSummary[] }>;
  getCloudThread(threadId: string, signal?: AbortSignal): Promise<NativeCloudThread>;
  createCloudThread(title: string, csrfToken: string): Promise<NativeCloudThreadSummary>;
  sendCloudTurn(threadId: string, text: string, requestKey: string, csrfToken: string): Promise<NativeCloudThread>;
  getCloudRuntime(signal?: AbortSignal): Promise<NativeCloudRuntime>;
  stopCloudRuntime(csrfToken: string): Promise<NativeCloudRuntime>;
  getCloudUsage(signal?: AbortSignal): Promise<NativeCloudUsage>;
}

export interface MobileApi extends NativeCloudApi {
  getTeamOverview(signal?: AbortSignal): Promise<NativeTeamOverview>;
  getTeamObjective(objectiveId: string, signal?: AbortSignal): Promise<NativeTeamObjectiveDetail>;
  getTeamWork(taskId: string, signal?: AbortSignal, runId?: string): Promise<WorkTaskDetailV2>;
  decideTeamWork(proposalId: string, payload: {
    mutation_id: string; expected_task_version: number; expected_run_revision: number;
    decision: 'accept' | 'reject'; note_markdown: string;
  }, csrfToken: string): Promise<{ review_state: string }>;
  getTeamEvidence(taskId: string, evidenceId: string, signal?: AbortSignal): Promise<{ content_markdown: string }>;
  getTeamSessions(objectiveId: string, signal?: AbortSignal): Promise<NativeSharedSessions>;
  getTeamSessionPage(objectiveId: string, session: NativeSharedSession, after?: number, signal?: AbortSignal): Promise<NativeSharedSessionPage>;
  acceptTeamAssignment(assignmentId: string, payload: { expected_version: number; request_key: string }, csrfToken: string): Promise<unknown>;
  login(email: string, password: string): Promise<NativeAuthPayload>;
  getHostedStatus(signal?: AbortSignal): Promise<NativeHostedStatus>;
  requestRegistrationCode(email: string): Promise<NativeRegistrationReceipt>;
  register(input: NativeRegistrationInput): Promise<NativeAuthPayload>;
  me(): Promise<NativeAuthPayload>;
  logout(csrfToken: string, deviceId?: string): Promise<{ ok: boolean }>;
  listSessions(input?: { archived?: boolean; include_subagents?: boolean }): Promise<NativeListPayload<NativeSessionSummary>>;
  getInboxSync(input?: NativeInboxSyncInput): Promise<NativeInboxSyncPayload>;
  syncInbox?(input?: NativeInboxSyncInput): Promise<NativeInboxSyncPayload>;
  getSyncScopeKey?(): string;
  startSession(payload: NativeSessionStartInput, csrfToken: string): Promise<{ job: NativeJob }>;
  getSession(sessionId: string): Promise<{ session: NativeSessionSummary }>;
  getSessionTimeline(
    sessionId: string,
    options?: NativeTimelinePageOptions,
  ): Promise<NativeTimelinePayload>;
  getSessionSync(sessionId: string): Promise<NativeSessionSyncPayload>;
  listPermissions(
    sessionId?: string,
    status?: NativePermission['status'],
  ): Promise<NativeListPayload<NativePermission>>;
  listJobs(sessionId?: string): Promise<NativeListPayload<NativeJob>>;
  getJob(jobId: string): Promise<{ job: NativeJob }>;
  listNotifications(): Promise<NativeListPayload<NativeNotificationRecord>>;
  markNotificationDelivered(
    notificationId: string,
    csrfToken: string,
  ): Promise<NativeNotificationTransitionPayload>;
  markNotificationRead(
    notificationId: string,
    csrfToken: string,
  ): Promise<NativeNotificationTransitionPayload>;
  markAllNotificationsRead(csrfToken: string): Promise<{ updated: number }>;
  dismissNotification(
    notificationId: string,
    csrfToken: string,
  ): Promise<NativeNotificationTransitionPayload>;
  upsertPushDevice(
    payload: NativePushDeviceInput,
    csrfToken: string,
  ): Promise<{ device: NativePushDevice }>;
  revokePushDevice(deviceId: string, csrfToken: string): Promise<{ revoked: boolean }>;
  sendSessionInput(
    sessionId: string,
    payload: {
      prompt: string;
      reply_mode?: 'direct' | 'plan';
      allow_subagent_override?: boolean;
      attachments?: NativeSessionAttachmentInput[];
    },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  transcribeVoice(
    payload: NativeVoiceTranscribeInput,
    csrfToken: string,
  ): Promise<NativeVoiceTranscribePayload>;
  respondPermission(
    permissionId: string,
    action: NativePermissionAction,
    response: Record<string, unknown>,
    csrfToken: string,
  ): Promise<{ permission: NativePermission }>;
  terminateSession(
    sessionId: string,
    csrfToken: string,
  ): Promise<{ session: NativeSessionSummary }>;
  forkSession(
    sessionId: string,
    payload: NativeSessionForkInput,
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  askSessionBtw(
    sessionId: string,
    payload: NativeSessionBtwInput,
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  renameSession(
    sessionId: string,
    title: string,
    csrfToken: string,
  ): Promise<{ session: NativeSessionSummary }>;
  updateSessionControls(
    sessionId: string,
    controls: NativeSessionControls,
    csrfToken: string,
  ): Promise<{ session: NativeSessionSummary }>;
  archiveSession(sessionId: string, csrfToken: string): Promise<{ session: NativeSessionSummary }>;
  unarchiveSession(sessionId: string, csrfToken: string): Promise<{ session: NativeSessionSummary }>;
  listSessionFiles(
    sessionId: string,
    payload: { path: string },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  searchSessionFiles(
    sessionId: string,
    payload: { path: string; query: string; max_results?: number; include_hidden?: boolean },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  createWorkspaceFileTransfer(
    payload: { worker_id: string; workspace_root: string; path: string; reveal_sensitive?: boolean },
    csrfToken: string,
  ): Promise<{ transfer: NativeWorkspaceFileTransfer; job: NativeJob }>;
  getWorkspaceFileTransfer(transferId: string): Promise<{ transfer: NativeWorkspaceFileTransfer }>;
  createWorkspaceFileDownloadTicket(
    transferId: string,
    csrfToken: string,
  ): Promise<NativeWorkspaceFileDownloadTicket>;
  readSessionFile(
    sessionId: string,
    payload: { path: string; max_bytes?: number },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  writeSessionFile(
    sessionId: string,
    payload: { path: string; text: string; expected_modified_at?: string | null },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  uploadSessionFile(
    sessionId: string,
    payload: {
      path: string;
      filename: string;
      content_type: string;
      data_base64: string;
      overwrite: boolean;
    },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  createSessionFile(
    sessionId: string,
    payload: { path: string; text: string; overwrite: boolean },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  mkdirSessionDirectory(
    sessionId: string,
    payload: { path: string },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  renameSessionFile(
    sessionId: string,
    payload: { path: string; new_path: string; expected_modified_at?: string | null },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  listWorkspaceFiles(
    payload: NativeWorkspaceTargetInput & { path: string },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  searchWorkspaceFiles(
    payload: NativeWorkspaceTargetInput & { path: string; query: string; max_results: number; include_hidden: boolean },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  readWorkspaceFile(
    payload: NativeWorkspaceTargetInput & { path: string; max_bytes: number; reveal_sensitive?: boolean },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  writeWorkspaceFile(
    payload: NativeWorkspaceTargetInput & { path: string; text: string; expected_modified_at?: string | null },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  uploadWorkspaceFile(
    payload: NativeWorkspaceTargetInput & { path: string; filename: string; content_type: string; data_base64: string; overwrite: boolean },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  createWorkspaceFile(
    payload: NativeWorkspaceTargetInput & { path: string; text: string; overwrite: boolean },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  mkdirWorkspaceDirectory(
    payload: NativeWorkspaceTargetInput & { path: string },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  renameWorkspaceFile(
    payload: NativeWorkspaceTargetInput & { path: string; new_path: string; expected_modified_at?: string | null },
    csrfToken: string,
  ): Promise<{ job: NativeJob }>;
  listTasks(status?: NativeTaskStatus, archived?: boolean): Promise<NativeListPayload<NativeTaskSummary>>;
  getTask(taskId: string): Promise<NativeTaskDetail>;
  createTask(
    payload: NativeTaskCreateInput,
    csrfToken: string,
  ): Promise<NativeTaskMutationPayload>;
  reviewTask(
    taskId: string,
    payload: NativeTaskReviewInput,
    csrfToken: string,
  ): Promise<NativeTaskMutationPayload>;
  listWorkers(): Promise<NativeListPayload<NativeWorkerSummary>>;
  listProviderSnapshots(): Promise<NativeListPayload<NativeProviderSnapshot>>;
  loginProvider(workerId: string, backend: string, csrfToken: string): Promise<{ job: NativeJob }>;
  logoutProvider(workerId: string, backend: string, csrfToken: string): Promise<{ job: NativeJob }>;
  getSettings(): Promise<NativeSettings>;
  patchPreferences(
    payload: Partial<NativeUserPreferences>,
    csrfToken: string,
  ): Promise<{ preferences: NativeUserPreferences }>;
  getLatestRelease(): Promise<NativeReleaseMetadata>;
}

export function resolveAbsoluteServerUrl(baseUrl: string, path: string): string {
  if (typeof path !== 'string' || !path.startsWith('/') || path.startsWith('//')) {
    throw new Error('无效的服务器资源路径');
  }
  const baseOrigin = new URL(baseUrl).origin;
  const resolved = new URL(path, `${baseOrigin}/`);
  if (resolved.origin !== baseOrigin) {
    throw new Error('服务器资源地址与当前站点不一致');
  }
  return resolved.toString();
}

export function createMobileApi(baseUrl: string, fetcher?: FetchLike, initialSpaceId?: string | null): MobileApi {
  // Undefined is the legacy server contract; null explicitly has no accessible Space.
  let spaceId = initialSpaceId;
  let activeUserId = '';
  let authEpoch = 0;
  const fetchTransport: FetchLike = fetcher ?? ((input, init) => globalThis.fetch(input, init));
  const transport: FetchLike = async (input, init) => {
    try {
      return await fetchTransport(input, init);
    } catch (error) {
      if (error instanceof Error && error.name === 'AbortError') throw error;
      throw new Error('无法连接服务器，请检查网络或服务器地址后重试。');
    }
  };
  const client = createAgentHubClient({ baseUrl, fetcher: (input, init) => {
    const path = new URL(String(input), baseUrl).pathname;
    const accountAction = ACCOUNT_ACTION_PATHS.has(path);
    if (!accountAction && path !== '/api/auth/me' && spaceId === null) {
      return Promise.reject(new AgentHubApiError({ status: 403, code: 'SPACE_REQUIRED',
        message: '当前没有可访问的空间。请在网页端创建或加入空间后重新登录。' }));
    }
    if (accountAction || !spaceId) return transport(input, init);
    const headers = new Headers(init?.headers);
    headers.set('X-AgentHub-Space', spaceId);
    return transport(input, { ...init, headers });
  } });
  const bindAuth = (auth: NativeAuthPayload): NativeAuthPayload => {
    activeUserId = auth.user?.id ?? '';
    if (auth.space === null) {
      spaceId = null;
      throw new AgentHubApiError({ status: 403, code: 'SPACE_REQUIRED',
        message: '当前没有可访问的空间。请在网页端创建或加入空间后重新登录。' });
    }
    if (spaceId && auth.space?.space_id !== spaceId) {
      spaceId = null;
      throw new AgentHubApiError({ status: 409, code: 'SPACE_MISMATCH',
        message: '当前空间已发生变化。请重新登录并确认访问范围。' });
    }
    if (auth.space === undefined) return auth;
    spaceId = auth.space.space_id;
    const role = auth.space.role;
    return { ...auth, user: { ...auth.user, role: role === 'owner' || role === 'admin' || role === 'operator' ? role : 'viewer' } };
  };
  const assistantThreads = '/api/assistant/threads';
  const cloudRuntime = '/api/assistant/cloud-runtime';
  const sessionPath = (sessionId: string) => `/api/sessions/${encodeURIComponent(sessionId)}`;
  const absoluteServerUrl = (path: string) => resolveAbsoluteServerUrl(baseUrl, path);
  const nativeAndroidApkUrl = absoluteServerUrl(NATIVE_ANDROID_APK_PATH);
  return {
    listCloudThreads: (signal) => client.get<{ threads: NativeCloudThreadSummary[] }>(assistantThreads, { signal }),
    getCloudThread: (id, signal) => client.get<NativeCloudThread>(assistantThreads + '/' + encodeURIComponent(id), { signal }),
    createCloudThread: (title, csrfToken) => client.post<NativeCloudThreadSummary>(assistantThreads, { title }, { csrfToken }),
    sendCloudTurn: (id, text, requestKey, csrfToken) => client.post<NativeCloudThread>(
      assistantThreads + '/' + encodeURIComponent(id) + '/turns',
      { request_key: requestKey, text, allow_dispatch: false, cloud_runtime: { profile: 'default' } },
      { csrfToken },
    ),
    getCloudRuntime: (signal) => client.get<NativeCloudRuntime>(cloudRuntime, { signal }),
    stopCloudRuntime: async (csrfToken) => {
      const { lease } = await client.post<Pick<NativeCloudRuntime, 'lease'>>(cloudRuntime + '/stop', { profile: 'default' }, { csrfToken });
      return { enabled: true, lease };
    },
    getCloudUsage: (signal) => client.get<NativeCloudUsage>('/api/auth/usage', { signal }),
    getTeamOverview: (signal) => client.get<NativeTeamOverview>('/api/organization', { signal }),
    getTeamObjective: (objectiveId, signal) => client.get<NativeTeamObjectiveDetail>(
      `/api/organization/objectives/${encodeURIComponent(objectiveId)}`, { signal }),
    getTeamWork: (taskId, signal, runId) => client.get<WorkTaskDetailV2>(
      `/api/work-graph/v2/tasks/${encodeURIComponent(taskId)}` + (runId ? `?run_id=${encodeURIComponent(runId)}` : ''), { signal }),
    decideTeamWork: (proposalId, payload, csrfToken) => client.post<{ review_state: string }>(
      `/api/work-graph/v2/reviews/${encodeURIComponent(proposalId)}/decision`, payload, { csrfToken }),
    getTeamEvidence: (taskId, evidenceId, signal) => client.get<{ content_markdown: string }>(
      `/api/work-graph/v2/tasks/${encodeURIComponent(taskId)}/evidence/${encodeURIComponent(evidenceId)}/content`, { signal }),
    getTeamSessions: (objectiveId, signal) => client.get<NativeSharedSessions>(
      `/api/organization/objectives/${encodeURIComponent(objectiveId)}/sessions`, { signal }),
    getTeamSessionPage: (objectiveId, session, after = -1, signal) => client.get<NativeSharedSessionPage>(
      `/api/organization/objectives/${encodeURIComponent(objectiveId)}/sessions/${encodeURIComponent(session.kind)}/${encodeURIComponent(session.id)}?after=${after}&limit=50`, { signal }),
    acceptTeamAssignment: (assignmentId, payload, csrfToken) => client.post<unknown>(
      `/api/organization/assignments/${encodeURIComponent(assignmentId)}/accept`, payload, { csrfToken }),
    login: async (email, password) => {
      authEpoch += 1;
      spaceId = undefined;
      activeUserId = '';
      const body = email.includes('@') ? { email, password } : { username: email, password };
      return bindAuth(await client.post<NativeAuthPayload>('/api/auth/login', body));
    },
    getHostedStatus: async (signal) => {
      try {
        return normalizeHostedStatus(
          await client.get<unknown>(HOSTED_AUTH_PATH, signal ? { signal } : undefined),
        );
      } catch (error) {
        if (error instanceof AgentHubApiError && [404, 405, 410, 501].includes(error.status)) {
          return normalizeHostedStatus(null);
        }
        throw error;
      }
    },
    requestRegistrationCode: async (email) =>
      normalizeRegistrationReceipt(await client.post<unknown>(REGISTRATION_REQUEST_PATH, { email })),
    register: async (input) => {
      authEpoch += 1;
      spaceId = undefined;
      activeUserId = '';
      return bindAuth(await client.post<NativeAuthPayload>(
        REGISTRATION_PATH,
        'username' in input
          ? { username: input.username, password: input.password }
          : { email: input.email, password: input.password, ...(input.code ? { code: input.code } : {}) },
      ));
    },
    me: async () => bindAuth(await client.get<NativeAuthPayload>('/api/auth/me')),
    logout: async (csrfToken, deviceId) => {
      try {
        return await client.post<{ ok: boolean }>(
          '/api/auth/logout',
          deviceId ? { device_id: deviceId } : {},
          { csrfToken },
        );
      } finally {
        authEpoch += 1;
        spaceId = undefined;
        activeUserId = '';
      }
    },
    listSessions: (input) => {
      const query = [
        ...(input?.archived ? ['archived=true'] : []),
        ...(input?.include_subagents ? ['include_subagents=true'] : []),
      ];
      return client.get<NativeListPayload<NativeSessionSummary>>(
        `/api/sessions${query.length > 0 ? `?${query.join('&')}` : ''}`,
      );
    },
    getInboxSync: (input = {}) => {
      const query = [
        ...(input.archived ? ['archived=true'] : []),
        ...(input.include_archived ? ['include_archived=true'] : []),
        ...(input.cursor ? [`cursor=${encodeURIComponent(input.cursor)}`] : []),
        ...(input.updated_after ? [`updated_after=${encodeURIComponent(input.updated_after)}`] : []),
        ...(input.session_after ? [`session_after=${encodeURIComponent(input.session_after)}`] : []),
        ...(input.known_acl_token ? [`known_acl_token=${encodeURIComponent(input.known_acl_token)}`] : []),
        ...(typeof input.limit === 'number' ? [`limit=${encodeURIComponent(String(input.limit))}`] : []),
      ];
      return client.get<NativeInboxSyncPayload>(
        `/api/sync/inbox${query.length > 0 ? `?${query.join('&')}` : ''}`,
        input.signal ? { signal: input.signal } : undefined,
      );
    },
    syncInbox: (input = {}) => {
      const query = [
        ...(input.archived ? ['archived=true'] : []),
        ...(input.include_archived ? ['include_archived=true'] : []),
        ...(input.cursor ? [`cursor=${encodeURIComponent(input.cursor)}`] : []),
        ...(input.updated_after ? [`updated_after=${encodeURIComponent(input.updated_after)}`] : []),
        ...(input.session_after ? [`session_after=${encodeURIComponent(input.session_after)}`] : []),
        ...(input.known_acl_token ? [`known_acl_token=${encodeURIComponent(input.known_acl_token)}`] : []),
        ...(typeof input.limit === 'number' ? [`limit=${encodeURIComponent(String(input.limit))}`] : []),
      ];
      return client.get<NativeInboxSyncPayload>(
        `/api/sync/inbox${query.length > 0 ? `?${query.join('&')}` : ''}`,
        input.signal ? { signal: input.signal } : undefined,
      );
    },
    getSyncScopeKey: () => `${baseUrl}|${activeUserId}|${spaceId ?? ''}|${authEpoch}`,
    startSession: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/sessions/start', payload, { csrfToken }),
    getSession: (sessionId) =>
      client.get<{ session: NativeSessionSummary }>(sessionPath(sessionId)),
    getSessionTimeline: (sessionId, options = {}) => {
      const query = [
        `limit=${encodeURIComponent(String(options.limit ?? 100))}`,
        ...(options.beforeCreatedAt
          ? [`before_created_at=${encodeURIComponent(options.beforeCreatedAt)}`]
          : []),
        ...(typeof options.beforeSeq === 'number'
          ? [`before_seq=${encodeURIComponent(String(options.beforeSeq))}`]
          : []),
      ].join('&');
      return client.get<NativeTimelinePayload>(`${sessionPath(sessionId)}/timeline?${query}`);
    },
    getSessionSync: (sessionId) =>
      client.get<NativeSessionSyncPayload>(
        `/api/sync/session/${encodeURIComponent(sessionId)}?limit=200`,
      ),
    listPermissions: (sessionId, status = 'pending') =>
      client.get<NativeListPayload<NativePermission>>(
        `/api/permissions?status=${encodeURIComponent(status)}${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ''}`,
      ),
    listJobs: (sessionId) =>
      client.get<NativeListPayload<NativeJob>>(
        `/api/jobs?limit=200${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ''}`,
      ),
    getJob: (jobId) => client.get<{ job: NativeJob }>(`/api/jobs/${encodeURIComponent(jobId)}`),
    listNotifications: () =>
      client.get<NativeListPayload<NativeNotificationRecord>>('/api/notifications?limit=200'),
    markNotificationDelivered: (notificationId, csrfToken) =>
      client.post<NativeNotificationTransitionPayload>(
        `/api/notifications/${encodeURIComponent(notificationId)}/delivered`,
        {},
        { csrfToken },
      ),
    markNotificationRead: (notificationId, csrfToken) =>
      client.post<NativeNotificationTransitionPayload>(
        `/api/notifications/${encodeURIComponent(notificationId)}/read`,
        {},
        { csrfToken },
      ),
    markAllNotificationsRead: (csrfToken) =>
      client.post<{ updated: number }>('/api/notifications/read-all', {}, { csrfToken }),
    dismissNotification: (notificationId, csrfToken) =>
      client.post<NativeNotificationTransitionPayload>(
        `/api/notifications/${encodeURIComponent(notificationId)}/dismiss`,
        {},
        { csrfToken },
      ),
    upsertPushDevice: (payload, csrfToken) =>
      client.post<{ device: NativePushDevice }>('/api/push/devices', payload, { csrfToken }),
    revokePushDevice: (deviceId, csrfToken) =>
      client.delete<{ revoked: boolean }>(
        `/api/push/devices/${encodeURIComponent(deviceId)}`,
        { csrfToken },
      ),
    sendSessionInput: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/input`, payload, { csrfToken }),
    transcribeVoice: (payload, csrfToken) =>
      client.post<NativeVoiceTranscribePayload>('/api/voice/transcribe', payload, { csrfToken }),
    respondPermission: (permissionId, action, response, csrfToken) =>
      client.post<{ permission: NativePermission }>(
        `/api/permissions/${encodeURIComponent(permissionId)}/respond`,
        { action, response },
        { csrfToken },
      ),
    terminateSession: (sessionId, csrfToken) =>
      client.post<{ session: NativeSessionSummary }>(
        `${sessionPath(sessionId)}/terminate`,
        {},
        { csrfToken },
      ),
    forkSession: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/fork`, payload, { csrfToken }),
    askSessionBtw: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/btw`, payload, { csrfToken }),
    renameSession: (sessionId, title, csrfToken) =>
      client.post<{ session: NativeSessionSummary }>(
        `${sessionPath(sessionId)}/rename`,
        { custom_title: title },
        { csrfToken },
      ),
    updateSessionControls: (sessionId, controls, csrfToken) =>
      client.patch<{ session: NativeSessionSummary }>(
        `${sessionPath(sessionId)}/controls`,
        controls,
        { csrfToken },
      ),
    archiveSession: (sessionId, csrfToken) =>
      client.post<{ session: NativeSessionSummary }>(`${sessionPath(sessionId)}/archive`, {}, { csrfToken }),
    unarchiveSession: (sessionId, csrfToken) =>
      client.post<{ session: NativeSessionSummary }>(`${sessionPath(sessionId)}/unarchive`, {}, { csrfToken }),
    listSessionFiles: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/files/list`, payload, { csrfToken }),
    searchSessionFiles: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/files/search`, payload, { csrfToken }),
    createWorkspaceFileTransfer: (payload, csrfToken) =>
      client.post<{ transfer: NativeWorkspaceFileTransfer; job: NativeJob }>(
        '/api/workspaces/files/transfers',
        payload,
        { csrfToken },
      ),
    getWorkspaceFileTransfer: (transferId) =>
      client.get<{ transfer: NativeWorkspaceFileTransfer }>(
        `/api/workspaces/files/transfers/${encodeURIComponent(transferId)}`,
      ),
    createWorkspaceFileDownloadTicket: async (transferId, csrfToken) => {
      const ticket = await client.post<NativeWorkspaceFileDownloadTicket>(
        `/api/workspaces/files/transfers/${encodeURIComponent(transferId)}/download-ticket`,
        {},
        { csrfToken },
      );
      return { ...ticket, download_url: absoluteServerUrl(ticket.download_url) };
    },
    readSessionFile: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/files/read`, payload, { csrfToken }),
    writeSessionFile: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/files/write`, payload, { csrfToken }),
    uploadSessionFile: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/files/upload`, payload, { csrfToken }),
    createSessionFile: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/files/create`, payload, { csrfToken }),
    mkdirSessionDirectory: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/files/mkdir`, payload, { csrfToken }),
    renameSessionFile: (sessionId, payload, csrfToken) =>
      client.post<{ job: NativeJob }>(`${sessionPath(sessionId)}/files/rename`, payload, { csrfToken }),
    listWorkspaceFiles: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/workspaces/files/list', payload, { csrfToken }),
    searchWorkspaceFiles: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/workspaces/files/search', payload, { csrfToken }),
    readWorkspaceFile: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/workspaces/files/read', payload, { csrfToken }),
    writeWorkspaceFile: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/workspaces/files/write', payload, { csrfToken }),
    uploadWorkspaceFile: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/workspaces/files/upload', payload, { csrfToken }),
    createWorkspaceFile: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/workspaces/files/create', payload, { csrfToken }),
    mkdirWorkspaceDirectory: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/workspaces/files/mkdir', payload, { csrfToken }),
    renameWorkspaceFile: (payload, csrfToken) =>
      client.post<{ job: NativeJob }>('/api/workspaces/files/rename', payload, { csrfToken }),
    listTasks: (status, archived = false) => {
      const query = [
        ...(status ? [`status=${encodeURIComponent(status)}`] : []),
        ...(archived ? ['archived=true'] : []),
      ];
      return client.get<NativeListPayload<NativeTaskSummary>>(
        `/api/tasks${query.length > 0 ? `?${query.join('&')}` : ''}`,
      );
    },
    getTask: (taskId) =>
      client.get<NativeTaskDetail>(`/api/tasks/${encodeURIComponent(taskId)}`),
    createTask: (payload, csrfToken) =>
      client.post<NativeTaskMutationPayload>('/api/tasks', payload, { csrfToken }),
    reviewTask: (taskId, payload, csrfToken) =>
      client.post<NativeTaskMutationPayload>(
        `/api/tasks/${encodeURIComponent(taskId)}/review`,
        payload,
        { csrfToken },
      ),
    listWorkers: () => client.get<NativeListPayload<NativeWorkerSummary>>('/api/workers'),
    listProviderSnapshots: () => client.get<NativeListPayload<NativeProviderSnapshot>>('/api/providers'),
    loginProvider: (workerId, backend, csrfToken) =>
      client.post<{ job: NativeJob }>(
        `/api/providers/${encodeURIComponent(workerId)}/${encodeURIComponent(backend)}/login`,
        {},
        { csrfToken },
      ),
    logoutProvider: (workerId, backend, csrfToken) =>
      client.post<{ job: NativeJob }>(
        `/api/providers/${encodeURIComponent(workerId)}/${encodeURIComponent(backend)}/logout`,
        {},
        { csrfToken },
      ),
    getSettings: () => client.get<NativeSettings>('/api/settings'),
    patchPreferences: (payload, csrfToken) =>
      client.patch<{ preferences: NativeUserPreferences }>('/api/settings/preferences', payload, { csrfToken }),
    getLatestRelease: () => getLatestReleaseMetadata(fetcher, nativeAndroidApkUrl),
  };
}
