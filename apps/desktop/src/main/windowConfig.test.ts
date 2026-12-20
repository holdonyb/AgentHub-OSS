import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import * as windowConfig from './windowConfig';
import {
  buildConsoleUrl,
  createWindowOptions,
  isAllowedConsolePermissionCheck,
  isAllowedConsolePermissionRequest,
  isTrustedConsoleNavigation,
  isTrustedSetupNavigation,
  resolvePreloadFilename,
  shouldShowConnectionError,
} from './windowConfig';

describe('AgentHub desktop window config', () => {
  it('ships no built-in console address and starts without a trusted origin', () => {
    const mainSource = readFileSync(new URL('./index.ts', import.meta.url), 'utf8');

    expect(windowConfig).not.toHaveProperty('DEFAULT_CONSOLE_URL');
    expect(windowConfig).not.toHaveProperty('resolveConsoleUrl');
    expect(mainSource).toContain('let consoleUrl: string | null = null;');
    expect(mainSource).not.toContain('resolveConsoleUrl');
    expect(mainSource.match(/https:\/\/[a-z0-9.-]+/gi) ?? []).toEqual(['https://agenthub.example.com']);
    expect(mainSource).toContain('placeholder="https://agenthub.example.com"');
  });

  it('keeps existing console query parameters when opening the island view', () => {
    expect(buildConsoleUrl('https://agenthub.example.com/app?x=1', 'island')).toBe(
      'https://agenthub.example.com/app?x=1&view=island',
    );
    expect(buildConsoleUrl('http://100.99.254.119:8019', 'main')).toBe('http://100.99.254.119:8019');
  });

  it('hands the first hosted launch to the console sign-up view without touching the island view', () => {
    expect(buildConsoleUrl('https://cloud.agenthub-fixture.dev', 'main', 'register')).toBe(
      'https://cloud.agenthub-fixture.dev/?mode=register',
    );
    expect(buildConsoleUrl('https://cloud.agenthub-fixture.dev', 'main', 'login')).toBe(
      'https://cloud.agenthub-fixture.dev/?mode=login',
    );
    expect(buildConsoleUrl('https://cloud.agenthub-fixture.dev', 'main', null)).toBe('https://cloud.agenthub-fixture.dev');
    expect(buildConsoleUrl('https://cloud.agenthub-fixture.dev', 'island', 'register')).toBe(
      'https://cloud.agenthub-fixture.dev/?view=island',
    );
  });

  it('shows the retry page only for real main-frame failures on the configured console', () => {
    const consoleUrl = 'https://cloud.agenthub-fixture.dev';

    expect(shouldShowConnectionError(-106, 'https://cloud.agenthub-fixture.dev/?mode=register', true, consoleUrl)).toBe(true);
    expect(shouldShowConnectionError(-3, 'https://cloud.agenthub-fixture.dev/', true, consoleUrl)).toBe(false);
    expect(shouldShowConnectionError(-106, 'https://cloud.agenthub-fixture.dev/', false, consoleUrl)).toBe(false);
    expect(shouldShowConnectionError(-106, 'https://cdn.agenthub-fixture.dev/app.js', true, consoleUrl)).toBe(false);
    expect(shouldShowConnectionError(-106, 'data:text/html,retry', true, consoleUrl)).toBe(false);
    expect(shouldShowConnectionError(-106, 'https://cloud.agenthub-fixture.dev/', true, null)).toBe(false);
  });

  it('uses isolated browser windows with dedicated console preload and no Node integration', () => {
    const options = createWindowOptions({
      kind: 'main',
      preloadPath: 'E:/Work/AgentHub/apps/desktop/dist/main/preload.cjs',
    });

    expect(resolvePreloadFilename('main')).toBe('preload-console.cjs');
    expect(resolvePreloadFilename('island')).toBe('preload-console.cjs');
    expect(resolvePreloadFilename('setup')).toBe('preload.cjs');
    expect(options.title).toBe('AgentHub');
    expect(options.webPreferences?.preload).toContain('preload-console.cjs');
    expect(options.webPreferences?.contextIsolation).toBe(true);
    expect(options.webPreferences?.nodeIntegration).toBe(false);
    expect(options.webPreferences?.sandbox).toBe(true);
  });

  it('separates setup preload privileges from console preload and enforces will-redirect and sender checks in main', () => {
    const setupPreload = readFileSync(new URL('./preload.cts', import.meta.url), 'utf8');
    const consolePreload = readFileSync(new URL('./preload-console.cts', import.meta.url), 'utf8');
    const mainSource = readFileSync(new URL('./index.ts', import.meta.url), 'utf8');

    expect(setupPreload).toContain('getConfig');
    expect(setupPreload).toContain('saveServerUrl');
    expect(setupPreload).toContain('clearServerUrl');
    expect(consolePreload).toContain('showMain');
    expect(consolePreload).toContain('showIsland');
    expect(consolePreload).toContain('openExternalConsole');
    expect(consolePreload).not.toContain('getConfig');
    expect(consolePreload).not.toContain('saveServerUrl');
    expect(consolePreload).not.toContain('clearServerUrl');

    expect(mainSource).toContain("window.webContents.on('will-redirect'");
    expect(mainSource).toContain('protectSetupNavigation');
    expect(mainSource).toContain('isTrustedSetupSender(event.sender)');
    expect(mainSource).toContain('setPermissionCheckHandler');
    expect(mainSource).toContain('setPermissionRequestHandler');
    expect(mainSource).not.toContain('shell.openExternal(consoleUrl)');
  });

  it('keeps embedded navigation on the configured console origin and excludes /chief co-hosted paths', () => {
    const consoleUrl = 'https://agenthub.example.com';

    expect(isTrustedConsoleNavigation('https://agenthub.example.com/api/auth/login', consoleUrl)).toBe(true);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/chief-notes', consoleUrl)).toBe(true);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/chief', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/chief/dashboard', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com.evil.test/phish', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('https://docs.example.com/', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('javascript:alert(1)', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('not a url', consoleUrl)).toBe(false);
  });

  it('blocks setup window navigation away from its inline data document and scopes permissions to trusted console URLs', () => {
    const setupDoc = 'data:text/html;charset=utf-8,%3Chtml%3E%3C%2Fhtml%3E';
    expect(isTrustedSetupNavigation(setupDoc, setupDoc)).toBe(true);
    expect(isTrustedSetupNavigation('https://agenthub.example.com', setupDoc)).toBe(false);

    const consoleUrl = 'https://agenthub.example.com';
    expect(isAllowedConsolePermissionRequest('media', 'https://agenthub.example.com/session/1', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('clipboard-sanitized-write', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('clipboard-read', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('notifications', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('fullscreen', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('pointerLock', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('keyboardLock', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('geolocation', 'https://agenthub.example.com/', consoleUrl)).toBe(false);
    expect(isAllowedConsolePermissionRequest('fullscreen', 'https://agenthub.example.com/chief/room', consoleUrl)).toBe(false);
    expect(isAllowedConsolePermissionRequest('pointerLock', 'https://evil.example.com/', consoleUrl)).toBe(false);
    expect(isAllowedConsolePermissionCheck('fullscreen', 'https://agenthub.example.com/app', 'https://agenthub.example.com', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionCheck('fullscreen', 'https://agenthub.example.com/chief/room', 'https://agenthub.example.com', consoleUrl)).toBe(false);
    expect(isAllowedConsolePermissionRequest('media', 'https://agenthub.example.com/chief/room', consoleUrl)).toBe(false);
    expect(isAllowedConsolePermissionRequest('media', 'https://evil.example.com/', consoleUrl)).toBe(false);
  });

  it('creates a compact always-on-top island window with console preload', () => {
    const options = createWindowOptions({ kind: 'island', preloadPath: 'preload.cjs' });

    expect(options.title).toBe('AgentHub Island');
    expect(options.webPreferences?.preload).toBe('preload-console.cjs');
    expect(options.alwaysOnTop).toBe(true);
    expect(options.skipTaskbar).toBe(true);
    expect(options.width).toBeLessThan(520);
  });

  it('creates a setup window for first-launch server configuration with setup preload', () => {
    const options = createWindowOptions({ kind: 'setup', preloadPath: 'preload.cjs' });

    expect(options.title).toBe('AgentHub Setup');
    expect(options.webPreferences?.preload).toBe('preload.cjs');
    expect(options.width).toBeGreaterThanOrEqual(500);
    expect(options.height).toBeGreaterThanOrEqual(400);
    expect(options.backgroundColor).toBe('#f5f7fa');
  });

  it('uses a dark initial surface color when darkMode is enabled to prevent startup flash', () => {
    const options = createWindowOptions({ kind: 'main', preloadPath: 'preload-console.cjs', darkMode: true });

    expect(options.show).toBe(false);
    expect(options.backgroundColor).toBe('#10151d');
  });

  it('gives the setup window room for the hosted choice only in hosted distributions', () => {
    const selfHosted = createWindowOptions({ kind: 'setup', preloadPath: 'preload.cjs' });
    const hosted = createWindowOptions({ kind: 'setup', preloadPath: 'preload.cjs', hostedChoice: true });

    expect(selfHosted.height).toBe(420);
    expect(hosted.height).toBeGreaterThan(selfHosted.height ?? 0);
    expect(hosted.webPreferences?.preload).toBe('preload.cjs');
  });
});

describe('AgentHub desktop hosted distribution wiring', () => {
  const mainSource = readFileSync(new URL('./index.ts', import.meta.url), 'utf8');
  const setupPreload = readFileSync(new URL('./preload.cts', import.meta.url), 'utf8');
  const consolePreload = readFileSync(new URL('./preload-console.cts', import.meta.url), 'utf8');

  it('resolves the embedded hosted console before the first window and keeps explicit choices ahead of it', () => {
    expect(mainSource).toContain('resolveHostedAppUrl({ appPath: app.getAppPath(), isPackaged: app.isPackaged })');
    expect(mainSource).toContain('hostedUrl: hostedAppUrl');
    expect(mainSource.indexOf('hostedAppUrl = resolveHostedAppUrl(')).toBeLessThan(
      mainSource.indexOf('applyStartupTarget(readStoredServerUrl('),
    );
    expect(mainSource).not.toContain('process.env.AGENTHUB_HOSTED_APP_URL');
  });

  it('records hosted onboarding only after the trusted console actually loaded', () => {
    expect(mainSource).toContain("window.webContents.on('did-finish-load'");
    expect(mainSource).toContain("window.webContents.on('did-navigate'");
    expect(mainSource).toContain("if (configSource !== 'hosted' || !consoleUrl || consoleStatus >= 400) return;");
    expect(mainSource).toContain('isTrustedConsoleNavigation(window.webContents.getURL(), consoleUrl)');
    expect(mainSource).toContain('markHostedOnboardingSeen(app.getPath(\'userData\'))');
    expect(mainSource).toContain("window.webContents.on('did-fail-load'");
    expect(mainSource).toContain('shouldShowConnectionError(errorCode, validatedURL, isMainFrame, consoleUrl)');
  });

  it('lets the console request the setup window without gaining setup privileges', () => {
    expect(consolePreload).toContain("openServerSetup: () => ipcRenderer.invoke('agenthub:openServerSetup')");
    expect(consolePreload).not.toContain('hostedAvailable');
    expect(setupPreload).toContain('hostedAvailable: boolean');
    expect(mainSource).toContain("ipcMain.handle('agenthub:openServerSetup'");
    expect(mainSource).toContain('if (!isConsoleWindowSender(event.sender)) return false;');
  });

  it('offers a way back to the hosted console from the setup window only when one is embedded', () => {
    expect(mainSource).toContain('hostedAvailable: Boolean(hostedAppUrl)');
    expect(mainSource).toContain('if (!config.hostedAvailable) return;');
    expect(mainSource).toContain('改用 AgentHub 云端');
    expect(mainSource).toContain('连接到你的自托管 AgentHub 服务器。');
  });
});
