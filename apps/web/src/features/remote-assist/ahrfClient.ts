export const AHRF_HEADER_BYTES = 26;
export const AHRF_TILE_HEADER_BYTES = 14;
export const AHRF_VERSION = 1;

export const AhrfFrameKind = {
  KEYFRAME_FULL: 1,
  DIRTY_TILES: 2,
  LOSSLESS_POLISH: 3,
  CURSOR_ONLY: 4,
} as const;

export type AhrfFrameKindCode = (typeof AhrfFrameKind)[keyof typeof AhrfFrameKind];

export const AhrfFlags = {
  CURSOR_VISIBLE: 0x01,
  IS_SECURE_DESKTOP: 0x02,
  UAC_ELEVATION_NEEDED: 0x04,
  INPUT_ENABLED: 0x08,
} as const;

export const AhrfTileCodec = {
  JPEG: 1,
  PNG: 2,
} as const;

export type AhrfTileCodecCode = (typeof AhrfTileCodec)[keyof typeof AhrfTileCodec];
export type AhrfTileMimeType = 'image/jpeg' | 'image/png';

export interface AhrfDecodedFlags {
  cursorVisible: boolean;
  isSecureDesktop: boolean;
  uacElevationNeeded: boolean;
  inputEnabled: boolean;
}

export interface AhrfTile {
  x: number;
  y: number;
  w: number;
  h: number;
  codec: AhrfTileCodecCode;
  mimeType: AhrfTileMimeType;
  reserved: number;
  payloadLen: number;
  payload: ArrayBuffer;
  bytes: Uint8Array;
}

export interface ParsedAhrfFrame {
  version: 1;
  kind: AhrfFrameKindCode;
  rawFlags: number;
  flags: AhrfDecodedFlags;
  monitorIndex: number;
  frameSeq: number;
  screenWidth: number;
  screenHeight: number;
  cursorX: number;
  cursorY: number;
  tileCount: number;
  captureTsMs: number;
  byteLength: number;
  tiles: AhrfTile[];
}

export interface AhrfAckMessage {
  type: 'ack';
  frame_seq: number;
  capture_ts_ms: number;
}

export interface AhrfPingMessage {
  type: 'ping';
  client_ts: number;
}

export interface AhrfTelemetrySnapshot {
  fps: number;
  kbps: number;
  rttMs: number | null;
  losslessPolished: boolean;
  lastFrameSeq: number | null;
  screenWidth: number;
  screenHeight: number;
  monitorIndex: number;
  cursorX: number;
  cursorY: number;
  flags: AhrfDecodedFlags;
}

export interface DecodedBitmapHandle {
  close?: () => void;
}

export type TileBitmapDecoder = (tile: AhrfTile) => Promise<(CanvasImageSource & DecodedBitmapHandle) | null>;

export function decodeAhrfFlags(rawFlags: number): AhrfDecodedFlags {
  return {
    cursorVisible: (rawFlags & AhrfFlags.CURSOR_VISIBLE) !== 0,
    isSecureDesktop: (rawFlags & AhrfFlags.IS_SECURE_DESKTOP) !== 0,
    uacElevationNeeded: (rawFlags & AhrfFlags.UAC_ELEVATION_NEEDED) !== 0,
    inputEnabled: (rawFlags & AhrfFlags.INPUT_ENABLED) !== 0,
  };
}

export function codecToMimeType(codec: number): AhrfTileMimeType {
  if (codec === AhrfTileCodec.JPEG) return 'image/jpeg';
  if (codec === AhrfTileCodec.PNG) return 'image/png';
  throw new Error(`Unsupported AHRF tile codec: ${codec}`);
}

