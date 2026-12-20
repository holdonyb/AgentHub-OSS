import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearActiveSpace } from '../../api';
import { CloudRuntimeBar } from './CloudRuntimeBar';
import { HostedAccountCard, HostedStart, HostedStartLink } from './HostedStart';
import type { CloudLease, HostedUsage } from './hostedApi';
import type { HostedRuntime } from './useHostedRuntime';

const json = (payload: unknown, status = 200) => new Response(JSON.stringify(payload), { status });

function lease(lifecycle_state: string, extra: Partial<CloudLease> = {}): CloudLease {
  return { profile: 'default', lifecycle_state, idle_deadline: null, retention_deadline: null, last_activity_at: null, stopped_at: null, deleted_at: null, last_error: null, ...extra };
}

function runtime(overrides: Partial<HostedRuntime> = {}): HostedRuntime {
  return {
    snapshot: { enabled: true, lease: null },
    usage: null,
    loaded: true,
    stale: false,
    stopping: false,
    stopFailed: false,
    refresh: vi.fn(async () => undefined),
    stop: vi.fn(async () => true),
    ...overrides,
  };
}

interface SyntheticServer {
  enabled: boolean;
  lease: unknown;
  usage: HostedUsage | null;
  cloudStatus: number;
  usageStatus: number;
  stopStatus: number;
}

function installServer(initial: Partial<SyntheticServer> = {}) {
  const server: SyntheticServer = { enabled: true, lease: null, usage: null, cloudStatus: 200, usageStatus: 200, stopStatus: 200, ...initial };
  const request = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === '/api/assistant/cloud-runtime') return json({ enabled: server.enabled, lease: server.lease }, server.cloudStatus);
    if (url === '/api/auth/usage') return json(server.usage ?? {}, server.usageStatus);
    if (url === '/api/assistant/cloud-runtime/stop' && init?.method === 'POST') {
      if (server.stopStatus !== 200) return json({ detail: { code: 'CLOUD_RUNTIME_STOP_FAILED', message: 'private raw server data' } }, server.stopStatus);
      server.lease = { profile: 'default', lifecycle_state: 'stopped' };
      return json({ ok: true, lease: server.lease });
    }
    return json({}, 404);
  });
  vi.stubGlobal('fetch', request);
  const calls = (path: string) => request.mock.calls.filter(([input]) => String(input) === path);
  return { server, request, calls };
}

const scope = { locale: 'zh-CN' as const, spaceId: 'space-a', csrfToken: 'csrf-token', usageEnabled: true, canOperate: true };

beforeEach(() => clearActiveSpace());
afterEach(() => vi.unstubAllGlobals());

