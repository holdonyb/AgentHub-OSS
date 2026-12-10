import { AsyncLocalStorage } from 'node:async_hooks';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import type { AgentSession, AgentTimelineItem } from '@agenthub/protocol';

vi.mock('../voiceStreaming', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../voiceStreaming')>();
  return {
    ...actual,
    startStreamingVoice: vi.fn(async () => ({ stop: () => {} })),
  };
});

import App from '../App';
import { SessionContentDeletion } from '../SessionContentDeletion';
import { classifyCookieErrorRecovery } from '../accessRecovery';
import {
  buildInboxSyncUrl,
  clearActiveSpace,
  clearLocalSignOut,
  setAuthenticatedSpace,
  setAuthenticatedUser,
} from '../api';
import {
  CacheReaderRegistrationHandle,
  EMPTY_TD2_TIMELINE_DIGEST,
  LOCK_L1_ANY_PUB,
  LOCK_L2_SCOPE_PUB_PREFIX,
  LOCK_L3_VIS_REGISTRY,
  LS_ADMIN_DISABLE,
  LS_AUTH_TAB_SLOT_PREFIX,
  LS_EVICT_OP_PREFIX,
  LS_HIDE_ACK_PREFIX,
  LS_LEGACY_WIPE_PENDING_V1,
  LS_LOCAL_SIGN_OUT_V2,
  LS_READER_REG_PREFIX,
  LS_RETIRE_OP_PREFIX,
  LS_SCOPE_EVICT_WAIT_PREFIX,
  LS_SCOPE_HIDE_ACK_PREFIX,
  PolicyAttemptLatch,
  RO_CACHE_DB_NAME,
  RO_KEY_KEYRING,
  RO_KEY_META,
  RO_STORE_KEYRINGS,
  RO_STORE_RECORDS,
  buildCanonicalScope,
  buildRecordPrimaryKey,
  captureSourceOwner,
  captureWebPolicyBinding,
  checkWarmCheckpointPrerequisites,
  classifyCookieAccountProbe,
  classifyScopedOpById,
  computeSessionTagFromRawCookie,
  decryptBusinessJsonRecord,
  deriveArbitratedIntent,
  deriveRecordId,
  deriveScopeHash,
  deriveSessionHash,
  encryptBusinessJsonRecord,
  evaluateOnlineSessionDeltaAgainstSealedCache,
  evaluateQuarantineSurvivorValidation,
  evaluateRemoteCachePolicy,
  evaluateSessionAclTombstoneRegrant,
  extractExplicitNextAfterCursor,
  generateNonExtractableKeyring,
  getCurrentDocumentWriterId,
  getReadonlyCacheMetrics,
  getSharedSignedOutSettlement,
  globalProtectedCacheStore,
  hasValidExpandedAuthSet,
  hydrateCandidateSnapshotFromScope,
  idbReq,
  idbTxComplete,
  installPreparedKeyringTx,
  isAclTokenString,
  isHex64String,
  isTd2DigestString,
  isValidFeaturesContainer,
  isValidObligationProof,
  isValidParsedInboxCursor,
  normalizeCacheMeta,
  normalizeOriginString,
  openReadonlyCacheDb,
  parseAuthProvenanceHeaders,
  persistInboxCheckpointInScope,
  persistTimelineInScope,
  projectSessionBatchForCache,
  projectSessionFastModeFromRawServer,
  projectSessionSummaryForCache,
  projectTimelineItemForCache,
  promoteValidatedQuarantineSurvivorsTx,
  queryLiveReadersFromLocks,
  reconcileCrossDocumentSignedOutObservation,
  resetReadonlyCacheMetrics,
  rotateWriterIdForBfcacheRestore,
  runAcyclicRetireRecovery,
  runCompensatingSignOutSettlement,
  runFiveStepRetireWriter,
  runLocklessAuthenticatedClaimFlow,
  runReservedTwoLegProbe,
  runScopedRecoveryCycle,
  runScopedSessionEvictionWriter,
  runTIssueTx,
  runTMeReconcileTx,
  runV0ToV2CandidateReveal,
  setAuditForbiddenSentinels,
  sha256Utf8Hex,
  switchActiveSpaceTx,
  transitionScopeToBranchBQuarantineTx,
  trimTimelineForCacheBounds,
  type AuthProvenanceEcho,
  type CacheMetaV2,
  type EncryptedRecordRowV2,
  type ScopeManifestV2,
} from '../features/cache/readonlyLocalCache';

// ============================================================================
// Deterministic In-Memory IDBFactory & Acyclic LockManager for happy-dom/jsdom
// ============================================================================

class FakeIDBKeyRange {
  readonly lower: string;
  readonly upper: string;
  readonly lowerOpen: boolean;
  readonly upperOpen: boolean;

  constructor(lower: string, upper: string, lowerOpen = false, upperOpen = false) {
    this.lower = lower;
    this.upper = upper;
    this.lowerOpen = lowerOpen;
    this.upperOpen = upperOpen;
  }

  static bound(lower: string, upper: string, lowerOpen = false, upperOpen = false): IDBKeyRange {
    return new FakeIDBKeyRange(lower, upper, lowerOpen, upperOpen) as unknown as IDBKeyRange;
  }

  includes(key: string): boolean {
    const lowOk = this.lowerOpen ? key > this.lower : key >= this.lower;
    const upOk = this.upperOpen ? key < this.upper : key <= this.upper;
    return lowOk && upOk;
  }
}

function structuredClonePreservingCryptoKey<T>(val: T): T {
  if (val === null || val === undefined || typeof val !== 'object') return val;
  if (val instanceof Uint8Array) {
    const out = new Uint8Array(val.byteLength);
    out.set(val);
    return out as unknown as T;
  }
  const maybeCryptoKey = val as unknown as CryptoKey;
  if (
    typeof maybeCryptoKey.type === 'string' &&
    typeof maybeCryptoKey.extractable === 'boolean' &&
    maybeCryptoKey.algorithm &&
    Array.isArray(maybeCryptoKey.usages)
  ) {
    return val;
  }
  if (Array.isArray(val)) {
    return val.map((item) => structuredClonePreservingCryptoKey(item)) as unknown as T;
  }
  const copy: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(val as Record<string, unknown>)) {
    copy[k] = structuredClonePreservingCryptoKey(v);
  }
  return copy as T;
}

class InMemoryIDBEnvironment {
  readonly databases = new Map<
    string,
    {
      version: number;
      stores: Map<
        string,
        {
          keyPath: string | null;
          indexes: Set<string>;
          data: Map<string, unknown>;
        }
      >;
    }
  >();

  createFactory(): IDBFactory {
    const env = this;
    return {
      open(name: string, version = 1): IDBOpenDBRequest {
        const req: Record<string, unknown> = {
          result: undefined,
          error: null,
          onsuccess: null,
          onerror: null,
          onupgradeneeded: null,
          onblocked: null,
          transaction: null,
        };
        queueMicrotask(() => {
          let dbRec = env.databases.get(name);
          const needsUpgrade = !dbRec || dbRec.version < version;
          if (!dbRec) {
            dbRec = { version, stores: new Map() };
            env.databases.set(name, dbRec);
          } else if (needsUpgrade) {
            dbRec.version = version;
          }

          const makeObjectStoreHandle = (
            storeName: string,
            workingMaps: Map<string, Map<string, unknown>>,
            txHooks?: { onReqStart: () => void; onReqEnd: () => void },
          ) => {
            const meta = dbRec!.stores.get(storeName)!;
            const map = workingMaps.get(storeName)!;
            const makeReq = <R,>(compute: () => R): IDBRequest<R> => {
              txHooks?.onReqStart();
              const r: Record<string, unknown> = {
                result: undefined,
                error: null,
                onsuccess: null,
                onerror: null,
              };
              queueMicrotask(() => {
                try {
                  r.result = compute();
                  (r.onsuccess as ((e: unknown) => void) | null)?.({});
                } catch (err) {
                  r.error = err;
                  (r.onerror as ((e: unknown) => void) | null)?.({});
                } finally {
                  txHooks?.onReqEnd();
                }
              });
              return r as unknown as IDBRequest<R>;
            };

            return {
              indexNames: {
                contains: (idxName: string) => meta.indexes.has(idxName),
              },
              createIndex(idxName: string) {
                meta.indexes.add(idxName);
                return {};
              },
              get(key: string) {
                return makeReq(() => {
                  const v = map.get(String(key));
                  return v === undefined ? undefined : structuredClonePreservingCryptoKey(v);
                });
              },
              getAllKeys() {
                return makeReq(() => Array.from(map.keys()));
              },
              put(value: unknown, explicitKey?: string) {
                return makeReq(() => {
                  const cloned = structuredClonePreservingCryptoKey(value);
                  const pk = meta.keyPath
                    ? String((cloned as Record<string, unknown>)[meta.keyPath])
                    : String(explicitKey);
                  map.set(pk, cloned);
                  return pk;
                });
              },
              delete(keyOrRange: unknown) {
                return makeReq(() => {
                  if (
                    keyOrRange &&
                    typeof keyOrRange === 'object' &&
                    typeof (keyOrRange as FakeIDBKeyRange).includes === 'function'
                  ) {
                    const range = keyOrRange as FakeIDBKeyRange;
                    for (const k of Array.from(map.keys())) {
                      if (range.includes(k)) map.delete(k);
                    }
                  } else {
                    map.delete(String(keyOrRange));
                  }
                  return undefined;
                });
              },
              clear() {
                return makeReq(() => {
                  map.clear();
                  return undefined;
                });
              },
            };
          };

          const dbHandle = {
            onversionchange: null as (() => void) | null,
            objectStoreNames: {
              contains: (sName: string) => dbRec!.stores.has(sName),
            },
            createObjectStore(sName: string, opts?: { keyPath?: string }) {
              const storeMeta = {
                keyPath: opts?.keyPath ?? null,
                indexes: new Set<string>(),
                data: new Map<string, unknown>(),
              };
              dbRec!.stores.set(sName, storeMeta);
              const working = new Map([[sName, storeMeta.data]]);
              return makeObjectStoreHandle(sName, working);
            },
            transaction(storeNames: string | string[], mode: IDBTransactionMode = 'readonly') {
              const names = Array.isArray(storeNames) ? storeNames : [storeNames];
              const workingMaps = new Map<string, Map<string, unknown>>();
              for (const n of names) {
                const orig = dbRec!.stores.get(n);
                if (!orig) throw new Error(`Missing objectStore ${n}`);
                if (mode === 'readwrite') {
                  const snapshot = new Map<string, unknown>();
                  for (const [k, v] of orig.data.entries()) {
                    snapshot.set(k, structuredClonePreservingCryptoKey(v));
                  }
                  workingMaps.set(n, snapshot);
                } else {
                  workingMaps.set(n, orig.data);
                }
              }

              let aborted = false;
              let settled = false;
              let pendingReqs = 0;
              let commitTimer: ReturnType<typeof setTimeout> | null = null;

              const scheduleAutoCommit = () => {
                if (settled || aborted || pendingReqs > 0) return;
                if (commitTimer !== null) clearTimeout(commitTimer);
                commitTimer = setTimeout(() => {
                  commitTimer = null;
                  if (settled || aborted || pendingReqs > 0) return;
                  settled = true;
                  if (mode === 'readwrite') {
                    for (const [n, snap] of workingMaps.entries()) {
                      dbRec!.stores.get(n)!.data = snap;
                    }
                  }
                  (txObj.oncomplete as ((e: unknown) => void) | null)?.({});
                }, 0);
              };

              const txHooks = {
                onReqStart: () => {
                  pendingReqs += 1;
                  if (commitTimer !== null) {
                    clearTimeout(commitTimer);
                    commitTimer = null;
                  }
                },
                onReqEnd: () => {
                  pendingReqs = Math.max(0, pendingReqs - 1);
                  if (pendingReqs === 0) {
                    scheduleAutoCommit();
                  }
                },
              };

              const txObj: Record<string, unknown> = {
                error: null,
                oncomplete: null,
                onerror: null,
                onabort: null,
                objectStore(n: string) {
                  return makeObjectStoreHandle(n, workingMaps, txHooks);
                },
                abort() {
                  if (settled) return;
                  aborted = true;
                  settled = true;
                  if (commitTimer !== null) {
                    clearTimeout(commitTimer);
                    commitTimer = null;
                  }
                  txObj.error = new DOMException('Transaction aborted', 'AbortError');
                  queueMicrotask(() => {
                    (txObj.onabort as ((e: unknown) => void) | null)?.({});
                  });
                },
              };

              scheduleAutoCommit();

              return txObj as unknown as IDBTransaction;
            },
            close() {},
          };

          req.result = dbHandle;
          if (needsUpgrade && typeof req.onupgradeneeded === 'function') {
            const upgradeWorking = new Map<string, Map<string, unknown>>();
            for (const [sn, sm] of dbRec.stores.entries()) {
              upgradeWorking.set(sn, sm.data);
            }
            req.transaction = {
              objectStore: (sn: string) => makeObjectStoreHandle(sn, upgradeWorking),
            };
            (req.onupgradeneeded as (e: unknown) => void)({});
            req.transaction = null;
          }
          (req.onsuccess as ((e: unknown) => void) | null)?.({});
        });
        return req as unknown as IDBOpenDBRequest;
      },
    } as unknown as IDBFactory;
  }
}

