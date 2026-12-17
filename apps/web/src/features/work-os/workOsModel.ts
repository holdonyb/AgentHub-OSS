import type {
  WorkArtifactEvidenceV2,
  WorkExecutionLinkSummaryV2,
  WorkStepV2,
  WorkTaskDetailV2,
  WorkTaskHeadV2,
} from '@agenthub/protocol';

import { pickLocale, type LocaleCode } from '../../i18n';

export type CriterionEvidenceState = 'missing' | 'unverified' | 'hash_verified' | 'verified' | 'rejected';

export interface CriterionEvidenceView {
  key: string;
  label: string;
  state: CriterionEvidenceState;
  automatic?: string;
  evidence: WorkArtifactEvidenceV2[];
}

export interface WorkCanvasNodeView {
  step: WorkStepV2;
  depth: number;
  lane: number;
  x: number;
  y: number;
  checkpointCount: number;
  evidenceCount: number;
  handoffCount: number;
  attemptCount: number;
  latestAttempt: WorkExecutionLinkSummaryV2 | null;
}

export interface WorkCanvasEdgeView {
  id: string;
  source: string;
  target: string;
}

export interface WorkCanvasGraph {
  nodes: WorkCanvasNodeView[];
  edges: WorkCanvasEdgeView[];
  invalid: boolean;
}

function compareSteps(left: WorkStepV2, right: WorkStepV2) {
  return left.sequence_hint - right.sequence_hint || left.step_id.localeCompare(right.step_id);
}

export function orderSteps(steps: WorkStepV2[]): WorkStepV2[] {
  return [...steps].sort(compareSteps);
}

function criterionText(criterion: Record<string, unknown>, index: number) {
  const key = typeof criterion.key === 'string' && criterion.key.trim()
    ? criterion.key.trim()
    : `criterion-${index + 1}`;
  for (const field of ['text', 'title', 'description']) {
    const value = criterion[field];
    if (typeof value === 'string' && value.trim()) return { key, label: value.trim() };
  }
  return { key, label: key };
}

function criterionState(key: string, evidence: WorkArtifactEvidenceV2[]): CriterionEvidenceState {
  if (evidence.length === 0) return 'missing';
  if (
    evidence.some((item) =>
      item.criterion_verifications.some(
        (verification) => verification.criterion_key === key && verification.decision === 'rejected',
      ))
  ) return 'rejected';
  if (
    evidence.some((item) =>
      item.criterion_verifications.some(
        (verification) => verification.criterion_key === key && verification.decision === 'criterion_verified',
      ))
  ) return 'verified';
  if (evidence.every((item) => item.verification_state === 'hash_verified')) return 'hash_verified';
  return 'unverified';
}

export function buildCriterionEvidence(detail: WorkTaskDetailV2): CriterionEvidenceView[] {
  return detail.task.acceptance_criteria.map((criterion, index) => {
    const normalized = criterionText(criterion, index);
    const evidence = detail.evidence.filter((item) => item.criterion_keys.includes(normalized.key));
    return {
      ...normalized,
      evidence,
      ...(criterion.verification_contract === 'automated_command' ? { automatic: String(criterion.check) } : {}),
      state: criterionState(normalized.key,
        criterion.verification_contract === 'automated_command'
          ? evidence.filter((e) => e.content_kind === 'verification'
            && e.criterion_verifications.some((v) => v.criterion_key === normalized.key && v.verifier_actor_class === 'server')).slice(-1)
          : evidence),
    };
  });
}

export function buildCanvasGraph(detail: WorkTaskDetailV2): WorkCanvasGraph {
  const ordered = orderSteps(detail.steps);
  const byId = new Map(ordered.map((step) => [step.step_id, step]));
  const indegree = new Map(ordered.map((step) => [step.step_id, 0]));
  const outgoing = new Map(ordered.map((step) => [step.step_id, [] as string[]]));
  let invalid = false;

  for (const dependency of detail.dependencies) {
    if (!byId.has(dependency.prerequisite_step_id) || !byId.has(dependency.dependent_step_id)) {
      invalid = true;
      continue;
    }
    outgoing.get(dependency.prerequisite_step_id)?.push(dependency.dependent_step_id);
    indegree.set(dependency.dependent_step_id, (indegree.get(dependency.dependent_step_id) ?? 0) + 1);
  }
  for (const values of outgoing.values()) {
    values.sort((left, right) => compareSteps(byId.get(left)!, byId.get(right)!));
  }

  const queue = ordered.filter((step) => indegree.get(step.step_id) === 0);
  const depth = new Map(ordered.map((step) => [step.step_id, 0]));
  const visited = new Set<string>();
  while (queue.length > 0) {
    queue.sort(compareSteps);
    const step = queue.shift()!;
    visited.add(step.step_id);
    for (const dependentId of outgoing.get(step.step_id) ?? []) {
      depth.set(dependentId, Math.max(depth.get(dependentId) ?? 0, (depth.get(step.step_id) ?? 0) + 1));
      const nextIndegree = (indegree.get(dependentId) ?? 0) - 1;
      indegree.set(dependentId, nextIndegree);
      if (nextIndegree === 0) queue.push(byId.get(dependentId)!);
    }
  }
  if (visited.size !== ordered.length) invalid = true;

  const layered = invalid
    ? ordered.map((step, index) => ({ step, depth: index }))
    : ordered
      .map((step) => ({ step, depth: depth.get(step.step_id) ?? 0 }))
      .sort((left, right) => left.depth - right.depth || compareSteps(left.step, right.step));
  const laneByDepth = new Map<number, number>();
  const nodes = layered.map(({ step, depth: nodeDepth }) => {
    const lane = laneByDepth.get(nodeDepth) ?? 0;
    laneByDepth.set(nodeDepth, lane + 1);
    const attempts = detail.executions
      .filter((item) => item.step_id === step.step_id)
      .sort((left, right) => left.attempt_number - right.attempt_number);
    return {
      step,
      depth: nodeDepth,
      lane,
      x: nodeDepth * 300,
      y: lane * 156,
      checkpointCount: detail.checkpoints.filter((item) => item.step_id === step.step_id).length,
      evidenceCount: detail.evidence.filter((item) => item.step_id === step.step_id).length,
      handoffCount: detail.handoffs.filter((item) => item.step_id === step.step_id).length,
      attemptCount: attempts.length,
      latestAttempt: attempts.at(-1) ?? null,
    };
  });
  const edges = detail.dependencies
    .filter(
      (dependency) => byId.has(dependency.prerequisite_step_id) && byId.has(dependency.dependent_step_id),
    )
    .map((dependency) => ({
      id: dependency.step_dependency_id,
      source: dependency.prerequisite_step_id,
      target: dependency.dependent_step_id,
    }));
  return { nodes, edges, invalid };
}

