import {
  Activity,
  Archive,
  ArrowDown,
  ArrowLeft,
  Bell,
  Bot,
  CalendarClock,
  Check,
  ChevronDown,
  Copy,
  Cpu,
  Download,
  FileText,
  Folder,
  Image as ImageIcon,
  GitFork,
  Lock,
  LogIn,
  LogOut,
  Menu,
  MessageCircle,
  Mic,
  Maximize2,
  Minimize2,
  Monitor,
  MonitorUp,
  MoreHorizontal,
  Moon,
  Play,
  Plug,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  Send,
  Shield,
  SlidersHorizontal,
  Smartphone,
  Square,
  Sun,
  TerminalSquare,
  X,
  UserCircle,
  Users,
  UsersRound,
} from 'lucide-react';
import { ChangeEvent, FormEvent, KeyboardEvent as ReactKeyboardEvent, lazy, memo, MouseEvent as ReactMouseEvent, PointerEvent, startTransition, Suspense, UIEvent as ReactUIEvent, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { Dispatch, SetStateAction } from 'react';
import { createPortal } from 'react-dom';
import { App as CapacitorApp } from '@capacitor/app';
import type {
  AgentArtifact,
  AgentPermission,
  AgentSession,
  AgentTask,
  AgentTaskExecution,
  AgentTimelineItem,
  ConnectionMode,
  Event,
  Job,
  NotificationRecord,
  ProviderSnapshot,
  Role,
  Schedule,
  User,
  Worker,
} from '@agenthub/protocol';
import { AgentHubApiError } from '@agenthub/client-core';
import {
  apiGet,
  apiPatch,
  apiPost,
  apiPutRaw,
  buildInboxSyncUrl,
  clearActiveSpace,
  clearLocalSignOut,
  getApiResponseProvenance,
  getStoredSpaceId,
  hasExplicitApiResponseProvenance,
  localSignOutReason,
  rememberLocalSignOut,
  selectSpaceAndReload,
  setAuthenticatedSpace,
  setAuthenticatedUser,
  spaceResourceUrl,
  subscribeApiResponseProvenance,
} from './api';
import {
  clearAgentHubSessionStorage,
  fenceRevokedAccessContext,
  invalidateAccessContext,
  subscribeAccessLoss,
  subscribeCookieErrorRecovery,
} from './accessRecovery';
export { clearAgentHubSessionStorage } from './accessRecovery';
import {
  BC_CTRL_CHANNEL,
  CacheReaderRegistrationHandle,
  LS_EVICT_OP_PREFIX,
  LS_LOCAL_SIGN_OUT_V2,
  LS_RETIRE_OP_PREFIX,
  LS_SCOPE_EVICT_WAIT_PREFIX,
  POLICY_TIMEOUT_MS,
  PolicyAttemptLatch,
  buildCanonicalScope,
  bumpCacheMetric,
  captureSourceOwner,
  captureWebPolicyBinding,
  checkWarmCheckpointPrerequisites,
  compareCacheInboxCursors,
  deleteSingleTimelineFromScopeTx,
  deriveScopeHash,
  evaluateOnlineSessionDeltaAgainstSealedCache,
  evaluateQuarantineSurvivorValidation,
  extractContinuityTokenFromSettings,
  extractExplicitNextAfterCursor,
  getLazySessionIdsLookup,
  getPrecomputedSessionIdsSet,
  getSharedSignedOutSettlement,
  globalProtectedCacheStore,
  hasPendingLocalRetireKeys,
  hasValidExpandedAuthSet,
  hasWebLocksSupport,
  healMirrorsAndCaptureDispatch,
  hydrateCandidateSnapshotFromScope,
  installPreparedKeyringTx,
  isAclTokenString,
  isHex64String,
  isKnownPrimaryOnlyCanonicalDesc,
  isLocalAdminCacheDisabled,
  isTd2DigestString,
  isTerminalOmittedAuthSet,
  isValidParsedInboxCursor,
  normalizeOriginString,
  parseAuthProvenanceHeaders,
  peekCurrentSignedOutSettlementId,
  peekWarmSpaceHintForEarlySettings,
  persistInboxCheckpointInScope,
  persistTimelineInScope,
  promoteValidatedQuarantineSurvivorsTx,
  purgeScopeCheckpointsAndTimelinesTx,
  readAnySurvivingSignOutWitness,
  reconcileCrossDocumentSignedOutObservation,
  registerActivePrivacyDeletionHandler,
  retireSingleScopeOnAccessLossTx,
  runAcyclicRetireRecovery,
  runCompensatingSignOutSettlement,
  runCooperativeAuthTransport,
  runFiveStepRetireWriter,
  runLocklessAuthenticatedClaimFlow,
  runReservedTwoLegProbe,
  runScopedSessionEvictionWriter,
  runTIssueTx,
  runTMeReconcileTx,
  runV0ToV2CandidateReveal,
  selectDeterministicSessionId,
  sortSessionsCanonicalDesc,
  switchActiveSpaceTx,
  transitionScopeToBranchBQuarantineTx,
  type AuthProvenanceEcho,
  type CacheMetaV2,
  type CachedInboxCheckpointV2,
  type CandidateSnapshotV2,
  type PolicyDecisionKind,
  type PrecomputedWarmScopeIdsV2,
  type ScopeManifestV2,
  type SourceOwnerV2,
} from './features/cache/readonlyLocalCache';
import { useSpaceEventStream } from './features/sync/useSpaceEventStream';
import { SpaceSwitcher, type SpaceSummary } from './SpaceSwitcher';
import { useVoiceActions, VoiceActionPreviewDialog } from './VoiceActionPreview';
import { clearPrivacyRecoveryForUser } from './privacyRecovery';
import { clearAssistantRecovery, type ReadingContext, type AssistantWorkScope } from './features/assistant/assistantTypes';
import { isInferenceOnlyWorker } from './features/remote-assist/remoteAssistApi';
import { JobProgress } from './features/assistant/JobProgress';
import { oauthAuthorizationResume } from './externalOAuth';
import { MutationRecoveryNotice, useMutationRecovery } from './features/work-os/MutationRecoveryNotice';
import {
  listenForNativeNotificationActions,
  notifyNativePendingPermission,
  notifyNativeStatus,
  requestNativeNotificationPermission,
} from './nativeNotifications';
import {
  IslandReplyComposer,
  ReplyComposer,
  inferReplyAttachmentContentType,
  type FastModeState,
  type ReplyAttachment,
  type ReplyComposerHandle,
  type ReplyComposerSubmitControls,
  type ReplyComposerSubmitInput,
  type ReplyMode,
  type VoiceInputMode,
  type VoiceInteractionMode,
} from './components/ReplyComposer';
import { RuntimeCockpit } from './RuntimeCockpitView';
import { WorkspaceNavigation } from './WorkspaceNavigation';
import { useAppearance, type ThemePreference, type ResolvedTheme } from './appearance';
import { useDialogFocus } from './useDialogFocus';
import { projectRuntimeCockpit } from './runtimeCockpit';
import {
  formatRelativeTime,
  isLocaleCode,
  localeLabel,
  pickLocale,
  statusText,
  t,
  themeModeLabel,
  voiceLanguageLabel,
  voiceModeLabel,
  type LocaleCode,
} from './i18n';
import {
  buildSandboxedSrcDoc,
  detectMessageRenderKind,
  renderMarkdownPreview,
  renderInlineMarkdown,
  sanitizeHtmlPreview,
  sanitizeRunnableHtml,
  type MessageRenderKind,
} from './messageRenderPreview';
import {
  backendLabel,
  CLASSIC_DEFAULT_BACKENDS,
  filterBackendKeys,
  NON_BACKEND_CAPABILITY_KEYS,
  normalizeBackendId,
  sortBackendIds,
} from './backends';
export { backendLabel, NON_BACKEND_CAPABILITY_KEYS } from './backends';

const WorkOsShell = lazy(() => import('./features/work-os/WorkOsShell').then((module) => ({ default: module.WorkOsShell })));
const OrganizationPanel = lazy(() => import('./features/organization/OrganizationPanel').then((module) => ({ default: module.OrganizationPanel })));
const AssistantPanel = lazy(() => import('./features/assistant/AssistantPanel').then((module) => ({ default: module.AssistantPanel })));
const SessionHandoff = lazy(() => import('./features/assistant/SessionHandoff').then((module) => ({ default: module.SessionHandoff })));
const ExternalConnectionsPanel = lazy(() => import('./ExternalConnectionsPanel').then((module) => ({ default: module.ExternalConnectionsPanel })));
const PrivacySettingsPanel = lazy(() => import('./PrivacySettingsPanel').then((module) => ({ default: module.PrivacySettingsPanel })));
const RemoteAssistModal = lazy(() => import('./features/remote-assist/RemoteAssistModal').then((module) => ({ default: module.RemoteAssistModal })));
const OpenAgentModal = lazy(() => import('./features/open-agents/OpenAgentModal').then((module) => ({ default: module.OpenAgentModal })));

type LoadState = 'loading' | 'ready' | 'login' | 'spaces' | 'error';
type MobilePane = 'sessions' | 'thread' | 'controls' | 'files' | 'workers' | 'me';
type WorkspaceView = 'explorer' | 'preview';
type ProviderFilter = string;
type SessionHierarchyFilter = 'primary' | 'all' | 'subagent';
type InspectorMode = 'overview' | 'controls';
type SessionArchiveView = 'active' | 'archived';
type TimelineFilter = 'focus' | 'all' | 'messages' | 'tools' | 'events';
type PermissionAction = 'allow' | 'deny' | 'answer';
type NotificationState = NotificationPermission | 'unsupported';
type LaunchMode = 'none' | 'start' | 'fork';
type AppMode = 'cockpit' | 'session' | 'workbench';
type ApkUpdateStatus = 'idle' | 'checking' | 'ready' | 'failed';
type ThemeMode = ThemePreference;
type VoiceMode = 'streaming' | 'standard';
type InviteRole = Extract<Role, 'admin' | 'operator' | 'viewer'>;
type CapacitorBackButtonEvent = { canGoBack?: boolean };
type TaskReviewAction = 'accept' | 'reject' | 'archive' | 'restore' | 'request_changes';
type TaskTemplateKey = 'fix_bug' | 'implement_feature' | 'code_review' | 'release_assistant';
type TaskAuthorityPreset = 'read_only' | 'code_fix' | 'feature' | 'review_only';
type TaskInboxFilter = 'all' | 'ready' | 'working' | 'blocked';
type TaskDetail = {
  task: AgentTask;
  artifacts: AgentArtifact[];
  executions: AgentTaskExecution[];
};

const mobilePanes = ['sessions', 'thread', 'controls', 'files', 'workers', 'me'] as const;
const MAX_VOICE_AUDIO_BYTES = 12 * 1024 * 1024;
const SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT = 76;
const SESSION_VIRTUAL_MIN_ROW_HEIGHT = 32;
const SESSION_VIRTUAL_OVERSCAN = 10;
const SESSION_PRE_MEASURE_CAP = 50;
const EMPTY_SESSIONS_LIST: AgentSession[] = [];
const EMPTY_SUBAGENT_MAP = new Map<string, AgentSession[]>();

function detectIsRealBrowserViewport(): boolean {
  return typeof document !== 'undefined' && (document.documentElement?.clientHeight ?? 0) > 0;
}

function shouldVirtualizeSessionList(viewportHeight: number, itemCount: number): boolean {
  if (viewportHeight <= 0 || itemCount <= 0) return false;
  const viewportCapacity = Math.ceil(viewportHeight / SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT) + SESSION_VIRTUAL_OVERSCAN * 2;
  return itemCount > viewportCapacity;
}

const ISO_INSTANT_CURSOR_RE = /^\d{4}/;
const MIN_PY_CURSOR_UTC_MICROS = -62_135_596_800_000_000n;
const MAX_PY_CURSOR_UTC_MICROS = 253_402_300_799_999_999n;
const MAX_PY_CURSOR_TZ_MICROS = 86_400_000_000n;
const PY_CURSOR_US_CORRECTION = [100_000, 10_000, 1_000, 100, 10] as const;

function compareCursorCodepoints(left: string, right: string): number {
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

function sanitizeAndEncodeIsoCursorUtf8(raw: string): { buf: Uint8Array; len: number } | null {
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

function isIsoCursorAsciiDigitByte(b: number): boolean {
  return b >= 48 && b <= 57;
}

function parseIsoCursorDigitsBytes(buf: Uint8Array, p: number, count: number): number | null {
  let val = 0;
  for (let i = 0; i < count; i += 1) {
    const tmp = buf[p + i]! - 48;
    if (tmp < 0 || tmp > 9) return null;
    val = val * 10 + tmp;
  }
  return val;
}

function findIsoCursorSeparatorBytes(buf: Uint8Array, len: number): number {
  if (len === 7) return 7;
  if (len < 7) return -1;
  if (buf[4] === 45) {
    if (buf[5] === 87) {
      if (len < 8) return -1;
      if (len > 8 && buf[8] === 45) {
        if (len === 9) return -1;
        if (len > 10 && isIsoCursorAsciiDigitByte(buf[10]!)) {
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
    while (idx < len && isIsoCursorAsciiDigitByte(buf[idx]!)) {
      idx += 1;
    }
    if (idx < 9) return idx;
    return idx % 2 === 0 ? 7 : 8;
  }
  return 8;
}

function isIsoCursorLeapYear(year: number): boolean {
  return (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0;
}

function parseIsoCursorDateBytes(buf: Uint8Array, len: number): number | null {
  if (len < 7) return null;
  let p = 0;
  const year = parseIsoCursorDigitsBytes(buf, p, 4);
  if (year === null) return null;
  p += 4;
  const usesSeparator = buf[p] === 45;
  if (usesSeparator) p += 1;

  if (buf[p] === 87) {
    p += 1;
    const isoWeek = parseIsoCursorDigitsBytes(buf, p, 2);
    if (isoWeek === null) return null;
    p += 2;
    let isoDay = 1;
    if (p < len) {
      if (usesSeparator) {
        if (buf[p] !== 45) return null;
        p += 1;
      }
      const parsedDay = parseIsoCursorDigitsBytes(buf, p, 1);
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
        if (jan1Weekday === 3 || (jan1Weekday === 2 && isIsoCursorLeapYear(year))) {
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

  const month = parseIsoCursorDigitsBytes(buf, p, 2);
  if (month === null) return null;
  p += 2;
  if (usesSeparator) {
    if (buf[p] !== 45) return null;
    p += 1;
  }
  const day = parseIsoCursorDigitsBytes(buf, p, 2);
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

function parseIsoCursorHhMmSsFfBytes(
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
    const parsed = parseIsoCursorDigitsBytes(buf, p, 2);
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
  const parsedUs = parseIsoCursorDigitsBytes(buf, p, toParse);
  if (parsedUs === null) return { rv: -3, hh: 0, mm: 0, ss: 0, us: 0 };
  microsecond = toParse < 6 ? parsedUs * PY_CURSOR_US_CORRECTION[toParse - 1]! : parsedUs;
  p += toParse;
  while (isIsoCursorAsciiDigitByte(buf[p]!)) {
    p += 1;
  }
  return { rv: buf[p] !== 0 ? 1 : 0, hh: vals[0], mm: vals[1], ss: vals[2], us: microsecond };
}

function parseIsoCursorTimeBytes(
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

  const mainTime = parseIsoCursorHhMmSsFfBytes(buf, pStart, tzinfoPos);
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
  const tzTime = parseIsoCursorHhMmSsFfBytes(buf, tzinfoPos, pEnd);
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

function parseCanonicalCursorInstant(value: string): { secMs: number; frac: string } | null {
  if (!value) return null;
  const cleanStr = value.includes('Z') ? value.replace(/Z/g, '+00:00') : value;
  const encoded = sanitizeAndEncodeIsoCursorUtf8(cleanStr);
  if (encoded !== null && encoded.len >= 7) {
    const { buf, len } = encoded;
    const sepLoc = findIsoCursorSeparatorBytes(buf, len);
    if (sepLoc >= 7 && sepLoc <= len) {
      const dayUtcMs = parseIsoCursorDateBytes(buf, sepLoc);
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
            const parsedTime = parseIsoCursorTimeBytes(buf, p, len - p);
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
              if (totalTzMicros <= -MAX_PY_CURSOR_TZ_MICROS || totalTzMicros >= MAX_PY_CURSOR_TZ_MICROS) {
                tzValid = false;
              }
            }
          }
          if (tzValid) {
            const baseUtcMicros =
              BigInt(dayUtcMs) * 1000n +
              BigInt((hour * 3600 + minute * 60 + second) * 1_000_000 + microsecond);
            const utcMicros = baseUtcMicros - totalTzMicros;
            if (utcMicros >= MIN_PY_CURSOR_UTC_MICROS && utcMicros <= MAX_PY_CURSOR_UTC_MICROS) {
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
  if (!trimmed || ISO_INSTANT_CURSOR_RE.test(trimmed)) return null;
  const fallbackMs = Date.parse(trimmed);
  if (!Number.isFinite(fallbackMs)) return null;
  const wholeSecMs = Math.floor(fallbackMs / 1000) * 1000;
  const remMs = ((fallbackMs % 1000) + 1000) % 1000;
  const frac = remMs === 0 ? '' : String(remMs).padStart(3, '0').replace(/0+$/, '');
  return { secMs: wholeSecMs, frac };
}

function compareCursorTimestamps(left: string, right: string): number {
  if (left === right) return 0;
  const leftInst = parseCanonicalCursorInstant(left);
  const rightInst = parseCanonicalCursorInstant(right);
  if (leftInst !== null && rightInst !== null) {
    if (leftInst.secMs !== rightInst.secMs) {
      return leftInst.secMs > rightInst.secMs ? 1 : -1;
    }
    if (leftInst.frac !== rightInst.frac) {
      return leftInst.frac > rightInst.frac ? 1 : -1;
    }
    return 0;
  }
  return compareCursorCodepoints(left, right);
}

function compareInboxCursors(left: string, right: string): number {
  if (left === right) return 0;
  if (!left) return -1;
  if (!right) return 1;
  const leftSep = left.indexOf('|');
  const rightSep = right.indexOf('|');
  const leftTs = leftSep >= 0 ? left.slice(0, leftSep) : left;
  const leftId = leftSep >= 0 ? left.slice(leftSep + 1) : '';
  const rightTs = rightSep >= 0 ? right.slice(0, rightSep) : right;
  const rightId = rightSep >= 0 ? right.slice(rightSep + 1) : '';
  const tsOrder = compareCursorTimestamps(leftTs, rightTs);
  if (tsOrder !== 0) return tsOrder;
  return compareCursorCodepoints(leftId, rightId);
}
const FRESH_SESSION_DELTA_WINDOW_MS = 20_000;
const AGENTHUB_TRUNCATION_MARKER = '[AgentHub truncated this item]';
const ANDROID_DOWNLOAD_CHANNELS = {
  webview: {
    path: '/downloads/agenthub-android-release.apk',
    filename: 'agenthub-android-release.apk',
    installMode: 'update',
  },
  native: {
    path: '/downloads/agenthub-native-android-release.apk',
    filename: 'agenthub-native-android-release.apk',
    installMode: 'side-by-side',
  },
} as const;
type AndroidDownloadChannelKey = keyof typeof ANDROID_DOWNLOAD_CHANNELS;
const APP_MODE_STORAGE_KEY = 'agenthub.appMode';
const LOCALE_STORAGE_KEY = 'agenthub.locale';
const VOICE_INPUT_MODE_STORAGE_KEY = 'agenthub.voiceInputMode';
const VOICE_INTERACTION_MODE_STORAGE_KEY = 'agenthub.voiceInteractionMode';
const NOTIFICATION_READ_STORAGE_KEY = 'agenthub.notifications.read';
const NOTIFICATION_DELIVERED_STORAGE_KEY = 'agenthub.notifications.delivered';
const MOBILE_HISTORY_STATE = 'agenthub-mobile';
const MAX_FILE_EDITOR_CHARS = 1_000_000;
const MAX_REMEMBERED_NOTIFICATION_IDS = 500;
const TASK_TEMPLATES: Array<{
  key: TaskTemplateKey;
  labelZh: string;
  labelEn: string;
  authority: TaskAuthorityPreset;
  criteriaZh: string;
  criteriaEn: string;
}> = [
  {
    key: 'fix_bug',
    labelZh: '修复缺陷',
    labelEn: 'Fix Bug',
    authority: 'code_fix',
    criteriaZh: '- 复现问题并定位根因\n- 添加回归测试\n- 相关测试全部通过',
    criteriaEn: '- Reproduce and identify the root cause\n- Add a regression test\n- Pass relevant tests',
  },
  {
    key: 'implement_feature',
    labelZh: '实现功能',
    labelEn: 'Implement Feature',
    authority: 'feature',
    criteriaZh: '- 功能按说明完成\n- 覆盖关键边界\n- 构建与测试通过',
    criteriaEn: '- Complete the described behavior\n- Cover key edge cases\n- Pass build and tests',
  },
  {
    key: 'code_review',
    labelZh: '代码审查',
    labelEn: 'Code Review',
    authority: 'review_only',
    criteriaZh: '- 按严重程度列出问题\n- 提供文件与行号\n- 不修改产品代码',
    criteriaEn: '- List findings by severity\n- Cite files and lines\n- Do not modify product code',
  },
  {
    key: 'release_assistant',
    labelZh: '发布助手',
    labelEn: 'Release Assistant',
    authority: 'feature',
    criteriaZh: '- 完成发布前验证\n- 生成版本与发布说明\n- 输出可回滚方案',
    criteriaEn: '- Complete release checks\n- Prepare version and notes\n- Provide rollback steps',
  },
];

declare global {
  interface Window {
    AgentHubAndroid?: {
      microphonePermissionState?: () => string;
      requestMicrophonePermission?: () => boolean;
      startNotificationService?: () => boolean;
      stopNotificationService?: () => boolean;
      flushCookies?: () => boolean;
      appVersionName?: () => string;
      appVersionCode?: () => number;
      downloadLatestApk?: (url: string, filename: string) => string;
      copyText?: (text: string) => boolean;
    };
    AgentHubHandleAndroidBack?: () => boolean;
  }
}

interface AuthPayload {
  user: User;
  csrf_token: string;
  space?: SpaceSummary | null;
  spaces?: SpaceSummary[];
  issued_session_tag?: string | null;
  session_tag?: string | null;
}

function userForSpace(payload: AuthPayload): User {
  if (!payload.space) return payload.user;
  const role = payload.space.role;
  return { ...payload.user, role: role === 'owner' || role === 'admin' || role === 'operator' || role === 'viewer' ? role : 'viewer' };
}

interface UserPreferences {
  locale: LocaleCode;
  theme_mode: ResolvedTheme;
  voice_mode: VoiceMode;
  voice_language: string;
  quick_replies: string[];
}

interface WorkerRuntimeDefaults {
  max_concurrent_jobs: number;
  job_poll_interval_seconds: number;
  heartbeat_interval_seconds: number;
}

type WorkerWithRuntimeSettings = Worker & {
  runtime_settings?: Partial<WorkerRuntimeDefaults>;
};

interface AgentHubSettings {
  preferences: UserPreferences;
  worker_runtime_defaults: WorkerRuntimeDefaults;
  features?: {
    organization_enabled?: boolean;
    work_graph_v2_api_enabled?: boolean;
    work_graph_v2_canonical_writes_enabled?: boolean;
    orchestration_v1_api_enabled?: boolean;
    orchestration_v1_writes_enabled?: boolean;
    readonly_local_cache_disabled?: boolean;
    require_web_locks_for_cookie?: boolean;
  };
  options: {
    cache_continuity_token?: string;
    locales: Array<{ value: LocaleCode; label: string }>;
    theme_modes: Array<{ value: ThemeMode; label: string }>;
    voice_modes: Array<{ value: VoiceMode; label: string }>;
    voice_languages: Array<{ value: string; label: string }>;
  };
  limits: {
    max_session_attachments: number;
    max_session_attachment_bytes: number;
    max_voice_audio_bytes: number;
  };
}

interface ControlsDraft {
  model: string;
  sandbox_mode: string;
  approval_mode: string;
  permission_mode: string;
  interaction_bridge: string;
  effort: string;
  agent: string;
  yolo: boolean;
  thinking: string;
  secret_refs: string;
  secret_environment: string;
  secret_namespace: string;
}

interface SessionFastModeSnapshot {
  state: FastModeState;
  service_tier?: string | null;
  reasoning_effort?: string | null;
  supported: boolean;
  observed_at?: string | null;
  error_code?: string | null;
  error_text?: string | null;
}

interface PermissionChoice {
  id: string;
  label: string;
  description?: string;
  questionId?: string;
  value?: unknown;
  freeform?: boolean;
}

interface NativeAppVersion {
  name: string;
  code: number | null;
}

interface ApkUpdateState {
  status: ApkUpdateStatus;
  sizeBytes?: number;
  lastModified?: string;
  error?: string;
}

type ApkUpdateStates = Record<AndroidDownloadChannelKey, ApkUpdateState>;

function AgentHubBrandMark({ size = 22, className = '' }: { size?: number; className?: string }) {
  const gradientId = `agenthub-brand-mark-${useId().replace(/:/g, '')}`;

  return (
    <svg
      aria-hidden="true"
      className={className}
      viewBox="0 0 24 24"
      width={size}
      height={size}
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
    >
      <defs>
        <linearGradient
          id={gradientId}
          gradientUnits="userSpaceOnUse"
          x1="2.93"
          y1="12"
          x2="21.07"
          y2="12"
        >
          <stop offset="0" stopColor="#79D1FF" />
          <stop offset="1" stopColor="#3EA5FF" />
        </linearGradient>
      </defs>
      <g transform="rotate(-45 12 12)" fill={`url(#${gradientId})`}>
        <path d="M8.16 5.48h2.63v13.03H8.16z" />
        <path d="M2.93 10.69h7.85v2.63H2.93z" />
        <path d="M13.22 5.48h2.63v13.03h-2.63z" />
        <path d="M13.22 10.69h7.85v2.63h-7.85z" />
      </g>
    </svg>
  );
}

interface NotificationInboxItem {
  id: string;
  title: string;
  body: string;
  createdAt?: string | null;
  sessionId?: string | null;
  permissionId?: string | null;
  sourceType?: string | null;
  sourceId?: string | null;
  serverStatus?: NotificationRecord['status'];
}

interface MobileHistoryState {
  agenthub: typeof MOBILE_HISTORY_STATE;
  mobilePane: MobilePane;
  selectedId: string | null;
  notificationInboxOpen: boolean;
  launchMode: LaunchMode;
  workerInstallOpen: boolean;
  fileWorkspaceView: WorkspaceView;
  depth: number;
}

interface PermissionQuestion {
  id: string;
  header: string;
  question: string;
  options: PermissionChoice[];
}

interface TimelinePayload {
  items: AgentTimelineItem[];
  has_more?: boolean;
  next_after_seq?: number;
  next_after_cursor?: string;
}

interface InboxSyncPayload {
  archived: boolean;
  cursor: string;
  has_more?: boolean;
  items: AgentSession[];
  sessions?: AgentSession[];
  removed_session_ids: string[];
  authorized_session_ids?: string[] | null;
  authorized_session_ids_omitted?: boolean;
  acl_token?: string;
  stream_cursor?: string;
  next_updated_after?: string | null;
  next_session_after?: string | null;
  server_time?: string | null;
}

interface LoadInboxDeltaOptions {
  forceFullAclSync?: boolean;
  fullScan?: boolean;
  inPlaceReconcile?: boolean;
  deferStreamCursorPromotion?: boolean;
}

interface SessionSyncPayload {
  session: AgentSession;
  items: AgentTimelineItem[];
  jobs: Job[];
  next_after_seq: number;
  next_after_cursor?: string;
  has_more: boolean;
  timeline_digest?: string;
}

interface PermissionSyncPayload {
  cursor: string;
  items: AgentPermission[];
}

interface SyncStatusPayload {
  selected_session_id?: string | null;
  selected_timeline_digest: string;
}



interface WorkspaceFileEntry {
  name: string;
  path: string;
  kind: 'directory' | 'file';
  content_type?: string | null;
  extension?: string | null;
  preview_capability?: 'directory' | 'text' | 'markdown' | 'image' | 'audio' | 'video' | 'download';
  is_editable?: boolean;
  size_bytes?: number | null;
  modified_at?: string | null;
}

interface WorkspaceFileListResult {
  path: string;
  workspace_root?: string;
  entries: WorkspaceFileEntry[];
  truncated?: boolean;
}

interface WorkspaceFileReadResult {
  path: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  truncated: boolean;
  modified_at?: string | null;
  preview_kind?: 'text' | 'image' | 'audio' | 'video' | 'download';
  downloadable?: boolean;
  data_base64?: string;
  text?: string;
  transfer_id?: string;
  content_url?: string;
}

interface FileEditorState {
  path: string;
  filename: string;
  text: string;
  expectedModifiedAt?: string | null;
  target: WorkspaceFileTarget;
}

interface WorkspaceFileTarget {
  workerId: string;
  workspaceRoot: string;
  sessionId?: string | null;
  direct: boolean;
}

interface WorkspaceFileMutationResult {
  path: string;
  parent_path?: string;
  previous_path?: string;
  filename?: string;
  content_type?: string | null;
  size_bytes?: number;
  modified_at?: string | null;
  preview_capability?: 'directory' | 'text' | 'markdown' | 'image' | 'audio' | 'video' | 'download';
  is_editable?: boolean;
  kind?: 'directory' | 'file';
  preview_kind?: 'text' | 'image' | 'audio' | 'video' | 'download';
  downloadable?: boolean;
  truncated?: boolean;
  data_base64?: string;
  text?: string;
}

interface WorkspaceDetailsTarget {
  path: string;
  name: string;
  kind: 'directory' | 'file';
  contentType?: string | null;
  sizeBytes?: number | null;
  modifiedAt?: string | null;
  previewCapability?: 'directory' | 'text' | 'markdown' | 'image' | 'audio' | 'video' | 'download';
  isEditable?: boolean;
  expectedModifiedAt?: string | null;
}

interface SessionLaunchDraft {
  worker_id: string;
  backend: string;
  workspace_root: string;
  namespace: string;
  prompt: string;
  title: string;
  model: string;
  sandbox_mode: string;
  approval_mode: string;
  permission_mode: string;
  interaction_bridge: string;
  effort: string;
  yolo: boolean;
  thinking: string;
  agent: string;
}

interface WorkerEnrollmentCreated {
  enrollment_id: string;
  space_id: string;
  label: string;
  created_at: string;
  expires_at: string;
  enrollment_token: string;
}

interface AgentSecret {
  secret_id: string;
  namespace: string;
  environment: string;
  name: string;
  description: string;
  has_value: boolean;
  created_at: string;
  updated_at: string;
  revoked_at: string | null;
}

interface SecretDraft {
  name: string;
  value: string;
  namespace: string;
  environment: string;
  description: string;
}

interface WorkerInstallDraft {
  worker_id: string;
  label: string;
  os: 'windows' | 'linux' | 'macos';
  connection_mode: ConnectionMode;
  workspace_roots: string;
  session_roots: string;
  reachable_backends: {
    codex: boolean;
    claude: boolean;
    kimi: boolean;
    opencode: boolean;
  };
  expires_in_hours: number;
  api_url: string;
  max_concurrent_jobs: number;
  job_poll_interval_seconds: number;
  heartbeat_interval_seconds: number;
}

interface WorkerRuntimeSettingsDraft {
  max_concurrent_jobs: string;
  job_poll_interval_seconds: string;
  heartbeat_interval_seconds: string;
}

interface InviteDraft {
  email: string;
  role: InviteRole;
  expires_in_hours: string;
}

interface InviteCreated {
  invite_id: string;
  invite_token: string;
  email: string;
  role: Role;
  expires_at: string;
}

interface AgentHubDesktopApi {
  showMain?: () => Promise<void>;
  openExternalConsole?: () => Promise<void>;
}

declare global {
  interface Window {
    agentHubDesktop?: AgentHubDesktopApi;
  }

  var agentHubDesktop: AgentHubDesktopApi | undefined;
}

const roleRank: Record<Role, number> = {
  viewer: 10,
  operator: 20,
  admin: 30,
  owner: 40,
};

const emptyControls: ControlsDraft = {
  model: '',
  sandbox_mode: '',
  approval_mode: '',
  permission_mode: '',
  interaction_bridge: '',
  effort: '',
  agent: '',
  yolo: false,
  thinking: '',
  secret_refs: '',
  secret_environment: '',
  secret_namespace: '',
};

const defaultWorkerRuntimeSettings = {
  max_concurrent_jobs: 2,
  job_poll_interval_seconds: 5,
  heartbeat_interval_seconds: 30,
};

const emptyWorkerRuntimeDraft: WorkerRuntimeSettingsDraft = {
  max_concurrent_jobs: '2',
  job_poll_interval_seconds: '5',
  heartbeat_interval_seconds: '30',
};

const emptyInviteDraft: InviteDraft = {
  email: '',
  role: 'operator',
  expires_in_hours: '168',
};

const defaultSecretDraft: SecretDraft = {
  name: '',
  value: '',
  namespace: 'default',
  environment: 'default',
  description: '',
};

function providerFilters(
  locale: LocaleCode,
  sessions: AgentSession[] = [],
  providers: ProviderSnapshot[] = [],
  workers: Worker[] = [],
): { id: ProviderFilter; label: string }[] {
  const discovered = new Set<string>();
  for (const session of sessions) {
    const normalized = normalizeBackendId(session.backend);
    if (normalized && !NON_BACKEND_CAPABILITY_KEYS.has(normalized)) discovered.add(normalized);
  }
  for (const provider of providers) {
    const normalized = normalizeBackendId(provider.backend);
    if (normalized && !NON_BACKEND_CAPABILITY_KEYS.has(normalized)) discovered.add(normalized);
  }
  for (const worker of workers) {
    for (const backend of filterBackendKeys(worker.reachable_backends)) {
      discovered.add(backend);
    }
  }
  const orderedIds =
    discovered.size > 0
      ? sortBackendIds(discovered)
      : [...CLASSIC_DEFAULT_BACKENDS];
  return [
    { id: 'all', label: t(locale, 'allProviders') },
    ...orderedIds.map((id) => ({ id, label: backendLabel(id, providers) })),
  ];
}

function timelineFilterLabel(locale: LocaleCode, filter: TimelineFilter) {
  const labels: Record<TimelineFilter, string> = {
    focus: t(locale, 'focus'),
    all: t(locale, 'all'),
    messages: t(locale, 'messages'),
    tools: t(locale, 'tools'),
    events: t(locale, 'events'),
  };
  return labels[filter];
}

const OPTIMISTIC_TIMELINE_SEQ_BASE = 1_000_000_000;
const TIMELINE_PROMPT_MATCH_WINDOW_MS = 10 * 60 * 1000;
const TIMELINE_DISPLAY_DUPLICATE_WINDOW_MS = 2_000;

function replyModeLabel(locale: LocaleCode, mode: ReplyMode) {
  return mode === 'plan' ? t(locale, 'plan') : t(locale, 'direct');
}

function sessionFastMode(session?: AgentSession | null): SessionFastModeSnapshot {
  if (!session || session.backend.toLowerCase() !== 'codex') {
    return { state: 'unavailable', supported: false };
  }
  const raw = session.runtime_metadata?.fast_mode;
  if (!raw || typeof raw !== 'object') {
    return { state: 'unknown', supported: true };
  }
  const data = raw as Record<string, unknown>;
  const state = String(data.state ?? 'unknown').toLowerCase();
  const supported = data.supported !== false;
  const errorCode = typeof data.error_code === 'string' ? String(data.error_code) : null;
  const errorText = typeof data.error_text === 'string' ? String(data.error_text) : null;
  return {
    state: state === 'enabled' || state === 'disabled' ? state : state === 'unavailable' || !supported ? 'unavailable' : 'unknown',
    service_tier: typeof data.service_tier === 'string' ? String(data.service_tier) : null,
    reasoning_effort:
      typeof data.reasoning_effort === 'string'
        ? String(data.reasoning_effort)
        : null,
    supported,
    observed_at: typeof data.observed_at === 'string' ? String(data.observed_at) : null,
    error_code: errorCode,
    error_text: errorText,
  };
}

function fastModeLabel(locale: LocaleCode, snapshot: SessionFastModeSnapshot) {
  if (snapshot.state === 'enabled') return pickLocale(locale, '快速已开', 'Fast on');
  if (snapshot.state === 'disabled') return pickLocale(locale, '快速已关', 'Fast off');
  if (snapshot.state === 'unavailable') return pickLocale(locale, '快速不可用', 'Fast unavailable');
  return pickLocale(locale, '快速未知', 'Fast unknown');
}

function fastModeHint(locale: LocaleCode, snapshot: SessionFastModeSnapshot) {
  if (snapshot.state === 'enabled') {
    return pickLocale(
      locale,
      `原生 /fast 已开启${snapshot.reasoning_effort ? ` · ${snapshot.reasoning_effort}` : ''}`,
      `Native /fast is enabled${snapshot.reasoning_effort ? ` · ${snapshot.reasoning_effort}` : ''}`,
    );
  }
  if (snapshot.state === 'unavailable') {
    if (snapshot.error_code === 'thread_not_found') {
      return pickLocale(locale, '这个会话没有绑定可恢复的原生 Codex 线程，不能直接读取或切换 /fast', 'This session is not bound to a resumable native Codex thread, so /fast cannot be read or toggled directly');
    }
    return pickLocale(locale, '这个会话当前不能直接读取或切换原生 /fast', 'This session cannot read or toggle native /fast right now');
  }
  return null;
}

function fastModeFailureMetadata(errorText: string | null | undefined) {
  const detail = String(errorText || '').trim();
  const lowered = detail.toLowerCase();
  if (lowered.includes('thread not found')) {
    return {
      state: 'unavailable',
      supported: false,
      error_code: 'thread_not_found',
      error_text: detail,
    } as const;
  }
  return {
    state: 'unknown',
    supported: true,
    error_code: 'read_failed',
    error_text: detail || null,
  } as const;
}

const fullAccessControls = {
  sandbox_mode: 'danger-full-access',
  approval_mode: 'never',
  permission_mode: 'bypassPermissions',
  yolo: true,
};

function isClaudeBackendName(value: string | null | undefined) {
  const normalized = normalizeBackendId(value);
  return normalized === 'claude' || normalized.startsWith('claude:');
}

const maxReplyAttachments = 5;
const maxReplyAttachmentBytes = 8 * 1024 * 1024;

const defaultWorkerInstallDraft: WorkerInstallDraft = {
  worker_id: '',
  label: '',
  os: 'windows',
  connection_mode: 'private',
  workspace_roots: 'C:/Work',
  session_roots: '',
  reachable_backends: {
    codex: true,
    claude: true,
    kimi: true,
    opencode: true,
  },
  expires_in_hours: 24,
  api_url: '',
  max_concurrent_jobs: 2,
  job_poll_interval_seconds: 5,
  heartbeat_interval_seconds: 30,
};

function emptyLaunchDraft(worker?: Worker, session?: AgentSession): SessionLaunchDraft {
  const controls = session ? controlsFromSession(session) : emptyControls;
  const backend = session?.backend ?? workerBackendOptions(worker)[0] ?? 'codex';
  const workspace = session?.workspace_root ?? worker?.workspace_roots[0] ?? '';
  return {
    worker_id: session?.worker_id ?? worker?.worker_id ?? '',
    backend: backend.toLowerCase(),
    workspace_root: workspace,
    namespace: session?.namespace ?? 'default',
    prompt: '',
    title: '',
    model: controls.model,
    sandbox_mode: controls.sandbox_mode,
    approval_mode: isClaudeBackendName(backend) ? '' : controls.approval_mode,
    permission_mode: controls.permission_mode,
    interaction_bridge: controls.interaction_bridge,
    effort: controls.effort,
    yolo: controls.yolo,
    thinking: controls.thinking,
    agent: controls.agent,
  };
}

function splitMultiPathInput(value: string) {
  return value
    .split(/\r?\n|;/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function workerInstallBackends(draft: WorkerInstallDraft) {
  return (Object.entries(draft.reachable_backends) as Array<[keyof WorkerInstallDraft['reachable_backends'], boolean]>)
    .filter(([, enabled]) => enabled)
    .map(([backend]) => backend);
}

function normalizeWorkerInstallDraft(baseUrl: string, workers: Worker[]): WorkerInstallDraft {
  const suggestedId = workers.length === 0 ? 'worker-01' : `worker-${String(workers.length + 1).padStart(2, '0')}`;
  return {
    ...defaultWorkerInstallDraft,
    worker_id: suggestedId,
    label: suggestedId,
    api_url: baseUrl,
  };
}

function quoteSinglePowerShell(value: string) {
  return `'${value.replace(/'/g, "''")}'`;
}

function quoteSingleShell(value: string) {
  return `'${value.replace(/'/g, "'\\''")}'`;
}

function trimTrailingSlash(value: string) {
  return value.replace(/\/+$/, '');
}

function workerBundleUrl(apiUrl: string, os: WorkerInstallDraft['os']) {
  const archive = {
    windows: 'agenthub-worker-windows.zip',
    linux: 'agenthub-worker-linux.tar.gz',
    macos: 'agenthub-worker-macos.tar.gz',
  }[os];
  return `${trimTrailingSlash(apiUrl.trim())}/downloads/workers/${archive}`;
}

function workerInstallCommands(draft: WorkerInstallDraft, enrollment: WorkerEnrollmentCreated) {
  const workspaceRoots = splitMultiPathInput(draft.workspace_roots);
  const sessionRoots = splitMultiPathInput(draft.session_roots);
  if (draft.os === 'windows') {
    const workspaceArg = workspaceRoots.map((item) => `-WorkspaceRoot ${quoteSinglePowerShell(item)}`).join(' ');
    const sessionArg = sessionRoots.map((item) => `-SessionRoot ${quoteSinglePowerShell(item)}`).join(' ');
    const modeArg = `-ConnectionMode ${draft.connection_mode}`;
    const startArg = '-StartAtBoot';
    const installRoot = `C:\\ProgramData\\AgentHub\\workers\\${draft.worker_id.trim()}`;
    const bundleUrl = `${workerBundleUrl(draft.api_url, 'windows')}?v=${encodeURIComponent(enrollment.enrollment_id)}`;
    return [
      `$workerRoot = ${quoteSinglePowerShell(installRoot)}`,
      `$bundleUrl = ${quoteSinglePowerShell(bundleUrl)}`,
      `$bundleZip = Join-Path $env:TEMP ${quoteSinglePowerShell(`agenthub-worker-${draft.worker_id.trim()}.zip`)}`,
      `$bundleDir = Join-Path $env:TEMP ${quoteSinglePowerShell(`agenthub-worker-${draft.worker_id.trim()}`)}`,
      `Remove-Item -LiteralPath $bundleDir -Recurse -Force -ErrorAction SilentlyContinue`,
      `Invoke-WebRequest -Uri $bundleUrl -OutFile $bundleZip`,
      `Expand-Archive -LiteralPath $bundleZip -DestinationPath $bundleDir -Force`,
      `powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $bundleDir 'agenthub-worker\\scripts\\install-windows-worker.ps1') -ApiUrl ${quoteSinglePowerShell(
        draft.api_url.trim(),
      )} -EnrollmentToken ${quoteSinglePowerShell(enrollment.enrollment_token)} -WorkerId ${quoteSinglePowerShell(
        draft.worker_id.trim(),
      )} ${modeArg} -InstallRoot $workerRoot -MaxConcurrentJobs ${Math.max(1, Number(draft.max_concurrent_jobs) || 1)} -JobPollSeconds ${Math.max(
        1,
        Number(draft.job_poll_interval_seconds) || 1,
      )} -HeartbeatSeconds ${Math.max(1, Number(draft.heartbeat_interval_seconds) || 1)} ${workspaceArg}${sessionArg ? ` ${sessionArg}` : ''} ${startArg}`,
      `Remove-Item -LiteralPath $bundleDir -Recurse -Force -ErrorAction SilentlyContinue`,
      `Remove-Item -LiteralPath $bundleZip -Force -ErrorAction SilentlyContinue`,
    ].join('\n');
  }
  if (draft.os === 'macos') {
    const safeWorkerId = draft.worker_id.trim().replace(/[^A-Za-z0-9._-]/g, '_') || 'worker';
    const bundleUrl = `${workerBundleUrl(draft.api_url, 'macos')}?v=${encodeURIComponent(enrollment.enrollment_id)}`;
    const workspaceArgs = workspaceRoots.map((item) => `--workspace-root ${quoteSingleShell(item)}`).join(' ');
    const sessionArgs = sessionRoots.map((item) => `--session-root ${quoteSingleShell(item)}`).join(' ');
    return [
      `worker_root="$HOME/Library/Application Support/AgentHub/workers/${safeWorkerId}"`,
      `bundle_url=${quoteSingleShell(bundleUrl)}`,
      `bundle_tar="${'${TMPDIR:-/tmp}'}/agenthub-worker-${safeWorkerId}.tar.gz"`,
      `bundle_dir="$(mktemp -d "${'${TMPDIR:-/tmp}'}/agenthub-worker.XXXXXX")"`,
      `curl -fsSL "$bundle_url" -o "$bundle_tar"`,
      `tar -xzf "$bundle_tar" -C "$bundle_dir"`,
      `bash "$bundle_dir/agenthub-worker/scripts/install-macos-worker.sh" --api-url ${quoteSingleShell(draft.api_url.trim())} --enrollment-token ${quoteSingleShell(enrollment.enrollment_token)} --worker-id ${quoteSingleShell(draft.worker_id.trim())} --connection-mode ${draft.connection_mode} --install-root "$worker_root" --max-concurrent-jobs ${Math.max(1, Number(draft.max_concurrent_jobs) || 1)} --job-poll-seconds ${Math.max(1, Number(draft.job_poll_interval_seconds) || 1)} --heartbeat-seconds ${Math.max(1, Number(draft.heartbeat_interval_seconds) || 1)}${workspaceArgs ? ` ${workspaceArgs}` : ''}${sessionArgs ? ` ${sessionArgs}` : ''}`,
      `rm -rf "$bundle_dir" "$bundle_tar"`,
    ].join('\n');
  }
  const bundleUrl = `${workerBundleUrl(draft.api_url, 'linux')}?v=${encodeURIComponent(enrollment.enrollment_id)}`;
  const serviceName = `agenthub-linux-worker-${draft.worker_id.trim()}.service`;
  const workspaceArgs = workspaceRoots.map((item) => `--workspace-root ${quoteSingleShell(item)}`).join(' ');
  const sessionArgs = sessionRoots.map((item) => `--session-root ${quoteSingleShell(item)}`).join(' ');
  return [
    `worker_root=${quoteSingleShell(`/opt/agenthub-worker/${draft.worker_id.trim()}`)}`,
    `bundle_url=${quoteSingleShell(bundleUrl)}`,
    `bundle_tar=${quoteSingleShell(`/tmp/agenthub-worker-${draft.worker_id.trim()}.tar.gz`)}`,
    `bundle_dir="$(mktemp -d /tmp/agenthub-worker-XXXXXX)"`,
    `curl -fsSL "$bundle_url" -o "$bundle_tar"`,
    `tar -xzf "$bundle_tar" -C "$bundle_dir"`,
    `sudo bash "$bundle_dir/agenthub-worker/scripts/install-linux-worker.sh" --api-url ${quoteSingleShell(draft.api_url.trim())} --enrollment-token ${quoteSingleShell(enrollment.enrollment_token)} --worker-id ${quoteSingleShell(draft.worker_id.trim())} --connection-mode ${draft.connection_mode} --install-root "$worker_root" --service-name ${quoteSingleShell(serviceName)} --max-concurrent-jobs ${Math.max(1, Number(draft.max_concurrent_jobs) || 1)} --job-poll-seconds ${Math.max(1, Number(draft.job_poll_interval_seconds) || 1)} --heartbeat-seconds ${Math.max(1, Number(draft.heartbeat_interval_seconds) || 1)}${workspaceArgs ? ` ${workspaceArgs}` : ''}${sessionArgs ? ` ${sessionArgs}` : ''}`,
    `rm -rf "$bundle_dir" "$bundle_tar"`,
  ].join('\n');
}

function workerInstallSummary(draft: WorkerInstallDraft) {
  const backends = workerInstallBackends(draft);
  return `${draft.os} · ${draft.connection_mode === 'public_relay' ? '公网 relay' : '私网'} · ${backends.length > 0 ? backends.join(', ') : '未选 backend'}`;
}

function controlsFromLaunchDraft(draft: SessionLaunchDraft) {
  const controls: Record<string, string | boolean> = {};
  const isClaude = isClaudeBackendName(draft.backend);
  if (draft.model.trim()) controls.model = draft.model.trim();
  if (draft.sandbox_mode) controls.sandbox_mode = draft.sandbox_mode;
  if (!isClaude && draft.approval_mode) controls.approval_mode = draft.approval_mode;
  if (draft.permission_mode) controls.permission_mode = draft.permission_mode;
  if (draft.interaction_bridge) controls.interaction_bridge = draft.interaction_bridge;
  if (draft.effort) controls.effort = draft.effort;
  if (draft.agent.trim()) controls.agent = draft.agent.trim();
  if (draft.yolo) controls.yolo = true;
  if (draft.thinking) controls.thinking = draft.thinking === 'true';
  return controls;
}

function splitSecretRefs(value: string) {
  return value
    .split(/\r?\n|,|;/)
    .map((item) => item.trim().toUpperCase())
    .filter(Boolean);
}

function workerBackendOptions(worker: Worker | undefined, providers?: ProviderSnapshot[]) {
  const openConnectors = providers
    ? filterBackendKeys(
        providers
          .filter((item) => Boolean(item.features?.open_connector))
          .map((item) => item.backend),
      )
    : [];
  if (!worker) return sortBackendIds([...CLASSIC_DEFAULT_BACKENDS, ...openConnectors]);
  const fromWorker = filterBackendKeys(worker.reachable_backends);
  const fromProviders = providers
    ? filterBackendKeys(
        providers
          .filter((item) => item.worker_id === worker.worker_id || Boolean(item.features?.open_connector))
          .map((item) => item.backend),
      )
    : [];
  const merged = sortBackendIds([...fromWorker, ...fromProviders]);
  return merged.length > 0 ? merged : [...CLASSIC_DEFAULT_BACKENDS];
}

function arrayBufferToBase64(buffer: ArrayBuffer) {
  const bytes = new Uint8Array(buffer);
  const chunkSize = 0x8000;
  let binary = '';
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return btoa(binary);
}

function replyAttachmentPayload(attachment: ReplyAttachment) {
  return {
    filename: attachment.filename,
    content_type: attachment.content_type,
    data_base64: attachment.data_base64,
  };
}

function statusClass(status: string) {
  if (['needs_reply', 'needs_approval', 'ready_to_review'].includes(status)) return 'status-approval';
  if (['running', 'queued', 'working'].includes(status)) return 'status-running';
  if (['degraded', 'blocked'].includes(status)) return 'status-warning';
  if (['online', 'succeeded', 'accepted'].includes(status)) return 'status-success';
  if (['ready', 'draft', 'terminated', 'archived', 'cancelled'].includes(status)) return 'status-idle';
  if (['offline', 'failed', 'rejected'].includes(status)) return 'status-failed';
  return 'status-idle';
}

function canAdmin(user: User | null) {
  return user ? roleRank[user.role] >= roleRank.admin : false;
}

function canOperate(user: User | null) {
  return user ? roleRank[user.role] >= roleRank.operator : false;
}

function cancellableSessionInputJob(jobs: Job[]) {
  return (
    jobs.find((job) => job.kind === 'session_input' && job.status === 'running') ??
    jobs.find((job) => job.kind === 'session_input' && job.status === 'queued') ??
    null
  );
}

function workerSupportsBackend(worker: Worker | undefined, session: AgentSession | null) {
  if (!worker || !session) return true;
  const sessionBackend = normalizeBackendId(session.backend);
  if (sessionBackend.startsWith('open:')) return true;
  return filterBackendKeys(worker.reachable_backends).some((backend) => backend === sessionBackend);
}

export function stripPlainTitleMarkdown(value: string) {
  return value
    .replace(/\*\*(?!\s)([^*\n]+?)(?<!\s)\*\*/g, '$1')
    .replace(/\*\*(?!\s)([^*\n]+?(?:\.{3}|…))$/g, '$1')
    .replace(/`([^`\n]+)`/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .trim();
}

function sessionTitle(session: AgentSession) {
  if (session.custom_title) return session.custom_title;
  const raw = session.display_title || session.llm_title || session.heuristic_title || session.title || '未命名会话';
  return stripPlainTitleMarkdown(raw) || raw;
}

function valueFromControls(controls: Record<string, unknown>, key: string) {
  const value = controls[key];
  return typeof value === 'string' ? value : '';
}

function controlsFromSession(session?: AgentSession): ControlsDraft {
  if (!session) return emptyControls;
  const controls = session.controls ?? {};
  const thinking = controls.thinking;
  const secretRefs = Array.isArray(controls.secret_refs)
    ? controls.secret_refs.map((item) => String(item)).filter(Boolean).join('\n')
    : '';
  const isClaude = isClaudeBackendName(session.backend);
  const approval = valueFromControls(controls, 'approval_mode');
  const permission = valueFromControls(controls, 'permission_mode') || (isClaude && approval === 'never' ? 'bypassPermissions' : '');
  return {
    model: valueFromControls(controls, 'model'),
    sandbox_mode: valueFromControls(controls, 'sandbox_mode'),
    approval_mode: isClaude ? '' : approval,
    permission_mode: permission,
    interaction_bridge: valueFromControls(controls, 'interaction_bridge'),
    effort: valueFromControls(controls, 'effort'),
    agent: valueFromControls(controls, 'agent'),
    yolo: controls.yolo === true,
    thinking: typeof thinking === 'boolean' ? String(thinking) : '',
    secret_refs: secretRefs,
    secret_environment: valueFromControls(controls, 'secret_environment'),
    secret_namespace: valueFromControls(controls, 'secret_namespace'),
  };
}

function sameControlsDraft(left: ControlsDraft, right: ControlsDraft) {
  return JSON.stringify(left) === JSON.stringify(right);
}

function workerRuntimeSettingsFromWorker(worker?: WorkerWithRuntimeSettings | null) {
  return {
    max_concurrent_jobs: Number(worker?.runtime_settings?.max_concurrent_jobs ?? defaultWorkerRuntimeSettings.max_concurrent_jobs),
    job_poll_interval_seconds: Number(
      worker?.runtime_settings?.job_poll_interval_seconds ?? defaultWorkerRuntimeSettings.job_poll_interval_seconds,
    ),
    heartbeat_interval_seconds: Number(
      worker?.runtime_settings?.heartbeat_interval_seconds ?? defaultWorkerRuntimeSettings.heartbeat_interval_seconds,
    ),
  };
}

function workerRuntimeDraftFromWorker(worker?: Worker | null): WorkerRuntimeSettingsDraft {
  const settings = workerRuntimeSettingsFromWorker(worker);
  return {
    max_concurrent_jobs: String(settings.max_concurrent_jobs),
    job_poll_interval_seconds: String(settings.job_poll_interval_seconds),
    heartbeat_interval_seconds: String(settings.heartbeat_interval_seconds),
  };
}

function sameWorkerRuntimeDraft(left: WorkerRuntimeSettingsDraft, right: WorkerRuntimeSettingsDraft) {
  return JSON.stringify(left) === JSON.stringify(right);
}

function latestMessages(session: AgentSession) {
  const messages = session.runtime_metadata?.messages;
  return Array.isArray(messages) ? messages.slice(-8) : [];
}

function timelineFallback(session: AgentSession): AgentTimelineItem[] {
  const messages = latestMessages(session);
  const fallbackMessages = messages.length > 0
    ? messages
    : session.last_message
      ? [
          {
            session_id: session.session_id,
            seq: 1,
            role: session.last_role ?? 'assistant',
            kind: session.last_role === 'user' ? 'user_message' : 'assistant_message',
            text: session.last_message,
            created_at: session.last_activity_at ?? '',
          },
        ]
      : [];
  return fallbackMessages.map((message, index) => ({
    session_id: session.session_id,
    seq: index + 1,
    item_type: String(message.kind ?? 'assistant_message') as AgentTimelineItem['item_type'],
    role: String(message.role ?? 'assistant') as AgentTimelineItem['role'],
    text: String(message.text ?? ''),
    tool_call_id: null,
    tool_name: null,
    status: null,
    payload: {},
    created_at: String(message.created_at ?? session.last_activity_at ?? ''),
  }));
}

function sessionTimeline(session: AgentSession, loadedTimeline: AgentTimelineItem[] | undefined) {
  const metadataMessages = latestMessages(session);
  const fallback = timelineFallback(session);
  if (!loadedTimeline || usefulTimelineItems(loadedTimeline).length === 0) {
    return fallback.length > 0 ? fallback : loadedTimeline ?? [];
  }
  if (
    timelineReflectsSessionLastMessage(session, loadedTimeline) ||
    (metadataMessages.length === 0 && !sessionSummaryOutrunsTimeline(session, loadedTimeline)) ||
    fallback.length === 0
  ) {
    return loadedTimeline;
  }
  const existingTexts = new Set(
    loadedTimeline.map((item) => normalizedTimelineSearchText(item.text)).filter(Boolean),
  );
  const maxSeq = Math.max(0, ...loadedTimeline.map((item) => timelineSeq(item)).filter(Number.isFinite));
  const missingFallback = fallback
    .filter((item) => {
      const text = normalizedTimelineSearchText(item.text);
      return Boolean(text) && !existingTexts.has(text);
    })
    .map((item, index) => ({
      ...item,
      seq: maxSeq + index + 1,
    }));
  return missingFallback.length > 0 ? sortTimelineItemsByCreatedAt([...loadedTimeline, ...missingFallback]) : loadedTimeline;
}

function modeOptions(provider: ProviderSnapshot | undefined, kind: string, fallback: string[]) {
  const fromProvider = (provider?.modes ?? [])
    .filter((mode) => mode.kind === kind)
    .map((mode) => String(mode.id));
  return fromProvider.length > 0 ? fromProvider : fallback;
}

function providerHasModeKind(provider: ProviderSnapshot | undefined, kind: string) {
  return Boolean((provider?.modes ?? []).some((mode) => mode.kind === kind));
}

function providerSupportsEffort(provider: ProviderSnapshot | undefined) {
  return providerHasModeKind(provider, 'effort') || provider?.features?.effort === true;
}

function providerControlCapabilities(backend: string | null | undefined, provider: ProviderSnapshot | undefined) {
  const normalized = normalizeBackendId(backend);
  const isLegacy = !provider || normalized === 'codex' || isClaudeBackendName(normalized);
  if (isLegacy) {
    return {
      model: true,
      sandbox_mode: true,
      approval_mode: !isClaudeBackendName(normalized),
      permission_mode: true,
      interaction_bridge: true,
      effort: providerSupportsEffort(provider),
      agent: true,
      thinking: true,
      yolo: true,
    };
  }
  return {
    model: (provider.models?.length ?? 0) > 0 || provider.features?.model !== false,
    sandbox_mode: providerHasModeKind(provider, 'sandbox_mode') || provider.features?.sandbox_mode === true,
    approval_mode:
      !isClaudeBackendName(normalized) &&
      (providerHasModeKind(provider, 'approval_mode') || provider.features?.approval_mode === true),
    permission_mode: providerHasModeKind(provider, 'permission_mode') || provider.features?.permission_mode === true,
    interaction_bridge:
      providerHasModeKind(provider, 'interaction_bridge') ||
      provider.features?.interaction_bridge_selectable === true,
    effort: providerSupportsEffort(provider),
    agent: providerHasModeKind(provider, 'agent') || provider.features?.agent === true,
    thinking: providerHasModeKind(provider, 'thinking') || provider.features?.thinking === true,
    yolo: providerHasModeKind(provider, 'yolo') || provider.features?.yolo === true,
  };
}

function parsedSlashCommand(value: string) {
  const match = value.trim().match(/^\/([a-zA-Z]+)(?:\s+([\s\S]*))?$/);
  if (!match) return null;
  return {
    command: `/${match[1].toLowerCase()}`,
    argument: (match[2] ?? '').trim(),
  };
}

function providerFeatureText(provider: ProviderSnapshot | undefined, key: string) {
  const value = provider?.features?.[key];
  return typeof value === 'string' ? value : '';
}

function providerInteractionSummary(provider: ProviderSnapshot | undefined, locale: LocaleCode = 'zh-CN') {
  const bridge = providerFeatureText(provider, 'interaction_bridge');
  if (bridge === 'native') {
    return pickLocale(locale, '原生交互：Plan/选项/审批可在 AgentHub 内处理', 'Native interaction: plans, choices, and approvals can be handled in AgentHub');
  }
  if (bridge === 'compatibility') {
    return pickLocale(locale, '兼容交互：计划后的选择可处理，运行中原生提问需本机或后续桥接', 'Compatibility mode: plan choices are supported; live native prompts still need local access or a later bridge');
  }
  return pickLocale(locale, '交互能力未上报', 'Interaction capabilities not reported');
}

function optionText(value: unknown) {
  return typeof value === 'string' || typeof value === 'number' ? String(value).trim() : '';
}

function choicesWithFreeform(questionId: string, choices: PermissionChoice[]) {
  const hasFreeform = choices.some((choice) => {
    const normalized = choice.label.trim().toLowerCase();
    return choice.freeform || normalized === 'other' || normalized === '其他' || normalized.startsWith('其他：');
  });
  if (hasFreeform) return choices;
  return [
    ...choices,
    {
      id: `${questionId}:other`,
      label: '其他',
      description: '输入其他选项或补充说明。',
      questionId,
      value: 'other',
      freeform: true,
    },
  ];
}

function permissionChoices(permission: AgentPermission): PermissionChoice[] {
  const source =
    permission.actions?.choices ??
    permission.actions?.options ??
    permission.detail?.choices ??
    permission.detail?.options;
  if (Array.isArray(source)) {
    const choices: PermissionChoice[] = [];
    source.forEach((item, index) => {
      if (typeof item === 'string' || typeof item === 'number') {
        choices.push({ id: String(item), label: String(item), value: item });
        return;
      }
      if (!item || typeof item !== 'object') return;
      const record = item as Record<string, unknown>;
      const id = optionText(record.id) || optionText(record.value) || String(index);
      const label = optionText(record.label) || optionText(record.title) || optionText(record.name) || id;
      const description = optionText(record.description);
      const questionId = optionText(record.question_id) || optionText(record.questionId);
      if (label) choices.push({ id, label, description, questionId, value: record.value ?? record.id ?? id });
    });
    return choices;
  }
  if (source && typeof source === 'object') {
    return Object.entries(source as Record<string, unknown>).map(([id, value]) => ({
      id,
      label: optionText(value) || id,
      value,
    }));
  }
  return [];
}

function requestUserInputQuestionsFromSource(source: unknown): PermissionQuestion[] {
  if (!Array.isArray(source)) return [];
  const questions: PermissionQuestion[] = [];
  source.forEach((item, index) => {
    if (!item || typeof item !== 'object') return;
    const record = item as Record<string, unknown>;
    const id = optionText(record.id) || `question_${index + 1}`;
    const options = Array.isArray(record.options) ? record.options : [];
    const parsedOptions: PermissionChoice[] = [];
    options.forEach((option, optionIndex) => {
      if (typeof option === 'string' || typeof option === 'number') {
        parsedOptions.push({ id: `${id}:${optionIndex}`, label: String(option), questionId: id });
        return;
      }
      if (!option || typeof option !== 'object') return;
      const optionRecord = option as Record<string, unknown>;
      const label =
        optionText(optionRecord.label) ||
        optionText(optionRecord.title) ||
        optionText(optionRecord.name) ||
        optionText(optionRecord.value);
      if (!label) return;
      parsedOptions.push({
        id: optionText(optionRecord.id) || `${id}:${optionIndex}`,
        label,
        description: optionText(optionRecord.description),
        questionId: id,
        value: optionRecord.value ?? label,
      });
    });
    if (parsedOptions.length === 0) return;
    questions.push({
      id,
      header: optionText(record.header),
      question: optionText(record.question),
      options: choicesWithFreeform(id, parsedOptions),
    });
  });
  return questions;
}

function requestUserInputQuestions(permission: AgentPermission): PermissionQuestion[] {
  return requestUserInputQuestionsFromSource(permission.detail?.questions);
}

function interactionKind(permission: AgentPermission) {
  return String(permission.detail?.source || permission.kind || '').trim();
}

function permissionPlanText(permission: AgentPermission) {
  const value = permission.detail?.plan_text;
  return typeof value === 'string' ? value.replace(/<\/?proposed_plan>/gi, '').trim() : '';
}

function parseRequestUserInputPayload(text?: string | null): Record<string, unknown> | null {
  const raw = String(text ?? '');
  const start = raw.indexOf('{');
  const end = raw.lastIndexOf('}');
  if (start < 0 || end <= start) return null;
  try {
    const parsed = JSON.parse(raw.slice(start, end + 1));
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

const EMPTY_PERMISSION_QUESTIONS: PermissionQuestion[] = [];

function requestUserInputTimelineQuestions(item: AgentTimelineItem): PermissionQuestion[] {
  if (
    item.item_type !== 'tool_call' &&
    !item.tool_name &&
    !(item.text && (item.text.includes('request') || item.text.includes('Request') || item.text.includes('REQUEST')))
  ) {
    return EMPTY_PERMISSION_QUESTIONS;
  }
  const marker = `${item.tool_name ?? ''} ${item.text ?? ''}`.toLowerCase();
  if (!marker.includes('request_user_input') && !marker.includes('requestuserinput')) return EMPTY_PERMISSION_QUESTIONS;
  const payloadQuestions = requestUserInputQuestionsFromSource(item.payload?.questions);
  if (payloadQuestions.length > 0) return payloadQuestions;
  const parsed = parseRequestUserInputPayload(item.text);
  return requestUserInputQuestionsFromSource(parsed?.questions);
}

function requestUserInputSummary(questions: PermissionQuestion[]) {
  const labels = questions.map((question) => question.header || question.question || question.id).filter(Boolean);
  return labels.length > 0 ? `需要选择：${labels.join(' / ')}` : '需要选择';
}

function requestQuestionSignature(questions: PermissionQuestion[]) {
  return questions.map((question) => question.id).sort().join('|');
}

function matchingRequestUserInputPermission(permissions: AgentPermission[], questions: PermissionQuestion[]) {
  if (questions.length === 0) return undefined;
  const signature = requestQuestionSignature(questions);
  return (
    permissions.find((permission) => requestQuestionSignature(requestUserInputQuestions(permission)) === signature) ??
    permissions.find((permission) => requestUserInputQuestions(permission).length > 0)
  );
}

function sandboxSummary(session?: AgentSession | null, locale: LocaleCode = 'zh-CN') {
  if (!session) return pickLocale(locale, '权限未选择', 'No permission selected');
  const controls = session.controls ?? {};
  const backend = session.backend.toLowerCase();
  const sandbox = optionText(controls.sandbox_mode) || 'default';
  const approval = optionText(controls.approval_mode) || 'default';
  const permission = optionText(controls.permission_mode) || (backend === 'claude' && approval === 'never' ? 'bypassPermissions' : approval);
  if (controls.yolo === true || sandbox === 'danger-full-access' || permission === 'bypassPermissions') {
    return pickLocale(locale, '全权限', 'Full access');
  }
  if (backend === 'claude' && permission === 'plan') return pickLocale(locale, 'Claude 计划模式', 'Claude plan mode');
  if (backend === 'claude') return pickLocale(locale, `权限 ${permission}`, `Permission ${permission}`);
  if (backend === 'kimi') return controls.yolo === true ? 'Kimi yolo' : 'Kimi default';
  return `${sandbox} / ${approval}`;
}

export function quoteCliArg(value: string) {
  const sanitized = value.replace(/[\u0000-\u001f\u007f]+/g, ' ').trim();
  return `'${sanitized.replace(/'/g, `'\\''`)}'`;
}

function sessionRuntimeSource(session: AgentSession) {
  const runtimeSource = optionText((session.runtime_metadata as Record<string, unknown> | undefined)?.source);
  if (runtimeSource) return runtimeSource;
  return optionText((session.metadata as Record<string, unknown> | undefined)?.source);
}

function isVirtualResumeOnlySession(session: AgentSession) {
  const source = sessionRuntimeSource(session);
  return source === 'autopilot_cockpit';
}

function localResumeCommand(session: AgentSession) {
  if (isVirtualResumeOnlySession(session)) return '';
  const backend = normalizeBackendId(session.backend);
  const baseBackend = backend.split(':', 1)[0];
  const sessionId = quoteCliArg(session.session_id);
  const workspace = session.workspace_root?.trim() ? ` -C ${quoteCliArg(session.workspace_root.trim())}` : '';
  if (baseBackend === 'codex') {
    return `codex resume --all --include-non-interactive${workspace} ${sessionId}`;
  }
  if (baseBackend === 'claude') {
    return `claude --resume ${sessionId}`;
  }
  if (baseBackend === 'agy') {
    return `agy -r ${sessionId}`;
  }
  if (baseBackend === 'grok') {
    return `grok -r ${sessionId}`;
  }
  if (baseBackend === 'gemini') {
    return `gemini -r ${sessionId}`;
  }
  if (baseBackend === 'qwen') {
    return `qwen -r ${sessionId}`;
  }
  if (baseBackend === 'pi') {
    return `pi --session ${sessionId}`;
  }
  if (baseBackend === 'codebuddy') {
    return `codebuddy --resume ${sessionId}`;
  }
  if (baseBackend === 'dsh') {
    return 'dsh web';
  }
  if (baseBackend === 'kimi') {
    const workDir = session.workspace_root?.trim() ? ` --work-dir ${quoteCliArg(session.workspace_root.trim())}` : '';
    return `kimi${workDir} -S ${sessionId}`;
  }
  if (baseBackend === 'opencode') {
    const workDir = session.workspace_root?.trim() ? ` ${quoteCliArg(session.workspace_root.trim())}` : '';
    return `opencode --session ${sessionId}${workDir}`;
  }
  if (baseBackend === 'open') {
    return '';
  }
  return `${baseBackend} resume ${sessionId}`;
}

function localResumeHint(session: AgentSession) {
  if (isVirtualResumeOnlySession(session)) {
    return '这是 AgentHub 驾驶舱生成的合成会话，不对应本机 Codex CLI 历史，不能直接用 codex resume 打开。';
  }
  if (session.backend.toLowerCase() === 'codex') {
    return 'AgentHub 新建的 Codex 会话来自 codex exec，普通 resume 列表默认可能隐藏它，所以这里固定带 --all 和 --include-non-interactive。';
  }
  return '在对应 worker 本机运行这条命令，打开同一个后端会话。';
}

function localResumeDetail(session: AgentSession) {
  if (isVirtualResumeOnlySession(session)) {
    const source = sessionRuntimeSource(session) || 'virtual';
    return `Source: ${source} · Runtime: ${session.runtime_session_ref || session.session_id}`;
  }
  return `Workspace: ${session.workspace_root || 'default'} · Runtime: ${session.runtime_session_ref || session.session_id}`;
}

function replyModeHint(mode: ReplyMode, session?: AgentSession | null, provider?: ProviderSnapshot, locale: LocaleCode = 'zh-CN') {
  if (mode === 'plan' && session?.backend.toLowerCase() === 'codex') {
    return pickLocale(locale, 'Codex 原生 Plan；沙箱按当前控制设置，需要选择时会弹出卡片', 'Codex native Plan; sandbox follows current controls, and choices appear as cards');
  }
  if (mode === 'plan') return pickLocale(locale, `计划模式；${providerInteractionSummary(provider, locale)}`, `Plan mode; ${providerInteractionSummary(provider, locale)}`);
  const status = session?.status;
  if (status === 'running' || status === 'queued') {
    return pickLocale(locale, '当前会话忙，发送后会排队到当前作业后执行', 'This session is busy; your message will run after the current job');
  }
  return session ? pickLocale(locale, `当前 ${sandboxSummary(session, locale)}`, `Current ${sandboxSummary(session, locale)}`) : '';
}

function errorName(error: unknown) {
  return error instanceof Error ? error.name : '';
}

function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : String(error ?? '未知错误');
}

function errorDetail(error: unknown) {
  const name = errorName(error);
  const message = errorMessage(error);
  return name ? `${name}: ${message}` : message;
}

function startNativeNotificationService() {
  try {
    return window.AgentHubAndroid?.startNotificationService?.() === true;
  } catch {
    return false;
  }
}

function stopNativeNotificationService() {
  try {
    return window.AgentHubAndroid?.stopNotificationService?.() === true;
  } catch {
    return false;
  }
}

function flushNativeCookies() {
  try {
    return window.AgentHubAndroid?.flushCookies?.() === true;
  } catch {
    return false;
  }
}

function nativeAppVersion(): NativeAppVersion | null {
  try {
    const name = window.AgentHubAndroid?.appVersionName?.()?.trim();
    if (!name) return null;
    const code = window.AgentHubAndroid?.appVersionCode?.();
    return { name, code: typeof code === 'number' && Number.isFinite(code) ? code : null };
  } catch {
    return null;
  }
}

function apkDownloadUrl(channel: AndroidDownloadChannelKey) {
  const path = ANDROID_DOWNLOAD_CHANNELS[channel].path;
  if (typeof window === 'undefined') return path;
  return new URL(path, window.location.origin).toString();
}

function isSafeExternalDownloadUrl(url: string): boolean {
  try {
    const parsed = new URL(url.trim());
    if (parsed.username || parsed.password) return false;
    if (parsed.protocol === 'https:') return true;
    if (parsed.protocol === 'http:') {
      const host = parsed.hostname.toLowerCase();
      return host === 'localhost' || host === '127.0.0.1';
    }
    return false;
  } catch {
    return false;
  }
}

function parseClientSemverParts(raw: string | null | undefined): [number, number, number] | null {
  if (!raw) return null;
  const match = raw.trim().match(/^v?(\d+)\.(\d+)(?:\.(\d+))?/i);
  if (!match) return null;
  return [Number(match[1]), Number(match[2]), match[3] !== undefined ? Number(match[3]) : 0];
}

function isNewerClientSemver(
  latestVersion: string | null | undefined,
  installedVersion: string | null | undefined,
): boolean {
  const latest = parseClientSemverParts(latestVersion);
  const installed = parseClientSemverParts(installedVersion);
  if (!latest || !installed) return false;
  for (let index = 0; index < 3; index += 1) {
    if (latest[index]! !== installed[index]!) return latest[index]! > installed[index]!;
  }
  return false;
}

function normalizeClientVersionNumber(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const match = raw.trim().match(/^v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)/i);
  return match?.[1] ?? null;
}

function apkSizeFromHeaders(headers: Headers) {
  const contentRange = headers.get('content-range');
  const rangeSize = contentRange?.match(/\/(\d+)$/)?.[1];
  const sizeText = rangeSize ?? headers.get('content-length');
  const sizeBytes = sizeText ? Number.parseInt(sizeText, 10) : NaN;
  return Number.isFinite(sizeBytes) ? sizeBytes : undefined;
}

function nativeDownloadLatestApk(url: string, filename: string) {
  try {
    return window.AgentHubAndroid?.downloadLatestApk?.(url, filename) ?? '';
  } catch (error) {
    return `failed:${errorName(error) || 'Error'}`;
  }
}

async function writeTextToClipboard(value: string) {
  const text = String(value ?? '');
  try {
    if (window.AgentHubAndroid?.copyText?.(text) === true) return true;
  } catch {
    // Fall through to the browser clipboard path.
  }
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return true;
  }
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', 'true');
  textarea.style.position = 'fixed';
  textarea.style.left = '-9999px';
  textarea.style.top = '0';
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();
  try {
    return document.execCommand('copy');
  } finally {
    textarea.remove();
  }
}

function initialAppMode(): AppMode {
  try {
    const stored = localStorage.getItem(APP_MODE_STORAGE_KEY);
    return stored === 'cockpit' || stored === 'workbench' ? stored : 'session';
  } catch {
    return 'session';
  }
}

function hasStoredAppMode(): boolean {
  try {
    const stored = localStorage.getItem(APP_MODE_STORAGE_KEY);
    return stored === 'cockpit' || stored === 'workbench' || stored === 'session';
  } catch {
    return false;
  }
}

function initialVoiceInputMode(): VoiceInputMode {
  try {
    return localStorage.getItem(VOICE_INPUT_MODE_STORAGE_KEY) === 'streaming' ? 'streaming' : 'standard';
  } catch {
    return 'standard';
  }
}

function initialVoiceInteractionMode(): VoiceInteractionMode {
  try {
    return localStorage.getItem(VOICE_INTERACTION_MODE_STORAGE_KEY) === 'assistant' ? 'assistant' : 'dictation';
  } catch {
    return 'dictation';
  }
}

function initialLocale(): LocaleCode {
  try {
    const stored = localStorage.getItem(LOCALE_STORAGE_KEY);
    return isLocaleCode(stored) ? stored : 'zh-CN';
  } catch {
    return 'zh-CN';
  }
}

function defaultSettings(): AgentHubSettings {
  return {
    preferences: {
      locale: 'zh-CN',
      theme_mode: 'dark',
      voice_mode: 'streaming',
      voice_language: 'zh-CN',
      quick_replies: ['继续', '不对，重新来', '等等', '收到，继续', '先停一下'],
    },
    worker_runtime_defaults: {
      max_concurrent_jobs: 2,
      job_poll_interval_seconds: 5,
      heartbeat_interval_seconds: 30,
    },
    features: {
      work_graph_v2_api_enabled: false,
      work_graph_v2_canonical_writes_enabled: false,
      orchestration_v1_api_enabled: false,
      orchestration_v1_writes_enabled: false,
    },
    options: {
      locales: [
        { value: 'zh-CN', label: '简体中文' },
        { value: 'zh-TW', label: '繁體中文' },
        { value: 'en-US', label: 'English' },
      ],
      theme_modes: [
        { value: 'dark', label: '深色' },
        { value: 'light', label: '浅色' },
      ],
      voice_modes: [
        { value: 'streaming', label: '流式' },
        { value: 'standard', label: '标准' },
      ],
      voice_languages: [
        { value: 'zh-CN', label: '中文' },
        { value: 'zh-TW', label: '繁體中文' },
        { value: 'en-US', label: 'English' },
      ],
    },
    limits: {
      max_session_attachments: 5,
      max_session_attachment_bytes: 8 * 1024 * 1024,
      max_voice_audio_bytes: MAX_VOICE_AUDIO_BYTES,
    },
  };
}

function readStoredNotificationIdsFromStorage(storageKey: string) {
  try {
    const raw = localStorage.getItem(storageKey);
    const parsed = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(parsed) ? parsed.filter((item): item is string => typeof item === 'string') : []);
  } catch {
    return new Set<string>();
  }
}

function trimNotificationIds(ids: Set<string>) {
  if (ids.size <= MAX_REMEMBERED_NOTIFICATION_IDS) return ids;
  return new Set(Array.from(ids).slice(-MAX_REMEMBERED_NOTIFICATION_IDS));
}

function readStoredNotificationIds() {
  return readStoredNotificationIdsFromStorage(NOTIFICATION_READ_STORAGE_KEY);
}

function readStoredDeliveredNotificationIds() {
  return readStoredNotificationIdsFromStorage(NOTIFICATION_DELIVERED_STORAGE_KEY);
}

function persistNotificationIds(storageKey: string, ids: Set<string>) {
  try {
    localStorage.setItem(storageKey, JSON.stringify([...trimNotificationIds(ids)]));
  } catch {
    // Storage can be unavailable in private WebViews.
  }
}

function isMobilePane(value: unknown): value is MobilePane {
  return typeof value === 'string' && mobilePanes.includes(value as MobilePane);
}

function readMobileHistoryState(value: unknown): MobileHistoryState | null {
  if (!value || typeof value !== 'object') return null;
  const state = value as Partial<MobileHistoryState>;
  if (state.agenthub !== MOBILE_HISTORY_STATE || !isMobilePane(state.mobilePane)) return null;
  return {
    agenthub: MOBILE_HISTORY_STATE,
    mobilePane: state.mobilePane,
    selectedId: typeof state.selectedId === 'string' ? state.selectedId : null,
    notificationInboxOpen: Boolean(state.notificationInboxOpen),
    launchMode: state.launchMode === 'start' || state.launchMode === 'fork' ? state.launchMode : 'none',
    workerInstallOpen: Boolean(state.workerInstallOpen),
    fileWorkspaceView: state.fileWorkspaceView === 'preview' ? 'preview' : 'explorer',
    depth: typeof state.depth === 'number' && state.depth > 0 ? state.depth : 0,
  };
}

function sameMobileHistoryState(left: MobileHistoryState | null, right: MobileHistoryState) {
  return (
    Boolean(left) &&
    left?.mobilePane === right.mobilePane &&
    left.selectedId === right.selectedId &&
    left.notificationInboxOpen === right.notificationInboxOpen &&
    left.launchMode === right.launchMode &&
    left.workerInstallOpen === right.workerInstallOpen &&
    left.fileWorkspaceView === right.fileWorkspaceView
  );
}

const MAX_PARSED_API_DATE_CACHE = 16_384;
const parsedApiDateMsCache = new Map<string, number | null>();
const sessionTimestampMemo = new WeakMap<AgentSession, { raw: string; ms: number }>();

function parseApiDateMs(value?: string | number | null): number | null {
  if (value === null || value === undefined || value === '') return null;
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  const cached = parsedApiDateMsCache.get(value);
  if (cached !== undefined) return cached;
  const raw = String(value).trim();
  if (!raw) {
    parsedApiDateMsCache.set(value, null);
    return null;
  }
  const normalized = raw.replace(' ', 'T').replace(/\.(\d{3})\d+/, '.$1');
  const hasExplicitTimezone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(normalized);
  const hasTime = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(normalized);
  const parsedMs = Date.parse(hasTime && !hasExplicitTimezone ? `${normalized}Z` : normalized);
  const resolved = Number.isNaN(parsedMs) ? null : parsedMs;
  if (parsedApiDateMsCache.size >= MAX_PARSED_API_DATE_CACHE) {
    parsedApiDateMsCache.clear();
  }
  parsedApiDateMsCache.set(value, resolved);
  return resolved;
}

export function parseApiDate(value?: string | number | null) {
  const ms = parseApiDateMs(value);
  return ms === null ? null : new Date(ms);
}

const formattedWhenCache = new Map<number, string>();
const defaultWhenFormatter =
  typeof Intl !== 'undefined' && typeof Intl.DateTimeFormat === 'function'
    ? new Intl.DateTimeFormat(undefined, {
        year: 'numeric',
        month: 'numeric',
        day: 'numeric',
        hour: 'numeric',
        minute: 'numeric',
        second: 'numeric',
      })
    : null;
// Pre-warm ICU DateTimeFormat tables at module load so first formatWhen() inside flushSync costs 0ms.
defaultWhenFormatter?.format(0);

function formatWhen(value?: string | null) {
  const ms = parseApiDateMs(value);
  if (ms === null) return '';
  const cached = formattedWhenCache.get(ms);
  if (cached !== undefined) return cached;
  const formatted = defaultWhenFormatter
    ? defaultWhenFormatter.format(ms)
    : new Date(ms).toLocaleString();
  if (formattedWhenCache.size >= 4096) {
    formattedWhenCache.clear();
  }
  formattedWhenCache.set(ms, formatted);
  return formatted;
}

function formatRelative(value?: string | null, locale: LocaleCode = 'zh-CN') {
  return formatRelativeTime(locale, value, parseApiDate);
}

function formatFileSize(value?: number | null) {
  if (value === null || value === undefined || Number.isNaN(value)) return 'folder';
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.max(1, Math.round(value / 1024))} KB`;
  return `${(value / 1024 / 1024).toFixed(value < 10 * 1024 * 1024 ? 1 : 0)} MB`;
}

function sessionTimestamp(session: AgentSession) {
  const raw = String(session.last_activity_at ?? session.updated_at ?? '');
  const cached = sessionTimestampMemo.get(session);
  if (cached && cached.raw === raw) return cached.ms;
  const ms = parseApiDateMs(raw) ?? 0;
  sessionTimestampMemo.set(session, { raw, ms });
  return ms;
}

function sessionSummarySignature(session: AgentSession | undefined | null) {
  if (!session) return '';
  return `${session.updated_at ?? ''}|${session.last_activity_at ?? ''}|${session.last_message ?? ''}|${session.activity_summary ?? ''}|${session.status ?? ''}`;
}

function statusLabel(status: string, locale: LocaleCode = 'zh-CN') {
  return statusText(locale, status);
}

function compactText(value?: string | null, limit = 180) {
  const compacted = String(value ?? '').replace(/\s+/g, ' ').trim();
  if (!compacted) return '';
  return compacted.length > limit ? `${compacted.slice(0, limit - 1)}…` : compacted;
}

function commandExitCode(value?: string | null) {
  const match = String(value ?? '').match(/Exit code:\s*(-?\d+)/i);
  return match ? Number(match[1]) : null;
}

function hasRawCommandTelemetry(value?: string | null) {
  const text = String(value ?? '');
  return /Exit code:\s*-?\d+/i.test(text) || /Wall time:/i.test(text);
}

function agentOpsActivitySummary(value?: string | null, status = 'ready', limit = 128) {
  const text = compactText(value ? stripPlainTitleMarkdown(value) : value, limit);
  const exitCode = commandExitCode(value);
  if (exitCode !== null) {
    return exitCode === 0 ? '执行完成 · 查看执行详情' : '执行失败 · 查看执行详情';
  }
  if (hasRawCommandTelemetry(value)) return '工具执行已同步 · 查看执行详情';
  if (text) return text;
  if (status === 'needs_reply') return '等待你处理审批或回复';
  if (status === 'queued') return '已进入队列，等待 worker 领取';
  if (status === 'running') return '正在执行，等待 worker 同步最新结果';
  if (status === 'failed') return '执行失败，查看作业与事件详情';
  return '暂无 transcript 摘要';
}

function agentOpsTaskHeadline(session: AgentSession) {
  const exitCode = commandExitCode(session.activity_summary || session.last_message);
  if (exitCode !== null) return exitCode === 0 ? '执行完成' : '执行失败';
  if (session.status === 'needs_reply') return '等待你处理审批';
  if (session.status === 'running') return '任务正在运行';
  if (session.status === 'queued') return '任务已排队';
  if (session.status === 'failed') return '任务失败';
  return '任务状态';
}

function agentOpsTaskSummary(session: AgentSession) {
  return agentOpsActivitySummary(session.activity_summary || session.last_message, session.status, 160);
}

function notificationState(): NotificationState {
  return typeof Notification === 'undefined' ? 'unsupported' : Notification.permission;
}

function permissionNoticeText(permission: AgentPermission, count: number) {
  const title = permission.title || permission.description || '新的审批请求';
  return `${count} 个审批待处理：${compactText(title, 64)}`;
}

function needsReplyNotificationKey(session: AgentSession) {
  return `${session.session_id}:${session.last_activity_at ?? session.updated_at ?? ''}`;
}

function needsReplyNotificationBody(session: AgentSession) {
  const summary = compactText(session.activity_summary || session.last_message || '等待你回复', 96);
  return `${sessionTitle(session)}：${summary}`;
}

function needsReplyNoticeText(session: AgentSession, count: number) {
  return `${count} 个会话等待回复：${compactText(sessionTitle(session), 64)}`;
}

function jobTime(job: Job) {
  return parseApiDateMs(job.updated_at ?? job.created_at) ?? 0;
}

function parseJobResult<T>(job?: Job): T | null {
  if (!job?.result_text) return null;
  try {
    return JSON.parse(job.result_text) as T;
  } catch {
    return null;
  }
}

function latestCompletedJob(jobs: Job[], kind: string) {
  return jobs
    .filter((job) => job.kind === kind && job.status === 'succeeded')
    .slice()
    .sort((left, right) => jobTime(right) - jobTime(left))[0];
}

function latestCompletedJobByKinds(jobs: Job[], kinds: string[]) {
  return jobs
    .filter((job) => kinds.includes(job.kind) && job.status === 'succeeded')
    .slice()
    .sort((left, right) => jobTime(right) - jobTime(left))[0];
}

function fileListResult(jobs: Job[]) {
  const result = parseJobResult<WorkspaceFileListResult>(latestCompletedJob(jobs, 'file_list'));
  if (!result || !Array.isArray(result.entries)) return null;
  return result;
}

function fileReadResult(jobs: Job[]) {
  const result = parseJobResult<WorkspaceFileReadResult>(
    latestCompletedJobByKinds(jobs, ['file_read', 'file_write', 'file_transfer_prepare']),
  );
  if (!result || typeof result.path !== 'string' || typeof result.filename !== 'string') return null;
  const transferPreviewKind = result.content_url
    ? workspacePreviewKind(result.path, result.content_type)
    : undefined;
  return {
    ...result,
    preview_kind: result.preview_kind ?? transferPreviewKind ?? 'text',
    downloadable: Boolean(result.downloadable || result.content_url),
    truncated: Boolean(result.truncated),
    text: typeof result.text === 'string' ? result.text : '',
  };
}

const MAX_LEGACY_WORKSPACE_UPLOAD_BYTES = 16 * 1024 * 1024;

async function fileToWorkspaceUploadPayload(file: File) {
  if (file.size > MAX_LEGACY_WORKSPACE_UPLOAD_BYTES) {
    throw new Error('当前 Worker 不支持流式上传，旧版上传仅支持 16 MB 以内文件');
  }
  const contentType = inferReplyAttachmentContentType(file) || 'application/octet-stream';
  return {
    filename: file.name || 'upload.bin',
    content_type: contentType,
    data_base64: arrayBufferToBase64(await file.arrayBuffer()),
    size_bytes: file.size,
  };
}

function fileJobBusy(jobs: Job[]) {
  return jobs.some(
    (job) => ['file_list', 'file_read', 'file_write', 'file_transfer_prepare', 'file_transfer_apply'].includes(job.kind) && ['queued', 'running'].includes(job.status),
  );
}

function isEditableWorkspaceText(file: WorkspaceFileReadResult | null) {
  if (!file) return false;
  if (file.preview_kind !== 'text') return false;
  if (file.truncated) return false;
  return (file.text?.length ?? 0) <= MAX_FILE_EDITOR_CHARS;
}

function isMarkdownWorkspaceFile(file: WorkspaceFileReadResult | null) {
  if (!file || file.preview_kind !== 'text') return false;
  const contentType = (file.content_type || '').toLowerCase();
  return contentType === 'text/markdown' || file.filename.toLowerCase().endsWith('.md') || file.filename.toLowerCase().endsWith('.markdown');
}

function fileEntryCapability(entry: WorkspaceFileEntry) {
  if (entry.kind === 'directory') return 'directory';
  return entry.preview_capability ?? 'download';
}

function workspacePreviewKind(path: string, contentType = ''): 'text' | 'image' | 'audio' | 'video' | 'download' {
  const normalizedType = contentType.toLowerCase();
  if (normalizedType.startsWith('image/')) return 'image';
  if (normalizedType.startsWith('audio/')) return 'audio';
  if (normalizedType.startsWith('video/')) return 'video';
  if (normalizedType.startsWith('text/') || normalizedType.includes('json') || normalizedType.includes('xml')) return 'text';
  const extension = path.toLowerCase().split('.').pop() ?? '';
  if (['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'avif'].includes(extension)) return 'image';
  if (['mp3', 'wav', 'ogg', 'm4a', 'aac', 'flac'].includes(extension)) return 'audio';
  if (['mp4', 'webm', 'mov', 'mkv', 'm4v'].includes(extension)) return 'video';
  if (['txt', 'md', 'markdown', 'json', 'yaml', 'yml', 'toml', 'xml', 'csv', 'tsv', 'js', 'jsx', 'ts', 'tsx', 'py', 'go', 'rs', 'java', 'kt', 'swift', 'css', 'scss', 'html', 'env'].includes(extension)) return 'text';
  return 'download';
}

export function isSensitiveWorkspaceFile(path: string) {
  const filename = path.replace(/\\/g, '/').split('/').pop()?.toLowerCase() ?? '';
  const sensitiveNames = new Set([
    '.env',
    '.netrc',
    '.npmrc',
    '.pypirc',
    'application_default_credentials.json',
    'credentials',
    'credentials.json',
    'id_ed25519',
    'id_rsa',
    'kubeconfig',
    'secrets.json',
  ]);
  return sensitiveNames.has(filename) || filename.startsWith('.env.') || /\.(key|p12|pem|pfx)$/.test(filename);
}

function shouldStreamWorkspacePreview(capability: WorkspaceFileEntry['preview_capability'] | undefined, path: string) {
  const normalized = capability === 'markdown' ? 'text' : capability ?? workspacePreviewKind(path);
  return ['image', 'audio', 'video', 'download'].includes(normalized);
}

function fileEntryIcon(entry: WorkspaceFileEntry) {
  const capability = fileEntryCapability(entry);
  if (capability === 'directory') return Folder;
  if (capability === 'image') return ImageIcon;
  if (capability === 'audio' || capability === 'video') return Play;
  return FileText;
}

function previewCapabilityLabel(locale: LocaleCode, capability: 'directory' | 'text' | 'markdown' | 'image' | 'audio' | 'video' | 'download') {
  switch (capability) {
    case 'directory':
      return pickLocale(locale, '目录', 'Directory');
    case 'text':
      return pickLocale(locale, '文本', 'Text');
    case 'markdown':
      return 'Markdown';
    case 'image':
      return pickLocale(locale, '图片', 'Image');
    case 'audio':
      return pickLocale(locale, '音频', 'Audio');
    case 'video':
      return pickLocale(locale, '视频', 'Video');
    default:
      return pickLocale(locale, '下载', 'Download');
  }
}

function decodeBase64Bytes(dataBase64: string) {
  const binary = globalThis.atob(dataBase64);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return bytes;
}

function workspaceFileBlob(file: WorkspaceFileReadResult) {
  if (typeof file.data_base64 === 'string' && file.data_base64) {
    return new Blob([decodeBase64Bytes(file.data_base64)], { type: file.content_type || 'application/octet-stream' });
  }
  if (typeof file.text === 'string') {
    return new Blob([file.text], { type: file.content_type || 'text/plain;charset=utf-8' });
  }
  return null;
}

function workspaceFileDataUrl(file: WorkspaceFileReadResult) {
  if (file.content_url) return spaceResourceUrl(file.content_url);
  if (typeof file.data_base64 === 'string' && file.data_base64) {
    return `data:${file.content_type || 'application/octet-stream'};base64,${file.data_base64}`;
  }
  return null;
}

function sessionInputJobText(job: Job) {
  if (job.kind !== 'session_input') return '';
  const prompt = typeof job.payload?.prompt === 'string' ? job.payload.prompt.trim() : '';
  const attachments = Array.isArray(job.payload?.attachments) ? job.payload.attachments : [];
  const attachmentNames = attachments
    .map((attachment) => {
      if (!attachment || typeof attachment !== 'object') return '';
      const record = attachment as Record<string, unknown>;
      return typeof record.filename === 'string' ? record.filename.trim() : '';
    })
    .filter(Boolean);
  const attachmentText = attachmentNames.length > 0 ? `[附件：${attachmentNames.join('、')}]` : '';
  return [prompt || (attachmentText ? '请看这个附件。' : ''), attachmentText].filter(Boolean).join('\n');
}

function shouldShowJobInTimeline(job: Job) {
  return (
    job.kind === 'session_input' &&
    ['queued', 'running'].includes(job.status) &&
    Boolean(sessionInputJobText(job))
  );
}

function timelineItemPayload(item: AgentTimelineItem) {
  return item.payload && typeof item.payload === 'object' ? (item.payload as Record<string, unknown>) : {};
}

const EMPTY_TIMELINE_ATTACHMENTS: Array<{ filename: string; content_type: string; size_bytes: number | null }> = [];

function timelineItemAttachments(item: AgentTimelineItem) {
  if (!item.payload || typeof item.payload !== 'object') return EMPTY_TIMELINE_ATTACHMENTS;
  const attachments = (item.payload as Record<string, unknown>).attachments;
  if (!Array.isArray(attachments) || attachments.length === 0) return EMPTY_TIMELINE_ATTACHMENTS;
  return attachments
    .map((attachment) => {
      if (!attachment || typeof attachment !== 'object') return null;
      const record = attachment as Record<string, unknown>;
      const filename = typeof record.filename === 'string' ? record.filename.trim() : '';
      if (!filename) return null;
      return {
        filename,
        content_type: typeof record.content_type === 'string' ? record.content_type : 'application/octet-stream',
        size_bytes: typeof record.size_bytes === 'number' ? record.size_bytes : null,
      };
    })
    .filter((attachment): attachment is { filename: string; content_type: string; size_bytes: number | null } => attachment !== null);
}

function timelineItemJobId(item: AgentTimelineItem) {
  const payload = timelineItemPayload(item);
  const jobId = payload.job_id ?? payload.agenthub_job_id;
  return typeof jobId === 'string' ? jobId : '';
}

function timelineCreatedAtMs(value?: string | null) {
  return parseApiDateMs(value);
}

function timelineTimesClose(left?: string | null, right?: string | null) {
  const leftMs = timelineCreatedAtMs(left);
  const rightMs = timelineCreatedAtMs(right);
  if (leftMs === null || rightMs === null) return false;
  return Math.abs(leftMs - rightMs) <= TIMELINE_PROMPT_MATCH_WINDOW_MS;
}

function stripImageAttachmentMarker(value: string) {
  return value.replace(/\n?\[(?:图片|附件)：[^\]]+\]\s*$/, '').trim();
}

function sameTimelinePrompt(left: string, right: string) {
  return compactText(stripImageAttachmentMarker(left), 400) === compactText(stripImageAttachmentMarker(right), 400);
}

function timelineAlreadyContainsJob(items: AgentTimelineItem[], job: Job) {
  const prompt = sessionInputJobText(job);
  const rawPrompt = typeof job.payload?.prompt === 'string' ? job.payload.prompt.trim() : '';
  return items.some(
    (item) => {
      if (item.item_type !== 'user_message' || item.role !== 'user') return false;
      if (job.job_id && timelineItemJobId(item) === job.job_id) return true;
      if (!timelineTimesClose(item.created_at, job.created_at ?? job.updated_at)) return false;
      return sameTimelinePrompt(item.text, prompt) || (rawPrompt ? sameTimelinePrompt(item.text, rawPrompt) : false);
    },
  );
}

function jobTimelineItems(session: AgentSession | null | undefined, jobs: Job[], timeline: AgentTimelineItem[]) {
  if (!session) return [];
  const maxSeq = Math.max(0, ...timeline.map((item) => Number(item.seq) || 0));
  return jobs
    .filter(shouldShowJobInTimeline)
    .filter((job) => !timelineAlreadyContainsJob(timeline, job))
    .slice()
    .sort((left, right) => jobTime(left) - jobTime(right))
    .map((job, index): AgentTimelineItem => ({
      session_id: session.session_id,
      seq: maxSeq + index + 1,
      item_type: 'user_message',
      role: 'user',
      text: sessionInputJobText(job),
      tool_call_id: null,
      tool_name: null,
      status: null,
      payload: {
        agenthub_job_id: job.job_id,
        agenthub_job_status: job.status,
        agenthub_job_error: job.error_text ?? '',
      },
      created_at: job.created_at ?? job.updated_at ?? new Date(0).toISOString(),
    }));
}

function usefulTimelineItems(items: AgentTimelineItem[]) {
  return items.filter((item) => compactText(item.text) || item.item_type === 'tool_call' || item.item_type === 'error');
}

function timelineSeq(item: AgentTimelineItem) {
  return Number(item.seq) || 0;
}

function compareTimelineItemsByCreatedAt(left: AgentTimelineItem, right: AgentTimelineItem) {
  const leftMs = timelineCreatedAtMs(left.created_at);
  const rightMs = timelineCreatedAtMs(right.created_at);
  if (leftMs !== null && rightMs !== null && leftMs !== rightMs) return leftMs - rightMs;
  return timelineSeq(left) - timelineSeq(right);
}

function sortTimelineItemsByCreatedAt(items: AgentTimelineItem[]) {
  return items.slice().sort(compareTimelineItemsByCreatedAt);
}

function sameTimelineDisplayEcho(left: AgentTimelineItem, right: AgentTimelineItem) {
  if (left.item_type !== 'assistant_message' || right.item_type !== 'assistant_message') return false;
  if (left.role !== right.role) return false;
  if (compactText(left.text, 4_000) !== compactText(right.text, 4_000)) return false;
  const leftMs = timelineCreatedAtMs(left.created_at);
  const rightMs = timelineCreatedAtMs(right.created_at);
  if (leftMs === null || rightMs === null) return false;
  return Math.abs(leftMs - rightMs) <= TIMELINE_DISPLAY_DUPLICATE_WINDOW_MS;
}

function dedupeTimelineItemsForDisplay(items: AgentTimelineItem[]) {
  const deduped: AgentTimelineItem[] = [];
  items.forEach((item) => {
    const previous = deduped[deduped.length - 1];
    if (previous && sameTimelineDisplayEcho(previous, item)) return;
    deduped.push(item);
  });
  return deduped;
}

function timelineBeforeCursor(item: AgentTimelineItem) {
  const seq = timelineSeq(item);
  if (item.created_at) {
    return `before_created_at=${encodeURIComponent(item.created_at)}&before_seq=${seq}`;
  }
  if (Number.isFinite(seq)) return `before=${seq}`;
  return '';
}

function timelineItemUpdatedAtMs(item: AgentTimelineItem) {
  const updatedAt = (item as AgentTimelineItem & { updated_at?: string }).updated_at;
  return parseApiDate(updatedAt ?? item.created_at)?.getTime() ?? 0;
}

function shouldReplaceTimelineItem(existing: AgentTimelineItem, incoming: AgentTimelineItem) {
  const existingUpdatedAt = timelineItemUpdatedAtMs(existing);
  const incomingUpdatedAt = timelineItemUpdatedAtMs(incoming);
  if (incomingUpdatedAt > existingUpdatedAt) return true;
  if (incomingUpdatedAt < existingUpdatedAt) return false;
  const existingText = normalizedTimelineSearchText(existing.text);
  const incomingText = normalizedTimelineSearchText(incoming.text);
  if (!existingText && incomingText) return true;
  if (existingText && !incomingText) return false;
  return true;
}

function isoLexSortKind(ts: string): 0 | 1 | 2 | 3 {
  if (ts.length < 19 || ts.charCodeAt(4) !== 45 || ts.charCodeAt(7) !== 45 || ts.charCodeAt(10) !== 84) {
    return 0;
  }
  if (ts.endsWith('Z')) return 1;
  if (ts.endsWith('+00:00')) return 2;
  const lastCh = ts.charCodeAt(ts.length - 1);
  if (lastCh >= 48 && lastCh <= 57 && !ts.includes('+', 11) && !ts.includes('-', 11)) {
    return 3;
  }
  return 0;
}

function isStrictlyOrderedTimeline(items: AgentTimelineItem[]): boolean {
  for (let i = 1; i < items.length; i += 1) {
    const prev = items[i - 1]!;
    const cur = items[i]!;
    if (timelineSeq(prev) >= timelineSeq(cur)) return false;
    const pTs = prev.created_at ?? '';
    const cTs = cur.created_at ?? '';
    const pKind = isoLexSortKind(pTs);
    if (pKind !== 0 && pKind === isoLexSortKind(cTs) && pTs.length === cTs.length) {
      if (pTs > cTs) return false;
      continue;
    }
    const pMs = timelineCreatedAtMs(pTs);
    const cMs = timelineCreatedAtMs(cTs);
    if (pMs !== null && cMs !== null && pMs > cMs) return false;
  }
  return true;
}

export function mergeTimelineItems(existing: AgentTimelineItem[], incoming: AgentTimelineItem[]) {
  if (incoming.length === 0 && isStrictlyOrderedTimeline(existing)) {
    return existing;
  }
  const bySeq = new Map<number, AgentTimelineItem>();
  [...existing, ...incoming].forEach((item) => {
    const seq = timelineSeq(item);
    const current = bySeq.get(seq);
    if (!current || shouldReplaceTimelineItem(current, item)) {
      bySeq.set(seq, item);
    }
  });
  return sortTimelineItemsByCreatedAt(Array.from(bySeq.values()));
}

function normalizedTimelineSearchText(value: string | null | undefined) {
  return compactText(value ?? '', 8_000).replace(/\s+/g, ' ').trim();
}

function timelineReflectsSessionLastMessage(session: AgentSession | null | undefined, items: AgentTimelineItem[]) {
  const lastMessage = normalizedTimelineSearchText(session?.last_message);
  if (!lastMessage) return true;
  for (let idx = items.length - 1; idx >= 0; idx -= 1) {
    const text = normalizedTimelineSearchText(items[idx]!.text);
    if (!text) continue;
    if (text === lastMessage) return true;
    if (lastMessage.length >= 40 && text.includes(lastMessage)) return true;
    if (text.length >= 40 && lastMessage.includes(text)) return true;
  }
  return false;
}

function latestTimelineItemTime(items: AgentTimelineItem[]) {
  return Math.max(0, ...items.map((item) => new Date(item.created_at ?? '').getTime()).filter(Number.isFinite));
}

function isConversationTimelineItem(item: AgentTimelineItem) {
  return ['user_message', 'assistant_message', 'reasoning'].includes(item.item_type);
}

function latestConversationTimelineItemTime(items: AgentTimelineItem[]) {
  return Math.max(
    0,
    ...items
      .filter(isConversationTimelineItem)
      .map((item) => new Date(item.created_at ?? '').getTime())
      .filter(Number.isFinite),
  );
}

function sessionSummaryOutrunsTimeline(session: AgentSession, items: AgentTimelineItem[]) {
  const sessionTime = new Date(session.last_activity_at ?? '').getTime();
  if (!Number.isFinite(sessionTime)) return false;
  const latestConversationTime = latestConversationTimelineItemTime(items);
  if (sessionTime > latestConversationTime) return true;
  return sessionTime === latestConversationTime && latestTimelineItemTime(items) <= latestConversationTime;
}

function optimisticMessageKey(item: AgentTimelineItem) {
  const clientId = item.payload && typeof item.payload.client_id === 'string' ? item.payload.client_id : '';
  return clientId || `${item.session_id}:${compactText(item.text, 400)}:${item.created_at}`;
}

function optimisticMatchesServerItem(pending: AgentTimelineItem, incoming: AgentTimelineItem) {
  const pendingJobId = timelineItemJobId(pending);
  const incomingJobId = timelineItemJobId(incoming);
  return (
    incoming.item_type === 'user_message' &&
    incoming.role === 'user' &&
    ((pendingJobId && incomingJobId && pendingJobId === incomingJobId) ||
      (sameTimelinePrompt(incoming.text, pending.text) && timelineTimesClose(incoming.created_at, pending.created_at)))
  );
}

function isSameOptimisticTimelineItem(left: AgentTimelineItem, right: AgentTimelineItem) {
  return optimisticMessageKey(left) === optimisticMessageKey(right);
}

function resequencePendingTimelineItems(existing: AgentTimelineItem[], pending: AgentTimelineItem[]) {
  const baseSeq = Math.max(0, ...existing.map((item) => Number(item.seq) || 0), OPTIMISTIC_TIMELINE_SEQ_BASE);
  return pending.map((item, index) => ({ ...item, seq: baseSeq + index + 1 }));
}

function timelineFilterFor(item: AgentTimelineItem): TimelineFilter {
  if (item.item_type === 'user_message' || item.item_type === 'assistant_message' || item.item_type === 'reasoning') {
    return 'messages';
  }
  if (item.item_type === 'tool_call') return 'tools';
  return 'events';
}

function isFocusTimelineItem(item: AgentTimelineItem) {
  if (item.item_type === 'tool_call' && requestUserInputTimelineQuestions(item).length > 0) return true;
  return ['user_message', 'assistant_message', 'goal', 'error', 'compaction'].includes(item.item_type);
}

function timelineMatchesFilter(item: AgentTimelineItem, filter: TimelineFilter) {
  if (filter === 'focus') return isFocusTimelineItem(item);
  if (filter === 'all') return true;
  return timelineFilterFor(item) === filter;
}

function hasMoreThanEightNewlines(value: string): boolean {
  let count = 0;
  let pos = 0;
  while ((pos = value.indexOf('\n', pos)) !== -1) {
    count += 1;
    if (count > 8) return true;
    pos += 1;
  }
  return false;
}

const OFFSCREEN_TIMELINE_ARTICLE_STYLE = {
  contentVisibility: 'auto' as const,
  containIntrinsicSize: 'auto 72px',
};

function timelineTextState(text?: string | null) {
  const input = text ?? '';
  const cleaned = input.includes('<') ? input.replace(/<\/?proposed_plan>/gi, '') : input;
  const raw = cleaned.trim();
  const wasTruncated = raw.includes(AGENTHUB_TRUNCATION_MARKER);
  return {
    value: wasTruncated ? raw.replace(/\n{0,2}\[AgentHub truncated this item\]\s*$/, '').trimEnd() : raw,
    wasTruncated,
  };
}

function preferredPreviewMode(kind: MessageRenderKind): 'plain' | 'markdown' | 'html' | 'runtime' {
  if (kind === 'html') return 'html';
  if (kind === 'markdown') return 'markdown';
  return 'plain';
}

function decodeLinkPath(value: string) {
  try {
    return decodeURI(value);
  } catch {
    return value;
  }
}

function stripLinkPathDecorations(value: string) {
  return decodeLinkPath(value.trim()).split('#', 1)[0].split('?', 1)[0].trim();
}

function normalizeWorkspacePath(value: string) {
  return value.replace(/\\/g, '/').replace(/\/+/g, '/').replace(/\/$/, '');
}

export function workspaceJobMatchesTarget(
  job: Job,
  workerId: string,
  workspaceRoot: string,
  workerOs?: string | null,
) {
  if (job.worker_id !== workerId) return false;
  const jobRoot = normalizeWorkspacePath(job.workspace_root ?? '');
  const targetRoot = normalizeWorkspacePath(workspaceRoot);
  if (workerOs?.toLowerCase() === 'windows') {
    return jobRoot.toLowerCase() === targetRoot.toLowerCase();
  }
  return jobRoot === targetRoot;
}

function workspacePathUnderRoot(absolutePath: string, workspaceRoot?: string | null) {
  if (!workspaceRoot) return null;
  const normalizedPath = normalizeWorkspacePath(absolutePath);
  const normalizedRoot = normalizeWorkspacePath(workspaceRoot);
  if (!normalizedRoot) return null;
  const pathKey = normalizedPath.toLowerCase();
  const rootKey = normalizedRoot.toLowerCase();
  if (pathKey === rootKey) return '.';
  if (!pathKey.startsWith(`${rootKey}/`)) return null;
  return normalizedPath.slice(normalizedRoot.length + 1);
}

function fileHrefToPath(href: string) {
  if (!/^file:\/\//i.test(href)) return null;
  try {
    const url = new URL(href);
    const pathname = decodeURIComponent(url.pathname);
    return pathname.replace(/^\/([A-Za-z]:\/)/, '$1');
  } catch {
    return null;
  }
}

function isExternalHref(href: string) {
  return /^(https?:|mailto:|tel:)/i.test(href) || href.startsWith('//');
}

function isAbsoluteWorkspacePath(path: string) {
  return /^[A-Za-z]:[\\/]/.test(path) || path.startsWith('/');
}

function isLikelyWorkspaceFile(path: string) {
  return /(?:^|\/)[^/]+\.[A-Za-z0-9][A-Za-z0-9._-]{0,15}$/.test(path);
}

function normalizeRelativeWorkspaceFilePath(path: string) {
  const normalized = normalizeWorkspacePath(path).replace(/^\.\//, '');
  if (!normalized || normalized === '.' || normalized.startsWith('../') || normalized.includes('/../')) return null;
  if (!isLikelyWorkspaceFile(normalized)) return null;
  return normalized;
}

function workspaceFilePathFromLink(href: string, workspaceRoot?: string | null) {
  const rawHref = stripLinkPathDecorations(href);
  if (!rawHref || rawHref.startsWith('#') || isExternalHref(rawHref)) return null;
  const filePath = fileHrefToPath(rawHref);
  const candidate = filePath ?? rawHref;
  if (isAbsoluteWorkspacePath(candidate)) {
    const relativePath = workspacePathUnderRoot(candidate, workspaceRoot);
    return relativePath ? normalizeRelativeWorkspaceFilePath(relativePath) : null;
  }
  if (/^[A-Za-z][A-Za-z0-9+.-]*:/i.test(candidate)) return null;
  return normalizeRelativeWorkspaceFilePath(candidate);
}

const TimelineText = memo(function TimelineText({
  text,
  allowRenderPreview = false,
  deferActions = false,
  onOpenWorkspaceFile,
  onReadWithAssistant,
  messageSeq,
  onReadMessage,
}: {
  text?: string | null;
  allowRenderPreview?: boolean;
  deferActions?: boolean;
  onOpenWorkspaceFile?: (href: string) => boolean;
  onReadWithAssistant?: () => void;
  messageSeq?: number;
  onReadMessage?: (seq: number, text: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState(false);
  const [viewerOpen, setViewerOpen] = useState(false);
  const { value, wasTruncated } = timelineTextState(text);
  const shouldCollapse = value.length > 640 || hasMoreThanEightNewlines(value);
  const displayText = shouldCollapse && !expanded ? `${value.slice(0, 640)}…` : value;
  const hasText = Boolean(value.trim());
  const inlineMarkdown = useMemo(() => allowRenderPreview && value.length <= 1200 && (/(^|\n)\s*(#{1,6}\s|[-*] |```|\|.+?\|)/m.test(value) || /\*\*[^*\n]+\*\*|`[^`\n]+`/.test(value)) ? renderInlineMarkdown(value) : '', [allowRenderPreview, value]);
  const detectedKind = useMemo(
    () => (viewerOpen && allowRenderPreview ? detectMessageRenderKind(value) : 'plain'),
    [allowRenderPreview, value, viewerOpen],
  );
  const [viewerMode, setViewerMode] = useState<'plain' | 'markdown' | 'html' | 'runtime'>('plain');
  const canRenderMarkdown = viewerOpen && allowRenderPreview && detectedKind !== 'plain';
  const canRenderHtml = viewerOpen && allowRenderPreview && detectedKind === 'html';
  const shouldRenderMarkdownPreview = viewerOpen && viewerMode === 'markdown' && canRenderMarkdown;
  const shouldRenderHtmlPreview = viewerOpen && viewerMode === 'html' && canRenderHtml;
  const shouldRenderRuntimePreview = viewerOpen && viewerMode === 'runtime' && canRenderHtml;
  const markdownPreview = useMemo(
    () => (shouldRenderMarkdownPreview ? renderMarkdownPreview(value) : ''),
    [shouldRenderMarkdownPreview, value],
  );
  const htmlPreview = useMemo(
    () => (shouldRenderHtmlPreview ? buildSandboxedSrcDoc(sanitizeHtmlPreview(value)) : ''),
    [shouldRenderHtmlPreview, value],
  );
  const runtimeHtmlPreview = useMemo(
    () => (shouldRenderRuntimePreview ? buildSandboxedSrcDoc(sanitizeRunnableHtml(value), { allowScripts: true }) : ''),
    [shouldRenderRuntimePreview, value],
  );
  useEffect(() => {
    setViewerMode(viewerOpen ? preferredPreviewMode(detectedKind) : 'plain');
  }, [detectedKind, viewerOpen]);
  const copyText = async () => {
    if (!hasText) return;
    if (await writeTextToClipboard(value)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    }
  };
  const handleMarkdownPreviewClick = (event: ReactMouseEvent<HTMLDivElement>) => {
    if (!onOpenWorkspaceFile) return;
    const target = event.target instanceof Element ? event.target : null;
    const link = target?.closest('a');
    const href = link?.getAttribute('href') || link?.getAttribute('data-workspace-path') || '';
    if (!href || !onOpenWorkspaceFile(href)) return;
    event.preventDefault();
    event.stopPropagation();
    setViewerOpen(false);
  };
  const handleReadWithAssistant = onReadWithAssistant
    ? onReadWithAssistant
    : onReadMessage && typeof messageSeq === 'number' && hasText
      ? () => onReadMessage(messageSeq, value)
      : undefined;
  const viewer = viewerOpen ? (
    <div className="fulltext-backdrop" role="presentation">
      <section className="fulltext-dialog" role="dialog" aria-modal="true" aria-label="全文阅读">
        <header>
          <strong>全文阅读</strong>
          <button className="icon-button" type="button" aria-label="关闭全文阅读" onClick={() => setViewerOpen(false)}>
            <X size={18} />
          </button>
        </header>
        {wasTruncated && <span className="message-truncation-warning">内容已截断</span>}
        {allowRenderPreview && detectedKind !== 'plain' ? (
          <div className="viewer-tabs" role="tablist" aria-label="预览模式">
            <button
              type="button"
              role="tab"
              aria-selected={viewerMode === 'plain'}
              onClick={() => setViewerMode('plain')}
            >
              原文
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={viewerMode === 'markdown'}
              onClick={() => setViewerMode('markdown')}
            >
              Markdown
            </button>
            {canRenderHtml ? (
              <>
                <button
                  type="button"
                  role="tab"
                  aria-selected={viewerMode === 'html'}
                  onClick={() => setViewerMode('html')}
                >
                  HTML
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={viewerMode === 'runtime'}
                  onClick={() => setViewerMode('runtime')}
                >
                  运行
                </button>
              </>
            ) : null}
          </div>
        ) : null}
        {viewerMode === 'plain' ? <pre>{value || '暂无输出'}</pre> : null}
        {viewerMode === 'markdown' ? (
          <div
            className="rich-preview"
            onClick={handleMarkdownPreviewClick}
            dangerouslySetInnerHTML={{ __html: markdownPreview || '<p>暂无输出</p>' }}
          />
        ) : null}
        {viewerMode === 'html' && canRenderHtml ? (
          <iframe className="html-preview-frame" sandbox="" srcDoc={htmlPreview} title="HTML 预览" />
        ) : null}
        {viewerMode === 'runtime' && canRenderHtml ? (
          <>
            <p className="preview-runtime-note">运行模式仅在沙箱 iframe 中执行脚本，不会接触 AgentHub 主界面。</p>
            <iframe
              className="html-preview-frame runtime"
              sandbox="allow-scripts"
              srcDoc={runtimeHtmlPreview}
              title="HTML 运行"
            />
          </>
        ) : null}
        <footer>
          {handleReadWithAssistant ? <button className="message-action-button" type="button" onClick={() => { setViewerOpen(false); handleReadWithAssistant(); }}><Bot size={13} />与管家一起读</button> : null}
          <button className="message-action-button" type="button" onClick={copyText}>
            <Copy size={13} />
            {copied ? '已复制' : '复制全文'}
          </button>
        </footer>
      </section>
    </div>
  ) : null;

  return (
    <div className="message-text">
      {inlineMarkdown ? <div className="rich-preview inline-markdown" onClick={handleMarkdownPreviewClick} dangerouslySetInnerHTML={{ __html: inlineMarkdown }} /> : <p>{displayText || '暂无输出'}</p>}
      {wasTruncated && <span className="message-truncation-warning">内容已截断</span>}
      {hasText && !deferActions && (
        <div className="message-actions" aria-label="消息操作">
          {handleReadWithAssistant ? (
            <button className="message-action-button" type="button" onClick={handleReadWithAssistant}>
              <svg aria-hidden="true" width={13} height={13} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"><path d="M12 8V4H8" /><rect width="16" height="12" x="4" y="8" rx="2" /><path d="M2 14h2" /><path d="M20 14h2" /><path d="M15 13v2" /><path d="M9 13v2" /></svg>
              <span className="message-action-label">与管家一起读</span>
            </button>
          ) : null}
          {shouldCollapse && !inlineMarkdown && (
            <button
              className="message-action-button"
              type="button"
              aria-label={expanded ? '收起全文' : '展开全文'}
              title={expanded ? '收起全文' : '展开全文'}
              onClick={() => setExpanded((current) => !current)}
            >
              {expanded ? (
                <svg aria-hidden="true" width={13} height={13} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"><polyline points="4 14 10 14 10 20" /><polyline points="20 10 14 10 14 4" /><line x1="14" x2="21" y1="10" y2="3" /><line x1="3" x2="10" y1="21" y2="14" /></svg>
              ) : (
                <svg aria-hidden="true" width={13} height={13} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"><polyline points="15 3 21 3 21 9" /><polyline points="9 21 3 21 3 15" /><line x1="21" x2="14" y1="3" y2="10" /><line x1="3" x2="10" y1="21" y2="14" /></svg>
              )}
              <span className="message-action-label">{expanded ? '收起' : '展开全文'}</span>
            </button>
          )}
          <button
            className="message-action-button"
            type="button"
            aria-label={copied ? '已复制全文' : '复制全文'}
            title={copied ? '已复制全文' : '复制全文'}
            onClick={copyText}
          >
            <svg aria-hidden="true" width={13} height={13} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"><rect width="14" height="14" x="8" y="8" rx="2" ry="2" /><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2" /></svg>
            <span className="message-action-label">{copied ? '已复制' : '复制全文'}</span>
          </button>
          <button
            className="message-action-button"
            type="button"
            aria-label="全文阅读"
            title="全文阅读"
            onClick={() => setViewerOpen(true)}
          >
            <svg aria-hidden="true" width={13} height={13} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"><polyline points="15 3 21 3 21 9" /><polyline points="9 21 3 21 3 15" /><line x1="21" x2="14" y1="3" y2="10" /><line x1="3" x2="10" y1="21" y2="14" /></svg>
            <span className="message-action-label">全文阅读</span>
          </button>
        </div>
      )}
      {viewer && createPortal(viewer, document.body)}
    </div>
  );
});

function QuestionAnswerForm({
  questions,
  onSubmit,
  onDeny,
  compact = false,
}: {
  questions: PermissionQuestion[];
  onSubmit: (response: Record<string, unknown>) => void;
  onDeny?: () => void;
  compact?: boolean;
}) {
  const [selectedAnswers, setSelectedAnswers] = useState<Record<string, PermissionChoice>>({});
  const [freeformText, setFreeformText] = useState<Record<string, string>>({});
  const canSubmit = questions.every((question) => {
    const answer = selectedAnswers[question.id];
    if (!answer) return false;
    return !answer.freeform || Boolean(freeformText[question.id]?.trim());
  });
  const submitAnswers = () => {
    if (!canSubmit) return;
    onSubmit({
      answers: Object.fromEntries(
        questions.map((question) => {
          const answer = selectedAnswers[question.id] as PermissionChoice;
          const text = freeformText[question.id]?.trim() ?? '';
          const label = answer.freeform && text ? `其他：${text}` : answer.label;
          return [
            question.id,
            {
              choice: answer.id,
              label,
              ...(answer.freeform && text ? { text } : {}),
            },
          ];
        }),
      ),
    });
  };

  return (
    <div className="permission-question-stack">
      {questions.map((question) => {
        const selectedAnswer = selectedAnswers[question.id];
        const title = question.header || question.question || question.id;
        return (
          <section className="permission-question" key={question.id}>
            <strong>{title}</strong>
            {question.question && <p>{question.question}</p>}
            <div className="question-options">
              {question.options.map((choice) => {
                const selected = selectedAnswer?.id === choice.id;
                return (
                  <button
                    key={choice.id}
                    type="button"
                    className={selected ? 'selected' : ''}
                    aria-pressed={selected}
                    aria-label={choice.label}
                    onClick={() => setSelectedAnswers((current) => ({ ...current, [question.id]: choice }))}
                  >
                    <span>{choice.label}</span>
                    {choice.description && <small>{choice.description}</small>}
                  </button>
                );
              })}
            </div>
            {selectedAnswer?.freeform && (
              <input
                className="question-freeform-input"
                aria-label={`${title} 的其他内容`}
                value={freeformText[question.id] ?? ''}
                onChange={(event) => setFreeformText((current) => ({ ...current, [question.id]: event.target.value }))}
                placeholder="输入你的其他选择"
              />
            )}
          </section>
        );
      })}
      <div className="permission-actions">
        {onDeny && !compact && (
          <button type="button" onClick={onDeny}>
            暂不处理
          </button>
        )}
        <button className="primary" type="button" disabled={!canSubmit} onClick={submitAnswers}>
          提交选择
        </button>
      </div>
    </div>
  );
}

function RequestUserInputTimeline({
  questions,
  permission,
  onPermission,
}: {
  questions: PermissionQuestion[];
  permission?: AgentPermission;
  onPermission?: (
    permissionId: string,
    action: PermissionAction,
    response?: Record<string, unknown>,
  ) => Promise<void>;
}) {
  if (permission && onPermission) {
    return (
      <QuestionAnswerForm
        questions={questions}
        compact
        onSubmit={(response) => void onPermission(permission.permission_id, 'answer', response)}
      />
    );
  }
  return (
    <div className="request-input-preview">
      <p className="request-input-stale">
        这是历史记录，当前没有可处理交互。刷新后如果顶部仍没有选择卡片，说明该请求已经过期或 worker 尚未同步 active interaction。
      </p>
      {questions.map((question) => (
        <section className="permission-question" key={question.id}>
          <strong>{question.header || question.question || question.id}</strong>
          {question.question && <p>{question.question}</p>}
          <div className="request-input-options">
            {question.options.map((choice) => (
              <span key={choice.id}>
                <b>{choice.label}</b>
                {choice.description && <small>{choice.description}</small>}
              </span>
            ))}
          </div>
        </section>
      ))}
    </div>
  );
}

function failureSummary(text?: string | null) {
  const raw = String(text ?? '');
  const value = compactText(raw, 220);
  const lower = raw.toLowerCase();
  if (!value) return '执行失败，展开查看细节';
  if (value.includes("ran out of room in the model's context window") || value.includes('上下文已满')) {
    return '该 Codex 会话上下文已满，需要新开会话或压缩历史后再继续';
  }
  if (raw.includes('INSUFFICIENT_BALANCE') || raw.includes('账户余额不足')) {
    return 'Codex API 余额不足：请充值或切换可用 provider/key 后重试';
  }
  if (lower.includes('invalid_api_key') || lower.includes('incorrect api key')) {
    return 'Codex API Key 无效：请重新登录或更新 OpenAI 兼容 API Key 后重试';
  }
  if (raw.includes('released to unblock queued input')) {
    return 'Worker 超时或失联，系统已释放后续排队输入';
  }
  if (/timed out after/i.test(raw) || /exited\s+(4294967295|-1):/i.test(raw)) {
    return '任务超时或被中断：Codex 已开始执行但没有完成，展开可看最后进度';
  }
  if (value.includes('stdout is not a terminal')) return 'CLI 需要非交互执行模式';
  if (value.includes('skip-git-repo-check')) return '工作目录不是 git 仓库，已加入兼容参数';
  if (value.includes('WinError 2')) return '本机找不到对应 CLI 命令';
  return value.replace(/^.+?exited \d+:\s*/i, '');
}

function jobResultSummary(text?: string | null) {
  const value = compactText(text, 260);
  if (!value) return '等待 worker 回写结果';
  if (/^executed:\s+codex\b/i.test(value) || value.includes('等待 transcript 同步')) {
    return '已送达 Codex，等待 transcript 同步';
  }
  if (/^executed:\s+[a-z0-9._:-]+\b/i.test(value)) {
    return '已送达后端 CLI，等待同步';
  }
  return value;
}

function durationLabel(seconds: number) {
  if (seconds >= 60 && seconds % 60 === 0) return `${seconds / 60} 分钟`;
  if (seconds >= 60) return `${Math.round(seconds / 60)} 分钟`;
  return `${seconds} 秒`;
}

function jobTimeoutSeconds(job: Job) {
  const raw = job.payload?.timeout_seconds;
  const value = typeof raw === 'number' ? raw : typeof raw === 'string' ? Number.parseInt(raw, 10) : NaN;
  return Number.isFinite(value) && value > 0 ? value : 3600;
}

function jobStatusHint(job: Job) {
  if (job.status === 'running') {
    return `运行中，超时上限 ${durationLabel(jobTimeoutSeconds(job))}；超过上限后系统会释放后续输入`;
  }
  if (job.status === 'queued') {
    if (typeof job.queue_reason_text === 'string' && job.queue_reason_text.trim()) {
      return job.queue_reason_text.trim();
    }
    if (job.payload?.defer_until_session_ready === true) {
      return '等待当前会话空闲后自动执行';
    }
    return '排队中：同一会话已有作业在运行，会在前一个作业结束或释放后执行';
  }
  if (job.status === 'cancelled') {
    return '这个输入作业已停止，不会继续投递到当前 session';
  }
  return '';
}

function notificationItemsFromState(permissions: AgentPermission[], jobs: Job[]): NotificationInboxItem[] {
  const permissionItems = permissions
    .filter((permission) => permission.status === 'pending')
    .map((permission) => ({
      id: `permission:${permission.permission_id}`,
      title: permission.title || permission.description || '审批待处理',
      body: permission.description || permission.kind || '需要你处理这个请求',
      createdAt: permission.created_at,
      sessionId: permission.session_id,
      permissionId: permission.permission_id,
    }));
  const failedJobItems = jobs
    .filter((job) => job.status === 'failed')
    .map((job) => ({
      id: `job:${job.job_id}`,
      title: `${job.kind} 失败`,
      body: job.error_text || '作业失败，点开查看对应会话',
      createdAt: job.updated_at ?? job.created_at,
      sessionId: job.target_session_id,
    }));
  return [...permissionItems, ...failedJobItems].sort((left, right) => {
    const leftTime = parseApiDate(left.createdAt)?.getTime() ?? 0;
    const rightTime = parseApiDate(right.createdAt)?.getTime() ?? 0;
    return rightTime - leftTime;
  });
}

function timelineLabel(item: AgentTimelineItem) {
  if (item.payload?.agenthub_job_status) return `你 · ${statusLabel(String(item.payload.agenthub_job_status))}`;
  if (item.item_type === 'user_message') return '你';
  if (item.item_type === 'assistant_message') return backendLabel(String(item.role ?? 'Agent'));
  if (item.item_type === 'tool_call') return '工具调用';
  if (item.item_type === 'goal') return '目标';
  if (item.item_type === 'error') return '错误';
  if (item.item_type === 'reasoning') return '推理';
  return '系统事件';
}

function notificationItemsFromRecords(records: NotificationRecord[] = []): NotificationInboxItem[] {
  return records
    .filter((record) => !['dismissed', 'superseded'].includes(record.status))
    .map((record) => ({
      id: record.notification_id,
      title: record.title,
      body: record.body,
      createdAt: record.created_at,
      sessionId: record.session_id,
      permissionId: record.source_type === 'permission' ? record.source_id : null,
      sourceType: record.source_type,
      sourceId: record.source_id,
      serverStatus: record.status,
    }))
    .sort((left, right) => {
      const leftTime = parseApiDate(left.createdAt)?.getTime() ?? 0;
      const rightTime = parseApiDate(right.createdAt)?.getTime() ?? 0;
      return rightTime - leftTime;
    });
}

function sameNotificationRecords(current: NotificationRecord[] | null, incoming: NotificationRecord[]): boolean {
  if (!current || current.length !== incoming.length) return false;
  for (let i = 0; i < current.length; i += 1) {
    const left = current[i];
    const right = incoming[i];
    if (
      left.notification_id !== right.notification_id
      || left.status !== right.status
      || left.read_at !== right.read_at
      || left.delivered_at !== right.delivered_at
      || left.title !== right.title
      || left.body !== right.body
      || left.session_id !== right.session_id
    ) {
      return false;
    }
  }
  return true;
}

function sameJobList(left: Job[], right: Job[]): boolean {
  if (left.length !== right.length) return false;
  const byId = new Map(left.map((job) => [job.job_id, job]));
  for (const job of right) {
    const existing = byId.get(job.job_id);
    if (!existing) return false;
    if (
      existing.status !== job.status
      || existing.updated_at !== job.updated_at
      || JSON.stringify(existing) !== JSON.stringify(job)
    ) {
      return false;
    }
  }
  return true;
}

export function mergeRevisionedSession(current: AgentSession, incoming: AgentSession): AgentSession {
  const merged = { ...current, ...incoming };
  const currentExecutionRevision = current.execution_status_seq;
  const incomingExecutionRevision = incoming.execution_status_seq;
  if (
    currentExecutionRevision !== undefined &&
    (incomingExecutionRevision === undefined || incomingExecutionRevision < currentExecutionRevision)
  ) {
    merged.status = current.status;
    merged.execution_status = current.execution_status;
    merged.execution_status_source = current.execution_status_source;
    merged.execution_status_seq = current.execution_status_seq;
    merged.execution_status_observed_at = current.execution_status_observed_at;
  }
  const currentAttentionRevision = current.attention_revision;
  const incomingAttentionRevision = incoming.attention_revision;
  if (
    currentAttentionRevision !== undefined &&
    (incomingAttentionRevision === undefined || incomingAttentionRevision < currentAttentionRevision)
  ) {
    merged.attention_status = current.attention_status;
    merged.attention_reason = current.attention_reason;
    merged.attention_revision = current.attention_revision;
    merged.attention_changed_at = current.attention_changed_at;
  }
  return merged;
}

function WorkbenchShell({
  tasks,
  selectedTaskId,
  taskDetail,
  locale,
  onSelectTask,
  onReviewTask,
}: {
  tasks: AgentTask[];
  selectedTaskId: string | null;
  taskDetail: TaskDetail | null;
  locale: LocaleCode;
  onSelectTask: (taskId: string) => void;
  onReviewTask: (action: TaskReviewAction, note?: string) => void;
}) {
  const [filter, setFilter] = useState<TaskInboxFilter>('all');
  const [taskQuery, setTaskQuery] = useState('');
  const [reviewNote, setReviewNote] = useState('');
  const [mobileDetailOpen, setMobileDetailOpen] = useState(false);
  const selectedTask = taskDetail?.task ?? tasks.find((task) => task.task_id === selectedTaskId) ?? tasks[0] ?? null;
  const ready = tasks.filter((task) => task.status === 'ready_to_review').length;
  const blocked = tasks.filter((task) => task.status === 'blocked' || task.status === 'needs_approval').length;
  const working = tasks.filter((task) => task.status === 'working' || task.status === 'queued').length;
  const filteredTasks = tasks.filter((task) => {
    if (!`${task.title} ${task.brief_markdown} ${task.workspace_root ?? ''}`.toLocaleLowerCase().includes(taskQuery.trim().toLocaleLowerCase())) return false;
    if (filter === 'ready') return task.status === 'ready_to_review';
    if (filter === 'blocked') return task.status === 'blocked' || task.status === 'needs_approval';
    if (filter === 'working') return task.status === 'working' || task.status === 'queued';
    return true;
  });
  const statusLabel = (status: string) => {
    const labels: Record<string, [string, string]> = {
      accepted: ['已验收', 'Accepted'],
      archived: ['已归档', 'Archived'],
      blocked: ['已阻塞', 'Blocked'],
      draft: ['草稿', 'Draft'],
      failed: ['失败', 'Failed'],
      needs_approval: ['等待审批', 'Needs approval'],
      queued: ['排队中', 'Queued'],
      ready_to_review: ['待验收', 'Ready to review'],
      rejected: ['已拒绝', 'Rejected'],
      working: ['执行中', 'Working'],
    };
    const label = labels[status];
    return label ? pickLocale(locale, label[0], label[1]) : status;
  };
  const filters: Array<{ key: TaskInboxFilter; label: string; count: number }> = [
    { key: 'ready', label: pickLocale(locale, '待验收', 'Review'), count: ready },
    { key: 'blocked', label: pickLocale(locale, '已阻塞', 'Blocked'), count: blocked },
    { key: 'working', label: pickLocale(locale, '执行中', 'Working'), count: working },
    { key: 'all', label: pickLocale(locale, '全部任务', 'All tasks'), count: tasks.length },
  ];
  const submitReview = (action: TaskReviewAction) => {
    onReviewTask(action, action === 'request_changes' ? reviewNote.trim() : '');
    if (action === 'request_changes') setReviewNote('');
  };
  return (
    <section className={`workbench-layout ${mobileDetailOpen ? 'mobile-task-detail-open' : ''}`} aria-label="Agent Workbench">
      <aside className="task-inbox">
        <div className="task-inbox-head">
          <div>
            <span className="task-eyebrow">Workbench</span>
            <h1>{pickLocale(locale, '任务收件箱', 'Task Inbox')}</h1>
          </div>
        </div>
        <div className="task-status-stack" aria-label="Task status summary">
          {filters.map((item) => (
            <button
              key={item.key}
              type="button"
              className={filter === item.key ? 'selected' : ''}
              aria-pressed={filter === item.key}
              onClick={() => {
                setFilter(item.key);
                setMobileDetailOpen(false);
              }}
            >
              <span>{item.label}</span>
              <strong>{item.count}</strong>
            </button>
          ))}
        </div>
      </aside>
      <section className="task-list" aria-label="Tasks">
        <label className="runtime-search task-search"><Search size={15} /><input aria-label={pickLocale(locale, '搜索任务', 'Search tasks')} value={taskQuery} onChange={event => setTaskQuery(event.target.value)} placeholder={pickLocale(locale, '搜索任务', 'Search tasks')} />{taskQuery ? <button type="button" aria-label={pickLocale(locale, '清除任务搜索', 'Clear task search')} onClick={() => setTaskQuery('')}><X size={14} /></button> : null}</label>
        <div className="task-list-head">
          <div>
            <strong>{filters.find((item) => item.key === filter)?.label}</strong>
            <span>{filteredTasks.length}</span>
          </div>
        </div>
        {filteredTasks.length === 0 ? (
          <div className="task-empty-state">
            <FileText size={22} />
            <strong>{pickLocale(locale, '这里暂时没有任务', 'No tasks here yet')}</strong>
            <span>{pickLocale(locale, '新建任务，或切换左侧状态查看。', 'Create a task or choose another status.')}</span>
          </div>
        ) : null}
        {filteredTasks.map((task) => (
          <button
            key={task.task_id}
            type="button"
            className={`task-row ${task.task_id === selectedTask?.task_id ? 'selected' : ''}`}
            onClick={() => {
              onSelectTask(task.task_id);
              setMobileDetailOpen(true);
            }}
          >
            <span className={`task-status-dot ${statusClass(task.status)}`} aria-hidden="true" />
            <span className="task-row-copy">
              <strong>{task.title}</strong>
              <small>{task.brief_markdown || pickLocale(locale, '暂无任务说明', 'No task brief')}</small>
              <span className="task-row-meta">
                {backendLabel(task.backend ?? 'agent')} · {statusLabel(task.status)} · {formatRelativeTime(locale, task.updated_at)}
              </span>
            </span>
            <ChevronDown size={16} className="task-row-chevron" aria-hidden="true" />
          </button>
        ))}
      </section>
      <section className="task-detail" aria-label="Task Detail">
        {selectedTask ? (
          <>
            <header className="task-detail-head">
              <button
                type="button"
                className="task-mobile-back"
                aria-label={pickLocale(locale, '返回任务列表', 'Back to task list')}
                onClick={() => setMobileDetailOpen(false)}
              >
                <ArrowLeft size={17} />
                {pickLocale(locale, '返回任务列表', 'Tasks')}
              </button>
              <div>
                <span className="task-eyebrow">
                  {backendLabel(selectedTask.backend ?? 'Agent')} · {selectedTask.target_worker_id ?? pickLocale(locale, '未指定节点', 'No worker')}
                </span>
                <h2>{selectedTask.title}</h2>
                <p>{selectedTask.workspace_root ?? pickLocale(locale, '未指定工作区', 'No workspace')}</p>
              </div>
              <span className={`state-pill ${statusClass(selectedTask.status)}`}>{statusLabel(selectedTask.status)}</span>
            </header>
            <section className="task-detail-section">
              <h3>{pickLocale(locale, '任务说明', 'Brief')}</h3>
              <div className="rich-preview" dangerouslySetInnerHTML={{ __html: renderMarkdownPreview(selectedTask.brief_markdown) }} />
            </section>
            {selectedTask.success_criteria_markdown ? (
              <section className="task-detail-section">
                <h3>{pickLocale(locale, '验收标准', 'Success criteria')}</h3>
                <div className="rich-preview" dangerouslySetInnerHTML={{ __html: renderMarkdownPreview(selectedTask.success_criteria_markdown) }} />
              </section>
            ) : null}
            <section className="task-detail-section">
              <div className="task-section-heading">
                <h3>{pickLocale(locale, '交付物', 'Artifacts')}</h3>
                <span>{taskDetail?.artifacts.length ?? selectedTask.artifact_count}</span>
              </div>
              {taskDetail?.artifacts.length ? (
                taskDetail.artifacts.map((artifact) => (
                  <article key={artifact.artifact_id} className="artifact-card">
                    <div className="artifact-card-head">
                      <FileText size={16} />
                      <strong>{artifact.title}</strong>
                    </div>
                    <small>{artifact.kind} · v{artifact.version}</small>
                    {artifact.content_markdown ? (
                      <div className="rich-preview" dangerouslySetInnerHTML={{ __html: renderMarkdownPreview(artifact.content_markdown) }} />
                    ) : null}
                  </article>
                ))
              ) : (
                <p className="empty">{pickLocale(locale, 'Agent 完成任务后，交付物会显示在这里。', 'Artifacts will appear when the agent finishes.')}</p>
              )}
            </section>
            <div className="task-review-panel">
              {selectedTask.status === 'ready_to_review' ? (
                <label className="task-review-note">
                  {pickLocale(locale, '返工说明', 'Change request')}
                  <textarea
                    aria-label={pickLocale(locale, '返工说明', 'Change request')}
                    placeholder={pickLocale(locale, '说明需要修改的内容…', 'Describe what needs to change…')}
                    value={reviewNote}
                    onChange={(event) => setReviewNote(event.target.value)}
                  />
                </label>
              ) : null}
              <div className="task-review-actions" role="group" aria-label="Task review actions">
                {selectedTask.status === 'ready_to_review' ? (
                  <>
                    <button type="button" className="task-action-primary" onClick={() => submitReview('accept')}>
                      <Check size={16} />
                      {pickLocale(locale, '验收通过', 'Accept')}
                    </button>
                    <button type="button" disabled={!reviewNote.trim()} onClick={() => submitReview('request_changes')}>
                      <RotateCcw size={16} />
                      {pickLocale(locale, '要求修改', 'Request changes')}
                    </button>
                  </>
                ) : null}
                {selectedTask.status === 'archived' ? (
                  <button type="button" onClick={() => submitReview('restore')}>
                    <RotateCcw size={16} />
                    {pickLocale(locale, '恢复任务', 'Restore')}
                  </button>
                ) : (
                  <button type="button" onClick={() => submitReview('archive')}>
                    <Archive size={16} />
                    {pickLocale(locale, '归档', 'Archive')}
                  </button>
                )}
              </div>
            </div>
          </>
        ) : (
          <div className="task-detail-empty">
            <FileText size={26} />
            <strong>{pickLocale(locale, '选择一个任务查看详情', 'Select a task to inspect')}</strong>
          </div>
        )}
      </section>
    </section>
  );
}

function App() {
  const [accessView, setAccessView] = useState({ generation: 0, blocked: false });
  const onAccessLoss = useCallback(() => {
    stopNativeNotificationService();
    clearAgentHubSessionStorage();
    setAuthenticatedUser(null);
    try {
      const currentHistory = window.history.state;
      if (currentHistory && typeof currentHistory === 'object' && 'selectedId' in currentHistory) {
        window.history.replaceState({ ...currentHistory, selectedId: null }, '');
      }
    } catch {
      // History state replacement is best-effort.
    }
    // Discard every private controller, including previews and file contents.
    // Repeated denial must not cause an automatic authentication loop.
    setAccessView((current) => ({ generation: current.generation + 1, blocked: current.generation > 0 }));
  }, []);
  if (accessView.blocked) {
    const locale = initialLocale();
    return (
      <main className="center-shell text-ink bg-paper">
        <section className="login-panel" aria-live="polite">
          <div className="brand-row">
            <AgentHubBrandMark size={24} />
            <span>AgentHub</span>
          </div>
          <div className="login-welcome">
            <h2>{pickLocale(locale, '工作区视图已刷新', 'Workspace access updated')}</h2>
            <p role="alert">
              {pickLocale(
                locale,
                '访问权限已变化，已关闭原有内容。请重新加载当前可访问的工作区。',
                'Access has changed and previous content has been closed. Reload your available workspace.',
              )}
            </p>
          </div>
          <button type="button" onClick={() => setAccessView({ generation: 0, blocked: false })}>
            {pickLocale(locale, '重新加载', 'Reload')}
          </button>
        </section>
      </main>
    );
  }
  return <AppSession key={accessView.generation} onAccessLoss={onAccessLoss} />;
}

function AppSession({ onAccessLoss }: { onAccessLoss: () => void }) {
  useDialogFocus();
  const isIslandView = new URLSearchParams(window.location.search).get('view') === 'island';
  const [loadState, setLoadState] = useState<LoadState>('loading');
  useLayoutEffect(() => {
    if (loadState === 'ready') return subscribeAccessLoss(onAccessLoss);
  }, [loadState, onAccessLoss]);
  const [user, setUser] = useState<User | null>(null);
  const [activeSpace, setActiveSpace] = useState<SpaceSummary | null>(null);
  const [externalConnectionsOpen, setExternalConnectionsOpen] = useState(false);
  const [openAgentModalOpen, setOpenAgentModalOpen] = useState(false);
  const [privacySettingsOpen, setPrivacySettingsOpen] = useState(false);
  const [organizationOpen, setOrganizationOpen] = useState(false);
  const [assistantWorkRequest, setAssistantWorkRequest] = useState<AssistantWorkScope | null>(null);
  useEffect(() => { setAssistantWorkRequest(null); }, [user?.id, activeSpace?.space_id]);
  const [csrfToken, setCsrfToken] = useState('');
  const oauthResumeStarted = useRef(false);
  useEffect(() => {
    if (oauthResumeStarted.current || !user?.id || !csrfToken || !['ready', 'spaces'].includes(loadState)) return;
    const target = oauthAuthorizationResume(window.location.search, window.location.origin);
    if (target) { oauthResumeStarted.current = true; window.location.assign(target); }
  }, [user?.id, csrfToken, loadState]);
  const [availableSpaces, setAvailableSpaces] = useState<SpaceSummary[] | undefined>();
  const [authError, setAuthError] = useState('');
  const [signingIn, setSigningIn] = useState(false);
  const [appMode, updateAppMode] = useState<AppMode>(() => initialAppMode());
  const [workOsBusy, setWorkOsBusy] = useState(false);
  const workOsBusyRef = useRef(false);
  workOsBusyRef.current = workOsBusy;
  const setAppMode = useCallback((mode: AppMode) => {
    if (!workOsBusyRef.current) updateAppMode(mode);
  }, []);
  const hadStoredAppModeRef = useRef(hasStoredAppMode());
  const [mobileModeMenuOpen, setMobileModeMenuOpen] = useState(false);
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [sessionHandoffOpen, setSessionHandoffOpen] = useState(false);
  const [assistantWorkTarget, setAssistantWorkTarget] = useState<string | null>(null);
  const [assistantVisited, setAssistantVisited] = useState(false);
  const [assistantReading, setAssistantReading] = useState<ReadingContext | null>(null);
  const openAssistant = (reading?: ReadingContext) => {
    if (reading) setAssistantReading(reading);
    setAssistantVisited(true); setAssistantOpen(true); setMobileModeMenuOpen(false);
  };
  const [sessions, setSessions] = useState<AgentSession[]>([]);
  const [tasks, setTasks] = useState<AgentTask[]>([]);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [taskDetail, setTaskDetail] = useState<TaskDetail | null>(null);
  const [taskComposerOpen, setTaskComposerOpen] = useState(false);
  const [taskDraft, setTaskDraft] = useState({
    title: '',
    brief_markdown: '',
    success_criteria_markdown: '',
    target_worker_id: '',
    backend: 'codex',
    workspace_root: '',
    template_key: 'implement_feature' as TaskTemplateKey,
    authority_preset: 'feature' as TaskAuthorityPreset,
    relevant_paths: '',
  });
  const [workers, setWorkers] = useState<Worker[]>([]);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [events, setEvents] = useState<Event[]>([]);
  const [schedules, setSchedules] = useState<Schedule[]>([]);
  const [providers, setProviders] = useState<ProviderSnapshot[]>([]);
  const [permissions, setPermissions] = useState<AgentPermission[]>([]);
  const [secrets, setSecrets] = useState<AgentSecret[]>([]);
  const [timelineBySession, setTimelineBySession] = useState<Record<string, AgentTimelineItem[]>>({});
  const [timelineHasOlder, setTimelineHasOlder] = useState<Record<string, boolean>>({});
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [composerAttachments, setComposerAttachments] = useState<ReplyAttachment[]>([]);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [noticeState, setNoticeState] = useState({ text: '', seq: 0 });
  const notice = noticeState.text;
  const noticeSeq = noticeState.seq;
  const setNotice = useCallback((next: SetStateAction<string>) => {
    setNoticeState((prev) => {
      const resolved = typeof next === 'function' ? next(prev.text) : next;
      if (resolved === '' && prev.text === '') return prev;
      return { text: resolved, seq: prev.seq + 1 };
    });
  }, []);
  const [query, setQuery] = useState('');
  const [providerFilter, setProviderFilter] = useState<ProviderFilter>('all');
  const [sessionHierarchyFilter, setSessionHierarchyFilter] = useState<SessionHierarchyFilter>('primary');
  const [subagentTopologyOpen, setSubagentTopologyOpen] = useState(true);
  const [subagentOverrideUnlocked, setSubagentOverrideUnlocked] = useState(false);
  const [subagentBubbleApprovals, setSubagentBubbleApprovals] = useState<
    Record<string, { expiresAt: number; remainingTurns: number | null }>
  >({});
  const [approvingSubagentId, setApprovingSubagentId] = useState<string | null>(null);
  const [sessionFiltersOpen, setSessionFiltersOpen] = useState(false);
  const [inspectorMode, setInspectorMode] = useState<InspectorMode>('overview');
  const [sessionArchiveView, setSessionArchiveView] = useState<SessionArchiveView>('active');
  const [sessionSelectionMode, setSessionSelectionMode] = useState(false);
  const [selectedSessionIds, setSelectedSessionIds] = useState<Set<string>>(() => new Set());
  const [revealedSessionActionId, setRevealedSessionActionId] = useState<string | null>(null);
  const [timelineFilter, setTimelineFilter] = useState<TimelineFilter>('focus');
  const [replyMode, setReplyMode] = useState<ReplyMode>('direct');
  const [isFastModePending, setIsFastModePending] = useState(false);
  const [mobilePane, setMobilePane] = useState<MobilePane>('sessions');
  const [mobileSessionActionsOpen, setMobileSessionActionsOpen] = useState(false);
  const [statusDetailsOpen, setStatusDetailsOpen] = useState(false);
  const [remoteAssistTarget, setRemoteAssistTarget] = useState<{
    workerId?: string | null;
    linkedSessionId?: string | null;
    linkedSessionTitle?: string | null;
  } | null>(null);
  const openRemoteAssist = (target: { workerId?: string | null; linkedSessionId?: string | null; linkedSessionTitle?: string | null } = {}) => {
    setRemoteAssistTarget(target);
    setMobileModeMenuOpen(false);
    setMobileSessionActionsOpen(false);
  };
  const handleComposerAttachmentsChange = useCallback((nextAttachments: ReplyAttachment[]) => {
    setComposerAttachments((prev) => (prev.length === 0 && nextAttachments.length === 0 ? prev : nextAttachments));
  }, []);
  const [fileWorkerId, setFileWorkerId] = useState('');
  const [fileWorkspaceRoot, setFileWorkspaceRoot] = useState('');
  const [fileWorkspaceView, setFileWorkspaceView] = useState<WorkspaceView>('explorer');
  const [workspaceJobs, setWorkspaceJobs] = useState<Job[]>([]);
  const [fileEditor, setFileEditor] = useState<FileEditorState | null>(null);
  const [isSavingFileEditor, setIsSavingFileEditor] = useState(false);
  const [showScrollToBottom, setShowScrollToBottom] = useState(false);
  const [isTranscriptScrolled, setIsTranscriptScrolled] = useState(false);
  const { theme: themeMode, preference: themePreference, setPreference: setThemePreference, adoptAccountTheme } = useAppearance();
  const [locale, setLocale] = useState<LocaleCode>(() => initialLocale());
  const [settings, setSettings] = useState<AgentHubSettings>(() => defaultSettings());
  const [voiceInputMode, setVoiceInputMode] = useState<VoiceInputMode>(() => initialVoiceInputMode());
  const [voiceInteractionMode, setVoiceInteractionMode] = useState<VoiceInteractionMode>(() => initialVoiceInteractionMode());
  const [lastSyncedAt, setLastSyncedAt] = useState('');
  const lastSyncedAtStateUpdatedRef = useRef(0);
  const statusDetailsOpenRef = useRef(false);
  statusDetailsOpenRef.current = statusDetailsOpen;
  const [notificationPermission, setNotificationPermission] = useState<NotificationState>(() => notificationState());
  const [nativeVersion] = useState<NativeAppVersion | null>(() => nativeAppVersion());
  const [apkUpdates, setApkUpdates] = useState<ApkUpdateStates>({
    webview: { status: 'idle' },
    native: { status: 'idle' },
  });
  const [notificationInboxOpen, setNotificationInboxOpen] = useState(false);
  const [readNotificationIds, setReadNotificationIds] = useState<Set<string>>(() => readStoredNotificationIds());
  const [serverNotifications, setServerNotifications] = useState<NotificationRecord[] | null>(null);
  const [dismissedPermissionToastIds, setDismissedPermissionToastIds] = useState<Set<string>>(() => new Set());
  const [focusedPermissionId, setFocusedPermissionId] = useState<string | null>(null);
  const [titleDraft, setTitleDraft] = useState('');
  const [isTitleDirty, setIsTitleDirty] = useState(false);
  const [controlsDraft, setControlsDraft] = useState<ControlsDraft>(emptyControls);
  const [isControlsDirty, setIsControlsDirty] = useState(false);
  const controlsDirtyRef = useRef(false);
  const [workerRuntimeDraft, setWorkerRuntimeDraft] = useState<WorkerRuntimeSettingsDraft>(emptyWorkerRuntimeDraft);
  const [isWorkerRuntimeDirty, setIsWorkerRuntimeDirty] = useState(false);
  const workerRuntimeDirtyRef = useRef(false);
  const [launchMode, setLaunchMode] = useState<LaunchMode>('none');
  const [launchDraft, setLaunchDraft] = useState<SessionLaunchDraft>(() => emptyLaunchDraft());
  const [workerInstallOpen, setWorkerInstallOpen] = useState(false);
  const [workerInstallDraft, setWorkerInstallDraft] = useState<WorkerInstallDraft>(() =>
    normalizeWorkerInstallDraft(window.location.origin, []),
  );
  const [workerEnrollment, setWorkerEnrollment] = useState<WorkerEnrollmentCreated | null>(null);
  const [inviteOpen, setInviteOpen] = useState(false);
  const [inviteDraft, setInviteDraft] = useState<InviteDraft>(emptyInviteDraft);
  const [createdInvite, setCreatedInvite] = useState<InviteCreated | null>(null);
  const selectedIdRef = useRef<string | null>(null);
  const selectedTaskIdRef = useRef<string | null>(null);
  const sessionsRef = useRef<AgentSession[]>([]);
  const attentionSeenRequestsRef = useRef<Set<string>>(new Set());
  const timelineBySessionRef = useRef<Record<string, AgentTimelineItem[]>>({});
  const hydratedDraftSessionIdRef = useRef<string | null>(null);
  const hydratedWorkerRuntimeIdRef = useRef<string | null>(null);
  const mobilePaneRef = useRef<MobilePane>('sessions');
  const fileWorkspaceViewRef = useRef<WorkspaceView>('explorer');
  const notificationInboxOpenRef = useRef(false);
  const launchModeRef = useRef<LaunchMode>('none');
  const workerInstallOpenRef = useRef(false);
  const applyingMobileHistoryRef = useRef(false);
  const mobileHistoryDepthRef = useRef(0);
  const timelineLoadingRef = useRef<Set<string>>(new Set());
  const deliveredNotificationIdsRef = useRef<Set<string>>(readStoredDeliveredNotificationIds());
  const claimingServerNotificationIdsRef = useRef<Set<string>>(new Set());
  const needsReplyNotificationsPrimed = useRef(false);
  const replyComposerRef = useRef<ReplyComposerHandle>(null);
  const islandComposerRef = useRef<ReplyComposerHandle>(null);
  const syncScopePrefix = `${typeof window !== 'undefined' ? window.location.origin : ''}|${user?.id ?? ''}|${activeSpace?.space_id ?? ''}`;
  const syncScopePrefixRef = useRef(syncScopePrefix);
  syncScopePrefixRef.current = syncScopePrefix;
  const sessionArchiveViewRef = useRef<SessionArchiveView>(sessionArchiveView);
  sessionArchiveViewRef.current = sessionArchiveView;
  const inboxCursorByScopeRef = useRef<Record<string, string>>({});
  const inboxInFlightByScopeRef = useRef<Record<string, Promise<InboxSyncPayload>>>({});
  const checkedAuthorizedByScopeRef = useRef<Record<string, Set<string>>>({});
  const [authSessionEpoch, setAuthSessionEpoch] = useState(0);
  const [streamBaselineReady, setStreamBaselineReady] = useState(false);
  const [streamAnchorCursor, setStreamAnchorCursor] = useState('');
  const streamAnchorCursorRef = useRef('');
  const aclTokenByScopeRef = useRef<Record<string, string>>({});
  const provenAuthorizedByScopeRef = useRef<Record<string, Set<string>>>({});
  const pendingWarmAuthSetBuilderRef = useRef<Record<string, () => Set<string>>>({});
  const inboxBootstrappedByScopeRef = useRef<Record<string, boolean>>({});
  const forceFullAclOnNextSyncRef = useRef(false);
  const inboxUnsupportedByScopeRef = useRef<Record<string, boolean>>({});
  const streamBaselineSeededPrefixRef = useRef('');
  const cacheReaderRef = useRef<CacheReaderRegistrationHandle | null>(null);
  const cachePolicyRef = useRef<PolicyDecisionKind>('memory_noop');
  const activeSourceOwnerRef = useRef<SourceOwnerV2 | null>(null);
  const activeContinuityTokenRef = useRef('');
  const boundSessionTagRef = useRef<string | null>(null);
  const sealedTimelineDigestBySessionRef = useRef<Record<string, string>>({});
  const coldCacheSeedInFlightRef = useRef<Promise<void> | null>(null);

  const getOrCreateCacheReader = useCallback(() => {
    if (!cacheReaderRef.current) {
      cacheReaderRef.current = new CacheReaderRegistrationHandle();
    }
    return cacheReaderRef.current;
  }, []);

  const prevSyncScopePrefixRef = useRef(syncScopePrefix);
  if (prevSyncScopePrefixRef.current !== syncScopePrefix) {
    prevSyncScopePrefixRef.current = syncScopePrefix;
    const validKeyPrefix = `${syncScopePrefix}|`;
    for (const store of [
      inboxCursorByScopeRef.current,
      inboxInFlightByScopeRef.current,
      checkedAuthorizedByScopeRef.current,
      aclTokenByScopeRef.current,
      provenAuthorizedByScopeRef.current,
      pendingWarmAuthSetBuilderRef.current,
      inboxBootstrappedByScopeRef.current,
      inboxUnsupportedByScopeRef.current,
    ] as Array<Record<string, unknown>>) {
      for (const key of Object.keys(store)) {
        if (!key.startsWith(validKeyPrefix)) {
          delete store[key];
        }
      }
    }
    forceFullAclOnNextSyncRef.current = false;
    if (streamBaselineSeededPrefixRef.current !== syncScopePrefix) {
      streamAnchorCursorRef.current = '';
    }
    sealedTimelineDigestBySessionRef.current = {};
  }
  useEffect(() => {
    setStreamAnchorCursor(streamAnchorCursorRef.current);
    if (streamBaselineSeededPrefixRef.current !== syncScopePrefix) {
      setStreamBaselineReady(false);
    }
  }, [syncScopePrefix]);
  const permissionCursorRef = useRef('');
  const sessionAfterSeqRef = useRef<Record<string, number>>({});
  const sessionAfterCursorRef = useRef<Record<string, string>>({});
  const sessionDeltaSyncedAtRef = useRef<Record<string, { at: number; summaryKey: string }>>({});
  const selectedTimelineDigestRef = useRef<Record<string, string>>({});
  const sessionListRef = useRef<HTMLElement | null>(null);
  const sessionFilterDrawerRef = useRef<HTMLDivElement | null>(null);
  const [sessionListViewportHeight, setSessionListViewportHeight] = useState<number | null>(() => {
    if (!detectIsRealBrowserViewport()) return null;
    const h = typeof window !== 'undefined' && window.innerHeight > 0 ? window.innerHeight : 900;
    return Math.max(240, h - 158);
  });
  const [sessionListScrollTop, setSessionListScrollTop] = useState(0);
  const [sessionRowMeasureVersion, setSessionRowMeasureVersion] = useState(0);
  const sessionRowHeightsRef = useRef<Map<string, number>>(new Map());
  const sessionRowNodesRef = useRef<Map<string, HTMLElement>>(new Map());
  const sessionRowObserverRef = useRef<ResizeObserver | null>(null);
  const pendingRowMeasureBumpRef = useRef(false);
  const transcriptRef = useRef<HTMLElement | null>(null);
  const transcriptSessionRef = useRef<string | null>(null);
  const sessionSwipeStartRef = useRef<{ sessionId: string; x: number; y: number } | null>(null);
  const suppressSessionClickRef = useRef<string | null>(null);
  const shouldScrollTranscriptToBottomRef = useRef(false);
  const transcriptPinnedToBottomRef = useRef(true);
  const preserveTranscriptScrollRef = useRef<{
    sessionId: string;
    scrollHeight: number;
    scrollTop: number;
  } | null>(null);
  const pendingOptimisticTimelineRef = useRef<Record<string, AgentTimelineItem[]>>({});
  const fastRefreshRequestedRef = useRef<Set<string>>(new Set());
  const eventsLoadingRef = useRef(false);
  const [scheduleDraft, setScheduleDraft] = useState({
    name: 'Health check',
    job_kind: 'health_check',
    interval_seconds: 300,
    target_worker_id: '',
  });
  const [secretDraft, setSecretDraft] = useState<SecretDraft>(defaultSecretDraft);
  const text = {
    newSession: pickLocale(locale, '新建会话', 'New Session'),
    syncing: pickLocale(locale, '同步中', 'Syncing'),
    autosync: lastSyncedAt
      ? `${t(locale, 'autosync')} ${formatRelative(lastSyncedAt, locale)}`
      : t(locale, 'autosyncStarting'),
    refreshing: pickLocale(locale, '刷新中', 'Refreshing'),
    refresh: pickLocale(locale, '刷新', 'Refresh'),
    notifications: pickLocale(locale, '通知', 'Notifications'),
    logout: pickLocale(locale, '退出登录', 'Log out'),
    sessionInbox: pickLocale(locale, '会话收件箱', 'Session Inbox'),
    archivedSessions: pickLocale(locale, '会话归档', 'Archived Sessions'),
    activeTab: pickLocale(locale, '收件箱', 'Inbox'),
    archivedTab: pickLocale(locale, '归档', 'Archive'),
    searchPlaceholder: pickLocale(locale, '搜索会话、项目或内容', 'Search sessions, projects, or content'),
    searchLabel: pickLocale(locale, '搜索会话', 'Search sessions'),
    clearSearch: pickLocale(locale, '清空搜索', 'Clear search'),
    sortRecent: pickLocale(locale, '排序：最近活动', 'Sort: recent activity'),
    mobileSessions: pickLocale(locale, '会话', 'Sessions'),
    mobileThread: pickLocale(locale, '对话', 'Chat'),
    mobileFiles: pickLocale(locale, '文件', 'Files'),
    mobileWorkers: pickLocale(locale, '节点', 'Workers'),
    mobileMe: pickLocale(locale, '我的', 'Me'),
    controls: pickLocale(locale, '会话控制', 'Session Controls'),
    preferences: pickLocale(locale, '界面与偏好', 'Interface & Preferences'),
    workerRuntime: pickLocale(locale, 'Worker 默认参数', 'Worker Runtime Defaults'),
  };

  const subagentsByParentId = useMemo(() => {
    const grouped = new Map<string, AgentSession[]>();
    if (isKnownPrimaryOnlyCanonicalDesc(sessions)) return EMPTY_SUBAGENT_MAP;
    for (const session of sessions) {
      if (session.session_role === 'subagent' && session.parent_session_id) {
        const current = grouped.get(session.parent_session_id);
        if (current) current.push(session);
        else grouped.set(session.parent_session_id, [session]);
      }
    }
    for (const children of grouped.values()) {
      children.sort((left, right) => sessionTimestamp(right) - sessionTimestamp(left));
    }
    return grouped;
  }, [sessions]);

  const filteredSessions = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const matchesNeedle = (candidate: AgentSession) =>
      [
        sessionTitle(candidate),
        candidate.activity_summary,
        candidate.project_name,
        candidate.backend,
        candidate.worker_id,
        candidate.last_message,
        candidate.subagent_role ?? '',
      ]
        .join(' ')
        .toLowerCase()
        .includes(needle);

    if (
      !needle &&
      providerFilter === 'all' &&
      (sessionHierarchyFilter === 'primary' || sessionHierarchyFilter === 'all') &&
      isKnownPrimaryOnlyCanonicalDesc(sessions)
    ) {
      return sessions;
    }
    const matched = sessions.filter((session) => {
      const role = session.session_role ?? 'primary';
      if (sessionHierarchyFilter === 'primary' && role === 'subagent') return false;
      if (sessionHierarchyFilter === 'subagent' && role !== 'subagent') return false;
      if (providerFilter !== 'all' && normalizeBackendId(session.backend) !== providerFilter) return false;
      if (!needle) return true;
      if (matchesNeedle(session)) return true;
      if (sessionHierarchyFilter === 'primary') {
        const children = subagentsByParentId.get(session.session_id) ?? [];
        return children.some(matchesNeedle);
      }
      return false;
    });
    let alreadyDescending = true;
    for (let i = 1; i < matched.length; i += 1) {
      const leftItem = matched[i - 1]!;
      const rightItem = matched[i]!;
      const leftRaw = leftItem.last_activity_at ?? leftItem.updated_at ?? '';
      const rightRaw = rightItem.last_activity_at ?? rightItem.updated_at ?? '';
      const leftKind = isoLexSortKind(leftRaw);
      if (leftKind !== 0 && leftKind === isoLexSortKind(rightRaw) && leftRaw.length === rightRaw.length) {
        if (leftRaw < rightRaw) {
          alreadyDescending = false;
          break;
        }
        continue;
      }
      if (sessionTimestamp(leftItem) < sessionTimestamp(rightItem)) {
        alreadyDescending = false;
        break;
      }
    }
    return alreadyDescending
      ? matched
      : matched.sort((left, right) => sessionTimestamp(right) - sessionTimestamp(left));
  }, [providerFilter, query, sessionHierarchyFilter, sessions, subagentsByParentId]);

  useEffect(() => {
    sessionsRef.current = sessions;
  }, [sessions]);

  useEffect(() => {
    timelineBySessionRef.current = timelineBySession;
  }, [timelineBySession]);

  const [isRealBrowserViewport] = useState(() => detectIsRealBrowserViewport());
  const [postPaintRailHydrated, setPostPaintRailHydrated] = useState(
    () => !isRealBrowserViewport,
  );
  useEffect(() => {
    if (loadState !== 'ready' || postPaintRailHydrated) return undefined;
    if (typeof window === 'undefined' || typeof window.requestAnimationFrame !== 'function') {
      setPostPaintRailHydrated(true);
      return undefined;
    }
    let timerId: number | null = null;
    const raf = window.requestAnimationFrame(() => {
      timerId = window.setTimeout(() => {
        startTransition(() => {
          setPostPaintRailHydrated(true);
        });
      }, 0);
    });
    return () => {
      window.cancelAnimationFrame(raf);
      if (timerId !== null) window.clearTimeout(timerId);
    };
  }, [loadState, postPaintRailHydrated]);

  const availableProviderFilters = useMemo(
    () =>
      providerFilters(
        locale,
        !postPaintRailHydrated && !sessionFiltersOpen && providerFilter === 'all' && sessions.length > 200
          ? EMPTY_SESSIONS_LIST
          : sessions,
        providers,
        workers,
      ),
    [locale, postPaintRailHydrated, providerFilter, providers, sessionFiltersOpen, sessions, workers],
  );

  const measureSessionListViewport = useCallback(() => {
    const listEl = sessionListRef.current;
    if (!listEl) return;
    const nextHeight = listEl.clientHeight;
    setSessionListViewportHeight((prev) => {
      if (nextHeight <= 0 && prev !== null && prev > 0) return prev;
      return prev === nextHeight ? prev : nextHeight;
    });
    if (nextHeight <= 0) return;
    const nextScrollTop = listEl.scrollTop;
    setSessionListScrollTop((prev) => (prev === nextScrollTop ? prev : nextScrollTop));
  }, []);

  useLayoutEffect(() => {
    if (loadState !== 'ready') return undefined;
    const listEl = sessionListRef.current;
    if (!listEl) return undefined;
    let rafId: number | null = null;
    if (sessionListViewportHeight === null) {
      measureSessionListViewport();
    } else if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      rafId = window.requestAnimationFrame(() => {
        rafId = null;
        measureSessionListViewport();
      });
    }
    let resizeObserver: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(() => {
        measureSessionListViewport();
      });
      resizeObserver.observe(listEl);
    }
    window.addEventListener('resize', measureSessionListViewport);
    return () => {
      if (rafId !== null && typeof window !== 'undefined' && typeof window.cancelAnimationFrame === 'function') {
        window.cancelAnimationFrame(rafId);
      }
      resizeObserver?.disconnect();
      window.removeEventListener('resize', measureSessionListViewport);
    };
  }, [appMode, isIslandView, loadState, measureSessionListViewport, mobilePane]);

  const recordSessionRowElementHeight = useCallback((sessionId: string, element: HTMLElement) => {
    const rawOffset = element.offsetHeight;
    const rectHeight =
      rawOffset > 0
        ? rawOffset
        : typeof element.getBoundingClientRect === 'function'
          ? Math.round(element.getBoundingClientRect().height)
          : 0;
    if (rectHeight <= 0) return;
    let marginTop = 0;
    if (rawOffset > 0 && typeof window.getComputedStyle === 'function') {
      const parsedMargin = Number.parseFloat(window.getComputedStyle(element).marginTop || '0');
      if (Number.isFinite(parsedMargin) && parsedMargin > 0) marginTop = parsedMargin;
    }
    const totalRowHeight = Math.max(SESSION_VIRTUAL_MIN_ROW_HEIGHT, Math.round(rectHeight + marginTop));
    const prevHeight = sessionRowHeightsRef.current.get(sessionId);
    if (prevHeight !== totalRowHeight) {
      sessionRowHeightsRef.current.set(sessionId, totalRowHeight);
      if (!pendingRowMeasureBumpRef.current) {
        pendingRowMeasureBumpRef.current = true;
        queueMicrotask(() => {
          pendingRowMeasureBumpRef.current = false;
          setSessionRowMeasureVersion((version) => version + 1);
        });
      }
    }
  }, []);

  const isSessionRowMeasurementActive = sessionListViewportHeight !== null && sessionListViewportHeight > 0;
  useEffect(() => {
    if (!isSessionRowMeasurementActive || typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const target = entry.target as HTMLElement;
        const sessionId = target.dataset.sessionId;
        if (sessionId) {
          recordSessionRowElementHeight(sessionId, target);
        }
      }
    });
    sessionRowObserverRef.current = observer;
    sessionRowNodesRef.current.forEach((node) => observer.observe(node));
    return () => {
      observer.disconnect();
      sessionRowObserverRef.current = null;
    };
  }, [isSessionRowMeasurementActive, recordSessionRowElementHeight]);

  const bindSessionRowShellRef = useCallback(
    (sessionId: string, node: HTMLDivElement | null) => {
      const previous = sessionRowNodesRef.current.get(sessionId);
      if (previous && previous !== node) {
        sessionRowObserverRef.current?.unobserve(previous);
        sessionRowNodesRef.current.delete(sessionId);
      }
      if (node) {
        sessionRowNodesRef.current.set(sessionId, node);
        sessionRowObserverRef.current?.observe(node);
      }
    },
    [recordSessionRowElementHeight, sessionListViewportHeight],
  );

  const sessionVirtualLayout = useMemo(() => {
    const count = filteredSessions.length;
    if (sessionListViewportHeight === null) {
      return {
        virtualized: count > SESSION_PRE_MEASURE_CAP,
        uniformHeight: true,
        offsets: [] as number[],
        heights: [] as number[],
        totalHeight: count * SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT,
      };
    }
    if (!shouldVirtualizeSessionList(sessionListViewportHeight, count)) {
      return {
        virtualized: false,
        uniformHeight: false,
        offsets: [] as number[],
        heights: [] as number[],
        totalHeight: 0,
      };
    }
    if (sessionRowHeightsRef.current.size === 0) {
      return {
        virtualized: true,
        uniformHeight: true,
        offsets: [] as number[],
        heights: [] as number[],
        totalHeight: count * SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT,
      };
    }
    const offsets = new Array<number>(count);
    const heights = new Array<number>(count);
    let runningOffset = 0;
    for (let index = 0; index < count; index += 1) {
      offsets[index] = runningOffset;
      const height = sessionRowHeightsRef.current.get(filteredSessions[index]!.session_id) ?? SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT;
      heights[index] = height;
      runningOffset += height;
    }
    return {
      virtualized: true,
      uniformHeight: false,
      offsets,
      heights,
      totalHeight: runningOffset,
    };
  }, [filteredSessions, sessionListViewportHeight, sessionRowMeasureVersion]);

  const sessionVirtualWindow = useMemo(() => {
    const count = filteredSessions.length;
    if (sessionListViewportHeight === null) {
      if (count <= SESSION_PRE_MEASURE_CAP) {
        return {
          virtualized: false,
          renderedSessions: filteredSessions,
          startIndex: 0,
          endIndex: count,
          topSpacerHeight: 0,
          bottomSpacerHeight: 0,
          totalHeight: 0,
        };
      }
      const endIndex = SESSION_PRE_MEASURE_CAP;
      return {
        virtualized: true,
        renderedSessions: filteredSessions.slice(0, endIndex),
        startIndex: 0,
        endIndex,
        topSpacerHeight: 0,
        bottomSpacerHeight: (count - endIndex) * SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT,
        totalHeight: count * SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT,
      };
    }
    if (!sessionVirtualLayout.virtualized || !shouldVirtualizeSessionList(sessionListViewportHeight, count)) {
      return {
        virtualized: false,
        renderedSessions: filteredSessions,
        startIndex: 0,
        endIndex: count,
        topSpacerHeight: 0,
        bottomSpacerHeight: 0,
        totalHeight: 0,
      };
    }
    const { offsets, heights, totalHeight, uniformHeight } = sessionVirtualLayout;
    const drawerEl = sessionFilterDrawerRef.current;
    const anchorOffsetTop =
      sessionListScrollTop > 0 && drawerEl ? drawerEl.offsetTop + drawerEl.offsetHeight : 0;
    const rawRelativeScrollTop = Math.max(0, sessionListScrollTop - anchorOffsetTop);
    const maxScrollTop = Math.max(0, totalHeight - sessionListViewportHeight);
    const clampedScrollTop = Math.min(rawRelativeScrollTop, maxScrollTop);
    const activeOverscan =
      sessionRowMeasureVersion === 0 && isRealBrowserViewport
        ? 0
        : SESSION_VIRTUAL_OVERSCAN;

    if (uniformHeight) {
      const rowH = SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT;
      const firstVisible = Math.min(count - 1, Math.max(0, Math.floor(clampedScrollTop / rowH)));
      const viewportBottom = clampedScrollTop + sessionListViewportHeight;
      const lastVisible = Math.min(
        count - 1,
        Math.max(firstVisible, Math.floor(Math.max(0, viewportBottom - 1) / rowH)),
      );
      const startIndex = Math.max(0, firstVisible - activeOverscan);
      const endIndex = Math.min(count, lastVisible + 1 + activeOverscan);
      const topSpacerHeight = startIndex * rowH;
      const bottomSpacerHeight = Math.max(0, (count - endIndex) * rowH);
      return {
        virtualized: true,
        renderedSessions: filteredSessions.slice(startIndex, endIndex),
        startIndex,
        endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        totalHeight,
      };
    }

    let low = 0;
    let high = count - 1;
    let firstVisible = 0;
    while (low <= high) {
      const mid = (low + high) >>> 1;
      const rowBottom = offsets[mid]! + heights[mid]!;
      if (rowBottom <= clampedScrollTop) {
        firstVisible = mid + 1;
        low = mid + 1;
      } else {
        firstVisible = mid;
        high = mid - 1;
      }
    }
    firstVisible = Math.min(count - 1, Math.max(0, firstVisible));

    const viewportBottom = clampedScrollTop + sessionListViewportHeight;
    let lastVisible = firstVisible;
    while (lastVisible + 1 < count && offsets[lastVisible + 1]! < viewportBottom) {
      lastVisible += 1;
    }

    const startIndex = Math.max(0, firstVisible - activeOverscan);
    const endIndex = Math.min(count, lastVisible + 1 + activeOverscan);
    const topSpacerHeight = offsets[startIndex] ?? 0;
    const endOffset = endIndex < count ? offsets[endIndex]! : totalHeight;
    const bottomSpacerHeight = Math.max(0, totalHeight - endOffset);

    return {
      virtualized: true,
      renderedSessions: filteredSessions.slice(startIndex, endIndex),
      startIndex,
      endIndex,
      topSpacerHeight,
      bottomSpacerHeight,
      totalHeight,
    };
  }, [filteredSessions, sessionListScrollTop, sessionListViewportHeight, sessionRowMeasureVersion, sessionVirtualLayout]);

  const renderedSessions = sessionVirtualWindow.renderedSessions;

  const selectedVisibleSessionIds = useMemo(
    () =>
      selectedSessionIds.size === 0
        ? []
        : filteredSessions.map((session) => session.session_id).filter((sessionId) => selectedSessionIds.has(sessionId)),
    [filteredSessions, selectedSessionIds],
  );

  const selectedSession = useMemo(
    () =>
      sessions.find((session) => session.session_id === selectedId) ??
      filteredSessions[0] ??
      sessions[0],
    [filteredSessions, selectedId, sessions],
  );
  const selectedFastMode = useMemo(() => sessionFastMode(selectedSession), [selectedSession]);
  const voiceRecovery = useMutationRecovery(activeSpace?.space_id ?? '', csrfToken);
  const [voiceActionsBusy, setVoiceActionsBusy] = useState(false);
  const voiceRequestPreviewRef = useRef<((utterance: string) => Promise<void>) | null>(null);
  const handleVoiceSpokenRef = useRef((spoken: string) => {
    setNotice(spoken);
    speakVoiceAssistantReply(spoken);
  });
  handleVoiceSpokenRef.current = (spoken: string) => {
    setNotice(spoken);
    speakVoiceAssistantReply(spoken);
  };
  const handleVoiceCommittedRef = useRef(() => {
    void Promise.allSettled([
      loadInboxDelta(sessionArchiveView),
      loadPermissionDelta(),
      ...(selectedSession ? [loadSessionDelta(selectedSession.session_id)] : []),
    ]);
  });
  handleVoiceCommittedRef.current = () => {
    void Promise.allSettled([
      loadInboxDelta(sessionArchiveView),
      loadPermissionDelta(),
      ...(selectedSession ? [loadSessionDelta(selectedSession.session_id)] : []),
    ]);
  };
  const stableVoiceSpoken = useCallback((spoken: string) => handleVoiceSpokenRef.current(spoken), []);
  const stableVoiceCommitted = useCallback(() => handleVoiceCommittedRef.current(), []);
  const voiceRecoveredRevision = useRef(0);
  useEffect(() => {
    if (voiceRecovery.confirmedRevision === voiceRecoveredRevision.current) return;
    voiceRecoveredRevision.current = voiceRecovery.confirmedRevision;
    void Promise.allSettled([
      loadInboxDelta(sessionArchiveView), loadPermissionDelta(),
      ...(selectedSession ? [loadSessionDelta(selectedSession.session_id)] : []),
    ]);
  }, [voiceRecovery.confirmedRevision]);
  const fileWorker = workers.find((worker) => worker.worker_id === fileWorkerId);

  useEffect(() => {
    if (workers.length === 0) return;
    const currentWorker = workers.find((worker) => worker.worker_id === fileWorkerId);
    if (currentWorker) {
      if (currentWorker.workspace_roots.includes(fileWorkspaceRoot)) return;
      setFileWorkspaceRoot(currentWorker.workspace_roots[0] ?? '');
      return;
    }
    const preferredWorker =
      workers.find((worker) => worker.worker_id === selectedSession?.worker_id) ?? workers[0];
    const preferredRoot =
      preferredWorker.workspace_roots.find((root) => root === selectedSession?.workspace_root) ??
      preferredWorker.workspace_roots[0] ??
      '';
    setFileWorkerId(preferredWorker.worker_id);
    setFileWorkspaceRoot(preferredRoot);
  }, [fileWorkerId, fileWorkspaceRoot, selectedSession?.worker_id, selectedSession?.workspace_root, workers]);

  function updateControlsDraft(updater: ControlsDraft | ((current: ControlsDraft) => ControlsDraft)) {
    controlsDirtyRef.current = true;
    setIsControlsDirty(true);
    setControlsDraft((current) => (typeof updater === 'function' ? updater(current) : updater));
  }

  function updateWorkerRuntimeDraft(
    updater:
      | WorkerRuntimeSettingsDraft
      | ((current: WorkerRuntimeSettingsDraft) => WorkerRuntimeSettingsDraft),
  ) {
    workerRuntimeDirtyRef.current = true;
    setIsWorkerRuntimeDirty(true);
    setWorkerRuntimeDraft((current) => (typeof updater === 'function' ? updater(current) : updater));
  }
  useEffect(() => {
    setSubagentOverrideUnlocked(false);
  }, [selectedId, selectedSession?.session_id]);

  const selectedProvider = useMemo(
    () =>
      selectedSession
        ? providers.find(
            (provider) =>
              provider.worker_id === selectedSession.worker_id &&
              normalizeBackendId(provider.backend) === normalizeBackendId(selectedSession.backend),
          ) ?? providers.find((provider) => normalizeBackendId(provider.backend) === normalizeBackendId(selectedSession.backend))
        : undefined,
    [providers, selectedSession],
  );
  const selectedRawTimeline = selectedSession ? timelineBySession[selectedSession.session_id] : undefined;
  const selectedTimeline = useMemo(
    () => (selectedSession ? sessionTimeline(selectedSession, selectedRawTimeline) : []),
    [selectedRawTimeline, selectedSession],
  );
  const pendingPermissions = useMemo(
    () => permissions.filter((permission) => permission.status === 'pending'),
    [permissions],
  );
  const runtimeCockpit = useMemo(
    () => (appMode === 'cockpit' ? projectRuntimeCockpit(sessions, workers, pendingPermissions, tasks) : null),
    [appMode, pendingPermissions, sessions, tasks, workers],
  );
  const cockpitAttentionCount = useMemo(() => {
    if (runtimeCockpit) return runtimeCockpit.counts.attention;
    if (!postPaintRailHydrated && appMode === 'session' && sessions.length > 200) {
      return 0;
    }
    const pendingPermSessionIds =
      pendingPermissions.length > 0
        ? new Set(pendingPermissions.map((p) => p.session_id))
        : null;
    let count = 0;
    for (let i = 0; i < sessions.length; i += 1) {
      const s = sessions[i]!;
      if (s.archived_at) continue;
      if (
        pendingPermSessionIds?.has(s.session_id) ||
        s.status === 'needs_reply' ||
        s.execution_status === 'waiting_input' ||
        (s.attention_status === 'unseen' && s.attention_reason !== 'completion')
      ) {
        count += 1;
      }
    }
    return count;
  }, [pendingPermissions, runtimeCockpit, sessions]);
  const firstPendingPermission = pendingPermissions[0];
  const visiblePendingPermission =
    pendingPermissions.find((permission) => !dismissedPermissionToastIds.has(permission.permission_id)) ?? null;
  const selectedPermissions = useMemo(
    () => (selectedSession ? pendingPermissions.filter((permission) => permission.session_id === selectedSession.session_id) : []),
    [pendingPermissions, selectedSession],
  );
  const selectedWorker = selectedSession
    ? workers.find((worker) => worker.worker_id === selectedSession.worker_id)
    : undefined;
  const launchWorker = workers.find((worker) => worker.worker_id === launchDraft.worker_id) ?? workers[0];
  const launchProvider =
    providers.find(
      (provider) =>
        provider.worker_id === launchDraft.worker_id &&
        normalizeBackendId(provider.backend) === normalizeBackendId(launchDraft.backend),
    ) ?? providers.find((provider) => normalizeBackendId(provider.backend) === normalizeBackendId(launchDraft.backend));
  const taskDraftWorker = workers.find((worker) => worker.worker_id === taskDraft.target_worker_id) ?? workers[0];
  const taskBackendOptions = filterBackendKeys(taskDraftWorker?.reachable_backends);
  const taskWorkspaceOptions = taskDraftWorker?.workspace_roots ?? [];
  const selectedChildSubagents = useMemo(
    () => (selectedSession ? subagentsByParentId.get(selectedSession.session_id) ?? [] : []),
    [selectedSession, subagentsByParentId],
  );
  function hasActiveSubagentBubbleGrant(session?: AgentSession | null): boolean {
    if (!session || session.session_role !== 'subagent') return false;
    const localGrant = subagentBubbleApprovals[session.session_id];
    if (
      localGrant &&
      localGrant.expiresAt > Date.now() &&
      (localGrant.remainingTurns === null || localGrant.remainingTurns > 0)
    ) {
      return true;
    }
    const rawMeta = session.metadata as Record<string, unknown> | undefined;
    const rawGrant = rawMeta?.subagent_bubble_approval;
    if (!rawGrant || typeof rawGrant !== 'object') return false;
    const grant = rawGrant as Record<string, unknown>;
    if (typeof grant.expires_at === 'string') {
      const expiresMs = Date.parse(grant.expires_at);
      if (!Number.isFinite(expiresMs) || expiresMs <= Date.now()) return false;
    }
    if (grant.scope === 'single_turn' || typeof grant.remaining_turns === 'number') {
      return typeof grant.remaining_turns === 'number' && grant.remaining_turns > 0;
    }
    return true;
  }
  const isSubagentSession = selectedSession?.session_role === 'subagent';
  const isSubagentBubbleUnlocked = Boolean(isSubagentSession && hasActiveSubagentBubbleGrant(selectedSession));
  const isSubagentLocked = Boolean(isSubagentSession && !subagentOverrideUnlocked && !isSubagentBubbleUnlocked);
  const isReadOnlyOpenIngest = Boolean(
    selectedSession &&
      selectedSession.mode === 'open_ingest' &&
      !selectedSession.worker_id?.trim() &&
      !providers.some(
        (p) =>
          Boolean((p.features as Record<string, unknown> | undefined)?.open_connector) &&
          normalizeBackendId(p.backend) === normalizeBackendId(selectedSession.backend),
      ),
  );
  const replyBlockedReason = isReadOnlyOpenIngest
    ? pickLocale(
        locale,
        '该会话由外部智能体主动推送（只读展示）',
        'Read-only session pushed via Open Ingest API',
        '該會話由外部智慧體主動推送（唯讀展示）',
      )
    : selectedSession && !workerSupportsBackend(selectedWorker, selectedSession)
      ? `当前 worker 不支持 ${backendLabel(selectedSession.backend, providers)}`
      : '';
  const canReply = Boolean(selectedSession && canOperate(user) && !replyBlockedReason);
  const isRefreshNotice = notice.includes('后台刷新') || notice.startsWith('刷新失败');
  const parentVisibleNotice = notice && !isRefreshNotice && !notice.includes('会话等待回复') ? notice : '';
  const threadPaneClassName = `thread-pane ${isTranscriptScrolled && !statusDetailsOpen ? 'is-reading' : ''}`.trim();
  const selectedJobs = useMemo(
    () =>
      selectedSession
        ? jobs
            .filter((job) => job.target_session_id === selectedSession.session_id)
            .sort((left, right) => jobTime(right) - jobTime(left))
        : [],
    [jobs, selectedSession],
  );
  const fileJobs = useMemo(
    () =>
      fileWorker && fileWorkspaceRoot
        ? workspaceJobs.filter((job) =>
            workspaceJobMatchesTarget(job, fileWorker.worker_id, fileWorkspaceRoot, fileWorker.os),
          )
        : selectedJobs,
    [fileWorker, fileWorkspaceRoot, selectedJobs, workspaceJobs],
  );
  const selectedCancelableJob = selectedSession ? cancellableSessionInputJob(selectedJobs) : null;
  const selectedTimelineWithJobs = useMemo(
    () => mergeTimelineItems(selectedTimeline, jobTimelineItems(selectedSession, selectedJobs, selectedTimeline)),
    [selectedSession, selectedJobs, selectedTimeline],
  );
  const notificationItems = useMemo(
    () => serverNotifications === null
      ? notificationItemsFromState(permissions, jobs)
      : notificationItemsFromRecords(serverNotifications),
    [jobs, permissions, serverNotifications],
  );
  const effectiveReadNotificationIds = useMemo(() => {
    const next = new Set(readNotificationIds);
    serverNotifications?.forEach((notification) => {
      if (!['pending', 'delivered'].includes(notification.status)) next.add(notification.notification_id);
    });
    return next;
  }, [readNotificationIds, serverNotifications]);
  const unreadNotificationCount = notificationItems.filter((item) => !effectiveReadNotificationIds.has(item.id)).length;
  const compactTimeline = useMemo(
    () =>
      usefulTimelineItems(
        isStrictlyOrderedTimeline(selectedTimelineWithJobs)
          ? selectedTimelineWithJobs
          : sortTimelineItemsByCreatedAt(selectedTimelineWithJobs),
      ),
    [selectedTimelineWithJobs],
  );
  const displayTimeline = useMemo(() => dedupeTimelineItemsForDisplay(compactTimeline), [compactTimeline]);
  const timelineFilters = useMemo(() => {
    const counts: Record<TimelineFilter, number> = {
      focus: 0,
      all: displayTimeline.length,
      messages: 0,
      tools: 0,
      events: 0,
    };
    displayTimeline.forEach((item) => {
      if (isFocusTimelineItem(item)) counts.focus += 1;
      counts[timelineFilterFor(item)] += 1;
    });
    return (['focus', 'all', 'messages', 'tools', 'events'] as TimelineFilter[])
      .map((id) => ({ id, label: timelineFilterLabel(locale, id), count: counts[id] }))
      .filter((filter) => filter.id === 'all' || filter.id === 'focus' || filter.count > 0);
  }, [displayTimeline, locale]);
  const [fullTimelineSessionId, setFullTimelineSessionId] = useState<string | null>(null);
  const visibleTimeline = useMemo(
    () => displayTimeline.filter((item) => timelineMatchesFilter(item, timelineFilter)),
    [displayTimeline, timelineFilter],
  );
  const renderedVisibleTimeline = useMemo(() => {
    if (
      !isRealBrowserViewport ||
      !selectedSession ||
      visibleTimeline.length <= 4 ||
      fullTimelineSessionId === selectedSession.session_id
    ) {
      return visibleTimeline;
    }
    return visibleTimeline.slice(-4);
  }, [fullTimelineSessionId, isRealBrowserViewport, selectedSession, visibleTimeline]);

  useEffect(() => {
    if (
      !isRealBrowserViewport ||
      !selectedSession ||
      visibleTimeline.length <= 4 ||
      fullTimelineSessionId === selectedSession.session_id ||
      typeof window === 'undefined' ||
      typeof window.requestAnimationFrame !== 'function'
    ) {
      return undefined;
    }
    const targetSid = selectedSession.session_id;
    let timerId: number | null = null;
    const raf = window.requestAnimationFrame(() => {
      timerId = window.setTimeout(() => {
        const tr = transcriptRef.current;
        if (tr) {
          preserveTranscriptScrollRef.current = {
            sessionId: targetSid,
            scrollHeight: tr.scrollHeight,
            scrollTop: tr.scrollTop,
          };
        }
        startTransition(() => {
          setFullTimelineSessionId(targetSid);
        });
      }, 0);
    });
    return () => {
      window.cancelAnimationFrame(raf);
      if (timerId !== null) window.clearTimeout(timerId);
    };
  }, [fullTimelineSessionId, isRealBrowserViewport, selectedSession?.session_id, visibleTimeline.length]);
  const latestVisibleTimelineKey = useMemo(() => {
    const latest = visibleTimeline[visibleTimeline.length - 1];
    if (!latest) return 'empty';
    return `${latest.seq}:${latest.item_type}:${latest.created_at}:${latest.text}`;
  }, [visibleTimeline]);
  const selectedPermissionStateKey = useMemo(
    () =>
      selectedPermissions.length === 0
        ? 'none'
        : selectedPermissions
            .map((permission) => `${permission.permission_id}:${permission.status}:${permission.resolved_at ?? permission.created_at ?? ''}`)
            .join('|'),
    [selectedPermissions],
  );
  const onlineWorkers = workers.filter((worker) => worker.status === 'online').length;
  const quickReplies = settings.preferences.quick_replies?.filter((item) => item.trim()).slice(0, 12) ?? [];

  function transcriptNearBottom() {
    const transcript = transcriptRef.current;
    if (!transcript) return true;
    return transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight <= 96;
  }

  function updateScrollToBottomState() {
    const transcript = transcriptRef.current;
    if (!transcript) {
      transcriptPinnedToBottomRef.current = true;
      setShowScrollToBottom(false);
      setIsTranscriptScrolled(false);
      return;
    }
    const pinned = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight <= 96;
    transcriptPinnedToBottomRef.current = pinned;
    setShowScrollToBottom(!pinned);
    setIsTranscriptScrolled(transcript.scrollTop > 12);
  }

  function scrollTranscriptToBottom(behavior: ScrollBehavior = 'smooth') {
    const transcript = transcriptRef.current;
    if (!transcript) return;
    transcriptPinnedToBottomRef.current = true;
    transcript.scrollTop = transcript.scrollHeight;
    transcript.scrollTo?.({ top: transcript.scrollHeight, behavior });
    setShowScrollToBottom(false);
  }

  function handleTranscriptScroll() {
    updateScrollToBottomState();
    const transcript = transcriptRef.current;
    if (transcript && transcript.scrollTop > 12) {
      replyComposerRef.current?.collapseIfIdle();
    }
  }

  useLayoutEffect(() => {
    const sessionId = selectedSession?.session_id ?? null;
    const transcript = transcriptRef.current;
    if (!sessionId || !transcript) return;

    if (transcriptSessionRef.current !== sessionId) {
      transcriptSessionRef.current = sessionId;
      shouldScrollTranscriptToBottomRef.current = true;
      preserveTranscriptScrollRef.current = null;
    }

    const preserved = preserveTranscriptScrollRef.current;
    if (preserved && preserved.sessionId === sessionId) {
      const delta = transcript.scrollHeight - preserved.scrollHeight;
      transcript.scrollTop = Math.max(0, preserved.scrollTop + delta);
      preserveTranscriptScrollRef.current = null;
      return;
    }

    if (
      isRealBrowserViewport &&
      typeof window !== 'undefined' &&
      typeof window.requestAnimationFrame === 'function'
    ) {
      const hasContent = visibleTimeline.length > 0 || selectedPermissions.length > 0;
      const raf = window.requestAnimationFrame(() => {
        const tr = transcriptRef.current;
        if (!tr) return;
        if (shouldScrollTranscriptToBottomRef.current) {
          tr.scrollTop = tr.scrollHeight;
          if (hasContent) {
            shouldScrollTranscriptToBottomRef.current = false;
          }
        }
        updateScrollToBottomState();
      });
      return () => window.cancelAnimationFrame(raf);
    }

    if (shouldScrollTranscriptToBottomRef.current) {
      transcript.scrollTop = transcript.scrollHeight;
      if (visibleTimeline.length > 0 || selectedPermissions.length > 0) {
        shouldScrollTranscriptToBottomRef.current = false;
      }
    }
    updateScrollToBottomState();
  }, [selectedSession?.session_id, selectedPermissionStateKey, timelineFilter, latestVisibleTimelineKey]);

  useEffect(() => {
    if (selectedIdRef.current && sessions.some((session) => session.session_id === selectedIdRef.current)) return;
    const nextSelectedId = filteredSessions[0]?.session_id ?? sessions[0]?.session_id ?? null;
    if (nextSelectedId === selectedIdRef.current) return;
    selectedIdRef.current = nextSelectedId;
    setSelectedId(nextSelectedId);
  }, [filteredSessions, sessions]);

  useEffect(() => {
    setSelectedSessionIds((current) => {
      if (current.size === 0) return current;
      const visibleIds = new Set(filteredSessions.map((session) => session.session_id));
      const next = new Set(Array.from(current).filter((sessionId) => visibleIds.has(sessionId)));
      return next.size === current.size ? current : next;
    });
  }, [filteredSessions]);

  async function copyTextToClipboard(value: string, successMessage: string) {
    if (!value.trim()) return;
    if (await writeTextToClipboard(value)) {
      setNotice(successMessage);
      return;
    }
    setNotice(value);
  }

  function currentMobileHistoryState(
    overrides: Partial<Omit<MobileHistoryState, 'agenthub'>> = {},
  ): MobileHistoryState {
    return {
      agenthub: MOBILE_HISTORY_STATE,
      mobilePane: overrides.mobilePane ?? mobilePaneRef.current,
      selectedId: overrides.selectedId === undefined ? selectedIdRef.current : overrides.selectedId,
      notificationInboxOpen: overrides.notificationInboxOpen ?? notificationInboxOpenRef.current,
      launchMode: overrides.launchMode ?? launchModeRef.current,
      workerInstallOpen: overrides.workerInstallOpen ?? workerInstallOpenRef.current,
      fileWorkspaceView: overrides.fileWorkspaceView ?? fileWorkspaceViewRef.current,
      depth: overrides.depth ?? mobileHistoryDepthRef.current,
    };
  }

  function mobileHistoryEnabled() {
    return !isIslandView && loadState === 'ready' && typeof window.history?.pushState === 'function';
  }

  function ensureMobileHistoryEntry() {
    if (!mobileHistoryEnabled()) return;
    if (!readMobileHistoryState(window.history.state)) {
      mobileHistoryDepthRef.current = 0;
      window.history.replaceState(currentMobileHistoryState(), '', window.location.href);
    }
  }

  function replaceMobileHistoryState(overrides: Partial<Omit<MobileHistoryState, 'agenthub'>> = {}) {
    if (!mobileHistoryEnabled() || applyingMobileHistoryRef.current) return;
    const next = currentMobileHistoryState(overrides);
    mobileHistoryDepthRef.current = next.depth;
    window.history.replaceState(next, '', window.location.href);
  }

  function pushMobileHistoryState(overrides: Partial<Omit<MobileHistoryState, 'agenthub'>> = {}) {
    if (!mobileHistoryEnabled() || applyingMobileHistoryRef.current) return;
    ensureMobileHistoryEntry();
    const next = currentMobileHistoryState({ ...overrides, depth: mobileHistoryDepthRef.current + 1 });
    if (sameMobileHistoryState(readMobileHistoryState(window.history.state), next)) return;
    window.history.pushState(next, '', window.location.href);
    mobileHistoryDepthRef.current = next.depth;
  }

  function applyMobileHistoryState(state: MobileHistoryState | null) {
    if (!state) return;
    applyingMobileHistoryRef.current = true;
    selectedIdRef.current = state.selectedId;
    mobilePaneRef.current = state.mobilePane;
    notificationInboxOpenRef.current = state.notificationInboxOpen;
    launchModeRef.current = state.launchMode;
    workerInstallOpenRef.current = state.workerInstallOpen;
    fileWorkspaceViewRef.current = state.fileWorkspaceView;
    mobileHistoryDepthRef.current = state.depth;
    setSelectedId(state.selectedId);
    setMobilePane(state.mobilePane);
    setNotificationInboxOpen(state.notificationInboxOpen);
    setLaunchMode(state.launchMode);
    setWorkerInstallOpen(state.workerInstallOpen);
    setFileWorkspaceView(state.fileWorkspaceView);
    if (state.selectedId) {
      void loadTimelineForSession(state.selectedId).catch(() => setNotice('会话详情同步失败，稍后会自动重试'));
    }
    window.setTimeout(() => {
      applyingMobileHistoryRef.current = false;
    }, 0);
  }

  function navigateMobilePane(pane: MobilePane, selectedId?: string | null) {
    const nextSelectedId = selectedId === undefined ? selectedIdRef.current : selectedId;
    mobilePaneRef.current = pane;
    selectedIdRef.current = nextSelectedId;
    notificationInboxOpenRef.current = false;
    launchModeRef.current = 'none';
    workerInstallOpenRef.current = false;
    setMobilePane(pane);
    setSelectedId(nextSelectedId);
    setNotificationInboxOpen(false);
    setLaunchMode('none');
    setWorkerInstallOpen(false);
    pushMobileHistoryState({
      mobilePane: pane,
      selectedId: nextSelectedId,
      notificationInboxOpen: false,
      launchMode: 'none',
      workerInstallOpen: false,
    });
  }

  function handleAndroidNativeBack() {
    if (!mobileHistoryEnabled()) return false;
    const state = readMobileHistoryState(window.history.state);
    if (!state || state.depth <= 0) return false;
    window.history.back();
    return true;
  }

  async function notifyPendingPermission(permission: AgentPermission, count: number) {
    const message = permissionNoticeText(permission, count);
    const body = permission.title || permission.description || '新的审批请求';
    setNotice(message);
    document.title = `(${count}) AgentHub`;
    if (typeof navigator !== 'undefined' && typeof navigator.vibrate === 'function') {
      navigator.vibrate([120, 60, 120]);
    }
    const nativeResult = await notifyNativePendingPermission({
      permissionId: permission.permission_id,
      sessionId: permission.session_id,
      count,
      title: 'AgentHub 需要你处理审批',
      body,
    });
    if (nativeResult === 'scheduled') return;
    if (nativeResult === 'permission-denied') {
      setNotice(`${message}。安卓通知未授权，请点铃铛开启`);
      return;
    }
    if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
      try {
        new Notification('AgentHub 需要你处理审批', {
          body,
          tag: permission.permission_id,
        });
      } catch {
        // Some Android WebViews expose Notification but reject construction.
      }
    }
  }

  async function notifyNeedsReplySession(session: AgentSession, count: number) {
    const message = needsReplyNoticeText(session, count);
    const body = needsReplyNotificationBody(session);
    const notificationId = `session:${needsReplyNotificationKey(session)}`;
    setNotice(message);
    document.title = `(${count}) AgentHub`;
    if (typeof navigator !== 'undefined' && typeof navigator.vibrate === 'function') {
      navigator.vibrate([120, 60, 120]);
    }
    const nativeResult = await notifyNativeStatus({
      id: notificationId,
      sessionId: session.session_id,
      title: 'AgentHub 会话等待回复',
      body,
    });
    if (nativeResult === 'scheduled') return;
    if (nativeResult === 'permission-denied') {
      setNotice(`${message}。安卓通知未授权，请点铃铛开启`);
      return;
    }
    if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
      try {
        new Notification('AgentHub 会话等待回复', {
          body,
          tag: notificationId,
        });
      } catch {
        // Some Android WebViews expose Notification but reject construction.
      }
    }
  }

  function navigateRemoteWorkspace() {
    setAppMode('session');
    navigateMobilePane('files');
  }

  function changeFileWorkspaceView(view: WorkspaceView, push = view === 'preview') {
    if (view === fileWorkspaceViewRef.current) return;
    fileWorkspaceViewRef.current = view;
    setFileWorkspaceView(view);
    if (push) {
      pushMobileHistoryState({ mobilePane: 'files', fileWorkspaceView: view });
      return;
    }
    replaceMobileHistoryState({ mobilePane: 'files', fileWorkspaceView: view });
  }

  function returnToFileExplorer() {
    const state = readMobileHistoryState(window.history.state);
    if (fileWorkspaceViewRef.current === 'preview' && state && state.depth > 0) {
      window.history.back();
      return;
    }
    changeFileWorkspaceView('explorer', false);
  }

  function rememberDeliveredNotificationIds(ids: string[]) {
    if (ids.length === 0) return;
    const next = new Set(deliveredNotificationIdsRef.current);
    let changed = false;
    ids.forEach((id) => {
      if (!next.has(id)) {
        next.add(id);
        changed = true;
      }
    });
    if (!changed) return;
    const trimmed = trimNotificationIds(next);
    deliveredNotificationIdsRef.current = trimmed;
    persistNotificationIds(NOTIFICATION_DELIVERED_STORAGE_KEY, trimmed);
  }

  function alertNewPendingPermissions(nextPermissions: AgentPermission[]) {
    const pending = nextPermissions.filter((permission) => permission.status === 'pending');
    const firstUnseen = pending.find(
      (permission) => !deliveredNotificationIdsRef.current.has(`permission:${permission.permission_id}`),
    );
    rememberDeliveredNotificationIds(pending.map((permission) => `permission:${permission.permission_id}`));
    if (firstUnseen) {
      void notifyPendingPermission(firstUnseen, pending.length);
    }
    if (pending.length === 0) {
      document.title = 'AgentHub';
    }
  }

  function alertNewNeedsReplySessions(nextSessions: AgentSession[], nextPermissions: AgentPermission[]) {
    const pendingPermissionSessions = new Set(
      nextPermissions
        .filter((permission) => permission.status === 'pending')
        .map((permission) => permission.session_id),
    );
    const waitingSessions = nextSessions.filter(
      (session) => session.status === 'needs_reply' && !pendingPermissionSessions.has(session.session_id),
    );
    const activeNotificationIds = waitingSessions.map(
      (session) => `session:${needsReplyNotificationKey(session)}`,
    );
    if (!needsReplyNotificationsPrimed.current) {
      rememberDeliveredNotificationIds(activeNotificationIds);
      needsReplyNotificationsPrimed.current = true;
      return;
    }
    const firstUnseen = waitingSessions.find(
      (session) => !deliveredNotificationIdsRef.current.has(`session:${needsReplyNotificationKey(session)}`),
    );
    rememberDeliveredNotificationIds(activeNotificationIds);
    if (firstUnseen) {
      void notifyNeedsReplySession(firstUnseen, waitingSessions.length);
    }
  }

  function patchServerNotification(nextNotification: NotificationRecord) {
    setServerNotifications((current) =>
      current?.map((notification) =>
        notification.notification_id === nextNotification.notification_id ? nextNotification : notification,
      ) ?? current,
    );
  }

  async function notifyServerLedgerRecord(notification: NotificationRecord) {
    const count = serverNotifications?.filter((item) => ['pending', 'delivered'].includes(item.status)).length ?? 1;
    setNotice(notification.notification_type === 'approval'
      ? `${count} 个审批待处理：${compactText(notification.title, 64)}`
      : notification.title);
    document.title = `(${Math.max(1, count)}) AgentHub`;
    if (typeof navigator !== 'undefined' && typeof navigator.vibrate === 'function') {
      navigator.vibrate([120, 60, 120]);
    }
    const nativeResult = await notifyNativeStatus({
      id: notification.notification_id,
      ...(notification.session_id ? { sessionId: notification.session_id } : {}),
      title: notification.title,
      body: notification.body,
    });
    if (nativeResult === 'scheduled') return;
    if (nativeResult === 'permission-denied') {
      setNotice(`${notification.title}。安卓通知未授权，请点铃铛开启`);
      return;
    }
    if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
      try {
        new Notification(notification.title, {
          body: notification.body,
          tag: notification.notification_id,
        });
      } catch {
        // Some Android WebViews expose Notification but reject construction.
      }
    }
  }

  async function claimServerNotification(notification: NotificationRecord) {
    if (!csrfToken || claimingServerNotificationIdsRef.current.has(notification.notification_id)) return;
    claimingServerNotificationIdsRef.current.add(notification.notification_id);
    try {
      const response = await apiPost<{ claimed: boolean; notification: NotificationRecord }>(
        `/api/notifications/${notification.notification_id}/delivered`,
        {},
        csrfToken,
      );
      patchServerNotification(response.notification);
      if (response.claimed) await notifyServerLedgerRecord(response.notification);
    } finally {
      claimingServerNotificationIdsRef.current.delete(notification.notification_id);
    }
  }

  async function loadNotificationLedger(options: { throwOnError?: boolean } = {}) {
    try {
      const payload = await apiGet<{ items?: NotificationRecord[] }>('/api/notifications');
      if (!Array.isArray(payload.items)) {
        setServerNotifications(null);
        return null;
      }
      const incoming = payload.items;
      setServerNotifications((current) => (sameNotificationRecords(current, incoming) ? current : incoming));
      return incoming;
    } catch (error) {
      const status = (error as { status?: number })?.status;
      const code = error instanceof AgentHubApiError ? error.code : (error as { code?: string })?.code;
      if (status === 404 && code !== 'RESOURCE_ACCESS_DENIED') {
        setServerNotifications(null);
        return null;
      }
      if (options.throwOnError) {
        throw error;
      }
      setServerNotifications((current) => current ?? []);
      return [];
    }
  }

  async function loadTimelineForSession(sessionId: string, options: { force?: boolean; replace?: boolean } = {}) {
    if (!options.force && !options.replace && timelineBySessionRef.current[sessionId]) return;
    if (!options.force && !options.replace && timelineLoadingRef.current.has(sessionId)) return;
    const keepPinnedToBottom =
      selectedIdRef.current === sessionId && (transcriptPinnedToBottomRef.current || transcriptNearBottom());
    timelineLoadingRef.current.add(sessionId);
    try {
      const payload = await apiGet<TimelinePayload>(`/api/sessions/${encodeURIComponent(sessionId)}/timeline`);
      const existingBase = options.replace ? [] : (timelineBySessionRef.current[sessionId] ?? []);
      const merged = mergeServerTimeline(sessionId, existingBase, payload.items);
      if (keepPinnedToBottom) {
        shouldScrollTranscriptToBottomRef.current = true;
      }
      setTimelineBySession((current) => ({
        ...current,
        [sessionId]: mergeServerTimeline(sessionId, options.replace ? [] : (current[sessionId] ?? []), payload.items),
      }));
      timelineBySessionRef.current = {
        ...timelineBySessionRef.current,
        [sessionId]: merged,
      };
      setTimelineHasOlder((current) =>
        options.replace || !(sessionId in current)
          ? { ...current, [sessionId]: Boolean(payload.has_more) }
          : current,
      );
      sessionAfterSeqRef.current[sessionId] = payload.next_after_seq ?? Math.max(0, ...merged.map((item) => Number(item.seq) || 0));
      const explicitTlCursor = extractExplicitNextAfterCursor(payload);
      sessionAfterCursorRef.current[sessionId] =
        explicitTlCursor !== undefined
          ? explicitTlCursor
          : timelineCursorForItems(payload.items) || (options.replace ? '' : timelineCursorForItems(merged));
      if (options.replace) {
        delete selectedTimelineDigestRef.current[sessionId];
        delete sealedTimelineDigestBySessionRef.current[sessionId];
      }
      if (keepPinnedToBottom) {
        window.setTimeout(() => scrollTranscriptToBottom('auto'), 0);
      }
    } finally {
      timelineLoadingRef.current.delete(sessionId);
    }
  }

  async function loadSecretItems(nextUser: User | null) {
    if (!canAdmin(nextUser)) return [];
    try {
      const payload = await apiGet<{ items: AgentSecret[] }>('/api/secrets');
      return payload.items;
    } catch {
      return [];
    }
  }

  async function loadSettings() {
    try {
      const payload = await apiGet<AgentHubSettings>('/api/settings');
      setSettings(payload);
      adoptAccountTheme(payload.preferences.theme_mode);
      setLocale(payload.preferences.locale);
      setVoiceInputMode(payload.preferences.voice_mode);
      setWorkerInstallDraft((current) => ({
        ...current,
        max_concurrent_jobs: payload.worker_runtime_defaults.max_concurrent_jobs,
        job_poll_interval_seconds: payload.worker_runtime_defaults.job_poll_interval_seconds,
        heartbeat_interval_seconds: payload.worker_runtime_defaults.heartbeat_interval_seconds,
      }));
      return payload;
    } catch {
      const payload = defaultSettings();
      setSettings(payload);
      return payload;
    }
  }

  async function loadSettingsWithProvenance(): Promise<{
    payload: AgentHubSettings;
    provenance: AuthProvenanceEcho | null;
    isSyntheticFallback: boolean;
  }> {
    const payload = await loadSettings();
    const isReal = hasExplicitApiResponseProvenance(payload);
    return {
      payload,
      provenance: isReal ? getApiResponseProvenance(payload) : null,
      isSyntheticFallback: !isReal,
    };
  }

  function mergeSessionList(current: AgentSession[], incoming: AgentSession[], removedSessionIds: string[]) {
    if (incoming.length === 0 && removedSessionIds.length === 0) return current;
    const next = new Map(current.map((session) => [session.session_id, session]));
    let changed = false;
    removedSessionIds.forEach((sessionId) => {
      if (next.delete(sessionId)) changed = true;
    });
    incoming.forEach((session) => {
      const existing = next.get(session.session_id);
      const merged = existing ? mergeRevisionedSession(existing, session) : session;
      if (!existing || JSON.stringify(existing) !== JSON.stringify(merged)) {
        changed = true;
        next.set(session.session_id, merged);
      }
    });
    return changed ? Array.from(next.values()) : current;
  }

  function mergePermissions(current: AgentPermission[], incoming: AgentPermission[]) {
    const next = new Map(current.map((permission) => [permission.permission_id, permission]));
    incoming.forEach((permission) => next.set(permission.permission_id, permission));
    return Array.from(next.values());
  }

  function patchSessionFastMode(
    current: AgentSession[],
    sessionId: string,
    patch: Record<string, unknown>,
  ) {
    return current.map((session) => {
      if (session.session_id !== sessionId) return session;
      const runtimeMetadata =
        session.runtime_metadata && typeof session.runtime_metadata === 'object'
          ? (session.runtime_metadata as Record<string, unknown>)
          : {};
      return {
        ...session,
        runtime_metadata: {
          ...runtimeMetadata,
          fast_mode: {
            ...(runtimeMetadata.fast_mode && typeof runtimeMetadata.fast_mode === 'object'
              ? (runtimeMetadata.fast_mode as Record<string, unknown>)
              : {}),
            ...patch,
          },
        },
      };
    });
  }

  function replaceSessionJobs(current: Job[], sessionId: string, incoming: Job[]) {
    const previousForSession = current.filter((job) => job.target_session_id === sessionId);
    if (sameJobList(previousForSession, incoming)) return current;
    const next = new Map(
      current.filter((job) => job.target_session_id !== sessionId).map((job) => [job.job_id, job]),
    );
    incoming.forEach((job) => next.set(job.job_id, job));
    return Array.from(next.values());
  }

  function inboxCursorForSessions(items: AgentSession[]) {
    if (items.length === 0) return '';
    let tail = items[0]!;
    for (let index = 1; index < items.length; index += 1) {
      const candidate = items[index]!;
      const tsOrder = compareCursorTimestamps(candidate.updated_at ?? '', tail.updated_at ?? '');
      if (
        tsOrder > 0 ||
        (tsOrder === 0 && compareCursorCodepoints(candidate.session_id, tail.session_id) > 0)
      ) {
        tail = candidate;
      }
    }
    return `${tail.updated_at ?? ''}|${tail.session_id}`;
  }

  function timelineCursorForItems(items: AgentTimelineItem[]) {
    const itemUpdatedAt = (item: AgentTimelineItem) => (item as AgentTimelineItem & { updated_at?: string }).updated_at ?? '';
    const ordered = items
      .filter((item) => Number.isFinite(new Date(itemUpdatedAt(item)).getTime()))
      .slice()
      .sort((left, right) => {
        const leftTime = new Date(itemUpdatedAt(left)).getTime();
        const rightTime = new Date(itemUpdatedAt(right)).getTime();
        return leftTime === rightTime ? timelineSeq(left) - timelineSeq(right) : leftTime - rightTime;
      });
    const tail = ordered[ordered.length - 1];
    return tail ? `${itemUpdatedAt(tail)}|${timelineSeq(tail)}` : '';
  }

  function permissionCursorForItems(items: AgentPermission[]) {
    if (items.length === 0) return '';
    const ordered = items
      .slice()
      .sort((left, right) => {
        const leftTime = new Date(left.resolved_at ?? left.created_at).getTime();
        const rightTime = new Date(right.resolved_at ?? right.created_at).getTime();
        return leftTime === rightTime
          ? left.permission_id.localeCompare(right.permission_id)
          : leftTime - rightTime;
      });
    const tail = ordered[ordered.length - 1];
    return `${tail.resolved_at ?? tail.created_at}|${tail.permission_id}`;
  }

  function getInboxScopeKey(archiveView: SessionArchiveView, scopePrefix = syncScopePrefixRef.current) {
    return `${scopePrefix}|${archiveView}`;
  }

  async function drainInboxSyncPages(
    archiveView: SessionArchiveView,
    initialCursor: string,
    requestScopePrefix: string,
    scopeKey: string,
    options: LoadInboxDeltaOptions = {},
  ): Promise<{
    cursor: string;
    items: AgentSession[];
    removedSessionIds: string[];
    authorizedSessionIds: string[] | null | undefined;
    consistentAuthorizedIds: Set<string> | null;
    fullScanConsistentAuthorizedIds: Set<string> | null;
    page1StreamCursor: string | null;
    candidateAclToken: string;
    omittedPage1RequiresContinuationAuth: boolean;
    terminatedByCycle: boolean;
    lastPayload: InboxSyncPayload;
  }> {
    let cursor = initialCursor;
    const seenCursors = new Set<string>();
    if (initialCursor) {
      seenCursors.add(initialCursor);
    }
    const isColdOrResync =
      initialCursor === '' ||
      !inboxBootstrappedByScopeRef.current[scopeKey] ||
      Boolean(options.forceFullAclSync) ||
      Boolean(options.fullScan) ||
      forceFullAclOnNextSyncRef.current;
    const pendingBuilder = pendingWarmAuthSetBuilderRef.current[scopeKey];
    if (pendingBuilder) {
      delete pendingWarmAuthSetBuilderRef.current[scopeKey];
      provenAuthorizedByScopeRef.current[scopeKey] ??= pendingBuilder();
      checkedAuthorizedByScopeRef.current[scopeKey] ??= pendingBuilder();
    }
    const existingProvenSet = provenAuthorizedByScopeRef.current[scopeKey];
    const callerProvenAclToken =
      !isColdOrResync && aclTokenByScopeRef.current[scopeKey] && existingProvenSet
        ? aclTokenByScopeRef.current[scopeKey]!
        : '';
    const callerProvenAuthorized = existingProvenSet ? new Set(existingProvenSet) : null;
    const preferInPlaceAuthReconcile =
      Boolean(options.inPlaceReconcile) || typeof globalThis.EventSource === 'function';

    let aggregatedItems: AgentSession[] = [];
    const aggregatedRemoved = new Set<string>();
    let latestAuthorizedIds: string[] | null | undefined = undefined;
    let consistentAuthSet: Set<string> | null | undefined = undefined;
    let terminatedByCycle = false;
    let page1StreamCursor: string | null = null;
    let candidateAclToken = '';
    let omittedPage1RequiresContinuationAuth = false;
    let lastPayload: InboxSyncPayload | null = null;

    const purgeRevokedFromLocalCache = (authorized: ReadonlySet<string>) => {
      if (syncScopePrefixRef.current !== requestScopePrefix) return;
      if (sessionsRef.current.some((session) => !authorized.has(session.session_id))) {
        const filteredSessionsList = sessionsRef.current.filter((session) => authorized.has(session.session_id));
        sessionsRef.current = filteredSessionsList;
        setSessions(filteredSessionsList);
      }
      const cachedTimelineKeys = Object.keys(timelineBySessionRef.current);
      if (cachedTimelineKeys.some((id) => !authorized.has(id))) {
        setTimelineBySession((current) => {
          const next: Record<string, AgentTimelineItem[]> = {};
          for (const [id, items] of Object.entries(current)) {
            if (authorized.has(id)) {
              next[id] = items;
            }
          }
          timelineBySessionRef.current = next;
          return next;
        });
      }
      if (selectedIdRef.current && !authorized.has(selectedIdRef.current)) {
        const nextSelected =
          sessionsRef.current.find((session) => (session.session_role ?? 'primary') !== 'subagent')?.session_id ??
          sessionsRef.current[0]?.session_id ??
          null;
        selectedIdRef.current = nextSelected;
        setSelectedId(nextSelected);
      }
    };

    for (let page = 0; ; page += 1) {
      const prevCursor = cursor;
      // Rule 1 & Rule 2: Cold fetch, recovery resync, and ANY continuation page (page > 0) MUST send known_acl_token = "".
      const pageKnownAclToken = page === 0 ? callerProvenAclToken : '';
      const path = buildInboxSyncUrl({
        archived: archiveView === 'archived',
        cursor: prevCursor || undefined,
        known_acl_token: pageKnownAclToken || undefined,
      });
      const pagePayload = await apiGet<InboxSyncPayload>(path);
      if (syncScopePrefixRef.current !== requestScopePrefix) {
        throw new DOMException('Sync scope changed', 'AbortError');
      }
      lastPayload = pagePayload;

      // Pin Page 1's pre-query stream_cursor as the round's sync anchor so mid-pagination mutations are never skipped.
      if (page === 0 && typeof pagePayload.stream_cursor === 'string') {
        page1StreamCursor = pagePayload.stream_cursor;
      }

      const rawPageItems = Array.isArray(pagePayload.items)
        ? pagePayload.items
        : Array.isArray(pagePayload.sessions)
          ? pagePayload.sessions
          : [];

      let pageAuthSet: Set<string> | null = null;
      if (pagePayload.authorized_session_ids_omitted === true) {
        // Rule 2 & Rule 3: authorized_session_ids_omitted === true preserves proven set; never treat omitted as [] revocation!
        if (callerProvenAuthorized !== null) {
          latestAuthorizedIds = Array.from(callerProvenAuthorized);
          pageAuthSet = new Set(callerProvenAuthorized);
          candidateAclToken =
            typeof pagePayload.acl_token === 'string' && pagePayload.acl_token.length > 0
              ? pagePayload.acl_token
              : callerProvenAclToken;
          if (page === 0 && pagePayload.has_more === true) {
            omittedPage1RequiresContinuationAuth = true;
          }
          if (consistentAuthSet === undefined) {
            consistentAuthSet = new Set(callerProvenAuthorized);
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
        latestAuthorizedIds = pagePayload.authorized_session_ids;
        candidateAclToken = typeof pagePayload.acl_token === 'string' ? pagePayload.acl_token : '';
        const authorized = new Set(pagePayload.authorized_session_ids);
        pageAuthSet = authorized;
        if (syncScopePrefixRef.current === requestScopePrefix) {
          const persistedChecked = checkedAuthorizedByScopeRef.current[scopeKey];
          if (persistedChecked) {
            for (const prevId of Array.from(persistedChecked)) {
              if (!authorized.has(prevId)) {
                persistedChecked.delete(prevId);
              }
            }
          }
        }
        for (const existing of aggregatedItems) {
          if (!authorized.has(existing.session_id)) {
            aggregatedRemoved.add(existing.session_id);
          }
        }
        aggregatedItems = aggregatedItems.filter((existing) => authorized.has(existing.session_id));

        const cachedIds = [
          ...sessionsRef.current.map((session) => session.session_id),
          ...Object.keys(timelineBySessionRef.current),
        ];
        if (cachedIds.some((id) => !authorized.has(id))) {
          for (const id of cachedIds) {
            if (!authorized.has(id)) {
              aggregatedRemoved.add(id);
            }
          }
          purgeRevokedFromLocalCache(authorized);
          if (!preferInPlaceAuthReconcile) {
            delete aclTokenByScopeRef.current[scopeKey];
            delete provenAuthorizedByScopeRef.current[scopeKey];
            invalidateAccessContext();
            throw new DOMException('Access context changed', 'AbortError');
          }
        }
        if (consistentAuthSet === undefined) {
          consistentAuthSet = new Set(pagePayload.authorized_session_ids);
        } else if (consistentAuthSet !== null) {
          for (const id of Array.from(consistentAuthSet)) {
            if (!authorized.has(id)) {
              consistentAuthSet.delete(id);
            }
          }
        }
      } else {
        consistentAuthSet = null;
        candidateAclToken = '';
        if (pagePayload.authorized_session_ids === null) {
          latestAuthorizedIds = null;
        }
      }

      if (Array.isArray(pagePayload.removed_session_ids) && pagePayload.removed_session_ids.length > 0) {
        pagePayload.removed_session_ids.forEach((id) => aggregatedRemoved.add(id));
      }
      if (rawPageItems.length > 0) {
        for (const item of rawPageItems) {
          if (pageAuthSet && !pageAuthSet.has(item.session_id)) {
            aggregatedRemoved.add(item.session_id);
            continue;
          }
          aggregatedRemoved.delete(item.session_id);
          aggregatedItems.push(item);
        }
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
      } else {
        const untimestampedFixtureEmptyDelta =
          page === 0 &&
          prevCursor.startsWith('|') &&
          rawPageItems.length === 0 &&
          (pagePayload.removed_session_ids?.length ?? 0) === 0;
        if (untimestampedFixtureEmptyDelta || !nextCursor || nextCursor === prevCursor) {
          break;
        }
        if (seenCursors.has(nextCursor)) {
          terminatedByCycle = true;
          break;
        }
      }
      seenCursors.add(nextCursor);
    }

    const finalAuthorizedSet = Array.isArray(latestAuthorizedIds) ? new Set(latestAuthorizedIds) : null;
    if (finalAuthorizedSet) {
      for (const item of aggregatedItems) {
        if (!finalAuthorizedSet.has(item.session_id)) {
          aggregatedRemoved.add(item.session_id);
        }
      }
    }
    const filteredItems = aggregatedItems.filter(
      (item) => !aggregatedRemoved.has(item.session_id) && (!finalAuthorizedSet || finalAuthorizedSet.has(item.session_id)),
    );
    const consistentAuthorizedIds = consistentAuthSet instanceof Set ? consistentAuthSet : null;
    const fullScanConsistentAuthorizedIds =
      initialCursor === '' && !terminatedByCycle && consistentAuthorizedIds !== null
        ? consistentAuthorizedIds
        : null;

    const fallbackPayload: InboxSyncPayload = lastPayload ?? {
      archived: archiveView === 'archived',
      cursor,
      has_more: false,
      items: [],
      removed_session_ids: [],
    };
    return {
      cursor,
      items: filteredItems,
      removedSessionIds: Array.from(aggregatedRemoved),
      authorizedSessionIds: latestAuthorizedIds,
      consistentAuthorizedIds,
      fullScanConsistentAuthorizedIds,
      page1StreamCursor,
      candidateAclToken,
      omittedPage1RequiresContinuationAuth,
      terminatedByCycle,
      lastPayload: fallbackPayload,
    };
  }

  async function fallbackListSessionsForInbox(
    archiveView: SessionArchiveView,
    scopeKey: string,
    requestScopePrefix: string,
  ): Promise<InboxSyncPayload> {
    const fallbackPath = `/api/sessions?archived=${archiveView === 'archived' ? 'true' : 'false'}&include_subagents=true`;
    const listed = await apiGet<{ items: AgentSession[] }>(fallbackPath);
    if (syncScopePrefixRef.current !== requestScopePrefix) {
      throw new DOMException('Sync scope changed', 'AbortError');
    }
    const fullItems = Array.isArray(listed.items) ? listed.items : [];
    const presentIds = new Set(fullItems.map((session) => session.session_id));
    const removedIds = sessionsRef.current
      .filter((session) => !presentIds.has(session.session_id))
      .map((session) => session.session_id);
    const computedCursor = inboxCursorForSessions(fullItems);
    inboxCursorByScopeRef.current[scopeKey] = computedCursor;
    checkedAuthorizedByScopeRef.current[scopeKey] = new Set(presentIds);
    inboxBootstrappedByScopeRef.current[scopeKey] = true;

    if (syncScopePrefixRef.current === requestScopePrefix && sessionArchiveViewRef.current === archiveView) {
      if (removedIds.length > 0) {
        const removedLookup = new Set(removedIds);
        setTimelineBySession((current) => {
          const next = { ...current };
          let changed = false;
          for (const id of removedIds) {
            if (id in next) {
              delete next[id];
              changed = true;
            }
          }
          if (changed) timelineBySessionRef.current = next;
          return changed ? next : current;
        });
        if (selectedIdRef.current && removedLookup.has(selectedIdRef.current)) {
          const fallbackSelected =
            fullItems.find((session) => (session.session_role ?? 'primary') !== 'subagent')?.session_id ??
            fullItems[0]?.session_id ??
            null;
          selectedIdRef.current = fallbackSelected;
          setSelectedId(fallbackSelected);
        }
      }
      if (archiveView === 'active' && serverNotifications === null) {
        alertNewNeedsReplySessions(
          fullItems.filter((session) => (session.session_role ?? 'primary') !== 'subagent'),
          permissions,
        );
      }
      sessionsRef.current = fullItems;
      setSessions(fullItems);
    }

    return {
      archived: archiveView === 'archived',
      cursor: computedCursor,
      has_more: false,
      items: fullItems,
      removed_session_ids: removedIds,
    };
  }

  async function loadInboxDelta(
    archiveView: SessionArchiveView = sessionArchiveView,
    options: LoadInboxDeltaOptions = {},
  ) {
    const requestScopePrefix = syncScopePrefixRef.current;
    const scopeKey = getInboxScopeKey(archiveView, requestScopePrefix);
    const existingInFlight = inboxInFlightByScopeRef.current[scopeKey];
    if (existingInFlight) {
      if (!options.forceFullAclSync && !options.fullScan && !options.inPlaceReconcile) {
        return existingInFlight;
      }
      await existingInFlight.catch(() => undefined);
    }

    const preferInPlaceAuthReconcile =
      Boolean(options.inPlaceReconcile) || typeof globalThis.EventSource === 'function';

    const task = (async (): Promise<InboxSyncPayload> => {
      if (inboxUnsupportedByScopeRef.current[scopeKey]) {
        const fallback = await fallbackListSessionsForInbox(archiveView, scopeKey, requestScopePrefix);
        if (!options.deferStreamCursorPromotion && syncScopePrefixRef.current === requestScopePrefix) {
          setStreamBaselineReady(true);
        }
        return fallback;
      }
      try {
        const startCursor = options.fullScan ? '' : (inboxCursorByScopeRef.current[scopeKey] ?? '');
        const drained = await drainInboxSyncPages(
          archiveView,
          startCursor,
          requestScopePrefix,
          scopeKey,
          options,
        );
        let roundPage1StreamCursor = drained.page1StreamCursor;
        let latestCandidateAclToken = drained.candidateAclToken;
        let roundTerminatedByCycle = drained.terminatedByCycle;
        let finalCursor = drained.cursor;
        let accumulatedItems: AgentSession[] = [];
        const finalRemovedSet = new Set<string>();
        let effectiveAuthorizedIds = undefined as string[] | null | undefined;
        let lastPayload = drained.lastPayload;
        const accountedSet = new Set<string>(checkedAuthorizedByScopeRef.current[scopeKey] ?? []);

        const applyDrainStep = (
          stepStartCursor: string,
          step: Awaited<ReturnType<typeof drainInboxSyncPages>>,
        ) => {
          lastPayload = step.lastPayload;
          latestCandidateAclToken = step.candidateAclToken;
          if (step.terminatedByCycle) {
            roundTerminatedByCycle = true;
          }
          if (roundPage1StreamCursor === null && step.page1StreamCursor !== null) {
            roundPage1StreamCursor = step.page1StreamCursor;
          }
          const stepReturnedIds = new Set(step.items.map((item) => item.session_id));
          for (const removedId of step.removedSessionIds) {
            finalRemovedSet.add(removedId);
          }
          if (step.consistentAuthorizedIds !== null) {
            for (const priorItem of accumulatedItems) {
              if (!step.consistentAuthorizedIds.has(priorItem.session_id) && !stepReturnedIds.has(priorItem.session_id)) {
                finalRemovedSet.add(priorItem.session_id);
              }
            }
            accumulatedItems = accumulatedItems.filter(
              (priorItem) => step.consistentAuthorizedIds!.has(priorItem.session_id) || stepReturnedIds.has(priorItem.session_id),
            );
          }
          for (const item of step.items) {
            finalRemovedSet.delete(item.session_id);
            accumulatedItems.push(item);
          }
          if (Array.isArray(step.authorizedSessionIds)) {
            effectiveAuthorizedIds = step.authorizedSessionIds;
          } else if (step.authorizedSessionIds === null) {
            effectiveAuthorizedIds = null;
          }

          if (Array.isArray(effectiveAuthorizedIds)) {
            const authSet = new Set(effectiveAuthorizedIds);
            const cachedIds = [
              ...sessionsRef.current.map((session) => session.session_id),
              ...Object.keys(timelineBySessionRef.current),
            ];
            if (cachedIds.some((id) => !authSet.has(id))) {
              for (const id of cachedIds) {
                if (!authSet.has(id)) {
                  finalRemovedSet.add(id);
                }
              }
              if (!preferInPlaceAuthReconcile) {
                delete aclTokenByScopeRef.current[scopeKey];
                delete provenAuthorizedByScopeRef.current[scopeKey];
                invalidateAccessContext();
                throw new DOMException('Access context changed', 'AbortError');
              }
            }
            for (const item of accumulatedItems) {
              if (!authSet.has(item.session_id)) {
                finalRemovedSet.add(item.session_id);
              }
            }
            accumulatedItems = accumulatedItems.filter(
              (item) => authSet.has(item.session_id) && !finalRemovedSet.has(item.session_id),
            );

            const deltaRemovedLookup = stepStartCursor !== '' ? new Set(step.removedSessionIds) : null;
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
              if (authSet.has(returnedId) && !finalRemovedSet.has(returnedId)) {
                accountedSet.add(returnedId);
              }
            }
            if (step.consistentAuthorizedIds !== null) {
              for (const session of sessionsRef.current) {
                const id = session.session_id;
                if (step.consistentAuthorizedIds.has(id) && authSet.has(id) && !finalRemovedSet.has(id)) {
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
            accumulatedItems = accumulatedItems.filter((item) => !finalRemovedSet.has(item.session_id));
          }

          if (step.cursor && (!finalCursor || compareInboxCursors(step.cursor, finalCursor) > 0)) {
            finalCursor = step.cursor;
          }
        };

        applyDrainStep(startCursor, drained);

        let needsAuthoritativeCatchUp = drained.omittedPage1RequiresContinuationAuth;

        // Whenever ANY authorized ID is not yet proven accounted-for in this archive view
        // (including mid-drain grants arriving on Page 2..N of a cursor="" scan or re-grants),
        // or if Page 1 omitted authorized_session_ids on a multi-page response without authoritative continuation,
        // run bounded catch-up scans from cursor="" with known_acl_token = ""!
        const maxCatchUpPasses = 2;
        for (let pass = 0; pass < maxCatchUpPasses; pass += 1) {
          const unaccountedGrants = Array.isArray(effectiveAuthorizedIds)
            ? effectiveAuthorizedIds.filter((id) => !accountedSet.has(id))
            : [];
          if (!needsAuthoritativeCatchUp && unaccountedGrants.length === 0) break;
          needsAuthoritativeCatchUp = false;
          const catchUp = await drainInboxSyncPages(archiveView, '', requestScopePrefix, scopeKey, {
            ...options,
            forceFullAclSync: true,
          });
          applyDrainStep('', catchUp);
        }

        if (startCursor === '' && !roundTerminatedByCycle) {
          const fullScanIds = new Set(accumulatedItems.map((item) => item.session_id));
          for (const existing of sessionsRef.current) {
            if (!fullScanIds.has(existing.session_id)) {
              finalRemovedSet.add(existing.session_id);
            }
          }
        }

        // Atomically promote (aclToken, fullAuthorizedSessionIdSet, page1StreamCursor) ONLY after final page & catch-up succeed!
        checkedAuthorizedByScopeRef.current[scopeKey] = accountedSet;
        inboxBootstrappedByScopeRef.current[scopeKey] = true;
        forceFullAclOnNextSyncRef.current = false;
        if (!roundTerminatedByCycle && Array.isArray(effectiveAuthorizedIds)) {
          provenAuthorizedByScopeRef.current[scopeKey] = new Set(effectiveAuthorizedIds);
          aclTokenByScopeRef.current[scopeKey] = latestCandidateAclToken;
        } else {
          delete provenAuthorizedByScopeRef.current[scopeKey];
          delete aclTokenByScopeRef.current[scopeKey];
        }
        if (!options.deferStreamCursorPromotion && syncScopePrefixRef.current === requestScopePrefix) {
          if (!roundTerminatedByCycle && roundPage1StreamCursor !== null) {
            streamAnchorCursorRef.current = roundPage1StreamCursor;
            setStreamAnchorCursor(roundPage1StreamCursor);
          }
          setStreamBaselineReady(true);
        }

        const finalRemovedIds = Array.from(finalRemovedSet);
        inboxCursorByScopeRef.current[scopeKey] = finalCursor;
        const mergedPayload: InboxSyncPayload = {
          ...lastPayload,
          cursor: finalCursor,
          has_more: false,
          items: accumulatedItems,
          removed_session_ids: finalRemovedIds,
          ...(roundPage1StreamCursor !== null ? { stream_cursor: roundPage1StreamCursor } : {}),
        };

        if (syncScopePrefixRef.current !== requestScopePrefix || sessionArchiveViewRef.current !== archiveView) {
          return mergedPayload;
        }
        const effectiveAuthFilter = Array.isArray(effectiveAuthorizedIds) ? new Set(effectiveAuthorizedIds) : null;
        const hasLocalRevocation =
          effectiveAuthFilter !== null &&
          sessionsRef.current.some((session) => !effectiveAuthFilter.has(session.session_id));
        if (accumulatedItems.length === 0 && finalRemovedIds.length === 0 && !hasLocalRevocation) {
          return mergedPayload;
        }
        const merged = mergeSessionList(sessionsRef.current, accumulatedItems, finalRemovedIds).filter(
          (session) => !effectiveAuthFilter || effectiveAuthFilter.has(session.session_id),
        );
        if (finalRemovedIds.length > 0 || hasLocalRevocation) {
          const survivingLookup = new Set(merged.map((session) => session.session_id));
          setTimelineBySession((current) => {
            const next: Record<string, AgentTimelineItem[]> = {};
            let changed = false;
            for (const [id, items] of Object.entries(current)) {
              if (survivingLookup.has(id) && (!effectiveAuthFilter || effectiveAuthFilter.has(id))) {
                next[id] = items;
              } else {
                changed = true;
              }
            }
            if (changed) timelineBySessionRef.current = next;
            return changed ? next : current;
          });
          if (selectedIdRef.current && !survivingLookup.has(selectedIdRef.current)) {
            const fallbackSelected =
              merged.find((session) => (session.session_role ?? 'primary') !== 'subagent')?.session_id ??
              merged[0]?.session_id ??
              null;
            selectedIdRef.current = fallbackSelected;
            setSelectedId(fallbackSelected);
          }
        }
        if (archiveView === 'active' && serverNotifications === null) {
          alertNewNeedsReplySessions(merged, permissions);
        }
        setSessions((current) => {
          const next = mergeSessionList(current, accumulatedItems, finalRemovedIds).filter(
            (session) => !effectiveAuthFilter || effectiveAuthFilter.has(session.session_id),
          );
          sessionsRef.current = next;
          return next;
        });
        return mergedPayload;
      } catch (error) {
        const status =
          error instanceof AgentHubApiError
            ? error.status
            : (error as { status?: number } | null | undefined)?.status;
        const code =
          error instanceof AgentHubApiError
            ? error.code
            : (error as { code?: string | null } | null | undefined)?.code;
        if ((status === 404 || status === 405 || status === 501) && code !== 'RESOURCE_ACCESS_DENIED') {
          inboxUnsupportedByScopeRef.current[scopeKey] = true;
          const fallback = await fallbackListSessionsForInbox(archiveView, scopeKey, requestScopePrefix);
          if (!options.deferStreamCursorPromotion && syncScopePrefixRef.current === requestScopePrefix) {
            setStreamBaselineReady(true);
          }
          return fallback;
        }
        // Any mid-drain failure forces full ACL verification on the next retry.
        delete aclTokenByScopeRef.current[scopeKey];
        throw error;
      }
    })();

    inboxInFlightByScopeRef.current[scopeKey] = task;
    try {
      return await task;
    } finally {
      if (inboxInFlightByScopeRef.current[scopeKey] === task) {
        delete inboxInFlightByScopeRef.current[scopeKey];
      }
    }
  }

  async function loadPermissionDelta() {
    const params = new URLSearchParams();
    if (permissionCursorRef.current) params.set('cursor', permissionCursorRef.current);
    const path = params.toString() ? `/api/sync/permissions?${params.toString()}` : '/api/sync/permissions';
    const payload = await apiGet<PermissionSyncPayload>(path);
    permissionCursorRef.current = payload.cursor;
    if (payload.items.length === 0) return;
    setPermissions((current) => {
      const next = mergePermissions(current, payload.items);
      if (serverNotifications === null) alertNewPendingPermissions(next);
      return next;
    });
  }

  async function sealSessionTimelineViaSync(
    sessionId: string,
    options: {
      sourceOwner?: SourceOwnerV2 | null;
      countAsFreshRefillWrite?: boolean;
    } = {},
  ): Promise<SessionSyncPayload | null> {
    const owner = options.sourceOwner ?? activeSourceOwnerRef.current;
    if (options.countAsFreshRefillWrite) {
      bumpCacheMetric('timelineBackfillRequests');
    }
    const payload = await apiGet<SessionSyncPayload>(
      `/api/sync/session/${encodeURIComponent(sessionId)}?after_seq=0&limit=200`,
    );
    const keepPinnedToBottom =
      selectedIdRef.current === sessionId &&
      (transcriptPinnedToBottomRef.current || transcriptNearBottom());
    setSessions((current) => {
      const next = mergeSessionList(current, [payload.session], []);
      sessionsRef.current = next;
      return next;
    });
    setJobs((current) => replaceSessionJobs(current, sessionId, payload.jobs));
    const replacedItems = mergeServerTimeline(sessionId, [], payload.items);
    if (keepPinnedToBottom) {
      shouldScrollTranscriptToBottomRef.current = true;
    }
    setTimelineBySession((current) => {
      const next = { ...current, [sessionId]: replacedItems };
      timelineBySessionRef.current = next;
      return next;
    });
    setTimelineHasOlder((current) => ({
      ...current,
      [sessionId]: Boolean(payload.has_more),
    }));
    const explicitCursor = extractExplicitNextAfterCursor(payload);
    sessionAfterSeqRef.current[sessionId] = payload.next_after_seq;
    sessionAfterCursorRef.current[sessionId] =
      explicitCursor !== undefined ? explicitCursor : timelineCursorForItems(payload.items);
    if (isTd2DigestString(payload.timeline_digest)) {
      selectedTimelineDigestRef.current[sessionId] = payload.timeline_digest;
    } else {
      delete selectedTimelineDigestRef.current[sessionId];
    }
    sessionDeltaSyncedAtRef.current[sessionId] = {
      at: Date.now(),
      summaryKey: sessionSummarySignature(payload.session),
    };

    if (owner && cachePolicyRef.current === 'allowed') {
      const persisted = await persistTimelineInScope({
        sourceOwner: owner,
        sessionId,
        parentSessionId: payload.session.parent_session_id ?? null,
        rawItems: payload.items,
        isSingleFullSessionSync: true,
        hasMore: Boolean(payload.has_more),
        timelineDigest: payload.timeline_digest,
        nextAfterSeq: payload.next_after_seq,
        nextAfterCursor: explicitCursor ?? '',
        countAsFreshRefillWrite: options.countAsFreshRefillWrite,
      });
      owner.reqStartManifestRev = Math.max(owner.reqStartManifestRev, persisted.manifestRev);
      if (persisted.sealedComplete && isTd2DigestString(payload.timeline_digest)) {
        sealedTimelineDigestBySessionRef.current[sessionId] = payload.timeline_digest;
      } else {
        delete sealedTimelineDigestBySessionRef.current[sessionId];
      }
    }
    if (keepPinnedToBottom) {
      window.setTimeout(() => scrollTranscriptToBottom('auto'), 0);
    }
    return payload;
  }

  async function loadSessionDelta(sessionId: string) {
    let afterSeq = sessionAfterSeqRef.current[sessionId] ?? 0;
    const storedCursor = sessionAfterCursorRef.current[sessionId];
    let cursor =
      storedCursor !== undefined
        ? storedCursor
        : timelineCursorForItems(timelineBySessionRef.current[sessionId] ?? []);
    let payload: SessionSyncPayload | null = null;
    let items: AgentTimelineItem[] = [];
    let jobs: Job[] = [];
    const maxPages = 5;

    const sealedDigest = sealedTimelineDigestBySessionRef.current[sessionId];
    if (
      cachePolicyRef.current === 'allowed' &&
      activeSourceOwnerRef.current &&
      isTd2DigestString(sealedDigest)
    ) {
      const params = new URLSearchParams();
      if (cursor) params.set('cursor', cursor);
      if (afterSeq > 0) params.set('after_seq', String(afterSeq));
      const firstPage = await apiGet<SessionSyncPayload>(
        `/api/sync/session/${encodeURIComponent(sessionId)}?${params.toString()}`,
      );
      const decision = evaluateOnlineSessionDeltaAgainstSealedCache({
        storedTimelineDigest: sealedDigest,
        currentMemoryItems: timelineBySessionRef.current[sessionId] ?? [],
        deltaResponse: firstPage,
      });
      if (decision.branch === 'O1_reseed_replace') {
        const owner = activeSourceOwnerRef.current;
        if (owner) {
          const delRes = await deleteSingleTimelineFromScopeTx({ sourceOwner: owner, sessionId });
          owner.reqStartManifestRev = Math.max(owner.reqStartManifestRev, delRes.manifestRev);
        }
        delete sealedTimelineDigestBySessionRef.current[sessionId];
        const reseeded = await sealSessionTimelineViaSync(sessionId);
        if (reseeded) return reseeded;
      } else if (decision.branch === 'O2_zero_change_keep_sealed') {
        const explicitC = extractExplicitNextAfterCursor(firstPage);
        sessionAfterSeqRef.current[sessionId] = firstPage.next_after_seq;
        if (explicitC !== undefined) {
          sessionAfterCursorRef.current[sessionId] = explicitC;
        }
        setSessions((current) => {
          const next = mergeSessionList(current, [firstPage.session], []);
          sessionsRef.current = next;
          return next;
        });
        setJobs((current) => replaceSessionJobs(current, sessionId, firstPage.jobs));
        sessionDeltaSyncedAtRef.current[sessionId] = {
          at: Date.now(),
          summaryKey: sessionSummarySignature(firstPage.session),
        };
        return firstPage;
      } else {
        const explicitC = extractExplicitNextAfterCursor(firstPage);
        sessionAfterSeqRef.current[sessionId] = firstPage.next_after_seq;
        if (explicitC !== undefined) {
          sessionAfterCursorRef.current[sessionId] = explicitC;
        }
        setSessions((current) => {
          const next = mergeSessionList(current, [firstPage.session], []);
          sessionsRef.current = next;
          return next;
        });
        setJobs((current) => replaceSessionJobs(current, sessionId, firstPage.jobs));
        setTimelineBySession((current) => {
          const next = {
            ...current,
            [sessionId]: mergeServerTimeline(sessionId, [], decision.dedupedMemoryItems),
          };
          timelineBySessionRef.current = next;
          return next;
        });
        sessionDeltaSyncedAtRef.current[sessionId] = {
          at: Date.now(),
          summaryKey: sessionSummarySignature(firstPage.session),
        };
        return {
          ...firstPage,
          items: decision.dedupedMemoryItems,
        };
      }
    }

    for (let page = 0; page < maxPages; page += 1) {
      const params = new URLSearchParams();
      if (cursor) params.set('cursor', cursor);
      if (afterSeq > 0) params.set('after_seq', String(afterSeq));
      const pagePayload = await apiGet<SessionSyncPayload>(`/api/sync/session/${encodeURIComponent(sessionId)}?${params.toString()}`);
      payload = pagePayload;
      items = [...items, ...pagePayload.items];
      jobs = pagePayload.jobs;
      const explicitNextCursor = extractExplicitNextAfterCursor(pagePayload);
      const nextCursor = explicitNextCursor !== undefined ? explicitNextCursor : cursor;
      const nextAfterSeq = pagePayload.next_after_seq;
      const canContinueWithCursor = Boolean(cursor) && Boolean(nextCursor) && nextCursor !== cursor;
      const canContinueWithSeq = !cursor && nextAfterSeq > afterSeq;
      cursor = nextCursor;
      afterSeq = nextAfterSeq;
      if (!pagePayload.has_more || (!canContinueWithCursor && !canContinueWithSeq)) break;
    }

    if (!payload) {
      throw new Error('Session sync returned no payload');
    }
    const keepPinnedToBottom =
      selectedIdRef.current === sessionId && (transcriptPinnedToBottomRef.current || transcriptNearBottom());
    setSessions((current) => {
      const next = mergeSessionList(current, [payload.session], []);
      sessionsRef.current = next;
      return next;
    });
    setJobs((current) => replaceSessionJobs(current, sessionId, jobs));
    if (items.length > 0) {
      if (keepPinnedToBottom) {
        shouldScrollTranscriptToBottomRef.current = true;
      }
      setTimelineBySession((current) => ({
        ...current,
        [sessionId]: mergeServerTimeline(sessionId, current[sessionId] ?? [], items),
      }));
      timelineBySessionRef.current = {
        ...timelineBySessionRef.current,
        [sessionId]: mergeServerTimeline(sessionId, timelineBySessionRef.current[sessionId] ?? [], items),
      };
      if (keepPinnedToBottom) {
        window.setTimeout(() => scrollTranscriptToBottom('auto'), 0);
      }
    }
    sessionAfterSeqRef.current[sessionId] = afterSeq;
    const explicitFinal = extractExplicitNextAfterCursor(payload);
    sessionAfterCursorRef.current[sessionId] =
      explicitFinal !== undefined
        ? explicitFinal
        : cursor || sessionAfterCursorRef.current[sessionId] || '';
    sessionDeltaSyncedAtRef.current[sessionId] = {
      at: Date.now(),
      summaryKey: sessionSummarySignature(payload.session),
    };
    return {
      ...payload,
      items,
      jobs,
      next_after_seq: afterSeq,
      next_after_cursor: sessionAfterCursorRef.current[sessionId],
      has_more: payload.has_more,
    };
  }

  async function loadSyncStatus(sessionId: string | null) {
    const params = new URLSearchParams();
    if (sessionArchiveView === 'archived') params.set('archived', 'true');
    if (sessionId) params.set('selected_session_id', sessionId);
    const path = params.toString() ? `/api/sync/status?${params.toString()}` : '/api/sync/status';
    return apiGet<SyncStatusPayload>(path);
  }

  async function refreshSelectedTimelineIfDigestChanged(sessionId: string, options: { allowFullReload?: boolean } = {}) {
    const statusPayload = await loadSyncStatus(sessionId);
    const nextDigest = statusPayload.selected_timeline_digest || '';
    if (!nextDigest) return;
    const previousDigest = selectedTimelineDigestRef.current[sessionId];
    const hasLoadedTimeline = Boolean(timelineBySessionRef.current[sessionId]);
    if (
      options.allowFullReload &&
      ((previousDigest && previousDigest !== nextDigest) || (!previousDigest && hasLoadedTimeline))
    ) {
      await loadTimelineForSession(sessionId, { force: true });
    }
    selectedTimelineDigestRef.current[sessionId] = nextDigest;
  }

  async function loadEvents() {
    if (eventsLoadingRef.current) return;
    eventsLoadingRef.current = true;
    try {
      const payload = await apiGet<{ items: Event[] }>('/api/events');
      setEvents(payload.items);
    } finally {
      eventsLoadingRef.current = false;
    }
  }

  function openTaskComposer() {
    if (!canOperate(user)) return;
    const worker = workers[0];
    setTaskDraft({
      title: '',
      brief_markdown: '',
      success_criteria_markdown: pickLocale(locale, TASK_TEMPLATES[1].criteriaZh, TASK_TEMPLATES[1].criteriaEn),
      target_worker_id: worker?.worker_id ?? '',
      backend: worker?.reachable_backends?.[0] ?? 'codex',
      workspace_root: worker?.workspace_roots?.[0] ?? '',
      template_key: 'implement_feature',
      authority_preset: 'feature',
      relevant_paths: '',
    });
    setTaskComposerOpen(true);
  }

  async function openTask(taskId: string) {
    selectedTaskIdRef.current = taskId;
    setSelectedTaskId(taskId);
    const detail = await apiGet<TaskDetail>(`/api/tasks/${taskId}`);
    setTaskDetail(detail);
  }

  async function loadTasks() {
    const payload = await apiGet<{ items: AgentTask[] }>('/api/tasks');
    setTasks(payload.items);
    const currentTaskId = selectedTaskIdRef.current;
    const nextTaskId = currentTaskId && payload.items.some((task) => task.task_id === currentTaskId)
      ? currentTaskId
      : payload.items[0]?.task_id ?? null;
    selectedTaskIdRef.current = nextTaskId;
    setSelectedTaskId(nextTaskId);
    if (nextTaskId) {
      const detail = await apiGet<TaskDetail>(`/api/tasks/${nextTaskId}`);
      setTaskDetail(detail);
    } else {
      setTaskDetail(null);
    }
  }

  async function handleCreateTask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canOperate(user)) return;
    const payload = await apiPost<{ task: AgentTask; job?: Job }>(
      '/api/tasks',
      {
        title: taskDraft.title,
        brief_markdown: taskDraft.brief_markdown,
        success_criteria_markdown: taskDraft.success_criteria_markdown,
        target_worker_id: taskDraft.target_worker_id,
        backend: taskDraft.backend,
        workspace_root: taskDraft.workspace_root,
        template_key: taskDraft.template_key,
        authority_preset: taskDraft.authority_preset,
        relevant_paths: taskDraft.relevant_paths
          .split(/\r?\n/)
          .map((path) => path.trim())
          .filter(Boolean),
        namespace: 'default',
        submit: true,
      },
      csrfToken,
    );
    setTasks((current) => [payload.task, ...current.filter((task) => task.task_id !== payload.task.task_id)]);
    selectedTaskIdRef.current = payload.task.task_id;
    setSelectedTaskId(payload.task.task_id);
    setTaskComposerOpen(false);
    setNotice(pickLocale(locale, '任务已进入队列', 'Task queued'));
    const detail = await apiGet<TaskDetail>(`/api/tasks/${payload.task.task_id}`);
    setTaskDetail(detail);
  }

  async function handleTaskReview(action: TaskReviewAction, note = '') {
    if (!taskDetail || !canOperate(user)) return;
    const payload = await apiPost<{ task: AgentTask }>(
      `/api/tasks/${taskDetail.task.task_id}/review`,
      { action, note_markdown: note },
      csrfToken,
    );
    setTaskDetail((current) => (current ? { ...current, task: payload.task } : current));
    setTasks((current) => current.map((task) => (task.task_id === payload.task.task_id ? payload.task : task)));
    setNotice(pickLocale(locale, '任务状态已更新', 'Task updated'));
  }

  async function loadData(
    nextCsrf?: string,
    nextUser: User | null = user,
    archiveView: SessionArchiveView = sessionArchiveView,
    options: { background?: boolean } = {},
  ) {
    const sessionsPath = archiveView === 'archived' ? '/api/sessions?archived=true' : '/api/sessions';
    const [sessionPayload, workerPayload, jobPayload, schedulePayload, providerPayload, permissionPayload, notificationPayload] = await Promise.all([
      apiGet<{ items: AgentSession[] }>(sessionsPath),
      apiGet<{ items: Worker[] }>('/api/workers'),
      apiGet<{ items: Job[] }>('/api/jobs'),
      apiGet<{ items: Schedule[] }>('/api/schedules'),
      apiGet<{ items: ProviderSnapshot[] }>('/api/providers'),
      apiGet<{ items: AgentPermission[] }>('/api/permissions'),
      loadNotificationLedger(),
    ]);
    const secretItems = options.background ? secrets : await loadSecretItems(nextUser);
    const activeSelectedId = selectedIdRef.current;
    const activeSelectedExists = activeSelectedId
      ? sessionPayload.items.some((session) => session.session_id === activeSelectedId)
      : false;
    const defaultPrimarySessionId =
      sessionPayload.items.find((session) => (session.session_role ?? 'primary') !== 'subagent')?.session_id ??
      sessionPayload.items[0]?.session_id ??
      null;
    const nextSelectedId = activeSelectedExists ? activeSelectedId : defaultPrimarySessionId;
    const keepPinnedToBottom =
      Boolean(nextSelectedId) &&
      nextSelectedId === selectedIdRef.current &&
      (transcriptPinnedToBottomRef.current || transcriptNearBottom());
    const timelinePayload = nextSelectedId
      ? await apiGet<TimelinePayload>(`/api/sessions/${encodeURIComponent(nextSelectedId)}/timeline`)
      : { items: [] };
    setSessions(sessionPayload.items);
    setWorkers(workerPayload.items);
    setJobs(jobPayload.items);
    setSchedules(schedulePayload.items);
    setProviders(providerPayload.items);
    setPermissions(permissionPayload.items);
    setSecrets(secretItems);
    if (notificationPayload === null) {
      alertNewPendingPermissions(permissionPayload.items);
      if (archiveView === 'active') {
        alertNewNeedsReplySessions(
          sessionPayload.items.filter((session) => (session.session_role ?? 'primary') !== 'subagent'),
          permissionPayload.items,
        );
      }
    }
    const activeScopeKey = getInboxScopeKey(
      archiveView,
      `${typeof window !== 'undefined' ? window.location.origin : ''}|${nextUser?.id ?? ''}|${activeSpace?.space_id ?? getStoredSpaceId() ?? ''}`,
    );
    const currentScopeKey = getInboxScopeKey(archiveView);
    const computedInboxCursor = inboxCursorForSessions(sessionPayload.items);
    inboxCursorByScopeRef.current[activeScopeKey] = computedInboxCursor;
    inboxCursorByScopeRef.current[currentScopeKey] = computedInboxCursor;
    const seededChecked = new Set(sessionPayload.items.map((session) => session.session_id));
    checkedAuthorizedByScopeRef.current[activeScopeKey] = seededChecked;
    checkedAuthorizedByScopeRef.current[currentScopeKey] = new Set(seededChecked);
    permissionCursorRef.current = permissionCursorForItems(permissionPayload.items);
    setSelectedId((current) => {
      const currentExists = current
        ? sessionPayload.items.some((session) => session.session_id === current)
        : false;
      const resolved = currentExists ? current : nextSelectedId;
      selectedIdRef.current = resolved;
      return resolved;
    });
    setLastSyncedAt(new Date().toISOString());
    await loadTasks().catch((error) => {
      if (String(error.message) !== '404') throw error;
    });
    if (nextSelectedId) {
      sessionAfterSeqRef.current[nextSelectedId] =
        timelinePayload.next_after_seq ?? Math.max(0, ...timelinePayload.items.map((item) => Number(item.seq) || 0));
      const explicitColdCursor = extractExplicitNextAfterCursor(timelinePayload);
      sessionAfterCursorRef.current[nextSelectedId] =
        explicitColdCursor !== undefined
          ? explicitColdCursor
          : timelineCursorForItems(timelinePayload.items);
      if (keepPinnedToBottom) {
        shouldScrollTranscriptToBottomRef.current = true;
      }
      setTimelineBySession((current) => ({
        ...current,
        [nextSelectedId]: mergeServerTimeline(nextSelectedId, current[nextSelectedId] ?? [], timelinePayload.items),
      }));
      timelineBySessionRef.current = {
        ...timelineBySessionRef.current,
        [nextSelectedId]: mergeServerTimeline(
          nextSelectedId,
          timelineBySessionRef.current[nextSelectedId] ?? [],
          timelinePayload.items,
        ),
      };
      setTimelineHasOlder((current) => (
        nextSelectedId in current ? current : { ...current, [nextSelectedId]: Boolean(timelinePayload.has_more) }
      ));
      if (keepPinnedToBottom) {
        window.setTimeout(() => scrollTranscriptToBottom('auto'), 0);
      }
    }
    if (nextCsrf) setCsrfToken(nextCsrf);
  }

  useEffect(() => {
    selectedIdRef.current = selectedId;
    setMobileSessionActionsOpen(false);
    setStatusDetailsOpen(false);
    setFileEditor(null);
  }, [selectedId]);

  useEffect(() => {
    selectedTaskIdRef.current = selectedTaskId;
  }, [selectedTaskId]);

  useEffect(() => {
    try {
      if (localStorage.getItem(APP_MODE_STORAGE_KEY) !== appMode) {
        localStorage.setItem(APP_MODE_STORAGE_KEY, appMode);
      }
    } catch {
      // Ignore storage failures in constrained webviews.
    }
    setMobileModeMenuOpen(false);
  }, [appMode]);

  useEffect(() => {
    mobilePaneRef.current = mobilePane;
  }, [mobilePane]);

  useEffect(() => {
    fileWorkspaceViewRef.current = fileWorkspaceView;
  }, [fileWorkspaceView]);

  useEffect(() => {
    notificationInboxOpenRef.current = notificationInboxOpen;
  }, [notificationInboxOpen]);

  useEffect(() => {
    launchModeRef.current = launchMode;
  }, [launchMode]);

  useEffect(() => {
    workerInstallOpenRef.current = workerInstallOpen;
  }, [workerInstallOpen]);

  useEffect(() => {
    if (!mobileHistoryEnabled()) return undefined;
    ensureMobileHistoryEntry();
    const handlePopState = (event: PopStateEvent) => {
      applyMobileHistoryState(readMobileHistoryState(event.state));
    };
    window.addEventListener('popstate', handlePopState);
    return () => window.removeEventListener('popstate', handlePopState);
  }, [loadState, isIslandView]);

  const handleAndroidNativeBackRef = useRef(handleAndroidNativeBack);
  handleAndroidNativeBackRef.current = handleAndroidNativeBack;

  useEffect(() => {
    const handler = () => handleAndroidNativeBackRef.current();
    window.AgentHubHandleAndroidBack = handler;
    return () => {
      if (window.AgentHubHandleAndroidBack === handler) {
        delete window.AgentHubHandleAndroidBack;
      }
    };
  }, []);

  useEffect(() => {
    if (loadState !== 'ready' || isIslandView) return undefined;
    let active = true;
    let removeListener: (() => void) | null = null;
    void CapacitorApp.addListener('backButton', (event: CapacitorBackButtonEvent) => {
      if (handleAndroidNativeBack()) return;
      if (event.canGoBack && window.history.length > 1) {
        window.history.back();
        return;
      }
      void CapacitorApp.exitApp();
    })
      .then((listener) => {
        if (!active) {
          listener.remove();
          return;
        }
        removeListener = () => listener.remove();
      })
      .catch(() => {
        // The App plugin is unavailable in a plain browser; Android uses the native plugin.
      });
    return () => {
      active = false;
      removeListener?.();
    };
  }, [loadState, isIslandView]);

  useEffect(() => {
    try {
      localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    } catch {
      // Ignore storage failures in embedded WebViews.
    }
  }, [locale]);

  useEffect(() => {
    try {
      localStorage.setItem(VOICE_INPUT_MODE_STORAGE_KEY, voiceInputMode);
    } catch {
      // Ignore storage failures in embedded WebViews.
    }
  }, [voiceInputMode]);

  useEffect(() => {
    try {
      localStorage.setItem(VOICE_INTERACTION_MODE_STORAGE_KEY, voiceInteractionMode);
    } catch {
      // Ignore storage failures in embedded WebViews.
    }
  }, [voiceInteractionMode]);

  const [loginLatestVersion, setLoginLatestVersion] = useState<string | null>(null);
  const [loginCheckingUpdate, setLoginCheckingUpdate] = useState(false);

  const checkLoginClientManifest = useCallback(async () => {
    if (typeof globalThis.fetch !== 'function') return null;
    setLoginCheckingUpdate(true);
    try {
      const response = await fetch('/downloads/desktop/desktop-updates-manifest.json', {
        cache: 'no-store',
      });
      if (!response || !response.ok) return null;
      const payload = (await response.json()) as { version?: unknown; tag?: unknown };
      const parsed = normalizeClientVersionNumber(
        typeof payload?.version === 'string' && payload.version.trim()
          ? payload.version
          : typeof payload?.tag === 'string'
            ? payload.tag
            : null,
      );
      if (parsed) {
        setLoginLatestVersion(parsed);
        return parsed;
      }
      return null;
    } catch {
      return null;
    } finally {
      setLoginCheckingUpdate(false);
    }
  }, []);

  useEffect(() => {
    if (loadState !== 'login') return undefined;
    if (localSignOutReason() === 'failed' || Boolean(getStoredSpaceId())) return undefined;
    if (typeof globalThis.fetch !== 'function') return undefined;
    let cancelled = false;
    setLoginCheckingUpdate(true);
    void Promise.resolve(
      fetch('/downloads/desktop/desktop-updates-manifest.json', { cache: 'no-store' }),
    )
      .then(async (response) => {
        if (cancelled || !response || !response.ok) return;
        const payload = (await response.json()) as { version?: unknown; tag?: unknown };
        const parsed = normalizeClientVersionNumber(
          typeof payload?.version === 'string' && payload.version.trim()
            ? payload.version
            : typeof payload?.tag === 'string'
              ? payload.tag
              : null,
        );
        if (!cancelled && parsed) {
          setLoginLatestVersion(parsed);
        }
      })
      .catch(() => {
        // Ignore offline or unmocked manifest errors cleanly on the login screen.
      })
      .finally(() => {
        if (!cancelled) {
          setLoginCheckingUpdate(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [loadState]);

  async function refreshSecondaryEndpointsOnly(nextUser: User | null) {
    const [
      workerPayload,
      jobPayload,
      schedulePayload,
      providerPayload,
      permissionPayload,
      notificationPayload,
      secretItems,
    ] = await Promise.all([
      apiGet<{ items: Worker[] }>('/api/workers'),
      apiGet<{ items: Job[] }>('/api/jobs'),
      apiGet<{ items: Schedule[] }>('/api/schedules'),
      apiGet<{ items: ProviderSnapshot[] }>('/api/providers'),
      apiGet<{ items: AgentPermission[] }>('/api/permissions'),
      loadNotificationLedger(),
      loadSecretItems(nextUser),
      loadTasks().catch((error) => {
        if (String((error as Error)?.message) !== '404') throw error;
      }),
    ]);
    setWorkers(workerPayload.items);
    setJobs(jobPayload.items);
    setSchedules(schedulePayload.items);
    setProviders(providerPayload.items);
    setPermissions(permissionPayload.items);
    setSecrets(secretItems);
    permissionCursorRef.current = permissionCursorForItems(permissionPayload.items);
    if (notificationPayload === null) {
      alertNewPendingPermissions(permissionPayload.items);
    }
    setLastSyncedAt(new Date().toISOString());
  }

  async function drainExplicitColdFourEmptyInboxView(
    archived: boolean,
    options: { limit?: number; countDualViewScan?: boolean } = {},
  ): Promise<{
    ok: boolean;
    unsupportedPersistent: boolean;
    status: number;
    items: AgentSession[];
    finalCursor: string;
    aclToken: string;
    authorizedIds: string[];
    page0StreamCursor: string;
    lastPage: InboxSyncPayload | null;
    pagesFetched: number;
  }> {
    const byId = new Map<string, AgentSession>();
    let curCursor = '';
    let page0StreamCursor = '';
    let finalAclToken = '';
    let finalAuthorizedIds: string[] = [];
    let lastPage: InboxSyncPayload | null = null;
    let pagesFetched = 0;
    const winOverrideLimit =
      typeof window !== 'undefined'
        ? (window as Window & { __AGENTHUB_INBOX_SYNC_PAGE_LIMIT__?: unknown })
            .__AGENTHUB_INBOX_SYNC_PAGE_LIMIT__
        : undefined;
    const effectiveLimit =
      typeof options.limit === 'number'
        ? options.limit
        : typeof winOverrideLimit === 'number' && Number.isFinite(winOverrideLimit) && winOverrideLimit > 0
          ? winOverrideLimit
          : undefined;

    for (let pageIdx = 0; pageIdx < 200; pageIdx += 1) {
      if (options.countDualViewScan) {
        bumpCacheMetric('dualViewScanRequests');
      }
      pagesFetched += 1;
      const reqUrl = buildInboxSyncUrl({
        archived,
        cursor: curCursor,
        updated_after: '',
        session_after: '',
        known_acl_token: '',
        suppressLegacyCursorParams: true,
        ...(typeof effectiveLimit === 'number' ? { limit: effectiveLimit } : {}),
      });
      let page: InboxSyncPayload;
      try {
        page = await apiGet<InboxSyncPayload>(reqUrl);
      } catch (err) {
        const st = err instanceof AgentHubApiError ? err.status : 0;
        const code = err instanceof AgentHubApiError ? err.code : null;
        if ((st === 400 || st === 404 || st === 405 || st === 501) && code !== 'RESOURCE_ACCESS_DENIED') {
          return {
            ok: false,
            unsupportedPersistent: st === 404 || st === 405 || st === 501,
            status: st,
            items: [],
            finalCursor: '',
            aclToken: '',
            authorizedIds: [],
            page0StreamCursor: '',
            lastPage: null,
            pagesFetched,
          };
        }
        throw err;
      }
      lastPage = page;
      if (
        typeof page.has_more !== 'boolean' ||
        typeof page.authorized_session_ids_omitted !== 'boolean' ||
        !hasValidExpandedAuthSet(page)
      ) {
        return {
          ok: false,
          unsupportedPersistent: false,
          status: 200,
          items: [],
          finalCursor: '',
          aclToken: '',
          authorizedIds: [],
          page0StreamCursor: '',
          lastPage: page,
          pagesFetched,
        };
      }
      if (pageIdx === 0 && typeof page.stream_cursor === 'string') {
        page0StreamCursor = page.stream_cursor;
      }
      if (Array.isArray(page.removed_session_ids)) {
        for (const remId of page.removed_session_ids) byId.delete(remId);
      }
      const rawItems = Array.isArray(page.items) ? page.items : [];
      for (const it of rawItems) {
        byId.set(it.session_id, it);
      }
      const authSet = new Set(page.authorized_session_ids);
      for (const existingId of Array.from(byId.keys())) {
        if (!authSet.has(existingId)) byId.delete(existingId);
      }
      finalAuthorizedIds = page.authorized_session_ids;
      finalAclToken = typeof page.acl_token === 'string' ? page.acl_token : '';

      if (!page.has_more) {
        curCursor = typeof page.cursor === 'string' ? page.cursor : curCursor;
        break;
      }
      if (
        !isValidParsedInboxCursor(page.cursor) ||
        (curCursor !== '' &&
          (page.cursor === curCursor || compareCacheInboxCursors(page.cursor, curCursor) <= 0))
      ) {
        return {
          ok: false,
          unsupportedPersistent: false,
          status: 200,
          items: [],
          finalCursor: '',
          aclToken: '',
          authorizedIds: [],
          page0StreamCursor: '',
          lastPage: page,
          pagesFetched,
        };
      }
      curCursor = page.cursor;
    }

    const sorted = sortSessionsCanonicalDesc(byId.values());
    const effectiveCursor = curCursor || inboxCursorForSessions(sorted);
    return {
      ok: true,
      unsupportedPersistent: false,
      status: 200,
      items: sorted,
      finalCursor: effectiveCursor,
      aclToken: finalAclToken,
      authorizedIds: finalAuthorizedIds,
      page0StreamCursor,
      lastPage,
      pagesFetched,
    };
  }

  async function seedColdScopeInBackground(params: {
    sourceOwner: SourceOwnerV2;
    archiveView: SessionArchiveView;
    continuityToken: string;
    selectedSessionId: string | null;
    scopePrefix: string;
  }): Promise<void> {
    const task = (async () => {
      const archived = params.archiveView === 'archived';
      const scopeKey = getInboxScopeKey(params.archiveView, params.scopePrefix);
      const scan = await drainExplicitColdFourEmptyInboxView(archived);
      if (!scan.ok) {
        if (scan.unsupportedPersistent) {
          inboxUnsupportedByScopeRef.current[scopeKey] = true;
        }
        return;
      }
      if (isAclTokenString(scan.aclToken)) {
        const persisted = await persistInboxCheckpointInScope({
          sourceOwner: params.sourceOwner,
          archivedView: archived,
          paginationComplete: true,
          inboxCursor: scan.finalCursor,
          aclToken: scan.aclToken,
          continuityToken: params.continuityToken,
          rawSessions: scan.items,
          expandedRegrantPage: scan.lastPage ?? undefined,
          allowRawServerFastMode: true,
        });
        params.sourceOwner.reqStartManifestRev = Math.max(
          params.sourceOwner.reqStartManifestRev,
          persisted.manifestRev,
        );
        aclTokenByScopeRef.current[scopeKey] = scan.aclToken;
        provenAuthorizedByScopeRef.current[scopeKey] = new Set(scan.authorizedIds);
        checkedAuthorizedByScopeRef.current[scopeKey] = new Set(scan.authorizedIds);
        inboxCursorByScopeRef.current[scopeKey] = scan.finalCursor;
        inboxBootstrappedByScopeRef.current[scopeKey] = true;
      }
      if (syncScopePrefixRef.current === params.scopePrefix) {
        if (scan.page0StreamCursor) {
          streamAnchorCursorRef.current = scan.page0StreamCursor;
          setStreamAnchorCursor(scan.page0StreamCursor);
        }
        streamBaselineSeededPrefixRef.current = params.scopePrefix;
        setStreamBaselineReady(true);
      }
      const sid = params.selectedSessionId ?? selectedIdRef.current;
      if (sid && cachePolicyRef.current === 'allowed') {
        await sealSessionTimelineViaSync(sid, { sourceOwner: params.sourceOwner });
      }
    })();
    coldCacheSeedInFlightRef.current = task;
    try {
      await task;
    } finally {
      if (coldCacheSeedInFlightRef.current === task) {
        coldCacheSeedInFlightRef.current = null;
      }
    }
  }

  async function runWarmCacheEntryFlow(params: {
    cand: CandidateSnapshotV2;
    checkpoint: CachedInboxCheckpointV2;
    sourceOwner: SourceOwnerV2;
    archiveView: SessionArchiveView;
    continuityToken: string;
    scopedUser: User;
    csrf: string;
    scopePrefix: string;
    prefetchedPage0Promise?: Promise<InboxSyncPayload> | null;
    commitDeferredIdentityAndSettings?: () => void;
  }): Promise<boolean> {
    const { cand, checkpoint, sourceOwner, archiveView, continuityToken, scopedUser, csrf, scopePrefix } =
      params;
    const archived = archiveView === 'archived';
    const scopeKey = getInboxScopeKey(archiveView, scopePrefix);
    const reader = getOrCreateCacheReader();

    const triggerBranchC1Fallback = async (unsupportedPersistent: boolean) => {
      globalProtectedCacheStore.hideSynchronously();
      await purgeScopeCheckpointsAndTimelinesTx({ sourceOwner });
      if (unsupportedPersistent) {
        inboxUnsupportedByScopeRef.current[scopeKey] = true;
      }
      streamAnchorCursorRef.current = '';
      setStreamAnchorCursor('');
      setStreamBaselineReady(false);
      params.commitDeferredIdentityAndSettings?.();
      await fallbackListSessionsForInbox(archiveView, scopeKey, scopePrefix);
      const sel = selectedIdRef.current;
      if (sel) {
        await loadTimelineForSession(sel, { force: true, replace: true });
      }
      setCsrfToken(csrf);
      setLoadState('ready');
      void refreshSecondaryEndpointsOnly(scopedUser).catch(() => undefined);
      return true;
    };

    const triggerBranchC2Compat = async () => {
      globalProtectedCacheStore.hideSynchronously();
      await purgeScopeCheckpointsAndTimelinesTx({ sourceOwner });
      const compat = await drainExplicitColdFourEmptyInboxView(archived);
      if (!compat.ok) {
        return triggerBranchC1Fallback(compat.unsupportedPersistent);
      }
      params.commitDeferredIdentityAndSettings?.();
      const nextSelected = selectDeterministicSessionId(compat.items, selectedIdRef.current);
      sessionsRef.current = compat.items;
      setSessions(compat.items);
      selectedIdRef.current = nextSelected;
      setSelectedId(nextSelected);
      timelineBySessionRef.current = {};
      setTimelineBySession({});
      if (compat.page0StreamCursor) {
        streamAnchorCursorRef.current = compat.page0StreamCursor;
        setStreamAnchorCursor(compat.page0StreamCursor);
        streamBaselineSeededPrefixRef.current = scopePrefix;
        setStreamBaselineReady(true);
      } else {
        streamAnchorCursorRef.current = '';
        setStreamAnchorCursor('');
        setStreamBaselineReady(false);
      }
      if (nextSelected) {
        await loadTimelineForSession(nextSelected, { force: true, replace: true });
      }
      setCsrfToken(csrf);
      setLoadState('ready');
      void refreshSecondaryEndpointsOnly(scopedUser).catch(() => undefined);
      return true;
    };

    const triggerBranchBTokenChange = async (firstPageAuthIds: readonly string[]) => {
      globalProtectedCacheStore.hideSynchronously();
      const qRes = await transitionScopeToBranchBQuarantineTx({
        sourceOwner,
        authorizedSessionIdsOnFirstPage: firstPageAuthIds,
      });
      sourceOwner.reqStartManifestRev = Math.max(sourceOwner.reqStartManifestRev, qRes.manifestRev);

      const [activeScan, archivedScan] = await Promise.all([
        drainExplicitColdFourEmptyInboxView(false, { countDualViewScan: true }),
        drainExplicitColdFourEmptyInboxView(true, { countDualViewScan: true }),
      ]);
      if (!activeScan.ok || !archivedScan.ok) {
        return triggerBranchC1Fallback(
          activeScan.unsupportedPersistent || archivedScan.unsupportedPersistent,
        );
      }
      if (!isAclTokenString(activeScan.aclToken) || !isAclTokenString(archivedScan.aclToken)) {
        return triggerBranchC2Compat();
      }

      const unionAuthSet = new Set([
        ...activeScan.authorizedIds,
        ...archivedScan.authorizedIds,
      ]);
      const validatedSessionIds: string[] = [];
      for (const [sid, qMeta] of Object.entries(qRes.quarantinedBySessionId)) {
        if (!unionAuthSet.has(sid)) continue;
        bumpCacheMetric('perSessionValidationRequests');
        const valParams = new URLSearchParams();
        if (qMeta.storedValidationCursor) valParams.set('cursor', qMeta.storedValidationCursor);
        if (qMeta.storedMaxSeq > 0) valParams.set('after_seq', String(qMeta.storedMaxSeq));
        const valRes = await apiGet<SessionSyncPayload>(
          `/api/sync/session/${encodeURIComponent(sid)}?${valParams.toString()}`,
        );
        if (
          evaluateQuarantineSurvivorValidation({
            storedTimelineDigest: qMeta.storedTimelineDigest,
            validationResponse: valRes,
          })
        ) {
          validatedSessionIds.push(sid);
        }
      }

      const postSettings = await apiGet<AgentHubSettings>('/api/settings');
      const postCont = extractContinuityTokenFromSettings(postSettings);
      if (continuityToken && postCont !== continuityToken) {
        await purgeScopeCheckpointsAndTimelinesTx({ sourceOwner });
        return false;
      }
      bumpCacheMetric('limit1ProbeRequests');
      const probePage = await apiGet<InboxSyncPayload>(
        buildInboxSyncUrl({
          archived,
          cursor: '',
          updated_after: '',
          session_after: '',
          known_acl_token: '',
          limit: 1,
          suppressLegacyCursorParams: true,
        }),
      );
      const expectedViewToken = archived ? archivedScan.aclToken : activeScan.aclToken;
      if (!isAclTokenString(probePage.acl_token) || probePage.acl_token !== expectedViewToken) {
        await purgeScopeCheckpointsAndTimelinesTx({ sourceOwner });
        return false;
      }

      const prom = await promoteValidatedQuarantineSurvivorsTx({
        sourceOwner,
        validatedSessionIds,
        continuityToken: postCont || continuityToken,
      });
      sourceOwner.reqStartManifestRev = Math.max(sourceOwner.reqStartManifestRev, prom.manifestRev);

      const actPersisted = await persistInboxCheckpointInScope({
        sourceOwner,
        archivedView: false,
        paginationComplete: true,
        inboxCursor: activeScan.finalCursor,
        aclToken: activeScan.aclToken,
        continuityToken: postCont || continuityToken,
        rawSessions: activeScan.items,
        expandedRegrantPage: activeScan.lastPage ?? undefined,
        allowRawServerFastMode: true,
      });
      sourceOwner.reqStartManifestRev = Math.max(
        sourceOwner.reqStartManifestRev,
        actPersisted.manifestRev,
      );
      const arcPersisted = await persistInboxCheckpointInScope({
        sourceOwner,
        archivedView: true,
        paginationComplete: true,
        inboxCursor: archivedScan.finalCursor,
        aclToken: archivedScan.aclToken,
        continuityToken: postCont || continuityToken,
        rawSessions: archivedScan.items,
        expandedRegrantPage: archivedScan.lastPage ?? undefined,
        allowRawServerFastMode: true,
      });
      sourceOwner.reqStartManifestRev = Math.max(
        sourceOwner.reqStartManifestRev,
        arcPersisted.manifestRev,
      );

      const rehydrated = await hydrateCandidateSnapshotFromScope({
        normalizedOrigin: sourceOwner.normalizedOrigin,
        userId: sourceOwner.userId,
        spaceId: sourceOwner.spaceId,
      });
      const finalItems = (
        archived ? arcPersisted.effectiveItems : actPersisted.effectiveItems
      ) as unknown as AgentSession[];
      const nextSelected = selectDeterministicSessionId(finalItems, selectedIdRef.current);
      const hydratedTls = rehydrated.candidate?.timelinesBySessionId ?? {};
      const nextTimelineMap: Record<string, AgentTimelineItem[]> = {};
      const nextHasOlderMap: Record<string, boolean> = {};
      for (const [sid, tlRec] of Object.entries(hydratedTls)) {
        nextTimelineMap[sid] = tlRec.items as unknown as AgentTimelineItem[];
        nextHasOlderMap[sid] = tlRec.hasOlder;
        if (tlRec.sealedComplete && isTd2DigestString(tlRec.storedTimelineDigest)) {
          sealedTimelineDigestBySessionRef.current[sid] = tlRec.storedTimelineDigest;
          selectedTimelineDigestRef.current[sid] = tlRec.storedTimelineDigest;
          sessionAfterSeqRef.current[sid] = tlRec.storedMaxSeq;
          sessionAfterCursorRef.current[sid] = tlRec.storedValidationCursor;
        }
      }

      const viewScan = archived ? archivedScan : activeScan;
      aclTokenByScopeRef.current[scopeKey] = viewScan.aclToken;
      provenAuthorizedByScopeRef.current[scopeKey] = new Set(viewScan.authorizedIds);
      checkedAuthorizedByScopeRef.current[scopeKey] = new Set(viewScan.authorizedIds);
      inboxCursorByScopeRef.current[scopeKey] = viewScan.finalCursor;
      inboxBootstrappedByScopeRef.current[scopeKey] = true;

      if (rehydrated.candidate) {
        reader.setTarget(sourceOwner.spaceId, sourceOwner.scopeHash);
        await runV0ToV2CandidateReveal({
          reader,
          candSnap: rehydrated.candidate,
          policyProvider: () => cachePolicyRef.current,
          publishWithFlushSync: () => {
            params.commitDeferredIdentityAndSettings?.();
            sessionsRef.current = finalItems;
            setSessions(finalItems);
            selectedIdRef.current = nextSelected;
            setSelectedId(nextSelected);
            timelineBySessionRef.current = nextTimelineMap;
            setTimelineBySession(nextTimelineMap);
            setTimelineHasOlder(nextHasOlderMap);
            if (viewScan.page0StreamCursor) {
              streamAnchorCursorRef.current = viewScan.page0StreamCursor;
              setStreamAnchorCursor(viewScan.page0StreamCursor);
              streamBaselineSeededPrefixRef.current = scopePrefix;
              setStreamBaselineReady(true);
            }
            globalProtectedCacheStore.publish({
              visible: true,
              spaceId: sourceOwner.spaceId,
              scopeHash: sourceOwner.scopeHash,
              sessions: finalItems,
              selectedSessionId: nextSelected,
              timelineBySession: nextTimelineMap,
              timelineHasOlder: nextHasOlderMap,
            });
            setCsrfToken(csrf);
            setLoadState('ready');
          },
        });
      }
      if (nextSelected && !(nextSelected in nextTimelineMap)) {
        void sealSessionTimelineViaSync(nextSelected, {
          sourceOwner,
          countAsFreshRefillWrite: true,
        }).catch(() => undefined);
      }
      void refreshSecondaryEndpointsOnly(scopedUser).catch(() => undefined);
      return true;
    };

    const warmUrl = buildInboxSyncUrl({
      archived,
      cursor: checkpoint.inboxCursor,
      known_acl_token: checkpoint.aclToken,
      suppressLegacyCursorParams: true,
    });

    let page0: InboxSyncPayload;
    try {
      page0 = params.prefetchedPage0Promise
        ? await params.prefetchedPage0Promise
        : await apiGet<InboxSyncPayload>(warmUrl);
    } catch (err) {
      const st = err instanceof AgentHubApiError ? err.status : 0;
      const code = err instanceof AgentHubApiError ? err.code : null;
      if ((st === 400 || st === 404 || st === 405 || st === 501) && code !== 'RESOURCE_ACCESS_DENIED') {
        return triggerBranchC1Fallback(st === 404 || st === 405 || st === 501);
      }
      globalProtectedCacheStore.hideSynchronously();
      throw err;
    }

    if (
      typeof page0.has_more !== 'boolean' ||
      typeof page0.authorized_session_ids_omitted !== 'boolean'
    ) {
      return triggerBranchC1Fallback(false);
    }

    if (!isAclTokenString(page0.acl_token)) {
      return triggerBranchC2Compat();
    }

    const page0ValidOmitted = isTerminalOmittedAuthSet(page0);
    const page0ValidExpanded = hasValidExpandedAuthSet(page0);
    if (!page0ValidOmitted && !page0ValidExpanded) {
      return triggerBranchC1Fallback(false);
    }

    if (page0.acl_token !== checkpoint.aclToken) {
      const firstPageAuth =
        page0ValidExpanded && Array.isArray(page0.authorized_session_ids)
          ? page0.authorized_session_ids
          : checkpoint.items.map((s) => s.session_id);
      return triggerBranchBTokenChange(firstPageAuth);
    }

    const page0StreamCursor =
      typeof page0.stream_cursor === 'string' ? page0.stream_cursor : '';
    let curCursor = checkpoint.inboxCursor;
    let mutatedCheckpoint =
      (page0.items?.length ?? 0) > 0 ||
      (page0.removed_session_ids?.length ?? 0) > 0 ||
      page0ValidExpanded;

    let byId: Map<string, AgentSession> | null = null;
    const ensureById = (): Map<string, AgentSession> => {
      if (!byId) {
        byId = new Map<string, AgentSession>(
          (checkpoint.items as unknown as AgentSession[]).map((s) => [s.session_id, s]),
        );
      }
      return byId;
    };

    const applyBranchAPage = (p: InboxSyncPayload) => {
      const m = ensureById();
      if (Array.isArray(p.removed_session_ids)) {
        for (const rem of p.removed_session_ids) m.delete(rem);
      }
      if (Array.isArray(p.items)) {
        for (const item of p.items) {
          const existing = m.get(item.session_id);
          m.set(item.session_id, existing ? mergeRevisionedSession(existing, item) : item);
        }
      }
      if (hasValidExpandedAuthSet(p)) {
        const authSet = new Set(p.authorized_session_ids);
        for (const id of Array.from(m.keys())) {
          if (!authSet.has(id)) m.delete(id);
        }
      }
    };

    if (mutatedCheckpoint || page0.has_more) {
      applyBranchAPage(page0);
    }

    if (page0.has_more) {
      if (
        !isValidParsedInboxCursor(page0.cursor) ||
        page0.cursor === curCursor ||
        compareCacheInboxCursors(page0.cursor, curCursor) <= 0
      ) {
        return triggerBranchC1Fallback(false);
      }
      curCursor = page0.cursor;
      for (let contIdx = 0; contIdx < 200; contIdx += 1) {
        let contPage: InboxSyncPayload;
        try {
          contPage = await apiGet<InboxSyncPayload>(
            buildInboxSyncUrl({
              archived,
              cursor: curCursor,
              known_acl_token: '',
              suppressLegacyCursorParams: true,
            }),
          );
        } catch (err) {
          await persistInboxCheckpointInScope({
            sourceOwner,
            archivedView: archived,
            paginationComplete: true,
            inboxCursor: checkpoint.inboxCursor,
            aclToken: checkpoint.aclToken,
            continuityToken,
            rawSessions: Array.from(ensureById().values()),
            allowRawServerFastMode: true,
          }).catch(() => undefined);
          globalProtectedCacheStore.hideSynchronously();
          throw err;
        }
        if (
          typeof contPage.has_more !== 'boolean' ||
          typeof contPage.authorized_session_ids_omitted !== 'boolean'
        ) {
          return triggerBranchC1Fallback(false);
        }
        if (!isAclTokenString(contPage.acl_token)) {
          return triggerBranchC2Compat();
        }
        if (!hasValidExpandedAuthSet(contPage)) {
          return triggerBranchC1Fallback(false);
        }
        if (contPage.acl_token !== checkpoint.aclToken) {
          return triggerBranchBTokenChange(contPage.authorized_session_ids);
        }
        applyBranchAPage(contPage);
        mutatedCheckpoint = true;
        if (!contPage.has_more) {
          if (
            isValidParsedInboxCursor(contPage.cursor) &&
            compareCacheInboxCursors(contPage.cursor, curCursor) > 0
          ) {
            curCursor = contPage.cursor;
          }
          break;
        }
        if (
          !isValidParsedInboxCursor(contPage.cursor) ||
          contPage.cursor === curCursor ||
          compareCacheInboxCursors(contPage.cursor, curCursor) <= 0
        ) {
          return triggerBranchC1Fallback(false);
        }
        curCursor = contPage.cursor;
      }
    } else if (
      isValidParsedInboxCursor(page0.cursor) &&
      compareCacheInboxCursors(page0.cursor, curCursor) > 0
    ) {
      curCursor = page0.cursor;
      mutatedCheckpoint = true;
    }

    const finalSessions: AgentSession[] = mutatedCheckpoint
      ? sortSessionsCanonicalDesc(ensureById().values())
      : (checkpoint.items as unknown as AgentSession[]);
    const nextSelectedId = selectDeterministicSessionId(finalSessions, selectedIdRef.current);

    if (mutatedCheckpoint && finalSessions.length > 0) {
      const saved = await persistInboxCheckpointInScope({
        sourceOwner,
        archivedView: archived,
        paginationComplete: true,
        inboxCursor: curCursor,
        aclToken: checkpoint.aclToken,
        continuityToken,
        rawSessions: finalSessions,
        allowRawServerFastMode: true,
      });
      sourceOwner.reqStartManifestRev = Math.max(sourceOwner.reqStartManifestRev, saved.manifestRev);
      cand.provenance.manifestRev = saved.manifestRev;
    } else if (mutatedCheckpoint && finalSessions.length === 0) {
      const cleared = await persistInboxCheckpointInScope({
        sourceOwner,
        archivedView: archived,
        paginationComplete: true,
        inboxCursor: '',
        aclToken: checkpoint.aclToken,
        continuityToken,
        rawSessions: [],
        allowRawServerFastMode: true,
      });
      sourceOwner.reqStartManifestRev = Math.max(sourceOwner.reqStartManifestRev, cleared.manifestRev);
      cand.provenance.manifestRev = cleared.manifestRev;
    }

    const nextTimelineMap: Record<string, AgentTimelineItem[]> = {};
    const nextHasOlderMap: Record<string, boolean> = {};
    const lazyIds = !mutatedCheckpoint ? getLazySessionIdsLookup(finalSessions) : undefined;
    let eagerSurvivingIds: Set<string> | null = null;
    if (!lazyIds) {
      const prebuiltIds = !mutatedCheckpoint ? getPrecomputedSessionIdsSet(finalSessions) : undefined;
      if (prebuiltIds) {
        eagerSurvivingIds = prebuiltIds;
      } else {
        eagerSurvivingIds = new Set<string>();
        for (let i = 0; i < finalSessions.length; i += 1) {
          eagerSurvivingIds.add(finalSessions[i]!.session_id);
        }
      }
    }
    for (const [sid, tlRec] of Object.entries(cand.timelinesBySessionId)) {
      if (lazyIds ? !lazyIds.has(sid) : !eagerSurvivingIds!.has(sid)) continue;
      nextTimelineMap[sid] = tlRec.items as unknown as AgentTimelineItem[];
      nextHasOlderMap[sid] = tlRec.hasOlder;
      if (tlRec.sealedComplete && isTd2DigestString(tlRec.storedTimelineDigest)) {
        sealedTimelineDigestBySessionRef.current[sid] = tlRec.storedTimelineDigest;
        selectedTimelineDigestRef.current[sid] = tlRec.storedTimelineDigest;
        sessionAfterSeqRef.current[sid] = tlRec.storedMaxSeq;
        sessionAfterCursorRef.current[sid] = tlRec.storedValidationCursor;
      } else {
        sessionAfterSeqRef.current[sid] = tlRec.storedMaxSeq;
        sessionAfterCursorRef.current[sid] = timelineCursorForItems(
          tlRec.items as unknown as AgentTimelineItem[],
        );
      }
    }

    aclTokenByScopeRef.current[scopeKey] = checkpoint.aclToken;
    if (lazyIds) {
      delete provenAuthorizedByScopeRef.current[scopeKey];
      delete checkedAuthorizedByScopeRef.current[scopeKey];
      pendingWarmAuthSetBuilderRef.current[scopeKey] = () => lazyIds.toSet();
    } else if (eagerSurvivingIds) {
      delete pendingWarmAuthSetBuilderRef.current[scopeKey];
      provenAuthorizedByScopeRef.current[scopeKey] = eagerSurvivingIds;
      checkedAuthorizedByScopeRef.current[scopeKey] = new Set(eagerSurvivingIds);
    }
    inboxCursorByScopeRef.current[scopeKey] = curCursor;
    inboxBootstrappedByScopeRef.current[scopeKey] = true;

    reader.setTarget(sourceOwner.spaceId, sourceOwner.scopeHash);
    const revealRes = await runV0ToV2CandidateReveal({
      reader,
      candSnap: cand,
      policyProvider: () => cachePolicyRef.current,
      publishWithFlushSync: () => {
        params.commitDeferredIdentityAndSettings?.();
        const nextSelectedObj =
          (nextSelectedId ? finalSessions.find((s) => s.session_id === nextSelectedId) : undefined) ??
          finalSessions[0];
        sessionsRef.current = finalSessions;
        setSessions(finalSessions);
        selectedIdRef.current = nextSelectedId;
        setSelectedId(nextSelectedId);
        hydratedDraftSessionIdRef.current = nextSelectedObj?.session_id ?? null;
        setTitleDraft(nextSelectedObj ? sessionTitle(nextSelectedObj) : '');
        setControlsDraft(controlsFromSession(nextSelectedObj));
        setIsTitleDirty(false);
        controlsDirtyRef.current = false;
        setIsControlsDirty(false);
        timelineBySessionRef.current = nextTimelineMap;
        setTimelineBySession(nextTimelineMap);
        setTimelineHasOlder(nextHasOlderMap);
        const initialTlLen = nextSelectedObj
          ? (nextTimelineMap[nextSelectedObj.session_id]?.length ?? 0)
          : 0;
        if (isRealBrowserViewport && initialTlLen > 8) {
          setIsTranscriptScrolled(true);
          setShowScrollToBottom(false);
        }
        if (page0StreamCursor) {
          streamAnchorCursorRef.current = page0StreamCursor;
          setStreamAnchorCursor(page0StreamCursor);
          streamBaselineSeededPrefixRef.current = scopePrefix;
          setStreamBaselineReady(true);
        }
        globalProtectedCacheStore.publish({
          visible: true,
          spaceId: sourceOwner.spaceId,
          scopeHash: sourceOwner.scopeHash,
          sessions: finalSessions,
          selectedSessionId: nextSelectedId,
          timelineBySession: nextTimelineMap,
          timelineHasOlder: nextHasOlderMap,
        });
        setCsrfToken(csrf);
        setLoadState('ready');
      },
    });

    if (!revealRes.revealed) {
      return false;
    }

    const selectedDeltaUpdated =
      Boolean(nextSelectedId) &&
      Array.isArray(page0.items) &&
      page0.items.some((s) => s.session_id === nextSelectedId);
    if (nextSelectedId && (!(nextSelectedId in nextTimelineMap) || selectedDeltaUpdated)) {
      void sealSessionTimelineViaSync(nextSelectedId, { sourceOwner }).catch(() => undefined);
    }

    if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => {
        if (!reader.isMounted) return;
        const pendingBuilder = pendingWarmAuthSetBuilderRef.current[scopeKey];
        if (pendingBuilder) {
          delete pendingWarmAuthSetBuilderRef.current[scopeKey];
          provenAuthorizedByScopeRef.current[scopeKey] ??= pendingBuilder();
          checkedAuthorizedByScopeRef.current[scopeKey] ??= pendingBuilder();
        }
        void refreshSecondaryEndpointsOnly(scopedUser).catch(() => undefined);
      });
    } else {
      const pendingBuilder = pendingWarmAuthSetBuilderRef.current[scopeKey];
      if (pendingBuilder) {
        delete pendingWarmAuthSetBuilderRef.current[scopeKey];
        provenAuthorizedByScopeRef.current[scopeKey] ??= pendingBuilder();
        checkedAuthorizedByScopeRef.current[scopeKey] ??= pendingBuilder();
      }
      void refreshSecondaryEndpointsOnly(scopedUser).catch(() => undefined);
    }
    return true;
  }

  async function executeSpaceEntryWithCachePolicy(params: {
    authPayload: AuthPayload;
    authProvenance: AuthProvenanceEcho | null;
    reconciledMeta: CacheMetaV2 | null;
    scopedUser: User;
    archiveView: SessionArchiveView;
    isStillActive: () => boolean;
    prestartedProbePromise?: Promise<boolean> | null;
    prestartedSettingsPromise?: ReturnType<typeof loadSettingsWithProvenance> | null;
    precomputedScopeIdsPromise?: Promise<PrecomputedWarmScopeIdsV2 | null> | null;
    commitDeferredIdentity?: (settingsPayload?: AgentHubSettings | null) => void;
  }): Promise<boolean> {
    const { authPayload, authProvenance, reconciledMeta, scopedUser, archiveView, isStillActive } =
      params;
    const spaceId = authPayload.space?.space_id ?? null;
    const userId = scopedUser.id ?? '';
    const normOrigin = normalizeOriginString();
    const targetScopePrefix = `${typeof window !== 'undefined' ? window.location.origin : ''}|${userId}|${spaceId ?? ''}`;

    if (
      !spaceId ||
      !userId ||
      !hasWebLocksSupport() ||
      !reconciledMeta ||
      !authProvenance?.headersValid ||
      authProvenance.credentialSelected !== 'cookie' ||
      authProvenance.authenticatedActorMode !== 'cookie' ||
      !isHex64String(authPayload.session_tag ?? authPayload.issued_session_tag)
    ) {
      cachePolicyRef.current = 'memory_noop';
      activeSourceOwnerRef.current = null;
      params.commitDeferredIdentity?.();
      const settingsRes = await loadSettingsWithProvenance();
      if (!isStillActive()) return true;
      if (
        !hasWebLocksSupport() &&
        (window.__AGENTHUB_REQUIRE_WEB_LOCKS_FOR_COOKIE__ === true ||
          settingsRes.payload.features?.require_web_locks_for_cookie === true) &&
        authProvenance?.credentialSelected === 'cookie'
      ) {
        setAuthError(
          pickLocale(
            locale,
            '当前浏览器环境缺少 Web Locks 支持，无法安全启用此工作区。',
            'Web Locks support is required for cookie sessions in this workspace.',
          ),
        );
        setLoadState('login');
        return true;
      }
      if (
        !hadStoredAppModeRef.current &&
        authPayload.space &&
        settingsRes.payload.features?.work_graph_v2_api_enabled
      ) {
        setAppMode('workbench');
      }
      await loadData(authPayload.csrf_token, scopedUser, archiveView);
      return false;
    }

    if (isLocalAdminCacheDisabled()) {
      cachePolicyRef.current = 'local_admin_disable';
      activeSourceOwnerRef.current = null;
      params.commitDeferredIdentity?.();
      await runFiveStepRetireWriter({
        cause: { kind: 'local_admin_disable' },
        waitTimeoutMs: 250,
      }).catch(() => undefined);
      const loadedSettings = await loadSettings();
      if (!isStillActive()) return true;
      if (
        !hadStoredAppModeRef.current &&
        authPayload.space &&
        loadedSettings.features?.work_graph_v2_api_enabled
      ) {
        setAppMode('workbench');
      }
      await loadData(authPayload.csrf_token, scopedUser, archiveView);
      return false;
    }

    const webPolicyBinding = captureWebPolicyBinding(reconciledMeta, normOrigin, userId);
    const latch = new PolicyAttemptLatch();
    const expectedTag = reconciledMeta.boundSessionTag;

    const probePromise =
      params.prestartedProbePromise ??
      runReservedTwoLegProbe().then(
        () => true,
        () => false,
      );
    const settingsPromise = params.prestartedSettingsPromise ?? loadSettingsWithProvenance();

    let policyTimedOut = false;
    const timeoutRace = new Promise<'timeout'>((resolve) => {
      window.setTimeout(() => resolve('timeout'), POLICY_TIMEOUT_MS);
    });

    const firstDone = await Promise.race([
      Promise.all([settingsPromise, probePromise]).then(([s, p]) => ({ kind: 'done' as const, s, p })),
      timeoutRace.then(() => ({ kind: 'timeout' as const })),
    ]);

    if (firstDone.kind === 'timeout') {
      policyTimedOut = true;
      cachePolicyRef.current = latch.latchTimeout();
      activeSourceOwnerRef.current = null;
      params.commitDeferredIdentity?.();
      await loadData(authPayload.csrf_token, scopedUser, archiveView);
      return false;
    }

    const { s: settingsRes, p: probeOk } = firstDone;
    if (!isStillActive()) return true;

    const decision = probeOk
      ? latch.resolveFromResponse({
          localAdminDisabled: isLocalAdminCacheDisabled(),
          httpStatus: settingsRes.provenance?.status ?? null,
          provenance: settingsRes.provenance,
          expectedSessionTag: expectedTag,
          payload: settingsRes.payload,
          isClientSyntheticFallback: settingsRes.isSyntheticFallback,
          bindingMatches: !policyTimedOut,
        })
      : 'memory_noop';

    cachePolicyRef.current = decision;
    const continuityToken = extractContinuityTokenFromSettings(settingsRes.payload);
    activeContinuityTokenRef.current = continuityToken;

    const commitAllDeferred = () => {
      params.commitDeferredIdentity?.(
        settingsRes.isSyntheticFallback ? null : settingsRes.payload,
      );
      if (
        !hadStoredAppModeRef.current &&
        authPayload.space &&
        settingsRes.payload.features?.work_graph_v2_api_enabled
      ) {
        setAppMode('workbench');
      }
    };

    if (decision === 'local_admin_disable') {
      activeSourceOwnerRef.current = null;
      commitAllDeferred();
      await runFiveStepRetireWriter({
        cause: { kind: 'local_admin_disable' },
        waitTimeoutMs: 250,
      }).catch(() => undefined);
      await loadData(authPayload.csrf_token, scopedUser, archiveView);
      return false;
    }

    if (decision === 'remote_policy_disable') {
      activeSourceOwnerRef.current = null;
      commitAllDeferred();
      await runFiveStepRetireWriter({
        cause: { kind: 'remote_policy_disable', webPolicyBinding },
        waitTimeoutMs: 250,
      }).catch(() => undefined);
      await loadData(authPayload.csrf_token, scopedUser, archiveView);
      return false;
    }

    if (decision !== 'allowed') {
      activeSourceOwnerRef.current = null;
      commitAllDeferred();
      await loadData(authPayload.csrf_token, scopedUser, archiveView);
      return false;
    }

    let effectiveWebPolicyBinding = webPolicyBinding;
    if (hasPendingLocalRetireKeys()) {
      const recRes = await runAcyclicRetireRecovery({ waitTimeoutMs: 250 });
      if (recRes.latestMeta) {
        effectiveWebPolicyBinding = captureWebPolicyBinding(recRes.latestMeta, normOrigin, userId);
      }
    }

    const reader = getOrCreateCacheReader();
    const aliveLockPromise = reader.ensureAliveSharedLock();
    const precomputedIds = params.precomputedScopeIdsPromise
      ? await params.precomputedScopeIdsPromise
      : null;
    const [krInstall] = await Promise.all([
      installPreparedKeyringTx({
        webPolicyBinding: effectiveWebPolicyBinding,
        warmPrefetchScope: {
          normalizedOrigin: normOrigin,
          userId,
          spaceId,
          precomputedIds,
        },
      }),
      aliveLockPromise,
    ]);
    if (!krInstall.installed || !krInstall.keyring) {
      cachePolicyRef.current = 'memory_noop';
      activeSourceOwnerRef.current = null;
      commitAllDeferred();
      await loadData(authPayload.csrf_token, scopedUser, archiveView);
      return false;
    }

    const canonicalScope = buildCanonicalScope(normOrigin, userId, spaceId);
    const scopeHash =
      krInstall.prefetchedScope?.scopeHash ??
      (precomputedIds &&
      precomputedIds.keyId === krInstall.keyring.keyId &&
      precomputedIds.installedGen === krInstall.keyring.installedGen &&
      precomputedIds.normalizedOrigin === normOrigin &&
      precomputedIds.userId === userId &&
      precomputedIds.spaceId === spaceId
        ? precomputedIds.scopeHash
        : await deriveScopeHash(krInstall.keyring.hmacKey, canonicalScope));
    reader.setTarget(spaceId, scopeHash);

    const isArchivedTarget = archiveView === 'archived';
    let prefetchedWarmInboxPromise: Promise<InboxSyncPayload> | null = null;
    const maybeStartEarlyWarmInbox = (
      inboxCursor: string,
      aclToken: string,
      savedAtMs: number,
      man: ScopeManifestV2,
    ) => {
      if (prefetchedWarmInboxPromise) return;
      const prevC = man.continuityToken ?? '';
      if (prevC !== continuityToken && (prevC !== '' || continuityToken !== '')) return;
      if (!Number.isFinite(savedAtMs) || Date.now() - savedAtMs > 7 * 24 * 60 * 60 * 1000) return;
      if (!isValidParsedInboxCursor(inboxCursor) || !isAclTokenString(aclToken)) return;
      const warmUrlEarly = buildInboxSyncUrl({
        archived: isArchivedTarget,
        cursor: inboxCursor,
        known_acl_token: aclToken,
        suppressLegacyCursorParams: true,
      });
      prefetchedWarmInboxPromise = apiGet<InboxSyncPayload>(warmUrlEarly);
      // Prevent unhandled rejection if later aborted/unused before await
      prefetchedWarmInboxPromise.catch(() => undefined);
    };

    if (krInstall.prefetchedScope?.manifest) {
      const preMan = krInstall.prefetchedScope.manifest;
      const preRefId = isArchivedTarget
        ? preMan.archivedCheckpointRecordId
        : preMan.activeCheckpointRecordId;
      const preHdr = isArchivedTarget
        ? preMan.archivedCheckpointHeader
        : preMan.activeCheckpointHeader;
      if (preRefId && preHdr) {
        maybeStartEarlyWarmInbox(preHdr.inboxCursor, preHdr.aclToken, preHdr.savedAtMs, preMan);
      }
    }

    const hydrated = await hydrateCandidateSnapshotFromScope({
      normalizedOrigin: normOrigin,
      userId,
      spaceId,
      installedKeyringHint: {
        meta: krInstall.meta,
        keyring: krInstall.keyring,
        scopeHash,
        prefetchedManifest: krInstall.prefetchedScope,
      },
      onManifestReady: (man) => {
        const refId = isArchivedTarget ? man.archivedCheckpointRecordId : man.activeCheckpointRecordId;
        const hdr = isArchivedTarget ? man.archivedCheckpointHeader : man.activeCheckpointHeader;
        if (!refId || !hdr) return;
        maybeStartEarlyWarmInbox(hdr.inboxCursor, hdr.aclToken, hdr.savedAtMs, man);
      },
      onCheckpointReady: (cp, isArc, man) => {
        if (isArc !== isArchivedTarget || !cp || prefetchedWarmInboxPromise) return;
        if (!checkWarmCheckpointPrerequisites({ checkpoint: cp, expectedArchivedView: isArc })) return;
        maybeStartEarlyWarmInbox(cp.inboxCursor, cp.aclToken, cp.savedAtMs, man);
      },
    });

    const sourceOwner = captureSourceOwner({
      meta: krInstall.meta,
      normalizedOrigin: normOrigin,
      userId,
      spaceId,
      scopeHash,
      currentScopeManifestRev: hydrated.manifest?.manifestRev,
    });
    activeSourceOwnerRef.current = sourceOwner;

    if (hydrated.status === 'ok' && hydrated.candidate && sourceOwner) {
      const prevCont = hydrated.manifest?.continuityToken ?? '';
      if (hydrated.manifest && prevCont !== continuityToken && (prevCont !== '' || continuityToken !== '')) {
        await purgeScopeCheckpointsAndTimelinesTx({ sourceOwner, newContinuityToken: continuityToken });
        sourceOwner.startScopeEpoch += 1;
        sourceOwner.reqStartManifestRev = 0;
      } else {
        const candidateCp =
          archiveView === 'archived'
            ? hydrated.candidate.archivedCheckpoint
            : hydrated.candidate.activeCheckpoint;
        if (
          candidateCp &&
          checkWarmCheckpointPrerequisites({
            checkpoint: candidateCp,
            expectedArchivedView: archiveView === 'archived',
          })
        ) {
          const warmSucceeded = await runWarmCacheEntryFlow({
            cand: hydrated.candidate,
            checkpoint: candidateCp,
            sourceOwner,
            archiveView,
            continuityToken,
            scopedUser,
            csrf: authPayload.csrf_token,
            scopePrefix: targetScopePrefix,
            prefetchedPage0Promise: prefetchedWarmInboxPromise,
            commitDeferredIdentityAndSettings: commitAllDeferred,
          });
          if (warmSucceeded) return true;
        }
      }
    }

    commitAllDeferred();
    await loadData(authPayload.csrf_token, scopedUser, archiveView);
    if (!isStillActive()) return true;
    setLoadState('ready');
    if (sourceOwner && hydrated.status !== 'corrupt_scope_isolated') {
      void seedColdScopeInBackground({
        sourceOwner,
        archiveView,
        continuityToken,
        selectedSessionId: selectedIdRef.current,
        scopePrefix: targetScopePrefix,
      }).catch(() => undefined);
    }
    return true;
  }

  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    const hideAndAck = () => {
      globalProtectedCacheStore.hideSynchronously();
      if (cacheReaderRef.current) {
        void cacheReaderRef.current.hideAndAckPendingOps();
      }
    };
    let bc: BroadcastChannel | null = null;
    if (typeof BroadcastChannel === 'function') {
      try {
        bc = new BroadcastChannel(BC_CTRL_CHANNEL);
        bc.onmessage = (ev: MessageEvent) => {
          const t = (ev?.data as { type?: string } | null)?.type;
          if (
            t === 'retire-erased' ||
            t === 'scope-evict' ||
            t === 'foreground-space-changed'
          ) {
            hideAndAck();
          }
        };
      } catch {
        bc = null;
      }
    }
    const onStorage = (ev: StorageEvent) => {
      const k = ev.key ?? '';
      if (
        k === LS_LOCAL_SIGN_OUT_V2 ||
        k.startsWith(LS_RETIRE_OP_PREFIX) ||
        k.startsWith(LS_EVICT_OP_PREFIX) ||
        k.startsWith(LS_SCOPE_EVICT_WAIT_PREFIX)
      ) {
        hideAndAck();
      }
    };
    window.addEventListener('storage', onStorage);

    const unsubProvenance = subscribeApiResponseProvenance((obs) => {
      if (hasWebLocksSupport()) return;
      if (obs.path === '/api/auth/logout') return;
      if (getSharedSignedOutSettlement() !== null) {
        void reconcileCrossDocumentSignedOutObservation({
          dispatchSettlementId: obs.provenance.dispatchSettlementId,
          provenance: obs.provenance,
          onHideProtectedShell: () => {
            globalProtectedCacheStore.hideSynchronously();
          },
        });
      }
    });

    const unsubCookieRecovery = subscribeCookieErrorRecovery((ev) => {
      if (!hasWebLocksSupport()) return;
      globalProtectedCacheStore.hideSynchronously();
      if (ev.classification.tier === 'tier4_account_loss') {
        void runFiveStepRetireWriter({
          cause: {
            kind: 'logout_or_401',
            targetSessionTag: ev.classification.inboundCookieTag,
            dispatchLoginEpochBound: ev.provenance?.dispatchContext?.dispatchLoginEpochBound,
          },
          waitTimeoutMs: 250,
        }).catch(() => undefined);
      } else if (ev.classification.tier === 'tier2_space_loss') {
        const owner = activeSourceOwnerRef.current;
        if (owner) {
          void retireSingleScopeOnAccessLossTx({
            normalizedOrigin: owner.normalizedOrigin,
            userId: owner.userId,
            spaceId: owner.spaceId,
          }).catch(() => undefined);
        }
      } else if (
        ev.classification.tier === 'tier3_resource_loss' &&
        ev.classification.resourceKind === 'session' &&
        ev.classification.sessionId
      ) {
        const owner = activeSourceOwnerRef.current;
        if (owner) {
          void runScopedSessionEvictionWriter({
            sourceOwner: owner,
            rootSessionId: ev.classification.sessionId,
            reason: ev.classification.isPrivacyDeleted ? 'privacy_delete' : 'acl_revoke',
            revocationProofKind: ev.classification.isPrivacyDeleted
              ? null
              : 'concrete_error_no_token',
            revokedTokenDigest: null,
            policyState: cachePolicyRef.current,
            waitTimeoutMs: 250,
          }).catch(() => undefined);
        }
      }
    });

    const unsubPrivacyHandler = registerActivePrivacyDeletionHandler(async ({ spaceId, userId, sessionId }) => {
      globalProtectedCacheStore.hideSynchronously();
      delete sealedTimelineDigestBySessionRef.current[sessionId];
      const owner = activeSourceOwnerRef.current;
      if (owner && owner.spaceId === spaceId && owner.userId === userId) {
        await runScopedSessionEvictionWriter({
          sourceOwner: owner,
          rootSessionId: sessionId,
          reason: 'privacy_delete',
          revocationProofKind: null,
          revokedTokenDigest: null,
          policyState: cachePolicyRef.current,
          waitTimeoutMs: 250,
        });
      }
    });

    return () => {
      bc?.close();
      window.removeEventListener('storage', onStorage);
      unsubProvenance();
      unsubCookieRecovery();
      unsubPrivacyHandler();
      if (cacheReaderRef.current) {
        const r = cacheReaderRef.current;
        cacheReaderRef.current = null;
        void r.dispose();
      }
    };
  }, []);

  useEffect(() => {
    let active = true;
    const signedOut = localSignOutReason();
    if (signedOut) {
      stopNativeNotificationService();
      if (signedOut !== 'complete') setAuthError(pickLocale(locale, '此页面已退出登录，但服务器会话未能确认撤销。请重新登录后重试退出。', 'This page is signed out, but server session revocation could not be confirmed. Sign in again to retry signing out.'));
      setLoadState('login');
      return;
    }
    if (window.AgentHubAndroid && getStoredSpaceId()) {
      stopNativeNotificationService();
      setAuthError(pickLocale(locale, '此客户端暂不支持切换空间。请返回默认空间，或在浏览器中打开所选空间。', 'This client does not support switching spaces yet. Return to your default space or open the selected space in a browser.'));
      setLoadState('login');
      return;
    }
    (async (): Promise<boolean> => {
      let earlyProbePromise: Promise<boolean> | null = null;
      let bootWarmSpaceHint: string | null = null;
      let bootEarlyRawSettingsPromise: Promise<{
        ok: boolean;
        payload: AgentHubSettings | null;
        provenance: AuthProvenanceEcho | null;
      }> | null = null;
      if (hasWebLocksSupport()) {
        const idbSignOut = await readAnySurvivingSignOutWitness();
        if (!active) return true;
        if (idbSignOut) {
          stopNativeNotificationService();
          if (idbSignOut.state !== 'complete') {
            setAuthError(
              pickLocale(
                locale,
                '此页面已退出登录，但服务器会话未能确认撤销。请重新登录后重试退出。',
                'This page is signed out, but server session revocation could not be confirmed. Sign in again to retry signing out.',
              ),
            );
          }
          setLoadState('login');
          return true;
        }
        if (isLocalAdminCacheDisabled()) {
          await runFiveStepRetireWriter({
            cause: { kind: 'local_admin_disable' },
            waitTimeoutMs: 200,
          }).catch(() => undefined);
        } else {
          bootWarmSpaceHint = peekWarmSpaceHintForEarlySettings(getStoredSpaceId());
          if (bootWarmSpaceHint) {
            const targetHint = bootWarmSpaceHint;
            bootEarlyRawSettingsPromise = (async () => {
              try {
                const res = await globalThis.fetch('/api/settings', {
                  method: 'GET',
                  credentials: 'include',
                  cache: 'no-store',
                  headers: { 'X-Space-Id': targetHint },
                });
                const prov = parseAuthProvenanceHeaders(
                  res,
                  peekCurrentSignedOutSettlementId(),
                  null,
                );
                if (!res.ok) return { ok: false, payload: null, provenance: prov };
                const body = (await res.json()) as AgentHubSettings;
                return { ok: true, payload: body, provenance: prov };
              } catch {
                return { ok: false, payload: null, provenance: null };
              }
            })();
          }
          earlyProbePromise = runReservedTwoLegProbe().then(
            () => true,
            () => false,
          );
          await Promise.all([
            runAcyclicRetireRecovery({ waitTimeoutMs: 200 }).catch(() => undefined),
            Promise.race([
              earlyProbePromise,
              new Promise<void>((r) => window.setTimeout(r, 300)),
            ]),
          ]);
        }
      }

      const fetchAndReconcileMe = async (): Promise<{
        payload: AuthPayload;
        prov: AuthProvenanceEcho | null;
        meta: CacheMetaV2 | null;
        prestartedSettingsPromise: ReturnType<typeof loadSettingsWithProvenance> | null;
        precomputedScopeIdsPromise: Promise<PrecomputedWarmScopeIdsV2 | null> | null;
      }> => {
        for (let attempt = 0; attempt < 2; attempt += 1) {
          const dispatchCtx = hasWebLocksSupport()
            ? await healMirrorsAndCaptureDispatch({ requestedSpaceId: getStoredSpaceId() })
            : undefined;
          const specSpaceHint =
            dispatchCtx?.hasBoundSession && !isLocalAdminCacheDisabled()
              ? (getStoredSpaceId() ?? dispatchCtx.hintActiveSpaceId ?? null)
              : null;
          const earlyRawSettingsPromise =
            attempt === 0 &&
            bootEarlyRawSettingsPromise &&
            specSpaceHint &&
            bootWarmSpaceHint === specSpaceHint
              ? bootEarlyRawSettingsPromise
              : specSpaceHint
                ? (async (): Promise<{
                    ok: boolean;
                    payload: AgentHubSettings | null;
                    provenance: AuthProvenanceEcho | null;
                  }> => {
                    try {
                      const res = await globalThis.fetch('/api/settings', {
                        method: 'GET',
                        credentials: 'include',
                        cache: 'no-store',
                        headers: { 'X-Space-Id': specSpaceHint },
                      });
                      const prov = parseAuthProvenanceHeaders(
                        res,
                        dispatchCtx?.dispatchSettlementId ?? peekCurrentSignedOutSettlementId(),
                        dispatchCtx ?? null,
                      );
                      if (!res.ok) return { ok: false, payload: null, provenance: prov };
                      const body = (await res.json()) as AgentHubSettings;
                      return { ok: true, payload: body, provenance: prov };
                    } catch {
                      return { ok: false, payload: null, provenance: null };
                    }
                  })()
                : null;
          let payload: AuthPayload;
          if (hasWebLocksSupport()) {
            const locked = await runCooperativeAuthTransport({
              onLockTimeoutLatchMemoryNoop: () => {
                cachePolicyRef.current = 'memory_noop';
              },
              executeInsideLock: () =>
                apiGet<AuthPayload>('/api/auth/me', { dispatchContext: dispatchCtx }),
            });
            if (!locked.ok) {
              const direct = await apiGet<AuthPayload>('/api/auth/me');
              return {
                payload: direct,
                prov: getApiResponseProvenance(direct),
                meta: null,
                prestartedSettingsPromise: null,
                precomputedScopeIdsPromise: null,
              };
            }
            payload = locked.value;
          } else {
            payload = await apiGet<AuthPayload>('/api/auth/me');
          }
          const prov = getApiResponseProvenance(payload);
          const requestedSpace = getStoredSpaceId();
          if (requestedSpace && payload.space?.space_id !== requestedSpace) {
            throw new Error('SPACE_MISMATCH');
          }
          if (
            hasWebLocksSupport() &&
            dispatchCtx &&
            prov?.headersValid &&
            prov.credentialSelected === 'cookie' &&
            prov.authenticatedActorMode === 'cookie' &&
            isHex64String(payload.session_tag) &&
            payload.session_tag === prov.inboundCookieTag
          ) {
            let specSettings: ReturnType<typeof loadSettingsWithProvenance> | null = null;
            if (payload.space?.space_id && !isLocalAdminCacheDisabled()) {
              setAuthenticatedSpace(payload.space.space_id, false);
              if (earlyRawSettingsPromise && specSpaceHint === payload.space.space_id) {
                specSettings = earlyRawSettingsPromise.then((raw) => {
                  if (raw.ok && raw.payload) {
                    return {
                      payload: raw.payload,
                      provenance: raw.provenance,
                      isSyntheticFallback: false,
                    };
                  }
                  return loadSettingsWithProvenance();
                });
              } else {
                specSettings = loadSettingsWithProvenance();
              }
              specSettings.catch(() => undefined);
            }
            const rec = await runTMeReconcileTx({
              activeSessionTag: payload.session_tag,
              userId: payload.user.id ?? '',
              normalizedOrigin: normalizeOriginString(),
              resolvedSpaceId: payload.space?.space_id ?? null,
              reqTransitionFloor: dispatchCtx.reqTransitionFloor,
              reqScopeRev: dispatchCtx.reqScopeRev,
            });
            if (rec.status === 'rejected_retired_tag') {
              setAuthenticatedSpace(requestedSpace, false);
              throw new Error('SESSION_TAG_RETIRED');
            }
            if (rec.status === 'retry_fresh_me' && attempt === 0) {
              setAuthenticatedSpace(requestedSpace, false);
              continue;
            }
            if (rec.status === 'accepted') {
              boundSessionTagRef.current = payload.session_tag;
              return {
                payload,
                prov,
                meta: rec.meta,
                prestartedSettingsPromise: specSettings,
                precomputedScopeIdsPromise: dispatchCtx.precomputedScopeIdsPromise ?? null,
              };
            }
            setAuthenticatedSpace(requestedSpace, false);
          }
          return {
            payload,
            prov,
            meta: null,
            prestartedSettingsPromise: null,
            precomputedScopeIdsPromise: null,
          };
        }
        throw new Error('AUTH_ME_RECONCILE_EXHAUSTED');
      };

      const { payload, prov, meta, prestartedSettingsPromise, precomputedScopeIdsPromise } =
        await fetchAndReconcileMe();
      if (!active) return true;
      setAuthenticatedSpace(payload.space?.space_id ?? null, !window.AgentHubAndroid);
      setAuthenticatedUser(payload.user.id ?? null);
      const scopedUser = userForSpace(payload);
      let identityCommitted = false;
      let settingsCommitted = false;
      const commitDeferredIdentity = (settingsPayload?: AgentHubSettings | null) => {
        if (!identityCommitted) {
          identityCommitted = true;
          setUser(scopedUser);
          setActiveSpace(payload.space ?? null);
          setAvailableSpaces(payload.spaces);
          setCsrfToken(payload.csrf_token);
        }
        if (settingsPayload && !settingsCommitted) {
          settingsCommitted = true;
          setSettings(settingsPayload);
          adoptAccountTheme(settingsPayload.preferences.theme_mode);
          setLocale(settingsPayload.preferences.locale);
          setVoiceInputMode(settingsPayload.preferences.voice_mode);
          setWorkerInstallDraft((current) => ({
            ...current,
            max_concurrent_jobs: settingsPayload.worker_runtime_defaults.max_concurrent_jobs,
            job_poll_interval_seconds: settingsPayload.worker_runtime_defaults.job_poll_interval_seconds,
            heartbeat_interval_seconds: settingsPayload.worker_runtime_defaults.heartbeat_interval_seconds,
          }));
        }
      };
      if (payload.space === null) {
        commitDeferredIdentity();
        stopNativeNotificationService();
        setLoadState('spaces');
        return true;
      }
      return executeSpaceEntryWithCachePolicy({
        authPayload: payload,
        authProvenance: prov,
        reconciledMeta: meta,
        scopedUser,
        archiveView: sessionArchiveViewRef.current,
        isStillActive: () => active,
        prestartedProbePromise: earlyProbePromise,
        prestartedSettingsPromise,
        precomputedScopeIdsPromise,
        commitDeferredIdentity,
      });
    })()
      .then((alreadyHandledFinalState) => {
        if (alreadyHandledFinalState) return;
        if (active) setLoadState('ready');
      })
      .catch(() => {
        if (active) {
          setUser(null);
          setCsrfToken('');
          if (getStoredSpaceId()) setAuthError(pickLocale(locale, '无法访问所选空间，请重新登录或返回默认空间。', 'The selected space is unavailable. Sign in again or return to your default space.'));
          setLoadState('login');
        }
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    const nextSessionId = selectedSession?.session_id ?? null;
    const nextTitle = selectedSession ? sessionTitle(selectedSession) : '';
    const nextControls = controlsFromSession(selectedSession);
    if (hydratedDraftSessionIdRef.current !== nextSessionId) {
      hydratedDraftSessionIdRef.current = nextSessionId;
      setTitleDraft(nextTitle);
      setControlsDraft(nextControls);
      setIsTitleDirty(false);
      controlsDirtyRef.current = false;
      setIsControlsDirty(false);
      return;
    }
    if (!isTitleDirty && titleDraft !== nextTitle) {
      setTitleDraft(nextTitle);
    }
    if (!controlsDirtyRef.current && !isControlsDirty && !sameControlsDraft(controlsDraft, nextControls)) {
      setControlsDraft(nextControls);
    }
  }, [
    controlsDraft,
    isControlsDirty,
    isTitleDirty,
    selectedSession?.controls,
    selectedSession?.display_title,
    selectedSession?.session_id,
    titleDraft,
  ]);

  useEffect(() => {
    const nextWorkerId = selectedWorker?.worker_id ?? null;
    const nextDraft = workerRuntimeDraftFromWorker(selectedWorker);
    if (hydratedWorkerRuntimeIdRef.current !== nextWorkerId) {
      hydratedWorkerRuntimeIdRef.current = nextWorkerId;
      setWorkerRuntimeDraft(nextDraft);
      workerRuntimeDirtyRef.current = false;
      setIsWorkerRuntimeDirty(false);
      return;
    }
    if (
      !workerRuntimeDirtyRef.current &&
      !isWorkerRuntimeDirty &&
      !sameWorkerRuntimeDraft(workerRuntimeDraft, nextDraft)
    ) {
      setWorkerRuntimeDraft(nextDraft);
    }
  }, [isWorkerRuntimeDirty, selectedWorker, workerRuntimeDraft]);

  useEffect(() => {
    if (launchMode !== 'none') return;
    if (!launchDraft.worker_id && workers.length > 0) {
      setLaunchDraft(emptyLaunchDraft(workers[0]));
    }
  }, [launchMode, launchDraft.worker_id, workers]);

  useEffect(() => {
    if (!workerInstallOpen) return;
    setWorkerInstallDraft((current) => ({
      ...current,
      api_url: current.api_url || window.location.origin,
      worker_id: current.worker_id || normalizeWorkerInstallDraft(window.location.origin, workers).worker_id,
      label: current.label || current.worker_id || normalizeWorkerInstallDraft(window.location.origin, workers).worker_id,
    }));
  }, [workerInstallOpen, workers]);

  useEffect(() => {
    if (!timelineFilters.some((filter) => filter.id === timelineFilter)) {
      setTimelineFilter('all');
    }
  }, [timelineFilter, timelineFilters]);

  useEffect(() => {
    let cleanupAction: (() => void) | undefined;
    let stopped = false;
    listenForNativeNotificationActions((action) => {
      const sessionId = typeof action.sessionId === 'string' ? action.sessionId : null;
      if (!sessionId) return;
      const permissionId = typeof action.permissionId === 'string' ? action.permissionId : null;
      if (permissionId) setFocusedPermissionId(permissionId);
      openSession(sessionId, 'thread');
      setNotice('');
    })
      .then((cleanup) => {
        if (stopped) cleanup();
        else cleanupAction = cleanup;
      })
      .catch(() => undefined);
    return () => {
      stopped = true;
      cleanupAction?.();
    };
  }, []);

  useEffect(() => {
    if (!selectedSession || timelineBySession[selectedSession.session_id]) return;
    void loadTimelineForSession(selectedSession.session_id).catch(() => undefined);
  }, [selectedSession?.session_id]);

  useEffect(() => {
    if (!focusedPermissionId || mobilePane !== 'thread') return;
    const target = document.querySelector<HTMLElement>(`[data-permission-id="${focusedPermissionId}"]`);
    if (!target) return;
    target.scrollIntoView?.({ block: 'start', behavior: 'smooth' });
    setFocusedPermissionId(null);
  }, [focusedPermissionId, mobilePane, selectedSession?.session_id, selectedPermissionStateKey, latestVisibleTimelineKey]);

  useEffect(() => {
    if (loadState === 'ready') startNativeNotificationService();
  }, [loadState]);

  useEffect(() => {
    if (loadState !== 'ready' || serverNotifications === null || !csrfToken) return;
    serverNotifications
      .filter((notification) => notification.status === 'pending')
      .forEach((notification) => void claimServerNotification(notification).catch(() => undefined));
  }, [csrfToken, loadState, serverNotifications]);

  useEffect(() => {
    if (loadState !== 'ready' || !postPaintRailHydrated) return;
    void loadEvents().catch(() => undefined);
  }, [loadState]);

  const incrementalSyncPromiseRef = useRef<Promise<void> | null>(null);

  const runSingleIncrementalSyncPass = async () => {
    const selectedSessionId = selectedIdRef.current;
    const currentArchiveView = sessionArchiveViewRef.current;
    const sessionsBeforeSync = sessionsRef.current;
    const selectedBeforeSync =
      selectedSessionId
        ? sessionsBeforeSync.find((session) => session.session_id === selectedSessionId) ?? null
        : null;
    const timelineBeforeDelta = selectedSessionId ? (timelineBySessionRef.current[selectedSessionId] ?? []) : [];
    const [inboxDelta, , , sessionDelta] = await Promise.all([
      loadInboxDelta(currentArchiveView),
      loadPermissionDelta(),
      loadNotificationLedger(),
      selectedSessionId ? loadSessionDelta(selectedSessionId) : Promise.resolve(null),
    ]);
    let sessionChanged = false;
    if (selectedSessionId && sessionDelta) {
      sessionChanged = sessionDelta.items.length > 0;
      const selectedInboxSession =
        inboxDelta?.items.find((session) => session.session_id === selectedSessionId) ?? null;
      const selectedSyncedSession = selectedInboxSession ?? sessionDelta.session;
      const summaryChanged =
        Boolean(selectedSyncedSession && selectedBeforeSync) &&
        (
          selectedSyncedSession.last_activity_at !== selectedBeforeSync?.last_activity_at ||
          selectedSyncedSession.last_message !== selectedBeforeSync?.last_message ||
          selectedSyncedSession.activity_summary !== selectedBeforeSync?.activity_summary ||
          selectedSyncedSession.status !== selectedBeforeSync?.status
        );
      const mergedDeltaTimeline = mergeTimelineItems(timelineBeforeDelta, sessionDelta.items);
      const timelineStillMissingSummary =
        summaryChanged && !timelineReflectsSessionLastMessage(selectedSyncedSession, mergedDeltaTimeline);
      const timelineStillBehindSession =
        Boolean(selectedSyncedSession) &&
        sessionSummaryOutrunsTimeline(selectedSyncedSession, mergedDeltaTimeline) &&
        !timelineReflectsSessionLastMessage(selectedSyncedSession, mergedDeltaTimeline);
      if (
        (summaryChanged && (sessionDelta.items.length === 0 || timelineStillMissingSummary)) ||
        timelineStillBehindSession
      ) {
        sessionChanged = true;
        await loadTimelineForSession(selectedSessionId, { force: true });
      }
      const deltaHasConversationItem = sessionDelta.items.some((item) =>
        ['user_message', 'assistant_message', 'reasoning'].includes(item.item_type),
      );
      const allowFullReload = sessionDelta.items.length === 0 || !deltaHasConversationItem;
      if (sessionDelta.timeline_digest) {
        const nextDigest = sessionDelta.timeline_digest;
        const previousDigest = selectedTimelineDigestRef.current[selectedSessionId];
        const hasLoadedTimeline = Boolean(timelineBySessionRef.current[selectedSessionId]);
        if (
          allowFullReload &&
          ((previousDigest && previousDigest !== nextDigest) || (!previousDigest && hasLoadedTimeline))
        ) {
          sessionChanged = true;
          await loadTimelineForSession(selectedSessionId, { force: true });
        }
        selectedTimelineDigestRef.current[selectedSessionId] = nextDigest;
      } else {
        await refreshSelectedTimelineIfDigestChanged(selectedSessionId, {
          allowFullReload,
        });
      }
    }
    const now = Date.now();
    const dataChanged =
      sessionChanged
      || sessionsRef.current !== sessionsBeforeSync
      || (inboxDelta?.items.length ?? 0) > 0
      || (inboxDelta?.removed_session_ids.length ?? 0) > 0;
    if (
      dataChanged
      || statusDetailsOpenRef.current
      || mobilePaneRef.current === 'me'
      || now - lastSyncedAtStateUpdatedRef.current >= 55_000
    ) {
      lastSyncedAtStateUpdatedRef.current = now;
      setLastSyncedAt(new Date(now).toISOString());
    }
  };
  const runSingleIncrementalSyncPassRef = useRef(runSingleIncrementalSyncPass);
  runSingleIncrementalSyncPassRef.current = runSingleIncrementalSyncPass;

  const handleStreamIncrementalChange = useCallback(async () => {
    if (incrementalSyncPromiseRef.current) {
      await incrementalSyncPromiseRef.current.catch(() => undefined);
    }
    const pass = runSingleIncrementalSyncPassRef.current();
    incrementalSyncPromiseRef.current = pass;
    try {
      await pass;
    } finally {
      if (incrementalSyncPromiseRef.current === pass) {
        incrementalSyncPromiseRef.current = null;
      }
    }
  }, []);

  const performFullStreamResync = async (): Promise<{ streamCursor?: string | null }> => {
    const currentArchiveView = sessionArchiveViewRef.current;
    const requestScopePrefix = syncScopePrefixRef.current;
    const scopeKey = getInboxScopeKey(currentArchiveView, requestScopePrefix);
    try {
      // 1) Authoritative inbox sync with known_acl_token = "" and cursor = ""
      const inboxPayload = await loadInboxDelta(currentArchiveView, {
        forceFullAclSync: true,
        fullScan: true,
        inPlaceReconcile: true,
        deferStreamCursorPromotion: true,
      });
      // 2) Full permissions list refresh
      const permissionPayload = await apiGet<{ items: AgentPermission[] }>('/api/permissions');
      if (syncScopePrefixRef.current !== requestScopePrefix) {
        throw new DOMException('Sync scope changed', 'AbortError');
      }
      setPermissions(permissionPayload.items);
      permissionCursorRef.current = permissionCursorForItems(permissionPayload.items);

      // 3) Full notifications list refresh (rethrow on error so mid-recovery failure keeps recoveryPending = true!)
      const notificationPayload = await loadNotificationLedger({ throwOnError: true });
      if (syncScopePrefixRef.current !== requestScopePrefix) {
        throw new DOMException('Sync scope changed', 'AbortError');
      }
      if (notificationPayload === null) {
        alertNewPendingPermissions(permissionPayload.items);
      }

      // 4) If selectedSessionId is active, full timeline replacement (purging deleted timeline rows!)
      const activeSelectedId = selectedIdRef.current;
      setTimelineBySession((current) => {
        if (!activeSelectedId) {
          timelineBySessionRef.current = {};
          return {};
        }
        const existingSelected = current[activeSelectedId];
        const next: Record<string, AgentTimelineItem[]> = existingSelected ? { [activeSelectedId]: existingSelected } : {};
        timelineBySessionRef.current = next;
        return next;
      });
      if (activeSelectedId) {
        await loadTimelineForSession(activeSelectedId, { force: true, replace: true });
      }

      const promotedStreamCursor =
        typeof inboxPayload.stream_cursor === 'string'
          ? inboxPayload.stream_cursor
          : streamAnchorCursorRef.current;
      streamAnchorCursorRef.current = promotedStreamCursor;
      setStreamAnchorCursor(promotedStreamCursor);
      setStreamBaselineReady(true);
      const now = Date.now();
      lastSyncedAtStateUpdatedRef.current = now;
      setLastSyncedAt(new Date(now).toISOString());
      return { streamCursor: promotedStreamCursor };
    } catch (error) {
      delete aclTokenByScopeRef.current[scopeKey];
      forceFullAclOnNextSyncRef.current = true;
      throw error;
    }
  };
  const performFullStreamResyncRef = useRef(performFullStreamResync);
  performFullStreamResyncRef.current = performFullStreamResync;

  const handleStreamFullResync = useCallback(() => performFullStreamResyncRef.current(), []);

  const handleStreamDisconnect = useCallback(() => {
    forceFullAclOnNextSyncRef.current = true;
    aclTokenByScopeRef.current = {};
  }, []);

  const handleStreamAuthRevoked = useCallback(() => {
    if (user?.id) clearPrivacyRecoveryForUser(user.id);
    if (user?.id) clearAssistantRecovery(user.id);
    stopNativeNotificationService();
    fenceRevokedAccessContext();
    clearActiveSpace();
    setAuthenticatedSpace(null, false);
    setAuthenticatedUser(null, true);
    setAssistantOpen(false);
    setAssistantVisited(false);
    setAssistantReading(null);
    setActiveSpace(null);
    setAvailableSpaces(undefined);
    setUser(null);
    setCsrfToken('');
    sessionsRef.current = [];
    setSessions([]);
    setWorkers([]);
    setJobs([]);
    setEvents([]);
    setSchedules([]);
    setProviders([]);
    setPermissions([]);
    setServerNotifications(null);
    setSecrets([]);
    setTasks([]);
    setTaskDetail(null);
    selectedTaskIdRef.current = null;
    setSelectedTaskId(null);
    replyComposerRef.current?.clearAllDrafts();
    islandComposerRef.current?.clearAllDrafts();
    setComposerAttachments([]);
    inboxCursorByScopeRef.current = {};
    inboxInFlightByScopeRef.current = {};
    checkedAuthorizedByScopeRef.current = {};
    aclTokenByScopeRef.current = {};
    provenAuthorizedByScopeRef.current = {};
    pendingWarmAuthSetBuilderRef.current = {};
    inboxBootstrappedByScopeRef.current = {};
    inboxUnsupportedByScopeRef.current = {};
    forceFullAclOnNextSyncRef.current = false;
    streamAnchorCursorRef.current = '';
    setStreamAnchorCursor('');
    setStreamBaselineReady(false);
    permissionCursorRef.current = '';
    sessionAfterSeqRef.current = {};
    sessionAfterCursorRef.current = {};
    sessionDeltaSyncedAtRef.current = {};
    selectedTimelineDigestRef.current = {};
    timelineBySessionRef.current = {};
    setTimelineBySession({});
    pendingOptimisticTimelineRef.current = {};
    selectedIdRef.current = null;
    setSelectedId(null);
    setAuthError(
      pickLocale(
        locale,
        '当前访问权限已失效，请重新登录或切换工作空间。',
        'Your access to this workspace has ended. Please sign in again or switch spaces.',
      ),
    );
    setLoadState('login');
  }, [locale, user?.id]);

  const spaceStream = useSpaceEventStream({
    enabled:
      loadState === 'ready' &&
      postPaintRailHydrated &&
      Boolean(user?.id) &&
      Boolean(activeSpace?.space_id) &&
      streamBaselineReady &&
      typeof globalThis.EventSource === 'function',
    spaceId: activeSpace?.space_id,
    userId: user?.id,
    authSessionEpoch,
    initialCursor: streamAnchorCursor,
    onCursorChange: (nextCursor) => {
      streamAnchorCursorRef.current = nextCursor;
      setStreamAnchorCursor(nextCursor);
    },
    onIncrementalChange: handleStreamIncrementalChange,
    onFullResync: handleStreamFullResync,
    onAuthRevoked: handleStreamAuthRevoked,
    onStreamDisconnect: handleStreamDisconnect,
  });

  // Establish initial baseline inbox sync anchor when EventSource is available and space is ready.
  useEffect(() => {
    if (
      loadState !== 'ready' ||
      !postPaintRailHydrated ||
      !user?.id ||
      !activeSpace?.space_id ||
      streamBaselineReady ||
      spaceStream.permanentlyRevoked ||
      typeof globalThis.EventSource !== 'function'
    ) {
      return undefined;
    }
    let cancelled = false;
    if (coldCacheSeedInFlightRef.current) {
      return () => {
        cancelled = true;
      };
    }
    void loadInboxDelta(sessionArchiveViewRef.current, { forceFullAclSync: true }).catch(() => {
      if (!cancelled) {
        // Even if initial inbox sync fails transiently, keep 15s HTTP fallback polling active.
      }
    });
    return () => {
      cancelled = true;
    };
  }, [activeSpace?.space_id, authSessionEpoch, loadState, postPaintRailHydrated, spaceStream.permanentlyRevoked, streamBaselineReady, user?.id]);

  useLayoutEffect(() => {
    if (loadState !== 'ready' || spaceStream.permanentlyRevoked) return undefined;
    let stopped = false;

    const syncNow = async () => {
      if (stopped || spaceStream.permanentlyRevoked) return;
      if (spaceStream.recoveryPending) {
        await spaceStream.retryRecoveryIfPending();
        return;
      }
      if (incrementalSyncPromiseRef.current) return;
      const pass = runSingleIncrementalSyncPassRef.current();
      incrementalSyncPromiseRef.current = pass;
      try {
        await pass;
      } catch (error) {
        if ((error as { name?: string })?.name === 'AbortError') return;
        if (!stopped) setNotice('同步失败，稍后重试');
      } finally {
        if (incrementalSyncPromiseRef.current === pass) {
          incrementalSyncPromiseRef.current = null;
        }
      }
    };

    const intervalId = window.setInterval(() => {
      if (document.visibilityState !== 'hidden') void syncNow();
    }, spaceStream.pollIntervalMs);
    const handleFocus = () => void syncNow();
    const handleVisibility = () => {
      if (document.visibilityState === 'visible') void syncNow();
    };
    window.addEventListener('focus', handleFocus);
    document.addEventListener('visibilitychange', handleVisibility);
    return () => {
      stopped = true;
      window.clearInterval(intervalId);
      window.removeEventListener('focus', handleFocus);
      document.removeEventListener('visibilitychange', handleVisibility);
    };
  }, [
    loadState,
    selectedId,
    sessionArchiveView,
    spaceStream.permanentlyRevoked,
    spaceStream.pollIntervalMs,
    spaceStream.recoveryPending,
    spaceStream.retryRecoveryIfPending,
    user,
  ]);



  async function handleLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (signingIn) return;
    const form = new FormData(event.currentTarget);
    setSigningIn(true);
    setAuthError('');
    clearActiveSpace();
    setAuthenticatedUser(null);
    try {
      const loginBody = {
        email: String(form.get('email')),
        password: String(form.get('password')),
      };
      let payload: AuthPayload;
      if (hasWebLocksSupport()) {
        const locked = await runCooperativeAuthTransport({
          onLockTimeoutLatchMemoryNoop: () => {
            cachePolicyRef.current = 'memory_noop';
          },
          executeInsideLock: () => apiPost<AuthPayload>('/api/auth/login', loginBody),
        });
        payload = locked.ok ? locked.value : await apiPost<AuthPayload>('/api/auth/login', loginBody);
      } else {
        payload = await apiPost<AuthPayload>('/api/auth/login', loginBody);
      }
      const loginProv = getApiResponseProvenance(payload);
      flushNativeCookies();
      clearLocalSignOut();
      let issuedMeta: Awaited<ReturnType<typeof runTIssueTx>> | null = null;
      if (hasWebLocksSupport() && isHex64String(payload.issued_session_tag)) {
        boundSessionTagRef.current = payload.issued_session_tag;
        issuedMeta = await runTIssueTx({
          issuedSessionTag: payload.issued_session_tag,
          userId: payload.user.id ?? '',
          normalizedOrigin: normalizeOriginString(),
          spaceId: payload.space?.space_id ?? null,
        });
      } else if (!hasWebLocksSupport() && isHex64String(payload.issued_session_tag)) {
        await runLocklessAuthenticatedClaimFlow({
          sendAuthMutation: async () => ({
            result: payload,
            issuedSessionTag: payload.issued_session_tag!,
          }),
        }).catch(() => undefined);
      }
      setAuthenticatedSpace(payload.space?.space_id ?? null, !window.AgentHubAndroid);
      setAuthenticatedUser(payload.user.id ?? null);
      setAuthSessionEpoch((epoch) => epoch + 1);
      const scopedUser = userForSpace(payload);
      setUser(scopedUser);
      setActiveSpace(payload.space ?? null);
      setAvailableSpaces(payload.spaces);
      setCsrfToken(payload.csrf_token);
      if (payload.space === null) {
        stopNativeNotificationService();
        setLoadState('spaces');
        return;
      }
      if (issuedMeta && isHex64String(payload.issued_session_tag)) {
        const handled = await executeSpaceEntryWithCachePolicy({
          authPayload: { ...payload, session_tag: payload.issued_session_tag },
          authProvenance: loginProv?.headersValid
            ? {
                ...loginProv,
                credentialSelected: 'cookie',
                authenticatedActorMode: 'cookie',
                inboundCookieTag: payload.issued_session_tag,
                headersValid: true,
              }
            : null,
          reconciledMeta: issuedMeta,
          scopedUser,
          archiveView: sessionArchiveViewRef.current,
          isStillActive: () => true,
        });
        if (!handled) setLoadState('ready');
      } else {
        const loadedSettings = await loadSettings();
        if (!hadStoredAppModeRef.current && payload.space && loadedSettings.features?.work_graph_v2_api_enabled) {
          setAppMode('workbench');
        }
        await loadData(payload.csrf_token, scopedUser);
        setLoadState('ready');
      }
    } catch {
      setAuthError(pickLocale(locale, '登录失败，请检查账号和密码后重试。', 'Sign-in failed. Check your email and password and try again.'));
    } finally {
      setSigningIn(false);
    }
  }

  async function handleRefresh() {
    if (isRefreshing) return;
    setIsRefreshing(true);
    setNotice('正在后台刷新，当前会话不会被切换');
    try {
      await loadData();
      void loadEvents().catch(() => undefined);
      setNotice('后台刷新完成');
    } catch (error) {
      setNotice(`刷新失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsRefreshing(false);
    }
  }

  async function handleLocaleChange(nextLocale: LocaleCode) {
    const preferences = await patchPreferences({ locale: nextLocale });
    setNotice(pickLocale(preferences.locale, '语言已更新', 'Language updated'));
  }

  async function handleThemeModeChange(nextTheme: ThemeMode) {
    setThemePreference(nextTheme);
    if (nextTheme === 'system') return;
    try {
      await patchPreferences({ theme_mode: nextTheme });
    } catch (error) {
      setNotice(`外观保存失败：${error instanceof Error ? error.message : '未知错误'}`);
    }
  }

  async function handleVoicePreferenceChange(values: Partial<UserPreferences>) {
    await patchPreferences(values);
    setNotice(locale === 'en-US' ? 'Voice defaults saved' : '语音默认项已保存');
  }

  async function handleWorkerRuntimeDefaultsChange(values: Partial<WorkerRuntimeDefaults>) {
    await patchWorkerRuntimeDefaults(values);
    setNotice(locale === 'en-US' ? 'Worker runtime defaults saved' : 'Worker 运行参数已保存');
  }

  async function switchSessionArchiveView(view: SessionArchiveView) {
    if (view === sessionArchiveView) return;
    setSessionArchiveView(view);
    setSessionSelectionMode(false);
    setSelectedSessionIds(new Set());
    selectedIdRef.current = null;
    setSelectedId(null);
    try {
      await loadData(undefined, user, view);
    } catch (error) {
      setNotice(`切换会话视图失败：${error instanceof Error ? error.message : '未知错误'}`);
    }
  }

  function openStartSession() {
    launchModeRef.current = 'start';
    notificationInboxOpenRef.current = false;
    setLaunchMode('start');
    setNotificationInboxOpen(false);
    setLaunchDraft(emptyLaunchDraft(workers[0], undefined));
    pushMobileHistoryState({ launchMode: 'start', notificationInboxOpen: false, workerInstallOpen: false });
  }

  function openWorkerInstall() {
    setWorkerEnrollment(null);
    setWorkerInstallDraft(normalizeWorkerInstallDraft(window.location.origin, workers));
    workerInstallOpenRef.current = true;
    notificationInboxOpenRef.current = false;
    setWorkerInstallOpen(true);
    setNotificationInboxOpen(false);
    pushMobileHistoryState({ workerInstallOpen: true, notificationInboxOpen: false, launchMode: 'none' });
  }

  function openInviteDialog() {
    if (!canAdmin(user)) return;
    setInviteDraft(emptyInviteDraft);
    setCreatedInvite(null);
    setInviteOpen(true);
  }

  function openForkSession() {
    if (!selectedSession) return;
    launchModeRef.current = 'fork';
    notificationInboxOpenRef.current = false;
    setLaunchMode('fork');
    setNotificationInboxOpen(false);
    setLaunchDraft(emptyLaunchDraft(selectedWorker ?? workers[0], selectedSession));
    pushMobileHistoryState({ launchMode: 'fork', notificationInboxOpen: false, workerInstallOpen: false });
  }

  function closeLaunchDialog() {
    launchModeRef.current = 'none';
    setLaunchMode('none');
    replaceMobileHistoryState({ launchMode: 'none' });
  }

  function closeWorkerInstall() {
    workerInstallOpenRef.current = false;
    setWorkerInstallOpen(false);
    replaceMobileHistoryState({ workerInstallOpen: false });
  }

  function closeInviteDialog() {
    setInviteOpen(false);
    setCreatedInvite(null);
  }

  function closeNotificationInbox() {
    notificationInboxOpenRef.current = false;
    setNotificationInboxOpen(false);
    replaceMobileHistoryState({ notificationInboxOpen: false });
  }

  async function handleLogout() {
    globalProtectedCacheStore.hideSynchronously();
    if (cacheReaderRef.current) {
      void cacheReaderRef.current.hideAndAckPendingOps();
    }
    if (user?.id) clearPrivacyRecoveryForUser(user.id);
    if (user?.id) clearAssistantRecovery(user.id);
    clearAgentHubSessionStorage();
    setAssistantOpen(false); setAssistantVisited(false); setAssistantReading(null);
    setAuthenticatedUser(null, true);
    stopNativeNotificationService();
    rememberLocalSignOut('pending');
    setLoadState('loading');
    let revokeFailed = false;
    try {
      if (hasWebLocksSupport()) {
        await runCooperativeAuthTransport({
          isLogout: true,
          executeInsideLock: () => apiPost<{ ok: boolean }>('/api/auth/logout', {}, csrfToken),
        });
      } else {
        const logoutRes = await apiPost<{ ok: boolean }>('/api/auth/logout', {}, csrfToken);
        const logoutProv = getApiResponseProvenance(logoutRes);
        if (logoutProv?.headersValid) {
          const settled = await runCompensatingSignOutSettlement({
            onHideProtectedShell: () => globalProtectedCacheStore.hideSynchronously(),
          });
          if (settled.outcome !== 'settled_signed_out') {
            revokeFailed = true;
          }
        }
      }
    } catch {
      if (!hasWebLocksSupport()) {
        const errProv = getApiResponseProvenance();
        if (errProv?.headersValid) {
          const settled = await runCompensatingSignOutSettlement({
            onHideProtectedShell: () => globalProtectedCacheStore.hideSynchronously(),
          });
          revokeFailed = settled.outcome !== 'settled_signed_out';
        } else {
          revokeFailed = true;
        }
      } else {
        revokeFailed = true;
      }
    } finally {
      const witnessState = revokeFailed ? 'failed' : 'complete';
      rememberLocalSignOut(witnessState);
      if (hasWebLocksSupport()) {
        const targetTag = boundSessionTagRef.current;
        boundSessionTagRef.current = null;
        activeSourceOwnerRef.current = null;
        await runFiveStepRetireWriter({
          cause: {
            kind: 'logout_or_401',
            targetSessionTag: targetTag,
            signedOutWitness: {
              state: witnessState,
              settlementId: null,
              settledInboundCookieTag: 'none',
              updatedAtMs: Date.now(),
            },
          },
          waitTimeoutMs: 250,
        }).catch(() => undefined);
      }
      clearActiveSpace();
      setActiveSpace(null);
      setAvailableSpaces(undefined);
      setAuthError(revokeFailed ? pickLocale(locale, '此页面已退出登录，但服务器会话未能确认撤销。请重新登录后重试退出。', 'This page is signed out, but server session revocation could not be confirmed. Sign in again to retry signing out.') : '');
      setUser(null);
      setCsrfToken('');
      setSessions([]);
      setWorkers([]);
      setJobs([]);
      setEvents([]);
      setSchedules([]);
      setProviders([]);
      setPermissions([]);
      setSecrets([]);
      setTasks([]);
      setTaskDetail(null);
      setSelectedTaskId(null);
      replyComposerRef.current?.clearAllDrafts();
      islandComposerRef.current?.clearAllDrafts();
      setComposerAttachments([]);
      inboxCursorByScopeRef.current = {};
      inboxInFlightByScopeRef.current = {};
      checkedAuthorizedByScopeRef.current = {};
      aclTokenByScopeRef.current = {};
      provenAuthorizedByScopeRef.current = {};
      inboxBootstrappedByScopeRef.current = {};
      inboxUnsupportedByScopeRef.current = {};
      forceFullAclOnNextSyncRef.current = false;
      streamAnchorCursorRef.current = '';
      streamBaselineSeededPrefixRef.current = '';
      setStreamAnchorCursor('');
      setStreamBaselineReady(false);
      sessionDeltaSyncedAtRef.current = {};
      sealedTimelineDigestBySessionRef.current = {};
      setTimelineBySession({});
      pendingOptimisticTimelineRef.current = {};
      selectedIdRef.current = null;
      setSelectedId(null);
      setLoadState('login');
      window.location.replace(`/?signed_out=1${revokeFailed ? '&server_revoke=failed' : ''}`);
    }
  }

  async function handleLaunchSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canOperate(user) || !launchDraft.prompt.trim()) return;
    const payload = {
      worker_id: launchDraft.worker_id,
      backend: launchDraft.backend,
      workspace_root: launchDraft.workspace_root,
      namespace: launchDraft.namespace || 'default',
      prompt: launchDraft.prompt.trim(),
      title: launchDraft.title.trim(),
      controls: controlsFromLaunchDraft(launchDraft),
    };
    if (launchMode === 'fork' && selectedSession) {
      await apiPost<{ job: Job }>(`/api/sessions/${selectedSession.session_id}/fork`, payload, csrfToken);
      setNotice('Fork 已入队');
    } else {
      await apiPost<{ job: Job }>('/api/sessions/start', payload, csrfToken);
      setNotice('新建会话已入队');
    }
    closeLaunchDialog();
    setLaunchDraft((current) => ({ ...current, prompt: '', title: '' }));
    await loadData();
  }

  async function handleProviderAuth(workerId: string, backend: string, action: 'login' | 'logout') {
    if (!canAdmin(user)) return;
    await apiPost<{ job: Job }>(`/api/providers/${workerId}/${backend}/${action}`, {}, csrfToken);
    setNotice(action === 'login' ? `${backendLabel(backend)} 登录任务已创建` : `${backendLabel(backend)} 退出任务已创建`);
    await loadData();
  }

  function archiveConfirmMessage(count: number, archive: boolean) {
    if (archive) {
      return count === 1
        ? t(locale, 'confirmArchiveSingle')
        : t(locale, 'confirmArchiveMany', { count: String(count) });
    }
    return count === 1
      ? t(locale, 'confirmRestoreSingle')
      : t(locale, 'confirmRestoreMany', { count: String(count) });
  }

  async function archiveSessions(sessionIds: string[], archive: boolean) {
    if (sessionIds.length === 0 || !canOperate(user)) return;
    if (!window.confirm(archiveConfirmMessage(sessionIds.length, archive))) return;
    const action = archive ? 'archive' : 'unarchive';
    try {
      for (const sessionId of sessionIds) {
        await apiPost<{ session: AgentSession }>(`/api/sessions/${sessionId}/${action}`, {}, csrfToken);
      }
      if (selectedSession && sessionIds.includes(selectedSession.session_id)) {
        selectedIdRef.current = null;
        setSelectedId(null);
      }
      setSessionSelectionMode(false);
      setSelectedSessionIds(new Set());
      setNotice(
        archive
          ? sessionIds.length > 1
            ? t(locale, 'sessionsArchived', { count: String(sessionIds.length) })
            : t(locale, 'sessionArchived')
          : sessionIds.length > 1
            ? t(locale, 'sessionsRestored', { count: String(sessionIds.length) })
            : t(locale, 'sessionRestored'),
      );
      await loadData(undefined, user, sessionArchiveView);
    } catch (error) {
      setNotice(
        t(locale, 'archiveFailed', {
          action: archive ? t(locale, 'archive') : t(locale, 'restore'),
          message: error instanceof Error ? error.message : t(locale, 'unknownError'),
        }),
      );
    }
  }

  async function handleArchiveSession(archive: boolean) {
    if (!selectedSession || !canOperate(user)) return;
    await archiveSessions([selectedSession.session_id], archive);
  }

  async function handleBatchArchiveSessions(archive: boolean) {
    if (!canOperate(user) || selectedVisibleSessionIds.length === 0) return;
    await archiveSessions(selectedVisibleSessionIds, archive);
  }

  function toggleSessionSelection(sessionId: string) {
    setSelectedSessionIds((current) => {
      const next = new Set(current);
      if (next.has(sessionId)) {
        next.delete(sessionId);
      } else {
        next.add(sessionId);
      }
      return next;
    });
  }

  function setAllVisibleSessionsSelected(selected: boolean) {
    setSelectedSessionIds(selected ? new Set(filteredSessions.map((session) => session.session_id)) : new Set());
  }

  function handleSessionPointerDown(event: PointerEvent<HTMLElement>, sessionId: string) {
    if (event.pointerType === 'mouse' || sessionSelectionMode || !canOperate(user)) return;
    sessionSwipeStartRef.current = { sessionId, x: event.clientX, y: event.clientY };
  }

  function handleSessionPointerEnd(event: PointerEvent<HTMLElement>, sessionId: string) {
    const start = sessionSwipeStartRef.current;
    sessionSwipeStartRef.current = null;
    if (!start || start.sessionId !== sessionId) return;
    const deltaX = event.clientX - start.x;
    const deltaY = event.clientY - start.y;
    if (Math.abs(deltaX) < 42 || Math.abs(deltaX) < Math.abs(deltaY) * 1.25) return;
    suppressSessionClickRef.current = sessionId;
    setRevealedSessionActionId(deltaX < 0 ? sessionId : null);
  }

  function handleSessionRowClick(sessionId: string) {
    if (suppressSessionClickRef.current === sessionId) {
      suppressSessionClickRef.current = null;
      return;
    }
    if (revealedSessionActionId === sessionId) {
      setRevealedSessionActionId(null);
      return;
    }
    openSession(sessionId);
  }

  function handleSessionListScroll(event: ReactUIEvent<HTMLElement>) {
    const nextScrollTop = event.currentTarget.scrollTop;
    setSessionListScrollTop((prev) => (prev === nextScrollTop ? prev : nextScrollTop));
  }

  function handleSessionRowKeyDown(event: ReactKeyboardEvent<HTMLButtonElement>, sessionId: string) {
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    const currentIndex = filteredSessions.findIndex((item) => item.session_id === sessionId);
    if (currentIndex < 0) return;
    let nextIndex = currentIndex;
    if (event.key === 'ArrowDown') nextIndex = Math.min(filteredSessions.length - 1, currentIndex + 1);
    else if (event.key === 'ArrowUp') nextIndex = Math.max(0, currentIndex - 1);
    else if (event.key === 'Home') nextIndex = 0;
    else if (event.key === 'End') nextIndex = filteredSessions.length - 1;
    if (nextIndex === currentIndex) return;
    event.preventDefault();
    const targetSession = filteredSessions[nextIndex];
    if (!targetSession) return;
    const listEl = sessionListRef.current;
    if (listEl && sessionVirtualLayout.virtualized && sessionListViewportHeight && sessionListViewportHeight > 0) {
      const drawerEl = sessionFilterDrawerRef.current;
      const anchorOffsetTop = drawerEl ? drawerEl.offsetTop + drawerEl.offsetHeight : 0;
      const rowTop = sessionVirtualLayout.offsets[nextIndex] ?? nextIndex * SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT;
      const rowHeight = sessionVirtualLayout.heights[nextIndex] ?? SESSION_VIRTUAL_DEFAULT_ROW_HEIGHT;
      const rowBottom = rowTop + rowHeight;
      const currentRelTop = Math.max(0, listEl.scrollTop - anchorOffsetTop);
      if (rowTop < currentRelTop) {
        const nextScroll = anchorOffsetTop + rowTop;
        listEl.scrollTop = nextScroll;
        setSessionListScrollTop(nextScroll);
      } else if (rowBottom > currentRelTop + sessionListViewportHeight) {
        const nextScroll = Math.max(0, anchorOffsetTop + rowBottom - sessionListViewportHeight);
        listEl.scrollTop = nextScroll;
        setSessionListScrollTop(nextScroll);
      }
    }
    const focusTargetRow = () => {
      const selectorId = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
        ? CSS.escape(targetSession.session_id)
        : targetSession.session_id.replace(/"/g, '\\"');
      const targetBtn = listEl?.querySelector<HTMLButtonElement>(
        `button.session-row[data-session-row-id="${selectorId}"]`,
      );
      targetBtn?.focus();
    };
    if (typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(focusTargetRow);
    } else {
      window.setTimeout(focusTargetRow, 0);
    }
  }

  async function handleCancelCurrentJob() {
    if (!selectedSession || !selectedCancelableJob || !canOperate(user)) return;
    try {
      const payload = await apiPost<{ job: Job }>(`/api/jobs/${selectedCancelableJob.job_id}/cancel`, {}, csrfToken);
      setJobs((current) => current.map((job) => (job.job_id === payload.job.job_id ? { ...job, ...payload.job } : job)));
      setNotice('当前任务已停止');
      await loadData();
    } catch (error) {
      setNotice(`停止失败：${error instanceof Error ? error.message : '未知错误'}`);
    }
  }

  function launchPayloadFromSession(session: AgentSession, prompt: string) {
    return {
      worker_id: session.worker_id,
      backend: session.backend,
      workspace_root: session.workspace_root,
      namespace: session.namespace || 'default',
      prompt,
      title: '',
      controls: controlsFromSession(session),
    };
  }

  async function runLaunchSlashCommand(mode: 'start' | 'fork', prompt: string, controls?: ReplyComposerSubmitControls) {
    if (!selectedSession) return;
    const normalizedPrompt = prompt.trim();
    if (!normalizedPrompt) {
      if (mode === 'fork') openForkSession();
      else openStartSession();
      return;
    }
    const payload = launchPayloadFromSession(selectedSession, normalizedPrompt);
    controls?.clearAndCollapse();
    if (mode === 'fork') {
      await apiPost<{ job: Job }>(`/api/sessions/${selectedSession.session_id}/fork`, payload, csrfToken);
      setNotice('Fork 已入队');
    } else {
      await apiPost<{ job: Job }>('/api/sessions/start', payload, csrfToken);
      setNotice('新建会话已入队');
    }
    await loadData();
  }

  function providerBackendFromSlashArgument(argument: string) {
    const backend = argument.trim().toLowerCase();
    if (!backend) return selectedSession?.backend ?? '';
    if (/^[a-z0-9][a-z0-9._:-]{0,63}$/i.test(backend) && !NON_BACKEND_CAPABILITY_KEYS.has(backend)) {
      return backend;
    }
    setNotice('用法：/login、/logout，或指定 /login <backend>（如 codex、claude、agy、grok、gemini、kimi、opencode）');
    return '';
  }

  async function runProviderAuthSlashCommand(
    action: 'login' | 'logout',
    argument: string,
    controls?: ReplyComposerSubmitControls,
  ) {
    if (!selectedSession) return;
    if (!canAdmin(user)) {
      setNotice('Provider 登录/退出需要 admin 权限');
      return;
    }
    const backend = providerBackendFromSlashArgument(argument);
    if (!backend) return;
    controls?.clearTextOnly();
    await handleProviderAuth(selectedSession.worker_id, backend, action);
  }

  async function handleCreateWorkerEnrollment(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canAdmin(user)) return;
    const label = workerInstallDraft.label.trim() || workerInstallDraft.worker_id.trim();
    const enrollment = await apiPost<WorkerEnrollmentCreated>(
      '/api/worker-enrollments',
      {
        label,
        expires_in_hours: workerInstallDraft.expires_in_hours,
      },
      csrfToken,
    );
    setWorkerEnrollment(enrollment);
    setNotice(`已生成 worker enrollment：${workerInstallSummary(workerInstallDraft)}`);
  }

  async function handleCreateInvite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canAdmin(user)) return;
    const email = inviteDraft.email.trim();
    if (!email) {
      setNotice('请输入邀请邮箱');
      return;
    }
    const expiresInHours = Math.max(1, Number.parseInt(inviteDraft.expires_in_hours, 10) || 24);
    const invite = await apiPost<InviteCreated>(
      '/api/invites',
      {
        email,
        role: inviteDraft.role,
        expires_in_hours: expiresInHours,
      },
      csrfToken,
    );
    setCreatedInvite(invite);
    setNotice(`邀请已创建：${invite.email}`);
  }

  async function handleNotificationSetup() {
    const nativePermission = await requestNativeNotificationPermission();
    if (nativePermission !== 'unsupported') {
      if (nativePermission === 'granted') {
        const serviceStarted = startNativeNotificationService();
        setNotice(serviceStarted ? '安卓系统通知已开启，后台通知守护已启动' : '安卓系统通知已开启');
        void notifyNativeStatus({
          id: 'setup-check',
          title: 'AgentHub 通知已开启',
          body: '之后需要你审批或选择时会在通知栏和锁屏提醒。',
        });
      } else if (nativePermission === 'denied') {
        setNotice('安卓系统通知被拒绝，需要在系统设置里允许 AgentHub 通知');
      } else {
        setNotice('安卓系统通知暂时不可用，AgentHub 仍会显示页面顶部提醒');
      }
      return;
    }
    if (typeof Notification === 'undefined') {
      setNotificationPermission('unsupported');
      setNotice('当前浏览器不支持系统通知，AgentHub 会在页面顶部提示审批');
      return;
    }
    if (Notification.permission === 'granted') {
      setNotificationPermission('granted');
      setNotice('浏览器通知已开启');
      return;
    }
    if (Notification.permission === 'denied') {
      setNotificationPermission('denied');
      setNotice('浏览器通知被系统拒绝，需要在浏览器或 App 设置里开启');
      return;
    }
    const nextPermission = await Notification.requestPermission();
    setNotificationPermission(nextPermission);
    setNotice(nextPermission === 'granted' ? '浏览器通知已开启' : '浏览器通知未开启，仍会显示页面顶部提醒');
  }

  async function handleCheckApkUpdate() {
    setApkUpdates({ webview: { status: 'checking' }, native: { status: 'checking' } });
    const entries = await Promise.all(
      (Object.keys(ANDROID_DOWNLOAD_CHANNELS) as AndroidDownloadChannelKey[]).map(async (channel) => {
        try {
          const url = apkDownloadUrl(channel);
          let response = await fetch(url, { method: 'HEAD', cache: 'no-store' });
          if (!response.ok) {
            response = await fetch(url, {
              method: 'GET',
              headers: { Range: 'bytes=0-0' },
              cache: 'no-store',
            });
          }
          if (!response.ok) throw new Error(String(response.status));
          return [channel, {
            status: 'ready',
            sizeBytes: apkSizeFromHeaders(response.headers),
            lastModified: response.headers.get('last-modified') ?? undefined,
          } satisfies ApkUpdateState] as const;
        } catch (error) {
          return [channel, { status: 'failed', error: errorMessage(error) } satisfies ApkUpdateState] as const;
        }
      }),
    );
    const nextUpdates = Object.fromEntries(entries) as unknown as ApkUpdateStates;
    setApkUpdates(nextUpdates);
    const failures = entries.filter(([, update]) => update.status === 'failed');
    setNotice(failures.length === 0 ? '已检查 Android 安装包' : `部分安装包检查失败：${failures.map(([channel]) => channel).join(', ')}`);
  }

  async function patchPreferences(values: Partial<UserPreferences>) {
    const payload = await apiPatch<{ preferences: UserPreferences }>('/api/settings/preferences', values, csrfToken);
    setSettings((current) => ({ ...current, preferences: payload.preferences }));
    setLocale(payload.preferences.locale);
    setVoiceInputMode(payload.preferences.voice_mode);
    return payload.preferences;
  }

  async function patchWorkerRuntimeDefaults(values: Partial<WorkerRuntimeDefaults>) {
    const payload = await apiPatch<{ worker_runtime_defaults: WorkerRuntimeDefaults }>(
      '/api/settings/worker-runtime',
      values,
      csrfToken,
    );
    setSettings((current) => ({ ...current, worker_runtime_defaults: payload.worker_runtime_defaults }));
    setWorkerInstallDraft((current) => ({
      ...current,
      max_concurrent_jobs: payload.worker_runtime_defaults.max_concurrent_jobs,
      job_poll_interval_seconds: payload.worker_runtime_defaults.job_poll_interval_seconds,
      heartbeat_interval_seconds: payload.worker_runtime_defaults.heartbeat_interval_seconds,
    }));
    return payload.worker_runtime_defaults;
  }

  function handleDownloadApk(channel: AndroidDownloadChannelKey) {
    const descriptor = ANDROID_DOWNLOAD_CHANNELS[channel];
    const url = apkDownloadUrl(channel);
    const result = nativeDownloadLatestApk(url, descriptor.filename);
    if (result.startsWith('enqueued:')) {
      setNotice('APK 下载已开始，完成后点系统通知安装');
      return;
    }
    if (result.startsWith('failed:')) {
      if (isSafeExternalDownloadUrl(url)) {
        window.open(url, '_blank', 'noopener,noreferrer');
      }
      setNotice(`系统下载启动失败，已打开 APK 下载地址：${result.replace(/^failed:/, '')}`);
      return;
    }
    if (isSafeExternalDownloadUrl(url)) {
      window.open(url, '_blank', 'noopener,noreferrer');
    }
    setNotice('已打开 APK 下载地址');
  }

  function handleRestartNotificationGuard() {
    setNotice(startNativeNotificationService() ? '后台通知守护已重新启动' : '当前环境没有原生通知守护或通知权限未开启');
  }

  function handleOpenPendingPermission(permission: AgentPermission | null = firstPendingPermission) {
    if (!permission) return;
    setFocusedPermissionId(permission.permission_id);
    openSession(permission.session_id, 'thread');
    setDismissedPermissionToastIds((current) => new Set(current).add(permission.permission_id));
    setNotice('');
  }

  function handleDismissPendingPermissionToast(event: React.MouseEvent<HTMLButtonElement>) {
    event.stopPropagation();
    setDismissedPermissionToastIds(
      (current) => new Set([...current, ...pendingPermissions.map((permission) => permission.permission_id)]),
    );
  }

  function markNotificationIdsRead(ids: string[]) {
    setReadNotificationIds((current) => {
      const next = new Set(current);
      ids.forEach((id) => next.add(id));
      const trimmed = trimNotificationIds(next);
      persistNotificationIds(NOTIFICATION_READ_STORAGE_KEY, trimmed);
      return trimmed;
    });
  }

  function handleMarkAllNotificationsRead() {
    markNotificationIdsRead(notificationItems.map((item) => item.id));
    if (serverNotifications !== null) {
      setServerNotifications((current) => current?.map((notification) =>
        ['pending', 'delivered'].includes(notification.status)
          ? { ...notification, status: 'read' as const, read_at: new Date().toISOString() }
          : notification,
      ) ?? current);
      void apiPost('/api/notifications/read-all', {}, csrfToken).catch(() => {
        void loadNotificationLedger().catch(() => undefined);
      });
    }
  }

  function handleOpenNotificationItem(item: NotificationInboxItem) {
    markNotificationIdsRead([item.id]);
    if (serverNotifications !== null) {
      void apiPost<{ notification: NotificationRecord }>(
        `/api/notifications/${item.id}/read`,
        {},
        csrfToken,
      )
        .then((response) => patchServerNotification(response.notification))
        .catch(() => undefined);
      if (item.sessionId) {
        markSessionAttentionSeen(item.sessionId, true);
      }
    }
    closeNotificationInbox();
    if (item.permissionId) {
      const permission = pendingPermissions.find((candidate) => candidate.permission_id === item.permissionId) ?? null;
      if (permission) {
        handleOpenPendingPermission(permission);
        return;
      }
    }
    if (item.sessionId) {
      openSession(item.sessionId, 'thread');
      return;
    }
    if (
      item.sourceType?.startsWith('organization_')
      && settings.features?.organization_enabled
      && user?.id
      && activeSpace
    ) {
      setOrganizationOpen(true);
    }
  }

  function showSessionList() {
    const state = readMobileHistoryState(window.history.state);
    if (mobileHistoryEnabled() && state && state.depth > 0) {
      window.history.go(-state.depth);
      return;
    }
    mobilePaneRef.current = 'sessions';
    notificationInboxOpenRef.current = false;
    launchModeRef.current = 'none';
    workerInstallOpenRef.current = false;
    setMobilePane('sessions');
    setNotificationInboxOpen(false);
    setLaunchMode('none');
    setWorkerInstallOpen(false);
    replaceMobileHistoryState({
      mobilePane: 'sessions',
      notificationInboxOpen: false,
      launchMode: 'none',
      workerInstallOpen: false,
      depth: 0,
    });
  }

  function handleOpenSessionList() {
    showSessionList();
    setNotice('');
  }

  function openSession(sessionId: string, pane: MobilePane = 'thread') {
    const alreadySelected = sessionId === selectedIdRef.current;
    if (!alreadySelected) {
      setSubagentOverrideUnlocked(false);
    }
    shouldScrollTranscriptToBottomRef.current = true;
    preserveTranscriptScrollRef.current = null;
    setIsTranscriptScrolled(false);
    markSessionAttentionSeen(sessionId);
    navigateMobilePane(pane, sessionId);

    const targetSession = sessionsRef.current.find((candidate) => candidate.session_id === sessionId);
    const loadedTimeline = timelineBySessionRef.current[sessionId];
    const deltaMeta = sessionDeltaSyncedAtRef.current[sessionId];
    const currentSummaryKey = sessionSummarySignature(targetSession);
    const hasFreshDelta =
      Boolean(loadedTimeline) &&
      Boolean(deltaMeta) &&
      Date.now() - deltaMeta.at < FRESH_SESSION_DELTA_WINDOW_MS &&
      deltaMeta.summaryKey === currentSummaryKey;
    const alreadySelectedAndSynced =
      alreadySelected &&
      Boolean(loadedTimeline) &&
      (!targetSession || !sessionSummaryOutrunsTimeline(targetSession, loadedTimeline));
    const skipForceReload = hasFreshDelta || alreadySelectedAndSynced;

    if (cachePolicyRef.current === 'allowed' && activeSourceOwnerRef.current && !skipForceReload) {
      void sealSessionTimelineViaSync(sessionId).catch(() =>
        setNotice('会话详情同步失败，稍后会自动重试'),
      );
      return;
    }
    void loadTimelineForSession(sessionId, { force: !skipForceReload }).catch(() =>
      setNotice('会话详情同步失败，稍后会自动重试'),
    );
  }

  function markSessionAttentionSeen(sessionId: string, force = false) {
    if (attentionSeenRequestsRef.current.has(sessionId)) return;
    const session = sessionsRef.current.find((candidate) => candidate.session_id === sessionId);
    if (!force && session?.attention_status !== 'unseen') return;
    attentionSeenRequestsRef.current.add(sessionId);
    void apiPost<{ session: AgentSession }>(
      `/api/sessions/${sessionId}/attention/seen`,
      {},
      csrfToken,
    )
      .then((response) => patchSession(response.session))
      .catch(() => undefined)
      .finally(() => attentionSeenRequestsRef.current.delete(sessionId));
  }

  async function handleTopbarBellClick() {
    if (notificationItems.length > 0) {
      const nextOpen = !notificationInboxOpenRef.current;
      notificationInboxOpenRef.current = nextOpen;
      setNotificationInboxOpen(nextOpen);
      if (nextOpen) {
        pushMobileHistoryState({ notificationInboxOpen: true });
      } else {
        replaceMobileHistoryState({ notificationInboxOpen: false });
      }
      return;
    }
    await handleNotificationSetup();
  }

  function patchSession(nextSession: AgentSession) {
    setSessions((current) =>
      current.map((session) => (session.session_id === nextSession.session_id ? nextSession : session)),
    );
  }

  function patchWorker(nextWorker: Worker) {
    setWorkers((current) =>
      current.map((worker) => (worker.worker_id === nextWorker.worker_id ? nextWorker : worker)),
    );
  }

  async function handleLoadOlderTimeline() {
    if (!selectedSession || loadingOlder) return;
    const currentTimeline = timelineBySession[selectedSession.session_id] ?? [];
    const oldestItem = sortTimelineItemsByCreatedAt(currentTimeline)[0];
    if (!oldestItem) return;
    const cursor = timelineBeforeCursor(oldestItem);
    if (!cursor) return;
    const transcript = transcriptRef.current;
    preserveTranscriptScrollRef.current = transcript
      ? {
          sessionId: selectedSession.session_id,
          scrollHeight: transcript.scrollHeight,
          scrollTop: transcript.scrollTop,
        }
      : null;
    setLoadingOlder(true);
    setNotice('');
    try {
      const payload = await apiGet<TimelinePayload>(
        `/api/sessions/${encodeURIComponent(selectedSession.session_id)}/timeline?${cursor}&limit=100`,
      );
      setTimelineBySession((current) => ({
        ...current,
        [selectedSession.session_id]: mergeTimelineItems(current[selectedSession.session_id] ?? [], payload.items),
      }));
      setTimelineHasOlder((current) => ({ ...current, [selectedSession.session_id]: Boolean(payload.has_more) }));
      if (!payload.has_more && payload.items.length === 0) setNotice('已加载全部可用历史');
    } catch (error) {
      preserveTranscriptScrollRef.current = null;
      setNotice(`加载历史失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setLoadingOlder(false);
    }
  }

  function mergeServerTimeline(sessionId: string, existing: AgentTimelineItem[], incoming: AgentTimelineItem[]) {
    const pending = pendingOptimisticTimelineRef.current[sessionId] ?? [];
    const matchedPending = pending.filter((pendingItem) =>
      incoming.some((incomingItem) => optimisticMatchesServerItem(pendingItem, incomingItem)),
    );
    const existingWithoutPendingOptimistic =
      pending.length > 0
        ? existing.filter((existingItem) => !pending.some((pendingItem) => isSameOptimisticTimelineItem(existingItem, pendingItem)))
        : existing;
    const existingWithoutConfirmedOptimistic =
      matchedPending.length > 0
        ? existingWithoutPendingOptimistic.filter(
            (existingItem) => !matchedPending.some((pendingItem) => isSameOptimisticTimelineItem(existingItem, pendingItem)),
          )
        : existingWithoutPendingOptimistic;
    const mergedIncoming = mergeTimelineItems(existingWithoutConfirmedOptimistic, incoming);
    if (pending.length === 0) return mergedIncoming;
    const remaining = pending.filter(
      (pendingItem) => !matchedPending.some((matchedItem) => isSameOptimisticTimelineItem(pendingItem, matchedItem)),
    );
    if (remaining.length === 0) {
      delete pendingOptimisticTimelineRef.current[sessionId];
      return mergedIncoming;
    }
    pendingOptimisticTimelineRef.current[sessionId] = remaining;
    const synthetic = resequencePendingTimelineItems(mergedIncoming, remaining);
    return mergeTimelineItems(mergedIncoming, synthetic);
  }

  function appendOptimisticUserMessage(item: AgentTimelineItem) {
    shouldScrollTranscriptToBottomRef.current = true;
    setTimelineBySession((current) => ({
      ...current,
      [item.session_id]: mergeTimelineItems(current[item.session_id] ?? [], [item]),
    }));
  }

  function rememberOptimisticUserMessage(item: AgentTimelineItem) {
    const key = optimisticMessageKey(item);
    const current = pendingOptimisticTimelineRef.current[item.session_id] ?? [];
    if (current.some((pendingItem) => optimisticMessageKey(pendingItem) === key)) return;
    pendingOptimisticTimelineRef.current[item.session_id] = [...current, item];
  }

  function replaceOptimisticUserMessage(previous: AgentTimelineItem, next: AgentTimelineItem) {
    const key = optimisticMessageKey(previous);
    setTimelineBySession((current) => ({
      ...current,
      [previous.session_id]: (current[previous.session_id] ?? []).map((timelineItem) =>
        optimisticMessageKey(timelineItem) === key ? next : timelineItem,
      ),
    }));
  }

  function discardOptimisticUserMessage(sessionId: string, item: AgentTimelineItem) {
    const key = optimisticMessageKey(item);
    const pending = pendingOptimisticTimelineRef.current[sessionId] ?? [];
    const nextPending = pending.filter((pendingItem) => optimisticMessageKey(pendingItem) !== key);
    if (nextPending.length > 0) {
      pendingOptimisticTimelineRef.current[sessionId] = nextPending;
    } else {
      delete pendingOptimisticTimelineRef.current[sessionId];
    }
    setTimelineBySession((current) => ({
      ...current,
      [sessionId]: (current[sessionId] ?? []).filter((timelineItem) => optimisticMessageKey(timelineItem) !== key),
    }));
  }

  function speakVoiceAssistantReply(text: string) {
    const spoken = text.trim();
    if (!spoken || typeof window.speechSynthesis === 'undefined' || typeof SpeechSynthesisUtterance === 'undefined') return;
    try {
      window.speechSynthesis.cancel();
      const utterance = new SpeechSynthesisUtterance(spoken);
      utterance.lang = settings.preferences.voice_language || 'zh-CN';
      window.speechSynthesis.speak(utterance);
    } catch {
      // Text feedback remains the source of truth when browser TTS is unavailable.
    }
  }

  async function submitVoiceAssistantTurn(utterance: string) {
    if (!selectedSession) {
      setNotice('请先选择一个会话');
      return;
    }
    await voiceRequestPreviewRef.current?.(utterance);
  }

  async function waitForSessionJobCompletion(sessionId: string, jobId: string, options?: { attempts?: number; delayMs?: number }) {
    const attempts = options?.attempts ?? 15;
    const delayMs = options?.delayMs ?? 250;
    let latestPayload: SessionSyncPayload | null = null;
    for (let attempt = 0; attempt < attempts; attempt += 1) {
      latestPayload = await loadSessionDelta(sessionId);
      const matched = latestPayload.jobs.find((job) => job.job_id === jobId);
      if (matched && !['queued', 'running'].includes(matched.status)) return matched;
      if (attempt < attempts - 1) {
        await new Promise((resolve) => window.setTimeout(resolve, delayMs));
      }
    }
    return latestPayload?.jobs.find((job) => job.job_id === jobId) ?? null;
  }

  function rememberWorkspaceJob(nextJob: Job) {
    setWorkspaceJobs((current) => {
      const existingIndex = current.findIndex((job) => job.job_id === nextJob.job_id);
      if (existingIndex < 0) return [nextJob, ...current];
      return current.map((job, index) => (index === existingIndex ? { ...job, ...nextJob } : job));
    });
  }

  async function waitForWorkspaceJobCompletion(jobId: string, options?: { attempts?: number; delayMs?: number }) {
    const attempts = options?.attempts ?? 20;
    const delayMs = options?.delayMs ?? 300;
    let matched: Job | null = null;
    for (let attempt = 0; attempt < attempts; attempt += 1) {
      const payload = await apiGet<{ job: Job }>(`/api/jobs/${jobId}`);
      matched = payload.job;
      rememberWorkspaceJob(matched);
      if (!['queued', 'running'].includes(matched.status)) return matched;
      if (attempt < attempts - 1) {
        await new Promise((resolve) => window.setTimeout(resolve, delayMs));
      }
    }
    return matched;
  }

  async function refreshSelectedSessionFastMode(options?: { silent?: boolean; force?: boolean }) {
    if (!selectedSession || !canOperate(user)) return;
    if (selectedSession.backend.toLowerCase() !== 'codex') return;
    if (isFastModePending) return;
    const requestKey = selectedSession.session_id;
    if (!options?.force && fastRefreshRequestedRef.current.has(requestKey)) return;
    fastRefreshRequestedRef.current.add(requestKey);
    setIsFastModePending(true);
    if (!options?.silent) setNotice(pickLocale(locale, '正在读取原生 /fast 状态', 'Reading native /fast state'));
    try {
      const response = await apiPost<{ job: Job; session: AgentSession }>(
        `/api/sessions/${selectedSession.session_id}/fast/refresh`,
        {},
        csrfToken,
      );
      setSessions((current) => mergeSessionList(current, [response.session], []));
      const finished = await waitForSessionJobCompletion(selectedSession.session_id, response.job.job_id, { attempts: 12, delayMs: 1000 });
      if (finished?.status === 'failed') {
        setSessions((current) => patchSessionFastMode(current, selectedSession.session_id, fastModeFailureMetadata(finished.error_text)));
        setNotice(finished.error_text || pickLocale(locale, '读取 /fast 状态失败', 'Failed to read /fast state'));
      } else if (!finished || ['queued', 'running'].includes(finished.status)) {
        if (!options?.silent) {
          setNotice(pickLocale(locale, '已提交 /fast 状态同步，稍后更新', 'Fast state sync queued; it will update shortly'));
        }
      } else if (!options?.silent) {
        setNotice(pickLocale(locale, '已刷新 /fast 状态', 'Fast state refreshed'));
      }
    } catch (error) {
      if (!options?.silent) setNotice(`读取 /fast 状态失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsFastModePending(false);
    }
  }

  async function handleToggleFastMode(enabled: boolean, options?: { silent?: boolean }) {
    if (!selectedSession || !canOperate(user)) return;
    if (selectedSession.backend.toLowerCase() !== 'codex') {
      setNotice(pickLocale(locale, '只有 Codex session 支持原生 /fast', 'Only Codex sessions support native /fast'));
      return;
    }
    if (isFastModePending) return;
    setIsFastModePending(true);
    setNotice(
      enabled
        ? pickLocale(locale, '正在开启原生 /fast', 'Enabling native /fast')
        : pickLocale(locale, '正在关闭原生 /fast', 'Disabling native /fast'),
    );
    try {
      const response = await apiPost<{ job: Job; session: AgentSession }>(
        `/api/sessions/${selectedSession.session_id}/fast`,
        { enabled },
        csrfToken,
      );
      setSessions((current) => mergeSessionList(current, [response.session], []));
      const finished = await waitForSessionJobCompletion(selectedSession.session_id, response.job.job_id, { attempts: 12, delayMs: 1000 });
      if (finished?.status === 'failed') {
        setSessions((current) => patchSessionFastMode(current, selectedSession.session_id, fastModeFailureMetadata(finished.error_text)));
        setNotice(finished.error_text || pickLocale(locale, '切换 /fast 失败', 'Failed to toggle /fast'));
        return;
      }
      if (!finished || ['queued', 'running'].includes(finished.status)) {
        setNotice(pickLocale(locale, '已提交 /fast 切换，稍后更新状态', 'Fast toggle queued; state will update shortly'));
        return;
      }
      setNotice(
        enabled
          ? pickLocale(locale, '原生 /fast 已开启', 'Native /fast enabled')
          : pickLocale(locale, '原生 /fast 已关闭', 'Native /fast disabled'),
      );
    } catch (error) {
      setNotice(`切换 /fast 失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsFastModePending(false);
    }
  }

  async function submitComposerReply({
    text: currentReplyValue,
    attachments: currentAttachments,
    controls,
  }: ReplyComposerSubmitInput) {
    if (!selectedSession || !canOperate(user)) return;
    if (!currentReplyValue.trim() && currentAttachments.length === 0) return;
    const slashCommand = currentAttachments.length > 0 ? null : parsedSlashCommand(currentReplyValue);
    if (slashCommand?.command === '/new') {
      await runLaunchSlashCommand('start', slashCommand.argument, controls);
      return;
    }
    if (slashCommand?.command === '/fork') {
      await runLaunchSlashCommand('fork', slashCommand.argument, controls);
      return;
    }
    if (slashCommand?.command === '/btw') {
      const prompt = slashCommand.argument;
      if (!prompt) {
        setNotice('用法：/btw 这里写旁路问题');
        return;
      }
      await apiPost<{ job: Job }>(`/api/sessions/${selectedSession.session_id}/btw`, { prompt }, csrfToken);
      controls.clearTextOnly();
      setNotice('BTW 旁路问题已入队，不会写入原后端 session');
      await loadData();
      return;
    }
    if (slashCommand?.command === '/stop') {
      if (!selectedCancelableJob) {
        setNotice('当前没有可停止的输入作业');
        return;
      }
      await handleCancelCurrentJob();
      controls.clearTextOnly();
      return;
    }
    if (slashCommand?.command === '/login') {
      await runProviderAuthSlashCommand('login', slashCommand.argument, controls);
      return;
    }
    if (slashCommand?.command === '/logout') {
      await runProviderAuthSlashCommand('logout', slashCommand.argument, controls);
      return;
    }
    if (replyBlockedReason) {
      setNotice(replyBlockedReason);
      return;
    }
    if (
      selectedSession.session_role === 'subagent' &&
      !subagentOverrideUnlocked &&
      !hasActiveSubagentBubbleGrant(selectedSession)
    ) {
      setNotice(
        pickLocale(
          locale,
          '当前为只读观察子代理模式；如需直接发送指令请点击上方「由主会话批准单次执行」或「直接介入子代理」',
          'Observing subagent in read-only mode. Approve a single turn from the primary session or click "Intervene in Subagent" above.',
          '目前為唯讀觀察子代理模式；如需直接傳送指令請點擊上方「由主會話批准單次執行」或「直接介入子代理」',
        ),
      );
      return;
    }
    const rawPrompt = currentReplyValue.trim();
    const inputPayload: Record<string, unknown> =
      replyMode === 'plan' ? { prompt: rawPrompt, reply_mode: 'plan' } : { prompt: rawPrompt };
    if (selectedSession.session_role === 'subagent' && subagentOverrideUnlocked) {
      inputPayload.allow_subagent_override = true;
    }
    if (currentAttachments.length > 0) inputPayload.attachments = currentAttachments.map(replyAttachmentPayload);
    const imageCount = currentAttachments.filter((attachment) => attachment.content_type.startsWith('image/')).length;
    const attachmentSummary =
      currentAttachments.length > 0
        ? currentAttachments
            .map((attachment) => `${attachment.content_type.startsWith('image/') ? '图片' : '附件'}：${attachment.filename}`)
            .join('，')
        : '';
    const fallbackPrompt =
      imageCount === currentAttachments.length && imageCount > 1
        ? '请看这些图片。'
        : imageCount === 1 && currentAttachments.length === 1
          ? '请看这张图片。'
          : '请看这些附件。';
    const optimisticText = currentAttachments.length > 0
      ? `${rawPrompt || fallbackPrompt}\n[${attachmentSummary}]`
      : rawPrompt;
    const currentTimeline = timelineBySession[selectedSession.session_id] ?? [];
    const nextSeq = Math.max(0, ...currentTimeline.map((item) => Number(item.seq) || 0), OPTIMISTIC_TIMELINE_SEQ_BASE) + 1;
    const optimisticItem: AgentTimelineItem = {
      session_id: selectedSession.session_id,
      seq: nextSeq,
      item_type: 'user_message',
      role: 'user',
      text: optimisticText,
      tool_call_id: null,
      tool_name: null,
      status: null,
      payload: {
        optimistic: true,
        client_id: `optimistic_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`,
      },
      created_at: new Date().toISOString(),
    };
    setNotice('正在发送…');
    appendOptimisticUserMessage(optimisticItem);
    controls.clearAndCollapse();
    let response: { job: Job };
    try {
      response = await apiPost<{ job: Job }>(
        `/api/sessions/${encodeURIComponent(selectedSession.session_id)}/input`,
        inputPayload,
        csrfToken,
      );
    } catch (error) {
      discardOptimisticUserMessage(selectedSession.session_id, optimisticItem);
      controls.restore(currentReplyValue, currentAttachments);
      setNotice(`发送失败：${error instanceof Error ? error.message : '未知错误'}`);
      return;
    }

    const confirmedOptimisticItem: AgentTimelineItem = {
      ...optimisticItem,
      payload: {
        ...timelineItemPayload(optimisticItem),
        job_id: response.job.job_id,
        agenthub_job_status: response.job.status,
        agenthub_job_error: response.job.error_text ?? '',
      },
    };
    replaceOptimisticUserMessage(optimisticItem, confirmedOptimisticItem);
    rememberOptimisticUserMessage(confirmedOptimisticItem);
    if (selectedSession.session_role === 'subagent' && !subagentOverrideUnlocked) {
      const targetSid = selectedSession.session_id;
      setSubagentBubbleApprovals((current) => {
        const prev = current[targetSid];
        if (!prev) return current;
        if (prev.remainingTurns === null) return current;
        return {
          ...current,
          [targetSid]: { ...prev, remainingTurns: Math.max(0, prev.remainingTurns - 1) },
        };
      });
      setSessions((current) =>
        current.map((item) => {
          if (item.session_id !== targetSid) return item;
          const meta = { ...((item.metadata as Record<string, unknown> | undefined) ?? {}) };
          const grant = meta.subagent_bubble_approval;
          if (grant && typeof grant === 'object') {
            const grantObj = { ...(grant as Record<string, unknown>) };
            if (typeof grantObj.remaining_turns === 'number') {
              grantObj.remaining_turns = Math.max(0, grantObj.remaining_turns - 1);
            }
            meta.subagent_bubble_approval = grantObj;
          }
          return { ...item, metadata: meta };
        }),
      );
    }
    const queuedNotice =
      response.job.status === 'succeeded'
        ? pickLocale(locale, '已收到开放连接器回复', 'Received Open Agent connector reply', '已收到開放連線器回覆')
        : selectedSession.status === 'running' || selectedSession.status === 'queued'
          ? '已排队，当前作业结束后自动执行'
          : '已入队，worker 会自动执行';
    setNotice(queuedNotice);
    try {
      if (response.job.status === 'succeeded') {
        await loadTimelineForSession(selectedSession.session_id, { force: true });
      }
      await loadData();
    } catch {
      setNotice(`${queuedNotice}；刷新失败，稍后自动同步`);
    }
  }

  async function handleApproveSubagentSingleTurn(
    parentSessionId: string,
    subagentSessionId: string,
    options: { focusComposer?: boolean } = {},
  ) {
    if (!parentSessionId || !subagentSessionId || approvingSubagentId) return;
    setApprovingSubagentId(subagentSessionId);
    try {
      const result = await apiPost<{ session: AgentSession }>(
        `/api/sessions/${encodeURIComponent(parentSessionId)}/subagent-approvals`,
        {
          subagent_session_id: subagentSessionId,
          scope: 'single_turn',
          allow_workspace_write: false,
        },
        csrfToken,
      );
      const updatedSession = result.session;
      const rawGrant = (updatedSession?.metadata as Record<string, unknown> | undefined)?.subagent_bubble_approval as
        | Record<string, unknown>
        | undefined;
      const parsedExpiry =
        typeof rawGrant?.expires_at === 'string' && Number.isFinite(Date.parse(rawGrant.expires_at))
          ? Date.parse(rawGrant.expires_at)
          : Date.now() + 15 * 60_000;
      const remaining = typeof rawGrant?.remaining_turns === 'number' ? rawGrant.remaining_turns : 1;
      setSubagentBubbleApprovals((current) => ({
        ...current,
        [subagentSessionId]: { expiresAt: parsedExpiry, remainingTurns: remaining },
      }));
      if (updatedSession?.session_id) {
        setSessions((current) =>
          current.map((item) =>
            item.session_id === updatedSession.session_id ? { ...item, ...updatedSession } : item,
          ),
        );
      }
      setNotice(
        pickLocale(
          locale,
          '已由主会话批准单次执行，可直接发送本轮指令',
          'Single-turn execution approved by primary session',
          '已由主會話批准單次執行，可直接傳送本輪指令',
        ),
      );
      if (options.focusComposer) {
        window.requestAnimationFrame(() => {
          replyComposerRef.current?.focus();
        });
      }
    } catch (error) {
      setNotice(
        pickLocale(
          locale,
          `单次授权失败：${error instanceof Error ? error.message : '请稍后重试'}`,
          `Bubble approval failed: ${error instanceof Error ? error.message : 'Try again'}`,
          `單次授權失敗：${error instanceof Error ? error.message : '請稍後重試'}`,
        ),
      );
    } finally {
      setApprovingSubagentId(null);
    }
  }

  const submitComposerReplyRef = useRef(submitComposerReply);
  submitComposerReplyRef.current = submitComposerReply;
  const stableSubmitComposerReply = useCallback(
    (input: ReplyComposerSubmitInput) => submitComposerReplyRef.current(input),
    [],
  );

  const submitVoiceAssistantTurnRef = useRef(submitVoiceAssistantTurn);
  submitVoiceAssistantTurnRef.current = submitVoiceAssistantTurn;
  const stableSubmitVoiceAssistantTurn = useCallback(
    (utterance: string) => submitVoiceAssistantTurnRef.current(utterance),
    [],
  );

  const openStartSessionRef = useRef(openStartSession);
  openStartSessionRef.current = openStartSession;
  const stableOpenStartSession = useCallback(() => openStartSessionRef.current(), []);

  const openForkSessionRef = useRef(openForkSession);
  openForkSessionRef.current = openForkSession;
  const stableOpenForkSession = useCallback(() => openForkSessionRef.current(), []);

  const handleToggleFastModeRef = useRef(handleToggleFastMode);
  handleToggleFastModeRef.current = handleToggleFastMode;
  const stableToggleFastMode = useCallback((enabled: boolean) => {
    void handleToggleFastModeRef.current(enabled);
  }, []);

  async function runWorkspaceJob<T>(
    endpoint: string,
    body: Record<string, unknown>,
    options: {
      queuedNotice: string;
      startNotice: string;
      successNotice?: string;
      attempts?: number;
      delayMs?: number;
      target?: WorkspaceFileTarget | null;
    },
  ) {
    if (!canOperate(user)) return null;
    const target = options.target ?? activeWorkspaceFileTarget();
    if (!target) return null;
    const operation = endpoint.split('/').pop() ?? '';
    const requestEndpoint = target.direct ? `/api/workspaces/files/${operation}` : endpoint;
    const requestBody = target.direct
      ? { worker_id: target.workerId, workspace_root: target.workspaceRoot, ...body }
      : body;
    const response = await apiPost<{ job: Job }>(requestEndpoint, requestBody, csrfToken);
    if (target.direct) rememberWorkspaceJob(response.job);
    setNotice(options.startNotice);
    const finished = target.direct
      ? await waitForWorkspaceJobCompletion(response.job.job_id, {
          attempts: options.attempts ?? 20,
          delayMs: options.delayMs ?? 300,
        })
      : await waitForSessionJobCompletion(target.sessionId || '', response.job.job_id, {
          attempts: options.attempts ?? 20,
          delayMs: options.delayMs ?? 300,
        });
    if (finished?.status === 'failed') {
      throw new Error(finished.error_text || '未知错误');
    }
    if (!finished || ['queued', 'running'].includes(finished.status)) {
      setNotice(options.queuedNotice);
      return null;
    }
    if (options.successNotice) setNotice(options.successNotice);
    return parseJobResult<T>(finished);
  }

  function activeWorkspaceFileTarget(): WorkspaceFileTarget | null {
    if (fileWorker && fileWorkspaceRoot) {
      return {
        workerId: fileWorker.worker_id,
        workspaceRoot: fileWorkspaceRoot,
        direct: true,
      };
    }
    if (!selectedSession) return null;
    return {
      workerId: selectedSession.worker_id,
      workspaceRoot: selectedSession.workspace_root,
      sessionId: selectedSession.session_id,
      direct: false,
    };
  }

  function handleFileWorkerChange(workerId: string) {
    const worker = workers.find((item) => item.worker_id === workerId);
    setFileWorkerId(workerId);
    setFileWorkspaceRoot(worker?.workspace_roots[0] ?? '');
    setWorkspaceJobs([]);
    setFileEditor(null);
    changeFileWorkspaceView('explorer', false);
  }

  function handleFileWorkspaceRootChange(workspaceRoot: string) {
    setFileWorkspaceRoot(workspaceRoot);
    setWorkspaceJobs([]);
    setFileEditor(null);
    changeFileWorkspaceView('explorer', false);
  }

  async function handleFileList(path = '.') {
    if (!activeWorkspaceFileTarget() || !canOperate(user)) return;
    try {
      await runWorkspaceJob<WorkspaceFileListResult>(
        `/api/sessions/${selectedSession?.session_id ?? ''}/files/list`,
        { path },
        {
          startNotice: path === '.' ? t(locale, 'syncingWorkspaceFiles') : t(locale, 'openingPath', { path }),
          queuedNotice: pickLocale(locale, '文件列表已入队，稍后自动同步', 'File list queued and will sync shortly'),
          successNotice: path === '.' ? t(locale, 'workspaceFilesUpdated') : t(locale, 'pathExpanded', { path }),
        },
      );
    } catch (error) {
      setNotice(pickLocale(locale, `文件列表失败：${error instanceof Error ? error.message : '未知错误'}`, `File list failed: ${error instanceof Error ? error.message : 'Unknown error'}`));
    }
  }

  async function handleFileRead(
    path: string,
    target?: WorkspaceFileTarget | null,
    previewCapability?: WorkspaceFileEntry['preview_capability'],
  ) {
    const resolvedTarget = target ?? activeWorkspaceFileTarget();
    if (!resolvedTarget || !canOperate(user)) return;
    const revealSensitive = isSensitiveWorkspaceFile(path);
    if (
      revealSensitive &&
      !window.confirm(
        pickLocale(
          locale,
          `“${path}”可能包含密钥或凭据。确认仅在当前预览中打开？`,
          `“${path}” may contain keys or credentials. Open it for this preview?`,
        ),
      )
    ) {
      return;
    }
    const targetWorker = workers.find((worker) => worker.worker_id === resolvedTarget.workerId);
    const canStream =
      resolvedTarget.direct &&
      targetWorker?.capabilities?.file_transfer_v2 === true &&
      shouldStreamWorkspacePreview(previewCapability, path);
    try {
      if (canStream) {
        let response: { transfer: { transfer_id: string }; job: Job };
        try {
          response = await apiPost<{ transfer: { transfer_id: string }; job: Job }>(
            '/api/workspaces/files/transfers',
            {
              worker_id: resolvedTarget.workerId,
              workspace_root: resolvedTarget.workspaceRoot,
              path,
              ...(revealSensitive ? { reveal_sensitive: true } : {}),
            },
            csrfToken,
          );
        } catch (error) {
          const apiError = error as { status?: number; code?: string | null };
          if (apiError.code !== 'TRANSFER_UNSUPPORTED' && apiError.status !== 404) throw error;
          await runWorkspaceJob<WorkspaceFileReadResult>(
            `/api/sessions/${resolvedTarget.sessionId ?? selectedSession?.session_id ?? ''}/files/read`,
            { path, max_bytes: 512_000, ...(revealSensitive ? { reveal_sensitive: true } : {}) },
            {
              startNotice: `正在读取 ${path}`,
              queuedNotice: `文件读取已入队：${path}`,
              successNotice: `文件已就绪：${path}`,
              target: resolvedTarget,
            },
          );
          return;
        }
        rememberWorkspaceJob(response.job);
        setNotice(`正在准备 ${path}`);
        const finished = await waitForWorkspaceJobCompletion(response.job.job_id, { attempts: 30, delayMs: 300 });
        if (finished?.status === 'failed') throw new Error(finished.error_text || '文件传输失败');
        if (!finished || ['queued', 'running'].includes(finished.status)) {
          setNotice(`文件仍在准备：${path}`);
          return;
        }
        setNotice(`文件已就绪：${path}`);
        return;
      }
      await runWorkspaceJob<WorkspaceFileReadResult>(
        `/api/sessions/${resolvedTarget.sessionId ?? selectedSession?.session_id ?? ''}/files/read`,
        { path, max_bytes: 512_000, ...(revealSensitive ? { reveal_sensitive: true } : {}) },
        {
          startNotice: `正在读取 ${path}`,
          queuedNotice: `文件读取已入队：${path}`,
          successNotice: `文件已就绪：${path}`,
          target: resolvedTarget,
        },
      );
    } catch (error) {
      setNotice(`文件预览失败：${error instanceof Error ? error.message : '未知错误'}`);
    }
  }

  function handleOpenWorkspaceFileLink(href: string) {
    if (!selectedSession || !canOperate(user)) return false;
    const path = workspaceFilePathFromLink(href, selectedSession.workspace_root);
    if (!path) return false;
    const matchingWorker = workers.find((worker) => worker.worker_id === selectedSession.worker_id);
    const target: WorkspaceFileTarget = matchingWorker
      ? {
          workerId: matchingWorker.worker_id,
          workspaceRoot: selectedSession.workspace_root,
          direct: true,
        }
      : {
          workerId: selectedSession.worker_id,
          workspaceRoot: selectedSession.workspace_root,
          sessionId: selectedSession.session_id,
          direct: false,
        };
    setFileWorkerId(target.workerId);
    setFileWorkspaceRoot(target.workspaceRoot);
    setWorkspaceJobs([]);
    navigateMobilePane('files', selectedSession.session_id);
    changeFileWorkspaceView('preview', true);
    void handleFileRead(path, target);
    return true;
  }

  function handleOpenFileEditor(file: WorkspaceFileReadResult) {
    if (file.preview_kind !== 'text') {
      setNotice('当前只支持编辑文本文件');
      return;
    }
    if (file.truncated) {
      setNotice('文件内容已截断，先缩小文件或用本地编辑器处理');
      return;
    }
    if ((file.text?.length ?? 0) > MAX_FILE_EDITOR_CHARS) {
      setNotice('超过 1 MB 的文本先下载到本地编辑更稳');
      return;
    }
    const target = activeWorkspaceFileTarget();
    if (!target) return;
    setFileEditor({
      path: file.path,
      filename: file.filename,
      text: file.text || '',
      expectedModifiedAt: file.modified_at,
      target,
    });
  }

  async function handleFileWrite(path: string, textValue: string, expectedModifiedAt?: string | null, target?: WorkspaceFileTarget | null) {
    if (!(target ?? activeWorkspaceFileTarget()) || !canOperate(user) || isSavingFileEditor) return false;
    setIsSavingFileEditor(true);
    try {
      const saved = await runWorkspaceJob<WorkspaceFileReadResult>(
        `/api/sessions/${target?.sessionId ?? selectedSession?.session_id ?? ''}/files/write`,
        { path, text: textValue, expected_modified_at: expectedModifiedAt ?? null },
        {
          startNotice: `正在保存 ${path}`,
          queuedNotice: `保存已入队：${path}`,
          successNotice: `已保存 ${path}`,
          target,
        },
      );
      if (!saved) return false;
      if (saved && typeof saved.path === 'string' && typeof saved.text === 'string') {
        setFileEditor({
          path: saved.path,
          filename: saved.filename,
          text: saved.text,
          expectedModifiedAt: saved.modified_at,
          target: target ?? activeWorkspaceFileTarget()!,
        });
      }
      return true;
    } catch (error) {
      setNotice(`保存失败：${error instanceof Error ? error.message : '未知错误'}`);
      return false;
    } finally {
      setIsSavingFileEditor(false);
    }
  }

  async function handleFileUpload(path: string, file: File, overwrite = false) {
    const target = activeWorkspaceFileTarget();
    if (!target || !canOperate(user)) return null;
    const filename = file.name || 'upload.bin';
    const contentType = inferReplyAttachmentContentType(file) || 'application/octet-stream';
    const targetWorker = workers.find((worker) => worker.worker_id === target.workerId);
    const canStream = target.direct && targetWorker?.capabilities?.file_transfer_v2 === true;
    try {
      if (canStream) {
        try {
          const created = await apiPost<{
            transfer: { transfer_id: string; content_url?: string };
          }>(
            '/api/workspaces/files/upload-transfers',
            {
              worker_id: target.workerId,
              workspace_root: target.workspaceRoot,
              path,
              filename,
              content_type: contentType,
              overwrite,
            },
            csrfToken,
          );
          const contentUrl = created.transfer.content_url || `/api/workspaces/files/transfers/${created.transfer.transfer_id}/content`;
          setNotice(`正在上传 ${filename}`);
          const uploaded = await apiPutRaw<{ transfer: { transfer_id: string }; job: Job }>(
            contentUrl,
            file,
            contentType,
            csrfToken,
          );
          rememberWorkspaceJob(uploaded.job);
          const finished = await waitForWorkspaceJobCompletion(uploaded.job.job_id, { attempts: 30, delayMs: 350 });
          if (finished?.status === 'failed') throw new Error(finished.error_text || '文件写入失败');
          if (!finished || ['queued', 'running'].includes(finished.status)) {
            setNotice(`上传已入队：${filename}`);
            return null;
          }
          const saved = parseJobResult<WorkspaceFileMutationResult>(finished);
          setNotice(`已上传 ${filename}`);
          return saved;
        } catch (error) {
          const apiError = error as { status?: number; code?: string | null };
          if (apiError.code !== 'TRANSFER_UNSUPPORTED' && apiError.status !== 404) throw error;
        }
      }
      const upload = await fileToWorkspaceUploadPayload(file);
      const saved = await runWorkspaceJob<WorkspaceFileMutationResult>(
        `/api/sessions/${selectedSession?.session_id ?? ''}/files/upload`,
        { path, ...upload, overwrite },
        {
          startNotice: `正在上传 ${upload.filename}`,
          queuedNotice: `上传已入队：${upload.filename}`,
          successNotice: `已上传 ${upload.filename}`,
          attempts: 24,
          delayMs: 350,
        },
      );
      return saved;
    } catch (error) {
      setNotice(`上传失败：${error instanceof Error ? error.message : '未知错误'}`);
      return null;
    }
  }

  async function handleFileCreate(path: string, textValue = '', overwrite = false) {
    if (!activeWorkspaceFileTarget() || !canOperate(user)) return null;
    try {
      const created = await runWorkspaceJob<WorkspaceFileMutationResult>(
        `/api/sessions/${selectedSession?.session_id ?? ''}/files/create`,
        { path, text: textValue, overwrite },
        {
          startNotice: `正在新建 ${path}`,
          queuedNotice: `新建已入队：${path}`,
          successNotice: `已新建 ${path}`,
        },
      );
      return created;
    } catch (error) {
      setNotice(`新建失败：${error instanceof Error ? error.message : '未知错误'}`);
      return null;
    }
  }

  async function handleFileMkdir(path: string) {
    if (!activeWorkspaceFileTarget() || !canOperate(user)) return null;
    try {
      const created = await runWorkspaceJob<WorkspaceFileMutationResult>(
        `/api/sessions/${selectedSession?.session_id ?? ''}/files/mkdir`,
        { path },
        {
          startNotice: `正在创建目录 ${path}`,
          queuedNotice: `目录创建已入队：${path}`,
          successNotice: `已创建目录 ${path}`,
        },
      );
      return created;
    } catch (error) {
      setNotice(`创建目录失败：${error instanceof Error ? error.message : '未知错误'}`);
      return null;
    }
  }

  async function handleFileRename(path: string, newPath: string, expectedModifiedAt?: string | null) {
    if (!activeWorkspaceFileTarget() || !canOperate(user)) return null;
    try {
      const renamed = await runWorkspaceJob<WorkspaceFileMutationResult>(
        `/api/sessions/${selectedSession?.session_id ?? ''}/files/rename`,
        { path, new_path: newPath, expected_modified_at: expectedModifiedAt ?? null },
        {
          startNotice: `正在重命名 ${path}`,
          queuedNotice: `重命名已入队：${path}`,
          successNotice: `已重命名为 ${newPath}`,
        },
      );
      return renamed;
    } catch (error) {
      setNotice(`重命名失败：${error instanceof Error ? error.message : '未知错误'}`);
      return null;
    }
  }

  function handleDownloadWorkspaceFile(file: WorkspaceFileReadResult) {
    if (file.content_url) {
      const anchor = document.createElement('a');
      anchor.href = spaceResourceUrl(file.content_url);
      anchor.download = file.filename || file.path.split('/').pop() || 'agenthub-file';
      anchor.rel = 'noopener';
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
      setNotice(`已开始下载 ${file.filename || file.path}`);
      return;
    }
    const blob = workspaceFileBlob(file);
    if (!blob) {
      setNotice('这个文件当前还不能直接下载');
      return;
    }
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = file.filename || file.path.split('/').pop() || 'agenthub-file';
    anchor.rel = 'noopener';
    document.body.appendChild(anchor);
    anchor.click();
    document.body.removeChild(anchor);
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
    setNotice(`已开始下载 ${file.filename || file.path}`);
  }

  async function handleRename(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const submittedTitle = String(new FormData(event.currentTarget).get('custom_title') ?? '').trim();
    const nextTitle = submittedTitle || titleDraft.trim();
    if (!selectedSession || !nextTitle || !canOperate(user)) return;
    const payload = await apiPost<{ session: AgentSession }>(
      `/api/sessions/${selectedSession.session_id}/rename`,
      { custom_title: nextTitle },
      csrfToken,
    );
    patchSession(payload.session);
    hydratedDraftSessionIdRef.current = payload.session.session_id;
    setTitleDraft(sessionTitle(payload.session));
    setIsTitleDirty(false);
    setNotice('标题已保存');
  }

  async function handleControls(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedSession || !canOperate(user)) return;
    const isClaude = isClaudeBackendName(selectedSession.backend);
    const payload: Record<string, string | boolean | string[] | null> = {};
    if (controlsDraft.model.trim()) payload.model = controlsDraft.model.trim();
    if (controlsDraft.sandbox_mode) payload.sandbox_mode = controlsDraft.sandbox_mode;
    if (!isClaude && controlsDraft.approval_mode) payload.approval_mode = controlsDraft.approval_mode;
    if (controlsDraft.permission_mode) payload.permission_mode = controlsDraft.permission_mode;
    if (controlsDraft.interaction_bridge) payload.interaction_bridge = controlsDraft.interaction_bridge;
    if (controlsDraft.effort) payload.effort = controlsDraft.effort;
    if (controlsDraft.agent.trim()) payload.agent = controlsDraft.agent.trim();
    if (controlsDraft.yolo) payload.yolo = true;
    if (controlsDraft.thinking) payload.thinking = controlsDraft.thinking === 'true';
    const existingControls = selectedSession.controls ?? {};
    const secretRefs = splitSecretRefs(controlsDraft.secret_refs);
    const hadSecretConfig =
      Array.isArray(existingControls.secret_refs) ||
      typeof existingControls.secret_environment === 'string' ||
      typeof existingControls.secret_namespace === 'string';
    if (secretRefs.length > 0 || hadSecretConfig) payload.secret_refs = secretRefs;
    if (controlsDraft.secret_environment.trim() || typeof existingControls.secret_environment === 'string') {
      payload.secret_environment = controlsDraft.secret_environment.trim() || null;
    }
    if (controlsDraft.secret_namespace.trim() || typeof existingControls.secret_namespace === 'string') {
      payload.secret_namespace = controlsDraft.secret_namespace.trim() || null;
    }
    const response = await apiPatch<{ session: AgentSession }>(
      `/api/sessions/${selectedSession.session_id}/controls`,
      payload,
      csrfToken,
    );
    patchSession(response.session);
    hydratedDraftSessionIdRef.current = response.session.session_id;
    setControlsDraft(controlsFromSession(response.session));
    controlsDirtyRef.current = false;
    setIsControlsDirty(false);
    setNotice('控制已保存');
  }

  async function handleWorkerRuntimeSettings(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedWorker || !canAdmin(user)) return;
    const payload = {
      max_concurrent_jobs: Number(workerRuntimeDraft.max_concurrent_jobs),
      job_poll_interval_seconds: Number(workerRuntimeDraft.job_poll_interval_seconds),
      heartbeat_interval_seconds: Number(workerRuntimeDraft.heartbeat_interval_seconds),
    };
    const response = await apiPatch<{ worker: Worker }>(
      `/api/workers/${selectedWorker.worker_id}/runtime-settings`,
      payload,
      csrfToken,
    );
    patchWorker(response.worker);
    hydratedWorkerRuntimeIdRef.current = response.worker.worker_id;
    setWorkerRuntimeDraft(workerRuntimeDraftFromWorker(response.worker));
    workerRuntimeDirtyRef.current = false;
    setIsWorkerRuntimeDirty(false);
    setNotice(`Worker 运行参数已保存：${response.worker.worker_id}`);
  }

  async function handleSecretSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canAdmin(user)) return;
    const payload = {
      name: secretDraft.name.trim().toUpperCase(),
      value: secretDraft.value,
      namespace: secretDraft.namespace.trim() || 'default',
      environment: secretDraft.environment.trim() || 'default',
      description: secretDraft.description.trim(),
    };
    if (!payload.name || !payload.value) {
      setNotice('Secret 名称和值不能为空');
      return;
    }
    const response = await apiPost<{ secret: AgentSecret }>('/api/secrets', payload, csrfToken);
    setSecrets((current) => [
      response.secret,
      ...current.filter((item) => item.secret_id !== response.secret.secret_id && !(item.name === response.secret.name && item.namespace === response.secret.namespace && item.environment === response.secret.environment)),
    ]);
    setSecretDraft((current) => ({ ...current, name: '', value: '', description: '' }));
    setNotice(`Secret 已保存：${response.secret.name}`);
  }

  async function handleApplyFullAccessControls() {
    if (!selectedSession || !canOperate(user)) return;
    const payload = isClaudeBackendName(selectedSession.backend)
      ? { permission_mode: 'bypassPermissions' }
      : fullAccessControls;
    const response = await apiPatch<{ session: AgentSession }>(
      `/api/sessions/${selectedSession.session_id}/controls`,
      payload,
      csrfToken,
    );
    patchSession(response.session);
    hydratedDraftSessionIdRef.current = response.session.session_id;
    setControlsDraft(controlsFromSession(response.session));
    controlsDirtyRef.current = false;
    setIsControlsDirty(false);
    setNotice('已切换为全权限');
  }

  async function handlePermission(
    permissionId: string,
    action: PermissionAction,
    response: Record<string, unknown> = {},
  ) {
    if (!canOperate(user)) return;
    const payload = await apiPost<{ permission: AgentPermission }>(
      `/api/permissions/${permissionId}/respond`,
      { action, response },
      csrfToken,
    );
    setPermissions((current) =>
      current.map((permission) =>
        permission.permission_id === permissionId ? payload.permission : permission,
      ),
    );
    setNotice(`Permission ${payload.permission.status}`);
    await loadData();
  }

  async function handleCreateSchedule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canAdmin(user)) return;
    await apiPost<{ schedule: Schedule }>(
      '/api/schedules',
      {
        name: scheduleDraft.name,
        job_kind: scheduleDraft.job_kind,
        interval_seconds: Number(scheduleDraft.interval_seconds),
        target_worker_id: scheduleDraft.target_worker_id || null,
        enabled: true,
      },
      csrfToken,
    );
    setNotice('Schedule created');
    await loadData();
  }

  function handleOpenFullConsole() {
    const desktopApi = globalThis.agentHubDesktop ?? window.agentHubDesktop;
    if (desktopApi?.showMain) {
      void desktopApi.showMain();
      return;
    }
    const url = new URL(window.location.href);
    url.searchParams.delete('view');
    window.location.href = url.toString();
  }

  const handleOpenWorkspaceFileLinkRef = useRef(handleOpenWorkspaceFileLink);
  handleOpenWorkspaceFileLinkRef.current = handleOpenWorkspaceFileLink;
  const stableOpenWorkspaceFileLink = useCallback((href: string) => handleOpenWorkspaceFileLinkRef.current(href), []);

  const readMessageWithAssistantRef = useRef((seq: number, messageText: string) => {
    if (!selectedSession) return;
    openAssistant({
      source_type: 'session_message',
      source_id: String(seq),
      session_id: selectedSession.session_id,
      title: `${(selectedSession.display_title || selectedSession.title || '会话文章').slice(0, 210)}${messageText.length > 32000 ? pickLocale(locale, '（前 32000 字）', ' (first 32,000 characters)') : ''}`,
      content: messageText.slice(0, 32000),
    });
  });
  readMessageWithAssistantRef.current = (seq: number, messageText: string) => {
    if (!selectedSession) return;
    openAssistant({
      source_type: 'session_message',
      source_id: String(seq),
      session_id: selectedSession.session_id,
      title: `${(selectedSession.display_title || selectedSession.title || '会话文章').slice(0, 210)}${messageText.length > 32000 ? pickLocale(locale, '（前 32000 字）', ' (first 32,000 characters)') : ''}`,
      content: messageText.slice(0, 32000),
    });
  };
  const stableReadMessageWithAssistant = useCallback(
    (seq: number, messageText: string) => readMessageWithAssistantRef.current(seq, messageText),
    [],
  );

  const latestCommandJob = useMemo(
    () =>
      selectedJobs.reduce<Job | undefined>((latest, job) => {
        if (!['session_input', 'session_start'].includes(job.kind)) return latest;
        return !latest || (job.created_at ?? '') > (latest.created_at ?? '') ? job : latest;
      }, undefined),
    [selectedJobs],
  );

  if (loadState === 'loading') {
    return <main className="center-shell" role="status"><div className="loading-state"><AgentHubBrandMark size={36} /><strong>AgentHub</strong><span>{pickLocale(locale, '正在连接你的工作区…', 'Connecting to your workspace…')}</span><span className="loading-line" /></div></main>;
  }
  if (loadState === 'spaces') {
    return (
      <main className="login-shell text-ink bg-paper">
        <section className="login-panel">
          <div className="brand-row">AgentHub</div>
          <h1>{pickLocale(locale, '开始使用空间', 'Start with a space')}</h1>
          {window.AgentHubAndroid ? <p>{pickLocale(locale, '请在浏览器中创建空间或打开邀请链接。', 'Create a space or open your invitation in a browser.')}</p> : (
            <SpaceSwitcher emptyState currentSpace={null} initialSpaces={availableSpaces} csrfToken={csrfToken} locale={locale} onSelect={(spaceId) => {
              globalProtectedCacheStore.hideSynchronously();
              cacheReaderRef.current?.setTarget(spaceId, null);
              if (hasWebLocksSupport()) {
                void switchActiveSpaceTx({
                  nextSpaceId: spaceId,
                  readerId: cacheReaderRef.current?.readerId ?? null,
                }).finally(() => selectSpaceAndReload(spaceId));
              } else {
                selectSpaceAndReload(spaceId);
              }
            }} />
          )}
          <button type="button" onClick={handleLogout}>{text.logout}</button>
        </section>
      </main>
    );
  }

  if (loadState === 'login') {
    const isCapacitorAndroid = Boolean(window.AgentHubAndroid);
    const installedAndroidVersion = isCapacitorAndroid ? nativeAppVersion() : null;
    const hasAndroidUpdate = Boolean(
      isCapacitorAndroid
        && loginLatestVersion
        && installedAndroidVersion?.name
        && isNewerClientSemver(loginLatestVersion, installedAndroidVersion.name),
    );
    return (
      <main className="login-shell">
        <section className="login-intro"><div className="login-wordmark"><AgentHubBrandMark size={32} />AgentHub</div><span className="login-eyebrow">YOUR AGENTS. YOUR WORKSPACE.</span><h1>{pickLocale(locale, '让每一份工作，\n都有清晰的进展。', 'A clear view of\nevery agent at work.')}</h1><p>{pickLocale(locale, '连接你的机器，与 Agent 协作。会话、任务和交付物，在一个工作区里井然有序。', 'Connect your machines and work with your agents. Sessions, tasks and deliverables, together in one workspace.')}</p><div className="login-providers"><span>Codex</span><span>Claude</span><span>Antigravity</span><span>Grok</span><span>DeepSeek</span><span>Gemini</span><span>AOAP</span></div></section>
        <form className="login-panel" onSubmit={handleLogin}>
          <div className="brand-row">
            <AgentHubBrandMark size={24} />
            <span>AgentHub</span>
          </div>
          <div className="login-welcome"><h2>{pickLocale(locale, '欢迎回来', 'Welcome back')}</h2><p>{pickLocale(locale, '登录并继续你的工作', 'Sign in to continue your work')}</p></div>
          {hasAndroidUpdate && loginLatestVersion ? (
            <div className="login-update-banner" role="region" aria-label={pickLocale(locale, '客户端更新提示', 'Client update available')}>
              <div className="login-update-banner-copy">
                <strong>{pickLocale(locale, `发现新版本 v${loginLatestVersion}`, `New version v${loginLatestVersion}`)}</strong>
                <span>{pickLocale(locale, '无需登录即可直接下载覆盖安装', 'Download and install directly without signing in')}</span>
              </div>
              <button
                type="button"
                className="login-update-banner-btn"
                onClick={() => handleDownloadApk('webview')}
              >
                <Download size={15} />
                {pickLocale(locale, '立即下载更新', 'Update now')}
              </button>
            </div>
          ) : null}
          <label>
            {pickLocale(locale, '邮箱', 'Email')}
            <input name="email" type="email" autoComplete="email" required />
          </label>
          <label>
            {pickLocale(locale, '密码', 'Password')}
            <input name="password" type="password" autoComplete="current-password" required />
          </label>
          {authError ? <p className="login-error" role="alert">{authError}</p> : null}
          {isCapacitorAndroid && notice ? <p className="login-update-notice" role="status">{notice}</p> : null}
          {getStoredSpaceId() ? (
            <button type="button" onClick={() => { clearActiveSpace(); window.location.reload(); }}>
              {pickLocale(locale, '返回默认空间', 'Return to default space')}
            </button>
          ) : null}
          <button type="submit" disabled={signingIn} aria-busy={signingIn}>
            <LogIn size={17} />
            {signingIn ? pickLocale(locale, '正在登录…', 'Signing in…') : pickLocale(locale, '登录', 'Sign in')}
          </button>
          <div className="login-update-footer">
            {isCapacitorAndroid ? (
              <>
                <span className="login-update-meta">
                  {installedAndroidVersion
                    ? pickLocale(
                        locale,
                        `当前版本 v${installedAndroidVersion.name.replace(/^v/i, '')}${loginLatestVersion && !hasAndroidUpdate ? ' · 已是最新版' : ''}`,
                        `Current v${installedAndroidVersion.name.replace(/^v/i, '')}${loginLatestVersion && !hasAndroidUpdate ? ' · Up to date' : ''}`,
                      )
                    : pickLocale(locale, 'Android 客户端支持免登录下载更新', 'Update Android client without signing in')}
                </span>
                <div className="login-update-footer-actions">
                  <button
                    type="button"
                    className="login-secondary-btn"
                    aria-label={pickLocale(locale, '检查更新', 'Check updates')}
                    disabled={loginCheckingUpdate}
                    onClick={() => void checkLoginClientManifest()}
                  >
                    <RefreshCw className={loginCheckingUpdate ? 'spin-icon' : ''} size={14} />
                    {loginCheckingUpdate
                      ? pickLocale(locale, '检查中…', 'Checking…')
                      : pickLocale(locale, '检查更新', 'Check updates')}
                  </button>
                  <button
                    type="button"
                    className="login-secondary-btn"
                    onClick={() => handleDownloadApk('webview')}
                  >
                    <Download size={14} />
                    {pickLocale(locale, '下载最新客户端', 'Download latest client')}
                  </button>
                </div>
              </>
            ) : (
              <a className="login-client-download-link" href="/updates/">
                <span className="login-client-download-label">
                  <Download size={15} />
                  {pickLocale(locale, '下载最新客户端', 'Download latest client')}
                </span>
                {loginLatestVersion ? (
                  <span className="login-version-badge">{`v${loginLatestVersion}`}</span>
                ) : null}
              </a>
            )}
          </div>
        </form>
      </main>
    );
  }

  if (isIslandView) {
    return (
      <IslandConsole
        locale={locale}
        user={user}
        activeSpace={activeSpace}
        sessions={sessions}
        selectedSession={selectedSession}
        selectedId={selectedId}
        setSelectedId={(sessionId) => openSession(sessionId)}
        composerRef={islandComposerRef}
        notice={notice}
        titleDraft={titleDraft}
        setTitleDraft={(value) => {
          setTitleDraft(value);
          setIsTitleDirty(true);
        }}
        controlsDraft={controlsDraft}
        setControlsDraft={updateControlsDraft}
        replyBlockedReason={replyBlockedReason}
        canReply={canReply}
        onRefresh={handleRefresh}
        onSubmitReply={stableSubmitComposerReply}
        onRename={handleRename}
        onControls={handleControls}
        permissions={selectedPermissions}
        onPermission={handlePermission}
        onOpenFullConsole={handleOpenFullConsole}
      />
    );
  }

  const workOsAvailable = Boolean(
    settings.features?.work_graph_v2_api_enabled && activeSpace?.space_id,
  );
  const deferDesktopMobileChrome =
    !postPaintRailHydrated &&
    typeof window !== 'undefined' &&
    window.innerWidth > 960;

  return (
    <main className={`app-shell mode-${appMode} theme-${themeMode} ${workOsAvailable ? 'work-os-enabled' : ''} text-ink bg-paper`}>
      {organizationOpen && settings.features?.organization_enabled && activeSpace && user?.id ? <Suspense fallback={<p role="status">{pickLocale(locale, '正在打开组织…', 'Opening organization…')}</p>}><OrganizationPanel
        key={`${user.id}:${activeSpace.space_id}`} userId={user.id} spaceId={activeSpace.space_id} csrfToken={csrfToken} locale={locale}
        canManage={['admin', 'owner'].includes(activeSpace.role ?? '')} canOperate={activeSpace.role !== 'viewer'}
        onDiscuss={(scope) => { setOrganizationOpen(false); setAssistantWorkRequest(scope); setAssistantReading(null); setAssistantVisited(true); setAssistantOpen(true); }}
        onClose={() => setOrganizationOpen(false)} onOpenWork={(taskHeadId) => { setOrganizationOpen(false); setAssistantWorkTarget(taskHeadId); setAppMode('workbench'); }}
      /></Suspense> : null}
      {assistantVisited && activeSpace && user?.id ? <Suspense fallback={assistantOpen ? <div className="fulltext-backdrop"><p role="status">{pickLocale(locale, '正在打开管家…', 'Opening assistant…')}</p></div> : null}><AssistantPanel
        key={`${user.id}:${activeSpace.space_id}`} userId={user.id} spaceId={activeSpace.space_id} csrfToken={csrfToken} locale={locale}
        open={assistantOpen} readingRequest={assistantReading} workRequest={assistantWorkRequest} sessions={sessions} canDispatch={canOperate(user)}
        onClose={() => { setAssistantOpen(false); setAssistantWorkRequest(null); }}
        onPrivacy={() => { setAssistantOpen(false); setPrivacySettingsOpen(true); }}
        onOpenSession={(sessionId) => { setAssistantOpen(false); setAppMode('session'); openSession(sessionId); }}
        onOpenWork={(taskHeadId) => {
          if (workOsBusyRef.current) { setNotice(pickLocale(locale, '请先完成工作台中的当前操作。', 'Finish the current workbench action first.')); return; }
          setAssistantOpen(false); setAssistantWorkTarget(taskHeadId); setAppMode('workbench');
        }}
      /></Suspense> : null}
      {sessionHandoffOpen && selectedSession && activeSpace && user?.id ? <Suspense fallback={<p role="status">{pickLocale(locale, '正在准备交接…', 'Preparing handoff…')}</p>}><SessionHandoff
        key={`${user.id}:${activeSpace.space_id}:${selectedSession.session_id}`} sessionId={selectedSession.session_id}
        userId={user.id} spaceId={activeSpace.space_id} csrfToken={csrfToken} locale={locale}
        onClose={() => setSessionHandoffOpen(false)} onOpenSession={(sessionId) => { setAppMode('session'); openSession(sessionId); }}
        onOpenWork={(taskHeadId) => { setAssistantWorkTarget(taskHeadId); setAppMode('workbench'); }}
      /></Suspense> : null}
      {externalConnectionsOpen && activeSpace && user?.id ? <Suspense fallback={<p role="status">{pickLocale(locale, '正在打开外部连接…', 'Opening external connections…')}</p>}><ExternalConnectionsPanel spaceId={activeSpace.space_id} userId={user.id} canManage={['admin', 'owner'].includes(activeSpace.role ?? '')} csrfToken={csrfToken} locale={locale} onClose={() => setExternalConnectionsOpen(false)} /></Suspense> : null}
      {openAgentModalOpen && user ? <Suspense fallback={<p role="status">{pickLocale(locale, '正在打开开放 Agent 接入…', 'Opening Open Agent Connectors…', '正在開啟開放 Agent 接入…')}</p>}><OpenAgentModal spaceId={activeSpace?.space_id ?? ''} canManage={['admin', 'owner'].includes(activeSpace?.role ?? '')} csrfToken={csrfToken} locale={locale} onClose={() => setOpenAgentModalOpen(false)} onConnectorsChanged={() => { void loadData(); }} /></Suspense> : null}
      {privacySettingsOpen && activeSpace && user?.id ? <Suspense fallback={<p role="status">{pickLocale(locale, '正在打开隐私设置…', 'Opening privacy settings…')}</p>}><PrivacySettingsPanel spaceId={activeSpace.space_id} userId={user.id} canManage={['admin', 'owner'].includes(activeSpace.role ?? '')} csrfToken={csrfToken} locale={locale} session={selectedSession} onClose={() => setPrivacySettingsOpen(false)} onSessionDeleted={(sessionId) => {
        setSessions((current) => current.filter((item) => item.session_id !== sessionId));
        setSelectedId(null); selectedIdRef.current = null;
        replyComposerRef.current?.clearDraft(sessionId);
        islandComposerRef.current?.clearDraft(sessionId);
        setSelectedSessionIds((current) => { const next = new Set(current); next.delete(sessionId); return next; });
        setTimelineBySession((current) => { const next = { ...current }; delete next[sessionId]; return next; });
        setTimelineHasOlder((current) => { const next = { ...current }; delete next[sessionId]; return next; });
        delete pendingOptimisticTimelineRef.current[sessionId];
        setPermissions((current) => current.filter((item) => item.session_id !== sessionId));
        setJobs((current) => current.filter((item) => item.target_session_id !== sessionId));
        setServerNotifications((current) => current?.filter((item) => item.session_id !== sessionId) ?? null);
        setNotice(pickLocale(locale, '服务器会话内容已删除。', 'Server session content deleted.', '伺服器會話內容已刪除。'));
        void loadInboxDelta(sessionArchiveView);
      }} /></Suspense> : null}
      {remoteAssistTarget && activeSpace && user?.id ? <Suspense fallback={<p role="status">{pickLocale(locale, '正在打开远程协助…', 'Opening remote assistance…', '正在開啟遠端協助…')}</p>}><RemoteAssistModal
        open={Boolean(remoteAssistTarget)}
        spaceId={activeSpace.space_id}
        csrfToken={csrfToken}
        locale={locale}
        userRole={user.role}
        userEmail={user.email}
        workers={workers}
        initialWorkerId={remoteAssistTarget.workerId}
        linkedSessionId={remoteAssistTarget.linkedSessionId}
        linkedSessionTitle={remoteAssistTarget.linkedSessionTitle}
        onClose={() => setRemoteAssistTarget(null)}
      /></Suspense> : null}
      {postPaintRailHydrated ? (
        <VoiceActionsHost
          spaceId={activeSpace?.space_id ?? ''}
          sessionId={selectedSession?.session_id ?? null}
          userId={user?.id ?? null}
          csrfToken={csrfToken}
          locale={locale}
          onBusyChange={setVoiceActionsBusy}
          requestPreviewRef={voiceRequestPreviewRef}
          onSpoken={stableVoiceSpoken}
          onCommitted={stableVoiceCommitted}
        />
      ) : null}
      {voiceRecovery.pending && !(appMode === 'workbench' && workOsAvailable) ? <div className="voice-action-backdrop"><div className="voice-action-dialog" role="dialog" aria-modal="true" aria-label={pickLocale(locale, '确认上次操作结果', 'Confirm the previous operation')}><MutationRecoveryNotice recovery={voiceRecovery} locale={locale} /></div></div> : null}
      <WorkspaceNavigation disabled={workOsBusy}
        onTeam={settings.features?.organization_enabled && user?.id && activeSpace ? () => setOrganizationOpen(true) : undefined}
        onAssistant={activeSpace && user?.id ? () => openAssistant() : undefined}
        mode={appMode} utility={mobilePane} locale={locale} attention={cockpitAttentionCount} online={onlineWorkers} total={workers.length} preference={themePreference} brandMark={<AgentHubBrandMark size={25} />}
        onMode={(mode) => { if (workOsBusyRef.current) return; setAppMode(mode); if (mode === 'session') navigateMobilePane('sessions'); }}
        onUtility={(pane) => { if (workOsBusyRef.current) return; setAppMode('session'); navigateMobilePane(pane); }}
        onAppearance={(mode) => void handleThemeModeChange(mode)} />
      <header className="topbar">
        <div className="workspace-breadcrumb"><span>{pickLocale(locale, '工作区', 'Workspace')}</span><span aria-hidden="true">/</span><strong>{appMode === 'cockpit' ? pickLocale(locale, '运行总览', 'Runtime overview') : appMode === 'workbench' ? pickLocale(locale, '任务工作台', 'Task workbench') : mobilePane === 'files' ? pickLocale(locale, '文件', 'Files') : mobilePane === 'workers' ? pickLocale(locale, '节点', 'Workers') : mobilePane === 'me' ? pickLocale(locale, '设置', 'Settings') : pickLocale(locale, '会话', 'Sessions')}</strong></div>
        <div className="brand-row">
          <button
            className="icon-button mobile-only topbar-menu-button"
            type="button"
            aria-label={t(locale, 'openSessionList')}
            title={t(locale, 'openSessionList')}
            onClick={handleOpenSessionList}
          >
            <Menu size={20} />
          </button>
          <AgentHubBrandMark size={22} />
          <span>AgentHub</span>

          {!window.AgentHubAndroid ? (
            !postPaintRailHydrated && activeSpace ? (
              <div className="space-switcher">
                <button type="button" className="space-switcher-trigger" disabled>
                  <span>{activeSpace.name}</span>
                </button>
              </div>
            ) : (
              <SpaceSwitcher currentSpace={activeSpace} initialSpaces={availableSpaces} csrfToken={csrfToken} locale={locale} onSelect={(spaceId) => {
                if (workOsBusyRef.current) {
                  setNotice(pickLocale(locale, '请先确认当前工作操作的结果，再切换空间。', 'Confirm the current Work action before switching spaces.', '請先確認目前工作操作的結果，再切換空間。'));
                  return;
                }
                stopNativeNotificationService();
                globalProtectedCacheStore.hideSynchronously();
                cacheReaderRef.current?.setTarget(spaceId, null);
                if (hasWebLocksSupport()) {
                  void switchActiveSpaceTx({
                    nextSpaceId: spaceId,
                    readerId: cacheReaderRef.current?.readerId ?? null,
                  }).finally(() => selectSpaceAndReload(spaceId));
                } else {
                  selectSpaceAndReload(spaceId);
                }
              }} />
            )
          ) : null}
        </div>

        {!deferDesktopMobileChrome ? (
          <>
        <div className="mobile-worker-signal">
          <span className="status-dot status-good" />
          {t(locale, 'workerSignal', { online: onlineWorkers, total: workers.length })}
        </div>
        <div className="mobile-mode-menu">
          <button
            className="mobile-mode-trigger"
            type="button"
            aria-label={pickLocale(locale, '切换工作区', 'Switch workspace')}
            aria-expanded={mobileModeMenuOpen}
            onClick={() => setMobileModeMenuOpen((current) => !current)}
          >
            <span>
              {appMode === 'session'
                ? pickLocale(locale, '会话', 'Sessions')
                : appMode === 'cockpit'
                  ? pickLocale(locale, '运行总览', 'Runtime')
                  : workOsAvailable
                    ? pickLocale(locale, '工作', 'Work')
                    : pickLocale(locale, '任务工作台', 'Tasks')}
            </span>
            <ChevronDown size={15} />
          </button>
          {mobileModeMenuOpen ? (
            <div className="mobile-mode-popover" role="menu">
              <button
                type="button"
                role="menuitem"
                className={appMode === 'session' ? 'selected' : ''}
                disabled={workOsBusy}
                onClick={() => {
                  setAppMode('session');
                  setMobileModeMenuOpen(false);
                }}
              >
                <MessageCircle size={19} />
                <span>
                  <strong>{pickLocale(locale, '会话', 'Sessions')}</strong>
                  <small>{pickLocale(locale, '查看和控制 Agent 会话', 'View and control agent sessions')}</small>
                </span>
                {appMode === 'session' ? <Check size={17} /> : null}
              </button>
              <button
                type="button"
                role="menuitem"
                className={appMode === 'cockpit' ? 'selected' : ''}
                disabled={workOsBusy}
                onClick={() => {
                  setAppMode('cockpit');
                  setMobileModeMenuOpen(false);
                }}
              >
                <Activity size={19} />
                <span>
                  <strong>{pickLocale(locale, '运行总览', 'Runtime overview')}</strong>
                  <small>{pickLocale(locale, '按状态总览所有 Agent', 'See every agent grouped by state')}</small>
                </span>
                {appMode === 'cockpit' ? <Check size={17} /> : null}
              </button>
              <button
                type="button"
                role="menuitem"
                className={appMode === 'workbench' ? 'selected' : ''}
                disabled={workOsBusy}
                onClick={() => {
                  setAppMode('workbench');
                  setMobileModeMenuOpen(false);
                }}
              >
                <FileText size={19} />
                <span>
                  <strong>{workOsAvailable ? pickLocale(locale, '工作', 'Work') : pickLocale(locale, '任务工作台', 'Task workbench')}</strong>
                  <small>{workOsAvailable ? pickLocale(locale, '编排、验收并恢复团队工作', 'Orchestrate, review, and recover team Work') : pickLocale(locale, '下发、验收和返工结构化任务', 'Dispatch, review, and rework structured tasks')}</small>
                </span>
                {appMode === 'workbench' ? <Check size={17} /> : null}
              </button>
              {user?.id && activeSpace ? <>
                {settings.features?.organization_enabled ? <button type="button" role="menuitem" disabled={workOsBusy} onClick={() => { setOrganizationOpen(true); setMobileModeMenuOpen(false); }}><UsersRound size={19} /><span><strong>{pickLocale(locale, '组织', 'Organization')}</strong><small>{pickLocale(locale, '共同目标、职责与交付', 'Shared objectives, responsibilities and delivery')}</small></span></button> : null}
                <button type="button" role="menuitem" disabled={workOsBusy || voiceActionsBusy} onClick={() => openAssistant()}><Bot size={19} /><span><strong>{pickLocale(locale, '管家', 'Assistant')}</strong><small>{pickLocale(locale, '找任务、读文章、跟进结果', 'Find tasks, read articles and follow results')}</small></span></button>
                <button type="button" role="menuitem" disabled={workOsBusy} onClick={() => { setExternalConnectionsOpen(true); setMobileModeMenuOpen(false); }}>
                  <Shield size={19} /><span><strong>{pickLocale(locale, '外部连接', 'External connections', '外部連線')}</strong><small>{pickLocale(locale, '管理应用与项目授权', 'Manage applications and project consent', '管理應用與項目授權')}</small></span>
                </button>
                <button type="button" role="menuitem" disabled={workOsBusy} onClick={() => { setOpenAgentModalOpen(true); setMobileModeMenuOpen(false); }}>
                  <Plug size={19} /><span><strong>{pickLocale(locale, '开放 Agent 接入', 'Open Agent Connectors', '開放 Agent 接入')}</strong><small>{pickLocale(locale, '接入 HTTP 网关、CLI 插件与推送流', 'Connect HTTP gateways, CLI adapters & ingest stream', '接入 HTTP 閘道、CLI 外掛與推送流')}</small></span>
                </button>
                <button type="button" role="menuitem" disabled={workOsBusy || voiceActionsBusy} onClick={() => { setPrivacySettingsOpen(true); setMobileModeMenuOpen(false); }}>
                  <Lock size={19} /><span><strong>{pickLocale(locale, '隐私设置', 'Privacy settings', '隱私設定')}</strong><small>{pickLocale(locale, '会话历史使用与服务器内容', 'Session history use and server content', '會話歷史使用與伺服器內容')}</small></span>
                </button>
                {canOperate(user) ? (
                  <button type="button" role="menuitem" disabled={workOsBusy} onClick={() => openRemoteAssist({ workerId: selectedWorker && !isInferenceOnlyWorker(selectedWorker) ? selectedWorker.worker_id : undefined })}>
                    <Monitor size={19} /><span><strong>{pickLocale(locale, '远端桌面', 'Remote Desktop', '遠端桌面')}</strong><small>{pickLocale(locale, '高清低延迟远程桌面与看屏排查', 'Low-latency remote desktop & screen troubleshooting', '高清低延遲遠端桌面與看屏排查')}</small></span>
                  </button>
                ) : null}
              </> : null}
              <div className="mobile-mode-worker-status">
                <span className="status-dot status-good" />
                {t(locale, 'workerSignal', { online: onlineWorkers, total: workers.length })}
              </div>
            </div>
          ) : null}
        </div>
          </>
        ) : null}
        <div className="topbar-actions">
          {settings.features?.organization_enabled && user?.id && activeSpace ? <button className="icon-button" type="button" disabled={workOsBusy} aria-label={pickLocale(locale, '打开组织', 'Open organization')} title={pickLocale(locale, '组织', 'Organization')} onClick={() => setOrganizationOpen(true)}><UsersRound size={19} /></button> : null}
          {user?.id && activeSpace ? <button className="icon-button" type="button" disabled={workOsBusy || voiceActionsBusy} aria-label={pickLocale(locale, '打开管家', 'Open assistant')} title={pickLocale(locale, '管家', 'Assistant')} onClick={() => openAssistant()}><Bot size={19} /></button> : null}
          <button
            className="icon-button desktop-workspace-action"
            type="button"
            aria-label={pickLocale(locale, '远程工作区', 'Remote workspace')}
            title={pickLocale(locale, '远程工作区', 'Remote workspace')}
            onClick={navigateRemoteWorkspace}
          >
            <Folder size={17} />
          </button>
          {user?.id && activeSpace && canOperate(user) ? (
            <button
              className="icon-button desktop-workspace-action"
              type="button"
              aria-label={pickLocale(locale, '远端桌面', 'Remote Desktop', '遠端桌面')}
              title={pickLocale(locale, '远端桌面与协助', 'Remote Desktop & Assist', '遠端桌面與協助')}
              disabled={workOsBusy}
              onClick={() => openRemoteAssist({ workerId: selectedWorker && !isInferenceOnlyWorker(selectedWorker) ? selectedWorker.worker_id : undefined })}
            >
              <Monitor size={17} />
            </button>
          ) : null}
          {!(workOsAvailable && appMode === 'workbench') ? (
            <button
              className="icon-button primary-top-action"
              type="button"
              aria-label={appMode === 'workbench' ? pickLocale(locale, '新建任务', 'New task') : text.newSession}
              onClick={appMode === 'workbench' ? openTaskComposer : openStartSession}
              disabled={!canOperate(user)}
            >
              <Plus size={17} />
              <span>{appMode === 'workbench' ? pickLocale(locale, '新建任务', 'New task') : text.newSession}</span>
            </button>
          ) : null}
          <span className="sync-chip">
            {isRefreshing ? text.syncing : text.autosync}
          </span>
          {user && <span className="role-chip">{user.role}</span>}
          <button
            className="icon-button theme-switch-button"
            type="button"
            title={themeMode === 'dark' ? t(locale, 'switchToLight') : t(locale, 'switchToDark')}
            aria-label={themeMode === 'dark' ? t(locale, 'switchToLight') : t(locale, 'switchToDark')}
            onClick={() => void handleThemeModeChange(themeMode === 'dark' ? 'light' : 'dark')}
          >
            {themeMode === 'dark' ? <Sun size={17} /> : <Moon size={17} />}
            <span>{themeMode === 'dark' ? t(locale, 'light') : t(locale, 'dark')}</span>
          </button>
          <button
            className={`icon-button refresh-button ${isRefreshing ? 'refreshing' : ''}`}
            type="button"
            title="Refresh"
            aria-label={isRefreshing ? text.refreshing : text.refresh}
            aria-busy={isRefreshing}
            onClick={handleRefresh}
            disabled={isRefreshing}
          >
            <RefreshCw className={isRefreshing ? 'spin-icon' : ''} size={17} />
            <span>{isRefreshing ? text.refreshing : text.refresh}</span>
          </button>
          <button
            className={`icon-button notification-button ${unreadNotificationCount > 0 ? 'has-alert' : ''}`}
            title={text.notifications}
            type="button"
            aria-label={
              notificationItems.length > 0
                ? t(locale, 'notificationBell', { count: unreadNotificationCount })
                : `${text.notifications}${notificationPermission === 'granted' ? pickLocale(locale, '已开启', ' enabled') : ''}`
            }
            onClick={handleTopbarBellClick}
          >
            <Bell size={17} />
            {unreadNotificationCount > 0 && <span className="notification-badge">{unreadNotificationCount}</span>}
          </button>
          {user?.id && activeSpace && canOperate(user) ? (
            <button
              className="icon-button"
              type="button"
              disabled={workOsBusy}
              onClick={() => openRemoteAssist({ workerId: selectedWorker && !isInferenceOnlyWorker(selectedWorker) ? selectedWorker.worker_id : undefined })}
            >
              <Monitor size={17} />{pickLocale(locale, '远端桌面', 'Remote Desktop', '遠端桌面')}
            </button>
          ) : null}
          <button className="icon-button" type="button" disabled={workOsBusy || !user} onClick={() => setOpenAgentModalOpen(true)}>
            <Plug size={17} />{pickLocale(locale, '开放 Agent 接入', 'Open Agents', '開放 Agent 接入')}
          </button>
          <button className="icon-button" type="button" disabled={workOsBusy || !user?.id || !activeSpace} onClick={() => setExternalConnectionsOpen(true)}>
            <Shield size={17} />{pickLocale(locale, '外部连接', 'External connections', '外部連線')}
          </button>
          <button className="icon-button" type="button" disabled={workOsBusy || voiceActionsBusy || !user?.id || !activeSpace} onClick={() => setPrivacySettingsOpen(true)}>
            <Lock size={17} />{pickLocale(locale, '隐私设置', 'Privacy settings', '隱私設定')}
          </button>
          <button className="icon-button" type="button" onClick={handleLogout}>
            <LogOut size={17} />
            {text.logout}
          </button>
        </div>
      </header>

      {notificationInboxOpen && (
        <NotificationInbox
          items={notificationItems}
          readIds={effectiveReadNotificationIds}
          locale={locale}
          onOpenItem={handleOpenNotificationItem}
          onMarkAllRead={handleMarkAllNotificationsRead}
          onClose={closeNotificationInbox}
        />
      )}

      {visiblePendingPermission && (
        <div className="notification-toast" role="group" aria-label={t(locale, 'approvalToast')}>
          <button
            type="button"
            className="notification-toast-main"
            onClick={() => handleOpenPendingPermission(visiblePendingPermission)}
          >
            <Bell size={17} />
            <span>
              <strong>{pendingPermissions.length} 个审批待处理</strong>
              <small>{visiblePendingPermission.title || visiblePendingPermission.description || visiblePendingPermission.kind}</small>
            </span>
          </button>
          <button
            type="button"
            className="notification-toast-close"
            aria-label="收起审批提示"
            onClick={handleDismissPendingPermissionToast}
          >
            <X size={15} />
          </button>
        </div>
      )}

      {isRefreshNotice && (
        <div
          className={`global-status-toast ${visiblePendingPermission ? 'with-notification-toast' : ''}`}
          role="status"
          aria-live="polite"
        >
          <RefreshCw className={isRefreshing ? 'spin-icon' : ''} size={16} />
          <span>{notice}</span>
        </div>
      )}

      {appMode === 'cockpit' && runtimeCockpit ? (
        <RuntimeCockpit
          projection={runtimeCockpit}
          locale={locale}
          onOpenSession={(sessionId) => {
            setAppMode('session');
            openSession(sessionId, 'thread');
          }}
          onOpenTask={(taskId) => {
            setAppMode('workbench');
            void openTask(taskId).catch(() => setNotice(pickLocale(locale, '任务详情同步失败，稍后重试', 'Task sync failed. Try again.')));
          }}
        />
      ) : appMode === 'workbench' ? (
        workOsAvailable && activeSpace ? (
          <Suspense fallback={<div className="work-os-detail-state" role="status">{pickLocale(locale, '正在打开工作空间…', 'Opening the Work workspace…', '正在開啟工作空間…')}</div>}>
            <WorkOsShell
              key={activeSpace.space_id}
              spaceId={activeSpace.space_id}
              spaceName={activeSpace.name}
              locale={locale}
              csrfToken={csrfToken}
              workGraphWritable={Boolean(settings.features?.work_graph_v2_canonical_writes_enabled && ['owner', 'admin', 'operator'].includes(activeSpace.role ?? user?.role ?? 'viewer'))}
              orchestrationEnabled={Boolean(settings.features?.orchestration_v1_api_enabled)}
              orchestrationWritable={Boolean(settings.features?.orchestration_v1_writes_enabled && ['owner', 'admin', 'operator'].includes(activeSpace.role ?? user?.role ?? 'viewer'))}
              agentPoolWritable={Boolean(settings.features?.orchestration_v1_writes_enabled)}
              canManageTeam={['owner', 'admin'].includes(activeSpace.role ?? user?.role ?? 'viewer')}
              onBusyChange={setWorkOsBusy}
              requestedTaskHeadId={assistantWorkTarget}
              onTaskRequestOpened={() => setAssistantWorkTarget(null)}
              onOpenSessions={() => setAppMode('session')}
              onOpenSession={(sessionId) => { setAppMode('session'); openSession(sessionId, 'thread'); }}
            />
          </Suspense>
        ) : (
          <WorkbenchShell
            tasks={tasks}
            selectedTaskId={selectedTaskId}
            taskDetail={taskDetail}
            locale={locale}
            onSelectTask={(taskId) => {
              void openTask(taskId).catch(() => setNotice('任务详情同步失败，稍后重试'));
            }}
            onReviewTask={(action, note) => {
              void handleTaskReview(action, note).catch(() => setNotice('任务状态更新失败，稍后重试'));
            }}
          />
        )
      ) : (
      <section className={`workspace mobile-pane-${mobilePane}`}>
        <aside
          className="session-list"
          aria-label={text.mobileSessions}
          ref={sessionListRef}
          onScroll={handleSessionListScroll}
        >
          <div className="section-heading">
            <h1>
              {sessionArchiveView === 'archived' ? text.archivedSessions : text.sessionInbox}
              <span className="session-count-inline">{pickLocale(locale, `${filteredSessions.length} 个`, `${filteredSessions.length}`)}</span>
            </h1>
          </div>
          <div className="session-view-tabs" role="group" aria-label={t(locale, 'sessionView')}>
            <button
              type="button"
              className={sessionArchiveView === 'active' ? 'selected' : ''}
              onClick={() => void switchSessionArchiveView('active')}
            >
              {text.activeTab}
            </button>
            <button
              type="button"
              className={sessionArchiveView === 'archived' ? 'selected' : ''}
              onClick={() => void switchSessionArchiveView('archived')}
            >
              {text.archivedTab}
            </button>
          </div>
          <label className="search-box">
            <Search size={15} />
            <input
              aria-label={text.searchLabel}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder={text.searchPlaceholder}
            />
            {query && (
              <button
                type="button"
                className="search-clear-button"
                aria-label={text.clearSearch}
                onClick={() => setQuery('')}
              >
                <X size={14} />
              </button>
            )}
          </label>
          <button
            type="button"
            className="session-filter-toggle"
            aria-label={pickLocale(locale, '筛选会话', 'Filter sessions')}
            aria-expanded={sessionFiltersOpen}
            onClick={() => setSessionFiltersOpen((open) => !open)}
          >
            <SlidersHorizontal size={15} />
            <span>{pickLocale(locale, '筛选会话', 'Filter sessions')}</span>
            <ChevronDown size={14} />
          </button>
          <div
            ref={sessionFilterDrawerRef}
            className={`session-filter-drawer ${sessionFiltersOpen ? 'is-open' : ''}`}
            data-open={sessionFiltersOpen}
          >
            {sessionFiltersOpen || postPaintRailHydrated ? (
              <>
            <div className="session-hierarchy-filter" role="group" aria-label={pickLocale(locale, '会话层级筛选', 'Session hierarchy', '會話層級篩選')}>
              {([
                ['primary', pickLocale(locale, '主会话', 'Primary', '主會話')],
                ['all', pickLocale(locale, '含子代理', 'Include Subagents', '含子代理')],
                ['subagent', pickLocale(locale, '仅子代理', 'Subagents Only', '僅子代理')],
              ] as const).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  className={sessionHierarchyFilter === id ? 'selected' : ''}
                  aria-pressed={sessionHierarchyFilter === id}
                  onClick={() => setSessionHierarchyFilter(id)}
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="provider-filter" aria-label={pickLocale(locale, 'Provider 筛选', 'Provider filters')}>
              {availableProviderFilters.map((filter) => (
                <button
                  key={filter.id}
                  type="button"
                  className={providerFilter === filter.id ? 'selected' : ''}
                  onClick={() => setProviderFilter(filter.id)}
                >
                  {filter.label}
                </button>
              ))}
            </div>
            <div className="sort-row">
              <span>{text.sortRecent}</span>
              <SlidersHorizontal size={15} />
            </div>
            {canOperate(user) && (
              <div className="session-bulk-toolbar" role="group" aria-label={t(locale, 'sessionBulkActions')}>
                {sessionSelectionMode ? (
                  <>
                    <button type="button" onClick={() => setAllVisibleSessionsSelected(true)}>
                      {t(locale, 'selectAllVisible')}
                    </button>
                    <button type="button" onClick={() => setAllVisibleSessionsSelected(false)}>
                      {t(locale, 'clearSelection')}
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleBatchArchiveSessions(sessionArchiveView !== 'archived')}
                      disabled={selectedVisibleSessionIds.length === 0}
                    >
                      {sessionArchiveView === 'archived' ? t(locale, 'restoreSelected') : t(locale, 'archiveSelected')}
                    </button>
                    <span className="session-bulk-count">
                      {t(locale, 'selectedCount', { count: String(selectedVisibleSessionIds.length) })}
                    </span>
                    <button
                      type="button"
                      className="session-bulk-cancel"
                      onClick={() => {
                        setSessionSelectionMode(false);
                        setSelectedSessionIds(new Set());
                      }}
                    >
                      {t(locale, 'cancelSelection')}
                    </button>
                  </>
                ) : (
                  <button type="button" onClick={() => setSessionSelectionMode(true)}>
                    {t(locale, 'selectSessions')}
                  </button>
                )}
              </div>
            )}
              </>
            ) : null}
          </div>
          {filteredSessions.length === 0 && (
            <p className="empty">{sessionArchiveView === 'archived' ? t(locale, 'noArchivedSessions') : t(locale, 'noSessions')}</p>
          )}
          {sessionVirtualWindow.virtualized && sessionVirtualWindow.topSpacerHeight > 0 && (
            <div
              className="session-list-virtual-spacer"
              data-testid="session-virtual-spacer-top"
              aria-hidden="true"
              style={{ height: `${sessionVirtualWindow.topSpacerHeight}px`, flexShrink: 0, pointerEvents: 'none' }}
            />
          )}
          {renderedSessions.map((session) => (
            <div
              key={session.session_id}
              data-session-id={session.session_id}
              ref={(node) => bindSessionRowShellRef(session.session_id, node)}
              className={`session-row-shell ${sessionSelectionMode ? 'selecting' : ''} ${revealedSessionActionId === session.session_id ? 'action-open' : ''}`}
              onPointerDown={(event) => handleSessionPointerDown(event, session.session_id)}
              onPointerUp={(event) => handleSessionPointerEnd(event, session.session_id)}
              onPointerCancel={() => {
                sessionSwipeStartRef.current = null;
              }}
            >
              {sessionSelectionMode && (
                <button
                  type="button"
                  className={`session-select-toggle ${selectedSessionIds.has(session.session_id) ? 'selected' : ''}`}
                  aria-label={t(locale, 'toggleSessionSelection', { title: sessionTitle(session) })}
                  aria-pressed={selectedSessionIds.has(session.session_id)}
                  onClick={() => toggleSessionSelection(session.session_id)}
                >
                  {selectedSessionIds.has(session.session_id) ? '✓' : ''}
                </button>
              )}
              <div className="session-row-swipe-frame">
                <button
                  type="button"
                  data-session-row-id={session.session_id}
                  className={`session-row ${session.session_id === selectedSession?.session_id ? 'selected' : ''}`}
                  onClick={() => handleSessionRowClick(session.session_id)}
                  onKeyDown={(event) => handleSessionRowKeyDown(event, session.session_id)}
                >
                  <span className={`status-dot ${statusClass(session.status)}`} />
                  <span className="session-row-body">
                    <span className="session-row-top">
                      <strong>{sessionTitle(session)}</strong>
                      <span className={`mini-state ${statusClass(session.status)}`}>{statusLabel(session.status, locale)}</span>
                    </span>
                    <span className="session-row-meta">
                      <span className="backend-mark">
                        <TerminalSquare size={14} />
                        {backendLabel(session.backend, providers)}
                      </span>
                      {session.session_role === 'subagent' ? (
                        <span className="subagent-role-chip">
                          ↳ {pickLocale(locale, '子代理', 'Subagent', '子代理')}
                          {session.subagent_role ? ` · ${session.subagent_role}` : ''}
                        </span>
                      ) : null}
                      {(subagentsByParentId.get(session.session_id)?.length ?? 0) > 0 ? (() => {
                        const children = subagentsByParentId.get(session.session_id) ?? [];
                        const runningCount = children.filter((child) => child.status === 'running').length;
                        return (
                          <span
                            className="subagent-count-pill"
                            onClick={() => setSubagentTopologyOpen(true)}
                          >
                            {pickLocale(
                              locale,
                              `↳ ${children.length} 个子代理${runningCount > 0 ? ` · ${runningCount} 运行中` : ''}`,
                              `↳ ${children.length} subagent${children.length > 1 ? 's' : ''}${runningCount > 0 ? ` · ${runningCount} running` : ''}`,
                              `↳ ${children.length} 個子代理${runningCount > 0 ? ` · ${runningCount} 執行中` : ''}`,
                            )}
                          </span>
                        );
                      })() : null}
                      <span>{session.project_name} / {session.namespace}</span>
                      <small>{formatRelative(session.last_activity_at, locale) || formatWhen(session.last_activity_at)}</small>
                    </span>
                    <span className="session-row-bottom">
                      <small>{agentOpsActivitySummary(session.activity_summary || session.last_message, session.status)}</small>
                    </span>
                  </span>
                </button>
                {canOperate(user) && (postPaintRailHydrated || revealedSessionActionId === session.session_id) && (
                  <button
                    type="button"
                    className="session-row-quick-action"
                    aria-label={sessionArchiveView === 'archived' ? t(locale, 'restoreSessionFromList') : t(locale, 'archiveSessionFromList')}
                    aria-hidden={revealedSessionActionId === session.session_id ? undefined : true}
                    tabIndex={revealedSessionActionId === session.session_id ? 0 : -1}
                    title={sessionArchiveView === 'archived' ? t(locale, 'restoreSessionFromList') : t(locale, 'archiveSessionFromList')}
                    onClick={(event) => {
                      event.stopPropagation();
                      setRevealedSessionActionId(null);
                      void archiveSessions([session.session_id], sessionArchiveView !== 'archived');
                    }}
                  >
                    {sessionArchiveView === 'archived' ? <RotateCcw size={16} /> : <Archive size={16} />}
                    <span>{sessionArchiveView === 'archived' ? t(locale, 'restore') : t(locale, 'archive')}</span>
                  </button>
                )}
              </div>
            </div>
          ))}
          {sessionVirtualWindow.virtualized && sessionVirtualWindow.bottomSpacerHeight > 0 && (
            <div
              className="session-list-virtual-spacer"
              data-testid="session-virtual-spacer-bottom"
              aria-hidden="true"
              style={{ height: `${sessionVirtualWindow.bottomSpacerHeight}px`, flexShrink: 0, pointerEvents: 'none' }}
            />
          )}
        </aside>

        <section className={threadPaneClassName}>
          {selectedSession ? (
            <>
              <div className="thread-head">
                <div>
                  <p>{backendLabel(selectedSession.backend, providers)} · {selectedSession.namespace}</p>
                  <h2>{sessionTitle(selectedSession)}</h2>
                  <small>{agentOpsTaskSummary(selectedSession)}</small>
                  <button
                    type="button"
                    className={`thread-status-strip ${statusDetailsOpen ? 'expanded' : ''}`}
                    aria-label={pickLocale(locale, statusDetailsOpen ? '收起会话状态' : '展开会话状态', statusDetailsOpen ? 'Collapse session status' : 'Expand session status')}
                    aria-expanded={statusDetailsOpen}
                    onClick={() => setStatusDetailsOpen((open) => !open)}
                  >
                    <span className={`state-pill ${statusClass(selectedSession.status)}`}>
                      {statusLabel(selectedSession.status, locale)}
                    </span>
                    <span>{backendLabel(selectedSession.backend, providers)}</span>
                    <span>{selectedSession.worker_id}</span>
                    <span>{sandboxSummary(selectedSession, locale)}</span>
                    <span>{formatWhen(selectedSession.last_activity_at) || selectedSession.project_name}</span>
                    <ChevronDown className="thread-status-expander" size={14} />
                  </button>
                </div>
                <div className={`thread-head-actions ${mobileSessionActionsOpen ? 'menu-open' : ''}`}>
                  <button
                    type="button"
                    className="icon-button mobile-control-shortcut"
                    onClick={() => navigateMobilePane('controls')}
                  >
                    <SlidersHorizontal size={16} />
                    {pickLocale(locale, '控制', 'Controls')}
                  </button>
                  <button
                    type="button"
                    className="icon-button desktop-session-action"
                    onClick={() => void handleCancelCurrentJob()}
                    disabled={!selectedCancelableJob || !canOperate(user)}
                  >
                    <Square size={16} />
                    {pickLocale(locale, '停止当前任务', 'Stop Current Task')}
                  </button>
                  <button
                    type="button"
                    className="icon-button desktop-session-action"
                    onClick={openForkSession}
                    disabled={!canOperate(user)}
                  >
                    <GitFork size={16} />
                    Fork
                  </button>
                  <button type="button" className="icon-button desktop-session-action" onClick={() => setSessionHandoffOpen(true)} disabled={!canOperate(user)}>
                    <GitFork size={16} />{pickLocale(locale, '接续 / 审查', 'Continue / Review')}
                  </button>
                  {selectedSession.worker_id && !isInferenceOnlyWorker(workers.find((worker) => worker.worker_id === selectedSession.worker_id)) ? (
                    <button
                      type="button"
                      className="icon-button desktop-session-action"
                      onClick={() => openRemoteAssist({
                        workerId: selectedSession.worker_id,
                        linkedSessionId: selectedSession.session_id,
                        linkedSessionTitle: sessionTitle(selectedSession),
                      })}
                      disabled={!canOperate(user)}
                    >
                      <MonitorUp size={16} />{pickLocale(locale, '远程协助', 'Remote Assist', '遠端協助')}
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="icon-button desktop-session-action"
                    aria-label={sessionArchiveView === 'archived' ? t(locale, 'restoreSession') : t(locale, 'archiveSession')}
                    title={sessionArchiveView === 'archived' ? t(locale, 'restoreSession') : t(locale, 'archiveSession')}
                    onClick={() => void handleArchiveSession(sessionArchiveView !== 'archived')}
                    disabled={!canOperate(user)}
                  >
                    {sessionArchiveView === 'archived' ? <RotateCcw size={16} /> : <Archive size={16} />}
                    {sessionArchiveView === 'archived' ? t(locale, 'restore') : t(locale, 'archive')}
                  </button>
                  <div className="mobile-session-menu">
                    <button
                      type="button"
                      className="icon-button mobile-session-menu-button"
                      aria-label="更多会话操作"
                      aria-expanded={mobileSessionActionsOpen}
                      onClick={() => setMobileSessionActionsOpen((open) => !open)}
                    >
                      <MoreHorizontal size={17} />
                    </button>
                    {mobileSessionActionsOpen && (
                      <div className="mobile-session-menu-popover" role="menu" aria-label="更多会话操作">
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setMobileSessionActionsOpen(false);
                            void handleCancelCurrentJob();
                          }}
                          disabled={!selectedCancelableJob || !canOperate(user)}
                        >
                          <Square size={16} />
                          {pickLocale(locale, '停止当前任务', 'Stop Current Task')}
                        </button>
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setMobileSessionActionsOpen(false);
                            openForkSession();
                          }}
                          disabled={!canOperate(user)}
                        >
                          <GitFork size={16} />
                          Fork
                        </button>
                        <button type="button" role="menuitem" onClick={() => { setMobileSessionActionsOpen(false); setSessionHandoffOpen(true); }} disabled={!canOperate(user)}>
                          <GitFork size={16} />{pickLocale(locale, '接续 / 审查', 'Continue / Review')}
                        </button>
                        {selectedSession.worker_id && !isInferenceOnlyWorker(workers.find((worker) => worker.worker_id === selectedSession.worker_id)) ? (
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => openRemoteAssist({
                              workerId: selectedSession.worker_id,
                              linkedSessionId: selectedSession.session_id,
                              linkedSessionTitle: sessionTitle(selectedSession),
                            })}
                            disabled={!canOperate(user)}
                          >
                            <MonitorUp size={16} />{pickLocale(locale, '远程协助', 'Remote Assist', '遠端協助')}
                          </button>
                        ) : null}
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setMobileSessionActionsOpen(false);
                            void handleArchiveSession(sessionArchiveView !== 'archived');
                          }}
                          disabled={!canOperate(user)}
                        >
                          {sessionArchiveView === 'archived' ? <RotateCcw size={16} /> : <Archive size={16} />}
                          {sessionArchiveView === 'archived' ? t(locale, 'restore') : t(locale, 'archive')}
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              </div>

              {!isSubagentSession && selectedChildSubagents.length > 0 ? (
                <section
                  className="subagent-topology-strip subagent-execution-tree"
                  aria-label={pickLocale(locale, '子代理协同', 'Subagent collaboration', '子代理協同')}
                >
                  <div className="subagent-topology-head">
                    <button
                      type="button"
                      className="subagent-topology-toggle"
                      aria-expanded={subagentTopologyOpen}
                      onClick={() => setSubagentTopologyOpen((open) => !open)}
                    >
                      <GitFork size={14} aria-hidden="true" />
                      <strong>
                        {pickLocale(
                          locale,
                          `子代理协同 (${selectedChildSubagents.length})`,
                          `Subagent Collaboration (${selectedChildSubagents.length})`,
                          `子代理協同 (${selectedChildSubagents.length})`,
                        )}
                      </strong>
                      <span className="subagent-tree-badge">
                        {pickLocale(locale, '执行树', 'Execution Tree', '執行樹')}
                      </span>
                      <ChevronDown
                        size={14}
                        className={subagentTopologyOpen ? 'is-open' : ''}
                        aria-hidden="true"
                      />
                    </button>
                  </div>
                  {subagentTopologyOpen ? (
                    <div className="subagent-tree-list" role="list">
                      {selectedChildSubagents.map((child) => {
                        const childApproved = hasActiveSubagentBubbleGrant(child);
                        const summaryText = (child.activity_summary || child.last_message || '').trim();
                        const activityLabel = formatRelative(child.last_activity_at ?? child.updated_at, locale);
                        return (
                          <div key={child.session_id} className="subagent-tree-node" role="listitem">
                            <button
                              type="button"
                              className="subagent-tree-main"
                              onClick={() => openSession(child.session_id, 'thread')}
                            >
                              <div className="subagent-tree-row-top">
                                <span className="subagent-tree-branch" aria-hidden="true">↳</span>
                                <span className="subagent-chip-role">[{child.subagent_role || 'subagent'}]</span>
                                <span className={`subagent-status-pill ${statusClass(child.status)}`}>
                                  <span className={`status-dot ${statusClass(child.status)}`} />
                                  {statusLabel(child.status, locale)}
                                </span>
                                <span className="subagent-chip-title">{sessionTitle(child)}</span>
                                <small className="subagent-tree-time">{activityLabel}</small>
                              </div>
                              {summaryText ? (
                                <p className="subagent-tree-summary">{summaryText}</p>
                              ) : null}
                            </button>
                            <div className="subagent-tree-actions">
                              <button
                                type="button"
                                className="subagent-tree-view-btn"
                                onClick={() => openSession(child.session_id, 'thread')}
                              >
                                {pickLocale(locale, '进入查看', 'Inspect', '進入查看')}
                              </button>
                              {canOperate(user) ? (
                                <button
                                  type="button"
                                  className={`subagent-tree-approve-btn ${childApproved ? 'is-approved' : ''}`}
                                  disabled={approvingSubagentId === child.session_id}
                                  onClick={() =>
                                    void handleApproveSubagentSingleTurn(selectedSession.session_id, child.session_id)
                                  }
                                >
                                  {approvingSubagentId === child.session_id
                                    ? pickLocale(locale, '批准中…', 'Approving…', '批准中…')
                                    : childApproved
                                      ? pickLocale(locale, '已批准单次', 'Approved (1 turn)', '已批准單次')
                                      : pickLocale(locale, '批准单次执行', 'Approve Single Turn', '批准單次執行')}
                                </button>
                              ) : null}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  ) : null}
                </section>
              ) : null}

              {isSubagentSession ? (
                <section
                  className="subagent-authority-banner"
                  aria-label={pickLocale(locale, '子代理权限提示', 'Subagent authority notice', '子代理權限提示')}
                >
                  <div className="subagent-authority-copy">
                    <div className="subagent-authority-badges">
                      <span className="subagent-authority-pill">
                        <Shield size={13} aria-hidden="true" />
                        {pickLocale(locale, '子代理 · 受限权限', 'Subagent · Restricted Authority', '子代理 · 受限權限')}
                      </span>
                      <span className="subagent-authority-role">
                        {selectedSession.subagent_role || 'subagent'}
                      </span>
                      {isSubagentBubbleUnlocked ? (
                        <span className="subagent-bubble-pill">
                          {pickLocale(locale, '已获主会话单次授权', 'Primary Single-Turn Approved', '已獲主會話單次授權')}
                        </span>
                      ) : null}
                    </div>
                    <p>
                      {pickLocale(
                        locale,
                        '该子代理归属于主会话，工作区、沙箱与密钥权限受主会话严格约束，不会独立推送打扰通知。',
                        'This subagent belongs to a primary session. Its workspace, sandbox, and secret permissions are strictly bounded by the primary session, and it never pushes independent notifications.',
                        '該子代理歸屬於主會話，工作區、沙箱與金鑰權限受主會話嚴格約束，不會獨立推送打擾通知。',
                      )}
                    </p>
                  </div>
                  <div className="subagent-authority-actions">
                    {selectedSession.parent_session_id ? (
                      <button
                        type="button"
                        className="subagent-primary-btn"
                        onClick={() => {
                          if (selectedSession.parent_session_id) {
                            openSession(selectedSession.parent_session_id, 'thread');
                          }
                        }}
                      >
                        <ArrowLeft size={14} aria-hidden="true" />
                        {pickLocale(locale, '返回主会话', 'Back to Primary Session', '返回主會話')}
                      </button>
                    ) : null}
                    {selectedSession.parent_session_id && canOperate(user) ? (
                      <button
                        type="button"
                        className={`subagent-bubble-btn ${isSubagentBubbleUnlocked ? 'is-approved' : ''}`}
                        disabled={approvingSubagentId === selectedSession.session_id}
                        onClick={() => {
                          if (selectedSession.parent_session_id) {
                            void handleApproveSubagentSingleTurn(
                              selectedSession.parent_session_id,
                              selectedSession.session_id,
                              { focusComposer: true },
                            );
                          }
                        }}
                      >
                        {approvingSubagentId === selectedSession.session_id
                          ? pickLocale(locale, '正在请求授权…', 'Approving…', '正在請求授權…')
                          : isSubagentBubbleUnlocked
                            ? pickLocale(locale, '已批准本轮执行', 'Single Turn Unlocked', '已批准本輪執行')
                            : pickLocale(locale, '由主会话批准单次执行', 'Approve Single Turn via Primary', '由主會話批准單次執行')}
                      </button>
                    ) : null}
                    {canOperate(user) ? (
                      <button
                        type="button"
                        className={`subagent-override-btn ${subagentOverrideUnlocked ? 'is-unlocked' : ''}`}
                        aria-pressed={subagentOverrideUnlocked}
                        onClick={() => setSubagentOverrideUnlocked((unlocked) => !unlocked)}
                      >
                        {subagentOverrideUnlocked
                          ? pickLocale(locale, '收起直接介入', 'Lock Direct Intervention', '收起直接介入')
                          : pickLocale(locale, '直接介入子代理', 'Intervene in Subagent', '直接介入子代理')}
                      </button>
                    ) : null}
                  </div>
                </section>
              ) : null}

              <section className="message-block" aria-label="Transcript" ref={transcriptRef} onScroll={handleTranscriptScroll}>
                {selectedPermissions.length > 0 && (
                  <section className="permission-stack thread-interactions" aria-label="当前待处理交互">
                    {selectedPermissions.map((permission) => (
                      <PendingInteractionCard
                        key={permission.permission_id}
                        permission={permission}
                        onPermission={handlePermission}
                      />
                    ))}
                  </section>
                )}

                <div className="timeline-tabs" aria-label="Timeline filters">
                  <span className="timeline-order">最新在下</span>
                  {timelineFilters.map((filter) => (
                    <button
                      key={filter.id}
                      type="button"
                      className={timelineFilter === filter.id ? 'selected' : ''}
                      onClick={() => setTimelineFilter(filter.id)}
                    >
                      {filter.label}
                      <span>{filter.count}</span>
                    </button>
                  ))}
                </div>

                {timelineHasOlder[selectedSession.session_id] && (
                  <button
                    type="button"
                    className="load-older-button"
                    onClick={handleLoadOlderTimeline}
                    disabled={loadingOlder}
                  >
                    {loadingOlder ? '加载中…' : '加载更早历史'}
                  </button>
                )}

                {renderedVisibleTimeline.length > 0 ? (
                  renderedVisibleTimeline.map((message, messageIdx) => {
                    const requestQuestions = requestUserInputTimelineQuestions(message);
                    const requestPermission = matchingRequestUserInputPermission(selectedPermissions, requestQuestions);
                    const attachments = timelineItemAttachments(message);
                    const isOffscreenOlder = messageIdx < renderedVisibleTimeline.length - 16;
                    return (
                      <article
                        className={`message-line item-${message.item_type}`}
                        key={`${message.seq}-${message.item_type}`}
                        style={isOffscreenOlder ? OFFSCREEN_TIMELINE_ARTICLE_STYLE : undefined}
                      >
                        <div className="message-avatar">
                          {message.item_type === 'user_message' ? (
                            <svg aria-hidden="true" width={15} height={15} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2" /><circle cx="9" cy="7" r="4" /><path d="M22 21v-2a4 4 0 0 0-3-3.87" /><path d="M16 3.13a4 4 0 0 1 0 7.75" /></svg>
                          ) : message.item_type === 'tool_call' ? (
                            <svg aria-hidden="true" width={15} height={15} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"><path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2" /></svg>
                          ) : (
                            <svg aria-hidden="true" width={15} height={15} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round"><path d="m7 11 2-2-2-2" /><path d="M11 13h4" /><rect width="18" height="18" x="3" y="3" rx="2" ry="2" /></svg>
                          )}
                        </div>
                        <div>
                          <strong>
                            {requestQuestions.length > 0 ? '选择请求' : timelineLabel(message)}
                            <small>{formatWhen(message.created_at)}</small>
                          </strong>
                          {requestQuestions.length > 0 ? (
                            <details className="timeline-detail request-input-detail" open>
                              <summary>{requestUserInputSummary(requestQuestions)}</summary>
                              <RequestUserInputTimeline
                                questions={requestQuestions}
                                permission={requestPermission}
                                onPermission={handlePermission}
                              />
                            </details>
                          ) : message.item_type === 'tool_call' || message.item_type === 'error' ? (
                            <details className="timeline-detail">
                              <summary>
                                {message.item_type === 'error'
                                  ? failureSummary(message.text)
                                  : compactText(message.tool_name || message.text, 90) || '工具调用'}
                              </summary>
                              <TimelineText text={message.text} deferActions={!postPaintRailHydrated} onOpenWorkspaceFile={stableOpenWorkspaceFileLink} />
                            </details>
                          ) : (
                            <>
                              <TimelineText
                                text={message.text}
                                allowRenderPreview={message.item_type === 'assistant_message'}
                                deferActions={!postPaintRailHydrated}
                                onOpenWorkspaceFile={stableOpenWorkspaceFileLink}
                                messageSeq={message.item_type === 'assistant_message' && message.text && message.seq > 0 ? message.seq : undefined}
                                onReadMessage={message.item_type === 'assistant_message' && message.text && message.seq > 0 ? stableReadMessageWithAssistant : undefined}
                              />
                              {attachments.length > 0 && (
                                <div className="timeline-attachments" aria-label="消息附件">
                                  {attachments.map((attachment, index) => (
                                    <span className="timeline-attachment-chip" key={`${attachment.filename}-${index}`}>
                                      {attachment.content_type.startsWith('image/') ? (
                                        <ImageIcon size={13} />
                                      ) : (
                                        <FileText size={13} />
                                      )}
                                      <span>{attachment.filename}</span>
                                    </span>
                                  ))}
                                </div>
                              )}
                            </>
                          )}
                        </div>
                      </article>
                    );
                  })
                ) : (
                  <p className="empty">{selectedSession.last_message || selectedSession.activity_summary || '当前空闲'}</p>
                )}

              </section>
              {showScrollToBottom && (
                <button
                  type="button"
                  className="scroll-to-bottom-button"
                  aria-label="滚动到最新消息"
                  title="滚动到最新消息"
                  onClick={() => scrollTranscriptToBottom()}
                >
                  <ArrowDown size={16} />
                </button>
              )}

              {!postPaintRailHydrated ? (
                <form className="reply-box is-compact" onSubmit={(event) => event.preventDefault()}>
                  <label className="reply-title" htmlFor="reply">{pickLocale(locale, '回复当前会话', 'Reply to this session')}</label>
                  <textarea
                    id="reply"
                    aria-label={pickLocale(locale, '回复当前会话', 'Reply to this session')}
                    defaultValue=""
                    rows={2}
                    placeholder="输入你的消息..."
                    disabled={!canReply || isSubagentLocked}
                  />
                </form>
              ) : (
                <ReplyComposer
                  ref={replyComposerRef}
                  sessionId={selectedSession.session_id}
                  selectedSession={selectedSession}
                  selectedProvider={selectedProvider}
                  activeSpaceId={activeSpace?.space_id ?? null}
                  latestCommandJobId={latestCommandJob?.job_id ?? null}
                  locale={locale}
                  csrfToken={csrfToken}
                  voiceLanguage={settings.preferences.voice_language || 'zh-CN'}
                  voiceInputMode={voiceInputMode}
                  onVoiceInputModeChange={setVoiceInputMode}
                  voiceInteractionMode={voiceInteractionMode}
                  onVoiceInteractionModeChange={setVoiceInteractionMode}
                  quickReplies={quickReplies}
                  replyMode={replyMode}
                  onReplyModeChange={setReplyMode}
                  replyModeLabelFn={replyModeLabel}
                  selectedFastModeState={selectedFastMode.state}
                  fastModeHintText={fastModeHint(locale, selectedFastMode)}
                  replyModeHintText={replyModeHint(replyMode, selectedSession, selectedProvider, locale)}
                  isFastModePending={isFastModePending}
                  onToggleFastMode={stableToggleFastMode}
                  canReply={canReply}
                  isSubagentLocked={isSubagentLocked}
                  replyBlockedReason={replyBlockedReason}
                  parentVisibleNotice={parentVisibleNotice}
                  parentNoticeSeq={noticeSeq}
                  onOpenStartSession={stableOpenStartSession}
                  onOpenForkSession={stableOpenForkSession}
                  onAttachmentsChange={handleComposerAttachmentsChange}
                  onSubmitVoiceAssistantTurn={stableSubmitVoiceAssistantTurn}
                  onSubmitReply={stableSubmitComposerReply}
                />
              )}
            </>
          ) : (
            <div className="empty-detail">Select a session.</div>
          )}
        </section>

        <aside className="ops-rail" aria-label="Controls" data-inspector-mode={inspectorMode}>
          <h2 className="rail-title">{text.controls}</h2>
          <div className="inspector-switch">
            <div className="inspector-tabs" role="tablist" aria-label={pickLocale(locale, '检查器视图', 'Inspector view')}>
              <button
                type="button"
                role="tab"
                aria-selected={inspectorMode === 'overview'}
                className={inspectorMode === 'overview' ? 'selected' : ''}
                onClick={() => setInspectorMode('overview')}
              >
                {pickLocale(locale, '概览', 'Overview')}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={inspectorMode === 'controls'}
                className={inspectorMode === 'controls' ? 'selected' : ''}
                onClick={() => setInspectorMode('controls')}
              >
                {pickLocale(locale, '控制', 'Controls')}
              </button>
            </div>
            <button
              type="button"
              className="inspector-files-button"
              onClick={navigateRemoteWorkspace}
              aria-label={pickLocale(locale, '打开工作区', 'Open workspace')}
              title={pickLocale(locale, '打开工作区', 'Open workspace')}
            >
              <Folder size={16} />
            </button>
          </div>
          {selectedSession && !postPaintRailHydrated ? (
            <section className="inspector-overview" aria-label={pickLocale(locale, '当前会话概览', 'Current session overview')}>
              <span className={`state-pill ${statusClass(selectedSession.status)}`}>
                {statusLabel(selectedSession.status, locale)}
              </span>
              <div>
                <strong>{agentOpsTaskHeadline(selectedSession)}</strong>
                <p>{agentOpsTaskSummary(selectedSession)}</p>
              </div>
            </section>
          ) : null}
          {postPaintRailHydrated ? (
            <>
          <Panel title={text.preferences} icon={<Smartphone size={16} />} defaultOpen={false}>
            <PreferencesEditor
              themePreference={themePreference}
              locale={locale}
              preferences={settings.preferences}
              options={settings.options}
              onSave={handleVoicePreferenceChange}
              onLocaleChange={handleLocaleChange}
              onThemeModeChange={handleThemeModeChange}
            />
          </Panel>
          {canAdmin(user) && (
            <Panel title={text.workerRuntime} icon={<Cpu size={16} />} defaultOpen={false}>
              <WorkerRuntimeDefaultsEditor
                locale={locale}
                runtime={settings.worker_runtime_defaults}
                onSave={handleWorkerRuntimeDefaultsChange}
              />
            </Panel>
          )}
          {selectedSession && (
            <>
              <section className="inspector-overview" aria-label={pickLocale(locale, '当前会话概览', 'Current session overview')}>
                <span className={`state-pill ${statusClass(selectedSession.status)}`}>
                  {statusLabel(selectedSession.status, locale)}
                </span>
                <div>
                  <strong>{agentOpsTaskHeadline(selectedSession)}</strong>
                  <p>{agentOpsTaskSummary(selectedSession)}</p>
                </div>
              </section>

              <Panel title={pickLocale(locale, '本机恢复', 'Local Resume')} icon={<TerminalSquare size={16} />} defaultOpen={false}>
                <div className="local-resume-panel">
                  <p>{localResumeHint(selectedSession)}</p>
                  {localResumeCommand(selectedSession) ? <code>{localResumeCommand(selectedSession)}</code> : null}
                  <small>{localResumeDetail(selectedSession)}</small>
                </div>
              </Panel>

              {selectedWorker && canAdmin(user) && (
                <Panel title={pickLocale(locale, 'Worker 运行参数', 'Worker Runtime')} icon={<Cpu size={16} />} defaultOpen={false}>
                  <form className="editor-panel" onSubmit={handleWorkerRuntimeSettings}>
                    <div className="control-summary">
                      <span>
                        <Cpu size={15} />
                        {selectedWorker.worker_id} · {selectedWorker.machine_name}
                      </span>
                      <small>{selectedWorker.os} · {statusLabel(selectedWorker.status, locale)}</small>
                    </div>
                    <div className="control-fields">
                      <label>
                        {t(locale, 'maxConcurrentJobs')}
                        <input
                          aria-label={pickLocale(locale, 'Worker 最大并发', 'Worker max concurrent jobs')}
                          type="number"
                          min={1}
                          max={32}
                          value={workerRuntimeDraft.max_concurrent_jobs}
                          onChange={(event) =>
                            updateWorkerRuntimeDraft((current) => ({
                              ...current,
                              max_concurrent_jobs: event.target.value,
                            }))
                          }
                          disabled={!canAdmin(user)}
                        />
                      </label>
                      <label>
                        {pickLocale(locale, 'Job 轮询秒数', 'Job Poll Interval (s)')}
                        <input
                          aria-label={pickLocale(locale, 'Worker job 轮询秒数', 'Worker job poll interval')}
                          type="number"
                          min={1}
                          max={300}
                          value={workerRuntimeDraft.job_poll_interval_seconds}
                          onChange={(event) =>
                            updateWorkerRuntimeDraft((current) => ({
                              ...current,
                              job_poll_interval_seconds: event.target.value,
                            }))
                          }
                          disabled={!canAdmin(user)}
                        />
                      </label>
                      <label>
                        {pickLocale(locale, '心跳秒数', 'Heartbeat Interval (s)')}
                        <input
                          aria-label={pickLocale(locale, 'Worker 心跳秒数', 'Worker heartbeat interval')}
                          type="number"
                          min={1}
                          max={300}
                          value={workerRuntimeDraft.heartbeat_interval_seconds}
                          onChange={(event) =>
                            updateWorkerRuntimeDraft((current) => ({
                              ...current,
                              heartbeat_interval_seconds: event.target.value,
                            }))
                          }
                          disabled={!canAdmin(user)}
                        />
                      </label>
                    </div>
                    <button type="submit" disabled={!canAdmin(user)}>
                      <Check size={16} />
                      {pickLocale(locale, '保存 Worker 参数', 'Save Worker Runtime')}
                    </button>
                  </form>
                </Panel>
              )}

              <Panel title={pickLocale(locale, '模型与工具', 'Models & Tools')} icon={<Bot size={16} />} defaultOpen={false}>
                <form className="editor-panel" onSubmit={handleControls}>
                  <div className="control-summary">
                    <span>
                      <Shield size={15} />
                      {pickLocale(locale, '当前权限：', 'Current permission: ')}{sandboxSummary(selectedSession, locale)}
                    </span>
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={handleApplyFullAccessControls}
                      disabled={!canOperate(user)}
                    >
                      {pickLocale(locale, '应用全权限', 'Apply Full Access')}
                    </button>
                  </div>
                  {selectedSession?.backend.toLowerCase() === 'codex' && (
                    <div className="control-summary">
                      <span>
                        <Activity size={15} />
                        {pickLocale(locale, '原生 /fast：', 'Native /fast: ')}
                        {fastModeLabel(locale, selectedFastMode)}
                      </span>
                      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                        <button
                          type="button"
                          className="secondary-action"
                          onClick={() => void refreshSelectedSessionFastMode({ force: true })}
                          disabled={!canOperate(user) || isFastModePending}
                        >
                          {pickLocale(locale, '同步快速状态', 'Sync Fast State')}
                        </button>
                        <button
                          type="button"
                          className="secondary-action"
                          onClick={() => void handleToggleFastMode(selectedFastMode.state !== 'enabled')}
                          disabled={!canOperate(user) || isFastModePending}
                        >
                          {selectedFastMode.state === 'enabled'
                            ? pickLocale(locale, '关闭快速', 'Disable Fast')
                            : pickLocale(locale, '开启快速', 'Enable Fast')}
                        </button>
                      </div>
                    </div>
                  )}
                  {(() => {
                    const controlCaps = providerControlCapabilities(selectedSession.backend, selectedProvider);
                    return (
                      <div className="control-fields">
                        {controlCaps.model ? (
                          <label>
                            {pickLocale(locale, '模型', 'Model')}
                            <select
                              aria-label={pickLocale(locale, '模型', 'Model')}
                              value={controlsDraft.model}
                              onChange={(event) => updateControlsDraft((current) => ({ ...current, model: event.target.value }))}
                              disabled={!canOperate(user)}
                            >
                              <option value="">default</option>
                              {controlsDraft.model &&
                                !selectedProvider?.models?.some((model) => model.id === controlsDraft.model) && (
                                  <option value={controlsDraft.model}>{controlsDraft.model}</option>
                                )}
                              {selectedProvider?.models?.map((model) => (
                                <option value={model.id} key={model.id}>
                                  {model.label ?? model.id}
                                </option>
                              ))}
                            </select>
                          </label>
                        ) : null}
                        {controlCaps.sandbox_mode ? (
                          <label>
                            {pickLocale(locale, '沙箱', 'Sandbox')}
                            <select
                              aria-label={pickLocale(locale, '沙箱', 'Sandbox')}
                              value={controlsDraft.sandbox_mode}
                              onChange={(event) => updateControlsDraft((current) => ({ ...current, sandbox_mode: event.target.value }))}
                              disabled={!canOperate(user)}
                            >
                              <option value="">default</option>
                              {modeOptions(selectedProvider, 'sandbox_mode', [
                                'read-only',
                                'workspace-write',
                                'danger-full-access',
                              ]).map((value) => (
                                <option value={value} key={value}>
                                  {value}
                                </option>
                              ))}
                            </select>
                          </label>
                        ) : null}
                        {controlCaps.approval_mode ? (
                          <label>
                            {pickLocale(locale, '审批', 'Approval')}
                            <select
                              aria-label={pickLocale(locale, '审批', 'Approval')}
                              value={controlsDraft.approval_mode}
                              onChange={(event) => updateControlsDraft((current) => ({ ...current, approval_mode: event.target.value }))}
                              disabled={!canOperate(user)}
                            >
                              <option value="">default</option>
                              {modeOptions(selectedProvider, 'approval_mode', ['never', 'on-request', 'on-failure', 'untrusted']).map(
                                (value) => (
                                  <option value={value} key={value}>
                                    {value}
                                  </option>
                                ),
                              )}
                            </select>
                          </label>
                        ) : null}
                        {controlCaps.permission_mode ? (
                          <label>
                            {pickLocale(locale, '权限策略', 'Permission Policy')}
                            <select
                              aria-label={pickLocale(locale, '权限策略', 'Permission Policy')}
                              value={controlsDraft.permission_mode}
                              onChange={(event) => updateControlsDraft((current) => ({ ...current, permission_mode: event.target.value }))}
                              disabled={!canOperate(user)}
                            >
                              <option value="">default</option>
                              {modeOptions(selectedProvider, 'permission_mode', [
                                'default',
                                'auto',
                                'plan',
                                'dontAsk',
                                'bypassPermissions',
                              ]).map((value) => (
                                <option value={value} key={value}>
                                  {value}
                                </option>
                              ))}
                            </select>
                          </label>
                        ) : null}
                        {controlCaps.interaction_bridge ? (
                          <label>
                            {pickLocale(locale, '交互桥', 'Interaction Bridge')}
                            <select
                              aria-label={pickLocale(locale, '交互桥', 'Interaction Bridge')}
                              value={controlsDraft.interaction_bridge}
                              onChange={(event) => updateControlsDraft((current) => ({ ...current, interaction_bridge: event.target.value }))}
                              disabled={!canOperate(user)}
                            >
                              <option value="">default</option>
                              {modeOptions(selectedProvider, 'interaction_bridge', ['compatibility', 'tmux', 'psmux']).map((value) => (
                                <option value={value} key={value}>
                                  {value}
                                </option>
                              ))}
                            </select>
                          </label>
                        ) : null}
                        {controlCaps.effort ? (
                          <label>
                            {pickLocale(locale, '推理强度', 'Effort', '推理強度')}
                            <select
                              aria-label={pickLocale(locale, '推理强度', 'Effort', '推理強度')}
                              value={controlsDraft.effort}
                              onChange={(event) => updateControlsDraft((current) => ({ ...current, effort: event.target.value }))}
                              disabled={!canOperate(user)}
                            >
                              <option value="">default</option>
                              {modeOptions(selectedProvider, 'effort', ['low', 'medium', 'high']).map((value) => (
                                <option value={value} key={value}>
                                  {value}
                                </option>
                              ))}
                            </select>
                          </label>
                        ) : null}
                        {controlCaps.agent ? (
                          <label>
                            {pickLocale(locale, '执行器', 'Executor')}
                            <input
                              aria-label={pickLocale(locale, '执行器', 'Executor')}
                              value={controlsDraft.agent}
                              onChange={(event) => updateControlsDraft((current) => ({ ...current, agent: event.target.value }))}
                              placeholder="codex exec / kimi -p"
                              disabled={!canOperate(user)}
                            />
                          </label>
                        ) : null}
                        {controlCaps.thinking ? (
                          <label>
                            {pickLocale(locale, '思考', 'Thinking')}
                            <select
                              aria-label={pickLocale(locale, '思考', 'Thinking')}
                              value={controlsDraft.thinking}
                              onChange={(event) => updateControlsDraft((current) => ({ ...current, thinking: event.target.value }))}
                              disabled={!canOperate(user)}
                            >
                              <option value="">default</option>
                              <option value="true">on</option>
                              <option value="false">off</option>
                            </select>
                          </label>
                        ) : null}
                    <label>
                      {pickLocale(locale, 'Secret 环境', 'Secret Environment')}
                      <input
                        aria-label={pickLocale(locale, 'Secret 环境', 'Secret Environment')}
                        value={controlsDraft.secret_environment}
                        onChange={(event) => updateControlsDraft((current) => ({ ...current, secret_environment: event.target.value }))}
                        placeholder="default / test / prod"
                        disabled={!canOperate(user)}
                      />
                    </label>
                        <label>
                          {pickLocale(locale, 'Secret 命名空间', 'Secret Namespace')}
                          <input
                            aria-label={pickLocale(locale, 'Secret 命名空间', 'Secret Namespace')}
                            value={controlsDraft.secret_namespace}
                            onChange={(event) => updateControlsDraft((current) => ({ ...current, secret_namespace: event.target.value }))}
                            placeholder="default"
                            disabled={!canOperate(user)}
                          />
                        </label>
                      </div>
                    );
                  })()}
                  <label className="secret-ref-field">
                    {pickLocale(locale, 'Secret 引用', 'Secret References')}
                    <textarea
                      aria-label={pickLocale(locale, 'Secret 引用', 'Secret References')}
                      value={controlsDraft.secret_refs}
                      onChange={(event) => updateControlsDraft((current) => ({ ...current, secret_refs: event.target.value }))}
                      placeholder="OPENAI_API_KEY&#10;KIMI_API_KEY"
                      rows={3}
                      disabled={!canOperate(user)}
                    />
                  </label>
                  {providerControlCapabilities(selectedSession.backend, selectedProvider).yolo ? (
                    <label className="toggle-row">
                      <input
                        aria-label="Yolo"
                        type="checkbox"
                        checked={controlsDraft.yolo}
                        onChange={(event) => updateControlsDraft((current) => ({ ...current, yolo: event.target.checked }))}
                        disabled={!canOperate(user)}
                      />
                      {pickLocale(locale, '自动确认', 'Auto confirm')} <small>YOLO</small>
                    </label>
                  ) : null}
                  <button type="submit" disabled={!canOperate(user)}>
                    <Check size={16} />
                    {pickLocale(locale, '保存控制', 'Save Controls')}
                  </button>
                </form>
              </Panel>

              <Panel title={pickLocale(locale, '重命名', 'Rename')} icon={<Save size={16} />} defaultOpen={false}>
                <form className="editor-panel" onSubmit={handleRename}>
                  <label>
                    {pickLocale(locale, '会话标题', 'Session Title')}
                    <input
                      aria-label={pickLocale(locale, '会话标题', 'Session Title')}
                      name="custom_title"
                      value={titleDraft}
                      onChange={(event) => {
                        setTitleDraft(event.target.value);
                        setIsTitleDirty(true);
                      }}
                      disabled={!canOperate(user)}
                    />
                  </label>
                  <button type="submit" disabled={!canOperate(user)}>
                    <Check size={16} />
                    {pickLocale(locale, '保存标题', 'Save Title')}
                  </button>
                </form>
              </Panel>
            </>
          )}

          <Panel title={pickLocale(locale, 'Provider 状态', 'Provider Status')} icon={<TerminalSquare size={16} />} defaultOpen={false}>
            {providers.length > 0 ? (
              providers.map((provider) => (
                <div className="provider-row" key={`${provider.worker_id}-${provider.backend}`}>
                  <div>
                    <strong>{backendLabel(provider.backend, providers)}</strong>
                    <small>
                      {provider.worker_id} · {statusLabel(provider.status, locale)} · {provider.auth_status ?? 'unknown'}
                    </small>
                    <span className="provider-interaction">{providerInteractionSummary(provider, locale)}</span>
                  </div>
                  {canAdmin(user) && !provider.features?.open_connector && (
                    <div className="provider-actions">
                      <button type="button" onClick={() => handleProviderAuth(provider.worker_id, provider.backend, 'login')}>
                        {pickLocale(locale, '登录', 'Log in')}
                      </button>
                      <button type="button" onClick={() => handleProviderAuth(provider.worker_id, provider.backend, 'logout')}>
                        {backendLabel(provider.backend, providers)} {pickLocale(locale, '退出', 'Log out')}
                      </button>
                    </div>
                  )}
                </div>
              ))
            ) : (
              <p className="empty">{pickLocale(locale, '暂无 Provider 快照。', 'No provider snapshots.')}</p>
            )}
            <button
              type="button"
              className="secondary-action rail-open-agents-button"
              onClick={() => setOpenAgentModalOpen(true)}
            >
              <Plug size={14} aria-hidden="true" />
              {pickLocale(locale, '开放 Agent 接入 (AOAP)', 'Open Agent Connectors (AOAP)', '開放 Agent 接入 (AOAP)')}
            </button>
          </Panel>

          {canAdmin(user) && (
            <Panel title="Secrets" icon={<Lock size={16} />} defaultOpen={false}>
              <form className="secret-form" onSubmit={handleSecretSubmit}>
                <div className="control-fields">
                  <label>
                    {pickLocale(locale, 'Secret 名称', 'Secret Name')}
                    <input
                      aria-label={pickLocale(locale, 'Secret 名称', 'Secret Name')}
                      value={secretDraft.name}
                      onChange={(event) => setSecretDraft((current) => ({ ...current, name: event.target.value }))}
                      placeholder="OPENAI_API_KEY"
                    />
                  </label>
                  <label>
                    {pickLocale(locale, 'Secret 环境配置', 'Secret Environment')}
                    <input
                      aria-label={pickLocale(locale, 'Secret 环境配置', 'Secret Environment')}
                      value={secretDraft.environment}
                      onChange={(event) => setSecretDraft((current) => ({ ...current, environment: event.target.value }))}
                      placeholder="default / test / prod"
                    />
                  </label>
                  <label>
                    {pickLocale(locale, 'Secret 命名空间配置', 'Secret Namespace')}
                    <input
                      aria-label={pickLocale(locale, 'Secret 命名空间配置', 'Secret Namespace')}
                      value={secretDraft.namespace}
                      onChange={(event) => setSecretDraft((current) => ({ ...current, namespace: event.target.value }))}
                      placeholder="default"
                    />
                  </label>
                  <label>
                    {pickLocale(locale, 'Secret 值', 'Secret Value')}
                    <input
                      aria-label={pickLocale(locale, 'Secret 值', 'Secret Value')}
                      type="password"
                      value={secretDraft.value}
                      onChange={(event) => setSecretDraft((current) => ({ ...current, value: event.target.value }))}
                      placeholder="只保存，不显示"
                    />
                  </label>
                </div>
                <label className="secret-ref-field">
                  {pickLocale(locale, '描述', 'Description')}
                  <input
                    aria-label={pickLocale(locale, 'Secret 描述', 'Secret Description')}
                    value={secretDraft.description}
                    onChange={(event) => setSecretDraft((current) => ({ ...current, description: event.target.value }))}
                    placeholder="例如：prod OpenAI-compatible key"
                  />
                </label>
                <button type="submit">{pickLocale(locale, '保存 Secret', 'Save Secret')}</button>
              </form>
              <div className="secret-list" aria-label="Secrets list">
                {secrets.length === 0 && <p className="empty">{pickLocale(locale, '暂无 Secret。保存后在会话控制里引用名称。', 'No secrets yet. Save one, then reference its name in session controls.')}</p>}
                {secrets.slice(0, 8).map((secret) => (
                  <div className="secret-row" key={secret.secret_id}>
                    <strong>{secret.name}</strong>
                    <small>{secret.environment} · {secret.namespace}</small>
                    {secret.description && <span>{secret.description}</span>}
                  </div>
                ))}
              </div>
            </Panel>
          )}

          <Panel title={pickLocale(locale, '节点健康', 'Worker Health')} icon={<Activity size={16} />} defaultOpen={false}>
            {(selectedWorker ? [selectedWorker] : workers).map((worker) => (
              <div className="rail-row" key={worker.worker_id}>
                <span className={`status-dot ${statusClass(worker.status)}`} />
                <span>{worker.worker_id}</span>
                {canOperate(user) && !isInferenceOnlyWorker(worker) ? (
                  <button
                    type="button"
                    className="message-action-button"
                    disabled={worker.status === 'offline'}
                    aria-label={pickLocale(locale, `连接 ${worker.worker_id} 远端桌面`, `Remote Desktop: ${worker.worker_id}`, `連線 ${worker.worker_id} 遠端桌面`)}
                    onClick={() => openRemoteAssist({ workerId: worker.worker_id })}
                  >
                    <MonitorUp size={13} />
                    {pickLocale(locale, '远端桌面', 'Remote Desktop', '遠端桌面')}
                  </button>
                ) : null}
                <small>{statusLabel(worker.status, locale)}</small>
              </div>
            ))}
            {workers.length === 0 && <p className="empty">{pickLocale(locale, '暂无在线节点。', 'No online workers.')}</p>}
            {canAdmin(user) && (
              <button type="button" onClick={openWorkerInstall}>
                {t(locale, 'addWorker')}
              </button>
            )}
          </Panel>
          {selectedJobs.length > 0 && (
            <Panel title={pickLocale(locale, '当前作业', 'Current Jobs')} icon={<TerminalSquare size={16} />}>
              {selectedJobs.slice(0, 4).map((job) => {
                const hint = jobStatusHint(job);
                return (
                  <details className="job-row" key={job.job_id} open={job.status === 'running' || job.status === 'queued'}>
                    <summary>
                      <span className={`status-dot ${statusClass(job.status)}`} />
                      <span>{job.kind}</span>
                      <small>{statusLabel(job.status, locale)}</small>
                    </summary>
                    {hint && <p className="job-hint">{hint}</p>}
                    {job.error_text ? (
                      <p className="job-error">{failureSummary(job.error_text)}</p>
                    ) : job.result_text ? (
                      <p className="job-result">{jobResultSummary(job.result_text)}</p>
                    ) : (
                      <p className="empty">{pickLocale(locale, '等待 worker 处理。', 'Waiting for worker.')}</p>
                    )}
                    {(job.error_text || job.result_text) && (
                      <details className="raw-detail">
                        <summary>{pickLocale(locale, '原始输出', 'Raw Output')}</summary>
                        <code>{job.error_text || job.result_text}</code>
                      </details>
                    )}
                  </details>
                );
              })}
            </Panel>
          )}
          {schedules.length > 0 || canAdmin(user) ? (
          <Panel title={pickLocale(locale, '计划任务', 'Schedules')} icon={<CalendarClock size={16} />} defaultOpen={false}>
            {schedules.slice(0, 6).map((schedule) => (
              <div className="event-row" key={schedule.schedule_id}>
                <span>{schedule.name}</span>
                <small>{schedule.enabled ? 'enabled' : 'disabled'} · {schedule.job_kind}</small>
              </div>
            ))}
            {schedules.length === 0 && <p className="empty">{pickLocale(locale, '暂无计划任务。', 'No schedules.')}</p>}
            {canAdmin(user) && (
              <form className="schedule-form" onSubmit={handleCreateSchedule}>
                <input
                  aria-label="Schedule name"
                  value={scheduleDraft.name}
                  onChange={(event) => setScheduleDraft({ ...scheduleDraft, name: event.target.value })}
                />
                <select
                  aria-label="Schedule job kind"
                  value={scheduleDraft.job_kind}
                  onChange={(event) => setScheduleDraft({ ...scheduleDraft, job_kind: event.target.value })}
                >
                  <option value="health_check">health_check</option>
                  <option value="session_discovery">session_discovery</option>
                  <option value="observer">observer</option>
                  <option value="reflector">reflector</option>
                  <option value="memory_extract">memory_extract</option>
                </select>
                <input
                  aria-label="Schedule interval"
                  type="number"
                  min={30}
                  value={scheduleDraft.interval_seconds}
                  onChange={(event) =>
                    setScheduleDraft({ ...scheduleDraft, interval_seconds: Number(event.target.value) })
                  }
                />
                <select
                  aria-label="Schedule worker"
                  value={scheduleDraft.target_worker_id}
                  onChange={(event) => setScheduleDraft({ ...scheduleDraft, target_worker_id: event.target.value })}
                >
                  <option value="">any worker</option>
                  {workers.map((worker) => (
                    <option value={worker.worker_id} key={worker.worker_id}>
                      {worker.worker_id}
                    </option>
                  ))}
                </select>
                <button type="submit">{pickLocale(locale, '创建计划', 'Create Schedule')}</button>
              </form>
            )}
          </Panel>
          ) : null}
          {events.length > 0 && (
          <Panel title={pickLocale(locale, '审计事件', 'Audit Events')} icon={<Lock size={16} />} defaultOpen={false}>
            {events.slice(0, 6).map((event) => (
              <div className="event-row" key={event.event_id}>
                <span>{event.event_type}</span>
                <small>{event.actor_type}:{event.actor_id}</small>
              </div>
            ))}
          </Panel>
          )}
          {canAdmin(user) && (
            <button type="button" className="invite-button" onClick={openInviteDialog}>
              {pickLocale(locale, '邀请用户', 'Invite User')}
            </button>
          )}
            </>
          ) : null}
        </aside>

        {mobilePane === 'files' && (
        <MobileFilesPane
          session={selectedSession}
          workers={workers}
          workerId={fileWorkerId}
          workspaceRoot={fileWorkspaceRoot || selectedSession?.workspace_root || ''}
          workspaceView={fileWorkspaceView}
          jobs={fileJobs}
          attachments={composerAttachments}
          locale={locale}
          onWorkerChange={handleFileWorkerChange}
          onWorkspaceRootChange={handleFileWorkspaceRootChange}
          onWorkspaceViewChange={changeFileWorkspaceView}
          onWorkspaceBack={returnToFileExplorer}
          onCopyPath={(value) => void copyTextToClipboard(value, 'file path 已复制')}
          onCopyText={(value) => void copyTextToClipboard(value, '文件内容已复制')}
          onDownload={handleDownloadWorkspaceFile}
          onEdit={handleOpenFileEditor}
          onReadWithAssistant={openAssistant}
          onList={(path) => void handleFileList(path)}
          onRead={(path, capability) => void handleFileRead(path, undefined, capability)}
          onUpload={(path, file, overwrite) => handleFileUpload(path, file, overwrite)}
          onCreate={(path, text, overwrite) => handleFileCreate(path, text, overwrite)}
          onMkdir={(path) => handleFileMkdir(path)}
          onRename={(path, nextPath, expectedModifiedAt) => handleFileRename(path, nextPath, expectedModifiedAt)}
        />
        )}
        {mobilePane === 'workers' && (
          <MobileWorkersPane
            workers={workers}
            jobs={jobs}
            providers={providers}
            locale={locale}
            canAdmin={canAdmin(user)}
            onAddWorker={openWorkerInstall}
            canRemoteAssist={canOperate(user)}
            onOpenRemoteAssist={(targetWorkerId) => openRemoteAssist({ workerId: targetWorkerId })}
          />
        )}
        {mobilePane === 'me' && (
          <MobileMePane
            user={user}
            notificationPermission={notificationPermission}
            secrets={secrets}
            pendingCount={pendingPermissions.length}
            workers={workers}
            lastSyncedAt={lastSyncedAt}
            nativeVersion={nativeVersion}
            apkUpdates={apkUpdates}
            apkUrls={{ webview: apkDownloadUrl('webview'), native: apkDownloadUrl('native') }}
            locale={locale}
            preferences={settings.preferences}
            options={settings.options}
            workerRuntimeDefaults={settings.worker_runtime_defaults}
            themeMode={themePreference}
            canAdmin={canAdmin(user)}
            onLocaleChange={handleLocaleChange}
            onThemeModeChange={handleThemeModeChange}
            onVoicePreferenceChange={handleVoicePreferenceChange}
            onWorkerRuntimeDefaultsChange={handleWorkerRuntimeDefaultsChange}
            onNotificationSetup={() => void handleNotificationSetup()}
            onRestartNotificationGuard={handleRestartNotificationGuard}
            onCheckApkUpdate={() => void handleCheckApkUpdate()}
            onDownloadApk={handleDownloadApk}
            onCopyApkUrl={(channel) => void copyTextToClipboard(apkDownloadUrl(channel), 'APK 地址已复制')}
            onLogout={handleLogout}
          />
        )}
      </section>
      )}

      {taskComposerOpen && (
        <div className="dialog-backdrop task-composer-backdrop" role="presentation">
          <form
            className="launch-dialog task-composer"
            role="dialog"
            aria-modal="true"
            aria-label={pickLocale(locale, '新建任务', 'New task')}
            onSubmit={handleCreateTask}
          >
            <div className="dialog-head">
              <div>
                <p>Workbench</p>
                <h2>{pickLocale(locale, '新建任务', 'New task')}</h2>
              </div>
              <button
                type="button"
                className="icon-button"
                aria-label={pickLocale(locale, '关闭', 'Close')}
                onClick={() => setTaskComposerOpen(false)}
              >
                <X size={17} />
              </button>
            </div>
            <div className="task-template-picker" role="group" aria-label={pickLocale(locale, '任务模板', 'Task template')}>
              {TASK_TEMPLATES.map((template) => (
                <button
                  key={template.key}
                  type="button"
                  className={taskDraft.template_key === template.key ? 'selected' : ''}
                  aria-pressed={taskDraft.template_key === template.key}
                  onClick={() =>
                    setTaskDraft((current) => ({
                      ...current,
                      template_key: template.key,
                      authority_preset: template.authority,
                      success_criteria_markdown: pickLocale(locale, template.criteriaZh, template.criteriaEn),
                    }))
                  }
                >
                  {pickLocale(locale, template.labelZh, template.labelEn)}
                </button>
              ))}
            </div>
            <div className="task-composer-fields">
              <label className="task-field-wide">
                {pickLocale(locale, '任务标题', 'Task title')}
                <input
                  aria-label={pickLocale(locale, '任务标题', 'Task title')}
                  value={taskDraft.title}
                  placeholder={pickLocale(locale, '用一句话说明要完成的结果', 'Describe the outcome in one sentence')}
                  onChange={(event) => setTaskDraft((current) => ({ ...current, title: event.target.value }))}
                  required
                />
              </label>
              <label className="task-field-wide">
                {pickLocale(locale, '任务说明', 'Task brief')}
                <textarea
                  aria-label={pickLocale(locale, '任务说明', 'Task brief')}
                  value={taskDraft.brief_markdown}
                  placeholder={pickLocale(locale, '提供背景、范围和必要约束', 'Add context, scope, and constraints')}
                  onChange={(event) => setTaskDraft((current) => ({ ...current, brief_markdown: event.target.value }))}
                  required
                />
              </label>
              <label className="task-field-wide">
                {pickLocale(locale, '验收标准', 'Success criteria')}
                <textarea
                  aria-label={pickLocale(locale, '验收标准', 'Success criteria')}
                  value={taskDraft.success_criteria_markdown}
                  onChange={(event) =>
                    setTaskDraft((current) => ({ ...current, success_criteria_markdown: event.target.value }))
                  }
                />
              </label>
              <label>
                {pickLocale(locale, '目标节点', 'Worker')}
                <select
                  aria-label={pickLocale(locale, '目标节点', 'Worker')}
                  value={taskDraft.target_worker_id}
                  onChange={(event) => {
                    const worker = workers.find((item) => item.worker_id === event.target.value);
                    setTaskDraft((current) => ({
                      ...current,
                      target_worker_id: event.target.value,
                      backend: worker?.reachable_backends?.[0] ?? '',
                      workspace_root: worker?.workspace_roots?.[0] ?? '',
                    }));
                  }}
                  required
                >
                  {workers.length === 0 ? <option value="">{pickLocale(locale, '暂无可用节点', 'No workers available')}</option> : null}
                  {workers.map((worker) => (
                    <option key={worker.worker_id} value={worker.worker_id}>
                      {worker.machine_name || worker.worker_id} · {worker.status}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                Agent
                <select
                  aria-label="Agent"
                  value={taskDraft.backend}
                  onChange={(event) => setTaskDraft((current) => ({ ...current, backend: event.target.value }))}
                  required
                >
                  {taskBackendOptions.map((backend) => (
                    <option key={backend} value={backend}>{backendLabel(backend)}</option>
                  ))}
                </select>
              </label>
              <label>
                {pickLocale(locale, '工作区', 'Workspace')}
                <select
                  aria-label={pickLocale(locale, '工作区', 'Workspace')}
                  value={taskDraft.workspace_root}
                  onChange={(event) => setTaskDraft((current) => ({ ...current, workspace_root: event.target.value }))}
                  required
                >
                  {taskWorkspaceOptions.map((workspace) => (
                    <option key={workspace} value={workspace}>{workspace}</option>
                  ))}
                </select>
              </label>
              <label>
                {pickLocale(locale, '权限范围', 'Authority')}
                <select
                  aria-label={pickLocale(locale, '权限范围', 'Authority')}
                  value={taskDraft.authority_preset}
                  onChange={(event) =>
                    setTaskDraft((current) => ({ ...current, authority_preset: event.target.value as TaskAuthorityPreset }))
                  }
                >
                  <option value="read_only">{pickLocale(locale, '只读分析', 'Read only')}</option>
                  <option value="code_fix">{pickLocale(locale, '修复代码', 'Code fix')}</option>
                  <option value="feature">{pickLocale(locale, '实现功能', 'Feature work')}</option>
                  <option value="review_only">{pickLocale(locale, '仅审查', 'Review only')}</option>
                </select>
              </label>
              <label className="task-field-wide">
                {pickLocale(locale, '相关路径', 'Relevant paths')}
                <textarea
                  className="task-paths-field"
                  aria-label={pickLocale(locale, '相关路径', 'Relevant paths')}
                  value={taskDraft.relevant_paths}
                  placeholder={pickLocale(locale, '每行一个文件或目录，可留空', 'One file or directory per line, optional')}
                  onChange={(event) => setTaskDraft((current) => ({ ...current, relevant_paths: event.target.value }))}
                />
              </label>
            </div>
            <div className="task-composer-actions">
              <button type="button" className="secondary-action" onClick={() => setTaskComposerOpen(false)}>
                {pickLocale(locale, '取消', 'Cancel')}
              </button>
              <button
                type="submit"
                className="primary-top-action"
                disabled={
                  !taskDraft.title.trim() ||
                  !taskDraft.brief_markdown.trim() ||
                  !taskDraft.target_worker_id ||
                  !taskDraft.backend ||
                  !taskDraft.workspace_root
                }
              >
                {pickLocale(locale, '提交任务', 'Submit task')}
              </button>
            </div>
          </form>
        </div>
      )}

      {launchMode !== 'none' && (
        <SessionLaunchDialog
          mode={launchMode}
          draft={launchDraft}
          workers={workers}
          providers={providers}
          launchWorker={launchWorker}
          provider={launchProvider}
          selectedSession={selectedSession}
          canSubmit={canOperate(user)}
          onChange={setLaunchDraft}
          onClose={closeLaunchDialog}
          onOpenAgents={() => {
            closeLaunchDialog();
            setOpenAgentModalOpen(true);
          }}
          onSubmit={handleLaunchSubmit}
        />
      )}
      {workerInstallOpen && (
        <WorkerInstallDialog
          draft={workerInstallDraft}
          enrollment={workerEnrollment}
          canSubmit={canAdmin(user)}
          onChange={setWorkerInstallDraft}
          onClose={closeWorkerInstall}
          onSubmit={handleCreateWorkerEnrollment}
        />
      )}
      {inviteOpen && (
        <InviteUserDialog
          draft={inviteDraft}
          created={createdInvite}
          onChange={setInviteDraft}
          onClose={closeInviteDialog}
          onCopy={(value, message) => void copyTextToClipboard(value, message)}
          onSubmit={handleCreateInvite}
        />
      )}

      {appMode === 'session' && !deferDesktopMobileChrome ? (
        <nav className="mobile-nav" aria-label="Mobile navigation">
          <button type="button" className={mobilePane === 'sessions' ? 'selected' : ''} onClick={showSessionList}>
            <MessageCircle size={18} />
            {text.mobileSessions}
          </button>
          <button type="button" className={mobilePane === 'thread' ? 'selected' : ''} onClick={() => navigateMobilePane('thread')}>
            <Play size={18} />
            {text.mobileThread}
          </button>
          <button type="button" className={mobilePane === 'files' ? 'selected' : ''} onClick={() => navigateMobilePane('files')}>
            <Folder size={18} />
            {text.mobileFiles}
          </button>
          <button type="button" className={mobilePane === 'workers' ? 'selected' : ''} onClick={() => navigateMobilePane('workers')}>
            <Cpu size={18} />
            {text.mobileWorkers}
          </button>
          <button
            type="button"
            className={mobilePane === 'me' ? 'selected' : ''}
            onClick={() => navigateMobilePane('me')}
          >
            <UserCircle size={18} />
            {text.mobileMe}
          </button>
        </nav>
      ) : null}
      {fileEditor && (
        <WorkspaceTextEditorDialog
          locale={locale}
          state={fileEditor}
          saving={isSavingFileEditor}
          onClose={() => setFileEditor(null)}
          onSave={(nextText) => handleFileWrite(fileEditor.path, nextText, fileEditor.expectedModifiedAt, fileEditor.target)}
        />
      )}
    </main>
  );
}

function VoiceActionsHost({
  spaceId,
  sessionId,
  userId,
  csrfToken,
  locale,
  onBusyChange,
  requestPreviewRef,
  onSpoken,
  onCommitted,
}: {
  spaceId: string;
  sessionId: string | null;
  userId: string | null;
  csrfToken: string;
  locale: LocaleCode;
  onBusyChange: (busy: boolean) => void;
  requestPreviewRef: { current: ((utterance: string) => Promise<void>) | null };
  onSpoken: (text: string) => void;
  onCommitted: () => void;
}) {
  const voice = useVoiceActions({
    spaceId,
    sessionId,
    userId,
    csrfToken,
    onSpoken,
    onCommitted,
  });
  requestPreviewRef.current = voice.requestPreview;
  useEffect(() => {
    onBusyChange(voice.busy);
    return () => onBusyChange(false);
  }, [onBusyChange, voice.busy]);
  return <VoiceActionPreviewDialog voice={voice} locale={locale} />;
}

function NotificationInbox({
  items,
  readIds,
  locale,
  onOpenItem,
  onMarkAllRead,
  onClose,
}: {
  items: NotificationInboxItem[];
  readIds: Set<string>;
  locale: LocaleCode;
  onOpenItem: (item: NotificationInboxItem) => void;
  onMarkAllRead: () => void;
  onClose: () => void;
}) {
  const unreadCount = items.filter((item) => !readIds.has(item.id)).length;
  return (
    <section className="notification-inbox" role="dialog" aria-label={t(locale, 'notificationInbox')}>
      <header>
        <div>
          <p>{unreadCount > 0 ? t(locale, 'unreadCount', { count: unreadCount }) : t(locale, 'allRead')}</p>
          <h2>{t(locale, 'notifications')}</h2>
        </div>
        <button type="button" className="native-icon-button" aria-label={t(locale, 'closeNotificationInbox')} onClick={onClose}>
          <X size={16} />
        </button>
      </header>
      <div className="notification-inbox-actions">
        <button type="button" className="message-action-button" onClick={onMarkAllRead} disabled={items.length === 0}>
          <Check size={13} />
          {t(locale, 'markAllRead')}
        </button>
      </div>
      <div className="notification-inbox-list">
        {items.length === 0 && <p className="empty">{t(locale, 'emptyNotifications')}</p>}
        {items.map((item) => {
          const unread = !readIds.has(item.id);
          return (
            <button
              type="button"
              className={`notification-inbox-item ${unread ? 'unread' : ''}`}
              key={item.id}
              onClick={() => onOpenItem(item)}
            >
              <span className="notification-inbox-dot" />
              <span>
                <strong>{item.title}</strong>
                <small>{item.body}</small>
              </span>
              <em>{unread ? t(locale, 'unread') : t(locale, 'read')}</em>
            </button>
          );
        })}
      </div>
    </section>
  );
}

function MobileFilesPane({
  session,
  workers,
  workerId,
  workspaceRoot,
  workspaceView,
  jobs,
  attachments,
  locale,
  onWorkerChange,
  onWorkspaceRootChange,
  onWorkspaceViewChange,
  onWorkspaceBack,
  onCopyPath,
  onCopyText,
  onDownload,
  onEdit,
  onReadWithAssistant,
  onList,
  onRead,
  onUpload,
  onCreate,
  onMkdir,
  onRename,
}: {
  session?: AgentSession | null;
  workers: Worker[];
  workerId: string;
  workspaceRoot: string;
  workspaceView: WorkspaceView;
  jobs: Job[];
  attachments?: ReplyAttachment[];
  locale: LocaleCode;
  onWorkerChange: (workerId: string) => void;
  onWorkspaceRootChange: (workspaceRoot: string) => void;
  onWorkspaceViewChange: (view: WorkspaceView, push?: boolean) => void;
  onWorkspaceBack: () => void;
  onCopyPath: (value: string) => void;
  onCopyText: (value: string) => void;
  onDownload: (file: WorkspaceFileReadResult) => void;
  onEdit: (file: WorkspaceFileReadResult) => void;
  onReadWithAssistant: (reading: ReadingContext) => void;
  onList: (path: string) => void;
  onRead: (path: string, capability?: WorkspaceFileEntry['preview_capability']) => void;
  onUpload: (path: string, file: File, overwrite?: boolean) => Promise<WorkspaceFileMutationResult | null>;
  onCreate: (path: string, text: string, overwrite?: boolean) => Promise<WorkspaceFileMutationResult | null>;
  onMkdir: (path: string) => Promise<WorkspaceFileMutationResult | null>;
  onRename: (path: string, newPath: string, expectedModifiedAt?: string | null) => Promise<WorkspaceFileMutationResult | null>;
}) {
  const selectedFileWorker = workers.find((worker) => worker.worker_id === workerId);
  const workspaceRoots = selectedFileWorker?.workspace_roots ?? (workspaceRoot ? [workspaceRoot] : []);
  const listResult = fileListResult(jobs);
  const readResult = fileReadResult(jobs);
  const busy = fileJobBusy(jobs);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [query, setQuery] = useState('');
  const [recentPaths, setRecentPaths] = useState<string[]>([]);
  const [detailsTarget, setDetailsTarget] = useState<WorkspaceDetailsTarget | null>(null);
  const [showCreateFile, setShowCreateFile] = useState(false);
  const [showCreateFolder, setShowCreateFolder] = useState(false);
  const [showRename, setShowRename] = useState(false);
  const [markdownPreview, setMarkdownPreview] = useState(true);
  const [imageLightbox, setImageLightbox] = useState(false);
  const currentPath = listResult?.path || '.';
  const parentPath =
    currentPath === '.'
      ? null
      : currentPath.includes('/')
        ? currentPath.slice(0, currentPath.lastIndexOf('/')) || '.'
        : '.';
  const previewLines = readResult?.text?.split(/\r?\n/).filter((line) => line.trim()) ?? [];
  const previewHeadline = previewLines[0] ?? '';
  const previewSummary = previewLines.find((line) => line !== previewHeadline) ?? '';
  const imagePreviewUrl = readResult?.preview_kind === 'image' ? workspaceFileDataUrl(readResult) : null;
  const mediaPreviewUrl =
    readResult && (readResult.preview_kind === 'audio' || readResult.preview_kind === 'video') ? workspaceFileDataUrl(readResult) : null;
  const markdownHtml = readResult?.text && isMarkdownWorkspaceFile(readResult) ? renderMarkdownPreview(readResult.text) : '';
  const filteredEntries = useMemo(() => {
    const normalized = query.trim().toLowerCase();
    const entries = listResult?.entries ?? [];
    if (!normalized) return entries;
    return entries.filter((entry) => entry.name.toLowerCase().includes(normalized) || entry.path.toLowerCase().includes(normalized));
  }, [listResult?.entries, query]);

  useEffect(() => {
    if (!readResult?.path) return;
    setRecentPaths((current) => [readResult.path, ...current.filter((item) => item !== readResult.path)].slice(0, 8));
    if (!isMarkdownWorkspaceFile(readResult)) setMarkdownPreview(true);
  }, [readResult?.path, readResult?.filename, readResult?.modified_at]);

  useEffect(() => {
    onWorkspaceViewChange('explorer', false);
    setQuery('');
    setDetailsTarget(null);
  }, [workerId, workspaceRoot]);

  function openDirectory(path: string) {
    onWorkspaceViewChange('explorer', false);
    onList(path);
  }

  function openFile(path: string, capability?: WorkspaceFileEntry['preview_capability']) {
    onWorkspaceViewChange('preview', true);
    onRead(path, capability);
  }

  function openDetailsForEntry(entry: WorkspaceFileEntry) {
    setDetailsTarget({
      path: entry.path,
      name: entry.name,
      kind: entry.kind,
      contentType: entry.content_type,
      sizeBytes: entry.size_bytes,
      modifiedAt: entry.modified_at,
      previewCapability: fileEntryCapability(entry),
      isEditable: entry.is_editable,
    });
  }

  function openDetailsForPreview() {
    if (!readResult) return;
    setDetailsTarget({
      path: readResult.path,
      name: readResult.filename,
      kind: 'file',
      contentType: readResult.content_type,
      sizeBytes: readResult.size_bytes,
      modifiedAt: readResult.modified_at,
      previewCapability: readResult.preview_kind === 'text' && isMarkdownWorkspaceFile(readResult) ? 'markdown' : (readResult.preview_kind ?? 'download'),
      isEditable: isEditableWorkspaceText(readResult),
      expectedModifiedAt: readResult.modified_at,
    });
  }

  async function handleCreateFileSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const name = String(form.get('path') ?? '').trim();
    const text = String(form.get('text') ?? '');
    if (!name) return;
    const nextPath = currentPath === '.' ? name : `${currentPath}/${name}`;
    const created = await onCreate(nextPath, text, false);
    if (!created?.path) return;
    setShowCreateFile(false);
    onList(currentPath);
    openFile(created.path);
  }

  async function handleCreateFolderSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const name = String(form.get('path') ?? '').trim();
    if (!name) return;
    const nextPath = currentPath === '.' ? name : `${currentPath}/${name}`;
    const created = await onMkdir(nextPath);
    if (!created?.path) return;
    setShowCreateFolder(false);
    onList(currentPath);
  }

  async function handleRenameSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!detailsTarget) return;
    const form = new FormData(event.currentTarget);
    const nextName = String(form.get('new_name') ?? '').trim();
    if (!nextName) return;
    const parent = detailsTarget.path.includes('/') ? detailsTarget.path.slice(0, detailsTarget.path.lastIndexOf('/')) : '.';
    const nextPath = parent === '.' ? nextName : `${parent}/${nextName}`;
    const renamed = await onRename(detailsTarget.path, nextPath, detailsTarget.expectedModifiedAt);
    if (!renamed?.path) return;
    setShowRename(false);
    setDetailsTarget(null);
    onList(parent === '.' ? '.' : parent);
    if (detailsTarget.kind === 'file') openFile(renamed.path);
  }

  async function handleUploadInput(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = '';
    if (!file) return;
    const uploaded = await onUpload(currentPath, file, false);
    if (!uploaded?.path) return;
    onList(currentPath);
  }

  return (
    <section className="mobile-panel files-pane" aria-label={t(locale, 'filePane')}>
      <input ref={fileInputRef} type="file" hidden onChange={handleUploadInput} />
      <div className="mobile-panel-head">
        <div>
          <p>{selectedFileWorker?.machine_name || selectedFileWorker?.worker_id || (session ? sessionTitle(session) : t(locale, 'currentNoSession'))}</p>
          <h2>{t(locale, 'fileBrowser')}</h2>
        </div>
        <button type="button" className={`native-icon-button ${busy ? 'loading' : ''}`} disabled={!workspaceRoot} onClick={() => onList(currentPath)} aria-label={pickLocale(locale, '刷新文件', 'Refresh files')}>
          <RefreshCw size={18} />
        </button>
      </div>
      <div className="file-context-card">
        {workers.length > 0 && (
          <div className="file-target-grid">
            <label>
              <span>{pickLocale(locale, '文件 Worker', 'File worker')}</span>
              <select aria-label={pickLocale(locale, '文件 Worker', 'File worker')} value={workerId} onChange={(event) => onWorkerChange(event.target.value)}>
                {workers.map((worker) => (
                  <option key={worker.worker_id} value={worker.worker_id}>
                    {worker.machine_name || worker.worker_id} · {worker.status}
                  </option>
                ))}
              </select>
            </label>
            <label>
              <span>{pickLocale(locale, '工作区根目录', 'Workspace root')}</span>
              <select
                aria-label={pickLocale(locale, '工作区根目录', 'Workspace root')}
                value={workspaceRoot}
                disabled={workspaceRoots.length === 0}
                onChange={(event) => onWorkspaceRootChange(event.target.value)}
              >
                {workspaceRoots.map((root) => (
                  <option key={root} value={root}>{root}</option>
                ))}
              </select>
            </label>
          </div>
        )}
        {workers.length === 0 && (
          <>
            <span>{t(locale, 'workspace')}</span>
            <code>{workspaceRoot || t(locale, 'workspaceUnbound')}</code>
          </>
        )}
        <div className="file-toolbar">
          <button
            type="button"
            className="message-action-button"
            aria-label={t(locale, 'copyFilePath')}
            disabled={!workspaceRoot}
            onClick={() => onCopyPath(workspaceRoot)}
          >
            <Copy size={13} />
            {t(locale, 'copyPath')}
          </button>
          <button
            type="button"
            className="message-action-button"
            aria-label={pickLocale(locale, '浏览工作区', 'Browse workspace')}
            disabled={!workspaceRoot}
            onClick={() => openDirectory('.')}
          >
            <Folder size={13} />
            {t(locale, 'browseWorkspace')}
          </button>
          <button type="button" className="message-action-button" disabled={!workspaceRoot} onClick={() => setShowCreateFile(true)}>
            <Plus size={13} />
            {pickLocale(locale, '新建文件', 'New file')}
          </button>
          <button type="button" className="message-action-button" disabled={!workspaceRoot} onClick={() => setShowCreateFolder(true)}>
            <Folder size={13} />
            {pickLocale(locale, '新建文件夹', 'New folder')}
          </button>
          <button type="button" className="message-action-button" disabled={!workspaceRoot} onClick={() => fileInputRef.current?.click()}>
            <Download size={13} />
            {pickLocale(locale, '上传文件', 'Upload file')}
          </button>
        </div>
      </div>
      <div className={`remote-workspace-layout view-${workspaceView}`}>
      <div className="remote-workspace-explorer">
      <div className="file-browser-card">
        <div className="file-browser-title">
          <span>{currentPath === '.' ? t(locale, 'workspaceRoot') : currentPath}</span>
          {busy && <small>{t(locale, 'syncing')}</small>}
        </div>
        <p className="file-note">{t(locale, 'fileBrowserNote')}</p>
        <label className="file-search-row">
          <Search size={15} />
          <input
            aria-label={pickLocale(locale, '筛选当前目录', 'Filter current directory')}
            placeholder={pickLocale(locale, '筛选文件或路径', 'Filter files or paths')}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
        {parentPath && (
          <button type="button" className="message-action-button" onClick={() => openDirectory(parentPath)}>
            <RotateCcw size={13} />
            {t(locale, 'goParent')}
          </button>
        )}
        {!listResult && <p className="empty">{t(locale, 'browseWorkspaceEmpty')}</p>}
        {listResult && filteredEntries.length === 0 && <p className="empty">{query ? pickLocale(locale, '当前目录没有匹配结果。', 'No matches in this directory.') : t(locale, 'emptyDirectory')}</p>}
        {filteredEntries.map((entry) => {
          const EntryIcon = fileEntryIcon(entry);
          return (
          <div className="file-row" key={entry.path}>
            <button
              type="button"
              className="file-row-main"
              aria-label={entry.kind === 'directory' ? t(locale, 'enterDirectory', { name: entry.name }) : t(locale, 'previewFile', { name: entry.name })}
              onClick={() => (entry.kind === 'directory' ? openDirectory(entry.path) : openFile(entry.path, entry.preview_capability))}
            >
              <EntryIcon size={17} />
              <span>
                <strong>{entry.name}</strong>
                <small>
                  {entry.kind === 'directory'
                    ? pickLocale(locale, '目录', 'Directory')
                    : `${formatFileSize(entry.size_bytes)} · ${previewCapabilityLabel(locale, fileEntryCapability(entry))} · ${formatWhen(entry.modified_at) || entry.path}`}
                </small>
              </span>
            </button>
            <button type="button" className="native-icon-button small" aria-label={t(locale, 'copyEntryPath', { name: entry.name })} onClick={() => onCopyPath(entry.path)}>
              <Copy size={14} />
            </button>
            <button type="button" className="native-icon-button small" aria-label={pickLocale(locale, `查看 ${entry.name} 详情`, `Inspect ${entry.name}`)} onClick={() => openDetailsForEntry(entry)}>
              <MoreHorizontal size={14} />
            </button>
          </div>
          );
        })}
        {listResult?.truncated && <p className="file-note">{t(locale, 'fileListTruncated')}</p>}
        {recentPaths.length > 0 && (
          <div className="file-recent-strip">
            <small>{pickLocale(locale, '最近打开', 'Recent')}</small>
            <div className="file-recent-chips">
              {recentPaths.map((path) => (
                <button key={path} type="button" className="file-recent-chip" onClick={() => openFile(path)}>
                  {path.split('/').pop() || path}
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
      </div>
      <div className="remote-workspace-preview">
      {readResult ? (
        <div className="file-preview-card">
          <div className="file-preview-head">
            <button
              type="button"
              className="native-icon-button small file-mobile-back"
              aria-label={pickLocale(locale, '返回文件列表', 'Back to files')}
                onClick={onWorkspaceBack}
            >
              <ArrowLeft size={15} />
            </button>
            <span>
              <strong>{readResult.filename || readResult.path}</strong>
              <small>
                {readResult.preview_kind === 'image'
                  ? t(locale, 'imagePreview')
                  : readResult.preview_kind === 'audio'
                    ? pickLocale(locale, '音频预览', 'Audio preview')
                    : readResult.preview_kind === 'video'
                      ? pickLocale(locale, '视频预览', 'Video preview')
                  : readResult.preview_kind === 'text'
                    ? isMarkdownWorkspaceFile(readResult)
                      ? pickLocale(locale, 'Markdown 预览', 'Markdown preview')
                      : t(locale, 'textPreview')
                    : t(locale, 'downloadPreview')}
                {' · '}
                {formatFileSize(readResult.size_bytes)}
                {readResult.truncated ? ` · ${t(locale, 'truncated')}` : ''}
              </small>
            </span>
            <div className="file-toolbar">
              {readResult.preview_kind === 'text' && readResult.text && latestCompletedJobByKinds(jobs, ['file_read', 'file_write', 'file_transfer_prepare'])?.kind === 'file_read' ? <button type="button" className="message-action-button" onClick={() => onReadWithAssistant({ source_type: 'workspace_file', source_id: latestCompletedJob(jobs, 'file_read')!.job_id, title: `${(readResult.filename || readResult.path).slice(0, 210)}${readResult.text.length > 32000 ? pickLocale(locale, '（前 32000 字）', ' (first 32,000 characters)') : readResult.truncated ? pickLocale(locale, '（内容片段）', ' (excerpt)') : ''}`, content: readResult.text.slice(0, 32000) })}><Bot size={13} />{pickLocale(locale, '与管家一起读', 'Read with assistant')}</button> : null}
              {readResult.preview_kind === 'text' && (
                <button type="button" className="native-icon-button small" aria-label={t(locale, 'copyFileContent')} onClick={() => onCopyText(readResult.text || '')}>
                  <Copy size={14} />
                </button>
              )}
              <button type="button" className="native-icon-button small" aria-label={pickLocale(locale, '打开文件详情', 'Open file details')} onClick={openDetailsForPreview}>
                <MoreHorizontal size={14} />
              </button>
              {isEditableWorkspaceText(readResult) && (
                <button type="button" className="message-action-button" onClick={() => onEdit(readResult)}>
                  <FileText size={13} />
                  {t(locale, 'editTextFile')}
                </button>
              )}
              {readResult.downloadable && (
                <button type="button" className="message-action-button" onClick={() => onDownload(readResult)}>
                  <Download size={13} />
                  {readResult.preview_kind === 'image' ? t(locale, 'downloadOriginal') : t(locale, 'downloadFile')}
                </button>
              )}
            </div>
          </div>
          {readResult.preview_kind === 'image' && imagePreviewUrl && (
            <button type="button" className="file-image-button" onClick={() => setImageLightbox(true)}>
              <img className="file-preview-image" src={imagePreviewUrl} alt={readResult.filename} />
            </button>
          )}
          {(readResult.preview_kind === 'audio' || readResult.preview_kind === 'video') && mediaPreviewUrl && (
            <div className="file-media-preview">
              {readResult.preview_kind === 'audio' ? (
                <audio controls preload="metadata" src={mediaPreviewUrl} />
              ) : (
                <video controls preload="metadata" src={mediaPreviewUrl} />
              )}
            </div>
          )}
          {readResult.preview_kind === 'text' && (
            <>
              {isMarkdownWorkspaceFile(readResult) && (
                <div className="file-preview-mode-tabs" role="tablist" aria-label={pickLocale(locale, 'Markdown 模式切换', 'Markdown mode switch')}>
                  <button type="button" className={markdownPreview ? 'selected' : ''} aria-pressed={markdownPreview} onClick={() => setMarkdownPreview(true)}>
                    {pickLocale(locale, '预览', 'Preview')}
                  </button>
                  <button type="button" className={!markdownPreview ? 'selected' : ''} aria-pressed={!markdownPreview} onClick={() => setMarkdownPreview(false)}>
                    {pickLocale(locale, '源码', 'Source')}
                  </button>
                </div>
              )}
              {previewHeadline && <strong className="file-preview-title">{previewHeadline}</strong>}
              {previewSummary && <small className="file-preview-summary">{previewSummary}</small>}
              {isMarkdownWorkspaceFile(readResult) && markdownPreview ? (
                <div className="file-markdown-preview" dangerouslySetInnerHTML={{ __html: markdownHtml }} />
              ) : (
                <pre>{readResult.text}</pre>
              )}
            </>
          )}
          {readResult.preview_kind === 'download' && <p className="empty">{t(locale, 'nonTextDownload')}</p>}
        </div>
      ) : (
        <div className="file-preview-card remote-workspace-empty-preview">
          <FileText size={24} />
          <strong>{pickLocale(locale, '选择文件查看内容', 'Select a file to preview')}</strong>
          <small>{pickLocale(locale, '图片、Markdown、文本和媒体会在这里打开。', 'Images, Markdown, text, and media open here.')}</small>
        </div>
      )}
      </div>
      </div>
      {attachments && attachments.length > 0 && (
        <div className="mobile-panel-card attached-file-card">
          <strong>{t(locale, 'pendingAttachments')}</strong>
          {attachments.map((attachment, index) => (
            <span key={`${attachment.filename}-${index}`}>
              {attachment.filename}
              <small>{attachment.content_type} · {Math.max(1, Math.round(attachment.size_bytes / 1024))} KB</small>
            </span>
          ))}
        </div>
      )}
      {detailsTarget && (
        <div className="dialog-backdrop" role="presentation" onClick={() => setDetailsTarget(null)}>
          <div className="file-details-sheet" role="dialog" aria-modal="true" aria-label={pickLocale(locale, '文件详情', 'File details')} onClick={(event) => event.stopPropagation()}>
            <div className="file-details-head">
              <div>
                <strong>{detailsTarget.name}</strong>
                <small>{detailsTarget.path}</small>
              </div>
              <button type="button" className="icon-button" onClick={() => setDetailsTarget(null)}>
                <X size={17} />
              </button>
            </div>
            <div className="file-details-grid">
              <span>{pickLocale(locale, '类型', 'Type')}</span>
              <strong>{detailsTarget.kind === 'directory' ? pickLocale(locale, '目录', 'Directory') : previewCapabilityLabel(locale, detailsTarget.previewCapability || 'download')}</strong>
              <span>{pickLocale(locale, '大小', 'Size')}</span>
              <strong>{detailsTarget.sizeBytes != null ? formatFileSize(detailsTarget.sizeBytes) : '-'}</strong>
              <span>{pickLocale(locale, '更新时间', 'Updated')}</span>
              <strong>{formatWhen(detailsTarget.modifiedAt) || '-'}</strong>
            </div>
            <div className="file-toolbar">
              <button type="button" className="message-action-button" onClick={() => onCopyPath(detailsTarget.path)}>
                <Copy size={13} />
                {t(locale, 'copyPath')}
              </button>
              {detailsTarget.kind === 'file' && (
                <button
                  type="button"
                  className="message-action-button"
                  onClick={() => {
                    setDetailsTarget(null);
                    openFile(detailsTarget.path);
                  }}
                >
                  <FileText size={13} />
                  {pickLocale(locale, '打开预览', 'Open preview')}
                </button>
              )}
              <button
                type="button"
                className="message-action-button"
                onClick={() => {
                  setShowRename(true);
                }}
              >
                <MoreHorizontal size={13} />
                {pickLocale(locale, '重命名', 'Rename')}
              </button>
            </div>
          </div>
        </div>
      )}
      {showCreateFile && (
        <div className="dialog-backdrop" role="presentation">
          <form className="file-action-dialog" role="dialog" aria-modal="true" aria-label={pickLocale(locale, '新建文件', 'New file')} onSubmit={handleCreateFileSubmit}>
            <div className="file-details-head">
              <strong>{pickLocale(locale, '新建文件', 'New file')}</strong>
              <button type="button" className="icon-button" onClick={() => setShowCreateFile(false)}>
                <X size={17} />
              </button>
            </div>
            <label>
              {pickLocale(locale, '文件名', 'Filename')}
              <input name="path" autoFocus placeholder="notes.md" />
            </label>
            <label>
              {pickLocale(locale, '初始内容', 'Initial content')}
              <textarea name="text" rows={8} />
            </label>
            <footer>
              <button type="button" className="message-action-button" onClick={() => setShowCreateFile(false)}>
                {t(locale, 'close')}
              </button>
              <button type="submit" className="message-action-button primary-inline-action">
                <Save size={13} />
                {pickLocale(locale, '创建并打开', 'Create and open')}
              </button>
            </footer>
          </form>
        </div>
      )}
      {showCreateFolder && (
        <div className="dialog-backdrop" role="presentation">
          <form className="file-action-dialog" role="dialog" aria-modal="true" aria-label={pickLocale(locale, '新建文件夹', 'New folder')} onSubmit={handleCreateFolderSubmit}>
            <div className="file-details-head">
              <strong>{pickLocale(locale, '新建文件夹', 'New folder')}</strong>
              <button type="button" className="icon-button" onClick={() => setShowCreateFolder(false)}>
                <X size={17} />
              </button>
            </div>
            <label>
              {pickLocale(locale, '文件夹名', 'Folder name')}
              <input name="path" autoFocus placeholder="notes" />
            </label>
            <footer>
              <button type="button" className="message-action-button" onClick={() => setShowCreateFolder(false)}>
                {t(locale, 'close')}
              </button>
              <button type="submit" className="message-action-button primary-inline-action">
                <Folder size={13} />
                {pickLocale(locale, '创建目录', 'Create folder')}
              </button>
            </footer>
          </form>
        </div>
      )}
      {showRename && detailsTarget && (
        <div className="dialog-backdrop" role="presentation">
          <form className="file-action-dialog" role="dialog" aria-modal="true" aria-label={pickLocale(locale, '重命名', 'Rename')} onSubmit={handleRenameSubmit}>
            <div className="file-details-head">
              <strong>{pickLocale(locale, '重命名', 'Rename')}</strong>
              <button type="button" className="icon-button" onClick={() => setShowRename(false)}>
                <X size={17} />
              </button>
            </div>
            <label>
              {pickLocale(locale, '新名称', 'New name')}
              <input name="new_name" autoFocus defaultValue={detailsTarget.name} />
            </label>
            <footer>
              <button type="button" className="message-action-button" onClick={() => setShowRename(false)}>
                {t(locale, 'close')}
              </button>
              <button type="submit" className="message-action-button primary-inline-action">
                <Save size={13} />
                {pickLocale(locale, '确认重命名', 'Rename')}
              </button>
            </footer>
          </form>
        </div>
      )}
      {imageLightbox && imagePreviewUrl && (
        <div className="fulltext-backdrop" role="presentation" onClick={() => setImageLightbox(false)}>
          <div className="file-image-lightbox" role="dialog" aria-modal="true" aria-label={pickLocale(locale, '图片预览', 'Image preview')} onClick={(event) => event.stopPropagation()}>
            <button type="button" className="icon-button" onClick={() => setImageLightbox(false)}>
              <X size={18} />
            </button>
            <img src={imagePreviewUrl} alt={readResult?.filename || ''} />
          </div>
        </div>
      )}
    </section>
  );
}

function WorkspaceTextEditorDialog({
  locale,
  state,
  saving,
  onClose,
  onSave,
}: {
  locale: LocaleCode;
  state: FileEditorState;
  saving: boolean;
  onClose: () => void;
  onSave: (text: string) => Promise<boolean>;
}) {
  const [draft, setDraft] = useState(state.text);
  const [copied, setCopied] = useState(false);
  const [search, setSearch] = useState('');
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const dirty = draft !== state.text;
  const lineCount = Math.max(1, draft.split('\n').length);
  const lineNumbers = useMemo(() => Array.from({ length: lineCount }, (_value, index) => index + 1).join('\n'), [lineCount]);
  const searchMatchCount = useMemo(() => {
    const normalized = search.trim();
    if (!normalized) return 0;
    return draft.split(normalized).length - 1;
  }, [draft, search]);

  useEffect(() => {
    setDraft(state.text);
  }, [state.path, state.text, state.expectedModifiedAt]);

  async function handleCopy() {
    if (await writeTextToClipboard(draft)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    }
  }

  async function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await onSave(draft);
  }

  function handleKeyDown(event: ReactKeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 's' && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      if (!dirty || saving) return;
      void onSave(draft);
    }
  }

  function jumpToSearch() {
    if (!search.trim() || !textareaRef.current) return;
    const index = draft.indexOf(search);
    if (index < 0) return;
    textareaRef.current.focus();
    textareaRef.current.setSelectionRange(index, index + search.length);
  }

  return createPortal(
    <div className="fulltext-backdrop" role="presentation">
      <form className="file-editor-dialog" role="dialog" aria-modal="true" aria-label={t(locale, 'fileEditor')} onSubmit={handleSave}>
        <header>
          <span>
            <strong>{t(locale, 'fileEditor')}</strong>
            <small>{state.path}</small>
          </span>
          <button className="icon-button" type="button" aria-label={t(locale, 'closeFileEditor')} onClick={onClose}>
            <X size={18} />
          </button>
        </header>
        <div className="file-editor-meta">
          <span>{state.filename}</span>
          <small>{t(locale, 'fileEditorCount', { count: String(draft.length) })} · {pickLocale(locale, `${lineCount} 行`, `${lineCount} lines`)}</small>
        </div>
        <div className="file-editor-toolbar">
          <label className="file-search-row compact">
            <Search size={14} />
            <input
              aria-label={pickLocale(locale, '查找当前文件', 'Search in file')}
              placeholder={pickLocale(locale, '查找文本', 'Find text')}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
          </label>
          <button type="button" className="message-action-button" onClick={jumpToSearch} disabled={!search.trim() || searchMatchCount === 0}>
            <Search size={13} />
            {pickLocale(locale, searchMatchCount > 0 ? `${searchMatchCount} 处匹配` : '查找', searchMatchCount > 0 ? `${searchMatchCount} matches` : 'Find')}
          </button>
        </div>
        <div className="file-editor-surface">
          <pre className="file-editor-gutter" aria-hidden="true">{lineNumbers}</pre>
          <textarea
            ref={textareaRef}
            aria-label={t(locale, 'fileEditorInput')}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={handleKeyDown}
            spellCheck={false}
            autoCapitalize="off"
            autoCorrect="off"
          />
        </div>
        <footer>
          <span className="file-editor-dirty">{dirty ? pickLocale(locale, '有未保存修改', 'Unsaved changes') : pickLocale(locale, '已同步', 'Saved')}</span>
          <button className="message-action-button" type="button" onClick={handleCopy}>
            <Copy size={13} />
            {copied ? t(locale, 'copied') : t(locale, 'copyFileContent')}
          </button>
          <button className="message-action-button" type="button" onClick={onClose}>
            {t(locale, 'close')}
          </button>
          <button className="message-action-button primary-inline-action" type="submit" disabled={!dirty || saving}>
            <Save size={13} />
            {saving ? t(locale, 'saving') : t(locale, 'saveFile')}
          </button>
        </footer>
      </form>
    </div>,
    document.body,
  );
}

function MobileWorkersPane({
  workers,
  jobs,
  providers,
  locale,
  canAdmin,
  onAddWorker,
  canRemoteAssist = false,
  onOpenRemoteAssist,
}: {
  workers: Worker[];
  jobs: Job[];
  providers: ProviderSnapshot[];
  locale: LocaleCode;
  canAdmin: boolean;
  onAddWorker: () => void;
  canRemoteAssist?: boolean;
  onOpenRemoteAssist?: (workerId: string) => void;
}) {
  const queuedJobs = jobs.filter((job) => job.status === 'queued').length;
  const runningJobs = jobs.filter((job) => job.status === 'running').length;
  return (
    <section className="mobile-panel workers-pane" aria-label={t(locale, 'workersPane')}>
      <div className="mobile-panel-head">
        <div>
          <p>{t(locale, 'workersSummary', { online: workers.filter((worker) => worker.status === 'online').length, total: workers.length, queued: queuedJobs, running: runningJobs })}</p>
          <h2>{t(locale, 'workerDiagnostics')}</h2>
        </div>
        <Cpu size={22} />
      </div>
      {workers.length === 0 && <p className="empty">{t(locale, 'noWorkers')}</p>}
      {workers.map((worker) => {
        const workerProviders = providers.filter((provider) => provider.worker_id === worker.worker_id);
        return (
          <article className="worker-diagnostic-card" key={worker.worker_id}>
            <div className="worker-diagnostic-top">
              <span className={`status-dot ${statusClass(worker.status)}`} />
              <strong>{worker.worker_id}</strong>
              <small>{statusLabel(worker.status, locale)}</small>
            </div>
            <p>{worker.machine_name || worker.os} · {worker.connection_mode || 'private'} · {worker.transport_state || 'polling'}</p>
            <p>{t(locale, 'version', { version: worker.worker_version || 'unknown' })}</p>
            <p>{t(locale, 'backendPrefix')}{filterBackendKeys(worker.reachable_backends).length > 0 ? filterBackendKeys(worker.reachable_backends).map((backend) => backendLabel(backend, workerProviders)).join(' / ') : t(locale, 'backendMissing')}</p>
            {canRemoteAssist && !isInferenceOnlyWorker(worker) ? (
              <div style={{ marginTop: 8, display: 'flex', justifyContent: 'flex-end' }}>
                <button
                  type="button"
                  className="message-action-button"
                  disabled={worker.status === 'offline'}
                  onClick={() => onOpenRemoteAssist?.(worker.worker_id)}
                >
                  <MonitorUp size={14} />
                  {pickLocale(locale, '远端桌面', 'Remote Desktop', '遠端桌面')}
                </button>
              </div>
            ) : null}
            {workerProviders.length > 0 && (
              <div className="worker-provider-strip">
                {workerProviders.map((provider) => (
                  <span key={`${provider.worker_id}-${provider.backend}`}>
                    {backendLabel(provider.backend)} · {statusLabel(provider.status, locale)} · {provider.auth_status}
                  </span>
                ))}
              </div>
            )}
          </article>
        );
      })}
      {canAdmin && (
        <button type="button" className="invite-button" onClick={onAddWorker}>
          {t(locale, 'addWorker')}
        </button>
      )}
    </section>
  );
}

function PreferencesEditor({
  showThemeControl = true,
  themePreference,
  locale,
  preferences,
  options,
  onSave,
  onLocaleChange,
  onThemeModeChange,
}: {
  showThemeControl?: boolean;
  themePreference: ThemePreference;
  locale: LocaleCode;
  preferences: UserPreferences;
  options: AgentHubSettings['options'];
  onSave: (values: Partial<UserPreferences>) => Promise<void>;
  onLocaleChange: (value: LocaleCode) => Promise<void>;
  onThemeModeChange: (value: ThemeMode) => Promise<void>;
}) {
  const [draft, setDraft] = useState<UserPreferences>(preferences);
  const [quickReplyText, setQuickReplyText] = useState(preferences.quick_replies.join('\n'));
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setDraft(preferences);
    setQuickReplyText(preferences.quick_replies.join('\n'));
  }, [preferences]);

  async function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSaving(true);
    try {
      await onSave({
        voice_mode: draft.voice_mode,
        voice_language: draft.voice_language,
        quick_replies: quickReplyText
          .split(/\r?\n/)
          .map((item) => item.trim())
          .filter(Boolean)
          .slice(0, 12),
      });
    } finally {
      setSaving(false);
    }
  }

  return (
    <form className="editor-panel" onSubmit={handleSave}>
      <div className="control-fields">
        <label>
          {t(locale, 'language')}
          <select
            aria-label={t(locale, 'language')}
            value={draft.locale}
            onChange={(event) => {
              const nextLocale = event.target.value as LocaleCode;
              setDraft((current) => ({ ...current, locale: nextLocale }));
              void onLocaleChange(nextLocale);
            }}
          >
            {options.locales.map((option) => (
              <option value={option.value} key={option.value}>
                {localeLabel(locale, option.value)}
              </option>
            ))}
          </select>
        </label>
        {showThemeControl && <label>
          {t(locale, 'theme')}
          <select
            aria-label={t(locale, 'theme')}
            value={themePreference}
            onChange={(event) => {
              const nextTheme = event.target.value as ThemeMode;
              void onThemeModeChange(nextTheme);
            }}
          >
            {(['light', 'dark', 'system'] as const).map((mode) => (
              <option value={mode} key={mode}>
                {themeModeLabel(locale, mode)}
              </option>
            ))}
          </select>
        </label>}
        <label>
          {t(locale, 'voiceMode')}
          <select
            aria-label={t(locale, 'voiceMode')}
            value={draft.voice_mode}
            onChange={(event) => setDraft((current) => ({ ...current, voice_mode: event.target.value as VoiceMode }))}
          >
            {options.voice_modes.map((option) => (
              <option value={option.value} key={option.value}>
                {voiceModeLabel(locale, option.value)}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t(locale, 'recognitionLanguage')}
          <select
            aria-label={t(locale, 'recognitionLanguage')}
            value={draft.voice_language}
            onChange={(event) => setDraft((current) => ({ ...current, voice_language: event.target.value }))}
          >
            {options.voice_languages.map((option) => (
              <option value={option.value} key={option.value}>
                {voiceLanguageLabel(locale, option.value)}
              </option>
            ))}
          </select>
        </label>
        <label className="full-width-field">
          {t(locale, 'quickReplies')}
          <textarea
            aria-label={t(locale, 'quickRepliesList')}
            rows={5}
            value={quickReplyText}
            onChange={(event) => setQuickReplyText(event.target.value)}
          />
        </label>
      </div>
      <small>{t(locale, 'preferencesCopy')}</small>
      <button type="submit" disabled={saving}>
        <Check size={16} />
        {saving ? t(locale, 'saving') : t(locale, 'savePreferences')}
      </button>
    </form>
  );
}

function WorkerRuntimeDefaultsEditor({
  locale,
  runtime,
  onSave,
}: {
  locale: LocaleCode;
  runtime: WorkerRuntimeDefaults;
  onSave: (values: Partial<WorkerRuntimeDefaults>) => Promise<void>;
}) {
  const [draft, setDraft] = useState<WorkerRuntimeDefaults>(runtime);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setDraft(runtime);
  }, [runtime]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSaving(true);
    try {
      await onSave(draft);
    } finally {
      setSaving(false);
    }
  }

  return (
    <form className="editor-panel" onSubmit={handleSubmit}>
      <div className="control-fields">
        <label>
          {t(locale, 'maxConcurrentJobs')}
          <input
            aria-label={t(locale, 'maxConcurrentJobs')}
            type="number"
            min={1}
            max={32}
            value={draft.max_concurrent_jobs}
            onChange={(event) =>
              setDraft((current) => ({
                ...current,
                max_concurrent_jobs: Math.max(1, Number(event.target.value) || 1),
              }))
            }
          />
        </label>
        <label>
          {t(locale, 'pollIntervalSeconds')}
          <input
            aria-label={t(locale, 'pollIntervalSeconds')}
            type="number"
            min={1}
            max={300}
            step={1}
            value={draft.job_poll_interval_seconds}
            onChange={(event) =>
              setDraft((current) => ({
                ...current,
                job_poll_interval_seconds: Math.max(1, Number(event.target.value) || 1),
              }))
            }
          />
        </label>
        <label>
          {t(locale, 'heartbeatIntervalSeconds')}
          <input
            aria-label={t(locale, 'heartbeatIntervalSeconds')}
            type="number"
            min={1}
            max={300}
            step={1}
            value={draft.heartbeat_interval_seconds}
            onChange={(event) =>
              setDraft((current) => ({
                ...current,
                heartbeat_interval_seconds: Math.max(1, Number(event.target.value) || 1),
              }))
            }
          />
        </label>
      </div>
      <small>{t(locale, 'workerRuntimeCopy')}</small>
      <button type="submit" disabled={saving}>
        <Check size={16} />
        {saving ? t(locale, 'saving') : t(locale, 'saveWorkerDefaults')}
      </button>
    </form>
  );
}

function MobileMePane({
  user,
  notificationPermission,
  secrets,
  pendingCount,
  workers,
  lastSyncedAt,
  nativeVersion,
  apkUpdates,
  apkUrls,
  locale,
  preferences,
  options,
  workerRuntimeDefaults,
  themeMode,
  canAdmin,
  onLocaleChange,
  onThemeModeChange,
  onVoicePreferenceChange,
  onWorkerRuntimeDefaultsChange,
  onNotificationSetup,
  onRestartNotificationGuard,
  onCheckApkUpdate,
  onDownloadApk,
  onCopyApkUrl,
  onLogout,
}: {
  user: User | null;
  notificationPermission: NotificationState;
  secrets: AgentSecret[];
  pendingCount: number;
  workers: Worker[];
  lastSyncedAt: string;
  nativeVersion: NativeAppVersion | null;
  apkUpdates: ApkUpdateStates;
  apkUrls: Record<AndroidDownloadChannelKey, string>;
  locale: LocaleCode;
  preferences: UserPreferences;
  options: AgentHubSettings['options'];
  workerRuntimeDefaults: WorkerRuntimeDefaults;
  themeMode: ThemeMode;
  canAdmin: boolean;
  onLocaleChange: (value: LocaleCode) => Promise<void>;
  onThemeModeChange: (mode: ThemeMode) => void | Promise<void>;
  onVoicePreferenceChange: (values: Partial<UserPreferences>) => Promise<void>;
  onWorkerRuntimeDefaultsChange: (values: Partial<WorkerRuntimeDefaults>) => Promise<void>;
  onNotificationSetup: () => void;
  onRestartNotificationGuard: () => void;
  onCheckApkUpdate: () => void;
  onDownloadApk: (channel: AndroidDownloadChannelKey) => void;
  onCopyApkUrl: (channel: AndroidDownloadChannelKey) => void;
  onLogout: () => void;
}) {
  const onlineWorkers = workers.filter((worker) => worker.status === 'online').length;
  const workerSummary = workers.length > 0 ? pickLocale(locale, `${onlineWorkers}/${workers.length} 在线`, `${onlineWorkers}/${workers.length} online`) : t(locale, 'noWorkers');
  const notificationLabel = notificationPermission === 'granted' ? t(locale, 'notificationGranted') : notificationPermission === 'denied' ? t(locale, 'notificationDenied') : t(locale, 'notificationUnknown');
  const nativeVersionLabel = nativeVersion
    ? t(locale, 'nativeVersion', { version: `${nativeVersion.name}${nativeVersion.code ? ` (${nativeVersion.code})` : ''}` })
    : t(locale, 'webConsoleEnv');
  const updateLabel = (apkUpdate: ApkUpdateState) =>
    apkUpdate.status === 'checking'
      ? t(locale, 'onlineApkChecking')
      : apkUpdate.status === 'ready'
        ? t(locale, 'onlineApkReady', { detail: `${formatFileSize(apkUpdate.sizeBytes)}${apkUpdate.lastModified ? ` · ${formatWhen(apkUpdate.lastModified)}` : ''}` })
        : apkUpdate.status === 'failed'
          ? t(locale, 'onlineApkFailed', { error: apkUpdate.error ?? '' }).trim()
          : t(locale, 'onlineApkIdle');
  return (
    <section className="mobile-panel me-pane" aria-label={t(locale, 'mePane')}>
      <div className="mobile-panel-head">
        <div>
          <p>{user?.role ?? t(locale, 'anonymous')} · AgentHub</p>
          <h2>{t(locale, 'deviceUpdates')}</h2>
        </div>
        <Smartphone size={22} />
      </div>

      <div className="mobile-panel-card me-account-card">
        <div className="me-account-head">
          <UserCircle size={28} />
          <div>
            <strong>{user?.email ?? t(locale, 'notLoggedIn')}</strong>
            <p>{t(locale, 'notificationStatus', { status: notificationLabel, count: pendingCount })}</p>
          </div>
        </div>
        <div className="me-action-row">
          <button type="button" className="message-action-button" onClick={onNotificationSetup}>
            <Bell size={13} />
            {t(locale, 'enableNotifications')}
          </button>
          <button type="button" className="message-action-button" onClick={onRestartNotificationGuard}>
            <Activity size={13} />
            {t(locale, 'restartGuard')}
          </button>
        </div>
      </div>

      <div className="mobile-panel-card me-theme-card">
        <strong>{t(locale, 'appearance')}</strong>
        <p>{t(locale, 'appearanceCopy')}</p>
        <div className="theme-toggle" role="group" aria-label={t(locale, 'appearanceMode')}>
          {(['light', 'dark', 'system'] as ThemeMode[]).map((mode) => (
            <button
              key={mode}
              type="button"
              className={themeMode === mode ? 'selected' : ''}
              aria-pressed={themeMode === mode}
              onClick={() => onThemeModeChange(mode)}
            >
              {themeModeLabel(locale, mode)}
            </button>
          ))}
        </div>
        <PreferencesEditor
          showThemeControl={false}
          themePreference={themeMode}
          locale={locale}
          preferences={preferences}
          options={options}
          onSave={onVoicePreferenceChange}
          onLocaleChange={onLocaleChange}
          onThemeModeChange={async (mode) => onThemeModeChange(mode)}
        />
      </div>

      {canAdmin && (
        <div className="mobile-panel-card me-theme-card">
          <strong>{t(locale, 'workerDefaultsTitle')}</strong>
          <p>{t(locale, 'workerDefaultsCopy')}</p>
          <WorkerRuntimeDefaultsEditor
            locale={locale}
            runtime={workerRuntimeDefaults}
            onSave={onWorkerRuntimeDefaultsChange}
          />
        </div>
      )}

      <div className="me-download-channels">
        <div className="me-download-toolbar" role="group" aria-label={pickLocale(locale, 'Android 客户端更新', 'Android client updates')}>
          <span>{pickLocale(locale, 'Android 客户端', 'Android clients')}</span>
          <button type="button" className="message-action-button" onClick={onCheckApkUpdate} disabled={apkUpdates.webview.status === 'checking' || apkUpdates.native.status === 'checking'}>
            <RefreshCw size={13} />
            {apkUpdates.webview.status === 'checking' || apkUpdates.native.status === 'checking' ? t(locale, 'checking') : t(locale, 'checkUpdate')}
          </button>
        </div>

        <div className="mobile-panel-card me-update-card me-native-download-card">
          <div className="me-download-card-head">
            <strong>{pickLocale(locale, '原生 Workbench 客户端', 'Native Workbench client')}</strong>
            <span>{pickLocale(locale, '推荐', 'Recommended')}</span>
          </div>
          <p>{pickLocale(locale, '面向任务、文件和移动 Workbench 的原生体验', 'Native tasks, files, and mobile Workbench experience')}</p>
          <p>{updateLabel(apkUpdates.native)}</p>
          <p className="me-install-note">{pickLocale(locale, '会作为独立 App 安装，可与当前版共存', 'Installs as a separate app and can coexist with the current app')}</p>
          <small>{apkUrls.native}</small>
          <div className="me-action-row">
            <button type="button" className="message-action-button primary-inline-action" onClick={() => onDownloadApk('native')}>
              <Download size={13} />
              {pickLocale(locale, '安装原生版', 'Install native app')}
            </button>
            <button type="button" className="message-action-button" onClick={() => onCopyApkUrl('native')}>
              <Copy size={13} />
              {t(locale, 'copyAddress')}
            </button>
          </div>
        </div>

        <div className="mobile-panel-card me-update-card">
          <div className="me-download-card-head">
            <strong>{pickLocale(locale, '当前 WebView 客户端', 'Current WebView client')}</strong>
            <span>{pickLocale(locale, '兼容版', 'Compatible')}</span>
          </div>
          <p>{nativeVersionLabel}</p>
          <p>{updateLabel(apkUpdates.webview)}</p>
          <small>{apkUrls.webview}</small>
          <div className="me-action-row">
            <button type="button" className="message-action-button" onClick={() => onDownloadApk('webview')}>
              <Download size={13} />
              {pickLocale(locale, '更新当前版', 'Update current app')}
            </button>
            <button type="button" className="message-action-button" onClick={() => onCopyApkUrl('webview')}>
              <Copy size={13} />
              {t(locale, 'copyAddress')}
            </button>
          </div>
        </div>
      </div>

      <div className="me-status-grid">
        <div className="mobile-panel-card me-metric-card">
          <small>{t(locale, 'workersMetric')}</small>
          <strong>{t(locale, 'workerMetricValue', { summary: workerSummary })}</strong>
          <p>{workers.length > 0 ? workers.map((worker) => worker.machine_name || worker.worker_id).slice(0, 2).join(' / ') : t(locale, 'noWorkerInstall')}</p>
        </div>
        <div className="mobile-panel-card me-metric-card">
          <small>Secrets</small>
          <strong>{pickLocale(locale, `${secrets.length} 个`, `${secrets.length}`)}</strong>
          <p>{secrets.length > 0 ? t(locale, 'secretsMetricCopy') : t(locale, 'secretsEmptyCopy')}</p>
        </div>
        <div className="mobile-panel-card me-metric-card">
          <small>API</small>
          <strong>{t(locale, 'connected')}</strong>
          <p>{lastSyncedAt ? `${t(locale, 'syncing')}：${formatRelative(lastSyncedAt, locale)}` : t(locale, 'waitingFirstSync')}</p>
        </div>
        <div className="mobile-panel-card me-metric-card">
          <small>{t(locale, 'approvalsMetric')}</small>
          <strong>{t(locale, 'countItems', { count: pendingCount })}</strong>
          <p>{pendingCount > 0 ? t(locale, 'handleRequestsInChat') : t(locale, 'noPendingRequests')}</p>
        </div>
      </div>

      <button type="button" className="invite-button" onClick={onLogout}>
        {t(locale, 'logout')}
      </button>
    </section>
  );
}

function SessionLaunchDialog({
  mode,
  draft,
  workers,
  providers,
  launchWorker,
  provider,
  selectedSession,
  canSubmit,
  onChange,
  onClose,
  onOpenAgents,
  onSubmit,
}: {
  mode: LaunchMode;
  draft: SessionLaunchDraft;
  workers: Worker[];
  providers?: ProviderSnapshot[];
  launchWorker?: Worker;
  provider?: ProviderSnapshot;
  selectedSession?: AgentSession;
  canSubmit: boolean;
  onChange: Dispatch<SetStateAction<SessionLaunchDraft>>;
  onClose: () => void;
  onOpenAgents?: () => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => Promise<void>;
}) {
  const backendOptions = workerBackendOptions(launchWorker, providers);
  const workspaceRoots = launchWorker?.workspace_roots ?? [];
  const title = mode === 'fork' ? 'Fork 会话' : '新建会话';
  const controlCaps = providerControlCapabilities(draft.backend, provider);
  return (
    <div className="dialog-backdrop" role="presentation">
      <form className="launch-dialog" role="dialog" aria-modal="true" aria-label={title} onSubmit={onSubmit}>
        <div className="dialog-head">
          <div>
            <p>{mode === 'fork' && selectedSession ? sessionTitle(selectedSession) : '选择节点和 Agent，开始一项新工作'}</p>
            <h2>{title}</h2>
          </div>
          <button type="button" className="icon-button" aria-label="关闭" onClick={onClose}>
            <X size={17} />
          </button>
        </div>

        <div className="launch-grid">
          <label>
            Worker
            <select
              aria-label="Worker"
              value={draft.worker_id}
              onChange={(event) => {
                const worker = workers.find((item) => item.worker_id === event.target.value);
                onChange({
                  ...draft,
                  worker_id: event.target.value,
                  backend: workerBackendOptions(worker, providers)[0]?.toLowerCase() ?? draft.backend,
                  workspace_root: worker?.workspace_roots[0] ?? draft.workspace_root,
                });
              }}
            >
              {workers.length === 0 && <option value="">暂无 worker</option>}
              {workers.map((worker) => (
                <option value={worker.worker_id} key={worker.worker_id}>
                  {worker.worker_id}
                </option>
              ))}
            </select>
          </label>
          <label>
            Backend
            <select
              aria-label="Backend"
              value={draft.backend}
              onChange={(event) =>
                onChange((current) => ({
                  ...current,
                  backend: event.target.value,
                  model: '',
                  sandbox_mode: '',
                  approval_mode: '',
                  permission_mode: '',
                  effort: '',
                  agent: '',
                  thinking: '',
                  yolo: false,
                }))
              }
            >
              {backendOptions.map((backend) => (
                <option value={backend.toLowerCase()} key={backend}>
                  {backendLabel(backend, providers)}
                </option>
              ))}
            </select>
          </label>
          <label>
            Workspace
            <input
              aria-label="Workspace"
              list="workspace-roots"
              value={draft.workspace_root}
              onChange={(event) => onChange((current) => ({ ...current, workspace_root: event.target.value }))}
            />
            <datalist id="workspace-roots">
              {workspaceRoots.map((root) => (
                <option value={root} key={root} />
              ))}
            </datalist>
          </label>
          <label>
            Namespace
            <input
              aria-label="Namespace"
              value={draft.namespace}
              onChange={(event) => onChange((current) => ({ ...current, namespace: event.target.value }))}
            />
          </label>
          <label>
            标题
            <input
              aria-label="标题"
              value={draft.title}
              onChange={(event) => onChange((current) => ({ ...current, title: event.target.value }))}
              placeholder={mode === 'fork' ? 'Fork 后的新会话名' : '可选'}
            />
          </label>
          {controlCaps.model ? (
            <label>
              模型
              <select
                aria-label="Launch 模型"
                value={draft.model}
                onChange={(event) => onChange((current) => ({ ...current, model: event.target.value }))}
              >
                <option value="">default</option>
                {provider?.models?.map((model) => (
                  <option value={model.id} key={model.id}>
                    {model.label ?? model.id}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {controlCaps.sandbox_mode ? (
            <label>
              沙箱
              <select
                aria-label="Launch 沙箱"
                value={draft.sandbox_mode}
                onChange={(event) => onChange((current) => ({ ...current, sandbox_mode: event.target.value }))}
              >
                <option value="">default</option>
                {modeOptions(provider, 'sandbox_mode', ['read-only', 'workspace-write', 'danger-full-access']).map((value) => (
                  <option value={value} key={value}>
                    {value}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {controlCaps.approval_mode ? (
            <label>
              审批
              <select
                aria-label="Launch 审批"
                value={draft.approval_mode}
                onChange={(event) => onChange((current) => ({ ...current, approval_mode: event.target.value }))}
              >
                <option value="">default</option>
                {modeOptions(provider, 'approval_mode', ['never', 'on-request', 'on-failure', 'untrusted']).map((value) => (
                  <option value={value} key={value}>
                    {value}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {controlCaps.effort ? (
            <label>
              推理强度
              <select
                aria-label="Launch 推理强度"
                value={draft.effort}
                onChange={(event) => onChange((current) => ({ ...current, effort: event.target.value }))}
              >
                <option value="">default</option>
                {modeOptions(provider, 'effort', ['low', 'medium', 'high']).map((value) => (
                  <option value={value} key={value}>
                    {value}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
        </div>

        <label className="launch-prompt">
          {mode === 'fork' ? 'Fork 目标' : '初始 Prompt'}
          <textarea
            aria-label={mode === 'fork' ? 'Fork 目标' : '初始 Prompt'}
            value={draft.prompt}
            onChange={(event) => onChange((current) => ({ ...current, prompt: event.target.value }))}
            rows={5}
            placeholder={mode === 'fork' ? '说明新 fork 要继续做什么' : '输入新 session 的第一条指令'}
          />
        </label>

        <div className="launch-options">
          {controlCaps.yolo ? (
            <label className="toggle-row">
              <input
                type="checkbox"
                checked={draft.yolo}
                onChange={(event) => onChange((current) => ({ ...current, yolo: event.target.checked }))}
              />
              Yolo
            </label>
          ) : null}
          {controlCaps.permission_mode ? (
            <label>
              权限策略
              <select
                aria-label="Launch 权限策略"
                value={draft.permission_mode}
                onChange={(event) => onChange((current) => ({ ...current, permission_mode: event.target.value }))}
              >
                <option value="">default</option>
                {modeOptions(provider, 'permission_mode', ['default', 'auto', 'plan', 'dontAsk', 'bypassPermissions']).map((value) => (
                  <option value={value} key={value}>
                    {value}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {controlCaps.interaction_bridge ? (
            <label>
              交互桥
              <select
                aria-label="Launch 交互桥"
                value={draft.interaction_bridge}
                onChange={(event) => onChange((current) => ({ ...current, interaction_bridge: event.target.value }))}
              >
                <option value="">default</option>
                {modeOptions(provider, 'interaction_bridge', ['compatibility', 'tmux', 'psmux']).map((value) => (
                  <option value={value} key={value}>
                    {value}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          {controlCaps.thinking ? (
            <label>
              思考
              <select
                aria-label="Launch 思考"
                value={draft.thinking}
                onChange={(event) => onChange((current) => ({ ...current, thinking: event.target.value }))}
              >
                <option value="">default</option>
                <option value="true">on</option>
                <option value="false">off</option>
              </select>
            </label>
          ) : null}
        </div>

        <div className="dialog-actions">
          {onOpenAgents ? (
            <button type="button" className="secondary-action launch-open-agents-link" onClick={onOpenAgents}>
              <Plug size={14} aria-hidden="true" />
              接入自定义 Agent / 网关
            </button>
          ) : null}
          <button type="button" className="secondary-action" onClick={onClose}>
            取消
          </button>
          <button type="submit" disabled={!canSubmit || !draft.worker_id || !draft.workspace_root || !draft.prompt.trim()}>
            {mode === 'fork' ? '创建 Fork' : '创建会话'}
          </button>
        </div>
      </form>
    </div>
  );
}

function IslandConsole({
  locale,
  user,
  activeSpace,
  sessions,
  selectedSession,
  selectedId,
  setSelectedId,
  composerRef,
  notice,
  titleDraft,
  setTitleDraft,
  controlsDraft,
  setControlsDraft,
  replyBlockedReason,
  canReply,
  onRefresh,
  onSubmitReply,
  onRename,
  onControls,
  permissions,
  onPermission,
  onOpenFullConsole,
}: {
  locale: LocaleCode;
  user: User | null;
  activeSpace: SpaceSummary | null;
  sessions: AgentSession[];
  selectedSession?: AgentSession;
  selectedId: string | null;
  setSelectedId: (value: string) => void;
  composerRef: React.RefObject<ReplyComposerHandle>;
  notice: string;
  titleDraft: string;
  setTitleDraft: (value: string) => void;
  controlsDraft: ControlsDraft;
  setControlsDraft: Dispatch<SetStateAction<ControlsDraft>>;
  replyBlockedReason: string;
  canReply: boolean;
  onRefresh: () => Promise<void>;
  onSubmitReply: (input: ReplyComposerSubmitInput) => Promise<void>;
  onRename: (event: FormEvent<HTMLFormElement>) => Promise<void>;
  onControls: (event: FormEvent<HTMLFormElement>) => Promise<void>;
  permissions: AgentPermission[];
  onPermission: (
    permissionId: string,
    action: PermissionAction,
    response?: Record<string, unknown>,
  ) => Promise<void>;
  onOpenFullConsole: () => void;
}) {
  const actionableSessions = sessions
    .filter((session) => ['needs_reply', 'running', 'queued', 'ready'].includes(session.status))
    .slice(0, 5);
  const compactSessions = actionableSessions.length > 0 ? actionableSessions : sessions.slice(0, 5);
  const messages = selectedSession ? latestMessages(selectedSession).slice(-3) : [];

  return (
    <main className="island-shell text-ink bg-paper">
      <header className="island-topbar">
        <div className="brand-row">
          <AgentHubBrandMark size={20} />
          <span>AgentHub Island</span>
        </div>
        <div className="topbar-actions">
          {activeSpace ? <span className="role-chip island-space-name" title={activeSpace.name}>{activeSpace.name}</span> : null}
          {user && <span className="role-chip">{user.role}</span>}
          <button className="icon-button" title={t(locale, 'refresh')} onClick={onRefresh}>
            <RefreshCw size={16} />
          </button>
          <button className="icon-button" aria-label={pickLocale(locale, '打开完整控制台', 'Open full console')} onClick={onOpenFullConsole}>
            <TerminalSquare size={16} />
            <span>{pickLocale(locale, '打开完整控制台', 'Open full console')}</span>
          </button>
        </div>
      </header>

      <section className="island-session-strip" aria-label="Island sessions">
        {compactSessions.map((session) => (
          <button
            key={session.session_id}
            className={`island-session-chip ${session.session_id === selectedId ? 'selected' : ''}`}
            onClick={() => setSelectedId(session.session_id)}
          >
            <span className={`status-dot ${statusClass(session.status)}`} />
            <span>
              <strong>{sessionTitle(session)}</strong>
              <small>{backendLabel(session.backend)} · {statusLabel(session.status, locale)}</small>
            </span>
          </button>
        ))}
        {compactSessions.length === 0 && <p className="empty">{pickLocale(locale, '暂无会话', 'No sessions yet')}</p>}
      </section>

      {selectedSession ? (
        <section className="island-detail">
          <div className="island-title-row">
            <div>
              <p>{selectedSession.backend} · {selectedSession.namespace}</p>
              <h1>{sessionTitle(selectedSession)}</h1>
            </div>
            <span className={`state-pill ${statusClass(selectedSession.status)}`}>{statusLabel(selectedSession.status, locale)}</span>
          </div>

          <section className="island-activity" aria-label="Activity">
            <strong>{selectedSession.activity_summary || selectedSession.last_message || '当前空闲'}</strong>
            <small>{formatWhen(selectedSession.last_activity_at) || selectedSession.project_name}</small>
          </section>

          <IslandReplyComposer
            ref={composerRef}
            sessionId={selectedSession.session_id}
            locale={locale}
            canReply={canReply}
            replyBlockedReason={replyBlockedReason}
            notice={notice}
            onSubmitReply={onSubmitReply}
          />

          <section className="island-transcript" aria-label="Recent transcript">
            <span className="timeline-order">最新在下</span>
            {messages.length > 0 ? (
              messages.map((message, index) => (
                <article className="message-line" key={`${String(message.role)}-${index}`}>
                  <strong>{String(message.role ?? 'message')}</strong>
                  <p>{compactText(String(message.text ?? ''), 260)}</p>
                </article>
              ))
            ) : (
              <p>{selectedSession.last_message || selectedSession.activity_summary || pickLocale(locale, '暂无会话摘要', 'No session summary yet')}</p>
            )}
          </section>

          {permissions.length > 0 && (
            <section className="permission-stack" aria-label="Island pending permissions">
              {permissions.map((permission) => (
                <article className="permission-card" key={permission.permission_id}>
                  <div>
                    <strong>{permission.title}</strong>
                    <p>{permission.description || permission.kind}</p>
                  </div>
                  <PermissionActions permission={permission} onPermission={onPermission} compact />
                </article>
              ))}
            </section>
          )}

          <form className="island-rename" onSubmit={onRename}>
            <label>
              {pickLocale(locale, '会话标题', 'Session title')}
              <input
                aria-label="Island session title"
                name="custom_title"
                value={titleDraft}
                onChange={(event) => setTitleDraft(event.target.value)}
                disabled={!canOperate(user)}
              />
            </label>
            <button type="submit" aria-label={pickLocale(locale, '保存会话标题', 'Save session title')} disabled={!canOperate(user)}>
              <Save size={15} />
            </button>
          </form>

          <form className="island-controls" onSubmit={onControls}>
            <label>
              {pickLocale(locale, '模型', 'Model')}
              <input
                aria-label="Island model"
                value={controlsDraft.model}
                onChange={(event) => setControlsDraft((current) => ({ ...current, model: event.target.value }))}
                disabled={!canOperate(user)}
              />
            </label>
            <label className="toggle-row">
              <input
                aria-label="Island yolo"
                type="checkbox"
                checked={controlsDraft.yolo}
                onChange={(event) => setControlsDraft((current) => ({ ...current, yolo: event.target.checked }))}
                disabled={!canOperate(user)}
              />
              Yolo
            </label>
            <button type="submit" disabled={!canOperate(user)}>
              <Check size={15} />
              {pickLocale(locale, '保存', 'Save')}
            </button>
          </form>

        </section>
      ) : (
        <div className="empty-detail">{pickLocale(locale, '选择会话开始', 'Select a session to begin')}</div>
      )}
    </main>
  );
}

function PendingInteractionCard({
  permission,
  onPermission,
}: {
  permission: AgentPermission;
  onPermission: (
    permissionId: string,
    action: PermissionAction,
    response?: Record<string, unknown>,
  ) => Promise<void>;
}) {
  const planText = permissionPlanText(permission);
  const isPlanExit = permission.kind === 'plan_exit' || interactionKind(permission) === 'codex_plan_exit';
  return (
    <article
      className={`permission-card ${isPlanExit ? 'plan-exit-card' : ''}`}
      data-permission-id={permission.permission_id}
    >
      <div>
        <strong>{permission.title}</strong>
        <p>{permission.description || permission.kind}</p>
        {planText && (
          <details className="timeline-detail plan-exit-detail" open>
            <summary>计划内容</summary>
            <TimelineText text={planText} />
          </details>
        )}
        {permission.detail?.command ? <code>{String(permission.detail.command)}</code> : null}
      </div>
      <PermissionActions permission={permission} onPermission={onPermission} />
    </article>
  );
}

function PermissionActions({
  permission,
  onPermission,
  compact = false,
}: {
  permission: AgentPermission;
  onPermission: (
    permissionId: string,
    action: PermissionAction,
    response?: Record<string, unknown>,
  ) => Promise<void>;
  compact?: boolean;
}) {
  const questions = requestUserInputQuestions(permission);
  if (questions.length > 0) {
    return (
      <QuestionAnswerForm
        questions={questions}
        compact={compact}
        onDeny={() => onPermission(permission.permission_id, 'deny')}
        onSubmit={(response) => void onPermission(permission.permission_id, 'answer', response)}
      />
    );
  }
  const choices = permissionChoices(permission);
  if (choices.length > 0) {
    return (
      <div className="permission-actions choice-actions">
        {choices.map((choice) => (
          <button
            key={choice.id}
            type="button"
            className="primary"
            onClick={() => onPermission(permission.permission_id, 'answer', { choice: choice.id, label: choice.label })}
          >
            {choice.label}
          </button>
        ))}
        {!compact && (
          <button type="button" onClick={() => onPermission(permission.permission_id, 'deny')}>
            暂不处理
          </button>
        )}
      </div>
    );
  }
  return (
    <div className="permission-actions">
      <button type="button" onClick={() => onPermission(permission.permission_id, 'deny')}>
        拒绝
      </button>
      <button className="primary" type="button" onClick={() => onPermission(permission.permission_id, 'allow')}>
        批准
      </button>
    </div>
  );
}

function Panel({
  title,
  icon,
  children,
  defaultOpen = true,
}: {
  title: string;
  icon: React.ReactNode;
  children: React.ReactNode;
  defaultOpen?: boolean;
}) {
  const [isOpen, setIsOpen] = useState(defaultOpen);
  const [bodyMounted, setBodyMounted] = useState(
    () => defaultOpen || !detectIsRealBrowserViewport(),
  );
  useEffect(() => {
    if (bodyMounted) return undefined;
    if (isOpen) {
      setBodyMounted(true);
      return undefined;
    }
    if (typeof window === 'undefined' || typeof window.requestAnimationFrame !== 'function') {
      setBodyMounted(true);
      return undefined;
    }
    const raf = window.requestAnimationFrame(() => {
      startTransition(() => {
        setBodyMounted(true);
      });
    });
    return () => window.cancelAnimationFrame(raf);
  }, [bodyMounted, isOpen]);
  children = isOpen || bodyMounted ? children : null;

  return (
    <section className={`rail-panel ${isOpen ? 'is-open' : ''}`}>
      <button
        type="button"
        className="rail-panel-summary"
        aria-expanded={isOpen}
        onClick={() => {
          setBodyMounted(true);
          setIsOpen((open) => !open);
        }}
      >
        <span>
          {icon}
          {title}
        </span>
        <ChevronDown size={15} />
      </button>
      <div className="rail-panel-body">
        {children}
      </div>
    </section>
  );
}

function InviteUserDialog({
  draft,
  created,
  onChange,
  onClose,
  onCopy,
  onSubmit,
}: {
  draft: InviteDraft;
  created: InviteCreated | null;
  onChange: Dispatch<SetStateAction<InviteDraft>>;
  onClose: () => void;
  onCopy: (value: string, message: string) => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => Promise<void>;
}) {
  const inviteLink = created
    ? `${window.location.origin}/invite#token=${encodeURIComponent(created.invite_token)}`
    : '';

  return (
    <div className="dialog-backdrop" role="presentation">
      <form
        className="launch-dialog invite-user-dialog"
        role="dialog"
        aria-label="邀请用户"
        aria-modal="true"
        onSubmit={onSubmit}
      >
        <div className="dialog-head">
          <div>
            <p>创建一次性邀请 token，用户接受后进入当前空间</p>
            <h2>邀请用户</h2>
          </div>
          <button type="button" className="icon-button" aria-label="关闭" onClick={onClose}>
            <X size={17} />
          </button>
        </div>
        <div className="launch-grid">
          <label>
            邀请邮箱
            <input
              aria-label="邀请邮箱"
              type="email"
              value={draft.email}
              autoFocus
              onChange={(event) => onChange((current) => ({ ...current, email: event.target.value }))}
              placeholder="teammate@example.com"
              required
            />
          </label>
          <label>
            邀请角色
            <select
              aria-label="邀请角色"
              value={draft.role}
              onChange={(event) =>
                onChange((current) => ({ ...current, role: event.target.value as InviteRole }))
              }
            >
              <option value="operator">operator</option>
              <option value="admin">admin</option>
              <option value="viewer">viewer</option>
            </select>
          </label>
          <label>
            有效期小时
            <input
              aria-label="有效期小时"
              type="number"
              min="1"
              value={draft.expires_in_hours}
              onChange={(event) =>
                onChange((current) => ({ ...current, expires_in_hours: event.target.value }))
              }
            />
          </label>
        </div>
        {created && (
          <div className="invite-result">
            <strong>{created.email}</strong>
            <small>
              {created.role} · 过期时间 {formatWhen(created.expires_at)}
            </small>
            <code>{created.invite_token}</code>
            <div className="invite-result-actions">
              <button type="button" className="secondary-action" onClick={() => onCopy(created.invite_token, '邀请 token 已复制')}>
                <Copy size={15} />
                复制 token
              </button>
              <button type="button" className="secondary-action" onClick={() => onCopy(inviteLink, '邀请链接已复制')}>
                <Users size={15} />
                复制链接
              </button>
            </div>
          </div>
        )}
        <div className="dialog-actions">
          <button type="button" className="secondary-action" onClick={onClose}>
            关闭
          </button>
          <button type="submit" className="primary-top-action">
            创建邀请
          </button>
        </div>
      </form>
    </div>
  );
}

function WorkerInstallDialog({
  draft,
  enrollment,
  canSubmit,
  onChange,
  onClose,
  onSubmit,
}: {
  draft: WorkerInstallDraft;
  enrollment: WorkerEnrollmentCreated | null;
  canSubmit: boolean;
  onChange: Dispatch<SetStateAction<WorkerInstallDraft>>;
  onClose: () => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => Promise<void>;
}) {
  const commands = enrollment ? workerInstallCommands(draft, enrollment) : '';
  return (
    <div className="dialog-backdrop" role="presentation">
      <form className="launch-dialog worker-install-dialog" role="dialog" aria-modal="true" aria-label="添加 Worker" onSubmit={onSubmit}>
        <div className="dialog-head">
          <div>
            <p>将 Windows、macOS 或 Linux 机器连接到你的工作区</p>
            <h2>添加 Worker</h2>
          </div>
          <button type="button" className="icon-button" aria-label="关闭" onClick={onClose}>
            <X size={17} />
          </button>
        </div>
        <div className="launch-grid">
          <label>
            Worker ID
            <input
              aria-label="Worker ID"
              value={draft.worker_id}
              onChange={(event) =>
                onChange((current) => ({
                  ...current,
                  worker_id: event.target.value,
                  label: current.label || event.target.value,
                }))
              }
            />
          </label>
          <label>
            标签
            <input
              aria-label="Worker 标签"
              value={draft.label}
              onChange={(event) => onChange((current) => ({ ...current, label: event.target.value }))}
            />
          </label>
          <label>
            OS
            <select
              aria-label="Worker OS"
              value={draft.os}
              onChange={(event) =>
                onChange((current) => ({
                  ...current,
                  os: event.target.value as WorkerInstallDraft['os'],
                  workspace_roots:
                    event.target.value === 'macos' && ['C:/Work', '/srv/work'].includes(current.workspace_roots.trim())
                      ? ''
                      : current.workspace_roots,
                }))
              }
            >
              <option value="windows">Windows</option>
              <option value="linux">Linux</option>
              <option value="macos">macOS</option>
            </select>
          </label>
          <label>
            连接方式
            <select
              aria-label="Worker 连接方式"
              value={draft.connection_mode}
              onChange={(event) =>
                onChange((current) => ({
                  ...current,
                  connection_mode: event.target.value as ConnectionMode,
                }))
              }
            >
              <option value="private">private</option>
              <option value="public_relay">public_relay</option>
            </select>
          </label>
          <label>
            API URL
            <input
              aria-label="Worker API URL"
              value={draft.api_url}
              onChange={(event) => onChange((current) => ({ ...current, api_url: event.target.value }))}
            />
          </label>
          <label>
            Token 有效期
            <input
              aria-label="Worker token 有效期"
              type="number"
              min={1}
              max={720}
              value={draft.expires_in_hours}
              onChange={(event) => onChange((current) => ({ ...current, expires_in_hours: Number(event.target.value) || 24 }))}
            />
          </label>
          <label className="launch-prompt">
            Workspace Roots
            <textarea
              aria-label="Workspace Roots"
              rows={3}
              value={draft.workspace_roots}
              onChange={(event) => onChange((current) => ({ ...current, workspace_roots: event.target.value }))}
              placeholder="每行一个路径，或用分号分隔"
            />
          </label>
          <label className="launch-prompt">
            Session Roots
            <textarea
              aria-label="Session Roots"
              rows={3}
              value={draft.session_roots}
              onChange={(event) => onChange((current) => ({ ...current, session_roots: event.target.value }))}
              placeholder="可选。默认会自动扫描 .codex/.claude/.kimi/.local/share/opencode"
            />
          </label>
        </div>
        <div className="launch-options worker-backend-options">
          {(['codex', 'claude', 'kimi', 'opencode'] as const).map((backend) => (
            <label className="toggle-row" key={backend}>
              <input
                type="checkbox"
                checked={draft.reachable_backends[backend]}
                onChange={(event) =>
                  onChange((current) => ({
                    ...current,
                    reachable_backends: {
                      ...current.reachable_backends,
                      [backend]: event.target.checked,
                    },
                  }))
                }
              />
              {backendLabel(backend)}
            </label>
          ))}
        </div>
        <p className="worker-auto-cli-note">
          Worker 启动后会自动检测本机已安装的全部 CLI（Codex / Claude / Antigravity / DSH / Grok / Gemini / Kimi / OpenCode / Pi / Qwen / WorkBuddy）及 ~/.agenthub/adapters 自定义插件。
        </p>
        {enrollment && (
          <div className="worker-install-output">
            <strong>安装命令</strong>
            <p>{workerInstallSummary(draft)}</p>
            <textarea aria-label="安装命令" readOnly rows={10} value={commands} />
            <p>Enrollment token 只在这里显示一次。安装命令会先下载 worker bundle，再把真正的 worker token 落到 `.runtime`，之后重启直接复用。</p>
          </div>
        )}
        <div className="dialog-actions">
          <button type="button" className="secondary-action" onClick={onClose}>
            关闭
          </button>
          <button
            type="submit"
            disabled={
              !canSubmit
              || !draft.worker_id.trim()
              || !draft.api_url.trim()
              || splitMultiPathInput(draft.workspace_roots).length === 0
              || workerInstallBackends(draft).length === 0
            }
          >
            生成安装命令
          </button>
        </div>
      </form>
    </div>
  );
}

export default App;
