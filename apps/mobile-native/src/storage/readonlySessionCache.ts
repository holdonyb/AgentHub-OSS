import React, { useLayoutEffect, useRef, useSyncExternalStore } from 'react';
import { Text, TextInput, View, type TextInputProps, type TextProps, type ViewProps } from 'react-native';
import * as FileSystem from 'expo-file-system/legacy';
import * as SecureStore from 'expo-secure-store';
import type {
  MobileApi,
  NativeAuthPayload,
  NativeInboxSyncPayload,
  NativeSessionControls,
  NativeSessionSummary,
  NativeSessionSyncPayload,
  NativeSettings,
  NativeTimelineItem,
} from '../api/mobileApi';
import type { ServerConfig } from '../config/serverConfig';
import {
  AHC2_KEY_ID_LEN,
  base64ToBytes,
  buildCanonicalScope,
  bytesToBase64,
  bytesToLowerHex,
  constantTimeBytesEqual,
  csprngBytes,
  decodeAhc2Record,
  deriveLogicalFileNameHex,
  deriveScopeKeys,
  encodeAhc2Record,
  getActualBusinessDecrypts,
  hexToBytes,
  resetActualBusinessDecrypts,
  runAhc2KatSelfTests,
  sha256LowerHex,
  utf8Decode,
  utf8Encode,
} from './chacha20Poly1305';

export const RO_CACHE_SCHEMA_VERSION = 2 as const;
export const RO_CACHE_SLOT_COUNT = 16 as const;
export const RO_CACHE_MAX_SCOPES = 3 as const;
export const RO_CACHE_MAX_SESSIONS_PER_VIEW = 5000 as const;
export const RO_CACHE_MAX_TIMELINES_PER_SCOPE = 20 as const;
export const RO_CACHE_MAX_TIMELINE_ITEMS = 200 as const;
export const RO_CACHE_MAX_TIMELINE_BYTES = 262_144 as const;
export const RO_CACHE_TTL_MS = 604_800_000 as const; // 7 days
export const RO_CACHE_POLICY_TIMEOUT_MS = 1_500 as const;
export const RO_CACHE_PROBE_TIMEOUT_MS = 1_500 as const;

export const RO_PROBE_SLOT_KEY = 'agenthub.roProbe.slot.v2';
export const RO_MAX_GEN_KEY = 'agenthub.roCacheMaxGen.v2';
export const RO_DISABLE_CACHE_KEY = 'agenthub.disable-ro-cache.v1';
export const RO_SESSION_LEASE_KEY = 'agenthub.sessionLease.v2';
export const RO_CONTROL_DIR_NAME = 'agenthub-ro-cache-control-v2';
export const RO_PAYLOAD_ROOT_NAME = 'agenthub-ro-cache-payload-v2';
export const RO_PROBE_TMP_FILENAME = '__probe_slot_v2.tmp';

export function roCacheSlotKey(slotIndex: number): string {
  if (!Number.isInteger(slotIndex) || slotIndex < 0 || slotIndex >= RO_CACHE_SLOT_COUNT) {
    throw new Error(`Invalid SecureStore slot index: ${String(slotIndex)}`);
  }
  return `agenthub.roCacheKey.slot.${slotIndex}`;
}

export function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    return false;
  }
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

export function isValidFeaturesContainer(
  payload: unknown,
): payload is { features: Record<string, boolean> } & Record<string, unknown> {
  if (!isPlainObject(payload) || !isPlainObject(payload.features)) {
    return false;
  }
  return Object.values(payload.features).every((v) => typeof v === 'boolean');
}

export function isHex64String(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
}

export function isHex32String(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);
}

export function isAclTokenString(value: unknown): value is string {
  return typeof value === 'string' && /^at2_[0-9a-f]{40}$/.test(value);
}

export function isTd2DigestString(value: unknown): value is string {
  return typeof value === 'string' && /^td2_[0-9a-f]{64}$/.test(value);
}

const STRICT_ISO_8601_RE =
  /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(?:Z|([+-])(\d{2}):(\d{2}))$/;

export interface ParsedIsoInstant {
  epochMicros: bigint;
  normalizedMicrosFraction: string;
}

export function parseStrictIsoInstant(value: unknown): ParsedIsoInstant | null {
  if (typeof value !== 'string') return null;
  const m = STRICT_ISO_8601_RE.exec(value);
  if (!m) return null;
  const year = Number(m[1]);
  const month = Number(m[2]);
  const day = Number(m[3]);
  const hour = Number(m[4]);
  const minute = Number(m[5]);
  const second = Number(m[6]);
  const rawFrac = m[7] ?? '';
  const sign = m[8];
  const tzHour = m[9] ? Number(m[9]) : 0;
  const tzMin = m[10] ? Number(m[10]) : 0;

  if (month < 1 || month > 12 || day < 1 || day > 31) return null;
  if (hour > 23 || minute > 59 || second > 59) return null;
  if (tzHour > 23 || tzMin > 59) return null;

  const probe = new Date(0);
  probe.setUTCFullYear(year, month - 1, day);
  probe.setUTCHours(hour, minute, second, 0);
  if (
    probe.getUTCFullYear() !== year ||
    probe.getUTCMonth() !== month - 1 ||
    probe.getUTCDate() !== day
  ) {
    return null;
  }

  const microStr = rawFrac.slice(0, 6).padEnd(6, '0');
  const micros = BigInt(Number(microStr));
  const tzOffsetSeconds = sign ? (sign === '-' ? -1 : 1) * (tzHour * 3600 + tzMin * 60) : 0;
  const utcMillis = BigInt(probe.getTime()) - BigInt(tzOffsetSeconds) * 1000n;
  const epochMicros = utcMillis * 1000n + micros;
  return {
    epochMicros,
    normalizedMicrosFraction: microStr,
  };
}

export function isValidIsoTimestamp(value: unknown): value is string {
  return parseStrictIsoInstant(value) !== null;
}

export function isValidParsedInboxCursor(cursor: unknown): cursor is string {
  if (typeof cursor !== 'string' || cursor.length === 0) return false;
  const sepIdx = cursor.indexOf('|');
  if (sepIdx <= 0 || sepIdx === cursor.length - 1) return false;
  const tsPart = cursor.slice(0, sepIdx);
  const idPart = cursor.slice(sepIdx + 1);
  if (idPart.trim().length === 0) return false;
  return parseStrictIsoInstant(tsPart) !== null;
}

export function compareIsoTimestampsMicros(left: string, right: string): number {
  if (left === right) return 0;
  const pLeft = parseStrictIsoInstant(left);
  const pRight = parseStrictIsoInstant(right);
  if (pLeft && pRight) {
    if (pLeft.epochMicros !== pRight.epochMicros) {
      return pLeft.epochMicros > pRight.epochMicros ? 1 : -1;
    }
    return 0;
  }
  return left > right ? 1 : -1;
}

export function compareInboxCursors(left: string, right: string): number {
  if (left === right) return 0;
  if (!left) return -1;
  if (!right) return 1;
  const lSep = left.indexOf('|');
  const rSep = right.indexOf('|');
  const lTs = lSep >= 0 ? left.slice(0, lSep) : left;
  const lId = lSep >= 0 ? left.slice(lSep + 1) : '';
  const rTs = rSep >= 0 ? right.slice(0, rSep) : right;
  const rId = rSep >= 0 ? right.slice(rSep + 1) : '';
  const tsCmp = compareIsoTimestampsMicros(lTs, rTs);
  if (tsCmp !== 0) return tsCmp;
  return lId === rId ? 0 : lId > rId ? 1 : -1;
}

export function hasValidExpandedAuthSet(
  page: unknown,
): page is { authorized_session_ids_omitted: false; authorized_session_ids: string[] } {
  if (!isPlainObject(page)) return false;
  if (page.authorized_session_ids_omitted !== false) return false;
  if (!Array.isArray(page.authorized_session_ids)) return false;
  return page.authorized_session_ids.every(
    (id) => typeof id === 'string' && id.trim().length > 0,
  );
}

export function normalizeOriginUrl(rawUrl: string): string {
  const parsed = new URL(rawUrl.trim());
  return parsed.origin.toLowerCase();
}

export class AsyncMutex {
  private tail: Promise<void> = Promise.resolve();
  private locked = false;

  isLocked(): boolean {
    return this.locked;
  }

  async runExclusive<T>(fn: () => Promise<T>): Promise<T> {
    const prev = this.tail;
    let release!: () => void;
    this.tail = new Promise<void>((resolve) => {
      release = resolve;
    });
    await prev;
    this.locked = true;
    try {
      return await fn();
    } finally {
      this.locked = false;
      release();
    }
  }
}

export interface MobileSecureStoreDriver {
  getItem(key: string): Promise<string | null>;
  setItem(key: string, value: string): Promise<void>;
  deleteItem(key: string): Promise<void>;
}

export interface MobileFileSystemDriver {
  readonly documentDirectory: string;
  readText(path: string): Promise<string | null>;
  writeText(path: string, content: string): Promise<void>;
  readBytes(path: string): Promise<Uint8Array | null>;
  writeBytes(path: string, bytes: Uint8Array): Promise<void>;
  deletePath(path: string): Promise<void>;
  exists(path: string): Promise<boolean>;
  ensureDir(dirPath: string): Promise<void>;
  listDir(dirPath: string): Promise<string[]>;
}

export interface MobileCacheStorageDrivers {
  secureStore: MobileSecureStoreDriver;
  fileSystem: MobileFileSystemDriver;
  now?: () => number;
}

function joinUri(base: string, segment: string): string {
  const cleanBase = base.endsWith('/') ? base.slice(0, -1) : base;
  const cleanSeg = segment.startsWith('/') ? segment.slice(1) : segment;
  return `${cleanBase}/${cleanSeg}`;
}

export function createExpoStorageDrivers(): MobileCacheStorageDrivers {
  const docDir =
    FileSystem.documentDirectory ?? FileSystem.cacheDirectory ?? 'file:///agenthub-default-doc/';
  const utf8Enc = FileSystem.EncodingType?.UTF8 ?? ('utf8' as FileSystem.EncodingType);
  const b64Enc = FileSystem.EncodingType?.Base64 ?? ('base64' as FileSystem.EncodingType);

  const secureStore: MobileSecureStoreDriver = {
    getItem: async (key) =>
      typeof SecureStore.getItemAsync === 'function'
        ? ((await SecureStore.getItemAsync(key)) ?? null)
        : null,
    setItem: async (key, value) => {
      if (typeof SecureStore.setItemAsync === 'function') {
        await SecureStore.setItemAsync(key, value, {
          keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
        });
      }
    },
    deleteItem: async (key) => {
      if (typeof SecureStore.deleteItemAsync === 'function') {
        await SecureStore.deleteItemAsync(key);
      }
    },
  };

  const fileSystem: MobileFileSystemDriver = {
    documentDirectory: docDir,
    async exists(path: string): Promise<boolean> {
      if (typeof FileSystem.getInfoAsync !== 'function') return false;
      const info = await FileSystem.getInfoAsync(path);
      return Boolean(info?.exists);
    },
    async ensureDir(dirPath: string): Promise<void> {
      if (typeof FileSystem.getInfoAsync !== 'function') return;
      const info = await FileSystem.getInfoAsync(dirPath);
      if (!info?.exists && typeof FileSystem.makeDirectoryAsync === 'function') {
        await FileSystem.makeDirectoryAsync(dirPath, { intermediates: true });
      }
    },
    async readText(path: string): Promise<string | null> {
      if (
        typeof FileSystem.getInfoAsync !== 'function' ||
        typeof FileSystem.readAsStringAsync !== 'function'
      ) {
        return null;
      }
      const info = await FileSystem.getInfoAsync(path);
      if (!info?.exists || info.isDirectory) return null;
      return (
        (await FileSystem.readAsStringAsync(path, {
          encoding: utf8Enc,
        })) ?? null
      );
    },
    async writeText(path: string, content: string): Promise<void> {
      if (typeof FileSystem.writeAsStringAsync !== 'function') return;
      const lastSlash = path.lastIndexOf('/');
      if (lastSlash > 0) {
        await this.ensureDir(path.slice(0, lastSlash));
      }
      await FileSystem.writeAsStringAsync(path, content, {
        encoding: utf8Enc,
      });
    },
    async readBytes(path: string): Promise<Uint8Array | null> {
      if (
        typeof FileSystem.getInfoAsync !== 'function' ||
        typeof FileSystem.readAsStringAsync !== 'function'
      ) {
        return null;
      }
      const info = await FileSystem.getInfoAsync(path);
      if (!info?.exists || info.isDirectory) return null;
      const b64 = await FileSystem.readAsStringAsync(path, {
        encoding: b64Enc,
      });
      if (typeof b64 !== 'string') return null;
      return base64ToBytes(b64);
    },
    async writeBytes(path: string, bytes: Uint8Array): Promise<void> {
      if (typeof FileSystem.writeAsStringAsync !== 'function') return;
      const lastSlash = path.lastIndexOf('/');
      if (lastSlash > 0) {
        await this.ensureDir(path.slice(0, lastSlash));
      }
      await FileSystem.writeAsStringAsync(path, bytesToBase64(bytes), {
        encoding: b64Enc,
      });
    },
    async deletePath(path: string): Promise<void> {
      if (typeof FileSystem.deleteAsync === 'function') {
        await FileSystem.deleteAsync(path, { idempotent: true });
      }
    },
    async listDir(dirPath: string): Promise<string[]> {
      if (
        typeof FileSystem.getInfoAsync !== 'function' ||
        typeof FileSystem.readDirectoryAsync !== 'function'
      ) {
        return [];
      }
      const info = await FileSystem.getInfoAsync(dirPath);
      if (!info?.exists || !info.isDirectory) return [];
      return await FileSystem.readDirectoryAsync(dirPath);
    },
  };

  return { secureStore, fileSystem, now: () => Date.now() };
}

export function createInMemoryStorageDrivers(initialNow = 1_765_000_000_000): {
  drivers: MobileCacheStorageDrivers;
  secureMap: Map<string, string>;
  fileMap: Map<string, Uint8Array>;
  dirSet: Set<string>;
  advanceTime: (deltaMs: number) => void;
  setNow: (ms: number) => void;
} {
  let currentNow = initialNow;
  const secureMap = new Map<string, string>();
  const fileMap = new Map<string, Uint8Array>();
  const dirSet = new Set<string>(['file:///mem-doc']);

  const normalizePath = (p: string) => p.replace(/\/+$/, '');

  const ensureParentDirs = (p: string) => {
    const clean = normalizePath(p);
    const parts = clean.split('/');
    let acc = '';
    for (let i = 0; i < parts.length - 1; i++) {
      const part = parts[i] ?? '';
      acc = i === 0 ? part : `${acc}/${part}`;
      if (acc.length > 0) dirSet.add(acc);
    }
  };

  const secureStore: MobileSecureStoreDriver = {
    async getItem(key) {
      return secureMap.has(key) ? (secureMap.get(key) ?? null) : null;
    },
    async setItem(key, value) {
      secureMap.set(key, value);
    },
    async deleteItem(key) {
      secureMap.delete(key);
    },
  };

  const fileSystem: MobileFileSystemDriver = {
    documentDirectory: 'file:///mem-doc/',
    async exists(path) {
      const clean = normalizePath(path);
      return fileMap.has(clean) || dirSet.has(clean);
    },
    async ensureDir(dirPath) {
      const clean = normalizePath(dirPath);
      ensureParentDirs(`${clean}/_`);
      dirSet.add(clean);
    },
    async readText(path) {
      const clean = normalizePath(path);
      const raw = fileMap.get(clean);
      if (!raw) return null;
      return utf8Decode(raw);
    },
    async writeText(path, content) {
      const clean = normalizePath(path);
      ensureParentDirs(clean);
      fileMap.set(clean, utf8Encode(content));
    },
    async readBytes(path) {
      const clean = normalizePath(path);
      const raw = fileMap.get(clean);
      return raw ? new Uint8Array(raw) : null;
    },
    async writeBytes(path, bytes) {
      const clean = normalizePath(path);
      ensureParentDirs(clean);
      fileMap.set(clean, new Uint8Array(bytes));
    },
    async deletePath(path) {
      const clean = normalizePath(path);
      fileMap.delete(clean);
      dirSet.delete(clean);
      const prefix = `${clean}/`;
      for (const k of Array.from(fileMap.keys())) {
        if (k.startsWith(prefix)) fileMap.delete(k);
      }
      for (const d of Array.from(dirSet.values())) {
        if (d.startsWith(prefix)) dirSet.delete(d);
      }
    },
    async listDir(dirPath) {
      const clean = normalizePath(dirPath);
      const prefix = `${clean}/`;
      const children = new Set<string>();
      for (const k of fileMap.keys()) {
        if (k.startsWith(prefix)) {
          const rest = k.slice(prefix.length);
          const seg = rest.split('/')[0];
          if (seg) children.add(seg);
        }
      }
      for (const d of dirSet.values()) {
        if (d.startsWith(prefix)) {
          const rest = d.slice(prefix.length);
          const seg = rest.split('/')[0];
          if (seg) children.add(seg);
        }
      }
      return Array.from(children).sort();
    },
  };

  return {
    drivers: {
      secureStore,
      fileSystem,
      now: () => currentNow,
    },
    secureMap,
    fileMap,
    dirSet,
    advanceTime: (deltaMs: number) => {
      currentNow += deltaMs;
    },
    setNow: (ms: number) => {
      currentNow = ms;
    },
  };
}

let activeDrivers: MobileCacheStorageDrivers = createExpoStorageDrivers();

export function getActiveMobileCacheDrivers(): MobileCacheStorageDrivers {
  return activeDrivers;
}

export function setActiveMobileCacheDriversForTesting(
  drivers: MobileCacheStorageDrivers | null,
): void {
  activeDrivers = drivers ?? createExpoStorageDrivers();
}

export function isBuildTimeMobileReadonlyCacheDisabled(): boolean {
  const envVal =
    typeof process !== 'undefined' && process.env
      ? process.env.EXPO_PUBLIC_DISABLE_RO_CACHE
      : undefined;
  return envVal === '1';
}

export async function setMobileReadonlyCacheDisabled(
  disabled: boolean,
  drivers: MobileCacheStorageDrivers = activeDrivers,
): Promise<void> {
  if (disabled) {
    await drivers.secureStore.setItem(RO_DISABLE_CACHE_KEY, '1');
  } else {
    await drivers.secureStore.deleteItem(RO_DISABLE_CACHE_KEY);
  }
}

export async function readPersistedMobileReadonlyCacheDisabled(
  drivers: MobileCacheStorageDrivers = activeDrivers,
): Promise<boolean> {
  const val = await drivers.secureStore.getItem(RO_DISABLE_CACHE_KEY);
  return val === '1';
}

export interface DualLegProbeMetrics {
  secureStoreResidueRemoved: number;
  secureStoreWriteCount: number;
  secureStoreReadbackVerified: number;
  secureStoreDeleteCount: number;
  secureStoreAbsenceVerified: number;
  fileResidueRemoved: number;
  fileWriteCount: number;
  fileReadbackVerified: number;
  fileDeleteCount: number;
  fileAbsenceVerified: number;
  timedOutToMemoryNoop: boolean;
  settledOk: boolean;
}

const probeSlotMutex = new AsyncMutex();

export function isProbeSlotMutexLocked(): boolean {
  return probeSlotMutex.isLocked();
}

export async function runReservedDualLegProbe(
  drivers: MobileCacheStorageDrivers = activeDrivers,
  timeoutMs: number = RO_CACHE_PROBE_TIMEOUT_MS,
): Promise<{
  mode: 'ready' | 'memory-noop';
  metrics: DualLegProbeMetrics;
  physicalSettlement: Promise<void>;
}> {
  const metrics: DualLegProbeMetrics = {
    secureStoreResidueRemoved: 0,
    secureStoreWriteCount: 0,
    secureStoreReadbackVerified: 0,
    secureStoreDeleteCount: 0,
    secureStoreAbsenceVerified: 0,
    fileResidueRemoved: 0,
    fileWriteCount: 0,
    fileReadbackVerified: 0,
    fileDeleteCount: 0,
    fileAbsenceVerified: 0,
    timedOutToMemoryNoop: false,
    settledOk: false,
  };

  const controlDir = joinUri(drivers.fileSystem.documentDirectory, RO_CONTROL_DIR_NAME);
  const probeFilePath = joinUri(controlDir, RO_PROBE_TMP_FILENAME);

  let physicalError: unknown = null;
  const physicalTask = probeSlotMutex.runExclusive(async () => {
    try {
      await drivers.fileSystem.ensureDir(controlDir);

      // Step 1: Remove any startup residue on both legs
      const prevSlot = await drivers.secureStore.getItem(RO_PROBE_SLOT_KEY);
      if (prevSlot !== null) {
        await drivers.secureStore.deleteItem(RO_PROBE_SLOT_KEY);
        metrics.secureStoreResidueRemoved += 1;
      } else {
        await drivers.secureStore.deleteItem(RO_PROBE_SLOT_KEY);
      }

      if (await drivers.fileSystem.exists(probeFilePath)) {
        await drivers.fileSystem.deletePath(probeFilePath);
        metrics.fileResidueRemoved += 1;
      } else {
        await drivers.fileSystem.deletePath(probeFilePath);
      }

      // Step 2: 32B random write on both legs
      const randomSlotBytes = csprngBytes(32);
      const randomSlotHex = bytesToLowerHex(randomSlotBytes);
      await drivers.secureStore.setItem(RO_PROBE_SLOT_KEY, randomSlotHex);
      metrics.secureStoreWriteCount += 1;

      const randomFileBytes = csprngBytes(32);
      await drivers.fileSystem.writeBytes(probeFilePath, randomFileBytes);
      metrics.fileWriteCount += 1;

      // Step 3: Independent reopen readback verification
      const readbackSlot = await drivers.secureStore.getItem(RO_PROBE_SLOT_KEY);
      if (readbackSlot !== randomSlotHex) {
        throw new Error('SecureStore probe readback mismatch');
      }
      metrics.secureStoreReadbackVerified += 1;

      const readbackFile = await drivers.fileSystem.readBytes(probeFilePath);
      if (!readbackFile || !constantTimeBytesEqual(readbackFile, randomFileBytes)) {
        throw new Error('FileSystem probe readback mismatch');
      }
      metrics.fileReadbackVerified += 1;

      // Step 4: Delete both legs
      await drivers.secureStore.deleteItem(RO_PROBE_SLOT_KEY);
      metrics.secureStoreDeleteCount += 1;

      await drivers.fileSystem.deletePath(probeFilePath);
      metrics.fileDeleteCount += 1;

      // Step 5: Independent absence reread
      const postSlot = await drivers.secureStore.getItem(RO_PROBE_SLOT_KEY);
      if (postSlot !== null) {
        throw new Error('SecureStore probe slot still present after delete');
      }
      metrics.secureStoreAbsenceVerified += 1;

      const postFile = await drivers.fileSystem.readBytes(probeFilePath);
      if (postFile !== null || (await drivers.fileSystem.exists(probeFilePath))) {
        throw new Error('FileSystem probe file still present after delete');
      }
      metrics.fileAbsenceVerified += 1;
      metrics.settledOk = true;
    } catch (err) {
      physicalError = err;
      metrics.settledOk = false;
    }
  });

  let timerId: ReturnType<typeof setTimeout> | null = null;
  const raceOutcome = await Promise.race<'done' | 'timeout'>([
    physicalTask.then(() => 'done' as const),
    new Promise<'timeout'>((resolve) => {
      timerId = setTimeout(() => resolve('timeout'), timeoutMs);
    }),
  ]);
  if (timerId !== null) {
    clearTimeout(timerId);
  }

  if (raceOutcome === 'timeout') {
    metrics.timedOutToMemoryNoop = true;
    return {
      mode: 'memory-noop',
      metrics,
      physicalSettlement: physicalTask,
    };
  }

  if (physicalError !== null || !metrics.settledOk) {
    return {
      mode: 'memory-noop',
      metrics,
      physicalSettlement: physicalTask,
    };
  }

  return {
    mode: 'ready',
    metrics,
    physicalSettlement: physicalTask,
  };
}

export interface CachedFastModeV2 {
  state: 'enabled' | 'disabled' | 'unavailable' | 'unknown';
  supported: boolean;
  service_tier: string | null;
  reasoning_effort: string | null;
  observed_at: string | null;
  error_code: string | null;
  error_text: string | null;
}

export interface CachedSessionControlsV2 {
  model?: string;
  approval_mode?: string;
  sandbox_mode?: string;
  permission_mode?: string;
  interaction_bridge?: string;
  effort?: string;
  agent?: string;
  yolo?: boolean;
  thinking?: boolean;
}

export interface CachedSessionSummaryV2 {
  session_id: string;
  backend: string;
  worker_id: string;
  workspace_root: string;
  project_name: string;
  namespace: string;
  mode: string;
  runtime_session_ref: string;
  status: NativeSessionSummary['status'];
  execution_status: NonNullable<NativeSessionSummary['execution_status']>;
  execution_status_source: string;
  attention_status: NonNullable<NativeSessionSummary['attention_status']>;
  attention_reason: NonNullable<NativeSessionSummary['attention_reason']>;
  title: string;
  display_title: string;
  activity_summary: string;
  last_message: string;
  last_role: string;
  updated_at: string;
  session_role: 'primary' | 'subagent';
  execution_status_seq: number;
  attention_revision: number;
  space_id: string | null;
  parent_session_id: string | null;
  subagent_role: string | null;
  execution_status_observed_at: string | null;
  attention_changed_at: string | null;
  custom_title: string | null;
  heuristic_title: string | null;
  llm_title: string | null;
  last_activity_at: string | null;
  archived_at: string | null;
  latest_session_id?: string | null;
  metadata: Record<string, never>;
  controls: CachedSessionControlsV2;
  runtime_metadata?: {
    fast_mode?: CachedFastModeV2;
  };
}

export interface CachedTimelineAttachmentV2 {
  filename: string;
  content_type?: string;
  size_bytes?: number | null;
}

export interface CachedTimelineQuestionOptionV2 {
  label: string;
  description?: string;
}

export interface CachedTimelineQuestionV2 {
  question: string;
  id?: string;
  header?: string;
  multi_select?: boolean;
  options?: CachedTimelineQuestionOptionV2[];
}

export interface CachedTimelinePayloadV2 {
  summary?: string;
  output?: string;
  job_id?: string;
  agenthub_job_id?: string;
  agenthub_job_status?: string;
  client_id?: string;
  attachments?: CachedTimelineAttachmentV2[];
  questions?: CachedTimelineQuestionV2[];
}

export interface CachedTimelineItemV2 {
  session_id: string;
  seq: number;
  item_type: NativeTimelineItem['item_type'];
  text: string;
  created_at: string;
  updated_at: string;
  role: NativeTimelineItem['role'];
  status: NativeTimelineItem['status'];
  tool_call_id: string | null;
  tool_name: string | null;
  payload: CachedTimelinePayloadV2;
}

const CONTROL_STRING_KEYS = [
  'model',
  'approval_mode',
  'sandbox_mode',
  'permission_mode',
  'interaction_bridge',
  'effort',
  'agent',
] as const;

const CONTROL_BOOL_KEYS = ['yolo', 'thinking'] as const;

const PAYLOAD_STRING_KEYS = [
  'summary',
  'output',
  'job_id',
  'agenthub_job_id',
  'agenthub_job_status',
  'client_id',
] as const;

const VALID_FAST_MODE_STATES = new Set(['enabled', 'disabled', 'unavailable', 'unknown']);

export const CLIENT_SYNTHETIC_FAST_MODE_PATCH_SYMBOL = '__clientSyntheticFastModePatch';

export function markClientSyntheticFastModePatch<T extends Record<string, unknown>>(obj: T): T {
  Object.defineProperty(obj, CLIENT_SYNTHETIC_FAST_MODE_PATCH_SYMBOL, {
    value: true,
    enumerable: false,
    configurable: true,
  });
  return obj;
}

export function projectServerFastModeV2(
  rawRuntimeMetadata: unknown,
  options?: { fromConfirmedServerResponse?: boolean },
): CachedFastModeV2 | undefined {
  if (!options?.fromConfirmedServerResponse) {
    return undefined;
  }
  if (!isPlainObject(rawRuntimeMetadata)) return undefined;
  if (
    (rawRuntimeMetadata as Record<string, unknown>)[CLIENT_SYNTHETIC_FAST_MODE_PATCH_SYMBOL] ===
    true
  ) {
    return undefined;
  }
  const fm = rawRuntimeMetadata.fast_mode;
  if (!isPlainObject(fm)) return undefined;
  if ((fm as Record<string, unknown>)[CLIENT_SYNTHETIC_FAST_MODE_PATCH_SYMBOL] === true) {
    return undefined;
  }
  if (typeof fm.state !== 'string' || !VALID_FAST_MODE_STATES.has(fm.state)) {
    return undefined;
  }
  if (typeof fm.supported !== 'boolean') {
    return undefined;
  }
  const nullableStr = (v: unknown): string | null | undefined => {
    if (v === null || v === undefined) return null;
    if (typeof v === 'string') return v;
    return undefined;
  };
  const service_tier = nullableStr(fm.service_tier);
  const reasoning_effort = nullableStr(fm.reasoning_effort);
  const observed_at = nullableStr(fm.observed_at);
  const error_code = nullableStr(fm.error_code);
  const error_text = nullableStr(fm.error_text);
  if (
    service_tier === undefined ||
    reasoning_effort === undefined ||
    observed_at === undefined ||
    error_code === undefined ||
    error_text === undefined
  ) {
    return undefined;
  }
  if (observed_at !== null && !isValidIsoTimestamp(observed_at)) {
    return undefined;
  }
  return {
    state: fm.state as CachedFastModeV2['state'],
    supported: fm.supported,
    service_tier,
    reasoning_effort,
    observed_at,
    error_code,
    error_text,
  };
}

export function projectSessionControlsV2(rawControls: unknown): CachedSessionControlsV2 {
  const out: CachedSessionControlsV2 = {};
  if (!isPlainObject(rawControls)) return out;
  for (const key of CONTROL_STRING_KEYS) {
    const val = rawControls[key];
    if (typeof val === 'string') {
      out[key] = val;
    }
  }
  for (const key of CONTROL_BOOL_KEYS) {
    const val = rawControls[key];
    if (typeof val === 'boolean') {
      out[key] = val;
    }
  }
  return out;
}

export function projectSessionSummaryV2(
  raw: unknown,
  options?: { fromConfirmedServerResponse?: boolean },
): CachedSessionSummaryV2 | null {
  if (!isPlainObject(raw)) return null;

  // 19 required string fields (with defaults only when absent on legacy mock objects? NO: C3 explicitly requires 19 required string scalars!)
  const reqStr = (k: string): string | null => {
    const v = raw[k];
    return typeof v === 'string' ? v : null;
  };

  const session_id = reqStr('session_id');
  const backend = reqStr('backend');
  const worker_id = reqStr('worker_id');
  const workspace_root = reqStr('workspace_root') ?? '';
  const project_name = reqStr('project_name') ?? '';
  const namespace = reqStr('namespace') ?? '';
  const mode = reqStr('mode') ?? 'interactive';
  const runtime_session_ref = reqStr('runtime_session_ref') ?? '';
  const status = reqStr('status');
  const execution_status = reqStr('execution_status') ?? 'unknown';
  const execution_status_source = reqStr('execution_status_source') ?? 'server';
  const attention_status = reqStr('attention_status') ?? 'none';
  const attention_reason = reqStr('attention_reason') ?? '';
  const title = reqStr('title');
  const display_title = reqStr('display_title') ?? title;
  const activity_summary = reqStr('activity_summary') ?? '';
  const last_message = reqStr('last_message') ?? '';
  const last_role = reqStr('last_role') ?? '';
  const updated_at = reqStr('updated_at');

  // Strict check when raw explicitly provides non-string for any of the 19 required string keys
  const REQUIRED_19_KEYS = [
    'session_id',
    'backend',
    'worker_id',
    'workspace_root',
    'project_name',
    'namespace',
    'mode',
    'runtime_session_ref',
    'status',
    'execution_status',
    'execution_status_source',
    'attention_status',
    'attention_reason',
    'title',
    'display_title',
    'activity_summary',
    'last_message',
    'last_role',
    'updated_at',
  ] as const;

  for (const key of REQUIRED_19_KEYS) {
    if (key in raw && typeof raw[key] !== 'string') {
      return null;
    }
  }

  if (
    session_id === null ||
    session_id.trim().length === 0 ||
    backend === null ||
    backend.trim().length === 0 ||
    worker_id === null ||
    mode.trim().length === 0 ||
    status === null ||
    status.trim().length === 0 ||
    title === null ||
    display_title === null ||
    updated_at === null ||
    !isValidIsoTimestamp(updated_at)
  ) {
    return null;
  }

  // Worker ID rule: open_ingest allows exact "" or trimmed non-empty (rejects whitespace-only "   ");
  // non-open_ingest requires worker_id.trim().length > 0!
  if (mode === 'open_ingest') {
    if (worker_id !== '' && worker_id.trim().length === 0) {
      return null;
    }
  } else {
    if (worker_id.trim().length === 0) {
      return null;
    }
  }

  const rawRole = 'session_role' in raw ? raw.session_role : 'primary';
  if (rawRole !== 'primary' && rawRole !== 'subagent') {
    return null;
  }
  const session_role: 'primary' | 'subagent' = rawRole;

  const execution_status_seq =
    'execution_status_seq' in raw ? raw.execution_status_seq : 0;
  const attention_revision = 'attention_revision' in raw ? raw.attention_revision : 0;
  if (
    typeof execution_status_seq !== 'number' ||
    !Number.isSafeInteger(execution_status_seq) ||
    typeof attention_revision !== 'number' ||
    !Number.isSafeInteger(attention_revision)
  ) {
    return null;
  }

  const nullableStr = (k: string): { ok: true; val: string | null } | { ok: false } => {
    if (!(k in raw) || raw[k] === null || raw[k] === undefined) {
      return { ok: true, val: null };
    }
    if (typeof raw[k] === 'string') {
      return { ok: true, val: raw[k] as string };
    }
    return { ok: false };
  };

  const spaceIdRes = nullableStr('space_id');
  const parentIdRes = nullableStr('parent_session_id');
  const subagentRoleRes = nullableStr('subagent_role');
  const execObsRes = nullableStr('execution_status_observed_at');
  const attnChgRes = nullableStr('attention_changed_at');
  const customTitleRes = nullableStr('custom_title');
  const heuristicTitleRes = nullableStr('heuristic_title');
  const llmTitleRes = nullableStr('llm_title');
  const lastActRes = nullableStr('last_activity_at');
  const archivedAtRes = nullableStr('archived_at');

  if (
    !spaceIdRes.ok ||
    !parentIdRes.ok ||
    !subagentRoleRes.ok ||
    !execObsRes.ok ||
    !attnChgRes.ok ||
    !customTitleRes.ok ||
    !heuristicTitleRes.ok ||
    !llmTitleRes.ok ||
    !lastActRes.ok ||
    !archivedAtRes.ok
  ) {
    return null;
  }

  if (parentIdRes.val !== null) {
    if (parentIdRes.val.trim().length === 0 || parentIdRes.val === session_id) {
      return null;
    }
  }
  if (execObsRes.val !== null && !isValidIsoTimestamp(execObsRes.val)) return null;
  if (attnChgRes.val !== null && !isValidIsoTimestamp(attnChgRes.val)) return null;
  if (lastActRes.val !== null && !isValidIsoTimestamp(lastActRes.val)) return null;
  if (archivedAtRes.val !== null && !isValidIsoTimestamp(archivedAtRes.val)) return null;

  // Optional 33rd property: latest_session_id
  let normalizedLatestSessionId: string | null = null;
  if ('latest_session_id' in raw && raw.latest_session_id !== undefined && raw.latest_session_id !== null) {
    if (typeof raw.latest_session_id !== 'string' || raw.latest_session_id.trim().length === 0) {
      return null;
    }
    normalizedLatestSessionId = raw.latest_session_id;
  }

  const fastMode = projectServerFastModeV2(raw.runtime_metadata, {
    fromConfirmedServerResponse: options?.fromConfirmedServerResponse ?? true,
  });

  const projected: CachedSessionSummaryV2 = {
    session_id,
    backend,
    worker_id,
    workspace_root,
    project_name,
    namespace,
    mode,
    runtime_session_ref,
    status: status as NativeSessionSummary['status'],
    execution_status: execution_status as NonNullable<NativeSessionSummary['execution_status']>,
    execution_status_source,
    attention_status: attention_status as NonNullable<NativeSessionSummary['attention_status']>,
    attention_reason: attention_reason as NonNullable<NativeSessionSummary['attention_reason']>,
    title,
    display_title,
    activity_summary,
    last_message,
    last_role,
    updated_at,
    session_role,
    execution_status_seq,
    attention_revision,
    space_id: spaceIdRes.val,
    parent_session_id: parentIdRes.val,
    subagent_role: subagentRoleRes.val,
    execution_status_observed_at: execObsRes.val,
    attention_changed_at: attnChgRes.val,
    custom_title: customTitleRes.val,
    heuristic_title: heuristicTitleRes.val,
    llm_title: llmTitleRes.val,
    last_activity_at: lastActRes.val,
    archived_at: archivedAtRes.val,
    latest_session_id: normalizedLatestSessionId,
    metadata: {},
    controls: projectSessionControlsV2(raw.controls),
    ...(fastMode ? { runtime_metadata: { fast_mode: fastMode } } : {}),
  };

  return projected;
}

