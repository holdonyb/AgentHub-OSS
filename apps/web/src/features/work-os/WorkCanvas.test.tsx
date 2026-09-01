import { fireEvent, render, screen, within } from '@testing-library/react';
import type { WorkTaskDetailV2 } from '@agenthub/protocol';
import { describe, expect, it, vi } from 'vitest';

import { WorkCanvas } from './WorkCanvas';

function detailFixture(): WorkTaskDetailV2 {
  return {
    schema: 'work-graph.task-detail.v2',
    task: {
      task_head_id: 'work-1',
      task_id: 'task-1',
      project_id: 'project-1',
      version: 1,
      projection_revision: 1,
      lifecycle_state: 'active',
      execution_state: 'blocked',
      review_state: 'not_requested',
      attention_state: 'blocked',
      current_run_id: 'run-1',
      title: 'Ship Work Canvas',
      brief_markdown: 'Make orchestration visible.',
      acceptance_criteria: [],
      criterion_digest: 'a'.repeat(64),
    },
    runs: [],
    steps: [
      {
        step_id: 'step-plan', key: 'plan', kind: 'plan', title: 'Freeze plan',
        objective_markdown: 'Freeze the execution contract.', version: 1,
        sequence_hint: 10, execution_state: 'succeeded',
      },
      {
        step_id: 'step-build', key: 'build', kind: 'implement', title: 'Build canvas',
        objective_markdown: 'Render the canonical Work Graph.', version: 3,
        sequence_hint: 20, execution_state: 'blocked',
      },
    ],
    dependencies: [
      {
        step_dependency_id: 'dependency-1',
        prerequisite_step_id: 'step-plan',
        dependent_step_id: 'step-build',
      },
    ],
    executions: [
      {
        execution_link_id: 'execution-1', step_id: 'step-build', attempt_number: 1,
        execution_id: 'task-execution-1', job_id: 'job-1', session_id: 'session-1',
        runtime_id: 'runtime-codex', runtime_generation: 1,
        linked_at: '2026-09-01T01:00:00Z', link_reason: 'scheduler_assignment',
      },
      {
        execution_link_id: 'execution-2', step_id: 'step-build', attempt_number: 2,
        execution_id: 'task-execution-2', job_id: 'job-2', session_id: 'session-2',
        runtime_id: 'runtime-opencode', runtime_generation: 2,
        linked_at: '2026-09-01T02:00:00Z', link_reason: 'manual_reassignment',
      },
    ],
    checkpoints: [
      {
        checkpoint_id: 'checkpoint-1', step_id: 'step-build', predecessor_checkpoint_id: null,
        summary_markdown: 'Ready to resume.', envelope_sha256: 'b'.repeat(64),
        created_at: '2026-09-01T02:30:00Z',
      },
    ],
    handoffs: [
      {
        handoff_id: 'handoff-1', step_id: 'step-build', requested_role: 'verifier',
        envelope_sha256: 'c'.repeat(64), receipt_decision: null,
      },
    ],
    evidence: [
      {
        artifact_evidence_id: 'evidence-1', artifact_id: 'artifact-1', step_id: 'step-build',
        title: 'Focused test report', content_kind: 'report', mime_type: 'text/markdown',
        byte_size: 80, sha256: 'd'.repeat(64), criterion_keys: [],
        criterion_verifications: [], verification_state: 'hash_verified',
      },
    ],
    reviews: [],
  };
}

describe('WorkCanvas', () => {
  it('renders the zoomable desktop graph and keeps a keyboard-operable Step outline', () => {
    const onSelectStep = vi.fn();
    const { container } = render(
      <WorkCanvas
        detail={detailFixture()}
        locale="en-US"
        selectedStepId="step-plan"
        previewStepIds={['step-build']}
        onSelectStep={onSelectStep}
      />,
    );

    expect(container.querySelector('.react-flow')).toBeInTheDocument();
    const outline = screen.getByRole('navigation', { name: 'Work graph outline' });
    const plan = within(outline).getByRole('button', { name: /Freeze plan/ });
    const build = within(outline).getByRole('button', { name: /Build canvas/ });
    expect(plan).toHaveAttribute('aria-current', 'step');
    expect(build.closest('li')).toHaveClass('is-command-preview');

    fireEvent.click(build);
    expect(onSelectStep).toHaveBeenCalledWith('step-build');
  });

  it('uses a vertical, dependency-aware Step chain on compact screens', () => {
    const { container } = render(
      <WorkCanvas
        detail={detailFixture()}
        locale="en-US"
        selectedStepId="step-build"
        onSelectStep={() => undefined}
        compact
      />,
    );

    expect(container.querySelector('.react-flow')).not.toBeInTheDocument();
    const chain = screen.getByRole('list', { name: 'Step chain' });
    expect(within(chain).getAllByRole('listitem')).toHaveLength(2);
    expect(within(chain).getByText('Attempt 2')).toBeInTheDocument();
    expect(within(chain).getByText('runtime-opencode · generation 2')).toBeInTheDocument();
    expect(within(chain).getByText('Handoff to verifier')).toBeInTheDocument();
    expect(within(chain).getByText('1 evidence')).toBeInTheDocument();
  });

  it('announces an invalid dependency graph while retaining the ordered fallback', () => {
    const detail = detailFixture();
    detail.dependencies.push({
      step_dependency_id: 'dependency-cycle',
      prerequisite_step_id: 'step-build',
      dependent_step_id: 'step-plan',
    });

    render(
      <WorkCanvas
        detail={detail}
        locale="en-US"
        selectedStepId={null}
        onSelectStep={() => undefined}
        compact
      />,
    );

    expect(screen.getByRole('alert')).toHaveTextContent(
      'The dependency graph needs repair. Steps remain available in plan order.',
    );
    expect(screen.getByRole('list', { name: 'Step chain' })).toBeInTheDocument();
  });
});
