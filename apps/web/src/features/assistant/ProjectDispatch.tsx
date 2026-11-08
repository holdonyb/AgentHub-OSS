import { useEffect, useState } from 'react';
import { apiGet } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import type { AssistantWorkScope } from './assistantTypes';

export function ProjectDispatch({ spaceId, locale, disabled, value, authorityCeiling, onChange }: {
  spaceId: string; locale: LocaleCode; disabled: boolean; value?: AssistantWorkScope; onChange: (value?: AssistantWorkScope) => void;
  authorityCeiling?: AssistantWorkScope['authority'];
}) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [projects, setProjects] = useState<{ project_id: string; name: string }[]>([]);
  const [error, setError] = useState(false);
  const [expanded, setExpanded] = useState(Boolean(value));
  useEffect(() => {
    if (!expanded) return;
    const controller = new AbortController();
    void apiGet<{ projects: typeof projects }>('/api/assistant/companions', { headers: { 'X-AgentHub-Space': spaceId }, signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) { setProjects(result.projects ?? []); setError(false); } })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [spaceId, expanded]);
  return <details className="assistant-project-dispatch" open={expanded} onToggle={(event) => setExpanded(event.currentTarget.open)}>
    <summary>{t('向项目派发工作', 'Delegate project work')}{value?.project_ids.length ? ` · ${value.project_ids.length}` : ''}</summary>
    {expanded ? <fieldset disabled={disabled}>
      <p>{t('勾选本次允许执行的项目，每个项目最多创建一项工作。', 'Select projects authorized for this request. At most one work item is created per project.')}</p>
      {value?.objective_id ? <p>{t('已关联组织目标，本次执行继续受所选运行授权约束。', 'Linked to the organization objective. The selected operating authorization still applies.')}</p> : null}
      {error ? <p role="alert">{t('项目列表暂不可用，请关闭后重新展开。', 'Projects are unavailable. Close and reopen to retry.')}</p> : null}
      {projects.map((project) => <label key={project.project_id}><input type="checkbox" checked={Boolean(value?.project_ids.includes(project.project_id))} disabled={disabled || Boolean(value?.objective_id) || (!value?.project_ids.includes(project.project_id) && (value?.project_ids.length ?? 0) >= 5)} onChange={(event) => {
        const ids = event.target.checked ? [...(value?.project_ids ?? []), project.project_id] : value?.project_ids.filter((id) => id !== project.project_id) ?? [];
        onChange(ids.length ? { ...value, project_ids: ids, authority: value?.authority ?? 'read_workspace' } : undefined);
      }} />{project.name}</label>)}
      <label>{t('允许的操作', 'Allowed work')}<select disabled={!value || disabled} value={value?.authority ?? 'read_workspace'} onChange={(event) => { if (value) onChange({ ...value, authority: event.target.value as AssistantWorkScope['authority'] }); }}>
        <option value="read_workspace">{t('阅读与研究', 'Read and research')}</option><option value="write_workspace" disabled={authorityCeiling === 'read_workspace'}>{t('修改文件并验证', 'Edit files and verify')}</option>
      </select></label>
      <small>{t('已有执行者负责落实，完成后仍需验收。模型费用由执行者的配置决定。', 'Configured project agents execute the work; acceptance remains separate. Model charges follow each agent’s configuration.')}</small>
    </fieldset> : null}
  </details>;
}