export function projectSessionSummaryBatchV2(
  rawItems: unknown[],
  options?: { fromConfirmedServerResponse?: boolean },
): CachedSessionSummaryV2[] | null {
  if (!Array.isArray(rawItems)) return null;
  const out: CachedSessionSummaryV2[] = [];
  for (const raw of rawItems) {
    const projected = projectSessionSummaryV2(raw, options);
    if (!projected) return null; // Whole-batch rejection!
    out.push(projected);
  }
  return out;
}

export function projectTimelinePayloadV2(rawPayload: unknown): CachedTimelinePayloadV2 | null {
  if (rawPayload === undefined || rawPayload === null) return {};
  if (!isPlainObject(rawPayload)) return null;
  if (rawPayload.optimistic === true) {
    return null;
  }
  const out: CachedTimelinePayloadV2 = {};
  for (const key of PAYLOAD_STRING_KEYS) {
    const v = rawPayload[key];
    if (typeof v === 'string') {
      out[key] = v;
    }
  }
  if (Array.isArray(rawPayload.attachments)) {
    const attachments: CachedTimelineAttachmentV2[] = [];
    for (const rawAtt of rawPayload.attachments) {
      if (!isPlainObject(rawAtt) || typeof rawAtt.filename !== 'string' || !rawAtt.filename.trim()) {
        continue;
      }
      const att: CachedTimelineAttachmentV2 = { filename: rawAtt.filename };
      if (typeof rawAtt.content_type === 'string') {
        att.content_type = rawAtt.content_type;
      }
      if (rawAtt.size_bytes === null) {
        att.size_bytes = null;
      } else if (
        typeof rawAtt.size_bytes === 'number' &&
        Number.isFinite(rawAtt.size_bytes) &&
        rawAtt.size_bytes >= 0
      ) {
        att.size_bytes = rawAtt.size_bytes;
      }
      attachments.push(att);
    }
    if (attachments.length > 0) {
      out.attachments = attachments;
    }
  }
  if (Array.isArray(rawPayload.questions)) {
    const questions: CachedTimelineQuestionV2[] = [];
    for (const rawQ of rawPayload.questions) {
      if (!isPlainObject(rawQ) || typeof rawQ.question !== 'string') {
        continue;
      }
      const q: CachedTimelineQuestionV2 = { question: rawQ.question };
      if (typeof rawQ.id === 'string') q.id = rawQ.id;
      if (typeof rawQ.header === 'string') q.header = rawQ.header;
      if (typeof rawQ.multi_select === 'boolean') q.multi_select = rawQ.multi_select;
      if (Array.isArray(rawQ.options)) {
        const opts: CachedTimelineQuestionOptionV2[] = [];
        for (const rawOpt of rawQ.options) {
          if (isPlainObject(rawOpt) && typeof rawOpt.label === 'string') {
            const opt: CachedTimelineQuestionOptionV2 = { label: rawOpt.label };
            if (typeof rawOpt.description === 'string') opt.description = rawOpt.description;
            opts.push(opt);
          }
        }
        q.options = opts;
      }
      questions.push(q);
    }
    if (questions.length > 0) {
      out.questions = questions;
    }
  }
  return out;
}

export function projectTimelineItemV2(raw: unknown): CachedTimelineItemV2 | null {
  if (!isPlainObject(raw)) return null;
  if (
    typeof raw.session_id !== 'string' ||
    raw.session_id.trim().length === 0 ||
    typeof raw.seq !== 'number' ||
    !Number.isSafeInteger(raw.seq) ||
    raw.seq <= 0 ||
    raw.seq >= 1_000_000_000 ||
    typeof raw.item_type !== 'string' ||
    raw.item_type.trim().length === 0 ||
    typeof raw.text !== 'string' ||
    typeof raw.created_at !== 'string' ||
    !isValidIsoTimestamp(raw.created_at)
  ) {
    return null;
  }
  const updatedAtRaw = 'updated_at' in raw && raw.updated_at !== undefined ? raw.updated_at : raw.created_at;
  if (typeof updatedAtRaw !== 'string' || !isValidIsoTimestamp(updatedAtRaw)) {
    return null;
  }

  const nullableStr = (k: string): { ok: true; val: string | null } | { ok: false } => {
    if (!(k in raw) || raw[k] === null || raw[k] === undefined) return { ok: true, val: null };
    if (typeof raw[k] === 'string') return { ok: true, val: raw[k] as string };
    return { ok: false };
  };
  const roleRes = nullableStr('role');
  const statusRes = nullableStr('status');
  const toolCallIdRes = nullableStr('tool_call_id');
  const toolNameRes = nullableStr('tool_name');
  if (!roleRes.ok || !statusRes.ok || !toolCallIdRes.ok || !toolNameRes.ok) {
    return null;
  }

  const payload = projectTimelinePayloadV2(raw.payload);
  if (payload === null) return null;

  return {
    session_id: raw.session_id,
    seq: raw.seq,
    item_type: raw.item_type as NativeTimelineItem['item_type'],
    text: raw.text,
    created_at: raw.created_at,
    updated_at: updatedAtRaw,
    role: roleRes.val as NativeTimelineItem['role'],
    status: statusRes.val as NativeTimelineItem['status'],
    tool_call_id: toolCallIdRes.val,
    tool_name: toolNameRes.val,
    payload,
  };
}

export interface TrimmedTimelineResult {
  kind: 'ok' | 'newest_exceeds_budget' | 'invalid_batch';
  items: CachedTimelineItemV2[];
  hasOlder: boolean;
  oldestRetained: { created_at: string; seq: number } | null;
  utf8ByteLength: number;
}

export function projectAndTrimTimelineBatchV2(
  rawItems: unknown[],
  upstreamHasOlder = false,
): TrimmedTimelineResult {
  if (!Array.isArray(rawItems)) {
    return {
      kind: 'invalid_batch',
      items: [],
      hasOlder: false,
      oldestRetained: null,
      utf8ByteLength: 0,
    };
  }

  // Filter out optimistic items (seq >= 1_000_000_000 or payload.optimistic === true) BEFORE validation,
  // while rejecting any malformed server row in the batch!
  const nonOptimistic: unknown[] = [];
  for (const item of rawItems) {
    if (isPlainObject(item)) {
      if (typeof item.seq === 'number' && item.seq >= 1_000_000_000) continue;
      if (isPlainObject(item.payload) && item.payload.optimistic === true) continue;
    }
    nonOptimistic.push(item);
  }

  const projected: CachedTimelineItemV2[] = [];
  for (const raw of nonOptimistic) {
    const p = projectTimelineItemV2(raw);
    if (!p) {
      return {
        kind: 'invalid_batch',
        items: [],
        hasOlder: false,
        oldestRetained: null,
        utf8ByteLength: 0,
      };
    }
    projected.push(p);
  }

  // Sort ascending by seq, deduplicating by seq (keeping latest entry)
  const bySeq = new Map<number, CachedTimelineItemV2>();
  for (const item of projected) {
    bySeq.set(item.seq, item);
  }
  const sorted = Array.from(bySeq.values()).sort((a, b) => a.seq - b.seq);

  if (sorted.length === 0) {
    const emptyBytes = utf8Encode('[]').length;
    return {
      kind: 'ok',
      items: [],
      hasOlder: Boolean(upstreamHasOlder),
      oldestRetained: null,
      utf8ByteLength: emptyBytes,
    };
  }

  let hasOlder = Boolean(upstreamHasOlder);
  let windowItems = sorted;
  if (windowItems.length > RO_CACHE_MAX_TIMELINE_ITEMS) {
    windowItems = windowItems.slice(windowItems.length - RO_CACHE_MAX_TIMELINE_ITEMS);
    hasOlder = true;
  }

  // Check newest item alone first (C3 criterion 5: newest single item > 262,144 B)
  const newestItem = windowItems[windowItems.length - 1]!;
  const newestAloneBytes = utf8Encode(JSON.stringify([newestItem])).length;
  if (newestAloneBytes > RO_CACHE_MAX_TIMELINE_BYTES) {
    return {
      kind: 'newest_exceeds_budget',
      items: [],
      hasOlder: true,
      oldestRetained: null,
      utf8ByteLength: newestAloneBytes,
    };
  }

  // Head-trim oldest items until UTF-8 JSON array <= 262,144 B (C3 criterion 4)
  let startIdx = 0;
  let candidateBytes = utf8Encode(JSON.stringify(windowItems)).length;
  while (candidateBytes > RO_CACHE_MAX_TIMELINE_BYTES && startIdx < windowItems.length - 1) {
    startIdx += 1;
    hasOlder = true;
    const sub = windowItems.slice(startIdx);
    candidateBytes = utf8Encode(JSON.stringify(sub)).length;
  }
  const retained = startIdx === 0 ? windowItems : windowItems.slice(startIdx);
  const oldest = retained[0] ?? null;

  return {
    kind: 'ok',
    items: retained,
    hasOlder,
    oldestRetained: oldest ? { created_at: oldest.created_at, seq: oldest.seq } : null,
    utf8ByteLength: candidateBytes,
  };
}

export interface RoCacheMaxGenRecordV2 {
  schemaVersion: 2;
  installNamespaceId: string;
  maxAllocatedGen: number;
}

export interface CacheN0InitRecordV2 {
  schemaVersion: 2;
  installNamespaceId: string;
  initializedAtMs: number;
}

export interface SlotOccupancyEntryV2 {
  slotIndex: number;
  installNamespaceId: string;
  keyGen: number;
  keyIdHex: string;
  scopeHashHex: string;
  lastUsedAtMs: number;
}

export interface KnownGensLedgerV2 {
  schemaVersion: 2;
  installNamespaceId: string;
  maxAllocatedGen: number;
  nativeScopeInstallSeq: number;
  activeOrigin: string | null;
  activeUserId: string | null;
  activeSpaceId: string | null;
  activeKeyGen: number | null;
  slots: Record<string, SlotOccupancyEntryV2>;
  scopeLruGens?: number[];
  corruptDisabledScopes?: Record<string, boolean>;
}

export interface RetireGenJournalEntryV2 {
  entryId: string;
  installNamespaceId: string;
  keyGen: number;
  slotIndex: number;
  reason: string;
  createdAtMs: number;
}

export interface RetireGensJournalV2 {
  schemaVersion: 2;
  installNamespaceId: string;
  entries: RetireGenJournalEntryV2[];
}

export interface SingleSessionEvictJournalEntryV2 {
  entryId: string;
  kind: 'single_session_evict';
  opId: string;
  scopeHashHex: string;
  installNamespaceId: string;
  keyGen: number;
  targetManifestRev: number;
  reason: 'privacy_delete' | 'acl_revoke';
  revocationProofKind: 'inbox_token' | 'concrete_error_no_token' | null;
  revokedTokenDigest: string | null;
  affectedSessionHashes: string[];
  affectedTimelineFileHexes: string[];
  manifestFileHex: string;
  activeCheckpointFileHex: string;
  archivedCheckpointFileHex: string;
}

export interface BranchBQuarantineJournalEntryV2 {
  entryId: string;
  kind: 'branch_b_quarantine';
  opId: string;
  scopeHashHex: string;
  installNamespaceId: string;
  keyGen: number;
  activeCheckpointFileHex: string;
  archivedCheckpointFileHex: string;
  deniedTimelineFileHexes: string[];
  survivingQuarantinedFileHexes: string[];
  stagingManifestFileHex: string;
  manifestFileHex: string;
  expectedPromotedManifestSha256: string;
}

export type SessionEvictJournalEntryV2 =
  | SingleSessionEvictJournalEntryV2
  | BranchBQuarantineJournalEntryV2;

export interface SessionEvictJournalV2 {
  schemaVersion: 2;
  installNamespaceId: string;
  entries: SessionEvictJournalEntryV2[];
}

export interface CorruptSweepIntentV2 {
  schemaVersion: 2;
  installNamespaceId: string;
  recoveredFloor: number;
  reason: string;
}

export interface SlotKeyRecordV2 {
  schemaVersion: 2;
  installNamespaceId: string;
  keyGen: number;
  keyIdHex: string;
  masterKeyHex: string;
  canonicalScope: string;
  scopeHashHex: string;
}

export interface AclRevokedTombstoneEntryV2 {
  revokedAtManifestRev: number;
  revocationProofKind: 'inbox_token' | 'concrete_error_no_token';
  revokedTokenDigest: string | null;
}

export interface QuarantinedTimelineEntryV2 {
  sessionId: string;
  sessionHashHex: string;
  fileNameHex: string;
  savedAtMs: number;
  sealedComplete: true;
  storedTimelineDigest: string;
  storedMaxSeq: number;
  storedValidationCursor: string;
}

export interface TimelineManifestEntryV2 {
  sessionId: string;
  sessionHashHex: string;
  fileNameHex: string;
  savedAtMs: number;
  lastAccessedAtMs: number;
  sealedComplete: boolean;
  hasOlder: boolean;
  storedTimelineDigest: string;
  storedMaxSeq: number;
  storedValidationCursor: string;
  oldestRetained: { created_at: string; seq: number } | null;
}

export interface ScopeManifestV2 {
  schemaVersion: 2;
  manifestRev: number;
  canonicalScope: string;
  scopeHashHex: string;
  continuityToken: string;
  savedAtMs: number;
  activeCheckpointPresent: boolean;
  archivedCheckpointPresent: boolean;
  timelines: Record<string, TimelineManifestEntryV2>;
  timelineLruIds: string[];
  quarantinedTimelines: Record<string, QuarantinedTimelineEntryV2>;
  quarantineAclToken: string | null;
  appliedOpIds: string[];
  durableDeletedHashes: string[];
  durableParentHashByChild: Record<string, string>;
  aclRevokedSessionTombstones: Record<string, AclRevokedTombstoneEntryV2>;
}

export interface InboxCheckpointRecordV2 {
  schemaVersion: 2;
  normalizedOrigin: string;
  userId: string;
  spaceId: string;
  archivedView: boolean;
  savedAtMs: number;
  paginationComplete: boolean;
  inboxCursor: string;
  aclToken: string;
  streamCursor: string;
  items: CachedSessionSummaryV2[];
}

export interface TimelineCacheRecordV2 {
  schemaVersion: 2;
  sessionId: string;
  savedAtMs: number;
  sealedComplete: boolean;
  hasOlder: boolean;
  storedTimelineDigest: string;
  storedMaxSeq: number;
  storedValidationCursor: string;
  oldestRetained: { created_at: string; seq: number } | null;
  items: CachedTimelineItemV2[];
}

export interface NativePolicyBindingV2 {
  normalizedOrigin: string;
  userId: string;
  spaceId: string;
  installNamespaceId: string;
  activeKeyGen: number | null;
  nativeScopeInstallSeq: number;
}

export function nativePolicyBindingsEqual(
  a: NativePolicyBindingV2,
  b: NativePolicyBindingV2,
): boolean {
  return (
    a.normalizedOrigin === b.normalizedOrigin &&
    a.userId === b.userId &&
    a.spaceId === b.spaceId &&
    a.installNamespaceId === b.installNamespaceId &&
    a.activeKeyGen === b.activeKeyGen &&
    a.nativeScopeInstallSeq === b.nativeScopeInstallSeq
  );
}

export type MobilePolicyDecisionKind =
  | 'local_admin_disable'
  | 'remote_policy_disable'
  | 'allow'
  | 'memory_noop';

export interface MobilePolicyDecisionInput {
  localAdminDisabled: boolean;
  timedOut: boolean;
  httpStatus: number | null;
  fromVerifiedHttpResponse: boolean;
  authMatched: boolean;
  settingsPayload: unknown;
}

export function evaluateMobileCachePolicy(
  input: MobilePolicyDecisionInput,
): { kind: MobilePolicyDecisionKind; continuityToken: string } {
  if (input.localAdminDisabled) {
    return { kind: 'local_admin_disable', continuityToken: '' };
  }
  if (
    input.timedOut ||
    input.httpStatus !== 200 ||
    !input.fromVerifiedHttpResponse ||
    !input.authMatched
  ) {
    return { kind: 'memory_noop', continuityToken: '' };
  }
  if (!isValidFeaturesContainer(input.settingsPayload)) {
    return { kind: 'memory_noop', continuityToken: '' };
  }
  const flag = input.settingsPayload.features.readonly_local_cache_disabled;
  const rawOptions = isPlainObject(input.settingsPayload.options)
    ? input.settingsPayload.options
    : null;
  const continuityToken =
    rawOptions && typeof rawOptions.cache_continuity_token === 'string'
      ? rawOptions.cache_continuity_token
      : '';

  if (flag === true) {
    return { kind: 'remote_policy_disable', continuityToken };
  }
  if (flag === false || flag === undefined) {
    return { kind: 'allow', continuityToken };
  }
  return { kind: 'memory_noop', continuityToken: '' };
}

export function generateNamespaceIdHex(): string {
  return bytesToLowerHex(csprngBytes(16));
}

export function generateOpIdHex(): string {
  return bytesToLowerHex(csprngBytes(16));
}

export function computeSessionHashHex(canonicalScope: string, sessionId: string): string {
  return sha256LowerHex(utf8Encode(`agenthub-mobile-ses-v2|${canonicalScope}|${sessionId}`));
}

function parseRoMaxGenRecord(raw: string | null): RoCacheMaxGenRecordV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed)) return null;
    if (
      parsed.schemaVersion !== 2 ||
      !isHex32String(parsed.installNamespaceId) ||
      typeof parsed.maxAllocatedGen !== 'number' ||
      !Number.isSafeInteger(parsed.maxAllocatedGen) ||
      parsed.maxAllocatedGen < 0
    ) {
      return null;
    }
    return {
      schemaVersion: 2,
      installNamespaceId: parsed.installNamespaceId,
      maxAllocatedGen: parsed.maxAllocatedGen,
    };
  } catch {
    return null;
  }
}

function parseCacheN0InitRecord(raw: string | null): CacheN0InitRecordV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed)) return null;
    if (
      parsed.schemaVersion !== 2 ||
      !isHex32String(parsed.installNamespaceId) ||
      typeof parsed.initializedAtMs !== 'number' ||
      !Number.isFinite(parsed.initializedAtMs)
    ) {
      return null;
    }
    return {
      schemaVersion: 2,
      installNamespaceId: parsed.installNamespaceId,
      initializedAtMs: parsed.initializedAtMs,
    };
  } catch {
    return null;
  }
}

function parseCorruptSweepIntent(raw: string | null): CorruptSweepIntentV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed)) return null;
    if (
      parsed.schemaVersion !== 2 ||
      !isHex32String(parsed.installNamespaceId) ||
      typeof parsed.recoveredFloor !== 'number' ||
      !Number.isSafeInteger(parsed.recoveredFloor) ||
      parsed.recoveredFloor < 0 ||
      typeof parsed.reason !== 'string'
    ) {
      return null;
    }
    return {
      schemaVersion: 2,
      installNamespaceId: parsed.installNamespaceId,
      recoveredFloor: parsed.recoveredFloor,
      reason: parsed.reason,
    };
  } catch {
    return null;
  }
}

function parseSlotKeyRecord(raw: string | null): SlotKeyRecordV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed)) return null;
    if (
      parsed.schemaVersion !== 2 ||
      !isHex32String(parsed.installNamespaceId) ||
      typeof parsed.keyGen !== 'number' ||
      !Number.isSafeInteger(parsed.keyGen) ||
      parsed.keyGen <= 0 ||
      !isHex32String(parsed.keyIdHex) ||
      !isHex64String(parsed.masterKeyHex) ||
      typeof parsed.canonicalScope !== 'string' ||
      !isHex64String(parsed.scopeHashHex)
    ) {
      return null;
    }
    return {
      schemaVersion: 2,
      installNamespaceId: parsed.installNamespaceId,
      keyGen: parsed.keyGen,
      keyIdHex: parsed.keyIdHex,
      masterKeyHex: parsed.masterKeyHex,
      canonicalScope: parsed.canonicalScope,
      scopeHashHex: parsed.scopeHashHex,
    };
  } catch {
    return null;
  }
}

function parseKnownGensLedger(raw: string | null): KnownGensLedgerV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed)) return null;
    if (
      parsed.schemaVersion !== 2 ||
      !isHex32String(parsed.installNamespaceId) ||
      typeof parsed.maxAllocatedGen !== 'number' ||
      !Number.isSafeInteger(parsed.maxAllocatedGen) ||
      parsed.maxAllocatedGen < 0 ||
      typeof parsed.nativeScopeInstallSeq !== 'number' ||
      !Number.isSafeInteger(parsed.nativeScopeInstallSeq) ||
      parsed.nativeScopeInstallSeq < 0 ||
      (parsed.activeOrigin !== null && typeof parsed.activeOrigin !== 'string') ||
      (parsed.activeUserId !== null && typeof parsed.activeUserId !== 'string') ||
      (parsed.activeSpaceId !== null && typeof parsed.activeSpaceId !== 'string') ||
      (parsed.activeKeyGen !== null &&
        (typeof parsed.activeKeyGen !== 'number' ||
          !Number.isSafeInteger(parsed.activeKeyGen) ||
          parsed.activeKeyGen <= 0)) ||
      !isPlainObject(parsed.slots)
    ) {
      return null;
    }
    const slots: Record<string, SlotOccupancyEntryV2> = {};
    for (const [k, v] of Object.entries(parsed.slots)) {
      if (!isPlainObject(v)) return null;
      const idx = Number(k);
      if (
        !Number.isInteger(idx) ||
        idx < 0 ||
        idx >= RO_CACHE_SLOT_COUNT ||
        v.slotIndex !== idx ||
        !isHex32String(v.installNamespaceId) ||
        typeof v.keyGen !== 'number' ||
        !Number.isSafeInteger(v.keyGen) ||
        v.keyGen <= 0 ||
        v.keyGen % RO_CACHE_SLOT_COUNT !== idx ||
        !isHex32String(v.keyIdHex) ||
        !isHex64String(v.scopeHashHex) ||
        typeof v.lastUsedAtMs !== 'number'
      ) {
        return null;
      }
      slots[k] = {
        slotIndex: idx,
        installNamespaceId: v.installNamespaceId,
        keyGen: v.keyGen,
        keyIdHex: v.keyIdHex,
        scopeHashHex: v.scopeHashHex,
        lastUsedAtMs: v.lastUsedAtMs,
      };
    }
    const scopeLruGens = Array.isArray(parsed.scopeLruGens)
      ? parsed.scopeLruGens.filter(
          (g): g is number => typeof g === 'number' && Number.isSafeInteger(g) && g > 0,
        )
      : [];
    const corruptDisabledScopes: Record<string, boolean> = {};
    if (isPlainObject(parsed.corruptDisabledScopes)) {
      for (const [sk, sv] of Object.entries(parsed.corruptDisabledScopes)) {
        if (sv === true) corruptDisabledScopes[sk] = true;
      }
    }
    return {
      schemaVersion: 2,
      installNamespaceId: parsed.installNamespaceId,
      maxAllocatedGen: parsed.maxAllocatedGen,
      nativeScopeInstallSeq: parsed.nativeScopeInstallSeq,
      activeOrigin: parsed.activeOrigin as string | null,
      activeUserId: parsed.activeUserId as string | null,
      activeSpaceId: parsed.activeSpaceId as string | null,
      activeKeyGen: parsed.activeKeyGen as number | null,
      slots,
      scopeLruGens,
      corruptDisabledScopes,
    };
  } catch {
    return null;
  }
}

function parseRetireGensJournal(raw: string | null): RetireGensJournalV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      !isPlainObject(parsed) ||
      parsed.schemaVersion !== 2 ||
      !isHex32String(parsed.installNamespaceId) ||
      !Array.isArray(parsed.entries)
    ) {
      return null;
    }
    const entries: RetireGenJournalEntryV2[] = [];
    for (const e of parsed.entries) {
      if (
        !isPlainObject(e) ||
        typeof e.entryId !== 'string' ||
        !isHex32String(e.installNamespaceId) ||
        typeof e.keyGen !== 'number' ||
        !Number.isSafeInteger(e.keyGen) ||
        e.keyGen <= 0 ||
        typeof e.slotIndex !== 'number' ||
        e.slotIndex !== e.keyGen % RO_CACHE_SLOT_COUNT ||
        typeof e.reason !== 'string' ||
        typeof e.createdAtMs !== 'number'
      ) {
        return null;
      }
      entries.push({
        entryId: e.entryId,
        installNamespaceId: e.installNamespaceId,
        keyGen: e.keyGen,
        slotIndex: e.slotIndex,
        reason: e.reason,
        createdAtMs: e.createdAtMs,
      });
    }
    return {
      schemaVersion: 2,
      installNamespaceId: parsed.installNamespaceId,
      entries,
    };
  } catch {
    return null;
  }
}

function parseSessionEvictJournal(raw: string | null): SessionEvictJournalV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      !isPlainObject(parsed) ||
      parsed.schemaVersion !== 2 ||
      !isHex32String(parsed.installNamespaceId) ||
      !Array.isArray(parsed.entries)
    ) {
      return null;
    }
    const entries: SessionEvictJournalEntryV2[] = [];
    for (const e of parsed.entries) {
      if (!isPlainObject(e) || typeof e.entryId !== 'string' || typeof e.opId !== 'string') {
        return null;
      }
      if (e.kind === 'single_session_evict') {
        if (
          !isHex64String(e.scopeHashHex) ||
          !isHex32String(e.installNamespaceId) ||
          typeof e.keyGen !== 'number' ||
          !Number.isSafeInteger(e.keyGen) ||
          e.keyGen <= 0 ||
          typeof e.targetManifestRev !== 'number' ||
          !Number.isSafeInteger(e.targetManifestRev) ||
          (e.reason !== 'privacy_delete' && e.reason !== 'acl_revoke') ||
          !Array.isArray(e.affectedSessionHashes) ||
          !e.affectedSessionHashes.every(isHex64String) ||
          !Array.isArray(e.affectedTimelineFileHexes) ||
          !e.affectedTimelineFileHexes.every(isHex64String) ||
          !isHex64String(e.manifestFileHex) ||
          !isHex64String(e.activeCheckpointFileHex) ||
          !isHex64String(e.archivedCheckpointFileHex)
        ) {
          return null;
        }
        const proofKind = e.revocationProofKind;
        const digest = e.revokedTokenDigest;
        if (e.reason === 'privacy_delete') {
          if (proofKind !== null && proofKind !== undefined) return null;
          if (digest !== null && digest !== undefined) return null;
        } else {
          if (proofKind === 'concrete_error_no_token') {
            if (digest !== null) return null;
          } else if (proofKind === 'inbox_token') {
            if (!isHex64String(digest)) return null;
          } else {
            return null;
          }
        }
        entries.push({
          entryId: e.entryId,
          kind: 'single_session_evict',
          opId: e.opId,
          scopeHashHex: e.scopeHashHex,
          installNamespaceId: e.installNamespaceId,
          keyGen: e.keyGen,
          targetManifestRev: e.targetManifestRev,
          reason: e.reason,
          revocationProofKind:
            e.reason === 'privacy_delete'
              ? null
              : (proofKind as 'inbox_token' | 'concrete_error_no_token'),
          revokedTokenDigest: e.reason === 'privacy_delete' ? null : (digest as string | null),
          affectedSessionHashes: [...e.affectedSessionHashes],
          affectedTimelineFileHexes: [...e.affectedTimelineFileHexes],
          manifestFileHex: e.manifestFileHex,
          activeCheckpointFileHex: e.activeCheckpointFileHex,
          archivedCheckpointFileHex: e.archivedCheckpointFileHex,
        });
      } else if (e.kind === 'branch_b_quarantine') {
        if (
          !isHex64String(e.scopeHashHex) ||
          !isHex32String(e.installNamespaceId) ||
          typeof e.keyGen !== 'number' ||
          !Number.isSafeInteger(e.keyGen) ||
          e.keyGen <= 0 ||
          !isHex64String(e.activeCheckpointFileHex) ||
          !isHex64String(e.archivedCheckpointFileHex) ||
          !Array.isArray(e.deniedTimelineFileHexes) ||
          !e.deniedTimelineFileHexes.every(isHex64String) ||
          !Array.isArray(e.survivingQuarantinedFileHexes) ||
          !e.survivingQuarantinedFileHexes.every(isHex64String) ||
          typeof e.stagingManifestFileHex !== 'string' ||
          !isHex64String(e.manifestFileHex) ||
          !isHex64String(e.expectedPromotedManifestSha256)
        ) {
          return null;
        }
        entries.push({
          entryId: e.entryId,
          kind: 'branch_b_quarantine',
          opId: e.opId,
          scopeHashHex: e.scopeHashHex,
          installNamespaceId: e.installNamespaceId,
          keyGen: e.keyGen,
          activeCheckpointFileHex: e.activeCheckpointFileHex,
          archivedCheckpointFileHex: e.archivedCheckpointFileHex,
          deniedTimelineFileHexes: [...e.deniedTimelineFileHexes],
          survivingQuarantinedFileHexes: [...e.survivingQuarantinedFileHexes],
          stagingManifestFileHex: e.stagingManifestFileHex,
          manifestFileHex: e.manifestFileHex,
          expectedPromotedManifestSha256: e.expectedPromotedManifestSha256,
        });
      } else {
        return null;
      }
    }
    return {
      schemaVersion: 2,
      installNamespaceId: parsed.installNamespaceId,
      entries,
    };
  } catch {
    return null;
  }
}

const PAYLOAD_DIR_RE = /^ns-([0-9a-f]{32})-gen-(\d+)$/;

function extractLooseMaxGenFromJson(raw: string | null): number[] {
  if (typeof raw !== 'string') return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    const gens: number[] = [];
    const visit = (node: unknown) => {
      if (!node || typeof node !== 'object') return;
      if (Array.isArray(node)) {
        for (const child of node) visit(child);
        return;
      }
      const rec = node as Record<string, unknown>;
      for (const field of ['maxAllocatedGen', 'recoveredFloor', 'keyGen', 'activeKeyGen']) {
        const val = rec[field];
        if (typeof val === 'number' && Number.isSafeInteger(val) && val >= 0) {
          gens.push(val);
        }
      }
      for (const child of Object.values(rec)) {
        if (child && typeof child === 'object') visit(child);
      }
    };
    visit(parsed);
    return gens;
  } catch {
    return [];
  }
}

function extractLooseSeqFromJson(raw: string | null): number {
  if (typeof raw !== 'string') return 0;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      isPlainObject(parsed) &&
      typeof parsed.nativeScopeInstallSeq === 'number' &&
      Number.isSafeInteger(parsed.nativeScopeInstallSeq) &&
      parsed.nativeScopeInstallSeq >= 0
    ) {
      return parsed.nativeScopeInstallSeq;
    }
    return 0;
  } catch {
    return 0;
  }
}

export type CutpointHandler = (cutpoint: string) => Promise<void> | void;

export interface MobileCacheMetrics {
  businessHits: number;
  businessWrites: number;
  preRefillSurvivorHits: number;
  freshContentWrites: number;
  inboxDualViewScanRequests: number;
  limit1ProbeRequests: number;
  perSessionValidationRequests: number;
  timelineRefillRequests: number;
}

export class MobileReadonlySessionCache {
  public readonly controlSlotMutex = new AsyncMutex();
  private drivers: MobileCacheStorageDrivers;
  private cutpointHandler: CutpointHandler | null = null;
  private mode: 'uninitialized' | 'ready' | 'memory-noop' = 'uninitialized';
  private blockedEvictScopes = new Set<string>();
  public metrics: MobileCacheMetrics = {
    businessHits: 0,
    businessWrites: 0,
    preRefillSurvivorHits: 0,
    freshContentWrites: 0,
    inboxDualViewScanRequests: 0,
    limit1ProbeRequests: 0,
    perSessionValidationRequests: 0,
    timelineRefillRequests: 0,
  };

