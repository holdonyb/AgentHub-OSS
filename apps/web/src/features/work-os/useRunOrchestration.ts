import { useCallback, useEffect, useRef, useState } from 'react';
import type {
  WorkRunControlV1,
  WorkRunDispatchV1,
  WorkRunReadinessV1,
  WorkRunV2,
} from '@agenthub/protocol';
import { AgentHubApiError } from '@agenthub/client-core';

import { apiGet, apiPost } from '../../api';

type RunAction = 'start' | 'pause' | 'resume' | 'cancel' | 'dispatch' | 'budget';

interface UseRunOrchestrationOptions {
  spaceId: string;
  run: WorkRunV2 | null;
  csrfToken?: string;
  enabled: boolean;
  writable: boolean;
  onChanged?: () => void;
}

export interface RunOrchestrationState {
  control: WorkRunControlV1 | null;
  readiness: WorkRunReadinessV1 | null;
  lastDispatch: WorkRunDispatchV1 | null;
  loading: boolean;
  error: Error | null;
  activeAction: RunAction | null;
  actionError: Error | null;
  retry: () => void;
  start: () => Promise<void>;
  pause: () => Promise<void>;
  resume: () => Promise<void>;
  cancel: () => Promise<void>;
  dispatch: () => Promise<void>;
  updateBudget: (maxAttempts: number, maxCostUnits: number) => Promise<void>;
}

function asError(error: unknown): Error {
  return error instanceof Error ? error : new Error(String(error));
}

function requestOptions(spaceId: string, signal?: AbortSignal) {
  return {
    headers: { 'X-AgentHub-Space': spaceId },
    ...(signal ? { signal } : {}),
  };
}

