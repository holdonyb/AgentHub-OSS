import { useEffect, useMemo, useRef, useState } from 'react';
import { apiGet, apiPost, apiPut } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import { organizationRequest } from './organizationRecovery';
import type { AssistantWorkScope } from '../assistant/assistantTypes';

interface Followup {
  version: number;
  enabled: boolean;
  mode?: 'advisory' | 'bounded_replan';
  replan_authority?: 'read_workspace' | 'write_workspace';
  max_auto_turns?: number;
  events?: ('accepted' | 'blocked' | 'dependency_ready')[];
  auto_turns_used?: number;
  remaining_auto_turns?: number;
  limit_reached?: boolean;
  route?: { worker_id: string; backend: string; model: string };
  latest?: { state: string; answer?: string; error?: string };
}
interface Mandate { id: string; state: string; version: number; expires_at: string; project_ids: string[]; max_attempts: number; attempts_used: number; authority: string; followup?: Followup }
interface Runtime { profiles: { profile_id: string; name: string; provider: string; status: string; roles?: string[] }[]; mandates: Mandate[]; signals: { id: string; state: string; note: string }[] }
interface Props { objective: { id: string; title: string; version: number; criteria: string[]; project_ids: string[] }; responsibilities: { id: string; title: string; project_ids: string[] }[]; projects: { project_id: string; name: string }[]; spaceId: string; csrfToken: string; locale: LocaleCode; refresh: number; onChanged: () => void }

