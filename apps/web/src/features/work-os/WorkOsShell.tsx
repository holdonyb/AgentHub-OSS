import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type {
  ReassignmentCandidateV1,
  WorkInboxLens,
  WorkInboxStateFilter,
  WorkRunReadinessV1,
  WorkStepReadinessV1,
  WorkStepV2,
  WorkTaskDetailV2,
} from '@agenthub/protocol';
import {
  ArrowLeft,
  Bookmark,
  Bot,
  Brain,
  BriefcaseBusiness,
  CheckCircle2,
  ChevronRight,
  CircleAlert,
  ClipboardCheck,
  FileCheck2,
  FolderKanban,
  Inbox,
  LayoutDashboard,
  MonitorCog,
  Network,
  OctagonX,
  Pause,
  Play,
  Plus,
  Rocket,
  RotateCcw,
  Search,
  Save,
  ShieldCheck,
  SlidersHorizontal,
  TerminalSquare,
  UsersRound,
  X,
  Trash2,
} from 'lucide-react';

import { pickLocale, type LocaleCode } from '../../i18n';
import { CreateWorkDialog } from './CreateWorkDialog';
import { WorkContractSummary } from './WorkContractSummary';
import { ExecutionPlanDialog } from './ExecutionPlanDialog';
import { AgentPoolPanel } from './AgentPoolPanel';
import { ExecutionEnvironmentsPanel } from './ExecutionEnvironmentsPanel';
import { MutationRecoveryNotice, useMutationRecovery } from './MutationRecoveryNotice';
import { ResourceAccessPanel } from './ResourceAccessPanel';
import { ProjectPanel } from './ProjectPanel';
import { KnowledgePanel } from './KnowledgePanel';
import { WorkDeliveryPanel } from './WorkDeliveryPanel';
import { TransparencyPanel } from './TransparencyPanel';
import { attentionLabel, orderSteps, shortHash, workLabel } from './workOsModel';
import {
  createSavedWorkViewId,
  readSavedWorkViews,
  savedWorkViewLimits,
  writeSavedWorkViews,
  type SavedWorkView,
} from './savedWorkViews';
import { useWorkOs } from './useWorkOs';
import {
  useStepOrchestration,
  type StepOrchestrationState,
} from './useStepOrchestration';
import {
  useRunOrchestration,
  type RunOrchestrationState,
} from './useRunOrchestration';

import './work-os.css';

const WorkCanvas = lazy(() => import('./WorkCanvas').then((module) => ({ default: module.WorkCanvas })));

type WorkView = 'overview' | 'canvas' | 'evidence';

interface WorkOsShellProps {
  spaceId: string;
  spaceName: string;
  userId?: string;
  locale: LocaleCode;
  onOpenSessions?: () => void;
  onOpenSession?: (sessionId: string) => void;
  compact?: boolean;
  csrfToken?: string;
  orchestrationEnabled?: boolean;
  orchestrationWritable?: boolean;
  agentPoolWritable?: boolean;
  workGraphWritable?: boolean;
  canManageTeam?: boolean;
  onBusyChange?: (busy: boolean) => void;
  requestedTaskHeadId?: string | null;
  onTaskRequestOpened?: () => void;
}

const lensOrder: WorkInboxLens[] = ['my_work', 'needs_attention', 'needs_review', 'team_queue'];

function lensLabel(lens: WorkInboxLens, locale: LocaleCode) {
  if (lens === 'my_work') return pickLocale(locale, '我的工作', 'My Work', '我的工作');
  if (lens === 'needs_attention') return pickLocale(locale, '需要处理', 'Needs attention', '需要處理');
  if (lens === 'needs_review') return pickLocale(locale, '等待验收', 'Needs review', '等待驗收');
  return pickLocale(locale, '团队队列', 'Team queue', '團隊佇列');
}

function LensIcon({ lens }: { lens: WorkInboxLens }) {
  if (lens === 'needs_attention') return <CircleAlert aria-hidden="true" />;
  if (lens === 'needs_review') return <ClipboardCheck aria-hidden="true" />;
  if (lens === 'team_queue') return <UsersRound aria-hidden="true" />;
  return <Inbox aria-hidden="true" />;
}

const stateFilters: WorkInboxStateFilter[] = [
  'all', 'not_started', 'queued', 'running', 'blocked', 'succeeded', 'failed',
  'cancelled', 'review', 'accepted', 'changes_requested', 'rejected', 'attention',
];

function stateFilterLabel(state: WorkInboxStateFilter, locale: LocaleCode) {
  const labels: Record<WorkInboxStateFilter, [string, string, string]> = {
    all: ['全部状态', 'All states', '全部狀態'],
    not_started: ['未开始', 'Not started', '未開始'],
    queued: ['排队中', 'Queued', '排隊中'],
    running: ['运行中', 'Running', '執行中'],
    blocked: ['已阻塞', 'Blocked', '已阻塞'],
    succeeded: ['执行完成', 'Succeeded', '執行完成'],
    failed: ['执行失败', 'Failed', '執行失敗'],
    cancelled: ['已取消', 'Cancelled', '已取消'],
    review: ['等待验收', 'Needs review', '等待驗收'],
    accepted: ['已验收', 'Accepted', '已驗收'],
    changes_requested: ['需要返工', 'Changes requested', '需要返工'],
    rejected: ['已拒绝', 'Rejected', '已拒絕'],
    attention: ['需要关注', 'Needs attention', '需要關注'],
  };
  return pickLocale(locale, ...labels[state]);
}

function stateTone(state: string) {
  if (state === 'blocked' || state === 'failed' || state === 'rejected') return 'danger';
  if (state === 'approval_required' || state === 'review_required' || state === 'pending') return 'attention';
  if (state === 'succeeded' || state === 'accepted' || state === 'criterion_verified') return 'success';
  if (state === 'running' || state === 'queued') return 'active';
  return 'neutral';
}

function useCompactLayout(override?: boolean) {
  const [compact, setCompact] = useState(() => override ?? false);
  useEffect(() => {
    if (override !== undefined) {
      setCompact(override);
      return;
    }
    if (typeof window.matchMedia !== 'function') return;
    const query = window.matchMedia('(max-width: 860px)');
    const update = () => setCompact(query.matches);
    update();
    query.addEventListener?.('change', update);
    return () => query.removeEventListener?.('change', update);
  }, [override]);
  return compact;
}

function commandTargets(command: string, detail: WorkTaskDetailV2 | null) {
  if (!detail || !command.trim()) return [];
  const normalized = command.toLocaleLowerCase();
  const includesTerm = (term: string) => {
    const normalizedTerm = term.toLocaleLowerCase();
    if (!/^[a-z0-9_-]+$/.test(normalizedTerm)) return normalized.includes(normalizedTerm);
    const escaped = normalizedTerm.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp(`(^|[^a-z0-9])${escaped}([^a-z0-9]|$)`).test(normalized);
  };
  const kindKeywords: Record<WorkStepV2['kind'], string[]> = {
    plan: ['plan', 'planner', '计划', '規劃'],
    research: ['research', 'researcher', '调研', '研究'],
    implement: ['implement', 'implementation', 'build', 'code', '实现', '開發', '开发'],
    test: ['test', 'verify', 'verification', '测试', '驗證', '验证'],
    review: ['review', 'reviewer', '审查', '評審', '评审'],
    release: ['release', 'publish', '发布', '發佈'],
    custom: ['custom', '自定义', '自訂'],
  };
  return detail.steps
    .filter((step) => {
      const direct = `${step.key} ${step.title}`.toLocaleLowerCase();
      return normalized.includes(direct)
        || direct.split(/\s+/).some((token) => token.length > 2 && includesTerm(token))
        || kindKeywords[step.kind].some(includesTerm);
    })
    .map((step) => step.step_id);
}

