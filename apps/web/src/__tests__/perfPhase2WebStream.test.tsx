import { act, cleanup, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../voiceStreaming', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../voiceStreaming')>();
  return {
    ...actual,
    startStreamingVoice: vi.fn(async () => ({ stop: () => {} })),
  };
});

import App from '../App';
import {
  buildInboxSyncUrl,
  buildSpaceStreamUrl,
  clearActiveSpace,
  clearLocalSignOut,
  getStoredSpaceId,
  setAuthenticatedSpace,
  setAuthenticatedUser,
} from '../api';
import {
  STREAM_FALLBACK_POLL_INTERVAL_MS,
  STREAM_HEALTHY_POLL_INTERVAL_MS,
  STREAM_HEARTBEAT_WATCHDOG_MS,
  useSpaceEventStream,
  type EventSourceLike,
} from '../features/sync/useSpaceEventStream';

function makeFernetCursor(tag: string): string {
  const prefix = `gAAAAABp2_${tag}_`;
  return (prefix + 'A'.repeat(248)).slice(0, 248);
}

class MockEventSource implements EventSourceLike {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  static instances: MockEventSource[] = [];

  readonly url: string;
  readonly withCredentials: boolean;
  readyState = MockEventSource.CONNECTING;
  closed = false;
  closeCount = 0;
  private listeners = new Map<string, Set<(event: MessageEvent | Event) => void>>();

  constructor(url: string | URL, init?: EventSourceInit) {
    this.url = String(url);
    this.withCredentials = Boolean(init?.withCredentials);
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent | Event) => void): void {
    let set = this.listeners.get(type);
    if (!set) {
      set = new Set();
      this.listeners.set(type, set);
    }
    set.add(listener);
  }

  removeEventListener(type: string, listener: (event: MessageEvent | Event) => void): void {
    this.listeners.get(type)?.delete(listener);
  }

  close(): void {
    this.closed = true;
    this.closeCount += 1;
    this.readyState = MockEventSource.CLOSED;
  }

  emitOpen(): void {
    if (this.closed) return;
    this.readyState = MockEventSource.OPEN;
    this.dispatch('open', new Event('open'));
  }

  emitNamed(type: string, options: { data?: string; lastEventId?: string } = {}): void {
    if (this.closed) return;
    this.readyState = MockEventSource.OPEN;
    const event = new MessageEvent(type, {
      data: options.data ?? '{}',
      lastEventId: options.lastEventId ?? '',
    });
    this.dispatch(type, event);
  }

  emitError(): void {
    if (this.closed) return;
    this.dispatch('error', new Event('error'));
  }

  private dispatch(type: string, event: MessageEvent | Event): void {
    const handlers = this.listeners.get(type);
    if (!handlers) return;
    for (const handler of Array.from(handlers)) {
      handler(event);
    }
  }
}

function okJson(payload: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(payload), {
      status,
      headers: {
        'content-type': 'application/json',
        'cache-control': 'no-store',
      },
    }),
  );
}

function buildSettingsPayload() {
  return {
    preferences: {
      locale: 'zh-CN',
      theme_mode: 'dark',
      voice_mode: 'standard',
      voice_language: 'zh-CN',
      quick_replies: ['继续'],
    },
    worker_runtime_defaults: {
      max_concurrent_jobs: 2,
      job_poll_interval_seconds: 5,
      heartbeat_interval_seconds: 30,
    },
    options: {
      locales: [{ value: 'zh-CN', label: '简体中文' }],
      theme_modes: [
        { value: 'dark', label: '深色' },
        { value: 'light', label: '浅色' },
      ],
      voice_modes: [{ value: 'standard', label: '标准' }],
      voice_languages: [{ value: 'zh-CN', label: '中文' }],
    },
    limits: {
      max_session_attachments: 5,
      max_session_attachment_bytes: 8388608,
      max_voice_audio_bytes: 12582912,
    },
    features: { work_graph_v2_api_enabled: false },
  };
}

function makeSession(id: string, title: string, updatedAt = '2026-12-07T01:00:00.000Z') {
  return {
    session_id: id,
    backend: 'codex',
    worker_id: 'win-pj-redmi',
    workspace_root: 'E:/Work/AgentHub-OSS',
    project_name: 'AgentHub-OSS',
    namespace: 'default',
    status: 'ready',
    title,
    display_title: title,
    activity_summary: `Summary ${id}`,
    last_message: `Latest reply ${id}`,
    last_role: 'assistant',
    last_activity_at: updatedAt,
    updated_at: updatedAt,
    created_at: updatedAt,
    session_role: 'primary' as const,
    parent_session_id: null,
    metadata: {},
    runtime_metadata: {},
    controls: { model: 'gpt-5.4' },
  };
}

