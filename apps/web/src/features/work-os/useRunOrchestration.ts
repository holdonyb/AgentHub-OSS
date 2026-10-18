import { useCallback, useEffect, useRef, useState } from 'react';
import type { WorkRunControlV1, WorkRunDispatchV1, WorkRunReadinessV1, WorkRunV2 } from '@agenthub/protocol';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from '../../api';

type RunAction = 'start' | 'pause' | 'resume' | 'cancel' | 'dispatch' | 'budget';
interface Options {
  spaceId: string; run: WorkRunV2 | null; csrfToken?: string; enabled: boolean; writable: boolean;
  onChanged?: () => void; onBusyChange?: (busy: boolean) => void;
}
export interface RunOrchestrationState {
  control: WorkRunControlV1 | null; readiness: WorkRunReadinessV1 | null; lastDispatch: WorkRunDispatchV1 | null;
  loading: boolean; error: Error | null; activeAction: RunAction | null; actionError: Error | null;
  uncertain: boolean; retryMutation: () => Promise<void>; retry: () => void;
  start: () => Promise<void>; pause: () => Promise<void>; resume: () => Promise<void>;
  cancel: () => Promise<void>; dispatch: () => Promise<void>;
  updateBudget: (maxAttempts: number, maxCostUnits: number) => Promise<void>;
}
interface Envelope { scope: string; generation: number; runId: string; action: RunAction; path: string; body: Record<string, unknown>; uncertain?: boolean }
const asError = (error: unknown) => error instanceof Error ? error : new Error(String(error));
const options = (spaceId: string, signal?: AbortSignal) => ({ headers: { 'X-AgentHub-Space': spaceId }, signal });
function mutationId(action: RunAction) {
  const id = globalThis.crypto.randomUUID?.() ?? Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), (v) => v.toString(16).padStart(2, '0')).join('');
  return `web-run-${action}-${id}`;
}

