import * as Crypto from 'expo-crypto';

export const AHC2_MAGIC = new Uint8Array([0x41, 0x48, 0x43, 0x32]);
export const AHC2_VERSION = 0x02;
export const AHC2_KEY_ID_LEN = 16;
export const AHC2_NONCE_LEN = 12;
export const AHC2_TAG_LEN = 16;
export const AHC2_HEADER_LEN = 4 + 1 + AHC2_KEY_ID_LEN + AHC2_NONCE_LEN; // 33
export const AHC2_MIN_FRAME_LEN = AHC2_HEADER_LEN + AHC2_TAG_LEN; // 49

let actualBusinessDecryptsCount = 0;

export function getActualBusinessDecrypts(): number {
  return actualBusinessDecryptsCount;
}

export function resetActualBusinessDecrypts(): void {
  actualBusinessDecryptsCount = 0;
}

export function utf8Encode(input: string): Uint8Array {
  if (typeof TextEncoder !== 'undefined') {
    return new TextEncoder().encode(input);
  }
  const out: number[] = [];
  for (let i = 0; i < input.length; i++) {
    const c = input.charCodeAt(i);
    if (c < 0x80) {
      out.push(c);
    } else if (c < 0x800) {
      out.push(0xc0 | (c >> 6), 0x80 | (c & 0x3f));
    } else if (c >= 0xd800 && c <= 0xdbff && i + 1 < input.length) {
      const c2 = input.charCodeAt(++i);
      const cp = 0x10000 + (((c & 0x3ff) << 10) | (c2 & 0x3ff));
      out.push(
        0xf0 | (cp >> 18),
        0x80 | ((cp >> 12) & 0x3f),
        0x80 | ((cp >> 6) & 0x3f),
        0x80 | (cp & 0x3f),
      );
    } else {
      out.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 0x3f), 0x80 | (c & 0x3f));
    }
  }
  return new Uint8Array(out);
}

export function utf8Decode(bytes: Uint8Array): string {
  if (typeof TextDecoder !== 'undefined') {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  }
  let out = '';
  let i = 0;
  while (i < bytes.length) {
    const b0 = bytes[i++] ?? 0;
    if (b0 < 0x80) {
      out += String.fromCharCode(b0);
    } else if ((b0 & 0xe0) === 0xc0) {
      const b1 = bytes[i++] ?? 0;
      out += String.fromCharCode(((b0 & 0x1f) << 6) | (b1 & 0x3f));
    } else if ((b0 & 0xf0) === 0xe0) {
      const b1 = bytes[i++] ?? 0;
      const b2 = bytes[i++] ?? 0;
      out += String.fromCharCode(((b0 & 0x0f) << 12) | ((b1 & 0x3f) << 6) | (b2 & 0x3f));
    } else {
      const b1 = bytes[i++] ?? 0;
      const b2 = bytes[i++] ?? 0;
      const b3 = bytes[i++] ?? 0;
      const cp =
        (((b0 & 0x07) << 18) | ((b1 & 0x3f) << 12) | ((b2 & 0x3f) << 6) | (b3 & 0x3f)) -
        0x10000;
      out += String.fromCharCode(0xd800 | (cp >> 10), 0xdc00 | (cp & 0x3ff));
    }
  }
  return out;
}

export function bytesToLowerHex(bytes: Uint8Array): string {
  let hex = '';
  for (let i = 0; i < bytes.length; i++) {
    hex += (bytes[i] ?? 0).toString(16).padStart(2, '0');
  }
  return hex;
}

