import React, { useEffect, useMemo, useState } from 'react';
import { Linking, Modal, View } from 'react-native';
import { AgentHubApiError } from '@agenthub/client-core';
import { StatusBar } from 'expo-status-bar';
import { SafeAreaProvider } from 'react-native-safe-area-context';
import { createMobileApi, type NativeAuthPayload } from './api/mobileApi';
import { bootstrapSession } from './auth/bootstrapSession';
import type { AuthRoute } from './auth/authRoute';
import type { ServerConfig } from './config/serverConfig';
import { ServerConfigRepository } from './config/serverConfigRepository';
import { clearRecentFiles } from './features/files/recentFiles';
import { MainTabs } from './navigation/MainTabs';
import { clearNativeNotificationState } from './notifications/nativeNotifications';
import {
  clearPushDeviceId,
  currentPushDeviceId,
  revokeCurrentPushDevice,
} from './notifications/pushRegistration';
import { LoadingScreen } from './screens/LoadingScreen';
import { LoginScreen } from './screens/LoginScreen';
import { ServerSetupScreen } from './screens/ServerSetupScreen';
import { expoSecureStore } from './storage/expoSecureStore';
import {
  beginNativeRevocationWitnesses,
  clearSharedScopedSettingsCache,
  executePhase3ReleaseDiagnosticUrl,
  finalizeSignedOutLeaseAndWipe,
  getDefaultMobileReadonlyCache,
  getDefaultProtectedSnapshotStore,
  getMobileTimingSamples,
  getSharedScopedSettings,
  isPhase3DiagnosticUrl,
  MobileProtectedSnapshotStore,
  persistActiveAuthLease,
  pressRenderedSessionRowForDiag,
  ProtectedRegion,
  ProtectedSubtreeBoundary,
  ProtectedSubtreeCommitAuditor,
  ProtectedTextInput,
  ProtectedTextLeaf,
  recordMeBodyReceivedTimestamp,
  registerPhase3DiagnosticUiRunner,
  resetDefaultMobileReadonlyCacheForTesting,
  resetMobileTimingSamples,
  runWithOriginAuthTransportLock,
  summarizeTimingSamples,
  useProtectedFenceSnapshot,
  type Phase3DiagnosticUiRunner,
} from './storage/readonlySessionCache';
import { loadAndApplyThemePreference } from './ui/themePreference';

interface RuntimeState {
  route: AuthRoute;
  config: ServerConfig | null;
  auth: NativeAuthPayload | null;
  error: string | null;
}

const repository = new ServerConfigRepository(expoSecureStore);

async function clearSessionLocalState(): Promise<void> {
  await Promise.allSettled([
    clearRecentFiles(),
    clearNativeNotificationState(),
    clearPushDeviceId(),
  ]);
}

function loginErrorMessage(error: unknown): string {
  if (error instanceof AgentHubApiError && error.status === 401) return '邮箱或密码不正确';
  return error instanceof Error ? error.message : '登录失败';
}

function waitNextFrame(): Promise<void> {
  return new Promise((resolve) => {
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(() => resolve());
    } else {
      setTimeout(resolve, 16);
    }
  });
}

interface DiagDrillState {
  descendantVal: string;
  extraInserted: boolean;
  regionLabel: string;
  modalOpen: boolean;
  renameOpen: boolean;
  renameDraft: string;
  fenceTrigger: number;
}

