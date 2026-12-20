import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { AssistantPanel } from './AssistantPanel';
import { assistantStorageKey, type AssistantDetail, type AssistantRuntimeOption, type AssistantThread, type AssistantTurn, type AssistantTurnInput } from './assistantTypes';

const api = vi.hoisted(() => ({ apiGet: vi.fn(), apiPost: vi.fn(), apiPut: vi.fn() }));
vi.mock('../../api', () => api);

const thread: AssistantThread = { thread_id: 'thread-a', title: '第一项工作', created_at: '2026-12-20T00:00:00Z', updated_at: '2026-12-20T00:00:00Z' };
const props = { userId: 'user-a', spaceId: 'space-a', csrfToken: 'csrf', locale: 'zh-CN' as const, open: true, sessions: [], onClose: vi.fn(), onOpenSession: vi.fn(), onPrivacy: vi.fn() };
const localComputer: AssistantRuntimeOption = { worker_id: 'worker-a', backend: 'codex', worker_name: '我的电脑', status: 'online', supported: true };
const cloudSource = { worker_id: 'cloud-1', backend: 'codex', cloud_runtime: { profile: 'default', backend: 'codex' } };
const receipt = { job_id: 'inference-1', stage: 'executing', reason: null, worker_name: '云端弹性执行机', worker_online: true, backend: 'codex', milestones: [{ stage: 'received', at: thread.created_at }], last_observed_at: thread.created_at };
const TASK = '写一个把 CSV 转成 Markdown 表格的脚本';

interface SyntheticServer {
  threads: AssistantThread[];
  turns: AssistantTurn[];
  providerReady: boolean;
  runtimes: { api_available: boolean; items: AssistantRuntimeOption[]; work_available?: boolean };
  cloudEnabled: boolean;
  lease: { profile: string; lifecycle_state: string; last_error?: string | null } | null;
  usage: unknown;
  detailReads: number;
}
let server: SyntheticServer;

const detail = (): AssistantDetail => ({ ...thread, turns: server.turns, provider_ready: server.providerReady });
const leaseOf = (lifecycle_state: string, last_error: string | null = null) => ({ profile: 'default', lifecycle_state, last_error });

function turn(input: AssistantTurnInput, overrides: Partial<AssistantTurn> = {}): AssistantTurn {
  return { turn_id: 'turn-1', request_key: input.request_key, status: 'processing', text: input.text, answer: '', error: null, reading: null, target_session_id: null, created_at: thread.created_at, dispatches: [], ...overrides };
}

function installServer(overrides: Partial<SyntheticServer> = {}) {
  server = {
    threads: [thread],
    turns: [],
    providerReady: false,
    runtimes: { api_available: false, items: [] },
    cloudEnabled: true,
    lease: null,
    usage: { active_machines: 0, machine_limit: 1, turns_used: 2, turn_limit: 20 },
    detailReads: 0,
    ...overrides,
  };
  api.apiGet.mockImplementation(async (url: string) => {
    if (url === '/api/assistant/runtimes') return server.runtimes;
    if (url === '/api/assistant/cloud-runtime') return { enabled: server.cloudEnabled, lease: server.lease };
    if (url === '/api/auth/usage') return server.usage;
    if (url === '/api/assistant/threads') return { threads: server.threads, provider_ready: server.providerReady };
    server.detailReads += 1;
    return detail();
  });
}

const reads = (url: string) => api.apiGet.mock.calls.filter(([path]) => path === url).length;
const turnPosts = () => api.apiPost.mock.calls.filter(([path]) => String(path).endsWith('/turns'));
async function ready() { await waitFor(() => expect(screen.queryByText('正在恢复对话…')).not.toBeInTheDocument()); }
function compose(text: string) { fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: text } }); }
/** Asks the panel for an immediate re-read; the regular polling still applies when this is ignored. */
function nudge() { document.dispatchEvent(new Event('visibilitychange')); }