export function hexToBytes(hex: string): Uint8Array {
  if (typeof hex !== 'string' || hex.length % 2 !== 0 || !/^[0-9a-fA-F]*$/.test(hex)) {
    throw new Error('Invalid hex input');
  }
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i++) {
    out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

export function bytesToBase64(bytes: Uint8Array): string {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  let result = '';
  for (let i = 0; i < bytes.length; i += 3) {
    const b0 = bytes[i] ?? 0;
    const b1 = i + 1 < bytes.length ? (bytes[i + 1] ?? 0) : 0;
    const b2 = i + 2 < bytes.length ? (bytes[i + 2] ?? 0) : 0;
    const triplet = (b0 << 16) | (b1 << 8) | b2;
    result += alphabet[(triplet >> 18) & 0x3f] ?? '';
    result += alphabet[(triplet >> 12) & 0x3f] ?? '';
    result += i + 1 < bytes.length ? (alphabet[(triplet >> 6) & 0x3f] ?? '') : '=';
    result += i + 2 < bytes.length ? (alphabet[triplet & 0x3f] ?? '') : '=';
  }
  return result;
}

export function base64ToBytes(b64: string): Uint8Array {
  if (typeof b64 !== 'string') {
    throw new Error('Invalid base64 input');
  }
  const trimmed = b64.trim();
  if (trimmed.length % 4 !== 0 || !/^[A-Za-z0-9+/]*={0,2}$/.test(trimmed)) {
    throw new Error('Invalid base64 format');
  }
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  const clean = trimmed.replace(/=+$/, '');
  const outLen = Math.floor((clean.length * 3) / 4);
  const out = new Uint8Array(outLen);
  let outIdx = 0;
  for (let i = 0; i < clean.length; i += 4) {
    const c0 = alphabet.indexOf(clean[i] ?? '');
    const c1 = alphabet.indexOf(clean[i + 1] ?? '');
    const c2 = i + 2 < clean.length ? alphabet.indexOf(clean[i + 2] ?? '') : 0;
    const c3 = i + 3 < clean.length ? alphabet.indexOf(clean[i + 3] ?? '') : 0;
    const n = (c0 << 18) | (c1 << 12) | (c2 << 6) | c3;
    if (outIdx < outLen) out[outIdx++] = (n >> 16) & 0xff;
    if (outIdx < outLen) out[outIdx++] = (n >> 8) & 0xff;
    if (outIdx < outLen) out[outIdx++] = n & 0xff;
  }
  return out;
}

export function csprngBytes(byteLength: number): Uint8Array {
  const buf = new Uint8Array(byteLength);
  Crypto.getRandomValues(buf);
  return buf;
}

const FIRST_64_PRIMES = (() => {
  const primes: number[] = [];
  let candidate = 2;
  while (primes.length < 64) {
    let isPrime = true;
    for (let d = 2; d * d <= candidate; d++) {
      if (candidate % d === 0) {
        isPrime = false;
        break;
      }
    }
    if (isPrime) primes.push(candidate);
    candidate++;
  }
  return primes;
})();

const SHA256_H0 = new Uint32Array(
  FIRST_64_PRIMES.slice(0, 8).map((p) => {
    const frac = Math.sqrt(p) % 1;
    return Math.floor(frac * 0x100000000) >>> 0;
  }),
);

const SHA256_K = new Uint32Array(
  FIRST_64_PRIMES.map((p) => {
    const frac = Math.cbrt(p) % 1;
    return Math.floor(frac * 0x100000000) >>> 0;
  }),
);

function rotr32(v: number, n: number): number {
  return ((v >>> n) | (v << (32 - n))) >>> 0;
}

export function sha256(data: Uint8Array): Uint8Array {
  const h = new Uint32Array(SHA256_H0);
  const bitLenHi = Math.floor((data.length * 8) / 0x100000000) >>> 0;
  const bitLenLo = (data.length * 8) >>> 0;
  const padLen = (64 - ((data.length + 9) % 64)) % 64;
  const totalLen = data.length + 1 + padLen + 8;
  const msg = new Uint8Array(totalLen);
  msg.set(data, 0);
  msg[data.length] = 0x80;
  const dv = new DataView(msg.buffer);
  dv.setUint32(totalLen - 8, bitLenHi, false);
  dv.setUint32(totalLen - 4, bitLenLo, false);

  const w = new Uint32Array(64);
  for (let offset = 0; offset < totalLen; offset += 64) {
    for (let i = 0; i < 16; i++) {
      w[i] = dv.getUint32(offset + i * 4, false);
    }
    for (let i = 16; i < 64; i++) {
      const w15 = w[i - 15]!;
      const w2 = w[i - 2]!;
      const s0 = (rotr32(w15, 7) ^ rotr32(w15, 18) ^ (w15 >>> 3)) >>> 0;
      const s1 = (rotr32(w2, 17) ^ rotr32(w2, 19) ^ (w2 >>> 10)) >>> 0;
      w[i] = (w[i - 16]! + s0 + w[i - 7]! + s1) >>> 0;
    }

    let a = h[0]!;
    let b = h[1]!;
    let c = h[2]!;
    let d = h[3]!;
    let e = h[4]!;
    let f = h[5]!;
    let g = h[6]!;
    let hh = h[7]!;

    for (let i = 0; i < 64; i++) {
      const s1 = (rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25)) >>> 0;
      const ch = ((e & f) ^ (~e & g)) >>> 0;
      const temp1 = (hh + s1 + ch + SHA256_K[i]! + w[i]!) >>> 0;
      const s0 = (rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22)) >>> 0;
      const maj = ((a & b) ^ (a & c) ^ (b & c)) >>> 0;
      const temp2 = (s0 + maj) >>> 0;

      hh = g;
      g = f;
      f = e;
      e = (d + temp1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + temp2) >>> 0;
    }

    h[0] = (h[0]! + a) >>> 0;
    h[1] = (h[1]! + b) >>> 0;
    h[2] = (h[2]! + c) >>> 0;
    h[3] = (h[3]! + d) >>> 0;
    h[4] = (h[4]! + e) >>> 0;
    h[5] = (h[5]! + f) >>> 0;
    h[6] = (h[6]! + g) >>> 0;
    h[7] = (h[7]! + hh) >>> 0;
  }

  const out = new Uint8Array(32);
  const outDv = new DataView(out.buffer);
  for (let i = 0; i < 8; i++) {
    outDv.setUint32(i * 4, h[i]!, false);
  }
  return out;
}