function Navigation({
  locale,
  lens,
  counts,
  onLens,
  onOpenSessions,
  onOpenAgentPool,
  onOpenEnvironments,
  onOpenResourceAccess,
  onOpenProjects,
  onOpenKnowledge,
  agentPoolSelected = false,
  environmentsSelected = false,
  resourceAccessSelected = false,
  projectsSelected = false,
  knowledgeSelected = false,
  navigationLocked = false,
}: {
  locale: LocaleCode;
  lens: WorkInboxLens;
  counts: Record<WorkInboxLens, number> | undefined;
  onLens: (lens: WorkInboxLens) => void;
  onOpenSessions?: () => void;
  onOpenAgentPool?: () => void;
  onOpenEnvironments?: () => void;
  onOpenResourceAccess?: () => void;
  onOpenProjects?: () => void;
  onOpenKnowledge?: () => void;
  agentPoolSelected?: boolean;
  environmentsSelected?: boolean;
  resourceAccessSelected?: boolean;
  projectsSelected?: boolean;
  knowledgeSelected?: boolean;
  navigationLocked?: boolean;
}) {
  return (
    <nav className="work-os-nav" aria-label={pickLocale(locale, '产品导航', 'Product navigation', '產品導航')}>
      <div className="work-os-brand" aria-label="AgentHub">
        <Network aria-hidden="true" />
        <span>AH</span>
      </div>
      <div className="work-os-nav__primary">
        {lensOrder.map((item) => (
          <button
            type="button"
            key={item}
            disabled={navigationLocked}
            aria-label={`${lensLabel(item, locale)} · ${counts?.[item] ?? 0}`}
            aria-current={!projectsSelected && !knowledgeSelected && !agentPoolSelected && !environmentsSelected && !resourceAccessSelected && item === lens ? 'page' : undefined}
            onClick={() => onLens(item)}
          >
            <LensIcon lens={item} />
            <span>{lensLabel(item, locale)}</span>
            <strong>{counts?.[item] ?? 0}</strong>
          </button>
        ))}
      </div>
      <div className="work-os-nav__secondary">
        <button type="button" aria-label={pickLocale(locale, '项目', 'Projects', '項目')} disabled={navigationLocked || !onOpenProjects} onClick={onOpenProjects} aria-current={projectsSelected ? 'page' : undefined}>
          <FolderKanban aria-hidden="true" /><span>{pickLocale(locale, '项目', 'Projects', '項目')}</span>
        </button>
        <button type="button" aria-label={pickLocale(locale, 'Agent 池', 'Agent Pool', 'Agent 池')} disabled={navigationLocked || !onOpenAgentPool} onClick={onOpenAgentPool} aria-current={agentPoolSelected ? 'page' : undefined}>
          <Bot aria-hidden="true" /><span>{pickLocale(locale, 'Agent 池', 'Agent Pool', 'Agent 池')}</span>
        </button>
        <button type="button" aria-label={pickLocale(locale, '执行环境', 'Execution environments', '執行環境')} disabled={navigationLocked || !onOpenEnvironments} onClick={onOpenEnvironments} aria-current={environmentsSelected ? 'page' : undefined}>
          <MonitorCog aria-hidden="true" /><span>{pickLocale(locale, '执行环境', 'Execution environments', '執行環境')}</span>
        </button>
        {onOpenResourceAccess ? <button type="button" aria-label={pickLocale(locale, '成员资源权限', 'Member resource access', '成員資源權限')} disabled={navigationLocked} onClick={onOpenResourceAccess} aria-current={resourceAccessSelected ? 'page' : undefined}>
          <ShieldCheck aria-hidden="true" /><span>{pickLocale(locale, '成员资源权限', 'Member resource access', '成員資源權限')}</span>
        </button> : null}
        <button type="button" aria-label={pickLocale(locale, '知识', 'Knowledge', '知識')} disabled={navigationLocked || !onOpenKnowledge} onClick={onOpenKnowledge} aria-current={knowledgeSelected ? 'page' : undefined}>
          <Brain aria-hidden="true" /><span>{pickLocale(locale, '知识', 'Knowledge', '知識')}</span>
        </button>
        <button type="button" aria-label={pickLocale(locale, '会话', 'Sessions', '工作階段')} disabled={navigationLocked || !onOpenSessions} onClick={onOpenSessions}>
          <TerminalSquare aria-hidden="true" /><span>{pickLocale(locale, '会话', 'Sessions', '工作階段')}</span>
        </button>
      </div>
    </nav>
  );
}

function WorkQueue({
  locale,
  lens,
  data,
  onOpenWork,
  onCreate,
  query,
  onQuery,
  state,
  onState,
  projectId,
  onProject,
  compact,
  navigationLocked = false,
  savedViews,
  onApplySavedView,
  onSaveView,
  onDeleteSavedView,
}: {
  locale: LocaleCode;
  lens: WorkInboxLens;
  data: ReturnType<typeof useWorkOs>;
  onOpenWork?: (taskHeadId: string) => void;
  onCreate?: () => void;
  query: string;
  onQuery: (query: string) => void;
  state: WorkInboxStateFilter;
  onState: (state: WorkInboxStateFilter) => void;
  projectId: string;
  onProject: (projectId: string) => void;
  compact: boolean;
  navigationLocked?: boolean;
  savedViews: SavedWorkView[];
  onApplySavedView: (view: SavedWorkView) => void;
  onSaveView: (name: string) => void;
  onDeleteSavedView: (id: string) => void;
}) {
  const filtersActive = Boolean(query.trim() || projectId || state !== 'all');
  const unfilteredTeamCount = data.inbox?.unfiltered_counts?.team_queue ?? data.inbox?.counts.team_queue ?? 0;
  const [viewName, setViewName] = useState('');
  const [viewMenuOpen, setViewMenuOpen] = useState(false);
  const saveView = () => {
    const name = viewName.trim();
    if (!name) return;
    onSaveView(name);
    setViewName('');
    setViewMenuOpen(false);
  };
  return (
    <aside className="work-os-queue" aria-label={pickLocale(locale, '工作队列', 'Work queue', '工作佇列')}>
      <header>
        <div>
          <span>{pickLocale(locale, '当前视图', 'Current view', '目前檢視')}</span>
          <h2>{lensLabel(lens, locale)}</h2>
        </div>
        {compact && onCreate ? <button type="button" onClick={onCreate} aria-label={pickLocale(locale, '新建工作', 'Create Work', '建立工作')}><Plus aria-hidden="true" /></button> : null}
      </header>
      <div className="work-os-queue__filters" aria-label={pickLocale(locale, '筛选团队工作', 'Filter team Work', '篩選團隊工作')}>
        <label className="work-os-queue__search"><Search aria-hidden="true" /><input value={query} maxLength={savedWorkViewLimits.maxQueryLength} onChange={(event) => onQuery(event.target.value)} placeholder={pickLocale(locale, '搜索工作或项目', 'Search Work or project', '搜尋工作或項目')} aria-label={pickLocale(locale, '搜索工作', 'Search Work', '搜尋工作')} /></label>
        <select value={projectId} onChange={(event) => onProject(event.target.value)} aria-label={pickLocale(locale, '筛选项目', 'Filter project', '篩選項目')}>
          <option value="">{pickLocale(locale, '全部项目', 'All projects', '全部項目')}</option>
          {data.inbox?.projects?.map((project) => <option key={project.project_id} value={project.project_id}>{project.name}</option>)}
        </select>
        <select value={state} onChange={(event) => onState(event.target.value as WorkInboxStateFilter)} aria-label={pickLocale(locale, '筛选状态', 'Filter state', '篩選狀態')}>
          {stateFilters.map((item) => <option key={item} value={item}>{stateFilterLabel(item, locale)}</option>)}
        </select>
        <div className="work-os-queue__views">
          <div className="work-os-queue__views-head"><span><Bookmark aria-hidden="true" />{pickLocale(locale, '我的视图', 'My views', '我的檢視')}</span><button type="button" disabled={navigationLocked || savedViews.length >= savedWorkViewLimits.maxViews} onClick={() => setViewMenuOpen((value) => !value)} aria-expanded={viewMenuOpen} aria-label={pickLocale(locale, '保存当前视图', 'Save current view', '儲存目前檢視')}><Save aria-hidden="true" /></button></div>
          {viewMenuOpen ? <form className="work-os-queue__view-form" onSubmit={(event) => { event.preventDefault(); saveView(); }}>
            <input autoFocus value={viewName} maxLength={savedWorkViewLimits.maxNameLength} onChange={(event) => setViewName(event.target.value)} placeholder={pickLocale(locale, '例如：待验收发布', 'For example: Release reviews', '例如：待驗收發布')} aria-label={pickLocale(locale, '视图名称', 'View name', '檢視名稱')} />
            <button type="submit" disabled={!viewName.trim()}>{pickLocale(locale, '保存', 'Save', '儲存')}</button>
          </form> : null}
          {savedViews.length ? <ul className="work-os-queue__view-list">
            {savedViews.map((view) => <li key={view.id}><button type="button" disabled={navigationLocked} onClick={() => onApplySavedView(view)}><strong>{view.name}</strong><small>{lensLabel(view.lens, locale)} · {view.state === 'all' ? pickLocale(locale, '全部状态', 'All states', '全部狀態') : stateFilterLabel(view.state, locale)}{view.query ? ` · ${view.query}` : ''}</small></button><button type="button" disabled={navigationLocked} onClick={() => onDeleteSavedView(view.id)} aria-label={`${pickLocale(locale, '删除', 'Delete', '刪除')} ${view.name}`}><Trash2 aria-hidden="true" /></button></li>)}
          </ul> : <small className="work-os-queue__views-empty">{pickLocale(locale, '保存当前视图后，可快速回到常用队列。', 'Save the current view to return to common queues quickly.', '儲存目前檢視後，可快速回到常用佇列。')}</small>}
        </div>
      </div>
      {data.inboxLoading ? (
        <div className="work-os-state" role="status">
          <RotateCcw className="is-spinning" aria-hidden="true" />
          <strong>{pickLocale(locale, '正在同步工作…', 'Syncing Work…', '正在同步工作…')}</strong>
          <span>{pickLocale(locale, '你的选择会在数据就绪后恢复。', 'Your selection will return when data is ready.', '你的選擇會在資料就緒後恢復。')}</span>
        </div>
      ) : data.inboxError ? (
        <div className="work-os-state is-error" role="alert">
          <CircleAlert aria-hidden="true" />
          <strong>{pickLocale(locale, '无法载入工作。当前选择没有变化。', 'Work could not be loaded. Your current selection is unchanged.', '無法載入工作。目前選擇沒有變化。')}</strong>
          <button type="button" disabled={navigationLocked} onClick={() => data.retryInbox()}>{pickLocale(locale, '重试', 'Try again', '重試')}</button>
        </div>
      ) : data.inbox && data.inbox.items.length === 0 ? (
        <div className="work-os-state">
          <CheckCircle2 aria-hidden="true" />
          {data.inbox.counts.team_queue === 0 && onCreate && !filtersActive && unfilteredTeamCount === 0 ? <>
            <strong>{pickLocale(locale, '从一项明确的工作开始', 'Start with a clear outcome', '從一項明確的工作開始')}</strong>
            <span>{pickLocale(locale, '写下目标和验收条件，建立第一项工作。', 'Define the objective and acceptance criteria for your first Work.', '寫下目標和驗收條件，建立第一項工作。')}</span>
            <button type="button" className="work-os-create-button" onClick={onCreate}>{pickLocale(locale, '创建第一项工作', 'Create your first Work', '建立第一項工作')}</button>
          </> : <>
            <strong>{filtersActive ? pickLocale(locale, '没有符合筛选条件的工作。', 'No Work matches these filters.', '沒有符合篩選條件的工作。') : pickLocale(locale, '这个视图里没有需要你处理的工作。', 'Nothing needs you in this view.', '這個檢視裡沒有需要你處理的工作。')}</strong>
            <span>{filtersActive ? pickLocale(locale, '可以放宽关键词、项目或状态后再看。', 'Try a broader search, project, or state.', '可以放寬關鍵字、項目或狀態後再看。') : pickLocale(locale, '切换视图可查看团队中的其他工作。', 'Switch views to see other Work in the team.', '切換檢視可查看團隊中的其他工作。')}</span>
          </>}
        </div>
      ) : (
        <div className="work-os-queue__items">
          {data.inbox?.items.map((item) => (
            <button
              type="button"
              key={item.task_head_id}
              disabled={navigationLocked}
              className={`work-os-work-card tone-${stateTone(item.attention_state || item.execution_state)}`}
              aria-current={item.task_head_id === data.selectedTaskHeadId ? 'true' : undefined}
              onClick={() => {
                if (navigationLocked) return;
                data.selectWork(item.task_head_id);
                onOpenWork?.(item.task_head_id);
              }}
            >
              <span className="work-os-work-card__meta">
                <span>{item.project_name}</span>
                <strong>{attentionLabel(item, locale)}</strong>
              </span>
              <b>{item.title}</b>
              <span className="work-os-work-card__brief">{item.brief_markdown}</span>
              <span className="work-os-work-card__foot">
                <span>{pickLocale(locale, `版本 ${item.version}`, `Version ${item.version}`, `版本 ${item.version}`)}</span>
                <ChevronRight aria-hidden="true" />
              </span>
            </button>
          ))}
        </div>
      )}
    </aside>
  );
}

