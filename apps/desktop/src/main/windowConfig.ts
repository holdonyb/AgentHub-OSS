import path from 'node:path';
import type { BrowserWindowConstructorOptions } from 'electron';
import type { HostedEntryMode } from './hostedDistribution.js';

const ERR_ABORTED = -3;

const ALLOWED_CONSOLE_PERMISSIONS = new Set([
  'media',
  'clipboard-sanitized-write',
  'clipboard-read',
  'notifications',
  'fullscreen',
  'pointerLock',
  'keyboardLock',
]);

export function buildConsoleUrl(
  baseUrl: string,
  view: 'main' | 'island',
  entryMode: HostedEntryMode | null = null,
): string {
  const url = new URL(baseUrl);
  if (view === 'island') {
    url.searchParams.set('view', 'island');
  } else if (entryMode) {
    url.searchParams.set('mode', entryMode);
  }
  return url.toString().replace(/\/$/, '');
}

export function shouldShowConnectionError(
  errorCode: number,
  failedUrl: string,
  isMainFrame: boolean,
  consoleUrl: string | null,
): boolean {
  if (!isMainFrame || errorCode === ERR_ABORTED || !consoleUrl) return false;
  return isTrustedConsoleNavigation(failedUrl, consoleUrl);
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

export function resolvePreloadFilename(kind: 'main' | 'island' | 'setup'): 'preload.cjs' | 'preload-console.cjs' {
  return kind === 'setup' ? 'preload.cjs' : 'preload-console.cjs';
}

function selectWindowPreloadPath(kind: 'main' | 'island' | 'setup', preloadPath: string): string {
  const expectedFile = resolvePreloadFilename(kind);
  const base = path.basename(preloadPath);
  if (kind !== 'setup' && base === 'preload.cjs') {
    return path.join(path.dirname(preloadPath), expectedFile);
  }
  if (kind === 'setup' && base === 'preload-console.cjs') {
    return path.join(path.dirname(preloadPath), expectedFile);
  }
  return preloadPath;
}

export function createWindowOptions({
  kind,
  preloadPath,
  darkMode = false,
  hostedChoice = false,
}: {
  kind: 'main' | 'island' | 'setup';
  preloadPath: string;
  darkMode?: boolean;
  hostedChoice?: boolean;
}): BrowserWindowConstructorOptions {
  const effectivePreload = selectWindowPreloadPath(kind, preloadPath);
  const common: BrowserWindowConstructorOptions = {
    show: false,
    backgroundColor: darkMode ? '#10151d' : '#f5f7fa',
    autoHideMenuBar: true,
    webPreferences: {
      preload: effectivePreload,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  };

  if (kind === 'island') {
    return {
      ...common,
      width: 460,
      height: 740,
      minWidth: 360,
      minHeight: 520,
      title: 'AgentHub Island',
      frame: true,
      alwaysOnTop: true,
      skipTaskbar: true,
    };
  }

  if (kind === 'setup') {
    return {
      ...common,
      width: 520,
      height: hostedChoice ? 520 : 420,
      minWidth: 420,
      minHeight: 360,
      title: 'AgentHub Setup',
      resizable: true,
    };
  }

  return {
    ...common,
    width: 1320,
    height: 860,
    minWidth: 1040,
    minHeight: 680,
    title: 'AgentHub',
  };
}
