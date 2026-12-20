import { AgentHubApiError } from '@agenthub/client-core';
import type { ReactElement } from 'react';
import { AppState, type AppStateStatus } from 'react-native';
import {
  createMobileApi,
  type MobileApi,
  type NativeInboxSyncPayload,
  type NativeSessionSummary,
} from '../api/mobileApi';
import {
  consumeLastNotificationResponse,
  nativeNotificationsEnabled,
  retryStagedNotifications,
  subscribeToNotificationResponses,
} from '../notifications/nativeNotifications';
import { syncNotificationLedger } from '../notifications/notificationLedger';
import { registerCurrentPushDevice } from '../notifications/pushRegistration';
import { useNativeNotificationGuard } from '../notifications/useNativeNotificationGuard';
import { SessionsScreen } from './SessionsScreen';

jest.mock('@expo/vector-icons', () => ({ Ionicons: () => null }));
jest.mock('expo-clipboard', () => ({ setStringAsync: jest.fn(async () => undefined) }));
jest.mock('expo-audio', () => ({
  useAudioPlayer: () => ({ pause: jest.fn(), play: jest.fn(), seekTo: jest.fn() }),
  useAudioPlayerStatus: () => ({ currentTime: 0, duration: 0, playing: false }),
}));
jest.mock('expo-video', () => ({ VideoView: () => null, useVideoPlayer: () => ({}) }));
jest.mock('expo-file-system/legacy', () => ({
  cacheDirectory: 'file:///cache/',
  deleteAsync: jest.fn(async () => undefined),
  downloadAsync: jest.fn(async () => ({ uri: 'file:///cache/download', status: 200, headers: {} })),
  writeAsStringAsync: jest.fn(async () => undefined),
  EncodingType: { Base64: 'base64' },
}));
jest.mock('expo-sharing', () => ({
  isAvailableAsync: jest.fn(async () => true),
  shareAsync: jest.fn(async () => undefined),
}));
jest.mock('expo-secure-store', () => ({
  getItemAsync: jest.fn(async () => null),
  setItemAsync: jest.fn(async () => undefined),
}));
jest.mock('./nativeSessionFilePicker', () => ({ pickSessionFile: jest.fn() }));
jest.mock('./useNativeVoiceRecorder', () => ({
  useNativeVoiceRecorder: () => ({
    durationMillis: 0,
    isRecording: false,
    startRecording: jest.fn(async () => undefined),
    stopRecording: jest.fn(async () => null),
  }),
}));
jest.mock('react-native-safe-area-context', () => {
  const React = jest.requireActual('react');
  const { View } = jest.requireActual('react-native');
  return {
    SafeAreaProvider: ({ children }: { children: unknown }) => children,
    SafeAreaView: ({ children, style }: { children: unknown; style?: unknown }) =>
      React.createElement(View, { style }, children),
    useSafeAreaInsets: () => ({ top: 0, right: 0, bottom: 0, left: 0 }),
  };
});

jest.mock('../notifications/nativeNotifications', () => ({
  consumeLastNotificationResponse: jest.fn(),
  deliverClaimedNotification: jest.fn(),
  deliverNewNotifications: jest.fn(),
  confirmStagedNotification: jest.fn(),
  discardStagedNotification: jest.fn(),
  enableNativeNotifications: jest.fn(),
  nativeNotificationsEnabled: jest.fn(),
  retryStagedNotifications: jest.fn(),
  stageNotification: jest.fn(),
  subscribeToNotificationResponses: jest.fn(),
}));
jest.mock('../notifications/notificationLedger', () => ({ syncNotificationLedger: jest.fn() }));
jest.mock('../notifications/pushRegistration', () => ({ registerCurrentPushDevice: jest.fn() }));

const { act, create } = jest.requireActual('react-test-renderer') as {
  act(callback: () => void | Promise<void>): void | Promise<void>;
  create(element: ReactElement): {
    root: {
      findAllByProps(props: Record<string, unknown>): Array<{ props: Record<string, unknown> }>;
      findAllByType(type: unknown): Array<{ props: Record<string, unknown> }>;
      findByProps(props: Record<string, unknown>): { props: Record<string, unknown> };
    };
    update(element: ReactElement): void;
    unmount(): void;
  };
};

function makeSession(overrides: Partial<NativeSessionSummary> = {}): NativeSessionSummary {
  return {
    session_id: 'sess-1',
    title: 'Primary Session 1',
    backend: 'codex',
    worker_id: 'win-pj-redmi',
    session_role: 'primary',
    parent_session_id: null,
    status: 'ready',
    last_activity_at: '2026-12-06T01:00:00Z',
    updated_at: '2026-12-06T01:00:00Z',
    project_name: 'AgentHub-OSS',
    workspace_root: 'E:/Work/AgentHub-OSS',
    activity_summary: 'Ready',
    ...overrides,
  };
}

function makeBaseSessionsApi(overrides: Record<string, unknown> = {}) {
  return {
    askSessionBtw: jest.fn(),
    archiveSession: jest.fn(),
    forkSession: jest.fn(),
    getSession: jest.fn(async (sessionId: string) => ({ session: makeSession({ session_id: sessionId }) })),
    getSessionTimeline: jest.fn(async () => ({ items: [], has_more: false })),
    getSettings: jest.fn(async () => ({
      preferences: { quick_replies: [], voice_language: 'zh-CN' },
    })),
    listJobs: jest.fn(async () => ({ items: [] })),
    listPermissions: jest.fn(async () => ({ items: [] })),
    listProviderSnapshots: jest.fn(async () => ({ items: [] })),
    listSessions: jest.fn(async () => ({ items: [] })),
    listTasks: jest.fn(async () => ({ items: [] })),
    listWorkers: jest.fn(async () => ({ items: [] })),
    respondPermission: jest.fn(),
    renameSession: jest.fn(),
    sendSessionInput: jest.fn(),
    startSession: jest.fn(),
    transcribeVoice: jest.fn(),
    terminateSession: jest.fn(),
    unarchiveSession: jest.fn(),
    updateSessionControls: jest.fn(),
    ...overrides,
  };
}

async function flushMicrotasks() {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
  }
}

