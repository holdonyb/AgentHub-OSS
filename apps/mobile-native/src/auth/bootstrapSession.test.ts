import { AgentHubApiError } from '@agenthub/client-core';
import type { MobileApi, NativeAuthPayload } from '../api/mobileApi';
import type { ServerConfig } from '../config/serverConfig';
import { getActualBusinessDecrypts, resetActualBusinessDecrypts } from '../storage/chacha20Poly1305';
import {
  beginNativeRevocationWitnesses,
  createInMemoryStorageDrivers,
  executeGuardedNativeLogin,
  isOriginAuthTransportLocked,
  MobileReadonlySessionCache,
  persistActiveAuthLease,
  resetDefaultMobileReadonlyCacheForTesting,
  RO_CACHE_SLOT_COUNT,
  RO_SESSION_LEASE_KEY,
  roCacheSlotKey,
} from '../storage/readonlySessionCache';
import { bootstrapSession, type BootstrapBranchNumber } from './bootstrapSession';

const config: ServerConfig = {
  serverUrl: 'https://agenthub.example.com',
  allowPrivateHttp: false,
};

const authPayload: NativeAuthPayload = {
  user: { id: 'user-1', email: 'owner@example.com', role: 'owner' },
  csrf_token: 'csrf',
  space: { space_id: 'sp-1', name: 'Space 1', slug: 'space-1', mode: 'team', role: 'owner' },
};

function apiWithMe(me: MobileApi['me']): Pick<MobileApi, 'me'> {
  return { me };
}

beforeEach(() => {
  const mem = createInMemoryStorageDrivers();
  resetDefaultMobileReadonlyCacheForTesting(mem.drivers);
  resetActualBusinessDecrypts();
});

