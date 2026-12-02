import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AssistantPanel } from './AssistantPanel';
import { AgentHubApiError } from '@agenthub/client-core';
import { assistantStorageKey, type AssistantDetail, type AssistantTurnInput, type ReadingContext } from './assistantTypes';

const api = vi.hoisted(() => ({ apiGet: vi.fn(), apiPost: vi.fn(), apiPut: vi.fn() }));
vi.mock('../../api', () => api);
const thread = { thread_id: 'thread-a', title: '网站与阅读', created_at: '2026-10-20T00:00:00Z', updated_at: '2026-10-20T00:00:00Z' };
const detail = (): AssistantDetail => ({ ...thread, turns: [], provider_ready: true });
const reading: ReadingContext = { source_type: 'session_message', source_id: '42', session_id: 'session-a', title: '设计说明', content: '# 设计说明\n\n明确的目标可以避免重复执行。\n\n执行结果需要真实回执。' };
const props = { userId: 'user-a', spaceId: 'space-a', csrfToken: 'csrf', locale: 'zh-CN' as const, open: true, sessions: [{ session_id: 'session-a', title: '网站任务', worker_id: 'worker-a' }], onClose: vi.fn(), onOpenSession: vi.fn(), onPrivacy: vi.fn() };
function completed(input: AssistantTurnInput, overrides: Partial<AssistantDetail['turns'][number]> = {}): AssistantDetail {
  return { ...detail(), turns: [{ turn_id: 'turn-1', request_key: input.request_key, status: 'completed', text: input.text, answer: '已经阅读，目标与回执需要分别核对。', error: null, reading: input.reading ?? null, target_session_id: input.target_session_id ?? null, created_at: thread.created_at, dispatches: [], ...overrides }] };
}
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>((done) => { resolve = done; }); return { promise, resolve }; }
async function ready() { await waitFor(() => expect(screen.queryByText('正在恢复对话…')).not.toBeInTheDocument()); }
beforeEach(() => {
  sessionStorage.clear(); vi.clearAllMocks();
  api.apiGet.mockImplementation(async (url: string) => url.endsWith('/threads') ? { threads: [thread], provider_ready: true } : detail());
  api.apiPost.mockImplementation(async (_url: string, input: AssistantTurnInput) => completed(input));
});
afterEach(cleanup);