export function parseAhrfFrame(buffer: ArrayBuffer): ParsedAhrfFrame {
  if (buffer.byteLength < AHRF_HEADER_BYTES) {
    throw new Error(`Truncated AHRF header: expected >= ${AHRF_HEADER_BYTES} bytes, got ${buffer.byteLength}`);
  }
  const view = new DataView(buffer);
  if (
    view.getUint8(0) !== 0x41 || // 'A'
    view.getUint8(1) !== 0x48 || // 'H'
    view.getUint8(2) !== 0x52 || // 'R'
    view.getUint8(3) !== 0x46    // 'F'
  ) {
    throw new Error('Invalid AHRF magic header');
  }

  const version = view.getUint8(4);
  if (version !== AHRF_VERSION) {
    throw new Error(`Unsupported AHRF version: ${version}`);
  }

  const rawKind = view.getUint8(5);
  if (
    rawKind !== AhrfFrameKind.KEYFRAME_FULL &&
    rawKind !== AhrfFrameKind.DIRTY_TILES &&
    rawKind !== AhrfFrameKind.LOSSLESS_POLISH &&
    rawKind !== AhrfFrameKind.CURSOR_ONLY
  ) {
    throw new Error(`Unsupported AHRF frame kind: ${rawKind}`);
  }

  const rawFlags = view.getUint8(6);
  const monitorIndex = view.getUint8(7);
  const frameSeq = view.getUint32(8, false);
  const screenWidth = view.getUint16(12, false);
  const screenHeight = view.getUint16(14, false);
  const cursorX = view.getInt16(16, false);
  const cursorY = view.getInt16(18, false);
  const tileCount = view.getUint16(20, false);
  const captureTsMs = view.getUint32(22, false);

  if (rawKind === AhrfFrameKind.CURSOR_ONLY && tileCount !== 0) {
    throw new Error(`Invalid AHRF CURSOR_ONLY frame: expected 0 tiles, got ${tileCount}`);
  }

  const tiles: AhrfTile[] = [];
  let offset = AHRF_HEADER_BYTES;

  for (let index = 0; index < tileCount; index += 1) {
    if (offset + AHRF_TILE_HEADER_BYTES > buffer.byteLength) {
      throw new Error(`Truncated AHRF tile header at tile ${index}`);
    }
    const x = view.getUint16(offset, false);
    const y = view.getUint16(offset + 2, false);
    const w = view.getUint16(offset + 4, false);
    const h = view.getUint16(offset + 6, false);
    const rawCodec = view.getUint8(offset + 8);
    const mimeType = codecToMimeType(rawCodec);
    const codec = rawCodec as AhrfTileCodecCode;
    const reserved = view.getUint8(offset + 9);
    const payloadLen = view.getUint32(offset + 10, false);

    const payloadStart = offset + AHRF_TILE_HEADER_BYTES;
    const payloadEnd = payloadStart + payloadLen;
    if (payloadEnd > buffer.byteLength) {
      throw new Error(`Truncated AHRF tile payload at tile ${index}: needed ${payloadEnd}, got ${buffer.byteLength}`);
    }
    const payload = buffer.slice(payloadStart, payloadEnd);
    tiles.push({
      x,
      y,
      w,
      h,
      codec,
      mimeType,
      reserved,
      payloadLen,
      payload,
      bytes: new Uint8Array(payload),
    });
    offset = payloadEnd;
  }

  if (offset !== buffer.byteLength) {
    throw new Error(`Unexpected trailing bytes in AHRF frame: parsed ${offset} bytes of ${buffer.byteLength}`);
  }

  return {
    version: 1,
    kind: rawKind,
    rawFlags,
    flags: decodeAhrfFlags(rawFlags),
    monitorIndex,
    frameSeq,
    screenWidth,
    screenHeight,
    cursorX,
    cursorY,
    tileCount,
    captureTsMs,
    byteLength: buffer.byteLength,
    tiles,
  };
}

export interface EncodeAhrfFrameInput {
  kind: AhrfFrameKindCode;
  flags?: number;
  monitorIndex?: number;
  frameSeq: number;
  screenWidth: number;
  screenHeight: number;
  cursorX?: number;
  cursorY?: number;
  captureTsMs?: number;
  tiles?: Array<{
    x: number;
    y: number;
    w: number;
    h: number;
    codec: AhrfTileCodecCode;
    reserved?: number;
    bytes: Uint8Array;
  }>;
}

