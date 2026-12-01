import { act, renderHook, waitFor } from '@testing-library/react';
import type {
  ReassignmentCandidateV1,
  WorkStepLeaseListV1,
  WorkStepReassignmentPreviewV1,
} from '@agenthub/protocol';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { apiGet, apiPost } from '../../api';
import { useStepOrchestration } from './useStepOrchestration';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));

const mockedApiGet = vi.mocked(apiGet);
const mockedApiPost = vi.mocked(apiPost);

const candidate: ReassignmentCandidateV1 = {
  profile_id: 'apf-opencode',
  display_name: 'OpenCode Verifier',
  provider: 'opencode',
  eligible: true,
  score: 195,
  worker_id: 'worker-b',
  runtime_id: 'rtm-opencode',
  runtime_generation: 4,
  session_id: 'session-opencode',
  authorization_scope: 'space',
  handoff_id: 'who-ready',
  handoff_sha256: 'a'.repeat(64),
  reason_codes: [],
};

const leases: WorkStepLeaseListV1 = {
  schema: 'orchestration.work-step-lease-list.v1',
  items: [{
    schema: 'orchestration.work-step-lease.v1',
    lease_id: 'wsl-source',
    run_id: 'run-1',
    step_id: 'step-test',
    attempt_number: 1,
    profile_id: 'apf-codex',
    worker_id: 'worker-a',
    runtime_id: 'rtm-codex',
    runtime_generation: 3,
    role: 'verifier',
    lease_epoch: 1,
    acquired_step_version: 2,
    resulting_step_version: 3,
    handoff_id: null,
    state: 'active',
    terminal_reason: null,
    version: 1,
    issued_at: '2026-09-03T10:00:00Z',
    expires_at: '2026-09-03T10:05:00Z',
    job_id: 'job-source',
    execution_id: 'execution-source',
    execution_link_id: 'link-source',
    session_id: 'session-codex',
  }],
};

const preview: WorkStepReassignmentPreviewV1 = {
  schema: 'orchestration.reassignment-preview.v1',
  source_lease_id: 'wsl-source',
  source_lease_version: 1,
  step_id: 'step-test',
  step_version: 3,
  next_attempt_number: 2,
  role: 'verifier',
  required_capabilities: ['test'],
  selected_profile_id: 'apf-opencode',
  can_reassign: true,
  impact: {
    cancel_source_job: true,
    preserve_work_step_identity: true,
    create_attempt_number: 2,
    requires_exact_handoff_ack: true,
  },
  candidates: [candidate],
};

describe('useStepOrchestration', () => {
  beforeEach(() => {
    mockedApiGet.mockReset();
    mockedApiPost.mockReset();
  });

  it('loads the active Lease and server-owned reassignment preview for a Step', async () => {
    mockedApiGet.mockResolvedValueOnce(leases).mockResolvedValueOnce(preview);
    const { result } = renderHook(() => useStepOrchestration({
      spaceId: 'space-1',
      stepId: 'step-test',
    }));

    await waitFor(() => expect(result.current.preview).toEqual(preview));
    expect(result.current.activeLease?.lease_epoch).toBe(1);
    expect(mockedApiGet).toHaveBeenNthCalledWith(
      2,
      '/api/orchestration/v1/work-step-leases/wsl-source/reassignment-preview',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
  });

  it('submits only the identities frozen in the preview and refreshes after success', async () => {
    const onReassigned = vi.fn();
    mockedApiGet
      .mockResolvedValueOnce(leases)
      .mockResolvedValueOnce(preview)
      .mockResolvedValueOnce({ ...leases, items: [] });
    mockedApiPost.mockResolvedValue({ ...leases.items[0], attempt_number: 2 });
    const { result } = renderHook(() => useStepOrchestration({
      spaceId: 'space-1',
      stepId: 'step-test',
      csrfToken: 'csrf-1',
      onReassigned,
    }));
    await waitFor(() => expect(result.current.preview).toEqual(preview));

    await act(async () => result.current.reassign(candidate));

    expect(mockedApiPost).toHaveBeenCalledWith(
      '/api/orchestration/v1/work-step-leases/wsl-source/reassign',
      expect.objectContaining({
        mutation_id: expect.stringMatching(/^web-reassign-/),
        expected_version: 1,
        expected_step_version: 3,
        profile_id: 'apf-opencode',
        worker_id: 'worker-b',
        runtime_id: 'rtm-opencode',
        runtime_generation: 4,
        handoff_id: 'who-ready',
        observed_handoff_sha256: 'a'.repeat(64),
      }),
      'csrf-1',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
    expect(onReassigned).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(mockedApiGet).toHaveBeenCalledTimes(3));
  });

  it('rejects a candidate whose execution identity is not in the current preview', async () => {
    mockedApiGet.mockResolvedValueOnce(leases).mockResolvedValueOnce(preview);
    const { result } = renderHook(() => useStepOrchestration({
      spaceId: 'space-1',
      stepId: 'step-test',
      csrfToken: 'csrf-1',
    }));
    await waitFor(() => expect(result.current.preview).toEqual(preview));

    await expect(result.current.reassign({
      ...candidate,
      runtime_generation: 99,
    })).rejects.toThrow('REASSIGNMENT_PREVIEW_STALE');
    expect(mockedApiPost).not.toHaveBeenCalled();
  });
});
