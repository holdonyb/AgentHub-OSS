import { describe, expect, it, vi } from 'vitest';
import { AgentHubApiError, createAgentHubClient, normalizeServerUrl } from './index';

describe('client-core HTTP transport', () => {
  it('normalizes HTTPS and explicitly allowed private HTTP servers', () => {
    expect(normalizeServerUrl(' https://agenthub.example.com/ ')).toBe('https://agenthub.example.com');
    expect(normalizeServerUrl('http://100.64.0.5:43080')).toBeNull();
    expect(normalizeServerUrl('http://100.64.0.5:43080', { allowInsecure: true })).toBe(
      'http://100.64.0.5:43080',
    );
    expect(normalizeServerUrl('file:///tmp/agenthub')).toBeNull();
  });

  it('uses bearer auth without cookie credentials for native clients', async () => {
    const fetcher = vi.fn(async () =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const client = createAgentHubClient({
      baseUrl: 'https://agenthub.example.com/',
      fetcher,
      getBearerToken: async () => 'device-token',
    });

    await expect(client.post<{ ok: boolean }>('/api/test', { value: 1 })).resolves.toEqual({ ok: true });
    expect(fetcher).toHaveBeenCalledWith(
      'https://agenthub.example.com/api/test',
      expect.objectContaining({
        method: 'POST',
        credentials: 'omit',
        headers: expect.objectContaining({
          Authorization: 'Bearer device-token',
          'Content-Type': 'application/json',
        }),
        body: JSON.stringify({ value: 1 }),
      }),
    );
  });

  it('uses cookie credentials and CSRF for the web client', async () => {
    const fetcher = vi.fn(async () =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const client = createAgentHubClient({ fetcher });

    await client.patch('/api/settings', { enabled: true }, { csrfToken: 'csrf-token' });
    expect(fetcher).toHaveBeenCalledWith(
      '/api/settings',
      expect.objectContaining({
        method: 'PATCH',
        credentials: 'include',
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-token' }),
      }),
    );
  });

  it('uploads raw bodies without JSON encoding them', async () => {
    const fetcher = vi.fn(async () =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const client = createAgentHubClient({ fetcher });
    const file = new Blob(['remote workspace'], { type: 'text/plain' });

    await expect(
      client.putRaw<{ ok: boolean }>('/api/workspaces/files/transfers/xfr-1/content', file, {
        csrfToken: 'csrf-token',
        headers: { 'Content-Type': 'text/plain' },
      }),
    ).resolves.toEqual({ ok: true });

    expect(fetcher).toHaveBeenCalledWith(
      '/api/workspaces/files/transfers/xfr-1/content',
      expect.objectContaining({
        method: 'PUT',
        credentials: 'include',
        headers: expect.objectContaining({
          'Content-Type': 'text/plain',
          'X-CSRF-Token': 'csrf-token',
        }),
        body: file,
      }),
    );
  });

  it('resolves the global fetch implementation at request time', async () => {
    const originalFetch = globalThis.fetch;
    const client = createAgentHubClient();
    const replacement = vi.fn(async () =>
      new Response(JSON.stringify({ source: 'replacement' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    globalThis.fetch = replacement;
    try {
      await expect(client.get('/api/runtime-fetch')).resolves.toEqual({ source: 'replacement' });
      expect(replacement).toHaveBeenCalledOnce();
    } finally {
      globalThis.fetch = originalFetch;
    }
  });

  it('preserves the existing web GET request shape', async () => {
    const fetcher = vi.fn(async () =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const client = createAgentHubClient({ fetcher });

    const request = client.get('/api/workers');

    expect(fetcher).toHaveBeenCalledWith('/api/workers', { credentials: 'include' });
    await expect(request).resolves.toEqual({ ok: true });
  });

  it('returns structured API errors and supports empty responses', async () => {
    const responses = [
      new Response(JSON.stringify({ detail: { message: 'Worker offline', code: 'WORKER_OFFLINE' } }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      }),
      new Response(null, { status: 204 }),
    ];
    const client = createAgentHubClient({ fetcher: vi.fn(async () => responses.shift()!) });

    await expect(client.get('/api/fail')).rejects.toMatchObject({
      status: 409,
      code: 'WORKER_OFFLINE',
      message: 'Worker offline',
    });
    await expect(client.get('/api/empty')).resolves.toBeUndefined();
  });

  it('reads Runtime Fabric projection and falls back on old or disabled servers', async () => {
    const responses = [
      new Response(JSON.stringify({ projection: { protocol_version: '1', revision: 7 } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
      new Response(JSON.stringify({ detail: { code: 'RUNTIME_PROJECTION_UNAVAILABLE' } }), {
        status: 404,
        headers: { 'Content-Type': 'application/json' },
      }),
      new Response(null, { status: 426 }),
    ];
    const fetcher = vi.fn(async () => responses.shift()!);
    const client = createAgentHubClient({ fetcher });

    await expect(client.getRuntimeProjection('session/with spaces')).resolves.toMatchObject({
      protocol_version: '1',
      revision: 7,
    });
    await expect(client.getRuntimeProjection('legacy-session')).resolves.toBeNull();
    await expect(client.getRuntimeProjection('legacy-session')).resolves.toBeNull();
    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      '/api/sessions/session%2Fwith%20spaces/runtime-projection/v1',
      { credentials: 'include' },
    );
  });

  it('does not hide projection authorization or server failures', async () => {
    const responses = [
      new Response(JSON.stringify({ detail: { code: 'FORBIDDEN', message: 'Forbidden' } }), {
        status: 403,
        headers: { 'Content-Type': 'application/json' },
      }),
      new Response(JSON.stringify({ detail: { code: 'RUNTIME_READ_FAILED', message: 'failed' } }), {
        status: 500,
        headers: { 'Content-Type': 'application/json' },
      }),
    ];
    const client = createAgentHubClient({ fetcher: vi.fn(async () => responses.shift()!) });

    await expect(client.getRuntimeProjection('session')).rejects.toMatchObject({ status: 403 });
    await expect(client.getRuntimeProjection('session')).rejects.toMatchObject({ status: 500 });
  });

  it('reads Work Graph snapshots and falls back only on capability absence', async () => {
    const graph = {
      schema: 'work-graph.project-graph.v2' as const,
      project: {
        project_id: 'prj-1', name: 'AgentHub', description_markdown: '',
        version: 1, graph_version: 4, archived: false,
      },
      graph_version: 4,
      items: [], relations: [], next_cursor: null,
    };
    const responses = [
      new Response(JSON.stringify(graph), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      }),
      new Response(JSON.stringify({ detail: { code: 'WORK_GRAPH_DISABLED' } }), {
        status: 404, headers: { 'Content-Type': 'application/json' },
      }),
      new Response(null, { status: 426 }),
      new Response(JSON.stringify({ detail: { code: 'FORBIDDEN' } }), {
        status: 403, headers: { 'Content-Type': 'application/json' },
      }),
    ];
    const fetcher = vi.fn(async () => responses.shift()!);
    const client = createAgentHubClient({ fetcher });

    await expect(client.getWorkProjectGraph('project/with spaces')).resolves.toEqual(graph);
    await expect(client.getWorkProjectGraph('legacy')).resolves.toBeNull();
    await expect(client.getWorkProjectGraph('legacy')).resolves.toBeNull();
    await expect(client.getWorkProjectGraph('private')).rejects.toMatchObject({ status: 403 });
    expect(fetcher).toHaveBeenNthCalledWith(
      1,
      '/api/work-graph/v2/projects/project%2Fwith%20spaces/graph',
      { credentials: 'include' },
    );
  });

  it('reads a Work detail using an encoded task-head identity', async () => {
    const detail = {
      schema: 'work-graph.task-detail.v2' as const,
      task: {
        task_head_id: 'wth-1', task_id: 'tsk-1', project_id: 'prj-1',
        version: 1, projection_revision: 0, lifecycle_state: 'active' as const,
        execution_state: 'not_started' as const, review_state: 'not_requested' as const,
        attention_state: 'none' as const, current_run_id: null, title: 'Work',
        brief_markdown: '', acceptance_criteria: [], criterion_digest: 'a'.repeat(64),
      },
      runs: [], steps: [], dependencies: [], checkpoints: [], handoffs: [],
      evidence: [], reviews: [],
    };
    const fetcher = vi.fn(async () => new Response(JSON.stringify(detail), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    }));
    const client = createAgentHubClient({ fetcher });

    await expect(client.getWorkTaskDetail('head/one')).resolves.toEqual(detail);
    expect(fetcher).toHaveBeenCalledWith(
      '/api/work-graph/v2/tasks/head%2Fone',
      { credentials: 'include' },
    );
  });
});
