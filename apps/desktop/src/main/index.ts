import path from 'node:path';
import { app, BrowserWindow, Menu, Tray, dialog, ipcMain, nativeImage, nativeTheme, session, shell } from 'electron';
import {
  clearStoredServerUrl,
  hasSeenHostedOnboarding,
  markHostedOnboardingSeen,
  normalizeServerUrl,
  readStoredServerUrl,
  resolveStartupConsoleTarget,
  writeStoredServerUrl,
  type StartupConsoleSource,
} from './clientConfig.js';
import { connectionErrorDataUrl } from './connectionErrorPage.js';
import { resolveHostedAppUrl, resolveHostedEntryMode } from './hostedDistribution.js';
import {
  buildConsoleUrl,
  createWindowOptions,
  isAllowedConsolePermissionCheck,
  isAllowedConsolePermissionRequest,
  isTrustedConsoleNavigation,
  isTrustedSetupNavigation,
  resolvePreloadFilename,
  shouldShowConnectionError,
} from './windowConfig.js';
import { probeAgentHubServer } from './serverConnection.js';
import { runDesktopUpdateFlow } from './updateChecker.js';

let mainWindow: BrowserWindow | null = null;
let islandWindow: BrowserWindow | null = null;
let setupWindow: BrowserWindow | null = null;
let tray: Tray | null = null;
const readyWindows = new WeakSet<BrowserWindow>();
const pendingReveals = new WeakMap<BrowserWindow, { timer: ReturnType<typeof setTimeout>; listener: () => void }>();

function cancelPendingReveal(window: BrowserWindow): void {
  const entry = pendingReveals.get(window);
  if (!entry) return;
  clearTimeout(entry.timer);
  if (!window.isDestroyed()) {
    window.removeListener('ready-to-show', entry.listener);
  }
  pendingReveals.delete(window);
}

function trackWindowReadiness(window: BrowserWindow): void {
  window.once('ready-to-show', () => {
    readyWindows.add(window);
  });
  window.on('hide', () => {
    cancelPendingReveal(window);
  });
  window.on('closed', () => {
    cancelPendingReveal(window);
  });
}

function revealWindow(window: BrowserWindow): void {
  if (window.isDestroyed()) return;
  if (readyWindows.has(window) || window.isVisible()) {
    cancelPendingReveal(window);
    window.show();
    window.focus();
    return;
  }
  if (pendingReveals.has(window)) return;
  const revealNow = () => {
    cancelPendingReveal(window);
    if (!window.isDestroyed()) {
      window.show();
      window.focus();
    }
  };
  const timer = setTimeout(revealNow, 1200);
  pendingReveals.set(window, { timer, listener: revealNow });
  window.once('ready-to-show', revealNow);
}

let consoleUrl: string | null = null;
let configLocked = false;
let configSource: StartupConsoleSource = 'setup';
let hostedAppUrl: string | null = null;
let hostedOnboardingSeen = false;
const hasSingleInstanceLock = app.requestSingleInstanceLock();

if (!hasSingleInstanceLock) {
  app.quit();
}

function createIcon(): Electron.NativeImage {
  const svg = `
    <svg xmlns="http://www.w3.org/2000/svg" width="32" height="32">
      <defs>
        <linearGradient id="agenthubTrayGradient" gradientUnits="userSpaceOnUse" x1="3.91" y1="16" x2="28.09" y2="16">
          <stop offset="0" stop-color="#79D1FF"/>
          <stop offset="1" stop-color="#3EA5FF"/>
        </linearGradient>
      </defs>
      <g transform="rotate(-45 16 16)" fill="url(#agenthubTrayGradient)">
        <path d="M10.88 7.31h3.5v17.38h-3.5z"/>
        <path d="M3.91 14.25h10.47v3.5H3.91z"/>
        <path d="M17.63 7.31h3.5v17.38h-3.5z"/>
        <path d="M17.63 14.25h10.47v3.5h-10.47z"/>
      </g>
    </svg>
  `;
  return nativeImage.createFromDataURL(`data:image/svg+xml;base64,${Buffer.from(svg).toString('base64')}`);
}

