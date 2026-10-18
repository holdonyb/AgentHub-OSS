import type { WorkTaskDetailV2 } from '@agenthub/protocol';
import { describe, expect, it } from 'vitest';

import {
  attentionLabel,
  buildCanvasGraph,
  buildCriterionEvidence,
  orderSteps,
  shortHash,
} from './workOsModel';

function detailFixture(): WorkTaskDetailV2 {
  return {
    schema: 'work-graph.task-detail.v2',
    task: {
      task_head_id: 'wth-1',
      task_id: 'tsk-1',
      project_id: 'wpr-1',
      version: 3,
      projection_revision: 4,
      lifecycle_state: 'active',
      execution_state: 'blocked',
      review_state: 'pending',
      attention_state: 'blocked',
      current_run_id: 'run-1',
      title: 'Ship Work Canvas',
      brief_markdown: 'Make orchestration visible.',
      acceptance_criteria: [
        { key: 'criterion-1', text: 'Canvas shows the canonical DAG' },
        { key: 'criterion-2', title: 'Keyboard navigation works' },
        { description: 'Mobile shows a vertical Step chain' },
      ],
      criterion_digest: 'c'.repeat(64),
    },
    runs: [
      {
        run_id: 'run-1',
        revision: 1,
        version: 2,
        topology_revision: 3,
        state: 'active',
        predecessor_run_id: null,
        criterion_snapshot_digest: 'd'.repeat(64),
      },
    ],
    steps: [
      {
        step_id: 'step-test',
        key: 'test',
        kind: 'test',
        title: 'Verify',
        objective_markdown: 'Run focused tests.',
        version: 1,
        sequence_hint: 30,
        execution_state: 'not_started',
      },
      {
        step_id: 'step-plan',
        key: 'plan',
        kind: 'plan',
        title: 'Plan',
        objective_markdown: 'Freeze the plan.',
        version: 2,
        sequence_hint: 10,
        execution_state: 'succeeded',
      },
      {
        step_id: 'step-implement',
        key: 'implement',
        kind: 'implement',
        title: 'Implement',
        objective_markdown: 'Build the feature.',
        version: 4,
        sequence_hint: 20,
        execution_state: 'blocked',
      },
    ],
    dependencies: [
      {
        step_dependency_id: 'dep-plan-implement',
        prerequisite_step_id: 'step-plan',
        dependent_step_id: 'step-implement',
      },
      {
        step_dependency_id: 'dep-plan-test',
        prerequisite_step_id: 'step-plan',
        dependent_step_id: 'step-test',
      },
    ],
    executions: [
      {
        execution_link_id: 'execution-1',
        step_id: 'step-implement',
        attempt_number: 1,
        execution_id: 'task-execution-1',
        job_id: 'job-1',
        session_id: 'session-1',
        runtime_id: 'runtime-codex',
        runtime_generation: 2,
        linked_at: '2026-09-01T02:00:00Z',
        link_reason: 'scheduler_assignment',
      },
      {
        execution_link_id: 'execution-2',
        step_id: 'step-implement',
        attempt_number: 2,
        execution_id: 'task-execution-2',
        job_id: 'job-2',
        session_id: 'session-2',
        runtime_id: 'runtime-opencode',
        runtime_generation: 1,
        linked_at: '2026-09-01T03:00:00Z',
        link_reason: 'manual_reassignment',
      },
    ],
    checkpoints: [
      {
        checkpoint_id: 'checkpoint-1',
        step_id: 'step-implement',
        predecessor_checkpoint_id: null,
        summary_markdown: 'Implementation state captured.',
        envelope_sha256: 'e'.repeat(64),
        created_at: '2026-09-01T03:00:00Z',
      },
    ],
    handoffs: [
      {
        handoff_id: 'handoff-1',
        step_id: 'step-implement',
        requested_role: 'verifier',
        envelope_sha256: 'f'.repeat(64),
        receipt_decision: null,
      },
    ],
    evidence: [
      {
        artifact_evidence_id: 'evidence-1',
        artifact_id: 'artifact-1',
        step_id: 'step-implement',
        title: 'DAG verification report',
        content_kind: 'report',
        mime_type: 'text/markdown',
        byte_size: 120,
        sha256: 'a'.repeat(64),
        criterion_keys: ['criterion-1'],
        criterion_verifications: [
          { criterion_key: 'criterion-1', decision: 'criterion_verified', sequence: 1 },
        ],
        verification_state: 'criterion_verified',
      },
    ],
    reviews: [],
  };
}

