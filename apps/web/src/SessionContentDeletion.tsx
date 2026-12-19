import { useEffect, useRef, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiPost } from './api';
import { completeSessionPrivacyDeletionEviction } from './features/cache/readonlyLocalCache';
import { pickLocale, type LocaleCode } from './i18n';
import { releaseMutationForRecovery } from './mutationRecovery';

interface Props { spaceId: string; userId: string; csrfToken: string; locale: LocaleCode; session: { session_id: string; title?: string | null; updated_at?: string }; disabled: boolean; onBusy: (busy: boolean) => void; onDeleted: (id: string) => void }
interface Envelope { mutation_id: string; expected_updated_at: string }
interface Result { schema: 'privacy.session-deletion.v1'; session_id: string; deleted_at: string; scope: 'agenthub_server' }
export function SessionContentDeletion({ spaceId, userId, csrfToken, locale, session, disabled, onBusy, onDeleted }: Props) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const [confirming, setConfirming] = useState(false), [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false), [unknown, setUnknown] = useState(false);
  const [error, setError] = useState('');
  const [accessLost, setAccessLost] = useState(false);
  const pending = useRef<Envelope | null>(null), inFlight = useRef(false), mounted = useRef(true);
  const busyCallback = useRef(onBusy); busyCallback.current = onBusy;
  const deletedCallback = useRef(onDeleted); deletedCallback.current = onDeleted;
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (pending.current) releaseMutationForRecovery(userId, spaceId, pending.current.mutation_id);
      busyCallback.current(false);
    };
  }, [userId, spaceId]);
  const send = async () => {
    if (!pending.current || inFlight.current) return;
    const targetSessionId = session.session_id;
    inFlight.current = true; setBusy(true); onBusy(true); setError('');
    try {
      const response = await apiPost<Result>(`/api/privacy/v1/sessions/${encodeURIComponent(targetSessionId)}/delete`, pending.current, csrfToken,
        { headers: { 'X-AgentHub-Space': spaceId } });
      if (response.schema !== 'privacy.session-deletion.v1' || response.session_id !== targetSessionId || response.scope !== 'agenthub_server') throw new Error('Deletion unconfirmed');
      pending.current = null;
      await completeSessionPrivacyDeletionEviction({ spaceId, userId, sessionId: targetSessionId });
      if (mounted.current) { setUnknown(false); onBusy(false); }
      deletedCallback.current(targetSessionId);
    } catch (failure) {
      if (failure instanceof AgentHubApiError && failure.status === 410 && failure.code === 'SESSION_CONTENT_DELETED') {
        pending.current = null;
        await completeSessionPrivacyDeletionEviction({ spaceId, userId, sessionId: targetSessionId });
        if (mounted.current) { setUnknown(false); onBusy(false); }
        deletedCallback.current(targetSessionId);
        return;
      }
      if (!mounted.current) return;
      const denied = failure instanceof AgentHubApiError && [401, 403, 404].includes(failure.status);
      const definitive = failure instanceof AgentHubApiError && failure.status >= 400 && failure.status < 500 && failure.status !== 408 && !(unknown && denied);
      if (definitive) { pending.current = null; setUnknown(false); onBusy(false); setConfirmed(false); }
      else setUnknown(true);
      if (denied) { setAccessLost(true); setError(t('当前登录或管理权限已失效。恢复访问后再检查结果。', 'Your sign-in or management access has changed. Restore access before checking the result.', '目前登入或管理權限已失效。恢復存取後再檢查結果。')); }
      else if (failure instanceof AgentHubApiError && failure.code === 'SESSION_CONTENT_BUSY') setError(t('会话仍有排队或运行中的任务。请等待结束后再删除。', 'This session has queued or running jobs. Wait for them to finish before deleting.', '會話仍有排隊或執行中的任務。請等待結束後再刪除。'));
      else if (failure instanceof AgentHubApiError && failure.code === 'SESSION_CONTENT_REFERENCED') setError(t('此会话与工作或任务结果关联，暂时不能删除。', 'This session is linked to work or task results and cannot be deleted.', '此會話與工作或任務結果關聯，暫時不能刪除。'));
      else if (failure instanceof AgentHubApiError && failure.code === 'SESSION_CONTENT_STALE') setError(t('会话内容已更新。请关闭设置、刷新会话后重新确认。', 'Session content changed. Close settings, refresh the session and confirm again.', '會話內容已更新。請關閉設定、重新整理會話後重新確認。'));
      else setError(definitive ? t('删除未完成。请刷新会话后重试。', 'Deletion was not completed. Refresh the session and try again.', '刪除未完成。請重新整理會話後重試。') : t('尚未确认删除结果。请重试同一请求，或刷新页面检查结果。', 'The deletion result is unconfirmed. Retry the same request, or reload the page to check the result.', '尚未確認刪除結果。請重試同一請求，或重新載入頁面檢查結果。'));
    } finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  };
  const start = () => {
    if (disabled || !confirmed || !session.updated_at || pending.current || accessLost) return;
    pending.current = { mutation_id: `delete-session-${crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, '0')).join('')}`, expected_updated_at: session.updated_at };
    void send();
  };
  return <section className="privacy-deletion"><h3>{t('删除服务器会话内容', 'Delete server session content', '刪除伺服器會話內容')}</h3>
    {!accessLost ? <><p>{session.title || session.session_id}</p><p>{t('永久清除此会话在 AgentHub 服务器上的历史、审批内容、任务输入与结果、通知和语音预览。必要的审计和任务状态记录会保留。不会删除机器上的文件、备份或第三方副本。需要当前空间及相关机器和项目的管理权限。', 'Permanently clear this session’s history, approval content, job inputs and results, notifications and voice previews from the AgentHub server. Required audit and job status records remain. Machine files, backups and third-party copies are not deleted. Management access to this Space and the related machine and projects is required.', '永久清除此會話在 AgentHub 伺服器上的歷史、審批內容、任務輸入與結果、通知和語音預覽。必要的審計和任務狀態紀錄會保留。不會刪除機器上的檔案、備份或第三方副本。需要目前空間及相關機器和項目的管理權限。')}</p>
      {!session.updated_at ? <p>{t('请先刷新会话再删除。', 'Refresh the session before deleting.', '請先重新整理會話再刪除。')}</p> : null}
      {!confirming ? <button type="button" disabled={disabled || !session.updated_at} onClick={() => setConfirming(true)}>{t('删除此会话的服务器内容…', 'Delete this session’s server content…', '刪除此會話的伺服器內容…')}</button> : <div role="group" aria-label={t('永久删除确认', 'Confirm permanent deletion', '永久刪除確認')}>
        <label className="privacy-setting"><input type="checkbox" disabled={disabled || busy || unknown} checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />{t('我理解服务器内容将永久删除，无法恢复', 'I understand the server content will be permanently deleted and cannot be restored', '我理解伺服器內容將永久刪除，無法恢復')}</label>
        <button type="button" disabled={disabled || busy || unknown} onClick={() => { setConfirming(false); setConfirmed(false); }}>{t('取消', 'Cancel', '取消')}</button>
        <button type="button" disabled={disabled || busy || unknown || !confirmed} onClick={start}>{t('确认永久删除', 'Confirm permanent deletion', '確認永久刪除')}</button>
      </div>}
    </> : null}
    {busy ? <p role="status">{t('正在删除…', 'Deleting…', '正在刪除…')}</p> : null}
    {error ? <p role="alert">{error}</p> : null}
    {unknown ? <button type="button" disabled={busy} onClick={() => { void send(); }}>{t('重试同一删除请求', 'Retry same deletion request', '重試同一刪除請求')}</button> : null}
  </section>;
}
