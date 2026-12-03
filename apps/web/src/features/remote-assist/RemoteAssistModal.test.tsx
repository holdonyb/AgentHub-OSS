import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { guardAccess, subscribeAccessLoss } from '../../accessRecovery';
import { apiGet, apiPost } from '../../api';
import { AhrfFlags, AhrfFrameKind, AhrfTileCodec, encodeAhrfFrame } from './ahrfClient';
import { MAX_TEXT_INPUT_CHARS, RemoteAssistModal } from './RemoteAssistModal';
import type { RemoteAssistSessionRecord } from './remoteAssistApi';

vi.mock('../../api', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
}));

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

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

const sampleWorkers = [
  { worker_id: 'win-pj-redmi', machine_name: 'PJ-RedmiBook', os: 'windows', status: 'online' },
  { worker_id: 'gcp-infer-a', machine_name: 'GCP Infer A', os: 'linux', status: 'online', inference_only: true },
];

function makeSession(overrides: Partial<RemoteAssistSessionRecord> = {}): RemoteAssistSessionRecord {
  return {
    assist_session_id: 'ra-session-1',
    worker_id: 'win-pj-redmi',
    mode: 'unattended',
    state: 'active',
    clipboard_enabled: false,
    initiator_email: 'owner@example.com',
    linked_session_id: 'sess-123',
    reason: null,
    created_at: '2026-12-02T08:00:00Z',
    started_at: '2026-12-02T08:00:01Z',
    expires_at: '2026-12-02T08:30:00Z',
    worker_connected: true,
    ...overrides,
  };
}