describe('Work OS view model', () => {
  it('orders steps deterministically and layers a branched DAG', () => {
    const detail = detailFixture();

    expect(orderSteps(detail.steps).map((step) => step.key)).toEqual(['plan', 'implement', 'test']);
    const graph = buildCanvasGraph(detail);
    expect(graph.invalid).toBe(false);
    expect(graph.nodes.map((node) => [node.step.key, node.depth])).toEqual([
      ['plan', 0],
      ['implement', 1],
      ['test', 1],
    ]);
    expect(graph.nodes.find((node) => node.step.key === 'implement')).toMatchObject({
      attemptCount: 2,
      latestAttempt: expect.objectContaining({ attempt_number: 2, runtime_id: 'runtime-opencode' }),
      checkpointCount: 1,
      evidenceCount: 1,
      handoffCount: 1,
    });
    expect(graph.edges.map((edge) => edge.id)).toEqual(['dep-plan-implement', 'dep-plan-test']);
  });

  it('keeps an ordered text fallback when the dependency graph is cyclic', () => {
    const detail = detailFixture();
    detail.dependencies.push({
      step_dependency_id: 'dep-cycle',
      prerequisite_step_id: 'step-implement',
      dependent_step_id: 'step-plan',
    });

    const graph = buildCanvasGraph(detail);

    expect(graph.invalid).toBe(true);
    expect(graph.nodes.map((node) => node.step.key)).toEqual(['plan', 'implement', 'test']);
  });

  it('groups evidence by acceptance criterion without discarding unknown criterion shapes', () => {
    const criteria = buildCriterionEvidence(detailFixture());

    expect(criteria).toHaveLength(3);
    expect(criteria[0]).toMatchObject({ key: 'criterion-1', label: 'Canvas shows the canonical DAG', state: 'verified' });
    expect(criteria[0].evidence[0]).toMatchObject({ title: 'DAG verification report' });
    expect(criteria[1]).toMatchObject({ key: 'criterion-2', label: 'Keyboard navigation works', state: 'missing' });
    expect(criteria[2]).toMatchObject({ key: 'criterion-3', label: 'Mobile shows a vertical Step chain', state: 'missing' });
  });

  it('uses distinct human attention language and abbreviated hashes', () => {
    const task = detailFixture().task;

    expect(attentionLabel(task, 'zh-CN')).toBe('已阻塞');
    expect(attentionLabel({ ...task, attention_state: 'review_required' }, 'en-US')).toBe('Ready for review');
    expect(attentionLabel({ ...task, attention_state: 'review_required', review_state: 'changes_requested' }, 'zh-CN')).toBe('待修改');
    expect(attentionLabel({ ...task, attention_state: 'review_required', review_state: 'changes_requested' }, 'en-US')).toBe('Changes requested');
    expect(attentionLabel({ ...task, attention_state: 'none', review_state: 'rejected' }, 'zh-TW')).toBe('已拒絕');
    expect(shortHash('a'.repeat(64))).toBe('aaaaaaaaaaaa');
    expect(shortHash('short')).toBe('short');
  });

  it('does not apply one criterion rejection to another criterion sharing an artifact', () => {
    const detail = detailFixture();
    detail.evidence[0].criterion_keys.push('criterion-2');
    detail.evidence[0].criterion_verifications.push({ criterion_key: 'criterion-2', decision: 'rejected', sequence: 1 });
    detail.evidence[0].verification_state = 'rejected';
    expect(buildCriterionEvidence(detail).map((item) => item.state)).toEqual(['verified', 'rejected', 'missing']);
  });
});
