import { createAgentHubClient } from '@agenthub/client-core';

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

export function apiGet<T>(url: string): Promise<T> {
  return client.get<T>(url, { headers: spaceHeaders() });
}

export function apiPost<T>(url: string, body: unknown, csrfToken?: string): Promise<T> {
  return client.post<T>(url, body, { csrfToken, headers: spaceHeaders() });
}

export function apiPatch<T>(url: string, body: unknown, csrfToken?: string): Promise<T> {
  return client.patch<T>(url, body, { csrfToken, headers: spaceHeaders() });
}

export function apiPutRaw<T>(url: string, body: BodyInit, contentType: string, csrfToken?: string): Promise<T> {
  return client.putRaw<T>(url, body, {
    csrfToken,
    headers: { ...spaceHeaders(), 'Content-Type': contentType || 'application/octet-stream' },
  });
}
