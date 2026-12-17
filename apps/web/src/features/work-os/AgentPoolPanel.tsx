import { useEffect, useState, type FormEvent } from 'react';
import { ArrowLeft, Bot, Plus, RefreshCw, ShieldCheck } from 'lucide-react';
import { AgentHubApiError } from '@agenthub/client-core';
import type { AgentAuthorityCeiling, AgentGrantV1, AgentProfileStatus, AgentProfileV1,
  AgentModelPolicyV1, OrchestrationAgentProvider, OrchestrationAgentRole } from '@agenthub/protocol';
import { pickLocale, type LocaleCode } from '../../i18n';
import { backendLabel, CANONICAL_BACKEND_ORDER, NON_BACKEND_CAPABILITY_KEYS } from '../../backends';
import { useAgentPool, type AgentPoolState } from './useAgentPool';
import './agent-pool.css';

export interface AgentPoolPanelProps {
  spaceId: string;
  locale: LocaleCode;
  csrfToken?: string;
  enabled: boolean;
  writable: boolean;
  canManageTeam?: boolean;
  onBack?: () => void;
  onBusyChange?: (busy: boolean) => void;
  onOpenEnvironments?: () => void;
}
const roles: OrchestrationAgentRole[] = ['planner', 'implementer', 'verifier', 'reviewer'];
const FEATURED_AGENT_POOL_PROVIDERS = [
  'codex',
  'claude',
  'agy',
  'grok',
  'gemini',
  'dsh',
  'qwen',
  'workbuddy',
  'codebuddy',
] as const;
export const AGENT_POOL_PROVIDERS: OrchestrationAgentProvider[] = [
  ...new Set<OrchestrationAgentProvider>([
    ...FEATURED_AGENT_POOL_PROVIDERS,
    ...CANONICAL_BACKEND_ORDER,
  ]),
];
const providers: OrchestrationAgentProvider[] = AGENT_POOL_PROVIDERS;
const CUSTOM_PROVIDER_VALUE = '__custom__';
const statuses: AgentProfileStatus[] = ['ready', 'paused', 'offline', 'disabled'];
type Translate = (cn: string, en: string, tw: string) => string;
const splitValues = (text: string) => [...new Set(text.split(/[,，\n]/).map((value) => value.trim()).filter(Boolean))];
const bytes = (text: string) => new TextEncoder().encode(text).length;
function roleLabel(role: OrchestrationAgentRole, t: Translate) {
  return { planner: t('规划', 'Plan', '規劃'), implementer: t('实现', 'Implement', '實作'),
    verifier: t('验证', 'Verify', '驗證'), reviewer: t('审查', 'Review', '審查') }[role];
}
function statusLabel(status: AgentProfileStatus, t: Translate) {
  return { ready: t('已启用', 'Enabled', '已啟用'), paused: t('已暂停', 'Paused', '已暫停'),
    offline: t('已标记离线', 'Marked offline', '已標記離線'), disabled: t('已停用', 'Disabled', '已停用') }[status];
}
function authorityLabel(authority: AgentAuthorityCeiling, t: Translate) {
  return { read_workspace: t('读取工作区', 'Read workspace', '讀取工作區'),
    write_workspace: t('修改工作区', 'Write workspace', '修改工作區'),
    elevated: t('提升权限', 'Elevated access', '提升權限'),
    external_publish: t('对外发布', 'External publication', '對外發布') }[authority];
}
function RoleFields({ value, onChange, allowed = roles, t }: {
  value: OrchestrationAgentRole[]; onChange: (value: OrchestrationAgentRole[]) => void;
  allowed?: OrchestrationAgentRole[]; t: Translate;
}) {
  return <fieldset className="agent-pool-roles"><legend>{t('角色', 'Roles', '角色')}</legend>
    {allowed.map((role) => <label key={role}><input type="checkbox" checked={value.includes(role)}
      onChange={(event) => onChange(event.target.checked ? [...value, role] : value.filter((item) => item !== role))} />{roleLabel(role, t)}</label>)}
  </fieldset>;
}

function modelDraft(policy?: AgentModelPolicyV1) {
  return { defaultModel: policy?.default_model ?? '', roleModels: policy?.role_models ?? {},
    fallbackModels: (policy?.fallback_models ?? []).join(', ') };
}

