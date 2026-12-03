import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { OpenAgentModal } from './OpenAgentModal';
import { AGENT_POOL_PROVIDERS } from '../work-os/AgentPoolPanel';

const jsonResponse = (body: unknown, status = 200) =>
  Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    }),
  );

describe('OpenAgentModal', () => {
  const writeText = vi.fn<(text: string) => Promise<void>>(async () => undefined);

  beforeEach(() => {
    writeText.mockClear();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('lists connectors, creates HTTPS and local-dev connectors with aligned wire fields, and deletes connectors for Space admins', async () => {
    const connectors = [
      {
        connector_id: 'conn-1',
        display_name: 'Internal Research Gateway',
        backend_id: 'open:research-gw',
        transport: 'openai-chat',
        endpoint_url: 'https://gateway.example.com/v1',
        default_model: 'deepseek-r1',
        status: 'ready',
      },
    ];
    const postedBodies: Array<Record<string, unknown>> = [];
    const onConnectorsChanged = vi.fn();
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url === '/api/open-agents/v1/connectors' && method === 'GET') {
        return jsonResponse({ items: [...connectors] });
      }
      if (url === '/api/open-agents/v1/spec' && method === 'GET') {
        return jsonResponse({
          protocol: 'aoap',
          version: 'v1',
          protocol_version: 'aoap.v1',
          connector_transports: ['openai-chat', 'http-sse', 'webhook'],
        });
      }
      if (url === '/api/open-agents/v1/connectors' && method === 'POST') {
        expect(init?.headers).toMatchObject({
          'X-CSRF-Token': 'csrf-admin',
          'X-AgentHub-Space': 'space-alpha',
        });
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        postedBodies.push(body);
        const created = {
          connector_id: `conn-${connectors.length + 1}`,
          display_name: String(body.display_name),
          backend_id: String(body.backend_id),
          transport: String(body.transport),
          endpoint_url: String(body.endpoint_url),
          default_model: String(body.default_model ?? ''),
          status: 'ready',
        };
        connectors.push(created);
        return jsonResponse({ connector: created }, 200);
      }
      if (url === '/api/open-agents/v1/connectors/conn-1' && method === 'DELETE') {
        expect(init?.headers).toMatchObject({
          'X-CSRF-Token': 'csrf-admin',
          'X-AgentHub-Space': 'space-alpha',
        });
        const index = connectors.findIndex((item) => item.connector_id === 'conn-1');
        if (index >= 0) connectors.splice(index, 1);
        return jsonResponse({ deleted: true });
      }
      return jsonResponse({}, 404);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <OpenAgentModal
        spaceId="space-alpha"
        csrfToken="csrf-admin"
        locale="zh-CN"
        canManage
        onClose={vi.fn()}
        onConnectorsChanged={onConnectorsChanged}
      />,
    );

    expect(await screen.findByText('Internal Research Gateway')).toBeInTheDocument();
    expect(screen.getByText('open:research-gw')).toBeInTheDocument();
    expect(screen.getByText('AOAP v1')).toBeInTheDocument();

    const protocolSelect = screen.getByLabelText('协议类型') as HTMLSelectElement;
    expect(Array.from(protocolSelect.options).map((o) => o.value)).toEqual([
      'openai-chat',
      'http-sse',
      'webhook',
    ]);

    fireEvent.change(screen.getByLabelText('名称'), { target: { value: 'Release Audit Bot' } });
    fireEvent.change(screen.getByLabelText('协议类型'), { target: { value: 'http-sse' } });

    // Reject insecure remote HTTP and IPv6 loopback [::1]
    fireEvent.change(screen.getByLabelText('HTTPS 接口地址'), { target: { value: 'http://insecure.example.com/v1' } });
    fireEvent.click(screen.getByRole('button', { name: '添加连接器' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('HTTPS');

    fireEvent.change(screen.getByLabelText('HTTPS 接口地址'), { target: { value: 'http://[::1]:8787/aoap' } });
    fireEvent.click(screen.getByRole('button', { name: '添加连接器' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('HTTPS');

    fireEvent.change(screen.getByLabelText('HTTPS 接口地址'), { target: { value: 'https://audit-bot.example.com/aoap' } });
    fireEvent.change(screen.getByLabelText('默认模型 (可选)'), { target: { value: 'audit-v2' } });
    fireEvent.change(screen.getByLabelText('API Key (加密存储，可选)'), { target: { value: 'sk-secret-key' } });
    fireEvent.click(screen.getByRole('button', { name: '添加连接器' }));

    expect(await screen.findByText('Release Audit Bot')).toBeInTheDocument();
    expect(screen.getByText('open:release-audit-bot')).toBeInTheDocument();
    expect(postedBodies[0]).toEqual({
      backend_id: 'open:release-audit-bot',
      display_name: 'Release Audit Bot',
      transport: 'http-sse',
      endpoint_url: 'https://audit-bot.example.com/aoap',
      default_model: 'audit-v2',
      api_key: 'sk-secret-key',
    });
    expect(screen.getByLabelText('API Key (加密存储，可选)')).toHaveValue('');
    expect(onConnectorsChanged).toHaveBeenCalledTimes(1);

    // Local dev http://localhost passes allow_local_dev: true and respects custom backend_id
    fireEvent.change(screen.getByLabelText('名称'), { target: { value: 'Local Ollama Proxy' } });
    fireEvent.change(screen.getByLabelText('后端标识'), { target: { value: 'open:ollama-local' } });
    fireEvent.change(screen.getByLabelText('协议类型'), { target: { value: 'openai-chat' } });
    fireEvent.change(screen.getByLabelText('HTTPS 接口地址'), { target: { value: 'http://localhost:11434/v1' } });
    fireEvent.click(screen.getByRole('button', { name: '添加连接器' }));

    expect(await screen.findByText('Local Ollama Proxy')).toBeInTheDocument();
    expect(postedBodies[1]).toEqual({
      backend_id: 'open:ollama-local',
      display_name: 'Local Ollama Proxy',
      transport: 'openai-chat',
      endpoint_url: 'http://localhost:11434/v1',
      allow_local_dev: true,
    });

    fireEvent.click(screen.getByRole('button', { name: '删除连接器 Internal Research Gateway' }));
    await waitFor(() => {
      expect(screen.queryByText('Internal Research Gateway')).not.toBeInTheDocument();
    });
    expect(onConnectorsChanged).toHaveBeenCalledTimes(3);
  });

  it('provides CLI adapter manifests matching parse_adapter_manifest and Ingest API snippets matching OpenAgentIngestIn', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/open-agents/v1/connectors') return jsonResponse({ items: [] });
        if (url === '/api/open-agents/v1/spec') return jsonResponse({ protocol: 'aoap', version: 'v1' });
        return jsonResponse({}, 404);
      }),
    );

    render(
      <OpenAgentModal
        spaceId="space-beta"
        csrfToken="csrf-viewer"
        locale="zh-CN"
        canManage={false}
        onClose={vi.fn()}
      />,
    );

    expect(await screen.findByText(/仅空间管理员或所有者可新增与删除开放连接器/)).toBeInTheDocument();
    expect(screen.queryByRole('form', { name: '新增开放连接器' })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: /本地 CLI 插件与主动推送/ }));
    expect(screen.getByLabelText('CLI adapter manifest')).toHaveTextContent('"protocol": "aoap-jsonl"');

    fireEvent.click(screen.getByRole('button', { name: 'acp' }));
    expect(screen.getByLabelText('CLI adapter manifest')).toHaveTextContent('"protocol": "acp"');

    fireEvent.click(screen.getByRole('button', { name: '复制 CLI 插件模板' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    const parsedManifest = JSON.parse(writeText.mock.calls[0]?.[0] ?? '{}');
    expect(parsedManifest).toEqual({
      id: 'open:custom-agent',
      display_name: 'Custom Internal Agent',
      protocol: 'acp',
      command: ['custom-agent'],
      start_args: ['acp', '--workspace', '{workspace_root}'],
      resume_args: ['resume', '{session_id}', '--workspace', '{workspace_root}'],
      models: ['default'],
    });

    // Verify cURL snippet matches OpenAgentIngestIn
    const curlText = screen.getByLabelText('Ingest API snippet').textContent ?? '';
    expect(curlText).toContain('"session_id": "run-2026-001"');
    expect(curlText).toContain('"timeline_items": [');
    expect(curlText).not.toContain('"runtime_session_ref"');
    expect(curlText).not.toContain('"events"');

    // Verify Python snippet matches OpenAgentIngestIn
    fireEvent.click(screen.getByRole('button', { name: 'Python' }));
    expect(screen.getByLabelText('Ingest API snippet')).toHaveTextContent('/api/open-agents/v1/ingest');
    expect(screen.getByLabelText('Ingest API snippet')).toHaveTextContent('space-beta');

    fireEvent.click(screen.getByRole('button', { name: '复制推送示例' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(2));
    const pythonSnippet = writeText.mock.calls[1]?.[0] ?? '';
    expect(pythonSnippet).toContain('/api/open-agents/v1/ingest');
    expect(pythonSnippet).toContain('"session_id": "run-2026-001"');
    expect(pythonSnippet).toContain('"timeline_items": [');
    expect(pythonSnippet).not.toContain('"events"');
  });

  it('streams live SSE tokens progressively for connector turns and exposes full multi-CLI providers in Agent Pool', async () => {
    expect(AGENT_POOL_PROVIDERS).toEqual(
      expect.arrayContaining([
        'codex',
        'claude',
        'agy',
        'grok',
        'gemini',
        'dsh',
        'qwen',
        'workbuddy',
        'codebuddy',
      ]),
    );

    const encoder = new TextEncoder();
    let releaseSecondChunk!: () => void;
    const secondChunkGate = new Promise<void>((resolve) => {
      releaseSecondChunk = resolve;
    });
    const capturedStreamRequests: Array<{
      url: string;
      body: Record<string, unknown>;
      headers: HeadersInit | undefined;
    }> = [];

    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url === '/api/open-agents/v1/connectors' && method === 'GET') {
        return jsonResponse({
          items: [
            {
              connector_id: 'stream-gw',
              display_name: 'Streaming Gateway',
              backend_id: 'open:stream-gw',
              transport: 'http-sse',
              endpoint_url: 'https://stream.example.com/aoap',
              status: 'ready',
            },
          ],
        });
      }
      if (url === '/api/open-agents/v1/spec' && method === 'GET') {
        return jsonResponse({ protocol: 'aoap', version: 'v1' });
      }
      if (url === '/api/open-agents/v1/connectors/stream-gw/turns/stream' && method === 'POST') {
        capturedStreamRequests.push({
          url,
          body: JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>,
          headers: init?.headers,
        });
        const stream = new ReadableStream<Uint8Array>({
          async start(controller) {
            controller.enqueue(encoder.encode('event: delta\ndata: {"text":"第一段流式"}\n\n'));
            await secondChunkGate;
            controller.enqueue(encoder.encode('event: delta\ndata: {"text":" · 第二段完成"}\n\n'));
            controller.enqueue(
              encoder.encode(
                'event: done\ndata: {"session_id":"oas-stream-99","text":"第一段流式 · 第二段完成"}\n\n',
              ),
            );
            controller.close();
          },
        });
        return Promise.resolve(
          new Response(stream, {
            status: 200,
            headers: { 'Content-Type': 'text/event-stream' },
          }),
        );
      }
      return jsonResponse({}, 404);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <OpenAgentModal
        spaceId="space-stream"
        csrfToken="csrf-stream"
        locale="zh-CN"
        canManage
        onClose={vi.fn()}
      />,
    );

    expect(await screen.findByText('Streaming Gateway')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '测试连接器 Streaming Gateway' }));

    fireEvent.change(screen.getByLabelText('测试消息'), {
      target: { value: '检查连接器实时流' },
    });
    fireEvent.change(screen.getByLabelText('只读工作区机器 ID (可选)'), {
      target: { value: 'win-dev-1' },
    });
    fireEvent.change(screen.getByLabelText('只读工作区路径 (可选)'), {
      target: { value: 'E:/work/AgentHub' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送流式测试' }));

    // Verify progressive chunk #1 renders BEFORE chunk #2 finishes streaming!
    await waitFor(() => {
      expect(screen.getByLabelText('实时流式输出')).toHaveTextContent('第一段流式');
    });
    expect(screen.getByLabelText('实时流式输出')).not.toHaveTextContent('第二段完成');

    releaseSecondChunk();

    await waitFor(() => {
      expect(screen.getByLabelText('实时流式输出')).toHaveTextContent('第一段流式 · 第二段完成');
    });
    expect(await screen.findByText('会话: oas-stream-99')).toBeInTheDocument();
    expect(capturedStreamRequests[0]?.body).toEqual({
      prompt: '检查连接器实时流',
      workspace_context: {
        worker_id: 'win-dev-1',
        workspace_root: 'E:/work/AgentHub',
      },
    });
  });
});
