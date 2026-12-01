import { act, renderHook, waitFor } from '@testing-library/react';
import type { AgentGrantV1, AgentProfileV1, WorkProjectV2 } from '@agenthub/protocol';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';

import { apiGet, apiPatch, apiPost } from '../../api';
import { useAgentPool } from './useAgentPool';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPatch: vi.fn(), apiPost: vi.fn() }));

const mockedApiGet = vi.mocked(apiGet);
const mockedApiPatch = vi.mocked(apiPatch);
const mockedApiPost = vi.mocked(apiPost);

const profile: AgentProfileV1 = {
  schema: 'orchestration.agent-profile.v1',
  profile_id: 'apf-private-codex',
  display_name: 'Release Codex',
  owner_type: 'user',
  owner_user_id: 'user-1',
  provider: 'codex',
  worker_selector: { worker_ids: ['worker-a'] },
  capabilities: ['code', 'git'],
  allowed_roles: ['implementer'],
  max_concurrency: 1,
  cost_priority: 10,
  status: 'ready',
  version: 1,
};

const project: WorkProjectV2 = {
  project_id: 'project-1', name: 'AgentHub', description_markdown: '',
  version: 1, graph_version: 2, archived: false,
};

const grant: AgentGrantV1 = {
  schema: 'orchestration.agent-grant.v1', grant_id: 'grant-1',
  profile_id: profile.profile_id, scope_type: 'project', project_id: project.project_id,
  task_head_id: null, allowed_roles: ['implementer'], authority_ceiling: 'write_workspace',
  expires_at: null, state: 'active', version: 1,
};

const input = {
  displayName: 'Release Codex', ownerType: 'user' as const, provider: 'codex' as const,
  workerIds: ['worker-a'], capabilities: ['code'], allowedRoles: ['implementer' as const],
  maxConcurrency: 1, costPriority: 10,
};
function loadPool(items: AgentProfileV1[] = []) {
  mockedApiGet.mockImplementation(async (url) => {
    if (url === '/api/orchestration/v1/agent-profiles') return { items };
    if (url === '/api/work-graph/v2/projects') return { items: [project] };
    return { items: [] };
  });
}