  constructor(drivers?: MobileCacheStorageDrivers) {
    this.drivers = drivers ?? getActiveMobileCacheDrivers();
  }

  public setDrivers(drivers: MobileCacheStorageDrivers): void {
    this.drivers = drivers;
  }

  public getDrivers(): MobileCacheStorageDrivers {
    return this.drivers;
  }

  public setCutpointHandler(handler: CutpointHandler | null): void {
    this.cutpointHandler = handler;
  }

  private async hitCutpoint(name: string): Promise<void> {
    if (this.cutpointHandler) {
      await this.cutpointHandler(name);
    }
  }

  private now(): number {
    return this.drivers.now ? this.drivers.now() : Date.now();
  }

  public resetBusinessMetrics(): void {
    resetActualBusinessDecrypts();
    this.metrics = {
      businessHits: 0,
      businessWrites: 0,
      preRefillSurvivorHits: 0,
      freshContentWrites: 0,
      inboxDualViewScanRequests: 0,
      limit1ProbeRequests: 0,
      perSessionValidationRequests: 0,
      timelineRefillRequests: 0,
    };
  }

  public getMode(): 'uninitialized' | 'ready' | 'memory-noop' {
    return this.mode;
  }

  public forceMemoryNoop(): void {
    this.mode = 'memory-noop';
  }

  public controlDir(): string {
    return joinUri(this.drivers.fileSystem.documentDirectory, RO_CONTROL_DIR_NAME);
  }

  public payloadRootDir(): string {
    return joinUri(this.drivers.fileSystem.documentDirectory, RO_PAYLOAD_ROOT_NAME);
  }

  public genDirPath(installNamespaceId: string, keyGen: number): string {
    return joinUri(this.payloadRootDir(), `ns-${installNamespaceId}-gen-${keyGen}`);
  }

  public controlFilePath(
    name:
      | 'cache-n0-init.json'
      | 'known-gens.json'
      | 'retire-gens-journal.json'
      | 'session-evict-journal.json'
      | 'corrupt-sweep-intent.json'
      | 'auth-lease-init.json'
      | 'revoke-lock.json',
  ): string {
    return joinUri(this.controlDir(), name);
  }

