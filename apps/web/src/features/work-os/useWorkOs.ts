import { useCallback, useEffect, useRef, useState } from 'react';
import type { WorkInboxLens, WorkInboxV2, WorkTaskDetailV2 } from '@agenthub/protocol';

import { apiGet } from '../../api';

interface UseWorkOsOptions {
  spaceId: string;
  lens: WorkInboxLens;
}

export interface WorkOsDataState {
  inbox: WorkInboxV2 | null;
  inboxLoading: boolean;
  inboxError: Error | null;
  selectedTaskHeadId: string | null;
  detail: WorkTaskDetailV2 | null;
  detailLoading: boolean;
  detailError: Error | null;
  selectWork: (taskHeadId: string | null) => void;
  retryInbox: () => void;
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

export function useWorkOs({ spaceId, lens }: UseWorkOsOptions): WorkOsDataState {
  const [inbox, setInbox] = useState<WorkInboxV2 | null>(null);
  const [inboxLoading, setInboxLoading] = useState(false);
  const [inboxError, setInboxError] = useState<Error | null>(null);
  const [selectedTaskHeadId, setSelectedTaskHeadId] = useState<string | null>(null);
  const [detail, setDetail] = useState<WorkTaskDetailV2 | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<Error | null>(null);
  const [inboxRetry, setInboxRetry] = useState(0);
  const [detailRetry, setDetailRetry] = useState(0);
  const inboxGeneration = useRef(0);
  const detailGeneration = useRef(0);

  useEffect(() => {
    const generation = ++inboxGeneration.current;
    const controller = new AbortController();
    setInbox(null);
    setInboxError(null);
    setInboxLoading(Boolean(spaceId));
    setSelectedTaskHeadId(null);
    setDetail(null);
    setDetailError(null);
    setDetailLoading(false);

    if (!spaceId) return () => controller.abort();

    const params = new URLSearchParams({ lens });
    apiGet<WorkInboxV2>(`/api/work-graph/v2/inbox?${params.toString()}`, spaceRequest(spaceId, controller.signal))
      .then((payload) => {
        if (controller.signal.aborted || generation !== inboxGeneration.current) return;
        setInbox(payload);
        setSelectedTaskHeadId(payload.items[0]?.task_head_id ?? null);
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || generation !== inboxGeneration.current) return;
        setInboxError(asError(error));
      })
      .finally(() => {
        if (controller.signal.aborted || generation !== inboxGeneration.current) return;
        setInboxLoading(false);
      });

    return () => controller.abort();
  }, [inboxRetry, lens, spaceId]);

  useEffect(() => {
    const generation = ++detailGeneration.current;
    const controller = new AbortController();
    setDetail(null);
    setDetailError(null);
    setDetailLoading(Boolean(spaceId && selectedTaskHeadId));

    if (!spaceId || !selectedTaskHeadId) return () => controller.abort();

    apiGet<WorkTaskDetailV2>(
      `/api/work-graph/v2/tasks/${encodeURIComponent(selectedTaskHeadId)}`,
      spaceRequest(spaceId, controller.signal),
    )
      .then((payload) => {
        if (controller.signal.aborted || generation !== detailGeneration.current) return;
        setDetail(payload);
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || generation !== detailGeneration.current) return;
        setDetailError(asError(error));
      })
      .finally(() => {
        if (controller.signal.aborted || generation !== detailGeneration.current) return;
        setDetailLoading(false);
      });

    return () => controller.abort();
  }, [detailRetry, selectedTaskHeadId, spaceId]);

  const selectWork = useCallback((taskHeadId: string | null) => {
    setSelectedTaskHeadId(taskHeadId);
  }, []);
  const retryInbox = useCallback(() => setInboxRetry((value) => value + 1), []);
  const retryDetail = useCallback(() => setDetailRetry((value) => value + 1), []);

  return {
    inbox,
    inboxLoading,
    inboxError,
    selectedTaskHeadId,
    detail,
    detailLoading,
    detailError,
    selectWork,
    retryInbox,
    retryDetail,
  };
}
