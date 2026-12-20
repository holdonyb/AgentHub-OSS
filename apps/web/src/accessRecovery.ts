import { AgentHubApiError } from '@agenthub/client-core';
import { isHostedQuotaCode } from './features/hosted/quotaCodes';

let generation = 0;
const listeners = new Set<() => void>();

const PURGED_SESSION_STORAGE_PREFIXES = [
  'agenthub.assistant.v1:',
  'agenthub.handoff.v1:',
  'agenthub.organization.accept.v1:',
  'agenthub.organization.request.v1:',
  'agenthub.hosted.welcome.v1:',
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

function accessWasLost(path: string, error: unknown): boolean {
  if (!(error instanceof AgentHubApiError) || path.startsWith('/api/auth/')) return false;
  if (path.startsWith('/api/remote-assist/') && REMOTE_ASSIST_ACTIONABLE_CODES.has(error.code ?? '')) return false;
  // Missing model-context consent or subordinate subagent authority guardrails
  // are actionable boundaries, not lost access to the source or account.
  if ([
    'ASSISTANT_CONTEXT_NOT_ALLOWED',
    'HANDOFF_CONTEXT_NOT_ALLOWED',
    'SUBAGENT_DIRECT_MUTATION_FORBIDDEN',
    'SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN',
  ].includes(error.code ?? '')) return false;
  // A hosted usage limit rejects one request; the member still has access.
  if (isHostedQuotaCode(error.code)) return false;
  if (error.code === 'SPACE_MISMATCH') return true;
  if ([401, 403, 410].includes(error.status)) return true;
  if (error.status !== 404) return false;
  // Optional API families can return 404 on older servers. Missing concrete
  // resources, including resources concealed by ACL, must clear cached content.
  // Optional child records (such as a run control that has not been created)
  // use *_NOT_FOUND too, so that suffix alone cannot establish revoked access.
  return error.code === 'RESOURCE_ACCESS_DENIED'
    || ['SESSION_NOT_FOUND', 'WORKER_NOT_FOUND', 'TASK_NOT_FOUND',
      'WORK_GRAPH_TASK_NOT_FOUND', 'WORK_GRAPH_PROJECT_NOT_FOUND',
      'ORCHESTRATION_RUN_NOT_FOUND'].includes(error.code ?? '')
    || /^\/api\/(?:sync\/session|sessions|workers|tasks)\/[^/?]+(?:[/?]|$)/.test(path);
}

export async function guardAccess<T>(path: string, request: Promise<T>): Promise<T> {
  const started = generation;
  try {
    const result = await request;
    if (started !== generation) throw new DOMException('Access context changed', 'AbortError');
    return result;
  } catch (error) {
    if (started !== generation) throw new DOMException('Access context changed', 'AbortError');
    if (listeners.size && accessWasLost(path, error)) {
      invalidateAccessContext();
    }
    throw error;
  }
}
