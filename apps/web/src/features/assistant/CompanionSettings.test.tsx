import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CompanionSettings } from './CompanionSettings';

const api = vi.hoisted(() => ({ apiGet: vi.fn(), apiPost: vi.fn(), apiPut: vi.fn() }));
vi.mock('../../api', () => api);
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('private companion settings', () => {
  it('saves explicit memory and project choices, preserving the created profile when attaching fails', async () => {
    api.apiGet.mockResolvedValue({ items: [], projects: [{ project_id: 'project-1', name: '前端项目' }] });
    api.apiPost.mockImplementation(async (_path, value) => ({ ...value, companion_id: 'companion-1', version: 1 }));
    api.apiPut.mockRejectedValueOnce(new Error('network unavailable')).mockImplementation(async (_path, value) => ({ ...value, companion_id: 'companion-1', version: 2 }));
    const onSaved = vi.fn();
    render(<CompanionSettings threadId="thread-1" spaceId="space-1" csrfToken="csrf" locale="zh-CN" runtime={{ worker_id: 'worker-1', backend: 'codex' }} onSaved={onSaved} onClose={vi.fn()} />);
    await screen.findByLabelText('前端项目');
    fireEvent.change(screen.getByLabelText('名字'), { target: { value: '工程伙伴' } });
    fireEvent.change(screen.getByLabelText('希望管家记住的内容'), { target: { value: '先从交互体验讲起' } });
    fireEvent.click(screen.getByLabelText('前端项目'));
    fireEvent.click(screen.getByRole('button', { name: '保存并用于此对话' }));
    await screen.findByRole('alert');
    expect(api.apiPost.mock.calls[0][1]).toMatchObject({ memory: '先从交互体验讲起', project_ids: ['project-1'], runtime: { worker_id: 'worker-1', backend: 'codex' } });
    expect(onSaved).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '保存并用于此对话' }));
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(api.apiPost).toHaveBeenCalledTimes(1);
    expect(api.apiPut.mock.calls[1][1].expected_version).toBe(1);
    expect(api.apiPut.mock.calls[2][1]).toEqual({ companion_id: 'companion-1' });
  });
});
