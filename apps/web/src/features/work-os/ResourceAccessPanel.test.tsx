import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from '../../api';
import { ResourceAccessPanel, type ResourceCatalog, type ResourceGrant } from './ResourceAccessPanel';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
const get = vi.mocked(apiGet);
const post = vi.mocked(apiPost);
const catalog: ResourceCatalog = {
  workers: [{ worker_id: 'worker-1', name: 'Build laptop' }], projects: [{ project_id: 'project-1', name: 'Release project' }],
  members: [{ user_id: 'member-1', email: 'member@example.com', role: 'operator' }],
};
const grant: ResourceGrant = { schema: 'resource-access.grant.v1', resource_type: 'worker', resource_id: 'worker-1',
  grant_id: 'grant-1', space_id: 'space-1', user_id: 'member-1', version: 1, state: 'active', capabilities: ['worker.read'], expires_at: null };
let records: ResourceGrant[];
const props = { spaceId: 'space-1', locale: 'en-US' as const, csrfToken: 'csrf', canManage: true, onBack: vi.fn() };
async function openCreate() {
  const add = await screen.findByRole('button', { name: 'Add member access' });
  await waitFor(() => expect(add).toBeEnabled());
  fireEvent.click(add);
  return screen.getByRole('form', { name: 'Confirm member access' });
}

