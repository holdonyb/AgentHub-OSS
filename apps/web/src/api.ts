import { createAgentHubClient, type RequestOptions } from '@agenthub/client-core';
import { trackWorkMutation } from './mutationRecovery';
import { guardAccess } from './accessRecovery';
import {
  LS_LOCAL_SIGN_OUT_V2,
  SS_LOCAL_SIGN_OUT_V1,
  isPlainObject,
  parseAuthProvenanceHeaders,
  peekCurrentSignedOutSettlementId,
  type AuthProvenanceEcho,
  type RequestDispatchCapture,
} from './features/cache/readonlyLocalCache';
export { setAuthenticatedUser } from './mutationRecovery';

const SPACE_STORAGE_KEY = 'agenthub.active-space.v1';
const SIGNED_OUT_STORAGE_KEY = 'agenthub.signed-out.v1';
let requestSpaceId: string | null | undefined;

const responseProvenanceMap = new WeakMap<object, AuthProvenanceEcho>();
let latestApiProvenance: AuthProvenanceEcho | null = null;

export interface ApiResponseObservation {
  method: string;
  path: string;
  ok: boolean;
  provenance: AuthProvenanceEcho;
}

const provenanceObservers = new Set<(obs: ApiResponseObservation) => void>();

export function subscribeApiResponseProvenance(
  observer: (obs: ApiResponseObservation) => void,
): () => void {
  provenanceObservers.add(observer);
  return () => {
    provenanceObservers.delete(observer);
  };
}

export function hasExplicitApiResponseProvenance(target: unknown): boolean {
  if (!target || (typeof target !== 'object' && typeof target !== 'function')) return false;
  return responseProvenanceMap.has(target as object);
}

export function getApiResponseProvenance(target?: unknown): AuthProvenanceEcho | null {
  if (target && (typeof target === 'object' || typeof target === 'function')) {
    const found = responseProvenanceMap.get(target as object);
    if (found) return found;
  }
  return latestApiProvenance;
}

function runTrackedRequest<T>(
  method: string,
  url: string,
  dispatchContext: RequestDispatchCapture | undefined,
  invoke: (client: ReturnType<typeof createAgentHubClient>) => Promise<T>,
): Promise<T> {
  const dispatchSettlementId =
    dispatchContext?.dispatchSettlementId ?? peekCurrentSignedOutSettlementId();
  let captured: AuthProvenanceEcho | null = null;

  const perCallClient = createAgentHubClient({
    fetcher: async (input, init) => {
      const response = await globalThis.fetch(input, init);
      captured = parseAuthProvenanceHeaders(
        response,
        dispatchSettlementId,
        dispatchContext ?? null,
      );
      latestApiProvenance = captured;
      if (provenanceObservers.size > 0) {
        for (const obs of [...provenanceObservers]) {
          obs({ method, path: url, ok: response.ok, provenance: captured });
        }
      }
      return response;
    },
  });

  const wrapped = invoke(perCallClient).then(
    (result) => {
      if (captured && result && typeof result === 'object') {
        responseProvenanceMap.set(result as object, captured);
      }
      return result;
    },
    (error: unknown) => {
      if (captured && error && typeof error === 'object') {
        responseProvenanceMap.set(error as object, captured);
      }
      throw error;
    },
  );

  return guardAccess(url, wrapped, () => captured);
}

export function localSignOutReason(): string | null {
  const query = new URLSearchParams(window.location.search);
  if (query.get('signed_out') === '1') return query.get('server_revoke') === 'failed' ? 'failed' : 'complete';
  try {
    const legacy = sessionStorage.getItem(SIGNED_OUT_STORAGE_KEY) ?? sessionStorage.getItem(SS_LOCAL_SIGN_OUT_V1);
    if (legacy) return legacy;
  } catch { /* Optional browser storage. */ }
  try {
    const rawV2 = localStorage.getItem(LS_LOCAL_SIGN_OUT_V2);
    if (rawV2) {
      const parsed = JSON.parse(rawV2) as unknown;
      if (isPlainObject(parsed) && typeof parsed.state === 'string') {
        return parsed.state;
      }
    }
  } catch { /* Optional browser storage. */ }
  return null;
}

