import { apiGet, apiPost } from '../../api';

export type RemoteAssistMode = 'unattended' | 'control' | 'view';
export type RemoteAssistSessionState = 'pending_consent' | 'active' | 'stopped' | 'expired' | 'denied';
export type RemoteAssistClientMode = 'controller' | 'viewer';
export type RemoteAssistQualityMode = 'sharp_text' | 'smooth_motion' | 'auto';

export interface StepUpStatusResponse {
  verified: boolean;
  expires_at: string | null;
}

export interface StepUpVerifyResponse {
  verified: boolean;
  expires_at: string;
}

export interface RemoteAssistSessionRecord {
  assist_session_id: string;
  worker_id: string;
  mode: RemoteAssistMode;
  state: RemoteAssistSessionState;
  clipboard_enabled: boolean;
  initiator_email?: string | null;
  linked_session_id?: string | null;
  reason?: string | null;
  share_offer?: boolean;
  created_at: string;
  started_at?: string | null;
  expires_at?: string | null;
  worker_connected?: boolean;
}

export interface CreateRemoteAssistSessionInput {
  worker_id: string;
  mode: RemoteAssistMode;
  ttl_minutes?: number;
  reason?: string;
  linked_session_id?: string | null;
  share_offer?: boolean;
}

export interface RemoteAssistWsTicketResponse {
  ticket: string;
  expires_in_seconds: number;
  client_mode: RemoteAssistClientMode;
  ws_path: string;
}

export interface EnableSystemBridgeResponse {
  dispatched: boolean;
  worker_id: string;
  standby_connected: boolean;
}

export interface RemoteAssistMonitorInfo {
  index: number;
  name?: string;
  width: number;
  height: number;
  primary?: boolean;
  scale?: number;
}

function spaceRequestOptions(spaceId?: string | null, signal?: AbortSignal) {
  return {
    headers: spaceId ? { 'X-AgentHub-Space': spaceId } : undefined,
    signal,
  };
}

export function isInferenceOnlyWorker(
  worker?: { inference_only?: boolean; capabilities?: Record<string, unknown> } | null,
): boolean {
  if (!worker) return false;
  if (worker.inference_only === true) return true;
  const capabilities = worker.capabilities;
  if (!capabilities || typeof capabilities !== 'object') return false;
  return capabilities.assistant_inference_only_v1 === true || capabilities.inference_only === true;
}

export function normalizeRemoteAssistSessions(
  payload: { items?: RemoteAssistSessionRecord[] } | RemoteAssistSessionRecord[] | null | undefined,
): RemoteAssistSessionRecord[] {
  if (!payload) return [];
  if (Array.isArray(payload)) return payload;
  if (Array.isArray(payload.items)) return payload.items;
  return [];
}

export function buildRemoteAssistWsUrl(
  wsPath: string,
  ticket: string,
  baseHref: string = typeof window !== 'undefined' ? window.location.href : 'https://localhost',
): string {
  const base = new URL(baseHref);
  const wsProtocol = base.protocol === 'https:' ? 'wss:' : 'ws:';
  const target = /^wss?:\/\//i.test(wsPath)
    ? new URL(wsPath)
    : new URL(wsPath.startsWith('/') ? wsPath : `/${wsPath}`, `${wsProtocol}//${base.host}`);
  target.protocol = /^wss?:$/i.test(target.protocol) ? target.protocol : wsProtocol;
  target.searchParams.set('role', 'client');
  target.searchParams.set('ticket', ticket);
  return target.toString();
}

export function getStepUpStatus(spaceId?: string | null, signal?: AbortSignal): Promise<StepUpStatusResponse> {
  return apiGet<StepUpStatusResponse>('/api/remote-assist/step-up/status', spaceRequestOptions(spaceId, signal));
}

export function verifyStepUpPassword(
  password: string,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<StepUpVerifyResponse> {
  return apiPost<StepUpVerifyResponse>(
    '/api/remote-assist/step-up',
    { password },
    csrfToken,
    spaceRequestOptions(spaceId),
  );
}

export function createRemoteAssistSession(
  body: CreateRemoteAssistSessionInput,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<RemoteAssistSessionRecord> {
  return apiPost<RemoteAssistSessionRecord>(
    '/api/remote-assist/sessions',
    body,
    csrfToken,
    spaceRequestOptions(spaceId),
  );
}

export async function listActiveRemoteAssistSessions(
  spaceId?: string | null,
  signal?: AbortSignal,
): Promise<RemoteAssistSessionRecord[]> {
  const response = await apiGet<{ items?: RemoteAssistSessionRecord[] } | RemoteAssistSessionRecord[]>(
    '/api/remote-assist/sessions?active_only=true',
    spaceRequestOptions(spaceId, signal),
  );
  return normalizeRemoteAssistSessions(response);
}

export function getRemoteAssistSession(
  assistSessionId: string,
  spaceId?: string | null,
  signal?: AbortSignal,
): Promise<RemoteAssistSessionRecord> {
  return apiGet<RemoteAssistSessionRecord>(
    `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}`,
    spaceRequestOptions(spaceId, signal),
  );
}

export function approveRemoteAssistSession(
  assistSessionId: string,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<RemoteAssistSessionRecord> {
  return apiPost<RemoteAssistSessionRecord>(
    `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}/approve`,
    {},
    csrfToken,
    spaceRequestOptions(spaceId),
  );
}

export function denyRemoteAssistSession(
  assistSessionId: string,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<RemoteAssistSessionRecord> {
  return apiPost<RemoteAssistSessionRecord>(
    `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}/deny`,
    {},
    csrfToken,
    spaceRequestOptions(spaceId),
  );
}

export function setRemoteAssistClipboard(
  assistSessionId: string,
  enabled: boolean,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<{ clipboard_enabled?: boolean; enabled?: boolean }> {
  return apiPost<{ clipboard_enabled?: boolean; enabled?: boolean }>(
    `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}/clipboard`,
    { enabled },
    csrfToken,
    spaceRequestOptions(spaceId),
  );
}

export function stopRemoteAssistSession(
  assistSessionId: string,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<unknown> {
  return apiPost<unknown>(
    `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}/stop`,
    {},
    csrfToken,
    spaceRequestOptions(spaceId),
  );
}

export function issueRemoteAssistWsTicket(
  assistSessionId: string,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<RemoteAssistWsTicketResponse> {
  return apiPost<RemoteAssistWsTicketResponse>(
    `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}/ws-ticket`,
    {},
    csrfToken,
    spaceRequestOptions(spaceId),
  );
}

export function enableRemoteAssistSystemBridge(
  workerId: string,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<EnableSystemBridgeResponse> {
  return apiPost<EnableSystemBridgeResponse>(
    `/api/remote-assist/workers/${encodeURIComponent(workerId)}/enable-system-bridge`,
    {},
    csrfToken,
    spaceRequestOptions(spaceId),
  );
}