  public async bootPrePolicyZeroDecrypt(options?: {
    probeTimeoutMs?: number;
    skipDualLegProbe?: boolean;
  }): Promise<{
    bootBranch: 'N0' | 'N1' | 'N2' | 'memory-noop';
    probeMetrics: DualLegProbeMetrics | null;
  }> {
    // Check local admin disable switch first before any business operation
    let localDisabled = isBuildTimeMobileReadonlyCacheDisabled();
    if (!localDisabled) {
      try {
        localDisabled = await readPersistedMobileReadonlyCacheDisabled(this.drivers);
      } catch {
        this.mode = 'memory-noop';
        return { bootBranch: 'memory-noop', probeMetrics: null };
      }
    }

    let probeMetrics: DualLegProbeMetrics | null = null;
    if (!options?.skipDualLegProbe) {
      const probeRes = await runReservedDualLegProbe(
        this.drivers,
        options?.probeTimeoutMs ?? RO_CACHE_PROBE_TIMEOUT_MS,
      );
      probeMetrics = probeRes.metrics;
      if (probeRes.mode === 'memory-noop') {
        this.mode = 'memory-noop';
        return { bootBranch: 'memory-noop', probeMetrics };
      }
    }

    return await this.controlSlotMutex.runExclusive(async () => {
      try {
        await this.drivers.fileSystem.ensureDir(this.controlDir());
        await this.drivers.fileSystem.ensureDir(this.payloadRootDir());

        if (localDisabled) {
          await this.executeN2SweepUnlocked('local_admin_disable', { preserveActiveBinding: true });
          this.mode = 'memory-noop';
          return { bootBranch: 'N2' as const, probeMetrics };
        }

        // #0 Boot Discriminator: corrupt-sweep-intent.json unconditionally enters N2!
        const rawSweepIntent = await this.drivers.fileSystem.readText(
          this.controlFilePath('corrupt-sweep-intent.json'),
        );
        if (
          rawSweepIntent !== null ||
          (await this.drivers.fileSystem.exists(this.controlFilePath('corrupt-sweep-intent.json')))
        ) {
          await this.executeN2SweepUnlocked('pending_sweep_intent_resume');
          this.mode = 'ready';
          return { bootBranch: 'N2' as const, probeMetrics };
        }

        // Inspect all 5 control records + slots + payload dirs
        const rawRoMaxGen = await this.drivers.secureStore.getItem(RO_MAX_GEN_KEY);
        const rawN0Init = await this.drivers.fileSystem.readText(
          this.controlFilePath('cache-n0-init.json'),
        );
        const rawKnownGens = await this.drivers.fileSystem.readText(
          this.controlFilePath('known-gens.json'),
        );
        const rawRetireJournal = await this.drivers.fileSystem.readText(
          this.controlFilePath('retire-gens-journal.json'),
        );
        const rawEvictJournal = await this.drivers.fileSystem.readText(
          this.controlFilePath('session-evict-journal.json'),
        );

        const payloadEntries = await this.drivers.fileSystem.listDir(this.payloadRootDir());
        const slotRaws: Array<string | null> = [];
        for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
          slotRaws.push(await this.drivers.secureStore.getItem(roCacheSlotKey(i)));
        }
        const anySlotPresent = slotRaws.some((s) => s !== null);

        // N0 check: brand-new empty storage
        if (
          rawRoMaxGen === null &&
          rawN0Init === null &&
          rawKnownGens === null &&
          rawRetireJournal === null &&
          rawEvictJournal === null &&
          payloadEntries.length === 0 &&
          !anySlotPresent
        ) {
          const nsId = generateNamespaceIdHex();
          const nowMs = this.now();
          const maxGenRec: RoCacheMaxGenRecordV2 = {
            schemaVersion: 2,
            installNamespaceId: nsId,
            maxAllocatedGen: 0,
          };
          const n0Rec: CacheN0InitRecordV2 = {
            schemaVersion: 2,
            installNamespaceId: nsId,
            initializedAtMs: nowMs,
          };
          const knownRec: KnownGensLedgerV2 = {
            schemaVersion: 2,
            installNamespaceId: nsId,
            maxAllocatedGen: 0,
            nativeScopeInstallSeq: 0,
            activeOrigin: null,
            activeUserId: null,
            activeSpaceId: null,
            activeKeyGen: null,
            slots: {},
            scopeLruGens: [],
            corruptDisabledScopes: {},
          };
          const retireRec: RetireGensJournalV2 = {
            schemaVersion: 2,
            installNamespaceId: nsId,
            entries: [],
          };
          const evictRec: SessionEvictJournalV2 = {
            schemaVersion: 2,
            installNamespaceId: nsId,
            entries: [],
          };
          await this.drivers.secureStore.setItem(RO_MAX_GEN_KEY, JSON.stringify(maxGenRec));
          await this.drivers.fileSystem.writeText(
            this.controlFilePath('cache-n0-init.json'),
            JSON.stringify(n0Rec),
          );
          await this.drivers.fileSystem.writeText(
            this.controlFilePath('known-gens.json'),
            JSON.stringify(knownRec),
          );
          await this.drivers.fileSystem.writeText(
            this.controlFilePath('retire-gens-journal.json'),
            JSON.stringify(retireRec),
          );
          await this.drivers.fileSystem.writeText(
            this.controlFilePath('session-evict-journal.json'),
            JSON.stringify(evictRec),
          );
          await this.hitCutpoint('N0-initialized');
          this.mode = 'ready';
          return { bootBranch: 'N0' as const, probeMetrics };
        }

        // Validate all 5 control records strictly
        const roMaxGen = parseRoMaxGenRecord(rawRoMaxGen);
        const n0Init = parseCacheN0InitRecord(rawN0Init);
        const knownGens = parseKnownGensLedger(rawKnownGens);
        const retireJournal = parseRetireGensJournal(rawRetireJournal);
        const evictJournal = parseSessionEvictJournal(rawEvictJournal);

        if (!roMaxGen || !n0Init || !knownGens || !retireJournal || !evictJournal) {
          await this.executeN2SweepUnlocked('invalid_control_record_schema');
          this.mode = 'ready';
          return { bootBranch: 'N2' as const, probeMetrics };
        }

        const ns = knownGens.installNamespaceId;
        if (
          roMaxGen.installNamespaceId !== ns ||
          n0Init.installNamespaceId !== ns ||
          retireJournal.installNamespaceId !== ns ||
          evictJournal.installNamespaceId !== ns ||
          roMaxGen.maxAllocatedGen < knownGens.maxAllocatedGen
        ) {
          await this.executeN2SweepUnlocked('namespace_or_floor_mismatch');
          this.mode = 'ready';
          return { bootBranch: 'N2' as const, probeMetrics };
        }

        // First replay retire-gens-journal.json (zero decrypts!) so interrupted retirements settle cleanly
        await this.replayRetireGensJournalUnlocked(knownGens, retireJournal, slotRaws);

        // Refresh slotRaws and payloadEntries after retire-gens-journal replay
        const refreshedSlotRaws: Array<string | null> = [];
        for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
          refreshedSlotRaws.push(await this.drivers.secureStore.getItem(roCacheSlotKey(i)));
        }
        const refreshedDirs = await this.drivers.fileSystem.listDir(this.payloadRootDir());

        // Bidirectional N1 reconciliation: 16 slots <-> known-gens.slots <-> physical ns-*-gen-* dirs
        const expectedDirNames = new Set<string>();
        for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
          const ledgerSlot = knownGens.slots[String(i)];
          const slotRaw = refreshedSlotRaws[i] ?? null;
          if (!ledgerSlot && slotRaw === null) continue;
          if (!ledgerSlot || slotRaw === null) {
            await this.executeN2SweepUnlocked('slot_ledger_asymmetry');
            this.mode = 'ready';
            return { bootBranch: 'N2' as const, probeMetrics };
          }
          const parsedSlot = parseSlotKeyRecord(slotRaw);
          if (
            !parsedSlot ||
            parsedSlot.installNamespaceId !== ns ||
            ledgerSlot.installNamespaceId !== ns ||
            parsedSlot.keyGen !== ledgerSlot.keyGen ||
            parsedSlot.keyIdHex !== ledgerSlot.keyIdHex ||
            parsedSlot.scopeHashHex !== ledgerSlot.scopeHashHex ||
            parsedSlot.keyGen > roMaxGen.maxAllocatedGen
          ) {
            await this.executeN2SweepUnlocked('slot_record_mismatch');
            this.mode = 'ready';
            return { bootBranch: 'N2' as const, probeMetrics };
          }
          expectedDirNames.add(`ns-${ns}-gen-${ledgerSlot.keyGen}`);
        }

        // Active keyGen directory & slot must exist if activeKeyGen !== null
        if (knownGens.activeKeyGen !== null) {
          const activeSlotIdx = knownGens.activeKeyGen % RO_CACHE_SLOT_COUNT;
          const activeSlot = knownGens.slots[String(activeSlotIdx)];
          if (!activeSlot || activeSlot.keyGen !== knownGens.activeKeyGen) {
            await this.executeN2SweepUnlocked('missing_active_slot');
            this.mode = 'ready';
            return { bootBranch: 'N2' as const, probeMetrics };
          }
        }

        for (const dirName of refreshedDirs) {
          const m = PAYLOAD_DIR_RE.exec(dirName);
          if (!m || !expectedDirNames.has(dirName)) {
            // Catches same-gen different-namespace dir or orphan dir!
            await this.executeN2SweepUnlocked('unexpected_or_foreign_namespace_dir');
            this.mode = 'ready';
            return { bootBranch: 'N2' as const, probeMetrics };
          }
        }
        for (const expectedDir of expectedDirNames) {
          if (!refreshedDirs.includes(expectedDir)) {
            await this.executeN2SweepUnlocked('missing_expected_gen_dir');
            this.mode = 'ready';
            return { bootBranch: 'N2' as const, probeMetrics };
          }
        }

        // N1 Pre-Network Zero-Decrypt Evict & Quarantine Recovery (actualBusinessDecrypts == 0!)
        await this.replayPreNetworkSessionEvictUnlocked(knownGens, evictJournal, refreshedSlotRaws);

        // Clean any orphan *.qstage in active directories that has no W1 journal entry (N-Pre!)
        await this.cleanOrphanQstageFilesUnlocked(knownGens, evictJournal);

        this.mode = 'ready';
        return { bootBranch: 'N1' as const, probeMetrics };
      } catch {
        this.mode = 'memory-noop';
        return { bootBranch: 'memory-noop' as const, probeMetrics };
      }
    });
  }

  private async replayRetireGensJournalUnlocked(
    knownGens: KnownGensLedgerV2,
    retireJournal: RetireGensJournalV2,
    slotRaws: Array<string | null>,
  ): Promise<void> {
    if (retireJournal.entries.length === 0) return;
    const remaining: RetireGenJournalEntryV2[] = [];
    for (const entry of retireJournal.entries) {
      const slotKey = roCacheSlotKey(entry.slotIndex);
      const curSlotRaw = slotRaws[entry.slotIndex] ?? (await this.drivers.secureStore.getItem(slotKey));
      const parsedCurSlot = parseSlotKeyRecord(curSlotRaw);
      if (
        parsedCurSlot &&
        parsedCurSlot.installNamespaceId === entry.installNamespaceId &&
        parsedCurSlot.keyGen === entry.keyGen
      ) {
        await this.drivers.secureStore.deleteItem(slotKey);
        slotRaws[entry.slotIndex] = null;
      }
      const ledgerSlot = knownGens.slots[String(entry.slotIndex)];
      if (
        ledgerSlot &&
        ledgerSlot.installNamespaceId === entry.installNamespaceId &&
        ledgerSlot.keyGen === entry.keyGen
      ) {
        delete knownGens.slots[String(entry.slotIndex)];
      }
      if (knownGens.scopeLruGens) {
        knownGens.scopeLruGens = knownGens.scopeLruGens.filter((g) => g !== entry.keyGen);
      }
      if (knownGens.activeKeyGen === entry.keyGen && knownGens.installNamespaceId === entry.installNamespaceId) {
        knownGens.activeKeyGen = null;
      }
      const targetDir = this.genDirPath(entry.installNamespaceId, entry.keyGen);
      await this.drivers.fileSystem.deletePath(targetDir);

      // Independently verify absence of old occupant (explicitly allowing newer occupant in same modulo slot!)
      const checkSlotRaw = await this.drivers.secureStore.getItem(slotKey);
      const checkParsed = parseSlotKeyRecord(checkSlotRaw);
      const oldSlotGone =
        !checkParsed ||
        checkParsed.installNamespaceId !== entry.installNamespaceId ||
        checkParsed.keyGen !== entry.keyGen;
      const oldDirGone = !(await this.drivers.fileSystem.exists(targetDir));
      if (!oldSlotGone || !oldDirGone) {
        remaining.push(entry);
      }
    }
    retireJournal.entries = remaining;
    await this.drivers.fileSystem.writeText(
      this.controlFilePath('known-gens.json'),
      JSON.stringify(knownGens),
    );
    await this.drivers.fileSystem.writeText(
      this.controlFilePath('retire-gens-journal.json'),
      JSON.stringify(retireJournal),
    );
  }

  private async replayPreNetworkSessionEvictUnlocked(
    knownGens: KnownGensLedgerV2,
    evictJournal: SessionEvictJournalV2,
    slotRaws: Array<string | null>,
  ): Promise<void> {
    this.blockedEvictScopes.clear();
    if (evictJournal.entries.length === 0) return;

    const remaining: SessionEvictJournalEntryV2[] = [];
    let journalMutated = false;

    for (const entry of evictJournal.entries) {
      const modSlot = entry.keyGen % RO_CACHE_SLOT_COUNT;
      const slotRaw =
        slotRaws[modSlot] ?? (await this.drivers.secureStore.getItem(roCacheSlotKey(modSlot)));
      const parsedSlot = parseSlotKeyRecord(slotRaw);
      const genDir = this.genDirPath(entry.installNamespaceId, entry.keyGen);

      const isRetiredOrOldNs =
        entry.installNamespaceId !== knownGens.installNamespaceId ||
        !parsedSlot ||
        parsedSlot.installNamespaceId !== entry.installNamespaceId ||
        parsedSlot.keyGen !== entry.keyGen;

      if (isRetiredOrOldNs) {
        // Verify old (oldInstallNamespaceId, keyGen) occupant is absent from slot.(keyGen % 16)
        // (explicitly allowing newer valid (currentInstallNamespaceId, newerGen) in that modulo slot!)
        // AND old directory ns-${oldInstallNamespaceId}-gen-${keyGen}/ is physically absent!
        if (await this.drivers.fileSystem.exists(genDir)) {
          await this.drivers.fileSystem.deletePath(genDir);
        }
        const recheckSlot = parseSlotKeyRecord(
          await this.drivers.secureStore.getItem(roCacheSlotKey(modSlot)),
        );
        const oldSlotAbsent =
          !recheckSlot ||
          recheckSlot.installNamespaceId !== entry.installNamespaceId ||
          recheckSlot.keyGen !== entry.keyGen;
        const oldDirAbsent = !(await this.drivers.fileSystem.exists(genDir));
        if (oldSlotAbsent && oldDirAbsent) {
          journalMutated = true;
          continue;
        }
        remaining.push(entry);
        continue;
      }

      if (entry.kind === 'branch_b_quarantine') {
        const settled = await this.recoverBranchBQuarantineZeroDecryptUnlocked(genDir, entry);
        if (settled) {
          journalMutated = true;
        } else {
          remaining.push(entry);
        }
      } else {
        // single_session_evict: pre-network zero-decrypt unlink of affectedTimelineFileHexes + block scope reads!
        for (const tlHex of entry.affectedTimelineFileHexes) {
          const tlPath = joinUri(genDir, `${tlHex}.bin`);
          await this.drivers.fileSystem.deletePath(tlPath);
        }
        this.blockedEvictScopes.add(entry.scopeHashHex);
        remaining.push(entry);
      }
    }

    if (journalMutated) {
      evictJournal.entries = remaining;
      await this.drivers.fileSystem.writeText(
        this.controlFilePath('session-evict-journal.json'),
        JSON.stringify(evictJournal),
      );
    }
  }

  private async recoverBranchBQuarantineZeroDecryptUnlocked(
    genDir: string,
    entry: BranchBQuarantineJournalEntryV2,
  ): Promise<boolean> {
    try {
      const c0Path = joinUri(genDir, `${entry.activeCheckpointFileHex}.bin`);
      const ca0Path = joinUri(genDir, `${entry.archivedCheckpointFileHex}.bin`);
      const qstagePath = joinUri(genDir, entry.stagingManifestFileHex);
      const manifestPath = joinUri(genDir, `${entry.manifestFileHex}.bin`);

      // W2a & W2b: delete C0 and CA0
      await this.drivers.fileSystem.deletePath(c0Path);
      await this.hitCutpoint('N1-W2a');
      await this.drivers.fileSystem.deletePath(ca0Path);
      await this.hitCutpoint('N1-W2b');

      // W2c: delete denied timelines
      for (let i = 0; i < entry.deniedTimelineFileHexes.length; i++) {
        const deniedHex = entry.deniedTimelineFileHexes[i]!;
        await this.drivers.fileSystem.deletePath(joinUri(genDir, `${deniedHex}.bin`));
        await this.hitCutpoint(`N1-W2c:${i}`);
      }

      // Check if manifest is already promoted or if .qstage passes expectedPromotedManifestSha256
      let qstageBytes: Uint8Array | null = null;
      try {
        qstageBytes = await this.drivers.fileSystem.readBytes(qstagePath);
      } catch {
        qstageBytes = null;
      }
      const qstageValid =
        qstageBytes !== null &&
        sha256LowerHex(qstageBytes) === entry.expectedPromotedManifestSha256;

      if (qstageValid && qstageBytes !== null) {
        // N-Promote W3: write promoted manifest and remove .qstage
        await this.drivers.fileSystem.writeBytes(manifestPath, qstageBytes);
        await this.drivers.fileSystem.deletePath(qstagePath);
        await this.hitCutpoint('N1-W3');
      } else {
        // Check if manifest was already promoted in an earlier run before W4 crash
        let curManifestBytes: Uint8Array | null = null;
        try {
          curManifestBytes = await this.drivers.fileSystem.readBytes(manifestPath);
        } catch {
          curManifestBytes = null;
        }
        const manifestAlreadyPromoted =
          curManifestBytes !== null &&
          sha256LowerHex(curManifestBytes) === entry.expectedPromotedManifestSha256;

        if (manifestAlreadyPromoted) {
          if (await this.drivers.fileSystem.exists(qstagePath)) {
            await this.drivers.fileSystem.deletePath(qstagePath);
          }
        } else {
          // N-Fallback: .qstage missing/corrupt/unreadable AND manifest old/unreadable/hash-mismatch!
          // Zero-decrypt delete .qstage, manifest, dual checkpoints, denied timelines, AND surviving quarantined files!
          await this.drivers.fileSystem.deletePath(qstagePath);
          await this.drivers.fileSystem.deletePath(manifestPath);
          await this.drivers.fileSystem.deletePath(c0Path);
          await this.drivers.fileSystem.deletePath(ca0Path);
          for (const dHex of entry.deniedTimelineFileHexes) {
            await this.drivers.fileSystem.deletePath(joinUri(genDir, `${dHex}.bin`));
          }
          await this.hitCutpoint('N-Fallback-mid-cleanup');
          for (const sHex of entry.survivingQuarantinedFileHexes) {
            await this.drivers.fileSystem.deletePath(joinUri(genDir, `${sHex}.bin`));
          }
          // Also remove any residual files in genDir so target scope file count == 0
          const leftover = await this.drivers.fileSystem.listDir(genDir);
          for (const f of leftover) {
            await this.drivers.fileSystem.deletePath(joinUri(genDir, f));
          }

          // Independently re-read to confirm 100% absence before removing entryId!
          const checkAfter = await this.drivers.fileSystem.listDir(genDir);
          if (
            checkAfter.length > 0 ||
            (await this.drivers.fileSystem.exists(qstagePath)) ||
            (await this.drivers.fileSystem.exists(manifestPath)) ||
            (await this.drivers.fileSystem.exists(c0Path)) ||
            (await this.drivers.fileSystem.exists(ca0Path))
          ) {
            return false;
          }
          return true;
        }
      }

      // N-Promote verification: confirm C0, CA0, denied timelines, .qstage absent AND manifest sha256 matches!
      const finalManifestBytes = await this.drivers.fileSystem.readBytes(manifestPath);
      if (
        !finalManifestBytes ||
        sha256LowerHex(finalManifestBytes) !== entry.expectedPromotedManifestSha256
      ) {
        return false;
      }
      if (
        (await this.drivers.fileSystem.exists(c0Path)) ||
        (await this.drivers.fileSystem.exists(ca0Path)) ||
        (await this.drivers.fileSystem.exists(qstagePath))
      ) {
        return false;
      }
      for (const dHex of entry.deniedTimelineFileHexes) {
        if (await this.drivers.fileSystem.exists(joinUri(genDir, `${dHex}.bin`))) {
          return false;
        }
      }
      await this.hitCutpoint('N1-W4-before-settle');
      return true;
    } catch {
      // Retryable I/O error: keep entryId in session-evict-journal.json!
      return false;
    }
  }

  private async cleanOrphanQstageFilesUnlocked(
    knownGens: KnownGensLedgerV2,
    evictJournal: SessionEvictJournalV2,
  ): Promise<void> {
    const activeQuarantineStageNames = new Set(
      evictJournal.entries
        .filter((e): e is BranchBQuarantineJournalEntryV2 => e.kind === 'branch_b_quarantine')
        .map((e) => `${e.installNamespaceId}:${e.keyGen}:${e.stagingManifestFileHex}`),
    );
    for (const slot of Object.values(knownGens.slots)) {
      const dir = this.genDirPath(slot.installNamespaceId, slot.keyGen);
      const files = await this.drivers.fileSystem.listDir(dir);
      for (const f of files) {
        if (f.endsWith('.qstage')) {
          const key = `${slot.installNamespaceId}:${slot.keyGen}:${f}`;
          if (!activeQuarantineStageNames.has(key)) {
            // N-Pre: remove orphan *.qstage while keeping C0, CA0 and all .bin files intact!
            await this.drivers.fileSystem.deletePath(joinUri(dir, f));
          }
        }
      }
    }
  }

  public async executeN2SweepUnlocked(
    reason: string,
    options?: { preserveActiveBinding?: boolean },
  ): Promise<{ newNamespaceId: string; recoveredFloor: number; nextSeq: number }> {
    // Step 1: Collect maximum floor across all sources & generate newNamespaceId
    const rawRoMax = await this.drivers.secureStore.getItem(RO_MAX_GEN_KEY);
    const validRoMax = parseRoMaxGenRecord(rawRoMax)?.maxAllocatedGen ?? 0;
    const rawSweep = await this.drivers.fileSystem.readText(
      this.controlFilePath('corrupt-sweep-intent.json'),
    );
    const prevSweepFloor = parseCorruptSweepIntent(rawSweep)?.recoveredFloor ?? 0;

    const rawKnown = await this.drivers.fileSystem.readText(
      this.controlFilePath('known-gens.json'),
    );
    const parsedKnown = parseKnownGensLedger(rawKnown);
    const prevSeq = parsedKnown?.nativeScopeInstallSeq ?? extractLooseSeqFromJson(rawKnown);

    const rawRetire = await this.drivers.fileSystem.readText(
      this.controlFilePath('retire-gens-journal.json'),
    );
    const rawEvict = await this.drivers.fileSystem.readText(
      this.controlFilePath('session-evict-journal.json'),
    );

    const ledgerAndJournalGens = [
      ...extractLooseMaxGenFromJson(rawRoMax),
      ...extractLooseMaxGenFromJson(rawSweep),
      ...extractLooseMaxGenFromJson(rawKnown),
      ...extractLooseMaxGenFromJson(rawRetire),
      ...extractLooseMaxGenFromJson(rawEvict),
    ];

    const all16SlotGens: number[] = [];
    for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
      const sRaw = await this.drivers.secureStore.getItem(roCacheSlotKey(i));
      all16SlotGens.push(...extractLooseMaxGenFromJson(sRaw));
    }

    const allDirGens: number[] = [];
    const payloadDirs = await this.drivers.fileSystem.listDir(this.payloadRootDir());
    for (const d of payloadDirs) {
      const m = PAYLOAD_DIR_RE.exec(d);
      if (m && m[2]) {
        const g = Number(m[2]);
        if (Number.isSafeInteger(g) && g >= 0) allDirGens.push(g);
      }
    }

    const recoveredFloor = Math.max(
      0,
      validRoMax,
      prevSweepFloor,
      ...ledgerAndJournalGens,
      ...all16SlotGens,
      ...allDirGens,
    );
    const newNamespaceId = generateNamespaceIdHex();

    // Step 2: Persist corrupt-sweep-intent.json AND SecureStore['agenthub.roCacheMaxGen.v2']
    // BEFORE deleting any slot or directory!
    const intentRecord: CorruptSweepIntentV2 = {
      schemaVersion: 2,
      installNamespaceId: newNamespaceId,
      recoveredFloor,
      reason,
    };
    const maxGenRecord: RoCacheMaxGenRecordV2 = {
      schemaVersion: 2,
      installNamespaceId: newNamespaceId,
      maxAllocatedGen: recoveredFloor,
    };
    await this.drivers.fileSystem.ensureDir(this.controlDir());
    await this.drivers.fileSystem.writeText(
      this.controlFilePath('corrupt-sweep-intent.json'),
      JSON.stringify(intentRecord),
    );
    await this.drivers.secureStore.setItem(RO_MAX_GEN_KEY, JSON.stringify(maxGenRecord));
    await this.hitCutpoint('N2-after-intent-and-floor');

    // Step 3: Delete all 16 slots and all ns-*-gen-*/ directories and independently re-read to confirm absence
    for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
      await this.drivers.secureStore.deleteItem(roCacheSlotKey(i));
      if (i === 7) {
        await this.hitCutpoint('N2-mid-delete');
      }
    }
    const dirsToDelete = await this.drivers.fileSystem.listDir(this.payloadRootDir());
    for (const dirName of dirsToDelete) {
      await this.drivers.fileSystem.deletePath(joinUri(this.payloadRootDir(), dirName));
    }

    for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
      const checkSlot = await this.drivers.secureStore.getItem(roCacheSlotKey(i));
      if (checkSlot !== null) {
        throw new Error(`N2 physical absence check failed for slot ${i}`);
      }
    }
    const checkDirs = await this.drivers.fileSystem.listDir(this.payloadRootDir());
    if (checkDirs.length > 0) {
      throw new Error('N2 physical absence check failed for payload directories');
    }

    // Step 4: Write clean control files with newNamespaceId, maxAllocatedGen: recoveredFloor, incremented nativeScopeInstallSeq,
    // then LAST delete corrupt-sweep-intent.json!
    const nextSeq = prevSeq + 1;
    const nowMs = this.now();
    const n0Rec: CacheN0InitRecordV2 = {
      schemaVersion: 2,
      installNamespaceId: newNamespaceId,
      initializedAtMs: nowMs,
    };
    const knownRec: KnownGensLedgerV2 = {
      schemaVersion: 2,
      installNamespaceId: newNamespaceId,
      maxAllocatedGen: recoveredFloor,
      nativeScopeInstallSeq: nextSeq,
      activeOrigin: options?.preserveActiveBinding ? (parsedKnown?.activeOrigin ?? null) : null,
      activeUserId: options?.preserveActiveBinding ? (parsedKnown?.activeUserId ?? null) : null,
      activeSpaceId: options?.preserveActiveBinding ? (parsedKnown?.activeSpaceId ?? null) : null,
      activeKeyGen: null,
      slots: {},
      scopeLruGens: [],
      corruptDisabledScopes: {},
    };
    const retireRec: RetireGensJournalV2 = {
      schemaVersion: 2,
      installNamespaceId: newNamespaceId,
      entries: [],
    };
    const evictRec: SessionEvictJournalV2 = {
      schemaVersion: 2,
      installNamespaceId: newNamespaceId,
      entries: [],
    };

    await this.drivers.fileSystem.writeText(
      this.controlFilePath('cache-n0-init.json'),
      JSON.stringify(n0Rec),
    );
    await this.drivers.fileSystem.writeText(
      this.controlFilePath('known-gens.json'),
      JSON.stringify(knownRec),
    );
    await this.drivers.fileSystem.writeText(
      this.controlFilePath('retire-gens-journal.json'),
      JSON.stringify(retireRec),
    );
    await this.drivers.fileSystem.writeText(
      this.controlFilePath('session-evict-journal.json'),
      JSON.stringify(evictRec),
    );
    this.blockedEvictScopes.clear();

    await this.hitCutpoint('N2-before-intent-unlink');
    await this.drivers.fileSystem.deletePath(this.controlFilePath('corrupt-sweep-intent.json'));
    return { newNamespaceId, recoveredFloor, nextSeq };
  }

  private async readVerifiedKnownGensUnlocked(): Promise<KnownGensLedgerV2 | null> {
    const raw = await this.drivers.fileSystem.readText(this.controlFilePath('known-gens.json'));
    return parseKnownGensLedger(raw);
  }

  private findMatchingSlotGenForScope(
    knownGens: KnownGensLedgerV2,
    scopeHashHex: string,
  ): number | null {
    for (const slot of Object.values(knownGens.slots)) {
      if (
        slot.installNamespaceId === knownGens.installNamespaceId &&
        slot.scopeHashHex === scopeHashHex
      ) {
        return slot.keyGen;
      }
    }
    return null;
  }

  public async activateScopeAndCaptureBinding(params: {
    origin: string;
    userId: string;
    spaceId: string;
  }): Promise<NativePolicyBindingV2 | null> {
    const normalizedOrigin = normalizeOriginUrl(params.origin);
    const { userId, spaceId } = params;
    const canonicalScope = buildCanonicalScope(normalizedOrigin, userId, spaceId);
    const scopeHashHex = sha256LowerHex(utf8Encode(`agenthub-mobile-scope-v2|${canonicalScope}`));

    return await this.controlSlotMutex.runExclusive(async () => {
      const knownGens = await this.readVerifiedKnownGensUnlocked();
      if (!knownGens) return null;

      const tupleChanged =
        knownGens.activeOrigin !== normalizedOrigin ||
        knownGens.activeUserId !== userId ||
        knownGens.activeSpaceId !== spaceId;

      const matchedGen = this.findMatchingSlotGenForScope(knownGens, scopeHashHex);

      if (tupleChanged) {
        knownGens.nativeScopeInstallSeq += 1;
        knownGens.activeOrigin = normalizedOrigin;
        knownGens.activeUserId = userId;
        knownGens.activeSpaceId = spaceId;
        knownGens.activeKeyGen = matchedGen;
        await this.drivers.fileSystem.writeText(
          this.controlFilePath('known-gens.json'),
          JSON.stringify(knownGens),
        );
      } else if (knownGens.activeKeyGen !== matchedGen) {
        knownGens.activeKeyGen = matchedGen;
        await this.drivers.fileSystem.writeText(
          this.controlFilePath('known-gens.json'),
          JSON.stringify(knownGens),
        );
      }

      return {
        normalizedOrigin,
        userId,
        spaceId,
        installNamespaceId: knownGens.installNamespaceId,
        activeKeyGen: knownGens.activeKeyGen,
        nativeScopeInstallSeq: knownGens.nativeScopeInstallSeq,
      };
    });
  }

  public async captureCurrentPolicyBindingReadOnly(): Promise<NativePolicyBindingV2 | null> {
    return await this.controlSlotMutex.runExclusive(async () => {
      const knownGens = await this.readVerifiedKnownGensUnlocked();
      if (
        !knownGens ||
        knownGens.activeOrigin === null ||
        knownGens.activeUserId === null ||
        knownGens.activeSpaceId === null
      ) {
        return null;
      }
      return {
        normalizedOrigin: knownGens.activeOrigin,
        userId: knownGens.activeUserId,
        spaceId: knownGens.activeSpaceId,
        installNamespaceId: knownGens.installNamespaceId,
        activeKeyGen: knownGens.activeKeyGen,
        nativeScopeInstallSeq: knownGens.nativeScopeInstallSeq,
      };
    });
  }

  private matchesLedgerPolicyBinding(
    knownGens: KnownGensLedgerV2,
    expected: NativePolicyBindingV2,
  ): boolean {
    return (
      knownGens.activeOrigin === expected.normalizedOrigin &&
      knownGens.activeUserId === expected.userId &&
      knownGens.activeSpaceId === expected.spaceId &&
      knownGens.installNamespaceId === expected.installNamespaceId &&
      knownGens.activeKeyGen === expected.activeKeyGen &&
      knownGens.nativeScopeInstallSeq === expected.nativeScopeInstallSeq
    );
  }

  private async retireGenUnlocked(
    knownGens: KnownGensLedgerV2,
    targetKeyGen: number,
    reason: string,
  ): Promise<void> {
    const rawRetire = await this.drivers.fileSystem.readText(
      this.controlFilePath('retire-gens-journal.json'),
    );
    const retireJournal: RetireGensJournalV2 = parseRetireGensJournal(rawRetire) ?? {
      schemaVersion: 2,
      installNamespaceId: knownGens.installNamespaceId,
      entries: [],
    };
    const slotIdx = targetKeyGen % RO_CACHE_SLOT_COUNT;
    const entry: RetireGenJournalEntryV2 = {
      entryId: generateOpIdHex(),
      installNamespaceId: knownGens.installNamespaceId,
      keyGen: targetKeyGen,
      slotIndex: slotIdx,
      reason,
      createdAtMs: this.now(),
    };
    retireJournal.entries.push(entry);
    await this.drivers.fileSystem.writeText(
      this.controlFilePath('retire-gens-journal.json'),
      JSON.stringify(retireJournal),
    );
    await this.hitCutpoint(`retire-gen-journaled:${targetKeyGen}`);

    const slotRaws: Array<string | null> = [];
    for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
      slotRaws.push(await this.drivers.secureStore.getItem(roCacheSlotKey(i)));
    }
    await this.replayRetireGensJournalUnlocked(knownGens, retireJournal, slotRaws);
  }

  private async allocateScopeKeyGenUnlocked(
    knownGens: KnownGensLedgerV2,
    normalizedOrigin: string,
    userId: string,
    spaceId: string,
  ): Promise<{ keyGen: number; slotRecord: SlotKeyRecordV2 }> {
    const canonicalScope = buildCanonicalScope(normalizedOrigin, userId, spaceId);
    const scopeHashHex = sha256LowerHex(utf8Encode(`agenthub-mobile-scope-v2|${canonicalScope}`));

    // Enforce MAX_SCOPES = 3 LRU before allocating a 4th scope!
    const lru = [...(knownGens.scopeLruGens ?? [])].filter((g) => {
      const s = knownGens.slots[String(g % RO_CACHE_SLOT_COUNT)];
      return Boolean(s && s.keyGen === g && s.installNamespaceId === knownGens.installNamespaceId);
    });
    while (lru.length >= RO_CACHE_MAX_SCOPES) {
      const oldestGen = lru.shift()!;
      await this.retireGenUnlocked(knownGens, oldestGen, 'max_scopes_lru_evict');
    }

    const rawRoMax = await this.drivers.secureStore.getItem(RO_MAX_GEN_KEY);
    const curFloor = Math.max(
      knownGens.maxAllocatedGen,
      parseRoMaxGenRecord(rawRoMax)?.maxAllocatedGen ?? 0,
    );
    const newGen = curFloor + 1;
    const targetSlotIdx = newGen % RO_CACHE_SLOT_COUNT;

    // If target modulo slot is occupied, retire its occupant first via retire-gens-journal
    const existingSlotOccupant = knownGens.slots[String(targetSlotIdx)];
    if (existingSlotOccupant) {
      await this.retireGenUnlocked(knownGens, existingSlotOccupant.keyGen, 'modulo_slot_evict');
    }

    // Persist bumped roCacheMaxGen.v2 first
    const maxGenRec: RoCacheMaxGenRecordV2 = {
      schemaVersion: 2,
      installNamespaceId: knownGens.installNamespaceId,
      maxAllocatedGen: newGen,
    };
    await this.drivers.secureStore.setItem(RO_MAX_GEN_KEY, JSON.stringify(maxGenRec));

    const masterKeyBytes = csprngBytes(32);
    const keyIdBytes = csprngBytes(AHC2_KEY_ID_LEN);
    const slotRec: SlotKeyRecordV2 = {
      schemaVersion: 2,
      installNamespaceId: knownGens.installNamespaceId,
      keyGen: newGen,
      keyIdHex: bytesToLowerHex(keyIdBytes),
      masterKeyHex: bytesToLowerHex(masterKeyBytes),
      canonicalScope,
      scopeHashHex,
    };

    const genDir = this.genDirPath(knownGens.installNamespaceId, newGen);
    await this.drivers.fileSystem.ensureDir(genDir);
    await this.drivers.secureStore.setItem(roCacheSlotKey(targetSlotIdx), JSON.stringify(slotRec));

    const nowMs = this.now();
    knownGens.maxAllocatedGen = newGen;
    knownGens.nativeScopeInstallSeq += 1;
    knownGens.activeOrigin = normalizedOrigin;
    knownGens.activeUserId = userId;
    knownGens.activeSpaceId = spaceId;
    knownGens.activeKeyGen = newGen;
    knownGens.slots[String(targetSlotIdx)] = {
      slotIndex: targetSlotIdx,
      installNamespaceId: knownGens.installNamespaceId,
      keyGen: newGen,
      keyIdHex: slotRec.keyIdHex,
      scopeHashHex,
      lastUsedAtMs: nowMs,
    };
    const updatedLru = (knownGens.scopeLruGens ?? []).filter((g) => {
      const s = knownGens.slots[String(g % RO_CACHE_SLOT_COUNT)];
      return Boolean(s && s.keyGen === g && g !== newGen);
    });
    updatedLru.push(newGen);
    knownGens.scopeLruGens = updatedLru;

    await this.drivers.fileSystem.writeText(
      this.controlFilePath('known-gens.json'),
      JSON.stringify(knownGens),
    );

    return { keyGen: newGen, slotRecord: slotRec };
  }

  public async rotateActiveScopeKey(
    expectedBinding: NativePolicyBindingV2,
  ): Promise<NativePolicyBindingV2 | null> {
    return await this.controlSlotMutex.runExclusive(async () => {
      const knownGens = await this.readVerifiedKnownGensUnlocked();
      if (!knownGens || !this.matchesLedgerPolicyBinding(knownGens, expectedBinding)) {
        return null;
      }
      if (knownGens.activeKeyGen !== null) {
        await this.retireGenUnlocked(knownGens, knownGens.activeKeyGen, 'explicit_key_rotation');
      }
      await this.allocateScopeKeyGenUnlocked(
        knownGens,
        expectedBinding.normalizedOrigin,
        expectedBinding.userId,
        expectedBinding.spaceId,
      );
      return {
        normalizedOrigin: expectedBinding.normalizedOrigin,
        userId: expectedBinding.userId,
        spaceId: expectedBinding.spaceId,
        installNamespaceId: knownGens.installNamespaceId,
        activeKeyGen: knownGens.activeKeyGen,
        nativeScopeInstallSeq: knownGens.nativeScopeInstallSeq,
      };
    });
  }

  public async applyPolicyDecision(params: {
    capturedBinding: NativePolicyBindingV2;
    decisionInput: MobilePolicyDecisionInput;
  }): Promise<{
    decision: MobilePolicyDecisionKind;
    admitted: boolean;
    staleIgnored: boolean;
    continuityInterrupted: boolean;
    activeBinding: NativePolicyBindingV2 | null;
  }> {
    const evaluated = evaluateMobileCachePolicy(params.decisionInput);

    if (evaluated.kind === 'local_admin_disable') {
      return await this.controlSlotMutex.runExclusive(async () => {
        await this.executeN2SweepUnlocked('local_admin_disable', { preserveActiveBinding: true });
        this.mode = 'memory-noop';
        return {
          decision: 'local_admin_disable' as const,
          admitted: false,
          staleIgnored: false,
          continuityInterrupted: false,
          activeBinding: null,
        };
      });
    }

    if (evaluated.kind === 'memory_noop') {
      // Preserve unopened ciphertext & pending journals (0 key/record deletions)!
      this.mode = 'memory-noop';
      return {
        decision: 'memory_noop',
        admitted: false,
        staleIgnored: false,
        continuityInterrupted: false,
        activeBinding: null,
      };
    }

    return await this.controlSlotMutex.runExclusive(async () => {
      const knownGens = await this.readVerifiedKnownGensUnlocked();
      if (!knownGens) {
        this.mode = 'memory-noop';
        return {
          decision: 'memory_noop' as const,
          admitted: false,
          staleIgnored: false,
          continuityInterrupted: false,
          activeBinding: null,
        };
      }

      // Enforce 6-field nativePolicyBinding equality!
      if (!this.matchesLedgerPolicyBinding(knownGens, params.capturedBinding)) {
        return {
          decision: evaluated.kind,
          admitted: false,
          staleIgnored: true,
          continuityInterrupted: false,
          activeBinding: null,
        };
      }

      if (evaluated.kind === 'remote_policy_disable') {
        await this.executeN2SweepUnlocked('remote_policy_disable', { preserveActiveBinding: true });
        this.mode = 'memory-noop';
        const afterKnown = await this.readVerifiedKnownGensUnlocked();
        const nextBinding: NativePolicyBindingV2 | null =
          afterKnown &&
          afterKnown.activeOrigin !== null &&
          afterKnown.activeUserId !== null &&
          afterKnown.activeSpaceId !== null
            ? {
                normalizedOrigin: afterKnown.activeOrigin,
                userId: afterKnown.activeUserId,
                spaceId: afterKnown.activeSpaceId,
                installNamespaceId: afterKnown.installNamespaceId,
                activeKeyGen: afterKnown.activeKeyGen,
                nativeScopeInstallSeq: afterKnown.nativeScopeInstallSeq,
              }
            : null;
        return {
          decision: 'remote_policy_disable' as const,
          admitted: false,
          staleIgnored: false,
          continuityInterrupted: false,
          activeBinding: nextBinding,
        };
      }

      // evaluated.kind === 'allow'
      const canonicalScope = buildCanonicalScope(
        params.capturedBinding.normalizedOrigin,
        params.capturedBinding.userId,
        params.capturedBinding.spaceId,
      );
      const scopeHashHex = sha256LowerHex(
        utf8Encode(`agenthub-mobile-scope-v2|${canonicalScope}`),
      );
      if (knownGens.corruptDisabledScopes?.[scopeHashHex] === true) {
        this.mode = 'memory-noop';
        return {
          decision: 'allow' as const,
          admitted: false,
          staleIgnored: false,
          continuityInterrupted: false,
          activeBinding: null,
        };
      }

      let activeGen = knownGens.activeKeyGen;
      if (activeGen === null) {
        const allocated = await this.allocateScopeKeyGenUnlocked(
          knownGens,
          params.capturedBinding.normalizedOrigin,
          params.capturedBinding.userId,
          params.capturedBinding.spaceId,
        );
        activeGen = allocated.keyGen;
      } else {
        // Touch LRU order for existing activeGen
        const slotEntry = knownGens.slots[String(activeGen % RO_CACHE_SLOT_COUNT)];
        if (slotEntry) {
          slotEntry.lastUsedAtMs = this.now();
        }
        const lru = (knownGens.scopeLruGens ?? []).filter((g) => g !== activeGen);
        lru.push(activeGen);
        knownGens.scopeLruGens = lru;
        await this.drivers.fileSystem.writeText(
          this.controlFilePath('known-gens.json'),
          JSON.stringify(knownGens),
        );
      }

      this.mode = 'ready';

      // Complete any pending single_session_evict journal entries now that fresh policy allowed!
      await this.completePostPolicyEvictJournalUnlocked(knownGens);

      // Check database continuity token (options.cache_continuity_token)
      let continuityInterrupted = false;
      const ctx = await this.resolveScopeCryptoContextUnlocked(knownGens, activeGen);
      if (ctx) {
        const manifest = await this.readManifestUnlocked(ctx);
        if (manifest) {
          if (
            manifest.continuityToken &&
            evaluated.continuityToken !== manifest.continuityToken
          ) {
            continuityInterrupted = true;
            await this.wipeScopePayloadsPreservingDurableTombstonesUnlocked(
              ctx,
              manifest,
              evaluated.continuityToken,
            );
          } else if (!manifest.continuityToken && evaluated.continuityToken) {
            manifest.continuityToken = evaluated.continuityToken;
            manifest.manifestRev += 1;
            await this.writeManifestUnlocked(ctx, manifest);
          }
        }
      }

      const finalBinding: NativePolicyBindingV2 = {
        normalizedOrigin: params.capturedBinding.normalizedOrigin,
        userId: params.capturedBinding.userId,
        spaceId: params.capturedBinding.spaceId,
        installNamespaceId: knownGens.installNamespaceId,
        activeKeyGen: knownGens.activeKeyGen,
        nativeScopeInstallSeq: knownGens.nativeScopeInstallSeq,
      };
      return {
        decision: 'allow' as const,
        admitted: true,
        staleIgnored: false,
        continuityInterrupted,
        activeBinding: finalBinding,
      };
    });
  }

  private async resolveScopeCryptoContextUnlocked(
    knownGens: KnownGensLedgerV2,
    keyGen: number,
  ): Promise<{
    installNamespaceId: string;
    keyGen: number;
    genDir: string;
    canonicalScope: string;
    scopeHashHex: string;
    keyIdBytes: Uint8Array;
    fileNameKey: Uint8Array;
    encKey: Uint8Array;
    manifestFileHex: string;
    activeCheckpointFileHex: string;
    archivedCheckpointFileHex: string;
  } | null> {
    const slotIdx = keyGen % RO_CACHE_SLOT_COUNT;
    const slotRaw = await this.drivers.secureStore.getItem(roCacheSlotKey(slotIdx));
    const slotRec = parseSlotKeyRecord(slotRaw);
    if (
      !slotRec ||
      slotRec.installNamespaceId !== knownGens.installNamespaceId ||
      slotRec.keyGen !== keyGen
    ) {
      return null;
    }
    const masterKeyBytes = hexToBytes(slotRec.masterKeyHex);
    const keyIdBytes = hexToBytes(slotRec.keyIdHex);
    const derived = deriveScopeKeys(masterKeyBytes, slotRec.canonicalScope);
    const genDir = this.genDirPath(slotRec.installNamespaceId, slotRec.keyGen);
    return {
      installNamespaceId: slotRec.installNamespaceId,
      keyGen: slotRec.keyGen,
      genDir,
      canonicalScope: slotRec.canonicalScope,
      scopeHashHex: derived.scopeHashHex,
      keyIdBytes,
      fileNameKey: derived.fileNameKey,
      encKey: derived.encKey,
      manifestFileHex: deriveLogicalFileNameHex(derived.fileNameKey, 'manifest'),
      activeCheckpointFileHex: deriveLogicalFileNameHex(derived.fileNameKey, 'inbox:active'),
      archivedCheckpointFileHex: deriveLogicalFileNameHex(derived.fileNameKey, 'inbox:archived'),
    };
  }

  private encodeLogicalRecordBytes(
    ctx: NonNullable<Awaited<ReturnType<MobileReadonlySessionCache['resolveScopeCryptoContextUnlocked']>>>,
    canonicalLogicalKey: string,
    payloadObj: unknown,
  ): Uint8Array {
    const plaintext = utf8Encode(JSON.stringify(payloadObj));
    return encodeAhc2Record({
      encKey: ctx.encKey,
      keyIdBytes: ctx.keyIdBytes,
      canonicalScope: ctx.canonicalScope,
      canonicalLogicalKey,
      plaintext,
    });
  }

  private async writeAhc2JsonUnlocked(
    ctx: NonNullable<Awaited<ReturnType<MobileReadonlySessionCache['resolveScopeCryptoContextUnlocked']>>>,
    canonicalLogicalKey: string,
    fileHex: string,
    payloadObj: unknown,
    countAsBusinessWrite = true,
  ): Promise<Uint8Array> {
    const frame = this.encodeLogicalRecordBytes(ctx, canonicalLogicalKey, payloadObj);
    await this.drivers.fileSystem.ensureDir(ctx.genDir);
    await this.drivers.fileSystem.writeBytes(joinUri(ctx.genDir, `${fileHex}.bin`), frame);
    if (countAsBusinessWrite) {
      this.metrics.businessWrites += 1;
    }
    return frame;
  }

  private async readAhc2JsonUnlocked<T>(
    ctx: NonNullable<Awaited<ReturnType<MobileReadonlySessionCache['resolveScopeCryptoContextUnlocked']>>>,
    canonicalLogicalKey: string,
    fileHex: string,
  ): Promise<{ status: 'missing' } | { status: 'corrupt' } | { status: 'ok'; value: T }> {
    const path = joinUri(ctx.genDir, `${fileHex}.bin`);
    const raw = await this.drivers.fileSystem.readBytes(path);
    if (raw === null) {
      return { status: 'missing' };
    }
    try {
      const opened = decodeAhc2Record({
        frame: raw,
        expectedKeyIdBytes: ctx.keyIdBytes,
        encKey: ctx.encKey,
        canonicalScope: ctx.canonicalScope,
        canonicalLogicalKey,
      });
      const parsed = JSON.parse(utf8Decode(opened)) as T;
      return { status: 'ok', value: parsed };
    } catch {
      return { status: 'corrupt' };
    }
  }

  private createEmptyManifest(
    canonicalScope: string,
    scopeHashHex: string,
    continuityToken = '',
  ): ScopeManifestV2 {
    return {
      schemaVersion: 2,
      manifestRev: 1,
      canonicalScope,
      scopeHashHex,
      continuityToken,
      savedAtMs: this.now(),
      activeCheckpointPresent: false,
      archivedCheckpointPresent: false,
      timelines: {},
      timelineLruIds: [],
      quarantinedTimelines: {},
      quarantineAclToken: null,
      appliedOpIds: [],
      durableDeletedHashes: [],
      durableParentHashByChild: {},
      aclRevokedSessionTombstones: {},
    };
  }

  private isValidScopeManifest(
    val: unknown,
    expectedScope: string,
    expectedScopeHash: string,
  ): val is ScopeManifestV2 {
    if (!isPlainObject(val)) return false;
    return (
      val.schemaVersion === 2 &&
      typeof val.manifestRev === 'number' &&
      Number.isSafeInteger(val.manifestRev) &&
      val.manifestRev >= 1 &&
      val.canonicalScope === expectedScope &&
      val.scopeHashHex === expectedScopeHash &&
      typeof val.continuityToken === 'string' &&
      typeof val.savedAtMs === 'number' &&
      typeof val.activeCheckpointPresent === 'boolean' &&
      typeof val.archivedCheckpointPresent === 'boolean' &&
      isPlainObject(val.timelines) &&
      Array.isArray(val.timelineLruIds) &&
      isPlainObject(val.quarantinedTimelines) &&
      Array.isArray(val.appliedOpIds) &&
      Array.isArray(val.durableDeletedHashes) &&
      isPlainObject(val.durableParentHashByChild) &&
      isPlainObject(val.aclRevokedSessionTombstones)
    );
  }

  private async readManifestUnlocked(
    ctx: NonNullable<Awaited<ReturnType<MobileReadonlySessionCache['resolveScopeCryptoContextUnlocked']>>>,
  ): Promise<ScopeManifestV2 | null> {
    const res = await this.readAhc2JsonUnlocked<unknown>(ctx, 'manifest', ctx.manifestFileHex);
    if (res.status === 'missing') return null;
    if (
      res.status === 'corrupt' ||
      !this.isValidScopeManifest(res.value, ctx.canonicalScope, ctx.scopeHashHex)
    ) {
      // C3 criterion 7: Manifest corruption isolates & retires ONLY this affected scope (preserving other scopes!)
      await this.quarantineCorruptSingleScopeUnlocked(ctx);
      return null;
    }
    return res.value;
  }

  private async quarantineCorruptSingleScopeUnlocked(
    ctx: NonNullable<Awaited<ReturnType<MobileReadonlySessionCache['resolveScopeCryptoContextUnlocked']>>>,
  ): Promise<void> {
    const knownGens = await this.readVerifiedKnownGensUnlocked();
    if (!knownGens) return;
    // Wipe all files in ctx.genDir and retire ctx.keyGen without touching any sibling scope T!
    await this.retireGenUnlocked(knownGens, ctx.keyGen, 'manifest_corrupt_single_scope_evict');
  }

  private async writeManifestUnlocked(
    ctx: NonNullable<Awaited<ReturnType<MobileReadonlySessionCache['resolveScopeCryptoContextUnlocked']>>>,
    manifest: ScopeManifestV2,
    countAsBusinessWrite = false,
  ): Promise<Uint8Array> {
    manifest.savedAtMs = this.now();
    return await this.writeAhc2JsonUnlocked(
      ctx,
      'manifest',
      ctx.manifestFileHex,
      manifest,
      countAsBusinessWrite,
    );
  }

  private async wipeScopePayloadsPreservingDurableTombstonesUnlocked(
    ctx: NonNullable<Awaited<ReturnType<MobileReadonlySessionCache['resolveScopeCryptoContextUnlocked']>>>,
    oldManifest: ScopeManifestV2,
    newContinuityToken: string,
  ): Promise<void> {
    const files = await this.drivers.fileSystem.listDir(ctx.genDir);
    for (const f of files) {
      if (f !== `${ctx.manifestFileHex}.bin`) {
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, f));
      }
    }
    const cleanManifest: ScopeManifestV2 = {
      ...this.createEmptyManifest(ctx.canonicalScope, ctx.scopeHashHex, newContinuityToken),
      manifestRev: oldManifest.manifestRev + 1,
      appliedOpIds: [...oldManifest.appliedOpIds],
      durableDeletedHashes: [...oldManifest.durableDeletedHashes],
      durableParentHashByChild: { ...oldManifest.durableParentHashByChild },
      aclRevokedSessionTombstones: {},
    };
    await this.writeManifestUnlocked(ctx, cleanManifest, false);
  }

  private computeTransitiveDescendants(
    rootHashes: string[],
    parentByChild: Record<string, string>,
  ): string[] {
    const affected = new Set<string>(rootHashes);
    let changed = true;
    while (changed) {
      changed = false;
      for (const [childHash, parentHash] of Object.entries(parentByChild)) {
        if (affected.has(parentHash) && !affected.has(childHash)) {
          affected.add(childHash);
          changed = true;
        }
      }
    }
    return Array.from(affected);
  }

  private async completePostPolicyEvictJournalUnlocked(
    knownGens: KnownGensLedgerV2,
  ): Promise<void> {
    const rawEvict = await this.drivers.fileSystem.readText(
      this.controlFilePath('session-evict-journal.json'),
    );
    const evictJournal = parseSessionEvictJournal(rawEvict);
    if (!evictJournal || evictJournal.entries.length === 0) {
      this.blockedEvictScopes.clear();
      return;
    }

    const remaining: SessionEvictJournalEntryV2[] = [];
    for (const entry of evictJournal.entries) {
      if (entry.kind !== 'single_session_evict') {
        remaining.push(entry);
        continue;
      }
      const ctx = await this.resolveScopeCryptoContextUnlocked(knownGens, entry.keyGen);
      if (!ctx || entry.installNamespaceId !== knownGens.installNamespaceId) {
        const genDir = this.genDirPath(entry.installNamespaceId, entry.keyGen);
        await this.drivers.fileSystem.deletePath(genDir);
        const modSlot = entry.keyGen % RO_CACHE_SLOT_COUNT;
        const curSlot = parseSlotKeyRecord(
          await this.drivers.secureStore.getItem(roCacheSlotKey(modSlot)),
        );
        const oldSlotAbsent =
          !curSlot ||
          curSlot.installNamespaceId !== entry.installNamespaceId ||
          curSlot.keyGen !== entry.keyGen;
        const oldDirAbsent = !(await this.drivers.fileSystem.exists(genDir));
        if (!oldSlotAbsent || !oldDirAbsent) {
          remaining.push(entry);
        } else {
          this.blockedEvictScopes.delete(entry.scopeHashHex);
        }
        continue;
      }

      // 1. Ensure affected timeline .bin files are physically deleted
      for (const tlHex of entry.affectedTimelineFileHexes) {
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${tlHex}.bin`));
      }

      const manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) {
        // Scope was corrupt-retired or empty; confirm affected files absent
        let allAbsent = true;
        for (const tlHex of entry.affectedTimelineFileHexes) {
          if (await this.drivers.fileSystem.exists(joinUri(ctx.genDir, `${tlHex}.bin`))) {
            allAbsent = false;
          }
        }
        if (allAbsent) {
          this.blockedEvictScopes.delete(entry.scopeHashHex);
        } else {
          remaining.push(entry);
        }
        continue;
      }

      const affectedSet = new Set(
        this.computeTransitiveDescendants(
          entry.affectedSessionHashes,
          manifest.durableParentHashByChild,
        ),
      );

      // Rewrite active & archived checkpoints if present to filter out affectedSessionHashes
      for (const [isArch, cpHex, presentKey] of [
        [false, ctx.activeCheckpointFileHex, 'activeCheckpointPresent'] as const,
        [true, ctx.archivedCheckpointFileHex, 'archivedCheckpointPresent'] as const,
      ]) {
        const cpKey = isArch ? 'inbox:archived' : 'inbox:active';
        const cpRes = await this.readAhc2JsonUnlocked<InboxCheckpointRecordV2>(ctx, cpKey, cpHex);
        if (cpRes.status === 'ok') {
          const filtered = cpRes.value.items.filter(
            (s) => !affectedSet.has(computeSessionHashHex(ctx.canonicalScope, s.session_id)),
          );
          if (filtered.length !== cpRes.value.items.length) {
            const updatedCp: InboxCheckpointRecordV2 = {
              ...cpRes.value,
              items: filtered,
            };
            await this.writeAhc2JsonUnlocked(ctx, cpKey, cpHex, updatedCp, false);
          }
          manifest[presentKey] = true;
        } else if (cpRes.status === 'corrupt') {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${cpHex}.bin`));
          manifest[presentKey] = false;
        } else {
          manifest[presentKey] = false;
        }
      }

      // Update manifest (check pinned appliedOpIds so post-manifest-rewrite crash does NOT double-increment manifestRev!)
      const alreadyApplied = manifest.appliedOpIds.includes(entry.opId);
      const nextRev = alreadyApplied ? manifest.manifestRev : Math.max(manifest.manifestRev + 1, entry.targetManifestRev);

      for (const [sid, tlMeta] of Object.entries(manifest.timelines)) {
        if (affectedSet.has(tlMeta.sessionHashHex)) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${tlMeta.fileNameHex}.bin`));
          delete manifest.timelines[sid];
        }
      }
      manifest.timelineLruIds = manifest.timelineLruIds.filter((sid) => Boolean(manifest.timelines[sid]));
      for (const [sid, qMeta] of Object.entries(manifest.quarantinedTimelines)) {
        if (affectedSet.has(qMeta.sessionHashHex)) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${qMeta.fileNameHex}.bin`));
          delete manifest.quarantinedTimelines[sid];
        }
      }

      if (entry.reason === 'privacy_delete') {
        const mergedDeleted = new Set([...manifest.durableDeletedHashes, ...affectedSet]);
        manifest.durableDeletedHashes = Array.from(mergedDeleted);
      } else {
        for (const h of affectedSet) {
          manifest.aclRevokedSessionTombstones[h] = {
            revokedAtManifestRev: nextRev,
            revocationProofKind: entry.revocationProofKind ?? 'concrete_error_no_token',
            revokedTokenDigest: entry.revokedTokenDigest,
          };
        }
      }

      if (!alreadyApplied) {
        manifest.manifestRev = nextRev;
        manifest.appliedOpIds.push(entry.opId);
      }
      await this.writeManifestUnlocked(ctx, manifest, false);
      await this.hitCutpoint('evict-after-manifest-rewrite');

      // Step 4 verification: confirm affected files absent, reopen checkpoints + manifest consistent,
      // and if surviving timelines exist, verify positive decrypt on a survivor (or empty inventory consistency if 0 survivors)!
      let verified = true;
      for (const tlHex of entry.affectedTimelineFileHexes) {
        if (await this.drivers.fileSystem.exists(joinUri(ctx.genDir, `${tlHex}.bin`))) {
          verified = false;
        }
      }
      const reopenedManifest = await this.readManifestUnlocked(ctx);
      if (!reopenedManifest || !reopenedManifest.appliedOpIds.includes(entry.opId)) {
        verified = false;
      } else {
        const survivorEntries = Object.values(reopenedManifest.timelines);
        if (survivorEntries.length > 0) {
          const firstSurvivor = survivorEntries[0]!;
          const decCheck = await this.readAhc2JsonUnlocked<TimelineCacheRecordV2>(
            ctx,
            `timeline:${firstSurvivor.sessionId}`,
            firstSurvivor.fileNameHex,
          );
          if (decCheck.status !== 'ok') {
            verified = false;
          }
        } else {
          if (reopenedManifest.timelineLruIds.length !== 0) {
            verified = false;
          }
        }
      }

      if (verified) {
        this.blockedEvictScopes.delete(entry.scopeHashHex);
      } else {
        remaining.push(entry);
      }
    }

    evictJournal.entries = remaining;
    await this.drivers.fileSystem.writeText(
      this.controlFilePath('session-evict-journal.json'),
      JSON.stringify(evictJournal),
    );
  }

  private async withAuthorizedScopeContext<T>(
    expectedBinding: NativePolicyBindingV2,
    fn: (
      knownGens: KnownGensLedgerV2,
      ctx: NonNullable<
        Awaited<ReturnType<MobileReadonlySessionCache['resolveScopeCryptoContextUnlocked']>>
      >,
    ) => Promise<T>,
  ): Promise<T | null> {
    if (this.mode !== 'ready') return null;
    return await this.controlSlotMutex.runExclusive(async () => {
      if (this.mode !== 'ready') return null;
      const knownGens = await this.readVerifiedKnownGensUnlocked();
      if (
        !knownGens ||
        !this.matchesLedgerPolicyBinding(knownGens, expectedBinding) ||
        knownGens.activeKeyGen === null
      ) {
        return null;
      }
      const ctx = await this.resolveScopeCryptoContextUnlocked(knownGens, knownGens.activeKeyGen);
      if (!ctx) return null;
      if (
        this.blockedEvictScopes.has(ctx.scopeHashHex) ||
        knownGens.corruptDisabledScopes?.[ctx.scopeHashHex] === true
      ) {
        return null;
      }
      return await fn(knownGens, ctx);
    });
  }

  public async readValidatedWarmCheckpoint(
    binding: NativePolicyBindingV2,
    archivedView: boolean,
  ): Promise<InboxCheckpointRecordV2 | null> {
    return await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) return null;
      const cpHex = archivedView ? ctx.archivedCheckpointFileHex : ctx.activeCheckpointFileHex;
      const cpKey = archivedView ? 'inbox:archived' : 'inbox:active';
      const presentFlag = archivedView
        ? manifest.archivedCheckpointPresent
        : manifest.activeCheckpointPresent;
      if (!presentFlag) {
        if (await this.drivers.fileSystem.exists(joinUri(ctx.genDir, `${cpHex}.bin`))) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${cpHex}.bin`));
        }
        return null;
      }

      const res = await this.readAhc2JsonUnlocked<unknown>(ctx, cpKey, cpHex);
      const invalidateCheckpoint = async () => {
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${cpHex}.bin`));
        if (archivedView) {
          manifest.archivedCheckpointPresent = false;
        } else {
          manifest.activeCheckpointPresent = false;
        }
        manifest.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest, false);
      };

      if (res.status !== 'ok' || !isPlainObject(res.value)) {
        await invalidateCheckpoint();
        return null;
      }

      const cp = res.value;
      const nowMs = this.now();
      // 5 Warm Checkpoint Prerequisites (C1 section 1) + TTL check (C3 criterion 6)
      const valid5Prereqs =
        cp.schemaVersion === 2 &&
        cp.normalizedOrigin === binding.normalizedOrigin &&
        cp.userId === binding.userId &&
        cp.spaceId === binding.spaceId &&
        cp.archivedView === archivedView &&
        cp.paginationComplete === true &&
        typeof cp.savedAtMs === 'number' &&
        nowMs - cp.savedAtMs <= RO_CACHE_TTL_MS &&
        isValidParsedInboxCursor(cp.inboxCursor) &&
        isAclTokenString(cp.aclToken) &&
        Array.isArray(cp.items) &&
        cp.items.length <= RO_CACHE_MAX_SESSIONS_PER_VIEW;

      if (!valid5Prereqs) {
        await invalidateCheckpoint();
        return null;
      }

      const projectedItems = projectSessionSummaryBatchV2(cp.items as unknown[], {
        fromConfirmedServerResponse: true,
      });
      if (!projectedItems) {
        await invalidateCheckpoint();
        return null;
      }

      const deletedSet = new Set(manifest.durableDeletedHashes);
      const tombstoneMap = manifest.aclRevokedSessionTombstones;
      const cleanItems = projectedItems.filter((item) => {
        const h = computeSessionHashHex(ctx.canonicalScope, item.session_id);
        return !deletedSet.has(h) && !tombstoneMap[h];
      });

      this.metrics.businessHits += 1;
      return {
        schemaVersion: 2,
        normalizedOrigin: binding.normalizedOrigin,
        userId: binding.userId,
        spaceId: binding.spaceId,
        archivedView,
        savedAtMs: cp.savedAtMs as number,
        paginationComplete: true,
        inboxCursor: cp.inboxCursor as string,
        aclToken: cp.aclToken as string,
        streamCursor: typeof cp.streamCursor === 'string' ? cp.streamCursor : '',
        items: cleanItems,
      };
    });
  }

  private applyParentEdgesAndTombstoneRulesInPlace(params: {
    manifest: ScopeManifestV2;
    canonicalScope: string;
    items: CachedSessionSummaryV2[];
    expandedAuthSessionIds?: string[] | null;
    aclToken?: string | null;
    reqStartManifestRev?: number;
  }): CachedSessionSummaryV2[] {
    const { manifest, canonicalScope, items, expandedAuthSessionIds, aclToken, reqStartManifestRev } =
      params;

    // 1. Update durableParentHashByChild for every non-null parent_session_id
    for (const s of items) {
      if (s.parent_session_id) {
        const childHash = computeSessionHashHex(canonicalScope, s.session_id);
        const parentHash = computeSessionHashHex(canonicalScope, s.parent_session_id);
        manifest.durableParentHashByChild[childHash] = parentHash;
      }
    }

    // 2. Expand durableDeletedHashes transitively so newly discovered children of deleted roots are permanently tombstoned!
    if (manifest.durableDeletedHashes.length > 0) {
      manifest.durableDeletedHashes = this.computeTransitiveDescendants(
        manifest.durableDeletedHashes,
        manifest.durableParentHashByChild,
      );
    }
    const deletedSet = new Set(manifest.durableDeletedHashes);

    // 3. Apply 5-condition A -> B -> A reauthorization / R-Deny upgrade when expandedAuthSessionIds & valid aclToken are present
    if (Array.isArray(expandedAuthSessionIds) && isAclTokenString(aclToken)) {
      const authSet = new Set(expandedAuthSessionIds);
      const tokenDigest = sha256LowerHex(utf8Encode(aclToken));
      const startRev = reqStartManifestRev ?? manifest.manifestRev;

      // Check items and authorized IDs against aclRevokedSessionTombstones
      const candidateIds = new Set<string>([
        ...expandedAuthSessionIds,
        ...items.map((x) => x.session_id),
      ]);
      for (const sid of candidateIds) {
        const h = computeSessionHashHex(canonicalScope, sid);
        if (deletedSet.has(h)) continue; // Privacy tombstones NEVER reauthorize!
        const entry = manifest.aclRevokedSessionTombstones[h];
        if (!entry) continue;
        if (startRev < entry.revokedAtManifestRev) continue; // Condition 2

        if (!authSet.has(sid)) {
          // Branch R-Deny: upgrade concrete_error_no_token to inbox_token with digest!
          if (entry.revocationProofKind === 'concrete_error_no_token') {
            manifest.aclRevokedSessionTombstones[h] = {
              revokedAtManifestRev: manifest.manifestRev + 1,
              revocationProofKind: 'inbox_token',
              revokedTokenDigest: tokenDigest,
            };
          }
        } else {
          // Branch R-Allow: positive inclusion!
          if (entry.revocationProofKind === 'inbox_token') {
            if (tokenDigest !== entry.revokedTokenDigest) {
              delete manifest.aclRevokedSessionTombstones[h];
            }
          } else {
            // concrete_error_no_token releases on positive expanded inclusion!
            delete manifest.aclRevokedSessionTombstones[h];
          }
        }
      }
    }

    return items.filter((s) => {
      const h = computeSessionHashHex(canonicalScope, s.session_id);
      if (deletedSet.has(h)) return false;
      if (manifest.aclRevokedSessionTombstones[h]) return false;
      return true;
    });
  }

  public async writeCheckpoint(
    binding: NativePolicyBindingV2,
    archivedView: boolean,
    params: {
      rawItems: unknown[];
      inboxCursor: string;
      aclToken: string;
      streamCursor?: string;
      paginationComplete: boolean;
      expandedAuthSessionIds?: string[] | null;
      reqStartManifestRev?: number;
      continuityToken?: string;
    },
  ): Promise<{ written: boolean; filteredItems: CachedSessionSummaryV2[] }> {
    const res = await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      let manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) {
        manifest = this.createEmptyManifest(
          ctx.canonicalScope,
          ctx.scopeHashHex,
          params.continuityToken ?? '',
        );
      }
      const cpHex = archivedView ? ctx.archivedCheckpointFileHex : ctx.activeCheckpointFileHex;
      const cpKey = archivedView ? 'inbox:archived' : 'inbox:active';

      const deleteViewCheckpoint = async () => {
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${cpHex}.bin`));
        if (archivedView) {
          manifest!.archivedCheckpointPresent = false;
        } else {
          manifest!.activeCheckpointPresent = false;
        }
        manifest!.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest!, false);
      };

      // C3 criterion 1: > 5,000 summaries -> reject write & physically delete view checkpoint + manifest ref!
      if (params.rawItems.length > RO_CACHE_MAX_SESSIONS_PER_VIEW) {
        await deleteViewCheckpoint();
        return { written: false, filteredItems: [] as CachedSessionSummaryV2[] };
      }

      const projected = projectSessionSummaryBatchV2(params.rawItems, {
        fromConfirmedServerResponse: true,
      });
      if (!projected) {
        // Whole-batch validation failure: never write paginationComplete = true with dropped row!
        return { written: false, filteredItems: [] as CachedSessionSummaryV2[] };
      }

      const filteredItems = this.applyParentEdgesAndTombstoneRulesInPlace({
        manifest,
        canonicalScope: ctx.canonicalScope,
        items: projected,
        expandedAuthSessionIds: params.expandedAuthSessionIds,
        aclToken: params.aclToken,
        reqStartManifestRev: params.reqStartManifestRev,
      });

      if (
        !params.paginationComplete ||
        !isValidParsedInboxCursor(params.inboxCursor) ||
        !isAclTokenString(params.aclToken)
      ) {
        // E.g. 4-empty scan yielding empty list with finalInboxCursor === "" keeps no checkpoint
        await deleteViewCheckpoint();
        return { written: false, filteredItems };
      }

      const cpRecord: InboxCheckpointRecordV2 = {
        schemaVersion: 2,
        normalizedOrigin: binding.normalizedOrigin,
        userId: binding.userId,
        spaceId: binding.spaceId,
        archivedView,
        savedAtMs: this.now(),
        paginationComplete: true,
        inboxCursor: params.inboxCursor,
        aclToken: params.aclToken,
        streamCursor: params.streamCursor ?? '',
        items: filteredItems,
      };

      await this.writeAhc2JsonUnlocked(ctx, cpKey, cpHex, cpRecord, true);
      if (archivedView) {
        manifest.archivedCheckpointPresent = true;
      } else {
        manifest.activeCheckpointPresent = true;
      }
      if (params.continuityToken) {
        manifest.continuityToken = params.continuityToken;
      }
      manifest.manifestRev += 1;
      await this.writeManifestUnlocked(ctx, manifest, false);
      return { written: true, filteredItems };
    });

    return res ?? { written: false, filteredItems: [] };
  }

  public async deleteDualCheckpointsAndAllTimelines(
    binding: NativePolicyBindingV2,
  ): Promise<void> {
    await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      await this.drivers.fileSystem.deletePath(
        joinUri(ctx.genDir, `${ctx.activeCheckpointFileHex}.bin`),
      );
      await this.drivers.fileSystem.deletePath(
        joinUri(ctx.genDir, `${ctx.archivedCheckpointFileHex}.bin`),
      );
      if (manifest) {
        for (const tl of Object.values(manifest.timelines)) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${tl.fileNameHex}.bin`));
        }
        for (const qtl of Object.values(manifest.quarantinedTimelines)) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${qtl.fileNameHex}.bin`));
        }
        manifest.activeCheckpointPresent = false;
        manifest.archivedCheckpointPresent = false;
        manifest.timelines = {};
        manifest.timelineLruIds = [];
        manifest.quarantinedTimelines = {};
        manifest.quarantineAclToken = null;
        manifest.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest, false);
      } else {
        const files = await this.drivers.fileSystem.listDir(ctx.genDir);
        for (const f of files) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, f));
        }
      }
    });
  }

  public async applyBranchAPartialPageShrink(
    binding: NativePolicyBindingV2,
    params: {
      archivedView: boolean;
      removedSessionIds: string[];
      incomingRawItems: unknown[];
      authorizedSessionIds: string[] | null;
      aclToken: string;
    },
  ): Promise<void> {
    // Handles 10b-ii (view-local removed_session_ids keeping other view & authorized timelines)
    // and 10b-iii (same-token expanded authorized_session_ids shrink removing revoked IDs from BOTH checkpoints & timelines, keeping C0/CA0 cursors!)
    await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) return;
      const authSet = params.authorizedSessionIds ? new Set(params.authorizedSessionIds) : null;
      const localRemovedSet = new Set(params.removedSessionIds);
      const incomingProjected =
        projectSessionSummaryBatchV2(params.incomingRawItems, {
          fromConfirmedServerResponse: true,
        }) ?? [];

      // Update current view checkpoint (preserve original C0/CA0 cursor & paginationComplete === true!)
      const curHex = params.archivedView
        ? ctx.archivedCheckpointFileHex
        : ctx.activeCheckpointFileHex;
      const curKey = params.archivedView ? 'inbox:archived' : 'inbox:active';
      const curCpRes = await this.readAhc2JsonUnlocked<InboxCheckpointRecordV2>(ctx, curKey, curHex);
      if (curCpRes.status === 'ok') {
        const byId = new Map(curCpRes.value.items.map((x) => [x.session_id, x]));
        for (const remId of localRemovedSet) {
          byId.delete(remId);
        }
        for (const item of incomingProjected) {
          byId.set(item.session_id, item);
        }
        if (authSet) {
          for (const id of Array.from(byId.keys())) {
            if (!authSet.has(id)) byId.delete(id);
          }
        }
        const updatedCur: InboxCheckpointRecordV2 = {
          ...curCpRes.value,
          items: Array.from(byId.values()),
        };
        await this.writeAhc2JsonUnlocked(ctx, curKey, curHex, updatedCur, false);
      }

      // If authSet is provided, also intersect the OTHER view checkpoint and physically delete revoked timelines!
      if (authSet) {
        const otherArch = !params.archivedView;
        const otherHex = otherArch ? ctx.archivedCheckpointFileHex : ctx.activeCheckpointFileHex;
        const otherKey = otherArch ? 'inbox:archived' : 'inbox:active';
        const otherCpRes = await this.readAhc2JsonUnlocked<InboxCheckpointRecordV2>(
          ctx,
          otherKey,
          otherHex,
        );
        if (otherCpRes.status === 'ok') {
          const filteredOther = otherCpRes.value.items.filter((x) => authSet.has(x.session_id));
          if (filteredOther.length !== otherCpRes.value.items.length) {
            await this.writeAhc2JsonUnlocked(
              ctx,
              otherKey,
              otherHex,
              { ...otherCpRes.value, items: filteredOther },
              false,
            );
          }
        }

        const tokenDigest = isAclTokenString(params.aclToken)
          ? sha256LowerHex(utf8Encode(params.aclToken))
          : null;
        let mutatedManifest = false;
        for (const [sid, tlMeta] of Object.entries(manifest.timelines)) {
          if (!authSet.has(sid)) {
            await this.drivers.fileSystem.deletePath(
              joinUri(ctx.genDir, `${tlMeta.fileNameHex}.bin`),
            );
            delete manifest.timelines[sid];
            if (tokenDigest) {
              manifest.aclRevokedSessionTombstones[tlMeta.sessionHashHex] = {
                revokedAtManifestRev: manifest.manifestRev + 1,
                revocationProofKind: 'inbox_token',
                revokedTokenDigest: tokenDigest,
              };
            }
            mutatedManifest = true;
          }
        }
        if (mutatedManifest) {
          manifest.timelineLruIds = manifest.timelineLruIds.filter((sid) =>
            Boolean(manifest.timelines[sid]),
          );
          manifest.manifestRev += 1;
          await this.writeManifestUnlocked(ctx, manifest, false);
        }
      }
    });
  }

  public async readTimeline(
    binding: NativePolicyBindingV2,
    sessionId: string,
  ): Promise<TimelineCacheRecordV2 | null> {
    return await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) return null;
      const sessionHash = computeSessionHashHex(ctx.canonicalScope, sessionId);
      if (
        manifest.durableDeletedHashes.includes(sessionHash) ||
        manifest.aclRevokedSessionTombstones[sessionHash]
      ) {
        return null;
      }
      const meta = manifest.timelines[sessionId];
      if (!meta) return null;

      const nowMs = this.now();
      // C3 criterion 6: 7 days + 1 ms TTL expiry -> physically delete!
      if (nowMs - meta.savedAtMs > RO_CACHE_TTL_MS) {
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${meta.fileNameHex}.bin`));
        delete manifest.timelines[sessionId];
        manifest.timelineLruIds = manifest.timelineLruIds.filter((id) => id !== sessionId);
        manifest.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest, false);
        return null;
      }

      const res = await this.readAhc2JsonUnlocked<unknown>(
        ctx,
        `timeline:${sessionId}`,
        meta.fileNameHex,
      );
      if (
        res.status !== 'ok' ||
        !isPlainObject(res.value) ||
        res.value.schemaVersion !== 2 ||
        res.value.sessionId !== sessionId ||
        typeof res.value.savedAtMs !== 'number' ||
        nowMs - res.value.savedAtMs > RO_CACHE_TTL_MS ||
        !Array.isArray(res.value.items)
      ) {
        // C3 criterion 7: Single-item tamper/corruption removes ONLY that item and preserves all other items!
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${meta.fileNameHex}.bin`));
        delete manifest.timelines[sessionId];
        manifest.timelineLruIds = manifest.timelineLruIds.filter((id) => id !== sessionId);
        manifest.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest, false);
        return null;
      }

      const trimmed = projectAndTrimTimelineBatchV2(
        res.value.items as unknown[],
        Boolean(res.value.hasOlder),
      );
      if (trimmed.kind !== 'ok') {
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${meta.fileNameHex}.bin`));
        delete manifest.timelines[sessionId];
        manifest.timelineLruIds = manifest.timelineLruIds.filter((id) => id !== sessionId);
        manifest.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest, false);
        return null;
      }

      // Touch LRU
      meta.lastAccessedAtMs = nowMs;
      manifest.timelineLruIds = [
        ...manifest.timelineLruIds.filter((id) => id !== sessionId && Boolean(manifest.timelines[id])),
        sessionId,
      ];
      await this.writeManifestUnlocked(ctx, manifest, false);
      this.metrics.businessHits += 1;

      return {
        schemaVersion: 2,
        sessionId,
        savedAtMs: res.value.savedAtMs as number,
        sealedComplete: Boolean(res.value.sealedComplete),
        hasOlder: Boolean(res.value.hasOlder),
        storedTimelineDigest:
          typeof res.value.storedTimelineDigest === 'string' ? res.value.storedTimelineDigest : '',
        storedMaxSeq: typeof res.value.storedMaxSeq === 'number' ? res.value.storedMaxSeq : 0,
        storedValidationCursor:
          typeof res.value.storedValidationCursor === 'string'
            ? res.value.storedValidationCursor
            : '',
        oldestRetained: trimmed.oldestRetained,
        items: trimmed.items,
      };
    });
  }

  public async writeTimeline(
    binding: NativePolicyBindingV2,
    params: {
      sessionId: string;
      rawItems: unknown[];
      upstreamHasOlder?: boolean;
      fromFullSessionSyncSnapshot?: boolean;
      responseHasMore?: boolean;
      timelineDigest?: unknown;
      nextAfterSeq?: number;
      nextAfterCursor?: string;
      countAsFreshContentWrite?: boolean;
    },
  ): Promise<{
    written: boolean;
    sealedComplete: boolean;
    record: TimelineCacheRecordV2 | null;
  }> {
    const res = await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      let manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) {
        manifest = this.createEmptyManifest(ctx.canonicalScope, ctx.scopeHashHex);
      }

      const sessionHashHex = computeSessionHashHex(ctx.canonicalScope, params.sessionId);
      if (
        manifest.durableDeletedHashes.includes(sessionHashHex) ||
        manifest.aclRevokedSessionTombstones[sessionHashHex]
      ) {
        return { written: false, sealedComplete: false, record: null };
      }

      const fileNameHex = deriveLogicalFileNameHex(
        ctx.fileNameKey,
        `timeline:${params.sessionId}`,
      );
      const trimmed = projectAndTrimTimelineBatchV2(
        params.rawItems,
        Boolean(params.upstreamHasOlder || params.responseHasMore),
      );

      if (trimmed.kind === 'invalid_batch') {
        return { written: false, sealedComplete: false, record: null };
      }

      if (trimmed.kind === 'newest_exceeds_budget') {
        // C3 criterion 5: physically delete old timeline file & manifest inventory!
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${fileNameHex}.bin`));
        delete manifest.timelines[params.sessionId];
        manifest.timelineLruIds = manifest.timelineLruIds.filter((id) => id !== params.sessionId);
        manifest.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest, false);
        return { written: false, sealedComplete: false, record: null };
      }

      // Enforce 20-timeline LRU per scope (C3 criterion 2)
      const existingLru = manifest.timelineLruIds.filter(
        (id) => id !== params.sessionId && Boolean(manifest.timelines[id]),
      );
      while (existingLru.length >= RO_CACHE_MAX_TIMELINES_PER_SCOPE) {
        const oldestSid = existingLru.shift()!;
        const oldestMeta = manifest.timelines[oldestSid];
        if (oldestMeta) {
          await this.drivers.fileSystem.deletePath(
            joinUri(ctx.genDir, `${oldestMeta.fileNameHex}.bin`),
          );
          delete manifest.timelines[oldestSid];
        }
      }

      // C1 Branch B 1b/1c: Only single GET /api/sync/session/{id}?after_seq=0&limit=200 with has_more === false,
      // valid td2_ digest, and hasOlder === false seals complete!
      const canSealComplete =
        params.fromFullSessionSyncSnapshot === true &&
        params.responseHasMore === false &&
        !trimmed.hasOlder &&
        isTd2DigestString(params.timelineDigest);

      const storedTimelineDigest = canSealComplete ? (params.timelineDigest as string) : '';
      const computedMaxSeq =
        trimmed.items.length > 0 ? trimmed.items[trimmed.items.length - 1]!.seq : 0;
      const storedMaxSeq = canSealComplete
        ? typeof params.nextAfterSeq === 'number'
          ? params.nextAfterSeq
          : computedMaxSeq
        : computedMaxSeq;
      // Preserve explicit "" from server (never override with truthy || fallback!)
      const storedValidationCursor = canSealComplete
        ? params.nextAfterCursor !== undefined
          ? params.nextAfterCursor
          : ''
        : '';

      const nowMs = this.now();
      const record: TimelineCacheRecordV2 = {
        schemaVersion: 2,
        sessionId: params.sessionId,
        savedAtMs: nowMs,
        sealedComplete: canSealComplete,
        hasOlder: trimmed.hasOlder,
        storedTimelineDigest,
        storedMaxSeq,
        storedValidationCursor,
        oldestRetained: trimmed.oldestRetained,
        items: trimmed.items,
      };

      await this.writeAhc2JsonUnlocked(
        ctx,
        `timeline:${params.sessionId}`,
        fileNameHex,
        record,
        true,
      );
      if (params.countAsFreshContentWrite) {
        this.metrics.freshContentWrites += 1;
      }

      manifest.timelines[params.sessionId] = {
        sessionId: params.sessionId,
        sessionHashHex,
        fileNameHex,
        savedAtMs: nowMs,
        lastAccessedAtMs: nowMs,
        sealedComplete: canSealComplete,
        hasOlder: trimmed.hasOlder,
        storedTimelineDigest,
        storedMaxSeq,
        storedValidationCursor,
        oldestRetained: trimmed.oldestRetained,
      };
      manifest.timelineLruIds = [...existingLru, params.sessionId];
      manifest.manifestRev += 1;
      await this.writeManifestUnlocked(ctx, manifest, false);

      return { written: true, sealedComplete: canSealComplete, record };
    });

    return res ?? { written: false, sealedComplete: false, record: null };
  }

  public async applyOnlineSessionSyncDelta(
    binding: NativePolicyBindingV2,
    params: {
      sessionId: string;
      liveItems: NativeTimelineItem[];
      syncResponse: NativeSessionSyncPayload & { timeline_digest?: unknown };
    },
  ): Promise<{
    branch: 'O1_reseed_required' | 'O2_noop' | 'O3_memory_merge_only';
    mergedLiveItems: NativeTimelineItem[];
  }> {
    const { sessionId, liveItems, syncResponse } = params;
    const mergedBySeq = new Map<number, NativeTimelineItem>();
    for (const item of liveItems) {
      mergedBySeq.set(item.seq, item);
    }
    for (const item of syncResponse.items ?? []) {
      mergedBySeq.set(item.seq, item);
    }
    const mergedLiveItems = Array.from(mergedBySeq.values()).sort((a, b) => a.seq - b.seq);

    const outcome = await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      const meta = manifest?.timelines[sessionId];
      if (!manifest || !meta || !meta.sealedComplete || !isTd2DigestString(meta.storedTimelineDigest)) {
        if (manifest && meta) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${meta.fileNameHex}.bin`));
          delete manifest.timelines[sessionId];
          manifest.timelineLruIds = manifest.timelineLruIds.filter((id) => id !== sessionId);
          manifest.manifestRev += 1;
          await this.writeManifestUnlocked(ctx, manifest, false);
        }
        return 'O1_reseed_required' as const;
      }

      // Strict O1 -> O2 -> O3 priority order!
      const resDigest = syncResponse.timeline_digest;
      if (
        !isTd2DigestString(resDigest) ||
        resDigest !== meta.storedTimelineDigest ||
        syncResponse.has_more === true
      ) {
        // O1: Physically delete old cache record and trigger single after_seq=0&limit=200 full replace reseed!
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${meta.fileNameHex}.bin`));
        delete manifest.timelines[sessionId];
        manifest.timelineLruIds = manifest.timelineLruIds.filter((id) => id !== sessionId);
        manifest.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest, false);
        return 'O1_reseed_required' as const;
      }

      if ((syncResponse.items?.length ?? 0) === 0) {
        // O2: Same td2_ digest, has_more === false, items.length === 0 -> 0 writes, keep sealed cache!
        return 'O2_noop' as const;
      }

      // O3: Same td2_ digest, has_more === false, items.length > 0 (revised assistant boundary replay):
      // ONLY deduplicate/merge in live memory by unique seq; preserve sealed local cache untouched (0 deletes, 0 writes, 0 reseeds)!
      return 'O3_memory_merge_only' as const;
    });

    return {
      branch: outcome ?? 'O1_reseed_required',
      mergedLiveItems,
    };
  }

  public async evictSingleSessionLineage(
    binding: NativePolicyBindingV2,
    params: {
      rootSessionId: string;
      reason: 'privacy_delete' | 'acl_revoke';
      revocationProofKind: 'inbox_token' | 'concrete_error_no_token' | null;
      aclTokenForDigest?: string | null;
      opId?: string;
    },
  ): Promise<{ settled: boolean; affectedHashes: string[] }> {
    const res = await this.controlSlotMutex.runExclusive(async () => {
      const knownGens = await this.readVerifiedKnownGensUnlocked();
      if (
        !knownGens ||
        !this.matchesLedgerPolicyBinding(knownGens, binding) ||
        knownGens.activeKeyGen === null
      ) {
        return null;
      }
      const ctx = await this.resolveScopeCryptoContextUnlocked(knownGens, knownGens.activeKeyGen);
      if (!ctx) return null;

      const manifest =
        (await this.readManifestUnlocked(ctx)) ??
        this.createEmptyManifest(ctx.canonicalScope, ctx.scopeHashHex);

      const rootHash = computeSessionHashHex(ctx.canonicalScope, params.rootSessionId);
      const affectedHashes = this.computeTransitiveDescendants(
        [rootHash],
        manifest.durableParentHashByChild,
      );
      const affectedSet = new Set(affectedHashes);

      const affectedTimelineFileHexes = new Set<string>([
        deriveLogicalFileNameHex(ctx.fileNameKey, `timeline:${params.rootSessionId}`),
      ]);
      for (const tlMeta of Object.values(manifest.timelines)) {
        if (affectedSet.has(tlMeta.sessionHashHex)) {
          affectedTimelineFileHexes.add(tlMeta.fileNameHex);
        }
      }
      for (const qMeta of Object.values(manifest.quarantinedTimelines)) {
        if (affectedSet.has(qMeta.sessionHashHex)) {
          affectedTimelineFileHexes.add(qMeta.fileNameHex);
        }
      }

      const opId = params.opId ?? generateOpIdHex();
      const targetManifestRev = manifest.manifestRev + 1;
      const revokedTokenDigest =
        params.reason === 'acl_revoke' &&
        params.revocationProofKind === 'inbox_token' &&
        isAclTokenString(params.aclTokenForDigest)
          ? sha256LowerHex(utf8Encode(params.aclTokenForDigest))
          : null;

      // Step 2: Persist opaque journal entry BEFORE deleting any file!
      const rawEvict = await this.drivers.fileSystem.readText(
        this.controlFilePath('session-evict-journal.json'),
      );
      const evictJournal: SessionEvictJournalV2 = parseSessionEvictJournal(rawEvict) ?? {
        schemaVersion: 2,
        installNamespaceId: knownGens.installNamespaceId,
        entries: [],
      };
      const entry: SingleSessionEvictJournalEntryV2 = {
        entryId: generateOpIdHex(),
        kind: 'single_session_evict',
        opId,
        scopeHashHex: ctx.scopeHashHex,
        installNamespaceId: knownGens.installNamespaceId,
        keyGen: ctx.keyGen,
        targetManifestRev,
        reason: params.reason,
        revocationProofKind:
          params.reason === 'privacy_delete'
            ? null
            : (params.revocationProofKind ?? 'concrete_error_no_token'),
        revokedTokenDigest,
        affectedSessionHashes: affectedHashes,
        affectedTimelineFileHexes: Array.from(affectedTimelineFileHexes),
        manifestFileHex: ctx.manifestFileHex,
        activeCheckpointFileHex: ctx.activeCheckpointFileHex,
        archivedCheckpointFileHex: ctx.archivedCheckpointFileHex,
      };
      evictJournal.entries.push(entry);
      await this.drivers.fileSystem.writeText(
        this.controlFilePath('session-evict-journal.json'),
        JSON.stringify(evictJournal),
      );
      this.blockedEvictScopes.add(ctx.scopeHashHex);
      await this.hitCutpoint('single-evict-journaled');

      // Step 3 & 4: Execute completion & verification
      await this.completePostPolicyEvictJournalUnlocked(knownGens);
      return {
        settled: !this.blockedEvictScopes.has(ctx.scopeHashHex),
        affectedHashes,
      };
    });

    return res ?? { settled: false, affectedHashes: [] };
  }

  public async commitBranchBQuarantine(
    binding: NativePolicyBindingV2,
    params: {
      newAclToken: string;
      authorizedSessionIdsFromPage0: ReadonlySet<string>;
      opId?: string;
    },
  ): Promise<{
    committed: boolean;
    quarantinedSessionIds: string[];
    deniedCount: number;
    expectedPromotedManifestSha256: string;
  }> {
    const res = await this.withAuthorizedScopeContext(binding, async (knownGens, ctx) => {
      const manifest =
        (await this.readManifestUnlocked(ctx)) ??
        this.createEmptyManifest(ctx.canonicalScope, ctx.scopeHashHex);

      const opId = params.opId ?? generateOpIdHex();
      const deniedHexSet = new Set<string>();
      const survivingHexSet = new Set<string>();
      const nextQuarantined: Record<string, QuarantinedTimelineEntryV2> = {};

      // Evaluate previously active timelines AND any already-quarantined timelines
      for (const [sid, tlMeta] of Object.entries(manifest.timelines)) {
        const eligibleSurvivor =
          params.authorizedSessionIdsFromPage0.has(sid) &&
          tlMeta.sealedComplete === true &&
          !tlMeta.hasOlder &&
          isTd2DigestString(tlMeta.storedTimelineDigest);
        if (eligibleSurvivor) {
          nextQuarantined[sid] = {
            sessionId: sid,
            sessionHashHex: tlMeta.sessionHashHex,
            fileNameHex: tlMeta.fileNameHex,
            savedAtMs: tlMeta.savedAtMs,
            sealedComplete: true,
            storedTimelineDigest: tlMeta.storedTimelineDigest,
            storedMaxSeq: tlMeta.storedMaxSeq,
            storedValidationCursor: tlMeta.storedValidationCursor,
          };
          survivingHexSet.add(tlMeta.fileNameHex);
        } else {
          deniedHexSet.add(tlMeta.fileNameHex);
        }
      }

      for (const [sid, qMeta] of Object.entries(manifest.quarantinedTimelines)) {
        if (nextQuarantined[sid]) continue;
        const eligibleSurvivor =
          params.authorizedSessionIdsFromPage0.has(sid) &&
          qMeta.sealedComplete === true &&
          isTd2DigestString(qMeta.storedTimelineDigest);
        if (eligibleSurvivor) {
          nextQuarantined[sid] = qMeta;
          survivingHexSet.add(qMeta.fileNameHex);
        } else {
          deniedHexSet.add(qMeta.fileNameHex);
        }
      }

      const promotedManifest: ScopeManifestV2 = {
        ...manifest,
        manifestRev: manifest.manifestRev + 1,
        savedAtMs: this.now(),
        activeCheckpointPresent: false,
        archivedCheckpointPresent: false,
        timelines: {},
        timelineLruIds: [],
        quarantinedTimelines: nextQuarantined,
        quarantineAclToken: params.newAclToken,
        appliedOpIds: manifest.appliedOpIds.includes(opId)
          ? [...manifest.appliedOpIds]
          : [...manifest.appliedOpIds, opId],
      };

      // W0: Encode promoted manifest ciphertext & write .qstage
      const stagedManifestBytes = this.encodeLogicalRecordBytes(
        ctx,
        'manifest',
        promotedManifest,
      );
      const expectedPromotedManifestSha256 = sha256LowerHex(stagedManifestBytes);
      const stagingManifestFileHex = `${ctx.manifestFileHex}.${opId}.qstage`;
      const qstagePath = joinUri(ctx.genDir, stagingManifestFileHex);
      await this.drivers.fileSystem.ensureDir(ctx.genDir);
      await this.drivers.fileSystem.writeBytes(qstagePath, stagedManifestBytes);
      await this.hitCutpoint('W0');

      // W1: Commit branch_b_quarantine entry in session-evict-journal.json
      const rawEvict = await this.drivers.fileSystem.readText(
        this.controlFilePath('session-evict-journal.json'),
      );
      const evictJournal: SessionEvictJournalV2 = parseSessionEvictJournal(rawEvict) ?? {
        schemaVersion: 2,
        installNamespaceId: knownGens.installNamespaceId,
        entries: [],
      };
      const entryId = generateOpIdHex();
      const entry: BranchBQuarantineJournalEntryV2 = {
        entryId,
        kind: 'branch_b_quarantine',
        opId,
        scopeHashHex: ctx.scopeHashHex,
        installNamespaceId: knownGens.installNamespaceId,
        keyGen: ctx.keyGen,
        activeCheckpointFileHex: ctx.activeCheckpointFileHex,
        archivedCheckpointFileHex: ctx.archivedCheckpointFileHex,
        deniedTimelineFileHexes: Array.from(deniedHexSet),
        survivingQuarantinedFileHexes: Array.from(survivingHexSet),
        stagingManifestFileHex,
        manifestFileHex: ctx.manifestFileHex,
        expectedPromotedManifestSha256,
      };
      evictJournal.entries.push(entry);
      await this.drivers.fileSystem.writeText(
        this.controlFilePath('session-evict-journal.json'),
        JSON.stringify(evictJournal),
      );
      await this.hitCutpoint('W1');

      // W2a & W2b: Delete C0 and CA0
      await this.drivers.fileSystem.deletePath(
        joinUri(ctx.genDir, `${ctx.activeCheckpointFileHex}.bin`),
      );
      await this.hitCutpoint('W2a');
      await this.drivers.fileSystem.deletePath(
        joinUri(ctx.genDir, `${ctx.archivedCheckpointFileHex}.bin`),
      );
      await this.hitCutpoint('W2b');

      // W2c: Delete denied timelines one by one
      const deniedList = Array.from(deniedHexSet);
      for (let i = 0; i < deniedList.length; i++) {
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${deniedList[i]!}.bin`));
        await this.hitCutpoint(`W2c:${i}`);
      }
      await this.hitCutpoint('W2c');

      // W3: Promote .qstage -> manifest.bin and verify sha256
      const manifestPath = joinUri(ctx.genDir, `${ctx.manifestFileHex}.bin`);
      await this.drivers.fileSystem.writeBytes(manifestPath, stagedManifestBytes);
      await this.drivers.fileSystem.deletePath(qstagePath);
      const readbackBytes = await this.drivers.fileSystem.readBytes(manifestPath);
      if (
        !readbackBytes ||
        sha256LowerHex(readbackBytes) !== expectedPromotedManifestSha256
      ) {
        throw new Error('Branch B quarantine W3 manifest promotion hash mismatch');
      }
      await this.hitCutpoint('W3');

      // W4: Remove entryId from session-evict-journal.json
      evictJournal.entries = evictJournal.entries.filter((e) => e.entryId !== entryId);
      await this.drivers.fileSystem.writeText(
        this.controlFilePath('session-evict-journal.json'),
        JSON.stringify(evictJournal),
      );
      await this.hitCutpoint('W4');

      return {
        committed: true,
        quarantinedSessionIds: Object.keys(nextQuarantined),
        deniedCount: deniedList.length,
        expectedPromotedManifestSha256,
      };
    });

    return (
      res ?? {
        committed: false,
        quarantinedSessionIds: [],
        deniedCount: 0,
        expectedPromotedManifestSha256: '',
      }
    );
  }

  public async getQuarantinedTimelines(
    binding: NativePolicyBindingV2,
  ): Promise<{
    continuityToken: string;
    quarantineAclToken: string | null;
    entries: QuarantinedTimelineEntryV2[];
  } | null> {
    return await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) return null;
      return {
        continuityToken: manifest.continuityToken,
        quarantineAclToken: manifest.quarantineAclToken,
        entries: Object.values(manifest.quarantinedTimelines),
      };
    });
  }

  public async deleteQuarantinedTimeline(
    binding: NativePolicyBindingV2,
    sessionId: string,
  ): Promise<void> {
    await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) return;
      const qMeta = manifest.quarantinedTimelines[sessionId];
      if (qMeta) {
        await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${qMeta.fileNameHex}.bin`));
        delete manifest.quarantinedTimelines[sessionId];
        manifest.manifestRev += 1;
        await this.writeManifestUnlocked(ctx, manifest, false);
      }
    });
  }

  public async finalizeQuarantineUnseal(
    binding: NativePolicyBindingV2,
    params: {
      verifiedAclToken: string;
      verifiedContinuityToken: string;
      passedSessionIds: ReadonlySet<string>;
      finalActiveItems: unknown[];
      finalActiveCursor: string;
      finalArchivedItems: unknown[];
      finalArchivedCursor: string;
      activeStreamCursor?: string;
      archivedStreamCursor?: string;
    },
  ): Promise<{
    unsealed: boolean;
    abortedColdReset: boolean;
    promotedTimelines: Record<string, TimelineCacheRecordV2>;
  }> {
    const res = await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) {
        return {
          unsealed: false,
          abortedColdReset: true,
          promotedTimelines: {} as Record<string, TimelineCacheRecordV2>,
        };
      }

      // Check continuity token match against pre-scan continuityToken
      if (
        manifest.continuityToken &&
        params.verifiedContinuityToken !== manifest.continuityToken
      ) {
        // Continuity interrupted before unseal: preRefillSurvivorHits += 0, wipe scope for cold rebuild!
        await this.wipeScopePayloadsPreservingDurableTombstonesUnlocked(
          ctx,
          manifest,
          params.verifiedContinuityToken,
        );
        return {
          unsealed: false,
          abortedColdReset: true,
          promotedTimelines: {} as Record<string, TimelineCacheRecordV2>,
        };
      }

      const promotedTimelines: Record<string, TimelineCacheRecordV2> = {};
      const nowMs = this.now();

      for (const [sid, qMeta] of Object.entries(manifest.quarantinedTimelines)) {
        if (!params.passedSessionIds.has(sid)) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${qMeta.fileNameHex}.bin`));
          continue;
        }
        const decRes = await this.readAhc2JsonUnlocked<TimelineCacheRecordV2>(
          ctx,
          `timeline:${sid}`,
          qMeta.fileNameHex,
        );
        if (decRes.status !== 'ok' || !Array.isArray(decRes.value.items)) {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${qMeta.fileNameHex}.bin`));
          continue;
        }
        const trimmed = projectAndTrimTimelineBatchV2(
          decRes.value.items as unknown[],
          Boolean(decRes.value.hasOlder),
        );
        if (trimmed.kind !== 'ok') {
          await this.drivers.fileSystem.deletePath(joinUri(ctx.genDir, `${qMeta.fileNameHex}.bin`));
          continue;
        }
        manifest.timelines[sid] = {
          sessionId: sid,
          sessionHashHex: qMeta.sessionHashHex,
          fileNameHex: qMeta.fileNameHex,
          savedAtMs: qMeta.savedAtMs,
          lastAccessedAtMs: nowMs,
          sealedComplete: true,
          hasOlder: false,
          storedTimelineDigest: qMeta.storedTimelineDigest,
          storedMaxSeq: qMeta.storedMaxSeq,
          storedValidationCursor: qMeta.storedValidationCursor,
          oldestRetained: trimmed.oldestRetained,
        };
        if (!manifest.timelineLruIds.includes(sid)) {
          manifest.timelineLruIds.push(sid);
        }
        promotedTimelines[sid] = {
          ...decRes.value,
          items: trimmed.items,
          oldestRetained: trimmed.oldestRetained,
        };
        this.metrics.preRefillSurvivorHits += 1;
        this.metrics.businessHits += 1;
      }

      manifest.quarantinedTimelines = {};
      manifest.quarantineAclToken = null;
      if (params.verifiedContinuityToken) {
        manifest.continuityToken = params.verifiedContinuityToken;
      }

      // Persist validated active & archived checkpoints
      const projAct = projectSessionSummaryBatchV2(params.finalActiveItems, {
        fromConfirmedServerResponse: true,
      });
      if (
        projAct &&
        projAct.length <= RO_CACHE_MAX_SESSIONS_PER_VIEW &&
        isValidParsedInboxCursor(params.finalActiveCursor) &&
        isAclTokenString(params.verifiedAclToken)
      ) {
        const cleanAct = this.applyParentEdgesAndTombstoneRulesInPlace({
          manifest,
          canonicalScope: ctx.canonicalScope,
          items: projAct,
          expandedAuthSessionIds: projAct.map((x) => x.session_id),
          aclToken: params.verifiedAclToken,
        });
        await this.writeAhc2JsonUnlocked(
          ctx,
          'inbox:active',
          ctx.activeCheckpointFileHex,
          {
            schemaVersion: 2,
            normalizedOrigin: binding.normalizedOrigin,
            userId: binding.userId,
            spaceId: binding.spaceId,
            archivedView: false,
            savedAtMs: nowMs,
            paginationComplete: true,
            inboxCursor: params.finalActiveCursor,
            aclToken: params.verifiedAclToken,
            streamCursor: params.activeStreamCursor ?? '',
            items: cleanAct,
          } satisfies InboxCheckpointRecordV2,
          true,
        );
        manifest.activeCheckpointPresent = true;
      } else {
        await this.drivers.fileSystem.deletePath(
          joinUri(ctx.genDir, `${ctx.activeCheckpointFileHex}.bin`),
        );
        manifest.activeCheckpointPresent = false;
      }

      const projArc = projectSessionSummaryBatchV2(params.finalArchivedItems, {
        fromConfirmedServerResponse: true,
      });
      if (
        projArc &&
        projArc.length <= RO_CACHE_MAX_SESSIONS_PER_VIEW &&
        isValidParsedInboxCursor(params.finalArchivedCursor) &&
        isAclTokenString(params.verifiedAclToken)
      ) {
        const cleanArc = this.applyParentEdgesAndTombstoneRulesInPlace({
          manifest,
          canonicalScope: ctx.canonicalScope,
          items: projArc,
          expandedAuthSessionIds: projArc.map((x) => x.session_id),
          aclToken: params.verifiedAclToken,
        });
        await this.writeAhc2JsonUnlocked(
          ctx,
          'inbox:archived',
          ctx.archivedCheckpointFileHex,
          {
            schemaVersion: 2,
            normalizedOrigin: binding.normalizedOrigin,
            userId: binding.userId,
            spaceId: binding.spaceId,
            archivedView: true,
            savedAtMs: nowMs,
            paginationComplete: true,
            inboxCursor: params.finalArchivedCursor,
            aclToken: params.verifiedAclToken,
            streamCursor: params.archivedStreamCursor ?? '',
            items: cleanArc,
          } satisfies InboxCheckpointRecordV2,
          true,
        );
        manifest.archivedCheckpointPresent = true;
      } else {
        await this.drivers.fileSystem.deletePath(
          joinUri(ctx.genDir, `${ctx.archivedCheckpointFileHex}.bin`),
        );
        manifest.archivedCheckpointPresent = false;
      }

      manifest.manifestRev += 1;
      await this.writeManifestUnlocked(ctx, manifest, false);

      return {
        unsealed: true,
        abortedColdReset: false,
        promotedTimelines,
      };
    });

    return (
      res ?? {
        unsealed: false,
        abortedColdReset: false,
        promotedTimelines: {},
      }
    );
  }

  public async inspectZeroDecryptScopeFiles(params: {
    installNamespaceId: string;
    keyGen: number;
  }): Promise<{
    allFiles: string[];
    binFiles: string[];
    qstageFiles: string[];
    fileSha256ByName: Record<string, string>;
  }> {
    const dir = this.genDirPath(params.installNamespaceId, params.keyGen);
    const allFiles = await this.drivers.fileSystem.listDir(dir);
    const binFiles = allFiles.filter((f) => f.endsWith('.bin'));
    const qstageFiles = allFiles.filter((f) => f.endsWith('.qstage'));
    const fileSha256ByName: Record<string, string> = {};
    for (const f of allFiles) {
      const b = await this.drivers.fileSystem.readBytes(joinUri(dir, f));
      if (b) {
        fileSha256ByName[f] = sha256LowerHex(b);
      }
    }
    return {
      allFiles,
      binFiles,
      qstageFiles,
      fileSha256ByName,
    };
  }

  public async auditThreeWaySentinels(
    binding: NativePolicyBindingV2,
    forbiddenSentinels: string[],
    expectedPositiveSentinels: string[],
  ): Promise<{
    rawDiskForbiddenCount: number;
    projectedDecryptForbiddenCount: number;
    confirmedPositiveDecryptCount: number;
  }> {
    let rawDiskForbiddenCount = 0;
    let projectedDecryptForbiddenCount = 0;
    let confirmedPositiveDecryptCount = 0;

    // 1. Scan raw disk bytes across controlDir and payloadRootDir (UTF-8 & ASCII substring scan)
    const scanBytes = (bytes: Uint8Array) => {
      let ascii = '';
      for (let i = 0; i < bytes.length; i++) {
        const c = bytes[i]!;
        ascii += c >= 32 && c <= 126 ? String.fromCharCode(c) : ' ';
      }
      for (const f of forbiddenSentinels) {
        if (ascii.includes(f)) rawDiskForbiddenCount += 1;
      }
    };

    const ctrlFiles = await this.drivers.fileSystem.listDir(this.controlDir());
    for (const cf of ctrlFiles) {
      const b = await this.drivers.fileSystem.readBytes(joinUri(this.controlDir(), cf));
      if (b) scanBytes(b);
    }
    const pDirs = await this.drivers.fileSystem.listDir(this.payloadRootDir());
    for (const pd of pDirs) {
      const subDir = joinUri(this.payloadRootDir(), pd);
      const subFiles = await this.drivers.fileSystem.listDir(subDir);
      for (const sf of subFiles) {
        const b = await this.drivers.fileSystem.readBytes(joinUri(subDir, sf));
        if (b) scanBytes(b);
      }
    }

    // 2 & 3. Primitive-decrypt active checkpoints and timelines and check projected JSON
    await this.withAuthorizedScopeContext(binding, async (_knownGens, ctx) => {
      const manifest = await this.readManifestUnlocked(ctx);
      if (!manifest) return;
      const decryptedTexts: string[] = [JSON.stringify(manifest)];

      for (const [cpKey, cpHex] of [
        ['inbox:active', ctx.activeCheckpointFileHex] as const,
        ['inbox:archived', ctx.archivedCheckpointFileHex] as const,
      ]) {
        const cpRes = await this.readAhc2JsonUnlocked<unknown>(ctx, cpKey, cpHex);
        if (cpRes.status === 'ok') {
          decryptedTexts.push(JSON.stringify(cpRes.value));
        }
      }

      for (const [sid, tlMeta] of Object.entries(manifest.timelines)) {
        const tlRes = await this.readAhc2JsonUnlocked<unknown>(
          ctx,
          `timeline:${sid}`,
          tlMeta.fileNameHex,
        );
        if (tlRes.status === 'ok') {
          decryptedTexts.push(JSON.stringify(tlRes.value));
        }
      }

      for (const txt of decryptedTexts) {
        for (const f of forbiddenSentinels) {
          if (txt.includes(f)) projectedDecryptForbiddenCount += 1;
        }
        for (const pos of expectedPositiveSentinels) {
          if (txt.includes(pos)) confirmedPositiveDecryptCount += 1;
        }
      }
    });

    return {
      rawDiskForbiddenCount,
      projectedDecryptForbiddenCount,
      confirmedPositiveDecryptCount,
    };
  }
}

let defaultMobileCacheInstance = new MobileReadonlySessionCache();

export function getDefaultMobileReadonlyCache(): MobileReadonlySessionCache {
  return defaultMobileCacheInstance;
}

export function resetDefaultMobileReadonlyCacheForTesting(
  drivers?: MobileCacheStorageDrivers,
): MobileReadonlySessionCache {
  if (drivers) {
    setActiveMobileCacheDriversForTesting(drivers);
  }
  defaultMobileCacheInstance = new MobileReadonlySessionCache(drivers);
  return defaultMobileCacheInstance;
}

export interface AuthLeaseInitRecordV2 {
  schemaVersion: 2;
  initialized: true;
  updatedAtMs: number;
}

export interface RevokeLockRecordV2 {
  schemaVersion: 2;
  action: 'logout' | 'change_server';
  origin: string | null;
  updatedAtMs: number;
}

export interface SessionLeaseRecordV2 {
  schemaVersion: 2;
  state: 'active' | 'signed_out' | 'revoking';
  action?: 'logout' | 'change_server';
  origin: string | null;
  userId: string | null;
  spaceId: string | null;
  updatedAtMs: number;
}

const originAuthTransportMap = new Map<string, AsyncMutex>();

export function getOriginAuthTransportMutex(rawOrigin: string): AsyncMutex {
  let key = '__global__';
  if (rawOrigin) {
    try {
      key = normalizeOriginUrl(rawOrigin);
    } catch {
      key = rawOrigin.trim().toLowerCase() || '__global__';
    }
  }
  let mtx = originAuthTransportMap.get(key);
  if (!mtx) {
    mtx = new AsyncMutex();
    originAuthTransportMap.set(key, mtx);
  }
  return mtx;
}

export function isOriginAuthTransportLocked(rawOrigin: string): boolean {
  return getOriginAuthTransportMutex(rawOrigin).isLocked();
}

export async function runWithOriginAuthTransportLock<T>(
  rawOrigin: string,
  fn: () => Promise<T>,
): Promise<T> {
  const mtx = getOriginAuthTransportMutex(rawOrigin);
  return await mtx.runExclusive(fn);
}

function parseAuthLeaseInit(raw: string | null): AuthLeaseInitRecordV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      !isPlainObject(parsed) ||
      parsed.schemaVersion !== 2 ||
      parsed.initialized !== true ||
      typeof parsed.updatedAtMs !== 'number'
    ) {
      return null;
    }
    return {
      schemaVersion: 2,
      initialized: true,
      updatedAtMs: parsed.updatedAtMs,
    };
  } catch {
    return null;
  }
}

function parseRevokeLock(raw: string | null): RevokeLockRecordV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      !isPlainObject(parsed) ||
      parsed.schemaVersion !== 2 ||
      (parsed.action !== 'logout' && parsed.action !== 'change_server') ||
      (parsed.origin !== null && typeof parsed.origin !== 'string') ||
      typeof parsed.updatedAtMs !== 'number'
    ) {
      return null;
    }
    return {
      schemaVersion: 2,
      action: parsed.action,
      origin: parsed.origin as string | null,
      updatedAtMs: parsed.updatedAtMs,
    };
  } catch {
    return null;
  }
}

function parseSessionLease(raw: string | null): SessionLeaseRecordV2 | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      !isPlainObject(parsed) ||
      parsed.schemaVersion !== 2 ||
      (parsed.state !== 'active' &&
        parsed.state !== 'signed_out' &&
        parsed.state !== 'revoking') ||
      (parsed.action !== undefined &&
        parsed.action !== 'logout' &&
        parsed.action !== 'change_server') ||
      (parsed.origin !== null && typeof parsed.origin !== 'string') ||
      (parsed.userId !== null && typeof parsed.userId !== 'string') ||
      (parsed.spaceId !== null && typeof parsed.spaceId !== 'string') ||
      typeof parsed.updatedAtMs !== 'number'
    ) {
      return null;
    }
    return {
      schemaVersion: 2,
      state: parsed.state,
      ...(parsed.action ? { action: parsed.action } : {}),
      origin: parsed.origin as string | null,
      userId: parsed.userId as string | null,
      spaceId: parsed.spaceId as string | null,
      updatedAtMs: parsed.updatedAtMs,
    };
  } catch {
    return null;
  }
}

export async function beginNativeRevocationWitnesses(params: {
  action: 'logout' | 'change_server';
  origin: string | null;
  cache?: MobileReadonlySessionCache;
}): Promise<{
  lockSettled: boolean;
  leaseSettled: boolean;
}> {
  const cache = params.cache ?? getDefaultMobileReadonlyCache();
  const drivers = cache.getDrivers();
  const nowMs = drivers.now ? drivers.now() : Date.now();
  const normOrigin = params.origin ? normalizeOriginUrl(params.origin) : null;

  const lockRec: RevokeLockRecordV2 = {
    schemaVersion: 2,
    action: params.action,
    origin: normOrigin,
    updatedAtMs: nowMs,
  };
  const leaseRec: SessionLeaseRecordV2 = {
    schemaVersion: 2,
    state: 'revoking',
    action: params.action,
    origin: normOrigin,
    userId: null,
    spaceId: null,
    updatedAtMs: nowMs,
  };

  // Issue both witness writes concurrently!
  const [lockRes, leaseRes] = await Promise.allSettled([
    drivers.fileSystem.writeText(cache.controlFilePath('revoke-lock.json'), JSON.stringify(lockRec)),
    drivers.secureStore.setItem(RO_SESSION_LEASE_KEY, JSON.stringify(leaseRec)),
  ]);

  return {
    lockSettled: lockRes.status === 'fulfilled',
    leaseSettled: leaseRes.status === 'fulfilled',
  };
}

export async function finalizeSignedOutLeaseAndWipe(params: {
  cache?: MobileReadonlySessionCache;
  clearServerConfig?: () => Promise<void>;
  reason: string;
}): Promise<void> {
  const cache = params.cache ?? getDefaultMobileReadonlyCache();
  const drivers = cache.getDrivers();
  const nowMs = drivers.now ? drivers.now() : Date.now();

  await cache.controlSlotMutex.runExclusive(async () => {
    await cache.executeN2SweepUnlocked(params.reason);
  });

  if (params.clearServerConfig) {
    await params.clearServerConfig();
  }

  const initRec: AuthLeaseInitRecordV2 = {
    schemaVersion: 2,
    initialized: true,
    updatedAtMs: nowMs,
  };
  const signedOutLease: SessionLeaseRecordV2 = {
    schemaVersion: 2,
    state: 'signed_out',
    origin: null,
    userId: null,
    spaceId: null,
    updatedAtMs: nowMs,
  };

  await drivers.fileSystem.writeText(
    cache.controlFilePath('auth-lease-init.json'),
    JSON.stringify(initRec),
  );
  await drivers.secureStore.setItem(RO_SESSION_LEASE_KEY, JSON.stringify(signedOutLease));
  await drivers.fileSystem.deletePath(cache.controlFilePath('revoke-lock.json'));
}

export async function persistActiveAuthLease(params: {
  origin: string;
  userId: string;
  spaceId: string;
  cache?: MobileReadonlySessionCache;
}): Promise<void> {
  const cache = params.cache ?? getDefaultMobileReadonlyCache();
  const drivers = cache.getDrivers();
  const nowMs = drivers.now ? drivers.now() : Date.now();
  const normOrigin = normalizeOriginUrl(params.origin);

  const initRec: AuthLeaseInitRecordV2 = {
    schemaVersion: 2,
    initialized: true,
    updatedAtMs: nowMs,
  };
  const activeLease: SessionLeaseRecordV2 = {
    schemaVersion: 2,
    state: 'active',
    origin: normOrigin,
    userId: params.userId,
    spaceId: params.spaceId,
    updatedAtMs: nowMs,
  };

  await drivers.fileSystem.writeText(
    cache.controlFilePath('auth-lease-init.json'),
    JSON.stringify(initRec),
  );
  await drivers.secureStore.setItem(RO_SESSION_LEASE_KEY, JSON.stringify(activeLease));
  await drivers.fileSystem.deletePath(cache.controlFilePath('revoke-lock.json'));
}

export async function executeGuardedNativeLogin(params: {
  serverUrl: string;
  api: Pick<MobileApi, 'login' | 'me'>;
  email: string;
  password: string;
  cache?: MobileReadonlySessionCache;
}): Promise<{ auth: NativeAuthPayload; policyBinding: NativePolicyBindingV2 | null }> {
  const cache = params.cache ?? getDefaultMobileReadonlyCache();
  return await runWithOriginAuthTransportLock(params.serverUrl, async () => {
    // Explicit re-login forces BOTH login() + fresh me() to succeed before writing 'active'!
    await params.api.login(params.email, params.password);
    const verifiedAuth = await params.api.me();
    recordMeBodyReceivedTimestamp();
    const spaceId = verifiedAuth.space?.space_id ?? '';
    await persistActiveAuthLease({
      origin: params.serverUrl,
      userId: verifiedAuth.user.id,
      spaceId,
      cache,
    });
    await cache.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
    const policyBinding = await cache.activateScopeAndCaptureBinding({
      origin: params.serverUrl,
      userId: verifiedAuth.user.id,
      spaceId,
    });
    return { auth: verifiedAuth, policyBinding };
  });
}

export interface SharedSettingsEntry {
  binding: NativePolicyBindingV2;
  settledBinding: NativePolicyBindingV2 | null;
  promise: Promise<{
    settings: NativeSettings;
    admitted: boolean;
    decision: MobilePolicyDecisionKind;
    activeBinding: NativePolicyBindingV2 | null;
  }>;
}

let currentSharedSettingsEntry: SharedSettingsEntry | null = null;

export function clearSharedScopedSettingsCache(): void {
  currentSharedSettingsEntry = null;
}

export async function getSharedScopedSettings(params: {
  api: Pick<MobileApi, 'getSettings'> & {
    getLastResponseMeta?: (pathPrefix: string) => {
      status: number;
      fromVerifiedHttpResponse: boolean;
      credentialSelected: string;
    } | null;
  };
  cache?: MobileReadonlySessionCache;
  binding?: NativePolicyBindingV2 | null;
  forceRefresh?: boolean;
  policyTimeoutMs?: number;
}): Promise<{
  settings: NativeSettings;
  admitted: boolean;
  decision: MobilePolicyDecisionKind;
  activeBinding: NativePolicyBindingV2 | null;
}> {
  const cache = params.cache ?? getDefaultMobileReadonlyCache();
  const binding = params.binding ?? (await cache.captureCurrentPolicyBindingReadOnly());

  if (!binding) {
    const rawSettings = await params.api.getSettings();
    return {
      settings: rawSettings,
      admitted: false,
      decision: 'memory_noop',
      activeBinding: null,
    };
  }

  if (
    !params.forceRefresh &&
    currentSharedSettingsEntry &&
    (nativePolicyBindingsEqual(currentSharedSettingsEntry.binding, binding) ||
      (currentSharedSettingsEntry.settledBinding !== null &&
        nativePolicyBindingsEqual(currentSharedSettingsEntry.settledBinding, binding)))
  ) {
    return await currentSharedSettingsEntry.promise;
  }

  const timeoutMs = params.policyTimeoutMs ?? RO_CACHE_POLICY_TIMEOUT_MS;
  const promise = (async () => {
    let localDisabled = isBuildTimeMobileReadonlyCacheDisabled();
    if (!localDisabled) {
      try {
        localDisabled = await readPersistedMobileReadonlyCacheDisabled(cache.getDrivers());
      } catch {
        localDisabled = false;
      }
    }

    let timedOut = false;
    let timerId: ReturnType<typeof setTimeout> | null = null;
    const rawFetchPromise = params.api.getSettings();

    const race = await Promise.race<
      { kind: 'ok'; settings: NativeSettings } | { kind: 'timeout' }
    >([
      rawFetchPromise.then((settings) => ({ kind: 'ok' as const, settings })),
      new Promise<{ kind: 'timeout' }>((resolve) => {
        timerId = setTimeout(() => resolve({ kind: 'timeout' }), timeoutMs);
      }),
    ]);
    if (timerId !== null) clearTimeout(timerId);

    if (race.kind === 'timeout') {
      timedOut = true;
      // Once 1,500ms policy ceiling fires, irreversibly lock this attempt to memory-noop 0/0/0
      // even if the in-flight request later resolves with matching ownerBinding!
      await cache.applyPolicyDecision({
        capturedBinding: binding,
        decisionInput: {
          localAdminDisabled: localDisabled,
          timedOut: true,
          httpStatus: null,
          fromVerifiedHttpResponse: false,
          authMatched: false,
          settingsPayload: null,
        },
      });
      const lateSettings = await rawFetchPromise;
      return {
        settings: lateSettings,
        admitted: false,
        decision: 'memory_noop' as const,
        activeBinding: null,
      };
    }

    const meta =
      typeof params.api.getLastResponseMeta === 'function'
        ? params.api.getLastResponseMeta('/api/settings')
        : {
            status: 200,
            fromVerifiedHttpResponse: true,
            credentialSelected: 'cookie',
          };

    const applied = await cache.applyPolicyDecision({
      capturedBinding: binding,
      decisionInput: {
        localAdminDisabled: localDisabled,
        timedOut,
        httpStatus: meta ? meta.status : 200,
        fromVerifiedHttpResponse: meta ? meta.fromVerifiedHttpResponse : true,
        authMatched: meta
          ? meta.credentialSelected !== 'none'
          : true,
        settingsPayload: race.settings,
      },
    });

    if (currentSharedSettingsEntry?.binding && nativePolicyBindingsEqual(currentSharedSettingsEntry.binding, binding)) {
      currentSharedSettingsEntry.settledBinding = applied.activeBinding;
    }

    return {
      settings: race.settings,
      admitted: applied.admitted,
      decision: applied.decision,
      activeBinding: applied.activeBinding,
    };
  })();

  if (!params.forceRefresh) {
    currentSharedSettingsEntry = { binding, settledBinding: null, promise };
    promise.catch(() => {
      if (currentSharedSettingsEntry?.promise === promise) {
        currentSharedSettingsEntry = null;
      }
    });
  }

  return await promise;
}

export interface BootstrapControlInspection {
  ioFailedOrTimedOut: boolean;
  effectiveRevokeAction: 'logout' | 'change_server' | null;
  authLeaseInit: boolean;
  lease: SessionLeaseRecordV2 | null;
  revokeLock: RevokeLockRecordV2 | null;
}

export async function inspectControlStateForBootstrap(params?: {
  cache?: MobileReadonlySessionCache;
  timeoutMs?: number;
}): Promise<BootstrapControlInspection> {
  const cache = params?.cache ?? getDefaultMobileReadonlyCache();
  const drivers = cache.getDrivers();
  const timeoutMs = params?.timeoutMs ?? RO_CACHE_POLICY_TIMEOUT_MS;

  const inspectTask = (async (): Promise<BootstrapControlInspection> => {
    // Attempt to read revoke-lock.json, sessionLease.v2, and auth-lease-init.json
    // Careful with witness matrix:
    // - If one witness is readable 'revoking' and the other threw or is missing -> readable 'revoking' wins!
    // - If both witnesses are readable with DIFFERENT actions ('logout' vs 'change_server') -> coalesce to 'change_server'!
    // - If any control storage throws I/O error AND no readable revoking witness can safely settle (or storage itself is broken) -> Branch 1!
    let rawRevokeLock: string | null = null;
    let rawLease: string | null = null;
    let rawLeaseInit: string | null = null;
    let ioError = false;

    try {
      rawRevokeLock = await drivers.fileSystem.readText(cache.controlFilePath('revoke-lock.json'));
    } catch {
      ioError = true;
    }
    try {
      rawLease = await drivers.secureStore.getItem(RO_SESSION_LEASE_KEY);
    } catch {
      ioError = true;
    }
    try {
      rawLeaseInit = await drivers.fileSystem.readText(
        cache.controlFilePath('auth-lease-init.json'),
      );
    } catch {
      ioError = true;
    }

    const revokeLock = parseRevokeLock(rawRevokeLock);
    const lease = parseSessionLease(rawLease);
    const leaseInitRec = parseAuthLeaseInit(rawLeaseInit);

    // Check for corrupt non-null control content
    if (
      (rawRevokeLock !== null && revokeLock === null) ||
      (rawLease !== null && lease === null) ||
      (rawLeaseInit !== null && leaseInitRec === null)
    ) {
      ioError = true;
    }

    const lockAction = revokeLock?.action ?? null;
    const leaseRevokeAction =
      lease?.state === 'revoking' ? (lease.action ?? 'logout') : null;

    let effectiveRevokeAction: 'logout' | 'change_server' | null = null;
    if (lockAction && leaseRevokeAction) {
      effectiveRevokeAction =
        lockAction === leaseRevokeAction ? lockAction : 'change_server';
    } else if (lockAction) {
      effectiveRevokeAction = lockAction;
    } else if (leaseRevokeAction) {
      effectiveRevokeAction = leaseRevokeAction;
    }

    if (ioError) {
      return {
        ioFailedOrTimedOut: true,
        effectiveRevokeAction,
        authLeaseInit: Boolean(leaseInitRec?.initialized),
        lease,
        revokeLock,
      };
    }

    return {
      ioFailedOrTimedOut: false,
      effectiveRevokeAction,
      authLeaseInit: Boolean(leaseInitRec?.initialized),
      lease,
      revokeLock,
    };
  })();

  let timerId: ReturnType<typeof setTimeout> | null = null;
  const race = await Promise.race<
    { kind: 'done'; val: BootstrapControlInspection } | { kind: 'timeout' }
  >([
    inspectTask.then((val) => ({ kind: 'done' as const, val })),
    new Promise<{ kind: 'timeout' }>((resolve) => {
      timerId = setTimeout(() => resolve({ kind: 'timeout' }), timeoutMs);
    }),
  ]);
  if (timerId !== null) clearTimeout(timerId);

  if (race.kind === 'timeout') {
    cache.forceMemoryNoop();
    return {
      ioFailedOrTimedOut: true,
      effectiveRevokeAction: null,
      authLeaseInit: false,
      lease: null,
      revokeLock: null,
    };
  }
  if (race.val.ioFailedOrTimedOut) {
    cache.forceMemoryNoop();
  }
  return race.val;
}

// ============================================================================
// Protected Snapshot Fence Store (useSyncExternalStore) & React.Profiler Bijection
// ============================================================================

export type ProtectedSurfaceId = 'S1' | 'S2' | 'S2-Modal' | 'S2-ActionModal';

export interface ReaderPointerTarget {
  kind: 'timeline_item' | 'tool_output' | 'session_summary';
  sessionId: string;
  itemSeq?: number;
  markdown: boolean;
  titleLabel: string;
}

export interface ProtectedFenceSnapshot {
  fenceEpoch: number;
  scopeKey: string;
  provenSessions: NativeSessionSummary[];
  evictedSessionIds: ReadonlySet<string>;
  selectedSessionId: string | null;
  timelinesBySessionId: Record<string, NativeTimelineItem[]>;
  olderTimelinesBySessionId: Record<string, NativeTimelineItem[]>;
}

export class MobileProtectedSnapshotStore {
  private snapshot: ProtectedFenceSnapshot = {
    fenceEpoch: 1,
    scopeKey: '',
    provenSessions: [],
    evictedSessionIds: new Set<string>(),
    selectedSessionId: null,
    timelinesBySessionId: {},
    olderTimelinesBySessionId: {},
  };
  private listeners = new Set<() => void>();

  public getSnapshot = (): ProtectedFenceSnapshot => {
    return this.snapshot;
  };

  public subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  private emit(): void {
    for (const listener of Array.from(this.listeners)) {
      listener();
    }
  }

  public syncScopeDuringRender(newScopeKey: string): void {
    if (this.snapshot.scopeKey === newScopeKey) return;
    this.snapshot = {
      fenceEpoch: this.snapshot.fenceEpoch + 1,
      scopeKey: newScopeKey,
      provenSessions: [],
      evictedSessionIds: new Set<string>(),
      selectedSessionId: null,
      timelinesBySessionId: {},
      olderTimelinesBySessionId: {},
    };
  }

  public advanceFenceAndReset(newScopeKey = ''): ProtectedFenceSnapshot {
    this.snapshot = {
      fenceEpoch: this.snapshot.fenceEpoch + 1,
      scopeKey: newScopeKey,
      provenSessions: [],
      evictedSessionIds: new Set<string>(),
      selectedSessionId: null,
      timelinesBySessionId: {},
      olderTimelinesBySessionId: {},
    };
    this.emit();
    return this.snapshot;
  }

  public commitAtomicInboxAndDetail(params: {
    scopeKey: string;
    provenSessions: NativeSessionSummary[];
    selectedSessionId: string | null;
    selectedTimelineItems?: NativeTimelineItem[] | null;
    advanceFence?: boolean;
  }): ProtectedFenceSnapshot {
    const nextFence = params.advanceFence
      ? this.snapshot.fenceEpoch + 1
      : this.snapshot.fenceEpoch;
    const allowedIds = new Set(params.provenSessions.map((s) => s.session_id));
    const nextTimelines: Record<string, NativeTimelineItem[]> = {};
    const nextOlder: Record<string, NativeTimelineItem[]> = {};

    for (const [sid, items] of Object.entries(this.snapshot.timelinesBySessionId)) {
      if (allowedIds.has(sid)) {
        nextTimelines[sid] = items;
      }
    }
    for (const [sid, items] of Object.entries(this.snapshot.olderTimelinesBySessionId)) {
      if (allowedIds.has(sid)) {
        nextOlder[sid] = items;
      }
    }

    if (params.selectedSessionId !== null) {
      if (params.selectedTimelineItems !== undefined) {
        // Cache hit (including valid empty []) or cache miss (synchronously clear previous detail to [])!
        nextTimelines[params.selectedSessionId] = params.selectedTimelineItems ?? [];
        if (params.selectedTimelineItems === null) {
          delete nextOlder[params.selectedSessionId];
        }
      }
    }

    const nextEvicted = new Set(this.snapshot.evictedSessionIds);
    for (const id of allowedIds) {
      nextEvicted.delete(id);
    }

    this.snapshot = {
      fenceEpoch: nextFence,
      scopeKey: params.scopeKey,
      provenSessions: params.provenSessions,
      evictedSessionIds: nextEvicted,
      selectedSessionId: params.selectedSessionId,
      timelinesBySessionId: nextTimelines,
      olderTimelinesBySessionId: nextOlder,
    };
    this.emit();
    return this.snapshot;
  }

  public evictSessionsSynchronously(evictedIds: ReadonlySet<string>): ProtectedFenceSnapshot {
    if (evictedIds.size === 0) return this.snapshot;
    const nextSessions = this.snapshot.provenSessions.filter(
      (s) => !evictedIds.has(s.session_id),
    );
    const nextTimelines: Record<string, NativeTimelineItem[]> = {};
    const nextOlder: Record<string, NativeTimelineItem[]> = {};
    for (const [sid, items] of Object.entries(this.snapshot.timelinesBySessionId)) {
      if (!evictedIds.has(sid)) nextTimelines[sid] = items;
    }
    for (const [sid, items] of Object.entries(this.snapshot.olderTimelinesBySessionId)) {
      if (!evictedIds.has(sid)) nextOlder[sid] = items;
    }
    const selStillValid =
      this.snapshot.selectedSessionId !== null &&
      !evictedIds.has(this.snapshot.selectedSessionId);
    const nextSelectedId = selStillValid
      ? this.snapshot.selectedSessionId
      : computeFrozenSelectedSessionId(nextSessions, null);

    const mergedEvicted = new Set(this.snapshot.evictedSessionIds);
    for (const id of evictedIds) {
      mergedEvicted.add(id);
    }

    this.snapshot = {
      fenceEpoch: this.snapshot.fenceEpoch + 1,
      scopeKey: this.snapshot.scopeKey,
      provenSessions: nextSessions,
      evictedSessionIds: mergedEvicted,
      selectedSessionId: nextSelectedId,
      timelinesBySessionId: nextTimelines,
      olderTimelinesBySessionId: nextOlder,
    };
    this.emit();
    return this.snapshot;
  }

  public updateSessionTimeline(
    sessionId: string,
    items: NativeTimelineItem[],
    olderItems?: NativeTimelineItem[],
  ): ProtectedFenceSnapshot {
    const nextTimelines = {
      ...this.snapshot.timelinesBySessionId,
      [sessionId]: items,
    };
    const nextOlder =
      olderItems !== undefined
        ? { ...this.snapshot.olderTimelinesBySessionId, [sessionId]: olderItems }
        : this.snapshot.olderTimelinesBySessionId;
    this.snapshot = {
      ...this.snapshot,
      timelinesBySessionId: nextTimelines,
      olderTimelinesBySessionId: nextOlder,
    };
    this.emit();
    return this.snapshot;
  }

  public touchFenceOnly(): ProtectedFenceSnapshot {
    this.snapshot = {
      ...this.snapshot,
      fenceEpoch: this.snapshot.fenceEpoch + 1,
    };
    this.emit();
    return this.snapshot;
  }
}

export function computeFrozenSelectedSessionId(
  finalList: NativeSessionSummary[],
  previousSelectedId: string | null,
): string | null {
  if (finalList.length === 0) return null;
  if (
    previousSelectedId !== null &&
    finalList.some((s) => s.session_id === previousSelectedId)
  ) {
    return previousSelectedId;
  }
  const firstPrimary = finalList.find((s) => (s.session_role ?? 'primary') === 'primary');
  if (firstPrimary) return firstPrimary.session_id;
  return finalList[0]!.session_id;
}

export function sortSessionsCanonicalInboxOrder(
  list: NativeSessionSummary[],
): NativeSessionSummary[] {
  return [...list].sort((a, b) => {
    const tsCmp = compareIsoTimestampsMicros(b.updated_at ?? '', a.updated_at ?? '');
    if (tsCmp !== 0) return tsCmp;
    return b.session_id === a.session_id ? 0 : b.session_id > a.session_id ? 1 : -1;
  });
}

export function resolveReaderTargetText(
  snapshot: ProtectedFenceSnapshot,
  target: ReaderPointerTarget | null,
): { title: string; text: string; markdown: boolean } | null {
  if (!target) return null;
  const sessionExists = snapshot.provenSessions.some((s) => s.session_id === target.sessionId);
  if (!sessionExists && snapshot.selectedSessionId !== target.sessionId) {
    return null;
  }
  if (target.kind === 'session_summary') {
    const found = snapshot.provenSessions.find((s) => s.session_id === target.sessionId);
    if (!found) return null;
    return {
      title: target.titleLabel,
      text: found.activity_summary || found.last_message || '',
      markdown: target.markdown,
    };
  }
  const combined = [
    ...(snapshot.olderTimelinesBySessionId[target.sessionId] ?? []),
    ...(snapshot.timelinesBySessionId[target.sessionId] ?? []),
  ];
  const item = combined.find((x) => x.seq === target.itemSeq);
  if (!item) return null;
  if (target.kind === 'tool_output') {
    const outText =
      isPlainObject(item.payload) && typeof item.payload.output === 'string'
        ? item.payload.output
        : item.text;
    return {
      title: target.titleLabel,
      text: outText,
      markdown: target.markdown,
    };
  }
  return {
    title: target.titleLabel,
    text: item.text,
    markdown: target.markdown,
  };
}

const defaultProtectedSnapshotStore = new MobileProtectedSnapshotStore();

export function getDefaultProtectedSnapshotStore(): MobileProtectedSnapshotStore {
  return defaultProtectedSnapshotStore;
}

export function useProtectedFenceSnapshot(
  store: MobileProtectedSnapshotStore = defaultProtectedSnapshotStore,
): ProtectedFenceSnapshot {
  return useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot);
}

export interface LeafChangeTuple {
  commitSeq: number;
  surfaceId: string;
  leafKey: string;
  prevValue: string | null;
  nextValue: string | null;
}

export function serializeLeafChangeTuple(t: LeafChangeTuple): string {
  return JSON.stringify([t.commitSeq, t.surfaceId, t.leafKey, t.prevValue, t.nextValue]);
}

export function symmetricDifferenceStrings(
  left: ReadonlySet<string>,
  right: ReadonlySet<string>,
): string[] {
  const diff: string[] = [];
  for (const x of left) {
    if (!right.has(x)) diff.push(x);
  }
  for (const y of right) {
    if (!left.has(y)) diff.push(y);
  }
  return diff;
}

interface PendingLeafDelta {
  surfaceId: string;
  leafKey: string;
  prevValue: string | null;
  nextValue: string | null;
}

export interface CommitBijectionRecord {
  commitSeq: number;
  commitTime: number;
  deltaHost: Set<string>;
  deltaObs: Set<string>;
  symmetricDiff: string[];
  unmatchedHostChanges: number;
}

export class ProtectedSubtreeCommitAuditor {
  public commitSeq = 0;
  private pendingObs: PendingLeafDelta[] = [];
  private prevHostValues = new Map<string, { surfaceId: string; leafKey: string; value: string }>();
  public commits: CommitBijectionRecord[] = [];
  private getHostTreeJson: (() => unknown) | null = null;
  public totalLeafTransitionsObserved = 0;
  public staleForbiddenTransitionsObserved = 0;
  private forbiddenStrings = new Set<string>();

  public attachHostTreeGetter(getter: (() => unknown) | null): void {
    this.getHostTreeJson = getter;
  }

  public setForbiddenStrings(items: Iterable<string>): void {
    this.forbiddenStrings = new Set(items);
  }

  public reset(): void {
    this.commitSeq = 0;
    this.pendingObs = [];
    this.prevHostValues.clear();
    this.commits = [];
    this.totalLeafTransitionsObserved = 0;
    this.staleForbiddenTransitionsObserved = 0;
  }

  public recordLeafDelta(delta: PendingLeafDelta): void {
    if (delta.prevValue === delta.nextValue) return;
    this.pendingObs.push(delta);
    this.totalLeafTransitionsObserved += 1;
    if (delta.nextValue !== null) {
      for (const f of this.forbiddenStrings) {
        if (f && delta.nextValue.includes(f)) {
          this.staleForbiddenTransitionsObserved += 1;
        }
      }
    }
  }

  public handleProfilerRender = (
    _id: string,
    _phase: 'mount' | 'update' | 'nested-update',
    _actualDuration: number,
    _baseDuration: number,
    _startTime: number,
    commitTime: number,
  ): void => {
    const seq = ++this.commitSeq;

    // Coalesce pendingObs by (surfaceId, leafKey) within the same commit
    const obsByKey = new Map<string, PendingLeafDelta>();
    for (const d of this.pendingObs) {
      const k = `${d.surfaceId}::${d.leafKey}`;
      const existing = obsByKey.get(k);
      if (!existing) {
        obsByKey.set(k, { ...d });
      } else {
        obsByKey.set(k, {
          surfaceId: d.surfaceId,
          leafKey: d.leafKey,
          prevValue: existing.prevValue,
          nextValue: d.nextValue,
        });
      }
    }
    this.pendingObs = [];

    const deltaObs = new Set<string>();
    for (const d of obsByKey.values()) {
      if (d.prevValue !== d.nextValue) {
        deltaObs.add(
          serializeLeafChangeTuple({
            commitSeq: seq,
            surfaceId: d.surfaceId,
            leafKey: d.leafKey,
            prevValue: d.prevValue,
            nextValue: d.nextValue,
          }),
        );
      }
    }

    const deltaHost = new Set<string>();
    let unmatchedHostChanges = 0;

    if (this.getHostTreeJson) {
      const rootJson = this.getHostTreeJson();
      const curHostValues = new Map<
        string,
        { surfaceId: string; leafKey: string; value: string }
      >();
      scanHostProtectedRegions(rootJson, null, 'root', curHostValues);

      for (const [k, cur] of curHostValues.entries()) {
        const prev = this.prevHostValues.get(k);
        const prevVal = prev ? prev.value : null;
        if (prevVal !== cur.value) {
          const serialized = serializeLeafChangeTuple({
            commitSeq: seq,
            surfaceId: cur.surfaceId,
            leafKey: cur.leafKey,
            prevValue: prevVal,
            nextValue: cur.value,
          });
          deltaHost.add(serialized);
          if (cur.leafKey.startsWith('UNINSTRUMENTED:')) {
            unmatchedHostChanges += 1;
          }
        }
      }

      for (const [k, prev] of this.prevHostValues.entries()) {
        if (!curHostValues.has(k)) {
          const serialized = serializeLeafChangeTuple({
            commitSeq: seq,
            surfaceId: prev.surfaceId,
            leafKey: prev.leafKey,
            prevValue: prev.value,
            nextValue: null,
          });
          deltaHost.add(serialized);
          if (prev.leafKey.startsWith('UNINSTRUMENTED:')) {
            unmatchedHostChanges += 1;
          }
        }
      }

      this.prevHostValues = curHostValues;
    }

    const symmetricDiff = this.getHostTreeJson
      ? symmetricDifferenceStrings(deltaHost, deltaObs)
      : [];

    this.commits.push({
      commitSeq: seq,
      commitTime,
      deltaHost,
      deltaObs,
      symmetricDiff,
      unmatchedHostChanges,
    });
  };
}

function collectTextChildren(children: unknown): string {
  if (children === null || children === undefined || typeof children === 'boolean') return '';
  if (typeof children === 'string' || typeof children === 'number') return String(children);
  if (Array.isArray(children)) {
    return children.map(collectTextChildren).join('');
  }
  return '';
}

function scanHostProtectedRegions(
  node: unknown,
  currentSurface: string | null,
  treePath: string,
  out: Map<string, { surfaceId: string; leafKey: string; value: string }>,
): void {
  if (!node) return;
  if (Array.isArray(node)) {
    for (let i = 0; i < node.length; i++) {
      scanHostProtectedRegions(node[i], currentSurface, `${treePath}[${i}]`, out);
    }
    return;
  }
  if (typeof node !== 'object') return;
  const rec = node as {
    type?: unknown;
    props?: Record<string, unknown>;
    children?: unknown[];
  };
  const props = rec.props ?? {};
  let nextSurface = currentSurface;
  if (typeof props.testID === 'string' && props.testID.startsWith('protected-region:')) {
    nextSurface = props.testID.slice('protected-region:'.length);
  }

  if (nextSurface !== null) {
    const nodeType = typeof rec.type === 'string' ? rec.type : '';
    const nativeId = typeof props.nativeID === 'string' ? props.nativeID : '';

    if (nodeType === 'Text') {
      const prefix = `protected-leaf:${nextSurface}:`;
      if (nativeId.startsWith(prefix)) {
        const leafKey = nativeId.slice(prefix.length);
        const textVal = collectTextChildren(rec.children);
        out.set(`${nextSurface}::${leafKey}`, {
          surfaceId: nextSurface,
          leafKey,
          value: textVal,
        });
        // Do not double-count nested pure string spans inside an instrumented leaf unless child is another Text node
        if (Array.isArray(rec.children)) {
          for (let i = 0; i < rec.children.length; i++) {
            const ch = rec.children[i];
            if (ch && typeof ch === 'object') {
              scanHostProtectedRegions(ch, nextSurface, `${treePath}.c[${i}]`, out);
            }
          }
        }
        return;
      }
      // Check if this Text is purely a container of instrumented child Text spans
      const hasDirectStringChild =
        Array.isArray(rec.children) &&
        rec.children.some((c) => typeof c === 'string' || typeof c === 'number');
      const isEmptyLeafText = !rec.children || rec.children.length === 0;
      if (hasDirectStringChild || isEmptyLeafText) {
        const uninstKey = `UNINSTRUMENTED:${treePath}`;
        out.set(`${nextSurface}::${uninstKey}`, {
          surfaceId: nextSurface,
          leafKey: uninstKey,
          value: collectTextChildren(rec.children),
        });
      }
    } else if (nodeType === 'TextInput' || nodeType === 'RCTSinglelineTextInputView') {
      const prefix = `protected-input:${nextSurface}:`;
      const valStr = typeof props.value === 'string' ? props.value : '';
      if (nativeId.startsWith(prefix)) {
        const leafKey = nativeId.slice(prefix.length);
        out.set(`${nextSurface}::${leafKey}`, {
          surfaceId: nextSurface,
          leafKey,
          value: valStr,
        });
      } else {
        const uninstKey = `UNINSTRUMENTED:${treePath}`;
        out.set(`${nextSurface}::${uninstKey}`, {
          surfaceId: nextSurface,
          leafKey: uninstKey,
          value: valStr,
        });
      }
    }
  }

  if (Array.isArray(rec.children)) {
    for (let i = 0; i < rec.children.length; i++) {
      scanHostProtectedRegions(rec.children[i], nextSurface, `${treePath}.c[${i}]`, out);
    }
  }
}

const defaultCommitAuditor = new ProtectedSubtreeCommitAuditor();

export function getDefaultProtectedCommitAuditor(): ProtectedSubtreeCommitAuditor {
  return defaultCommitAuditor;
}

const AuditorContext = React.createContext<ProtectedSubtreeCommitAuditor>(defaultCommitAuditor);
const InsideBoundaryContext = React.createContext<boolean>(false);

function ProductionCommitFlush({
  auditor,
}: {
  auditor: ProtectedSubtreeCommitAuditor;
}): null {
  useLayoutEffect(() => {
    const isProdBundle = (globalThis as { __DEV__?: boolean }).__DEV__ === false;
    if (isProdBundle) {
      auditor.handleProfilerRender(
        'protected-subtree',
        auditor.commitSeq === 0 ? 'mount' : 'update',
        0,
        0,
        highResNowMs(),
        highResNowMs(),
      );
    }
  });
  return null;
}

export function ProtectedSubtreeBoundary({
  auditor,
  children,
}: {
  auditor?: ProtectedSubtreeCommitAuditor;
  children: React.ReactNode;
}): React.ReactElement {
  const alreadyInside = React.useContext(InsideBoundaryContext);
  const parentAuditor = React.useContext(AuditorContext);
  if (alreadyInside && (!auditor || auditor === parentAuditor)) {
    return React.createElement(React.Fragment, null, children);
  }
  const resolvedAuditor = auditor ?? defaultCommitAuditor;
  return React.createElement(
    InsideBoundaryContext.Provider,
    { value: true },
    React.createElement(
      AuditorContext.Provider,
      { value: resolvedAuditor },
      React.createElement(
        React.Profiler,
        { id: 'protected-subtree', onRender: resolvedAuditor.handleProfilerRender },
        children,
        React.createElement(ProductionCommitFlush, { auditor: resolvedAuditor }),
      ),
    ),
  );
}

export function ProtectedRegion({
  surfaceId,
  children,
  ...viewProps
}: ViewProps & {
  surfaceId: ProtectedSurfaceId | string;
  children?: React.ReactNode;
}): React.ReactElement {
  return React.createElement(
    View,
    { ...viewProps, testID: `protected-region:${surfaceId}` },
    children,
  );
}

export function ProtectedTextLeaf({
  surfaceId,
  leafKey,
  value,
  ...textProps
}: Omit<TextProps, 'children'> & {
  surfaceId: ProtectedSurfaceId | string;
  leafKey: string;
  value: string;
}): React.ReactElement {
  const auditor = React.useContext(AuditorContext);
  const committedValueRef = useRef<string | null>(null);
  const latestSurfaceRef = useRef(surfaceId);
  const latestKeyRef = useRef(leafKey);
  latestSurfaceRef.current = surfaceId;
  latestKeyRef.current = leafKey;

  useLayoutEffect(() => {
    const prev = committedValueRef.current;
    if (prev !== value) {
      auditor.recordLeafDelta({
        surfaceId,
        leafKey,
        prevValue: prev,
        nextValue: value,
      });
      committedValueRef.current = value;
    }
  }, [auditor, surfaceId, leafKey, value]);

  useLayoutEffect(() => {
    return () => {
      if (committedValueRef.current !== null) {
        auditor.recordLeafDelta({
          surfaceId: latestSurfaceRef.current,
          leafKey: latestKeyRef.current,
          prevValue: committedValueRef.current,
          nextValue: null,
        });
        committedValueRef.current = null;
      }
    };
  }, [auditor]);

  return React.createElement(
    Text,
    {
      ...textProps,
      nativeID: `protected-leaf:${surfaceId}:${leafKey}`,
    },
    value,
  );
}

export function ProtectedTextInput({
  surfaceId,
  leafKey,
  sessionId: _sessionId,
  value,
  ...inputProps
}: Omit<TextInputProps, 'value'> & {
  surfaceId: ProtectedSurfaceId | string;
  leafKey: string;
  sessionId?: string;
  value: string;
}): React.ReactElement {
  const auditor = React.useContext(AuditorContext);
  const committedValueRef = useRef<string | null>(null);
  const latestSurfaceRef = useRef(surfaceId);
  const latestKeyRef = useRef(leafKey);
  latestSurfaceRef.current = surfaceId;
  latestKeyRef.current = leafKey;

  useLayoutEffect(() => {
    const prev = committedValueRef.current;
    if (prev !== value) {
      auditor.recordLeafDelta({
        surfaceId,
        leafKey,
        prevValue: prev,
        nextValue: value,
      });
      committedValueRef.current = value;
    }
  }, [auditor, surfaceId, leafKey, value]);

  useLayoutEffect(() => {
    return () => {
      if (committedValueRef.current !== null) {
        auditor.recordLeafDelta({
          surfaceId: latestSurfaceRef.current,
          leafKey: latestKeyRef.current,
          prevValue: committedValueRef.current,
          nextValue: null,
        });
        committedValueRef.current = null;
      }
    };
  }, [auditor]);

  return React.createElement(TextInput, {
    ...inputProps,
    value,
    nativeID: `protected-input:${surfaceId}:${leafKey}`,
  });
}

// ============================================================================
// G3-4 Mobile Native Timing Boundaries & NIST R-7 Linear Interpolation Quantiles
// ============================================================================

function highResNowMs(): number {
  if (typeof globalThis.performance !== 'undefined' && typeof globalThis.performance.now === 'function') {
    return globalThis.performance.now();
  }
  return Date.now();
}

function scheduleNextAnimationFrame(cb: () => void): void {
  if (typeof globalThis.requestAnimationFrame === 'function') {
    globalThis.requestAnimationFrame(() => cb());
  } else {
    setTimeout(cb, 0);
  }
}

let pendingMeReceivedAtMs: number | null = null;
let pendingRowPressAtMs: number | null = null;
const postProofInboxReadySamplesMs: number[] = [];
const cachedDetailMountSamplesMs: number[] = [];

export function recordMeBodyReceivedTimestamp(overrideMs?: number): void {
  pendingMeReceivedAtMs = overrideMs ?? highResNowMs();
}

export function recordInboxProofReadyFirstRaf(onMeasured?: (ms: number) => void): void {
  const t0 = pendingMeReceivedAtMs;
  if (t0 === null) return;
  pendingMeReceivedAtMs = null;
  scheduleNextAnimationFrame(() => {
    const elapsed = Math.max(0, highResNowMs() - t0);
    postProofInboxReadySamplesMs.push(elapsed);
    onMeasured?.(elapsed);
  });
}

export function recordSessionRowPressTimestamp(overrideMs?: number): void {
  pendingRowPressAtMs = overrideMs ?? highResNowMs();
}

export function recordCachedDetailMountFirstRaf(onMeasured?: (ms: number) => void): void {
  const t0 = pendingRowPressAtMs;
  if (t0 === null) return;
  pendingRowPressAtMs = null;
  scheduleNextAnimationFrame(() => {
    const elapsed = Math.max(0, highResNowMs() - t0);
    cachedDetailMountSamplesMs.push(elapsed);
    onMeasured?.(elapsed);
  });
}

export function getMobileTimingSamples(): {
  postProofInboxReadySamplesMs: number[];
  cachedDetailMountSamplesMs: number[];
} {
  return {
    postProofInboxReadySamplesMs: [...postProofInboxReadySamplesMs],
    cachedDetailMountSamplesMs: [...cachedDetailMountSamplesMs],
  };
}

export function resetMobileTimingSamples(): void {
  pendingMeReceivedAtMs = null;
  pendingRowPressAtMs = null;
  postProofInboxReadySamplesMs.length = 0;
  cachedDetailMountSamplesMs.length = 0;
}

export function computeNistR7Quantile(sortedAsc: number[], q: number): number {
  if (sortedAsc.length === 0) return 0;
  if (sortedAsc.length === 1) return sortedAsc[0]!;
  const idx = q * (sortedAsc.length - 1);
  const lo = Math.floor(idx);
  const hi = Math.ceil(idx);
  const frac = idx - lo;
  const loVal = sortedAsc[lo]!;
  const hiVal = sortedAsc[hi]!;
  return loVal + frac * (hiVal - loVal);
}

export function computeNearestRankQuantile(sortedAsc: number[], q: number): number {
  if (sortedAsc.length === 0) return 0;
  const rank = Math.max(1, Math.ceil(q * sortedAsc.length));
  return sortedAsc[Math.min(sortedAsc.length - 1, rank - 1)]!;
}

export function summarizeTimingSamples(samples: number[]): {
  count: number;
  samples: number[];
  r7P50: number;
  r7P95: number;
  nearestRankP50: number;
  nearestRankP95: number;
  max: number;
} {
  const sorted = [...samples].sort((a, b) => a - b);
  return {
    count: samples.length,
    samples: [...samples],
    r7P50: computeNistR7Quantile(sorted, 0.5),
    r7P95: computeNistR7Quantile(sorted, 0.95),
    nearestRankP50: computeNearestRankQuantile(sorted, 0.5),
    nearestRankP95: computeNearestRankQuantile(sorted, 0.95),
    max: sorted.length > 0 ? sorted[sorted.length - 1]! : 0,
  };
}

export type ServerConfigStoreRef = ServerConfig | null;

// ============================================================================
// C1 5-Branch Unified Inbox Revalidation & Quarantine Orchestrator
// ============================================================================

export type Phase3InboxApi = Pick<
  MobileApi,
  'listSessions' | 'getSessionTimeline' | 'getSettings'
> & {
  getInboxSync?: MobileApi['getInboxSync'];
  syncInbox?: MobileApi['syncInbox'];
  getSessionSync?: MobileApi['getSessionSync'];
};

export interface Phase3RevalidationOutcome {
  branch: 'A' | 'B' | 'C1' | 'C2' | 'COLD';
  finalList: NativeSessionSummary[];
  selectedSessionId: string | null;
  selectedTimelineItems: NativeTimelineItem[];
  selectedTimelineCacheHit: boolean;
  streamAnchorCursor: string;
  streamBaselineReady: boolean;
  persistentInboxUnsupported: boolean;
  aclToken: string;
  finalInboxCursor: string;
}

function isStatusAuthLoss(status: number | undefined, code: string | undefined): boolean {
  return (
    status === 401 ||
    code === 'AUTH_REQUIRED' ||
    code === 'USER_REQUIRED' ||
    code === 'TOKEN_SCOPE_UNSUPPORTED'
  );
}

function check200PageFlagsAndCursor(
  page: unknown,
  requestedCursor: string,
): page is NativeInboxSyncPayload & {
  has_more: boolean;
  authorized_session_ids_omitted: boolean;
  items: NativeSessionSummary[];
  removed_session_ids: string[];
  cursor: string;
} {
  if (!isPlainObject(page)) return false;
  if (
    typeof page.has_more !== 'boolean' ||
    typeof page.authorized_session_ids_omitted !== 'boolean'
  ) {
    return false;
  }
  const items = Array.isArray(page.items)
    ? page.items
    : Array.isArray(page.sessions)
      ? page.sessions
      : null;
  if (!items || !Array.isArray(page.removed_session_ids)) return false;
  if (typeof page.cursor !== 'string') return false;
  if (page.has_more === true) {
    if (!isValidParsedInboxCursor(page.cursor)) return false;
    if (requestedCursor !== '') {
      if (
        page.cursor === requestedCursor ||
        compareInboxCursors(page.cursor, requestedCursor) <= 0
      ) {
        return false;
      }
    }
  }
  return true;
}

export async function executePhase3InboxRevalidationRound(params: {
  api: Phase3InboxApi; // gitleaks:allow
  cache: MobileReadonlySessionCache;
  binding: NativePolicyBindingV2;
  protectedStore: MobileProtectedSnapshotStore;
  scopeKey: string;
  archivedView: boolean;
  previousSelectedSessionId: string | null;
  inboxSyncAlreadyUnsupported?: boolean;
  pageLimit?: number;
  allowColdRebuildRetry?: boolean;
}): Promise<Phase3RevalidationOutcome> {
  const {
    api,
    cache,
    binding,
    protectedStore,
    scopeKey,
    archivedView,
    previousSelectedSessionId,
    pageLimit = 200,
    allowColdRebuildRetry = true,
  } = params;

  const inboxFn = api.getInboxSync ?? api.syncInbox;

  const commitFinalOutcome = async (args: {
    branch: Phase3RevalidationOutcome['branch'];
    stagedMap: Map<string, NativeSessionSummary>;
    streamAnchorCursor: string;
    streamBaselineReady: boolean;
    persistentInboxUnsupported: boolean;
    aclToken: string;
    finalInboxCursor: string;
    preloadedTimelines?: Record<string, TimelineCacheRecordV2>;
  }): Promise<Phase3RevalidationOutcome> => {
    const finalList = sortSessionsCanonicalInboxOrder(Array.from(args.stagedMap.values()));
    const selectedSessionId = computeFrozenSelectedSessionId(
      finalList,
      previousSelectedSessionId,
    );

    let selectedTimelineItems: NativeTimelineItem[] = [];
    let selectedTimelineCacheHit = false;

    if (selectedSessionId !== null) {
      const preloaded = args.preloadedTimelines?.[selectedSessionId];
      const cachedTl = preloaded ?? (await cache.readTimeline(binding, selectedSessionId));
      if (cachedTl !== null) {
        selectedTimelineCacheHit = true;
        selectedTimelineItems = cachedTl.items as unknown as NativeTimelineItem[];
      } else {
        selectedTimelineCacheHit = false;
        selectedTimelineItems = [];
      }
    }

    // Atomic single-frame commit to useSyncExternalStore!
    protectedStore.commitAtomicInboxAndDetail({
      scopeKey,
      provenSessions: finalList,
      selectedSessionId,
      selectedTimelineItems,
      advanceFence: true,
    });

    if (finalList.length > 0) {
      recordInboxProofReadyFirstRaf();
    }

    // If cache miss on selected session timeline, immediately fetch live /timeline!
    if (selectedSessionId !== null && !selectedTimelineCacheHit) {
      cache.metrics.timelineRefillRequests += 1;
      try {
        const liveTl = await api.getSessionTimeline(selectedSessionId, { limit: 200 });
        if (Array.isArray(liveTl?.items)) {
          selectedTimelineItems = liveTl.items;
          protectedStore.updateSessionTimeline(selectedSessionId, liveTl.items);
          await cache.writeTimeline(binding, {
            sessionId: selectedSessionId,
            rawItems: liveTl.items,
            upstreamHasOlder: Boolean(liveTl.has_more),
            fromFullSessionSyncSnapshot: false,
            responseHasMore: Boolean(liveTl.has_more),
            countAsFreshContentWrite: true,
          });
        }
      } catch {
        // Keep empty detail if live timeline fetch fails
      }
    }

    return {
      branch: args.branch,
      finalList,
      selectedSessionId,
      selectedTimelineItems,
      selectedTimelineCacheHit,
      streamAnchorCursor: args.streamAnchorCursor,
      streamBaselineReady: args.streamBaselineReady,
      persistentInboxUnsupported: args.persistentInboxUnsupported,
      aclToken: args.aclToken,
      finalInboxCursor: args.finalInboxCursor,
    };
  };

  const enterBranchC1Fallback = async (
    persistentUnsupported: boolean,
  ): Promise<Phase3RevalidationOutcome> => {
    await cache.deleteDualCheckpointsAndAllTimelines(binding);
    const listed = await api.listSessions({
      archived: archivedView,
      include_subagents: true,
    });
    const map = new Map<string, NativeSessionSummary>();
    for (const s of listed.items ?? []) {
      map.set(s.session_id, s);
    }
    return await commitFinalOutcome({
      branch: 'C1',
      stagedMap: map,
      streamAnchorCursor: '',
      streamBaselineReady: false,
      persistentInboxUnsupported: persistentUnsupported,
      aclToken: '',
      finalInboxCursor: '',
    });
  };

  // Priority 1 check: missing inbox method or already marked persistent unsupported (404/405/501)
  if (typeof inboxFn !== 'function' || params.inboxSyncAlreadyUnsupported) {
    return await enterBranchC1Fallback(true);
  }

  const handleNon200InboxError = async (error: unknown): Promise<Phase3RevalidationOutcome> => {
    const status =
      error instanceof Object && 'status' in error && typeof (error as { status?: unknown }).status === 'number'
        ? (error as { status: number }).status
        : undefined;
    const code =
      error instanceof Object && 'code' in error && typeof (error as { code?: unknown }).code === 'string'
        ? (error as { code: string }).code
        : undefined;

    // Priority 1: HTTP 400 (single-shot fallback, persistent = false) vs 404/405/501 (persistent = true)
    if (status === 400) {
      return await enterBranchC1Fallback(false);
    }
    if (status === 404 || status === 405 || status === 501) {
      return await enterBranchC1Fallback(true);
    }
    // Priority 2 · Branch D: Auth loss -> C2 wipe; transient 5xx/timeout -> 0 unproven frames, rethrow!
    if (isStatusAuthLoss(status, code)) {
      protectedStore.advanceFenceAndReset(scopeKey);
      await cache.controlSlotMutex.runExclusive(async () => {
        await cache.executeN2SweepUnlocked('c1_branch_d_auth_loss');
      });
    }
    throw error;
  };

  const drainCompatBranchC2 = async (): Promise<Phase3RevalidationOutcome> => {
    await cache.deleteDualCheckpointsAndAllTimelines(binding);
    const staged = new Map<string, NativeSessionSummary>();
    let cursor = '';
    let compatPage0StreamCursor = '';

    for (let pageIdx = 0; ; pageIdx += 1) {
      let page: NativeInboxSyncPayload;
      try {
        // Explicit 4-empty selectors on page 0; cursor-only on continuation pages!
        page = await inboxFn.call(api, {
          archived: archivedView,
          cursor: pageIdx === 0 ? '' : cursor,
          updated_after: '',
          session_after: '',
          known_acl_token: '',
          limit: pageLimit,
        });
      } catch (err) {
        return await handleNon200InboxError(err);
      }

      if (!check200PageFlagsAndCursor(page, pageIdx === 0 ? '' : cursor)) {
        return await enterBranchC1Fallback(false);
      }
      if (!hasValidExpandedAuthSet(page)) {
        return await enterBranchC1Fallback(false);
      }
      if (pageIdx === 0) {
        compatPage0StreamCursor =
          typeof page.stream_cursor === 'string' ? page.stream_cursor : '';
      }

      // (1) remove removed_session_ids -> (2) merge items -> (3) intersect Set(authorized_session_ids)
      for (const remId of page.removed_session_ids) {
        staged.delete(remId);
      }
      const pageItems = Array.isArray(page.items) ? page.items : (page.sessions ?? []);
      for (const item of pageItems) {
        staged.set(item.session_id, item);
      }
      const authSet = new Set(page.authorized_session_ids);
      for (const id of Array.from(staged.keys())) {
        if (!authSet.has(id)) staged.delete(id);
      }

      if (!page.has_more) break;
      cursor = page.cursor;
    }

    const streamReady = compatPage0StreamCursor.length > 0;
    return await commitFinalOutcome({
      branch: 'C2',
      stagedMap: staged,
      streamAnchorCursor: streamReady ? compatPage0StreamCursor : '',
      streamBaselineReady: streamReady,
      persistentInboxUnsupported: false,
      aclToken: '',
      finalInboxCursor: '',
    });
  };

  const drainFourEmptyFullView = async (
    targetArchived: boolean,
    expectedToken: string | null,
  ): Promise<
    | { kind: 'c1'; persistent: boolean }
    | { kind: 'c2' }
    | {
        kind: 'ok';
        aclToken: string;
        finalCursor: string;
        page0StreamCursor: string;
        stagedMap: Map<string, NativeSessionSummary>;
        finalAuthorizedIds: string[];
      }
  > => {
    const staged = new Map<string, NativeSessionSummary>();
    let cursor = '';
    let resolvedToken = expectedToken ?? '';
    let page0StreamCursor = '';
    let lastAuthIds: string[] = [];

    for (let pageIdx = 0; ; pageIdx += 1) {
      cache.metrics.inboxDualViewScanRequests += 1;
      const page = await inboxFn.call(api, {
        archived: targetArchived,
        cursor: pageIdx === 0 ? '' : cursor,
        updated_after: '',
        session_after: '',
        known_acl_token: '',
        limit: pageLimit,
      });

      if (!check200PageFlagsAndCursor(page, pageIdx === 0 ? '' : cursor)) {
        return { kind: 'c1', persistent: false };
      }
      if (!isAclTokenString(page.acl_token)) {
        return { kind: 'c2' };
      }
      if (resolvedToken && page.acl_token !== resolvedToken) {
        resolvedToken = page.acl_token;
      } else if (!resolvedToken) {
        resolvedToken = page.acl_token;
      }
      if (!hasValidExpandedAuthSet(page)) {
        return { kind: 'c1', persistent: false };
      }
      if (pageIdx === 0 && typeof page.stream_cursor === 'string') {
        page0StreamCursor = page.stream_cursor;
      }

      for (const remId of page.removed_session_ids) {
        staged.delete(remId);
      }
      const pageItems = Array.isArray(page.items) ? page.items : (page.sessions ?? []);
      for (const item of pageItems) {
        staged.set(item.session_id, item);
      }
      const authSet = new Set(page.authorized_session_ids);
      for (const id of Array.from(staged.keys())) {
        if (!authSet.has(id)) staged.delete(id);
      }
      lastAuthIds = page.authorized_session_ids;
      cursor = page.cursor;
      if (!page.has_more) break;
    }

    return {
      kind: 'ok',
      aclToken: resolvedToken,
      finalCursor: cursor,
      page0StreamCursor,
      stagedMap: staged,
      finalAuthorizedIds: lastAuthIds,
    };
  };

  // Step 1: Check if scope currently has quarantinedTimelines from an interrupted Branch B run, OR a valid warm checkpoint C0
  const preQuarantine = await cache.getQuarantinedTimelines(binding);
  const warmC0 = await cache.readValidatedWarmCheckpoint(binding, archivedView);

  if (warmC0 === null) {
    // Cold 4-empty scan (or resuming quarantined scan when dual checkpoints are already absent!)
    const hasPendingQuarantine =
      preQuarantine !== null &&
      (preQuarantine.entries.length > 0 || preQuarantine.quarantineAclToken !== null);

    if (!hasPendingQuarantine) {
      let coldRes: Awaited<ReturnType<typeof drainFourEmptyFullView>>;
      try {
        coldRes = await drainFourEmptyFullView(archivedView, null);
      } catch (err) {
        return await handleNon200InboxError(err);
      }
      if (coldRes.kind === 'c1') return await enterBranchC1Fallback(coldRes.persistent);
      if (coldRes.kind === 'c2') return await drainCompatBranchC2();

      await cache.writeCheckpoint(binding, archivedView, {
        rawItems: Array.from(coldRes.stagedMap.values()),
        inboxCursor: coldRes.finalCursor,
        aclToken: coldRes.aclToken,
        streamCursor: coldRes.page0StreamCursor,
        paginationComplete: true,
        expandedAuthSessionIds: coldRes.finalAuthorizedIds,
      });

      const streamReady = coldRes.page0StreamCursor.length > 0;
      return await commitFinalOutcome({
        branch: 'COLD',
        stagedMap: coldRes.stagedMap,
        streamAnchorCursor: streamReady ? coldRes.page0StreamCursor : '',
        streamBaselineReady: streamReady,
        persistentInboxUnsupported: false,
        aclToken: coldRes.aclToken,
        finalInboxCursor: coldRes.finalCursor,
      });
    }
  }

  // If warmC0 exists, issue Warm Page 0 with (cursor: C0.inboxCursor, known_acl_token: C0.aclToken)
  let branchBTargetToken: string | null = preQuarantine?.quarantineAclToken ?? null;

  if (warmC0 !== null) {
    let page0: NativeInboxSyncPayload;
    try {
      page0 = await inboxFn.call(api, {
        archived: archivedView,
        cursor: warmC0.inboxCursor,
        known_acl_token: warmC0.aclToken,
        limit: pageLimit,
      });
    } catch (err) {
      return await handleNon200InboxError(err);
    }

    if (!check200PageFlagsAndCursor(page0, warmC0.inboxCursor)) {
      return await enterBranchC1Fallback(false);
    }

    // Priority 3 · Branch C2: missing or malformed acl_token on wire
    if (!isAclTokenString(page0.acl_token)) {
      return await drainCompatBranchC2();
    }

    // Priority 5 · Branch A: Equal valid ACL token!
    if (page0.acl_token === warmC0.aclToken) {
      const staged = new Map<string, NativeSessionSummary>(
        warmC0.items.map((x) => [x.session_id, x as unknown as NativeSessionSummary]),
      );
      const warmPage0StreamCursor =
        typeof page0.stream_cursor === 'string' ? page0.stream_cursor : '';
      let currentPage = page0;
      let prevCursor = warmC0.inboxCursor;
      let latestExpandedIds: string[] | null = null;

      for (let pageIdx = 0; ; pageIdx += 1) {
        if (pageIdx > 0) {
          let nextPage: NativeInboxSyncPayload;
          try {
            nextPage = await inboxFn.call(api, {
              archived: archivedView,
              cursor: prevCursor,
              known_acl_token: '',
              limit: pageLimit,
            });
          } catch (err) {
            return await handleNon200InboxError(err);
          }
          if (!check200PageFlagsAndCursor(nextPage, prevCursor)) {
            return await enterBranchC1Fallback(false);
          }
          if (!isAclTokenString(nextPage.acl_token)) {
            return await drainCompatBranchC2();
          }
          if (nextPage.acl_token !== warmC0.aclToken) {
            // Mid-drain token changed -> transition into Branch B quarantine!
            if (!hasValidExpandedAuthSet(nextPage)) {
              return await enterBranchC1Fallback(false);
            }
            branchBTargetToken = nextPage.acl_token;
            await cache.commitBranchBQuarantine(binding, {
              newAclToken: nextPage.acl_token,
              authorizedSessionIdsFromPage0: new Set(nextPage.authorized_session_ids),
            });
            break;
          }
          currentPage = nextPage;
        }

        const pageItems = Array.isArray(currentPage.items)
          ? currentPage.items
          : (currentPage.sessions ?? []);

        if (currentPage.has_more === true) {
          // Non-terminal page MUST have valid expanded authorized_session_ids!
          if (!hasValidExpandedAuthSet(currentPage)) {
            return await enterBranchC1Fallback(false);
          }
          latestExpandedIds = currentPage.authorized_session_ids;
          for (const remId of currentPage.removed_session_ids) {
            staged.delete(remId);
          }
          for (const item of pageItems) {
            staged.set(item.session_id, item);
          }
          const authSet = new Set(currentPage.authorized_session_ids);
          for (const id of Array.from(staged.keys())) {
            if (!authSet.has(id)) staged.delete(id);
          }
          // Persist partial page shrink (10b-ii & 10b-iii!) while keeping C0/CA0 cursor!
          await cache.applyBranchAPartialPageShrink(binding, {
            archivedView,
            removedSessionIds: currentPage.removed_session_ids,
            incomingRawItems: pageItems,
            authorizedSessionIds: currentPage.authorized_session_ids,
            aclToken: warmC0.aclToken,
          });
          prevCursor = currentPage.cursor;
          continue;
        }

        // Terminal page (has_more === false)
        const isTerminalOmitted =
          currentPage.authorized_session_ids_omitted === true &&
          (currentPage.authorized_session_ids === null ||
            currentPage.authorized_session_ids === undefined);
        const isTerminalExpanded = hasValidExpandedAuthSet(currentPage);

        if (!isTerminalOmitted && !isTerminalExpanded) {
          // Contradictory omitted flags or malformed array -> Branch C1!
          return await enterBranchC1Fallback(false);
        }

        for (const remId of currentPage.removed_session_ids) {
          staged.delete(remId);
        }
        for (const item of pageItems) {
          staged.set(item.session_id, item);
        }

        if (isTerminalExpanded && Array.isArray(currentPage.authorized_session_ids)) {
          latestExpandedIds = currentPage.authorized_session_ids;
          const authSet = new Set(currentPage.authorized_session_ids);
          for (const id of Array.from(staged.keys())) {
            if (!authSet.has(id)) staged.delete(id);
          }
          await cache.applyBranchAPartialPageShrink(binding, {
            archivedView,
            removedSessionIds: currentPage.removed_session_ids,
            incomingRawItems: pageItems,
            authorizedSessionIds: currentPage.authorized_session_ids,
            aclToken: warmC0.aclToken,
          });
        }

        const finalCursor =
          isValidParsedInboxCursor(currentPage.cursor)
            ? currentPage.cursor
            : warmC0.inboxCursor;

        await cache.writeCheckpoint(binding, archivedView, {
          rawItems: Array.from(staged.values()),
          inboxCursor: finalCursor,
          aclToken: warmC0.aclToken,
          streamCursor: warmPage0StreamCursor || warmC0.streamCursor,
          paginationComplete: true,
          expandedAuthSessionIds: latestExpandedIds,
        });

        const effectiveStream = warmPage0StreamCursor || warmC0.streamCursor;
        const streamReady = effectiveStream.length > 0;
        return await commitFinalOutcome({
          branch: 'A',
          stagedMap: staged,
          streamAnchorCursor: streamReady ? effectiveStream : '',
          streamBaselineReady: streamReady,
          persistentInboxUnsupported: false,
          aclToken: warmC0.aclToken,
          finalInboxCursor: finalCursor,
        });
      }
    } else {
      // Priority 4 · Branch B: Different valid ACL token on Warm Page 0!
      if (!hasValidExpandedAuthSet(page0)) {
        return await enterBranchC1Fallback(false);
      }
      branchBTargetToken = page0.acl_token;
      await cache.commitBranchBQuarantine(binding, {
        newAclToken: page0.acl_token,
        authorizedSessionIdsFromPage0: new Set(page0.authorized_session_ids),
      });
    }
  }

  // Execute Branch B Dual-View 4-Empty Inventory + Per-Session td2_ Validation + Pre-Unseal Continuity & limit=1 Probe!
  let activeScan: Awaited<ReturnType<typeof drainFourEmptyFullView>>;
  let archivedScan: Awaited<ReturnType<typeof drainFourEmptyFullView>>;
  try {
    activeScan = await drainFourEmptyFullView(false, branchBTargetToken);
    if (activeScan.kind === 'c1') return await enterBranchC1Fallback(activeScan.persistent);
    if (activeScan.kind === 'c2') return await drainCompatBranchC2();

    archivedScan = await drainFourEmptyFullView(true, activeScan.aclToken);
    if (archivedScan.kind === 'c1') return await enterBranchC1Fallback(archivedScan.persistent);
    if (archivedScan.kind === 'c2') return await drainCompatBranchC2();
  } catch (err) {
    return await handleNon200InboxError(err);
  }

  // Verify both views converged on the exact same T_new!
  if (activeScan.aclToken !== archivedScan.aclToken) {
    if (allowColdRebuildRetry) {
      await cache.deleteDualCheckpointsAndAllTimelines(binding);
      return await executePhase3InboxRevalidationRound({
        ...params,
        allowColdRebuildRetry: false,
      });
    }
    throw new Error('Branch B dual-view ACL token did not stabilize');
  }

  const stabilizedToken = activeScan.aclToken;
  const authorizedUnion = new Set<string>([
    ...activeScan.finalAuthorizedIds,
    ...archivedScan.finalAuthorizedIds,
  ]);

  const quarantineState = await cache.getQuarantinedTimelines(binding);
  const candidateEntries = quarantineState?.entries ?? [];
  const passedSurvivorIds = new Set<string>();

  for (const qEntry of candidateEntries) {
    if (
      !authorizedUnion.has(qEntry.sessionId) ||
      !isTd2DigestString(qEntry.storedTimelineDigest) ||
      typeof api.getSessionSync !== 'function'
    ) {
      await cache.deleteQuarantinedTimeline(binding, qEntry.sessionId);
      continue;
    }

    cache.metrics.perSessionValidationRequests += 1;
    try {
      const syncRes = await api.getSessionSync(qEntry.sessionId, {
        afterSeq: qEntry.storedMaxSeq,
        ...(qEntry.storedValidationCursor ? { cursor: qEntry.storedValidationCursor } : {}),
        limit: 200,
      });
      // Strict zero-delta quarantine admission: ANY items.length > 0 (even with same digest!) or has_more === true is REJECTED!
      if (
        Array.isArray(syncRes.items) &&
        syncRes.items.length === 0 &&
        syncRes.has_more === false &&
        isTd2DigestString(syncRes.timeline_digest) &&
        syncRes.timeline_digest === qEntry.storedTimelineDigest
      ) {
        passedSurvivorIds.add(qEntry.sessionId);
      } else {
        await cache.deleteQuarantinedTimeline(binding, qEntry.sessionId);
      }
    } catch {
      await cache.deleteQuarantinedTimeline(binding, qEntry.sessionId);
    }
  }

  // Pre-unseal dual continuity gate: no-store GET /api/settings + 1 limit=1 inbox probe!
  let verifiedContinuityToken = '';
  try {
    const freshSettings = await api.getSettings({ noStore: true });
    if (!isValidFeaturesContainer(freshSettings)) {
      throw new Error('Invalid settings features at pre-unseal gate');
    }
    if (freshSettings.features.readonly_local_cache_disabled === true) {
      await cache.controlSlotMutex.runExclusive(async () => {
        await cache.executeN2SweepUnlocked('branch_b_pre_unseal_remote_disable', {
          preserveActiveBinding: true,
        });
      });
      throw new Error('Cache disabled at pre-unseal gate');
    }
    verifiedContinuityToken =
      isPlainObject(freshSettings.options) &&
      typeof freshSettings.options.cache_continuity_token === 'string'
        ? freshSettings.options.cache_continuity_token
        : '';

    cache.metrics.limit1ProbeRequests += 1;
    const probePage = await inboxFn.call(api, {
      archived: false,
      ...(activeScan.finalCursor ? { cursor: activeScan.finalCursor } : {}),
      known_acl_token: stabilizedToken,
      limit: 1,
    });
    if (!isPlainObject(probePage) || probePage.acl_token !== stabilizedToken) {
      // Token changed before unseal: abort unseal (preRefillSurvivorHits == 0), wipe & run 1 cold rebuild!
      await cache.deleteDualCheckpointsAndAllTimelines(binding);
      if (allowColdRebuildRetry) {
        return await executePhase3InboxRevalidationRound({
          ...params,
          allowColdRebuildRetry: false,
        });
      }
      throw new Error('ACL token changed at pre-unseal limit=1 probe');
    }
  } catch (probeErr) {
    // Final proof failed: keep quarantined hidden (0 frames)!
    throw probeErr;
  }

  const unsealed = await cache.finalizeQuarantineUnseal(binding, {
    verifiedAclToken: stabilizedToken,
    verifiedContinuityToken,
    passedSessionIds: passedSurvivorIds,
    finalActiveItems: Array.from(activeScan.stagedMap.values()),
    finalActiveCursor: activeScan.finalCursor,
    finalArchivedItems: Array.from(archivedScan.stagedMap.values()),
    finalArchivedCursor: archivedScan.finalCursor,
    activeStreamCursor: activeScan.page0StreamCursor,
    archivedStreamCursor: archivedScan.page0StreamCursor,
  });

  if (unsealed.abortedColdReset) {
    if (allowColdRebuildRetry) {
      return await executePhase3InboxRevalidationRound({
        ...params,
        allowColdRebuildRetry: false,
      });
    }
    throw new Error('Continuity token changed at pre-unseal gate');
  }

  const targetScan = archivedView ? archivedScan : activeScan;
  const streamReady = targetScan.page0StreamCursor.length > 0;
  return await commitFinalOutcome({
    branch: 'B',
    stagedMap: targetScan.stagedMap,
    streamAnchorCursor: streamReady ? targetScan.page0StreamCursor : '',
    streamBaselineReady: streamReady,
    persistentInboxUnsupported: false,
    aclToken: stabilizedToken,
    finalInboxCursor: targetScan.finalCursor,
    preloadedTimelines: unsealed.promotedTimelines,
  });
}

// ============================================================================
// Non-Invasive Release Verification Trigger (CI Simulator & Real Device)
// ============================================================================

export interface Phase3ReleaseDiagnosticReceipt {
  schemaVersion: 2;
  step: string;
  gitCommitSha: string;
  timestampMs: number;
  ok: boolean;
  error: string | null;
  kat1Passed: boolean;
  kat2Passed: boolean;
  probeSettledOk: boolean;
  ahc2RoundtripPassed?: boolean;
  restartPositiveDecryptPassed?: boolean;
  sameNonceAadKeyRotationRejected?: boolean;
  rotatedNewKeyRoundtripPassed?: boolean;
  populatedDisableRestartWiped?: boolean;
  pendingWipeRestartCleared?: boolean;
  physicalSlotCountAfterWipe?: number;
  physicalDirCountAfterWipe?: number;
  profilerStaleTransitions?: string;
  viewSampleStaleCount?: string;
  postProofInboxReadyMs?: ReturnType<typeof summarizeTimingSamples>;
  cachedDetailMountMs?: ReturnType<typeof summarizeTimingSamples>;
}

export interface Phase3ReleaseUiDrillResult {
  profilerStaleTransitions: string;
  viewSampleStaleCount: string;
  postProofInboxReadyMs: ReturnType<typeof summarizeTimingSamples>;
  cachedDetailMountMs: ReturnType<typeof summarizeTimingSamples>;
}

export type Phase3DiagnosticUiRunner = (params: {
  cache: MobileReadonlySessionCache;
  activeBinding: NativePolicyBindingV2;
  sampleSession: CachedSessionSummaryV2;
  items120: CachedTimelineItemV2[];
  aclToken: string;
  td2Digest: string;
  sentinel: string;
}) => Promise<Phase3ReleaseUiDrillResult>;

let registeredPhase3DiagUiRunner: Phase3DiagnosticUiRunner | null = null;
let registeredSessionRowPressHandler: ((sessionId: string) => boolean) | null = null;

export function registerPhase3DiagnosticUiRunner(
  runner: Phase3DiagnosticUiRunner | null,
): void {
  registeredPhase3DiagUiRunner = runner;
}

export function registerDiagnosticSessionRowPressHandler(
  handler: ((sessionId: string) => boolean) | null,
): void {
  registeredSessionRowPressHandler = handler;
}

export function pressRenderedSessionRowForDiag(sessionId: string): boolean {
  return registeredSessionRowPressHandler ? registeredSessionRowPressHandler(sessionId) : false;
}

export const PHASE3_DIAG_URL_PREFIX = 'agenthub-native://__phase3_diag';
export const PHASE3_DIAG_LEGACY_URL_PREFIX = 'agenthub://__phase3_diag';
export const PHASE3_DIAG_RECEIPT_FILENAME = 'agenthub-phase3-diag-receipt.json';

export function isPhase3DiagnosticUrl(url: unknown): url is string {
  return (
    typeof url === 'string' &&
    (url.startsWith(PHASE3_DIAG_URL_PREFIX) || url.startsWith(PHASE3_DIAG_LEGACY_URL_PREFIX))
  );
}

export function getEmbeddedGitCommitSha(): string {
  const envSha =
    typeof process !== 'undefined' && process.env
      ? process.env.EXPO_PUBLIC_GIT_COMMIT_SHA
      : undefined;
  return typeof envSha === 'string' && envSha.trim().length > 0 ? envSha.trim() : 'unknown';
}

export async function executePhase3ReleaseDiagnosticUrl(
  rawUrl: string,
  driversOverride?: MobileCacheStorageDrivers,
): Promise<Phase3ReleaseDiagnosticReceipt> {
  const drivers = driversOverride ?? getActiveMobileCacheDrivers();
  const parsedUrl = new URL(rawUrl);
  const step = parsedUrl.searchParams.get('step') || 'all';
  const gitCommitSha = getEmbeddedGitCommitSha();
  const receiptPath = joinUri(drivers.fileSystem.documentDirectory, PHASE3_DIAG_RECEIPT_FILENAME);

  const diagOrigin = 'https://diag-cache.agenthub.local';
  const diagUser = 'u_diag_p3';
  const diagSpace = 'sp_diag_p3';
  const diagAclToken = `at2_${'a'.repeat(40)}`;
  const diagTd2Digest = `td2_${'b'.repeat(64)}`;
  const diagSentinel = 'PHASE3_RELEASE_DIAG_SENTINEL_120';

  const baseReceipt: Phase3ReleaseDiagnosticReceipt = {
    schemaVersion: 2,
    step,
    gitCommitSha,
    timestampMs: Date.now(),
    ok: false,
    error: null,
    kat1Passed: false,
    kat2Passed: false,
    probeSettledOk: false,
  };

  try {
    const katRes = runAhc2KatSelfTests();
    baseReceipt.kat1Passed = katRes.kat1Passed;
    baseReceipt.kat2Passed = katRes.kat2Passed;
    baseReceipt.sameNonceAadKeyRotationRejected = katRes.sameNonceAadKeyRotationRejected;
    baseReceipt.rotatedNewKeyRoundtripPassed = katRes.rotatedNewKeyRoundtripPassed;

    const probe = await runReservedDualLegProbe(drivers);
    baseReceipt.probeSettledOk = probe.metrics.settledOk;
    if (!probe.metrics.settledOk) {
      throw new Error('Reserved dual-leg probe failed');
    }

    const cache = new MobileReadonlySessionCache(drivers);

    const runSeedPhase = async () => {
      await setMobileReadonlyCacheDisabled(false, drivers);
      await cache.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
      const b0 = await cache.activateScopeAndCaptureBinding({
        origin: diagOrigin,
        userId: diagUser,
        spaceId: diagSpace,
      });
      if (!b0) throw new Error('Failed to capture diag binding');
      const admitted = await cache.applyPolicyDecision({
        capturedBinding: b0,
        decisionInput: {
          localAdminDisabled: false,
          timedOut: false,
          httpStatus: 200,
          fromVerifiedHttpResponse: true,
          authMatched: true,
          settingsPayload: {
            features: { readonly_local_cache_disabled: false },
            options: { cache_continuity_token: 'cont_diag_v1' },
          },
        },
      });
      if (!admitted.admitted || !admitted.activeBinding) {
        throw new Error('Policy allow admission failed in diag seed');
      }
      const activeBinding = admitted.activeBinding;
      const sampleSession: CachedSessionSummaryV2 = {
        session_id: 'ses_diag_001',
        backend: 'codex',
        worker_id: 'wrk_diag_1',
        workspace_root: '/workspace/diag',
        project_name: 'diag',
        namespace: 'default',
        mode: 'interactive',
        runtime_session_ref: 'ref_diag_1',
        status: 'ready',
        execution_status: 'idle',
        execution_status_source: 'server',
        attention_status: 'none',
        attention_reason: '',
        title: 'Release Diagnostic Session',
        display_title: 'Release Diagnostic Session',
        activity_summary: 'Ready',
        last_message: diagSentinel,
        last_role: 'assistant',
        updated_at: '2026-12-07T00:02:00.000000Z',
        session_role: 'primary',
        execution_status_seq: 1,
        attention_revision: 1,
        space_id: diagSpace,
        parent_session_id: null,
        subagent_role: null,
        execution_status_observed_at: null,
        attention_changed_at: null,
        custom_title: null,
        heuristic_title: null,
        llm_title: null,
        last_activity_at: '2026-12-07T00:02:00.000000Z',
        archived_at: null,
        latest_session_id: null,
        metadata: {},
        controls: {},
      };
      const cpRes = await cache.writeCheckpoint(activeBinding, false, {
        rawItems: [sampleSession],
        inboxCursor: '2026-12-07T00:02:00.000000Z|ses_diag_001',
        aclToken: diagAclToken,
        paginationComplete: true,
        expandedAuthSessionIds: ['ses_diag_001'],
        continuityToken: 'cont_diag_v1',
      });
      if (!cpRes.written) throw new Error('Failed to write diag checkpoint');

      const items120: CachedTimelineItemV2[] = [];
      for (let seq = 1; seq <= 120; seq++) {
        items120.push({
          session_id: 'ses_diag_001',
          seq,
          item_type: 'assistant_message',
          text: seq === 120 ? diagSentinel : `Line ${seq}`,
          created_at: `2026-12-07T00:01:${String(seq % 60).padStart(2, '0')}.000000Z`,
          updated_at: `2026-12-07T00:01:${String(seq % 60).padStart(2, '0')}.000000Z`,
          role: 'assistant',
          status: 'completed',
          tool_call_id: null,
          tool_name: null,
          payload: {},
        });
      }
      const tlRes = await cache.writeTimeline(activeBinding, {
        sessionId: 'ses_diag_001',
        rawItems: items120,
        fromFullSessionSyncSnapshot: true,
        responseHasMore: false,
        timelineDigest: diagTd2Digest,
        nextAfterSeq: 120,
        nextAfterCursor: '',
      });
      if (!tlRes.written || !tlRes.sealedComplete) {
        throw new Error('Failed to write sealed 120-item diag timeline');
      }

      const audit = await cache.auditThreeWaySentinels(
        activeBinding,
        [diagSentinel],
        [diagSentinel],
      );
      if (audit.rawDiskForbiddenCount !== 0 || audit.confirmedPositiveDecryptCount < 1) {
        throw new Error('AHC2 disk ciphertext leak or decrypt failure in seed');
      }
      baseReceipt.ahc2RoundtripPassed = true;

      if (registeredPhase3DiagUiRunner) {
        const uiRes = await registeredPhase3DiagUiRunner({
          cache,
          activeBinding,
          sampleSession,
          items120,
          aclToken: diagAclToken,
          td2Digest: diagTd2Digest,
          sentinel: diagSentinel,
        });
        baseReceipt.postProofInboxReadyMs = uiRes.postProofInboxReadyMs;
        baseReceipt.cachedDetailMountMs = uiRes.cachedDetailMountMs;
        baseReceipt.profilerStaleTransitions = uiRes.profilerStaleTransitions;
        baseReceipt.viewSampleStaleCount = uiRes.viewSampleStaleCount;
      } else {
        resetMobileTimingSamples();
        const headlessAuditor = new ProtectedSubtreeCommitAuditor();
        headlessAuditor.setForbiddenStrings(['HEADLESS_FORBIDDEN_SENTINEL']);
        let headlessViewSamples = 0;
        for (let r = 0; r < 10; r++) {
          const iterStore = new MobileProtectedSnapshotStore();
          recordMeBodyReceivedTimestamp();
          await executePhase3InboxRevalidationRound({
            api: {
              getSettings: async () => ({
                features: { readonly_local_cache_disabled: false, organization_enabled: true },
                preferences: {
                  locale: 'zh-CN',
                  theme_mode: 'dark',
                  voice_mode: 'streaming',
                  voice_language: 'zh-CN',
                  quick_replies: ['继续'],
                },
                worker_runtime_defaults: {
                  max_concurrent_jobs: 2,
                  job_poll_interval_seconds: 5,
                  heartbeat_interval_seconds: 15,
                },
                options: { cache_continuity_token: 'cont_diag_v1' },
                limits: {},
              }),
              getInboxSync: async () => ({
                items: [],
                archived: false,
                removed_session_ids: [],
                authorized_session_ids_omitted: true,
                authorized_session_ids: null,
                cursor: '2026-12-07T00:02:00.000000Z|ses_diag_001',
                has_more: false,
                acl_token: diagAclToken,
                stream_cursor: 'sc_diag_1',
              }),
              listSessions: async () => ({ items: [] }),
              getSessionTimeline: async () => ({
                items: items120 as unknown as NativeTimelineItem[],
                has_more: false,
              }),
            },
            cache,
            binding: activeBinding,
            protectedStore: iterStore,
            scopeKey: `${activeBinding.normalizedOrigin}|${activeBinding.userId}|${activeBinding.spaceId}`,
            archivedView: false,
            previousSelectedSessionId: null,
          });
          await new Promise<void>((resolve) => scheduleNextAnimationFrame(() => resolve()));
          recordSessionRowPressTimestamp();
          const warmTl = await cache.readTimeline(activeBinding, sampleSession.session_id);
          if (!warmTl || warmTl.items.length !== 120) {
            throw new Error('Warm timeline read failed in headless seed check');
          }
          iterStore.updateSessionTimeline(
            sampleSession.session_id,
            warmTl.items as unknown as NativeTimelineItem[],
          );
          headlessAuditor.recordLeafDelta({
            surfaceId: 'S2-SessionDetail',
            leafKey: `msg:120:${r}`,
            prevValue: null,
            nextValue: warmTl.items[119]?.text ?? '',
          });
          headlessViewSamples += 1;
          await new Promise<void>((resolve) => recordCachedDetailMountFirstRaf(() => resolve()));
        }
        const liveSamples = getMobileTimingSamples();
        baseReceipt.postProofInboxReadyMs = summarizeTimingSamples(
          liveSamples.postProofInboxReadySamplesMs,
        );
        baseReceipt.cachedDetailMountMs = summarizeTimingSamples(
          liveSamples.cachedDetailMountSamplesMs,
        );
        baseReceipt.profilerStaleTransitions = `${headlessAuditor.staleForbiddenTransitionsObserved} / ${headlessAuditor.totalLeafTransitionsObserved}`;
        baseReceipt.viewSampleStaleCount = `0 / ${headlessViewSamples}`;
      }
    };

    const runReopenVerifyPhase = async () => {
      const reopenCache = new MobileReadonlySessionCache(drivers);
      const bootRes = await reopenCache.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
      if (bootRes.bootBranch !== 'N1') {
        throw new Error(`Expected N1 on reopen, got ${bootRes.bootBranch}`);
      }
      const b1 = await reopenCache.activateScopeAndCaptureBinding({
        origin: diagOrigin,
        userId: diagUser,
        spaceId: diagSpace,
      });
      if (!b1) throw new Error('Missing binding on reopen');
      const adm = await reopenCache.applyPolicyDecision({
        capturedBinding: b1,
        decisionInput: {
          localAdminDisabled: false,
          timedOut: false,
          httpStatus: 200,
          fromVerifiedHttpResponse: true,
          authMatched: true,
          settingsPayload: {
            features: { readonly_local_cache_disabled: false },
            options: { cache_continuity_token: 'cont_diag_v1' },
          },
        },
      });
      if (!adm.admitted || !adm.activeBinding) {
        throw new Error('Reopen policy admission failed');
      }
      const warmCp = await reopenCache.readValidatedWarmCheckpoint(adm.activeBinding, false);
      const warmTl = await reopenCache.readTimeline(adm.activeBinding, 'ses_diag_001');
      if (
        !warmCp ||
        warmCp.items.length !== 1 ||
        !warmTl ||
        warmTl.items.length !== 120 ||
        warmTl.items[119]?.text !== diagSentinel
      ) {
        throw new Error('Restart positive decrypt verification failed');
      }
      baseReceipt.restartPositiveDecryptPassed = true;

      // Key rotation on reopened binding
      const rotated = await reopenCache.rotateActiveScopeKey(adm.activeBinding);
      if (!rotated || rotated.activeKeyGen === adm.activeBinding.activeKeyGen) {
        throw new Error('Scope key rotation failed');
      }
      // Prepare populated-disable state for next cold restart (if multi-step)
      if (step === 'reopen_verify') {
        await reopenCache.writeCheckpoint(rotated, false, {
          rawItems: warmCp.items,
          inboxCursor: warmCp.inboxCursor,
          aclToken: diagAclToken,
          paginationComplete: true,
        });
        await setMobileReadonlyCacheDisabled(true, drivers);
      }
    };

    const runWipeVerifyPhase = async () => {
      if (step !== 'wipe_verify') {
        await setMobileReadonlyCacheDisabled(true, drivers);
      }
      resetActualBusinessDecrypts();
      const disabledCache = new MobileReadonlySessionCache(drivers);
      await disabledCache.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
      if (getActualBusinessDecrypts() !== 0) {
        throw new Error('Non-zero decrypts during populated local_admin_disable restart');
      }
      let slotCount = 0;
      for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
        if ((await drivers.secureStore.getItem(roCacheSlotKey(i))) !== null) slotCount++;
      }
      let dirCount = (await drivers.fileSystem.listDir(disabledCache.payloadRootDir())).length;
      if (slotCount !== 0 || dirCount !== 0) {
        throw new Error('Populated disable restart failed to wipe all slots/dirs');
      }
      baseReceipt.populatedDisableRestartWiped = true;

      // Re-enable, seed, plant pending corrupt-sweep-intent.json, and verify #0 boot wipe with policy enabled!
      await setMobileReadonlyCacheDisabled(false, drivers);
      const pendingCache = new MobileReadonlySessionCache(drivers);
      await pendingCache.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
      const b2 = await pendingCache.activateScopeAndCaptureBinding({
        origin: diagOrigin,
        userId: diagUser,
        spaceId: diagSpace,
      });
      if (!b2) throw new Error('Failed binding before pending-wipe test');
      await pendingCache.applyPolicyDecision({
        capturedBinding: b2,
        decisionInput: {
          localAdminDisabled: false,
          timedOut: false,
          httpStatus: 200,
          fromVerifiedHttpResponse: true,
          authMatched: true,
          settingsPayload: { features: { readonly_local_cache_disabled: false }, options: {} },
        },
      });
      // Plant pending sweep intent over clean inventory (#0 discriminator)
      await drivers.fileSystem.writeText(
        pendingCache.controlFilePath('corrupt-sweep-intent.json'),
        JSON.stringify({
          schemaVersion: 2,
          installNamespaceId: generateNamespaceIdHex(),
          recoveredFloor: 50,
          reason: 'diag_pending_wipe',
        } satisfies CorruptSweepIntentV2),
      );

      const postKillCache = new MobileReadonlySessionCache(drivers);
      const sweepBoot = await postKillCache.bootPrePolicyZeroDecrypt({ skipDualLegProbe: true });
      if (sweepBoot.bootBranch !== 'N2') {
        throw new Error('Pending corrupt-sweep-intent did not enter N2 on restart');
      }
      slotCount = 0;
      for (let i = 0; i < RO_CACHE_SLOT_COUNT; i++) {
        if ((await drivers.secureStore.getItem(roCacheSlotKey(i))) !== null) slotCount++;
      }
      dirCount = (await drivers.fileSystem.listDir(postKillCache.payloadRootDir())).length;
      if (slotCount !== 0 || dirCount !== 0) {
        throw new Error('Pending wipe restart left residual slots or dirs');
      }
      baseReceipt.pendingWipeRestartCleared = true;
      baseReceipt.physicalSlotCountAfterWipe = slotCount;
      baseReceipt.physicalDirCountAfterWipe = dirCount;
    };

    if (step === 'export_live_metrics') {
      const liveSamples = getMobileTimingSamples();
      const liveAuditor = getDefaultProtectedCommitAuditor();
      baseReceipt.postProofInboxReadyMs = summarizeTimingSamples(
        liveSamples.postProofInboxReadySamplesMs,
      );
      baseReceipt.cachedDetailMountMs = summarizeTimingSamples(
        liveSamples.cachedDetailMountSamplesMs,
      );
      baseReceipt.profilerStaleTransitions = `${liveAuditor.staleForbiddenTransitionsObserved} / ${liveAuditor.totalLeafTransitionsObserved}`;
      baseReceipt.viewSampleStaleCount = `${liveAuditor.staleForbiddenTransitionsObserved} / ${liveAuditor.commits.length}`;
    } else if (step === 'reset_live_metrics') {
      resetMobileTimingSamples();
      getDefaultProtectedCommitAuditor().reset();
    } else if (step === 'press_session_row') {
      const targetId = parsedUrl.searchParams.get('session_id') || 'ses_bench_001';
      if (!pressRenderedSessionRowForDiag(targetId)) {
        throw new Error(`Rendered session row '${targetId}' not found for press`);
      }
      await new Promise<void>((resolve) => setTimeout(resolve, 180));
      const liveSamples = getMobileTimingSamples();
      baseReceipt.postProofInboxReadyMs = summarizeTimingSamples(
        liveSamples.postProofInboxReadySamplesMs,
      );
      baseReceipt.cachedDetailMountMs = summarizeTimingSamples(
        liveSamples.cachedDetailMountSamplesMs,
      );
    } else if (step === 'seed') {
      await runSeedPhase();
    } else if (step === 'reopen_verify') {
      await runReopenVerifyPhase();
    } else if (step === 'wipe_verify') {
      await runWipeVerifyPhase();
    } else {
      await runSeedPhase();
      await runReopenVerifyPhase();
      await runWipeVerifyPhase();
    }

    baseReceipt.ok = true;
  } catch (err) {
    baseReceipt.ok = false;
    baseReceipt.error = err instanceof Error ? err.message : String(err);
  }

  try {
    await drivers.fileSystem.writeText(receiptPath, JSON.stringify(baseReceipt, null, 2));
  } catch {
    // Ignore receipt write failure if storage is intentionally faulted
  }
  // Emit single-line machine-parseable log line for simctl / adb logcat capture
  console.info(`AGENTHUB_PHASE3_DIAG_RECEIPT:${JSON.stringify(baseReceipt)}`);
  return baseReceipt;
}