describe('Phase 1 Mobile Native Background Guard & Inbox Sync', () => {
  const originalCurrentState = AppState.currentState;

  beforeEach(() => {
    jest.clearAllMocks();
    Object.defineProperty(AppState, 'currentState', {
      configurable: true,
      writable: true,
      value: 'active',
    });
    jest.mocked(nativeNotificationsEnabled).mockResolvedValue(true);
    jest.mocked(retryStagedNotifications).mockResolvedValue(0);
    jest.mocked(consumeLastNotificationResponse).mockResolvedValue(null);
    jest.mocked(syncNotificationLedger).mockResolvedValue({ available: true, pendingCount: 1 });
    jest.mocked(registerCurrentPushDevice).mockResolvedValue(true);
    jest.mocked(subscribeToNotificationResponses).mockReturnValue(() => undefined);
  });

  afterEach(() => {
    jest.restoreAllMocks();
    jest.useRealTimers();
    Object.defineProperty(AppState, 'currentState', {
      configurable: true,
      writable: true,
      value: originalCurrentState,
    });
  });

  it('pauses useNativeNotificationGuard polling in background (0 interval polls over 90s) and triggers at most 1 silent catch-up on active transition', async () => {
    jest.useFakeTimers();
    let appStateListener: ((state: AppStateStatus) => void) | null = null;
    const addListenerSpy = jest.spyOn(AppState, 'addEventListener').mockImplementation(((_type: string, listener: (state: AppStateStatus) => void) => {
      appStateListener = listener;
      return { remove: jest.fn() };
    }) as never);

    Object.defineProperty(AppState, 'currentState', {
      configurable: true,
      writable: true,
      value: 'background',
    });

    const onError = jest.fn();
    const notifApi = {
      listNotifications: jest.fn(),
      markNotificationDelivered: jest.fn(),
      listPermissions: jest.fn(async () => ({ items: [] })),
      listJobs: jest.fn(async () => ({ items: [] })),
      markNotificationRead: jest.fn(),
      upsertPushDevice: jest.fn(),
      revokePushDevice: jest.fn(),
    } as unknown as MobileApi;

    function Probe() {
      useNativeNotificationGuard(notifApi, 'csrf-tok', onError);
      return null;
    }

    let renderer!: ReturnType<typeof create>;
    await act(async () => {
      renderer = create(<Probe />);
      await flushMicrotasks();
    });

    // Mounted in background -> 0 polls at mount and 0 interval polls over 90s
    expect(syncNotificationLedger).toHaveBeenCalledTimes(0);
    for (let tick = 0; tick < 3; tick += 1) {
      await act(async () => {
        jest.advanceTimersByTime(30_000);
        await flushMicrotasks();
      });
    }
    expect(syncNotificationLedger).toHaveBeenCalledTimes(0);

    // Transition background -> active with transient network failure: exactly 1 catch-up poll, error swallowed silently
    jest.mocked(syncNotificationLedger).mockRejectedValueOnce(new Error('transient offline wake error'));
    await act(async () => {
      Object.defineProperty(AppState, 'currentState', { configurable: true, writable: true, value: 'active' });
      appStateListener?.('active');
      await flushMicrotasks();
    });
    expect(syncNotificationLedger).toHaveBeenCalledTimes(1);
    expect(onError).not.toHaveBeenCalled();

    // Transition active -> background -> active with 401 auth error: still propagated to onError
    await act(async () => {
      Object.defineProperty(AppState, 'currentState', { configurable: true, writable: true, value: 'background' });
      appStateListener?.('background');
      await flushMicrotasks();
    });
    const authErr = new AgentHubApiError({ status: 401, code: 'AUTH_REQUIRED', message: 'Unauthorized' });
    jest.mocked(syncNotificationLedger).mockRejectedValueOnce(authErr);
    await act(async () => {
      Object.defineProperty(AppState, 'currentState', { configurable: true, writable: true, value: 'active' });
      appStateListener?.('active');
      await flushMicrotasks();
    });
    expect(syncNotificationLedger).toHaveBeenCalledTimes(2);
    expect(onError).toHaveBeenCalledWith(authErr);

    await act(async () => {
      renderer.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it('wires createMobileApi.getInboxSync to GET /api/sync/inbox with archived, cursor, and limit parameters', async () => {
    const requestedUrls: string[] = [];
    const api = createMobileApi(
      'https://hub.example.com',
      async (input) => {
        requestedUrls.push(String(input));
        return new Response(
          JSON.stringify({
            archived: true,
            cursor: '2026-12-06T01:00:00Z|sess-1',
            has_more: false,
            items: [],
            removed_session_ids: [],
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        );
      },
      'space-alpha',
    );

    const out = await api.getInboxSync({ archived: true, cursor: '2026-12-06T00:00:00Z|sess-0', limit: 200 });
    expect(out.has_more).toBe(false);
    await api.listSessions({ archived: true, include_subagents: true });
    expect(requestedUrls).toEqual([
      'https://hub.example.com/api/sync/inbox?archived=true&cursor=2026-12-06T00%3A00%3A00Z%7Csess-0&limit=200',
      'https://hub.example.com/api/sessions?archived=true&include_subagents=true',
    ]);
  });

  // The first SessionsScreen render also loads the native dependencies on a
  // cold Jest worker. Keep poll cadence assertions on the fake clock.
  it('drains dual-server /api/sync/inbox pages, reconciles tombstones + revocations + newly-granted older sessions, isolates scope cursors, and falls back only on 404/405/501', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    let phase: 'bootstrap' | 'legacy_delta' | 'revocation_and_grant' = 'bootstrap';
    const seenCursors: Array<string | undefined> = [];

    const getInboxSync = jest.fn(async (input?: { archived?: boolean; cursor?: string }): Promise<NativeInboxSyncPayload> => {
      seenCursors.push(input?.cursor);
      if (phase === 'bootstrap') {
        // Page 1: empty archive-filtered page with has_more: true
        if (!input?.cursor) {
          return {
            archived: false,
            cursor: '2026-12-06T01:00:00Z|sess-skip',
            has_more: true,
            items: [],
            removed_session_ids: [],
            authorized_session_ids: ['sess-1', 'sess-2'],
          };
        }
        // Page 2: delivers sess-1 & sess-2 + child subagent
        return {
          archived: false,
          cursor: '2026-12-06T01:05:00Z|sess-2',
          has_more: false,
          items: [
            makeSession({ session_id: 'sess-1', title: 'Alpha Primary' }),
            makeSession({ session_id: 'sess-2', title: 'Beta Primary', updated_at: '2026-12-06T01:05:00Z' }),
            makeSession({
              session_id: 'sess-sub-1',
              title: 'Hidden Subagent',
              session_role: 'subagent',
              parent_session_id: 'sess-1',
            }),
          ],
          removed_session_ids: [],
          authorized_session_ids: ['sess-1', 'sess-2', 'sess-sub-1'],
        };
      }

      if (phase === 'legacy_delta') {
        // Legacy v1.4.1 server without `has_more`: removes sess-1 via tombstone and adds sess-3, then stops when cursor repeats
        if (input?.cursor === '2026-12-06T01:05:00Z|sess-2') {
          return {
            archived: false,
            cursor: '2026-12-06T01:10:00Z|sess-3',
            items: [makeSession({ session_id: 'sess-3', title: 'Gamma Legacy Delta', updated_at: '2026-12-06T01:10:00Z' })],
            removed_session_ids: ['sess-1'],
            authorized_session_ids: ['sess-2', 'sess-3', 'sess-sub-1'],
          };
        }
        return {
          archived: false,
          cursor: '2026-12-06T01:10:00Z|sess-3',
          items: [],
          removed_session_ids: [],
          authorized_session_ids: ['sess-2', 'sess-3', 'sess-sub-1'],
        };
      }

      // Phase 3: revokes sess-2 AND newly grants older sess-0
      if (input?.cursor) {
        return {
          archived: false,
          cursor: input.cursor,
          has_more: false,
          items: [],
          removed_session_ids: [],
          authorized_session_ids: ['sess-0-old', 'sess-3', 'sess-sub-1'],
        };
      }
      return {
        archived: false,
        cursor: '2026-12-06T01:10:00Z|sess-3',
        has_more: false,
        items: [
          makeSession({ session_id: 'sess-0-old', title: 'Newly Granted Old Session', updated_at: '2026-11-01T00:00:00Z' }),
          makeSession({ session_id: 'sess-3', title: 'Gamma Legacy Delta', updated_at: '2026-12-06T01:10:00Z' }),
        ],
        removed_session_ids: [],
        authorized_session_ids: ['sess-0-old', 'sess-3', 'sess-sub-1'],
      };
    });

    const listSessions = jest.fn(async () => ({ items: [] }));
    const onRequestError = jest.fn();
    const api = makeBaseSessionsApi({ getInboxSync, listSessions });

    let renderer!: ReturnType<typeof create>;
    await act(async () => {
      renderer = create(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onRequestError={onRequestError}
          serverUrl="https://hub.example.com"
          spaceId="space-1"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });

    expect(listSessions).not.toHaveBeenCalled();
    expect(seenCursors).toEqual([undefined, '2026-12-06T01:00:00Z|sess-skip']);
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Alpha Primary' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Beta Primary' })).not.toThrow();
    // Subagent stays filtered out of primary hierarchy view
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Hidden Subagent' })).toThrow();

    // Advance 15s foreground poll -> legacy delta removes Alpha Primary & adds Gamma Legacy Delta
    phase = 'legacy_delta';
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Alpha Primary' })).toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Gamma Legacy Delta' })).not.toThrow();
    expect(listSessions).not.toHaveBeenCalled();

    // Advance 15s foreground poll -> revokes Beta Primary and catches up Newly Granted Old Session
    phase = 'revocation_and_grant';
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Beta Primary' })).toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Newly Granted Old Session' })).not.toThrow();

    // Switch spaceId -> cursor resets cleanly to undefined without mixing space-1's cursor!
    seenCursors.length = 0;
    phase = 'bootstrap';
    await act(async () => {
      renderer.update(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onRequestError={onRequestError}
          serverUrl="https://hub.example.com"
          spaceId="space-2"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });
    expect(seenCursors[0]).toBeUndefined();

    // 404 fallback -> silently falls back to listSessions({ archived: false, include_subagents: true }) WITHOUT calling onRequestError
    const fallbackApi = makeBaseSessionsApi({
      getInboxSync: jest.fn(async () => {
        throw new AgentHubApiError({ status: 404, code: 'NOT_FOUND', message: 'Not Found' });
      }),
      listSessions: jest.fn(async () => ({ items: [makeSession({ session_id: 'sess-fallback', title: 'Fallback Session' })] })),
    });
    await act(async () => {
      renderer.update(<SessionsScreen api={fallbackApi as never} onRequestError={onRequestError} />);
      await flushMicrotasks();
    });
    expect(fallbackApi.listSessions).toHaveBeenCalledTimes(1);
    expect(fallbackApi.listSessions).toHaveBeenCalledWith({ archived: false, include_subagents: true });
    expect(onRequestError).not.toHaveBeenCalled();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Fallback Session' })).not.toThrow();

    // 403 error -> propagates immediately to onRequestError without falling back to listSessions
    const authFailError = new AgentHubApiError({ status: 403, code: 'FORBIDDEN', message: 'Revoked' });
    const forbiddenApi = makeBaseSessionsApi({
      getInboxSync: jest.fn(async () => {
        throw authFailError;
      }),
      listSessions: jest.fn(async () => ({ items: [makeSession()] })),
    });
    await act(async () => {
      renderer.update(<SessionsScreen api={forbiddenApi as never} onRequestError={onRequestError} />);
      await flushMicrotasks();
    });
    expect(forbiddenApi.listSessions).not.toHaveBeenCalled();
    expect(onRequestError).toHaveBeenCalledWith(authFailError);

    await act(async () => {
      renderer.unmount();
    });
    addListenerSpy.mockRestore();
  }, 90_000);

  it('drains >200 pages with final-page revocation filtering, retries transient 503 grant catch-up, and applies catch-up latest authorized_session_ids', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    let mode: 'drain_205' | 'catchup_503_then_latest_auth' = 'drain_205';
    let drainCallCount = 0;
    let failCatchUpOnce = true;
    const postDrainCursors: string[] = [];

    const getInboxSync = jest.fn(async (input?: { archived?: boolean; cursor?: string }): Promise<NativeInboxSyncPayload> => {
      if (mode === 'drain_205') {
        drainCallCount += 1;
        if (drainCallCount === 1) {
          return {
            archived: false,
            cursor: '2026-12-06T02:00:01Z|p-0001',
            has_more: true,
            items: [
              makeSession({ session_id: 'sess-keep', title: 'Keep Session' }),
              makeSession({ session_id: 'sess-revoked-later', title: 'Revoked On Page 205' }),
            ],
            removed_session_ids: [],
            authorized_session_ids: ['sess-keep', 'sess-revoked-later'],
          };
        }
        if (drainCallCount < 205) {
          return {
            archived: false,
            cursor: `2026-12-06T02:00:01Z|p-${String(drainCallCount).padStart(4, '0')}`,
            has_more: true,
            items: [],
            removed_session_ids: [],
            authorized_session_ids: ['sess-keep', 'sess-revoked-later'],
          };
        }
        return {
          archived: false,
          cursor: '2026-12-06T02:05:00Z|sess-p205',
          has_more: false,
          items: [makeSession({ session_id: 'sess-p205', title: 'Page 205 Session', updated_at: '2026-12-06T02:05:00Z' })],
          removed_session_ids: [],
          // Page 205 revokes sess-revoked-later!
          authorized_session_ids: ['sess-keep', 'sess-p205'],
        };
      }

      // catchup_503_then_latest_auth: delta revokes sess-p205 AND grants older sess-old-regranted; catch-up fails 503 once, then succeeds!
      const pollCursor = input?.cursor ?? '';
      postDrainCursors.push(pollCursor);
      if (pollCursor) {
        return {
          archived: false,
          cursor: pollCursor,
          has_more: false,
          items: [],
          removed_session_ids: [],
          authorized_session_ids: ['sess-keep', 'sess-old-regranted'],
        };
      }
      if (failCatchUpOnce) {
        failCatchUpOnce = false;
        throw new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
      }
      return {
        archived: false,
        cursor: '2026-12-06T02:05:00Z|sess-p205',
        has_more: false,
        items: [
          makeSession({ session_id: 'sess-old-regranted', title: 'Regranted Older Session', updated_at: '2026-11-01T00:00:00Z' }),
          makeSession({ session_id: 'sess-keep', title: 'Keep Session' }),
          // Even if catch-up payload contained sess-p205, catch-up's authorized_session_ids excludes sess-p205!
          makeSession({ session_id: 'sess-p205', title: 'Page 205 Session', updated_at: '2026-12-06T02:05:00Z' }),
        ],
        removed_session_ids: [],
        authorized_session_ids: ['sess-keep', 'sess-old-regranted'],
      };
    });

    const onRequestError = jest.fn();
    const api = makeBaseSessionsApi({
      getInboxSync,
      getSession: jest.fn(async (sessionId: string) => ({
        session: makeSession({
          session_id: sessionId,
          title: sessionId === 'sess-p205' ? 'Page 205 Session' : sessionId,
        }),
      })),
    });
    let renderer!: ReturnType<typeof create>;
    await act(async () => {
      renderer = create(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onRequestError={onRequestError}
          serverUrl="https://hub.example.com"
          spaceId="space-g1"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });

    expect(drainCallCount).toBe(205);
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Keep Session' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Page 205 Session' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Revoked On Page 205' })).toThrow();

    // Select 'Page 205 Session' so its detail view is open before Poll #1 revokes it!
    await act(async () => {
      const openP205 = renderer.root.findByProps({ accessibilityLabel: '打开会话 Page 205 Session' });
      (openP205.props.onPress as () => void)();
      await flushMicrotasks();
    });
    // While SessionDetailScreen is open, inbox list rows are replaced by the detail screen
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Keep Session' })).toThrow();

    // Poll #1 in catchup_503_then_latest_auth: delta revokes sess-p205 + grants sess-old-regranted, catch-up throws 503!
    // Must IMMEDIATELY clear selected detail view AND remove 'Page 205 Session' from rendered list while retaining retry obligation!
    mode = 'catchup_503_then_latest_auth';
    postDrainCursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(onRequestError).toHaveBeenCalledTimes(1);
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Keep Session' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Page 205 Session' })).toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Regranted Older Session' })).toThrow();

    // Poll #2: retries catch-up, hydrates Regranted Older Session, and keeps Page 205 Session evicted!
    postDrainCursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(postDrainCursors).toContain('');
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Regranted Older Session' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Page 205 Session' })).toThrow();

    // Poll #3: steady state -> 0 empty-cursor requests!
    postDrainCursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(postDrainCursors.filter((c) => !c)).toHaveLength(0);

    await act(async () => {
      renderer.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it('hydrates an older active session granted mid-bootstrap-drain, avoids redundant full scans once accounted for, and re-fetches on revoke -> re-grant without updated_at change', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const s01OlderGrant = makeSession({
      session_id: 'S01-older-grant',
      title: 'Mid-Bootstrap Older Grant',
      updated_at: '2026-12-01T00:00:00Z',
      last_activity_at: '2026-12-01T00:00:00Z',
    });
    const s10Mid = makeSession({
      session_id: 'S10',
      title: 'Bootstrap Page 1 S10',
      updated_at: '2026-12-05T00:00:00Z',
      last_activity_at: '2026-12-05T00:00:00Z',
    });
    const s20Tail = makeSession({
      session_id: 'S20',
      title: 'Bootstrap Page 2 S20',
      updated_at: '2026-12-06T00:00:00Z',
      last_activity_at: '2026-12-06T00:00:00Z',
    });

    let phase: 'bootstrap_mid_grant' | 'steady_state' | 'revoked' | 'regranted_same_ts' = 'bootstrap_mid_grant';
    let olderGrantedDuringBootstrap = false;
    const seenCursors: Array<string | undefined> = [];

    const getInboxSync = jest.fn(async (input?: { archived?: boolean; cursor?: string }): Promise<NativeInboxSyncPayload> => {
      seenCursors.push(input?.cursor);
      const cursor = input?.cursor ?? '';

      if (phase === 'bootstrap_mid_grant') {
        if (!cursor) {
          if (!olderGrantedDuringBootstrap) {
            // Page 1 of bootstrap: S01-older-grant NOT yet authorized; grant lands before Page 2!
            olderGrantedDuringBootstrap = true;
            return {
              archived: false,
              cursor: '2026-12-05T00:00:00Z|S10',
              has_more: true,
              items: [s10Mid],
              removed_session_ids: ['S99-archived'],
              authorized_session_ids: ['S10', 'S99-archived'],
            };
          }
          // Catch-up cursor="" page 1: S01-older-grant is now authorized and returned!
          return {
            archived: false,
            cursor: '2026-12-05T00:00:00Z|S10',
            has_more: true,
            items: [s01OlderGrant, s10Mid],
            removed_session_ids: ['S99-archived'],
            authorized_session_ids: ['S01-older-grant', 'S10', 'S20', 'S99-archived'],
          };
        }
        if (cursor === '2026-12-05T00:00:00Z|S10') {
          // Page 2: S01-older-grant appears in authorized_session_ids for the first time!
          return {
            archived: false,
            cursor: '2026-12-06T00:00:00Z|S20',
            has_more: false,
            items: [s20Tail],
            removed_session_ids: [],
            authorized_session_ids: ['S01-older-grant', 'S10', 'S20', 'S99-archived'],
          };
        }
      }

      if (phase === 'steady_state') {
        return {
          archived: false,
          cursor: cursor || '2026-12-06T00:00:00Z|S20',
          has_more: false,
          items: [],
          removed_session_ids: [],
          authorized_session_ids: ['S01-older-grant', 'S10', 'S20', 'S99-archived'],
        };
      }

      if (phase === 'revoked') {
        return {
          archived: false,
          cursor: cursor || '2026-12-06T00:00:00Z|S20',
          has_more: false,
          items: [],
          removed_session_ids: [],
          authorized_session_ids: ['S10', 'S20', 'S99-archived'],
        };
      }

      // regranted_same_ts: S01-older-grant re-added to authorized_session_ids with unchanged 2026-12-01 timestamp!
      if (cursor) {
        return {
          archived: false,
          cursor,
          has_more: false,
          items: [],
          removed_session_ids: [],
          authorized_session_ids: ['S01-older-grant', 'S10', 'S20', 'S99-archived'],
        };
      }
      return {
        archived: false,
        cursor: '2026-12-06T00:00:00Z|S20',
        has_more: false,
        items: [s01OlderGrant, s10Mid, s20Tail],
        removed_session_ids: ['S99-archived'],
        authorized_session_ids: ['S01-older-grant', 'S10', 'S20', 'S99-archived'],
      };
    });

    const onRequestError = jest.fn();
    const api = makeBaseSessionsApi({ getInboxSync });
    let renderer!: ReturnType<typeof create>;
    await act(async () => {
      renderer = create(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onRequestError={onRequestError}
          serverUrl="https://hub.example.com"
          spaceId="space-b4-race"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });

    // 1. Mid-bootstrap grant immediately caught up and rendered!
    expect(onRequestError).not.toHaveBeenCalled();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Mid-Bootstrap Older Grant' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Bootstrap Page 1 S10' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Bootstrap Page 2 S20' })).not.toThrow();
    expect(seenCursors).toEqual([
      undefined,
      '2026-12-05T00:00:00Z|S10',
      undefined,
      '2026-12-05T00:00:00Z|S10',
    ]);

    // 2. Next 3 polls in steady state use ONLY the tail cursor (0 redundant cursor="" scans even with S99-archived!)
    phase = 'steady_state';
    seenCursors.length = 0;
    for (let poll = 0; poll < 3; poll += 1) {
      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
    }
    expect(seenCursors).toEqual([
      '2026-12-06T00:00:00Z|S20',
      '2026-12-06T00:00:00Z|S20',
      '2026-12-06T00:00:00Z|S20',
    ]);

    // 3. Revoke S01-older-grant -> purged from UI AND removed from accounted set
    phase = 'revoked';
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Mid-Bootstrap Older Grant' })).toThrow();

    // 4. Re-grant S01-older-grant without updated_at change -> triggers cursor="" catch-up and re-hydrates S01-older-grant!
    phase = 'regranted_same_ts';
    seenCursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(seenCursors).toEqual(['2026-12-06T00:00:00Z|S20', undefined]);
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Mid-Bootstrap Older Grant' })).not.toThrow();

    await act(async () => {
      renderer.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it('revisits an archived ID after an observed revoke and mid-delta re-grant', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const firstTime = '2026-12-01T00:00:00.000Z';
    const changeTime = '2026-12-02T00:00:00.000Z';
    const laterTime = '2026-12-03T00:00:00.000Z';
    const start = `${firstTime}|anchor`;
    const middle = `${laterTime}|new199`;
    const end = `${laterTime}|new200`;
    const oldId = 'A';
    const make = (id: string, time: string, title = id) =>
      makeSession({ session_id: id, title, updated_at: time, last_activity_at: time });
    const anchor = make('anchor', firstTime);
    const active = make(oldId, changeTime, 'Regranted Delta Session A');
    const newer = Array.from({ length: 201 }, (_, i) => make(`new${String(i).padStart(3, '0')}`, laterTime));
    const otherIds = ['anchor', ...newer.map((s) => s.session_id)];
    const cursors: string[] = [];
    let bootstrap = true;

    const page = (cursor: string): NativeInboxSyncPayload => {
      cursors.push(cursor);
      if (bootstrap) {
        return {
          archived: false,
          items: [anchor],
          cursor: start,
          has_more: false,
          removed_session_ids: [oldId],
          authorized_session_ids: [oldId, 'anchor'],
        };
      }
      const unpack = (
        rows: NativeSessionSummary[],
        next: string,
        more: boolean,
        authorized: string[],
      ): NativeInboxSyncPayload => ({
        archived: false,
        items: rows,
        cursor: next,
        has_more: more,
        removed_session_ids: [],
        authorized_session_ids: authorized,
      });
      if (cursor === start) return unpack(newer.slice(0, 200), middle, true, otherIds);
      if (cursor === middle) return unpack(newer.slice(200), end, false, [oldId, ...otherIds]);
      if (cursor === end) return unpack([], end, false, [oldId, ...otherIds]);
      if (!cursor) return unpack([anchor, active, ...newer.slice(0, 198)], `${laterTime}|new197`, true, [oldId, ...otherIds]);
      return unpack(newer.slice(198), end, false, [oldId, ...otherIds]);
    };

    const getInboxSync = jest.fn(async (input?: { cursor?: string }) => page(input?.cursor ?? ''));
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(<SessionsScreen api={makeBaseSessionsApi({ getInboxSync }) as never} />);
      await flushMicrotasks();
    });
    expect(cursors).toEqual(['']);

    bootstrap = false;
    for (let i = 0; i < 3; i += 1) {
      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
    }

    expect(cursors).toContain(middle);
    expect(cursors.filter((c) => !c).length).toBe(2);

    // Filter via search input so virtualized FlatList renders session A directly
    await act(async () => {
      const openSearch = view.root.findByProps({ accessibilityLabel: '打开会话搜索' });
      (openSearch.props.onPress as () => void)();
    });
    await act(async () => {
      const searchBox = view.root.findByProps({ accessibilityLabel: '搜索会话' });
      (searchBox.props.onChangeText as (value: string) => void)('Regranted Delta Session A');
    });
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Regranted Delta Session A' })).not.toThrow();

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it('retains within-delta revoke hydration obligation across a failed 503 catch-up when subsequent polls report the ID authorized on every page', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const firstTime = '2026-12-01T00:00:00.000Z';
    const changeTime = '2026-12-02T00:00:00.000Z';
    const laterTime = '2026-12-03T00:00:00.000Z';
    const start = `${firstTime}|anchor`;
    const middle = `${laterTime}|new199`;
    const end = `${laterTime}|new200`;
    const oldId = 'A';
    const make = (id: string, time: string, title = id) =>
      makeSession({ session_id: id, title, updated_at: time, last_activity_at: time });
    const anchor = make('anchor', firstTime);
    const active = make(oldId, changeTime, 'Regranted Delta Session A');
    const newer = Array.from({ length: 201 }, (_, i) => make(`new${String(i).padStart(3, '0')}`, laterTime));
    const otherIds = ['anchor', ...newer.map((s) => s.session_id)];
    const fullIds = [oldId, ...otherIds];
    const cursors: string[] = [];
    let phase: 'bootstrap' | 'poll1_revoke_regrant_503' | 'poll2_all_pages_authorized' = 'bootstrap';
    let failEmptyCatchUpOnce = true;

    const getInboxSync = jest.fn(async (input?: { cursor?: string }): Promise<NativeInboxSyncPayload> => {
      const cursor = input?.cursor ?? '';
      cursors.push(cursor);
      const unpack = (
        rows: NativeSessionSummary[],
        next: string,
        more: boolean,
        authorized: string[],
      ): NativeInboxSyncPayload => ({
        archived: false,
        items: rows,
        cursor: next,
        has_more: more,
        removed_session_ids: [],
        authorized_session_ids: authorized,
      });

      if (phase === 'bootstrap') {
        return {
          archived: false,
          items: [anchor],
          cursor: start,
          has_more: false,
          removed_session_ids: [oldId],
          authorized_session_ids: [oldId, 'anchor'],
        };
      }
      if (!cursor) {
        if (failEmptyCatchUpOnce) {
          failEmptyCatchUpOnce = false;
          throw new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Catch-up overloaded' });
        }
        return unpack([anchor, active, ...newer.slice(0, 198)], `${laterTime}|new197`, true, fullIds);
      }
      if (cursor === start) {
        const page1Auth = phase === 'poll1_revoke_regrant_503' ? otherIds : fullIds;
        return unpack(newer.slice(0, 200), middle, true, page1Auth);
      }
      if (cursor === middle) {
        return unpack(newer.slice(200), end, false, fullIds);
      }
      if (cursor === `${laterTime}|new197`) {
        return unpack(newer.slice(198), end, false, fullIds);
      }
      return unpack([], end, false, fullIds);
    });

    const onRequestError = jest.fn();
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(
        <SessionsScreen
          api={makeBaseSessionsApi({ getInboxSync }) as never}
          onRequestError={onRequestError}
          spaceId="space-b4-503"
        />,
      );
      await flushMicrotasks();
    });
    expect(cursors).toEqual(['']);

    // Poll 1: Page 1 omits A, Page 2 re-grants A, catch-up cursor="" fails with 503
    phase = 'poll1_revoke_regrant_503';
    cursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(cursors).toEqual([start, middle, '']);
    expect(onRequestError).toHaveBeenCalledTimes(1);

    // Poll 2: EVERY page reports A authorized -> durable invalidation from Poll 1 Page 1 STILL forces cursor="" catch-up!
    phase = 'poll2_all_pages_authorized';
    cursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(cursors).toContain('');

    // Poll 3: steady state -> 0 empty-cursor requests!
    cursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(cursors).toEqual([end]);

    // Verify session A is hydrated and rendered
    await act(async () => {
      const openSearch = view.root.findByProps({ accessibilityLabel: '打开会话搜索' });
      (openSearch.props.onPress as () => void)();
    });
    await act(async () => {
      const searchBox = view.root.findByProps({ accessibilityLabel: '搜索会话' });
      (searchBox.props.onChangeText as (value: string) => void)('Regranted Delta Session A');
    });
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Regranted Delta Session A' })).not.toThrow();

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it('evicts an already-visible session from the rendered list immediately on within-delta Page 1 revoke + Page 2 archived re-grant even when catch-up fails 503', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const firstTime = '2026-12-01T00:00:00.000Z';
    const visibleTime = '2026-12-02T00:00:00.000Z';
    const laterTime = '2026-12-03T00:00:00.000Z';
    const start = `${visibleTime}|A`;
    const middle = `${laterTime}|new001`;
    const end = `${laterTime}|new002`;
    const make = (id: string, time: string, title = id) =>
      makeSession({ session_id: id, title, updated_at: time, last_activity_at: time });
    const anchor = make('anchor', firstTime, 'Anchor Session');
    const visibleA = make('A', visibleTime, 'Initially Visible Session A');
    const new1 = make('new001', laterTime, 'Delta Page 1 Session');
    const new2 = make('new002', laterTime, 'Delta Page 2 Session');
    const otherIds = ['anchor', 'new001', 'new002'];
    const fullIds = ['A', ...otherIds];
    const cursors: string[] = [];
    let phase: 'bootstrap' | 'poll1_revoke_regrant_503' | 'poll2_all_pages_authorized' = 'bootstrap';
    let failEmptyCatchUpOnce = true;

    const getInboxSync = jest.fn(async (input?: { cursor?: string }): Promise<NativeInboxSyncPayload> => {
      const cursor = input?.cursor ?? '';
      cursors.push(cursor);
      const unpack = (
        rows: NativeSessionSummary[],
        next: string,
        more: boolean,
        authorized: string[],
        removedIds: string[] = [],
      ): NativeInboxSyncPayload => ({
        archived: false,
        items: rows,
        cursor: next,
        has_more: more,
        removed_session_ids: removedIds,
        authorized_session_ids: authorized,
      });

      if (phase === 'bootstrap') {
        return unpack([anchor, visibleA], start, false, ['anchor', 'A']);
      }
      if (!cursor) {
        if (failEmptyCatchUpOnce) {
          failEmptyCatchUpOnce = false;
          throw new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Catch-up overloaded' });
        }
        // Session A became archived while revoked, so active cursor="" full scan omits A from items while reporting A authorized!
        return unpack([anchor, new1, new2], end, false, fullIds, ['A']);
      }
      if (cursor === start) {
        // Poll 1 Page 1 omits A (revoked!); Poll 2 Page 1 reports A authorized on every page
        const page1Auth = phase === 'poll1_revoke_regrant_503' ? otherIds : fullIds;
        return unpack([new1], middle, true, page1Auth);
      }
      if (cursor === middle) {
        // Page 2 re-grants A (now archived, so not in active items)
        return unpack([new2], end, false, fullIds);
      }
      return unpack([], end, false, fullIds);
    });

    const onRequestError = jest.fn();
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(
        <SessionsScreen
          api={makeBaseSessionsApi({ getInboxSync }) as never}
          onRequestError={onRequestError}
          spaceId="space-visible-revoke-503"
        />,
      );
      await flushMicrotasks();
    });
    expect(cursors).toEqual(['']);
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Initially Visible Session A' })).not.toThrow();

    // Poll 1: Page 1 revokes A, Page 2 re-grants A (archived), catch-up cursor="" fails with 503!
    // Session A MUST disappear from the rendered list IMMEDIATELY after Poll 1's 503!
    phase = 'poll1_revoke_regrant_503';
    cursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(cursors).toEqual([start, middle, '']);
    expect(onRequestError).toHaveBeenCalledTimes(1);
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Anchor Session' })).not.toThrow();
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Initially Visible Session A' })).toThrow();

    // Poll 2: EVERY page reports A authorized -> retained obligation still runs cursor="" catch-up, accounts for A as archived, keeps A off screen!
    phase = 'poll2_all_pages_authorized';
    cursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(cursors).toContain('');
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Initially Visible Session A' })).toThrow();
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Delta Page 2 Session' })).not.toThrow();

    // Poll 3: steady state -> 0 empty-cursor requests!
    cursors.length = 0;
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(cursors).toEqual([end]);

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  function makeR5Record(id: string, overrides: Partial<NativeSessionSummary> = {}) {
    return makeSession({ session_id: id, title: `Fixture ${id}`, ...overrides });
  }

  function makeR5Page(items: string[], auth: string[], removed: string[] = [], archived = false): NativeInboxSyncPayload {
    return {
      items: items.map((id) => makeR5Record(id)),
      authorized_session_ids: auth,
      removed_session_ids: removed,
      has_more: false,
      archived,
      cursor: '2026-12-06T01:00:00Z|x',
    };
  }

  function makeDeferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((r) => {
      resolve = r;
    });
    return { resolve, promise };
  }

  it('keeps a removed row and its batch selection out while catch-up is pending and after failure', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const next = makeDeferred<NativeInboxSyncPayload>();
    const delayed = makeDeferred<void>();
    const unavailable = () => new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
    const getInboxSync = jest
      .fn()
      .mockResolvedValueOnce(makeR5Page(['x', 'keep'], ['x', 'keep']))
      .mockReturnValueOnce(next.promise)
      .mockImplementationOnce(async () => {
        await delayed.promise;
        throw unavailable();
      });

    const api = makeBaseSessionsApi({ getInboxSync });
    const error = jest.fn();
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(<SessionsScreen api={api as never} canOperate onRequestError={error} />);
      await flushMicrotasks();
    });

    await act(async () => {
      (view.root.findByProps({ accessibilityLabel: '批量选择会话' }).props.onPress as () => void)();
      await flushMicrotasks();
    });
    await act(async () => {
      (view.root.findByProps({ accessibilityLabel: '选择会话 Fixture x' }).props.onPress as () => void)();
      await flushMicrotasks();
    });
    expect(view.root.findByProps({ accessibilityLabel: '归档所选会话' }).props.disabled).toBe(false);

    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(getInboxSync).toHaveBeenCalledTimes(2);

    await act(async () => {
      next.resolve(makeR5Page([], ['x', 'keep', 'new'], ['x']));
      await flushMicrotasks();
    });
    expect(getInboxSync).toHaveBeenCalledTimes(3);
    expect(error).not.toHaveBeenCalled();
    expect(() => view.root.findByProps({ accessibilityLabel: '选择会话 Fixture x' })).toThrow();
    expect(view.root.findByProps({ accessibilityLabel: '归档所选会话' }).props.disabled).toBe(true);
    expect(view.root.findByProps({ accessibilityLabel: '选择会话 Fixture keep' })).toBeTruthy();

    await act(async () => {
      delayed.resolve();
      await flushMicrotasks();
    });
    expect(error).toHaveBeenCalled();
    expect(view.root.findByProps({ accessibilityLabel: '归档所选会话' }).props.disabled).toBe(true);

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it.each(['archive', 'space'] as const)('isolates a late inbox page after changing %s', async (change) => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const late = makeDeferred<NativeInboxSyncPayload>();
    const getInboxSync = jest
      .fn()
      .mockResolvedValueOnce(makeR5Page(['x'], ['x']))
      .mockReturnValueOnce(late.promise)
      .mockResolvedValueOnce(makeR5Page(['y'], ['y'], [], change === 'archive'));
    const api = makeBaseSessionsApi({ getInboxSync });
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(<SessionsScreen api={api as never} spaceId="a" />);
      await flushMicrotasks();
    });
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });

    if (change === 'archive') {
      await act(async () => {
        (view.root.findByProps({ accessibilityLabel: '查看归档会话' }).props.onPress as () => void)();
        await flushMicrotasks();
      });
    } else {
      await act(async () => {
        view.update(<SessionsScreen api={api as never} spaceId="b" />);
        await flushMicrotasks();
      });
    }

    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture y' })).toBeTruthy();
    await act(async () => {
      late.resolve(makeR5Page([], [], ['y']));
      await flushMicrotasks();
    });
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture y' })).toBeTruthy();
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Fixture x' })).toThrow();

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it.each([401, 403, 404, 405, 501, undefined])('handles inbox status or bare mock %s', async (status) => {
    const getInboxSync = jest.fn();
    const failure = status !== undefined ? new AgentHubApiError({ status, code: 'FIXTURE', message: 'Fixture' }) : undefined;
    if (failure) {
      getInboxSync.mockRejectedValue(failure);
    }
    const error = jest.fn();
    const api = makeBaseSessionsApi({
      getInboxSync,
      listSessions: jest.fn(async () => ({ items: [makeR5Record('legacy')] })),
    });
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(<SessionsScreen api={api as never} onRequestError={error} />);
      await flushMicrotasks();
    });

    if (status === 401 || status === 403) {
      expect(error).toHaveBeenCalledWith(failure);
      expect(api.listSessions).not.toHaveBeenCalled();
    } else {
      expect(error).not.toHaveBeenCalled();
      expect(api.listSessions).toHaveBeenCalledWith({ archived: false, include_subagents: true });
      expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture legacy' })).toBeTruthy();
    }

    await act(async () => {
      view.unmount();
    });
  });

  it('keeps the inbox visible when an older notification lookup finishes after its session was removed and preserves retry obligation', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const unavailable = () => new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
    const stale = makeDeferred<{ session: NativeSessionSummary }>();
    const getSession = jest.fn().mockReturnValueOnce(stale.promise).mockRejectedValue(unavailable());
    const getInboxSync = jest
      .fn()
      .mockResolvedValueOnce(makeR5Page(['x', 'keep'], ['x', 'keep']))
      .mockResolvedValueOnce(makeR5Page([], ['keep', 'new']))
      .mockRejectedValueOnce(unavailable())
      .mockResolvedValueOnce(makeR5Page([], ['keep', 'new']))
      .mockResolvedValueOnce(makeR5Page(['keep', 'new'], ['keep', 'new']));
    const api = makeBaseSessionsApi({ getSession, getInboxSync });
    const error = jest.fn();
    const handled = jest.fn();
    let view!: ReturnType<typeof create>;
    const renderScreen = (requestedSessionId?: string) => (
      <SessionsScreen
        api={api as never}
        onRequestError={error}
        onRequestedSessionHandled={handled}
        requestedSessionId={requestedSessionId}
      />
    );

    await act(async () => {
      view = create(renderScreen());
      await flushMicrotasks();
    });
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture x' })).toBeTruthy();

    await act(async () => {
      view.update(renderScreen('x'));
      await flushMicrotasks();
    });
    expect(getSession).toHaveBeenCalledTimes(1);

    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(getInboxSync).toHaveBeenCalledTimes(3);
    expect(error.mock.calls.map(([e]) => (e as AgentHubApiError).status)).toEqual([503]);
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Fixture x' })).toThrow();
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture keep' })).toBeTruthy();

    await act(async () => {
      stale.resolve({ session: makeR5Record('x') });
      await flushMicrotasks();
    });
    expect(handled).toHaveBeenCalledWith('x');
    await act(async () => {
      view.update(renderScreen());
      await flushMicrotasks();
    });

    const detail = jest.requireActual('./SessionDetailScreen').SessionDetailScreen;
    const detailIds = view.root.findAllByType(detail).map((t) => (t.props.session as NativeSessionSummary).session_id);
    const Text = jest.requireActual('react-native').Text;
    const titleRendered = view.root.findAllByType(Text).some((t) => t.props.children === 'Fixture x');
    expect({ detailIds, titleRendered }).toEqual({ detailIds: [], titleRendered: false });

    // Next poll STILL retries catch-up for newly-granted 'new' and renders it while 'x' remains evicted
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture new' })).toBeTruthy();
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Fixture x' })).toThrow();

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it('blocks an in-flight onOpenRelatedSession lookup from reopening a revoked session or leaking across a space change', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const unavailable = () => new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
    const pendingParentLookup = makeDeferred<{ session: NativeSessionSummary }>();
    const pendingCrossSpaceLookup = makeDeferred<{ session: NativeSessionSummary }>();

    const subagentSession = makeR5Record('sub-1', {
      session_role: 'subagent',
      parent_session_id: 'parent-revoked',
    });
    const keepSession = makeR5Record('keep-1');
    const subagentCrossSpace = makeR5Record('sub-space-a', {
      session_role: 'subagent',
      parent_session_id: 'parent-space-a',
    });

    const getSession = jest.fn((sessionId: string) => {
      if (sessionId === 'parent-revoked') return pendingParentLookup.promise;
      if (sessionId === 'parent-space-a') return pendingCrossSpaceLookup.promise;
      if (sessionId === 'sub-1') return Promise.resolve({ session: subagentSession });
      if (sessionId === 'sub-space-a') return Promise.resolve({ session: subagentCrossSpace });
      return Promise.resolve({ session: makeR5Record(sessionId) });
    });

    const getInboxSync = jest
      .fn()
      // Space 1 bootstrap: sub-1 + keep-1 active, parent-revoked authorized (archived)
      .mockResolvedValueOnce({
        items: [subagentSession, keepSession],
        authorized_session_ids: ['sub-1', 'parent-revoked', 'keep-1'],
        removed_session_ids: ['parent-revoked'],
        has_more: false,
        archived: false,
        cursor: '2026-12-06T01:00:00Z|sub-1',
      })
      // Space 1 Poll #1: revokes sub-1 and parent-revoked, grants 'new-grant', catch-up fails 503
      .mockResolvedValueOnce(makeR5Page([], ['keep-1', 'new-grant']))
      .mockRejectedValueOnce(unavailable())
      // Space 1 -> open sub-space-a via poll
      .mockResolvedValueOnce({
        items: [keepSession, subagentCrossSpace],
        authorized_session_ids: ['keep-1', 'new-grant', 'sub-space-a', 'parent-space-a'],
        removed_session_ids: ['parent-space-a'],
        has_more: false,
        archived: false,
        cursor: '2026-12-06T01:05:00Z|sub-space-a',
      })
      .mockResolvedValueOnce({
        items: [keepSession, makeR5Record('new-grant'), subagentCrossSpace],
        authorized_session_ids: ['keep-1', 'new-grant', 'sub-space-a', 'parent-space-a'],
        removed_session_ids: ['parent-space-a'],
        has_more: false,
        archived: false,
        cursor: '2026-12-06T01:05:00Z|sub-space-a',
      })
      // Space 2 bootstrap
      .mockResolvedValueOnce(makeR5Page(['space-b-row'], ['space-b-row']));

    const api = makeBaseSessionsApi({ getSession, getInboxSync });
    const error = jest.fn();
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(<SessionsScreen api={api as never} onRequestError={error} requestedSessionId="sub-1" spaceId="space-1" />);
      await flushMicrotasks();
    });
    await act(async () => {
      view.update(<SessionsScreen api={api as never} onRequestError={error} requestedSessionId={null} spaceId="space-1" />);
      await flushMicrotasks();
    });

    // Tap '返回主会话' inside sub-1 detail view -> triggers async onOpenRelatedSession('parent-revoked')
    await act(async () => {
      (view.root.findByProps({ accessibilityLabel: '返回主会话' }).props.onPress as () => void)();
      await flushMicrotasks();
    });
    expect(getSession).toHaveBeenCalledWith('parent-revoked');

    // Poll #1 revokes both sub-1 and parent-revoked while catch-up fails 503 -> returns to inbox list
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture keep-1' })).toBeTruthy();

    // Late resolution of 'parent-revoked' MUST NOT reopen SessionDetailScreen!
    await act(async () => {
      pendingParentLookup.resolve({ session: makeR5Record('parent-revoked') });
      await flushMicrotasks();
    });
    const detail = jest.requireActual('./SessionDetailScreen').SessionDetailScreen;
    expect(view.root.findAllByType(detail)).toHaveLength(0);
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture keep-1' })).toBeTruthy();

    // Poll #2 hydrates new-grant + sub-space-a; open sub-space-a, trigger onOpenRelatedSession('parent-space-a'), then switch spaceId!
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture new-grant' })).toBeTruthy();
    await act(async () => {
      view.update(<SessionsScreen api={api as never} onRequestError={error} requestedSessionId="sub-space-a" spaceId="space-1" />);
      await flushMicrotasks();
    });
    await act(async () => {
      (view.root.findByProps({ accessibilityLabel: '返回主会话' }).props.onPress as () => void)();
      await flushMicrotasks();
    });
    expect(getSession).toHaveBeenCalledWith('parent-space-a');

    // Switch to space-2 before pendingCrossSpaceLookup resolves -> clears selection and blocks late cross-space open!
    await act(async () => {
      view.update(<SessionsScreen api={api as never} onRequestError={error} requestedSessionId={null} spaceId="space-2" />);
      await flushMicrotasks();
    });
    expect(view.root.findAllByType(detail)).toHaveLength(0);
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture space-b-row' })).toBeTruthy();

    await act(async () => {
      pendingCrossSpaceLookup.resolve({ session: makeR5Record('parent-space-a') });
      await flushMicrotasks();
    });
    expect(view.root.findAllByType(detail)).toHaveLength(0);
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture space-b-row' })).toBeTruthy();

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  function visibleDetailIds(view: ReturnType<typeof create>) {
    const DetailComp = jest.requireActual('./SessionDetailScreen').SessionDetailScreen;
    return view.root.findAllByType(DetailComp).map((node) => (node.props.session as NativeSessionSummary).session_id);
  }

  async function pressByLabel(view: ReturnType<typeof create>, label: string) {
    await act(async () => {
      (view.root.findByProps({ accessibilityLabel: label }).props.onPress as () => void)();
      await flushMicrotasks();
    });
  }

  it('opens a brand-new notification before the next poll', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const getInboxSync = jest.fn().mockResolvedValue(makeR5Page(['keep'], ['keep']));
    const api = makeBaseSessionsApi({ getInboxSync });
    const handled = jest.fn();
    const renderScreen = (id?: string) => (
      <SessionsScreen api={api as never} onRequestedSessionHandled={handled} requestedSessionId={id} />
    );
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(renderScreen());
      await flushMicrotasks();
    });
    await act(async () => {
      view.update(renderScreen('new'));
      await flushMicrotasks();
    });
    expect(handled).toHaveBeenCalledWith('new');
    await act(async () => {
      view.update(renderScreen());
      await flushMicrotasks();
    });
    expect(getInboxSync).toHaveBeenCalledTimes(1);
    expect(visibleDetailIds(view)).toEqual(['new']);

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it('accepts a fresh notification after a clean authorized re-grant and hydration', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const getInboxSync = jest
      .fn()
      .mockResolvedValueOnce(makeR5Page(['x', 'keep'], ['x', 'keep']))
      .mockResolvedValueOnce(makeR5Page([], ['keep']))
      .mockResolvedValueOnce(makeR5Page([], ['x', 'keep']))
      .mockResolvedValueOnce(makeR5Page(['x', 'keep'], ['x', 'keep']));
    const api = makeBaseSessionsApi({ getInboxSync });
    const renderScreen = (id?: string) => <SessionsScreen api={api as never} requestedSessionId={id} />;
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(renderScreen());
      await flushMicrotasks();
    });
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Fixture x' })).toThrow();

    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(getInboxSync.mock.calls[3]?.[0]?.cursor).toBeUndefined();
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture x' })).toBeTruthy();

    await act(async () => {
      view.update(renderScreen('x'));
      await flushMicrotasks();
    });
    await act(async () => {
      view.update(renderScreen());
      await flushMicrotasks();
    });
    expect(visibleDetailIds(view)).toEqual(['x']);

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it('accepts a notification for a newly listed fallback row after an earlier sync snapshot', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const getInboxSync = jest
      .fn()
      .mockResolvedValueOnce(makeR5Page(['keep'], ['keep']))
      .mockRejectedValue(new AgentHubApiError({ status: 405, code: 'METHOD', message: 'Unavailable on this server' }));
    const getSession = jest.fn(async (id: string) => ({ session: makeR5Record(id) }));
    const api = makeBaseSessionsApi({
      getInboxSync,
      getSession,
      listSessions: jest.fn(async () => ({ items: [makeR5Record('keep'), makeR5Record('new')] })),
    });
    const handled = jest.fn();
    const renderScreen = (id?: string) => (
      <SessionsScreen api={api as never} onRequestedSessionHandled={handled} requestedSessionId={id} />
    );
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(renderScreen());
      await flushMicrotasks();
    });
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture new' })).toBeTruthy();

    await act(async () => {
      view.update(renderScreen('new'));
      await flushMicrotasks();
    });
    expect(getSession).toHaveBeenCalledWith('new');
    expect(handled).toHaveBeenCalledWith('new');
    await act(async () => {
      view.update(renderScreen());
      await flushMicrotasks();
    });
    const ids = visibleDetailIds(view);

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
    expect(ids).toEqual(['new']);
  });

  it('isolates a late related-session 403 from the newly active space', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const prior = makeDeferred<void>();
    const denied = new AgentHubApiError({ status: 403, code: 'FORBIDDEN', message: 'Old space denied' });
    const child = makeR5Record('child', { session_role: 'subagent', parent_session_id: 'parent' });
    const getSession = jest.fn(async (id: string) => {
      if (id === 'parent') {
        await prior.promise;
        throw denied;
      }
      return { session: id === 'child' ? child : makeR5Record(id) };
    });
    const inbox = jest
      .fn()
      .mockResolvedValueOnce({ ...makeR5Page([], ['child', 'parent']), items: [child] })
      .mockResolvedValue(makeR5Page(['new-space-row'], ['new-space-row']));
    const api = makeBaseSessionsApi({ getInboxSync: inbox, getSession });
    const error = jest.fn();
    const renderScreen = (space: string, id?: string) => (
      <SessionsScreen api={api as never} onRequestError={error} requestedSessionId={id} spaceId={space} />
    );
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(renderScreen('A', 'child'));
      await flushMicrotasks();
    });
    await act(async () => {
      view.update(renderScreen('A'));
      await flushMicrotasks();
    });
    await pressByLabel(view, '返回主会话');
    expect(getSession).toHaveBeenCalledWith('parent');

    await act(async () => {
      view.update(renderScreen('B'));
      await flushMicrotasks();
    });
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture new-space-row' })).toBeTruthy();
    expect(error).not.toHaveBeenCalled();

    await act(async () => {
      prior.resolve();
      await flushMicrotasks();
    });
    const received = error.mock.calls.map(([e]) => (e as AgentHubApiError).status);

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
    expect(received).toEqual([]);
  });

  it('acknowledges a notification settling after unmount without surfacing a stale error', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const pending = makeDeferred<void>();
    const unavailable = () => new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
    const api = makeBaseSessionsApi({
      getInboxSync: jest.fn().mockResolvedValue(makeR5Page(['keep'], ['keep'])),
      getSession: jest.fn(async () => {
        await pending.promise;
        throw unavailable();
      }),
    });
    const error = jest.fn();
    const handled = jest.fn();
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(
        <SessionsScreen
          api={api as never}
          onRequestError={error}
          onRequestedSessionHandled={handled}
          requestedSessionId="new"
        />,
      );
      await flushMicrotasks();
    });
    await act(async () => {
      view.unmount();
    });
    await act(async () => {
      pending.resolve();
      await flushMicrotasks();
    });
    addListenerSpy.mockRestore();
    expect(error).not.toHaveBeenCalled();
    expect(handled.mock.calls).toEqual([['new']]);
  });

  it.each([false, true])(
    'invalidates a pending notification on successful batch mutation (archived=%s)',
    async (archiveView) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const delayed = makeDeferred<{ session: NativeSessionSummary }>();
      const refresh = makeDeferred<NativeInboxSyncPayload>();
      const inbox = jest.fn();
      if (archiveView) {
        inbox.mockResolvedValueOnce(makeR5Page(['keep'], ['keep', 'x']));
      }
      inbox
        .mockResolvedValueOnce(makeR5Page(['x', 'keep'], ['x', 'keep'], [], archiveView))
        .mockReturnValueOnce(refresh.promise);
      const mutate = jest.fn(async () => ({ session: makeR5Record('x') }));
      const api = makeBaseSessionsApi({
        getInboxSync: inbox,
        getSession: jest.fn().mockReturnValueOnce(delayed.promise),
        archiveSession: mutate,
        unarchiveSession: mutate,
      });
      const renderScreen = (id?: string) => <SessionsScreen api={api as never} canOperate requestedSessionId={id} />;
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(renderScreen());
        await flushMicrotasks();
      });
      if (archiveView) {
        await pressByLabel(view, '查看归档会话');
      }
      await pressByLabel(view, '批量选择会话');
      await pressByLabel(view, '选择会话 Fixture x');
      await pressByLabel(view, archiveView ? '恢复所选会话' : '归档所选会话');
      await act(async () => {
        view.update(renderScreen('x'));
        await flushMicrotasks();
      });
      await pressByLabel(view, archiveView ? '确认恢复 1 个会话' : '确认归档 1 个会话');
      expect(mutate).toHaveBeenCalledTimes(1);

      await act(async () => {
        delayed.resolve({ session: makeR5Record('x') });
        await flushMicrotasks();
      });
      await act(async () => {
        view.update(renderScreen());
        await flushMicrotasks();
      });
      expect(visibleDetailIds(view)).toEqual([]);

      await act(async () => {
        refresh.resolve(makeR5Page(['keep'], ['keep', 'x'], ['x'], archiveView));
        await flushMicrotasks();
      });
      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
    },
  );

  it('opens a legitimate notification created while an earlier inbox snapshot is in transit and blocks an unseen rapid create-then-revoke on recheck', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    // Part A: Legitimate new session created while older inbox snapshot was in transit
    const oldInbox = makeDeferred<NativeInboxSyncPayload>();
    const newDetail = makeDeferred<{ session: NativeSessionSummary }>();
    const preCreationSnapshot = makeR5Page([], ['keep']);
    const inbox = jest
      .fn()
      .mockResolvedValueOnce(makeR5Page(['keep'], ['keep']))
      .mockReturnValueOnce(oldInbox.promise);
    const getSession = jest.fn().mockReturnValueOnce(newDetail.promise).mockResolvedValue({ session: makeR5Record('new') });
    const api = makeBaseSessionsApi({ getInboxSync: inbox, getSession });
    const handled = jest.fn();
    const error = jest.fn();
    const renderScreen = (id?: string) => (
      <SessionsScreen api={api as never} onRequestError={error} onRequestedSessionHandled={handled} requestedSessionId={id} />
    );
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(renderScreen());
      await flushMicrotasks();
    });
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(inbox).toHaveBeenCalledTimes(2);

    await act(async () => {
      view.update(renderScreen('new'));
      await flushMicrotasks();
    });
    expect(getSession).toHaveBeenCalledWith('new');

    await act(async () => {
      oldInbox.resolve(preCreationSnapshot);
      await flushMicrotasks();
    });
    await act(async () => {
      newDetail.resolve({ session: makeR5Record('new') });
      await flushMicrotasks();
    });
    expect(handled.mock.calls).toEqual([['new']]);
    await act(async () => {
      view.update(renderScreen());
      await flushMicrotasks();
    });
    expect(visibleDetailIds(view)).toEqual(['new']);
    expect(error).not.toHaveBeenCalled();
    await act(async () => {
      view.unmount();
    });

    // Part B: Rapid create-then-revoke of unseen ID during poll -> post-omission recheck rejects 403 without opening or surfacing logout error
    const pollAfterRevoke = makeDeferred<NativeInboxSyncPayload>();
    const staleFirstDetail = makeDeferred<{ session: NativeSessionSummary }>();
    const inbox2 = jest
      .fn()
      .mockResolvedValueOnce(makeR5Page(['keep'], ['keep']))
      .mockReturnValueOnce(pollAfterRevoke.promise);
    const getSession2 = jest
      .fn()
      .mockReturnValueOnce(staleFirstDetail.promise)
      .mockRejectedValueOnce(new AgentHubApiError({ status: 403, code: 'FORBIDDEN', message: 'Revoked' }));
    const api2 = makeBaseSessionsApi({ getInboxSync: inbox2, getSession: getSession2 });
    const handled2 = jest.fn();
    const error2 = jest.fn();
    let view2!: ReturnType<typeof create>;
    await act(async () => {
      view2 = create(
        <SessionsScreen
          api={api2 as never}
          onRequestError={error2}
          onRequestedSessionHandled={handled2}
          spaceId="rapid-revoke"
        />,
      );
      await flushMicrotasks();
    });
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    await act(async () => {
      view2.update(
        <SessionsScreen
          api={api2 as never}
          onRequestError={error2}
          onRequestedSessionHandled={handled2}
          requestedSessionId="ephemeral"
          spaceId="rapid-revoke"
        />,
      );
      await flushMicrotasks();
    });
    await act(async () => {
      pollAfterRevoke.resolve(makeR5Page([], ['keep']));
      await flushMicrotasks();
    });
    await act(async () => {
      staleFirstDetail.resolve({ session: makeR5Record('ephemeral') });
      await flushMicrotasks();
    });
    expect(handled2.mock.calls).toEqual([['ephemeral']]);
    expect(error2).not.toHaveBeenCalled();
    expect(visibleDetailIds(view2)).toEqual([]);

    await act(async () => {
      view2.unmount();
    });
    addListenerSpy.mockRestore();
  });

  it.each([false, true])(
    'clears an already resolved notification when the batch mutation finishes and reload gets 503 (archived=%s)',
    async (archived) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const unavailable = () => new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
      const mutation = makeDeferred<{ session: NativeSessionSummary }>();
      const lookupPromise = makeDeferred<{ session: NativeSessionSummary }>();
      const inbox = jest.fn();
      if (archived) {
        inbox.mockResolvedValueOnce(makeR5Page(['keep'], ['keep', 'x']));
      }
      inbox
        .mockResolvedValueOnce(makeR5Page(['x', 'keep'], ['x', 'keep'], [], archived))
        .mockRejectedValueOnce(unavailable());
      const mutate = jest.fn().mockReturnValueOnce(mutation.promise);
      const detailRead = jest.fn().mockReturnValueOnce(lookupPromise.promise).mockRejectedValue(unavailable());
      const api = makeBaseSessionsApi({
        getInboxSync: inbox,
        getSession: detailRead,
        archiveSession: mutate,
        unarchiveSession: mutate,
      });
      const error = jest.fn();
      const handled = jest.fn();
      const renderScreen = (id?: string) => (
        <SessionsScreen
          api={api as never}
          canOperate
          onRequestError={error}
          onRequestedSessionHandled={handled}
          requestedSessionId={id}
        />
      );
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(renderScreen());
        await flushMicrotasks();
      });
      if (archived) {
        await pressByLabel(view, '查看归档会话');
      }
      await pressByLabel(view, '批量选择会话');
      await pressByLabel(view, '选择会话 Fixture x');
      await pressByLabel(view, archived ? '恢复所选会话' : '归档所选会话');
      await act(async () => {
        view.update(renderScreen('x'));
        await flushMicrotasks();
      });
      await pressByLabel(view, archived ? '确认恢复 1 个会话' : '确认归档 1 个会话');
      expect(mutate).toHaveBeenCalledTimes(1);

      await act(async () => {
        lookupPromise.resolve({ session: makeR5Record('x') });
        await flushMicrotasks();
      });
      expect(handled).toHaveBeenCalledWith('x');
      await act(async () => {
        view.update(renderScreen());
        await flushMicrotasks();
      });
      expect(visibleDetailIds(view)).toEqual(['x']);

      const priorCalls = inbox.mock.calls.length;
      await act(async () => {
        mutation.resolve({
          session: { ...makeR5Record('x'), archived_at: archived ? null : '2026-12-06T02:00:00Z' },
        });
        await flushMicrotasks();
      });
      expect(inbox.mock.calls.length).toBe(priorCalls + 1);
      expect(error.mock.calls.some(([e]) => (e as AgentHubApiError).status === 503)).toBe(true);
      const ids = visibleDetailIds(view);

      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(ids).toEqual([]);
    },
  );

  function makeR7Page(items: string[], auth: string[], removed: string[] = [], archived = false): NativeInboxSyncPayload {
    return {
      items: items.map((id) => ({
        ...makeR5Record(id),
        archived_at: archived ? '2026-12-05T02:00:00Z' : null,
      })),
      authorized_session_ids: auth,
      removed_session_ids: removed,
      has_more: false,
      archived,
      cursor: '2026-12-06T01:00:00Z|x',
    };
  }

  it.each([false, true])(
    'keeps an acknowledged move out of the origin list when an older poll arrives (archived=%s)',
    async (archived) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const beforeMove = makeDeferred<NativeInboxSyncPayload>();
      const inbox = jest.fn();
      if (archived) {
        inbox.mockResolvedValueOnce(makeR7Page(['keep'], ['keep', 'x']));
      }
      inbox
        .mockResolvedValueOnce(makeR7Page(['x', 'keep'], ['x', 'keep'], [], archived))
        .mockReturnValueOnce(beforeMove.promise)
        .mockResolvedValue(makeR7Page(['keep'], ['keep', 'x'], ['x'], archived));

      const mutate = jest.fn(async (id: string) => ({
        session: { ...makeR5Record(id), archived_at: archived ? null : '2026-12-06T02:00:00Z' },
      }));
      const api = makeBaseSessionsApi({ getInboxSync: inbox, archiveSession: mutate, unarchiveSession: mutate });
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(<SessionsScreen api={api as never} canOperate />);
        await flushMicrotasks();
      });
      if (archived) {
        await pressByLabel(view, '查看归档会话');
      }
      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
      const beforeAckCalls = inbox.mock.calls.length;
      expect(beforeAckCalls).toBe(archived ? 3 : 2);

      await pressByLabel(view, '批量选择会话');
      await pressByLabel(view, '选择会话 Fixture x');
      await pressByLabel(view, archived ? '恢复所选会话' : '归档所选会话');
      await pressByLabel(view, archived ? '确认恢复 1 个会话' : '确认归档 1 个会话');
      expect(mutate).toHaveBeenCalledTimes(1);
      expect(inbox.mock.calls.length).toBeGreaterThan(beforeAckCalls);
      expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture keep' })).toBeTruthy();
      expect(() => view.root.findByProps({ accessibilityLabel: '打开会话 Fixture x' })).toThrow();

      await act(async () => {
        beforeMove.resolve(makeR7Page(['x'], ['keep', 'x'], [], archived));
        await flushMicrotasks();
      });
      const visible = view.root.findAllByProps({ accessibilityLabel: '打开会话 Fixture x' }).length > 0;

      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(visible).toBe(false);
    },
  );

  it.each([false, true])(
    'reconciles each successful item in a mixed-outcome batch (archived=%s)',
    async (archived) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const unavailable = () => new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
      const inbox = jest.fn();
      if (archived) {
        inbox.mockResolvedValueOnce(makeR7Page(['keep'], ['keep', 'x']));
      }
      inbox
        .mockResolvedValueOnce(makeR7Page(['x', 'keep'], ['x', 'keep'], [], archived))
        .mockResolvedValue(makeR7Page(['keep'], ['keep', 'x'], ['x'], archived));

      const mutate = jest.fn(async (id: string) => {
        if (id === 'keep') {
          throw unavailable();
        }
        return { session: { ...makeR5Record(id), archived_at: archived ? null : '2026-12-06T02:00:00Z' } };
      });
      const error = jest.fn();
      const api = makeBaseSessionsApi({ getInboxSync: inbox, archiveSession: mutate, unarchiveSession: mutate });
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(<SessionsScreen api={api as never} canOperate onRequestError={error} />);
        await flushMicrotasks();
      });
      if (archived) {
        await pressByLabel(view, '查看归档会话');
      }
      await pressByLabel(view, '批量选择会话');
      await pressByLabel(view, '选择会话 Fixture x');
      await pressByLabel(view, '选择会话 Fixture keep');
      await pressByLabel(view, archived ? '恢复所选会话' : '归档所选会话');
      await pressByLabel(view, archived ? '确认恢复 2 个会话' : '确认归档 2 个会话');

      expect(mutate.mock.calls.map(([id]) => id)).toEqual(['x', 'keep']);
      expect(error.mock.calls.map(([e]) => (e as AgentHubApiError).status)).toEqual([503]);

      const visible = (id: string) =>
        ['选择会话 Fixture ', '打开会话 Fixture '].some(
          (prefix) => view.root.findAllByProps({ accessibilityLabel: prefix + id }).length > 0,
        );
      const observed = { acknowledged: visible('x'), failed: visible('keep') };

      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(observed).toEqual({ acknowledged: false, failed: true });
    },
  );

  it('preserves the newest fallback list after overlapping foreground polls', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const older = makeDeferred<{ items: NativeSessionSummary[] }>();
    const lists = jest
      .fn()
      .mockResolvedValueOnce({ items: [makeR5Record('initial')] })
      .mockReturnValueOnce(older.promise)
      .mockResolvedValue({ items: [makeR5Record('current')] });
    const api = makeBaseSessionsApi({
      getInboxSync: jest
        .fn()
        .mockRejectedValue(new AgentHubApiError({ status: 405, code: 'METHOD', message: 'Unsupported' })),
      listSessions: lists,
    });
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(<SessionsScreen api={api as never} />);
      await flushMicrotasks();
    });
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(lists).toHaveBeenCalledTimes(3);
    expect(view.root.findByProps({ accessibilityLabel: '打开会话 Fixture current' })).toBeTruthy();

    await act(async () => {
      older.resolve({ items: [makeR5Record('older')] });
      await flushMicrotasks();
    });
    const shown = ['older', 'current'].filter(
      (id) => view.root.findAllByProps({ accessibilityLabel: `打开会话 Fixture ${id}` }).length > 0,
    );

    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
    expect(shown).toEqual(['current']);
  });

  it.each([[true, 401], [true, 403], [false, 401], [false, 403]] as const)(
    'publishes auth failure and clears remaining rendered rows on post-batch reconciliation (partial=%s HTTP %s)',
    async (partial, status) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const first = makeR5Page(['x', 'keep'], ['x', 'keep']);
      const inbox = jest
        .fn()
        .mockResolvedValueOnce(first)
        .mockRejectedValue(new AgentHubApiError({ status, code: 'AUTH', message: 'Access denied' }));
      const unavailable = () => new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
      const mutate = jest.fn(async (id: string) => {
        if (id === 'keep') throw unavailable();
        return {
          session: {
            ...makeR5Record('x'),
            archived_at: '2026-12-06T02:00:00Z',
            updated_at: '2026-12-06T02:00:00Z',
          },
        };
      });
      const report = jest.fn();
      const api = makeBaseSessionsApi({ getInboxSync: inbox, archiveSession: mutate });
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(<SessionsScreen api={api as never} canOperate onRequestError={report} />);
        await flushMicrotasks();
      });
      await pressByLabel(view, '批量选择会话');
      await pressByLabel(view, '选择会话 Fixture x');
      if (partial) await pressByLabel(view, '选择会话 Fixture keep');
      await pressByLabel(view, '归档所选会话');
      await pressByLabel(view, partial ? '确认归档 2 个会话' : '确认归档 1 个会话');

      const rowVisible = (id: string) =>
        ['选择会话 Fixture ', '打开会话 Fixture '].some(
          (prefix) => view.root.findAllByProps({ accessibilityLabel: `${prefix}${id}` }).length > 0,
        );
      const result = {
        reads: inbox.mock.calls.length,
        statuses: report.mock.calls.map(([err]) => (err as AgentHubApiError).status),
        remaining: rowVisible('keep'),
      };
      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(result).toEqual({
        reads: 2,
        statuses: partial ? [503, status] : [status],
        remaining: false,
      });
    },
  );

  it('removes an acknowledged row immediately while its sibling batch request remains outstanding across a poll', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const first = makeR5Page(['x', 'keep'], ['x', 'keep']);
    const inbox = jest.fn().mockResolvedValue(first);
    const sibling = makeDeferred<void>();
    let acknowledged = false;
    const unavailable = () => new AgentHubApiError({ status: 503, code: 'UNAVAILABLE', message: 'Temporary failure' });
    const mutate = jest.fn(async (id: string) => {
      if (id === 'keep') {
        await sibling.promise;
        throw unavailable();
      }
      acknowledged = true;
      return {
        session: {
          ...makeR5Record('x'),
          archived_at: '2026-12-06T02:00:00Z',
          updated_at: '2026-12-06T02:00:00Z',
        },
      };
    });
    const api = makeBaseSessionsApi({ getInboxSync: inbox, archiveSession: mutate });
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(<SessionsScreen api={api as never} canOperate onRequestError={jest.fn()} />);
      await flushMicrotasks();
    });
    await pressByLabel(view, '批量选择会话');
    await pressByLabel(view, '选择会话 Fixture x');
    await pressByLabel(view, '选择会话 Fixture keep');
    await pressByLabel(view, '归档所选会话');
    await pressByLabel(view, '确认归档 2 个会话');

    expect(acknowledged).toBe(true);
    expect(mutate.mock.calls.map(([id]) => id)).toEqual(['x', 'keep']);
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    const rowVisible = (id: string) =>
      ['选择会话 Fixture ', '打开会话 Fixture '].some(
        (prefix) => view.root.findAllByProps({ accessibilityLabel: `${prefix}${id}` }).length > 0,
      );
    const pending = { acknowledgedRow: rowVisible('x'), pendingRow: rowVisible('keep') };
    await act(async () => {
      sibling.resolve();
      await flushMicrotasks();
    });
    const settled = { acknowledgedRow: rowVisible('x'), pendingRow: rowVisible('keep') };
    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
    expect(pending).toEqual({ acknowledgedRow: false, pendingRow: true });
    expect(settled).toEqual({ acknowledgedRow: false, pendingRow: true });
  });

  it.each([false, true])(
    'compares a naive UTC acknowledgement against a lagging UTC row consistently across timezones (fullList=%s)',
    async (fullList) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const first = makeR5Page(['x', 'keep'], ['x', 'keep']);
      const stale = {
        ...first,
        items: first.items.map((s) => ({ ...s, updated_at: '2026-12-06T01:30:00Z' })),
      };
      const ackAt = '2026-12-06T02:00:00.000';
      const mutate = jest.fn(async () => ({
        session: { ...makeR5Record('x'), archived_at: ackAt, updated_at: ackAt },
      }));
      const inbox = fullList
        ? jest.fn().mockRejectedValue(new AgentHubApiError({ status: 405, code: 'METHOD', message: 'Unsupported' }))
        : jest.fn().mockResolvedValueOnce(first).mockResolvedValue(stale);
      const lists = jest
        .fn()
        .mockResolvedValueOnce({ items: first.items })
        .mockResolvedValue({ items: stale.items });
      const api = makeBaseSessionsApi({ getInboxSync: inbox, archiveSession: mutate, listSessions: lists });
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(<SessionsScreen api={api as never} canOperate />);
        await flushMicrotasks();
      });
      await pressByLabel(view, '批量选择会话');
      await pressByLabel(view, '选择会话 Fixture x');
      await pressByLabel(view, '归档所选会话');
      await pressByLabel(view, '确认归档 1 个会话');
      expect(mutate).toHaveBeenCalledTimes(1);

      const rowVisible = (id: string) =>
        ['选择会话 Fixture ', '打开会话 Fixture '].some(
          (prefix) => view.root.findAllByProps({ accessibilityLabel: `${prefix}${id}` }).length > 0,
        );
      const observation = { movedVisible: rowVisible('x'), otherVisible: rowVisible('keep') };
      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(observation).toEqual({ movedVisible: false, otherVisible: true });
    },
  );

  it.each([false, true])(
    'keeps an equal-instant row hidden across Z and naive UTC formats while admitting sub-millisecond newer returns (fullList=%s)',
    async (fullList) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const first = makeR5Page(['x', 'keep'], ['x', 'keep']);
      const equalInstant = {
        ...first,
        items: first.items.map((s) => ({ ...s, updated_at: '2026-12-06T02:00:00.000Z' })),
      };
      const microNewer = {
        ...first,
        items: first.items.map((s) => ({ ...s, updated_at: '2026-12-06T02:00:00.000001' })),
      };
      const ackAt = '2026-12-06T02:00:00.000';
      const mutate = jest.fn(async () => ({
        session: { ...makeR5Record('x'), archived_at: ackAt, updated_at: ackAt },
      }));
      const inbox = fullList
        ? jest.fn().mockRejectedValue(new AgentHubApiError({ status: 405, code: 'METHOD', message: 'Unsupported' }))
        : jest.fn().mockResolvedValueOnce(first).mockResolvedValue(equalInstant);
      const lists = jest
        .fn()
        .mockResolvedValueOnce({ items: first.items })
        .mockResolvedValue({ items: equalInstant.items });
      const api = makeBaseSessionsApi({ getInboxSync: inbox, archiveSession: mutate, listSessions: lists });
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(<SessionsScreen api={api as never} canOperate />);
        await flushMicrotasks();
      });
      await pressByLabel(view, '批量选择会话');
      await pressByLabel(view, '选择会话 Fixture x');
      await pressByLabel(view, '归档所选会话');
      await pressByLabel(view, '确认归档 1 个会话');

      const rowVisible = (id: string) =>
        ['选择会话 Fixture ', '打开会话 Fixture '].some(
          (prefix) => view.root.findAllByProps({ accessibilityLabel: `${prefix}${id}` }).length > 0,
        );
      const equalObservation = { movedVisible: rowVisible('x'), otherVisible: rowVisible('keep') };

      if (!fullList) {
        inbox.mockResolvedValue(microNewer);
      }
      lists.mockResolvedValue({ items: microNewer.items });
      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
      const microNewerObservation = { movedVisible: rowVisible('x'), otherVisible: rowVisible('keep') };

      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(equalObservation).toEqual({ movedVisible: false, otherVisible: true });
      expect(microNewerObservation).toEqual({ movedVisible: true, otherVisible: true });
    },
  );

  it.each([false, true])(
    'resumes at the greater session ID after a grant catch-up when cursor timestamps denote the same instant in mixed formats (mixed=%s)',
    async (mixed) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const start = '2026-12-06T02:00:00.000Z|Z';
      const last = mixed ? '2026-12-06T02:00:00.000|a' : '2026-12-06T02:00:00.000Z|a';
      const at = (id: string, when: string) => ({ ...makeR5Record(id), updated_at: when });
      const first = { ...makeR5Page([], ['Z']), items: [at('Z', start.split('|')[0]!)], cursor: start };
      const grant = { ...makeR5Page([], ['older', 'Z']), cursor: start };
      const caught = {
        ...makeR5Page([], ['older', 'Z', 'a']),
        items: [at('older', '2026-12-06T01:00:00Z'), at('Z', last.split('|')[0]!), at('a', last.split('|')[0]!)],
        cursor: last,
      };
      const inbox = jest
        .fn()
        .mockResolvedValueOnce(first)
        .mockResolvedValueOnce(grant)
        .mockResolvedValueOnce(caught)
        .mockResolvedValue({ ...makeR5Page([], ['older', 'Z', 'a']), cursor: last });
      const api = makeBaseSessionsApi({ getInboxSync: inbox });
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(<SessionsScreen api={api as never} canOperate />);
        await flushMicrotasks();
      });
      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
      expect(view.root.findAllByProps({ accessibilityLabel: '打开会话 Fixture a' }).length).toBeGreaterThan(0);

      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
      const cursors = inbox.mock.calls.map(([request]) => (request as { cursor?: string })?.cursor || '');

      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(cursors).toEqual(['', start, '', last]);
    },
  );

  it.each([
    ['lowercase-t microsecond advance', '2026-12-06T02:00:00.000001Z|Z', '2026-12-06t02:00:00.000002Z|a'],
    ['year-0099 mixed format tie-break', '0099-12-06T02:00:00.000Z|a', '0099-12-06T02:00:00.000|z'],
    ['supplementary Unicode separator', '2026-12-06🌐02:00:00.000001Z|a', '2026-12-06T02:00:00.000002Z|z'],
    ['comma fraction with omitted seconds', '2026-12-06T02:00:00.000001Z|Z', '2026-12-06T02:00,000002Z|a'],
    ['ISO week date with subsecond offset', '2026-W50-7T02:00:00.000001Z|Z', '20261213🌐03:30:00,500002+01:30.5|a'],
    ['fraction-only UTC offset', '2026-12-06T02:00:00.000001Z|Z', '2026-12-06T02:00:00.000002+00:00:00.500000|a'],
    ['offset minute overflow carry', '2026-12-06T03:00:00.000001+00:60|Z', '2026-12-06T02:00:00.000002Z|a'],
    ['over-six-digit microsecond truncation', '2026-12-06T02:00:00.0000018Z|Z', '2026-12-06T02:00:01.000003+00:00:01.0000019|a'],
    ['U+FEFF prefix preserved in cursor ID', '2026-12-06T02:00:00.000001Z|z', '2026-12-06T02:00:00.000001Z|\ufeffa'],
  ] as const)(
    'advances catch-up cursors for %s',
    async (_label, start, last) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const startId = start.split('|')[1]!;
      const lastId = last.split('|')[1]!;
      const at = (id: string, when: string) => ({ ...makeR5Record(id), updated_at: when });
      const first = { ...makeR5Page([], [startId]), items: [at(startId, start.split('|')[0]!)], cursor: start };
      const grant = { ...makeR5Page([], ['older', startId]), cursor: start };
      const caught = {
        ...makeR5Page([], ['older', startId, lastId]),
        items: [at('older', '0001-01-01T00:00:00Z'), at(startId, start.split('|')[0]!), at(lastId, last.split('|')[0]!)],
        cursor: last,
      };
      const inbox = jest
        .fn()
        .mockResolvedValueOnce(first)
        .mockResolvedValueOnce(grant)
        .mockResolvedValueOnce(caught)
        .mockResolvedValue({ ...makeR5Page([], ['older', startId, lastId]), cursor: last });
      const api = makeBaseSessionsApi({ getInboxSync: inbox });
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(<SessionsScreen api={api as never} canOperate />);
        await flushMicrotasks();
      });
      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
      expect(view.root.findAllByProps({ accessibilityLabel: `打开会话 Fixture ${lastId}` }).length).toBeGreaterThan(0);

      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
      const cursors = inbox.mock.calls.map(([request]) => (request as { cursor?: string })?.cursor || '');
      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(cursors).toEqual(['', start, '', last]);
    },
  );

  it.each([
    [false, '0099-12-06T02:00:00.000001', '0099-12-06T02:00:00.000001Z', '0099-12-06t02:00:00.000002Z'],
    [true, '0099-12-06T02:00:00.000001', '0099-12-06T02:00:00.000001Z', '0099-12-06t02:00:00.000002Z'],
    [false, '2026-12-06T02:00:00.000001Z', '2026-12-06 02:00:00.000001', '2026-12-06🌐02:00:00.000002Z'],
    [true, '2026-12-06T02:00:00.000001Z', '2026-12-06 02:00:00.000001', '2026-12-06T02:00,000002Z'],
    [false, '2026-12-06T02:00:00.000001Z', '2026-12-06T03:00:00.000001+00:60', '2026-12-06T02:00:00.000002+00:00:00.500000'],
    [true, '2026-12-06T02:00:00.0000018Z', '2026-12-06T02:00:00.0000011Z', '2026-12-06T02:00:01.000003+00:00:01.0000019'],
  ] as const)(
    'fences equal-instant rows and admits microsecond-newer returns (fullList=%s, newer=%s)',
    async (fullList, ackAt, equalStamp, newerStamp) => {
      jest.useFakeTimers();
      const addListenerSpy = jest
        .spyOn(AppState, 'addEventListener')
        .mockImplementation((() => ({ remove: jest.fn() })) as never);

      const rawFirst = makeR5Page(['x', 'keep'], ['x', 'keep']);
      const first = {
        ...rawFirst,
        cursor: '0099-12-06T01:00:00Z|x',
        items: rawFirst.items.map((s) => ({
          ...s,
          updated_at: '0099-12-06T01:00:00Z',
          last_activity_at: '0099-12-06T01:00:00Z',
        })),
      };
      const equalPage = {
        ...first,
        items: first.items.map((s) => ({ ...s, updated_at: equalStamp })),
      };
      const newerPage = {
        ...first,
        items: first.items.map((s) => ({ ...s, updated_at: newerStamp })),
      };
      const mutate = jest.fn(async () => ({
        session: { ...makeR5Record('x'), archived_at: ackAt, updated_at: ackAt },
      }));
      const inbox = fullList
        ? jest.fn().mockRejectedValue(new AgentHubApiError({ status: 405, code: 'METHOD', message: 'Unsupported' }))
        : jest.fn().mockResolvedValueOnce(first).mockResolvedValue(equalPage);
      const lists = jest
        .fn()
        .mockResolvedValueOnce({ items: first.items })
        .mockResolvedValue({ items: equalPage.items });
      const api = makeBaseSessionsApi({ getInboxSync: inbox, archiveSession: mutate, listSessions: lists });
      let view!: ReturnType<typeof create>;
      await act(async () => {
        view = create(<SessionsScreen api={api as never} canOperate />);
        await flushMicrotasks();
      });
      await pressByLabel(view, '批量选择会话');
      await pressByLabel(view, '选择会话 Fixture x');
      await pressByLabel(view, '归档所选会话');
      await pressByLabel(view, '确认归档 1 个会话');

      const rowVisible = (id: string) =>
        ['选择会话 Fixture ', '打开会话 Fixture '].some(
          (prefix) => view.root.findAllByProps({ accessibilityLabel: `${prefix}${id}` }).length > 0,
        );
      const equalObs = { movedVisible: rowVisible('x'), otherVisible: rowVisible('keep') };

      if (!fullList) {
        inbox.mockResolvedValue(newerPage);
      }
      lists.mockResolvedValue({ items: newerPage.items });
      await act(async () => {
        jest.advanceTimersByTime(15_000);
        await flushMicrotasks();
      });
      const newerObs = { movedVisible: rowVisible('x'), otherVisible: rowVisible('keep') };

      await act(async () => {
        view.unmount();
      });
      addListenerSpy.mockRestore();
      expect(equalObs).toEqual({ movedVisible: false, otherVisible: true });
      expect(newerObs).toEqual({ movedVisible: true, otherVisible: true });
    },
  );

  it('drains 200+1 inbox rows without skipping "a" when Page 1 ends on whitespace-prefixed " z"', async () => {
    jest.useFakeTimers();
    const addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);

    const olderRows = Array.from({ length: 199 }, (_, idx) => ({
      ...makeR5Record(`old-${String(idx).padStart(3, '0')}`),
      updated_at: '2026-12-01T00:00:00Z',
      last_activity_at: '2026-12-01T00:00:00Z',
    }));
    const spaceZRow = {
      ...makeR5Record(' z'),
      updated_at: '2026-12-06T02:00:00.000001+00:00',
      last_activity_at: '2026-12-06T02:00:00.000001+00:00',
    };
    const rowA = {
      ...makeR5Record('a'),
      updated_at: '2026-12-06T02:00:00.000001+00:00',
      last_activity_at: '2026-12-06T02:00:00.000001+00:00',
    };
    const allIds = [...olderRows.map((r) => r.session_id), ' z', 'a'];

    const page1 = {
      archived: false,
      cursor: '2026-12-06T02:00:00.000001+00:00| z',
      has_more: true,
      items: [...olderRows, spaceZRow],
      removed_session_ids: [],
      authorized_session_ids: allIds,
    };
    const page2 = {
      archived: false,
      cursor: '2026-12-06T02:00:00.000001+00:00|a',
      has_more: false,
      items: [rowA],
      removed_session_ids: [],
      authorized_session_ids: allIds,
    };

    const inbox = jest.fn(async (req?: { cursor?: string }) => {
      if (!req?.cursor) return page1;
      if (req.cursor === '2026-12-06T02:00:00.000001+00:00| z') return page2;
      return { ...page2, items: [] };
    });
    const api = makeBaseSessionsApi({ getInboxSync: inbox });
    let view!: ReturnType<typeof create>;
    await act(async () => {
      view = create(<SessionsScreen api={api as never} canOperate />);
      await flushMicrotasks();
    });
    expect(view.root.findAllByProps({ accessibilityLabel: '打开会话 Fixture a' }).length).toBeGreaterThan(0);
    await act(async () => {
      view.unmount();
    });
    addListenerSpy.mockRestore();
  });
});
