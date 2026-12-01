import { useRef, useState } from 'react';
import { apiPost } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import { organizationRequest } from './organizationRecovery';

interface Source { task_head_id: string; task_version: number; projection_revision: number; current_run_id: string | null; project_id?: string; title?: string | null }

export function AcceptedSkillForm({ work, userId, spaceId, csrfToken, locale }: {
  work: Source[]; userId: string; spaceId: string; csrfToken: string; locale: LocaleCode;
}) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [sourceId, setSourceId] = useState('');
  const [name, setName] = useState('');
  const [content, setContent] = useState('');
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState('');
  const [error, setError] = useState('');
  const submitting = useRef(false);
  const source = work.find((item) => item.task_head_id === sourceId);
  if (!work.length) return null;
  return <details className="organization-card">
    <summary>{t('把已验收的方法保存为团队技能', 'Save an accepted method as a team skill')}</summary>
    <form onSubmit={async (event) => {
      event.preventDefault();
      if (!source?.project_id || !name.trim() || !content.trim() || submitting.current) return;
      submitting.current = true;
      setSaving(true); setError(''); setSaved('');
      const payload = { expected_version: 0, project_id: source.project_id, name: name.trim(), content: content.trim(),
        accepted_work: { task_head_id: source.task_head_id, version: source.task_version,
          projection_revision: source.projection_revision, run_id: source.current_run_id } };
      try {
        const recovery = await organizationRequest(userId, spaceId, 'skill:' + JSON.stringify(payload), payload);
        await apiPost('/api/team/skills', { ...payload, request_key: recovery.requestKey }, csrfToken,
          { headers: { 'X-AgentHub-Space': spaceId } });
        recovery.complete(); setSaved(name.trim()); setName(''); setContent('');
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : t('技能未发布，请重试。', 'Could not publish the skill. Retry.'));
      } finally {
        submitting.current = false;
        setSaving(false);
      }
    }}>
      <fieldset disabled={saving}>
        <label>{t('验收来源', 'Accepted work')}<select value={sourceId} onChange={(event) => setSourceId(event.target.value)}>
          <option value="">{t('选择已验收工作', 'Choose accepted work')}</option>
          {work.map((item) => <option key={item.task_head_id} value={item.task_head_id}>{item.title || item.task_head_id}</option>)}
        </select></label>
        <label>{t('技能名称', 'Skill name')}<input maxLength={120} value={name} onChange={(event) => setName(event.target.value)} /></label>
        <label>{t('操作方法与检查标准', 'Procedure and checks')}<textarea maxLength={12000} value={content} onChange={(event) => setContent(event.target.value)} /></label>
        <button disabled={!source?.project_id || !name.trim() || !content.trim()}>{saving ? t('正在发布…', 'Publishing…') : t('发布项目技能', 'Publish project skill')}</button>
      </fieldset>
    </form>
    {saved ? <p role="status">{t('已发布', 'Published')} · {saved}</p> : null}
    {error ? <p role="alert">{error}</p> : null}
  </details>;
}
