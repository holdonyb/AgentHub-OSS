import { AgentHubApiError } from '@agenthub/client-core';
import { createMobileApi, type MobileApi, type NativeAuthPayload } from '../api/mobileApi';
import type { ServerConfig } from '../config/serverConfig';
import {
  clearSharedScopedSettingsCache,
  finalizeSignedOutLeaseAndWipe,
  getDefaultMobileReadonlyCache,
  inspectControlStateForBootstrap,
  normalizeOriginUrl,
  persistActiveAuthLease,
  recordMeBodyReceivedTimestamp,
  RO_CACHE_POLICY_TIMEOUT_MS,
  RO_SESSION_LEASE_KEY,
  runWithOriginAuthTransportLock,
  type MobileReadonlySessionCache,
  type SessionLeaseRecordV2,
} from '../storage/readonlySessionCache';
import { resolveAuthRoute, type AuthRoute } from './authRoute';

export interface ServerConfigLoader {
  load(): Promise<ServerConfig | null>;
  clear?(): Promise<void>;
}

export interface BootstrapSessionResult {
  route: AuthRoute;
  config: ServerConfig | null;
  auth: NativeAuthPayload | null;
  error: string | null;
}

export type BootstrapBranchNumber = 1 | 2 | 3 | 4 | 5 | 6 | 7;

export interface BootstrapSessionOptions {
  cache?: MobileReadonlySessionCache;
  controlTimeoutMs?: number;
  skipDualLegProbe?: boolean;
  onBranchResolved?: (branch: BootstrapBranchNumber) => void;
}

export type MobileApiFactory = (serverUrl: string) => Pick<MobileApi, 'me'>;

function withTimeout<T>(
  promise: Promise<T>,
  timeoutMs: number,
): Promise<{ timedOut: false; value: T } | { timedOut: true }> {
  let timerId: ReturnType<typeof setTimeout> | null = null;
  return Promise.race([
    promise.then((value) => {
      if (timerId !== null) clearTimeout(timerId);
      return { timedOut: false as const, value };
    }),
    new Promise<{ timedOut: true }>((resolve) => {
      timerId = setTimeout(() => resolve({ timedOut: true }), timeoutMs);
    }),
  ]);
}

function isDefiniteAuthOrSpaceDenial(error: unknown): error is AgentHubApiError {
  if (!(error instanceof AgentHubApiError)) return false;
  return (
    error.status === 401 ||
    error.status === 403 ||
    error.status === 410 ||
    error.code === 'SPACE_REQUIRED' ||
    error.code === 'SPACE_MISMATCH'
  );
}

