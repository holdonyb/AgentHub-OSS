import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type {
  ReassignmentCandidateV1,
  WorkStepLeaseListV1,
  WorkStepLeaseV1,
  WorkStepReassignmentPreviewV1,
} from '@agenthub/protocol';

import { apiGet, apiPost } from '../../api';

interface UseStepOrchestrationOptions {
  spaceId: string;
  stepId: string | null;
  csrfToken?: string;
  onReassigned?: () => void;
}

export interface StepOrchestrationState {
  leases: WorkStepLeaseV1[];
  activeLease: WorkStepLeaseV1 | null;
  preview: WorkStepReassignmentPreviewV1 | null;
  loading: boolean;
  error: Error | null;
  reassigningProfileId: string | null;
  reassignError: Error | null;
  retry: () => void;
  reassign: (candidate: ReassignmentCandidateV1) => Promise<void>;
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

function mutationId() {
  const random = globalThis.crypto?.randomUUID?.();
  return `web-reassign-${random ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`}`;
}

export function useStepOrchestration({
  spaceId,
  stepId,
  csrfToken,
  onReassigned,
}: UseStepOrchestrationOptions): StepOrchestrationState {
  const [leases, setLeases] = useState<WorkStepLeaseV1[]>([]);
  const [preview, setPreview] = useState<WorkStepReassignmentPreviewV1 | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const [reassigningProfileId, setReassigningProfileId] = useState<string | null>(null);
  const [reassignError, setReassignError] = useState<Error | null>(null);
  const [retryGeneration, setRetryGeneration] = useState(0);
  const requestGeneration = useRef(0);

  useEffect(() => {
    const generation = ++requestGeneration.current;
    const controller = new AbortController();
    setLeases([]);
    setPreview(null);
    setError(null);
    setReassignError(null);
    setLoading(Boolean(spaceId && stepId));
    if (!spaceId || !stepId) return () => controller.abort();

    apiGet<WorkStepLeaseListV1>(
      `/api/orchestration/v1/work-steps/${encodeURIComponent(stepId)}/leases`,
      requestOptions(spaceId, controller.signal),
    )
      .then(async (payload) => {
        if (controller.signal.aborted || generation !== requestGeneration.current) return;
        setLeases(payload.items);
        const active = [...payload.items]
          .sort((left, right) => right.attempt_number - left.attempt_number)
          .find((lease) => lease.state === 'active');
        if (!active) return;
        const nextPreview = await apiGet<WorkStepReassignmentPreviewV1>(
          `/api/orchestration/v1/work-step-leases/${encodeURIComponent(active.lease_id)}/reassignment-preview`,
          requestOptions(spaceId, controller.signal),
        );
        if (controller.signal.aborted || generation !== requestGeneration.current) return;
        setPreview(nextPreview);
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
  }, [retryGeneration, spaceId, stepId]);

  const activeLease = useMemo(
    () => [...leases]
      .sort((left, right) => right.attempt_number - left.attempt_number)
      .find((lease) => lease.state === 'active') ?? null,
    [leases],
  );

  const retry = useCallback(() => setRetryGeneration((value) => value + 1), []);
  const reassign = useCallback(async (candidate: ReassignmentCandidateV1) => {
    const frozenCandidate = preview?.candidates.find((item) => (
      item.profile_id === candidate.profile_id
      && item.worker_id === candidate.worker_id
      && item.runtime_id === candidate.runtime_id
      && item.runtime_generation === candidate.runtime_generation
      && item.handoff_id === candidate.handoff_id
      && item.handoff_sha256 === candidate.handoff_sha256
    ));
    if (
      !preview
      || !activeLease
      || preview.source_lease_id !== activeLease.lease_id
      || !frozenCandidate?.eligible
      || !frozenCandidate.worker_id
      || !frozenCandidate.runtime_id
      || !frozenCandidate.runtime_generation
      || !frozenCandidate.handoff_id
      || !frozenCandidate.handoff_sha256
    ) {
      throw new Error('REASSIGNMENT_PREVIEW_STALE');
    }
    setReassigningProfileId(frozenCandidate.profile_id);
    setReassignError(null);
    try {
      await apiPost<WorkStepLeaseV1>(
        `/api/orchestration/v1/work-step-leases/${encodeURIComponent(activeLease.lease_id)}/reassign`,
        {
          mutation_id: mutationId(),
          expected_version: preview.source_lease_version,
          expected_step_version: preview.step_version,
          profile_id: frozenCandidate.profile_id,
          worker_id: frozenCandidate.worker_id,
          runtime_id: frozenCandidate.runtime_id,
          runtime_generation: frozenCandidate.runtime_generation,
          role: preview.role,
          lease_ttl_seconds: 300,
          handoff_id: frozenCandidate.handoff_id,
          observed_handoff_sha256: frozenCandidate.handoff_sha256,
          reason: 'operator_override',
        },
        csrfToken,
        requestOptions(spaceId),
      );
      setRetryGeneration((value) => value + 1);
      onReassigned?.();
    } catch (caught: unknown) {
      const nextError = asError(caught);
      setReassignError(nextError);
      throw nextError;
    } finally {
      setReassigningProfileId(null);
    }
  }, [activeLease, csrfToken, onReassigned, preview, spaceId]);

  return {
    leases,
    activeLease,
    preview,
    loading,
    error,
    reassigningProfileId,
    reassignError,
    retry,
    reassign,
  };
}
