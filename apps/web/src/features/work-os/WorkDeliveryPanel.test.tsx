import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import type { WorkEvidenceContentV2, WorkTaskDetailV2 } from '@agenthub/protocol';
import { apiGet, apiPost } from '../../api';
import { WorkDeliveryPanel } from './WorkDeliveryPanel';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
const get = vi.mocked(apiGet);
const post = vi.mocked(apiPost);

function fixture(verified = true): WorkTaskDetailV2 {
  return {
    schema: 'work-graph.task-detail.v2',
    task: { task_head_id: 'w1', task_id: 't1', project_id: 'p1', version: 7, projection_revision: 2,
      lifecycle_state: 'active', execution_state: 'succeeded', review_state: verified ? 'pending' : 'not_requested', attention_state: 'review_required',
      current_run_id: 'run1', title: 'Fix notifications', brief_markdown: 'Remove duplicates',
      acceptance_criteria: [{ key: 'criterion-1', text: 'One notification per event' }], criterion_digest: 'c'.repeat(64),
      latest_review_decision_id: 'proposal1' },
    runs: [{ run_id: 'run1', revision: 3, version: 8, topology_revision: 2, state: 'active', predecessor_run_id: null, criterion_snapshot_digest: 'c'.repeat(64) }],
    steps: [], dependencies: [], executions: [], checkpoints: [], handoffs: [], reviews: [],
    evidence: [{ artifact_evidence_id: 'e1', artifact_id: 'a1', title: 'Regression report', content_kind: 'report', mime_type: 'text/markdown',
      byte_size: 44, sha256: 'a'.repeat(64), criterion_keys: ['criterion-1'], verification_state: verified ? 'criterion_verified' : 'hash_verified',
      criterion_verifications: verified ? [{ artifact_verification_id: 'v1', criterion_key: 'criterion-1', decision: 'criterion_verified', sequence: 2, reason_classification: 'Checked regression output' }] : [] }],
    current_proposal: verified ? { proposal_id: 'proposal1', run_id: 'run1', task_version: 7, run_revision: 3, artifact_set_digest: 'd'.repeat(64),
      artifact_evidence_ids: ['e1'], note_markdown: 'Regression fixed and ready for review.', is_current: true } : null,
  };
}

const content: WorkEvidenceContentV2 = { schema: 'work-graph.evidence-content.v2', task_head_id: 'w1', run_id: 'run1',
  artifact_evidence_id: 'e1', artifact_id: 'a1', content_kind: 'report', mime_type: 'text/markdown', byte_size: 44,
  sha256: 'a'.repeat(64), content_markdown: '# Regression report\nOne notification per event.' };

function setup(detail = fixture(), writable = true) {
  const onChanged = vi.fn();
  const props = { detail, writable, spaceId: 's1', locale: 'en-US' as const, csrfToken: 'csrf', onChanged };
  return { ...render(<WorkDeliveryPanel {...props} />), props, onChanged };
}

async function inspect() {
  fireEvent.click(screen.getByRole('button', { name: 'Regression report Read evidence' }));
  return screen.findByLabelText('Evidence content');
}