type ModelDraft = ReturnType<typeof modelDraft>;
function normalizeModels(draft: ModelDraft, selected: OrchestrationAgentRole[]): AgentModelPolicyV1 | null {
  const role_models = Object.fromEntries(selected.flatMap((role) => {
    const value = draft.roleModels[role]?.trim();
    return value ? [[role, value]] : [];
  }));
  const default_model = draft.defaultModel.trim() || null;
  const fallback_models = splitValues(draft.fallbackModels);
  const models = [default_model, ...Object.values(role_models), ...fallback_models];
  if (fallback_models.length > 16 || models.some((m) => m && !/^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$/.test(m))) return null;
  return { default_model, role_models, fallback_models };
}

const modelError = (t: Translate) => t('请检查模型标识，备用模型最多 16 个。', 'Check the model IDs and use up to 16 fallback models.', '請檢查模型識別碼，備用模型最多 16 個。');

function ModelFields({ draft, update, selected, t }: {
  draft: ModelDraft; update: (draft: ModelDraft) => void; selected: OrchestrationAgentRole[]; t: Translate;
}) {
  return <section className="agent-pool-model-policy" aria-label={t('模型路由', 'Model routing', '模型路由')}>
    <h4>{t('模型路由（可选）', 'Model routing (optional)', '模型路由（可選）')}</h4>
    <p>{t('依次选用角色模型、默认模型或第一个备用模型。全部留空时沿用工具默认值。运行失败时不会自动切换账号或模型。',
       'Uses the role model, the default, then the first fallback. Leave all blank for the provider default. Failures never switch accounts or models.',
       '依序選用角色模型、預設模型或第一個備用模型。全部留空時沿用工具預設值。執行失敗時不會自動切換帳號或模型。')}</p>
    <label>{t('默认模型', 'Default model', '預設模型')}<input value={draft.defaultModel} maxLength={160}
      onChange={(event) => update({ ...draft, defaultModel: event.target.value })} /></label>
    <div className="agent-pool-model-policy__roles">
      {selected.map((role) => <label key={role}>{roleLabel(role, t)}<input value={draft.roleModels[role] ?? ''} maxLength={160}
        onChange={(event) => update({ ...draft, roleModels: { ...draft.roleModels, [role]: event.target.value } })} /></label>)}
    </div>
    <label>{t('备用模型（逗号或换行分隔）', 'Fallback models (comma or newline separated)', '備用模型（逗號或換行分隔）')}
      <textarea rows={2} value={draft.fallbackModels} maxLength={2600} onChange={(event) => update({ ...draft, fallbackModels: event.target.value })} /></label>
  </section>;
}