function mutationId(action: RunAction) {
  const random = globalThis.crypto?.randomUUID?.();
  return `web-run-${action}-${random ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`}`;
}

export function useRunOrchestration({
  spaceId,
  run,
  csrfToken,
  enabled,
  writable,
  onChanged,
}: UseRunOrchestrationOptions): RunOrchestrationState {
  const [control, setControl] = useState<WorkRunControlV1 | null>(null);
  const [readiness, setReadiness] = useState<WorkRunReadinessV1 | null>(null);
  const [lastDispatch, setLastDispatch] = useState<WorkRunDispatchV1 | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const [activeAction, setActiveAction] = useState<RunAction | null>(null);
  const [actionError, setActionError] = useState<Error | null>(null);
  const [retryGeneration, setRetryGeneration] = useState(0);
  const requestGeneration = useRef(0);
  const runId = run?.run_id ?? null;
  const runVersion = run?.version ?? null;

  useEffect(() => {
    const generation = ++requestGeneration.current;
    const controller = new AbortController();
    setControl(null);
    setReadiness(null);
    setError(null);
    setActionError(null);
    setLoading(Boolean(enabled && spaceId && runId));
    if (!enabled || !spaceId || !runId) return () => controller.abort();

    const options = requestOptions(spaceId, controller.signal);
    const controlRequest = apiGet<WorkRunControlV1>(
      `/api/orchestration/v1/work-runs/${encodeURIComponent(runId)}/control`,
      options,
    ).catch((caught: unknown) => {
      if (
        caught instanceof AgentHubApiError
        && caught.code === 'ORCHESTRATION_RUN_CONTROL_NOT_FOUND'
      ) return null;
      throw caught;
    });
    Promise.all([
      controlRequest,
      apiGet<WorkRunReadinessV1>(
        `/api/orchestration/v1/work-runs/${encodeURIComponent(runId)}/readiness`,
        options,
      ),
    ])
      .then(([nextControl, nextReadiness]) => {
        if (controller.signal.aborted || generation !== requestGeneration.current) return;
        setControl(nextControl);
        setReadiness(nextReadiness);
      })
      .catch((caught: unknown) => {
        if (controller.signal.aborted || generation !== requestGeneration.current) return;
        setError(asError(caught));
      })
      .finally(() => {
        if (controller.signal.aborted || generation !== requestGeneration.current) return;
        setLoading(false);
      });

    return () => controller.abort();
  }, [enabled, retryGeneration, runId, runVersion, spaceId]);

  useEffect(() => setLastDispatch(null), [runId, spaceId]);

  const retry = useCallback(() => setRetryGeneration((value) => value + 1), []);

  const requireMutation = useCallback(() => {
    if (!writable || !runId || runVersion === null) throw new Error('RUN_CONTROL_NOT_WRITABLE');
    return { runId, runVersion };
  }, [runId, runVersion, writable]);

  const finishMutation = useCallback(() => {
    setRetryGeneration((value) => value + 1);
    onChanged?.();
  }, [onChanged]);

  const start = useCallback(async () => {
    const target = requireMutation();
    setActiveAction('start');
    setActionError(null);
    try {
      const next = await apiPost<WorkRunControlV1>(
        `/api/orchestration/v1/work-runs/${encodeURIComponent(target.runId)}/start`,
        {
          mutation_id: mutationId('start'),
          expected_run_version: target.runVersion,
          expected_version: 0,
        },
        csrfToken,
        requestOptions(spaceId),
      );
      setControl(next);
      finishMutation();
    } catch (caught: unknown) {
      const nextError = asError(caught);
      setActionError(nextError);
      throw nextError;
    } finally {
      setActiveAction(null);
    }
  }, [csrfToken, finishMutation, requireMutation, spaceId]);

  const transition = useCallback(async (action: 'pause' | 'resume' | 'cancel') => {
    const target = requireMutation();
    if (!control) throw new Error('RUN_CONTROL_MISSING');
    setActiveAction(action);
    setActionError(null);
    try {
      const next = await apiPost<WorkRunControlV1>(
        `/api/orchestration/v1/work-runs/${encodeURIComponent(target.runId)}/${action}`,
        {
          mutation_id: mutationId(action),
          expected_version: control.version,
          reason: action === 'cancel' ? 'operator_cancelled_from_work_os' : `operator_${action}`,
        },
        csrfToken,
        requestOptions(spaceId),
      );
      setControl(next);
      finishMutation();
    } catch (caught: unknown) {
      const nextError = asError(caught);
      setActionError(nextError);
      throw nextError;
    } finally {
      setActiveAction(null);
    }
  }, [control, csrfToken, finishMutation, requireMutation, spaceId]);

  const dispatch = useCallback(async () => {
    const target = requireMutation();
    if (!control) throw new Error('RUN_CONTROL_MISSING');
    setActiveAction('dispatch');
    setActionError(null);
    try {
      const result = await apiPost<WorkRunDispatchV1>(
        `/api/orchestration/v1/work-runs/${encodeURIComponent(target.runId)}/dispatch`,
        {
          mutation_id: mutationId('dispatch'),
          expected_run_version: target.runVersion,
          expected_control_version: control.version,
          max_steps: 8,
          lease_ttl_seconds: 300,
        },
        csrfToken,
        requestOptions(spaceId),
      );
      setLastDispatch(result);
      finishMutation();
    } catch (caught: unknown) {
      const nextError = asError(caught);
      setActionError(nextError);
      throw nextError;
    } finally {
      setActiveAction(null);
    }
  }, [control, csrfToken, finishMutation, requireMutation, spaceId]);

  const updateBudget = useCallback(async (maxAttempts: number, maxCostUnits: number) => {
    const target = requireMutation();
    if (!control) throw new Error('RUN_CONTROL_MISSING');
    setActiveAction('budget');
    setActionError(null);
    try {
      const next = await apiPost<WorkRunControlV1>(
        `/api/orchestration/v1/work-runs/${encodeURIComponent(target.runId)}/budget`,
        {
          mutation_id: mutationId('budget'),
          expected_version: control.version,
          max_attempts: maxAttempts,
          max_cost_units: maxCostUnits,
          reason: 'operator_adjusted_run_budget',
        },
        csrfToken,
        requestOptions(spaceId),
      );
      setControl(next);
      finishMutation();
    } catch (caught: unknown) {
      const nextError = asError(caught);
      setActionError(nextError);
      throw nextError;
    } finally {
      setActiveAction(null);
    }
  }, [control, csrfToken, finishMutation, requireMutation, spaceId]);

  return {
    control,
    readiness,
    lastDispatch,
    loading,
    error,
    activeAction,
    actionError,
    retry,
    start,
    pause: () => transition('pause'),
    resume: () => transition('resume'),
    cancel: () => transition('cancel'),
    dispatch,
    updateBudget,
  };
}