describe('ResourceAccessPanel', () => {
  beforeEach(() => {
    records = [];
    get.mockReset().mockImplementation(async (url) => url === '/api/resource-access/v1/catalog' ? catalog : { items: records });
    post.mockReset().mockImplementation(async (_url, body) => {
      records = [{ ...grant, ...(body as Partial<ResourceGrant>), version: Number((body as { expected_version: number }).expected_version) + 1 }];
      return records[0];
    });
  });

  it('requires explicit member and capability confirmation and sends only the scoped resource command', async () => {
    render(<ResourceAccessPanel {...props} />);
    const form = await openCreate();
    expect(within(form).getByRole('checkbox', { name: 'View machine' })).toBeChecked();
    expect(within(form).getByRole('checkbox', { name: 'Execute on machine' })).not.toBeChecked();
    expect(within(form).getByRole('button', { name: 'Confirm access' })).toBeDisabled();
    fireEvent.click(within(form).getByRole('checkbox', { name: /Grant these permissions/ }));
    fireEvent.click(within(form).getByRole('checkbox', { name: 'Execute on machine' }));
    expect(within(form).getByRole('button', { name: 'Confirm access' })).toBeDisabled();
    fireEvent.click(within(form).getByRole('checkbox', { name: /Grant these permissions/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm access' }));
    await screen.findByRole('article', { name: 'member@example.com' });
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/resource-access/v1/workers/worker-1/grants', {
      mutation_id: expect.any(String), expected_version: 0, user_id: 'member-1', state: 'active', capabilities: ['worker.execute', 'worker.read'], expires_at: null,
    }, 'csrf', expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
  });

  it('limits dedicated worker grants to model inference and machine access', async () => {
    get.mockImplementation(async (url) => url === '/api/resource-access/v1/catalog'
      ? {
        ...catalog,
        workers: [
          { worker_id: 'worker-1', name: 'gcp-host', inference_only: true },
          { worker_id: 'worker-2', name: 'gcp-host', inference_only: true },
        ],
      }
      : { items: records });
    render(<ResourceAccessPanel {...props} />);
    expect(await screen.findByRole('option', { name: 'gcp-host (worker-1)' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'gcp-host (worker-2)' })).toBeInTheDocument();
    const form = await openCreate();
    expect(within(form).queryByRole('checkbox', { name: 'Execute on machine' })).not.toBeInTheDocument();
    expect(within(form).queryByRole('checkbox', { name: 'Read files' })).not.toBeInTheDocument();
    expect(within(form).queryByRole('checkbox', { name: 'Remote screen view (read-only)' })).not.toBeInTheDocument();
    expect(within(form).queryByRole('checkbox', { name: 'Attended remote control' })).not.toBeInTheDocument();
    expect(within(form).queryByRole('checkbox', { name: 'Unattended remote desktop' })).not.toBeInTheDocument();
    fireEvent.click(within(form).getByRole('checkbox', { name: 'Run model inference' }));
    fireEvent.click(within(form).getByRole('checkbox', { name: /Grant these permissions/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm access' }));
    await waitFor(() => expect(post).toHaveBeenCalledExactlyOnceWith(
      '/api/resource-access/v1/workers/worker-1/grants',
      expect.objectContaining({ capabilities: ['worker.infer', 'worker.read'] }), 'csrf', expect.anything(),
    ));
  });

  it('shows an explicit empty-permission state for legacy non-inference grants on an inference-only worker', async () => {
    records = [{ ...grant, capabilities: ['worker.execute'] }];
    get.mockImplementation(async (url) => url === '/api/resource-access/v1/catalog'
      ? { ...catalog, workers: [{ ...catalog.workers[0], inference_only: true }] }
      : { items: records });
    render(<ResourceAccessPanel {...props} />);
    const card = await screen.findByRole('article', { name: 'member@example.com' });
    expect(within(card).getByText('No inference permissions')).toBeInTheDocument();
  });

  it('revokes with a second confirmation and restores the same user with a new version and read-only default', async () => {
    records = [{ ...grant, capabilities: ['worker.read', 'worker.execute'] }];
    render(<ResourceAccessPanel {...props} />);
    let card = await screen.findByRole('article', { name: 'member@example.com' });
    fireEvent.click(within(card).getByRole('button', { name: 'Revoke access' }));
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(within(card).getByRole('button', { name: 'Confirm revocation' }));
    await screen.findByText('Revoked');
    card = screen.getByRole('article', { name: 'member@example.com' });
    fireEvent.click(within(card).getByRole('button', { name: 'Restore access' }));
    const form = screen.getByRole('form', { name: 'Confirm member access' });
    expect(within(form).getByLabelText('Member')).toBeDisabled();
    expect(within(form).getByRole('checkbox', { name: 'Execute on machine' })).not.toBeChecked();
    fireEvent.click(within(form).getByRole('checkbox', { name: /Grant these permissions/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm access' }));
    await screen.findByText('Access granted');
    expect(post.mock.calls[0][1]).toMatchObject({ expected_version: 1, state: 'revoked', user_id: 'member-1' });
    expect(post.mock.calls[1][1]).toMatchObject({ expected_version: 2, state: 'active', user_id: 'member-1', capabilities: ['worker.read'] });
    expect((post.mock.calls[1][1] as { mutation_id: string }).mutation_id).not.toBe((post.mock.calls[0][1] as { mutation_id: string }).mutation_id);
  });

  it('keeps the same command and scope through response loss and refreshes the authoritative grant after replay', async () => {
    post.mockRejectedValueOnce(new TypeError('lost response'));
    const onBusyChange = vi.fn();
    render(<ResourceAccessPanel {...props} onBusyChange={onBusyChange} />);
    const form = await openCreate();
    fireEvent.click(within(form).getByRole('checkbox', { name: /Grant these permissions/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm access' }));
    await screen.findByRole('button', { name: 'Retry same action' });
    expect(screen.getByLabelText('Resource type')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Back to Work' })).toBeDisabled();
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(true));
    const first = post.mock.calls[0];
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await screen.findByText('Access granted');
    expect(post.mock.calls[1]).toEqual(first);
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(get.mock.calls.filter(([url]) => url.endsWith('/workers/worker-1/grants')).length).toBeGreaterThan(1);
  });

  it('hides the catalog after a denied write and never queries it without administrator access', async () => {
    const { rerender } = render(<ResourceAccessPanel {...props} canManage={false} />);
    expect(screen.getByText(/Space administrator access is required/)).toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
    expect(screen.queryByText('Build laptop')).not.toBeInTheDocument();
    rerender(<ResourceAccessPanel {...props} />);
    const form = await openCreate();
    post.mockRejectedValueOnce(new AgentHubApiError({ message: 'Denied', status: 403 }));
    fireEvent.click(within(form).getByRole('checkbox', { name: /Grant these permissions/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm access' }));
    await waitFor(() => expect(screen.queryByLabelText('Member')).not.toBeInTheDocument());
    expect(screen.queryByText('Build laptop')).not.toBeInTheDocument();
  });

  it('offers project actions separately and does not send worker expiry for project grants', async () => {
    render(<ResourceAccessPanel {...props} />);
    await screen.findByRole('option', { name: 'Build laptop' });
    fireEvent.change(screen.getByLabelText('Resource type'), { target: { value: 'project' } });
    const form = await openCreate();
    expect(within(form).getByRole('checkbox', { name: 'View project' })).toBeChecked();
    expect(within(form).getByRole('checkbox', { name: 'Dispatch Work' })).toBeInTheDocument();
    expect(within(form).queryByLabelText('Expires at (optional)')).not.toBeInTheDocument();
    post.mockImplementationOnce(async (_url, body) => {
      records = [{ ...grant, ...(body as Partial<ResourceGrant>), resource_type: 'project', resource_id: 'project-1' }];
      return records[0];
    });
    fireEvent.click(within(form).getByRole('checkbox', { name: /Grant these permissions/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm access' }));
    await screen.findByText('Access granted');
    expect(post.mock.calls[0][0]).toBe('/api/resource-access/v1/projects/project-1/grants');
    expect(post.mock.calls[0][1]).toMatchObject({ capabilities: ['project.read'], expires_at: null });
  });

  it('rejects a grant list from a different space before exposing member data', async () => {
    records = [{ ...grant, space_id: 'other-space' }];
    render(<ResourceAccessPanel {...props} />);
    await screen.findByRole('alert');
    expect(screen.queryByRole('article')).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });

  it('offers native remote assistance capabilities on standard machines', async () => {
    render(<ResourceAccessPanel {...props} />);
    const form = await openCreate();
    fireEvent.click(within(form).getByRole('checkbox', { name: 'Remote screen view (read-only)' }));
    fireEvent.click(within(form).getByRole('checkbox', { name: 'Attended remote control' }));
    fireEvent.click(within(form).getByRole('checkbox', { name: 'Unattended remote desktop' }));
    fireEvent.click(within(form).getByRole('checkbox', { name: /Grant these permissions/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm access' }));
    await screen.findByRole('article', { name: 'member@example.com' });
    expect(post).toHaveBeenCalledExactlyOnceWith(
      '/api/resource-access/v1/workers/worker-1/grants',
      expect.objectContaining({
        capabilities: [
          'worker.read',
          'worker.remote_control',
          'worker.remote_unattended',
          'worker.remote_view',
        ],
      }),
      'csrf',
      expect.anything(),
    );
  });
});