describe('useAgentPool', () => {
  beforeEach(() => {
    mockedApiGet.mockReset();
    mockedApiPatch.mockReset();
    mockedApiPost.mockReset();
  });

  it('loads visible profiles, projects, and tenant-scoped grants', async () => {
    mockedApiGet
      .mockResolvedValueOnce({ schema: 'orchestration.agent-profile-list.v1', items: [profile] })
      .mockResolvedValueOnce({ items: [project] })
      .mockResolvedValueOnce({ schema: 'orchestration.agent-grant-list.v1', items: [grant] });
    const { result } = renderHook(() => useAgentPool({ spaceId: 'space-1', enabled: true }));

    await waitFor(() => expect(result.current.grantsByProfile[profile.profile_id]).toEqual([grant]));
    expect(result.current.projects).toEqual([project]);
    expect(mockedApiGet).toHaveBeenNthCalledWith(
      3,
      '/api/orchestration/v1/agent-profiles/apf-private-codex/grants',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
  });

  it('creates profiles paused with no credential material in the request', async () => {
    mockedApiGet
      .mockResolvedValueOnce({ schema: 'orchestration.agent-profile-list.v1', items: [] })
      .mockResolvedValueOnce({ items: [project] });
    mockedApiPost.mockResolvedValueOnce(profile);
    const { result } = renderHook(() => useAgentPool({
      spaceId: 'space-1', csrfToken: 'csrf-1', enabled: true,
    }));
    await waitFor(() => expect(result.current.loading).toBe(false));

    await act(async () => result.current.createProfile({
      displayName: ' Release Codex ', ownerType: 'user', provider: 'codex',
      workerIds: ['worker-a', 'worker-a'], capabilities: ['code', 'git'],
      allowedRoles: ['implementer'], maxConcurrency: 1, costPriority: 10,
    }));

    expect(mockedApiPost).toHaveBeenCalledWith(
      '/api/orchestration/v1/agent-profiles',
      expect.objectContaining({
        mutation_id: expect.stringMatching(/^web-agent-pool-create-/),
        expected_version: 0,
        display_name: 'Release Codex',
        worker_selector: { worker_ids: ['worker-a'] },
        status: 'paused',
      }),
      'csrf-1',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
    expect(JSON.stringify(mockedApiPost.mock.calls[0])).not.toMatch(/credential|secret|token/i);
  });

  it('updates a profile and grants then revokes project access with frozen versions', async () => {
    mockedApiGet
      .mockResolvedValueOnce({ schema: 'orchestration.agent-profile-list.v1', items: [profile] })
      .mockResolvedValueOnce({ items: [project] })
      .mockResolvedValueOnce({ schema: 'orchestration.agent-grant-list.v1', items: [] });
    mockedApiPatch.mockResolvedValueOnce({ ...profile, display_name: 'Primary Codex', status: 'paused', version: 2 });
    mockedApiPost
      .mockResolvedValueOnce(grant)
      .mockResolvedValueOnce({ ...grant, state: 'revoked', version: 2 });
    const { result } = renderHook(() => useAgentPool({
      spaceId: 'space-1', csrfToken: 'csrf-1', enabled: true,
    }));
    await waitFor(() => expect(result.current.profiles).toEqual([profile]));

    await act(async () => result.current.updateProfile(profile, {
      displayName: 'Primary Codex', status: 'paused',
    }));
    expect(mockedApiPatch).toHaveBeenCalledWith(
      '/api/orchestration/v1/agent-profiles/apf-private-codex',
      expect.objectContaining({ expected_version: 1, status: 'paused' }),
      'csrf-1',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );

    await act(async () => result.current.createGrant({
      profileId: profile.profile_id,
      projectId: project.project_id,
      allowedRoles: ['implementer'],
      authorityCeiling: 'write_workspace',
    }));
    await act(async () => result.current.revokeGrant(grant));
    expect(mockedApiPost).toHaveBeenLastCalledWith(
      '/api/orchestration/v1/agent-grants/grant-1/revoke',
      expect.objectContaining({ expected_version: 1 }),
      'csrf-1',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
  });

  it('replays the identical uncertain mutation and blocks duplicate writes until it resolves', async () => {
    loadPool();
    mockedApiPost.mockRejectedValueOnce(new TypeError('response lost')).mockResolvedValueOnce(profile);
    const { result } = renderHook(() => useAgentPool({ spaceId: 'space-1', enabled: true }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => { await expect(result.current.createProfile(input)).rejects.toThrow('response lost'); });
    expect(result.current.uncertain).toBe(true);
    await act(async () => { await expect(result.current.createProfile({ ...input, displayName: 'duplicate' })).rejects.toThrow('PENDING'); });
    expect(mockedApiPost).toHaveBeenCalledTimes(1);
    await act(async () => result.current.retryMutation());
    expect(mockedApiPost.mock.calls[1]).toEqual(mockedApiPost.mock.calls[0]);
    expect(result.current.uncertain).toBe(false);
    expect(result.current.profiles).toEqual([profile]);
  });

  it('refreshes a definitive conflict and allows a fresh versioned explicit submission', async () => {
    loadPool([profile]);
    mockedApiPatch.mockRejectedValueOnce(new AgentHubApiError({ status: 409, code: 'AGENT_PROFILE_STALE_VERSION', message: 'stale' }));
    const { result } = renderHook(() => useAgentPool({ spaceId: 'space-1', enabled: true }));
    await waitFor(() => expect(result.current.profiles).toEqual([profile]));
    loadPool([{ ...profile, version: 3 }]);
    await act(async () => { await expect(result.current.updateProfile(profile, { displayName: 'Edited', status: 'paused' })).rejects.toThrow('stale'); });
    await waitFor(() => expect(result.current.profiles[0].version).toBe(3));
    expect(result.current.uncertain).toBe(false);
    mockedApiPatch.mockResolvedValueOnce({ ...profile, version: 4, display_name: 'Edited' });
    await act(async () => result.current.updateProfile(result.current.profiles[0], { displayName: 'Edited', status: 'paused' }));
    expect(mockedApiPatch.mock.calls[1][1]).toEqual(expect.objectContaining({ expected_version: 3 }));
    expect((mockedApiPatch.mock.calls[1][1] as { mutation_id: string }).mutation_id)
      .not.toBe((mockedApiPatch.mock.calls[0][1] as { mutation_id: string }).mutation_id);
  });

  it('does not populate the new Space from a late mutation response', async () => {
    loadPool();
    let finish!: (value: AgentProfileV1) => void;
    mockedApiPost.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    const { result, rerender } = renderHook(({ spaceId }) => useAgentPool({ spaceId, enabled: true }), { initialProps: { spaceId: 'space-1' } });
    await waitFor(() => expect(result.current.loading).toBe(false));
    let mutation!: Promise<AgentProfileV1>;
    act(() => { mutation = result.current.createProfile(input); });
    rerender({ spaceId: 'space-2' });
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => { finish(profile); await mutation; });
    expect(result.current.profiles).toEqual([]);
    expect(result.current.activeMutation).toBeNull();
    expect(result.current.mutationError).toBeNull();
    expect(mockedApiPost.mock.calls[0][3]).toEqual(expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
  });

  it('ignores old Space reads and clears pending retries after switching Space', async () => {
    loadPool();
    let finishRead!: (value: unknown) => void;
    mockedApiGet.mockImplementationOnce(() => new Promise((resolve) => { finishRead = resolve; }));
    const { result, rerender } = renderHook(({ spaceId }) => useAgentPool({ spaceId, enabled: true }), { initialProps: { spaceId: 'space-1' } });
    rerender({ spaceId: 'space-2' });
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => { finishRead({ items: [profile] }); });
    expect(result.current.profiles).toEqual([]);
    mockedApiPost.mockRejectedValueOnce(new TypeError('uncertain'));
    await act(async () => { await expect(result.current.createProfile(input)).rejects.toThrow(); });
    rerender({ spaceId: 'space-3' });
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => result.current.retryMutation());
    expect(mockedApiPost).toHaveBeenCalledTimes(1);
    expect(result.current.uncertain).toBe(false);
  });

  it('fails closed when disabled or read-only, including stale action callbacks', async () => {
    loadPool();
    const { result, rerender } = renderHook(({ enabled, writable }) => useAgentPool({ spaceId: 'space-1', enabled, writable }),
      { initialProps: { enabled: true, writable: true } });
    await waitFor(() => expect(result.current.loading).toBe(false));
    const staleCreate = result.current.createProfile;
    rerender({ enabled: true, writable: false });
    await expect(staleCreate(input)).rejects.toThrow('UNAVAILABLE');
    await expect(result.current.createProfile(input)).rejects.toThrow('UNAVAILABLE');
    rerender({ enabled: false, writable: true });
    await expect(result.current.createProfile(input)).rejects.toThrow('UNAVAILABLE');
    expect(mockedApiPost).not.toHaveBeenCalled();
  });

  it('rejects a second simultaneous action before React commits the busy state', async () => {
    loadPool();
    let finish!: (value: AgentProfileV1) => void;
    mockedApiPost.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    const { result } = renderHook(() => useAgentPool({ spaceId: 'space-1', enabled: true }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    let mutation!: Promise<AgentProfileV1>;
    await act(async () => {
      mutation = result.current.createProfile(input);
      await expect(result.current.createProfile(input)).rejects.toThrow('PENDING');
    });
    expect(mockedApiPost).toHaveBeenCalledTimes(1);
    await act(async () => { finish(profile); await mutation; });
  });

  it('keeps an uncertain revoke envelope through lost permission and requires a successful read before retry', async () => {
    loadPool([profile]);
    mockedApiPost.mockRejectedValueOnce(new TypeError('lost response'))
      .mockRejectedValueOnce(new AgentHubApiError({ status: 403, message: 'forbidden' }));
    const { result } = renderHook(() => useAgentPool({ spaceId: 'space-1', enabled: true }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => { await expect(result.current.revokeGrant(grant)).rejects.toThrow(); });
    await act(async () => { await expect(result.current.retryMutation()).rejects.toThrow('forbidden'); });
    expect(mockedApiPost.mock.calls[1]).toEqual(mockedApiPost.mock.calls[0]);
    expect(result.current.uncertain).toBe(true);
    expect(result.current.profiles).toEqual([]);
    expect(result.current.projects).toEqual([]);
    expect(result.current.grantsByProfile).toEqual({});
    await act(async () => { await expect(result.current.retryMutation()).rejects.toThrow('UNAVAILABLE'); });
    expect(mockedApiPost).toHaveBeenCalledTimes(2);
    act(() => result.current.retry());
    await waitFor(() => expect(result.current.profiles).toEqual([profile]));
    mockedApiPost.mockResolvedValueOnce({ ...grant, state: 'revoked', version: 2 });
    await act(async () => result.current.retryMutation());
    expect(mockedApiPost.mock.calls[2]).toEqual(mockedApiPost.mock.calls[0]);
    expect(result.current.uncertain).toBe(false);
  });

  it.each([401, 403, 404])('clears previously visible profiles and grants when refresh returns %s', async (status) => {
    mockedApiGet.mockImplementation(async (url) => {
      if (url === '/api/orchestration/v1/agent-profiles') return { items: [profile] };
      if (url === '/api/work-graph/v2/projects') return { items: [project] };
      return { items: [grant] };
    });
    const { result } = renderHook(() => useAgentPool({ spaceId: 'space-1', enabled: true }));
    await waitFor(() => expect(result.current.grantsByProfile[profile.profile_id]).toEqual([grant]));
    mockedApiGet.mockRejectedValue(new AgentHubApiError({ status, message: 'access removed' }));
    act(() => result.current.retry());
    await waitFor(() => expect(result.current.error).toBeTruthy());
    expect(result.current.profiles).toEqual([]);
    expect(result.current.projects).toEqual([]);
    expect(result.current.grantsByProfile).toEqual({});
    await expect(result.current.createProfile(input)).rejects.toThrow('UNAVAILABLE');
    expect(mockedApiPost).not.toHaveBeenCalled();
  });
});
