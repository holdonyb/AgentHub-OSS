function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function buildConnectionErrorDocument({ retryUrl, hosted }: { retryUrl: string; hosted: boolean }): string {
  const title = hosted ? '暂时无法连接 AgentHub 云端' : '暂时无法连接服务器';
  const detail = hosted
    ? '请检查网络连接后重试。你的账号和工作内容不会受到影响。'
    : '请检查网络连接，或确认服务器地址仍然可用。';
  return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>AgentHub</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f5f7fa;
      --surface: #ffffff;
      --ink: #111827;
      --muted: #526071;
      --border: rgba(15, 23, 42, 0.12);
      --accent: #2563eb;
      --accent-hover: #1d4ed8;
      --focus: rgba(37, 99, 235, 0.22);
      --shadow: 0 12px 32px rgba(15, 23, 42, 0.08), 0 1px 2px rgba(15, 23, 42, 0.05);
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #10151d;
        --surface: #171f2b;
        --ink: #ecf2fa;
        --muted: #93a3b8;
        --border: rgba(148, 163, 184, 0.16);
        --accent: #3b82f6;
        --accent-hover: #2563eb;
        --focus: rgba(96, 165, 250, 0.24);
        --shadow: inset 0 1px 0 rgba(255, 255, 255, 0.05), 0 18px 40px rgba(0, 0, 0, 0.4);
      }
    }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg); color: var(--ink); font-family: "Inter", "PingFang SC", "Microsoft YaHei UI", system-ui, -apple-system, sans-serif; -webkit-font-smoothing: antialiased; }
    main { width: min(420px, calc(100vw - 40px)); background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 28px; box-shadow: var(--shadow); }
    h1 { margin: 0 0 8px; font-size: 20px; font-weight: 650; letter-spacing: -0.02em; }
    p { margin: 0 0 22px; color: var(--muted); font-size: 14px; line-height: 1.55; }
    .actions { display: grid; gap: 10px; }
    a, button { display: block; width: 100%; border-radius: 10px; padding: 11px 14px; font: inherit; font-size: 14px; font-weight: 650; text-align: center; text-decoration: none; cursor: pointer; transition: background-color 140ms ease, border-color 140ms ease; }
    a { border: 0; background: var(--accent); color: #ffffff; }
    a:hover { background: var(--accent-hover); }
    button { border: 1px solid var(--border); background: transparent; color: var(--ink); }
    button:hover { border-color: var(--accent); }
    a:focus-visible, button:focus-visible { outline: none; box-shadow: 0 0 0 3px var(--focus); }
  </style>
</head>
<body>
  <main>
    <h1>${escapeHtml(title)}</h1>
    <p>${escapeHtml(detail)}</p>
    <div class="actions">
      <a id="retry" href="${escapeHtml(retryUrl)}">重新连接</a>
      <button id="setup" type="button">服务器设置</button>
    </div>
  </main>
  <script>
    document.getElementById('setup').addEventListener('click', () => {
      const desktop = window.agentHubDesktop;
      if (desktop && typeof desktop.openServerSetup === 'function') void desktop.openServerSetup();
    });
  </script>
</body>
</html>`;
}

export function connectionErrorDataUrl(options: { retryUrl: string; hosted: boolean }): string {
  return `data:text/html;charset=utf-8,${encodeURIComponent(buildConnectionErrorDocument(options))}`;
}
