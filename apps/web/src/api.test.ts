import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest';
import { apiGet, apiPost, apiPatch, apiPutRaw, clearActiveSpace, getStoredSpaceId, selectSpaceAndReload, setAuthenticatedSpace, spaceResourceUrl } from './api';

beforeEach(() => {
  clearActiveSpace();
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })));
});
afterEach(() => { clearActiveSpace(); vi.unstubAllGlobals(); });

describe('space-scoped requests', () => {
  it('pins reads, writes, voice, and raw uploads to the authenticated space', async () => {
    setAuthenticatedSpace('spc-team');
    await apiGet('/api/workers');
    await apiPost('/api/voice/turn', { text: 'status' }, 'csrf');
    await apiPatch('/api/settings/preferences', {}, 'csrf');
    await apiPutRaw('/api/workspaces/files/transfers/one/content', new Blob(['a']), 'text/plain', 'csrf');
    const calls = vi.mocked(fetch).mock.calls;
    expect(calls).toHaveLength(4);
    for (const [, init] of calls) expect(init?.headers).toMatchObject({ 'X-AgentHub-Space': 'spc-team' });
    expect(calls[3][1]?.headers).toMatchObject({ 'X-CSRF-Token': 'csrf', 'Content-Type': 'text/plain' });
  });

  it('keeps old requests in the old space until the new document loads', async () => {
    setAuthenticatedSpace('spc-personal');
    const reload = vi.fn();
    selectSpaceAndReload('spc-team', reload);
    expect(reload).toHaveBeenCalledOnce();
    expect(getStoredSpaceId()).toBe('spc-team');
    await apiPost('/api/sessions/one/input', { prompt: 'original draft' });
    expect(vi.mocked(fetch).mock.calls[0][1]?.headers).toMatchObject({ 'X-AgentHub-Space': 'spc-personal' });
    expect(localStorage.getItem('agenthub.active-space.v1')).toBeNull();
  });

  it('clears the selected space before signing into another account', async () => {
    setAuthenticatedSpace('spc-personal');
    clearActiveSpace();
    await apiPost('/api/auth/login', { email: 'another@example.test' });
    expect(getStoredSpaceId()).toBeNull();
    expect(vi.mocked(fetch).mock.calls[0][1]?.headers).not.toHaveProperty('X-AgentHub-Space');
  });

  it('adds scope only to same-origin transfer content links', () => {
    setAuthenticatedSpace('spc-team');
    expect(spaceResourceUrl('/api/workspaces/files/transfers/xfr-1/content')).toBe('/api/workspaces/files/transfers/xfr-1/content?space_id=spc-team');
    expect(spaceResourceUrl('/api/workspaces/files/transfers/xfr-1/content?download=1')).toBe('/api/workspaces/files/transfers/xfr-1/content?download=1&space_id=spc-team');
    expect(spaceResourceUrl('https://example.test/api/workspaces/files/transfers/xfr-1/content')).toBe('https://example.test/api/workspaces/files/transfers/xfr-1/content');
    expect(spaceResourceUrl('/api/auth/me')).toBe('/api/auth/me');
  });
});