function CreateProfileForm({ pool, canManageTeam, locked, onDone, t }: {
  pool: AgentPoolState; canManageTeam: boolean; locked: boolean; onDone: () => void; t: Translate;
}) {
  const [name, setName] = useState('');
  const [ownerType, setOwnerType] = useState<'space' | 'user'>('user');
  const [providerChoice, setProviderChoice] = useState<string>('codex');
  const [customProvider, setCustomProvider] = useState('');
  const [workers, setWorkers] = useState('');
  const [capabilities, setCapabilities] = useState('code');
  const [selectedRoles, setSelectedRoles] = useState<OrchestrationAgentRole[]>(['implementer']);
  const [models, setModels] = useState(() => modelDraft());
  const [concurrency, setConcurrency] = useState('1');
  const [priority, setPriority] = useState('100');
  const [validation, setValidation] = useState('');
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (locked) return;
    const resolvedProvider = (providerChoice === CUSTOM_PROVIDER_VALUE ? customProvider : providerChoice).trim().toLowerCase();
    const workerIds = splitValues(workers);
    const capabilityList = splitValues(capabilities);
    if (!name.trim() || !resolvedProvider || !capabilityList.length || !selectedRoles.length || !workerIds.length) {
      setValidation(t('请填写名称、运行工具、机器、能力和至少一个角色。', 'Add a name, runtime provider, Worker, capability and at least one role.', '請填寫名稱、執行工具、機器、能力和至少一個角色。')); return;
    }
    if (!/^[a-z0-9][a-z0-9._:-]{0,63}$/i.test(resolvedProvider) || NON_BACKEND_CAPABILITY_KEYS.has(resolvedProvider)) {
      setValidation(t('请输入有效的运行工具标识（例如 claude:zai 或 open:my-bot）。', 'Enter a valid runtime provider ID (e.g. claude:zai or open:my-bot).', '請輸入有效的執行工具識別碼（例如 claude:zai 或 open:my-bot）。')); return;
    }
    const modelPolicy = normalizeModels(models, selectedRoles);
    if (!modelPolicy) { setValidation(modelError(t)); return; }
    if (bytes(name.trim()) > 240 || workerIds.length > 256 || workerIds.some((item) => bytes(item) > 160)
      || capabilityList.length > 128 || capabilityList.some((item) => bytes(item) > 120)
      || !Number.isInteger(Number(concurrency)) || Number(concurrency) < 1 || Number(concurrency) > 100
      || !priority.trim() || !Number.isInteger(Number(priority)) || Number(priority) < 0 || Number(priority) > 1000) {
      setValidation(t('请检查字段长度、并发数（1–100）和成本优先级（0–1000）。', 'Check field lengths, concurrency (1–100) and cost priority (0–1000).', '請檢查欄位長度、並行數（1–100）和成本優先級（0–1000）。')); return;
    }
    setValidation('');
    try {
      await pool.createProfile({ displayName: name, ownerType: canManageTeam ? ownerType : 'user', provider: resolvedProvider,
        workerIds, capabilities: capabilityList, allowedRoles: selectedRoles,
        modelPolicy, maxConcurrency: Number(concurrency), costPriority: Number(priority) });
      onDone();
    } catch { /* The shared status retains the draft and offers exact request recovery. */ }
  };
  return <form className="agent-pool-form" onSubmit={(event) => { void submit(event); }} aria-label={t('新增 Agent', 'Add Agent', '新增 Agent')}>
    <h3>{t('新增 Agent', 'Add Agent', '新增 Agent')}</h3>
    <p>{t('创建后先暂停，确认配置后再启用。登录凭据继续保存在运行机器上。', 'New profiles start paused. Enable after checking the configuration. Sign-in credentials stay on the Worker.', '建立後先暫停，確認設定後再啟用。登入憑證繼續保存在執行機器上。')}</p>
    <fieldset disabled={locked} className="agent-pool-fields">
      <label>{t('名称', 'Name', '名稱')}<input autoFocus value={name} maxLength={240} onChange={(event) => setName(event.target.value)} /></label>
      <label>{t('归属', 'Ownership', '歸屬')}<select value={ownerType} onChange={(event) => setOwnerType(event.target.value as 'space' | 'user')}>
        <option value="user">{t('我的个人 Agent', 'My personal Agent', '我的個人 Agent')}</option>
        {canManageTeam ? <option value="space">{t('团队 Agent', 'Team Agent', '團隊 Agent')}</option> : null}
      </select></label>
      <label>{t('运行工具', 'Runtime provider', '執行工具')}<select value={providerChoice} onChange={(event) => setProviderChoice(event.target.value)}>
        {providers.map((item) => <option key={item} value={item}>{backendLabel(item)}</option>)}
        <option value={CUSTOM_PROVIDER_VALUE}>{t('自定义 / 开放连接器…', 'Custom / Open Connector…', '自訂 / 開放連線器…')}</option>
      </select></label>
      {providerChoice === CUSTOM_PROVIDER_VALUE ? (
        <label>{t('自定义后端 ID', 'Custom provider ID', '自訂後端 ID')}<input value={customProvider} maxLength={64} placeholder="claude:zai / open:my-bot" onChange={(event) => setCustomProvider(event.target.value)} /></label>
      ) : null}
      <label>{t('机器 ID', 'Worker IDs', '機器 ID')}<textarea rows={2} value={workers} onChange={(event) => setWorkers(event.target.value)} placeholder={t('每行一个已连接的机器 ID', 'One connected Worker ID per line', '每行一個已連線的機器 ID')} /></label>
      <label>{t('能力', 'Capabilities', '能力')}<input value={capabilities} onChange={(event) => setCapabilities(event.target.value)} placeholder="code, git" /></label>
      <RoleFields value={selectedRoles} onChange={setSelectedRoles} t={t} />
      <ModelFields draft={models} update={setModels} selected={selectedRoles} t={t} />
      <label>{t('最大并发数', 'Maximum concurrency', '最大並行數')}<input type="number" min={1} max={100} value={concurrency} onChange={(event) => setConcurrency(event.target.value)} /></label>
      <label>{t('成本优先级', 'Cost priority', '成本優先級')}<input type="number" min={0} max={1000} value={priority} onChange={(event) => setPriority(event.target.value)} /></label>
    </fieldset>
    {validation ? <p role="alert" className="agent-pool-error">{validation}</p> : null}
    <div className="agent-pool-actions"><button type="submit" disabled={locked} className="is-primary">{t('创建并暂停', 'Create paused', '建立並暫停')}</button>
      <button type="button" disabled={locked} onClick={onDone}>{t('取消', 'Cancel', '取消')}</button></div>
  </form>;
}

