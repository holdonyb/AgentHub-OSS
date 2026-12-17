import { useEffect, useState } from 'react';
import { apiGet } from '../../api';
import { Eye } from 'lucide-react';
import type { WorkArtifactEvidenceV2, WorkEvidenceContentV2, WorkTaskDetailV2 } from '@agenthub/protocol';
import { pickLocale, type LocaleCode } from '../../i18n';
import { buildCriterionEvidence, shortHash, workLabel } from './workOsModel';

function transparencyStateLabel(state: string, locale: LocaleCode) {
  if (state === 'criterion_verified') return pickLocale(locale, '已满足条件', 'Criterion verified', '已符合條件');
  if (state === 'rejected') return pickLocale(locale, '已拒绝', 'Rejected', '已拒絕');
  if (state === 'hash_verified') return pickLocale(locale, '完整性已验证', 'Integrity verified', '完整性已驗證');
  return pickLocale(locale, '待核验', 'Needs verification', '待核驗');
}

function EvidenceText({ evidence, path, spaceId, locale }: {
  evidence: WorkArtifactEvidenceV2; path: string; spaceId: string; locale: LocaleCode;
}) {
  const [open, setOpen] = useState(false);
  const [content, setContent] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    apiGet<WorkEvidenceContentV2>(path + '/evidence/' + encodeURIComponent(evidence.artifact_evidence_id) + '/content', {
      headers: { 'X-AgentHub-Space': spaceId }, signal: controller.signal,
    }).then((value) => {
      if (controller.signal.aborted) return;
      if (value.artifact_evidence_id !== evidence.artifact_evidence_id || value.sha256 !== evidence.sha256) setFailed(true);
      else setContent(value.content_markdown);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [open, path, spaceId, evidence.artifact_evidence_id, evidence.sha256]);
  return <details onToggle={(event) => { setOpen(event.currentTarget.open); setContent(null); setFailed(false); }}>
    <summary>{pickLocale(locale, '查看原文', 'View source', '查看原文')}</summary>
    {open && (failed ? <small role="alert">{pickLocale(locale, '证据已变更或不可读取。', 'Evidence changed or is unavailable.', '證據已變更或無法讀取。')}</small>
      : <pre>{content ?? pickLocale(locale, '正在读取…', 'Loading…', '正在讀取…')}</pre>)}
  </details>;
}

export function TransparencyPanel({ detail: active, locale, spaceId, onOpenSession }: {
  detail: WorkTaskDetailV2; locale: LocaleCode; spaceId: string; onOpenSession?: (sessionId: string) => void;
}) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const [pastRun, setPastRun] = useState('');
  const [history, setHistory] = useState<WorkTaskDetailV2 | null>(null);
  const [failed, setFailed] = useState(false);
  const path = '/api/work-graph/v2/tasks/' + encodeURIComponent(active.task.task_head_id);
  useEffect(() => {
    if (!pastRun) return;
    const controller = new AbortController();
    apiGet<WorkTaskDetailV2>(path + '?run_id=' + encodeURIComponent(pastRun), {
      headers: { 'X-AgentHub-Space': spaceId }, signal: controller.signal,
    }).then((value) => {
      if (controller.signal.aborted) return;
      if (value.observed_run_id === pastRun && value.task.task_head_id === active.task.task_head_id) setHistory(value);
      else setFailed(true);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [path, pastRun, spaceId, active.task.task_head_id]);
  const detail = pastRun ? history : active;
  const picker = active.runs.length > 1 ? <label className="work-os-transparency__picker">
    {t('执行轮次', 'Run history', '執行輪次')}
    <select value={pastRun} onChange={(event) => { setHistory(null); setFailed(false); setPastRun(event.target.value); }}>
      <option value="">{t('当前轮次', 'Current run', '目前輪次')}</option>
      {active.runs.filter((run) => run.run_id !== active.task.current_run_id).map((run) =>
        <option key={run.run_id} value={run.run_id}>#{run.revision} · {workLabel(run.state, locale)}</option>)}
    </select>
  </label> : null;
  if (!detail) return <section className="work-os-transparency">{picker}<p role="status">{failed
    ? t('此轮次暂不可用。', 'This run is unavailable.', '此輪次暫時無法讀取。')
    : t('正在读取历史记录…', 'Loading run history…', '正在讀取歷史記錄…')}</p></section>;
  const failure: Record<string, string> = {
    provider_login: t('需重新登录', 'Sign-in required', '需重新登入'),
    provider_rate_limit: t('服务商限流', 'Provider rate limit', '服務商限流'),
    provider_busy: t('模型繁忙，请稍后重试', 'Model at capacity. Try again later.', '模型忙碌中，請稍後重試'),
    provider_quota: t('服务商额度不足', 'Provider quota exhausted', '服務商額度不足'),
    verification_failed: t('检查未通过', 'Checks failed', '檢查未通過'),
    workspace_changed: t('请检查工作区和提交状态', 'Check workspace and commit state', '請檢查工作區和提交狀態'),
    authorization_required: t('需重新授权', 'Authorization required', '需重新授權'),
    worker_incompatible: t('执行节点不兼容', 'Worker incompatible', '執行節點不相容'),
    cancelled: t('已取消', 'Cancelled', '已取消'),
    timeout: t('已超时', 'Timed out', '已逾時'),
    failed: t('执行失败', 'Execution failed', '執行失敗'),
  };
  const label = (value?: string | null) => workLabel(value, locale);
  const criteria = buildCriterionEvidence(detail);
  const stepById = new Map(detail.steps.map((step) => [step.step_id, step]));
  const executions = [...detail.executions].sort((left, right) => (
    right.attempt_number - left.attempt_number || left.step_id.localeCompare(right.step_id)
  ));
  const verified = criteria.filter((item) => item.state === 'verified').length;
  const rejected = criteria.filter((item) => item.state === 'rejected').length;
  const hashVerified = detail.evidence.filter((item) => item.verification_state === 'hash_verified').length;
  return (
    <section className="work-os-transparency" aria-labelledby="work-os-transparency-title">
      {picker}
      <header className="work-os-transparency__header">
        <div><span><Eye aria-hidden="true" />{pickLocale(locale, '全链路观察', 'End-to-end observability', '全鏈路觀察')}</span>
          <h2 id="work-os-transparency-title">{pickLocale(locale, '执行与验收记录', 'Execution and evidence transparency', '執行與驗收記錄')}</h2></div>
        <p>{pastRun ? t('历史记录 · 只读', 'Run history · Read only', '歷史記錄 · 唯讀')
          : t('当前任务版本', 'Current task revision', '目前任務版本') + ' · ' + detail.task.version} · {shortHash(detail.task.task_revision_digest ?? detail.task.criterion_digest)}</p>
      </header>
      <div className="work-os-transparency__metrics" aria-label={pickLocale(locale, '透明面板统计', 'Transparency metrics', '透明面板統計')}>
        <div><strong>{executions.length}</strong><span>{pickLocale(locale, '执行次数', 'Attempts', '執行次數')}</span></div>
        <div><strong>{detail.evidence.length}</strong><span>{pickLocale(locale, '证据', 'Evidence', '證據')}</span></div>
        <div className="is-success"><strong>{verified}</strong><span>{pickLocale(locale, '条件已满足', 'Criteria verified', '條件已符合')}</span></div>
        <div className={rejected ? 'is-danger' : ''}><strong>{rejected}</strong><span>{pickLocale(locale, '已拒绝', 'Rejected', '已拒絕')}</span></div>
        <div><strong>{hashVerified}</strong><span>{pickLocale(locale, '仅完整性验证', 'Integrity only', '僅完整性驗證')}</span></div>
      </div>
      <div className="work-os-transparency__columns">
        <section aria-labelledby="work-os-sessions-title">
          <h3 id="work-os-sessions-title">{pickLocale(locale, 'Session 与 Runtime', 'Sessions and Runtimes', '工作階段與 Runtime')} <span>{executions.length}</span></h3>
          {executions.length ? <ol className="work-os-transparency__timeline">
            {executions.map((execution) => <li key={execution.execution_link_id}>
              <div><strong>{stepById.get(execution.step_id)?.title ?? execution.step_id}</strong><span>{pickLocale(locale, `尝试 ${execution.attempt_number}`, `Attempt ${execution.attempt_number}`, `嘗試 ${execution.attempt_number}`)} · {label(execution.link_reason)}</span></div>
              {execution.session_id ? <button type="button" disabled={!onOpenSession}
                onClick={() => onOpenSession?.(execution.session_id!)}>Session · {execution.session_id}</button> : null}
              {execution.runtime_id ? <small>Runtime · {execution.runtime_id} · g{execution.runtime_generation}</small> : null}
              {execution.worker_id ? <small>{[execution.worker_id, execution.profile_id, label(execution.role), execution.provider, execution.selected_model].filter(Boolean).join(' · ')}</small> : null}
              {execution.failure_category ? <strong className="is-danger">{failure[execution.failure_category] ?? failure.failed}</strong> : null}
              {execution.lease_state ? <details>
                <summary>{[execution.job_status, execution.lease_state, execution.authority_ceiling].filter(Boolean).map(label).join(' · ')}</summary>
                <small>{t('租约', 'Lease', '租約')} · {execution.lease_epoch} · v{execution.lease_version} · {label(execution.terminal_reason)}</small>
                {execution.grants?.map((g, i) => <small key={i}>{g.action} · v{g.version}</small>)}
              </details> : null}
              {execution.verification ? <details open>
                <summary>{execution.verification.passed ? t('检查通过', 'Checks passed', '檢查通過') : failure.verification_failed}</summary>
                <small>{t('基准提交', 'Base commit', '基準提交')}</small><code>{execution.verification.base}</code>
                <small>{t('候选提交', 'Candidate commit', '候選提交')}</small><code>{execution.verification.candidate}</code>
                {execution.verification.results.map((r) => <small key={r.preset}>{label(r.preset)} · {r.timed_out ? failure.timeout : t('退出码', 'Exit', '結束碼') + ' ' + r.exit_code} · {r.duration_ms} ms</small>)}
              </details> : null}
              {execution.job_id ? <small>Job · {execution.job_id}</small> : null}
            </li>)}
          </ol> : <p className="work-os-transparency__empty">{pickLocale(locale, '还没有执行链接。', 'No execution links yet.', '還沒有執行連結。')}</p>}
        </section>
        <section aria-labelledby="work-os-evidence-title">
          <h3 id="work-os-evidence-title">{pickLocale(locale, '证据与核验', 'Evidence and verification', '證據與核驗')} <span>{detail.evidence.length}</span></h3>
          {detail.evidence.length ? <ul className="work-os-transparency__evidence">
            {detail.evidence.map((evidence) => <li key={evidence.artifact_evidence_id}>
              <div><strong>{evidence.title}</strong><span className={`work-os-transparency__badge is-${evidence.verification_state}`}>{transparencyStateLabel(evidence.verification_state, locale)}</span></div>
              <small>{label(evidence.content_kind)} · {evidence.byte_size.toLocaleString()} B · SHA-256 {shortHash(evidence.sha256)}</small>
              <small>{evidence.criterion_keys.length ? `${evidence.criterion_keys.length} ${pickLocale(locale, '项验收条件', 'criteria', '項驗收條件')}` : pickLocale(locale, '未绑定验收条件', 'No criteria bound', '未綁定驗收條件')}</small>
              <EvidenceText key={pastRun + evidence.sha256} path={path} spaceId={spaceId} evidence={evidence} locale={locale} />
            </li>)}
          </ul> : <p className="work-os-transparency__empty">{pickLocale(locale, '还没有证据。', 'No evidence yet.', '還沒有證據。')}</p>}
        </section>
      </div>
      {detail.checkpoints.length || detail.handoffs.length || detail.reviews.length ? <details className="work-os-activity">
        <summary>{t('检查点、交接与验收', 'Checkpoints, handoffs and review', '檢查點、交接與驗收')}</summary>
        {detail.checkpoints.map((point) => <p key={point.checkpoint_id}>{point.summary_markdown} · {shortHash(point.envelope_sha256)}</p>)}
        {detail.handoffs.map((handoff) => <p key={handoff.handoff_id}>{label(handoff.requested_role)} · {handoff.receipt_decision ? label(handoff.receipt_decision) : t('待接手', 'Awaiting handoff', '待接手')} · {shortHash(handoff.envelope_sha256)}</p>)}
        {detail.reviews.filter((review) => !review.run_id || review.run_id === (pastRun || active.task.current_run_id)).map((review) => <p key={review.review_decision_id}>{review.reviewer_actor_id ?? review.reviewer_actor_class} · {label(review.decision)} · {review.note_markdown}</p>)}
      </details> : null}
    </section>
  );
}