export function encodeAhrfFrame(input: EncodeAhrfFrameInput): ArrayBuffer {
  const tiles = input.tiles ?? [];
  const totalBytes = AHRF_HEADER_BYTES + tiles.reduce((sum, tile) => sum + AHRF_TILE_HEADER_BYTES + tile.bytes.byteLength, 0);
  const buffer = new ArrayBuffer(totalBytes);
  const view = new DataView(buffer);
  const out = new Uint8Array(buffer);

  view.setUint8(0, 0x41);
  view.setUint8(1, 0x48);
  view.setUint8(2, 0x52);
  view.setUint8(3, 0x46);
  view.setUint8(4, AHRF_VERSION);
  view.setUint8(5, input.kind);
  view.setUint8(6, input.flags ?? (AhrfFlags.CURSOR_VISIBLE | AhrfFlags.INPUT_ENABLED));
  view.setUint8(7, input.monitorIndex ?? 0);
  view.setUint32(8, input.frameSeq >>> 0, false);
  view.setUint16(12, input.screenWidth, false);
  view.setUint16(14, input.screenHeight, false);
  view.setInt16(16, input.cursorX ?? 0, false);
  view.setInt16(18, input.cursorY ?? 0, false);
  view.setUint16(20, tiles.length, false);
  view.setUint32(22, (input.captureTsMs ?? 0) >>> 0, false);

  let offset = AHRF_HEADER_BYTES;
  for (const tile of tiles) {
    view.setUint16(offset, tile.x, false);
    view.setUint16(offset + 2, tile.y, false);
    view.setUint16(offset + 4, tile.w, false);
    view.setUint16(offset + 6, tile.h, false);
    view.setUint8(offset + 8, tile.codec);
    view.setUint8(offset + 9, tile.reserved ?? 0);
    view.setUint32(offset + 10, tile.bytes.byteLength >>> 0, false);
    out.set(tile.bytes, offset + AHRF_TILE_HEADER_BYTES);
    offset += AHRF_TILE_HEADER_BYTES + tile.bytes.byteLength;
  }
  return buffer;
}

const defaultTileDecoder: TileBitmapDecoder = async (tile) => {
  if (typeof globalThis.createImageBitmap === 'function') {
    const blob = new Blob([tile.payload], { type: tile.mimeType });
    return globalThis.createImageBitmap(blob);
  }
  return null;
};

function isOlderFrameSeq(candidate: number, reference: number): boolean {
  if (candidate === reference) return true;
  const diff = (candidate - reference) >>> 0;
  return diff > 0x80000000;
}

export interface AhrfCanvasRendererOptions {
  canvas?: HTMLCanvasElement | null;
  now?: () => number;
  decodeTile?: TileBitmapDecoder;
  onAck?: (ack: AhrfAckMessage) => void;
  onTelemetry?: (snapshot: AhrfTelemetrySnapshot, frame?: ParsedAhrfFrame) => void;
}

export class AhrfCanvasRenderer {
  private canvas: HTMLCanvasElement | null;
  private readonly now: () => number;
  private readonly decodeTile: TileBitmapDecoder;
  private readonly onAck?: (ack: AhrfAckMessage) => void;
  private readonly onTelemetry?: (snapshot: AhrfTelemetrySnapshot, frame?: ParsedAhrfFrame) => void;
  private disposed = false;
  private renderChain: Promise<void> = Promise.resolve();

  private lastFrameSeq: number | null = null;
  private screenWidth = 0;
  private screenHeight = 0;
  private monitorIndex = 0;
  private cursorX = 0;
  private cursorY = 0;
  private flags: AhrfDecodedFlags = {
    cursorVisible: true,
    isSecureDesktop: false,
    uacElevationNeeded: false,
    inputEnabled: true,
  };
  private losslessPolished = false;
  private rttMs: number | null = null;
  private lastPingClientTs: number | null = null;

  private readonly frameTimestamps: number[] = [];
  private readonly byteSamples: Array<{ ts: number; bytes: number }> = [];

