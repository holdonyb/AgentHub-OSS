import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Check, Copy, Globe, Play, Plug, Plus, RefreshCw, Send, TerminalSquare, Trash2, X } from 'lucide-react';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiDelete, apiGet, apiPost } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import './open-agents.css';

export type OpenAgentTransport = 'openai-chat' | 'http-sse' | 'webhook';
export type CliAdapterProtocol = 'acp' | 'aoap-jsonl' | 'stream-json';
export type IngestSnippetLang = 'curl' | 'python';

export interface OpenAgentConnector {
  connector_id?: string;
  id?: string;
  display_name: string;
  backend_id: string;
  transport: OpenAgentTransport | string;
  endpoint_url: string;
  default_model?: string | null;
  has_api_key?: boolean;
  status?: string;
  created_at?: string;
}

export interface OpenAgentSpec {
  protocol?: string;
  version?: string;
  protocol_version?: string;
  transports?: string[];
  supported_transports?: string[];
  connector_transports?: string[];
  cli_adapter_dir?: string;
  ingest_endpoint?: string;
}

export interface OpenAgentModalProps {
  spaceId: string;
  csrfToken?: string;
  locale: LocaleCode;
  canManage: boolean;
  onClose: () => void;
  onConnectorsChanged?: () => void;
}

function connectorIdentifier(item: OpenAgentConnector): string {
  return item.connector_id || item.id || item.backend_id;
}

export function deriveOpenBackendId(displayName: string, explicitBackendId = ''): string {
  const explicit = explicitBackendId.trim().toLowerCase();
  if (explicit) {
    const cleaned = explicit.replace(/[^a-z0-9._:-]+/g, '-').replace(/^[-._:]+|[-._:]+$/g, '');
    if (cleaned) {
      return cleaned.includes(':') ? cleaned.slice(0, 64) : `open:${cleaned}`.slice(0, 64);
    }
  }
  const slug = displayName
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^[-._]+|[-._]+$/g, '')
    .slice(0, 56);
  return slug && /^[a-z0-9]/.test(slug) ? `open:${slug}` : 'open:custom-agent';
}

function isLocalDevHttpEndpoint(raw: string): boolean {
  try {
    const url = new URL(raw.trim());
    return url.protocol === 'http:' && (url.hostname === 'localhost' || url.hostname === '127.0.0.1');
  } catch {
    return false;
  }
}

function isValidConnectorEndpoint(raw: string): boolean {
  const value = raw.trim();
  if (!value || value.length > 2048) return false;
  try {
    const url = new URL(value);
    if (url.username || url.password || url.hash) return false;
    if (url.hostname === '[::1]' || url.hostname === '::1') return false;
    if (url.protocol === 'https:') return true;
    return isLocalDevHttpEndpoint(value);
  } catch {
    return false;
  }
}

export function buildCliAdapterManifest(protocol: CliAdapterProtocol): string {
  const startArgsByProtocol: Record<CliAdapterProtocol, string[]> = {
    acp: ['acp', '--workspace', '{workspace_root}'],
    'aoap-jsonl': ['run', '--format', 'aoap-jsonl', '--workspace', '{workspace_root}'],
    'stream-json': ['exec', '--output-format', 'stream-json', '--cwd', '{workspace_root}'],
  };
  return JSON.stringify(
    {
      id: 'open:custom-agent',
      display_name: 'Custom Internal Agent',
      protocol,
      command: ['custom-agent'],
      start_args: startArgsByProtocol[protocol],
      resume_args: ['resume', '{session_id}', '--workspace', '{workspace_root}'],
      models: ['default'],
    },
    null,
    2,
  );
}

