import type { FetchLike } from '@agenthub/client-core';
import {
  createMobileApi,
  getLatestReleaseMetadata,
  resolveAbsoluteServerUrl,
  SERVER_RELEASE_MANIFEST_PATH,
} from './mobileApi';

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

describe('mobile API', () => {
  it('binds hosted tasks and stop to the signed-in space and never grants dispatch', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>().mockResolvedValue(jsonResponse({}));
    const api = createMobileApi('https://agenthub.example.com', fetcher, 'personal-space');
    const abort = new AbortController();
    await api.getCloudUsage(abort.signal);
    await api.getCloudRuntime(abort.signal);
    await api.listCloudThreads(abort.signal);
    await api.createCloudThread('云端任务', 'csrf');
    await api.getCloudThread('one/two', abort.signal);
    await api.sendCloudTurn('one/two', '项目列表', 'native-attempt-1', 'csrf');
    await api.stopCloudRuntime('csrf');
    expect(fetcher.mock.calls.map(([url]) => new URL(String(url)).pathname)).toEqual([
      '/api/auth/usage', '/api/assistant/cloud-runtime', '/api/assistant/threads', '/api/assistant/threads',
      '/api/assistant/threads/one%2Ftwo', '/api/assistant/threads/one%2Ftwo/turns', '/api/assistant/cloud-runtime/stop',
    ]);
    for (const [, options] of fetcher.mock.calls) {
      const headers = new Headers(options?.headers);
      expect(headers.get('X-AgentHub-Space')).toBe('personal-space');
      if (options?.method === 'POST') expect(headers.get('X-CSRF-Token')).toBe('csrf');
      else expect(options?.signal).toBe(abort.signal);
    }
    expect(JSON.parse(String(fetcher.mock.calls[5]?.[1]?.body))).toEqual({
      request_key: 'native-attempt-1', text: '项目列表', allow_dispatch: false, cloud_runtime: { profile: 'default' },
    });
    const denied = createMobileApi('https://agenthub.example.com', fetcher, null);
    await expect(denied.sendCloudTurn('id', '内容', 'key', 'csrf')).rejects.toMatchObject({ code: 'SPACE_REQUIRED' });
    expect(fetcher).toHaveBeenCalledTimes(7);
  });

  it('scopes team reads and versioned handoff acceptance to the authenticated Space', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>().mockResolvedValue(jsonResponse({}));
    const api = createMobileApi('https://agenthub.example.com', fetcher, 'team-space');
    const controller = new AbortController();
    await api.getTeamOverview(controller.signal);
    await api.getTeamSessions('goal/one', controller.signal);
    await api.getTeamSessionPage('goal/one', { id: 'session/one', kind: 'assistant', title: '', shared: true }, 49, controller.signal);
    await api.acceptTeamAssignment('assignment/one', { expected_version: 7, request_key: 'accept-1' }, 'csrf');
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
      'https://agenthub.example.com/api/organization',
      'https://agenthub.example.com/api/organization/objectives/goal%2Fone/sessions',
      'https://agenthub.example.com/api/organization/objectives/goal%2Fone/sessions/assistant/session%2Fone?after=49&limit=50',
      'https://agenthub.example.com/api/organization/assignments/assignment%2Fone/accept',
    ]);
    for (const [, options] of fetcher.mock.calls) expect(new Headers(options?.headers).get('X-AgentHub-Space')).toBe('team-space');
    expect(fetcher.mock.calls[2]?.[1]?.signal).toBe(controller.signal);
    expect(new Headers(fetcher.mock.calls[3]?.[1]?.headers).get('X-CSRF-Token')).toBe('csrf');
    expect(JSON.parse(String(fetcher.mock.calls[3]?.[1]?.body))).toEqual({ expected_version: 7, request_key: 'accept-1' });
  });

  it('rejects team access when there is no accessible Space', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>();
    const api = createMobileApi('https://agenthub.example.com', fetcher, null);
    await expect(api.getTeamOverview()).rejects.toMatchObject({ code: 'SPACE_REQUIRED' });
    await expect(api.acceptTeamAssignment('assignment', { expected_version: 1, request_key: 'key' }, 'csrf')).rejects.toMatchObject({ code: 'SPACE_REQUIRED' });
    expect(fetcher).not.toHaveBeenCalled();
  });
  it('shows a connection hint without exposing native transport diagnostics', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockRejectedValue(new TypeError('fetch failed: java.net.ConnectException: /127.0.0.1:61675'));
    await expect(createMobileApi('https://agenthub.example.com', fetcher).me())
      .rejects.toThrow('无法连接服务器，请检查网络或服务器地址后重试。');
  });

  it('preserves cancellation and HTTP authentication errors', async () => {
    const abort = new Error('Cancelled');
    abort.name = 'AbortError';
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockRejectedValueOnce(abort)
      .mockResolvedValueOnce(jsonResponse({ detail: { code: 'AUTH_REQUIRED', message: 'Sign in required' } }, 401));
    const api = createMobileApi('https://agenthub.example.com', fetcher);
    await expect(api.me()).rejects.toBe(abort);
    await expect(api.me()).rejects.toMatchObject({ status: 401, code: 'AUTH_REQUIRED' });
  });

  const scopedAuth = (spaceId = 'space-a', role = 'viewer') => ({
    user: { id: 'user-1', email: 'owner@example.com', role: 'owner' },
    csrf_token: 'csrf',
    space: { space_id: spaceId, name: 'Selected space', slug: spaceId, mode: 'team', role },
  });

  it('uses the Space role and pins reads and writes to the authenticated Space', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse(scopedAuth()))
      .mockResolvedValueOnce(jsonResponse({ items: [] }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'job-1' } }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await expect(api.login('owner@example.com', 'password')).resolves.toMatchObject({ user: { role: 'viewer' } });
    await api.listSessions();
    await api.sendSessionInput('session-1', { prompt: 'Explicit reply' }, 'csrf');

    expect(new Headers(fetcher.mock.calls[0]?.[1]?.headers).has('X-AgentHub-Space')).toBe(false);
    expect(new Headers(fetcher.mock.calls[1]?.[1]?.headers).get('X-AgentHub-Space')).toBe('space-a');
    const writeHeaders = new Headers(fetcher.mock.calls[2]?.[1]?.headers);
    expect(writeHeaders.get('X-AgentHub-Space')).toBe('space-a');
    expect(writeHeaders.get('X-CSRF-Token')).toBe('csrf');
  });

  it('keeps the bootstrap Space when the App creates its persistent API instance', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValue(jsonResponse({ items: [] }));
    await createMobileApi('https://agenthub.example.com', fetcher, 'space-a').listWorkers();

    expect(new Headers(fetcher.mock.calls[0]?.[1]?.headers).get('X-AgentHub-Space')).toBe('space-a');
  });

  it('rejects an unexpected Space change and blocks later resource requests', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse(scopedAuth('space-b')));
    const api = createMobileApi('https://agenthub.example.com', fetcher, 'space-a');

    await expect(api.me()).rejects.toMatchObject({ status: 409, code: 'SPACE_MISMATCH' });
    await expect(api.listSessions()).rejects.toMatchObject({ status: 403, code: 'SPACE_REQUIRED' });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(new Headers(fetcher.mock.calls[0]?.[1]?.headers).get('X-AgentHub-Space')).toBe('space-a');
  });

  it('treats explicit null Space as unavailable instead of a legacy server', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ ...scopedAuth(), space: null }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await expect(api.me()).rejects.toMatchObject({ status: 403, code: 'SPACE_REQUIRED' });
    await expect(api.sendSessionInput('session-1', { prompt: 'Never sent' }, 'csrf'))
      .rejects.toMatchObject({ code: 'SPACE_REQUIRED' });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('preserves the legacy role and transport only when the server omits Space', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ user: scopedAuth().user, csrf_token: 'csrf' }))
      .mockResolvedValueOnce(jsonResponse({ items: [] }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await expect(api.me()).resolves.toMatchObject({ user: { role: 'owner' } });
    await api.listSessions();
    expect(new Headers(fetcher.mock.calls[1]?.[1]?.headers).has('X-AgentHub-Space')).toBe(false);
  });

  it.each([[403, 'RESOURCE_ACCESS_DENIED'], [409, 'VOICE_CONFIRMATION_REQUIRED']])(
    'propagates HTTP %i instead of reporting a successful write', async (status, code) => {
      const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
        .mockResolvedValue(jsonResponse({ detail: { code, message: 'Action not accepted' } }, Number(status)));
      const api = createMobileApi('https://agenthub.example.com', fetcher, 'space-a');

      await expect(api.sendSessionInput('session-1', { prompt: 'Explicit reply' }, 'csrf'))
        .rejects.toMatchObject({ status, code });
      expect(fetcher).toHaveBeenCalledTimes(1);
    },
  );

  it('logs in through client-core using the configured server origin', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>(async () =>
      jsonResponse({
        user: { id: 'user-1', email: 'owner@example.com', role: 'owner' },
        csrf_token: 'csrf',
      }),
    );
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await expect(api.login('owner@example.com', 'correct-password')).resolves.toMatchObject({
      user: { id: 'user-1', email: 'owner@example.com' },
    });
    expect(fetcher).toHaveBeenCalledWith(
      'https://agenthub.example.com/api/auth/login',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
        body: JSON.stringify({ email: 'owner@example.com', password: 'correct-password' }),
      }),
    );
  });

  it('checks and closes the native cookie session through the same transport', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(
        jsonResponse({ user: { id: 'user-1', email: 'owner@example.com', role: 'owner' }, csrf_token: 'csrf' }),
      )
      .mockResolvedValueOnce(jsonResponse({ ok: true }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.me();
    await api.logout('csrf', 'phone-install-1');

    expect(fetcher).toHaveBeenNthCalledWith(1, 'https://agenthub.example.com/api/auth/me', {
      credentials: 'include',
    });
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/auth/logout',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
        body: JSON.stringify({ device_id: 'phone-install-1' }),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf' }),
      }),
    );
  });

  it('loads sessions and workers through client-core', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ items: [{ session_id: 'session-1' }] }))
      .mockResolvedValueOnce(jsonResponse({ items: [{ worker_id: 'worker-1' }] }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await expect(api.listSessions()).resolves.toEqual({ items: [{ session_id: 'session-1' }] });
    await expect(api.listWorkers()).resolves.toEqual({ items: [{ worker_id: 'worker-1' }] });

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/sessions',
      { credentials: 'include' },
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/workers',
      { credentials: 'include' },
    );
  });

  it('loads and transitions the authoritative notification ledger', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ items: [{ notification_id: 'notice/1', status: 'pending' }] }))
      .mockResolvedValueOnce(jsonResponse({ claimed: true, notification: { notification_id: 'notice/1', status: 'delivered' } }))
      .mockResolvedValueOnce(jsonResponse({ claimed: false, notification: { notification_id: 'notice/1', status: 'read' } }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.listNotifications();
    await api.markNotificationDelivered('notice/1', 'csrf-token');
    await api.markNotificationRead('notice/1', 'csrf-token');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/notifications?limit=200',
      { credentials: 'include' },
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/notifications/notice%2F1/delivered',
      expect.objectContaining({
        method: 'POST',
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      3,
      'https://agenthub.example.com/api/notifications/notice%2F1/read',
      expect.objectContaining({
        method: 'POST',
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
  });

  it('registers and revokes a push device with CSRF protection', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ device: { device_id: 'phone-install-1', enabled: true } }))
      .mockResolvedValueOnce(jsonResponse({ revoked: true }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);
    const payload = {
      device_id: 'phone-install-1',
      platform: 'android' as const,
      transport: 'expo' as const,
      push_token: 'ExponentPushToken[private-token]',
      app_version: '1.0.0',
    };

    await api.upsertPushDevice(payload, 'csrf-token');
    await api.revokePushDevice('phone-install-1', 'csrf-token');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/push/devices',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify(payload),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/push/devices/phone-install-1',
      expect.objectContaining({
        method: 'DELETE',
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
  });

  it('filters tasks by status and loads the selected task detail', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ items: [{ task_id: 'task-1', status: 'working' }] }))
      .mockResolvedValueOnce(
        jsonResponse({
          task: { task_id: 'task-1', status: 'working' },
          artifacts: [],
          executions: [],
        }),
      );
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.listTasks('working');
    await api.getTask('task-1');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/tasks?status=working',
      { credentials: 'include' },
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/tasks/task-1',
      { credentials: 'include' },
    );
  });

  it('creates and reviews tasks with CSRF protection', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(
        jsonResponse({ task: { task_id: 'task-1', status: 'queued' }, job: { job_id: 'job-1' } }),
      )
      .mockResolvedValueOnce(jsonResponse({ task: { task_id: 'task-1', status: 'accepted' } }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);
    const createPayload = {
      title: '修复同步',
      brief_markdown: '修复详情页消息同步。',
      success_criteria_markdown: '- 无需退出详情页即可看到最终消息',
      target_worker_id: 'worker-main',
      backend: 'codex',
      workspace_root: 'E:/Work/AgentHub-OSS',
      namespace: 'default',
      priority: 100,
      template_key: 'fix_bug' as const,
      authority_preset: 'code_fix' as const,
      relevant_paths: ['apps/mobile-native'],
      submit: true,
    };

    await api.createTask(createPayload, 'csrf-token');
    await api.reviewTask('task/1', { action: 'accept', note_markdown: '' }, 'csrf-token');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/tasks',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify(createPayload),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/tasks/task%2F1/review',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ action: 'accept', note_markdown: '' }),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
  });

  it('submits workspace file jobs and reads their session sync state', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'list-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'read-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'write-job', status: 'queued' } }))
      .mockResolvedValueOnce(
        jsonResponse({ session: { session_id: 'session/1' }, items: [], jobs: [], has_more: false }),
      );
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.listSessionFiles('session/1', { path: 'src' }, 'csrf-token');
    await api.readSessionFile('session/1', { path: 'src/App.tsx', max_bytes: 5000000 }, 'csrf-token');
    await api.writeSessionFile(
      'session/1',
      { path: 'src/App.tsx', text: 'export default App;', expected_modified_at: '2026-07-12T00:00:00Z' },
      'csrf-token',
    );
    await api.getSessionSync('session/1');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/sessions/session%2F1/files/list',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ path: 'src' }),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/sessions/session%2F1/files/read',
      expect.objectContaining({ method: 'POST' }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      3,
      'https://agenthub.example.com/api/sessions/session%2F1/files/write',
      expect.objectContaining({ method: 'POST' }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      4,
      'https://agenthub.example.com/api/sync/session/session%2F1?limit=200',
      { credentials: 'include' },
    );
  });

  it('lists archived tasks without mixing them into the active inbox', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ items: [{ task_id: 'task-archived', status: 'archived' }] }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.listTasks(undefined, true);

    expect(fetcher).toHaveBeenCalledWith(
      'https://agenthub.example.com/api/tasks?archived=true',
      { credentials: 'include' },
    );
  });

  it('submits a bounded recursive workspace search for the selected session', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'search-job', status: 'queued' } }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.searchSessionFiles(
      'session/1',
      { path: '.', query: 'release', max_results: 100, include_hidden: true },
      'csrf-token',
    );

    expect(fetcher).toHaveBeenCalledWith(
      'https://agenthub.example.com/api/sessions/session%2F1/files/search',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ path: '.', query: 'release', max_results: 100, include_hidden: true }),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
  });

  it('runs file jobs directly against a registered worker workspace', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'job-list', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'job-read', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'job-write', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'job-write', status: 'succeeded' } }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);
    const target = { worker_id: 'worker-main', workspace_root: 'E:/Work/AgentHub-OSS' };

    await api.listWorkspaceFiles({ ...target, path: 'docs' }, 'csrf-token');
    await api.readWorkspaceFile({ ...target, path: 'docs/plan.md', max_bytes: 5000000 }, 'csrf-token');
    await api.writeWorkspaceFile({ ...target, path: 'docs/plan.md', text: '# Plan', expected_modified_at: null }, 'csrf-token');
    await api.getJob('job-write');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/workspaces/files/list',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ ...target, path: 'docs' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/workspaces/files/read',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ ...target, path: 'docs/plan.md', max_bytes: 5000000 }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      3,
      'https://agenthub.example.com/api/workspaces/files/write',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ ...target, path: 'docs/plan.md', text: '# Plan', expected_modified_at: null }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      4,
      'https://agenthub.example.com/api/jobs/job-write',
      { credentials: 'include' },
    );
  });

  it('creates a streamed file transfer and resolves its short-lived native download URL', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({
        transfer: {
          transfer_id: 'xfr-native-1',
          worker_id: 'worker-1',
          workspace_root: 'E:/Work',
          path: 'reports/result.pdf',
          direction: 'download',
          status: 'queued',
          filename: 'result.pdf',
          content_type: 'application/pdf',
          size_bytes: null,
          sha256: '',
          expires_at: '2026-07-19T03:00:00Z',
          content_url: '/api/workspaces/files/transfers/xfr-native-1/content',
        },
        job: { job_id: 'job-xfr-1', kind: 'file_transfer_prepare', status: 'queued' },
      }))
      .mockResolvedValueOnce(jsonResponse({
        transfer: {
          transfer_id: 'xfr-native-1',
          status: 'ready',
          filename: 'result.pdf',
          content_type: 'application/pdf',
          size_bytes: 4096,
        },
      }))
      .mockResolvedValueOnce(jsonResponse({
        download_url: '/api/workspaces/files/transfers/xfr-native-1/download?expires=1&signature=signed',
        expires_at: 1,
      }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.createWorkspaceFileTransfer(
      { worker_id: 'worker-1', workspace_root: 'E:/Work', path: 'reports/result.pdf' },
      'csrf',
    );
    await api.getWorkspaceFileTransfer('xfr-native-1');
    const ticket = await api.createWorkspaceFileDownloadTicket('xfr-native-1', 'csrf');

    expect(ticket.download_url).toBe(
      'https://agenthub.example.com/api/workspaces/files/transfers/xfr-native-1/download?expires=1&signature=signed',
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/workspaces/files/transfers',
      expect.objectContaining({ method: 'POST', credentials: 'include' }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      3,
      'https://agenthub.example.com/api/workspaces/files/transfers/xfr-native-1/download-ticket',
      expect.objectContaining({ method: 'POST', credentials: 'include' }),
    );
  });

  it('keeps native file mutations scoped, exposes settings and provider state, and resolves the public APK release', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'upload-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'create-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'mkdir-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'rename-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ notification: { notification_id: 'notice-1', status: 'dismissed' } }))
      .mockResolvedValueOnce(
        jsonResponse({
          preferences: { locale: 'zh-CN', theme_mode: 'light', voice_mode: 'streaming', voice_language: 'zh-CN', quick_replies: [] },
          worker_runtime_defaults: { max_concurrent_jobs: 2, job_poll_interval_seconds: 5, heartbeat_interval_seconds: 15 },
          options: {},
          limits: {},
        }),
      )
      .mockResolvedValueOnce(jsonResponse({ preferences: { theme_mode: 'dark' } }))
      .mockResolvedValueOnce(jsonResponse({ items: [{ worker_id: 'worker-1', backend: 'codex', status: 'ready' }] }))
      .mockResolvedValueOnce(jsonResponse({}, 404))
      .mockResolvedValueOnce(
        jsonResponse({
          tag_name: 'v1.2.0',
          html_url: 'https://github.com/holdonyb/AgentHub-OSS/releases/tag/v1.2.0',
          published_at: '2026-07-19T00:00:00Z',
          assets: [{ name: 'agenthub-native-android-release.apk', browser_download_url: 'https://downloads.example.com/agenthub.apk' }],
        }),
      );
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.uploadSessionFile(
      'session/1',
      { path: 'assets', filename: 'photo.png', content_type: 'image/png', data_base64: 'aW1hZ2U=', overwrite: false },
      'csrf-token',
    );
    await api.createSessionFile('session/1', { path: 'notes.md', text: '# Notes', overwrite: false }, 'csrf-token');
    await api.mkdirSessionDirectory('session/1', { path: 'reports' }, 'csrf-token');
    await api.renameSessionFile(
      'session/1',
      { path: 'notes.md', new_path: 'docs/notes.md', expected_modified_at: '2026-07-19T00:00:00Z' },
      'csrf-token',
    );
    await api.dismissNotification('notice-1', 'csrf-token');
    await api.getSettings();
    await api.patchPreferences({ theme_mode: 'dark' }, 'csrf-token');
    await api.listProviderSnapshots();
    await expect(api.getLatestRelease()).resolves.toEqual({
      version: 'v1.2.0',
      publishedAt: '2026-07-19T00:00:00Z',
      releaseUrl: 'https://github.com/holdonyb/AgentHub-OSS/releases/tag/v1.2.0',
      downloadUrl: 'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      source: 'github',
    });

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/sessions/session%2F1/files/upload',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ path: 'assets', filename: 'photo.png', content_type: 'image/png', data_base64: 'aW1hZ2U=', overwrite: false }),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      4,
      'https://agenthub.example.com/api/sessions/session%2F1/files/rename',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ path: 'notes.md', new_path: 'docs/notes.md', expected_modified_at: '2026-07-19T00:00:00Z' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      5,
      'https://agenthub.example.com/api/notifications/notice-1/dismiss',
      expect.objectContaining({ method: 'POST', headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      6,
      'https://agenthub.example.com/api/settings',
      { credentials: 'include' },
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      7,
      'https://agenthub.example.com/api/settings/preferences',
      expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ theme_mode: 'dark' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(8, 'https://agenthub.example.com/api/providers', { credentials: 'include' });
    expect(fetcher).toHaveBeenNthCalledWith(
      9,
      `https://agenthub.example.com${SERVER_RELEASE_MANIFEST_PATH}`,
      expect.objectContaining({ headers: expect.objectContaining({ Accept: 'application/json' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      10,
      'https://api.github.com/repos/holdonyb/AgentHub-OSS/releases/latest',
      expect.objectContaining({ headers: expect.objectContaining({ Accept: 'application/vnd.github+json' }) }),
    );
  });

  it('queues provider login and logout jobs with CSRF protection', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'login-job', kind: 'provider_login', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'logout-job', kind: 'provider_logout', status: 'queued' } }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.loginProvider('worker/1', 'claude', 'csrf-token');
    await api.logoutProvider('worker/1', 'claude', 'csrf-token');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/providers/worker%2F1/claude/login',
      expect.objectContaining({ method: 'POST', body: '{}', headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/providers/worker%2F1/claude/logout',
      expect.objectContaining({ method: 'POST', body: '{}', headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }) }),
    );
  });

  it('uses the stable native APK link when both server manifest and GitHub release metadata fail', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>(async () => jsonResponse({}, 503));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await expect(api.getLatestRelease()).resolves.toEqual({
      version: null,
      publishedAt: null,
      releaseUrl: 'https://github.com/holdonyb/AgentHub-OSS/releases/latest',
      downloadUrl: 'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      source: 'server',
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      `https://agenthub.example.com${SERVER_RELEASE_MANIFEST_PATH}`,
      expect.objectContaining({ headers: expect.objectContaining({ Accept: 'application/json' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://api.github.com/repos/holdonyb/AgentHub-OSS/releases/latest',
      expect.objectContaining({ headers: expect.objectContaining({ Accept: 'application/vnd.github+json' }) }),
    );
  });

  it('resolves the release version from the zero-auth domestic server manifest without hitting GitHub', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(
        jsonResponse({
          version: '1.4.1',
          published_at: '2026-12-03T05:00:00Z',
        }),
      );
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await expect(api.getLatestRelease()).resolves.toEqual({
      version: 'v1.4.1',
      publishedAt: '2026-12-03T05:00:00Z',
      releaseUrl: 'https://agenthub.example.com/updates/',
      downloadUrl: 'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      source: 'server',
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher).toHaveBeenCalledWith(
      `https://agenthub.example.com${SERVER_RELEASE_MANIFEST_PATH}`,
      expect.objectContaining({ headers: expect.objectContaining({ Accept: 'application/json' }) }),
    );
  });

  it('falls back cleanly to GitHub release API when the server manifest returns 404 or relative URL is passed', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({}, 404))
      .mockResolvedValueOnce(
        jsonResponse({
          tag_name: 'v1.4.1',
          html_url: 'https://github.com/holdonyb/AgentHub-OSS/releases/tag/v1.4.1',
          published_at: '2026-12-03T05:00:00Z',
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          tag_name: 'v1.4.1',
          html_url: 'https://github.com/holdonyb/AgentHub-OSS/releases/tag/v1.4.1',
          published_at: '2026-12-03T05:00:00Z',
        }),
      );

    await expect(
      getLatestReleaseMetadata(fetcher, 'https://agenthub.example.com/downloads/agenthub-native-android-release.apk'),
    ).resolves.toEqual({
      version: 'v1.4.1',
      publishedAt: '2026-12-03T05:00:00Z',
      releaseUrl: 'https://github.com/holdonyb/AgentHub-OSS/releases/tag/v1.4.1',
      downloadUrl: 'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      source: 'github',
    });

    await expect(getLatestReleaseMetadata(fetcher)).resolves.toEqual({
      version: 'v1.4.1',
      publishedAt: '2026-12-03T05:00:00Z',
      releaseUrl: 'https://github.com/holdonyb/AgentHub-OSS/releases/tag/v1.4.1',
      downloadUrl: '/downloads/agenthub-native-android-release.apk',
      source: 'github',
    });
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it('loads a session thread and its pending interactions through encoded paths', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ session: { session_id: 'session/1' } }))
      .mockResolvedValueOnce(jsonResponse({ items: [{ seq: 1, text: 'hello' }] }))
      .mockResolvedValueOnce(jsonResponse({ items: [{ permission_id: 'permission-1' }] }))
      .mockResolvedValueOnce(jsonResponse({ items: [{ job_id: 'job-1' }] }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.getSession('session/1');
    await api.getSessionTimeline('session/1');
    await api.listPermissions('session/1', 'pending');
    await api.listJobs();

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/sessions/session%2F1',
      { credentials: 'include' },
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/sessions/session%2F1/timeline?limit=100',
      { credentials: 'include' },
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      3,
      'https://agenthub.example.com/api/permissions?status=pending&session_id=session%2F1',
      { credentials: 'include' },
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      4,
      'https://agenthub.example.com/api/jobs?limit=200',
      { credentials: 'include' },
    );
  });

  it('loads all pending interactions for the native notification guard', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>(async () =>
      jsonResponse({ items: [] }),
    );
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.listPermissions(undefined, 'pending');

    expect(fetcher).toHaveBeenCalledWith(
      'https://agenthub.example.com/api/permissions?status=pending',
      { credentials: 'include' },
    );
  });

  it('loads older timeline pages with a stable created-at and sequence cursor', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>(async () =>
      jsonResponse({ items: [], has_more: false }),
    );
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.getSessionTimeline('session/1', {
      beforeCreatedAt: '2026-07-11T10:01:00Z',
      beforeSeq: 12,
      limit: 50,
    });

    expect(fetcher).toHaveBeenCalledWith(
      'https://agenthub.example.com/api/sessions/session%2F1/timeline?limit=50&before_created_at=2026-07-11T10%3A01%3A00Z&before_seq=12',
      { credentials: 'include' },
    );
  });

  it('sends replies, resolves interactions, and terminates with CSRF protection', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'job-1', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ permission: { permission_id: 'permission-1', status: 'answered' } }))
      .mockResolvedValueOnce(jsonResponse({ session: { session_id: 'session-1', status: 'terminated' } }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await api.sendSessionInput(
      'session-1',
      {
        prompt: '第一行\n第二行',
        attachments: [{ filename: 'screen.png', content_type: 'image/png', data_base64: 'aW1hZ2U=' }],
      },
      'csrf-token',
    );
    await api.respondPermission(
      'permission-1',
      'answer',
      { answers: { direction: { choice: 'direction:0', label: '先做 UI' } } },
      'csrf-token',
    );
    await api.terminateSession('session-1', 'csrf-token');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/sessions/session-1/input',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({
          prompt: '第一行\n第二行',
          attachments: [{ filename: 'screen.png', content_type: 'image/png', data_base64: 'aW1hZ2U=' }],
        }),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/permissions/permission-1/respond',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({
          action: 'answer',
          response: { answers: { direction: { choice: 'direction:0', label: '先做 UI' } } },
        }),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      3,
      'https://agenthub.example.com/api/sessions/session-1/terminate',
      expect.objectContaining({
        method: 'POST',
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
  });

  it('marks every pending notification read with CSRF protection', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>(async () =>
      jsonResponse({ updated: 3 }),
    );
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    await expect(api.markAllNotificationsRead('csrf-token')).resolves.toEqual({ updated: 3 });

    expect(fetcher).toHaveBeenCalledWith(
      'https://agenthub.example.com/api/notifications/read-all',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({}),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
  });

  it('exposes the full session lifecycle with scoped CSRF-protected requests', async () => {
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'start-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'fork-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ job: { job_id: 'btw-job', status: 'queued' } }))
      .mockResolvedValueOnce(jsonResponse({ session: { session_id: 'session/1', title: '新的标题' } }))
      .mockResolvedValueOnce(jsonResponse({ session: { session_id: 'session/1', controls: { model: 'gpt-5.6' } } }))
      .mockResolvedValueOnce(jsonResponse({ session: { session_id: 'session/1', archived_at: '2026-07-19T00:00:00Z' } }))
      .mockResolvedValueOnce(jsonResponse({ session: { session_id: 'session/1', archived_at: null } }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);
    const startPayload = {
      worker_id: 'worker-main',
      backend: 'codex',
      workspace_root: 'E:/Work/AgentHub-OSS',
      namespace: 'default',
      prompt: '创建一个新会话',
      title: '移动端新会话',
      controls: { model: 'gpt-5.6' },
    };

    await api.startSession(startPayload, 'csrf-token');
    await api.forkSession('session/1', { prompt: '从这里继续分支', backend: 'claude' }, 'csrf-token');
    await api.askSessionBtw('session/1', { prompt: '顺便确认一个问题' }, 'csrf-token');
    await api.renameSession('session/1', '新的标题', 'csrf-token');
    await api.updateSessionControls('session/1', { model: 'gpt-5.6', approval_mode: 'on-request' }, 'csrf-token');
    await api.archiveSession('session/1', 'csrf-token');
    await api.unarchiveSession('session/1', 'csrf-token');

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://agenthub.example.com/api/sessions/start',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify(startPayload),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      2,
      'https://agenthub.example.com/api/sessions/session%2F1/fork',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ prompt: '从这里继续分支', backend: 'claude' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      3,
      'https://agenthub.example.com/api/sessions/session%2F1/btw',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ prompt: '顺便确认一个问题' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      4,
      'https://agenthub.example.com/api/sessions/session%2F1/rename',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ custom_title: '新的标题' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      5,
      'https://agenthub.example.com/api/sessions/session%2F1/controls',
      expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ model: 'gpt-5.6', approval_mode: 'on-request' }) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      6,
      'https://agenthub.example.com/api/sessions/session%2F1/archive',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({}) }),
    );
    expect(fetcher).toHaveBeenNthCalledWith(
      7,
      'https://agenthub.example.com/api/sessions/session%2F1/unarchive',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({}) }),
    );
  });

  it('submits native audio for server-side transcription', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>(async () =>
      jsonResponse({ text: '识别后的文字', diagnostics: { input_bytes: 12 } }),
    );
    const api = createMobileApi('https://agenthub.example.com', fetcher);
    const payload = {
      filename: 'voice.m4a',
      content_type: 'audio/mp4',
      data_base64: 'YXVkaW8=',
      duration_ms: 1600,
      chunk_count: 1,
      language: 'zh-CN',
    };

    await api.transcribeVoice(payload, 'csrf-token');

    expect(fetcher).toHaveBeenCalledWith(
      'https://agenthub.example.com/api/voice/transcribe',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify(payload),
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
  });

  it('rejects cross-origin, protocol-relative, or non-root download ticket URLs in absoluteServerUrl', async () => {
    expect(resolveAbsoluteServerUrl('https://agenthub.example.com', '/api/download?sig=1')).toBe(
      'https://agenthub.example.com/api/download?sig=1',
    );
    expect(() => resolveAbsoluteServerUrl('https://agenthub.example.com', 'https://evil.example/payload')).toThrow();
    expect(() => resolveAbsoluteServerUrl('https://agenthub.example.com', '//evil.example/payload')).toThrow();
    expect(() => resolveAbsoluteServerUrl('https://agenthub.example.com', 'javascript:alert(1)')).toThrow();
    expect(() => resolveAbsoluteServerUrl('https://agenthub.example.com', '/\\evil.example/payload')).toThrow();

    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>(async () =>
      jsonResponse({
        download_url: 'https://evil.example/steal',
        expires_at: 1,
      }),
    );
    const api = createMobileApi('https://agenthub.example.com', fetcher);
    await expect(api.createWorkspaceFileDownloadTicket('xfr-evil', 'csrf')).rejects.toThrow();
  });
});