  constructor(options: AhrfCanvasRendererOptions = {}) {
    this.canvas = options.canvas ?? null;
    this.now = options.now ?? (() => (typeof performance !== 'undefined' ? performance.now() : Date.now()));
    this.decodeTile = options.decodeTile ?? defaultTileDecoder;
    this.onAck = options.onAck;
    this.onTelemetry = options.onTelemetry;
  }

  setCanvas(canvas: HTMLCanvasElement | null): void {
    this.canvas = canvas;
    if (canvas && this.screenWidth > 0 && this.screenHeight > 0) {
      if (canvas.width !== this.screenWidth) canvas.width = this.screenWidth;
      if (canvas.height !== this.screenHeight) canvas.height = this.screenHeight;
    }
  }

  createPing(): AhrfPingMessage {
    const clientTs = Math.round(this.now());
    this.lastPingClientTs = clientTs;
    return { type: 'ping', client_ts: clientTs };
  }

  recordPong(clientTs?: number | null): number | null {
    if (
      this.lastPingClientTs === null ||
      typeof clientTs !== 'number' ||
      !Number.isFinite(clientTs) ||
      clientTs !== this.lastPingClientTs
    ) {
      return this.rttMs;
    }
    const referenceTs = this.lastPingClientTs;
    this.lastPingClientTs = null;
    const sample = Math.max(1, Math.round(this.now() - referenceTs));
    this.rttMs = this.rttMs === null ? sample : Math.max(1, Math.round(this.rttMs * 0.65 + sample * 0.35));
    this.onTelemetry?.(this.getTelemetry());
    return this.rttMs;
  }

  private pruneSlidingWindows(currentTs: number): void {
    const cutoff = currentTs - 1000;
    while (this.frameTimestamps.length > 0 && this.frameTimestamps[0] < cutoff) {
      this.frameTimestamps.shift();
    }
    while (this.byteSamples.length > 0 && this.byteSamples[0].ts < cutoff) {
      this.byteSamples.shift();
    }
  }

  getTelemetry(): AhrfTelemetrySnapshot {
    const currentTs = this.now();
    this.pruneSlidingWindows(currentTs);
    const totalBytes = this.byteSamples.reduce((sum, item) => sum + item.bytes, 0);
    return {
      fps: this.frameTimestamps.length,
      kbps: Math.round((totalBytes / 1024) * 10) / 10,
      rttMs: this.rttMs,
      losslessPolished: this.losslessPolished,
      lastFrameSeq: this.lastFrameSeq,
      screenWidth: this.screenWidth,
      screenHeight: this.screenHeight,
      monitorIndex: this.monitorIndex,
      cursorX: this.cursorX,
      cursorY: this.cursorY,
      flags: { ...this.flags },
    };
  }

