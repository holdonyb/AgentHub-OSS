// Isolated, loopback-only UI preview. No database, credentials, workers, or remote API.
import { createServer } from 'vite';
import { fileURLToPath } from 'node:url';

const nativePreview = process.argv.includes('--native');
const port = nativePreview ? 43174 : 43173;
const now = Date.now();
const ago = (minutes) => new Date(now - minutes * 60_000).toISOString();
let preferences = { locale: 'zh-CN', theme_mode: 'light', voice_mode: 'standard', voice_language: 'zh-CN', quick_replies: ['继续', '请解释一下', '先给我一个计划'] };
const workers = [
  { worker_id: 'studio', machine_name: 'Studio · Windows', os: 'windows', status: 'online', workspace_roots: ['E:/Projects/AgentHub'], reachable_backends: ['codex', 'claude', 'kimi'], capabilities: { codex: true, claude: true }, last_heartbeat_at: ago(0) },
  { worker_id: 'build', machine_name: 'Build · Linux', os: 'linux', status: 'online', workspace_roots: ['/workspace'], reachable_backends: ['codex', 'opencode'], capabilities: { codex: true }, last_heartbeat_at: ago(0) },
  { worker_id: 'laptop', machine_name: 'MacBook Pro', os: 'macos', status: 'offline', workspace_roots: ['/workspace'], reachable_backends: ['claude'], capabilities: {}, last_heartbeat_at: ago(180) },
];
const rows = [
  ['梳理工作台的信息架构', 'codex', 'needs_reply', 'studio', 'AgentHub', '导航与页面结构已整理，需要确认移动端的入口顺序。'],
  ['补齐文件预览的边界状态', 'claude', 'running', 'studio', 'AgentHub', '正在检查空文件、超长路径和下载失败时的反馈。'],
  ['整理组件库与使用示例', 'codex', 'running', 'build', 'Design System', '正在统一按钮、表单和状态标签的使用方式。'],
  ['检查本周发布内容', 'kimi', 'idle', 'studio', 'Release', '发布说明已整理，等待下一步安排。'],
  ['优化消息流的阅读体验', 'codex', 'idle', 'build', 'AgentHub', '已完成消息分组和代码块排版，等待查看。'],
  ['准备移动端回归清单', 'claude', 'idle', 'laptop', 'Mobile', '节点离线后，会话与历史记录仍然保留。'],
];
const sessions = rows.map(([title, backend, status, worker_id, project_name, summary], i) => ({
  session_id: `preview-${i + 1}`, title, display_title: title, backend, status, worker_id, project_name,
  namespace: 'default', workspace_root: worker_id === 'studio' ? 'E:/Projects/AgentHub' : '/workspace',
  mode: 'direct_reply', runtime_session_ref: `preview-${i + 1}`, controls: { model: 'default', sandbox_mode: 'workspace-write', approval_policy: 'on-request' },
  activity_summary: summary, last_message: summary, last_role: 'assistant', last_activity_at: ago(i * 4 + 1),
  metadata: {}, runtime_metadata: {}, execution_status: status === 'running' ? 'running' : 'idle',
  attention_status: i === 4 ? 'unseen' : 'seen', attention_reason: i === 4 ? 'completion' : null,
}));
const tasks = [
  { task_id: 'task-preview', title: '统一工作台的交互规范', status: 'ready_to_review', brief_markdown: '把常用操作放在容易找到的位置，让桌面与手机的使用方式保持一致。\n\n重点检查导航、消息阅读和任务验收。', success_criteria_markdown: '- [x] 主导航在所有页面可用\n- [x] 深浅色内容均可读\n- [x] 窄屏下主要操作可达', backend: 'codex', target_worker_id: 'studio', workspace_root: 'E:/Projects/AgentHub', updated_at: ago(8), artifact_count: 1, latest_session_id: 'preview-1' },
  { task_id: 'task-files', title: '完善远程文件预览', status: 'working', brief_markdown: '支持文本、图片和 Markdown 预览，并完善错误恢复。', backend: 'claude', target_worker_id: 'studio', workspace_root: 'E:/Projects/AgentHub', updated_at: ago(2), artifact_count: 0, latest_session_id: 'preview-2' },
];
const timeline = (id) => ({ items: [
  { session_id: id, seq: 1, item_type: 'user_message', role: 'user', text: '请整理工作台的导航，让我能快速看到哪些 Agent 需要处理，再进入具体会话。桌面和手机都要好用。', created_at: ago(8) },
  { session_id: id, seq: 2, item_type: 'assistant_message', role: 'assistant', text: '我把工作区分成三个清晰的入口：\n\n- **运行总览**：先看需要你处理的审批与回复。\n- **会话**：阅读上下文，继续与 Agent 协作。\n- **任务工作台**：查看交付物，验收或要求修改。\n\n### 接下来\n\n文件、节点和个人设置保留独立入口，切换页面时不丢失当前会话。手机上优先展示内容，再按需打开控制面板。\n\n```tsx\n<Workspace activeView={view} />\n```\n\n你可以先查看总览，再决定下一步。', created_at: ago(1) },
], next_after_seq: 2, has_more: false });
const options = { locales: [{ value: 'zh-CN', label: '简体中文' }, { value: 'en-US', label: 'English' }], theme_modes: [{ value: 'light', label: '浅色' }, { value: 'dark', label: '深色' }], voice_modes: [{ value: 'standard', label: '标准' }, { value: 'streaming', label: '流式' }], voice_languages: [{ value: 'zh-CN', label: '中文' }, { value: 'en-US', label: 'English' }] };
const runtimeDefaults = { max_concurrent_jobs: 2, job_poll_interval_seconds: 5, heartbeat_interval_seconds: 30 };
const user = { id: 'preview', user_id: 'preview', email: 'preview@example.com', display_name: 'Preview', role: 'owner' };
const nativeTimelines = new Map(sessions.map(session => [session.session_id, Array.from({ length: 40 }, (_, i) => ({
  session_id: session.session_id, seq: i + 1, item_type: i % 2 ? 'assistant_message' : 'user_message', role: i % 2 ? 'assistant' : 'user',
  text: i % 2 ? `第 ${Math.ceil((i + 1) / 2)} 项已整理。\n\n- 保留清晰的导航与阅读顺序。\n- 手机端可以随时查看历史消息。\n- 完成后继续检查下一项。` : `请检查第 ${Math.ceil((i + 1) / 2)} 项的使用流程，并整理需要确认的内容。`,
  created_at: ago(40 - i), payload: {}, tool_call_id: null, tool_name: null, status: null,
}))]));
const nativeJobs = new Map();
function previewJob(result) {
  const job = { job_id: `preview-job-${nativeJobs.size + 1}`, kind: 'preview', status: 'succeeded', worker_id: 'studio', target_session_id: null, backend: 'codex', error_text: null, result_text: JSON.stringify(result) };
  nativeJobs.set(job.job_id, job);
  return { job };
}
const server = await createServer({
  root: fileURLToPath(new URL('../apps/web', import.meta.url)),
  server: { host: '127.0.0.1', port, strictPort: true, proxy: {} },
  plugins: [{ name: 'isolated-ui-preview', configureServer(vite) {
    vite.middlewares.use(async (req, res, next) => {
      const url = new URL(req.url, 'http://127.0.0.1');
      if (!url.pathname.startsWith('/api/')) return next();
      res.setHeader('Content-Type', 'application/json');
      res.setHeader('Cache-Control', 'no-store');
      const send = (body, status = 200) => { res.statusCode = status; res.end(JSON.stringify(body)); };
      const path = url.pathname;
      if (nativePreview && req.method === 'POST' && path === '/api/auth/login') {
        let body = ''; for await (const chunk of req) body += chunk;
        const credentials = JSON.parse(body || '{}');
        if (credentials.email !== 'preview@example.com' || credentials.password !== 'preview-pass') return send({ detail: '邮箱或密码不正确' }, 401);
        res.setHeader('Set-Cookie', 'agenthub_preview=1; Path=/; HttpOnly; SameSite=Lax');
        return send({ user, csrf_token: 'preview-only' });
      }
      if (nativePreview && req.method === 'POST' && path === '/api/auth/logout') {
        res.setHeader('Set-Cookie', 'agenthub_preview=; Path=/; Max-Age=0');
        return send({ ok: true });
      }
      if (nativePreview && req.method === 'POST' && path.endsWith('/files/list')) {
        return send(previewJob({ path: '', entries: [
          { name: 'README.md', path: 'README.md', kind: 'file', preview_capability: 'markdown', content_type: 'text/markdown', is_editable: true, size_bytes: 128, modified_at: ago(5) },
          { name: 'docs', path: 'docs', kind: 'directory', preview_capability: 'directory', size_bytes: 0, modified_at: ago(10) },
        ] }));
      }
      if (nativePreview && req.method === 'POST' && path.endsWith('/files/read')) return send(previewJob({ path: 'README.md', filename: 'README.md', content_type: 'text/markdown', size_bytes: 128, preview_kind: 'text', is_editable: true, text: '# AgentHub\n\n这是用于界面验收的示例文件。', truncated: false, modified_at: ago(5) }));
      if (nativePreview && req.method === 'POST' && (path.endsWith('/reply') || path.endsWith('/input'))) {
        let body = ''; for await (const chunk of req) body += chunk;
        const payload = JSON.parse(body || '{}');
        const items = nativeTimelines.get(path.split('/')[3]);
        if (!items) return send({ detail: '会话不存在' }, 404);
        items.push({ ...items.at(-1), seq: items.at(-1).seq + 1, item_type: 'user_message', role: 'user', text: payload.prompt || payload.text || '继续', created_at: new Date().toISOString() });
        setTimeout(() => items.push({ ...items.at(-1), seq: items.at(-1).seq + 1, item_type: 'assistant_message', role: 'assistant', text: '收到。已记录这一项，接下来继续整理。', created_at: new Date().toISOString() }), 1500);
        return send(previewJob({ ok: true }));
      }
      if (nativePreview && req.method === 'GET' && path.startsWith('/api/jobs/')) return send({ job: nativeJobs.get(path.split('/').at(-1)) });
      if (nativePreview && req.method === 'GET' && /^\/api\/sessions\/[^/]+$/.test(path)) return send({ session: sessions.find(s => path.endsWith(s.session_id)) });
      if (path === '/api/settings/preferences' && req.method === 'PATCH') {
        let body = ''; for await (const chunk of req) body += chunk;
        preferences = { ...preferences, ...JSON.parse(body || '{}') };
        return send({ preferences });
      }
      if (req.method !== 'GET') {
        if (path.endsWith('/attention/seen')) return send({ session: sessions.find(s => path.includes(s.session_id)) });
        return send({ detail: '设计预览使用示例数据，此操作不会提交到真实节点。' }, 409);
      }
      if (path === '/api/auth/me') {
        if (nativePreview && !req.headers.cookie?.includes('agenthub_preview=1')) return send({ detail: '请先登录' }, 401);
        if (new URL(req.headers.referer || 'http://localhost').searchParams.get('preview') === 'login') return send({ detail: '请先登录' }, 401);
        return send({ user, csrf_token: 'preview-only' });
      }
      if (path === '/api/settings') return send({ preferences, options, worker_runtime_defaults: runtimeDefaults, limits: {} });
      if (path === '/api/sessions') return send({ items: url.searchParams.get('archived') === 'true' ? [] : sessions });
      if (path === '/api/workers') return send({ items: workers });
      if (path === '/api/tasks') return send({ items: url.searchParams.get('archived') === 'true' ? [] : tasks });
      if (path.startsWith('/api/tasks/')) return send({ task: tasks.find(t => path.endsWith(t.task_id)) || tasks[0], artifacts: [{ artifact_id: 'artifact-preview', title: '工作台交互规范', kind: 'report', version: 1, content_markdown: '导航、阅读与验收流程已整理，可逐项检查。' }], executions: [] });
      if (path.endsWith('/timeline')) {
        const id = path.split('/')[3];
        const items = nativePreview ? nativeTimelines.get(id) || [] : timeline(id).items;
        return send({ items, next_after_seq: items.at(-1)?.seq || 0, has_more: false });
      }
      if (path === '/api/providers') return send({ items: workers.flatMap(w => w.reachable_backends.map(backend => ({ worker_id: w.worker_id, backend, status: 'ready', auth_status: 'ready', models: [{ id: 'default', label: 'Default' }], modes: [], features: {}, diagnostics: {} }))) });
      if (path === '/api/sync/status') return send({ sessions_digest: 'preview', workers_digest: 'preview', jobs_digest: 'preview', providers_digest: 'preview', schedules_digest: 'preview', permissions_digest: 'preview' });
      if (path.startsWith('/api/sync/session/')) {
        const items = nativePreview ? nativeTimelines.get(path.split('/').at(-1)) || [] : [];
        return send({ session: sessions.find(s => path.endsWith(s.session_id)), items, jobs: nativePreview ? [...nativeJobs.values()] : [], next_after_seq: nativePreview ? items.at(-1)?.seq || 0 : 2, has_more: false });
      }
      return send({ items: [], removed_session_ids: [], cursor: 'preview' });
    });
  }, transformIndexHtml(html) {
    return html.replace('<body>', '<body><div style="position:fixed;bottom:3px;right:8px;z-index:1000;font:10px system-ui;color:#64748b;pointer-events:none">本地设计预览 · 示例数据</div>');
  } }],
});
await server.listen();
console.log(`Isolated ${nativePreview ? 'native ' : ''}design preview: http://127.0.0.1:${port}`);
