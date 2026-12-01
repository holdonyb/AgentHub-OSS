import { useMemo } from 'react';
import type { WorkTaskDetailV2 } from '@agenthub/protocol';
import {
  Background,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from '@xyflow/react';
import { Bot, FileCheck2, GitPullRequestArrow, Milestone, RotateCcw } from 'lucide-react';

import { pickLocale, type LocaleCode } from '../../i18n';
import { buildCanvasGraph, type WorkCanvasNodeView } from './workOsModel';

import '@xyflow/react/dist/style.css';
import './work-canvas.css';

interface WorkCanvasProps {
  detail: WorkTaskDetailV2;
  locale: LocaleCode;
  selectedStepId: string | null;
  previewStepIds?: string[];
  readyStepIds?: string[];
  onSelectStep: (stepId: string) => void;
  compact?: boolean;
}

interface StepNodeData extends Record<string, unknown> {
  view: WorkCanvasNodeView;
  locale: LocaleCode;
  dimmed: boolean;
  previewed: boolean;
  ready: boolean;
  onSelect: (stepId: string) => void;
}

type StepFlowNode = Node<StepNodeData, 'workStep'>;

function stateLabel(state: WorkCanvasNodeView['step']['execution_state'], locale: LocaleCode) {
  const labels = {
    not_started: ['未开始', 'Not started', '未開始'],
    queued: ['排队中', 'Queued', '排隊中'],
    running: ['执行中', 'In progress', '執行中'],
    blocked: ['已阻塞', 'Blocked', '已阻塞'],
    succeeded: ['已完成', 'Complete', '已完成'],
    failed: ['失败', 'Failed', '失敗'],
    cancelled: ['已取消', 'Cancelled', '已取消'],
  } as const;
  const [zhHans, en, zhHant] = labels[state];
  return pickLocale(locale, zhHans, en, zhHant);
}

function roleLabel(kind: WorkCanvasNodeView['step']['kind'], locale: LocaleCode) {
  const labels = {
    plan: ['规划', 'Planner', '規劃'],
    research: ['研究', 'Researcher', '研究'],
    implement: ['实现', 'Implementer', '實現'],
    test: ['验证', 'Verifier', '驗證'],
    review: ['审查', 'Reviewer', '審查'],
    release: ['发布', 'Release', '發佈'],
    custom: ['自定义', 'Custom', '自訂'],
  } as const;
  const [zhHans, en, zhHant] = labels[kind];
  return pickLocale(locale, zhHans, en, zhHant);
}

function runtimeLabel(view: WorkCanvasNodeView, locale: LocaleCode) {
  if (!view.latestAttempt) return pickLocale(locale, '尚未分配 Agent', 'No Agent assigned', '尚未分配 Agent');
  const runtime = view.latestAttempt.runtime_id ?? pickLocale(locale, '待连接 Runtime', 'Runtime pending', '待連接 Runtime');
  return `${runtime} · ${pickLocale(locale, '尝试', 'attempt', '嘗試')} ${view.latestAttempt.attempt_number}`;
}

function WorkStepNode({ data, selected }: NodeProps<StepFlowNode>) {
  const { view, locale } = data;
  return (
    <article
      className={[
        'work-canvas-node',
        `state-${view.step.execution_state}`,
        selected ? 'is-selected' : '',
        data.dimmed ? 'is-dimmed' : '',
        data.previewed ? 'is-command-preview' : '',
        data.ready ? 'is-ready' : '',
      ].filter(Boolean).join(' ')}
    >
      <Handle type="target" position={Position.Left} />
      <button type="button" onClick={() => data.onSelect(view.step.step_id)}>
        <span className="work-canvas-node__eyebrow">
          <span>{roleLabel(view.step.kind, locale)}</span>
          <span className="work-canvas-node__state">
            {data.ready ? pickLocale(locale, '可调度', 'Ready', '可調度') : stateLabel(view.step.execution_state, locale)}
          </span>
        </span>
        <strong>{view.step.title}</strong>
        <span className="work-canvas-node__runtime"><Bot size={13} aria-hidden="true" />{runtimeLabel(view, locale)}</span>
        <span className="work-canvas-node__signals" aria-label={pickLocale(locale, '步骤信号', 'Step signals', '步驟信號')}>
          <span title={pickLocale(locale, '尝试', 'Attempts', '嘗試')}><RotateCcw size={13} />{view.attemptCount}</span>
          <span title={pickLocale(locale, '证据', 'Evidence', '證據')}><FileCheck2 size={13} />{view.evidenceCount}</span>
          <span title={pickLocale(locale, '交接', 'Handoffs', '交接')}><GitPullRequestArrow size={13} />{view.handoffCount}</span>
          <span title={pickLocale(locale, '检查点', 'Checkpoints', '檢查點')}><Milestone size={13} />{view.checkpointCount}</span>
        </span>
      </button>
      <Handle type="source" position={Position.Right} />
    </article>
  );
}

const nodeTypes = { workStep: WorkStepNode };

function relatedSteps(selectedStepId: string | null, detail: WorkTaskDetailV2) {
  if (!selectedStepId) return new Set<string>();
  const forward = new Map<string, string[]>();
  const reverse = new Map<string, string[]>();
  for (const dependency of detail.dependencies) {
    forward.set(dependency.prerequisite_step_id, [
      ...(forward.get(dependency.prerequisite_step_id) ?? []),
      dependency.dependent_step_id,
    ]);
    reverse.set(dependency.dependent_step_id, [
      ...(reverse.get(dependency.dependent_step_id) ?? []),
      dependency.prerequisite_step_id,
    ]);
  }
  const related = new Set([selectedStepId]);
  for (const adjacency of [forward, reverse]) {
    const queue = [selectedStepId];
    while (queue.length > 0) {
      const current = queue.shift()!;
      for (const next of adjacency.get(current) ?? []) {
        if (related.has(next)) continue;
        related.add(next);
        queue.push(next);
      }
    }
  }
  return related;
}

function StepSignals({ view, detail, locale }: { view: WorkCanvasNodeView; detail: WorkTaskDetailV2; locale: LocaleCode }) {
  const attempts = detail.executions
    .filter((item) => item.step_id === view.step.step_id)
    .sort((left, right) => left.attempt_number - right.attempt_number);
  const handoffs = detail.handoffs.filter((item) => item.step_id === view.step.step_id);
  return (
    <div className="work-step-chain__rail" aria-label={pickLocale(locale, '尝试与交接', 'Attempts and handoffs', '嘗試與交接')}>
      {attempts.map((attempt) => (
        <span className="work-step-chain__signal" key={attempt.execution_link_id}>
          <strong>{pickLocale(locale, `尝试 ${attempt.attempt_number}`, `Attempt ${attempt.attempt_number}`, `嘗試 ${attempt.attempt_number}`)}</strong>
          <small>
            {attempt.runtime_id ?? pickLocale(locale, 'Runtime 待连接', 'Runtime pending', 'Runtime 待連接')}
            {attempt.runtime_generation ? ` · ${pickLocale(locale, '代', 'generation', '代')} ${attempt.runtime_generation}` : ''}
          </small>
        </span>
      ))}
      {handoffs.map((handoff) => (
        <span className="work-step-chain__signal is-handoff" key={handoff.handoff_id}>
          <strong>{pickLocale(locale, `交接给 ${handoff.requested_role}`, `Handoff to ${handoff.requested_role}`, `交接給 ${handoff.requested_role}`)}</strong>
          <small>{handoff.receipt_decision ?? pickLocale(locale, '等待接收', 'Awaiting receipt', '等待接收')}</small>
        </span>
      ))}
      {view.evidenceCount > 0 ? (
        <span className="work-step-chain__signal is-evidence">
          <strong>{pickLocale(locale, `${view.evidenceCount} 项证据`, `${view.evidenceCount} evidence`, `${view.evidenceCount} 項證據`)}</strong>
          <small>{pickLocale(locale, '已绑定到步骤', 'Bound to Step', '已綁定到步驟')}</small>
        </span>
      ) : null}
    </div>
  );
}

export function WorkCanvas({
  detail,
  locale,
  selectedStepId,
  previewStepIds = [],
  readyStepIds = [],
  onSelectStep,
  compact = false,
}: WorkCanvasProps) {
  const graph = useMemo(() => buildCanvasGraph(detail), [detail]);
  const previewed = useMemo(() => new Set(previewStepIds), [previewStepIds]);
  const ready = useMemo(() => new Set(readyStepIds), [readyStepIds]);
  const related = useMemo(() => relatedSteps(selectedStepId, detail), [detail, selectedStepId]);
  const nodes = useMemo<StepFlowNode[]>(() => graph.nodes.map((view) => ({
    id: view.step.step_id,
    type: 'workStep',
    position: { x: view.x + 40, y: view.y + 40 },
    selected: view.step.step_id === selectedStepId,
    draggable: false,
    data: {
      view,
      locale,
      dimmed: Boolean(selectedStepId && !related.has(view.step.step_id)),
      previewed: previewed.has(view.step.step_id),
      ready: ready.has(view.step.step_id),
      onSelect: onSelectStep,
    },
  })), [graph.nodes, locale, onSelectStep, previewed, ready, related, selectedStepId]);
  const edges = useMemo<Edge[]>(() => graph.edges.map((edge) => {
    const emphasized = related.has(edge.source) && related.has(edge.target);
    return {
      ...edge,
      type: 'smoothstep',
      markerEnd: { type: MarkerType.ArrowClosed, width: 14, height: 14 },
      className: emphasized ? 'is-emphasized' : selectedStepId ? 'is-dimmed' : '',
      style: { strokeWidth: emphasized ? 2.4 : 1.4 },
    };
  }), [graph.edges, related, selectedStepId]);

  const invalidWarning = graph.invalid ? (
    <div className="work-canvas-warning" role="alert">
      {pickLocale(
        locale,
        '依赖图需要修复。步骤仍按计划顺序显示。',
        'The dependency graph needs repair. Steps remain available in plan order.',
        '依賴圖需要修復。步驟仍按計劃順序顯示。',
      )}
    </div>
  ) : null;

  if (compact) {
    return (
      <section className="work-step-chain" aria-label={pickLocale(locale, '工作流程', 'Work flow', '工作流程')}>
        {invalidWarning}
        <ol aria-label={pickLocale(locale, '步骤链', 'Step chain', '步驟鏈')}>
          {graph.nodes.map((view) => (
            <li
              className={[
                view.step.step_id === selectedStepId ? 'is-selected' : '',
                previewed.has(view.step.step_id) ? 'is-command-preview' : '',
                ready.has(view.step.step_id) ? 'is-ready' : '',
              ].filter(Boolean).join(' ')}
              key={view.step.step_id}
            >
              <button className="work-step-chain__head" type="button" onClick={() => onSelectStep(view.step.step_id)}>
                <span className="work-step-chain__index">{String(view.depth + 1).padStart(2, '0')}</span>
                <span>
                  <small>{roleLabel(view.step.kind, locale)} · {ready.has(view.step.step_id) ? pickLocale(locale, '可调度', 'Ready', '可調度') : stateLabel(view.step.execution_state, locale)}</small>
                  <strong>{view.step.title}</strong>
                  <span>{view.step.objective_markdown}</span>
                </span>
              </button>
              <StepSignals view={view} detail={detail} locale={locale} />
            </li>
          ))}
        </ol>
      </section>
    );
  }

  return (
    <section className="work-canvas" aria-label={pickLocale(locale, '工作图画布', 'Work graph canvas', '工作圖畫布')}>
      {invalidWarning}
      <div className="work-canvas__viewport">
        <ReactFlow
          nodes={nodes}
          edges={edges}
          nodeTypes={nodeTypes}
          nodesDraggable={false}
          nodesConnectable={false}
          onNodeClick={(_, node) => onSelectStep(node.id)}
          fitView
          fitViewOptions={{ padding: 0.22, maxZoom: 1 }}
          minZoom={0.4}
          maxZoom={1.35}
        >
          <Background color="var(--ah-border)" gap={28} size={1} />
          <Controls showInteractive={false} />
        </ReactFlow>
      </div>
      <nav className="work-canvas__outline" aria-label={pickLocale(locale, '工作图大纲', 'Work graph outline', '工作圖大綱')}>
        <ol>
          {graph.nodes.map((view) => (
            <li
              className={[
                previewed.has(view.step.step_id) ? 'is-command-preview' : '',
                ready.has(view.step.step_id) ? 'is-ready' : '',
              ].filter(Boolean).join(' ')}
              key={view.step.step_id}
            >
              <button
                type="button"
                aria-current={view.step.step_id === selectedStepId ? 'step' : undefined}
                onClick={() => onSelectStep(view.step.step_id)}
              >
                {view.step.title} · {ready.has(view.step.step_id) ? pickLocale(locale, '可调度', 'Ready', '可調度') : stateLabel(view.step.execution_state, locale)} · {view.attemptCount} {pickLocale(locale, '次尝试', 'attempts', '次嘗試')} · {view.evidenceCount} {pickLocale(locale, '项证据', 'evidence', '項證據')}
              </button>
            </li>
          ))}
        </ol>
      </nav>
    </section>
  );
}