export function attentionLabel(item: WorkTaskHeadV2, locale: LocaleCode): string {
  if (item.attention_state === 'blocked') return pickLocale(locale, '已阻塞', 'Blocked', '已阻塞');
  if (item.attention_state === 'approval_required') return pickLocale(locale, '待批准', 'Approval needed', '待批准');
  if (item.review_state === 'changes_requested') return pickLocale(locale, '待修改', 'Changes requested', '待修改');
  if (item.review_state === 'rejected') return pickLocale(locale, '已拒绝', 'Rejected', '已拒絕');
  if (item.attention_state === 'review_required') return pickLocale(locale, '待验收', 'Ready for review', '待驗收');
  if (item.review_state === 'accepted') return pickLocale(locale, '已验收', 'Accepted', '已驗收');
  if (item.execution_state === 'running') return pickLocale(locale, '执行中', 'In progress', '執行中');
  if (item.execution_state === 'queued') return pickLocale(locale, '排队中', 'Queued', '排隊中');
  if (item.execution_state === 'failed') return pickLocale(locale, '失败', 'Failed', '失敗');
  if (item.execution_state === 'succeeded') return pickLocale(locale, '执行完成', 'Execution complete', '執行完成');
  return pickLocale(locale, '未开始', 'Not started', '未開始');
}

export function shortHash(value: string): string {
  return value.length > 12 ? value.slice(0, 12) : value;
}

export function workLabel(value: string | null | undefined, locale: LocaleCode): string {
  if (!value) return '';
  const labels: Record<string, [string, string, string]> = {
    plan: ['计划', 'plan', '計劃'], implement: ['实现', 'implement', '實作'], test: ['验证', 'test', '驗證'],
    research: ['调研', 'research', '調研'], review: ['审查', 'review', '審查'], release: ['发布', 'release', '發布'],
    custom: ['自定义', 'custom', '自訂'], planner: ['规划人', 'Planner', '規劃人'], implementer: ['执行人', 'Implementer', '執行人'],
    reviewer: ['审查人', 'Reviewer', '審查人'], verifier: ['验证人', 'Verifier', '驗證人'],
    succeeded: ['已完成', 'succeeded', '已完成'], running: ['运行中', 'running', '執行中'], failed: ['失败', 'failed', '失敗'],
    cancelled: ['已取消', 'cancelled', '已取消'], queued: ['排队中', 'queued', '排隊中'], blocked: ['受阻', 'blocked', '受阻'],
    not_started: ['尚未开始', 'not started', '尚未開始'], released: ['已释放', 'released', '已釋放'],
    active: ['有效', 'active', '有效'], expired: ['已过期', 'expired', '已過期'], revoked: ['已撤销', 'revoked', '已撤銷'],
    read_workspace: ['只读', 'Read only', '唯讀'], write_workspace: ['允许修改', 'Can edit', '允許修改'],
    scheduler_assignment: ['自动调度', 'Scheduled', '自動調度'], operator_assignment: ['成员指派', 'Assigned', '成員指派'],
    continuous_dispatch: ['连续调度', 'Continuous', '連續調度'], continuous_retry: ['自动重试', 'Retry', '自動重試'],
    accept: ['验收通过', 'Accepted', '驗收通過'], accepted: ['已接手', 'Accepted', '已接手'],
    rejected: ['未接手', 'Declined', '未接手'], reject: ['已拒绝', 'Rejected', '已拒絕'],
    propose_completion: ['提交验收', 'Submitted', '提交驗收'], request_changes: ['要求修改', 'Changes requested', '要求修改'],
    git_diff: ['差异格式', 'Diff formatting', '差異格式'], sensitive_paths: ['敏感路径', 'Sensitive paths', '敏感路徑'],
    python_syntax: ['Python 语法', 'Python syntax', 'Python 語法'], verification: ['验证', 'Verification', '驗證'],
    report: ['报告', 'Report', '報告'], git_commit: ['提交', 'Commit', '提交'],
    job_succeeded: ['执行完成', 'Job succeeded', '執行完成'], job_failed: ['执行失败', 'Job failed', '執行失敗'],
  };
  const entry = labels[value];
  return entry ? pickLocale(locale, ...entry) : value.replaceAll('_', ' ');
}
