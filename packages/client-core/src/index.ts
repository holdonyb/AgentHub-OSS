export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export interface ServerUrlOptions {
  allowInsecure?: boolean;
}

export interface RequestOptions {
  csrfToken?: string;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

export interface AgentHubClientOptions {
  baseUrl?: string;
  fetcher?: FetchLike;
  getBearerToken?: () => string | null | undefined | Promise<string | null | undefined>;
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

export type WorkLifecycleState = 'active' | 'archived';
export type WorkExecutionState =
  | 'not_started' | 'queued' | 'running' | 'blocked'
  | 'succeeded' | 'failed' | 'cancelled';
export type WorkReviewState =
  | 'not_requested' | 'pending' | 'changes_requested' | 'accepted' | 'rejected';
export type WorkAttentionState =
  | 'none' | 'blocked' | 'approval_required' | 'review_required';

export interface WorkProjectV2 {
  project_id: string;
  name: string;
  description_markdown: string;
  version: number;
  graph_version: number;
  archived: boolean;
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

export interface WorkTaskRelationV2 {
  relation_id: string;
  kind: 'parent' | 'blocks' | 'related';
  source_task_head_id: string;
  target_task_head_id: string;
}

export interface WorkProjectGraphV2 {
  schema: 'work-graph.project-graph.v2';
  project: WorkProjectV2;
  graph_version: number;
  items: WorkTaskHeadV2[];
  relations: WorkTaskRelationV2[];
  next_cursor: string | null;
}

export interface WorkTaskDetailV2 {
  schema: 'work-graph.task-detail.v2';
  task: WorkTaskHeadV2 & {
    brief_markdown: string;
    acceptance_criteria: Array<Record<string, unknown>>;
    criterion_digest: string;
  };
  runs: Array<Record<string, unknown>>;
  steps: Array<Record<string, unknown>>;
  dependencies: Array<Record<string, unknown>>;
  checkpoints: Array<Record<string, unknown>>;
  handoffs: Array<Record<string, unknown>>;
  evidence: Array<Record<string, unknown>>;
  reviews: Array<Record<string, unknown>>;
}

export class AgentHubApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly detail: unknown;

