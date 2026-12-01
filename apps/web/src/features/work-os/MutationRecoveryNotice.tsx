import { useCallback, useEffect, useRef, useState } from 'react';
import { CircleAlert, RefreshCw } from 'lucide-react';
import { apiGet, apiPost } from '../../api';
import { clearRecoveredMutation, getAuthenticatedUser, getRecoverableMutations, MUTATION_RECOVERY_EVENT, type MutationRecord } from '../../mutationRecovery';
import { pickLocale, type LocaleCode } from '../../i18n';
import './agent-pool.css';

interface MutationStatus {
  schema: 'work-graph.mutation-status.v1';
  mutation_id: string;
  status: 'committed' | 'unconfirmed' | 'abandoned';
}

export function useMutationRecovery(spaceId: string, csrfToken?: string) {
  const userId = getAuthenticatedUser();
  const [snapshot, setSnapshot] = useState(() => ({ spaceId, userId, items: getRecoverableMutations(spaceId) }));
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState(false);
  const [confirmedRevision, setConfirmedRevision] = useState(0);
  const sequence = useRef(0);
  const inFlight = useRef(false);
  const controller = useRef<AbortController | null>(null);
  const scope = useRef({ spaceId, userId });
  scope.current = { spaceId, userId };
  const items = snapshot.spaceId === spaceId && snapshot.userId === userId ? snapshot.items : [];

  const recheck = useCallback(async () => {
    if (inFlight.current || !userId || getAuthenticatedUser() !== userId) return;
    const records = getRecoverableMutations(spaceId);
    setSnapshot({ spaceId, userId, items: records });
    if (!records.length) return;
    const generation = ++sequence.current;
    const active = new AbortController();
    controller.current?.abort();
    controller.current = active;
    inFlight.current = true;
    setChecking(true);
    setError(false);
    const current = () => generation === sequence.current && !active.signal.aborted
      && scope.current.spaceId === spaceId && scope.current.userId === userId && getAuthenticatedUser() === userId;
    let confirmed = false;
    let failed = false;
    const unresolved: MutationRecord[] = [];
    for (const record of records) {
      if (!current()) break;
      try {
        const result = await apiGet<MutationStatus>(`/api/work-graph/v2/mutations/${encodeURIComponent(record.mutationId)}/status`, {
          headers: { 'X-AgentHub-Space': spaceId }, signal: active.signal,
        });
        if (!current()) break;
        if (result.schema !== 'work-graph.mutation-status.v1' || result.mutation_id !== record.mutationId
          || !['committed', 'unconfirmed', 'abandoned'].includes(result.status)) throw new Error('Unconfirmed operation status');
        if (result.status === 'committed' || result.status === 'abandoned') { clearRecoveredMutation(record); confirmed = true; }
        else unresolved.push(record);
      } catch {
        if (!current()) break;
        failed = true;
        unresolved.push(record);
      }
    }
    if (current()) {
      setSnapshot({ spaceId, userId, items: unresolved });
      setError(failed);
      setChecking(false);
      inFlight.current = false;
      if (confirmed) setConfirmedRevision((value) => value + 1);
    }
  }, [spaceId, userId]);

  const abandon = useCallback(async (record: MutationRecord) => {
    if (inFlight.current || !userId || getAuthenticatedUser() !== userId || record.userId !== userId || record.spaceId !== spaceId) return;
    const generation = ++sequence.current;
    const active = new AbortController();
    controller.current?.abort(); controller.current = active;
    inFlight.current = true; setChecking(true); setError(false);
    const current = () => generation === sequence.current && !active.signal.aborted
      && scope.current.spaceId === spaceId && scope.current.userId === userId && getAuthenticatedUser() === userId;
    try {
      const result = await apiPost<MutationStatus>(`/api/work-graph/v2/mutations/${encodeURIComponent(record.mutationId)}/abandon`, {}, csrfToken, {
        headers: { 'X-AgentHub-Space': spaceId }, signal: active.signal,
      });
      if (!current()) return;
      if (result.schema !== 'work-graph.mutation-status.v1' || result.mutation_id !== record.mutationId
        || !['committed', 'abandoned'].includes(result.status)) throw new Error('Unconfirmed stop request');
      clearRecoveredMutation(record);
      setSnapshot({ spaceId, userId, items: getRecoverableMutations(spaceId) });
      setConfirmedRevision((value) => value + 1);
    } catch { if (current()) setError(true); }
    finally { if (current()) { setChecking(false); inFlight.current = false; } }
  }, [spaceId, userId, csrfToken]);

  useEffect(() => {
    setSnapshot({ spaceId, userId, items: getRecoverableMutations(spaceId) });
    setError(false);
    void recheck();
    return () => { ++sequence.current; controller.current?.abort(); inFlight.current = false; };
  }, [spaceId, userId, recheck]);

  useEffect(() => {
    const recoverDetachedForm = () => {
      if (!inFlight.current && getRecoverableMutations(spaceId).length) void recheck();
    };
    window.addEventListener(MUTATION_RECOVERY_EVENT, recoverDetachedForm);
    return () => window.removeEventListener(MUTATION_RECOVERY_EVENT, recoverDetachedForm);
  }, [spaceId, recheck]);

  return { pending: items.length > 0, count: items.length, items, checking, error, confirmedRevision, recheck, abandon };
}

