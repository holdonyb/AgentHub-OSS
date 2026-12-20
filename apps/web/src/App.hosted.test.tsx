import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from './App';
import { clearActiveSpace, clearLocalSignOut, setAuthenticatedUser } from './api';

const capacitorApp = vi.hoisted(() => ({ addListener: vi.fn(), exitApp: vi.fn() }));
const nativeNotifications = vi.hoisted(() => ({
  notifyNativePendingPermission: vi.fn(),
  notifyNativeStatus: vi.fn(),
  requestNativeNotificationPermission: vi.fn(),
  listenForNativeNotificationActions: vi.fn(),
}));
const voiceStreaming = vi.hoisted(() => ({ startStreamingVoice: vi.fn() }));

vi.mock('@capacitor/app', () => ({ App: capacitorApp }));
vi.mock('./nativeNotifications', () => nativeNotifications);
vi.mock('./voiceStreaming', () => voiceStreaming);

const EMAIL = 'new.member@example.test';
const PASSWORD = 'Synthetic Passphrase 2026';
const TASK = '写一个把 CSV 转成 Markdown 表格的脚本';
const NOW = '2026-12-20T02:00:00Z';
const ASSISTANT = 'AgentHub 管家';
const thread = { thread_id: 'thread-1', title: '第一项工作', created_at: NOW, updated_at: NOW };
const hostedOn = { enabled: true, registration_enabled: true, cloud_enabled: true, verification_required: true };

interface Call { url: string; method: string; body: unknown; headers: Record<string, string> }
interface SyntheticHub {
  hosted: Record<string, boolean> | null;
  signedIn: boolean;
  role: string;
  calls: Call[];
  threads: typeof thread[];
  turns: Array<Record<string, unknown>>;
  lease: Record<string, unknown> | null;
}

const json = (payload: unknown, status = 200) => new Response(JSON.stringify(payload), { status });

function installHub(initial: Partial<SyntheticHub> = {}): SyntheticHub {
  const hub: SyntheticHub = { hosted: null, signedIn: false, role: 'owner', calls: [], threads: [], turns: [], lease: null, ...initial };
  const auth = () => ({
    user: { id: 'user-new', email: EMAIL, role: 'owner' },
    csrf_token: 'csrf-new',
    space: { space_id: 'space-personal', name: '个人空间', slug: 'personal', mode: 'private', role: hub.role },
  });
  const detail = () => ({ ...thread, companion: null, turns: hub.turns, provider_ready: false });
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    hub.calls.push({ url, method, body, headers: (init?.headers ?? {}) as Record<string, string> });
    if (url === '/api/auth/hosted') return hub.hosted ? json(hub.hosted) : json({}, 404);
    if (url === '/api/auth/me') return hub.signedIn ? json(auth()) : json({}, 401);
    if (url === '/api/auth/register/request') return json({ ok: true });
    if (url === '/api/auth/register' || url === '/api/auth/login') { hub.signedIn = true; return json(auth()); }
    if (url === '/api/auth/usage') return json({ active_machines: hub.lease ? 1 : 0, machine_limit: 1, turns_used: hub.turns.length, turn_limit: 20 });
    if (url.startsWith('/api/sessions') || ['/api/workers', '/api/jobs', '/api/schedules', '/api/providers', '/api/permissions', '/api/events', '/api/tasks'].includes(url)) return json({ items: [] });
    if (url.includes('/api/sync/inbox')) return json({ archived: false, cursor: '', items: [], removed_session_ids: [] });
    if (url.includes('/api/sync/permissions')) return json({ cursor: '', items: [] });
    if (url === '/api/assistant/runtimes') return json({ items: [], api_available: false, work_available: false, cloud_runtime_available: true });
    if (url === '/api/assistant/cloud-runtime') return json({ enabled: true, lease: hub.lease });
    if (url === '/api/assistant/threads' && method === 'GET') return json({ threads: hub.threads, provider_ready: false });
    if (url === '/api/assistant/threads' && method === 'POST') { hub.threads = [thread]; return json(thread); }
    if (url === '/api/assistant/threads/thread-1') return json(detail());
    if (url === '/api/assistant/threads/thread-1/turns' && method === 'POST') {
      const turn = body as { request_key: string; text: string };
      hub.lease = { profile: 'default', lifecycle_state: 'provisioning' };
      hub.turns = [{ turn_id: 'turn-1', request_key: turn.request_key, status: 'processing', text: turn.text, answer: '', error: null, reading: null, target_session_id: null, created_at: NOW, dispatches: [], work_items: [] }];
      return json(detail());
    }
    return json({}, 404);
  }));
  return hub;
}

