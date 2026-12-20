import { AgentHubApiError, createAgentHubClient, type FetchLike } from '@agenthub/client-core';
import type { NativeAuthPayload, NativeWorkerSummary } from './api/mobileApi';
import { resolveHostedAppUrl } from './config/hostedDistribution';
import { ServerConfigRepository } from './config/serverConfigRepository';
import { expoSecureStore } from './storage/expoSecureStore';

export type MobileRemoteAssistMode = 'view' | 'unattended' | 'control';
export type MobileRemoteAssistQualityMode = 'auto' | 'sharp' | 'smooth';
export type MobileRemoteAssistSessionState =
  | 'pending_consent'
  | 'active'
  | 'stopped'
  | 'expired'
  | 'denied';

export interface MobileRemoteAssistStepUpStatus {
  verified: boolean;
  expires_at: string | null;
}

export interface MobileRemoteAssistSessionRecord {
  assist_session_id: string;
  worker_id: string;
  mode: MobileRemoteAssistMode;
  state: MobileRemoteAssistSessionState;
  clipboard_enabled: boolean;
  ws_path?: string;
  created_at?: string | null;
  started_at?: string | null;
  expires_at?: string | null;
}

export interface MobileRemoteAssistWsTicket {
  ticket: string;
  expires_in_seconds: number;
  client_mode: 'controller' | 'viewer';
  ws_path: string;
}

export interface MobileRemoteAssistApi {
  getRemoteAssistStepUpStatus(signal?: AbortSignal): Promise<MobileRemoteAssistStepUpStatus>;
  verifyRemoteAssistStepUp(
    password: string,
    csrfToken: string,
  ): Promise<MobileRemoteAssistStepUpStatus>;
  createRemoteAssistSession(
    payload: {
      worker_id: string;
      mode: 'view' | 'unattended';
      ttl_minutes?: number;
      reason?: string;
    },
    csrfToken: string,
  ): Promise<MobileRemoteAssistSessionRecord>;
  getRemoteAssistSession(
    assistSessionId: string,
    signal?: AbortSignal,
  ): Promise<MobileRemoteAssistSessionRecord>;
  issueRemoteAssistWsTicket(
    assistSessionId: string,
    csrfToken: string,
  ): Promise<MobileRemoteAssistWsTicket>;
  stopRemoteAssistSession(assistSessionId: string, csrfToken: string): Promise<unknown>;
  buildRemoteAssistWsUrl(wsPath: string, ticket: string): Promise<string>;
}

export function isRemoteDesktopWorkerEligible(
  worker: Pick<NativeWorkerSummary, 'capabilities'> | null | undefined,
): boolean {
  if (!worker || !worker.capabilities || typeof worker.capabilities !== 'object') {
    return false;
  }
  if (
    worker.capabilities.assistant_inference_only_v1 === true ||
    worker.capabilities.inference_only === true
  ) {
    return false;
  }
  return worker.capabilities.remote_desktop_v1 === true;
}

export function buildWsUrlFromServerOrigin(
  serverUrl: string,
  wsPath: string,
  ticket: string,
): string {
  const base = new URL(serverUrl);
  const wsProto = base.protocol === 'https:' ? 'wss:' : 'ws:';
  const trimmedPath = wsPath.trim();
  if (trimmedPath.startsWith('//')) {
    throw new Error('Remote assist WebSocket URL host must match server origin');
  }
  const normalizedPath = trimmedPath.startsWith('/') ? trimmedPath : `/${trimmedPath}`;
  const target = /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmedPath)
    ? new URL(trimmedPath)
    : new URL(normalizedPath, `${wsProto}//${base.host}`);
  if (target.host !== base.host || target.username || target.password) {
    throw new Error('Remote assist WebSocket URL host must match server origin');
  }
  target.protocol = wsProto;
  target.searchParams.set('role', 'client');
  target.searchParams.set('ticket', ticket);
  return target.toString();
}

