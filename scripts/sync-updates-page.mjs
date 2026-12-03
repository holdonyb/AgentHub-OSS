import { readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const updatesPagePath = path.join(repoRoot, 'apps', 'web', 'public', 'updates', 'index.html');

export function renderUpdatesHtml(version) {
  const cleanVersion = String(version || '').trim();
  if (!/^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(cleanVersion)) {
    throw new Error(`Invalid semantic version for updates page: ${version}`);
  }
  return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>下载与更新 · AgentHub v${cleanVersion}</title>
  <style>
    :root {
      font-family: system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
      color: #172033;
      background: #f5f7fb;
      --card-bg: #ffffff;
      --card-border: #e2e7ef;
      --muted: #57647a;
      --brand: #285bc4;
      --brand-hover: #1e49a3;
      --secondary-bg: #eef3fb;
      --secondary-text: #1f4594;
      --secondary-border: #cfdcf2;
      --badge-bg: #e7effd;
      --badge-text: #1e4db7;
    }
    * { box-sizing: border-box; }
    body { margin: 0; padding: 48px 24px 64px; }
    main { max-width: 760px; margin: auto; }
    .top-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
    .brand { font-weight: 700; color: var(--brand); letter-spacing: .04em; font-size: 15px; }
    .version-badge {
      display: inline-flex;
      align-items: center;
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--badge-bg);
      color: var(--badge-text);
      font-size: 13px;
      font-weight: 650;
    }
    h1 { margin: 22px 0 10px; font-size: clamp(28px, 5vw, 38px); line-height: 1.25; }
    h2 { margin: 0 0 10px; font-size: 19px; }
    p { margin: 0; line-height: 1.75; color: var(--muted); font-size: 15px; }
    section {
      margin-top: 22px;
      padding: 24px;
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 14px;
    }
    .links { display: flex; flex-wrap: wrap; gap: 10px; margin: 18px 0 12px; }
    .meta-links { display: flex; flex-wrap: wrap; gap: 16px; margin-top: 10px; font-size: 14px; }
    a { color: var(--brand); text-underline-offset: 3px; }
    .button {
      display: inline-block;
      border-radius: 9px;
      background: var(--brand);
      color: #ffffff;
      padding: 11px 16px;
      text-decoration: none;
      font-weight: 600;
      font-size: 14px;
      border: 1px solid transparent;
    }
    .button:hover { background: var(--brand-hover); }
    .button.secondary {
      background: var(--secondary-bg);
      color: var(--secondary-text);
      border-color: var(--secondary-border);
    }
    .button:focus-visible { outline: 3px solid #83b7ff; outline-offset: 3px; }
    @media (prefers-color-scheme: dark) {
      :root {
        color: #e9effb;
        background: #0f172a;
        --card-bg: #182234;
        --card-border: #2c3b54;
        --muted: #b4c2d9;
        --brand: #3b76ef;
        --brand-hover: #2d64d8;
        --secondary-bg: #1f2e47;
        --secondary-text: #bfd6ff;
        --secondary-border: #364c70;
        --badge-bg: #1f3256;
        --badge-text: #a9c8ff;
      }
      a, .brand { color: #9cbeff; }
    }
  </style>
</head>
<body>
<main>
  <div class="top-row">
    <span class="brand">AgentHub</span>
    <span class="version-badge">v${cleanVersion} 正式版</span>
  </div>
  <h1>下载与更新</h1>
  <p>在同一个工作台中连接你的电脑、查看主会话与子代理执行进展、接入开放连接器，并在桌面端与移动端随时跟进任务。</p>

  <section>
    <h2>桌面客户端（国内镜像加速）</h2>
    <p>优先通过当前服务站点的国内镜像直连下载桌面安装包，客户端菜单内置“检查更新”并自动校验安装包完整性。</p>
    <div class="links">
      <a class="button" href="/downloads/desktop/AgentHub-${cleanVersion}-x64.exe">Windows x64 桌面版</a>
      <a class="button" href="/downloads/desktop/AgentHub-${cleanVersion}-macos-arm64.dmg">macOS Apple Silicon (M 系列)</a>
      <a class="button" href="/downloads/desktop/AgentHub-${cleanVersion}-macos-x64.dmg">macOS Intel (x64)</a>
    </div>
    <div class="meta-links">
      <a href="/downloads/desktop/desktop-updates-manifest.json">桌面端更新清单 (JSON)</a>
      <a href="https://github.com/holdonyb/AgentHub-OSS/releases/tag/v${cleanVersion}" rel="noopener noreferrer">GitHub Release v${cleanVersion} 备用下载</a>
    </div>
  </section>

  <section>
    <h2>Android 移动客户端</h2>
    <p>推荐使用原生客户端获得完整推送通知、语音输入与流畅会话跟进体验；旧设备可选经典兼容版。</p>
    <div class="links">
      <a class="button" href="/downloads/agenthub-native-android-release.apk">Android 原生客户端（推荐）</a>
      <a class="button secondary" href="/downloads/agenthub-android-release.apk">Android 经典兼容版 APK</a>
    </div>
    <div class="meta-links">
      <a href="/downloads/SHA256SUMS">查看 SHA256SUMS 校验值</a>
    </div>
  </section>

  <section>
    <h2>电脑连接器（Worker）</h2>
    <p>在需要托管项目的电脑或服务器上安装对应平台连接器，配合工作台内的接入口令完成绑定与自动更新。</p>
    <div class="links">
      <a class="button secondary" href="/downloads/workers/agenthub-worker-windows.zip">Windows 连接器</a>
      <a class="button secondary" href="/downloads/workers/agenthub-worker-linux.tar.gz">Linux 连接器</a>
      <a class="button secondary" href="/downloads/workers/agenthub-worker-macos.tar.gz">macOS 连接器</a>
    </div>
    <div class="meta-links">
      <a href="/downloads/workers/worker-bundles-manifest.json">查看连接器版本与校验信息</a>
    </div>
  </section>

  <section>
    <h2>使用网页工作台</h2>
    <p>已登录浏览器刷新页面即可使用 v${cleanVersion} 最新界面，包括子代理向上冒泡授权、开放连接器实时流式响应与多模型团队编排。</p>
    <div class="links">
      <a class="button secondary" href="/">打开 AgentHub 工作台</a>
    </div>
  </section>
</main>
</body>
</html>
`;
}

export function verifyUpdatesHtml(actualHtml, expectedVersion) {
  const errors = [];
  if (/<script\b/i.test(actualHtml)) {
    errors.push('updates/index.html must not contain <script> tags');
  }
  const normalizedActual = String(actualHtml || '').replace(/\r\n/g, '\n');
  const expectedHtml = renderUpdatesHtml(expectedVersion).replace(/\r\n/g, '\n');
  if (normalizedActual !== expectedHtml) {
    errors.push(
      `apps/web/public/updates/index.html is out of sync with version ${expectedVersion} (run node scripts/sync-updates-page.mjs)`,
    );
  }
  return errors;
}

export async function syncUpdatesPage({ checkOnly = false } = {}) {
  const pkg = JSON.parse(await readFile(path.join(repoRoot, 'package.json'), 'utf8'));
  const expectedVersion = String(pkg.version || '').trim();
  const rendered = renderUpdatesHtml(expectedVersion);

  if (checkOnly) {
    const current = await readFile(updatesPagePath, 'utf8');
    const errors = verifyUpdatesHtml(current, expectedVersion);
    if (errors.length > 0) {
      throw new Error(errors.join('\n'));
    }
    return expectedVersion;
  }

  await writeFile(updatesPagePath, rendered, 'utf8');
  return expectedVersion;
}

const isDirectExecution =
  process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isDirectExecution) {
  const checkOnly = process.argv.includes('--check');
  await syncUpdatesPage({ checkOnly });
}