export function sha256LowerHex(data: Uint8Array): string {
  return bytesToLowerHex(sha256(data));
}

export function hmacSha256(key: Uint8Array, message: Uint8Array): Uint8Array {
  const blockSize = 64;
  const k = key.length > blockSize ? sha256(key) : key;
  const keyBlock = new Uint8Array(blockSize);
  keyBlock.set(k, 0);

  const ipad = new Uint8Array(blockSize + message.length);
  const opad = new Uint8Array(blockSize + 32);
  for (let i = 0; i < blockSize; i++) {
    const kb = keyBlock[i]!;
    ipad[i] = kb ^ 0x36;
    opad[i] = kb ^ 0x5c;
  }
  ipad.set(message, blockSize);
  const innerDigest = sha256(ipad);
  opad.set(innerDigest, blockSize);
  return sha256(opad);
}

function rotl32(v: number, n: number): number {
  return ((v << n) | (v >>> (32 - n))) >>> 0;
}

function quarterRound(s: Uint32Array, a: number, b: number, c: number, d: number): void {
  s[a] = (s[a]! + s[b]!) >>> 0;
  s[d] = rotl32(s[d]! ^ s[a]!, 16);
  s[c] = (s[c]! + s[d]!) >>> 0;
  s[b] = rotl32(s[b]! ^ s[c]!, 12);
  s[a] = (s[a]! + s[b]!) >>> 0;
  s[d] = rotl32(s[d]! ^ s[a]!, 8);
  s[c] = (s[c]! + s[d]!) >>> 0;
  s[b] = rotl32(s[b]! ^ s[c]!, 7);
}

const STREAM_SIGMA = (() => {
  const raw = utf8Encode('expand 32-byte k');
  const dv = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
  return new Uint32Array([
    dv.getUint32(0, true),
    dv.getUint32(4, true),
    dv.getUint32(8, true),
    dv.getUint32(12, true),
  ]);
})();

