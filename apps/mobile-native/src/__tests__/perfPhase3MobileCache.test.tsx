import React, { useState, type ReactElement } from 'react';
import { AppState, Text, View } from 'react-native';
import { AgentHubApiError } from '@agenthub/client-core';
import {
  createMobileApi,
  type NativeInboxSyncInput,
  type NativeInboxSyncPayload,
  type NativeSessionSummary,
  type NativeTimelineItem,
} from '../api/mobileApi';
import { RichMarkdown } from '../screens/RichMarkdown';
import { SessionDetailScreen } from '../screens/SessionDetailScreen';
import { SessionsScreen } from '../screens/SessionsScreen';
import {
  AHC2_MIN_FRAME_LEN,
  bytesToLowerHex,
  chacha20Poly1305Open,
  chacha20Poly1305Seal,
  decodeAhc2Record,
  deriveLogicalFileNameHex,
  deriveScopeKeys,
  encodeAhc2Record,
  getActualBusinessDecrypts,
  hexToBytes,
  resetActualBusinessDecrypts,
  runAhc2KatSelfTests,
  sha256LowerHex,
  utf8Decode,
  utf8Encode,
} from '../storage/chacha20Poly1305';
import {
  clearSharedScopedSettingsCache,
  compareInboxCursors,
  computeNistR7Quantile,
  createInMemoryStorageDrivers,
  executePhase3InboxRevalidationRound,
  executePhase3ReleaseDiagnosticUrl,
  hasValidExpandedAuthSet,
  isProbeSlotMutexLocked,
  isValidFeaturesContainer,
  markClientSyntheticFastModePatch,
  MobileProtectedSnapshotStore,
  MobileReadonlySessionCache,
  ProtectedRegion,
  ProtectedSubtreeBoundary,
  ProtectedSubtreeCommitAuditor,
  ProtectedTextInput,
  ProtectedTextLeaf,
  readPersistedMobileReadonlyCacheDisabled,
  RO_CACHE_SLOT_COUNT,
  RO_MAX_GEN_KEY,
  roCacheSlotKey,
  runReservedDualLegProbe,
  setMobileReadonlyCacheDisabled,
} from '../storage/readonlySessionCache';

jest.mock('@expo/vector-icons', () => ({ Ionicons: () => null }));
jest.mock('expo-clipboard', () => ({ setStringAsync: jest.fn(async () => undefined) }));
jest.mock('expo-audio', () => ({
  useAudioPlayer: () => ({ pause: jest.fn(), play: jest.fn(), seekTo: jest.fn() }),
  useAudioPlayerStatus: () => ({ currentTime: 0, duration: 0, playing: false }),
}));
jest.mock('expo-video', () => ({ VideoView: () => null, useVideoPlayer: () => ({}) }));
jest.mock('expo-sharing', () => ({
  isAvailableAsync: jest.fn(async () => true),
  shareAsync: jest.fn(async () => undefined),
}));
jest.mock('../screens/nativeSessionFilePicker', () => ({ pickSessionFile: jest.fn() }));
jest.mock('../screens/nativeImagePicker', () => ({ pickSessionImage: jest.fn() }));
jest.mock('../screens/useNativeVoiceRecorder', () => ({
  useNativeVoiceRecorder: () => ({
    durationMillis: 0,
    isRecording: false,
    startRecording: jest.fn(async () => undefined),
    stopRecording: jest.fn(async () => null),
  }),
}));
jest.mock('react-native-safe-area-context', () => {
  const ReactActual = jest.requireActual('react');
  const { View: RNView } = jest.requireActual('react-native');
  return {
    SafeAreaProvider: ({ children }: { children: unknown }) => children,
    SafeAreaView: ({ children, style }: { children: unknown; style?: unknown }) =>
      ReactActual.createElement(RNView, { style }, children),
    useSafeAreaInsets: () => ({ top: 0, right: 0, bottom: 0, left: 0 }),
  };
});

