import { webcrypto } from 'node:crypto';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { OrganizationSessions } from './OrganizationSessions';
vi.mock('../../api', () => ({ apiGet: vi.fn(), apiPut: vi.fn() }));
import { apiGet, apiPut } from '../../api';
const get = vi.mocked(apiGet), put = vi.mocked(apiPut);
const props = { objectiveId: 'goal', userId: 'owner', spaceId: 'team', csrfToken: 'csrf', locale: 'zh-CN' as const, canManage: true, refresh: 0 };
const session = { id: 'session', kind: 'native', title: '执行会话', shared: true, can_share: true, publication_version: 1 };
beforeEach(() => { vi.resetAllMocks(); sessionStorage.clear(); vi.stubGlobal('crypto', webcrypto); });

it('loads the full text and subsequent pages without truncating tool content', async () => {
  get.mockImplementation(async (path) => path.endsWith('/sessions') ? { enabled: true, version: 1, sessions: [session] } :
    path.endsWith('after=-1') ? { items: [{ seq: 1, text: '内容'.repeat(5000), item_type: 'tool_result', payload: { output: '完整工具记录' } }], next_after: 1, has_more: true } :
      { items: [{ seq: 2, text: '下一条完整记录', item_type: 'assistant_message' }], next_after: 2, has_more: false });
  render(<OrganizationSessions {...props} />);
  fireEvent.click(await screen.findByRole('button', { name: '查看完整会话' }));
  expect(await screen.findByText('内容'.repeat(5000))).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '加载后续记录' }));
  expect(await screen.findByText('下一条完整记录')).toBeInTheDocument();
  expect(screen.getByText('内容'.repeat(5000))).toBeInTheDocument();
});

it('clears displayed and in-flight content when sharing is revoked', async () => {
  let resolve: (value: unknown) => void = () => {};
  get.mockImplementation(async (path) => path.endsWith('/sessions') ? { enabled: true, version: 1, sessions: [session] } : new Promise((done) => { resolve = done; }));
  const view = render(<OrganizationSessions {...props} />);
  fireEvent.click(await screen.findByRole('button', { name: '查看完整会话' }));
  await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  get.mockResolvedValue({ enabled: false, version: 2, sessions: [] });
  view.rerender(<OrganizationSessions {...props} refresh={1} />);
  expect(await screen.findByText('全透明模式已关闭')).toBeInTheDocument();
  resolve({ items: [{ seq: 1, text: '撤销后到达的内容' }], next_after: 1, has_more: false });
  await waitFor(() => expect(screen.queryByText('撤销后到达的内容')).not.toBeInTheDocument());
});

it('records explicit full sharing using the observed publication version', async () => {
  get.mockResolvedValue({ enabled: true, version: 1, sessions: [{ ...session, shared: false }] }); put.mockResolvedValue({ version: 2 });
  render(<OrganizationSessions {...props} />);
  fireEvent.click(await screen.findByRole('button', { name: '共享完整会话及后续内容' }));
  await waitFor(() => expect(put).toHaveBeenCalledWith('/api/organization/objectives/goal/sessions/native/session/sharing',
    expect.objectContaining({ expected_version: 1, shared: true, request_key: expect.any(String) }), 'csrf', expect.anything()));
});
