import { describe, expect, it, vi } from 'vitest';
import {
  AhrfCanvasRenderer,
  AhrfFlags,
  AhrfFrameKind,
  AhrfTileCodec,
  computeNormalizedCanvasPoint,
  encodeAhrfFrame,
  mapKeyboardEventToWindowsVk,
  parseAhrfFrame,
  projectNormalizedPointToOverlay,
  type AhrfAckMessage,
  type AhrfTile,
} from './ahrfClient';
import { buildRemoteAssistWsUrl, isInferenceOnlyWorker, normalizeRemoteAssistSessions } from './remoteAssistApi';

describe('AHRF v1 binary frame parser & renderer client', () => {
  it('parses Big-Endian 26-byte AHRF header, flags, signed cursor coordinates, and multiple tiles', () => {
    const jpegPayload = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x11, 0x22]);
    const pngPayload = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

    const rawBuffer = encodeAhrfFrame({
      kind: AhrfFrameKind.DIRTY_TILES,
      flags:
        AhrfFlags.CURSOR_VISIBLE |
        AhrfFlags.IS_SECURE_DESKTOP |
        AhrfFlags.UAC_ELEVATION_NEEDED |
        AhrfFlags.INPUT_ENABLED,
      monitorIndex: 1,
      frameSeq: 0x01020304,
      screenWidth: 2560,
      screenHeight: 1600,
      cursorX: -12,
      cursorY: 1440,
      captureTsMs: 987654321,
      tiles: [
        { x: 64, y: 128, w: 256, h: 256, codec: AhrfTileCodec.JPEG, bytes: jpegPayload },
        { x: 512, y: 320, w: 128, h: 64, codec: AhrfTileCodec.PNG, bytes: pngPayload },
      ],
    });

    const parsed = parseAhrfFrame(rawBuffer);
    expect(parsed.version).toBe(1);
    expect(parsed.kind).toBe(AhrfFrameKind.DIRTY_TILES);
    expect(parsed.monitorIndex).toBe(1);
    expect(parsed.frameSeq).toBe(0x01020304);
    expect(parsed.screenWidth).toBe(2560);
    expect(parsed.screenHeight).toBe(1600);
    expect(parsed.cursorX).toBe(-12);
    expect(parsed.cursorY).toBe(1440);
    expect(parsed.tileCount).toBe(2);
    expect(parsed.captureTsMs).toBe(987654321);
    expect(parsed.flags).toEqual({
      cursorVisible: true,
      isSecureDesktop: true,
      uacElevationNeeded: true,
      inputEnabled: true,
    });

    expect(parsed.tiles[0]).toMatchObject({
      x: 64,
      y: 128,
      w: 256,
      h: 256,
      codec: AhrfTileCodec.JPEG,
      mimeType: 'image/jpeg',
      payloadLen: jpegPayload.length,
    });
    expect(Array.from(parsed.tiles[0].bytes)).toEqual(Array.from(jpegPayload));

    expect(parsed.tiles[1]).toMatchObject({
      x: 512,
      y: 320,
      w: 128,
      h: 64,
      codec: AhrfTileCodec.PNG,
      mimeType: 'image/png',
      payloadLen: pngPayload.length,
    });
    expect(Array.from(parsed.tiles[1].bytes)).toEqual(Array.from(pngPayload));
  });

  it('rejects malformed magic headers, unsupported versions, and truncated payloads', () => {
    expect(() => parseAhrfFrame(new ArrayBuffer(10))).toThrow(/Truncated AHRF header/);

    const badMagic = new ArrayBuffer(26);
    new Uint8Array(badMagic).set([0x42, 0x41, 0x44, 0x21]);
    expect(() => parseAhrfFrame(badMagic)).toThrow(/Invalid AHRF magic/);

    const badVer = encodeAhrfFrame({
      kind: AhrfFrameKind.CURSOR_ONLY,
      frameSeq: 1,
      screenWidth: 1920,
      screenHeight: 1080,
    });
    new DataView(badVer).setUint8(4, 2);
    expect(() => parseAhrfFrame(badVer)).toThrow(/Unsupported AHRF version/);

    const validWithTile = encodeAhrfFrame({
      kind: AhrfFrameKind.KEYFRAME_FULL,
      frameSeq: 1,
      screenWidth: 1920,
      screenHeight: 1080,
      tiles: [{ x: 0, y: 0, w: 64, h: 64, codec: AhrfTileCodec.JPEG, bytes: new Uint8Array(20) }],
    });
    expect(() => parseAhrfFrame(validWithTile.slice(0, validWithTile.byteLength - 4))).toThrow(
      /Truncated AHRF tile payload/,
    );

    // L3: Reject CURSOR_ONLY frames declaring non-zero tiles.
    const cursorWithTiles = encodeAhrfFrame({
      kind: AhrfFrameKind.CURSOR_ONLY,
      frameSeq: 2,
      screenWidth: 1920,
      screenHeight: 1080,
      tiles: [{ x: 0, y: 0, w: 16, h: 16, codec: AhrfTileCodec.PNG, bytes: new Uint8Array([1, 2, 3]) }],
    });
    expect(() => parseAhrfFrame(cursorWithTiles)).toThrow(/Invalid AHRF CURSOR_ONLY frame/);

    // L3: Reject frames with unexpected trailing bytes after declared tiles.
    const padded = new Uint8Array(validWithTile.byteLength + 4);
    padded.set(new Uint8Array(validWithTile), 0);
    padded.set([0xde, 0xad, 0xbe, 0xef], validWithTile.byteLength);
    expect(() => parseAhrfFrame(padded.buffer)).toThrow(/Unexpected trailing bytes in AHRF frame/);
  });

  it('composites tiles in strict frameSeq order, closes every ImageBitmap immediately, and sends ack + lossless telemetry', async () => {
    const drawOrder: Array<{ x: number; y: number; seqTag: number }> = [];
    const closedBitmaps: number[] = [];
    const acks: AhrfAckMessage[] = [];

    const canvas = document.createElement('canvas');
    const drawImage = vi.fn((bitmap: { seqTag: number }, x: number, y: number) => {
      drawOrder.push({ x, y, seqTag: bitmap.seqTag });
    });
    vi.spyOn(canvas, 'getContext').mockReturnValue({
      drawImage,
      fillRect: vi.fn(),
    } as unknown as CanvasRenderingContext2D);

    let clock = 1000;
    const decodeTile = vi.fn(async (tile: AhrfTile) => {
      const seqTag = tile.bytes[0];
      // Simulate slower decode on frame 1 than frame 2 to verify strict frameSeq ordering.
      if (seqTag === 1) {
        await new Promise((resolve) => setTimeout(resolve, 25));
      }
      const mockBitmap = {
        seqTag,
        close: vi.fn(() => {
          closedBitmaps.push(seqTag);
        }),
      };
      return mockBitmap as unknown as CanvasImageSource & { close: () => void };
    });

    const renderer = new AhrfCanvasRenderer({
      canvas,
      now: () => clock,
      decodeTile,
      onAck: (ack) => acks.push(ack),
    });

    const frame1 = encodeAhrfFrame({
      kind: AhrfFrameKind.KEYFRAME_FULL,
      frameSeq: 1,
      screenWidth: 2560,
      screenHeight: 1600,
      captureTsMs: 101,
      tiles: [{ x: 0, y: 0, w: 2560, h: 1600, codec: AhrfTileCodec.JPEG, bytes: new Uint8Array([1]) }],
    });
    const frame2Polish = encodeAhrfFrame({
      kind: AhrfFrameKind.LOSSLESS_POLISH,
      frameSeq: 2,
      screenWidth: 2560,
      screenHeight: 1600,
      captureTsMs: 251,
      tiles: [{ x: 100, y: 200, w: 512, h: 512, codec: AhrfTileCodec.PNG, bytes: new Uint8Array([2]) }],
    });

    const p1 = renderer.pushFrame(frame1);
    clock = 1016;
    const p2 = renderer.pushFrame(frame2Polish);
    await Promise.all([p1, p2]);

    expect(canvas.width).toBe(2560);
    expect(canvas.height).toBe(1600);
    expect(drawOrder).toEqual([
      { x: 0, y: 0, seqTag: 1 },
      { x: 100, y: 200, seqTag: 2 },
    ]);
    expect(closedBitmaps).toEqual([1, 2]);
    expect(acks).toEqual([
      { type: 'ack', frame_seq: 1, capture_ts_ms: 101 },
      { type: 'ack', frame_seq: 2, capture_ts_ms: 251 },
    ]);

    const ping = renderer.createPing();
    expect(ping).toEqual({ type: 'ping', client_ts: 1016 });
    clock = 1030;
    // L1: Ignore broadcast pong frames from other viewers whose client_ts does not match lastPingClientTs.
    expect(renderer.recordPong(500)).toBeNull();
    expect(renderer.recordPong(undefined)).toBeNull();
    expect(renderer.recordPong(ping.client_ts)).toBe(14);
    // Duplicate pong for already-consumed ping is also ignored.
    clock = 1200;
    expect(renderer.recordPong(ping.client_ts)).toBe(14);

    const telemetry = renderer.getTelemetry();
    expect(telemetry.fps).toBe(2);
    expect(telemetry.losslessPolished).toBe(true);
    expect(telemetry.rttMs).toBe(14);

    // Push an out-of-order stale frameSeq=1 and ensure its bitmap is still closed without overwriting frame 2.
    const staleFrame = encodeAhrfFrame({
      kind: AhrfFrameKind.DIRTY_TILES,
      frameSeq: 1,
      screenWidth: 2560,
      screenHeight: 1600,
      captureTsMs: 90,
      tiles: [{ x: 0, y: 0, w: 64, h: 64, codec: AhrfTileCodec.JPEG, bytes: new Uint8Array([99]) }],
    });
    await renderer.pushFrame(staleFrame);
    expect(drawOrder).toHaveLength(2);
    expect(closedBitmaps).toContain(99);
    renderer.dispose();
  });

  it('maps pointer coordinates accurately across letterboxed and pillarboxed object-fit: contain bounds', () => {
    // 16:10 remote screen (2560x1600) inside a wider 2000x1000 container -> pillarboxed (rendered 1600x1000, offsetX=200)
    const pillarboxRect = { left: 100, top: 50, width: 2000, height: 1000 };
    const topLeftContent = computeNormalizedCanvasPoint(300, 50, pillarboxRect, 2560, 1600, 'fit');
    expect(topLeftContent.inside).toBe(true);
    expect(topLeftContent.nx).toBe(0);
    expect(topLeftContent.ny).toBe(0);

    const centerContent = computeNormalizedCanvasPoint(1100, 550, pillarboxRect, 2560, 1600, 'fit');
    expect(centerContent.nx).toBeCloseTo(0.5, 5);
    expect(centerContent.ny).toBeCloseTo(0.5, 5);

    const outsideLeftBar = computeNormalizedCanvasPoint(150, 550, pillarboxRect, 2560, 1600, 'fit');
    expect(outsideLeftBar.inside).toBe(false);
    expect(outsideLeftBar.nx).toBe(0);

    const overlayPos = projectNormalizedPointToOverlay(0.5, 0.25, pillarboxRect, 2560, 1600, 'fit');
    expect(overlayPos).toEqual({ x: 1000, y: 250 });

    // Letterboxed: 16:9 remote screen (1920x1080) inside a tall 960x1000 container -> rendered 960x540, offsetY=230
    const letterboxRect = { left: 0, top: 0, width: 960, height: 1000 };
    const midLetterbox = computeNormalizedCanvasPoint(480, 500, letterboxRect, 1920, 1080, 'fit');
    expect(midLetterbox.nx).toBeCloseTo(0.5, 5);
    expect(midLetterbox.ny).toBeCloseTo(0.5, 5);
  });

  it('maps KeyboardEvent.code to Windows Virtual-Key codes across letters, digits, function keys, modifiers, and punctuation', () => {
    expect(mapKeyboardEventToWindowsVk('KeyA')).toBe(0x41);
    expect(mapKeyboardEventToWindowsVk('KeyZ')).toBe(0x5a);
    expect(mapKeyboardEventToWindowsVk('Digit0')).toBe(0x30);
    expect(mapKeyboardEventToWindowsVk('Digit9')).toBe(0x39);
    expect(mapKeyboardEventToWindowsVk('F1')).toBe(0x70);
    expect(mapKeyboardEventToWindowsVk('F12')).toBe(0x7b);
    expect(mapKeyboardEventToWindowsVk('Enter')).toBe(0x0d);
    expect(mapKeyboardEventToWindowsVk('Backspace')).toBe(0x08);
    expect(mapKeyboardEventToWindowsVk('Tab')).toBe(0x09);
    expect(mapKeyboardEventToWindowsVk('Space')).toBe(0x20);
    expect(mapKeyboardEventToWindowsVk('Escape')).toBe(0x1b);
    expect(mapKeyboardEventToWindowsVk('ArrowUp')).toBe(0x26);
    expect(mapKeyboardEventToWindowsVk('ArrowLeft')).toBe(0x25);
    expect(mapKeyboardEventToWindowsVk('Home')).toBe(0x24);
    expect(mapKeyboardEventToWindowsVk('End')).toBe(0x23);
    expect(mapKeyboardEventToWindowsVk('PageUp')).toBe(0x21);
    expect(mapKeyboardEventToWindowsVk('PageDown')).toBe(0x22);
    expect(mapKeyboardEventToWindowsVk('Insert')).toBe(0x2d);
    expect(mapKeyboardEventToWindowsVk('Delete')).toBe(0x2e);
    expect(mapKeyboardEventToWindowsVk('ShiftLeft')).toBe(0xa0);
    expect(mapKeyboardEventToWindowsVk('ControlRight')).toBe(0xa3);
    expect(mapKeyboardEventToWindowsVk('AltLeft')).toBe(0xa4);
    expect(mapKeyboardEventToWindowsVk('MetaLeft')).toBe(0x5b);
    expect(mapKeyboardEventToWindowsVk('Semicolon')).toBe(0xba);
    expect(mapKeyboardEventToWindowsVk('BracketLeft')).toBe(0xdb);
    expect(mapKeyboardEventToWindowsVk('Quote')).toBe(0xde);
  });

  it('builds WSS/WS relay URLs and normalizes list responses and inference worker detection', () => {
    expect(
      buildRemoteAssistWsUrl('/api/remote-assist/ws/ra-1', 'tok+1/2=', 'https://agenthub.example.test/app'),
    ).toBe('wss://agenthub.example.test/api/remote-assist/ws/ra-1?role=client&ticket=tok%2B1%2F2%3D');
    expect(
      buildRemoteAssistWsUrl('/api/remote-assist/ws/ra-2', 'abc', 'http://127.0.0.1:43073/'),
    ).toBe('ws://127.0.0.1:43073/api/remote-assist/ws/ra-2?role=client&ticket=abc');

    expect(normalizeRemoteAssistSessions([])).toEqual([]);
    expect(normalizeRemoteAssistSessions({ items: [] })).toEqual([]);
    expect(isInferenceOnlyWorker({ inference_only: true })).toBe(true);
    expect(isInferenceOnlyWorker({ capabilities: { assistant_inference_only_v1: true } })).toBe(true);
    expect(isInferenceOnlyWorker({ capabilities: {} })).toBe(false);
  });
});
