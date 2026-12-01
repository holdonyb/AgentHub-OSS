import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from './api';
import { ExternalConnectionsPanel } from './ExternalConnectionsPanel';

vi.mock('./api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
const get = vi.mocked(apiGet), post = vi.mocked(apiPost);
const grant = { grant_id: 'grant-1', client_id: 'client-1', client_name: 'Research desktop', space_id: 'space-1', space_name: 'Research space',
  projects: { 'project-1': { name: 'Private project', actions: ['project:read', 'task:read'] } }, revoked: false, expires_at: '2030-01-01T00:00:00Z' };
const client = { client_id: 'client-1', name: 'Research desktop', resource: 'https://hub.test/mcp', redirect_uris: ['https://client.test/callback'], allowed_actions: ['project:read'], revoked: false };
const props = { spaceId: 'space-1', userId: 'user-1', canManage: true, csrfToken: 'csrf', locale: 'en-US' as const, onClose: vi.fn() };
let clients: typeof client[];
let grants: typeof grant[];
describe('external connection management', () => {
  beforeEach(() => {
    clients = [client]; grants = [grant];
    get.mockReset().mockImplementation(async (path) => path === '/api/external/clients' ? { items: clients }
      : path === '/api/external/grants' ? { items: grants } : { resource: 'https://hub.test/mcp' });
    post.mockReset(); props.onClose.mockReset();
  });
  async function loaded() { await screen.findByText('Private project'); await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh connections' })).toBeEnabled()); }
  function fillRegistration() {
    fireEvent.change(screen.getByLabelText('Application name'), { target: { value: 'New desktop' } });
    fireEvent.change(screen.getByLabelText('Callback URLs, one per line'), { target: { value: 'https://desktop.test/callback' } });
    fireEvent.click(screen.getByRole('checkbox', { name: 'View authorized projects' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'I checked the application, callbacks and permitted actions' }));
  }
  it('shows account-owned connections without loading the client registry for a non-admin', async () => {
    render(<ExternalConnectionsPanel {...props} canManage={false} />);
    await loaded();
    expect(screen.getByText('Research space')).toBeInTheDocument();
    expect(screen.queryByText('Register an application')).not.toBeInTheDocument();
    expect(get.mock.calls.some(([path]) => path === '/api/external/clients')).toBe(false);
  });
  it('registers only after explicit confirmation and starts with no permissions selected', async () => {
    post.mockResolvedValue({ ...client, client_id: 'new-client' });
    render(<ExternalConnectionsPanel {...props} />);
    await loaded();
    expect(screen.getAllByRole('checkbox').every((checkbox) => !(checkbox as HTMLInputElement).checked)).toBe(true);
    expect(screen.getByRole('button', { name: 'Confirm application registration' })).toBeDisabled();
    fillRegistration();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm application registration' }));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    expect(post.mock.calls[0]).toEqual(['/api/external/clients', { request_key: expect.stringMatching(/^client-/), name: 'New desktop',
      redirect_uris: ['https://desktop.test/callback'], allowed_actions: ['project:read'] }, 'csrf', { headers: { 'X-AgentHub-Space': 'space-1' } }]);
  });
  it('warns that dispatch executes a task and does not silently add read permissions', async () => {
    render(<ExternalConnectionsPanel {...props} />);
    await loaded();
    fireEvent.change(screen.getByLabelText('Application name'), { target: { value: 'New desktop' } });
    fireEvent.change(screen.getByLabelText('Callback URLs, one per line'), { target: { value: 'https://desktop.test/callback' } });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Create and dispatch a read-only task' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'I checked the application, callbacks and permitted actions' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm application registration' }));
    expect(screen.getByText(/Dispatch also requires project/)).toBeInTheDocument();
    expect(screen.getByText(/starts a real task with at most one attempt/)).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'View authorized projects' })).not.toBeChecked();
    expect(post).not.toHaveBeenCalled();
  });
  it('retries an uncertain registration with the same key and full body', async () => {
    post.mockRejectedValueOnce(new TypeError('response lost')).mockResolvedValueOnce({ ...client, client_id: 'new-client' });
    render(<ExternalConnectionsPanel {...props} />);
    await loaded(); fillRegistration();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm application registration' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Retry same action' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });
  it('requires a separate revoke confirmation and reloads the authoritative connection state', async () => {
    post.mockImplementation(async () => { grants = [{ ...grant, revoked: true }]; return { revoked: true }; });
    render(<ExternalConnectionsPanel {...props} canManage={false} />);
    await loaded();
    fireEvent.click(screen.getByRole('button', { name: 'Revoke connection' }));
    expect(post).not.toHaveBeenCalled();
    const confirmation = screen.getByRole('group', { name: 'Confirm revocation' });
    fireEvent.click(within(confirmation).getByRole('button', { name: 'Confirm revocation' }));
    await screen.findByText('Revoked');
    expect(post.mock.calls[0][0]).toBe('/api/external/grants/grant-1/revoke');
  });
  it('hides private connections when a refresh loses authorization', async () => {
    render(<ExternalConnectionsPanel {...props} />);
    await loaded();
    get.mockRejectedValue(new AgentHubApiError({ status: 403, message: 'denied' }));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh connections' }));
    await screen.findByText(/Your sign-in or access has changed/);
    expect(screen.queryByText('Private project')).not.toBeInTheDocument();
    expect(screen.queryByText('Research desktop')).not.toBeInTheDocument();
  });
  it('rejects unencrypted remote or credential-bearing callback URLs', async () => {
    render(<ExternalConnectionsPanel {...props} />);
    await loaded(); fillRegistration();
    fireEvent.change(screen.getByLabelText('Callback URLs, one per line'), { target: { value: 'http://remote.test/callback\nhttps://user:password@remote.test/callback' } });
    fireEvent.click(screen.getByRole('checkbox', { name: 'I checked the application, callbacks and permitted actions' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm application registration' }));
    expect(screen.getByText(/Enter an application name, valid callback URLs/)).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });
});
