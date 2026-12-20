import { normalizeHostedAppUrl } from '@agenthub/client-core';

export type HostedEntryMode = 'register' | 'login';

interface ExpoConstantsModule {
  default?: { expoConfig?: { extra?: unknown } | null };
  expoConfig?: { extra?: unknown } | null;
}

export function readHostedAppUrl(extra: unknown): string | null {
  if (!extra || typeof extra !== 'object') return null;
  const agenthub = (extra as { agenthub?: unknown }).agenthub;
  if (!agenthub || typeof agenthub !== 'object') return null;
  return normalizeHostedAppUrl((agenthub as { hostedAppUrl?: unknown }).hostedAppUrl);
}

export function resolveHostedAppUrl(): string | null {
  const constants = require('expo-constants') as ExpoConstantsModule;
  return readHostedAppUrl((constants.default ?? constants).expoConfig?.extra);
}

export function hostedConsoleEntryUrl(hostedAppUrl: string, mode: HostedEntryMode): string {
  return `${hostedAppUrl}/?mode=${mode}`;
}
