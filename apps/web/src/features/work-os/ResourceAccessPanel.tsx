import { useEffect, useRef, useState, type FormEvent } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { ArrowLeft, Plus, RefreshCw, ShieldCheck } from 'lucide-react';
import { apiGet, apiPost } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import './agent-pool.css';

type ResourceKind = 'worker' | 'project';
export interface ResourceCatalog {
  workers: { worker_id: string; name: string; inference_only?: boolean }[];
  projects: { project_id: string; name: string }[];
  members: { user_id: string; email: string; role: string }[];
}
export interface ResourceGrant {
  schema: 'resource-access.grant.v1';
  resource_type: ResourceKind;
  resource_id: string;
  grant_id: string;
  space_id: string;
  user_id: string;
  version: number;
  state: 'active' | 'revoked';
  capabilities: string[];
  expires_at: string | null;
}
interface Props {
  spaceId: string;
  locale: LocaleCode;
  csrfToken?: string;
  canManage: boolean;
  onBack: () => void;
  onBusyChange?: (busy: boolean) => void;
}
interface Envelope { path: string; body: { mutation_id: string; expected_version: number; user_id: string; state: 'active' | 'revoked'; capabilities: string[]; expires_at: string | null }; kind: ResourceKind; resourceId: string }
const capabilityNames: Record<string, [string, string, string]> = {
  'worker.read': ['查看机器', 'View machine', '檢視機器'], 'worker.execute': ['在机器上执行任务', 'Execute on machine', '在機器上執行任務'],
  'worker.infer': ['调用模型', 'Run model inference', '呼叫模型'],
  'worker.manage': ['管理机器', 'Manage machine', '管理機器'],
  'worker.remote_view': ['远程看屏排查（只读）', 'Remote screen view (read-only)', '遠端看屏排查（唯讀）'],
  'worker.remote_control': ['有人值守远程协助', 'Attended remote control', '有人值守遠端協助'],
  'worker.remote_unattended': ['无人值守远程桌面', 'Unattended remote desktop', '無人值守遠端桌面'],
  'project.read': ['查看项目', 'View project', '檢視項目'],
  'project.manage': ['管理项目', 'Manage project', '管理項目'], 'work.create': ['创建工作', 'Create Work', '建立工作'],
  'work.dispatch': ['调度工作', 'Dispatch Work', '排程工作'], 'work.review': ['验收工作', 'Review Work', '驗收工作'],
  'agent.use': ['使用 Agent', 'Use Agents', '使用 Agent'], 'session.read': ['查看会话', 'Read sessions', '檢視工作階段'],
  'session.input': ['向会话发送指令', 'Send session input', '向工作階段傳送指令'], 'session.control': ['控制会话', 'Control sessions', '控制工作階段'],
  'file.read': ['读取文件', 'Read files', '讀取檔案'], 'file.write': ['修改文件', 'Write files', '修改檔案'],
  'file.download': ['下载文件', 'Download files', '下載檔案'],
};
const capabilitiesByKind: Record<ResourceKind, string[]> = {
  worker: ['worker.read', 'worker.infer', 'worker.execute', 'worker.manage', 'worker.remote_view', 'worker.remote_control', 'worker.remote_unattended', 'session.read', 'session.input', 'session.control', 'file.read', 'file.write', 'file.download'],
  project: ['project.read', 'project.manage', 'work.create', 'work.dispatch', 'work.review', 'agent.use', 'session.read', 'session.input', 'session.control', 'file.read', 'file.write', 'file.download'],
};
const inferenceCapabilities = ['worker.read', 'worker.infer', 'worker.manage'];
const requestOptions = (spaceId: string, signal?: AbortSignal) => ({ headers: { 'X-AgentHub-Space': spaceId }, signal });
const randomId = () => `web-resource-${crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, '0')).join('')}`;

