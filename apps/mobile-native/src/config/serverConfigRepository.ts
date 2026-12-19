import { validateServerUrl, type ServerConfig } from './serverConfig';

export interface SecureKeyValueStore {
  getItem(key: string): Promise<string | null>;
  setItem(key: string, value: string): Promise<void>;
  deleteItem(key: string): Promise<void>;
}

const SERVER_CONFIG_KEY = 'agenthub.server-config.v1';
const DEFAULT_SAVE_TIMEOUT_MS = 1_500;

const storeWriteQueues = new WeakMap<SecureKeyValueStore, Promise<void>>();

function enqueueStoreMutation(
  storage: SecureKeyValueStore,
  op: () => Promise<void>,
): Promise<void> {
  const prev = storeWriteQueues.get(storage) ?? Promise.resolve();
  const next = prev.catch(() => undefined).then(op);
  storeWriteQueues.set(
    storage,
    next.catch(() => undefined),
  );
  return next;
}

export class ServerConfigRepository {
  private volatileFallbackConfig: ServerConfig | null = null;

  constructor(private readonly storage: SecureKeyValueStore) {}

  async load(): Promise<ServerConfig | null> {
    const stored = await this.storage.getItem(SERVER_CONFIG_KEY);
    if (!stored) {
      return this.volatileFallbackConfig;
    }

    try {
      const candidate = JSON.parse(stored) as Partial<ServerConfig>;
      if (
        typeof candidate.serverUrl !== 'string' ||
        typeof candidate.allowPrivateHttp !== 'boolean'
      ) {
        throw new Error('Invalid stored server configuration');
      }
      const result = validateServerUrl(candidate.serverUrl, {
        allowPrivateHttp: candidate.allowPrivateHttp,
      });
      if (!result.ok) throw new Error(result.reason);
      const valid = { serverUrl: result.url, allowPrivateHttp: candidate.allowPrivateHttp };
      this.volatileFallbackConfig = null;
      return valid;
    } catch {
      await enqueueStoreMutation(this.storage, () =>
        this.storage.deleteItem(SERVER_CONFIG_KEY),
      );
      return null;
    }
  }

  async loadWithTimeout(
    timeoutMs: number = DEFAULT_SAVE_TIMEOUT_MS,
  ): Promise<{ config: ServerConfig | null; timedOut: boolean }> {
    let timerId: ReturnType<typeof setTimeout> | null = null;
    const loadTask = this.load();
    const outcome = await Promise.race<
      { kind: 'done'; config: ServerConfig | null } | { kind: 'timeout' }
    >([
      loadTask.then((config) => ({ kind: 'done' as const, config })),
      new Promise<{ kind: 'timeout' }>((resolve) => {
        timerId = setTimeout(() => resolve({ kind: 'timeout' }), timeoutMs);
      }),
    ]);
    if (timerId !== null) {
      clearTimeout(timerId);
    }
    if (outcome.kind === 'timeout') {
      loadTask.catch(() => undefined);
      return { config: this.volatileFallbackConfig, timedOut: true };
    }
    return { config: outcome.config, timedOut: false };
  }

  async save(config: ServerConfig): Promise<ServerConfig> {
    const result = validateServerUrl(config.serverUrl, {
      allowPrivateHttp: config.allowPrivateHttp,
    });
    if (!result.ok) throw new Error(result.reason);
    const normalized = { serverUrl: result.url, allowPrivateHttp: config.allowPrivateHttp };
    await enqueueStoreMutation(this.storage, () =>
      this.storage.setItem(SERVER_CONFIG_KEY, JSON.stringify(normalized)),
    );
    this.volatileFallbackConfig = null;
    return normalized;
  }

  async saveWithBoundedFallback(
    config: ServerConfig,
    timeoutMs: number = DEFAULT_SAVE_TIMEOUT_MS,
  ): Promise<{
    config: ServerConfig;
    persistedImmediately: boolean;
    settlement: Promise<void>;
  }> {
    const result = validateServerUrl(config.serverUrl, {
      allowPrivateHttp: config.allowPrivateHttp,
    });
    if (!result.ok) throw new Error(result.reason);
    const normalized = { serverUrl: result.url, allowPrivateHttp: config.allowPrivateHttp };
    this.volatileFallbackConfig = normalized;

    let writeError: unknown = null;
    const settlement = enqueueStoreMutation(this.storage, async () => {
      try {
        await this.storage.setItem(SERVER_CONFIG_KEY, JSON.stringify(normalized));
      } catch (err) {
        writeError = err;
        throw err;
      }
    });

    let timerId: ReturnType<typeof setTimeout> | null = null;
    const race = await Promise.race<'settled' | 'timeout'>([
      settlement.then(
        () => 'settled' as const,
        () => 'settled' as const,
      ),
      new Promise<'timeout'>((resolve) => {
        timerId = setTimeout(() => resolve('timeout'), timeoutMs);
      }),
    ]);
    if (timerId !== null) {
      clearTimeout(timerId);
    }

    if (race === 'timeout') {
      settlement.catch(() => undefined);
      return {
        config: normalized,
        persistedImmediately: false,
        settlement: settlement.catch(() => undefined),
      };
    }

    if (writeError !== null) {
      this.volatileFallbackConfig = null;
      throw writeError;
    }

    this.volatileFallbackConfig = null;
    return {
      config: normalized,
      persistedImmediately: true,
      settlement,
    };
  }

  async clear(): Promise<void> {
    this.volatileFallbackConfig = null;
    await enqueueStoreMutation(this.storage, () =>
      this.storage.deleteItem(SERVER_CONFIG_KEY),
    );
  }
}
