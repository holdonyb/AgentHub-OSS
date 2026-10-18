import { useEffect, useRef, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPut } from './api';
import { pickLocale, type LocaleCode } from './i18n';
import { SessionContentDeletion } from './SessionContentDeletion';
import './privacy-settings.css';

interface Policy { allow_model_send: boolean; version: number }
interface Policies { user: Policy; projects: (Policy & { project_id: string; name: string; can_manage: boolean })[]; sessions: (Policy & { session_id: string; title: string })[] }
type Target = { kind: 'user' | 'projects' | 'sessions'; id: string };
interface Pending extends Target { userId: string; spaceId: string; expectedVersion: number }
interface Props { spaceId: string; userId: string; csrfToken: string; locale: LocaleCode; canManage: boolean; session?: { session_id: string; title?: string | null; updated_at?: string } | null; onSessionDeleted: (sessionId: string) => void; onClose: () => void }
const storageKey = 'agenthub.privacy-pending.v1';
const base = '/api/privacy/v1/model-context';
const pathOf = ({ kind, id }: Target) => `${base}/${kind}${kind === 'user' ? '' : `/${encodeURIComponent(id)}`}`;
function stored(): Pending[] {
  try {
    const records: unknown = JSON.parse(sessionStorage.getItem(storageKey) ?? '[]');
    return Array.isArray(records) ? records.filter((item): item is Pending => item && typeof item === 'object'
      && typeof item.userId === 'string' && typeof item.spaceId === 'string' && typeof item.id === 'string'
      && ['user', 'projects', 'sessions'].includes(item.kind) && Number.isInteger(item.expectedVersion) && item.expectedVersion >= 0)
      .map(({ userId, spaceId, kind, id, expectedVersion }) => ({ userId, spaceId, kind, id, expectedVersion })) : [];
  } catch { return []; }
}
function remember(userId: string, spaceId: string, next: Pending | null) {
  const records = stored().filter((item) => item.userId !== userId || item.spaceId !== spaceId);
  try { sessionStorage.setItem(storageKey, JSON.stringify(next ? [...records, next] : records)); } catch { /* Live recovery remains available without storage. */ }
}
export function clearPrivacyRecoveryForUser(userId: string) {
  try { sessionStorage.setItem(storageKey, JSON.stringify(stored().filter((item) => item.userId !== userId))); } catch { /* Optional browser storage. */ }
}
function policyFor(data: Policies, target: Target): Policy | undefined {
  return target.kind === 'user' ? data.user : target.kind === 'projects'
    ? data.projects.find((item) => item.project_id === target.id) : data.sessions.find((item) => item.session_id === target.id);
}
export function PrivacySettingsPanel(props: Props) { return <Settings key={`${props.userId}:${props.spaceId}`} {...props} />; }

