import { act, renderHook, waitFor } from '@testing-library/react';
import type { WorkInboxStateFilter, WorkInboxV2, WorkTaskDetailV2 } from '@agenthub/protocol';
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
  beforeEach(() => { mockedApiGet.mockReset(); });

  it('freezes selection when an already pending inbox refresh removes the selected Work', async () => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox') ? inbox('alpha', ['a', 'b']) : detail(url.split('/').at(-1)!));
    const { result, rerender } = renderHook(({ frozen }) => useWorkOs({ spaceId: 'alpha', lens: 'my_work', freezeSelection: frozen }), { initialProps: { frozen: false } });
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    const refresh = deferred<WorkInboxV2>();
    mockedApiGet.mockReturnValueOnce(refresh.promise);
    act(() => result.current.retryInbox());
    rerender({ frozen: true });
    await act(async () => refresh.resolve(inbox('alpha', ['b'])));
    expect(result.current.selectedTaskHeadId).toBe('a');
    expect(result.current.detail?.task.task_head_id).toBe('a');
    act(() => result.current.selectWork('b'));
    expect(result.current.selectedTaskHeadId).toBe('a');
    rerender({ frozen: false });
    await waitFor(() => expect(result.current.selectedTaskHeadId).toBe('b'));
    expect(result.current.retainedDetail).toBeNull();
  });

  it.each([401, 403, 404])('hides private detail after a late %i without losing pending-mutation identity', async (status) => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox') ? inbox('alpha', ['a']) : detail('a'));
    const { result, rerender } = renderHook(({ frozen }) => useWorkOs({ spaceId: 'alpha', lens: 'my_work', freezeSelection: frozen }), { initialProps: { frozen: false } });
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    const snapshot = result.current.detail;
    const refresh = deferred<WorkTaskDetailV2>();
    mockedApiGet.mockReturnValueOnce(refresh.promise);
    act(() => result.current.retryDetail());
    rerender({ frozen: true });
    await act(async () => refresh.reject({ status }));
    expect(result.current.detail).toBeNull();
    expect(result.current.selectedTaskHeadId).toBe('a');
    expect(result.current.retainedDetail).toBe(snapshot);
    expect(result.current.detailError).toBeInstanceOf(Error);
    rerender({ frozen: false });
    expect(result.current.retainedDetail).toBeNull();
    expect(result.current.detail).toBeNull();
  });

  it('keeps the original Run identity during a pending mutation and applies the refreshed Run after resolution', async () => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox') ? inbox('alpha', ['a']) : detail('a'));
    const { result, rerender } = renderHook(({ frozen }) => useWorkOs({ spaceId: 'alpha', lens: 'my_work', freezeSelection: frozen }), { initialProps: { frozen: false } });
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    const snapshot = result.current.detail;
    rerender({ frozen: true });
    const changed = detail('a'); changed.task.current_run_id = 'a-new-run';
    mockedApiGet.mockResolvedValueOnce(changed);
    act(() => result.current.retryDetail());
    await waitFor(() => expect(result.current.detailLoading).toBe(false));
    expect(result.current.detail).toBe(snapshot);
    rerender({ frozen: false });
    await waitFor(() => expect(result.current.detail?.task.current_run_id).toBe('a-new-run'));
    expect(result.current.retainedDetail).toBeNull();
  });

  it('can recheck access while frozen without replacing the pending Run context', async () => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox') ? inbox('alpha', ['a']) : detail('a'));
    const { result, rerender } = renderHook(({ frozen }) => useWorkOs({ spaceId: 'alpha', lens: 'my_work', freezeSelection: frozen }), { initialProps: { frozen: false } });
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    const snapshot = result.current.detail;
    rerender({ frozen: true });
    mockedApiGet.mockRejectedValueOnce({ status: 403 });
    act(() => result.current.retryDetail());
    await waitFor(() => expect(result.current.detail).toBeNull());
    const changed = detail('a'); changed.task.current_run_id = 'committed-run';
    mockedApiGet.mockResolvedValueOnce(changed);
    act(() => result.current.retryDetail());
    await waitFor(() => expect(result.current.detailError).toBeNull());
    await waitFor(() => expect(result.current.detail).toBe(snapshot));
    expect(result.current.selectedTaskHeadId).toBe('a');
    rerender({ frozen: false });
    await waitFor(() => expect(result.current.detail?.task.current_run_id).toBe('committed-run'));
  });

  it('clears private inbox/detail on inbox access loss and ignores a late older detail response', async () => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox') ? inbox('alpha', ['a']) : detail('a'));
    const { result, rerender } = renderHook(({ frozen }) => useWorkOs({ spaceId: 'alpha', lens: 'my_work', freezeSelection: frozen }), { initialProps: { frozen: false } });
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    const snapshot = result.current.detail;
    const lateDetail = deferred<WorkTaskDetailV2>();
    mockedApiGet.mockReturnValueOnce(lateDetail.promise);
    act(() => result.current.retryDetail());
    rerender({ frozen: true });
    mockedApiGet.mockRejectedValueOnce({ status: 401 });
    act(() => result.current.retryInbox());
    await waitFor(() => expect(result.current.inboxError).toBeInstanceOf(Error));
    expect(result.current.inbox).toBeNull();
    expect(result.current.detail).toBeNull();
    expect(result.current.retainedDetail).toBe(snapshot);
    await act(async () => lateDetail.resolve(detail('a')));
    expect(result.current.detail).toBeNull();
    expect(result.current.selectedTaskHeadId).toBe('a');
  });

  it('drops retained context on a forced Space change even while frozen', async () => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox') ? inbox('alpha', ['a']) : detail('a'));
    const { result, rerender } = renderHook(({ frozen, spaceId }) => useWorkOs({ spaceId, lens: 'my_work', freezeSelection: frozen }), { initialProps: { frozen: false, spaceId: 'alpha' } });
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    rerender({ frozen: true, spaceId: 'alpha' });
    expect(result.current.retainedDetail?.task.task_head_id).toBe('a');
    const beta = deferred<WorkInboxV2>();
    mockedApiGet.mockReturnValueOnce(beta.promise);
    rerender({ frozen: true, spaceId: 'beta' });
    expect(result.current.detail).toBeNull();
    expect(result.current.retainedDetail).toBeNull();
    expect(result.current.selectedTaskHeadId).toBeNull();
  });

  it('keeps the current detail mounted during refresh and ignores an old refresh after selection changes', async () => {
    const refresh = deferred<WorkTaskDetailV2>();
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox')
      ? inbox('alpha', ['a', 'b']) : detail(url.split('/').at(-1)!));
    const { result } = renderHook(() => useWorkOs({ spaceId: 'alpha', lens: 'my_work' }));
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    mockedApiGet.mockReturnValueOnce(refresh.promise);
    act(() => result.current.retryDetail());
    expect(result.current.detailLoading).toBe(true);
    expect(result.current.detail?.task.task_head_id).toBe('a');
    act(() => result.current.selectWork('b'));
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('b'));
    await act(async () => refresh.resolve(detail('a')));
    expect(result.current.detail?.task.task_head_id).toBe('b');
  });

  it('retains detail on a failed refresh so review notes can survive recovery', async () => {
    mockedApiGet.mockResolvedValueOnce(inbox('alpha', ['a'])).mockResolvedValueOnce(detail('a'));
    const { result } = renderHook(() => useWorkOs({ spaceId: 'alpha', lens: 'my_work' }));
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    mockedApiGet.mockRejectedValueOnce(new Error('offline'));
    act(() => result.current.retryDetail());
    await waitFor(() => expect(result.current.detailError?.message).toBe('offline'));
    expect(result.current.detail?.task.task_head_id).toBe('a');
  });

  it('preserves the current Work during a same-Space inbox refresh', async () => {
    const refreshed = deferred<WorkInboxV2>();
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox')
      ? inbox('alpha', ['a', 'b']) : detail(url.endsWith('/b') ? 'b' : 'a'));
    const { result } = renderHook(() => useWorkOs({ spaceId: 'alpha', lens: 'my_work' }));
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('a'));
    act(() => result.current.selectWork('b'));
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('b'));
    mockedApiGet.mockReturnValueOnce(refreshed.promise);
    act(() => result.current.retryInbox());
    expect(result.current.selectedTaskHeadId).toBe('b');
    expect(result.current.detail?.task.task_head_id).toBe('b');
    await act(async () => refreshed.resolve(inbox('alpha', ['a', 'b'])));
    expect(result.current.selectedTaskHeadId).toBe('b');
  });

  it('selects a newly created Work when returning to My Work even with a truncated inbox', async () => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox')
      ? inbox('alpha', ['a']) : detail(url.split('/').at(-1)!));
    const { result, rerender } = renderHook(
      ({ lens }: { lens: 'my_work' | 'needs_review' }) => useWorkOs({ spaceId: 'alpha', lens }),
      { initialProps: { lens: 'needs_review' } },
    );
    await waitFor(() => expect(result.current.selectedTaskHeadId).toBe('a'));
    act(() => result.current.retryInbox('created'));
    rerender({ lens: 'my_work' });
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('created'));
  });

  it('falls back to the first visible Work when the previous selection disappears', async () => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox')
      ? inbox('alpha', ['a', 'b']) : detail(url.split('/').at(-1)!));
    const { result } = renderHook(() => useWorkOs({ spaceId: 'alpha', lens: 'my_work' }));
    await waitFor(() => expect(result.current.selectedTaskHeadId).toBe('a'));
    act(() => result.current.selectWork('b'));
    await waitFor(() => expect(result.current.detail?.task.task_head_id).toBe('b'));
    mockedApiGet.mockResolvedValueOnce(inbox('alpha', ['a']));
    act(() => result.current.retryInbox());
    await waitFor(() => expect(result.current.selectedTaskHeadId).toBe('a'));
  });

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

  it('sends team search filters and clears the old selection while the filtered queue loads', async () => {
    mockedApiGet.mockImplementation(async (url) => url.includes('/inbox') ? inbox('alpha', ['filtered']) : detail('filtered'));
    const { result, rerender } = renderHook(
      ({ query, state, projectId }: { query: string; state: WorkInboxStateFilter; projectId: string }) => useWorkOs({
        spaceId: 'space-alpha', lens: 'team_queue', query, state, projectId,
      }),
      { initialProps: { query: '', state: 'all' as WorkInboxStateFilter, projectId: '' } },
    );
    await waitFor(() => expect(result.current.selectedTaskHeadId).toBe('filtered'));
    rerender({ query: 'payment', state: 'running', projectId: 'payments' });
    expect(result.current.selectedTaskHeadId).toBeNull();
    await waitFor(() => expect(mockedApiGet.mock.calls.some(([url]) => url ===
      '/api/work-graph/v2/inbox?lens=team_queue&q=payment&state=running&project_id=payments')).toBe(true));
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
