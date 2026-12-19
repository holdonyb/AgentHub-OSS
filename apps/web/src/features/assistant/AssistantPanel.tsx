import { memo, useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';
import { BookOpen, Bot, Check, ChevronLeft, Plus, Send, X } from 'lucide-react';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from '../../api';
import { subscribeAccessLoss } from '../../accessRecovery';
import { pickLocale, type LocaleCode } from '../../i18n';
import { renderAssistantMarkdown } from './assistantMarkdown';
import { assistantRequestKey, assistantStorageKey, type AssistantDetail, type AssistantThread, type AssistantTurn, type AssistantTurnInput, type ReadingContext } from './assistantTypes';
import './assistant.css';
import { ReceiptView } from './JobProgress';
import { CompanionSettings } from './CompanionSettings';
import { ProjectDispatch } from './ProjectDispatch';
import { ProjectWorkCard } from './ProjectWorkCard';
import type { AssistantRuntime, AssistantRuntimeOption, AssistantWorkScope } from './assistantTypes';

interface Props {
  userId: string;
  spaceId: string;
  csrfToken: string;
  locale: LocaleCode;
  open: boolean;
  readingRequest?: ReadingContext | null;
  workRequest?: AssistantWorkScope | null;
  sessions: { session_id: string; display_title?: string | null; title: string; worker_id: string }[];
  canDispatch?: boolean;
  onClose: () => void;
  onOpenSession: (sessionId: string) => void;
  onOpenWork?: (taskHeadId: string) => void;
  onPrivacy: () => void;
}
interface Pending { threadId: string; input: AssistantTurnInput }
interface Draft { text: string; reading: ReadingContext | null; target: string; allow: boolean; work?: AssistantWorkScope }
const emptyDraft = (): Draft => ({ text: '', reading: null, target: '', allow: false });
const base = '/api/assistant/threads';

function stripReadingContent(request: Pending): Pending {
  if (!request.input.reading) return request;
  const { content: _omitted, ...readingWithoutContent } = request.input.reading;
  return {
    ...request,
    input: {
      ...request.input,
      reading: readingWithoutContent,
    },
  };
}

function stored(key: string): { threadId: string; pending?: Pending } | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(key) ?? 'null');
    if (!value || typeof value.threadId !== 'string') return null;
    const pending = value.pending;
    if (pending && (pending.threadId !== value.threadId || typeof pending.input?.request_key !== 'string'
      || typeof pending.input?.text !== 'string' || pending.input.text.length > 8000)) return { threadId: value.threadId };
    return pending ? { threadId: value.threadId, pending: stripReadingContent(pending) } : value;
  } catch { return null; }
}

function assistantJobLabel(status: string, locale: LocaleCode): string {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  return ({
    queued: t('已排队', 'Queued'),
    pending: t('等待执行', 'Pending'),
    leased: t('已领取', 'Claimed'),
    delivered: t('已送达，等待结果', 'Delivered, awaiting result'),
    running: t('执行中', 'Running'),
    succeeded: t('执行完成', 'Completed'),
    completed: t('执行完成', 'Completed'),
    failed: t('执行失败', 'Failed'),
    canceled: t('已取消', 'Canceled'),
    cancelled: t('已取消', 'Canceled'),
  }[status] ?? t('状态待确认', 'Status unavailable'));
}

interface AssistantTurnItemProps {
  turn: AssistantTurn;
  locked: boolean;
  locale: LocaleCode;
  onShowSource: (source: ReadingContext) => void;
  onCancelTurn: (turnId: string) => void;
  onOpenSession: (sessionId: string) => void;
  onOpenWork?: (taskHeadId: string) => void;
}

const AssistantTurnItem = memo(function AssistantTurnItem({
  turn,
  locked,
  locale,
  onShowSource,
  onCancelTurn,
  onOpenSession,
  onOpenWork,
}: AssistantTurnItemProps) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const renderedAnswer = useMemo(
    () => (turn.context_available === false || !turn.answer ? '' : renderAssistantMarkdown(turn.answer)),
    [turn.answer, turn.context_available],
  );
  return <article className="assistant-turn">
    <div className="assistant-user-message"><strong>{t('你', 'You')}</strong><p>{turn.text}</p>{turn.reading ? <button type="button" className="assistant-source" disabled={locked} onClick={() => onShowSource(turn.reading!)}><BookOpen size={13} />{turn.reading.title}{turn.reading.selection ? ` · ${turn.reading.selection.slice(0, 60)}` : ''}</button> : null}</div>
    <div className="assistant-answer"><strong><Bot size={15} />{t('管家', 'Assistant')}</strong>{turn.context_available === false ? <p>{t('来源权限已变更，原引用及回答已隐藏。', 'Source access changed. The reference and answer are hidden.')}</p> : renderedAnswer ? <div className="rich-preview" dangerouslySetInnerHTML={{ __html: renderedAnswer }} /> : turn.status !== 'processing' ? <p>{t('这次回答未完成。', 'This response did not complete.')}</p> : !turn.inference ? <p role="status">{turn.api_progress?.stage === 'calling' ? t('模型正在回答…', 'The model is responding…') : t('已收到，等待开始推理。', 'Received. Waiting to start inference.')}</p> : null}
      {turn.api_progress ? <small>{t('API 服务', 'API service')} · {turn.api_progress.model} · {t('费用未知', 'Cost unknown')} · {t('第', 'Round')} {turn.api_progress.round} {t('轮', '')}</small> : null}
      {turn.status === 'failed' ? <p className="assistant-turn-error">{t('回答失败', 'Response failed')}{turn.error ? ` · ${turn.error}` : ''}</p> : null}
      {turn.status === 'cancelled' ? <p>{t('已停止本轮推理。', 'This response was stopped.')}</p> : null}
      {turn.status === 'processing' ? <button type="button" onClick={() => onCancelTurn(turn.turn_id)}>{t('停止本轮推理', 'Stop this response')}</button> : null}
      {turn.inference ? <><ReceiptView receipt={turn.inference.receipt} locale={locale} /><small>{t('已有订阅', 'Existing subscription')} · {turn.inference.source.model || t('原生默认模型', 'Native default model')} · {t('具体账号与费用未知', 'Account and cost unknown')}</small></> : null}
      {turn.dispatches.map((job) => <div className={`assistant-dispatch status-${job.status}`} key={job.job_id}><div><span><Check size={14} />{assistantJobLabel(job.status, locale)}</span><button type="button" onClick={() => onOpenSession(job.session_id)}>{job.session_title || t('打开目标任务', 'Open target task')}</button></div>{job.receipt ? <ReceiptView receipt={job.receipt} locale={locale} /> : null}{job.result ? <p>{job.result}</p> : null}<small>{t('回执', 'Receipt')} · {job.job_id}</small></div>)}
      {turn.work_items?.map((item) => <ProjectWorkCard key={item.task_head_id} item={item} locale={locale} onOpenWork={onOpenWork} onOpenSession={onOpenSession} />)}
    </div>
  </article>;
});

