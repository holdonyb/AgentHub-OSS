import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Profiler } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const dialogFocusSpy = vi.hoisted(() => ({ count: 0 }));
const streamingVoiceHooks = vi.hoisted(() => ({
  onStart: null as (() => void) | null,
  onPartialText: null as ((text: string, fullData?: unknown) => void) | null,
  onClose: null as (() => void) | null,
}));

vi.mock('./useDialogFocus', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./useDialogFocus')>();
  return {
    ...actual,
    useDialogFocus: (...args: Parameters<typeof actual.useDialogFocus>) => {
      dialogFocusSpy.count += 1;
      return actual.useDialogFocus(...args);
    },
  };
});

vi.mock('./voiceStreaming', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./voiceStreaming')>();
  return {
    ...actual,
    startStreamingVoice: vi.fn(async (opts: Parameters<typeof actual.startStreamingVoice>[0]) => {
      streamingVoiceHooks.onStart = opts.onStart ?? null;
      streamingVoiceHooks.onPartialText = opts.onPartialText ?? null;
      streamingVoiceHooks.onClose = opts.onClose ?? null;
      opts.onStart?.();
      return {
        stop: () => {
          opts.onClose?.();
        },
      };
    }),
  };
});

import App from './App';
import { clearActiveSpace, clearLocalSignOut } from './api';
import * as apiMod from './api';
import { AhrfFlags, AhrfFrameKind, encodeAhrfFrame } from './features/remote-assist/ahrfClient';
import { RemoteAssistModal } from './features/remote-assist/RemoteAssistModal';

function okJson(payload: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(payload), {
      status,
      headers: { 'content-type': 'application/json' },
    }),
  );
}

