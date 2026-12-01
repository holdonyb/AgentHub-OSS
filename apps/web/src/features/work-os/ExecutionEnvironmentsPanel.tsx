import { useEffect, useRef, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import type { WorkProjectV2 } from '@agenthub/protocol';
import { ArrowLeft, CheckCircle2, MonitorCog, RefreshCw } from 'lucide-react';
import { apiGet, apiPost } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import './agent-pool.css';
import './execution-environments.css';

export interface ExecutionEnvironment {
  session_id: string;
  title: string;
  worker_id: string;
  worker_name: string;
  backend: string;
  workspace_root: string;
  ready: boolean;
  reason: string | null;
  binding_id: string | null;
  runtime_id: string | null;
}
export interface PreparationJob {
  job_id: string;
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled';
  session_id: string;
  worker_id: string;
}
export interface ExecutionEnvironments {
  schema: 'work-graph.execution-environments.v1';
  items: ExecutionEnvironment[];
  pending_jobs: PreparationJob[];
}
interface PreparationResult extends PreparationJob { schema: 'work-graph.execution-preparation.v1' }
interface Props {
  spaceId: string;
  locale: LocaleCode;
  csrfToken?: string;
  writable: boolean;
  initialProjectId?: string;
  onBack: () => void;
  onOpenSessions?: () => void;
  onOpenAgentPool?: () => void;
  onBusyChange?: (busy: boolean) => void;
}
type Envelope = { path: string; workerId: string; body: { mutation_id: string; session_id: string } };
const options = (spaceId: string, signal?: AbortSignal) => ({ headers: { 'X-AgentHub-Space': spaceId }, signal });
const activeJob = (job: PreparationJob) => job.status === 'queued' || job.status === 'running';

export function ExecutionEnvironmentsPanel(props: Props) {
  return <EnvironmentContent key={props.spaceId} {...props} />;
}

function EnvironmentContent({ spaceId, locale, csrfToken, writable, initialProjectId, onBack, onOpenSessions, onOpenAgentPool, onBusyChange }: Props) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const [projects, setProjects] = useState<WorkProjectV2[]>([]);
  const [projectId, setProjectId] = useState('');
  const [sessionId, setSessionId] = useState('');
  const [environments, setEnvironments] = useState<ExecutionEnvironments | null>(null);
  const [job, setJob] = useState<PreparationJob | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [accessDenied, setAccessDenied] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const [mutationError, setMutationError] = useState(false);
  const [reload, setReload] = useState(0);
  const [projectReload, setProjectReload] = useState(0);
  const pending = useRef<Envelope | null>(null);
  const submitting = useRef(false);
  const lifecycle = useRef(0);
  const busyCallback = useRef(onBusyChange);
  const locked = saving || uncertain;
  const selected = environments?.items.find((item) => item.session_id === sessionId);
  const currentJob = environments?.pending_jobs.find((item) => item.job_id === job?.job_id)
    ?? environments?.pending_jobs.find((item) => item.session_id === sessionId && activeJob(item)) ?? job;
  const preparing = Boolean(currentJob && activeJob(currentJob));

  useEffect(() => {
    const generation = ++lifecycle.current;
    return () => { if (lifecycle.current === generation) ++lifecycle.current; };
  }, []);
  useEffect(() => { busyCallback.current = onBusyChange; onBusyChange?.(locked); }, [locked, onBusyChange]);
  useEffect(() => () => busyCallback.current?.(false), []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadError(false);
    apiGet<{ items: WorkProjectV2[] }>('/api/work-graph/v2/projects', options(spaceId, controller.signal)).then((result) => {
      if (controller.signal.aborted) return;
      const active = result.items.filter((item) => !item.archived);
      setProjects(active);
      setProjectId((current) => pending.current || active.some((item) => item.project_id === current) ? current
        : active.find((item) => item.project_id === initialProjectId)?.project_id ?? active[0]?.project_id ?? '');
      setAccessDenied(false);
    }).catch((cause) => {
      if (controller.signal.aborted) return;
      setLoadError(true);
      if (cause instanceof AgentHubApiError && [401, 403, 404].includes(cause.status)) {
        setAccessDenied(true); setProjects([]); setEnvironments(null);
      }
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [spaceId, initialProjectId, projectReload]);

  useEffect(() => {
    if (!projectId) return;
    const controller = new AbortController();
    setLoading(true);
    setLoadError(false);
    apiGet<ExecutionEnvironments>(`/api/work-graph/v2/projects/${encodeURIComponent(projectId)}/execution-environments`, options(spaceId, controller.signal)).then((result) => {
      if (controller.signal.aborted) return;
      if (result.schema !== 'work-graph.execution-environments.v1' || !Array.isArray(result.items) || !Array.isArray(result.pending_jobs)) throw new Error('Invalid environment response');
      setEnvironments(result);
      if (!pending.current) setSessionId((current) => result.items.some((item) => item.session_id === current) ? current : result.items[0]?.session_id ?? '');
      setAccessDenied(false);
    }).catch((cause) => {
      if (controller.signal.aborted) return;
      setLoadError(true);
      if (cause instanceof AgentHubApiError && [401, 403, 404].includes(cause.status)) {
        setAccessDenied(true); setEnvironments(null);
      }
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [projectId, spaceId, reload]);

  useEffect(() => {
    if (!projectId || accessDenied || saving) return;
    const timer = window.setInterval(() => { if (document.visibilityState !== 'hidden') setReload((value) => value + 1); }, 5000);
    return () => window.clearInterval(timer);
  }, [projectId, accessDenied, saving]);

  const prepare = async () => {
    if (submitting.current || accessDenied || !writable || loading || loadError) return;
    if (!pending.current && (!selected || selected.ready || preparing)) return;
    const request = pending.current ?? { path: `/api/work-graph/v2/projects/${encodeURIComponent(projectId)}/execution-environments/prepare`,
      workerId: selected!.worker_id,
      body: { mutation_id: `web-environment-${crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, '0')).join('')}`, session_id: sessionId } };
    const generation = lifecycle.current;
    const wasUncertain = uncertain;
    pending.current = request;
    submitting.current = true;
    setSaving(true);
    setMutationError(false);
    try {
      const result = await apiPost<PreparationResult>(request.path, request.body, csrfToken, options(spaceId));
      if (lifecycle.current !== generation) return;
      if (result.schema !== 'work-graph.execution-preparation.v1' || result.session_id !== request.body.session_id || !result.job_id
        || result.worker_id !== request.workerId || !['queued', 'running', 'succeeded', 'failed', 'cancelled'].includes(result.status)) throw new Error('Unconfirmed preparation response');
      pending.current = null;
      setUncertain(false);
      setJob(result);
      setReload((value) => value + 1);
    } catch (cause) {
      if (lifecycle.current !== generation) return;
      const denied = cause instanceof AgentHubApiError && [401, 403, 404].includes(cause.status);
      const definitive = cause instanceof AgentHubApiError && cause.status >= 400 && cause.status < 500 && cause.status !== 408 && !(wasUncertain && denied);
      if (definitive) { pending.current = null; setUncertain(false); setReload((value) => value + 1); }
      else setUncertain(true);
      setMutationError(true);
      if (denied) { setAccessDenied(true); setEnvironments(null); }
    } finally {
      if (lifecycle.current === generation) { submitting.current = false; setSaving(false); }
    }
  };

  const reason = (value: string | null) => {
    if (value === 'worker_offline') return t('机器离线，请启动机器上的 Worker 后刷新。', 'Worker is offline. Start it on the machine, then refresh.', '機器離線，請啟動機器上的 Worker 後重新整理。');
    if (value === 'worker_controls_unsupported' || value === 'worker_upgrade_required') return t('请先更新这台机器上的 Worker。', 'Update the Worker on this machine first.', '請先更新這台機器上的 Worker。');
    if (value === 'provider_controls_unsupported' || value === 'provider_unsupported') return t('此工具暂不支持任务执行，请选择 Codex 或 Claude Code 会话。', 'Choose a Codex or Claude Code session for Work execution.', '此工具暫不支援任務執行，請選擇 Codex 或 Claude Code 工作階段。');
    if (value === 'worker_busy' || value === 'session_busy') return t('会话正在执行其他操作，请稍后再试。', 'This session is busy. Try again after its current operation.', '工作階段正在執行其他操作，請稍後再試。');
    return t('准备环境后，会检查项目目录并连接此会话。', 'Preparing checks the project directory and connects this session.', '準備環境後，會檢查項目目錄並連線此工作階段。');
  };
  const refresh = () => { if (!projects.length && !pending.current) setProjectReload((value) => value + 1); setReload((value) => value + 1); };
  const status = (value: PreparationJob['status']) => ({ queued: t('等待机器领取', 'Waiting for Worker', '等待機器領取'),
    running: t('正在准备环境', 'Preparing environment', '正在準備環境'), succeeded: t('环境检查已完成', 'Environment checks completed', '環境檢查已完成'),
    failed: t('准备失败，请检查机器和会话后重试。', 'Preparation failed. Check the machine and session, then try again.', '準備失敗，請檢查機器和工作階段後重試。'),
    cancelled: t('准备已取消', 'Preparation cancelled', '準備已取消') }[value]);

  return <section className="agent-pool-panel execution-environments" aria-labelledby="execution-environments-title">
    <header className="agent-pool-header"><div>
      <button type="button" className="agent-pool-back" disabled={locked} onClick={onBack}><ArrowLeft aria-hidden="true" />{t('返回工作', 'Back to Work', '返回工作')}</button>
      <h2 id="execution-environments-title"><MonitorCog aria-hidden="true" />{t('执行环境', 'Execution environments', '執行環境')}</h2>
      <p>{t('为项目选择一台机器上的会话。环境准备就绪后，再到 Agent 池配置执行角色与项目授权。', 'Select a session on a connected machine for this project. Once the environment is ready, configure roles and project access in Agent Pool.', '為項目選擇一台機器上的工作階段。環境準備就緒後，再到 Agent 池設定執行角色與項目授權。')}</p>
    </div><button type="button" aria-label={t('刷新执行环境', 'Refresh environments', '重新整理執行環境')} disabled={saving || loading} onClick={refresh}><RefreshCw aria-hidden="true" /></button></header>
    {!writable ? <p className="agent-pool-notice">{t('当前为只读模式。请联系项目管理员准备执行环境。', 'Read-only mode. Ask a project administrator to prepare an environment.', '目前為唯讀模式。請聯絡項目管理員準備執行環境。')}</p> : null}
    {loadError || accessDenied ? <p role="alert" className="agent-pool-error">{t('无法读取执行环境。请检查登录状态和项目权限，再刷新。', 'Environments could not be loaded. Check your sign-in and project access, then refresh.', '無法讀取執行環境。請檢查登入狀態和項目權限，再重新整理。')}</p> : null}
    {mutationError ? <p role="alert" className="agent-pool-error">{uncertain
      ? t('准备请求的结果尚未确认。恢复连接后，请重试同一次操作。', 'The preparation result is unconfirmed. Restore access and retry the same action.', '準備請求的結果尚未確認。恢復連線後，請重試同一次操作。')
      : t('未能准备环境。请刷新并检查机器、会话和项目权限后重试。', 'The environment could not be prepared. Refresh and check the machine, session and project access.', '未能準備環境。請重新整理並檢查機器、工作階段和項目權限後重試。')}</p> : null}
    {uncertain ? <button type="button" disabled={saving || loading || accessDenied || loadError || !writable} onClick={() => { void prepare(); }}>{t('重试同一次操作', 'Retry same action', '重試同一次操作')}</button> : null}
    {saving ? <p role="status">{t('正在提交准备请求…', 'Submitting preparation…', '正在提交準備請求…')}</p> : null}
    {loading && !environments ? <p role="status">{t('正在载入执行环境…', 'Loading environments…', '正在載入執行環境…')}</p> : null}
    {!accessDenied ? <>
      {projects.length ? <div className="agent-pool-form"><div className="agent-pool-fields">
        <label>{t('项目', 'Project', '項目')}<select value={projectId} disabled={locked} onChange={(event) => { setProjectId(event.target.value); setSessionId(''); setEnvironments(null); setJob(null); setMutationError(false); }}>
          {projects.map((item) => <option key={item.project_id} value={item.project_id}>{item.name}</option>)}
        </select></label>
        {environments?.items.length ? <label>{t('运行会话', 'Execution session', '執行工作階段')}<select value={sessionId} disabled={locked} onChange={(event) => { setSessionId(event.target.value); setJob(null); setMutationError(false); }}>
          {environments.items.map((item) => <option key={item.session_id} value={item.session_id}>{item.title || item.backend} · {item.worker_name || item.worker_id}</option>)}
        </select></label> : null}
      </div>
      {selected ? <article className="agent-pool-card">
        <h3>{selected.title || selected.backend}</h3>
        <dl><div><dt>{t('机器', 'Machine', '機器')}</dt><dd>{selected.worker_name || selected.worker_id}</dd></div>
          <div><dt>{t('运行工具', 'Runtime', '執行工具')}</dt><dd>{selected.backend}</dd></div>
          <div><dt>{t('项目目录', 'Project directory', '項目目錄')}</dt><dd>{selected.workspace_root}</dd></div></dl>
        {selected.ready ? <p className="execution-environment-ready"><CheckCircle2 aria-hidden="true" />{t('环境已就绪', 'Environment ready', '環境已就緒')}</p> : <p>{reason(selected.reason)}</p>}
        {currentJob ? <p role="status">{status(currentJob.status)}</p> : null}
        {writable && !selected.ready ? <button type="button" className="is-primary" disabled={locked || loading || loadError || preparing} onClick={() => { void prepare(); }}>{preparing ? t('正在准备…', 'Preparing…', '正在準備…') : t('准备执行环境', 'Prepare environment', '準備執行環境')}</button> : null}
        {selected.ready && onOpenAgentPool ? <button type="button" disabled={locked} onClick={onOpenAgentPool}>{t('配置 Agent 与授权', 'Configure Agent access', '設定 Agent 與授權')}</button> : null}
      </article> : !loading && !loadError ? <p>{t('没有发现可接入的会话。请先连接机器，并在项目目录中打开 Codex 或 Claude Code 会话。', 'No sessions were found. Connect a machine and open a Codex or Claude Code session in the project directory.', '沒有發現可接入的工作階段。請先連線機器，並在項目目錄中開啟 Codex 或 Claude Code 工作階段。')}</p> : null}
      </div> : !loading && !loadError ? <p>{t('请先创建一项工作及其项目，再准备执行环境。', 'Create a Work item and its project before preparing an environment.', '請先建立一項工作及其項目，再準備執行環境。')}</p> : null}
      {onOpenSessions ? <button type="button" disabled={locked} onClick={onOpenSessions}>{t('查看机器与会话', 'Open machines and sessions', '檢視機器與工作階段')}</button> : null}
    </> : null}
  </section>;
}
