import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { apiGet } from '../../api';
import { ProjectPanel } from './ProjectPanel';

vi.mock('../../api', () => ({ apiGet: vi.fn() }));
const get = vi.mocked(apiGet);

const projects = [
  { project_id: 'p1', name: 'Release', description_markdown: 'Ship the release.', version: 1, graph_version: 2, archived: false },
  { project_id: 'p2', name: 'Archived', description_markdown: '', version: 1, graph_version: 1, archived: true },
];
const graph = {
  schema: 'work-graph.project-graph.v2',
  project: projects[0], graph_version: 2, next_cursor: null, relations: [],
  items: [{ task_head_id: 'work-1', task_id: 'task-1', project_id: 'p1', version: 2, projection_revision: 3,
    lifecycle_state: 'active', execution_state: 'running', review_state: 'not_requested', attention_state: 'none',
    current_run_id: 'run-1', title: 'Run release verification' }],
};

describe('ProjectPanel', () => {
  beforeEach(() => {
    get.mockReset().mockImplementation(async (url) => url === '/api/work-graph/v2/projects' ? { items: projects } : graph);
  });

  it('lists visible projects and opens project Work using the existing graph endpoint', async () => {
    const onOpenWork = vi.fn();
    render(<ProjectPanel spaceId="space-1" locale="en-US" onBack={vi.fn()} onOpenWork={onOpenWork} />);
    expect(await screen.findByRole('heading', { name: 'Projects' })).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: /Release/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Archived/ })).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: /Run release verification/ })).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/api/work-graph/v2/projects/p1/graph?limit=200', expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
    fireEvent.click(screen.getByRole('button', { name: /Run release verification/ }));
    expect(onOpenWork).toHaveBeenCalledWith('work-1', 'p1');
  });

  it('keeps project access failure explicit and retryable', async () => {
    get.mockRejectedValueOnce(new Error('denied'));
    render(<ProjectPanel spaceId="space-1" locale="en-US" onBack={vi.fn()} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Projects could not be loaded');
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  });
});