  pushFrame(buffer: ArrayBuffer): Promise<ParsedAhrfFrame> {
    if (this.disposed) {
      return Promise.reject(new Error('AHRF renderer has been disposed'));
    }
    const arrivalTs = this.now();
    this.byteSamples.push({ ts: arrivalTs, bytes: buffer.byteLength });
    const frame = parseAhrfFrame(buffer);

    // Kick off hardware image decoding immediately off the main thread in parallel,
    // while strictly serializing canvas composition in frameSeq order.
    const decodeBatch = Promise.allSettled(frame.tiles.map((tile) => this.decodeTile(tile)));

    const task = this.renderChain.then(async () => {
      const settled = await decodeBatch;
      const closeAllRemaining = (startIndex: number) => {
        for (let idx = startIndex; idx < settled.length; idx += 1) {
          const entry = settled[idx];
          if (entry.status === 'fulfilled' && entry.value) {
            try {
              entry.value.close?.();
            } catch {
              // Ensure cleanup never interrupts frame processing.
            }
          }
        }
      };

      if (this.disposed) {
        closeAllRemaining(0);
        return frame;
      }

      const sequenceReset = frame.kind === AhrfFrameKind.KEYFRAME_FULL && frame.frameSeq <= 1;
      const isCursorSameSeq = frame.kind === AhrfFrameKind.CURSOR_ONLY && frame.frameSeq === this.lastFrameSeq;
      if (
        this.lastFrameSeq !== null &&
        !sequenceReset &&
        !isCursorSameSeq &&
        isOlderFrameSeq(frame.frameSeq, this.lastFrameSeq)
      ) {
        closeAllRemaining(0);
        this.onAck?.({
          type: 'ack',
          frame_seq: this.lastFrameSeq,
          capture_ts_ms: frame.captureTsMs,
        });
        return frame;
      }

      this.lastFrameSeq = frame.frameSeq;
      this.flags = frame.flags;
      this.monitorIndex = frame.monitorIndex;
      this.cursorX = frame.cursorX;
      this.cursorY = frame.cursorY;
      if (frame.screenWidth > 0 && frame.screenHeight > 0) {
        this.screenWidth = frame.screenWidth;
        this.screenHeight = frame.screenHeight;
      }

      const canvas = this.canvas;
      let ctx: CanvasRenderingContext2D | null = null;
      if (canvas && this.screenWidth > 0 && this.screenHeight > 0) {
        if (canvas.width !== this.screenWidth) canvas.width = this.screenWidth;
        if (canvas.height !== this.screenHeight) canvas.height = this.screenHeight;
        try {
          ctx = canvas.getContext('2d', { alpha: false }) ?? canvas.getContext('2d');
        } catch {
          ctx = null;
        }
      }

      for (let idx = 0; idx < frame.tiles.length; idx += 1) {
        const tile = frame.tiles[idx];
        const decoded = settled[idx];
        const bitmap = decoded.status === 'fulfilled' ? decoded.value : null;
        try {
          if (ctx) {
            if (bitmap) {
              ctx.drawImage(bitmap, tile.x, tile.y, tile.w, tile.h);
            } else if (typeof globalThis.createImageBitmap !== 'function' && typeof ctx.fillRect === 'function') {
              // Deterministic non-blocking fallback in headless unit test environments without createImageBitmap.
              ctx.fillRect(tile.x, tile.y, tile.w, tile.h);
            }
          }
        } finally {
          bitmap?.close?.();
        }
      }

      const renderDoneTs = this.now();
      if (frame.kind !== AhrfFrameKind.CURSOR_ONLY) {
        this.frameTimestamps.push(renderDoneTs);
      }
      if (frame.kind === AhrfFrameKind.LOSSLESS_POLISH) {
        this.losslessPolished = true;
      } else if (frame.kind === AhrfFrameKind.KEYFRAME_FULL || frame.kind === AhrfFrameKind.DIRTY_TILES) {
        this.losslessPolished = frame.tiles.length > 0 && frame.tiles.every((tile) => tile.codec === AhrfTileCodec.PNG);
      }

      this.pruneSlidingWindows(renderDoneTs);
      this.onAck?.({
        type: 'ack',
        frame_seq: frame.frameSeq,
        capture_ts_ms: frame.captureTsMs,
      });
      this.onTelemetry?.(this.getTelemetry(), frame);
      return frame;
    });

    this.renderChain = task.then(
      () => undefined,
      () => undefined,
    );
    return task;
  }

  dispose(): void {
    this.disposed = true;
    this.canvas = null;
  }
}

export interface CanvasContentBox {
  offsetX: number;
  offsetY: number;
  renderedWidth: number;
  renderedHeight: number;
}

export interface NormalizedCanvasPoint extends CanvasContentBox {
  nx: number;
  ny: number;
  pixelX: number;
  pixelY: number;
  inside: boolean;
}

function clamp01(value: number): number {
  if (!Number.isFinite(value)) return 0;
  if (value < 0) return 0;
  if (value > 1) return 1;
  return value;
}

