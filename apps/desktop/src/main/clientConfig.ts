import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { normalizeHostedAppUrl } from './hostedDistribution.js';

const CONFIG_FILENAME = 'agenthub-desktop.json';

export type StartupConsoleSource = 'stored' | 'argv' | 'desktop_env' | 'public_env' | 'hosted' | 'setup';

type DesktopConfigFile = {
  serverUrl?: unknown;
  hostedOnboardingSeen?: unknown;
};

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

function isAllowedInsecureHost(hostname: string): boolean {
  const normalized = hostname.trim().toLowerCase().replace(/^\[|\]$/g, '');
  if (!normalized) return false;
  if (normalized === 'localhost' || normalized === '127.0.0.1' || normalized === '::1') {
    return true;
  }
  if (normalized.endsWith('.local') || normalized.endsWith('.ts.net')) {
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
  return argv
    .map((value) => value.trim())
    .find((value) => value.startsWith('--url='))
    ?.slice('--url='.length) ?? null;
}

export function resolveStartupConsoleTarget({
  argv = process.argv,
  env = process.env,
  storedUrl,
  hostedUrl,
}: {
  argv?: string[];
  env?: NodeJS.ProcessEnv | Record<string, string | undefined>;
  storedUrl?: string | null;
  hostedUrl?: string | null;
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

  const hostedConsoleUrl = normalizeHostedAppUrl(hostedUrl);
  if (hostedConsoleUrl) return { source: 'hosted', consoleUrl: hostedConsoleUrl, locked: false };

  return { source: 'setup', consoleUrl: null, locked: false };
}

export function desktopConfigPath(userDataPath: string): string {
  return path.join(userDataPath, CONFIG_FILENAME);
}

function readDesktopConfig(userDataPath: string): DesktopConfigFile {
  const filePath = desktopConfigPath(userDataPath);
  if (!existsSync(filePath)) return {};
  try {
    const parsed: unknown = JSON.parse(readFileSync(filePath, 'utf-8'));
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? (parsed as DesktopConfigFile) : {};
  } catch {
    return {};
  }
}

function writeDesktopConfig(userDataPath: string, config: DesktopConfigFile): void {
  const filePath = desktopConfigPath(userDataPath);
  if (Object.keys(config).length === 0) {
    if (existsSync(filePath)) rmSync(filePath);
    return;
  }
  mkdirSync(userDataPath, { recursive: true });
  writeFileSync(filePath, `${JSON.stringify(config, null, 2)}\n`, 'utf-8');
}

export function readStoredServerUrl(userDataPath: string): string | null {
  const { serverUrl } = readDesktopConfig(userDataPath);
  return typeof serverUrl === 'string' ? normalizeServerUrl(serverUrl) : null;
}

export function writeStoredServerUrl(userDataPath: string, serverUrl: string): string {
  const normalized = normalizeServerUrl(serverUrl);
  if (!normalized) throw new Error('Invalid AgentHub server URL');
  writeDesktopConfig(userDataPath, { ...readDesktopConfig(userDataPath), serverUrl: normalized });
  return normalized;
}

export function clearStoredServerUrl(userDataPath: string): void {
  const config = readDesktopConfig(userDataPath);
  delete config.serverUrl;
  writeDesktopConfig(userDataPath, config);
}

export function hasSeenHostedOnboarding(userDataPath: string): boolean {
  return readDesktopConfig(userDataPath).hostedOnboardingSeen === true;
}

export function markHostedOnboardingSeen(userDataPath: string): boolean {
  try {
    writeDesktopConfig(userDataPath, { ...readDesktopConfig(userDataPath), hostedOnboardingSeen: true });
    return true;
  } catch {
    return false;
  }
}