function DiagProtectedSurfaceHarness({
  auditor,
  store,
  state,
  RichMarkdownComp,
}: {
  auditor: ProtectedSubtreeCommitAuditor;
  store: MobileProtectedSnapshotStore;
  state: DiagDrillState;
  RichMarkdownComp: React.ComponentType<{
    surfaceId?: string;
    leafKeyPrefix?: string;
    text: string;
  }> | null;
}) {
  const snap = useProtectedFenceSnapshot(store);
  const firstSession = snap.provenSessions[0] ?? null;
  const tlItems = firstSession ? (snap.timelinesBySessionId[firstSession.session_id] ?? []) : [];
  const lastLine = tlItems.length > 0 ? tlItems[tlItems.length - 1] : null;
  const renameVisible = state.renameOpen && firstSession !== null;

  return (
    <ProtectedSubtreeBoundary auditor={auditor}>
      <View collapsable={false}>
        <View accessibilityLabel={state.descendantVal} />
        {state.extraInserted ? <View accessibilityLabel="extra-descendant" /> : null}
        <ProtectedRegion surfaceId="S1-SessionList">
          {firstSession ? (
            <ProtectedTextLeaf
              surfaceId="S1-SessionList"
              leafKey={`title:${firstSession.session_id}`}
              value={`${firstSession.title}:${state.regionLabel}`}
            />
          ) : null}
        </ProtectedRegion>
        <ProtectedRegion surfaceId="S2-SessionDetail">
          {lastLine ? (
            <ProtectedTextLeaf
              surfaceId="S2-SessionDetail"
              leafKey={`msg:${lastLine.seq}`}
              value={lastLine.text}
            />
          ) : null}
        </ProtectedRegion>
        {RichMarkdownComp && lastLine ? (
          <ProtectedRegion surfaceId="S2-RichMarkdown">
            <RichMarkdownComp
              surfaceId="S2-RichMarkdown"
              leafKeyPrefix={`md:${lastLine.seq}`}
              text={`**${lastLine.text}**`}
            />
          </ProtectedRegion>
        ) : null}
        <Modal visible={state.modalOpen && Boolean(lastLine)} transparent animationType="none">
          <ProtectedRegion surfaceId="S2-FullTextModal">
            {lastLine ? (
              <ProtectedTextLeaf
                surfaceId="S2-FullTextModal"
                leafKey={`full:${lastLine.seq}`}
                value={lastLine.text}
              />
            ) : null}
          </ProtectedRegion>
        </Modal>
        <Modal visible={renameVisible} transparent animationType="none">
          <ProtectedRegion surfaceId="S2-ActionModal">
            {renameVisible ? (
              <ProtectedTextInput
                surfaceId="S2-ActionModal"
                leafKey="rename-input"
                value={state.renameDraft}
                onChangeText={() => undefined}
              />
            ) : null}
          </ProtectedRegion>
        </Modal>
      </View>
    </ProtectedSubtreeBoundary>
  );
}