describe('RemoteAssistModal', () => {
  const originalWebSocket = globalThis.WebSocket;

  beforeEach(() => {
    MockWebSocket.instances = [];
    vi.stubGlobal('WebSocket', MockWebSocket);
    mockedGet.mockReset();
    mockedPost.mockReset();
  });

  afterEach(() => {
    vi.stubGlobal('WebSocket', originalWebSocket);
  });

  it('verifies inline step-up password, emits canonical input/control messages, acks AHRF frames, and disconnects cleanly', async () => {
    mockedGet.mockImplementation(async (url) => {
      if (url === '/api/remote-assist/step-up/status') {
        return { verified: false, expires_at: null };
      }
      if (url.startsWith('/api/remote-assist/sessions')) {
        return { items: [] };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    mockedPost.mockImplementation(async (url) => {
      if (url === '/api/remote-assist/step-up') {
        return { verified: true, expires_at: '2099-01-01T00:00:00Z' };
      }
      if (url === '/api/remote-assist/sessions') {
        return makeSession({ mode: 'unattended', state: 'active' });
      }
      if (url === '/api/remote-assist/sessions/ra-session-1/ws-ticket') {
        return {
          ticket: 'ticket-unattended-1',
          expires_in_seconds: 30,
          client_mode: 'controller',
          ws_path: '/api/remote-assist/ws/ra-session-1',
        };
      }
      if (url === '/api/remote-assist/sessions/ra-session-1/stop') {
        return { stopped: true };
      }
      if (url === '/api/remote-assist/workers/win-pj-redmi/enable-system-bridge') {
        return { dispatched: true, worker_id: 'win-pj-redmi', standby_connected: true };
      }
      throw new Error(`Unexpected POST ${url}`);
    });

    const onClose = vi.fn();
    render(
      <RemoteAssistModal
        open
        spaceId="space-1"
        csrfToken="csrf-tok"
        locale="zh-CN"
        userRole="owner"
        userEmail="owner@example.com"
        workers={sampleWorkers}
        initialWorkerId="win-pj-redmi"
        linkedSessionId="sess-123"
        linkedSessionTitle="Fix QR login"
        onClose={onClose}
      />,
    );

    expect(screen.queryByRole('option', { name: /gcp-infer-a/i })).not.toBeInTheDocument();
    expect(await screen.findByText(/为保障无人值守桌面安全，请确认一次登录密码/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('登录密码'), { target: { value: 'correct-horse-battery' } });
    fireEvent.click(screen.getByRole('button', { name: '确认密码并立即连接' }));

    await waitFor(() => expect(MockWebSocket.instances).toHaveLength(1));
    expect(mockedPost).toHaveBeenCalledWith(
      '/api/remote-assist/step-up',
      { password: 'correct-horse-battery' },
      'csrf-tok',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
    expect(mockedPost).toHaveBeenCalledWith(
      '/api/remote-assist/sessions',
      expect.objectContaining({
        worker_id: 'win-pj-redmi',
        mode: 'unattended',
        linked_session_id: 'sess-123',
        share_offer: false,
      }),
      'csrf-tok',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );

    const ws = MockWebSocket.instances[0];
    expect(ws.binaryType).toBe('arraybuffer');
    expect(ws.url).toContain('/api/remote-assist/ws/ra-session-1?role=client&ticket=ticket-unattended-1');

    act(() => {
      ws.openNow();
      ws.emitServerMessage(
        JSON.stringify({
          type: 'hello',
          monitors: [
            { index: 0, width: 2560, height: 1600, primary: true },
            { index: 1, width: 1920, height: 1080 },
          ],
          active_monitor: 0,
        }),
      );
    });

    expect(await screen.findByText('无人值守控制中')).toBeInTheDocument();
    expect(ws.sent.map((raw) => JSON.parse(raw))).toContainEqual({
      type: 'quality_mode',
      mode: 'auto',
    });

    // Switch quality mode via segmented pill (`自动` / `代码无损` / `弱网流畅`) and verify canonical `quality_mode` payload.
    fireEvent.click(screen.getByRole('button', { name: '弱网流畅' }));
    expect(ws.sent.map((raw) => JSON.parse(raw))).toContainEqual({
      type: 'quality_mode',
      mode: 'smooth',
    });
    fireEvent.click(screen.getByRole('button', { name: '代码无损' }));
    expect(ws.sent.map((raw) => JSON.parse(raw))).toContainEqual({
      type: 'quality_mode',
      mode: 'sharp',
    });

    // Emit a LOSSLESS_POLISH frame on Winlogon/UAC secure desktop + uacElevationNeeded flag.
    const polishFrame = encodeAhrfFrame({
      kind: AhrfFrameKind.LOSSLESS_POLISH,
      flags:
        AhrfFlags.CURSOR_VISIBLE |
        AhrfFlags.IS_SECURE_DESKTOP |
        AhrfFlags.UAC_ELEVATION_NEEDED |
        AhrfFlags.INPUT_ENABLED,
      frameSeq: 7,
      screenWidth: 2560,
      screenHeight: 1600,
      captureTsMs: 4200,
      tiles: [{ x: 0, y: 0, w: 128, h: 128, codec: AhrfTileCodec.PNG, bytes: new Uint8Array([1, 2, 3]) }],
    });

    await act(async () => {
      ws.emitServerMessage(polishFrame);
      await new Promise((resolve) => setTimeout(resolve, 10));
    });

    expect(await screen.findByText('无损文字')).toBeInTheDocument();
    expect(screen.getByText('🔒 Winlogon/UAC 安全桌面')).toBeInTheDocument();
    expect(screen.queryByText(/install-windows-remote-service\.ps1/i)).not.toBeInTheDocument();
    const enableBridgeBtn = screen.getByRole('button', { name: '一键启用锁屏 / UAC 支持' });
    fireEvent.click(enableBridgeBtn);
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/remote-assist/workers/win-pj-redmi/enable-system-bridge',
        {},
        'csrf-tok',
        expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
      ),
    );
    expect(await screen.findByRole('button', { name: '已发送启用请求' })).toBeDisabled();
    expect(ws.sent.map((raw) => JSON.parse(raw))).toContainEqual({
      type: 'ack',
      frame_seq: 7,
      capture_ts_ms: 4200,
    });

    // Verify canonical mouse_move, mouse_button, mouse_wheel, and key_event wire shapes.
    const canvas = screen.getByLabelText('远端桌面画面');
    vi.spyOn(canvas, 'getBoundingClientRect').mockReturnValue({
      left: 0,
      top: 0,
      width: 2560,
      height: 1600,
      right: 2560,
      bottom: 1600,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    });
    fireEvent.pointerMove(canvas, { clientX: 1280, clientY: 800 });
    fireEvent.pointerDown(canvas, { clientX: 1280, clientY: 800, button: 0 });
    fireEvent.pointerUp(canvas, { clientX: 1280, clientY: 800, button: 0 });
    fireEvent.wheel(canvas, { clientX: 1280, clientY: 800, deltaX: 0, deltaY: -120 });
    fireEvent.keyDown(canvas, { code: 'KeyC', key: 'c' });
    fireEvent.keyUp(canvas, { code: 'KeyC', key: 'c' });

    const controlMessages = ws.sent.map((raw) => JSON.parse(raw));
    expect(controlMessages).toContainEqual({ type: 'mouse_move', nx: 0.5, ny: 0.5 });
    expect(controlMessages).toContainEqual({
      type: 'mouse_button',
      nx: 0.5,
      ny: 0.5,
      button: 'left',
      action: 'down',
    });
    expect(controlMessages).toContainEqual({
      type: 'mouse_button',
      nx: 0.5,
      ny: 0.5,
      button: 'left',
      action: 'up',
    });
    expect(controlMessages).toContainEqual({
      type: 'mouse_wheel',
      nx: 0.5,
      ny: 0.5,
      delta_x: 0,
      delta_y: 120,
    });
    expect(controlMessages).toContainEqual({
      type: 'key_event',
      vk: 0x43,
      code: 'KeyC',
      key: 'c',
      action: 'down',
    });
    expect(controlMessages).toContainEqual({
      type: 'key_event',
      vk: 0x43,
      code: 'KeyC',
      key: 'c',
      action: 'up',
    });

    // Send Ctrl+Alt+Del and Task Manager (ctrl_shift_esc) via system hotkey menu.
    fireEvent.click(screen.getByRole('button', { name: '系统热键' }));
    fireEvent.click(screen.getByRole('button', { name: 'Ctrl+Alt+Del (安全桌面)' }));
    fireEvent.click(screen.getByRole('button', { name: '系统热键' }));
    fireEvent.click(screen.getByRole('button', { name: '任务管理器' }));

    const afterCombos = ws.sent.map((raw) => JSON.parse(raw));
    expect(afterCombos).toContainEqual({ type: 'key_combo', combo: 'ctrl_alt_del' });
    expect(afterCombos).toContainEqual({ type: 'key_combo', combo: 'ctrl_shift_esc' });

    // Disconnect cleanly -> calls POST /stop, closes WS, and invokes onClose.
    fireEvent.click(screen.getByRole('button', { name: '断开' }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/remote-assist/sessions/ra-session-1/stop',
        {},
        'csrf-tok',
        expect.anything(),
      ),
    );
    expect(ws.closed).toBe(true);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('operates strictly in read-only laser pointer mode (click_ripple) for view sessions and renders actor_email peer_laser', async () => {
    const incomingPending = makeSession({
      assist_session_id: 'ra-incoming-9',
      worker_id: 'win-pj-redmi',
      mode: 'control',
      state: 'pending_consent',
      initiator_email: 'teammate@example.com',
      reason: 'Need help checking build',
    });

    mockedGet.mockImplementation(async (url) => {
      if (url === '/api/remote-assist/step-up/status') {
        return { verified: true, expires_at: '2099-01-01T00:00:00Z' };
      }
      if (url.startsWith('/api/remote-assist/sessions')) {
        return [incomingPending];
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    mockedPost.mockImplementation(async (url) => {
      if (url === '/api/remote-assist/sessions/ra-incoming-9/approve') {
        return { ...incomingPending, state: 'active' };
      }
      if (url === '/api/remote-assist/sessions') {
        return makeSession({ assist_session_id: 'ra-view-2', mode: 'view', state: 'active', share_offer: true });
      }
      if (url === '/api/remote-assist/sessions/ra-view-2/ws-ticket') {
        return {
          ticket: 'ticket-viewer-2',
          expires_in_seconds: 30,
          client_mode: 'viewer',
          ws_path: '/api/remote-assist/ws/ra-view-2',
        };
      }
      if (url === '/api/remote-assist/sessions/ra-view-2/stop') {
        return { stopped: true };
      }
      throw new Error(`Unexpected POST ${url}`);
    });

    const { unmount } = render(
      <RemoteAssistModal
        open
        spaceId="space-1"
        csrfToken="csrf-tok"
        locale="zh-CN"
        userRole="operator"
        userEmail="operator@example.com"
        workers={sampleWorkers}
        onClose={vi.fn()}
      />,
    );

    const approveBtn = await screen.findByRole('button', { name: '允许接入' });
    fireEvent.click(approveBtn);
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/remote-assist/sessions/ra-incoming-9/approve',
        {},
        'csrf-tok',
        expect.anything(),
      ),
    );

    fireEvent.click(screen.getByRole('checkbox', { name: /发起本机排查共享/ }));
    fireEvent.click(screen.getByRole('button', { name: '发起本机排查共享' }));

    await waitFor(() => expect(MockWebSocket.instances).toHaveLength(1));
    expect(mockedPost).toHaveBeenCalledWith(
      '/api/remote-assist/sessions',
      expect.objectContaining({
        worker_id: 'win-pj-redmi',
        mode: 'view',
        share_offer: true,
      }),
      'csrf-tok',
      expect.anything(),
    );

    const ws = MockWebSocket.instances[0];
    act(() => {
      ws.openNow();
    });

    expect(await screen.findByText('看屏排查（只读）')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '系统热键' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '传文件' })).not.toBeInTheDocument();

    const canvas = screen.getByLabelText('远端桌面画面');
    vi.spyOn(canvas, 'getBoundingClientRect').mockReturnValue({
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

    fireEvent.pointerDown(canvas, { clientX: 960, clientY: 540, button: 0 });
    fireEvent.keyDown(canvas, { code: 'KeyA', key: 'a' });

    const outboundMessages = ws.sent.map((raw) => JSON.parse(raw) as Record<string, unknown>);
    expect(outboundMessages).toContainEqual({
      type: 'pointer_laser',
      nx: 0.5,
      ny: 0.5,
      active: true,
      click_ripple: true,
    });
    expect(
      outboundMessages.some((m) => m.type === 'mouse_button' || m.type === 'key_event' || m.type === 'mouse_move'),
    ).toBe(false);

    // Inbound canonical relay peer_laser shape (`actor_id`, `actor_email`, `click_ripple`).
    act(() => {
      ws.emitServerMessage(
        JSON.stringify({
          type: 'peer_laser',
          actor_id: 'user-colleague-1',
          actor_email: 'alice@example.com',
          nx: 0.25,
          ny: 0.75,
          active: true,
          click_ripple: true,
        }),
      );
    });
    expect(await screen.findByText('alice@example.com')).toBeInTheDocument();

    // M1: Direct parent unmount closes WebSocket and stops owned session.
    unmount();
    expect(ws.closed).toBe(true);
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/remote-assist/sessions/ra-view-2/stop',
        {},
        'csrf-tok',
        expect.anything(),
      ),
    );
  });

  it('auto-connects attended control upon host approval, chunks text_input <= 1500 chars, and uses clipboard_get/clipboard_set', async () => {
    let pollCount = 0;
    mockedGet.mockImplementation(async (url) => {
      if (url === '/api/remote-assist/step-up/status') {
        return { verified: false, expires_at: null };
      }
      if (url === '/api/remote-assist/sessions?active_only=true') {
        return { items: [] };
      }
      if (url === '/api/remote-assist/sessions/ra-attended-3') {
        pollCount += 1;
        return makeSession({
          assist_session_id: 'ra-attended-3',
          mode: 'control',
          state: pollCount >= 1 ? 'active' : 'pending_consent',
        });
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    mockedPost.mockImplementation(async (url) => {
      if (url === '/api/remote-assist/sessions') {
        return makeSession({
          assist_session_id: 'ra-attended-3',
          mode: 'control',
          state: 'pending_consent',
        });
      }
      if (url === '/api/remote-assist/sessions/ra-attended-3/ws-ticket') {
        return {
          ticket: 'ticket-attended-3',
          expires_in_seconds: 30,
          client_mode: 'controller',
          ws_path: '/api/remote-assist/ws/ra-attended-3',
        };
      }
      if (url === '/api/remote-assist/sessions/ra-attended-3/clipboard') {
        return { clipboard_enabled: true };
      }
      if (url === '/api/remote-assist/sessions/ra-attended-3/stop') {
        return { stopped: true };
      }
      throw new Error(`Unexpected POST ${url}`);
    });

    render(
      <RemoteAssistModal
        open
        spaceId="space-1"
        csrfToken="csrf-tok"
        locale="zh-CN"
        userRole="operator"
        userEmail="operator@example.com"
        workers={sampleWorkers}
        onClose={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('radio', { name: /请求键鼠协助/ }));
    fireEvent.click(screen.getByRole('button', { name: '发送协助请求' }));

    expect(await screen.findByText(/正在等待 win-pj-redmi 本机确认接入/)).toBeInTheDocument();

    await waitFor(() => expect(MockWebSocket.instances).toHaveLength(1), { timeout: 3500 });
    const ws = MockWebSocket.instances[0];
    act(() => {
      ws.openNow();
    });

    expect(await screen.findByText('协同控制中')).toBeInTheDocument();

    // L2: Bounded maxLength={2000} and chunking into <= 1500-char text_input slices.
    fireEvent.click(screen.getByRole('button', { name: '发送文字' }));
    const textArea = screen.getByLabelText('要发送的文字') as HTMLTextAreaElement;
    expect(textArea.maxLength).toBe(MAX_TEXT_INPUT_CHARS);
    const longCjk = '中'.repeat(1800);
    fireEvent.change(textArea, { target: { value: longCjk } });
    fireEvent.click(screen.getByRole('button', { name: '立即输入远端' }));

    const textPayloads = ws.sent
      .map((raw) => JSON.parse(raw) as { type: string; text?: string })
      .filter((item) => item.type === 'text_input');
    expect(textPayloads).toEqual([
      { type: 'text_input', text: '中'.repeat(1500) },
      { type: 'text_input', text: '中'.repeat(300) },
    ]);

    // B1: Enable clipboard sync and verify canonical clipboard_get & clipboard_set.
    fireEvent.click(screen.getByRole('button', { name: '剪贴板同步' }));
    fireEvent.click(screen.getByRole('checkbox', { name: '允许当前会话读写剪贴板' }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/remote-assist/sessions/ra-attended-3/clipboard',
        { enabled: true },
        'csrf-tok',
        expect.anything(),
      ),
    );
    fireEvent.click(await screen.findByRole('button', { name: '读取远端' }));
    fireEvent.change(screen.getByLabelText('剪贴板内容'), { target: { value: 'clip-payload-123' } });
    fireEvent.click(screen.getByRole('button', { name: '写入远端' }));
    await waitFor(() => {
      const parsed = ws.sent.map((raw) => JSON.parse(raw));
      expect(parsed).toContainEqual({ type: 'clipboard_get' });
      expect(parsed).toContainEqual({ type: 'clipboard_set', text: 'clip-payload-123' });
    });
  });

  it('does not trigger global access-loss logout on step-up 401/403 errors while still invalidating on AUTH_REQUIRED', async () => {
    const onAccessLost = vi.fn();
    const unsubscribe = subscribeAccessLoss(onAccessLost);
    try {
      await expect(
        guardAccess(
          '/api/remote-assist/step-up',
          Promise.reject(
            new AgentHubApiError({
              status: 401,
              code: 'STEP_UP_INVALID_PASSWORD',
              message: 'Invalid password for step-up verification',
            }),
          ),
        ),
      ).rejects.toMatchObject({ status: 401, code: 'STEP_UP_INVALID_PASSWORD' });

      await expect(
        guardAccess(
          '/api/remote-assist/sessions',
          Promise.reject(
            new AgentHubApiError({
              status: 403,
              code: 'STEP_UP_AUTH_REQUIRED',
              message: 'Step-up password verification is required',
            }),
          ),
        ),
      ).rejects.toMatchObject({ status: 403, code: 'STEP_UP_AUTH_REQUIRED' });

      expect(onAccessLost).not.toHaveBeenCalled();

      await expect(
        guardAccess(
          '/api/remote-assist/step-up/status',
          Promise.reject(
            new AgentHubApiError({
              status: 401,
              code: 'AUTH_REQUIRED',
              message: 'Authentication required',
            }),
          ),
        ),
      ).rejects.toMatchObject({ status: 401, code: 'AUTH_REQUIRED' });

      expect(onAccessLost).toHaveBeenCalledTimes(1);
    } finally {
      unsubscribe();
    }
  });

  it('offers 1-click system bridge enablement in launcher when Windows worker advertises remote_uac_bridge_v1=false', async () => {
    mockedGet.mockImplementation(async (url) => {
      if (url === '/api/remote-assist/step-up/status') {
        return { verified: true, expires_at: '2099-01-01T00:00:00Z' };
      }
      if (url.startsWith('/api/remote-assist/sessions')) {
        return { items: [] };
      }
      throw new Error(`Unexpected GET ${url}`);
    });
    mockedPost.mockImplementation(async (url) => {
      if (url === '/api/remote-assist/workers/win-pj-redmi/enable-system-bridge') {
        return { dispatched: true, worker_id: 'win-pj-redmi', standby_connected: true };
      }
      throw new Error(`Unexpected POST ${url}`);
    });

    render(
      <RemoteAssistModal
        open
        spaceId="space-1"
        csrfToken="csrf-tok"
        locale="zh-CN"
        userRole="owner"
        userEmail="owner@example.com"
        workers={[
          {
            worker_id: 'win-pj-redmi',
            machine_name: 'PJ-RedmiBook',
            os: 'windows',
            status: 'online',
            capabilities: { remote_uac_bridge_v1: false },
          },
        ]}
        initialWorkerId="win-pj-redmi"
        onClose={vi.fn()}
      />,
    );

    const enableBtn = await screen.findByRole('button', { name: '一键启用系统支持' });
    fireEvent.click(enableBtn);
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/remote-assist/workers/win-pj-redmi/enable-system-bridge',
        {},
        'csrf-tok',
        expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
      ),
    );
    expect(await screen.findByRole('button', { name: '已发送启用请求' })).toBeDisabled();
  });

  it('supports drag-and-drop and toolbar file transfer in control/unattended mode with SHA-256 toast and blocks >50 MB', async () => {
    const originalFetch = globalThis.fetch;
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        file_name: '修复补丁.zip',
        saved_path: 'C:/Users/dev/Downloads/AgentHub-RemoteDrop/20261203-082000-修复补丁.zip',
        size_bytes: 1024,
        sha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
      }),
    }));
    vi.stubGlobal('fetch', fetchMock);

    try {
      mockedGet.mockImplementation(async (url) => {
        if (url === '/api/remote-assist/step-up/status') {
          return { verified: true, expires_at: '2099-01-01T00:00:00Z' };
        }
        if (url.startsWith('/api/remote-assist/sessions')) {
          return { items: [] };
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      mockedPost.mockImplementation(async (url) => {
        if (url === '/api/remote-assist/sessions') {
          return makeSession({ mode: 'unattended', state: 'active' });
        }
        if (url === '/api/remote-assist/sessions/ra-session-1/ws-ticket') {
          return {
            ticket: 'ticket-drop-1',
            expires_in_seconds: 30,
            client_mode: 'controller',
            ws_path: '/api/remote-assist/ws/ra-session-1',
          };
        }
        if (url === '/api/remote-assist/sessions/ra-session-1/stop') {
          return { stopped: true };
        }
        throw new Error(`Unexpected POST ${url}`);
      });

      render(
        <RemoteAssistModal
          open
          spaceId="space-1"
          csrfToken="csrf-tok"
          locale="zh-CN"
          userRole="owner"
          userEmail="owner@example.com"
          workers={sampleWorkers}
          initialWorkerId="win-pj-redmi"
          onClose={vi.fn()}
        />,
      );

      fireEvent.click(await screen.findByRole('button', { name: '连接无人值守桌面' }));
      await waitFor(() => expect(MockWebSocket.instances).toHaveLength(1));
      const ws = MockWebSocket.instances[0];
      act(() => {
        ws.openNow();
      });

      const sendFileBtn = await screen.findByRole('button', { name: '传文件' });
      expect(sendFileBtn).not.toBeDisabled();

      // Drag enter displays dropzone overlay, drop uploads file and shows SHA-256 + path toast!
      const canvas = screen.getByLabelText('远端桌面画面');
      const stageShell = canvas.closest('.ra-stage-shell') as HTMLElement;
      fireEvent.dragEnter(stageShell, { dataTransfer: { types: ['Files'] } });
      expect(await screen.findByText('释放鼠标即可投递文件到远端电脑')).toBeInTheDocument();

      const patchFile = new File(['patch-bytes'], '修复补丁.zip', { type: 'application/zip' });
      fireEvent.drop(stageShell, { dataTransfer: { types: ['Files'], files: [patchFile] } });

      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
      expect(fetchMock).toHaveBeenCalledWith(
        '/api/remote-assist/sessions/ra-session-1/files',
        expect.objectContaining({
          method: 'POST',
          credentials: 'include',
          headers: expect.objectContaining({
            'X-CSRF-Token': 'csrf-tok',
            'X-AgentHub-Space': 'space-1',
            'X-File-Name': encodeURIComponent('修复补丁.zip'),
          }),
          body: patchFile,
        }),
      );
      expect(await screen.findByText('已投递「修复补丁.zip」')).toBeInTheDocument();
      expect(screen.getByText(/AgentHub-RemoteDrop.*SHA-256 e3b0c44298fc/)).toBeInTheDocument();

      // Oversized > 50 MB file is rejected client-side before sending network upload.
      const fileInput = screen.getByLabelText('选择要投递的文件');
      const hugeFile = new File(['x'], 'huge.iso', { type: 'application/octet-stream' });
      Object.defineProperty(hugeFile, 'size', { value: 50 * 1024 * 1024 + 10 });
      fireEvent.change(fileInput, { target: { files: [hugeFile] } });
      expect(await screen.findByText(/超过 50 MB 上限/)).toBeInTheDocument();
      expect(fetchMock).toHaveBeenCalledTimes(1);
    } finally {
      vi.stubGlobal('fetch', originalFetch);
    }
  });
});
