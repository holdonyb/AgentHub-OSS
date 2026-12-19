import { Ionicons } from '@expo/vector-icons';
import { memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { ActivityIndicator, AppState, FlatList, Modal, Platform, Pressable, RefreshControl, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { AgentHubApiError } from '@agenthub/client-core';
import type {
  MobileApi,
  NativeInboxSyncInput,
  NativeInboxSyncPayload,
  NativeProviderSnapshot,
  NativeSessionControls,
  NativeSessionStartInput,
  NativeSessionStatus,
  NativeSessionSummary,
  NativeUserPreferences,
  NativeWorkerSummary,
} from '../api/mobileApi';
import { RuntimeOverview } from '../features/cockpit/RuntimeOverviewView';
import { projectRuntimeOverview } from '../features/cockpit/runtimeOverview';
import { useAsyncResource } from '../state/asyncResource';
import {
  executePhase3InboxRevalidationRound,
  getDefaultMobileReadonlyCache,
  getSharedScopedSettings,
  MobileProtectedSnapshotStore,
  ProtectedRegion,
  ProtectedSubtreeBoundary,
  ProtectedTextLeaf,
  recordInboxProofReadyFirstRaf,
  recordSessionRowPressTimestamp,
  registerDiagnosticSessionRowPressHandler,
  useProtectedFenceSnapshot,
  type MobileReadonlySessionCache,
} from '../storage/readonlySessionCache';
import { ResourceErrorBanner, ResourceHeader, ResourceState } from '../ui/ResourceState';
import { createThemedStyles, hitSlop, useThemeColors, type ThemeColors } from '../ui/theme';
import { backendLabel, filterBackendKeys, normalizedBackends } from './backendPresentation';
import { formatLastActivity, sessionActivityAt, sessionStatusLabel, sortSessionsByRecentActivity } from './resourcePresentation';
import { SessionDetailScreen } from './SessionDetailScreen';

type SessionsApi = Pick<
  MobileApi,
  | 'askSessionBtw'
  | 'archiveSession'
  | 'forkSession'
  | 'getSession'
  | 'getSessionTimeline'
  | 'getSettings'
  | 'listJobs'
  | 'listPermissions'
  | 'listProviderSnapshots'
  | 'listSessions'
  | 'listTasks'
  | 'listWorkers'
  | 'respondPermission'
  | 'renameSession'
  | 'sendSessionInput'
  | 'startSession'
  | 'transcribeVoice'
  | 'terminateSession'
  | 'unarchiveSession'
  | 'updateSessionControls'
> & {
  getInboxSync?: (input?: NativeInboxSyncInput) => Promise<NativeInboxSyncPayload>;
  syncInbox?: (input?: NativeInboxSyncInput) => Promise<NativeInboxSyncPayload>;
  getSyncScopeKey?: () => string;
};

export interface MobileInboxSyncStateSnapshot {
  aclToken: string;
  provenAuthorizedIds: string[] | null;
  streamCursor: string;
  cursor: string;
}

interface MobileScopeInboxState {
  cursor: string;
  aclToken: string;
  provenAuthorizedIds: Set<string> | null;
  streamCursor: string;
  forceFullAclSync: boolean;
  sessions: NativeSessionSummary[];
  bootstrapped: boolean;
  unsupported: boolean;
  syncGeneration: number;
  latestAuthorizedIds: Set<string> | null;
  latestRemovedIds: Set<string>;
  checkedAuthorizedIds: Set<string>;
  knownSeenIds: Set<string>;
  evictedSessionIds: Set<string>;
  pendingMovedOutIds: Map<string, string | null>;
  inFlight: Promise<NativeSessionSummary[]> | null;
}

interface PendingSessionOpen {
  requestedId: string;
  scopeKey: string;
  identityKey: string;
  invalidated: boolean;
  needsRecheck: boolean;
}

const apiInstanceIds = new WeakMap<object, number>();
let nextApiInstanceId = 1;

function getApiInstanceId(api: object): number {
  const existing = apiInstanceIds.get(api);
  if (existing !== undefined) return existing;
  const assigned = nextApiInstanceId++;
  apiInstanceIds.set(api, assigned);
  return assigned;
}

const ISO_INSTANT_RE = /^\d{4}/;
const MIN_PY_UTC_MICROS = -62_135_596_800_000_000n;
const MAX_PY_UTC_MICROS = 253_402_300_799_999_999n;
const MAX_PY_TZ_MICROS = 86_400_000_000n;
const PY_US_CORRECTION = [100_000, 10_000, 1_000, 100, 10] as const;

function compareCodepoints(left: string, right: string): number {
  if (left === right) return 0;
  let i = 0;
  let j = 0;
  while (i < left.length && j < right.length) {
    const cpLeft = left.codePointAt(i)!;
    const cpRight = right.codePointAt(j)!;
    if (cpLeft !== cpRight) {
      return cpLeft > cpRight ? 1 : -1;
    }
    i += cpLeft > 0xffff ? 2 : 1;
    j += cpRight > 0xffff ? 2 : 1;
  }
  return left.length > right.length ? 1 : left.length < right.length ? -1 : 0;
}

function sanitizeAndEncodeIsoUtf8(raw: string): { buf: Uint8Array; len: number } | null {
  const codePoints: number[] = [];
  for (let i = 0; i < raw.length; i += 1) {
    const cu = raw.charCodeAt(i);
    if (cu >= 0xd800 && cu <= 0xdbff && i + 1 < raw.length) {
      const lo = raw.charCodeAt(i + 1);
      if (lo >= 0xdc00 && lo <= 0xdfff) {
        codePoints.push(((cu - 0xd800) << 10) + (lo - 0xdc00) + 0x10000);
        i += 1;
        continue;
      }
    }
    codePoints.push(cu);
  }
  const cpLen = codePoints.length;
  for (const pos of [7, 8, 10]) {
    if (pos > cpLen) break;
    if (pos < cpLen) {
      const cp = codePoints[pos]!;
      if (cp >= 0xd800 && cp <= 0xdfff) {
        codePoints[pos] = 84;
        break;
      }
    }
  }
  const bytes: number[] = [];
  for (let i = 0; i < cpLen; i += 1) {
    const cp = codePoints[i]!;
    if (cp >= 0xd800 && cp <= 0xdfff) {
      return null;
    }
    if (cp <= 0x7f) {
      bytes.push(cp);
    } else if (cp <= 0x7ff) {
      bytes.push(0xc0 | (cp >> 6), 0x80 | (cp & 0x3f));
    } else if (cp <= 0xffff) {
      bytes.push(0xe0 | (cp >> 12), 0x80 | ((cp >> 6) & 0x3f), 0x80 | (cp & 0x3f));
    } else {
      bytes.push(
        0xf0 | (cp >> 18),
        0x80 | ((cp >> 12) & 0x3f),
        0x80 | ((cp >> 6) & 0x3f),
        0x80 | (cp & 0x3f),
      );
    }
  }
  const buf = new Uint8Array(bytes.length + 1);
  for (let i = 0; i < bytes.length; i += 1) {
    buf[i] = bytes[i]!;
  }
  buf[bytes.length] = 0;
  return { buf, len: bytes.length };
}

function isIsoAsciiDigitByte(b: number): boolean {
  return b >= 48 && b <= 57;
}

function parseIsoDigitsBytes(buf: Uint8Array, p: number, count: number): number | null {
  let val = 0;
  for (let i = 0; i < count; i += 1) {
    const tmp = buf[p + i]! - 48;
    if (tmp < 0 || tmp > 9) return null;
    val = val * 10 + tmp;
  }
  return val;
}

function findIsoSeparatorBytes(buf: Uint8Array, len: number): number {
  if (len === 7) return 7;
  if (len < 7) return -1;
  if (buf[4] === 45) {
    if (buf[5] === 87) {
      if (len < 8) return -1;
      if (len > 8 && buf[8] === 45) {
        if (len === 9) return -1;
        if (len > 10 && isIsoAsciiDigitByte(buf[10]!)) {
          return 8;
        }
        return 10;
      }
      return 8;
    }
    return 10;
  }
  if (buf[4] === 87) {
    let idx = 7;
    while (idx < len && isIsoAsciiDigitByte(buf[idx]!)) {
      idx += 1;
    }
    if (idx < 9) return idx;
    return idx % 2 === 0 ? 7 : 8;
  }
  return 8;
}

function isIsoLeapYear(year: number): boolean {
  return (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0;
}

function parseIsoDateBytes(buf: Uint8Array, len: number): number | null {
  if (len < 7) return null;
  let p = 0;
  const year = parseIsoDigitsBytes(buf, p, 4);
  if (year === null) return null;
  p += 4;
  const usesSeparator = buf[p] === 45;
  if (usesSeparator) p += 1;

  if (buf[p] === 87) {
    p += 1;
    const isoWeek = parseIsoDigitsBytes(buf, p, 2);
    if (isoWeek === null) return null;
    p += 2;
    let isoDay = 1;
    if (p < len) {
      if (usesSeparator) {
        if (buf[p] !== 45) return null;
        p += 1;
      }
      const parsedDay = parseIsoDigitsBytes(buf, p, 1);
      if (parsedDay === null) return null;
      isoDay = parsedDay;
    }
    if (year < 1 || year > 9999) return null;
    if (isoWeek <= 0 || isoWeek >= 53) {
      let outOfRange = true;
      if (isoWeek === 53) {
        const jan1 = new Date(0);
        jan1.setUTCFullYear(year, 0, 1);
        jan1.setUTCHours(0, 0, 0, 0);
        const jan1Weekday = (jan1.getUTCDay() + 6) % 7;
        if (jan1Weekday === 3 || (jan1Weekday === 2 && isIsoLeapYear(year))) {
          outOfRange = false;
        }
      }
      if (outOfRange) return null;
    }
    if (isoDay <= 0 || isoDay >= 8) return null;
    const jan4 = new Date(0);
    jan4.setUTCFullYear(year, 0, 4);
    jan4.setUTCHours(0, 0, 0, 0);
    const jan4Weekday = (jan4.getUTCDay() + 6) % 7;
    const monday1DayOfMonth = 4 - jan4Weekday;
    const target = new Date(0);
    target.setUTCFullYear(year, 0, monday1DayOfMonth + (isoWeek - 1) * 7 + (isoDay - 1));
    target.setUTCHours(0, 0, 0, 0);
    const resYear = target.getUTCFullYear();
    if (resYear < 1 || resYear > 9999) return null;
    return target.getTime();
  }

  const month = parseIsoDigitsBytes(buf, p, 2);
  if (month === null) return null;
  p += 2;
  if (usesSeparator) {
    if (buf[p] !== 45) return null;
    p += 1;
  }
  const day = parseIsoDigitsBytes(buf, p, 2);
  if (day === null) return null;
  if (year < 1 || year > 9999 || month < 1 || month > 12 || day < 1 || day > 31) return null;
  const check = new Date(0);
  check.setUTCFullYear(year, month - 1, day);
  check.setUTCHours(0, 0, 0, 0);
  if (
    check.getUTCFullYear() !== year ||
    check.getUTCMonth() !== month - 1 ||
    check.getUTCDate() !== day
  ) {
    return null;
  }
  return check.getTime();
}

function parseIsoHhMmSsFfBytes(
  buf: Uint8Array,
  start: number,
  pEnd: number,
): { rv: number; hh: number; mm: number; ss: number; us: number } {
  const vals: [number, number, number] = [0, 0, 0];
  let microsecond = 0;
  let p = start;
  let hasSeparator = true;
  for (let i = 0; i < 3; i += 1) {
    if (p + 2 > buf.length - 1) return { rv: -3, hh: 0, mm: 0, ss: 0, us: 0 };
    const parsed = parseIsoDigitsBytes(buf, p, 2);
    if (parsed === null) return { rv: -3, hh: 0, mm: 0, ss: 0, us: 0 };
    vals[i] = parsed;
    p += 2;
    const c = buf[p]!;
    p += 1;
    if (i === 0) {
      hasSeparator = c === 58;
    }
    if (p >= pEnd) {
      return { rv: c !== 0 ? 1 : 0, hh: vals[0], mm: vals[1], ss: vals[2], us: 0 };
    } else if (hasSeparator && c === 58) {
      continue;
    } else if (c === 46 || c === 44) {
      break;
    } else if (!hasSeparator) {
      p -= 1;
    } else {
      return { rv: -4, hh: 0, mm: 0, ss: 0, us: 0 };
    }
  }
  const lenRemains = pEnd - p;
  const toParse = lenRemains >= 6 ? 6 : lenRemains;
  if (toParse <= 0) return { rv: -3, hh: 0, mm: 0, ss: 0, us: 0 };
  const parsedUs = parseIsoDigitsBytes(buf, p, toParse);
  if (parsedUs === null) return { rv: -3, hh: 0, mm: 0, ss: 0, us: 0 };
  microsecond = toParse < 6 ? parsedUs * PY_US_CORRECTION[toParse - 1]! : parsedUs;
  p += toParse;
  while (isIsoAsciiDigitByte(buf[p]!)) {
    p += 1;
  }
  return { rv: buf[p] !== 0 ? 1 : 0, hh: vals[0], mm: vals[1], ss: vals[2], us: microsecond };
}

function parseIsoTimeBytes(
  buf: Uint8Array,
  pStart: number,
  dtLen: number,
): {
  rv: number;
  hh: number;
  mm: number;
  ss: number;
  us: number;
  tzoffset: number;
  tzusec: number;
} | null {
  const pEnd = pStart + dtLen;
  let tzinfoPos = pStart;
  do {
    const b = buf[tzinfoPos]!;
    if (b === 90 || b === 43 || b === 45) {
      break;
    }
    tzinfoPos += 1;
  } while (tzinfoPos < pEnd);

  const mainTime = parseIsoHhMmSsFfBytes(buf, pStart, tzinfoPos);
  if (mainTime.rv < 0) return null;
  if (tzinfoPos >= pEnd) {
    if (mainTime.rv === 1) return null;
    return {
      rv: 0,
      hh: mainTime.hh,
      mm: mainTime.mm,
      ss: mainTime.ss,
      us: mainTime.us,
      tzoffset: 0,
      tzusec: 0,
    };
  }
  if (buf[tzinfoPos] === 90) {
    if (buf[tzinfoPos + 1] !== 0) return null;
    return {
      rv: 1,
      hh: mainTime.hh,
      mm: mainTime.mm,
      ss: mainTime.ss,
      us: mainTime.us,
      tzoffset: 0,
      tzusec: 0,
    };
  }
  const tzsign = buf[tzinfoPos] === 45 ? -1 : 1;
  tzinfoPos += 1;
  const tzTime = parseIsoHhMmSsFfBytes(buf, tzinfoPos, pEnd);
  if (tzTime.rv !== 0) return null;
  const tzoffset = tzsign * (tzTime.hh * 3600 + tzTime.mm * 60 + tzTime.ss);
  const tzusec = tzsign * tzTime.us;
  return {
    rv: 1,
    hh: mainTime.hh,
    mm: mainTime.mm,
    ss: mainTime.ss,
    us: mainTime.us,
    tzoffset,
    tzusec,
  };
}

function parseCanonicalUtcInstant(value: string): { secMs: number; frac: string } | null {
  if (!value) return null;
  const cleanStr = value.includes('Z') ? value.replace(/Z/g, '+00:00') : value;
  const encoded = sanitizeAndEncodeIsoUtf8(cleanStr);
  if (encoded !== null && encoded.len >= 7) {
    const { buf, len } = encoded;
    const sepLoc = findIsoSeparatorBytes(buf, len);
    if (sepLoc >= 7 && sepLoc <= len) {
      const dayUtcMs = parseIsoDateBytes(buf, sepLoc);
      if (dayUtcMs !== null) {
        let hour = 0;
        let minute = 0;
        let second = 0;
        let microsecond = 0;
        let rv = 0;
        let tzoffset = 0;
        let tzusec = 0;
        let ok = true;
        if (len > sepLoc) {
          let p = sepLoc;
          const lead = buf[p]!;
          if ((lead & 0x80) === 0) {
            p += 1;
          } else {
            switch (lead & 0xf0) {
              case 0xe0:
                p += 3;
                break;
              case 0xf0:
                p += 4;
                break;
              default:
                p += 2;
                break;
            }
          }
          if (p > len) {
            ok = false;
          } else {
            const parsedTime = parseIsoTimeBytes(buf, p, len - p);
            if (parsedTime === null) {
              ok = false;
            } else {
              rv = parsedTime.rv;
              hour = parsedTime.hh;
              minute = parsedTime.mm;
              second = parsedTime.ss;
              microsecond = parsedTime.us;
              tzoffset = parsedTime.tzoffset;
              tzusec = parsedTime.tzusec;
            }
          }
        }
        if (
          ok &&
          hour >= 0 &&
          hour <= 23 &&
          minute >= 0 &&
          minute <= 59 &&
          second >= 0 &&
          second <= 59 &&
          microsecond >= 0 &&
          microsecond <= 999_999
        ) {
          let totalTzMicros = 0n;
          let tzValid = true;
          if (rv === 1) {
            if (tzoffset === 0) {
              totalTzMicros = 0n;
            } else {
              totalTzMicros = BigInt(tzoffset) * 1_000_000n + BigInt(tzusec);
              if (totalTzMicros <= -MAX_PY_TZ_MICROS || totalTzMicros >= MAX_PY_TZ_MICROS) {
                tzValid = false;
              }
            }
          }
          if (tzValid) {
            const baseUtcMicros =
              BigInt(dayUtcMs) * 1000n +
              BigInt((hour * 3600 + minute * 60 + second) * 1_000_000 + microsecond);
            const utcMicros = baseUtcMicros - totalTzMicros;
            if (utcMicros >= MIN_PY_UTC_MICROS && utcMicros <= MAX_PY_UTC_MICROS) {
              let remUs = utcMicros % 1_000_000n;
              let quotSec = (utcMicros - remUs) / 1_000_000n;
              if (remUs < 0n) {
                remUs += 1_000_000n;
                quotSec -= 1n;
              }
              const frac = remUs === 0n ? '' : remUs.toString().padStart(6, '0').replace(/0+$/, '');
              return { secMs: Number(quotSec) * 1000, frac };
            }
          }
        }
      }
    }
  }
  const trimmed = value.trim();
  if (!trimmed || ISO_INSTANT_RE.test(trimmed)) return null;
  const fallbackMs = Date.parse(trimmed);
  if (!Number.isFinite(fallbackMs)) return null;
  const wholeSecMs = Math.floor(fallbackMs / 1000) * 1000;
  const remMs = ((fallbackMs % 1000) + 1000) % 1000;
  const frac = remMs === 0 ? '' : String(remMs).padStart(3, '0').replace(/0+$/, '');
  return { secMs: wholeSecMs, frac };
}

function compareMobileTimestamps(left: string, right: string): number {
  if (left === right) return 0;
  const leftInst = parseCanonicalUtcInstant(left);
  const rightInst = parseCanonicalUtcInstant(right);
  if (leftInst !== null && rightInst !== null) {
    if (leftInst.secMs !== rightInst.secMs) {
      return leftInst.secMs > rightInst.secMs ? 1 : -1;
    }
    if (leftInst.frac !== rightInst.frac) {
      return leftInst.frac > rightInst.frac ? 1 : -1;
    }
    return 0;
  }
  return compareCodepoints(left, right);
}

function computeMobileInboxCursor(items: NativeSessionSummary[]): string {
  if (items.length === 0) return '';
  let tail = items[0]!;
  for (let index = 1; index < items.length; index += 1) {
    const candidate = items[index]!;
    const tsOrder = compareMobileTimestamps(candidate.updated_at ?? '', tail.updated_at ?? '');
    if (
      tsOrder > 0 ||
      (tsOrder === 0 && compareCodepoints(candidate.session_id, tail.session_id) > 0)
    ) {
      tail = candidate;
    }
  }
  return tail.updated_at ? `${tail.updated_at}|${tail.session_id}` : '';
}

function compareMobileInboxCursors(left: string, right: string): number {
  if (left === right) return 0;
  if (!left) return -1;
  if (!right) return 1;
  const leftSep = left.indexOf('|');
  const rightSep = right.indexOf('|');
  const leftTs = leftSep >= 0 ? left.slice(0, leftSep) : left;
  const leftId = leftSep >= 0 ? left.slice(leftSep + 1) : '';
  const rightTs = rightSep >= 0 ? right.slice(0, rightSep) : right;
  const rightId = rightSep >= 0 ? right.slice(rightSep + 1) : '';
  const tsOrder = compareMobileTimestamps(leftTs, rightTs);
  if (tsOrder !== 0) return tsOrder;
  return compareCodepoints(leftId, rightId);
}

function mergeMobileSessions(
  current: NativeSessionSummary[],
  incoming: NativeSessionSummary[],
  removedIds: string[],
): NativeSessionSummary[] {
  if (incoming.length === 0 && removedIds.length === 0) return current;
  const map = new Map(current.map((session) => [session.session_id, session]));
  for (const removedId of removedIds) {
    map.delete(removedId);
  }
  for (const item of incoming) {
    const existing = map.get(item.session_id);
    map.set(item.session_id, existing ? { ...existing, ...item } : item);
  }
  return Array.from(map.values());
}

interface RequestedFileTarget {
  sessionId: string;
  path: string;
}

interface SessionLaunchDraft {
  workerId: string;
  backend: string;
  workspaceRoot: string;
  title: string;
  prompt: string;
  model: string;
  namespace: string;
  sandboxMode: string;
  approvalMode: string;
  permissionMode: string;
  interactionBridge: string;
  effort: string;
  agent: string;
  thinking: '' | 'true' | 'false';
  yolo: boolean;
}

type SessionArchiveView = 'active' | 'archived';
type SessionHierarchyFilter = 'primary' | 'all' | 'subagent';

const emptyLaunchDraft: SessionLaunchDraft = {
  workerId: '',
  backend: '',
  workspaceRoot: '',
  title: '',
  prompt: '',
  model: '',
  namespace: '',
  sandboxMode: '',
  approvalMode: '',
  permissionMode: '',
  interactionBridge: '',
  effort: '',
  agent: '',
  thinking: '',
  yolo: false,
};

const defaultComposerPreferences: Pick<NativeUserPreferences, 'quick_replies' | 'voice_language'> = {
  quick_replies: ['继续', '不对，重新来', '等等', '收到，继续', '先停一下'],
  voice_language: 'zh-CN',
};

interface SessionRowProps {
  item: NativeSessionSummary;
  subagentCount?: number;
  runningSubagentCount?: number;
  batchSelecting: boolean;
  selected: boolean;
  onPress(item: NativeSessionSummary): void;
}

function sessionStatusColors(status: NativeSessionStatus, colors: ThemeColors) {
  if (status === 'running' || status === 'queued') {
    return { dot: colors.warning, bg: colors.warningSoft, text: colors.warning };
  }
  if (status === 'needs_reply') {
    return { dot: colors.accent, bg: colors.accentSoft, text: colors.accent };
  }
  if (status === 'failed' || status === 'terminated') {
    return { dot: colors.danger, bg: colors.dangerSoft, text: colors.danger };
  }
  if (status === 'ready') {
    return { dot: colors.success, bg: colors.successSoft, text: colors.success };
  }
  return { dot: colors.muted, bg: colors.surfaceMuted, text: colors.muted };
}

const SessionRow = memo(function SessionRow({
  item,
  subagentCount = 0,
  runningSubagentCount = 0,
  batchSelecting,
  selected,
  onPress,
}: SessionRowProps) {
  const styles = useStyles();
  const colors = useThemeColors();
  const summary = item.activity_summary || item.last_message || item.project_name || item.workspace_root || '';
  const tone = sessionStatusColors(item.status, colors);
  return (
    <Pressable
      accessibilityLabel={batchSelecting ? `选择会话 ${item.title}` : `打开会话 ${item.title}`}
      accessibilityRole="button"
      accessibilityState={batchSelecting ? { selected } : undefined}
      onPress={() => onPress(item)}
      style={({ pressed }) => [
        styles.card,
        selected && styles.cardSelected,
        pressed && styles.cardPressed,
      ]}
    >
      <ProtectedRegion surfaceId="S1">
        <View style={styles.cardTitleRow}>
          <ProtectedTextLeaf
            leafKey={`s1-title:${item.session_id}`}
            numberOfLines={2}
            style={styles.cardTitle}
            surfaceId="S1"
            value={item.title}
          />
          <Ionicons color={selected ? colors.accent : colors.muted} name={batchSelecting ? (selected ? 'checkmark-circle' : 'ellipse-outline') : 'chevron-forward'} size={18} />
        </View>
        <View style={styles.metadataRow}>
          <View style={styles.badge}><Text style={styles.badgeText}>{backendLabel(item.backend)}</Text></View>
          {item.session_role === 'subagent' ? (
            <View style={styles.subagentTag}>
              <Text style={styles.subagentTagText}>↳ 子代理{item.subagent_role ? ` · ${item.subagent_role}` : ''}</Text>
            </View>
          ) : null}
          {subagentCount > 0 ? (
            <View style={styles.subagentPill}>
              <Text style={styles.subagentPillText}>
                ↳ {subagentCount} 个子代理{runningSubagentCount > 0 ? ` · ${runningSubagentCount} 运行中` : ''}
              </Text>
            </View>
          ) : null}
          <ProtectedTextLeaf
            leafKey={`s1-worker:${item.session_id}`}
            numberOfLines={1}
            style={styles.workerText}
            surfaceId="S1"
            value={item.worker_id}
          />
        </View>
        {summary ? (
          <ProtectedTextLeaf
            leafKey={`s1-summary:${item.session_id}`}
            numberOfLines={2}
            style={styles.summaryText}
            surfaceId="S1"
            value={summary}
          />
        ) : null}
      </ProtectedRegion>
      <View style={styles.footerRow}>
        <View style={[styles.statusPill, { backgroundColor: tone.bg }]}>
          <View style={[styles.statusDot, { backgroundColor: tone.dot }]} />
          <Text style={[styles.statusText, { color: tone.text }]}>{sessionStatusLabel(item.status)}</Text>
        </View>
        <Text style={styles.activityText}>{formatLastActivity(sessionActivityAt(item))}</Text>
      </View>
    </Pressable>
  );
});

const sessionKeyExtractor = (item: NativeSessionSummary) => item.session_id;

export function SessionsScreen({
  api,
  onRequestError,
  csrfToken = '',
  canOperate = false,
  canTerminate = false,
  serverUrl,
  userId,
  spaceId,
  requestedSessionId = null,
  requestedPermissionId = null,
  onRequestedSessionHandled,
  onRequestedPermissionHandled,
  onOpenFile,
  onOpenTask,
  onInboxSyncStateChange,
  protectedStore: externalProtectedStore,
  readonlyCache: externalReadonlyCache,
}: {
  api: SessionsApi & { getSessionSync?: MobileApi['getSessionSync'] };
  onRequestError?(error: unknown): void;
  csrfToken?: string;
  canOperate?: boolean;
  canTerminate?: boolean;
  serverUrl?: string;
  userId?: string;
  spaceId?: string | null;
  requestedSessionId?: string | null;
  requestedPermissionId?: string | null;
  onRequestedSessionHandled?(sessionId: string): void;
  onRequestedPermissionHandled?(permissionId: string): void;
  onOpenFile?(target: RequestedFileTarget): void;
  onOpenTask?(taskId: string): void;
  onInboxSyncStateChange?(snapshot: MobileInboxSyncStateSnapshot): void;
  protectedStore?: MobileProtectedSnapshotStore;
  readonlyCache?: MobileReadonlySessionCache;
}) {
  const styles = useStyles();
  const colors = useThemeColors();
  const protectedStore = useMemo(
    () => externalProtectedStore ?? new MobileProtectedSnapshotStore(),
    [externalProtectedStore],
  );
  const activeCache = externalReadonlyCache ?? getDefaultMobileReadonlyCache();
  const [selectedSession, setSelectedSession] = useState<NativeSessionSummary | null>(null);
  const selectedSessionIdRef = useRef<string | null>(null);
  selectedSessionIdRef.current = selectedSession?.session_id ?? null;
  const [viewMode, setViewMode] = useState<'overview' | 'inbox'>('inbox');
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [archiveView, setArchiveView] = useState<SessionArchiveView>('active');
  const [hierarchyFilter, setHierarchyFilter] = useState<SessionHierarchyFilter>('primary');
  const [backendFilter, setBackendFilter] = useState('all');
  const [statusFilter, setStatusFilter] = useState<'all' | NativeSessionStatus>('all');
  const [workerFilter, setWorkerFilter] = useState('all');
  const [filterOpen, setFilterOpen] = useState(false);
  const [launchOpen, setLaunchOpen] = useState(false);
  const [launchLoading, setLaunchLoading] = useState(false);
  const [launchBusy, setLaunchBusy] = useState(false);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const [launchNotice, setLaunchNotice] = useState<string | null>(null);
  const [launchWorkers, setLaunchWorkers] = useState<NativeWorkerSummary[]>([]);
  const [launchProviders, setLaunchProviders] = useState<NativeProviderSnapshot[]>([]);
  const [launchDraft, setLaunchDraft] = useState<SessionLaunchDraft>(emptyLaunchDraft);
  const [batchSelecting, setBatchSelecting] = useState(false);
  const [selectedSessionIds, setSelectedSessionIds] = useState<Set<string>>(() => new Set());
  const [batchConfirmOpen, setBatchConfirmOpen] = useState(false);
  const [batchBusy, setBatchBusy] = useState(false);
  const [batchError, setBatchError] = useState<string | null>(null);
  const [composerPreferences, setComposerPreferences] = useState(defaultComposerPreferences);
  const inboxStatesByScopeRef = useRef<Map<string, MobileScopeInboxState>>(new Map());

  const apiScopeSignature = typeof api.getSyncScopeKey === 'function' ? api.getSyncScopeKey() : '';
  const identityScopeKey = `${getApiInstanceId(api as unknown as object)}|${apiScopeSignature}|${serverUrl ?? ''}|${userId ?? ''}|${spaceId ?? ''}`;
  const syncScopeKey = `${identityScopeKey}|${archiveView}`;
  const activeIdentityScopeKeyRef = useRef(identityScopeKey);
  const onInboxSyncStateChangeRef = useRef(onInboxSyncStateChange);
  onInboxSyncStateChangeRef.current = onInboxSyncStateChange;
  // Rule 4: Synchronously reset (aclToken, provenAuthorizedIds, streamCursor) AND advance snapshot fence whenever spaceId, userId, or auth session changes!
  if (!Object.is(activeIdentityScopeKeyRef.current, identityScopeKey)) {
    const validPrefix = `${identityScopeKey}|`;
    for (const [key, staleState] of Array.from(inboxStatesByScopeRef.current.entries())) {
      if (!key.startsWith(validPrefix)) {
        staleState.syncGeneration += 1;
        staleState.aclToken = '';
        staleState.provenAuthorizedIds = null;
        staleState.streamCursor = '';
        staleState.forceFullAclSync = false;
        staleState.inFlight = null;
        inboxStatesByScopeRef.current.delete(key);
      }
    }
    protectedStore.syncScopeDuringRender(syncScopeKey);
  }
  activeIdentityScopeKeyRef.current = identityScopeKey;
  const activeSyncScopeKeyRef = useRef(syncScopeKey);
  if (!Object.is(activeSyncScopeKeyRef.current, syncScopeKey)) {
    protectedStore.syncScopeDuringRender(syncScopeKey);
  }
  activeSyncScopeKeyRef.current = syncScopeKey;
  const mountedRef = useRef(true);
  const pendingSessionOpensRef = useRef<Set<PendingSessionOpen>>(new Set());
  const updateRenderedSessionsRef = useRef<
    ((updater: (current: NativeSessionSummary[] | null) => NativeSessionSummary[] | null) => void) | null
  >(null);

  const getOrCreateScopeState = useCallback((scopeKey: string): MobileScopeInboxState => {
    let state = inboxStatesByScopeRef.current.get(scopeKey);
    if (!state) {
      state = {
        cursor: '',
        aclToken: '',
        provenAuthorizedIds: null,
        streamCursor: '',
        forceFullAclSync: false,
        sessions: [],
        bootstrapped: false,
        unsupported: false,
        syncGeneration: 0,
        latestAuthorizedIds: null,
        latestRemovedIds: new Set<string>(),
        checkedAuthorizedIds: new Set<string>(),
        knownSeenIds: new Set<string>(),
        evictedSessionIds: new Set<string>(),
        pendingMovedOutIds: new Map<string, string | null>(),
        inFlight: null,
      };
      inboxStatesByScopeRef.current.set(scopeKey, state);
    }
    return state;
  }, []);

  const loadComposerPreferences = useCallback(async () => {
    const capturedIdentityKey = activeIdentityScopeKeyRef.current;
    try {
      const loaded =
        activeCache.getMode() === 'ready'
          ? (await getSharedScopedSettings({ api, cache: activeCache })).settings
          : await api.getSettings();
      if (!mountedRef.current || activeIdentityScopeKeyRef.current !== capturedIdentityKey) {
        return;
      }
      setComposerPreferences({
        quick_replies: loaded.preferences.quick_replies,
        voice_language: loaded.preferences.voice_language,
      });
    } catch (error) {
      if (mountedRef.current && activeIdentityScopeKeyRef.current === capturedIdentityKey) {
        onRequestError?.(error);
      }
    }
  }, [activeCache, api, onRequestError]);

  const loadSessions = useCallback(async (): Promise<NativeSessionSummary[]> => {
    const isArchived = archiveView === 'archived';
    const requestScopeKey = syncScopeKey;
    const scopeState = getOrCreateScopeState(requestScopeKey);
    const inboxFn = api.getInboxSync ?? api.syncInbox;

    const applyFallbackList = (items: NativeSessionSummary[], expectedGeneration: number) => {
      if (scopeState.syncGeneration !== expectedGeneration) {
        return scopeState.sessions;
      }
      const rawPresentIds = new Set(items.map((session) => session.session_id));
      for (const movedId of Array.from(scopeState.pendingMovedOutIds.keys())) {
        if (!rawPresentIds.has(movedId)) {
          scopeState.pendingMovedOutIds.delete(movedId);
        }
      }
      const effectiveItems =
        scopeState.pendingMovedOutIds.size === 0
          ? items
          : items.filter((session) => {
              if (!scopeState.pendingMovedOutIds.has(session.session_id)) return true;
              const watermark = scopeState.pendingMovedOutIds.get(session.session_id) ?? null;
              const matchesViewArchiveState = isArchived
                ? Boolean(session.archived_at)
                : !session.archived_at;
              if (
                matchesViewArchiveState &&
                watermark !== null &&
                typeof session.updated_at === 'string' &&
                compareMobileTimestamps(session.updated_at, watermark) > 0
              ) {
                scopeState.pendingMovedOutIds.delete(session.session_id);
                return true;
              }
              return false;
            });

      scopeState.sessions = effectiveItems;
      scopeState.cursor = computeMobileInboxCursor(effectiveItems);
      scopeState.bootstrapped = true;
      const presentIds = new Set(effectiveItems.map((session) => session.session_id));
      scopeState.checkedAuthorizedIds = presentIds;
      scopeState.latestAuthorizedIds = null;
      scopeState.latestRemovedIds.clear();
      const newlyRemovedFromList = new Set<string>();
      for (const seenId of scopeState.knownSeenIds) {
        if (!presentIds.has(seenId)) {
          newlyRemovedFromList.add(seenId);
          scopeState.evictedSessionIds.add(seenId);
        }
      }
      for (const presentId of presentIds) {
        scopeState.knownSeenIds.add(presentId);
        scopeState.evictedSessionIds.delete(presentId);
      }
      for (const pending of pendingSessionOpensRef.current) {
        if (pending.scopeKey === requestScopeKey && newlyRemovedFromList.has(pending.requestedId)) {
          pending.invalidated = true;
        }
      }
      if (activeSyncScopeKeyRef.current === requestScopeKey) {
        protectedStore.commitAtomicInboxAndDetail({
          scopeKey: requestScopeKey,
          provenSessions: effectiveItems,
          selectedSessionId: null,
          advanceFence: true,
        });
        updateRenderedSessionsRef.current?.(() => effectiveItems);
        setSelectedSession((current) => (current && presentIds.has(current.session_id) ? current : null));
        setSelectedSessionIds((current) => {
          if (current.size === 0) return current;
          let changed = false;
          for (const id of current) {
            if (!presentIds.has(id)) {
              changed = true;
              break;
            }
          }
          if (!changed) return current;
          const next = new Set<string>();
          for (const id of current) {
            if (presentIds.has(id)) {
              next.add(id);
            }
          }
          return next;
        });
      }
      return effectiveItems;
    };

    // Phase 3 C1 Revalidation & Encrypted Read-Only Cache Path (when cache is active/ready)
    if (activeCache.getMode() === 'ready') {
      const cacheGen = ++scopeState.syncGeneration;
      const sharedPolicy = await getSharedScopedSettings({ api, cache: activeCache });
      if (sharedPolicy.admitted && sharedPolicy.activeBinding) {
        if (scopeState.syncGeneration !== cacheGen) {
          return scopeState.sessions;
        }
        const outcome = await executePhase3InboxRevalidationRound({
          api,
          cache: activeCache,
          binding: sharedPolicy.activeBinding,
          protectedStore,
          scopeKey: requestScopeKey,
          archivedView: isArchived,
          previousSelectedSessionId: selectedSessionIdRef.current,
          inboxSyncAlreadyUnsupported: scopeState.unsupported,
        });
        if (scopeState.syncGeneration !== cacheGen) {
          return scopeState.sessions;
        }
        scopeState.unsupported = outcome.persistentInboxUnsupported;
        scopeState.aclToken = outcome.aclToken;
        scopeState.streamCursor = outcome.streamAnchorCursor;
        scopeState.cursor = outcome.finalInboxCursor;
        scopeState.sessions = outcome.finalList;
        scopeState.bootstrapped = true;
        scopeState.provenAuthorizedIds = new Set(outcome.finalList.map((x) => x.session_id));
        if (activeSyncScopeKeyRef.current === requestScopeKey) {
          onInboxSyncStateChangeRef.current?.({
            aclToken: scopeState.aclToken,
            provenAuthorizedIds: Array.from(scopeState.provenAuthorizedIds),
            streamCursor: scopeState.streamCursor,
            cursor: scopeState.cursor,
          });
          setSelectedSession((current) => {
            if (!current) return null;
            return outcome.finalList.find((s) => s.session_id === current.session_id) ?? null;
          });
        }
        return outcome.finalList;
      }
    }

    // Fallback directly to /api/sessions when mock or legacy server does not support /api/sync/inbox.
    if (typeof inboxFn !== 'function') {
      const fallbackGeneration = ++scopeState.syncGeneration;
      if (serverUrl) {
        scopeState.unsupported = true;
      }
      const listed = serverUrl
        ? await api.listSessions({ archived: isArchived, include_subagents: true })
        : await api.listSessions({ archived: isArchived });
      return applyFallbackList(listed.items, fallbackGeneration);
    }
    if (scopeState.unsupported) {
      const fallbackGeneration = ++scopeState.syncGeneration;
      const listed = await api.listSessions({ archived: isArchived, include_subagents: true });
      return applyFallbackList(listed.items, fallbackGeneration);
    }

    if (scopeState.inFlight) {
      return scopeState.inFlight;
    }

    const publishScopeRemovals = (
      authGuard: Set<string> | null,
      removedGuard: ReadonlySet<string>,
      knownIdsBeforePage: ReadonlySet<string>,
      expectedGeneration: number,
    ) => {
      if (scopeState.syncGeneration !== expectedGeneration) {
        return;
      }
      const isEvicted = (sessionId: string) =>
        (authGuard !== null && !authGuard.has(sessionId)) || removedGuard.has(sessionId);

      for (const pending of pendingSessionOpensRef.current) {
        if (pending.scopeKey !== requestScopeKey) continue;
        const requestedId = pending.requestedId;
        const explicitlyRemoved = removedGuard.has(requestedId);
        const omittedFromAuth = authGuard !== null && !authGuard.has(requestedId);
        if (explicitlyRemoved || (omittedFromAuth && knownIdsBeforePage.has(requestedId))) {
          pending.invalidated = true;
          scopeState.evictedSessionIds.add(requestedId);
        } else if (omittedFromAuth) {
          pending.needsRecheck = true;
        }
      }
      if (scopeState.sessions.some((s) => isEvicted(s.session_id))) {
        scopeState.sessions = scopeState.sessions.filter((s) => !isEvicted(s.session_id));
      }
      if (activeSyncScopeKeyRef.current !== requestScopeKey) {
        return;
      }
      const evictedSnapshotSet = new Set<string>();
      for (const s of protectedStore.getSnapshot().provenSessions) {
        if (isEvicted(s.session_id)) evictedSnapshotSet.add(s.session_id);
      }
      if (evictedSnapshotSet.size > 0) {
        protectedStore.evictSessionsSynchronously(evictedSnapshotSet);
      }
      updateRenderedSessionsRef.current?.((current) => {
        if (!current || current.length === 0) return current;
        if (!current.some((s) => isEvicted(s.session_id))) return current;
        return current.filter((s) => !isEvicted(s.session_id));
      });
      setSelectedSession((current) => (current && isEvicted(current.session_id) ? null : current));
      setSelectedSessionIds((current) => {
        if (current.size === 0) return current;
        let changed = false;
        for (const id of current) {
          if (isEvicted(id)) {
            changed = true;
            break;
          }
        }
        if (!changed) return current;
        const next = new Set<string>();
        for (const id of current) {
          if (!isEvicted(id)) {
            next.add(id);
          }
        }
        return next;
      });
    };

    const drainPages = async (
      initialCursor: string,
      expectedGeneration: number,
      drainOptions: { forceFullAclSync?: boolean } = {},
    ) => {
      let cursor = initialCursor;
      const seenCursors = new Set<string>();
      if (initialCursor) {
        seenCursors.add(initialCursor);
      }
      const isColdOrResync =
        initialCursor === '' ||
        !scopeState.bootstrapped ||
        scopeState.forceFullAclSync ||
        Boolean(drainOptions.forceFullAclSync);
      const callerProvenAclToken =
        !isColdOrResync && scopeState.aclToken && scopeState.provenAuthorizedIds !== null
          ? scopeState.aclToken
          : '';
      const callerProvenAuthorizedIds =
        scopeState.provenAuthorizedIds !== null ? new Set(scopeState.provenAuthorizedIds) : null;

      let items: NativeSessionSummary[] = [];
      const rawReturnedIds = new Set<string>();
      const removed = new Set<string>();
      let authorizedIds: string[] | null | undefined = undefined;
      let consistentAuthSet: Set<string> | null | undefined = undefined;
      let terminatedByCycle = false;
      let receivedValidPayload = false;
      let page1StreamCursor: string | null = null;
      let candidateAclToken = '';
      let omittedPage1RequiresContinuationAuth = false;

      for (let page = 0; ; page += 1) {
        const prevCursor = cursor;
        // Rule 1 & Rule 2: Cold fetch, recovery/catch-up resync, and ANY continuation page (page > 0) MUST send known_acl_token = "".
        const pageKnownAclToken = page === 0 ? callerProvenAclToken : '';
        const sep = prevCursor ? prevCursor.indexOf('|') : -1;
        const updatedAfter = prevCursor ? (sep >= 0 ? prevCursor.slice(0, sep) : prevCursor) : '';
        const sessionAfter = prevCursor && sep >= 0 && updatedAfter ? prevCursor.slice(sep + 1) : '';

        const pagePayload = await inboxFn.call(api, {
          archived: isArchived,
          ...(prevCursor ? { cursor: prevCursor } : {}),
          ...(updatedAfter ? { updated_after: updatedAfter } : {}),
          ...(sessionAfter ? { session_after: sessionAfter } : {}),
          ...(pageKnownAclToken ? { known_acl_token: pageKnownAclToken } : {}),
          limit: 200,
        });

        if (scopeState.syncGeneration !== expectedGeneration) {
          break;
        }

        const rawPageItems = pagePayload
          ? Array.isArray(pagePayload.items)
            ? pagePayload.items
            : Array.isArray(pagePayload.sessions)
              ? pagePayload.sessions
              : null
          : null;

        // Handle unconfigured spy mocks (e.g. bare jest.fn() returning undefined):
        if (!pagePayload || rawPageItems === null) {
          return {
            unconfiguredMock: true as const,
            cursor: prevCursor,
            items: [] as NativeSessionSummary[],
            removedIds: [] as string[],
            authorizedIds: undefined,
            consistentAuthorizedIds: null as Set<string> | null,
            fullScanConsistentAuthorizedIds: null as Set<string> | null,
            page1StreamCursor: null as string | null,
            candidateAclToken: '',
            omittedPage1RequiresContinuationAuth: false,
            terminatedByCycle: false,
          };
        }

        receivedValidPayload = true;
        // Pin Page 1's pre-query stream_cursor as the round's sync anchor so mid-pagination mutations are never skipped.
        if (page === 0 && typeof pagePayload.stream_cursor === 'string') {
          page1StreamCursor = pagePayload.stream_cursor;
        }

        const knownIdsBeforePage = new Set<string>(scopeState.knownSeenIds);
        for (const existingSession of scopeState.sessions) {
          knownIdsBeforePage.add(existingSession.session_id);
        }
        let pageAuthSet: Set<string> | null = null;
        if (pagePayload.authorized_session_ids_omitted === true) {
          // Rule 2 & Rule 3: authorized_session_ids_omitted === true preserves proven set; never treat omitted as [] revocation!
          if (callerProvenAuthorizedIds !== null) {
            authorizedIds = Array.from(callerProvenAuthorizedIds);
            pageAuthSet = new Set(callerProvenAuthorizedIds);
            candidateAclToken =
              typeof pagePayload.acl_token === 'string' && pagePayload.acl_token.length > 0
                ? pagePayload.acl_token
                : callerProvenAclToken;
            if (page === 0 && pagePayload.has_more === true) {
              omittedPage1RequiresContinuationAuth = true;
            }
            if (consistentAuthSet === undefined) {
              consistentAuthSet = new Set(callerProvenAuthorizedIds);
            } else if (consistentAuthSet !== null) {
              for (const id of Array.from(consistentAuthSet)) {
                if (!pageAuthSet.has(id)) {
                  consistentAuthSet.delete(id);
                }
              }
            }
          } else {
            consistentAuthSet = null;
            candidateAclToken = '';
            omittedPage1RequiresContinuationAuth = true;
          }
        } else if (Array.isArray(pagePayload.authorized_session_ids)) {
          omittedPage1RequiresContinuationAuth = false;
          authorizedIds = pagePayload.authorized_session_ids;
          candidateAclToken = typeof pagePayload.acl_token === 'string' ? pagePayload.acl_token : '';
          pageAuthSet = new Set(pagePayload.authorized_session_ids);
          if (scopeState.syncGeneration === expectedGeneration) {
            scopeState.latestAuthorizedIds = pageAuthSet;
            for (const seenId of scopeState.knownSeenIds) {
              if (!pageAuthSet.has(seenId)) {
                scopeState.evictedSessionIds.add(seenId);
              }
            }
            for (const existingSession of scopeState.sessions) {
              if (!pageAuthSet.has(existingSession.session_id)) {
                scopeState.evictedSessionIds.add(existingSession.session_id);
              }
            }
            for (const authId of pagePayload.authorized_session_ids) {
              scopeState.knownSeenIds.add(authId);
            }
            for (const prevId of Array.from(scopeState.checkedAuthorizedIds)) {
              if (!pageAuthSet.has(prevId)) {
                scopeState.checkedAuthorizedIds.delete(prevId);
              }
            }
            for (const movedId of Array.from(scopeState.pendingMovedOutIds.keys())) {
              if (!pageAuthSet.has(movedId)) {
                scopeState.pendingMovedOutIds.delete(movedId);
              }
            }
            if (scopeState.sessions.some((s) => !pageAuthSet!.has(s.session_id))) {
              scopeState.sessions = scopeState.sessions.filter((s) => pageAuthSet!.has(s.session_id));
            }
          }
          for (const existing of items) {
            if (!pageAuthSet.has(existing.session_id)) {
              removed.add(existing.session_id);
              if (scopeState.syncGeneration === expectedGeneration) {
                scopeState.latestRemovedIds.add(existing.session_id);
              }
            }
          }
          items = items.filter((existing) => pageAuthSet!.has(existing.session_id));

          if (consistentAuthSet === undefined) {
            consistentAuthSet = new Set(pagePayload.authorized_session_ids);
          } else if (consistentAuthSet !== null) {
            for (const id of Array.from(consistentAuthSet)) {
              if (!pageAuthSet.has(id)) {
                consistentAuthSet.delete(id);
              }
            }
          }
        } else {
          consistentAuthSet = null;
          candidateAclToken = '';
          if (pagePayload.authorized_session_ids === null) {
            authorizedIds = null;
            if (scopeState.syncGeneration === expectedGeneration) {
              scopeState.latestAuthorizedIds = null;
            }
          }
        }

        if (Array.isArray(pagePayload.removed_session_ids)) {
          for (const removedId of pagePayload.removed_session_ids) {
            removed.add(removedId);
            if (scopeState.syncGeneration === expectedGeneration) {
              scopeState.latestRemovedIds.add(removedId);
              scopeState.pendingMovedOutIds.delete(removedId);
              if (pageAuthSet === null) {
                scopeState.evictedSessionIds.add(removedId);
              }
            }
          }
        }
        if (rawPageItems.length > 0) {
          for (const item of rawPageItems) {
            rawReturnedIds.add(item.session_id);
            if (pageAuthSet && !pageAuthSet.has(item.session_id)) {
              removed.add(item.session_id);
              if (scopeState.syncGeneration === expectedGeneration) {
                scopeState.latestRemovedIds.add(item.session_id);
                scopeState.evictedSessionIds.add(item.session_id);
              }
              continue;
            }
            if (scopeState.pendingMovedOutIds.has(item.session_id)) {
              const watermark = scopeState.pendingMovedOutIds.get(item.session_id) ?? null;
              const matchesViewArchiveState = isArchived
                ? Boolean(item.archived_at)
                : !item.archived_at;
              const movedBackAfterMutation =
                matchesViewArchiveState &&
                watermark !== null &&
                typeof item.updated_at === 'string' &&
                compareMobileTimestamps(item.updated_at, watermark) > 0;
              if (!movedBackAfterMutation) {
                removed.add(item.session_id);
                if (scopeState.syncGeneration === expectedGeneration) {
                  scopeState.latestRemovedIds.add(item.session_id);
                  scopeState.evictedSessionIds.add(item.session_id);
                }
                continue;
              }
              if (scopeState.syncGeneration === expectedGeneration) {
                scopeState.pendingMovedOutIds.delete(item.session_id);
              }
            }
            removed.delete(item.session_id);
            if (scopeState.syncGeneration === expectedGeneration) {
              scopeState.latestRemovedIds.delete(item.session_id);
              scopeState.knownSeenIds.add(item.session_id);
              scopeState.evictedSessionIds.delete(item.session_id);
            }
            items.push(item);
          }
        }
        if (pagePayload.authorized_session_ids_omitted !== true && (pageAuthSet !== null || removed.size > 0)) {
          publishScopeRemovals(pageAuthSet, removed, knownIdsBeforePage, expectedGeneration);
        } else if (removed.size > 0) {
          publishScopeRemovals(null, removed, knownIdsBeforePage, expectedGeneration);
        }

        const nextCursor =
          typeof pagePayload.cursor === 'string' && pagePayload.cursor.length > 0
            ? pagePayload.cursor
            : typeof pagePayload.next_updated_after === 'string' && pagePayload.next_updated_after.length > 0
              ? `${pagePayload.next_updated_after}|${pagePayload.next_session_after ?? ''}`
              : typeof pagePayload.cursor === 'string'
                ? pagePayload.cursor
                : prevCursor;
        cursor = nextCursor;

        if (typeof pagePayload.has_more === 'boolean') {
          if (!pagePayload.has_more) {
            break;
          }
          if (!nextCursor || nextCursor === prevCursor || seenCursors.has(nextCursor)) {
            terminatedByCycle = true;
            break;
          }
        } else if (!nextCursor || nextCursor === prevCursor) {
          break;
        } else if (seenCursors.has(nextCursor)) {
          terminatedByCycle = true;
          break;
        }
        seenCursors.add(nextCursor);
      }

      if (
        initialCursor === '' &&
        !terminatedByCycle &&
        receivedValidPayload &&
        scopeState.syncGeneration === expectedGeneration
      ) {
        for (const movedId of Array.from(scopeState.pendingMovedOutIds.keys())) {
          if (!rawReturnedIds.has(movedId)) {
            scopeState.pendingMovedOutIds.delete(movedId);
          }
        }
      }

      const finalAuthorizedSet = Array.isArray(authorizedIds) ? new Set(authorizedIds) : null;
      if (finalAuthorizedSet) {
        for (const item of items) {
          if (!finalAuthorizedSet.has(item.session_id)) {
            removed.add(item.session_id);
          }
        }
      }
      const filteredItems = items.filter(
        (item) => !removed.has(item.session_id) && (!finalAuthorizedSet || finalAuthorizedSet.has(item.session_id)),
      );
      const consistentAuthorizedIds = consistentAuthSet instanceof Set ? consistentAuthSet : null;
      const fullScanConsistentAuthorizedIds =
        initialCursor === '' && !terminatedByCycle && consistentAuthorizedIds !== null
          ? consistentAuthorizedIds
          : null;

      return {
        unconfiguredMock: !receivedValidPayload,
        cursor,
        items: filteredItems,
        removedIds: Array.from(removed),
        authorizedIds,
        consistentAuthorizedIds,
        fullScanConsistentAuthorizedIds,
        page1StreamCursor,
        candidateAclToken,
        omittedPage1RequiresContinuationAuth,
        terminatedByCycle,
      };
    };

    const myGeneration = ++scopeState.syncGeneration;
    const task = (async (): Promise<NativeSessionSummary[]> => {
      try {
        const startCursor = scopeState.bootstrapped ? scopeState.cursor : '';
        const drained = await drainPages(startCursor, myGeneration);
        if (scopeState.syncGeneration !== myGeneration) {
          return scopeState.sessions;
        }

        if (drained.unconfiguredMock) {
          if (!scopeState.bootstrapped) {
            const listed = await api.listSessions({ archived: isArchived, include_subagents: true });
            if (scopeState.syncGeneration !== myGeneration) {
              return scopeState.sessions;
            }
            return applyFallbackList(listed.items, myGeneration);
          }
          return scopeState.sessions;
        }

        let roundPage1StreamCursor = drained.page1StreamCursor;
        let latestCandidateAclToken = drained.candidateAclToken;
        let roundTerminatedByCycle = drained.terminatedByCycle;
        let finalCursor = drained.cursor;
        let merged = startCursor ? scopeState.sessions : [];
        const effectiveRemovedSet = new Set<string>();
        let effectiveAuthorizedIds = undefined as string[] | null | undefined;
        const accountedSet = new Set<string>(scopeState.checkedAuthorizedIds);

        const applyDrainStep = (
          stepStartCursor: string,
          step: Awaited<ReturnType<typeof drainPages>>,
        ) => {
          latestCandidateAclToken = step.candidateAclToken;
          if (step.terminatedByCycle) {
            roundTerminatedByCycle = true;
          }
          if (roundPage1StreamCursor === null && step.page1StreamCursor !== null) {
            roundPage1StreamCursor = step.page1StreamCursor;
          }
          const stepReturnedIds = new Set(step.items.map((item) => item.session_id));
          for (const removedId of step.removedIds) {
            effectiveRemovedSet.add(removedId);
          }
          if (step.consistentAuthorizedIds !== null) {
            for (const priorSession of merged) {
              if (!step.consistentAuthorizedIds.has(priorSession.session_id) && !stepReturnedIds.has(priorSession.session_id)) {
                effectiveRemovedSet.add(priorSession.session_id);
              }
            }
          }
          for (const item of step.items) {
            effectiveRemovedSet.delete(item.session_id);
          }
          if (Array.isArray(step.authorizedIds)) {
            effectiveAuthorizedIds = step.authorizedIds;
          } else if (step.authorizedIds === null) {
            effectiveAuthorizedIds = null;
          } else if (scopeState.latestAuthorizedIds) {
            effectiveAuthorizedIds = Array.from(scopeState.latestAuthorizedIds);
          }

          merged = mergeMobileSessions(merged, step.items, Array.from(effectiveRemovedSet));

          if (Array.isArray(effectiveAuthorizedIds)) {
            const authSet = new Set(effectiveAuthorizedIds);
            merged = merged.filter(
              (session) =>
                authSet.has(session.session_id) &&
                !effectiveRemovedSet.has(session.session_id) &&
                !scopeState.latestRemovedIds.has(session.session_id),
            );
            const deltaRemovedLookup = stepStartCursor !== '' ? new Set(step.removedIds) : null;
            for (const prevId of Array.from(accountedSet)) {
              const continuouslyAuthorized =
                step.consistentAuthorizedIds !== null
                  ? step.consistentAuthorizedIds.has(prevId) && authSet.has(prevId)
                  : authSet.has(prevId);
              if (!continuouslyAuthorized || (deltaRemovedLookup && deltaRemovedLookup.has(prevId))) {
                accountedSet.delete(prevId);
              }
            }
            for (const returnedId of stepReturnedIds) {
              if (
                authSet.has(returnedId) &&
                !effectiveRemovedSet.has(returnedId) &&
                !scopeState.latestRemovedIds.has(returnedId)
              ) {
                accountedSet.add(returnedId);
              }
            }
            if (step.consistentAuthorizedIds !== null) {
              for (const session of merged) {
                const id = session.session_id;
                if (step.consistentAuthorizedIds.has(id) && authSet.has(id)) {
                  accountedSet.add(id);
                }
              }
            }
            if (step.fullScanConsistentAuthorizedIds) {
              for (const consistentId of step.fullScanConsistentAuthorizedIds) {
                if (authSet.has(consistentId)) {
                  accountedSet.add(consistentId);
                }
              }
            }
          } else {
            merged = merged.filter(
              (session) =>
                !effectiveRemovedSet.has(session.session_id) &&
                !scopeState.latestRemovedIds.has(session.session_id),
            );
          }

          if (step.cursor && (!finalCursor || compareMobileInboxCursors(step.cursor, finalCursor) > 0)) {
            finalCursor = step.cursor;
          }
        };

        applyDrainStep(startCursor, drained);

        let needsAuthoritativeCatchUp = drained.omittedPage1RequiresContinuationAuth;

        // Whenever ANY authorized ID is not yet proven accounted-for in this archive view
        // (including mid-bootstrap grants arriving on Page 2..N or incremental re-grants),
        // or if Page 1 omitted authorized_session_ids on a multi-page response without authoritative continuation,
        // run bounded catch-up scans from cursor="" with known_acl_token = ""!
        const maxCatchUpPasses = 2;
        for (let pass = 0; pass < maxCatchUpPasses; pass += 1) {
          const unaccountedGrants = Array.isArray(effectiveAuthorizedIds)
            ? effectiveAuthorizedIds.filter((id) => !accountedSet.has(id))
            : [];
          if (!needsAuthoritativeCatchUp && unaccountedGrants.length === 0) break;
          needsAuthoritativeCatchUp = false;
          const catchUp = await drainPages('', myGeneration, { forceFullAclSync: true });
          if (scopeState.syncGeneration !== myGeneration) {
            return scopeState.sessions;
          }
          if (catchUp.unconfiguredMock) break;
          applyDrainStep('', catchUp);
        }

        const latestAuthSet = Array.isArray(effectiveAuthorizedIds)
          ? new Set(effectiveAuthorizedIds)
          : scopeState.latestAuthorizedIds;
        if (latestAuthSet) {
          merged = merged.filter((session) => latestAuthSet.has(session.session_id));
        }

        // Atomically promote (aclToken, provenAuthorizedIds, page1StreamCursor) ONLY AFTER final page + catch-up complete!
        scopeState.checkedAuthorizedIds = accountedSet;
        for (const accountedId of accountedSet) {
          if (!latestAuthSet || latestAuthSet.has(accountedId)) {
            scopeState.evictedSessionIds.delete(accountedId);
          }
        }
        scopeState.forceFullAclSync = false;
        if (!roundTerminatedByCycle && Array.isArray(effectiveAuthorizedIds)) {
          scopeState.aclToken = latestCandidateAclToken;
          scopeState.provenAuthorizedIds = new Set(effectiveAuthorizedIds);
          scopeState.latestAuthorizedIds = new Set(effectiveAuthorizedIds);
        } else {
          scopeState.aclToken = '';
          scopeState.provenAuthorizedIds = null;
        }
        if (!roundTerminatedByCycle && roundPage1StreamCursor !== null) {
          scopeState.streamCursor = roundPage1StreamCursor;
        }
        scopeState.sessions = merged;
        scopeState.cursor = finalCursor;
        scopeState.bootstrapped = true;

        if (activeSyncScopeKeyRef.current === requestScopeKey) {
          protectedStore.commitAtomicInboxAndDetail({
            scopeKey: requestScopeKey,
            provenSessions: merged,
            selectedSessionId: null,
          });
          if (merged.length > 0) {
            recordInboxProofReadyFirstRaf();
          }
          onInboxSyncStateChangeRef.current?.({
            aclToken: scopeState.aclToken,
            provenAuthorizedIds: scopeState.provenAuthorizedIds
              ? Array.from(scopeState.provenAuthorizedIds)
              : null,
            streamCursor: scopeState.streamCursor,
            cursor: scopeState.cursor,
          });
          setSelectedSession((current) => {
            if (!current) return null;
            if (effectiveRemovedSet.has(current.session_id) || scopeState.latestRemovedIds.has(current.session_id)) {
              return null;
            }
            if (latestAuthSet && !latestAuthSet.has(current.session_id)) {
              return null;
            }
            return current;
          });
        }

        return merged;
      } catch (error) {
        const status =
          error instanceof AgentHubApiError
            ? error.status
            : (error as { status?: number } | null | undefined)?.status;

        if (status === 401 || status === 403) {
          scopeState.syncGeneration += 1;
          scopeState.sessions = [];
          scopeState.cursor = '';
          scopeState.aclToken = '';
          scopeState.provenAuthorizedIds = null;
          scopeState.streamCursor = '';
          scopeState.forceFullAclSync = false;
          scopeState.bootstrapped = false;
          scopeState.latestAuthorizedIds = null;
          scopeState.latestRemovedIds.clear();
          scopeState.checkedAuthorizedIds.clear();
          scopeState.knownSeenIds.clear();
          scopeState.evictedSessionIds.clear();
          scopeState.pendingMovedOutIds.clear();
          for (const pending of pendingSessionOpensRef.current) {
            if (pending.scopeKey === requestScopeKey || pending.identityKey === identityScopeKey) {
              pending.invalidated = true;
            }
          }
          if (activeSyncScopeKeyRef.current === requestScopeKey) {
            protectedStore.advanceFenceAndReset(requestScopeKey);
            onInboxSyncStateChangeRef.current?.({
              aclToken: '',
              provenAuthorizedIds: null,
              streamCursor: '',
              cursor: '',
            });
            setSelectedSession(null);
            setSelectedSessionIds((current) => (current.size === 0 ? current : new Set()));
          }
          throw error;
        }

        if (status === 400) {
          // Single-shot 400 cursor repair: fall back to listSessions({ archived, include_subagents: true }) WITHOUT setting persistent unsupported!
          if (scopeState.syncGeneration !== myGeneration) {
            return scopeState.sessions;
          }
          const listed = await api.listSessions({ archived: isArchived, include_subagents: true });
          if (scopeState.syncGeneration !== myGeneration) {
            return scopeState.sessions;
          }
          return applyFallbackList(listed.items, myGeneration);
        }

        if (status === 404 || status === 405 || status === 501) {
          if (scopeState.syncGeneration !== myGeneration) {
            return scopeState.sessions;
          }
          scopeState.unsupported = true;
          const listed = await api.listSessions({ archived: isArchived, include_subagents: true });
          if (scopeState.syncGeneration !== myGeneration) {
            return scopeState.sessions;
          }
          return applyFallbackList(listed.items, myGeneration);
        }

        // Any mid-drain failure forces full ACL verification (known_acl_token = "") on retry.
        scopeState.aclToken = '';
        scopeState.forceFullAclSync = true;
        throw error;
      }
    })();

    scopeState.inFlight = task;
    try {
      return await task;
    } finally {
      if (scopeState.inFlight === task) {
        scopeState.inFlight = null;
      }
    }
  }, [activeCache, api, archiveView, getOrCreateScopeState, protectedStore, serverUrl, syncScopeKey]);

  const resource = useAsyncResource(loadSessions, {
    onError: onRequestError,
    resetKey: syncScopeKey,
  });
  updateRenderedSessionsRef.current = resource.updateData;
  const loadOverviewContext = useCallback(async () => {
    const [workersPayload, permissionsPayload, tasksPayload] = await Promise.all([
      api.listWorkers(),
      api.listPermissions(undefined, 'pending'),
      api.listTasks(undefined),
    ]);
    return {
      workers: workersPayload.items,
      permissions: permissionsPayload.items,
      tasks: tasksPayload.items,
    };
  }, [api]);
  const overviewResource = useAsyncResource(loadOverviewContext, {
    onError: onRequestError,
    resetKey: identityScopeKey,
  });
  const fenceSnapshot = useProtectedFenceSnapshot(protectedStore);
  const effectiveSessionSource =
    fenceSnapshot.scopeKey === syncScopeKey ? fenceSnapshot.provenSessions : (resource.data ?? []);
  const sessions = useMemo(
    () => sortSessionsByRecentActivity(effectiveSessionSource),
    [effectiveSessionSource],
  );
  const overviewProjection = useMemo(
    () => projectRuntimeOverview(
      sessions,
      overviewResource.data?.workers ?? [],
      overviewResource.data?.permissions ?? [],
      overviewResource.data?.tasks ?? [],
    ),
    [overviewResource.data, sessions],
  );
  const availableBackends = useMemo(
    () => ['all', ...filterBackendKeys(sessions.map((item) => item.backend))],
    [sessions],
  );
  const subagentsByParentId = useMemo(() => {
    const grouped = new Map<string, NativeSessionSummary[]>();
    for (const item of sessions) {
      if (item.session_role === 'subagent' && item.parent_session_id) {
        const current = grouped.get(item.parent_session_id);
        if (current) current.push(item);
        else grouped.set(item.parent_session_id, [item]);
      }
    }
    return grouped;
  }, [sessions]);
  const availableStatuses = useMemo(
    () => [...new Set(sessions.map((item) => item.status))],
    [sessions],
  );
  const availableWorkers = useMemo(
    () => [...new Set(sessions.map((item) => item.worker_id).filter(Boolean))],
    [sessions],
  );
  const activeFilterCount = Number(backendFilter !== 'all')
    + Number(statusFilter !== 'all')
    + Number(workerFilter !== 'all')
    + Number(hierarchyFilter !== 'primary');
  const normalizedQuery = query.trim().toLowerCase();
  const filteredSessions = useMemo(() => {
    const matchesSessionQuery = (candidate: NativeSessionSummary) => {
      const haystack = [
        candidate.title,
        candidate.backend,
        backendLabel(candidate.backend),
        candidate.worker_id,
        candidate.project_name,
        candidate.workspace_root,
        candidate.last_message,
        candidate.activity_summary,
        candidate.subagent_role,
      ].filter(Boolean).join(' ').toLowerCase();
      return haystack.includes(normalizedQuery);
    };
    return sessions.filter((session) => {
      const role = session.session_role ?? 'primary';
      if (hierarchyFilter === 'primary' && role === 'subagent') return false;
      if (hierarchyFilter === 'subagent' && role !== 'subagent') return false;
      if (backendFilter !== 'all' && session.backend?.trim().toLowerCase() !== backendFilter) return false;
      if (statusFilter !== 'all' && session.status !== statusFilter) return false;
      if (workerFilter !== 'all' && session.worker_id !== workerFilter) return false;
      if (!normalizedQuery) return true;
      if (matchesSessionQuery(session)) return true;
      if (hierarchyFilter === 'primary') {
        return (subagentsByParentId.get(session.session_id) ?? []).some(matchesSessionQuery);
      }
      return false;
    });
  }, [backendFilter, hierarchyFilter, normalizedQuery, sessions, statusFilter, subagentsByParentId, workerFilter]);
  const availableLaunchWorkers = useMemo(
    () => launchWorkers.filter((worker) => normalizedBackends(worker).length > 0 && worker.status !== 'offline'),
    [launchWorkers],
  );
  const launchWorker = useMemo(
    () => availableLaunchWorkers.find((worker) => worker.worker_id === launchDraft.workerId) ?? null,
    [availableLaunchWorkers, launchDraft.workerId],
  );
  const launchBackends = useMemo(
    () => normalizedBackends(launchWorker),
    [launchWorker],
  );
  const launchProvider = useMemo(
    () => launchProviders.find((provider) => (
      provider.worker_id === launchDraft.workerId && provider.backend.toLowerCase() === launchDraft.backend
    )),
    [launchDraft.backend, launchDraft.workerId, launchProviders],
  );
  const launchModels = useMemo(() => providerModels(launchProvider), [launchProvider]);
  const launchSandboxModes = useMemo(() => providerModes(launchProvider, 'sandbox_mode'), [launchProvider]);
  const launchApprovalModes = useMemo(() => providerModes(launchProvider, 'approval_mode'), [launchProvider]);
  const launchPermissionModes = useMemo(() => providerModes(launchProvider, 'permission_mode'), [launchProvider]);
  const launchInteractionBridges = useMemo(() => providerModes(launchProvider, 'interaction_bridge'), [launchProvider]);
  const launchEffortModes = useMemo(() => providerModes(launchProvider, 'effort'), [launchProvider]);
  const launchAgents = useMemo(() => providerModes(launchProvider, 'agent'), [launchProvider]);
  const supportsLaunchThinking = launchProvider?.features?.thinking === true;
  const supportsLaunchYolo = launchProvider?.features?.yolo === true;
  const supportsLaunchEffort = launchEffortModes.length > 0 || launchProvider?.features?.effort === true;

  useEffect(() => {
    void loadComposerPreferences();
  }, [loadComposerPreferences]);

  useEffect(() => {
    let previousState = AppState.currentState;
    const subscription = AppState.addEventListener('change', (nextState) => {
      if (previousState !== 'active' && nextState === 'active') {
        void resource.reloadSilently();
        void loadComposerPreferences();
        if (viewMode === 'overview') void overviewResource.reloadSilently();
      }
      previousState = nextState;
    });
    const timer = setInterval(() => {
      if (previousState === 'background' || previousState === 'inactive') return;
      void resource.reloadSilently();
      if (viewMode === 'overview') void overviewResource.reloadSilently();
    }, 15_000);

    return () => {
      clearInterval(timer);
      subscription?.remove?.();
    };
  }, [loadComposerPreferences, overviewResource.reloadSilently, resource.reloadSilently, viewMode]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      for (const pending of pendingSessionOpensRef.current) {
        pending.invalidated = true;
      }
      pendingSessionOpensRef.current.clear();
    };
  }, []);

  const previousIdentityScopeKeyRef = useRef(identityScopeKey);
  useEffect(() => {
    if (Object.is(previousIdentityScopeKeyRef.current, identityScopeKey)) return;
    previousIdentityScopeKeyRef.current = identityScopeKey;
    for (const pending of pendingSessionOpensRef.current) {
      if (pending.identityKey !== identityScopeKey) {
        pending.invalidated = true;
      }
    }
    setSelectedSession(null);
    setSelectedSessionIds((current) => (current.size === 0 ? current : new Set()));
  }, [identityScopeKey]);

  const openSessionAsync = useCallback(
    (
      targetId: string,
      options?: {
        isCancelled?: () => boolean;
        onSettled?: () => void;
      },
    ) => {
      const capturedScopeKey = activeSyncScopeKeyRef.current;
      const capturedIdentityKey = activeIdentityScopeKeyRef.current;
      const pending: PendingSessionOpen = {
        requestedId: targetId,
        scopeKey: capturedScopeKey,
        identityKey: capturedIdentityKey,
        invalidated: false,
        needsRecheck: false,
      };
      pendingSessionOpensRef.current.add(pending);

      const isStillValid = () =>
        mountedRef.current &&
        !options?.isCancelled?.() &&
        !pending.invalidated &&
        activeSyncScopeKeyRef.current === capturedScopeKey &&
        activeIdentityScopeKeyRef.current === capturedIdentityKey;

      void (async () => {
        try {
          let payload = await api.getSession(targetId);
          if (!isStillValid()) {
            return;
          }

          let recheckPasses = 0;
          while (pending.needsRecheck && recheckPasses < 3) {
            pending.needsRecheck = false;
            recheckPasses += 1;
            try {
              payload = await api.getSession(targetId);
            } catch (recheckError) {
              if (!isStillValid()) {
                return;
              }
              const recheckStatus =
                recheckError instanceof AgentHubApiError
                  ? recheckError.status
                  : (recheckError as { status?: number } | null | undefined)?.status;
              if (recheckStatus === 403 || recheckStatus === 404 || recheckStatus === 410) {
                inboxStatesByScopeRef.current.get(capturedScopeKey)?.evictedSessionIds.add(targetId);
              } else if (recheckStatus === 401) {
                onRequestError?.(recheckError);
              }
              return;
            }
            if (!isStillValid()) {
              return;
            }
          }
          if (pending.needsRecheck) {
            return;
          }

          const resolvedSession = payload?.session;
          if (!resolvedSession || typeof resolvedSession.session_id !== 'string') {
            return;
          }
          const resolvedId = resolvedSession.session_id;
          const currentScope = inboxStatesByScopeRef.current.get(capturedScopeKey);
          if (currentScope) {
            if (
              currentScope.evictedSessionIds.has(targetId) ||
              currentScope.evictedSessionIds.has(resolvedId)
            ) {
              return;
            }
            if (
              currentScope.latestAuthorizedIds !== null &&
              ((currentScope.knownSeenIds.has(targetId) && !currentScope.latestAuthorizedIds.has(targetId)) ||
                (currentScope.knownSeenIds.has(resolvedId) && !currentScope.latestAuthorizedIds.has(resolvedId)))
            ) {
              return;
            }
          }
          setSelectedSession(resolvedSession);
        } catch (error) {
          if (isStillValid()) {
            onRequestError?.(error);
          }
        } finally {
          pendingSessionOpensRef.current.delete(pending);
          options?.onSettled?.();
        }
      })();

      return () => {
        pending.invalidated = true;
        pendingSessionOpensRef.current.delete(pending);
      };
    },
    [api, onRequestError],
  );

  useEffect(() => {
    if (!requestedSessionId) return;
    let cancelled = false;
    const cancelPending = openSessionAsync(requestedSessionId, {
      isCancelled: () => cancelled,
      onSettled: () => onRequestedSessionHandled?.(requestedSessionId),
    });
    return () => {
      cancelled = true;
      cancelPending();
    };
  }, [onRequestedSessionHandled, openSessionAsync, requestedSessionId]);

  useEffect(() => {
    for (const pending of pendingSessionOpensRef.current) {
      if (pending.scopeKey !== syncScopeKey) {
        pending.invalidated = true;
      }
    }
    setBatchSelecting(false);
    setSelectedSessionIds(new Set());
    setBatchConfirmOpen(false);
    setBatchError(null);
  }, [archiveView, syncScopeKey]);

  function toggleBatchSession(sessionId: string) {
    setSelectedSessionIds((current) => {
      const next = new Set(current);
      if (next.has(sessionId)) next.delete(sessionId);
      else next.add(sessionId);
      return next;
    });
  }

  async function submitBatchArchive() {
    const sessionIds = [...selectedSessionIds];
    if (sessionIds.length === 0) return;
    const capturedScopeKey = syncScopeKey;
    const capturedIdentityKey = identityScopeKey;
    const capturedArchiveView = archiveView;
    setBatchBusy(true);
    setBatchError(null);
    try {
      const mutate = capturedArchiveView === 'archived' ? api.unarchiveSession : api.archiveSession;
      const originScopeBefore = inboxStatesByScopeRef.current.get(capturedScopeKey);
      const localUpdatedById = new Map<string, string>();
      if (originScopeBefore) {
        for (const existing of originScopeBefore.sessions) {
          if (typeof existing.updated_at === 'string' && existing.updated_at.length > 0) {
            localUpdatedById.set(existing.session_id, existing.updated_at);
          }
        }
      }

      const succeededIds = new Set<string>();
      const oppositeScopeKey = `${capturedIdentityKey}|${capturedArchiveView === 'archived' ? 'active' : 'archived'}`;

      const reconcileAcknowledgedMove = (targetId: string, response: unknown) => {
        succeededIds.add(targetId);
        const mutatedSession = (
          response as { session?: NativeSessionSummary } | null | undefined
        )?.session;
        const candidates = [
          mutatedSession?.archived_at,
          mutatedSession?.updated_at,
          localUpdatedById.get(targetId),
        ].filter((ts): ts is string => typeof ts === 'string' && ts.length > 0);
        let watermark: string | null = null;
        for (const candidate of candidates) {
          if (watermark === null || compareMobileTimestamps(candidate, watermark) > 0) {
            watermark = candidate;
          }
        }

        for (const pending of pendingSessionOpensRef.current) {
          if (pending.scopeKey === capturedScopeKey && pending.requestedId === targetId) {
            pending.invalidated = true;
          }
        }
        const originScope = inboxStatesByScopeRef.current.get(capturedScopeKey);
        if (originScope) {
          originScope.syncGeneration += 1;
          originScope.inFlight = null;
          originScope.sessions = originScope.sessions.filter((item) => item.session_id !== targetId);
          originScope.latestRemovedIds.add(targetId);
          originScope.evictedSessionIds.add(targetId);
          originScope.pendingMovedOutIds.set(targetId, watermark);
        }
        const oppositeScope = inboxStatesByScopeRef.current.get(oppositeScopeKey);
        if (oppositeScope) {
          oppositeScope.syncGeneration += 1;
          oppositeScope.inFlight = null;
          oppositeScope.latestRemovedIds.delete(targetId);
          oppositeScope.evictedSessionIds.delete(targetId);
          oppositeScope.checkedAuthorizedIds.delete(targetId);
          oppositeScope.pendingMovedOutIds.delete(targetId);
        }
        if (mountedRef.current && activeSyncScopeKeyRef.current === capturedScopeKey) {
          protectedStore.evictSessionsSynchronously(new Set([targetId]));
          updateRenderedSessionsRef.current?.((current) => {
            if (!current || current.length === 0) return current;
            if (!current.some((item) => item.session_id === targetId)) return current;
            return current.filter((item) => item.session_id !== targetId);
          });
          setSelectedSession((current) => (current && current.session_id === targetId ? null : current));
          setSelectedSessionIds((current) => {
            if (!current.has(targetId)) return current;
            const next = new Set(current);
            next.delete(targetId);
            return next;
          });
        }
      };

      const outcomes = await Promise.allSettled(
        sessionIds.map(async (sessionId) => {
          const response = await mutate(sessionId, csrfToken);
          reconcileAcknowledgedMove(sessionId, response);
          return { sessionId, response };
        }),
      );

      const failedIds = new Set<string>();
      let firstError: unknown = undefined;
      let hasError = false;

      for (let idx = 0; idx < outcomes.length; idx += 1) {
        const outcome = outcomes[idx]!;
        const targetId = sessionIds[idx]!;
        if (outcome.status === 'rejected') {
          failedIds.add(targetId);
          if (!hasError) {
            hasError = true;
            firstError = outcome.reason;
          }
        }
      }

      if (failedIds.size === 0) {
        if (mountedRef.current && activeSyncScopeKeyRef.current === capturedScopeKey) {
          setBatchConfirmOpen(false);
          setBatchSelecting(false);
          setSelectedSessionIds((current) => (current.size === 0 ? current : new Set()));
          setLaunchNotice(
            capturedArchiveView === 'archived'
              ? `已恢复 ${succeededIds.size} 个会话`
              : `已归档 ${succeededIds.size} 个会话`,
          );
          await resource.reload();
        }
      } else if (mountedRef.current && activeIdentityScopeKeyRef.current === capturedIdentityKey) {
        onRequestError?.(firstError);
        if (activeSyncScopeKeyRef.current === capturedScopeKey) {
          if (succeededIds.size > 0) {
            const actionVerb = capturedArchiveView === 'archived' ? '恢复' : '归档';
            setBatchError(
              `已${actionVerb} ${succeededIds.size} 个会话，其余 ${failedIds.size} 个失败：${errorMessage(firstError)}`,
            );
            await resource.reloadSilently();
          } else {
            setBatchError(errorMessage(firstError));
          }
        }
      }
    } finally {
      if (mountedRef.current) {
        setBatchBusy(false);
      }
    }
  }

  async function openLaunch() {
    const capturedIdentityKey = activeIdentityScopeKeyRef.current;
    setLaunchOpen(true);
    setLaunchLoading(true);
    setLaunchError(null);
    try {
      const [workersPayload, providersPayload] = await Promise.all([
        api.listWorkers(),
        api.listProviderSnapshots(),
      ]);
      if (!mountedRef.current || activeIdentityScopeKeyRef.current !== capturedIdentityKey) {
        return;
      }
      const workers = workersPayload.items.filter((worker) => (
        worker.status !== 'offline' && normalizedBackends(worker).length > 0
      ));
      setLaunchWorkers(workers);
      setLaunchProviders(providersPayload.items);
      const initialWorker = workers.find((worker) => worker.worker_id === launchDraft.workerId) ?? workers[0];
      if (initialWorker) {
        const backend = normalizedBackends(initialWorker).includes(launchDraft.backend)
          ? launchDraft.backend
          : normalizedBackends(initialWorker)[0] ?? '';
        setLaunchDraft((current) => ({
          ...current,
          workerId: initialWorker.worker_id,
          backend,
          workspaceRoot: initialWorker.workspace_roots?.includes(current.workspaceRoot)
            ? current.workspaceRoot
            : initialWorker.workspace_roots?.[0] ?? '',
          model: '',
          sandboxMode: '',
          approvalMode: '',
          permissionMode: '',
          interactionBridge: '',
          effort: '',
          agent: '',
          thinking: '',
          yolo: false,
        }));
      }
    } catch (error) {
      if (mountedRef.current && activeIdentityScopeKeyRef.current === capturedIdentityKey) {
        onRequestError?.(error);
        setLaunchError(errorMessage(error));
      }
    } finally {
      if (mountedRef.current) {
        setLaunchLoading(false);
      }
    }
  }

  function chooseLaunchWorker(worker: NativeWorkerSummary) {
    const backend = normalizedBackends(worker)[0] ?? '';
    setLaunchDraft((current) => ({
      ...current,
      workerId: worker.worker_id,
      backend,
      workspaceRoot: worker.workspace_roots?.[0] ?? '',
      model: '',
      sandboxMode: '',
      approvalMode: '',
      permissionMode: '',
      interactionBridge: '',
      effort: '',
      agent: '',
      thinking: '',
      yolo: false,
    }));
  }

  function chooseLaunchBackend(backend: string) {
    setLaunchDraft((current) => ({
      ...current,
      backend,
      model: '',
      sandboxMode: '',
      approvalMode: '',
      permissionMode: '',
      interactionBridge: '',
      effort: '',
      agent: '',
      thinking: '',
      yolo: false,
    }));
  }

  async function submitLaunch() {
    const prompt = launchDraft.prompt.trim();
    if (!launchDraft.workerId || !launchDraft.backend || !launchDraft.workspaceRoot || !prompt) {
      setLaunchError('请选择节点、后端和工作目录，并填写初始提示词');
      return;
    }
    const capturedIdentityKey = activeIdentityScopeKeyRef.current;
    setLaunchBusy(true);
    setLaunchError(null);
    try {
      const controls: NativeSessionControls = {
        ...(launchDraft.model ? { model: launchDraft.model } : {}),
        ...(launchDraft.sandboxMode ? { sandbox_mode: launchDraft.sandboxMode } : {}),
        ...(launchDraft.backend !== 'claude' && launchDraft.approvalMode
          ? { approval_mode: launchDraft.approvalMode }
          : {}),
        ...(launchDraft.permissionMode ? { permission_mode: launchDraft.permissionMode } : {}),
        ...(launchDraft.interactionBridge ? { interaction_bridge: launchDraft.interactionBridge } : {}),
        ...(launchDraft.effort ? { effort: launchDraft.effort } : {}),
        ...(launchDraft.agent ? { agent: launchDraft.agent } : {}),
        ...(launchDraft.thinking ? { thinking: launchDraft.thinking === 'true' } : {}),
        ...(launchDraft.yolo ? { yolo: true } : {}),
      };
      const payload: NativeSessionStartInput = {
        worker_id: launchDraft.workerId,
        backend: launchDraft.backend,
        workspace_root: launchDraft.workspaceRoot,
        ...(launchDraft.namespace.trim() ? { namespace: launchDraft.namespace.trim() } : {}),
        prompt,
        ...(launchDraft.title.trim() ? { title: launchDraft.title.trim() } : {}),
        ...(Object.keys(controls).length > 0 ? { controls } : {}),
      };
      await api.startSession(payload, csrfToken);
      if (!mountedRef.current || activeIdentityScopeKeyRef.current !== capturedIdentityKey) {
        return;
      }
      setLaunchOpen(false);
      setLaunchDraft(emptyLaunchDraft);
      setLaunchNotice('创建请求已排队，节点会在可用后启动会话');
      await resource.reload();
    } catch (error) {
      if (mountedRef.current && activeIdentityScopeKeyRef.current === capturedIdentityKey) {
        onRequestError?.(error);
        setLaunchError(errorMessage(error));
      }
    } finally {
      if (mountedRef.current) {
        setLaunchBusy(false);
      }
    }
  }

  const batchSelectingRef = useRef(batchSelecting);
  batchSelectingRef.current = batchSelecting;
  const handleSessionPress = useCallback((item: NativeSessionSummary) => {
    if (batchSelectingRef.current) {
      setSelectedSessionIds((current) => {
        const next = new Set(current);
        if (next.has(item.session_id)) next.delete(item.session_id);
        else next.add(item.session_id);
        return next;
      });
    } else {
      recordSessionRowPressTimestamp();
      if (activeCache.getMode() === 'ready') {
        void activeCache.captureCurrentPolicyBindingReadOnly().then((binding) => {
          if (!binding) return;
          return activeCache.readTimeline(binding, item.session_id).then((cachedTl) => {
            if (cachedTl) {
              protectedStore.updateSessionTimeline(
                item.session_id,
                cachedTl.items as unknown as never[],
              );
            }
          });
        });
      }
      setSelectedSession(item);
    }
  }, [activeCache, protectedStore]);

  useEffect(() => {
    registerDiagnosticSessionRowPressHandler((targetSessionId: string) => {
      if (selectedSession !== null) return false;
      const match = filteredSessions.find((s) => s.session_id === targetSessionId);
      if (!match) return false;
      handleSessionPress(match);
      return true;
    });
    return () => {
      registerDiagnosticSessionRowPressHandler(null);
    };
  }, [filteredSessions, handleSessionPress, selectedSession]);

  const renderSession = useCallback(
    ({ item }: { item: NativeSessionSummary }) => {
      const children = subagentsByParentId.get(item.session_id) ?? [];
      const runningSubagentCount = children.filter((child) => child.status === 'running').length;
      return (
        <SessionRow
          batchSelecting={batchSelecting}
          item={item}
          onPress={handleSessionPress}
          runningSubagentCount={runningSubagentCount}
          selected={selectedSessionIds.has(item.session_id)}
          subagentCount={children.length}
        />
      );
    },
    [batchSelecting, handleSessionPress, selectedSessionIds, subagentsByParentId],
  );

  if (selectedSession) {
    const cachedSeed = fenceSnapshot.timelinesBySessionId[selectedSession.session_id] ?? null;
    return (
      <ProtectedSubtreeBoundary>
        <SessionDetailScreen
          api={api}
          canOperate={canOperate}
          canTerminate={canTerminate}
          childSubagents={subagentsByParentId.get(selectedSession.session_id) ?? []}
          csrfToken={csrfToken}
          initialCachedTimeline={cachedSeed}
          onBack={() => {
            setSelectedSession(null);
            void resource.reloadSilently();
          }}
          onOpenRelatedSession={(sessionId) => {
            const currentScope = inboxStatesByScopeRef.current.get(activeSyncScopeKeyRef.current);
            if (currentScope?.evictedSessionIds.has(sessionId)) {
              return;
            }
            const found = sessions.find((item) => item.session_id === sessionId);
            if (found) {
              recordSessionRowPressTimestamp();
              setSelectedSession(found);
              return;
            }
            openSessionAsync(sessionId);
          }}
          onRequestError={onRequestError}
          focusedPermissionId={requestedPermissionId}
          onFocusedPermissionHandled={onRequestedPermissionHandled}
          onOpenFile={(sessionId, path) => onOpenFile?.({ sessionId, path })}
          protectedStore={protectedStore}
          quickReplies={composerPreferences.quick_replies}
          session={selectedSession}
          voiceLanguage={composerPreferences.voice_language}
        />
      </ProtectedSubtreeBoundary>
    );
  }

  const showEmptyMatches = (Boolean(normalizedQuery) || backendFilter !== 'all' || activeFilterCount > 0)
    && sessions.length > 0
    && filteredSessions.length === 0;
  const fullState = resource.loading || (resource.error !== null && resource.data === null) || (sessions.length === 0 && !normalizedQuery);
  return (
    <ProtectedSubtreeBoundary>
    <SafeAreaView edges={['top']} style={styles.screen}>
      <ResourceHeader
        actions={(
          <>
            {viewMode === 'inbox' ? (
              <Pressable
                accessibilityLabel={searchOpen ? '关闭会话搜索' : '打开会话搜索'}
                accessibilityRole="button"
                hitSlop={hitSlop}
                onPress={() => {
                  if (searchOpen && query) setQuery('');
                  setSearchOpen((open) => !open);
                }}
                style={({ pressed }) => [styles.headerIconAction, searchOpen && styles.headerIconActionSelected, pressed && styles.cardPressed]}
              >
                <Ionicons color={searchOpen ? colors.onAccent : colors.accent} name={searchOpen ? 'close' : 'search-outline'} size={20} />
              </Pressable>
            ) : null}
            {canOperate ? (
              <Pressable
                accessibilityLabel="新建会话"
                accessibilityRole="button"
                hitSlop={hitSlop}
                onPress={() => void openLaunch()}
                style={({ pressed }) => [styles.headerIconAction, styles.headerPrimaryAction, pressed && styles.cardPressed]}
              >
                <Ionicons color={colors.onAccent} name="add" size={21} />
              </Pressable>
            ) : null}
          </>
        )}
        compact
        onRefresh={resource.reload}
        refreshLabel="刷新会话"
        refreshing={resource.loading || resource.refreshing}
        title="会话"
      />
      <View style={styles.viewModeSwitch}>
        <Pressable
          accessibilityLabel="查看运行总览"
          accessibilityRole="button"
          accessibilityState={{ selected: viewMode === 'overview' }}
          onPress={() => {
            setArchiveView('active');
            setFilterOpen(false);
            setViewMode('overview');
            void overviewResource.reload();
          }}
          style={[styles.viewModeButton, viewMode === 'overview' && styles.viewModeButtonSelected]}
        >
          <Ionicons color={viewMode === 'overview' ? colors.onAccent : colors.muted} name="pulse-outline" size={17} />
          <Text style={[styles.viewModeText, viewMode === 'overview' && styles.viewModeTextSelected]}>总览</Text>
        </Pressable>
        <Pressable
          accessibilityLabel="查看会话收件箱"
          accessibilityRole="button"
          accessibilityState={{ selected: viewMode === 'inbox' }}
          onPress={() => setViewMode('inbox')}
          style={[styles.viewModeButton, viewMode === 'inbox' && styles.viewModeButtonSelected]}
        >
          <Ionicons color={viewMode === 'inbox' ? colors.onAccent : colors.muted} name="chatbubbles-outline" size={17} />
          <Text style={[styles.viewModeText, viewMode === 'inbox' && styles.viewModeTextSelected]}>会话</Text>
        </Pressable>
      </View>
      {viewMode === 'inbox' && searchOpen ? <View style={styles.searchWrap}>
        <Ionicons color={colors.muted} name="search-outline" size={18} />
        <TextInput
          accessibilityLabel="搜索会话"
          autoCapitalize="none"
          autoCorrect={false}
          onChangeText={setQuery}
          placeholder="搜索会话、项目或 worker"
          placeholderTextColor={colors.muted}
          style={styles.searchInput}
          value={query}
        />
        {query ? (
          <Pressable
            accessibilityLabel="清空搜索"
            accessibilityRole="button"
            onPress={() => setQuery('')}
            style={({ pressed }) => [styles.clearButton, pressed && styles.cardPressed]}
          >
            <Ionicons color={colors.muted} name="close-circle" size={18} />
          </Pressable>
        ) : null}
      </View> : null}
      {viewMode === 'inbox' ? <View style={styles.archiveSwitch}>
        <Pressable
          accessibilityLabel="查看活动会话"
          accessibilityRole="button"
          onPress={() => {
            setArchiveView('active');
            setBackendFilter('all');
          }}
          style={({ pressed }) => [styles.archiveChip, archiveView === 'active' && styles.archiveChipSelected, pressed && styles.cardPressed]}
        >
          <Text style={[styles.archiveChipText, archiveView === 'active' && styles.archiveChipTextSelected]}>收件箱</Text>
        </Pressable>
        <Pressable
          accessibilityLabel="查看归档会话"
          accessibilityRole="button"
          onPress={() => {
            setArchiveView('archived');
            setBackendFilter('all');
          }}
          style={({ pressed }) => [styles.archiveChip, archiveView === 'archived' && styles.archiveChipSelected, pressed && styles.cardPressed]}
        >
          <Text style={[styles.archiveChipText, archiveView === 'archived' && styles.archiveChipTextSelected]}>归档</Text>
        </Pressable>
        <Pressable
          accessibilityLabel="打开会话筛选"
          accessibilityRole="button"
          onPress={() => setFilterOpen(true)}
          style={({ pressed }) => [styles.filterButton, activeFilterCount > 0 && styles.filterButtonActive, pressed && styles.cardPressed]}
        >
          <Ionicons color={activeFilterCount > 0 ? colors.onAccent : colors.accent} name="options-outline" size={17} />
          <Text style={[styles.filterButtonText, activeFilterCount > 0 && styles.filterButtonTextActive]}>
            {activeFilterCount > 0 ? `已筛选 ${activeFilterCount} 项` : '筛选'}
          </Text>
        </Pressable>
        {canOperate && !batchSelecting ? (
          <Pressable
            accessibilityLabel="批量选择会话"
            accessibilityRole="button"
            onPress={() => setBatchSelecting(true)}
            style={({ pressed }) => [styles.utilityIconButton, pressed && styles.cardPressed]}
          >
            <Ionicons color={colors.accent} name="checkbox-outline" size={18} />
          </Pressable>
        ) : null}
      </View> : null}
      {viewMode === 'inbox' && canOperate && batchSelecting ? (
        <View style={styles.batchBar}>
          <Text style={styles.batchCount}>已选 {selectedSessionIds.size} 个</Text>
          <Pressable
            accessibilityLabel="取消批量选择"
            accessibilityRole="button"
            disabled={batchBusy}
            onPress={() => {
              setBatchSelecting(false);
              setSelectedSessionIds(new Set());
            }}
            style={({ pressed }) => [styles.batchSecondary, pressed && styles.cardPressed]}
          >
            <Text style={styles.batchSecondaryText}>取消</Text>
          </Pressable>
          <Pressable
            accessibilityLabel={archiveView === 'archived' ? '恢复所选会话' : '归档所选会话'}
            accessibilityRole="button"
            disabled={selectedSessionIds.size === 0 || batchBusy}
            onPress={() => setBatchConfirmOpen(true)}
            style={({ pressed }) => [styles.batchPrimary, (selectedSessionIds.size === 0 || batchBusy) && styles.disabled, pressed && styles.cardPressed]}
          >
            <Text style={styles.batchPrimaryText}>{archiveView === 'archived' ? '恢复' : '归档'}</Text>
          </Pressable>
        </View>
      ) : null}
      {launchNotice ? (
        <View style={styles.noticeBanner}>
          <Ionicons color={colors.success} name="checkmark-circle-outline" size={18} />
          <Text style={styles.noticeText}>{launchNotice}</Text>
          <Pressable
            accessibilityLabel="关闭创建提示"
            accessibilityRole="button"
            onPress={() => setLaunchNotice(null)}
            style={styles.noticeClose}
          >
            <Ionicons color={colors.muted} name="close" size={17} />
          </Pressable>
        </View>
      ) : null}
      {viewMode === 'overview' ? (
        <RuntimeOverview
          error={overviewResource.error}
          loading={resource.loading || overviewResource.loading}
          onOpenSession={(item) => setSelectedSession(item.session)}
          onOpenTask={(taskId) => onOpenTask?.(taskId)}
          onRefresh={() => {
            void resource.reload();
            void overviewResource.reload();
          }}
          projection={overviewProjection}
          refreshing={resource.refreshing || overviewResource.refreshing}
        />
      ) : fullState ? (
        <ResourceState
          empty={sessions.length === 0}
          emptyText={archiveView === 'archived' ? '暂无归档会话' : '暂无会话'}
          error={resource.error}
          failureTitle="会话加载失败"
          loading={resource.loading}
          loadingText="正在加载会话"
          onRetry={resource.reload}
          retryLabel="重试加载会话"
        />
      ) : (
        <FlatList
          contentContainerStyle={styles.list}
          data={filteredSessions}
          initialNumToRender={12}
          keyExtractor={sessionKeyExtractor}
          maxToRenderPerBatch={10}
          removeClippedSubviews={Platform.OS === 'android'}
          windowSize={7}
          ListEmptyComponent={showEmptyMatches ? (
            <View style={styles.emptyMatch}>
              <Ionicons color={colors.muted} name="search-outline" size={22} />
              <Text style={styles.emptyMatchText}>没有匹配的会话</Text>
            </View>
          ) : null}
          ListHeaderComponent={resource.error ? (
            <ResourceErrorBanner
              error={resource.error}
              onRetry={resource.reload}
              retryLabel="重试加载会话"
            />
          ) : null}
          refreshControl={(
            <RefreshControl
              colors={[colors.accent]}
              onRefresh={() => void resource.reload()}
              refreshing={resource.refreshing}
              tintColor={colors.accent}
            />
          )}
          renderItem={renderSession}
        />
      )}
      <Modal animationType="slide" onRequestClose={() => setFilterOpen(false)} transparent visible={filterOpen && viewMode === 'inbox'}>
        <View style={styles.modalBackdrop}>
          <View style={styles.filterSheet}>
            <View style={styles.sheetHeader}>
              <View>
                <Text style={styles.sheetEyebrow}>会话筛选</Text>
                <Text style={styles.sheetTitle}>缩小会话范围</Text>
              </View>
              <Pressable accessibilityLabel="关闭会话筛选" accessibilityRole="button" onPress={() => setFilterOpen(false)} style={styles.sheetClose}>
                <Ionicons color={colors.text} name="close" size={22} />
              </Pressable>
            </View>
            <Text style={styles.filterSectionTitle}>层级</Text>
            <View style={styles.filterChoices}>
              <ChoiceChip
                accessibilityLabel="筛选会话层级 主会话"
                label="主会话"
                onPress={() => setHierarchyFilter('primary')}
                selected={hierarchyFilter === 'primary'}
              />
              <ChoiceChip
                accessibilityLabel="筛选会话层级 含子代理"
                label="含子代理"
                onPress={() => setHierarchyFilter('all')}
                selected={hierarchyFilter === 'all'}
              />
              <ChoiceChip
                accessibilityLabel="筛选会话层级 仅子代理"
                label="仅子代理"
                onPress={() => setHierarchyFilter('subagent')}
                selected={hierarchyFilter === 'subagent'}
              />
            </View>
            <Text style={styles.filterSectionTitle}>后端</Text>
            <View style={styles.filterChoices}>
              {availableBackends.map((backend) => (
                <ChoiceChip
                  accessibilityLabel={backend === 'all' ? '筛选全部后端' : `筛选后端 ${backend}`}
                  key={backend}
                  label={backend === 'all' ? '全部' : backendLabel(backend)}
                  onPress={() => setBackendFilter(backend)}
                  selected={backendFilter === backend}
                />
              ))}
            </View>
            <Text style={styles.filterSectionTitle}>状态</Text>
            <View style={styles.filterChoices}>
              <ChoiceChip accessibilityLabel="筛选全部状态" label="全部" onPress={() => setStatusFilter('all')} selected={statusFilter === 'all'} />
              {availableStatuses.map((status) => (
                <ChoiceChip
                  accessibilityLabel={`筛选状态 ${sessionStatusLabel(status)}`}
                  key={status}
                  label={sessionStatusLabel(status)}
                  onPress={() => setStatusFilter(status)}
                  selected={statusFilter === status}
                />
              ))}
            </View>
            <Text style={styles.filterSectionTitle}>节点</Text>
            <View style={styles.filterChoices}>
              <ChoiceChip accessibilityLabel="筛选全部节点" label="全部" onPress={() => setWorkerFilter('all')} selected={workerFilter === 'all'} />
              {availableWorkers.map((workerId) => (
                <ChoiceChip
                  accessibilityLabel={`筛选节点 ${workerId}`}
                  key={workerId}
                  label={workerId}
                  onPress={() => setWorkerFilter(workerId)}
                  selected={workerFilter === workerId}
                />
              ))}
            </View>
            <View style={styles.filterFooter}>
              <Pressable
                accessibilityLabel="重置会话筛选"
                accessibilityRole="button"
                onPress={() => {
                  setHierarchyFilter('primary');
                  setBackendFilter('all');
                  setStatusFilter('all');
                  setWorkerFilter('all');
                }}
                style={({ pressed }) => [styles.secondaryButton, pressed && styles.cardPressed]}
              >
                <Text style={styles.secondaryButtonText}>重置</Text>
              </Pressable>
              <Pressable accessibilityLabel="完成会话筛选" accessibilityRole="button" onPress={() => setFilterOpen(false)} style={({ pressed }) => [styles.primaryButton, pressed && styles.cardPressed]}>
                <Text style={styles.primaryButtonText}>完成</Text>
              </Pressable>
            </View>
          </View>
        </View>
      </Modal>
      <Modal animationType="fade" onRequestClose={() => !batchBusy && setBatchConfirmOpen(false)} transparent visible={batchConfirmOpen}>
        <View style={styles.modalBackdrop}>
          <View style={styles.confirmCard}>
            <Text style={styles.confirmTitle}>
              {archiveView === 'archived'
                ? `确认恢复 ${selectedSessionIds.size} 个会话`
                : `确认归档 ${selectedSessionIds.size} 个会话`}
            </Text>
            <Text style={styles.confirmDescription}>
              {archiveView === 'archived' ? '这些会话会重新回到收件箱。' : '这些会话会移到归档，之后仍可恢复。'}
            </Text>
            {batchError ? <Text accessibilityRole="alert" style={styles.launchError}>{batchError}</Text> : null}
            <View style={styles.confirmActions}>
              <Pressable accessibilityLabel="取消批量操作" accessibilityRole="button" disabled={batchBusy} onPress={() => setBatchConfirmOpen(false)} style={({ pressed }) => [styles.secondaryButton, pressed && styles.cardPressed]}>
                <Text style={styles.secondaryButtonText}>取消</Text>
              </Pressable>
              <Pressable
                accessibilityLabel={archiveView === 'archived' ? `确认恢复 ${selectedSessionIds.size} 个会话` : `确认归档 ${selectedSessionIds.size} 个会话`}
                accessibilityRole="button"
                disabled={batchBusy}
                onPress={() => void submitBatchArchive()}
                style={({ pressed }) => [styles.primaryButton, batchBusy && styles.disabled, pressed && styles.cardPressed]}
              >
                {batchBusy ? <ActivityIndicator color={colors.onAccent} size="small" /> : null}
                <Text style={styles.primaryButtonText}>{archiveView === 'archived' ? '确认恢复' : '确认归档'}</Text>
              </Pressable>
            </View>
          </View>
        </View>
      </Modal>
      <Modal
        animationType="slide"
        onRequestClose={() => !launchBusy && setLaunchOpen(false)}
        transparent
        visible={launchOpen}
      >
        <View style={styles.modalBackdrop}>
          <SafeAreaView edges={['bottom']} style={styles.launchSheet}>
            <View style={styles.launchHeader}>
              <View style={styles.launchHeaderCopy}>
                <Text style={styles.launchEyebrow}>NEW SESSION</Text>
                <Text style={styles.launchTitle}>新建会话</Text>
                <Text style={styles.launchDescription}>只显示节点实际上报的后端、工作目录和模型。</Text>
              </View>
              <Pressable
                accessibilityLabel="关闭新建会话"
                accessibilityRole="button"
                disabled={launchBusy}
                onPress={() => setLaunchOpen(false)}
                style={({ pressed }) => [styles.closeButton, pressed && styles.cardPressed]}
              >
                <Ionicons color={colors.text} name="close" size={20} />
              </Pressable>
            </View>
            {launchLoading ? (
              <View style={styles.launchLoading}>
                <ActivityIndicator color={colors.accent} />
                <Text style={styles.launchLoadingText}>正在读取节点能力</Text>
              </View>
            ) : (
              <ScrollView contentContainerStyle={styles.launchContent} keyboardShouldPersistTaps="handled">
                {launchError ? <Text accessibilityRole="alert" style={styles.launchError}>{launchError}</Text> : null}
                {availableLaunchWorkers.length === 0 ? (
                  <Text style={styles.launchEmpty}>没有可用节点。请先在“节点”页确认 worker 在线并已发现 agent runtime。</Text>
                ) : (
                  <>
                    <LaunchChoiceSection label="节点">
                      {availableLaunchWorkers.map((worker) => (
                        <ChoiceChip
                          accessibilityLabel={`选择节点 ${worker.machine_name || worker.worker_id}`}
                          key={worker.worker_id}
                          label={worker.machine_name || worker.worker_id}
                          onPress={() => chooseLaunchWorker(worker)}
                          selected={worker.worker_id === launchDraft.workerId}
                        />
                      ))}
                    </LaunchChoiceSection>
                    <LaunchChoiceSection label="后端">
                      {launchBackends.map((backend) => (
                        <ChoiceChip
                          accessibilityLabel={`选择后端 ${backend}`}
                          key={backend}
                          label={backendLabel(backend, launchProviders)}
                          onPress={() => chooseLaunchBackend(backend)}
                          selected={backend === launchDraft.backend}
                        />
                      ))}
                    </LaunchChoiceSection>
                    <LaunchChoiceSection label="工作目录">
                      {(launchWorker?.workspace_roots ?? []).map((workspaceRoot) => (
                        <ChoiceChip
                          accessibilityLabel={`选择工作目录 ${workspaceRoot}`}
                          key={workspaceRoot}
                          label={workspaceRoot}
                          onPress={() => setLaunchDraft((current) => ({ ...current, workspaceRoot }))}
                          selected={workspaceRoot === launchDraft.workspaceRoot}
                        />
                      ))}
                    </LaunchChoiceSection>
                    <LaunchChoiceSection label="模型">
                      <ChoiceChip
                        accessibilityLabel="选择模型 default"
                        label="default"
                        onPress={() => setLaunchDraft((current) => ({ ...current, model: '' }))}
                        selected={!launchDraft.model}
                      />
                      {launchModels.map((model) => (
                        <ChoiceChip
                          accessibilityLabel={`选择模型 ${model.label}`}
                          key={model.id}
                          label={model.label}
                          onPress={() => setLaunchDraft((current) => ({ ...current, model: model.id }))}
                          selected={model.id === launchDraft.model}
                        />
                      ))}
                    </LaunchChoiceSection>
                    {launchSandboxModes.length > 0 ? (
                      <LaunchChoiceSection label="沙箱权限">
                        <ChoiceChip accessibilityLabel="选择沙箱 default" label="default" onPress={() => setLaunchDraft((current) => ({ ...current, sandboxMode: '' }))} selected={!launchDraft.sandboxMode} />
                        {launchSandboxModes.map((mode) => (
                          <ChoiceChip accessibilityLabel={`选择沙箱 ${mode.id}`} key={mode.id} label={mode.label} onPress={() => setLaunchDraft((current) => ({ ...current, sandboxMode: mode.id }))} selected={launchDraft.sandboxMode === mode.id} />
                        ))}
                      </LaunchChoiceSection>
                    ) : null}
                    {launchApprovalModes.length > 0 && launchDraft.backend !== 'claude' ? (
                      <LaunchChoiceSection label="审批策略">
                        <ChoiceChip accessibilityLabel="选择审批 default" label="default" onPress={() => setLaunchDraft((current) => ({ ...current, approvalMode: '' }))} selected={!launchDraft.approvalMode} />
                        {launchApprovalModes.map((mode) => (
                          <ChoiceChip accessibilityLabel={`选择审批 ${mode.id}`} key={mode.id} label={mode.label} onPress={() => setLaunchDraft((current) => ({ ...current, approvalMode: mode.id }))} selected={launchDraft.approvalMode === mode.id} />
                        ))}
                      </LaunchChoiceSection>
                    ) : null}
                    {launchPermissionModes.length > 0 ? (
                      <LaunchChoiceSection label="权限模式">
                        <ChoiceChip accessibilityLabel="选择权限模式 default" label="default" onPress={() => setLaunchDraft((current) => ({ ...current, permissionMode: '' }))} selected={!launchDraft.permissionMode} />
                        {launchPermissionModes.map((mode) => (
                          <ChoiceChip accessibilityLabel={`选择权限模式 ${mode.id}`} key={mode.id} label={mode.label} onPress={() => setLaunchDraft((current) => ({ ...current, permissionMode: mode.id }))} selected={launchDraft.permissionMode === mode.id} />
                        ))}
                      </LaunchChoiceSection>
                    ) : null}
                    {launchInteractionBridges.length > 0 ? (
                      <LaunchChoiceSection label="交互通道">
                        <ChoiceChip accessibilityLabel="选择交互通道 default" label="default" onPress={() => setLaunchDraft((current) => ({ ...current, interactionBridge: '' }))} selected={!launchDraft.interactionBridge} />
                        {launchInteractionBridges.map((mode) => (
                          <ChoiceChip accessibilityLabel={`选择交互通道 ${mode.id}`} key={mode.id} label={mode.label} onPress={() => setLaunchDraft((current) => ({ ...current, interactionBridge: mode.id }))} selected={launchDraft.interactionBridge === mode.id} />
                        ))}
                      </LaunchChoiceSection>
                    ) : null}
                    {supportsLaunchEffort ? (
                      <LaunchChoiceSection label="推理强度">
                        <ChoiceChip accessibilityLabel="选择推理强度 default" label="default" onPress={() => setLaunchDraft((current) => ({ ...current, effort: '' }))} selected={!launchDraft.effort} />
                        {(launchEffortModes.length > 0
                          ? launchEffortModes
                          : [
                              { id: 'low', label: 'low' },
                              { id: 'medium', label: 'medium' },
                              { id: 'high', label: 'high' },
                            ]).map((mode) => (
                          <ChoiceChip accessibilityLabel={`选择推理强度 ${mode.id}`} key={mode.id} label={mode.label} onPress={() => setLaunchDraft((current) => ({ ...current, effort: mode.id }))} selected={launchDraft.effort === mode.id} />
                        ))}
                      </LaunchChoiceSection>
                    ) : null}
                    {launchAgents.length > 0 ? (
                      <LaunchChoiceSection label="Agent">
                        <ChoiceChip accessibilityLabel="选择 Agent default" label="default" onPress={() => setLaunchDraft((current) => ({ ...current, agent: '' }))} selected={!launchDraft.agent} />
                        {launchAgents.map((mode) => (
                          <ChoiceChip accessibilityLabel={`选择 Agent ${mode.id}`} key={mode.id} label={mode.label} onPress={() => setLaunchDraft((current) => ({ ...current, agent: mode.id }))} selected={launchDraft.agent === mode.id} />
                        ))}
                      </LaunchChoiceSection>
                    ) : null}
                    {supportsLaunchThinking ? (
                      <LaunchChoiceSection label="思考模式">
                        <ChoiceChip accessibilityLabel="选择思考模式 default" label="default" onPress={() => setLaunchDraft((current) => ({ ...current, thinking: '' }))} selected={!launchDraft.thinking} />
                        <ChoiceChip accessibilityLabel="开启思考模式" label="开启" onPress={() => setLaunchDraft((current) => ({ ...current, thinking: 'true' }))} selected={launchDraft.thinking === 'true'} />
                        <ChoiceChip accessibilityLabel="关闭思考模式" label="关闭" onPress={() => setLaunchDraft((current) => ({ ...current, thinking: 'false' }))} selected={launchDraft.thinking === 'false'} />
                      </LaunchChoiceSection>
                    ) : null}
                    {supportsLaunchYolo ? (
                      <LaunchChoiceSection label="自动执行">
                        <ChoiceChip accessibilityLabel="启用 YOLO" label="YOLO" onPress={() => setLaunchDraft((current) => ({ ...current, yolo: !current.yolo }))} selected={launchDraft.yolo} />
                      </LaunchChoiceSection>
                    ) : null}
                    <Text style={styles.fieldLabel}>命名空间（可选）</Text>
                    <TextInput
                      accessibilityLabel="会话命名空间"
                      autoCapitalize="none"
                      autoCorrect={false}
                      onChangeText={(namespace) => setLaunchDraft((current) => ({ ...current, namespace }))}
                      placeholder="例如 default 或 release"
                      placeholderTextColor={colors.muted}
                      style={styles.launchInput}
                      value={launchDraft.namespace}
                    />
                    <Text style={styles.fieldLabel}>标题（可选）</Text>
                    <TextInput
                      accessibilityLabel="会话标题"
                      onChangeText={(title) => setLaunchDraft((current) => ({ ...current, title }))}
                      placeholder="让会话列表更容易识别"
                      placeholderTextColor={colors.muted}
                      style={styles.launchInput}
                      value={launchDraft.title}
                    />
                    <Text style={styles.fieldLabel}>初始提示词</Text>
                    <TextInput
                      accessibilityLabel="初始提示词"
                      autoCapitalize="sentences"
                      multiline
                      onChangeText={(prompt) => setLaunchDraft((current) => ({ ...current, prompt }))}
                      placeholder="描述希望这个会话完成的事情"
                      placeholderTextColor={colors.muted}
                      style={[styles.launchInput, styles.launchPrompt]}
                      textAlignVertical="top"
                      value={launchDraft.prompt}
                    />
                    <Pressable
                      accessibilityLabel="创建会话"
                      accessibilityRole="button"
                      disabled={launchBusy}
                      onPress={() => void submitLaunch()}
                      style={({ pressed }) => [styles.submitLaunch, pressed && styles.cardPressed, launchBusy && styles.disabled]}
                    >
                      {launchBusy ? <ActivityIndicator color={colors.onAccent} size="small" /> : <Ionicons color={colors.onAccent} name="play" size={16} />}
                      <Text style={styles.submitLaunchText}>{launchBusy ? '正在提交' : '创建会话'}</Text>
                    </Pressable>
                  </>
                )}
              </ScrollView>
            )}
          </SafeAreaView>
        </View>
      </Modal>
    </SafeAreaView>
    </ProtectedSubtreeBoundary>
  );
}

function LaunchChoiceSection({ label, children }: { label: string; children: ReactNode }) {
  const styles = useStyles();
  return (
    <View style={styles.choiceSection}>
      <Text style={styles.fieldLabel}>{label}</Text>
      <View style={styles.choiceWrap}>{children}</View>
    </View>
  );
}

function ChoiceChip({
  accessibilityLabel,
  label,
  onPress,
  selected,
}: {
  accessibilityLabel: string;
  label: string;
  onPress(): void;
  selected: boolean;
}) {
  const styles = useStyles();
  return (
    <Pressable
      accessibilityLabel={accessibilityLabel}
      accessibilityRole="button"
      onPress={onPress}
      style={({ pressed }) => [styles.choiceChip, selected && styles.choiceChipSelected, pressed && styles.cardPressed]}
    >
      <Text numberOfLines={1} style={[styles.choiceChipText, selected && styles.choiceChipTextSelected]}>{label}</Text>
    </Pressable>
  );
}

function providerModels(provider: NativeProviderSnapshot | undefined): Array<{ id: string; label: string }> {
  const known = new Set<string>();
  const models: Array<{ id: string; label: string }> = [];
  for (const candidate of provider?.models ?? []) {
    const id = typeof candidate.id === 'string' ? candidate.id.trim() : '';
    if (!id || known.has(id)) continue;
    known.add(id);
    const rawLabel = candidate.label;
    models.push({ id, label: typeof rawLabel === 'string' && rawLabel.trim() ? rawLabel : id });
  }
  return models;
}

function providerModes(provider: NativeProviderSnapshot | undefined, kind: string): Array<{ id: string; label: string }> {
  const known = new Set<string>();
  const modes: Array<{ id: string; label: string }> = [];
  for (const candidate of provider?.modes ?? []) {
    if (candidate.kind !== kind) continue;
    const id = typeof candidate.id === 'string' ? candidate.id.trim() : '';
    if (!id || known.has(id)) continue;
    known.add(id);
    const rawLabel = candidate.label;
    modes.push({ id, label: typeof rawLabel === 'string' && rawLabel.trim() ? rawLabel : id });
  }
  return modes;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : '请求失败，请重试';
}

const useStyles = createThemedStyles((colors) => StyleSheet.create({
  screen: { backgroundColor: colors.canvas, flex: 1 },
  headerIconAction: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    height: 40,
    justifyContent: 'center',
    width: 40,
  },
  headerIconActionSelected: { backgroundColor: colors.accent, borderColor: colors.accent },
  headerPrimaryAction: { backgroundColor: colors.accent, borderColor: colors.accent },
  utilityIconButton: {
    alignItems: 'center',
    borderColor: colors.border,
    borderRadius: 999,
    borderWidth: 1,
    height: 34,
    justifyContent: 'center',
    marginLeft: 'auto',
    width: 38,
  },
  batchBar: { alignItems: 'center', flexDirection: 'row', gap: 8, justifyContent: 'flex-end', paddingBottom: 7, paddingHorizontal: 16 },
  batchCount: { color: colors.muted, flex: 1, fontSize: 13, fontWeight: '700' },
  batchPrimary: { alignItems: 'center', backgroundColor: colors.accent, borderRadius: 10, minHeight: 36, justifyContent: 'center', paddingHorizontal: 16 },
  batchPrimaryText: { color: colors.onAccent, fontSize: 14, fontWeight: '600' },
  batchSecondary: { alignItems: 'center', borderColor: colors.border, borderRadius: 10, borderWidth: 1, flexDirection: 'row', gap: 6, justifyContent: 'center', minHeight: 36, paddingHorizontal: 12 },
  batchSecondaryText: { color: colors.accent, fontSize: 14, fontWeight: '600' },
  cardSelected: { borderColor: colors.accent, borderWidth: 2 },
  confirmActions: { flexDirection: 'row', gap: 10, justifyContent: 'flex-end', marginTop: 18 },
  confirmCard: { alignSelf: 'center', backgroundColor: colors.surface, borderColor: colors.border, borderRadius: 14, borderWidth: 1, maxWidth: 420, padding: 20, width: '88%' },
  confirmDescription: { color: colors.muted, fontSize: 14, lineHeight: 21, marginTop: 8 },
  confirmTitle: { color: colors.text, fontSize: 19, fontWeight: '600' },
  viewModeSwitch: {
    alignSelf: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 8,
    borderWidth: 1,
    flexDirection: 'row',
    marginBottom: 8,
    padding: 3,
  },
  viewModeButton: {
    alignItems: 'center',
    borderRadius: 6,
    flexDirection: 'row',
    gap: 6,
    justifyContent: 'center',
    minHeight: 34,
    minWidth: 98,
    paddingHorizontal: 12,
  },
  viewModeButtonSelected: { backgroundColor: colors.accent },
  viewModeText: { color: colors.muted, fontSize: 14, fontWeight: '600' },
  viewModeTextSelected: { color: colors.onAccent },
  list: { gap: 8, paddingBottom: 24, paddingHorizontal: 16 },
  archiveSwitch: { alignItems: 'center', flexDirection: 'row', gap: 6, marginBottom: 8, paddingHorizontal: 16 },
  archiveChip: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 999,
    borderWidth: 1,
    justifyContent: 'center',
    minHeight: 34,
    minWidth: 72,
    paddingHorizontal: 13,
  },
  archiveChipSelected: { backgroundColor: colors.accent, borderColor: colors.accent },
  archiveChipText: { color: colors.text, fontSize: 13, fontWeight: '600' },
  archiveChipTextSelected: { color: colors.onAccent },
  filterButton: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.borderSoft,
    borderRadius: 999,
    borderWidth: 1,
    flexDirection: 'row',
    gap: 6,
    justifyContent: 'center',
    minHeight: 34,
    paddingHorizontal: 11,
  },
  filterButtonActive: { backgroundColor: colors.accent, borderColor: colors.accent },
  filterButtonText: { color: colors.accent, fontSize: 13, fontWeight: '600' },
  filterButtonTextActive: { color: colors.onAccent },
  searchWrap: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.borderSoft,
    borderRadius: 12,
    borderWidth: 1,
    flexDirection: 'row',
    gap: 8,
    marginBottom: 8,
    marginHorizontal: 16,
    paddingHorizontal: 12,
  },
  searchInput: {
    color: colors.text,
    flex: 1,
    fontSize: 14,
    minHeight: 42,
  },
  clearButton: {
    alignItems: 'center',
    height: 32,
    justifyContent: 'center',
    width: 32,
  },
  card: {
    backgroundColor: colors.surface,
    borderColor: colors.borderSoft,
    borderRadius: 14,
    borderWidth: 1,
    gap: 8,
    padding: 14,
  },
  cardPressed: { backgroundColor: colors.surfaceMuted },
  cardTitleRow: { alignItems: 'flex-start', flexDirection: 'row', gap: 10 },
  cardTitle: { color: colors.text, flex: 1, fontSize: 15, fontWeight: '600', lineHeight: 22 },
  metadataRow: { alignItems: 'center', flexDirection: 'row', flexWrap: 'wrap', gap: 7 },
  summaryText: { color: colors.muted, fontSize: 13, lineHeight: 20 },
  badge: { backgroundColor: colors.surfaceMuted, borderRadius: 6, paddingHorizontal: 7, paddingVertical: 3 },
  badgeText: { color: colors.text, fontSize: 11.5, fontWeight: '500' },
  subagentPill: { backgroundColor: colors.accentSoft, borderRadius: 999, paddingHorizontal: 8, paddingVertical: 3 },
  subagentPillText: { color: colors.accent, fontSize: 11, fontWeight: '600' },
  subagentTag: { backgroundColor: colors.surfaceMuted, borderRadius: 999, paddingHorizontal: 8, paddingVertical: 3 },
  subagentTagText: { color: colors.muted, fontSize: 11, fontWeight: '600' },
  workerText: { color: colors.muted, flex: 1, fontSize: 12 },
  footerRow: { alignItems: 'center', flexDirection: 'row', justifyContent: 'space-between', marginTop: 2 },
  statusPill: { alignItems: 'center', borderRadius: 999, flexDirection: 'row', gap: 6, paddingHorizontal: 8, paddingVertical: 3 },
  statusDot: { borderRadius: 4, height: 7, width: 7 },
  statusText: { color: colors.accent, fontSize: 12, fontWeight: '500' },
  activityText: { color: colors.muted, fontSize: 12 },
  emptyMatch: { alignItems: 'center', gap: 8, paddingTop: 36 },
  emptyMatchText: { color: colors.muted, fontSize: 13 },
  noticeBanner: {
    alignItems: 'center',
    backgroundColor: colors.successSoft,
    borderColor: colors.successSoft,
    borderRadius: 10,
    borderWidth: 1,
    flexDirection: 'row',
    gap: 8,
    marginBottom: 10,
    marginHorizontal: 16,
    padding: 10,
  },
  noticeText: { color: colors.success, flex: 1, fontSize: 13, lineHeight: 18 },
  noticeClose: { alignItems: 'center', height: 28, justifyContent: 'center', width: 28 },
  modalBackdrop: { backgroundColor: 'rgba(15, 23, 42, 0.48)', flex: 1, justifyContent: 'flex-end' },
  filterSheet: {
    backgroundColor: colors.canvas,
    borderTopLeftRadius: 22,
    borderTopRightRadius: 22,
    gap: 13,
    maxHeight: '78%',
    padding: 18,
  },
  sheetHeader: { alignItems: 'flex-start', flexDirection: 'row', gap: 12 },
  sheetEyebrow: { color: colors.accent, fontSize: 11, fontWeight: '600' },
  sheetTitle: { color: colors.text, fontSize: 21, fontWeight: '600', marginTop: 3 },
  sheetClose: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    height: 40,
    justifyContent: 'center',
    marginLeft: 'auto',
    width: 40,
  },
  filterSectionTitle: { color: colors.text, fontSize: 13, fontWeight: '600', marginTop: 2 },
  filterChoices: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  filterFooter: { flexDirection: 'row', gap: 10, marginTop: 8 },
  secondaryButton: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    flex: 1,
    justifyContent: 'center',
    minHeight: 46,
  },
  secondaryButtonText: { color: colors.text, fontSize: 14, fontWeight: '600' },
  primaryButton: {
    alignItems: 'center',
    backgroundColor: colors.accent,
    borderRadius: 10,
    flex: 2,
    justifyContent: 'center',
    minHeight: 46,
  },
  primaryButtonText: { color: colors.onAccent, fontSize: 14, fontWeight: '600' },
  launchSheet: {
    backgroundColor: colors.canvas,
    borderTopLeftRadius: 22,
    borderTopRightRadius: 22,
    maxHeight: '92%',
    minHeight: '56%',
  },
  launchHeader: {
    alignItems: 'flex-start',
    borderBottomColor: colors.border,
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 12,
    padding: 18,
  },
  launchHeaderCopy: { flex: 1, gap: 4 },
  launchEyebrow: { color: colors.accent, fontSize: 11, fontWeight: '600' },
  launchTitle: { color: colors.text, fontSize: 22, fontWeight: '600' },
  launchDescription: { color: colors.muted, fontSize: 13, lineHeight: 19 },
  closeButton: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    height: 40,
    justifyContent: 'center',
    width: 40,
  },
  launchLoading: { alignItems: 'center', flex: 1, gap: 10, justifyContent: 'center', padding: 32 },
  launchLoadingText: { color: colors.muted, fontSize: 14 },
  launchContent: { gap: 14, padding: 18, paddingBottom: 32 },
  launchError: { backgroundColor: colors.dangerSoft, color: colors.danger, fontSize: 13, lineHeight: 19, padding: 10 },
  launchEmpty: { color: colors.muted, fontSize: 14, lineHeight: 21, paddingVertical: 18, textAlign: 'center' },
  choiceSection: { gap: 8 },
  fieldLabel: { color: colors.text, fontSize: 13, fontWeight: '600' },
  choiceWrap: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  choiceChip: {
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    maxWidth: '100%',
    minHeight: 38,
    justifyContent: 'center',
    paddingHorizontal: 11,
  },
  choiceChipSelected: { backgroundColor: colors.surfaceMuted, borderColor: colors.accent },
  choiceChipText: { color: colors.muted, fontSize: 13, fontWeight: '700', maxWidth: 280 },
  choiceChipTextSelected: { color: colors.accent },
  launchInput: {
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    color: colors.text,
    fontSize: 15,
    minHeight: 44,
    paddingHorizontal: 12,
  },
  launchPrompt: { minHeight: 112, paddingTop: 12 },
  submitLaunch: {
    alignItems: 'center',
    backgroundColor: colors.accent,
    borderRadius: 10,
    flexDirection: 'row',
    gap: 8,
    justifyContent: 'center',
    marginTop: 4,
    minHeight: 48,
  },
  submitLaunchText: { color: colors.onAccent, fontSize: 15, fontWeight: '600' },
  disabled: { opacity: 0.52 },
}));