beforeEach(() => {
  sessionStorage.clear();
  vi.clearAllMocks();
  installServer();
  api.apiPost.mockImplementation(async (url: string, body: unknown) => {
    if (url === '/api/assistant/threads') { server.threads = [thread]; return thread; }
    if (url === '/api/assistant/cloud-runtime/stop') { server.lease = leaseOf('stopped'); return { ok: true, lease: server.lease }; }
    if (url.endsWith('/cancel')) { server.turns = server.turns.map((item) => ({ ...item, status: 'cancelled' as const })); return detail(); }
    const input = body as AssistantTurnInput;
    server.lease = leaseOf('provisioning');
    server.turns = [turn(input)];
    return detail();
  });
});
afterEach(cleanup);

describe('hosted member in the assistant', () => {
  it('shows the configured model instead of the enrollment backend on an empty hosted workspace', async () => {
    const machine: AssistantRuntimeOption = { worker_id: 'cloud:default', worker_name: '云端弹性执行机',
      backend: 'codex', model: 'Qwen3-8B', supported: true, status: 'available', billing_source: 'team_cloud_runtime' };
    installServer({ threads: [], runtimes: { api_available: false, items: [machine] } });
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    expect(await screen.findByRole('option', { name: 'Qwen3-8B · 按需云机' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: /codex/i })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('允许本次向此任务发送指令')).not.toBeInTheDocument();
    expect(api.apiPost).not.toHaveBeenCalled();
  });

  it('starts on the cloud machine without choosing a source, and nothing is created until a task is sent', async () => {
    installServer({ threads: [], runtimes: { api_available: false, items: [localComputer] } });
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();

    expect(await screen.findByText('云端执行机 · 待命')).toBeInTheDocument();
    expect(screen.getByLabelText('管家模型来源')).toHaveValue('cloud-runtime');
    expect(screen.getByRole('heading', { name: '从一项具体的工作开始' })).toBeInTheDocument();
    expect(screen.getByText(/不会读取你电脑上的文件/)).toBeInTheDocument();
    // A server model service nobody configured is not offered to a hosted member.
    expect(screen.queryByRole('option', { name: /服务器 API/ })).not.toBeInTheDocument();
    // The member's own computer is listed but is never selected for them.
    expect(screen.getByRole('option', { name: /我的电脑/ })).toBeInTheDocument();
    expect(api.apiPost).not.toHaveBeenCalled();
    expect(reads('/api/assistant/cloud-runtime')).toBe(1);
    expect(reads('/api/auth/usage')).toBe(1);

    compose(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(turnPosts()).toHaveLength(1));
    expect(api.apiPost.mock.calls[0][0]).toBe('/api/assistant/threads');
    const [url, input] = turnPosts()[0];
    expect(url).toBe('/api/assistant/threads/thread-a/turns');
    expect(input).toMatchObject({ text: TASK, allow_dispatch: false, cloud_runtime: { profile: 'default' }, request_key: expect.stringMatching(/^assistant-/) });
    expect(input).not.toHaveProperty('runtime');
    expect(input).not.toHaveProperty('target_session_id');
  });

  it('fills the message from a suggestion and from the landing hand-over without replacing a draft', async () => {
    installServer({ threads: [] });
    const view = render(<AssistantPanel {...props} hostedCloud usageEnabled draftRequest={{ text: '把下面的需求拆成任务清单：', token: 1 }} />);
    await ready();
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('把下面的需求拆成任务清单：');
    compose('我自己的任务');
    view.rerender(<AssistantPanel {...props} hostedCloud usageEnabled draftRequest={{ text: '另一条建议', token: 2 }} />);
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('我自己的任务');
    compose('');
    fireEvent.click(screen.getByRole('button', { name: /CSV 文件转成 Markdown 表格/ }));
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('写一个把 CSV 文件转成 Markdown 表格的小脚本，并说明用法。');
    expect(api.apiPost).not.toHaveBeenCalled();
  });

  it('shows a cold start as waiting, keeps its place when the wait expires, and continues to the result', async () => {
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    compose(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    expect(await screen.findByText(/云端执行机正在启动，首次启动通常需要几分钟/)).toBeInTheDocument();
    expect(await screen.findByText('云端执行机 · 正在启动')).toBeInTheDocument();
    expect(screen.getByLabelText('给管家的消息')).toBeDisabled();
    expect(screen.getByRole('button', { name: '处理中' })).toBeDisabled();
    const sent = turnPosts()[0][1] as AssistantTurnInput;

    // The server reports the wait as interrupted while the machine is still starting.
    // A second read can only follow once the first interrupted answer has been applied,
    // and it only follows this soon while the panel still treats the request as waiting.
    server.turns = [turn(sent, { status: 'failed', error: '处理被中断，请重试；已派发的工作不会重复提交。' })];
    const before = server.detailReads;
    nudge();
    await waitFor(() => expect(server.detailReads).toBeGreaterThanOrEqual(before + 2), { timeout: 9000 });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByText(/回答失败/)).not.toBeInTheDocument();
    expect(screen.getByText(/云端执行机正在启动，首次启动通常需要几分钟/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '处理中' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '停止本轮推理' })).toBeInTheDocument();
    expect(turnPosts()).toHaveLength(1);

    // The machine comes up and the same request finishes without being sent again.
    const usageReads = reads('/api/auth/usage');
    server.lease = leaseOf('ready');
    server.usage = { active_machines: 1, machine_limit: 1, turns_used: 3, turn_limit: 20 };
    server.turns = [turn(sent, { status: 'completed', answer: '脚本已经写好。', inference: { source: cloudSource, billing_source: 'existing_subscription', cost: null, receipt: { ...receipt, stage: 'result_received' } } })];
    nudge();
    expect(await screen.findByText('脚本已经写好。', {}, { timeout: 8000 })).toBeInTheDocument();
    expect(await screen.findByText('云端执行机 · 已就绪')).toBeInTheDocument();
    expect(await screen.findByText('3 / 20 轮')).toBeInTheDocument();
    expect(reads('/api/auth/usage')).toBeGreaterThan(usageReads);
    expect(screen.getByLabelText('给管家的消息')).not.toBeDisabled();
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('');
    expect(screen.queryByText(/已有订阅/)).not.toBeInTheDocument();
    expect(turnPosts()).toHaveLength(1);
  }, 30000);

  it('presents a failure on a running machine as a failure and retries it under the same request', async () => {
    api.apiPost.mockImplementation(async (_url: string, body: unknown) => {
      const input = body as AssistantTurnInput;
      server.lease = leaseOf('ready');
      server.turns = turnPosts().length > 1
        ? [turn(input, { status: 'completed', answer: '第二次完成了。' })]
        : [turn(input, { status: 'failed', error: '所选执行端未能完成推理。请检查电脑连接、登录状态和订阅额度。' })];
      return detail();
    });
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    compose(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('所选执行端未能完成推理');
    expect(screen.getByText(/回答失败/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '修改后重发' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重试原请求' }));
    expect(await screen.findByText('第二次完成了。')).toBeInTheDocument();
    const [first, second] = turnPosts();
    expect(second[1]).toEqual(first[1]);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('stops waiting on request and reads the machine again', async () => {
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    compose(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    fireEvent.click(await screen.findByRole('button', { name: '停止本轮推理' }));
    expect(await screen.findByText('已停止本轮推理。')).toBeInTheDocument();
    expect(api.apiPost).toHaveBeenCalledWith('/api/assistant/threads/thread-a/turns/turn-1/cancel', {}, 'csrf', { headers: { 'X-AgentHub-Space': 'space-a' } });
    expect(screen.getByLabelText('给管家的消息')).not.toBeDisabled();
    expect(JSON.parse(sessionStorage.getItem(assistantStorageKey('user-a', 'space-a'))!)).not.toHaveProperty('pending');
    await waitFor(() => expect(reads('/api/assistant/cloud-runtime')).toBeGreaterThanOrEqual(3));
  });

  it('holds back a new task when the allowance is used up and recovers once usage is refreshed', async () => {
    installServer({ usage: { active_machines: 0, machine_limit: 1, turns_used: 20, turn_limit: 20 } });
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    expect(await screen.findByText(/任务额度已用完，新的云端任务暂时无法发送/)).toBeInTheDocument();
    compose(TASK);
    expect(screen.getByRole('button', { name: '发送' })).toBeDisabled();
    fireEvent.submit(screen.getByLabelText('给管家的消息').closest('form')!);
    expect(api.apiPost).not.toHaveBeenCalled();
    expect(screen.queryByText(/购买|升级|套餐|付费/)).not.toBeInTheDocument();

    server.usage = { active_machines: 0, machine_limit: 1, turns_used: 4, turn_limit: 20 };
    fireEvent.click(screen.getByRole('button', { name: '刷新用量' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '发送' })).toBeEnabled());
    expect(screen.queryByText(/任务额度已用完/)).not.toBeInTheDocument();
    expect(screen.getByLabelText('给管家的消息')).toHaveValue(TASK);
  });

  it.each([
    [403, 'HOSTED_QUOTA_EXCEEDED'],
    [429, 'TURN_LIMIT_REACHED'],
    [402, undefined],
  ])('keeps the draft editable when the server rejects for allowance (%s %s) instead of closing the conversation', async (status, code) => {
    api.apiPost.mockRejectedValue(new AgentHubApiError({ status: Number(status), code: code as string | undefined, message: 'private raw server data' }));
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    compose(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('任务额度已用完，暂时无法发起云端任务');
    expect(screen.queryByText('private raw server data')).not.toBeInTheDocument();
    expect(screen.queryByText(/当前对话已不可访问/)).not.toBeInTheDocument();
    expect(screen.getByLabelText('给管家的消息')).not.toBeDisabled();
    expect(screen.getByLabelText('给管家的消息')).toHaveValue(TASK);
    expect(screen.getByRole('button', { name: '发送' })).toBeEnabled();
    expect(JSON.parse(sessionStorage.getItem(assistantStorageKey('user-a', 'space-a'))!)).not.toHaveProperty('pending');
    await waitFor(() => expect(reads('/api/auth/usage')).toBeGreaterThanOrEqual(2));
  });

  it('explains a machine that did not start and sends the task again as a new request', async () => {
    api.apiPost.mockImplementation(async (_url: string, body: unknown) => {
      const input = body as AssistantTurnInput;
      if (turnPosts().length === 1) {
        server.lease = leaseOf('failed', 'Client error 403 for url https://compute.example.invalid/private-project');
        throw new AgentHubApiError({ status: 503, code: 'CLOUD_RUNTIME_PROVISIONING', message: 'private raw server data' });
      }
      server.lease = leaseOf('ready');
      server.turns = [turn(input, { status: 'completed', answer: '这次完成了。' })];
      return detail();
    });
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    compose(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('云端执行机这次没有启动成功');
    expect(await screen.findByText('云端执行机 · 启动未成功')).toBeInTheDocument();
    expect(screen.queryByText(/private-project|private raw server data/)).not.toBeInTheDocument();
    expect(screen.getByLabelText('给管家的消息')).toHaveValue(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    expect(await screen.findByText('这次完成了。')).toBeInTheDocument();
    const [first, second] = turnPosts();
    expect((second[1] as AssistantTurnInput).request_key).not.toBe((first[1] as AssistantTurnInput).request_key);
    expect(second[1]).toMatchObject({ text: TASK, cloud_runtime: { profile: 'default' } });
  });

  it('explains cloud execution that is not set up and lets the member choose their own computer explicitly', async () => {
    installServer({ cloudEnabled: false, runtimes: { api_available: false, items: [localComputer] } });
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    expect(await screen.findByText(/云端执行环境暂不可用。请联系空间管理员，或在上方改用其他模型来源/)).toBeInTheDocument();
    compose(TASK);
    expect(screen.getByRole('button', { name: '发送' })).toBeDisabled();

    fireEvent.change(screen.getByLabelText('管家模型来源'), { target: { value: 'worker-a:codex' } });
    expect(screen.queryByText(/云端执行环境暂不可用/)).not.toBeInTheDocument();
    expect(screen.getByText(/使用此电脑原生登录的订阅/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(turnPosts()).toHaveLength(1));
    expect(turnPosts()[0][1]).toMatchObject({ runtime: { worker_id: 'worker-a', backend: 'codex' } });
    expect(turnPosts()[0][1]).not.toHaveProperty('cloud_runtime');
  });

  it('reports the server-side refusal when cloud execution is switched off mid-session', async () => {
    api.apiPost.mockRejectedValue(new AgentHubApiError({ status: 503, code: 'CLOUD_RUNTIME_DISABLED', message: 'private raw server data' }));
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    compose(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('云端执行环境尚未开通');
    expect(screen.getByLabelText('给管家的消息')).toHaveValue(TASK);
    expect(screen.getByLabelText('给管家的消息')).not.toBeDisabled();
  });

  it('stops the machine from the panel only after confirming while a task is running on it', async () => {
    installServer({
      lease: leaseOf('ready'),
      turns: [turn({ request_key: 'earlier', text: TASK, allow_dispatch: false }, { inference: { source: cloudSource, billing_source: 'existing_subscription', cost: null, receipt } })],
    });
    render(<AssistantPanel {...props} hostedCloud usageEnabled />);
    await ready();
    expect(await screen.findByText('云端执行机 · 已就绪')).toBeInTheDocument();
    expect(screen.getByText('云端执行机 · 默认模型')).toBeInTheDocument();
    expect(screen.queryByText(/云端弹性执行机 · codex/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '关停云机' }));
    expect(api.apiPost).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '确认关停' }));
    expect(await screen.findByText('云端执行机 · 已关停')).toBeInTheDocument();
    expect(api.apiPost).toHaveBeenCalledWith('/api/assistant/cloud-runtime/stop', { profile: 'default' }, 'csrf', expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-a' } }));
  });

  it('restores a cloud request after a reload and retries it under the same key', async () => {
    const saved: AssistantTurnInput = { request_key: 'assistant-saved', text: TASK, allow_dispatch: false, cloud_runtime: { profile: 'default' } };
    sessionStorage.setItem(assistantStorageKey('user-a', 'space-a'), JSON.stringify({ threadId: 'thread-a', pending: { threadId: 'thread-a', input: saved } }));
    api.apiPost.mockImplementation(async (_url: string, body: unknown) => {
      server.lease = leaseOf('ready');
      server.turns = [turn(body as AssistantTurnInput, { status: 'completed', answer: '恢复后完成了。' })];
      return detail();
    });
    render(<AssistantPanel {...props} />);
    await ready();
    expect(screen.getByLabelText('管家模型来源')).toHaveValue('cloud-runtime');
    expect(screen.getByLabelText('给管家的消息')).toHaveValue(TASK);
    fireEvent.click(await screen.findByRole('button', { name: '重试原请求' }));
    expect(await screen.findByText('恢复后完成了。')).toBeInTheDocument();
    expect(turnPosts()).toHaveLength(1);
    expect(turnPosts()[0][1]).toEqual(saved);
  });
});

describe('self-hosted assistant', () => {
  it('reads no machine or usage when cloud execution is not offered', async () => {
    installServer({ providerReady: true, runtimes: { api_available: true, items: [localComputer] } });
    render(<AssistantPanel {...props} />);
    await ready();
    expect(screen.getByLabelText('管家模型来源')).toHaveValue('api');
    expect(screen.getByRole('heading', { name: '今天想推进什么？' })).toBeInTheDocument();
    expect(reads('/api/assistant/cloud-runtime')).toBe(0);
    expect(reads('/api/auth/usage')).toBe(0);
    expect(screen.queryByText(/云端执行机/)).not.toBeInTheDocument();
  });

  it('uses an offered cloud machine through its lease and keeps an explicit source choice across rechecks', async () => {
    const elastic: AssistantRuntimeOption = { worker_id: 'cloud:default', backend: 'codex', worker_name: '云端弹性执行机', status: 'available', supported: true, billing_source: 'team_cloud_runtime' };
    installServer({ providerReady: true, runtimes: { api_available: true, items: [localComputer, elastic] } });
    render(<AssistantPanel {...props} />);
    await ready();
    await waitFor(() => expect(screen.getByLabelText('管家模型来源')).toHaveValue('cloud-runtime'));
    expect(await screen.findByText('云端执行机 · 待命')).toBeInTheDocument();
    // Usage belongs to hosted accounts; a self-hosted space is not asked for it.
    expect(reads('/api/auth/usage')).toBe(0);

    fireEvent.change(screen.getByLabelText('管家模型来源'), { target: { value: 'api' } });
    expect(screen.queryByText('云端执行机 · 待命')).not.toBeInTheDocument();
    compose(TASK);
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(turnPosts()).toHaveLength(1));
    expect(turnPosts()[0][1]).not.toHaveProperty('cloud_runtime');
    expect(turnPosts()[0][1]).not.toHaveProperty('runtime');
  });
});