export function OrganizationExecution({ objective, responsibilities, projects, spaceId, userId, csrfToken, locale, refresh, onChanged, work, onDiscuss }: Props & { userId: string; onDiscuss?: (scope: AssistantWorkScope) => void; work: { task_head_id: string; task_version: number; projection_revision: number; current_run_id: string | null; superseded_by: string | null; title?: string }[] }) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [runtime, setRuntime] = useState<Runtime | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [project, setProject] = useState(objective.project_ids[0] ?? '');
  const [role, setRole] = useState('');
  const [profiles, setProfiles] = useState<string[]>([]);
  const [reviewer, setReviewer] = useState('');
  const [authority, setAuthority] = useState('read_workspace');
  const [mandateId, setMandateId] = useState('');
  const [brief, setBrief] = useState('');
  const [checks, setChecks] = useState<Record<string, string>>({});
  useEffect(() => setChecks({}), [objective.id, objective.version, mandateId]);
  const [attempts, setAttempts] = useState(6);
  const [dependency, setDependency] = useState('');
  const inFlight = useRef(false);
  const keys = useRef(new Map<string, string>());
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  const selectedMandate = runtime?.mandates.find((item) => item.id === mandateId);
  const selectedProfiles = runtime?.profiles.filter((item) => profiles.includes(item.profile_id)) ?? [];
  const readySelected = selectedProfiles.filter((item) => item.status === 'ready');
  const execRoles = authority === 'write_workspace' ? ['implementer'] : ['planner'];
  const activeReviewer = readySelected.some((item) => item.profile_id === reviewer) ? reviewer : '';
  const canSatisfyReview = (() => {
    if (readySelected.length < 2) return false;
    const hasRoleData = readySelected.every((item) => Array.isArray(item.roles));
    if (!hasRoleData) return true;
    const canExec = (item: Runtime['profiles'][number]) => (item.roles ?? []).some((r) => execRoles.includes(r));
    const canRev = (item: Runtime['profiles'][number]) => (item.roles ?? []).includes('reviewer');
    const canVerify = (item: Runtime['profiles'][number]) => (item.roles ?? []).includes('verifier');
    if (activeReviewer) {
      const dedicated = readySelected.find((item) => item.profile_id === activeReviewer);
      const nonReviewers = readySelected.filter((item) => item.profile_id !== activeReviewer);
      return Boolean(
        dedicated
        && canRev(dedicated)
        && nonReviewers.some(canExec)
        && (authority !== 'write_workspace' || nonReviewers.some(canVerify)),
      );
    }
    const reviewerIds = readySelected.filter(canRev).map((item) => item.profile_id);
    const executorIds = readySelected.filter(canExec).map((item) => item.profile_id);
    const hasPair = executorIds.some((executorId) => reviewerIds.some((reviewerId) => reviewerId !== executorId));
    return hasPair && (authority !== 'write_workspace' || readySelected.some(canVerify));
  })();
  useEffect(() => {
    const controller = new AbortController();
    void apiGet<Runtime>(`/api/organization/objectives/${objective.id}/runtime`, { ...options, signal: controller.signal }).then((value) => {
      if (!controller.signal.aborted) setRuntime(value);
    }).catch(() => { if (!controller.signal.aborted) { setRuntime(null); setError(t('无法读取执行资源。请刷新后重试。', 'Could not load execution resources. Refresh and retry.')); } });
    return () => controller.abort();
  }, [objective.id, options, refresh]);
  async function send(path: string, payload: object, done?: (result: { id: string }) => void) {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setError('');
    const signature = path + JSON.stringify(payload);
    try {
      const recovery = await organizationRequest(userId, spaceId, path, payload);
      const key = keys.current.get(signature) ?? recovery.requestKey; keys.current.set(signature, key);
      const method = path.endsWith('/followup') ? apiPut : apiPost;
      const result = await method<{ id: string }>('/api/organization' + path, { ...payload, request_key: key,
        ...(path.endsWith('/dispatch') ? { source_key: key } : {}) }, csrfToken, options);
      recovery.complete(); keys.current.delete(signature); done?.(result); onChanged();
    } catch (cause) { setError(cause instanceof Error ? cause.message : t('操作未完成，请检查当前权限与运行范围。', 'Could not complete this action. Check access and operating scope.')); }
    finally { inFlight.current = false; setBusy(false); }
  }
  return <section className="organization-execution"><h4>{t('安排执行', 'Arrange execution')}</h4>{error ? <p role="alert">{error}</p> : null}
    {!runtime ? <p role="status">{t('正在读取可用资源…', 'Loading resources…')}</p> : <><details><summary>{t('创建有范围的运行授权', 'Authorize scoped operation')}</summary>
      <fieldset disabled={busy}><label>{t('项目', 'Project')}<select value={project} onChange={(e) => setProject(e.target.value)}>{projects.filter((p) => objective.project_ids.includes(p.project_id)).map((p) => <option key={p.project_id} value={p.project_id}>{p.name}</option>)}</select></label>
      <label>{t('职责', 'Responsibility')}<select value={role} onChange={(e) => setRole(e.target.value)}><option value="">{t('请选择职责', 'Choose responsibility')}</option>{responsibilities.filter((r) => r.project_ids.includes(project)).map((r) => <option key={r.id} value={r.id}>{r.title}</option>)}</select></label>
      <label>{t('允许的操作', 'Allowed operations')}<select value={authority} onChange={(e) => setAuthority(e.target.value)}><option value="read_workspace">{t('研究与检查，只读工作区', 'Research and inspect, read-only')}</option><option value="write_workspace">{t('实现与验证，可修改工作区', 'Implement and verify, allow workspace changes')}</option></select></label>
      <fieldset><legend>{t('允许使用的执行者', 'Allowed executors')}</legend>{runtime.profiles.length ? runtime.profiles.map((p) => <label className="organization-project" key={p.profile_id}><input type="checkbox" checked={profiles.includes(p.profile_id)} onChange={(e) => setProfiles(e.target.checked ? [...profiles, p.profile_id] : profiles.filter((id) => id !== p.profile_id))} />{p.name} · {p.provider}</label>) : <p>{t('请先在 Agent Pool 中配置并授权执行者。', 'Configure and authorize executors in Agent Pool first.')}</p>}<small>{t('请选择至少两个执行者，让结果由另一位执行者审查。', 'Choose at least two executors so a different executor can review the result.')}</small></fieldset>
      <label>{t('专用审查者', 'Dedicated reviewer')}<select value={profiles.includes(reviewer) ? reviewer : ''} onChange={(e) => setReviewer(e.target.value)}>
        <option value="">{t('在已选配置中自动匹配', 'Match from selected profiles')}</option>
        {runtime.profiles.filter((p) => profiles.includes(p.profile_id) && p.status === 'ready' && p.roles?.includes('reviewer')).map((p) =>
          <option key={p.profile_id} value={p.profile_id}>{p.name} · {p.provider}</option>)}
      </select></label>
      <label>{t('总尝试次数上限', 'Maximum attempts')}<input type="number" min={1} max={100} value={attempts} onChange={(e) => setAttempts(Number(e.target.value))} /></label>
      <p>{t('授权有效期为一小时，单次执行最多十五分钟。模型来源继续遵循各执行者配置。', 'Authorization lasts one hour, with up to fifteen minutes per attempt. Each executor retains its configured model source.')}</p>
      {profiles.length >= 2 && !canSatisfyReview ? <p role="alert">{t('当前所选配置无法同时满足执行与独立审查，请补充具备审查或执行能力的配置。', 'The selected profiles cannot satisfy both execution and independent review. Add a reviewer or executor profile.')}</p> : null}
      <button disabled={!role || !canSatisfyReview || !Number.isInteger(attempts) || attempts < 1 || attempts > 100} onClick={() => void send(`/objectives/${objective.id}/mandates`, { expected_version: objective.version, responsibility_id: role, project_ids: [project], profile_ids: profiles, authority, max_attempts: attempts,
        ...(activeReviewer ? { review_profile_ids: [activeReviewer] } : {}) }, (result) => setMandateId(result.id))}>{t('保存运行授权', 'Save authorization')}</button></fieldset>
    </details>
    <label>{t('使用哪份运行授权', 'Operating authorization')}<select value={mandateId} onChange={(e) => setMandateId(e.target.value)}><option value="">{t('请选择授权', 'Choose authorization')}</option>{runtime.mandates.filter((m) => m.state === 'active').map((m) => <option key={m.id} value={m.id}>{projects.find((p) => p.project_id === m.project_ids[0])?.name ?? t('项目', 'Project')} · {m.attempts_used}/{m.max_attempts} · {m.authority === 'write_workspace' ? t('可修改', 'Write') : t('只读', 'Read-only')}</option>)}</select></label>
    <label>{t('先完成哪项工作', 'Prerequisite work')}<select value={dependency} onChange={(e) => setDependency(e.target.value)}><option value="">{t('可独立开始', 'Can start independently')}</option>{work.filter((w) => !w.superseded_by).map((w) => <option key={w.task_head_id} value={w.task_head_id}>{w.title ?? t('关联工作', 'Linked work')}</option>)}</select></label><label>{t('本次工作说明', 'Work instructions')}<textarea maxLength={8000} value={brief} onChange={(e) => setBrief(e.target.value)} /></label>
    {selectedMandate && objective.criteria.length ? <details className="work-checks">
      <summary>{t('逐项设置验收方式', 'Choose checks for each criterion')}</summary>
      <p>{t('自动验证需要已授权的验证节点，项目测试还需本机授权。提交后请保持工作区干净。', 'Automatic checks require an authorized verifier. Project tests need local approval. Keep the workspace clean after committing.')}</p>
      {objective.criteria.map((text, i) => <label key={i}>{text}
        <select disabled={busy} value={checks['criterion-' + (i + 1)] ?? ''} onChange={(event) => {
          const value = event.target.value;
          setChecks((current) => {
            const next = { ...current };
            if (value) next['criterion-' + (i + 1)] = value;
            else delete next['criterion-' + (i + 1)];
            return next;
          });
        }}>
          <option value="">{t('人工验收', 'Manual review')}</option>
          <option value="git_diff">{t('Git 差异格式', 'Git diff formatting')}</option>
          <option value="sensitive_paths">{t('敏感文件路径', 'Sensitive file paths')}</option>
          <option value="python_syntax">{t('Python 语法', 'Python syntax')}</option>
          {['pytest', 'unittest', 'npm_test', 'npm_build', 'npm_typecheck'].map((preset) =>
            <option key={preset} value={preset}>{preset.replace('npm_', 'npm run ')}</option>)}
        </select>
      </label>)}
    </details> : null}
    <div className="organization-actions">{onDiscuss ? <button disabled={busy || !mandateId} onClick={() => { const selected = runtime.mandates.find((m) => m.id === mandateId); if (selected) onDiscuss({ project_ids: selected.project_ids, authority: selected.authority as AssistantWorkScope['authority'], objective_id: objective.id, mandate_id: selected.id }); }}>{t('交给管家讨论或派工', 'Discuss or delegate with the assistant')}</button> : null}<button disabled={busy || !mandateId || !brief.trim()} onClick={() => { const selected = runtime.mandates.find((m) => m.id === mandateId); if (selected) void send(`/objectives/${objective.id}/dispatch`, { expected_version: objective.version, mandate_id: mandateId, project_id: selected.project_ids[0], title: objective.title, brief, acceptance: objective.criteria, ...(Object.keys(checks).length ? { verification_contract: checks } : {}), depends_on: work.filter((w) => w.task_head_id === dependency).map((w) => ({ task_head_id: w.task_head_id, version: w.task_version, projection_revision: w.projection_revision, run_id: w.current_run_id })), source_key: 'work:' + objective.id + ':' + brief }, () => setBrief('')); }}>{t('创建并执行工作', 'Create and execute work')}</button>{mandateId ? <button disabled={busy} onClick={() => { const selected = runtime.mandates.find((m) => m.id === mandateId); if (selected) void send(`/mandates/${mandateId}/revoke`, { expected_version: selected.version }, () => setMandateId('')); }}>{t('撤销这份授权', 'Revoke authorization')}</button> : null}</div>
    {selectedMandate?.followup ? <AcceptanceFollowup key={mandateId} followup={selectedMandate.followup} mandateAuthority={selectedMandate.authority} active={selectedMandate.state === 'active'} locale={locale} spaceId={spaceId} busy={busy}
      onChange={(value) => void send(`/mandates/${mandateId}/followup`, value)} /> : null}
    {runtime.signals.filter((s) => s.state === 'attention').map((s) => <p role="status" key={s.id}>{s.note === 'execution_needs_reconciliation'
      ? t('执行中断，结果需要核实。请查看原会话与文件状态；确认需要修改后，再发起返工。', 'Execution was interrupted and the outcome needs checking. Inspect the original session and files before requesting rework.')
      : s.note === 'repair_authority_needs_reconciliation'
        ? t('原运行授权需要核实，返工请求已保留。', 'Review the original run authorization. The rework request is retained.')
        : s.note === 'followup_limit'
          ? t('自动推进次数已用完，需要负责人查看进展并决定下一步。', 'Automatic follow-up limit reached. The owner needs to review progress and decide the next step.')
          : t('修复次数已用完，需要负责人决定下一步。', 'Repair limit reached. The owner needs to decide what happens next.')}</p>)}
    </>}
  </section>;
}

