import { describe, expect, it } from 'vitest';
import {
  buildConsoleUrl,
  buildDesignatedSetupUrl,
  buildSetupRemotePattern,
  createWindowOptions,
  DEFAULT_CONSOLE_URL,
  isAllowedConsolePermissionCheck,
  isAllowedConsolePermissionRequest,
  isTrustedConsoleNavigation,
  isTrustedSetupNavigation,
  resolveConsoleUrl,
} from './windowConfig.js';

describe('AgentHub Tauri desktop window config', () => {
  it('defaults to the public HTTPS console and preserves island view query', () => {
    expect(DEFAULT_CONSOLE_URL).toBe('https://agenthub.example.com');
    expect(resolveConsoleUrl({ env: {}, argv: ['AgentHub'] })).toBe(DEFAULT_CONSOLE_URL);
    expect(
      resolveConsoleUrl({
        env: { AGENTHUB_DESKTOP_URL: 'http://100.99.254.119:8019/base?token=kept' },
        argv: ['AgentHub'],
      }),
    ).toBe('http://100.99.254.119:8019/base?token=kept');
    expect(buildConsoleUrl('https://agenthub.example.com/app?x=1', 'island')).toBe(
      'https://agenthub.example.com/app?x=1&view=island',
    );
    expect(buildConsoleUrl('https://agenthub.example.com', 'island')).toBe(
      'https://agenthub.example.com/?view=island',
    );
  });

  it('builds exact loopback setup document URL and ?{}#{} capability pattern', () => {
    expect(buildDesignatedSetupUrl(45123)).toBe('http://127.0.0.1:45123/__agenthub_setup');
    expect(buildSetupRemotePattern(45123)).toBe('http://127.0.0.1:45123/__agenthub_setup?{}#{}');
  });

  it('keeps embedded navigation on configured console origin, blocks /chief and /chief/*, and allows /chiefly', () => {
    const consoleUrl = 'https://agenthub.example.com';

    expect(isTrustedConsoleNavigation('https://agenthub.example.com/api/auth/login', consoleUrl)).toBe(true);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/?view=island', consoleUrl)).toBe(true);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/chiefly', consoleUrl)).toBe(true);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/chief-notes', consoleUrl)).toBe(true);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/chief', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/chief/', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com/chief/dashboard', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('https://agenthub.example.com.evil.test/phish', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('https://docs.example.com/', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('javascript:alert(1)', consoleUrl)).toBe(false);
    expect(isTrustedConsoleNavigation('not a url', consoleUrl)).toBe(false);
  });

  it('enforces exact literal setup URL match (rejecting bare ?, #, ?#) and scopes 7 console permissions', () => {
    const setupDoc = buildDesignatedSetupUrl(45123);
    expect(isTrustedSetupNavigation(setupDoc, setupDoc)).toBe(true);
    expect(isTrustedSetupNavigation(`${setupDoc}?`, setupDoc)).toBe(false);
    expect(isTrustedSetupNavigation(`${setupDoc}#`, setupDoc)).toBe(false);
    expect(isTrustedSetupNavigation(`${setupDoc}?#`, setupDoc)).toBe(false);
    expect(isTrustedSetupNavigation(`${setupDoc}?a=1`, setupDoc)).toBe(false);
    expect(isTrustedSetupNavigation(`${setupDoc}#frag`, setupDoc)).toBe(false);
    expect(isTrustedSetupNavigation('http://127.0.0.1:45123/__other', setupDoc)).toBe(false);
    expect(isTrustedSetupNavigation('about:blank', setupDoc)).toBe(false);

    const consoleUrl = 'https://agenthub.example.com';
    expect(isAllowedConsolePermissionRequest('media', 'https://agenthub.example.com/session/1', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('clipboard-sanitized-write', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('clipboard-read', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('notifications', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('fullscreen', 'https://agenthub.example.com/chiefly', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('pointerLock', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('keyboardLock', 'https://agenthub.example.com/', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionRequest('geolocation', 'https://agenthub.example.com/', consoleUrl)).toBe(false);
    expect(isAllowedConsolePermissionRequest('fullscreen', 'https://agenthub.example.com/chief/room', consoleUrl)).toBe(false);
    expect(isAllowedConsolePermissionRequest('pointerLock', 'https://evil.example.com/', consoleUrl)).toBe(false);
    expect(isAllowedConsolePermissionCheck('fullscreen', 'https://agenthub.example.com/app', 'https://agenthub.example.com', consoleUrl)).toBe(true);
    expect(isAllowedConsolePermissionCheck('fullscreen', 'https://agenthub.example.com/chief/room', 'https://agenthub.example.com', consoleUrl)).toBe(false);
  });

  it('creates main, lazy 460x740 always-on-top skip-taskbar island, and setup window specs', () => {
    const main = createWindowOptions({ kind: 'main', darkMode: true });
    expect(main.title).toBe('AgentHub');
    expect(main.width).toBe(1320);
    expect(main.height).toBe(860);
    expect(main.visible).toBe(false);
    expect(main.backgroundColor).toBe('#10151d');

    const island = createWindowOptions({ kind: 'island' });
    expect(island.title).toBe('AgentHub Island');
    expect(island.width).toBe(460);
    expect(island.height).toBe(740);
    expect(island.alwaysOnTop).toBe(true);
    expect(island.skipTaskbar).toBe(true);

    const setup = createWindowOptions({ kind: 'setup' });
    expect(setup.title).toBe('AgentHub Setup');
    expect(setup.width).toBe(520);
    expect(setup.height).toBe(420);
    expect(setup.backgroundColor).toBe('#f5f7fa');
  });
});
