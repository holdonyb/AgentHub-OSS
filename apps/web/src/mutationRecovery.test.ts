import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const storageKey = 'agenthub.work-mutations.v1';
const path = '/api/work-graph/v2/tasks/work-1/execution-plan';
const body = { mutation_id: 'mutation-1', objective_markdown: 'PRIVATE WORK CONTENT', csrf_token: 'PRIVATE TOKEN' };
async function journal(userId = 'user-1') {
  const module = await import('./mutationRecovery');
  module.setAuthenticatedUser(userId);
  return module;
}
async function reload(userId = 'user-1') { vi.resetModules(); return journal(userId); }

describe('mutation recovery journal', () => {
  beforeEach(() => { vi.resetModules(); sessionStorage.clear(); localStorage.clear(); });
  afterEach(() => { vi.restoreAllMocks(); sessionStorage.clear(); });

  it('journals voice confirmations without retaining the confirmation token or voice content', async () => {
    const current = await journal();
    const voicePath = '/api/voice-actions/v1/previews/preview-1/commit';
    await expect(current.trackWorkMutation(voicePath, { mutation_id: 'voice-mutation',
      confirmation_token: 'PRIVATE VOICE TOKEN', prompt: 'PRIVATE VOICE CONTENT' }, 'space-1', async () => { throw new TypeError('response lost'); })).rejects.toThrow();
    const raw = sessionStorage.getItem(storageKey)!;
    expect(raw).not.toContain('PRIVATE');
    expect(raw).not.toContain('confirmation_token');
    const restored = await reload();
    expect(restored.getRecoverableMutations('space-1')).toEqual([expect.objectContaining({ mutationId: 'voice-mutation', path: voicePath })]);
  });

  it('exposes an unresolved action immediately when its target form is detached', async () => {
    const current = await journal();
    await expect(current.trackWorkMutation(path, body, 'space-1', async () => { throw new TypeError('response lost'); })).rejects.toThrow();
    expect(current.getRecoverableMutations('space-1')).toEqual([]);
    current.releaseMutationForRecovery('user-1', 'space-1', 'mutation-1');
    expect(current.getRecoverableMutations('space-1')).toEqual([expect.objectContaining({ mutationId: 'mutation-1' })]);
    current.setAuthenticatedUser('user-2');
    expect(current.getRecoverableMutations('space-1')).toEqual([]);
  });

  it('stores only account-scoped metadata before sending and exposes it only after a document reload', async () => {
    const current = await journal();
    const send = vi.fn(async () => {
      const raw = sessionStorage.getItem(storageKey)!;
      expect(JSON.parse(raw)).toEqual([{ userId: 'user-1', spaceId: 'space-1', mutationId: 'mutation-1', path, createdAt: expect.any(Number), uncertain: false }]);
      expect(raw).not.toContain('PRIVATE');
      expect(localStorage.length).toBe(0);
      throw new TypeError('lost response');
    });
    await expect(current.trackWorkMutation(path, body, 'space-1', send)).rejects.toThrow('lost response');
    expect(current.getRecoverableMutations('space-1')).toEqual([]);
    const restored = await reload();
    expect(restored.getRecoverableMutations('space-1')).toEqual([expect.objectContaining({ mutationId: 'mutation-1', uncertain: true })]);
    expect(send).toHaveBeenCalledOnce();
  });

  it('clears successful and definitive rejected writes, but preserves denied replays after an unknown result', async () => {
    const current = await journal();
    const { AgentHubApiError } = await import('@agenthub/client-core');
    await current.trackWorkMutation(path, body, 'space-1', async () => ({ ok: true }));
    expect(sessionStorage.getItem(storageKey)).toBeNull();
    await expect(current.trackWorkMutation(path, body, 'space-1', async () => { throw new AgentHubApiError({ message: 'Invalid', status: 422 }); })).rejects.toThrow();
    expect(sessionStorage.getItem(storageKey)).toBeNull();
    await expect(current.trackWorkMutation(path, body, 'space-1', async () => { throw new TypeError('lost'); })).rejects.toThrow();
    await expect(current.trackWorkMutation(path, body, 'space-1', async () => { throw new AgentHubApiError({ message: 'Denied', status: 403 }); })).rejects.toThrow();
    expect(JSON.parse(sessionStorage.getItem(storageKey)!)).toEqual([expect.objectContaining({ uncertain: true })]);
    await current.trackWorkMutation(path, body, 'space-1', async () => ({ ok: true }));
    expect(sessionStorage.getItem(storageKey)).toBeNull();
  });

  it('isolates accounts and spaces and clears only the signed-out account', async () => {
    const current = await journal();
    await expect(current.trackWorkMutation(path, body, 'space-1', async () => { throw new TypeError('lost'); })).rejects.toThrow();
    const other = await reload('user-2');
    expect(other.getRecoverableMutations('space-1')).toEqual([]);
    await expect(other.trackWorkMutation(path, { mutation_id: 'other-mutation' }, 'space-1', async () => { throw new TypeError('lost'); })).rejects.toThrow();
    other.setAuthenticatedUser('user-1');
    expect(other.getRecoverableMutations('space-2')).toEqual([]);
    expect(other.getRecoverableMutations('space-1')).toHaveLength(1);
    other.setAuthenticatedUser(null, true);
    const next = await reload('user-2');
    expect(next.getRecoverableMutations('space-1')).toEqual([expect.objectContaining({ mutationId: 'other-mutation' })]);
    next.setAuthenticatedUser('user-1');
    expect(next.getRecoverableMutations('space-1')).toEqual([]);
  });

  it('does not recreate private recovery state when a request fails after logout', async () => {
    const current = await journal();
    let reject!: (cause: Error) => void;
    const task = current.trackWorkMutation(path, body, 'space-1', () => new Promise((_done, fail) => { reject = fail; }));
    current.setAuthenticatedUser(null, true);
    reject(new TypeError('late failure'));
    await expect(task).rejects.toThrow('late failure');
    expect(sessionStorage.getItem(storageKey)).toBeNull();
  });

  it('blocks new writes while an earlier document has an unconfirmed result', async () => {
    const current = await journal();
    await expect(current.trackWorkMutation(path, body, 'space-1', async () => { throw new TypeError('lost'); })).rejects.toThrow();
    const restored = await reload();
    const send = vi.fn();
    await expect(restored.trackWorkMutation(path, { mutation_id: 'fresh' }, 'space-1', send)).rejects.toMatchObject({ code: 'WORK_MUTATION_CONFIRMATION_PENDING' });
    expect(send).not.toHaveBeenCalled();
    expect(restored.getRecoverableMutations('space-1')).toHaveLength(1);
  });

  it('does not persist unrelated API bodies and permits live operation when storage is unavailable', async () => {
    const current = await journal();
    await current.trackWorkMutation('/api/sessions/session-1/input', body, 'space-1', async () => 'done');
    expect(sessionStorage.getItem(storageKey)).toBeNull();
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('Storage disabled'); });
    const send = vi.fn().mockResolvedValue('done');
    await expect(current.trackWorkMutation(path, body, 'space-1', send)).resolves.toBe('done');
    expect(send).toHaveBeenCalledOnce();
  });

  it('tracks session deletion metadata without its timestamp or content', async () => {
    const current = await journal();
    const deletePath = '/api/privacy/v1/sessions/session-1/delete';
    await expect(current.trackWorkMutation(deletePath, { mutation_id: 'delete-1', expected_updated_at: 'private-version', text: 'private content' }, 'space-1', async () => { throw new TypeError('lost'); })).rejects.toThrow();
    const serialized = sessionStorage.getItem(storageKey)!;
    expect(serialized).not.toMatch(/private-version|private content|expected_updated_at/);
    const restored = await reload();
    expect(restored.getRecoverableMutations('space-1')).toEqual([expect.objectContaining({ mutationId: 'delete-1', path: deletePath })]);
  });
});