function buildSettingsPayload(voiceMode: 'standard' | 'streaming' = 'streaming') {
  return {
    preferences: {
      locale: 'zh-CN',
      theme_mode: 'dark',
      voice_mode: voiceMode,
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
      voice_modes: [
        { value: 'streaming', label: '流式' },
        { value: 'standard', label: '标准' },
      ],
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

function buildSessions(count: number) {
  const backends = ['codex', 'claude', 'gemini', 'kimi'];
  const baseMs = Date.UTC(2026, 11, 5, 10, 0, 0);
  return Array.from({ length: count }, (_, idx) => {
    const iso = new Date(baseMs - idx * 1000).toISOString();
    return {
      session_id: `sess-${String(idx).padStart(4, '0')}`,
      backend: backends[idx % backends.length],
      worker_id: 'win-pj-redmi',
      workspace_root: 'E:/Work/AgentHub-OSS',
      project_name: 'AgentHub-OSS',
      namespace: 'default',
      status: idx % 11 === 0 ? 'running' : 'ready',
      title: `Session ${idx} perf item`,
      display_title: `Session ${idx} perf item`,
      activity_summary: `Latest step ${idx}`,
      last_message: `Assistant message ${idx}`,
      last_role: 'assistant',
      last_activity_at: iso,
      updated_at: iso,
      created_at: iso,
      session_role: 'primary',
      parent_session_id: null,
      metadata: {},
      runtime_metadata: {},
      controls: { model: 'gpt-5.4' },
    };
  });
}

class MockWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  static instances: MockWebSocket[] = [];

  readonly url: string;
  binaryType: BinaryType = 'blob';
  readyState = MockWebSocket.CONNECTING;
  sent: string[] = [];
  closed = false;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.closed = true;
    this.readyState = MockWebSocket.CLOSED;
  }

  openNow(): void {
    this.readyState = MockWebSocket.OPEN;
    this.onopen?.(new Event('open'));
  }

  emitServerMessage(data: unknown): void {
    this.onmessage?.(new MessageEvent('message', { data }));
  }
}

describe('Phase 1 Client Performance & Sync Contracts', () => {
  const origClientHeightDesc = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight');

  beforeEach(() => {
    localStorage.clear();
    clearActiveSpace();
    clearLocalSignOut();
    dialogFocusSpy.count = 0;
    MockWebSocket.instances = [];
    if (!window.HTMLElement.prototype.scrollTo) {
      window.HTMLElement.prototype.scrollTo = () => {};
    }
  });

  afterEach(() => {
    cleanup();
    if (origClientHeightDesc) {
      Object.defineProperty(HTMLElement.prototype, 'clientHeight', origClientHeightDesc);
    }
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('isolates ReplyComposer typing, streaming voice partials, and per-session drafts with 0 AppSession root renders', async () => {
    const sessions = buildSessions(20);
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith('/api/auth/me')) {
          return okJson({
            user: { id: 'u-1', email: 'owner@example.com', role: 'owner' },
            csrf_token: 'csrf-1',
            space: { space_id: 'space-1', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'space-1', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.endsWith('/api/settings')) {
          return okJson(buildSettingsPayload('streaming'));
        }
        if (url.includes('/api/sessions') && !url.includes('/timeline')) return okJson({ items: sessions });
        if (url.endsWith('/api/workers')) {
          return okJson({
            items: [
              {
                worker_id: 'win-pj-redmi',
                machine_name: 'PJ-RedmiBook',
                os: 'windows',
                status: 'online',
                reachable_backends: ['codex', 'claude', 'gemini', 'kimi'],
                workspace_roots: ['E:/Work/AgentHub-OSS'],
                capabilities: { codex: true },
                last_heartbeat_at: '2026-12-05T10:00:00Z',
              },
            ],
          });
        }
        if (url.endsWith('/api/providers')) return okJson({ items: [] });
        if (url.endsWith('/api/jobs')) return okJson({ items: [] });
        if (url.endsWith('/api/events')) return okJson({ items: [] });
        if (url.endsWith('/api/schedules')) return okJson({ items: [] });
        if (url.endsWith('/api/permissions')) return okJson({ items: [] });
        if (url.includes('/timeline')) return okJson({ items: [], next_after_seq: 0 });
        if (url.endsWith('/api/voice/stream-auth')) {
          return okJson({ ws_url: 'wss://voice.example/stream', app_key: 'k', access_key: 'a', resource_id: 'r' });
        }
        if (url.includes('/api/sync/inbox')) {
          return okJson({ archived: false, cursor: `${sessions[0]!.updated_at}|${sessions[0]!.session_id}`, has_more: false, items: [], removed_session_ids: [] });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    const replyBox = (await screen.findByLabelText('回复当前会话')) as HTMLTextAreaElement;
    await waitFor(() => expect(replyBox.disabled).toBe(false));

    // 1. Typing 10 characters triggers 0 AppSession root renders
    dialogFocusSpy.count = 0;
    for (let i = 1; i <= 10; i += 1) {
      fireEvent.change(replyBox, { target: { value: 'hello perf'.slice(0, i) } });
    }
    expect(replyBox.value).toBe('hello perf');
    expect(dialogFocusSpy.count).toBe(0);

    // 2. Streaming voice partial updates trigger 0 AppSession root renders
    const voiceBtn = screen.getByRole('button', { name: '语音' });
    await act(async () => {
      fireEvent.click(voiceBtn);
      await Promise.resolve();
    });
    expect(streamingVoiceHooks.onPartialText).toBeTypeOf('function');

    dialogFocusSpy.count = 0;
    const partials = ['帮', '帮我', '帮我检', '帮我检查', '帮我检查性', '帮我检查性能'];
    for (const partial of partials) {
      act(() => {
        streamingVoiceHooks.onPartialText?.(partial);
      });
    }
    expect(replyBox.value).toBe('hello perf\n帮我检查性能');
    expect(dialogFocusSpy.count).toBe(0);

    act(() => {
      streamingVoiceHooks.onClose?.();
    });

    // 3. Per-session draft persistence across session switches
    fireEvent.click(screen.getByRole('button', { name: /Session 1 perf item/ }));
    await waitFor(() => expect(replyBox.value).toBe(''));
    fireEvent.change(replyBox, { target: { value: 'second session draft' } });
    expect(replyBox.value).toBe('second session draft');

    fireEvent.click(screen.getByRole('button', { name: /Session 0 perf item/ }));
    await waitFor(() => expect(replyBox.value).toBe('hello perf\n帮我检查性能'));

    view.unmount();
  });

  it('virtualizes 3,888 sessions (<= 80 mounted rows) in 720px/800px viewports while falling back to full list when clientHeight === 0', async () => {
    const sessions500 = buildSessions(500);
    const sessions3888 = buildSessions(3888);
    let activeSessions = sessions500;
    let viewportHeight = 0;

    Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
      configurable: true,
      get() {
        if (this instanceof HTMLElement && this.classList?.contains('session-list')) {
          return viewportHeight;
        }
        return origClientHeightDesc?.get ? origClientHeightDesc.get.call(this) : 0;
      },
    });

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith('/api/auth/me')) {
          return okJson({
            user: { id: 'u-1', email: 'owner@example.com', role: 'owner' },
            csrf_token: 'csrf-1',
            space: { space_id: 'space-1', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'space-1', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.endsWith('/api/settings')) {
          return okJson(buildSettingsPayload('streaming'));
        }
        if (url.includes('/api/sessions') && !url.includes('/timeline')) return okJson({ items: activeSessions });
        if (url.endsWith('/api/workers')) {
          return okJson({
            items: [{
              worker_id: 'win-pj-redmi',
              machine_name: 'PJ-RedmiBook',
              os: 'windows',
              status: 'online',
              reachable_backends: ['codex', 'claude', 'gemini', 'kimi'],
              workspace_roots: ['E:/Work/AgentHub-OSS'],
              capabilities: { codex: true },
              last_heartbeat_at: '2026-12-05T10:00:00Z',
            }],
          });
        }
        if (url.includes('/timeline')) return okJson({ items: [], next_after_seq: 0 });
        return okJson({ items: [] });
      }),
    );

    // A1. Unmeasured JSDOM fallback (clientHeight === 0) renders all 500 rows
    viewportHeight = 0;
    activeSessions = sessions500;
    const unmeasured500View = render(<App />);
    await waitFor(() => {
      expect(unmeasured500View.container.querySelector('.session-count-inline')?.textContent ?? '').toContain('500');
      expect(unmeasured500View.container.querySelectorAll('.session-row').length).toBe(500);
    });
    unmeasured500View.unmount();

    // A2. Measured 720px viewport with 500 sessions derives capacity from viewport and mounts <= 80 virtualized rows
    viewportHeight = 720;
    activeSessions = sessions500;
    const measured500View = render(<App />);
    await waitFor(() => {
      expect(measured500View.container.querySelector('.session-count-inline')?.textContent ?? '').toContain('500');
      expect(measured500View.container.querySelectorAll('.session-row').length).toBeGreaterThan(0);
    });
    expect(measured500View.container.querySelectorAll('.session-row').length).toBeLessThanOrEqual(80);
    measured500View.unmount();

    // B1. Measured 720px viewport with 3,888 sessions mounts <= 80 rows
    viewportHeight = 720;
    activeSessions = sessions3888;
    const measured720View = render(<App />);
    await waitFor(() => {
      expect(measured720View.container.querySelector('.session-count-inline')?.textContent ?? '').toContain('3888');
      expect(measured720View.container.querySelectorAll('.session-row').length).toBeGreaterThan(0);
    });
    expect(measured720View.container.querySelectorAll('.session-row').length).toBeLessThanOrEqual(80);
    measured720View.unmount();

    // B2. Measured 800px viewport with 3,888 sessions mounts <= 80 rows and reaches row 3,887 on scroll-to-bottom
    viewportHeight = 800;
    activeSessions = sessions3888;
    const measuredView = render(<App />);
    await waitFor(() => {
      expect(measuredView.container.querySelector('.session-count-inline')?.textContent ?? '').toContain('3888');
      expect(measuredView.container.querySelectorAll('.session-row').length).toBeGreaterThan(0);
    });

    const initialMountedCount = measuredView.container.querySelectorAll('.session-row').length;
    expect(initialMountedCount).toBeLessThanOrEqual(80);
    expect(measuredView.container.textContent).toContain('Session 0 perf item');

    // Enable bulk selection at top, select all visible (3,888), then scroll to very bottom and verify selection persists across unmounted rows
    fireEvent.click(screen.getByRole('button', { name: '批量选择' }));
    fireEvent.click(screen.getByRole('button', { name: '全选当前列表' }));
    expect(measuredView.container.querySelector('.session-bulk-count')?.textContent).toContain('3888');

    const sessionListEl = measuredView.container.querySelector('aside.session-list') as HTMLElement;
    sessionListEl.scrollTop = 3888 * 76;
    fireEvent.scroll(sessionListEl);

    await waitFor(() => {
      expect(measuredView.container.textContent).toContain('Session 3887 perf item');
    });
    const bottomMountedCount = measuredView.container.querySelectorAll('.session-row').length;
    expect(bottomMountedCount).toBeLessThanOrEqual(80);
    expect(measuredView.container.querySelector('.session-bulk-count')?.textContent).toContain('3888');

    measuredView.unmount();
  });

  it('drains multi-page /api/sync/inbox across empty archive pages, legacy servers without has_more, and newly-granted older sessions', async () => {
    const baseSession = buildSessions(1)[0]!;
    let syncPhase: 'new_server_multipage' | 'legacy_multipage' | 'newly_granted_older' = 'new_server_multipage';
    let inboxCallsInPhase: string[] = [];

    const olderGrantedSession = {
      ...baseSession,
      session_id: 'sess-older-granted',
      title: 'Older newly granted project session',
      display_title: 'Older newly granted project session',
      updated_at: '2026-11-01T00:00:00.000Z',
      last_activity_at: '2026-11-01T00:00:00.000Z',
    };

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith('/api/auth/me')) {
          return okJson({
            user: { id: 'u-1', email: 'owner@example.com', role: 'owner' },
            csrf_token: 'csrf-1',
            space: { space_id: 'space-1', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'space-1', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.endsWith('/api/settings')) {
          return okJson(buildSettingsPayload('streaming'));
        }
        if (url.includes('/api/sessions') && !url.includes('/timeline')) return okJson({ items: [baseSession] });
        if (url.endsWith('/api/workers')) return okJson({ items: [] });
        if (url.includes('/timeline')) return okJson({ items: [], next_after_seq: 0 });
        if (url.includes('/api/sync/permissions')) return okJson({ cursor: '', items: [] });
        if (url.includes('/api/sync/session/')) {
          return okJson({ session: baseSession, items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        if (url.includes('/api/sync/status')) return okJson({ selected_timeline_digest: '' });
        if (url.includes('/api/sync/inbox')) {
          inboxCallsInPhase.push(url);
          const parsed = new URL(url, 'http://localhost');
          const cursor = parsed.searchParams.get('cursor') ?? '';

          if (syncPhase === 'new_server_multipage') {
            // Page 1: empty items (archive-filtered page), but has_more: true and cursor advances!
            if (inboxCallsInPhase.length === 1) {
              return okJson({
                archived: false,
                cursor: '2026-12-06T01:00:00.000Z|sess-archived-skip',
                has_more: true,
                items: [],
                removed_session_ids: [],
              });
            }
            // Page 2: delivers new active session with has_more: false
            return okJson({
              archived: false,
              cursor: '2026-12-06T01:01:00.000Z|sess-page-2',
              has_more: false,
              items: [{
                ...baseSession,
                session_id: 'sess-page-2',
                title: 'Delivered on page 2 after empty page 1',
                display_title: 'Delivered on page 2 after empty page 1',
                updated_at: '2026-12-06T01:01:00.000Z',
                last_activity_at: '2026-12-06T01:01:00.000Z',
              }],
              removed_session_ids: [],
            });
          }

          if (syncPhase === 'legacy_multipage') {
            // Legacy v1.4.1 server omits `has_more` — drains until cursor === prevCursor
            if (cursor === '2026-12-06T01:01:00.000Z|sess-page-2') {
              return okJson({
                archived: false,
                cursor: '2026-12-06T01:02:00.000Z|sess-legacy-p1',
                items: [{
                  ...baseSession,
                  session_id: 'sess-legacy-p1',
                  title: 'Legacy page 1 session',
                  display_title: 'Legacy page 1 session',
                  updated_at: '2026-12-06T01:02:00.000Z',
                  last_activity_at: '2026-12-06T01:02:00.000Z',
                }],
                removed_session_ids: [],
              });
            }
            return okJson({
              archived: false,
              cursor: '2026-12-06T01:02:00.000Z|sess-legacy-p1',
              items: [],
              removed_session_ids: [],
            });
          }

          // Phase 3: authorized_session_ids includes older session missing from cursor delta
          if (cursor) {
            return okJson({
              archived: false,
              cursor,
              has_more: false,
              items: [],
              removed_session_ids: [],
              authorized_session_ids: [baseSession.session_id, 'sess-page-2', 'sess-legacy-p1', 'sess-older-granted'],
            });
          }
          return okJson({
            archived: false,
            cursor: '2026-12-06T01:02:00.000Z|sess-legacy-p1',
            has_more: false,
            items: [olderGrantedSession, baseSession],
            removed_session_ids: [],
            authorized_session_ids: [baseSession.session_id, 'sess-page-2', 'sess-legacy-p1', 'sess-older-granted'],
          });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    expect((await screen.findAllByText('Session 0 perf item')).length).toBeGreaterThan(0);

    // Trigger sync #1: drains empty page 1 + non-empty page 2
    inboxCallsInPhase = [];
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('Delivered on page 2 after empty page 1')).length).toBeGreaterThan(0);
    expect(inboxCallsInPhase.length).toBe(2);

    // Trigger sync #2: legacy server without has_more drains until cursor stabilizes
    syncPhase = 'legacy_multipage';
    inboxCallsInPhase = [];
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('Legacy page 1 session')).length).toBeGreaterThan(0);
    expect(inboxCallsInPhase.length).toBe(2);

    // Trigger sync #3: newly-granted older session in authorized_session_ids triggers cursorless catch-up
    syncPhase = 'newly_granted_older';
    inboxCallsInPhase = [];
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('Older newly granted project session')).length).toBeGreaterThan(0);

    view.unmount();
  });

  it('drains >200 inbox pages with final-page revocation filtering, retries transient 503 grant catch-up, and falls back to /api/sessions?include_subagents=true on 404', async () => {
    const baseSession = buildSessions(1)[0]!;
    let mode: 'drain_205_with_revocation' | 'grant_503_then_ok' | 'unsupported_404_fallback' = 'drain_205_with_revocation';
    let inboxCalls: string[] = [];
    let sessionListCalls: string[] = [];
    let failGrantCatchUpOnce = true;

    const revokedOnPage205 = {
      ...baseSession,
      session_id: 'sess-revoked-p1',
      title: 'Transient Page 1 Revoked Session',
      display_title: 'Transient Page 1 Revoked Session',
      updated_at: '2026-12-06T02:00:01.000Z',
      last_activity_at: '2026-12-06T02:00:01.000Z',
    };
    const finalPage205Session = {
      ...baseSession,
      session_id: 'sess-survived-p205',
      title: 'Page 205 Survived Session',
      display_title: 'Page 205 Survived Session',
      updated_at: '2026-12-06T02:03:25.000Z',
      last_activity_at: '2026-12-06T02:03:25.000Z',
    };
    const retriedOlderSession = {
      ...baseSession,
      session_id: 'sess-older-503-retry',
      title: 'Retried After 503 Grant Session',
      display_title: 'Retried After 503 Grant Session',
      updated_at: '2026-10-15T00:00:00.000Z',
      last_activity_at: '2026-10-15T00:00:00.000Z',
    };
    const fallbackPrimarySession = {
      ...baseSession,
      session_id: 'sess-fallback-404',
      title: 'Fallback 404 Primary Session',
      display_title: 'Fallback 404 Primary Session',
      updated_at: '2026-12-06T03:00:00.000Z',
      last_activity_at: '2026-12-06T03:00:00.000Z',
    };
    const fallbackSubagentSession = {
      ...baseSession,
      session_id: 'sess-fallback-sub-1',
      title: 'Fallback Child Subagent',
      display_title: 'Fallback Child Subagent',
      session_role: 'subagent',
      parent_session_id: 'sess-fallback-404',
      updated_at: '2026-12-06T03:00:01.000Z',
      last_activity_at: '2026-12-06T03:00:01.000Z',
    };

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith('/api/auth/me')) {
          return okJson({
            user: { id: 'u-1', email: 'owner@example.com', role: 'owner' },
            csrf_token: 'csrf-1',
            space: { space_id: 'space-1', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'space-1', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.endsWith('/api/settings')) return okJson(buildSettingsPayload('streaming'));
        if (url.includes('/api/sessions') && !url.includes('/timeline')) {
          sessionListCalls.push(url);
          if (mode === 'unsupported_404_fallback') {
            return okJson({ items: [baseSession, fallbackPrimarySession, fallbackSubagentSession] });
          }
          return okJson({ items: [baseSession] });
        }
        if (url.endsWith('/api/workers')) return okJson({ items: [] });
        if (url.includes('/timeline')) return okJson({ items: [], next_after_seq: 0 });
        if (url.includes('/api/sync/permissions')) return okJson({ cursor: '', items: [] });
        if (url.includes('/api/sync/session/')) {
          return okJson({ session: baseSession, items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        if (url.includes('/api/sync/status')) return okJson({ selected_timeline_digest: '' });
        if (url.includes('/api/sync/inbox')) {
          inboxCalls.push(url);
          const parsed = new URL(url, 'http://localhost');
          const cursor = parsed.searchParams.get('cursor') ?? '';

          if (mode === 'drain_205_with_revocation') {
            const pageNum = inboxCalls.length;
            const pageCursor = `2026-12-06T02:00:00.000Z|p-${String(pageNum).padStart(4, '0')}`;
            if (pageNum === 1) {
              return okJson({
                archived: false,
                cursor: pageCursor,
                has_more: true,
                items: [revokedOnPage205],
                removed_session_ids: [],
                authorized_session_ids: [baseSession.session_id, revokedOnPage205.session_id],
              });
            }
            if (pageNum < 205) {
              return okJson({
                archived: false,
                cursor: pageCursor,
                has_more: true,
                items: [],
                removed_session_ids: [],
                authorized_session_ids: [baseSession.session_id, revokedOnPage205.session_id],
              });
            }
            return okJson({
              archived: false,
              cursor: '2026-12-06T02:03:25.000Z|sess-survived-p205',
              has_more: false,
              items: [finalPage205Session],
              removed_session_ids: [],
              // Final page revokes sess-revoked-p1!
              authorized_session_ids: [baseSession.session_id, finalPage205Session.session_id],
            });
          }

          if (mode === 'grant_503_then_ok') {
            const authIds = [baseSession.session_id, finalPage205Session.session_id, retriedOlderSession.session_id];
            if (cursor) {
              return okJson({
                archived: false,
                cursor,
                has_more: false,
                items: [],
                removed_session_ids: [],
                authorized_session_ids: authIds,
              });
            }
            if (failGrantCatchUpOnce) {
              failGrantCatchUpOnce = false;
              return okJson({ detail: { message: 'Temporary overload' } }, 503);
            }
            return okJson({
              archived: false,
              cursor: '2026-12-06T02:03:25.000Z|sess-survived-p205',
              has_more: false,
              items: [retriedOlderSession, baseSession, finalPage205Session],
              removed_session_ids: [],
              authorized_session_ids: authIds,
            });
          }

          // unsupported_404_fallback
          return okJson({ detail: 'Not Found' }, 404);
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    expect((await screen.findAllByText('Session 0 perf item')).length).toBeGreaterThan(0);

    // 1. 205-page uncapped drain: page 205 session arrives, while page 1 session revoked by page 205 never enters state
    inboxCalls = [];
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('Page 205 Survived Session')).length).toBeGreaterThan(0);
    expect(inboxCalls.length).toBe(205);
    expect(screen.queryByText('Transient Page 1 Revoked Session')).not.toBeInTheDocument();

    // 2. Newly-granted older session catch-up fails with 503 on Sync A, then retries and hydrates on Sync B
    mode = 'grant_503_then_ok';
    inboxCalls = [];
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(inboxCalls.length).toBe(2)); // delta + failed cursorless catch-up
    expect(screen.queryByText('Retried After 503 Grant Session')).not.toBeInTheDocument();

    inboxCalls = [];
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('Retried After 503 Grant Session')).length).toBeGreaterThan(0);
    expect(inboxCalls.length).toBe(2);

    // 3. 404 on /api/sync/inbox falls back cleanly to /api/sessions?archived=false&include_subagents=true
    mode = 'unsupported_404_fallback';
    sessionListCalls = [];
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('Fallback 404 Primary Session')).length).toBeGreaterThan(0);
    expect(sessionListCalls.some((u) => u.includes('/api/sessions?archived=false&include_subagents=true'))).toBe(true);

    view.unmount();
  });

  it('catches up an older session granted mid-drain on page 2 of a cursor="" scan and resumes tail-cursor delta without redundant full scans', async () => {
    const baseTemplate = buildSessions(1)[0]!;
    const s01OlderGrant = {
      ...baseTemplate,
      session_id: 'S01-older',
      title: 'Mid-Drain Older Grant Session',
      display_title: 'Mid-Drain Older Grant Session',
      updated_at: '2026-12-01T00:00:00.000Z',
      last_activity_at: '2026-12-01T00:00:00.000Z',
    };
    const s10Mid = {
      ...baseTemplate,
      session_id: 'S10',
      title: 'Bootstrap Page 1 Session S10',
      display_title: 'Bootstrap Page 1 Session S10',
      updated_at: '2026-12-05T00:00:00.000Z',
      last_activity_at: '2026-12-05T00:00:00.000Z',
    };
    const s20Tail = {
      ...baseTemplate,
      session_id: 'S20',
      title: 'Bootstrap Page 2 Session S20',
      display_title: 'Bootstrap Page 2 Session S20',
      updated_at: '2026-12-06T00:00:00.000Z',
      last_activity_at: '2026-12-06T00:00:00.000Z',
    };

    let olderGrantedYet = false;
    const requestedInboxCursors: string[] = [];

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith('/api/auth/me')) {
          return okJson({
            user: { id: 'u-1', email: 'owner@example.com', role: 'owner' },
            csrf_token: 'csrf-1',
            space: { space_id: 'space-b4', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'space-b4', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.endsWith('/api/settings')) return okJson(buildSettingsPayload('streaming'));
        // Start with empty /api/sessions so startCursor === '' on first inbox sync
        if (url.includes('/api/sessions') && !url.includes('/timeline')) return okJson({ items: [] });
        if (url.endsWith('/api/workers')) return okJson({ items: [] });
        if (url.includes('/timeline')) return okJson({ items: [], next_after_seq: 0 });
        if (url.includes('/api/sync/permissions')) return okJson({ cursor: '', items: [] });
        if (url.includes('/api/sync/session/')) {
          return okJson({ session: s20Tail, items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        if (url.includes('/api/sync/status')) return okJson({ selected_timeline_digest: '' });
        if (url.includes('/api/sync/inbox')) {
          const parsed = new URL(url, 'http://localhost');
          const cursor = parsed.searchParams.get('cursor') ?? '';
          requestedInboxCursors.push(cursor);

          if (!cursor) {
            if (!olderGrantedYet) {
              // First cursor="" page 1: S01-older is NOT authorized yet; grant arrives right before page 2!
              olderGrantedYet = true;
              return okJson({
                archived: false,
                cursor: '2026-12-05T00:00:00.000Z|S10',
                has_more: true,
                items: [s10Mid],
                removed_session_ids: ['S99-archived'],
                authorized_session_ids: ['S10', 'S99-archived'],
              });
            }
            // Catch-up cursor="" page 1: S01-older IS now authorized and returned!
            return okJson({
              archived: false,
              cursor: '2026-12-05T00:00:00.000Z|S10',
              has_more: true,
              items: [s01OlderGrant, s10Mid],
              removed_session_ids: ['S99-archived'],
              authorized_session_ids: ['S01-older', 'S10', 'S20', 'S99-archived'],
            });
          }

          if (cursor === '2026-12-05T00:00:00.000Z|S10') {
            // Page 2: S01-older is now in authorized_session_ids (granted mid-drain after page 1 passed 2026-12-01!)
            return okJson({
              archived: false,
              cursor: '2026-12-06T00:00:00.000Z|S20',
              has_more: false,
              items: [s20Tail],
              removed_session_ids: [],
              authorized_session_ids: ['S01-older', 'S10', 'S20', 'S99-archived'],
            });
          }

          // Steady-state tail cursor delta
          return okJson({
            archived: false,
            cursor,
            has_more: false,
            items: [],
            removed_session_ids: [],
            authorized_session_ids: ['S01-older', 'S10', 'S20', 'S99-archived'],
          });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    await screen.findByText('会话收件箱');

    // Sync #1: cursor="" page 1 -> page 2 (mid-drain grant of S01-older) -> immediate catch-up cursor="" hydrates S01-older!
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('Mid-Drain Older Grant Session')).length).toBeGreaterThan(0);
    expect((await screen.findAllByText('Bootstrap Page 1 Session S10')).length).toBeGreaterThan(0);
    expect((await screen.findAllByText('Bootstrap Page 2 Session S20')).length).toBeGreaterThan(0);
    expect(requestedInboxCursors).toEqual([
      '',
      '2026-12-05T00:00:00.000Z|S10',
      '',
      '2026-12-05T00:00:00.000Z|S10',
    ]);

    // Sync #2: all 4 authorized IDs (including opposite-archive S99-archived) are now accounted for -> single tail-cursor delta!
    requestedInboxCursors.length = 0;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => {
      expect(requestedInboxCursors).toEqual(['2026-12-06T00:00:00.000Z|S20']);
    });

    view.unmount();
  });

  it('revisits an archived ID after an observed revoke and mid-delta re-grant', async () => {
    const template = buildSessions(1)[0]!;
    const firstTime = '2026-12-01T00:00:00.000Z';
    const changeTime = '2026-12-02T00:00:00.000Z';
    const laterTime = '2026-12-03T00:00:00.000Z';
    const start = `${firstTime}|anchor`;
    const middle = `${laterTime}|new199`;
    const end = `${laterTime}|new200`;
    const oldId = 'A';
    const make = (id: string, time: string, title = id) => ({
      ...template,
      session_id: id,
      title,
      display_title: title,
      updated_at: time,
      last_activity_at: time,
    });
    const anchor = make('anchor', firstTime);
    const active = make(oldId, changeTime, 'Regranted Delta Session A');
    const newer = Array.from({ length: 201 }, (_, i) => make(`new${String(i).padStart(3, '0')}`, laterTime));
    const otherIds = ['anchor', ...newer.map((s) => s.session_id)];
    const cursors: string[] = [];
    let bootstrap = true;

    const page = (cursor: string) => {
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
      const unpack = (rows: typeof newer, next: string, more: boolean, authorized: string[]) => ({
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

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/auth/me') {
          return okJson({
            user: { id: 'u', email: 'test@example.com', role: 'owner' },
            csrf_token: 'test',
            space: { space_id: 'spc', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'spc', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.pathname === '/api/settings') return okJson(buildSettingsPayload());
        if (url.pathname === '/api/sync/inbox') return okJson(page(url.searchParams.get('cursor') ?? ''));
        if (url.pathname.startsWith('/api/sync/session/')) {
          return okJson({ session: anchor, items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    await screen.findByText('会话收件箱');
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(cursors).toEqual(['']));

    bootstrap = false;
    for (let i = 0; i < 3; i += 1) {
      await act(async () => {
        window.dispatchEvent(new Event('focus'));
      });
    }

    expect((await screen.findAllByText('Regranted Delta Session A')).length).toBeGreaterThan(0);
    expect(document.body.querySelector('.session-count-inline')?.textContent?.trim()).toBe('203 个');
    expect(cursors).toContain(middle);
    expect(cursors.filter((c) => !c).length).toBe(2);

    view.unmount();
  });

  it('retains within-delta revoke hydration obligation across a failed 503 catch-up when subsequent polls report the ID authorized on every page', async () => {
    const template = buildSessions(1)[0]!;
    const firstTime = '2026-12-01T00:00:00.000Z';
    const changeTime = '2026-12-02T00:00:00.000Z';
    const laterTime = '2026-12-03T00:00:00.000Z';
    const start = `${firstTime}|anchor`;
    const middle = `${laterTime}|new199`;
    const end = `${laterTime}|new200`;
    const oldId = 'A';
    const make = (id: string, time: string, title = id) => ({
      ...template,
      session_id: id,
      title,
      display_title: title,
      updated_at: time,
      last_activity_at: time,
    });
    const anchor = make('anchor', firstTime);
    const active = make(oldId, changeTime, 'Retained Obligation Session A');
    const newer = Array.from({ length: 201 }, (_, i) => make(`new${String(i).padStart(3, '0')}`, laterTime));
    const otherIds = ['anchor', ...newer.map((s) => s.session_id)];
    const fullIds = [oldId, ...otherIds];
    const cursors: string[] = [];
    let phase: 'bootstrap' | 'poll1_revoke_regrant_503' | 'poll2_all_pages_authorized' = 'bootstrap';
    let failEmptyCatchUpOnce = true;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/auth/me') {
          return okJson({
            user: { id: 'u', email: 'test@example.com', role: 'owner' },
            csrf_token: 'test',
            space: { space_id: 'spc-503', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'spc-503', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.pathname === '/api/settings') return okJson(buildSettingsPayload());
        if (url.pathname === '/api/sync/inbox') {
          const cursor = url.searchParams.get('cursor') ?? '';
          cursors.push(cursor);
          const unpack = (rows: typeof newer, next: string, more: boolean, authorized: string[]) => ({
            archived: false,
            items: rows,
            cursor: next,
            has_more: more,
            removed_session_ids: [],
            authorized_session_ids: authorized,
          });
          if (phase === 'bootstrap') {
            return okJson({
              archived: false,
              items: [anchor],
              cursor: start,
              has_more: false,
              removed_session_ids: [oldId],
              authorized_session_ids: [oldId, 'anchor'],
            });
          }
          if (!cursor) {
            if (failEmptyCatchUpOnce) {
              failEmptyCatchUpOnce = false;
              return okJson({ detail: { message: 'Catch-up overloaded' } }, 503);
            }
            return okJson(unpack([anchor, active, ...newer.slice(0, 198)], `${laterTime}|new197`, true, fullIds));
          }
          if (cursor === start) {
            // On Poll 1, A is revoked on Page 1; on Poll 2, A is ALREADY authorized on every page!
            const page1Auth = phase === 'poll1_revoke_regrant_503' ? otherIds : fullIds;
            return okJson(unpack(newer.slice(0, 200), middle, true, page1Auth));
          }
          if (cursor === middle) {
            return okJson(unpack(newer.slice(200), end, false, fullIds));
          }
          if (cursor === `${laterTime}|new197`) {
            return okJson(unpack(newer.slice(198), end, false, fullIds));
          }
          return okJson(unpack([], end, false, fullIds));
        }
        if (url.pathname.startsWith('/api/sync/session/')) {
          return okJson({ session: anchor, items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    await screen.findByText('会话收件箱');
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(cursors).toEqual(['']));

    // Poll 1: Page 1 omits A, Page 2 re-grants A, catch-up cursor="" fails with 503
    phase = 'poll1_revoke_regrant_503';
    cursors.length = 0;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(cursors).toEqual([start, middle, '']));
    expect(screen.queryByText('Retained Obligation Session A')).not.toBeInTheDocument();

    // Poll 2: EVERY page reports A authorized -> durable invalidation from Poll 1 Page 1 STILL forces cursor="" catch-up!
    phase = 'poll2_all_pages_authorized';
    cursors.length = 0;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('Retained Obligation Session A')).length).toBeGreaterThan(0);
    expect(cursors).toContain('');

    // Poll 3: steady state -> 0 empty-cursor requests!
    cursors.length = 0;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(cursors).toEqual([end]));

    view.unmount();
  });

  it.each([
    ['mixed Z vs naive UTC', '2026-12-06T02:00:00.000Z|Z', '2026-12-06T02:00:00.000|a'],
    ['lowercase-t microsecond advance', '2026-12-06T02:00:00.000001Z|Z', '2026-12-06t02:00:00.000002Z|a'],
    ['year-0099 mixed format tie-break', '0099-12-06T02:00:00.000Z|Z', '0099-12-06T02:00:00.000|a'],
    ['supplementary Unicode separator', '2026-12-06🌐02:00:00.000001Z|Z', '2026-12-06T02:00:00.000002Z|a'],
    ['comma fraction with omitted seconds', '2026-12-06T02:00:00.000001Z|Z', '2026-12-06T02:00,000002Z|a'],
    ['ISO week date with subsecond offset', '2026-W50-7T02:00:00.000001Z|Z', '20261213🌐03:30:00,500002+01:30.5|a'],
    ['fraction-only UTC offset', '2026-12-06T02:00:00.000001Z|Z', '2026-12-06T02:00:00.000002+00:00:00.500000|a'],
    ['offset minute overflow carry', '2026-12-06T03:00:00.000001+00:60|Z', '2026-12-06T02:00:00.000002Z|a'],
    ['over-six-digit microsecond truncation', '2026-12-06T02:00:00.0000018Z|Z', '2026-12-06T02:00:01.000003+00:00:01.0000019|a'],
    ['U+FEFF prefix preserved in cursor ID', '2026-12-06T02:00:00.000001Z|z', '2026-12-06T02:00:00.000001Z|\ufeffa'],
  ] as const)('retains the server tie-broken greater cursor across %s after a grant catch-up', async (_label, start, last) => {
    const template = buildSessions(1)[0]!;
    const startTs = start.split('|')[0]!;
    const startId = start.split('|')[1]!;
    const lastTs = last.split('|')[0]!;
    const lastId = last.split('|')[1]!;
    const makeAt = (id: string, when: string) => ({
      ...template,
      session_id: id,
      title: `Session ${id}`,
      display_title: `Session ${id}`,
      updated_at: when,
      last_activity_at: when,
    });
    const cursors: string[] = [];
    let callIdx = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/auth/me') {
          return okJson({
            user: { id: 'u', email: 'test@example.com', role: 'owner' },
            csrf_token: 'test',
            space: { space_id: 'spc', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'spc', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.pathname === '/api/settings') return okJson(buildSettingsPayload());
        if (url.pathname === '/api/sync/inbox') {
          const cur = url.searchParams.get('cursor') ?? '';
          cursors.push(cur);
          callIdx += 1;
          if (callIdx === 1) {
            return okJson({
              archived: false,
              items: [makeAt(startId, startTs)],
              cursor: start,
              has_more: false,
              removed_session_ids: [],
              authorized_session_ids: [startId],
            });
          }
          if (callIdx === 2) {
            return okJson({
              archived: false,
              items: [],
              cursor: start,
              has_more: false,
              removed_session_ids: [],
              authorized_session_ids: ['older', startId],
            });
          }
          if (callIdx === 3) {
            return okJson({
              archived: false,
              items: [
                makeAt('older', '0001-01-01T00:00:00Z'),
                makeAt(startId, startTs),
                makeAt(lastId, lastTs),
              ],
              cursor: last,
              has_more: false,
              removed_session_ids: [],
              authorized_session_ids: ['older', startId, lastId],
            });
          }
          return okJson({
            archived: false,
            items: [],
            cursor: last,
            has_more: false,
            removed_session_ids: [],
            authorized_session_ids: ['older', startId, lastId],
          });
        }
        if (url.pathname.startsWith('/api/sync/session/')) {
          return okJson({ session: makeAt(startId, startTs), items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    await screen.findByText('会话收件箱');
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(cursors).toEqual(['']));

    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(
      (await screen.findAllByText(`Session ${lastId}`, { collapseWhitespace: false, trim: false })).length,
    ).toBeGreaterThan(0);

    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(cursors).toEqual(['', start, '', last]));
    view.unmount();
  });

  it('selects full-list bootstrap checkpoint in raw API session_id order (" z" before "a") so next poll delivers equal-timestamp update to "m"', async () => {
    const template = buildSessions(1)[0]!;
    const makeRow = (id: string, title: string, when: string) => ({
      ...template,
      session_id: id,
      title,
      display_title: title,
      updated_at: when,
      last_activity_at: when,
    });
    const fullListItems = [
      makeRow('m', 'Before update', '2026-12-06T01:00:00.000001'),
      makeRow(' z', 'Leading space', '2026-12-06T02:00:00.000001'),
      makeRow('a', 'Raw tail', '2026-12-06T02:00:00.000001'),
    ];
    const inboxCursors: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/auth/me') {
          return okJson({
            user: { id: 'u', email: 'test@example.com', role: 'owner' },
            csrf_token: 'test',
            space: { space_id: 'spc', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'spc', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.pathname === '/api/settings') return okJson(buildSettingsPayload());
        if (url.pathname === '/api/sessions') {
          return okJson({ items: fullListItems });
        }
        if (url.pathname === '/api/sync/inbox') {
          const cur = url.searchParams.get('cursor') ?? '';
          inboxCursors.push(cur);
          if (cur.endsWith('|a')) {
            return okJson({
              archived: false,
              cursor: '2026-12-06T02:00:00.000001+00:00|m',
              has_more: false,
              items: [makeRow('m', 'After update', '2026-12-06T02:00:00.000001')],
              removed_session_ids: [],
              authorized_session_ids: ['m', ' z', 'a'],
            });
          }
          return okJson({
            archived: false,
            cursor: cur,
            has_more: false,
            items: [],
            removed_session_ids: [],
            authorized_session_ids: ['m', ' z', 'a'],
          });
        }
        if (url.pathname.startsWith('/api/sync/session/')) {
          return okJson({ session: fullListItems[0], items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    expect((await screen.findAllByText('Before update')).length).toBeGreaterThan(0);

    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('After update')).length).toBeGreaterThan(0);
    expect(inboxCursors[0]).toBe('2026-12-06T02:00:00.000001|a');
    view.unmount();
  });

  it('preserves leading whitespace in Web full-list checkpoint when " z" is the sole latest row so an equal-timestamp update to "m" is delivered', async () => {
    const template = buildSessions(1)[0]!;
    const makeRow = (id: string, title: string, when: string) => ({
      ...template,
      session_id: id,
      title,
      display_title: title,
      updated_at: when,
      last_activity_at: when,
    });
    const fullListItems = [
      makeRow('m', 'Before update', '2026-12-06T01:00:00.000001'),
      makeRow(' z', 'Leading space only', '2026-12-06T02:00:00.000001'),
    ];
    const inboxCursors: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/auth/me') {
          return okJson({
            user: { id: 'u', email: 'test@example.com', role: 'owner' },
            csrf_token: 'test',
            space: { space_id: 'spc', name: 'Personal', slug: 'personal', role: 'owner', is_default: true },
            spaces: [{ space_id: 'spc', name: 'Personal', slug: 'personal', role: 'owner', is_default: true }],
          });
        }
        if (url.pathname === '/api/settings') return okJson(buildSettingsPayload());
        if (url.pathname === '/api/sessions') {
          return okJson({ items: fullListItems });
        }
        if (url.pathname === '/api/sync/inbox') {
          const cur = url.searchParams.get('cursor') ?? '';
          inboxCursors.push(cur);
          if (cur === '2026-12-06T02:00:00.000001| z') {
            return okJson({
              archived: false,
              cursor: '2026-12-06T02:00:00.000001+00:00|m',
              has_more: false,
              items: [makeRow('m', 'After update', '2026-12-06T02:00:00.000001')],
              removed_session_ids: [],
              authorized_session_ids: ['m', ' z'],
            });
          }
          return okJson({
            archived: false,
            cursor: cur,
            has_more: false,
            items: [],
            removed_session_ids: [],
            authorized_session_ids: ['m', ' z'],
          });
        }
        if (url.pathname.startsWith('/api/sync/session/')) {
          return okJson({ session: fullListItems[0], items: [], jobs: [], next_after_seq: 0, has_more: false });
        }
        return okJson({ items: [] });
      }),
    );

    const view = render(<App />);
    expect((await screen.findAllByText('Before update')).length).toBeGreaterThan(0);

    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect((await screen.findAllByText('After update')).length).toBeGreaterThan(0);
    expect(inboxCursors[0]).toBe('2026-12-06T02:00:00.000001| z');
    view.unmount();
  });

  it('throttles RemoteAssistModal HUD commits on 30 FPS CURSOR_ONLY frames while applying immediate security/input state and coalescing rAF pointermoves with synchronous click flush', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    vi.spyOn(apiMod, 'apiGet').mockImplementation(async (url: string) => {
      if (url === '/api/remote-assist/step-up/status') {
        return { verified: true, expires_at: '2099-01-01T00:00:00Z' };
      }
      if (url.startsWith('/api/remote-assist/sessions')) {
        return { items: [] };
      }
      throw new Error(`Unexpected GET ${url}`);
    });
    vi.spyOn(apiMod, 'apiPost').mockImplementation(async (url: string) => {
      if (url === '/api/remote-assist/sessions') {
        return {
          assist_session_id: 'ra-p1-test',
          worker_id: 'win-pj-redmi',
          mode: 'unattended',
          state: 'active',
          clipboard_enabled: false,
          initiator_email: 'owner@example.com',
          linked_session_id: 'sess-0000',
          reason: null,
          created_at: '2026-12-06T00:00:00Z',
          started_at: '2026-12-06T00:00:01Z',
          expires_at: '2026-12-06T00:30:00Z',
          worker_connected: true,
        };
      }
      if (url === '/api/remote-assist/sessions/ra-p1-test/ws-ticket') {
        return {
          ticket: 'tok-p1',
          expires_in_seconds: 30,
          client_mode: 'controller',
          ws_path: '/api/remote-assist/ws/ra-p1-test',
        };
      }
      if (url.endsWith('/stop')) return { stopped: true };
      throw new Error(`Unexpected POST ${url}`);
    });

    let raCommits = 0;
    const view = render(
      <Profiler
        id="RA-P1"
        onRender={() => {
          raCommits += 1;
        }}
      >
        <RemoteAssistModal
          open
          spaceId="space-1"
          csrfToken="csrf-1"
          locale="zh-CN"
          userRole="owner"
          userEmail="owner@example.com"
          workers={[{ worker_id: 'win-pj-redmi', machine_name: 'PJ-RedmiBook', os: 'windows', status: 'online' }]}
          initialWorkerId="win-pj-redmi"
          onClose={() => {}}
        />
      </Profiler>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '连接无人值守桌面' }));
    await waitFor(() => expect(MockWebSocket.instances.length).toBe(1));
    const ws = MockWebSocket.instances[0]!;
    act(() => {
      ws.openNow();
      ws.emitServerMessage(
        JSON.stringify({
          type: 'hello',
          monitors: [{ index: 0, width: 1920, height: 1080, primary: true }],
          active_monitor: 0,
        }),
      );
    });
    await screen.findByText('无人值守控制中');

    // 1. 30 CURSOR_ONLY frames at 33ms cadence -> <= 3 commits at 20 frames, <= 4 commits at 30 frames
    vi.useFakeTimers();
    raCommits = 0;
    let commitsAt20 = 0;
    try {
      for (let seq = 1; seq <= 30; seq += 1) {
        const frame = encodeAhrfFrame({
          kind: AhrfFrameKind.CURSOR_ONLY,
          flags: AhrfFlags.CURSOR_VISIBLE | AhrfFlags.INPUT_ENABLED,
          frameSeq: seq,
          screenWidth: 1920,
          screenHeight: 1080,
          cursorX: 100 + seq * 5,
          cursorY: 200 + seq * 3,
          captureTsMs: 1000 + seq * 33,
        });
        await act(async () => {
          vi.advanceTimersByTime(33);
          ws.emitServerMessage(frame);
          await Promise.resolve();
        });
        if (seq === 20) commitsAt20 = raCommits;
      }
    } finally {
      vi.useRealTimers();
    }
    expect(commitsAt20).toBeLessThanOrEqual(3);
    expect(raCommits).toBeLessThanOrEqual(4);

    const cursorNode = document.body.querySelector('.ra-remote-cursor') as HTMLElement;
    expect(cursorNode).toBeTruthy();
    expect(cursorNode.style.transform).toContain('translate3d(');

    // 2. 20 intra-frame pointermove events -> <= 1 rect read, 0 WS sends before rAF, 1 coalesced WS send on rAF
    let nextRafId = 1;
    const rafMap = new Map<number, FrameRequestCallback>();
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      const id = nextRafId++;
      rafMap.set(id, cb);
      return id;
    });
    const canceledRafIds: number[] = [];
    vi.stubGlobal('cancelAnimationFrame', (id: number) => {
      canceledRafIds.push(id);
      rafMap.delete(id);
    });

    const canvas = screen.getByLabelText('远端桌面画面');
    const rectSpy = vi.spyOn(canvas, 'getBoundingClientRect').mockReturnValue({
      left: 0,
      top: 0,
      width: 1920,
      height: 1080,
      right: 1920,
      bottom: 1080,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    });

    ws.sent.length = 0;
    for (let m = 1; m <= 20; m += 1) {
      fireEvent.pointerMove(canvas, { clientX: m * 48, clientY: m * 27 });
    }
    expect(rectSpy.mock.calls.length).toBe(0);
    expect(ws.sent.filter((raw) => JSON.parse(raw).type === 'mouse_move').length).toBe(0);
    expect(rafMap.size).toBe(1);

    act(() => {
      const first = rafMap.entries().next().value as [number, FrameRequestCallback] | undefined;
      if (first) {
        rafMap.delete(first[0]);
        first[1](performance.now());
      }
    });
    expect(rectSpy.mock.calls.length).toBe(1);
    const coalescedMoves = ws.sent.map((raw) => JSON.parse(raw)).filter((msg) => msg.type === 'mouse_move');
    expect(coalescedMoves).toEqual([{ type: 'mouse_move', nx: 0.5, ny: 0.5 }]);

    // 3. Synchronous safety flush before pointerdown so click lands at exact latest pointer coordinates
    ws.sent.length = 0;
    fireEvent.pointerMove(canvas, { clientX: 480, clientY: 270 });
    expect(ws.sent.length).toBe(0);
    expect(rafMap.size).toBe(1);
    fireEvent.pointerDown(canvas, { clientX: 480, clientY: 270, button: 0 });
    expect(rafMap.size).toBe(0);
    const flushedBeforeClick = ws.sent.map((raw) => JSON.parse(raw));
    expect(flushedBeforeClick).toEqual([
      { type: 'mouse_move', nx: 0.25, ny: 0.25 },
      { type: 'mouse_button', nx: 0.25, ny: 0.25, button: 'left', action: 'down' },
    ]);
    // Cached rect reused without calling getBoundingClientRect again!
    expect(rectSpy.mock.calls.length).toBe(1);

    // 4. Immediate 0ms security/input disablement cancels pending rAF pointermove without sending stale mouse_move
    ws.sent.length = 0;
    fireEvent.pointerMove(canvas, { clientX: 960, clientY: 540 });
    expect(rafMap.size).toBe(1);

    const secureFrame = encodeAhrfFrame({
      kind: AhrfFrameKind.CURSOR_ONLY,
      flags: AhrfFlags.CURSOR_VISIBLE | AhrfFlags.IS_SECURE_DESKTOP, // INPUT_ENABLED omitted -> inputEnabled = false!
      frameSeq: 31,
      screenWidth: 1920,
      screenHeight: 1080,
      cursorX: 300,
      cursorY: 300,
      captureTsMs: 2200,
    });
    await act(async () => {
      ws.emitServerMessage(secureFrame);
      await Promise.resolve();
    });
    expect(screen.getByText('🔒 Winlogon/UAC 安全桌面')).toBeInTheDocument();
    expect(rafMap.size).toBe(0);
    expect(ws.sent.filter((raw) => JSON.parse(raw).type === 'mouse_move')).toHaveLength(0);

    view.unmount();
  });
});