function createDeferred() {
  let resolve!: () => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<void>((res, rej) => {
    resolve = () => res();
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(ticks = 8) {
  for (let i = 0; i < ticks; i += 1) {
    await Promise.resolve();
  }
}

describe('Phase 2 Web SSE Stream & ACL Token State Machine', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    clearActiveSpace();
    clearLocalSignOut();
    setAuthenticatedUser(null, true);
    MockEventSource.instances = [];
    if (!window.HTMLElement.prototype.scrollTo) {
      window.HTMLElement.prototype.scrollTo = () => {};
    }
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('builds composite (updated_after, session_after) inbox URLs and space stream URLs cleanly', () => {
    expect(buildInboxSyncUrl()).toBe('/api/sync/inbox');
    expect(
      buildInboxSyncUrl({
        archived: true,
        cursor: '2026-12-07T01:02:03.456789+00:00|sess:alpha',
        known_acl_token: 'at2_tok123',
      }),
    ).toBe(
      '/api/sync/inbox?archived=true&cursor=2026-12-07T01%3A02%3A03.456789%2B00%3A00%7Csess%3Aalpha&updated_after=2026-12-07T01%3A02%3A03.456789%2B00%3A00&session_after=sess%3Aalpha&known_acl_token=at2_tok123',
    );

    const cursor248 = makeFernetCursor('stream0');
    expect(cursor248).toHaveLength(248);
    expect(buildSpaceStreamUrl('space/team-1', cursor248)).toBe(
      `/api/sync/stream?space_id=space%2Fteam-1&cursor=${encodeURIComponent(cursor248)}`,
    );
  });

  it('coalesces rapid in-flight change events into a single trailing refresh, enforces 40s heartbeat watchdog, and switches 120s <-> 15s polling', async () => {
    vi.useFakeTimers();

    const initialCursor = makeFernetCursor('init0');
    const readyCursor = makeFernetCursor('ready1');
    const c1 = makeFernetCursor('chg1');
    const c2 = makeFernetCursor('chg2');
    const c3 = makeFernetCursor('chg3');
    const c4 = makeFernetCursor('chg4');

    let gatePass1: ReturnType<typeof createDeferred> | null = createDeferred();
    const incrementalCalls: number[] = [];
    const cursorUpdates: string[] = [];
    const disconnectCalls = vi.fn();

    const onIncrementalChange = vi.fn(async () => {
      const callIdx = incrementalCalls.length + 1;
      incrementalCalls.push(callIdx);
      if (callIdx === 1 && gatePass1) {
        await gatePass1.promise;
      }
    });

    const { result, unmount } = renderHook(() =>
      useSpaceEventStream({
        enabled: true,
        spaceId: 'space-coalesce',
        userId: 'user-1',
        initialCursor,
        onCursorChange: (c) => cursorUpdates.push(c),
        onIncrementalChange,
        onFullResync: vi.fn(async () => ({ streamCursor: readyCursor })),
        onAuthRevoked: vi.fn(),
        onStreamDisconnect: disconnectCalls,
        eventSourceFactory: (url, init) => new MockEventSource(url, init),
        random: () => 0.5,
      }),
    );

    expect(MockEventSource.instances).toHaveLength(1);
    const es1 = MockEventSource.instances[0]!;
    expect(es1.withCredentials).toBe(true);
    expect(es1.url).toBe(`/api/sync/stream?space_id=space-coalesce&cursor=${encodeURIComponent(initialCursor)}`);
    expect(result.current.pollIntervalMs).toBe(STREAM_FALLBACK_POLL_INTERVAL_MS);

    // 1. Receive `ready` -> stream healthy (120_000 ms poll), cursor updated to 248-char readyCursor
    act(() => {
      es1.emitOpen();
      es1.emitNamed('ready', { lastEventId: readyCursor });
    });
    expect(result.current.isHealthy).toBe(true);
    expect(result.current.pollIntervalMs).toBe(STREAM_HEALTHY_POLL_INTERVAL_MS);
    expect(result.current.lastCursor).toBe(readyCursor);

    // 2. Emit 4 rapid `change` events while Pass 1 is in flight -> coalesces into Pass 1 + 1 trailing Pass 2!
    act(() => {
      es1.emitNamed('change', { lastEventId: c1 });
      es1.emitNamed('change', { lastEventId: c2 });
      es1.emitNamed('change', { lastEventId: c3 });
      es1.emitNamed('change', { lastEventId: c4 });
    });
    expect(onIncrementalChange).toHaveBeenCalledTimes(1);
    // Cursor has not jumped to c4 before in-flight & trailing refresh complete
    expect(result.current.lastCursor).toBe(readyCursor);

    await act(async () => {
      gatePass1!.resolve();
      gatePass1 = null;
      await flushMicrotasks();
    });
    expect(onIncrementalChange).toHaveBeenCalledTimes(2);
    expect(result.current.lastCursor).toBe(c4);

    // 3. Periodic `heartbeat` every 15s across 75s keeps watchdog alive (0 disconnects)
    for (let i = 0; i < 5; i += 1) {
      act(() => {
        vi.advanceTimersByTime(15_000);
        es1.emitNamed('heartbeat');
      });
    }
    expect(es1.closed).toBe(false);
    expect(result.current.isHealthy).toBe(true);
    expect(result.current.pollIntervalMs).toBe(STREAM_HEALTHY_POLL_INTERVAL_MS);
    expect(disconnectCalls).not.toHaveBeenCalled();

    // 4. Silence for 40_000 ms triggers watchdog -> closes es1, degrades to 15_000 ms polling, triggers delta, and schedules backoff reconnect
    await act(async () => {
      vi.advanceTimersByTime(STREAM_HEARTBEAT_WATCHDOG_MS);
      await flushMicrotasks();
    });
    expect(es1.closed).toBe(true);
    expect(result.current.isHealthy).toBe(false);
    expect(result.current.pollIntervalMs).toBe(STREAM_FALLBACK_POLL_INTERVAL_MS);
    expect(disconnectCalls).toHaveBeenCalledTimes(1);
    expect(onIncrementalChange).toHaveBeenCalledTimes(3);

    // 5. Exponential backoff reconnects with latest confirmed cursor c4; if server returns 503 STREAM_DISABLED (error), stays on 15s fallback
    await act(async () => {
      vi.advanceTimersByTime(1_000);
      await flushMicrotasks();
    });
    expect(MockEventSource.instances).toHaveLength(2);
    const es2 = MockEventSource.instances[1]!;
    expect(es2.url).toBe(`/api/sync/stream?space_id=space-coalesce&cursor=${encodeURIComponent(c4)}`);

    act(() => {
      es2.emitError();
    });
    expect(es2.closed).toBe(true);
    expect(result.current.pollIntervalMs).toBe(STREAM_FALLBACK_POLL_INTERVAL_MS);

    unmount();
  });

  it('executes full 4-view recovery on resync_required/acl_changed (purging deleted timeline items, permissions, and notifications) and retains pre-recovery anchor across mid-recovery failure', async () => {
    vi.stubGlobal('EventSource', MockEventSource);

    const cursorBoot = makeFernetCursor('boot0');
    const cursorPostResyncFail = makeFernetCursor('resync_attempt1');
    const cursorPostResyncOk = makeFernetCursor('resync_attempt2');
    const cursorPostAclOk = makeFernetCursor('acl_ok3');

    const sess1 = makeSession('sess-1', 'Alpha Recovery Session', '2026-12-07T01:00:00.000Z');
    const sess2Granted = makeSession('sess-2', 'Newly Granted Session', '2026-12-07T01:05:00.000Z');

    let serverPhase: 'initial' | 'resync_fail_timeline' | 'resync_all_ok' | 'acl_grant_ok' = 'initial';
    const inboxUrls: string[] = [];
    let permissionListFetches = 0;
    let notificationListFetches = 0;
    let timelineFullFetches = 0;

    const initialTimeline = [
      {
        session_id: 'sess-1',
        seq: 1,
        item_type: 'user_message',
        role: 'user',
        text: '请检查日志状态',
        created_at: '2026-12-07T01:00:00.000Z',
        updated_at: '2026-12-07T01:00:00.000Z',
        payload: {},
      },
      {
        session_id: 'sess-1',
        seq: 2,
        item_type: 'assistant_message',
        role: 'assistant',
        text: '这条已删除消息必须被清除',
        created_at: '2026-12-07T01:00:05.000Z',
        updated_at: '2026-12-07T01:00:05.000Z',
        payload: {},
      },
      {
        session_id: 'sess-1',
        seq: 3,
        item_type: 'assistant_message',
        role: 'assistant',
        text: '保留的有效回复内容',
        created_at: '2026-12-07T01:00:10.000Z',
        updated_at: '2026-12-07T01:00:10.000Z',
        payload: {},
      },
    ];

    const prunedTimelineWithoutSeq2 = [initialTimeline[0]!, initialTimeline[2]!];

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const rawUrl = String(input);
        const parsed = new URL(rawUrl, 'http://localhost');

        if (parsed.pathname === '/api/auth/me') {
          return okJson({
            user: { id: 'u-1', email: 'owner@example.com', role: 'owner' },
            csrf_token: 'csrf-1',
            space: { space_id: 'space-rec', name: 'Recovery Space', slug: 'rec', role: 'owner', is_default: true },
            spaces: [{ space_id: 'space-rec', name: 'Recovery Space', slug: 'rec', role: 'owner', is_default: true }],
          });
        }
        if (parsed.pathname === '/api/settings') return okJson(buildSettingsPayload());
        if (parsed.pathname === '/api/sessions') return okJson({ items: [sess1] });
        if (parsed.pathname === '/api/workers') return okJson({ items: [] });
        if (parsed.pathname === '/api/jobs') return okJson({ items: [] });
        if (parsed.pathname === '/api/events') return okJson({ items: [] });
        if (parsed.pathname === '/api/schedules') return okJson({ items: [] });
        if (parsed.pathname === '/api/providers') return okJson({ items: [] });
        if (parsed.pathname === '/api/permissions') {
          permissionListFetches += 1;
          if (serverPhase === 'initial') {
            return okJson({
              items: [
                {
                  permission_id: 'perm-stale-1',
                  session_id: 'sess-1',
                  worker_id: 'win-pj-redmi',
                  backend: 'codex',
                  kind: 'command_approval',
                  title: '陈旧待清理审批项',
                  description: '需要确认执行',
                  detail: {},
                  actions: {},
                  status: 'pending',
                  response: {},
                  created_at: '2026-12-07T01:00:02.000Z',
                  resolved_at: null,
                },
              ],
            });
          }
          // Deleted/migrated permission purged on server
          return okJson({ items: [] });
        }
        if (parsed.pathname === '/api/notifications') {
          notificationListFetches += 1;
          if (serverPhase === 'initial') {
            return okJson({
              items: [
                {
                  notification_id: 'notif-stale-1',
                  notification_type: 'info',
                  source_type: 'session',
                  source_id: 'sess-1',
                  session_id: 'sess-1',
                  title: '陈旧通知记录',
                  body: '待清理通知内容',
                  severity: 'info',
                  status: 'delivered',
                  created_at: '2026-12-07T01:00:03.000Z',
                  updated_at: '2026-12-07T01:00:03.000Z',
                  delivered_at: '2026-12-07T01:00:03.000Z',
                  read_at: null,
                  acknowledged_at: null,
                  dismissed_at: null,
                },
              ],
            });
          }
          return okJson({ items: [] });
        }
        if (parsed.pathname === '/api/sessions/sess-1/timeline') {
          timelineFullFetches += 1;
          if (serverPhase === 'initial') {
            return okJson({ items: initialTimeline, next_after_seq: 3, has_more: false });
          }
          if (serverPhase === 'resync_fail_timeline') {
            return okJson({ detail: { message: 'Temporary timeline overload' } }, 503);
          }
          return okJson({ items: prunedTimelineWithoutSeq2, next_after_seq: 3, has_more: false });
        }
        if (parsed.pathname === '/api/sync/inbox') {
          inboxUrls.push(`${parsed.pathname}${parsed.search}`);
          if (serverPhase === 'initial') {
            return okJson({
              archived: false,
              cursor: `${sess1.updated_at}|sess-1`,
              has_more: false,
              items: [sess1],
              removed_session_ids: [],
              authorized_session_ids: ['sess-1'],
              authorized_session_ids_omitted: false,
              acl_token: 'at2_init',
              stream_cursor: cursorBoot,
            });
          }
          if (serverPhase === 'resync_fail_timeline') {
            return okJson({
              archived: false,
              cursor: `${sess1.updated_at}|sess-1`,
              has_more: false,
              items: [sess1],
              removed_session_ids: [],
              authorized_session_ids: ['sess-1'],
              authorized_session_ids_omitted: false,
              acl_token: 'at2_resync1',
              stream_cursor: cursorPostResyncFail,
            });
          }
          if (serverPhase === 'resync_all_ok') {
            return okJson({
              archived: false,
              cursor: `${sess1.updated_at}|sess-1`,
              has_more: false,
              items: [sess1],
              removed_session_ids: [],
              authorized_session_ids: ['sess-1'],
              authorized_session_ids_omitted: false,
              acl_token: 'at2_resync2',
              stream_cursor: cursorPostResyncOk,
            });
          }
          return okJson({
            archived: false,
            cursor: `${sess2Granted.updated_at}|sess-2`,
            has_more: false,
            items: [sess1, sess2Granted],
            removed_session_ids: [],
            authorized_session_ids: ['sess-1', 'sess-2'],
            authorized_session_ids_omitted: false,
            acl_token: 'at2_acl3',
            stream_cursor: cursorPostAclOk,
          });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);

    const transcript = await screen.findByLabelText('Transcript');
    expect(await within(transcript).findByText('这条已删除消息必须被清除')).toBeInTheDocument();
    expect(within(transcript).getByText('保留的有效回复内容')).toBeInTheDocument();
    expect(screen.getAllByText(/陈旧待清理审批项/).length).toBeGreaterThan(0);

    // Wait for baseline inbox sync to open EventSource #1 with cursorBoot
    await waitFor(() => expect(MockEventSource.instances).toHaveLength(1));
    const es1 = MockEventSource.instances[0]!;
    expect(es1.url).toBe(`/api/sync/stream?space_id=space-rec&cursor=${encodeURIComponent(cursorBoot)}`);

    act(() => {
      es1.emitOpen();
      es1.emitNamed('ready', { lastEventId: cursorBoot });
    });

    // Step 1: Emit `resync_required` when View 4 (timeline) fails with 503 mid-recovery!
    serverPhase = 'resync_fail_timeline';
    inboxUrls.length = 0;
    const permBefore = permissionListFetches;
    const notifBefore = notificationListFetches;
    const timelineBefore = timelineFullFetches;

    await act(async () => {
      es1.emitNamed('resync_required');
      await flushMicrotasks(12);
    });

    // EventSource #1 was closed IMMEDIATELY, and because View 4 failed, EventSource MUST NOT reopen yet!
    expect(es1.closed).toBe(true);
    expect(MockEventSource.instances).toHaveLength(1);
    expect(inboxUrls[0]).toBe('/api/sync/inbox'); // known_acl_token = "" and cursor = ""!
    expect(permissionListFetches).toBe(permBefore + 1);
    expect(notificationListFetches).toBe(notifBefore + 1);
    expect(timelineFullFetches).toBe(timelineBefore + 1);
    // Deleted timeline item is still present because View 4 failed; recoveryPending stays locked!
    expect(within(transcript).getByText('这条已删除消息必须被清除')).toBeInTheDocument();

    // Step 2: Focus / retry replays ALL 4 views (still sending known_acl_token = ""), succeeds, purges deleted timeline item + stale permission, and reopens EventSource #2 with cursorPostResyncOk!
    serverPhase = 'resync_all_ok';
    inboxUrls.length = 0;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });

    await waitFor(() => expect(MockEventSource.instances).toHaveLength(2));
    expect(inboxUrls[0]).toBe('/api/sync/inbox');
    const es2 = MockEventSource.instances[1]!;
    expect(es2.url).toBe(`/api/sync/stream?space_id=space-rec&cursor=${encodeURIComponent(cursorPostResyncOk)}`);
    await waitFor(() => {
      expect(within(transcript).queryByText('这条已删除消息必须被清除')).not.toBeInTheDocument();
    });
    expect(within(transcript).getByText('保留的有效回复内容')).toBeInTheDocument();
    expect(screen.queryByText(/陈旧待清理审批项/)).not.toBeInTheDocument();

    // Step 3: Emit `acl_changed` -> closes es2 immediately, runs 4-view catch-up with known_acl_token = "", hydrates Newly Granted Session, and opens es3!
    serverPhase = 'acl_grant_ok';
    inboxUrls.length = 0;
    await act(async () => {
      es2.emitOpen();
      es2.emitNamed('acl_changed');
    });

    expect(es2.closed).toBe(true);
    await waitFor(() => expect(MockEventSource.instances).toHaveLength(3));
    expect(inboxUrls[0]).toBe('/api/sync/inbox');
    expect((await screen.findAllByText('Newly Granted Session')).length).toBeGreaterThan(0);
    expect(MockEventSource.instances[2]!.url).toBe(
      `/api/sync/stream?space_id=space-rec&cursor=${encodeURIComponent(cursorPostAclOk)}`,
    );

    view.unmount();
  });

  it('closes EventSource immediately on auth_revoked, clears space/session/storage state, and NEVER reconnects', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.stubGlobal('EventSource', MockEventSource);

    const cursorBoot = makeFernetCursor('auth0');
    const sess1 = makeSession('sess-priv', 'Confidential Session', '2026-12-07T02:00:00.000Z');
    setAuthenticatedSpace('space-priv');
    sessionStorage.setItem('agenthub.assistant.v1:u-priv:space-priv', '{"threadId":"secret"}');

    let syncCallsAfterRevoke = 0;
    let isRevokedPhase = false;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const parsed = new URL(String(input), 'http://localhost');
        if (isRevokedPhase && parsed.pathname.startsWith('/api/sync/')) {
          syncCallsAfterRevoke += 1;
        }
        if (parsed.pathname === '/api/auth/me') {
          return okJson({
            user: { id: 'u-priv', email: 'member@example.com', role: 'operator' },
            csrf_token: 'csrf-priv',
            space: { space_id: 'space-priv', name: 'Private Space', slug: 'priv', role: 'operator', is_default: true },
            spaces: [{ space_id: 'space-priv', name: 'Private Space', slug: 'priv', role: 'operator', is_default: true }],
          });
        }
        if (parsed.pathname === '/api/settings') return okJson(buildSettingsPayload());
        if (parsed.pathname === '/api/sessions') return okJson({ items: [sess1] });
        if (parsed.pathname === '/api/sessions/sess-priv/timeline') {
          return okJson({
            items: [
              {
                session_id: 'sess-priv',
                seq: 1,
                item_type: 'assistant_message',
                role: 'assistant',
                text: '机密对话正文内容',
                created_at: '2026-12-07T02:00:00.000Z',
                payload: {},
              },
            ],
            next_after_seq: 1,
          });
        }
        if (parsed.pathname === '/api/sync/inbox') {
          return okJson({
            archived: false,
            cursor: `${sess1.updated_at}|sess-priv`,
            has_more: false,
            items: [sess1],
            removed_session_ids: [],
            authorized_session_ids: ['sess-priv'],
            authorized_session_ids_omitted: false,
            acl_token: 'at2_priv',
            stream_cursor: cursorBoot,
          });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    expect(await screen.findByText('机密对话正文内容')).toBeInTheDocument();
    await waitFor(() => expect(MockEventSource.instances).toHaveLength(1));

    const es = MockEventSource.instances[0]!;
    act(() => {
      es.emitOpen();
      es.emitNamed('ready', { lastEventId: cursorBoot });
    });

    // Server emits `auth_revoked` within <= 17s of membership revocation!
    isRevokedPhase = true;
    await act(async () => {
      es.emitNamed('auth_revoked');
      await flushMicrotasks();
    });

    expect(es.closed).toBe(true);
    expect(screen.queryByText('Confidential Session')).not.toBeInTheDocument();
    expect(screen.queryByText('机密对话正文内容')).not.toBeInTheDocument();
    expect(getStoredSpaceId()).toBeNull();
    expect(sessionStorage.getItem('agenthub.assistant.v1:u-priv:space-priv')).toBeNull();

    // Advance 5 full minutes + fire focus/visibility events -> 0 EventSource reconnects and 0 /api/sync/* calls!
    await act(async () => {
      vi.advanceTimersByTime(300_000);
      window.dispatchEvent(new Event('focus'));
      document.dispatchEvent(new Event('visibilitychange'));
      await flushMicrotasks();
    });
    expect(MockEventSource.instances).toHaveLength(1);
    expect(syncCallsAfterRevoke).toBe(0);

    view.unmount();
  });

  it('enforces Web pagination & acl_token Rules 1, 2, and 3 (pinning Page 1 stream_cursor, forcing empty token on continuation, and distinguishing omitted vs [])', async () => {
    vi.stubGlobal('EventSource', MockEventSource);

    const scBootP1 = makeFernetCursor('boot_p1');
    const scBootP2 = makeFernetCursor('boot_p2');
    const scDeltaP1 = makeFernetCursor('delta_p1');
    const scDeltaP2 = makeFernetCursor('delta_p2');

    const s1 = makeSession('sess-1', 'Web Session One', '2026-12-07T03:00:00.000Z');
    const s2 = makeSession('sess-2', 'Web Session Two', '2026-12-07T03:01:00.000Z');
    const s3 = makeSession('sess-3', 'Web Session Three', '2026-12-07T03:02:00.000Z');
    const s4 = makeSession('sess-4', 'Web Session Four', '2026-12-07T03:03:00.000Z');

    let stage:
      | 'cold_2page'
      | 'steady_omitted_single'
      | 'steady_omitted_multipage_rule2'
      | 'true_empty_revocation_rule3' = 'cold_2page';

    const recordedInboxParams: Array<{
      cursor: string;
      updated_after: string;
      session_after: string;
      known_acl_token: string;
    }> = [];

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const parsed = new URL(String(input), 'http://localhost');
        if (parsed.pathname === '/api/auth/me') {
          return okJson({
            user: { id: 'u-rules', email: 'owner@example.com', role: 'owner' },
            csrf_token: 'csrf-rules',
            space: { space_id: 'space-rules', name: 'Rules Space', slug: 'rules', role: 'owner', is_default: true },
            spaces: [{ space_id: 'space-rules', name: 'Rules Space', slug: 'rules', role: 'owner', is_default: true }],
          });
        }
        if (parsed.pathname === '/api/settings') return okJson(buildSettingsPayload());
        if (parsed.pathname === '/api/sessions') return okJson({ items: [] });
        if (parsed.pathname.includes('/timeline')) return okJson({ items: [], next_after_seq: 0 });
        if (parsed.pathname.startsWith('/api/sync/session/')) {
          return okJson({ session: s1, items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        if (parsed.pathname === '/api/sync/inbox') {
          const req = {
            cursor: parsed.searchParams.get('cursor') ?? '',
            updated_after: parsed.searchParams.get('updated_after') ?? '',
            session_after: parsed.searchParams.get('session_after') ?? '',
            known_acl_token: parsed.searchParams.get('known_acl_token') ?? '',
          };
          recordedInboxParams.push(req);

          if (stage === 'cold_2page') {
            if (recordedInboxParams.length === 1) {
              return okJson({
                archived: false,
                cursor: `${s1.updated_at}|sess-1`,
                has_more: true,
                items: [s1],
                removed_session_ids: [],
                authorized_session_ids: ['sess-1', 'sess-2'],
                authorized_session_ids_omitted: false,
                acl_token: 'at2_boot_p1',
                stream_cursor: scBootP1,
              });
            }
            return okJson({
              archived: false,
              cursor: `${s2.updated_at}|sess-2`,
              has_more: false,
              items: [s2],
              removed_session_ids: [],
              authorized_session_ids: ['sess-1', 'sess-2'],
              authorized_session_ids_omitted: false,
              acl_token: 'at2_boot_final',
              stream_cursor: scBootP2,
            });
          }

          if (stage === 'steady_omitted_single') {
            // Rule 3: authorized_session_ids_omitted: true (even if authorized_session_ids is [] on wire!) preserves proven sessions!
            return okJson({
              archived: false,
              cursor: req.cursor,
              has_more: false,
              items: [],
              removed_session_ids: [],
              authorized_session_ids: [],
              authorized_session_ids_omitted: true,
              acl_token: 'at2_boot_final',
              stream_cursor: scBootP2,
            });
          }

          if (stage === 'steady_omitted_multipage_rule2') {
            // Rule 2: Page 1 sent with known_acl_token = "at2_boot_final" receives has_more: true && authorized_session_ids_omitted: true!
            if (req.known_acl_token === 'at2_boot_final') {
              return okJson({
                archived: false,
                cursor: `${s3.updated_at}|sess-3`,
                has_more: true,
                items: [{ ...s1, title: 'Web Session One Updated', display_title: 'Web Session One Updated' }],
                removed_session_ids: [],
                authorized_session_ids_omitted: true,
                acl_token: 'at2_boot_final',
                stream_cursor: scDeltaP1,
              });
            }
            // Page 2 MUST arrive with known_acl_token === "" and receive full authoritative set!
            return okJson({
              archived: false,
              cursor: `${s4.updated_at}|sess-4`,
              has_more: false,
              items: [s3, s4],
              removed_session_ids: [],
              authorized_session_ids: ['sess-1', 'sess-3', 'sess-4'], // sess-2 revoked on Page 2!
              authorized_session_ids_omitted: false,
              acl_token: 'at2_rule2_final',
              stream_cursor: scDeltaP2,
            });
          }

          // Rule 3: True full revocation (authorized_session_ids_omitted: false && authorized_session_ids: [])
          return okJson({
            archived: false,
            cursor: req.cursor,
            has_more: false,
            items: [],
            removed_session_ids: [],
            authorized_session_ids: [],
            authorized_session_ids_omitted: false,
            acl_token: 'at2_empty_all',
            stream_cursor: scDeltaP2,
          });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);

    // Rule 1 verification: Cold 2-page drain sent known_acl_token="" on BOTH pages, composite cursor on Page 2, and pinned Page 1's scBootP1 (NOT scBootP2)!
    await waitFor(() => expect(MockEventSource.instances).toHaveLength(1));
    expect((await screen.findAllByText('Web Session Two')).length).toBeGreaterThan(0);
    expect(recordedInboxParams).toHaveLength(2);
    expect(recordedInboxParams[0]!.known_acl_token).toBe('');
    expect(recordedInboxParams[1]!).toEqual({
      cursor: `${s1.updated_at}|sess-1`,
      updated_after: s1.updated_at,
      session_after: 'sess-1',
      known_acl_token: '',
    });
    expect(MockEventSource.instances[0]!.url).toBe(
      `/api/sync/stream?space_id=space-rules&cursor=${encodeURIComponent(scBootP1)}`,
    );

    // Rule 3 (omitted=true): Steady-state single-page delta sends known_acl_token="at2_boot_final" and preserves sessions despite [] in omitted response
    stage = 'steady_omitted_single';
    recordedInboxParams.length = 0;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      await flushMicrotasks(10);
    });
    expect(recordedInboxParams).toHaveLength(1);
    expect(recordedInboxParams[0]!.known_acl_token).toBe('at2_boot_final');
    expect(screen.getAllByText('Web Session One').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Web Session Two').length).toBeGreaterThan(0);

    // Rule 2: Steady-state delta receives has_more=true && omitted=true on Page 1 -> forces known_acl_token="" on Page 2, reconciles all pages, promotes at2_rule2_final
    stage = 'steady_omitted_multipage_rule2';
    recordedInboxParams.length = 0;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(screen.getAllByText('Web Session Four').length).toBeGreaterThan(0));
    expect(recordedInboxParams).toHaveLength(2);
    expect(recordedInboxParams[0]!.known_acl_token).toBe('at2_boot_final');
    expect(recordedInboxParams[1]!.known_acl_token).toBe('');
    expect(recordedInboxParams[1]!.updated_after).toBe(s3.updated_at);
    expect(recordedInboxParams[1]!.session_after).toBe('sess-3');
    expect(screen.queryByText('Web Session Two')).not.toBeInTheDocument();

    // Rule 3 (omitted=false && authorized_session_ids=[]): True full revocation immediately clears all local visible sessions, and proves at2_rule2_final was promoted!
    stage = 'true_empty_revocation_rule3';
    recordedInboxParams.length = 0;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      await flushMicrotasks(10);
    });
    expect(recordedInboxParams[0]!.known_acl_token).toBe('at2_rule2_final');
    await waitFor(() => {
      expect(screen.queryByText('Web Session One Updated')).not.toBeInTheDocument();
      expect(screen.queryByText('Web Session Three')).not.toBeInTheDocument();
      expect(screen.queryByText('Web Session Four')).not.toBeInTheDocument();
    });

    view.unmount();
  });

  it('enforces Rule 4 on Web: resets stream cursor and closes old EventSource when spaceId or userId changes', async () => {
    const cursorA = makeFernetCursor('spaceA_0');
    const cursorB = makeFernetCursor('spaceB_0');

    const { result, rerender, unmount } = renderHook(
      (props: { spaceId: string; userId: string; initialCursor: string }) =>
        useSpaceEventStream({
          enabled: true,
          spaceId: props.spaceId,
          userId: props.userId,
          initialCursor: props.initialCursor,
          onIncrementalChange: vi.fn(async () => undefined),
          onFullResync: vi.fn(async () => ({ streamCursor: props.initialCursor })),
          onAuthRevoked: vi.fn(),
          eventSourceFactory: (url, init) => new MockEventSource(url, init),
        }),
      {
        initialProps: { spaceId: 'space-alpha', userId: 'user-1', initialCursor: cursorA },
      },
    );

    expect(MockEventSource.instances).toHaveLength(1);
    const esAlpha = MockEventSource.instances[0]!;
    act(() => {
      esAlpha.emitOpen();
      esAlpha.emitNamed('ready', { lastEventId: cursorA });
    });
    expect(result.current.lastCursor).toBe(cursorA);
    expect(result.current.isHealthy).toBe(true);

    // Switch spaceId -> closes esAlpha immediately and opens fresh EventSource for space-beta without leaking cursorA
    rerender({ spaceId: 'space-beta', userId: 'user-1', initialCursor: '' });
    expect(esAlpha.closed).toBe(true);
    expect(result.current.lastCursor).toBe('');
    expect(MockEventSource.instances).toHaveLength(2);
    expect(MockEventSource.instances[1]!.url).toBe('/api/sync/stream?space_id=space-beta&cursor=');

    // Switch userId -> closes esBeta immediately and opens fresh EventSource for user-2
    rerender({ spaceId: 'space-beta', userId: 'user-2', initialCursor: cursorB });
    expect(MockEventSource.instances[1]!.closed).toBe(true);
    expect(MockEventSource.instances).toHaveLength(3);
    expect(MockEventSource.instances[2]!.url).toBe(
      `/api/sync/stream?space_id=space-beta&cursor=${encodeURIComponent(cursorB)}`,
    );

    unmount();
  });
});