  constructor({ status, code, message, detail }: { status: number; code?: string | null; message: string; detail?: unknown }) {
    super(message);
    this.name = 'AgentHubApiError';
    this.status = status;
    this.code = code ?? null;
    this.detail = detail;
  }
}

export function normalizeServerUrl(value: string | null | undefined, options: ServerUrlOptions = {}): string | null {
  const raw = value?.trim();
  if (!raw) return null;
  try {
    const url = new URL(raw);
    if (url.username || url.password || url.search || url.hash) return null;
    if (url.protocol !== 'https:' && !(options.allowInsecure && url.protocol === 'http:')) return null;
    return url.toString().replace(/\/$/, '');
  } catch {
    return null;
  }
}

export type HostedAppUrlRejection =
  | 'empty'
  | 'invalid_url'
  | 'https_required'
  | 'origin_only'
  | 'public_hostname_required'
  | 'reserved_domain';

export type HostedAppUrlInspection =
  | { ok: true; url: string }
  | { ok: false; reason: HostedAppUrlRejection };

const HOSTED_HOSTNAME_PATTERN = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const RESERVED_HOSTED_DOMAINS = ['example.com', 'example.net', 'example.org'];
const RESERVED_HOSTED_TLDS = ['example', 'invalid', 'test', 'localhost', 'local', 'internal'];

function isReservedHostedHostname(hostname: string): boolean {
  const tld = hostname.slice(hostname.lastIndexOf('.') + 1);
  if (RESERVED_HOSTED_TLDS.includes(tld)) return true;
  return RESERVED_HOSTED_DOMAINS.some((domain) => hostname === domain || hostname.endsWith(`.${domain}`));
}

export function inspectHostedAppUrl(value: unknown): HostedAppUrlInspection {
  const raw = typeof value === 'string' ? value.trim() : '';
  if (!raw) return { ok: false, reason: 'empty' };
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return { ok: false, reason: 'invalid_url' };
  }
  if (url.protocol !== 'https:') return { ok: false, reason: 'https_required' };
  if (!/^https:\/\/[^/]/i.test(raw) || /[\s\\]/.test(raw)) return { ok: false, reason: 'invalid_url' };
  if (
    url.username ||
    url.password ||
    raw.includes('@') ||
    raw.includes('?') ||
    raw.includes('#') ||
    (url.pathname !== '' && url.pathname !== '/')
  ) {
    return { ok: false, reason: 'origin_only' };
  }
  const hostname = url.hostname.toLowerCase();
  if (!HOSTED_HOSTNAME_PATTERN.test(hostname)) return { ok: false, reason: 'public_hostname_required' };
  if (isReservedHostedHostname(hostname)) return { ok: false, reason: 'reserved_domain' };
  return { ok: true, url: `https://${hostname}${url.port ? `:${url.port}` : ''}` };
}

export function normalizeHostedAppUrl(value: unknown): string | null {
  const result = inspectHostedAppUrl(value);
  return result.ok ? result.url : null;
}

function endpointUrl(baseUrl: string, path: string): string {
  if (!path.startsWith('/') || path.startsWith('//')) {
    throw new Error('AgentHub API paths must be root-relative');
  }
  return baseUrl ? `${baseUrl}${path}` : path;
}

async function errorFromResponse(response: Response): Promise<AgentHubApiError> {
  const payload = await response.json().catch(() => null) as
    | { detail?: { message?: unknown; code?: unknown } | string; message?: unknown; code?: unknown }
    | null;
  const detail = payload?.detail;
  const message =
    (typeof detail === 'object' && detail && typeof detail.message === 'string' && detail.message) ||
    (typeof detail === 'string' && detail) ||
    (typeof payload?.message === 'string' && payload.message) ||
    `${response.status}`;
  const code =
    (typeof detail === 'object' && detail && typeof detail.code === 'string' && detail.code) ||
    (typeof payload?.code === 'string' && payload.code) ||
    null;
  return new AgentHubApiError({ status: response.status, code, message, detail: payload });
}

export function createAgentHubClient(options: AgentHubClientOptions = {}) {
  const normalizedBaseUrl = options.baseUrl
    ? normalizeServerUrl(options.baseUrl, { allowInsecure: true })
    : null;
  if (options.baseUrl && !normalizedBaseUrl) throw new Error('Invalid AgentHub server URL');
  const baseUrl = normalizedBaseUrl ?? '';

  async function request<T>(method: string, path: string, body?: unknown, requestOptions: RequestOptions = {}): Promise<T> {
    const token = options.getBearerToken ? await options.getBearerToken() : null;
    const headers: Record<string, string> = { ...requestOptions.headers };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (token) headers.Authorization = `Bearer ${token}`;
    if (requestOptions.csrfToken) headers['X-CSRF-Token'] = requestOptions.csrfToken;
    const init: RequestInit = { credentials: options.getBearerToken ? 'omit' : 'include' };
    if (method !== 'GET') init.method = method;
    if (Object.keys(headers).length > 0) init.headers = headers;
    if (body !== undefined) init.body = JSON.stringify(body);
    if (requestOptions.signal) init.signal = requestOptions.signal;
    const response = await (options.fetcher ?? globalThis.fetch)(endpointUrl(baseUrl, path), init);
    if (!response.ok) throw await errorFromResponse(response);
    if (response.status === 204) return undefined as T;
    return response.json() as Promise<T>;
  }

  async function requestRaw<T>(method: string, path: string, body: BodyInit, requestOptions: RequestOptions = {}): Promise<T> {
    const token = options.getBearerToken ? await options.getBearerToken() : null;
    const headers: Record<string, string> = { ...requestOptions.headers };
    if (token) headers.Authorization = `Bearer ${token}`;
    if (requestOptions.csrfToken) headers['X-CSRF-Token'] = requestOptions.csrfToken;
    const init: RequestInit = {
      method,
      body,
      credentials: options.getBearerToken ? 'omit' : 'include',
    };
    if (Object.keys(headers).length > 0) init.headers = headers;
    if (requestOptions.signal) init.signal = requestOptions.signal;
    const response = await (options.fetcher ?? globalThis.fetch)(endpointUrl(baseUrl, path), init);
    if (!response.ok) throw await errorFromResponse(response);
    if (response.status === 204) return undefined as T;
    return response.json() as Promise<T>;
  }

  async function getRuntimeProjection(
    sessionId: string,
    requestOptions: RequestOptions = {},
  ): Promise<RuntimeProjectionV1 | null> {
    const encodedSessionId = encodeURIComponent(sessionId);
    try {
      const payload = await request<{ projection: RuntimeProjectionV1 }>(
        'GET',
        `/api/sessions/${encodedSessionId}/runtime-projection/v1`,
        undefined,
        requestOptions,
      );
      return payload.projection;
    } catch (error) {
      if (error instanceof AgentHubApiError && (error.status === 404 || error.status === 426)) {
        return null;
      }
      throw error;
    }
  }

  async function getWorkProjectGraph(
    projectId: string,
    requestOptions: RequestOptions = {},
  ): Promise<WorkProjectGraphV2 | null> {
    const encodedProjectId = encodeURIComponent(projectId);
    try {
      return await request<WorkProjectGraphV2>(
        'GET',
        `/api/work-graph/v2/projects/${encodedProjectId}/graph`,
        undefined,
        requestOptions,
      );
    } catch (error) {
      if (error instanceof AgentHubApiError && (error.status === 404 || error.status === 426)) {
        return null;
      }
      throw error;
    }
  }

  async function getWorkTaskDetail(
    taskHeadId: string,
    requestOptions: RequestOptions = {},
  ): Promise<WorkTaskDetailV2 | null> {
    const encodedTaskHeadId = encodeURIComponent(taskHeadId);
    try {
      return await request<WorkTaskDetailV2>(
        'GET',
        `/api/work-graph/v2/tasks/${encodedTaskHeadId}`,
        undefined,
        requestOptions,
      );
    } catch (error) {
      if (error instanceof AgentHubApiError && (error.status === 404 || error.status === 426)) {
        return null;
      }
      throw error;
    }
  }

  return {
    get: <T>(path: string, requestOptions?: RequestOptions) => request<T>('GET', path, undefined, requestOptions),
    post: <T>(path: string, body: unknown, requestOptions?: RequestOptions) => request<T>('POST', path, body, requestOptions),
    patch: <T>(path: string, body: unknown, requestOptions?: RequestOptions) => request<T>('PATCH', path, body, requestOptions),
    putRaw: <T>(path: string, body: BodyInit, requestOptions?: RequestOptions) => requestRaw<T>('PUT', path, body, requestOptions),
    delete: <T>(path: string, requestOptions?: RequestOptions) => request<T>('DELETE', path, undefined, requestOptions),
    getRuntimeProjection,
    getWorkProjectGraph,
    getWorkTaskDetail,
  };
}
