import { fireEvent, render, screen, within } from '@testing-library/react';
import type { WorkInboxV2, WorkTaskDetailV2 } from '@agenthub/protocol';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { useWorkOs, type WorkOsDataState } from './useWorkOs';
import { WorkOsShell } from './WorkOsShell';

vi.mock('./useWorkOs', () => ({ useWorkOs: vi.fn() }));

const mockedUseWorkOs = vi.mocked(useWorkOs);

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

describe('WorkOsShell', () => {
  beforeEach(() => mockedUseWorkOs.mockReset());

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
    expect(screen.getByRole('button', { name: 'Projects' })).toBeDisabled();
    expect(screen.getByRole('heading', { name: 'Release Work Graph' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Freeze release plan' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Needs attention/ }));
    expect(mockedUseWorkOs).toHaveBeenLastCalledWith({ spaceId: 'space-1', lens: 'needs_attention' });

    fireEvent.click(screen.getByRole('button', { name: 'Sessions' }));
    expect(onOpenSessions).toHaveBeenCalledTimes(1);
  });

  it('shares Step selection and command impact between Canvas and Inspector', () => {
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

    const outline = screen.getByRole('navigation', { name: 'Work graph outline' });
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
