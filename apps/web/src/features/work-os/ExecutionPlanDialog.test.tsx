import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import type { WorkRunMutationResultV2, WorkTaskDetailV2 } from '@agenthub/protocol';
import { apiGet, apiPost } from '../../api';
import { ExecutionPlanDialog, type ExecutionPlanDialogProps } from './ExecutionPlanDialog';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
const get = vi.mocked(apiGet);
const post = vi.mocked(apiPost);

function fixture(): WorkTaskDetailV2 {
  return {
    schema: 'work-graph.task-detail.v2',
    task: { task_head_id: 'w1', task_id: 't1', project_id: 'p1', version: 7, projection_revision: 2,
      lifecycle_state: 'active', execution_state: 'not_started', review_state: 'not_requested', attention_state: 'none',
      current_run_id: null, title: 'Fix notifications', brief_markdown: 'Remove duplicate notifications',
      acceptance_criteria: [{ key: 'criterion-1', text: 'One notification per event' }], criterion_digest: 'c'.repeat(64) },
    runs: [], steps: [], dependencies: [], executions: [], checkpoints: [], handoffs: [], reviews: [], evidence: [],
  };
}
const saved: WorkRunMutationResultV2 = {
  schema: 'work-graph.run.v2', run_id: 'run1', version: 3, topology_revision: 1, state: 'active', revision: 1,
  predecessor_run_id: null, step_id: null, dependency_id: null,
};
function draftFixture(): WorkTaskDetailV2 {
  const detail = fixture();
  detail.task.current_run_id = 'run1';
  detail.task.review_state = 'changes_requested';
  detail.runs = [{ run_id: 'run1', revision: 2, version: 8, topology_revision: 3, state: 'draft', predecessor_run_id: 'old-run', criterion_snapshot_digest: 'c'.repeat(64) }];
  detail.steps = [
    { step_id: 's1', key: 'fix', kind: 'implement', title: 'Existing implementation', objective_markdown: 'Keep the existing scope.', version: 1, sequence_hint: 0, execution_state: 'not_started' },
    { step_id: 's2', key: 'test', kind: 'test', title: 'Existing verification', objective_markdown: 'Verify the requested changes.', version: 1, sequence_hint: 1, execution_state: 'not_started' },
  ];
  detail.dependencies = [{ step_dependency_id: 'd1', prerequisite_step_id: 's1', dependent_step_id: 's2' }];
  return detail;
}
function setup(overrides: Partial<ExecutionPlanDialogProps> = {}) {
  const props: ExecutionPlanDialogProps = {
    detail: fixture(), spaceId: 's1', locale: 'en-US', csrfToken: 'csrf', writable: true,
    onSaved: vi.fn(), onReload: vi.fn(), onClose: vi.fn(), onBusyChange: vi.fn(), ...overrides,
  };
  return { ...render(<ExecutionPlanDialog {...props} />), props };
}
const apiError = (status: number) => new AgentHubApiError({ message: 'Rejected', status, code: status === 409 ? 'WORK_GRAPH_TASK_VERSION_CONFLICT' : 'ACCESS_UNAVAILABLE' });