export function chacha20Block(key: Uint8Array, counter: number, nonce: Uint8Array): Uint8Array {
  if (key.length !== 32) throw new Error('Key must be 32 bytes');
  if (nonce.length !== 12) throw new Error('Nonce must be 12 bytes');

  const keyDv = new DataView(key.buffer, key.byteOffset, key.byteLength);
  const nonceDv = new DataView(nonce.buffer, nonce.byteOffset, nonce.byteLength);
  const initial = new Uint32Array(16);
  initial.set(STREAM_SIGMA, 0);
  for (let i = 0; i < 8; i++) {
    initial[4 + i] = keyDv.getUint32(i * 4, true);
  }
  initial[12] = counter >>> 0;
  initial[13] = nonceDv.getUint32(0, true);
  initial[14] = nonceDv.getUint32(4, true);
  initial[15] = nonceDv.getUint32(8, true);

  const work = new Uint32Array(initial);
  for (let round = 0; round < 10; round++) {
    quarterRound(work, 0, 4, 8, 12);
    quarterRound(work, 1, 5, 9, 13);
    quarterRound(work, 2, 6, 10, 14);
    quarterRound(work, 3, 7, 11, 15);
    quarterRound(work, 0, 5, 10, 15);
    quarterRound(work, 1, 6, 11, 12);
    quarterRound(work, 2, 7, 8, 13);
    quarterRound(work, 3, 4, 9, 14);
  }

  const out = new Uint8Array(64);
  const outDv = new DataView(out.buffer);
  for (let i = 0; i < 16; i++) {
    outDv.setUint32(i * 4, (work[i]! + initial[i]!) >>> 0, true);
  }
  return out;
}

export function chacha20StreamXor(
  key: Uint8Array,
  initialCounter: number,
  nonce: Uint8Array,
  input: Uint8Array,
): Uint8Array {
  const out = new Uint8Array(input.length);
  let blockIndex = 0;
  for (let offset = 0; offset < input.length; offset += 64) {
    const stream = chacha20Block(key, (initialCounter + blockIndex) >>> 0, nonce);
    const chunkLen = Math.min(64, input.length - offset);
    for (let i = 0; i < chunkLen; i++) {
      out[offset + i] = (input[offset + i]! ^ stream[i]!) & 0xff;
    }
    blockIndex++;
  }
  return out;
}

function leBytesToBigInt(bytes: Uint8Array): bigint {
  let acc = 0n;
  for (let i = bytes.length - 1; i >= 0; i--) {
    acc = (acc << 8n) | BigInt(bytes[i]!);
  }
  return acc;
}

const POLY1305_MOD = (1n << 130n) - 5n;
const POLY1305_CLAMP = 0x0ffffffc0ffffffc0ffffffc0fffffffn;

export function poly1305Mac(oneTimeKey: Uint8Array, msg: Uint8Array): Uint8Array {
  if (oneTimeKey.length !== 32) throw new Error('Poly1305 key must be 32 bytes');
  const r = leBytesToBigInt(oneTimeKey.subarray(0, 16)) & POLY1305_CLAMP;
  const s = leBytesToBigInt(oneTimeKey.subarray(16, 32));
  let acc = 0n;

  for (let offset = 0; offset < msg.length; offset += 16) {
    const slice = msg.subarray(offset, Math.min(offset + 16, msg.length));
    const padded = new Uint8Array(slice.length + 1);
    padded.set(slice, 0);
    padded[slice.length] = 0x01;
    const n = leBytesToBigInt(padded);
    acc = ((acc + n) * r) % POLY1305_MOD;
  }

  let total = (acc + s) & ((1n << 128n) - 1n);
  const tag = new Uint8Array(16);
  for (let i = 0; i < 16; i++) {
    tag[i] = Number(total & 0xffn);
    total >>= 8n;
  }
  return tag;
}

function buildPoly1305Data(aad: Uint8Array, body: Uint8Array): Uint8Array {
  const aadPad = (16 - (aad.length % 16)) % 16;
  const bodyPad = (16 - (body.length % 16)) % 16;
  const totalLen = aad.length + aadPad + body.length + bodyPad + 16;
  const buf = new Uint8Array(totalLen);
  buf.set(aad, 0);
  const bodyStart = aad.length + aadPad;
  buf.set(body, bodyStart);
  const dv = new DataView(buf.buffer);
  const lenStart = bodyStart + body.length + bodyPad;
  dv.setUint32(lenStart, aad.length >>> 0, true);
  dv.setUint32(lenStart + 4, Math.floor(aad.length / 0x100000000) >>> 0, true);
  dv.setUint32(lenStart + 8, body.length >>> 0, true);
  dv.setUint32(lenStart + 12, Math.floor(body.length / 0x100000000) >>> 0, true);
  return buf;
}

