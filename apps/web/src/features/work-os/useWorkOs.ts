import { useCallback, useEffect, useRef, useState } from 'react';
import type { WorkInboxLens, WorkInboxStateFilter, WorkInboxV2, WorkTaskDetailV2 } from '@agenthub/protocol';

import { apiGet } from '../../api';

interface UseWorkOsOptions {
  spaceId: string;
  lens: WorkInboxLens;
  query?: string;
  state?: WorkInboxStateFilter;
  projectId?: string;
  freezeSelection?: boolean;
}

export interface WorkOsDataState {
  inbox: WorkInboxV2 | null;
  inboxLoading: boolean;
  inboxError: Error | null;
  selectedTaskHeadId: string | null;
  detail: WorkTaskDetailV2 | null;
  /** Pending-mutation context only. Never render its private content when detail is null. */
  retainedDetail?: WorkTaskDetailV2 | null;
  detailLoading: boolean;
  detailError: Error | null;
  selectWork: (taskHeadId: string | null) => void;
  retryInbox: (preferredTaskHeadId?: string) => void;
  retryDetail: () => void;
}

function asError(error: unknown): Error {
  return error instanceof Error ? error : new Error(String(error));
}

function spaceRequest(spaceId: string, signal: AbortSignal) {
  return {
    headers: { 'X-AgentHub-Space': spaceId },
    signal,
  };
}

