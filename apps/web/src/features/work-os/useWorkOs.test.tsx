import { act, renderHook, waitFor } from '@testing-library/react';
import type { WorkInboxV2, WorkTaskDetailV2 } from '@agenthub/protocol';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { apiGet } from '../../api';
import { useWorkOs } from './useWorkOs';

vi.mock('../../api', () => ({
  apiGet: vi.fn(),
}));

const mockedApiGet = vi.mocked(apiGet);

function inbox(space: string, ids: string[]): WorkInboxV2 {
  return {
    schema: 'work-graph.inbox.v2',
    lens: 'my_work',
    counts: {
      my_work: ids.length,
      needs_attention: 0,
      needs_review: 0,
      team_queue: ids.length,
    },
    items: ids.map((id) => ({
      task_head_id: id,
      task_id: `task-${id}`,
      project_id: `project-${space}`,
      project_name: `Project ${space}`,
      brief_markdown: `Brief ${id}`,
      version: 1,
      projection_revision: 1,
      lifecycle_state: 'active',
      execution_state: 'running',
      review_state: 'not_requested',
      attention_state: 'none',
      current_run_id: null,
      title: `Work ${id}`,
      updated_at: '2026-09-01T00:00:00Z',
    })),
    truncated: false,
  };
}

function detail(id: string): WorkTaskDetailV2 {
  return {
    schema: 'work-graph.task-detail.v2',
    task: {
      ...inbox('space', [id]).items[0],
      brief_markdown: `Brief ${id}`,
      acceptance_criteria: [],
      criterion_digest: `digest-${id}`,
    },
    runs: [],
    steps: [],
    dependencies: [],
    executions: [],
    checkpoints: [],
    handoffs: [],
    evidence: [],
    reviews: [],
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

describe('useWorkOs', () => {
  beforeEach(() => mockedApiGet.mockReset());

  it('loads the active Space inbox, selects its first visible Work, then loads detail', async () => {
    mockedApiGet
      .mockResolvedValueOnce(inbox('alpha', ['alpha-1', 'alpha-2']))
      .mockResolvedValueOnce(detail('alpha-1'));

    const { result } = renderHook(() => useWorkOs({ spaceId: 'space-alpha', lens: 'my_work' }));

    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('alpha-1'));
    expect(result.current.selectedTaskHeadId).toBe('alpha-1');
    expect(mockedApiGet).toHaveBeenNthCalledWith(
      1,
      '/api/work-graph/v2/inbox?lens=my_work',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-alpha' } }),
    );
    expect(mockedApiGet).toHaveBeenNthCalledWith(
      2,
      '/api/work-graph/v2/tasks/alpha-1',
      expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-alpha' } }),
    );
  });

  it('clears the prior selection and ignores a late response after the Space changes', async () => {
    const alpha = deferred<WorkInboxV2>();
    mockedApiGet
      .mockReturnValueOnce(alpha.promise)
      .mockResolvedValueOnce(inbox('beta', ['beta-1']))
      .mockResolvedValueOnce(detail('beta-1'));

    const { result, rerender } = renderHook(
      ({ spaceId }) => useWorkOs({ spaceId, lens: 'my_work' }),
      { initialProps: { spaceId: 'space-alpha' } },
    );

    rerender({ spaceId: 'space-beta' });
    expect(result.current.selectedTaskHeadId).toBeNull();
    expect(result.current.detail).toBeNull();

    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('beta-1'));
    await act(async () => alpha.resolve(inbox('alpha', ['alpha-1'])));

    expect(result.current.inbox?.items[0]?.task_head_id).toBe('beta-1');
    expect(result.current.detail?.task.task_head_id).toBe('beta-1');
  });

  it('keeps stale detail hidden while retrying a failed detail request', async () => {
    mockedApiGet
      .mockResolvedValueOnce(inbox('alpha', ['alpha-1']))
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(detail('alpha-1'));

    const { result } = renderHook(() => useWorkOs({ spaceId: 'space-alpha', lens: 'my_work' }));

    await waitFor(() => expect(result.current.detailError).toBeInstanceOf(Error));
    expect(result.current.detail).toBeNull();

    act(() => result.current.retryDetail());

    expect(result.current.detail).toBeNull();
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('alpha-1'));
    expect(result.current.detailError).toBeNull();
  });
});
