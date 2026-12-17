import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from '../../api';
import { CreateWorkDialog } from './CreateWorkDialog';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
const get = vi.mocked(apiGet);
const post = vi.mocked(apiPost);
const project = { project_id: 'p1', name: 'AgentHub', description_markdown: '', version: 1, graph_version: 7, archived: false };
const created = { schema: 'work-graph.task-created.v2', task_head_id: 'w1', task_id: 't1', task_revision_id: 'r1', version: 1, graph_version: 8 };

function setup() {
  const onCreated = vi.fn();
  const onClose = vi.fn();
  const view = render(<CreateWorkDialog spaceId="s1" locale="en-US" csrfToken="csrf" onCreated={onCreated} onClose={onClose} />);
  return { ...view, onCreated, onClose };
}
async function fill() {
  await screen.findByRole('option', { name: 'AgentHub' });
  fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Fix notifications' } });
  fireEvent.change(screen.getByLabelText('Objective'), { target: { value: 'One notification per event' } });
  fireEvent.change(screen.getByLabelText('Acceptance criteria'), { target: { value: 'No duplicates\nTests pass' } });
}

describe('CreateWorkDialog', () => {
  beforeEach(() => {
    get.mockReset().mockResolvedValue({ items: [project] });
    post.mockReset().mockResolvedValue(created);
  });

  it('sends only explicit checks and resets the choice when a line changes', async () => {
    const { onCreated } = setup();
    await fill();
    fireEvent.click(screen.getByText(/Automatic checks/));
    fireEvent.change(screen.getByLabelText(/2\. Tests pass/), { target: { value: 'pytest' } });
    fireEvent.change(screen.getByLabelText('Acceptance criteria'), { target: { value: 'No duplicates\nNo secrets' } });
    expect(screen.getByLabelText(/2\. No secrets/)).toHaveValue('');
    fireEvent.change(screen.getByLabelText(/2\. No secrets/), { target: { value: 'sensitive_paths' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(created));
    expect(post.mock.calls[0][1]).toMatchObject({ verification_contract: { 'criterion-2': 'sensitive_paths' } });
  });

  it('wraps keyboard focus inside the dialog in both directions', async () => {
    setup();
    await screen.findByRole('option', { name: 'AgentHub' });
    const first = screen.getByRole('button', { name: 'Close' });
    const last = screen.getByRole('button', { name: 'Create Work' });
    last.focus();
    fireEvent.keyDown(last, { key: 'Tab' });
    expect(first).toHaveFocus();
    fireEvent.keyDown(first, { key: 'Tab', shiftKey: true });
    expect(last).toHaveFocus();
  });

  it('saves a versioned contract without dispatch and reports the created Work', async () => {
    const { onCreated } = setup();
    await fill();
    expect(screen.getByLabelText('Title')).toHaveFocus();
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(created));
    expect(post).toHaveBeenCalledExactlyOnceWith('/api/work-graph/v2/tasks', {
      mutation_id: expect.any(String), expected_version: 7, project_id: 'p1',
      title: 'Fix notifications', brief_markdown: 'One notification per event',
      acceptance_criteria: ['No duplicates', 'Tests pass'],
    }, 'csrf', expect.objectContaining({ headers: { 'X-AgentHub-Space': 's1' } }));
  });

  it('creates a request ID when randomUUID is unavailable on a private HTTP origin', async () => {
    const crypto = globalThis.crypto;
    vi.stubGlobal('crypto', { getRandomValues: crypto.getRandomValues.bind(crypto) });
    try {
      const { onCreated } = setup();
      await fill();
      fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
      await waitFor(() => expect(onCreated).toHaveBeenCalled());
      expect(post.mock.calls[0][1]).toMatchObject({ mutation_id: expect.stringMatching(/^web-create-[a-f0-9]{32}$/) });
    } finally { vi.unstubAllGlobals(); }
  });

  it('retains the exact request and blocks editing until an uncertain save is resolved', async () => {
    post.mockRejectedValueOnce(new Error('network unavailable')).mockResolvedValueOnce(created);
    const { onCreated } = setup();
    await fill();
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    await screen.findByRole('alert');
    expect(screen.getByLabelText('Title')).toBeDisabled();
    expect(screen.getByLabelText('Title')).toHaveValue('Fix notifications');
    fireEvent.click(screen.getByRole('button', { name: 'Retry save' }));
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });

  it('does not submit twice while the request is pending', async () => {
    post.mockImplementation(() => new Promise(() => {}));
    setup();
    await fill();
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    expect(screen.getByRole('button', { name: 'Saving…' })).toBeDisabled();
    fireEvent.submit(screen.getByRole('button', { name: 'Saving…' }).closest('form')!);
    expect(post).toHaveBeenCalledTimes(1);
  });

  it('retains content on a version conflict and requires an explicit retry', async () => {
    post.mockRejectedValueOnce(new AgentHubApiError({ message: 'Changed', status: 409, code: 'WORK_GRAPH_VERSION_CONFLICT' }));
    setup();
    await fill();
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    await screen.findByRole('alert');
    expect(post).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('Title')).toHaveValue('Fix notifications');
    expect(screen.getByLabelText('Title')).not.toBeDisabled();
  });

  it('creates an explicitly named first project before saving the Work', async () => {
    get.mockResolvedValue({ items: [] });
    post.mockResolvedValueOnce({ schema: 'work-graph.project.v2', project_id: 'p-new', version: 1, graph_version: 1 }).mockResolvedValueOnce(created);
    const { onCreated } = setup();
    await screen.findByLabelText('Project name');
    fireEvent.change(screen.getByLabelText('Project name'), { target: { value: 'First project' } });
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'First Work' } });
    fireEvent.change(screen.getByLabelText('Objective'), { target: { value: 'Deliver a fix' } });
    fireEvent.change(screen.getByLabelText('Acceptance criteria'), { target: { value: 'Tests pass' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(post.mock.calls[0][0]).toBe('/api/work-graph/v2/projects');
    expect(post.mock.calls[1][1]).toMatchObject({ project_id: 'p-new', expected_version: 1 });
  });

  it('does not recreate a project when the Work save must be retried', async () => {
    get.mockResolvedValue({ items: [] });
    post.mockResolvedValueOnce({ project_id: 'p-new', version: 1, graph_version: 1 })
      .mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce(created);
    const { onCreated } = setup();
    await screen.findByLabelText('Project name');
    fireEvent.change(screen.getByLabelText('Project name'), { target: { value: 'First project' } });
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'First Work' } });
    fireEvent.change(screen.getByLabelText('Objective'), { target: { value: 'Deliver a fix' } });
    fireEvent.change(screen.getByLabelText('Acceptance criteria'), { target: { value: 'Tests pass' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    await screen.findByRole('alert');
    fireEvent.click(screen.getByRole('button', { name: 'Retry save' }));
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(post.mock.calls.map((call) => call[0])).toEqual(['/api/work-graph/v2/projects', '/api/work-graph/v2/tasks', '/api/work-graph/v2/tasks']);
    expect(post.mock.calls[1]).toEqual(post.mock.calls[2]);
  });

  it('ignores a save response after the dialog unmounts', async () => {
    let resolve!: (value: unknown) => void;
    post.mockImplementation(() => new Promise((r) => { resolve = r; }));
    const { onCreated, unmount } = setup();
    await fill();
    fireEvent.click(screen.getByRole('button', { name: 'Create Work' }));
    unmount();
    await act(async () => resolve(created));
    expect(onCreated).not.toHaveBeenCalled();
  });

  it('distinguishes a project loading failure from an empty project list', async () => {
    get.mockRejectedValue(new Error('offline'));
    setup();
    await screen.findByRole('alert');
    expect(screen.queryByLabelText('Project name')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create Work' })).toBeDisabled();
  });
});
