import { mkdtempSync, readdirSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  clearStoredServerUrlWithReceipt,
  commitStagedServerUrl,
  desktopTempConfigPath,
  normalizeServerUrl,
  readStoredServerUrl,
  resolveStartupConsoleTarget,
  stageTempStoredServerUrl,
} from './clientConfig.js';

describe('AgentHub Tauri desktop client config', () => {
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

  it('rejects public http, credentials, query, fragment, bare ?/#/?#, non-root paths, and unsupported URLs', () => {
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
    expect(normalizeServerUrl('https://agenthub.example.com?')).toBeNull();
    expect(normalizeServerUrl('https://agenthub.example.com#')).toBeNull();
    expect(normalizeServerUrl('https://agenthub.example.com?#')).toBeNull();
    expect(normalizeServerUrl('http://127.0.0.1:43080/?')).toBeNull();
    expect(normalizeServerUrl('http://127.0.0.1:43080/#')).toBeNull();
    expect(normalizeServerUrl('http://127.0.0.1:43080/?#')).toBeNull();
  });

  it('enforces 5-tier startup priority with first 3 tiers locked', () => {
    expect(
      resolveStartupConsoleTarget({
        argv: ['AgentHub', '--url=https://cli.example.com/'],
        env: {
          AGENTHUB_DESKTOP_URL: 'https://desktop.example.com',
          AGENTHUB_PUBLIC_BASE_URL: 'https://public.example.com',
        },
        storedUrl: 'https://stored.example.com',
      }),
    ).toEqual({ source: 'argv', consoleUrl: 'https://cli.example.com', locked: true });

    expect(
      resolveStartupConsoleTarget({
        argv: ['AgentHub'],
        env: {
          AGENTHUB_DESKTOP_URL: 'https://desktop.example.com',
          AGENTHUB_PUBLIC_BASE_URL: 'https://public.example.com',
        },
        storedUrl: 'https://stored.example.com',
      }),
    ).toEqual({ source: 'desktop_env', consoleUrl: 'https://desktop.example.com', locked: true });

    expect(
      resolveStartupConsoleTarget({
        argv: ['AgentHub'],
        env: {
          AGENTHUB_PUBLIC_BASE_URL: 'https://public.example.com',
        },
        storedUrl: 'https://stored.example.com',
      }),
    ).toEqual({ source: 'public_env', consoleUrl: 'https://public.example.com', locked: true });

    expect(
      resolveStartupConsoleTarget({
        argv: ['AgentHub'],
        env: {},
        storedUrl: 'https://stored.example.com',
      }),
    ).toEqual({ source: 'stored', consoleUrl: 'https://stored.example.com', locked: false });

    expect(resolveStartupConsoleTarget({ argv: ['AgentHub'], env: {}, storedUrl: null })).toEqual({
      source: 'setup',
      consoleUrl: null,
      locked: false,
    });
  });

  it('stages per-reqId .tmp files atomically and distinguishes 1/0 vs 1/1 clear receipts', () => {
    const tempDir = mkdtempSync(path.join(os.tmpdir(), 'agenthub-tauri-cfg-'));
    try {
      expect(clearStoredServerUrlWithReceipt(tempDir)).toEqual({
        targetConfigCommits: 1,
        sideEffectsObserved: 0,
      });

      const staged = stageTempStoredServerUrl(tempDir, 'http://127.0.0.1:43080/', 'req-001');
      expect(staged.tempPath).toBe(desktopTempConfigPath(tempDir, 'req-001'));
      expect(readStoredServerUrl(tempDir)).toBeNull();

      commitStagedServerUrl(tempDir, staged.tempPath);
      expect(readStoredServerUrl(tempDir)).toBe('http://127.0.0.1:43080');
      expect(readdirSync(tempDir)).toEqual(['agenthub-desktop.json']);

      expect(clearStoredServerUrlWithReceipt(tempDir)).toEqual({
        targetConfigCommits: 1,
        sideEffectsObserved: 1,
      });
      expect(readStoredServerUrl(tempDir)).toBeNull();
    } finally {
      rmSync(tempDir, { recursive: true, force: true });
    }
  });
});