interface HeldLockRecord {
  id: number;
  name: string;
  mode: LockMode;
}

class AcyclicVerifyingLockManager {
  private nextId = 1;
  private heldByName = new Map<string, HeldLockRecord[]>();
  private waitQueueByName = new Map<
    string,
    Array<{
      mode: LockMode;
      signal?: AbortSignal;
      tryGrant: () => void;
    }>
  >();
  private readonly asyncHeldStack = new AsyncLocalStorage<HeldLockRecord[]>();
  public hierarchyViolations = 0;

  private lockRank(name: string): number | null {
    if (name === LOCK_L1_ANY_PUB) return 1;
    if (name.startsWith(LOCK_L2_SCOPE_PUB_PREFIX)) return 2;
    if (name === LOCK_L3_VIS_REGISTRY) return 3;
    return null;
  }

  async query(): Promise<{ held: Array<{ name: string; mode: LockMode }>; pending: Array<{ name: string; mode: LockMode }> }> {
    const held: Array<{ name: string; mode: LockMode }> = [];
    for (const list of this.heldByName.values()) {
      for (const item of list) {
        held.push({ name: item.name, mode: item.mode });
      }
    }
    const pending: Array<{ name: string; mode: LockMode }> = [];
    for (const [name, q] of this.waitQueueByName.entries()) {
      for (const w of q) {
        pending.push({ name, mode: w.mode });
      }
    }
    return { held, pending };
  }

  async request<T>(
    name: string,
    optionsOrCallback: LockOptions | ((lock: Lock | null) => Promise<T> | T),
    maybeCallback?: (lock: Lock | null) => Promise<T> | T,
  ): Promise<T> {
    const opts: LockOptions =
      typeof optionsOrCallback === 'function' ? { mode: 'exclusive' } : optionsOrCallback;
    const cb = typeof optionsOrCallback === 'function' ? optionsOrCallback : maybeCallback!;
    const mode: LockMode = opts.mode ?? 'exclusive';
    const signal = opts.signal;

    // Strict L1 -> L2 -> L3 outer-to-inner hierarchy & zero-upgrade assertion!
    const currentStack = this.asyncHeldStack.getStore() ?? [];
    const reqRank = this.lockRank(name);
    if (reqRank !== null) {
      for (const outer of currentStack) {
        if (outer.name === name) {
          this.hierarchyViolations += 1;
          throw new Error(`Re-entrant or upgrade lock violation on ${name}`);
        }
        const outerRank = this.lockRank(outer.name);
        if (outerRank !== null && reqRank <= outerRank) {
          this.hierarchyViolations += 1;
          throw new Error(
            `Lock hierarchy violation: requested ${name} (rank ${reqRank}) while holding ${outer.name} (rank ${outerRank})`,
          );
        }
      }
    }

    if (signal?.aborted) {
      throw signal.reason ?? new DOMException('Lock aborted', 'AbortError');
    }

    const canAcquireNow = (): boolean => {
      const existing = this.heldByName.get(name) ?? [];
      const waiters = this.waitQueueByName.get(name) ?? [];
      if (waiters.length > 0) return false;
      if (existing.length === 0) return true;
      return mode === 'shared' && existing.every((h) => h.mode === 'shared');
    };

    const grantLock = (): HeldLockRecord => {
      const rec: HeldLockRecord = { id: this.nextId++, name, mode };
      const list = this.heldByName.get(name) ?? [];
      list.push(rec);
      this.heldByName.set(name, list);
      return rec;
    };

    const pumpWaiters = () => {
      const q = this.waitQueueByName.get(name);
      if (!q || q.length === 0) return;
      while (q.length > 0) {
        const head = q[0]!;
        const existing = this.heldByName.get(name) ?? [];
        const canGrantHead =
          existing.length === 0 ||
          (head.mode === 'shared' && existing.every((h) => h.mode === 'shared'));
        if (!canGrantHead) break;
        q.shift();
        head.tryGrant();
      }
    };

    let acquired: HeldLockRecord;
    if (canAcquireNow()) {
      acquired = grantLock();
    } else {
      acquired = await new Promise<HeldLockRecord>((resolveWait, rejectWait) => {
        const q = this.waitQueueByName.get(name) ?? [];
        const entry = {
          mode,
          signal,
          tryGrant: () => {
            if (signal) signal.removeEventListener('abort', onAbort);
            resolveWait(grantLock());
          },
        };
        const onAbort = () => {
          const curQ = this.waitQueueByName.get(name);
          if (curQ) {
            const idx = curQ.indexOf(entry);
            if (idx >= 0) curQ.splice(idx, 1);
          }
          rejectWait(signal?.reason ?? new DOMException('Lock timed out', 'TimeoutError'));
          pumpWaiters();
        };
        if (signal) {
          signal.addEventListener('abort', onAbort, { once: true });
        }
        q.push(entry);
        this.waitQueueByName.set(name, q);
      });
    }

    const nextStack = [...currentStack, acquired];
    try {
      return await this.asyncHeldStack.run(nextStack, async () =>
        cb({ name, mode } as unknown as Lock),
      );
    } finally {
      const list = this.heldByName.get(name) ?? [];
      const nextList = list.filter((h) => h.id !== acquired.id);
      if (nextList.length > 0) this.heldByName.set(name, nextList);
      else this.heldByName.delete(name);
      pumpWaiters();
    }
  }
}

// ============================================================================
// Shared Fixture Builders
// ============================================================================

function makeCookieHeaders(cookieTag: string, actorMode: 'cookie' | 'unauthenticated' = 'cookie'): Headers {
  return new Headers({
    'Content-Type': 'application/json',
    'X-AgentHub-Credential-Selected': cookieTag === 'none' ? 'none' : 'cookie',
    'X-AgentHub-Authenticated-Actor-Mode': actorMode,
    'X-AgentHub-Inbound-Cookie-Tag': cookieTag,
  });
}

function makeSessionFixture(
  id: string,
  overrides: Partial<AgentSession> & { space_id?: string | null; latest_session_id?: string | null } = {},
): AgentSession {
  return {
    space_id: 'sp_test',
    session_id: id,
    backend: 'codex',
    worker_id: 'wrk-1',
    workspace_root: '/workspace/proj',
    project_name: 'proj',
    namespace: 'default',
    mode: 'interactive',
    runtime_session_ref: `ref-${id}`,
    status: 'idle',
    session_role: 'primary',
    parent_session_id: null,
    subagent_role: null,
    execution_status: 'idle',
    execution_status_source: 'worker',
    execution_status_seq: 1,
    execution_status_observed_at: '2026-12-07T00:00:00Z',
    attention_status: 'seen',
    attention_reason: '',
    attention_revision: 1,
    attention_changed_at: '2026-12-07T00:00:00Z',
    title: `Session ${id}`,
    display_title: `Session ${id}`,
    custom_title: null,
    heuristic_title: `Session ${id}`,
    llm_title: null,
    activity_summary: `Summary ${id}`,
    last_message: `Last ${id}`,
    last_activity_at: '2026-12-07T01:00:00Z',
    last_role: 'assistant',
    controls: { model: 'gpt-5', yolo: false },
    runtime_metadata: {},
    metadata: {},
    archived_at: null,
    updated_at: '2026-12-07T01:00:00.000000Z',
    ...overrides,
  } as AgentSession;
}

function makeTimelineItemFixture(
  sessionId: string,
  seq: number,
  text: string,
  overrides: Partial<AgentTimelineItem> & { updated_at?: string } = {},
): AgentTimelineItem & { updated_at: string } {
  return {
    session_id: sessionId,
    seq,
    item_type: seq % 2 === 1 ? 'user_message' : 'assistant_message',
    role: seq % 2 === 1 ? 'user' : 'assistant',
    text,
    tool_call_id: null,
    tool_name: null,
    status: 'completed',
    payload: {},
    created_at: `2026-12-07T01:00:${String(seq % 60).padStart(2, '0')}.000000Z`,
    updated_at: `2026-12-07T01:00:${String(seq % 60).padStart(2, '0')}.000000Z`,
    ...overrides,
  };
}

async function computeTestTd2Digest(items: ReadonlyArray<object>): Promise<string> {
  if (items.length === 0) return EMPTY_TD2_TIMELINE_DIGEST;
  const canonical = items.map((rawItem) => {
    const it = rawItem as Record<string, unknown>;
    return [
      it.session_id,
      Number(it.seq),
      it.item_type,
      it.role ?? null,
      it.status ?? null,
      it.tool_call_id ?? null,
      it.tool_name ?? null,
      String(it.text ?? ''),
      it.payload ?? {},
      it.created_at,
      it.updated_at ?? it.created_at,
    ];
  });
  const hex = await sha256Utf8Hex(JSON.stringify(canonical));
  return `td2_${hex}`;
}