describe('bootstrapSession', () => {
  it('routes first launch to server setup without creating an API client', async () => {
    const createApi = jest.fn();

    await expect(bootstrapSession({ load: async () => null }, createApi)).resolves.toEqual({
      route: 'server-setup',
      config: null,
      auth: null,
      error: null,
    });
    expect(createApi).not.toHaveBeenCalled();
  });

  it('routes SecureStore failures to setup with a visible error', async () => {
    const createApi = jest.fn();

    await expect(
      bootstrapSession(
        { load: async () => Promise.reject(new Error('Secure storage unavailable')) },
        createApi,
      ),
    ).resolves.toEqual({
      route: 'server-setup',
      config: null,
      auth: null,
      error: 'Secure storage unavailable',
    });
    expect(createApi).not.toHaveBeenCalled();
  });

  it('restores an authenticated cookie session', async () => {
    const createApi = jest.fn(() => apiWithMe(async () => authPayload));

    await expect(bootstrapSession({ load: async () => config }, createApi)).resolves.toEqual({
      route: 'main',
      config,
      auth: authPayload,
      error: null,
    });
  });

  it('routes expired sessions to login without hiding the configured server', async () => {
    const unauthorized = new AgentHubApiError({
      status: 401,
      code: 'AUTH_REQUIRED',
      message: 'Authentication required',
    });
    const createApi = jest.fn(() => apiWithMe(async () => Promise.reject(unauthorized)));

    await expect(bootstrapSession({ load: async () => config }, createApi)).resolves.toEqual({
      route: 'login',
      config,
      auth: null,
      error: null,
    });
  });

  it('keeps connection failures visible on the login route', async () => {
    const createApi = jest.fn(() =>
      apiWithMe(async () => Promise.reject(new Error('Network request failed'))),
    );

    await expect(bootstrapSession({ load: async () => config }, createApi)).resolves.toEqual({
      route: 'login',
      config,
      auth: null,
      error: 'Network request failed',
    });
  });

  it('enforces the full 7-branch restart table with separated cache-n0-init.json and auth-lease-init.json and holds originAuthTransportMap across settlement', async () => {
    const mem = createInMemoryStorageDrivers();
    const cache = new MobileReadonlySessionCache(mem.drivers);
    let currentConfig: ServerConfig | null = { ...config };
    const repo = {
      load: async () => currentConfig,
      clear: async () => {
        currentConfig = null;
      },
    };

    const seedEncryptedScope = async () => {
      await cache.bootPrePolicyZeroDecrypt();
      const b0 = await cache.activateScopeAndCaptureBinding({
        origin: config.serverUrl,
        userId: authPayload.user.id,
        spaceId: 'sp-1',
      });
      const adm = await cache.applyPolicyDecision({
        capturedBinding: b0!,
        decisionInput: {
          localAdminDisabled: false,
          timedOut: false,
          httpStatus: 200,
          fromVerifiedHttpResponse: true,
          authMatched: true,
          settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
        },
      });
      await cache.writeCheckpoint(adm.activeBinding!, false, {
        rawItems: [
          {
            session_id: 'ses_b7',
            backend: 'codex',
            worker_id: 'wrk_1',
            title: 'Seeded',
            status: 'ready',
            updated_at: '2026-12-07T00:00:01.000000Z',
            last_activity_at: '2026-12-07T00:00:01.000000Z',
          },
        ],
        inboxCursor: '2026-12-07T00:00:01.000000Z|ses_b7',
        aclToken: `at2_${'1'.repeat(40)}`,
        paginationComplete: true,
      });
    };

    const countPopulatedSlotsAndDirs = async () => {
      let slots = 0;
      for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
        if ((await mem.drivers.secureStore.getItem(roCacheSlotKey(i))) !== null) slots++;
      }
      const dirs = (await mem.drivers.fileSystem.listDir(cache.payloadRootDir())).length;
      return { slots, dirs };
    };

    // --- Branch 6: N0 initialized before first me() interruption -> resumes Branch 6 and calls me() ---
    await cache.bootPrePolicyZeroDecrypt();
    expect(await mem.drivers.fileSystem.exists(cache.controlFilePath('cache-n0-init.json'))).toBe(true);
    expect(await mem.drivers.fileSystem.exists(cache.controlFilePath('auth-lease-init.json'))).toBe(false);

    let lockHeldDuringMe = false;
    let resolvedBranch: BootstrapBranchNumber | null = null;
    const b6Res = await bootstrapSession(
      repo,
      () =>
        apiWithMe(async () => {
          lockHeldDuringMe = isOriginAuthTransportLocked(config.serverUrl);
          return authPayload;
        }),
      { cache, onBranchResolved: (b) => (resolvedBranch = b) },
    );
    expect(lockHeldDuringMe).toBe(true);
    expect(resolvedBranch).toBe(6);
    expect(b6Res.route).toBe('main');
    expect(await mem.drivers.fileSystem.exists(cache.controlFilePath('auth-lease-init.json'))).toBe(true);

    // Seed cache data and test Branch 7: identical tuple -> ZERO lease writes!
    await seedEncryptedScope();
    resetActualBusinessDecrypts();
    let leaseSetSpyCount = 0;
    const origSetItem = mem.drivers.secureStore.setItem.bind(mem.drivers.secureStore);
    mem.drivers.secureStore.setItem = async (k, v) => {
      if (k === RO_SESSION_LEASE_KEY) leaseSetSpyCount += 1;
      return await origSetItem(k, v);
    };

    const b7Same = await bootstrapSession(
      repo,
      () => apiWithMe(async () => authPayload),
      { cache, onBranchResolved: (b) => (resolvedBranch = b) },
    );
    expect(resolvedBranch).toBe(7);
    expect(b7Same.route).toBe('main');
    expect(leaseSetSpyCount).toBe(0);
    expect(getActualBusinessDecrypts()).toBe(0);

    // Branch 7 offline/5xx: locks memory-noop, preserves unopened ciphertext AND preserves 'active' lease!
    const beforeOfflineInv = await countPopulatedSlotsAndDirs();
    expect(beforeOfflineInv.slots).toBe(1);
    const b7Offline = await bootstrapSession(
      repo,
      () => apiWithMe(async () => Promise.reject(new Error('503 Service Unavailable'))),
      { cache, onBranchResolved: (b) => (resolvedBranch = b) },
    );
    expect(resolvedBranch).toBe(7);
    expect(b7Offline.route).toBe('login');
    expect(cache.getMode()).toBe('memory-noop');
    const afterOfflineInv = await countPopulatedSlotsAndDirs();
    expect(afterOfflineInv.slots).toBe(1);
    const parsedLeaseAfterOffline = JSON.parse(
      (await mem.drivers.secureStore.getItem(RO_SESSION_LEASE_KEY))!,
    ) as { state: string };
    expect(parsedLeaseAfterOffline.state).toBe('active');

    // Branch 7 tuple change: wipes old gen and updates active lease tuple!
    const b7Changed = await bootstrapSession(
      repo,
      () =>
        apiWithMe(async () => ({
          ...authPayload,
          space: { space_id: 'sp-2', name: 'S2', slug: 's2', mode: 'team', role: 'owner' },
        })),
      { cache, onBranchResolved: (b) => (resolvedBranch = b) },
    );
    expect(resolvedBranch).toBe(7);
    expect(b7Changed.route).toBe('main');
    expect(leaseSetSpyCount).toBe(1);
    expect((await countPopulatedSlotsAndDirs()).slots).toBe(0);

    // Branch 3 ('logout' witness) -> wipes, does NOT call me(), 2nd restart hits Branch 4 and stays on 'login'!
    await seedEncryptedScope();
    await beginNativeRevocationWitnesses({
      action: 'logout',
      origin: config.serverUrl,
      cache,
    });
    const neverMe = jest.fn(async () => authPayload);
    const b3First = await bootstrapSession(repo, () => apiWithMe(neverMe), {
      cache,
      onBranchResolved: (b) => (resolvedBranch = b),
    });
    expect(resolvedBranch).toBe(3);
    expect(b3First.route).toBe('login');
    expect(neverMe).not.toHaveBeenCalled();
    expect((await countPopulatedSlotsAndDirs()).slots).toBe(0);

    const b3Second = await bootstrapSession(repo, () => apiWithMe(neverMe), {
      cache,
      onBranchResolved: (b) => (resolvedBranch = b),
    });
    expect(resolvedBranch).toBe(4);
    expect(b3Second.route).toBe('login');
    expect(neverMe).not.toHaveBeenCalled();

    // Branch 2 ('change_server' witness, including coalesced 'logout' + 'change_server') -> clears config, 2 restarts stay on 'server-setup'!
    await persistActiveAuthLease({
      origin: config.serverUrl,
      userId: 'user-1',
      spaceId: 'sp-1',
      cache,
    });
    await mem.drivers.fileSystem.writeText(
      cache.controlFilePath('revoke-lock.json'),
      JSON.stringify({
        schemaVersion: 2,
        action: 'logout',
        origin: 'https://agenthub.example.com',
        updatedAtMs: 100,
      }),
    );
    await mem.drivers.secureStore.setItem(
      RO_SESSION_LEASE_KEY,
      JSON.stringify({
        schemaVersion: 2,
        state: 'revoking',
        action: 'change_server',
        origin: 'https://agenthub.example.com',
        userId: null,
        spaceId: null,
        updatedAtMs: 100,
      }),
    );
    const b2First = await bootstrapSession(repo, () => apiWithMe(neverMe), {
      cache,
      onBranchResolved: (b) => (resolvedBranch = b),
    });
    expect(resolvedBranch).toBe(2);
    expect(b2First).toEqual({ route: 'server-setup', config: null, auth: null, error: null });

    const b2Second = await bootstrapSession(repo, () => apiWithMe(neverMe), {
      cache,
      onBranchResolved: (b) => (resolvedBranch = b),
    });
    expect(resolvedBranch).toBe(5);
    expect(b2Second).toEqual({ route: 'server-setup', config: null, auth: null, error: null });

    // Branch 6 space error distinct copy (403 SPACE_REQUIRED vs 409 SPACE_MISMATCH) + 2nd restart stays on 'login'!
    const mem6 = createInMemoryStorageDrivers();
    const cache6 = new MobileReadonlySessionCache(mem6.drivers);
    currentConfig = { ...config };
    const spaceReqErr = new AgentHubApiError({
      status: 403,
      code: 'SPACE_REQUIRED',
      message: '当前没有可访问的空间。',
    });
    const b6SpaceReq = await bootstrapSession(
      repo,
      () => apiWithMe(async () => Promise.reject(spaceReqErr)),
      { cache: cache6, onBranchResolved: (b) => (resolvedBranch = b) },
    );
    expect(resolvedBranch).toBe(6);
    expect(b6SpaceReq).toEqual({
      route: 'login',
      config,
      auth: null,
      error: '当前没有可访问的空间。',
    });
    const b6SpaceSecond = await bootstrapSession(repo, () => apiWithMe(neverMe), {
      cache: cache6,
      onBranchResolved: (b) => (resolvedBranch = b),
    });
    expect(resolvedBranch).toBe(4);
    expect(b6SpaceSecond.route).toBe('login');
    expect(neverMe).not.toHaveBeenCalled();

    // Branch 1: Control storage I/O throw -> memory-noop (0/0/0), preserves unopened files & revoking witness, does NOT call me()!
    const mem1 = createInMemoryStorageDrivers();
    const cache1 = new MobileReadonlySessionCache(mem1.drivers);
    await persistActiveAuthLease({
      origin: config.serverUrl,
      userId: 'user-1',
      spaceId: 'sp-1',
      cache: cache1,
    });
    mem1.drivers.secureStore.getItem = async (k) => {
      if (k === RO_SESSION_LEASE_KEY) throw new Error('Keychain hardware locked');
      return mem1.secureMap.get(k) ?? null;
    };
    resetActualBusinessDecrypts();
    const b1Res = await bootstrapSession(repo, () => apiWithMe(neverMe), {
      cache: cache1,
      onBranchResolved: (b) => (resolvedBranch = b),
    });
    expect(resolvedBranch).toBe(1);
    expect(b1Res.route).toBe('login');
    expect(cache1.getMode()).toBe('memory-noop');
    expect(getActualBusinessDecrypts()).toBe(0);
    expect(neverMe).not.toHaveBeenCalled();
  });

  it('verifies witness matrix including both local witnesses failing while server logout succeeded (401 on restart wipes all 16 slots + dirs) and login + fresh me() requirement', async () => {
    const mem = createInMemoryStorageDrivers();
    const cache = new MobileReadonlySessionCache(mem.drivers);
    await persistActiveAuthLease({
      origin: config.serverUrl,
      userId: 'user-1',
      spaceId: 'sp-1',
      cache,
    });
    await cache.bootPrePolicyZeroDecrypt();
    const b0 = await cache.activateScopeAndCaptureBinding({
      origin: config.serverUrl,
      userId: 'user-1',
      spaceId: 'sp-1',
    });
    await cache.applyPolicyDecision({
      capturedBinding: b0!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    expect(await mem.drivers.secureStore.getItem(roCacheSlotKey(1))).not.toBeNull();

    // Case (3): Both local witness writes failed before crash, BUT server logout succeeded!
    // Restart enters Branch 7 (since active lease remained), calls me() -> gets 401 -> wipes all 16 slots & dirs!
    const restart401 = await bootstrapSession(
      { load: async () => config },
      () =>
        apiWithMe(async () =>
          Promise.reject(
            new AgentHubApiError({ status: 401, code: 'AUTH_REQUIRED', message: 'Revoked' }),
          ),
        ),
      { cache },
    );
    expect(restart401.route).toBe('login');
    for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
      expect(await mem.drivers.secureStore.getItem(roCacheSlotKey(i))).toBeNull();
    }
    expect(await mem.drivers.fileSystem.listDir(cache.payloadRootDir())).toHaveLength(0);

    // Case (4): Only ONE witness fulfilled (revoke-lock.json fulfilled, sessionLease.v2 stayed 'active') -> readable 'revoking' beats 'active' and wipes!
    await persistActiveAuthLease({
      origin: config.serverUrl,
      userId: 'user-1',
      spaceId: 'sp-1',
      cache,
    });
    const bNext = await cache.activateScopeAndCaptureBinding({
      origin: config.serverUrl,
      userId: 'user-1',
      spaceId: 'sp-1',
    });
    await cache.applyPolicyDecision({
      capturedBinding: bNext!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    await mem.drivers.fileSystem.writeText(
      cache.controlFilePath('revoke-lock.json'),
      JSON.stringify({
        schemaVersion: 2,
        action: 'logout',
        origin: 'https://agenthub.example.com',
        updatedAtMs: 500,
      }),
    );
    const neverMe = jest.fn(async () => authPayload);
    const oneWitnessRestart = await bootstrapSession(
      { load: async () => config },
      () => apiWithMe(neverMe),
      { cache },
    );
    expect(oneWitnessRestart.route).toBe('login');
    expect(neverMe).not.toHaveBeenCalled();
    expect(await mem.drivers.fileSystem.listDir(cache.payloadRootDir())).toHaveLength(0);

    // Explicit re-login requires BOTH login() + fresh me() to succeed before writing 'active'!
    await expect(
      executeGuardedNativeLogin({
        serverUrl: config.serverUrl,
        api: {
          login: async () => authPayload,
          me: async () => Promise.reject(new Error('me failed after login')),
        },
        email: 'owner@example.com',
        password: 'pw',
        cache,
      }),
    ).rejects.toThrow('me failed after login');
    const leaseAfterFailedMe = JSON.parse(
      (await mem.drivers.secureStore.getItem(RO_SESSION_LEASE_KEY))!,
    ) as { state: string };
    expect(leaseAfterFailedMe.state).toBe('signed_out');
  });
});