export function useWorkOs({ spaceId, lens, query = '', state = 'all', projectId = '', freezeSelection = false }: UseWorkOsOptions): WorkOsDataState {
  const [inbox, setInbox] = useState<WorkInboxV2 | null>(null);
  const [inboxLoading, setInboxLoading] = useState(false);
  const [inboxError, setInboxError] = useState<Error | null>(null);
  const [selectedTaskHeadId, setSelectedTaskHeadId] = useState<string | null>(null);
  const [detail, setDetail] = useState<WorkTaskDetailV2 | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<Error | null>(null);
  const [inboxRetry, setInboxRetry] = useState(0);
  const [detailRetry, setDetailRetry] = useState(0);
  const [debouncedQuery, setDebouncedQuery] = useState(query.trim());
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [query]);
  const inboxGeneration = useRef(0);
  const detailGeneration = useRef(0);
  const detailScope = useRef({ spaceId, taskHeadId: selectedTaskHeadId });
  const previousScope = useRef({ spaceId, lens, query: '', state: 'all' as WorkInboxStateFilter, projectId: '' });
  const preferredSelection = useRef<{ spaceId: string; taskHeadId: string } | null>(null);
  const selectionFrozen = useRef(freezeSelection);
  selectionFrozen.current = freezeSelection;
  const retained = useRef<{ spaceId: string; taskHeadId: string; detail: WorkTaskDetailV2 } | null>(null);
  const deferredDetail = useRef<{ spaceId: string; taskHeadId: string; detail: WorkTaskDetailV2 } | null>(null);
  if (!freezeSelection || retained.current?.spaceId !== spaceId
    || retained.current?.taskHeadId !== selectedTaskHeadId) retained.current = null;
  if (freezeSelection && !retained.current && detail && detailScope.current.spaceId === spaceId
    && detail.task.task_head_id === selectedTaskHeadId) {
    retained.current = { spaceId, taskHeadId: selectedTaskHeadId, detail };
  }
  const previouslyFrozen = useRef(false);
  useEffect(() => {
    if (!spaceId) return;
    if (previousScope.current.spaceId === spaceId && previousScope.current.lens === lens
      && previousScope.current.query === debouncedQuery && previousScope.current.state === state
      && previousScope.current.projectId === projectId) return;
    if (!selectionFrozen.current) {
      setSelectedTaskHeadId(null);
      setDetail(null);
      setDetailError(null);
    }
  }, [debouncedQuery, lens, projectId, spaceId, state]);

  useEffect(() => {
    if (previouslyFrozen.current && !freezeSelection) {
      const deferred = deferredDetail.current;
      if (deferred?.spaceId === spaceId && deferred.taskHeadId === selectedTaskHeadId) setDetail(deferred.detail);
      deferredDetail.current = null;
    }
    if (previouslyFrozen.current && !freezeSelection && inbox) {
      setSelectedTaskHeadId((current) => inbox.items.some((item) => item.task_head_id === current)
        ? current : inbox.items[0]?.task_head_id ?? null);
    }
    previouslyFrozen.current = freezeSelection;
  }, [freezeSelection, inbox, selectedTaskHeadId, spaceId]);

  useEffect(() => {
    const generation = ++inboxGeneration.current;
    const controller = new AbortController();
    const spaceChanged = previousScope.current.spaceId !== spaceId;
    const scopeChanged = spaceChanged || previousScope.current.lens !== lens
      || previousScope.current.query !== debouncedQuery || previousScope.current.state !== state
      || previousScope.current.projectId !== projectId;
    if (spaceChanged) { preferredSelection.current = null; deferredDetail.current = null; }
    previousScope.current = { spaceId, lens, query: debouncedQuery, state, projectId };
    const preferred = preferredSelection.current?.spaceId === spaceId ? preferredSelection.current.taskHeadId : null;
    if (scopeChanged) {
      setInbox(null);
      if (spaceChanged || !selectionFrozen.current) {
        setSelectedTaskHeadId(preferred);
        setDetail(null);
        setDetailError(null);
        setDetailLoading(false);
      }
    }
    setInboxError(null);
    setInboxLoading(Boolean(spaceId));

    if (!spaceId) return () => controller.abort();

    const params = new URLSearchParams({ lens });
    if (debouncedQuery) params.set('q', debouncedQuery);
    if (state !== 'all') params.set('state', state);
    if (projectId) params.set('project_id', projectId);
    apiGet<WorkInboxV2>(`/api/work-graph/v2/inbox?${params.toString()}`, spaceRequest(spaceId, controller.signal))
      .then((payload) => {
        if (controller.signal.aborted || generation !== inboxGeneration.current) return;
        setInbox(payload);
        setSelectedTaskHeadId((current) => selectionFrozen.current && current ? current : preferred
          ?? (payload.items.some((item) => item.task_head_id === current) ? current : payload.items[0]?.task_head_id ?? null));
        if (preferredSelection.current?.taskHeadId === preferred) preferredSelection.current = null;
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || generation !== inboxGeneration.current) return;
        setInboxError(asError(error));
        const status = error && typeof error === 'object' && 'status' in error ? error.status : null;
        if (status === 401 || status === 403 || status === 404) {
          setInbox(null);
          ++detailGeneration.current;
          deferredDetail.current = null;
          setDetail(null);
          setDetailError(asError(error));
          setDetailLoading(false);
        }
      })
      .finally(() => {
        if (controller.signal.aborted || generation !== inboxGeneration.current) return;
        setInboxLoading(false);
      });

    return () => controller.abort();
  }, [debouncedQuery, inboxRetry, lens, projectId, spaceId, state]);

  useEffect(() => {
    const generation = ++detailGeneration.current;
    const controller = new AbortController();
    if (detailScope.current.spaceId !== spaceId || detailScope.current.taskHeadId !== selectedTaskHeadId) {
      setDetail(null);
    }
    detailScope.current = { spaceId, taskHeadId: selectedTaskHeadId };
    setDetailError(null);
    setDetailLoading(Boolean(spaceId && selectedTaskHeadId));

    if (!spaceId || !selectedTaskHeadId) return () => controller.abort();

    apiGet<WorkTaskDetailV2>(
      `/api/work-graph/v2/tasks/${encodeURIComponent(selectedTaskHeadId)}`,
      spaceRequest(spaceId, controller.signal),
    )
      .then((payload) => {
        if (controller.signal.aborted || generation !== detailGeneration.current) return;
        const frozen = retained.current;
        if (selectionFrozen.current && frozen?.spaceId === spaceId && frozen.taskHeadId === selectedTaskHeadId) {
          deferredDetail.current = { spaceId, taskHeadId: selectedTaskHeadId, detail: payload };
          setDetail(frozen.detail);
        } else setDetail(payload);
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || generation !== detailGeneration.current) return;
        const status = error && typeof error === 'object' && 'status' in error ? error.status : null;
        if (status === 401 || status === 403 || status === 404) {
          deferredDetail.current = null;
          setDetail(null);
        }
        setDetailError(asError(error));
      })
      .finally(() => {
        if (controller.signal.aborted || generation !== detailGeneration.current) return;
        setDetailLoading(false);
      });

    return () => controller.abort();
  }, [detailRetry, selectedTaskHeadId, spaceId]);

  const selectWork = useCallback((taskHeadId: string | null) => {
    if (!selectionFrozen.current) setSelectedTaskHeadId(taskHeadId);
  }, []);
  const retryInbox = useCallback((preferredTaskHeadId?: string) => {
    if (preferredTaskHeadId && !selectionFrozen.current) {
      preferredSelection.current = { spaceId, taskHeadId: preferredTaskHeadId };
      setSelectedTaskHeadId(preferredTaskHeadId);
    }
    setInboxRetry((value) => value + 1);
  }, [spaceId]);
  const retryDetail = useCallback(() => setDetailRetry((value) => value + 1), []);

  return {
    inbox,
    inboxLoading,
    inboxError,
    selectedTaskHeadId,
    detail,
    retainedDetail: freezeSelection ? retained.current?.detail ?? null : null,
    detailLoading,
    detailError,
    selectWork,
    retryInbox,
    retryDetail,
  };
}
