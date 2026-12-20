import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  clearStoredServerUrl,
  desktopConfigPath,
  hasSeenHostedOnboarding,
  markHostedOnboardingSeen,
  normalizeServerUrl,
  readStoredServerUrl,
  resolveStartupConsoleTarget,
  writeStoredServerUrl,
} from './clientConfig';

describe('AgentHub desktop client config', () => {
  it('normalizes valid https origins and allowed private/Tailscale/loopback http origins', () => {
    expect(normalizeServerUrl(' https://agenthub.example.com/ ')).toBe('https://agenthub.example.com');
    expect(normalizeServerUrl('http://localhost:43080/')).toBe('http://localhost:43080');
    expect(normalizeServerUrl('http://127.0.0.1:43080')).toBe('http://127.0.0.1:43080');
    expect(normalizeServerUrl('http://[::1]:43080')).toBe('http://[::1]:43080');
    expect(normalizeServerUrl('http://10.0.0.12:8019')).toBe('http://10.0.0.12:8019');
    expect(normalizeServerUrl('http://172.16.4.2:8019')).toBe('http://172.16.4.2:8019');
    expect(normalizeServerUrl('http://172.31.255.1:8019')).toBe('http://172.31.255.1:8019');
    expect(normalizeServerUrl('http://192.168.1.8:8019')).toBe('http://192.168.1.8:8019');
    expect(normalizeServerUrl('http://100.99.254.119:8019')).toBe('http://100.99.254.119:8019');
    expect(normalizeServerUrl('http://agenthub.local:8019')).toBe('http://agenthub.local:8019');
    expect(normalizeServerUrl('http://worker.tail1234.ts.net:8019')).toBe('http://worker.tail1234.ts.net:8019');
  });

  it('rejects public http, credentials, query, fragment, non-root paths, and unsupported URLs', () => {
    expect(normalizeServerUrl('')).toBeNull();
    expect(normalizeServerUrl('javascript:alert(1)')).toBeNull();
    expect(normalizeServerUrl('ftp://agenthub.example.com')).toBeNull();
    expect(normalizeServerUrl('not-a-url')).toBeNull();
    expect(normalizeServerUrl('http://agenthub.example.com')).toBeNull();
    expect(normalizeServerUrl('http://172.15.0.1:8019')).toBeNull();
    expect(normalizeServerUrl('http://172.32.0.1:8019')).toBeNull();
    expect(normalizeServerUrl('http://100.63.255.255:8019')).toBeNull();
    expect(normalizeServerUrl('http://100.128.0.1:8019')).toBeNull();
    expect(normalizeServerUrl('https://user:pass@agenthub.example.com')).toBeNull();
    expect(normalizeServerUrl('https://user@agenthub.example.com')).toBeNull();
    expect(normalizeServerUrl('https://agenthub.example.com/control')).toBeNull();
    expect(normalizeServerUrl('https://agenthub.example.com?token=secret')).toBeNull();
    expect(normalizeServerUrl('https://agenthub.example.com#frag')).toBeNull();
  });

  it('prefers explicit CLI and environment configuration over the stored server URL', () => {
    expect(
      resolveStartupConsoleTarget({
        argv: ['electron', '.', '--url=https://cli.example.com/'],
        env: {
          AGENTHUB_DESKTOP_URL: 'https://desktop.example.com',
          AGENTHUB_PUBLIC_BASE_URL: 'https://public.example.com',
        },
        storedUrl: 'https://stored.example.com',
      }),
    ).toEqual({ source: 'argv', consoleUrl: 'https://cli.example.com', locked: true });

    expect(
      resolveStartupConsoleTarget({
        argv: ['electron', '.'],
        env: {
          AGENTHUB_DESKTOP_URL: 'https://desktop.example.com',
          AGENTHUB_PUBLIC_BASE_URL: 'https://public.example.com',
        },
        storedUrl: 'https://stored.example.com',
      }),
    ).toEqual({ source: 'desktop_env', consoleUrl: 'https://desktop.example.com', locked: true });

    expect(
      resolveStartupConsoleTarget({
        argv: ['electron', '.'],
        env: {},
        storedUrl: 'https://stored.example.com',
      }),
    ).toEqual({ source: 'stored', consoleUrl: 'https://stored.example.com', locked: false });
  });

  it('requires first-launch setup when no usable server URL exists', () => {
    expect(resolveStartupConsoleTarget({ argv: ['electron', '.'], env: {}, storedUrl: null })).toEqual({
      source: 'setup',
      consoleUrl: null,
      locked: false,
    });
  });
});

