import { describe, expect, it } from 'vitest';
import { normalizeServerUrl, resolveStartupConsoleTarget } from './clientConfig';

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
