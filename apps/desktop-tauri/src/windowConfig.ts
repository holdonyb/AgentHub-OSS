export const DEFAULT_CONSOLE_URL = 'https://agenthub.example.com';

export const ALLOWED_CONSOLE_PERMISSIONS = new Set([
  'media',
  'clipboard-sanitized-write',
  'clipboard-read',
  'notifications',
  'fullscreen',
  'pointerLock',
  'keyboardLock',
]);

export type TauriWindowKind = 'main' | 'island' | 'setup';

export interface TauriWindowSpec {
  kind: TauriWindowKind;
  title: string;
  width: number;
  height: number;
  minWidth: number;
  minHeight: number;
  resizable: boolean;
  visible: boolean;
  decorations: boolean;
  alwaysOnTop: boolean;
  skipTaskbar: boolean;
  backgroundColor: '#10151d' | '#f5f7fa';
}

export function resolveConsoleUrl({
  env = process.env,
  argv = process.argv,
}: {
  env?: NodeJS.ProcessEnv | Record<string, string | undefined>;
  argv?: string[];
} = {}): string {
  const argValue = argv
    .map((value) => value.trim())
    .find((value) => value.startsWith('--url='))
    ?.slice('--url='.length);
  const value = (argValue || env.AGENTHUB_DESKTOP_URL || DEFAULT_CONSOLE_URL).trim();
  return value.replace(/\/$/, '');
}

export function buildConsoleUrl(baseUrl: string, view: 'main' | 'island'): string {
  const url = new URL(baseUrl);
  if (view === 'island') {
    url.searchParams.set('view', 'island');
  }
  return url.toString().replace(/\/$/, '');
}

export function buildDesignatedSetupUrl(loopbackPort: number): string {
  if (!Number.isInteger(loopbackPort) || loopbackPort <= 0 || loopbackPort > 65535) {
    throw new Error(`Invalid loopback setup port: ${loopbackPort}`);
  }
  return `http://127.0.0.1:${loopbackPort}/__agenthub_setup`;
}

export function buildSetupRemotePattern(loopbackPort: number): string {
  return `${buildDesignatedSetupUrl(loopbackPort)}?{}#{}`;
}

export function isTrustedConsoleNavigation(targetUrl: string, consoleUrl: string): boolean {
  try {
    const target = new URL(targetUrl);
    const configured = new URL(consoleUrl);
    if (target.protocol !== 'http:' && target.protocol !== 'https:') return false;
    if (target.origin !== configured.origin) return false;
    if (target.pathname === '/chief' || target.pathname.startsWith('/chief/')) return false;
    return true;
  } catch {
    return false;
  }
}

export function isTrustedSetupNavigation(targetUrl: string, setupDocumentUrl: string): boolean {
  return Boolean(setupDocumentUrl) && targetUrl === setupDocumentUrl;
}

export function isAllowedConsolePermissionRequest(
  permission: string,
  requestingUrl: string | undefined,
  consoleUrl: string | null,
): boolean {
  if (!consoleUrl || !requestingUrl) return false;
  if (!ALLOWED_CONSOLE_PERMISSIONS.has(permission)) return false;
  return isTrustedConsoleNavigation(requestingUrl, consoleUrl);
}

export function isAllowedConsolePermissionCheck(
  permission: string,
  webContentsUrl: string | undefined,
  requestingOrigin: string | undefined,
  consoleUrl: string | null,
): boolean {
  const effectiveUrl = webContentsUrl || requestingOrigin;
  return isAllowedConsolePermissionRequest(permission, effectiveUrl, consoleUrl);
}

export function createWindowOptions({
  kind,
  darkMode = false,
}: {
  kind: TauriWindowKind;
  darkMode?: boolean;
}): TauriWindowSpec {
  const backgroundColor = darkMode ? '#10151d' : '#f5f7fa';
  if (kind === 'island') {
    return {
      kind,
      title: 'AgentHub Island',
      width: 460,
      height: 740,
      minWidth: 360,
      minHeight: 520,
      resizable: true,
      visible: false,
      decorations: true,
      alwaysOnTop: true,
      skipTaskbar: true,
      backgroundColor,
    };
  }
  if (kind === 'setup') {
    return {
      kind,
      title: 'AgentHub Setup',
      width: 520,
      height: 420,
      minWidth: 420,
      minHeight: 360,
      resizable: true,
      visible: false,
      decorations: true,
      alwaysOnTop: false,
      skipTaskbar: false,
      backgroundColor,
    };
  }
  return {
    kind,
    title: 'AgentHub',
    width: 1320,
    height: 860,
    minWidth: 1040,
    minHeight: 680,
    resizable: true,
    visible: false,
    decorations: true,
    alwaysOnTop: false,
    skipTaskbar: false,
    backgroundColor,
  };
}
