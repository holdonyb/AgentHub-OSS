import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';

export const HOSTED_APP_URL_ENV = 'AGENTHUB_HOSTED_APP_URL';
export const HOSTED_DISTRIBUTION_FILENAME = 'hosted-distribution.json';

export type HostedEntryMode = 'register' | 'login';

const HOSTED_HOSTNAME_PATTERN = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const RESERVED_HOSTED_DOMAINS = ['example.com', 'example.net', 'example.org'];
const RESERVED_HOSTED_TLDS = ['example', 'invalid', 'test', 'localhost', 'local', 'internal'];

function isReservedHostedHostname(hostname: string): boolean {
  const tld = hostname.slice(hostname.lastIndexOf('.') + 1);
  if (RESERVED_HOSTED_TLDS.includes(tld)) return true;
  return RESERVED_HOSTED_DOMAINS.some((domain) => hostname === domain || hostname.endsWith(`.${domain}`));
}

export function normalizeHostedAppUrl(value: unknown): string | null {
  const raw = typeof value === 'string' ? value.trim() : '';
  if (!raw || !/^https:\/\/[^/]/i.test(raw) || /[\s\\@?#]/.test(raw)) return null;
  try {
    const url = new URL(raw);
    if (url.protocol !== 'https:' || url.username || url.password) return null;
    if (url.pathname !== '' && url.pathname !== '/') return null;
    const hostname = url.hostname.toLowerCase();
    if (!HOSTED_HOSTNAME_PATTERN.test(hostname) || isReservedHostedHostname(hostname)) return null;
    return `https://${hostname}${url.port ? `:${url.port}` : ''}`;
  } catch {
    return null;
  }
}

export function hostedDistributionPath(appPath: string): string {
  return path.join(appPath, 'dist', HOSTED_DISTRIBUTION_FILENAME);
}

export function readEmbeddedHostedAppUrl(appPath: string): string | null {
  const filePath = hostedDistributionPath(appPath);
  if (!existsSync(filePath)) return null;
  try {
    const parsed = JSON.parse(readFileSync(filePath, 'utf-8')) as { hostedAppUrl?: unknown } | null;
    return normalizeHostedAppUrl(parsed?.hostedAppUrl);
  } catch {
    return null;
  }
}

export function resolveHostedAppUrl({
  appPath,
  isPackaged,
  env = process.env,
}: {
  appPath: string;
  isPackaged: boolean;
  env?: NodeJS.ProcessEnv | Record<string, string | undefined>;
}): string | null {
  const embedded = readEmbeddedHostedAppUrl(appPath);
  if (embedded || isPackaged) return embedded;
  return normalizeHostedAppUrl(env[HOSTED_APP_URL_ENV]);
}

export function resolveHostedEntryMode({
  source,
  onboardingSeen,
}: {
  source: string;
  onboardingSeen: boolean;
}): HostedEntryMode | null {
  return source === 'hosted' && !onboardingSeen ? 'register' : null;
}
