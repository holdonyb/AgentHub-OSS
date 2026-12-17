import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Check, FolderPlus, Plus, X } from 'lucide-react';
import { AgentHubApiError } from '@agenthub/client-core';
import type { WorkProjectV2, WorkTaskCreateV2, WorkTaskCreatedV2 } from '@agenthub/protocol';
import { apiGet, apiPost } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import './create-work.css';

interface Props {
  spaceId: string;
  locale: LocaleCode;
  csrfToken?: string;
  onCreated: (result: WorkTaskCreatedV2) => void;
  onClose: () => void;
}
type PendingSave = { kind: 'project'; body: { mutation_id: string; name: string } }
  | { kind: 'work'; body: WorkTaskCreateV2 };
function mutationId() {
  if (globalThis.crypto.randomUUID) return `web-create-${globalThis.crypto.randomUUID()}`;
  const random = globalThis.crypto.getRandomValues(new Uint8Array(16));
  return `web-create-${Array.from(random, (value) => value.toString(16).padStart(2, '0')).join('')}`;
}
const bytes = (value: string) => new TextEncoder().encode(value).length;

export function CreateWorkDialog({ spaceId, locale, csrfToken, onCreated, onClose }: Props) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleRef = useRef<HTMLInputElement>(null);
  const lifecycle = useRef(0);
  const submitting = useRef(false);
  const pending = useRef<PendingSave | null>(null);
  const contract = useRef<{ title: string; brief_markdown: string; acceptance_criteria: string[]; verification_contract?: Record<string, string> } | null>(null);
  const [projects, setProjects] = useState<WorkProjectV2[]>([]);
  const [projectId, setProjectId] = useState('');
  const [projectName, setProjectName] = useState('');
  const [title, setTitle] = useState('');
  const [objective, setObjective] = useState('');
  const [criteria, setCriteria] = useState('');
  const [checks, setChecks] = useState<Record<string, string>>({});
  const criteriaLines = criteria.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  // Edits never silently transfer an automated check to a different criterion.
  const lineKey = (text: string, index: number) => JSON.stringify([index, text]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [reload, setReload] = useState(0);
  const locked = saving || uncertain;

  useEffect(() => {
    const generation = ++lifecycle.current;
    const priorFocus = document.activeElement as HTMLElement | null;
    const dialog = dialogRef.current;
    dialog?.showModal();
    titleRef.current?.focus();
    return () => {
      if (lifecycle.current === generation) ++lifecycle.current;
      dialog?.close();
      if (priorFocus?.isConnected) priorFocus.focus();
    };
  }, [spaceId]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadError(false);
    apiGet<{ items: WorkProjectV2[] }>('/api/work-graph/v2/projects', {
      headers: { 'X-AgentHub-Space': spaceId }, signal: controller.signal,
    }).then(({ items }) => {
      if (controller.signal.aborted) return;
      const available = items.filter((item) => !item.archived);
      setProjects(available);
      setProjectId((current) => available.some((item) => item.project_id === current) ? current : available[0]?.project_id ?? '');
    }).catch(() => {
      if (!controller.signal.aborted) setLoadError(true);
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [reload, spaceId]);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (submitting.current || loading || loadError) return;
    const generation = lifecycle.current;
    const isCurrent = () => lifecycle.current === generation;
    let selectedProject = projects.find((item) => item.project_id === projectId);
    if (!pending.current) {
      const lines = criteria.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
      if (!title.trim() || !objective.trim() || !lines.length || (!selectedProject && !projectName.trim())) {
        setError(t('请填写项目、标题、目标和至少一条验收条件。', 'Add a project, title, objective and at least one acceptance criterion.', '請填寫項目、標題、目標和至少一條驗收條件。'));
        return;
      }
      const verification = Object.fromEntries(lines.flatMap((line, i) => {
        const preset = checks[lineKey(line, i)];
        return preset ? [[`criterion-${i + 1}`, preset]] : [];
      }));
      if (Object.keys(verification).length > 16) {
        setError(t('每项任务最多设置 16 条自动检查。', 'Select up to 16 automatic checks.', '每項任務最多設定 16 條自動檢查。'));
        return;
      }
      const draft = { title: title.trim(), brief_markdown: objective.trim(), acceptance_criteria: lines,
        ...(Object.keys(verification).length ? { verification_contract: verification } : {}) };
      if (bytes(draft.title) > 240 || bytes(draft.brief_markdown) > 64 * 1024 || lines.length > 64
        || lines.some((line) => bytes(line) > 4096) || bytes(JSON.stringify(draft)) > 63 * 1024
        || (!selectedProject && bytes(projectName.trim()) > 240)) {
        setError(t('内容过长。请缩短标题或目标，验收条件最多 64 条。', 'Content is too long. Shorten the title or objective; use up to 64 acceptance criteria.', '內容過長。請縮短標題或目標，驗收條件最多 64 條。'));
        return;
      }
      contract.current = draft;
      pending.current = selectedProject
        ? { kind: 'work', body: { ...draft, mutation_id: mutationId(), project_id: selectedProject.project_id, expected_version: selectedProject.graph_version } }
        : { kind: 'project', body: { mutation_id: mutationId(), name: projectName.trim() } };
    }
    submitting.current = true;
    setSaving(true);
    setError('');
    const options = { headers: { 'X-AgentHub-Space': spaceId } };
    try {
      if (pending.current.kind === 'project') {
        const request = pending.current;
        const result = await apiPost<{ project_id: string; version: number; graph_version: number }>(
          '/api/work-graph/v2/projects', request.body, csrfToken, options,
        );
        if (!isCurrent()) return;
        selectedProject = { ...result, name: request.body.name, description_markdown: '', archived: false };
        setProjects((current) => [...current, selectedProject!]);
        setProjectId(result.project_id);
        pending.current = { kind: 'work', body: { ...contract.current!, mutation_id: mutationId(), project_id: result.project_id, expected_version: result.graph_version } };
      }
      const result = await apiPost<WorkTaskCreatedV2>('/api/work-graph/v2/tasks', pending.current.body, csrfToken, options);
      if (!isCurrent()) return;
      pending.current = null;
      setUncertain(false);
      onCreated(result);
    } catch (caught) {
      if (!isCurrent()) return;
      const definitive = caught instanceof AgentHubApiError && caught.status >= 400 && caught.status < 500 && caught.status !== 408;
      if (definitive) {
        pending.current = null;
        setUncertain(false);
        if (caught.status === 409) {
          setError(t('项目已发生变化。刷新完成后，请检查内容并再次创建。', 'The project changed. After it refreshes, check your draft and create again.', '項目已發生變化。重新整理完成後，請檢查內容並再次建立。'));
          setReload((value) => value + 1);
        } else if (caught.status === 401 || caught.status === 403) {
          setError(t('无法保存。请确认登录状态和项目权限。', 'Unable to save. Check your sign-in and project permissions.', '無法儲存。請確認登入狀態和項目權限。'));
        } else {
          setError(t('未能保存。请检查内容和项目状态后重试。', 'Not saved. Check the content and project status, then try again.', '未能儲存。請檢查內容和項目狀態後重試。'));
        }
      } else {
        setUncertain(true);
        setError(t('保存结果尚未确认。重试会继续同一次创建，不会重复添加。', 'The save result is unconfirmed. Retry the same request without creating a duplicate.', '儲存結果尚未確認。重試會繼續同一次建立，不會重複新增。'));
      }
    } finally {
      if (isCurrent()) {
        submitting.current = false;
        setSaving(false);
      }
    }
  };

  return (
    <dialog className="work-create-dialog" ref={dialogRef} aria-labelledby="work-create-title"
      onKeyDown={(event) => {
        if (event.key !== 'Tab') return;
        const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>(
          'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled)',
        ));
        const first = controls[0];
        const last = controls.at(-1);
        if (!first) { event.preventDefault(); return; }
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault(); last?.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault(); first.focus();
        }
      }}
      onCancel={(event) => { event.preventDefault(); if (!locked) onClose(); }}>
      <form onSubmit={(event) => { void submit(event); }} noValidate>
        <header>
          <div className="work-create-heading"><span><Plus aria-hidden="true" />{t('工作目标', 'Work Contract', '工作目標')}</span>
            <h2 id="work-create-title">{t('新建工作', 'Create Work', '建立工作')}</h2>
            <p>{t('先明确要交付什么。保存后不会自动开始执行。', 'Define the delivery first. Saving does not start execution.', '先明確要交付什麼。儲存後不會自動開始執行。')}</p>
          </div>
          <button type="button" className="work-create-close" disabled={locked} onClick={onClose} aria-label={t('关闭', 'Close', '關閉')}><X aria-hidden="true" /></button>
        </header>
        <div className="work-create-fields">
          {loading ? <p role="status">{t('正在载入项目…', 'Loading projects…', '正在載入項目…')}</p> : loadError ? (
            <div role="alert" className="work-create-error">{t('无法载入项目。你的输入已保留。', 'Projects could not be loaded. Your draft is preserved.', '無法載入項目。你的輸入已保留。')}
              <button type="button" onClick={() => setReload((value) => value + 1)}>{t('重新载入', 'Reload projects', '重新載入')}</button>
            </div>
          ) : projects.length ? (
            <label>{t('项目', 'Project', '項目')}<select value={projectId} disabled={locked} onChange={(event) => setProjectId(event.target.value)}>
              {projects.map((project) => <option key={project.project_id} value={project.project_id}>{project.name}</option>)}
            </select></label>
          ) : (
            <div className="work-create-first-project"><FolderPlus aria-hidden="true" /><div>
              <label>{t('项目名称', 'Project name', '項目名稱')}<input value={projectName} disabled={locked} maxLength={240} onChange={(event) => setProjectName(event.target.value)} placeholder={t('例如：AgentHub', 'For example: AgentHub', '例如：AgentHub')} /></label>
              <p>{t('为第一项工作建立项目，后续工作可以继续使用。', 'Create a project for this Work and future deliveries.', '為第一項工作建立項目，後續工作可以繼續使用。')}</p>
            </div></div>
          )}
          <label>{t('标题', 'Title', '標題')}<input ref={titleRef} autoFocus value={title} disabled={locked} maxLength={240} onChange={(event) => setTitle(event.target.value)} placeholder={t('例如：修复移动端重复通知', 'For example: Fix duplicate mobile notifications', '例如：修復行動端重複通知')} /></label>
          <label>{t('目标', 'Objective', '目標')}<textarea rows={3} value={objective} disabled={locked} maxLength={64 * 1024} onChange={(event) => setObjective(event.target.value)} placeholder={t('描述期望结果、范围和需要遵守的限制。', 'Describe the outcome, scope and constraints.', '描述期望結果、範圍和需要遵守的限制。')} /></label>
          <label>{t('验收条件', 'Acceptance criteria', '驗收條件')}<textarea rows={4} value={criteria} disabled={locked} maxLength={64 * 1024} aria-describedby="work-criteria-help" onChange={(event) => setCriteria(event.target.value)} placeholder={t('每个事件只产生一条通知\n相关回归测试通过', 'One notification per event\nRelevant regression tests pass', '每個事件只產生一條通知\n相關回歸測試通過')} /></label>
          <p id="work-criteria-help" className="work-create-help"><Check aria-hidden="true" />{t('每行一条，描述可以检查的结果。', 'One per line. Describe outcomes you can check.', '每行一條，描述可以檢查的結果。')}</p>
          {criteriaLines.length > 0 && criteriaLines.length <= 64 ? <details className="work-checks">
            <summary>{t('自动检查', 'Automatic checks', '自動檢查')} · {criteriaLines.filter((line, i) => checks[lineKey(line, i)]).length}</summary>
            <p>{t('每条条件可选一项检查。验证时请提交改动并保持目录干净。运行项目测试还需要机器管理员授权。', 'Select one check per criterion. Commit changes and keep the workspace clean. Project tests require local authorization.', '每條條件可選一項檢查。驗證時請提交改動並保持目錄乾淨。執行專案測試還需要機器管理員授權。')}</p>
            {criteriaLines.map((line, i) => {
              const key = lineKey(line, i);
              return <label key={key}>{i + 1}. {line}
                <select disabled={locked} value={checks[key] || ''} onChange={(event) => {
                  const preset = event.target.value;
                  setChecks((current) => ({ ...current, [key]: preset }));
                }}>
                  <option value="">{t('人工验收', 'Manual review', '人工驗收')}</option>
                  <option value="git_diff">{t('Git 差异格式', 'Git diff formatting', 'Git 差異格式')}</option>
                  <option value="sensitive_paths">{t('敏感文件路径', 'Sensitive file paths', '敏感檔案路徑')}</option>
                  <option value="python_syntax">{t('Python 语法', 'Python syntax', 'Python 語法')}</option>
                  <optgroup label={t('需本机授权', 'Local authorization required', '需本機授權')}>
                    {['pytest', 'unittest', 'npm_test', 'npm_build', 'npm_typecheck'].map((preset) =>
                      <option key={preset} value={preset}>{preset.replace('npm_', 'npm run ')}</option>)}
                  </optgroup>
                </select>
              </label>;
            })}
          </details> : null}
          {error ? <p role="alert" className="work-create-error">{error}</p> : null}
        </div>
        <footer><span>{t('执行前仍需确认计划。', 'Confirm the plan before execution.', '執行前仍需確認計畫。')}</span>
          <button type="submit" className="work-create-submit" disabled={saving || loading || loadError}>
            {saving ? t('正在保存…', 'Saving…', '正在儲存…') : uncertain ? t('重试保存', 'Retry save', '重試儲存') : t('创建工作', 'Create Work', '建立工作')}
          </button>
        </footer>
      </form>
    </dialog>
  );
}
