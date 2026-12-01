import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from '../../api';
import { getRecoverableMutations, setAuthenticatedUser } from '../../mutationRecovery';
import { MutationRecoveryNotice, useMutationRecovery } from './MutationRecoveryNotice';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
const get = vi.mocked(apiGet);
const post = vi.mocked(apiPost);
const record = { userId: 'user-1', spaceId: 'space-1', mutationId: 'restore-1', path: '/api/work-graph/v2/tasks/private-work/execution-plan', createdAt: 1, uncertain: true };
const status = { schema: 'work-graph.mutation-status.v1', mutation_id: 'restore-1', status: 'committed' };
function Harness({ spaceId = 'space-1' }: { spaceId?: string }) {
  const recovery = useMutationRecovery(spaceId, 'csrf');
  return recovery.pending ? <MutationRecoveryNotice recovery={recovery} locale="en-US" /> : <p>Recovered revision {recovery.confirmedRevision}</p>;
}

describe('mutation recovery notice', () => {
  beforeEach(() => {
    sessionStorage.setItem('agenthub.work-mutations.v1', JSON.stringify([record]));
    setAuthenticatedUser('user-1');
    get.mockReset().mockResolvedValue(status);
    post.mockReset();
  });
  afterEach(() => { setAuthenticatedUser(null, true); sessionStorage.clear(); });

  it('queries committed receipts in the current space, clears metadata and triggers refresh without replaying', async () => {
    render(<Harness />);
    await screen.findByText('Recovered revision 1');
    expect(get).toHaveBeenCalledExactlyOnceWith('/api/work-graph/v2/mutations/restore-1/status', expect.objectContaining({
      headers: { 'X-AgentHub-Space': 'space-1' }, signal: expect.any(AbortSignal),
    }));
    expect(getRecoverableMutations('space-1')).toEqual([]);
    expect(post).not.toHaveBeenCalled();
  });

  it('keeps an unconfirmed operation blocked and only checks again when asked', async () => {
    get.mockResolvedValueOnce({ ...status, status: 'unconfirmed' }).mockResolvedValueOnce(status);
    render(<Harness />);
    const check = await screen.findByRole('button', { name: 'Check operation result again' });
    await waitFor(() => expect(check).toBeEnabled());
    expect(screen.getByText(/This does not mean the operation failed/)).toBeInTheDocument();
    expect(getRecoverableMutations('space-1')).toHaveLength(1);
    expect(get).toHaveBeenCalledOnce();
    fireEvent.click(check);
    await screen.findByText('Recovered revision 1');
    expect(get).toHaveBeenCalledTimes(2);
    expect(post).not.toHaveBeenCalled();
  });

  it('retains metadata after denied reads without displaying private route identifiers', async () => {
    get.mockRejectedValueOnce(new AgentHubApiError({ status: 403, message: 'Denied' }));
    const { container } = render(<Harness />);
    await screen.findByRole('alert');
    expect(getRecoverableMutations('space-1')).toHaveLength(1);
    expect(container).not.toHaveTextContent('private-work');
    expect(container).not.toHaveTextContent('restore-1');
    expect(post).not.toHaveBeenCalled();
  });

  it('does not expose or query another account’s stored operations', async () => {
    setAuthenticatedUser('user-2');
    render(<Harness />);
    expect(screen.getByText('Recovered revision 0')).toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });

  it('does not clear a receipt when the response names another mutation', async () => {
    get.mockResolvedValueOnce({ ...status, mutation_id: 'other-mutation' });
    render(<Harness />);
    await screen.findByRole('alert');
    expect(getRecoverableMutations('space-1')).toHaveLength(1);
  });

  it('ignores a committed response arriving after changing spaces', async () => {
    let resolve!: (value: unknown) => void;
    get.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    const { rerender } = render(<Harness />);
    rerender(<Harness spaceId="space-2" />);
    await act(async () => { resolve(status); });
    expect(getRecoverableMutations('space-1')).toHaveLength(1);
    expect(screen.getByText('Recovered revision 0')).toBeInTheDocument();
  });

  it.each(['abandoned', 'committed'] as const)('stops waiting only after the server confirms %s', async (outcome) => {
    get.mockResolvedValueOnce({ ...status, status: 'unconfirmed' });
    post.mockResolvedValueOnce({ ...status, status: outcome });
    render(<Harness />);
    const stop = await screen.findByRole('button', { name: 'Stop waiting for this request' });
    await waitFor(() => expect(stop).toBeEnabled());
    expect(screen.getByText(/completed actions will remain in effect/)).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(stop);
    await screen.findByText('Recovered revision 1');
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/work-graph/v2/mutations/restore-1/abandon', {}, 'csrf', expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
    expect(getRecoverableMutations('space-1')).toEqual([]);
  });

  it.each(['denied', 'unknown'] as const)('keeps recovery blocked when stopping the request is %s', async (failure) => {
    get.mockResolvedValueOnce({ ...status, status: 'unconfirmed' });
    post.mockRejectedValueOnce(failure === 'denied' ? new AgentHubApiError({ status: 403, message: 'Denied' }) : new TypeError('lost response'));
    render(<Harness />);
    const stop = await screen.findByRole('button', { name: 'Stop waiting for this request' });
    await waitFor(() => expect(stop).toBeEnabled());
    fireEvent.click(stop);
    await screen.findByRole('alert');
    expect(getRecoverableMutations('space-1')).toHaveLength(1);
    expect(screen.getByRole('heading', { name: 'Confirm the previous operation' })).toBeInTheDocument();
  });

  it('recovers a previously abandoned request using a read without another write', async () => {
    get.mockResolvedValueOnce({ ...status, status: 'abandoned' });
    render(<Harness />);
    await screen.findByText('Recovered revision 1');
    expect(post).not.toHaveBeenCalled();
  });
});