function preloadPathForKind(kind: 'main' | 'island' | 'setup'): string {
  return path.join(app.getAppPath(), 'dist', 'main', resolvePreloadFilename(kind));
}

function isTrustedSetupSender(sender: Electron.WebContents): boolean {
  return Boolean(setupWindow && !setupWindow.isDestroyed() && sender === setupWindow.webContents);
}

function isConsoleWindowSender(sender: Electron.WebContents): boolean {
  return [mainWindow, islandWindow].some(
    (window) => Boolean(window && !window.isDestroyed() && sender === window.webContents),
  );
}

function applyStartupTarget(storedUrl: string | null): void {
  const target = resolveStartupConsoleTarget({
    argv: process.argv,
    env: process.env,
    storedUrl,
    hostedUrl: hostedAppUrl,
  });
  consoleUrl = target.consoleUrl;
  configLocked = target.locked;
  configSource = target.source;
}

function consoleEntryUrl(view: 'main' | 'island'): string | null {
  if (!consoleUrl) return null;
  const entryMode = resolveHostedEntryMode({ source: configSource, onboardingSeen: hostedOnboardingSeen });
  return buildConsoleUrl(consoleUrl, view, entryMode);
}

function rememberHostedOnboarding(): void {
  if (hostedOnboardingSeen) return;
  hostedOnboardingSeen = true;
  markHostedOnboardingSeen(app.getPath('userData'));
}

function loadConsole(window: BrowserWindow, view: 'main' | 'island'): void {
  const entryUrl = consoleEntryUrl(view);
  if (!entryUrl) {
    showSetup();
    return;
  }
  void window.loadURL(entryUrl).catch(() => undefined);
}

function watchConsoleLoad(window: BrowserWindow, view: 'main' | 'island'): void {
  window.webContents.on('did-fail-load', (_event, errorCode, _errorDescription, validatedURL, isMainFrame) => {
    if (!shouldShowConnectionError(errorCode, validatedURL, isMainFrame, consoleUrl)) return;
    const retryUrl = consoleEntryUrl(view);
    if (!retryUrl) return;
    void window
      .loadURL(connectionErrorDataUrl({ retryUrl, hosted: configSource === 'hosted' }))
      .catch(() => undefined);
  });
  if (view !== 'main') return;
  let consoleStatus = 0;
  window.webContents.on('did-navigate', (_event, _url, httpResponseCode) => {
    consoleStatus = httpResponseCode;
  });
  window.webContents.on('did-finish-load', () => {
    if (configSource !== 'hosted' || !consoleUrl || consoleStatus >= 400) return;
    if (isTrustedConsoleNavigation(window.webContents.getURL(), consoleUrl)) rememberHostedOnboarding();
  });
}

function openExternalUrl(url: string): void {
  try {
    const target = new URL(url);
    if (target.protocol === 'http:' || target.protocol === 'https:') {
      void shell.openExternal(target.toString());
    }
  } catch {
    // Invalid navigation targets are ignored.
  }
}

function protectConsoleNavigation(window: BrowserWindow): void {
  window.webContents.setWindowOpenHandler(({ url }) => {
    openExternalUrl(url);
    return { action: 'deny' };
  });
  const guardNavigation = (event: Electron.Event, url: string) => {
    if (consoleUrl && isTrustedConsoleNavigation(url, consoleUrl)) return;
    event.preventDefault();
    openExternalUrl(url);
  };
  window.webContents.on('will-navigate', guardNavigation);
  window.webContents.on('will-redirect', guardNavigation);
}