export function createMobileRemoteAssistClient(options: {
  serverUrl?: string;
  spaceId?: string | null;
  fetcher?: FetchLike;
  me?: () => Promise<NativeAuthPayload>;
} = {}): MobileRemoteAssistApi {
  let cachedServerUrl = options.serverUrl ?? null;
  let cachedSpaceId = options.spaceId;

  const resolveServerUrl = async (): Promise<string> => {
    if (cachedServerUrl) return cachedServerUrl;
    const config = await new ServerConfigRepository(expoSecureStore, resolveHostedAppUrl()).load();
    if (!config?.serverUrl) {
      throw new AgentHubApiError({
        status: 400,
        code: 'SERVER_NOT_CONFIGURED',
        message: '尚未配置服务器地址，请先完成服务器连接设置。',
      });
    }
    cachedServerUrl = config.serverUrl;
    return cachedServerUrl;
  };

  const resolveSpaceHeaders = async (): Promise<Record<string, string>> => {
    if (cachedSpaceId === undefined && options.me) {
      try {
        const auth = await options.me();
        cachedSpaceId = auth.space?.space_id ?? null;
      } catch {
        // Keep undefined fallback if me() is unavailable in test mocks.
      }
    }
    return cachedSpaceId ? { 'X-AgentHub-Space': cachedSpaceId } : {};
  };

  const withClient = async <T>(
    run: (
      client: ReturnType<typeof createAgentHubClient>,
      headers: Record<string, string>,
    ) => Promise<T>,
  ): Promise<T> => {
    const baseUrl = await resolveServerUrl();
    const spaceHeaders = await resolveSpaceHeaders();
    const client = createAgentHubClient({ baseUrl, fetcher: options.fetcher });
    return run(client, spaceHeaders);
  };

  return {
    getRemoteAssistStepUpStatus: (signal) =>
      withClient((client, headers) =>
        client.get<MobileRemoteAssistStepUpStatus>('/api/remote-assist/step-up/status', {
          headers,
          signal,
        }),
      ),
    verifyRemoteAssistStepUp: (password, csrfToken) =>
      withClient((client, headers) =>
        client.post<MobileRemoteAssistStepUpStatus>(
          '/api/remote-assist/step-up',
          { password },
          { csrfToken, headers },
        ),
      ),
    createRemoteAssistSession: (payload, csrfToken) =>
      withClient((client, headers) =>
        client.post<MobileRemoteAssistSessionRecord>('/api/remote-assist/sessions', payload, {
          csrfToken,
          headers,
        }),
      ),
    getRemoteAssistSession: (assistSessionId, signal) =>
      withClient((client, headers) =>
        client.get<MobileRemoteAssistSessionRecord>(
          `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}`,
          { headers, signal },
        ),
      ),
    issueRemoteAssistWsTicket: (assistSessionId, csrfToken) =>
      withClient((client, headers) =>
        client.post<MobileRemoteAssistWsTicket>(
          `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}/ws-ticket`,
          {},
          { csrfToken, headers },
        ),
      ),
    stopRemoteAssistSession: (assistSessionId, csrfToken) =>
      withClient((client, headers) =>
        client.post<unknown>(
          `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}/stop`,
          {},
          { csrfToken, headers },
        ),
      ),
    buildRemoteAssistWsUrl: async (wsPath, ticket) => {
      const serverUrl = await resolveServerUrl();
      return buildWsUrlFromServerOrigin(serverUrl, wsPath, ticket);
    },
  };
}

const BASE64_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';

export function uint8ToBase64(bytes: Uint8Array): string {
  const len = bytes.length;
  if (len === 0) return '';
  const chunks: string[] = [];
  let i = 0;
  while (i + 2 < len) {
    const b0 = bytes[i] ?? 0;
    const b1 = bytes[i + 1] ?? 0;
    const b2 = bytes[i + 2] ?? 0;
    const triple = (b0 << 16) | (b1 << 8) | b2;
    chunks.push(
      BASE64_ALPHABET.charAt((triple >> 18) & 0x3f) +
        BASE64_ALPHABET.charAt((triple >> 12) & 0x3f) +
        BASE64_ALPHABET.charAt((triple >> 6) & 0x3f) +
        BASE64_ALPHABET.charAt(triple & 0x3f),
    );
    i += 3;
  }
  const rem = len - i;
  if (rem === 1) {
    const b0 = bytes[i] ?? 0;
    const triple = b0 << 16;
    chunks.push(
      `${BASE64_ALPHABET.charAt((triple >> 18) & 0x3f)}${BASE64_ALPHABET.charAt((triple >> 12) & 0x3f)}==`,
    );
  } else if (rem === 2) {
    const b0 = bytes[i] ?? 0;
    const b1 = bytes[i + 1] ?? 0;
    const triple = (b0 << 16) | (b1 << 8);
    chunks.push(
      `${BASE64_ALPHABET.charAt((triple >> 18) & 0x3f)}${BASE64_ALPHABET.charAt((triple >> 12) & 0x3f)}${BASE64_ALPHABET.charAt((triple >> 6) & 0x3f)}=`,
    );
  }
  return chunks.join('');
}

export interface ParsedMobileAhrfFrame {
  kind: number;
  frameSeq: number;
  screenWidth: number;
  screenHeight: number;
  cursorX: number;
  cursorY: number;
  captureTsMs: number;
  flags: {
    cursorVisible: boolean;
    isSecureDesktop: boolean;
    uacElevationNeeded: boolean;
    inputEnabled: boolean;
  };
  imageUri: string | null;
}

