import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { AgentGrantV1, AgentProfileV1 } from '@agenthub/protocol';
import { apiGet, apiPatch, apiPost } from '../../api';
import { AgentPoolPanel, type AgentPoolPanelProps } from './AgentPoolPanel';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPatch: vi.fn(), apiPost: vi.fn() }));
const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);
const mockedPatch = vi.mocked(apiPatch);
const profile: AgentProfileV1 = {
  schema: 'orchestration.agent-profile.v1', profile_id: 'personal-1', display_name: 'My Codex',
  owner_type: 'user', owner_user_id: 'user-1', provider: 'codex', worker_selector: { worker_ids: ['worker-1'] },
  capabilities: ['code'], allowed_roles: ['implementer', 'verifier'], max_concurrency: 1, cost_priority: 100, status: 'paused', version: 1,
};
const project = { project_id: 'project-1', name: 'Release', description_markdown: '', version: 1, graph_version: 1, archived: false };
const grant: AgentGrantV1 = {
  schema: 'orchestration.agent-grant.v1', grant_id: 'grant-1', profile_id: 'personal-1',
  scope_type: 'project', project_id: 'project-1', task_head_id: null, allowed_roles: ['implementer'],
  authority_ceiling: 'read_workspace', expires_at: null, state: 'active', version: 1,
};
const props: AgentPoolPanelProps = { spaceId: 'space-1', locale: 'en-US', enabled: true, writable: true };
function configure(items: AgentProfileV1[] = [], grants: AgentGrantV1[] = []) {
  mockedGet.mockImplementation(async (url) => {
    if (url === '/api/orchestration/v1/agent-profiles') return { items };
    if (url === '/api/work-graph/v2/projects') return { items: [project] };
    return { items: grants };
  });
}
async function fillCreate() {
  await waitFor(() => expect(screen.getByRole('button', { name: 'Add Agent' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Add Agent' }));
  const form = screen.getByRole('form', { name: 'Add Agent' });
  fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'My Codex' } });
  fireEvent.change(within(form).getByLabelText('Worker IDs'), { target: { value: 'worker-1' } });
  return form;
}
describe('AgentPoolPanel', () => {
  beforeEach(() => { mockedGet.mockReset(); mockedPost.mockReset(); mockedPatch.mockReset(); configure(); });

  it('creates a paused personal profile without offering team ownership to a viewer', async () => {
    mockedPost.mockResolvedValueOnce(profile);
    render(<AgentPoolPanel {...props} />);
    const form = await fillCreate();
    expect(within(form).queryByRole('option', { name: 'Team Agent' })).not.toBeInTheDocument();
    fireEvent.click(within(form).getByRole('button', { name: 'Create paused' }));
    await screen.findByRole('article', { name: 'My Codex' });
    expect(mockedPost).toHaveBeenCalledWith('/api/orchestration/v1/agent-profiles', expect.objectContaining({ owner_type: 'user', status: 'paused' }), undefined, expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
    expect(screen.queryByRole('form', { name: 'Add Agent' })).not.toBeInTheDocument();
  });

  it('edits an existing role policy and rejects command-like model IDs', async () => {
    configure([profile]);
    mockedPatch.mockResolvedValueOnce({ ...profile, version: 2 });
    render(<AgentPoolPanel {...props} />);
    const card = await screen.findByRole('article', { name: 'My Codex' });
    fireEvent.click(within(card).getByRole('button', { name: 'Edit name and status' }));
    const field = within(card).getByLabelText('Default model');
    fireEvent.change(field, { target: { value: '--profile bad' } });
    fireEvent.click(within(card).getByRole('button', { name: 'Save' }));
    expect(mockedPatch).not.toHaveBeenCalled();
    fireEvent.change(field, { target: { value: 'team-default' } });
    fireEvent.click(within(card).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mockedPatch).toHaveBeenCalledOnce());
    expect(mockedPatch.mock.calls[0][1]).toMatchObject({ expected_version: 1, model_policy: {
      default_model: 'team-default', role_models: {}, fallback_models: [],
    } });
  });

  it('enables a profile through a versioned edit and describes readiness accurately', async () => {
    configure([profile]);
    mockedPatch.mockResolvedValueOnce({ ...profile, display_name: 'Primary Codex', status: 'ready', version: 2 });
    render(<AgentPoolPanel {...props} />);
    const card = await screen.findByRole('article', { name: 'My Codex' });
    fireEvent.click(within(card).getByRole('button', { name: 'Edit name and status' }));
    fireEvent.change(within(card).getByLabelText('Name'), { target: { value: 'Primary Codex' } });
    fireEvent.change(within(card).getByLabelText('Status'), { target: { value: 'ready' } });
    fireEvent.click(within(card).getByRole('button', { name: 'Save' }));
    const updated = await screen.findByRole('article', { name: 'Primary Codex' });
    expect(within(updated).getByText(/Assignment also checks the Worker/)).toBeInTheDocument();
    expect(mockedPatch.mock.calls[0][1]).toEqual(expect.objectContaining({ expected_version: 1, status: 'ready' }));
  });

  it('requires explicit grant scope confirmation and a second click for revocation', async () => {
    configure([profile]);
    mockedPost.mockResolvedValueOnce(grant).mockResolvedValueOnce({ ...grant, state: 'revoked', version: 2 });
    render(<AgentPoolPanel {...props} />);
    const card = await screen.findByRole('article', { name: 'My Codex' });
    fireEvent.click(within(card).getByRole('button', { name: 'Add project access' }));
    const form = within(card).getByRole('form', { name: 'Project access' });
    expect(within(form).getByRole('button', { name: 'Confirm access' })).toBeDisabled();
    fireEvent.click(within(form).getByRole('checkbox', { name: /Allow this Agent/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm access' }));
    await within(card).findByText('Release');
    expect(mockedPost.mock.calls[0][1]).toEqual(expect.objectContaining({ project_id: 'project-1', authority_ceiling: 'read_workspace', allowed_roles: ['implementer'] }));
    fireEvent.click(within(card).getByRole('button', { name: 'Revoke access' }));
    expect(mockedPost).toHaveBeenCalledTimes(1);
    fireEvent.click(within(card).getByRole('button', { name: 'Confirm revocation' }));
    await within(card).findByText('Revoked');
    expect(mockedPost.mock.calls[1][1]).toEqual(expect.objectContaining({ expected_version: 1 }));
  });

  it('retains an uncertain create envelope, locks its draft and recovers with the same request', async () => {
    mockedPost.mockRejectedValueOnce(new TypeError('lost response')).mockResolvedValueOnce(profile);
    const onBusyChange = vi.fn();
    const { unmount } = render(<AgentPoolPanel {...props} onBusyChange={onBusyChange} />);
    const form = await fillCreate();
    fireEvent.click(within(form).getByRole('button', { name: 'Create paused' }));
    await screen.findByRole('button', { name: 'Retry same operation' });
    expect(within(form).getByLabelText('Name')).toBeDisabled();
    expect(within(form).getByLabelText('Name')).toHaveValue('My Codex');
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(true));
    fireEvent.click(screen.getByRole('button', { name: 'Retry same operation' }));
    await screen.findByRole('article', { name: 'My Codex' });
    expect(mockedPost.mock.calls[1]).toEqual(mockedPost.mock.calls[0]);
    expect(screen.queryByRole('form', { name: 'Add Agent' })).not.toBeInTheDocument();
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    unmount();
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });

  it('enforces read-only and team-management affordances and supports returning to Work', async () => {
    const team = { ...profile, profile_id: 'team-1', display_name: 'Team Codex', owner_type: 'space' as const, owner_user_id: null };
    configure([profile, team]);
    const onBack = vi.fn();
    const { rerender } = render(<AgentPoolPanel {...props} onBack={onBack} />);
    const teamCard = await screen.findByRole('article', { name: 'Team Codex' });
    expect(within(teamCard).queryByRole('button', { name: 'Edit name and status' })).not.toBeInTheDocument();
    expect(within(screen.getByRole('article', { name: 'My Codex' })).getByRole('button', { name: 'Edit name and status' })).toBeEnabled();
    rerender(<AgentPoolPanel {...props} writable={false} onBack={onBack} />);
    expect(screen.queryByRole('button', { name: 'Edit name and status' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add Agent' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Refresh Agent Pool' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: 'Back to Work' }));
    expect(onBack).toHaveBeenCalledOnce();
    expect(mockedPost).not.toHaveBeenCalled();
  });

  it('isolates open form state across Space changes and skips requests when disabled', async () => {
    const { rerender } = render(<AgentPoolPanel {...props} />);
    await fillCreate();
    rerender(<AgentPoolPanel {...props} spaceId="space-2" />);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Add Agent' })).toBeEnabled());
    expect(screen.queryByRole('form', { name: 'Add Agent' })).not.toBeInTheDocument();
    mockedGet.mockClear();
    rerender(<AgentPoolPanel {...props} spaceId="space-3" enabled={false} />);
    expect(screen.getByText('Agent Pool is not available in this Space.')).toBeInTheDocument();
    expect(mockedGet).not.toHaveBeenCalled();
  });

  it('keeps revoked access visible without allowing duplicate project grants', async () => {
    configure([profile], [{ ...grant, state: 'revoked' }]);
    render(<AgentPoolPanel {...props} />);
    const card = await screen.findByRole('article', { name: 'My Codex' });
    expect(within(card).getByText('Revoked')).toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: 'Revoke access' })).not.toBeInTheDocument();
    fireEvent.click(within(card).getByRole('button', { name: 'Add project access' }));
    expect(within(card).getByText(/No projects are available/)).toBeInTheDocument();
    expect(within(card).getByRole('button', { name: 'Confirm access' })).toBeDisabled();
  });

  it('restores revoked access only after explicit scope confirmation and starts with read-only authority', async () => {
    configure([profile], [{ ...grant, state: 'revoked', version: 4, authority_ceiling: 'write_workspace' }]);
    mockedPost.mockResolvedValueOnce({ ...grant, state: 'active', version: 5 });
    render(<AgentPoolPanel {...props} />);
    const card = await screen.findByRole('article', { name: 'My Codex' });
    fireEvent.click(within(card).getByRole('button', { name: 'Restore access' }));
    const form = within(card).getByRole('form', { name: 'Restore access' });
    expect(within(form).getByLabelText('Project')).toBeDisabled();
    expect(within(form).getByLabelText('Authority ceiling')).toHaveValue('read_workspace');
    expect(within(form).getByRole('button', { name: 'Confirm restored access' })).toBeDisabled();
    fireEvent.click(within(form).getByRole('checkbox', { name: /Allow this Agent/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm restored access' }));
    await within(card).findByText('Active');
    expect(mockedPost).toHaveBeenCalledExactlyOnceWith('/api/orchestration/v1/agent-grants/grant-1/reauthorize', {
      mutation_id: expect.any(String), expected_version: 4, allowed_roles: ['implementer'],
      authority_ceiling: 'read_workspace', expires_at: null,
    }, undefined, expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
    expect(within(card).queryByRole('form', { name: 'Restore access' })).not.toBeInTheDocument();
  });

  it('preserves the exact restore command after response loss and requires confirmation after permission edits', async () => {
    configure([profile], [{ ...grant, state: 'revoked', version: 2 }]);
    mockedPost.mockRejectedValueOnce(new TypeError('lost response')).mockResolvedValueOnce({ ...grant, state: 'active', version: 3 });
    render(<AgentPoolPanel {...props} />);
    const card = await screen.findByRole('article', { name: 'My Codex' });
    fireEvent.click(within(card).getByRole('button', { name: 'Restore access' }));
    const form = within(card).getByRole('form', { name: 'Restore access' });
    fireEvent.click(within(form).getByRole('checkbox', { name: /Allow this Agent/ }));
    fireEvent.change(within(form).getByLabelText('Authority ceiling'), { target: { value: 'write_workspace' } });
    expect(within(form).getByRole('button', { name: 'Confirm restored access' })).toBeDisabled();
    fireEvent.click(within(form).getByRole('checkbox', { name: /Allow this Agent/ }));
    fireEvent.click(within(form).getByRole('button', { name: 'Confirm restored access' }));
    await screen.findByRole('button', { name: 'Retry same operation' });
    expect(within(form).getByLabelText('Authority ceiling')).toBeDisabled();
    const request = mockedPost.mock.calls[0];
    fireEvent.click(screen.getByRole('button', { name: 'Retry same operation' }));
    // Successful recovery intentionally remounts profile forms to clear locked drafts.
    await screen.findByText('Active');
    expect(mockedPost.mock.calls[1]).toEqual(request);
    expect(request[1]).toMatchObject({ expected_version: 2, authority_ceiling: 'write_workspace' });
  });

  it('shows expired access as history and removes management controls when team permission changes', async () => {
    const team = { ...profile, owner_type: 'space' as const, owner_user_id: null };
    configure([team], [{ ...grant, expires_at: '2000-01-01T00:00:00' }]);
    const { rerender } = render(<AgentPoolPanel {...props} canManageTeam />);
    const card = await screen.findByRole('article', { name: 'My Codex' });
    expect(within(card).getByText(/^Expired/)).toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: 'Revoke access' })).not.toBeInTheDocument();
    fireEvent.click(within(card).getByRole('button', { name: 'Edit name and status' }));
    rerender(<AgentPoolPanel {...props} canManageTeam={false} />);
    expect(within(card).queryByRole('button', { name: 'Save' })).not.toBeInTheDocument();
    expect(mockedPost).not.toHaveBeenCalled();
  });

  it('explains team-wide scheduling and keeps historical team grants read-only even for an admin', async () => {
    const team = { ...profile, owner_type: 'space' as const, owner_user_id: null };
    configure([team], [grant]);
    render(<AgentPoolPanel {...props} canManageTeam />);
    const card = await screen.findByRole('article', { name: 'My Codex' });
    expect(within(card).getByText(/Team Agents are available to the whole Space/)).toBeInTheDocument();
    expect(within(card).getByText('Release')).toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: 'Add project access' })).not.toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: 'Revoke access' })).not.toBeInTheDocument();
    expect(within(card).getByRole('button', { name: 'Edit name and status' })).toBeEnabled();
  });
});