function protectSetupNavigation(window: BrowserWindow, setupDocumentUrl: string): void {
  window.webContents.setWindowOpenHandler(({ url }) => {
    openExternalUrl(url);
    return { action: 'deny' };
  });
  const guardSetupNavigation = (event: Electron.Event, url: string) => {
    if (isTrustedSetupNavigation(url, setupDocumentUrl)) return;
    event.preventDefault();
  };
  window.webContents.on('will-navigate', guardSetupNavigation);
  window.webContents.on('will-redirect', guardSetupNavigation);
}

function setupHtml(): string {
  return `<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>AgentHub Server</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f5f7fa;
      --surface: #ffffff;
      --ink: #111827;
      --muted: #526071;
      --border: rgba(15, 23, 42, 0.12);
      --input-bg: #f8fafc;
      --accent: #2563eb;
      --accent-hover: #1d4ed8;
      --focus: rgba(37, 99, 235, 0.22);
      --danger: #b91c1c;
      --shadow: 0 12px 32px rgba(15, 23, 42, 0.08), 0 1px 2px rgba(15, 23, 42, 0.05);
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #10151d;
        --surface: #171f2b;
        --ink: #ecf2fa;
        --muted: #93a3b8;
        --border: rgba(148, 163, 184, 0.16);
        --input-bg: #0f151e;
        --accent: #3b82f6;
        --accent-hover: #2563eb;
        --focus: rgba(96, 165, 250, 0.24);
        --danger: #fca5a5;
        --shadow: inset 0 1px 0 rgba(255, 255, 255, 0.05), 0 18px 40px rgba(0, 0, 0, 0.4);
      }
    }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg); color: var(--ink); font-family: "Inter", "PingFang SC", "Microsoft YaHei UI", system-ui, -apple-system, sans-serif; -webkit-font-smoothing: antialiased; }
    main { width: min(420px, calc(100vw - 40px)); background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 28px; box-shadow: var(--shadow); }
    h1 { margin: 0 0 8px; font-size: 22px; font-weight: 650; letter-spacing: -0.02em; }
    p { margin: 0 0 22px; color: var(--muted); font-size: 14px; line-height: 1.55; }
    label { display: block; margin-bottom: 8px; color: var(--muted); font-size: 13px; font-weight: 500; }
    input { width: 100%; padding: 11px 13px; border-radius: 10px; border: 1px solid var(--border); background: var(--input-bg); color: var(--ink); font-size: 14px; outline: none; transition: border-color 140ms ease, box-shadow 140ms ease; }
    input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--focus); }
    button { margin-top: 14px; width: 100%; border: 0; border-radius: 10px; padding: 11px 14px; background: var(--accent); color: #ffffff; font-size: 14px; font-weight: 650; cursor: pointer; transition: background-color 140ms ease, transform 120ms ease; }
    button:hover:not(:disabled) { background: var(--accent-hover); }
    button:active:not(:disabled) { transform: scale(0.99); }
    button:disabled { opacity: 0.65; cursor: wait; }
    .error { min-height: 20px; margin-top: 10px; color: var(--danger); font-size: 13px; line-height: 1.45; }
    .hosted { margin: 0 0 20px; padding: 0 0 20px; border-bottom: 1px solid var(--border); }
    .hosted[hidden] { display: none; }
    .hosted p { margin: 0; }
    .hosted button { margin-top: 12px; border: 1px solid var(--border); background: transparent; color: var(--ink); }
    .hosted button[hidden] { display: none; }
    .hosted button:hover:not(:disabled) { background: transparent; border-color: var(--accent); }
  </style>
</head>
<body>
  <main>
    <h1>AgentHub</h1>
    <p id="summary">连接到你的自托管 AgentHub 服务器。</p>
    <section id="hosted" class="hosted" hidden>
      <p id="hosted-status"></p>
      <button id="use-hosted" type="button" hidden>改用 AgentHub 云端</button>
    </section>
    <form id="form">
      <label for="server">服务器地址</label>
      <input id="server" type="url" placeholder="https://agenthub.example.com" autocomplete="url" autofocus />
      <button id="submit" type="submit">继续</button>
      <div id="error" class="error"></div>
    </form>
  </main>
  <script>
    const form = document.getElementById('form');
    const input = document.getElementById('server');
    const error = document.getElementById('error');
    const submit = document.getElementById('submit');
    const summary = document.getElementById('summary');
    const hosted = document.getElementById('hosted');
    const hostedStatus = document.getElementById('hosted-status');
    const useHosted = document.getElementById('use-hosted');
    window.agentHubDesktop.getConfig().then((config) => {
      if (!config.hostedAvailable) return;
      const usingHosted = config.configSource === 'hosted';
      summary.textContent = '默认连接 AgentHub 云端，无需填写服务器地址。如果你有自托管服务器，也可以在这里连接。';
      hostedStatus.textContent = usingHosted ? '当前正在使用 AgentHub 云端。' : '当前连接的是自托管服务器。';
      useHosted.hidden = usingHosted || config.configLocked;
      hosted.hidden = false;
    }).catch(() => undefined);
    useHosted.addEventListener('click', async () => {
      error.textContent = '';
      useHosted.disabled = true;
      try {
        const switched = await window.agentHubDesktop.clearServerUrl();
        if (!switched) error.textContent = '当前地址由启动参数或环境变量锁定';
      } finally {
        useHosted.disabled = false;
      }
    });
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      error.textContent = '';
      submit.disabled = true;
      submit.textContent = '正在连接...';
      try {
        const result = await window.agentHubDesktop.saveServerUrl(input.value);
        if (!result.ok) error.textContent = result.error || '服务器地址不可用';
      } finally {
        submit.disabled = false;
        submit.textContent = '继续';
      }
    });
  </script>
</body>
</html>`;
}

