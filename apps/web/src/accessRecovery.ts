import { AgentHubApiError } from '@agenthub/client-core';
import { isHex64String, type AuthProvenanceEcho } from './features/cache/readonlyLocalCache';

let generation = 0;
const listeners = new Set<() => void>();

export type CookieErrorRecoveryClassification =
  | { tier: 'none_or_isolated' }
  | { tier: 'tier1_actionable'; code: string | null }
  | { tier: 'tier2_space_loss'; code: string | null }
  | {
      tier: 'tier3_resource_loss';
      resourceKind: 'session' | 'other';
      sessionId: string | null;
      isPrivacyDeleted: boolean;
      code: string | null;
    }
  | {
      tier: 'tier4_account_loss';
      inboundCookieTag: string | null;
      code: string | null;
    };

export interface CookieErrorRecoveryEvent {
  path: string;
  error: AgentHubApiError;
  provenance: AuthProvenanceEcho | null;
  classification: Exclude<
    CookieErrorRecoveryClassification,
    { tier: 'none_or_isolated' } | { tier: 'tier1_actionable' }
  >;
}

const cookieRecoveryListeners = new Set<(event: CookieErrorRecoveryEvent) => void>();

export function subscribeCookieErrorRecovery(
  listener: (event: CookieErrorRecoveryEvent) => void,
): () => void {
  cookieRecoveryListeners.add(listener);
  return () => {
    cookieRecoveryListeners.delete(listener);
  };
}

const PURGED_SESSION_STORAGE_PREFIXES = [
  'agenthub.assistant.v1:',
  'agenthub.handoff.v1:',
  'agenthub.organization.accept.v1:',
  'agenthub.organization.request.v1:',
] as const;

const PURGED_SESSION_STORAGE_KEYS = new Set([
  'agenthub.privacy-pending.v1',
]);

export function clearAgentHubSessionStorage(): void {
  try {
    for (let index = sessionStorage.length - 1; index >= 0; index -= 1) {
      const key = sessionStorage.key(index);
      if (!key) continue;
      if (
        PURGED_SESSION_STORAGE_KEYS.has(key) ||
        PURGED_SESSION_STORAGE_PREFIXES.some((prefix) => key.startsWith(prefix))
      ) {
        sessionStorage.removeItem(key);
      }
    }
  } catch {
    // Optional browser storage.
  }
}

export function subscribeAccessLoss(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function invalidateAccessContext() {
  if (!listeners.size) return;
  ++generation;
  const current = [...listeners];
  listeners.clear();
  for (const listener of current) listener();
}

export function fenceRevokedAccessContext(): void {
  ++generation;
  listeners.clear();
  clearAgentHubSessionStorage();
}

const REMOTE_ASSIST_ACTIONABLE_CODES = new Set([
  'STEP_UP_INVALID_PASSWORD',
  'STEP_UP_AUTH_REQUIRED',
  'REMOTE_ASSIST_CLIPBOARD_FORBIDDEN',
  'REMOTE_ASSIST_FORBIDDEN',
  'REMOTE_ASSIST_SELF_APPROVAL_FORBIDDEN',
  'REMOTE_ASSIST_CONCURRENCY_LIMIT',
  'RESOURCE_ACCESS_DENIED',
]);

const ACTIONABLE_NON_REVOCATION_CODES = new Set([
  'CSRF_REQUIRED',
  'CSRF_INVALID',
  'ASSISTANT_CONTEXT_NOT_ALLOWED',
  'HANDOFF_CONTEXT_NOT_ALLOWED',
  'SUBAGENT_DIRECT_MUTATION_FORBIDDEN',
  'SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN',
]);

const CONCRETE_SESSION_URL_RE =
  /^\/api\/(?:sync\/session|sessions|privacy\/v1\/sessions)\/([^/?]+)(?:[/?]|$)/;
const CONCRETE_RESOURCE_URL_RE =
  /^\/api\/(?:sync\/session|sessions|privacy\/v1\/sessions|workers|tasks)\/[^/?]+(?:[/?]|$)/;
const CONCRETE_NOT_FOUND_CODES = new Set([
  'SESSION_NOT_FOUND',
  'WORKER_NOT_FOUND',
  'TASK_NOT_FOUND',
  'WORK_GRAPH_TASK_NOT_FOUND',
  'WORK_GRAPH_PROJECT_NOT_FOUND',
  'ORCHESTRATION_RUN_NOT_FOUND',
]);

function extractSessionIdFromPath(path: string): string | null {
  const match = CONCRETE_SESSION_URL_RE.exec(path);
  if (!match || !match[1]) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return match[1];
  }
}

