import { useEffect, useRef, useState, type FormEvent } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from './api';
import { pickLocale, type LocaleCode } from './i18n';
import './external-connections.css';

type ExternalAction = 'project:read' | 'task:read' | 'task:submit_read';
interface ExternalClient { client_id: string; name: string; resource: string; redirect_uris: string[]; allowed_actions: ExternalAction[]; revoked?: boolean }
interface ExternalGrant { grant_id: string; client_id: string; client_name?: string; space_id: string; space_name?: string; projects: Record<string, { name: string; actions: ExternalAction[] }>; revoked: boolean; expires_at: string }
interface Registration { request_key: string; name: string; redirect_uris: string[]; allowed_actions: ExternalAction[] }
interface Pending { path: string; body: Registration | Record<string, never>; kind: 'create' | 'client' | 'grant' }
interface Props { spaceId: string; userId: string; canManage: boolean; csrfToken: string; locale: LocaleCode; onClose: () => void }
const requestKey = () => `client-${crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, '0')).join('')}`;
export function ExternalConnectionsPanel(props: Props) { return <Connections key={`${props.userId}:${props.spaceId}`} {...props} />; }

function Connections({ spaceId, canManage, csrfToken, locale, onClose }: Props) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const actionLabel = (action: ExternalAction) => action === 'project:read' ? t('查看已授权项目', 'View authorized projects', '檢視已授權項目')
    : action === 'task:read' ? t('读取此连接委派的任务与报告', 'Read tasks and reports delegated by this connection', '讀取此連線委派的任務與報告')
    : t('创建并派发一个只读任务', 'Create and dispatch a read-only task', '建立並派發一個唯讀任務');
  const [clients, setClients] = useState<ExternalClient[] | null>(null);
  const [grants, setGrants] = useState<ExternalGrant[] | null>(null);
  const [resource, setResource] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [error, setError] = useState<'disabled' | 'access' | 'load' | 'mutation' | null>(null);
  const [revision, setRevision] = useState(0);
  const [draft, setDraft] = useState({ name: '', redirects: '', actions: [] as ExternalAction[], confirmed: false });
  const [revoke, setRevoke] = useState<{ kind: 'client' | 'grant'; id: string; name: string } | null>(null);
  const [validation, setValidation] = useState('');
  const pending = useRef<Pending | null>(null);
  const mounted = useRef(true);
  const inFlight = useRef(false);
  const dialog = useRef<HTMLElement>(null);
  const locked = saving || unknown;
  const accessLost = error === 'access' || error === 'disabled';
  const canCreate = canManage && !loading && !accessLost && !locked;

  useEffect(() => {
    mounted.current = true;
    const previous = document.activeElement as HTMLElement | null;
    dialog.current?.focus();
    return () => { mounted.current = false; previous?.focus(); };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError(null);
    const options = { headers: { 'X-AgentHub-Space': spaceId }, signal: controller.signal };
    void Promise.all([
      apiGet<{ items: ExternalGrant[] }>('/api/external/grants', options),
      canManage ? apiGet<{ items: ExternalClient[] }>('/api/external/clients', options) : Promise.resolve({ items: [] as ExternalClient[] }),
      apiGet<{ resource: string }>('/.well-known/oauth-protected-resource', options),
    ]).then(([connections, registrations, discovery]) => {
      if (controller.signal.aborted) return;
      setGrants(connections.items); setClients(registrations.items); setResource(discovery.resource);
    }).catch((failure) => {
      if (controller.signal.aborted) return;
      setClients(null); setGrants(null); setResource('');
      setError(failure instanceof AgentHubApiError && failure.status === 404 ? 'disabled'
        : failure instanceof AgentHubApiError && [401, 403].includes(failure.status) ? 'access' : 'load');
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [spaceId, canManage, revision]);

  const send = async () => {
    const action = pending.current;
    if (!action || inFlight.current) return;
    inFlight.current = true; setSaving(true); setError(null);
    try {
      const result = await apiPost<ExternalClient | { revoked: boolean }>(action.path, action.body, csrfToken,
        { headers: { 'X-AgentHub-Space': spaceId } });
      if (!mounted.current) return;
      if (action.kind === 'create' ? !('client_id' in result) : !('revoked' in result) || result.revoked !== true) throw new Error('Unconfirmed connection operation');
      pending.current = null; setUnknown(false); setRevoke(null);
      if (action.kind === 'create') setDraft({ name: '', redirects: '', actions: [], confirmed: false });
      setRevision((value) => value + 1);
    } catch (failure) {
      if (!mounted.current) return;
      const denied = failure instanceof AgentHubApiError && [401, 403, 404].includes(failure.status);
      const definitive = failure instanceof AgentHubApiError && failure.status >= 400 && failure.status < 500 && failure.status !== 408 && !(unknown && denied);
      if (definitive) { pending.current = null; setUnknown(false); }
      else setUnknown(true);
      if (denied) { setClients(null); setGrants(null); setResource(''); setError('access'); }
      else setError('mutation');
    } finally { inFlight.current = false; if (mounted.current) setSaving(false); }
  };
  const register = (event: FormEvent) => {
    event.preventDefault();
    if (!canCreate || !draft.confirmed || pending.current) return;
    const redirects = [...new Set(draft.redirects.split(/\r?\n/).map((value) => value.trim()).filter(Boolean))].sort();
    const invalidRedirect = redirects.some((value) => {
      try { const url = new URL(value); return value.length > 2048 || Boolean(url.hash || url.username || url.password)
        || (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname))); }
      catch { return true; }
    });
    if (!draft.name.trim() || !redirects.length || redirects.length > 10 || invalidRedirect || !draft.actions.length) {
      setValidation(t('请输入应用名称、有效回调地址，并选择允许申请的权限。', 'Enter an application name, valid callback URLs and the permissions it may request.', '請輸入應用名稱、有效回呼地址，並選擇允許申請的權限。')); return;
    }
    if (draft.actions.includes('task:submit_read') && (!draft.actions.includes('project:read') || !draft.actions.includes('task:read'))) {
      setValidation(t('派发任务还需要同时允许查看项目和读取任务报告。请逐项确认。', 'Dispatch also requires project and task/report read permissions. Confirm each permission.', '派發任務還需要同時允許檢視項目和讀取任務報告。請逐項確認。')); return;
    }
    setValidation('');
    pending.current = { path: '/api/external/clients', kind: 'create', body: { request_key: requestKey(),
      name: draft.name.trim(), redirect_uris: redirects, allowed_actions: [...draft.actions].sort() } };
    void send();
  };
  const confirmRevoke = () => {
    if (!revoke || locked || pending.current || accessLost) return;
    pending.current = { path: `/api/external/${revoke.kind === 'client' ? 'clients' : 'grants'}/${encodeURIComponent(revoke.id)}/revoke`, kind: revoke.kind, body: {} };
    void send();
  };
  const expired = (grant: ExternalGrant) => Date.parse(grant.expires_at) <= Date.now();
  return <div className="external-connections-backdrop"><section ref={dialog} tabIndex={-1} className="external-connections-panel" role="dialog" aria-modal="true" aria-labelledby="external-connections-title" onKeyDown={(event) => {
    if (event.key === 'Escape' && !locked) { event.preventDefault(); onClose(); }
    if (event.key !== 'Tab') return;
    const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), textarea:not(:disabled), a[href]'));
    const first = controls[0], last = controls.at(-1);
    if (!first) { event.preventDefault(); return; }
    if (event.shiftKey && (document.activeElement === first || document.activeElement === event.currentTarget)) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  }}>
    <div className="external-connections-heading"><h2 id="external-connections-title">{t('外部连接', 'External connections', '外部連線')}</h2>
      <button type="button" disabled={locked} onClick={onClose}>{t('关闭', 'Close', '關閉')}</button></div>
    <p>{t('管理可以访问 AgentHub 项目的应用。每个用户都需要单独选择项目和操作并确认授权。', 'Manage applications that can access AgentHub projects. Each user chooses projects and actions and confirms their own authorization.', '管理可以存取 AgentHub 項目的應用。每位使用者都需要單獨選擇項目和操作並確認授權。')}</p>
    {resource ? <label>{t('MCP 地址', 'MCP address', 'MCP 地址')}<input readOnly value={resource} /></label> : null}
    <button type="button" disabled={loading || saving} onClick={() => setRevision((value) => value + 1)}>{t('刷新连接', 'Refresh connections', '重新整理連線')}</button>
    {loading ? <p role="status">{t('正在读取连接…', 'Loading connections…', '正在讀取連線…')}</p> : null}
    {error ? <p role="alert">{error === 'disabled' ? t('此服务器尚未启用外部连接。', 'External connections are not enabled on this server.', '此伺服器尚未啟用外部連線。')
      : error === 'access' ? t('当前登录或权限已失效。恢复访问后刷新连接。', 'Your sign-in or access has changed. Restore access and refresh connections.', '目前登入或權限已失效。恢復存取後重新整理連線。')
      : error === 'load' ? t('暂时无法读取连接，请重试。', 'Connections could not be loaded. Try again.', '暫時無法讀取連線，請重試。')
      : unknown ? t('尚未确认操作结果。重试同一操作可以查询并完成原请求。', 'The result is unconfirmed. Retry the same action to resolve the original request.', '尚未確認操作結果。重試同一操作可以查詢並完成原請求。')
      : t('操作未完成，请检查填写内容或刷新后重试。', 'The operation was not completed. Check the details or refresh and try again.', '操作未完成，請檢查填寫內容或重新整理後重試。')}</p> : null}
    {unknown ? <button type="button" disabled={saving || loading || accessLost} onClick={() => { void send(); }}>{t('重试同一操作', 'Retry same action', '重試同一操作')}</button> : null}
    {grants && !accessLost ? <section><h3>{t('我的授权连接', 'My authorized connections', '我的授權連線')}</h3>
      {!grants.length ? <p>{t('还没有授权连接。请从需要连接的应用发起授权。', 'No connections are authorized. Start authorization from the application you want to connect.', '尚未有授權連線。請從需要連線的應用發起授權。')}</p> : null}
      {grants.map((grant) => <article className="external-connection-card" key={grant.grant_id}>
        <h4>{grant.client_name || grant.client_id}</h4><p>{grant.space_name || grant.space_id}</p>
        <p>{grant.revoked ? t('已撤销', 'Revoked', '已撤銷') : expired(grant) ? t('已过期', 'Expired', '已過期') : t('已授权', 'Authorized', '已授權')}</p>
        {Object.entries(grant.projects).map(([id, project]) => <div key={id}><strong>{project.name}</strong><ul>{project.actions.map((action) => <li key={action}>{actionLabel(action)}</li>)}</ul></div>)}
        <p>{t('有效期至', 'Expires', '有效期至')} {new Date(grant.expires_at).toLocaleString(locale)}</p>
        {!grant.revoked ? <button type="button" disabled={locked} onClick={() => setRevoke({ kind: 'grant', id: grant.grant_id, name: grant.client_name || grant.client_id })}>{t('撤销此连接', 'Revoke connection', '撤銷此連線')}</button> : null}
      </article>)}
    </section> : null}
    {canManage && clients && !accessLost ? <section><h3>{t('当前空间的应用注册', 'Applications registered in this Space', '目前空間的應用註冊')}</h3>
      <p>{t('注册只限定应用可申请的权限，不会自动授予任何项目访问。回调地址必须与外部应用配置完全一致。', 'Registration limits which permissions an application may request. It grants no project access. Callback URLs must exactly match the external application configuration.', '註冊只限定應用可申請的權限，不會自動授予任何項目存取。回呼地址必須與外部應用設定完全一致。')}</p>
      {clients.map((client) => <article className="external-connection-card" key={client.client_id}><h4>{client.name}</h4>
        <label>{t('客户端 ID', 'Client ID', '用戶端 ID')}<input readOnly value={client.client_id} /></label>
        <ul>{client.redirect_uris.map((uri) => <li key={uri}><code>{uri}</code></li>)}</ul>
        <ul>{client.allowed_actions.map((action) => <li key={action}>{actionLabel(action)}</li>)}</ul>
        {client.revoked ? <p>{t('已停用', 'Disabled', '已停用')}</p> : <button type="button" disabled={locked} onClick={() => setRevoke({ kind: 'client', id: client.client_id, name: client.name })}>{t('停用此应用', 'Disable application', '停用此應用')}</button>}
      </article>)}
      <form onSubmit={register}><fieldset disabled={!canCreate}><legend>{t('注册应用', 'Register an application', '註冊應用')}</legend>
        <label>{t('应用名称', 'Application name', '應用名稱')}<input maxLength={120} value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value, confirmed: false })} /></label>
        <label>{t('回调地址，每行一个', 'Callback URLs, one per line', '回呼地址，每行一個')}<textarea rows={3} value={draft.redirects} onChange={(event) => setDraft({ ...draft, redirects: event.target.value, confirmed: false })} /></label>
        <p>{t('允许应用申请的操作', 'Actions this application may request', '允許應用申請的操作')}</p>
        {(['project:read', 'task:read', 'task:submit_read'] as ExternalAction[]).map((action) => <label className="external-checkbox" key={action}><input type="checkbox" checked={draft.actions.includes(action)} onChange={(event) => setDraft({ ...draft, actions: event.target.checked ? [...draft.actions, action] : draft.actions.filter((item) => item !== action), confirmed: false })} />{actionLabel(action)}</label>)}
        <p>{t('只读委派会实际启动任务，每次最多一次执行，预算上限为 1000。结果仍需人工核验和验收。', 'Read-only delegation starts a real task with at most one attempt and a budget of 1000. Results still require human verification and acceptance.', '唯讀委派會實際啟動任務，每次最多一次執行，預算上限為 1000。結果仍需人工核驗和驗收。')}</p>
        <label className="external-checkbox"><input type="checkbox" checked={draft.confirmed} onChange={(event) => setDraft({ ...draft, confirmed: event.target.checked })} />{t('我已核对应用、回调地址和可申请的权限', 'I checked the application, callbacks and permitted actions', '我已核對應用、回呼地址和可申請的權限')}</label>
        {validation ? <p role="alert">{validation}</p> : null}
        <button type="submit" disabled={!draft.confirmed}>{t('确认注册应用', 'Confirm application registration', '確認註冊應用')}</button>
      </fieldset></form>
    </section> : null}
    {revoke && !accessLost ? <section className="external-revoke-confirm" role="group" aria-label={t('确认撤销', 'Confirm revocation', '確認撤銷')}><h3>{revoke.name}</h3>
      <p>{revoke.kind === 'client' ? t('停用后，此应用在当前空间的连接将无法继续访问或派发任务。', 'Disabling this application prevents its connections in this Space from accessing data or dispatching tasks.', '停用後，此應用在目前空間的連線將無法繼續存取或派發任務。') : t('撤销后，此连接无法继续访问或派发任务。已完成的操作不会被撤销。', 'Revocation prevents further access or dispatch through this connection. Completed actions remain in effect.', '撤銷後，此連線無法繼續存取或派發任務。已完成的操作不會被撤銷。')}</p>
      <button type="button" disabled={locked} onClick={() => setRevoke(null)}>{t('取消', 'Cancel', '取消')}</button>
      <button type="button" disabled={locked} onClick={confirmRevoke}>{t('确认撤销', 'Confirm revocation', '確認撤銷')}</button>
    </section> : null}
  </section></div>;
}