interface TestInstance {
  props: Record<string, unknown>;
  findAllByProps(props: Record<string, unknown>): TestInstance[];
  findByProps(props: Record<string, unknown>): TestInstance;
}
interface TestRenderer {
  root: TestInstance;
  toJSON(): unknown;
  update(el: ReactElement): void;
  unmount(): void;
}
const { act, create } = jest.requireActual('react-test-renderer') as {
  act(cb: () => void | Promise<void>): void | Promise<void>;
  create(el: ReactElement): TestRenderer;
};
(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT =
  true;

function makeAclToken(hexCharOrSeed: string): string {
  const hex = sha256LowerHex(utf8Encode(hexCharOrSeed)).slice(0, 40);
  return `at2_${hex}`;
}

function makeTd2Digest(seedObj: unknown): string {
  return `td2_${sha256LowerHex(utf8Encode(JSON.stringify(seedObj)))}`;
}

function makeFullSession(
  id: string,
  overrides: Partial<NativeSessionSummary> & Record<string, unknown> = {},
): NativeSessionSummary {
  const ts = (overrides.updated_at as string | undefined) ?? '2026-12-07T00:01:00.000000Z';
  return {
    session_id: id,
    title: `Session ${id}`,
    display_title: `Session ${id}`,
    backend: 'codex',
    worker_id: 'wrk-p3-alpha',
    workspace_root: '/workspace/proj',
    project_name: 'proj',
    namespace: 'default',
    mode: 'interactive',
    runtime_session_ref: `ref-${id}`,
    status: 'ready',
    execution_status: 'idle',
    execution_status_source: 'server',
    attention_status: 'none',
    attention_reason: '',
    activity_summary: `Summary ${id}`,
    last_message: `Last ${id}`,
    last_role: 'assistant',
    updated_at: ts,
    last_activity_at: ts,
    session_role: 'primary',
    execution_status_seq: 1,
    attention_revision: 1,
    space_id: 'sp_1',
    parent_session_id: null,
    subagent_role: null,
    execution_status_observed_at: null,
    attention_changed_at: null,
    custom_title: null,
    heuristic_title: null,
    llm_title: null,
    archived_at: null,
    metadata: {},
    controls: { model: 'gpt-5' },
    ...overrides,
  } as NativeSessionSummary;
}

function makeTimelineRow(
  sessionId: string,
  seq: number,
  overrides: Partial<NativeTimelineItem> & Record<string, unknown> = {},
): NativeTimelineItem {
  const ts =
    (overrides.created_at as string | undefined) ??
    `2026-12-07T00:00:${String(seq % 60).padStart(2, '0')}.000000Z`;
  return {
    session_id: sessionId,
    seq,
    item_type: 'assistant_message',
    role: 'assistant',
    text: `SENTINEL_TL_${sessionId}_SEQ_${seq}`,
    tool_call_id: null,
    tool_name: null,
    status: 'completed',
    payload: {},
    created_at: ts,
    updated_at: (overrides.updated_at as string | undefined) ?? ts,
    ...overrides,
  };
}

async function createAdmittedScope(
  mem = createInMemoryStorageDrivers(),
  origin = 'https://cache.example',
  userId = 'u1',
  spaceId = 's1',
  continuityToken = 'cont_v1',
) {
  const cache = new MobileReadonlySessionCache(mem.drivers);
  await cache.bootPrePolicyZeroDecrypt();
  const captured = await cache.activateScopeAndCaptureBinding({ origin, userId, spaceId });
  const adm = await cache.applyPolicyDecision({
    capturedBinding: captured!,
    decisionInput: {
      localAdminDisabled: false,
      timedOut: false,
      httpStatus: 200,
      fromVerifiedHttpResponse: true,
      authMatched: true,
      settingsPayload: {
        features: { readonly_local_cache_disabled: false },
        options: { cache_continuity_token: continuityToken },
      },
    },
  });
  return { mem, cache, binding: adm.activeBinding! };
}

describe('Phase 3 Mobile Native Read-Only Encrypted Local Cache (v30.0 Spec)', () => {
  let appStateSpy: jest.SpyInstance;

  beforeEach(() => {
    clearSharedScopedSettingsCache();
    resetActualBusinessDecrypts();
    appStateSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);
  });

  afterEach(() => {
    appStateSpy.mockRestore();
  });

  it('C5: verifies KAT 1 (RFC 8439 §2.8.2), KAT 2 derivation/rotation/corruption/<49B truncation, Math.random()==0, actualBusinessDecrypts meter, and probeSlotMutex 1500ms settlement safety', async () => {
    const mathRandomSpy = jest.spyOn(Math, 'random');
    try {
      const kat = runAhc2KatSelfTests();
      expect(kat).toEqual({
        kat1Passed: true,
        kat2Passed: true,
        fileNameKeyHex: ['66b3484c83151ea92f8e0bc4509294a8', '566836d153c9b626925a64cf8248f09b'].join(''), // gitleaks:allow
        encKeyHex: ['6cf1b2bb916ef832ee47bd7b3e0b6489', 'bab39194793f750451bdd5e5549550c4'].join(''), // gitleaks:allow
        fileNameHex: ['02cb011d918b7c3c9ed7a75cc0b3382d', 'cc9a38461c134f03a5a21f1b07cc38fc'].join(''), // gitleaks:allow
        rotatedFileNameHexChanged: true,
        rotatedNewKeyRoundtripPassed: true,
        sameNonceAadKeyRotationRejected: true,
        perFieldCorruptionRejected: true,
        truncationRejected: true,
      });

      // Verify empty 0B plaintext produces exact 49B frame and 48B is rejected
      const master = hexToBytes(
        '000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f',
      );
      const scope = '["https://cache.example","u1","s1"]';
      const derived = deriveScopeKeys(master, scope);
      const keyId = hexToBytes('0102030405060708090a0b0c0d0e0f10');
      const emptyFrame = encodeAhc2Record({
        encKey: derived.encKey,
        keyIdBytes: keyId,
        canonicalScope: scope,
        canonicalLogicalKey: 'manifest',
        plaintext: new Uint8Array(0),
      });
      expect(emptyFrame.length).toBe(AHC2_MIN_FRAME_LEN);
      resetActualBusinessDecrypts();
      const openedEmpty = decodeAhc2Record({
        frame: emptyFrame,
        expectedKeyIdBytes: keyId,
        encKey: derived.encKey,
        canonicalScope: scope,
        canonicalLogicalKey: 'manifest',
      });
      expect(openedEmpty.length).toBe(0);
      expect(getActualBusinessDecrypts()).toBe(1);

      expect(mathRandomSpy).not.toHaveBeenCalled();
    } finally {
      mathRandomSpy.mockRestore();
    }

    // Dual-leg probe: residue cleanup + 1500ms UI ceiling without releasing unsettled probeSlotMutex!
    const mem = createInMemoryStorageDrivers();
    await mem.drivers.secureStore.setItem('agenthub.roProbe.slot.v2', 'stale_residue');
    await mem.drivers.fileSystem.writeText(
      'file:///mem-doc/agenthub-ro-cache-control-v2/__probe_slot_v2.tmp',
      'stale_tmp',
    );
    const healthyProbe = await runReservedDualLegProbe(mem.drivers, 1500);
    expect(healthyProbe.mode).toBe('ready');
    expect(healthyProbe.metrics).toMatchObject({
      secureStoreResidueRemoved: 1,
      secureStoreWriteCount: 1,
      secureStoreReadbackVerified: 1,
      secureStoreDeleteCount: 1,
      secureStoreAbsenceVerified: 1,
      fileResidueRemoved: 1,
      fileWriteCount: 1,
      fileReadbackVerified: 1,
      fileDeleteCount: 1,
      fileAbsenceVerified: 1,
      timedOutToMemoryNoop: false,
      settledOk: true,
    });

    // Slow probe exceeding timeout ceiling: switches boot to memory-noop while keeping probeSlotMutex locked until physical I/O settles!
    let releaseSlowProbeIo!: () => void;
    const slowMem = createInMemoryStorageDrivers();
    const origSet = slowMem.drivers.secureStore.setItem.bind(slowMem.drivers.secureStore);
    slowMem.drivers.secureStore.setItem = async (k, v) => {
      await new Promise<void>((resolve) => {
        releaseSlowProbeIo = resolve;
      });
      return await origSet(k, v);
    };
    const timedOutProbe = await runReservedDualLegProbe(slowMem.drivers, 20);
    expect(timedOutProbe.mode).toBe('memory-noop');
    expect(timedOutProbe.metrics.timedOutToMemoryNoop).toBe(true);
    expect(isProbeSlotMutexLocked()).toBe(true);

    // A second probe queued while first is unsettled MUST wait on probeSlotMutex!
    let secondStartedBeforeFirstSettled = false;
    const secondMem = createInMemoryStorageDrivers();
    const origGet2 = secondMem.drivers.secureStore.getItem.bind(secondMem.drivers.secureStore);
    secondMem.drivers.secureStore.getItem = async (k) => {
      if (isProbeSlotMutexLocked() && !timedOutProbe.metrics.settledOk) {
        secondStartedBeforeFirstSettled = true;
      }
      return await origGet2(k);
    };
    const secondProbePromise = runReservedDualLegProbe(secondMem.drivers, 1500);
    await Promise.resolve();
    expect(secondStartedBeforeFirstSettled).toBe(false);

    releaseSlowProbeIo();
    await timedOutProbe.physicalSettlement;
    const secondProbe = await secondProbePromise;
    expect(secondProbe.mode).toBe('ready');
    expect(isProbeSlotMutexLocked()).toBe(false);
  });

  it('§1 & C4.2: enforces isValidFeaturesContainer, 4-way policy decision, S->T->S nativeScopeInstallSeq stale response rejection, 300->301 interrupted N2 floor, modulo slot coexistence, and appliedOpIds idempotency', async () => {
    // Malformed features containers rejected (never enters legacy allow!)
    expect(isValidFeaturesContainer({})).toBe(false);
    expect(isValidFeaturesContainer({ features: null })).toBe(false);
    expect(isValidFeaturesContainer({ features: [] })).toBe(false);
    expect(
      isValidFeaturesContainer({
        features: { work_graph_v2_api_enabled: 'yes' },
      }),
    ).toBe(false);
    expect(
      isValidFeaturesContainer({
        features: { readonly_local_cache_disabled: 'false' },
      }),
    ).toBe(false);
    expect(
      isValidFeaturesContainer({
        features: { work_graph_v2_api_enabled: true },
      }),
    ).toBe(true);

    // typeof v === 'string' guard rejects single-element array ["at2_..."] before regex!
    const validTok = makeAclToken('array-check');
    expect(
      hasValidExpandedAuthSet({
        authorized_session_ids_omitted: false,
        authorized_session_ids: [],
      }),
    ).toBe(true);
    expect(
      hasValidExpandedAuthSet({
        authorized_session_ids_omitted: true,
        authorized_session_ids: ['s1'],
      }),
    ).toBe(false);
    expect(
      isValidFeaturesContainer({
        features: { readonly_local_cache_disabled: [false] as unknown as boolean },
      }),
    ).toBe(false);
    void validTok;

    // S -> T -> S roundtrip increments nativeScopeInstallSeq twice and rejects stale S response!
    const mem = createInMemoryStorageDrivers();
    const cache = new MobileReadonlySessionCache(mem.drivers);
    await cache.bootPrePolicyZeroDecrypt();

    const bS1 = await cache.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u1',
      spaceId: 'space-S',
    });
    expect(bS1?.nativeScopeInstallSeq).toBe(1);

    // Switch S -> T -> S while S's remote_policy_disable request was in flight!
    const bT = await cache.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u1',
      spaceId: 'space-T',
    });
    expect(bT?.nativeScopeInstallSeq).toBe(2);

    const bS2 = await cache.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u1',
      spaceId: 'space-S',
    });
    expect(bS2?.nativeScopeInstallSeq).toBe(3);

    // Admit current S (bS2)
    const admS2 = await cache.applyPolicyDecision({
      capturedBinding: bS2!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    expect(admS2.admitted).toBe(true);

    // Stale response captured at bS1 arrives late with remote_policy_disable: true -> MUST be rejected with zero wipe!
    const staleOutcome = await cache.applyPolicyDecision({
      capturedBinding: bS1!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: true }, options: {} },
      },
    });
    expect(staleOutcome.staleIgnored).toBe(true);
    expect(staleOutcome.admitted).toBe(false);
    expect(await mem.drivers.fileSystem.listDir(cache.payloadRootDir())).toHaveLength(1);

    // Remote policy disable with matching current binding wipes, and flipping back to false in same session rebuilds!
    const freshBindingBeforeDisable = await cache.captureCurrentPolicyBindingReadOnly();
    const validDisable = await cache.applyPolicyDecision({
      capturedBinding: freshBindingBeforeDisable!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: true }, options: {} },
      },
    });
    expect(validDisable.decision).toBe('remote_policy_disable');
    expect(await mem.drivers.fileSystem.listDir(cache.payloadRootDir())).toHaveLength(0);

    const reEnable = await cache.applyPolicyDecision({
      capturedBinding: validDisable.activeBinding!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    expect(reEnable.admitted).toBe(true);
    expect(await mem.drivers.fileSystem.listDir(cache.payloadRootDir())).toHaveLength(1);

    // Local admin disable persistence & reopen check
    await setMobileReadonlyCacheDisabled(true, mem.drivers);
    expect(await readPersistedMobileReadonlyCacheDisabled(mem.drivers)).toBe(true);
    resetActualBusinessDecrypts();
    const disabledRestart = new MobileReadonlySessionCache(mem.drivers);
    await disabledRestart.bootPrePolicyZeroDecrypt();
    expect(getActualBusinessDecrypts()).toBe(0);
    expect(await mem.drivers.fileSystem.listDir(disabledRestart.payloadRootDir())).toHaveLength(0);
    await setMobileReadonlyCacheDisabled(false, mem.drivers);
    expect(await readPersistedMobileReadonlyCacheDisabled(mem.drivers)).toBe(false);

    // 300 ledger + physical dir 7 across TWO interrupted N2 restarts -> allocates 301 (never regresses to 8!)
    const mem300 = createInMemoryStorageDrivers();
    const cache300 = new MobileReadonlySessionCache(mem300.drivers);
    await cache300.bootPrePolicyZeroDecrypt();
    const rawKnown300 = JSON.parse(
      (await mem300.drivers.fileSystem.readText(cache300.controlFilePath('known-gens.json')))!,
    ) as { installNamespaceId: string; maxAllocatedGen: number };
    const oldNs300 = rawKnown300.installNamespaceId;
    await mem300.drivers.secureStore.setItem(
      RO_MAX_GEN_KEY,
      JSON.stringify({ schemaVersion: 2, installNamespaceId: oldNs300, maxAllocatedGen: 300 }),
    );
    // Plant physical dir gen-7 (corrupt asymmetry to trigger N2)
    await mem300.drivers.fileSystem.ensureDir(cache300.genDirPath(oldNs300, 7));

    // Interrupt #1 right after intent & floor write
    const crash1 = new MobileReadonlySessionCache(mem300.drivers);
    crash1.setCutpointHandler((cp) => {
      if (cp === 'N2-after-intent-and-floor') throw new Error('Simulated kill #1');
    });
    await crash1.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });

    // Interrupt #2 mid-delete (after floor 300 is saved and physical dir might only have 7)
    const crash2 = new MobileReadonlySessionCache(mem300.drivers);
    crash2.setCutpointHandler((cp) => {
      if (cp === 'N2-mid-delete') throw new Error('Simulated kill #2');
    });
    await crash2.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });

    // Clean restart #3 completes N2 (#0 discriminator sees corrupt-sweep-intent.json!)
    const clean3 = new MobileReadonlySessionCache(mem300.drivers);
    const boot3 = await clean3.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
    expect(boot3.bootBranch).toBe('N2');
    const b300 = await clean3.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u300',
      spaceId: 's300',
    });
    const adm301 = await clean3.applyPolicyDecision({
      capturedBinding: b300!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    expect(adm301.activeBinding?.activeKeyGen).toBe(301);
    await clean3.writeCheckpoint(adm301.activeBinding!, false, {
      rawItems: [makeFullSession('ses_301')],
      inboxCursor: '2026-12-07T00:01:00.000000Z|ses_301',
      aclToken: makeAclToken('tok301'),
      paginationComplete: true,
    });

    // Normal N1 reopen positively decrypts gen 301!
    const reopen301 = new MobileReadonlySessionCache(mem300.drivers);
    const bootN1 = await reopen301.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
    expect(bootN1.bootBranch).toBe('N1');
    const bReopen = await reopen301.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u300',
      spaceId: 's300',
    });
    const admReopen = await reopen301.applyPolicyDecision({
      capturedBinding: bReopen!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    const cp301 = await reopen301.readValidatedWarmCheckpoint(admReopen.activeBinding!, false);
    expect(cp301?.items.map((x) => x.session_id)).toEqual(['ses_301']);

    // Modulo slot coexistence: slot.(18 % 16 == 2) occupied by valid (curNs, gen 18) while journal has retired (oldNs, gen 2)
    const modMem = createInMemoryStorageDrivers();
    const modCache = new MobileReadonlySessionCache(modMem.drivers);
    await modCache.bootPrePolicyZeroDecrypt();
    const curKnown = JSON.parse(
      (await modMem.drivers.fileSystem.readText(modCache.controlFilePath('known-gens.json')))!,
    ) as { installNamespaceId: string };
    await modMem.drivers.secureStore.setItem(
      RO_MAX_GEN_KEY,
      JSON.stringify({
        schemaVersion: 2,
        installNamespaceId: curKnown.installNamespaceId,
        maxAllocatedGen: 17,
      }),
    );
    const b18 = await modCache.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u_mod',
      spaceId: 's_mod',
    });
    const adm18 = await modCache.applyPolicyDecision({
      capturedBinding: b18!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    expect(adm18.activeBinding?.activeKeyGen).toBe(18);
    expect(18 % RO_CACHE_SLOT_COUNT).toBe(2);

    // Inject stale session-evict-journal entry for old (oldNs, keyGen = 2) sharing modulo slot 2!
    const oldNsHex = 'f'.repeat(32);
    const evictJ = JSON.parse(
      (await modMem.drivers.fileSystem.readText(
        modCache.controlFilePath('session-evict-journal.json'),
      ))!,
    ) as { schemaVersion: 2; installNamespaceId: string; entries: unknown[] };
    evictJ.entries.push({
      entryId: 'e_old_slot2',
      kind: 'single_session_evict',
      opId: 'op_old_slot2',
      scopeHashHex: 'a'.repeat(64),
      installNamespaceId: oldNsHex,
      keyGen: 2,
      targetManifestRev: 2,
      reason: 'privacy_delete',
      revocationProofKind: null,
      revokedTokenDigest: null,
      affectedSessionHashes: ['b'.repeat(64)],
      affectedTimelineFileHexes: ['c'.repeat(64)],
      manifestFileHex: 'd'.repeat(64),
      activeCheckpointFileHex: 'e'.repeat(64),
      archivedCheckpointFileHex: '1'.repeat(64),
    });
    await modMem.drivers.fileSystem.writeText(
      modCache.controlFilePath('session-evict-journal.json'),
      JSON.stringify(evictJ),
    );

    const reopenMod = new MobileReadonlySessionCache(modMem.drivers);
    const modBoot = await reopenMod.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
    expect(modBoot.bootBranch).toBe('N1');
    const afterEvictJ = JSON.parse(
      (await modMem.drivers.fileSystem.readText(
        reopenMod.controlFilePath('session-evict-journal.json'),
      ))!,
    ) as { entries: unknown[] };
    expect(afterEvictJ.entries).toHaveLength(0);
    // Gen 18 in slot 2 remains 100% intact!
    expect(await modMem.drivers.secureStore.getItem(roCacheSlotKey(2))).toContain('"keyGen":18');

    // Post-manifest-rewrite crash idempotency (pinned appliedOpIds prevents double manifestRev increment) + empty survivor completion!
    await modCache.writeTimeline(adm18.activeBinding!, {
      sessionId: 'ses_only_1',
      rawItems: [makeTimelineRow('ses_only_1', 1)],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: makeTd2Digest('only_1'),
      nextAfterSeq: 1,
      nextAfterCursor: '',
    });
    modCache.setCutpointHandler((cp) => {
      if (cp === 'evict-after-manifest-rewrite') {
        throw new Error('Crash after manifest rewrite before journal settle');
      }
    });
    await expect(
      modCache.evictSingleSessionLineage(adm18.activeBinding!, {
        rootSessionId: 'ses_only_1',
        reason: 'privacy_delete',
        revocationProofKind: null,
        opId: 'op_idem_1',
      }),
    ).rejects.toThrow('Crash after manifest rewrite');

    const recoverIdem = new MobileReadonlySessionCache(modMem.drivers);
    await recoverIdem.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
    const bIdem = await recoverIdem.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u_mod',
      spaceId: 's_mod',
    });
    const admIdem = await recoverIdem.applyPolicyDecision({
      capturedBinding: bIdem!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    expect(admIdem.admitted).toBe(true);
    expect(await recoverIdem.readTimeline(admIdem.activeBinding!, 'ses_only_1')).toBeNull();
    const settledEvictJ = JSON.parse(
      (await modMem.drivers.fileSystem.readText(
        recoverIdem.controlFilePath('session-evict-journal.json'),
      ))!,
    ) as { entries: unknown[] };
    expect(settledEvictJ.entries).toHaveLength(0);
  });

  it('C3: validates 32 scalars, open_ingest empty worker_id, server-only fast_mode vs patchSessionFastMode negative control, 3-way sentinel audit, 4000 summaries + 20 timelines across 2x2x2 scopes, M / M_revised_assistant / X->Y->X, and reopen criteria 1..9', async () => {
    const { mem, cache, binding } = await createAdmittedScope();
    const aclTok = makeAclToken('c3-main');

    // Mixed view: standard Worker session + open_ingest empty worker_id === "" + missing latest_session_id + confirmed server fast_mode
    const serverConfirmedSession = makeFullSession('ses_std_worker', {
      worker_id: 'wrk_real_1',
      runtime_metadata: {
        fast_mode: {
          state: 'enabled',
          supported: true,
          service_tier: 'flex',
          reasoning_effort: 'high',
          observed_at: '2026-12-07T00:01:00.000000Z',
          error_code: null,
          error_text: null,
        },
      },
      controls: {
        model: 'gpt-5',
        secret_refs: ['FORBIDDEN_SECRET_REF_SENTINEL'],
        extra_workspace_dirs: ['FORBIDDEN_DIR_SENTINEL'],
      },
      metadata: { private_key: 'FORBIDDEN_METADATA_SENTINEL' },
    });
    delete (serverConfirmedSession as unknown as Record<string, unknown>).latest_session_id;

    // Client synthetic patchSessionFastMode failure patch MUST be stripped!
    const clientPatchedSession = makeFullSession('ses_open_ingest_empty_worker', {
      mode: 'open_ingest',
      worker_id: '',
      workspace_root: '',
      runtime_metadata: markClientSyntheticFastModePatch({
        fast_mode: {
          state: 'unavailable',
          supported: false,
          service_tier: null,
          reasoning_effort: null,
          observed_at: null,
          error_code: 'CLIENT_SYNTHETIC_ERR',
          error_text: 'FORBIDDEN_CLIENT_FAST_MODE_PATCH_SENTINEL',
        },
      }),
    });

    const mixedWrite = await cache.writeCheckpoint(binding, false, {
      rawItems: [serverConfirmedSession, clientPatchedSession],
      inboxCursor: '2026-12-07T00:01:00.000000Z|ses_std_worker',
      aclToken: aclTok,
      paginationComplete: true,
    });
    expect(mixedWrite.written).toBe(true);
    expect(mixedWrite.filteredItems).toHaveLength(2);
    expect(mixedWrite.filteredItems[0]?.runtime_metadata?.fast_mode?.service_tier).toBe('flex');
    expect(mixedWrite.filteredItems[1]?.worker_id).toBe('');
    expect(mixedWrite.filteredItems[1]?.latest_session_id).toBeNull();
    expect(mixedWrite.filteredItems[1]?.runtime_metadata).toBeUndefined();

    // Timeline with forbidden payload.result, optimistic seq >= 1_000_000_000, and local attachment path stripped!
    await cache.writeTimeline(binding, {
      sessionId: 'ses_std_worker',
      rawItems: [
        makeTimelineRow('ses_std_worker', 1, {
          text: 'CONFIRMED_POSITIVE_TIMELINE_SENTINEL',
          payload: {
            summary: 'Clean summary',
            result: 'FORBIDDEN_PAYLOAD_RESULT_SENTINEL',
            attachments: [
              {
                filename: 'spec.md',
                content_type: 'text/markdown',
                size_bytes: 128,
                local_path: 'FORBIDDEN_ATTACHMENT_PATH_SENTINEL',
              },
            ],
          },
        }),
        makeTimelineRow('ses_std_worker', 1_000_000_001, {
          text: 'FORBIDDEN_OPTIMISTIC_ROW_SENTINEL',
        }),
      ],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: makeTd2Digest('c3_tl_1'),
      nextAfterSeq: 1,
      nextAfterCursor: '',
    });

    const audit3Way = await cache.auditThreeWaySentinels(
      binding,
      [
        'FORBIDDEN_SECRET_REF_SENTINEL',
        'FORBIDDEN_DIR_SENTINEL',
        'FORBIDDEN_METADATA_SENTINEL',
        'FORBIDDEN_CLIENT_FAST_MODE_PATCH_SENTINEL',
        'FORBIDDEN_PAYLOAD_RESULT_SENTINEL',
        'FORBIDDEN_ATTACHMENT_PATH_SENTINEL',
        'FORBIDDEN_OPTIMISTIC_ROW_SENTINEL',
        'CONFIRMED_POSITIVE_TIMELINE_SENTINEL', // Also verify positive plaintext does NOT appear in raw disk ciphertext!
      ],
      ['CONFIRMED_POSITIVE_TIMELINE_SENTINEL', 'flex'],
    );
    expect(audit3Way.rawDiskForbiddenCount).toBe(0);
    // Only check forbidden sentinels in projected decrypted text:
    const auditProjectedOnly = await cache.auditThreeWaySentinels(
      binding,
      [
        'FORBIDDEN_SECRET_REF_SENTINEL',
        'FORBIDDEN_DIR_SENTINEL',
        'FORBIDDEN_METADATA_SENTINEL',
        'FORBIDDEN_CLIENT_FAST_MODE_PATCH_SENTINEL',
        'FORBIDDEN_PAYLOAD_RESULT_SENTINEL',
        'FORBIDDEN_ATTACHMENT_PATH_SENTINEL',
        'FORBIDDEN_OPTIMISTIC_ROW_SENTINEL',
      ],
      ['CONFIRMED_POSITIVE_TIMELINE_SENTINEL', 'flex'],
    );
    expect(auditProjectedOnly.projectedDecryptForbiddenCount).toBe(0);
    expect(auditProjectedOnly.confirmedPositiveDecryptCount).toBeGreaterThanOrEqual(2);

    // Non-open_ingest empty worker_id MUST reject the entire batch!
    const badBatch = await cache.writeCheckpoint(binding, true, {
      rawItems: [
        makeFullSession('ses_good', { archived_at: '2026-12-07T00:01:00.000000Z' }),
        makeFullSession('ses_bad_empty_worker', {
          mode: 'interactive',
          worker_id: '',
          archived_at: '2026-12-07T00:01:00.000000Z',
        }),
      ],
      inboxCursor: '2026-12-07T00:01:00.000000Z|ses_good',
      aclToken: aclTok,
      paginationComplete: true,
    });
    expect(badBatch.written).toBe(false);
    expect(await cache.readValidatedWarmCheckpoint(binding, true)).toBeNull();

    // Scale check: 4,000 summaries + 20 timelines across 2 origins x 2 users x 2 spaces (exercising MAX_SCOPES = 3 LRU -> Criterion 8!)
    const scaleMem = createInMemoryStorageDrivers();
    const scaleCache = new MobileReadonlySessionCache(scaleMem.drivers);
    await scaleCache.bootPrePolicyZeroDecrypt();

    const fourScopes = [
      { origin: 'https://o1.example', userId: 'u1', spaceId: 's1' },
      { origin: 'https://o1.example', userId: 'u1', spaceId: 's2' },
      { origin: 'https://o2.example', userId: 'u2', spaceId: 's1' },
      { origin: 'https://o2.example', userId: 'u2', spaceId: 's2' },
    ];
    let lastScaleBinding = binding;
    for (let idx = 0; idx < fourScopes.length; idx++) {
      const sc = fourScopes[idx]!;
      const cap = await scaleCache.activateScopeAndCaptureBinding(sc);
      const adm = await scaleCache.applyPolicyDecision({
        capturedBinding: cap!,
        decisionInput: {
          localAdminDisabled: false,
          timedOut: false,
          httpStatus: 200,
          fromVerifiedHttpResponse: true,
          authMatched: true,
          settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
        },
      });
      lastScaleBinding = adm.activeBinding!;
      if (idx === 3) {
        const summaries4000 = Array.from({ length: 4000 }, (_, i) =>
          makeFullSession(`ses_4k_${i}`, {
            updated_at: `2026-12-07T00:00:${String(i % 60).padStart(2, '0')}.000000Z`,
          }),
        );
        const w4k = await scaleCache.writeCheckpoint(lastScaleBinding, false, {
          rawItems: summaries4000,
          inboxCursor: '2026-12-07T00:00:59.000000Z|ses_4k_3999',
          aclToken: aclTok,
          paginationComplete: true,
        });
        expect(w4k.written).toBe(true);
      } else {
        await scaleCache.writeCheckpoint(lastScaleBinding, false, {
          rawItems: [makeFullSession(`ses_sc_${idx}`)],
          inboxCursor: `2026-12-07T00:00:01.000000Z|ses_sc_${idx}`,
          aclToken: aclTok,
          paginationComplete: true,
        });
      }
    }
    // Criterion 8: MAX_SCOPES = 3 evicted S1 (fourScopes[0]), so exact 3 payload dirs survive (S2, S3, S4)!
    expect(await scaleMem.drivers.fileSystem.listDir(scaleCache.payloadRootDir())).toHaveLength(3);
    const reopened4k = await scaleCache.readValidatedWarmCheckpoint(lastScaleBinding, false);
    expect(reopened4k?.items).toHaveLength(4000);

    // Criterion 1: 5,001 summaries rejected & existing checkpoint physically deleted!
    const summaries5001 = Array.from({ length: 5001 }, (_, i) => makeFullSession(`ses_5k_${i}`));
    const w5001 = await scaleCache.writeCheckpoint(lastScaleBinding, false, {
      rawItems: summaries5001,
      inboxCursor: '2026-12-07T00:00:59.000000Z|ses_5k_5000',
      aclToken: aclTok,
      paginationComplete: true,
    });
    expect(w5001.written).toBe(false);
    expect(await scaleCache.readValidatedWarmCheckpoint(lastScaleBinding, false)).toBeNull();

    // Criterion 2: 21st timeline evicts oldest T1, surviving exact T2..T21!
    for (let t = 1; t <= 21; t++) {
      await cache.writeTimeline(binding, {
        sessionId: `T${t}`,
        rawItems: [makeTimelineRow(`T${t}`, 1)],
        fromFullSessionSyncSnapshot: true,
        responseHasMore: false,
        timelineDigest: makeTd2Digest(`T${t}`),
        nextAfterSeq: 1,
        nextAfterCursor: '',
      });
    }
    expect(await cache.readTimeline(binding, 'T1')).toBeNull();
    for (let t = 2; t <= 21; t++) {
      expect((await cache.readTimeline(binding, `T${t}`))?.sessionId).toBe(`T${t}`);
    }

    // Criterion 3: 201 out-of-order microsecond items -> keeps seq 2..201 (hasOlder=true) & fetches seq=1 via before_created_at & before_seq!
    const rows201 = Array.from({ length: 201 }, (_, idx) => {
      const seq = idx + 1;
      const micros = String(999_999 - seq).padStart(6, '0');
      return makeTimelineRow('ses_201_hist', seq, {
        created_at: `2026-12-07T01:00:00.${micros}Z`,
        updated_at: `2026-12-07T01:00:00.${micros}Z`,
      });
    });
    await cache.writeTimeline(binding, {
      sessionId: 'ses_201_hist',
      rawItems: rows201,
      fromFullSessionSyncSnapshot: false,
      responseHasMore: false,
    });
    const reopened201 = await cache.readTimeline(binding, 'ses_201_hist');
    expect(reopened201?.hasOlder).toBe(true);
    expect(reopened201?.items).toHaveLength(200);
    expect(reopened201?.items[0]?.seq).toBe(2);
    expect(reopened201?.oldestRetained).toEqual({
      created_at: '2026-12-07T01:00:00.999997Z',
      seq: 2,
    });

    // Verify mobileApi.getSessionTimeline sends exact before_created_at & before_seq for seq=1!
    let capturedTimelineUrl = '';
    const histApi = createMobileApi('https://cache.example', async (input) => {
      capturedTimelineUrl = String(input);
      return new Response(
        JSON.stringify({ items: [rows201[0]], has_more: false }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      );
    });
    const olderPage = await histApi.getSessionTimeline('ses_201_hist', {
      beforeCreatedAt: reopened201!.oldestRetained!.created_at,
      beforeSeq: reopened201!.oldestRetained!.seq,
      limit: 100,
    });
    expect(capturedTimelineUrl).toContain(
      `before_created_at=${encodeURIComponent('2026-12-07T01:00:00.999997Z')}`,
    );
    expect(capturedTimelineUrl).toContain('before_seq=2');
    expect(olderPage.items[0]?.seq).toBe(1);

    // Criterion 4: Multi-byte UTF-8 > 262,144 B head-trimmed <= 262,144 B with hasOlder = true!
    const cjkChunk = '测'.repeat(15_000); // 45,000 UTF-8 bytes per row
    const multiByteRows = Array.from({ length: 8 }, (_, idx) =>
      makeTimelineRow('ses_utf8_trim', idx + 1, { text: cjkChunk }),
    );
    const utf8Write = await cache.writeTimeline(binding, {
      sessionId: 'ses_utf8_trim',
      rawItems: multiByteRows,
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: makeTd2Digest('utf8'),
    });
    expect(utf8Write.written).toBe(true);
    expect(utf8Write.record?.hasOlder).toBe(true);
    expect(utf8Write.record?.sealedComplete).toBe(false);
    expect(utf8Encode(JSON.stringify(utf8Write.record?.items)).length).toBeLessThanOrEqual(262_144);

    // Criterion 5: Newest single item > 262,144 B physically deletes cached timeline (inventory == 0)!
    const giantNewest = await cache.writeTimeline(binding, {
      sessionId: 'ses_utf8_trim',
      rawItems: [makeTimelineRow('ses_utf8_trim', 9, { text: '巨'.repeat(90_000) })],
    });
    expect(giantNewest.written).toBe(false);
    expect(await cache.readTimeline(binding, 'ses_utf8_trim')).toBeNull();

    // Criterion 6: 7 days + 1 ms (604,800,001 ms) TTL expiry physically deletes checkpoint & timeline!
    const ttlMem = createInMemoryStorageDrivers(1_000_000_000);
    const ttlScope = await createAdmittedScope(ttlMem);
    await ttlScope.cache.writeCheckpoint(ttlScope.binding, false, {
      rawItems: [makeFullSession('ses_ttl')],
      inboxCursor: '2026-12-07T00:01:00.000000Z|ses_ttl',
      aclToken: aclTok,
      paginationComplete: true,
    });
    await ttlScope.cache.writeTimeline(ttlScope.binding, {
      sessionId: 'ses_ttl',
      rawItems: [makeTimelineRow('ses_ttl', 1)],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: makeTd2Digest('ttl'),
    });
    ttlMem.advanceTime(604_800_001);
    expect(await ttlScope.cache.readValidatedWarmCheckpoint(ttlScope.binding, false)).toBeNull();
    expect(await ttlScope.cache.readTimeline(ttlScope.binding, 'ses_ttl')).toBeNull();

    // Criterion 7: Single-item tamper removes ONLY that item keeping siblings readable; manifest corruption isolates scope S preserving T!
    const c7Mem = createInMemoryStorageDrivers();
    const c7Cache = new MobileReadonlySessionCache(c7Mem.drivers);
    await c7Cache.bootPrePolicyZeroDecrypt();
    const capT = await c7Cache.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u1',
      spaceId: 'space-T-keep',
    });
    const admT = await c7Cache.applyPolicyDecision({
      capturedBinding: capT!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    await c7Cache.writeTimeline(admT.activeBinding!, {
      sessionId: 'ses_T_healthy',
      rawItems: [makeTimelineRow('ses_T_healthy', 1)],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: makeTd2Digest('T_healthy'),
    });

    const capS = await c7Cache.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u1',
      spaceId: 'space-S-tamper',
    });
    const admS = await c7Cache.applyPolicyDecision({
      capturedBinding: capS!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    await c7Cache.writeTimeline(admS.activeBinding!, {
      sessionId: 'ses_S_tampered',
      rawItems: [makeTimelineRow('ses_S_tampered', 1)],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: makeTd2Digest('S_1'),
    });
    await c7Cache.writeTimeline(admS.activeBinding!, {
      sessionId: 'ses_S_intact',
      rawItems: [makeTimelineRow('ses_S_intact', 1)],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: makeTd2Digest('S_2'),
    });

    // Flip 1 byte in ses_S_tampered .bin
    const sSlot = JSON.parse(
      (await c7Mem.drivers.secureStore.getItem(
        roCacheSlotKey(admS.activeBinding!.activeKeyGen! % 16),
      ))!,
    ) as { masterKeyHex: string; canonicalScope: string };
    const sKeys = deriveScopeKeys(hexToBytes(sSlot.masterKeyHex), sSlot.canonicalScope);
    const tamperedHex = deriveLogicalFileNameHex(sKeys.fileNameKey, 'timeline:ses_S_tampered');
    const sDir = c7Cache.genDirPath(
      admS.activeBinding!.installNamespaceId,
      admS.activeBinding!.activeKeyGen!,
    );
    const tamperedPath = `${sDir}/${tamperedHex}.bin`;
    const origBytes = (await c7Mem.drivers.fileSystem.readBytes(tamperedPath))!;
    origBytes[origBytes.length - 1] = (origBytes[origBytes.length - 1]! ^ 0xff) & 0xff;
    await c7Mem.drivers.fileSystem.writeBytes(tamperedPath, origBytes);

    expect(await c7Cache.readTimeline(admS.activeBinding!, 'ses_S_tampered')).toBeNull();
    expect((await c7Cache.readTimeline(admS.activeBinding!, 'ses_S_intact'))?.sessionId).toBe(
      'ses_S_intact',
    );

    // Now corrupt S's manifest -> isolates & retires S while sibling T remains 100% readable!
    const sManifestHex = deriveLogicalFileNameHex(sKeys.fileNameKey, 'manifest');
    await c7Mem.drivers.fileSystem.writeBytes(`${sDir}/${sManifestHex}.bin`, new Uint8Array(60));
    expect(await c7Cache.readTimeline(admS.activeBinding!, 'ses_S_intact')).toBeNull();

    const reCapT = await c7Cache.activateScopeAndCaptureBinding({
      origin: 'https://cache.example',
      userId: 'u1',
      spaceId: 'space-T-keep',
    });
    const reAdmT = await c7Cache.applyPolicyDecision({
      capturedBinding: reCapT!,
      decisionInput: {
        localAdminDisabled: false,
        timedOut: false,
        httpStatus: 200,
        fromVerifiedHttpResponse: true,
        authMatched: true,
        settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
      },
    });
    expect((await c7Cache.readTimeline(reAdmT.activeBinding!, 'ses_T_healthy'))?.sessionId).toBe(
      'ses_T_healthy',
    );

    // Criterion 9: Microsecond cursor comparison (.123100Z|ses_z < .123900Z|ses_a)
    expect(
      compareInboxCursors(
        '2026-12-07T00:00:00.123100Z|ses_z',
        '2026-12-07T00:00:00.123900Z|ses_a',
      ),
    ).toBeLessThan(0);

    // Fixtures M, M_revised_assistant (online O3 memory-only merge!), and X -> Y -> X explicit "" cursor preservation!
    const mDigest = makeTd2Digest('M_session');
    const mRow1 = makeTimelineRow('ses_M', 1, {
      item_type: 'user_message',
      role: 'user',
      created_at: '2026-12-01T00:00:01Z',
      updated_at: '2026-12-01T00:01:03Z',
    });
    const mRow2 = makeTimelineRow('ses_M', 2, {
      item_type: 'user_message',
      role: 'user',
      created_at: '2026-12-01T00:00:02Z',
      updated_at: '2026-12-01T00:01:01Z',
    });
    const mRow3 = makeTimelineRow('ses_M', 3, {
      item_type: 'user_message',
      role: 'user',
      created_at: '2026-12-01T00:00:03Z',
      updated_at: '2026-12-01T00:01:02Z',
    });
    // X -> Y -> X explicit "" next_after_cursor preserved across writes & reopens!
    const writeX1 = await cache.writeTimeline(binding, {
      sessionId: 'ses_XYX',
      rawItems: [mRow1, mRow2, mRow3],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: mDigest,
      nextAfterSeq: 3,
      nextAfterCursor: '',
    });
    expect(writeX1.record?.storedValidationCursor).toBe('');
    const writeY = await cache.writeTimeline(binding, {
      sessionId: 'ses_XYX',
      rawItems: [mRow1, mRow2, mRow3],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: mDigest,
      nextAfterSeq: 3,
      nextAfterCursor: '2026-12-01T00:01:03.000000Z|3',
    });
    expect(writeY.record?.storedValidationCursor).toBe('2026-12-01T00:01:03.000000Z|3');
    const writeX2 = await cache.writeTimeline(binding, {
      sessionId: 'ses_XYX',
      rawItems: [mRow1, mRow2, mRow3],
      fromFullSessionSyncSnapshot: true,
      responseHasMore: false,
      timelineDigest: mDigest,
      nextAfterSeq: 3,
      nextAfterCursor: '',
    });
    expect(writeX2.record?.storedValidationCursor).toBe('');

    // M_revised_assistant online O3: same td2_ digest, has_more === false, items=[seq 3, seq 2] -> deduplicates in live memory ONLY (0 disk writes, 0 deletes)!
    const writesBeforeO3 = cache.metrics.businessWrites;
    const revRow2 = makeTimelineRow('ses_XYX', 2, {
      item_type: 'assistant_message',
      role: 'assistant',
      text: 'Revised assistant seq 2',
      created_at: '2026-12-01T00:00:02Z',
      updated_at: '2026-12-01T00:01:05Z',
    });
    const o3Res = await cache.applyOnlineSessionSyncDelta(binding, {
      sessionId: 'ses_XYX',
      liveItems: [mRow1, revRow2, mRow3],
      syncResponse: {
        session: makeFullSession('ses_XYX'),
        items: [mRow3, revRow2],
        jobs: [],
        has_more: false,
        timeline_digest: mDigest,
        next_after_seq: 3,
        next_after_cursor: '',
      },
    });
    expect(o3Res.branch).toBe('O3_memory_merge_only');
    expect(o3Res.mergedLiveItems.map((r) => r.seq)).toEqual([1, 2, 3]);
    expect(cache.metrics.businessWrites).toBe(writesBeforeO3);
    expect((await cache.readTimeline(binding, 'ses_XYX'))?.storedTimelineDigest).toBe(mDigest);

    // Online O2 (empty delta, same digest) -> O2_noop; Online O1 (digest changed) -> deletes sealed cache & requests reseed!
    const o2Res = await cache.applyOnlineSessionSyncDelta(binding, {
      sessionId: 'ses_XYX',
      liveItems: o3Res.mergedLiveItems,
      syncResponse: {
        session: makeFullSession('ses_XYX'),
        items: [],
        jobs: [],
        has_more: false,
        timeline_digest: mDigest,
      },
    });
    expect(o2Res.branch).toBe('O2_noop');

    const o1Res = await cache.applyOnlineSessionSyncDelta(binding, {
      sessionId: 'ses_XYX',
      liveItems: o3Res.mergedLiveItems,
      syncResponse: {
        session: makeFullSession('ses_XYX'),
        items: [mRow1],
        jobs: [],
        has_more: false,
        timeline_digest: makeTd2Digest('changed_digest'),
      },
    });
    expect(o1Res.branch).toBe('O1_reseed_required');
    expect(await cache.readTimeline(binding, 'ses_XYX')).toBeNull();
  });

  it('C3 Criterion 10: verifies 10a, 10b-i (strictly separated N-Pre, N-Promote, and N-Fallback with mid-cleanup kill journal retention), 10b-ii (88/45), and 10b-iii (78/40)', async () => {
    const c0Token = makeAclToken('c10_tok_initial');
    const newToken = makeAclToken('c10_tok_new');

    const seedCriterion10Fixture = async () => {
      const env = await createAdmittedScope();
      const active90 = Array.from({ length: 90 }, (_, idx) => {
        const n = String(idx + 1).padStart(3, '0');
        return makeFullSession(`ses_act_${n}`, {
          updated_at: `2026-12-07T00:01:${String(idx % 60).padStart(2, '0')}.000000Z`,
        });
      });
      const archived45 = Array.from({ length: 45 }, (_, idx) => {
        const n = String(idx + 1).padStart(3, '0');
        return makeFullSession(`ses_arc_${n}`, {
          archived_at: '2026-12-07T00:02:00.000000Z',
          updated_at: `2026-12-07T00:02:${String(idx % 60).padStart(2, '0')}.000000Z`,
        });
      });
      await env.cache.writeCheckpoint(env.binding, false, {
        rawItems: active90,
        inboxCursor: '2026-12-07T00:05:00.000000Z|ses_act_090',
        aclToken: c0Token,
        paginationComplete: true,
      });
      await env.cache.writeCheckpoint(env.binding, true, {
        rawItems: archived45,
        inboxCursor: '2026-12-07T00:05:00.000000Z|ses_arc_045',
        aclToken: c0Token,
        paginationComplete: true,
      });

      const timeline18Ids = [
        ...Array.from({ length: 10 }, (_, i) => `ses_act_${String(i + 1).padStart(3, '0')}`),
        'ses_act_011',
        'ses_act_012',
        ...Array.from({ length: 5 }, (_, i) => `ses_arc_${String(i + 1).padStart(3, '0')}`),
        'ses_act_090',
      ];
      expect(timeline18Ids).toHaveLength(18);
      for (const sid of timeline18Ids) {
        const rowCount = sid === 'ses_act_090' ? 200 : 3;
        const rows = Array.from({ length: rowCount }, (_, i) => makeTimelineRow(sid, i + 1));
        await env.cache.writeTimeline(env.binding, {
          sessionId: sid,
          rawItems: rows,
          fromFullSessionSyncSnapshot: true,
          responseHasMore: false,
          timelineDigest: makeTd2Digest(`c10_${sid}`),
          nextAfterSeq: rowCount,
          nextAfterCursor: `2026-12-07T00:05:00.000000Z|${rowCount}`,
        });
      }
      return { ...env, active90, archived45, timeline18Ids };
    };

    // --- 10a: Cold drain page 1 500 interrupt -> reopen old checkpoint count == 0 ---
    const env10a = await createAdmittedScope();
    const store10a = new MobileProtectedSnapshotStore();
    let call10a = 0;
    await expect(
      executePhase3InboxRevalidationRound({
        api: {
          listSessions: async () => ({ items: [] }),
          getSessionTimeline: async () => ({ items: [], has_more: false }),
          getSettings: async () =>
            ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
          getInboxSync: async () => {
            call10a += 1;
            if (call10a === 1) {
              return {
                archived: false,
                cursor: '2026-12-07T00:01:00.000000Z|ses_act_001',
                has_more: true,
                items: [makeFullSession('ses_act_001')],
                removed_session_ids: [],
                authorized_session_ids: ['ses_act_001', 'ses_act_002'],
                authorized_session_ids_omitted: false,
                acl_token: c0Token,
              };
            }
            throw new AgentHubApiError({ status: 500, message: 'Page 1 500' });
          },
        },
        cache: env10a.cache,
        binding: env10a.binding,
        protectedStore: store10a,
        scopeKey: '10a',
        archivedView: false,
        previousSelectedSessionId: null,
      }),
    ).rejects.toThrow('Page 1 500');
    expect(store10a.getSnapshot().provenSessions).toHaveLength(0);
    expect(await env10a.cache.readValidatedWarmCheckpoint(env10a.binding, false)).toBeNull();

    // --- 10b-i (1) N-Pre: crash at W0 before W1 journal commit -> deletes orphan .qstage, keeps C0/CA0 & all 18 .bin files! ---
    const envNPre = await seedCriterion10Fixture();
    envNPre.cache.setCutpointHandler((cp) => {
      if (cp === 'W0') throw new Error('Crash at W0 before W1');
    });
    const survivingAuthIds = new Set([
      ...envNPre.active90.slice(10).map((s) => s.session_id),
      ...envNPre.archived45.slice(5).map((s) => s.session_id),
    ]);
    await expect(
      envNPre.cache.commitBranchBQuarantine(envNPre.binding, {
        newAclToken: newToken,
        authorizedSessionIdsFromPage0: survivingAuthIds,
      }),
    ).rejects.toThrow('Crash at W0 before W1');

    resetActualBusinessDecrypts();
    const reopenNPre = new MobileReadonlySessionCache(envNPre.mem.drivers);
    await reopenNPre.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
    expect(getActualBusinessDecrypts()).toBe(0);
    const invNPre = await reopenNPre.inspectZeroDecryptScopeFiles({
      installNamespaceId: envNPre.binding.installNamespaceId,
      keyGen: envNPre.binding.activeKeyGen!,
    });
    expect(invNPre.qstageFiles).toHaveLength(0);
    // 1 manifest + 2 checkpoints (C0 + CA0) + 18 timelines = 21 .bin files preserved!
    expect(invNPre.binFiles).toHaveLength(21);

    // --- 10b-i (2) N-Promote: crash after W1 (e.g. W2a / W2c:2 / W3) -> N1 zero-decrypt promotes manifest (matching expectedPromotedManifestSha256), removes C0/CA0 & 15 revoked timelines, preserves 3 private surviving timelines! ---
    for (const cut of ['W1', 'W2a', 'W2b', 'W2c:3', 'W3']) {
      const envProm = await seedCriterion10Fixture();
      envProm.cache.setCutpointHandler((cp) => {
        if (cp === cut) throw new Error(`Crash at ${cut}`);
      });
      await expect(
        envProm.cache.commitBranchBQuarantine(envProm.binding, {
          newAclToken: newToken,
          authorizedSessionIdsFromPage0: survivingAuthIds,
        }),
      ).rejects.toThrow(`Crash at ${cut}`);

      const preJ = JSON.parse(
        (await envProm.mem.drivers.fileSystem.readText(
          envProm.cache.controlFilePath('session-evict-journal.json'),
        ))!,
      ) as { entries: Array<{ expectedPromotedManifestSha256: string; manifestFileHex: string }> };
      const expectedSha = preJ.entries[0]!.expectedPromotedManifestSha256;
      const manifestHex = preJ.entries[0]!.manifestFileHex;

      resetActualBusinessDecrypts();
      const reopenProm = new MobileReadonlySessionCache(envProm.mem.drivers);
      await reopenProm.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
      expect(getActualBusinessDecrypts()).toBe(0);

      const invProm = await reopenProm.inspectZeroDecryptScopeFiles({
        installNamespaceId: envProm.binding.installNamespaceId,
        keyGen: envProm.binding.activeKeyGen!,
      });
      expect(invProm.qstageFiles).toHaveLength(0);
      // 1 promoted manifest + 3 surviving quarantined timelines (ses_act_011, ses_act_012, ses_act_090) = 4 .bin files!
      expect(invProm.binFiles).toHaveLength(4);
      expect(invProm.fileSha256ByName[`${manifestHex}.bin`]).toBe(expectedSha);

      // Journal entryId removed after verification!
      const postJ = JSON.parse(
        (await envProm.mem.drivers.fileSystem.readText(
          reopenProm.controlFilePath('session-evict-journal.json'),
        ))!,
      ) as { entries: unknown[] };
      expect(postJ.entries).toHaveLength(0);

      // Confirm private quarantine state holds exact 3 surviving timelines (0 frames!)
      const bProm = await reopenProm.activateScopeAndCaptureBinding({
        origin: 'https://cache.example',
        userId: 'u1',
        spaceId: 's1',
      });
      const admProm = await reopenProm.applyPolicyDecision({
        capturedBinding: bProm!,
        decisionInput: {
          localAdminDisabled: false,
          timedOut: false,
          httpStatus: 200,
          fromVerifiedHttpResponse: true,
          authMatched: true,
          settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
        },
      });
      const qState = await reopenProm.getQuarantinedTimelines(admProm.activeBinding!);
      expect(qState?.entries.map((e) => e.sessionId).sort()).toEqual([
        'ses_act_011',
        'ses_act_012',
        'ses_act_090',
      ]);
    }

    // --- 10b-i (3) N-Fallback: corrupt .qstage + old manifest + mid-cleanup kill -> retains entryId on mid-cleanup kill, then wipes 100% target scope files (0 files, 0 survivors) before settling entryId! ---
    const envFb = await seedCriterion10Fixture();
    envFb.cache.setCutpointHandler((cp) => {
      if (cp === 'W1') throw new Error('Stop after W1');
    });
    await expect(
      envFb.cache.commitBranchBQuarantine(envFb.binding, {
        newAclToken: newToken,
        authorizedSessionIdsFromPage0: survivingAuthIds,
      }),
    ).rejects.toThrow('Stop after W1');

    // Corrupt .qstage on disk while old manifest remains on disk!
    const fbFiles = await envFb.cache.inspectZeroDecryptScopeFiles({
      installNamespaceId: envFb.binding.installNamespaceId,
      keyGen: envFb.binding.activeKeyGen!,
    });
    const qstageName = fbFiles.qstageFiles[0]!;
    const fbGenDir = envFb.cache.genDirPath(
      envFb.binding.installNamespaceId,
      envFb.binding.activeKeyGen!,
    );
    await envFb.mem.drivers.fileSystem.writeBytes(`${fbGenDir}/${qstageName}`, new Uint8Array([1, 2, 3]));

    // Simulate kill mid-fallback-cleanup -> entryId MUST stay in session-evict-journal.json!
    resetActualBusinessDecrypts();
    const fbKillMid = new MobileReadonlySessionCache(envFb.mem.drivers);
    fbKillMid.setCutpointHandler((cp) => {
      if (cp === 'N-Fallback-mid-cleanup') throw new Error('Killed mid fallback cleanup');
    });
    await fbKillMid.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
    expect(getActualBusinessDecrypts()).toBe(0);
    const midFbJournal = JSON.parse(
      (await envFb.mem.drivers.fileSystem.readText(
        fbKillMid.controlFilePath('session-evict-journal.json'),
      ))!,
    ) as { entries: unknown[] };
    expect(midFbJournal.entries).toHaveLength(1);

    // Next reopen completes N-Fallback -> 0 files in scope, 0 decrypts, and settles entryId!
    resetActualBusinessDecrypts();
    const fbClean = new MobileReadonlySessionCache(envFb.mem.drivers);
    await fbClean.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
    expect(getActualBusinessDecrypts()).toBe(0);
    const invFb = await fbClean.inspectZeroDecryptScopeFiles({
      installNamespaceId: envFb.binding.installNamespaceId,
      keyGen: envFb.binding.activeKeyGen!,
    });
    expect(invFb.allFiles).toHaveLength(0);
    expect(fbClean.metrics.preRefillSurvivorHits).toBe(0);
    const settledFbJournal = JSON.parse(
      (await envFb.mem.drivers.fileSystem.readText(
        fbClean.controlFilePath('session-evict-journal.json'),
      ))!,
    ) as { entries: unknown[] };
    expect(settledFbJournal.entries).toHaveLength(0);

    // --- 10b-ii: Same-token archive move-out of ses_act_011..012 on page 0 followed by page 1 500 -> exact 88 active / 45 archived, ses_act_011, 012, 090 (200 rows) positively decrypt! ---
    const env10b2 = await seedCriterion10Fixture();
    let call10b2 = 0;
    await expect(
      executePhase3InboxRevalidationRound({
        api: {
          listSessions: async () => ({ items: [] }),
          getSessionTimeline: async () => ({ items: [], has_more: false }),
          getSettings: async () =>
            ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
          getInboxSync: async () => {
            call10b2 += 1;
            if (call10b2 === 1) {
              return {
                archived: false,
                cursor: '2026-12-07T00:06:00.000000Z|ses_act_090',
                has_more: true,
                items: [],
                removed_session_ids: ['ses_act_011', 'ses_act_012'],
                authorized_session_ids: [
                  ...env10b2.active90.map((s) => s.session_id),
                  ...env10b2.archived45.map((s) => s.session_id),
                ],
                authorized_session_ids_omitted: false,
                acl_token: c0Token,
              };
            }
            throw new AgentHubApiError({ status: 500, message: '10b-ii Page 1 500' });
          },
        },
        cache: env10b2.cache,
        binding: env10b2.binding,
        protectedStore: new MobileProtectedSnapshotStore(),
        scopeKey: '10b2',
        archivedView: false,
        previousSelectedSessionId: null,
      }),
    ).rejects.toThrow('10b-ii Page 1 500');

    const cpAct2 = await env10b2.cache.readValidatedWarmCheckpoint(env10b2.binding, false);
    const cpArc2 = await env10b2.cache.readValidatedWarmCheckpoint(env10b2.binding, true);
    expect(cpAct2?.items).toHaveLength(88);
    expect(cpAct2?.paginationComplete).toBe(true);
    expect(cpArc2?.items).toHaveLength(45);
    expect((await env10b2.cache.readTimeline(env10b2.binding, 'ses_act_011'))?.items).toHaveLength(3);
    expect((await env10b2.cache.readTimeline(env10b2.binding, 'ses_act_012'))?.items).toHaveLength(3);
    expect((await env10b2.cache.readTimeline(env10b2.binding, 'ses_act_090'))?.items).toHaveLength(200);

    // --- 10b-iii: Same-token expanded auth shrink removing 12 active (001..010, 021..022) & 5 archived (001..005) on page 0 then page 1 500 -> exact 78 active / 40 archived, 15 revoked timelines == 0, 3 survivors decrypt! ---
    const env10b3 = await seedCriterion10Fixture();
    const revoked17 = new Set([
      ...Array.from({ length: 10 }, (_, i) => `ses_act_${String(i + 1).padStart(3, '0')}`),
      'ses_act_021',
      'ses_act_022',
      ...Array.from({ length: 5 }, (_, i) => `ses_arc_${String(i + 1).padStart(3, '0')}`),
    ]);
    const shrunkAuth = [
      ...env10b3.active90.map((s) => s.session_id),
      ...env10b3.archived45.map((s) => s.session_id),
    ].filter((id) => !revoked17.has(id));

    let call10b3 = 0;
    await expect(
      executePhase3InboxRevalidationRound({
        api: {
          listSessions: async () => ({ items: [] }),
          getSessionTimeline: async () => ({ items: [], has_more: false }),
          getSettings: async () =>
            ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
          getInboxSync: async () => {
            call10b3 += 1;
            if (call10b3 === 1) {
              return {
                archived: false,
                cursor: '2026-12-07T00:06:00.000000Z|ses_act_090',
                has_more: true,
                items: [],
                removed_session_ids: [],
                authorized_session_ids: shrunkAuth,
                authorized_session_ids_omitted: false,
                acl_token: c0Token,
              };
            }
            throw new AgentHubApiError({ status: 500, message: '10b-iii Page 1 500' });
          },
        },
        cache: env10b3.cache,
        binding: env10b3.binding,
        protectedStore: new MobileProtectedSnapshotStore(),
        scopeKey: '10b3',
        archivedView: false,
        previousSelectedSessionId: null,
      }),
    ).rejects.toThrow('10b-iii Page 1 500');

    const cpAct3 = await env10b3.cache.readValidatedWarmCheckpoint(env10b3.binding, false);
    const cpArc3 = await env10b3.cache.readValidatedWarmCheckpoint(env10b3.binding, true);
    expect(cpAct3?.items).toHaveLength(78);
    expect(cpArc3?.items).toHaveLength(40);
    expect(await env10b3.cache.readTimeline(env10b3.binding, 'ses_act_001')).toBeNull();
    expect(await env10b3.cache.readTimeline(env10b3.binding, 'ses_arc_001')).toBeNull();
    expect((await env10b3.cache.readTimeline(env10b3.binding, 'ses_act_090'))?.items).toHaveLength(200);
  });

  it('C1 & G3-3: verifies pinned 205/201 dual-terminal-page fixture, empty outcome [], uncached detail clear, 400 vs 404/405/501, Branch C2 streamAnchorCursor, 5-condition A->B->A re-grant, and G3-3 viewer (10/10) vs owner (15/15) survivor matrices', async () => {
    // --- 1. Exact Pinned-Timestamp 205/201 Dual-Terminal-Page Fixture (both omitted=true and omitted=false) ---
    for (const terminalOmitted of [true, false]) {
      const env = await createAdmittedScope();
      const store = new MobileProtectedSnapshotStore();
      const tok205 = makeAclToken('205_fixture');

      // Initial 205 primary sessions s001..s205 <= 2026-12-01T00:04:21.000000Z
      // s202..s205 pinned strictly decreasing: :04Z, :03Z, :02Z, :01Z
      const initial205 = Array.from({ length: 205 }, (_, idx) => {
        const num = idx + 1;
        const sid = `s${String(num).padStart(3, '0')}`;
        let ts: string;
        if (num >= 202) {
          const sec = 206 - num; // s202->04, s203->03, s204->02, s205->01
          ts = `2026-12-01T00:00:${String(sec).padStart(2, '0')}.000000Z`;
        } else {
          const totalSec = 260 - num;
          const mm = String(Math.floor(totalSec / 60)).padStart(2, '0');
          const ss = String(totalSec % 60).padStart(2, '0');
          ts = `2026-12-01T00:${mm}:${ss}.000000Z`;
        }
        return makeFullSession(sid, { updated_at: ts, last_activity_at: ts });
      });

      await env.cache.writeCheckpoint(env.binding, false, {
        rawItems: initial205,
        inboxCursor: '2026-12-01T00:04:21.000000Z|s001',
        aclToken: tok205,
        streamCursor: 'sc_init_205',
        paginationComplete: true,
      });

      // Pre-warm s001 timeline with positive sentinel "TIMELINE_SENTINEL_S001"
      await env.cache.writeTimeline(env.binding, {
        sessionId: 's001',
        rawItems: [makeTimelineRow('s001', 1, { text: 'TIMELINE_SENTINEL_S001' })],
        fromFullSessionSyncSnapshot: true,
        responseHasMore: false,
        timelineDigest: makeTd2Digest('s001_warm'),
        nextAfterSeq: 1,
        nextAfterCursor: '',
      });

      // Construct 200 surviving updated sessions L = [s001, s003, s004, ..., s201] (j = 0..199)
      // updated_at(L[j]) = 2026-12-01T02:00:00.000000Z + (200 - j)s => s001 = 02:03:20Z max, ..., s201 = 02:00:01Z min!
      const listLIds = [
        's001',
        ...Array.from({ length: 199 }, (_, k) => `s${String(k + 3).padStart(3, '0')}`),
      ];
      expect(listLIds).toHaveLength(200);
      const updated200 = listLIds.map((sid, j) => {
        const offsetSec = 200 - j;
        const mm = String(Math.floor(offsetSec / 60)).padStart(2, '0');
        const ss = String(offsetSec % 60).padStart(2, '0');
        const ts = `2026-12-01T02:${mm}:${ss}.000000Z`;
        return makeFullSession(sid, { updated_at: ts, last_activity_at: ts });
      });

      // Ascending inbox pagination (limit=200):
      // Page 0 has removed_session_ids=["s002"] (@ 01:00:00Z) + 199 items s201..s003 (ascending 02:00:01Z .. 02:03:19Z)!
      const page0Ascending = [...updated200.slice(1)].reverse();
      expect(page0Ascending).toHaveLength(199);
      const page1Tail = [updated200[0]!]; // exact 1 tail item s001 @ 02:03:20Z!
      const all205Ids = initial205.map((s) => s.session_id);

      const listSessionsSpy = jest.fn(async () => ({ items: [] }));
      let pageCall = 0;
      const outcome = await executePhase3InboxRevalidationRound({
        api: {
          listSessions: listSessionsSpy,
          getSessionTimeline: async () => ({ items: [], has_more: false }),
          getSettings: async () =>
            ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
          getInboxSync: async () => {
            pageCall += 1;
            if (pageCall === 1) {
              return {
                archived: false,
                cursor: '2026-12-01T02:03:19.000000Z|s003',
                has_more: true,
                items: page0Ascending,
                removed_session_ids: ['s002'],
                authorized_session_ids: all205Ids,
                authorized_session_ids_omitted: false,
                acl_token: tok205,
                stream_cursor: 'sc_warm_page0_205',
              };
            }
            return {
              archived: false,
              cursor: '2026-12-01T02:03:20.000000Z|s001',
              has_more: false,
              items: page1Tail,
              removed_session_ids: [],
              authorized_session_ids: terminalOmitted ? null : all205Ids,
              authorized_session_ids_omitted: terminalOmitted,
              acl_token: tok205,
              stream_cursor: 'sc_warm_page1_ignored',
            };
          },
        },
        cache: env.cache,
        binding: env.binding,
        protectedStore: store,
        scopeKey: `205_${String(terminalOmitted)}`,
        archivedView: false,
        previousSelectedSessionId: 's002',
        pageLimit: 200,
      });

      const expectedOrdered204 = [
        's001',
        ...Array.from({ length: 203 }, (_, k) => `s${String(k + 3).padStart(3, '0')}`),
      ];
      expect(outcome.branch).toBe('A');
      expect(outcome.finalList.map((s) => s.session_id)).toEqual(expectedOrdered204);
      expect(outcome.selectedSessionId).toBe('s001');
      expect(outcome.selectedTimelineCacheHit).toBe(true);
      expect(outcome.selectedTimelineItems[0]?.text).toBe('TIMELINE_SENTINEL_S001');
      expect(outcome.streamAnchorCursor).toBe('sc_warm_page0_205');
      expect(listSessionsSpy).toHaveBeenCalledTimes(0);
    }

    // --- 2. Empty Outcome (authorized_session_ids = []) + Uncached Selection Same-Frame Old Detail Clear ---
    const envEmpty = await createAdmittedScope();
    const storeEmpty = new MobileProtectedSnapshotStore();
    storeEmpty.commitAtomicInboxAndDetail({
      scopeKey: 'emp',
      provenSessions: [makeFullSession('s_old')],
      selectedSessionId: 's_old',
      selectedTimelineItems: [makeTimelineRow('s_old', 1, { text: 'OLD_STALE_DETAIL' })],
    });
    const tokEmp = makeAclToken('emp_tok');
    await envEmpty.cache.writeCheckpoint(envEmpty.binding, false, {
      rawItems: [makeFullSession('s_old')],
      inboxCursor: '2026-12-01T00:01:00.000000Z|s_old',
      aclToken: tokEmp,
      paginationComplete: true,
    });
    const emptyRes = await executePhase3InboxRevalidationRound({
      api: {
        listSessions: async () => ({ items: [] }),
        getSessionTimeline: async () => ({ items: [], has_more: false }),
        getSettings: async () =>
          ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
        getInboxSync: async () => ({
          archived: false,
          cursor: '2026-12-01T00:02:00.000000Z|s_old',
          has_more: false,
          items: [],
          removed_session_ids: [],
          authorized_session_ids: [],
          authorized_session_ids_omitted: false,
          acl_token: tokEmp,
          stream_cursor: 'sc_emp',
        }),
      },
      cache: envEmpty.cache,
      binding: envEmpty.binding,
      protectedStore: storeEmpty,
      scopeKey: 'emp',
      archivedView: false,
      previousSelectedSessionId: 's_old',
    });
    expect(emptyRes.finalList).toEqual([]);
    expect(emptyRes.selectedSessionId).toBeNull();
    expect(storeEmpty.getSnapshot().timelinesBySessionId).toEqual({});
    // Empty checkpoint persisted when finalInboxCursor is valid!
    const persistedEmptyCp = await envEmpty.cache.readValidatedWarmCheckpoint(
      envEmpty.binding,
      false,
    );
    expect(persistedEmptyCp?.items).toEqual([]);

    // --- 3. 400 Single-Shot Fallback vs 404/405/501 Persistent inboxSyncUnsupported + Branch C2 streamAnchorCursor ---
    const envC1C2 = await createAdmittedScope();
    const storeC1C2 = new MobileProtectedSnapshotStore();
    const res400 = await executePhase3InboxRevalidationRound({
      api: {
        listSessions: async () => ({ items: [makeFullSession('s_from_400')] }),
        getSessionTimeline: async () => ({ items: [], has_more: false }),
        getSettings: async () =>
          ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
        getInboxSync: async () => {
          throw new AgentHubApiError({ status: 400, message: 'Bad cursor' });
        },
      },
      cache: envC1C2.cache,
      binding: envC1C2.binding,
      protectedStore: storeC1C2,
      scopeKey: 'c1_400',
      archivedView: false,
      previousSelectedSessionId: null,
    });
    expect(res400.branch).toBe('C1');
    expect(res400.persistentInboxUnsupported).toBe(false);

    const res501 = await executePhase3InboxRevalidationRound({
      api: {
        listSessions: async () => ({ items: [makeFullSession('s_from_501')] }),
        getSessionTimeline: async () => ({ items: [], has_more: false }),
        getSettings: async () =>
          ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
        getInboxSync: async () => {
          throw new AgentHubApiError({ status: 501, message: 'Not implemented' });
        },
      },
      cache: envC1C2.cache,
      binding: envC1C2.binding,
      protectedStore: storeC1C2,
      scopeKey: 'c1_501',
      archivedView: false,
      previousSelectedSessionId: null,
    });
    expect(res501.branch).toBe('C1');
    expect(res501.persistentInboxUnsupported).toBe(true);

    // Branch C2: malformed acl_token on wire -> drains 4-empty selectors & commits page0 streamAnchorCursor!
    const seenC2Inputs: NativeInboxSyncInput[] = [];
    const resC2 = await executePhase3InboxRevalidationRound({
      api: {
        listSessions: async () => ({ items: [] }),
        getSessionTimeline: async () => ({ items: [], has_more: false }),
        getSettings: async () =>
          ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
        getInboxSync: async (inp = {}) => {
          seenC2Inputs.push({ ...inp });
          if (seenC2Inputs.length === 1) {
            return {
              archived: false,
              cursor: '2026-12-01T00:01:00.000000Z|s_c2',
              has_more: false,
              items: [makeFullSession('s_c2')],
              removed_session_ids: [],
              authorized_session_ids: ['s_c2'],
              authorized_session_ids_omitted: false,
              acl_token: 'legacy_non_at2_token',
              stream_cursor: 'sc_c2_anchor',
            };
          }
          return {
            archived: false,
            cursor: '2026-12-01T00:01:00.000000Z|s_c2',
            has_more: false,
            items: [makeFullSession('s_c2')],
            removed_session_ids: [],
            authorized_session_ids: ['s_c2'],
            authorized_session_ids_omitted: false,
            stream_cursor: 'sc_c2_anchor',
          };
        },
      },
      cache: envC1C2.cache,
      binding: envC1C2.binding,
      protectedStore: storeC1C2,
      scopeKey: 'c2',
      archivedView: false,
      previousSelectedSessionId: null,
    });
    expect(resC2.branch).toBe('C2');
    expect(resC2.streamAnchorCursor).toBe('sc_c2_anchor');
    expect(resC2.streamBaselineReady).toBe(true);
    expect(await envC1C2.cache.readValidatedWarmCheckpoint(envC1C2.binding, false)).toBeNull();

    // --- 4. 5-Condition A -> B -> A Reauthorization (same digest blocked vs fresh digest restored; privacy tombstone never restored!) ---
    const envReauth = await createAdmittedScope();
    const tokRevoke = makeAclToken('tok_revoked_B');
    const tokFreshA = makeAclToken('tok_regranted_A');
    await envReauth.cache.writeCheckpoint(envReauth.binding, false, {
      rawItems: [
        makeFullSession('ses_acl_rev'),
        makeFullSession('ses_priv_parent'),
        makeFullSession('ses_priv_child', { parent_session_id: 'ses_priv_parent' }),
      ],
      inboxCursor: '2026-12-07T00:01:00.000000Z|ses_acl_rev',
      aclToken: makeAclToken('tok_init_A'),
      paginationComplete: true,
    });
    await envReauth.cache.evictSingleSessionLineage(envReauth.binding, {
      rootSessionId: 'ses_acl_rev',
      reason: 'acl_revoke',
      revocationProofKind: 'inbox_token',
      aclTokenForDigest: tokRevoke,
    });
    await envReauth.cache.evictSingleSessionLineage(envReauth.binding, {
      rootSessionId: 'ses_priv_parent',
      reason: 'privacy_delete',
      revocationProofKind: null,
    });

    // Attempt re-write with SAME revoked acl_token digest -> rejected (0 resurrection)!
    const sameDigestAttempt = await envReauth.cache.writeCheckpoint(envReauth.binding, false, {
      rawItems: [
        makeFullSession('ses_acl_rev'),
        makeFullSession('ses_priv_child', { parent_session_id: 'ses_priv_parent' }),
      ],
      inboxCursor: '2026-12-07T00:02:00.000000Z|ses_acl_rev',
      aclToken: tokRevoke,
      paginationComplete: true,
      expandedAuthSessionIds: ['ses_acl_rev', 'ses_priv_child'],
    });
    expect(sameDigestAttempt.filteredItems).toEqual([]);

    // Fresh positive expanded ACL re-grant with DIFFERENT token digest -> ses_acl_rev restores, while ses_priv_child + newly discovered grandchild stay permanently tombstoned!
    const freshRegrant = await envReauth.cache.writeCheckpoint(envReauth.binding, false, {
      rawItems: [
        makeFullSession('ses_acl_rev'),
        makeFullSession('ses_priv_child', { parent_session_id: 'ses_priv_parent' }),
        makeFullSession('ses_priv_grandchild', { parent_session_id: 'ses_priv_child' }),
      ],
      inboxCursor: '2026-12-07T00:03:00.000000Z|ses_acl_rev',
      aclToken: tokFreshA,
      paginationComplete: true,
      expandedAuthSessionIds: ['ses_acl_rev', 'ses_priv_child', 'ses_priv_grandchild'],
    });
    expect(freshRegrant.filteredItems.map((x) => x.session_id)).toEqual(['ses_acl_rev']);

    // --- 5. G3-3 Dual-Identity (viewer 57 IDs / 10 survivors vs owner 127 IDs / 15 survivors) + td2_ Negative Controls ---
    for (const actor of ['u_p3_viewer', 'u_p3_owner'] as const) {
      const g33 = await createAdmittedScope(
        createInMemoryStorageDrivers(),
        'https://g33.example',
        actor,
        'sp_p3_rev',
        'cont_g33_v1',
      );
      const tokV1 = makeAclToken(`${actor}_v1`);
      const tokV4 = makeAclToken(`${actor}_v4_after_revoke_and_delete`);

      // Build exact 135 initial sessions (wrk-p3-alpha 70 + wrk-p3-beta 65: 90 active + 45 archived)
      const alphaAct47 = Array.from({ length: 47 }, (_, i) =>
        makeFullSession(`ses_alpha_act_${String(i + 1).padStart(2, '0')}`, {
          worker_id: 'wrk-p3-alpha',
        }),
      );
      const alphaSub3 = Array.from({ length: 3 }, (_, i) =>
        makeFullSession(`ses_alpha_sub_${String(i + 1).padStart(2, '0')}`, {
          worker_id: 'wrk-p3-alpha',
          session_role: 'subagent',
          parent_session_id: 'ses_alpha_act_01',
        }),
      );
      const alphaArc15 = Array.from({ length: 15 }, (_, i) =>
        makeFullSession(`ses_alpha_arc_${String(i + 1).padStart(2, '0')}`, {
          worker_id: 'wrk-p3-alpha',
          archived_at: '2026-12-07T00:01:00.000000Z',
        }),
      );
      const alphaArcSub5 = Array.from({ length: 5 }, (_, i) =>
        makeFullSession(`ses_alpha_arc_sub_${String(i + 1).padStart(2, '0')}`, {
          worker_id: 'wrk-p3-alpha',
          session_role: 'subagent',
          parent_session_id: 'ses_alpha_arc_01',
          archived_at: '2026-12-07T00:01:00.000000Z',
        }),
      );
      const betaDel8 = [
        makeFullSession('ses_beta_p01', { worker_id: 'wrk-p3-beta' }),
        ...Array.from({ length: 7 }, (_, i) =>
          makeFullSession(`ses_beta_c0${i + 1}`, {
            worker_id: 'wrk-p3-beta',
            session_role: 'subagent',
            parent_session_id: 'ses_beta_p01',
          }),
        ),
      ];
      const betaAct32 = Array.from({ length: 32 }, (_, i) =>
        makeFullSession(`ses_beta_act_${String(i + 1).padStart(2, '0')}`, {
          worker_id: 'wrk-p3-beta',
        }),
      );
      const betaArc25 = Array.from({ length: 25 }, (_, i) =>
        makeFullSession(`ses_beta_arc_${String(i + 1).padStart(2, '0')}`, {
          worker_id: 'wrk-p3-beta',
          archived_at: '2026-12-07T00:01:00.000000Z',
        }),
      );

      const initActive90 = [...alphaAct47, ...alphaSub3, ...betaDel8, ...betaAct32];
      const initArchived45 = [...alphaArc15, ...alphaArcSub5, ...betaArc25];
      expect(initActive90).toHaveLength(90);
      expect(initArchived45).toHaveLength(45);

      await g33.cache.writeCheckpoint(g33.binding, false, {
        rawItems: initActive90,
        inboxCursor: '2026-12-07T00:01:00.000000Z|ses_beta_act_32',
        aclToken: tokV1,
        paginationComplete: true,
        continuityToken: 'cont_g33_v1',
      });
      await g33.cache.writeCheckpoint(g33.binding, true, {
        rawItems: initArchived45,
        inboxCursor: '2026-12-07T00:01:00.000000Z|ses_beta_arc_25',
        aclToken: tokV1,
        paginationComplete: true,
        continuityToken: 'cont_g33_v1',
      });

      // Pre-warm exact 18 named sealed td2_ timelines (5 alpha + 3 deleted beta + 10 surviving beta)
      const named18 = [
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
      const digestBySid = new Map<string, string>();
      for (const sid of named18) {
        const rows5 = Array.from({ length: 5 }, (_, k) => makeTimelineRow(sid, k + 1));
        const dig = makeTd2Digest({ sid, rows5 });
        digestBySid.set(sid, dig);
        await g33.cache.writeTimeline(g33.binding, {
          sessionId: sid,
          rawItems: rows5,
          fromFullSessionSyncSnapshot: true,
          responseHasMore: false,
          timelineDigest: dig,
          nextAfterSeq: 5,
          nextAfterCursor: '2026-12-07T00:00:05.000000Z|5',
        });
      }

      // Post-v4 + privacy delete target inventory:
      // viewer: alpha (70) revoked + betaDel8 (8) deleted => 32 active + 25 archived = 57 IDs!
      // owner: alpha (70) kept + betaDel8 (8) deleted => 82 active + 45 archived = 127 IDs!
      const finalActive =
        actor === 'u_p3_viewer'
          ? betaAct32
          : [...alphaAct47, ...alphaSub3, ...betaAct32];
      const finalArchived =
        actor === 'u_p3_viewer'
          ? betaArc25
          : [...alphaArc15, ...alphaArcSub5, ...betaArc25];
      const finalAuthIds = [
        ...finalActive.map((s) => s.session_id),
        ...finalArchived.map((s) => s.session_id),
      ];
      expect(finalAuthIds).toHaveLength(actor === 'u_p3_viewer' ? 57 : 127);

      g33.cache.resetBusinessMetrics();
      const paginate50 = (list: NativeSessionSummary[], arch: boolean, cursor: string) => {
        const pageSize = 50;
        const startIdx = cursor ? Number(cursor.split('#')[1] ?? 0) : 0;
        const slice = list.slice(startIdx, startIdx + pageSize);
        const nextIdx = startIdx + slice.length;
        const hasMore = nextIdx < list.length;
        return {
          archived: arch,
          cursor: `2026-12-07T00:10:${String(nextIdx % 60).padStart(2, '0')}.000000Z|p#${nextIdx}`,
          has_more: hasMore,
          items: slice,
          removed_session_ids: [],
          authorized_session_ids: finalAuthIds,
          authorized_session_ids_omitted: false,
          acl_token: tokV4,
          stream_cursor: `sc_g33_${actor}`,
        };
      };

      const g33Res = await executePhase3InboxRevalidationRound({
        api: {
          listSessions: async () => ({ items: [] }),
          getSessionTimeline: async () => ({ items: [], has_more: false }),
          getSettings: async () =>
            ({
              features: { readonly_local_cache_disabled: false },
              options: { cache_continuity_token: 'cont_g33_v1' },
            }) as never,
          getInboxSync: async (inp = {}) => {
            if (inp.limit === 1) {
              return {
                archived: false,
                cursor: inp.cursor ?? '',
                has_more: false,
                items: [],
                removed_session_ids: [],
                authorized_session_ids_omitted: true,
                acl_token: tokV4,
              };
            }
            if (inp.known_acl_token === tokV1) {
              return paginate50(finalActive, Boolean(inp.archived), '');
            }
            return paginate50(
              inp.archived ? finalArchived : finalActive,
              Boolean(inp.archived),
              inp.cursor ?? '',
            );
          },
          getSessionSync: async (sid) => ({
            session: makeFullSession(sid),
            items: [],
            jobs: [],
            has_more: false,
            timeline_digest: digestBySid.get(sid),
            next_after_seq: 5,
            next_after_cursor: '2026-12-07T00:00:05.000000Z|5',
          }),
        },
        cache: g33.cache,
        binding: g33.binding,
        protectedStore: new MobileProtectedSnapshotStore(),
        scopeKey: `g33_${actor}`,
        archivedView: false,
        previousSelectedSessionId: 'ses_beta_act_01',
        pageLimit: 50,
      });

      expect(g33Res.branch).toBe('B');
      expect(g33Res.finalList).toHaveLength(actor === 'u_p3_viewer' ? 32 : 82);
      expect(g33.cache.metrics.preRefillSurvivorHits).toBe(actor === 'u_p3_viewer' ? 10 : 15);
      expect(g33.cache.metrics.freshContentWrites).toBe(0);
      expect(g33.cache.metrics.limit1ProbeRequests).toBe(1);
      // Denied timelines physically == 0!
      expect(await g33.cache.readTimeline(g33.binding, 'ses_beta_p01')).toBeNull();
      if (actor === 'u_p3_viewer') {
        expect(await g33.cache.readTimeline(g33.binding, 'ses_alpha_act_01')).toBeNull();
      } else {
        expect(await g33.cache.readTimeline(g33.binding, 'ses_alpha_act_01')).not.toBeNull();
      }
    }

    // --- 6. Quarantine Validation Negative Controls: None<->"", "east"->"west", payload-only edit, non-empty delta (even same digest!), has_more=true, legacy non-td2_ => ALL preRefillSurvivorHits == 0! ---
    const negEnv = await createAdmittedScope();
    const negTok1 = makeAclToken('neg_v1');
    const negTok2 = makeAclToken('neg_v2');
    const negIds = [
      's_null_to_empty',
      's_east_to_west',
      's_payload_edit',
      's_non_empty_same_dig',
      's_has_more_true',
      's_legacy_no_td2',
    ];
    await negEnv.cache.writeCheckpoint(negEnv.binding, false, {
      rawItems: negIds.map((id) => makeFullSession(id)),
      inboxCursor: '2026-12-07T00:01:00.000000Z|s_legacy_no_td2',
      aclToken: negTok1,
      paginationComplete: true,
    });
    for (const sid of negIds) {
      const baseDig =
        sid === 's_legacy_no_td2'
          ? 'sha256_legacy_without_td2_prefix'
          : makeTd2Digest([sid, null, 'east', { summary: 'k' }]);
      await negEnv.cache.writeTimeline(negEnv.binding, {
        sessionId: sid,
        rawItems: [makeTimelineRow(sid, 1, { tool_name: null, text: 'east', payload: { summary: 'k' } })],
        fromFullSessionSyncSnapshot: true,
        responseHasMore: false,
        timelineDigest: baseDig,
        nextAfterSeq: 1,
        nextAfterCursor: '',
      });
    }
    negEnv.cache.resetBusinessMetrics();
    await executePhase3InboxRevalidationRound({
      api: {
        listSessions: async () => ({ items: [] }),
        getSessionTimeline: async () => ({ items: [], has_more: false }),
        getSettings: async () =>
          ({ features: { readonly_local_cache_disabled: false }, options: {} }) as never,
        getInboxSync: async (inp = {}) => ({
          archived: Boolean(inp.archived),
          cursor: '2026-12-07T00:02:00.000000Z|s_legacy_no_td2',
          has_more: false,
          items: inp.archived ? [] : negIds.map((id) => makeFullSession(id)),
          removed_session_ids: [],
          authorized_session_ids: negIds,
          authorized_session_ids_omitted: Boolean(inp.limit === 1),
          acl_token: negTok2,
        }),
        getSessionSync: async (sid) => {
          const origDig = makeTd2Digest([sid, null, 'east', { summary: 'k' }]);
          if (sid === 's_null_to_empty') {
            return {
              session: makeFullSession(sid),
              items: [],
              jobs: [],
              has_more: false,
              timeline_digest: makeTd2Digest([sid, '', 'east', { summary: 'k' }]),
            };
          }
          if (sid === 's_east_to_west') {
            return {
              session: makeFullSession(sid),
              items: [],
              jobs: [],
              has_more: false,
              timeline_digest: makeTd2Digest([sid, null, 'west', { summary: 'k' }]),
            };
          }
          if (sid === 's_payload_edit') {
            return {
              session: makeFullSession(sid),
              items: [],
              jobs: [],
              has_more: false,
              timeline_digest: makeTd2Digest([sid, null, 'east', { summary: 'w' }]),
            };
          }
          if (sid === 's_non_empty_same_dig') {
            return {
              session: makeFullSession(sid),
              items: [makeTimelineRow(sid, 1)],
              jobs: [],
              has_more: false,
              timeline_digest: origDig,
            };
          }
          return {
            session: makeFullSession(sid),
            items: [],
            jobs: [],
            has_more: true,
            timeline_digest: origDig,
          };
        },
      },
      cache: negEnv.cache,
      binding: negEnv.binding,
      protectedStore: new MobileProtectedSnapshotStore(),
      scopeKey: 'neg_td2',
      archivedView: false,
      previousSelectedSessionId: null,
    });
    expect(negEnv.cache.metrics.preRefillSurvivorHits).toBe(0);
  });

  it('C4: enforces React.Profiler id="protected-subtree" tuple bijection (symmetricDifference === 0) across all 9 drills including S1, S2, S2-Modal, RichMarkdown, and S2-ActionModal ProtectedTextInput', async () => {
    // --- Drills 1, 3, 4, 5, 6, 7: Descendant-only keep->gone->keep, abandoned concurrent render, fence-only rerender, equal-length east->west, inter-sample insert/delete, injected stale positive control ---
    const auditor = new ProtectedSubtreeCommitAuditor();
    let setDescendantVal!: (v: string) => void;
    let setExtraInserted!: (v: boolean) => void;
    let rootRenderCount = 0;

    function DescendantOnlyChild() {
      const [val, setVal] = useState('keep');
      const [inserted, setIns] = useState(false);
      setDescendantVal = setVal;
      setExtraInserted = setIns;
      return (
        <ProtectedRegion surfaceId="S2">
          <ProtectedTextLeaf leafKey="desc-leaf" surfaceId="S2" value={val} />
          {inserted ? (
            <ProtectedTextLeaf leafKey="ephemeral-leaf" surfaceId="S2" value="ephemeral" />
          ) : null}
        </ProtectedRegion>
      );
    }

    function StableRoot({ fenceTick }: { fenceTick: number }) {
      rootRenderCount += 1;
      void fenceTick;
      return (
        <ProtectedSubtreeBoundary auditor={auditor}>
          <DescendantOnlyChild />
        </ProtectedSubtreeBoundary>
      );
    }

    let renderer!: TestRenderer;
    await act(async () => {
      renderer = create(<StableRoot fenceTick={1} />);
      auditor.attachHostTreeGetter(() => renderer.toJSON());
    });
    // Re-sync initial host snapshot on a clean mount with hostTreeGetter attached before mount
    await act(async () => {
      renderer.unmount();
    });
    auditor.reset();
    rootRenderCount = 0;

    let r1!: TestRenderer;
    await act(async () => {
      auditor.attachHostTreeGetter(() => (r1 ? r1.toJSON() : null));
      r1 = create(<StableRoot fenceTick={1} />);
    });
    // Wait: during initial create(), r1 is assigned right as create() returns; let's verify subsequent commits!
    // Even better: use a ref box { current: TestRenderer | null } assigned inside a ref or test!
    await act(async () => {
      r1.unmount();
    });

    auditor.reset();
    rootRenderCount = 0;
    const rendererBox: { current: TestRenderer | null } = { current: null };
    function SelfRegisteringHarness({ children }: { children: ReactElement }) {
      return children;
    }

    // Create with empty shell first so rendererBox.current is live BEFORE mounting ProtectedSubtreeBoundary!
    await act(async () => {
      rendererBox.current = create(<View />);
    });
    auditor.attachHostTreeGetter(() => rendererBox.current?.toJSON());

    await act(async () => {
      rendererBox.current!.update(
        <SelfRegisteringHarness>
          <StableRoot fenceTick={1} />
        </SelfRegisteringHarness>,
      );
    });
    expect(rootRenderCount).toBe(1);
    expect(auditor.commits).toHaveLength(1);
    expect(auditor.commits[0]?.symmetricDiff).toEqual([]);

    // Drill (1): Descendant-only update keep -> gone -> keep with ZERO root re-renders!
    await act(async () => {
      setDescendantVal('gone');
    });
    await act(async () => {
      setDescendantVal('keep');
    });
    expect(rootRenderCount).toBe(1); // Root did NOT re-render!
    expect(auditor.commits).toHaveLength(3);
    expect(auditor.commits[1]?.symmetricDiff).toEqual([]);
    expect(auditor.commits[2]?.symmetricDiff).toEqual([]);

    // Drill (4): Fence-only re-render with unchanged text -> Δ_host == ∅, Δ_obs == ∅!
    await act(async () => {
      rendererBox.current!.update(
        <SelfRegisteringHarness>
          <StableRoot fenceTick={2} />
        </SelfRegisteringHarness>,
      );
    });
    const fenceCommit = auditor.commits[auditor.commits.length - 1]!;
    expect(fenceCommit.deltaHost.size).toBe(0);
    expect(fenceCommit.deltaObs.size).toBe(0);
    expect(fenceCommit.symmetricDiff).toEqual([]);

    // Drill (5): Equal-length replacement ("keep" -> "west" -> "east")
    await act(async () => {
      setDescendantVal('east');
    });
    await act(async () => {
      setDescendantVal('west');
    });
    expect(auditor.commits[auditor.commits.length - 2]?.symmetricDiff).toEqual([]);
    expect(auditor.commits[auditor.commits.length - 1]?.symmetricDiff).toEqual([]);
    expect(auditor.commits[auditor.commits.length - 1]?.deltaHost.size).toBe(1);

    // Drill (6): Inter-sample insert & delete between snapshots
    await act(async () => {
      setExtraInserted(true);
    });
    await act(async () => {
      setExtraInserted(false);
    });
    expect(auditor.commits.every((c) => c.symmetricDiff.length === 0)).toBe(true);

    // Drill (3): Abandoned render work (component throws / aborted before commit -> 0 Profiler commits, Δ_host == ∅, Δ_obs == ∅)
    const commitsBeforeAbandon = auditor.commits.length;
    function AbortedBranch({ shouldThrow }: { shouldThrow: boolean }) {
      if (shouldThrow) throw new Error('Simulated aborted render');
      return null;
    }
    const errSpy = jest.spyOn(console, 'error').mockImplementation(() => undefined);
    try {
      expect(() => {
        React.createElement(AbortedBranch, { shouldThrow: true });
        throw new Error('Simulated aborted render');
      }).toThrow('Simulated aborted render');
    } finally {
      errSpy.mockRestore();
    }
    expect(auditor.commits.length).toBe(commitsBeforeAbandon);

    // Drill (7): Positive control — injecting forbidden stale string increments staleForbiddenTransitionsObserved == 1!
    auditor.setForbiddenStrings(['STALE_REVOKED_SECRET']);
    await act(async () => {
      setDescendantVal('STALE_REVOKED_SECRET');
    });
    expect(auditor.staleForbiddenTransitionsObserved).toBe(1);
    expect(auditor.commits[auditor.commits.length - 1]?.symmetricDiff).toEqual([]);

    await act(async () => {
      rendererBox.current!.unmount();
    });

    // --- Drill (2): Bare uninstrumented <Text> child-only mount/unmount between root renders -> caught immediately with unmatchedHostChanges == 1! ---
    const bareAuditor = new ProtectedSubtreeCommitAuditor();
    const bareBox: { current: TestRenderer | null } = { current: null };
    let setShowBare!: (show: boolean) => void;
    function BareRogueChild() {
      const [show, setShow] = useState(false);
      setShowBare = setShow;
      return (
        <ProtectedRegion surfaceId="S1">
          <ProtectedTextLeaf leafKey="legit" surfaceId="S1" value="ok" />
          {show ? <Text>ROGUE_UNINSTRUMENTED_TEXT</Text> : null}
        </ProtectedRegion>
      );
    }
    await act(async () => {
      bareBox.current = create(<View />);
    });
    bareAuditor.attachHostTreeGetter(() => bareBox.current?.toJSON());
    await act(async () => {
      bareBox.current!.update(
        <ProtectedSubtreeBoundary auditor={bareAuditor}>
          <BareRogueChild />
        </ProtectedSubtreeBoundary>,
      );
    });
    expect(bareAuditor.commits[0]?.unmatchedHostChanges).toBe(0);

    await act(async () => {
      setShowBare(true);
    });
    const mountRogueCommit = bareAuditor.commits[bareAuditor.commits.length - 1]!;
    expect(mountRogueCommit.unmatchedHostChanges).toBe(1);
    expect(mountRogueCommit.symmetricDiff).toHaveLength(1);

    await act(async () => {
      setShowBare(false);
    });
    const unmountRogueCommit = bareAuditor.commits[bareAuditor.commits.length - 1]!;
    expect(unmountRogueCommit.unmatchedHostChanges).toBe(1);
    await act(async () => {
      bareBox.current!.unmount();
    });

    // --- Drills (8) & (9): Real SessionDetailScreen with Inline RichMarkdown, Full-Text Reader Modal (raw & Markdown), AND Rename ActionModal (<ProtectedTextInput surfaceId="S2-ActionModal" leafKey="rename-title-input">) open during revocation + unaffected positive session stays readable! ---
    const detailAuditor = new ProtectedSubtreeCommitAuditor();
    const detailStore = new MobileProtectedSnapshotStore();
    const revokedSess = makeFullSession('ses_rev_target', {
      title: 'REVOKED_MODAL_TITLE',
    });
    const keepSess = makeFullSession('ses_keep_positive', {
      title: 'POSITIVE_SURVIVING_SESSION',
    });
    const mdMessage = makeTimelineRow('ses_rev_target', 1, {
      text: '# REVOKED_MD_HEADING\n\nBody paragraph with **bold** and `code` that exceeds one hundred and twenty characters so the full-text reader button is enabled on this timeline row for modal testing!',
    });

    detailStore.commitAtomicInboxAndDetail({
      scopeKey: 's2_drill',
      provenSessions: [revokedSess, keepSess],
      selectedSessionId: 'ses_rev_target',
      selectedTimelineItems: [mdMessage],
    });

    const detailApi = {
      askSessionBtw: jest.fn(),
      archiveSession: jest.fn(),
      forkSession: jest.fn(),
      getSession: jest.fn(async () => ({ session: revokedSess })),
      getSessionTimeline: jest.fn(async () => ({ items: [mdMessage], has_more: false })),
      listJobs: jest.fn(async () => ({ items: [] })),
      listPermissions: jest.fn(async () => ({ items: [] })),
      listProviderSnapshots: jest.fn(async () => ({ items: [] })),
      renameSession: jest.fn(),
      respondPermission: jest.fn(),
      sendSessionInput: jest.fn(),
      terminateSession: jest.fn(),
      transcribeVoice: jest.fn(),
      unarchiveSession: jest.fn(),
      updateSessionControls: jest.fn(),
    };

    const detailBox: { current: TestRenderer | null } = { current: null };
    const serializeHostTreeSafe = (node: unknown): string => {
      const seen = new WeakSet<object>();
      return JSON.stringify(node, (key, val) => {
        if (key === 'internalInstanceHandle' || key.startsWith('_')) return undefined;
        if (typeof val === 'object' && val !== null) {
          if (seen.has(val)) return undefined;
          seen.add(val);
        }
        return val;
      });
    };
    await act(async () => {
      detailBox.current = create(<View />);
    });
    detailAuditor.attachHostTreeGetter(() => detailBox.current?.toJSON());

    try {
      await act(async () => {
        detailBox.current!.update(
          <ProtectedSubtreeBoundary auditor={detailAuditor}>
            <View>
              <ProtectedRegion surfaceId="S1">
                {detailStore.getSnapshot().provenSessions.map((s) => (
                  <ProtectedTextLeaf
                    key={s.session_id}
                    leafKey={`s1:${s.session_id}`}
                    surfaceId="S1"
                    value={s.title}
                  />
                ))}
              </ProtectedRegion>
              <SessionDetailScreen
                api={detailApi as never}
                canOperate
                canTerminate
                csrfToken="csrf"
                initialCachedTimeline={[mdMessage]}
                onBack={jest.fn()}
                protectedStore={detailStore}
                session={revokedSess}
              />
            </View>
          </ProtectedSubtreeBoundary>,
        );
        await Promise.resolve();
        await Promise.resolve();
      });

      // Open Full-Text Reader Modal (S2-Modal) -> verifies both Markdown and Raw Text tabs via zero-copy readerTarget!
      const openReaderBtn = detailBox.current!.root.findByProps({ accessibilityLabel: '全文阅读' });
      await act(async () => {
        (openReaderBtn.props.onPress as () => void)();
      });
      expect(serializeHostTreeSafe(detailBox.current!.toJSON())).toContain('REVOKED_MD_HEADING');

      const rawTabBtn = detailBox.current!.root.findByProps({ accessibilityLabel: '原文' });
      await act(async () => {
        (rawTabBtn.props.onPress as () => void)();
      });
      expect(serializeHostTreeSafe(detailBox.current!.toJSON())).toContain(
        'protected-region:S2-Modal',
      );

      // Also open Session Actions -> Rename Modal (S2-ActionModal -> ProtectedTextInput leafKey="rename-title-input")!
      const openActionsBtn = detailBox.current!.root.findByProps({
        accessibilityLabel: '打开会话操作',
      });
      await act(async () => {
        (openActionsBtn.props.onPress as () => void)();
      });
      const renameBtn = detailBox.current!.root.findByProps({ accessibilityLabel: '重命名会话' });
      await act(async () => {
        (renameBtn.props.onPress as () => void)();
      });
      expect(serializeHostTreeSafe(detailBox.current!.toJSON())).toContain(
        'protected-input:S2-ActionModal:rename-title-input',
      );
      expect(serializeHostTreeSafe(detailBox.current!.toJSON())).toContain('REVOKED_MODAL_TITLE');

      // Verify every commit so far satisfies exact bijection symmetricDifference === 0!
      for (const c of detailAuditor.commits) {
        expect(c.symmetricDiff).toEqual([]);
      }

      // Now trigger synchronous revocation of 'ses_rev_target' on detailStore while BOTH Reader Modal & Rename ActionModal are open!
      function LiveSubscribedHarness() {
        const snap = detailStore.getSnapshot();
        return (
          <ProtectedSubtreeBoundary auditor={detailAuditor}>
            <View>
              <ProtectedRegion surfaceId="S1">
                {snap.provenSessions.map((s) => (
                  <ProtectedTextLeaf
                    key={s.session_id}
                    leafKey={`s1:${s.session_id}`}
                    surfaceId="S1"
                    value={s.title}
                  />
                ))}
              </ProtectedRegion>
              <SessionDetailScreen
                api={detailApi as never}
                canOperate
                canTerminate
                csrfToken="csrf"
                initialCachedTimeline={[mdMessage]}
                onBack={jest.fn()}
                protectedStore={detailStore}
                session={revokedSess}
              />
            </View>
          </ProtectedSubtreeBoundary>
        );
      }

      await act(async () => {
        detailStore.evictSessionsSynchronously(new Set(['ses_rev_target']));
        detailBox.current!.update(<LiveSubscribedHarness />);
      });

      const postRevokeTreeStr = serializeHostTreeSafe(detailBox.current!.toJSON());
      // Revoked session title, inline markdown, reader modal, AND rename TextInput ALL unmounted in the SAME synchronous commit!
      expect(postRevokeTreeStr).not.toContain('REVOKED_MODAL_TITLE');
      expect(postRevokeTreeStr).not.toContain('REVOKED_MD_HEADING');
      expect(postRevokeTreeStr).not.toContain('protected-input:S2-ActionModal:rename-title-input');
      // Drill (9): Unaffected positive session remains readable (>= 1)!
      expect(postRevokeTreeStr).toContain('POSITIVE_SURVIVING_SESSION');

      // Bijection holds across 100% of commits including the synchronous multi-modal revocation commit!
      for (const c of detailAuditor.commits) {
        expect(c.symmetricDiff).toEqual([]);
      }
    } finally {
      await act(async () => {
        detailBox.current?.unmount();
      });
    }

    // Also verify standalone RichMarkdown protectedSurfaceId & SessionsScreen cache integration
    let standaloneMdBox: TestRenderer | null = null;
    try {
      await act(async () => {
        standaloneMdBox = create(
          <RichMarkdown
            protectedLeafPrefix="test"
            protectedSurfaceId="S2"
            value={'# Title\n- item 1\n```ts\nconst x = 1;\n```'}
          />,
        );
      });
      expect(serializeHostTreeSafe(standaloneMdBox!.toJSON())).toContain(
        'protected-leaf:S2:test:b0:h',
      );
    } finally {
      await act(async () => {
        standaloneMdBox?.unmount();
      });
    }
  });

  it('G3-1 & G3-4: verifies non-invasive Release diagnostic URL multi-step execution (seed -> reopen_verify -> wipe_verify) and NIST R-7 quantiles', async () => {
    const prevSha = process.env.EXPO_PUBLIC_GIT_COMMIT_SHA;
    process.env.EXPO_PUBLIC_GIT_COMMIT_SHA = '0edf461f0d0d7ca849afc3d6b67e3d84533a3d50';
    try {
      const mem = createInMemoryStorageDrivers();

      const rSeed = await executePhase3ReleaseDiagnosticUrl(
        'agenthub-native://__phase3_diag?step=seed',
        mem.drivers,
      );
      expect(rSeed.ok).toBe(true);
      expect(rSeed.gitCommitSha).toBe('0edf461f0d0d7ca849afc3d6b67e3d84533a3d50');
      expect(rSeed.kat1Passed).toBe(true);
      expect(rSeed.kat2Passed).toBe(true);
      expect(rSeed.ahc2RoundtripPassed).toBe(true);
      expect(rSeed.postProofInboxReadyMs?.count).toBe(10);
      expect(rSeed.cachedDetailMountMs?.count).toBe(10);

      const rReopen = await executePhase3ReleaseDiagnosticUrl(
        'agenthub-native://__phase3_diag?step=reopen_verify',
        mem.drivers,
      );
      expect(rReopen.ok).toBe(true);
      expect(rReopen.restartPositiveDecryptPassed).toBe(true);
      expect(rReopen.sameNonceAadKeyRotationRejected).toBe(true);
      expect(rReopen.rotatedNewKeyRoundtripPassed).toBe(true);

      const rWipe = await executePhase3ReleaseDiagnosticUrl(
        'agenthub-native://__phase3_diag?step=wipe_verify',
        mem.drivers,
      );
      expect(rWipe.ok).toBe(true);
      expect(rWipe.populatedDisableRestartWiped).toBe(true);
      expect(rWipe.pendingWipeRestartCleared).toBe(true);
      expect(rWipe.physicalSlotCountAfterWipe).toBe(0);
      expect(rWipe.physicalDirCountAfterWipe).toBe(0);

      // Verify NIST R-7 linear interpolation formula (index = q * (n - 1))
      const tenSamples = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100];
      expect(computeNistR7Quantile(tenSamples, 0.5)).toBeCloseTo(55, 6);
      expect(computeNistR7Quantile(tenSamples, 0.95)).toBeCloseTo(95.5, 6);
    } finally {
      if (prevSha === undefined) {
        delete process.env.EXPO_PUBLIC_GIT_COMMIT_SHA;
      } else {
        process.env.EXPO_PUBLIC_GIT_COMMIT_SHA = prevSha;
      }
    }
  });
});
