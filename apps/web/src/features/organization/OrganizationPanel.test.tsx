import { webcrypto } from 'node:crypto';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrganizationPanel } from './OrganizationPanel';
import { organizationRequest } from './organizationRecovery';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn(), apiPut: vi.fn() }));
import { apiGet, apiPost, apiPut } from '../../api';
const get = vi.mocked(apiGet), post = vi.mocked(apiPost), put = vi.mocked(apiPut);
const props = { userId: 'member-b', spaceId: 'team', csrfToken: 'csrf', locale: 'zh-CN' as const, canManage: true, canOperate: true, onClose: vi.fn(), onOpenWork: vi.fn() };
const goal = { id: 'goal', title: '可靠交付', description: '两个项目共同验收', criteria: ['兼容性通过'], project_ids: ['backend'],
  state: 'active', version: 3, content_version: 1, priority: 50, max_attempts: 20, max_repairs: 2 };
const overview = { settings: { version: 0, state: 'paused', purpose: '', max_attempts: 100, max_concurrency: 4 },
  objectives: [goal], responsibilities: [{ id: 'role', title: '工程交付', description: '', project_ids: ['backend'], state: 'active', version: 2,
    assignments: [{ id: 'assignment', user_id: 'member-b', state: 'pending', checkpoint: '接口已整理' }] }],
  projects: [{ project_id: 'backend', name: '后端项目' }], members: [{ user_id: 'member-b', label: 'B', role: 'operator' }] };

beforeEach(() => {
  vi.resetAllMocks(); sessionStorage.clear();
  vi.stubGlobal('crypto', webcrypto);
  get.mockImplementation(async (path) => {
    if (path.endsWith('/sessions')) return { enabled: false, version: 0, sessions: [] };
    if (path.startsWith('/api/remote-projects/')) return { version: 0, enabled: false, allow_write: false, authorized: false, can_manage: false };
    if (path.endsWith('/runtime')) return { profiles: [], mandates: [], signals: [] };
    if (path.endsWith('/objectives/goal')) return { ...goal, work: [{ task_head_id: 'work', responsibility_id: 'role', execution_state: 'succeeded', review_state: 'accepted', objective_version: 1, task_version: 7, projection_revision: 4, current_run_id: 'run', superseded_by: null }], available_work: [{ task_head_id: 'work', title: '实现接口', project_id: 'backend' }], decisions: [] };
    return overview;
  });
  post.mockResolvedValue({ id: 'saved', version: 4 }); put.mockResolvedValue({ version: 1 });
});