describe('cloud machine status', () => {
  it('only reads when the page is shown, so viewing never creates or wakes a machine', async () => {
    const { request } = installServer({ usage: { active_machines: 0, machine_limit: 1, turns_used: 3, turn_limit: 20 } });
    render(<HostedAccountCard {...scope} />);
    expect(await screen.findByText('云端执行机 · 待命')).toBeInTheDocument();
    expect(screen.getByText('发送任务时自动启动，无需安装或配置。')).toBeInTheDocument();
    expect(await screen.findByText('3 / 20 轮')).toBeInTheDocument();
    expect(request.mock.calls.map(([input]) => String(input)).sort()).toEqual(['/api/assistant/cloud-runtime', '/api/auth/usage']);
    for (const [, init] of request.mock.calls) {
      expect(init?.method).toBeUndefined();
      expect(init?.headers).toMatchObject({ 'X-AgentHub-Space': 'space-a' });
    }
    expect(screen.queryByRole('button', { name: '关停云机' })).not.toBeInTheDocument();
  });

  it('shows usage against its limits and warns when the allowance runs low', async () => {
    installServer({ lease: { profile: 'default', lifecycle_state: 'ready' }, usage: { active_machines: 1, machine_limit: 1, turns_used: 46, turn_limit: 50 } });
    render(<HostedAccountCard {...scope} />);
    expect(await screen.findByText('云端执行机 · 已就绪')).toBeInTheDocument();
    expect(await screen.findByText('46 / 50 轮')).toBeInTheDocument();
    const meter = screen.getByRole('progressbar', { name: '任务用量' });
    expect(meter).toHaveAttribute('aria-valuenow', '46');
    expect(meter).toHaveAttribute('aria-valuemax', '50');
    expect(screen.getByText('1 / 1 个已占用')).toBeInTheDocument();
    expect(screen.getByText('任务额度还剩 4 轮。')).toBeInTheDocument();
  });

  it('explains an exhausted allowance without offering anything to buy', async () => {
    installServer({ usage: { active_machines: 0, machine_limit: 1, turns_used: 50, turn_limit: 50 } });
    render(<HostedAccountCard {...scope} />);
    expect(await screen.findByText(/任务额度已用完，暂时无法发起新的云端任务/)).toBeInTheDocument();
    expect(screen.queryByText(/购买|升级|套餐|付费/)).not.toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it('shows no usage block when the server does not report usage, and stops asking for it', async () => {
    const { calls } = installServer({ usageStatus: 404 });
    render(<HostedAccountCard {...scope} />);
    expect(await screen.findByText('云端执行机 · 待命')).toBeInTheDocument();
    expect(screen.queryByText('任务用量')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '刷新云机状态' }));
    await waitFor(() => expect(calls('/api/assistant/cloud-runtime')).toHaveLength(2));
    expect(calls('/api/auth/usage')).toHaveLength(1);
  });

  it('reports cloud execution that is not set up instead of a broken control', async () => {
    installServer({ enabled: false });
    render(<HostedAccountCard {...scope} />);
    expect(await screen.findByText('云端执行机 · 尚未开通')).toBeInTheDocument();
    expect(screen.getByText(/云端执行环境暂不可用/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '关停云机' })).not.toBeInTheDocument();
  });

  it('stops a running machine on request and then shows it can be resumed', async () => {
    const { calls } = installServer({ lease: { profile: 'default', lifecycle_state: 'ready' } });
    render(<HostedAccountCard {...scope} />);
    fireEvent.click(await screen.findByRole('button', { name: '关停云机' }));
    expect(await screen.findByText('云端执行机 · 已关停')).toBeInTheDocument();
    expect(screen.getByText('再次发送任务时自动恢复。')).toBeInTheDocument();
    const stop = calls('/api/assistant/cloud-runtime/stop');
    expect(stop).toHaveLength(1);
    expect(stop[0][1]?.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-token', 'X-AgentHub-Space': 'space-a' });
    expect(JSON.parse(String(stop[0][1]?.body))).toEqual({ profile: 'default' });
    // The state is read again after the action instead of trusting the click.
    await waitFor(() => expect(calls('/api/assistant/cloud-runtime').length).toBeGreaterThanOrEqual(2));
    expect(screen.queryByRole('button', { name: '关停云机' })).not.toBeInTheDocument();
  });

  it('reports a machine that could not be stopped without exposing server text', async () => {
    installServer({ lease: { profile: 'default', lifecycle_state: 'ready' }, stopStatus: 503 });
    render(<HostedAccountCard {...scope} />);
    fireEvent.click(await screen.findByRole('button', { name: '关停云机' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('执行机暂时无法关停');
    expect(screen.queryByText('private raw server data')).not.toBeInTheDocument();
    expect(screen.getByText('云端执行机 · 已就绪')).toBeInTheDocument();
  });

  it('keeps the last confirmed state when a later read fails', async () => {
    const { server } = installServer({ lease: { profile: 'default', lifecycle_state: 'ready' } });
    render(<HostedAccountCard {...scope} />);
    expect(await screen.findByText('云端执行机 · 已就绪')).toBeInTheDocument();
    server.cloudStatus = 502;
    fireEvent.click(screen.getByRole('button', { name: '刷新云机状态' }));
    expect(await screen.findByText('状态暂时无法更新，稍后会自动重试。')).toBeInTheDocument();
    expect(screen.getByText('云端执行机 · 已就绪')).toBeInTheDocument();
  });
});

describe('cloud machine bar', () => {
  it.each([
    ['requested', '正在启动', '首次启动通常需要几分钟'],
    ['provisioning', '正在启动', '任务已保存，就绪后会自动开始'],
    ['idle', '空闲中', '继续空闲会自动关停'],
    ['deleted', '已回收', '再次发送任务时会重新创建'],
    ['failed', '启动未成功', '重新发送任务即可再试'],
  ])('describes the %s lifecycle as %s', (state, label, detail) => {
    render(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease(state) } })} canOperate />);
    expect(screen.getByText(`云端执行机 · ${label}`)).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(detail);
  });

  it('never shows the raw provider error, only that a start timed out', () => {
    const provider = 'Client error 403 for url https://compute.example.invalid/projects/private-project';
    const { rerender } = render(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease('failed', { last_error: provider }) } })} canOperate />);
    expect(screen.queryByText(/private-project|compute\.example/)).not.toBeInTheDocument();
    rerender(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease('deleted', { last_error: 'Cloud runtime provisioning timed out' }) } })} canOperate />);
    expect(screen.getByRole('status')).toHaveTextContent('上次启动超时，已自动回收');
  });

  it('tells when an idle machine stops and until when a stopped one is kept', () => {
    const soon = new Date(Date.now() + 10 * 60_000).toISOString();
    const later = new Date(Date.now() + 20 * 3_600_000).toISOString();
    const { rerender } = render(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease('ready', { idle_deadline: soon }) } })} canOperate />);
    expect(screen.getByRole('status')).toHaveTextContent(/持续空闲到 .+ 会自动关停/);
    rerender(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease('stopped', { retention_deadline: later }) } })} canOperate />);
    expect(screen.getByRole('status')).toHaveTextContent(/工作环境保留到 .+，到期后回收/);
    rerender(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease('ready', { idle_deadline: '2020-01-01T00:00:00' }) } })} canOperate />);
    expect(screen.getByRole('status')).toHaveTextContent('空闲一段时间后会自动关停');
  });

  it('asks before stopping a machine that is running a task', () => {
    const stop = vi.fn(async () => true);
    render(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease('ready') }, stop })} canOperate busy />);
    fireEvent.click(screen.getByRole('button', { name: '关停云机' }));
    expect(stop).not.toHaveBeenCalled();
    expect(screen.getByRole('group', { name: '确认关停云机' })).toHaveTextContent('关停会中断它');
    fireEvent.click(screen.getByRole('button', { name: '继续运行' }));
    expect(screen.queryByRole('group', { name: '确认关停云机' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '关停云机' }));
    fireEvent.click(screen.getByRole('button', { name: '确认关停' }));
    expect(stop).toHaveBeenCalledTimes(1);
  });

  it('lets a starting machine be stopped but offers no control to a view-only member', () => {
    const { rerender } = render(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease('provisioning') } })} canOperate />);
    expect(screen.getByRole('button', { name: '关停云机' })).toBeEnabled();
    rerender(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: { enabled: true, lease: lease('ready') } })} canOperate={false} />);
    expect(screen.queryByRole('button', { name: '关停云机' })).not.toBeInTheDocument();
  });

  it('explains full machine slots only to a member who does not hold one', () => {
    const usage = { active_machines: 1, machine_limit: 1, turns_used: 0, turn_limit: 20 };
    const { rerender } = render(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ usage, snapshot: { enabled: true, lease: null } })} canOperate />);
    expect(screen.getByText(/云端执行机名额已满/)).toBeInTheDocument();
    for (const [state, label] of [['stopping', '正在关停'], ['stopped', '已关停'], ['deleting', '正在回收']] as const) {
      rerender(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ usage, snapshot: { enabled: true, lease: lease(state) } })} canOperate />);
      expect(screen.getByText('云端执行机 · ' + label)).toBeInTheDocument();
      expect(screen.getByText('1 / 1 个已占用')).toBeInTheDocument();
      expect(screen.queryByText(/云端执行机名额已满|台运行中/)).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '关停云机' })).not.toBeInTheDocument();
    }
    rerender(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ usage, snapshot: { enabled: true, lease: lease('ready') } })} canOperate />);
    expect(screen.queryByText(/云端执行机名额已满/)).not.toBeInTheDocument();
  });

  it('shows a used count without a denominator when no limit is reported', () => {
    render(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ usage: { active_machines: 0, machine_limit: 0, turns_used: 7, turn_limit: 0 } })} canOperate />);
    expect(screen.getByText('已用 7 轮')).toBeInTheDocument();
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument();
    expect(screen.queryByText(/任务额度已用完/)).not.toBeInTheDocument();
  });

  it('distinguishes a first read in progress from one that failed', () => {
    const { rerender } = render(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: null, loaded: false })} canOperate />);
    expect(screen.getByRole('status')).toHaveTextContent('正在确认执行机状态');
    rerender(<CloudRuntimeBar locale="zh-CN" runtime={runtime({ snapshot: null, loaded: false, stale: true })} canOperate />);
    expect(screen.getByRole('status')).toHaveTextContent('暂时无法获取执行机状态');
  });
});