describe('assistant conversation', () => {
  it('keeps the file-only conversation controls and copy within the file scope', async () => {
    render(<AssistantPanel {...props} workRequest={{ project_ids: ['project-a'], authority: 'read_workspace', file_read_only: true }} />);
    expect(await screen.findByRole('heading', { name: '读取项目文件' })).toBeInTheDocument();
    expect(await screen.findByPlaceholderText('例如，读取 README.md…')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '看看任务进展' })).toBeNull();
    expect(screen.queryByLabelText('目标任务')).toBeNull();
    expect(screen.getByText('本轮只读云端项目文件')).toBeInTheDocument();
  });
  it('starts a separate organization conversation and retains its mandate across turns', async () => {
    const scope = { project_ids: ['project-a'], authority: 'read_workspace' as const, objective_id: 'objective-a', mandate_id: 'mandate-a' };
    api.apiGet.mockImplementation(async (url: string) => url.endsWith('/runtimes') ? { api_available: true, items: [], work_available: true }
      : url.endsWith('/companions') ? { projects: [{ project_id: 'project-a', name: '前端仓库' }] }
      : url.endsWith('/threads') ? { threads: [thread], provider_ready: true } : { ...detail(), thread_id: 'org-thread' });
    api.apiPost.mockImplementation(async (url: string, input: AssistantTurnInput) => url.endsWith('/threads') ? { ...thread, thread_id: 'org-thread' } : { ...completed(input), thread_id: 'org-thread' });
    render(<AssistantPanel {...props} workRequest={scope} />); await ready();
    expect(screen.queryByRole('option', { name: thread.title })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('目标任务')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '管家设置' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '粘贴文章' })).toBeDisabled();
    const project = await screen.findByRole('checkbox', { name: '前端仓库' });
    expect(project).toBeChecked(); expect(project).toBeDisabled();
    expect(screen.getByRole('option', { name: '修改文件并验证' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '检查共同目标' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('已经阅读，目标与回执需要分别核对。');
    expect(api.apiPost.mock.calls[0][0]).toBe('/api/assistant/threads');
    expect(api.apiPost.mock.calls[1][1]).toMatchObject({ work: scope, allow_dispatch: false });
    expect(sessionStorage.getItem(assistantStorageKey('user-a', 'space-a'))).toBeNull();
    expect(sessionStorage.getItem(assistantStorageKey('user-a', 'space-a') + ':organization:objective-a')).toContain('org-thread');
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '继续核对' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(api.apiPost).toHaveBeenCalledTimes(3));
    expect(api.apiPost.mock.calls[2][1]).toMatchObject({ work: scope });
  });

  it('uses explicit project authority and opens canonical work without claiming acceptance', async () => {
    api.apiGet.mockImplementation(async (url: string) => url.endsWith('/runtimes') ? { api_available: true, items: [], work_available: true }
      : url.endsWith('/companions') ? { projects: [{ project_id: 'project-a', name: '前端仓库' }] }
      : url.endsWith('/threads') ? { threads: [thread], provider_ready: true } : detail());
    api.apiPost.mockImplementation(async (_url: string, input: AssistantTurnInput) => completed(input, { work_items: [{
      task_head_id: 'work-a', project_id: 'project-a', title: '调整筛选交互', run_id: 'run-a', execution_state: 'queued',
      review_state: 'not_requested', attention_state: 'none', control_state: 'running', steps: [],
    }] }));
    const openWork = vi.fn();
    render(<AssistantPanel {...props} onOpenWork={openWork} />); await ready();
    const disclosure = await screen.findByText('向项目派发工作');
    fireEvent.click(disclosure);
    const checkbox = await screen.findByRole('checkbox', { name: '前端仓库' });
    fireEvent.click(checkbox);
    fireEvent.change(screen.getByLabelText('允许的操作'), { target: { value: 'write_workspace' } });
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '改善手机筛选交互' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('调整筛选交互');
    expect(api.apiPost.mock.calls[0][1].work).toEqual({ project_ids: ['project-a'], authority: 'write_workspace' });
    expect(screen.getByText(/尚未验收/)).toBeInTheDocument();
    expect(checkbox).not.toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: '打开任务、审查或返工' }));
    expect(openWork).toHaveBeenCalledWith('work-a');
  });

  it('uses native subscription without API and stops a pending round after reload', async () => {
    const source = { worker_id: 'worker-a', backend: 'codex' as const };
    const receipt = { job_id: 'inference-1', stage: 'queued', reason: 'worker_queue', worker_name: '我的电脑', worker_online: true, backend: 'codex', milestones: [{ stage: 'received', at: thread.created_at }], last_observed_at: thread.created_at };
    let current: AssistantDetail = { ...detail(), provider_ready: false };
    api.apiGet.mockImplementation(async (url: string) => url.endsWith('/runtimes') ? { api_available: false, items: [{ ...source, worker_name: '我的电脑', status: 'online', supported: true }] } : url.endsWith('/threads') ? { threads: [thread], provider_ready: false } : current);
    api.apiPost.mockImplementation(async (url: string, input: AssistantTurnInput) => {
      current = url.endsWith('/cancel') ? { ...current, turns: current.turns.map((turn) => ({ ...turn, status: 'cancelled' as const, inference: { ...turn.inference!, receipt: { ...receipt, stage: 'cancelled' } } })) } : { ...completed(input, { answer: '', status: 'processing', inference: { source, billing_source: 'existing_subscription', cost: null, receipt } }), provider_ready: false };
      return current;
    });
    const view = render(<AssistantPanel {...props} />); await ready();
    await waitFor(() => expect(screen.getByLabelText('管家模型来源')).toHaveValue('worker-a:codex'));
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '请总结这次进展。' } } );
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('正在等待这台电脑的执行名额。');
    const original = api.apiPost.mock.calls[0][1];
    expect(original.runtime).toEqual(source);
    expect(screen.getByLabelText('管家模型来源')).toBeDisabled();
    view.unmount(); render(<AssistantPanel {...props} />); await ready();
    expect(api.apiPost).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: '停止本轮推理' }));
    await screen.findByText('已停止本轮推理。');
    expect(screen.getByLabelText('给管家的消息')).not.toBeDisabled();
    expect(JSON.parse(sessionStorage.getItem(assistantStorageKey('user-a', 'space-a'))!)).not.toHaveProperty('pending');
  });

  it('restores a server conversation and sends a question without dispatch authority', async () => {
    render(<AssistantPanel {...props} />); await ready();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '网站进展怎么样？' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('已经阅读，目标与回执需要分别核对。');
    expect(api.apiPost).toHaveBeenCalledWith('/api/assistant/threads/thread-a/turns', expect.objectContaining({ text: '网站进展怎么样？', allow_dispatch: false, request_key: expect.stringMatching(/^assistant-/) }), 'csrf', { headers: { 'X-AgentHub-Space': 'space-a', Prefer: 'respond-async' } });
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('');
  });

  it.each([['queued', '已排队'], ['delivered', '已送达，等待结果']])('binds explicit dispatch to the selected session and shows real %s status', async (status, label) => {
    api.apiPost.mockImplementation(async (_url: string, input: AssistantTurnInput) => completed(input, { dispatches: [{ job_id: 'job-1', session_id: 'session-a', session_title: '网站任务', status, result: null }] }));
    render(<AssistantPanel {...props} />); await ready();
    const permission = screen.getByRole('checkbox', { name: '允许本次向此任务发送指令' });
    expect(permission).toBeDisabled();
    fireEvent.change(screen.getByLabelText('目标任务'), { target: { value: 'session-a' } });
    expect(permission).not.toBeChecked(); fireEvent.click(permission);
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '把文章中的建议落实到网站。' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText(label);
    expect(screen.queryByText('执行完成')).not.toBeInTheDocument();
    expect(api.apiPost.mock.calls[0][1]).toMatchObject({ target_session_id: 'session-a', allow_dispatch: true });
    fireEvent.click(screen.getByRole('button', { name: '网站任务' }));
    expect(props.onOpenSession).toHaveBeenCalledWith('session-a');
    expect(permission).not.toBeChecked();
  });

  it('preserves the original request and draft after an uncertain response without persisting reading.content in sessionStorage', async () => {
    api.apiPost.mockRejectedValueOnce(new Error('network lost'));
    const view = render(<AssistantPanel {...props} readingRequest={reading} />); await ready();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '解释这段。' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByRole('button', { name: '重试原请求' });
    const first = api.apiPost.mock.calls[0][1];
    expect(first.reading.content).toBe(reading.content);
    const rawSaved = sessionStorage.getItem(assistantStorageKey('user-a', 'space-a'))!;
    expect(rawSaved).not.toContain('明确的目标可以避免重复执行');
    expect(JSON.parse(rawSaved).pending.input.reading).not.toHaveProperty('content');
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('解释这段。');
    expect(screen.getByLabelText('给管家的消息')).toBeDisabled();
    view.unmount(); render(<AssistantPanel {...props} />); await ready();
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('解释这段。');
    fireEvent.click(screen.getByRole('button', { name: '重试原请求' }));
    await screen.findByText('已经阅读，目标与回执需要分别核对。');
    const { content: _omitted, ...expectedReadingWithoutContent } = first.reading;
    expect(api.apiPost.mock.calls[1][1]).toEqual({ ...first, reading: expectedReadingWithoutContent });
  });

  it('keeps article selection and source identity in the request', async () => {
    render(<AssistantPanel {...props} readingRequest={reading} />); await ready();
    const paragraph = screen.getByText('明确的目标可以避免重复执行。');
    const selection = vi.spyOn(window, 'getSelection').mockReturnValue({ isCollapsed: false, anchorNode: paragraph.firstChild, focusNode: paragraph.firstChild, toString: () => '明确的目标' } as Selection);
    fireEvent.mouseUp(paragraph);
    expect(screen.getByText('明确的目标', { selector: '.assistant-quote small' })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '这是什么意思？' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('已经阅读，目标与回执需要分别核对。');
    expect(api.apiPost.mock.calls[0][1].reading).toMatchObject({ source_type: 'session_message', source_id: '42', session_id: 'session-a', content: reading.content, selection: '明确的目标', anchor: expect.stringMatching(/^char:/) });
    selection.mockRestore();
  });

  it('removes the article reference without discarding the question', async () => {
    render(<AssistantPanel {...props} readingRequest={reading} />); await ready();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '我的草稿' } });
    fireEvent.click(screen.getByRole('button', { name: '移除引用' }));
    expect(screen.queryByLabelText('当前文章')).not.toBeInTheDocument();
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('我的草稿');
  });

  it('does not leak an old account or Space response into a new panel', async () => {
    const old = deferred<AssistantDetail>();
    api.apiGet.mockImplementation(async (url: string, options: { headers: Record<string, string> }) => {
      if (options.headers['X-AgentHub-Space'] === 'space-b') return url.endsWith('/threads') ? { threads: [], provider_ready: true } : detail();
      return url.endsWith('/threads') ? { threads: [thread], provider_ready: true } : old.promise;
    });
    const view = render(<AssistantPanel {...props} />);
    await waitFor(() => expect(api.apiGet).toHaveBeenCalledTimes(2));
    view.rerender(<AssistantPanel {...props} spaceId="space-b" />); await ready();
    await act(async () => old.resolve(completed({ request_key: 'old', text: '旧空间私密消息', allow_dispatch: false })));
    expect(screen.queryByText('旧空间私密消息')).not.toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: '管家对话' })).toHaveValue('');
  });

  it('keeps draft and reading position when the panel closes and reopens', async () => {
    const view = render(<AssistantPanel {...props} readingRequest={reading} />); await ready();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '还没发送的问题' } });
    const article = document.querySelector('.assistant-article')!; article.scrollTop = 160; fireEvent.scroll(article);
    view.rerender(<AssistantPanel {...props} readingRequest={reading} open={false} />);
    view.rerender(<AssistantPanel {...props} readingRequest={reading} open />);
    expect(screen.getByLabelText('给管家的消息')).toHaveValue('还没发送的问题'); expect(article.scrollTop).toBe(160);
  });

  it('shows real terminal failure and permits an edited new request only after confirmation', async () => {
    api.apiPost.mockImplementation(async (_url: string, input: AssistantTurnInput) => completed(input, { status: 'failed', answer: '', error: '模型暂时未响应', dispatches: [{ job_id: 'job-1', session_id: 'session-a', session_title: '网站任务', status: 'failed', result: '执行未成功' }] }));
    render(<AssistantPanel {...props} />); await ready();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '继续处理' } }); fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('执行失败'); expect(screen.getByLabelText('给管家的消息')).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '修改后重发' }));
    expect(screen.getByLabelText('给管家的消息')).not.toBeDisabled(); expect(screen.getByLabelText('给管家的消息')).toHaveValue('继续处理');
    expect(JSON.parse(sessionStorage.getItem(assistantStorageKey('user-a', 'space-a'))!)).not.toHaveProperty('pending');
  });

  it('removes a previously completed answer and its open reader when source access is withdrawn', async () => {
    const input = { request_key: 'known', text: '解释来源', allow_dispatch: false, reading };
    const initial = completed(input, { context_available: true });
    api.apiGet.mockImplementation(async (url: string) => url.endsWith('/threads') ? { threads: [thread], provider_ready: true } : initial);
    const view = render(<AssistantPanel {...props} readingRequest={reading} />); await ready();
    expect(screen.getByText('已经阅读，目标与回执需要分别核对。')).toBeInTheDocument();
    view.rerender(<AssistantPanel {...props} readingRequest={reading} open={false} />);
    api.apiGet.mockImplementation(async (url: string) => url.endsWith('/threads') ? { threads: [thread], provider_ready: true } : completed(input, { context_available: false, reading: null, answer: '', text: '引用来源已不可用。', error: '来源权限已变更，原引用及回答已隐藏。' }));
    view.rerender(<AssistantPanel {...props} readingRequest={reading} open />);
    await screen.findByText('引用来源已不可用。');
    expect(screen.queryByText('已经阅读，目标与回执需要分别核对。')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('当前文章')).not.toBeInTheDocument();
    expect(screen.queryByText('明确的目标可以避免重复执行。')).not.toBeInTheDocument();
  });

  it('keeps the draft editable after a definitive missing-consent rejection', async () => {
    api.apiPost.mockRejectedValueOnce(new AgentHubApiError({ status: 403, code: 'ASSISTANT_CONTEXT_NOT_ALLOWED', message: 'Consent required' }));
    render(<AssistantPanel {...props} readingRequest={reading} />); await ready();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '请解释引用' } }); fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('请在隐私设置中允许将此来源的内容发给模型，再继续讨论。');
    expect(screen.getByLabelText('给管家的消息')).not.toBeDisabled(); expect(screen.getByLabelText('给管家的消息')).toHaveValue('请解释引用');
    fireEvent.click(screen.getByRole('button', { name: '隐私设置' })); expect(props.onPrivacy).toHaveBeenCalledOnce();
  });

  it('does not offer dispatch authority to a read-only account', async () => {
    render(<AssistantPanel {...props} canDispatch={false} />); await ready();
    fireEvent.change(screen.getByLabelText('目标任务'), { target: { value: 'session-a' } });
    expect(screen.getByRole('checkbox', { name: '允许本次向此任务发送指令' })).toBeDisabled();
  });

  it('unlocks a definitively rejected selection without reusing its key for edited content', async () => {
    api.apiPost.mockRejectedValueOnce(new AgentHubApiError({ status: 422, code: 'ASSISTANT_SELECTION_INVALID', message: 'Invalid selection' }));
    render(<AssistantPanel {...props} readingRequest={{ ...reading, selection: '不在原文的选段' }} />); await ready();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '解释选段' } }); fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('选段与当前文章不一致，请重新选中文字后发送。');
    const firstKey = api.apiPost.mock.calls[0][1].request_key;
    await ready(); expect(screen.getByLabelText('给管家的消息')).not.toBeDisabled();
    fireEvent.change(screen.getByLabelText('给管家的消息'), { target: { value: '改为总结文章' } }); fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await screen.findByText('已经阅读，目标与回执需要分别核对。');
    expect(api.apiPost.mock.calls[1][1].request_key).not.toBe(firstKey); expect(api.apiPost.mock.calls[1][1].reading.selection).toBeUndefined();
  });
});