describe('Phase 3 Web Encrypted Read-Only Local Cache (G3-2 & G3-3)', () => {
  let idbEnv: InMemoryIDBEnvironment;
  let lockMgr: AcyclicVerifyingLockManager;
  let origIndexedDB: unknown;
  let origIDBKeyRange: unknown;
  let origLocks: unknown;

  beforeEach(() => {
    idbEnv = new InMemoryIDBEnvironment();
    lockMgr = new AcyclicVerifyingLockManager();
    origIndexedDB = globalThis.indexedDB;
    origIDBKeyRange = globalThis.IDBKeyRange;
    origLocks = (navigator as Navigator & { locks?: unknown }).locks;

    Object.defineProperty(globalThis, 'indexedDB', {
      value: idbEnv.createFactory(),
      configurable: true,
      writable: true,
    });
    Object.defineProperty(globalThis, 'IDBKeyRange', {
      value: FakeIDBKeyRange,
      configurable: true,
      writable: true,
    });
    Object.defineProperty(navigator, 'locks', {
      value: lockMgr,
      configurable: true,
      writable: true,
    });

    localStorage.clear();
    sessionStorage.clear();
    delete window.__AGENTHUB_DISABLE_RO_CACHE__;
    delete window.__AGENTHUB_REQUIRE_WEB_LOCKS_FOR_COOKIE__;
    clearActiveSpace();
    clearLocalSignOut();
    setAuthenticatedUser(null, true);
    globalProtectedCacheStore.hideSynchronously();
    resetReadonlyCacheMetrics();
    setAuditForbiddenSentinels([]);
  });

  afterEach(() => {
    cleanup();
    expect(lockMgr.hierarchyViolations).toBe(0);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    Object.defineProperty(globalThis, 'indexedDB', {
      value: origIndexedDB,
      configurable: true,
      writable: true,
    });
    Object.defineProperty(globalThis, 'IDBKeyRange', {
      value: origIDBKeyRange,
      configurable: true,
      writable: true,
    });
    Object.defineProperty(navigator, 'locks', {
      value: origLocks,
      configurable: true,
      writable: true,
    });
  });

  it('enforces typeof === "string" before all regexes, validates features container strictly, and latches 1,500ms policy timeout irreversibly', async () => {
    const valid64 = 'a'.repeat(64);
    const validAcl = `at2_${'b'.repeat(40)}`;
    const validTd2 = `td2_${'c'.repeat(64)}`;

    // Array ToString coercion attacks MUST be rejected!
    expect(isHex64String(valid64)).toBe(true);
    expect(isHex64String([valid64])).toBe(false);
    expect(isAclTokenString(validAcl)).toBe(true);
    expect(isAclTokenString([validAcl])).toBe(false);
    expect(isTd2DigestString(validTd2)).toBe(true);
    expect(isTd2DigestString([validTd2])).toBe(false);
    expect(isValidParsedInboxCursor('2026-12-07T01:02:03.456789Z|ses_1')).toBe(true);
    expect(isValidParsedInboxCursor(['2026-12-07T01:02:03.456789Z|ses_1'])).toBe(false);
    expect(isValidObligationProof('acl_revoke', 'inbox_token', valid64)).toBe(true);
    expect(isValidObligationProof('acl_revoke', 'inbox_token', [valid64])).toBe(false);

    // isValidFeaturesContainer strict dict[str, bool] validation
    expect(isValidFeaturesContainer(null)).toBe(false);
    expect(isValidFeaturesContainer({})).toBe(false);
    expect(isValidFeaturesContainer({ features: null })).toBe(false);
    expect(isValidFeaturesContainer({ features: [] })).toBe(false);
    // Sibling non-boolean value rejects even when readonly_local_cache_disabled is omitted!
    expect(isValidFeaturesContainer({ features: { work_graph_v2_api_enabled: 'yes' } })).toBe(false);
    expect(isValidFeaturesContainer({ features: { readonly_local_cache_disabled: 'false' } })).toBe(false);
    expect(isValidFeaturesContainer({ features: { work_graph_v2_api_enabled: true } })).toBe(true);
    expect(
      isValidFeaturesContainer({
        features: { work_graph_v2_api_enabled: true, readonly_local_cache_disabled: false },
      }),
    ).toBe(true);

    const prov: AuthProvenanceEcho = {
      status: 200,
      credentialSelected: 'cookie',
      authenticatedActorMode: 'cookie',
      inboundCookieTag: valid64,
      headersValid: true,
      dispatchSettlementId: null,
    };

    expect(
      evaluateRemoteCachePolicy({
        localAdminDisabled: true,
        httpStatus: 200,
        provenance: prov,
        expectedSessionTag: valid64,
        payload: { features: { readonly_local_cache_disabled: false } },
        bindingMatches: true,
      }),
    ).toBe('local_admin_disable');

    expect(
      evaluateRemoteCachePolicy({
        localAdminDisabled: false,
        httpStatus: 200,
        provenance: prov,
        expectedSessionTag: valid64,
        payload: { features: { readonly_local_cache_disabled: false } },
        isClientSyntheticFallback: true,
        bindingMatches: true,
      }),
    ).toBe('memory_noop');

    expect(
      evaluateRemoteCachePolicy({
        localAdminDisabled: false,
        httpStatus: 200,
        provenance: prov,
        expectedSessionTag: valid64,
        payload: { features: { readonly_local_cache_disabled: true } },
        bindingMatches: true,
      }),
    ).toBe('remote_policy_disable');

    // Irreversible 1,500ms PolicyAttemptLatch: once timed out, late 200 response stays memory_noop!
    const latch = new PolicyAttemptLatch();
    expect(latch.latchTimeout()).toBe('memory_noop');
    expect(
      latch.resolveFromResponse({
        localAdminDisabled: false,
        httpStatus: 200,
        provenance: prov,
        expectedSessionTag: valid64,
        payload: { features: { readonly_local_cache_disabled: false } },
        bindingMatches: true,
      }),
    ).toBe('memory_noop');
  });

  it('uses non-extractable AES-GCM-256 + HMAC-SHA-256 CryptoKeys, serializes two-leg probes, rejects AAD/IV/ciphertext tamper, and has 0 Math.random calls', async () => {
    // Source audit: 0 Math.random( in readonlyLocalCache.ts
    const sourceText = readFileSync(
      resolve(__dirname, '../features/cache/readonlyLocalCache.ts'),
      'utf8',
    );
    const codeLines = sourceText
      .split('\n')
      .filter((l) => !l.trim().startsWith('//') && !l.trim().startsWith('*'));
    expect(codeLines.some((l) => l.includes('Math.random'))).toBe(false);

    // Concurrent two-leg reserved probes serialize cleanly under probeSlotMutex with 0 business decrypts
    const [p1, p2] = await Promise.all([runReservedTwoLegProbe(), runReservedTwoLegProbe()]);
    expect(p1).toBe(true);
    expect(p2).toBe(true);
    expect(getReadonlyCacheMetrics().actualBusinessDecrypts).toBe(0);
    expect(getReadonlyCacheMetrics().probeKeyringOps).toBe(4);
    expect(getReadonlyCacheMetrics().probeRecordOps).toBe(4);

    const kr = await generateNonExtractableKeyring({
      installedGen: 1,
      installedAtLoginEpoch: 1,
      installedLiveEpoch: 1,
    });
    expect(kr.aesKey.extractable).toBe(false);
    expect(kr.hmacKey.extractable).toBe(false);
    await expect(crypto.subtle.exportKey('raw', kr.aesKey)).rejects.toThrow();
    await expect(crypto.subtle.exportKey('raw', kr.hmacKey)).rejects.toThrow();

    const canonicalScope = buildCanonicalScope('http://localhost:3000', 'u1', 'sp1');
    const scopeHash = await deriveScopeHash(kr.hmacKey, canonicalScope);
    const row = await encryptBusinessJsonRecord({
      keyring: kr,
      canonicalScope,
      scopeHash,
      scopeEpoch: 0,
      canonicalLogicalKey: 'manifest',
      encRev: 1,
      payload: { hello: 'world', count: 42 },
    });

    const opened = await decryptBusinessJsonRecord<{ hello: string; count: number }>({
      keyring: kr,
      canonicalScope,
      scopeEpoch: 0,
      canonicalLogicalKey: 'manifest',
      row,
    });
    expect(opened).toEqual({ hello: 'world', count: 42 });
    expect(getReadonlyCacheMetrics().actualBusinessDecrypts).toBe(1);
    expect(getReadonlyCacheMetrics().confirmedAllowedPrimitiveDecryptCount).toBe(1);

    // AAD tamper checks: wrong logical key, wrong encRev, wrong scopeEpoch, tampered ciphertext byte
    await expect(
      decryptBusinessJsonRecord({
        keyring: kr,
        canonicalScope,
        scopeEpoch: 0,
        canonicalLogicalKey: 'inbox:active',
        row,
      }),
    ).rejects.toThrow();

    await expect(
      decryptBusinessJsonRecord({
        keyring: kr,
        canonicalScope,
        scopeEpoch: 0,
        canonicalLogicalKey: 'manifest',
        row: { ...row, encRev: 2 },
      }),
    ).rejects.toThrow();

    const flippedCipher = new Uint8Array(row.ciphertext);
    flippedCipher[0] ^= 0xff;
    await expect(
      decryptBusinessJsonRecord({
        keyring: kr,
        canonicalScope,
        scopeEpoch: 0,
        canonicalLogicalKey: 'manifest',
        row: { ...row, ciphertext: flippedCipher },
      }),
    ).rejects.toThrow();
  });

  it('suppresses legacy updated_after/session_after on warm inbox URLs and enforces 4-tier cookie error recovery with Bearer & BAD_CREDENTIALS isolation', () => {
    const acl = `at2_${'1'.repeat(40)}`;
    const warmUrl = buildInboxSyncUrl({
      cursor: '2026-12-07T01:02:03.456789Z|ses_99',
      known_acl_token: acl,
      suppressLegacyCursorParams: true,
    });
    expect(warmUrl).toBe(
      `/api/sync/inbox?cursor=2026-12-07T01%3A02%3A03.456789Z%7Cses_99&known_acl_token=${acl}`,
    );
    expect(warmUrl).not.toContain('updated_after');
    expect(warmUrl).not.toContain('session_after');

    const coldFourEmpty = buildInboxSyncUrl({
      cursor: '',
      updated_after: '',
      session_after: '',
      known_acl_token: '',
      suppressLegacyCursorParams: true,
    });
    expect(coldFourEmpty).toBe('/api/sync/inbox');

    const tagA = 'a'.repeat(64);
    const bearerProv: AuthProvenanceEcho = {
      status: 401,
      credentialSelected: 'bearer',
      authenticatedActorMode: 'unauthenticated',
      inboundCookieTag: tagA,
      headersValid: true,
      dispatchSettlementId: null,
    };
    const cookieProv: AuthProvenanceEcho = {
      status: 401,
      credentialSelected: 'cookie',
      authenticatedActorMode: 'unauthenticated',
      inboundCookieTag: tagA,
      headersValid: true,
      dispatchSettlementId: null,
    };

    // Bearer 401 is completely isolated from Cookie state!
    expect(
      classifyCookieErrorRecovery(
        '/api/sessions',
        new AgentHubApiError({ status: 401, code: 'AUTH_REQUIRED', message: '401' }),
        bearerProv,
      ),
    ).toEqual({ tier: 'none_or_isolated' });

    // Login & invite BAD_CREDENTIALS -> 0 cache wipe!
    expect(
      classifyCookieErrorRecovery(
        '/api/auth/login',
        new AgentHubApiError({ status: 401, code: 'BAD_CREDENTIALS', message: 'bad' }),
        cookieProv,
      ),
    ).toEqual({ tier: 'none_or_isolated' });
    expect(
      classifyCookieErrorRecovery(
        '/api/invites/accept',
        new AgentHubApiError({ status: 401, code: 'BAD_CREDENTIALS', message: 'bad' }),
        cookieProv,
      ),
    ).toEqual({ tier: 'none_or_isolated' });

    // Tier 1 actionable CSRF errors -> 0 cache wipe!
    expect(
      classifyCookieErrorRecovery(
        '/api/sessions/s1/rename',
        new AgentHubApiError({ status: 403, code: 'CSRF_INVALID', message: 'csrf' }),
        { ...cookieProv, status: 403, authenticatedActorMode: 'cookie' },
      ),
    ).toEqual({ tier: 'tier1_actionable', code: 'CSRF_INVALID' });

    // Tier 2 space loss, Tier 3 resource loss, Tier 4 account loss
    expect(
      classifyCookieErrorRecovery(
        '/api/sync/inbox',
        new AgentHubApiError({ status: 403, code: 'FORBIDDEN', message: '403' }),
        { ...cookieProv, status: 403, authenticatedActorMode: 'cookie' },
      ),
    ).toEqual({ tier: 'tier2_space_loss', code: 'FORBIDDEN' });

    expect(
      classifyCookieErrorRecovery(
        '/api/sync/session/ses_beta_p01?after_seq=5',
        new AgentHubApiError({ status: 410, code: 'SESSION_CONTENT_DELETED', message: '410' }),
        { ...cookieProv, status: 410, authenticatedActorMode: 'cookie' },
      ),
    ).toEqual({
      tier: 'tier3_resource_loss',
      resourceKind: 'session',
      sessionId: 'ses_beta_p01',
      isPrivacyDeleted: true,
      code: 'SESSION_CONTENT_DELETED',
    });

    expect(
      classifyCookieErrorRecovery(
        '/api/sync/inbox',
        new AgentHubApiError({ status: 401, code: 'AUTH_REQUIRED', message: '401' }),
        cookieProv,
      ),
    ).toEqual({
      tier: 'tier4_account_loss',
      inboundCookieTag: tagA,
      code: 'AUTH_REQUIRED',
    });
  });

  it('enforces T-MeReconcile reqScopeRev, all 7 executeWipeTx branches (including Branch 7 typed escalation record & crash recovery), and 515 tag FIFO rotations', async () => {
    const origin = 'http://localhost:3000';
    const tag1 = await computeSessionTagFromRawCookie('cookie-v1');
    const meta1 = await runTIssueTx({
      issuedSessionTag: tag1,
      userId: 'u1',
      normalizedOrigin: origin,
      spaceId: 'sp_S',
    });
    const binding1 = captureWebPolicyBinding(meta1, origin, 'u1');
    const kr1 = await installPreparedKeyringTx({ webPolicyBinding: binding1 });
    expect(kr1.installed).toBe(true);
    expect(kr1.meta.installedGen).toBe(1);

    // Switch foreground space S -> T increments durableScopeRev inside exclusive L1 -> L3
    const metaAfterSwitch = await switchActiveSpaceTx({ nextSpaceId: 'sp_T' });
    expect(metaAfterSwitch.activeSpaceId).toBe('sp_T');
    expect(metaAfterSwitch.durableScopeRev).toBe(kr1.meta.durableScopeRev + 1);

    // Stale /api/auth/me dispatched from S (old reqScopeRev) MUST return retry_fresh_me and NOT overwrite activeSpaceId 'sp_T'!
    const staleMe = await runTMeReconcileTx({
      activeSessionTag: tag1,
      userId: 'u1',
      normalizedOrigin: origin,
      resolvedSpaceId: 'sp_S',
      reqTransitionFloor: metaAfterSwitch.authTransitionSeq,
      reqScopeRev: kr1.meta.durableScopeRev,
    });
    expect(staleMe).toEqual({
      status: 'retry_fresh_me',
      reason: 'stale_scope_rev',
      currentActiveSpaceId: 'sp_T',
    });

    // Fresh /api/auth/me with matching reqScopeRev succeeds
    const freshMe = await runTMeReconcileTx({
      activeSessionTag: tag1,
      userId: 'u1',
      normalizedOrigin: origin,
      resolvedSpaceId: 'sp_T',
      reqTransitionFloor: metaAfterSwitch.authTransitionSeq,
      reqScopeRev: metaAfterSwitch.durableScopeRev,
    });
    expect(freshMe.status).toBe('accepted');

    // Branch 2: Stale untagged 401 from an older loginEpoch (< boundAtLoginEpoch) preserves winner!
    const b2Res = await runFiveStepRetireWriter({
      cause: { kind: 'logout_or_401', dispatchLoginEpochBound: 0 },
    });
    expect(b2Res.branch).toBe(2);
    expect(b2Res.didErase).toBe(false);

    // Branch 6: Unrelated historical tag retires tag without wiping active keyring!
    const oldHistTag = '9'.repeat(64);
    const b6Res = await runFiveStepRetireWriter({
      cause: { kind: 'retire_historical_tag', historicalSessionTag: oldHistTag },
    });
    expect(b6Res.branch).toBe(6);
    expect(b6Res.didErase).toBe(false);
    expect(b6Res.meta.installedGen).toBe(1);
    expect(b6Res.meta.retiredSessionTags).toContain(oldHistTag);

    // Branch 7 (Escalation) with live frozen participant reader: writes full typed UnsettledRetireOpEntry!
    const frozenReader = new CacheReaderRegistrationHandle('reader-frozen-s1');
    await frozenReader.ensureAliveSharedLock();
    localStorage.setItem(
      `${LS_READER_REG_PREFIX}${frozenReader.readerId}`,
      JSON.stringify({
        readerId: frozenReader.readerId,
        installedGen: 1,
        scopeHash: 'f'.repeat(64),
        visible: true,
        updatedAtMs: Date.now(),
      }),
    );

    // Seed an O-WhollyUnassignable corrupt eviction marker (missing sourceOwner)
    localStorage.setItem(`${LS_EVICT_OP_PREFIX}esc_test_1`, '{not-json');
    const escCycle = await runScopedRecoveryCycle({
      candidateScopeHash: null,
      policyProvider: () => 'allowed',
      sameScopeWaitTimeoutMs: 40,
    });
    expect(escCycle.escalatedRetireOpIds).toEqual(['retire-from-escalate:esc_test_1']);

    // Verify typed unsettledRetireOps record in IDB before frozenReader acks!
    const dbCheck = await openReadonlyCacheDb();
    const txCheck = dbCheck.transaction([RO_STORE_KEYRINGS], 'readonly');
    const metaAfterEsc = normalizeCacheMeta(
      await idbReq(txCheck.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
    );
    await idbTxComplete(txCheck);
    dbCheck.close();

    expect(metaAfterEsc.installedGen).toBeNull();
    expect(metaAfterEsc.minValidGen).toBe(2);
    expect(metaAfterEsc.unsettledRetireOps).toEqual([
      {
        retireOpId: 'retire-from-escalate:esc_test_1',
        minValidGen: 2,
        participantReaderIds: ['reader-frozen-s1'],
      },
    ]);
    const adminDeletesAfterFirstEsc = getReadonlyCacheMetrics().adminDeletes;

    // Crash recovery helper 1 (`runAcyclicRetireRecovery`) while frozenReader STILL hasn't acked:
    // 0 second physical wipe, keeps unsettledRetireOps pending!
    const recStillFrozen = await runAcyclicRetireRecovery({ waitTimeoutMs: 30 });
    expect(recStillFrozen.pendingIds).toEqual(['retire-from-escalate:esc_test_1']);
    expect(getReadonlyCacheMetrics().adminDeletes).toBe(adminDeletesAfterFirstEsc);

    // Now frozenReader hides/acks (writes early hide-ack), and recovery settles cleanly!
    await frozenReader.hideAndAckPendingOps();
    const recSettled = await runAcyclicRetireRecovery({ waitTimeoutMs: 100 });
    expect(recSettled.settledIds).toEqual(['retire-from-escalate:esc_test_1']);
    expect(localStorage.getItem(`${LS_RETIRE_OP_PREFIX}retire-from-escalate:esc_test_1`)).toBeNull();
    expect(
      localStorage.getItem(
        `${LS_HIDE_ACK_PREFIX}retire-from-escalate:esc_test_1.${frozenReader.readerId}`,
      ),
    ).toBeNull();
    await frozenReader.dispose();

    // Legacy R1 wipe-pending.v1 one-time atomic migration
    localStorage.setItem(LS_LEGACY_WIPE_PENDING_V1, '1');
    await runAcyclicRetireRecovery({ waitTimeoutMs: 50 });
    expect(localStorage.getItem(LS_LEGACY_WIPE_PENDING_V1)).toBeNull();

    // 515 tag rotations enforce 512 FIFO cap on retiredSessionTags!
    let latestMeta: CacheMetaV2 | null = null;
    for (let i = 0; i < 515; i += 1) {
      const hexTag = i.toString(16).padStart(64, '0');
      latestMeta = await runTIssueTx({
        issuedSessionTag: hexTag,
        userId: 'u1',
        normalizedOrigin: origin,
        spaceId: 'sp_T',
      });
    }
    expect(latestMeta!.retiredSessionTags.length).toBe(512);
    expect(latestMeta!.minValidGen).toBeGreaterThanOrEqual(2);
  });

  it('verifies lockless writerId BFCache rotation, F1/F2 cutpoints, 4-row classifyCookieAccountProbe, Step B 401 -> Step C, and cross-document settlementId steady state', async () => {
    const origin = normalizeOriginString(window.location.origin);
    const w0 = getCurrentDocumentWriterId();
    expect(w0).toMatch(/^[0-9a-f]{32}$/);

    // BFCache pageshow(persisted=true) rotates writerId so late pre-BFCache callback does 0 slot writes!
    let resolveInFlightLogin!: (v: { result: { ok: boolean }; issuedSessionTag: string }) => void;
    const lateLoginPromise = runLocklessAuthenticatedClaimFlow<{ ok: boolean }>({
      normalizedOrigin: origin,
      sendAuthMutation: () =>
        new Promise<{ result: { ok: boolean }; issuedSessionTag: string }>((res) => {
          resolveInFlightLogin = res;
        }),
    });
    await new Promise((r) => setTimeout(r, 5));
    const w1 = rotateWriterIdForBfcacheRestore();
    expect(w1).not.toBe(w0);
    const writesBeforeLateReturn = getReadonlyCacheMetrics().locklessSlotWrites;
    resolveInFlightLogin({ result: { ok: true }, issuedSessionTag: '1'.repeat(64) });
    const lateOutcome = await lateLoginPromise;
    expect(lateOutcome).toEqual({ ok: false, reason: 'superseded_or_rotated' });
    expect(getReadonlyCacheMetrics().locklessSlotWrites).toBe(writesBeforeLateReturn);

    // Cutpoint F1 (setItem throws -> 0 mutation) & Cutpoint F2 (getItem readback throws -> single-writer rollback on own slot ONLY!)
    const peerSlotKey = `${LS_AUTH_TAB_SLOT_PREFIX}${origin}:${'b'.repeat(32)}`;
    const peerSlotVal = JSON.stringify({
      schemaVersion: 3,
      writerId: 'b'.repeat(32),
      opId: 'peer-op-1',
      lamportSeq: 5,
      supersedesOpIds: [],
      intent: 'authenticated',
      phase: 'completed',
      issuedSessionTag: '2'.repeat(64),
      claimedAtMs: 1000,
      updatedAtMs: 1000,
    });
    const mapBacked = new Map<string, string>([[peerSlotKey, peerSlotVal]]);
    let failSetItem = true;
    let armF2ReadbackFailure = false;
    let failReadbackOnce = false;
    const customStorage = {
      get length() {
        return mapBacked.size;
      },
      key: (i: number) => Array.from(mapBacked.keys())[i] ?? null,
      getItem: (k: string) => {
        if (failReadbackOnce && k.endsWith(getCurrentDocumentWriterId())) {
          failReadbackOnce = false;
          throw new Error('F2 readback failed');
        }
        return mapBacked.get(k) ?? null;
      },
      setItem: (k: string, v: string) => {
        if (failSetItem) throw new Error('F1 quota exceeded');
        mapBacked.set(k, v);
        if (armF2ReadbackFailure && k.endsWith(getCurrentDocumentWriterId())) {
          armF2ReadbackFailure = false;
          failReadbackOnce = true;
        }
      },
      removeItem: (k: string) => {
        mapBacked.delete(k);
      },
      clear: () => mapBacked.clear(),
    } as Storage;

    const f1Res = await runLocklessAuthenticatedClaimFlow({
      normalizedOrigin: origin,
      storage: customStorage,
      sendAuthMutation: async () => ({ result: {}, issuedSessionTag: '3'.repeat(64) }),
    });
    expect(f1Res).toEqual({ ok: false, reason: 'f1_write_failed' });
    expect(mapBacked.get(peerSlotKey)).toBe(peerSlotVal);

    failSetItem = false;
    armF2ReadbackFailure = true;
    const f2Res = await runLocklessAuthenticatedClaimFlow({
      normalizedOrigin: origin,
      storage: customStorage,
      sendAuthMutation: async () => ({ result: {}, issuedSessionTag: '3'.repeat(64) }),
    });
    expect(f2Res).toEqual({ ok: false, reason: 'f2_readback_failed' });
    expect(mapBacked.get(peerSlotKey)).toBe(peerSlotVal);
    expect(mapBacked.has(`${LS_AUTH_TAB_SLOT_PREFIX}${origin}:${getCurrentDocumentWriterId()}`)).toBe(
      false,
    );

    // 4-Row classifyCookieAccountProbe truth table
    const revokedTag = 'd'.repeat(64);
    const activeTag = 'e'.repeat(64);
    expect(
      classifyCookieAccountProbe(
        new Response('{}', { status: 401, headers: makeCookieHeaders('none', 'unauthenticated') }),
        { detail: { code: 'AUTH_REQUIRED' } },
      ),
    ).toEqual({ kind: 'PROVED_SIGNED_OUT', settledInboundCookieTag: 'none' });

    expect(
      classifyCookieAccountProbe(
        new Response('{}', {
          status: 401,
          headers: makeCookieHeaders(revokedTag, 'unauthenticated'),
        }),
        { detail: { code: 'AUTH_REQUIRED' } },
      ),
    ).toEqual({ kind: 'PROVED_SIGNED_OUT', settledInboundCookieTag: revokedTag });

    expect(
      classifyCookieAccountProbe(
        new Response('{}', { status: 200, headers: makeCookieHeaders(activeTag, 'cookie') }),
        { session_tag: activeTag, csrf_token: 'csrf-tok-1' },
      ),
    ).toEqual({ kind: 'PROVED_ACTIVE_COOKIE', activeCookieTag: activeTag, csrfToken: 'csrf-tok-1' });

    // Row 4: Missing headers or mismatched session_tag -> UNPROVED
    expect(
      classifyCookieAccountProbe(new Response('{}', { status: 401 }), {
        detail: { code: 'AUTH_REQUIRED' },
      }),
    ).toEqual({ kind: 'UNPROVED' });
    expect(
      classifyCookieAccountProbe(
        new Response('{}', { status: 200, headers: makeCookieHeaders(activeTag, 'cookie') }),
        { session_tag: revokedTag, csrf_token: 'csrf-tok-1' },
      ),
    ).toEqual({ kind: 'UNPROVED' });

    // Step A (active cookie) -> Step B returns 401 AUTH_REQUIRED (peer already revoked!) -> Step C (PROVED_SIGNED_OUT) settles cleanly!
    let stepCall = 0;
    const mockFetcher = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      stepCall += 1;
      if (url === '/api/auth/me' && stepCall === 1) {
        return new Response(
          JSON.stringify({ session_tag: activeTag, csrf_token: 'csrf-live' }),
          { status: 200, headers: makeCookieHeaders(activeTag, 'cookie') },
        );
      }
      if (url === '/api/auth/logout' && stepCall === 2) {
        return new Response(JSON.stringify({ detail: { code: 'AUTH_REQUIRED' } }), {
          status: 401,
          headers: makeCookieHeaders(activeTag, 'unauthenticated'),
        });
      }
      return new Response(JSON.stringify({ detail: { code: 'AUTH_REQUIRED' } }), {
        status: 401,
        headers: makeCookieHeaders(activeTag, 'unauthenticated'),
      });
    }) as unknown as typeof fetch;

    const settledOut = await runCompensatingSignOutSettlement({
      normalizedOrigin: origin,
      fetcher: mockFetcher,
    });
    expect(settledOut.outcome).toBe('settled_signed_out');
    expect(settledOut.settledInboundCookieTag).toBe(activeTag);
    expect(settledOut.attemptsUsed).toBe(1);

    const sharedSettlement = getSharedSignedOutSettlement(Date.now(), localStorage, origin);
    expect(sharedSettlement).toEqual({
      settlementId: settledOut.settlementId,
      settledInboundCookieTag: activeTag,
    });
    expect(deriveArbitratedIntent(Date.now(), localStorage, origin).status).toBe('signed_out');

    // Steady-state polling with same settlementId + same rejected cookie tag -> 0 extra probes, 0 slot writes, 0 logouts!
    resetReadonlyCacheMetrics();
    const steadyProv = parseAuthProvenanceHeaders(
      new Response('{}', { status: 401, headers: makeCookieHeaders(activeTag, 'unauthenticated') }),
      settledOut.settlementId,
    );
    for (let poll = 0; poll < 3; poll += 1) {
      const obs = await reconcileCrossDocumentSignedOutObservation({
        dispatchSettlementId: settledOut.settlementId,
        provenance: steadyProv,
        normalizedOrigin: origin,
        fetcher: mockFetcher,
      });
      expect(obs.action).toBe('silent_steady_state');
    }
    expect(getReadonlyCacheMetrics().locklessExtraProbes).toBe(0);
    expect(getReadonlyCacheMetrics().locklessSlotWrites).toBe(0);
    expect(getReadonlyCacheMetrics().locklessLogoutCalls).toBe(0);

    // Late response from Tab B with older/null dispatchSettlementId !== cur.settlementId triggers 1 fresh probe!
    const staleTabB = await reconcileCrossDocumentSignedOutObservation({
      dispatchSettlementId: 'old-settlement-before-a',
      provenance: steadyProv,
      normalizedOrigin: origin,
      fetcher: mockFetcher,
    });
    expect(staleTabB.action).toBe('refreshed_tag_silent');
    expect(getReadonlyCacheMetrics().locklessExtraProbes).toBe(1);
    expect(getReadonlyCacheMetrics().locklessLogoutCalls).toBe(0);
  });

  it('verifies C3 32 scalars + open_ingest "" + raw fast_mode vs patchSessionFastMode negative control + O1/O2/O3 vs zero-delta quarantine + Criteria 1-10', async () => {
    setAuditForbiddenSentinels(['SECRET_VALUE_LEAK', 'RAW_TOOL_RESULT_BLOB', 'OPTIMISTIC_DRAFT_TEXT']);

    // Standard interactive mode MUST reject worker_id === "", whereas open_ingest allows ""!
    expect(
      projectSessionSummaryForCache(
        makeSessionFixture('ses_interactive_empty_worker', { worker_id: '' }),
        { allowRawServerFastMode: true },
      ),
    ).toBeNull();

    // Open ingest session with worker_id === "" and raw server fast_mode
    const rawOpenIngest = {
      ...makeSessionFixture('ses_open_1', {
        mode: 'open_ingest',
        worker_id: '',
        runtime_metadata: {
          fast_mode: {
            state: 'enabled',
            supported: true,
            service_tier: 'flex',
            reasoning_effort: 'high',
            observed_at: '2026-12-07T01:00:00Z',
            error_code: null,
            error_text: null,
          },
          secret_debug: 'SECRET_VALUE_LEAK',
        } as unknown as Record<string, unknown>,
        controls: {
          model: 'gpt-5',
          yolo: true,
          secret_refs: ['SECRET_VALUE_LEAK'],
        } as unknown as Record<string, unknown>,
        metadata: { internal_blob: 'SECRET_VALUE_LEAK' },
      }),
      latest_session_id: 'ses_open_2',
    };

    const projAllowedFast = projectSessionSummaryForCache(rawOpenIngest, {
      allowRawServerFastMode: true,
    });
    expect(projAllowedFast).not.toBeNull();
    expect(projAllowedFast!.worker_id).toBe('');
    expect(projAllowedFast!.latest_session_id).toBe('ses_open_2');
    expect(projAllowedFast!.runtime_metadata.fast_mode?.state).toBe('enabled');
    expect(projAllowedFast!.controls).toEqual({ model: 'gpt-5', yolo: true });
    expect(projAllowedFast!.metadata).toEqual({});

    // Negative control: client-patched fast_mode (allowRawServerFastMode=false) strips fast_mode!
    const projPatchedNegative = projectSessionSummaryForCache(rawOpenIngest, {
      allowRawServerFastMode: false,
    });
    expect(projPatchedNegative!.runtime_metadata).toEqual({});
    expect(projectSessionFastModeFromRawServer({ fast_mode: { state: 'invalid', supported: true } })).toBeUndefined();

    // Timeline projection strips payload.result & local attachment path/bytes and rejects optimistic rows
    expect(
      projectTimelineItemForCache({
        ...makeTimelineItemFixture('ses_1', 1_000_000_001, 'OPTIMISTIC_DRAFT_TEXT'),
      }),
    ).toBeNull();
    expect(
      projectTimelineItemForCache({
        ...makeTimelineItemFixture('ses_1', 2, 'OPTIMISTIC_DRAFT_TEXT', {
          payload: { optimistic: true },
        }),
      }),
    ).toBeNull();

    const cleanTlItem = projectTimelineItemForCache({
      ...makeTimelineItemFixture('ses_1', 1, 'Confirmed reply', {
        payload: {
          summary: 'ok',
          result: 'RAW_TOOL_RESULT_BLOB',
          attachments: [
            {
              filename: 'diagram.png',
              content_type: 'image/png',
              size_bytes: 1024,
              local_uri: 'file:///secret/diagram.png',
              data_base64: 'RAW_TOOL_RESULT_BLOB',
            },
          ],
        },
      }),
    });
    expect(cleanTlItem).not.toBeNull();
    expect(cleanTlItem!.payload).toEqual({
      summary: 'ok',
      attachments: [{ filename: 'diagram.png', content_type: 'image/png', size_bytes: 1024 }],
    });

    // Criterion 3 & 5: > 200 items trims older & sets trimmedOlder=true; single latest item > 262,144 B evicts!
    const items205 = Array.from({ length: 205 }, (_, idx) =>
      projectTimelineItemForCache(makeTimelineItemFixture('ses_1', idx + 1, `msg-${idx + 1}`))!,
    );
    const trimmed205 = trimTimelineForCacheBounds(items205);
    expect(trimmed205.evictEntirely).toBe(false);
    expect(trimmed205.trimmedOlder).toBe(true);
    expect(trimmed205.retained).toHaveLength(200);
    expect(trimmed205.retained[0]!.seq).toBe(6);

    const hugeLatest = projectTimelineItemForCache(
      makeTimelineItemFixture('ses_1', 1, 'X'.repeat(270_000)),
    )!;
    expect(trimTimelineForCacheBounds([hugeLatest]).evictEntirely).toBe(true);

    // Criterion 9: Explicit next_after_cursor === "" preserved (never truthy-coalesced!)
    expect(extractExplicitNextAfterCursor({ next_after_cursor: '' })).toBe('');
    expect(extractExplicitNextAfterCursor({})).toBeUndefined();

    // Criterion 10: Online O1 -> O2 -> O3 vs Branch B strict zero-delta quarantine validation!
    const baseItems = [makeTimelineItemFixture('ses_1', 1, 'hello')];
    const baseTd2 = await computeTestTd2Digest(baseItems);
    expect(
      evaluateOnlineSessionDeltaAgainstSealedCache({
        storedTimelineDigest: baseTd2,
        currentMemoryItems: baseItems,
        deltaResponse: { timeline_digest: baseTd2, has_more: false, items: [] },
      }).branch,
    ).toBe('O2_zero_change_keep_sealed');

    // O3: Same td2_ digest, has_more === false, items.length > 0 (legacy boundary replay) -> memory dedup ONLY!
    const o3Decision = evaluateOnlineSessionDeltaAgainstSealedCache({
      storedTimelineDigest: baseTd2,
      currentMemoryItems: baseItems,
      deltaResponse: { timeline_digest: baseTd2, has_more: false, items: baseItems },
    });
    expect(o3Decision).toEqual({
      branch: 'O3_memory_dedup_only_keep_sealed',
      dedupedMemoryItems: baseItems,
    });

    // Whereas Branch B quarantine survivor validation REJECTS items.length > 0 even when td2_ matches!
    expect(
      evaluateQuarantineSurvivorValidation({
        storedTimelineDigest: baseTd2,
        validationResponse: { timeline_digest: baseTd2, has_more: false, items: baseItems },
      }),
    ).toBe(false);
    expect(
      evaluateQuarantineSurvivorValidation({
        storedTimelineDigest: baseTd2,
        validationResponse: { timeline_digest: baseTd2, has_more: false, items: [] },
      }),
    ).toBe(true);

    // End-to-end IDB Criteria 1 (>5000), 2 (20 timelines LRU), 4 (MAX_SCOPES=3 LRU), 6 (7d TTL), 7 (single-item vs manifest tamper)
    const origin = 'http://localhost:3000';
    const tag = await computeSessionTagFromRawCookie('c3-cookie');
    const meta0 = await runTIssueTx({
      issuedSessionTag: tag,
      userId: 'u1',
      normalizedOrigin: origin,
      spaceId: 'sp_1',
    });
    const krRes = await installPreparedKeyringTx({
      webPolicyBinding: captureWebPolicyBinding(meta0, origin, 'u1'),
    });
    const hmacKey = krRes.keyring!.hmacKey;
    const acl = `at2_${'4'.repeat(40)}`;

    // Criterion 4: Touch 4 scopes -> oldest scope sp_1 is evicted at MAX_SCOPES = 3!
    const scopeHashes: string[] = [];
    for (const sp of ['sp_1', 'sp_2', 'sp_3', 'sp_4']) {
      const sh = await deriveScopeHash(hmacKey, buildCanonicalScope(origin, 'u1', sp));
      scopeHashes.push(sh);
      const dbMeta = await openReadonlyCacheDb();
      const txM = dbMeta.transaction([RO_STORE_KEYRINGS], 'readonly');
      const curMeta = normalizeCacheMeta(await idbReq(txM.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
      await idbTxComplete(txM);
      dbMeta.close();
      const owner = captureSourceOwner({
        meta: curMeta,
        normalizedOrigin: origin,
        userId: 'u1',
        spaceId: sp,
        scopeHash: sh,
      })!;
      const sess = makeSessionFixture(`s_${sp}`, { space_id: sp });
      await persistInboxCheckpointInScope({
        sourceOwner: owner,
        archivedView: false,
        paginationComplete: true,
        inboxCursor: `${sess.updated_at}|${sess.session_id}`,
        aclToken: acl,
        rawSessions: [sess],
        allowRawServerFastMode: true,
      });
    }
    const hydEvictedSp1 = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_1',
    });
    expect(hydEvictedSp1.candidate?.activeCheckpoint).toBeNull();
    const hydAliveSp4 = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_4',
    });
    expect(hydAliveSp4.candidate?.activeCheckpoint?.items).toHaveLength(1);

    // Criterion 2: Seed 21 timelines in sp_4 -> oldest timeline is evicted at MAX_TIMELINES_PER_SCOPE = 20!
    for (let i = 1; i <= 21; i += 1) {
      const dbM = await openReadonlyCacheDb();
      const txM = dbM.transaction([RO_STORE_KEYRINGS], 'readonly');
      const curM = normalizeCacheMeta(await idbReq(txM.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
      await idbTxComplete(txM);
      dbM.close();
      const owner4 = captureSourceOwner({
        meta: curM,
        normalizedOrigin: origin,
        userId: 'u1',
        spaceId: 'sp_4',
        scopeHash: scopeHashes[3]!,
      })!;
      const sid = `tl_ses_${String(i).padStart(2, '0')}`;
      const tlItems = [makeTimelineItemFixture(sid, 1, `msg-${sid}`)];
      const td2 = await computeTestTd2Digest(tlItems);
      await persistTimelineInScope({
        sourceOwner: owner4,
        sessionId: sid,
        rawItems: tlItems,
        isSingleFullSessionSync: true,
        hasMore: false,
        timelineDigest: td2,
        nextAfterSeq: 1,
        nextAfterCursor: `${tlItems[0]!.updated_at}|1`,
        nowMs: 1_000_000 + i * 100,
      });
    }
    const hyd20 = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_4',
      nowMs: 1_010_000,
    });
    expect(Object.keys(hyd20.candidate!.timelinesBySessionId)).toHaveLength(20);
    expect(hyd20.candidate!.timelinesBySessionId.tl_ses_01).toBeUndefined();
    expect(hyd20.candidate!.timelinesBySessionId.tl_ses_21).toBeDefined();

    // Criterion 7: Single-timeline ciphertext tamper purges ONLY tl_ses_21 while keeping 19 siblings intact;
    // Manifest tamper on sp_3 isolates ONLY sp_3 while keeping sp_4 readable!
    const canonicalSp4 = buildCanonicalScope(origin, 'u1', 'sp_4');
    const tl21RecId = await deriveRecordId(hmacKey, canonicalSp4, 0, 'timeline:tl_ses_21');
    const dbTamper = await openReadonlyCacheDb();
    const txT = dbTamper.transaction([RO_STORE_RECORDS], 'readwrite');
    const recStore = txT.objectStore(RO_STORE_RECORDS);
    const tl21Row = (await idbReq(
      recStore.get(buildRecordPrimaryKey(scopeHashes[3]!, tl21RecId)),
    )) as EncryptedRecordRowV2;
    const badCipher = new Uint8Array(tl21Row.ciphertext);
    badCipher[0] ^= 0xaa;
    recStore.put({ ...tl21Row, ciphertext: badCipher });

    const manSp3Id = await deriveRecordId(
      hmacKey,
      buildCanonicalScope(origin, 'u1', 'sp_3'),
      0,
      'manifest',
    );
    const manSp3Row = (await idbReq(
      recStore.get(buildRecordPrimaryKey(scopeHashes[2]!, manSp3Id)),
    )) as EncryptedRecordRowV2;
    const badManCipher = new Uint8Array(manSp3Row.ciphertext);
    badManCipher[0] ^= 0x55;
    recStore.put({ ...manSp3Row, ciphertext: badManCipher });
    await idbTxComplete(txT);
    dbTamper.close();

    const hydSp3Corrupt = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_3',
      nowMs: 1_010_000,
    });
    expect(hydSp3Corrupt.status).toBe('corrupt_scope_isolated');

    const hydSp4AfterSingleTamper = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_4',
      nowMs: 1_010_000,
    });
    expect(hydSp4AfterSingleTamper.status).toBe('ok');
    expect(Object.keys(hydSp4AfterSingleTamper.candidate!.timelinesBySessionId)).toHaveLength(19);
    expect(hydSp4AfterSingleTamper.candidate!.timelinesBySessionId.tl_ses_21).toBeUndefined();
    expect(hydSp4AfterSingleTamper.candidate!.timelinesBySessionId.tl_ses_20).toBeDefined();

    // Criterion 6: 7-day TTL expiry purges expired checkpoint & timelines
    expect(
      checkWarmCheckpointPrerequisites({
        checkpoint: hydSp4AfterSingleTamper.candidate!.activeCheckpoint,
        expectedArchivedView: false,
        nowMs: Date.now() + 604_800_001,
      }),
    ).toBe(false);

    // 3-way forbidden sentinel counts remain strictly 0, and > 5,000 items rejects & deletes view checkpoint!
    expect(getReadonlyCacheMetrics().rawCiphertextForbiddenSentinelCount).toBe(0);
    expect(getReadonlyCacheMetrics().decryptedProjectionForbiddenSentinelCount).toBe(0);
    const over5000 = Array.from({ length: 5001 }, (_, i) => makeSessionFixture(`x${i}`));
    expect(projectSessionBatchForCache(over5000)).toBeNull();
    const dbM5k = await openReadonlyCacheDb();
    const txM5k = dbM5k.transaction([RO_STORE_KEYRINGS], 'readonly');
    const curM5k = normalizeCacheMeta(await idbReq(txM5k.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
    await idbTxComplete(txM5k);
    dbM5k.close();
    const res5001 = await persistInboxCheckpointInScope({
      sourceOwner: captureSourceOwner({
        meta: curM5k,
        normalizedOrigin: origin,
        userId: 'u1',
        spaceId: 'sp_4',
        scopeHash: scopeHashes[3]!,
      })!,
      archivedView: false,
      paginationComplete: true,
      inboxCursor: '2026-12-07T01:00:00.000000Z|x0',
      aclToken: `at2_${'9'.repeat(40)}`,
      rawSessions: over5000,
    });
    expect(res5001.persisted).toBe(false);
    const hydAfter5001 = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_4',
    });
    expect(hydAfter5001.candidate!.activeCheckpoint).toBeNull();
  });

  it('verifies C4 3-axis classifier, V2 pre/post-registration S->T / S->T->S switch compensation, foreign S non-blocking T reveal, 5-condition A->B->A re-grant, and post-unmount SessionContentDeletion', async () => {
    const origin = 'http://localhost:3000';
    const tag = await computeSessionTagFromRawCookie('c4-cookie');
    const metaInit = await runTIssueTx({
      issuedSessionTag: tag,
      userId: 'u1',
      normalizedOrigin: origin,
      spaceId: 'sp_S',
    });
    const kr = await installPreparedKeyringTx({
      webPolicyBinding: captureWebPolicyBinding(metaInit, origin, 'u1'),
    });
    const hmacKey = kr.keyring!.hmacKey;
    const scopeS = await deriveScopeHash(hmacKey, buildCanonicalScope(origin, 'u1', 'sp_S'));
    const scopeT = await deriveScopeHash(hmacKey, buildCanonicalScope(origin, 'u1', 'sp_T'));

    const ownerS = captureSourceOwner({
      meta: kr.meta,
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_S',
      scopeHash: scopeS,
    })!;
    const liveEmpty = await queryLiveReadersFromLocks();

    // Non-string array digest ["<64-hex>"] MUST fall into D-InvalidRemainder (NOT D-ExactAclRevoke)!
    const arrayDigestClass = classifyScopedOpById({
      id: 'op_arr_digest',
      rawCmdText: JSON.stringify({
        sourceOwner: ownerS,
        rootSessionId: 'ses_s_rev',
        rootSessionHash: 'a'.repeat(64),
        reason: 'acl_revoke',
        revocationProofKind: 'inbox_token',
        revokedTokenDigest: ['b'.repeat(64)],
      }),
      waitEnvText: null,
      meta: kr.meta,
      liveReaders: liveEmpty,
      policyState: 'allowed',
      scopeManifestReadable: true,
    });
    expect(arrayDigestClass.kind).toBe('D-InvalidRemainder');

    // Participant-only corruption in waitEnvText (both with rawCmdText and waitEnvText-only) still resolves D-ExactAclRevoke!
    const partCorruptClass = classifyScopedOpById({
      id: 'op_part_corrupt',
      rawCmdText: JSON.stringify({
        sourceOwner: ownerS,
        rootSessionId: 'ses_s_rev',
        rootSessionHash: 'a'.repeat(64),
        reason: 'acl_revoke',
        revocationProofKind: 'inbox_token',
        revokedTokenDigest: 'b'.repeat(64),
      }),
      waitEnvText: JSON.stringify({
        sourceOwner: ownerS,
        participantReaderIds: 'not-an-array',
      }),
      meta: kr.meta,
      liveReaders: liveEmpty,
      policyState: 'allowed',
      scopeManifestReadable: true,
    });
    expect(partCorruptClass.kind).toBe('D-ExactAclRevoke');

    const waitOnlyPartCorruptClass = classifyScopedOpById({
      id: 'op_wait_only_part_corrupt',
      rawCmdText: null,
      waitEnvText: JSON.stringify({
        sourceOwner: ownerS,
        affectedSessionHashes: ['a'.repeat(64)],
        reason: 'acl_revoke',
        revocationProofKind: 'inbox_token',
        revokedTokenDigest: 'b'.repeat(64),
        participantReaderIds: 'not-an-array',
      }),
      meta: kr.meta,
      liveReaders: liveEmpty,
      policyState: 'allowed',
      scopeManifestReadable: true,
    });
    expect(waitOnlyPartCorruptClass.kind).toBe('D-ExactAclRevoke');

    // Seed checkpoints in both S and T (equal manifestRev = 1)
    const acl1 = `at2_${'1'.repeat(40)}`;
    const sesSParent = makeSessionFixture('ses_s_parent', { space_id: 'sp_S' });
    const sesSChild = makeSessionFixture('ses_s_child', {
      space_id: 'sp_S',
      session_role: 'subagent',
      parent_session_id: 'ses_s_parent',
    });
    const sesSRev = makeSessionFixture('ses_s_rev', { space_id: 'sp_S' });
    await persistInboxCheckpointInScope({
      sourceOwner: ownerS,
      archivedView: false,
      paginationComplete: true,
      inboxCursor: `${sesSParent.updated_at}|ses_s_parent`,
      aclToken: acl1,
      rawSessions: [sesSParent, sesSChild, sesSRev],
      allowRawServerFastMode: true,
    });

    const metaT = await switchActiveSpaceTx({ nextSpaceId: 'sp_T' });
    const ownerT = captureSourceOwner({
      meta: metaT,
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_T',
      scopeHash: scopeT,
    })!;
    const sesT1 = makeSessionFixture('ses_t_1', { space_id: 'sp_T' });
    await persistInboxCheckpointInScope({
      sourceOwner: ownerT,
      archivedView: false,
      paginationComplete: true,
      inboxCursor: `${sesT1.updated_at}|ses_t_1`,
      aclToken: acl1,
      rawSessions: [sesT1],
      allowRawServerFastMode: true,
    });

    // Switch back to S -> hydrate candidate S -> test BOTH pre-reg S->T and post-reg/pre-flushSync S->T->S compensation!
    await switchActiveSpaceTx({ nextSpaceId: 'sp_S' });
    const hydS = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_S',
    });
    const reader = new CacheReaderRegistrationHandle('reader-v2-switch');
    reader.setTarget('sp_S', scopeS);

    // 1) Pre-registration S -> T switch: durableScopeRev incremented before V2!
    await switchActiveSpaceTx({ nextSpaceId: 'sp_T', readerId: reader.readerId });
    const preSwitchReveal = await runV0ToV2CandidateReveal({
      reader,
      candSnap: hydS.candidate!,
      policyProvider: () => 'allowed',
      publishWithFlushSync: () => {
        throw new Error('Must not publish stale S!');
      },
    });
    expect(preSwitchReveal.revealed).toBe(false);

    // 2) S -> T -> S round-trip: old candidate S from rev-2 MUST fail gate_c_target_or_foreground_rev at rev-4!
    await switchActiveSpaceTx({ nextSpaceId: 'sp_S', readerId: reader.readerId });
    reader.setTarget('sp_S', scopeS);
    const roundTripStaleReveal = await runV0ToV2CandidateReveal({
      reader,
      candSnap: hydS.candidate!,
      policyProvider: () => 'allowed',
      publishWithFlushSync: () => {
        throw new Error('Must not publish stale S after S->T->S!');
      },
    });
    expect(roundTripStaleReveal).toEqual({
      revealed: false,
      reason: 'gate_c_target_or_foreground_rev',
    });

    // 3) Post-registration, pre-flushSync local switch S -> T atomic compensation:
    // visible: false MUST be restored in L3, 0 stale publications, 0 registrationsLeftVisibleAfterRejectedReveals!
    const hydSFresh = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_S',
    });
    let publishedCount = 0;
    const postRegSwitched = await runV0ToV2CandidateReveal({
      reader,
      candSnap: hydSFresh.candidate!,
      policyProvider: () => 'allowed',
      onBeforeFlushSyncHook: () => {
        // Simulate synchronous local target switch right AFTER L3 registered visible: true and right BEFORE flushSync!
        reader.setTarget('sp_T', scopeT);
      },
      publishWithFlushSync: () => {
        publishedCount += 1;
      },
    });
    expect(postRegSwitched).toEqual({
      revealed: false,
      reason: 'post_reg_pre_flush_switched_compensated',
    });
    expect(publishedCount).toBe(0);
    expect(getReadonlyCacheMetrics().stalePublications).toBe(0);
    expect(getReadonlyCacheMetrics().registrationsLeftVisibleAfterRejectedReveals).toBe(0);
    expect(JSON.parse(localStorage.getItem(`${LS_READER_REG_PREFIX}${reader.readerId}`)!).visible).toBe(
      false,
    );

    // 4) Foreign uncommitted S op discovered by T reader while frozen S participant has NOT acked:
    // T reader commits physical RS-Commit(S), detaches RS-WaitAndSettle(S), and positively reveals T without blocking!
    const frozenSReader = new CacheReaderRegistrationHandle('reader-frozen-in-S');
    await frozenSReader.ensureAliveSharedLock();
    localStorage.setItem(
      `${LS_READER_REG_PREFIX}${frozenSReader.readerId}`,
      JSON.stringify({
        readerId: frozenSReader.readerId,
        installedGen: kr.meta.installedGen,
        scopeHash: scopeS,
        visible: true,
        updatedAtMs: Date.now(),
      }),
    );

    const metaNowT = await switchActiveSpaceTx({ nextSpaceId: 'sp_T', readerId: reader.readerId });
    const ownerSForEvict = captureSourceOwner({
      meta: metaNowT,
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_S',
      scopeHash: scopeS,
    })!;
    const revokedAclDigest = await sha256Utf8Hex(acl1);
    const sesRevHash = await deriveSessionHash(
      hmacKey,
      buildCanonicalScope(origin, 'u1', 'sp_S'),
      'ses_s_rev',
    );
    localStorage.setItem(
      `${LS_EVICT_OP_PREFIX}evict_foreign_s`,
      JSON.stringify({
        schemaVersion: 2,
        evictOpId: 'evict_foreign_s',
        sourceOwner: ownerSForEvict,
        rootSessionId: 'ses_s_rev',
        rootSessionHash: sesRevHash,
        reason: 'acl_revoke',
        revocationProofKind: 'inbox_token',
        revokedTokenDigest: revokedAclDigest,
      }),
    );

    const hydT = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_T',
    });
    reader.setTarget('sp_T', scopeT);
    const detachedPromises: Promise<void>[] = [];
    let tRevealed = false;
    const tRevealRes = await runV0ToV2CandidateReveal({
      reader,
      candSnap: hydT.candidate!,
      policyProvider: () => 'allowed',
      sameScopeWaitTimeoutMs: 50,
      detachedForeignWaitPromises: detachedPromises,
      publishWithFlushSync: () => {
        tRevealed = true;
      },
    });
    expect(tRevealRes).toEqual({ revealed: true });
    expect(tRevealed).toBe(true);
    expect(detachedPromises.length).toBe(1);

    // Let frozen S reader ack and settle the detached promise cleanly
    await frozenSReader.hideAndAckPendingOps();
    await Promise.all(detachedPromises);
    await frozenSReader.dispose();
    await reader.dispose();

    // 5) 5-Condition A -> B -> A Re-grant vs Permanent Privacy Tombstone & Transitive Child Lineage!
    const metaBackS = await switchActiveSpaceTx({ nextSpaceId: 'sp_S' });
    const ownerBackS = captureSourceOwner({
      meta: metaBackS,
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_S',
      scopeHash: scopeS,
    })!;
    // Privacy-delete parent ses_s_parent -> transitively tombstones ses_s_child permanently!
    await runScopedSessionEvictionWriter({
      sourceOwner: ownerBackS,
      rootSessionId: 'ses_s_parent',
      reason: 'privacy_delete',
      revocationProofKind: null,
      revokedTokenDigest: null,
      waitTimeoutMs: 50,
    });

    const hydSCheck = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_S',
    });
    // Same-digest acl1 replay MUST keep ses_s_rev blocked (0 revival)!
    const sameDigestAttempt = await persistInboxCheckpointInScope({
      sourceOwner: {
        ...ownerBackS,
        reqStartManifestRev: hydSCheck.manifest!.manifestRev,
      },
      archivedView: false,
      paginationComplete: true,
      inboxCursor: `${sesSRev.updated_at}|ses_s_rev`,
      aclToken: acl1,
      rawSessions: [sesSParent, sesSChild, sesSRev],
      expandedRegrantPage: {
        acl_token: acl1,
        authorized_session_ids_omitted: false,
        authorized_session_ids: ['ses_s_parent', 'ses_s_child', 'ses_s_rev'],
      },
      allowRawServerFastMode: true,
    });
    expect(sameDigestAttempt.effectiveItems.map((x) => x.session_id)).toEqual([]);

    // Fresh distinct acl2 re-grants ACL-revoked ses_s_rev ONLY, while ses_s_parent & ses_s_child remain permanently blocked!
    const acl2 = `at2_${'2'.repeat(40)}`;
    const freshRegrantAttempt = await persistInboxCheckpointInScope({
      sourceOwner: {
        ...ownerBackS,
        reqStartManifestRev: sameDigestAttempt.manifestRev,
      },
      archivedView: false,
      paginationComplete: true,
      inboxCursor: `${sesSRev.updated_at}|ses_s_rev`,
      aclToken: acl2,
      rawSessions: [sesSParent, sesSChild, sesSRev],
      expandedRegrantPage: {
        acl_token: acl2,
        authorized_session_ids_omitted: false,
        authorized_session_ids: ['ses_s_parent', 'ses_s_child', 'ses_s_rev'],
      },
      allowRawServerFastMode: true,
    });
    expect(freshRegrantAttempt.effectiveItems.map((x) => x.session_id)).toEqual(['ses_s_rev']);

    const manCheck = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_S',
    });
    const dbLiveM = await openReadonlyCacheDb();
    const txLiveM = dbLiveM.transaction([RO_STORE_KEYRINGS], 'readonly');
    const liveMetaAfterDel = normalizeCacheMeta(
      await idbReq(txLiveM.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
    );
    await idbTxComplete(txLiveM);
    dbLiveM.close();
    const dummyDecision = await evaluateSessionAclTombstoneRegrant({
      meta: liveMetaAfterDel,
      manifest: manCheck.manifest!,
      stageAReadManifestRev: manCheck.manifest!.manifestRev,
      sourceOwner: { ...ownerBackS, reqStartManifestRev: manCheck.manifest!.manifestRev },
      sessionHash: await deriveSessionHash(
        hmacKey,
        buildCanonicalScope(origin, 'u1', 'sp_S'),
        'ses_s_child',
      ),
      sessionId: 'ses_s_child',
      httpStatus: 200,
      page: {
        acl_token: acl2,
        authorized_session_ids_omitted: false,
        authorized_session_ids: ['ses_s_child'],
      },
    });
    expect(dummyDecision.outcome).toBe('blocked_permanent_privacy');

    // 6) SessionContentDeletion completes eviction & onDeleted even if unmounted before POST resolves!
    let resolveDeleteFetch!: (r: Response) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise<Response>((res) => {
            resolveDeleteFetch = res;
          }),
      ),
    );
    const onDeletedSpy = vi.fn();
    const delView = render(
      <SessionContentDeletion
        spaceId="sp_S"
        userId="u1"
        csrfToken="csrf-1"
        locale="en-US"
        session={{
          session_id: 'ses_s_rev',
          title: 'Revocable',
          updated_at: '2026-12-07T01:00:00.000000Z',
        }}
        disabled={false}
        onBusy={() => {}}
        onDeleted={onDeletedSpy}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Delete this session’s server content…' }));
    fireEvent.click(
      screen.getByRole('checkbox', {
        name: 'I understand the server content will be permanently deleted and cannot be restored',
      }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Confirm permanent deletion' }));

    // Unmount component BEFORE HTTP response returns!
    delView.unmount();

    resolveDeleteFetch(
      new Response(
        JSON.stringify({
          schema: 'privacy.session-deletion.v1',
          session_id: 'ses_s_rev',
          deleted_at: '2026-12-07T02:00:00Z',
          scope: 'agenthub_server',
        }),
        { status: 200, headers: makeCookieHeaders(tag, 'cookie') },
      ),
    );

    await waitFor(() => expect(onDeletedSpy).toHaveBeenCalledWith('ses_s_rev'));
    const hydAfterPostUnmountDelete = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: origin,
      userId: 'u1',
      spaceId: 'sp_S',
    });
    expect(hydAfterPostUnmountDelete.candidate?.activeCheckpoint?.items ?? []).toHaveLength(0);
  });

  it('verifies App warm cache Branch A pinned-timestamp 205/201 dual-tail pagination & G3-3 dual-identity (viewer 10/10, owner 15/15) 18-timeline Branch B survivor promotion', async () => {
    localStorage.setItem('agenthub.appMode', 'session');
    const origin = normalizeOriginString(window.location.origin);
    const viewerTag = await computeSessionTagFromRawCookie('viewer-session');
    const ownerTag = await computeSessionTagFromRawCookie('owner-session');
    const contToken = '7'.repeat(64);
    const aclInit = `at2_${'a'.repeat(40)}`;
    const aclChanged = `at2_${'b'.repeat(40)}`;

    // --- Part 1: Pinned-timestamp 205/201 Branch A warm 2-page fixture ---
    const makePinnedSessions = (): AgentSession[] => {
      const list: AgentSession[] = [];
      // s001 @ 02:03:20Z .. s201 @ 02:00:01Z (200 items strictly decreasing, skipping s002 which starts at 02:03:19Z before archiving!)
      for (let i = 1; i <= 201; i += 1) {
        const sid = `s${String(i).padStart(3, '0')}`;
        const secTotal = 201 - i + 1; // 201..1 seconds after 02:00:00Z
        const mm = String(Math.floor(secTotal / 60)).padStart(2, '0');
        const ss = String(secTotal % 60).padStart(2, '0');
        list.push(
          makeSessionFixture(sid, {
            space_id: 'sp_205',
            title: `Pinned ${sid}`,
            display_title: `Pinned ${sid}`,
            updated_at: `2026-12-07T02:${mm}:${ss}.000000Z`,
          }),
        );
      }
      for (let i = 202; i <= 205; i += 1) {
        const sid = `s${String(i).padStart(3, '0')}`;
        const ss = String(206 - i).padStart(2, '0'); // 04..01Z
        list.push(
          makeSessionFixture(sid, {
            space_id: 'sp_205',
            title: `Pinned ${sid}`,
            display_title: `Pinned ${sid}`,
            updated_at: `2026-12-07T00:00:${ss}.000000Z`,
          }),
        );
      }
      return list;
    };

    const initial205 = makePinnedSessions();
    const meta205 = await runTIssueTx({
      issuedSessionTag: viewerTag,
      userId: 'u_p3_viewer',
      normalizedOrigin: origin,
      spaceId: 'sp_205',
    });
    const kr205 = await installPreparedKeyringTx({
      webPolicyBinding: captureWebPolicyBinding(meta205, origin, 'u_p3_viewer'),
    });
    const scope205 = await deriveScopeHash(
      kr205.keyring!.hmacKey,
      buildCanonicalScope(origin, 'u_p3_viewer', 'sp_205'),
    );
    const owner205 = captureSourceOwner({
      meta: kr205.meta,
      normalizedOrigin: origin,
      userId: 'u_p3_viewer',
      spaceId: 'sp_205',
      scopeHash: scope205,
    })!;
    await persistInboxCheckpointInScope({
      sourceOwner: owner205,
      archivedView: false,
      paginationComplete: true,
      inboxCursor: '2026-12-07T00:00:05.000000Z|s000',
      aclToken: aclInit,
      continuityToken: contToken,
      rawSessions: initial205,
      allowRawServerFastMode: true,
    });
    const s001Tl = [makeTimelineItemFixture('s001', 1, 'SENTINEL_S001_SAME_FRAME')];
    await persistTimelineInScope({
      sourceOwner: owner205,
      sessionId: 's001',
      rawItems: s001Tl,
      isSingleFullSessionSync: true,
      hasMore: false,
      timelineDigest: await computeTestTd2Digest(s001Tl),
      nextAfterSeq: 1,
      nextAfterCursor: `${s001Tl[0]!.updated_at}|1`,
    });

    const authorized204 = initial205
      .filter((s) => s.session_id !== 's002')
      .map((s) => s.session_id);
    let sessionsFullListCalls = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost:3000');
        const h = makeCookieHeaders(viewerTag, 'cookie');
        if (url.pathname === '/api/auth/me') {
          return new Response(
            JSON.stringify({
              user: { id: 'u_p3_viewer', email: 'v@example.com', role: 'viewer' },
              csrf_token: 'csrf-v',
              session_tag: viewerTag,
              space: { space_id: 'sp_205', name: 'Pinned 205', role: 'viewer' },
              spaces: [{ space_id: 'sp_205', name: 'Pinned 205', role: 'viewer' }],
            }),
            { status: 200, headers: h },
          );
        }
        if (url.pathname === '/api/settings') {
          return new Response(
            JSON.stringify({
              preferences: {
                locale: 'en-US',
                theme_mode: 'dark',
                voice_mode: 'standard',
                voice_language: 'en-US',
                quick_replies: [],
              },
              worker_runtime_defaults: {
                max_concurrent_jobs: 2,
                job_poll_interval_seconds: 5,
                heartbeat_interval_seconds: 30,
              },
              features: {
                work_graph_v2_api_enabled: false,
                readonly_local_cache_disabled: false,
              },
              options: {
                locales: [],
                theme_modes: [],
                voice_modes: [],
                voice_languages: [],
                cache_continuity_token: contToken,
              },
              limits: {
                max_session_attachments: 4,
                max_session_attachment_bytes: 1024,
                max_voice_audio_bytes: 1024,
              },
            }),
            { status: 200, headers: h },
          );
        }
        if (url.pathname === '/api/sessions') {
          sessionsFullListCalls += 1;
          return new Response(JSON.stringify({ items: [] }), { status: 200, headers: h });
        }
        if (url.pathname === '/api/sync/inbox') {
          const cur = url.searchParams.get('cursor') ?? '';
          // Warm request MUST suppress auto-derived updated_after and session_after!
          expect(url.searchParams.has('updated_after')).toBe(false);
          expect(url.searchParams.has('session_after')).toBe(false);
          if (cur === '2026-12-07T00:00:05.000000Z|s000') {
            // Page 0: s002 archived @ 01:00:00Z + first 199 active items -> has_more: true
            return new Response(
              JSON.stringify({
                archived: false,
                cursor: '2026-12-07T02:03:19.000000Z|s003',
                has_more: true,
                items: initial205.filter((s) => s.session_id !== 's002' && s.session_id !== 's001'),
                removed_session_ids: ['s002'],
                authorized_session_ids: authorized204,
                authorized_session_ids_omitted: false,
                acl_token: aclInit,
                stream_cursor: '',
              }),
              { status: 200, headers: h },
            );
          }
          // Continuation Page 1: s001 @ 02:03:20Z -> has_more: false!
          expect(url.searchParams.get('known_acl_token') ?? '').toBe('');
          return new Response(
            JSON.stringify({
              archived: false,
              cursor: '2026-12-07T02:03:20.000000Z|s001',
              has_more: false,
              items: [initial205[0]!],
              removed_session_ids: [],
              authorized_session_ids: authorized204,
              authorized_session_ids_omitted: false,
              acl_token: aclInit,
              stream_cursor: '',
            }),
            { status: 200, headers: h },
          );
        }
        return new Response(JSON.stringify({ items: [] }), { status: 200, headers: h });
      }),
    );

    const view205 = render(<App />);
    await waitFor(() =>
      expect(screen.getByText('SENTINEL_S001_SAME_FRAME')).toBeInTheDocument(),
    );
    expect(sessionsFullListCalls).toBe(0);
    const snap205 = globalProtectedCacheStore.getSnapshot();
    expect(snap205.sessions).toHaveLength(204);
    expect(snap205.selectedSessionId).toBe('s001');
    expect(snap205.sessions.some((s) => s.session_id === 's002')).toBe(false);
    view205.unmount();

    // --- Part 2: G3-3 Dual-Identity (viewer 10/10, owner 15/15) 18-Timeline Branch B Fixture ---
    const runG33IdentityAudit = async (role: 'viewer' | 'owner') => {
      idbEnv = new InMemoryIDBEnvironment();
      Object.defineProperty(globalThis, 'indexedDB', {
        value: idbEnv.createFactory(),
        configurable: true,
        writable: true,
      });
      localStorage.clear();
      localStorage.setItem('agenthub.appMode', 'session');
      clearActiveSpace();
      setAuthenticatedSpace('sp_p3_rev', true);
      globalProtectedCacheStore.hideSynchronously();
      resetReadonlyCacheMetrics();

      const userId = role === 'viewer' ? 'u_p3_viewer' : 'u_p3_owner';
      const sessTag = role === 'viewer' ? viewerTag : ownerTag;
      const metaG = await runTIssueTx({
        issuedSessionTag: sessTag,
        userId,
        normalizedOrigin: origin,
        spaceId: 'sp_p3_rev',
      });
      const krG = await installPreparedKeyringTx({
        webPolicyBinding: captureWebPolicyBinding(metaG, origin, userId),
      });
      const scopeG = await deriveScopeHash(
        krG.keyring!.hmacKey,
        buildCanonicalScope(origin, userId, 'sp_p3_rev'),
      );

      const alphaActive = [
        ...Array.from({ length: 47 }, (_, i) =>
          makeSessionFixture(`ses_alpha_act_${String(i + 1).padStart(2, '0')}`, {
            space_id: 'sp_p3_rev',
            worker_id: 'wrk-p3-alpha',
          }),
        ),
        ...Array.from({ length: 3 }, (_, i) =>
          makeSessionFixture(`ses_alpha_sub_${String(i + 1).padStart(2, '0')}`, {
            space_id: 'sp_p3_rev',
            worker_id: 'wrk-p3-alpha',
            session_role: 'subagent',
            parent_session_id: 'ses_alpha_act_01',
          }),
        ),
      ];
      const alphaArchived = [
        ...Array.from({ length: 15 }, (_, i) =>
          makeSessionFixture(`ses_alpha_arc_${String(i + 1).padStart(2, '0')}`, {
            space_id: 'sp_p3_rev',
            worker_id: 'wrk-p3-alpha',
            archived_at: '2026-12-07T00:30:00Z',
          }),
        ),
        ...Array.from({ length: 5 }, (_, i) =>
          makeSessionFixture(`ses_alpha_arc_sub_${String(i + 1).padStart(2, '0')}`, {
            space_id: 'sp_p3_rev',
            worker_id: 'wrk-p3-alpha',
            session_role: 'subagent',
            parent_session_id: 'ses_alpha_arc_01',
            archived_at: '2026-12-07T00:30:00Z',
          }),
        ),
      ];
      const betaDeletedLineage = [
        makeSessionFixture('ses_beta_p01', { space_id: 'sp_p3_rev', worker_id: 'wrk-p3-beta' }),
        ...Array.from({ length: 7 }, (_, i) =>
          makeSessionFixture(`ses_beta_c0${i + 1}`, {
            space_id: 'sp_p3_rev',
            worker_id: 'wrk-p3-beta',
            session_role: 'subagent',
            parent_session_id: i === 0 ? 'ses_beta_p01' : 'ses_beta_c01',
          }),
        ),
      ];
      const betaActiveSurviving = Array.from({ length: 32 }, (_, i) =>
        makeSessionFixture(`ses_beta_act_${String(i + 1).padStart(2, '0')}`, {
          space_id: 'sp_p3_rev',
          worker_id: 'wrk-p3-beta',
          updated_at: `2026-12-07T03:00:${String(32 - i).padStart(2, '0')}.000000Z`,
        }),
      );
      const betaArchivedSurviving = Array.from({ length: 25 }, (_, i) =>
        makeSessionFixture(`ses_beta_arc_${String(i + 1).padStart(2, '0')}`, {
          space_id: 'sp_p3_rev',
          worker_id: 'wrk-p3-beta',
          archived_at: '2026-12-07T00:30:00Z',
        }),
      );

      const allActiveInit = [...alphaActive, ...betaDeletedLineage, ...betaActiveSurviving];
      const allArchivedInit = [...alphaArchived, ...betaArchivedSurviving];

      const getFreshOwner = async () => {
        const dbM = await openReadonlyCacheDb();
        const txM = dbM.transaction([RO_STORE_KEYRINGS], 'readonly');
        const m = normalizeCacheMeta(await idbReq(txM.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
        await idbTxComplete(txM);
        dbM.close();
        return captureSourceOwner({
          meta: m,
          normalizedOrigin: origin,
          userId,
          spaceId: 'sp_p3_rev',
          scopeHash: scopeG,
        })!;
      };

      await persistInboxCheckpointInScope({
        sourceOwner: await getFreshOwner(),
        archivedView: false,
        paginationComplete: true,
        inboxCursor: '2026-12-07T03:00:32.000000Z|ses_beta_act_01',
        aclToken: aclInit,
        continuityToken: contToken,
        rawSessions: allActiveInit,
        allowRawServerFastMode: true,
      });
      await persistInboxCheckpointInScope({
        sourceOwner: await getFreshOwner(),
        archivedView: true,
        paginationComplete: true,
        inboxCursor: '2026-12-07T01:00:00.000000Z|ses_beta_arc_01',
        aclToken: aclInit,
        continuityToken: contToken,
        rawSessions: allArchivedInit,
        allowRawServerFastMode: true,
      });

      const named18Ids = [
        'ses_alpha_act_01',
        'ses_alpha_act_02',
        'ses_alpha_act_03',
        'ses_alpha_arc_01',
        'ses_alpha_arc_02',
        'ses_beta_p01',
        'ses_beta_c01',
        'ses_beta_c02',
        'ses_beta_act_01',
        'ses_beta_act_02',
        'ses_beta_act_03',
        'ses_beta_act_04',
        'ses_beta_act_05',
        'ses_beta_act_06',
        'ses_beta_act_07',
        'ses_beta_arc_01',
        'ses_beta_arc_02',
        'ses_beta_arc_03',
      ];
      const td2ById: Record<string, string> = {};
      for (const sid of named18Ids) {
        const items5 = [1, 2, 3, 4, 5].map((seq) =>
          makeTimelineItemFixture(sid, seq, `SENTINEL_TL_${sid}_SEQ_${seq}`),
        );
        const td2 = await computeTestTd2Digest(items5);
        td2ById[sid] = td2;
        await persistTimelineInScope({
          sourceOwner: await getFreshOwner(),
          sessionId: sid,
          rawItems: items5,
          isSingleFullSessionSync: true,
          hasMore: false,
          timelineDigest: td2,
          nextAfterSeq: 5,
          nextAfterCursor: `${items5[4]!.updated_at}|5`,
        });
      }

      // After final alpha revocation for viewer + privacy deletion of ses_beta_p01 lineage for BOTH:
      const postActive =
        role === 'viewer' ? betaActiveSurviving : [...alphaActive, ...betaActiveSurviving];
      const postArchived =
        role === 'viewer' ? betaArchivedSurviving : [...alphaArchived, ...betaArchivedSurviving];
      const postAuthorizedIds = [...postActive, ...postArchived].map((s) => s.session_id);
      expect(postAuthorizedIds).toHaveLength(role === 'viewer' ? 57 : 127);

      let rawTimelineEndpointCalls = 0;
      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
          const url = new URL(String(input), 'http://localhost:3000');
          const h = makeCookieHeaders(sessTag, 'cookie');
          if (url.pathname === '/api/auth/me') {
            return new Response(
              JSON.stringify({
                user: { id: userId, email: `${userId}@example.com`, role },
                csrf_token: 'csrf-g33',
                session_tag: sessTag,
                space: { space_id: 'sp_p3_rev', name: 'Rev Space', role },
                spaces: [{ space_id: 'sp_p3_rev', name: 'Rev Space', role }],
              }),
              { status: 200, headers: h },
            );
          }
          if (url.pathname === '/api/settings') {
            return new Response(
              JSON.stringify({
                preferences: {
                  locale: 'en-US',
                  theme_mode: 'dark',
                  voice_mode: 'standard',
                  voice_language: 'en-US',
                  quick_replies: [],
                },
                worker_runtime_defaults: {
                  max_concurrent_jobs: 2,
                  job_poll_interval_seconds: 5,
                  heartbeat_interval_seconds: 30,
                },
                features: {
                  work_graph_v2_api_enabled: false,
                  readonly_local_cache_disabled: false,
                },
                options: {
                  locales: [],
                  theme_modes: [],
                  voice_modes: [],
                  voice_languages: [],
                  cache_continuity_token: contToken,
                },
                limits: {
                  max_session_attachments: 4,
                  max_session_attachment_bytes: 1024,
                  max_voice_audio_bytes: 1024,
                },
              }),
              { status: 200, headers: h },
            );
          }
          if (url.pathname.endsWith('/timeline')) {
            rawTimelineEndpointCalls += 1;
            return new Response(JSON.stringify({ items: [] }), { status: 200, headers: h });
          }
          if (url.pathname === '/api/sync/inbox') {
            const isArc = url.searchParams.get('archived') === 'true';
            return new Response(
              JSON.stringify({
                archived: isArc,
                cursor: isArc
                  ? '2026-12-07T01:00:00.000000Z|ses_beta_arc_01'
                  : '2026-12-07T03:00:32.000000Z|ses_beta_act_01',
                has_more: false,
                items: isArc ? postArchived : postActive,
                removed_session_ids: [],
                authorized_session_ids: postAuthorizedIds,
                authorized_session_ids_omitted: false,
                acl_token: aclChanged,
                stream_cursor: '',
              }),
              { status: 200, headers: h },
            );
          }
          if (url.pathname.startsWith('/api/sync/session/')) {
            const sid = decodeURIComponent(url.pathname.slice('/api/sync/session/'.length));
            return new Response(
              JSON.stringify({
                session: makeSessionFixture(sid, { space_id: 'sp_p3_rev' }),
                items: [],
                jobs: [],
                next_after_seq: 5,
                next_after_cursor: '2026-12-07T01:00:05.000000Z|5',
                has_more: false,
                timeline_digest: td2ById[sid],
              }),
              { status: 200, headers: h },
            );
          }
          return new Response(JSON.stringify({ items: [] }), { status: 200, headers: h });
        }),
      );

      let mounted!: ReturnType<typeof render>;
      await act(async () => {
        mounted = render(<App />);
      });
      await waitFor(() =>
        expect(screen.getByText('SENTINEL_TL_ses_beta_act_01_SEQ_5')).toBeInTheDocument(),
      );

      const m = getReadonlyCacheMetrics();
      const expectedSurvivors = role === 'viewer' ? 10 : 15;
      expect(m.preRefillSurvivorHits).toBe(expectedSurvivors);
      expect(m.freshContentWrites).toBe(0);
      expect(m.timelineBackfillRequests).toBe(0);
      expect(rawTimelineEndpointCalls).toBe(0);

      // Reopen scope from IDB with network offline to verify physical absence of revoked/deleted timelines & survival of exact 10 vs 15!
      const offlineReopen = await hydrateCandidateSnapshotFromScope({
        normalizedOrigin: origin,
        userId,
        spaceId: 'sp_p3_rev',
      });
      const survivingTlIds = Object.keys(offlineReopen.candidate!.timelinesBySessionId).sort();
      expect(survivingTlIds).toHaveLength(expectedSurvivors);
      expect(survivingTlIds).not.toContain('ses_beta_p01');
      expect(survivingTlIds).not.toContain('ses_beta_c01');
      expect(survivingTlIds).not.toContain('ses_beta_c02');
      if (role === 'viewer') {
        expect(survivingTlIds).not.toContain('ses_alpha_act_01');
        expect(survivingTlIds).not.toContain('ses_alpha_arc_01');
      } else {
        expect(survivingTlIds).toContain('ses_alpha_act_01');
        expect(survivingTlIds).toContain('ses_alpha_arc_01');
      }
      mounted.unmount();
    };

    await runG33IdentityAudit('viewer');
    await runG33IdentityAudit('owner');
  });
});
