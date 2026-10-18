import { act, renderHook, waitFor } from '@testing-library/react';
import type {
  WorkRunControlV1,
  WorkRunDispatchV1,
  WorkRunReadinessV1,
  WorkRunV2,
} from '@agenthub/protocol';
import { AgentHubApiError } from '@agenthub/client-core';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { apiGet, apiPost } from '../../api';
import { useRunOrchestration } from './useRunOrchestration';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));

const mockedApiGet = vi.mocked(apiGet);
const mockedApiPost = vi.mocked(apiPost);

const run: WorkRunV2 = {
  run_id: 'run-1',
  revision: 2,
  version: 3,
  topology_revision: 2,
  state: 'active',
  predecessor_run_id: null,
  criterion_snapshot_digest: 'a'.repeat(64),
};

const readiness: WorkRunReadinessV1 = {
  schema: 'orchestration.run-readiness.v1',
  run_id: 'run-1',
  run_version: 3,
  run_state: 'active',
  dispatchable: true,
  reason_codes: [],
  ready_step_ids: ['step-test'],
  steps: [{
    step_id: 'step-test',
    step_version: 2,
    execution_state: 'not_started',
    status: 'ready',
    reason_codes: [],
    blocking_step_ids: [],
  }],
};

const control: WorkRunControlV1 = {
  schema: 'orchestration.run-control.v1',
  control_id: 'control-1',
  run_id: 'run-1',
  state: 'running',
  version: 1,
  max_attempts: 8,
  max_cost_units: 8000,
  reserved_attempts: 1,
  reserved_cost_units: 100,
  budget_revision: 1,
  last_transition_reason: 'operator_started',
  started_at: '2026-09-03T10:00:00Z',
  paused_at: null,
  resumed_at: null,
  cancelled_at: null,
};

const dispatchResult: WorkRunDispatchV1 = {
  schema: 'orchestration.run-dispatch.v1',
  run_id: 'run-1',
  run_version: 3,
  control_version: 1,
  state: 'dispatched',
  ready_step_count: 1,
  evaluated_step_count: 1,
  dispatched_count: 1,
  decisions: [{
    step_id: 'step-test',
    step_version: 3,
    role: 'verifier',
    state: 'dispatched',
    selected_profile_id: 'profile-opencode',
    selected_worker_id: 'worker-b',
    selected_runtime_id: 'runtime-opencode',
    selected_runtime_generation: 4,
    lease_id: 'lease-test',
    reason_codes: [],
  }],
};

function missingControl() {
  return new AgentHubApiError({
    status: 404,
    code: 'ORCHESTRATION_RUN_CONTROL_NOT_FOUND',
    message: 'not found',
  });
}