export function useRunOrchestration({ spaceId, run, csrfToken, enabled, writable, onChanged, onBusyChange }: Options): RunOrchestrationState {
  const [control, setControl] = useState<WorkRunControlV1 | null>(null);
  const [readiness, setReadiness] = useState<WorkRunReadinessV1 | null>(null);
  const [lastDispatch, setLastDispatch] = useState<WorkRunDispatchV1 | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const [activeAction, setActiveAction] = useState<RunAction | null>(null);
  const [actionError, setActionError] = useState<Error | null>(null);
  const [uncertain, setUncertain] = useState(false);
  const [reload, setReload] = useState(0);
  const runId = run?.run_id ?? null;
  const scopeKey = JSON.stringify([spaceId, runId, enabled]);
  const scope = useRef({ key: scopeKey, writable });
  scope.current = { key: scopeKey, writable };
  const pending = useRef<Envelope | null>(null);
  const generation = useRef(0);
  const inFlight = useRef(false);
  const readAccess = useRef(false);
  const mounted = useRef(true);
  const changed = useRef(onChanged);
  changed.current = onChanged;
  const busyCallback = useRef(onBusyChange);
  busyCallback.current = onBusyChange;
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; busyCallback.current?.(false); }; }, []);
  useEffect(() => { onBusyChange?.(activeAction !== null || uncertain); }, [activeAction, uncertain, onBusyChange]);
  useEffect(() => {
    ++generation.current; pending.current = null; inFlight.current = false; readAccess.current = false;
    setControl(null); setReadiness(null); setLastDispatch(null); setActionError(null); setUncertain(false); setActiveAction(null);
  }, [scopeKey]);

  useEffect(() => {
    const controller = new AbortController();
    const current = () => !controller.signal.aborted && scope.current.key === scopeKey;
    setLoading(Boolean(enabled && runId && spaceId)); setError(null); readAccess.current = false;
    if (!enabled || !runId || !spaceId) return () => controller.abort();
    const requestOptions = options(spaceId, controller.signal);
    Promise.all([
      apiGet<WorkRunControlV1>(`/api/orchestration/v1/work-runs/${encodeURIComponent(runId)}/control`, requestOptions)
        .catch((caught: unknown) => { if (caught instanceof AgentHubApiError && caught.code === 'ORCHESTRATION_RUN_CONTROL_NOT_FOUND') return null; throw caught; }),
      apiGet<WorkRunReadinessV1>(`/api/orchestration/v1/work-runs/${encodeURIComponent(runId)}/readiness`, requestOptions),
    ]).then(([nextControl, nextReadiness]) => {
      if (!current()) return;
      readAccess.current = true; setControl(nextControl); setReadiness(nextReadiness);
    }).catch((caught: unknown) => {
      if (!current()) return;
      setError(asError(caught));
      if (caught instanceof AgentHubApiError && [401, 403, 404].includes(caught.status)) { setControl(null); setReadiness(null); setLastDispatch(null); }
    }).finally(() => { if (current()) setLoading(false); });
    return () => controller.abort();
  }, [enabled, reload, runId, run?.version, spaceId, scopeKey]);
  const retry = useCallback(() => setReload((value) => value + 1), []);

  const execute = useCallback(async (request: Envelope) => {
    if (!mounted.current || inFlight.current || !readAccess.current || !scope.current.writable || scope.current.key !== request.scope || generation.current !== request.generation) throw new Error('RUN_CONTROL_NOT_WRITABLE');
    inFlight.current = true; setActiveAction(request.action); setActionError(null);
    const current = () => mounted.current && scope.current.key === request.scope && generation.current === request.generation;
    try {
      const result = await apiPost<WorkRunControlV1 | WorkRunDispatchV1>(request.path, request.body, csrfToken, options(spaceId));
      if (!current()) return;
      const schema = request.action === 'dispatch' ? 'orchestration.run-dispatch.v1' : 'orchestration.run-control.v1';
      if (!result || result.schema !== schema || result.run_id !== request.runId
        || (result.schema === 'orchestration.run-control.v1' && (!result.control_id || !Number.isInteger(result.version)))
        || (result.schema === 'orchestration.run-dispatch.v1' && (!Array.isArray(result.decisions) || !Number.isInteger(result.dispatched_count)))) {
        throw new Error('RUN_CONTROL_RESULT_UNCONFIRMED');
      }
      if (request.action === 'dispatch') setLastDispatch(result as WorkRunDispatchV1);
      else setControl(result as WorkRunControlV1);
      pending.current = null; setUncertain(false); retry(); changed.current?.();
    } catch (caught) {
      if (!current()) return;
      const denied = caught instanceof AgentHubApiError && [401, 403, 404].includes(caught.status);
      const definitive = caught instanceof AgentHubApiError && caught.status >= 400 && caught.status < 500 && caught.status !== 408 && !(request.uncertain && denied);
      request.uncertain = !definitive; setUncertain(!definitive); setActionError(asError(caught));
      if (definitive) pending.current = null;
      if (denied) { readAccess.current = false; setError(asError(caught)); setControl(null); setReadiness(null); setLastDispatch(null); }
      else if (definitive && caught.status === 409) { retry(); changed.current?.(); }
      throw caught;
    } finally { if (current()) { inFlight.current = false; setActiveAction(null); } }
  }, [csrfToken, retry, spaceId]);
  const mutate = useCallback(async (action: RunAction, body: Record<string, unknown>) => {
    if (!enabled || !runId || !writable || pending.current || inFlight.current || !readAccess.current || scope.current.key !== scopeKey) throw new Error('RUN_CONTROL_NOT_WRITABLE');
    const request: Envelope = { scope: scopeKey, generation: generation.current, runId, action, path: `/api/orchestration/v1/work-runs/${encodeURIComponent(runId)}/${action}`, body: { ...body, mutation_id: mutationId(action) } };
    pending.current = request;
    return execute(request);
  }, [enabled, execute, runId, scopeKey, writable]);
  const start = async () => {
    if (run?.state !== 'active' || control) throw new Error('RUN_NOT_READY');
    return mutate('start', { expected_run_version: run.version, expected_version: 0 });
  };
  const transition = async (action: 'pause' | 'resume' | 'cancel') => {
    if (!control) throw new Error('RUN_CONTROL_MISSING');
    return mutate(action, { expected_version: control.version, reason: `operator_${action}` });
  };
  const dispatch = async () => {
    if (!control || !run) throw new Error('RUN_CONTROL_MISSING');
    return mutate('dispatch', { expected_run_version: run.version, expected_control_version: control.version, max_steps: 8, lease_ttl_seconds: 300 });
  };
  const updateBudget = async (maxAttempts: number, maxCostUnits: number) => {
    if (!control) throw new Error('RUN_CONTROL_MISSING');
    return mutate('budget', { expected_version: control.version, max_attempts: maxAttempts, max_cost_units: maxCostUnits, reason: 'operator_adjusted_run_budget' });
  };
  const retryMutation = async () => { if (pending.current) await execute(pending.current); };
  return { control, readiness, lastDispatch, loading, error, activeAction, actionError, uncertain, retryMutation, retry, start,
    pause: () => transition('pause'), resume: () => transition('resume'), cancel: () => transition('cancel'), dispatch, updateBudget };
}
