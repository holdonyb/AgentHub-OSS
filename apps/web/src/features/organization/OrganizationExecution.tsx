import { useEffect, useMemo, useRef, useState } from 'react';
import { apiGet, apiPost, apiPut } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import { organizationRequest } from './organizationRecovery';
import type { AssistantWorkScope } from '../assistant/assistantTypes';

interface Followup { version: number; enabled: boolean; route?: { worker_id: string; backend: string; model: string }; latest?: { state: string; answer?: string; error?: string } }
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
  const [attempts, setAttempts] = useState(6);
  const [dependency, setDependency] = useState('');
  const inFlight = useRef(false);
  const keys = useRef(new Map<string, string>());
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  const selectedMandate = runtime?.mandates.find((item) => item.id === mandateId);
  const selectedProfiles = runtime?.profiles.filter((item) => profiles.includes(item.profile_id)) ?? [];
  const readySelected = selectedProfiles.filter((item) => item.status === 'ready');
  const execRoles = authority === 'write_workspace' ? ['implementer'] : ['planner'];
  const activeReviewer = profiles.includes(reviewer) ? reviewer : '';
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
    <div className="organization-actions">{onDiscuss ? <button disabled={busy || !mandateId} onClick={() => { const selected = runtime.mandates.find((m) => m.id === mandateId); if (selected) onDiscuss({ project_ids: selected.project_ids, authority: selected.authority as AssistantWorkScope['authority'], objective_id: objective.id, mandate_id: selected.id }); }}>{t('交给管家讨论或派工', 'Discuss or delegate with the assistant')}</button> : null}<button disabled={busy || !mandateId || !brief.trim()} onClick={() => { const selected = runtime.mandates.find((m) => m.id === mandateId); if (selected) void send(`/objectives/${objective.id}/dispatch`, { expected_version: objective.version, mandate_id: mandateId, project_id: selected.project_ids[0], title: objective.title, brief, acceptance: objective.criteria, depends_on: work.filter((w) => w.task_head_id === dependency).map((w) => ({ task_head_id: w.task_head_id, version: w.task_version, projection_revision: w.projection_revision, run_id: w.current_run_id })), source_key: 'work:' + objective.id + ':' + brief }, () => setBrief('')); }}>{t('创建并执行工作', 'Create and execute work')}</button>{mandateId ? <button disabled={busy} onClick={() => { const selected = runtime.mandates.find((m) => m.id === mandateId); if (selected) void send(`/mandates/${mandateId}/revoke`, { expected_version: selected.version }, () => setMandateId('')); }}>{t('撤销这份授权', 'Revoke authorization')}</button> : null}</div>
    {selectedMandate?.followup ? <AcceptanceFollowup key={mandateId} followup={selectedMandate.followup} active={selectedMandate.state === 'active'} locale={locale} spaceId={spaceId} busy={busy}
      onChange={(value) => void send(`/mandates/${mandateId}/followup`, value)} /> : null}
    {runtime.signals.filter((s) => s.state === 'attention').map((s) => <p role="status" key={s.id}>{s.note === 'execution_needs_reconciliation'
      ? t('执行中断，结果需要核实。请查看原会话与文件状态；确认需要修改后，再发起返工。', 'Execution was interrupted and the outcome needs checking. Inspect the original session and files before requesting rework.')
      : s.note === 'repair_authority_needs_reconciliation'
        ? t('原运行授权需要核实，返工请求已保留。', 'Review the original run authorization. The rework request is retained.')
        : t('修复次数已用完，需要负责人决定下一步。', 'Repair limit reached. The owner needs to decide what happens next.')}</p>)}
    </>}
  </section>;
}

function AcceptanceFollowup({ followup, active, spaceId, locale, busy, onChange }: {
  followup: Followup; active: boolean; spaceId: string; locale: LocaleCode; busy: boolean;
  onChange(value: { enabled: boolean; expected_version: number; worker_id?: string; backend?: string; model?: string }): void;
}) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [open, setOpen] = useState(false);
  const [routes, setRoutes] = useState<{ worker_id: string; worker_name: string; backend: string; supported: boolean; status: string }[] | null>(null);
  const [routeId, setRouteId] = useState('');
  const [model, setModel] = useState('');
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
  return <details className="organization-card" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>{t('验收后回顾', 'Review after acceptance')} · {followup.enabled ? t('已开启', 'On') : t('已关闭', 'Off')}</summary>
    <p>{t('开启后，新建工作通过验收时，管家用指定的模型来源看一次结果，提出下一步建议。推理计入此授权的尝试上限。', 'When new work is accepted, the selected model reviews the result once and suggests a next step. The attempt counts toward this authorization.')}</p>
    {followup.enabled ? <>
      {followup.route ? <p>{followup.route.worker_id} · {followup.route.model || followup.route.backend}</p> : null}
      {latest ? <p role="status">{latest.answer || latest.error || (latest.state === 'processing'
        ? t('正在回顾验收结果…', 'Reviewing the accepted result…')
        : t('回顾已停止或依据已变化。', 'The review stopped or its evidence changed.'))}</p> : null}
      <button disabled={busy} onClick={() => onChange({ enabled: false, expected_version: followup.version })}>{t('关闭回顾', 'Turn off review')}</button>
    </> : <>
      <label>{t('回顾模型来源', 'Review model source')}<select value={routeId} onChange={(event) => setRouteId(event.target.value)}>
        <option value="">{t('选择运行电脑与执行端', 'Choose a computer and runtime')}</option>
        {routes?.map((item) => <option key={`${item.worker_id}:${item.backend}`} value={`${item.worker_id}:${item.backend}`}>
          {item.worker_name} · {item.backend}{item.status === 'online' ? '' : t(' · 离线', ' · Offline')}
        </option>)}
      </select></label>
      {error ? <p role="alert">{t('无法读取模型来源。请关闭后重开。', 'Model sources are unavailable. Close and reopen to retry.')}</p> : null}
      {routes?.length === 0 ? <p>{t('当前没有可用的原生模型来源。', 'No native model sources are available.')}</p> : null}
      <label>{t('模型名称（可选）', 'Model name (optional)')}<input value={model} maxLength={160} onChange={(event) => setModel(event.target.value)} /></label>
      <button disabled={busy || !active || !route || !/^[A-Za-z0-9._:/-]*$/.test(model.trim())} onClick={() => {
        if (route) onChange({ enabled: true, expected_version: followup.version, worker_id: route.worker_id, backend: route.backend, model: model.trim() });
      }}>{t('开启验收后回顾', 'Review new work after acceptance')}</button>
    </>}
  </details>;
}
