import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { captureInviteToken, InviteAccept } from './InviteAccept';
import { clearActiveSpace, clearLocalSignOut, getStoredSpaceId, setAuthenticatedSpace } from './api';

beforeEach(() => {
  clearActiveSpace();
  clearLocalSignOut();
  localStorage.setItem('agenthub.locale', 'en-US');
});
afterEach(() => {
  clearActiveSpace();
  clearLocalSignOut();
  localStorage.clear();
  delete window.AgentHubAndroid;
  window.history.replaceState({}, '', '/');
  vi.unstubAllGlobals();
});

describe('InviteAccept', () => {
  it('captures the invitation only in memory and removes URL query and hash', () => {
    window.history.replaceState({}, '', '/invite?token=private-invitation#extra');
    expect(captureInviteToken()).toBe('private-invitation');
    expect(window.location.search).toBe('');
    expect(window.location.hash).toBe('');
    expect(sessionStorage.length).toBe(0);
  });

  it('accepts fragment invitations without putting the token in the server request URL', () => {
    window.history.replaceState({}, '', '/invite#token=private-fragment');
    expect(window.location.search).toBe('');
    expect(captureInviteToken()).toBe('private-fragment');
    expect(window.location.href).not.toContain('private-fragment');
  });

  it('joins the invited space without carrying the previous account selection', async () => {
    setAuthenticatedSpace('old-account-space');
    const request = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ space: { space_id: 'invited-space' } })));
    vi.stubGlobal('fetch', request);
    const navigate = vi.fn();
    render(<InviteAccept token="private-invitation" navigate={navigate} />);
    fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'member@example.test' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'Synthetic Password 2026!' } });
    fireEvent.click(screen.getByRole('button', { name: 'Join space' }));
    await waitFor(() => expect(navigate).toHaveBeenCalledOnce());
    expect(getStoredSpaceId()).toBe('invited-space');
    expect(request.mock.calls[0][0]).toBe('/api/invites/accept');
    expect(request.mock.calls[0][1]?.headers).not.toHaveProperty('X-AgentHub-Space');
    expect(JSON.parse(String(request.mock.calls[0][1]?.body))).toEqual({ invite_token: 'private-invitation', email: 'member@example.test', password: 'Synthetic Password 2026!' });
    expect(screen.queryByDisplayValue('Synthetic Password 2026!')).not.toBeInTheDocument();
  });

  it.each([
    ['BAD_CREDENTIALS', 401, 'Use the current password for this account.'],
    ['INVITE_INVALID', 400, 'This invitation has expired or was already used. Ask the sender for a new link.'],
    ['INVITE_EMAIL_MISMATCH', 400, 'Enter the email address this invitation was sent to.'],
  ])('explains %s without exposing raw error data', async (code, status, message) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: { code, message: 'private raw server data' } }), { status: status as number })));
    const navigate = vi.fn();
    render(<InviteAccept token="private-invitation" navigate={navigate} />);
    fireEvent.submit(screen.getByRole('button', { name: 'Join space' }).closest('form')!);
    expect(await screen.findByRole('alert')).toHaveTextContent(message as string);
    expect(screen.queryByText('private raw server data')).not.toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });

  it('requires reopening the invitation after its in-memory token is lost', () => {
    render(<InviteAccept token={null} />);
    expect(screen.getByRole('alert')).toHaveTextContent('Open the complete invitation link again.');
    expect(screen.queryByRole('button', { name: 'Join space' })).not.toBeInTheDocument();
  });

  it('keeps the old Android bridge from accepting a space it cannot select', () => {
    window.AgentHubAndroid = {};
    render(<InviteAccept token="private-invitation" />);
    expect(screen.getByRole('alert')).toHaveTextContent('Open the original invitation link in a browser.');
    expect(screen.queryByRole('button', { name: 'Join space' })).not.toBeInTheDocument();
  });
});
