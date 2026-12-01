import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPut } from './api';
import { clearPrivacyRecoveryForUser, PrivacySettingsPanel } from './PrivacySettingsPanel';

vi.mock('./api', () => ({ apiGet: vi.fn(), apiPut: vi.fn(), apiPost: vi.fn() }));
const get = vi.mocked(apiGet), put = vi.mocked(apiPut);
const initial = () => ({ user: { allow_model_send: false, version: 0 },
  projects: [{ project_id: 'project-1', name: 'Managed project', can_manage: true, allow_model_send: false, version: 0 },
    { project_id: 'project-2', name: 'Viewed project', can_manage: false, allow_model_send: false, version: 0 }],
  sessions: [{ session_id: 'session-1', title: 'Sensitive session', allow_model_send: true, version: 0 }] });
const props = { spaceId: 'space-1', userId: 'user-1', csrfToken: 'csrf', locale: 'en-US' as const, canManage: false, onSessionDeleted: vi.fn(), onClose: vi.fn() };
let policies: ReturnType<typeof initial>;
const userCheckbox = () => screen.getByRole('checkbox', { name: 'Allow my voice assistant to use session history' });
describe('privacy settings', () => {
  beforeEach(() => {
    sessionStorage.clear(); policies = initial();
    get.mockReset().mockImplementation(async () => policies); put.mockReset();
    props.onClose.mockReset(); props.onSessionDeleted.mockReset();
  });
  async function loaded() { await screen.findByText('Managed project'); await waitFor(() => expect(userCheckbox()).toBeEnabled()); }
  it('shows conservative defaults, reverse exclusion and accurate model scope', async () => {
    render(<PrivacySettingsPanel {...props} />); await loaded();
    expect(userCheckbox()).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Managed project' })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Viewed project' })).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: 'Sensitive session' })).not.toBeChecked();
    expect(screen.getByText(/Your current spoken instruction is still sent/)).toBeInTheDocument();
    expect(screen.getByText(/Unbound sessions send no history/)).toBeInTheDocument();
    expect(screen.queryByText('Delete server session content')).not.toBeInTheDocument();
    expect(put).not.toHaveBeenCalled();
  });
  it('writes only an explicitly selected account policy with its current version and Space', async () => {
    put.mockImplementation(async () => { policies = { ...policies, user: { allow_model_send: true, version: 1 } }; return policies.user; });
    render(<PrivacySettingsPanel {...props} />); await loaded(); fireEvent.click(userCheckbox());
    await waitFor(() => expect(userCheckbox()).toBeChecked());
    expect(put).toHaveBeenCalledOnce();
    expect(put).toHaveBeenCalledWith('/api/privacy/v1/model-context/user', { expected_version: 0, allow_model_send: true }, 'csrf', { headers: { 'X-AgentHub-Space': 'space-1' } });
    expect(screen.getByRole('checkbox', { name: 'Managed project' })).not.toBeChecked();
  });
  it('checking a sensitive session sends allow_model_send false', async () => {
    put.mockImplementation(async () => { policies = { ...policies, sessions: [{ ...policies.sessions[0], allow_model_send: false, version: 1 }] }; return policies.sessions[0]; });
    render(<PrivacySettingsPanel {...props} />); await loaded();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Sensitive session' }));
    await waitFor(() => expect(put).toHaveBeenCalledOnce());
    expect(put.mock.calls[0].slice(0, 2)).toEqual(['/api/privacy/v1/model-context/sessions/session-1', { expected_version: 0, allow_model_send: false }]);
    await waitFor(() => expect(screen.getByRole('checkbox', { name: 'Sensitive session' })).toBeChecked());
  });
  it('reloads a stale version without automatically repeating the attempted change', async () => {
    put.mockImplementation(async () => { policies = { ...policies, user: { allow_model_send: false, version: 2 } }; throw new AgentHubApiError({ status: 409, message: 'changed' }); });
    render(<PrivacySettingsPanel {...props} />); await loaded(); fireEvent.click(userCheckbox());
    await screen.findByText('Settings changed. Review the current settings before continuing.');
    await waitFor(() => expect(userCheckbox()).toBeEnabled());
    expect(userCheckbox()).not.toBeChecked(); expect(put).toHaveBeenCalledOnce();
  });
  it('persists only recovery metadata and fences an unknown request only on explicit action', async () => {
    put.mockRejectedValueOnce(new TypeError('response lost')).mockImplementationOnce(async () => { policies = { ...policies, user: { allow_model_send: false, version: 1 } }; return policies.user; });
    render(<PrivacySettingsPanel {...props} />); await loaded(); fireEvent.click(userCheckbox());
    const stop = await screen.findByRole('button', { name: 'End wait and keep current setting' });
    await waitFor(() => expect(stop).toBeEnabled());
    expect(userCheckbox()).toBeDisabled(); expect(put).toHaveBeenCalledOnce();
    const record = JSON.parse(sessionStorage.getItem('agenthub.privacy-pending.v1')!);
    expect(record).toEqual([{ userId: 'user-1', spaceId: 'space-1', kind: 'user', id: 'user-1', expectedVersion: 0 }]);
    expect(JSON.stringify(record)).not.toMatch(/allow_model_send|csrf|Sensitive/);
    fireEvent.click(stop);
    await waitFor(() => expect(userCheckbox()).toBeEnabled());
    expect(put.mock.calls[1][1]).toEqual({ expected_version: 0, allow_model_send: false });
    expect(userCheckbox()).not.toBeChecked();
    expect(JSON.parse(sessionStorage.getItem('agenthub.privacy-pending.v1')!)).toEqual([]);
  });
  it('recovers after remount from newer server state and isolates account metadata', async () => {
    sessionStorage.setItem('agenthub.privacy-pending.v1', JSON.stringify([
      { userId: 'user-2', spaceId: 'space-1', kind: 'user', id: 'user-2', expectedVersion: 0 },
      { userId: 'user-1', spaceId: 'space-1', kind: 'user', id: 'user-1', expectedVersion: 0 },
    ]));
    policies.user = { allow_model_send: true, version: 1 };
    render(<PrivacySettingsPanel {...props} />); await loaded();
    expect(userCheckbox()).toBeChecked(); expect(put).not.toHaveBeenCalled();
    expect(JSON.parse(sessionStorage.getItem('agenthub.privacy-pending.v1')!)).toEqual([expect.objectContaining({ userId: 'user-2' })]);
    clearPrivacyRecoveryForUser('user-2'); expect(JSON.parse(sessionStorage.getItem('agenthub.privacy-pending.v1')!)).toEqual([]);
  });
  it('removes private project and session titles when access is lost', async () => {
    render(<PrivacySettingsPanel {...props} />); await loaded();
    get.mockRejectedValue(new AgentHubApiError({ status: 403, message: 'denied' }));
    fireEvent.click(screen.getByRole('button', { name: 'Reload settings' }));
    await screen.findByText(/Your sign-in or access has changed/);
    expect(screen.queryByText('Managed project')).not.toBeInTheDocument();
    expect(screen.queryByText('Sensitive session')).not.toBeInTheDocument();
  });
});