function Settings({ spaceId, userId, csrfToken, locale, canManage, session, onSessionDeleted, onClose }: Props) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const [data, setData] = useState<Policies | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [unknown, setUnknown] = useState(() => stored().some((item) => item.userId === userId && item.spaceId === spaceId));
  const [error, setError] = useState<'load' | 'access' | 'changed' | 'save' | null>(null);
  const [notice, setNotice] = useState(false);
  const pending = useRef<Pending | null>(stored().find((item) => item.userId === userId && item.spaceId === spaceId) ?? null);
  const mounted = useRef(true), inFlight = useRef(false), dialog = useRef<HTMLElement>(null);
  const options = { headers: { 'X-AgentHub-Space': spaceId } };
  const locked = loading || busy || unknown || deleting || !data;
  const updatePending = (next: Pending | null) => { pending.current = next; remember(userId, spaceId, next); if (mounted.current) setUnknown(Boolean(next)); };
  const showCurrent = (current: Policies) => {
    if (!mounted.current) return;
    setData(current);
    const previous = pending.current, policy = previous && policyFor(current, previous);
    if (previous && policy && policy.version > previous.expectedVersion) { updatePending(null); setNotice(true); }
  };
  const read = async () => {
    const current = await apiGet<Policies>(base, options);
    showCurrent(current); return current;
  };
  const failRead = (failure: unknown) => {
    if (!mounted.current) return;
    setData(null); setError(failure instanceof AgentHubApiError && [401, 403, 404].includes(failure.status) ? 'access' : 'load');
  };
  const refresh = async () => {
    if (inFlight.current) return;
    inFlight.current = true; setLoading(true); setError(null);
    try { await read(); } catch (failure) { failRead(failure); }
    finally { inFlight.current = false; if (mounted.current) setLoading(false); }
  };
  useEffect(() => {
    mounted.current = true;
    const previous = document.activeElement as HTMLElement | null;
    dialog.current?.focus();
    void refresh();
    return () => { mounted.current = false; previous?.focus(); };
    // The keyed wrapper gives each account and Space an isolated state.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const write = async (target: Target, expectedVersion: number, allow: boolean, fence = false) => {
    const marker = { ...target, userId, spaceId, expectedVersion };
    updatePending(marker);
    try {
      await apiPut<Policy>(pathOf(target), { expected_version: expectedVersion, allow_model_send: allow }, csrfToken, options);
      updatePending(null);
      if (mounted.current) {
        setNotice(fence);
        try { await read(); } catch (failure) { failRead(failure); }
      }
    } catch (failure) {
      if (!mounted.current) return;
      const definitive = failure instanceof AgentHubApiError && failure.status >= 400 && failure.status < 500 && failure.status !== 408;
      if (definitive && !fence) updatePending(null);
      if (failure instanceof AgentHubApiError && failure.status === 409) {
        setError('changed');
        try { await read(); } catch (readFailure) { failRead(readFailure); }
      } else if (failure instanceof AgentHubApiError && [401, 403, 404].includes(failure.status)) { setData(null); setError('access'); }
      else setError('save');
    }
  };
  const change = async (target: Target, policy: Policy, allow: boolean) => {
    if (inFlight.current || locked) return;
    inFlight.current = true; setBusy(true); setError(null); setNotice(false);
    try { await write(target, policy.version, allow); }
    finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  };
  const stopWaiting = async () => {
    const previous = pending.current;
    if (!previous || inFlight.current || deleting) return;
    inFlight.current = true; setBusy(true); setError(null);
    try {
      const current = await read();
      // A newer version already prevents the original request from changing this policy.
      if (!pending.current) return;
      const policy = policyFor(current, previous);
      if (!policy) { setError('access'); setData(null); return; }
      await write(previous, policy.version, policy.allow_model_send, true);
    } catch (failure) { failRead(failure); }
    finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  };
  return <div className="privacy-settings-backdrop"><section ref={dialog} tabIndex={-1} className="privacy-settings-panel" role="dialog" aria-modal="true" aria-labelledby="privacy-settings-title" onKeyDown={(event) => {
    if (event.key === 'Escape' && !busy && !unknown && !deleting) { event.preventDefault(); onClose(); }
    if (event.key !== 'Tab') return;
    const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled)'));
    const first = controls[0], last = controls.at(-1);
    if (!first) { event.preventDefault(); return; }
    if (event.shiftKey && (document.activeElement === first || document.activeElement === event.currentTarget)) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  }}>
    <div className="privacy-settings-heading"><h2 id="privacy-settings-title">{t('隐私设置', 'Privacy settings', '隱私設定')}</h2><button type="button" disabled={busy || unknown || deleting} onClick={onClose}>{t('关闭', 'Close', '關閉')}</button></div>
    <h3>{t('语音助手的历史上下文', 'History context for the voice assistant', '語音助手的歷史上下文')}</h3>
    <p>{t('只有你的账号、会话绑定的所有项目都允许，且会话未被排除时，语音助手才会向配置的模型发送少量会话历史。未绑定项目的会话不会发送历史。', 'The voice assistant sends a limited amount of session history to the configured model only when your account and every project bound to that session allow it, and the session is not excluded. Unbound sessions send no history.', '只有你的帳號、會話綁定的所有項目都允許，且會話未被排除時，語音助手才會向設定的模型傳送少量會話歷史。未綁定項目的會話不會傳送歷史。')}</p>
    <p>{t('本次口述指令仍会发送给配置的语音模型。这些开关不改变机器上 Agent 自身的模型或数据设置。', 'Your current spoken instruction is still sent to the configured voice model. These settings do not change the model or data settings of agents running on your machines.', '本次口述指令仍會傳送給設定的語音模型。這些開關不改變機器上 Agent 自身的模型或資料設定。')}</p>
    <button type="button" disabled={loading || busy || deleting} onClick={() => { void refresh(); }}>{t('重新读取设置', 'Reload settings', '重新讀取設定')}</button>
    {loading || busy ? <p role="status">{loading ? t('正在读取设置…', 'Loading settings…', '正在讀取設定…') : t('正在保存…', 'Saving…', '正在儲存…')}</p> : null}
    {error ? <p role="alert">{error === 'access' ? t('当前登录或访问权限已失效。恢复访问后重新读取设置。', 'Your sign-in or access has changed. Restore access and reload settings.', '目前登入或存取權限已失效。恢復存取後重新讀取設定。')
      : error === 'load' ? t('暂时无法读取隐私设置。请重试。', 'Privacy settings could not be loaded. Try again.', '暫時無法讀取隱私設定。請重試。')
      : error === 'changed' ? t('设置已发生变化。请查看当前设置后再操作。', 'Settings changed. Review the current settings before continuing.', '設定已發生變化。請查看目前設定後再操作。')
      : !unknown ? t('设置未保存，请重新读取后重试。', 'The setting was not saved. Reload and try again.', '設定未儲存，請重新讀取後重試。') : t('尚未确认保存结果。', 'The save result is unconfirmed.', '尚未確認儲存結果。')}</p> : null}
    {unknown ? <div className="privacy-recovery" role="status"><p>{t('上次请求的结果尚未确认，暂时不能修改设置。可以重新读取，或结束等待并保留服务器当前设置；后者会阻止尚未生效的旧请求继续修改此项。', 'The previous request is unconfirmed, so changes are paused. Reload, or end the wait and keep the current server setting. Ending the wait prevents the old request from changing this setting if it has not taken effect.', '上次請求的結果尚未確認，暫時不能修改設定。可以重新讀取，或結束等待並保留伺服器目前設定；後者會阻止尚未生效的舊請求繼續修改此項。')}</p>
      <button type="button" disabled={loading || busy || deleting} onClick={() => { void stopWaiting(); }}>{t('结束等待并保留当前设置', 'End wait and keep current setting', '結束等待並保留目前設定')}</button></div> : null}
    {notice && !unknown ? <p role="status">{t('已读取服务器当前设置，请以此处显示的状态为准。', 'Current server settings are shown below.', '已讀取伺服器目前設定，請以此處顯示的狀態為準。')}</p> : null}
    {data ? <>
      <label className="privacy-setting"><input type="checkbox" disabled={locked} checked={data.user.allow_model_send} onChange={(event) => { void change({ kind: 'user', id: userId }, data.user, event.target.checked); }} />{t('允许我的语音助手使用会话历史', 'Allow my voice assistant to use session history', '允許我的語音助手使用會話歷史')}</label>
      <section><h3>{t('项目许可', 'Project permissions', '項目許可')}</h3>
        {!data.projects.length ? <p>{t('当前没有可访问的项目。', 'No accessible projects.', '目前沒有可存取的項目。')}</p> : null}
        {data.projects.map((project) => <div className="privacy-setting-row" key={project.project_id}><label className="privacy-setting"><input type="checkbox" disabled={locked || !project.can_manage} checked={project.allow_model_send} onChange={(event) => { void change({ kind: 'projects', id: project.project_id }, project, event.target.checked); }} />{project.name}</label>
          {!project.can_manage ? <small>{t('仅项目管理员可修改', 'Only project managers can change this', '僅項目管理員可修改')}</small> : null}</div>)}
      </section>
      <section><h3>{t('排除敏感会话', 'Exclude sensitive sessions', '排除敏感會話')}</h3><p>{t('勾选后，这个会话的历史不会发送给语音模型。', 'A checked session is excluded from history sent to the voice model.', '勾選後，這個會話的歷史不會傳送給語音模型。')}</p>
        {!data.sessions.length ? <p>{t('当前没有可访问的会话。', 'No accessible sessions.', '目前沒有可存取的會話。')}</p> : null}
        {data.sessions.map((item) => <label className="privacy-setting" key={item.session_id}><input type="checkbox" disabled={locked} checked={!item.allow_model_send} onChange={(event) => { void change({ kind: 'sessions', id: item.session_id }, item, !event.target.checked); }} />{item.title}</label>)}
      </section>
    </> : null}
    {data && canManage && session && data.sessions.some((item) => item.session_id === session.session_id) ? <SessionContentDeletion key={session.session_id} spaceId={spaceId} userId={userId} csrfToken={csrfToken} locale={locale} session={session} disabled={locked} onBusy={setDeleting} onDeleted={(id) => { onSessionDeleted(id); void refresh(); }} /> : null}
  </section></div>;
}
