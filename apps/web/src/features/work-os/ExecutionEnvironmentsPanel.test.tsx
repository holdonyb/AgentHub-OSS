import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet, apiPost } from '../../api';
import { ExecutionEnvironmentsPanel, type ExecutionEnvironments } from './ExecutionEnvironmentsPanel';

vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
const get = vi.mocked(apiGet);
const post = vi.mocked(apiPost);
const projects = [{ project_id: 'p1', name: 'Release', archived: false }, { project_id: 'p2', name: 'Other project', archived: false }];
const environment = { session_id: 'session-1', title: 'Project Codex', worker_id: 'worker-1', worker_name: 'My laptop', backend: 'codex',
  workspace_root: 'C:/Projects/release', ready: false, reason: 'workspace_missing', binding_id: null, runtime_id: null };
let payload: ExecutionEnvironments;
const result = { schema: 'work-graph.execution-preparation.v1', job_id: 'prepare-1', status: 'queued', session_id: 'session-1', worker_id: 'worker-1' };
const props = { spaceId: 'space-1', locale: 'en-US' as const, csrfToken: 'csrf', writable: true, onBack: vi.fn() };
async function loaded() {
  await screen.findByRole('heading', { name: 'Project Codex' });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Prepare environment' })).toBeEnabled());
}

describe('ExecutionEnvironmentsPanel', () => {
  beforeEach(() => {
    payload = { schema: 'work-graph.execution-environments.v1', items: [{ ...environment }], pending_jobs: [] };
    get.mockReset().mockImplementation(async (url) => url === '/api/work-graph/v2/projects' ? { items: projects } : payload);
    post.mockReset().mockResolvedValue(result);
  });

  it('loads scoped projects and discovered sessions while keeping the observed directory read-only', async () => {
    render(<ExecutionEnvironmentsPanel {...props} initialProjectId="p2" />);
    await loaded();
    expect(screen.getByLabelText('Project')).toHaveValue('p2');
    expect(screen.getByText('C:/Projects/release')).toBeInTheDocument();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/api/work-graph/v2/projects/p2/execution-environments', expect.objectContaining({
      signal: expect.any(AbortSignal), headers: { 'X-AgentHub-Space': 'space-1' },
    }));
    expect(post).not.toHaveBeenCalled();
  });

  it('submits only session identity and replays the exact preparation request after response loss', async () => {
    post.mockRejectedValueOnce(new TypeError('response lost')).mockResolvedValueOnce(result);
    const onBusyChange = vi.fn();
    render(<ExecutionEnvironmentsPanel {...props} onBusyChange={onBusyChange} />);
    await loaded();
    fireEvent.click(screen.getByRole('button', { name: 'Prepare environment' }));
    await screen.findByRole('button', { name: 'Retry same action' });
    expect(screen.getByLabelText('Project')).toBeDisabled();
    expect(screen.getByLabelText('Execution session')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Back to Work' })).toBeDisabled();
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(true));
    const request = post.mock.calls[0];
    expect(request).toEqual(['/api/work-graph/v2/projects/p1/execution-environments/prepare', {
      mutation_id: expect.stringMatching(/^web-environment-/), session_id: 'session-1',
    }, 'csrf', expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } })]);
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await screen.findByText('Waiting for Worker');
    expect(post.mock.calls[1]).toEqual(request);
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(screen.getByRole('button', { name: 'Preparing…' })).toBeDisabled();
  });

  it('waits for server readiness after completion and then links to Agent configuration', async () => {
    const onOpenAgentPool = vi.fn();
    post.mockResolvedValueOnce({ ...result, status: 'succeeded' });
    render(<ExecutionEnvironmentsPanel {...props} onOpenAgentPool={onOpenAgentPool} />);
    await loaded();
    fireEvent.click(screen.getByRole('button', { name: 'Prepare environment' }));
    await screen.findByText('Environment checks completed');
    expect(screen.queryByText('Environment ready')).not.toBeInTheDocument();
    payload = { ...payload, items: [{ ...environment, ready: true, reason: null, binding_id: 'binding-1', runtime_id: 'runtime-1' }] };
    await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh environments' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Refresh environments' }));
    await screen.findByText('Environment ready');
    fireEvent.click(screen.getByRole('button', { name: 'Configure Agent access' }));
    expect(onOpenAgentPool).toHaveBeenCalledOnce();
    expect(post).toHaveBeenCalledOnce();
  });

  it('hides private environment details after a denied unknown retry and requires a successful refresh', async () => {
    post.mockRejectedValueOnce(new TypeError('lost response'))
      .mockRejectedValueOnce(new AgentHubApiError({ message: 'Denied', status: 403 }))
      .mockResolvedValueOnce(result);
    render(<ExecutionEnvironmentsPanel {...props} />);
    await loaded();
    fireEvent.click(screen.getByRole('button', { name: 'Prepare environment' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Retry same action' }));
    await waitFor(() => expect(screen.queryByText('C:/Projects/release')).not.toBeInTheDocument());
    expect(screen.getByRole('button', { name: 'Retry same action' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh environments' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry same action' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Retry same action' }));
    await screen.findByText('Waiting for Worker');
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
    expect(post.mock.calls[2]).toEqual(post.mock.calls[0]);
  });

  it('does not offer preparation in read-only mode or claim an empty environment is ready', async () => {
    payload = { ...payload, items: [] };
    render(<ExecutionEnvironmentsPanel {...props} writable={false} />);
    await screen.findByText(/No sessions were found/);
    expect(screen.getByText(/Ask a project administrator/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Prepare environment' })).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });

  it('ignores a preparation result arriving after the space changes', async () => {
    let resolve!: (value: unknown) => void;
    post.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    const { rerender } = render(<ExecutionEnvironmentsPanel {...props} />);
    await loaded();
    fireEvent.click(screen.getByRole('button', { name: 'Prepare environment' }));
    rerender(<ExecutionEnvironmentsPanel {...props} spaceId="space-2" />);
    await loaded();
    await act(async () => { resolve(result); });
    expect(screen.queryByText('Waiting for Worker')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Prepare environment' })).toBeEnabled();
  });
});