const writes = (hub: SyntheticHub) => hub.calls.filter((call) => call.method !== 'GET').map((call) => call.url);
const accountWrites = (hub: SyntheticHub) => writes(hub).filter((url) => url.startsWith('/api/auth/'));
/** Anything that would create a conversation, a machine, a worker, a session or a task. */
const creations = (hub: SyntheticHub) => writes(hub).filter((url) => /^\/api\/(assistant|sessions|workers|worker|jobs|tasks|spaces)(\/|$)/.test(url));
const assistantDialog = () => screen.findByRole('dialog', { name: ASSISTANT }, { timeout: 15000 });

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
  clearActiveSpace();
  clearLocalSignOut();
  setAuthenticatedUser(null);
  nativeNotifications.notifyNativePendingPermission.mockResolvedValue('unsupported');
  nativeNotifications.notifyNativeStatus.mockResolvedValue('unsupported');
  nativeNotifications.requestNativeNotificationPermission.mockResolvedValue('unsupported');
  nativeNotifications.listenForNativeNotificationActions.mockResolvedValue(() => undefined);
  capacitorApp.addListener.mockResolvedValue({ remove: vi.fn() });
  capacitorApp.exitApp.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  clearActiveSpace();
  clearLocalSignOut();
  setAuthenticatedUser(null);
  sessionStorage.clear();
  window.history.replaceState({}, '', '/');
  vi.unstubAllGlobals();
});

describe('hosted entry from the website', () => {
  it('signs a new member up from the website link and lands them ready to send a first task on the cloud machine', async () => {
    window.history.replaceState({}, '', '/?mode=register');
    const hub = installHub({ hosted: hostedOn });
    render(<App />);

    const sendCode = await screen.findByRole('button', { name: '发送验证码' });
    expect(screen.getByRole('tab', { name: '注册' })).toHaveAttribute('aria-selected', 'true');
    expect(hub.calls.every((call) => call.method === 'GET')).toBe(true);
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: EMAIL } });
    fireEvent.click(sendCode);
    fireEvent.change(await screen.findByLabelText('邮件验证码'), { target: { value: '482913' } });
    fireEvent.change(screen.getByLabelText('设置密码'), { target: { value: PASSWORD } });
    fireEvent.click(screen.getByRole('button', { name: '创建账号' }));

    const dialog = await assistantDialog();
    expect(await within(dialog).findByText('云端执行机 · 待命')).toBeInTheDocument();
    expect(within(dialog).getByLabelText('管家模型来源')).toHaveValue('cloud-runtime');
    expect(within(dialog).getByRole('heading', { name: '从一项具体的工作开始' })).toBeInTheDocument();

    // Registration is the only thing written so far: no conversation, no machine, no worker.
    expect(accountWrites(hub)).toEqual(['/api/auth/register/request', '/api/auth/register']);
    expect(creations(hub)).toEqual([]);
    expect(hub.calls.find((call) => call.url === '/api/auth/register/request')?.body).toEqual({ email: EMAIL });
    expect(hub.calls.find((call) => call.url === '/api/auth/register')?.body).toEqual({ email: EMAIL, password: PASSWORD, code: '482913' });
    expect(hub.lease).toBeNull();
    expect(window.location.search).not.toContain('mode=');
    expect(screen.queryByDisplayValue(PASSWORD)).not.toBeInTheDocument();

    fireEvent.change(within(dialog).getByLabelText('给管家的消息'), { target: { value: TASK } });
    fireEvent.click(within(dialog).getByRole('button', { name: '发送' }));
    // The optimistic message is replaced when the turn and its lease arrive.
    await waitFor(() => {
      expect(within(dialog).getByText('云端执行机 · 正在启动')).toBeInTheDocument();
      expect(within(dialog).getByText(/云端执行机正在启动，首次启动通常需要几分钟/)).toBeInTheDocument();
    });

    expect(creations(hub)).toEqual(['/api/assistant/threads', '/api/assistant/threads/thread-1/turns']);
    const sent = hub.calls.find((call) => call.url.endsWith('/turns'))!;
    expect(sent.body).toMatchObject({ text: TASK, allow_dispatch: false, cloud_runtime: { profile: 'default' } });
    expect(sent.body).not.toHaveProperty('runtime');
    expect(sent.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-new', 'X-AgentHub-Space': 'space-personal' });
  }, 60000);

  it('keeps a self-hosted server on its sign-in path when the sign-up link is followed', async () => {
    window.history.replaceState({}, '', '/?mode=register');
    const hub = installHub({ hosted: null });
    render(<App />);

    expect(await screen.findByText(/由团队自行部署/)).toBeInTheDocument();
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '发送验证码' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: 'owner@example.test' } });
    fireEvent.change(screen.getByLabelText('密码'), { target: { value: 'synthetic-secret' } });
    fireEvent.click(screen.getByRole('button', { name: '登录' }));

    expect(await screen.findByText('会话收件箱')).toBeInTheDocument();
    expect(screen.getByText('Select a session.')).toBeInTheDocument();
    expect(accountWrites(hub)).toEqual(['/api/auth/login']);
    expect(creations(hub)).toEqual([]);
    expect(hub.calls.some((call) => call.url.startsWith('/api/assistant') || call.url === '/api/auth/usage')).toBe(false);
    expect(screen.queryByRole('dialog', { name: ASSISTANT })).not.toBeInTheDocument();
    expect(window.location.search).not.toContain('mode=');
  }, 30000);

  it('lets a signed-in member who follows the website link simply continue', async () => {
    window.history.replaceState({}, '', '/?mode=register&view=console');
    const hub = installHub({ hosted: null, signedIn: true });
    render(<App />);
    expect(await screen.findByText('会话收件箱')).toBeInTheDocument();
    expect(window.location.search).toBe('?view=console');
    expect(accountWrites(hub)).toEqual([]);
    expect(creations(hub)).toEqual([]);
    expect(screen.queryByRole('button', { name: '发送验证码' })).not.toBeInTheDocument();
  }, 30000);
});

