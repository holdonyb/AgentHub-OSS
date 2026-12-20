import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { apiGet } from '../../api';
import { KnowledgePanel } from './KnowledgePanel';

vi.mock('../../api', () => ({ apiGet: vi.fn() }));
const get = vi.mocked(apiGet);

const skill = {
  skill_id: 'skill-1', name: 'Release checks', project_id: 'project-1',
  active_revision: 2, latest_revision: 3, version: 3, archived: false,
  updated_at: '2026-12-18T08:00:00Z',
};

describe('KnowledgePanel', () => {
  beforeEach(() => {
    get.mockReset().mockImplementation(async (url) => url === '/api/team/skills'
      ? { items: [skill] }
      : { ...skill, content: 'Run the release checks before handoff.', sha256: 'a'.repeat(64), revisions: [{ revision: 2, sha256: 'b'.repeat(64), created_at: skill.updated_at }] });
  });

  it('reads the existing versioned team skill catalog and detail', async () => {
    render(<KnowledgePanel spaceId="space-1" locale="en-US" onBack={vi.fn()} />);
    expect(await screen.findByRole('heading', { name: 'Team knowledge' })).toBeInTheDocument();
    expect(await screen.findByText('Run the release checks before handoff.')).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/api/team/skills', expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
    expect(get).toHaveBeenCalledWith('/api/team/skills/skill-1', expect.objectContaining({ headers: { 'X-AgentHub-Space': 'space-1' } }));
  });

  it('keeps detail access retryable', async () => {
    get.mockImplementationOnce(async () => ({ items: [skill] })).mockRejectedValueOnce(new Error('denied'));
    render(<KnowledgePanel spaceId="space-1" locale="en-US" onBack={vi.fn()} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('This skill could not be loaded');
    get.mockResolvedValueOnce({ ...skill, content: 'Recovered', sha256: 'c'.repeat(64), revisions: [] });
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(screen.getByText('Recovered')).toBeInTheDocument());
  });
});
