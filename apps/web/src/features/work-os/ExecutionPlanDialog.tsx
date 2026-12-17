import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import type { WorkExecutionPlanCreateV2, WorkExecutionPlanStepV2, WorkRunMutationResultV2, WorkTaskDetailV2 } from '@agenthub/protocol';
import { ListOrdered, Plus, X } from 'lucide-react';
import { apiGet, apiPost } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import './execution-plan.css';

export interface ExecutionPlanDialogProps {
  detail: WorkTaskDetailV2;
  spaceId: string;
  locale: LocaleCode;
  csrfToken?: string;
  writable: boolean;
  accessUnavailable?: boolean;
  onSaved: () => void;
  onReload: () => void;
  onClose: () => void;
  onBusyChange?: (busy: boolean) => void;
}

type DraftStep = Omit<WorkExecutionPlanStepV2, 'required_capabilities' | 'depends_on'> & { capabilities: string };
type Envelope = {
  path: string;
  body: WorkExecutionPlanCreateV2 | { mutation_id: string; expected_version: number };
  runId?: string;
};
const byteLength = (value: string) => new TextEncoder().encode(value).length;
function mutationId() {
  if (globalThis.crypto?.randomUUID) return `web-plan-${globalThis.crypto.randomUUID()}`;
  return `web-plan-${Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), (v) => v.toString(16).padStart(2, '0')).join('')}`;
}