export function AssistantPanel(props: Props) {
  return <AssistantConversation key={`${props.userId}:${props.spaceId}:${assistantScopeKey(props.workRequest)}`} {...props} />;
}

function assistantScopeKey(work?: AssistantWorkScope | null) {
  if (work?.file_read_only) return `remote:${work.project_ids[0]}`;
  return work?.objective_id ? `organization:${work.objective_id}` : 'personal';
}

function AssistantConversation({ userId, spaceId, csrfToken, locale, open, readingRequest, workRequest, sessions, canDispatch = true, onClose, onOpenSession, onOpenWork, onPrivacy }: Props) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const storageKey = assistantStorageKey(userId, spaceId) + (workRequest?.objective_id || workRequest?.file_read_only ? `:${assistantScopeKey(workRequest)}` : '');
  const saved = useRef(stored(storageKey));
  const [threads, setThreads] = useState<AssistantThread[]>([]);
  const [threadId, setThreadId] = useState(saved.current?.threadId ?? '');
  const [detail, setDetail] = useState<AssistantDetail | null>(null);
  const [providerReady, setProviderReady] = useState(true);
  const [runtimes, setRuntimes] = useState<AssistantRuntimeOption[]>([]);
  const [runtimeRefresh, setRuntimeRefresh] = useState(0);
  const [workAvailable, setWorkAvailable] = useState(false);
  const [runtime, setRuntime] = useState<AssistantRuntime | null>(saved.current?.pending?.input.runtime ?? null);
  const [cloudRuntime, setCloudRuntime] = useState(false);
  const inferenceReady = cloudRuntime || (runtime ? runtimes.some((item) => item.worker_id === runtime.worker_id && item.backend === runtime.backend && item.supported) : providerReady);
  const [draft, setDraft] = useState<Draft>(emptyDraft);
  const [pending, setPending] = useState<Pending | null>(saved.current?.pending ?? null);
  const [loading, setLoading] = useState(true);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState('');
  const [denied, setDenied] = useState(false);
  const [refreshVersion, setRefreshVersion] = useState(0);
  const [importing, setImporting] = useState(false);
  const [configOpen, setConfigOpen] = useState(false);
  const [articleDraft, setArticleDraft] = useState({ title: '', content: '' });
  const [mobileView, setMobileView] = useState<'conversation' | 'reading'>('conversation');
  const [selectionNotice, setSelectionNotice] = useState('');
  const dialog = useRef<HTMLElement>(null);
  const article = useRef<HTMLDivElement>(null);
  const conversation = useRef<HTMLDivElement>(null);
  const mounted = useRef(true);
  const inFlight = useRef(false);
  const generation = useRef(0);
  const mutationEpoch = useRef(0);
  const activeId = useRef(threadId);
  const pendingRef = useRef(pending);
  const drafts = useRef(new Map<string, Draft>());
  const readingScroll = useRef(new Map<string, number>());
  const withheldTurns = useRef(new Set<string>());
  const stickToEnd = useRef(true);
  const lastReadingRequest = useRef<ReadingContext | null | undefined>(undefined);
  const wasOpen = useRef(open);
  const lastWorkRequest = useRef<AssistantWorkScope | null | undefined>(undefined);
  activeId.current = threadId;
  pendingRef.current = pending;
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  const processing = Boolean(detail?.turns.some((turn) => turn.status === 'processing'));
  const locked = sending || processing || Boolean(pending);
  useEffect(() => {
    if (!workRequest || workRequest === lastWorkRequest.current || locked) return;
    lastWorkRequest.current = workRequest;
    setDraft((current) => ({ ...current, target: '', allow: false, work: workRequest }));
  }, [workRequest, locked]);
  const reading = draft.reading;
  const articleKey = reading ? `${reading.source_type}:${reading.source_id ?? reading.title}:${reading.version ?? (reading.content?.length ?? 0)}` : '';
  const markdown = useMemo(() => (reading?.content ? renderAssistantMarkdown(reading.content) : ''), [reading?.content]);

  useEffect(() => {
    const controller = new AbortController();
    void apiGet<{ items: AssistantRuntimeOption[]; api_available: boolean; work_available?: boolean }>('/api/assistant/runtimes', { ...options, signal: controller.signal }).then((result) => {
      if (controller.signal.aborted) return;
      const items = Array.isArray(result.items) ? result.items : [];
      setRuntimes(items);
      setWorkAvailable(Boolean(result.work_available));
      if (!pendingRef.current) {
        const ready = items.find((item) => item.supported && item.status === 'online');
        const elastic = items.find((item) => item.billing_source === 'team_cloud_runtime');
        if (elastic) setCloudRuntime((current) => current || elastic.status === 'available' || elastic.status === 'provisioning' || elastic.status === 'starting');
        if (!result.api_available && ready) setRuntime((current) => current ?? { worker_id: ready.worker_id, backend: ready.backend });
      }
    }).catch(() => { /* Older servers retain the existing API mode. */ });
    return () => controller.abort();
  }, [options, runtimeRefresh]);

  const remember = useCallback((id: string, request: Pending | null) => {
    try { sessionStorage.setItem(storageKey, JSON.stringify({ threadId: id, ...(request ? { pending: stripReadingContent(request) } : {}) })); }
    catch { /* Keep retry identity in memory if storage is unavailable. */ }
  }, [storageKey]);

  const showDetail = useCallback((next: AssistantDetail) => {
    if (!mounted.current || next.thread_id !== activeId.current) return;
    setDetail((current) => (current && JSON.stringify(current) === JSON.stringify(next) ? current : next));
    setProviderReady(next.provider_ready);
    const newlyWithheld = next.turns.filter((turn) => turn.context_available === false && !withheldTurns.current.has(turn.turn_id));
    if (newlyWithheld.length) {
      newlyWithheld.forEach((turn) => withheldTurns.current.add(turn.turn_id));
      drafts.current.clear(); setDraft((current) => ({ ...current, reading: null }));
      if (pendingRef.current && next.turns.some((turn) => turn.context_available === false && turn.request_key === pendingRef.current?.input.request_key)) {
        pendingRef.current = null; setPending(null); setDraft(emptyDraft()); remember(next.thread_id, null);
      }
    }
    setThreads((current) => [next, ...current.filter((item) => item.thread_id !== next.thread_id)]);
    const request = pendingRef.current;
    const turn = request && next.turns.find((item) => item.request_key === request.input.request_key);
    if (turn?.status === 'completed' || turn?.status === 'cancelled') {
      pendingRef.current = null; setPending(null); remember(next.thread_id, null);
      setDraft((current) => ({ ...current, text: '', allow: false, work: current.work?.objective_id || current.work?.file_read_only ? current.work : undefined }));
      setError('');
    } else if (turn?.status === 'failed') {
      setError(turn.error || (locale === 'en-US' ? 'The assistant could not finish. You can retry this request.' : '这次回答未完成，可以重试原请求。'));
    }
  }, [locale, remember]);

  const fail = useCallback((failure: unknown) => {
    if (!mounted.current) return;
    if (failure instanceof DOMException && failure.name === 'AbortError') return;
    if (failure instanceof AgentHubApiError && failure.code === 'ASSISTANT_CONTEXT_NOT_ALLOWED') {
      // This rejection occurs before creating a turn, so editing cannot replay
      // an accepted action. Unknown transport outcomes keep their exact key.
      pendingRef.current = null; setPending(null); remember(activeId.current, null);
      setError(locale === 'en-US' ? 'Allow model context in Privacy settings to discuss this source.' : '请在隐私设置中允许将此来源的内容发给模型，再继续讨论。');
    } else if (failure instanceof AgentHubApiError && failure.code === 'COMPANION_PROJECT_UNAVAILABLE') {
      pendingRef.current = null; setPending(null); remember(activeId.current, null); setConfigOpen(true);
      setError(locale === 'en-US' ? 'An associated project is no longer accessible. Update the companion settings.' : '关联项目的访问权限已改变，请在管家设置中更新关联。');
    } else if (failure instanceof AgentHubApiError && ['ASSISTANT_RUNTIME_UNAVAILABLE', 'ASSISTANT_WORKER_UPGRADE_REQUIRED'].includes(failure.code ?? '')) {
      pendingRef.current = null; setPending(null); remember(activeId.current, null);
      setError(failure.code === 'ASSISTANT_WORKER_UPGRADE_REQUIRED' ? (locale === 'en-US' ? 'Update AgentHub on the selected computer, then try again.' : '请更新所选电脑上的 AgentHub 后重试。') : (locale === 'en-US' ? 'This computer cannot run the selected engine. Choose another source.' : '所选电脑暂不能运行这个执行端，请选择其他来源。'));
    } else if (failure instanceof AgentHubApiError && ['ASSISTANT_TARGET_CHANGED', 'ASSISTANT_SOURCE_CHANGED', 'ASSISTANT_RETRY_LIMIT', 'ASSISTANT_BUSY', 'ASSISTANT_REQUEST_CONFLICT', 'ASSISTANT_SELECTION_INVALID', 'ASSISTANT_TEXT_REQUIRED', 'ASSISTANT_TARGET_REQUIRED'].includes(failure.code ?? '')) {
      pendingRef.current = null; setPending(null); remember(activeId.current, null);
      setDraft((current) => ({ ...current, allow: false, ...(failure.code === 'ASSISTANT_SOURCE_CHANGED' ? { reading: null } : {}), ...(failure.code === 'ASSISTANT_SELECTION_INVALID' && current.reading ? { reading: { ...current.reading, selection: undefined, anchor: undefined } } : {}), ...(failure.code === 'ASSISTANT_TARGET_CHANGED' ? { target: '' } : {}) }));
      setError(failure.code === 'ASSISTANT_SELECTION_INVALID' ? (locale === 'en-US' ? 'This quote no longer matches the article. Select the text again and resend.' : '选段与当前文章不一致，请重新选中文字后发送。') : locale === 'en-US' ? 'The conversation or source has changed. Review the current context before sending again.' : '当前对话、目标或来源已发生变化，请核对后重新发送。');
      setRefreshVersion((value) => value + 1);
    } else if (failure instanceof AgentHubApiError && [401, 403, 404, 410].includes(failure.status)) {
      setDetail(null); setThreads([]); setDraft(emptyDraft()); setPending(null); setDenied(true);
      try { sessionStorage.removeItem(storageKey); } catch { /* Optional storage. */ }
      setError(locale === 'en-US' ? 'This conversation is no longer available. Check access and refresh the page.' : '当前对话已不可访问，请确认空间和权限后刷新页面。');
    } else if (failure instanceof AgentHubApiError && failure.code === 'ASSISTANT_PROVIDER_UNAVAILABLE') {
      setProviderReady(false); setError(locale === 'en-US' ? 'The assistant model is unavailable. Ask the server administrator to configure it.' : '管家模型暂不可用，请联系管理员检查模型配置。');
    } else {
      setError(locale === 'en-US' ? 'Could not confirm the result. Your message is kept; retry uses the same request.' : '暂时无法确认结果。消息已保留，重试会继续同一次请求。');
    }
  }, [locale, storageKey, remember]);

  useEffect(() => {
    mounted.current = true;
    const unsubscribe = subscribeAccessLoss(() => {
      ++generation.current; setDenied(true); setDetail(null); setThreads([]); setDraft(emptyDraft()); setPending(null);
      drafts.current.clear(); pendingRef.current = null;
      try { sessionStorage.removeItem(storageKey); } catch { /* Optional storage. */ }
    });
    return () => { mounted.current = false; ++generation.current; unsubscribe(); };
  }, [storageKey]);

  useEffect(() => {
    const controller = new AbortController();
    void apiGet<{ threads: AssistantThread[]; provider_ready: boolean }>(base, { ...options, signal: controller.signal }).then((result) => {
      if (controller.signal.aborted) return;
      const availableThreads = (workRequest?.objective_id || workRequest?.file_read_only) ? result.threads.filter((item) => item.thread_id === activeId.current) : result.threads;
      setThreads(availableThreads); setProviderReady(result.provider_ready);
      const selected = availableThreads.some((item) => item.thread_id === activeId.current) ? activeId.current : availableThreads[0]?.thread_id ?? '';
      if (saved.current?.pending && saved.current.pending.threadId !== selected) { setPending(null); pendingRef.current = null; }
      activeId.current = selected; setThreadId(selected);
      if (!selected) setLoading(false);
    }).catch(fail).finally(() => { if (!controller.signal.aborted && !activeId.current) setLoading(false); });
    return () => controller.abort();
  }, [options, fail]);

  useEffect(() => {
    if (!threadId || denied) return;
    const controller = new AbortController();
    setLoading(true); setDetail(null);
    const readEpoch = mutationEpoch.current;
    void apiGet<AssistantDetail>(`${base}/${encodeURIComponent(threadId)}`, { ...options, signal: controller.signal }).then((next) => {
      if (controller.signal.aborted || readEpoch !== mutationEpoch.current) return;
      const request = pendingRef.current;
      if (request?.threadId === next.thread_id) {
        setDraft({ text: request.input.text, reading: request.input.reading ?? null, target: request.input.target_session_id ?? '', allow: request.input.allow_dispatch, work: request.input.work });
      }
      if (!request && next.companion) setRuntime(next.companion.runtime);
      showDetail(next); remember(next.thread_id, pendingRef.current);
    }).catch(fail).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [threadId, denied, options, showDetail, remember, fail, refreshVersion]);

  useEffect(() => {
    if (!threadId || denied || !detail) return;
    const active = processing || detail.turns.some((turn) => turn.dispatches.some((job) => ['queued', 'pending', 'running', 'leased', 'delivered'].includes(job.status))
      || turn.work_items?.some((item) => ['not_started', 'queued', 'running'].includes(item.execution_state) && item.control_state === 'running'));
    if (!open && !active) return;
    const interval = active ? 2500 : 10000;
    let stopped = false;
    let pollInFlight = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (pollInFlight) return;
      if (!active && document.visibilityState === 'hidden') {
        if (!stopped) timer = setTimeout(poll, interval);
        return;
      }
      pollInFlight = true;
      const readEpoch = mutationEpoch.current;
      try {
        const next = await apiGet<AssistantDetail>(`${base}/${encodeURIComponent(threadId)}`, options);
        if (!stopped && readEpoch === mutationEpoch.current) showDetail(next);
      } catch (failure) { if (!stopped) fail(failure); }
      finally {
        pollInFlight = false;
        if (!stopped) timer = setTimeout(poll, interval);
      }
    };
    const onVisibility = () => {
      if (document.visibilityState === 'visible' && !stopped && !pollInFlight) {
        clearTimeout(timer);
        void poll();
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    timer = setTimeout(poll, interval);
    return () => { stopped = true; clearTimeout(timer); document.removeEventListener('visibilitychange', onVisibility); };
  }, [threadId, denied, processing, detail, options, showDetail, fail, open]);

  useEffect(() => {
    if (!readingRequest || readingRequest === lastReadingRequest.current) return;
    lastReadingRequest.current = readingRequest;
    if (pendingRef.current) return;
    setDraft((current) => ({ ...current, reading: readingRequest })); setMobileView('reading');
  }, [readingRequest]);

  useEffect(() => {
    if (article.current) article.current.scrollTop = readingScroll.current.get(articleKey) ?? 0;
  }, [articleKey]);

  useEffect(() => {
    if (stickToEnd.current && conversation.current) conversation.current.scrollTop = conversation.current.scrollHeight;
  }, [detail?.turns, sending]);

  useEffect(() => {
    if (open && !wasOpen.current && threadId) setRefreshVersion((value) => value + 1);
    wasOpen.current = open;
    if (!open) return;
    const previous = document.activeElement as HTMLElement | null;
    dialog.current?.focus();
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => { document.body.style.overflow = previousOverflow; previous?.focus(); };
  }, [open]);

  const selectThread = (id: string) => {
    if (locked || id === threadId) return;
    drafts.current.set(threadId, draft); setDraft(drafts.current.get(id) ?? emptyDraft());
    setError(''); setThreadId(id); activeId.current = id; stickToEnd.current = true; remember(id, null);
  };

  const createThread = async () => {
    if (inFlight.current || locked || denied) return;
    inFlight.current = true; setLoading(true); setError('');
    const started = generation.current;
    try {
      const next = await apiPost<AssistantThread>(base, {}, csrfToken, options);
      if (!mounted.current || generation.current !== started) return;
      drafts.current.set(threadId, draft); setDraft({ ...emptyDraft(), reading: draft.reading, work: workRequest ?? undefined });
      setThreads((current) => [next, ...current]); activeId.current = next.thread_id; setThreadId(next.thread_id); remember(next.thread_id, null);
      return next.thread_id;
    } catch (failure) { if (generation.current === started) fail(failure); }
    finally { inFlight.current = false; if (mounted.current) setLoading(false); }
  };

  const send = async (event?: FormEvent) => {
    event?.preventDefault();
    if (inFlight.current || sending || processing || denied || loading || !inferenceReady) return;
    if (!pendingRef.current && (!draft.text.trim() || (draft.allow && !draft.target))) return;
    inFlight.current = true; setSending(true); setError(''); stickToEnd.current = true;
    const started = generation.current;
    try {
      let id = threadId;
      if (!id) {
        const created = await apiPost<AssistantThread>(base, {}, csrfToken, options);
        if (!mounted.current || generation.current !== started) return;
        id = created.thread_id; activeId.current = id; setThreadId(id); setThreads((current) => [created, ...current]);
      }
      const request = pendingRef.current ?? { threadId: id, input: {
        request_key: assistantRequestKey(), text: draft.text.trim(), allow_dispatch: draft.allow,
        ...(cloudRuntime ? { cloud_runtime: { profile: 'default' } } : runtime ? { runtime } : {}),
        ...(draft.work ? { work: draft.work } : {}),
        ...(draft.reading ? { reading: draft.reading } : {}), ...(draft.target ? { target_session_id: draft.target } : {}),
      } };
      pendingRef.current = request; setPending(request); remember(id, request);
      ++mutationEpoch.current;
      const next = await apiPost<AssistantDetail>(`${base}/${encodeURIComponent(id)}/turns`, request.input, csrfToken, { headers: { ...options.headers, Prefer: 'respond-async' } });
      ++mutationEpoch.current;
      if (mounted.current && generation.current === started) showDetail(next);
    } catch (failure) { if (generation.current === started) fail(failure); }
    finally { inFlight.current = false; if (mounted.current) setSending(false); }
  };

  const refresh = async () => {
    if (sending) return;
    setError('');
    const readEpoch = mutationEpoch.current;
    try {
      if (!threadId) {
        const next = await apiGet<{ provider_ready: boolean }>(base, options); if (mounted.current) setProviderReady(next.provider_ready);
      } else { const next = await apiGet<AssistantDetail>(`${base}/${encodeURIComponent(threadId)}`, options); if (readEpoch === mutationEpoch.current) showDetail(next); }
    }
    catch (failure) { fail(failure); }
  };

  const abandonFailed = () => {
    const previous = pendingRef.current;
    const turn = previous && detail?.turns.find((item) => item.request_key === previous.input.request_key);
    if (turn?.status !== 'failed') return;
    pendingRef.current = null; setPending(null); remember(threadId, null); setError('');
  };

  const captureSelection = () => {
    if (!reading || locked) return;
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || !article.current?.contains(selection.anchorNode) || !article.current.contains(selection.focusNode)) return;
    const quote = selection.toString().trim();
    if (!quote) return;
    const start = (reading.content ?? '').indexOf(quote);
    if (start < 0 || quote.length > 8000) { setSelectionNotice(t('请选择同一段中的文字，最多 8000 字。', 'Select text within one paragraph, up to 8,000 characters.')); return; }
    setSelectionNotice('');
    setDraft((current) => ({ ...current, reading: current.reading ? { ...current.reading, selection: quote, anchor: `char:${start}-${start + quote.length}` } : null }));
  };

  useEffect(() => {
    if (!open || !reading || locked) return;
    document.addEventListener('selectionchange', captureSelection);
    return () => document.removeEventListener('selectionchange', captureSelection);
  }, [open, reading, locked]);

  const lockedRef = useRef(locked);
  lockedRef.current = locked;
  const onOpenSessionRef = useRef(onOpenSession);
  onOpenSessionRef.current = onOpenSession;
  const onOpenWorkRef = useRef(onOpenWork);
  onOpenWorkRef.current = onOpenWork;
  const stableOpenSession = useCallback((sessionId: string) => onOpenSessionRef.current(sessionId), []);
  const stableOpenWork = useMemo(
    () => (onOpenWork ? (taskHeadId: string) => onOpenWorkRef.current?.(taskHeadId) : undefined),
    [Boolean(onOpenWork)],
  );

  const showSource = useCallback((source: ReadingContext) => {
    if (lockedRef.current) return;
    setDraft((current) => ({ ...current, reading: source })); setMobileView('reading');
    requestAnimationFrame(() => {
      const needle = source.selection?.trim();
      if (!needle || !article.current) return;
      const block = [...article.current.querySelectorAll('p, li, pre, h1, h2, h3, blockquote')].find((node) => node.textContent?.includes(needle));
      block?.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
    });
  }, []);

  const cancelTurn = useCallback((turnId: string) => {
    const id = activeId.current;
    if (!id) return;
    void apiPost<AssistantDetail>(`${base}/${encodeURIComponent(id)}/turns/${encodeURIComponent(turnId)}/cancel`, {}, csrfToken, options).then(showDetail).catch(fail);
  }, [csrfToken, fail, options, showDetail]);

  const handleKey = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key === 'Escape') { event.stopPropagation(); onClose(); }
    if (event.key !== 'Tab') return;
    const nodes = [...(dialog.current?.querySelectorAll<HTMLElement>('button:not(:disabled), select:not(:disabled), textarea:not(:disabled), input:not(:disabled), a[href]') ?? [])].filter((node) => node.getClientRects().length > 0);
    if (!nodes.length) return;
    if (event.shiftKey && (document.activeElement === nodes[0] || document.activeElement === dialog.current)) { event.preventDefault(); nodes.at(-1)?.focus(); }
    else if (!event.shiftKey && document.activeElement === nodes.at(-1)) { event.preventDefault(); nodes[0].focus(); }
  };

  const recoverableFailed = Boolean(pending && detail?.turns.some((turn) => turn.request_key === pending.input.request_key && turn.status === 'failed'));
  const fileReading = workRequest?.file_read_only === true;

  return <div className="assistant-backdrop" hidden={!open}>
    <section ref={dialog} className={`assistant-panel ${reading ? 'has-reading' : ''} ${configOpen ? 'config-open' : ''}`} role="dialog" aria-modal="true" data-dialog-focus="local" aria-label={t('AgentHub 管家', 'AgentHub assistant')} tabIndex={-1} onKeyDown={handleKey}>
      <header className="assistant-header">
        <div><Bot size={21} /><strong>{fileReading ? t('项目文件 · 只读', 'Project files · Read-only') : t('管家', 'Assistant')}</strong>
          {!fileReading ? <span>{t('找任务 · 读文章 · 跟进结果', 'Tasks · Reading · Results')}</span> : null}</div>
        <button type="button" className="icon-button" aria-label={t('关闭管家', 'Close assistant')} onClick={onClose}><X size={19} /></button>
      </header>
      <div className="assistant-toolbar">
        <label className="sr-only" htmlFor="assistant-thread">{t('管家对话', 'Assistant conversation')}</label>
        <select id="assistant-thread" value={threadId} disabled={locked || loading || denied} onChange={(event) => selectThread(event.target.value)}>
          {!threadId ? <option value="">{t('新对话', 'New conversation')}</option> : null}
          {threads.map((thread) => <option key={thread.thread_id} value={thread.thread_id}>{thread.title || t('新对话', 'New conversation')}</option>)}
        </select>
        <button type="button" onClick={() => void createThread()} disabled={locked || loading || denied}><Plus size={15} />{t('新对话', 'New')}</button>
        {!fileReading ? <button type="button" onClick={() => setImporting((value) => !value)} disabled={locked || denied || Boolean(workRequest?.objective_id)}><BookOpen size={15} />{t('粘贴文章', 'Paste article')}</button> : null}
        <button type="button" onClick={onPrivacy}>{t('隐私设置', 'Privacy')}</button>
        {!fileReading ? <button type="button" disabled={locked || loading || denied || Boolean(workRequest?.objective_id)} onClick={() => { void (async () => { if (threadId || await createThread()) setConfigOpen(true); })(); }}>{detail?.companion?.name || t('管家设置', 'Companion settings')}</button> : null}
      </div>
      {configOpen && threadId && !denied ? <CompanionSettings key={threadId} threadId={threadId} spaceId={spaceId} csrfToken={csrfToken} locale={locale} companion={detail?.companion} runtime={runtime} onClose={() => setConfigOpen(false)} onSaved={(profile) => { setConfigOpen(false); setRuntime(profile?.runtime ?? null); void refresh(); }} /> : null}
      <div className={fileReading ? 'assistant-toolbar assistant-file-source' : 'assistant-toolbar'}><label>{t('管家模型来源', 'Assistant model source')}<select aria-label={t('管家模型来源', 'Assistant model source')} disabled={locked || denied} value={cloudRuntime ? 'cloud-runtime' : runtime ? `${runtime.worker_id}:${runtime.backend}` : 'api'} onChange={(event) => {
        if (event.target.value === 'cloud-runtime') { setCloudRuntime(true); setRuntime(null); return; }
        setCloudRuntime(false);
        const selected = runtimes.find((item) => `${item.worker_id}:${item.backend}` === event.target.value);
        setRuntime(selected ? { worker_id: selected.worker_id, backend: selected.backend } : null);
      }}><option value="api">{t('服务器 API / 网关', 'Server API / gateway')}{!providerReady ? t(' · 未配置', ' · Not configured') : ''}</option>{runtimes.map((item) => <option key={`${item.worker_id}:${item.backend}`} value={item.billing_source === 'team_cloud_runtime' ? 'cloud-runtime' : `${item.worker_id}:${item.backend}`} disabled={!item.supported}>{item.worker_name} · {item.backend}{item.billing_source === 'team_cloud_runtime' ? t(' · 按需云机', ' · Elastic cloud') : ` · ${t('已有订阅', 'Existing subscription')}`}{!item.supported ? t(' · 需要更新', ' · Update required') : item.status !== 'online' && item.status !== 'available' ? ` · ${item.status}` : ''}</option>)}</select></label><small>{cloudRuntime ? t('第一次发送时启动云端执行机，空闲后自动停止。', 'Starts an elastic cloud worker on first send and stops it after idle time.') : runtime ? t('使用此电脑原生登录的订阅；费用未知。', 'Uses the native subscription on this computer; cost unknown.') : t('使用服务器配置的模型服务；费用未知。', 'Uses the server model service; cost unknown.')}</small></div>
      {!inferenceReady ? <div className="assistant-notice" role="status">{t('管家模型暂不可用，请检查所选电脑或模型配置。', 'The assistant model is unavailable. Check the selected computer or model configuration.')} <button type="button" onClick={() => { setRuntimeRefresh((value) => value + 1); void refresh(); }}>{t('重新检查', 'Check again')}</button></div> : null}
      {importing ? <form className="assistant-import" onSubmit={(event) => {
        event.preventDefault(); if (!articleDraft.content.trim() || locked) return;
        setDraft((current) => ({ ...current, reading: { source_type: 'pasted', title: articleDraft.title.trim() || t('粘贴的文章', 'Pasted article'), content: articleDraft.content } }));
        setImporting(false); setArticleDraft({ title: '', content: '' }); setMobileView('reading');
      }}>
        <label>{t('文章标题', 'Article title')}<input maxLength={160} value={articleDraft.title} onChange={(event) => setArticleDraft((current) => ({ ...current, title: event.target.value }))} /></label>
        <label>{t('文章正文', 'Article text')}<textarea rows={6} maxLength={32000} value={articleDraft.content} onChange={(event) => setArticleDraft((current) => ({ ...current, content: event.target.value }))} /></label>
        <div><small>{t('最多 32000 字；提问时会发送给当前配置的模型。', 'Up to 32,000 characters; sent to the configured model when you ask a question.')}</small><button type="submit" disabled={!articleDraft.content.trim()}>{t('开始阅读', 'Read article')}</button><button type="button" onClick={() => setImporting(false)}>{t('取消', 'Cancel')}</button></div>
      </form> : null}
      {reading ? <nav className="assistant-mobile-tabs" aria-label={t('阅读与对话', 'Reading and conversation')}>
        <button type="button" aria-pressed={mobileView === 'reading'} onClick={() => setMobileView('reading')}>{t('文章', 'Article')}</button>
        <button type="button" aria-pressed={mobileView === 'conversation'} onClick={() => setMobileView('conversation')}>{t('问答', 'Conversation')}{processing ? ' · …' : ''}</button>
      </nav> : null}
      <div className={`assistant-body view-${mobileView}`}>
        {reading ? <section className="assistant-reader" aria-label={t('当前文章', 'Current article')}>
          <header><div><strong>{reading.title}</strong><small>{reading.source_type === 'workspace_file' ? t('工作区文件', 'Workspace file') : reading.source_type === 'session_message' ? t('会话原文', 'Session message') : t('粘贴的文章', 'Pasted article')}{reading.version ? ` · ${reading.version.slice(0, 8)}` : ''}</small></div><button type="button" className="icon-button" disabled={locked} aria-label={t('关闭文章', 'Close article')} onClick={() => setDraft((current) => ({ ...current, reading: null }))}><X size={16} /></button></header>
          <p className="assistant-reader-hint">{t('选中文字即可引用；不选时讨论当前文章。', 'Select text to quote it, or ask about the whole article.')}</p>
          {selectionNotice ? <p role="status" className="assistant-reader-hint">{selectionNotice}</p> : null}
          <div ref={article} className="assistant-article rich-preview" onMouseUp={captureSelection} onTouchEnd={captureSelection} onKeyUp={captureSelection} onScroll={() => { if (article.current) readingScroll.current.set(articleKey, article.current.scrollTop); }} dangerouslySetInnerHTML={{ __html: markdown }} />
        </section> : null}
        <section className="assistant-chat" aria-label={t('管家问答', 'Assistant conversation')}>
          <div className="assistant-messages" ref={conversation} onScroll={() => { const node = conversation.current; if (node) stickToEnd.current = node.scrollHeight - node.scrollTop - node.clientHeight < 80; }} aria-busy={loading || sending || processing}>
            {loading ? <p className="empty">{t('正在恢复对话…', 'Restoring conversation…')}</p> : null}
            {!loading && !detail?.turns.length && !denied ? <div className="assistant-empty"><Bot size={30} />
              {fileReading ? <>
                <h2>{t('读取项目文件', 'Read a project file')}</h2>
                <p>{t('输入项目内的相对路径，例如 README.md。', 'Enter a path relative to the project, such as README.md.')}</p>
              </> : <>
                <h2>{t('今天想推进什么？', 'What would you like to move forward?')}</h2>
                <p>{t('可以问任务进展，也可以打开文章，边读边聊。', 'Ask about a task, or open an article and discuss it as you read.')}</p>
                <button type="button" disabled={locked} onClick={() => setDraft((current) => ({ ...current, text: t('帮我看看当前有哪些任务在进行。', 'Which tasks are in progress?') }))}>{t('看看任务进展', 'Check task progress')}</button>
              </>}
            </div> : null}
            {detail?.turns.map((turn) => (
              <AssistantTurnItem
                key={turn.turn_id}
                turn={turn}
                locked={locked}
                locale={locale}
                onShowSource={showSource}
                onCancelTurn={cancelTurn}
                onOpenSession={stableOpenSession}
                onOpenWork={stableOpenWork}
              />
            ))}
            {sending && !detail?.turns.some((turn) => turn.request_key === pending?.input.request_key) ? <p role="status">{t('正在发送…', 'Sending…')}</p> : null}
          </div>
        </section>
      </div>
      <form className="assistant-composer" onSubmit={(event) => void send(event)}>
        {draft.work?.file_read_only ? <p role="status">{t('本轮只读云端项目文件', 'This request can only read files from the selected cloud project')}</p> : workAvailable || draft.work ? <ProjectDispatch spaceId={spaceId} locale={locale} disabled={locked || denied || !canDispatch} value={draft.work} authorityCeiling={workRequest?.authority} onChange={(work) => setDraft((current) => ({ ...current, work }))} /> : null}
        {error ? <div className="assistant-error" role="alert"><span>{error}</span>{pending && !processing && !denied ? <button type="button" disabled={sending} onClick={() => void refresh()}>{t('核对结果', 'Check result')}</button> : null}{recoverableFailed ? <button type="button" disabled={sending} onClick={abandonFailed}>{t('修改后重发', 'Edit request')}</button> : null}</div> : null}
        {reading ? <div className="assistant-quote"><button type="button" onClick={() => showSource(reading)}><BookOpen size={14} /><span><strong>{reading.title}</strong><small>{reading.selection || t('引用当前文章', 'Using this article')}</small></span></button><button type="button" disabled={locked} aria-label={t('移除引用', 'Remove reference')} onClick={() => setDraft((current) => ({ ...current, reading: null }))}><X size={15} /></button>{reading.selection ? <button type="button" disabled={locked} onClick={() => setDraft((current) => ({ ...current, reading: current.reading ? { ...current.reading, selection: undefined, anchor: undefined } : null }))}>{t('改用全文', 'Whole article')}</button> : null}</div> : null}
        {!workRequest?.objective_id && !workRequest?.file_read_only ? <div className="assistant-target"><label>{t('目标任务', 'Target task')}<select value={draft.target} disabled={locked || denied} onChange={(event) => setDraft((current) => ({ ...current, target: event.target.value, allow: false }))}><option value="">{t('由管家查找', 'Let the assistant find it')}</option>{sessions.map((session) => <option key={session.session_id} value={session.session_id}>{session.display_title || session.title} · {session.worker_id}</option>)}</select></label><label><input type="checkbox" checked={draft.allow} disabled={!canDispatch || !draft.target || locked || denied} onChange={(event) => setDraft((current) => ({ ...current, allow: event.target.checked }))} />{t('允许本次向此任务发送指令', 'Allow this request to send instructions to this task')}</label></div> : null}
        <div className="assistant-input-row"><textarea aria-label={t('给管家的消息', 'Message to assistant')} placeholder={fileReading ? t('例如，读取 README.md…', 'For example, read README.md…') : reading ? t('问问这篇文章，或把建议交给任务…', 'Ask about this article, or send an idea to a task…') : t('找任务、问进展，或交代下一步…', 'Find a task, ask for progress, or plan the next step…')} rows={2} maxLength={8000} value={draft.text} disabled={locked || denied} onChange={(event) => setDraft((current) => ({ ...current, text: event.target.value }))} onKeyDown={(event) => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); void send(); } }} /><button type="submit" disabled={loading || sending || processing || denied || !inferenceReady || (!pending && !draft.text.trim())}><Send size={17} />{sending || processing ? t('处理中', 'Working') : pending ? t('重试原请求', 'Retry request') : t('发送', 'Send')}</button></div>
        {mobileView === 'reading' && reading && detail?.turns.length ? <button className="assistant-show-answer" type="button" onClick={() => setMobileView('conversation')}><ChevronLeft size={13} />{t('查看管家回答', 'View assistant response')}</button> : null}
      </form>
    </section>
  </div>;
}