describe('WorkDeliveryPanel', () => {
  beforeEach(() => {
    get.mockReset().mockResolvedValue(content);
    post.mockReset().mockResolvedValue({ review_decision_id: 'decision1' });
  });

  it('loads current evidence with Space scope and renders source content without executing HTML', async () => {
    get.mockResolvedValue({ ...content, content_markdown: '<script>alert(1)</script>\nActual test output' });
    const { container } = setup(fixture(false));
    expect(get).not.toHaveBeenCalled();
    const source = await inspect();
    expect(source).toHaveTextContent('<script>alert(1)</script>');
    expect(container.querySelector('script')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Regression report' })).toHaveFocus();
    expect(get).toHaveBeenCalledWith('/api/work-graph/v2/tasks/w1/evidence/e1/content', expect.objectContaining({ headers: { 'X-AgentHub-Space': 's1' }, signal: expect.any(AbortSignal) }));
    expect(screen.getByText('0/1 criteria verified')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Accept delivery' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Verify criterion' })).toBeEnabled();
  });

  it('does not enable verification before reading the bound content', async () => {
    get.mockImplementation(() => new Promise(() => {}));
    setup(fixture(false));
    fireEvent.click(screen.getByRole('button', { name: 'Regression report Read evidence' }));
    expect(screen.getByRole('button', { name: 'Verify criterion' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Verify criterion' }));
    expect(post).not.toHaveBeenCalled();
  });

  it('rejects a content response for the wrong hash, task, or evidence binding', async () => {
    get.mockResolvedValue({ ...content, task_head_id: 'other-work', sha256: 'b'.repeat(64) });
    setup(fixture(false));
    fireEvent.click(screen.getByRole('button', { name: 'Regression report Read evidence' }));
    await screen.findByRole('alert');
    expect(screen.queryByLabelText('Evidence content')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Verify criterion' })).toBeDisabled();
  });

  it('writes criterion-specific verification with the latest predecessor and retains notes', async () => {
    const detail = fixture();
    detail.current_proposal = null;
    detail.task.review_state = 'not_requested';
    detail.evidence[0].criterion_verifications.unshift({ artifact_verification_id: 'v0', criterion_key: 'criterion-1', decision: 'rejected', sequence: 1 });
    const { onChanged, rerender, props } = setup(detail);
    await inspect();
    fireEvent.change(screen.getByLabelText('Verification note'), { target: { value: 'Checked the exact test result' } });
    fireEvent.click(screen.getByRole('button', { name: 'Verify criterion' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/work-graph/v2/evidence/e1/verify', {
      mutation_id: expect.any(String), criterion_key: 'criterion-1', predecessor_artifact_verification_id: 'v1',
      sequence: 3, decision: 'criterion_verified', reason_classification: 'Checked the exact test result',
    }, 'csrf', { headers: { 'X-AgentHub-Space': 's1' } });
    expect(screen.getByRole('button', { name: 'Verify criterion' })).toBeDisabled();
    rerender(<WorkDeliveryPanel {...props} detail={structuredClone(detail)} />);
    expect(screen.getByLabelText('Verification note')).toHaveValue('Checked the exact test result');
    expect(screen.getByRole('button', { name: 'Verify criterion' })).toBeEnabled();
  });

  it('supports first verification and rejects evidence only with a reason', async () => {
    setup(fixture(false));
    await inspect();
    fireEvent.click(screen.getByRole('button', { name: 'Reject evidence' }));
    expect(post).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('Verification note'), { target: { value: 'Duplicate events still appear' } });
    fireEvent.click(screen.getByRole('button', { name: 'Reject evidence' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][1]).toMatchObject({ predecessor_artifact_verification_id: null, sequence: 1, decision: 'rejected', reason_classification: 'Duplicate events still appear' });
  });

  it('fails closed when an older response omits a verification predecessor ID', async () => {
    const detail = fixture();
    detail.current_proposal = null;
    detail.task.review_state = 'not_requested';
    delete detail.evidence[0].criterion_verifications[0].artifact_verification_id;
    setup(detail);
    await inspect();
    expect(screen.getByRole('button', { name: 'Verify criterion' })).toBeDisabled();
  });

  it('locks verification after proposal creation to preserve the proposed evidence digest', async () => {
    setup();
    await inspect();
    expect(screen.queryByRole('button', { name: 'Verify criterion' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Reject evidence' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Accept delivery' })).toBeEnabled();
  });

  it('uses only the latest verdict for each criterion, including shared evidence', () => {
    const detail = fixture();
    detail.task.acceptance_criteria.push({ key: 'criterion-2', text: 'No dropped notifications' });
    detail.evidence[0].criterion_keys.push('criterion-2');
    detail.evidence[0].verification_state = 'rejected';
    detail.evidence[0].criterion_verifications.push({ artifact_verification_id: 'v2', criterion_key: 'criterion-2', decision: 'rejected', sequence: 1 });
    setup(detail);
    expect(screen.getByText('1/2 criteria verified')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Accept delivery' })).toBeDisabled();
  });

  it('accepts the current proposal with exact task and Run revisions', async () => {
    const { onChanged } = setup();
    fireEvent.change(screen.getByLabelText('Review notes'), { target: { value: 'Validated the reproduction and fix.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Accept delivery' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/work-graph/v2/reviews/proposal1/decision', {
      mutation_id: expect.any(String), expected_task_version: 7, expected_run_revision: 3,
      decision: 'accept', note_markdown: 'Validated the reproduction and fix.',
    }, 'csrf', { headers: { 'X-AgentHub-Space': 's1' } });
    expect(screen.getByText('Delivery accepted.')).toBeInTheDocument();
    expect(screen.getByLabelText('Review notes')).toHaveValue('Validated the reproduction and fix.');
  });

  it('submits verified delivery with exact snapshot and replays a lost response', async () => {
    const detail = fixture();
    detail.current_proposal = null;
    detail.completion_submission_available = true;
    detail.task.review_state = 'not_requested';
    post.mockRejectedValueOnce(new TypeError('response lost')).mockResolvedValueOnce({ proposal_id: 'proposal1' });
    const { onChanged } = setup(detail);
    fireEvent.change(screen.getByLabelText('Delivery note'), { target: { value: 'Checked the returned report.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Submit delivery' }));
    await screen.findByRole('alert');
    expect(post.mock.calls[0]).toEqual(['/api/work-graph/v2/completion-proposals', {
      mutation_id: expect.any(String), run_id: 'run1', expected_task_version: 7,
      expected_run_revision: 3, artifact_evidence_ids: ['e1'], note_markdown: 'Checked the returned report.',
    }, 'csrf', { headers: { 'X-AgentHub-Space': 's1' } }]);
    const original = post.mock.calls[0];
    fireEvent.click(screen.getByRole('button', { name: /Retry/ }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[1]).toEqual(original);
    expect(screen.getByText('Delivery submitted. Review it for final acceptance.')).toBeInTheDocument();
  });

  it('requires server eligibility and verified criteria before submitting delivery', () => {
    const detail = fixture(false);
    detail.completion_submission_available = true;
    const { rerender, props } = setup(detail);
    expect(screen.getByRole('button', { name: 'Submit delivery' })).toBeDisabled();
    delete detail.completion_submission_available;
    rerender(<WorkDeliveryPanel {...props} detail={structuredClone(detail)} />);
    expect(screen.queryByRole('button', { name: 'Submit delivery' })).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });

  it('requires a request-changes reason and sends it to the successor Run endpoint', async () => {
    post.mockResolvedValue({ review_decision_id: 'd1', review_state: 'changes_requested', successor_run_id: 'run2' });
    const { onChanged } = setup();
    fireEvent.click(screen.getByRole('button', { name: 'Request changes' }));
    expect(post).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('Review notes'), { target: { value: 'Add coverage for reconnects.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Request changes' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0]).toEqual(['/api/work-graph/v2/reviews/proposal1/request-changes', {
      mutation_id: expect.any(String), expected_task_version: 7, expected_run_revision: 3, reason: 'Add coverage for reconnects.',
    }, 'csrf', { headers: { 'X-AgentHub-Space': 's1' } }]);
    expect(screen.getByText('Changes requested. A successor Run has been created.')).toBeInTheDocument();
  });

  it('freezes an uncertain request and replays the identical envelope before other decisions', async () => {
    post.mockRejectedValueOnce(new Error('connection lost')).mockResolvedValueOnce({ review_decision_id: 'd1' });
    const { onChanged } = setup();
    fireEvent.change(screen.getByLabelText('Review notes'), { target: { value: 'Handle retries before delivery.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Request changes' }));
    await screen.findByRole('button', { name: 'Retry same action' });
    expect(screen.getByLabelText('Review notes')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Accept delivery' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });

  it('retains the exact uncertain verification and pauses retry if write access is withdrawn', async () => {
    post.mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce({ artifact_verification_id: 'v-new' });
    const { onChanged, props, rerender } = setup(fixture(false));
    await inspect();
    fireEvent.change(screen.getByLabelText('Verification note'), { target: { value: 'Validated replay count' } });
    fireEvent.click(screen.getByRole('button', { name: 'Verify criterion' }));
    await screen.findByRole('button', { name: 'Retry same action' });
    expect(screen.getByLabelText('Verification note')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Regression report Read evidence' })).toBeDisabled();
    rerender(<WorkDeliveryPanel {...props} writable={false} />);
    expect(screen.getByRole('button', { name: 'Retry same action' })).toBeDisabled();
    rerender(<WorkDeliveryPanel {...props} />);
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
    expect(screen.getByLabelText('Verification note')).toHaveValue('Validated replay count');
  });

  it.each([401, 403, 404])('preserves an unknown request after retry returns %s, until access recheck and exact replay', async (status) => {
    post.mockRejectedValueOnce(new Error('response lost'))
      .mockRejectedValueOnce(new AgentHubApiError({ message: 'Access denied', status, code: 'ACCESS_DENIED' }))
      .mockResolvedValueOnce({ review_decision_id: 'd1' });
    get.mockRejectedValueOnce(new AgentHubApiError({ message: 'Access denied', status, code: 'ACCESS_DENIED' }))
      .mockResolvedValueOnce(fixture());
    const { onChanged } = setup();
    fireEvent.change(screen.getByLabelText('Review notes'), { target: { value: 'Original review note' } });
    fireEvent.click(screen.getByRole('button', { name: 'Accept delivery' }));
    await screen.findByRole('button', { name: 'Retry same action' });
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await screen.findByRole('button', { name: 'Recheck access' });
    expect(screen.getByRole('button', { name: 'Retry same action' })).toBeDisabled();
    expect(screen.getByLabelText('Review notes')).toBeDisabled();
    expect(screen.getByLabelText('Review notes')).toHaveValue('Original review note');
    expect(onChanged).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Recheck access' }));
    await screen.findByText('Work access could not be confirmed. The original action is preserved; restore access and check again.');
    expect(screen.getByRole('button', { name: 'Retry same action' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Recheck access' }));
    await screen.findByText('Work access is restored. The original result is still unconfirmed; retry the same action.');
    expect(get).toHaveBeenLastCalledWith('/api/work-graph/v2/tasks/w1', { headers: { 'X-AgentHub-Space': 's1' } });
    expect(post).toHaveBeenCalledTimes(2);
    expect(screen.getByLabelText('Review notes')).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
    expect(post.mock.calls[2]).toEqual(post.mock.calls[0]);
  });

  it('treats an initial explicit access rejection as a confirmed failure', async () => {
    post.mockRejectedValueOnce(new AgentHubApiError({ message: 'Access denied', status: 403, code: 'ACCESS_DENIED' }));
    setup();
    fireEvent.click(screen.getByRole('button', { name: 'Accept delivery' }));
    await screen.findByRole('alert');
    expect(screen.queryByRole('button', { name: 'Retry same action' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('Review notes')).toBeEnabled();
  });

  it('blocks duplicate submissions while waiting for the first result', () => {
    post.mockImplementation(() => new Promise(() => {}));
    setup();
    const accept = screen.getByRole('button', { name: 'Accept delivery' });
    fireEvent.click(accept);
    fireEvent.click(accept);
    expect(post).toHaveBeenCalledTimes(1);
    expect(accept).toBeDisabled();
    expect(screen.getByLabelText('Review notes')).toBeDisabled();
  });

  it('keeps navigation busy across response loss and retry until the action resolves', async () => {
    post.mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce({ review_decision_id: 'd1' });
    const onBusyChange = vi.fn();
    render(<WorkDeliveryPanel detail={fixture()} spaceId="s1" locale="en-US" writable onChanged={vi.fn()} onBusyChange={onBusyChange} />);
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
    fireEvent.click(screen.getByRole('button', { name: 'Accept delivery' }));
    expect(onBusyChange).toHaveBeenLastCalledWith(true);
    await screen.findByRole('button', { name: 'Retry same action' });
    expect(onBusyChange.mock.calls.map(([busy]) => busy)).toEqual([false, true]);
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(onBusyChange.mock.calls.map(([busy]) => busy)).toEqual([false, true, false]);
  });

  it('reports busy to a replaced callback without unlocking and clears it on unmount', async () => {
    post.mockRejectedValueOnce(new Error('response lost'));
    const first = vi.fn();
    const second = vi.fn();
    const props = { detail: fixture(), spaceId: 's1', locale: 'en-US' as const, writable: true, onChanged: vi.fn() };
    const { rerender, unmount } = render(<WorkDeliveryPanel {...props} onBusyChange={first} />);
    fireEvent.click(screen.getByRole('button', { name: 'Accept delivery' }));
    await screen.findByRole('button', { name: 'Retry same action' });
    rerender(<WorkDeliveryPanel {...props} onBusyChange={second} />);
    expect(first.mock.calls.map(([busy]) => busy)).toEqual([false, true]);
    expect(second).toHaveBeenCalledExactlyOnceWith(true);
    unmount();
    expect(second.mock.calls.map(([busy]) => busy)).toEqual([true, false]);
  });

  it('releases navigation after a definitive conflict while requiring explicit reload', async () => {
    post.mockRejectedValueOnce(new AgentHubApiError({ message: 'Changed', status: 409, code: 'WORK_GRAPH_REVIEW_TARGET_STALE' }));
    const onBusyChange = vi.fn();
    render(<WorkDeliveryPanel detail={fixture()} spaceId="s1" locale="en-US" writable onChanged={vi.fn()} onBusyChange={onBusyChange} />);
    fireEvent.click(screen.getByRole('button', { name: 'Accept delivery' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The Work or evidence changed');
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(screen.getByRole('button', { name: 'Accept delivery' })).toBeDisabled();
  });

  it('requires an explicit refresh after conflict and preserves notes for a new decision', async () => {
    post.mockRejectedValueOnce(new AgentHubApiError({ message: 'Stale evidence', status: 409, code: 'WORK_GRAPH_REVIEW_TARGET_STALE' }));
    const { onChanged, rerender, props } = setup();
    fireEvent.change(screen.getByLabelText('Review notes'), { target: { value: 'Reconnect is untested.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Reject delivery' }));
    await screen.findByRole('alert');
    expect(onChanged).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Reject delivery' })).toBeDisabled();
    expect(screen.getByLabelText('Review notes')).toHaveValue('Reconnect is untested.');
    fireEvent.click(screen.getByRole('button', { name: 'Reload Work' }));
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledTimes(1);
    const refreshed = fixture();
    refreshed.task.version = 9;
    refreshed.current_proposal = { ...refreshed.current_proposal!, proposal_id: 'proposal2', task_version: 9 };
    rerender(<WorkDeliveryPanel {...props} detail={refreshed} />);
    expect(screen.getByRole('button', { name: 'Reject delivery' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: 'Reject delivery' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(post.mock.calls[1][0]).toBe('/api/work-graph/v2/reviews/proposal2/decision');
    expect(post.mock.calls[1][1]).toMatchObject({ expected_task_version: 9, note_markdown: 'Reconnect is untested.' });
    expect((post.mock.calls[1][1] as Record<string, unknown>).mutation_id).not.toBe((post.mock.calls[0][1] as Record<string, unknown>).mutation_id);
  });

  it.each(['flag', 'task', 'run', 'revision'] as const)('blocks a stale proposal (%s)', (mismatch) => {
    const detail = fixture();
    if (mismatch === 'flag') detail.current_proposal!.is_current = false;
    if (mismatch === 'task') detail.current_proposal!.task_version -= 1;
    if (mismatch === 'run') detail.current_proposal!.run_id = 'old-run';
    if (mismatch === 'revision') detail.current_proposal!.run_revision -= 1;
    setup(detail);
    expect(screen.getByRole('button', { name: 'Accept delivery' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Request changes' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Accept delivery' }));
    expect(post).not.toHaveBeenCalled();
  });

  it('reopens verification for a stale pending proposal and keeps replacement gated by criteria', async () => {
    const detail = fixture(false);
    detail.current_proposal = { ...fixture().current_proposal!, is_current: false };
    detail.task.review_state = 'pending';
    setup(detail);
    expect(screen.getByRole('button', { name: 'Replace stale proposal' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Accept delivery' })).toBeDisabled();
    await inspect();
    fireEvent.click(screen.getByRole('button', { name: 'Verify criterion' }));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    expect(post.mock.calls[0][0]).toBe('/api/work-graph/v2/evidence/e1/verify');
  });

  it('replaces stale delivery with current revisions and replays the exact request after response loss', async () => {
    const detail = fixture();
    detail.current_proposal!.is_current = false;
    detail.current_proposal!.task_version = 6;
    post.mockRejectedValueOnce(new TypeError('lost response')).mockResolvedValueOnce({ proposal_id: 'replacement' });
    const { onChanged } = setup(detail);
    fireEvent.change(screen.getByLabelText('Review notes'), { target: { value: 'Rechecked the current evidence.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Replace stale proposal' }));
    await screen.findByRole('button', { name: 'Retry same action' });
    const original = post.mock.calls[0];
    expect(original).toEqual(['/api/work-graph/v2/reviews/proposal1/replace', {
      mutation_id: expect.any(String), run_id: 'run1', expected_task_version: 7,
      expected_run_revision: 3, artifact_evidence_ids: ['e1'], note_markdown: 'Rechecked the current evidence.',
    }, 'csrf', { headers: { 'X-AgentHub-Space': 's1' } }]);
    expect(screen.getByRole('button', { name: 'Replace stale proposal' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
    expect(post.mock.calls[1]).toEqual(original);
    expect(screen.getByText('Delivery proposal replaced. Review the updated proposal for final acceptance.')).toBeInTheDocument();
    expect(post.mock.calls.every(([path]) => !path.endsWith('/decision'))).toBe(true);
  });

  it.each(['run', 'readonly', 'current', 'reviewed'] as const)('does not offer proposal replacement for %s', (reason) => {
    const detail = fixture();
    detail.current_proposal!.is_current = reason === 'current';
    if (reason === 'run') detail.current_proposal!.run_id = 'old-run';
    if (reason === 'reviewed') detail.task.review_state = 'accepted';
    setup(detail, reason !== 'readonly');
    expect(screen.queryByRole('button', { name: 'Replace stale proposal' })).not.toBeInTheDocument();
  });

  it('keeps read-only evidence inspection available without mutation controls', async () => {
    setup(fixture(), false);
    await inspect();
    expect(screen.getByLabelText('Evidence content')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Accept delivery' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Verify criterion' })).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });

  it('treats an older server without current_proposal as read-only review', () => {
    const detail = fixture();
    delete detail.current_proposal;
    setup(detail);
    expect(screen.queryByRole('button', { name: 'Accept delivery' })).not.toBeInTheDocument();
    expect(screen.getByText('There is no current delivery proposal awaiting review.')).toBeInTheDocument();
  });

  it('also keeps verification read-only when the proposal contract is absent', async () => {
    const detail = fixture(false);
    delete detail.current_proposal;
    setup(detail);
    await inspect();
    expect(screen.queryByRole('button', { name: 'Verify criterion' })).not.toBeInTheDocument();
  });

  it.each(['space', 'work'] as const)('ignores late mutation results after changing %s', async (scope) => {
    let resolve!: (value: unknown) => void;
    post.mockImplementation(() => new Promise((done) => { resolve = done; }));
    const { onChanged, rerender, props } = setup();
    fireEvent.change(screen.getByLabelText('Review notes'), { target: { value: 'Notes for the old Work.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Accept delivery' }));
    const other = fixture();
    if (scope === 'work') other.task.task_head_id = 'w2';
    rerender(<WorkDeliveryPanel {...props} detail={other} spaceId={scope === 'space' ? 's2' : 's1'} />);
    expect(screen.getByLabelText('Review notes')).toHaveValue('');
    await act(async () => { resolve({ review_decision_id: 'late' }); });
    expect(onChanged).not.toHaveBeenCalled();
    expect(screen.queryByText('Delivery accepted.')).not.toBeInTheDocument();
  });

  it('ignores content arriving after changing Work', async () => {
    let resolve!: (value: unknown) => void;
    get.mockImplementation(() => new Promise((done) => { resolve = done; }));
    const { rerender, props } = setup();
    fireEvent.click(screen.getByRole('button', { name: 'Regression report Read evidence' }));
    const other = fixture();
    other.task.task_head_id = 'w2';
    rerender(<WorkDeliveryPanel {...props} detail={other} />);
    await act(async () => { resolve(content); });
    expect(screen.queryByLabelText('Evidence content')).not.toBeInTheDocument();
  });
});