export function constantTimeBytesEqual(a: Uint8Array, b: Uint8Array): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a[i]! ^ b[i]!;
  }
  return diff === 0;
}

export function chacha20Poly1305Seal(
  key: Uint8Array,
  nonce: Uint8Array,
  aad: Uint8Array,
  plaintext: Uint8Array,
): { ciphertext: Uint8Array; tag: Uint8Array; combined: Uint8Array } {
  if (key.length !== 32) throw new Error('Key must be 32 bytes');
  if (nonce.length !== 12) throw new Error('Nonce must be 12 bytes');
  const polyKeyBlock = chacha20Block(key, 0, nonce);
  const polyKey = polyKeyBlock.subarray(0, 32);
  const ciphertext = chacha20StreamXor(key, 1, nonce, plaintext);
  const macInput = buildPoly1305Data(aad, ciphertext);
  const tag = poly1305Mac(polyKey, macInput);
  const combined = new Uint8Array(ciphertext.length + 16);
  combined.set(ciphertext, 0);
  combined.set(tag, ciphertext.length);
  return { ciphertext, tag, combined };
}

export function chacha20Poly1305Open(
  key: Uint8Array,
  nonce: Uint8Array,
  aad: Uint8Array,
  ciphertextWithTag: Uint8Array,
  options?: { meterAsKat?: boolean },
): Uint8Array {
  if (!options?.meterAsKat) {
    actualBusinessDecryptsCount += 1;
  }
  if (key.length !== 32) throw new Error('Key must be 32 bytes');
  if (nonce.length !== 12) throw new Error('Nonce must be 12 bytes');
  if (ciphertextWithTag.length < 16) {
    throw new Error('Truncated ciphertextWithTag');
  }
  const ciphertextLen = ciphertextWithTag.length - 16;
  const ciphertext = ciphertextWithTag.subarray(0, ciphertextLen);
  const receivedTag = ciphertextWithTag.subarray(ciphertextLen, ciphertextLen + 16);
  const polyKeyBlock = chacha20Block(key, 0, nonce);
  const polyKey = polyKeyBlock.subarray(0, 32);
  const macInput = buildPoly1305Data(aad, ciphertext);
  const expectedTag = poly1305Mac(polyKey, macInput);
  if (!constantTimeBytesEqual(receivedTag, expectedTag)) {
    throw new Error('Poly1305 tag verification failed');
  }
  return chacha20StreamXor(key, 1, nonce, ciphertext);
}

export function buildCanonicalScope(
  normalizedOrigin: string,
  userId: string,
  spaceId: string,
): string {
  return JSON.stringify([normalizedOrigin, userId, spaceId]);
}

export type CanonicalLogicalKey =
  | 'inbox:active'
  | 'inbox:archived'
  | 'manifest'
  | `timeline:${string}`;

export interface DerivedScopeKeys {
  canonicalScope: string;
  fileNameKey: Uint8Array;
  encKey: Uint8Array;
  scopeHashHex: string;
}

export function deriveScopeKeys(
  masterKeyBytes: Uint8Array,
  canonicalScope: string,
): DerivedScopeKeys {
  if (masterKeyBytes.length !== 32) {
    throw new Error('masterKeyBytes must be 32 bytes');
  }
  const fileNameKey = hmacSha256(
    masterKeyBytes,
    utf8Encode(`agenthub-mobile-fn-v2|${canonicalScope}`),
  );
  const encKey = hmacSha256(
    masterKeyBytes,
    utf8Encode(`agenthub-mobile-enc-v2|${canonicalScope}`),
  );
  const scopeHashHex = sha256LowerHex(utf8Encode(`agenthub-mobile-scope-v2|${canonicalScope}`));
  return {
    canonicalScope,
    fileNameKey,
    encKey,
    scopeHashHex,
  };
}

export function deriveLogicalFileNameHex(
  fileNameKey: Uint8Array,
  canonicalLogicalKey: string,
): string {
  if (fileNameKey.length !== 32) {
    throw new Error('fileNameKey must be 32 bytes');
  }
  return bytesToLowerHex(hmacSha256(fileNameKey, utf8Encode(canonicalLogicalKey)));
}