describe('AgentHub desktop hosted distribution startup', () => {
  it('opens the embedded hosted console on a fresh install without asking for an address', () => {
    expect(
      resolveStartupConsoleTarget({
        argv: ['electron', '.'],
        env: {},
        storedUrl: null,
        hostedUrl: 'https://cloud.agenthub-fixture.dev',
      }),
    ).toEqual({ source: 'hosted', consoleUrl: 'https://cloud.agenthub-fixture.dev', locked: false });
  });

  it('keeps a saved self-hosted server and explicit launch overrides ahead of the hosted console', () => {
    const hostedUrl = 'https://cloud.agenthub-fixture.dev';

    expect(
      resolveStartupConsoleTarget({
        argv: ['electron', '.'],
        env: {},
        storedUrl: 'http://100.99.254.119:8019',
        hostedUrl,
      }),
    ).toEqual({ source: 'stored', consoleUrl: 'http://100.99.254.119:8019', locked: false });
    expect(
      resolveStartupConsoleTarget({
        argv: ['electron', '.'],
        env: { AGENTHUB_DESKTOP_URL: 'https://desktop.example.com' },
        storedUrl: null,
        hostedUrl,
      }),
    ).toEqual({ source: 'desktop_env', consoleUrl: 'https://desktop.example.com', locked: true });
    expect(
      resolveStartupConsoleTarget({
        argv: ['electron', '.', '--url=https://cli.example.com'],
        env: {},
        storedUrl: null,
        hostedUrl,
      }),
    ).toEqual({ source: 'argv', consoleUrl: 'https://cli.example.com', locked: true });
  });

  it.each([
    'http://cloud.agenthub-fixture.dev',
    'https://agenthub.example.com',
    'https://cloud.agenthub-fixture.dev/console',
    'https://cloud.agenthub-fixture.dev?token=secret',
    'https://127.0.0.1:8443',
    '',
  ])('falls back to manual setup instead of trusting %j as a hosted console', (hostedUrl) => {
    expect(
      resolveStartupConsoleTarget({ argv: ['electron', '.'], env: {}, storedUrl: null, hostedUrl }),
    ).toEqual({ source: 'setup', consoleUrl: null, locked: false });
  });

  it('never treats runtime environment variables as a hosted console', () => {
    expect(
      resolveStartupConsoleTarget({
        argv: ['electron', '.'],
        env: { AGENTHUB_HOSTED_APP_URL: 'https://cloud.agenthub-fixture.dev' },
        storedUrl: null,
      }),
    ).toEqual({ source: 'setup', consoleUrl: null, locked: false });
  });
});

describe('AgentHub desktop stored preferences', () => {
  const tempDirs: string[] = [];

  function userData(): string {
    const dir = mkdtempSync(path.join(os.tmpdir(), 'agenthub-desktop-config-'));
    tempDirs.push(dir);
    return dir;
  }

  afterEach(() => {
    for (const dir of tempDirs.splice(0)) rmSync(dir, { recursive: true, force: true });
  });

  it('stores and clears the self-hosted server exactly as before', () => {
    const dir = userData();

    expect(readStoredServerUrl(dir)).toBeNull();
    expect(writeStoredServerUrl(dir, 'https://hub.example.com/')).toBe('https://hub.example.com');
    expect(JSON.parse(readFileSync(desktopConfigPath(dir), 'utf-8'))).toEqual({
      serverUrl: 'https://hub.example.com',
    });
    expect(readStoredServerUrl(dir)).toBe('https://hub.example.com');

    clearStoredServerUrl(dir);
    expect(readStoredServerUrl(dir)).toBeNull();
    expect(existsSync(desktopConfigPath(dir))).toBe(false);
  });

  it('remembers hosted onboarding across server switches', () => {
    const dir = userData();

    expect(hasSeenHostedOnboarding(dir)).toBe(false);
    markHostedOnboardingSeen(dir);
    expect(hasSeenHostedOnboarding(dir)).toBe(true);

    writeStoredServerUrl(dir, 'https://hub.example.com');
    expect(hasSeenHostedOnboarding(dir)).toBe(true);
    expect(readStoredServerUrl(dir)).toBe('https://hub.example.com');

    clearStoredServerUrl(dir);
    expect(readStoredServerUrl(dir)).toBeNull();
    expect(hasSeenHostedOnboarding(dir)).toBe(true);
  });

  it('reports whether hosted onboarding could be recorded instead of interrupting the console', () => {
    const dir = userData();
    const occupied = path.join(dir, 'occupied');
    writeFileSync(occupied, 'not a directory', 'utf-8');
    const unwritable = path.join(occupied, 'profile');

    expect(markHostedOnboardingSeen(dir)).toBe(true);
    expect(markHostedOnboardingSeen(unwritable)).toBe(false);
    expect(hasSeenHostedOnboarding(unwritable)).toBe(false);
  });

  it('recovers from a corrupt preferences file without trusting its contents', () => {
    const dir = userData();
    writeFileSync(desktopConfigPath(dir), '{not json', 'utf-8');

    expect(readStoredServerUrl(dir)).toBeNull();
    expect(hasSeenHostedOnboarding(dir)).toBe(false);

    writeFileSync(desktopConfigPath(dir), JSON.stringify({ serverUrl: 'http://public.example.com' }), 'utf-8');
    expect(readStoredServerUrl(dir)).toBeNull();
  });
});
