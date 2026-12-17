import type { ReactElement } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { AppState, type AppStateStatus } from 'react-native';
import type { MobileApi, NativeTeamObjectiveDetail, NativeTeamOverview, NativeUser } from '../api/mobileApi';
import { TeamScreen } from './TeamScreen';

interface Renderer {
  root: { findByProps(props: Record<string, unknown>): { props: Record<string, any> }; findAllByProps(props: Record<string, unknown>): unknown[] };
  toJSON(): unknown;
  unmount(): void;
}
const { act, create } = jest.requireActual('react-test-renderer') as {
  act(callback: () => void | Promise<void>): void | Promise<void>;
  create(element: ReactElement): Renderer;
};
(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let mounted: Renderer[] = [];
function renderedText(renderer: Renderer): string {
  function collect(value: unknown): string[] {
    if (typeof value === 'string' || typeof value === 'number') return [String(value)];
    if (Array.isArray(value)) return value.flatMap(collect);
    if (!value || typeof value !== 'object') return [];
    return collect((value as { children?: unknown }).children);
  }
  return collect(renderer.toJSON()).join(' ');
}
afterEach(async () => { await act(async () => { mounted.forEach((r) => r.unmount()); mounted = []; }); jest.useRealTimers(); });
const user: NativeUser = { id: 'recipient', email: 'recipient@example.test', role: 'operator' };
const overview: NativeTeamOverview = {
  settings: { purpose: '一起完成交付', state: 'running' },
  members: [{ user_id: 'recipient', label: '接手人', role: 'operator' }],
  objectives: [{ id: 'goal', title: '共同发布', description: '发布新版本', state: 'active', criteria: ['验证交付'] }],
  responsibilities: [{ id: 'responsibility', title: '发布验证', description: '验证所有端', state: 'active', version: 4,
    assignments: [{ id: 'assignment', user_id: 'recipient', state: 'pending', checkpoint: '已完成构建，等待验证' }] }],
};
const session = { id: 'session', kind: 'native' as const, title: '完整任务', shared: true };
function makeApi() {
  return {
    getSettings: jest.fn(async () => ({ features: { organization_enabled: true } })),
    getTeamOverview: jest.fn(async () => overview),
    getTeamObjective: jest.fn(async (): Promise<NativeTeamObjectiveDetail> => ({
      ...overview.objectives[0]!,
      content_version: 1,
      handoff: { decision: { id: 'decision', note: '支付回归通过后再定发布日期', created_by: 'owner', created_at: '2026-11-19T03:00:00' },
        responsibilities: overview.responsibilities },
      work: [{ task_head_id: 'work', responsibility_id: 'responsibility', title: '复验支付失败项', execution_state: 'failed',
        review_state: 'not_requested', objective_version: 1, current_run_id: 'run', superseded_by: null,
        evidence: [{ id: 'report', kind: 'report', captured_at: '2026-11-19T04:00:00' }] }],
    })),
    getTeamWork: jest.fn(async (_id?: string, _signal?: AbortSignal, old?: string) => ({
      observed_run_id: old || 'run',
      task: { task_head_id: 'work', current_run_id: 'run', title: '复验支付失败项', version: 7, review_state: 'pending' },
      runs: [{ run_id: 'run', revision: 3, state: 'active' }, { run_id: 'old', revision: 2, state: 'failed' }], steps: [], evidence: [],
      current_proposal: { proposal_id: 'prop-1', task_version: 7, run_id: 'run', run_revision: 3, is_current: true, note_markdown: '请核对交付' },
      executions: [{ execution_link_id: 'first', attempt_number: 1, job_status: 'succeeded', selected_model: 'team-code',
        verification: { candidate: 'abc123', results: [{ preset: 'git_diff', timed_out: false, exit_code: 0, duration_ms: 300 }] } }],
    })),
    decideTeamWork: jest.fn(async (..._args: unknown[]) => ({ review_state: 'accepted' })),
    getTeamEvidence: jest.fn(async () => ({ content_markdown: '支付回归报告原文' })),
    getTeamSessions: jest.fn(async () => ({ enabled: true, sessions: [session] })),
    getTeamSessionPage: jest.fn(async () => ({ items: [{ seq: 0, item_type: 'tool_call', text: '原文'.repeat(6000), payload: { input: '完整输入', output: '完整输出' } }], has_more: true, next_after: 0 })),
    acceptTeamAssignment: jest.fn(async () => ({})),
  };
}
async function render(api: ReturnType<typeof makeApi>, role: NativeUser['role'] = 'operator') {
  let renderer!: Renderer;
  await act(async () => { renderer = create(<TeamScreen api={api as unknown as MobileApi} user={{ ...user, role }} csrfToken="csrf" />); });
  mounted.push(renderer);
  return renderer;
}
async function press(renderer: Renderer, title: string) {
  await act(async () => { renderer.root.findByProps({ accessibilityLabel: title }).props.onPress(); });
}
async function read(renderer: Renderer) {
  await press(renderer, '查看目标 共同发布');
  await press(renderer, '查看完整会话 完整任务');
}

it('checks server capability before reading any team data', async () => {
  const api = makeApi(); api.getSettings.mockResolvedValue({ features: { organization_enabled: false } });
  const renderer = await render(api);
  expect(renderedText(renderer)).toContain('尚未开启团队协作');
  expect(api.getTeamOverview).not.toHaveBeenCalled();
});

it('paginates complete text and tool inputs/outputs without cutting the original', async () => {
  const api = makeApi(); const renderer = await render(api); await read(renderer);
  const tree = renderedText(renderer);
  expect(tree).toContain('原文'.repeat(6000));
  expect(tree).toContain('完整输入'); expect(tree).toContain('完整输出');
  await press(renderer, '下一页记录');
  expect(api.getTeamSessionPage).toHaveBeenLastCalledWith('goal', session, 0, expect.anything());
  await press(renderer, '上一页记录');
  expect(api.getTeamSessionPage).toHaveBeenLastCalledWith('goal', session, -1, expect.anything());
});

it('clears displayed content when publication is revoked', async () => {
  const api = makeApi(); const renderer = await render(api); await read(renderer);
  api.getTeamSessions.mockResolvedValue({ enabled: false, sessions: [] });
  await press(renderer, '刷新共享会话');
  expect(renderedText(renderer)).not.toContain('完整输出');
  expect(renderedText(renderer)).toContain('全透明模式已关闭');
});

it('lets the recipient read originals and accept from the objective, then clears evidence on revocation', async () => {
  jest.useFakeTimers();
  const api = makeApi();
  const renderer = await render(api);
  await press(renderer, '查看目标 共同发布');
  expect(renderedText(renderer)).toContain('支付回归通过后再定发布日期');
  expect(renderedText(renderer)).toContain('复验支付失败项');
  await press(renderer, '查看决定原文');
  expect(renderedText(renderer)).toContain('成员已离开');
  await press(renderer, '查看证据 1');
  expect(api.getTeamEvidence).toHaveBeenCalledWith('work', 'report', expect.anything());
  expect(renderedText(renderer)).toContain('支付回归报告原文');
  const detail = await api.getTeamObjective();
  api.getTeamObjective.mockResolvedValue({ ...detail, handoff: { ...detail.handoff!,
    responsibilities: [{ ...overview.responsibilities[0]!, version: 5, assignments: [
      { id: 'assignment', user_id: 'recipient', state: 'active', checkpoint: '继续复验' },
    ] }],
  } });
  await press(renderer, '确认接手 发布验证');
  expect(api.acceptTeamAssignment).toHaveBeenCalledWith('assignment', expect.objectContaining({ expected_version: 4 }), 'csrf');
  expect(renderedText(renderer)).toMatch(/当前负责人 ·\s+接手人/);
  api.getTeamObjective.mockRejectedValue(new Error('目标授权已撤销'));
  await act(async () => { jest.advanceTimersByTime(10000); });
  expect(renderedText(renderer)).toContain('目标授权已撤销');
  expect(renderedText(renderer)).not.toContain('支付回归报告原文');
});

it('clears all session content on denied reads', async () => {
  const api = makeApi(); const renderer = await render(api); await read(renderer);
  api.getTeamSessionPage.mockRejectedValue(new AgentHubApiError({ status: 403, code: 'DENIED', message: '权限已撤销' }));
  await press(renderer, '刷新共享会话');
  expect(renderedText(renderer)).not.toContain('完整输出');
  expect(renderedText(renderer)).toContain('权限已撤销');
});

it('confirms only the signed-in recipient with current responsibility version and CSRF', async () => {
  const api = makeApi(); const renderer = await render(api);
  await press(renderer, '确认接手 发布验证');
  expect(api.acceptTeamAssignment).toHaveBeenCalledWith('assignment', { expected_version: 4, request_key: expect.stringMatching(/^native-handoff-/) }, 'csrf');
  expect(api.getTeamOverview).toHaveBeenCalledTimes(2);
  const viewer = await render(makeApi(), 'viewer');
  expect(viewer.root.findAllByProps({ accessibilityLabel: '确认接手 发布验证' })).toHaveLength(0);
  const unrelated = makeApi(); unrelated.getTeamOverview.mockResolvedValue({ ...overview, responsibilities: [{ ...overview.responsibilities[0]!, assignments: [{ id: 'other', user_id: 'someone-else', state: 'pending', checkpoint: '' }] }] });
  const another = await render(unrelated);
  expect(another.root.findAllByProps({ accessibilityLabel: '确认接手 发布验证' })).toHaveLength(0);
});

it('keeps the same idempotency key after uncertain acceptance', async () => {
  const api = makeApi(); api.acceptTeamAssignment.mockRejectedValue(new Error('网络连接中断'));
  const renderer = await render(api);
  await press(renderer, '确认接手 发布验证');
  await press(renderer, '确认接手 发布验证');
  expect(api.acceptTeamAssignment.mock.calls[0]).toEqual(api.acceptTeamAssignment.mock.calls[1]);
});

it('periodically rechecks authorization without a manual refresh', async () => {
  jest.useFakeTimers();
  const api = makeApi(); const renderer = await render(api); await read(renderer);
  api.getTeamSessions.mockRejectedValue(new Error('共享已撤销'));
  await act(async () => { jest.advanceTimersByTime(10000); });
  expect(renderedText(renderer)).not.toContain('完整输出');
});

it('lets a slow shared page finish across multiple polling intervals', async () => {
  jest.useFakeTimers();
  const api = makeApi();
  let finish!: (value: Awaited<ReturnType<typeof api.getTeamSessionPage>>) => void;
  api.getTeamSessionPage.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
  const renderer = await render(api); await read(renderer);
  expect(api.getTeamSessionPage).toHaveBeenCalledTimes(1);
  // A 30-second response must survive three 10-second background polls.
  await act(async () => { jest.advanceTimersByTime(30000); });
  expect(api.getTeamSessionPage).toHaveBeenCalledTimes(1);
  await act(async () => { finish({ items: [{ seq: 0, item_type: 'tool_call', text: '弱网完整结果', payload: { input: '完整输入', output: '慢请求完整输出' } }], next_after: 0, has_more: false }); });
  expect(renderedText(renderer)).toContain('弱网完整结果');
  expect(renderedText(renderer)).toContain('慢请求完整输出');
  // Polling resumes once that request has settled and can detect revocation.
  api.getTeamSessions.mockResolvedValue({ enabled: false, sessions: [] });
  await act(async () => { jest.advanceTimersByTime(10000); });
  expect(renderedText(renderer)).not.toContain('慢请求完整输出');
  expect(renderedText(renderer)).toContain('全透明模式已关闭');
});

it('ignores an in-flight shared page after leaving its goal', async () => {
  const api = makeApi();
  let finish!: (value: Awaited<ReturnType<typeof api.getTeamSessionPage>>) => void;
  api.getTeamSessionPage.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
  const renderer = await render(api); await read(renderer);
  await press(renderer, '返回共同目标');
  await act(async () => { finish({ items: [{ seq: 0, item_type: 'tool_call', text: '迟到的私密内容', payload: { input: '', output: '' } }], next_after: 0, has_more: false }); });
  expect(renderedText(renderer)).not.toContain('迟到的私密内容');
  expect(renderedText(renderer)).toContain('职责与交接');
});

it('clears shared content when the app enters the background', async () => {
  const handlers: ((state: AppStateStatus) => void)[] = [];
  const original = AppState.addEventListener;
  AppState.addEventListener = jest.fn((_type, handler) => {
    handlers.push(handler); return { remove: jest.fn() };
  }) as typeof AppState.addEventListener;
  try {
    const renderer = await render(makeApi()); await read(renderer);
    expect(renderedText(renderer)).toContain('完整输出');
    await act(async () => { handlers.forEach((handler) => handler('background')); });
    expect(renderedText(renderer)).not.toContain('完整输出');
  } finally { AppState.addEventListener = original; }
});

it('shows updated label for superseded decisions', async () => {
  const api = makeApi();
  api.getTeamObjective.mockResolvedValue({
    ...overview.objectives[0]!,
    content_version: 1,
    handoff: {
      decision: { id: 'd2', kind: 'supersede', status: 'active', note: '新正式决定', created_by: 'recipient', created_at: '2026-11-19T05:00:00' },
      responsibilities: overview.responsibilities,
    },
    work: [],
  });
  const renderer = await render(api);
  await press(renderer, '查看目标 共同发布');
  expect(renderedText(renderer)).toContain('最近正式决定（已更新）');
  expect(renderedText(renderer)).toContain('新正式决定');
});

it('shows empty notice when formal decision has been withdrawn', async () => {
  const api = makeApi();
  api.getTeamObjective.mockResolvedValue({
    ...overview.objectives[0]!,
    content_version: 1,
    handoff: { decision: null, responsibilities: overview.responsibilities },
    work: [],
  });
  const renderer = await render(api);
  await press(renderer, '查看目标 共同发布');
  expect(renderedText(renderer)).toContain('当前目标版本尚无正式决定。');
});

it('requires confirmation on the current proposal and hides approval for viewers', async () => {
  const api = makeApi();
  const renderer = await render(api);
  await press(renderer, '查看目标 共同发布');
  await press(renderer, '执行详情与验收');
  expect(renderedText(renderer)).toContain('abc123');
  expect(renderedText(renderer)).toContain('team-code');
  await press(renderer, '验收交付');
  expect(api.decideTeamWork).not.toHaveBeenCalled();
  await press(renderer, '确认验收');
  expect(api.decideTeamWork).toHaveBeenCalledWith('prop-1', expect.objectContaining({
    expected_task_version: 7, expected_run_revision: 3, decision: 'accept', mutation_id: expect.any(String),
  }), 'csrf');
  const viewer = await render(makeApi(), 'viewer');
  await press(viewer, '查看目标 共同发布');
  await press(viewer, '执行详情与验收');
  expect(renderedText(viewer)).toContain('差异格式');
  expect(renderedText(viewer)).not.toContain('验收交付');
});

it('keeps prior attempts read only and clears a pending confirmation when switching runs', async () => {
  const api = makeApi();
  const renderer = await render(api);
  await press(renderer, '查看目标 共同发布');
  await press(renderer, '执行详情与验收');
  await press(renderer, '验收交付');
  await press(renderer, '查看第 2 轮');
  expect(api.getTeamWork).toHaveBeenLastCalledWith('work', expect.anything(), 'old');
  expect(renderedText(renderer)).toContain('历史记录 · 只读');
  expect(renderedText(renderer)).not.toContain('确认验收');
  expect(renderedText(renderer)).not.toContain('验收交付');
  await press(renderer, '返回当前轮次');
  expect(renderedText(renderer)).toContain('验收交付');
  expect(api.decideTeamWork).not.toHaveBeenCalled();
});