function AcceptanceFollowup({ followup, mandateAuthority, active, spaceId, locale, busy, onChange }: {
  followup: Followup; mandateAuthority: string; active: boolean; spaceId: string; locale: LocaleCode; busy: boolean;
  onChange(value: {
    enabled: boolean; expected_version: number; worker_id?: string; backend?: string; model?: string;
    mode?: 'advisory' | 'bounded_replan'; replan_authority?: 'read_workspace' | 'write_workspace';
    max_auto_turns?: number; events?: ('accepted' | 'blocked' | 'dependency_ready')[];
  }): void;
}) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [open, setOpen] = useState(false);
  const [routes, setRoutes] = useState<{ worker_id: string; worker_name: string; backend: string; supported: boolean; status: string }[] | null>(null);
  const [routeId, setRouteId] = useState('');
  const [model, setModel] = useState('');
  const [mode, setMode] = useState<'advisory' | 'bounded_replan'>(followup.mode ?? 'advisory');
  const [replanAuthority, setReplanAuthority] = useState<'read_workspace' | 'write_workspace'>(followup.replan_authority ?? 'read_workspace');
  const [maxAutoTurns, setMaxAutoTurns] = useState(followup.max_auto_turns ?? 3);
  const [includeBlocked, setIncludeBlocked] = useState(Boolean(followup.events?.includes('blocked')));
  const [includeDependencyReady, setIncludeDependencyReady] = useState(Boolean(followup.events?.includes('dependency_ready')));
  const [error, setError] = useState(false);
  useEffect(() => {
    if (!open || followup.enabled) return;
    const controller = new AbortController();
    void apiGet<{ items: NonNullable<typeof routes> }>('/api/assistant/runtimes', {
      headers: { 'X-AgentHub-Space': spaceId }, signal: controller.signal,
    }).then((value) => { if (!controller.signal.aborted) { setRoutes(value.items.filter((route) => route.supported)); setError(false); } })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [open, followup.enabled, spaceId]);
  const route = routes?.find((item) => routeId === `${item.worker_id}:${item.backend}`);
  const latest = followup.latest;
  const activeMode = followup.mode ?? 'advisory';
  const events: ('accepted' | 'blocked' | 'dependency_ready')[] = [
    'accepted',
    ...(includeBlocked ? ['blocked' as const] : []),
    ...(includeDependencyReady ? ['dependency_ready' as const] : []),
  ];
  return <details className="organization-card" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>{t('验收与阻塞自动跟进', 'Automatic follow-up')} · {followup.enabled ? (activeMode === 'bounded_replan' ? t('有界推进已开启', 'Bounded replan on') : t('回顾建议已开启', 'Advisory on')) : t('已关闭', 'Off')}</summary>
    <p>{t('开启后，工作验收、受阻或依赖就绪时，管家用指定模型读取当前目标进展；默认仅生成建议，也可按次数上限在授权范围内推进下一阶段。推理计入此授权的尝试上限。', 'When new work is accepted, blocked, or unblocked by dependencies, the selected model reviews objective progress. Advisory mode only suggests next steps; bounded replanning may create scoped follow-up work within limits.')}</p>
    {followup.enabled ? <>
      {followup.route ? <p>{followup.route.worker_id} · {followup.route.model || followup.route.backend} · {t('已自动跟进', 'Auto turns')} {followup.auto_turns_used ?? 0}/{followup.max_auto_turns ?? 3}</p> : null}
      {followup.limit_reached ? <p role="status">{t('自动跟进次数已达上限，请查看进展并决定下一步。', 'Automatic follow-up limit reached. Review progress and decide the next step.')}</p> : null}
      {!latest && !followup.limit_reached ? <p role="status">{t('等待新的验收、阻塞或依赖就绪事件。', 'Waiting for the next accepted, blocked, or dependency-ready event.')}</p> : null}
      {latest ? <p role="status">{latest.answer || latest.error || (latest.state === 'processing'
        ? t('正在跟进最新进展…', 'Reviewing latest progress…')
        : latest.state === 'unavailable'
          ? t('原跟进涉及的项目或来源权限已变更，内容已隐藏。', 'Source access changed; previous follow-up content is hidden.')
          : t('跟进已停止或依据已变化。', 'Follow-up stopped or its evidence changed.'))}</p> : null}
      <button disabled={busy} onClick={() => onChange({ enabled: false, expected_version: followup.version })}>{t('关闭自动跟进', 'Turn off follow-up')}</button>
    </> : <>
      <label>{t('跟进模式', 'Follow-up mode')}<select value={mode} onChange={(event) => setMode(event.target.value as 'advisory' | 'bounded_replan')}>
        <option value="advisory">{t('仅生成回顾建议', 'Advisory review only')}</option>
        <option value="bounded_replan">{t('授权范围内有界自动推进', 'Bounded replanning within authorization')}</option>
      </select></label>
      {mode === 'bounded_replan' ? <label>{t('自动推进权限上限', 'Replan authority ceiling')}<select value={mandateAuthority === 'write_workspace' ? replanAuthority : 'read_workspace'} onChange={(event) => setReplanAuthority(event.target.value as 'read_workspace' | 'write_workspace')}>
        <option value="read_workspace">{t('仅创建只读研究与核查任务', 'Read-only research and checks only')}</option>
        {mandateAuthority === 'write_workspace' ? <option value="write_workspace">{t('允许创建可修改工作区的任务', 'Allow workspace-modifying tasks')}</option> : null}
      </select></label> : null}
      <label className="organization-project"><input type="checkbox" checked={includeBlocked} onChange={(event) => setIncludeBlocked(event.target.checked)} />{t('工作受阻或修复达上限时也触发', 'Also trigger when work is blocked or hits repair limit')}</label>
      <label className="organization-project"><input type="checkbox" checked={includeDependencyReady} onChange={(event) => setIncludeDependencyReady(event.target.checked)} />{t('上游依赖验收就绪时也触发', 'Also trigger when upstream dependencies become ready')}</label>
      <label>{t('自动跟进次数上限', 'Maximum automatic turns')}<input type="number" min={1} max={20} value={maxAutoTurns} onChange={(event) => setMaxAutoTurns(Number(event.target.value))} /></label>
      <label>{t('模型来源', 'Model source')}<select value={routeId} onChange={(event) => setRouteId(event.target.value)}>
        <option value="">{t('选择运行电脑与执行端', 'Choose a computer and runtime')}</option>
        {routes?.map((item) => <option key={`${item.worker_id}:${item.backend}`} value={`${item.worker_id}:${item.backend}`}>
          {item.worker_name} · {item.backend}{item.status === 'online' ? '' : t(' · 离线', ' · Offline')}
        </option>)}
      </select></label>
      {open && routes === null && !error ? <p role="status">{t('正在读取可用模型来源…', 'Loading model sources…')}</p> : null}
      {error ? <p role="alert">{t('无法读取模型来源。请关闭后重开。', 'Model sources are unavailable. Close and reopen to retry.')}</p> : null}
      {routes?.length === 0 ? <p>{t('当前没有可用的原生模型来源。', 'No native model sources are available.')}</p> : null}
      <label>{t('模型名称（可选）', 'Model name (optional)')}<input value={model} maxLength={160} onChange={(event) => setModel(event.target.value)} /></label>
      <button disabled={busy || !active || !route || !Number.isInteger(maxAutoTurns) || maxAutoTurns < 1 || maxAutoTurns > 20 || !/^[A-Za-z0-9._:/-]*$/.test(model.trim())} onClick={() => {
        if (route) onChange({
          enabled: true, expected_version: followup.version, worker_id: route.worker_id, backend: route.backend,
          model: model.trim(), mode, replan_authority: mandateAuthority === 'write_workspace' ? replanAuthority : 'read_workspace',
          max_auto_turns: maxAutoTurns, events,
        });
      }}>{t('开启自动跟进', 'Enable automatic follow-up')}</button>
    </>}
  </details>;
}
