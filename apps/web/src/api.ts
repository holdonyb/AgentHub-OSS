import { createAgentHubClient, type RequestOptions } from '@agenthub/client-core';
import { trackWorkMutation } from './mutationRecovery';
import { guardAccess } from './accessRecovery';
export { setAuthenticatedUser } from './mutationRecovery';

const client = createAgentHubClient();

const SPACE_STORAGE_KEY = 'agenthub.active-space.v1';
const SIGNED_OUT_STORAGE_KEY = 'agenthub.signed-out.v1';
let requestSpaceId: string | null | undefined;

export function localSignOutReason(): string | null {
  const query = new URLSearchParams(window.location.search);
  if (query.get('signed_out') === '1') return query.get('server_revoke') === 'failed' ? 'failed' : 'complete';
  try { return sessionStorage.getItem(SIGNED_OUT_STORAGE_KEY); } catch { return null; }
}

export function rememberLocalSignOut(reason: 'pending' | 'failed' | 'complete') {
  try { sessionStorage.setItem(SIGNED_OUT_STORAGE_KEY, reason); } catch { /* The navigation flag also keeps the signed-out page closed. */ }
}

export function clearLocalSignOut() {
  try { sessionStorage.removeItem(SIGNED_OUT_STORAGE_KEY); } catch { /* Optional browser storage. */ }
  const url = new URL(window.location.href);
  if (url.searchParams.has('signed_out')) {
    url.searchParams.delete('signed_out');
    url.searchParams.delete('server_revoke');
    window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
  }
}

export function getStoredSpaceId(): string | null {
  try {
    return sessionStorage.getItem(SPACE_STORAGE_KEY) || null;
  } catch {
    return null;
  }
}

export function clearActiveSpace() {
  requestSpaceId = null;
  try {
    sessionStorage.removeItem(SPACE_STORAGE_KEY);
  } catch {
    // A browser that disables storage still supports the default space.
  }
}

export function setAuthenticatedSpace(spaceId: string | null, persist = true) {
  requestSpaceId = spaceId;
  try {
    if (spaceId && persist) sessionStorage.setItem(SPACE_STORAGE_KEY, spaceId);
    else sessionStorage.removeItem(SPACE_STORAGE_KEY);
  } catch {
    // Keep the authenticated request scope for this page even without storage.
  }
}

export function selectSpaceAndReload(spaceId: string, reload = () => window.location.reload()) {
  sessionStorage.setItem(SPACE_STORAGE_KEY, spaceId);
  // Requests from this document remain pinned to its authenticated space until
  // navigation discards drafts, pending transfers, caches, and subscriptions.
  reload();
}

function spaceHeaders(): Record<string, string> {
  if (requestSpaceId === undefined) requestSpaceId = getStoredSpaceId();
  return requestSpaceId ? { 'X-AgentHub-Space': requestSpaceId } : {};
}

export function spaceResourceUrl(value: string): string {
  const url = new URL(value, window.location.href);
  const spaceId = spaceHeaders()['X-AgentHub-Space'];
  if (spaceId && url.origin === window.location.origin && /^\/api\/workspaces\/files\/transfers\/[^/]+\/content$/.test(url.pathname)) {
    url.searchParams.set('space_id', spaceId);
    return `${url.pathname}${url.search}${url.hash}`;
  }
  return value;
}

export interface InboxSyncRequestOptions {
  archived?: boolean;
  include_archived?: boolean;
  cursor?: string;
  updated_after?: string;
  session_after?: string;
  known_acl_token?: string;
  limit?: number;
}

export function splitInboxCompositeCursor(cursor: string): { updatedAfter: string; sessionAfter: string } {
  if (!cursor) return { updatedAfter: '', sessionAfter: '' };
  const sep = cursor.indexOf('|');
  if (sep < 0) return { updatedAfter: cursor, sessionAfter: '' };
  return {
    updatedAfter: cursor.slice(0, sep),
    sessionAfter: cursor.slice(sep + 1),
  };
}

export function buildInboxSyncUrl(options: InboxSyncRequestOptions = {}): string {
  const params = new URLSearchParams();
  if (options.archived) params.set('archived', 'true');
  if (options.include_archived) params.set('include_archived', 'true');
  if (options.cursor) params.set('cursor', options.cursor);
  const split = options.cursor ? splitInboxCompositeCursor(options.cursor) : { updatedAfter: '', sessionAfter: '' };
  const updatedAfter = options.updated_after ?? split.updatedAfter;
  const sessionAfter = options.session_after ?? (updatedAfter ? split.sessionAfter : '');
  if (updatedAfter) params.set('updated_after', updatedAfter);
  if (sessionAfter) params.set('session_after', sessionAfter);
  if (options.known_acl_token) params.set('known_acl_token', options.known_acl_token);
  if (typeof options.limit === 'number') params.set('limit', String(options.limit));
  const query = params.toString();
  return query ? `/api/sync/inbox?${query}` : '/api/sync/inbox';
}

export function buildSpaceStreamUrl(spaceId: string, cursor = ''): string {
  return `/api/sync/stream?space_id=${encodeURIComponent(spaceId)}&cursor=${encodeURIComponent(cursor)}`;
}

export function apiGet<T>(url: string, options?: RequestOptions): Promise<T> {
  return guardAccess(url, client.get<T>(url, { ...options, headers: { ...spaceHeaders(), ...options?.headers } }));
}

export function apiPost<T>(url: string, body: unknown, csrfToken?: string, options?: RequestOptions): Promise<T> {
  const request = { ...options, csrfToken: csrfToken ?? options?.csrfToken, headers: { ...spaceHeaders(), ...options?.headers } };
  return guardAccess(url, trackWorkMutation(url, body, request.headers['X-AgentHub-Space'], () => client.post<T>(url, body, request)));
}

export function apiPatch<T>(url: string, body: unknown, csrfToken?: string, options?: RequestOptions): Promise<T> {
  const request = { ...options, csrfToken: csrfToken ?? options?.csrfToken, headers: { ...spaceHeaders(), ...options?.headers } };
  return guardAccess(url, trackWorkMutation(url, body, request.headers['X-AgentHub-Space'], () => client.patch<T>(url, body, request)));
}

export function apiPutRaw<T>(url: string, body: BodyInit, contentType: string, csrfToken?: string): Promise<T> {
  return guardAccess(url, client.putRaw<T>(url, body, {
    csrfToken,
    headers: { ...spaceHeaders(), 'Content-Type': contentType || 'application/octet-stream' },
  }));
}

export function apiPut<T>(url: string, body: unknown, csrfToken?: string, options?: RequestOptions): Promise<T> {
  return guardAccess(url, client.putRaw<T>(url, JSON.stringify(body), {
    ...options, csrfToken: csrfToken ?? options?.csrfToken,
    headers: { ...spaceHeaders(), ...options?.headers, 'Content-Type': 'application/json' },
  }));
}

export function apiDelete<T>(url: string, csrfToken?: string, options?: RequestOptions): Promise<T> {
  const request = { ...options, csrfToken: csrfToken ?? options?.csrfToken, headers: { ...spaceHeaders(), ...options?.headers } };
  return guardAccess(url, client.delete<T>(url, request));
}
