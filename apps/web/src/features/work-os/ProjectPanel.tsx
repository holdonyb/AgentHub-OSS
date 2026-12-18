import { useEffect, useMemo, useState } from 'react';
import type { WorkProjectGraphV2, WorkProjectV2, WorkTaskHeadV2 } from '@agenthub/protocol';
import { ArrowLeft, CheckCircle2, CircleAlert, FolderKanban, RefreshCw } from 'lucide-react';

import { apiGet } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import { attentionLabel } from './workOsModel';
import './project-center.css';

interface ProjectPanelProps {
  spaceId: string;
  locale: LocaleCode;
  onBack: () => void;
  onOpenWork?: (taskHeadId: string, projectId: string) => void;
  onCreateWork?: () => void;
}

const requestOptions = (spaceId: string, signal?: AbortSignal) => ({
  headers: { 'X-AgentHub-Space': spaceId },
  signal,
});

async function loadProjectGraph(spaceId: string, projectId: string, signal: AbortSignal): Promise<WorkProjectGraphV2> {
  const items: WorkProjectGraphV2['items'] = [];
  let cursor: string | null = null;
  let first: WorkProjectGraphV2 | null = null;
  let pageCount = 0;
  do {
    const params = new URLSearchParams({ limit: '200' });
    if (cursor) params.set('cursor', cursor);
    if (first) params.set('graph_version', String(first.graph_version));
    const result = await apiGet<WorkProjectGraphV2>(
      `/api/work-graph/v2/projects/${encodeURIComponent(projectId)}/graph?${params.toString()}`,
      requestOptions(spaceId, signal),
    );
    if (result.schema !== 'work-graph.project-graph.v2' || !Array.isArray(result.items)) throw new Error('Invalid project graph');
    first ??= result;
    items.push(...result.items);
    cursor = result.next_cursor;
    pageCount += 1;
    if (pageCount >= 20 && cursor) throw new Error('Project graph exceeds the supported page limit');
  } while (cursor);
  if (!first) throw new Error('Project graph is empty');
  return { ...first, items, next_cursor: null };
}

function projectStatus(project: WorkProjectV2, locale: LocaleCode) {
  return project.archived
    ? pickLocale(locale, '已归档', 'Archived', '已封存')
    : pickLocale(locale, '进行中', 'Active', '進行中');
}

function taskTone(task: WorkTaskHeadV2) {
  if (task.attention_state === 'blocked' || task.execution_state === 'failed' || task.review_state === 'rejected') return 'danger';
  if (task.attention_state !== 'none' || task.review_state === 'pending') return 'attention';
  if (task.execution_state === 'running' || task.execution_state === 'queued') return 'active';
  if (task.execution_state === 'succeeded' || task.review_state === 'accepted') return 'success';
  return 'neutral';
}

function projectStats(graph: WorkProjectGraphV2 | null) {
  const items = graph?.items ?? [];
  return {
    total: items.length,
    active: items.filter((item) => item.execution_state === 'running' || item.execution_state === 'queued').length,
    review: items.filter((item) => item.review_state === 'pending' || item.attention_state === 'review_required').length,
    attention: items.filter((item) => item.attention_state !== 'none' || item.execution_state === 'failed').length,
  };
}