function assignmentReason(code: string, locale: LocaleCode) {
  if (code === 'verification_unsupported') return pickLocale(locale, '需要支持所选检查且已授权的验证节点', 'An authorized Worker supporting the selected checks is required', '需要支援所選檢查且已授權的驗證節點');
  if (code === 'workspace_busy') return pickLocale(locale, '该目录正在使用，等待释放或分配独立工作区', 'Workspace in use. Wait for release or assign a separate workspace.', '該目錄使用中，等待釋放或分配獨立工作區');
  if (code === 'parallel_limit') return pickLocale(locale, '当前已有四步并行执行', 'Four steps are already running', '目前已有四步並行執行');
  if (code === 'serial_execution_required') return pickLocale(locale, '等待当前步骤完成', 'Waiting for the active step to finish', '等待目前步驟完成');
  if (code === 'not_authorized') return pickLocale(locale, '未授权用于这项工作', 'Not authorized for this Work', '未授權用於這項工作');
  if (code === 'role_not_allowed') return pickLocale(locale, '不支持所需角色', 'Required role is not allowed', '不支援所需角色');
  if (code === 'capacity_exhausted') return pickLocale(locale, '并发容量已满', 'Concurrency capacity is full', '並行容量已滿');
  if (code === 'worker_unreachable') return pickLocale(locale, '没有可用 Worker', 'No reachable Worker', '沒有可用 Worker');
  if (code === 'workspace_unavailable') return pickLocale(locale, '项目工作区不可用', 'Project workspace is unavailable', '專案工作區不可用');
  if (code === 'workspace_ambiguous') return pickLocale(locale, '存在多个工作区绑定，需要先处理冲突', 'Multiple workspace bindings need attention', '存在多個工作區綁定，需要先處理衝突');
  if (code === 'runtime_unavailable') return pickLocale(locale, '没有兼容的活动 Runtime', 'No compatible active Runtime', '沒有相容的活動 Runtime');
  if (code === 'handoff_not_acknowledged') return pickLocale(locale, '目标 Agent 尚未确认交接', 'Target Agent has not acknowledged the Handoff', '目標 Agent 尚未確認交接');
  if (code === 'source_lease_inactive') return pickLocale(locale, '当前租约已失效，请刷新', 'Current lease is no longer active', '目前租約已失效，請重新整理');
  if (code === 'no_eligible_agent') return pickLocale(locale, '没有符合条件的 Agent', 'No eligible Agent', '沒有符合條件的 Agent');
  if (code === 'authority_exceeded') return pickLocale(locale, '授权范围不足', 'Authority ceiling is too low', '授權範圍不足');
  if (code === 'provider_controls_unsupported') return pickLocale(locale, '此工具尚不支持计划要求的工作区权限', 'This tool does not support the required workspace controls', '此工具尚不支援計畫要求的工作區權限');
  if (code === 'worker_controls_unsupported') return pickLocale(locale, '请更新此 Worker，以支持计划要求的工作区权限', 'Update this Worker to support the required workspace controls', '請更新此 Worker，以支援計畫要求的工作區權限');
  if (code === 'retry_requires_handoff') return pickLocale(locale, '再次执行前需要确认交接', 'An acknowledged Handoff is required before retry', '再次執行前需要確認交接');
  if (code === 'budget_exhausted') return pickLocale(locale, 'Run 预算已用尽，需要授权用户调整后才能继续', 'Run budget is exhausted and must be adjusted by an authorized user', 'Run 預算已用盡，需要授權使用者調整後才能繼續');
  if (code.startsWith('missing_capability:')) return pickLocale(locale, `缺少能力：${code.slice(19)}`, `Missing capability: ${code.slice(19)}`, `缺少能力：${code.slice(19)}`);
  if (code.startsWith('profile_status:')) return pickLocale(locale, `Agent 状态：${code.slice(15)}`, `Agent status: ${code.slice(15)}`, `Agent 狀態：${code.slice(15)}`);
  return code.replaceAll('_', ' ');
}

function readinessLabel(status: WorkStepReadinessV1['status'], locale: LocaleCode) {
  if (status === 'ready') return pickLocale(locale, '可调度', 'Ready', '可調度');
  if (status === 'waiting') return pickLocale(locale, '等待依赖', 'Waiting', '等待相依項目');
  if (status === 'in_progress') return pickLocale(locale, '执行中', 'Active', '執行中');
  if (status === 'blocked') return pickLocale(locale, '已阻塞', 'Blocked', '已阻塞');
  return pickLocale(locale, '已结束', 'Terminal', '已結束');
}

