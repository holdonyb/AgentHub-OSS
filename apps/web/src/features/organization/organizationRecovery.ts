// Persist only opaque request identity, never objective text or work instructions.
export async function organizationRequest(userId: string, spaceId: string, operation: string, payload: object) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(operation + JSON.stringify(payload)));
  const fingerprint = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, '0')).join('');
  const storageKey = `agenthub.organization.request.v1:${userId}:${spaceId}:${fingerprint}`;
  let requestKey: string | null = null;
  try { requestKey = sessionStorage.getItem(storageKey); } catch { /* Server receipts still protect retries within this page. */ }
  requestKey ??= crypto.randomUUID();
  try { sessionStorage.setItem(storageKey, requestKey); } catch { /* Optional browser storage. */ }
  return { requestKey, complete: () => { try { sessionStorage.removeItem(storageKey); } catch { /* Optional browser storage. */ } } };
}