export function MutationRecoveryNotice({ recovery, locale }: { recovery: ReturnType<typeof useMutationRecovery>; locale: LocaleCode }) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  return <section className="agent-pool-panel" aria-labelledby="work-recovery-title">
    <h2 id="work-recovery-title"><CircleAlert aria-hidden="true" />{t('确认上次操作结果', 'Confirm the previous operation', '確認上次操作結果')}</h2>
    <p>{t(`有 ${recovery.count} 项先前操作的结果尚待确认。确认结果前，工作、资源授权、语音提交和会话删除操作暂时暂停。`, `${recovery.count} previous operation(s) still need confirmation. Work, resource access changes, voice submissions and session deletions are paused until their results are confirmed.`, `有 ${recovery.count} 項先前操作的結果尚待確認。確認結果前，工作、資源授權、語音提交和會話刪除操作暫時暫停。`)}</p>
    <p>{t('这里只检查上次操作的结果，不会重复提交。恢复记录不含操作正文或登录凭据。', 'This check reads the previous result without submitting it again. Recovery records contain no request content or sign-in credentials.', '這裡只檢查上次操作的結果，不會重複提交。恢復紀錄不含操作正文或登入憑證。')}</p>
    {recovery.error ? <p role="alert" className="agent-pool-error">{t('暂时无法检查结果。请恢复登录、连接或项目权限后重试；原结果仍未确认。', 'The result could not be checked. Restore sign-in, connection or project access and try again. The original result remains unconfirmed.', '暫時無法檢查結果。請恢復登入、連線或項目權限後重試；原結果仍未確認。')}</p>
      : <p role="status">{recovery.checking ? t('正在检查上次操作…', 'Checking the previous operation…', '正在檢查上次操作…')
        : t('尚未获得服务器确认。这不表示操作失败，请稍后重新检查。', 'The server has not confirmed the result. This does not mean the operation failed. Check again shortly.', '尚未取得伺服器確認。這不表示操作失敗，請稍後重新檢查。')}</p>}
    <button type="button" disabled={recovery.checking} onClick={() => { void recovery.recheck(); }}><RefreshCw aria-hidden="true" />{t('重新检查操作结果', 'Check operation result again', '重新檢查操作結果')}</button>
    <p>{t('也可以停止等待：服务器会阻止尚未提交的请求；已经完成的操作不会被撤销。只有服务器确认后，才能继续新的操作。', 'You can also stop waiting. The server will block an uncommitted request; completed actions will remain in effect. New actions remain paused until the server confirms.', '也可以停止等待：伺服器會阻止尚未提交的請求；已經完成的操作不會被撤銷。只有伺服器確認後，才能繼續新的操作。')}</p>
    <div className="agent-pool-actions">{recovery.items.map((record, index) => <button key={record.mutationId} type="button" disabled={recovery.checking} onClick={() => { void recovery.abandon(record); }}>{recovery.count === 1
      ? t('停止等待此请求', 'Stop waiting for this request', '停止等待此請求')
      : t(`停止等待第 ${index + 1} 项请求`, `Stop waiting for request ${index + 1}`, `停止等待第 ${index + 1} 項請求`)}</button>)}</div>
  </section>;
}