function RunControlBar({
  orchestration,
  locale,
  writable,
}: {
  orchestration: RunOrchestrationState;
  locale: LocaleCode;
  writable: boolean;
}) {
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [editBudget, setEditBudget] = useState(false);
  const [maxAttempts, setMaxAttempts] = useState('');
  const [maxCostUnits, setMaxCostUnits] = useState('');
  const control = orchestration.control;
  const readiness = orchestration.readiness;
  const readyCount = readiness?.ready_step_ids.length ?? 0;
  const inProgressCount = readiness?.steps.filter((step) => step.status === 'in_progress').length ?? 0;
  const blockedCount = readiness?.steps.filter((step) => step.status === 'blocked').length ?? 0;
  const busy = orchestration.activeAction !== null || Boolean(orchestration.uncertain);
  const reservedAttempts = control?.reserved_attempts ?? 0;
  const reservedCostUnits = control?.reserved_cost_units ?? 0;
  const attemptLimit = control?.max_attempts ?? null;
  const costLimit = control?.max_cost_units ?? null;
  const budgetExhausted = Boolean(control && (
    (attemptLimit !== null && reservedAttempts >= attemptLimit)
    || (costLimit !== null && reservedCostUnits >= costLimit)
  ));
  const runLabel = !control
    ? pickLocale(locale, '尚未启动', 'Not started', '尚未啟動')
    : control.state === 'running'
      ? pickLocale(locale, '运行中', 'Running', '執行中')
      : control.state === 'paused'
        ? pickLocale(locale, '已暂停', 'Paused', '已暫停')
        : pickLocale(locale, '已取消', 'Cancelled', '已取消');

  useEffect(() => {
    if (!confirmCancel && !editBudget) return undefined;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !busy) {
        setConfirmCancel(false);
        setEditBudget(false);
      }
    };
    window.addEventListener('keydown', closeOnEscape);
    return () => window.removeEventListener('keydown', closeOnEscape);
  }, [busy, confirmCancel, editBudget]);

  if (orchestration.loading && !readiness) {
    return (
      <section className="work-os-run-control is-loading" role="status">
        <RotateCcw className="is-spinning" aria-hidden="true" />
        <span>{pickLocale(locale, '正在读取运行状态…', 'Loading Run status…', '正在讀取執行狀態…')}</span>
      </section>
    );
  }
  if (orchestration.error) {
    return (
      <section className="work-os-run-control is-error" role="alert">
        <CircleAlert aria-hidden="true" />
        <span>{orchestration.uncertain ? pickLocale(locale, '原操作结果仍未确认。恢复访问后重新载入，再重试同一次操作。', 'The original result is unconfirmed. Restore access and reload, then retry the same action.', '原操作結果仍未確認。恢復存取後重新整理，再重試同一次操作。') : pickLocale(locale, '运行状态暂时不可用。刷新后再执行调度操作。', 'Run status is temporarily unavailable. Reload before scheduling.', '執行狀態暫時不可用。重新整理後再執行調度操作。')}</span>
        <button type="button" onClick={orchestration.retry}>{pickLocale(locale, '重新载入', 'Reload', '重新載入')}</button>
      </section>
    );
  }

  const invoke = (action: () => Promise<void>) => void action().catch(() => undefined);
  const openBudget = () => {
    setMaxAttempts(String(attemptLimit ?? Math.max(8, reservedAttempts + 1)));
    setMaxCostUnits(String(costLimit ?? Math.max(1000, reservedCostUnits + 1000)));
    setEditBudget(true);
  };
  const parsedMaxAttempts = Number(maxAttempts);
  const parsedMaxCostUnits = Number(maxCostUnits);
  const budgetDraftInvalid = (
    !Number.isSafeInteger(parsedMaxAttempts)
    || parsedMaxAttempts < Math.max(1, reservedAttempts)
    || !Number.isSafeInteger(parsedMaxCostUnits)
    || parsedMaxCostUnits < reservedCostUnits
  );
  return (
    <section className="work-os-run-control" aria-label={pickLocale(locale, '运行控制', 'Run controls', '執行控制')}>
      <div className="work-os-run-control__state">
        <span className={`work-os-run-control__pulse is-${control?.state ?? 'idle'}`} aria-hidden="true" />
        <span>
          <small>Run</small>
          <strong>{runLabel}</strong>
        </span>
      </div>
      <dl className="work-os-run-control__metrics">
        <div><dt>{pickLocale(locale, '可调度', 'Ready', '可調度')}</dt><dd>{readyCount}</dd></div>
        <div><dt>{pickLocale(locale, '执行中', 'Active', '執行中')}</dt><dd>{inProgressCount}</dd></div>
        <div><dt>{pickLocale(locale, '已阻塞', 'Blocked', '已阻塞')}</dt><dd>{blockedCount}</dd></div>
        {control ? <div className={budgetExhausted ? 'is-exhausted' : undefined}><dt>{pickLocale(locale, '尝试预算', 'Attempts', '嘗試預算')}</dt><dd>{reservedAttempts}/{attemptLimit ?? '∞'}</dd></div> : null}
        {control ? <div className={budgetExhausted ? 'is-exhausted' : undefined}><dt>{pickLocale(locale, '成本单位', 'Cost units', '成本單位')}</dt><dd>{reservedCostUnits}/{costLimit ?? '∞'}</dd></div> : null}
      </dl>
      <div className="work-os-run-control__actions">
        {!writable ? <span>{pickLocale(locale, '只读编排', 'Read-only orchestration', '唯讀編排')}</span> : null}
        {writable && control && control.state !== 'cancelled' ? (
          <button type="button" disabled={busy} onClick={openBudget} aria-label={pickLocale(locale, '调整 Run 预算', 'Adjust Run budget', '調整 Run 預算')}>
            <SlidersHorizontal aria-hidden="true" />
            {budgetExhausted ? pickLocale(locale, '预算已用尽', 'Budget exhausted', '預算已用盡') : pickLocale(locale, '预算', 'Budget', '預算')}
          </button>
        ) : null}
        {writable && !control ? (
          <button className="is-primary" type="button" disabled={busy} onClick={() => invoke(orchestration.start)}>
            <Play aria-hidden="true" />
            {orchestration.activeAction === 'start' ? pickLocale(locale, '正在启动…', 'Starting…', '正在啟動…') : pickLocale(locale, '启动 Run', 'Start Run', '啟動 Run')}
          </button>
        ) : null}
        {writable && control?.state === 'running' ? (
          <>
            <button className="is-primary" type="button" disabled={busy || readyCount === 0} onClick={() => invoke(orchestration.dispatch)}>
              <Rocket aria-hidden="true" />
              {orchestration.activeAction === 'dispatch'
                ? pickLocale(locale, '正在调度…', 'Dispatching…', '正在調度…')
                : readyCount > 0
                  ? pickLocale(locale, `调度 ${readyCount} 个步骤`, `Dispatch ${readyCount} ready`, `調度 ${readyCount} 個步驟`)
                  : pickLocale(locale, '没有可调度步骤', 'No ready Steps', '沒有可調度步驟')}
            </button>
            <button type="button" disabled={busy} onClick={() => invoke(orchestration.pause)}><Pause aria-hidden="true" />{pickLocale(locale, '暂停', 'Pause', '暫停')}</button>
            <button className="is-danger" type="button" disabled={busy} onClick={() => setConfirmCancel(true)}><OctagonX aria-hidden="true" />{pickLocale(locale, '取消', 'Cancel', '取消')}</button>
          </>
        ) : null}
        {writable && control?.state === 'paused' ? (
          <>
            <button className="is-primary" type="button" disabled={busy} onClick={() => invoke(orchestration.resume)}><Play aria-hidden="true" />{pickLocale(locale, '继续', 'Resume', '繼續')}</button>
            <button className="is-danger" type="button" disabled={busy} onClick={() => setConfirmCancel(true)}><OctagonX aria-hidden="true" />{pickLocale(locale, '取消', 'Cancel', '取消')}</button>
          </>
        ) : null}
      </div>
      {orchestration.lastDispatch ? (
        <div className={`work-os-run-control__result is-${orchestration.lastDispatch.state}`} role="status">
          <strong>{pickLocale(
            locale,
            `已调度 ${orchestration.lastDispatch.dispatched_count}/${orchestration.lastDispatch.ready_step_count} 个可执行步骤`,
            `${orchestration.lastDispatch.dispatched_count} of ${orchestration.lastDispatch.ready_step_count} ready Steps dispatched`,
            `已調度 ${orchestration.lastDispatch.dispatched_count}/${orchestration.lastDispatch.ready_step_count} 個可執行步驟`,
          )}</strong>
          {orchestration.lastDispatch.decisions.filter((decision) => decision.state === 'unassigned').map((decision) => (
            <span key={decision.step_id}>{assignmentReason(decision.reason_codes[0] ?? 'no_eligible_agent', locale)}</span>
          ))}
        </div>
      ) : null}
      {orchestration.actionError ? <p className="work-os-run-control__error" role="alert">{orchestration.uncertain
        ? pickLocale(locale, '操作结果尚未确认。重试会继续原操作。', 'The result is unconfirmed. Retry continues the original action.', '操作結果尚未確認。重試會繼續原操作。')
        : pickLocale(locale, '未能完成操作。请检查最新运行状态后重试。', 'Unable to complete the action. Check the latest Run state and try again.', '未能完成操作。請檢查最新執行狀態後重試。')}</p> : null}
      {orchestration.uncertain ? <button type="button" disabled={!writable || orchestration.loading || orchestration.activeAction !== null} onClick={() => invoke(orchestration.retryMutation)}>{pickLocale(locale, '重试同一次操作', 'Retry same action', '重試同一次操作')}</button> : null}
      {editBudget && control ? (
        <div className="work-os-run-cancel is-budget" role="dialog" aria-modal="true" aria-labelledby="work-os-budget-title" aria-describedby="work-os-budget-description">
          <div>
            <span>{pickLocale(locale, '人工门禁', 'Human gate', '人工閘門')}</span>
            <h3 id="work-os-budget-title">{pickLocale(locale, '调整 Run 预算', 'Adjust Run budget', '調整 Run 預算')}</h3>
            <p id="work-os-budget-description">{pickLocale(locale, `已预留 ${reservedAttempts} 次尝试与 ${reservedCostUnits} 个成本单位。新的上限不能低于已预留用量，确认后后续调度才会使用新预算。`, `${reservedAttempts} Attempts and ${reservedCostUnits} cost units are already reserved. New limits cannot be lower than reserved usage and apply only after confirmation.`, `已預留 ${reservedAttempts} 次嘗試與 ${reservedCostUnits} 個成本單位。新的上限不能低於已預留用量，確認後後續調度才會使用新預算。`)}</p>
            <div className="work-os-run-budget-fields">
              <label><span>{pickLocale(locale, '尝试上限', 'Attempt limit', '嘗試上限')}</span><input aria-label={pickLocale(locale, '尝试上限', 'Attempt limit', '嘗試上限')} type="number" min={Math.max(1, reservedAttempts)} step="1" value={maxAttempts} onChange={(event) => setMaxAttempts(event.target.value)} /></label>
              <label><span>{pickLocale(locale, '成本单位上限', 'Cost unit limit', '成本單位上限')}</span><input aria-label={pickLocale(locale, '成本单位上限', 'Cost unit limit', '成本單位上限')} type="number" min={reservedCostUnits} step="1" value={maxCostUnits} onChange={(event) => setMaxCostUnits(event.target.value)} /></label>
            </div>
            <footer>
              <button type="button" autoFocus onClick={() => setEditBudget(false)}>{pickLocale(locale, '返回', 'Back', '返回')}</button>
              <button className="is-primary" type="button" disabled={busy || budgetDraftInvalid} onClick={() => invoke(async () => { await orchestration.updateBudget(parsedMaxAttempts, parsedMaxCostUnits); setEditBudget(false); })}>{orchestration.activeAction === 'budget' ? pickLocale(locale, '正在更新…', 'Updating…', '正在更新…') : pickLocale(locale, '确认新预算', 'Confirm new budget', '確認新預算')}</button>
            </footer>
          </div>
        </div>
      ) : null}
      {confirmCancel ? (
        <div className="work-os-run-cancel" role="dialog" aria-modal="true" aria-labelledby="work-os-cancel-title" aria-describedby="work-os-cancel-description">
          <div>
            <span>{pickLocale(locale, '高风险操作', 'High-impact action', '高風險操作')}</span>
            <h3 id="work-os-cancel-title">{pickLocale(locale, '取消整个 Run？', 'Cancel this Run?', '取消整個 Run？')}</h3>
            <p id="work-os-cancel-description">{pickLocale(locale, '活动租约和未完成的执行将被取消，尚未完成的步骤会标记为已取消。历史、证据和审查记录会保留。', 'Active leases and unfinished execution will be cancelled, and unfinished Steps will be marked cancelled. History, evidence, and review records remain.', '活動租約和未完成的執行將被取消，尚未完成的步驟會標記為已取消。歷史、證據和審查記錄會保留。')}</p>
            <footer>
              <button type="button" autoFocus onClick={() => setConfirmCancel(false)}>{pickLocale(locale, '返回', 'Back', '返回')}</button>
              <button className="is-danger" type="button" disabled={busy} onClick={() => invoke(async () => { await orchestration.cancel(); setConfirmCancel(false); })}>{pickLocale(locale, '确认取消 Run', 'Confirm cancel Run', '確認取消 Run')}</button>
            </footer>
          </div>
        </div>
      ) : null}
    </section>
  );
}