export async function bootstrapSession(
  repository: ServerConfigLoader,
  createApi: MobileApiFactory = createMobileApi,
  options?: BootstrapSessionOptions,
): Promise<BootstrapSessionResult> {
  const cache = options?.cache ?? getDefaultMobileReadonlyCache();
  const timeoutMs = options?.controlTimeoutMs ?? RO_CACHE_POLICY_TIMEOUT_MS;
  clearSharedScopedSettingsCache();

  // First load server config with bounded timeout so we know the target origin for the reservation lock
  let config: ServerConfig | null = null;
  let configLoadError: unknown = null;
  let configLoadTimedOut = false;

  try {
    const loaded = await withTimeout(repository.load(), timeoutMs);
    if (loaded.timedOut) {
      configLoadTimedOut = true;
    } else {
      config = loaded.value;
    }
  } catch (err) {
    configLoadError = err;
  }

  const lockKey = config?.serverUrl ?? '__bootstrap_unbound_origin__';

  return await runWithOriginAuthTransportLock(lockKey, async () => {
    // If repository.load() failed or timed out -> Branch 1!
    if (configLoadError !== null || configLoadTimedOut) {
      cache.forceMemoryNoop();
      options?.onBranchResolved?.(1);
      const errMsg = configLoadTimedOut
        ? '读取服务器配置超时'
        : configLoadError instanceof Error
          ? configLoadError.message
          : '无法读取设备安全存储';
      return {
        route: config ? 'login' : 'server-setup',
        config,
        auth: null,
        error: errMsg,
      };
    }

    const inspected = await inspectControlStateForBootstrap({
      cache,
      timeoutMs,
    });

    // Branch 1: Any control storage threw I/O error or exceeded 1,500ms ceiling!
    // Lock cache to memory-noop (0/0/0), preserve unopened ciphertext & readable 'revoking' witness, do NOT call me().
    if (inspected.ioFailedOrTimedOut) {
      cache.forceMemoryNoop();
      options?.onBranchResolved?.(1);
      return {
        route: config ? 'login' : 'server-setup',
        config,
        auth: null,
        error: '无法读取设备安全存储',
      };
    }

    // Branch 2: Any readable witness is 'change_server' (including dual different actions coalesced to 'change_server')!
    if (inspected.effectiveRevokeAction === 'change_server') {
      options?.onBranchResolved?.(2);
      await finalizeSignedOutLeaseAndWipe({
        cache,
        clearServerConfig: async () => {
          await repository.clear?.();
        },
        reason: 'branch2_change_server',
      });
      return {
        route: 'server-setup',
        config: null,
        auth: null,
        error: null,
      };
    }

    // Branch 3: Readable 'logout' witness and no 'change_server' witness!
    if (inspected.effectiveRevokeAction === 'logout') {
      options?.onBranchResolved?.(3);
      await finalizeSignedOutLeaseAndWipe({
        cache,
        reason: 'branch3_logout',
      });
      return {
        route: config ? 'login' : 'server-setup',
        config,
        auth: null,
        error: null,
      };
    }

    // Branch 5: config === null
    if (!config) {
      options?.onBranchResolved?.(5);
      await cache.controlSlotMutex.runExclusive(async () => {
        await cache.executeN2SweepUnlocked('branch5_missing_config');
      });
      if (inspected.authLeaseInit) {
        const drivers = cache.getDrivers();
        const nowMs = drivers.now ? drivers.now() : Date.now();
        const signedOutLease: SessionLeaseRecordV2 = {
          schemaVersion: 2,
          state: 'signed_out',
          origin: null,
          userId: null,
          spaceId: null,
          updatedAtMs: nowMs,
        };
        await drivers.secureStore.setItem(RO_SESSION_LEASE_KEY, JSON.stringify(signedOutLease));
      }
      return {
        route: resolveAuthRoute({ configuration: 'missing', authentication: 'unknown' }),
        config: null,
        auth: null,
        error: null,
      };
    }

    // Branch 4: lease?.state === 'signed_out' OR (authLeaseInit === true && lease === null)
    if (
      inspected.lease?.state === 'signed_out' ||
      (inspected.authLeaseInit === true && inspected.lease === null)
    ) {
      options?.onBranchResolved?.(4);
      await finalizeSignedOutLeaseAndWipe({
        cache,
        reason: 'branch4_signed_out',
      });
      return {
        route: 'login',
        config,
        auth: null,
        error: null,
      };
    }

    // Branch 6: First launch or upgrade (authLeaseInit === false && lease === null && revokeLock === null && config !== null)
    if (
      inspected.authLeaseInit === false &&
      inspected.lease === null &&
      inspected.revokeLock === null
    ) {
      options?.onBranchResolved?.(6);
      await cache.bootPrePolicyZeroDecrypt({
        probeTimeoutMs: timeoutMs,
        skipDualLegProbe: options?.skipDualLegProbe,
      });

      try {
        const auth = await createApi(config.serverUrl).me();
        recordMeBodyReceivedTimestamp();
        const spaceId = auth.space?.space_id ?? '';
        await persistActiveAuthLease({
          origin: config.serverUrl,
          userId: auth.user.id,
          spaceId,
          cache,
        });
        if (cache.getMode() === 'ready') {
          await cache.activateScopeAndCaptureBinding({
            origin: config.serverUrl,
            userId: auth.user.id,
            spaceId,
          });
        }
        return {
          route: resolveAuthRoute({ configuration: 'ready', authentication: 'signed-in' }),
          config,
          auth,
          error: null,
        };
      } catch (error) {
        if (isDefiniteAuthOrSpaceDenial(error)) {
          await finalizeSignedOutLeaseAndWipe({
            cache,
            reason: `branch6_auth_denied_${error.status}`,
          });
          return {
            route: resolveAuthRoute({ configuration: 'ready', authentication: 'signed-out' }),
            config,
            auth: null,
            error: error.status === 401 ? null : error.message,
          };
        }
        // Offline / 5xx: lock memory-noop, preserve unopened files, return 'login'
        cache.forceMemoryNoop();
        return {
          route: resolveAuthRoute({ configuration: 'ready', authentication: 'signed-out' }),
          config,
          auth: null,
          error: error instanceof Error ? error.message : '无法连接服务器',
        };
      }
    }

    // Branch 7: lease?.state === 'active' && revokeLock === null && config !== null
    options?.onBranchResolved?.(7);
    await cache.bootPrePolicyZeroDecrypt({
      probeTimeoutMs: timeoutMs,
      skipDualLegProbe: options?.skipDualLegProbe,
    });

    try {
      const auth = await createApi(config.serverUrl).me();
      recordMeBodyReceivedTimestamp();
      const normOrigin = normalizeOriginUrl(config.serverUrl);
      const userId = auth.user.id;
      const spaceId = auth.space?.space_id ?? '';

      const prevLease = inspected.lease;
      const tupleUnchanged =
        prevLease?.state === 'active' &&
        prevLease.origin === normOrigin &&
        prevLease.userId === userId &&
        prevLease.spaceId === spaceId;

      if (!tupleUnchanged) {
        // Tuple component changed: wipe old generation & update active lease tuple!
        await cache.controlSlotMutex.runExclusive(async () => {
          await cache.executeN2SweepUnlocked('branch7_tuple_changed');
        });
        await persistActiveAuthLease({
          origin: config.serverUrl,
          userId,
          spaceId,
          cache,
        });
      }
      // Note: When tupleUnchanged === true, ZERO lease writes occur!

      if (cache.getMode() === 'ready') {
        await cache.activateScopeAndCaptureBinding({
          origin: config.serverUrl,
          userId,
          spaceId,
        });
      }

      return {
        route: resolveAuthRoute({ configuration: 'ready', authentication: 'signed-in' }),
        config,
        auth,
        error: null,
      };
    } catch (error) {
      if (isDefiniteAuthOrSpaceDenial(error)) {
        await finalizeSignedOutLeaseAndWipe({
          cache,
          reason: `branch7_auth_denied_${error.status}`,
        });
        return {
          route: resolveAuthRoute({ configuration: 'ready', authentication: 'signed-out' }),
          config,
          auth: null,
          error: error.status === 401 ? null : error.message,
        };
      }
      // Offline / 5xx: lock memory-noop, preserve unopened ciphertext AND preserve 'active' lease!
      cache.forceMemoryNoop();
      return {
        route: resolveAuthRoute({ configuration: 'ready', authentication: 'signed-out' }),
        config,
        auth: null,
        error: error instanceof Error ? error.message : '无法连接服务器',
      };
    }
  });
}
