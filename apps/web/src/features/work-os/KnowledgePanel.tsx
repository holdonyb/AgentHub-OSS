import { useEffect, useState } from 'react';
import { BookOpen, CircleAlert, FileText, RefreshCw } from 'lucide-react';

import { apiGet } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import './knowledge-panel.css';

interface TeamSkillSummary {
  skill_id: string;
  name: string;
  project_id: string | null;
  active_revision: number;
  latest_revision: number;
  version: number;
  archived: boolean;
  updated_at: string;
}

interface TeamSkillDetail extends TeamSkillSummary {
  content: string;
  sha256: string;
  revisions: Array<{ revision: number; sha256: string; created_at: string }>;
}

interface KnowledgePanelProps {
  spaceId: string;
  locale: LocaleCode;
  onBack: () => void;
}

const requestOptions = (spaceId: string, signal?: AbortSignal) => ({
  headers: { 'X-AgentHub-Space': spaceId },
  signal,
});

function formatDate(value: string, locale: LocaleCode) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat(locale === 'zh-TW' ? 'zh-TW' : locale === 'en-US' ? 'en-US' : 'zh-CN', {
    year: 'numeric', month: 'short', day: 'numeric',
  }).format(date);
}

export function KnowledgePanel({ spaceId, locale, onBack }: KnowledgePanelProps) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const [skills, setSkills] = useState<TeamSkillSummary[]>([]);
  const [selectedSkillId, setSelectedSkillId] = useState('');
  const [detail, setDetail] = useState<TeamSkillDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState(false);
  const [detailError, setDetailError] = useState(false);
  const [detailRetry, setDetailRetry] = useState(0);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(false);
    apiGet<{ items: TeamSkillSummary[] }>('/api/team/skills', requestOptions(spaceId, controller.signal))
      .then((result) => {
        if (controller.signal.aborted) return;
        setSkills(result.items);
        setSelectedSkillId((current) => result.items.some((item) => item.skill_id === current)
          ? current : result.items.find((item) => !item.archived)?.skill_id ?? result.items[0]?.skill_id ?? '');
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setError(true);
          setSkills([]);
          setSelectedSkillId('');
        }
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [reload, spaceId]);

  useEffect(() => {
    if (!selectedSkillId) {
      setDetail(null);
      setDetailError(false);
      return;
    }
    const controller = new AbortController();
    setDetail(null);
    setDetailLoading(true);
    setDetailError(false);
    apiGet<TeamSkillDetail>(`/api/team/skills/${encodeURIComponent(selectedSkillId)}`, requestOptions(spaceId, controller.signal))
      .then((result) => { if (!controller.signal.aborted) setDetail(result); })
      .catch(() => { if (!controller.signal.aborted) { setDetail(null); setDetailError(true); } })
      .finally(() => { if (!controller.signal.aborted) setDetailLoading(false); });
    return () => controller.abort();
  }, [detailRetry, selectedSkillId, spaceId]);

  return (
    <section className="knowledge-panel" aria-labelledby="knowledge-panel-title">
      <header className="knowledge-panel__header">
        <div>
          <button type="button" className="knowledge-panel__back" onClick={onBack}><BookOpen aria-hidden="true" />{t('返回工作', 'Back to Work', '返回工作')}</button>
          <h2 id="knowledge-panel-title"><BookOpen aria-hidden="true" />{t('团队知识', 'Team knowledge', '團隊知識')}</h2>
          <p>{t('把已验证的方法、检查标准和团队技能集中在这里。内容只读，实际使用仍受项目和模型权限控制。', 'Keep verified methods, checks, and team skills in one place. This view is read-only and use remains subject to project and model permissions.', '把已驗證的方法、檢查標準與團隊技能集中在這裡。內容唯讀，實際使用仍受項目與模型權限控制。')}</p>
        </div>
        <button type="button" aria-label={t('刷新知识', 'Refresh knowledge', '重新整理知識')} disabled={loading || detailLoading} onClick={() => { setDetail(null); setReload((value) => value + 1); }}><RefreshCw aria-hidden="true" /></button>
              </header>
      {error ? <div className="knowledge-panel__error" role="alert"><CircleAlert aria-hidden="true" />{t('无法读取团队知识。请检查登录状态和权限后重试。', 'Team knowledge could not be loaded. Check sign-in and access, then retry.', '無法讀取團隊知識。請檢查登入狀態與權限後重試。')}<button type="button" onClick={() => setReload((value) => value + 1)}>{t('重试', 'Try again', '重試')}</button></div> : null}
      {loading ? <p className="knowledge-panel__state" role="status">{t('正在载入团队知识…', 'Loading team knowledge…', '正在載入團隊知識…')}</p> : !skills.length && !error ? (
        <div className="knowledge-panel__empty"><FileText aria-hidden="true" /><strong>{t('还没有团队技能', 'No team skills yet', '還沒有團隊技能')}</strong><span>{t('验收一项工作后，可以从组织面板把方法保存为团队技能。', 'After accepting a Work, save its method as a team skill from the organization panel.', '驗收一項工作後，可以從組織面板把方法儲存為團隊技能。')}</span></div>
      ) : (
        <div className="knowledge-panel__layout">
          <nav className="knowledge-panel__list" aria-label={t('团队技能列表', 'Team skill list', '團隊技能清單')}>
            {skills.map((skill) => <button type="button" key={skill.skill_id} className={skill.skill_id === selectedSkillId ? 'is-selected' : ''} onClick={() => setSelectedSkillId(skill.skill_id)}>
              <span><strong>{skill.name}</strong><small>{skill.archived ? t('已归档', 'Archived', '已封存') : `${t('版本', 'Revision', '版本')} ${skill.active_revision}`}</small></span>
              <em>{skill.archived ? '—' : skill.latest_revision}</em>
            </button>)}
          </nav>
          <main className="knowledge-panel__detail">
            {detailLoading && !detail ? <p className="knowledge-panel__state" role="status">{t('正在载入技能内容…', 'Loading skill content…', '正在載入技能內容…')}</p> : detailError ? <div className="knowledge-panel__error" role="alert"><CircleAlert aria-hidden="true" />{t('无法读取这项技能。', 'This skill could not be loaded.', '無法讀取這項技能。')}<button type="button" onClick={() => setDetailRetry((value) => value + 1)}>{t('重试', 'Try again', '重試')}</button></div> : detail ? <>
              <header><span>{detail.archived ? t('已归档', 'Archived', '已封存') : t('团队技能', 'Team skill', '團隊技能')}</span><h3>{detail.name}</h3><p>{t(`最近更新于 ${formatDate(detail.updated_at, locale)}`, `Updated ${formatDate(detail.updated_at, locale)}`, `最近更新於 ${formatDate(detail.updated_at, locale)}`)} · {t(`当前版本 ${detail.active_revision}`, `Active revision ${detail.active_revision}`, `目前版本 ${detail.active_revision}`)}</p></header>
              <pre>{detail.content}</pre>
              <footer>{t('内容摘要', 'Content digest', '內容摘要')} · <code>{detail.sha256.slice(0, 12)}…</code> · {detail.revisions.length} {t('个版本', 'revisions', '個版本')}</footer>
            </> : null}
          </main>
        </div>
      )}
    </section>
  );
}

export default KnowledgePanel;
