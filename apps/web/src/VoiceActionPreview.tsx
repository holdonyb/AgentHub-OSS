import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiPost } from './api';
import { releaseMutationForRecovery } from './mutationRecovery';
import { pickLocale, type LocaleCode } from './i18n';
import './voice-actions.css';

interface VoiceTarget {
  space_id: string; space_name: string; worker_id: string; worker_name: string;
  project_id: string; project_name: string; session_id: string; session_title: string;
}
interface VoiceAction { name: 'read_session_state' | 'send_session_input' | 'create_btw'; session_id: string; prompt?: string; reply_mode?: 'direct' | 'plan'; title?: string }
interface VoicePreview {
  schema: 'voice-actions.preview.v1'; preview_id: string; context_id: string; target_revision: number;
  target: VoiceTarget; actions: VoiceAction[]; requires_confirmation: boolean;
  confirmation_token: string | null; expires_at: string; spoken_text: string;
}
interface CommitBody { mutation_id: string; context_id: string; target_revision: number; confirmation_token: string }
interface VoiceCommit { schema: 'voice-actions.commit.v1'; preview_id: string; mutation_id: string; status: 'queued'; spoken_text: string }
const randomId = (prefix: string) => `${prefix}-${crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, '0')).join('')}`;

export function useVoiceActions({ spaceId, sessionId, userId, csrfToken, onSpoken, onCommitted }: {
  spaceId: string; sessionId: string | null; userId: string | null; csrfToken: string;
  onSpoken: (text: string) => void; onCommitted: () => void;
}) {
  const [preview, setPreview] = useState<VoicePreview | null>(null);
  const [phase, setPhase] = useState<'idle' | 'planning' | 'preview' | 'committing' | 'unknown'>('idle');
  const [error, setError] = useState<'plan' | 'denied' | 'stale' | 'unknown' | null>(null);
  const [privateUnavailable, setPrivateUnavailable] = useState(false);
  const context = useRef(randomId('voice-context'));
  const revision = useRef(1);
  const scopeKey = JSON.stringify([userId, spaceId, sessionId]);
  const scope = useRef(scopeKey);
  const callbacks = useRef({ onSpoken, onCommitted });
  callbacks.current = { onSpoken, onCommitted };
  const pending = useRef<{ path: string; body: CommitBody; spaceId: string; scopeKey: string } | null>(null);
  const planning = useRef(0);
  const submitting = useRef(false);
  const invalidation = useRef<Promise<unknown>>(Promise.resolve());

  useLayoutEffect(() => {
    if (scope.current === scopeKey) return;
    const [oldUser, oldSpace] = JSON.parse(scope.current) as Array<string | null>;
    if (pending.current && oldUser && oldSpace) releaseMutationForRecovery(oldUser, oldSpace, pending.current.body.mutation_id);
    scope.current = scopeKey;
    ++planning.current;
    ++revision.current;
    setPreview(null); setPhase('idle'); setError(null); setPrivateUnavailable(false);
    // An old confirmation is discarded immediately, even before invalidation reaches the server.
    if (oldUser === userId && oldSpace && csrfToken) {
      invalidation.current = apiPost(`/api/voice-actions/v1/contexts/${encodeURIComponent(context.current)}/invalidate`,
        { target_revision: revision.current }, csrfToken, { headers: { 'X-AgentHub-Space': oldSpace } }).catch(() => undefined);
    }
    if (oldUser !== userId || oldSpace !== spaceId) context.current = randomId('voice-context');
    pending.current = null;
  }, [scopeKey, userId, spaceId, csrfToken]);

  useEffect(() => () => {
    const request = pending.current;
    if (!request) return;
    const [oldUser] = JSON.parse(request.scopeKey) as Array<string | null>;
    if (oldUser) releaseMutationForRecovery(oldUser, request.spaceId, request.body.mutation_id);
  }, []);

  const requestPreview = useCallback(async (utterance: string) => {
    if (!userId || !spaceId || !sessionId || pending.current || submitting.current) return;
    const sequence = ++planning.current;
    const targetRevision = revision.current;
    const contextId = context.current;
    setPreview(null); setPhase('planning'); setError(null);
    await invalidation.current;
    if (scope.current !== scopeKey || sequence !== planning.current) return;
    try {
      const result = await apiPost<VoicePreview>('/api/voice-actions/v1/previews', {
        context_id: contextId, target_revision: targetRevision, session_id: sessionId, utterance,
        source: window.AgentHubAndroid ? 'android' : 'web',
      }, csrfToken, { headers: { 'X-AgentHub-Space': spaceId } });
      if (scope.current !== scopeKey || sequence !== planning.current) return;
      if (result.schema !== 'voice-actions.preview.v1' || result.context_id !== contextId || result.target_revision !== targetRevision
        || result.target.space_id !== spaceId || result.target.session_id !== sessionId || !Array.isArray(result.actions)
        || result.actions.some((action) => action.session_id !== sessionId || !['read_session_state', 'send_session_input', 'create_btw'].includes(action.name))
        || (result.requires_confirmation && (!result.confirmation_token || !Number.isFinite(Date.parse(result.expires_at))))) throw new Error('Invalid voice preview');
      setPreview(result); setPhase('preview'); setPrivateUnavailable(false);
      callbacks.current.onSpoken(result.requires_confirmation
        ? `${result.target.worker_name} · ${result.target.project_name} · ${result.target.session_title}。${result.spoken_text}` : result.spoken_text);
    } catch (failure) {
      if (scope.current !== scopeKey || sequence !== planning.current) return;
      setPhase('idle');
      setError(failure instanceof AgentHubApiError && [401, 403, 404].includes(failure.status) ? 'denied' : 'plan');
    }
  }, [userId, spaceId, sessionId, csrfToken, scopeKey]);

  const sendCommit = useCallback(async () => {
    const request = pending.current;
    if (!request || submitting.current || request.scopeKey !== scope.current) return;
    submitting.current = true; setPhase('committing'); setError(null);
    try {
      const result = await apiPost<VoiceCommit>(request.path, request.body, csrfToken, { headers: { 'X-AgentHub-Space': request.spaceId } });
      if (scope.current !== request.scopeKey || pending.current !== request) return;
      if (result.schema !== 'voice-actions.commit.v1' || result.mutation_id !== request.body.mutation_id || result.status !== 'queued'
        || result.preview_id !== preview?.preview_id) throw new Error('Unconfirmed voice result');
      pending.current = null; setPreview(null); setPhase('idle'); setPrivateUnavailable(false);
      callbacks.current.onSpoken(result.spoken_text);
      callbacks.current.onCommitted();
    } catch (failure) {
      if (scope.current !== request.scopeKey || pending.current !== request) return;
      const definitive = failure instanceof AgentHubApiError && failure.status >= 400 && failure.status < 500 && failure.status !== 408;
      if (definitive && ![401, 403, 404].includes(failure.status)) {
        pending.current = null; setPreview(null); setPhase('idle'); setError('stale');
      } else {
        if (failure instanceof AgentHubApiError && [401, 403, 404].includes(failure.status)) setPrivateUnavailable(true);
        setPhase('unknown'); setError(failure instanceof AgentHubApiError && [401, 403, 404].includes(failure.status) ? 'denied' : 'unknown');
      }
    } finally { submitting.current = false; }
  }, [csrfToken, preview?.preview_id]);

  const confirm = useCallback(() => {
    if (!preview?.requires_confirmation || !preview.confirmation_token || pending.current || phase !== 'preview'
      || scope.current !== scopeKey || preview.target_revision !== revision.current) return;
    if (Date.parse(preview.expires_at) <= Date.now()) { setPreview(null); setPhase('idle'); setError('stale'); return; }
    pending.current = { path: `/api/voice-actions/v1/previews/${encodeURIComponent(preview.preview_id)}/commit`,
      body: { mutation_id: randomId('voice-commit'), context_id: preview.context_id,
        target_revision: preview.target_revision, confirmation_token: preview.confirmation_token }, spaceId, scopeKey };
    void sendCommit();
  }, [preview, phase, scopeKey, spaceId, sendCommit]);
  const dismiss = useCallback(() => {
    if (pending.current || submitting.current) return;
    ++planning.current;
    setPreview(null); setPhase('idle'); setError(null);
  }, []);
  return { preview: scope.current === scopeKey ? preview : null, phase, error, requestPreview, confirm,
    retry: sendCommit, dismiss, privateUnavailable, busy: phase === 'committing' || phase === 'unknown' };
}