export function rememberLocalSignOut(reason: 'pending' | 'failed' | 'complete') {
  try {
    sessionStorage.setItem(SIGNED_OUT_STORAGE_KEY, reason);
    sessionStorage.setItem(SS_LOCAL_SIGN_OUT_V1, reason);
  } catch { /* The navigation flag also keeps the signed-out page closed. */ }
  try {
    localStorage.setItem(
      LS_LOCAL_SIGN_OUT_V2,
      JSON.stringify({
        state: reason,
        settlementId: null,
        settledInboundCookieTag: null,
        updatedAtMs: Date.now(),
      }),
    );
  } catch { /* Optional browser storage. */ }
}

export function clearLocalSignOut() {
  try {
    sessionStorage.removeItem(SIGNED_OUT_STORAGE_KEY);
    sessionStorage.removeItem(SS_LOCAL_SIGN_OUT_V1);
  } catch { /* Optional browser storage. */ }
  try {
    localStorage.removeItem(LS_LOCAL_SIGN_OUT_V2);
  } catch { /* Optional browser storage. */ }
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
  suppressLegacyCursorParams?: boolean;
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
  const updatedAfter = options.suppressLegacyCursorParams
    ? (options.updated_after ?? '')
    : (options.updated_after ?? split.updatedAfter);
  const sessionAfter = options.suppressLegacyCursorParams
    ? (options.session_after ?? '')
    : (options.session_after ?? (updatedAfter ? split.sessionAfter : ''));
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

export interface ExtendedRequestOptions extends RequestOptions {
  dispatchContext?: RequestDispatchCapture;
}

export function apiGet<T>(url: string, options?: ExtendedRequestOptions): Promise<T> {
  const { dispatchContext, ...rest } = options ?? {};
  return runTrackedRequest('GET', url, dispatchContext, (c) =>
    c.get<T>(url, { ...rest, headers: { ...spaceHeaders(), ...rest.headers } }),
  );
}

export function apiPost<T>(url: string, body: unknown, csrfToken?: string, options?: ExtendedRequestOptions): Promise<T> {
  const { dispatchContext, ...rest } = options ?? {};
  const request = { ...rest, csrfToken: csrfToken ?? rest.csrfToken, headers: { ...spaceHeaders(), ...rest.headers } };
  return runTrackedRequest('POST', url, dispatchContext, (c) =>
    trackWorkMutation(url, body, request.headers['X-AgentHub-Space'], () => c.post<T>(url, body, request)),
  );
}

export function apiPatch<T>(url: string, body: unknown, csrfToken?: string, options?: ExtendedRequestOptions): Promise<T> {
  const { dispatchContext, ...rest } = options ?? {};
  const request = { ...rest, csrfToken: csrfToken ?? rest.csrfToken, headers: { ...spaceHeaders(), ...rest.headers } };
  return runTrackedRequest('PATCH', url, dispatchContext, (c) =>
    trackWorkMutation(url, body, request.headers['X-AgentHub-Space'], () => c.patch<T>(url, body, request)),
  );
}

export function apiPutRaw<T>(url: string, body: BodyInit, contentType: string, csrfToken?: string): Promise<T> {
  return runTrackedRequest('PUT', url, undefined, (c) =>
    c.putRaw<T>(url, body, {
      csrfToken,
      headers: { ...spaceHeaders(), 'Content-Type': contentType || 'application/octet-stream' },
    }),
  );
}

export function apiPut<T>(url: string, body: unknown, csrfToken?: string, options?: ExtendedRequestOptions): Promise<T> {
  const { dispatchContext, ...rest } = options ?? {};
  return runTrackedRequest('PUT', url, dispatchContext, (c) =>
    c.putRaw<T>(url, JSON.stringify(body), {
      ...rest,
      csrfToken: csrfToken ?? rest.csrfToken,
      headers: { ...spaceHeaders(), ...rest.headers, 'Content-Type': 'application/json' },
    }),
  );
}

export function apiDelete<T>(url: string, csrfToken?: string, options?: ExtendedRequestOptions): Promise<T> {
  const { dispatchContext, ...rest } = options ?? {};
  const request = { ...rest, csrfToken: csrfToken ?? rest.csrfToken, headers: { ...spaceHeaders(), ...rest.headers } };
  return runTrackedRequest('DELETE', url, dispatchContext, (c) => c.delete<T>(url, request));
}
