import { useEffect, useMemo, useState } from 'react';
import { apiGet, apiPut } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import { organizationRequest } from './organizationRecovery';

interface Binding { version: number; enabled: boolean; allow_write: boolean; authorized: boolean; can_manage: boolean; connection?: string; connections?: string[]; user_ids?: string[] }
interface Props { projects: { project_id: string; name: string }[]; members: { user_id: string; label: string }[]; userId: string; spaceId: string; csrfToken: string; locale: LocaleCode }

export function RemoteProjects(props: Props) {
  const t = (zh: string, en: string) => pickLocale(props.locale, zh, en);
  return <section className="organization-transparency" aria-label={t('云端与本地项目', 'Cloud and local projects')}>
    <h4>{t('云端与本地项目', 'Cloud and local projects')}</h4>
    <p>{t('在 Agent 对话中选择运行电脑，再选择本轮项目与读写范围。云端 Agent 可通过这里的授权读取或修改本地项目文件。', 'Choose the agent computer, projects and read/write scope in the conversation. Cloud agents can use these permissions to read or edit local project files.')}</p>
    {props.projects.map((project) => <RemoteProject key={project.project_id} {...props} project={project} />)}
  </section>;
}

function RemoteProject({ project, members, userId, spaceId, csrfToken, locale }: Props & { project: Props['projects'][number] }) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  const path = `/api/remote-projects/${encodeURIComponent(project.project_id)}`;
  const [value, setValue] = useState<Binding | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController(); setValue(null);
    void apiGet<Binding>(path, { ...options, signal: controller.signal }).then((result) => { if (!controller.signal.aborted) setValue(result); })
      .catch((cause: unknown) => { if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : t('远程授权暂不可用。', 'Remote access is unavailable.')); });
    return () => controller.abort();
  }, [path, options, revision]);
  async function save() {
    if (!value || busy) return;
    setBusy(true); setError('');
    const payload = { expected_version: value.version, connection: value.connection, enabled: value.enabled, allow_write: value.allow_write, user_ids: value.user_ids ?? [] };
    try {
      const recovery = await organizationRequest(userId, spaceId, path + JSON.stringify(payload), payload);
      await apiPut(path, { ...payload, request_key: recovery.requestKey }, csrfToken, options);
      recovery.complete(); setRevision((v) => v + 1);
    } catch (cause) { setError(cause instanceof Error ? cause.message : t('授权未保存，请刷新后重试。', 'Could not save access. Refresh and retry.')); }
    finally { setBusy(false); }
  }
  return <article className="organization-card"><strong>{project.name}</strong>
    {error ? <p role="alert">{error}</p> : null}
    {!value ? <p>{error ? t('连接不可用。', 'Connection unavailable.') : t('正在读取授权…', 'Loading access…')}</p> : <>
      <p>{value.enabled ? (value.authorized ? t('你可以使用此连接', 'You can use this connection') : t('尚未向你授权', 'Access has not been granted to you')) : t('尚未启用远程访问', 'Remote access is disabled')}</p>
      {value.can_manage ? <details><summary>{t('管理远程授权', 'Manage remote access')}</summary>
        {!value.connections?.length ? <p>{t('管理员需要先在服务器配置 WebCodex 项目连接。连接配置完成后，会显示在这里。', 'An administrator must first configure a WebCodex project connection on the server. Configured connections appear here.')}</p> : <fieldset disabled={busy}>
          <label>{t('项目连接', 'Project connection')}<select value={value.connection ?? ''} onChange={(e) => setValue({ ...value, connection: e.target.value })}><option value="">{t('选择连接', 'Choose connection')}</option>{value.connections.map((name) => <option key={name}>{name}</option>)}</select></label>
          <label className="organization-project"><input type="checkbox" checked={value.enabled} onChange={(e) => setValue({ ...value, enabled: e.target.checked })} />{t('启用远程访问', 'Enable remote access')}</label>
          <label className="organization-project"><input type="checkbox" checked={value.allow_write} onChange={(e) => setValue({ ...value, allow_write: e.target.checked })} />{t('允许修改文件', 'Allow file edits')}</label>
          <fieldset><legend>{t('授权成员', 'Authorized members')}</legend>{members.map((person) => <label className="organization-project" key={person.user_id}><input type="checkbox" checked={value.user_ids?.includes(person.user_id) ?? false} onChange={(e) => setValue({ ...value, user_ids: e.target.checked ? [...(value.user_ids ?? []), person.user_id] : value.user_ids?.filter((id) => id !== person.user_id) })} />{person.label}</label>)}</fieldset>
          <button disabled={!value.connection || busy} onClick={() => void save()}>{busy ? t('正在保存…', 'Saving…') : t('保存授权', 'Save access')}</button>
        </fieldset>}
      </details> : null}
    </>}
  </article>;
}
