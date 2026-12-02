import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import {
  buildConsoleUrl,
  createWindowOptions,
  DEFAULT_CONSOLE_URL,
  isAllowedConsolePermissionCheck,
  isAllowedConsolePermissionRequest,
  isTrustedConsoleNavigation,
  isTrustedSetupNavigation,
  resolveConsoleUrl,
  resolvePreloadFilename,
} from './windowConfig';

describe('AgentHub desktop window config', () => {
  it('defaults to the public HTTPS console', () => {
    expect(DEFAULT_CONSOLE_URL).toBe('https://agenthub.example.com');
    expect(resolveConsoleUrl({ env: {}, argv: ['node', 'agenthub'] })).toBe(DEFAULT_CONSOLE_URL);
  });

  it('allows local or Tailscale console override without query loss', () => {
    expect(
      resolveConsoleUrl({
        env: { AGENTHUB_DESKTOP_URL: 'http://100.99.254.119:8019/base?token=kept' },
        argv: ['node', 'agenthub'],
      }),
    ).toBe('http://100.99.254.119:8019/base?token=kept');
    expect(buildConsoleUrl('https://agenthub.example.com/app?x=1', 'island')).toBe(
      'https://agenthub.example.com/app?x=1&view=island',
    );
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
});