function GrantForm({ profile, pool, locked, onDone, t, reauthorizing }: {
  profile: AgentProfileV1; pool: AgentPoolState; locked: boolean; onDone: () => void; t: Translate; reauthorizing?: AgentGrantV1;
}) {
  // Scope remains immutable; revoked access is renewed through its own versioned command.
  const existingScopes = new Set((pool.grantsByProfile[profile.profile_id] ?? [])
    .filter((grant) => grant.scope_type === 'project').map((grant) => grant.project_id));
  const projects = pool.projects.filter((project) => !project.archived
    && (reauthorizing ? project.project_id === reauthorizing.project_id : !existingScopes.has(project.project_id)));
  const [projectId, setProjectId] = useState(reauthorizing?.project_id ?? projects[0]?.project_id ?? '');
  const [selectedRoles, setSelectedRoles] = useState<OrchestrationAgentRole[]>(reauthorizing
    ? reauthorizing.allowed_roles.filter((role) => profile.allowed_roles.includes(role)) : [profile.allowed_roles[0]].filter(Boolean));
  const [authority, setAuthority] = useState<AgentAuthorityCeiling>('read_workspace');
  const [expires, setExpires] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [validation, setValidation] = useState('');
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (locked) return;
    const date = expires ? new Date(expires) : null;
    if (!projects.some((item) => item.project_id === projectId) || !selectedRoles.length || !confirmed
      || (date && (!Number.isFinite(date.getTime()) || date.getTime() <= Date.now()))) {
      setValidation(t('请选择项目和角色，确认授权范围；有效期须晚于当前时间。', 'Select a project and roles, confirm the scope, and use a future expiry.', '請選擇項目和角色，確認授權範圍；有效期須晚於目前時間。')); return;
    }
    setValidation('');
    try {
      const access = { allowedRoles: selectedRoles, authorityCeiling: authority, expiresAt: date?.toISOString() ?? null };
      if (reauthorizing) await pool.reauthorizeGrant(reauthorizing, access);
      else await pool.createGrant({ profileId: profile.profile_id, projectId, ...access });
      onDone();
    } catch { /* The shared mutation status handles failure. */ }
  };
  const title = reauthorizing ? t('重新授权', 'Restore access', '重新授權') : t('项目授权', 'Project access', '項目授權');
  return <form className="agent-pool-form" aria-label={title} onSubmit={(event) => { void submit(event); }}>
    <h4>{title}</h4>
    {reauthorizing ? <p>{t('请重新选择权限并确认。原有授权范围不变，默认仅允许读取工作区。', 'Choose permissions and confirm again. The original scope stays the same; access starts with read-only permissions.', '請重新選擇權限並確認。原有授權範圍不變，預設僅允許讀取工作區。')}</p> : null}
    {reauthorizing?.scope_type === 'work' ? <p>{t('限定工作', 'Work', '限定工作')}: {reauthorizing.task_head_id}</p> : null}
    {!projects.length ? <p>{reauthorizing
      ? t('原项目目前不可用，无法重新授权。请刷新检查访问权限。', 'The original project is unavailable. Refresh and check your access before restoring it.', '原項目目前不可用，無法重新授權。請重新整理檢查存取權限。')
      : t('暂无可添加授权的项目。请先创建项目；已撤销的授权可在原记录中重新授权。', 'No projects are available for new access. Create a project first, or restore a revoked access record.', '暫無可新增授權的項目。請先建立項目；已撤銷的授權可在原紀錄中重新授權。')}</p> : null}
    <fieldset className="agent-pool-fields" disabled={locked || !projects.length}>
      <label>{t('项目', 'Project', '項目')}<select value={projectId} disabled={Boolean(reauthorizing)} onChange={(event) => { setProjectId(event.target.value); setConfirmed(false); }}>
        {projects.map((project) => <option key={project.project_id} value={project.project_id}>{project.name}</option>)}
      </select></label>
      <RoleFields value={selectedRoles} allowed={profile.allowed_roles} onChange={(next) => { setSelectedRoles(next); setConfirmed(false); }} t={t} />
      <label>{t('权限上限', 'Authority ceiling', '權限上限')}<select value={authority} onChange={(event) => { setAuthority(event.target.value as AgentAuthorityCeiling); setConfirmed(false); }}>
        {(['read_workspace', 'write_workspace', 'elevated', 'external_publish'] as const).map((item) => <option value={item} key={item}>{authorityLabel(item, t)}</option>)}
      </select></label>
      <label>{t('到期时间（可选）', 'Expires at (optional)', '到期時間（選填）')}<input type="datetime-local" value={expires} onChange={(event) => { setExpires(event.target.value); setConfirmed(false); }} /></label>
      <label className="agent-pool-confirm"><input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />
        {t('允许此 Agent 在所选项目中承担这些角色，权限上限为：', 'Allow this Agent to perform these roles in the selected project, up to: ', '允許此 Agent 在所選項目中承擔這些角色，權限上限為：')}{authorityLabel(authority, t)}</label>
    </fieldset>
    {validation ? <p role="alert" className="agent-pool-error">{validation}</p> : null}
    <div className="agent-pool-actions"><button type="submit" className="is-primary" disabled={locked || !projects.length || !confirmed}>{reauthorizing ? t('确认重新授权', 'Confirm restored access', '確認重新授權') : t('确认授权', 'Confirm access', '確認授權')}</button>
      <button type="button" disabled={locked} onClick={onDone}>{t('取消', 'Cancel', '取消')}</button></div>
  </form>;
}