function createMainWindow(): BrowserWindow {
  const window = new BrowserWindow(
    createWindowOptions({ kind: 'main', preloadPath: preloadPathForKind('main'), darkMode: nativeTheme.shouldUseDarkColors }),
  );
  trackWindowReadiness(window);
  protectConsoleNavigation(window);
  watchConsoleLoad(window, 'main');
  window.on('closed', () => {
    if (mainWindow === window) mainWindow = null;
  });
  window.on('close', (event) => {
    if (!(app as typeof app & { isQuiting?: boolean }).isQuiting) {
      event.preventDefault();
      window.hide();
    }
  });
  loadConsole(window, 'main');
  return window;
}

function createIslandWindow(): BrowserWindow {
  const window = new BrowserWindow(
    createWindowOptions({ kind: 'island', preloadPath: preloadPathForKind('island'), darkMode: nativeTheme.shouldUseDarkColors }),
  );
  trackWindowReadiness(window);
  protectConsoleNavigation(window);
  watchConsoleLoad(window, 'island');
  window.on('closed', () => {
    if (islandWindow === window) islandWindow = null;
  });
  window.on('close', (event) => {
    if (!(app as typeof app & { isQuiting?: boolean }).isQuiting) {
      event.preventDefault();
      window.hide();
    }
  });
  loadConsole(window, 'island');
  return window;
}

function ensureMainWindow(): BrowserWindow {
  if (!mainWindow || mainWindow.isDestroyed()) {
    mainWindow = createMainWindow();
  }
  return mainWindow;
}

function ensureIslandWindow(): BrowserWindow {
  if (!islandWindow || islandWindow.isDestroyed()) {
    islandWindow = createIslandWindow();
  }
  return islandWindow;
}