export function ResourceAccessPanel(props: Props) { return <AccessContent key={props.spaceId} {...props} />; }
function AccessContent({ spaceId, locale, csrfToken, canManage, onBack, onBusyChange }: Props) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const [catalog, setCatalog] = useState<ResourceCatalog | null>(null);
  const [kind, setKind] = useState<ResourceKind>('worker');
  const [resourceId, setResourceId] = useState('');
  const [grants, setGrants] = useState<ResourceGrant[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [catalogError, setCatalogError] = useState(false);
  const [reload, setReload] = useState(0);
  const [saving, setSaving] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [mutationError, setMutationError] = useState(false);
  const [form, setForm] = useState<{ grant: ResourceGrant | null; userId: string; capabilities: string[]; expires: string; confirmed: boolean } | null>(null);
  const [revoking, setRevoking] = useState<ResourceGrant | null>(null);
  const [validation, setValidation] = useState('');
  const pending = useRef<Envelope | null>(null);
  const submitting = useRef(false);
  const generation = useRef(0);
  const busyCallback = useRef(onBusyChange);
  const locked = saving || uncertain;
  const unavailable = !canManage || catalogLoading || loading || catalogError || loadError || !catalog || !grants;
  const workerNameCounts = new Map<string, number>();
  catalog?.workers.forEach((item) => workerNameCounts.set(item.name, (workerNameCounts.get(item.name) ?? 0) + 1));
  const resources = kind === 'worker'
    ? catalog?.workers.map((item) => ({
      id: item.worker_id,
      name: (item.inference_only && item.name !== item.worker_id) || (workerNameCounts.get(item.name) ?? 0) > 1
        ? `${item.name} (${item.worker_id})`
        : item.name,
    }))
    : catalog?.projects.map((item) => ({ id: item.project_id, name: item.name }));
  const inferenceOnly = kind === 'worker' && catalog?.workers.find((item) => item.worker_id === resourceId)?.inference_only;
  const capabilities = inferenceOnly ? inferenceCapabilities : capabilitiesByKind[kind];
  const effectiveCapabilities = (selection: string[]) => inferenceOnly ? selection.filter((item) => inferenceCapabilities.includes(item)) : selection;
  const candidates = catalog?.members.filter((member) => !grants?.some((grant) => grant.user_id === member.user_id)) ?? [];
  const label = (capability: string) => capabilityNames[capability] ? t(...capabilityNames[capability]) : t('其他权限', 'Other permission', '其他權限');
  const expired = (grant: ResourceGrant) => Boolean(grant.expires_at && new Date(/[zZ]|[+-]\d\d:\d\d$/.test(grant.expires_at) ? grant.expires_at : `${grant.expires_at}Z`).getTime() <= Date.now());
  const roleLabel = (role: string) => role === 'owner' ? t('所有者', 'Owner', '擁有者') : role === 'admin' ? t('管理员', 'Administrator', '管理員')
    : role === 'operator' ? t('操作者', 'Operator', '操作者') : t('查看者', 'Viewer', '檢視者');

  useEffect(() => { ++generation.current; return () => { ++generation.current; }; }, []);
  useEffect(() => { busyCallback.current = onBusyChange; onBusyChange?.(locked); }, [locked, onBusyChange]);
  useEffect(() => () => busyCallback.current?.(false), []);
  useEffect(() => {
    const controller = new AbortController();
    setCatalogLoading(canManage); setCatalogError(false);
    if (!canManage) { setCatalog(null); setGrants(null); return; }
    apiGet<ResourceCatalog>('/api/resource-access/v1/catalog', requestOptions(spaceId, controller.signal)).then((result) => {
      if (controller.signal.aborted) return;
      if (!Array.isArray(result.workers) || !Array.isArray(result.projects) || !Array.isArray(result.members)) throw new Error('Invalid access catalog');
      setCatalog(result);
    }).catch(() => { if (!controller.signal.aborted) { setCatalog(null); setGrants(null); setCatalogError(true); } })
      .finally(() => { if (!controller.signal.aborted) setCatalogLoading(false); });
    return () => controller.abort();
  }, [spaceId, canManage, reload]);
  useEffect(() => {
    if (!catalog || pending.current) return;
    const available = kind === 'worker' ? catalog.workers.map((item) => item.worker_id) : catalog.projects.map((item) => item.project_id);
    setResourceId((current) => available.includes(current) ? current : available[0] ?? '');
  }, [catalog, kind]);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(Boolean(resourceId && canManage)); setLoadError(false);
    if (!resourceId || !canManage) { setGrants(null); return; }
    apiGet<{ items: ResourceGrant[] }>(`/api/resource-access/v1/${kind}s/${encodeURIComponent(resourceId)}/grants`, requestOptions(spaceId, controller.signal)).then((result) => {
      if (controller.signal.aborted) return;
      if (!Array.isArray(result.items) || result.items.some((grant) => grant.resource_type !== kind || grant.resource_id !== resourceId || grant.space_id !== spaceId)) throw new Error('Invalid access scope');
      setGrants(result.items);
    }).catch(() => { if (!controller.signal.aborted) { setGrants(null); setLoadError(true); } })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [spaceId, kind, resourceId, canManage, reload]);

  const execute = async (envelope?: Envelope) => {
    if (submitting.current || unavailable) return;
    const request = pending.current ?? envelope;
    if (!request) return;
    const started = generation.current;
    const wasUncertain = uncertain;
    pending.current = request; submitting.current = true; setSaving(true); setMutationError(false);
    try {
      const result = await apiPost<ResourceGrant>(request.path, request.body, csrfToken, requestOptions(spaceId));
      if (generation.current !== started) return;
      if (result.schema !== 'resource-access.grant.v1' || result.resource_type !== request.kind || result.resource_id !== request.resourceId
        || result.space_id !== spaceId || result.user_id !== request.body.user_id) throw new Error('Unconfirmed access response');
      pending.current = null; setUncertain(false); setForm(null); setRevoking(null);
      // A replay receipt is historical; read current access before displaying it.
      setGrants(null); setReload((value) => value + 1);
    } catch (cause) {
      if (generation.current !== started) return;
      const denied = cause instanceof AgentHubApiError && [401, 403, 404].includes(cause.status);
      const definitive = cause instanceof AgentHubApiError && cause.status >= 400 && cause.status < 500 && cause.status !== 408 && !(wasUncertain && denied);
      if (definitive) {
        pending.current = null; setUncertain(false);
        if (cause.status === 409) { setForm(null); setRevoking(null); setReload((value) => value + 1); }
      } else setUncertain(true);
      setMutationError(true);
      if (denied) { setCatalog(null); setGrants(null); setCatalogError(true); }
    } finally { if (generation.current === started) { submitting.current = false; setSaving(false); } }
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!form || locked || unavailable || !form.confirmed) return;
    const expires = form.expires ? new Date(form.expires) : null;
    if (!form.userId || !form.capabilities.length || (expires && (!Number.isFinite(expires.getTime()) || expires.getTime() <= Date.now()))) {
      setValidation(t('请选择成员和至少一项权限；到期时间须晚于当前时间。', 'Select a member and at least one permission, with a future expiry if provided.', '請選擇成員和至少一項權限；到期時間須晚於目前時間。')); return;
    }
    setValidation('');
    void execute({ kind, resourceId, path: `/api/resource-access/v1/${kind}s/${encodeURIComponent(resourceId)}/grants`, body: {
      mutation_id: randomId(), expected_version: form.grant?.version ?? 0, user_id: form.userId, state: 'active',
      capabilities: [...form.capabilities].sort(), expires_at: kind === 'worker' ? expires?.toISOString() ?? null : null,
    } });
  };
  const openForm = (grant: ResourceGrant | null) => {
    setRevoking(null); setValidation('');
    let expires = '';
    if (grant?.state === 'active' && grant.expires_at) {
      const date = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(grant.expires_at) ? grant.expires_at : `${grant.expires_at}Z`);
      if (date.getTime() > Date.now()) expires = new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    }
    setForm({ grant, userId: grant?.user_id ?? candidates[0]?.user_id ?? '', capabilities: grant?.state === 'active' ? effectiveCapabilities(grant.capabilities) : [`${kind}.read`], expires, confirmed: false });
  };
  const refresh = () => { if (!locked) { setForm(null); setRevoking(null); } setReload((value) => value + 1); };

  return <section className="agent-pool-panel" aria-labelledby="resource-access-title">
    <header className="agent-pool-header"><div><button type="button" className="agent-pool-back" disabled={locked} onClick={onBack}><ArrowLeft aria-hidden="true" />{t('返回工作', 'Back to Work', '返回工作')}</button>
      <h2 id="resource-access-title"><ShieldCheck aria-hidden="true" />{t('成员资源权限', 'Member resource access', '成員資源權限')}</h2>
      <p>{t('分别为成员授予机器和项目权限。空间角色只规定权限上限，执行工作时仍会检查每项资源授权。', 'Grant machine and project permissions separately. Space roles limit what a member can do; each resource grant is also checked before execution.', '分別為成員授予機器和項目權限。空間角色只規定權限上限，執行工作時仍會檢查每項資源授權。')}</p></div>
      {canManage ? <button type="button" disabled={saving || loading || catalogLoading} aria-label={t('刷新资源权限', 'Refresh resource access', '重新整理資源權限')} onClick={refresh}><RefreshCw aria-hidden="true" /></button> : null}</header>
    {!canManage ? <p role="alert">{t('需要空间管理员权限才能管理成员资源授权。', 'Space administrator access is required to manage member resource grants.', '需要空間管理員權限才能管理成員資源授權。')}</p> : null}
    {mutationError ? <p role="alert" className="agent-pool-error">{uncertain
      ? t('授权操作的结果尚未确认。请恢复访问后重试同一次操作。', 'The access change is unconfirmed. Restore access and retry the same action.', '授權操作的結果尚未確認。請恢復存取後重試同一次操作。')
      : t('未能保存授权。请检查刷新后的权限记录，重新确认成员和权限。', 'Access could not be saved. Inspect the refreshed record and confirm the member and permissions again.', '未能儲存授權。請檢查重新整理後的權限紀錄，重新確認成員和權限。')}</p> : null}
    {uncertain ? <button type="button" disabled={saving || unavailable} onClick={() => { void execute(); }}>{t('重试同一次操作', 'Retry same action', '重試同一次操作')}</button> : null}
    {canManage && (catalogError || loadError) ? <p role="alert" className="agent-pool-error">{t('无法读取资源授权。请检查登录状态和管理员权限后刷新。', 'Resource grants could not be loaded. Check your sign-in and administrator access, then refresh.', '無法讀取資源授權。請檢查登入狀態和管理員權限後重新整理。')}</p> : null}
    {canManage && (loading || catalogLoading || saving) ? <p role="status">{saving ? t('正在保存授权…', 'Saving access…', '正在儲存授權…') : t('正在载入资源权限…', 'Loading resource access…', '正在載入資源權限…')}</p> : null}
    {canManage && catalog && !catalogError && !loadError ? <>
      <div className="agent-pool-form"><fieldset className="agent-pool-fields" disabled={locked}>
        <label>{t('资源类型', 'Resource type', '資源類型')}<select value={kind} onChange={(event) => { setKind(event.target.value as ResourceKind); setResourceId(''); setGrants(null); setForm(null); setRevoking(null); }}><option value="worker">{t('机器', 'Machine', '機器')}</option><option value="project">{t('项目', 'Project', '項目')}</option></select></label>
        <label>{t('资源', 'Resource', '資源')}<select value={resourceId} onChange={(event) => { setResourceId(event.target.value); setGrants(null); setForm(null); setRevoking(null); }}>{resources?.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
      </fieldset>
      {!resources?.length ? <p>{t('当前空间还没有这类资源。', 'This Space has no resources of this type yet.', '目前空間還沒有這類資源。')}</p> : <button type="button" disabled={locked || unavailable || !candidates.length || Boolean(form)} onClick={() => openForm(null)}><Plus aria-hidden="true" />{t('添加成员权限', 'Add member access', '新增成員權限')}</button>}
      </div>
      {form ? <form className="agent-pool-form" aria-label={t('确认成员授权', 'Confirm member access', '確認成員授權')} onSubmit={submit}>
        <fieldset className="agent-pool-fields" disabled={locked || unavailable}>
          <label>{t('成员', 'Member', '成員')}<select value={form.userId} disabled={Boolean(form.grant)} onChange={(event) => setForm({ ...form, userId: event.target.value, confirmed: false })}>
            {(form.grant ? catalog.members.filter((member) => member.user_id === form.userId) : candidates).map((member) => <option key={member.user_id} value={member.user_id}>{member.email} · {roleLabel(member.role)}</option>)}
          </select></label>
          {kind === 'worker' ? <label>{t('到期时间（可选）', 'Expires at (optional)', '到期時間（選填）')}<input type="datetime-local" value={form.expires} onChange={(event) => setForm({ ...form, expires: event.target.value, confirmed: false })} /></label> : null}
          <fieldset className="agent-pool-roles"><legend>{inferenceOnly ? t('专用推理节点权限', 'Inference worker permissions', '專用推理節點權限') : t('允许的操作', 'Allowed actions', '允許的操作')}</legend>{capabilities.map((capability) => <label key={capability}><input type="checkbox" checked={form.capabilities.includes(capability)} onChange={(event) => setForm({ ...form, confirmed: false, capabilities: event.target.checked ? [...form.capabilities, capability] : form.capabilities.filter((item) => item !== capability) })} />{label(capability)}</label>)}</fieldset>
          <label className="agent-pool-confirm"><input type="checkbox" checked={form.confirmed} onChange={(event) => setForm({ ...form, confirmed: event.target.checked })} />{t('确认将这些权限授予所选成员和资源。', 'Grant these permissions to the selected member for this resource.', '確認將這些權限授予所選成員和資源。')}</label>
        </fieldset>
        {validation ? <p role="alert" className="agent-pool-error">{validation}</p> : null}
        <div className="agent-pool-actions"><button type="submit" className="is-primary" disabled={locked || unavailable || !form.confirmed}>{t('确认授权', 'Confirm access', '確認授權')}</button><button type="button" disabled={locked} onClick={() => setForm(null)}>{t('取消', 'Cancel', '取消')}</button></div>
      </form> : null}
      <div className="agent-pool-grid">{grants?.map((grant) => <article className="agent-pool-card" key={grant.grant_id} aria-label={catalog.members.find((member) => member.user_id === grant.user_id)?.email ?? t('已离开空间的成员', 'Former member', '已離開空間的成員')}>
        <h3>{catalog.members.find((member) => member.user_id === grant.user_id)?.email ?? t('已离开空间的成员', 'Former member', '已離開空間的成員')}</h3>
        <p>{grant.state === 'revoked' ? t('已撤销', 'Revoked', '已撤銷') : expired(grant) ? t('已到期', 'Expired', '已到期') : t('已授权', 'Access granted', '已授權')}</p>
        <p>{(() => { const shown = effectiveCapabilities(grant.capabilities); return shown.length ? shown.map(label).join(' · ') : t('无可用推理权限', 'No inference permissions', '無可用推理權限'); })()}</p>
        {grant.expires_at ? <p>{t('到期时间', 'Expires', '到期時間')}: {new Date(/[zZ]|[+-]\d\d:\d\d$/.test(grant.expires_at) ? grant.expires_at : `${grant.expires_at}Z`).toLocaleString(locale)}</p> : null}
        {catalog.members.some((member) => member.user_id === grant.user_id) ? <div className="agent-pool-actions"><button type="button" disabled={locked || unavailable} onClick={() => openForm(grant)}>{grant.state === 'revoked' ? t('重新授权', 'Restore access', '重新授權') : t('修改权限', 'Edit access', '修改權限')}</button>
          {grant.state === 'active' ? <button type="button" disabled={locked || unavailable} onClick={() => { setForm(null); setRevoking(grant); }}>{t('撤销权限', 'Revoke access', '撤銷權限')}</button> : null}</div> : null}
        {revoking?.grant_id === grant.grant_id ? <div className="agent-pool-revoke"><p>{t('撤销后，新的操作将被拒绝；重新授权也不会恢复之前已被撤销的执行。', 'Revocation blocks new operations. Restoring access later does not revive previously revoked execution.', '撤銷後，新的操作將被拒絕；重新授權也不會恢復之前已被撤銷的執行。')}</p><button type="button" disabled={locked || unavailable} onClick={() => { void execute({ kind, resourceId, path: `/api/resource-access/v1/${kind}s/${encodeURIComponent(resourceId)}/grants`, body: { mutation_id: randomId(), expected_version: grant.version, user_id: grant.user_id, state: 'revoked', capabilities: grant.capabilities, expires_at: null } }); }}>{t('确认撤销', 'Confirm revocation', '確認撤銷')}</button><button type="button" disabled={locked} onClick={() => setRevoking(null)}>{t('取消', 'Cancel', '取消')}</button></div> : null}
      </article>)}</div>
    </> : null}
  </section>;
}