describe('hosted workspace', () => {
  it('welcomes a returning member with an empty workspace once, then leaves the entry in the workspace', async () => {
    const hub = installHub({ hosted: hostedOn, signedIn: true });
    const first = render(<App />);
    const dialog = await assistantDialog();
    expect(await within(dialog).findByText('云端执行机 · 待命')).toBeInTheDocument();
    expect(accountWrites(hub)).toEqual([]);
    expect(creations(hub)).toEqual([]);
    first.unmount();

    hub.calls.length = 0;
    render(<App />);
    const landing = (await screen.findByRole('heading', { name: '把工作交给云端执行机' })).closest('section')!;
    expect(await within(landing).findByText('云端执行机 · 待命')).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: ASSISTANT })).not.toBeInTheDocument();
    expect(hub.calls.some((call) => call.url.startsWith('/api/assistant/threads'))).toBe(false);

    fireEvent.click(within(landing).getByRole('button', { name: /CSV 文件转成 Markdown 表格/ }));
    const reopened = await assistantDialog();
    await waitFor(() => expect(within(reopened).getByLabelText('给管家的消息')).toHaveValue('写一个把 CSV 文件转成 Markdown 表格的小脚本，并说明用法。'));
    expect(creations(hub)).toEqual([]);
  }, 60000);

  it('does not open a task entry for a view-only member and explains why', async () => {
    const hub = installHub({ hosted: hostedOn, signedIn: true, role: 'viewer' });
    render(<App />);
    const landing = (await screen.findByRole('heading', { name: '把工作交给云端执行机' })).closest('section')!;
    expect(within(landing).getByRole('button', { name: '开始一项工作' })).toBeDisabled();
    expect(within(landing).getByText(/当前角色只能查看/)).toBeInTheDocument();
    expect(await within(landing).findByText('云端执行机 · 待命')).toBeInTheDocument();
    expect(within(landing).queryByRole('button', { name: '关停云机' })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: ASSISTANT })).not.toBeInTheDocument();
    expect(creations(hub)).toEqual([]);
  }, 30000);
});
