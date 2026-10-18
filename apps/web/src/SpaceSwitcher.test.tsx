import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SpaceSwitcher, type SpaceSummary } from './SpaceSwitcher';
import { clearActiveSpace, setAuthenticatedSpace } from './api';

const personal: SpaceSummary = { space_id: 'spc-home', name: 'My projects', slug: 'home', mode: 'private', role: 'owner' };
const team: SpaceSummary = { space_id: 'spc-team', name: 'Our team', slug: 'team', mode: 'team', role: 'viewer' };

beforeEach(() => { clearActiveSpace(); setAuthenticatedSpace(personal.space_id); });
afterEach(() => { clearActiveSpace(); vi.unstubAllGlobals(); });

describe('SpaceSwitcher', () => {
  it('offers personal space creation to an authenticated user with no memberships', async () => {
    clearActiveSpace();
    const request = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ space: personal })));
    vi.stubGlobal('fetch', request);
    const onSelect = vi.fn();
    render(<SpaceSwitcher emptyState currentSpace={null} initialSpaces={[]} csrfToken="csrf" locale="en-US" onSelect={onSelect} />);
    fireEvent.click(screen.getByRole('button', { name: 'New space' }));
    fireEvent.change(screen.getByLabelText('Space name'), { target: { value: 'My projects' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create and open' }));
    await waitFor(() => expect(onSelect).toHaveBeenCalledWith(personal.space_id));
    expect(request.mock.calls[0][1]?.headers).not.toHaveProperty('X-AgentHub-Space');
    expect(JSON.parse(String(request.mock.calls[0][1]?.body))).toEqual({ name: 'My projects', mode: 'private' });
  });

  it('loads available spaces and lets the user choose their team', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ items: [personal, team] }))));
    const onSelect = vi.fn();
    render(<SpaceSwitcher currentSpace={personal} csrfToken="csrf" locale="en-US" onSelect={onSelect} />);
    const select = await screen.findByLabelText('Current space');
    fireEvent.change(select, { target: { value: team.space_id } });
    expect(onSelect).toHaveBeenCalledWith(team.space_id);
  });

  it('creates the selected type with CSRF and opens the returned space', async () => {
    const request = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ space: team })));
    vi.stubGlobal('fetch', request);
    const onSelect = vi.fn();
    render(<SpaceSwitcher currentSpace={personal} initialSpaces={[personal]} csrfToken="csrf" locale="en-US" onSelect={onSelect} />);
    fireEvent.click(screen.getByRole('button', { name: 'New space', hidden: true }));
    fireEvent.change(screen.getByLabelText('Space name'), { target: { value: ' Our team ' } });
    fireEvent.change(screen.getByLabelText('Space type'), { target: { value: 'team' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create and open', hidden: true }));
    await waitFor(() => expect(onSelect).toHaveBeenCalledWith(team.space_id));
    expect(request.mock.calls[0][1]).toMatchObject({ method: 'POST', headers: { 'X-AgentHub-Space': 'spc-home', 'X-CSRF-Token': 'csrf' }, body: JSON.stringify({ name: 'Our team', mode: 'team' }) });
  });

  it('hides the selector on an older server without the spaces endpoint', async () => {
    const request = vi.fn(async () => new Response('{}', { status: 404 }));
    vi.stubGlobal('fetch', request);
    const { container } = render(<SpaceSwitcher currentSpace={personal} csrfToken="csrf" locale="en-US" onSelect={vi.fn()} />);
    await waitFor(() => expect(request).toHaveBeenCalledOnce());
    expect(container).toBeEmptyDOMElement();
  });

  it('keeps failed creation visible for retry and does not switch', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 403 })));
    const onSelect = vi.fn();
    render(<SpaceSwitcher currentSpace={personal} initialSpaces={[personal]} csrfToken="csrf" locale="en-US" onSelect={onSelect} />);
    fireEvent.click(screen.getByRole('button', { name: 'New space', hidden: true }));
    fireEvent.change(screen.getByLabelText('Space name'), { target: { value: 'My space' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create and open', hidden: true }));
    expect(await screen.findByText('The space could not be created. Try again.')).toBeInTheDocument();
    expect(onSelect).not.toHaveBeenCalled();
    expect(screen.getByLabelText('Space name')).toHaveValue('My space');
  });
});
