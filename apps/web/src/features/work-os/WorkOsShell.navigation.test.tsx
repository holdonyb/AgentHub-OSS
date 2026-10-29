import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import type { WorkTaskDetailV2 } from '@agenthub/protocol';
import { WorkOsShell } from './WorkOsShell';
import { useWorkOs } from './useWorkOs';

vi.mock('./useWorkOs', () => ({ useWorkOs: vi.fn() }));
vi.mock('./useStepOrchestration', () => ({ useStepOrchestration: () => ({}) }));
vi.mock('./useRunOrchestration', () => ({ useRunOrchestration: () => ({ readiness: null }) }));
vi.mock('./AgentPoolPanel', () => ({ AgentPoolPanel: ({ spaceId, canManageTeam, onBack, onBusyChange }: { spaceId: string; canManageTeam: boolean; onBack: () => void; onBusyChange: (busy: boolean) => void }) => <section aria-label="Pool panel"><span>{spaceId}</span><span>{canManageTeam ? 'Team controls' : 'Personal controls'}</span><button onClick={onBack}>Back to Work</button><button onClick={() => onBusyChange(true)}>Unconfirmed profile</button><button onClick={() => onBusyChange(false)}>Resolve profile</button></section> }));
vi.mock('./WorkDeliveryPanel', () => ({ WorkDeliveryPanel: ({ writable, onChanged, onBusyChange }: { writable: boolean; onChanged: () => void; onBusyChange: (busy: boolean) => void }) => <section aria-label="Delivery panel"><textarea aria-label="Review note" /><button disabled={!writable} onClick={onChanged}>Save review</button><button onClick={() => onBusyChange(true)}>Unconfirmed review</button><button onClick={() => onBusyChange(false)}>Resolve review</button></section> }));

const detail: WorkTaskDetailV2 = {
  schema: 'work-graph.task-detail.v2',
  task: { task_head_id: 'w1', task_id: 't1', project_id: 'p1', title: 'Delivery', version: 1, projection_revision: 1, lifecycle_state: 'active', execution_state: 'not_started', review_state: 'not_requested', attention_state: 'none', current_run_id: null, brief_markdown: 'Review this work', acceptance_criteria: [], criterion_digest: 'a' },
  runs: [], steps: [], dependencies: [], executions: [], checkpoints: [], handoffs: [], evidence: [], reviews: [],
};
const retryDetail = vi.fn();
const retryInbox = vi.fn();
function state(detailLoading = false) {
  return { inbox: null, inboxLoading: false, inboxError: null, selectedTaskHeadId: 'w1', detail, detailLoading, detailError: null, selectWork: vi.fn(), retryInbox, retryDetail };
}
beforeEach(() => { vi.clearAllMocks(); vi.mocked(useWorkOs).mockReturnValue(state()); });

it('opens a manager-linked work item on the narrow-screen detail pane', () => {
  const consumed = vi.fn();
  render(<WorkOsShell spaceId="s1" spaceName="Team" locale="en-US" compact requestedTaskHeadId="manager-work" onTaskRequestOpened={consumed} />);
  expect(retryInbox).toHaveBeenCalledWith('manager-work');
  expect(consumed).toHaveBeenCalledOnce();
  expect(screen.getByRole('heading', { name: 'Delivery' })).toBeInTheDocument();
});

it('opens the Agent Pool only with API capability and returns to the selected Work', () => {
  const { rerender } = render(<WorkOsShell spaceId="s1" spaceName="Team" locale="en-US" />);
  expect(screen.getByRole('button', { name: 'Agent Pool' })).toBeDisabled();
  rerender(<WorkOsShell spaceId="s1" spaceName="Team" locale="en-US" orchestrationEnabled canManageTeam />);
  fireEvent.click(screen.getByRole('button', { name: 'Agent Pool' }));
  expect(screen.getByRole('region', { name: 'Pool panel' })).toHaveTextContent('Team controls');
  expect(screen.getByRole('button', { name: 'Agent Pool' })).toHaveAttribute('aria-current', 'page');
  expect(screen.queryByRole('complementary', { name: 'Work queue' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Back to Work' }));
  expect(screen.getByRole('heading', { name: 'Delivery' })).toBeInTheDocument();
});

it('keeps review notes mounted and disables decisions while refreshing the same Work', () => {
  const { rerender } = render(<WorkOsShell spaceId="s1" spaceName="Team" locale="en-US" workGraphWritable />);
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  fireEvent.change(screen.getByLabelText('Review note'), { target: { value: 'Keep this note' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save review' }));
  expect(retryDetail).toHaveBeenCalledOnce();
  expect(retryInbox).toHaveBeenCalledOnce();
  vi.mocked(useWorkOs).mockReturnValue(state(true));
  rerender(<WorkOsShell spaceId="s1" spaceName="Team" locale="en-US" workGraphWritable />);
  expect(screen.getByLabelText('Review note')).toHaveValue('Keep this note');
  expect(screen.getByRole('button', { name: 'Save review' })).toBeDisabled();
});

it('locks all Work and Session navigation until an uncertain review is resolved', () => {
  vi.mocked(useWorkOs).mockReturnValue({ ...state(), inboxError: new Error('offline') });
  const onOpenSessions = vi.fn();
  const onBusyChange = vi.fn();
  render(<WorkOsShell spaceId="s1" spaceName="Team" locale="en-US" orchestrationEnabled workGraphWritable onOpenSessions={onOpenSessions} onBusyChange={onBusyChange} />);
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  fireEvent.change(screen.getByLabelText('Review note'), { target: { value: 'Pending note' } });
  fireEvent.click(screen.getByRole('button', { name: 'Unconfirmed review' }));
  expect(screen.getByRole('button', { name: 'Agent Pool' })).toBeDisabled();
  expect(screen.getByRole('button', { name: /My Work/ })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Sessions' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Try again' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Create Work' })).toBeDisabled();
  expect(onBusyChange).toHaveBeenLastCalledWith(true);
  fireEvent.click(screen.getByRole('tab', { name: 'Overview' }));
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  expect(screen.getByLabelText('Review note')).toHaveValue('Pending note');
  fireEvent.click(screen.getByRole('button', { name: 'Resolve review' }));
  expect(screen.getByRole('button', { name: 'Agent Pool' })).toBeEnabled();
  expect(onBusyChange).toHaveBeenLastCalledWith(false);
});

it('keeps the Pool mounted while profile creation has an unknown outcome', () => {
  render(<WorkOsShell spaceId="s1" spaceName="Team" locale="en-US" orchestrationEnabled />);
  fireEvent.click(screen.getByRole('button', { name: 'Agent Pool' }));
  fireEvent.click(screen.getByRole('button', { name: 'Unconfirmed profile' }));
  expect(screen.getByRole('button', { name: /My Work/ })).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: 'Back to Work' }));
  expect(screen.getByRole('region', { name: 'Pool panel' })).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Resolve profile' }));
  fireEvent.click(screen.getByRole('button', { name: 'Back to Work' }));
  expect(screen.getByRole('heading', { name: 'Delivery' })).toBeInTheDocument();
});
