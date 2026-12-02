import { useEffect, useMemo, useRef, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from '../../api';
import { subscribeAccessLoss } from '../../accessRecovery';
import { backendLabel, NON_BACKEND_CAPABILITY_KEYS } from '../../backends';
import { pickLocale, type LocaleCode } from '../../i18n';
import { JobProgress } from './JobProgress';
import { assistantRequestKey } from './assistantTypes';
import './sessionHandoff.css';

interface Plan {
  context_sha256: string; backends: string[];
  context: { goal: string; title: string; worker_id: string; workspace_root: string;
    task?: { task_head_id: string; step_id: string };
    completed: { title: string }[]; pending: { title: string }[]; acceptance: { text: string }[];
    checkpoints: { checkpoint_id: string; summary: string }[];
    workspace_versions: { binding_id: string; base_commit: string }[];
    file_versions: { path: string; sha256: string }[] };
}
interface Submission { request_key: string; context_sha256: string; backend: string; mode: string; prompt: string }
interface Recovery { input?: Submission; job_id?: string }
interface Props { sessionId: string; userId: string; spaceId: string; csrfToken: string; locale: LocaleCode; onClose: () => void; onOpenSession: (id: string) => void; onOpenWork?: (id: string) => void }
function recover(key: string): Recovery {
  try {
    const item = JSON.parse(sessionStorage.getItem(key) ?? '{}');
    if (typeof item?.job_id === 'string' && item.job_id) return { job_id: item.job_id };
    const input = item?.input;
    if (input && typeof input.request_key === 'string' && /^[a-f0-9]{64}$/.test(input.context_sha256)
      && typeof input.backend === 'string' && /^[a-z0-9][a-z0-9._:-]{0,63}$/i.test(input.backend)
      && !NON_BACKEND_CAPABILITY_KEYS.has(input.backend.toLowerCase())
      && ['continue', 'review'].includes(input.mode)
      && typeof input.prompt === 'string' && input.prompt.trim()) return { input };
  } catch { /* Invalid recovery records cannot become requests. */ }
  return {};
}

export function SessionHandoff({ sessionId, userId, spaceId, csrfToken, locale, onClose, onOpenSession, onOpenWork }: Props) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const key = `agenthub.handoff.v1:${userId}:${spaceId}:${sessionId}`;
  const initial = useRef(recover(key));
  const pending = useRef(initial.current.input);
  const [jobId, setJobId] = useState(initial.current.job_id ?? '');
  const [plan, setPlan] = useState<Plan | null>(null);
  const [backend, setBackend] = useState(pending.current?.backend ?? 'codex');
  const [mode, setMode] = useState(pending.current?.mode ?? 'continue');
  const [prompt, setPrompt] = useState(pending.current?.prompt ?? '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [uncertain, setUncertain] = useState(Boolean(pending.current));
  const [reload, setReload] = useState(0);
  const [createdSession, setCreatedSession] = useState('');
  const [result, setResult] = useState('');
  const [finished, setFinished] = useState(false);
  const [denied, setDenied] = useState(false);
  const accessLost = useRef(false);
  const dialog = useRef<HTMLElement>(null);
  const active = useRef(true);
  const sending = useRef(false);
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  const path = `/api/sessions/${encodeURIComponent(sessionId)}/handoff`;
  const remember = (value: Recovery) => { try { sessionStorage.setItem(key, JSON.stringify(value)); } catch { /* In-memory retry remains available. */ } };
  useEffect(() => {
    active.current = true; const previous = document.activeElement as HTMLElement | null; dialog.current?.focus();
    return () => { active.current = false; previous?.focus(); };
  }, []);
  useEffect(() => subscribeAccessLoss(() => {
    accessLost.current = true; setDenied(true); setPlan(null); setResult(''); setCreatedSession('');
    setPrompt(''); setJobId(''); pending.current = undefined; setUncertain(false);
    try { sessionStorage.removeItem(key); } catch { /* Optional storage. */ }
  }), [key]);
  useEffect(() => {
    if (denied) return;
    const controller = new AbortController();
    void apiGet<Plan>(path, { ...options, signal: controller.signal }).then((value) => {
      if (controller.signal.aborted) return;
      setPlan(value); setError('');
      if (!pending.current) setBackend((current) => value.backends.includes(current) ? current : value.backends[0] ?? '');
    }).catch((failure) => {
      if (controller.signal.aborted) return;
      setPlan(null);
      setError(failure instanceof AgentHubApiError && failure.code === 'HANDOFF_CONTEXT_NOT_ALLOWED'
        ? t('请先在隐私设置中允许将此会话内容交给模型。', 'Allow model context for this session in Privacy settings first.')
        : t('暂时无法读取交接内容，请检查权限后重试。', 'Could not load the handoff. Check access and try again.'));
    });
    return () => controller.abort();
  }, [path, options, reload, denied]);
  useEffect(() => {
    if (!jobId || denied) return;
    const controller = new AbortController(); let stopped = false; let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const { job } = await apiGet<{ job: { status: string; result_text: string | null; error_text: string | null } }>(`/api/jobs/${encodeURIComponent(jobId)}`, { ...options, signal: controller.signal });
        if (stopped) return;
        const text = job.result_text ?? '';
        setCreatedSession(/^created_session_id=([^\r\n]+)/.exec(text)?.[1] ?? '');
        setResult(text.replace(/^created_session_id=[^\r\n]+\r?\n?/, '').slice(0, 8000) || job.error_text || '');
        if (['succeeded', 'failed', 'cancelled'].includes(job.status)) { setFinished(true); return; }
      } catch (failure) {
        if (stopped) return;
        if (failure instanceof AgentHubApiError && [401, 403, 404, 410].includes(failure.status)) {
          setResult(''); setCreatedSession(''); setPlan(null); remember({}); return;
        }
      }
      if (!stopped) timer = setTimeout(poll, 2500);
    };
    void poll();
    return () => { stopped = true; controller.abort(); clearTimeout(timer); };
  }, [jobId, options, denied]);

  const send = async () => {
    if (denied || sending.current || !plan || (!pending.current && (!prompt.trim() || !backend || (plan.context.task && mode === 'continue')))) return;
    const input = pending.current ?? { request_key: assistantRequestKey(), context_sha256: plan.context_sha256, backend, mode, prompt: prompt.trim() };
    pending.current = input; remember({ input }); sending.current = true; setBusy(true); setError('');
    try {
      const response = await apiPost<{ job: { job_id: string } }>(path, input, csrfToken, options);
      if (accessLost.current) return;
      remember({ job_id: response.job.job_id });
      if (!active.current || accessLost.current) return;
      pending.current = undefined; setUncertain(false); setJobId(response.job.job_id);
    } catch (failure) {
      if (!active.current || accessLost.current) return;
      if (failure instanceof AgentHubApiError && [400, 401, 403, 404, 409, 422].includes(failure.status)) {
        pending.current = undefined; remember({}); setUncertain(false);
        setError(failure.code === 'HANDOFF_CONTEXT_CHANGED' ? t('原任务已有新进展，请刷新交接内容后发送。', 'The source has changed. Refresh the handoff before sending.') : failure.code === 'HANDOFF_SOURCE_BUSY' ? t('原任务仍在执行，请等待它结束或停止当前任务后再接续。', 'The source is still working. Wait for it to finish or stop it before continuing.') : t('交接未提交，请核对来源权限和所选执行端。', 'Handoff was not submitted. Check source access and the selected engine.'));
      } else { setUncertain(true); setError(t('暂时无法确认回执。重试会核对同一条交接，不会重复创建。', 'Receipt unconfirmed. Retry checks the same handoff without creating a duplicate.')); }
    } finally { sending.current = false; if (active.current) setBusy(false); }
  };

  return <div className="handoff-backdrop"><section className="handoff-dialog" role="dialog" aria-modal="true" aria-label={t('接续与审查', 'Continue or review')} ref={dialog} tabIndex={-1} onKeyDown={(event) => {
    if (event.key === 'Escape') { event.stopPropagation(); onClose(); }
    if (event.key === 'Tab') {
      const nodes = [...(dialog.current?.querySelectorAll<HTMLElement>('button:not(:disabled), select:not(:disabled), textarea:not(:disabled)') ?? [])];
      if (event.shiftKey && (document.activeElement === nodes[0] || document.activeElement === dialog.current)) { event.preventDefault(); nodes.at(-1)?.focus(); }
      else if (!event.shiftKey && document.activeElement === nodes.at(-1)) { event.preventDefault(); nodes[0]?.focus(); }
    }
  }}>
    <header><h2>{t('接续与审查', 'Continue or review')}</h2><button type="button" onClick={onClose}>{t('关闭', 'Close')}</button></header>
    <p>{t('将当前任务的目标、进展和版本信息交给另一个执行端。', 'Pass the current goal, progress and recorded versions to another engine.')}</p>
    {denied ? <p role="alert">{t('当前内容已不可访问，请确认空间和权限后重新打开。', 'This content is no longer available. Check your space and access before reopening.')}</p> : null}
    {error ? <p role="alert">{error}</p> : null}
    {!plan && !error && !denied ? <p role="status">{t('正在准备交接内容…', 'Preparing handoff…')}</p> : null}
    {plan ? <details open={!jobId}><summary>{t('交接内容', 'Handoff context')} · {plan.context.title}</summary><p className="handoff-goal">{plan.context.goal}</p>
      <div className="handoff-records"><div><strong>{t('已完成执行', 'Execution completed')}</strong>{plan.context.completed.length ? <ul>{plan.context.completed.map((item, index) => <li key={index}>{item.title}</li>)}</ul> : <p>{t('暂无已确认的执行记录', 'No confirmed execution record')}</p>}</div>
        <div><strong>{t('待继续', 'Remaining')}</strong>{plan.context.pending.length ? <ul>{plan.context.pending.map((item, index) => <li key={index}>{item.title}</li>)}</ul> : <p>{t('按下面的接续要求继续', 'Follow the request below')}</p>}</div></div>
      {plan.context.acceptance.length ? <div><strong>{t('验收条件', 'Acceptance criteria')}</strong><ul>{plan.context.acceptance.map((item, index) => <li key={index}>{item.text}</li>)}</ul></div> : null}
      {plan.context.checkpoints.map((item) => <p key={item.checkpoint_id}>{item.summary}</p>)}
      <small>{t('已记录的版本', 'Recorded versions')} · {plan.context.workspace_versions.map((item) => item.base_commit.slice(0, 12)).join(', ') || t('未知', 'Unknown')} · {plan.context.file_versions.length} {t('个文件版本', 'file versions')}</small>
    </details> : null}
    {denied ? null : jobId ? <><JobProgress jobId={jobId} spaceId={spaceId} locale={locale} />{result ? <pre className="handoff-result">{result}</pre> : null}{createdSession ? <button type="button" onClick={() => { onOpenSession(createdSession); onClose(); }}>{t('打开接手的会话', 'Open the new session')}</button> : null}{finished ? <button type="button" onClick={() => {
      remember({}); setJobId(''); setResult(''); setCreatedSession(''); setFinished(false); setPlan(null); setReload((value) => value + 1);
    }}>{t('准备新的交接', 'Prepare another handoff')}</button> : null}</> : <form onSubmit={(event) => { event.preventDefault(); void send(); }}>
      <fieldset disabled={busy || uncertain || !plan}><label>{t('接手的执行端', 'Receiving engine')}<select value={backend} onChange={(event) => setBackend(event.target.value)}>{plan?.backends.filter((name) => !NON_BACKEND_CAPABILITY_KEYS.has(name.trim().toLowerCase())).map((name) => <option key={name} value={name}>{backendLabel(name)}</option>)}</select></label>
      <label>{t('工作方式', 'Action')}<select value={mode} onChange={(event) => setMode(event.target.value)}><option value="continue">{t('继续完成', 'Continue')}</option><option value="review">{t('审查并给出意见', 'Review and report')}</option></select></label>
      <label>{t('接续或审查要求', 'Request')}<textarea rows={4} maxLength={8000} value={prompt} onChange={(event) => setPrompt(event.target.value)} /></label></fieldset>
      <small>{t('使用这台电脑的原生模型配置；费用未知。', 'Uses this computer’s native model configuration; cost unknown.')}</small>
      {plan?.context.task ? <p>{t('在项目任务中更换执行者可保留当前步骤和验收记录。单独审查的意见会进入新会话。', 'Change executors in the project task to retain its steps and acceptance record. A separate review returns its findings in a new session.')}{onOpenWork ? <button type="button" onClick={() => { onOpenWork(plan.context.task!.task_head_id); onClose(); }}>{t('打开项目任务', 'Open project work')}</button> : null}</p> : null}
      <footer><button type="button" disabled={busy || uncertain} onClick={() => setReload((value) => value + 1)}>{t('刷新交接内容', 'Refresh context')}</button><button type="submit" disabled={busy || !plan || (!uncertain && (!backend || !prompt.trim() || Boolean(plan.context.task && mode === 'continue')))}>{busy ? t('正在提交…', 'Sending…') : uncertain ? t('重试原交接', 'Retry handoff') : t('交给执行端', 'Send handoff')}</button></footer>
    </form>}
  </section></div>;
}