export function parseMobileAhrfFrame(buffer: ArrayBuffer): ParsedMobileAhrfFrame {
  if (buffer.byteLength < 26) {
    throw new Error('AHRF frame header truncated');
  }
  const view = new DataView(buffer);
  if (
    view.getUint8(0) !== 0x41 ||
    view.getUint8(1) !== 0x48 ||
    view.getUint8(2) !== 0x52 ||
    view.getUint8(3) !== 0x46
  ) {
    throw new Error('Invalid AHRF magic');
  }
  const version = view.getUint8(4);
  if (version !== 1) {
    throw new Error(`Unsupported AHRF version ${version}`);
  }
  const kind = view.getUint8(5);
  const rawFlags = view.getUint8(6);
  const frameSeq = view.getUint32(8, false);
  const screenWidth = view.getUint16(12, false);
  const screenHeight = view.getUint16(14, false);
  const cursorX = view.getInt16(16, false);
  const cursorY = view.getInt16(18, false);
  const tileCount = view.getUint16(20, false);
  const captureTsMs = view.getUint32(22, false);

  let offset = 26;
  let imageUri: string | null = null;
  for (let idx = 0; idx < tileCount; idx += 1) {
    if (offset + 14 > buffer.byteLength) {
      throw new Error('AHRF tile header truncated');
    }
    const tx = view.getUint16(offset, false);
    const ty = view.getUint16(offset + 2, false);
    const tw = view.getUint16(offset + 4, false);
    const th = view.getUint16(offset + 6, false);
    const codec = view.getUint8(offset + 8);
    const payloadLen = view.getUint32(offset + 10, false);
    const start = offset + 14;
    const end = start + payloadLen;
    if (end > buffer.byteLength) {
      throw new Error('AHRF tile payload truncated');
    }
    const isFullTile =
      tileCount === 1 &&
      tx === 0 &&
      ty === 0 &&
      tw === screenWidth &&
      th === screenHeight;
    if ((kind === 1 || isFullTile) && imageUri === null && payloadLen > 0) {
      const mime = codec === 2 ? 'image/png' : 'image/jpeg';
      const bytes = new Uint8Array(buffer, start, payloadLen);
      imageUri = `data:${mime};base64,${uint8ToBase64(bytes)}`;
    }
    offset = end;
  }

  return {
    kind,
    frameSeq,
    screenWidth,
    screenHeight,
    cursorX,
    cursorY,
    captureTsMs,
    flags: {
      cursorVisible: (rawFlags & 0x01) !== 0,
      isSecureDesktop: (rawFlags & 0x02) !== 0,
      uacElevationNeeded: (rawFlags & 0x04) !== 0,
      inputEnabled: (rawFlags & 0x08) !== 0,
    },
    imageUri,
  };
}

function clamp01(value: number): number {
  if (!Number.isFinite(value)) return 0;
  if (value < 0) return 0;
  if (value > 1) return 1;
  return value;
}

export function computeMobileRemoteTap(
  locationX: number,
  locationY: number,
  boxWidth: number,
  boxHeight: number,
  screenWidth: number,
  screenHeight: number,
): { nx: number; ny: number; remoteX: number; remoteY: number; inside: boolean } {
  const safeBoxW = boxWidth > 0 ? boxWidth : Math.max(1, screenWidth || 1920);
  const safeBoxH = boxHeight > 0 ? boxHeight : Math.max(1, screenHeight || 1080);
  const safeScreenW = Math.max(1, screenWidth || 1920);
  const safeScreenH = Math.max(1, screenHeight || 1080);

  const boxAspect = safeBoxW / safeBoxH;
  const imgAspect = safeScreenW / safeScreenH;
  let offsetX = 0;
  let offsetY = 0;
  let renderedW = safeBoxW;
  let renderedH = safeBoxH;
  if (boxAspect > imgAspect) {
    renderedH = safeBoxH;
    renderedW = safeBoxH * imgAspect;
    offsetX = (safeBoxW - renderedW) / 2;
  } else {
    renderedW = safeBoxW;
    renderedH = safeBoxW / imgAspect;
    offsetY = (safeBoxH - renderedH) / 2;
  }

  const localX = locationX - offsetX;
  const localY = locationY - offsetY;
  const inside = localX >= 0 && localX <= renderedW && localY >= 0 && localY <= renderedH;
  const nx = Math.round(clamp01(localX / Math.max(1, renderedW)) * 1_000_000) / 1_000_000;
  const ny = Math.round(clamp01(localY / Math.max(1, renderedH)) * 1_000_000) / 1_000_000;
  return {
    nx,
    ny,
    remoteX: Math.round(nx * Math.max(1, safeScreenW - 1)),
    remoteY: Math.round(ny * Math.max(1, safeScreenH - 1)),
    inside,
  };
}