function ProfileCard({ profile, pool, canEdit, locked, t, locale }: {
  profile: AgentProfileV1; pool: AgentPoolState; canEdit: boolean; locked: boolean; t: Translate; locale: LocaleCode;
}) {
  const [editing, setEditing] = useState(false);
  const [models, setModels] = useState(() => modelDraft(profile.model_policy));
  const [name, setName] = useState(profile.display_name);
  const [status, setStatus] = useState(profile.status);
  const [granting, setGranting] = useState(false);
  const [revoke, setRevoke] = useState<string | null>(null);
  const [reauthorize, setReauthorize] = useState<string | null>(null);
  const [validation, setValidation] = useState('');
  const grants = pool.grantsByProfile[profile.profile_id] ?? [];
  const modelPolicy = profile.model_policy;
  const modelRouting = modelPolicy ? [
    modelPolicy.default_model ? `${t('默认', 'default', '預設')} · ${modelPolicy.default_model}` : '',
    ...Object.entries(modelPolicy.role_models ?? {}).map(([role, model]) => `${roleLabel(role as OrchestrationAgentRole, t)} · ${model}`),
    ...(modelPolicy.fallback_models?.length ? [`${t('备用', 'fallback', '備用')} · ${modelPolicy.fallback_models.join(', ')}`] : []),
  ].filter(Boolean).join(' · ') : '';
  const canGrant = canEdit && profile.owner_type === 'user';
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (locked || !canEdit) return;
    if (!name.trim() || bytes(name.trim()) > 240) { setValidation(t('名称为空或过长，请填写一个简短名称。', 'The name is empty or too long. Enter a short name.', '名稱為空或過長，請填寫一個簡短名稱。')); return; }
    const policy = normalizeModels(models, profile.allowed_roles);
    if (!policy) { setValidation(modelError(t)); return; }
    const changed = JSON.stringify(models) !== JSON.stringify(modelDraft(profile.model_policy));
    try { await pool.updateProfile(profile, { displayName: name, status, ...(changed ? { modelPolicy: policy } : {}) }); setEditing(false); } catch { /* Shared error. */ }
  };
  const revokeAccess = async (grant: AgentGrantV1) => {
    if (locked || !canGrant) return;
    try { await pool.revokeGrant(grant); setRevoke(null); } catch { /* Shared error. */ }
  };
  return <article className="agent-pool-card" aria-label={profile.display_name}>
    <header><div><span className="agent-pool-owner">{profile.owner_type === 'space' ? t('团队 Agent', 'Team Agent', '團隊 Agent') : t('我的个人 Agent', 'My personal Agent', '我的個人 Agent')}</span>
      <h3><Bot aria-hidden="true" />{profile.display_name}</h3></div><span className={`agent-pool-status is-${profile.status}`}>{statusLabel(profile.status, t)}</span></header>
    <dl><div><dt>{t('运行工具', 'Runtime', '執行工具')}</dt><dd>{backendLabel(profile.provider)}</dd></div>
      <div><dt>{t('角色', 'Roles', '角色')}</dt><dd>{profile.allowed_roles.map((role) => roleLabel(role, t)).join(' · ')}</dd></div>
      <div><dt>{t('机器', 'Workers', '機器')}</dt><dd>{profile.worker_selector.worker_ids.join(', ') || t('按可达机器选择', 'Any reachable Worker', '依可達機器選擇')}</dd></div>
      <div><dt>{t('能力', 'Capabilities', '能力')}</dt><dd>{profile.capabilities.join(', ')}</dd></div>
      <div><dt>{t('模型路由', 'Models', '模型路由')}</dt><dd>{modelRouting || t('使用运行工具默认模型', 'Provider default', '使用執行工具預設模型')}</dd></div>
      <div><dt>{t('最大并发数', 'Concurrency', '最大並行數')}</dt><dd>{profile.max_concurrency}</dd></div>
      <div><dt>{t('成本优先级', 'Cost priority', '成本優先級')}</dt><dd>{profile.cost_priority}</dd></div></dl>
    <p className="agent-pool-help">{profile.status === 'ready'
      ? t('已允许调度。分配工作时还会检查机器、运行会话、授权和剩余容量。', 'Scheduling is enabled. Assignment also checks the Worker, runtime, access and available capacity.', '已允許排程。分配工作時還會檢查機器、執行工作階段、授權和剩餘容量。')
      : t('当前状态不接收新的工作分配。已有执行仍可在工作详情中查看。', 'This status does not accept new assignments. Existing execution remains visible in Work details.', '目前狀態不接收新的工作分配。既有執行仍可在工作詳情中查看。')}</p>
    {editing && canEdit ? <form className="agent-pool-form" onSubmit={(event) => { void save(event); }}>
      <fieldset className="agent-pool-fields" disabled={locked}><label>{t('名称', 'Name', '名稱')}<input value={name} onChange={(event) => setName(event.target.value)} /></label>
        <label>{t('状态', 'Status', '狀態')}<select value={status} onChange={(event) => setStatus(event.target.value as AgentProfileStatus)}>{statuses.map((item) => <option key={item} value={item}>{statusLabel(item, t)}</option>)}</select></label>
        <ModelFields draft={models} update={setModels} selected={profile.allowed_roles} t={t} />
      </fieldset>
      {validation ? <p role="alert">{validation}</p> : null}
      <div className="agent-pool-actions"><button type="submit" className="is-primary" disabled={locked}>{t('保存', 'Save', '儲存')}</button><button type="button" disabled={locked} onClick={() => setEditing(false)}>{t('取消', 'Cancel', '取消')}</button></div>
    </form> : canEdit ? <button type="button" disabled={locked} onClick={() => { setName(profile.display_name); setStatus(profile.status); setModels(modelDraft(profile.model_policy)); setValidation(''); setEditing(true); }}>{t('编辑名称与状态', 'Edit name and status', '編輯名稱與狀態')}</button> : null}
    <section className="agent-pool-grants"><h4><ShieldCheck aria-hidden="true" />{t('项目授权', 'Project access', '項目授權')}</h4>
      {profile.owner_type === 'space' ? <p>{t('团队 Agent 面向整个空间的协调器。项目授权用于共享个人 Agent；这里的既有记录不限制团队 Agent 的调度范围。', 'Team Agents are available to the whole Space’s coordinator. Project access shares personal Agents; existing records here do not restrict team scheduling.', '團隊 Agent 面向整個空間的協調器。項目授權用於共用個人 Agent；這裡的既有記錄不限制團隊 Agent 的排程範圍。')}</p> : null}
      {!grants.length && profile.owner_type === 'user' ? <p>{t('尚未共享到项目。添加授权后，协调器才能为项目选择此 Agent。', 'Not shared with a project yet. Add access so the coordinator can select this Agent.', '尚未共用至項目。新增授權後，協調器才能為項目選擇此 Agent。')}</p> : null}
      <ul>{grants.map((grant) => {
        const expired = grant.expires_at !== null && new Date(/[zZ]|[+-]\d\d:\d\d$/.test(grant.expires_at) ? grant.expires_at : `${grant.expires_at}Z`).getTime() <= Date.now();
        const active = grant.state === 'active' && !expired;
        return <li key={grant.grant_id}><strong>{pool.projects.find((item) => item.project_id === grant.project_id)?.name ?? grant.project_id}</strong>
          <span>{grant.allowed_roles.map((role) => roleLabel(role, t)).join(' · ')} · {authorityLabel(grant.authority_ceiling, t)}</span>
          <span>{grant.state === 'revoked' ? t('已撤销', 'Revoked', '已撤銷') : expired ? t('已到期', 'Expired', '已到期') : t('有效', 'Active', '有效')}
            {grant.scope_type === 'work' ? ` · ${t('限定工作', 'Work', '限定工作')}: ${grant.task_head_id}` : ''}
            {grant.expires_at ? ` · ${t('到期', 'Expires', '到期')}: ${new Date(/[zZ]|[+-]\d\d:\d\d$/.test(grant.expires_at) ? grant.expires_at : `${grant.expires_at}Z`).toLocaleString(locale)}` : ''}</span>
          {canGrant && active ? revoke === grant.grant_id ? <div className="agent-pool-revoke"><p>{t('撤销后，此授权不能用于新的工作分配。', 'After revocation, this access cannot authorize new assignments.', '撤銷後，此授權不能用於新的工作分配。')}</p><button type="button" disabled={locked} onClick={() => { void revokeAccess(grant); }}>{t('确认撤销', 'Confirm revocation', '確認撤銷')}</button><button type="button" disabled={locked} onClick={() => setRevoke(null)}>{t('取消', 'Cancel', '取消')}</button></div>
            : <button type="button" disabled={locked} onClick={() => setRevoke(grant.grant_id)}>{t('撤销授权', 'Revoke access', '撤銷授權')}</button> : null}
          {canGrant && grant.state === 'revoked' ? reauthorize === grant.grant_id
            ? <GrantForm key={`${grant.grant_id}:${grant.version}`} profile={profile} pool={pool} locked={locked} reauthorizing={grant} t={t} onDone={() => setReauthorize(null)} />
            : <button type="button" disabled={locked} onClick={() => setReauthorize(grant.grant_id)}>{t('重新授权', 'Restore access', '重新授權')}</button> : null}
        </li>;
      })}</ul>
      {granting && canGrant ? <GrantForm profile={profile} pool={pool} locked={locked} t={t} onDone={() => setGranting(false)} /> : canGrant ? <button type="button" disabled={locked} onClick={() => setGranting(true)}>{t('添加项目授权', 'Add project access', '新增項目授權')}</button> : null}
    </section>
  </article>;
}

