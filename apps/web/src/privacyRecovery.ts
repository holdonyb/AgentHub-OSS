export type PrivacyRecoveryTarget = { kind: 'user' | 'projects' | 'sessions'; id: string };

export interface PrivacyRecoveryPending extends PrivacyRecoveryTarget {
  userId: string;
  spaceId: string;
  expectedVersion: number;
}

const STORAGE_KEY = 'agenthub.privacy-pending.v1';

export function storedPrivacyRecovery(): PrivacyRecoveryPending[] {
  try {
    const records: unknown = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? '[]');
    return Array.isArray(records)
      ? records
          .filter(
            (item): item is PrivacyRecoveryPending =>
              Boolean(item)
              && typeof item === 'object'
              && typeof item.userId === 'string'
              && typeof item.spaceId === 'string'
              && typeof item.id === 'string'
              && ['user', 'projects', 'sessions'].includes(item.kind)
              && Number.isInteger(item.expectedVersion)
              && item.expectedVersion >= 0,
          )
          .map(({ userId, spaceId, kind, id, expectedVersion }) => ({ userId, spaceId, kind, id, expectedVersion }))
      : [];
  } catch {
    return [];
  }
}

export function rememberPrivacyRecovery(userId: string, spaceId: string, next: PrivacyRecoveryPending | null) {
  const records = storedPrivacyRecovery().filter((item) => item.userId !== userId || item.spaceId !== spaceId);
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(next ? [...records, next] : records));
  } catch {
    /* Live recovery remains available without storage. */
  }
}

export function clearPrivacyRecoveryForUser(userId: string) {
  try {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(storedPrivacyRecovery().filter((item) => item.userId !== userId)),
    );
  } catch {
    /* Optional browser storage. */
  }
}
