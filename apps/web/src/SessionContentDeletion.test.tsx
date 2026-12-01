import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiPost } from './api';
import { SessionContentDeletion } from './SessionContentDeletion';
vi.mock('./api', () => ({ apiPost: vi.fn() }));
const post = vi.mocked(apiPost);
const session = { session_id: 'session-1', title: 'Sensitive session', updated_at: '2026-10-18T12:13:14.123Z' };
const props = { spaceId: 'space-1', userId: 'user-1', csrfToken: 'csrf', locale: 'en-US' as const, session, disabled: false, onBusy: vi.fn(), onDeleted: vi.fn() };
const response = { schema: 'privacy.session-deletion.v1', session_id: session.session_id, deleted_at: '2026-10-18T13:00:00Z', scope: 'agenthub_server' };
function confirm() {
  fireEvent.click(screen.getByRole('button', { name: 'Delete this session’s server content…' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'I understand the server content will be permanently deleted and cannot be restored' }));
  fireEvent.click(screen.getByRole('button', { name: 'Confirm permanent deletion' }));
}
describe('server session content deletion', () => {
  beforeEach(() => { post.mockReset(); props.onBusy.mockReset(); props.onDeleted.mockReset(); });
  it('requires a separate irreversible confirmation and sends the original timestamp', async () => {
    post.mockResolvedValue(response); render(<SessionContentDeletion {...props} />);
    expect(screen.getByText(/Machine files, backups and third-party copies are not deleted/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Delete this session’s server content…' }));
    expect(screen.getByRole('button', { name: 'Confirm permanent deletion' })).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm permanent deletion' }));
    await waitFor(() => expect(props.onDeleted).toHaveBeenCalledWith('session-1'));
    expect(post.mock.calls[0]).toEqual(['/api/privacy/v1/sessions/session-1/delete', { mutation_id: expect.stringMatching(/^delete-session-/), expected_updated_at: session.updated_at }, 'csrf', { headers: { 'X-AgentHub-Space': 'space-1' } }]);
  });
  it('keeps the same mutation and timestamp after an unknown response', async () => {
    post.mockRejectedValueOnce(new TypeError('lost')).mockResolvedValueOnce(response);
    const view = render(<SessionContentDeletion {...props} />); confirm();
    await screen.findByRole('button', { name: 'Retry same deletion request' });
    view.rerender(<SessionContentDeletion {...props} session={{ ...session, updated_at: 'newer' }} />);
    fireEvent.click(screen.getByRole('button', { name: 'Retry same deletion request' }));
    await waitFor(() => expect(props.onDeleted).toHaveBeenCalledOnce());
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });
  it.each([
    ['SESSION_CONTENT_BUSY', 'This session has queued or running jobs. Wait for them to finish before deleting.'],
    ['SESSION_CONTENT_REFERENCED', 'This session is linked to work or task results and cannot be deleted.'],
    ['SESSION_CONTENT_STALE', 'Session content changed. Close settings, refresh the session and confirm again.'],
  ])('explains %s without retrying or reporting deletion', async (code, copy) => {
    post.mockRejectedValue(new AgentHubApiError({ status: 409, code, message: 'conflict' }));
    render(<SessionContentDeletion {...props} />); confirm(); await screen.findByText(copy);
    expect(props.onDeleted).not.toHaveBeenCalled(); expect(post).toHaveBeenCalledOnce();
    expect(screen.queryByRole('button', { name: 'Retry same deletion request' })).not.toBeInTheDocument();
  });
});
