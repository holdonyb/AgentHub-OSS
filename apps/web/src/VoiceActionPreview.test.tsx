import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiPost } from './api';
import { useVoiceActions, VoiceActionPreviewDialog } from './VoiceActionPreview';

vi.mock('./api', () => ({ apiPost: vi.fn() }));
const post = vi.mocked(apiPost);
const spoken = vi.fn();
const committed = vi.fn();
const result = (body: Record<string, unknown>) => ({
  schema: 'voice-actions.preview.v1', preview_id: 'preview-1', context_id: body.context_id,
  target_revision: body.target_revision,
  target: { space_id: 'space-1', space_name: 'Team space', worker_id: 'worker-1', worker_name: 'Dev machine',
    project_id: 'project-1', project_name: 'Release project', session_id: body.session_id, session_title: 'Selected session' },
  actions: [{ name: 'send_session_input', session_id: body.session_id, prompt: 'PRIVATE voice instruction', reply_mode: 'direct' }],
  requires_confirmation: true, confirmation_token: 'private-confirmation-token', expires_at: new Date(Date.now() + 300000).toISOString(), spoken_text: 'Check and confirm.',
});
function Harness({ sessionId = 'session-1', userId = 'user-1' }: { sessionId?: string; userId?: string }) {
  const voice = useVoiceActions({ spaceId: 'space-1', sessionId, userId, csrfToken: 'csrf', onSpoken: spoken, onCommitted: committed });
  return <><button onClick={() => { void voice.requestPreview('Say this'); }}>Prepare voice</button><VoiceActionPreviewDialog voice={voice} locale="en-US" /></>;
}
describe('confirmed voice actions', () => {
  beforeEach(() => {
    spoken.mockReset(); committed.mockReset(); post.mockReset();
    post.mockImplementation(async (path, body) => path.endsWith('/previews') ? result(body as Record<string, unknown>)
      : path.endsWith('/invalidate') ? {} : { schema: 'voice-actions.commit.v1', preview_id: 'preview-1',
        mutation_id: (body as Record<string, unknown>).mutation_id, status: 'queued', spoken_text: 'Queued for the session.' });
  });
  async function prepare() {
    fireEvent.click(screen.getByText('Prepare voice'));
    await screen.findByRole('button', { name: 'Confirm and submit' });
  }
  it('shows the exact target and content without writing before explicit confirmation', async () => {
    render(<Harness />);
    await prepare();
    expect(screen.getByText('Dev machine')).toBeInTheDocument();
    expect(screen.getByText('Release project')).toBeInTheDocument();
    expect(screen.getByText('Selected session')).toBeInTheDocument();
    expect(screen.getByText('PRIVATE voice instruction')).toBeInTheDocument();
    expect(post).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm and submit' }));
    await waitFor(() => expect(committed).toHaveBeenCalledOnce());
    expect(post.mock.calls[1][1]).toEqual({ mutation_id: expect.stringMatching(/^voice-commit-/),
      context_id: expect.any(String), target_revision: 1, confirmation_token: 'private-confirmation-token' });
    expect(spoken).toHaveBeenLastCalledWith('Queued for the session.');
  });
  it('retains the exact commit body after a lost response and permits no second action', async () => {
    render(<Harness />);
    await prepare();
    post.mockRejectedValueOnce(new TypeError('response lost'));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm and submit' }));
    await screen.findByRole('button', { name: 'Retry same action' });
    expect(screen.queryByRole('button', { name: 'Close' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByText('Prepare voice'));
    expect(post).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await waitFor(() => expect(committed).toHaveBeenCalledOnce());
    expect(post.mock.calls[2]).toEqual(post.mock.calls[1]);
  });
  it('clears old confirmation on target changes and invalidates it on the server', async () => {
    const view = render(<Harness />);
    await prepare();
    view.rerender(<Harness sessionId="session-2" />);
    await waitFor(() => expect(post.mock.calls.some(([path]) => path.endsWith('/invalidate'))).toBe(true));
    expect(screen.queryByText('PRIVATE voice instruction')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Confirm and submit' })).not.toBeInTheDocument();
    await prepare();
    expect(post.mock.calls.at(-1)?.[1]).toMatchObject({ session_id: 'session-2', target_revision: 2 });
  });
  it('ignores a late preview after target changes', async () => {
    let finish: (value: unknown) => void = () => undefined;
    post.mockImplementationOnce((_path, body) => new Promise((resolve) => { finish = () => resolve(result(body as Record<string, unknown>)); }));
    const view = render(<Harness />);
    fireEvent.click(screen.getByText('Prepare voice'));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    view.rerender(<Harness sessionId="session-2" />);
    await act(async () => { finish({}); });
    expect(screen.queryByText('PRIVATE voice instruction')).not.toBeInTheDocument();
    expect(spoken).not.toHaveBeenCalled();
  });
  it('hides private preview content after a denied unknown retry', async () => {
    render(<Harness />);
    await prepare();
    post.mockRejectedValueOnce(new TypeError('response lost'));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm and submit' }));
    const retry = await screen.findByRole('button', { name: 'Retry same action' });
    post.mockRejectedValueOnce(new AgentHubApiError({ status: 403, message: 'denied' }));
    fireEvent.click(retry);
    await screen.findByText(/Access could not be confirmed/);
    expect(screen.queryByText('PRIVATE voice instruction')).not.toBeInTheDocument();
    expect(screen.queryByText('Dev machine')).not.toBeInTheDocument();
    expect(committed).not.toHaveBeenCalled();
  });
  it('does not offer confirmation for read-only plans', async () => {
    post.mockImplementationOnce(async (_path, body) => ({ ...result(body as Record<string, unknown>),
      requires_confirmation: false, confirmation_token: null,
      actions: [{ name: 'read_session_state', session_id: 'session-1' }], spoken_text: 'Session is ready.' }));
    render(<Harness />);
    fireEvent.click(screen.getByText('Prepare voice'));
    await screen.findByText('Session is ready.');
    expect(screen.queryByRole('button', { name: 'Confirm and submit' })).not.toBeInTheDocument();
    expect(post).toHaveBeenCalledOnce();
  });
  it('never submits an expired preview', async () => {
    post.mockImplementationOnce(async (_path, body) => ({ ...result(body as Record<string, unknown>), expires_at: new Date(Date.now() - 1000).toISOString() }));
    render(<Harness />);
    await prepare();
    expect(screen.getByRole('button', { name: 'Confirm and submit' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm and submit' }));
    expect(post).toHaveBeenCalledOnce();
  });
});
