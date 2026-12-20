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
import { classifyHostedSendError, cloudPhase, quotaView } from '../hosted/hostedApi';
import { useHostedRuntime } from '../hosted/useHostedRuntime';
import { CloudRuntimeBar, cloudPhaseLabel } from '../hosted/CloudRuntimeBar';
import { hostedTaskSuggestions } from '../hosted/HostedStart';

interface Props {
  userId: string;
  spaceId: string;
  csrfToken: string;
  locale: LocaleCode;
  open: boolean;
  readingRequest?: ReadingContext | null;
  workRequest?: AssistantWorkScope | null;
  /** Hosted members start on their own cloud machine without choosing a source. */
  hostedCloud?: boolean;
  /** The server reports hosted usage for this member. */
  usageEnabled?: boolean;
  /** Text handed over from the landing surface; each token is applied once. */
  draftRequest?: { text: string; token: number } | null;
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
  /** Shown while the turn waits for its cloud machine instead of a generic queue message. */
  waitingHint?: string;
  /** The machine is still starting, so an expired wait is not presented as a failure. */
  waiting?: boolean;
  onShowSource: (source: ReadingContext) => void;
  onCancelTurn: (turnId: string) => void;
  onOpenSession: (sessionId: string) => void;
  onOpenWork?: (taskHeadId: string) => void;
}