export function buildAhc2Aad(
  canonicalScope: string,
  canonicalLogicalKey: string,
  keyIdLowerHex: string,
): Uint8Array {
  return utf8Encode(
    `agenthub-mobile-ro-v2|${canonicalScope}|${canonicalLogicalKey}|${keyIdLowerHex}`,
  );
}

export function encodeAhc2Record(params: {
  encKey: Uint8Array;
  keyIdBytes: Uint8Array;
  canonicalScope: string;
  canonicalLogicalKey: string;
  plaintext: Uint8Array;
  nonceOverride?: Uint8Array;
}): Uint8Array {
  const { encKey, keyIdBytes, canonicalScope, canonicalLogicalKey, plaintext, nonceOverride } =
    params;
  if (encKey.length !== 32) throw new Error('encKey must be 32 bytes');
  if (keyIdBytes.length !== AHC2_KEY_ID_LEN) throw new Error('keyIdBytes must be 16 bytes');
  const nonce = nonceOverride ?? csprngBytes(AHC2_NONCE_LEN);
  if (nonce.length !== AHC2_NONCE_LEN) throw new Error('nonce must be 12 bytes');
  const keyIdLowerHex = bytesToLowerHex(keyIdBytes);
  const aad = buildAhc2Aad(canonicalScope, canonicalLogicalKey, keyIdLowerHex);
  const { combined } = chacha20Poly1305Seal(encKey, nonce, aad, plaintext);
  const frame = new Uint8Array(AHC2_HEADER_LEN + combined.length);
  frame.set(AHC2_MAGIC, 0);
  frame[4] = AHC2_VERSION;
  frame.set(keyIdBytes, 5);
  frame.set(nonce, 21);
  frame.set(combined, AHC2_HEADER_LEN);
  return frame;
}

export function decodeAhc2Record(params: {
  frame: Uint8Array;
  expectedKeyIdBytes: Uint8Array;
  encKey: Uint8Array;
  canonicalScope: string;
  canonicalLogicalKey: string;
  meterAsKat?: boolean;
}): Uint8Array {
  const { frame, expectedKeyIdBytes, encKey, canonicalScope, canonicalLogicalKey, meterAsKat } =
    params;
  if (frame.length < AHC2_MIN_FRAME_LEN) {
    throw new Error(`AHC2 frame truncated (${frame.length} < ${AHC2_MIN_FRAME_LEN})`);
  }
  const magicSlice = frame.subarray(0, 4);
  if (!constantTimeBytesEqual(magicSlice, AHC2_MAGIC)) {
    throw new Error('AHC2 magic mismatch');
  }
  if (frame[4] !== AHC2_VERSION) {
    throw new Error(`AHC2 unsupported version: ${String(frame[4])}`);
  }
  const keyIdSlice = frame.subarray(5, 21);
  if (expectedKeyIdBytes.length !== AHC2_KEY_ID_LEN) {
    throw new Error('expectedKeyIdBytes must be 16 bytes');
  }
  if (!constantTimeBytesEqual(keyIdSlice, expectedKeyIdBytes)) {
    throw new Error('AHC2 keyId mismatch');
  }
  const nonce = frame.subarray(21, 33);
  const keyIdLowerHex = bytesToLowerHex(keyIdSlice);
  const aad = buildAhc2Aad(canonicalScope, canonicalLogicalKey, keyIdLowerHex);
  const ciphertextWithTag = frame.subarray(33);
  return chacha20Poly1305Open(encKey, nonce, aad, ciphertextWithTag, { meterAsKat });
}

export interface Ahc2KatResult {
  kat1Passed: boolean;
  kat2Passed: boolean;
  fileNameKeyHex: string;
  encKeyHex: string;
  fileNameHex: string;
  rotatedFileNameHexChanged: boolean;
  rotatedNewKeyRoundtripPassed: boolean;
  sameNonceAadKeyRotationRejected: boolean;
  perFieldCorruptionRejected: boolean;
  truncationRejected: boolean;
}