export function buildIngestSnippet(lang: IngestSnippetLang, origin: string, spaceId?: string): string {
  const endpoint = `${origin.replace(/\/+$/, '')}/api/open-agents/v1/ingest`;
  const effectiveSpace = spaceId || 'default';
  if (lang === 'python') {
    return [
      'import httpx',
      '',
      'resp = httpx.post(',
      `    "${endpoint}",`,
      '    headers={',
      '        "Authorization": "Bearer <YOUR_SPACE_PAT_WITH_SESSIONS_WRITE>",',
      `        "X-AgentHub-Space": "${effectiveSpace}",`,
      '    },',
      '    json={',
      '        "session_id": "run-2026-001",',
      '        "backend": "open:internal-bot",',
      '        "title": "Internal Pipeline Verification",',
      '        "session_role": "primary",',
      '        "status": "running",',
      '        "timeline_items": [',
      '            {"item_type": "assistant_message", "role": "assistant", "text": "Checking deployment health..."}',
      '        ],',
      '    },',
      '    timeout=15.0,',
      ')',
      'resp.raise_for_status()',
    ].join('\n');
  }
  return [
    `curl -X POST "${endpoint}" \\`,
    '  -H "Content-Type: application/json" \\',
    '  -H "Authorization: Bearer <YOUR_SPACE_PAT_WITH_SESSIONS_WRITE>" \\',
    `  -H "X-AgentHub-Space: ${effectiveSpace}" \\`,
    "  -d '{",
    '    "session_id": "run-2026-001",',
    '    "backend": "open:internal-bot",',
    '    "title": "Internal Pipeline Verification",',
    '    "session_role": "primary",',
    '    "status": "running",',
    '    "timeline_items": [',
    '      {"item_type": "assistant_message", "role": "assistant", "text": "Checking deployment health..."}',
    '    ]',
    "  }'",
  ].join('\n');
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to execCommand fallback.
  }
  try {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.position = 'fixed';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    textarea.select();
    const copied = document.execCommand?.('copy') ?? false;
    document.body.removeChild(textarea);
    return Boolean(copied);
  } catch {
    return false;
  }
}