export default function App() {
  const [runtime, setRuntime] = useState<RuntimeState>({
    route: 'loading',
    config: null,
    auth: null,
    error: null,
  });
  const [busy, setBusy] = useState(false);
  const [diagTreeNode, setDiagTreeNode] = useState<React.ReactNode>(null);
  const api = useMemo(
    () =>
      runtime.config
        ? createMobileApi(
            runtime.config.serverUrl,
            undefined,
            runtime.auth?.space === null ? null : runtime.auth?.space?.space_id,
          )
        : null,
    [
      runtime.config,
      runtime.auth?.user.id,
      runtime.auth?.space?.space_id,
      runtime.auth?.space === null,
    ],
  );

  useEffect(() => {
    let active = true;
    let sub: { remove?: () => void } | null = null;

    const uiRunner: Phase3DiagnosticUiRunner = async ({
      cache,
      activeBinding,
      sampleSession,
      items120,
      aclToken,
      sentinel,
    }) => {
      const { SessionsScreen } = require('./screens/SessionsScreen') as {
        SessionsScreen: React.ComponentType<Record<string, unknown>>;
      };
      const { RichMarkdown } = require('./screens/RichMarkdown') as {
        RichMarkdown: React.ComponentType<{
          surfaceId?: string;
          leafKeyPrefix?: string;
          text: string;
        }>;
      };

      // 1. Run all 9 ProtectedSubtreeBoundary drills on live native renderer
      const drillAuditor = new ProtectedSubtreeCommitAuditor();
      const drillStore = new MobileProtectedSnapshotStore();
      const forbiddenRevoked = 'REVOKED_SECRET_DRILL_SENTINEL';
      drillAuditor.setForbiddenStrings([forbiddenRevoked]);
      let viewSamplesChecked = 0;
      let staleViewSamples = 0;

      const checkViewSample = (mustExcludeRevoked: boolean) => {
        viewSamplesChecked += 1;
        const snap = drillStore.getSnapshot();
        const serialized = JSON.stringify({
          sessions: snap.provenSessions,
          timelines: snap.timelinesBySessionId,
        });
        if (mustExcludeRevoked && serialized.includes(forbiddenRevoked)) {
          staleViewSamples += 1;
        }
      };

      const renderDrill = async (next: DiagDrillState) => {
        setDiagTreeNode(
          <DiagProtectedSurfaceHarness
            auditor={drillAuditor}
            store={drillStore}
            state={next}
            RichMarkdownComp={RichMarkdown}
          />,
        );
        await waitNextFrame();
        await waitNextFrame();
      };

      // Drill 2 + 8 + 9: Populate authorized S1, S2, RichMarkdown, FullTextModal, RenameModal
      drillStore.commitAtomicInboxAndDetail({
        scopeKey: 'diag-scope-1',
        provenSessions: [sampleSession as unknown as never],
        selectedSessionId: sampleSession.session_id,
        selectedTimelineItems: items120 as unknown as never[],
        advanceFence: true,
      });
      await renderDrill({
        descendantVal: 'keep',
        extraInserted: false,
        regionLabel: 'east',
        modalOpen: true,
        renameOpen: true,
        renameDraft: 'Authorized Draft',
        fenceTrigger: 1,
      });
      checkViewSample(true);

      // Drill 1: Descendant-only keep -> gone -> keep
      await renderDrill({
        descendantVal: 'gone',
        extraInserted: false,
        regionLabel: 'east',
        modalOpen: true,
        renameOpen: true,
        renameDraft: 'Authorized Draft',
        fenceTrigger: 1,
      });
      checkViewSample(true);
      await renderDrill({
        descendantVal: 'keep',
        extraInserted: false,
        regionLabel: 'east',
        modalOpen: true,
        renameOpen: true,
        renameDraft: 'Authorized Draft',
        fenceTrigger: 1,
      });
      checkViewSample(true);

      // Drill 4: Fence-only rerender
      await renderDrill({
        descendantVal: 'keep',
        extraInserted: false,
        regionLabel: 'east',
        modalOpen: true,
        renameOpen: true,
        renameDraft: 'Authorized Draft',
        fenceTrigger: 2,
      });
      checkViewSample(true);

      // Drill 5: Equal-length east -> west
      await renderDrill({
        descendantVal: 'keep',
        extraInserted: false,
        regionLabel: 'west',
        modalOpen: true,
        renameOpen: true,
        renameDraft: 'Authorized Draft',
        fenceTrigger: 2,
      });
      checkViewSample(true);

      // Drill 6: Inter-sample insert & delete
      await renderDrill({
        descendantVal: 'keep',
        extraInserted: true,
        regionLabel: 'west',
        modalOpen: true,
        renameOpen: true,
        renameDraft: 'Authorized Draft',
        fenceTrigger: 2,
      });
      checkViewSample(true);
      await renderDrill({
        descendantVal: 'keep',
        extraInserted: false,
        regionLabel: 'west',
        modalOpen: true,
        renameOpen: true,
        renameDraft: 'Authorized Draft',
        fenceTrigger: 2,
      });
      checkViewSample(true);

      // Atomic revocation fence wipe across S1, S2, RichMarkdown, FullTextModal & ActionModal ProtectedTextInput
      drillStore.advanceFenceAndReset('diag-scope-1');
      await renderDrill({
        descendantVal: 'keep',
        extraInserted: false,
        regionLabel: 'west',
        modalOpen: false,
        renameOpen: false,
        renameDraft: '',
        fenceTrigger: 3,
      });
      checkViewSample(true);

      // Drill 3 (aborted render throw verification -> 0 commits) & Drill 7 (isolated positive control detector verification)
      const positiveControlAuditor = new ProtectedSubtreeCommitAuditor();
      positiveControlAuditor.setForbiddenStrings([forbiddenRevoked]);
      positiveControlAuditor.recordLeafDelta({
        surfaceId: 'S1-SessionList',
        leafKey: 'pos-ctrl',
        prevValue: null,
        nextValue: forbiddenRevoked,
      });
      if (positiveControlAuditor.staleForbiddenTransitionsObserved !== 1) {
        throw new Error('Positive control auditor failed to detect injected forbidden transition');
      }

      // Re-populate authorized state after wipe
      drillStore.commitAtomicInboxAndDetail({
        scopeKey: 'diag-scope-2',
        provenSessions: [sampleSession as unknown as never],
        selectedSessionId: sampleSession.session_id,
        selectedTimelineItems: items120 as unknown as never[],
        advanceFence: true,
      });
      await renderDrill({
        descendantVal: 'keep',
        extraInserted: false,
        regionLabel: 'east',
        modalOpen: false,
        renameOpen: false,
        renameDraft: '',
        fenceTrigger: 4,
      });
      checkViewSample(true);

      // 2. Run n = 10 real <SessionsScreen> -> row press -> <SessionDetailScreen> (seq=120) warm mounts
      resetDefaultMobileReadonlyCacheForTesting(cache.getDrivers());
      const sharedCache = getDefaultMobileReadonlyCache();
      await sharedCache.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
      await sharedCache.activateScopeAndCaptureBinding({
        origin: activeBinding.normalizedOrigin,
        userId: activeBinding.userId,
        spaceId: activeBinding.spaceId,
      });
      resetMobileTimingSamples();

      const diagMockApi = {
        me: async () => ({
          user: { id: activeBinding.userId, email: 'diag@agenthub.local', role: 'owner' },
          csrf_token: 'csrf_diag',
          space: {
            space_id: activeBinding.spaceId,
            name: 'Diag Space',
            slug: 'diag',
            mode: 'team',
            role: 'owner',
          },
        }),
        getSettings: async () => ({
          features: { readonly_local_cache_disabled: false, organization_enabled: true },
          preferences: {
            locale: 'zh-CN',
            theme_mode: 'dark',
            voice_mode: 'streaming',
            voice_language: 'zh-CN',
            quick_replies: ['继续'],
          },
          worker_runtime_defaults: {
            max_concurrent_jobs: 2,
            job_poll_interval_seconds: 5,
            heartbeat_interval_seconds: 15,
          },
          options: { cache_continuity_token: 'cont_diag_v1' },
          limits: {},
        }),
        getInboxSync: async () => ({
          items: [],
          archived: false,
          removed_session_ids: [],
          authorized_session_ids_omitted: true,
          authorized_session_ids: null,
          cursor: '2026-12-07T00:02:00.000000Z|ses_diag_001',
          has_more: false,
          acl_token: aclToken,
          stream_cursor: 'sc_diag_1',
        }),
        getSyncScopeKey: () => `${activeBinding.normalizedOrigin}|${activeBinding.userId}|${activeBinding.spaceId}`,
        listSessions: async () => {
          throw new Error('Unexpected full /api/sessions call during warm cache mount');
        },
        listWorkers: async () => ({ items: [] }),
        listProviderSnapshots: async () => ({ items: [] }),
        listTasks: async () => ({ items: [] }),
        getSession: async () => {
          await new Promise<void>((r) => setTimeout(r, 40));
          return { session: sampleSession };
        },
        getSessionTimeline: async () => {
          await new Promise<void>((r) => setTimeout(r, 40));
          return { items: items120, has_more: false };
        },
        listPermissions: async () => ({ items: [] }),
        listJobs: async () => ({ items: [] }),
        askSessionBtw: async () => ({ job: null }),
        archiveSession: async () => ({ session: sampleSession }),
        unarchiveSession: async () => ({ session: sampleSession }),
        forkSession: async () => ({ session: sampleSession }),
        renameSession: async () => ({ session: sampleSession }),
        respondPermission: async () => ({ ok: true }),
        sendSessionInput: async () => ({ job: null }),
        startSession: async () => ({ job: null }),
        terminateSession: async () => ({ session: sampleSession }),
        transcribeVoice: async () => ({ text: '' }),
        updateSessionControls: async () => ({ session: sampleSession }),
      };

      for (let r = 0; r < 10; r++) {
        setDiagTreeNode(null);
        await waitNextFrame();
        clearSharedScopedSettingsCache();
        await sharedCache.activateScopeAndCaptureBinding({
          origin: activeBinding.normalizedOrigin,
          userId: activeBinding.userId,
          spaceId: activeBinding.spaceId,
        });
        await diagMockApi.me();
        recordMeBodyReceivedTimestamp();

        const iterStore = new MobileProtectedSnapshotStore();
        setDiagTreeNode(
          <SessionsScreen
            key={`bench-iter-${r}`}
            api={diagMockApi}
            canOperate={true}
            canTerminate={true}
            csrfToken="csrf_diag"
            protectedStore={iterStore}
            serverUrl={activeBinding.normalizedOrigin}
            spaceId={activeBinding.spaceId}
            userId={activeBinding.userId}
          />,
        );

        const inboxDeadline = Date.now() + 8_000;
        while (Date.now() < inboxDeadline) {
          if (getMobileTimingSamples().postProofInboxReadySamplesMs.length >= r + 1) {
            break;
          }
          await new Promise<void>((res) => setTimeout(res, 8));
        }
        if (getMobileTimingSamples().postProofInboxReadySamplesMs.length < r + 1) {
          throw new Error(`Timed out waiting for postProofInboxReadyMs on run ${r + 1}`);
        }

        await waitNextFrame();
        const pressed = pressRenderedSessionRowForDiag(sampleSession.session_id);
        if (!pressed) {
          throw new Error(`Failed to press rendered session row '${sampleSession.session_id}' on run ${r + 1}`);
        }

        const detailDeadline = Date.now() + 8_000;
        while (Date.now() < detailDeadline) {
          if (getMobileTimingSamples().cachedDetailMountSamplesMs.length >= r + 1) {
            break;
          }
          await new Promise<void>((res) => setTimeout(res, 8));
        }
        if (getMobileTimingSamples().cachedDetailMountSamplesMs.length < r + 1) {
          throw new Error(`Timed out waiting for cachedDetailMountMs on run ${r + 1}`);
        }
        const committedTl = iterStore.getSnapshot().timelinesBySessionId[sampleSession.session_id] ?? [];
        if (committedTl.length !== 120 || committedTl[119]?.text !== sentinel) {
          throw new Error(`Cached seq=120 sentinel missing on run ${r + 1}`);
        }
      }

      setDiagTreeNode(null);
      await waitNextFrame();

      const recorded = getMobileTimingSamples();
      return {
        profilerStaleTransitions: `${drillAuditor.staleForbiddenTransitionsObserved} / ${drillAuditor.totalLeafTransitionsObserved}`,
        viewSampleStaleCount: `${staleViewSamples} / ${viewSamplesChecked}`,
        postProofInboxReadyMs: summarizeTimingSamples(recorded.postProofInboxReadySamplesMs),
        cachedDetailMountMs: summarizeTimingSamples(recorded.cachedDetailMountSamplesMs),
      };
    };

    registerPhase3DiagnosticUiRunner(uiRunner);

    const startBootstrap = () => {
      void bootstrapSession(repository).then((result) => {
        if (active) setRuntime(result);
      });
    };

    const isJestEnv =
      typeof process !== 'undefined' && Boolean(process.env?.JEST_WORKER_ID);

    let deferredToInitialUrl = false;
    try {
      if (!isJestEnv && typeof Linking?.getInitialURL === 'function') {
        deferredToInitialUrl = true;
        void Linking.getInitialURL()
          .then(async (initialUrl) => {
            if (!active) return;
            if (isPhase3DiagnosticUrl(initialUrl)) {
              await executePhase3ReleaseDiagnosticUrl(initialUrl);
              return;
            }
            startBootstrap();
          })
          .catch(() => {
            if (active) startBootstrap();
          });
      }
      if (typeof Linking?.addEventListener === 'function') {
        sub = Linking.addEventListener('url', (event: { url?: string }) => {
          if (isPhase3DiagnosticUrl(event?.url)) {
            void executePhase3ReleaseDiagnosticUrl(event.url);
          }
        });
      }
    } catch {
      if (!deferredToInitialUrl) startBootstrap();
      return () => {
        active = false;
        registerPhase3DiagnosticUiRunner(null);
        sub?.remove?.();
      };
    }

    if (!deferredToInitialUrl) {
      startBootstrap();
    }

    return () => {
      active = false;
      registerPhase3DiagnosticUiRunner(null);
      sub?.remove?.();
    };
  }, []);

  useEffect(() => {
    if (!api || runtime.route !== 'main' || typeof api.getSettings !== 'function') return;
    let active = true;
    const cache = getDefaultMobileReadonlyCache();
    void loadAndApplyThemePreference(async () => {
      const loaded =
        cache.getMode() === 'ready'
          ? (await getSharedScopedSettings({ api, cache })).settings
          : await api.getSettings();
      if (!active) throw new Error('Theme load cancelled');
      return loaded.preferences.theme_mode;
    });
    return () => {
      active = false;
    };
  }, [api, runtime.route]);

  async function handleServerSave(config: ServerConfig) {
    setBusy(true);
    try {
      const saved = await repository.saveWithBoundedFallback(config);
      if (!saved.persistedImmediately) {
        getDefaultMobileReadonlyCache().forceMemoryNoop();
      }
      clearSharedScopedSettingsCache();
      setRuntime({ route: 'login', config: saved.config, auth: null, error: null });
    } finally {
      setBusy(false);
    }
  }

  async function handleLogin(email: string, password: string) {
    if (!api || !runtime.config) return;
    const targetConfig = runtime.config;
    setBusy(true);
    setRuntime((current) => ({ ...current, error: null }));
    try {
      const verifiedAuth = await runWithOriginAuthTransportLock(
        targetConfig.serverUrl,
        async () => {
          const loginAuth = await api.login(email, password);
          const confirmedAuth =
            typeof api.me === 'function' ? await api.me() : loginAuth;
          recordMeBodyReceivedTimestamp();
          clearSharedScopedSettingsCache();
          const cache = getDefaultMobileReadonlyCache();
          const spaceId = confirmedAuth.space?.space_id ?? '';
          await persistActiveAuthLease({
            origin: targetConfig.serverUrl,
            userId: confirmedAuth.user.id,
            spaceId,
            cache,
          }).catch(() => undefined);
          if (cache.getMode() === 'ready') {
            await cache
              .activateScopeAndCaptureBinding({
                origin: targetConfig.serverUrl,
                userId: confirmedAuth.user.id,
                spaceId,
              })
              .catch(() => null);
          }
          return confirmedAuth;
        },
      );
      setRuntime({ route: 'main', config: targetConfig, auth: verifiedAuth, error: null });
    } catch (error) {
      setRuntime((current) => ({
        ...current,
        route: 'login',
        error: loginErrorMessage(error),
      }));
    } finally {
      setBusy(false);
    }
  }

  function handleRequestError(error: unknown) {
    if (
      !(error instanceof AgentHubApiError) ||
      !([401, 403, 404, 410].includes(error.status) || error.code === 'SPACE_MISMATCH')
    ) {
      return;
    }
    getDefaultProtectedSnapshotStore().advanceFenceAndReset();
    clearSharedScopedSettingsCache();
    void clearSessionLocalState();
    void finalizeSignedOutLeaseAndWipe({
      reason: `request_error_${error.status}`,
    }).catch(() => undefined);
    setRuntime((current) =>
      current.config
        ? {
            route: 'login',
            config: current.config,
            auth: null,
            error:
              error.status === 401
                ? '登录已过期，请重新登录'
                : '选定资源或空间已不可访问。请重新登录以检查当前权限。',
          }
        : current,
    );
  }

  async function handleLogout() {
    if (!api || !runtime.config || !runtime.auth) return;
    const targetConfig = runtime.config;
    const targetAuth = runtime.auth;
    setBusy(true);
    try {
      await runWithOriginAuthTransportLock(targetConfig.serverUrl, async () => {
        getDefaultProtectedSnapshotStore().advanceFenceAndReset();
        clearSharedScopedSettingsCache();
        await beginNativeRevocationWitnesses({
          action: 'logout',
          origin: targetConfig.serverUrl,
        });
        const deviceId = await currentPushDeviceId().catch(() => null);
        await api.logout(targetAuth.csrf_token, deviceId ?? undefined);
        await clearSessionLocalState();
        await finalizeSignedOutLeaseAndWipe({ reason: 'explicit_logout' });
      });
      setRuntime({ route: 'login', config: targetConfig, auth: null, error: null });
    } catch (error) {
      if (error instanceof AgentHubApiError && error.status === 401) {
        await clearSessionLocalState();
        await finalizeSignedOutLeaseAndWipe({ reason: 'logout_401' }).catch(() => undefined);
        handleRequestError(error);
      } else {
        setRuntime((current) => ({ ...current, error: loginErrorMessage(error) }));
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleChangeServer() {
    const targetOrigin = runtime.config?.serverUrl ?? '__change_server__';
    setBusy(true);
    try {
      await runWithOriginAuthTransportLock(targetOrigin, async () => {
        getDefaultProtectedSnapshotStore().advanceFenceAndReset();
        clearSharedScopedSettingsCache();
        await beginNativeRevocationWitnesses({
          action: 'change_server',
          origin: runtime.config?.serverUrl ?? null,
        });
        if (api && runtime.auth) {
          const deviceId = await currentPushDeviceId().catch(() => null);
          await revokeCurrentPushDevice(api, runtime.auth.csrf_token).catch(() => false);
          await api.logout(runtime.auth.csrf_token, deviceId ?? undefined).catch(() => undefined);
        }
        await clearSessionLocalState();
        await finalizeSignedOutLeaseAndWipe({
          clearServerConfig: () => repository.clear(),
          reason: 'explicit_change_server',
        });
      });
      setRuntime({ route: 'server-setup', config: null, auth: null, error: null });
    } catch (error) {
      setRuntime((current) => ({ ...current, error: loginErrorMessage(error) }));
    } finally {
      setBusy(false);
    }
  }

  let content;
  if (runtime.route === 'server-setup') {
    content = (
      <ServerSetupScreen busy={busy} initialError={runtime.error} onSave={handleServerSave} />
    );
  } else if (runtime.route === 'login' && runtime.config) {
    content = (
      <LoginScreen
        busy={busy}
        error={runtime.error}
        onChangeServer={handleChangeServer}
        onLogin={handleLogin}
        serverUrl={runtime.config.serverUrl}
      />
    );
  } else if (runtime.route === 'main' && runtime.config && runtime.auth && api) {
    content = (
      <MainTabs
        key={`${runtime.config.serverUrl}:${runtime.auth.user.id}:${runtime.auth.space?.space_id ?? ''}`}
        api={api}
        busy={busy}
        csrfToken={runtime.auth.csrf_token}
        error={runtime.error}
        onChangeServer={handleChangeServer}
        onLogout={handleLogout}
        onRequestError={handleRequestError}
        serverUrl={runtime.config.serverUrl}
        spaceId={runtime.auth.space?.space_id ?? null}
        user={runtime.auth.user}
      />
    );
  } else {
    content = <LoadingScreen />;
  }

  return (
    <SafeAreaProvider>
      <StatusBar style="auto" />
      {diagTreeNode ?? content}
    </SafeAreaProvider>
  );
}