describe('organization collaboration', () => {
  it('opens the current source and accepts from the handoff card', async () => {
    const decision = { id: 'latest', note: '支付回归通过后再定发布日期', created_by: 'member-b',
      created_at: '2026-11-19T03:00:00', kind: 'principle' };
    const load = get.getMockImplementation()!;
    get.mockImplementation(async (path, options) => path.endsWith('/objectives/goal') ? {
      ...goal, work: [], available_work: [], decisions: [decision, { ...decision, id: 'old', note: '争取周五上线' }],
      handoff: { decision, responsibilities: overview.responsibilities },
    } : load(path, options));
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: /可靠交付/ }));
    const panel = await screen.findByRole('region', { name: '任务接手' });
    expect(panel).toHaveTextContent('支付回归通过后再定发布日期');
    expect(panel).not.toHaveTextContent('争取周五上线');
    fireEvent.click(within(panel).getByRole('button', { name: '查看决定原文' }));
    expect(document.activeElement).toHaveTextContent(decision.note);
    fireEvent.click(within(panel).getByRole('button', { name: /确认接手 · 工程交付/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/organization/assignments/assignment/accept',
      expect.objectContaining({ expected_version: 2 }), 'csrf', expect.anything()));
  });

  it('lets the intended member accept a handoff with the observed responsibility version', async () => {
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: '确认接手' }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0]).toEqual(['/api/organization/assignments/assignment/accept',
      expect.objectContaining({ expected_version: 2, request_key: expect.any(String) }), 'csrf', expect.objectContaining({ headers: { 'X-AgentHub-Space': 'team' } })]);
  });

  it('binds objective acceptance to the exact task and run evidence shown', async () => {
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: /可靠交付/ }));
    const notes = await screen.findByLabelText('决定说明');
    fireEvent.change(notes, { target: { value: '已检查完整结果' } });
    fireEvent.click(screen.getByRole('button', { name: '验收目标' }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0][1]).toMatchObject({ expected_version: 3, kind: 'accept', task_head_ids: ['work'],
      observed_work: [{ task_head_id: 'work', version: 7, projection_revision: 4, run_id: 'run' }] });
  });

  it('allows an administrator to disable a broken remote connection', async () => {
    const load = get.getMockImplementation()!;
    get.mockImplementation(async (path, options) => path === '/api/remote-projects/backend' ? {
      version: 7, enabled: true, allow_write: false, authorized: true, can_manage: true,
      read_status: 'connection_unavailable', connection: 'unavailable', connections: [], user_ids: ['member-b'],
    } : load(path, options));
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: /可靠交付/ }));
    expect(await screen.findByText('远程连接配置不可用，请联系项目管理员。')).toBeInTheDocument();
    fireEvent.click(screen.getByText('管理远程授权'));
    fireEvent.click(screen.getByText('关闭远程访问'));
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/remote-projects/backend', expect.objectContaining({
      expected_version: 7, connection: 'unavailable', enabled: false, allow_write: false, user_ids: [],
    }), 'csrf', expect.anything()));
  });

  it('opens a project-specific read-only conversation from effective access', async () => {
    const load = get.getMockImplementation()!;
    get.mockImplementation(async (path, options) => path === '/api/remote-projects/backend' ? {
      version: 7, enabled: true, allow_write: false, authorized: true, can_manage: false, read_status: 'ready',
    } : load(path, options));
    const onDiscuss = vi.fn();
    render(<OrganizationPanel {...props} onDiscuss={onDiscuss} />);
    fireEvent.click(await screen.findByRole('button', { name: /可靠交付/ }));
    fireEvent.click(await screen.findByRole('button', { name: '打开只读对话' }));
    expect(onDiscuss).toHaveBeenCalledWith({ project_ids: ['backend'], authority: 'read_workspace', file_read_only: true });
  });

  it('keeps a failed request identity for retry and reports a conflict', async () => {
    post.mockRejectedValueOnce(new Error('记录已被其他成员修改'));
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: '确认接手' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('其他成员修改');
    const firstKey = (post.mock.calls[0][1] as { request_key: string }).request_key;
    fireEvent.click(screen.getByRole('button', { name: '确认接手' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect((post.mock.calls[1][1] as { request_key: string }).request_key).toBe(firstKey);
  });

  it('offers a readable view to viewers without mutation controls', async () => {
    render(<OrganizationPanel {...props} userId="viewer" canManage={false} canOperate={false} />);
    await screen.findByRole('button', { name: /可靠交付/ });
    expect(screen.queryByRole('button', { name: '创建目标' })).toBeNull();
    expect(screen.queryByRole('button', { name: '创建职责' })).toBeNull();
    expect(screen.queryByRole('button', { name: '确认接手' })).toBeNull();
    expect(screen.queryByRole('button', { name: '启用组织' })).toBeNull();
  });

  it('uses only valid settings fields when enabling the organization', async () => {
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: '启用组织' }));
    await waitFor(() => expect(put).toHaveBeenCalled());
    expect(put.mock.calls[0][1]).toEqual({ purpose: '', state: 'running', expected_version: 0, max_attempts: 100,
      max_concurrency: 4, request_key: expect.any(String) });
  });

  it('blocks saving a mandate until selected profiles can satisfy independent review', async () => {
    const load = get.getMockImplementation()!;
    get.mockImplementation(async (path, options) => path.endsWith('/runtime') ? {
      profiles: [
        { profile_id: 'impl-a', name: '实现者 A', provider: 'codex', status: 'ready', roles: ['implementer', 'planner'] },
        { profile_id: 'impl-b', name: '实现者 B', provider: 'claude', status: 'ready', roles: ['implementer', 'planner'] },
        { profile_id: 'rev-off', name: '离线审查者', provider: 'claude', status: 'offline', roles: ['reviewer'] },
        { profile_id: 'rev-c', name: '审查者 C', provider: 'claude', status: 'ready', roles: ['reviewer'] },
      ],
      mandates: [],
      signals: [],
    } : load(path, options));
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: /可靠交付/ }));
    fireEvent.click(await screen.findByText('创建有范围的运行授权'));
    fireEvent.change(screen.getByLabelText('职责'), { target: { value: 'role' } });
    fireEvent.click(screen.getByLabelText(/实现者 A/));
    fireEvent.click(screen.getByLabelText(/实现者 B/));
    expect(screen.getByRole('alert')).toHaveTextContent('无法同时满足执行与独立审查');
    expect(screen.getByRole('button', { name: '保存运行授权' })).toBeDisabled();
    fireEvent.click(screen.getByLabelText(/离线审查者/));
    expect(screen.getByRole('button', { name: '保存运行授权' })).toBeDisabled();
    fireEvent.click(screen.getByLabelText(/审查者 C/));
    expect(screen.getByRole('button', { name: '保存运行授权' })).toBeEnabled();
  });

  it('configures bounded replanning follow-up and renders exhausted/revoked product copy', async () => {
    const load = get.getMockImplementation()!;
    get.mockImplementation(async (path, options) => {
      if (path === '/api/assistant/runtimes') {
        return { items: [{ worker_id: 'cloud-1', worker_name: 'Cloud Worker', backend: 'codex', supported: true, status: 'online' }] };
      }
      if (path.endsWith('/runtime')) {
        return {
          profiles: [
            { profile_id: 'impl-a', name: '实现者 A', provider: 'codex', status: 'ready', roles: ['implementer', 'planner'] },
            { profile_id: 'rev-c', name: '审查者 C', provider: 'claude', status: 'ready', roles: ['reviewer'] },
          ],
          mandates: [
            {
              id: 'mandate-off', state: 'active', version: 1, expires_at: '2026-12-31T00:00:00Z',
              project_ids: ['backend'], max_attempts: 10, attempts_used: 1, authority: 'write_workspace',
              followup: { version: 0, enabled: false, mode: 'advisory', replan_authority: 'read_workspace', max_auto_turns: 3, events: ['accepted'] },
            },
            {
              id: 'mandate-limit', state: 'active', version: 1, expires_at: '2026-12-31T00:00:00Z',
              project_ids: ['backend'], max_attempts: 10, attempts_used: 3, authority: 'read_workspace',
              followup: {
                version: 2, enabled: true, mode: 'bounded_replan', replan_authority: 'read_workspace',
                max_auto_turns: 2, auto_turns_used: 2, remaining_auto_turns: 0, limit_reached: true,
                route: { worker_id: 'cloud-1', backend: 'codex', model: 'codex-mini' },
                latest: { state: 'unavailable' },
              },
            },
          ],
          signals: [{ id: 'sig-limit', state: 'attention', note: 'followup_limit' }],
        };
      }
      return load(path, options);
    });
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: /可靠交付/ }));
    expect(await screen.findByText('自动推进次数已用完，需要负责人查看进展并决定下一步。')).toBeInTheDocument();
    const mandateSelect = screen.getByLabelText('使用哪份运行授权');
    fireEvent.change(mandateSelect, { target: { value: 'mandate-limit' } });
    expect(screen.getByText('自动跟进次数已达上限，请查看进展并决定下一步。')).toBeInTheDocument();
    expect(screen.getByText('原跟进涉及的项目或来源权限已变更，内容已隐藏。')).toBeInTheDocument();

    fireEvent.change(mandateSelect, { target: { value: 'mandate-off' } });
    const summary = screen.getByText(/验收与阻塞自动跟进 · 已关闭/);
    fireEvent.click(summary);
    const details = summary.closest('details')!;
    details.open = true;
    fireEvent(details, new Event('toggle'));
    fireEvent.change(within(details).getByLabelText('跟进模式'), { target: { value: 'bounded_replan' } });
    fireEvent.click(within(details).getByLabelText('工作受阻或修复达上限时也触发'));
    fireEvent.click(within(details).getByLabelText('上游依赖验收就绪时也触发'));
    fireEvent.change(within(details).getByLabelText('自动跟进次数上限'), { target: { value: '5' } });
    await within(details).findByRole('option', { name: /Cloud Worker/ });
    fireEvent.change(within(details).getByLabelText('模型来源'), { target: { value: 'cloud-1:codex' } });
    fireEvent.click(within(details).getByRole('button', { name: '开启自动跟进' }));
    await waitFor(() => expect(put).toHaveBeenCalledWith(
      '/api/organization/mandates/mandate-off/followup',
      expect.objectContaining({
        enabled: true, expected_version: 0, worker_id: 'cloud-1', backend: 'codex',
        mode: 'bounded_replan', replan_authority: 'read_workspace', max_auto_turns: 5,
        events: ['accepted', 'blocked', 'dependency_ready'],
      }),
      'csrf',
      expect.anything(),
    ));
  });

  it('supports superseding and withdrawing active decisions with audit status badges', async () => {
    const load = get.getMockImplementation()!;
    get.mockImplementation(async (path, options) => path.endsWith('/objectives/goal') ? {
      ...goal,
      work: [],
      available_work: [],
      decisions: [
        { id: 'd2', kind: 'supersede', status: 'active', objective_version: 1, note: '改为先跑回归再发版', created_by: 'member-b', target_decision_id: 'd1', replaced_by_decision_id: null },
        { id: 'd1', kind: 'principle', status: 'superseded', objective_version: 1, note: '周五直接发版', created_by: 'member-b', target_decision_id: null, replaced_by_decision_id: 'd2' },
      ],
      handoff: {
        decision: { id: 'd2', kind: 'supersede', status: 'active', note: '改为先跑回归再发版', created_by: 'member-b', created_at: '2026-11-19T03:00:00' },
        responsibilities: overview.responsibilities,
      },
    } : load(path, options));
    render(<OrganizationPanel {...props} />);
    fireEvent.click(await screen.findByRole('button', { name: /可靠交付/ }));
    expect(await screen.findByText('已被新决定替代')).toBeInTheDocument();
    expect(screen.getByText('已替代原决定')).toBeInTheDocument();
    const d1Card = document.getElementById('organization-decision-d1')!;
    expect(within(d1Card).queryByRole('button', { name: '替代此决定' })).toBeNull();

    const d2Card = document.getElementById('organization-decision-d2')!;
    fireEvent.click(within(d2Card).getByRole('button', { name: '撤回此决定' }));
    fireEvent.change(within(d2Card).getByLabelText('撤回原因'), { target: { value: '发布窗口后移' } });
    fireEvent.click(within(d2Card).getByRole('button', { name: '确认撤回' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith(
      '/api/organization/objectives/goal/decisions',
      expect.objectContaining({ expected_version: 3, kind: 'withdraw', target_decision_id: 'd2', note: '发布窗口后移' }),
      'csrf',
      expect.anything(),
    ));
  });

  it('persists only opaque identity, isolates accounts and spaces, and clears completed requests', async () => {
    const first = await organizationRequest('b', 'team', 'create', { title: 'PRIVATE_TEST_TITLE' });
    const retry = await organizationRequest('b', 'team', 'create', { title: 'PRIVATE_TEST_TITLE' });
    expect(retry.requestKey).toBe(first.requestKey);
    expect((await organizationRequest('c', 'team', 'create', { title: 'PRIVATE_TEST_TITLE' })).requestKey).not.toBe(first.requestKey);
    expect((await organizationRequest('b', 'personal', 'create', { title: 'PRIVATE_TEST_TITLE' })).requestKey).not.toBe(first.requestKey);
    expect(JSON.stringify(sessionStorage)).not.toContain('PRIVATE_TEST_TITLE');
    first.complete();
    expect((await organizationRequest('b', 'team', 'create', { title: 'PRIVATE_TEST_TITLE' })).requestKey).not.toBe(first.requestKey);
  });
});