export function computeCanvasContentBox(
  rect: Pick<DOMRectReadOnly, 'width' | 'height'>,
  screenWidth: number,
  screenHeight: number,
  fitMode: 'fit' | 'actual' = 'fit',
): CanvasContentBox {
  const boxWidth = rect.width > 0 ? rect.width : Math.max(1, screenWidth || 1920);
  const boxHeight = rect.height > 0 ? rect.height : Math.max(1, screenHeight || 1080);
  if (fitMode === 'actual' || screenWidth <= 0 || screenHeight <= 0) {
    return {
      offsetX: 0,
      offsetY: 0,
      renderedWidth: boxWidth,
      renderedHeight: boxHeight,
    };
  }
  const containerAspect = boxWidth / boxHeight;
  const imageAspect = screenWidth / screenHeight;
  if (containerAspect > imageAspect) {
    const renderedHeight = boxHeight;
    const renderedWidth = boxHeight * imageAspect;
    return {
      offsetX: (boxWidth - renderedWidth) / 2,
      offsetY: 0,
      renderedWidth,
      renderedHeight,
    };
  }
  const renderedWidth = boxWidth;
  const renderedHeight = boxWidth / imageAspect;
  return {
    offsetX: 0,
    offsetY: (boxHeight - renderedHeight) / 2,
    renderedWidth,
    renderedHeight,
  };
}

export function computeNormalizedCanvasPoint(
  clientX: number,
  clientY: number,
  rect: Pick<DOMRectReadOnly, 'left' | 'top' | 'width' | 'height'>,
  screenWidth: number,
  screenHeight: number,
  fitMode: 'fit' | 'actual' = 'fit',
): NormalizedCanvasPoint {
  const box = computeCanvasContentBox(rect, screenWidth, screenHeight, fitMode);
  const localX = clientX - rect.left - box.offsetX;
  const localY = clientY - rect.top - box.offsetY;
  const inside =
    localX >= 0 &&
    localX <= box.renderedWidth &&
    localY >= 0 &&
    localY <= box.renderedHeight;
  const nx = Math.round(clamp01(localX / box.renderedWidth) * 1_000_000) / 1_000_000;
  const ny = Math.round(clamp01(localY / box.renderedHeight) * 1_000_000) / 1_000_000;
  const effectiveW = Math.max(1, screenWidth);
  const effectiveH = Math.max(1, screenHeight);
  return {
    ...box,
    nx,
    ny,
    pixelX: Math.round(nx * (effectiveW - 1)),
    pixelY: Math.round(ny * (effectiveH - 1)),
    inside,
  };
}

export function projectNormalizedPointToOverlay(
  nx: number,
  ny: number,
  rect: Pick<DOMRectReadOnly, 'width' | 'height'>,
  screenWidth: number,
  screenHeight: number,
  fitMode: 'fit' | 'actual' = 'fit',
): { x: number; y: number } {
  const box = computeCanvasContentBox(rect, screenWidth, screenHeight, fitMode);
  return {
    x: box.offsetX + clamp01(nx) * box.renderedWidth,
    y: box.offsetY + clamp01(ny) * box.renderedHeight,
  };
}