function AssignmentControl({
  detail,
  orchestration,
  locale,
  writable,
}: {
  detail: WorkTaskDetailV2;
  orchestration: StepOrchestrationState;
  locale: LocaleCode;
  writable: boolean;
}) {
  const [candidate, setCandidate] = useState<ReassignmentCandidateV1 | null>(null);
  const active = orchestration.activeLease;
  const preview = orchestration.preview;
  const activeExecution = detail.executions.find((e) => e.job_id && e.job_id === active?.job_id);
  const currentProfile = preview?.candidates.find((item) => item.profile_id === active?.profile_id);

  useEffect(() => setCandidate(null), [active?.lease_id]);

  if (orchestration.loading && !active) {
    return <div className="work-os-assignment-state" role="status"><RotateCcw className="is-spinning" aria-hidden="true" />{pickLocale(locale, '正在验证分配状态…', 'Verifying assignment…', '正在驗證分配狀態…')}</div>;
  }
  if (orchestration.error && !active) {
    return (
      <div className="work-os-assignment-state is-error" role="alert">
        <CircleAlert aria-hidden="true" />
        <span>{pickLocale(locale, '无法验证当前分配。重新载入后才能改派。', 'The current assignment could not be verified. Reload before reassigning.', '無法驗證目前分配。重新載入後才能改派。')}</span>
        <button type="button" onClick={orchestration.retry}>{pickLocale(locale, '重新载入', 'Reload', '重新載入')}</button>
      </div>
    );
  }
  if (!active) {
    return <p className="work-os-inspector__empty">{pickLocale(locale, '当前没有活动分配。', 'There is no active assignment.', '目前沒有活動分配。')}</p>;
  }

  return (
    <div className="work-os-assignment">
      <article className="work-os-assignment__current">
        <header><span><ShieldCheck aria-hidden="true" />{pickLocale(locale, '活动租约', 'Active lease', '活動租約')}</span><strong>{pickLocale(locale, `纪元 ${active.lease_epoch}`, `Epoch ${active.lease_epoch}`, `紀元 ${active.lease_epoch}`)}</strong></header>
        <h4>{currentProfile?.display_name ?? active.profile_id}</h4>
        <dl>
          <div><dt>Agent</dt><dd>{currentProfile?.provider ?? active.profile_id}</dd></div>
          {activeExecution?.selected_model ? <div><dt>{pickLocale(locale, '模型', 'Model', '模型')}</dt><dd>{activeExecution.selected_model}</dd></div> : null}
          <div><dt>Worker</dt><dd>{active.worker_id}</dd></div>
          <div><dt>Runtime</dt><dd>{active.runtime_id} · g{active.runtime_generation}</dd></div>
          <div><dt>{pickLocale(locale, '尝试', 'Attempt', '嘗試')}</dt><dd>{active.attempt_number}</dd></div>
        </dl>
      </article>
      {orchestration.loading ? <div className="work-os-assignment-state" role="status"><RotateCcw className="is-spinning" aria-hidden="true" />{pickLocale(locale, '正在评估改派候选…', 'Evaluating reassignment candidates…', '正在評估改派候選…')}</div> : null}
      {orchestration.error ? (
        <div className="work-os-assignment-state is-error" role="alert">
          <CircleAlert aria-hidden="true" />
          <span>{pickLocale(locale, '当前租约仍可查看，但改派条件无法验证。', 'The active lease is still visible, but reassignment conditions could not be verified.', '目前租約仍可檢視，但改派條件無法驗證。')}</span>
          <button type="button" onClick={orchestration.retry}>{pickLocale(locale, '重试验证', 'Retry verification', '重試驗證')}</button>
        </div>
      ) : null}
      {preview ? (
        <div className="work-os-assignment__candidates">
          <div className="work-os-assignment__explain">
            <strong>{pickLocale(locale, '改派候选', 'Reassignment candidates', '改派候選')}</strong>
            <span>{pickLocale(locale, '按授权、能力、容量、工作区和 Runtime 确定性评估。', 'Deterministically evaluated by authorization, capability, capacity, workspace, and Runtime.', '按授權、能力、容量、工作區和 Runtime 確定性評估。')}</span>
          </div>
          {preview.candidates.map((item) => (
            <article className={`work-os-assignment__candidate${item.eligible ? ' is-eligible' : ''}`} key={item.profile_id}>
              <div>
                <span>{item.provider}</span>
                <strong>{item.display_name}</strong>
                <small>{item.worker_id ? `${item.worker_id}${item.runtime_generation ? ` · g${item.runtime_generation}` : ''}${item.selected_model ? ` · ${item.selected_model}` : ''}` : assignmentReason(item.reason_codes[0] ?? 'runtime_unavailable', locale)}</small>
              </div>
              <button type="button" disabled={!item.eligible || !writable} onClick={() => setCandidate(item)}>
                {item.eligible && writable ? pickLocale(locale, '预览改派', 'Preview', '預覽改派') : item.eligible ? pickLocale(locale, '只读', 'Read only', '唯讀') : pickLocale(locale, '不可用', 'Unavailable', '不可用')}
              </button>
              {item.reason_codes.length ? <ul>{item.reason_codes.map((reason) => <li key={reason}>{assignmentReason(reason, locale)}</li>)}</ul> : null}
            </article>
          ))}
        </div>
      ) : null}
      {preview?.can_reassign && !writable ? <p className="work-os-assignment__readonly">{pickLocale(locale, '当前服务器仅开放编排查看，改派操作尚未启用。', 'This server currently exposes orchestration as read-only. Reassignment is not enabled.', '目前伺服器僅開放編排檢視，改派操作尚未啟用。')}</p> : null}
      {candidate && preview ? (
        <div className="work-os-reassign-preview" role="dialog" aria-labelledby="work-os-reassign-title">
          <header>
            <div><span>{pickLocale(locale, '影响预览', 'Impact preview', '影響預覽')}</span><h4 id="work-os-reassign-title">{pickLocale(locale, `改派给 ${candidate.display_name}`, `Reassign to ${candidate.display_name}`, `改派給 ${candidate.display_name}`)}</h4></div>
            <button type="button" aria-label={pickLocale(locale, '关闭改派预览', 'Close reassignment preview', '關閉改派預覽')} onClick={() => setCandidate(null)}><X aria-hidden="true" /></button>
          </header>
          <ul>
            <li>{pickLocale(locale, `取消当前尝试 ${active.attempt_number}`, `Cancel current Attempt ${active.attempt_number}`, `取消目前嘗試 ${active.attempt_number}`)}</li>
            <li>{pickLocale(locale, `创建尝试 ${preview.next_attempt_number}`, `Create Attempt ${preview.next_attempt_number}`, `建立嘗試 ${preview.next_attempt_number}`)}</li>
            <li>{pickLocale(locale, '保留 Work 与 Step 身份及全部历史', 'Preserve Work and Step identity with full history', '保留 Work 與 Step 身份及全部歷史')}</li>
            <li>{pickLocale(locale, '使用已由目标 Runtime 确认的交接摘要', 'Use the Handoff acknowledged by the target Runtime', '使用已由目標 Runtime 確認的交接摘要')}</li>
          </ul>
          <div className="work-os-reassign-preview__target"><strong>{candidate.worker_id}</strong><span>{candidate.runtime_id} · g{candidate.runtime_generation}</span></div>
          {orchestration.reassignError ? <p role="alert">{pickLocale(locale, '改派未执行。分配状态可能已变化，请重新载入后再试。', 'Reassignment was not applied. The assignment may have changed; reload and try again.', '改派未執行。分配狀態可能已變更，請重新載入後再試。')}</p> : null}
          <footer>
            <button type="button" onClick={() => setCandidate(null)}>{pickLocale(locale, '返回', 'Back', '返回')}</button>
            <button
              type="button"
              disabled={orchestration.reassigningProfileId !== null}
              onClick={() => void orchestration.reassign(candidate).then(() => setCandidate(null)).catch(() => undefined)}
            >
              {orchestration.reassigningProfileId === candidate.profile_id ? pickLocale(locale, '正在改派…', 'Reassigning…', '正在改派…') : pickLocale(locale, '确认改派', 'Confirm reassignment', '確認改派')}
            </button>
          </footer>
        </div>
      ) : null}
    </div>
  );
}