export function runAhc2KatSelfTests(): Ahc2KatResult {
  // RFC 8439 section 2.8.2 test vector (KAT 1)
  const kat1Key = hexToBytes('808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f');
  const kat1Nonce = hexToBytes('070000004041424344454647');
  const kat1Aad = hexToBytes('50515253c0c1c2c3c4c5c6c7');
  const kat1PlaintextText =
    "Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it.";
  const kat1Plaintext = utf8Encode(kat1PlaintextText);
  const expectedKat1CipherHex =
    'd31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d63dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b3692ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc3ff4def08e4b7a9de576d26586cec64b6116';
  const expectedKat1TagHex = '1ae10b594f09e26a7e902ecbd0600691';

  const sealed1 = chacha20Poly1305Seal(kat1Key, kat1Nonce, kat1Aad, kat1Plaintext);
  const opened1 = chacha20Poly1305Open(kat1Key, kat1Nonce, kat1Aad, sealed1.combined, {
    meterAsKat: true,
  });
  const kat1Passed =
    kat1Plaintext.length === 114 &&
    bytesToLowerHex(sealed1.ciphertext) === expectedKat1CipherHex &&
    bytesToLowerHex(sealed1.tag) === expectedKat1TagHex &&
    utf8Decode(opened1) === kat1PlaintextText;
  if (!kat1Passed) {
    throw new Error('KAT 1 verification failed');
  }

  // Application derivation & roundtrip test vector (KAT 2)
  const masterKey1 = hexToBytes(
    '000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f',
  );
  const canonicalScope = '["https://cache.example","u1","s1"]';
  const canonicalLogicalKey = 'inbox:active';
  const derived1 = deriveScopeKeys(masterKey1, canonicalScope);
  const fileNameKeyHex = bytesToLowerHex(derived1.fileNameKey);
  const encKeyHex = bytesToLowerHex(derived1.encKey);
  const fileNameHex = deriveLogicalFileNameHex(derived1.fileNameKey, canonicalLogicalKey);

  const expectedFileNameKeyHex =
    '66b3484c83151ea92f8e0bc4509294a8566836d153c9b626925a64cf8248f09b';
  const expectedEncKeyHex =
    '6cf1b2bb916ef832ee47bd7b3e0b6489bab39194793f750451bdd5e5549550c4';
  const expectedFileNameHex =
    '02cb011d918b7c3c9ed7a75cc0b3382dcc9a38461c134f03a5a21f1b07cc38fc';

  const kat2DerivationOk =
    fileNameKeyHex === expectedFileNameKeyHex &&
    encKeyHex === expectedEncKeyHex &&
    fileNameHex === expectedFileNameHex;
  if (!kat2DerivationOk) {
    throw new Error('KAT 2 derivation mismatch');
  }

  const keyId1 = hexToBytes('112233445566778899aabbccddeeff00');
  const samplePayload = utf8Encode('{"schemaVersion":2,"probe":"ahc2-kat2"}');
  const fixedNonce = hexToBytes('a1a2a3a4a5a6a7a8a9aaabac');
  const frame1 = encodeAhc2Record({
    encKey: derived1.encKey,
    keyIdBytes: keyId1,
    canonicalScope,
    canonicalLogicalKey,
    plaintext: samplePayload,
    nonceOverride: fixedNonce,
  });

  const masterKey2 = hexToBytes(
    'ffeeddccbbaa99887766554433221100f0e0d0c0b0a090807060504030201000',
  );
  const derived2 = deriveScopeKeys(masterKey2, canonicalScope);
  const rotatedFileNameHex = deriveLogicalFileNameHex(derived2.fileNameKey, canonicalLogicalKey);
  const rotatedFileNameHexChanged = rotatedFileNameHex !== fileNameHex;

  const keyId2 = hexToBytes('00ffeeddccbbaa998877665544332211');
  const frame2 = encodeAhc2Record({
    encKey: derived2.encKey,
    keyIdBytes: keyId2,
    canonicalScope,
    canonicalLogicalKey,
    plaintext: samplePayload,
  });
  const opened2 = decodeAhc2Record({
    frame: frame2,
    expectedKeyIdBytes: keyId2,
    encKey: derived2.encKey,
    canonicalScope,
    canonicalLogicalKey,
    meterAsKat: true,
  });
  const rotatedNewKeyRoundtripPassed = utf8Decode(opened2) === utf8Decode(samplePayload);

  // Primitive-level same Nonce/AAD key-rotation Poly1305 rejection
  let sameNonceAadKeyRotationRejected = false;
  const aad1 = buildAhc2Aad(canonicalScope, canonicalLogicalKey, bytesToLowerHex(keyId1));
  try {
    chacha20Poly1305Open(derived2.encKey, fixedNonce, aad1, frame1.subarray(33), {
      meterAsKat: true,
    });
  } catch {
    sameNonceAadKeyRotationRejected = true;
  }

  // Per-field corruption rejection: Magic, Version, KeyId, Nonce, AAD (scope/key), Body, Tag
  const expectReject = (fn: () => unknown): boolean => {
    try {
      fn();
      return false;
    } catch {
      return true;
    }
  };

  const flipAt = (src: Uint8Array, idx: number): Uint8Array => {
    const copy = new Uint8Array(src);
    copy[idx] = (copy[idx]! ^ 0x01) & 0xff;
    return copy;
  };

  const magicRejected = expectReject(() =>
    decodeAhc2Record({
      frame: flipAt(frame1, 0),
      expectedKeyIdBytes: keyId1,
      encKey: derived1.encKey,
      canonicalScope,
      canonicalLogicalKey,
      meterAsKat: true,
    }),
  );
  const versionRejected = expectReject(() =>
    decodeAhc2Record({
      frame: flipAt(frame1, 4),
      expectedKeyIdBytes: keyId1,
      encKey: derived1.encKey,
      canonicalScope,
      canonicalLogicalKey,
      meterAsKat: true,
    }),
  );
  const keyIdRejected = expectReject(() =>
    decodeAhc2Record({
      frame: flipAt(frame1, 6),
      expectedKeyIdBytes: keyId1,
      encKey: derived1.encKey,
      canonicalScope,
      canonicalLogicalKey,
      meterAsKat: true,
    }),
  );
  const nonceRejected = expectReject(() =>
    decodeAhc2Record({
      frame: flipAt(frame1, 22),
      expectedKeyIdBytes: keyId1,
      encKey: derived1.encKey,
      canonicalScope,
      canonicalLogicalKey,
      meterAsKat: true,
    }),
  );
  const aadRejected = expectReject(() =>
    decodeAhc2Record({
      frame: frame1,
      expectedKeyIdBytes: keyId1,
      encKey: derived1.encKey,
      canonicalScope,
      canonicalLogicalKey: 'inbox:archived',
      meterAsKat: true,
    }),
  );
  const bodyRejected = expectReject(() =>
    decodeAhc2Record({
      frame: flipAt(frame1, 34),
      expectedKeyIdBytes: keyId1,
      encKey: derived1.encKey,
      canonicalScope,
      canonicalLogicalKey,
      meterAsKat: true,
    }),
  );
  const tagRejected = expectReject(() =>
    decodeAhc2Record({
      frame: flipAt(frame1, frame1.length - 1),
      expectedKeyIdBytes: keyId1,
      encKey: derived1.encKey,
      canonicalScope,
      canonicalLogicalKey,
      meterAsKat: true,
    }),
  );
  const truncationRejected = expectReject(() =>
    decodeAhc2Record({
      frame: frame1.subarray(0, 48),
      expectedKeyIdBytes: keyId1,
      encKey: derived1.encKey,
      canonicalScope,
      canonicalLogicalKey,
      meterAsKat: true,
    }),
  );

  const perFieldCorruptionRejected =
    magicRejected &&
    versionRejected &&
    keyIdRejected &&
    nonceRejected &&
    aadRejected &&
    bodyRejected &&
    tagRejected;

  const kat2Passed =
    kat2DerivationOk &&
    rotatedFileNameHexChanged &&
    rotatedNewKeyRoundtripPassed &&
    sameNonceAadKeyRotationRejected &&
    perFieldCorruptionRejected &&
    truncationRejected;

  if (!kat2Passed) {
    throw new Error('KAT 2 verification failed');
  }

  return {
    kat1Passed,
    kat2Passed,
    fileNameKeyHex,
    encKeyHex,
    fileNameHex,
    rotatedFileNameHexChanged,
    rotatedNewKeyRoundtripPassed,
    sameNonceAadKeyRotationRejected,
    perFieldCorruptionRejected,
    truncationRejected,
  };
}
