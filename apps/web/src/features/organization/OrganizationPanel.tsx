import { useEffect, useMemo, useRef, useState } from 'react';
import { apiGet, apiPost, apiPut } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import './organization.css';
import { OrganizationExecution } from './OrganizationExecution';
import { AcceptedSkillForm } from './AcceptedSkillForm';
import { OrganizationSessions } from './OrganizationSessions';
import { RemoteProjects } from './RemoteProjects';
import { organizationRequest } from './organizationRecovery';
import type { AssistantWorkScope } from '../assistant/assistantTypes';
import type { ObjectiveHandoff, ObjectiveHandoffWork } from '@agenthub/protocol';

interface Assignment { id: string; user_id: string; state: string; checkpoint: string; version?: number }
interface Responsibility { id: string; title: string; description: string; project_ids: string[]; state: string; version: number; assignments: Assignment[] }
interface Objective { id: string; title: string; description: string; project_ids: string[]; criteria: string[]; state: string; version: number; content_version: number; priority: number; max_attempts: number; max_repairs: number }
interface Work extends ObjectiveHandoffWork { task_version: number; projection_revision: number; project_id?: string }
interface Decision {
  id: string;
  kind: string;
  note: string;
  created_by: string;
  objective_version?: number;
  status?: string;
  target_decision_id?: string | null;
  replaced_by_decision_id?: string | null;
}
interface Detail extends Objective { work: Work[]; available_work: { task_head_id: string; title: string; project_id: string }[]; decisions: Decision[]; handoff?: ObjectiveHandoff }
interface Overview {
  settings: { version: number; state: string; purpose: string; max_attempts: number; max_concurrency: number };
  objectives: Objective[]; responsibilities: Responsibility[];
  projects: { project_id: string; name: string }[]; members: { user_id: string; label: string; role: string }[];
}
interface Props { userId: string; spaceId: string; csrfToken: string; locale: LocaleCode; canManage: boolean; canOperate: boolean; onClose: () => void; onOpenWork: (id: string) => void; onDiscuss?: (scope: AssistantWorkScope) => void }
const blank = () => ({ id: '', title: '', description: '', project_ids: [] as string[], criteria: '', version: 0, priority: 50, max_attempts: 20, max_repairs: 2 });