describe('mobile API hosted account entry', () => {
  const hostedAuth = {
    user: { id: 'user-9', email: 'new@example.com', role: 'owner' },
    csrf_token: 'csrf-new',
    space: { space_id: 'personal-9', name: '个人空间', slug: 'personal-9', mode: 'personal', role: 'owner' },
  };

  it('reads the hosted capabilities of the configured server without an account', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>().mockResolvedValue(
      jsonResponse({ enabled: true, registration_enabled: true, cloud_enabled: true, verification_required: false }),
    );
    const api = createMobileApi('https://cloud.agenthub-fixture.dev', fetcher, null);

    await expect(api.getHostedStatus()).resolves.toEqual({
      enabled: true,
      registration_enabled: true,
      cloud_enabled: true,
      verification_required: false,
    });
    expect(fetcher).toHaveBeenCalledWith('https://cloud.agenthub-fixture.dev/api/auth/hosted', { credentials: 'include' });
  });

  it('treats older, self-hosted, or malformed servers as not offering hosted registration', async () => {
    const disabled = {
      enabled: false,
      registration_enabled: false,
      cloud_enabled: false,
      verification_required: true,
    };
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ detail: 'Not Found' }, 404))
      .mockResolvedValueOnce(jsonResponse({ detail: 'Method Not Allowed' }, 405))
      .mockResolvedValueOnce(jsonResponse({ detail: 'Not Implemented' }, 501))
      .mockResolvedValueOnce(jsonResponse({ enabled: false, registration_enabled: true, cloud_enabled: true }))
      .mockResolvedValueOnce(jsonResponse(['unexpected']))
      .mockResolvedValueOnce(jsonResponse({ enabled: 'yes', registration_enabled: 1 }));
    const api = createMobileApi('https://agenthub.example.com', fetcher);

    for (let attempt = 0; attempt < 6; attempt += 1) {
      await expect(api.getHostedStatus()).resolves.toEqual(disabled);
    }
  });

  it('surfaces hosted status failures instead of guessing', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ detail: { code: 'UNAVAILABLE', message: 'down' } }, 503))
      .mockRejectedValueOnce(new TypeError('fetch failed'));
    const api = createMobileApi('https://cloud.agenthub-fixture.dev', fetcher);

    await expect(api.getHostedStatus()).rejects.toMatchObject({ status: 503 });
    await expect(api.getHostedStatus()).rejects.toThrow('无法连接服务器，请检查网络或服务器地址后重试。');
  });

  it('requests an email verification code with the address only in the request body', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ ok: true, expires_in_seconds: 600, resend_after_seconds: 45 }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));
    const api = createMobileApi('https://cloud.agenthub-fixture.dev', fetcher);

    await expect(api.requestRegistrationCode('new@example.com')).resolves.toEqual({ resend_after_seconds: 45 });
    await expect(api.requestRegistrationCode('new@example.com')).resolves.toEqual({ resend_after_seconds: null });
    expect(fetcher).toHaveBeenCalledWith(
      'https://cloud.agenthub-fixture.dev/api/auth/register/request',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
        body: JSON.stringify({ email: 'new@example.com' }),
      }),
    );
    expect(new Headers(fetcher.mock.calls[0]?.[1]?.headers).has('X-AgentHub-Space')).toBe(false);
  });

  it('registers, adopts the new session like a login, and scopes later requests to the personal Space', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse(hostedAuth))
      .mockResolvedValueOnce(jsonResponse({ items: [] }));
    const api = createMobileApi('https://cloud.agenthub-fixture.dev', fetcher, 'stale-space');

    await expect(
      api.register({ email: 'new@example.com', password: 'correct horse battery', code: '482913' }),
    ).resolves.toMatchObject({ csrf_token: 'csrf-new', user: { id: 'user-9', role: 'owner' } });
    await api.listSessions();

    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      'https://cloud.agenthub-fixture.dev/api/auth/register',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
        body: JSON.stringify({ email: 'new@example.com', password: 'correct horse battery', code: '482913' }),
      }),
    );
    expect(String(fetcher.mock.calls[0]?.[0])).not.toContain('?');
    expect(new Headers(fetcher.mock.calls[0]?.[1]?.headers).has('X-AgentHub-Space')).toBe(false);
    expect(new Headers(fetcher.mock.calls[1]?.[1]?.headers).get('X-AgentHub-Space')).toBe('personal-9');
  });

  it('omits the verification code when the server does not require one', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>().mockResolvedValue(jsonResponse(hostedAuth));
    const api = createMobileApi('https://cloud.agenthub-fixture.dev', fetcher);

    await api.register({ email: 'new@example.com', password: 'correct horse battery' });

    expect(JSON.parse(String(fetcher.mock.calls[0]?.[1]?.body))).toEqual({
      email: 'new@example.com',
      password: 'correct horse battery',
    });
  });

  it('reports registration rejections and never treats them as a signed-in session', async () => {
    const fetcher = jest.fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValueOnce(jsonResponse({ detail: { code: 'INVALID_VERIFICATION_CODE', message: 'Invalid code' } }, 400))
      .mockResolvedValueOnce(jsonResponse({ ...hostedAuth, space: null }));
    const api = createMobileApi('https://cloud.agenthub-fixture.dev', fetcher);

    await expect(
      api.register({ email: 'new@example.com', password: 'correct horse battery', code: '000000' }),
    ).rejects.toMatchObject({ status: 400, code: 'INVALID_VERIFICATION_CODE' });
    await expect(
      api.register({ email: 'new@example.com', password: 'correct horse battery', code: '482913' }),
    ).rejects.toMatchObject({ status: 403, code: 'SPACE_REQUIRED' });
  });
});