function Inspector({ detail, step, locale, orchestration, readiness, showAssignment, assignmentWritable }: { detail: WorkTaskDetailV2; step: WorkStepV2 | null; locale: LocaleCode; orchestration: StepOrchestrationState; readiness: WorkRunReadinessV1 | null; showAssignment: boolean; assignmentWritable: boolean }) {
  if (!step) {
    return (
      <aside className="work-os-inspector work-os-state">
        <LayoutDashboard aria-hidden="true" />
        <strong>{pickLocale(locale, '选择一个步骤查看执行细节。', 'Select a Step to inspect execution details.', '選擇一個步驟查看執行細節。')}</strong>
      </aside>
    );
  }
  const attempts = detail.executions.filter((item) => item.step_id === step.step_id)
    .sort((left, right) => right.attempt_number - left.attempt_number);
  const checkpoints = detail.checkpoints.filter((item) => item.step_id === step.step_id);
  const handoffs = detail.handoffs.filter((item) => item.step_id === step.step_id);
  const evidence = detail.evidence.filter((item) => item.step_id === step.step_id);
  const stepReadiness = readiness?.steps.find((item) => item.step_id === step.step_id) ?? null;
  const blockingSteps = stepReadiness?.blocking_step_ids
    .map((stepId) => detail.steps.find((item) => item.step_id === stepId)?.title ?? stepId) ?? [];
  return (
    <aside className="work-os-inspector" aria-label={pickLocale(locale, '步骤检查器', 'Step inspector', '步驟檢查器')}>
      <header>
        <span>{workLabel(step.kind, locale)}</span>
        <h2>{step.title}</h2>
        <p>{step.objective_markdown}</p>
        {stepReadiness ? (
          <div className={`work-os-inspector__readiness is-${stepReadiness.status}`}>
            <strong>{readinessLabel(stepReadiness.status, locale)}</strong>
            {blockingSteps.length ? <span>{pickLocale(locale, `等待：${blockingSteps.join('、')}`, `Waiting for: ${blockingSteps.join(', ')}`, `等待：${blockingSteps.join('、')}`)}</span> : null}
            {!blockingSteps.length && stepReadiness.reason_codes.length ? <span>{assignmentReason(stepReadiness.reason_codes[0], locale)}</span> : null}
          </div>
        ) : null}
      </header>
      {showAssignment ? <section>
        <h3>{pickLocale(locale, '当前分配', 'Assignment', '目前分配')}</h3>
        <AssignmentControl detail={detail} orchestration={orchestration} locale={locale} writable={assignmentWritable} />
      </section> : null}
      <section>
        <h3>{pickLocale(locale, '执行尝试', 'Attempts', '執行嘗試')} <span>{attempts.length}</span></h3>
        {attempts.length ? attempts.map((attempt) => (
          <article className="work-os-inspector__attempt" key={attempt.execution_link_id}>
            <div><strong>{pickLocale(locale, `尝试 ${attempt.attempt_number}`, `Attempt ${attempt.attempt_number}`, `嘗試 ${attempt.attempt_number}`)}</strong><span>{attempt.link_reason.replaceAll('_', ' ')}</span></div>
            <p>{attempt.runtime_id ?? pickLocale(locale, 'Runtime 待连接', 'Runtime pending', 'Runtime 待連接')} {attempt.runtime_generation ? `· ${pickLocale(locale, '代', 'generation', '代')} ${attempt.runtime_generation}` : ''}</p>
            {attempt.session_id ? <small>{pickLocale(locale, '会话', 'Session', '工作階段')} · {attempt.session_id}</small> : null}
          </article>
        )) : <p className="work-os-inspector__empty">{pickLocale(locale, '尚未分配执行尝试。', 'No execution attempt is assigned yet.', '尚未分配執行嘗試。')}</p>}
      </section>
      {checkpoints.length ? (
        <section>
          <h3>{pickLocale(locale, '恢复点', 'Checkpoints', '恢復點')} <span>{checkpoints.length}</span></h3>
          {checkpoints.map((checkpoint) => (
            <article className="work-os-inspector__fact" key={checkpoint.checkpoint_id}>
              <strong>{checkpoint.summary_markdown}</strong><small>{shortHash(checkpoint.envelope_sha256)}</small>
            </article>
          ))}
        </section>
      ) : null}
      {handoffs.length ? (
        <section>
          <h3>{pickLocale(locale, '交接', 'Handoffs', '交接')} <span>{handoffs.length}</span></h3>
          {handoffs.map((handoff) => (
            <article className="work-os-inspector__fact" key={handoff.handoff_id}>
              <strong>{handoff.requested_role}</strong><small>{handoff.receipt_decision ?? pickLocale(locale, '等待接收', 'Awaiting receipt', '等待接收')}</small>
            </article>
          ))}
        </section>
      ) : null}
      {evidence.length ? (
        <section>
          <h3>{pickLocale(locale, '证据', 'Evidence', '證據')} <span>{evidence.length}</span></h3>
          {evidence.map((item) => <article className="work-os-inspector__fact" key={item.artifact_evidence_id}><strong>{item.title}</strong><small>{item.verification_state.replaceAll('_', ' ')}</small></article>)}
        </section>
      ) : null}
    </aside>
  );
}

function Overview({ spaceId, detail, selectedStepId, onSelectStep, locale, readiness, onOpenSession }: {
  spaceId: string;
  onOpenSession?: (sessionId: string) => void;
  detail: WorkTaskDetailV2;
  selectedStepId: string | null;
  onSelectStep: (stepId: string) => void;
  locale: LocaleCode;
  readiness: WorkRunReadinessV1 | null;
}) {
  const completed = detail.steps.filter((step) => step.execution_state === 'succeeded').length;
  const readinessByStep = new Map(readiness?.steps.map((item) => [item.step_id, item]) ?? []);
  return (
    <div className="work-os-overview">
      <section className="work-os-overview__brief">
        <span>{pickLocale(locale, '工作目标', 'Work objective', '工作目標')}</span>
        <p>{detail.task.brief_markdown || pickLocale(locale, '尚未补充工作目标。', 'No Work objective has been added yet.', '尚未補充工作目標。')}</p>
      </section>
      <section className="work-os-overview__progress">
        <header><span>{pickLocale(locale, '执行路径', 'Execution path', '執行路徑')}</span><strong>{completed}/{detail.steps.length}</strong></header>
        <div className="work-os-progress-track"><span style={{ width: `${detail.steps.length ? completed / detail.steps.length * 100 : 0}%` }} /></div>
        <ol>
          {orderSteps(detail.steps).map((step) => (
            <li key={step.step_id} className={step.step_id === selectedStepId ? 'is-selected' : ''}>
              <button type="button" onClick={() => onSelectStep(step.step_id)}>
                <span className={`work-os-step-dot tone-${stateTone(step.execution_state)}`} />
                <span><small>{workLabel(step.kind, locale)}</small><strong>{step.title}</strong></span>
                <span>{readinessByStep.has(step.step_id) ? readinessLabel(readinessByStep.get(step.step_id)!.status, locale) : workLabel(step.execution_state, locale)}</span>
              </button>
            </li>
          ))}
        </ol>
      </section>
      <TransparencyPanel key={[spaceId, detail.task.task_head_id, detail.task.current_run_id].join("/")} spaceId={spaceId} detail={detail} locale={locale} onOpenSession={onOpenSession} />
    </div>
  );
}