describe('useRunOrchestration', () => {
  beforeEach(() => {
    mockedApiGet.mockReset();
    mockedApiPost.mockReset();
  });

  it('loads readiness while treating an absent Run Control as not started', async () => {
    mockedApiGet.mockRejectedValueOnce(missingControl()).mockResolvedValueOnce(readiness);
    const { result } = renderHook(() => useRunOrchestration({
      spaceId: 'space-1',
      run,
      enabled: true,
      writable: true,
    }));

    await waitFor(() => expect(result.current.readiness).toEqual(readiness));
    expect(result.current.control).toBeNull();
    expect(result.current.error).toBeNull();
  });

  it('starts a Run with frozen versions and refreshes canonical state', async () => {
    const onChanged = vi.fn();
    mockedApiGet
      .mockRejectedValueOnce(missingControl())
      .mockResolvedValueOnce(readiness)
      .mockResolvedValueOnce(control)
      .mockResolvedValueOnce(readiness);
    mockedApiPost.mockResolvedValueOnce(control);
    const { result } = renderHook(() => useRunOrchestration({
      spaceId: 'space-1',
      run,
      csrfToken: 'csrf-1',
      enabled: true,
      writable: true,
      onChanged,
    }));
    await waitFor(() => expect(result.current.readiness).toEqual(readiness));

    await act(async () => result.current.start());

    expect(mockedApiPost).toHaveBeenCalledWith(
      '/api/orchestration/v1/work-runs/run-1/start',
      expect.objectContaining({
        mutation_id: expect.stringMatching(/^web-run-start-/),
        expected_run_version: 3,
        expected_version: 0,
      }),
      'csrf-1',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it('dispatches without client-supplied Agent or Runtime identity', async () => {
    const onChanged = vi.fn();
    mockedApiGet
      .mockResolvedValueOnce(control)
      .mockResolvedValueOnce(readiness)
      .mockResolvedValueOnce(control)
      .mockResolvedValueOnce(readiness);
    mockedApiPost.mockResolvedValueOnce(dispatchResult);
    const { result } = renderHook(() => useRunOrchestration({
      spaceId: 'space-1',
      run,
      csrfToken: 'csrf-1',
      enabled: true,
      writable: true,
      onChanged,
    }));
    await waitFor(() => expect(result.current.control).toEqual(control));

    await act(async () => result.current.dispatch());

    expect(mockedApiPost).toHaveBeenCalledWith(
      '/api/orchestration/v1/work-runs/run-1/dispatch',
      expect.objectContaining({
        mutation_id: expect.stringMatching(/^web-run-dispatch-/),
        expected_run_version: 3,
        expected_control_version: 1,
        max_steps: 8,
        lease_ttl_seconds: 300,
      }),
      'csrf-1',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
    expect(mockedApiPost.mock.calls[0]?.[1]).not.toHaveProperty('profile_id');
    expect(result.current.lastDispatch).toEqual(dispatchResult);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it('updates Run budget through an explicit versioned human action', async () => {
    const updated = { ...control, version: 2, max_attempts: 12, max_cost_units: 12000, budget_revision: 2 };
    mockedApiGet
      .mockResolvedValueOnce(control)
      .mockResolvedValueOnce(readiness)
      .mockResolvedValueOnce(updated)
      .mockResolvedValueOnce(readiness);
    mockedApiPost.mockResolvedValueOnce(updated);
    const { result } = renderHook(() => useRunOrchestration({
      spaceId: 'space-1',
      run,
      csrfToken: 'csrf-1',
      enabled: true,
      writable: true,
    }));
    await waitFor(() => expect(result.current.control).toEqual(control));

    await act(async () => result.current.updateBudget(12, 12000));

    expect(mockedApiPost).toHaveBeenCalledWith(
      '/api/orchestration/v1/work-runs/run-1/budget',
      expect.objectContaining({
        mutation_id: expect.stringMatching(/^web-run-budget-/),
        expected_version: 1,
        max_attempts: 12,
        max_cost_units: 12000,
        reason: 'operator_adjusted_run_budget',
      }),
      'csrf-1',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }),
    );
  });

  it('replays the exact uncertain start while blocking other mutations', async () => {
    mockedApiGet.mockImplementation(async (path) => {
      if (path.endsWith('/control')) throw missingControl();
      return readiness;
    });
    mockedApiPost.mockRejectedValueOnce(new TypeError('connection lost')).mockResolvedValueOnce(control);
    const onBusyChange = vi.fn();
    const { result } = renderHook(() => useRunOrchestration({ spaceId: 'space-1', run, enabled: true, writable: true, onBusyChange }));
    await waitFor(() => expect(result.current.readiness).toEqual(readiness));
    await act(async () => { await expect(result.current.start()).rejects.toThrow('connection lost'); });
    expect(result.current.uncertain).toBe(true);
    expect(onBusyChange).toHaveBeenLastCalledWith(true);
    await act(async () => { await expect(result.current.start()).rejects.toThrow('RUN_CONTROL_NOT_WRITABLE'); });
    expect(mockedApiPost).toHaveBeenCalledTimes(1);
    const original = mockedApiPost.mock.calls[0];
    await act(async () => { await result.current.retryMutation(); });
    expect(mockedApiPost.mock.calls[1]).toEqual(original);
    expect(result.current.uncertain).toBe(false);
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });

  it('prevents a double dispatch and ignores a late response after changing scope', async () => {
    mockedApiGet.mockImplementation(async (path) => path.endsWith('/control') ? control : readiness);
    let resolve!: (value: WorkRunDispatchV1) => void;
    mockedApiPost.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    const onChanged = vi.fn();
    const { result, rerender } = renderHook(({ spaceId }) => useRunOrchestration({ spaceId, run, enabled: true, writable: true, onChanged }), { initialProps: { spaceId: 'space-1' } });
    await waitFor(() => expect(result.current.control).toEqual(control));
    let first!: Promise<void>;
    await act(async () => {
      first = result.current.dispatch();
      await expect(result.current.dispatch()).rejects.toThrow('RUN_CONTROL_NOT_WRITABLE');
    });
    expect(mockedApiPost).toHaveBeenCalledTimes(1);
    rerender({ spaceId: 'space-2' });
    await act(async () => { resolve(dispatchResult); await first; });
    expect(result.current.lastDispatch).toBeNull();
    expect(onChanged).not.toHaveBeenCalled();
    expect(result.current.activeAction).toBeNull();
  });

  it('retains uncertain dispatch across denied retry until access is rechecked', async () => {
    mockedApiGet.mockImplementation(async (path) => path.endsWith('/control') ? control : readiness);
    mockedApiPost.mockRejectedValueOnce(new TypeError('offline')).mockRejectedValueOnce(new AgentHubApiError({ status: 403, code: 'DENIED', message: 'denied' })).mockResolvedValueOnce(dispatchResult);
    const { result } = renderHook(() => useRunOrchestration({ spaceId: 'space-1', run, enabled: true, writable: true }));
    await waitFor(() => expect(result.current.control).toEqual(control));
    await act(async () => { await expect(result.current.dispatch()).rejects.toThrow(); });
    const original = mockedApiPost.mock.calls[0];
    await act(async () => { await expect(result.current.retryMutation()).rejects.toThrow(); });
    expect(result.current.uncertain).toBe(true);
    expect(result.current.control).toBeNull();
    await act(async () => { await expect(result.current.retryMutation()).rejects.toThrow('RUN_CONTROL_NOT_WRITABLE'); });
    expect(mockedApiPost).toHaveBeenCalledTimes(2);
    act(() => result.current.retry());
    await waitFor(() => expect(result.current.control).toEqual(control));
    await act(async () => { await result.current.retryMutation(); });
    expect(mockedApiPost.mock.calls[2]).toEqual(original);
    expect(result.current.lastDispatch).toEqual(dispatchResult);
  });

  it('does not resolve an uncertain action with a success response for another Run', async () => {
    mockedApiGet.mockImplementation(async (path) => path.endsWith('/control') ? control : readiness);
    mockedApiPost.mockResolvedValueOnce({ ...dispatchResult, run_id: 'other-run' }).mockResolvedValueOnce(dispatchResult);
    const { result } = renderHook(() => useRunOrchestration({ spaceId: 'space-1', run, enabled: true, writable: true }));
    await waitFor(() => expect(result.current.control).toEqual(control));
    await act(async () => { await expect(result.current.dispatch()).rejects.toThrow('RUN_CONTROL_RESULT_UNCONFIRMED'); });
    expect(result.current.uncertain).toBe(true);
    expect(result.current.lastDispatch).toBeNull();
    await act(async () => { await result.current.retryMutation(); });
    expect(mockedApiPost.mock.calls[1]).toEqual(mockedApiPost.mock.calls[0]);
    expect(result.current.uncertain).toBe(false);
  });
});
