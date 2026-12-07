import { AgentHubApiError } from '@agenthub/client-core';
import type { ReactElement } from 'react';
import { AppState } from 'react-native';
import {
  createMobileApi,
  type NativeInboxSyncInput,
  type NativeInboxSyncPayload,
  type NativeSessionSummary,
} from '../api/mobileApi';
import {
  SessionsScreen,
  type MobileInboxSyncStateSnapshot,
} from '../screens/SessionsScreen';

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
jest.mock('../screens/nativeSessionFilePicker', () => ({ pickSessionFile: jest.fn() }));
jest.mock('../screens/useNativeVoiceRecorder', () => ({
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

function makeFernetCursor(tag: string): string {
  const prefix = `gAAAAABp2_mob_${tag}_`;
  return (prefix + 'B'.repeat(248)).slice(0, 248);
}

function makeSession(overrides: Partial<NativeSessionSummary> = {}): NativeSessionSummary {
  return {
    session_id: 'sess-1',
    title: 'Primary Mobile Session 1',
    backend: 'codex',
    worker_id: 'win-pj-redmi',
    session_role: 'primary',
    parent_session_id: null,
    status: 'ready',
    last_activity_at: '2026-12-07T01:00:00Z',
    updated_at: '2026-12-07T01:00:00Z',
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

function createDeferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(ticks = 8) {
  for (let i = 0; i < ticks; i += 1) {
    await Promise.resolve();
  }
}

describe('Phase 2 Mobile Native ACL Token & Composite Pagination State Machine', () => {
  const originalCurrentState = AppState.currentState;
  let addListenerSpy: jest.SpyInstance;

  beforeEach(() => {
    jest.clearAllMocks();
    Object.defineProperty(AppState, 'currentState', {
      configurable: true,
      writable: true,
      value: 'active',
    });
    addListenerSpy = jest
      .spyOn(AppState, 'addEventListener')
      .mockImplementation((() => ({ remove: jest.fn() })) as never);
  });

  afterEach(() => {
    addListenerSpy.mockRestore();
    jest.useRealTimers();
    Object.defineProperty(AppState, 'currentState', {
      configurable: true,
      writable: true,
      value: originalCurrentState,
    });
  });

  it('serializes additive updated_after, session_after, known_acl_token query params and rotates sync scope key on login/logout', async () => {
    const requestedUrls: string[] = [];
    const api = createMobileApi(
      'https://hub.example.com',
      async (input) => {
        const url = String(input);
        requestedUrls.push(url);
        if (url.endsWith('/api/auth/login')) {
          return new Response(
            JSON.stringify({
              user: { id: 'u-1', email: 'owner@example.com', role: 'owner' },
              csrf_token: 'csrf-1',
              space: { space_id: 'space-1', name: 'Personal', slug: 'personal', mode: 'personal', role: 'owner' },
            }),
            { status: 200, headers: { 'content-type': 'application/json' } },
          );
        }
        if (url.endsWith('/api/auth/logout')) {
          return new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { 'content-type': 'application/json' },
          });
        }
        return new Response(
          JSON.stringify({
            archived: false,
            cursor: '2026-12-07T01:00:00Z|sess-1',
            has_more: false,
            items: [],
            removed_session_ids: [],
            authorized_session_ids_omitted: true,
            acl_token: 'at2_abc',
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        );
      },
      'space-1',
    );

    await api.getInboxSync({
      archived: false,
      cursor: '2026-12-07T01:00:00Z|sess-1',
      updated_after: '2026-12-07T01:00:00Z',
      session_after: 'sess-1',
      known_acl_token: 'at2_abc',
      limit: 200,
    });
    expect(requestedUrls[0]).toBe(
      'https://hub.example.com/api/sync/inbox?cursor=2026-12-07T01%3A00%3A00Z%7Csess-1&updated_after=2026-12-07T01%3A00%3A00Z&session_after=sess-1&known_acl_token=at2_abc&limit=200',
    );

    await api.login('owner@example.com', 'password123456');
    const keyLogin1 = api.getSyncScopeKey?.();
    await api.logout('csrf-1');
    const keyLoggedOut = api.getSyncScopeKey?.();
    await api.login('owner@example.com', 'password123456');
    const keyLogin2 = api.getSyncScopeKey?.();

    expect(keyLogin1).toBeTruthy();
    expect(keyLoggedOut).not.toBe(keyLogin1);
    expect(keyLogin2).not.toBe(keyLogin1);
  });

  it('Rule 1: sends known_acl_token="" on cold & continuation pages, pins Page 1 stream_cursor across multi-page drain, and promotes atomically ONLY after has_more=false', async () => {
    jest.useFakeTimers();

    const scPage1 = makeFernetCursor('cold_p1');
    const scPage2 = makeFernetCursor('cold_p2');
    expect(scPage1).toHaveLength(248);
    expect(scPage2).toHaveLength(248);

    const page2Deferred = createDeferred<NativeInboxSyncPayload>();
    const recordedInputs: NativeInboxSyncInput[] = [];
    const promotedSnapshots: MobileInboxSyncStateSnapshot[] = [];

    const s1 = makeSession({ session_id: 'sess-1', title: 'Mobile Alpha', updated_at: '2026-12-07T01:00:00Z' });
    const s2 = makeSession({ session_id: 'sess-2', title: 'Mobile Beta', updated_at: '2026-12-07T01:05:00Z' });

    const getInboxSync = jest.fn(async (input: NativeInboxSyncInput = {}): Promise<NativeInboxSyncPayload> => {
      recordedInputs.push({ ...input });
      if (recordedInputs.length === 1) {
        return {
          archived: false,
          cursor: '2026-12-07T01:00:00Z|sess-1',
          has_more: true,
          items: [s1],
          removed_session_ids: [],
          authorized_session_ids: ['sess-1', 'sess-2'],
          authorized_session_ids_omitted: false,
          acl_token: 'at2_page1_interim',
          stream_cursor: scPage1,
        };
      }
      if (recordedInputs.length === 2) {
        return page2Deferred.promise;
      }
      return {
        archived: false,
        cursor: '2026-12-07T01:05:00Z|sess-2',
        has_more: false,
        items: [],
        removed_session_ids: [],
        authorized_session_ids_omitted: true,
        acl_token: 'at2_page2_final',
        stream_cursor: scPage2,
      };
    });

    const api = makeBaseSessionsApi({ getInboxSync });
    let renderer!: ReturnType<typeof create>;
    await act(async () => {
      renderer = create(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onInboxSyncStateChange={(snap) => promotedSnapshots.push(snap)}
          serverUrl="https://hub.example.com"
          spaceId="space-1"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });

    // Mid-pagination assertion: Page 1 finished and Page 2 was requested, but 0 promotion occurred yet!
    expect(recordedInputs).toHaveLength(2);
    expect(recordedInputs[0]!.known_acl_token).toBeUndefined();
    expect(recordedInputs[1]!).toMatchObject({
      archived: false,
      cursor: '2026-12-07T01:00:00Z|sess-1',
      updated_after: '2026-12-07T01:00:00Z',
      session_after: 'sess-1',
      limit: 200,
    });
    expect(recordedInputs[1]!.known_acl_token).toBeUndefined();
    expect(promotedSnapshots).toHaveLength(0);

    // Complete Page 2 (has_more: false) -> atomic promotion of ("at2_page2_final", ['sess-1', 'sess-2'], scPage1)!
    await act(async () => {
      page2Deferred.resolve({
        archived: false,
        cursor: '2026-12-07T01:05:00Z|sess-2',
        has_more: false,
        items: [s2],
        removed_session_ids: [],
        authorized_session_ids: ['sess-1', 'sess-2'],
        authorized_session_ids_omitted: false,
        acl_token: 'at2_page2_final',
        stream_cursor: scPage2,
      });
      await flushMicrotasks();
    });

    expect(promotedSnapshots).toHaveLength(1);
    expect(promotedSnapshots[0]).toEqual({
      aclToken: 'at2_page2_final',
      provenAuthorizedIds: ['sess-1', 'sess-2'],
      streamCursor: scPage1, // Pinned Page 1 pre-query stream_cursor, NOT scPage2!
      cursor: '2026-12-07T01:05:00Z|sess-2',
    });
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Mobile Alpha' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Mobile Beta' })).not.toThrow();

    // Steady-state next 15s poll sends known_acl_token = "at2_page2_final"
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(recordedInputs).toHaveLength(3);
    expect(recordedInputs[2]!).toMatchObject({
      cursor: '2026-12-07T01:05:00Z|sess-2',
      updated_after: '2026-12-07T01:05:00Z',
      session_after: 'sess-2',
      known_acl_token: 'at2_page2_final',
    });

    await act(async () => {
      renderer.unmount();
    });
  });

  it('Rule 2: when steady-state delta with known_acl_token receives has_more=true && authorized_session_ids_omitted=true, inherits proven set on Page 1, forces known_acl_token="" on Page 2, and reconciles atomically', async () => {
    jest.useFakeTimers();

    const scBoot = makeFernetCursor('r2_boot');
    const scDeltaP1 = makeFernetCursor('r2_dp1');
    const scDeltaP2 = makeFernetCursor('r2_dp2');

    const s1 = makeSession({ session_id: 'sess-1', title: 'Rule2 Keep Session', updated_at: '2026-12-07T02:00:00Z' });
    const s2 = makeSession({ session_id: 'sess-2', title: 'Rule2 Revoke On Page2', updated_at: '2026-12-07T02:01:00Z' });
    const s3 = makeSession({ session_id: 'sess-3', title: 'Rule2 Added On Page2', updated_at: '2026-12-07T02:03:00Z' });

    let phase: 'bootstrap' | 'delta_omitted_multipage' = 'bootstrap';
    const recordedInputs: NativeInboxSyncInput[] = [];
    const promotedSnapshots: MobileInboxSyncStateSnapshot[] = [];

    const getInboxSync = jest.fn(async (input: NativeInboxSyncInput = {}): Promise<NativeInboxSyncPayload> => {
      recordedInputs.push({ ...input });
      if (phase === 'bootstrap') {
        return {
          archived: false,
          cursor: '2026-12-07T02:01:00Z|sess-2',
          has_more: false,
          items: [s1, s2],
          removed_session_ids: [],
          authorized_session_ids: ['sess-1', 'sess-2'],
          authorized_session_ids_omitted: false,
          acl_token: 'at2_r2_v1',
          stream_cursor: scBoot,
        };
      }

      if (input.known_acl_token === 'at2_r2_v1') {
        return {
          archived: false,
          cursor: '2026-12-07T02:02:00Z|sess-1',
          has_more: true,
          items: [{ ...s1, title: 'Rule2 Keep Session Updated', updated_at: '2026-12-07T02:02:00Z' }],
          removed_session_ids: [],
          authorized_session_ids_omitted: true,
          acl_token: 'at2_r2_v1',
          stream_cursor: scDeltaP1,
        };
      }

      // Continuation Page 2 forced known_acl_token = ""!
      return {
        archived: false,
        cursor: '2026-12-07T02:03:00Z|sess-3',
        has_more: false,
        items: [s3],
        removed_session_ids: [],
        authorized_session_ids: ['sess-1', 'sess-3'],
        authorized_session_ids_omitted: false,
        acl_token: 'at2_r2_v2',
        stream_cursor: scDeltaP2,
      };
    });

    const api = makeBaseSessionsApi({ getInboxSync });
    let renderer!: ReturnType<typeof create>;
    await act(async () => {
      renderer = create(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onInboxSyncStateChange={(snap) => promotedSnapshots.push(snap)}
          serverUrl="https://hub.example.com"
          spaceId="space-r2"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });

    phase = 'delta_omitted_multipage';
    recordedInputs.length = 0;
    promotedSnapshots.length = 0;

    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });

    expect(recordedInputs).toHaveLength(2);
    expect(recordedInputs[0]!.known_acl_token).toBe('at2_r2_v1');
    expect(recordedInputs[1]!.known_acl_token).toBeUndefined();
    expect(recordedInputs[1]!).toMatchObject({
      cursor: '2026-12-07T02:02:00Z|sess-1',
      updated_after: '2026-12-07T02:02:00Z',
      session_after: 'sess-1',
    });

    expect(promotedSnapshots).toHaveLength(1);
    expect(promotedSnapshots[0]).toEqual({
      aclToken: 'at2_r2_v2',
      provenAuthorizedIds: ['sess-1', 'sess-3'],
      streamCursor: scDeltaP1, // Pinned Page 1 stream_cursor!
      cursor: '2026-12-07T02:03:00Z|sess-3',
    });

    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Rule2 Keep Session Updated' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Rule2 Added On Page2' })).not.toThrow();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Rule2 Revoke On Page2' })).toThrow();

    await act(async () => {
      renderer.unmount();
    });
  });

  it('Rule 3 & Rule 4: distinguishes authorized_session_ids_omitted=true from true [] full revocation, and resets (aclToken, provenAuthorizedIds, streamCursor) on space/user changes', async () => {
    jest.useFakeTimers();

    const scSpaceA = makeFernetCursor('spaceA');
    const scSpaceB = makeFernetCursor('spaceB');
    const sA = makeSession({ session_id: 'sess-a', title: 'Space A Session', updated_at: '2026-12-07T03:00:00Z' });
    const sB = makeSession({ session_id: 'sess-b', title: 'Space B Session', updated_at: '2026-12-07T03:01:00Z' });

    let mode: 'boot_a' | 'omitted_with_empty_array' | 'true_empty_revocation' | 'boot_b' = 'boot_a';
    const recordedInputs: NativeInboxSyncInput[] = [];
    const promotedSnapshots: MobileInboxSyncStateSnapshot[] = [];

    const getInboxSync = jest.fn(async (input: NativeInboxSyncInput = {}): Promise<NativeInboxSyncPayload> => {
      recordedInputs.push({ ...input });
      if (mode === 'boot_a') {
        return {
          archived: false,
          cursor: '2026-12-07T03:00:00Z|sess-a',
          has_more: false,
          items: [sA],
          removed_session_ids: [],
          authorized_session_ids: ['sess-a'],
          authorized_session_ids_omitted: false,
          acl_token: 'at2_space_a',
          stream_cursor: scSpaceA,
        };
      }
      if (mode === 'omitted_with_empty_array') {
        // Server omits authorized_session_ids (sending [] placeholder + omitted=true) -> MUST keep sess-a!
        return {
          archived: false,
          cursor: '2026-12-07T03:00:00Z|sess-a',
          has_more: false,
          items: [],
          removed_session_ids: [],
          authorized_session_ids: [],
          authorized_session_ids_omitted: true,
          acl_token: 'at2_space_a',
          stream_cursor: scSpaceA,
        };
      }
      if (mode === 'true_empty_revocation') {
        // True full revocation [] (omitted=false) -> MUST immediately clear local visible sessions!
        return {
          archived: false,
          cursor: '2026-12-07T03:00:00Z|sess-a',
          has_more: false,
          items: [],
          removed_session_ids: [],
          authorized_session_ids: [],
          authorized_session_ids_omitted: false,
          acl_token: 'at2_empty',
          stream_cursor: scSpaceA,
        };
      }
      return {
        archived: false,
        cursor: '2026-12-07T03:01:00Z|sess-b',
        has_more: false,
        items: [sB],
        removed_session_ids: [],
        authorized_session_ids: ['sess-b'],
        authorized_session_ids_omitted: false,
        acl_token: 'at2_space_b',
        stream_cursor: scSpaceB,
      };
    });

    const api = makeBaseSessionsApi({ getInboxSync });
    let renderer!: ReturnType<typeof create>;
    await act(async () => {
      renderer = create(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onInboxSyncStateChange={(snap) => promotedSnapshots.push(snap)}
          serverUrl="https://hub.example.com"
          spaceId="space-A"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });

    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Space A Session' })).not.toThrow();

    // 1. Omitted=true with empty array placeholder keeps Space A Session intact!
    mode = 'omitted_with_empty_array';
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(recordedInputs[recordedInputs.length - 1]!.known_acl_token).toBe('at2_space_a');
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Space A Session' })).not.toThrow();

    // 2. Omitted=false with authorized_session_ids=[] immediately clears all visible sessions!
    mode = 'true_empty_revocation';
    await act(async () => {
      jest.advanceTimersByTime(15_000);
      await flushMicrotasks();
    });
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Space A Session' })).toThrow();
    expect(promotedSnapshots[promotedSnapshots.length - 1]!.provenAuthorizedIds).toEqual([]);
    expect(promotedSnapshots[promotedSnapshots.length - 1]!.aclToken).toBe('at2_empty');

    // 3. Rule 4: Switch space-A -> space-B -> back to space-A -> space-A's old aclToken ("at2_empty") was wiped, sends known_acl_token=""!
    mode = 'boot_b';
    recordedInputs.length = 0;
    await act(async () => {
      renderer.update(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onInboxSyncStateChange={(snap) => promotedSnapshots.push(snap)}
          serverUrl="https://hub.example.com"
          spaceId="space-B"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });
    expect(recordedInputs[0]!.known_acl_token).toBeUndefined();
    expect(() => renderer.root.findByProps({ accessibilityLabel: '打开会话 Space B Session' })).not.toThrow();

    mode = 'boot_a';
    recordedInputs.length = 0;
    await act(async () => {
      renderer.update(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-1"
          onInboxSyncStateChange={(snap) => promotedSnapshots.push(snap)}
          serverUrl="https://hub.example.com"
          spaceId="space-A"
          userId="user-1"
        />,
      );
      await flushMicrotasks();
    });
    expect(recordedInputs[0]!.known_acl_token).toBeUndefined();
    expect(recordedInputs[0]!.cursor).toBeUndefined();

    // Switch userId -> also resets cleanly!
    recordedInputs.length = 0;
    await act(async () => {
      renderer.update(
        <SessionsScreen
          api={api as never}
          csrfToken="csrf-2"
          onInboxSyncStateChange={(snap) => promotedSnapshots.push(snap)}
          serverUrl="https://hub.example.com"
          spaceId="space-A"
          userId="user-2"
        />,
      );
      await flushMicrotasks();
    });
    expect(recordedInputs[0]!.known_acl_token).toBeUndefined();
    expect(recordedInputs[0]!.cursor).toBeUndefined();

    await act(async () => {
      renderer.unmount();
    });
  });
});