describe('ExecutionPlanDialog', () => {
  beforeEach(() => {
    get.mockReset().mockResolvedValue(fixture());
    post.mockReset().mockResolvedValue(saved);
  });

  it('keeps automatic verification read-only and waits for every independent branch', async () => {
    const detail = fixture();
    detail.task.acceptance_criteria[0] = { key: 'criterion-1', text: 'Check diff', verification_contract: 'automated_command', check: 'git_diff' };
    const { props } = setup({ detail });
    fireEvent.click(screen.getByRole('button', { name: 'Add step' }));
    fireEvent.change(screen.getAllByLabelText('Title')[1], { target: { value: 'Review' } });
    fireEvent.change(screen.getAllByLabelText('Objective')[1], { target: { value: 'Check correctness' } });
    fireEvent.click(screen.getByRole('checkbox', { name: /Run independent steps/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post.mock.calls[0][1]).toMatchObject({ steps: [
      { key: 'step-1', depends_on: [] }, { key: 'step-2', depends_on: [] },
      { kind: 'test', authority_ceiling: 'read_workspace', depends_on: ['step-1', 'step-2'] },
    ] });
  });

  it('saves a versioned plan with explicit read-only authority and does not start execution', async () => {
    const { props } = setup();
    expect(screen.getByLabelText('Title')).toHaveValue('Fix notifications');
    expect(screen.getByLabelText('Objective')).toHaveValue('Remove duplicate notifications');
    expect(screen.getByLabelText('Workspace access')).toHaveValue('read_workspace');
    expect(screen.getByText(/Saving does not begin Agent execution/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/work-graph/v2/tasks/w1/execution-plan', {
      mutation_id: expect.any(String), expected_task_version: 7,
      steps: [{ key: 'step-1', kind: 'implement', title: 'Fix notifications', objective_markdown: 'Remove duplicate notifications',
        required_capabilities: [], authority_ceiling: 'read_workspace', depends_on: [] }],
    }, 'csrf', { headers: { 'X-AgentHub-Space': 's1' } });
    expect(get).not.toHaveBeenCalled();
  });

  it('saves sequential dependencies, selected access and comma-separated capabilities', async () => {
    const { props } = setup();
    fireEvent.change(screen.getByLabelText('Workspace access'), { target: { value: 'write_workspace' } });
    fireEvent.change(screen.getByLabelText('Required capabilities (optional)'), { target: { value: 'code, tests，code' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add step' }));
    const second = within(screen.getByRole('group', { name: 'Step 2' }));
    fireEvent.change(second.getByLabelText('Title'), { target: { value: 'Regression tests' } });
    fireEvent.change(second.getByLabelText('Objective'), { target: { value: 'Run the regression suite.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post.mock.calls[0][1]).toMatchObject({ steps: [
      { authority_ceiling: 'write_workspace', required_capabilities: ['code', 'tests'], depends_on: [] },
      { key: 'step-2', kind: 'test', title: 'Regression tests', depends_on: ['step-1'] },
    ] });
  });

  it('removes steps without leaving an invalid dependency', async () => {
    setup();
    fireEvent.click(screen.getByRole('button', { name: 'Add step' }));
    const second = within(screen.getByRole('group', { name: 'Step 2' }));
    fireEvent.change(second.getByLabelText('Title'), { target: { value: 'Only remaining step' } });
    fireEvent.change(second.getByLabelText('Objective'), { target: { value: 'Review the work.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Remove step 1' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    expect(post.mock.calls[0][1]).toMatchObject({ steps: [{ key: 'step-2', depends_on: [] }] });
  });

  it('requires content for every step and validates UTF-8 bounds before posting', async () => {
    setup();
    fireEvent.change(screen.getByLabelText('Objective'), { target: { value: ' ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Add a title and objective');
    expect(post).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('Objective'), { target: { value: 'Complete it.' } });
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: '界'.repeat(81) } });
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    expect(screen.getByRole('alert')).toHaveTextContent('The plan is too long');
    expect(post).not.toHaveBeenCalled();
  });

  it('shows copied rework steps read-only and only activates their existing Run', async () => {
    const { props } = setup({ detail: draftFixture() });
    expect(screen.getByRole('heading', { name: 'Confirm the rework plan' })).toBeInTheDocument();
    expect(screen.getByText('Existing implementation')).toBeInTheDocument();
    expect(screen.getByText('After: Existing implementation')).toBeInTheDocument();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add step' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Use this plan' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/work-graph/v2/runs/run1/activate', {
      mutation_id: expect.any(String), expected_version: 8,
    }, 'csrf', { headers: { 'X-AgentHub-Space': 's1' } });
  });

  it('blocks an empty draft and a plan that is already active', () => {
    const detail = draftFixture(); detail.steps = []; detail.dependencies = [];
    const { props, rerender } = setup({ detail });
    expect(screen.getByRole('button', { name: 'Use this plan' })).toBeDisabled();
    const active = draftFixture(); active.runs[0].state = 'active';
    rerender(<ExecutionPlanDialog {...props} detail={active} />);
    expect(screen.getByRole('button', { name: 'Save plan' })).toBeDisabled();
    expect(screen.getByText(/already has an execution plan/)).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });

  it('locks close/edit/double-submit while saving and reports busy state', () => {
    post.mockImplementation(() => new Promise(() => {}));
    const { props } = setup();
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    expect(screen.getByRole('button', { name: 'Close' })).toBeDisabled();
    expect(screen.getByLabelText('Title')).toBeDisabled();
    fireEvent.submit(screen.getByRole('button', { name: 'Saving…' }).closest('form')!);
    fireEvent(screen.getByRole('dialog'), new Event('cancel', { bubbles: true, cancelable: true }));
    expect(post).toHaveBeenCalledOnce();
    expect(props.onClose).not.toHaveBeenCalled();
    expect(props.onBusyChange).toHaveBeenLastCalledWith(true);
  });

  it('retries exactly the original envelope after response loss', async () => {
    post.mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce(saved);
    const { props } = setup();
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await screen.findByRole('button', { name: 'Retry save' });
    expect(screen.getByLabelText('Title')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Close' })).toBeDisabled();
    expect(props.onBusyChange).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByRole('button', { name: 'Retry save' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });

  it.each([401, 403, 404])('preserves an unknown save after %i until access is rechecked and exact retry succeeds', async (status) => {
    post.mockRejectedValueOnce(new Error('lost')).mockRejectedValueOnce(apiError(status)).mockResolvedValueOnce(saved);
    const { props } = setup();
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Retry save' }));
    await screen.findByRole('button', { name: 'Recheck access' });
    expect(screen.getByRole('button', { name: 'Retry save' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Close' })).toBeDisabled();
    expect(screen.getByLabelText('Title')).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Recheck access' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry save' })).not.toBeDisabled());
    expect(get).toHaveBeenCalledExactlyOnceWith('/api/work-graph/v2/tasks/w1', { headers: { 'X-AgentHub-Space': 's1' } });
    expect(post).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole('button', { name: 'Retry save' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post.mock.calls[2]).toEqual(post.mock.calls[0]);
  });

  it('requires explicit reload and fresh detail after a conflict while retaining the draft', async () => {
    post.mockRejectedValueOnce(apiError(409)).mockResolvedValueOnce(saved);
    const { props, rerender } = setup();
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'My edited title' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await screen.findByRole('button', { name: 'Reload Work' });
    const refreshed = { ...props.detail, task: { ...props.detail.task, version: 8 } };
    rerender(<ExecutionPlanDialog {...props} detail={refreshed} />);
    expect(screen.getByRole('button', { name: 'Save plan' })).toBeDisabled();
    expect(props.onReload).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Reload Work' }));
    expect(props.onReload).toHaveBeenCalledOnce();
    expect(screen.getByRole('button', { name: 'Save plan' })).toBeDisabled();
    rerender(<ExecutionPlanDialog {...props} detail={{ ...refreshed }} />);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save plan' })).not.toBeDisabled());
    expect(screen.getByLabelText('Title')).toHaveValue('My edited title');
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post.mock.calls[1][1]).toMatchObject({ expected_task_version: 8, steps: [{ title: 'My edited title' }] });
    expect(post.mock.calls[1][1]).not.toEqual(post.mock.calls[0][1]);
  });

  it('does not submit when readonly, and permits closing a definitive rejected save', async () => {
    const { props, rerender } = setup({ writable: false });
    expect(screen.getByLabelText('Title')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Save plan' })).toBeDisabled();
    rerender(<ExecutionPlanDialog {...props} writable />);
    post.mockRejectedValueOnce(apiError(422));
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await screen.findByRole('alert');
    expect(screen.getByLabelText('Title')).not.toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(props.onClose).toHaveBeenCalledOnce();
  });

  it('ignores a late response after the Space changes and initializes its own draft', async () => {
    let resolve!: (value: WorkRunMutationResultV2) => void;
    post.mockImplementation(() => new Promise((done) => { resolve = done; }));
    const { props, rerender } = setup();
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Old draft' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    const next = fixture(); next.task.title = 'New Space work';
    rerender(<ExecutionPlanDialog {...props} detail={next} spaceId="s2" />);
    await act(async () => resolve(saved));
    expect(props.onSaved).not.toHaveBeenCalled();
    expect(screen.getByLabelText('Title')).toHaveValue('New Space work');
    expect(screen.getByRole('button', { name: 'Save plan' })).not.toBeDisabled();
  });

  it('contains keyboard focus, focuses the title, restores focus and permits Escape when unlocked', () => {
    const opener = document.createElement('button'); document.body.append(opener); opener.focus();
    const { props, unmount } = setup();
    expect(screen.getByLabelText('Title')).toHaveFocus();
    const first = screen.getByRole('button', { name: 'Close' });
    const last = screen.getByRole('button', { name: 'Save plan' });
    last.focus(); fireEvent.keyDown(last, { key: 'Tab' }); expect(first).toHaveFocus();
    fireEvent.keyDown(first, { key: 'Tab', shiftKey: true }); expect(last).toHaveFocus();
    fireEvent(screen.getByRole('dialog'), new Event('cancel', { bubbles: true, cancelable: true }));
    expect(props.onClose).toHaveBeenCalledOnce();
    unmount(); expect(opener).toHaveFocus(); opener.remove();
  });

  it('treats malformed success responses as unconfirmed instead of creating another request', async () => {
    post.mockResolvedValueOnce({ ok: true }).mockResolvedValueOnce(saved);
    const { props } = setup();
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Retry save' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });

  it('hides private plan content when access is lost while preserving exact retry after recovery', async () => {
    post.mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce(saved);
    const { props, rerender } = setup();
    fireEvent.click(screen.getByRole('button', { name: 'Save plan' }));
    await screen.findByRole('button', { name: 'Retry save' });
    rerender(<ExecutionPlanDialog {...props} accessUnavailable writable={false} />);
    expect(screen.queryByText('Fix notifications')).not.toBeInTheDocument();
    expect(screen.queryByDisplayValue('Fix notifications')).not.toBeInTheDocument();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Close' })).toBeDisabled();
    expect(props.onBusyChange).toHaveBeenLastCalledWith(true);
    const recovery = screen.getByRole('button', { name: 'Recheck Work access' });
    fireEvent.submit(recovery.closest('form')!);
    expect(post).toHaveBeenCalledOnce();
    fireEvent.click(recovery);
    expect(props.onReload).toHaveBeenCalledOnce();
    rerender(<ExecutionPlanDialog {...props} />);
    fireEvent.click(screen.getByRole('button', { name: 'Retry save' }));
    await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });

  it.each([['zh-CN', '保存计划', '工作区权限'], ['zh-TW', '儲存計畫', '工作區權限']] as const)('renders final localized copy for %s', (locale, saveLabel, accessLabel) => {
    setup({ locale });
    expect(screen.getByRole('button', { name: saveLabel })).toBeInTheDocument();
    expect(screen.getByLabelText(accessLabel)).toHaveValue('read_workspace');
  });
});