export function AgentPoolPanel(props: AgentPoolPanelProps) {
  // Key the entire local form state by Space even if the caller does not remount it.
  return <AgentPoolContent key={props.spaceId} {...props} />;
}
function AgentPoolContent({ spaceId, locale, csrfToken, enabled, writable, canManageTeam = false, onBack, onBusyChange, onOpenEnvironments }: AgentPoolPanelProps) {
  const t: Translate = (cn, en, tw) => pickLocale(locale, cn, en, tw);
  const pool = useAgentPool({ spaceId, csrfToken, enabled, writable });
  const [creating, setCreating] = useState(false);
  const [formRevision, setFormRevision] = useState(0);
  const busy = Boolean(pool.activeMutation) || pool.uncertain;
  useEffect(() => {
    onBusyChange?.(busy);
    return () => onBusyChange?.(false);
  }, [busy, onBusyChange]);
  const locked = !writable || pool.loading || Boolean(pool.error) || Boolean(pool.activeMutation) || pool.uncertain;
  const recover = async () => {
    try { await pool.retryMutation(); setCreating(false); setFormRevision((value) => value + 1); } catch { /* Shared status. */ }
  };
  const conflict = pool.mutationError instanceof AgentHubApiError && pool.mutationError.status === 409;
  return <section className="agent-pool-panel" aria-labelledby="agent-pool-title">
    <header className="agent-pool-header"><div>{onBack ? <button type="button" className="agent-pool-back" onClick={onBack} disabled={Boolean(pool.activeMutation) || pool.uncertain}><ArrowLeft aria-hidden="true" />{t('返回工作', 'Back to Work', '返回工作')}</button> : null}
      <h2 id="agent-pool-title"><Bot aria-hidden="true" />{t('Agent 池', 'Agent Pool', 'Agent 池')}</h2>
      <p>{t('管理团队和个人 Agent，明确它们可以承担的工作。', 'Manage team and personal Agents and the work they can take on.', '管理團隊和個人 Agent，明確它們可以承擔的工作。')}</p></div>
      <div className="agent-pool-actions"><button type="button" onClick={pool.retry} disabled={!enabled || pool.loading || Boolean(pool.activeMutation) || (pool.uncertain && !pool.error)} aria-label={t('刷新 Agent 池', 'Refresh Agent Pool', '重新整理 Agent 池')}><RefreshCw aria-hidden="true" /></button>
        {enabled && writable ? <button type="button" className="is-primary" onClick={() => setCreating(true)} disabled={locked || creating}><Plus aria-hidden="true" />{t('新增 Agent', 'Add Agent', '新增 Agent')}</button> : null}</div></header>
    {!enabled ? <p role="status">{t('当前空间尚未开放 Agent 池。', 'Agent Pool is not available in this Space.', '目前空間尚未開放 Agent 池。')}</p> : <>
      {onOpenEnvironments ? <div className="agent-pool-notice"><p>{t('启用 Agent 前，请先为项目准备机器与运行会话，再确认角色和项目授权。', 'Prepare the project’s machine and session before enabling an Agent, then confirm its roles and project access.', '啟用 Agent 前，請先為項目準備機器與執行工作階段，再確認角色和項目授權。')}</p><button type="button" disabled={locked} onClick={onOpenEnvironments}>{t('准备执行环境', 'Prepare environment', '準備執行環境')}</button></div> : null}
      {!writable ? <p className="agent-pool-notice">{t('当前为只读模式。你可以查看 Agent 配置与授权。', 'Read-only mode. You can inspect Agent configuration and access.', '目前為唯讀模式。你可以查看 Agent 設定與授權。')}</p> : null}
      {pool.mutationError ? <div role="alert" className="agent-pool-error">{pool.uncertain
        ? t('保存结果尚未确认。请重试同一次操作，避免重复创建；完成前请保留此页面。', 'The save result is unconfirmed. Retry the same operation to avoid duplicates; keep this page open until it finishes.', '儲存結果尚未確認。請重試同一次操作，避免重複建立；完成前請保留此頁面。')
        : conflict ? t('配置已变化。刷新后请检查最新内容，再提交。', 'Configuration changed. Check the refreshed values before submitting again.', '設定已變化。重新整理後請檢查最新內容，再提交。')
          : t('未能保存。请检查输入、登录状态和操作权限后重试。', 'Not saved. Check the input, sign-in and permissions, then try again.', '未能儲存。請檢查輸入、登入狀態和操作權限後重試。')}
        {pool.uncertain ? <button type="button" disabled={Boolean(pool.activeMutation) || pool.loading || Boolean(pool.error) || !writable} onClick={() => { void recover(); }}>{t('重试同一次操作', 'Retry same operation', '重試同一次操作')}</button> : null}</div> : null}
      {pool.activeMutation ? <p role="status">{t('正在保存…', 'Saving…', '正在儲存…')}</p> : null}
      {pool.loading ? <p role="status">{t('正在载入 Agent 池…', 'Loading Agent Pool…', '正在載入 Agent 池…')}</p> : null}
      {pool.error ? <div role="alert" className="agent-pool-error">{t('无法载入 Agent 配置与授权。', 'Unable to load Agent configuration and access.', '無法載入 Agent 設定與授權。')}<button type="button" onClick={pool.retry}>{t('重试', 'Try again', '重試')}</button></div> : null}
        {creating ? <CreateProfileForm pool={pool} locked={locked} canManageTeam={canManageTeam} t={t} onDone={() => setCreating(false)} /> : null}
        {!pool.profiles.length && !creating && !pool.loading && !pool.error ? <div className="agent-pool-empty"><Bot aria-hidden="true" /><h3>{t('还没有 Agent', 'No Agents yet', '還沒有 Agent')}</h3><p>{t('添加已连接机器上的 Agent。个人 Agent 可以按项目共享给团队。', 'Add an Agent on a connected Worker. Personal Agents can be shared with projects.', '新增已連線機器上的 Agent。個人 Agent 可以依項目共用給團隊。')}</p></div> : null}
        <div className="agent-pool-grid">{pool.profiles.map((profile) => <ProfileCard key={`${profile.profile_id}:${formRevision}`} profile={profile} pool={pool}
          canEdit={writable && (profile.owner_type === 'user' || canManageTeam)} locked={locked} t={t} locale={locale} />)}</div>
    </>}
  </section>;
}
