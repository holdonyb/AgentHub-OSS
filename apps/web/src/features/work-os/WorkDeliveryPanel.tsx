import { useEffect, useId, useRef, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import type { WorkArtifactEvidenceV2, WorkEvidenceContentV2, WorkTaskDetailV2 } from '@agenthub/protocol';
import { FileCheck2 } from 'lucide-react';
import { apiGet, apiPost } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import { buildCriterionEvidence, shortHash } from './workOsModel';
import './work-delivery.css';

interface Props {
  detail: WorkTaskDetailV2;
  spaceId: string;
  locale: LocaleCode;
  csrfToken?: string;
  writable?: boolean;
  onChanged: () => void;
  onBusyChange?: (busy: boolean) => void;
}

type Action = 'criterion_verified' | 'rejected' | 'accept' | 'reject' | 'request_changes' | 'propose' | 'replace';
type Envelope = { path: string; body: Record<string, unknown>; action: Action };

function mutationId() {
  if (globalThis.crypto.randomUUID) return `web-delivery-${globalThis.crypto.randomUUID()}`;
  return `web-delivery-${Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), (v) => v.toString(16).padStart(2, '0')).join('')}`;
}

function latestVerification(evidence: WorkArtifactEvidenceV2, key: string) {
  return evidence.criterion_verifications.filter((item) => item.criterion_key === key)
    .reduce<(typeof evidence.criterion_verifications)[number] | undefined>((latest, item) => !latest || item.sequence > latest.sequence ? item : latest, undefined);
}

function DeliveryPanel({ detail, spaceId, locale, csrfToken, writable = false, onChanged, onBusyChange }: Props) {
  const t = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const id = useId();
  const lifecycle = useRef(0);
  const busyCallback = useRef(onBusyChange);
  const latestDetail = useRef(detail);
  latestDetail.current = detail;
  const previewHeading = useRef<HTMLHeadingElement>(null);
  const submitting = useRef(false);
  const pending = useRef<Envelope | null>(null);
  const [selected, setSelected] = useState<{ evidenceId: string; criterionKey: string } | null>(null);
  const [content, setContent] = useState<WorkEvidenceContentV2 | null>(null);
  const [contentError, setContentError] = useState(false);
  const [contentReload, setContentReload] = useState(0);
  const [verificationNotes, setVerificationNotes] = useState<Record<string, string>>({});
  const [reviewNote, setReviewNote] = useState('');
  const [saving, setSaving] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [accessDenied, setAccessDenied] = useState(false);
  const [accessLoading, setAccessLoading] = useState(false);
  const checkingAccess = useRef(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState<Action | null>(null);
  const [refreshFence, setRefreshFence] = useState<WorkTaskDetailV2 | null>(null);
  const refreshRequired = refreshFence === detail;
  const locked = saving || uncertain;
  const blocked = locked || refreshRequired || !writable;
  const run = detail.runs.find((item) => item.run_id === detail.task.current_run_id);
  const proposal = detail.current_proposal;
  const proposalCurrent = Boolean(proposal?.is_current && run?.state === 'active'
    && proposal.run_id === run.run_id && proposal.run_revision === run.revision
    && proposal.task_version === detail.task.version && detail.task.review_state === 'pending');
  const proposalReplaceable = Boolean(proposal?.is_current === false && run?.state === 'active'
    && proposal.run_id === run.run_id && detail.task.review_state === 'pending');
  const criteria = buildCriterionEvidence(detail).map((criterion) => {
    if (criterion.automatic) return criterion;
    const decisions = criterion.evidence.map((evidence) => latestVerification(evidence, criterion.key)?.decision);
    return { ...criterion, state: decisions.includes('rejected') ? 'rejected'
      : decisions.includes('criterion_verified') ? 'verified'
        : criterion.evidence.length ? 'unverified' : 'missing' };
  });
  const evidence = detail.evidence.find((item) => item.artifact_evidence_id === selected?.evidenceId);
  const criterion = criteria.find((item) => item.key === selected?.criterionKey);
  const verification = evidence && criterion ? latestVerification(evidence, criterion.key) : undefined;
  const noteKey = JSON.stringify([selected?.evidenceId, selected?.criterionKey]);
  const verificationNote = verificationNotes[noteKey] ?? '';
  const verificationOpen = writable && detail.current_proposal !== undefined && run?.state === 'active'
    && ((!proposal && detail.task.review_state !== 'pending') || proposalReplaceable);
  const contentReady = Boolean(content && evidence && content.artifact_evidence_id === evidence.artifact_evidence_id
    && content.artifact_id === evidence.artifact_id && content.sha256 === evidence.sha256
    && content.task_head_id === detail.task.task_head_id && content.run_id === run?.run_id);
  const canVerify = Boolean(verificationOpen && contentReady && criterion && !criterion.automatic
    && evidence?.criterion_keys.includes(criterion.key) && evidence.verification_state !== 'unverified'
    && (!verification || verification.artifact_verification_id));
  const allVerified = criteria.length > 0 && criteria.every((item) => item.state === 'verified');
  const canSubmit = Boolean(detail.completion_submission_available && !proposal && run?.state === 'active' && allVerified);

  useEffect(() => {
    const generation = ++lifecycle.current;
    return () => { if (lifecycle.current === generation) ++lifecycle.current; };
  }, []);

  useEffect(() => {
    busyCallback.current = onBusyChange;
    onBusyChange?.(locked);
  }, [locked, onBusyChange]);
  useEffect(() => () => busyCallback.current?.(false), []);

  useEffect(() => { if (selected) previewHeading.current?.focus(); }, [selected]);

  useEffect(() => {
    const controller = new AbortController();
    setContent(null);
    setContentError(false);
    if (!evidence) return;
    apiGet<WorkEvidenceContentV2>(`/api/work-graph/v2/tasks/${encodeURIComponent(detail.task.task_head_id)}/evidence/${encodeURIComponent(evidence.artifact_evidence_id)}/content`, {
      headers: { 'X-AgentHub-Space': spaceId }, signal: controller.signal,
    }).then((result) => {
      if (controller.signal.aborted) return;
      if (result.schema !== 'work-graph.evidence-content.v2' || result.task_head_id !== detail.task.task_head_id
        || result.run_id !== detail.task.current_run_id || result.artifact_evidence_id !== evidence.artifact_evidence_id
        || result.artifact_id !== evidence.artifact_id || result.sha256 !== evidence.sha256
        || result.byte_size !== evidence.byte_size || typeof result.content_markdown !== 'string') {
        setContentError(true);
        return;
      }
      setContent(result);
    }).catch(() => { if (!controller.signal.aborted) setContentError(true); });
    return () => controller.abort();
  }, [spaceId, detail.task.task_head_id, detail.task.current_run_id, evidence?.artifact_evidence_id, evidence?.artifact_id, evidence?.sha256, evidence?.byte_size, contentReload]);

  const execute = async (envelope?: Envelope) => {
    if (submitting.current || accessDenied || accessLoading || !writable || (!pending.current && refreshRequired)) return;
    const request = pending.current ?? envelope;
    if (!request) return;
    const retryingUnknown = uncertain;
    pending.current = request;
    submitting.current = true;
    setSaving(true);
    setError('');
    setSaved(null);
    const generation = lifecycle.current;
    const isCurrent = () => lifecycle.current === generation;
    try {
      await apiPost(request.path, request.body, csrfToken, { headers: { 'X-AgentHub-Space': spaceId } });
      if (!isCurrent()) return;
      pending.current = null;
      setUncertain(false);
      setAccessDenied(false);
      setSaved(request.action);
      setRefreshFence(latestDetail.current);
      onChanged();
    } catch (caught) {
      if (!isCurrent()) return;
      const denied = caught instanceof AgentHubApiError && [401, 403, 404].includes(caught.status);
      const definitive = caught instanceof AgentHubApiError && caught.status >= 400 && caught.status < 500 && caught.status !== 408;
      if (retryingUnknown && denied) {
        // Losing access cannot establish whether the original request committed.
        // Keep its exact envelope until authenticated replay resolves the receipt.
        setAccessDenied(true);
        setUncertain(true);
        setError(t('暂时无法访问这项工作，原操作结果仍未确认。恢复登录或权限后，请重新检查访问权限，再重试同一次操作。', 'Work access is unavailable and the original result is still unconfirmed. Restore sign-in or access, recheck access, then retry the same action.', '暫時無法存取這項工作，原操作結果仍未確認。恢復登入或權限後，請重新檢查存取權限，再重試同一次操作。'));
      } else if (definitive) {
        pending.current = null;
        setUncertain(false);
        if (caught.status === 409 || caught.status === 404) {
          setRefreshFence(latestDetail.current);
          setError(t('工作或证据已变化。请重新载入，检查最新内容后再决定。你的备注已保留。', 'The Work or evidence changed. Reload, inspect the latest content and decide again. Your notes are preserved.', '工作或證據已變化。請重新載入，檢查最新內容後再決定。你的備註已保留。'));
        } else if (caught.status === 401 || caught.status === 403) {
          setError(t('无法保存。请确认登录状态和工作权限。你的备注已保留。', 'Unable to save. Check your sign-in and Work permissions. Your notes are preserved.', '無法儲存。請確認登入狀態和工作權限。你的備註已保留。'));
        } else {
          setError(t('未能保存。请检查备注和工作状态后重试。', 'Not saved. Check your notes and the Work state, then try again.', '未能儲存。請檢查備註和工作狀態後重試。'));
        }
      } else {
        setUncertain(true);
        setError(t('保存结果尚未确认。重试将继续同一次操作。', 'The save result is unconfirmed. Retry will continue the same action.', '儲存結果尚未確認。重試將繼續同一次操作。'));
      }
    } finally {
      if (isCurrent()) {
        submitting.current = false;
        setSaving(false);
      }
    }
  };

  const recheckAccess = async () => {
    if (checkingAccess.current || saving || !accessDenied) return;
    checkingAccess.current = true;
    setAccessLoading(true);
    const generation = lifecycle.current;
    try {
      const result = await apiGet<WorkTaskDetailV2>(`/api/work-graph/v2/tasks/${encodeURIComponent(detail.task.task_head_id)}`, {
        headers: { 'X-AgentHub-Space': spaceId },
      });
      if (lifecycle.current !== generation) return;
      if (result.schema !== 'work-graph.task-detail.v2' || result.task.task_head_id !== detail.task.task_head_id) throw new Error('Work access was not confirmed');
      setAccessDenied(false);
      setError(t('已恢复工作访问。原操作结果仍未确认，请重试同一次操作。', 'Work access is restored. The original result is still unconfirmed; retry the same action.', '已恢復工作存取。原操作結果仍未確認，請重試同一次操作。'));
    } catch {
      if (lifecycle.current !== generation) return;
      setError(t('仍无法确认工作访问权限。原操作已保留，请恢复访问后再次检查。', 'Work access could not be confirmed. The original action is preserved; restore access and check again.', '仍無法確認工作存取權限。原操作已保留，請恢復存取後再次檢查。'));
    } finally {
      if (lifecycle.current === generation) {
        checkingAccess.current = false;
        setAccessLoading(false);
      }
    }
  };

  const verify = (decision: 'criterion_verified' | 'rejected') => {
    if (blocked || !canVerify || !evidence || !criterion) return;
    const reason = verificationNote.trim() || 'manual_review';
    if (new TextEncoder().encode(reason).length > 120 || (decision === 'rejected' && !verificationNote.trim())) {
      setError(t('拒绝证据时请填写简短原因；如果备注过长，请缩短后重试。', 'Add a brief reason when rejecting evidence. Shorten long notes and try again.', '拒絕證據時請填寫簡短原因；如果備註過長，請縮短後重試。'));
      return;
    }
    void execute({ action: decision, path: `/api/work-graph/v2/evidence/${encodeURIComponent(evidence.artifact_evidence_id)}/verify`, body: {
      mutation_id: mutationId(), criterion_key: criterion.key,
      predecessor_artifact_verification_id: verification?.artifact_verification_id ?? null,
      sequence: (verification?.sequence ?? 0) + 1, decision, reason_classification: reason,
    } });
  };

  const decide = (decision: 'accept' | 'reject' | 'request_changes') => {
    if (blocked || !proposalCurrent || !proposal || (decision === 'accept' && !allVerified)) return;
    const note = reviewNote.trim();
    if ((decision !== 'accept' && !note) || new TextEncoder().encode(note).length > 20 * 1024) {
      setError(t('请填写需要修改或拒绝交付的原因，备注最多 20 KB。', 'Explain the changes needed or the reason for rejection. Notes allow up to 20 KB.', '請填寫需要修改或拒絕交付的原因，備註最多 20 KB。'));
      return;
    }
    void execute({ action: decision,
      path: `/api/work-graph/v2/reviews/${encodeURIComponent(proposal.proposal_id)}/${decision === 'request_changes' ? 'request-changes' : 'decision'}`,
      body: { mutation_id: mutationId(), expected_task_version: proposal.task_version,
        expected_run_revision: proposal.run_revision,
        ...(decision === 'request_changes' ? { reason: note } : { decision, note_markdown: note }),
      },
    });
  };

  const submitDelivery = (replace = false) => {
    if (blocked || !run || (replace ? !proposalReplaceable || !allVerified || !proposal : !canSubmit)) return;
    if (new TextEncoder().encode(reviewNote.trim()).length > 20 * 1024) {
      setError(t('交付说明最多 20 KB，请缩短后重试。', 'Delivery notes allow up to 20 KB. Shorten the note and try again.', '交付說明最多 20 KB，請縮短後重試。'));
      return;
    }
    void execute({ action: replace ? 'replace' : 'propose', path: replace
      ? `/api/work-graph/v2/reviews/${encodeURIComponent(proposal!.proposal_id)}/replace`
      : '/api/work-graph/v2/completion-proposals', body: {
      mutation_id: mutationId(), run_id: run.run_id, expected_task_version: detail.task.version,
      expected_run_revision: run.revision,
      artifact_evidence_ids: detail.evidence.map((item) => item.artifact_evidence_id).sort(),
      note_markdown: reviewNote.trim(),
    } });
  };

  const stateLabel = (state: string) => state === 'verified' ? t('已验证', 'Verified', '已驗證')
    : state === 'rejected' ? t('已拒绝', 'Rejected', '已拒絕')
      : state === 'missing' ? t('缺少证据', 'Missing evidence', '缺少證據') : t('待人工核验', 'Needs human verification', '待人工核驗');

  return <div className="work-delivery">
    <header className="work-delivery__heading"><FileCheck2 aria-hidden="true" /><div>
      <h2>{t('验收证据包', 'Evidence Pack', '驗收證據包')}</h2>
      <p>{criteria.filter((item) => item.state === 'verified').length}/{criteria.length} {t('项标准已验证', 'criteria verified', '項標準已驗證')}</p>
    </div></header>
    {!writable ? <p className="work-delivery__hint">{t('当前为只读模式，可以查看证据和验收记录。', 'Read-only access. You can inspect evidence and review history.', '目前為唯讀模式，可以檢視證據和驗收紀錄。')}</p> : null}
    <p className="work-delivery__hint">{t('内容完整性校验通过后，仍需逐项判断证据是否满足验收条件。', 'Content integrity checks still require a human judgment against each acceptance criterion.', '內容完整性校驗通過後，仍需逐項判斷證據是否滿足驗收條件。')}</p>
    {error ? <p role="alert" className="work-delivery__error">{error}</p> : null}
    {saved ? <p role="status" className="work-delivery__status">{saved === 'request_changes'
      ? t('修改要求已保存，已建立下一轮执行。', 'Changes requested. A successor Run has been created.', '修改要求已儲存，已建立下一輪執行。')
      : saved === 'accept' ? t('交付已验收。', 'Delivery accepted.', '交付已驗收。')
        : saved === 'reject' ? t('交付已拒绝。', 'Delivery rejected.', '交付已拒絕。')
          : saved === 'propose' ? t('交付已提交，请进行最终验收。', 'Delivery submitted. Review it for final acceptance.', '交付已提交，請進行最終驗收。')
          : saved === 'replace' ? t('交付提案已更新，请重新进行最终验收。', 'Delivery proposal replaced. Review the updated proposal for final acceptance.', '交付提案已更新，請重新進行最終驗收。')
          : t('核验结果已保存。', 'Verification saved.', '核驗結果已儲存。')}</p> : null}
    {saving ? <p role="status">{t('正在保存…', 'Saving…', '正在儲存…')}</p> : null}
    {uncertain ? <button type="button" disabled={saving || accessDenied || accessLoading || !writable} onClick={() => { void execute(); }}>{t('重试同一次操作', 'Retry same action', '重試同一次操作')}</button> : null}
    {accessDenied ? <button type="button" disabled={saving || accessLoading} onClick={() => { void recheckAccess(); }}>{accessLoading
      ? t('正在检查访问权限…', 'Checking access…', '正在檢查存取權限…')
      : t('重新检查访问权限', 'Recheck access', '重新檢查存取權限')}</button> : null}
    {refreshRequired ? <button type="button" disabled={locked} onClick={onChanged}>{t('重新载入工作', 'Reload Work', '重新載入工作')}</button> : null}
    <section className="work-delivery__criteria" aria-label={t('验收条件', 'Acceptance criteria', '驗收條件')}>
      {criteria.map((item) => <article key={item.key}>
        <header><h3>{item.label}</h3><span className={`work-delivery__state is-${item.state}`}>{stateLabel(item.state)}</span></header>
        {item.evidence.length ? <ul>{item.evidence.map((artifact) => <li key={artifact.artifact_evidence_id}>
          <button type="button" disabled={locked} aria-pressed={selected?.evidenceId === artifact.artifact_evidence_id && selected.criterionKey === item.key}
            onClick={() => setSelected({ evidenceId: artifact.artifact_evidence_id, criterionKey: item.key })}>
            <span>{artifact.title}</span><small>{t('查看证据', 'Read evidence', '檢視證據')}</small>
          </button>
        </li>)}</ul> : <p>{t('还没有绑定到这项标准的证据。', 'No evidence is bound to this criterion yet.', '還沒有綁定到這項標準的證據。')}</p>}
      </article>)}
    </section>
    {evidence && criterion ? <section className="work-delivery__preview" aria-labelledby={`${id}-evidence`}>
      <h3 id={`${id}-evidence`} ref={previewHeading} tabIndex={-1}>{evidence.title}</h3>
      <p className="work-delivery__hint">{criterion.label}</p>
      <p className="work-delivery__metadata">{evidence.mime_type} · {evidence.byte_size.toLocaleString()} B · SHA-256 {shortHash(evidence.sha256)}</p>
      {contentError ? <div role="alert" className="work-delivery__error">
        <p>{t('无法读取当前证据。内容可能已变化或暂不可用，请重新载入后检查。', 'Current evidence could not be read. It may have changed or be unavailable. Reload and inspect it again.', '無法讀取目前證據。內容可能已變化或暫不可用，請重新載入後檢查。')}</p>
        <button type="button" onClick={() => setContentReload((value) => value + 1)}>{t('重试读取', 'Retry reading', '重試讀取')}</button>
      </div> : contentReady ? <pre className="work-delivery__content" tabIndex={0} aria-label={t('证据正文', 'Evidence content', '證據正文')}>{content!.content_markdown}</pre>
        : <p role="status">{t('正在读取证据…', 'Loading evidence…', '正在讀取證據…')}</p>}
      {verification?.reason_classification ? <p className="work-delivery__hint">{t('上次核验备注：', 'Previous verification note: ', '上次核驗備註：')}{verification.reason_classification === 'manual_review' ? t('人工核验', 'Human verification', '人工核驗') : verification.reason_classification}</p> : null}
      {writable && !verificationOpen ? <p className="work-delivery__hint">{proposalCurrent
        ? t('此轮核验记录已锁定。如需修改交付，请在下方请求修改。', 'Verification for this delivery is locked. Use Request changes below if the delivery needs revision.', '此輪核驗紀錄已鎖定。如需修改交付，請在下方請求修改。')
        : t('此轮核验记录为只读。', 'Verification for this Run is read-only.', '此輪核驗紀錄為唯讀。')}</p> : null}
      {criterion?.automatic ? <p className="work-delivery__hint">{t('此条件由自动检查判定，重新运行可更新结果。', 'This criterion is decided by the automatic check. Rerun to update the result.', '此條件由自動檢查判定，重新執行可更新結果。')} · {criterion.automatic}</p> : verificationOpen ? <div className="work-delivery__verification">
        <label htmlFor={`${id}-verification-note`}>{t('核验备注', 'Verification note', '核驗備註')}</label>
        <input id={`${id}-verification-note`} value={verificationNote} disabled={locked} maxLength={120}
          onChange={(event) => setVerificationNotes((notes) => ({ ...notes, [noteKey]: event.target.value }))} />
        <p className="work-delivery__hint">{t('核验仅针对上方条件。拒绝时请说明原因。', 'Verification applies to the criterion above. Explain the reason when rejecting.', '核驗僅針對上方條件。拒絕時請說明原因。')}</p>
        <div className="work-delivery__actions">
          <button type="button" disabled={blocked || !canVerify} onClick={() => verify('criterion_verified')}>{t('确认满足条件', 'Verify criterion', '確認滿足條件')}</button>
          <button type="button" disabled={blocked || !canVerify} onClick={() => verify('rejected')}>{t('拒绝此证据', 'Reject evidence', '拒絕此證據')}</button>
        </div>
      </div> : null}
    </section> : null}
    <section className="work-delivery__review" aria-labelledby={`${id}-review`}>
      <h3 id={`${id}-review`}>{t('交付验收', 'Delivery review', '交付驗收')}</h3>
      {proposal ? <>
        <h4>{t('当前交付提案', 'Current delivery proposal', '目前交付提案')}</h4>
        <p className="work-delivery__proposal-note">{proposal.note_markdown || t('未附交付说明。', 'No delivery note provided.', '未附交付說明。')}</p>
        <p className="work-delivery__metadata">{t(`工作版本 ${proposal.task_version} · 执行轮次 ${proposal.run_revision} · ${proposal.artifact_evidence_ids.length} 份证据`, `Work version ${proposal.task_version} · Run revision ${proposal.run_revision} · ${proposal.artifact_evidence_ids.length} evidence items`, `工作版本 ${proposal.task_version} · 執行輪次 ${proposal.run_revision} · ${proposal.artifact_evidence_ids.length} 份證據`)}</p>
        {!proposalCurrent ? <p className="work-delivery__hint">{t('交付内容已变化，暂时无法验收。可以重新载入查看当前状态。', 'The delivery has changed and cannot be reviewed right now. Reload to inspect its current state.', '交付內容已變化，暫時無法驗收。可以重新載入檢視目前狀態。')}</p> : null}
        {!proposalCurrent && !refreshRequired ? <button type="button" disabled={locked} onClick={onChanged}>{t('重新载入工作', 'Reload Work', '重新載入工作')}</button> : null}
        {writable ? <>
          <label htmlFor={`${id}-review-note`}>{t('验收备注', 'Review notes', '驗收備註')}</label>
          <textarea id={`${id}-review-note`} rows={4} value={reviewNote} disabled={locked} maxLength={20 * 1024} onChange={(event) => setReviewNote(event.target.value)} />
          {proposalReplaceable ? <>
            <p className="work-delivery__hint">{t('请检查当前证据并重新核验有变化的验收条件，再用当前版本替换失效提案。替换后仍需最终验收。', 'Inspect the current evidence and verify changed criteria, then replace the stale proposal with the current version. Final acceptance is still required.', '請檢查目前證據並重新核驗有變化的驗收條件，再用目前版本替換失效提案。替換後仍需最終驗收。')}</p>
            <button type="button" disabled={blocked || !allVerified} onClick={() => submitDelivery(true)}>{t('替换失效提案', 'Replace stale proposal', '替換失效提案')}</button>
          </> : null}
          <p className="work-delivery__hint">{t('请求修改会保留本轮记录并建立下一轮执行，请说明需要改什么。拒绝会结束本轮验收。', 'Request changes preserves this delivery and creates a successor Run. Describe what needs to change. Reject ends this review.', '請求修改會保留本輪紀錄並建立下一輪執行，請說明需要改什麼。拒絕會結束本輪驗收。')}</p>
          <div className="work-delivery__actions">
            <button type="button" className="work-delivery__accept" disabled={blocked || !proposalCurrent || !allVerified} onClick={() => decide('accept')}>{t('验收交付', 'Accept delivery', '驗收交付')}</button>
            <button type="button" disabled={blocked || !proposalCurrent} onClick={() => decide('request_changes')}>{t('请求修改', 'Request changes', '請求修改')}</button>
            <button type="button" disabled={blocked || !proposalCurrent} onClick={() => decide('reject')}>{t('拒绝交付', 'Reject delivery', '拒絕交付')}</button>
          </div>
        </> : null}
      </> : <>
        <p className="work-delivery__hint">{detail.completion_submission_available
          ? t('步骤已完成。逐项核验证据后，提交交付以进行最终验收。', 'Steps are complete. Verify each criterion, then submit the delivery for final acceptance.', '步驟已完成。逐項核驗證據後，提交交付以進行最終驗收。')
          : t('当前没有待验收的交付提案。', 'There is no current delivery proposal awaiting review.', '目前沒有待驗收的交付提案。')}</p>
        {writable && detail.completion_submission_available ? <>
          <label htmlFor={`${id}-delivery-note`}>{t('交付说明', 'Delivery note', '交付說明')}</label>
          <textarea id={`${id}-delivery-note`} rows={3} maxLength={20 * 1024} value={reviewNote} disabled={locked} onChange={(event) => setReviewNote(event.target.value)} />
          <button type="button" disabled={blocked || !canSubmit} onClick={() => submitDelivery()}>{t('提交交付', 'Submit delivery', '提交交付')}</button>
        </> : null}
      </>}
      {detail.reviews.some((review) => review.decision !== 'propose_completion') ? <details className="work-delivery__history">
        <summary>{t('验收记录', 'Review history', '驗收紀錄')}</summary>
        <ol>{detail.reviews.filter((review) => review.decision !== 'propose_completion').map((review) => <li key={review.review_decision_id}>
          <strong>{review.decision === 'accept' ? t('已验收', 'Accepted', '已驗收') : review.decision === 'reject' ? t('已拒绝', 'Rejected', '已拒絕') : t('已请求修改', 'Changes requested', '已請求修改')}</strong>
          <p>{review.note_markdown}</p>
        </li>)}</ol>
      </details> : null}
    </section>
  </div>;
}

export function WorkDeliveryPanel(props: Props) {
  return <DeliveryPanel key={`${props.spaceId}:${props.detail.task.task_head_id}`} {...props} />;
}