export function WorkOsShell({ spaceId, spaceName, userId = 'anonymous', locale, onOpenSessions, onOpenSession, compact: compactOverride, csrfToken, orchestrationEnabled = false, orchestrationWritable = false, agentPoolWritable = orchestrationWritable, workGraphWritable = false, canManageTeam = false, onBusyChange, requestedTaskHeadId, onTaskRequestOpened }: WorkOsShellProps) {
  const mutationRecovery = useMutationRecovery(spaceId, csrfToken);
  const [creatingSpaceId, setCreatingSpaceId] = useState<string | null>(null);
  const [showAgentPool, setShowAgentPool] = useState(false);
  const [showProjects, setShowProjects] = useState(false);
  const [showKnowledge, setShowKnowledge] = useState(false);
  const [showEnvironments, setShowEnvironments] = useState(false);
  const [showResourceAccess, setShowResourceAccess] = useState(false);
  const [resourceAccessBusy, setResourceAccessBusy] = useState(false);
  const [environmentBusy, setEnvironmentBusy] = useState(false);
  const [deliveryBusy, setDeliveryBusy] = useState(false);
  const [poolBusy, setPoolBusy] = useState(false);
  const [runBusy, setRunBusy] = useState(false);
  const [planBusy, setPlanBusy] = useState(false);
  const [planningTaskId, setPlanningTaskId] = useState<string | null>(null);
  useEffect(() => { setPlanningTaskId(null); }, [spaceId]);
  const navigationLocked = deliveryBusy || poolBusy || runBusy || planBusy || environmentBusy || resourceAccessBusy || mutationRecovery.pending;
  useEffect(() => { onBusyChange?.(navigationLocked); }, [navigationLocked, onBusyChange]);
  useEffect(() => () => { onBusyChange?.(false); }, [onBusyChange]);
  useEffect(() => {
    if (!navigationLocked) return;
    const guard = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ''; };
    window.addEventListener('beforeunload', guard);
    return () => window.removeEventListener('beforeunload', guard);
  }, [navigationLocked]);
  const [lens, setLens] = useState<WorkInboxLens>('my_work');
  const [query, setQuery] = useState('');
  const [state, setState] = useState<WorkInboxStateFilter>('all');
  const [projectId, setProjectId] = useState('');
  const [savedViews, setSavedViews] = useState<SavedWorkView[]>([]);
  const [view, setView] = useState<WorkView>('overview');
  const [selectedStepId, setSelectedStepId] = useState<string | null>(null);
  const [command, setCommand] = useState('');
  const [mobilePane, setMobilePane] = useState<'list' | 'detail'>('list');
  const liveData = useWorkOs({ spaceId, lens, freezeSelection: navigationLocked,
    ...(query ? { query } : {}), ...(state !== 'all' ? { state } : {}), ...(projectId ? { projectId } : {}) });
  const openedTaskRequest = useRef<string | null>(null);
  useEffect(() => {
    if (!requestedTaskHeadId) { openedTaskRequest.current = null; return; }
    const request = `${spaceId}:${requestedTaskHeadId}`;
    if (navigationLocked || openedTaskRequest.current === request) return;
    openedTaskRequest.current = request;
    liveData.retryInbox(requestedTaskHeadId);
    setMobilePane('detail'); setView('overview'); setShowAgentPool(false); setShowProjects(false); setShowKnowledge(false); setShowEnvironments(false); setShowResourceAccess(false);
    onTaskRequestOpened?.();
  }, [requestedTaskHeadId, spaceId, navigationLocked, liveData.retryInbox, onTaskRequestOpened]);
  const accessUnavailable = !liveData.detail && Boolean(liveData.retainedDetail);
  const data = { ...liveData, detail: liveData.detail ?? liveData.retainedDetail ?? null };
  const compact = useCompactLayout(compactOverride);
  useEffect(() => setSavedViews(readSavedWorkViews(spaceId, userId)), [spaceId, userId]);
  const contractOnly = Boolean(data.detail && !data.detail.steps.length
    && !data.detail.task.current_run_id && data.detail.task.execution_state === 'not_started');

  useEffect(() => {
    setSelectedStepId(data.detail?.steps[0]?.step_id ?? null);
    setCommand('');
  }, [data.detail?.task.task_head_id]);

  const selectedStep = data.detail?.steps.find((step) => step.step_id === selectedStepId) ?? null;
  const selectedRun = useMemo(() => {
    if (!data.detail) return null;
    return data.detail.runs.find((run) => run.run_id === data.detail?.task.current_run_id)
      ?? data.detail.runs.find((run) => run.state === 'active')
      ?? null;
  }, [data.detail]);
  const handleRunChanged = useCallback(() => {
    data.retryDetail();
    data.retryInbox();
  }, [data.retryDetail, data.retryInbox]);
  useEffect(() => { if (mutationRecovery.confirmedRevision) handleRunChanged(); }, [mutationRecovery.confirmedRevision, handleRunChanged]);
  const runOrchestration = useRunOrchestration({
    spaceId,
    run: selectedRun,
    csrfToken,
    enabled: orchestrationEnabled && !showProjects && !showKnowledge && !showAgentPool && !showEnvironments && !showResourceAccess,
    writable: orchestrationWritable && !mutationRecovery.pending && !accessUnavailable && !deliveryBusy && !poolBusy && !planBusy,
    onChanged: handleRunChanged,
    onBusyChange: setRunBusy,
  });
  const hasActiveSteps = Boolean(data.detail?.steps.some((step) => step.execution_state === 'running' || step.execution_state === 'queued'));
  useEffect(() => {
    if (!hasActiveSteps || navigationLocked || showProjects || showKnowledge || showAgentPool || showEnvironments || showResourceAccess) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'hidden') return;
      handleRunChanged(); runOrchestration.retry();
    }, 5000);
    return () => window.clearInterval(timer);
  }, [hasActiveSteps, navigationLocked, showProjects, showKnowledge, showAgentPool, showEnvironments, showResourceAccess, handleRunChanged, runOrchestration.retry]);
  const orchestration = useStepOrchestration({
    spaceId,
    stepId: orchestrationEnabled && !showProjects && !showKnowledge && !showAgentPool && !showEnvironments && !showResourceAccess ? selectedStepId : null,
    csrfToken,
    onReassigned: data.retryDetail,
  });
  const previewStepIds = useMemo(() => commandTargets(command, data.detail), [command, data.detail]);
  const openLens = (nextLens: WorkInboxLens) => {
    if (navigationLocked) return;
    setShowAgentPool(false);
    setShowProjects(false);
    setShowKnowledge(false);
    setShowEnvironments(false);
    setShowResourceAccess(false);
    setLens(nextLens);
    if (compact) setMobilePane('list');
  };

  const openProjects = () => { if (!navigationLocked) { setShowAgentPool(false); setShowKnowledge(false); setShowEnvironments(false); setShowResourceAccess(false); setShowProjects(true); } };
  const openKnowledge = () => { if (!navigationLocked) { setShowProjects(false); setShowAgentPool(false); setShowEnvironments(false); setShowResourceAccess(false); setShowKnowledge(true); } };
  const openAgentPool = () => { if (!navigationLocked) { setShowProjects(false); setShowKnowledge(false); setShowEnvironments(false); setShowResourceAccess(false); setShowAgentPool(true); } };
  const openEnvironments = () => { if (!navigationLocked) { setShowProjects(false); setShowKnowledge(false); setShowAgentPool(false); setShowResourceAccess(false); setShowEnvironments(true); } };
  const openResourceAccess = () => { if (!navigationLocked) { setShowProjects(false); setShowKnowledge(false); setShowAgentPool(false); setShowEnvironments(false); setShowResourceAccess(true); } };
  const applySavedView = (saved: SavedWorkView) => {
    if (navigationLocked) return;
    setShowAgentPool(false); setShowProjects(false); setShowKnowledge(false); setShowEnvironments(false); setShowResourceAccess(false);
    setLens(saved.lens); setQuery(saved.query); setState(saved.state); setProjectId(saved.projectId);
    if (compact) setMobilePane('list');
  };
  const saveCurrentView = (name: string) => {
    const next: SavedWorkView = { id: createSavedWorkViewId(), name: name.trim(), lens, query: query.trim(), state, projectId };
    setSavedViews((current) => {
      const updated = [next, ...current.filter((item) => item.name.toLocaleLowerCase() !== next.name.toLocaleLowerCase())].slice(0, savedWorkViewLimits.maxViews);
      writeSavedWorkViews(spaceId, updated, userId);
      return updated;
    });
  };
  const deleteSavedView = (id: string) => {
    setSavedViews((current) => {
      const updated = current.filter((item) => item.id !== id);
      writeSavedWorkViews(spaceId, updated, userId);
      return updated;
    });
  };
  const navigation = <Navigation locale={locale} lens={lens} counts={data.inbox?.counts} onLens={openLens} onOpenSessions={onOpenSessions}
    onOpenProjects={openProjects} projectsSelected={showProjects} onOpenKnowledge={openKnowledge} knowledgeSelected={showKnowledge}
    onOpenAgentPool={orchestrationEnabled ? openAgentPool : undefined} agentPoolSelected={showAgentPool && orchestrationEnabled}
    onOpenEnvironments={orchestrationEnabled ? openEnvironments : undefined} environmentsSelected={showEnvironments && orchestrationEnabled}
    onOpenResourceAccess={canManageTeam ? openResourceAccess : undefined} resourceAccessSelected={showResourceAccess} navigationLocked={navigationLocked} />;

  if (mutationRecovery.pending) {
    return <div className={`work-os-shell is-pool-view${compact ? ' is-compact' : ''}`}>
      {navigation}<main className="work-os-pool-main"><MutationRecoveryNotice recovery={mutationRecovery} locale={locale} /></main>
    </div>;
  }

  if (showResourceAccess) {
    return <div className={`work-os-shell is-pool-view${compact ? ' is-compact' : ''}`}>
      {navigation}<main className="work-os-pool-main"><ResourceAccessPanel key={spaceId} spaceId={spaceId} locale={locale}
        csrfToken={csrfToken} canManage={canManageTeam} onBusyChange={setResourceAccessBusy}
        onBack={() => { if (!navigationLocked) setShowResourceAccess(false); }} /></main>
    </div>;
  }

  if (showProjects) {
    return <div className={`work-os-shell is-pool-view${compact ? ' is-compact' : ''}`}>
      {navigation}
      <main className="work-os-pool-main"><ProjectPanel key={spaceId} spaceId={spaceId} locale={locale}
        onBack={() => { if (!navigationLocked) setShowProjects(false); }}
        onOpenWork={(taskHeadId, selectedProjectId) => {
          if (navigationLocked) return;
          setShowProjects(false);
          setProjectId(selectedProjectId);
          setQuery('');
          setState('all');
          setLens('team_queue');
          liveData.retryInbox(taskHeadId);
          setMobilePane('detail');
        }}
        onCreateWork={workGraphWritable && !navigationLocked ? () => { setShowProjects(false); setCreatingSpaceId(spaceId); } : undefined}
      /></main>
    </div>;
  }

  if (showKnowledge) {
    return <div className={`work-os-shell is-pool-view${compact ? ' is-compact' : ''}`}>
      {navigation}<main className="work-os-pool-main"><KnowledgePanel key={spaceId} spaceId={spaceId} locale={locale} onBack={() => { if (!navigationLocked) setShowKnowledge(false); }} /></main>
    </div>;
  }

  if (showEnvironments && orchestrationEnabled) {
    return <div className={`work-os-shell is-pool-view${compact ? ' is-compact' : ''}`}>
      {navigation}<main className="work-os-pool-main"><ExecutionEnvironmentsPanel key={spaceId} spaceId={spaceId} locale={locale}
        csrfToken={csrfToken} writable={workGraphWritable && orchestrationWritable} initialProjectId={data.detail?.task.project_id}
        onBusyChange={setEnvironmentBusy} onBack={() => { if (!navigationLocked) setShowEnvironments(false); }}
        onOpenAgentPool={openAgentPool} onOpenSessions={onOpenSessions} /></main>
    </div>;
  }

  if (showAgentPool && orchestrationEnabled) {
    return <div className={`work-os-shell is-pool-view${compact ? ' is-compact' : ''}`}>
      {navigation}
      <main className="work-os-pool-main">
        <AgentPoolPanel key={spaceId} spaceId={spaceId} locale={locale} csrfToken={csrfToken} enabled={orchestrationEnabled} writable={agentPoolWritable} canManageTeam={canManageTeam} onBusyChange={setPoolBusy} onBack={() => { if (!navigationLocked) setShowAgentPool(false); }} onOpenEnvironments={openEnvironments} />
      </main>
    </div>;
  }

  return (
    <div className={`work-os-shell${compact ? ' is-compact' : ''}${compact && mobilePane === 'list' ? ' is-mobile-list' : ''}${view === 'canvas' ? ' is-canvas-view' : ''}`}>
      {navigation}
      <WorkQueue locale={locale} lens={lens} data={accessUnavailable ? { ...data, inbox: null, detail: null } : data} compact={compact} navigationLocked={navigationLocked} query={query} onQuery={setQuery} state={state} onState={setState} projectId={projectId} onProject={setProjectId} savedViews={savedViews} onApplySavedView={applySavedView} onSaveView={saveCurrentView} onDeleteSavedView={deleteSavedView} onCreate={workGraphWritable && !navigationLocked ? () => setCreatingSpaceId(spaceId) : undefined} onOpenWork={() => setMobilePane('detail')} />
      {accessUnavailable ? <main className="work-os-main"><div className="work-os-detail-state" role="alert"><CircleAlert /><strong>{pickLocale(locale, '暂时无法访问这项工作，原操作仍待确认。', 'Work access is unavailable. The original action is still pending confirmation.', '暫時無法存取這項工作，原操作仍待確認。')}</strong><button type="button" disabled={liveData.detailLoading} onClick={data.retryDetail}>{pickLocale(locale, '重新检查访问权限', 'Recheck Work access', '重新檢查存取權限')}</button></div></main> : null}
      <main className="work-os-main" style={accessUnavailable ? { display: 'none' } : undefined}>
        <header className="work-os-topbar">
          {compact ? (
            <button
              className="work-os-mobile-back"
              type="button"
              disabled={navigationLocked}
              aria-label={pickLocale(locale, '返回工作列表', 'Back to Work list', '返回工作列表')}
              onClick={() => setMobilePane('list')}
            >
              <ArrowLeft aria-hidden="true" />
            </button>
          ) : null}
          <div>
            <BriefcaseBusiness aria-hidden="true" />
            <span>
              <h2>{pickLocale(locale, '任务控制台', 'Mission Control', '任務控制台')}</h2>
              <small>{pickLocale(locale, `空间 · ${spaceName}`, `Space · ${spaceName}`, `空間 · ${spaceName}`)}</small>
            </span>
          </div>
          {data.detail && data.detail.steps.length > 0 ? (
            <div className="work-os-command">
              <Network aria-hidden="true" />
              <input
                value={command}
                onChange={(event) => setCommand(event.target.value)}
                aria-label={pickLocale(locale, '指挥工作', 'Command Work', '指揮工作')}
                placeholder={pickLocale(locale, '例如：把测试改派给 OpenCode', 'For example: Reassign test to OpenCode', '例如：把測試改派給 OpenCode')}
              />
              <button type="button" disabled={!previewStepIds.length} onClick={() => setView('canvas')}>
                {pickLocale(locale, '查看影响', 'Review impact', '查看影響')}
              </button>
            </div>
          ) : null}
          {workGraphWritable && !compact ? <button type="button" disabled={navigationLocked} className="work-os-create-button" onClick={() => setCreatingSpaceId(spaceId)}><Plus aria-hidden="true" />{pickLocale(locale, '新建工作', 'Create Work', '建立工作')}</button> : null}
        </header>
        {command.trim() ? (
          <div className="work-os-command__status" role="status">
            {previewStepIds.length
              ? pickLocale(locale, `将高亮 ${previewStepIds.length} 个步骤。尚未进行任何更改。`, `${previewStepIds.length} Step will be highlighted. No changes have been made.`, `將醒目提示 ${previewStepIds.length} 個步驟。尚未進行任何變更。`)
              : pickLocale(locale, '没有匹配到步骤。请使用步骤名称或角色。', 'No Step matched. Use a Step name or role.', '沒有符合的步驟。請使用步驟名稱或角色。')}
          </div>
        ) : null}
        {data.detailLoading && !data.detail ? (
          <div className="work-os-detail-state" role="status"><RotateCcw className="is-spinning" /><strong>{pickLocale(locale, '正在载入工作图…', 'Loading the Work Graph…', '正在載入工作圖…')}</strong></div>
        ) : data.detailError && !data.detail ? (
          <div className="work-os-detail-state is-error" role="alert"><CircleAlert /><strong>{pickLocale(locale, '无法载入这项工作的详情。', 'This Work detail could not be loaded.', '無法載入這項工作的詳情。')}</strong><button type="button" onClick={data.retryDetail}>{pickLocale(locale, '重试', 'Try again', '重試')}</button></div>
        ) : data.detail ? (
          <>
            {data.detailError ? <div className="work-os-command__status" role="alert">{pickLocale(locale, '详情暂未刷新，恢复连接后再继续验收。', 'Details could not be refreshed. Reconnect before continuing review.', '詳情暫未重新整理，恢復連線後再繼續驗收。')} <button type="button" onClick={data.retryDetail}>{pickLocale(locale, '重新载入', 'Reload', '重新載入')}</button></div> : null}
            <section className="work-os-work-head">
              <div><span>{data.inbox?.items.find((item) => item.task_head_id === data.detail?.task.task_head_id)?.project_name ?? pickLocale(locale, '项目', 'Project', '項目')}</span><h1>{data.detail.task.title}</h1></div>
              <span className={`work-os-status tone-${stateTone(data.detail.task.attention_state || data.detail.task.execution_state)}`}>{attentionLabel(data.detail.task, locale)}</span>
            </section>
            {workGraphWritable && orchestrationEnabled && (!data.detail.task.current_run_id || selectedRun?.state === 'draft') ? <div className="work-os-plan-entry"><button type="button" disabled={navigationLocked || data.detailLoading || Boolean(data.detailError)} onClick={() => setPlanningTaskId(data.detail!.task.task_head_id)}>{selectedRun?.state === 'draft' ? pickLocale(locale, '确认返工计划', 'Confirm rework plan', '確認返工計畫') : pickLocale(locale, '建立执行计划', 'Create execution plan', '建立執行計畫')}</button></div> : null}
            {orchestrationEnabled && selectedRun?.state === 'active' ? <RunControlBar orchestration={runOrchestration} locale={locale} writable={orchestrationWritable && !deliveryBusy && !poolBusy && !planBusy && !data.detailLoading && !data.detailError} /> : null}
            <div className="work-os-tabs" role="tablist" aria-label={pickLocale(locale, '工作视图', 'Work views', '工作檢視')}>
              {(['overview', 'canvas', 'evidence'] as WorkView[]).map((item) => (
                <button key={item} type="button" role="tab" aria-selected={view === item} onClick={() => setView(item)}>
                  {item === 'overview' ? pickLocale(locale, '概览', 'Overview', '概覽') : item === 'canvas' ? pickLocale(locale, '画布', 'Canvas', '畫布') : pickLocale(locale, '证据', 'Evidence', '證據')}
                </button>
              ))}
            </div>
            <div className={`work-os-workspace${contractOnly ? ' is-contract-only' : ''}`}>
              <section className="work-os-stage">
                {view === 'overview' ? contractOnly ? <WorkContractSummary detail={data.detail} locale={locale} /> : <Overview spaceId={spaceId} onOpenSession={onOpenSession} detail={data.detail} selectedStepId={selectedStepId} onSelectStep={setSelectedStepId} locale={locale} readiness={runOrchestration.readiness} /> : null}
                {view === 'canvas' ? (
                  <Suspense fallback={<div className="work-os-detail-state"><span>{pickLocale(locale, '正在载入画布…', 'Loading canvas…', '正在載入畫布…')}</span></div>}>
                    <WorkCanvas detail={data.detail} locale={locale} selectedStepId={selectedStepId} previewStepIds={previewStepIds} readyStepIds={runOrchestration.readiness?.ready_step_ids ?? []} onSelectStep={setSelectedStepId} compact={compact} />
                  </Suspense>
                ) : null}
                <div hidden={view !== 'evidence'}><WorkDeliveryPanel key={`${spaceId}:${data.detail.task.task_head_id}`} detail={data.detail} spaceId={spaceId} locale={locale} csrfToken={csrfToken} writable={workGraphWritable && !accessUnavailable && !runBusy && !planBusy && !data.detailLoading && !data.detailError} onChanged={handleRunChanged} onBusyChange={setDeliveryBusy} /></div>
              </section>
              {!contractOnly ? <Inspector detail={data.detail} step={selectedStep} locale={locale} orchestration={orchestration} readiness={runOrchestration.readiness} showAssignment={orchestrationEnabled} assignmentWritable={orchestrationWritable && !navigationLocked && !data.detailLoading && !data.detailError} /> : null}
            </div>
          </>
        ) : workGraphWritable && data.inbox?.counts.team_queue === 0 ? (
          <div className="work-os-detail-state"><BriefcaseBusiness /><strong>{pickLocale(locale, '还没有工作', 'No Work yet', '還沒有工作')}</strong><span>{pickLocale(locale, '先填写项目、目标和验收条件。', 'Start with a project, objective and acceptance criteria.', '先填寫項目、目標和驗收條件。')}</span><button type="button" className="work-os-create-button" onClick={() => setCreatingSpaceId(spaceId)}>{pickLocale(locale, '开始创建', 'Get started', '開始建立')}</button></div>
        ) : (
          <div className="work-os-detail-state"><LayoutDashboard /><strong>{pickLocale(locale, '从队列中选择一项工作。', 'Select a Work item from the queue.', '從佇列中選擇一項工作。')}</strong><span>{pickLocale(locale, '目标、执行路径和证据会显示在这里。', 'Its objective, execution path, and evidence will appear here.', '目標、執行路徑和證據會顯示在這裡。')}</span></div>
        )}
      </main>
      {planningTaskId === data.detail?.task.task_head_id ? <ExecutionPlanDialog
        key={`${spaceId}:${planningTaskId}`} detail={data.detail} spaceId={spaceId} locale={locale} csrfToken={csrfToken}
        writable={workGraphWritable && !accessUnavailable && !deliveryBusy && !poolBusy && !runBusy && !data.detailLoading && !data.detailError}
        accessUnavailable={accessUnavailable}
        onBusyChange={setPlanBusy} onClose={() => setPlanningTaskId(null)} onReload={handleRunChanged}
        onSaved={() => { setPlanBusy(false); setPlanningTaskId(null); setView('overview'); handleRunChanged(); }}
      /> : null}
      {workGraphWritable && creatingSpaceId === spaceId ? <CreateWorkDialog
        key={spaceId} spaceId={spaceId} locale={locale} csrfToken={csrfToken}
        onClose={() => setCreatingSpaceId(null)}
        onCreated={(created) => {
          setCreatingSpaceId(null);
          setLens('my_work');
          setView('overview');
          setMobilePane('detail');
          data.retryInbox(created.task_head_id);
        }}
      /> : null}
    </div>
  );
}