export function classifyCookieErrorRecovery(
  path: string,
  error: unknown,
  provenance?: AuthProvenanceEcho | null,
): CookieErrorRecoveryClassification {
  if (!(error instanceof AgentHubApiError)) {
    return { tier: 'none_or_isolated' };
  }
  // Isolate Bearer/PAT/Worker credentials from Cookie session state & local cache!
  if (provenance?.credentialSelected === 'bearer') {
    return { tier: 'none_or_isolated' };
  }
  // Isolate login / bootstrap / invite-accept credential errors (e.g. 401 BAD_CREDENTIALS -> 0 wipe!)
  if (
    path.startsWith('/api/auth/login') ||
    path.startsWith('/api/auth/bootstrap') ||
    path.startsWith('/api/invites') ||
    error.code === 'BAD_CREDENTIALS'
  ) {
    return { tier: 'none_or_isolated' };
  }
  if (path.startsWith('/api/remote-assist/') && REMOTE_ASSIST_ACTIONABLE_CODES.has(error.code ?? '')) {
    return { tier: 'tier1_actionable', code: error.code };
  }
  if (ACTIONABLE_NON_REVOCATION_CODES.has(error.code ?? '')) {
    return { tier: 'tier1_actionable', code: error.code };
  }

  // Tier 4: Account / Cookie session loss (401 AUTH_REQUIRED / USER_DISABLED / SESSION_EXPIRED)
  if (
    error.status === 401 ||
    error.code === 'AUTH_REQUIRED' ||
    error.code === 'USER_DISABLED' ||
    error.code === 'SESSION_EXPIRED'
  ) {
    const inTag = provenance?.inboundCookieTag;
    return {
      tier: 'tier4_account_loss',
      inboundCookieTag: isHex64String(inTag) ? inTag : null,
      code: error.code,
    };
  }

  // Tier 2: Space-level access loss / mismatch
  if (
    error.code === 'SPACE_MISMATCH' ||
    error.code === 'SPACE_ACCESS_DENIED' ||
    error.code === 'SPACE_NOT_FOUND'
  ) {
    return { tier: 'tier2_space_loss', code: error.code };
  }

  const sessionId = extractSessionIdFromPath(path);
  const isConcreteResourcePath = CONCRETE_RESOURCE_URL_RE.test(path);

  // Tier 3: Concrete single-session / single-resource revocation or privacy deletion
  if (
    error.status === 410 ||
    error.code === 'SESSION_CONTENT_DELETED' ||
    error.code === 'SESSION_NOT_FOUND'
  ) {
    return {
      tier: 'tier3_resource_loss',
      resourceKind: sessionId ? 'session' : 'other',
      sessionId,
      isPrivacyDeleted: error.status === 410 || error.code === 'SESSION_CONTENT_DELETED',
      code: error.code,
    };
  }

  if (error.status === 403) {
    if (sessionId || isConcreteResourcePath || error.code === 'RESOURCE_ACCESS_DENIED') {
      return {
        tier: 'tier3_resource_loss',
        resourceKind: sessionId ? 'session' : 'other',
        sessionId,
        isPrivacyDeleted: false,
        code: error.code,
      };
    }
    return { tier: 'tier2_space_loss', code: error.code };
  }

  if (error.status !== 404) {
    return { tier: 'none_or_isolated' };
  }

  if (
    error.code === 'RESOURCE_ACCESS_DENIED' ||
    CONCRETE_NOT_FOUND_CODES.has(error.code ?? '') ||
    isConcreteResourcePath
  ) {
    return {
      tier: 'tier3_resource_loss',
      resourceKind: sessionId ? 'session' : 'other',
      sessionId,
      isPrivacyDeleted: false,
      code: error.code,
    };
  }

  return { tier: 'none_or_isolated' };
}

function accessWasLost(
  path: string,
  error: unknown,
  provenance?: AuthProvenanceEcho | null,
): boolean {
  if (!(error instanceof AgentHubApiError) || path.startsWith('/api/auth/')) return false;
  const classified = classifyCookieErrorRecovery(path, error, provenance);
  return (
    classified.tier === 'tier2_space_loss' ||
    classified.tier === 'tier3_resource_loss' ||
    classified.tier === 'tier4_account_loss'
  );
}

export async function guardAccess<T>(
  path: string,
  request: Promise<T>,
  getProvenance?: () => AuthProvenanceEcho | null,
): Promise<T> {
  const started = generation;
  try {
    const result = await request;
    if (started !== generation) throw new DOMException('Access context changed', 'AbortError');
    return result;
  } catch (error) {
    if (started !== generation) throw new DOMException('Access context changed', 'AbortError');
    const provenance = getProvenance ? getProvenance() : null;
    if (error instanceof AgentHubApiError && !path.startsWith('/api/auth/')) {
      const classified = classifyCookieErrorRecovery(path, error, provenance);
      if (
        provenance?.credentialSelected === 'cookie' &&
        cookieRecoveryListeners.size > 0 &&
        (classified.tier === 'tier2_space_loss' ||
          classified.tier === 'tier3_resource_loss' ||
          classified.tier === 'tier4_account_loss')
      ) {
        for (const cb of [...cookieRecoveryListeners]) {
          cb({ path, error, provenance, classification: classified });
        }
      }
    }
    if (listeners.size && accessWasLost(path, error, provenance)) {
      invalidateAccessContext();
    }
    throw error;
  }
}