function ensureSetupWindow(): BrowserWindow {
  if (!setupWindow || setupWindow.isDestroyed()) {
    const window = new BrowserWindow(
      createWindowOptions({
        kind: 'setup',
        preloadPath: preloadPathForKind('setup'),
        darkMode: nativeTheme.shouldUseDarkColors,
        hostedChoice: Boolean(hostedAppUrl),
      }),
    );
    const setupDocumentUrl = `data:text/html;charset=utf-8,${encodeURIComponent(setupHtml())}`;
    trackWindowReadiness(window);
    protectSetupNavigation(window, setupDocumentUrl);
    setupWindow = window;
    window.on('closed', () => {
      if (setupWindow === window) setupWindow = null;
    });
    void window.loadURL(setupDocumentUrl);
  }
  return setupWindow;
}

function showSetup(): void {
  const window = ensureSetupWindow();
  revealWindow(window);
}

function showMain(): void {
  if (!consoleUrl) {
    showSetup();
    return;
  }
  const window = ensureMainWindow();
  revealWindow(window);
}

function showIsland(): void {
  if (!consoleUrl) {
    showSetup();
    return;
  }
  const window = ensureIslandWindow();
  revealWindow(window);
}

let updateCheckInFlight = false;

async function triggerUpdateCheck(interactive: boolean): Promise<void> {
  if (updateCheckInFlight) return;
  updateCheckInFlight = true;
  try {
    await runDesktopUpdateFlow({
      serverOrigin: consoleUrl,
      currentVersion: app.getVersion(),
      interactive,
      ui: {
        showMessageBox: async (options) => {
          const parentWindow =
            mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible() ? mainWindow : undefined;
          return parentWindow ? dialog.showMessageBox(parentWindow, options) : dialog.showMessageBox(options);
        },
        openExternal: openExternalUrl,
        showItemInFolder: (fullPath) => shell.showItemInFolder(fullPath),
        getDownloadsDir: () => app.getPath('downloads'),
        onRequireSetup: showSetup,
      },
    });
  } finally {
    updateCheckInFlight = false;
  }
}

function scheduleNonIntrusiveUpdateCheck(): void {
  if (!consoleUrl || process.env.AGENTHUB_DISABLE_AUTO_UPDATE_CHECK === '1') return;
  const timer = setTimeout(() => {
    void triggerUpdateCheck(false);
  }, 6_000);
  timer.unref?.();
}