export function OpenAgentModal({
  spaceId,
  csrfToken,
  locale,
  canManage,
  onClose,
  onConnectorsChanged,
}: OpenAgentModalProps) {
  const tr = (cn: string, en: string, tw: string) => pickLocale(locale, cn, en, tw);
  const [activeTab, setActiveTab] = useState<'connectors' | 'cli_ingest'>('connectors');
  const [connectors, setConnectors] = useState<OpenAgentConnector[]>([]);
  const [spec, setSpec] = useState<OpenAgentSpec | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);

  const [displayName, setDisplayName] = useState('');
  const [backendIdInput, setBackendIdInput] = useState('');
  const [transport, setTransport] = useState<OpenAgentTransport>('openai-chat');
  const [endpointUrl, setEndpointUrl] = useState('');
  const [defaultModel, setDefaultModel] = useState('');
  const [apiKey, setApiKey] = useState('');

  const [cliProtocol, setCliProtocol] = useState<CliAdapterProtocol>('aoap-jsonl');
  const [snippetLang, setSnippetLang] = useState<IngestSnippetLang>('curl');
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const [testingConnectorId, setTestingConnectorId] = useState<string | null>(null);
  const [testPrompt, setTestPrompt] = useState('你好，请简要返回当前连接状态。');
  const [testWorkerId, setTestWorkerId] = useState('');
  const [testWorkspaceRoot, setTestWorkspaceRoot] = useState('');
  const [streamingTurn, setStreamingTurn] = useState(false);
  const [streamedText, setStreamedText] = useState('');
  const [streamSessionId, setStreamSessionId] = useState<string | null>(null);
  const [streamError, setStreamError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLElement>(null);
  const busy = saving || Boolean(deletingId) || streamingTurn;
  const spaceHeaders = useMemo<Record<string, string>>(() => {
    const headers: Record<string, string> = {};
    if (spaceId) headers['X-AgentHub-Space'] = spaceId;
    return headers;
  }, [spaceId]);
  const spaceOptions = useMemo(() => ({ headers: spaceHeaders }), [spaceHeaders]);

  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    dialogRef.current?.focus();
    return () => previous?.focus();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadError(null);
    const requestOptions = { headers: spaceHeaders, signal: controller.signal };
    void Promise.all([
      apiGet<{ items?: OpenAgentConnector[]; connectors?: OpenAgentConnector[] } | OpenAgentConnector[]>(
        '/api/open-agents/v1/connectors',
        requestOptions,
      ),
      apiGet<OpenAgentSpec>('/api/open-agents/v1/spec', requestOptions).catch((err) => {
        if (err instanceof AgentHubApiError && err.status === 404) return null;
        throw err;
      }),
    ])
      .then(([connectorsPayload, specPayload]) => {
        if (controller.signal.aborted) return;
        const items = Array.isArray(connectorsPayload)
          ? connectorsPayload
          : connectorsPayload.items ?? connectorsPayload.connectors ?? [];
        setConnectors(items);
        setSpec(specPayload);
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        if (err instanceof AgentHubApiError && err.status === 404) {
          setConnectors([]);
          setSpec(null);
          setLoadError(
            tr(
              '当前服务器尚未开启开放 Agent 连接器接口，你仍可使用本地 CLI 插件配置接入。',
              'Open Agent Connector endpoints are not enabled on this server yet. Local CLI adapter templates remain available.',
              '目前伺服器尚未開啟開放 Agent 連線器介面，你仍可使用本機 CLI 外掛設定接入。',
            ),
          );
          return;
        }
        setLoadError(
          tr(
            '暂时无法读取开放连接器配置，请检查网络或空间权限后重试。',
            'Unable to load Open Agent connectors. Check your connection or Space permissions and try again.',
            '暫時無法讀取開放連線器設定，請檢查網路或空間權限後重試。',
          ),
        );
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [spaceId, revision]);

  const transportLabel = (value: string) => {
    if (value === 'openai-chat' || value === 'openai_compatible') {
      return tr('OpenAI 兼容接口', 'OpenAI-Compatible API', 'OpenAI 相容介面');
    }
    if (value === 'http-sse' || value === 'aoap_http_sse') return 'AOAP HTTP SSE';
    if (value === 'webhook') return 'Webhook';
    return value;
  };

  const handleCreateConnector = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canManage || busy) return;
    const trimmedName = displayName.trim();
    const trimmedEndpoint = endpointUrl.trim();
    if (!trimmedName) {
      setFormError(tr('请填写连接器名称。', 'Enter a connector name.', '請填寫連線器名稱。'));
      return;
    }
    if (!isValidConnectorEndpoint(trimmedEndpoint)) {
      setFormError(
        tr(
          '请输入有效的 HTTPS 接口地址。',
          'Enter a valid HTTPS endpoint URL.',
          '請輸入有效的 HTTPS 介面地址。',
        ),
      );
      return;
    }
    setFormError(null);
    setSaving(true);
    try {
      const payload: Record<string, string | boolean> = {
        backend_id: deriveOpenBackendId(trimmedName, backendIdInput),
        display_name: trimmedName,
        transport,
        endpoint_url: trimmedEndpoint,
      };
      if (isLocalDevHttpEndpoint(trimmedEndpoint)) {
        payload.allow_local_dev = true;
      }
      if (defaultModel.trim()) payload.default_model = defaultModel.trim();
      if (apiKey.trim()) payload.api_key = apiKey.trim();
      await apiPost('/api/open-agents/v1/connectors', payload, csrfToken, spaceOptions);
      setDisplayName('');
      setBackendIdInput('');
      setEndpointUrl('');
      setDefaultModel('');
      setApiKey('');
      setRevision((value) => value + 1);
      onConnectorsChanged?.();
    } catch (err) {
      setFormError(
        err instanceof Error && err.message
          ? err.message
          : tr(
              '未能保存连接器，请核对地址与管理员权限后重试。',
              'Failed to save connector. Verify the endpoint and admin permissions, then try again.',
              '未能儲存連線器，請核對地址與管理員權限後重試。',
            ),
      );
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteConnector = async (item: OpenAgentConnector) => {
    if (!canManage || busy) return;
    const id = connectorIdentifier(item);
    if (!id) return;
    setDeletingId(id);
    setFormError(null);
    try {
      await apiDelete(`/api/open-agents/v1/connectors/${encodeURIComponent(id)}`, csrfToken, spaceOptions);
      setConnectors((current) => current.filter((candidate) => connectorIdentifier(candidate) !== id));
      onConnectorsChanged?.();
    } catch (err) {
      setFormError(
        err instanceof Error && err.message
          ? err.message
          : tr('删除连接器失败，请稍后重试。', 'Failed to delete connector. Try again.', '刪除連線器失敗，請稍後重試。'),
      );
    } finally {
      setDeletingId(null);
    }
  };

  const handleCopy = async (key: string, value: string) => {
    await copyText(value);
    setCopiedKey(key);
    window.setTimeout(() => {
      setCopiedKey((current) => (current === key ? null : current));
    }, 1800);
  };

  const handleStreamConnectorTurn = async (event: FormEvent<HTMLFormElement>, item: OpenAgentConnector) => {
    event.preventDefault();
    const id = connectorIdentifier(item);
    const cleanedPrompt = testPrompt.trim();
    if (!id || !cleanedPrompt || busy) return;

    const trimmedWorker = testWorkerId.trim();
    const trimmedRoot = testWorkspaceRoot.trim();
    if ((trimmedWorker && !trimmedRoot) || (!trimmedWorker && trimmedRoot)) {
      setStreamError(
        tr(
          '关联只读工作区上下文时，请同时填写机器 ID 与工作区路径。',
          'Provide both Worker ID and workspace path when attaching workspace context.',
          '關聯唯讀工作區內容時，請同時填寫機器 ID 與工作區路徑。',
        ),
      );
      return;
    }

    setStreamingTurn(true);
    setStreamError(null);
    setStreamedText('');
    try {
      const headers: Record<string, string> = {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
        ...spaceHeaders,
      };
      if (csrfToken) headers['X-CSRF-Token'] = csrfToken;

      const body: Record<string, unknown> = { prompt: cleanedPrompt };
      if (streamSessionId) body.session_id = streamSessionId;
      if (trimmedWorker && trimmedRoot) {
        body.workspace_context = {
          worker_id: trimmedWorker,
          workspace_root: trimmedRoot,
        };
      }

      const response = await fetch(
        `/api/open-agents/v1/connectors/${encodeURIComponent(id)}/turns/stream`,
        {
          method: 'POST',
          credentials: 'include',
          headers,
          body: JSON.stringify(body),
        },
      );
      if (!response.ok) {
        let message = `HTTP ${response.status}`;
        try {
          const errPayload = (await response.json()) as { detail?: { message?: string } | string };
          if (typeof errPayload?.detail === 'string') message = errPayload.detail;
          else if (errPayload?.detail?.message) message = errPayload.detail.message;
        } catch {
          // Ignore non-JSON error body.
        }
        throw new Error(message);
      }

      const processSseFrame = (rawFrame: string) => {
        const lines = rawFrame.split(/\r?\n/);
        let eventType = 'message';
        const dataLines: string[] = [];
        for (const line of lines) {
          if (line.startsWith('event:')) {
            eventType = line.slice(6).trim();
          } else if (line.startsWith('data:')) {
            dataLines.push(line.slice(5).trimStart());
          }
        }
        if (dataLines.length === 0) return;
        const rawData = dataLines.join('\n');
        let parsed: Record<string, unknown> | null = null;
        try {
          parsed = JSON.parse(rawData) as Record<string, unknown>;
        } catch {
          parsed = null;
        }
        if (eventType === 'delta') {
          const piece = typeof parsed?.text === 'string' ? parsed.text : rawData;
          if (piece) {
            setStreamedText((current) => current + piece);
          }
        } else if (eventType === 'done' && parsed) {
          if (typeof parsed.session_id === 'string' && parsed.session_id) {
            setStreamSessionId(parsed.session_id);
          }
          if (typeof parsed.text === 'string' && parsed.text) {
            setStreamedText((current) => current || String(parsed.text));
          }
        } else if (eventType === 'error') {
          const errMsg =
            typeof parsed?.message === 'string' && parsed.message
              ? parsed.message
              : tr('流式连接中断，请稍后重试。', 'Stream interrupted.', '流式連線中斷，請稍後重試。');
          setStreamError(errMsg);
        }
      };

      if (response.body?.getReader) {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
          let boundary = buffer.indexOf('\n\n');
          while (boundary !== -1) {
            const frame = buffer.slice(0, boundary);
            buffer = buffer.slice(boundary + 2);
            if (frame.trim()) processSseFrame(frame);
            boundary = buffer.indexOf('\n\n');
          }
        }
        buffer += decoder.decode().replace(/\r\n/g, '\n');
        if (buffer.trim()) {
          for (const frame of buffer.split('\n\n')) {
            if (frame.trim()) processSseFrame(frame);
          }
        }
      } else {
        const fullText = (await response.text()).replace(/\r\n/g, '\n');
        for (const frame of fullText.split('\n\n')) {
          if (frame.trim()) processSseFrame(frame);
        }
      }
    } catch (err) {
      setStreamError(
        err instanceof Error && err.message
          ? err.message
          : tr('流式测试请求失败，请检查接口连通性。', 'Failed to stream connector turn.', '流式測試請求失敗，請檢查介面連通性。'),
      );
    } finally {
      setStreamingTurn(false);
    }
  };

  const cliManifestText = useMemo(() => buildCliAdapterManifest(cliProtocol), [cliProtocol]);
  const ingestSnippetText = useMemo(
    () => buildIngestSnippet(snippetLang, window.location.origin, spaceId),
    [snippetLang, spaceId],
  );

  return (
    <div className="open-agents-backdrop" role="presentation">
      <section
        ref={dialogRef}
        tabIndex={-1}
        className="open-agents-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="open-agent-modal-title"
        onKeyDown={(event) => {
          if (event.key === 'Escape' && !busy) {
            event.preventDefault();
            event.stopPropagation();
            onClose();
          }
          if (event.key !== 'Tab') return;
          const controls = Array.from(
            event.currentTarget.querySelectorAll<HTMLElement>(
              'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href]',
            ),
          );
          const first = controls[0];
          const last = controls.at(-1);
          if (!first) return;
          if (event.shiftKey && (document.activeElement === first || document.activeElement === event.currentTarget)) {
            event.preventDefault();
            last?.focus();
          } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus();
          }
        }}
      >
        <header className="open-agents-head">
          <div className="open-agents-title-wrap">
            <span className="open-agents-eyebrow">
              <Plug size={14} aria-hidden="true" />
              {spec?.version ? `AOAP ${spec.version}` : 'AOAP v1'}
            </span>
            <h2 id="open-agent-modal-title">
              {tr('开放 Agent 接入', 'Open Agent Connectors', '開放 Agent 接入')}
            </h2>
            <p>
              {tr(
                '通过标准网关连接器、本地 CLI 插件清单或主动推送接口，将团队自研与第三方 Agent 接入当前空间。',
                'Connect internal and third-party Agents via HTTP/OpenAI-compatible gateways, local CLI adapters, or the live Ingest API.',
                '透過標準閘道連線器、本機 CLI 外掛清單或主動推送介面，將團隊自研與第三方 Agent 接入目前空間。',
              )}
            </p>
          </div>
          <div className="open-agents-head-actions">
            <button
              type="button"
              className="open-agents-secondary-btn"
              disabled={loading || busy}
              aria-label={tr('刷新连接器', 'Refresh connectors', '重新整理連線器')}
              onClick={() => setRevision((value) => value + 1)}
            >
              <RefreshCw size={14} aria-hidden="true" />
              {tr('刷新', 'Refresh', '重新整理')}
            </button>
            <button
              type="button"
              className="open-agents-secondary-btn"
              disabled={busy}
              aria-label={tr('关闭', 'Close', '關閉')}
              onClick={onClose}
            >
              <X size={15} aria-hidden="true" />
              {tr('关闭', 'Close', '關閉')}
            </button>
          </div>
        </header>

        <div className="open-agents-tabs" role="tablist" aria-label={tr('接入方式', 'Integration modes', '接入方式')}>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'connectors'}
            className={activeTab === 'connectors' ? 'selected' : ''}
            onClick={() => setActiveTab('connectors')}
          >
            <Globe size={15} aria-hidden="true" />
            {tr('HTTP / 网关开放连接器', 'HTTP / OpenAI-Compatible Connectors', 'HTTP / 閘道開放連線器')}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'cli_ingest'}
            className={activeTab === 'cli_ingest' ? 'selected' : ''}
            onClick={() => setActiveTab('cli_ingest')}
          >
            <TerminalSquare size={15} aria-hidden="true" />
            {tr('本地 CLI 插件与主动推送', 'CLI Adapter & Ingest API', '本機 CLI 外掛與主動推送')}
          </button>
        </div>

        {activeTab === 'connectors' ? (
          <div className="open-agents-section" role="tabpanel">
            {loading ? (
              <p className="open-agents-hint" role="status">
                {tr('正在读取连接器配置…', 'Loading Open Agent connectors…', '正在讀取連線器設定…')}
              </p>
            ) : null}
            {loadError ? <p className="open-agents-alert" role="alert">{loadError}</p> : null}
            {formError ? <p className="open-agents-alert" role="alert">{formError}</p> : null}

            <div className="open-agents-list" aria-label={tr('已配置连接器', 'Configured connectors', '已設定連線器')}>
              {!loading && connectors.length === 0 ? (
                <p className="open-agents-hint">
                  {tr(
                    '当前空间尚未配置 HTTP 开放连接器。添加后即可在会话与编排中选择该执行端。',
                    'No HTTP Open Agent connectors configured in this Space yet. Add one below to launch and orchestrate sessions with it.',
                    '目前空間尚未設定 HTTP 開放連線器。新增後即可在會話與編排中選擇該執行端。',
                  )}
                </p>
              ) : null}
              {connectors.map((item) => {
                const id = connectorIdentifier(item);
                const statusText = item.status || 'ready';
                return (
                  <article className="open-agents-card" key={id}>
                    <div className="open-agents-card-main">
                      <div className="open-agents-card-top">
                        <strong>{item.display_name}</strong>
                        <span className="open-agents-code-pill">{item.backend_id}</span>
                        <span className="open-agents-status-pill">
                          {statusText === 'ready' || statusText === 'active'
                            ? tr('已就绪', 'Ready', '已就緒')
                            : statusText}
                        </span>
                      </div>
                      <div className="open-agents-card-meta">
                        <span>{transportLabel(item.transport)}</span>
                        <span>·</span>
                        <span>{item.endpoint_url}</span>
                        {item.default_model ? (
                          <>
                            <span>·</span>
                            <span>{tr('默认模型', 'Default model', '預設模型')}: {item.default_model}</span>
                          </>
                        ) : null}
                      </div>
                    </div>
                    {canManage ? (
                      <div className="open-agents-card-actions">
                        <button
                          type="button"
                          className="open-agents-secondary-btn"
                          disabled={busy}
                          aria-expanded={testingConnectorId === id}
                          aria-label={tr(
                            `测试连接器 ${item.display_name}`,
                            `Test connector ${item.display_name}`,
                            `測試連線器 ${item.display_name}`,
                          )}
                          onClick={() => {
                            if (testingConnectorId === id) {
                              setTestingConnectorId(null);
                            } else {
                              setTestingConnectorId(id);
                              setStreamError(null);
                              setStreamedText('');
                              setStreamSessionId(null);
                            }
                          }}
                        >
                          <Play size={13} aria-hidden="true" />
                          {testingConnectorId === id
                            ? tr('收起测试', 'Close Test', '收起測試')
                            : tr('流式测试', 'Stream Test', '流式測試')}
                        </button>
                        <button
                          type="button"
                          className="open-agents-delete-btn"
                          disabled={busy}
                          aria-label={tr(
                            `删除连接器 ${item.display_name}`,
                            `Delete connector ${item.display_name}`,
                            `刪除連線器 ${item.display_name}`,
                          )}
                          onClick={() => void handleDeleteConnector(item)}
                        >
                          <Trash2 size={13} aria-hidden="true" />
                          {deletingId === id
                            ? tr('删除中…', 'Deleting…', '刪除中…')
                            : tr('删除', 'Delete', '刪除')}
                        </button>
                      </div>
                    ) : null}
                  </article>
                );
              })}
            </div>

            {canManage && testingConnectorId ? (() => {
              const targetConnector = connectors.find((candidate) => connectorIdentifier(candidate) === testingConnectorId);
              if (!targetConnector) return null;
              return (
                <form
                  className="open-agents-form open-agents-stream-panel"
                  aria-label={tr('流式对话测试', 'Live Stream Test', '流式對話測試')}
                  onSubmit={(event) => void handleStreamConnectorTurn(event, targetConnector)}
                >
                  <div className="open-agents-stream-head">
                    <h3>
                      {tr(
                        `实时流式调试 · ${targetConnector.display_name}`,
                        `Live SSE Stream · ${targetConnector.display_name}`,
                        `即時流式除錯 · ${targetConnector.display_name}`,
                      )}
                    </h3>
                    {streamSessionId ? (
                      <span className="open-agents-code-pill">
                        {tr('会话', 'Session', '會話')}: {streamSessionId}
                      </span>
                    ) : null}
                  </div>
                  <fieldset disabled={busy}>
                    <div className="open-agents-grid">
                      <label>
                        {tr('测试消息', 'Test Prompt', '測試訊息')}
                        <input
                          aria-label={tr('测试消息', 'Test Prompt', '測試訊息')}
                          value={testPrompt}
                          onChange={(event) => setTestPrompt(event.target.value)}
                          placeholder={tr('输入指令验证实时 SSE 流式响应…', 'Send a test prompt…', '輸入指令驗證即時 SSE 流式回應…')}
                        />
                      </label>
                      <label>
                        {tr('只读工作区机器 ID (可选)', 'Workspace Worker ID (optional)', '唯讀工作區機器 ID（選填）')}
                        <input
                          aria-label={tr('只读工作区机器 ID (可选)', 'Workspace Worker ID (optional)', '唯讀工作區機器 ID（選填）')}
                          value={testWorkerId}
                          onChange={(event) => setTestWorkerId(event.target.value)}
                          placeholder="worker-1"
                        />
                      </label>
                      <label>
                        {tr('只读工作区路径 (可选)', 'Read-Only Workspace Root (optional)', '唯讀工作區路徑（選填）')}
                        <input
                          aria-label={tr('只读工作区路径 (可选)', 'Read-Only Workspace Root (optional)', '唯讀工作區路徑（選填）')}
                          value={testWorkspaceRoot}
                          onChange={(event) => setTestWorkspaceRoot(event.target.value)}
                          placeholder="E:/work/project"
                        />
                      </label>
                    </div>
                    <div className="open-agents-form-actions">
                      <button type="submit" className="open-agents-primary-btn" disabled={busy || !testPrompt.trim()}>
                        <Send size={14} aria-hidden="true" />
                        {streamingTurn
                          ? tr('正在流式生成…', 'Streaming…', '正在流式生成…')
                          : tr('发送流式测试', 'Send Stream Turn', '傳送流式測試')}
                      </button>
                    </div>
                  </fieldset>
                  {streamError ? <p className="open-agents-alert" role="alert">{streamError}</p> : null}
                  {streamingTurn || streamedText ? (
                    <div className="open-agents-stream-output-wrap">
                      <span className="open-agents-hint">
                        {streamingTurn
                          ? tr('正在实时接收增量输出…', 'Receiving live SSE tokens…', '正在即時接收增量輸出…')
                          : tr('流式回复已完成并同步至会话时间线', 'Stream completed and persisted to session timeline', '流式回覆已完成並同步至會話時間軸')}
                      </span>
                      <pre
                        className="open-agents-code-block open-agents-stream-output"
                        role="log"
                        aria-live="polite"
                        aria-label={tr('实时流式输出', 'Live stream output', '即時流式輸出')}
                      >
                        <code>{streamedText}</code>
                      </pre>
                    </div>
                  ) : null}
                </form>
              );
            })() : null}

            {canManage ? (
              <form
                className="open-agents-form"
                aria-label={tr('新增开放连接器', 'Add Open Agent Connector', '新增開放連線器')}
                onSubmit={(event) => void handleCreateConnector(event)}
              >
                <h3>{tr('新增开放连接器', 'Add Open Agent Connector', '新增開放連線器')}</h3>
                <fieldset disabled={busy}>
                  <div className="open-agents-grid">
                    <label>
                      {tr('名称', 'Name', '名稱')}
                      <input
                        aria-label={tr('名称', 'Name', '名稱')}
                        value={displayName}
                        maxLength={120}
                        placeholder={tr('例如：内部研发助手', 'e.g. Internal Research Bot', '例如：內部研發助手')}
                        onChange={(event) => setDisplayName(event.target.value)}
                      />
                    </label>
                    <label>
                      {tr('后端标识', 'Backend ID', '後端識別')}
                      <input
                        aria-label={tr('后端标识', 'Backend ID', '後端識別')}
                        value={backendIdInput}
                        maxLength={64}
                        placeholder={deriveOpenBackendId(displayName)}
                        onChange={(event) => setBackendIdInput(event.target.value)}
                      />
                    </label>
                    <label>
                      {tr('协议类型', 'Protocol', '協定類型')}
                      <select
                        aria-label={tr('协议类型', 'Protocol', '協定類型')}
                        value={transport}
                        onChange={(event) => setTransport(event.target.value as OpenAgentTransport)}
                      >
                        <option value="openai-chat">
                          {tr('OpenAI 兼容接口', 'OpenAI-Compatible API', 'OpenAI 相容介面')}
                        </option>
                        <option value="http-sse">AOAP HTTP SSE</option>
                        <option value="webhook">Webhook</option>
                      </select>
                    </label>
                    <label>
                      {tr('HTTPS 接口地址', 'HTTPS Endpoint URL', 'HTTPS 介面地址')}
                      <input
                        aria-label={tr('HTTPS 接口地址', 'HTTPS Endpoint URL', 'HTTPS 介面地址')}
                        value={endpointUrl}
                        placeholder="https://agent-gateway.example.com/v1"
                        onChange={(event) => setEndpointUrl(event.target.value)}
                      />
                    </label>
                    <label>
                      {tr('默认模型 (可选)', 'Default Model (optional)', '預設模型（選填）')}
                      <input
                        aria-label={tr('默认模型 (可选)', 'Default Model (optional)', '預設模型（選填）')}
                        value={defaultModel}
                        placeholder="gpt-5.4 / deepseek-v3"
                        onChange={(event) => setDefaultModel(event.target.value)}
                      />
                    </label>
                    <label>
                      {tr('API Key (加密存储，可选)', 'API Key (encrypted at rest, optional)', 'API Key（加密儲存，選填）')}
                      <input
                        aria-label={tr('API Key (加密存储，可选)', 'API Key (encrypted at rest, optional)', 'API Key（加密儲存，選填）')}
                        type="password"
                        autoComplete="new-password"
                        value={apiKey}
                        placeholder={tr('留空则使用无鉴权或网关默认凭据', 'Optional bearer key encrypted on the server', '留空則使用無鑑權或閘道預設憑證')}
                        onChange={(event) => setApiKey(event.target.value)}
                      />
                    </label>
                  </div>
                  <div className="open-agents-form-actions">
                    <button type="submit" className="open-agents-primary-btn" disabled={busy}>
                      <Plus size={15} aria-hidden="true" />
                      {saving
                        ? tr('正在添加…', 'Adding…', '正在新增…')
                        : tr('添加连接器', 'Add Connector', '新增連線器')}
                    </button>
                  </div>
                </fieldset>
              </form>
            ) : (
              <p className="open-agents-hint">
                {tr(
                  '仅空间管理员或所有者可新增与删除开放连接器。',
                  'Only Space admins or owners can add or remove Open Agent connectors.',
                  '僅空間管理員或擁有者可新增與刪除開放連線器。',
                )}
              </p>
            )}
          </div>
        ) : (
          <div className="open-agents-section" role="tabpanel">
            <div className="open-agents-template-card">
              <div className="open-agents-template-bar">
                <div>
                  <h3>
                    {tr(
                      '本地 CLI 插件清单 (~/.agenthub/adapters/custom-agent.json)',
                      'Local CLI Adapter Manifest (~/.agenthub/adapters/custom-agent.json)',
                      '本機 CLI 外掛清單 (~/.agenthub/adapters/custom-agent.json)',
                    )}
                  </h3>
                  <p className="open-agents-hint">
                    {tr(
                      '将清单保存到 Worker 机器的 ~/.agenthub/adapters/ 目录，Worker 心跳会自动发现并上报该 CLI。',
                      'Drop this manifest into ~/.agenthub/adapters/ on any Worker machine for automatic discovery.',
                      '將清單儲存至 Worker 機器的 ~/.agenthub/adapters/ 目錄，Worker 心跳會自動發現並上報該 CLI。',
                    )}
                  </p>
                </div>
                <button
                  type="button"
                  className="open-agents-secondary-btn"
                  aria-label={tr('复制 CLI 插件模板', 'Copy CLI adapter template', '複製 CLI 外掛範本')}
                  onClick={() => void handleCopy('cli', cliManifestText)}
                >
                  {copiedKey === 'cli' ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
                  {copiedKey === 'cli'
                    ? tr('已复制', 'Copied', '已複製')
                    : tr('复制配置模板', 'Copy Manifest', '複製設定範本')}
                </button>
              </div>
              <div className="open-agents-chip-row" role="group" aria-label={tr('CLI 输出协议', 'CLI wire protocol', 'CLI 輸出協定')}>
                {(['acp', 'aoap-jsonl', 'stream-json'] as CliAdapterProtocol[]).map((mode) => (
                  <button
                    key={mode}
                    type="button"
                    className={`open-agents-chip ${cliProtocol === mode ? 'selected' : ''}`}
                    aria-pressed={cliProtocol === mode}
                    onClick={() => setCliProtocol(mode)}
                  >
                    {mode}
                  </button>
                ))}
              </div>
              <pre className="open-agents-code-block" aria-label="CLI adapter manifest">
                <code>{cliManifestText}</code>
              </pre>
            </div>

            <div className="open-agents-template-card">
              <div className="open-agents-template-bar">
                <div>
                  <h3>
                    {tr(
                      '主动推送会话流 (POST /api/open-agents/v1/ingest)',
                      'Live Session Ingest API (POST /api/open-agents/v1/ingest)',
                      '主動推送會話流 (POST /api/open-agents/v1/ingest)',
                    )}
                  </h3>
                  <p className="open-agents-hint">
                    {tr(
                      '无需额外部署适配器，任何脚本、流水线或自研 Agent 只需一次 HTTP 请求即可实时同步会话与子代理状态。',
                      'Stream sessions, subagents, and timeline events from any script or CI pipeline in 60 seconds.',
                      '無需額外部署配接器，任何腳本、流水線或自研 Agent 只需一次 HTTP 請求即可即時同步會話與子代理狀態。',
                    )}
                  </p>
                </div>
                <button
                  type="button"
                  className="open-agents-secondary-btn"
                  aria-label={tr('复制推送示例', 'Copy ingest snippet', '複製推送範例')}
                  onClick={() => void handleCopy('ingest', ingestSnippetText)}
                >
                  {copiedKey === 'ingest' ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
                  {copiedKey === 'ingest'
                    ? tr('已复制', 'Copied', '已複製')
                    : tr('复制推送示例', 'Copy Snippet', '複製推送範例')}
                </button>
              </div>
              <div className="open-agents-chip-row" role="group" aria-label={tr('示例代码语言', 'Snippet language', '範例程式碼語言')}>
                <button
                  type="button"
                  className={`open-agents-chip ${snippetLang === 'curl' ? 'selected' : ''}`}
                  aria-pressed={snippetLang === 'curl'}
                  onClick={() => setSnippetLang('curl')}
                >
                  cURL
                </button>
                <button
                  type="button"
                  className={`open-agents-chip ${snippetLang === 'python' ? 'selected' : ''}`}
                  aria-pressed={snippetLang === 'python'}
                  onClick={() => setSnippetLang('python')}
                >
                  Python
                </button>
              </div>
              <pre className="open-agents-code-block" aria-label="Ingest API snippet">
                <code>{ingestSnippetText}</code>
              </pre>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
