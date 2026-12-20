import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { AgentHubApiError } from '@agenthub/client-core';
import type {
  WorkInboxV2,
  WorkRunControlV1,
  WorkRunReadinessV1,
  WorkTaskDetailV2,
} from '@agenthub/protocol';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { useWorkOs, type WorkOsDataState } from './useWorkOs';
import {
  useStepOrchestration,
  type StepOrchestrationState,
} from './useStepOrchestration';
import {
  useRunOrchestration,
  type RunOrchestrationState,
} from './useRunOrchestration';
import { WorkOsShell } from './WorkOsShell';
import { apiGet, apiPost } from '../../api';

vi.mock('./useWorkOs', () => ({ useWorkOs: vi.fn() }));
vi.mock('./useStepOrchestration', () => ({ useStepOrchestration: vi.fn() }));
vi.mock('./useRunOrchestration', () => ({ useRunOrchestration: vi.fn() }));
vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));

const mockedUseWorkOs = vi.mocked(useWorkOs);
const mockedUseStepOrchestration = vi.mocked(useStepOrchestration);
const mockedUseRunOrchestration = vi.mocked(useRunOrchestration);

describe('Work creation entry', () => {
  it('shows the saved contract instead of empty execution controls before a plan exists', () => {
    const detail = workDetail();
    detail.task.current_run_id = null;
    detail.task.execution_state = 'not_started';
    detail.runs = []; detail.steps = []; detail.executions = [];
    mockedUseWorkOs.mockReturnValue(dataState({ detail }));
    mockedUseStepOrchestration.mockReturnValue(orchestrationState());
    mockedUseRunOrchestration.mockReturnValue({ readiness: null } as RunOrchestrationState);
    render(<WorkOsShell spaceId="space-1" spaceName="Team" locale="en-US" />);
    expect(screen.getByRole('heading', { name: 'Acceptance criteria' })).toBeInTheDocument();
    expect(within(screen.getByRole('heading', { name: 'Acceptance criteria' }).parentElement!).getByText('The canonical DAG is visible')).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Command Work' })).not.toBeInTheDocument();
    expect(screen.queryByText('0/0')).not.toBeInTheDocument();
    expect(screen.queryByRole('complementary', { name: 'Step Inspector' })).not.toBeInTheDocument();
  });
  it('opens the form and returns to My Work with the saved contract selected', async () => {
    const state = dataState();
    mockedUseWorkOs.mockReturnValue(state);
    mockedUseStepOrchestration.mockReturnValue(orchestrationState());
    mockedUseRunOrchestration.mockReturnValue({ readiness: null } as RunOrchestrationState);
    vi.mocked(apiGet).mockResolvedValue({ items: [{ project_id: 'p1', name: 'AgentHub', graph_version: 2, archived: false }] });
    vi.mocked(apiPost).mockResolvedValue({ task_head_id: 'new-work' });
    render(<WorkOsShell spaceId="space-1" spaceName="Team" locale="en-US" workGraphWritable csrfToken="csrf" />);
    fireEvent.click(screen.getByRole('button', { name: /Needs review/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    const dialog = screen.getByRole('dialog');
    await screen.findByRole('option', { name: 'AgentHub' });
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'New delivery' } });
    fireEvent.change(within(dialog).getByLabelText('Objective'), { target: { value: 'Complete the change' } });
    fireEvent.change(within(dialog).getByLabelText('Acceptance criteria'), { target: { value: 'Tests pass' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create Work' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(state.retryInbox).toHaveBeenCalledWith('new-work');
    expect(mockedUseWorkOs).toHaveBeenLastCalledWith({ spaceId: 'space-1', lens: 'my_work', freezeSelection: false });
  });

  it('offers a first Work action in the mobile empty queue only when writes are enabled', () => {
    const empty = { ...inbox(), items: [], counts: { my_work: 0, needs_attention: 0, needs_review: 0, team_queue: 0 } };
    mockedUseWorkOs.mockReturnValue(dataState({ inbox: empty, detail: null }));
    mockedUseStepOrchestration.mockReturnValue(orchestrationState());
    mockedUseRunOrchestration.mockReturnValue({ readiness: null } as RunOrchestrationState);
    const { rerender } = render(<WorkOsShell spaceId="space-1" spaceName="Team" locale="en-US" compact />);
    expect(screen.queryByRole('button', { name: 'Create your first Work' })).not.toBeInTheDocument();
    rerender(<WorkOsShell spaceId="space-1" spaceName="Team" locale="en-US" compact workGraphWritable />);
    expect(within(screen.getByRole('complementary', { name: 'Work queue' })).getByRole('button', { name: 'Create your first Work' })).toBeInTheDocument();
    expect(screen.queryByText('Select a Work item from the queue.')).not.toBeInTheDocument();
  });
});

function workDetail(): WorkTaskDetailV2 {
  return {
    schema: 'work-graph.task-detail.v2',
    task: {
      task_head_id: 'work-1', task_id: 'task-1', project_id: 'project-1',
      version: 4, projection_revision: 5, lifecycle_state: 'active',
      execution_state: 'running', review_state: 'pending', attention_state: 'review_required',
      current_run_id: 'run-1', title: 'Release Work Graph',
      brief_markdown: 'Coordinate planning, implementation, verification, and review.',
      acceptance_criteria: [
        { key: 'graph-visible', text: 'The canonical DAG is visible' },
        { key: 'tests-pass', text: 'Focused tests pass' },
      ],
      criterion_digest: 'a'.repeat(64),
    },
    runs: [
      {
        run_id: 'run-1', revision: 2, version: 3, topology_revision: 2,
        state: 'active', predecessor_run_id: null, criterion_snapshot_digest: 'b'.repeat(64),
      },
    ],
    steps: [
      {
        step_id: 'step-plan', key: 'plan', kind: 'plan', title: 'Freeze release plan',
        objective_markdown: 'Confirm scope and acceptance.', version: 2,
        sequence_hint: 10, execution_state: 'succeeded',
      },
      {
        step_id: 'step-test', key: 'test', kind: 'test', title: 'Run release verification',
        objective_markdown: 'Verify the Work Graph release.', version: 3,
        sequence_hint: 20, execution_state: 'running',
      },
    ],
    dependencies: [
      {
        step_dependency_id: 'dependency-1', prerequisite_step_id: 'step-plan',
        dependent_step_id: 'step-test',
      },
    ],
    executions: [
      {
        execution_link_id: 'execution-1', step_id: 'step-test', attempt_number: 1,
        execution_id: 'task-execution-1', job_id: 'job-1', session_id: 'session-1',
        runtime_id: 'runtime-opencode', runtime_generation: 2,
        linked_at: '2026-09-01T01:00:00Z', link_reason: 'scheduler_assignment',
      },
    ],
    checkpoints: [
      {
        checkpoint_id: 'checkpoint-1', step_id: 'step-test', predecessor_checkpoint_id: null,
        summary_markdown: 'Verification is resumable.', envelope_sha256: 'c'.repeat(64),
        created_at: '2026-09-01T01:30:00Z',
      },
    ],
    handoffs: [
      {
        handoff_id: 'handoff-1', step_id: 'step-test', requested_role: 'reviewer',
        envelope_sha256: 'd'.repeat(64), receipt_decision: 'accepted',
      },
    ],
    evidence: [
      {
        artifact_evidence_id: 'evidence-1', artifact_id: 'artifact-1', step_id: 'step-test',
        title: 'Graph verification', content_kind: 'report', mime_type: 'text/markdown',
        byte_size: 120, sha256: 'e'.repeat(64), criterion_keys: ['graph-visible'],
        criterion_verifications: [
          { criterion_key: 'graph-visible', decision: 'criterion_verified', sequence: 1 },
        ],
        verification_state: 'criterion_verified',
      },
    ],
    reviews: [],
  };
}

function inbox(): WorkInboxV2 {
  const detail = workDetail();
  return {
    schema: 'work-graph.inbox.v2', lens: 'my_work', truncated: false,
    counts: { my_work: 2, needs_attention: 1, needs_review: 1, team_queue: 4 },
    items: [
      {
        ...detail.task,
        project_name: 'AgentHub',
        brief_markdown: detail.task.brief_markdown,
        updated_at: '2026-09-01T01:00:00Z',
      },
      {
        ...detail.task,
        task_head_id: 'work-2', task_id: 'task-2', title: 'Repair stale lease',
        project_name: 'AgentHub', brief_markdown: 'Recover one blocked Step.',
        attention_state: 'blocked', review_state: 'not_requested', execution_state: 'blocked',
        updated_at: '2026-09-01T00:00:00Z',
      },
    ],
  };
}

function dataState(overrides: Partial<WorkOsDataState> = {}): WorkOsDataState {
  return {
    inbox: inbox(), inboxLoading: false, inboxError: null,
    selectedTaskHeadId: 'work-1', detail: workDetail(), detailLoading: false, detailError: null,
    selectWork: vi.fn(), retryInbox: vi.fn(), retryDetail: vi.fn(),
    ...overrides,
  };
}

function orchestrationState(overrides: Partial<StepOrchestrationState> = {}): StepOrchestrationState {
  return {
    leases: [], activeLease: null, preview: null, loading: false, error: null,
    reassigningProfileId: null, reassignError: null, retry: vi.fn(), reassign: vi.fn(),
    ...overrides,
  };
}

const runningControl: WorkRunControlV1 = {
  schema: 'orchestration.run-control.v1', control_id: 'control-1', run_id: 'run-1',
  state: 'running', version: 1, last_transition_reason: 'operator_started',
  max_attempts: 8, max_cost_units: 8000, reserved_attempts: 1,
  reserved_cost_units: 10, budget_revision: 1,
  started_at: '2026-09-03T10:00:00Z', paused_at: null, resumed_at: null, cancelled_at: null,
};

const readyRun: WorkRunReadinessV1 = {
  schema: 'orchestration.run-readiness.v1', run_id: 'run-1', run_version: 3,
  run_state: 'active', dispatchable: true, reason_codes: [], ready_step_ids: ['step-test'],
  steps: [
    {
      step_id: 'step-plan', step_version: 2, execution_state: 'succeeded', status: 'terminal',
      reason_codes: [], blocking_step_ids: [],
    },
    {
      step_id: 'step-test', step_version: 3, execution_state: 'not_started', status: 'ready',
      reason_codes: [], blocking_step_ids: [],
    },
  ],
};

function runOrchestrationState(overrides: Partial<RunOrchestrationState> = {}): RunOrchestrationState {
  return {
    control: null, readiness: null, lastDispatch: null, loading: false, error: null,
    activeAction: null, actionError: null, uncertain: false, retryMutation: vi.fn().mockResolvedValue(undefined), retry: vi.fn(), start: vi.fn().mockResolvedValue(undefined),
    pause: vi.fn().mockResolvedValue(undefined), resume: vi.fn().mockResolvedValue(undefined),
    cancel: vi.fn().mockResolvedValue(undefined), dispatch: vi.fn().mockResolvedValue(undefined),
    updateBudget: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  };
}

describe('WorkOsShell', () => {
  beforeEach(() => {
    mockedUseWorkOs.mockReset();
    mockedUseStepOrchestration.mockReset();
    mockedUseRunOrchestration.mockReset();
    vi.mocked(apiGet).mockReset();
    vi.mocked(apiPost).mockReset();
    mockedUseStepOrchestration.mockReturnValue(orchestrationState());
    mockedUseRunOrchestration.mockReturnValue(runOrchestrationState());
  });

  it('combines daily Mission Control lenses with the Work detail workspace', () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    const onOpenSessions = vi.fn();
    render(
      <WorkOsShell
        spaceId="space-1"
        spaceName="Design partners"
        locale="en-US"
        onOpenSessions={onOpenSessions}
      />,
    );

    expect(screen.getByRole('heading', { name: 'Mission Control' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /My Work/ })).toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('button', { name: /My Work/ })).toHaveAttribute('aria-label', 'My Work · 2');
    expect(screen.getByRole('button', { name: /Needs attention/ })).toHaveTextContent('1');
    expect(screen.getByRole('button', { name: 'Projects' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Knowledge' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Projects' })).not.toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('button', { name: /My Work/ })).toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('heading', { name: 'Release Work Graph' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Freeze release plan' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Needs attention/ }));
    expect(mockedUseWorkOs).toHaveBeenLastCalledWith({ spaceId: 'space-1', lens: 'needs_attention', freezeSelection: false });

    fireEvent.click(screen.getByRole('button', { name: 'Sessions' }));
    expect(onOpenSessions).toHaveBeenCalledTimes(1);
  });

  it('opens the existing team knowledge catalog without entering a Work run', async () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    vi.mocked(apiGet).mockResolvedValueOnce({ items: [] });
    render(<WorkOsShell spaceId="space-1" spaceName="Team" locale="en-US" />);
    fireEvent.click(screen.getByRole('button', { name: 'Knowledge' }));
    expect(await screen.findByRole('heading', { name: 'Team knowledge' })).toBeInTheDocument();
    expect(screen.getByText('No team skills yet')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Knowledge' })).toHaveAttribute('aria-current', 'page');
  });

  it('saves, restores, and deletes a personal queue view without sending its contents to the server', async () => {
    localStorage.clear();
    mockedUseWorkOs.mockReturnValue(dataState());
    render(<WorkOsShell spaceId="space-1" spaceName="Team" userId="member-1" locale="en-US" />);

    fireEvent.change(screen.getByRole('textbox', { name: 'Search Work' }), { target: { value: 'lease' } });
    fireEvent.change(screen.getByRole('combobox', { name: 'Filter state' }), { target: { value: 'failed' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save current view' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'View name' }), { target: { value: 'Release failures' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    const savedLabel = await screen.findByText('Release failures');
    const saved = savedLabel.closest('button');
    expect(saved).not.toBeNull();
    expect(saved!).toHaveTextContent('Failed');
    expect(localStorage.getItem('agenthub.work-os.views.v1:member-1:space-1')).toContain('Release failures');

    fireEvent.click(saved!);
    expect(mockedUseWorkOs).toHaveBeenLastCalledWith({
      spaceId: 'space-1', lens: 'my_work', query: 'lease', state: 'failed', freezeSelection: false,
    });
    fireEvent.click(screen.getByRole('button', { name: 'Delete Release failures' }));
    expect(screen.queryByText('Release failures')).not.toBeInTheDocument();
  });

  it('allows saving an unfiltered team queue as a personal view', async () => {
    localStorage.clear();
    mockedUseWorkOs.mockReturnValue(dataState());
    render(<WorkOsShell spaceId="space-1" spaceName="Team" userId="member-1" locale="en-US" />);

    fireEvent.click(screen.getByRole('button', { name: /Team queue/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Save current view' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'View name' }), { target: { value: 'All team work' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByText('All team work')).toBeInTheDocument();
    expect(localStorage.getItem('agenthub.work-os.views.v1:member-1:space-1')).toContain('team_queue');
  });

  it('clears queue filters before opening a Work from Project Center', async () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    vi.mocked(apiGet).mockResolvedValueOnce({ items: [{ project_id: 'project-1', name: 'AgentHub', description_markdown: '', version: 1, graph_version: 1, archived: false }] });
    vi.mocked(apiGet).mockResolvedValueOnce({ schema: 'work-graph.project-graph.v2', project: { project_id: 'project-1', name: 'AgentHub', description_markdown: '', version: 1, graph_version: 1, archived: false }, graph_version: 1, items: [{ ...workDetail().task, title: 'Release Work Graph' }], relations: [], next_cursor: null });
    render(<WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" />);
    fireEvent.click(screen.getByRole('button', { name: 'Projects' }));
    expect(await screen.findByRole('heading', { name: 'Projects' })).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: /Release Work Graph/ }));
    expect(mockedUseWorkOs).toHaveBeenLastCalledWith({ spaceId: 'space-1', lens: 'team_queue', projectId: 'project-1', freezeSelection: false });
  });

  it('exposes the complete execution and evidence snapshot in the overview', () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    const openSession = vi.fn();
    render(<WorkOsShell onOpenSession={openSession} spaceId="space-1" spaceName="Design partners" locale="en-US" />);

    expect(screen.getByRole('heading', { name: 'Execution and evidence transparency' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /Sessions and Runtimes/ })).toHaveTextContent('1');
    fireEvent.click(screen.getByRole('button', { name: 'Session · session-1' }));
    expect(openSession).toHaveBeenCalledWith('session-1');
    expect(screen.getByText('Job · job-1')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /Evidence and verification/ })).toHaveTextContent('1');
    expect(within(screen.getByRole('region', { name: 'Execution and evidence transparency' })).getByText('Graph verification')).toBeInTheDocument();
  });

  it('opens earlier attempts and evidence without swapping the current task actions', async () => {
    const detail = workDetail();
    detail.runs.push({ ...detail.runs[0], run_id: 'past', state: 'failed', revision: 1 });
    mockedUseWorkOs.mockReturnValue(dataState({ detail }));
    const past = workDetail();
    past.observed_run_id = 'past';
    past.executions[0].job_id = 'past-job';
    vi.mocked(apiGet).mockResolvedValueOnce(past).mockResolvedValueOnce({
      artifact_evidence_id: past.evidence[0].artifact_evidence_id, sha256: past.evidence[0].sha256,
      content_markdown: 'Previous evidence contents',
    });
    render(<WorkOsShell spaceId="space-1" spaceName="Team" locale="en-US" />);
    const picker = () => screen.getByRole('combobox', { name: /Run history/ });
    fireEvent.change(picker(), { target: { value: 'past' } });
    expect(await screen.findByText('Job · past-job')).toBeInTheDocument();
    expect(apiGet).toHaveBeenCalledWith('/api/work-graph/v2/tasks/work-1?run_id=past',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
    fireEvent.click(screen.getByText('View source'));
    expect(await screen.findByText('Previous evidence contents')).toBeInTheDocument();
    fireEvent.change(picker(), { target: { value: '' } });
    expect(screen.getByText('Job · job-1')).toBeInTheDocument();
    expect(screen.queryByText('Previous evidence contents')).not.toBeInTheDocument();
  });

  it('hides private Work content after access loss while preserving the exact pending plan save', async () => {
    const detail = workDetail();
    detail.task.current_run_id = null;
    detail.task.execution_state = 'not_started';
    detail.task.review_state = 'not_requested';
    detail.task.attention_state = 'none';
    detail.runs = []; detail.steps = []; detail.dependencies = []; detail.executions = [];
    detail.checkpoints = []; detail.handoffs = []; detail.evidence = []; detail.reviews = [];
    const state = dataState({ detail });
    mockedUseWorkOs.mockReturnValue(state);
    const post = vi.mocked(apiPost).mockReset();
    post.mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce({
      schema: 'work-graph.run.v2', run_id: 'saved-run', version: 3,
      topology_revision: 1, state: 'active', revision: 1,
      predecessor_run_id: null, step_id: null, dependency_id: null,
    });
    const onBusyChange = vi.fn();
    const props = {
      spaceId: 'space-1', spaceName: 'Team', locale: 'en-US' as const,
      workGraphWritable: true, orchestrationEnabled: true, orchestrationWritable: true,
      csrfToken: 'csrf', onBusyChange,
    };
    const { rerender } = render(<WorkOsShell {...props} />);
    const privateHeading = screen.getByRole('heading', { name: detail.task.title });
    fireEvent.click(screen.getByRole('button', { name: 'Create execution plan' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save plan' }));
    await within(dialog).findByRole('button', { name: 'Retry save' });
    const originalRequest = post.mock.calls[0];
    expect(originalRequest).toEqual([
      '/api/work-graph/v2/tasks/work-1/execution-plan',
      expect.objectContaining({ mutation_id: expect.any(String), expected_task_version: 4 }),
      'csrf', { headers: { 'X-AgentHub-Space': 'space-1' } },
    ]);
    expect(onBusyChange).toHaveBeenLastCalledWith(true);
    expect(mockedUseWorkOs).toHaveBeenLastCalledWith({ spaceId: 'space-1', lens: 'my_work', freezeSelection: true });

    mockedUseWorkOs.mockReturnValue({
      ...state, detail: null, retainedDetail: detail,
      detailError: new AgentHubApiError({ message: 'Access denied', status: 403, code: 'ACCESS_UNAVAILABLE' }),
    });
    rerender(<WorkOsShell {...props} />);

    expect(screen.getByRole('dialog')).toBe(dialog);
    expect(within(dialog).getByRole('heading', { name: 'Work access is unavailable' })).toBeVisible();
    expect(within(dialog).queryByLabelText('Title')).not.toBeInTheDocument();
    expect(within(dialog).queryByText(detail.task.title)).not.toBeInTheDocument();
    expect(privateHeading).toBeInTheDocument();
    expect(privateHeading).not.toBeVisible();
    expect(screen.queryByRole('heading', { name: detail.task.title })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Repair stale lease/ })).not.toBeInTheDocument();
    for (const node of screen.getAllByText(detail.task.brief_markdown)) expect(node).not.toBeVisible();
    expect(within(dialog).getByRole('button', { name: 'Close' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Agent Pool' })).toBeDisabled();
    expect(onBusyChange).toHaveBeenLastCalledWith(true);
    expect(post).toHaveBeenCalledOnce();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Recheck Work access' }));
    expect(state.retryDetail).toHaveBeenCalledOnce();
    expect(state.retryInbox).toHaveBeenCalledOnce();
    expect(post).toHaveBeenCalledOnce();
    mockedUseWorkOs.mockReturnValue({ ...state, retainedDetail: detail });
    rerender(<WorkOsShell {...props} />);
    expect(screen.getByRole('dialog')).toBe(dialog);
    expect(privateHeading).toBeVisible();
    expect(within(dialog).getByLabelText('Title')).toHaveValue(detail.task.title);
    expect(within(dialog).getByLabelText('Title')).toBeDisabled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Retry save' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(post).toHaveBeenCalledTimes(2);
    expect(post.mock.calls[1]).toEqual(originalRequest);
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(mockedUseWorkOs).toHaveBeenLastCalledWith({ spaceId: 'space-1', lens: 'my_work', freezeSelection: false });
  });

  it('shares Step selection and command impact between Canvas and Inspector', async () => {
    // Load the real graph module before timing the selection interaction.
    // Transforming its dependencies on a cold runner can outlast findByRole.
    await import('./WorkCanvas');
    const detail = workDetail();
    detail.steps.splice(1, 0, {
      step_id: 'step-implement', key: 'implement', kind: 'implement', title: 'Implement release',
      objective_markdown: 'Write the production code.', version: 1,
      sequence_hint: 15, execution_state: 'succeeded',
    });
    mockedUseWorkOs.mockReturnValue(dataState({ detail }));
    render(
      <WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" />,
    );

    fireEvent.click(screen.getByRole('tab', { name: 'Canvas' }));
    expect(document.querySelector('.work-os-shell')).toHaveClass('is-canvas-view');
    const command = screen.getByRole('textbox', { name: 'Command Work' });
    fireEvent.change(command, { target: { value: 'Reassign test to OpenCode' } });
    expect(screen.getByText('1 Step will be highlighted. No changes have been made.')).toBeInTheDocument();

    const outline = await screen.findByRole('navigation', { name: 'Work graph outline' }, { timeout: 5000 });
    const testStep = within(outline).getByRole('button', { name: /Run release verification/ });
    expect(testStep.closest('li')).toHaveClass('is-command-preview');
    fireEvent.click(testStep);

    expect(screen.getByRole('heading', { name: 'Run release verification' })).toBeInTheDocument();
    expect(screen.getByText('runtime-opencode · generation 2')).toBeInTheDocument();
    expect(screen.getByText('Verification is resumable.')).toBeInTheDocument();
  });

  it('shows criterion-bound Evidence without requiring the Session transcript', () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    render(
      <WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" />,
    );

    fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
    expect(screen.getByText('The canonical DAG is visible')).toBeInTheDocument();
    expect(screen.getByText('Verified')).toBeInTheDocument();
    expect(screen.getByText('Graph verification')).toBeInTheDocument();
    expect(screen.getByText('Focused tests pass')).toBeInTheDocument();
    expect(screen.getByText('Missing evidence')).toBeInTheDocument();
  });

  it('shows exact lease identity and requires an impact preview before reassignment', async () => {
    const reassign = vi.fn().mockResolvedValue(undefined);
    mockedUseWorkOs.mockReturnValue(dataState());
    mockedUseStepOrchestration.mockReturnValue(orchestrationState({
      activeLease: {
        schema: 'orchestration.work-step-lease.v1', lease_id: 'lease-1', run_id: 'run-1',
        step_id: 'step-plan', attempt_number: 1, profile_id: 'profile-current',
        worker_id: 'worker-a', runtime_id: 'runtime-codex', runtime_generation: 3,
        role: 'planner', lease_epoch: 7, acquired_step_version: 1,
        resulting_step_version: 2, handoff_id: null, state: 'active',
        terminal_reason: null, version: 1, issued_at: '2026-09-03T00:00:00Z',
        expires_at: '2026-09-03T00:05:00Z',
      },
      preview: {
        schema: 'orchestration.reassignment-preview.v1', source_lease_id: 'lease-1',
        source_lease_version: 1, step_id: 'step-plan', step_version: 2,
        next_attempt_number: 2, role: 'planner', required_capabilities: ['plan'],
        selected_profile_id: 'profile-claude', can_reassign: true,
        impact: { cancel_source_job: true, preserve_work_step_identity: true, create_attempt_number: 2, requires_exact_handoff_ack: true },
        candidates: [
          {
            profile_id: 'profile-current', display_name: 'Codex Planner', provider: 'codex',
            eligible: false, score: 150, worker_id: 'worker-a', runtime_id: 'runtime-codex',
            runtime_generation: 3, session_id: 'session-1', authorization_scope: 'space',
            handoff_id: null, handoff_sha256: null, reason_codes: ['handoff_not_acknowledged'],
          },
          {
            profile_id: 'profile-claude', display_name: 'Claude Planner', provider: 'claude',
            eligible: true, score: 200, worker_id: 'worker-b', runtime_id: 'runtime-claude',
            runtime_generation: 4, session_id: 'session-2', authorization_scope: 'space',
            handoff_id: 'handoff-2', handoff_sha256: 'f'.repeat(64), reason_codes: [],
          },
        ],
      },
      reassign,
    }));
    render(<WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" csrfToken="csrf-1" orchestrationEnabled orchestrationWritable />);

    expect(screen.getByText('Epoch 7')).toBeInTheDocument();
    expect(screen.getAllByText('Codex Planner')).toHaveLength(2);
    expect(screen.getByText('Target Agent has not acknowledged the Handoff')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Confirm reassignment' })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    expect(screen.getByRole('dialog')).toHaveTextContent('Reassign to Claude Planner');
    expect(screen.getByRole('dialog')).toHaveTextContent('Cancel current Attempt 1');
    expect(screen.getByRole('dialog')).toHaveTextContent('Preserve Work and Step identity with full history');
    fireEvent.click(screen.getByRole('button', { name: 'Confirm reassignment' }));
    await waitFor(() => expect(reassign).toHaveBeenCalledWith(expect.objectContaining({ profile_id: 'profile-claude' })));
  });

  it('hides assignment controls when orchestration is unavailable', () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    render(
      <WorkOsShell
        spaceId="space-1"
        spaceName="Design partners"
        locale="en-US"
        orchestrationEnabled={false}
      />,
    );

    expect(screen.queryByRole('heading', { name: 'Assignment' })).not.toBeInTheDocument();
    expect(mockedUseStepOrchestration).toHaveBeenCalledWith(expect.objectContaining({ stepId: null }));
  });

  it('shows assignment reasoning without mutation controls on a read-only server', () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    mockedUseStepOrchestration.mockReturnValue(orchestrationState({
      activeLease: {
        schema: 'orchestration.work-step-lease.v1', lease_id: 'lease-readonly', run_id: 'run-1',
        step_id: 'step-plan', attempt_number: 1, profile_id: 'profile-current',
        worker_id: 'worker-a', runtime_id: 'runtime-codex', runtime_generation: 3,
        role: 'planner', lease_epoch: 7, acquired_step_version: 1,
        resulting_step_version: 2, handoff_id: null, state: 'active',
        terminal_reason: null, version: 1, issued_at: '2026-09-03T00:00:00Z',
        expires_at: '2026-09-03T00:05:00Z',
      },
      preview: {
        schema: 'orchestration.reassignment-preview.v1', source_lease_id: 'lease-readonly',
        source_lease_version: 1, step_id: 'step-plan', step_version: 2,
        next_attempt_number: 2, role: 'planner', required_capabilities: ['plan'],
        selected_profile_id: 'profile-claude', can_reassign: true,
        impact: { cancel_source_job: true, preserve_work_step_identity: true, create_attempt_number: 2, requires_exact_handoff_ack: true },
        candidates: [{
          profile_id: 'profile-claude', display_name: 'Claude Planner', provider: 'claude',
          eligible: true, score: 200, worker_id: 'worker-b', runtime_id: 'runtime-claude',
          runtime_generation: 4, session_id: 'session-2', authorization_scope: 'space',
          handoff_id: 'handoff-2', handoff_sha256: 'f'.repeat(64), reason_codes: [],
        }],
      },
    }));
    render(
      <WorkOsShell
        spaceId="space-1"
        spaceName="Design partners"
        locale="en-US"
        orchestrationEnabled
        orchestrationWritable={false}
      />,
    );

    expect(screen.getByRole('heading', { name: 'Assignment' })).toBeInTheDocument();
    expect(screen.getByText('Claude Planner')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Read only' })).toBeDisabled();
    expect(screen.getByText(/orchestration as read-only/)).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('starts a Run from its canonical not-started state', async () => {
    const start = vi.fn().mockResolvedValue(undefined);
    mockedUseWorkOs.mockReturnValue(dataState());
    mockedUseRunOrchestration.mockReturnValue(runOrchestrationState({ readiness: readyRun, start }));

    render(<WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" orchestrationEnabled orchestrationWritable />);

    fireEvent.click(screen.getByRole('button', { name: 'Start Run' }));
    await waitFor(() => expect(start).toHaveBeenCalledTimes(1));
    expect(screen.getByText('Not started', { selector: 'strong' })).toBeInTheDocument();
  });

  it('dispatches ready Steps and shares readiness with Canvas and Inspector', async () => {
    const dispatch = vi.fn().mockResolvedValue(undefined);
    mockedUseWorkOs.mockReturnValue(dataState());
    mockedUseRunOrchestration.mockReturnValue(runOrchestrationState({
      control: runningControl,
      readiness: readyRun,
      dispatch,
    }));

    render(<WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" orchestrationEnabled orchestrationWritable />);

    fireEvent.click(screen.getByRole('button', { name: 'Dispatch 1 ready' }));
    await waitFor(() => expect(dispatch).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('tab', { name: 'Canvas' }));
    const outline = await screen.findByRole('navigation', { name: 'Work graph outline' }, { timeout: 5000 });
    expect(within(outline).getByRole('button', { name: /Run release verification · Ready/ }).closest('li')).toHaveClass('is-ready');
    fireEvent.click(within(outline).getByRole('button', { name: /Run release verification · Ready/ }));
    expect(screen.getAllByText('Ready').length).toBeGreaterThan(0);
  });

  it('shows budget consumption and previews a safe human-approved increase', async () => {
    const updateBudget = vi.fn().mockResolvedValue(undefined);
    mockedUseWorkOs.mockReturnValue(dataState());
    mockedUseRunOrchestration.mockReturnValue(runOrchestrationState({
      control: { ...runningControl, max_attempts: 1, max_cost_units: 10 },
      readiness: readyRun,
      lastDispatch: {
        schema: 'orchestration.run-dispatch.v1', run_id: 'run-1', run_version: 3,
        control_version: 1, state: 'blocked', ready_step_count: 1,
        evaluated_step_count: 1, dispatched_count: 0,
        decisions: [{
          step_id: 'step-test', step_version: 3, role: 'verifier', state: 'unassigned',
          selected_profile_id: null, selected_worker_id: null, selected_runtime_id: null,
          selected_runtime_generation: null, lease_id: null, reason_codes: ['budget_exhausted'],
        }],
      },
      updateBudget,
    }));
    render(<WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" orchestrationEnabled orchestrationWritable />);

    expect(screen.getByText('1/1')).toBeInTheDocument();
    expect(screen.getByText('10/10')).toBeInTheDocument();
    expect(screen.getByText(/Run budget is exhausted/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Adjust Run budget' }));
    expect(screen.getByRole('dialog')).toHaveTextContent('apply only after confirmation');
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Attempt limit' }), { target: { value: '2' } });
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Cost unit limit' }), { target: { value: '20' } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm new budget' }));
    await waitFor(() => expect(updateBudget).toHaveBeenCalledWith(2, 20));
  });

  it('resumes a paused Run and confirms cancellation before applying it', async () => {
    const resume = vi.fn().mockResolvedValue(undefined);
    const cancel = vi.fn().mockResolvedValue(undefined);
    mockedUseWorkOs.mockReturnValue(dataState());
    mockedUseRunOrchestration.mockReturnValue(runOrchestrationState({
      control: { ...runningControl, state: 'paused', version: 2, paused_at: '2026-09-03T10:05:00Z' },
      readiness: readyRun,
      resume,
      cancel,
    }));

    render(<WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" orchestrationEnabled orchestrationWritable />);

    fireEvent.click(screen.getByRole('button', { name: 'Resume' }));
    await waitFor(() => expect(resume).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(cancel).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toHaveTextContent('Cancel this Run?');
    fireEvent.click(screen.getByRole('button', { name: 'Confirm cancel Run' }));
    await waitFor(() => expect(cancel).toHaveBeenCalledTimes(1));
  });

  it('shows Run readiness without mutation actions when orchestration is read-only', () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    mockedUseRunOrchestration.mockReturnValue(runOrchestrationState({ control: runningControl, readiness: readyRun }));

    render(<WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" orchestrationEnabled orchestrationWritable={false} />);

    expect(screen.getByText('Read-only orchestration')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Dispatch/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Pause' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument();
  });

  it('uses a mobile Work list before opening detail and provides an explicit back action', () => {
    mockedUseWorkOs.mockReturnValue(dataState());
    render(
      <WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" compact />,
    );

    expect(document.querySelector('.work-os-shell')).toHaveClass('is-mobile-list');
    fireEvent.click(screen.getByRole('button', { name: /Release Work Graph/ }));
    expect(document.querySelector('.work-os-shell')).not.toHaveClass('is-mobile-list');
    fireEvent.click(screen.getByRole('button', { name: 'Back to Work list' }));
    expect(document.querySelector('.work-os-shell')).toHaveClass('is-mobile-list');
  });

  it('uses final loading, empty, and recoverable error states', () => {
    const retryInbox = vi.fn();
    mockedUseWorkOs.mockReturnValue(dataState({
      inbox: null, inboxError: new Error('offline'), retryInbox,
      selectedTaskHeadId: null, detail: null,
    }));
    const { rerender } = render(
      <WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" />,
    );

    expect(screen.getByRole('alert')).toHaveTextContent('Work could not be loaded. Your current selection is unchanged.');
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(retryInbox).toHaveBeenCalledTimes(1);

    mockedUseWorkOs.mockReturnValue(dataState({
      inbox: { ...inbox(), items: [] }, selectedTaskHeadId: null, detail: null,
    }));
    rerender(<WorkOsShell spaceId="space-1" spaceName="Design partners" locale="en-US" />);
    expect(screen.getByText('Nothing needs you in this view.')).toBeInTheDocument();
  });
});
