import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiGet } from './api';
import { clearAgentHubSessionStorage, subscribeAccessLoss } from './accessRecovery';

const cleanups: Array<() => void> = [];
afterEach(() => { cleanups.splice(0).forEach((cleanup) => cleanup()); vi.unstubAllGlobals(); });
const response = (status: number, code?: string) => new Response(JSON.stringify({ detail: { code } }), { status });

describe('access recovery request boundary', () => {
  it.each([
    [401, undefined], [403, undefined], [404, 'RESOURCE_ACCESS_DENIED'], [404, undefined],
    [410, 'SESSION_CONTENT_DELETED'], [409, 'SPACE_MISMATCH'],
  ])('invalidates private views on session denial %s %s', async (status, code) => {
    const lost = vi.fn();
    cleanups.push(subscribeAccessLoss(lost));
    vi.stubGlobal('fetch', vi.fn(async () => response(Number(status), code as string | undefined)));
    await expect(apiGet('/api/sync/session/private-session')).rejects.toMatchObject({ status });
    expect(lost).toHaveBeenCalledOnce();
  });

  it.each([
    ['/api/tasks', 404, undefined], ['/api/external/clients', 404, undefined],
    ['/api/sync/session/private-session', 503, undefined],
    ['/api/sessions/private-session/controls', 409, 'SESSION_STALE'],
    ['/api/auth/login', 401, undefined],
    ['/api/assistant/threads/thread-1/turns', 403, 'ASSISTANT_CONTEXT_NOT_ALLOWED'],
    ['/api/sessions/sub-1/input', 403, 'SUBAGENT_DIRECT_MUTATION_FORBIDDEN'],
    ['/api/sessions/sub-1/controls', 403, 'SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN'],
    ['/api/orchestration/v1/work-runs/run-1/control', 404, 'ORCHESTRATION_RUN_CONTROL_NOT_FOUND'],
  ])('preserves the view for optional, transient, or ordinary conflict responses: %s %s', async (path, status, code) => {
    const lost = vi.fn();
    cleanups.push(subscribeAccessLoss(lost));
    vi.stubGlobal('fetch', vi.fn(async () => response(Number(status), code as string | undefined)));
    await expect(apiGet(String(path))).rejects.toMatchObject({ status });
    expect(lost).not.toHaveBeenCalled();
  });

  it.each([
    ['/api/assistant/threads/thread-1/turns', 403, 'HOSTED_QUOTA_EXCEEDED'],
    ['/api/assistant/threads/thread-1/turns', 403, 'TURN_LIMIT_REACHED'],
    ['/api/assistant/cloud-runtime/stop', 403, 'MACHINE_LIMIT_EXCEEDED'],
    ['/api/assistant/threads/thread-1/turns', 402, undefined],
    ['/api/assistant/threads/thread-1/turns', 503, 'CLOUD_RUNTIME_PROVISIONING'],
  ])('keeps the member signed in when a hosted allowance or machine start rejects one request: %s %s %s', async (path, status, code) => {
    const lost = vi.fn();
    cleanups.push(subscribeAccessLoss(lost));
    vi.stubGlobal('fetch', vi.fn(async () => response(Number(status), code as string | undefined)));
    await expect(apiGet(String(path))).rejects.toMatchObject({ status });
    expect(lost).not.toHaveBeenCalled();
  });

  it('still treats a plain denial on the assistant as lost access', async () => {
    const lost = vi.fn();
    cleanups.push(subscribeAccessLoss(lost));
    vi.stubGlobal('fetch', vi.fn(async () => response(403, 'FORBIDDEN')));
    await expect(apiGet('/api/assistant/threads/thread-1/turns')).rejects.toMatchObject({ status: 403 });
    expect(lost).toHaveBeenCalledOnce();
  });

  it('still discards cached Work when the run itself is no longer available', async () => {
    const lost = vi.fn();
    cleanups.push(subscribeAccessLoss(lost));
    vi.stubGlobal('fetch', vi.fn(async () => response(404, 'ORCHESTRATION_RUN_NOT_FOUND')));
    await expect(apiGet('/api/orchestration/v1/work-runs/run-1/control')).rejects.toMatchObject({ status: 404 });
    expect(lost).toHaveBeenCalledOnce();
  });

  it('does not classify a transport failure as revoked access', async () => {
    const lost = vi.fn();
    cleanups.push(subscribeAccessLoss(lost));
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline'); }));
    await expect(apiGet('/api/sync/session/private-session')).rejects.toThrow('offline');
    expect(lost).not.toHaveBeenCalled();
  });

  it('fences a late successful response from before the denial', async () => {
    let resolveLate!: (response: Response) => void;
    vi.stubGlobal('fetch', vi.fn((path: string) => path === '/api/tasks/old'
      ? new Promise<Response>((resolve) => { resolveLate = resolve; })
      : Promise.resolve(response(403, 'RESOURCE_ACCESS_DENIED'))));
    const lost = vi.fn();
    cleanups.push(subscribeAccessLoss(lost));
    const late = apiGet('/api/tasks/old');
    const lateResult = expect(late).rejects.toMatchObject({ name: 'AbortError' });
    await expect(apiGet('/api/sync/session/private-session')).rejects.toMatchObject({ status: 403 });
    resolveLate(new Response(JSON.stringify({ private_text: 'must not reappear' })));
    await lateResult;
    expect(lost).toHaveBeenCalledOnce();
  });

  it('purges assistant, handoff, organization accept, and privacy recovery sessionStorage keys while preserving unrelated keys', () => {
    const store = new Map<string, string>([
      ['agenthub.assistant.v1:user-a:space-a', '{"threadId":"t-1"}'],
      ['agenthub.handoff.v1:user-a:space-a:sess-1', '{"job_id":"j-1"}'],
      ['agenthub.organization.accept.v1:user-a:assign-1', 'req-1'],
      ['agenthub.privacy-pending.v1', '[{"userId":"user-a"}]'],
      ['agenthub.signed-out.v1', 'complete'],
    ]);
    vi.stubGlobal('sessionStorage', {
      get length() { return store.size; },
      key: (index: number) => [...store.keys()][index] ?? null,
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => { store.set(key, value); },
      removeItem: (key: string) => { store.delete(key); },
    });

    clearAgentHubSessionStorage();

    expect(store.has('agenthub.assistant.v1:user-a:space-a')).toBe(false);
    expect(store.has('agenthub.handoff.v1:user-a:space-a:sess-1')).toBe(false);
    expect(store.has('agenthub.organization.accept.v1:user-a:assign-1')).toBe(false);
    expect(store.has('agenthub.privacy-pending.v1')).toBe(false);
    expect(store.get('agenthub.signed-out.v1')).toBe('complete');
  });

  it('forgets the hosted welcome of the previous identity while keeping the selected space', () => {
    sessionStorage.setItem('agenthub.hosted.welcome.v1:user-a:space-a', '1');
    sessionStorage.setItem('agenthub.active-space.v1', 'space-a');
    clearAgentHubSessionStorage();
    expect(sessionStorage.getItem('agenthub.hosted.welcome.v1:user-a:space-a')).toBeNull();
    expect(sessionStorage.getItem('agenthub.active-space.v1')).toBe('space-a');
    sessionStorage.clear();
  });
});
