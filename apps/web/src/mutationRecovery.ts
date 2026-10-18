import { AgentHubApiError } from '@agenthub/client-core';

const STORAGE_KEY = 'agenthub.work-mutations.v1';
export const MUTATION_RECOVERY_EVENT = 'agenthub:mutation-recovery';
export interface MutationRecord {
  userId: string;
  spaceId: string;
  mutationId: string;
  path: string;
  createdAt: number;
  uncertain: boolean;
}
let authenticatedUserId: string | null = null;
// This set is deliberately not persisted. The live form owns its exact retry;
// only a new document recovers requests whose form and body were lost.
const liveRequests = new Set<string>();
const keyOf = (record: Pick<MutationRecord, 'userId' | 'spaceId' | 'mutationId'>) => JSON.stringify([record.userId, record.spaceId, record.mutationId]);
const isTrackedPath = (path: string) => /^\/api\/(?:(?:work-graph\/v2|orchestration\/v1|resource-access\/v1|voice-actions\/v1)\/[^?#]+|privacy\/v1\/sessions\/[^/?#]+\/delete)$/.test(path) && path.length <= 2048;

function readRecords(): MutationRecord[] {
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? '[]');
    if (!Array.isArray(value)) return [];
    return value.filter((item): item is MutationRecord => item && typeof item === 'object'
      && typeof item.userId === 'string' && typeof item.spaceId === 'string' && typeof item.mutationId === 'string'
      && typeof item.path === 'string' && isTrackedPath(item.path) && typeof item.createdAt === 'number'
      && Number.isFinite(item.createdAt) && typeof item.uncertain === 'boolean')
      .map(({ userId, spaceId, mutationId, path, createdAt, uncertain }) => ({ userId, spaceId, mutationId, path, createdAt, uncertain }));
  } catch { return []; }
}
function writeRecords(records: MutationRecord[]) {
  try {
    if (records.length) sessionStorage.setItem(STORAGE_KEY, JSON.stringify(records));
    else sessionStorage.removeItem(STORAGE_KEY);
  } catch { /* Storage-disabled browsers keep live request retry without reload recovery. */ }
  window.dispatchEvent(new Event(MUTATION_RECOVERY_EVENT));
}

export function setAuthenticatedUser(userId: string | null, clearRecovery = false) {
  if (clearRecovery && authenticatedUserId) {
    const oldUserId = authenticatedUserId;
    writeRecords(readRecords().filter((record) => record.userId !== oldUserId));
    for (const key of liveRequests) { if ((JSON.parse(key) as string[])[0] === oldUserId) liveRequests.delete(key); }
  }
  authenticatedUserId = userId;
}
export const getAuthenticatedUser = () => authenticatedUserId;
export function getRecoverableMutations(spaceId: string): MutationRecord[] {
  if (!authenticatedUserId) return [];
  return readRecords().filter((record) => record.userId === authenticatedUserId && record.spaceId === spaceId && !liveRequests.has(keyOf(record)));
}
export function clearRecoveredMutation(record: MutationRecord) {
  if (record.userId !== authenticatedUserId) return;
  writeRecords(readRecords().filter((item) => keyOf(item) !== keyOf(record)));
  liveRequests.delete(keyOf(record));
}

// When a form loses its target, its body can no longer be retried in that form.
// Keep the metadata and expose it to the read-only recovery flow immediately.
export function releaseMutationForRecovery(userId: string, spaceId: string, mutationId: string) {
  liveRequests.delete(keyOf({ userId, spaceId, mutationId }));
  window.dispatchEvent(new Event(MUTATION_RECOVERY_EVENT));
}

export async function trackWorkMutation<T>(path: string, body: unknown, spaceId: string | undefined, send: () => Promise<T>): Promise<T> {
  const mutationId = body && typeof body === 'object' && 'mutation_id' in body ? body.mutation_id : undefined;
  if (!authenticatedUserId || !spaceId || !isTrackedPath(path) || typeof mutationId !== 'string' || !mutationId || mutationId.length > 256) return send();
  if (getRecoverableMutations(spaceId).length) throw new AgentHubApiError({ status: 409, code: 'WORK_MUTATION_CONFIRMATION_PENDING', message: 'Confirm the previous Work operation before submitting another.' });
  const identity = { userId: authenticatedUserId, spaceId, mutationId };
  const key = keyOf(identity);
  const previous = readRecords().find((record) => keyOf(record) === key);
  const record: MutationRecord = { ...identity, path, createdAt: previous?.createdAt ?? Date.now(), uncertain: previous?.uncertain ?? false };
  liveRequests.add(key);
  // An allowlist is intentional: no request body, notes, files, headers or CSRF token.
  writeRecords([...readRecords().filter((item) => keyOf(item) !== key), record]);
  try {
    const result = await send();
    if (authenticatedUserId === record.userId) clearRecoveredMutation(record);
    return result;
  } catch (error) {
    if (authenticatedUserId === record.userId) {
      const denied = error instanceof AgentHubApiError && [401, 403, 404].includes(error.status);
      const definitive = error instanceof AgentHubApiError && error.status >= 400 && error.status < 500 && error.status !== 408
        && !(record.uncertain && denied);
      if (definitive) clearRecoveredMutation(record);
      else writeRecords([...readRecords().filter((item) => keyOf(item) !== key), { ...record, uncertain: true }]);
    }
    throw error;
  }
}