export function ProjectPanel({ spaceId, locale, onBack, onOpenWork, onCreateWork }: ProjectPanelProps) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const [projects, setProjects] = useState<WorkProjectV2[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState('');
  const [graphs, setGraphs] = useState<Record<string, WorkProjectGraphV2>>({});
  const [loading, setLoading] = useState(true);
  const [graphLoading, setGraphLoading] = useState(false);
  const [error, setError] = useState(false);
  const [graphError, setGraphError] = useState(false);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(false);
    apiGet<{ items: WorkProjectV2[] }>('/api/work-graph/v2/projects', requestOptions(spaceId, controller.signal))
      .then((result) => {
        if (controller.signal.aborted) return;
        const next = result.items;
        setProjects(next);
        setSelectedProjectId((current) => next.some((project) => project.project_id === current)
          ? current : next[0]?.project_id ?? '');
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setError(true);
          setProjects([]);
          setSelectedProjectId('');
        }
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [spaceId, reload]);

  useEffect(() => {
    setGraphError(false);
    setGraphLoading(false);
    if (!selectedProjectId) return;
    const cached = graphs[selectedProjectId];
    if (cached) return;
    const controller = new AbortController();
    setGraphLoading(true);
    setGraphError(false);
    loadProjectGraph(spaceId, selectedProjectId, controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        setGraphs((current) => ({ ...current, [selectedProjectId]: result }));
      })
      .catch(() => { if (!controller.signal.aborted) setGraphError(true); })
      .finally(() => { if (!controller.signal.aborted) setGraphLoading(false); });
    return () => controller.abort();
  }, [graphs, selectedProjectId, spaceId]);

  const selectedProject = projects.find((project) => project.project_id === selectedProjectId) ?? null;
  const graph = selectedProjectId ? graphs[selectedProjectId] ?? null : null;
  const stats = useMemo(() => projectStats(graph), [graph]);

  return (
    <section className="project-center" aria-labelledby="project-center-title">
      <header className="project-center__header">
        <div>
          <button type="button" className="project-center__back" onClick={onBack}><ArrowLeft aria-hidden="true" />{t('返回工作', 'Back to Work', '返回工作')}</button>
          <h2 id="project-center-title"><FolderKanban aria-hidden="true" />{t('项目中心', 'Projects', '項目中心')}</h2>
          <p>{t('按项目查看团队工作、执行状态和验收入口。项目权限决定你能看到的内容。', 'View team Work, execution state, and review entry points by project. Project access controls what you can see.', '按項目檢視團隊工作、執行狀態與驗收入口。項目權限決定你能檢視的內容。')}</p>
        </div>
        <div className="project-center__actions">
          {onCreateWork ? <button type="button" className="is-primary" onClick={onCreateWork}>{t('新建工作', 'Create Work', '建立工作')}</button> : null}
          <button type="button" aria-label={t('刷新项目', 'Refresh projects', '重新整理項目')} disabled={loading || graphLoading} onClick={() => { setGraphs({}); setReload((value) => value + 1); }}><RefreshCw aria-hidden="true" /></button>
        </div>
      </header>
      {error ? <div className="project-center__error" role="alert"><CircleAlert aria-hidden="true" />{t('无法读取项目。请检查登录状态和项目权限后重试。', 'Projects could not be loaded. Check sign-in and project access, then retry.', '無法讀取項目。請檢查登入狀態與項目權限後重試。')}<button type="button" onClick={() => setReload((value) => value + 1)}>{t('重试', 'Try again', '重試')}</button></div> : null}
      {loading ? <p className="project-center__state" role="status">{t('正在载入项目…', 'Loading projects…', '正在載入項目…')}</p> : !projects.length && !error ? (
        <div className="project-center__empty"><FolderKanban aria-hidden="true" /><strong>{t('还没有可见项目', 'No visible projects yet', '還沒有可見項目')}</strong><span>{t('创建第一项工作后，项目会出现在这里。', 'Create your first Work and its project will appear here.', '建立第一項工作後，項目會出現在這裡。')}</span>{onCreateWork ? <button type="button" className="is-primary" onClick={onCreateWork}>{t('创建第一项工作', 'Create your first Work', '建立第一項工作')}</button> : null}</div>
      ) : (
        <div className="project-center__layout">
          <nav className="project-center__list" aria-label={t('项目列表', 'Project list', '項目清單')}>
            {projects.map((project) => {
              const itemGraph = graphs[project.project_id];
              const itemStats = projectStats(itemGraph ?? null);
              return <button type="button" key={project.project_id} className={project.project_id === selectedProjectId ? 'is-selected' : ''} onClick={() => setSelectedProjectId(project.project_id)}>
                <span><strong>{project.name}</strong><small>{projectStatus(project, locale)}</small></span>
                <em>{itemGraph ? `${itemStats.total}` : '—'}</em>
              </button>;
            })}
          </nav>
          <main className="project-center__detail">
            {selectedProject ? <>
              <header><div><span>{projectStatus(selectedProject, locale)}</span><h3>{selectedProject.name}</h3><p>{selectedProject.description_markdown || t('这个项目还没有描述。', 'This project has no description yet.', '這個項目尚未有描述。')}</p></div></header>
              <div className="project-center__stats" aria-label={t('项目统计', 'Project summary', '項目統計')}>
                <div><strong>{stats.total}</strong><span>{t('全部工作', 'All Work', '全部工作')}</span></div>
                <div className="is-active"><strong>{stats.active}</strong><span>{t('执行中', 'Running', '執行中')}</span></div>
                <div className="is-review"><strong>{stats.review}</strong><span>{t('待验收', 'Needs review', '待驗收')}</span></div>
                <div className="is-attention"><strong>{stats.attention}</strong><span>{t('需处理', 'Needs attention', '需處理')}</span></div>
              </div>
              {graphLoading && !graph ? <p className="project-center__state" role="status">{t('正在载入项目工作…', 'Loading project Work…', '正在載入項目工作…')}</p> : graphError ? <div className="project-center__error" role="alert"><CircleAlert aria-hidden="true" />{t('无法读取这个项目的工作。', 'This project Work could not be loaded.', '無法讀取這個項目的工作。')}<button type="button" onClick={() => setGraphs((current) => { const next = { ...current }; delete next[selectedProjectId]; return next; })}>{t('重试', 'Try again', '重試')}</button></div> : graph && graph.items.length ? <div className="project-center__tasks" aria-label={t('项目工作', 'Project Work', '項目工作')}>
                {graph.items.map((task) => <button type="button" key={task.task_head_id} onClick={() => onOpenWork?.(task.task_head_id, selectedProject.project_id)}>
                  <span className={`project-center__task-dot tone-${taskTone(task)}`} aria-hidden="true" />
                  <span><strong>{task.title}</strong><small>{attentionLabel(task, locale)}</small></span>
                  <CheckCircle2 aria-hidden="true" />
                </button>)}
              </div> : <p className="project-center__state">{t('这个项目里还没有工作。', 'This project has no Work yet.', '這個項目裡尚未有工作。')}</p>}</> : null}
          </main>
        </div>
      )}
    </section>
  );
}