const AssistantTurnItem = memo(function AssistantTurnItem({
  turn,
  locked,
  locale,
  waitingHint,
  waiting = false,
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
    <div className="assistant-answer"><strong><Bot size={15} />{t('管家', 'Assistant')}</strong>{turn.context_available === false ? <p>{t('来源权限已变更，原引用及回答已隐藏。', 'Source access changed. The reference and answer are hidden.')}</p> : renderedAnswer ? <div className="rich-preview" dangerouslySetInnerHTML={{ __html: renderedAnswer }} /> : waitingHint ? <p role="status">{waitingHint}</p> : turn.status !== 'processing' ? <p>{t('这次回答未完成。', 'This response did not complete.')}</p> : !turn.inference ? <p role="status">{turn.api_progress?.stage === 'calling' ? t('模型正在回答…', 'The model is responding…') : t('已收到，等待开始推理。', 'Received. Waiting to start inference.')}</p> : null}
      {turn.api_progress ? <small>{t('API 服务', 'API service')} · {turn.api_progress.model} · {t('费用未知', 'Cost unknown')} · {t('第', 'Round')} {turn.api_progress.round} {t('轮', '')}</small> : null}
      {turn.status === 'failed' && !waiting ? <p className="assistant-turn-error">{t('回答失败', 'Response failed')}{turn.error ? ` · ${turn.error}` : ''}</p> : null}
      {turn.status === 'cancelled' ? <p>{t('已停止本轮推理。', 'This response was stopped.')}</p> : null}
      {turn.status === 'processing' || waiting ? <button type="button" onClick={() => onCancelTurn(turn.turn_id)}>{t('停止本轮推理', 'Stop this response')}</button> : null}
      {turn.inference ? <><ReceiptView receipt={turn.inference.receipt} locale={locale} cloud={Boolean(turn.inference.source.cloud_runtime)} />{turn.inference.source.cloud_runtime
        ? <small>{t('云端执行机', 'Cloud machine')} · {turn.inference.source.model || t('默认模型', 'Default model')}</small>
        : <small>{t('已有订阅', 'Existing subscription')} · {turn.inference.source.model || t('原生默认模型', 'Native default model')} · {t('具体账号与费用未知', 'Account and cost unknown')}</small>}</> : null}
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

function AssistantConversation({ userId, spaceId, csrfToken, locale, open, readingRequest, workRequest, hostedCloud = false, usageEnabled = false, draftRequest, sessions, canDispatch = true, onClose, onOpenSession, onOpenWork, onPrivacy }: Props) {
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
  // A hosted member, or a restored cloud request, keeps the cloud machine as the source.
  const [cloudRuntime, setCloudRuntime] = useState(Boolean(hostedCloud || saved.current?.pending?.input.cloud_runtime));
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
  const lastDraftRequest = useRef<number | null>(null);
  // Once the member picks a model source, later refreshes never switch it back.
  const sourceChosen = useRef(false);
  const detailRef = useRef(detail);
  activeId.current = threadId;
  pendingRef.current = pending;
  detailRef.current = detail;
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  const processing = Boolean(detail?.turns.some((turn) => turn.status === 'processing'));
  const pendingTurn = pending ? detail?.turns.find((turn) => turn.request_key === pending.input.request_key) : undefined;
  const cloudPending = Boolean(pending?.input.cloud_runtime);
  // A cloud request stays unresolved until its turn runs, completes or fails with a result.
  const pendingAwaitsMachine = cloudPending && (sending || !pendingTurn || pendingTurn.status === 'processing'
    || (pendingTurn.status === 'failed' && !pendingTurn.inference && !pendingTurn.answer));
  // The machine and usage are only read while the cloud machine is the chosen source.
  const hostedRuntime = useHostedRuntime({
    enabled: cloudRuntime && !denied,
    usageEnabled: usageEnabled && !denied,
    spaceId,
    csrfToken,
    visible: open,
    urgent: pendingAwaitsMachine,
  });
  const refreshHosted = useRef(hostedRuntime.refresh);
  refreshHosted.current = hostedRuntime.refresh;
  const phase = cloudPhase(hostedRuntime.snapshot);
  const lastPhase = useRef(phase);
  const quota = quotaView(hostedRuntime.usage);
  // While the machine is still starting, or has only just come up, an expired wait
  // keeps its place instead of being shown as a failure.
  const [cloudSettling, setCloudSettling] = useState(false);
  const cloudWaiting = Boolean(cloudPending && hostedRuntime.loaded && (phase === 'starting' || cloudSettling)
    && pendingTurn?.status === 'failed' && !pendingTurn.inference && !pendingTurn.answer);
  const busy = processing || cloudWaiting;
  const cloudBlocked = cloudRuntime && hostedRuntime.loaded && phase === 'unavailable';
  const quotaBlocked = cloudRuntime && quota.turnsExhausted && !pending;
  const inferenceReady = cloudRuntime
    ? !cloudBlocked
    : runtime ? runtimes.some((item) => item.worker_id === runtime.worker_id && item.backend === runtime.backend && item.supported) : providerReady;
  const locked = sending || busy || Boolean(pending);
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
        // The cloud machine is only ever used through its lease, never as a plain computer.
        const ready = items.find((item) => item.supported && item.status === 'online' && item.billing_source !== 'team_cloud_runtime');
        const elastic = items.find((item) => item.billing_source === 'team_cloud_runtime');
        if (elastic && !sourceChosen.current) setCloudRuntime((current) => current || ['available', 'provisioning', 'starting', 'online', 'idle'].includes(elastic.status));
        // A hosted member's own computer is used only after they choose it.
        if (!result.api_available && ready && !hostedCloud) setRuntime((current) => current ?? { worker_id: ready.worker_id, backend: ready.backend });
      }
    }).catch(() => { /* Older servers retain the existing API mode. */ });
    return () => controller.abort();
  }, [options, runtimeRefresh, hostedCloud]);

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
      // A finished cloud task changes both the machine's idle clock and the usage count.
      if (request?.input.cloud_runtime) void refreshHosted.current();
    } else if (turn?.status === 'failed') {
      setError(turn.error || (locale === 'en-US' ? 'The assistant could not finish. You can retry this request.' : '这次回答未完成，可以重试原请求。'));
    } else if (turn?.status === 'processing') {
      // The server confirmed the request is running, so an earlier uncertainty no longer applies.
      setError('');
    }
  }, [locale, remember]);

  const fail = useCallback((failure: unknown) => {
    if (!mounted.current) return;
    if (failure instanceof DOMException && failure.name === 'AbortError') return;
    const hostedIssue = classifyHostedSendError(failure);
    if (hostedIssue === 'rate_limited') {
      setError(locale === 'en-US' ? 'Too many requests. Wait a moment, then retry.' : '操作太频繁，请稍等片刻再重试。');
      return;
    }
    if (hostedIssue) {
      // These rejections happen before a turn is created. A request the server
      // already accepted on an earlier attempt keeps its key, so a retry cannot duplicate it.
      const key = pendingRef.current?.input.request_key;
      if (!key || !detailRef.current?.turns.some((turn) => turn.request_key === key)) {
        pendingRef.current = null; setPending(null); remember(activeId.current, null);
      }
      setError(hostedIssue === 'quota'
        ? (locale === 'en-US' ? 'The task allowance is used up, so cloud tasks cannot start right now. Retry once it is restored, or contact your space administrator to adjust it.' : '任务额度已用完，暂时无法发起云端任务。额度恢复后可以重试；如需调整，请联系空间管理员。')
        : hostedIssue === 'cloud_disabled'
          ? (locale === 'en-US' ? 'Cloud execution is not available yet. Contact your space administrator or choose another model source.' : '云端执行环境尚未开通。请联系空间管理员，或改用其他模型来源。')
          : (locale === 'en-US' ? 'The cloud machine did not start this time. You can retry now; if it keeps failing, contact your space administrator.' : '云端执行机这次没有启动成功。可以直接重试；若多次失败，请联系空间管理员。'));
      void refreshHosted.current();
      return;
    }
    if (failure instanceof AgentHubApiError && failure.code === 'ASSISTANT_CONTEXT_NOT_ALLOWED') {
      // This rejection occurs before creating a turn, so editing cannot replay
      // an accepted action. Unknown transport outcomes keep their exact key.
      pendingRef.current = null; setPending(null); remember(activeId.current, null);
      setError(locale === 'en-US' ? 'Allow model context in Privacy settings to discuss this source.' : '请在隐私设置中允许将此来源的内容发给模型，再继续讨论。');
    } else if (failure instanceof AgentHubApiError && failure.code === 'COMPANION_PROJECT_UNAVAILABLE') {
      pendingRef.current = null; setPending(null); remember(activeId.current, null); setConfigOpen(true);
      setError(locale === 'en-US' ? 'An associated project is no longer accessible. Update the companion settings.' : '关联项目的访问权限已改变，请在管家设置中更新关联。');
    } else if (failure instanceof AgentHubApiError && ['ASSISTANT_RUNTIME_UNAVAILABLE', 'ASSISTANT_WORKER_UPGRADE_REQUIRED'].includes(failure.code ?? '')) {
      const usedCloud = Boolean(pendingRef.current?.input.cloud_runtime);
      pendingRef.current = null; setPending(null); remember(activeId.current, null);
      setError(failure.code === 'ASSISTANT_WORKER_UPGRADE_REQUIRED'
        ? (locale === 'en-US' ? 'Update AgentHub on the selected computer, then try again.' : '请更新所选电脑上的 AgentHub 后重试。')
        : usedCloud
          ? (locale === 'en-US' ? 'The cloud machine was reclaimed or is unavailable. Send the task again to start a new one.' : '云端执行机已回收或暂不可用。重新发送任务即可启动新的执行机。')
          : (locale === 'en-US' ? 'This computer cannot run the selected engine. Choose another source.' : '所选电脑暂不能运行这个执行端，请选择其他来源。'));
      if (usedCloud) void refreshHosted.current();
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
    const active = busy || detail.turns.some((turn) => turn.dispatches.some((job) => ['queued', 'pending', 'running', 'leased', 'delivered'].includes(job.status))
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
  }, [threadId, denied, busy, detail, options, showDetail, fail, open]);

  useEffect(() => {
    if (!readingRequest || readingRequest === lastReadingRequest.current) return;
    lastReadingRequest.current = readingRequest;
    if (pendingRef.current) return;
    setDraft((current) => ({ ...current, reading: readingRequest })); setMobileView('reading');
  }, [readingRequest]);

  useEffect(() => {
    if (!draftRequest || draftRequest.token === lastDraftRequest.current) return;
    lastDraftRequest.current = draftRequest.token;
    if (pendingRef.current || !draftRequest.text) return;
    // A suggestion never replaces something the member already started writing.
    setDraft((current) => (current.text.trim() ? current : { ...current, text: draftRequest.text }));
  }, [draftRequest]);

  useEffect(() => {
    if (hostedCloud && !sourceChosen.current && !pendingRef.current) setCloudRuntime(true);
  }, [hostedCloud]);

  useEffect(() => {
    const previous = lastPhase.current;
    if (previous === phase) return undefined;
    lastPhase.current = phase;
    if (!cloudPending || !threadId || denied) return undefined;
    // The machine changed state, so the waiting request is read again instead of waiting
    // for the next poll. Coming out of a start, the server first needs a moment to hand
    // the saved task to the machine.
    const settling = previous === 'starting' && (phase === 'ready' || phase === 'idle');
    if (settling) setCloudSettling(true);
    let cancelled = false;
    const timer = setTimeout(() => {
      const readEpoch = mutationEpoch.current;
      void apiGet<AssistantDetail>(`${base}/${encodeURIComponent(threadId)}`, options)
        .then((next) => { if (!cancelled && readEpoch === mutationEpoch.current) showDetail(next); })
        .catch((failure) => { if (!cancelled) fail(failure); })
        .finally(() => { if (!cancelled) setCloudSettling(false); });
    }, settling ? 1500 : 0);
    return () => { cancelled = true; clearTimeout(timer); setCloudSettling(false); };
  }, [phase, cloudPending, threadId, denied, options, showDetail, fail]);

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
    if (inFlight.current || sending || busy || denied || loading || !inferenceReady || quotaBlocked) return;
    if (!pendingRef.current && (!draft.text.trim() || (draft.allow && !draft.target))) return;
    inFlight.current = true; setSending(true); setError(''); stickToEnd.current = true;
    const started = generation.current;
    let usesCloud = false;
    try {
      let id = threadId;
      if (!id) {
        const created = await apiPost<AssistantThread>(base, {}, csrfToken, options);
        if (!mounted.current || generation.current !== started) return;
        id = created.thread_id; activeId.current = id; setThreadId(id); setThreads((current) => [created, ...current]);
      }
      const request: Pending = pendingRef.current ?? { threadId: id, input: {
        request_key: assistantRequestKey(), text: draft.text.trim(), allow_dispatch: draft.allow,
        ...(cloudRuntime ? { cloud_runtime: { profile: 'default' } } : runtime ? { runtime } : {}),
        ...(draft.work ? { work: draft.work } : {}),
        ...(draft.reading ? { reading: draft.reading } : {}), ...(draft.target ? { target_session_id: draft.target } : {}),
      } };
      pendingRef.current = request; setPending(request); remember(id, request);
      usesCloud = Boolean(request.input.cloud_runtime);
      ++mutationEpoch.current;
      const next = await apiPost<AssistantDetail>(`${base}/${encodeURIComponent(id)}/turns`, request.input, csrfToken, { headers: { ...options.headers, Prefer: 'respond-async' } });
      ++mutationEpoch.current;
      if (mounted.current && generation.current === started) showDetail(next);
    } catch (failure) { if (generation.current === started) fail(failure); }
    finally {
      inFlight.current = false;
      if (mounted.current) setSending(false);
      // Sending is what starts or wakes the machine, so its state is read again right away.
      if (usesCloud && mounted.current) void refreshHosted.current();
    }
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
    void apiPost<AssistantDetail>(`${base}/${encodeURIComponent(id)}/turns/${encodeURIComponent(turnId)}/cancel`, {}, csrfToken, options).then(showDetail).catch(fail)
      .finally(() => { if (mounted.current) void refreshHosted.current(); });
  }, [csrfToken, fail, options, showDetail]);

  const handleKey = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key === 'Escape') { event.stopPropagation(); onClose(); }
    if (event.key !== 'Tab') return;
    const nodes = [...(dialog.current?.querySelectorAll<HTMLElement>('button:not(:disabled), select:not(:disabled), textarea:not(:disabled), input:not(:disabled), a[href]') ?? [])].filter((node) => node.getClientRects().length > 0);
    if (!nodes.length) return;
    if (event.shiftKey && (document.activeElement === nodes[0] || document.activeElement === dialog.current)) { event.preventDefault(); nodes.at(-1)?.focus(); }
    else if (!event.shiftKey && document.activeElement === nodes.at(-1)) { event.preventDefault(); nodes[0].focus(); }
  };

  const recoverableFailed = Boolean(!cloudWaiting && pending && detail?.turns.some((turn) => turn.request_key === pending.input.request_key && turn.status === 'failed'));
  const fileReading = workRequest?.file_read_only === true;
  const visibleError = cloudWaiting ? '' : error;
  const hostedStart = hostedCloud && cloudRuntime && !fileReading && !workRequest?.objective_id;
  const cloudListed = runtimes.some((item) => item.billing_source === 'team_cloud_runtime');
  // A hosted member is not offered a server model service that nobody configured.
  const apiSourceListed = !(hostedCloud && !providerReady && (cloudRuntime || runtime));
  const cloudSourceSuffix = hostedRuntime.loaded && !['standby', 'ready', 'unavailable'].includes(phase) ? ` · ${cloudPhaseLabel(phase, locale)}` : '';
  const cloudBusy = busy && (cloudPending || Boolean(detail?.turns.some((turn) => turn.status === 'processing' && turn.inference?.source.cloud_runtime)));
  const cloudWaitHint = !hostedRuntime.loaded
    ? t('正在准备云端执行机…', 'Preparing the cloud machine…')
    : phase === 'ready' || phase === 'idle'
      ? t('云端执行机已就绪，正在开始处理…', 'The cloud machine is ready and is picking up the task…')
      : t('云端执行机正在启动，首次启动通常需要几分钟。任务已保存，就绪后会自动开始。', 'The cloud machine is starting. The first start usually takes a few minutes. Your task is saved and begins as soon as it is ready.');

  return <div className="assistant-backdrop" hidden={!open}>
    <section ref={dialog} className={`assistant-panel ${reading ? 'has-reading' : ''} ${configOpen ? 'config-open' : ''}`} role="dialog" aria-modal="true" data-dialog-focus="local" aria-label={t('AgentHub 管家', 'AgentHub assistant')} tabIndex={-1} onKeyDown={handleKey}>
      <header className="assistant-header">
        <div><Bot size={21} /><strong>{fileReading ? t('项目文件 · 只读', 'Project files · Read-only') : t('管家', 'Assistant')}</strong>
          {!fileReading ? <span>{t('找任务 · 读文章 · 跟进结果', 'Tasks · Reading · Results')}</span> : null}</div>
        <button type="button" className="icon-button" aria-label={t('关闭管家', 'Close assistant')} onClick={onClose}><X size={19} /></button>
      </header>
      <div className="assistant-toolbar assistant-thread-actions">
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
      <div className={fileReading ? 'assistant-toolbar assistant-model-source assistant-file-source' : 'assistant-toolbar assistant-model-source'}><label>{t('管家模型来源', 'Assistant model source')}<select aria-label={t('管家模型来源', 'Assistant model source')} disabled={locked || denied} value={cloudRuntime ? 'cloud-runtime' : runtime ? `${runtime.worker_id}:${runtime.backend}` : 'api'} onChange={(event) => {
        sourceChosen.current = true;
        if (event.target.value === 'cloud-runtime') { setCloudRuntime(true); setRuntime(null); return; }
        setCloudRuntime(false);
        const selected = runtimes.find((item) => item.billing_source !== 'team_cloud_runtime' && `${item.worker_id}:${item.backend}` === event.target.value);
        setRuntime(selected ? { worker_id: selected.worker_id, backend: selected.backend } : null);
      }}>{apiSourceListed ? <option value="api">{t('服务器 API / 网关', 'Server API / gateway')}{!providerReady ? t(' · 未配置', ' · Not configured') : ''}</option> : null}{cloudRuntime && !cloudListed ? <option value="cloud-runtime">{t('云端执行机 · 按需启动', 'Cloud machine · On demand')}</option> : null}{runtimes.map((item) => {
        const cloud = item.billing_source === 'team_cloud_runtime';
        return <option key={`${item.worker_id}:${item.backend}`} value={cloud ? 'cloud-runtime' : `${item.worker_id}:${item.backend}`} disabled={!item.supported}>{
          cloud
            ? [item.model || (!hostedCloud && item.backend), t('按需云机', 'On-demand cloud')].filter(Boolean).join(' · ')
            : [item.worker_name, item.backend, t('已有订阅', 'Existing subscription')].join(' · ')
        }{!item.supported ? t(' · 需要更新', ' · Update required') : cloud ? cloudSourceSuffix : item.status !== 'online' && item.status !== 'available' ? ` · ${item.status}` : ''}</option>;
      })}</select></label><small>{cloudRuntime ? t('云端执行机按需启动、空闲后自动关停，不会读取你电脑上的文件。', 'The cloud machine starts on demand, stops when idle, and never reads files on your computer.') : runtime ? t('使用此电脑原生登录的订阅；费用未知。', 'Uses the native subscription on this computer; cost unknown.') : t('使用服务器配置的模型服务；费用未知。', 'Uses the server model service; cost unknown.')}</small></div>
      {cloudRuntime && !denied ? <div className="assistant-cloud"><CloudRuntimeBar locale={locale} runtime={hostedRuntime} canOperate={canDispatch} busy={cloudBusy} /></div> : null}
      {!inferenceReady ? <div className="assistant-notice" role="status">{cloudBlocked
        ? t('云端执行环境暂不可用。请联系空间管理员，或在上方改用其他模型来源。', 'Cloud execution is not available. Contact your space administrator, or choose another model source above.')
        : t('管家模型暂不可用，请检查所选电脑或模型配置。', 'The assistant model is unavailable. Check the selected computer or model configuration.')} <button type="button" onClick={() => { setRuntimeRefresh((value) => value + 1); void refresh(); void hostedRuntime.refresh(); }}>{t('重新检查', 'Check again')}</button></div> : null}
      {inferenceReady && quotaBlocked ? <div className="assistant-notice" role="status">{t('任务额度已用完，新的云端任务暂时无法发送。', 'The task allowance is used up, so new cloud tasks cannot be sent right now.')} <button type="button" onClick={() => void hostedRuntime.refresh()}>{t('刷新用量', 'Refresh usage')}</button></div> : null}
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
        <button type="button" aria-pressed={mobileView === 'conversation'} onClick={() => setMobileView('conversation')}>{t('问答', 'Conversation')}{busy ? ' · …' : ''}</button>
      </nav> : null}
      <div className={`assistant-body view-${mobileView}`}>
        {reading ? <section className="assistant-reader" aria-label={t('当前文章', 'Current article')}>
          <header><div><strong>{reading.title}</strong><small>{reading.source_type === 'workspace_file' ? t('工作区文件', 'Workspace file') : reading.source_type === 'session_message' ? t('会话原文', 'Session message') : t('粘贴的文章', 'Pasted article')}{reading.version ? ` · ${reading.version.slice(0, 8)}` : ''}</small></div><button type="button" className="icon-button" disabled={locked} aria-label={t('关闭文章', 'Close article')} onClick={() => setDraft((current) => ({ ...current, reading: null }))}><X size={16} /></button></header>
          <p className="assistant-reader-hint">{t('选中文字即可引用；不选时讨论当前文章。', 'Select text to quote it, or ask about the whole article.')}</p>
          {selectionNotice ? <p role="status" className="assistant-reader-hint">{selectionNotice}</p> : null}
          <div ref={article} className="assistant-article rich-preview" onMouseUp={captureSelection} onTouchEnd={captureSelection} onKeyUp={captureSelection} onScroll={() => { if (article.current) readingScroll.current.set(articleKey, article.current.scrollTop); }} dangerouslySetInnerHTML={{ __html: markdown }} />
        </section> : null}
        <section className="assistant-chat" aria-label={t('管家问答', 'Assistant conversation')}>
          <div className="assistant-messages" ref={conversation} onScroll={() => { const node = conversation.current; if (node) stickToEnd.current = node.scrollHeight - node.scrollTop - node.clientHeight < 80; }} aria-busy={loading || sending || busy}>
            {loading ? <p className="empty">{t('正在恢复对话…', 'Restoring conversation…')}</p> : null}
            {!loading && !detail?.turns.length && !denied ? <div className="assistant-empty"><Bot size={30} />
              {fileReading ? <>
                <h2>{t('读取项目文件', 'Read a project file')}</h2>
                <p>{t('输入项目内的相对路径，例如 README.md。', 'Enter a path relative to the project, such as README.md.')}</p>
              </> : hostedStart ? <>
                <h2>{t('从一项具体的工作开始', 'Start with one concrete task')}</h2>
                <p>{t('直接描述要完成的事。发送后，云端执行机按需启动并开始处理，无需安装或配置。', 'Describe what you want done. After you send it, a cloud machine starts on demand and gets to work. Nothing to install or configure.')}</p>
                <div className="assistant-suggestions" role="group" aria-label={t('可以这样开始', 'Ways to start')}>
                  {hostedTaskSuggestions(locale).map((suggestion) => <button type="button" key={suggestion} disabled={locked} onClick={() => setDraft((current) => ({ ...current, text: suggestion }))}>{suggestion}</button>)}
                </div>
              </> : <>
                <h2>{t('今天想推进什么？', 'What would you like to move forward?')}</h2>
                <p>{t('可以问任务进展，也可以打开文章，边读边聊。', 'Ask about a task, or open an article and discuss it as you read.')}</p>
                <button type="button" disabled={locked} onClick={() => setDraft((current) => ({ ...current, text: t('帮我看看当前有哪些任务在进行。', 'Which tasks are in progress?') }))}>{t('看看任务进展', 'Check task progress')}</button>
              </>}
            </div> : null}
            {detail?.turns.map((turn) => {
              // Only the request sent from this panel is known to be waiting on the cloud machine.
              const awaitingMachine = cloudPending && turn.request_key === pending?.input.request_key
                && !turn.inference && !turn.answer && (turn.status === 'processing' || cloudWaiting);
              return (
                <AssistantTurnItem
                  key={turn.turn_id}
                  turn={turn}
                  locked={locked}
                  locale={locale}
                  waitingHint={awaitingMachine ? cloudWaitHint : undefined}
                  waiting={awaitingMachine && cloudWaiting}
                  onShowSource={showSource}
                  onCancelTurn={cancelTurn}
                  onOpenSession={stableOpenSession}
                  onOpenWork={stableOpenWork}
                />
              );
            })}
            {sending && !detail?.turns.some((turn) => turn.request_key === pending?.input.request_key) ? <p role="status">{t('正在发送…', 'Sending…')}</p> : null}
          </div>
        </section>
      </div>
      <form className="assistant-composer" onSubmit={(event) => void send(event)}>
        {draft.work?.file_read_only ? <p role="status">{t('本轮只读云端项目文件', 'This request can only read files from the selected cloud project')}</p> : workAvailable || draft.work ? <ProjectDispatch spaceId={spaceId} locale={locale} disabled={locked || denied || !canDispatch} value={draft.work} authorityCeiling={workRequest?.authority} onChange={(work) => setDraft((current) => ({ ...current, work }))} /> : null}
        {visibleError ? <div className="assistant-error" role="alert"><span>{visibleError}</span>{pending && !busy && !denied ? <button type="button" disabled={sending} onClick={() => void refresh()}>{t('核对结果', 'Check result')}</button> : null}{recoverableFailed ? <button type="button" disabled={sending} onClick={abandonFailed}>{t('修改后重发', 'Edit request')}</button> : null}</div> : null}
        {reading ? <div className="assistant-quote"><button type="button" onClick={() => showSource(reading)}><BookOpen size={14} /><span><strong>{reading.title}</strong><small>{reading.selection || t('引用当前文章', 'Using this article')}</small></span></button><button type="button" disabled={locked} aria-label={t('移除引用', 'Remove reference')} onClick={() => setDraft((current) => ({ ...current, reading: null }))}><X size={15} /></button>{reading.selection ? <button type="button" disabled={locked} onClick={() => setDraft((current) => ({ ...current, reading: current.reading ? { ...current.reading, selection: undefined, anchor: undefined } : null }))}>{t('改用全文', 'Whole article')}</button> : null}</div> : null}
        {!workRequest?.objective_id && !workRequest?.file_read_only && (!hostedStart || sessions.length > 0 || draft.target) ? <div className="assistant-target"><label>{t('目标任务', 'Target task')}<select value={draft.target} disabled={locked || denied} onChange={(event) => setDraft((current) => ({ ...current, target: event.target.value, allow: false }))}><option value="">{t('由管家查找', 'Let the assistant find it')}</option>{sessions.map((session) => <option key={session.session_id} value={session.session_id}>{session.display_title || session.title} · {session.worker_id}</option>)}</select></label><label><input type="checkbox" checked={draft.allow} disabled={!canDispatch || !draft.target || locked || denied} onChange={(event) => setDraft((current) => ({ ...current, allow: event.target.checked }))} />{t('允许本次向此任务发送指令', 'Allow this request to send instructions to this task')}</label></div> : null}
        <div className="assistant-input-row"><textarea aria-label={t('给管家的消息', 'Message to assistant')} placeholder={fileReading ? t('例如，读取 README.md…', 'For example, read README.md…') : reading ? t('问问这篇文章，或把建议交给任务…', 'Ask about this article, or send an idea to a task…') : hostedStart ? t('描述要完成的工作，例如写一个脚本或整理一份方案…', 'Describe the work, such as writing a script or drafting a plan…') : t('找任务、问进展，或交代下一步…', 'Find a task, ask for progress, or plan the next step…')} rows={2} maxLength={8000} value={draft.text} disabled={locked || denied} onChange={(event) => setDraft((current) => ({ ...current, text: event.target.value }))} onKeyDown={(event) => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); void send(); } }} /><button type="submit" disabled={loading || sending || busy || denied || !inferenceReady || quotaBlocked || (!pending && !draft.text.trim())}><Send size={17} />{sending || busy ? t('处理中', 'Working') : pending ? t('重试原请求', 'Retry request') : t('发送', 'Send')}</button></div>
        {mobileView === 'reading' && reading && detail?.turns.length ? <button className="assistant-show-answer" type="button" onClick={() => setMobileView('conversation')}><ChevronLeft size={13} />{t('查看管家回答', 'View assistant response')}</button> : null}
      </form>
    </section>
  </div>;
}
