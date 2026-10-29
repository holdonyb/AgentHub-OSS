import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { SessionHandoff } from './SessionHandoff';
import { invalidateAccessContext } from '../../accessRecovery';

const api = vi.hoisted(() => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
vi.mock('../../api', () => api);
vi.mock('./JobProgress', () => ({ JobProgress: () => <p>已收到交接</p> }));
const props = { sessionId: 'source', userId: 'user', spaceId: 'space', csrfToken: 'csrf', locale: 'zh-CN' as const, onClose: vi.fn(), onOpenSession: vi.fn() };
const plan = { context_sha256: 'a'.repeat(64), backends: ['codex', 'claude'], context: {
  title: '前端任务', goal: '完成交互', worker_id: 'worker', workspace_root: '/repo', completed: [{ title: '完成列表' }],
  pending: [{ title: '测试筛选' }], acceptance: [{ text: '手机可用' }], checkpoints: [], workspace_versions: [], file_versions: [],
} };
beforeEach(() => {
  sessionStorage.clear(); vi.clearAllMocks();
  api.apiGet.mockImplementation(async (path: string) => path.endsWith('/handoff') ? plan : { job: { status: 'succeeded', result_text: 'created_session_id=receiver\n已完成审查', error_text: null } });
  api.apiPost.mockResolvedValue({ job: { job_id: 'job-1' } });
});
afterEach(cleanup);

it('recovers the exact uncertain handoff and opens the receiving session', async () => {
  api.apiPost.mockRejectedValueOnce(new Error('response lost'));
  const view = render(<SessionHandoff {...props} />);
  await screen.findByText('完成交互');
  fireEvent.change(screen.getByLabelText('接手的执行端'), { target: { value: 'claude' } });
  fireEvent.change(screen.getByLabelText('工作方式'), { target: { value: 'review' } });
  fireEvent.change(screen.getByLabelText('接续或审查要求'), { target: { value: '请检查交互' } });
  fireEvent.click(screen.getByRole('button', { name: '交给执行端' }));
  await screen.findByRole('button', { name: '重试原交接' });
  const original = api.apiPost.mock.calls[0][1];
  expect(original).toMatchObject({ backend: 'claude', mode: 'review', context_sha256: plan.context_sha256 });
  view.unmount(); render(<SessionHandoff {...props} />);
  await screen.findByText('完成交互');
  expect(screen.getByLabelText('接续或审查要求')).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: '重试原交接' }));
  await screen.findByRole('button', { name: '打开接手的会话' });
  expect(api.apiPost.mock.calls[1][1]).toEqual(original);
  fireEvent.click(screen.getByRole('button', { name: '打开接手的会话' }));
  expect(props.onOpenSession).toHaveBeenCalledWith('receiver');
  fireEvent.click(screen.getByRole('button', { name: '准备新的交接' }));
  await screen.findByRole('button', { name: '交给执行端' });
  expect(api.apiPost).toHaveBeenCalledTimes(2);
});

it('clears even completed content and recovery state when access changes', async () => {
  sessionStorage.setItem('agenthub.handoff.v1:user:space:source', JSON.stringify({ job_id: 'job-1' }));
  render(<SessionHandoff {...props} />);
  await screen.findByText('已完成审查');
  act(() => invalidateAccessContext());
  await waitFor(() => expect(screen.queryByText('已完成审查')).not.toBeInTheDocument());
  expect(screen.queryByText('完成交互')).not.toBeInTheDocument();
  expect(sessionStorage.getItem('agenthub.handoff.v1:user:space:source')).toBeNull();
  expect(screen.queryByRole('button', { name: '交给执行端' })).not.toBeInTheDocument();
});
