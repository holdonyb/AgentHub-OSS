import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';

export const CONFIG_FILENAME = 'agenthub-desktop.json';
export const RESTART_ONCE_LOCK_FILENAME = 'agenthub-restart-once.lock';

export type StartupConsoleSource = 'stored' | 'argv' | 'desktop_env' | 'public_env' | 'setup';

export type StartupConsoleTarget = {
  source: StartupConsoleSource;
  consoleUrl: string | null;
  locked: boolean;
};

function parseIpv4Octets(hostname: string): [number, number, number, number] | null {
  if (!/^\d+\.\d+\.\d+\.\d+$/.test(hostname)) return null;
  const parts = hostname.split('.').map((part) => Number(part));
  if (parts.length !== 4 || parts.some((value) => !Number.isInteger(value) || value < 0 || value > 255)) {
    return null;
  }
  return [parts[0]!, parts[1]!, parts[2]!, parts[3]!];
}

export function isAllowedInsecureHost(hostname: string): boolean {
  const normalized = hostname.trim().toLowerCase().replace(/^\[|\]$/g, '');
  if (!normalized) return false;
  if (normalized === 'localhost' || normalized === '127.0.0.1' || normalized === '::1') {
    return true;
  }
  if (
    (normalized.length > '.local'.length && normalized.endsWith('.local')) ||
    (normalized.length > '.ts.net'.length && normalized.endsWith('.ts.net'))
  ) {
    return true;
  }
  const octets = parseIpv4Octets(normalized);
  if (!octets) return false;
  const [a, b] = octets;
  if (a === 10) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 192 && b === 168) return true;
  if (a === 100 && b >= 64 && b <= 127) return true;
  return false;
}

export function normalizeServerUrl(value: string | null | undefined): string | null {
  const raw = value?.trim();
  if (!raw) return null;
  if (raw.includes('?') || raw.includes('#')) return null;
  try {
    const url = new URL(raw);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
    if (!url.hostname) return null;
    if (url.username || url.password || url.search || url.hash) return null;
    if (url.pathname !== '' && url.pathname !== '/') return null;
    if (url.protocol === 'http:' && !isAllowedInsecureHost(url.hostname)) return null;
    return url.origin;
  } catch {
    return null;
  }
}

function argvUrl(argv: string[]): string | null {
  return (
    argv
      .map((value) => value.trim())
      .find((value) => value.startsWith('--url='))
      ?.slice('--url='.length) ?? null
  );
}

export function resolveStartupConsoleTarget({
  argv = process.argv,
  env = process.env,
  storedUrl,
}: {
  argv?: string[];
  env?: NodeJS.ProcessEnv | Record<string, string | undefined>;
  storedUrl?: string | null;
} = {}): StartupConsoleTarget {
  const candidates: Array<[StartupConsoleSource, string | null | undefined, boolean]> = [
    ['argv', argvUrl(argv), true],
    ['desktop_env', env.AGENTHUB_DESKTOP_URL, true],
    ['public_env', env.AGENTHUB_PUBLIC_BASE_URL, true],
    ['stored', storedUrl, false],
  ];

  for (const [source, value, locked] of candidates) {
    const consoleUrl = normalizeServerUrl(value);
    if (consoleUrl) return { source, consoleUrl, locked };
  }

  return { source: 'setup', consoleUrl: null, locked: false };
}

export function desktopConfigPath(userDataPath: string): string {
  return path.join(userDataPath, CONFIG_FILENAME);
}

export function desktopTempConfigPath(userDataPath: string, reqId: string): string {
  const safeReqId = reqId.replace(/[^0-9A-Za-z._-]/g, '_');
  if (!safeReqId) {
    throw new Error('Invalid reqId for temporary desktop config');
  }
  return path.join(userDataPath, `${CONFIG_FILENAME}.${safeReqId}.tmp`);
}

export function readStoredServerUrl(userDataPath: string): string | null {
  const filePath = desktopConfigPath(userDataPath);
  if (!existsSync(filePath)) return null;
  try {
    const parsed = JSON.parse(readFileSync(filePath, 'utf-8')) as { serverUrl?: unknown };
    return typeof parsed.serverUrl === 'string' ? normalizeServerUrl(parsed.serverUrl) : null;
  } catch {
    return null;
  }
}

export function stageTempStoredServerUrl(userDataPath: string, serverUrl: string, reqId: string): {
  normalized: string;
  tempPath: string;
} {
  const normalized = normalizeServerUrl(serverUrl);
  if (!normalized) throw new Error('Invalid AgentHub server URL');
  mkdirSync(userDataPath, { recursive: true });
  const tempPath = desktopTempConfigPath(userDataPath, reqId);
  writeFileSync(tempPath, `${JSON.stringify({ serverUrl: normalized }, null, 2)}\n`, 'utf-8');
  return { normalized, tempPath };
}

export function commitStagedServerUrl(userDataPath: string, tempPath: string): void {
  renameSync(tempPath, desktopConfigPath(userDataPath));
}

export function writeStoredServerUrl(userDataPath: string, serverUrl: string, reqId = `sync-${process.pid}-${Date.now()}`): string {
  const { normalized, tempPath } = stageTempStoredServerUrl(userDataPath, serverUrl, reqId);
  commitStagedServerUrl(userDataPath, tempPath);
  return normalized;
}

export function clearStoredServerUrlWithReceipt(userDataPath: string): {
  targetConfigCommits: 1;
  sideEffectsObserved: 0 | 1;
} {
  const filePath = desktopConfigPath(userDataPath);
  if (!existsSync(filePath)) {
    return { targetConfigCommits: 1, sideEffectsObserved: 0 };
  }
  rmSync(filePath);
  return { targetConfigCommits: 1, sideEffectsObserved: 1 };
}

export function clearStoredServerUrl(userDataPath: string): void {
  clearStoredServerUrlWithReceipt(userDataPath);
}
