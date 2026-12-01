import { useEffect, useMemo, useState } from 'react';
import { apiGet, apiPost, apiPut } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import type { AssistantCompanion, AssistantRuntime } from './assistantTypes';

interface Props {
  threadId: string; spaceId: string; csrfToken: string; locale: LocaleCode;
  companion?: AssistantCompanion | null; runtime: AssistantRuntime | null;
  onSaved: (companion: AssistantCompanion | null) => void; onClose: () => void;
}
const blank = (): AssistantCompanion => ({ companion_id: '', name: '', instructions: '', memory: '', project_ids: [], runtime: null, version: 0 });

export function CompanionSettings({ threadId, spaceId, csrfToken, locale, companion, runtime, onSaved, onClose }: Props) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [items, setItems] = useState<AssistantCompanion[]>([]);
  const [projects, setProjects] = useState<{ project_id: string; name: string }[]>([]);
  const [draft, setDraft] = useState(companion ?? blank());
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  useEffect(() => {
    const controller = new AbortController();
    void apiGet<{ items: AssistantCompanion[]; projects: typeof projects }>('/api/assistant/companions', { ...options, signal: controller.signal }).then((result) => {
      if (!controller.signal.aborted) { setItems(result.items); setProjects(result.projects); }
    }).catch(() => { if (!controller.signal.aborted) setError(t('无法读取管家设置，请稍后重新打开。', 'Could not load companion settings. Close and reopen to try again.')); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [options]);

  const save = async () => {
    if (busy || loading || !draft.name.trim()) return;
    setBusy(true); setError('');
    try {
      const payload = { expected_version: draft.version, name: draft.name, instructions: draft.instructions, memory: draft.memory, project_ids: draft.project_ids, runtime };
      const saved = draft.companion_id
        ? await apiPut<AssistantCompanion>(`/api/assistant/companions/${encodeURIComponent(draft.companion_id)}`, payload, csrfToken, options)
        : await apiPost<AssistantCompanion>('/api/assistant/companions', payload, csrfToken, options);
      // Retain a successful profile write if attaching the conversation fails.
      setDraft(saved);
      await apiPut(`/api/assistant/threads/${encodeURIComponent(threadId)}/companion`, { companion_id: saved.companion_id }, csrfToken, options);
      onSaved(saved);
    } catch {
      setError(t('保存未完成。请核对项目权限；若设置已在别处修改，请重新打开后保存。', 'Could not save. Check project access; reopen if settings changed elsewhere.'));
    } finally { setBusy(false); }
  };

  return <section className="companion-settings" aria-label={t('管家设置', 'Companion settings')}>
    <header><strong>{t('管家设置', 'Companion settings')}</strong><button type="button" disabled={busy} onClick={onClose}>{t('关闭设置', 'Close settings')}</button></header>
    <p>{t('这些设置仅对你可见。保存后用于后续提问，关联项目仍遵循原有权限。', 'These settings are private to you and apply to future questions. Project access remains governed by its existing permissions.')}</p>
    {loading ? <p role="status">{t('正在读取设置…', 'Loading settings…')}</p> : null}
    {error ? <p role="alert">{error}</p> : null}
    <fieldset disabled={busy || loading}>
      <label>{t('已有管家', 'Saved companion')}<select value={draft.companion_id} onChange={(event) => setDraft(items.find((item) => item.companion_id === event.target.value) ?? blank())}><option value="">{t('创建新管家', 'Create companion')}</option>{items.map((item) => <option key={item.companion_id} value={item.companion_id}>{item.name}</option>)}</select></label>
      <label>{t('名字', 'Name')}<input value={draft.name} maxLength={80} onChange={(event) => setDraft({ ...draft, name: event.target.value })} /></label>
      <label>{t('协作偏好', 'Working preferences')}<textarea rows={3} maxLength={8000} value={draft.instructions} placeholder={t('例如：先讲进展和卡点，修改前先阅读项目约定。', 'For example: start with progress and blockers; read project guidelines before editing.')} onChange={(event) => setDraft({ ...draft, instructions: event.target.value })} /></label>
      <label>{t('希望管家记住的内容', 'Things to remember')}<textarea rows={3} maxLength={8000} value={draft.memory} placeholder={t('填写你希望长期保留的背景；可以随时修改或清空。', 'Add background you want to retain. You can edit or clear it anytime.')} onChange={(event) => setDraft({ ...draft, memory: event.target.value })} /></label>
      <div className="companion-projects"><strong>{t('关联项目', 'Associated projects')}</strong>{projects.length ? projects.map((project) => <label key={project.project_id}><input type="checkbox" checked={draft.project_ids.includes(project.project_id)} onChange={(event) => setDraft({ ...draft, project_ids: event.target.checked ? [...draft.project_ids, project.project_id] : draft.project_ids.filter((id) => id !== project.project_id) })} />{project.name}</label>) : <small>{t('暂无可关联的项目。', 'No projects available.')}</small>}</div>
      {draft.unavailable_project_count ? <p>{t('部分原关联项目已不可访问；保存将移除这些关联。', 'Some associated projects are no longer accessible; saving removes those associations.')}</p> : null}
      <small>{t('保存时会记住当前选择的模型来源。', 'Saving also remembers the currently selected model source.')}</small>
      <button type="button" disabled={!draft.name.trim()} onClick={() => void save()}>{busy ? t('正在保存…', 'Saving…') : t('保存并用于此对话', 'Save and use in this conversation')}</button>
    </fieldset>
  </section>;
}