export function OrganizationPanel({ userId, spaceId, csrfToken, locale, canManage, canOperate, onClose, onOpenWork, onDiscuss }: Props) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [data, setData] = useState<Overview | null>(null);
  const [selected, setSelected] = useState('');
  const [detail, setDetail] = useState<Detail | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [draft, setDraft] = useState(blank);
  const [form, setForm] = useState<'objective' | 'responsibility' | null>(null);
  const [recipient, setRecipient] = useState<Record<string, string>>({});
  const [handoff, setHandoff] = useState<Record<string, string>>({});
  const [task, setTask] = useState('');
  const [role, setRole] = useState('');
  const [note, setNote] = useState('');
  const [decisionAction, setDecisionAction] = useState<{ kind: 'supersede' | 'withdraw'; targetId: string } | null>(null);
  const [decisionReason, setDecisionReason] = useState('');
  const requests = useRef(new Map<string, string>());
  const dialog = useRef<HTMLDivElement>(null);
  const objectiveHeading = useRef<HTMLHeadingElement>(null);
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  const busyRef = useRef(false);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    const original = document.activeElement as HTMLElement | null;
    dialog.current?.focus();
    const keydown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !busyRef.current) closeRef.current();
      if (event.key !== 'Tab' || !dialog.current) return;
      const items = [...dialog.current.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex="0"]')];
      const first = items[0], last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    };
    document.addEventListener('keydown', keydown);
    return () => { document.removeEventListener('keydown', keydown); original?.focus(); };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void apiGet<Overview>('/api/organization', { ...options, signal: controller.signal }).then((result) => {
      if (!controller.signal.aborted) setData(result);
    }).catch((cause: unknown) => { if (!controller.signal.aborted) { setData(null); setDetail(null); setError(cause instanceof Error ? cause.message : t('无法读取组织，请重试。', 'Could not load the organization. Retry.')); } });
    return () => controller.abort();
  }, [options, refresh]);
  useEffect(() => {
    if (!selected) { setDetail(null); return; }
    const controller = new AbortController();
    setDetail((current) => current?.id === selected ? current : null);
    void apiGet<Detail>(`/api/organization/objectives/${encodeURIComponent(selected)}`, { ...options, signal: controller.signal }).then((result) => {
      if (!controller.signal.aborted) setDetail(result);
    }).catch((cause: unknown) => { if (!controller.signal.aborted) { setDetail(null); setError(cause instanceof Error ? cause.message : t('目标已不可访问。', 'The objective is no longer accessible.')); } });
    return () => controller.abort();
  }, [selected, options, refresh]);
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (!busyRef.current && document.visibilityState !== 'hidden') setRefresh((value) => value + 1);
    }, 10000);
    const onVisibility = () => {
      if (document.visibilityState === 'visible' && !busyRef.current) setRefresh((value) => value + 1);
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, []);
  useEffect(() => {
    if (!detail?.id) return;
    objectiveHeading.current?.focus({ preventScroll: true });
    objectiveHeading.current?.scrollIntoView?.({ block: 'start' });
  }, [detail?.id]);

  async function mutate(path: string, payload: object, method: 'POST' | 'PUT' = 'POST', done?: () => void) {
    if (busyRef.current) return;
    busyRef.current = true; setBusy(true); setError('');
    const identity = `${method}:${path}:${JSON.stringify(payload)}`;
    try {
      const recovery = await organizationRequest(userId, spaceId, identity, payload);
      const requestKey = requests.current.get(identity) ?? recovery.requestKey;
      requests.current.set(identity, requestKey);
      const operation = method === 'PUT' ? apiPut : apiPost;
      await operation('/api/organization' + path, { ...payload, request_key: requestKey }, csrfToken, options);
      recovery.complete(); requests.current.delete(identity); done?.(); setRefresh((value) => value + 1);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t('操作未完成。请刷新并确认当前版本后重试。', 'Could not complete the action. Refresh and confirm the current version before retrying.'));
    } finally { busyRef.current = false; setBusy(false); }
  }

  const stateText = (value: string) => ({ active: t('推进中', 'Active'), paused: t('已暂停', 'Paused'), running: t('运行中', 'Running'),
    achieved: t('已达成', 'Achieved'), cancelled: t('已取消', 'Cancelled'), needs_review: t('待验收', 'Needs review'), draft: t('草稿', 'Draft'),
    accepted: t('已验收', 'Accepted'), pending: t('待确认', 'Pending'), succeeded: t('执行完成', 'Execution complete'),
    not_requested: t('尚未验收', 'Not reviewed'), failed: t('失败', 'Failed'), queued: t('排队中', 'Queued'),
    not_started: t('尚未开始', 'Not started'), rejected: t('需要返工', 'Needs rework'), archived: t('已归档', 'Archived') } as Record<string, string>)[value] ?? t('等待更新', 'Awaiting update');
  const member = (id: string) => data?.members.find((item) => item.user_id === id)?.label ?? t('成员已离开', 'Former member');
  const decision = detail?.handoff?.decision;
  const decisions = detail && decision && !detail.decisions.some((item) => item.id === decision.id)
    ? [...detail.decisions, { ...decision, kind: decision.kind ?? 'principle', status: decision.status ?? 'active' }]
    : detail?.decisions ?? [];
  const decisionStatusText = (item: Decision) => {
    if (item.kind === 'conflict') return t('意见已保留，版本冲突未生效。', 'Opinion retained; the version conflict prevented it from taking effect.');
    if (item.status === 'superseded') return t('已被新决定替代', 'Superseded by a newer decision');
    if (item.status === 'withdrawn') return t('已撤回', 'Withdrawn');
    if (item.kind === 'supersede') return t('已替代原决定', 'Supersedes previous decision');
    if (item.kind === 'withdraw') return t('撤回记录', 'Withdrawal record');
    return '';
  };

  function openDecision(id: string) {
    const source = document.getElementById(`organization-decision-${id}`);
    source?.focus();
    source?.scrollIntoView?.({ block: 'nearest' });
  }

  return <div className="organization-backdrop"><div ref={dialog} tabIndex={-1} className="organization-panel" role="dialog" aria-modal="true" data-dialog-focus="local" aria-label={t('组织协作', 'Organization')}>
    <header><div><small>AgentHub</small><h2>{t('组织协作', 'Organization')}</h2></div><div className="organization-actions"><button disabled={busy} onClick={() => { setError(''); setRefresh((v) => v + 1); }}>{t('刷新', 'Refresh')}</button><button disabled={busy} onClick={onClose}>{t('关闭', 'Close')}</button></div></header>
    {error ? <p role="alert" className="organization-error">{error}</p> : null}
    {!data ? <p role="status">{error ? t('请检查当前组织权限后重试。', 'Check organization access and retry.') : t('正在读取组织…', 'Loading organization…')}</p> : <>
      <section className="organization-summary"><strong>{stateText(data.settings.state)}</strong><span>{data.settings.purpose || t('共同管理目标、职责和交付结果。', 'Manage shared objectives, responsibilities and results.')}</span>
        {canManage ? <button disabled={busy} onClick={() => void mutate('', { purpose: data.settings.purpose, max_attempts: data.settings.max_attempts, max_concurrency: data.settings.max_concurrency, state: data.settings.state === 'running' ? 'paused' : 'running', expected_version: data.settings.version }, 'PUT')}>{data.settings.state === 'running' ? t('暂停组织', 'Pause organization') : t('启用组织', 'Enable organization')}</button> : null}
      </section>
      <div className="organization-columns"><section aria-label={t('共同目标', 'Objectives')}><div className="organization-section-head"><h3>{t('共同目标', 'Objectives')}</h3>{canOperate ? <button disabled={busy} onClick={() => { setForm('objective'); setDraft(blank()); }}>{t('创建目标', 'New objective')}</button> : null}</div>
        {!data.objectives.length ? <p>{t('建立一个共同目标，关联项目并约定验收结果。', 'Create a shared objective, connect projects and define acceptance.')}</p> : data.objectives.map((item) => <button key={item.id} className={`organization-objective ${selected === item.id ? 'selected' : ''}`} onClick={() => { setSelected(item.id); setError(''); setTask(''); setRole(''); setNote(''); setDecisionAction(null); setDecisionReason(''); }}><strong>{item.title}</strong><span>{stateText(item.state)} · {t('优先级', 'Priority')} {item.priority}</span></button>)}
      </section><section aria-label={t('职责与负责人', 'Responsibilities')}><div className="organization-section-head"><h3>{t('职责与负责人', 'Responsibilities')}</h3>{canManage ? <button disabled={busy} onClick={() => { setForm('responsibility'); setDraft(blank()); }}>{t('创建职责', 'New responsibility')}</button> : null}</div>
        {!data.responsibilities.length ? <p>{t('明确哪些结果由谁持续负责。', 'Define who remains responsible for each result.')}</p> : data.responsibilities.map((item) => <article key={item.id} className="organization-card"><strong>{item.title}</strong><p>{item.description}</p>
          {item.assignments.filter((a) => a.state === 'active').map((a) => <p key={a.id}>{t('当前负责人', 'Owner')}：{member(a.user_id)}</p>)}
          {item.assignments.filter((a) => a.state === 'pending').map((a) => <div key={a.id}><p>{t('等待接手', 'Awaiting handoff')}：{member(a.user_id)}</p><p>{a.checkpoint}</p>{canOperate && a.user_id === userId ? <button disabled={busy} onClick={() => void mutate(`/assignments/${a.id}/accept`, { expected_version: item.version })}>{t('确认接手', 'Accept responsibility')}</button> : null}</div>)}
          {canManage ? <details><summary>{t('安排交接', 'Arrange handoff')}</summary><label>{t('接手成员', 'Incoming owner')}<select value={recipient[item.id] ?? ''} onChange={(e) => setRecipient({ ...recipient, [item.id]: e.target.value })}><option value="">{t('请选择成员', 'Choose a member')}</option>{data.members.filter((m) => m.role !== 'viewer').map((m) => <option key={m.user_id} value={m.user_id}>{m.label}</option>)}</select></label><label>{t('交接说明', 'Handoff notes')}<textarea maxLength={8000} value={handoff[item.id] ?? ''} onChange={(e) => setHandoff({ ...handoff, [item.id]: e.target.value })} /></label><button disabled={busy || !recipient[item.id]} onClick={() => void mutate(`/responsibilities/${item.id}/assignments`, { expected_version: item.version, user_id: recipient[item.id], checkpoint: handoff[item.id] ?? '' })}>{t('发送交接', 'Send handoff')}</button></details> : null}
        </article>)}
      </section></div>
      {selected && !detail && !error ? <p role="status">{t('正在读取目标…', 'Loading objective…')}</p> : null}
      {detail ? <section className="organization-detail"><div className="organization-section-head"><h3 ref={objectiveHeading} tabIndex={-1}>{detail.title}</h3>{canOperate ? <button disabled={busy} onClick={() => { setForm('objective'); setDraft({ id: detail.id, title: detail.title, description: detail.description, project_ids: detail.project_ids, criteria: detail.criteria.join('\n'), version: detail.version, priority: detail.priority, max_attempts: detail.max_attempts, max_repairs: detail.max_repairs }); }}>{t('修改目标', 'Edit objective')}</button> : null}</div>
        {detail.handoff ? <section className="organization-handoff" aria-label={t('任务接手', 'Task handoff')}>
          <h4>{t('任务接手', 'Task handoff')}</h4>
          <strong>{t('最近正式决定', 'Latest recorded decision')}</strong>
          {decision ? <>
            <p>{decision.note}</p>
            <button onClick={() => openDecision(decision.id)}>{t('查看决定原文', 'Read original decision')}</button>
          </> : <p>{t('当前目标版本尚无正式决定。', 'No decision recorded for this objective version.')}</p>}
          {detail.handoff.responsibilities.length === 0 ? <p>{t('关联工作后，此处显示相应负责人和交接。', 'Link work to see its owners and handoffs here.')}</p> : null}
          {detail.handoff.responsibilities.map((responsibility) => {
            const owner = responsibility.assignments.find((item) => item.state === 'active');
            const incoming = responsibility.assignments.find((item) => item.state === 'pending');
            const checkpoint = (incoming ?? owner)?.checkpoint;
            return <article key={responsibility.id} className="organization-card">
              <strong>{responsibility.title}</strong>
              <p>{t('当前负责人', 'Current owner')} · {owner ? member(owner.user_id) : t('待确认', 'Unassigned')}</p>
              {incoming ? <p>{t('等待接手', 'Awaiting handoff')} · {member(incoming.user_id)}</p> : null}
              {checkpoint?.trim() ? <p>{t('交接说明', 'Handoff notes')} · {checkpoint}</p> : null}
              {canOperate && incoming?.user_id === userId ? <button disabled={busy} onClick={() => void mutate(
                `/assignments/${incoming.id}/accept`, { expected_version: responsibility.version }
              )}>{t('确认接手', 'Accept responsibility')} · {responsibility.title}</button> : null}
            </article>;
          })}
        </section> : null}
        <p>{detail.description}</p><ul>{detail.criteria.map((criterion) => <li key={criterion}>{criterion}</li>)}</ul>
        <h4>{t('关联工作', 'Linked work')}</h4>{detail.work.length ? detail.work.map((work) => <div className="organization-work" key={work.task_head_id}><button onClick={() => onOpenWork(work.task_head_id)}>{work.title ?? detail.available_work.find((v) => v.task_head_id === work.task_head_id)?.title ?? t('打开工作', 'Open work')}</button><span>{stateText(work.execution_state)} · {stateText(work.review_state)}</span>{work.evidence?.length ? <span>{t('本轮证据', 'Current run evidence')} · {work.evidence.length}</span> : null}{work.blocked_reason ? <small>{work.blocked_reason === 'ORGANIZATION_DEPENDENCY_WAIT' ? t('等待依赖工作完成验收。', 'Waiting for dependency acceptance.') : work.blocked_reason === 'ORGANIZATION_WORK_SUPERSEDED' ? t('已转入后继修复，保留原记录。', 'Superseded by repair; original evidence retained.') : t('执行条件已改变，请检查目标、职责和运行授权。', 'Operating conditions changed. Check the objective, responsibility and authorization.')}</small> : null}{work.objective_version !== detail.content_version ? <small>{t('目标已更新，结果需要重新确认。', 'Objective changed; revalidate this result.')}</small> : null}</div>) : <p>{t('尚未关联工作。', 'No linked work yet.')}</p>}
        {canOperate ? <div className="organization-actions"><label>{t('选择已有工作', 'Choose existing work')}<select value={task} onChange={(e) => setTask(e.target.value)}><option value="">{t('请选择工作', 'Choose work')}</option>{detail.available_work.filter((candidate) => !detail.work.some((work) => work.task_head_id === candidate.task_head_id)).map((candidate) => <option key={candidate.task_head_id} value={candidate.task_head_id}>{candidate.title}</option>)}</select></label><label>{t('负责职责', 'Responsibility')}<select value={role} onChange={(e) => setRole(e.target.value)}><option value="">{t('请选择职责', 'Choose responsibility')}</option>{data.responsibilities.map((r) => <option key={r.id} value={r.id}>{r.title}</option>)}</select></label><button disabled={busy || !task || !role} onClick={() => void mutate(`/objectives/${detail.id}/work`, { expected_version: detail.version, responsibility_id: role, task_head_id: task }, 'POST', () => { setTask(''); })}>{t('关联工作', 'Link work')}</button></div> : null}
        {canOperate ? <OrganizationExecution key={detail.id} objective={detail} onDiscuss={onDiscuss} work={detail.work.map((w) => ({ ...w, title: w.title ?? detail.available_work.find((v) => v.task_head_id === w.task_head_id)?.title }))} responsibilities={data.responsibilities} projects={data.projects} userId={userId} spaceId={spaceId} csrfToken={csrfToken} locale={locale} refresh={refresh} onChanged={() => setRefresh((v) => v + 1)} /> : null}<h4>{t('决定与反馈', 'Decisions and feedback')}</h4>{decisions.map((item) => {
          const badge = decisionStatusText(item);
          const canReplace = canOperate
            && (item.kind === 'principle' || item.kind === 'supersede')
            && (item.status === undefined || item.status === 'active')
            && (item.objective_version === undefined || item.objective_version === detail.content_version);
          return <article key={item.id} id={`organization-decision-${item.id}`} tabIndex={-1}>
            <strong>{member(item.created_by)}</strong>
            {badge ? <small>{badge}</small> : null}
            <p>{item.note}</p>
            {canReplace ? <div className="organization-actions">
              <button type="button" disabled={busy} onClick={() => { setDecisionAction({ kind: 'supersede', targetId: item.id }); setDecisionReason(''); }}>{t('替代此决定', 'Supersede')}</button>
              <button type="button" disabled={busy} onClick={() => { setDecisionAction({ kind: 'withdraw', targetId: item.id }); setDecisionReason(''); }}>{t('撤回此决定', 'Withdraw')}</button>
            </div> : null}
            {decisionAction?.targetId === item.id ? <div className="organization-card">
              <label>{decisionAction.kind === 'supersede' ? t('替代后的新决定说明', 'Replacement decision notes') : t('撤回原因', 'Withdrawal reason')}
                <textarea maxLength={4000} value={decisionReason} onChange={(e) => setDecisionReason(e.target.value)} />
              </label>
              <div className="organization-actions">
                <button type="button" disabled={busy || !decisionReason.trim()} onClick={() => void mutate(
                  `/objectives/${detail.id}/decisions`,
                  { expected_version: detail.version, kind: decisionAction.kind, target_decision_id: item.id, note: decisionReason },
                  'POST',
                  () => { setDecisionAction(null); setDecisionReason(''); },
                )}>{decisionAction.kind === 'supersede' ? t('确认替代', 'Confirm supersede') : t('确认撤回', 'Confirm withdraw')}</button>
                <button type="button" disabled={busy} onClick={() => { setDecisionAction(null); setDecisionReason(''); }}>{t('取消', 'Cancel')}</button>
              </div>
            </div> : null}
          </article>;
        })}
        {canOperate ? <><label>{t('决定说明', 'Decision notes')}<textarea maxLength={4000} value={note} onChange={(e) => setNote(e.target.value)} /></label><div className="organization-actions">{(['principle', 'rework', 'adopt', 'accept'] as const).map((kind) => <button disabled={busy || !note.trim()} key={kind} onClick={() => void mutate(`/objectives/${detail.id}/decisions`, { expected_version: detail.version, kind, note, task_head_ids: detail.work.filter((w) => !w.superseded_by).map((w) => w.task_head_id), observed_work: detail.work.filter((w) => !w.superseded_by).map((w) => ({ task_head_id: w.task_head_id, version: w.task_version, projection_revision: w.projection_revision, run_id: w.current_run_id })) }, 'POST', () => setNote(''))}>{kind === 'accept' ? t('验收目标', 'Accept objective') : kind === 'adopt' ? t('确认成果适用', 'Revalidate results') : kind === 'rework' ? t('要求返工', 'Request rework') : t('记录决定', 'Record decision')}</button>)}</div></> : null}
      </section> : null}
      {detail && canManage ? <AcceptedSkillForm key={'skill:' + detail.id} work={detail.work.filter((item) =>
        item.project_id && item.review_state === 'accepted' && item.objective_version === detail.content_version && !item.superseded_by)}
        userId={userId} spaceId={spaceId} csrfToken={csrfToken} locale={locale} /> : null}
      {detail ? <OrganizationSessions key={'sessions:' + detail.id} objectiveId={detail.id} userId={userId} spaceId={spaceId} csrfToken={csrfToken} locale={locale} canManage={canManage} refresh={refresh} members={data?.members} /> : null}
      {detail && data ? <RemoteProjects onDiscuss={canOperate ? onDiscuss : undefined} key={'remote:' + detail.id} projects={data.projects.filter((project) => detail.project_ids.includes(project.project_id))} members={data.members} userId={userId} spaceId={spaceId} csrfToken={csrfToken} locale={locale} /> : null}
      {form ? <form className="organization-form" onSubmit={(e) => { e.preventDefault(); const value = { expected_version: draft.version, title: draft.title, description: draft.description, project_ids: draft.project_ids, ...(form === 'objective' ? { criteria: draft.criteria.split('\n').filter((line) => line.trim()), priority: draft.priority, max_attempts: draft.max_attempts, max_repairs: draft.max_repairs } : {}) }; void mutate(`/${form === 'objective' ? 'objectives' : 'responsibilities'}${draft.id ? '/' + draft.id : ''}`, value, draft.id ? 'PUT' : 'POST', () => { setForm(null); setDraft(blank()); }); }}><h3>{form === 'objective' ? t('编辑共同目标', 'Define objective') : t('编辑职责', 'Define responsibility')}</h3><fieldset disabled={busy}><label>{t('名称', 'Name')}<input required maxLength={160} value={draft.title} onChange={(e) => setDraft({ ...draft, title: e.target.value })} /></label><label>{t('说明', 'Description')}<textarea maxLength={8000} value={draft.description} onChange={(e) => setDraft({ ...draft, description: e.target.value })} /></label>{form === 'objective' ? <label>{t('验收条件，每行一项', 'Acceptance criteria, one per line')}<textarea required value={draft.criteria} onChange={(e) => setDraft({ ...draft, criteria: e.target.value })} /></label> : null}<fieldset><legend>{t('关联项目', 'Projects')}</legend>{data.projects.map((project) => <label className="organization-project" key={project.project_id}><input type="checkbox" checked={draft.project_ids.includes(project.project_id)} onChange={(e) => setDraft({ ...draft, project_ids: e.target.checked ? [...draft.project_ids, project.project_id] : draft.project_ids.filter((id) => id !== project.project_id) })} />{project.name}</label>)}</fieldset><div className="organization-actions"><button type="submit" disabled={!draft.title.trim() || !draft.project_ids.length}>{busy ? t('正在保存…', 'Saving…') : t('保存', 'Save')}</button><button type="button" onClick={() => setForm(null)}>{t('取消', 'Cancel')}</button></div></fieldset></form> : null}
    </>}
  </div></div>;
}