function PlanDialog({ detail, spaceId, locale, csrfToken, writable, accessUnavailable = false, onSaved, onReload, onClose, onBusyChange }: ExecutionPlanDialogProps) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const id = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const firstInput = useRef<HTMLInputElement>(null);
  const submitButton = useRef<HTMLButtonElement>(null);
  const recoveryButton = useRef<HTMLButtonElement>(null);
  const lifecycle = useRef(0);
  const busyCallback = useRef(onBusyChange);
  const callbacks = useRef({ onSaved, onReload });
  callbacks.current = { onSaved, onReload };
  const latestDetail = useRef(detail);
  latestDetail.current = detail;
  const submitting = useRef(false);
  const checkingAccess = useRef(false);
  const pending = useRef<Envelope | null>(null);
  const nextKey = useRef(2);
  const automatic = detail.task.acceptance_criteria.some((c) => c.verification_contract === 'automated_command');
  const [parallel, setParallel] = useState(false);
  const stepLimit = automatic ? 31 : 32;
  const [steps, setSteps] = useState<DraftStep[]>(() => [{
    key: 'step-1', kind: 'implement', title: detail.task.title,
    objective_markdown: detail.task.brief_markdown, capabilities: '', authority_ceiling: 'read_workspace',
  }]);
  const [saving, setSaving] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [accessDenied, setAccessDenied] = useState(false);
  const [accessLoading, setAccessLoading] = useState(false);
  const [error, setError] = useState('');
  const [refreshFence, setRefreshFence] = useState<WorkTaskDetailV2 | null>(null);
  const [reloadRequested, setReloadRequested] = useState(false);
  const locked = saving || uncertain;
  const refreshRequired = refreshFence !== null && (!reloadRequested || detail === refreshFence);
  const run = detail.runs.find((item) => item.run_id === detail.task.current_run_id);
  const existingDraft = run?.state === 'draft';
  const newPlan = detail.task.current_run_id === null;
  const canSave = writable && detail.task.lifecycle_state === 'active' && (newPlan || (existingDraft && detail.steps.length > 0));
  const editDisabled = locked || !writable || refreshRequired || accessDenied;
  const taskPath = `/api/work-graph/v2/tasks/${encodeURIComponent(detail.task.task_head_id)}`;
  const kindLabel = (kind: string) => {
    const labels: Record<string, string> = {
    plan: t('规划', 'Plan', '規劃'), research: t('研究', 'Research', '研究'),
    implement: t('实施', 'Implement', '實作'), test: t('测试', 'Test', '測試'),
    review: t('审查', 'Review', '審查'), release: t('发布', 'Release', '發佈'),
    custom: t('自定义', 'Custom', '自訂'),
    };
    return labels[kind] ?? t('步骤', 'Step', '步驟');
  };

  useEffect(() => {
    const generation = ++lifecycle.current;
    const priorFocus = document.activeElement as HTMLElement | null;
    const dialog = dialogRef.current;
    dialog?.showModal();
    (firstInput.current ?? submitButton.current)?.focus();
    return () => {
      if (lifecycle.current === generation) ++lifecycle.current;
      dialog?.close();
      if (priorFocus?.isConnected) priorFocus.focus();
    };
  }, []);
  useEffect(() => {
    busyCallback.current = onBusyChange;
    onBusyChange?.(locked);
  }, [locked, onBusyChange]);
  useEffect(() => () => busyCallback.current?.(false), []);
  useEffect(() => { if (accessUnavailable) recoveryButton.current?.focus(); }, [accessUnavailable]);
  useEffect(() => {
    if (refreshFence && reloadRequested && detail !== refreshFence) {
      setRefreshFence(null);
      setReloadRequested(false);
      setError('');
    }
  }, [detail, refreshFence, reloadRequested]);

  const updateStep = (key: string, change: Partial<DraftStep>) => {
    if (editDisabled) return;
    setSteps((current) => current.map((step) => step.key === key ? { ...step, ...change } : step));
  };

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (submitting.current || accessUnavailable || accessDenied || accessLoading || !writable || (!pending.current && (refreshRequired || !canSave))) return;
    if (!pending.current) {
      if (existingDraft && run) {
        pending.current = {
          path: `/api/work-graph/v2/runs/${encodeURIComponent(run.run_id)}/activate`, runId: run.run_id,
          body: { mutation_id: mutationId(), expected_version: run.version },
        };
      } else {
        const planned: WorkExecutionPlanStepV2[] = steps.map((step, index) => ({
          key: step.key, kind: step.kind, title: step.title.trim(), objective_markdown: step.objective_markdown.trim(),
          authority_ceiling: step.authority_ceiling,
          required_capabilities: [...new Set(step.capabilities.split(/[,，]/).map((value) => value.trim()).filter(Boolean))],
          depends_on: index && !parallel ? [steps[index - 1].key] : [],
        }));
        if (planned.some((step) => !step.title || !step.objective_markdown)) {
          setError(t('请为每个步骤填写标题和目标。', 'Add a title and objective for every step.', '請為每個步驟填寫標題和目標。'));
          return;
        }
        if (automatic) {
          planned.push({ key: 'automatic-verification', kind: 'test',
            title: t('自动验证', 'Automatic verification', '自動驗證'),
            objective_markdown: t('按任务版本检查已提交的改动。', 'Check the committed changes against the task revision.', '按任務版本檢查已提交的改動。'),
            authority_ceiling: 'read_workspace', required_capabilities: [],
            depends_on: parallel ? steps.map((s) => s.key) : [steps[steps.length - 1].key] });
        }
        const body: WorkExecutionPlanCreateV2 = { mutation_id: mutationId(), expected_task_version: detail.task.version, steps: planned };
        if (planned.length > 32 || planned.some((step) => byteLength(step.title) > 240
          || byteLength(step.objective_markdown) > 64 * 1024 || step.required_capabilities.length > 128
          || step.required_capabilities.some((value) => byteLength(value) > 120))
          || byteLength(JSON.stringify(body)) > 63 * 1024) {
          setError(t('计划内容过长。请缩短标题、目标或能力列表。', 'The plan is too long. Shorten the titles, objectives or capabilities.', '計畫內容過長。請縮短標題、目標或能力清單。'));
          return;
        }
        pending.current = { path: `${taskPath}/execution-plan`, body };
      }
    }
    const request = pending.current;
    const retryingUnknown = uncertain;
    const generation = lifecycle.current;
    submitting.current = true;
    setSaving(true);
    setError('');
    try {
      const result = await apiPost<WorkRunMutationResultV2>(request.path, request.body, csrfToken, { headers: { 'X-AgentHub-Space': spaceId } });
      if (lifecycle.current !== generation) return;
      if (result?.schema !== 'work-graph.run.v2' || result.state !== 'active' || !result.run_id
        || !Number.isInteger(result.version) || result.version < 1 || (request.runId && result.run_id !== request.runId)) {
        throw new Error('Plan result was not confirmed');
      }
      pending.current = null;
      setUncertain(false);
      setAccessDenied(false);
      setRefreshFence(latestDetail.current);
      setReloadRequested(false);
      callbacks.current.onSaved();
    } catch (caught) {
      if (lifecycle.current !== generation) return;
      const denied = caught instanceof AgentHubApiError && [401, 403, 404].includes(caught.status);
      const definitive = caught instanceof AgentHubApiError && caught.status >= 400 && caught.status < 500 && caught.status !== 408;
      if (retryingUnknown && denied) {
        setAccessDenied(true);
        setUncertain(true);
        setError(t('暂时无法访问这项工作，原保存结果仍未确认。恢复访问后请先检查权限，再重试同一次保存。', 'Work access is unavailable and the original save is still unconfirmed. Restore access, recheck it, then retry the same save.', '暫時無法存取這項工作，原儲存結果仍未確認。恢復存取後請先檢查權限，再重試同一次儲存。'));
      } else if (definitive) {
        pending.current = null;
        setUncertain(false);
        if (caught.status === 409) {
          setRefreshFence(latestDetail.current);
          setReloadRequested(false);
          setError(t('工作已变化。请重新载入，检查最新状态后再保存。你的计划已保留。', 'The Work changed. Reload, check its latest state, then save again. Your plan is preserved.', '工作已變化。請重新載入，檢查最新狀態後再儲存。你的計畫已保留。'));
        } else if (denied) {
          setAccessDenied(true);
          setError(t('无法保存。请恢复登录或工作权限后重新检查。你的计划已保留。', 'Unable to save. Restore sign-in or Work access and recheck it. Your plan is preserved.', '無法儲存。請恢復登入或工作權限後重新檢查。你的計畫已保留。'));
        } else {
          setError(t('未能保存。请检查计划内容和工作状态后重试。', 'Not saved. Check the plan and Work state, then try again.', '未能儲存。請檢查計畫內容和工作狀態後重試。'));
        }
      } else {
        setUncertain(true);
        setError(t('保存结果尚未确认。重试会继续同一次保存。', 'The save result is unconfirmed. Retry will continue the same save.', '儲存結果尚未確認。重試會繼續同一次儲存。'));
      }
    } finally {
      if (lifecycle.current === generation) {
        submitting.current = false;
        setSaving(false);
      }
    }
  };

  const recheckAccess = async () => {
    if (checkingAccess.current || saving || !accessDenied) return;
    const generation = lifecycle.current;
    checkingAccess.current = true;
    setAccessLoading(true);
    try {
      const result = await apiGet<WorkTaskDetailV2>(taskPath, { headers: { 'X-AgentHub-Space': spaceId } });
      if (lifecycle.current !== generation) return;
      if (result.schema !== 'work-graph.task-detail.v2' || result.task.task_head_id !== detail.task.task_head_id) throw new Error('Work access was not confirmed');
      setAccessDenied(false);
      if (!uncertain) {
        setRefreshFence(latestDetail.current);
        setReloadRequested(false);
      }
      setError(uncertain
        ? t('已恢复工作访问。请重试同一次保存以确认原结果。', 'Work access is restored. Retry the same save to confirm the original result.', '已恢復工作存取。請重試同一次儲存以確認原結果。')
        : t('已恢复工作访问。请重新载入最新状态后再保存。', 'Work access is restored. Reload its latest state before saving.', '已恢復工作存取。請重新載入最新狀態後再儲存。'));
    } catch {
      if (lifecycle.current === generation) setError(t('仍无法确认访问权限。请恢复访问后再次检查。', 'Work access could not be confirmed. Restore access and check again.', '仍無法確認存取權限。請恢復存取後再次檢查。'));
    } finally {
      if (lifecycle.current === generation) {
        checkingAccess.current = false;
        setAccessLoading(false);
      }
    }
  };

  return <dialog ref={dialogRef} className="execution-plan-dialog" aria-labelledby={`${id}-heading`}
    onCancel={(event) => { event.preventDefault(); if (!locked && !submitting.current) onClose(); }}
    onKeyDown={(event) => {
      if (event.key !== 'Tab') return;
      const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled)'));
      const first = controls[0]; const last = controls.at(-1);
      if (!first) event.preventDefault();
      else if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }}>
    <form onSubmit={(event) => { void save(event); }} noValidate>
      {accessUnavailable ? <>
        <header><div><h2 id={`${id}-heading`}>{t('暂时无法访问工作', 'Work access is unavailable', '暫時無法存取工作')}</h2>
          <p>{locked ? t('原保存结果仍未确认。恢复访问后可以继续同一次保存。', 'The original save is still unconfirmed. Restore access to continue the same save.', '原儲存結果仍未確認。恢復存取後可以繼續同一次儲存。')
            : t('请恢复工作访问后继续查看计划。', 'Restore Work access to continue viewing the plan.', '請恢復工作存取後繼續檢視計畫。')}</p></div>
          <button type="button" className="execution-plan-close" disabled={locked} aria-label={t('关闭', 'Close', '關閉')} onClick={() => { if (!submitting.current && !locked) onClose(); }}><X aria-hidden="true" /></button>
        </header><div className="execution-plan-body"><button type="button" ref={recoveryButton} disabled={saving} onClick={() => callbacks.current.onReload()}>{t('重新检查工作访问', 'Recheck Work access', '重新檢查工作存取')}</button></div>
      </> : <>
      <header><div><span className="execution-plan-eyebrow"><ListOrdered aria-hidden="true" />{t('执行计划', 'Execution plan', '執行計畫')}</span>
        <h2 id={`${id}-heading`}>{existingDraft ? t('确认返工计划', 'Confirm the rework plan', '確認返工計畫') : t('安排执行步骤', 'Plan the steps', '安排執行步驟')}</h2>
        <p>{t('保存计划后，再启动并派发工作。保存不会让 Agent 开始执行。', 'After saving the plan, start and dispatch the Work separately. Saving does not begin Agent execution.', '儲存計畫後，再啟動並派發工作。儲存不會讓 Agent 開始執行。')}</p>
      </div><button type="button" className="execution-plan-close" disabled={locked} aria-label={t('关闭', 'Close', '關閉')} onClick={() => { if (!submitting.current && !locked) onClose(); }}><X aria-hidden="true" /></button></header>
      <div className="execution-plan-body">
        <p className="execution-plan-work">{detail.task.title}</p>
        {!newPlan && !existingDraft ? <p role="status">{t('这项工作已有执行计划。请关闭后查看当前执行状态。', 'This Work already has an execution plan. Close this dialog to view its current state.', '這項工作已有執行計畫。請關閉後查看目前執行狀態。')}</p> : null}
        {existingDraft ? <><p>{t('沿用已有步骤和依赖。确认后可重新启动执行。', 'Keep the existing steps and dependencies. After confirmation, you can restart execution.', '沿用已有步驟和相依關係。確認後可重新啟動執行。')}</p>
          <ol className="execution-plan-existing">{[...detail.steps].sort((a, b) => a.sequence_hint - b.sequence_hint).map((step) => <li key={step.step_id}>
            <strong>{step.title}</strong><span>{kindLabel(step.kind)}</span><p>{step.objective_markdown}</p>
            {detail.dependencies.filter((edge) => edge.dependent_step_id === step.step_id).map((edge) => <small key={edge.step_dependency_id}>{t('等待完成：', 'After: ', '等待完成：')}{detail.steps.find((item) => item.step_id === edge.prerequisite_step_id)?.title ?? t('前置步骤', 'Prerequisite step', '前置步驟')}</small>)}
          </li>)}</ol>{!detail.steps.length ? <p role="status">{t('这份计划没有可执行步骤，请重新载入检查。', 'This plan has no executable steps. Reload to check its state.', '這份計畫沒有可執行步驟，請重新載入檢查。')}</p> : null}</> : null}
        {newPlan ? <>{automatic ? <>
          <p className="execution-plan-help">{t('最后会自动追加只读验证。执行人需先提交改动，再由验证节点检查候选版本。', 'A read-only verification step runs last. Commit changes before the verifier checks the candidate.', '最後會自動附加唯讀驗證。執行人需先提交改動，再由驗證節點檢查候選版本。')}</p>
          {steps.length > 1 ? <label className="execution-plan-parallel">
            <input type="checkbox" checked={parallel} disabled={editDisabled} onChange={(event) => setParallel(event.target.checked)} />
            {t('这些步骤彼此独立，允许在独立目录并行执行。验证前需汇总提交。', 'Run independent steps in separate workspaces. Combine commits before verification.', '這些步驟彼此獨立，允許在獨立目錄並行執行。驗證前需彙總提交。')}
          </label> : null}
        </> : <p className="execution-plan-help">{t('步骤按顺序执行，每一步等待前一步完成。', 'Steps run in order. Each waits for the previous step.', '步驟依序執行，每一步等待前一步完成。')}</p>}
          {steps.map((step, index) => <fieldset key={step.key} disabled={editDisabled}>
            <legend>{t(`步骤 ${index + 1}`, `Step ${index + 1}`, `步驟 ${index + 1}`)}</legend>
            <div className="execution-plan-row"><label>{t('标题', 'Title', '標題')}<input ref={index === 0 ? firstInput : undefined} value={step.title} maxLength={240} onChange={(event) => updateStep(step.key, { title: event.target.value })} /></label>
              <label>{t('类型', 'Type', '類型')}<select value={step.kind} onChange={(event) => updateStep(step.key, { kind: event.target.value as DraftStep['kind'] })}>{(['plan', 'research', 'implement', 'test', 'review'] as const).filter((kind) => !automatic || kind !== 'test').map((kind) => <option key={kind} value={kind}>{kindLabel(kind)}</option>)}</select></label></div>
            <label>{t('目标', 'Objective', '目標')}<textarea rows={3} value={step.objective_markdown} maxLength={64 * 1024} onChange={(event) => updateStep(step.key, { objective_markdown: event.target.value })} /></label>
            <div className="execution-plan-row"><label>{t('工作区权限', 'Workspace access', '工作區權限')}<select value={step.authority_ceiling} onChange={(event) => updateStep(step.key, { authority_ceiling: event.target.value as DraftStep['authority_ceiling'] })}>
              <option value="read_workspace">{t('只读', 'Read only', '唯讀')}</option><option value="write_workspace">{t('允许修改工作区', 'Allow workspace changes', '允許修改工作區')}</option>
            </select></label><label>{t('所需能力（可选）', 'Required capabilities (optional)', '所需能力（選填）')}<input value={step.capabilities} maxLength={16 * 1024} placeholder={t('用逗号分隔', 'Separate with commas', '以逗號分隔')} onChange={(event) => updateStep(step.key, { capabilities: event.target.value })} /></label></div>
            {steps.length > 1 ? <button type="button" className="execution-plan-remove" onClick={() => { if (!editDisabled) setSteps((current) => current.filter((item) => item.key !== step.key)); }} aria-label={t(`移除步骤 ${index + 1}`, `Remove step ${index + 1}`, `移除步驟 ${index + 1}`)}>{t('移除步骤', 'Remove step', '移除步驟')}</button> : null}
          </fieldset>)}
          <button type="button" className="execution-plan-add" disabled={editDisabled || steps.length >= stepLimit} onClick={() => {
            if (editDisabled || steps.length >= stepLimit) return;
            const key = `step-${nextKey.current++}`;
            setSteps((current) => [...current, { key, kind: automatic ? 'implement' : 'test', title: '', objective_markdown: '', authority_ceiling: 'read_workspace', capabilities: '' }]);
          }}><Plus aria-hidden="true" />{t('添加步骤', 'Add step', '新增步驟')}</button></> : null}
        {!writable ? <p role="status">{t('当前无法修改执行计划。', 'Execution plans are read only right now.', '目前無法修改執行計畫。')}</p> : null}
        {error ? <p role="alert" className="execution-plan-error">{error}</p> : null}
        {refreshRequired ? <button type="button" disabled={locked || accessLoading} onClick={() => {
          setRefreshFence(latestDetail.current); setReloadRequested(true); callbacks.current.onReload();
        }}>{t('重新载入工作', 'Reload Work', '重新載入工作')}</button> : null}
        {accessDenied ? <button type="button" disabled={saving || accessLoading} onClick={() => { void recheckAccess(); }}>{accessLoading ? t('正在检查…', 'Checking…', '正在檢查…') : t('重新检查访问权限', 'Recheck access', '重新檢查存取權限')}</button> : null}
      </div>
      <footer><span>{t('执行结果仍需验收。', 'Delivery still requires review.', '執行結果仍需驗收。')}</span><button type="submit" ref={submitButton} className="execution-plan-save" disabled={saving || accessDenied || accessLoading || !writable || (!uncertain && (refreshRequired || !canSave))}>
        {saving ? t('正在保存…', 'Saving…', '正在儲存…') : uncertain ? t('重试保存', 'Retry save', '重試儲存') : existingDraft ? t('使用这份计划', 'Use this plan', '使用這份計畫') : t('保存计划', 'Save plan', '儲存計畫')}
      </button></footer>
      </>}
    </form>
  </dialog>;
}

export function ExecutionPlanDialog(props: ExecutionPlanDialogProps) {
  return <PlanDialog key={`${props.spaceId}:${props.detail.task.task_head_id}`} {...props} />;
}