describe('hosted landing', () => {
  it('hands over to the assistant on request and only reads while shown', async () => {
    const { request } = installServer();
    const onStart = vi.fn();
    render(<HostedStart {...scope} onStart={onStart} />);
    expect(screen.getByRole('heading', { name: '把工作交给云端执行机' })).toBeInTheDocument();
    expect(screen.getByText(/云端执行机不会读取你电脑上的文件/)).toBeInTheDocument();
    expect(await screen.findByText('云端执行机 · 待命')).toBeInTheDocument();
    expect(request.mock.calls.every(([, init]) => !init?.method)).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: '开始一项工作' }));
    expect(onStart).toHaveBeenLastCalledWith();
    const suggestion = screen.getByRole('button', { name: /CSV 文件转成 Markdown 表格/ });
    fireEvent.click(suggestion);
    expect(onStart).toHaveBeenLastCalledWith(suggestion.textContent);
    expect(request.mock.calls.every(([, init]) => !init?.method)).toBe(true);
  });

  it('explains a view-only role instead of offering an action that would fail', async () => {
    installServer();
    const onStart = vi.fn();
    render(<HostedStart {...scope} canOperate={false} onStart={onStart} />);
    expect(screen.getByRole('button', { name: '开始一项工作' })).toBeDisabled();
    expect(screen.getByText(/当前角色只能查看/)).toBeInTheDocument();
    expect(screen.queryByRole('group', { name: '可以这样开始' })).not.toBeInTheDocument();
    expect(await screen.findByText('云端执行机 · 待命')).toBeInTheDocument();
  });

  it('offers the same entry from an empty session list', () => {
    const onStart = vi.fn();
    render(<HostedStartLink locale="zh-CN" canOperate onStart={onStart} />);
    fireEvent.click(screen.getByRole('button', { name: '交给云端执行机' }));
    expect(onStart).toHaveBeenCalledTimes(1);
  });
});
