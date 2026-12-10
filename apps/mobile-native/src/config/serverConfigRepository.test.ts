import { createMobileApi } from '../api/mobileApi';
import { getActualBusinessDecrypts, resetActualBusinessDecrypts } from '../storage/chacha20Poly1305';
import { createInMemoryStorageDrivers, MobileReadonlySessionCache } from '../storage/readonlySessionCache';
import { ServerConfigRepository, type SecureKeyValueStore } from './serverConfigRepository';

class MemorySecureStore implements SecureKeyValueStore {
  values = new Map<string, string>();

  async getItem(key: string) {
    return this.values.get(key) ?? null;
  }

  async setItem(key: string, value: string) {
    this.values.set(key, value);
  }

  async deleteItem(key: string) {
    this.values.delete(key);
  }
}

describe('ServerConfigRepository', () => {
  it('persists and restores a validated server configuration', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage);

    await repository.save({
      serverUrl: 'http://100.64.12.34:43073',
      allowPrivateHttp: true,
    });

    await expect(repository.load()).resolves.toEqual({
      serverUrl: 'http://100.64.12.34:43073',
      allowPrivateHttp: true,
    });
  });

  it('rejects invalid configuration before writing SecureStore', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage);

    await expect(
      repository.save({ serverUrl: 'http://agenthub.example.com', allowPrivateHttp: true }),
    ).rejects.toThrow('private_http_only');
    expect(storage.values.size).toBe(0);
  });

  it('ignores corrupt or obsolete SecureStore values', async () => {
    const storage = new MemorySecureStore();
    storage.values.set('agenthub.server-config.v1', '{bad json');
    const repository = new ServerConfigRepository(storage);

    await expect(repository.load()).resolves.toBeNull();
    expect(storage.values.has('agenthub.server-config.v1')).toBe(false);
  });

  it('clears the persisted configuration', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage);
    await repository.save({ serverUrl: 'https://agenthub.example.com', allowPrivateHttp: false });

    await repository.clear();

    await expect(repository.load()).resolves.toBeNull();
  });

  it('allows real authenticated listSessions() under hanging save() in memory-noop and restores on reopen after delayed settlement on same store', async () => {
    resetActualBusinessDecrypts();
    const mem = createInMemoryStorageDrivers();
    const cache = new MobileReadonlySessionCache(mem.drivers);

    let releaseHangingWrite!: () => void;
    let pendingValueToCommit: { key: string; value: string } | null = null;
    const underlyingValues = new Map<string, string>();

    const hangingStore: SecureKeyValueStore = {
      async getItem(key) {
        return underlyingValues.get(key) ?? null;
      },
      setItem(key, value) {
        pendingValueToCommit = { key, value };
        return new Promise<void>((resolve) => {
          releaseHangingWrite = () => {
            if (pendingValueToCommit) {
              underlyingValues.set(pendingValueToCommit.key, pendingValueToCommit.value);
              pendingValueToCommit = null;
            }
            resolve();
          };
        });
      },
      async deleteItem(key) {
        underlyingValues.delete(key);
      },
    };

    const repo1 = new ServerConfigRepository(hangingStore);
    const saveOutcome = await repo1.saveWithBoundedFallback(
      { serverUrl: 'https://hanging-save.example.com/', allowPrivateHttp: false },
      25,
    );

    expect(saveOutcome.persistedImmediately).toBe(false);
    expect(saveOutcome.config).toEqual({
      serverUrl: 'https://hanging-save.example.com',
      allowPrivateHttp: false,
    });
    expect(underlyingValues.size).toBe(0);

    // Lock cache to memory-noop (0/0/0) while save() is still unsettled
    cache.forceMemoryNoop();
    expect(cache.getMode()).toBe('memory-noop');

    // Verify authenticated online login + me + listSessions() succeeds while save() is hanging!
    const seenHeaders: Array<Record<string, string>> = [];
    const api = createMobileApi(saveOutcome.config.serverUrl, async (input, init) => {
      const url = String(input);
      const hdrs = new Headers(init?.headers);
      seenHeaders.push(Object.fromEntries(hdrs.entries()));
      if (url.endsWith('/api/auth/login') || url.endsWith('/api/auth/me')) {
        return new Response(
          JSON.stringify({
            user: { id: 'u_hang', email: 'hang@example.com', role: 'owner' },
            csrf_token: 'csrf_hang',
            space: {
              space_id: 'sp_hang',
              name: 'Hang Space',
              slug: 'hang-space',
              mode: 'team',
              role: 'owner',
            },
          }),
          {
            status: 200,
            headers: {
              'content-type': 'application/json',
              'X-AgentHub-Credential-Selected': 'cookie',
              'X-AgentHub-Authenticated-Actor-Mode': 'cookie',
            },
          },
        );
      }
      if (url.includes('/api/sessions')) {
        return new Response(
          JSON.stringify({
            items: [
              {
                session_id: 'ses_online_under_hanging_save',
                title: 'Online Session Under Hanging Save',
                backend: 'codex',
                worker_id: 'wrk-1',
                status: 'ready',
                last_activity_at: '2026-12-07T00:00:00Z',
                updated_at: '2026-12-07T00:00:00Z',
              },
            ],
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        );
      }
      throw new Error(`Unexpected URL ${url}`);
    });

    await api.login('hang@example.com', 'secret123');
    await api.me();
    const sessions = await api.listSessions({ archived: false, include_subagents: true });
    expect(sessions.items).toHaveLength(1);
    expect(sessions.items[0]?.session_id).toBe('ses_online_under_hanging_save');
    expect(seenHeaders[seenHeaders.length - 1]?.['x-agenthub-space']).toBe('sp_hang');
    expect(getActualBusinessDecrypts()).toBe(0);
    expect(cache.metrics.businessHits).toBe(0);
    expect(cache.metrics.businessWrites).toBe(0);

    // Now settle the delayed SecureStore write on the SAME store and reopen a fresh repository!
    releaseHangingWrite();
    await saveOutcome.settlement;

    const reopenedRepo = new ServerConfigRepository(hangingStore);
    await expect(reopenedRepo.load()).resolves.toEqual({
      serverUrl: 'https://hanging-save.example.com',
      allowPrivateHttp: false,
    });
  });
});