const CODE_TO_WINDOWS_VK: Readonly<Record<string, number>> = {
  Backspace: 0x08,
  Tab: 0x09,
  Enter: 0x0d,
  NumpadEnter: 0x0d,
  ShiftLeft: 0xa0,
  ShiftRight: 0xa1,
  ControlLeft: 0xa2,
  ControlRight: 0xa3,
  AltLeft: 0xa4,
  AltRight: 0xa5,
  Pause: 0x13,
  CapsLock: 0x14,
  Escape: 0x1b,
  Space: 0x20,
  PageUp: 0x21,
  PageDown: 0x22,
  End: 0x23,
  Home: 0x24,
  ArrowLeft: 0x25,
  ArrowUp: 0x26,
  ArrowRight: 0x27,
  ArrowDown: 0x28,
  PrintScreen: 0x2c,
  Insert: 0x2d,
  Delete: 0x2e,

  Digit0: 0x30,
  Digit1: 0x31,
  Digit2: 0x32,
  Digit3: 0x33,
  Digit4: 0x34,
  Digit5: 0x35,
  Digit6: 0x36,
  Digit7: 0x37,
  Digit8: 0x38,
  Digit9: 0x39,

  KeyA: 0x41,
  KeyB: 0x42,
  KeyC: 0x43,
  KeyD: 0x44,
  KeyE: 0x45,
  KeyF: 0x46,
  KeyG: 0x47,
  KeyH: 0x48,
  KeyI: 0x49,
  KeyJ: 0x4a,
  KeyK: 0x4b,
  KeyL: 0x4c,
  KeyM: 0x4d,
  KeyN: 0x4e,
  KeyO: 0x4f,
  KeyP: 0x50,
  KeyQ: 0x51,
  KeyR: 0x52,
  KeyS: 0x53,
  KeyT: 0x54,
  KeyU: 0x55,
  KeyV: 0x56,
  KeyW: 0x57,
  KeyX: 0x58,
  KeyY: 0x59,
  KeyZ: 0x5a,

  MetaLeft: 0x5b,
  OSLeft: 0x5b,
  MetaRight: 0x5c,
  OSRight: 0x5c,
  ContextMenu: 0x5d,

  Numpad0: 0x60,
  Numpad1: 0x61,
  Numpad2: 0x62,
  Numpad3: 0x63,
  Numpad4: 0x64,
  Numpad5: 0x65,
  Numpad6: 0x66,
  Numpad7: 0x67,
  Numpad8: 0x68,
  Numpad9: 0x69,
  NumpadMultiply: 0x6a,
  NumpadAdd: 0x6b,
  NumpadSeparator: 0x6c,
  NumpadSubtract: 0x6d,
  NumpadDecimal: 0x6e,
  NumpadDivide: 0x6f,

  F1: 0x70,
  F2: 0x71,
  F3: 0x72,
  F4: 0x73,
  F5: 0x74,
  F6: 0x75,
  F7: 0x76,
  F8: 0x77,
  F9: 0x78,
  F10: 0x79,
  F11: 0x7a,
  F12: 0x7b,
  F13: 0x7c,
  F14: 0x7d,
  F15: 0x7e,
  F16: 0x7f,
  F17: 0x80,
  F18: 0x81,
  F19: 0x82,
  F20: 0x83,
  F21: 0x84,
  F22: 0x85,
  F23: 0x86,
  F24: 0x87,

  NumLock: 0x90,
  ScrollLock: 0x91,

  Semicolon: 0xba,
  Equal: 0xbb,
  Comma: 0xbc,
  Minus: 0xbd,
  Period: 0xbe,
  Slash: 0xbf,
  Backquote: 0xc0,
  BracketLeft: 0xdb,
  Backslash: 0xdc,
  IntlBackslash: 0xe2,
  BracketRight: 0xdd,
  Quote: 0xde,
};

const KEY_FALLBACK_TO_WINDOWS_VK: Readonly<Record<string, number>> = {
  Backspace: 0x08,
  Tab: 0x09,
  Enter: 0x0d,
  Shift: 0x10,
  Control: 0x11,
  Alt: 0x12,
  Escape: 0x1b,
  ' ': 0x20,
  PageUp: 0x21,
  PageDown: 0x22,
  End: 0x23,
  Home: 0x24,
  ArrowLeft: 0x25,
  ArrowUp: 0x26,
  ArrowRight: 0x27,
  ArrowDown: 0x28,
  Insert: 0x2d,
  Delete: 0x2e,
  Meta: 0x5b,
};

export function mapKeyboardEventToWindowsVk(code: string, key?: string): number | null {
  if (code && code in CODE_TO_WINDOWS_VK) {
    return CODE_TO_WINDOWS_VK[code];
  }
  if (key) {
    if (key in KEY_FALLBACK_TO_WINDOWS_VK) {
      return KEY_FALLBACK_TO_WINDOWS_VK[key];
    }
    if (key.length === 1) {
      const upper = key.toUpperCase().charCodeAt(0);
      if ((upper >= 0x30 && upper <= 0x39) || (upper >= 0x41 && upper <= 0x5a)) {
        return upper;
      }
    }
  }
  return null;
}

export function mapPointerButtonName(button: number): 'left' | 'middle' | 'right' {
  if (button === 1) return 'middle';
  if (button === 2) return 'right';
  return 'left';
}