function updateMenu(): void {
  const template: Electron.MenuItemConstructorOptions[] = [
    {
      label: 'AgentHub',
      submenu: [
        { label: '打开控制台', click: showMain },
        { label: '打开 AgentHub Island', click: showIsland },
        { label: '服务器设置', click: showSetup },
        { label: '在浏览器打开', click: () => (consoleUrl ? openExternalUrl(consoleUrl) : showSetup()) },
        { label: '检查更新…', click: () => void triggerUpdateCheck(true) },
        { type: 'separator' },
        {
          label: '退出',
          click: () => {
            (app as typeof app & { isQuiting?: boolean }).isQuiting = true;
            app.quit();
          },
        },
      ],
    },
    {
      label: 'View',
      submenu: [
        { role: 'reload' },
        { role: 'toggleDevTools' },
        { type: 'separator' },
        { role: 'resetZoom' },
        { role: 'zoomIn' },
        { role: 'zoomOut' },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function updateTray(): void {
  if (!tray) return;
  const menu = Menu.buildFromTemplate([
    { label: '打开控制台', click: showMain },
    { label: '打开 AgentHub Island', click: showIsland },
    { label: '服务器设置', click: showSetup },
    { label: '在浏览器打开', click: () => (consoleUrl ? openExternalUrl(consoleUrl) : showSetup()) },
    { label: '检查更新…', click: () => void triggerUpdateCheck(true) },
    { type: 'separator' },
    {
      label: '退出 AgentHub',
      click: () => {
        (app as typeof app & { isQuiting?: boolean }).isQuiting = true;
        app.quit();
      },
    },
  ]);
  tray.setContextMenu(menu);
}

async function boot(): Promise<void> {
  app.setAppUserModelId('xin.ifix.agenthub.desktop');
  session.defaultSession.setPermissionCheckHandler((webContents, permission, requestingOrigin) =>
    isAllowedConsolePermissionCheck(permission, webContents?.getURL(), requestingOrigin, consoleUrl),
  );
  session.defaultSession.setPermissionRequestHandler((_webContents, permission, callback, details) => {
    callback(isAllowedConsolePermissionRequest(permission, details?.requestingUrl, consoleUrl));
  });
  hostedAppUrl = resolveHostedAppUrl({ appPath: app.getAppPath(), isPackaged: app.isPackaged });
  hostedOnboardingSeen = hasSeenHostedOnboarding(app.getPath('userData'));
  applyStartupTarget(readStoredServerUrl(app.getPath('userData')));
  updateMenu();
  tray = new Tray(createIcon());
  tray.setToolTip('AgentHub');
  tray.on('click', showIsland);
  updateTray();
  if (consoleUrl) {
    // Island window is created lazily on demand via tray/menu/IPC to halve startup memory.
    showMain();
    scheduleNonIntrusiveUpdateCheck();
  } else {
    showSetup();
  }
}

app.whenReady().then(boot);
app.on('second-instance', showMain);
app.on('activate', showMain);
app.on('window-all-closed', () => {
  // Keep tray app alive.
});

ipcMain.handle('agenthub:getConfig', (event) => {
  if (!isTrustedSetupSender(event.sender)) {
    throw new Error('Unauthorized setup IPC sender');
  }
  return {
    consoleUrl,
    platform: process.platform,
    configSource,
    configLocked,
    requiresSetup: !consoleUrl,
    hostedAvailable: Boolean(hostedAppUrl),
  };
});
ipcMain.handle('agenthub:saveServerUrl', async (event, value: string) => {
  if (!isTrustedSetupSender(event.sender)) {
    return { ok: false, error: '未授权的配置请求' };
  }
  try {
    if (configLocked) return { ok: false, error: '当前地址由启动参数或环境变量锁定' };
    const normalizedUrl = normalizeServerUrl(value);
    if (!normalizedUrl) return { ok: false, error: '请输入有效的服务器根地址（公网地址需使用 HTTPS）' };
    const probe = await probeAgentHubServer(normalizedUrl);
    if (!probe.ok) return probe;
    consoleUrl = writeStoredServerUrl(app.getPath('userData'), normalizedUrl);
    configLocked = false;
    configSource = 'stored';
    setupWindow?.close();
    setupWindow = null;
    if (mainWindow && !mainWindow.isDestroyed()) loadConsole(mainWindow, 'main');
    if (islandWindow && !islandWindow.isDestroyed()) loadConsole(islandWindow, 'island');
    updateMenu();
    updateTray();
    showMain();
    return { ok: true };
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : 'Invalid AgentHub server URL' };
  }
});
ipcMain.handle('agenthub:clearServerUrl', (event) => {
  if (!isTrustedSetupSender(event.sender)) return false;
  if (configLocked) return false;
  clearStoredServerUrl(app.getPath('userData'));
  applyStartupTarget(null);
  setupWindow?.close();
  setupWindow = null;
  if (consoleUrl) {
    if (mainWindow && !mainWindow.isDestroyed()) loadConsole(mainWindow, 'main');
    if (islandWindow && !islandWindow.isDestroyed()) loadConsole(islandWindow, 'island');
    showMain();
  } else {
    mainWindow?.destroy();
    islandWindow?.destroy();
    mainWindow = null;
    islandWindow = null;
    showSetup();
  }
  return true;
});
ipcMain.handle('agenthub:showMain', () => showMain());
ipcMain.handle('agenthub:showIsland', () => showIsland());
ipcMain.handle('agenthub:openExternalConsole', () => (consoleUrl ? openExternalUrl(consoleUrl) : showSetup()));
ipcMain.handle('agenthub:openServerSetup', (event) => {
  if (!isConsoleWindowSender(event.sender)) return false;
  showSetup();
  return true;
});