export function VoiceActionPreviewDialog({ voice, locale }: { voice: ReturnType<typeof useVoiceActions>; locale: LocaleCode }) {
  const dialog = useRef<HTMLElement>(null);
  const [now, setNow] = useState(Date.now());
  useEffect(() => { const timer = window.setInterval(() => setNow(Date.now()), 1000); return () => window.clearInterval(timer); }, []);
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const { preview, phase, error } = voice;
  const open = phase !== 'idle' || Boolean(error);
  useEffect(() => {
    if (!open) return;
    const previous = document.activeElement as HTMLElement | null;
    dialog.current?.focus();
    return () => previous?.focus();
  }, [open]);
  if (phase === 'idle' && !error) return null;
  const expired = preview ? Date.parse(preview.expires_at) <= now : false;
  const hidden = voice.privateUnavailable || error === 'denied';
  return <div className="voice-action-backdrop"><section ref={dialog} tabIndex={-1} className="voice-action-dialog" role="dialog" aria-modal="true" aria-labelledby="voice-action-title" onKeyDown={(event) => {
    if (event.key === 'Escape' && !voice.busy) { event.preventDefault(); voice.dismiss(); }
    if (event.key !== 'Tab') return;
    const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button:not(:disabled)'));
    const first = buttons[0], last = buttons.at(-1);
    if (!first) { event.preventDefault(); return; }
    if (event.shiftKey && (document.activeElement === first || document.activeElement === event.currentTarget)) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  }}>
    <h2 id="voice-action-title">{t('确认语音操作', 'Confirm voice action', '確認語音操作')}</h2>
    {phase === 'planning' ? <p role="status">{t('正在准备操作预览…', 'Preparing an action preview…', '正在準備操作預覽…')}</p> : null}
    {preview && !hidden ? <>
      <dl className="voice-action-target">
        <dt>{t('空间', 'Space', '空間')}</dt><dd>{preview.target.space_name}</dd>
        <dt>{t('机器', 'Machine', '機器')}</dt><dd>{preview.target.worker_name}</dd>
        <dt>{t('项目', 'Project', '項目')}</dt><dd>{preview.target.project_name}</dd>
        <dt>{t('会话', 'Session', '會話')}</dt><dd>{preview.target.session_title}</dd>
      </dl>
      <ol>{preview.actions.map((action, index) => <li key={index}>
        <strong>{action.name === 'send_session_input' ? t('发送到当前会话', 'Send to this session', '傳送至目前會話') : action.name === 'create_btw' ? t('创建旁支会话', 'Create a side conversation', '建立旁支會話') : t('读取会话状态', 'Read session status', '讀取會話狀態')}</strong>
        {action.title ? <p>{action.title}</p> : null}
        {action.reply_mode === 'plan' ? <p>{t('计划模式', 'Plan mode', '計劃模式')}</p> : null}
        {action.prompt ? <pre>{action.prompt}</pre> : null}
      </li>)}</ol>
      {!preview.requires_confirmation ? <p>{preview.spoken_text}</p> : <p>{t('请确认目标与内容。提交后会进入执行队列；权限审批仍需在会话中单独处理。', 'Check the target and content. Confirming adds the action to the execution queue. Handle permission approvals separately in the session.', '請確認目標與內容。提交後會進入執行佇列；權限審批仍需在會話中單獨處理。')}</p>}
    </> : null}
    {error ? <p role="alert">{error === 'denied' ? phase === 'unknown'
      ? t('暂时无法确认权限。恢复登录或权限后重试；上次提交结果仍待确认。', 'Access could not be confirmed. Restore sign-in or access and retry. A submitted action may still be pending.', '暫時無法確認權限。恢復登入或權限後重試；上次提交結果仍待確認。')
      : t('无法读取所选会话。恢复登录或访问权限后，请重新发起语音预览。', 'The selected session could not be read. Restore sign-in or access, then start a new voice preview.', '無法讀取所選會話。恢復登入或存取權限後，請重新發起語音預覽。')
      : error === 'unknown' ? t('尚未确认提交结果。请重试同一操作，避免重复发送。', 'The submission result is unconfirmed. Retry the same action to avoid sending it twice.', '尚未確認提交結果。請重試同一操作，避免重複傳送。')
      : error === 'stale' ? t('目标、权限或预览有效期已变更。请重新发起语音预览。', 'The target, access or preview validity changed. Start a new voice preview.', '目標、權限或預覽有效期已變更。請重新發起語音預覽。')
      : t('无法准备语音操作。请确认当前会话已关联项目执行环境；审批请打开会话处理。', 'The voice action could not be prepared. Check that this session has a prepared project workspace. Open the session to handle approvals.', '無法準備語音操作。請確認目前會話已關聯項目執行環境；審批請開啟會話處理。')}</p> : null}
    {expired && phase === 'preview' ? <p role="status">{t('预览已过期，请重新发起。', 'This preview expired. Start a new one.', '預覽已過期，請重新發起。')}</p> : null}
    <div className="voice-action-buttons">
      {!voice.busy ? <button type="button" onClick={voice.dismiss}>{t('关闭', 'Close', '關閉')}</button> : null}
      {phase === 'unknown' ? <button type="button" onClick={() => { void voice.retry(); }}>{t('重试同一操作', 'Retry same action', '重試同一操作')}</button> : null}
      {preview?.requires_confirmation && phase !== 'unknown' ? <button type="button" disabled={phase !== 'preview' || expired} onClick={voice.confirm}>{phase === 'committing' ? t('正在提交…', 'Submitting…', '正在提交…') : t('确认并提交', 'Confirm and submit', '確認並提交')}</button> : null}
    </div>
  </section></div>;
}
