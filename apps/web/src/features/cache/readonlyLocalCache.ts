import { useSyncExternalStore } from 'react';
import { flushSync } from 'react-dom';
import type { AgentSession, AgentTimelineItem } from '@agenthub/protocol';

// ============================================================================
// §1 & §2 Canonical Constants, Prefixes, & Lock Hierarchy Names (v30.0)
// ============================================================================

export const RO_CACHE_DB_NAME = 'agenthub_readonly_cache_v1';
export const RO_CACHE_DB_VERSION = 1;
export const RO_STORE_KEYRINGS = 'keyrings';
export const RO_STORE_RECORDS = 'records';
export const RO_INDEX_BY_SCOPE = 'by_scope';

export const RO_KEY_META = '__meta__';
export const RO_KEY_KEYRING = '__keyring__';
export const RO_KEY_PROBE = '__probe__';
export const RO_KEY_PROBE_REC = '__probe_rec__';

export const MAX_SCOPES = 3;
export const MAX_SESSIONS_PER_VIEW = 5_000;
export const MAX_TIMELINES_PER_SCOPE = 20;
export const MAX_TIMELINE_ITEMS = 200;
export const MAX_TIMELINE_UTF8_BYTES = 262_144;
export const CACHE_TTL_MS = 604_800_000; // 7 days
export const POLICY_TIMEOUT_MS = 1_500;
export const AUTH_TRANSPORT_LOCK_TIMEOUT_MS = 8_000;
export const LOCKLESS_SLOT_EXPIRY_MS = 30_000;
export const LEDGER_FIFO_CAP = 512;

// Strict outer -> inner lock hierarchy: L1 -> L2 -> L3 (NEVER reverse, NEVER upgrade!)
export const LOCK_L1_ANY_PUB = 'agenthub.ro-cache-any-pub.v2';
export const LOCK_L2_SCOPE_PUB_PREFIX = 'agenthub.ro-cache-scope-pub.v2:';
export const LOCK_L3_VIS_REGISTRY = 'agenthub.ro-cache-vis-registry.v2';
export const LOCK_READER_ALIVE_PREFIX = 'agenthub.ro-cache-reader-alive.v2:';
export const LOCK_MIRROR_WRITER = 'agenthub.ro-cache-mirror-writer.v2';
export const LOCK_AUTH_TRANSPORT_PREFIX = 'agenthub.auth-transport.v2:';

// Exact canonical literal localStorage / sessionStorage / BroadcastChannel keys
export const LS_ADMIN_DISABLE = 'agenthub.disable-ro-cache.v1';
export const LS_LEGACY_WIPE_PENDING_V1 = 'agenthub.ro-cache-wipe-pending.v1';
export const LS_MIN_VALID_GEN_MIRROR = 'agenthub.ro-cache-min-valid-gen.v2';
export const LS_LOGIN_HWM_MIRROR = 'agenthub.ro-cache-login-hwm.v2';
export const LS_AUTH_TRANSITION_FLOOR_MIRROR = 'agenthub.auth-transition-floor.v2';

export const LS_RETIRE_OP_PREFIX = 'agenthub.ro-cache-retire-op.';
export const LS_HIDE_ACK_PREFIX = 'agenthub.ro-cache-hide-ack.';
export const LS_READER_REG_PREFIX = 'agenthub.ro-cache-reader-reg.v2:';
export const LS_EVICT_OP_PREFIX = 'agenthub.ro-cache-evict-op.';
export const LS_SCOPE_EVICT_WAIT_PREFIX = 'agenthub.ro-cache-scope-evict-wait.';
export const LS_SCOPE_HIDE_ACK_PREFIX = 'agenthub.ro-cache-scope-hide-ack.';

export const LS_AUTH_TAB_SLOT_PREFIX = 'agenthub.auth-tab-slot.v3:';
export const LS_LOCAL_SIGN_OUT_V2 = 'agenthub.local-sign-out.v2';
export const SS_LOCAL_SIGN_OUT_V1 = 'agenthub.local-sign-out.v1';
export const BC_CTRL_CHANNEL = 'agenthub.ro-cache-ctrl.v2';

export const EMPTY_TD2_TIMELINE_DIGEST =
  'td2_4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945';

declare global {
  interface Window {
    __AGENTHUB_DISABLE_RO_CACHE__?: boolean;
    __AGENTHUB_REQUIRE_WEB_LOCKS_FOR_COOKIE__?: boolean;
    __AGENTHUB_RO_CACHE_DEBUG__?: ReadonlyCacheDebugBridge;
  }
}

// ============================================================================
// Type Definitions
// ============================================================================

export type CredentialSelectedHeader = 'bearer' | 'cookie' | 'none' | 'unknown';
export type AuthenticatedActorModeHeader =
  | 'cookie'
  | 'pat'
  | 'worker'
  | 'unauthenticated'
  | 'unknown';

export interface AuthProvenanceEcho {
  status: number;
  credentialSelected: CredentialSelectedHeader;
  authenticatedActorMode: AuthenticatedActorModeHeader;
  inboundCookieTag: string; // 64-hex | 'none' | 'unknown'
  headersValid: boolean;
  dispatchSettlementId: string | null;
  dispatchContext?: RequestDispatchCapture | null;
}

export interface PrecomputedWarmScopeIdsV2 {
  keyId: string;
  installedGen: number;
  normalizedOrigin: string;
  userId: string;
  spaceId: string;
  scopeHash: string;
  scopeEpoch: number;
  manRecId: string;
  actId: string;
  arcId: string;
}

export interface RequestDispatchCapture {
  reqTransitionFloor: number;
  dispatchLoginEpochBound: number;
  reqScopeRev: number;
  reqRequestedSpaceId: string | null;
  dispatchSettlementId: string | null;
  hintActiveSpaceId?: string | null;
  hasBoundSession?: boolean;
  precomputedScopeIdsPromise?: Promise<PrecomputedWarmScopeIdsV2 | null> | null;
}

export interface WebPolicyBinding {
  normalizedOrigin: string;
  userId: string;
  activeSessionTag: string | null;
  authTransitionSeq: number;
  allocFenceRev: number;
  liveDataEpoch: number;
  installedGen: number | null;
  activeSpaceId: string | null;
  durableScopeRev: number;
}

export type PolicyDecisionKind =
  | 'local_admin_disable'
  | 'remote_policy_disable'
  | 'allowed'
  | 'memory_noop';

export interface SourceOwnerV2 {
  normalizedOrigin: string;
  userId: string;
  spaceId: string;
  scopeHash: string;
  reqDurableScopeRev: number;
  sessionTag: string;
  authTransitionSeq: number;
  installedGen: number;
  allocFenceRev: number;
  liveDataEpoch: number;
  startScopeEpoch: number;
  reqStartManifestRev: number;
}

export interface UnsettledRetireOpEntry {
  retireOpId: string;
  minValidGen: number;
  participantReaderIds: string[];
}

export interface SettledRetireOpEntry {
  retireOpId: string;
  minValidGen: number;
  settledAtMs: number;
}

export interface UnsettledScopeEvictNotif {
  evictOpId: string;
  sourceOwner: SourceOwnerV2;
  minScopeEpoch: number;
  minManifestRev: number;
  participantReaderIds: string[];
}

export interface DurableSignedOutWitnessV2 {
  state: 'pending' | 'failed' | 'complete';
  settlementId: string | null;
  settledInboundCookieTag: string | null;
  updatedAtMs: number;
  settledAtMs?: number;
}

export interface CacheMetaV2 {
  schemaVersion: 2;
  boundSessionTag: string | null;
  boundUserId: string | null;
  boundNormalizedOrigin: string | null;
  boundAtLoginEpoch: number;
  loginEpoch: number;
  authTransitionSeq: number;
  minValidGen: number;
  allocFenceRev: number;
  liveDataEpoch: number;
  installedGen: number | null;
  activeSpaceId: string | null;
  durableScopeRev: number;
  retiredSessionTags: string[];
  legacyWipeV1Migrated: boolean;
  durableSignedOutState: DurableSignedOutWitnessV2 | null;
  scopeLruOrder: Array<{ scopeHash: string; spaceId: string; lastUsedAtMs: number }>;
  retiredScopeEpochs: Record<string, number>;
  liveManifestRevByScope: Record<string, number>;
  corruptDisabledScopes: Record<string, boolean>;
  durableParentHashByChildByScope: Record<string, Record<string, string>>;
  durableDeletedHashesByScope: Record<string, string[]>;
  unsettledRetireOps: UnsettledRetireOpEntry[];
  settledRetireOpIds: SettledRetireOpEntry[];
  unsettledScopeEvictNotifs: UnsettledScopeEvictNotif[];
  settledScopeEvictOpIds: string[];
  appliedEvictOpIdsByScope: Record<string, string[]>;
  escalatedEvictOpIds: string[];
}

export interface StoredKeyringV2 {
  schemaVersion: 2;
  keyId: string;
  installedGen: number;
  installedAtLoginEpoch: number;
  installedLiveEpoch: number;
  aesKey: CryptoKey;
  hmacKey: CryptoKey;
}

export interface EncryptedRecordRowV2 {
  pk: string;
  scopeHash: string;
  recordId: string;
  keyId: string;
  installedGen: number;
  scopeEpoch: number;
  encRev: number;
  iv: Uint8Array;
  ciphertext: Uint8Array;
  savedAtMs: number;
}

export interface AclRevokedTombstoneEntryV2 {
  revokedAtManifestRev: number;
  revocationProofKind: 'inbox_token' | 'concrete_error_no_token';
  revokedTokenDigest: string | null;
}

export interface QuarantinedTimelineMetaV2 {
  sessionId: string;
  sessionHash: string;
  recordId: string;
  storedTimelineDigest: string;
  storedMaxSeq: number;
  storedValidationCursor: string;
  savedAtMs: number;
}

export interface TimelineInventoryItemV2 {
  sessionId: string;
  sessionHash: string;
  recordId: string;
  lastAccessedAtMs: number;
  savedAtMs: number;
  sealedComplete: boolean;
  hasOlder: boolean;
  storedTimelineDigest: string;
  storedMaxSeq: number;
  storedValidationCursor: string;
  oldestCreatedAt: string;
  oldestSeq: number;
}

export interface CachedCheckpointHeaderHintV2 {
  inboxCursor: string;
  aclToken: string;
  savedAtMs: number;
}

export interface ScopeManifestV2 {
  schemaVersion: 2;
  manifestRev: number;
  scopeEpoch: number;
  continuityToken: string;
  activeCheckpointRecordId: string | null;
  archivedCheckpointRecordId: string | null;
  activeCheckpointHeader?: CachedCheckpointHeaderHintV2 | null;
  archivedCheckpointHeader?: CachedCheckpointHeaderHintV2 | null;
  timelinesBySessionId: Record<string, TimelineInventoryItemV2>;
  quarantinedTimelines: Record<string, QuarantinedTimelineMetaV2>;
  aclRevokedSessionTombstones: Record<string, AclRevokedTombstoneEntryV2>;
  lastOpId: string | null;
  savedAtMs: number;
}

export interface CachedInboxCheckpointV2 {
  schemaVersion: 2;
  archivedView: boolean;
  paginationComplete: boolean;
  savedAtMs: number;
  inboxCursor: string;
  aclToken: string;
  items: CachedSessionSummaryV2[];
}

export interface CachedSessionFastModeV2 {
  state: 'enabled' | 'disabled' | 'unavailable' | 'unknown';
  supported: boolean;
  service_tier: string | null;
  reasoning_effort: string | null;
  observed_at: string | null;
  error_code: string | null;
  error_text: string | null;
}

export interface CachedSessionSummaryV2 {
  space_id: string | null;
  session_id: string;
  backend: string;
  worker_id: string;
  workspace_root: string;
  project_name: string;
  namespace: string;
  mode: string;
  runtime_session_ref: string;
  status: string;
  session_role: 'primary' | 'subagent';
  parent_session_id: string | null;
  subagent_role: string | null;
  execution_status: string;
  execution_status_source: string;
  execution_status_seq: number;
  execution_status_observed_at: string | null;
  attention_status: string;
  attention_reason: string;
  attention_revision: number;
  attention_changed_at: string | null;
  title: string;
  display_title: string;
  custom_title: string | null;
  heuristic_title: string | null;
  llm_title: string | null;
  activity_summary: string;
  last_message: string;
  last_activity_at: string | null;
  last_role: string;
  controls: Record<string, string | boolean>;
  runtime_metadata: { fast_mode?: CachedSessionFastModeV2 };
  metadata: Record<string, never>;
  archived_at: string | null;
  updated_at: string;
  latest_session_id?: string | null;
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

export interface CachedTimelineItemV2 {
  session_id: string;
  seq: number;
  item_type: string;
  role: string | null;
  text: string;
  tool_call_id: string | null;
  tool_name: string | null;
  status: string | null;
  payload: {
    summary?: string;
    output?: string;
    job_id?: string;
    agenthub_job_id?: string;
    agenthub_job_status?: string;
    client_id?: string;
    attachments?: CachedTimelineAttachmentV2[];
    questions?: CachedTimelineQuestionV2[];
  };
  created_at: string;
  updated_at: string;
}

export interface CachedTimelineRecordV2 {
  schemaVersion: 2;
  sessionId: string;
  savedAtMs: number;
  sealedComplete: boolean;
  hasOlder: boolean;
  storedTimelineDigest: string;
  storedMaxSeq: number;
  storedValidationCursor: string;
  oldestCreatedAt: string;
  oldestSeq: number;
  items: CachedTimelineItemV2[];
}

export interface CandidateSnapshotProvenanceV2 {
  sessionTag: string;
  installedGen: number;
  liveDataEpoch: number;
  spaceId: string;
  scopeHash: string;
  capturedDurableScopeRev: number;
  scopeEpoch: number;
  manifestRev: number;
  manifestRecordPk?: string | null;
}

export interface CandidateSnapshotV2 {
  provenance: CandidateSnapshotProvenanceV2;
  activeCheckpoint: CachedInboxCheckpointV2 | null;
  archivedCheckpoint: CachedInboxCheckpointV2 | null;
  timelinesBySessionId: Record<string, CachedTimelineRecordV2>;
}

export interface ProtectedCacheViewSnapshot {
  visible: boolean;
  fenceEpoch: number;
  spaceId: string | null;
  scopeHash: string | null;
  sessions: AgentSession[];
  selectedSessionId: string | null;
  timelineBySession: Record<string, AgentTimelineItem[]>;
  timelineHasOlder: Record<string, boolean>;
}

export interface ReadonlyCacheMetrics {
  actualBusinessDecrypts: number;
  businessHits: number;
  businessWrites: number;
  adminDeletes: number;
  probeKeyringOps: number;
  probeRecordOps: number;
  rawCiphertextForbiddenSentinelCount: number;
  decryptedProjectionForbiddenSentinelCount: number;
  confirmedAllowedPrimitiveDecryptCount: number;
  dualViewScanRequests: number;
  limit1ProbeRequests: number;
  perSessionValidationRequests: number;
  timelineBackfillRequests: number;
  preRefillSurvivorHits: number;
  freshContentWrites: number;
  stalePublications: number;
  registrationsLeftVisibleAfterRejectedReveals: number;
  positiveReveals: number;
  locklessExtraProbes: number;
  locklessSlotWrites: number;
  locklessLogoutCalls: number;
}

export interface ReadonlyCacheDebugBridge {
  getMetrics: () => ReadonlyCacheMetrics;
  resetMetrics: () => void;
  getWriterId: () => string;
  rotateWriterIdForBfcacheRestore: () => string;
  setAuditForbiddenSentinels: (sentinels: readonly string[]) => void;
  deriveArbitratedIntent: (nowMs?: number) => ArbitratedIntentResult;
  getSharedSignedOutSettlement: (nowMs?: number) => {
    settlementId: string;
    settledInboundCookieTag: string;
  } | null;
  ops: Record<string, unknown>;
}

// ============================================================================
// Strict Type Guards, Crypto Helpers (0 Math.random!), & Cursor Predicates
// ============================================================================

const UTF8_ENCODER = new TextEncoder();
const UTF8_DECODER = new TextDecoder();

export function toExactArrayBuffer(bytes: Uint8Array): ArrayBuffer {
  if (
    bytes.byteOffset === 0 &&
    bytes.byteLength === bytes.buffer.byteLength &&
    bytes.buffer instanceof ArrayBuffer
  ) {
    return bytes.buffer;
  }
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  return copy.buffer;
}

export function bytesToLowerHex(bytes: Uint8Array): string {
  let out = '';
  for (let i = 0; i < bytes.length; i += 1) {
    out += bytes[i]!.toString(16).padStart(2, '0');
  }
  return out;
}

export function lowerHexToBytes(hex: string): Uint8Array {
  if (!isHexStringOfEvenLength(hex)) throw new Error('Invalid hex string');
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i += 1) {
    out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function isHexStringOfEvenLength(v: unknown): v is string {
  return typeof v === 'string' && v.length % 2 === 0 && /^[0-9a-f]*$/.test(v);
}

export function randomHex(byteLength = 16): string {
  const buf = new Uint8Array(byteLength);
  globalThis.crypto.getRandomValues(buf);
  return bytesToLowerHex(buf);
}

export function randomBytes(byteLength: number): Uint8Array {
  const buf = new Uint8Array(byteLength);
  globalThis.crypto.getRandomValues(buf);
  return buf;
}

export async function sha256Utf8Hex(input: string): Promise<string> {
  const encoded = UTF8_ENCODER.encode(input);
  const digest = await globalThis.crypto.subtle.digest('SHA-256', toExactArrayBuffer(encoded));
  return bytesToLowerHex(new Uint8Array(digest));
}

export async function computeSessionTagFromRawCookie(rawCookie: string | null | undefined): Promise<string> {
  if (typeof rawCookie !== 'string' || rawCookie.length === 0) return 'none';
  return sha256Utf8Hex(`agenthub-session-tag-v1|${rawCookie}`);
}

export function utf8ByteLength(value: string): number {
  return UTF8_ENCODER.encode(value).byteLength;
}

export function isPlainObject(v: unknown): v is Record<string, unknown> {
  if (typeof v !== 'object' || v === null || Array.isArray(v)) return false;
  const proto = Object.getPrototypeOf(v);
  return proto === Object.prototype || proto === null;
}

export function isValidFeaturesContainer(payload: unknown): payload is {
  features: Record<string, boolean>;
  options?: Record<string, unknown>;
} {
  if (!isPlainObject(payload)) return false;
  if (!isPlainObject(payload.features)) return false;
  const vals = Object.values(payload.features);
  for (let i = 0; i < vals.length; i += 1) {
    if (typeof vals[i] !== 'boolean') return false;
  }
  return true;
}

export function isHex64String(v: unknown): v is string {
  return typeof v === 'string' && /^[0-9a-f]{64}$/.test(v);
}

export function isAclTokenString(v: unknown): v is string {
  return typeof v === 'string' && /^at2_[0-9a-f]{40}$/.test(v);
}

export function isTd2DigestString(v: unknown): v is string {
  return typeof v === 'string' && /^td2_[0-9a-f]{64}$/.test(v);
}

const STRICT_ISO_RE =
  /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(?:Z|([+-])(\d{2}):(\d{2}))?$/;

export interface ParsedMicrosecondInstant {
  epochMicros: bigint;
}

export function parseStrictIsoMicrosecondInstant(value: unknown): ParsedMicrosecondInstant | null {
  if (typeof value !== 'string') return null;
  const match = STRICT_ISO_RE.exec(value);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  const second = Number(match[6]);
  if (
    year < 1 ||
    year > 9999 ||
    month < 1 ||
    month > 12 ||
    day < 1 ||
    day > 31 ||
    hour > 23 ||
    minute > 59 ||
    second > 59
  ) {
    return null;
  }
  const check = new Date(0);
  check.setUTCFullYear(year, month - 1, day);
  check.setUTCHours(hour, minute, second, 0);
  if (
    check.getUTCFullYear() !== year ||
    check.getUTCMonth() !== month - 1 ||
    check.getUTCDate() !== day
  ) {
    return null;
  }
  const rawFrac = (match[7] ?? '').slice(0, 6).padEnd(6, '0');
  const micros = BigInt(Number.parseInt(rawFrac || '0', 10));
  let tzOffsetSeconds = 0n;
  if (match[8]) {
    const sign = match[8] === '-' ? -1n : 1n;
    const tzH = Number(match[9]);
    const tzM = Number(match[10]);
    if (tzH > 23 || tzM > 59) return null;
    tzOffsetSeconds = sign * BigInt(tzH * 3600 + tzM * 60);
  }
  const baseMicros = BigInt(check.getTime()) * 1000n + micros;
  return { epochMicros: baseMicros - tzOffsetSeconds * 1_000_000n };
}

export function isValidIsoTimestamp(value: unknown): value is string {
  return parseStrictIsoMicrosecondInstant(value) !== null;
}

export function isValidParsedInboxCursor(cursor: unknown): cursor is string {
  if (typeof cursor !== 'string' || cursor.length === 0) return false;
  const sep = cursor.indexOf('|');
  if (sep <= 0 || sep >= cursor.length - 1) return false;
  const tsPart = cursor.slice(0, sep);
  const idPart = cursor.slice(sep + 1);
  if (!idPart || idPart.trim().length === 0) return false;
  return parseStrictIsoMicrosecondInstant(tsPart) !== null;
}

function compareStringsByCodePoint(a: string, b: string): number {
  if (a === b) return 0;
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    const ca = a.codePointAt(i)!;
    const cb = b.codePointAt(j)!;
    if (ca !== cb) return ca > cb ? 1 : -1;
    i += ca > 0xffff ? 2 : 1;
    j += cb > 0xffff ? 2 : 1;
  }
  return a.length > b.length ? 1 : -1;
}

export function compareMicrosecondTimestamps(left: string, right: string): number {
  if (left === right) return 0;
  const pLeft = parseStrictIsoMicrosecondInstant(left);
  const pRight = parseStrictIsoMicrosecondInstant(right);
  if (pLeft && pRight) {
    if (pLeft.epochMicros !== pRight.epochMicros) {
      return pLeft.epochMicros > pRight.epochMicros ? 1 : -1;
    }
    return 0;
  }
  return compareStringsByCodePoint(left, right);
}

export function compareCacheInboxCursors(left: string, right: string): number {
  if (left === right) return 0;
  if (!left) return -1;
  if (!right) return 1;
  const lSep = left.indexOf('|');
  const rSep = right.indexOf('|');
  const lTs = lSep >= 0 ? left.slice(0, lSep) : left;
  const lId = lSep >= 0 ? left.slice(lSep + 1) : '';
  const rTs = rSep >= 0 ? right.slice(0, rSep) : right;
  const rId = rSep >= 0 ? right.slice(rSep + 1) : '';
  const tsCmp = compareMicrosecondTimestamps(lTs, rTs);
  if (tsCmp !== 0) return tsCmp;
  return compareStringsByCodePoint(lId, rId);
}

export function sortSessionsCanonicalDesc<T extends { updated_at?: string | null; session_id: string }>(
  items: Iterable<T>,
): T[] {
  const arr = Array.from(items);
  if (arr.length <= 1) return arr;
  const decorated = arr.map((item) => {
    const rawTs = item.updated_at ?? '';
    const parsed = parseStrictIsoMicrosecondInstant(rawTs);
    return {
      item,
      rawTs,
      micros: parsed ? parsed.epochMicros : null,
    };
  });
  decorated.sort((a, b) => {
    if (a.rawTs !== b.rawTs) {
      if (a.micros !== null && b.micros !== null) {
        if (a.micros !== b.micros) return b.micros > a.micros ? 1 : -1;
      } else {
        const tsCmp = compareStringsByCodePoint(b.rawTs, a.rawTs);
        if (tsCmp !== 0) return tsCmp;
      }
    }
    return compareStringsByCodePoint(b.item.session_id, a.item.session_id);
  });
  return decorated.map((d) => d.item);
}

export function selectDeterministicSessionId<
  T extends { session_id: string; session_role?: string | null },
>(finalList: readonly T[], currentSelectedId: string | null): string | null {
  if (finalList.length === 0) return null;
  if (currentSelectedId && finalList.some((s) => s.session_id === currentSelectedId)) {
    return currentSelectedId;
  }
  const primary = finalList.find((s) => (s.session_role ?? 'primary') === 'primary');
  return (primary ?? finalList[0])!.session_id;
}

export function hasValidExpandedAuthSet(page: unknown): page is Record<string, unknown> & {
  authorized_session_ids_omitted: false;
  authorized_session_ids: string[];
} {
  if (!isPlainObject(page)) return false;
  if (page.authorized_session_ids_omitted !== false) return false;
  if (!Array.isArray(page.authorized_session_ids)) return false;
  return page.authorized_session_ids.every(
    (id) => typeof id === 'string' && id.trim().length > 0,
  );
}

export function isTerminalOmittedAuthSet(page: unknown): boolean {
  if (!isPlainObject(page)) return false;
  return (
    page.has_more === false &&
    page.authorized_session_ids_omitted === true &&
    (page.authorized_session_ids === null || page.authorized_session_ids === undefined)
  );
}

export function isValidObligationProof(
  reason: unknown,
  proofKind: unknown,
  digest: unknown,
): boolean {
  if (reason === 'privacy_delete') {
    return (
      (proofKind === null || proofKind === undefined) &&
      (digest === null || digest === undefined)
    );
  }
  if (reason === 'acl_revoke') {
    if (proofKind === 'concrete_error_no_token' && digest === null) return true;
    if (proofKind === 'inbox_token' && typeof digest === 'string' && /^[0-9a-f]{64}$/.test(digest)) {
      return true;
    }
    return false;
  }
  return false;
}

export function normalizeOriginString(rawOrigin?: string): string {
  const candidate =
    typeof rawOrigin === 'string' && rawOrigin.trim().length > 0
      ? rawOrigin.trim()
      : typeof window !== 'undefined' && window.location?.origin
        ? window.location.origin
        : 'http://localhost';
  try {
    return new URL(candidate).origin.toLowerCase();
  } catch {
    return candidate.replace(/\/+$/, '').toLowerCase();
  }
}

export function buildCanonicalScope(
  normalizedOrigin: string,
  userId: string,
  spaceId: string,
): string {
  return JSON.stringify([normalizeOriginString(normalizedOrigin), userId, spaceId]);
}

// ============================================================================
// Primitive-Level Metrics & Forbidden Sentinel Registry
// ============================================================================

const DEFAULT_METRICS: ReadonlyCacheMetrics = {
  actualBusinessDecrypts: 0,
  businessHits: 0,
  businessWrites: 0,
  adminDeletes: 0,
  probeKeyringOps: 0,
  probeRecordOps: 0,
  rawCiphertextForbiddenSentinelCount: 0,
  decryptedProjectionForbiddenSentinelCount: 0,
  confirmedAllowedPrimitiveDecryptCount: 0,
  dualViewScanRequests: 0,
  limit1ProbeRequests: 0,
  perSessionValidationRequests: 0,
  timelineBackfillRequests: 0,
  preRefillSurvivorHits: 0,
  freshContentWrites: 0,
  stalePublications: 0,
  registrationsLeftVisibleAfterRejectedReveals: 0,
  positiveReveals: 0,
  locklessExtraProbes: 0,
  locklessSlotWrites: 0,
  locklessLogoutCalls: 0,
};

let metricsState: ReadonlyCacheMetrics = { ...DEFAULT_METRICS };
let auditForbiddenSentinels: string[] = [];

export function getReadonlyCacheMetrics(): ReadonlyCacheMetrics {
  return { ...metricsState };
}

export function resetReadonlyCacheMetrics(): void {
  metricsState = { ...DEFAULT_METRICS };
}

export function bumpCacheMetric<K extends keyof ReadonlyCacheMetrics>(
  key: K,
  delta = 1,
): void {
  metricsState[key] += delta;
}

export function setAuditForbiddenSentinels(sentinels: readonly string[]): void {
  auditForbiddenSentinels = sentinels.filter((s) => typeof s === 'string' && s.length > 0);
}

function countForbiddenSentinelsInText(haystack: string): number {
  if (auditForbiddenSentinels.length === 0 || !haystack) return 0;
  let hits = 0;
  for (const s of auditForbiddenSentinels) {
    if (haystack.includes(s)) hits += 1;
  }
  return hits;
}

function countForbiddenSentinelsInBytes(bytes: Uint8Array): number {
  if (auditForbiddenSentinels.length === 0 || bytes.byteLength === 0) return 0;
  const decoded = UTF8_DECODER.decode(bytes);
  return countForbiddenSentinelsInText(decoded);
}

// ============================================================================
// Non-Extractable WebCrypto Keyring & AAD-Bound AES-GCM-256 + HMAC-SHA-256
// ============================================================================

export async function generateNonExtractableKeyring(params: {
  installedGen: number;
  installedAtLoginEpoch: number;
  installedLiveEpoch: number;
}): Promise<StoredKeyringV2> {
  const [aesKey, hmacKey] = await Promise.all([
    globalThis.crypto.subtle.generateKey({ name: 'AES-GCM', length: 256 }, false, [
      'encrypt',
      'decrypt',
    ]),
    globalThis.crypto.subtle.generateKey(
      { name: 'HMAC', hash: 'SHA-256', length: 256 },
      false,
      ['sign'],
    ),
  ]);
  return {
    schemaVersion: 2,
    keyId: randomHex(16),
    installedGen: params.installedGen,
    installedAtLoginEpoch: params.installedAtLoginEpoch,
    installedLiveEpoch: params.installedLiveEpoch,
    aesKey,
    hmacKey,
  };
}

export function isValidStoredKeyring(value: unknown): value is StoredKeyringV2 {
  if (!isPlainObject(value)) return false;
  if (value.schemaVersion !== 2) return false;
  if (typeof value.keyId !== 'string' || value.keyId.length < 16) return false;
  if (typeof value.installedGen !== 'number' || !Number.isSafeInteger(value.installedGen)) {
    return false;
  }
  if (
    typeof value.installedAtLoginEpoch !== 'number' ||
    !Number.isSafeInteger(value.installedAtLoginEpoch) ||
    typeof value.installedLiveEpoch !== 'number' ||
    !Number.isSafeInteger(value.installedLiveEpoch)
  ) {
    return false;
  }
  const aesKey = value.aesKey as CryptoKey | undefined;
  const hmacKey = value.hmacKey as CryptoKey | undefined;
  if (!aesKey || typeof aesKey !== 'object' || aesKey.extractable !== false) return false;
  if (!hmacKey || typeof hmacKey !== 'object' || hmacKey.extractable !== false) return false;
  const aesUsages = Array.isArray(aesKey.usages) ? aesKey.usages : [];
  const hmacUsages = Array.isArray(hmacKey.usages) ? hmacKey.usages : [];
  if (
    aesUsages.length !== 2 ||
    !aesUsages.includes('encrypt') ||
    !aesUsages.includes('decrypt')
  ) {
    return false;
  }
  if (hmacUsages.length !== 1 || hmacUsages[0] !== 'sign') return false;
  return true;
}

async function hmacSha256Hex(hmacKey: CryptoKey, message: string): Promise<string> {
  const bytes = UTF8_ENCODER.encode(message);
  const sig = await globalThis.crypto.subtle.sign('HMAC', hmacKey, toExactArrayBuffer(bytes));
  return bytesToLowerHex(new Uint8Array(sig));
}

export async function deriveScopeHash(
  hmacKey: CryptoKey,
  canonicalScope: string,
): Promise<string> {
  return hmacSha256Hex(hmacKey, `agenthub-web-scope-v2|${canonicalScope}`);
}

export async function deriveSessionHash(
  hmacKey: CryptoKey,
  canonicalScope: string,
  sessionId: string,
): Promise<string> {
  return hmacSha256Hex(hmacKey, `agenthub-web-ses-v2|${canonicalScope}|${sessionId}`);
}

export async function deriveRecordId(
  hmacKey: CryptoKey,
  canonicalScope: string,
  scopeEpoch: number,
  canonicalLogicalKey: string,
): Promise<string> {
  return hmacSha256Hex(
    hmacKey,
    `agenthub-web-rec-id-v2|${canonicalScope}|${scopeEpoch}|${canonicalLogicalKey}`,
  );
}

export function buildRecordPrimaryKey(scopeHash: string, recordId: string): string {
  return `${scopeHash}:${recordId}`;
}

export function parseRecordPrimaryKey(
  pk: unknown,
): { scopeHash: string; recordId: string } | null {
  if (typeof pk !== 'string') return null;
  if (pk === RO_KEY_PROBE_REC) return { scopeHash: RO_KEY_PROBE, recordId: RO_KEY_PROBE_REC };
  const parts = pk.split(':');
  if (parts.length !== 2) return null;
  const [scopeHash, recordId] = parts;
  if (!isHex64String(scopeHash) || !isHex64String(recordId)) return null;
  return { scopeHash, recordId };
}

export function buildWebRecordAad(params: {
  canonicalScope: string;
  scopeEpoch: number;
  canonicalLogicalKey: string;
  keyId: string;
  installedGen: number;
  encRev: number;
}): ArrayBuffer {
  const aadStr = JSON.stringify([
    'agenthub-web-aad-v2',
    params.canonicalScope,
    params.scopeEpoch,
    params.canonicalLogicalKey,
    params.keyId,
    params.installedGen,
    params.encRev,
  ]);
  return toExactArrayBuffer(UTF8_ENCODER.encode(aadStr));
}

export async function encryptBusinessJsonRecord(params: {
  keyring: StoredKeyringV2;
  canonicalScope: string;
  scopeHash: string;
  scopeEpoch: number;
  canonicalLogicalKey: string;
  encRev: number;
  payload: unknown;
  savedAtMs?: number;
}): Promise<EncryptedRecordRowV2> {
  const plainBytes =
    params.payload instanceof Uint8Array
      ? params.payload
      : UTF8_ENCODER.encode(JSON.stringify(params.payload));
  const recordId = await deriveRecordId(
    params.keyring.hmacKey,
    params.canonicalScope,
    params.scopeEpoch,
    params.canonicalLogicalKey,
  );
  const iv = randomBytes(12);
  const aad = buildWebRecordAad({
    canonicalScope: params.canonicalScope,
    scopeEpoch: params.scopeEpoch,
    canonicalLogicalKey: params.canonicalLogicalKey,
    keyId: params.keyring.keyId,
    installedGen: params.keyring.installedGen,
    encRev: params.encRev,
  });
  const cipherBuf = await globalThis.crypto.subtle.encrypt(
    { name: 'AES-GCM', iv: toExactArrayBuffer(iv), additionalData: aad },
    params.keyring.aesKey,
    toExactArrayBuffer(plainBytes),
  );
  const ciphertext = new Uint8Array(cipherBuf);
  const rawForbiddenHits = countForbiddenSentinelsInBytes(ciphertext);
  if (rawForbiddenHits > 0) {
    metricsState.rawCiphertextForbiddenSentinelCount += rawForbiddenHits;
  }
  return {
    pk: buildRecordPrimaryKey(params.scopeHash, recordId),
    scopeHash: params.scopeHash,
    recordId,
    keyId: params.keyring.keyId,
    installedGen: params.keyring.installedGen,
    scopeEpoch: params.scopeEpoch,
    encRev: params.encRev,
    iv,
    ciphertext,
    savedAtMs: params.savedAtMs ?? Date.now(),
  };
}

export async function decryptBusinessJsonRecord<T = unknown>(params: {
  keyring: StoredKeyringV2;
  canonicalScope: string;
  scopeEpoch: number;
  canonicalLogicalKey: string;
  row: EncryptedRecordRowV2;
  precomputedRecordId?: string;
}): Promise<T> {
  // Primitive-level business decrypt counter right at crypto.subtle.decrypt entry!
  metricsState.actualBusinessDecrypts += 1;

  if (
    params.row.keyId !== params.keyring.keyId ||
    params.row.installedGen !== params.keyring.installedGen ||
    params.row.scopeEpoch !== params.scopeEpoch
  ) {
    throw new Error('Record metadata mismatch against active keyring');
  }
  const expectedRecordId =
    params.precomputedRecordId ??
    (await deriveRecordId(
      params.keyring.hmacKey,
      params.canonicalScope,
      params.scopeEpoch,
      params.canonicalLogicalKey,
    ));
  const parsedPk = parseRecordPrimaryKey(params.row.pk);
  if (
    !parsedPk ||
    parsedPk.recordId !== expectedRecordId ||
    params.row.recordId !== expectedRecordId ||
    parsedPk.scopeHash !== params.row.scopeHash
  ) {
    throw new Error('Record primary key / recordId mismatch');
  }
  const ivBytes =
    params.row.iv instanceof Uint8Array
      ? params.row.iv
      : new Uint8Array(params.row.iv as ArrayBufferLike);
  const cipherBytes =
    params.row.ciphertext instanceof Uint8Array
      ? params.row.ciphertext
      : new Uint8Array(params.row.ciphertext as ArrayBufferLike);
  if (ivBytes.byteLength !== 12 || cipherBytes.byteLength < 16) {
    throw new Error('Invalid AES-GCM IV or ciphertext length');
  }
  const aad = buildWebRecordAad({
    canonicalScope: params.canonicalScope,
    scopeEpoch: params.scopeEpoch,
    canonicalLogicalKey: params.canonicalLogicalKey,
    keyId: params.keyring.keyId,
    installedGen: params.keyring.installedGen,
    encRev: params.row.encRev,
  });
  const plainBuf = await globalThis.crypto.subtle.decrypt(
    { name: 'AES-GCM', iv: toExactArrayBuffer(ivBytes), additionalData: aad },
    params.keyring.aesKey,
    toExactArrayBuffer(cipherBytes),
  );
  const plainBytes = new Uint8Array(plainBuf);
  if (
    plainBytes.byteLength >= 8 &&
    plainBytes[0] === 0x41 &&
    plainBytes[1] === 0x43 &&
    plainBytes[2] === 0x50 &&
    plainBytes[3] === 0x33
  ) {
    const headerLen = new DataView(plainBuf, 4, 4).getUint32(0, true);
    if (8 + headerLen > plainBytes.byteLength) {
      throw new Error('Truncated ACP3 checkpoint header');
    }
    if (auditForbiddenSentinels.length > 0) {
      const forbiddenProjHits = countForbiddenSentinelsInBytes(plainBytes);
      if (forbiddenProjHits > 0) {
        metricsState.decryptedProjectionForbiddenSentinelCount += forbiddenProjHits;
      }
    }
    const headerText = UTF8_DECODER.decode(plainBytes.subarray(8, 8 + headerLen));
    const parsedHeader = JSON.parse(headerText) as unknown;
    if (
      !isPlainObject(parsedHeader) ||
      typeof parsedHeader.strCount !== 'number' ||
      typeof parsedHeader.rowCount !== 'number' ||
      parsedHeader.strCount < 0 ||
      parsedHeader.rowCount < 0
    ) {
      throw new Error('Invalid ACP3 checkpoint header');
    }
    const strCount = parsedHeader.strCount;
    const rowCount = parsedHeader.rowCount;
    const strEndsOffset = (8 + headerLen + 3) & ~3;
    const intsOffset = strEndsOffset + strCount * 4;
    const strPoolOffset = intsOffset + rowCount * PACKED_ROW_INT_STRIDE * 4;
    if (strPoolOffset > plainBytes.byteLength) {
      throw new Error('Truncated ACP3 binary tables');
    }
    const acp3StrEnds = new Uint32Array(plainBuf, strEndsOffset, strCount);
    const intsView = new Int32Array(plainBuf, intsOffset, rowCount * PACKED_ROW_INT_STRIDE);
    const acp3StrPool = plainBytes.subarray(strPoolOffset);
    metricsState.confirmedAllowedPrimitiveDecryptCount += 1;
    return {
      ...parsedHeader,
      acp3StrEnds,
      packedIntsView: intsView,
      acp3StrPool,
    } as unknown as T;
  }
  if (
    plainBytes.byteLength >= 8 &&
    plainBytes[0] === 0x41 &&
    plainBytes[1] === 0x43 &&
    plainBytes[2] === 0x50 &&
    plainBytes[3] === 0x32
  ) {
    const headerLen = new DataView(plainBuf, 4, 4).getUint32(0, true);
    if (8 + headerLen > plainBytes.byteLength) {
      throw new Error('Truncated ACP2 checkpoint header');
    }
    const headerText = UTF8_DECODER.decode(plainBytes.subarray(8, 8 + headerLen));
    const forbiddenProjHits = countForbiddenSentinelsInText(headerText);
    if (forbiddenProjHits > 0) {
      metricsState.decryptedProjectionForbiddenSentinelCount += forbiddenProjHits;
    }
    const parsedHeader = JSON.parse(headerText) as unknown;
    if (!isPlainObject(parsedHeader)) {
      throw new Error('Invalid ACP2 checkpoint header');
    }
    const intsOffset = (8 + headerLen + 3) & ~3;
    if (intsOffset > plainBytes.byteLength || (plainBytes.byteLength - intsOffset) % 4 !== 0) {
      throw new Error('Misaligned ACP2 int32 payload');
    }
    const intsView = new Int32Array(plainBuf, intsOffset, (plainBytes.byteLength - intsOffset) >>> 2);
    metricsState.confirmedAllowedPrimitiveDecryptCount += 1;
    return { ...parsedHeader, packedIntsView: intsView } as unknown as T;
  }
  const decoded = UTF8_DECODER.decode(plainBytes);
  const forbiddenProjHits = countForbiddenSentinelsInText(decoded);
  if (forbiddenProjHits > 0) {
    metricsState.decryptedProjectionForbiddenSentinelCount += forbiddenProjHits;
  }
  const parsed = JSON.parse(decoded) as T;
  metricsState.confirmedAllowedPrimitiveDecryptCount += 1;
  return parsed;
}

// ============================================================================
// C3 Whitelist Projection & Semantic Validation (32 Scalars + open_ingest + fast_mode)
// ============================================================================

const REQUIRED_NON_EMPTY_SESSION_STRINGS = ['session_id', 'backend', 'mode'] as const;

const REQUIRED_SESSION_STRINGS = [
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

const NULLABLE_SESSION_STRINGS = [
  'space_id',
  'parent_session_id',
  'subagent_role',
  'execution_status_observed_at',
  'attention_changed_at',
  'custom_title',
  'heuristic_title',
  'llm_title',
  'last_activity_at',
  'archived_at',
] as const;

const NULLABLE_ISO_SESSION_FIELDS = new Set<string>([
  'execution_status_observed_at',
  'attention_changed_at',
  'last_activity_at',
  'archived_at',
]);

const ALLOWED_CONTROL_STRING_KEYS = [
  'model',
  'approval_mode',
  'sandbox_mode',
  'permission_mode',
  'interaction_bridge',
  'effort',
  'agent',
] as const;

const ALLOWED_CONTROL_BOOLEAN_KEYS = ['yolo', 'thinking'] as const;

const ALLOWED_PAYLOAD_STRING_KEYS = [
  'summary',
  'output',
  'job_id',
  'agenthub_job_id',
  'agenthub_job_status',
  'client_id',
] as const;

const VALID_FAST_MODE_STATES = new Set(['enabled', 'disabled', 'unavailable', 'unknown']);

export function projectSessionFastModeFromRawServer(
  rawRuntimeMetadata: unknown,
): CachedSessionFastModeV2 | undefined {
  if (!isPlainObject(rawRuntimeMetadata)) return undefined;
  const fm = rawRuntimeMetadata.fast_mode;
  if (fm === undefined || fm === null) return undefined;
  if (!isPlainObject(fm)) return undefined;
  if (typeof fm.state !== 'string' || !VALID_FAST_MODE_STATES.has(fm.state)) return undefined;
  if (typeof fm.supported !== 'boolean') return undefined;
  const nullableKeys = [
    'service_tier',
    'reasoning_effort',
    'observed_at',
    'error_code',
    'error_text',
  ] as const;
  const out: Record<string, unknown> = {
    state: fm.state,
    supported: fm.supported,
  };
  for (const k of nullableKeys) {
    const val = fm[k];
    if (val === undefined || val === null) {
      out[k] = null;
    } else if (typeof val === 'string') {
      if (k === 'observed_at' && !isValidIsoTimestamp(val)) return undefined;
      out[k] = val;
    } else {
      return undefined;
    }
  }
  return out as unknown as CachedSessionFastModeV2;
}

export function projectSessionSummaryForCache(
  raw: unknown,
  options: { allowRawServerFastMode?: boolean } = {},
): CachedSessionSummaryV2 | null {
  if (!isPlainObject(raw)) return null;

  for (const k of REQUIRED_SESSION_STRINGS) {
    if (typeof raw[k] !== 'string') return null;
  }
  for (const k of REQUIRED_NON_EMPTY_SESSION_STRINGS) {
    if ((raw[k] as string).trim().length === 0) return null;
  }

  const mode = raw.mode as string;
  const workerId = raw.worker_id as string;
  if (mode === 'open_ingest') {
    // Allow exact "" or non-whitespace string; reject whitespace-only "   "!
    if (workerId !== '' && workerId.trim().length === 0) return null;
  } else if (workerId.trim().length === 0) {
    return null;
  }

  if (!isValidIsoTimestamp(raw.updated_at)) return null;

  const sessionRole = raw.session_role;
  if (sessionRole !== 'primary' && sessionRole !== 'subagent') return null;

  if (
    typeof raw.execution_status_seq !== 'number' ||
    !Number.isSafeInteger(raw.execution_status_seq) ||
    typeof raw.attention_revision !== 'number' ||
    !Number.isSafeInteger(raw.attention_revision)
  ) {
    return null;
  }

  const sessionId = raw.session_id as string;
  const nullableOut: Record<string, string | null> = {};
  for (const k of NULLABLE_SESSION_STRINGS) {
    const v = raw[k];
    if (v === null || v === undefined) {
      // Note: server always sends null (or string); only latest_session_id is optional undefined,
      // so for the 10 nullable server scalars require null or string!
      if (v === undefined) return null;
      nullableOut[k] = null;
      continue;
    }
    if (typeof v !== 'string') return null;
    if (k === 'parent_session_id') {
      if (v.trim().length === 0 || v === sessionId) return null;
    }
    if (NULLABLE_ISO_SESSION_FIELDS.has(k) && !isValidIsoTimestamp(v)) {
      return null;
    }
    nullableOut[k] = v;
  }

  let normalizedLatestSessionId: string | null | undefined = undefined;
  if ('latest_session_id' in raw) {
    const lsid = raw.latest_session_id;
    if (lsid === undefined || lsid === null) {
      normalizedLatestSessionId = null;
    } else if (typeof lsid === 'string' && lsid.trim().length > 0) {
      normalizedLatestSessionId = lsid;
    } else {
      return null;
    }
  }

  const controlsOut: Record<string, string | boolean> = {};
  if (raw.controls !== undefined && raw.controls !== null) {
    if (!isPlainObject(raw.controls)) return null;
    for (const sk of ALLOWED_CONTROL_STRING_KEYS) {
      const sv = raw.controls[sk];
      if (typeof sv === 'string') controlsOut[sk] = sv;
    }
    for (const bk of ALLOWED_CONTROL_BOOLEAN_KEYS) {
      const bv = raw.controls[bk];
      if (typeof bv === 'boolean') controlsOut[bk] = bv;
    }
  }

  const runtimeMetadataOut: { fast_mode?: CachedSessionFastModeV2 } = {};
  if (options.allowRawServerFastMode === true) {
    const projectedFast = projectSessionFastModeFromRawServer(raw.runtime_metadata);
    if (projectedFast) {
      runtimeMetadataOut.fast_mode = projectedFast;
    }
  }

  const result: CachedSessionSummaryV2 = {
    space_id: nullableOut.space_id ?? null,
    session_id: sessionId,
    backend: raw.backend as string,
    worker_id: workerId,
    workspace_root: raw.workspace_root as string,
    project_name: raw.project_name as string,
    namespace: raw.namespace as string,
    mode,
    runtime_session_ref: raw.runtime_session_ref as string,
    status: raw.status as string,
    session_role: sessionRole,
    parent_session_id: nullableOut.parent_session_id ?? null,
    subagent_role: nullableOut.subagent_role ?? null,
    execution_status: raw.execution_status as string,
    execution_status_source: raw.execution_status_source as string,
    execution_status_seq: raw.execution_status_seq,
    execution_status_observed_at: nullableOut.execution_status_observed_at ?? null,
    attention_status: raw.attention_status as string,
    attention_reason: raw.attention_reason as string,
    attention_revision: raw.attention_revision,
    attention_changed_at: nullableOut.attention_changed_at ?? null,
    title: raw.title as string,
    display_title: raw.display_title as string,
    custom_title: nullableOut.custom_title ?? null,
    heuristic_title: nullableOut.heuristic_title ?? null,
    llm_title: nullableOut.llm_title ?? null,
    activity_summary: raw.activity_summary as string,
    last_message: raw.last_message as string,
    last_activity_at: nullableOut.last_activity_at ?? null,
    last_role: raw.last_role as string,
    controls: controlsOut,
    runtime_metadata: runtimeMetadataOut,
    metadata: {},
    archived_at: nullableOut.archived_at ?? null,
    updated_at: raw.updated_at as string,
    ...(normalizedLatestSessionId !== undefined
      ? { latest_session_id: normalizedLatestSessionId }
      : {}),
  };
  return result;
}

export function projectSessionBatchForCache(
  rawItems: readonly unknown[],
  options: { allowRawServerFastMode?: boolean } = {},
): CachedSessionSummaryV2[] | null {
  if (rawItems.length > MAX_SESSIONS_PER_VIEW) return null;
  const out: CachedSessionSummaryV2[] = [];
  for (let i = 0; i < rawItems.length; i += 1) {
    const projected = projectSessionSummaryForCache(rawItems[i], options);
    if (!projected) return null; // Whole-batch reject on single-row semantic failure!
    out.push(projected);
  }
  return out;
}

export function projectTimelineItemForCache(raw: unknown): CachedTimelineItemV2 | null {
  if (!isPlainObject(raw)) return null;
  if (typeof raw.session_id !== 'string' || raw.session_id.trim().length === 0) return null;
  if (
    typeof raw.seq !== 'number' ||
    !Number.isSafeInteger(raw.seq) ||
    raw.seq <= 0 ||
    raw.seq >= 1_000_000_000
  ) {
    return null;
  }
  if (typeof raw.item_type !== 'string' || raw.item_type.trim().length === 0) return null;
  if (typeof raw.text !== 'string') return null;
  if (!isValidIsoTimestamp(raw.created_at) || !isValidIsoTimestamp(raw.updated_at)) {
    return null;
  }

  const nullableFields = ['role', 'status', 'tool_call_id', 'tool_name'] as const;
  const nullableVals: Record<string, string | null> = {};
  for (const nf of nullableFields) {
    const v = raw[nf];
    if (v === null || v === undefined) {
      if (v === undefined) return null;
      nullableVals[nf] = null;
    } else if (typeof v === 'string') {
      nullableVals[nf] = v;
    } else {
      return null;
    }
  }

  const payloadIn = raw.payload;
  if (payloadIn !== undefined && payloadIn !== null && !isPlainObject(payloadIn)) {
    return null;
  }
  if (isPlainObject(payloadIn) && payloadIn.optimistic === true) {
    return null; // Reject optimistic client rows!
  }

  const payloadOut: CachedTimelineItemV2['payload'] = {};
  if (isPlainObject(payloadIn)) {
    for (const pk of ALLOWED_PAYLOAD_STRING_KEYS) {
      if (typeof payloadIn[pk] === 'string') {
        payloadOut[pk] = payloadIn[pk] as string;
      }
    }
    if (Array.isArray(payloadIn.attachments)) {
      const cleanAttachments: CachedTimelineAttachmentV2[] = [];
      for (const att of payloadIn.attachments) {
        if (!isPlainObject(att)) continue;
        if (typeof att.filename !== 'string' || att.filename.trim().length === 0) continue;
        const entry: CachedTimelineAttachmentV2 = { filename: att.filename };
        if (typeof att.content_type === 'string') entry.content_type = att.content_type;
        if (att.size_bytes === null) {
          entry.size_bytes = null;
        } else if (
          typeof att.size_bytes === 'number' &&
          Number.isFinite(att.size_bytes) &&
          att.size_bytes >= 0
        ) {
          entry.size_bytes = att.size_bytes;
        }
        cleanAttachments.push(entry);
      }
      if (cleanAttachments.length > 0) payloadOut.attachments = cleanAttachments;
    }
    if (Array.isArray(payloadIn.questions)) {
      const cleanQuestions: CachedTimelineQuestionV2[] = [];
      for (const q of payloadIn.questions) {
        if (!isPlainObject(q) || typeof q.question !== 'string') continue;
        const qEntry: CachedTimelineQuestionV2 = { question: q.question };
        if (typeof q.id === 'string') qEntry.id = q.id;
        if (typeof q.header === 'string') qEntry.header = q.header;
        if (typeof q.multi_select === 'boolean') qEntry.multi_select = q.multi_select;
        if (Array.isArray(q.options)) {
          const opts: CachedTimelineQuestionOptionV2[] = [];
          for (const opt of q.options) {
            if (!isPlainObject(opt) || typeof opt.label !== 'string') continue;
            const oEntry: CachedTimelineQuestionOptionV2 = { label: opt.label };
            if (typeof opt.description === 'string') oEntry.description = opt.description;
            opts.push(oEntry);
          }
          qEntry.options = opts;
        }
        cleanQuestions.push(qEntry);
      }
      if (cleanQuestions.length > 0) payloadOut.questions = cleanQuestions;
    }
  }

  return {
    session_id: raw.session_id,
    seq: raw.seq,
    item_type: raw.item_type,
    role: nullableVals.role ?? null,
    text: raw.text,
    tool_call_id: nullableVals.tool_call_id ?? null,
    tool_name: nullableVals.tool_name ?? null,
    status: nullableVals.status ?? null,
    payload: payloadOut,
    created_at: raw.created_at,
    updated_at: raw.updated_at,
  };
}

export function trimTimelineForCacheBounds(items: readonly CachedTimelineItemV2[]): {
  evictEntirely: boolean;
  retained: CachedTimelineItemV2[];
  trimmedOlder: boolean;
  utf8Bytes: number;
} {
  const sorted = [...items].sort((a, b) => a.seq - b.seq);
  if (sorted.length === 0) {
    return { evictEntirely: false, retained: [], trimmedOlder: false, utf8Bytes: 2 };
  }
  let trimmedOlder = false;
  let windowItems = sorted;
  if (windowItems.length > MAX_TIMELINE_ITEMS) {
    windowItems = windowItems.slice(windowItems.length - MAX_TIMELINE_ITEMS);
    trimmedOlder = true;
  }
  const latestItem = windowItems[windowItems.length - 1]!;
  if (utf8ByteLength(JSON.stringify([latestItem])) > MAX_TIMELINE_UTF8_BYTES) {
    return { evictEntirely: true, retained: [], trimmedOlder: true, utf8Bytes: 0 };
  }
  while (windowItems.length > 0) {
    const bytes = utf8ByteLength(JSON.stringify(windowItems));
    if (bytes <= MAX_TIMELINE_UTF8_BYTES) {
      return { evictEntirely: false, retained: windowItems, trimmedOlder, utf8Bytes: bytes };
    }
    windowItems = windowItems.slice(1);
    trimmedOlder = true;
  }
  return { evictEntirely: true, retained: [], trimmedOlder: true, utf8Bytes: 0 };
}

// ============================================================================
// IndexedDB Low-Level Helpers & Two-Leg Reserved Probe (probeSlotMutex)
// ============================================================================

export function createDefaultCacheMeta(): CacheMetaV2 {
  return {
    schemaVersion: 2,
    boundSessionTag: null,
    boundUserId: null,
    boundNormalizedOrigin: null,
    boundAtLoginEpoch: 0,
    loginEpoch: 0,
    authTransitionSeq: 0,
    minValidGen: 1,
    allocFenceRev: 0,
    liveDataEpoch: 0,
    installedGen: null,
    activeSpaceId: null,
    durableScopeRev: 0,
    retiredSessionTags: [],
    legacyWipeV1Migrated: false,
    durableSignedOutState: null,
    scopeLruOrder: [],
    retiredScopeEpochs: {},
    liveManifestRevByScope: {},
    corruptDisabledScopes: {},
    durableParentHashByChildByScope: {},
    durableDeletedHashesByScope: {},
    unsettledRetireOps: [],
    settledRetireOpIds: [],
    unsettledScopeEvictNotifs: [],
    settledScopeEvictOpIds: [],
    appliedEvictOpIdsByScope: {},
    escalatedEvictOpIds: [],
  };
}

export function normalizeCacheMeta(raw: unknown): CacheMetaV2 {
  const base = createDefaultCacheMeta();
  if (!isPlainObject(raw) || raw.schemaVersion !== 2) return base;
  return {
    schemaVersion: 2,
    boundSessionTag: typeof raw.boundSessionTag === 'string' ? raw.boundSessionTag : null,
    boundUserId: typeof raw.boundUserId === 'string' ? raw.boundUserId : null,
    boundNormalizedOrigin:
      typeof raw.boundNormalizedOrigin === 'string' ? raw.boundNormalizedOrigin : null,
    boundAtLoginEpoch:
      typeof raw.boundAtLoginEpoch === 'number' && Number.isSafeInteger(raw.boundAtLoginEpoch)
        ? raw.boundAtLoginEpoch
        : 0,
    loginEpoch:
      typeof raw.loginEpoch === 'number' && Number.isSafeInteger(raw.loginEpoch)
        ? raw.loginEpoch
        : 0,
    authTransitionSeq:
      typeof raw.authTransitionSeq === 'number' && Number.isSafeInteger(raw.authTransitionSeq)
        ? raw.authTransitionSeq
        : 0,
    minValidGen:
      typeof raw.minValidGen === 'number' && Number.isSafeInteger(raw.minValidGen)
        ? raw.minValidGen
        : 1,
    allocFenceRev:
      typeof raw.allocFenceRev === 'number' && Number.isSafeInteger(raw.allocFenceRev)
        ? raw.allocFenceRev
        : 0,
    liveDataEpoch:
      typeof raw.liveDataEpoch === 'number' && Number.isSafeInteger(raw.liveDataEpoch)
        ? raw.liveDataEpoch
        : 0,
    installedGen:
      typeof raw.installedGen === 'number' && Number.isSafeInteger(raw.installedGen)
        ? raw.installedGen
        : null,
    activeSpaceId: typeof raw.activeSpaceId === 'string' ? raw.activeSpaceId : null,
    durableScopeRev:
      typeof raw.durableScopeRev === 'number' && Number.isSafeInteger(raw.durableScopeRev)
        ? raw.durableScopeRev
        : 0,
    retiredSessionTags: Array.isArray(raw.retiredSessionTags)
      ? raw.retiredSessionTags.filter((x): x is string => typeof x === 'string')
      : [],
    legacyWipeV1Migrated: Boolean(raw.legacyWipeV1Migrated),
    durableSignedOutState: isPlainObject(raw.durableSignedOutState)
      ? (raw.durableSignedOutState as unknown as DurableSignedOutWitnessV2)
      : null,
    scopeLruOrder: Array.isArray(raw.scopeLruOrder)
      ? (raw.scopeLruOrder.filter(
          (e) =>
            isPlainObject(e) &&
            isHex64String(e.scopeHash) &&
            typeof e.spaceId === 'string' &&
            typeof e.lastUsedAtMs === 'number',
        ) as CacheMetaV2['scopeLruOrder'])
      : [],
    retiredScopeEpochs: isPlainObject(raw.retiredScopeEpochs)
      ? (raw.retiredScopeEpochs as Record<string, number>)
      : {},
    liveManifestRevByScope: isPlainObject(raw.liveManifestRevByScope)
      ? (raw.liveManifestRevByScope as Record<string, number>)
      : {},
    corruptDisabledScopes: isPlainObject(raw.corruptDisabledScopes)
      ? (raw.corruptDisabledScopes as Record<string, boolean>)
      : {},
    durableParentHashByChildByScope: isPlainObject(raw.durableParentHashByChildByScope)
      ? (raw.durableParentHashByChildByScope as Record<string, Record<string, string>>)
      : {},
    durableDeletedHashesByScope: isPlainObject(raw.durableDeletedHashesByScope)
      ? (raw.durableDeletedHashesByScope as Record<string, string[]>)
      : {},
    unsettledRetireOps: Array.isArray(raw.unsettledRetireOps)
      ? (raw.unsettledRetireOps.filter(
          (o) =>
            isPlainObject(o) &&
            typeof o.retireOpId === 'string' &&
            typeof o.minValidGen === 'number' &&
            Array.isArray(o.participantReaderIds),
        ) as UnsettledRetireOpEntry[])
      : [],
    settledRetireOpIds: Array.isArray(raw.settledRetireOpIds)
      ? (raw.settledRetireOpIds.filter(
          (o) =>
            isPlainObject(o) &&
            typeof o.retireOpId === 'string' &&
            typeof o.minValidGen === 'number',
        ) as SettledRetireOpEntry[])
      : [],
    unsettledScopeEvictNotifs: Array.isArray(raw.unsettledScopeEvictNotifs)
      ? (raw.unsettledScopeEvictNotifs as UnsettledScopeEvictNotif[])
      : [],
    settledScopeEvictOpIds: Array.isArray(raw.settledScopeEvictOpIds)
      ? raw.settledScopeEvictOpIds.filter((x): x is string => typeof x === 'string')
      : [],
    appliedEvictOpIdsByScope: isPlainObject(raw.appliedEvictOpIdsByScope)
      ? (raw.appliedEvictOpIdsByScope as Record<string, string[]>)
      : {},
    escalatedEvictOpIds: Array.isArray(raw.escalatedEvictOpIds)
      ? raw.escalatedEvictOpIds.filter((x): x is string => typeof x === 'string')
      : [],
  };
}

function attachEagerTxCompletion(tx: IDBTransaction): IDBTransaction {
  const p = new Promise<void>((resolve, reject) => {
    if (typeof tx.addEventListener === 'function') {
      tx.addEventListener('complete', () => resolve());
      tx.addEventListener('error', () => reject(tx.error ?? new Error('IDB transaction error')));
      tx.addEventListener('abort', () =>
        reject(tx.error ?? new DOMException('IDB transaction aborted', 'AbortError')),
      );
    } else {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error ?? new Error('IDB transaction error'));
      tx.onabort = () =>
        reject(tx.error ?? new DOMException('IDB transaction aborted', 'AbortError'));
    }
  });
  p.catch(() => undefined);
  (tx as IDBTransaction & { __eagerComplete?: Promise<void> }).__eagerComplete = p;
  return tx;
}

function wrapDbConnection(rawDb: IDBDatabase, allowClose: boolean): IDBDatabase {
  return {
    get name() {
      return rawDb.name;
    },
    get version() {
      return rawDb.version;
    },
    get objectStoreNames() {
      return rawDb.objectStoreNames;
    },
    transaction(
      storeNames: string | Iterable<string>,
      mode?: IDBTransactionMode,
      options?: IDBTransactionOptions,
    ) {
      const tx = rawDb.transaction(storeNames as string | string[], mode, options);
      return attachEagerTxCompletion(tx);
    },
    close() {
      if (allowClose) {
        rawDb.close();
      }
    },
  } as unknown as IDBDatabase;
}

export function idbReq<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error('IDB request failed'));
  });
}

export function idbTxComplete(tx: IDBTransaction): Promise<void> {
  const eager = (tx as IDBTransaction & { __eagerComplete?: Promise<void> }).__eagerComplete;
  if (eager) return eager;
  return new Promise<void>((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error('IDB transaction error'));
    tx.onabort = () => reject(tx.error ?? new DOMException('IDB transaction aborted', 'AbortError'));
  });
}

let pooledFactoryRef: IDBFactory | null = null;
let pooledDbPromise: Promise<IDBDatabase> | null = null;

function openRawReadonlyCacheDb(idbFactory: IDBFactory): Promise<IDBDatabase> {
  return new Promise<IDBDatabase>((resolve, reject) => {
    const req = idbFactory.open(RO_CACHE_DB_NAME, RO_CACHE_DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(RO_STORE_KEYRINGS)) {
        db.createObjectStore(RO_STORE_KEYRINGS);
      }
      if (!db.objectStoreNames.contains(RO_STORE_RECORDS)) {
        const recStore = db.createObjectStore(RO_STORE_RECORDS, { keyPath: 'pk' });
        recStore.createIndex(RO_INDEX_BY_SCOPE, 'scopeHash', { unique: false });
      } else {
        const recStore = req.transaction!.objectStore(RO_STORE_RECORDS);
        if (!recStore.indexNames.contains(RO_INDEX_BY_SCOPE)) {
          recStore.createIndex(RO_INDEX_BY_SCOPE, 'scopeHash', { unique: false });
        }
      }
    };
    req.onsuccess = () => {
      const db = req.result;
      db.onversionchange = () => {
        if (pooledFactoryRef === idbFactory) {
          pooledDbPromise = null;
        }
        try {
          db.close();
        } catch {
          // Ignore close errors
        }
      };
      resolve(db);
    };
    req.onerror = () => reject(req.error ?? new Error('Failed to open IDB'));
    req.onblocked = () => reject(new Error('IDB open blocked'));
  });
}

export function openReadonlyCacheDb(
  idbFactory: IDBFactory | undefined = globalThis.indexedDB,
  options?: { bypassPool?: boolean },
): Promise<IDBDatabase> {
  if (!idbFactory || typeof idbFactory.open !== 'function') {
    return Promise.reject(new Error('IndexedDB unavailable'));
  }
  if (options?.bypassPool) {
    return openRawReadonlyCacheDb(idbFactory).then((rawDb) => wrapDbConnection(rawDb, true));
  }
  if (idbFactory === globalThis.indexedDB) {
    if (pooledFactoryRef !== idbFactory || !pooledDbPromise) {
      pooledFactoryRef = idbFactory;
      pooledDbPromise = openRawReadonlyCacheDb(idbFactory)
        .then((rawDb) => wrapDbConnection(rawDb, false))
        .catch((err) => {
          if (pooledFactoryRef === idbFactory) {
            pooledDbPromise = null;
          }
          throw err;
        });
    }
    return pooledDbPromise;
  }
  return openRawReadonlyCacheDb(idbFactory).then((rawDb) => wrapDbConnection(rawDb, true));
}

class AsyncSerialMutex {
  private tail: Promise<void> = Promise.resolve();

  async runExclusive<T>(fn: () => Promise<T>): Promise<T> {
    const prev = this.tail;
    let release!: () => void;
    this.tail = new Promise<void>((res) => {
      release = res;
    });
    await prev;
    try {
      return await fn();
    } finally {
      release();
    }
  }
}

const probeSlotMutex = new AsyncSerialMutex();

export async function runReservedTwoLegProbe(
  idbFactory: IDBFactory | undefined = globalThis.indexedDB,
): Promise<boolean> {
  // Bound to probeSlotMutex until physical IDB settle even if UI timeout elapses!
  return probeSlotMutex.runExclusive(async () => {
    const probeBytesA = randomBytes(32);
    const probeBytesB = randomBytes(32);

    // Step 1: Cleanup leftovers + write 32B probes in a single atomic readwrite tx
    const db1 = await openReadonlyCacheDb(idbFactory, { bypassPool: true });
    try {
      const writeTx = db1.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      writeTx.objectStore(RO_STORE_KEYRINGS).delete(RO_KEY_PROBE);
      writeTx.objectStore(RO_STORE_RECORDS).delete(RO_KEY_PROBE_REC);
      writeTx.objectStore(RO_STORE_KEYRINGS).put({ probe: probeBytesA }, RO_KEY_PROBE);
      writeTx.objectStore(RO_STORE_RECORDS).put({
        pk: RO_KEY_PROBE_REC,
        scopeHash: RO_KEY_PROBE,
        probe: probeBytesB,
      });
      await idbTxComplete(writeTx);
      metricsState.probeKeyringOps += 1;
      metricsState.probeRecordOps += 1;
    } finally {
      db1.close();
    }

    // Step 2: Reopen independent connection, verify bytes, delete both
    const db2 = await openReadonlyCacheDb(idbFactory, { bypassPool: true });
    try {
      const readTx = db2.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readonly');
      const [readA, readB] = await Promise.all([
        idbReq(readTx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_PROBE)),
        idbReq(readTx.objectStore(RO_STORE_RECORDS).get(RO_KEY_PROBE_REC)),
      ]);
      await idbTxComplete(readTx);
      metricsState.probeKeyringOps += 1;
      metricsState.probeRecordOps += 1;

      const bytesA = isPlainObject(readA) && readA.probe instanceof Uint8Array ? readA.probe : null;
      const bytesB = isPlainObject(readB) && readB.probe instanceof Uint8Array ? readB.probe : null;
      if (
        !bytesA ||
        !bytesB ||
        bytesToLowerHex(bytesA) !== bytesToLowerHex(probeBytesA) ||
        bytesToLowerHex(bytesB) !== bytesToLowerHex(probeBytesB)
      ) {
        throw new Error('Reserved two-leg IDB probe byte mismatch');
      }

      const delTx = db2.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      delTx.objectStore(RO_STORE_KEYRINGS).delete(RO_KEY_PROBE);
      delTx.objectStore(RO_STORE_RECORDS).delete(RO_KEY_PROBE_REC);
      await idbTxComplete(delTx);
    } finally {
      db2.close();
    }

    // Step 3: Reopen independent connection and confirm physical absence
    const db3 = await openReadonlyCacheDb(idbFactory, { bypassPool: true });
    try {
      const verifyAbsentTx = db3.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readonly');
      const [absA, absB] = await Promise.all([
        idbReq(verifyAbsentTx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_PROBE)),
        idbReq(verifyAbsentTx.objectStore(RO_STORE_RECORDS).get(RO_KEY_PROBE_REC)),
      ]);
      await idbTxComplete(verifyAbsentTx);
      if (absA !== undefined || absB !== undefined) {
        throw new Error('Reserved two-leg IDB probe deletion did not persist');
      }
      return true;
    } finally {
      db3.close();
    }
  });
}

// ============================================================================
// §1.2 Monotonic WebPolicyBinding & 4-Way Remote Policy Gate
// ============================================================================

export function isLocalAdminCacheDisabled(storage: Storage | null = safeLocalStorage()): boolean {
  if (typeof window !== 'undefined' && window.__AGENTHUB_DISABLE_RO_CACHE__ === true) {
    return true;
  }
  try {
    return storage?.getItem(LS_ADMIN_DISABLE) === '1';
  } catch {
    return false;
  }
}

export function captureWebPolicyBinding(
  meta: CacheMetaV2,
  normalizedOrigin: string,
  userId: string,
): WebPolicyBinding {
  return {
    normalizedOrigin: normalizeOriginString(normalizedOrigin),
    userId,
    activeSessionTag: meta.boundSessionTag,
    authTransitionSeq: meta.authTransitionSeq,
    allocFenceRev: meta.allocFenceRev,
    liveDataEpoch: meta.liveDataEpoch,
    installedGen: meta.installedGen,
    activeSpaceId: meta.activeSpaceId,
    durableScopeRev: meta.durableScopeRev,
  };
}

export function matchesWebPolicyBinding(
  meta: CacheMetaV2,
  binding: WebPolicyBinding,
): boolean {
  return (
    normalizeOriginString(meta.boundNormalizedOrigin ?? '') ===
      normalizeOriginString(binding.normalizedOrigin) &&
    meta.boundUserId === binding.userId &&
    meta.boundSessionTag === binding.activeSessionTag &&
    meta.authTransitionSeq === binding.authTransitionSeq &&
    meta.allocFenceRev === binding.allocFenceRev &&
    meta.liveDataEpoch === binding.liveDataEpoch &&
    meta.installedGen === binding.installedGen &&
    meta.activeSpaceId === binding.activeSpaceId &&
    meta.durableScopeRev === binding.durableScopeRev
  );
}

export function extractContinuityTokenFromSettings(payload: unknown): string {
  if (!isPlainObject(payload) || !isPlainObject(payload.options)) return '';
  const raw = payload.options.cache_continuity_token;
  return isHex64String(raw) ? raw : '';
}

export function evaluateRemoteCachePolicy(params: {
  localAdminDisabled: boolean;
  httpStatus: number | null;
  provenance: AuthProvenanceEcho | null;
  expectedSessionTag: string | null;
  payload: unknown;
  isClientSyntheticFallback?: boolean;
  timedOutLatched?: boolean;
  bindingMatches: boolean;
}): PolicyDecisionKind {
  // 1. Unconditional local/build admin switch
  if (params.localAdminDisabled) {
    return 'local_admin_disable';
  }
  // Once 1,500ms timeout fires on an attempt, irreversibly latch to memory_noop!
  if (params.timedOutLatched || params.isClientSyntheticFallback) {
    return 'memory_noop';
  }
  if (
    params.httpStatus !== 200 ||
    !params.provenance ||
    !params.provenance.headersValid ||
    params.provenance.credentialSelected !== 'cookie' ||
    params.provenance.authenticatedActorMode !== 'cookie' ||
    !params.expectedSessionTag ||
    !isHex64String(params.expectedSessionTag) ||
    params.provenance.inboundCookieTag !== params.expectedSessionTag ||
    !params.bindingMatches
  ) {
    return 'memory_noop';
  }
  if (!isValidFeaturesContainer(params.payload)) {
    return 'memory_noop';
  }
  const flag = params.payload.features.readonly_local_cache_disabled;
  if (flag === true) {
    return 'remote_policy_disable';
  }
  if (flag === false || flag === undefined) {
    return 'allowed';
  }
  return 'memory_noop';
}

export class PolicyAttemptLatch {
  private latchedNoop = false;
  private resolvedDecision: PolicyDecisionKind | null = null;

  latchTimeout(): PolicyDecisionKind {
    if (this.resolvedDecision === null) {
      this.latchedNoop = true;
      this.resolvedDecision = 'memory_noop';
    }
    return this.resolvedDecision;
  }

  get isTimeoutLatched(): boolean {
    return this.latchedNoop;
  }

  resolveFromResponse(input: Omit<Parameters<typeof evaluateRemoteCachePolicy>[0], 'timedOutLatched'>): PolicyDecisionKind {
    if (this.latchedNoop) {
      return 'memory_noop';
    }
    const decision = evaluateRemoteCachePolicy({
      ...input,
      timedOutLatched: false,
    });
    this.resolvedDecision = decision;
    return decision;
  }
}

// ============================================================================
// Ownership & Producer Fence Predicates (Unified `installedGen` Naming!)
// ============================================================================

export function matchesRetainedDataOwner(
  meta: Pick<CacheMetaV2, 'boundSessionTag' | 'installedGen' | 'liveDataEpoch'>,
  owner: { sessionTag: string; installedGen: number; liveDataEpoch: number },
): boolean {
  return (
    typeof owner.sessionTag === 'string' &&
    owner.sessionTag.length > 0 &&
    meta.boundSessionTag === owner.sessionTag &&
    meta.installedGen === owner.installedGen &&
    meta.liveDataEpoch === owner.liveDataEpoch
  );
}

export function matchesProducerFence(meta: CacheMetaV2, sourceOwner: SourceOwnerV2): boolean {
  return (
    matchesRetainedDataOwner(meta, sourceOwner) &&
    meta.authTransitionSeq === sourceOwner.authTransitionSeq &&
    meta.allocFenceRev === sourceOwner.allocFenceRev &&
    meta.minValidGen <= sourceOwner.installedGen
  );
}

export function matchesScopeEpoch(meta: CacheMetaV2, sourceOwner: SourceOwnerV2): boolean {
  return (meta.retiredScopeEpochs[sourceOwner.scopeHash] ?? 0) === sourceOwner.startScopeEpoch;
}

export function matchesForegroundUiFence(
  meta: CacheMetaV2,
  sourceOwner: SourceOwnerV2,
): boolean {
  return (
    matchesProducerFence(meta, sourceOwner) &&
    matchesScopeEpoch(meta, sourceOwner) &&
    meta.activeSpaceId === sourceOwner.spaceId &&
    meta.durableScopeRev === sourceOwner.reqDurableScopeRev
  );
}

export function captureSourceOwner(params: {
  meta: CacheMetaV2;
  normalizedOrigin: string;
  userId: string;
  spaceId: string;
  scopeHash: string;
  currentScopeManifestRev?: number;
}): SourceOwnerV2 | null {
  const { meta } = params;
  if (
    !meta.boundSessionTag ||
    meta.installedGen === null ||
    !isHex64String(params.scopeHash)
  ) {
    return null;
  }
  return {
    normalizedOrigin: normalizeOriginString(params.normalizedOrigin),
    userId: params.userId,
    spaceId: params.spaceId,
    scopeHash: params.scopeHash,
    reqDurableScopeRev: meta.durableScopeRev,
    sessionTag: meta.boundSessionTag,
    authTransitionSeq: meta.authTransitionSeq,
    installedGen: meta.installedGen,
    allocFenceRev: meta.allocFenceRev,
    liveDataEpoch: meta.liveDataEpoch,
    startScopeEpoch: meta.retiredScopeEpochs[params.scopeHash] ?? 0,
    reqStartManifestRev:
      params.currentScopeManifestRev ?? (meta.liveManifestRevByScope[params.scopeHash] ?? 0),
  };
}

export function extractValidSourceOwner(rawObjOrJson: unknown): SourceOwnerV2 | null {
  let obj: unknown = rawObjOrJson;
  if (typeof rawObjOrJson === 'string') {
    try {
      obj = JSON.parse(rawObjOrJson);
    } catch {
      return null;
    }
  }
  if (!isPlainObject(obj)) return null;
  const candidate = isPlainObject(obj.sourceOwner) ? obj.sourceOwner : obj;
  if (
    typeof candidate.normalizedOrigin !== 'string' ||
    candidate.normalizedOrigin.trim().length === 0 ||
    typeof candidate.userId !== 'string' ||
    candidate.userId.trim().length === 0 ||
    typeof candidate.spaceId !== 'string' ||
    candidate.spaceId.trim().length === 0 ||
    !isHex64String(candidate.scopeHash) ||
    typeof candidate.reqDurableScopeRev !== 'number' ||
    !Number.isSafeInteger(candidate.reqDurableScopeRev) ||
    !isHex64String(candidate.sessionTag) ||
    typeof candidate.authTransitionSeq !== 'number' ||
    !Number.isSafeInteger(candidate.authTransitionSeq) ||
    typeof candidate.installedGen !== 'number' ||
    !Number.isSafeInteger(candidate.installedGen) ||
    typeof candidate.allocFenceRev !== 'number' ||
    !Number.isSafeInteger(candidate.allocFenceRev) ||
    typeof candidate.liveDataEpoch !== 'number' ||
    !Number.isSafeInteger(candidate.liveDataEpoch) ||
    typeof candidate.startScopeEpoch !== 'number' ||
    !Number.isSafeInteger(candidate.startScopeEpoch) ||
    typeof candidate.reqStartManifestRev !== 'number' ||
    !Number.isSafeInteger(candidate.reqStartManifestRev)
  ) {
    return null;
  }
  return {
    normalizedOrigin: candidate.normalizedOrigin,
    userId: candidate.userId,
    spaceId: candidate.spaceId,
    scopeHash: candidate.scopeHash,
    reqDurableScopeRev: candidate.reqDurableScopeRev,
    sessionTag: candidate.sessionTag,
    authTransitionSeq: candidate.authTransitionSeq,
    installedGen: candidate.installedGen,
    allocFenceRev: candidate.allocFenceRev,
    liveDataEpoch: candidate.liveDataEpoch,
    startScopeEpoch: candidate.startScopeEpoch,
    reqStartManifestRev: candidate.reqStartManifestRev,
  };
}

export function sameOwnerScope(a: SourceOwnerV2, b: SourceOwnerV2): boolean {
  return (
    a.sessionTag === b.sessionTag &&
    a.installedGen === b.installedGen &&
    a.liveDataEpoch === b.liveDataEpoch &&
    a.scopeHash === b.scopeHash
  );
}

// ============================================================================
// Storage, BroadcastChannel, & Strict Acyclic Web Locks Helpers (L1 -> L2 -> L3)
// ============================================================================

export function safeLocalStorage(): Storage | null {
  try {
    return typeof globalThis.localStorage !== 'undefined' ? globalThis.localStorage : null;
  } catch {
    return null;
  }
}

export function safeSessionStorage(): Storage | null {
  try {
    return typeof globalThis.sessionStorage !== 'undefined' ? globalThis.sessionStorage : null;
  } catch {
    return null;
  }
}

export function hasWebLocksSupport(): boolean {
  const nav = typeof navigator !== 'undefined' ? (navigator as Navigator & { locks?: LockManager }) : undefined;
  return typeof nav?.locks?.request === 'function' && typeof nav?.locks?.query === 'function';
}

export function createTimeoutAbortSignal(ms: number): {
  signal: AbortSignal;
  cleanup: () => void;
} {
  const timeoutStatic = (AbortSignal as unknown as { timeout?: (n: number) => AbortSignal }).timeout;
  if (typeof timeoutStatic === 'function') {
    return { signal: timeoutStatic.call(AbortSignal, ms), cleanup: () => {} };
  }
  const controller = new AbortController();
  const timer = globalThis.setTimeout(() => {
    controller.abort(new DOMException('Lock acquisition timed out', 'TimeoutError'));
  }, ms);
  return {
    signal: controller.signal,
    cleanup: () => globalThis.clearTimeout(timer),
  };
}

export function isLockTimeoutError(err: unknown): boolean {
  const name = (err as { name?: string } | null | undefined)?.name;
  return name === 'TimeoutError' || name === 'AbortError';
}

export async function withWebLock<T>(
  lockName: string,
  mode: LockMode,
  fn: () => Promise<T>,
  signal?: AbortSignal,
): Promise<T> {
  const nav = navigator as Navigator & { locks: LockManager };
  const opts: LockOptions = signal ? { mode, signal } : { mode };
  return nav.locks.request(lockName, opts, async () => fn());
}

// Strict outer->inner lock combinations:
// 1) exclusive L1 -> exclusive L3 (all foreground/meta writers, R-Commit, switchActiveSpaceTx, T-Issue, T-MeReconcile, installPreparedKeyringTx, executeWipeTx)
export async function withExclusiveL1AndL3<T>(fn: () => Promise<T>): Promise<T> {
  return withWebLock(LOCK_L1_ANY_PUB, 'exclusive', () =>
    withWebLock(LOCK_L3_VIS_REGISTRY, 'exclusive', fn),
  );
}

// 2) exclusive L3 only (R-Inspect, R-WaitAndSettle step 5, RS-Inspect, V1-Inspect, hide-ack write)
export async function withExclusiveL3Only<T>(fn: () => Promise<T>): Promise<T> {
  return withWebLock(LOCK_L3_VIS_REGISTRY, 'exclusive', fn);
}

// 3) shared L1 -> exclusive L2(S) -> exclusive L3 (scoped eviction commit & RS-Commit(S))
export async function withSharedL1ExclusiveL2ExclusiveL3<T>(
  scopeHash: string,
  fn: () => Promise<T>,
): Promise<T> {
  return withWebLock(LOCK_L1_ANY_PUB, 'shared', () =>
    withWebLock(`${LOCK_L2_SCOPE_PUB_PREFIX}${scopeHash}`, 'exclusive', () =>
      withWebLock(LOCK_L3_VIS_REGISTRY, 'exclusive', fn),
    ),
  );
}

// 4) shared L1 -> shared L2(S) (candidate hydration & ordinary producers across flushSync)
export async function withSharedL1SharedL2<T>(
  scopeHash: string,
  fn: () => Promise<T>,
): Promise<T> {
  return withWebLock(LOCK_L1_ANY_PUB, 'shared', () =>
    withWebLock(`${LOCK_L2_SCOPE_PUB_PREFIX}${scopeHash}`, 'shared', fn),
  );
}

export interface LiveReaderRegistryEntry {
  readerId: string;
  installedGen: number | null;
  scopeHash: string | null;
  visible: boolean;
  updatedAtMs: number;
}

export interface QueriedLiveReaders {
  aliveReaderIds: Set<string>;
  parsedRegByReaderId: Map<string, LiveReaderRegistryEntry>;
  unknownRegAliveReaderIds: string[];
}

export async function queryLiveReadersFromLocks(
  storage: Storage | null = safeLocalStorage(),
): Promise<QueriedLiveReaders> {
  const aliveReaderIds = new Set<string>();
  const parsedRegByReaderId = new Map<string, LiveReaderRegistryEntry>();
  const unknownRegAliveReaderIds: string[] = [];

  if (!hasWebLocksSupport()) {
    return { aliveReaderIds, parsedRegByReaderId, unknownRegAliveReaderIds };
  }
  const snap = await navigator.locks.query();
  const held = snap.held ?? [];
  for (const lock of held) {
    if (typeof lock.name === 'string' && lock.name.startsWith(LOCK_READER_ALIVE_PREFIX)) {
      const rId = lock.name.slice(LOCK_READER_ALIVE_PREFIX.length);
      if (rId) aliveReaderIds.add(rId);
    }
  }
  for (const rId of aliveReaderIds) {
    let rawReg: string | null = null;
    try {
      rawReg = storage?.getItem(`${LS_READER_REG_PREFIX}${rId}`) ?? null;
    } catch {
      rawReg = null;
    }
    if (!rawReg) {
      unknownRegAliveReaderIds.push(rId);
      continue;
    }
    try {
      const parsed = JSON.parse(rawReg) as unknown;
      if (
        isPlainObject(parsed) &&
        parsed.readerId === rId &&
        typeof parsed.visible === 'boolean' &&
        (parsed.installedGen === null ||
          (typeof parsed.installedGen === 'number' && Number.isSafeInteger(parsed.installedGen))) &&
        (parsed.scopeHash === null || isHex64String(parsed.scopeHash))
      ) {
        parsedRegByReaderId.set(rId, {
          readerId: rId,
          installedGen: parsed.installedGen as number | null,
          scopeHash: parsed.scopeHash as string | null,
          visible: parsed.visible,
          updatedAtMs: typeof parsed.updatedAtMs === 'number' ? parsed.updatedAtMs : 0,
        });
      } else {
        unknownRegAliveReaderIds.push(rId);
      }
    } catch {
      unknownRegAliveReaderIds.push(rId);
    }
  }
  return { aliveReaderIds, parsedRegByReaderId, unknownRegAliveReaderIds };
}

export function broadcastCacheCtrlMessage(payload: Record<string, unknown>): void {
  if (typeof BroadcastChannel !== 'function') return;
  try {
    const ch = new BroadcastChannel(BC_CTRL_CHANNEL);
    ch.postMessage(payload);
    ch.close();
  } catch {
    // Optional BroadcastChannel
  }
}

export function listLocalStorageKeysWithPrefix(
  prefix: string,
  storage: Storage | null = safeLocalStorage(),
): string[] {
  if (!storage) return [];
  const out: string[] = [];
  try {
    for (let i = 0; i < storage.length; i += 1) {
      const k = storage.key(i);
      if (k && k.startsWith(prefix)) out.push(k);
    }
  } catch {
    // Ignore storage read failure
  }
  return out;
}

export function dedupStrings(items: Iterable<string>): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const it of items) {
    if (typeof it === 'string' && it.length > 0 && !seen.has(it)) {
      seen.add(it);
      out.push(it);
    }
  }
  return out;
}

export function extractValidParticipantIdsArray(rawTextOrObj: unknown): string[] | null {
  let obj: unknown = rawTextOrObj;
  if (typeof rawTextOrObj === 'string') {
    try {
      obj = JSON.parse(rawTextOrObj);
    } catch {
      return null;
    }
  }
  if (!isPlainObject(obj) || !Array.isArray(obj.participantReaderIds)) return null;
  if (!obj.participantReaderIds.every((id) => typeof id === 'string' && id.length > 0)) {
    return null;
  }
  return dedupStrings(obj.participantReaderIds as string[]);
}

// ============================================================================
// Mirror Self-Healing, T-Issue, T-MeReconcile, switchActiveSpaceTx,
// installPreparedKeyringTx, & 7-Branch executeWipeTx (C2.1)
// ============================================================================

const LS_ACTIVE_SPACE_MIRROR = 'agenthub.ro-cache-active-space-hint.v2';

export function peekWarmSpaceHintForEarlySettings(
  requestedSpaceId: string | null,
  storage: Storage | null = safeLocalStorage(),
): string | null {
  if (!storage || isLocalAdminCacheDisabled(storage)) return null;
  if (getSharedSignedOutSettlement(Date.now(), storage) !== null) return null;
  try {
    const hwm = Number.parseInt(storage.getItem(LS_LOGIN_HWM_MIRROR) ?? '0', 10) || 0;
    if (hwm <= 0) return null;
    const warmSpace = storage.getItem(LS_ACTIVE_SPACE_MIRROR);
    if (!warmSpace) return null;
    return requestedSpaceId || warmSpace;
  } catch {
    return null;
  }
}

export function syncCanonicalMirrorsFromMeta(
  meta: CacheMetaV2,
  storage: Storage | null = safeLocalStorage(),
): void {
  if (!storage) return;
  try {
    const prevMinGen = Number.parseInt(storage.getItem(LS_MIN_VALID_GEN_MIRROR) ?? '0', 10) || 0;
    const prevLoginHwm = Number.parseInt(storage.getItem(LS_LOGIN_HWM_MIRROR) ?? '0', 10) || 0;
    const prevFloor =
      Number.parseInt(storage.getItem(LS_AUTH_TRANSITION_FLOOR_MIRROR) ?? '0', 10) || 0;
    storage.setItem(LS_MIN_VALID_GEN_MIRROR, String(Math.max(prevMinGen, meta.minValidGen)));
    storage.setItem(LS_LOGIN_HWM_MIRROR, String(Math.max(prevLoginHwm, meta.loginEpoch)));
    storage.setItem(
      LS_AUTH_TRANSITION_FLOOR_MIRROR,
      String(Math.max(prevFloor, meta.authTransitionSeq)),
    );
    if (meta.boundSessionTag && meta.installedGen !== null && meta.activeSpaceId) {
      storage.setItem(LS_ACTIVE_SPACE_MIRROR, meta.activeSpaceId);
    } else {
      storage.removeItem(LS_ACTIVE_SPACE_MIRROR);
    }
  } catch {
    // Ignore mirror write errors
  }
}

export async function healMirrorsAndCaptureDispatch(params: {
  requestedSpaceId: string | null;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<RequestDispatchCapture> {
  const storage = params.storage ?? safeLocalStorage();
  const dispatchSettlementId = getSharedSignedOutSettlement(Date.now(), storage)?.settlementId ?? null;
  if (!hasWebLocksSupport()) {
    const floor = Number.parseInt(storage?.getItem(LS_AUTH_TRANSITION_FLOOR_MIRROR) ?? '0', 10) || 0;
    const hwm = Number.parseInt(storage?.getItem(LS_LOGIN_HWM_MIRROR) ?? '0', 10) || 0;
    return {
      reqTransitionFloor: floor,
      dispatchLoginEpochBound: hwm,
      reqScopeRev: 0,
      reqRequestedSpaceId: params.requestedSpaceId,
      dispatchSettlementId,
    };
  }
  return withWebLock(LOCK_MIRROR_WRITER, 'exclusive', async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readonly');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const [rawMeta, rawKr] = await Promise.all([
        idbReq(krStore.get(RO_KEY_META)),
        idbReq(krStore.get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx);
      const meta = normalizeCacheMeta(rawMeta);
      syncCanonicalMirrorsFromMeta(meta, storage);
      const floor = Math.max(
        meta.authTransitionSeq,
        Number.parseInt(storage?.getItem(LS_AUTH_TRANSITION_FLOOR_MIRROR) ?? '0', 10) || 0,
      );
      const hwm = Math.max(
        meta.loginEpoch,
        Number.parseInt(storage?.getItem(LS_LOGIN_HWM_MIRROR) ?? '0', 10) || 0,
      );
      let precomputedScopeIdsPromise: Promise<PrecomputedWarmScopeIdsV2 | null> | null = null;
      const targetSpace = params.requestedSpaceId ?? meta.activeSpaceId;
      if (
        targetSpace &&
        !isLocalAdminCacheDisabled(storage) &&
        meta.boundSessionTag &&
        meta.installedGen !== null &&
        meta.boundUserId &&
        meta.boundNormalizedOrigin &&
        isValidStoredKeyring(rawKr) &&
        rawKr.installedGen === meta.installedGen
      ) {
        const normOrig = meta.boundNormalizedOrigin;
        const boundUid = meta.boundUserId;
        const instGen = meta.installedGen;
        const krSnap = rawKr;
        const retiredEpochsSnap = meta.retiredScopeEpochs;
        precomputedScopeIdsPromise = (async (): Promise<PrecomputedWarmScopeIdsV2 | null> => {
          try {
            const canonicalScope = buildCanonicalScope(normOrig, boundUid, targetSpace);
            const scopeHash = await deriveScopeHash(krSnap.hmacKey, canonicalScope);
            const scopeEpoch = retiredEpochsSnap[scopeHash] ?? 0;
            const [manRecId, actId, arcId] = await Promise.all([
              deriveRecordId(krSnap.hmacKey, canonicalScope, scopeEpoch, 'manifest'),
              deriveRecordId(krSnap.hmacKey, canonicalScope, scopeEpoch, 'inbox:active'),
              deriveRecordId(krSnap.hmacKey, canonicalScope, scopeEpoch, 'inbox:archived'),
            ]);
            return {
              keyId: krSnap.keyId,
              installedGen: instGen,
              normalizedOrigin: normOrig,
              userId: boundUid,
              spaceId: targetSpace,
              scopeHash,
              scopeEpoch,
              manRecId,
              actId,
              arcId,
            };
          } catch {
            return null;
          }
        })();
      }
      return {
        reqTransitionFloor: floor,
        dispatchLoginEpochBound: hwm,
        reqScopeRev: meta.durableScopeRev,
        reqRequestedSpaceId: params.requestedSpaceId,
        dispatchSettlementId,
        hintActiveSpaceId: meta.activeSpaceId,
        hasBoundSession: Boolean(meta.boundSessionTag),
        precomputedScopeIdsPromise,
      };
    } finally {
      db.close();
    }
  });
}

function pushRetireTagFifo(list: string[], tag: string): string[] {
  if (!tag || !isHex64String(tag)) return list;
  const filtered = list.filter((x) => x !== tag);
  filtered.push(tag);
  while (filtered.length > LEDGER_FIFO_CAP) {
    filtered.shift();
  }
  return filtered;
}

function clearOldInstallationMaps(meta: CacheMetaV2): void {
  meta.scopeLruOrder = [];
  meta.retiredScopeEpochs = {};
  meta.liveManifestRevByScope = {};
  meta.corruptDisabledScopes = {};
  meta.durableParentHashByChildByScope = {};
  meta.durableDeletedHashesByScope = {};
}

export async function runTIssueTx(params: {
  issuedSessionTag: string;
  userId: string;
  normalizedOrigin: string;
  spaceId: string | null;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<CacheMetaV2> {
  if (!isHex64String(params.issuedSessionTag)) {
    throw new Error('Invalid issuedSessionTag');
  }
  const storage = params.storage ?? safeLocalStorage();
  return withExclusiveL1AndL3(async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const recStore = tx.objectStore(RO_STORE_RECORDS);
      const meta = normalizeCacheMeta(await idbReq(krStore.get(RO_KEY_META)));

      const mirrorFloor =
        Number.parseInt(storage?.getItem(LS_AUTH_TRANSITION_FLOOR_MIRROR) ?? '0', 10) || 0;
      const mirrorLoginHwm =
        Number.parseInt(storage?.getItem(LS_LOGIN_HWM_MIRROR) ?? '0', 10) || 0;
      const mirrorMinGen =
        Number.parseInt(storage?.getItem(LS_MIN_VALID_GEN_MIRROR) ?? '0', 10) || 1;
      meta.minValidGen = Math.max(meta.minValidGen, mirrorMinGen);
      meta.loginEpoch = Math.max(meta.loginEpoch, mirrorLoginHwm);
      meta.authTransitionSeq = Math.max(meta.authTransitionSeq, mirrorFloor);

      if (meta.boundSessionTag !== params.issuedSessionTag) {
        if (meta.boundSessionTag) {
          meta.retiredSessionTags = pushRetireTagFifo(
            meta.retiredSessionTags,
            meta.boundSessionTag,
          );
        }
        if (meta.installedGen !== null || meta.boundSessionTag !== null) {
          krStore.delete(RO_KEY_KEYRING);
          recStore.clear();
          metricsState.adminDeletes += 1;
          meta.minValidGen = Math.max(meta.minValidGen, (meta.installedGen ?? 0) + 1);
          meta.installedGen = null;
          clearOldInstallationMaps(meta);
        }
        meta.loginEpoch += 1;
        meta.boundAtLoginEpoch = meta.loginEpoch;
        meta.boundSessionTag = params.issuedSessionTag;
      }

      meta.boundUserId = params.userId;
      meta.boundNormalizedOrigin = normalizeOriginString(params.normalizedOrigin);
      meta.activeSpaceId = params.spaceId;
      meta.allocFenceRev += 1;
      meta.liveDataEpoch += 1;
      meta.durableScopeRev += 1;
      meta.authTransitionSeq += 1;
      meta.durableSignedOutState = null;

      krStore.put(meta, RO_KEY_META);
      await idbTxComplete(tx);
      syncCanonicalMirrorsFromMeta(meta, storage);
      broadcastCacheCtrlMessage({ type: 'auth-issued', authTransitionSeq: meta.authTransitionSeq });
      return meta;
    } finally {
      db.close();
    }
  });
}

export type TMeReconcileOutcome =
  | { status: 'accepted'; meta: CacheMetaV2 }
  | { status: 'retry_fresh_me'; reason: 'stale_transition_floor' | 'stale_scope_rev'; currentActiveSpaceId: string | null }
  | { status: 'rejected_retired_tag' };

export async function runTMeReconcileTx(params: {
  activeSessionTag: string;
  userId: string;
  normalizedOrigin: string;
  resolvedSpaceId: string | null;
  reqTransitionFloor: number;
  reqScopeRev: number;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<TMeReconcileOutcome> {
  const storage = params.storage ?? safeLocalStorage();
  return withExclusiveL1AndL3(async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      // Fast readonly check first so warm same-tag boot avoids a LevelDB readwrite fsync!
      const rTx = db.transaction([RO_STORE_KEYRINGS], 'readonly');
      const preMeta = normalizeCacheMeta(await idbReq(rTx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
      await idbTxComplete(rTx);
      const preFloor = Math.max(
        preMeta.authTransitionSeq,
        Number.parseInt(storage?.getItem(LS_AUTH_TRANSITION_FLOOR_MIRROR) ?? '0', 10) || 0,
      );
      if (preMeta.retiredSessionTags.includes(params.activeSessionTag)) {
        return { status: 'rejected_retired_tag' };
      }
      if (params.reqTransitionFloor !== preFloor) {
        return {
          status: 'retry_fresh_me',
          reason: 'stale_transition_floor',
          currentActiveSpaceId: preMeta.activeSpaceId,
        };
      }
      const normOrigPre = normalizeOriginString(params.normalizedOrigin);
      if (preMeta.boundSessionTag === params.activeSessionTag) {
        if (params.reqScopeRev !== preMeta.durableScopeRev) {
          return {
            status: 'retry_fresh_me',
            reason: 'stale_scope_rev',
            currentActiveSpaceId: preMeta.activeSpaceId,
          };
        }
        if (
          preMeta.boundUserId === params.userId &&
          preMeta.boundNormalizedOrigin === normOrigPre &&
          preMeta.activeSpaceId === params.resolvedSpaceId
        ) {
          return { status: 'accepted', meta: preMeta };
        }
      }

      const tx = db.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const recStore = tx.objectStore(RO_STORE_RECORDS);
      const meta = normalizeCacheMeta(await idbReq(krStore.get(RO_KEY_META)));

      const curFloor = Math.max(
        meta.authTransitionSeq,
        Number.parseInt(storage?.getItem(LS_AUTH_TRANSITION_FLOOR_MIRROR) ?? '0', 10) || 0,
      );
      if (meta.retiredSessionTags.includes(params.activeSessionTag)) {
        tx.abort();
        await idbTxComplete(tx).catch(() => undefined);
        return { status: 'rejected_retired_tag' };
      }
      if (params.reqTransitionFloor !== curFloor) {
        tx.abort();
        await idbTxComplete(tx).catch(() => undefined);
        return {
          status: 'retry_fresh_me',
          reason: 'stale_transition_floor',
          currentActiveSpaceId: meta.activeSpaceId,
        };
      }

      if (meta.boundSessionTag === params.activeSessionTag) {
        // Same-tag confirmation MUST check reqScopeRev === meta.durableScopeRev so a late /me from S never overwrites T!
        if (params.reqScopeRev !== meta.durableScopeRev) {
          tx.abort();
          await idbTxComplete(tx).catch(() => undefined);
          return {
            status: 'retry_fresh_me',
            reason: 'stale_scope_rev',
            currentActiveSpaceId: meta.activeSpaceId,
          };
        }
        let mutated = false;
        if (meta.boundUserId !== params.userId) {
          meta.boundUserId = params.userId;
          mutated = true;
        }
        const normOrig = normalizeOriginString(params.normalizedOrigin);
        if (meta.boundNormalizedOrigin !== normOrig) {
          meta.boundNormalizedOrigin = normOrig;
          mutated = true;
        }
        if (meta.activeSpaceId !== params.resolvedSpaceId) {
          meta.activeSpaceId = params.resolvedSpaceId;
          meta.durableScopeRev += 1;
          mutated = true;
        }
        if (mutated) {
          krStore.put(meta, RO_KEY_META);
          await idbTxComplete(tx);
          syncCanonicalMirrorsFromMeta(meta, storage);
        } else {
          await idbTxComplete(tx);
        }
        return { status: 'accepted', meta };
      }

      // Cross-tag first bind!
      if (meta.boundSessionTag) {
        meta.retiredSessionTags = pushRetireTagFifo(meta.retiredSessionTags, meta.boundSessionTag);
      }
      if (meta.installedGen !== null || meta.boundSessionTag !== null) {
        krStore.delete(RO_KEY_KEYRING);
        recStore.clear();
        metricsState.adminDeletes += 1;
        meta.minValidGen = Math.max(meta.minValidGen, (meta.installedGen ?? 0) + 1);
        meta.installedGen = null;
        clearOldInstallationMaps(meta);
      }
      meta.loginEpoch = Math.max(
        meta.loginEpoch,
        Number.parseInt(storage?.getItem(LS_LOGIN_HWM_MIRROR) ?? '0', 10) || 0,
      ) + 1;
      meta.boundAtLoginEpoch = meta.loginEpoch;
      meta.boundSessionTag = params.activeSessionTag;
      meta.boundUserId = params.userId;
      meta.boundNormalizedOrigin = normalizeOriginString(params.normalizedOrigin);
      meta.activeSpaceId = params.resolvedSpaceId;
      meta.allocFenceRev += 1;
      meta.liveDataEpoch += 1;
      meta.durableScopeRev += 1;
      meta.authTransitionSeq = curFloor + 1;
      meta.durableSignedOutState = null;

      krStore.put(meta, RO_KEY_META);
      await idbTxComplete(tx);
      syncCanonicalMirrorsFromMeta(meta, storage);
      return { status: 'accepted', meta };
    } finally {
      db.close();
    }
  });
}

export async function switchActiveSpaceTx(params: {
  nextSpaceId: string | null;
  readerId?: string | null;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<CacheMetaV2> {
  const storage = params.storage ?? safeLocalStorage();
  return withExclusiveL1AndL3(async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readwrite');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const meta = normalizeCacheMeta(await idbReq(krStore.get(RO_KEY_META)));
      meta.activeSpaceId = params.nextSpaceId;
      meta.durableScopeRev += 1;
      krStore.put(meta, RO_KEY_META);
      await idbTxComplete(tx);

      if (params.readerId && storage) {
        const regKey = `${LS_READER_REG_PREFIX}${params.readerId}`;
        try {
          const existing = storage.getItem(regKey);
          const parsed = existing ? (JSON.parse(existing) as Record<string, unknown>) : null;
          storage.setItem(
            regKey,
            JSON.stringify({
              readerId: params.readerId,
              installedGen: parsed && typeof parsed.installedGen === 'number' ? parsed.installedGen : meta.installedGen,
              scopeHash: parsed && typeof parsed.scopeHash === 'string' ? parsed.scopeHash : null,
              visible: false,
              updatedAtMs: Date.now(),
            }),
          );
        } catch {
          // Ignore storage error
        }
      }
      syncCanonicalMirrorsFromMeta(meta, storage);
      broadcastCacheCtrlMessage({
        type: 'foreground-space-changed',
        activeSpaceId: meta.activeSpaceId,
        durableScopeRev: meta.durableScopeRev,
      });
      return meta;
    } finally {
      db.close();
    }
  });
}

export interface WarmPrefetchedScopeHintV2 {
  scopeHash: string;
  scopeEpoch: number;
  manRecId: string;
  actId?: string;
  arcId?: string;
  manRow: EncryptedRecordRowV2;
  manifest: ScopeManifestV2;
}

export function hasPendingLocalRetireKeys(storage?: Storage | null): boolean {
  const eff = storage === undefined ? safeLocalStorage() : storage;
  if (!eff) return false;
  try {
    return (
      listLocalStorageKeysWithPrefix(LS_RETIRE_OP_PREFIX, eff).length > 0 ||
      Boolean(eff.getItem(LS_LEGACY_WIPE_PENDING_V1))
    );
  } catch {
    return false;
  }
}

export async function installPreparedKeyringTx(params: {
  webPolicyBinding: WebPolicyBinding;
  forceRotate?: boolean;
  warmPrefetchScope?: {
    normalizedOrigin: string;
    userId: string;
    spaceId: string;
    precomputedIds?: PrecomputedWarmScopeIdsV2 | null;
  };
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<{
  installed: boolean;
  meta: CacheMetaV2;
  keyring: StoredKeyringV2 | null;
  prefetchedScope?: WarmPrefetchedScopeHintV2;
}> {
  const storage = params.storage ?? safeLocalStorage();
  if (
    !params.forceRotate &&
    params.webPolicyBinding.installedGen !== null &&
    !hasPendingLocalRetireKeys(storage)
  ) {
    // Fast readonly pre-check inside exclusive L1 -> exclusive L3 so warm boot skips WebCrypto generateKey & LevelDB fsync when keyring is already installed!
    const fastCheck = await withExclusiveL1AndL3(async () => {
      try {
        const dbFast = await openReadonlyCacheDb(params.idbFactory);
        try {
          const preIds = params.warmPrefetchScope?.precomputedIds ?? null;
          const canSpeculateManRow =
            preIds !== null &&
            params.warmPrefetchScope !== undefined &&
            preIds.normalizedOrigin === params.warmPrefetchScope.normalizedOrigin &&
            preIds.userId === params.warmPrefetchScope.userId &&
            preIds.spaceId === params.warmPrefetchScope.spaceId;
          const txFast = dbFast.transaction(
            canSpeculateManRow ? [RO_STORE_KEYRINGS, RO_STORE_RECORDS] : [RO_STORE_KEYRINGS],
            'readonly',
          );
          const [rawM, rawK, specManRow] = await Promise.all([
            idbReq(txFast.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
            idbReq(txFast.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
            canSpeculateManRow
              ? idbReq(
                  txFast
                    .objectStore(RO_STORE_RECORDS)
                    .get(buildRecordPrimaryKey(preIds.scopeHash, preIds.manRecId)),
                )
              : Promise.resolve(undefined),
          ]);
          await idbTxComplete(txFast);
          const fastMeta = normalizeCacheMeta(rawM);
          if (!matchesWebPolicyBinding(fastMeta, params.webPolicyBinding)) {
            return { done: true as const, res: { installed: false, meta: fastMeta, keyring: null } };
          }
          if (
            fastMeta.unsettledRetireOps.length === 0 &&
            fastMeta.installedGen !== null &&
            fastMeta.installedGen >= fastMeta.minValidGen &&
            isValidStoredKeyring(rawK) &&
            rawK.installedGen === fastMeta.installedGen &&
            rawK.installedLiveEpoch === fastMeta.liveDataEpoch
          ) {
            let prefetchedScope: WarmPrefetchedScopeHintV2 | undefined;
            if (params.warmPrefetchScope) {
              const canonicalScope = buildCanonicalScope(
                params.warmPrefetchScope.normalizedOrigin,
                params.warmPrefetchScope.userId,
                params.warmPrefetchScope.spaceId,
              );
              const matchedPreIds =
                canSpeculateManRow &&
                preIds !== null &&
                preIds.keyId === rawK.keyId &&
                preIds.installedGen === rawK.installedGen
                  ? preIds
                  : null;
              const scopeHash = matchedPreIds
                ? matchedPreIds.scopeHash
                : await deriveScopeHash(rawK.hmacKey, canonicalScope);
              const scopeEpoch = fastMeta.retiredScopeEpochs[scopeHash] ?? 0;
              const expectedLiveRev = fastMeta.liveManifestRevByScope[scopeHash] ?? 0;
              if (!fastMeta.corruptDisabledScopes[scopeHash] && expectedLiveRev > 0) {
                let manRecId: string;
                let manRow: EncryptedRecordRowV2 | undefined;
                if (matchedPreIds && matchedPreIds.scopeEpoch === scopeEpoch) {
                  manRecId = matchedPreIds.manRecId;
                  manRow = specManRow as EncryptedRecordRowV2 | undefined;
                } else {
                  manRecId = await deriveRecordId(
                    rawK.hmacKey,
                    canonicalScope,
                    scopeEpoch,
                    'manifest',
                  );
                  const txMan = dbFast.transaction([RO_STORE_RECORDS], 'readonly');
                  manRow = (await idbReq(
                    txMan
                      .objectStore(RO_STORE_RECORDS)
                      .get(buildRecordPrimaryKey(scopeHash, manRecId)),
                  )) as EncryptedRecordRowV2 | undefined;
                  await idbTxComplete(txMan);
                }
                if (manRow) {
                  try {
                    const dec = await decryptBusinessJsonRecord<ScopeManifestV2>({
                      keyring: rawK,
                      canonicalScope,
                      scopeEpoch,
                      canonicalLogicalKey: 'manifest',
                      row: manRow,
                      precomputedRecordId: manRecId,
                    });
                    if (isValidScopeManifest(dec, scopeEpoch) && dec.manifestRev === expectedLiveRev) {
                      prefetchedScope = {
                        scopeHash,
                        scopeEpoch,
                        manRecId,
                        actId:
                          matchedPreIds && matchedPreIds.scopeEpoch === scopeEpoch
                            ? matchedPreIds.actId
                            : undefined,
                        arcId:
                          matchedPreIds && matchedPreIds.scopeEpoch === scopeEpoch
                            ? matchedPreIds.arcId
                            : undefined,
                        manRow,
                        manifest: dec,
                      };
                    }
                  } catch {
                    prefetchedScope = undefined;
                  }
                }
              }
            }
            return {
              done: true as const,
              res: { installed: true, meta: fastMeta, keyring: rawK, prefetchedScope },
            };
          }
        } finally {
          dbFast.close();
        }
      } catch {
        // Fall through to full readwrite path
      }
      return { done: false as const };
    });
    if (fastCheck.done) {
      return fastCheck.res;
    }
  }
  // Pre-generate fresh non-extractable CryptoKeys outside IDB tx so IDB tx never awaits WebCrypto!
  const candidateCryptoKeys = await generateNonExtractableKeyring({
    installedGen: 1,
    installedAtLoginEpoch: 1,
    installedLiveEpoch: 1,
  });

  return withExclusiveL1AndL3(async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const recStore = tx.objectStore(RO_STORE_RECORDS);
      const [rawMeta, rawKr] = await Promise.all([
        idbReq(krStore.get(RO_KEY_META)),
        idbReq(krStore.get(RO_KEY_KEYRING)),
      ]);
      const meta = normalizeCacheMeta(rawMeta);

      if (!matchesWebPolicyBinding(meta, params.webPolicyBinding)) {
        tx.abort();
        await idbTxComplete(tx).catch(() => undefined);
        return { installed: false, meta, keyring: null };
      }

      if (
        !params.forceRotate &&
        meta.installedGen !== null &&
        meta.installedGen >= meta.minValidGen &&
        isValidStoredKeyring(rawKr) &&
        rawKr.installedGen === meta.installedGen &&
        rawKr.installedLiveEpoch === meta.liveDataEpoch
      ) {
        await idbTxComplete(tx);
        return { installed: true, meta, keyring: rawKr };
      }

      // Same-tag rotation or initial allocation
      if (meta.installedGen !== null) {
        recStore.clear();
        metricsState.adminDeletes += 1;
        clearOldInstallationMaps(meta);
        meta.minValidGen = Math.max(meta.minValidGen, meta.installedGen + 1);
        meta.allocFenceRev += 1;
        meta.liveDataEpoch += 1;
        meta.durableScopeRev += 1;
      } else {
        meta.liveDataEpoch = Math.max(1, meta.liveDataEpoch);
      }

      const mirrorMinGen =
        Number.parseInt(storage?.getItem(LS_MIN_VALID_GEN_MIRROR) ?? '0', 10) || 1;
      const nextGen = Math.max(meta.minValidGen, mirrorMinGen, (meta.installedGen ?? 0) + 1);
      meta.minValidGen = nextGen;
      meta.installedGen = nextGen;

      const finalKeyring: StoredKeyringV2 = {
        schemaVersion: 2,
        keyId: candidateCryptoKeys.keyId,
        installedGen: nextGen,
        installedAtLoginEpoch: meta.boundAtLoginEpoch || meta.loginEpoch || 1,
        installedLiveEpoch: meta.liveDataEpoch,
        aesKey: candidateCryptoKeys.aesKey,
        hmacKey: candidateCryptoKeys.hmacKey,
      };

      krStore.put(finalKeyring, RO_KEY_KEYRING);
      krStore.put(meta, RO_KEY_META);
      await idbTxComplete(tx);
      syncCanonicalMirrorsFromMeta(meta, storage);
      return { installed: true, meta, keyring: finalKeyring };
    } finally {
      db.close();
    }
  });
}

export type WipeCauseV2 =
  | {
      kind: 'logout_or_401';
      targetSessionTag?: string | null;
      dispatchLoginEpochBound?: number;
      signedOutWitness?: DurableSignedOutWitnessV2 | null;
    }
  | {
      kind: 'remote_policy_disable';
      webPolicyBinding: WebPolicyBinding;
    }
  | {
      kind: 'local_admin_disable';
    }
  | {
      kind: 'retire_historical_tag';
      historicalSessionTag: string;
    }
  | {
      kind: 'escalation';
      evictOpId: string;
      owner: SourceOwnerV2 | null;
      waitEnvText: string | null;
    };

export interface ExecuteWipeResult {
  branch: 1 | 2 | 3 | 4 | 5 | 6 | 7;
  didErase: boolean;
  retireOpEntry: UnsettledRetireOpEntry | null;
  meta: CacheMetaV2;
  migratedLegacyV1: boolean;
}

export async function executeWipeTxInExclusiveL1L3(params: {
  retireOpId: string;
  cause: WipeCauseV2;
  initialParticipantIds?: string[];
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<ExecuteWipeResult> {
  const storage = params.storage ?? safeLocalStorage();
  const liveReaders = await queryLiveReadersFromLocks(storage);
  const allLiveVisibleInstallationReaders: string[] = [];
  for (const [rId, reg] of liveReaders.parsedRegByReaderId.entries()) {
    if (reg.visible) allLiveVisibleInstallationReaders.push(rId);
  }
  const allLiveUnknownRegReaders = liveReaders.unknownRegAliveReaderIds;

  const db = await openReadonlyCacheDb(params.idbFactory);
  try {
    const tx = db.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
    const krStore = tx.objectStore(RO_STORE_KEYRINGS);
    const recStore = tx.objectStore(RO_STORE_RECORDS);

    const [rawMeta, allRecordKeys] = await Promise.all([
      idbReq(krStore.get(RO_KEY_META)),
      idbReq(recStore.getAllKeys()),
    ]);
    const meta = normalizeCacheMeta(rawMeta);
    const mirrorMinGen =
      Number.parseInt(storage?.getItem(LS_MIN_VALID_GEN_MIRROR) ?? '0', 10) || 1;
    meta.minValidGen = Math.max(meta.minValidGen, mirrorMinGen);

    // Pre-step: One-time legacy R1 wipe-pending.v1 atomic migration inside the same IDB tx!
    let migratedLegacyV1 = false;
    const hasLegacyPending = Boolean(storage?.getItem(LS_LEGACY_WIPE_PENDING_V1));
    if (!meta.legacyWipeV1Migrated && hasLegacyPending) {
      migratedLegacyV1 = true;
      meta.legacyWipeV1Migrated = true;
      krStore.delete(RO_KEY_KEYRING);
      recStore.clear();
      metricsState.adminDeletes += 1;
      meta.minValidGen = Math.max(meta.minValidGen, (meta.installedGen ?? 0) + 1);
      meta.installedGen = null;
      meta.allocFenceRev += 1;
      meta.liveDataEpoch += 1;
      meta.durableScopeRev += 1;
      clearOldInstallationMaps(meta);
    }

    const computeFinalParticipants = (extraInitial: string[] = []) =>
      dedupStrings([
        ...(params.initialParticipantIds ?? []),
        ...extraInitial,
        ...allLiveVisibleInstallationReaders,
        ...allLiveUnknownRegReaders,
      ]);

    const cause = params.cause;
    let branch: 1 | 2 | 3 | 4 | 5 | 6 | 7 = 5;
    let didErase = false;
    let retireOpEntry: UnsettledRetireOpEntry | null = null;

    if (cause.kind === 'escalation') {
      branch = 7;
      const alreadyHandled =
        meta.escalatedEvictOpIds.includes(cause.evictOpId) ||
        meta.settledScopeEvictOpIds.includes(cause.evictOpId) ||
        Object.values(meta.appliedEvictOpIdsByScope).some((arr) =>
          arr.includes(cause.evictOpId),
        );
      const hasCorruptPk = allRecordKeys.some((k) => parseRecordPrimaryKey(k) === null);
      const rawMarkerStillPresent =
        Boolean(storage?.getItem(`${LS_EVICT_OP_PREFIX}${cause.evictOpId}`)) ||
        Boolean(storage?.getItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${cause.evictOpId}`));

      const ownerMatches =
        cause.owner === null ? meta.installedGen !== null || hasCorruptPk : matchesRetainedDataOwner(meta, cause.owner);

      if (!alreadyHandled && (hasCorruptPk || rawMarkerStillPresent) && ownerMatches) {
        const newMinValidGen = Math.max(meta.minValidGen, (meta.installedGen ?? 0) + 1);
        const waitParticipants = extractValidParticipantIdsArray(cause.waitEnvText) ?? [];
        const pEscalateFinal = computeFinalParticipants(waitParticipants);
        const escalateRetireOpId = `retire-from-escalate:${cause.evictOpId}`;

        krStore.delete(RO_KEY_KEYRING);
        recStore.clear();
        metricsState.adminDeletes += 1;
        meta.minValidGen = newMinValidGen;
        meta.installedGen = null;
        meta.allocFenceRev += 1;
        meta.liveDataEpoch += 1;
        meta.durableScopeRev += 1;
        clearOldInstallationMaps(meta);

        meta.escalatedEvictOpIds = dedupStrings([
          ...meta.escalatedEvictOpIds,
          cause.evictOpId,
        ]);
        retireOpEntry = {
          retireOpId: escalateRetireOpId,
          minValidGen: newMinValidGen,
          participantReaderIds: pEscalateFinal,
        };
        meta.unsettledRetireOps.push(retireOpEntry);
        didErase = true;
      }
    } else if (cause.kind === 'local_admin_disable') {
      branch = 4;
      const newMinValidGen = Math.max(meta.minValidGen, (meta.installedGen ?? 0) + 1);
      krStore.delete(RO_KEY_KEYRING);
      recStore.clear();
      metricsState.adminDeletes += 1;
      meta.minValidGen = newMinValidGen;
      meta.installedGen = null;
      meta.allocFenceRev += 1;
      meta.liveDataEpoch += 1;
      meta.durableScopeRev += 1;
      clearOldInstallationMaps(meta);
      // Preserve boundSessionTag so re-enabling admin toggle on same cookie rebuilds cleanly!
      retireOpEntry = {
        retireOpId: params.retireOpId,
        minValidGen: newMinValidGen,
        participantReaderIds: computeFinalParticipants(),
      };
      meta.unsettledRetireOps.push(retireOpEntry);
      didErase = true;
    } else if (cause.kind === 'remote_policy_disable') {
      branch = 3;
      if (matchesWebPolicyBinding(meta, cause.webPolicyBinding)) {
        const newMinValidGen = Math.max(meta.minValidGen, (meta.installedGen ?? 0) + 1);
        krStore.delete(RO_KEY_KEYRING);
        recStore.clear();
        metricsState.adminDeletes += 1;
        meta.minValidGen = newMinValidGen;
        meta.installedGen = null;
        meta.allocFenceRev += 1;
        meta.liveDataEpoch += 1;
        meta.durableScopeRev += 1;
        clearOldInstallationMaps(meta);
        // Preserve boundSessionTag for same-session re-enable!
        retireOpEntry = {
          retireOpId: params.retireOpId,
          minValidGen: newMinValidGen,
          participantReaderIds: computeFinalParticipants(),
        };
        meta.unsettledRetireOps.push(retireOpEntry);
        didErase = true;
      }
    } else if (cause.kind === 'retire_historical_tag') {
      branch = 6;
      const tag = cause.historicalSessionTag;
      if (tag && tag !== meta.boundSessionTag) {
        if (!meta.retiredSessionTags.includes(tag)) {
          meta.retiredSessionTags = pushRetireTagFifo(meta.retiredSessionTags, tag);
          meta.allocFenceRev += 1; // Keep B's keyring, records, and minValidGen intact!
        }
      }
    } else if (cause.kind === 'logout_or_401') {
      const targetTag = cause.targetSessionTag ?? null;
      if (targetTag && isHex64String(targetTag)) {
        if (meta.boundSessionTag === targetTag) {
          // Branch 1: Matches active or bound-only session!
          branch = 1;
          const newMinValidGen = Math.max(meta.minValidGen, (meta.installedGen ?? 0) + 1);
          meta.retiredSessionTags = pushRetireTagFifo(meta.retiredSessionTags, targetTag);
          krStore.delete(RO_KEY_KEYRING);
          recStore.clear();
          metricsState.adminDeletes += 1;
          meta.minValidGen = newMinValidGen;
          meta.installedGen = null;
          meta.boundSessionTag = null;
          meta.boundUserId = null;
          meta.activeSpaceId = null;
          meta.allocFenceRev += 1;
          meta.liveDataEpoch += 1;
          meta.durableScopeRev += 1;
          meta.authTransitionSeq += 1;
          if (cause.signedOutWitness) {
            meta.durableSignedOutState = cause.signedOutWitness;
          }
          clearOldInstallationMaps(meta);
          retireOpEntry = {
            retireOpId: params.retireOpId,
            minValidGen: newMinValidGen,
            participantReaderIds: computeFinalParticipants(),
          };
          meta.unsettledRetireOps.push(retireOpEntry);
          didErase = true;
        } else {
          // Branch 6: Unrelated historical tag!
          branch = 6;
          if (!meta.retiredSessionTags.includes(targetTag)) {
            meta.retiredSessionTags = pushRetireTagFifo(meta.retiredSessionTags, targetTag);
            meta.allocFenceRev += 1;
          }
        }
      } else {
        // Untagged 401 / logout
        const boundEpoch = meta.boundAtLoginEpoch || meta.loginEpoch;
        const reqBound = cause.dispatchLoginEpochBound ?? meta.loginEpoch;
        if (meta.boundSessionTag === null && meta.installedGen === null) {
          // Branch 5: Empty unbound DB
          branch = 5;
          meta.allocFenceRev += 1;
          meta.durableScopeRev += 1;
          if (cause.signedOutWitness) {
            meta.durableSignedOutState = cause.signedOutWitness;
          }
        } else if (reqBound < boundEpoch) {
          // Branch 2: Stale untagged 401 from an older loginEpoch (< winner B's boundAtLoginEpoch)!
          branch = 2;
        } else {
          // Branch 1: Covers current active or bound-only session!
          branch = 1;
          if (meta.boundSessionTag) {
            meta.retiredSessionTags = pushRetireTagFifo(
              meta.retiredSessionTags,
              meta.boundSessionTag,
            );
          }
          const newMinValidGen = Math.max(meta.minValidGen, (meta.installedGen ?? 0) + 1);
          krStore.delete(RO_KEY_KEYRING);
          recStore.clear();
          metricsState.adminDeletes += 1;
          meta.minValidGen = newMinValidGen;
          meta.installedGen = null;
          meta.boundSessionTag = null;
          meta.boundUserId = null;
          meta.activeSpaceId = null;
          meta.allocFenceRev += 1;
          meta.liveDataEpoch += 1;
          meta.durableScopeRev += 1;
          meta.authTransitionSeq += 1;
          if (cause.signedOutWitness) {
            meta.durableSignedOutState = cause.signedOutWitness;
          }
          clearOldInstallationMaps(meta);
          retireOpEntry = {
            retireOpId: params.retireOpId,
            minValidGen: newMinValidGen,
            participantReaderIds: computeFinalParticipants(),
          };
          meta.unsettledRetireOps.push(retireOpEntry);
          didErase = true;
        }
      }
    }

    krStore.put(meta, RO_KEY_META);
    await idbTxComplete(tx);

    // Remove legacy v1 pending key ONLY AFTER atomic IDB tx commits meta.legacyWipeV1Migrated = true!
    if (migratedLegacyV1 && storage) {
      try {
        storage.removeItem(LS_LEGACY_WIPE_PENDING_V1);
      } catch {
        // Ignore storage error
      }
    }
    syncCanonicalMirrorsFromMeta(meta, storage);
    return { branch, didErase, retireOpEntry, meta, migratedLegacyV1 };
  } finally {
    db.close();
  }
}

// ============================================================================
// 5-Step Retire Lifecycle & Lock-Acyclic R-Inspect -> R-Commit -> R-WaitAndSettle
// ============================================================================

export async function waitZeroLockForRetireParticipants(params: {
  retireOpId: string;
  participantReaderIds: readonly string[];
  storage?: Storage | null;
  maxWaitMs?: number;
  pollIntervalMs?: number;
}): Promise<boolean> {
  if (params.participantReaderIds.length === 0) return true;
  const storage = params.storage ?? safeLocalStorage();
  const pollMs = params.pollIntervalMs ?? 25;
  const deadline = params.maxWaitMs !== undefined ? Date.now() + params.maxWaitMs : Infinity;

  while (true) {
    const live = await queryLiveReadersFromLocks(storage);
    let allSettled = true;
    for (const rId of params.participantReaderIds) {
      if (!live.aliveReaderIds.has(rId)) continue; // Window closed!
      let ackVal: string | null = null;
      try {
        ackVal = storage?.getItem(`${LS_HIDE_ACK_PREFIX}${params.retireOpId}.${rId}`) ?? null;
      } catch {
        ackVal = null;
      }
      if (ackVal === '1') continue;
      const reg = live.parsedRegByReaderId.get(rId);
      if (reg && reg.visible === false) continue;
      allSettled = false;
      break;
    }
    if (allSettled) return true;
    if (Date.now() >= deadline) return false;
    await new Promise((r) => globalThis.setTimeout(r, pollMs));
  }
}

export async function settleRetireOpsInExclusiveL3(params: {
  retireOpIds: readonly string[];
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<void> {
  if (params.retireOpIds.length === 0) return;
  const storage = params.storage ?? safeLocalStorage();
  await withExclusiveL3Only(async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readwrite');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const meta = normalizeCacheMeta(await idbReq(krStore.get(RO_KEY_META)));
      const now = Date.now();
      const targetSet = new Set(params.retireOpIds);
      const remaining: UnsettledRetireOpEntry[] = [];
      for (const entry of meta.unsettledRetireOps) {
        if (targetSet.has(entry.retireOpId)) {
          if (!meta.settledRetireOpIds.some((s) => s.retireOpId === entry.retireOpId)) {
            meta.settledRetireOpIds.push({
              retireOpId: entry.retireOpId,
              minValidGen: entry.minValidGen,
              settledAtMs: now,
            });
          }
        } else {
          remaining.push(entry);
        }
      }
      while (meta.settledRetireOpIds.length > LEDGER_FIFO_CAP) {
        meta.settledRetireOpIds.shift();
      }
      meta.unsettledRetireOps = remaining;
      krStore.put(meta, RO_KEY_META);
      await idbTxComplete(tx);
    } finally {
      db.close();
    }
    if (storage) {
      for (const id of params.retireOpIds) {
        try {
          storage.removeItem(`${LS_RETIRE_OP_PREFIX}${id}`);
        } catch {
          // Ignore
        }
        const ackPrefix = `${LS_HIDE_ACK_PREFIX}${id}.`;
        for (const k of listLocalStorageKeysWithPrefix(ackPrefix, storage)) {
          try {
            storage.removeItem(k);
          } catch {
            // Ignore
          }
        }
      }
    }
  });
}

export async function runFiveStepRetireWriter(params: {
  retireOpId?: string;
  cause: WipeCauseV2;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
  waitTimeoutMs?: number;
}): Promise<ExecuteWipeResult & { allParticipantsSettled: boolean }> {
  const storage = params.storage ?? safeLocalStorage();
  const retireOpId = params.retireOpId ?? `retire-${randomHex(12)}`;

  // Steps 1-3 inside exclusive L1 -> exclusive L3, then IMMEDIATELY release both locks!
  const wipeRes = await withExclusiveL1AndL3(async () => {
    const liveInitial = await queryLiveReadersFromLocks(storage);
    const initialParticipants = dedupStrings([
      ...Array.from(liveInitial.parsedRegByReaderId.values())
        .filter((r) => r.visible)
        .map((r) => r.readerId),
      ...liveInitial.unknownRegAliveReaderIds,
    ]);

    if (storage && params.cause.kind !== 'escalation') {
      try {
        storage.setItem(
          `${LS_RETIRE_OP_PREFIX}${retireOpId}`,
          JSON.stringify({
            retireOpId,
            cause: params.cause,
            phase: 'prepared',
            targetMaxGen: 0,
            participantReaderIds: initialParticipants,
          }),
        );
      } catch {
        // Ignore storage write error
      }
    }

    const res = await executeWipeTxInExclusiveL1L3({
      retireOpId,
      cause: params.cause,
      initialParticipantIds: initialParticipants,
      idbFactory: params.idbFactory,
      storage,
    });

    if (res.didErase && res.retireOpEntry) {
      const effId = res.retireOpEntry.retireOpId;
      if (storage) {
        if (effId !== retireOpId) {
          try {
            storage.removeItem(`${LS_RETIRE_OP_PREFIX}${retireOpId}`);
          } catch {
            // Ignore
          }
        }
        if (params.cause.kind === 'escalation') {
          try {
            storage.removeItem(`${LS_EVICT_OP_PREFIX}${params.cause.evictOpId}`);
            storage.removeItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${params.cause.evictOpId}`);
          } catch {
            // Ignore
          }
        }
        try {
          storage.setItem(
            `${LS_RETIRE_OP_PREFIX}${effId}`,
            JSON.stringify({
              retireOpId: effId,
              cause: params.cause,
              phase: 'erased',
              minValidGen: res.retireOpEntry.minValidGen,
              participantReaderIds: res.retireOpEntry.participantReaderIds,
            }),
          );
        } catch {
          // Ignore
        }
      }
      broadcastCacheCtrlMessage({
        type: 'retire-erased',
        retireOpId: effId,
        minValidGen: res.retireOpEntry.minValidGen,
      });
    } else if (storage) {
      // Silent settle for non-erasing branches (2, 3-stale, 5, 6, 7-stale)!
      try {
        storage.removeItem(`${LS_RETIRE_OP_PREFIX}${retireOpId}`);
        if (params.cause.kind === 'escalation') {
          storage.removeItem(`${LS_EVICT_OP_PREFIX}${params.cause.evictOpId}`);
          storage.removeItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${params.cause.evictOpId}`);
        }
      } catch {
        // Ignore
      }
    }
    return res;
  });

  // Step 4: Wait in ZERO-LOCK state!
  if (!wipeRes.didErase || !wipeRes.retireOpEntry) {
    return { ...wipeRes, allParticipantsSettled: true };
  }
  const allSettled = await waitZeroLockForRetireParticipants({
    retireOpId: wipeRes.retireOpEntry.retireOpId,
    participantReaderIds: wipeRes.retireOpEntry.participantReaderIds,
    storage,
    maxWaitMs: params.waitTimeoutMs,
  });

  // Step 5: Short critical section in exclusive L3 ONLY!
  if (allSettled) {
    await settleRetireOpsInExclusiveL3({
      retireOpIds: [wipeRes.retireOpEntry.retireOpId],
      idbFactory: params.idbFactory,
      storage,
    });
  }
  return { ...wipeRes, allParticipantsSettled: allSettled };
}

function isPreparedRetireOpStillApplicable(
  parsedOp: Record<string, unknown>,
  meta: CacheMetaV2,
  storage: Storage | null,
): { applicable: boolean; cause: WipeCauseV2 | null; initialParticipants: string[] } {
  const initialParticipants = extractValidParticipantIdsArray(parsedOp) ?? [];
  const rawCause = parsedOp.cause;
  if (!isPlainObject(rawCause) || typeof rawCause.kind !== 'string') {
    return { applicable: false, cause: null, initialParticipants };
  }
  if (rawCause.kind === 'local_admin_disable') {
    const targetMaxGen =
      typeof parsedOp.targetMaxGen === 'number' && Number.isFinite(parsedOp.targetMaxGen)
        ? parsedOp.targetMaxGen
        : null;
    if (!isLocalAdminCacheDisabled(storage)) {
      if (meta.installedGen === null) {
        return { applicable: false, cause: null, initialParticipants };
      }
      if (targetMaxGen === null || targetMaxGen <= 0 || meta.installedGen > targetMaxGen) {
        return { applicable: false, cause: null, initialParticipants };
      }
    }
    return { applicable: true, cause: { kind: 'local_admin_disable' }, initialParticipants };
  }
  if (rawCause.kind === 'remote_policy_disable') {
    const binding = rawCause.webPolicyBinding as WebPolicyBinding | undefined;
    if (!binding || !isPlainObject(binding) || !matchesWebPolicyBinding(meta, binding)) {
      return { applicable: false, cause: null, initialParticipants };
    }
    return {
      applicable: true,
      cause: { kind: 'remote_policy_disable', webPolicyBinding: binding },
      initialParticipants,
    };
  }
  if (rawCause.kind === 'logout_or_401') {
    const targetTag = typeof rawCause.targetSessionTag === 'string' ? rawCause.targetSessionTag : null;
    const epochBound =
      typeof rawCause.dispatchLoginEpochBound === 'number'
        ? rawCause.dispatchLoginEpochBound
        : undefined;
    if (targetTag) {
      if (meta.boundSessionTag !== targetTag && meta.retiredSessionTags.includes(targetTag)) {
        return { applicable: false, cause: null, initialParticipants };
      }
      return {
        applicable: true,
        cause: { kind: 'logout_or_401', targetSessionTag: targetTag, dispatchLoginEpochBound: epochBound },
        initialParticipants,
      };
    }
    const curEpoch = meta.boundAtLoginEpoch || meta.loginEpoch;
    if (epochBound !== undefined && epochBound < curEpoch) {
      return { applicable: false, cause: null, initialParticipants };
    }
    return {
      applicable: true,
      cause: { kind: 'logout_or_401', dispatchLoginEpochBound: epochBound },
      initialParticipants,
    };
  }
  if (rawCause.kind === 'retire_historical_tag' && typeof rawCause.historicalSessionTag === 'string') {
    if (meta.retiredSessionTags.includes(rawCause.historicalSessionTag)) {
      return { applicable: false, cause: null, initialParticipants };
    }
    return {
      applicable: true,
      cause: { kind: 'retire_historical_tag', historicalSessionTag: rawCause.historicalSessionTag },
      initialParticipants,
    };
  }
  return { applicable: false, cause: null, initialParticipants };
}

export async function runAcyclicRetireRecovery(params: {
  idbFactory?: IDBFactory;
  storage?: Storage | null;
  waitTimeoutMs?: number;
}): Promise<{ settledIds: string[]; pendingIds: string[]; latestMeta: CacheMetaV2 | null }> {
  const storage = params.storage ?? safeLocalStorage();
  const toWaitMap = new Map<string, UnsettledRetireOpEntry>();
  const toCommitIds: string[] = [];
  let latestMeta: CacheMetaV2 | null = null;

  // Phase R-Inspect: ONLY hold exclusive L3, NEVER request L1 inside L3!
  await withExclusiveL3Only(async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    let meta: CacheMetaV2;
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readonly');
      meta = normalizeCacheMeta(await idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
      await idbTxComplete(tx);
    } finally {
      db.close();
    }
    latestMeta = meta;

    // Legacy R1 pending check
    if (!meta.legacyWipeV1Migrated && Boolean(storage?.getItem(LS_LEGACY_WIPE_PENDING_V1))) {
      toCommitIds.push('__legacy_wipe_v1__');
    }

    const settledLookup = new Set(meta.settledRetireOpIds.map((s) => s.retireOpId));
    const unsettledMap = new Map(meta.unsettledRetireOps.map((u) => [u.retireOpId, u]));
    const lsKeys = listLocalStorageKeysWithPrefix(LS_RETIRE_OP_PREFIX, storage);
    const allIds = dedupStrings([
      ...meta.unsettledRetireOps.map((u) => u.retireOpId),
      ...lsKeys.map((k) => k.slice(LS_RETIRE_OP_PREFIX.length)),
    ]);

    const cleanIdAndAcks = (id: string) => {
      if (!storage) return;
      try {
        storage.removeItem(`${LS_RETIRE_OP_PREFIX}${id}`);
        for (const ak of listLocalStorageKeysWithPrefix(`${LS_HIDE_ACK_PREFIX}${id}.`, storage)) {
          storage.removeItem(ak);
        }
      } catch {
        // Ignore
      }
    };

    for (const id of allIds) {
      let parsedLs: Record<string, unknown> | null = null;
      const rawLs = storage?.getItem(`${LS_RETIRE_OP_PREFIX}${id}`) ?? null;
      if (rawLs) {
        try {
          const cand = JSON.parse(rawLs);
          if (isPlainObject(cand)) parsedLs = cand;
        } catch {
          parsedLs = null;
        }
      }

      // Priority 1: In meta.settledRetireOpIds
      if (settledLookup.has(id)) {
        cleanIdAndAcks(id);
        continue;
      }

      // Priority 2: In meta.unsettledRetireOps (strictly BEFORE any ownerBinding staleness check!)
      const unsettled = unsettledMap.get(id);
      if (unsettled) {
        if (!parsedLs || parsedLs.phase !== 'erased') {
          try {
            storage?.setItem(
              `${LS_RETIRE_OP_PREFIX}${id}`,
              JSON.stringify({
                retireOpId: id,
                phase: 'erased',
                minValidGen: unsettled.minValidGen,
                participantReaderIds: unsettled.participantReaderIds,
              }),
            );
          } catch {
            // Ignore
          }
        }
        broadcastCacheCtrlMessage({
          type: 'retire-erased',
          retireOpId: id,
          minValidGen: unsettled.minValidGen,
        });
        toWaitMap.set(id, unsettled);
        continue;
      }

      // Priority 3: Only LS phase === 'erased' beyond 512 FIFO window & meta.minValidGen >= op.minValidGen
      if (
        parsedLs &&
        parsedLs.phase === 'erased' &&
        typeof parsedLs.minValidGen === 'number' &&
        meta.minValidGen >= parsedLs.minValidGen
      ) {
        cleanIdAndAcks(id);
        continue;
      }

      // Priority 4: Uncommitted 'prepared' (not in either IDB table)
      if (parsedLs && parsedLs.phase === 'prepared') {
        const check = isPreparedRetireOpStillApplicable(parsedLs, meta, storage);
        if (!check.applicable) {
          cleanIdAndAcks(id);
        } else {
          toCommitIds.push(id);
        }
      } else if (rawLs !== null) {
        // Corrupt orphan retire-op key not in unsettled: schedule commit escalation if data exists
        toCommitIds.push(id);
      }
    }
  });
  // L3 is now 100% RELEASED!

  // Phase R-Commit: ONLY when toCommitIds.length > 0, acquire exclusive L1 -> exclusive L3 from ZERO-LOCK state!
  if (toCommitIds.length > 0) {
    await withExclusiveL1AndL3(async () => {
      for (const id of toCommitIds) {
        if (id === '__legacy_wipe_v1__') {
          const res = await executeWipeTxInExclusiveL1L3({
            retireOpId: `retire-legacy-v1-${randomHex(8)}`,
            cause: { kind: 'logout_or_401' },
            idbFactory: params.idbFactory,
            storage,
          });
          if (res.didErase && res.retireOpEntry) {
            toWaitMap.set(res.retireOpEntry.retireOpId, res.retireOpEntry);
          }
          continue;
        }

        // Re-read IDB __meta__ and localStorage key to re-verify Priorities 1-4!
        const db = await openReadonlyCacheDb(params.idbFactory);
        let meta: CacheMetaV2;
        try {
          const tx = db.transaction([RO_STORE_KEYRINGS], 'readonly');
          meta = normalizeCacheMeta(await idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
          await idbTxComplete(tx);
        } finally {
          db.close();
        }

        if (meta.settledRetireOpIds.some((s) => s.retireOpId === id)) {
          storage?.removeItem(`${LS_RETIRE_OP_PREFIX}${id}`);
          continue;
        }
        const alreadyUnsettled = meta.unsettledRetireOps.find((u) => u.retireOpId === id);
        if (alreadyUnsettled) {
          toWaitMap.set(id, alreadyUnsettled);
          continue;
        }
        const rawLs = storage?.getItem(`${LS_RETIRE_OP_PREFIX}${id}`) ?? null;
        if (!rawLs) continue;
        let parsedLs: Record<string, unknown> | null = null;
        try {
          const cand = JSON.parse(rawLs);
          if (isPlainObject(cand)) parsedLs = cand;
        } catch {
          parsedLs = null;
        }
        if (
          parsedLs &&
          parsedLs.phase === 'erased' &&
          typeof parsedLs.minValidGen === 'number' &&
          meta.minValidGen >= parsedLs.minValidGen
        ) {
          storage?.removeItem(`${LS_RETIRE_OP_PREFIX}${id}`);
          continue;
        }
        if (parsedLs && parsedLs.phase === 'prepared') {
          const check = isPreparedRetireOpStillApplicable(parsedLs, meta, storage);
          if (!check.applicable || !check.cause) {
            storage?.removeItem(`${LS_RETIRE_OP_PREFIX}${id}`);
            continue;
          }
          const res = await executeWipeTxInExclusiveL1L3({
            retireOpId: id,
            cause: check.cause,
            initialParticipantIds: check.initialParticipants,
            idbFactory: params.idbFactory,
            storage,
          });
          if (res.didErase && res.retireOpEntry) {
            try {
              storage?.setItem(
                `${LS_RETIRE_OP_PREFIX}${id}`,
                JSON.stringify({
                  ...parsedLs,
                  phase: 'erased',
                  minValidGen: res.retireOpEntry.minValidGen,
                  participantReaderIds: res.retireOpEntry.participantReaderIds,
                }),
              );
            } catch {
              // Ignore
            }
            broadcastCacheCtrlMessage({
              type: 'retire-erased',
              retireOpId: id,
              minValidGen: res.retireOpEntry.minValidGen,
            });
            toWaitMap.set(id, res.retireOpEntry);
          } else {
            storage?.removeItem(`${LS_RETIRE_OP_PREFIX}${id}`);
          }
        } else {
          // Malformed retire-op -> escalate wipe
          const res = await executeWipeTxInExclusiveL1L3({
            retireOpId: id,
            cause: { kind: 'escalation', evictOpId: id, owner: null, waitEnvText: null },
            idbFactory: params.idbFactory,
            storage,
          });
          storage?.removeItem(`${LS_RETIRE_OP_PREFIX}${id}`);
          if (res.didErase && res.retireOpEntry) {
            toWaitMap.set(res.retireOpEntry.retireOpId, res.retireOpEntry);
          }
        }
      }
    });
  }
  // L3 and L1 are now 100% RELEASED!

  // Phase R-WaitAndSettle: zero-lock wait -> standalone exclusive L3 settle!
  const settledIds: string[] = [];
  const pendingIds: string[] = [];
  for (const entry of toWaitMap.values()) {
    const ok = await waitZeroLockForRetireParticipants({
      retireOpId: entry.retireOpId,
      participantReaderIds: entry.participantReaderIds,
      storage,
      maxWaitMs: params.waitTimeoutMs,
    });
    if (ok) settledIds.push(entry.retireOpId);
    else pendingIds.push(entry.retireOpId);
  }
  if (settledIds.length > 0) {
    await settleRetireOpsInExclusiveL3({
      retireOpIds: settledIds,
      idbFactory: params.idbFactory,
      storage,
    });
  }
  if (toCommitIds.length > 0 || settledIds.length > 0) {
    await withExclusiveL3Only(async () => {
      const dbLatest = await openReadonlyCacheDb(params.idbFactory);
      try {
        const txLatest = dbLatest.transaction([RO_STORE_KEYRINGS], 'readonly');
        latestMeta = normalizeCacheMeta(
          await idbReq(txLatest.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        );
        await idbTxComplete(txLatest);
      } finally {
        dbLatest.close();
      }
    });
  }
  return { settledIds, pendingIds, latestMeta };
}

// ============================================================================
// C2.1.3 Cooperative Auth Transport (8s Web Lock) & Lockless Per-Document
// writerId + 4-Row classifyCookieAccountProbe + Step B 200/401 -> Step C +
// Cross-Document settlementId Reconciliation
// ============================================================================

let currentDocWriterId: string = randomHex(16);
let previousSelfSlotJson: string | null = null;
let currentDocActiveOpId: string | null = null;
const inProcessOriginAuthMutex = new AsyncSerialMutex();
const bfcacheListeners = new Set<(newWriterId: string) => void>();

export function getCurrentDocumentWriterId(): string {
  return currentDocWriterId;
}

export function rotateWriterIdForBfcacheRestore(): string {
  currentDocWriterId = randomHex(16);
  previousSelfSlotJson = null;
  currentDocActiveOpId = null;
  for (const listener of bfcacheListeners) {
    listener(currentDocWriterId);
  }
  return currentDocWriterId;
}

export function subscribeBfcacheWriterRotation(cb: (newWriterId: string) => void): () => void {
  bfcacheListeners.add(cb);
  return () => {
    bfcacheListeners.delete(cb);
  };
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('pageshow', (event: PageTransitionEvent) => {
    if (event.persisted) {
      rotateWriterIdForBfcacheRestore();
    }
  });
}

export interface LocklessAuthTabSlotV3 {
  schemaVersion: 3;
  writerId: string;
  opId: string;
  lamportSeq: number;
  supersedesOpIds: string[];
  intent: 'authenticated' | 'signed_out';
  phase: 'claiming' | 'in_flight' | 'completed' | 'superseded' | 'expired' | 'failed';
  issuedSessionTag: string | null;
  settlementId?: string | null;
  settledInboundCookieTag?: string | null;
  claimedAtMs: number;
  updatedAtMs: number;
}

export type ArbitratedIntentResult =
  | { status: 'uncertain_storage_failed'; winnerOpId: null }
  | { status: 'uninitialized'; winnerOpId: null }
  | { status: 'conflict_uncertain'; winnerOpId: null }
  | { status: 'pending_transition'; winnerOpId: string }
  | {
      status: 'authenticated_winner';
      winnerOpId: string;
      expectedTag: string;
    }
  | {
      status: 'signed_out';
      winnerOpId: string;
      settlementId: string;
      settledInboundCookieTag: string;
      settledAtMs: number;
    };

export function isValidAuthTabSlotV3(value: unknown): value is LocklessAuthTabSlotV3 {
  if (!isPlainObject(value) || value.schemaVersion !== 3) return false;
  if (typeof value.writerId !== 'string' || !/^[0-9a-f]{32}$/.test(value.writerId)) return false;
  if (typeof value.opId !== 'string' || value.opId.trim().length === 0) return false;
  if (typeof value.lamportSeq !== 'number' || !Number.isSafeInteger(value.lamportSeq) || value.lamportSeq < 1) {
    return false;
  }
  if (
    !Array.isArray(value.supersedesOpIds) ||
    !value.supersedesOpIds.every((id) => typeof id === 'string' && id.trim().length > 0)
  ) {
    return false;
  }
  if (value.intent !== 'authenticated' && value.intent !== 'signed_out') return false;
  if (
    value.phase !== 'claiming' &&
    value.phase !== 'in_flight' &&
    value.phase !== 'completed' &&
    value.phase !== 'superseded' &&
    value.phase !== 'expired' &&
    value.phase !== 'failed'
  ) {
    return false;
  }
  if (value.issuedSessionTag !== null && !isHex64String(value.issuedSessionTag)) return false;
  if (
    typeof value.claimedAtMs !== 'number' ||
    !Number.isFinite(value.claimedAtMs) ||
    typeof value.updatedAtMs !== 'number' ||
    !Number.isFinite(value.updatedAtMs)
  ) {
    return false;
  }
  if (value.phase === 'completed' && value.intent === 'authenticated') {
    if (!isHex64String(value.issuedSessionTag)) return false;
  }
  if (value.phase === 'completed' && value.intent === 'signed_out') {
    if (
      typeof value.settlementId !== 'string' ||
      value.settlementId !== value.opId ||
      !(value.settledInboundCookieTag === 'none' || isHex64String(value.settledInboundCookieTag))
    ) {
      return false;
    }
  }
  return true;
}

export function deriveArbitratedIntent(
  nowMs: number = Date.now(),
  storage: Storage | null = safeLocalStorage(),
  normalizedOrigin: string = normalizeOriginString(),
): ArbitratedIntentResult {
  if (!storage) {
    return { status: 'uncertain_storage_failed', winnerOpId: null };
  }
  // Independent probe write + readback + delete
  const probeKey = `agenthub.auth-arb-probe.v3:${currentDocWriterId}`;
  const probeVal = `p:${nowMs}`;
  try {
    storage.setItem(probeKey, probeVal);
    const readback = storage.getItem(probeKey);
    storage.removeItem(probeKey);
    if (readback !== probeVal) {
      return { status: 'uncertain_storage_failed', winnerOpId: null };
    }
  } catch {
    try {
      storage.removeItem(probeKey);
    } catch {
      // Ignore
    }
    return { status: 'uncertain_storage_failed', winnerOpId: null };
  }

  const slotPrefix = `${LS_AUTH_TAB_SLOT_PREFIX}${normalizeOriginString(normalizedOrigin)}:`;
  const validSlots: LocklessAuthTabSlotV3[] = [];
  let keys: string[] = [];
  try {
    for (let i = 0; i < storage.length; i += 1) {
      const k = storage.key(i);
      if (k && k.startsWith(slotPrefix)) keys.push(k);
    }
  } catch {
    return { status: 'uncertain_storage_failed', winnerOpId: null };
  }

  for (const k of keys) {
    let raw: string | null = null;
    try {
      raw = storage.getItem(k);
    } catch {
      return { status: 'uncertain_storage_failed', winnerOpId: null };
    }
    if (raw === null) continue;
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return { status: 'conflict_uncertain', winnerOpId: null };
    }
    if (!isValidAuthTabSlotV3(parsed)) {
      return { status: 'conflict_uncertain', winnerOpId: null };
    }
    validSlots.push(parsed);
  }

  if (validSlots.length === 0) {
    return { status: 'uninitialized', winnerOpId: null };
  }

  const allSupersededIds = new Set<string>(validSlots.flatMap((s) => s.supersedesOpIds));
  const frontier = validSlots.filter((s) => !allSupersededIds.has(s.opId));
  if (frontier.length === 0) {
    return { status: 'uninitialized', winnerOpId: null };
  }
  if (frontier.length > 1) {
    return { status: 'conflict_uncertain', winnerOpId: null };
  }

  const W = frontier[0]!;
  if (W.phase === 'superseded' || W.phase === 'expired' || W.phase === 'failed') {
    return { status: 'conflict_uncertain', winnerOpId: null };
  }
  if (W.phase !== 'completed' && nowMs - W.claimedAtMs >= LOCKLESS_SLOT_EXPIRY_MS) {
    return { status: 'conflict_uncertain', winnerOpId: null };
  }
  if (W.phase === 'completed' && W.intent === 'signed_out') {
    return {
      status: 'signed_out',
      winnerOpId: W.opId,
      settlementId: W.settlementId!,
      settledInboundCookieTag: W.settledInboundCookieTag!,
      settledAtMs: W.updatedAtMs,
    };
  }
  if (W.phase === 'claiming' || W.phase === 'in_flight') {
    return { status: 'pending_transition', winnerOpId: W.opId };
  }
  if (W.phase === 'completed' && W.intent === 'authenticated' && isHex64String(W.issuedSessionTag)) {
    return {
      status: 'authenticated_winner',
      winnerOpId: W.opId,
      expectedTag: W.issuedSessionTag,
    };
  }
  return { status: 'conflict_uncertain', winnerOpId: null };
}

let cachedIdbSignedOutWitness: DurableSignedOutWitnessV2 | null = null;

export function setCachedIdbSignedOutWitness(w: DurableSignedOutWitnessV2 | null): void {
  cachedIdbSignedOutWitness = w;
}

function parseValidCompleteWitness(raw: unknown): {
  settlementId: string;
  settledInboundCookieTag: string;
} | null {
  let obj: unknown = raw;
  if (typeof raw === 'string') {
    try {
      obj = JSON.parse(raw);
    } catch {
      return null;
    }
  }
  if (!isPlainObject(obj)) return null;
  if (
    obj.state === 'complete' &&
    typeof obj.settlementId === 'string' &&
    obj.settlementId.length > 0 &&
    (obj.settledInboundCookieTag === 'none' || isHex64String(obj.settledInboundCookieTag))
  ) {
    return {
      settlementId: obj.settlementId,
      settledInboundCookieTag: obj.settledInboundCookieTag,
    };
  }
  return null;
}

export function getSharedSignedOutSettlement(
  nowMs: number = Date.now(),
  storage: Storage | null = safeLocalStorage(),
  normalizedOrigin: string = normalizeOriginString(),
): { settlementId: string; settledInboundCookieTag: string } | null {
  const arb = deriveArbitratedIntent(nowMs, storage, normalizedOrigin);
  if (arb.status === 'signed_out') {
    return {
      settlementId: arb.settlementId,
      settledInboundCookieTag: arb.settledInboundCookieTag,
    };
  }
  if (arb.status === 'uninitialized') {
    let rawLsWitness: string | null = null;
    try {
      rawLsWitness = storage?.getItem(LS_LOCAL_SIGN_OUT_V2) ?? null;
    } catch {
      rawLsWitness = null;
    }
    const fromLs = parseValidCompleteWitness(rawLsWitness);
    if (fromLs) return fromLs;
    const fromIdb = parseValidCompleteWitness(cachedIdbSignedOutWitness);
    if (fromIdb) return fromIdb;
  }
  return null;
}

export function peekCurrentSignedOutSettlementId(
  nowMs: number = Date.now(),
  storage: Storage | null = safeLocalStorage(),
  normalizedOrigin: string = normalizeOriginString(),
): string | null {
  if (!storage && !cachedIdbSignedOutWitness) return null;
  let hasAnyCandidate = Boolean(cachedIdbSignedOutWitness);
  if (!hasAnyCandidate && storage) {
    try {
      if (storage.getItem(LS_LOCAL_SIGN_OUT_V2)) {
        hasAnyCandidate = true;
      } else {
        const prefix = `${LS_AUTH_TAB_SLOT_PREFIX}${normalizeOriginString(normalizedOrigin)}:`;
        for (let i = 0; i < storage.length; i += 1) {
          const k = storage.key(i);
          if (k && k.startsWith(prefix)) {
            hasAnyCandidate = true;
            break;
          }
        }
      }
    } catch {
      return null;
    }
  }
  if (!hasAnyCandidate) return null;
  return getSharedSignedOutSettlement(nowMs, storage, normalizedOrigin)?.settlementId ?? null;
}

export function parseAuthProvenanceHeaders(
  res: { status: number; headers: { get(name: string): string | null } } | null | undefined,
  dispatchSettlementId: string | null = null,
  dispatchContext: RequestDispatchCapture | null = null,
): AuthProvenanceEcho {
  if (!res || typeof res.status !== 'number' || !res.headers) {
    return {
      status: res?.status ?? 0,
      credentialSelected: 'unknown',
      authenticatedActorMode: 'unknown',
      inboundCookieTag: 'unknown',
      headersValid: false,
      dispatchSettlementId,
      dispatchContext,
    };
  }
  const rawSel = res.headers.get('X-AgentHub-Credential-Selected');
  const rawMode = res.headers.get('X-AgentHub-Authenticated-Actor-Mode');
  const rawTag = res.headers.get('X-AgentHub-Inbound-Cookie-Tag');

  const selValid = rawSel === 'bearer' || rawSel === 'cookie' || rawSel === 'none';
  const modeValid =
    rawMode === 'cookie' ||
    rawMode === 'pat' ||
    rawMode === 'worker' ||
    rawMode === 'unauthenticated';
  const tagValid = rawTag === 'none' || isHex64String(rawTag);

  const coherent =
    selValid &&
    modeValid &&
    tagValid &&
    !(rawSel === 'none' && rawTag !== 'none') &&
    !(rawSel === 'cookie' && !isHex64String(rawTag)) &&
    !(rawMode === 'cookie' && (rawSel !== 'cookie' || !isHex64String(rawTag))) &&
    !((rawMode === 'pat' || rawMode === 'worker') && rawSel !== 'bearer');

  if (!coherent) {
    return {
      status: res.status,
      credentialSelected: selValid ? (rawSel as CredentialSelectedHeader) : 'unknown',
      authenticatedActorMode: modeValid ? (rawMode as AuthenticatedActorModeHeader) : 'unknown',
      inboundCookieTag: tagValid ? (rawTag as string) : 'unknown',
      headersValid: false,
      dispatchSettlementId,
      dispatchContext,
    };
  }

  return {
    status: res.status,
    credentialSelected: rawSel as CredentialSelectedHeader,
    authenticatedActorMode: rawMode as AuthenticatedActorModeHeader,
    inboundCookieTag: rawTag as string,
    headersValid: true,
    dispatchSettlementId,
    dispatchContext,
  };
}

export type CookieAccountProbeClassification =
  | { kind: 'PROVED_SIGNED_OUT'; settledInboundCookieTag: string }
  | { kind: 'PROVED_ACTIVE_COOKIE'; activeCookieTag: string; csrfToken: string }
  | { kind: 'UNPROVED' };

export function classifyCookieAccountProbe(
  res: { status: number; headers: { get(name: string): string | null } } | null | undefined,
  body: unknown,
): CookieAccountProbeClassification {
  if (!res || typeof res.status !== 'number' || !res.headers) {
    return { kind: 'UNPROVED' };
  }
  const sel = res.headers.get('X-AgentHub-Credential-Selected');
  const mode = res.headers.get('X-AgentHub-Authenticated-Actor-Mode');
  const inTag = res.headers.get('X-AgentHub-Inbound-Cookie-Tag');

  if (
    (sel !== 'bearer' && sel !== 'cookie' && sel !== 'none') ||
    (mode !== 'cookie' && mode !== 'pat' && mode !== 'worker' && mode !== 'unauthenticated') ||
    !(inTag === 'none' || isHex64String(inTag))
  ) {
    return { kind: 'UNPROVED' };
  }

  const detailCode =
    isPlainObject(body) && isPlainObject(body.detail) ? body.detail.code : undefined;

  // Row 1: PROVED_SIGNED_OUT (empty jar)
  if (
    res.status === 401 &&
    detailCode === 'AUTH_REQUIRED' &&
    sel === 'none' &&
    mode === 'unauthenticated' &&
    inTag === 'none'
  ) {
    return { kind: 'PROVED_SIGNED_OUT', settledInboundCookieTag: 'none' };
  }

  // Row 2: PROVED_SIGNED_OUT (revoked/expired cookie still in jar)
  if (
    res.status === 401 &&
    detailCode === 'AUTH_REQUIRED' &&
    sel === 'cookie' &&
    mode === 'unauthenticated' &&
    isHex64String(inTag)
  ) {
    return { kind: 'PROVED_SIGNED_OUT', settledInboundCookieTag: inTag };
  }

  // Row 3: PROVED_ACTIVE_COOKIE (valid active session cookie)
  if (
    res.status === 200 &&
    sel === 'cookie' &&
    mode === 'cookie' &&
    isHex64String(inTag) &&
    isPlainObject(body) &&
    body.session_tag === inTag &&
    typeof body.csrf_token === 'string' &&
    body.csrf_token.length > 0
  ) {
    return {
      kind: 'PROVED_ACTIVE_COOKIE',
      activeCookieTag: inTag,
      csrfToken: body.csrf_token,
    };
  }

  // Row 4: Exact complement -> UNPROVED
  return { kind: 'UNPROVED' };
}

export async function probeCookieAccountIdentity(
  fetcher: typeof fetch = globalThis.fetch,
): Promise<CookieAccountProbeClassification> {
  try {
    // Bare request: NO Authorization Bearer, NO X-AgentHub-Space, NO X-Space-Id, NO ?space_id!
    const res = await fetcher('/api/auth/me', {
      method: 'GET',
      credentials: 'include',
      cache: 'no-store',
      headers: {},
    });
    let body: unknown = null;
    try {
      body = await res.json();
    } catch {
      return { kind: 'UNPROVED' };
    }
    return classifyCookieAccountProbe(res, body);
  } catch {
    return { kind: 'UNPROVED' };
  }
}

export async function writeDurableSignOutWitnesses(
  witness: DurableSignedOutWitnessV2,
  options: {
    storage?: Storage | null;
    sessionStore?: Storage | null;
    idbFactory?: IDBFactory;
  } = {},
): Promise<void> {
  const ls = options.storage ?? safeLocalStorage();
  const ss = options.sessionStore ?? safeSessionStorage();
  setCachedIdbSignedOutWitness(witness);
  let anySucceeded = false;

  try {
    if (ss) {
      ss.setItem(SS_LOCAL_SIGN_OUT_V1, witness.state);
      ss.setItem('agenthub.signed-out.v1', witness.state);
      anySucceeded = true;
    }
  } catch {
    // Ignore
  }

  try {
    if (ls) {
      ls.setItem(LS_LOCAL_SIGN_OUT_V2, JSON.stringify(witness));
      anySucceeded = true;
    }
  } catch {
    // Ignore
  }

  try {
    const db = await openReadonlyCacheDb(options.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readwrite');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const meta = normalizeCacheMeta(await idbReq(krStore.get(RO_KEY_META)));
      meta.durableSignedOutState = witness;
      krStore.put(meta, RO_KEY_META);
      await idbTxComplete(tx);
      anySucceeded = true;
    } finally {
      db.close();
    }
  } catch {
    // Ignore
  }

  if (!anySucceeded && typeof window !== 'undefined' && window.history?.replaceState) {
    try {
      const url = new URL(window.location.href);
      url.searchParams.set('signed_out', '1');
      if (witness.state === 'failed') url.searchParams.set('server_revoke', 'failed');
      window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
    } catch {
      // Ignore
    }
  }
}

export async function clearAllSignOutWitnesses(options: {
  storage?: Storage | null;
  sessionStore?: Storage | null;
  idbFactory?: IDBFactory;
} = {}): Promise<void> {
  const ls = options.storage ?? safeLocalStorage();
  const ss = options.sessionStore ?? safeSessionStorage();
  setCachedIdbSignedOutWitness(null);
  try {
    ss?.removeItem(SS_LOCAL_SIGN_OUT_V1);
    ss?.removeItem('agenthub.signed-out.v1');
  } catch {
    // Ignore
  }
  try {
    ls?.removeItem(LS_LOCAL_SIGN_OUT_V2);
  } catch {
    // Ignore
  }
  try {
    const db = await openReadonlyCacheDb(options.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readwrite');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const meta = normalizeCacheMeta(await idbReq(krStore.get(RO_KEY_META)));
      if (meta.durableSignedOutState !== null) {
        meta.durableSignedOutState = null;
        krStore.put(meta, RO_KEY_META);
      }
      await idbTxComplete(tx);
    } finally {
      db.close();
    }
  } catch {
    // Ignore
  }
}

export async function readAnySurvivingSignOutWitness(options: {
  storage?: Storage | null;
  sessionStore?: Storage | null;
  idbFactory?: IDBFactory;
} = {}): Promise<DurableSignedOutWitnessV2 | null> {
  if (typeof window !== 'undefined') {
    const q = new URLSearchParams(window.location.search);
    if (q.get('signed_out') === '1') {
      const state = q.get('server_revoke') === 'failed' ? 'failed' : 'complete';
      return {
        state,
        settlementId: null,
        settledInboundCookieTag: null,
        updatedAtMs: Date.now(),
      };
    }
  }
  const ss = options.sessionStore ?? safeSessionStorage();
  const ls = options.storage ?? safeLocalStorage();

  try {
    const rawV2 = ls?.getItem(LS_LOCAL_SIGN_OUT_V2);
    if (rawV2) {
      const parsed = JSON.parse(rawV2) as unknown;
      if (
        isPlainObject(parsed) &&
        (parsed.state === 'pending' || parsed.state === 'failed' || parsed.state === 'complete')
      ) {
        const w: DurableSignedOutWitnessV2 = {
          state: parsed.state,
          settlementId: typeof parsed.settlementId === 'string' ? parsed.settlementId : null,
          settledInboundCookieTag:
            typeof parsed.settledInboundCookieTag === 'string'
              ? parsed.settledInboundCookieTag
              : null,
          updatedAtMs: typeof parsed.updatedAtMs === 'number' ? parsed.updatedAtMs : Date.now(),
          ...(typeof parsed.settledAtMs === 'number' ? { settledAtMs: parsed.settledAtMs } : {}),
        };
        setCachedIdbSignedOutWitness(w);
        return w;
      }
    }
  } catch {
    // Ignore
  }

  try {
    const rawV1 = ss?.getItem(SS_LOCAL_SIGN_OUT_V1) ?? ss?.getItem('agenthub.signed-out.v1');
    if (rawV1 === 'pending' || rawV1 === 'failed' || rawV1 === 'complete') {
      return {
        state: rawV1,
        settlementId: null,
        settledInboundCookieTag: null,
        updatedAtMs: Date.now(),
      };
    }
  } catch {
    // Ignore
  }

  try {
    const db = await openReadonlyCacheDb(options.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readonly');
      const meta = normalizeCacheMeta(await idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
      await idbTxComplete(tx);
      if (meta.durableSignedOutState) {
        setCachedIdbSignedOutWitness(meta.durableSignedOutState);
        return meta.durableSignedOutState;
      }
    } finally {
      db.close();
    }
  } catch {
    // Ignore
  }
  return null;
}

function readAllReadableSlotsForOrigin(
  storage: Storage,
  normalizedOrigin: string,
): LocklessAuthTabSlotV3[] {
  const prefix = `${LS_AUTH_TAB_SLOT_PREFIX}${normalizeOriginString(normalizedOrigin)}:`;
  const slots: LocklessAuthTabSlotV3[] = [];
  for (let i = 0; i < storage.length; i += 1) {
    const k = storage.key(i);
    if (!k || !k.startsWith(prefix)) continue;
    const raw = storage.getItem(k);
    if (!raw) continue;
    try {
      const parsed = JSON.parse(raw);
      if (isValidAuthTabSlotV3(parsed)) slots.push(parsed);
    } catch {
      // Ignore malformed peer slot when building supersedesOpIds
    }
  }
  return slots;
}

export async function runCompensatingSignOutSettlement(params: {
  slotOpId?: string;
  normalizedOrigin?: string;
  storage?: Storage | null;
  sessionStore?: Storage | null;
  idbFactory?: IDBFactory;
  fetcher?: typeof fetch;
  onHideProtectedShell?: () => void;
}): Promise<{
  outcome: 'settled_signed_out' | 'uncertain_sign_out_settlement_failed';
  settlementId: string | null;
  settledInboundCookieTag: string | null;
  attemptsUsed: number;
}> {
  const storage = params.storage ?? safeLocalStorage();
  const fetcher = params.fetcher ?? globalThis.fetch;
  const origin = normalizeOriginString(params.normalizedOrigin);
  const writerId = currentDocWriterId;
  const ownSlotKey = `${LS_AUTH_TAB_SLOT_PREFIX}${origin}:${writerId}`;

  params.onHideProtectedShell?.();

  return inProcessOriginAuthMutex.runExclusive(async () => {
    const nowStart = Date.now();
    const opId = params.slotOpId ?? `signout-${randomHex(12)}`;
    currentDocActiveOpId = opId;

    let lamportSeq = 1;
    let supersedesOpIds: string[] = [];
    if (storage) {
      try {
        const existingSelf = storage.getItem(ownSlotKey);
        if (existingSelf !== null) previousSelfSlotJson = existingSelf;
        const readable = readAllReadableSlotsForOrigin(storage, origin);
        lamportSeq = Math.max(0, ...readable.map((s) => s.lamportSeq)) + 1;
        supersedesOpIds = dedupStrings(
          readable.flatMap((s) => [s.opId, ...s.supersedesOpIds]).filter((id) => id !== opId),
        );
        const claimingSlot: LocklessAuthTabSlotV3 = {
          schemaVersion: 3,
          writerId,
          opId,
          lamportSeq,
          supersedesOpIds,
          intent: 'signed_out',
          phase: 'in_flight',
          issuedSessionTag: null,
          settlementId: null,
          settledInboundCookieTag: null,
          claimedAtMs: nowStart,
          updatedAtMs: nowStart,
        };
        storage.setItem(ownSlotKey, JSON.stringify(claimingSlot));
        metricsState.locklessSlotWrites += 1;
      } catch {
        // Witness fallback still runs
      }
    }

    await writeDurableSignOutWitnesses(
      {
        state: 'pending',
        settlementId: null,
        settledInboundCookieTag: null,
        updatedAtMs: nowStart,
      },
      { storage, sessionStore: params.sessionStore, idbFactory: params.idbFactory },
    );

    const finalizeProvedSignOut = async (settledInboundCookieTag: string) => {
      const settledAtMs = Date.now();
      if (storage && writerId === currentDocWriterId && currentDocActiveOpId === opId) {
        try {
          const completedSlot: LocklessAuthTabSlotV3 = {
            schemaVersion: 3,
            writerId,
            opId,
            lamportSeq,
            supersedesOpIds,
            intent: 'signed_out',
            phase: 'completed',
            issuedSessionTag: null,
            settlementId: opId,
            settledInboundCookieTag,
            claimedAtMs: nowStart,
            updatedAtMs: settledAtMs,
          };
          const jsonStr = JSON.stringify(completedSlot);
          storage.setItem(ownSlotKey, jsonStr);
          previousSelfSlotJson = jsonStr;
          metricsState.locklessSlotWrites += 1;
        } catch {
          // Witness fallback still records
        }
      }
      await writeDurableSignOutWitnesses(
        {
          state: 'complete',
          settlementId: opId,
          settledInboundCookieTag,
          updatedAtMs: settledAtMs,
          settledAtMs,
        },
        { storage, sessionStore: params.sessionStore, idbFactory: params.idbFactory },
      );
      broadcastCacheCtrlMessage({
        type: 'sign-out-settled',
        settlementId: opId,
        settledInboundCookieTag,
      });
    };

    for (let attempt = 1; attempt <= 3; attempt += 1) {
      // Step A: Bare account probe
      metricsState.locklessExtraProbes += 1;
      const stepA = await probeCookieAccountIdentity(fetcher);
      if (stepA.kind === 'PROVED_SIGNED_OUT') {
        await finalizeProvedSignOut(stepA.settledInboundCookieTag);
        return {
          outcome: 'settled_signed_out',
          settlementId: opId,
          settledInboundCookieTag: stepA.settledInboundCookieTag,
          attemptsUsed: attempt,
        };
      }
      if (stepA.kind === 'UNPROVED') {
        continue;
      }

      // Step B: Paired POST /api/auth/logout with X-CSRF-Token ONLY (no Authorization, no X-AgentHub-Space)
      let stepBStatus: number | null = null;
      try {
        metricsState.locklessLogoutCalls += 1;
        const logoutRes = await fetcher('/api/auth/logout', {
          method: 'POST',
          credentials: 'include',
          cache: 'no-store',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': stepA.csrfToken,
          },
          body: '{}',
        });
        stepBStatus = logoutRes.status;
      } catch {
        stepBStatus = null;
      }

      // Bounded Step B transition: HTTP 200 OR HTTP 401 -> proceed immediately to Step C!
      // All other outcomes (403, other 4xx, 5xx, network/timeout) -> keep pending witness & retry next round!
      if (stepBStatus !== 200 && stepBStatus !== 401) {
        continue;
      }

      // Step C: Fresh bare probe decides settlement!
      metricsState.locklessExtraProbes += 1;
      const stepC = await probeCookieAccountIdentity(fetcher);
      if (stepC.kind === 'PROVED_SIGNED_OUT') {
        await finalizeProvedSignOut(stepC.settledInboundCookieTag);
        return {
          outcome: 'settled_signed_out',
          settlementId: opId,
          settledInboundCookieTag: stepC.settledInboundCookieTag,
          attemptsUsed: attempt,
        };
      }
    }

    // 3 rounds exhausted without PROVED_SIGNED_OUT -> irreversible 'failed'
    const failedAt = Date.now();
    if (storage && writerId === currentDocWriterId && currentDocActiveOpId === opId) {
      try {
        const failedSlot: LocklessAuthTabSlotV3 = {
          schemaVersion: 3,
          writerId,
          opId,
          lamportSeq,
          supersedesOpIds,
          intent: 'signed_out',
          phase: 'failed',
          issuedSessionTag: null,
          settlementId: null,
          settledInboundCookieTag: null,
          claimedAtMs: nowStart,
          updatedAtMs: failedAt,
        };
        storage.setItem(ownSlotKey, JSON.stringify(failedSlot));
        metricsState.locklessSlotWrites += 1;
      } catch {
        // Ignore
      }
    }
    await writeDurableSignOutWitnesses(
      {
        state: 'failed',
        settlementId: null,
        settledInboundCookieTag: null,
        updatedAtMs: failedAt,
      },
      { storage, sessionStore: params.sessionStore, idbFactory: params.idbFactory },
    );
    return {
      outcome: 'uncertain_sign_out_settlement_failed',
      settlementId: null,
      settledInboundCookieTag: null,
      attemptsUsed: 3,
    };
  });
}

export async function runLocklessAuthenticatedClaimFlow<T>(params: {
  normalizedOrigin?: string;
  storage?: Storage | null;
  sessionStore?: Storage | null;
  idbFactory?: IDBFactory;
  fetcher?: typeof fetch;
  nowFn?: () => number;
  onHideProtectedShell?: () => void;
  sendAuthMutation: () => Promise<{ result: T; issuedSessionTag: string }>;
}): Promise<
  | { ok: true; opId: string; result: T; issuedSessionTag: string }
  | { ok: false; reason: 'f1_write_failed' | 'f2_readback_failed' | 'superseded_or_rotated' | 'expired' }
> {
  const storage = params.storage ?? safeLocalStorage();
  const origin = normalizeOriginString(params.normalizedOrigin);
  const nowFn = params.nowFn ?? Date.now;

  return inProcessOriginAuthMutex.runExclusive(async () => {
    const capturedWriterId = currentDocWriterId;
    const ownSlotKey = `${LS_AUTH_TAB_SLOT_PREFIX}${origin}:${capturedWriterId}`;
    const newOpId = `auth-${randomHex(12)}`;

    if (!storage) {
      params.onHideProtectedShell?.();
      return { ok: false, reason: 'f1_write_failed' };
    }

    // Capture previousSelfSlotJson BEFORE writing claiming slot!
    let savedPrevSelf: string | null = previousSelfSlotJson;
    try {
      const curSelf = storage.getItem(ownSlotKey);
      if (curSelf !== null) savedPrevSelf = curSelf;
    } catch {
      params.onHideProtectedShell?.();
      return { ok: false, reason: 'f1_write_failed' };
    }

    let readableSlots: LocklessAuthTabSlotV3[] = [];
    try {
      readableSlots = readAllReadableSlotsForOrigin(storage, origin);
    } catch {
      params.onHideProtectedShell?.();
      return { ok: false, reason: 'f1_write_failed' };
    }

    const lamportSeq = Math.max(0, ...readableSlots.map((s) => s.lamportSeq)) + 1;
    const supersedesOpIds = dedupStrings(
      readableSlots.flatMap((s) => [s.opId, ...s.supersedesOpIds]).filter((id) => id !== newOpId),
    );
    const claimedAtMs = nowFn();
    const claimingSlot: LocklessAuthTabSlotV3 = {
      schemaVersion: 3,
      writerId: capturedWriterId,
      opId: newOpId,
      lamportSeq,
      supersedesOpIds,
      intent: 'authenticated',
      phase: 'claiming',
      issuedSessionTag: null,
      claimedAtMs,
      updatedAtMs: claimedAtMs,
    };
    const claimingJson = JSON.stringify(claimingSlot);

    // Cutpoint F1: setItem throws -> 0 mutation to localStorage, peer B uninterrupted!
    try {
      storage.setItem(ownSlotKey, claimingJson);
      metricsState.locklessSlotWrites += 1;
    } catch {
      params.onHideProtectedShell?.();
      return { ok: false, reason: 'f1_write_failed' };
    }

    // Cutpoint F2: immediate getItem readback throws -> single-writer rollback on ownSlotKey ONLY!
    try {
      const readback = storage.getItem(ownSlotKey);
      if (readback !== claimingJson) {
        throw new Error('Slot readback mismatch');
      }
    } catch {
      params.onHideProtectedShell?.();
      try {
        if (savedPrevSelf !== null) {
          storage.setItem(ownSlotKey, savedPrevSelf);
        } else {
          storage.removeItem(ownSlotKey);
        }
      } catch {
        // F2b: rollback itself failed; peer will expire slot at >= 30_000ms
      }
      return { ok: false, reason: 'f2_readback_failed' };
    }

    currentDocActiveOpId = newOpId;

    // Transition to in_flight
    try {
      const inFlightSlot: LocklessAuthTabSlotV3 = {
        ...claimingSlot,
        phase: 'in_flight',
        updatedAtMs: nowFn(),
      };
      storage.setItem(ownSlotKey, JSON.stringify(inFlightSlot));
      metricsState.locklessSlotWrites += 1;
    } catch {
      // Keep claiming slot
    }

    const { result, issuedSessionTag } = await params.sendAuthMutation();

    // Late callback single-writer guard: writerId === currentDocWriterId && opId === currentDocActiveOpId && curSlot?.opId === opId!
    let curSlotParsed: LocklessAuthTabSlotV3 | null = null;
    try {
      const curRaw = storage.getItem(ownSlotKey);
      if (curRaw) {
        const p = JSON.parse(curRaw);
        if (isValidAuthTabSlotV3(p)) curSlotParsed = p;
      }
    } catch {
      curSlotParsed = null;
    }

    if (
      capturedWriterId !== currentDocWriterId ||
      newOpId !== currentDocActiveOpId ||
      !curSlotParsed ||
      curSlotParsed.opId !== newOpId
    ) {
      // Zero slot writes! Peer & newer self slot 100% preserved!
      return { ok: false, reason: 'superseded_or_rotated' };
    }

    const doneMs = nowFn();
    if (doneMs - claimedAtMs >= LOCKLESS_SLOT_EXPIRY_MS) {
      const expiredSlot: LocklessAuthTabSlotV3 = {
        ...claimingSlot,
        phase: 'expired',
        issuedSessionTag: null,
        updatedAtMs: doneMs,
      };
      try {
        storage.setItem(ownSlotKey, JSON.stringify(expiredSlot));
        metricsState.locklessSlotWrites += 1;
      } catch {
        // Ignore
      }
      params.onHideProtectedShell?.();
      await runCompensatingSignOutSettlement({
        normalizedOrigin: origin,
        storage,
        sessionStore: params.sessionStore,
        idbFactory: params.idbFactory,
        fetcher: params.fetcher,
        onHideProtectedShell: params.onHideProtectedShell,
      });
      return { ok: false, reason: 'expired' };
    }

    const completedSlot: LocklessAuthTabSlotV3 = {
      ...claimingSlot,
      phase: 'completed',
      issuedSessionTag,
      updatedAtMs: doneMs,
    };
    const completedJson = JSON.stringify(completedSlot);
    storage.setItem(ownSlotKey, completedJson);
    previousSelfSlotJson = completedJson;
    metricsState.locklessSlotWrites += 1;
    await clearAllSignOutWitnesses({
      storage,
      sessionStore: params.sessionStore,
      idbFactory: params.idbFactory,
    });
    return { ok: true, opId: newOpId, result, issuedSessionTag };
  });
}

export async function reconcileCrossDocumentSignedOutObservation(params: {
  dispatchSettlementId: string | null;
  provenance: AuthProvenanceEcho | null;
  nowMs?: number;
  normalizedOrigin?: string;
  storage?: Storage | null;
  sessionStore?: Storage | null;
  idbFactory?: IDBFactory;
  fetcher?: typeof fetch;
  onHideProtectedShell?: () => void;
}): Promise<
  | { action: 'not_signed_out' }
  | { action: 'silent_steady_state' }
  | { action: 'refreshed_tag_silent'; settledInboundCookieTag: string }
  | { action: 'compensated_active_cookie'; settlementOutcome: string }
  | { action: 'failed_unproved' }
> {
  const storage = params.storage ?? safeLocalStorage();
  const origin = normalizeOriginString(params.normalizedOrigin);
  const nowMs = params.nowMs ?? Date.now();
  const cur = getSharedSignedOutSettlement(nowMs, storage, origin);
  if (!cur) return { action: 'not_signed_out' };

  const prov = params.provenance;
  const sel = prov?.credentialSelected ?? 'unknown';
  const mode = prov?.authenticatedActorMode ?? 'unknown';
  const inTag = prov?.inboundCookieTag ?? 'unknown';

  // Case (b): Same settlementId + matching rejected/empty/bearer observation -> 100% silent 0/0/0 steady state!
  if (params.dispatchSettlementId !== null && params.dispatchSettlementId === cur.settlementId) {
    const isSilentMatch =
      sel === 'bearer' ||
      (sel === 'none' &&
        mode === 'unauthenticated' &&
        inTag === 'none' &&
        cur.settledInboundCookieTag === 'none') ||
      (sel === 'cookie' &&
        mode === 'unauthenticated' &&
        isHex64String(inTag) &&
        inTag === cur.settledInboundCookieTag);
    if (isSilentMatch) {
      return { action: 'silent_steady_state' };
    }
  }

  // Case (a): Unknown/changed settlementId OR non-Bearer anomalous observation -> 1 fresh probe inside mutex!
  params.onHideProtectedShell?.();
  const fetcher = params.fetcher ?? globalThis.fetch;

  return inProcessOriginAuthMutex.runExclusive(async () => {
    metricsState.locklessExtraProbes += 1;
    const probe = await probeCookieAccountIdentity(fetcher);
    if (probe.kind === 'PROVED_SIGNED_OUT') {
      if (probe.settledInboundCookieTag !== cur.settledInboundCookieTag) {
        const updatedAt = Date.now();
        // Single refresh of settledInboundCookieTag, 0 logout!
        if (storage) {
          const ownKey = `${LS_AUTH_TAB_SLOT_PREFIX}${origin}:${currentDocWriterId}`;
          const curRaw = storage.getItem(ownKey);
          if (curRaw) {
            try {
              const p = JSON.parse(curRaw);
              if (isValidAuthTabSlotV3(p) && p.settlementId === cur.settlementId) {
                storage.setItem(
                  ownKey,
                  JSON.stringify({
                    ...p,
                    settledInboundCookieTag: probe.settledInboundCookieTag,
                    updatedAtMs: updatedAt,
                  }),
                );
                metricsState.locklessSlotWrites += 1;
              }
            } catch {
              // Ignore
            }
          }
        }
        await writeDurableSignOutWitnesses(
          {
            state: 'complete',
            settlementId: cur.settlementId,
            settledInboundCookieTag: probe.settledInboundCookieTag,
            updatedAtMs: updatedAt,
            settledAtMs: updatedAt,
          },
          { storage, sessionStore: params.sessionStore, idbFactory: params.idbFactory },
        );
      }
      return {
        action: 'refreshed_tag_silent',
        settledInboundCookieTag: probe.settledInboundCookieTag,
      };
    }

    // Active cookie or UNPROVED -> run 1..3 compensating sign-out rounds!
    const settled = await runCompensatingSignOutSettlementInternalAfterFirstProbe({
      firstProbe: probe,
      normalizedOrigin: origin,
      storage,
      sessionStore: params.sessionStore,
      idbFactory: params.idbFactory,
      fetcher,
      onHideProtectedShell: params.onHideProtectedShell,
    });
    if (settled.outcome === 'settled_signed_out') {
      return { action: 'compensated_active_cookie', settlementOutcome: settled.outcome };
    }
    return { action: 'failed_unproved' };
  });
}

async function runCompensatingSignOutSettlementInternalAfterFirstProbe(params: {
  firstProbe: CookieAccountProbeClassification;
  normalizedOrigin: string;
  storage: Storage | null;
  sessionStore?: Storage | null;
  idbFactory?: IDBFactory;
  fetcher: typeof fetch;
  onHideProtectedShell?: () => void;
}): Promise<{
  outcome: 'settled_signed_out' | 'uncertain_sign_out_settlement_failed';
  settlementId: string | null;
  settledInboundCookieTag: string | null;
}> {
  const { storage, normalizedOrigin: origin, fetcher } = params;
  const writerId = currentDocWriterId;
  const ownSlotKey = `${LS_AUTH_TAB_SLOT_PREFIX}${origin}:${writerId}`;
  const opId = `signout-reconcile-${randomHex(12)}`;
  const nowStart = Date.now();
  currentDocActiveOpId = opId;

  let lamportSeq = 1;
  let supersedesOpIds: string[] = [];
  if (storage) {
    try {
      const readable = readAllReadableSlotsForOrigin(storage, origin);
      lamportSeq = Math.max(0, ...readable.map((s) => s.lamportSeq)) + 1;
      supersedesOpIds = dedupStrings(
        readable.flatMap((s) => [s.opId, ...s.supersedesOpIds]).filter((id) => id !== opId),
      );
      storage.setItem(
        ownSlotKey,
        JSON.stringify({
          schemaVersion: 3,
          writerId,
          opId,
          lamportSeq,
          supersedesOpIds,
          intent: 'signed_out',
          phase: 'in_flight',
          issuedSessionTag: null,
          settlementId: null,
          settledInboundCookieTag: null,
          claimedAtMs: nowStart,
          updatedAtMs: nowStart,
        } satisfies LocklessAuthTabSlotV3),
      );
      metricsState.locklessSlotWrites += 1;
    } catch {
      // Ignore
    }
  }

  await writeDurableSignOutWitnesses(
    { state: 'pending', settlementId: null, settledInboundCookieTag: null, updatedAtMs: nowStart },
    { storage, sessionStore: params.sessionStore, idbFactory: params.idbFactory },
  );

  for (let attempt = 1; attempt <= 3; attempt += 1) {
    const stepA =
      attempt === 1
        ? params.firstProbe
        : ((metricsState.locklessExtraProbes += 1), await probeCookieAccountIdentity(fetcher));
    if (stepA.kind === 'PROVED_SIGNED_OUT') {
      const settledAt = Date.now();
      if (storage) {
        try {
          storage.setItem(
            ownSlotKey,
            JSON.stringify({
              schemaVersion: 3,
              writerId,
              opId,
              lamportSeq,
              supersedesOpIds,
              intent: 'signed_out',
              phase: 'completed',
              issuedSessionTag: null,
              settlementId: opId,
              settledInboundCookieTag: stepA.settledInboundCookieTag,
              claimedAtMs: nowStart,
              updatedAtMs: settledAt,
            } satisfies LocklessAuthTabSlotV3),
          );
          metricsState.locklessSlotWrites += 1;
        } catch {
          // Ignore
        }
      }
      await writeDurableSignOutWitnesses(
        {
          state: 'complete',
          settlementId: opId,
          settledInboundCookieTag: stepA.settledInboundCookieTag,
          updatedAtMs: settledAt,
          settledAtMs: settledAt,
        },
        { storage, sessionStore: params.sessionStore, idbFactory: params.idbFactory },
      );
      return {
        outcome: 'settled_signed_out',
        settlementId: opId,
        settledInboundCookieTag: stepA.settledInboundCookieTag,
      };
    }
    if (stepA.kind === 'UNPROVED') {
      continue;
    }

    let stepBStatus: number | null = null;
    try {
      metricsState.locklessLogoutCalls += 1;
      const logoutRes = await fetcher('/api/auth/logout', {
        method: 'POST',
        credentials: 'include',
        cache: 'no-store',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': stepA.csrfToken,
        },
        body: '{}',
      });
      stepBStatus = logoutRes.status;
    } catch {
      stepBStatus = null;
    }
    if (stepBStatus !== 200 && stepBStatus !== 401) continue;

    metricsState.locklessExtraProbes += 1;
    const stepC = await probeCookieAccountIdentity(fetcher);
    if (stepC.kind === 'PROVED_SIGNED_OUT') {
      const settledAt = Date.now();
      if (storage) {
        try {
          storage.setItem(
            ownSlotKey,
            JSON.stringify({
              schemaVersion: 3,
              writerId,
              opId,
              lamportSeq,
              supersedesOpIds,
              intent: 'signed_out',
              phase: 'completed',
              issuedSessionTag: null,
              settlementId: opId,
              settledInboundCookieTag: stepC.settledInboundCookieTag,
              claimedAtMs: nowStart,
              updatedAtMs: settledAt,
            } satisfies LocklessAuthTabSlotV3),
          );
          metricsState.locklessSlotWrites += 1;
        } catch {
          // Ignore
        }
      }
      await writeDurableSignOutWitnesses(
        {
          state: 'complete',
          settlementId: opId,
          settledInboundCookieTag: stepC.settledInboundCookieTag,
          updatedAtMs: settledAt,
          settledAtMs: settledAt,
        },
        { storage, sessionStore: params.sessionStore, idbFactory: params.idbFactory },
      );
      return {
        outcome: 'settled_signed_out',
        settlementId: opId,
        settledInboundCookieTag: stepC.settledInboundCookieTag,
      };
    }
  }

  const failedAt = Date.now();
  if (storage) {
    try {
      storage.setItem(
        ownSlotKey,
        JSON.stringify({
          schemaVersion: 3,
          writerId,
          opId,
          lamportSeq,
          supersedesOpIds,
          intent: 'signed_out',
          phase: 'failed',
          issuedSessionTag: null,
          settlementId: null,
          settledInboundCookieTag: null,
          claimedAtMs: nowStart,
          updatedAtMs: failedAt,
        } satisfies LocklessAuthTabSlotV3),
      );
      metricsState.locklessSlotWrites += 1;
    } catch {
      // Ignore
    }
  }
  await writeDurableSignOutWitnesses(
    { state: 'failed', settlementId: null, settledInboundCookieTag: null, updatedAtMs: failedAt },
    { storage, sessionStore: params.sessionStore, idbFactory: params.idbFactory },
  );
  return {
    outcome: 'uncertain_sign_out_settlement_failed',
    settlementId: null,
    settledInboundCookieTag: null,
  };
}

export async function runCooperativeAuthTransport<T>(params: {
  normalizedOrigin?: string;
  isLogout?: boolean;
  timeoutMs?: number;
  onLockTimeoutLatchMemoryNoop?: () => void;
  executeInsideLock: () => Promise<T>;
}): Promise<{ ok: true; value: T } | { ok: false; timedOut: true }> {
  const origin = normalizeOriginString(params.normalizedOrigin);
  if (!hasWebLocksSupport()) {
    // Lockless callers use runLocklessAuthenticatedClaimFlow / runCompensatingSignOutSettlement
    const value = await inProcessOriginAuthMutex.runExclusive(params.executeInsideLock);
    return { ok: true, value };
  }

  const timeoutMs = params.timeoutMs ?? AUTH_TRANSPORT_LOCK_TIMEOUT_MS;
  const { signal, cleanup } = createTimeoutAbortSignal(timeoutMs);
  try {
    const value = await withWebLock(
      `${LOCK_AUTH_TRANSPORT_PREFIX}${origin}`,
      'exclusive',
      params.executeInsideLock,
      signal,
    );
    return { ok: true, value };
  } catch (err) {
    if (isLockTimeoutError(err)) {
      // Timeout ONLY latches local window cache 0/0/0 and unblocks UI; NEVER fire a second concurrent cookie request outside lock!
      params.onLockTimeoutLatchMemoryNoop?.();
      return { ok: false, timedOut: true };
    }
    throw err;
  } finally {
    cleanup();
  }
}

// ============================================================================
// C4 Durable Parent-Child Lineage, Privacy Tombstones, Scope Manifest Helpers,
// & Orthogonal 3-Axis Recovery Classifier (`Owner x Participants x Obligation`)
// ============================================================================

export function createDefaultScopeManifest(
  scopeEpoch: number,
  continuityToken = '',
): ScopeManifestV2 {
  return {
    schemaVersion: 2,
    manifestRev: 0,
    scopeEpoch,
    continuityToken,
    activeCheckpointRecordId: null,
    archivedCheckpointRecordId: null,
    timelinesBySessionId: {},
    quarantinedTimelines: {},
    aclRevokedSessionTombstones: {},
    lastOpId: null,
    savedAtMs: Date.now(),
  };
}

export function isValidScopeManifest(value: unknown, expectedScopeEpoch: number): value is ScopeManifestV2 {
  if (!isPlainObject(value) || value.schemaVersion !== 2) return false;
  if (
    typeof value.manifestRev !== 'number' ||
    !Number.isSafeInteger(value.manifestRev) ||
    value.manifestRev < 0
  ) {
    return false;
  }
  if (value.scopeEpoch !== expectedScopeEpoch) return false;
  if (typeof value.continuityToken !== 'string') return false;
  if (
    value.activeCheckpointRecordId !== null &&
    !isHex64String(value.activeCheckpointRecordId)
  ) {
    return false;
  }
  if (
    value.archivedCheckpointRecordId !== null &&
    !isHex64String(value.archivedCheckpointRecordId)
  ) {
    return false;
  }
  if (
    !isPlainObject(value.timelinesBySessionId) ||
    !isPlainObject(value.quarantinedTimelines) ||
    !isPlainObject(value.aclRevokedSessionTombstones)
  ) {
    return false;
  }
  return true;
}

export function computeTransitiveDescendantHashes(
  parentByChild: Record<string, string>,
  rootHashes: Iterable<string>,
): string[] {
  const closed = new Set<string>();
  for (const r of rootHashes) {
    if (isHex64String(r)) closed.add(r);
  }
  if (closed.size === 0) return [];
  const childrenByParent = new Map<string, string[]>();
  for (const [childHash, parentHash] of Object.entries(parentByChild)) {
    if (!isHex64String(childHash) || !isHex64String(parentHash)) continue;
    let list = childrenByParent.get(parentHash);
    if (!list) {
      list = [];
      childrenByParent.set(parentHash, list);
    }
    list.push(childHash);
  }
  const queue = Array.from(closed);
  while (queue.length > 0) {
    const cur = queue.shift()!;
    const kids = childrenByParent.get(cur);
    if (!kids) continue;
    for (const kid of kids) {
      if (!closed.has(kid)) {
        closed.add(kid);
        queue.push(kid);
      }
    }
  }
  return Array.from(closed);
}

export function isSessionOrAncestorPrivacyDeleted(
  meta: CacheMetaV2,
  scopeHash: string,
  sessionHash: string,
): boolean {
  const deletedList = meta.durableDeletedHashesByScope[scopeHash] ?? [];
  if (deletedList.length === 0) return false;
  const deletedSet = new Set(deletedList);
  if (deletedSet.has(sessionHash)) return true;
  const parentMap = meta.durableParentHashByChildByScope[scopeHash] ?? {};
  const visited = new Set<string>([sessionHash]);
  let cur: string | undefined = parentMap[sessionHash];
  while (cur && !visited.has(cur)) {
    if (deletedSet.has(cur)) return true;
    visited.add(cur);
    cur = parentMap[cur];
  }
  return false;
}

export function recordParentChildHashesInMeta(
  meta: CacheMetaV2,
  scopeHash: string,
  edges: ReadonlyArray<{ childHash: string; parentHash: string }>,
): boolean {
  let mutated = false;
  let parentMap = meta.durableParentHashByChildByScope[scopeHash];
  if (!parentMap) {
    parentMap = {};
    meta.durableParentHashByChildByScope[scopeHash] = parentMap;
  }
  for (const { childHash, parentHash } of edges) {
    if (
      isHex64String(childHash) &&
      isHex64String(parentHash) &&
      childHash !== parentHash &&
      parentMap[childHash] !== parentHash
    ) {
      parentMap[childHash] = parentHash;
      mutated = true;
    }
  }
  // Propagate permanent privacy tombstones to any newly discovered descendants immediately!
  const existingDeleted = meta.durableDeletedHashesByScope[scopeHash] ?? [];
  if (existingDeleted.length > 0) {
    const expanded = computeTransitiveDescendantHashes(parentMap, existingDeleted);
    if (expanded.length > existingDeleted.length) {
      meta.durableDeletedHashesByScope[scopeHash] = expanded;
      mutated = true;
    }
  }
  return mutated;
}

export function touchScopeInLruMeta(
  meta: CacheMetaV2,
  scopeHash: string,
  spaceId: string,
  nowMs = Date.now(),
): string[] {
  const evictedScopeHashes: string[] = [];
  const existing = meta.scopeLruOrder.filter((e) => e.scopeHash !== scopeHash);
  existing.push({ scopeHash, spaceId, lastUsedAtMs: nowMs });
  while (existing.length > MAX_SCOPES) {
    const oldest = existing.shift()!;
    evictedScopeHashes.push(oldest.scopeHash);
  }
  meta.scopeLruOrder = existing;
  return evictedScopeHashes;
}

export function wipeScopePrimaryKeyRangeInTx(
  recStore: IDBObjectStore,
  meta: CacheMetaV2,
  scopeHash: string,
  extraPrivacyRootHashes: readonly string[] = [],
  bumpEpoch = false,
): number {
  // MUST merge pending privacy_delete roots via durableParentHashByChildByScope[S] BEFORE PK range delete!
  const parentMap = meta.durableParentHashByChildByScope[scopeHash] ?? {};
  const priorDeleted = meta.durableDeletedHashesByScope[scopeHash] ?? [];
  if (priorDeleted.length > 0 || extraPrivacyRootHashes.length > 0) {
    meta.durableDeletedHashesByScope[scopeHash] = computeTransitiveDescendantHashes(parentMap, [
      ...priorDeleted,
      ...extraPrivacyRootHashes,
    ]);
  }
  recStore.delete(IDBKeyRange.bound(`${scopeHash}:`, `${scopeHash};`, false, true));
  meta.liveManifestRevByScope[scopeHash] = 0;
  let nextEpoch = meta.retiredScopeEpochs[scopeHash] ?? 0;
  if (bumpEpoch) {
    nextEpoch += 1;
    meta.retiredScopeEpochs[scopeHash] = nextEpoch;
  }
  return nextEpoch;
}

export interface ExtractedScopedObligation {
  affectedSessionHashes: string[];
  rootSessionId?: string;
  reason: 'privacy_delete' | 'acl_revoke';
  revocationProofKind: 'inbox_token' | 'concrete_error_no_token' | null;
  revokedTokenDigest: string | null;
}

export function sameOwnerValidWaitParticipants(
  waitEnvText: string | null,
  expectedOwner: SourceOwnerV2,
): string[] | null {
  if (!waitEnvText) return null;
  const wOwner = extractValidSourceOwner(waitEnvText);
  if (!wOwner || !sameOwnerScope(wOwner, expectedOwner)) return null;
  return extractValidParticipantIdsArray(waitEnvText);
}

function extractAnyPlausibleTargetHashesFromCorruptTexts(
  rawCmdText: string | null,
  waitEnvText: string | null,
  precomputedCmdRootHash: string | null,
): string[] {
  const hashes: string[] = [];
  if (precomputedCmdRootHash && isHex64String(precomputedCmdRootHash)) {
    hashes.push(precomputedCmdRootHash);
  }
  for (const txt of [rawCmdText, waitEnvText]) {
    if (!txt) continue;
    try {
      const obj = JSON.parse(txt);
      if (isPlainObject(obj)) {
        if (Array.isArray(obj.affectedSessionHashes)) {
          for (const h of obj.affectedSessionHashes) {
            if (isHex64String(h)) hashes.push(h);
          }
        }
        if (isHex64String(obj.rootSessionHash)) {
          hashes.push(obj.rootSessionHash);
        }
      }
    } catch {
      // Ignore parse error
    }
  }
  return dedupStrings(hashes);
}

export function extractValidRawObligation(
  rawCmdText: string | null,
  resolvedOwner: SourceOwnerV2,
  meta: CacheMetaV2,
  precomputedRootHash: string | null,
): ExtractedScopedObligation | null {
  if (!rawCmdText) return null;
  let obj: unknown;
  try {
    obj = JSON.parse(rawCmdText);
  } catch {
    return null;
  }
  if (!isPlainObject(obj)) return null;
  const cmdOwner = extractValidSourceOwner(obj);
  if (!cmdOwner || !sameOwnerScope(cmdOwner, resolvedOwner)) return null;

  const rootSessionId = obj.rootSessionId;
  if (typeof rootSessionId !== 'string' || rootSessionId.trim().length === 0) return null;

  const rootHash = isHex64String(obj.rootSessionHash)
    ? obj.rootSessionHash
    : precomputedRootHash;
  if (!rootHash || !isHex64String(rootHash)) return null;

  if (!isValidObligationProof(obj.reason, obj.revocationProofKind, obj.revokedTokenDigest)) {
    return null;
  }
  const reason = obj.reason as 'privacy_delete' | 'acl_revoke';
  const proofKind =
    reason === 'acl_revoke'
      ? (obj.revocationProofKind as 'inbox_token' | 'concrete_error_no_token')
      : null;
  const digest =
    reason === 'acl_revoke' && proofKind === 'inbox_token'
      ? (obj.revokedTokenDigest as string)
      : null;

  const parentMap = meta.durableParentHashByChildByScope[resolvedOwner.scopeHash] ?? {};
  const explicitHashes = Array.isArray(obj.affectedSessionHashes)
    ? obj.affectedSessionHashes.filter(isHex64String)
    : [];
  const affectedSessionHashes = computeTransitiveDescendantHashes(parentMap, [
    rootHash,
    ...explicitHashes,
  ]).sort();

  return {
    affectedSessionHashes,
    rootSessionId,
    reason,
    revocationProofKind: proofKind,
    revokedTokenDigest: digest,
  };
}

export function extractValidWaitObligation(
  waitEnvText: string | null,
  resolvedOwner: SourceOwnerV2,
  meta: CacheMetaV2,
): ExtractedScopedObligation | null {
  if (!waitEnvText) return null;
  let obj: unknown;
  try {
    obj = JSON.parse(waitEnvText);
  } catch {
    return null;
  }
  if (!isPlainObject(obj)) return null;
  const waitOwner = extractValidSourceOwner(obj);
  if (!waitOwner || !sameOwnerScope(waitOwner, resolvedOwner)) return null;

  // Note: Axis 2 is strictly independent of participantReaderIds!
  if (
    !Array.isArray(obj.affectedSessionHashes) ||
    obj.affectedSessionHashes.length === 0 ||
    !obj.affectedSessionHashes.every(isHex64String)
  ) {
    return null;
  }
  if (!isValidObligationProof(obj.reason, obj.revocationProofKind, obj.revokedTokenDigest)) {
    return null;
  }
  const reason = obj.reason as 'privacy_delete' | 'acl_revoke';
  const proofKind =
    reason === 'acl_revoke'
      ? (obj.revocationProofKind as 'inbox_token' | 'concrete_error_no_token')
      : null;
  const digest =
    reason === 'acl_revoke' && proofKind === 'inbox_token'
      ? (obj.revokedTokenDigest as string)
      : null;

  const parentMap = meta.durableParentHashByChildByScope[resolvedOwner.scopeHash] ?? {};
  const affectedSessionHashes = computeTransitiveDescendantHashes(
    parentMap,
    obj.affectedSessionHashes as string[],
  ).sort();

  return {
    affectedSessionHashes,
    reason,
    revocationProofKind: proofKind,
    revokedTokenDigest: digest,
  };
}

export type ScopedOpClassification =
  | { kind: 'P0-Absent'; id: string }
  | {
      kind: 'P1-UnsettledNotif';
      id: string;
      notif: UnsettledScopeEvictNotif;
      rebuiltParticipants: string[];
    }
  | { kind: 'P2a-AlreadySettledOrApplied'; id: string }
  | { kind: 'Hold-On-MemoryNoop'; id: string }
  | {
      kind: 'O-WhollyUnassignable';
      id: string;
      singleMatchedOwner: SourceOwnerV2 | null;
      waitEnvText: string | null;
    }
  | { kind: 'O-StaleReplaced'; id: string }
  | {
      kind: 'D-ExactPrivacyDelete';
      id: string;
      resolvedOwner: SourceOwnerV2;
      obligation: ExtractedScopedObligation;
      participantsFinal: string[];
    }
  | {
      kind: 'D-ExactAclRevoke';
      id: string;
      resolvedOwner: SourceOwnerV2;
      obligation: ExtractedScopedObligation;
      participantsFinal: string[];
    }
  | {
      kind: 'D-InvalidRemainder';
      id: string;
      resolvedOwner: SourceOwnerV2;
      conservativePrivacyHashes: string[];
      participantsFinal: string[];
    };

export function classifyScopedOpById(params: {
  id: string;
  rawCmdText: string | null;
  waitEnvText: string | null;
  meta: CacheMetaV2;
  liveReaders: QueriedLiveReaders;
  policyState: PolicyDecisionKind;
  scopeManifestReadable: boolean;
  precomputedCmdRootHash?: string | null;
  otherPendingPrivacyHashesInScope?: readonly string[];
}): ScopedOpClassification {
  const { id, rawCmdText, waitEnvText, meta, liveReaders, policyState } = params;

  // Layer 0.1: P1 — In meta.unsettledScopeEvictNotifs
  const notif = meta.unsettledScopeEvictNotifs.find((n) => n.evictOpId === id);
  if (notif) {
    const rebuiltParticipants = dedupStrings([
      ...notif.participantReaderIds,
      ...(sameOwnerValidWaitParticipants(waitEnvText, notif.sourceOwner) ?? []),
    ]);
    return { kind: 'P1-UnsettledNotif', id, notif, rebuiltParticipants };
  }

  // Layer 0.2: P2a — In settledScopeEvictOpIds, appliedEvictOpIdsByScope[*], or escalatedEvictOpIds
  const inAppliedAnyScope = Object.values(meta.appliedEvictOpIdsByScope).some(
    (arr) => Array.isArray(arr) && arr.includes(id),
  );
  if (
    meta.settledScopeEvictOpIds.includes(id) ||
    inAppliedAnyScope ||
    meta.escalatedEvictOpIds.includes(id)
  ) {
    return { kind: 'P2a-AlreadySettledOrApplied', id };
  }

  // Layer 0.3: P0-Absent — Both local texts absent
  if (rawCmdText === null && waitEnvText === null) {
    return { kind: 'P0-Absent', id };
  }

  // Layer 0.4: Hold-On-MemoryNoop — Policy uncertain/timeout: 0 key deletes!
  if (policyState === 'memory_noop') {
    return { kind: 'Hold-On-MemoryNoop', id };
  }

  // Layer 1 · Axis 1: Owner
  const ownerA = rawCmdText !== null ? extractValidSourceOwner(rawCmdText) : null;
  const ownerB = waitEnvText !== null ? extractValidSourceOwner(waitEnvText) : null;

  if (ownerA === null && ownerB === null) {
    return { kind: 'O-WhollyUnassignable', id, singleMatchedOwner: null, waitEnvText };
  }

  if (ownerA !== null && ownerB !== null && !sameOwnerScope(ownerA, ownerB)) {
    const matchA = matchesRetainedDataOwner(meta, ownerA);
    const matchB = matchesRetainedDataOwner(meta, ownerB);
    if (matchA || matchB) {
      return {
        kind: 'O-WhollyUnassignable',
        id,
        singleMatchedOwner: matchA ? ownerA : ownerB,
        waitEnvText,
      };
    }
    return { kind: 'O-StaleReplaced', id };
  }

  const candidateOwners = [ownerA, ownerB].filter((o): o is SourceOwnerV2 => o !== null);
  const retainedOwner = candidateOwners.find((o) => matchesRetainedDataOwner(meta, o)) ?? null;
  if (!retainedOwner) {
    return { kind: 'O-StaleReplaced', id };
  }

  const resolvedOwner = retainedOwner;
  const S = resolvedOwner.scopeHash;

  // Layer 1 · Axis 3: Participants (uniformly computed across ALL O-RetainedScopeS branches!)
  const initialParticipants = extractValidParticipantIdsArray(waitEnvText) ?? [];
  const liveVisibleInS: string[] = [];
  for (const [rId, reg] of liveReaders.parsedRegByReaderId.entries()) {
    if (
      reg.visible === true &&
      reg.installedGen === resolvedOwner.installedGen &&
      reg.scopeHash === S
    ) {
      liveVisibleInS.push(rId);
    }
  }
  const participantsFinal = dedupStrings([
    ...initialParticipants,
    ...liveVisibleInS,
    ...liveReaders.unknownRegAliveReaderIds,
  ]);

  // Layer 1 · Axis 2: Obligation (strictly independent of participantReaderIds!)
  const rawOb = extractValidRawObligation(
    rawCmdText,
    resolvedOwner,
    meta,
    params.precomputedCmdRootHash ?? null,
  );
  const waitOb = extractValidWaitObligation(waitEnvText, resolvedOwner, meta);

  let hasObConflict = false;
  if (rawOb !== null && waitOb !== null) {
    const sameTargets =
      rawOb.affectedSessionHashes.length === waitOb.affectedSessionHashes.length &&
      rawOb.affectedSessionHashes.every((h, idx) => h === waitOb.affectedSessionHashes[idx]);
    if (
      !sameTargets ||
      rawOb.reason !== waitOb.reason ||
      rawOb.revocationProofKind !== waitOb.revocationProofKind ||
      rawOb.revokedTokenDigest !== waitOb.revokedTokenDigest
    ) {
      hasObConflict = true;
    }
  }

  const effectiveOb = !hasObConflict ? (rawOb ?? waitOb) : null;

  if (effectiveOb && params.scopeManifestReadable && !meta.corruptDisabledScopes[S]) {
    if (effectiveOb.reason === 'privacy_delete') {
      return {
        kind: 'D-ExactPrivacyDelete',
        id,
        resolvedOwner,
        obligation: effectiveOb,
        participantsFinal,
      };
    }
    if (effectiveOb.reason === 'acl_revoke') {
      return {
        kind: 'D-ExactAclRevoke',
        id,
        resolvedOwner,
        obligation: effectiveOb,
        participantsFinal,
      };
    }
  }

  // D-InvalidRemainder (exact mathematical complement on O-RetainedScopeS!)
  let rawReason: unknown = undefined;
  let waitReason: unknown = undefined;
  try {
    if (rawCmdText) rawReason = (JSON.parse(rawCmdText) as Record<string, unknown>)?.reason;
  } catch {
    rawReason = undefined;
  }
  try {
    if (waitEnvText) waitReason = (JSON.parse(waitEnvText) as Record<string, unknown>)?.reason;
  } catch {
    waitReason = undefined;
  }
  const mightBePrivacyDelete =
    hasObConflict ||
    rawReason === 'privacy_delete' ||
    waitReason === 'privacy_delete' ||
    (rawReason !== 'acl_revoke' && waitReason !== 'acl_revoke');

  const extractedSelfHashes = mightBePrivacyDelete
    ? extractAnyPlausibleTargetHashesFromCorruptTexts(
        rawCmdText,
        waitEnvText,
        params.precomputedCmdRootHash ?? null,
      )
    : [];

  const conservativePrivacyHashes = dedupStrings([
    ...(params.otherPendingPrivacyHashesInScope ?? []),
    ...extractedSelfHashes,
  ]);

  return {
    kind: 'D-InvalidRemainder',
    id,
    resolvedOwner,
    conservativePrivacyHashes,
    participantsFinal,
  };
}

// ============================================================================
// C4 5-Condition `A -> B -> A` Re-grant Evaluator
// ============================================================================

export type TombstoneRegrantDecision =
  | { outcome: 'blocked_permanent_privacy' }
  | { outcome: 'not_tombstoned_allow' }
  | { outcome: 'rejected_fence_or_cas' }
  | {
      outcome: 'r_deny_keep_blocked';
      upgradeProofToInboxToken: { revokedTokenDigest: string } | null;
    }
  | { outcome: 'r_allow_release_tombstone' };

export async function evaluateSessionAclTombstoneRegrant(params: {
  meta: CacheMetaV2;
  manifest: ScopeManifestV2;
  stageAReadManifestRev: number;
  sourceOwner: SourceOwnerV2;
  sessionHash: string;
  sessionId: string;
  httpStatus: number;
  page: unknown;
}): Promise<TombstoneRegrantDecision> {
  const { meta, manifest, sourceOwner, sessionHash, sessionId } = params;
  const S = sourceOwner.scopeHash;

  // Permanent privacy tombstone & its descendants NEVER revive!
  if (isSessionOrAncestorPrivacyDeleted(meta, S, sessionHash)) {
    return { outcome: 'blocked_permanent_privacy' };
  }

  // Condition 5: CAS check currentManifest.manifestRev === stageAReadManifestRev
  if (manifest.manifestRev !== params.stageAReadManifestRev) {
    return { outcome: 'rejected_fence_or_cas' };
  }

  const entry = manifest.aclRevokedSessionTombstones[sessionHash];
  if (!entry) {
    if (!matchesProducerFence(meta, sourceOwner) || !matchesScopeEpoch(meta, sourceOwner)) {
      return { outcome: 'rejected_fence_or_cas' };
    }
    return { outcome: 'not_tombstoned_allow' };
  }

  // Condition 2: sourceOwner.reqStartManifestRev >= entry.revokedAtManifestRev
  if (sourceOwner.reqStartManifestRev < entry.revokedAtManifestRev) {
    return { outcome: 'r_deny_keep_blocked', upgradeProofToInboxToken: null };
  }

  // Condition 3: Real HTTP 200, valid at2_<40-hex> acl_token, and hasValidExpandedAuthSet(page) === true
  const rawPage = params.page as Record<string, unknown> | null | undefined;
  if (
    params.httpStatus !== 200 ||
    !isPlainObject(rawPage) ||
    !isAclTokenString(rawPage.acl_token) ||
    !hasValidExpandedAuthSet(rawPage)
  ) {
    return { outcome: 'r_deny_keep_blocked', upgradeProofToInboxToken: null };
  }

  const tokenDigest = await sha256Utf8Hex(rawPage.acl_token);
  const authorizedIds = rawPage.authorized_session_ids;

  // Condition 4: Explicitly distinguish exclusion (!includes -> R-Deny) vs positive inclusion (includes -> R-Allow)!
  if (!authorizedIds.includes(sessionId)) {
    // R-Deny: check Condition 1 for R-Deny (matchesRetainedDataOwner && matchesScopeEpoch)
    if (!matchesRetainedDataOwner(meta, sourceOwner) || !matchesScopeEpoch(meta, sourceOwner)) {
      return { outcome: 'rejected_fence_or_cas' };
    }
    if (entry.revocationProofKind === 'concrete_error_no_token') {
      return {
        outcome: 'r_deny_keep_blocked',
        upgradeProofToInboxToken: { revokedTokenDigest: tokenDigest },
      };
    }
    return { outcome: 'r_deny_keep_blocked', upgradeProofToInboxToken: null };
  }

  // R-Allow: Condition 1 requires matchesProducerFence && matchesScopeEpoch
  if (!matchesProducerFence(meta, sourceOwner) || !matchesScopeEpoch(meta, sourceOwner)) {
    return { outcome: 'rejected_fence_or_cas' };
  }

  // For 'inbox_token', require fresh distinct acl_token digest !== entry.revokedTokenDigest!
  if (entry.revocationProofKind === 'inbox_token') {
    if (tokenDigest === entry.revokedTokenDigest) {
      return { outcome: 'r_deny_keep_blocked', upgradeProofToInboxToken: null };
    }
  }

  // Release ACL tombstone!
  return { outcome: 'r_allow_release_tombstone' };
}

// ============================================================================
// C4 Scoped Eviction Execution, RS-Inspect -> RS-Commit -> RS-WaitAndSettle,
// & Non-Blocking Cross-Scope V2 Reveal Protocol
// ============================================================================

export async function waitZeroLockForScopedEvictParticipants(params: {
  evictOpId: string;
  participantReaderIds: readonly string[];
  storage?: Storage | null;
  maxWaitMs?: number;
  pollIntervalMs?: number;
}): Promise<boolean> {
  if (params.participantReaderIds.length === 0) return true;
  const storage = params.storage ?? safeLocalStorage();
  const pollMs = params.pollIntervalMs ?? 25;
  const deadline = params.maxWaitMs !== undefined ? Date.now() + params.maxWaitMs : Infinity;

  while (true) {
    const live = await queryLiveReadersFromLocks(storage);
    let allSettled = true;
    for (const rId of params.participantReaderIds) {
      if (!live.aliveReaderIds.has(rId)) continue;
      let ackVal: string | null = null;
      try {
        ackVal = storage?.getItem(`${LS_SCOPE_HIDE_ACK_PREFIX}${params.evictOpId}.${rId}`) ?? null;
      } catch {
        ackVal = null;
      }
      if (ackVal === '1') continue;
      const reg = live.parsedRegByReaderId.get(rId);
      if (reg && reg.visible === false) continue;
      allSettled = false;
      break;
    }
    if (allSettled) return true;
    if (Date.now() >= deadline) return false;
    await new Promise((r) => globalThis.setTimeout(r, pollMs));
  }
}

export async function settleScopedEvictNotifsInExclusiveL3(params: {
  evictOpIds: readonly string[];
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<void> {
  if (params.evictOpIds.length === 0) return;
  const storage = params.storage ?? safeLocalStorage();
  await withExclusiveL3Only(async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readwrite');
      const krStore = tx.objectStore(RO_STORE_KEYRINGS);
      const meta = normalizeCacheMeta(await idbReq(krStore.get(RO_KEY_META)));
      const targetSet = new Set(params.evictOpIds);
      meta.unsettledScopeEvictNotifs = meta.unsettledScopeEvictNotifs.filter(
        (n) => !targetSet.has(n.evictOpId),
      );
      for (const id of params.evictOpIds) {
        if (!meta.settledScopeEvictOpIds.includes(id)) {
          meta.settledScopeEvictOpIds.push(id);
        }
      }
      while (meta.settledScopeEvictOpIds.length > LEDGER_FIFO_CAP) {
        meta.settledScopeEvictOpIds.shift();
      }
      krStore.put(meta, RO_KEY_META);
      await idbTxComplete(tx);
    } finally {
      db.close();
    }

    if (storage) {
      for (const id of params.evictOpIds) {
        try {
          storage.removeItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${id}`);
          storage.removeItem(`${LS_EVICT_OP_PREFIX}${id}`);
          for (const ak of listLocalStorageKeysWithPrefix(
            `${LS_SCOPE_HIDE_ACK_PREFIX}${id}.`,
            storage,
          )) {
            storage.removeItem(ak);
          }
        } catch {
          // Ignore
        }
      }
    }
  });
}

function cleanScopedLocalKeysForId(id: string, storage: Storage | null): void {
  if (!storage) return;
  try {
    storage.removeItem(`${LS_EVICT_OP_PREFIX}${id}`);
    storage.removeItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${id}`);
    for (const ak of listLocalStorageKeysWithPrefix(`${LS_SCOPE_HIDE_ACK_PREFIX}${id}.`, storage)) {
      storage.removeItem(ak);
    }
  } catch {
    // Ignore
  }
}

async function applyExactScopedEvictionInSharedL1ExclusiveL2L3(params: {
  evictOpId: string;
  resolvedOwner: SourceOwnerV2;
  obligation: ExtractedScopedObligation;
  participantsInitial?: string[];
  policyRecheck?: () => PolicyDecisionKind;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<UnsettledScopeEvictNotif | null> {
  const storage = params.storage ?? safeLocalStorage();
  const S = params.resolvedOwner.scopeHash;
  const canonicalScope = buildCanonicalScope(
    params.resolvedOwner.normalizedOrigin,
    params.resolvedOwner.userId,
    params.resolvedOwner.spaceId,
  );

  return withSharedL1ExclusiveL2ExclusiveL3(S, async () => {
    if (params.policyRecheck && params.policyRecheck() !== 'allowed') {
      return null;
    }

    // Read meta + keyring + manifest + checkpoints to prepare updated encrypted rows BEFORE readwrite commit
    const dbRead = await openReadonlyCacheDb(params.idbFactory);
    let metaSnap: CacheMetaV2;
    let keyring: StoredKeyringV2 | null = null;
    let manifestRow: EncryptedRecordRowV2 | undefined;
    let activeRow: EncryptedRecordRowV2 | undefined;
    let archivedRow: EncryptedRecordRowV2 | undefined;
    let scopeEpoch = 0;
    let manifestRecordId = '';

    try {
      const rTx = dbRead.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readonly');
      const [rawMeta, rawKr] = await Promise.all([
        idbReq(rTx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(rTx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      metaSnap = normalizeCacheMeta(rawMeta);
      if (
        !matchesRetainedDataOwner(metaSnap, params.resolvedOwner) ||
        !isValidStoredKeyring(rawKr)
      ) {
        await idbTxComplete(rTx);
        cleanScopedLocalKeysForId(params.evictOpId, storage);
        return null;
      }
      keyring = rawKr;
      await idbTxComplete(rTx);

      scopeEpoch = metaSnap.retiredScopeEpochs[S] ?? 0;
      manifestRecordId = await deriveRecordId(
        keyring.hmacKey,
        canonicalScope,
        scopeEpoch,
        'manifest',
      );
      const actRecId = await deriveRecordId(
        keyring.hmacKey,
        canonicalScope,
        scopeEpoch,
        'inbox:active',
      );
      const arcRecId = await deriveRecordId(
        keyring.hmacKey,
        canonicalScope,
        scopeEpoch,
        'inbox:archived',
      );

      const rTx2 = dbRead.transaction([RO_STORE_RECORDS], 'readonly');
      const recStore2 = rTx2.objectStore(RO_STORE_RECORDS);
      [manifestRow, activeRow, archivedRow] = await Promise.all([
        idbReq(recStore2.get(buildRecordPrimaryKey(S, manifestRecordId))),
        idbReq(recStore2.get(buildRecordPrimaryKey(S, actRecId))),
        idbReq(recStore2.get(buildRecordPrimaryKey(S, arcRecId))),
      ]);
      await idbTxComplete(rTx2);
    } finally {
      dbRead.close();
    }

    if (!keyring) return null;

    let manifest: ScopeManifestV2 | null = null;
    if (manifestRow) {
      try {
        const dec = await decryptBusinessJsonRecord<ScopeManifestV2>({
          keyring,
          canonicalScope,
          scopeEpoch,
          canonicalLogicalKey: 'manifest',
          row: manifestRow,
        });
        if (isValidScopeManifest(dec, scopeEpoch)) manifest = dec;
      } catch {
        manifest = null;
      }
    } else if ((metaSnap.liveManifestRevByScope[S] ?? 0) === 0) {
      manifest = createDefaultScopeManifest(scopeEpoch);
    }

    const liveBefore = await queryLiveReadersFromLocks(storage);
    const liveInSBefore: string[] = [];
    for (const [rId, reg] of liveBefore.parsedRegByReaderId.entries()) {
      if (
        reg.visible &&
        reg.installedGen === params.resolvedOwner.installedGen &&
        reg.scopeHash === S
      ) {
        liveInSBefore.push(rId);
      }
    }
    const pInitial = dedupStrings([
      ...(params.participantsInitial ?? []),
      ...liveInSBefore,
      ...liveBefore.unknownRegAliveReaderIds,
    ]);

    // If manifest is corrupt/unreadable, fall into conservative D-InvalidRemainder restriction on S!
    if (!manifest || metaSnap.corruptDisabledScopes[S]) {
      const pAfter = await queryLiveReadersFromLocks(storage);
      const liveInSAfter: string[] = [];
      for (const [rId, reg] of pAfter.parsedRegByReaderId.entries()) {
        if (
          reg.visible &&
          reg.installedGen === params.resolvedOwner.installedGen &&
          reg.scopeHash === S
        ) {
          liveInSAfter.push(rId);
        }
      }
      const pFinal = dedupStrings([
        ...pInitial,
        ...liveInSAfter,
        ...pAfter.unknownRegAliveReaderIds,
      ]);
      const dbWrite = await openReadonlyCacheDb(params.idbFactory);
      try {
        const wTx = dbWrite.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
        const krW = wTx.objectStore(RO_STORE_KEYRINGS);
        const recW = wTx.objectStore(RO_STORE_RECORDS);
        const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
        if (!matchesRetainedDataOwner(curMeta, params.resolvedOwner)) {
          wTx.abort();
          await idbTxComplete(wTx).catch(() => undefined);
          return null;
        }
        const extraPriv =
          params.obligation.reason === 'privacy_delete'
            ? params.obligation.affectedSessionHashes
            : [];
        const nextEpoch = wipeScopePrimaryKeyRangeInTx(recW, curMeta, S, extraPriv, true);
        curMeta.corruptDisabledScopes[S] = true;
        curMeta.appliedEvictOpIdsByScope[S] = dedupStrings([
          ...(curMeta.appliedEvictOpIdsByScope[S] ?? []),
          params.evictOpId,
        ]);
        const notif: UnsettledScopeEvictNotif = {
          evictOpId: params.evictOpId,
          sourceOwner: params.resolvedOwner,
          minScopeEpoch: nextEpoch,
          minManifestRev: 0,
          participantReaderIds: pFinal,
        };
        curMeta.unsettledScopeEvictNotifs.push(notif);
        krW.put(curMeta, RO_KEY_META);
        await idbTxComplete(wTx);
        if (storage) {
          storage.setItem(
            `${LS_SCOPE_EVICT_WAIT_PREFIX}${params.evictOpId}`,
            JSON.stringify({
              schemaVersion: 2,
              evictOpId: params.evictOpId,
              phase: 'committed',
              sourceOwner: params.resolvedOwner,
              minScopeEpoch: nextEpoch,
              minManifestRev: 0,
              participantReaderIds: pFinal,
            }),
          );
          storage.removeItem(`${LS_EVICT_OP_PREFIX}${params.evictOpId}`);
        }
        broadcastCacheCtrlMessage({ type: 'scope-evict', evictOpId: params.evictOpId, scopeHash: S });
        return notif;
      } finally {
        dbWrite.close();
      }
    }

    // Exact D-ExactPrivacyDelete or D-ExactAclRevoke with readable manifest!
    const parentMap = metaSnap.durableParentHashByChildByScope[S] ?? {};
    const affectedHashSet = new Set(
      computeTransitiveDescendantHashes(parentMap, params.obligation.affectedSessionHashes),
    );
    const nextManifestRev = manifest.manifestRev + 1;

    // Write 'prepared' wait marker BEFORE second live-reader sample & IDB commit!
    if (storage) {
      try {
        storage.setItem(
          `${LS_SCOPE_EVICT_WAIT_PREFIX}${params.evictOpId}`,
          JSON.stringify({
            schemaVersion: 2,
            evictOpId: params.evictOpId,
            phase: 'prepared',
            sourceOwner: params.resolvedOwner,
            reason: params.obligation.reason,
            revocationProofKind: params.obligation.revocationProofKind,
            revokedTokenDigest: params.obligation.revokedTokenDigest,
            minManifestRev: nextManifestRev,
            minScopeEpoch: scopeEpoch,
            affectedSessionHashes: Array.from(affectedHashSet),
            participantReaderIds: pInitial,
          }),
        );
      } catch {
        // Ignore
      }
    }

    // Re-query live readers for post-marker union P_scope_final!
    const liveAfter = await queryLiveReadersFromLocks(storage);
    const liveInSAfter: string[] = [];
    for (const [rId, reg] of liveAfter.parsedRegByReaderId.entries()) {
      if (
        reg.visible &&
        reg.installedGen === params.resolvedOwner.installedGen &&
        reg.scopeHash === S
      ) {
        liveInSAfter.push(rId);
      }
    }
    const pFinal = dedupStrings([
      ...pInitial,
      ...liveInSAfter,
      ...liveAfter.unknownRegAliveReaderIds,
    ]);

    // Decrypt & filter checkpoints if present
    const filterCheckpointRow = async (
      row: EncryptedRecordRowV2 | undefined,
      logicalKey: 'inbox:active' | 'inbox:archived',
    ): Promise<EncryptedRecordRowV2 | null | 'unchanged'> => {
      if (!row || !keyring) return 'unchanged';
      const rawCp = await decryptBusinessJsonRecord<unknown>({
        keyring,
        canonicalScope,
        scopeEpoch,
        canonicalLogicalKey: logicalKey,
        row,
      });
      const cp = unpackInboxCheckpointFromStorage(rawCp) as CachedInboxCheckpointV2;
      const kept: CachedSessionSummaryV2[] = [];
      let removedAny = false;
      for (const item of cp.items) {
        const sHash = await deriveSessionHash(keyring.hmacKey, canonicalScope, item.session_id);
        if (affectedHashSet.has(sHash)) {
          removedAny = true;
        } else {
          kept.push(item);
        }
      }
      if (!removedAny) return 'unchanged';
      const nextCp: CachedInboxCheckpointV2 = {
        ...cp,
        items: kept,
        savedAtMs: Date.now(),
      };
      return encryptBusinessJsonRecord({
        keyring,
        canonicalScope,
        scopeHash: S,
        scopeEpoch,
        canonicalLogicalKey: logicalKey,
        encRev: row.encRev + 1,
        payload: packInboxCheckpointForStorage(nextCp),
      });
    };

    const [updatedActiveRow, updatedArchivedRow] = await Promise.all([
      filterCheckpointRow(activeRow, 'inbox:active'),
      filterCheckpointRow(archivedRow, 'inbox:archived'),
    ]);

    const recordPksToDelete: string[] = [];
    const nextTimelines: Record<string, TimelineInventoryItemV2> = {};
    for (const [sid, tlMeta] of Object.entries(manifest.timelinesBySessionId)) {
      if (affectedHashSet.has(tlMeta.sessionHash)) {
        recordPksToDelete.push(buildRecordPrimaryKey(S, tlMeta.recordId));
      } else {
        nextTimelines[sid] = tlMeta;
      }
    }
    const nextQuarantined: Record<string, QuarantinedTimelineMetaV2> = {};
    for (const [sid, qMeta] of Object.entries(manifest.quarantinedTimelines)) {
      if (affectedHashSet.has(qMeta.sessionHash)) {
        recordPksToDelete.push(buildRecordPrimaryKey(S, qMeta.recordId));
      } else {
        nextQuarantined[sid] = qMeta;
      }
    }

    const nextAclTombstones: Record<string, AclRevokedTombstoneEntryV2> = {
      ...manifest.aclRevokedSessionTombstones,
    };
    if (params.obligation.reason === 'acl_revoke' && params.obligation.revocationProofKind) {
      // Bind actual committed nextManifestRev in ScopeManifestV2.aclRevokedSessionTombstones[h]!
      for (const h of affectedHashSet) {
        nextAclTombstones[h] = {
          revokedAtManifestRev: nextManifestRev,
          revocationProofKind: params.obligation.revocationProofKind,
          revokedTokenDigest: params.obligation.revokedTokenDigest,
        };
      }
    } else if (params.obligation.reason === 'privacy_delete') {
      for (const h of affectedHashSet) {
        delete nextAclTombstones[h];
      }
    }

    const nextManifest: ScopeManifestV2 = {
      ...manifest,
      manifestRev: nextManifestRev,
      timelinesBySessionId: nextTimelines,
      quarantinedTimelines: nextQuarantined,
      aclRevokedSessionTombstones: nextAclTombstones,
      lastOpId: params.evictOpId,
      savedAtMs: Date.now(),
    };

    const nextManifestRow = await encryptBusinessJsonRecord({
      keyring,
      canonicalScope,
      scopeHash: S,
      scopeEpoch,
      canonicalLogicalKey: 'manifest',
      encRev: (manifestRow?.encRev ?? 0) + 1,
      payload: nextManifest,
    });

    // Single atomic IDB readwrite commit!
    const dbWrite = await openReadonlyCacheDb(params.idbFactory);
    try {
      const wTx = dbWrite.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krW = wTx.objectStore(RO_STORE_KEYRINGS);
      const recW = wTx.objectStore(RO_STORE_RECORDS);
      const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));

      if (
        !matchesRetainedDataOwner(curMeta, params.resolvedOwner) ||
        (curMeta.retiredScopeEpochs[S] ?? 0) !== scopeEpoch
      ) {
        wTx.abort();
        await idbTxComplete(wTx).catch(() => undefined);
        return null;
      }

      if (
        (curMeta.appliedEvictOpIdsByScope[S] ?? []).includes(params.evictOpId) ||
        curMeta.settledScopeEvictOpIds.includes(params.evictOpId)
      ) {
        await idbTxComplete(wTx);
        cleanScopedLocalKeysForId(params.evictOpId, storage);
        return null;
      }

      if (params.obligation.reason === 'privacy_delete') {
        const curParentMap = curMeta.durableParentHashByChildByScope[S] ?? {};
        curMeta.durableDeletedHashesByScope[S] = computeTransitiveDescendantHashes(curParentMap, [
          ...(curMeta.durableDeletedHashesByScope[S] ?? []),
          ...affectedHashSet,
        ]);
      }

      for (const delPk of recordPksToDelete) {
        recW.delete(delPk);
        metricsState.adminDeletes += 1;
      }
      if (updatedActiveRow && updatedActiveRow !== 'unchanged') {
        recW.put(updatedActiveRow);
        metricsState.businessWrites += 1;
      }
      if (updatedArchivedRow && updatedArchivedRow !== 'unchanged') {
        recW.put(updatedArchivedRow);
        metricsState.businessWrites += 1;
      }
      recW.put(nextManifestRow);
      metricsState.businessWrites += 1;

      curMeta.liveManifestRevByScope[S] = nextManifestRev;
      curMeta.appliedEvictOpIdsByScope[S] = dedupStrings([
        ...(curMeta.appliedEvictOpIdsByScope[S] ?? []),
        params.evictOpId,
      ]);
      const notif: UnsettledScopeEvictNotif = {
        evictOpId: params.evictOpId,
        sourceOwner: params.resolvedOwner,
        minScopeEpoch: scopeEpoch,
        minManifestRev: nextManifestRev,
        participantReaderIds: pFinal,
      };
      curMeta.unsettledScopeEvictNotifs.push(notif);
      krW.put(curMeta, RO_KEY_META);
      await idbTxComplete(wTx);

      if (storage) {
        try {
          storage.setItem(
            `${LS_SCOPE_EVICT_WAIT_PREFIX}${params.evictOpId}`,
            JSON.stringify({
              schemaVersion: 2,
              evictOpId: params.evictOpId,
              phase: 'committed',
              sourceOwner: params.resolvedOwner,
              minScopeEpoch: scopeEpoch,
              minManifestRev: nextManifestRev,
              participantReaderIds: pFinal,
            }),
          );
          storage.removeItem(`${LS_EVICT_OP_PREFIX}${params.evictOpId}`);
        } catch {
          // Ignore
        }
      }
      broadcastCacheCtrlMessage({
        type: 'scope-evict',
        evictOpId: params.evictOpId,
        scopeHash: S,
        minManifestRev: nextManifestRev,
      });
      return notif;
    } finally {
      dbWrite.close();
    }
  });
}

export async function runScopedSessionEvictionWriter(params: {
  evictOpId?: string;
  sourceOwner: SourceOwnerV2;
  rootSessionId: string;
  reason: 'privacy_delete' | 'acl_revoke';
  revocationProofKind: 'inbox_token' | 'concrete_error_no_token' | null;
  revokedTokenDigest: string | null;
  policyState?: PolicyDecisionKind;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
  waitTimeoutMs?: number;
}): Promise<{ evictOpId: string; committed: boolean; allParticipantsSettled: boolean }> {
  const storage = params.storage ?? safeLocalStorage();
  const evictOpId = params.evictOpId ?? `evict-${randomHex(12)}`;
  const S = params.sourceOwner.scopeHash;
  const canonicalScope = buildCanonicalScope(
    params.sourceOwner.normalizedOrigin,
    params.sourceOwner.userId,
    params.sourceOwner.spaceId,
  );

  // Lookup keyring to compute opaque rootSessionHash (if installed)
  let rootSessionHash: string | null = null;
  let metaSnap: CacheMetaV2 = createDefaultCacheMeta();
  try {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawMeta, rawKr] = await Promise.all([
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx);
      metaSnap = normalizeCacheMeta(rawMeta);
      if (isValidStoredKeyring(rawKr)) {
        rootSessionHash = await deriveSessionHash(rawKr.hmacKey, canonicalScope, params.rootSessionId);
      }
    } finally {
      db.close();
    }
  } catch {
    rootSessionHash = null;
  }

  // Write durable command intent to localStorage BEFORE mutating IDB!
  if (storage) {
    try {
      storage.setItem(
        `${LS_EVICT_OP_PREFIX}${evictOpId}`,
        JSON.stringify({
          schemaVersion: 2,
          evictOpId,
          sourceOwner: params.sourceOwner,
          rootSessionId: params.rootSessionId,
          ...(rootSessionHash ? { rootSessionHash } : {}),
          reason: params.reason,
          revocationProofKind: params.revocationProofKind,
          revokedTokenDigest: params.revokedTokenDigest,
        }),
      );
    } catch {
      // Ignore
    }
  }

  if ((params.policyState ?? 'allowed') === 'memory_noop' || !rootSessionHash) {
    return { evictOpId, committed: false, allParticipantsSettled: false };
  }

  const parentMap = metaSnap.durableParentHashByChildByScope[S] ?? {};
  const affectedHashes = computeTransitiveDescendantHashes(parentMap, [rootSessionHash]);
  const obligation: ExtractedScopedObligation = {
    affectedSessionHashes: affectedHashes,
    rootSessionId: params.rootSessionId,
    reason: params.reason,
    revocationProofKind: params.revocationProofKind,
    revokedTokenDigest: params.revokedTokenDigest,
  };

  const notif = await applyExactScopedEvictionInSharedL1ExclusiveL2L3({
    evictOpId,
    resolvedOwner: params.sourceOwner,
    obligation,
    idbFactory: params.idbFactory,
    storage,
  });

  if (!notif) {
    return { evictOpId, committed: false, allParticipantsSettled: true };
  }

  // Wait in ZERO-LOCK state!
  const allSettled = await waitZeroLockForScopedEvictParticipants({
    evictOpId,
    participantReaderIds: notif.participantReaderIds,
    storage,
    maxWaitMs: params.waitTimeoutMs,
  });
  if (allSettled) {
    await settleScopedEvictNotifsInExclusiveL3({
      evictOpIds: [evictOpId],
      idbFactory: params.idbFactory,
      storage,
    });
  }
  return { evictOpId, committed: true, allParticipantsSettled: allSettled };
}

export async function runScopedRecoveryCycle(params: {
  candidateScopeHash: string | null;
  policyProvider: () => PolicyDecisionKind;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
  sameScopeWaitTimeoutMs?: number;
  detachedForeignWaitPromises?: Promise<void>[];
}): Promise<{
  escalatedRetireOpIds: string[];
  sameScopeSettledIds: string[];
  sameScopePendingIds: string[];
  foreignDetachedScopeIds: string[];
}> {
  const storage = params.storage ?? safeLocalStorage();
  const escalatedRetireOpIds: string[] = [];
  const sameScopeSettledIds: string[] = [];
  const sameScopePendingIds: string[] = [];
  const foreignDetachedScopeIds: string[] = [];

  if (params.policyProvider() === 'memory_noop') {
    // Hold-On-MemoryNoop: 0 key deletes!
    return {
      escalatedRetireOpIds,
      sameScopeSettledIds,
      sameScopePendingIds,
      foreignDetachedScopeIds,
    };
  }

  // RS-Inspect: ONLY hold exclusive L3 to collect candidate op IDs, then release L3!
  let discoveredIds: string[] = [];
  let hasCorruptRecordPrimaryKey = false;
  await withExclusiveL3Only(async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    let meta: CacheMetaV2;
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readonly');
      const [rawMeta, allRecKeys] = await Promise.all([
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx.objectStore(RO_STORE_RECORDS).getAllKeys()),
      ]);
      await idbTxComplete(tx);
      meta = normalizeCacheMeta(rawMeta);
      hasCorruptRecordPrimaryKey = allRecKeys.some((k) => parseRecordPrimaryKey(k) === null);
    } finally {
      db.close();
    }

    const evictCmdIds = listLocalStorageKeysWithPrefix(LS_EVICT_OP_PREFIX, storage).map((k) =>
      k.slice(LS_EVICT_OP_PREFIX.length),
    );
    const evictWaitIds = listLocalStorageKeysWithPrefix(LS_SCOPE_EVICT_WAIT_PREFIX, storage).map(
      (k) => k.slice(LS_SCOPE_EVICT_WAIT_PREFIX.length),
    );
    discoveredIds = dedupStrings([
      ...meta.unsettledScopeEvictNotifs.map((n) => n.evictOpId),
      ...evictCmdIds,
      ...evictWaitIds,
    ]);
  });
  // L3 is 100% RELEASED!

  if (hasCorruptRecordPrimaryKey) {
    const escId = `corrupt-pk-${randomHex(8)}`;
    const escRes = await runFiveStepRetireWriter({
      retireOpId: escId,
      cause: { kind: 'escalation', evictOpId: escId, owner: null, waitEnvText: null },
      idbFactory: params.idbFactory,
      storage,
      waitTimeoutMs: params.sameScopeWaitTimeoutMs,
    });
    if (escRes.retireOpEntry) escalatedRetireOpIds.push(escRes.retireOpEntry.retireOpId);
    return {
      escalatedRetireOpIds,
      sameScopeSettledIds,
      sameScopePendingIds,
      foreignDetachedScopeIds,
    };
  }

  const toWaitNotifs: UnsettledScopeEvictNotif[] = [];

  for (const id of discoveredIds) {
    const curPolicy = params.policyProvider();
    if (curPolicy === 'memory_noop') {
      continue; // Hold-On-MemoryNoop: 0 key deletes!
    }

    // Read current state to route either to L1->L3 escalation OR L1(shared)->L2(S,excl)->L3(excl)
    const rawCmdSnap = storage?.getItem(`${LS_EVICT_OP_PREFIX}${id}`) ?? null;
    const waitEnvSnap = storage?.getItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${id}`) ?? null;

    const dbSnap = await openReadonlyCacheDb(params.idbFactory);
    let metaSnap: CacheMetaV2;
    let keyringSnap: StoredKeyringV2 | null = null;
    try {
      const tx = dbSnap.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawMeta, rawKr] = await Promise.all([
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx);
      metaSnap = normalizeCacheMeta(rawMeta);
      if (isValidStoredKeyring(rawKr)) keyringSnap = rawKr;
    } finally {
      dbSnap.close();
    }

    const liveSnap = await queryLiveReadersFromLocks(storage);
    const prelimClass = classifyScopedOpById({
      id,
      rawCmdText: rawCmdSnap,
      waitEnvText: waitEnvSnap,
      meta: metaSnap,
      liveReaders: liveSnap,
      policyState: curPolicy,
      scopeManifestReadable: true,
    });

    if (prelimClass.kind === 'P0-Absent' || prelimClass.kind === 'Hold-On-MemoryNoop') {
      continue;
    }

    if (
      prelimClass.kind === 'P2a-AlreadySettledOrApplied' ||
      prelimClass.kind === 'O-StaleReplaced'
    ) {
      await withExclusiveL3Only(async () => {
        cleanScopedLocalKeysForId(id, storage);
      });
      continue;
    }

    if (prelimClass.kind === 'P1-UnsettledNotif') {
      await withExclusiveL3Only(async () => {
        const latestWait = storage?.getItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${id}`) ?? null;
        const pRebuilt = dedupStrings([
          ...prelimClass.notif.participantReaderIds,
          ...(sameOwnerValidWaitParticipants(latestWait, prelimClass.notif.sourceOwner) ?? []),
        ]);
        if (storage) {
          storage.removeItem(`${LS_EVICT_OP_PREFIX}${id}`);
          storage.setItem(
            `${LS_SCOPE_EVICT_WAIT_PREFIX}${id}`,
            JSON.stringify({
              schemaVersion: 2,
              evictOpId: id,
              phase: 'committed',
              sourceOwner: prelimClass.notif.sourceOwner,
              minScopeEpoch: prelimClass.notif.minScopeEpoch,
              minManifestRev: prelimClass.notif.minManifestRev,
              participantReaderIds: pRebuilt,
            }),
          );
        }
        broadcastCacheCtrlMessage({
          type: 'scope-evict',
          evictOpId: id,
          scopeHash: prelimClass.notif.sourceOwner.scopeHash,
        });
        toWaitNotifs.push({ ...prelimClass.notif, participantReaderIds: pRebuilt });
      });
      continue;
    }

    if (prelimClass.kind === 'O-WhollyUnassignable') {
      // RS-Commit Escalation: acquire exclusive L1 -> exclusive L3 from zero-lock state and re-verify!
      const escNotif = await withExclusiveL1AndL3(async () => {
        if (params.policyProvider() === 'memory_noop') return null;
        const reRaw = storage?.getItem(`${LS_EVICT_OP_PREFIX}${id}`) ?? null;
        const reWait = storage?.getItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${id}`) ?? null;
        const dbRe = await openReadonlyCacheDb(params.idbFactory);
        let reMeta: CacheMetaV2;
        try {
          const tx = dbRe.transaction([RO_STORE_KEYRINGS], 'readonly');
          reMeta = normalizeCacheMeta(await idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
          await idbTxComplete(tx);
        } finally {
          dbRe.close();
        }
        const reLive = await queryLiveReadersFromLocks(storage);
        const reClass = classifyScopedOpById({
          id,
          rawCmdText: reRaw,
          waitEnvText: reWait,
          meta: reMeta,
          liveReaders: reLive,
          policyState: params.policyProvider(),
          scopeManifestReadable: true,
        });
        if (reClass.kind !== 'O-WhollyUnassignable') return null;

        const wipeRes = await executeWipeTxInExclusiveL1L3({
          retireOpId: `retire-from-escalate:${id}`,
          cause: {
            kind: 'escalation',
            evictOpId: id,
            owner: reClass.singleMatchedOwner,
            waitEnvText: reWait,
          },
          idbFactory: params.idbFactory,
          storage,
        });
        if (storage) {
          storage.removeItem(`${LS_EVICT_OP_PREFIX}${id}`);
          storage.removeItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${id}`);
          if (wipeRes.didErase && wipeRes.retireOpEntry) {
            storage.setItem(
              `${LS_RETIRE_OP_PREFIX}${wipeRes.retireOpEntry.retireOpId}`,
              JSON.stringify({
                retireOpId: wipeRes.retireOpEntry.retireOpId,
                phase: 'erased',
                minValidGen: wipeRes.retireOpEntry.minValidGen,
                participantReaderIds: wipeRes.retireOpEntry.participantReaderIds,
              }),
            );
          }
        }
        if (wipeRes.didErase && wipeRes.retireOpEntry) {
          broadcastCacheCtrlMessage({
            type: 'retire-erased',
            retireOpId: wipeRes.retireOpEntry.retireOpId,
            minValidGen: wipeRes.retireOpEntry.minValidGen,
          });
          return wipeRes.retireOpEntry;
        }
        return null;
      });

      // Zero-lock R-WaitAndSettle for installation escalation!
      if (escNotif) {
        escalatedRetireOpIds.push(escNotif.retireOpId);
        const ok = await waitZeroLockForRetireParticipants({
          retireOpId: escNotif.retireOpId,
          participantReaderIds: escNotif.participantReaderIds,
          storage,
          maxWaitMs: params.sameScopeWaitTimeoutMs,
        });
        if (ok) {
          await settleRetireOpsInExclusiveL3({
            retireOpIds: [escNotif.retireOpId],
            idbFactory: params.idbFactory,
            storage,
          });
        }
      }
      continue;
    }

    // O-RetainedScopeS: re-read inside shared L1 -> exclusive L2(S) -> exclusive L3!
    const targetOwner = prelimClass.resolvedOwner;
    const S = targetOwner.scopeHash;
    const canonicalScope = buildCanonicalScope(
      targetOwner.normalizedOrigin,
      targetOwner.userId,
      targetOwner.spaceId,
    );

    // Precompute rootSessionHash if rawCmdText has rootSessionId
    let precomputedCmdRootHash: string | null = null;
    if (rawCmdSnap && keyringSnap) {
      try {
        const parsedCmd = JSON.parse(rawCmdSnap);
        if (isPlainObject(parsedCmd) && typeof parsedCmd.rootSessionId === 'string') {
          precomputedCmdRootHash = await deriveSessionHash(
            keyringSnap.hmacKey,
            canonicalScope,
            parsedCmd.rootSessionId,
          );
        }
      } catch {
        precomputedCmdRootHash = null;
      }
    }

    // Also gather any other pending privacy_delete root hashes in S for D-InvalidRemainder closure!
    const otherPendingPrivacyHashesInScope: string[] = [];
    if (keyringSnap) {
      for (const otherId of discoveredIds) {
        if (otherId === id) continue;
        const oCmd = storage?.getItem(`${LS_EVICT_OP_PREFIX}${otherId}`) ?? null;
        const oWait = storage?.getItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${otherId}`) ?? null;
        const oOwner = extractValidSourceOwner(oCmd) ?? extractValidSourceOwner(oWait);
        if (!oOwner || oOwner.scopeHash !== S) continue;
        let oCmdHash: string | null = null;
        if (oCmd) {
          try {
            const pc = JSON.parse(oCmd);
            if (isPlainObject(pc) && typeof pc.rootSessionId === 'string') {
              oCmdHash = await deriveSessionHash(
                keyringSnap.hmacKey,
                canonicalScope,
                pc.rootSessionId,
              );
            }
          } catch {
            oCmdHash = null;
          }
        }
        const ob1 = extractValidRawObligation(oCmd, oOwner, metaSnap, oCmdHash);
        const ob2 = extractValidWaitObligation(oWait, oOwner, metaSnap);
        const chosen = ob1 ?? ob2;
        if (chosen && chosen.reason === 'privacy_delete') {
          otherPendingPrivacyHashesInScope.push(...chosen.affectedSessionHashes);
        }
      }
    }

    // Check manifest readability for S before entering commit
    let scopeManifestReadable = true;
    if (keyringSnap) {
      const dbM = await openReadonlyCacheDb(params.idbFactory);
      try {
        const epochS = metaSnap.retiredScopeEpochs[S] ?? 0;
        const manRecId = await deriveRecordId(keyringSnap.hmacKey, canonicalScope, epochS, 'manifest');
        const txM = dbM.transaction([RO_STORE_RECORDS], 'readonly');
        const manRow = await idbReq(txM.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(S, manRecId)));
        await idbTxComplete(txM);
        if (manRow) {
          try {
            const decM = await decryptBusinessJsonRecord<ScopeManifestV2>({
              keyring: keyringSnap,
              canonicalScope,
              scopeEpoch: epochS,
              canonicalLogicalKey: 'manifest',
              row: manRow,
            });
            scopeManifestReadable = isValidScopeManifest(decM, epochS);
          } catch {
            scopeManifestReadable = false;
          }
        } else if ((metaSnap.liveManifestRevByScope[S] ?? 0) > 0) {
          scopeManifestReadable = false;
        }
      } finally {
        dbM.close();
      }
    }

    const finalClass = classifyScopedOpById({
      id,
      rawCmdText: rawCmdSnap,
      waitEnvText: waitEnvSnap,
      meta: metaSnap,
      liveReaders: liveSnap,
      policyState: params.policyProvider(),
      scopeManifestReadable,
      precomputedCmdRootHash,
      otherPendingPrivacyHashesInScope,
    });

    if (finalClass.kind === 'Hold-On-MemoryNoop') continue;

    if (
      finalClass.kind === 'D-ExactPrivacyDelete' ||
      finalClass.kind === 'D-ExactAclRevoke'
    ) {
      const notif = await applyExactScopedEvictionInSharedL1ExclusiveL2L3({
        evictOpId: id,
        resolvedOwner: finalClass.resolvedOwner,
        obligation: finalClass.obligation,
        participantsInitial: finalClass.participantsFinal,
        policyRecheck: params.policyProvider,
        idbFactory: params.idbFactory,
        storage,
      });
      if (notif) toWaitNotifs.push(notif);
    } else if (finalClass.kind === 'D-InvalidRemainder') {
      const notif = await withSharedL1ExclusiveL2ExclusiveL3(S, async () => {
        if (params.policyProvider() !== 'allowed') return null;
        const liveInLock = await queryLiveReadersFromLocks(storage);
        const liveVisInS: string[] = [];
        for (const [rId, reg] of liveInLock.parsedRegByReaderId.entries()) {
          if (
            reg.visible &&
            reg.installedGen === finalClass.resolvedOwner.installedGen &&
            reg.scopeHash === S
          ) {
            liveVisInS.push(rId);
          }
        }
        const pFinal = dedupStrings([
          ...finalClass.participantsFinal,
          ...liveVisInS,
          ...liveInLock.unknownRegAliveReaderIds,
        ]);

        const dbW = await openReadonlyCacheDb(params.idbFactory);
        try {
          const wTx = dbW.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
          const krW = wTx.objectStore(RO_STORE_KEYRINGS);
          const recW = wTx.objectStore(RO_STORE_RECORDS);
          const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
          if (!matchesRetainedDataOwner(curMeta, finalClass.resolvedOwner)) {
            wTx.abort();
            await idbTxComplete(wTx).catch(() => undefined);
            return null;
          }
          if (
            (curMeta.appliedEvictOpIdsByScope[S] ?? []).includes(id) ||
            curMeta.settledScopeEvictOpIds.includes(id)
          ) {
            await idbTxComplete(wTx);
            cleanScopedLocalKeysForId(id, storage);
            return null;
          }
          const nextEpoch = wipeScopePrimaryKeyRangeInTx(
            recW,
            curMeta,
            S,
            finalClass.conservativePrivacyHashes,
            true,
          );
          metricsState.adminDeletes += 1;
          curMeta.corruptDisabledScopes[S] = true;
          curMeta.appliedEvictOpIdsByScope[S] = dedupStrings([
            ...(curMeta.appliedEvictOpIdsByScope[S] ?? []),
            id,
          ]);
          const createdNotif: UnsettledScopeEvictNotif = {
            evictOpId: id,
            sourceOwner: finalClass.resolvedOwner,
            minScopeEpoch: nextEpoch,
            minManifestRev: 0,
            participantReaderIds: pFinal,
          };
          curMeta.unsettledScopeEvictNotifs.push(createdNotif);
          krW.put(curMeta, RO_KEY_META);
          await idbTxComplete(wTx);

          if (storage) {
            storage.setItem(
              `${LS_SCOPE_EVICT_WAIT_PREFIX}${id}`,
              JSON.stringify({
                schemaVersion: 2,
                evictOpId: id,
                phase: 'committed',
                sourceOwner: finalClass.resolvedOwner,
                minScopeEpoch: nextEpoch,
                minManifestRev: 0,
                participantReaderIds: pFinal,
              }),
            );
            storage.removeItem(`${LS_EVICT_OP_PREFIX}${id}`);
          }
          broadcastCacheCtrlMessage({ type: 'scope-evict', evictOpId: id, scopeHash: S });
          return createdNotif;
        } finally {
          dbW.close();
        }
      });
      if (notif) toWaitNotifs.push(notif);
    }
  }

  // RS-WaitAndSettle (ZERO LOCKS HELD!):
  // CRITICAL r29 Rule: For foreign scopes S !== candidateScopeHash, detach RS-WaitAndSettle(S) asynchronously
  // without awaiting so reader T proceeds immediately to V2(T) even while S has a frozen background reader!
  for (const notif of toWaitNotifs) {
    const isForeignScope =
      params.candidateScopeHash !== null &&
      notif.sourceOwner.scopeHash !== params.candidateScopeHash;

    if (isForeignScope) {
      foreignDetachedScopeIds.push(notif.evictOpId);
      const bgTask = (async () => {
        const ok = await waitZeroLockForScopedEvictParticipants({
          evictOpId: notif.evictOpId,
          participantReaderIds: notif.participantReaderIds,
          storage,
          maxWaitMs: params.sameScopeWaitTimeoutMs,
        });
        if (ok) {
          await settleScopedEvictNotifsInExclusiveL3({
            evictOpIds: [notif.evictOpId],
            idbFactory: params.idbFactory,
            storage,
          });
        }
      })();
      if (params.detachedForeignWaitPromises) {
        params.detachedForeignWaitPromises.push(bgTask);
      } else {
        void bgTask.catch(() => undefined);
      }
    } else {
      const ok = await waitZeroLockForScopedEvictParticipants({
        evictOpId: notif.evictOpId,
        participantReaderIds: notif.participantReaderIds,
        storage,
        maxWaitMs: params.sameScopeWaitTimeoutMs,
      });
      if (ok) {
        sameScopeSettledIds.push(notif.evictOpId);
        await settleScopedEvictNotifsInExclusiveL3({
          evictOpIds: [notif.evictOpId],
          idbFactory: params.idbFactory,
          storage,
        });
      } else {
        sameScopePendingIds.push(notif.evictOpId);
      }
    }
  }

  return {
    escalatedRetireOpIds,
    sameScopeSettledIds,
    sameScopePendingIds,
    foreignDetachedScopeIds,
  };
}

// ============================================================================
// C4 Reader Liveness Handle & `V0 -> V1-Inspect -> V1-Recover -> V2` Reveal
// ============================================================================

export class CacheReaderRegistrationHandle {
  readonly readerId: string;
  private mounted = true;
  private targetSpaceId: string | null = null;
  private targetScopeHash: string | null = null;
  private releaseAliveLock: (() => void) | null = null;
  private aliveLockAcquiredPromise: Promise<void> | null = null;

  constructor(readerId = `reader-${randomHex(12)}`) {
    this.readerId = readerId;
  }

  get isMounted(): boolean {
    return this.mounted;
  }

  get currentTargetSpaceId(): string | null {
    return this.targetSpaceId;
  }

  get currentTargetScopeHash(): string | null {
    return this.targetScopeHash;
  }

  setTarget(spaceId: string | null, scopeHash: string | null): void {
    this.targetSpaceId = spaceId;
    this.targetScopeHash = scopeHash;
  }

  async ensureAliveSharedLock(): Promise<void> {
    if (!hasWebLocksSupport()) return;
    if (this.aliveLockAcquiredPromise) return this.aliveLockAcquiredPromise;
    let markReady!: () => void;
    this.aliveLockAcquiredPromise = new Promise<void>((res) => {
      markReady = res;
    });
    void navigator.locks
      .request(`${LOCK_READER_ALIVE_PREFIX}${this.readerId}`, { mode: 'shared' }, () => {
        markReady();
        return new Promise<void>((release) => {
          this.releaseAliveLock = release;
          if (!this.mounted) release();
        });
      })
      .catch(() => {
        markReady();
      });
    return this.aliveLockAcquiredPromise;
  }

  async hideAndAckPendingOps(storage: Storage | null = safeLocalStorage()): Promise<void> {
    if (!hasWebLocksSupport() || !storage) return;
    await withExclusiveL3Only(async () => {
      const regKey = `${LS_READER_REG_PREFIX}${this.readerId}`;
      let prevInstalledGen: number | null = null;
      let prevScopeHash: string | null = null;
      try {
        const raw = storage.getItem(regKey);
        if (raw) {
          const p = JSON.parse(raw);
          if (isPlainObject(p)) {
            prevInstalledGen = typeof p.installedGen === 'number' ? p.installedGen : null;
            prevScopeHash = isHex64String(p.scopeHash) ? p.scopeHash : null;
          }
        }
        storage.setItem(
          regKey,
          JSON.stringify({
            readerId: this.readerId,
            installedGen: prevInstalledGen,
            scopeHash: prevScopeHash,
            visible: false,
            updatedAtMs: Date.now(),
          }),
        );
        for (const k of listLocalStorageKeysWithPrefix(LS_RETIRE_OP_PREFIX, storage)) {
          const opId = k.slice(LS_RETIRE_OP_PREFIX.length);
          storage.setItem(`${LS_HIDE_ACK_PREFIX}${opId}.${this.readerId}`, '1');
        }
        for (const k of listLocalStorageKeysWithPrefix(LS_SCOPE_EVICT_WAIT_PREFIX, storage)) {
          const opId = k.slice(LS_SCOPE_EVICT_WAIT_PREFIX.length);
          storage.setItem(`${LS_SCOPE_HIDE_ACK_PREFIX}${opId}.${this.readerId}`, '1');
        }
      } catch {
        // Ignore
      }
    });
  }

  async dispose(storage: Storage | null = safeLocalStorage()): Promise<void> {
    this.mounted = false;
    this.targetSpaceId = null;
    this.targetScopeHash = null;
    try {
      await this.hideAndAckPendingOps(storage);
      storage?.removeItem(`${LS_READER_REG_PREFIX}${this.readerId}`);
    } catch {
      // Ignore
    }
    if (this.releaseAliveLock) {
      const rel = this.releaseAliveLock;
      this.releaseAliveLock = null;
      rel();
    }
  }
}

export type V2RevealResult =
  | { revealed: true }
  | {
      revealed: false;
      reason:
        | 'hidden_parked_corrupt_scope'
        | 'policy_disallowed'
        | 'target_mismatch'
        | 'gate_a_policy_or_corrupt'
        | 'gate_b_owner_or_gen'
        | 'gate_c_target_or_foreground_rev'
        | 'gate_d_epoch_or_manifest_rev'
        | 'gate_e_uncommitted_blocker'
        | 'gate_f_committed_notif_blocker'
        | 'post_reg_pre_flush_switched_compensated';
    };

export async function runV0ToV2CandidateReveal(params: {
  reader: CacheReaderRegistrationHandle;
  candSnap: CandidateSnapshotV2;
  policyProvider: () => PolicyDecisionKind;
  publishWithFlushSync: (snap: CandidateSnapshotV2) => void;
  onBeforeFlushSyncHook?: () => void;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
  sameScopeWaitTimeoutMs?: number;
  detachedForeignWaitPromises?: Promise<void>[];
  maxRecoveryRetries?: number;
}): Promise<V2RevealResult> {
  const storage = params.storage ?? safeLocalStorage();
  const candScopeHash = params.candSnap.provenance.scopeHash;
  const baseLoops = params.maxRecoveryRetries ?? 3;
  const maxLoops = Math.max(baseLoops, 4);

  await params.reader.ensureAliveSharedLock();

  let forceFullV0Inspect = false;
  for (let loop = 0; loop < maxLoops; loop += 1) {
    // V0: Check policy, reader target, & corruptDisabledScopes[candScopeHash]
    if (params.policyProvider() !== 'allowed') {
      return { revealed: false, reason: 'policy_disallowed' };
    }
    if (
      !params.reader.isMounted ||
      params.reader.currentTargetSpaceId !== params.candSnap.provenance.spaceId ||
      params.reader.currentTargetScopeHash !== candScopeHash
    ) {
      return { revealed: false, reason: 'target_mismatch' };
    }

    const hasLocalRetireKeys =
      listLocalStorageKeysWithPrefix(LS_RETIRE_OP_PREFIX, storage).length > 0 ||
      Boolean(storage?.getItem(LS_LEGACY_WIPE_PENDING_V1));
    const hasLocalEvictKeys =
      listLocalStorageKeysWithPrefix(LS_EVICT_OP_PREFIX, storage).length > 0 ||
      listLocalStorageKeysWithPrefix(LS_SCOPE_EVICT_WAIT_PREFIX, storage).length > 0;

    // Fast path on loop === 0 when zero uncommitted/pending keys exist in localStorage:
    // enter V2 directly and let V2's exclusive L3 verify liveMeta (gates a-f), avoiding 1 redundant L3 + IDB round-trip!
    const didSkipV0FastPath = !(loop > 0 || forceFullV0Inspect || hasLocalRetireKeys || hasLocalEvictKeys);
    if (!didSkipV0FastPath) {
      forceFullV0Inspect = false;
      // V0 & V1-Inspect: From zero locks, acquire ONLY exclusive L3 to read meta0 & scan B1-B4, then IMMEDIATELY release L3!
      let corruptParked = false;
      let hasRetireBlocker = false;
      let hasScopedWork = false;
      await withExclusiveL3Only(async () => {
        const db0 = await openReadonlyCacheDb(params.idbFactory);
        let meta0: CacheMetaV2;
        try {
          const tx0 = db0.transaction([RO_STORE_KEYRINGS], 'readonly');
          meta0 = normalizeCacheMeta(await idbReq(tx0.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)));
          await idbTxComplete(tx0);
        } finally {
          db0.close();
        }
        if (meta0.corruptDisabledScopes[candScopeHash]) {
          corruptParked = true;
          return;
        }
        hasRetireBlocker =
          hasLocalRetireKeys ||
          meta0.unsettledRetireOps.length > 0;
        hasScopedWork =
          hasLocalEvictKeys ||
          meta0.unsettledScopeEvictNotifs.length > 0;
      });
      if (corruptParked) {
        return { revealed: false, reason: 'hidden_parked_corrupt_scope' };
      }

      // V1-Recover: From ZERO LOCKS!
      if (hasRetireBlocker) {
        await runAcyclicRetireRecovery({
          idbFactory: params.idbFactory,
          storage,
          waitTimeoutMs: params.sameScopeWaitTimeoutMs,
        });
      }
      if (hasScopedWork) {
        await runScopedRecoveryCycle({
          candidateScopeHash: candScopeHash,
          policyProvider: params.policyProvider,
          idbFactory: params.idbFactory,
          storage,
          sameScopeWaitTimeoutMs: params.sameScopeWaitTimeoutMs,
          detachedForeignWaitPromises: params.detachedForeignWaitPromises,
        });
      }
    }

    // V2: Acquire shared L1 -> shared L2(candScopeHash) -> inner exclusive L3!
    let needZeroLockRecoverRetry = false;
    const v2Outcome = await withWebLock(LOCK_L1_ANY_PUB, 'shared', async () =>
      withWebLock(`${LOCK_L2_SCOPE_PUB_PREFIX}${candScopeHash}`, 'shared', async () => {
        // Step V2.2: Inside exclusive L3, check ALL 6 gates (a)-(f) BEFORE writing visible: true!
        const gateCheck = await withExclusiveL3Only(async (): Promise<
          { ok: true } | { ok: false; reason: Extract<V2RevealResult, { revealed: false }>['reason']; retryRecover?: boolean }
        > => {
          const setRegHiddenInL3 = () => {
            if (!storage) return;
            try {
              storage.setItem(
                `${LS_READER_REG_PREFIX}${params.reader.readerId}`,
                JSON.stringify({
                  readerId: params.reader.readerId,
                  installedGen: params.candSnap.provenance.installedGen,
                  scopeHash: candScopeHash,
                  visible: false,
                  updatedAtMs: Date.now(),
                }),
              );
            } catch {
              // Ignore
            }
          };

          const dbV2 = await openReadonlyCacheDb(params.idbFactory);
          let liveMeta: CacheMetaV2;
          let liveKeyring: StoredKeyringV2 | null = null;
          let liveManifest: ScopeManifestV2 | null = null;
          try {
            const hintedManPk =
              params.candSnap.provenance.manifestRev > 0 && params.candSnap.provenance.manifestRecordPk
                ? params.candSnap.provenance.manifestRecordPk
                : null;
            const txV2 = dbV2.transaction(
              hintedManPk ? [RO_STORE_KEYRINGS, RO_STORE_RECORDS] : [RO_STORE_KEYRINGS],
              'readonly',
            );
            const [rawM, rawKr, hintedManRow] = await Promise.all([
              idbReq(txV2.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
              idbReq(txV2.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
              hintedManPk
                ? idbReq(txV2.objectStore(RO_STORE_RECORDS).get(hintedManPk))
                : Promise.resolve(undefined),
            ]);
            liveMeta = normalizeCacheMeta(rawM);
            if (isValidStoredKeyring(rawKr)) liveKeyring = rawKr;
            await idbTxComplete(txV2);

            if (params.candSnap.provenance.manifestRev > 0 && liveKeyring) {
              const canonicalScope = buildCanonicalScope(
                liveMeta.boundNormalizedOrigin ?? normalizeOriginString(),
                liveMeta.boundUserId ?? '',
                params.candSnap.provenance.spaceId,
              );
              let manRow: EncryptedRecordRowV2 | undefined;
              if (
                hintedManPk &&
                liveKeyring.installedGen === params.candSnap.provenance.installedGen
              ) {
                manRow = hintedManRow as EncryptedRecordRowV2 | undefined;
              } else {
                const manRecId = await deriveRecordId(
                  liveKeyring.hmacKey,
                  canonicalScope,
                  params.candSnap.provenance.scopeEpoch,
                  'manifest',
                );
                const expectedPk = buildRecordPrimaryKey(candScopeHash, manRecId);
                if (hintedManPk === expectedPk) {
                  manRow = hintedManRow as EncryptedRecordRowV2 | undefined;
                } else {
                  const txMan = dbV2.transaction([RO_STORE_RECORDS], 'readonly');
                  manRow = await idbReq(txMan.objectStore(RO_STORE_RECORDS).get(expectedPk));
                  await idbTxComplete(txMan);
                }
              }
              if (manRow) {
                try {
                  const dec = await decryptBusinessJsonRecord<ScopeManifestV2>({
                    keyring: liveKeyring,
                    canonicalScope,
                    scopeEpoch: params.candSnap.provenance.scopeEpoch,
                    canonicalLogicalKey: 'manifest',
                    row: manRow,
                    precomputedRecordId:
                      hintedManPk && liveKeyring.installedGen === params.candSnap.provenance.installedGen
                        ? manRow.recordId
                        : undefined,
                  });
                  if (isValidScopeManifest(dec, params.candSnap.provenance.scopeEpoch)) {
                    liveManifest = dec;
                  }
                } catch {
                  liveManifest = null;
                }
              }
            }
          } finally {
            dbV2.close();
          }

          // Gate (a): Policy & corruptDisabledScopes[candScopeHash]
          if (params.policyProvider() !== 'allowed' || liveMeta.corruptDisabledScopes[candScopeHash]) {
            setRegHiddenInL3();
            return {
              ok: false,
              reason: liveMeta.corruptDisabledScopes[candScopeHash]
                ? 'hidden_parked_corrupt_scope'
                : 'gate_a_policy_or_corrupt',
            };
          }

          // Gate (b): Installation & minValidGen (Source B2)
          if (
            !matchesRetainedDataOwner(liveMeta, params.candSnap.provenance) ||
            liveMeta.minValidGen > params.candSnap.provenance.installedGen
          ) {
            setRegHiddenInL3();
            return { ok: false, reason: 'gate_b_owner_or_gen' };
          }

          // Gate (c): Reader target & foreground activeSpaceId / durableScopeRev equality (strictly BEFORE visible: true!)
          if (
            !params.reader.isMounted ||
            params.reader.currentTargetSpaceId !== params.candSnap.provenance.spaceId ||
            params.reader.currentTargetScopeHash !== candScopeHash ||
            liveMeta.activeSpaceId !== params.candSnap.provenance.spaceId ||
            liveMeta.durableScopeRev !== params.candSnap.provenance.capturedDurableScopeRev
          ) {
            setRegHiddenInL3();
            return { ok: false, reason: 'gate_c_target_or_foreground_rev' };
          }

          // Gate (d): Scope epoch & manifestRev equality on candScopeHash (Source B4)
          const curEpoch = liveMeta.retiredScopeEpochs[candScopeHash] ?? 0;
          const curManRev = liveMeta.liveManifestRevByScope[candScopeHash] ?? 0;
          if (
            params.candSnap.provenance.scopeEpoch !== curEpoch ||
            params.candSnap.provenance.manifestRev !== curManRev ||
            (params.candSnap.provenance.manifestRev > 0 &&
              liveManifest?.manifestRev !== params.candSnap.provenance.manifestRev)
          ) {
            setRegHiddenInL3();
            return { ok: false, reason: 'gate_d_epoch_or_manifest_rev' };
          }

          // Gate (e): Uncommitted installation or same-scope operations in Sources B1 & B3
          for (const rk of listLocalStorageKeysWithPrefix(LS_RETIRE_OP_PREFIX, storage)) {
            const rawR = storage?.getItem(rk) ?? null;
            if (!rawR) continue;
            try {
              const pr = JSON.parse(rawR);
              if (!isPlainObject(pr) || pr.phase === 'prepared') {
                setRegHiddenInL3();
                return { ok: false, reason: 'gate_e_uncommitted_blocker', retryRecover: true };
              }
            } catch {
              setRegHiddenInL3();
              return { ok: false, reason: 'gate_e_uncommitted_blocker', retryRecover: true };
            }
          }

          const b3Ids = dedupStrings([
            ...listLocalStorageKeysWithPrefix(LS_EVICT_OP_PREFIX, storage).map((k) =>
              k.slice(LS_EVICT_OP_PREFIX.length),
            ),
            ...listLocalStorageKeysWithPrefix(LS_SCOPE_EVICT_WAIT_PREFIX, storage).map((k) =>
              k.slice(LS_SCOPE_EVICT_WAIT_PREFIX.length),
            ),
          ]);
          if (b3Ids.length > 0) {
            const liveReaders = await queryLiveReadersFromLocks(storage);
            for (const opId of b3Ids) {
              const rawCmd = storage?.getItem(`${LS_EVICT_OP_PREFIX}${opId}`) ?? null;
              const rawWait = storage?.getItem(`${LS_SCOPE_EVICT_WAIT_PREFIX}${opId}`) ?? null;
              const cls = classifyScopedOpById({
                id: opId,
                rawCmdText: rawCmd,
                waitEnvText: rawWait,
                meta: liveMeta,
                liveReaders,
                policyState: 'allowed',
                scopeManifestReadable: true,
              });
              if (cls.kind === 'O-WhollyUnassignable') {
                setRegHiddenInL3();
                return { ok: false, reason: 'gate_e_uncommitted_blocker', retryRecover: true };
              }
              if (
                (cls.kind === 'D-ExactPrivacyDelete' ||
                  cls.kind === 'D-ExactAclRevoke' ||
                  cls.kind === 'D-InvalidRemainder') &&
                cls.resolvedOwner.scopeHash === candScopeHash
              ) {
                setRegHiddenInL3();
                return { ok: false, reason: 'gate_e_uncommitted_blocker', retryRecover: true };
              }
              if (
                (cls.kind === 'D-ExactPrivacyDelete' ||
                  cls.kind === 'D-ExactAclRevoke' ||
                  cls.kind === 'D-InvalidRemainder') &&
                cls.resolvedOwner.scopeHash !== candScopeHash
              ) {
                // Foreign uncommitted op S !== candScopeHash discovered in V2: exit zero-lock to run physical RS-Commit(S) + async RS-WaitAndSettle(S), then re-enter V2(T)!
                setRegHiddenInL3();
                return { ok: false, reason: 'gate_e_uncommitted_blocker', retryRecover: true };
              }
            }
          }

          // Gate (f): Committed retire ops & same-scope notifications (Sources B1, B2, B3, B4)
          if (
            didSkipV0FastPath &&
            (liveMeta.unsettledRetireOps.length > 0 || liveMeta.unsettledScopeEvictNotifs.length > 0)
          ) {
            // Ensure zero-lock V1-Recover gets a chance to settle committed unsettled ops if V0 fast-path skipped it!
            setRegHiddenInL3();
            forceFullV0Inspect = true;
            return { ok: false, reason: 'gate_f_committed_notif_blocker', retryRecover: true };
          }
          for (const ur of liveMeta.unsettledRetireOps) {
            if (ur.minValidGen > params.candSnap.provenance.installedGen) {
              setRegHiddenInL3();
              return { ok: false, reason: 'gate_f_committed_notif_blocker' };
            }
            if (
              ur.participantReaderIds.includes(params.reader.readerId) &&
              storage?.getItem(`${LS_HIDE_ACK_PREFIX}${ur.retireOpId}.${params.reader.readerId}`) !== '1'
            ) {
              setRegHiddenInL3();
              return { ok: false, reason: 'gate_f_committed_notif_blocker' };
            }
          }

          for (const sn of liveMeta.unsettledScopeEvictNotifs) {
            if (sn.sourceOwner.scopeHash === candScopeHash) {
              if (
                params.candSnap.provenance.scopeEpoch < sn.minScopeEpoch ||
                (params.candSnap.provenance.scopeEpoch === sn.minScopeEpoch &&
                  params.candSnap.provenance.manifestRev < sn.minManifestRev)
              ) {
                setRegHiddenInL3();
                return { ok: false, reason: 'gate_f_committed_notif_blocker' };
              }
              if (
                sn.participantReaderIds.includes(params.reader.readerId) &&
                storage?.getItem(
                  `${LS_SCOPE_HIDE_ACK_PREFIX}${sn.evictOpId}.${params.reader.readerId}`,
                ) !== '1'
              ) {
                setRegHiddenInL3();
                return { ok: false, reason: 'gate_f_committed_notif_blocker' };
              }
            } else if (sn.participantReaderIds.includes(params.reader.readerId) && storage) {
              // Reader already hid S and is revealing T: opportunistically write scope-hide-ack for S inside L3 without blocking T!
              try {
                storage.setItem(
                  `${LS_SCOPE_HIDE_ACK_PREFIX}${sn.evictOpId}.${params.reader.readerId}`,
                  '1',
                );
              } catch {
                // Ignore
              }
            }
          }

          // ALL 6 GATES (a)-(f) PASSED! Register visible: true inside L3!
          if (storage) {
            storage.setItem(
              `${LS_READER_REG_PREFIX}${params.reader.readerId}`,
              JSON.stringify({
                readerId: params.reader.readerId,
                installedGen: params.candSnap.provenance.installedGen,
                scopeHash: candScopeHash,
                visible: true,
                updatedAtMs: Date.now(),
              }),
            );
          }
          return { ok: true };
        });

        // L3 is now released while outer shared L1 + shared L2(candScopeHash) REMAIN HELD!
        if (!gateCheck.ok) {
          if (gateCheck.retryRecover) {
            needZeroLockRecoverRetry = true;
          }
          return { revealed: false, reason: gateCheck.reason } as V2RevealResult;
        }

        // Optional deterministic test hook right after L3 registration & right before flushSync!
        params.onBeforeFlushSyncHook?.();

        // Re-verify readerMounted && currentReaderTargetSpaceId && currentReaderTargetScopeHash right before flushSync!
        const stillSameTarget =
          params.reader.isMounted &&
          params.reader.currentTargetSpaceId === params.candSnap.provenance.spaceId &&
          params.reader.currentTargetScopeHash === candScopeHash;

        if (!stillSameTarget) {
          // Atomic compensation: skip flushSync (stalePublications == 0), re-acquire inner exclusive L3 while STILL holding shared L1 + shared L2, and set visible: false!
          await withExclusiveL3Only(async () => {
            if (!storage) return;
            try {
              storage.setItem(
                `${LS_READER_REG_PREFIX}${params.reader.readerId}`,
                JSON.stringify({
                  readerId: params.reader.readerId,
                  installedGen: params.candSnap.provenance.installedGen,
                  scopeHash: candScopeHash,
                  visible: false,
                  updatedAtMs: Date.now(),
                }),
              );
            } catch {
              // Ignore
            }
          });
          return {
            revealed: false,
            reason: 'post_reg_pre_flush_switched_compensated',
          } as V2RevealResult;
        }

        try {
          flushSync(() => {
            params.publishWithFlushSync(params.candSnap);
          });
          metricsState.positiveReveals += 1;
          return { revealed: true } as V2RevealResult;
        } catch {
          await withExclusiveL3Only(async () => {
            try {
              storage?.setItem(
                `${LS_READER_REG_PREFIX}${params.reader.readerId}`,
                JSON.stringify({
                  readerId: params.reader.readerId,
                  installedGen: params.candSnap.provenance.installedGen,
                  scopeHash: candScopeHash,
                  visible: false,
                  updatedAtMs: Date.now(),
                }),
              );
            } catch {
              // Ignore
            }
          });
          return {
            revealed: false,
            reason: 'post_reg_pre_flush_switched_compensated',
          } as V2RevealResult;
        }
      }),
    );

    // Check if any rejected reveal accidentally left visible === true in reader-reg!
    if (!v2Outcome.revealed && storage) {
      try {
        const regCheck = storage.getItem(`${LS_READER_REG_PREFIX}${params.reader.readerId}`);
        if (regCheck && JSON.parse(regCheck)?.visible === true) {
          metricsState.registrationsLeftVisibleAfterRejectedReveals += 1;
        }
      } catch {
        // Ignore
      }
    }

    if (needZeroLockRecoverRetry && loop + 1 < maxLoops) {
      continue;
    }
    return v2Outcome;
  }

  return { revealed: false, reason: 'gate_e_uncommitted_blocker' };
}

// ============================================================================
// C1 5-Branch Accumulator, O1->O2->O3 Online Delta, Quarantine Survivor Check,
// & End-to-End Scope Persistence Helpers
// ============================================================================

type PackedSessionRowV2 = [
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  0 | 1,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  number,
  Record<string, string | boolean> | 0,
  CachedSessionFastModeV2 | 0,
  number,
  number,
  0 | 1,
  number,
];

interface PackedInboxCheckpointWireV2 {
  schemaVersion: 2;
  archivedView: boolean;
  paginationComplete: boolean;
  savedAtMs: number;
  inboxCursor: string;
  aclToken: string;
  strings?: string[];
  strCount?: number;
  rowCount?: number;
  allPrimaryDesc?: boolean;
  packedInts?: number[];
  sparseControls?: Record<number, Record<string, string | boolean>>;
  sparseFastModes?: Record<number, CachedSessionFastModeV2>;
  packedRows?: PackedSessionRowV2[];
}

export interface LazySessionIdsLookup {
  has(sessionId: string): boolean;
  toSet(): Set<string>;
}

const PACKED_ROW_INT_STRIDE = 34;

const KNOWN_PRIMARY_DESC_SESSION_ARRAYS = new WeakSet<object>();
const PRECOMPUTED_SESSION_IDS_BY_ARRAY = new WeakMap<object, Set<string>>();
const LAZY_SESSION_IDS_BY_ARRAY = new WeakMap<object, LazySessionIdsLookup>();

export function isKnownPrimaryOnlyCanonicalDesc(arr: readonly unknown[]): boolean {
  return KNOWN_PRIMARY_DESC_SESSION_ARRAYS.has(arr);
}

export function getLazySessionIdsLookup(arr: readonly unknown[]): LazySessionIdsLookup | undefined {
  return LAZY_SESSION_IDS_BY_ARRAY.get(arr);
}

export function getPrecomputedSessionIdsSet(arr: readonly unknown[]): Set<string> | undefined {
  const lazy = LAZY_SESSION_IDS_BY_ARRAY.get(arr);
  if (lazy) return lazy.toSet();
  return PRECOMPUTED_SESSION_IDS_BY_ARRAY.get(arr);
}

function getSortableIsoSuffixKind(ts: string): 0 | 1 | 2 | 3 {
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

function packInboxCheckpointForStorage(cp: CachedInboxCheckpointV2): Uint8Array {
  const encodedChunks: Uint8Array[] = [];
  let totalStrBytes = 0;
  const strIdx = new Map<string, number>();
  const intern = (v: string | null | undefined): number => {
    if (v === null || v === undefined) return -1;
    const hit = strIdx.get(v);
    if (hit !== undefined) return hit;
    const id = encodedChunks.length;
    const bytes = UTF8_ENCODER.encode(v);
    encodedChunks.push(bytes);
    totalStrBytes += bytes.byteLength;
    strIdx.set(v, id);
    return id;
  };

  const count = cp.items.length;
  const packedInts = new Int32Array(count * PACKED_ROW_INT_STRIDE);
  let sparseControls: Record<number, Record<string, string | boolean>> | undefined;
  let sparseFastModes: Record<number, CachedSessionFastModeV2> | undefined;
  let allPrimaryDesc = true;
  let prevSortTs = '';
  let prevSortKind: 0 | 1 | 2 | 3 = 0;

  for (let i = 0; i < count; i += 1) {
    const s = cp.items[i]!;
    const base = i * PACKED_ROW_INT_STRIDE;
    const hasLatest: 0 | 1 = 'latest_session_id' in s ? 1 : 0;
    if (s.session_role === 'subagent') {
      allPrimaryDesc = false;
    } else if (allPrimaryDesc) {
      const curTs = s.last_activity_at ?? s.updated_at;
      const curKind = getSortableIsoSuffixKind(curTs);
      if (curKind === 0) {
        allPrimaryDesc = false;
      } else if (i > 0 && (curKind !== prevSortKind || curTs.length !== prevSortTs.length || prevSortTs < curTs)) {
        allPrimaryDesc = false;
      }
      prevSortTs = curTs;
      prevSortKind = curKind;
    }
    for (const _k in s.controls) {
      if (!sparseControls) sparseControls = {};
      sparseControls[i] = s.controls;
      break;
    }
    if (s.runtime_metadata.fast_mode !== undefined) {
      if (!sparseFastModes) sparseFastModes = {};
      sparseFastModes[i] = s.runtime_metadata.fast_mode;
    }
    packedInts[base] = intern(s.space_id);
    packedInts[base + 1] = intern(s.session_id);
    packedInts[base + 2] = intern(s.backend);
    packedInts[base + 3] = intern(s.worker_id);
    packedInts[base + 4] = intern(s.workspace_root);
    packedInts[base + 5] = intern(s.project_name);
    packedInts[base + 6] = intern(s.namespace);
    packedInts[base + 7] = intern(s.mode);
    packedInts[base + 8] = intern(s.runtime_session_ref);
    packedInts[base + 9] = intern(s.status);
    packedInts[base + 10] = s.session_role === 'subagent' ? 1 : 0;
    packedInts[base + 11] = intern(s.parent_session_id);
    packedInts[base + 12] = intern(s.subagent_role);
    packedInts[base + 13] = intern(s.execution_status);
    packedInts[base + 14] = intern(s.execution_status_source);
    packedInts[base + 15] = s.execution_status_seq;
    packedInts[base + 16] = intern(s.execution_status_observed_at);
    packedInts[base + 17] = intern(s.attention_status);
    packedInts[base + 18] = intern(s.attention_reason);
    packedInts[base + 19] = s.attention_revision;
    packedInts[base + 20] = intern(s.attention_changed_at);
    packedInts[base + 21] = intern(s.title);
    packedInts[base + 22] = intern(s.display_title);
    packedInts[base + 23] = intern(s.custom_title);
    packedInts[base + 24] = intern(s.heuristic_title);
    packedInts[base + 25] = intern(s.llm_title);
    packedInts[base + 26] = intern(s.activity_summary);
    packedInts[base + 27] = intern(s.last_message);
    packedInts[base + 28] = intern(s.last_activity_at);
    packedInts[base + 29] = intern(s.last_role);
    packedInts[base + 30] = intern(s.archived_at);
    packedInts[base + 31] = intern(s.updated_at);
    packedInts[base + 32] = hasLatest;
    packedInts[base + 33] = hasLatest ? intern(s.latest_session_id ?? null) : -1;
  }

  const strCount = encodedChunks.length;
  const strEnds = new Uint32Array(strCount);
  let runningEnd = 0;
  for (let i = 0; i < strCount; i += 1) {
    runningEnd += encodedChunks[i]!.byteLength;
    strEnds[i] = runningEnd;
  }

  const headerObj: PackedInboxCheckpointWireV2 = {
    schemaVersion: 2,
    archivedView: cp.archivedView,
    paginationComplete: cp.paginationComplete,
    savedAtMs: cp.savedAtMs,
    inboxCursor: cp.inboxCursor,
    aclToken: cp.aclToken,
    strCount,
    rowCount: count,
    allPrimaryDesc,
  };
  if (sparseControls) headerObj.sparseControls = sparseControls;
  if (sparseFastModes) headerObj.sparseFastModes = sparseFastModes;
  const headerBytes = UTF8_ENCODER.encode(JSON.stringify(headerObj));
  const strEndsOffset = (8 + headerBytes.byteLength + 3) & ~3;
  const intsOffset = strEndsOffset + strEnds.byteLength;
  const strPoolOffset = intsOffset + packedInts.byteLength;
  const outBytes = new Uint8Array(strPoolOffset + totalStrBytes);
  outBytes[0] = 0x41; // 'A'
  outBytes[1] = 0x43; // 'C'
  outBytes[2] = 0x50; // 'P'
  outBytes[3] = 0x33; // '3'
  new DataView(outBytes.buffer, outBytes.byteOffset, 8).setUint32(4, headerBytes.byteLength, true);
  outBytes.set(headerBytes, 8);
  outBytes.set(new Uint8Array(strEnds.buffer, strEnds.byteOffset, strEnds.byteLength), strEndsOffset);
  outBytes.set(new Uint8Array(packedInts.buffer, packedInts.byteOffset, packedInts.byteLength), intsOffset);
  let writeCursor = strPoolOffset;
  for (let i = 0; i < strCount; i += 1) {
    const chunk = encodedChunks[i]!;
    outBytes.set(chunk, writeCursor);
    writeCursor += chunk.byteLength;
  }
  return outBytes;
}

const SHARED_EMPTY_CONTROLS: Record<string, string | boolean> = Object.freeze({});
const SHARED_EMPTY_RUNTIME_META: { fast_mode?: CachedSessionFastModeV2 } = Object.freeze({});
const SHARED_EMPTY_METADATA: Record<string, never> = Object.freeze({});

function unpackInboxCheckpointFromStorage(raw: unknown): CachedInboxCheckpointV2 | unknown {
  if (!isPlainObject(raw) || raw.schemaVersion !== 2) {
    return raw;
  }
  const acp3Ends = raw.acp3StrEnds instanceof Uint32Array ? raw.acp3StrEnds : null;
  const acp3Pool = raw.acp3StrPool instanceof Uint8Array ? raw.acp3StrPool : null;
  const legacyStrs = Array.isArray(raw.strings) ? (raw.strings as string[]) : null;
  if (!acp3Ends && !legacyStrs) {
    return raw;
  }
  const strCache: Array<string | undefined> = acp3Ends ? new Array(acp3Ends.length) : [];
  const getStr = (idx: number): string => {
    if (legacyStrs) return legacyStrs[idx]!;
    let s = strCache[idx];
    if (s === undefined) {
      const start = idx === 0 ? 0 : acp3Ends![idx - 1]!;
      const end = acp3Ends![idx]!;
      s = UTF8_DECODER.decode(acp3Pool!.subarray(start, end));
      strCache[idx] = s;
    }
    return s;
  };
  const rawInts =
    raw.packedIntsView instanceof Int32Array
      ? raw.packedIntsView
      : Array.isArray(raw.packedInts)
        ? (raw.packedInts as number[])
        : null;
  if (rawInts !== null) {
    if (rawInts.length % PACKED_ROW_INT_STRIDE !== 0) return raw;
    const count = rawInts.length / PACKED_ROW_INT_STRIDE;
    const spCtrl = isPlainObject(raw.sparseControls)
      ? (raw.sparseControls as Record<number, Record<string, string | boolean>>)
      : null;
    const spFm = isPlainObject(raw.sparseFastModes)
      ? (raw.sparseFastModes as Record<number, CachedSessionFastModeV2>)
      : null;

    const materializeItemAt = (i: number): CachedSessionSummaryV2 => {
      const base = i * PACKED_ROW_INT_STRIDE;
      const ctrl = spCtrl ? spCtrl[i] : undefined;
      const fm = spFm ? spFm[i] : undefined;
      const item: CachedSessionSummaryV2 = {
        space_id: rawInts[base]! < 0 ? null : getStr(rawInts[base]!),
        session_id: getStr(rawInts[base + 1]!),
        backend: getStr(rawInts[base + 2]!),
        worker_id: getStr(rawInts[base + 3]!),
        workspace_root: getStr(rawInts[base + 4]!),
        project_name: getStr(rawInts[base + 5]!),
        namespace: getStr(rawInts[base + 6]!),
        mode: getStr(rawInts[base + 7]!),
        runtime_session_ref: getStr(rawInts[base + 8]!),
        status: getStr(rawInts[base + 9]!),
        session_role: rawInts[base + 10] === 1 ? 'subagent' : 'primary',
        parent_session_id: rawInts[base + 11]! < 0 ? null : getStr(rawInts[base + 11]!),
        subagent_role: rawInts[base + 12]! < 0 ? null : getStr(rawInts[base + 12]!),
        execution_status: getStr(rawInts[base + 13]!),
        execution_status_source: getStr(rawInts[base + 14]!),
        execution_status_seq: rawInts[base + 15]!,
        execution_status_observed_at: rawInts[base + 16]! < 0 ? null : getStr(rawInts[base + 16]!),
        attention_status: getStr(rawInts[base + 17]!),
        attention_reason: getStr(rawInts[base + 18]!),
        attention_revision: rawInts[base + 19]!,
        attention_changed_at: rawInts[base + 20]! < 0 ? null : getStr(rawInts[base + 20]!),
        title: getStr(rawInts[base + 21]!),
        display_title: getStr(rawInts[base + 22]!),
        custom_title: rawInts[base + 23]! < 0 ? null : getStr(rawInts[base + 23]!),
        heuristic_title: rawInts[base + 24]! < 0 ? null : getStr(rawInts[base + 24]!),
        llm_title: rawInts[base + 25]! < 0 ? null : getStr(rawInts[base + 25]!),
        activity_summary: getStr(rawInts[base + 26]!),
        last_message: getStr(rawInts[base + 27]!),
        last_activity_at: rawInts[base + 28]! < 0 ? null : getStr(rawInts[base + 28]!),
        last_role: getStr(rawInts[base + 29]!),
        controls: ctrl ?? SHARED_EMPTY_CONTROLS,
        runtime_metadata: fm !== undefined ? { fast_mode: fm } : SHARED_EMPTY_RUNTIME_META,
        metadata: SHARED_EMPTY_METADATA,
        archived_at: rawInts[base + 30]! < 0 ? null : getStr(rawInts[base + 30]!),
        updated_at: getStr(rawInts[base + 31]!),
      };
      if (rawInts[base + 32] === 1) {
        item.latest_session_id = rawInts[base + 33]! < 0 ? null : getStr(rawInts[base + 33]!);
      }
      return item;
    };

    const backing: CachedSessionSummaryV2[] = new Array(count);
    let items: CachedSessionSummaryV2[];
    if (count <= 32) {
      for (let i = 0; i < count; i += 1) {
        backing[i] = materializeItemAt(i);
      }
      items = backing;
    } else {
      const eagerCap = 24;
      for (let i = 0; i < eagerCap; i += 1) {
        backing[i] = materializeItemAt(i);
      }
      let allMaterialized = false;
      const ensureAllMaterialized = () => {
        if (allMaterialized) return;
        for (let i = eagerCap; i < count; i += 1) {
          if (backing[i] === undefined) {
            backing[i] = materializeItemAt(i);
          }
        }
        allMaterialized = true;
      };
      const parseIndex = (prop: string | symbol): number => {
        if (typeof prop !== 'string' || prop.length === 0 || prop.length > 7) return -1;
        const c0 = prop.charCodeAt(0);
        if (c0 < 48 || c0 > 57) return -1;
        if (c0 === 48 && prop.length > 1) return -1;
        let n = c0 - 48;
        for (let p = 1; p < prop.length; p += 1) {
          const ch = prop.charCodeAt(p) - 48;
          if (ch < 0 || ch > 9) return -1;
          n = n * 10 + ch;
        }
        return n < count ? n : -1;
      };
      items = new Proxy(backing, {
        get(target, prop, receiver) {
          if (prop === 'length') return target.length;
          const idx = parseIndex(prop);
          if (idx >= 0) {
            let val = target[idx];
            if (val === undefined) {
              val = materializeItemAt(idx);
              target[idx] = val;
            }
            return val;
          }
          return Reflect.get(target, prop, receiver);
        },
        has(target, prop) {
          if (parseIndex(prop) >= 0) return true;
          return Reflect.has(target, prop);
        },
        getOwnPropertyDescriptor(target, prop) {
          const idx = parseIndex(prop);
          if (idx >= 0 && target[idx] === undefined) {
            target[idx] = materializeItemAt(idx);
          }
          return Reflect.getOwnPropertyDescriptor(target, prop);
        },
        ownKeys(target) {
          ensureAllMaterialized();
          return Reflect.ownKeys(target);
        },
      });
    }

    let cachedSet: Set<string> | null = null;
    const lazyLookup: LazySessionIdsLookup = {
      has(sid: string): boolean {
        if (count === 0) return false;
        if (getStr(rawInts[1]!) === sid) return true;
        if (cachedSet) return cachedSet.has(sid);
        if (acp3Ends && acp3Pool) {
          const targetBytes = UTF8_ENCODER.encode(sid);
          const tLen = targetBytes.byteLength;
          for (let i = 1; i < count; i += 1) {
            const sIdx = rawInts[i * PACKED_ROW_INT_STRIDE + 1]!;
            const st = sIdx === 0 ? 0 : acp3Ends[sIdx - 1]!;
            const en = acp3Ends[sIdx]!;
            if (en - st !== tLen) continue;
            let eq = true;
            for (let b = 0; b < tLen; b += 1) {
              if (acp3Pool[st + b] !== targetBytes[b]) {
                eq = false;
                break;
              }
            }
            if (eq) return true;
          }
          return false;
        }
        for (let i = 1; i < count; i += 1) {
          if (getStr(rawInts[i * PACKED_ROW_INT_STRIDE + 1]!) === sid) return true;
        }
        return false;
      },
      toSet(): Set<string> {
        if (!cachedSet) {
          const s = new Set<string>();
          for (let i = 0; i < count; i += 1) {
            s.add(getStr(rawInts[i * PACKED_ROW_INT_STRIDE + 1]!));
          }
          cachedSet = s;
        }
        return new Set(cachedSet);
      },
    };
    LAZY_SESSION_IDS_BY_ARRAY.set(items, lazyLookup);

    let isAllPrimaryDesc: boolean;
    if (typeof raw.allPrimaryDesc === 'boolean') {
      isAllPrimaryDesc = raw.allPrimaryDesc;
    } else {
      isAllPrimaryDesc = true;
      let prevTsRaw = '';
      let prevKind: 0 | 1 | 2 | 3 = 0;
      for (let i = 0; i < count; i += 1) {
        const base = i * PACKED_ROW_INT_STRIDE;
        if (rawInts[base + 10] === 1) {
          isAllPrimaryDesc = false;
          break;
        }
        const curTsRaw =
          rawInts[base + 28]! < 0 ? getStr(rawInts[base + 31]!) : getStr(rawInts[base + 28]!);
        const curKind = getSortableIsoSuffixKind(curTsRaw);
        if (curKind === 0) {
          isAllPrimaryDesc = false;
          break;
        }
        if (i > 0 && (curKind !== prevKind || curTsRaw.length !== prevTsRaw.length || prevTsRaw < curTsRaw)) {
          isAllPrimaryDesc = false;
          break;
        }
        prevTsRaw = curTsRaw;
        prevKind = curKind;
      }
    }
    if (isAllPrimaryDesc) {
      KNOWN_PRIMARY_DESC_SESSION_ARRAYS.add(items);
    }
    return {
      schemaVersion: 2,
      archivedView: raw.archivedView as boolean,
      paginationComplete: raw.paginationComplete as boolean,
      savedAtMs: raw.savedAtMs as number,
      inboxCursor: raw.inboxCursor as string,
      aclToken: raw.aclToken as string,
      items,
    };
  }
  const strs = legacyStrs ?? [];
  if (!Array.isArray(raw.packedRows)) {
    return raw;
  }
  const rows = raw.packedRows as unknown[];
  const items: CachedSessionSummaryV2[] = new Array(rows.length);
  for (let i = 0; i < rows.length; i += 1) {
    const r = rows[i] as PackedSessionRowV2;
    if (!Array.isArray(r) || r.length < 36) return raw;
    const ctrl = r[30];
    const fm = r[31];
    const item: CachedSessionSummaryV2 = {
      space_id: r[0] < 0 ? null : strs[r[0]]!,
      session_id: strs[r[1]]!,
      backend: strs[r[2]]!,
      worker_id: strs[r[3]]!,
      workspace_root: strs[r[4]]!,
      project_name: strs[r[5]]!,
      namespace: strs[r[6]]!,
      mode: strs[r[7]]!,
      runtime_session_ref: strs[r[8]]!,
      status: strs[r[9]]!,
      session_role: r[10] === 1 ? 'subagent' : 'primary',
      parent_session_id: r[11] < 0 ? null : strs[r[11]]!,
      subagent_role: r[12] < 0 ? null : strs[r[12]]!,
      execution_status: strs[r[13]]!,
      execution_status_source: strs[r[14]]!,
      execution_status_seq: r[15],
      execution_status_observed_at: r[16] < 0 ? null : strs[r[16]]!,
      attention_status: strs[r[17]]!,
      attention_reason: strs[r[18]]!,
      attention_revision: r[19],
      attention_changed_at: r[20] < 0 ? null : strs[r[20]]!,
      title: strs[r[21]]!,
      display_title: strs[r[22]]!,
      custom_title: r[23] < 0 ? null : strs[r[23]]!,
      heuristic_title: r[24] < 0 ? null : strs[r[24]]!,
      llm_title: r[25] < 0 ? null : strs[r[25]]!,
      activity_summary: strs[r[26]]!,
      last_message: strs[r[27]]!,
      last_activity_at: r[28] < 0 ? null : strs[r[28]]!,
      last_role: strs[r[29]]!,
      controls: ctrl === 0 ? SHARED_EMPTY_CONTROLS : ctrl,
      runtime_metadata: fm === 0 ? SHARED_EMPTY_RUNTIME_META : { fast_mode: fm },
      metadata: SHARED_EMPTY_METADATA,
      archived_at: r[32] < 0 ? null : strs[r[32]]!,
      updated_at: strs[r[33]]!,
    };
    if (r[34] === 1) {
      item.latest_session_id = r[35] < 0 ? null : strs[r[35]]!;
    }
    items[i] = item;
  }
  return {
    schemaVersion: 2,
    archivedView: raw.archivedView as boolean,
    paginationComplete: raw.paginationComplete as boolean,
    savedAtMs: raw.savedAtMs as number,
    inboxCursor: raw.inboxCursor as string,
    aclToken: raw.aclToken as string,
    items,
  };
}

export function checkWarmCheckpointPrerequisites(params: {
  checkpoint: unknown;
  expectedArchivedView: boolean;
  nowMs?: number;
}): params is {
  checkpoint: CachedInboxCheckpointV2;
  expectedArchivedView: boolean;
  nowMs?: number;
} {
  const cp = params.checkpoint;
  if (!isPlainObject(cp) || cp.schemaVersion !== 2) return false;
  if (cp.archivedView !== params.expectedArchivedView) return false;
  if (cp.paginationComplete !== true) return false;
  if (typeof cp.savedAtMs !== 'number' || !Number.isFinite(cp.savedAtMs)) return false;
  const now = params.nowMs ?? Date.now();
  if (now - cp.savedAtMs > CACHE_TTL_MS) return false;
  if (!isValidParsedInboxCursor(cp.inboxCursor)) return false;
  if (!isAclTokenString(cp.aclToken)) return false;
  if (!Array.isArray(cp.items) || cp.items.length > MAX_SESSIONS_PER_VIEW) return false;
  return true;
}

export type OnlineSessionDeltaDecision =
  | {
      branch: 'O1_reseed_replace';
      reason: 'invalid_or_changed_digest' | 'has_more_true';
    }
  | {
      branch: 'O2_zero_change_keep_sealed';
    }
  | {
      branch: 'O3_memory_dedup_only_keep_sealed';
      dedupedMemoryItems: AgentTimelineItem[];
    };

export function evaluateOnlineSessionDeltaAgainstSealedCache(params: {
  storedTimelineDigest: string;
  currentMemoryItems: readonly AgentTimelineItem[];
  deltaResponse: {
    timeline_digest?: unknown;
    has_more?: unknown;
    items?: readonly AgentTimelineItem[];
  };
}): OnlineSessionDeltaDecision {
  const { storedTimelineDigest, currentMemoryItems, deltaResponse } = params;
  const wireDigest = deltaResponse.timeline_digest;
  if (
    !isTd2DigestString(storedTimelineDigest) ||
    !isTd2DigestString(wireDigest) ||
    wireDigest !== storedTimelineDigest
  ) {
    return { branch: 'O1_reseed_replace', reason: 'invalid_or_changed_digest' };
  }
  if (deltaResponse.has_more === true || deltaResponse.has_more !== false) {
    return { branch: 'O1_reseed_replace', reason: 'has_more_true' };
  }
  const incoming = Array.isArray(deltaResponse.items) ? deltaResponse.items : [];
  if (incoming.length === 0) {
    return { branch: 'O2_zero_change_keep_sealed' };
  }
  // O3: Same td2_ digest, has_more === false, items.length > 0 (legacy revised assistant replay):
  // Deduplicate by unique seq in live memory ONLY; 0 physical delete, 0 disk write, 0 re-seed!
  const bySeq = new Map<number, AgentTimelineItem>();
  for (const item of currentMemoryItems) {
    bySeq.set(Number(item.seq), item);
  }
  for (const item of incoming) {
    bySeq.set(Number(item.seq), item);
  }
  const dedupedMemoryItems = Array.from(bySeq.values()).sort(
    (a, b) => Number(a.seq) - Number(b.seq),
  );
  return {
    branch: 'O3_memory_dedup_only_keep_sealed',
    dedupedMemoryItems,
  };
}

export function evaluateQuarantineSurvivorValidation(params: {
  storedTimelineDigest: string;
  validationResponse: {
    items?: unknown;
    has_more?: unknown;
    timeline_digest?: unknown;
  };
}): boolean {
  const { storedTimelineDigest, validationResponse } = params;
  if (!isTd2DigestString(storedTimelineDigest)) return false;
  if (!Array.isArray(validationResponse.items) || validationResponse.items.length !== 0) {
    // Strict zero-delta admission in Branch B quarantine validation: items.length > 0 ALWAYS rejects!
    return false;
  }
  if (validationResponse.has_more !== false) return false;
  if (
    !isTd2DigestString(validationResponse.timeline_digest) ||
    validationResponse.timeline_digest !== storedTimelineDigest
  ) {
    return false;
  }
  return true;
}

export function extractExplicitNextAfterCursor(response: {
  next_after_cursor?: unknown;
}): string | undefined {
  // Never truthy-coalesce `|| timelineCursorForItems(...)` over explicit ""!
  if (response.next_after_cursor !== undefined && typeof response.next_after_cursor === 'string') {
    return response.next_after_cursor;
  }
  return undefined;
}

// ============================================================================
// High-Level Encrypted Scope Storage Operations (Write/Hydrate/Evict/Quarantine)
// ============================================================================

export async function persistInboxCheckpointInScope(params: {
  sourceOwner: SourceOwnerV2;
  archivedView: boolean;
  paginationComplete: boolean;
  inboxCursor: string;
  aclToken: string;
  continuityToken?: string;
  rawSessions: readonly unknown[];
  expandedRegrantPage?: unknown;
  allowRawServerFastMode?: boolean;
  nowMs?: number;
  idbFactory?: IDBFactory;
}): Promise<{ persisted: boolean; manifestRev: number; effectiveItems: CachedSessionSummaryV2[] }> {
  const nowMs = params.nowMs ?? Date.now();
  const S = params.sourceOwner.scopeHash;
  const canonicalScope = buildCanonicalScope(
    params.sourceOwner.normalizedOrigin,
    params.sourceOwner.userId,
    params.sourceOwner.spaceId,
  );
  const logicalKey = params.archivedView ? 'inbox:archived' : 'inbox:active';

  return withSharedL1SharedL2(S, async () => {
    const dbRead = await openReadonlyCacheDb(params.idbFactory);
    let metaSnap: CacheMetaV2;
    let keyring: StoredKeyringV2 | null = null;
    let manRow: EncryptedRecordRowV2 | undefined;
    let cpRow: EncryptedRecordRowV2 | undefined;
    try {
      const tx = dbRead.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawM, rawKr] = await Promise.all([
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx);
      metaSnap = normalizeCacheMeta(rawM);
      if (
        !matchesProducerFence(metaSnap, params.sourceOwner) ||
        !matchesScopeEpoch(metaSnap, params.sourceOwner) ||
        metaSnap.corruptDisabledScopes[S] ||
        !isValidStoredKeyring(rawKr)
      ) {
        return { persisted: false, manifestRev: metaSnap.liveManifestRevByScope[S] ?? 0, effectiveItems: [] };
      }
      keyring = rawKr;
      const scopeEpoch = params.sourceOwner.startScopeEpoch;
      const [manRecId, cpRecId] = await Promise.all([
        deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'manifest'),
        deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, logicalKey),
      ]);
      const tx2 = dbRead.transaction([RO_STORE_RECORDS], 'readonly');
      [manRow, cpRow] = await Promise.all([
        idbReq(tx2.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(S, manRecId))),
        idbReq(tx2.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(S, cpRecId))),
      ]);
      await idbTxComplete(tx2);
    } finally {
      dbRead.close();
    }

    if (!keyring) return { persisted: false, manifestRev: 0, effectiveItems: [] };
    const scopeEpoch = params.sourceOwner.startScopeEpoch;
    let manifest = createDefaultScopeManifest(scopeEpoch, params.continuityToken ?? '');
    if (manRow) {
      try {
        const dec = await decryptBusinessJsonRecord<ScopeManifestV2>({
          keyring,
          canonicalScope,
          scopeEpoch,
          canonicalLogicalKey: 'manifest',
          row: manRow,
        });
        if (!isValidScopeManifest(dec, scopeEpoch)) {
          return { persisted: false, manifestRev: 0, effectiveItems: [] };
        }
        manifest = dec;
      } catch {
        return { persisted: false, manifestRev: 0, effectiveItems: [] };
      }
    }

    // Criterion 1 & semantic validation: > 5,000 items or invalid row -> reject & physically remove view checkpoint!
    const projected =
      params.paginationComplete &&
      params.rawSessions.length <= MAX_SESSIONS_PER_VIEW &&
      (params.rawSessions.length === 0
        ? params.inboxCursor === '' || isValidParsedInboxCursor(params.inboxCursor)
        : isValidParsedInboxCursor(params.inboxCursor)) &&
      isAclTokenString(params.aclToken)
        ? projectSessionBatchForCache(params.rawSessions, {
            allowRawServerFastMode: params.allowRawServerFastMode,
          })
        : null;

    if (!projected || (params.rawSessions.length === 0 && params.inboxCursor === '')) {
      // Physically delete checkpoint record & manifest reference if invalid, > 5000, or empty cold cursor=""!
      const cpRecId = await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, logicalKey);
      const nextMan: ScopeManifestV2 = {
        ...manifest,
        manifestRev: manifest.manifestRev + 1,
        ...(params.continuityToken ? { continuityToken: params.continuityToken } : {}),
        ...(params.archivedView
          ? { archivedCheckpointRecordId: null, archivedCheckpointHeader: null }
          : { activeCheckpointRecordId: null, activeCheckpointHeader: null }),
        savedAtMs: nowMs,
      };
      const nextManRow = await encryptBusinessJsonRecord({
        keyring,
        canonicalScope,
        scopeHash: S,
        scopeEpoch,
        canonicalLogicalKey: 'manifest',
        encRev: (manRow?.encRev ?? 0) + 1,
        payload: nextMan,
        savedAtMs: nowMs,
      });
      const dbDel = await openReadonlyCacheDb(params.idbFactory);
      try {
        const wTx = dbDel.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
        const krW = wTx.objectStore(RO_STORE_KEYRINGS);
        const recW = wTx.objectStore(RO_STORE_RECORDS);
        const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
        if (
          !matchesProducerFence(curMeta, params.sourceOwner) ||
          !matchesScopeEpoch(curMeta, params.sourceOwner) ||
          (curMeta.liveManifestRevByScope[S] ?? 0) !== manifest.manifestRev
        ) {
          wTx.abort();
          await idbTxComplete(wTx).catch(() => undefined);
          return { persisted: false, manifestRev: manifest.manifestRev, effectiveItems: [] };
        }
        recW.delete(buildRecordPrimaryKey(S, cpRecId));
        recW.put(nextManRow);
        curMeta.liveManifestRevByScope[S] = nextMan.manifestRev;
        krW.put(curMeta, RO_KEY_META);
        await idbTxComplete(wTx);
        return { persisted: false, manifestRev: nextMan.manifestRev, effectiveItems: [] };
      } finally {
        dbDel.close();
      }
    }

    // Compute parent-child edges and evaluate 5-condition A -> B -> A re-grant on ACL tombstones!
    const edges: Array<{ childHash: string; parentHash: string }> = [];
    const sessionHashes = new Map<string, string>();
    for (const s of projected) {
      const ch = await deriveSessionHash(keyring.hmacKey, canonicalScope, s.session_id);
      sessionHashes.set(s.session_id, ch);
      if (s.parent_session_id) {
        const ph = await deriveSessionHash(keyring.hmacKey, canonicalScope, s.parent_session_id);
        edges.push({ childHash: ch, parentHash: ph });
      }
    }
    recordParentChildHashesInMeta(metaSnap, S, edges);

    const nextAclTombstones: Record<string, AclRevokedTombstoneEntryV2> = {
      ...manifest.aclRevokedSessionTombstones,
    };
    const nextManifestRevCandidate = manifest.manifestRev + 1;
    if (params.expandedRegrantPage !== undefined) {
      const regrantOwner: SourceOwnerV2 = {
        ...params.sourceOwner,
        reqStartManifestRev: Math.max(params.sourceOwner.reqStartManifestRev, manifest.manifestRev),
      };
      // Check every session in projected AND any excluded session hash if page has authorized_session_ids
      for (const s of projected) {
        const sHash = sessionHashes.get(s.session_id)!;
        if (!nextAclTombstones[sHash]) continue;
        const dec = await evaluateSessionAclTombstoneRegrant({
          meta: metaSnap,
          manifest,
          stageAReadManifestRev: manifest.manifestRev,
          sourceOwner: regrantOwner,
          sessionHash: sHash,
          sessionId: s.session_id,
          httpStatus: 200,
          page: params.expandedRegrantPage,
        });
        if (dec.outcome === 'r_allow_release_tombstone') {
          delete nextAclTombstones[sHash];
        } else if (dec.outcome === 'r_deny_keep_blocked' && dec.upgradeProofToInboxToken) {
          nextAclTombstones[sHash] = {
            revokedAtManifestRev: nextManifestRevCandidate,
            revocationProofKind: 'inbox_token',
            revokedTokenDigest: dec.upgradeProofToInboxToken.revokedTokenDigest,
          };
        }
      }
      if (
        isPlainObject(params.expandedRegrantPage) &&
        isAclTokenString(params.expandedRegrantPage.acl_token) &&
        hasValidExpandedAuthSet(params.expandedRegrantPage)
      ) {
        const freshDigest = await sha256Utf8Hex(params.expandedRegrantPage.acl_token);
        const presentHashes = new Set<string>();
        for (const authSid of params.expandedRegrantPage.authorized_session_ids) {
          presentHashes.add(await deriveSessionHash(keyring.hmacKey, canonicalScope, authSid));
        }
        for (const [tHash, tEntry] of Object.entries(nextAclTombstones)) {
          if (
            !presentHashes.has(tHash) &&
            tEntry.revocationProofKind === 'concrete_error_no_token'
          ) {
            nextAclTombstones[tHash] = {
              revokedAtManifestRev: nextManifestRevCandidate,
              revocationProofKind: 'inbox_token',
              revokedTokenDigest: freshDigest,
            };
          }
        }
      }
    }

    const cleanItems = projected.filter((s) => {
      const sHash = sessionHashes.get(s.session_id)!;
      if (isSessionOrAncestorPrivacyDeleted(metaSnap, S, sHash)) return false;
      if (nextAclTombstones[sHash]) return false;
      return true;
    });

    const sortedCleanItems = sortSessionsCanonicalDesc(cleanItems);
    const cpPayload: CachedInboxCheckpointV2 = {
      schemaVersion: 2,
      archivedView: params.archivedView,
      paginationComplete: true,
      savedAtMs: nowMs,
      inboxCursor: params.inboxCursor,
      aclToken: params.aclToken,
      items: sortedCleanItems,
    };
    const nextCpRow = await encryptBusinessJsonRecord({
      keyring,
      canonicalScope,
      scopeHash: S,
      scopeEpoch,
      canonicalLogicalKey: logicalKey,
      encRev: (cpRow?.encRev ?? 0) + 1,
      payload: packInboxCheckpointForStorage(cpPayload),
      savedAtMs: nowMs,
    });

    const headerHint: CachedCheckpointHeaderHintV2 = {
      inboxCursor: params.inboxCursor,
      aclToken: params.aclToken,
      savedAtMs: nowMs,
    };
    const nextManifest: ScopeManifestV2 = {
      ...manifest,
      manifestRev: nextManifestRevCandidate,
      aclRevokedSessionTombstones: nextAclTombstones,
      ...(params.continuityToken ? { continuityToken: params.continuityToken } : {}),
      ...(params.archivedView
        ? { archivedCheckpointRecordId: nextCpRow.recordId, archivedCheckpointHeader: headerHint }
        : { activeCheckpointRecordId: nextCpRow.recordId, activeCheckpointHeader: headerHint }),
      savedAtMs: nowMs,
    };
    const nextManRow = await encryptBusinessJsonRecord({
      keyring,
      canonicalScope,
      scopeHash: S,
      scopeEpoch,
      canonicalLogicalKey: 'manifest',
      encRev: (manRow?.encRev ?? 0) + 1,
      payload: nextManifest,
      savedAtMs: nowMs,
    });

    const dbW = await openReadonlyCacheDb(params.idbFactory);
    try {
      const wTx = dbW.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krW = wTx.objectStore(RO_STORE_KEYRINGS);
      const recW = wTx.objectStore(RO_STORE_RECORDS);
      const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
      if (
        !matchesProducerFence(curMeta, params.sourceOwner) ||
        !matchesScopeEpoch(curMeta, params.sourceOwner) ||
        (curMeta.liveManifestRevByScope[S] ?? 0) !== manifest.manifestRev
      ) {
        wTx.abort();
        await idbTxComplete(wTx).catch(() => undefined);
        return { persisted: false, manifestRev: manifest.manifestRev, effectiveItems: [] };
      }

      recordParentChildHashesInMeta(curMeta, S, edges);
      const evictedScopes = touchScopeInLruMeta(
        curMeta,
        S,
        params.sourceOwner.spaceId,
        nowMs,
      );
      for (const evS of evictedScopes) {
        wipeScopePrimaryKeyRangeInTx(recW, curMeta, evS, [], true);
        metricsState.adminDeletes += 1;
      }

      recW.put(nextCpRow);
      recW.put(nextManRow);
      metricsState.businessWrites += 2;
      curMeta.liveManifestRevByScope[S] = nextManifest.manifestRev;
      krW.put(curMeta, RO_KEY_META);
      await idbTxComplete(wTx);
      return { persisted: true, manifestRev: nextManifest.manifestRev, effectiveItems: sortedCleanItems };
    } finally {
      dbW.close();
    }
  });
}

export async function persistTimelineInScope(params: {
  sourceOwner: SourceOwnerV2;
  sessionId: string;
  parentSessionId?: string | null;
  rawItems: readonly unknown[];
  isSingleFullSessionSync: boolean;
  hasMore: boolean;
  timelineDigest?: unknown;
  nextAfterSeq?: number;
  nextAfterCursor?: string;
  nowMs?: number;
  countAsFreshRefillWrite?: boolean;
  idbFactory?: IDBFactory;
}): Promise<{
  persisted: boolean;
  sealedComplete: boolean;
  evictedOversize: boolean;
  manifestRev: number;
}> {
  const nowMs = params.nowMs ?? Date.now();
  const S = params.sourceOwner.scopeHash;
  const canonicalScope = buildCanonicalScope(
    params.sourceOwner.normalizedOrigin,
    params.sourceOwner.userId,
    params.sourceOwner.spaceId,
  );
  const logicalKey = `timeline:${params.sessionId}`;

  return withSharedL1SharedL2(S, async () => {
    const dbRead = await openReadonlyCacheDb(params.idbFactory);
    let metaSnap: CacheMetaV2;
    let keyring: StoredKeyringV2 | null = null;
    let manRow: EncryptedRecordRowV2 | undefined;
    let tlRow: EncryptedRecordRowV2 | undefined;
    try {
      const tx = dbRead.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawM, rawKr] = await Promise.all([
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx);
      metaSnap = normalizeCacheMeta(rawM);
      if (
        !matchesProducerFence(metaSnap, params.sourceOwner) ||
        !matchesScopeEpoch(metaSnap, params.sourceOwner) ||
        metaSnap.corruptDisabledScopes[S] ||
        !isValidStoredKeyring(rawKr)
      ) {
        return {
          persisted: false,
          sealedComplete: false,
          evictedOversize: false,
          manifestRev: metaSnap.liveManifestRevByScope[S] ?? 0,
        };
      }
      keyring = rawKr;
      const scopeEpoch = params.sourceOwner.startScopeEpoch;
      const [manRecId, tlRecId] = await Promise.all([
        deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'manifest'),
        deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, logicalKey),
      ]);
      const tx2 = dbRead.transaction([RO_STORE_RECORDS], 'readonly');
      [manRow, tlRow] = await Promise.all([
        idbReq(tx2.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(S, manRecId))),
        idbReq(tx2.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(S, tlRecId))),
      ]);
      await idbTxComplete(tx2);
    } finally {
      dbRead.close();
    }

    if (!keyring) {
      return { persisted: false, sealedComplete: false, evictedOversize: false, manifestRev: 0 };
    }
    const scopeEpoch = params.sourceOwner.startScopeEpoch;
    let manifest = createDefaultScopeManifest(scopeEpoch);
    if (manRow) {
      try {
        const dec = await decryptBusinessJsonRecord<ScopeManifestV2>({
          keyring,
          canonicalScope,
          scopeEpoch,
          canonicalLogicalKey: 'manifest',
          row: manRow,
        });
        if (!isValidScopeManifest(dec, scopeEpoch)) {
          return { persisted: false, sealedComplete: false, evictedOversize: false, manifestRev: 0 };
        }
        manifest = dec;
      } catch {
        return { persisted: false, sealedComplete: false, evictedOversize: false, manifestRev: 0 };
      }
    }

    const sessionHash = await deriveSessionHash(keyring.hmacKey, canonicalScope, params.sessionId);
    const edges: Array<{ childHash: string; parentHash: string }> = [];
    if (params.parentSessionId && params.parentSessionId !== params.sessionId) {
      const parentHash = await deriveSessionHash(
        keyring.hmacKey,
        canonicalScope,
        params.parentSessionId,
      );
      edges.push({ childHash: sessionHash, parentHash });
    }
    recordParentChildHashesInMeta(metaSnap, S, edges);
    if (
      isSessionOrAncestorPrivacyDeleted(metaSnap, S, sessionHash) ||
      Boolean(manifest.aclRevokedSessionTombstones[sessionHash])
    ) {
      return {
        persisted: false,
        sealedComplete: false,
        evictedOversize: false,
        manifestRev: manifest.manifestRev,
      };
    }

    // Whole-batch timeline projection check
    const projectedItems: CachedTimelineItemV2[] = [];
    for (const rawIt of params.rawItems) {
      const proj = projectTimelineItemForCache(rawIt);
      if (!proj || proj.session_id !== params.sessionId) {
        return {
          persisted: false,
          sealedComplete: false,
          evictedOversize: false,
          manifestRev: manifest.manifestRev,
        };
      }
      projectedItems.push(proj);
    }

    const trimmed = trimTimelineForCacheBounds(projectedItems);
    if (trimmed.evictEntirely) {
      // Criterion 5: Latest single item > 262,144 B -> physically remove timeline record & manifest entry!
      const tlRecId = await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, logicalKey);
      const nextTls = { ...manifest.timelinesBySessionId };
      delete nextTls[params.sessionId];
      const nextMan: ScopeManifestV2 = {
        ...manifest,
        manifestRev: manifest.manifestRev + 1,
        timelinesBySessionId: nextTls,
        savedAtMs: nowMs,
      };
      const nextManRow = await encryptBusinessJsonRecord({
        keyring,
        canonicalScope,
        scopeHash: S,
        scopeEpoch,
        canonicalLogicalKey: 'manifest',
        encRev: (manRow?.encRev ?? 0) + 1,
        payload: nextMan,
        savedAtMs: nowMs,
      });
      const dbEv = await openReadonlyCacheDb(params.idbFactory);
      try {
        const wTx = dbEv.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
        const krW = wTx.objectStore(RO_STORE_KEYRINGS);
        const recW = wTx.objectStore(RO_STORE_RECORDS);
        const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
        if (
          !matchesProducerFence(curMeta, params.sourceOwner) ||
          !matchesScopeEpoch(curMeta, params.sourceOwner) ||
          (curMeta.liveManifestRevByScope[S] ?? 0) !== manifest.manifestRev
        ) {
          wTx.abort();
          await idbTxComplete(wTx).catch(() => undefined);
          return {
            persisted: false,
            sealedComplete: false,
            evictedOversize: true,
            manifestRev: manifest.manifestRev,
          };
        }
        recW.delete(buildRecordPrimaryKey(S, tlRecId));
        recW.put(nextManRow);
        curMeta.liveManifestRevByScope[S] = nextMan.manifestRev;
        krW.put(curMeta, RO_KEY_META);
        await idbTxComplete(wTx);
        return {
          persisted: false,
          sealedComplete: false,
          evictedOversize: true,
          manifestRev: nextMan.manifestRev,
        };
      } finally {
        dbEv.close();
      }
    }

    const hasOlder = Boolean(params.hasMore || trimmed.trimmedOlder);
    const validTd2 = isTd2DigestString(params.timelineDigest);
    // Sole sealedComplete write path: single GET /api/sync/session/{id}?after_seq=0&limit=200 (cursor="") with td2_ digest, has_more===false, and hasOlder===false!
    const sealedComplete = Boolean(
      params.isSingleFullSessionSync && !hasOlder && validTd2,
    );
    const storedMaxSeq =
      params.nextAfterSeq ??
      (trimmed.retained.length > 0 ? trimmed.retained[trimmed.retained.length - 1]!.seq : 0);
    const storedValidationCursor = sealedComplete ? (params.nextAfterCursor ?? '') : '';
    const storedTimelineDigest = sealedComplete ? (params.timelineDigest as string) : '';

    // Oldest retained pair sorted by (created_at ASC, seq ASC) for Criterion 3 history query!
    const byCreatedAsc = [...trimmed.retained].sort((a, b) => {
      const cCmp = compareMicrosecondTimestamps(a.created_at, b.created_at);
      return cCmp !== 0 ? cCmp : a.seq - b.seq;
    });
    const oldest = byCreatedAsc[0];

    const recordPayload: CachedTimelineRecordV2 = {
      schemaVersion: 2,
      sessionId: params.sessionId,
      savedAtMs: nowMs,
      sealedComplete,
      hasOlder,
      storedTimelineDigest,
      storedMaxSeq,
      storedValidationCursor,
      oldestCreatedAt: oldest?.created_at ?? '',
      oldestSeq: oldest?.seq ?? 0,
      items: trimmed.retained,
    };

    const nextTlRow = await encryptBusinessJsonRecord({
      keyring,
      canonicalScope,
      scopeHash: S,
      scopeEpoch,
      canonicalLogicalKey: logicalKey,
      encRev: (tlRow?.encRev ?? 0) + 1,
      payload: recordPayload,
      savedAtMs: nowMs,
    });

    // Criterion 2: Per-scope 20-timeline LRU cap!
    const nextTimelines: Record<string, TimelineInventoryItemV2> = {
      ...manifest.timelinesBySessionId,
      [params.sessionId]: {
        sessionId: params.sessionId,
        sessionHash,
        recordId: nextTlRow.recordId,
        lastAccessedAtMs: nowMs,
        savedAtMs: nowMs,
        sealedComplete,
        hasOlder,
        storedTimelineDigest,
        storedMaxSeq,
        storedValidationCursor,
        oldestCreatedAt: recordPayload.oldestCreatedAt,
        oldestSeq: recordPayload.oldestSeq,
      },
    };
    const lruEvictedRecordPks: string[] = [];
    const entries = Object.values(nextTimelines).sort(
      (a, b) => a.lastAccessedAtMs - b.lastAccessedAtMs,
    );
    while (entries.length > MAX_TIMELINES_PER_SCOPE) {
      const victim = entries.shift()!;
      delete nextTimelines[victim.sessionId];
      lruEvictedRecordPks.push(buildRecordPrimaryKey(S, victim.recordId));
    }

    const nextQuarantined = { ...manifest.quarantinedTimelines };
    delete nextQuarantined[params.sessionId];

    const nextManifest: ScopeManifestV2 = {
      ...manifest,
      manifestRev: manifest.manifestRev + 1,
      timelinesBySessionId: nextTimelines,
      quarantinedTimelines: nextQuarantined,
      savedAtMs: nowMs,
    };
    const nextManRow = await encryptBusinessJsonRecord({
      keyring,
      canonicalScope,
      scopeHash: S,
      scopeEpoch,
      canonicalLogicalKey: 'manifest',
      encRev: (manRow?.encRev ?? 0) + 1,
      payload: nextManifest,
      savedAtMs: nowMs,
    });

    const dbW = await openReadonlyCacheDb(params.idbFactory);
    try {
      const wTx = dbW.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krW = wTx.objectStore(RO_STORE_KEYRINGS);
      const recW = wTx.objectStore(RO_STORE_RECORDS);
      const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
      if (
        !matchesProducerFence(curMeta, params.sourceOwner) ||
        !matchesScopeEpoch(curMeta, params.sourceOwner) ||
        (curMeta.liveManifestRevByScope[S] ?? 0) !== manifest.manifestRev
      ) {
        wTx.abort();
        await idbTxComplete(wTx).catch(() => undefined);
        return {
          persisted: false,
          sealedComplete: false,
          evictedOversize: false,
          manifestRev: manifest.manifestRev,
        };
      }
      recordParentChildHashesInMeta(curMeta, S, edges);
      const evictedScopes = touchScopeInLruMeta(curMeta, S, params.sourceOwner.spaceId, nowMs);
      for (const evS of evictedScopes) {
        wipeScopePrimaryKeyRangeInTx(recW, curMeta, evS, [], true);
        metricsState.adminDeletes += 1;
      }
      for (const pk of lruEvictedRecordPks) {
        recW.delete(pk);
        metricsState.adminDeletes += 1;
      }
      recW.put(nextTlRow);
      recW.put(nextManRow);
      metricsState.businessWrites += 2;
      if (params.countAsFreshRefillWrite) {
        metricsState.freshContentWrites += 1;
      }
      curMeta.liveManifestRevByScope[S] = nextManifest.manifestRev;
      krW.put(curMeta, RO_KEY_META);
      await idbTxComplete(wTx);
      return {
        persisted: true,
        sealedComplete,
        evictedOversize: false,
        manifestRev: nextManifest.manifestRev,
      };
    } finally {
      dbW.close();
    }
  });
}

export async function transitionScopeToBranchBQuarantineTx(params: {
  sourceOwner: SourceOwnerV2;
  authorizedSessionIdsOnFirstPage: readonly string[];
  opId?: string;
  nowMs?: number;
  idbFactory?: IDBFactory;
}): Promise<{
  committed: boolean;
  quarantinedBySessionId: Record<string, QuarantinedTimelineMetaV2>;
  manifestRev: number;
}> {
  const nowMs = params.nowMs ?? Date.now();
  const S = params.sourceOwner.scopeHash;
  const canonicalScope = buildCanonicalScope(
    params.sourceOwner.normalizedOrigin,
    params.sourceOwner.userId,
    params.sourceOwner.spaceId,
  );
  const authSet = new Set(params.authorizedSessionIdsOnFirstPage);

  return withSharedL1SharedL2(S, async () => {
    const dbRead = await openReadonlyCacheDb(params.idbFactory);
    let metaSnap: CacheMetaV2;
    let keyring: StoredKeyringV2 | null = null;
    let manRow: EncryptedRecordRowV2 | undefined;
    try {
      const tx = dbRead.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawM, rawKr] = await Promise.all([
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx);
      metaSnap = normalizeCacheMeta(rawM);
      if (
        !matchesProducerFence(metaSnap, params.sourceOwner) ||
        !matchesScopeEpoch(metaSnap, params.sourceOwner) ||
        !isValidStoredKeyring(rawKr)
      ) {
        return { committed: false, quarantinedBySessionId: {}, manifestRev: 0 };
      }
      keyring = rawKr;
      const scopeEpoch = params.sourceOwner.startScopeEpoch;
      const manRecId = await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'manifest');
      const tx2 = dbRead.transaction([RO_STORE_RECORDS], 'readonly');
      manRow = await idbReq(tx2.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(S, manRecId)));
      await idbTxComplete(tx2);
    } finally {
      dbRead.close();
    }

    if (!keyring || !manRow) {
      return { committed: false, quarantinedBySessionId: {}, manifestRev: 0 };
    }
    const scopeEpoch = params.sourceOwner.startScopeEpoch;
    const manifest = await decryptBusinessJsonRecord<ScopeManifestV2>({
      keyring,
      canonicalScope,
      scopeEpoch,
      canonicalLogicalKey: 'manifest',
      row: manRow,
    });

    const pksToDelete: string[] = [];
    if (manifest.activeCheckpointRecordId) {
      pksToDelete.push(buildRecordPrimaryKey(S, manifest.activeCheckpointRecordId));
    }
    if (manifest.archivedCheckpointRecordId) {
      pksToDelete.push(buildRecordPrimaryKey(S, manifest.archivedCheckpointRecordId));
    }
    const actRecId = await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'inbox:active');
    const arcRecId = await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'inbox:archived');
    pksToDelete.push(buildRecordPrimaryKey(S, actRecId), buildRecordPrimaryKey(S, arcRecId));

    const nextQuarantined: Record<string, QuarantinedTimelineMetaV2> = {};
    // Support resuming an already-quarantined scope on second-view interruption!
    for (const [sid, existingQ] of Object.entries(manifest.quarantinedTimelines)) {
      if (
        authSet.has(sid) &&
        isTd2DigestString(existingQ.storedTimelineDigest) &&
        !isSessionOrAncestorPrivacyDeleted(metaSnap, S, existingQ.sessionHash)
      ) {
        nextQuarantined[sid] = existingQ;
      } else {
        pksToDelete.push(buildRecordPrimaryKey(S, existingQ.recordId));
      }
    }
    for (const [sid, tlMeta] of Object.entries(manifest.timelinesBySessionId)) {
      if (
        authSet.has(sid) &&
        tlMeta.sealedComplete === true &&
        tlMeta.hasOlder === false &&
        isTd2DigestString(tlMeta.storedTimelineDigest) &&
        nowMs - tlMeta.savedAtMs <= CACHE_TTL_MS &&
        !isSessionOrAncestorPrivacyDeleted(metaSnap, S, tlMeta.sessionHash)
      ) {
        nextQuarantined[sid] = {
          sessionId: sid,
          sessionHash: tlMeta.sessionHash,
          recordId: tlMeta.recordId,
          storedTimelineDigest: tlMeta.storedTimelineDigest,
          storedMaxSeq: tlMeta.storedMaxSeq,
          storedValidationCursor: tlMeta.storedValidationCursor,
          savedAtMs: tlMeta.savedAtMs,
        };
      } else {
        pksToDelete.push(buildRecordPrimaryKey(S, tlMeta.recordId));
      }
    }

    const nextManifest: ScopeManifestV2 = {
      ...manifest,
      manifestRev: manifest.manifestRev + 1,
      activeCheckpointRecordId: null,
      archivedCheckpointRecordId: null,
      activeCheckpointHeader: null,
      archivedCheckpointHeader: null,
      timelinesBySessionId: {},
      quarantinedTimelines: nextQuarantined,
      lastOpId: params.opId ?? `branch-b-q-${randomHex(8)}`,
      savedAtMs: nowMs,
    };
    const nextManRow = await encryptBusinessJsonRecord({
      keyring,
      canonicalScope,
      scopeHash: S,
      scopeEpoch,
      canonicalLogicalKey: 'manifest',
      encRev: manRow.encRev + 1,
      payload: nextManifest,
      savedAtMs: nowMs,
    });

    const dbW = await openReadonlyCacheDb(params.idbFactory);
    try {
      const wTx = dbW.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krW = wTx.objectStore(RO_STORE_KEYRINGS);
      const recW = wTx.objectStore(RO_STORE_RECORDS);
      const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
      if (
        !matchesProducerFence(curMeta, params.sourceOwner) ||
        !matchesScopeEpoch(curMeta, params.sourceOwner) ||
        (curMeta.liveManifestRevByScope[S] ?? 0) !== manifest.manifestRev
      ) {
        wTx.abort();
        await idbTxComplete(wTx).catch(() => undefined);
        return { committed: false, quarantinedBySessionId: {}, manifestRev: manifest.manifestRev };
      }
      for (const pk of dedupStrings(pksToDelete)) {
        recW.delete(pk);
        metricsState.adminDeletes += 1;
      }
      recW.put(nextManRow);
      metricsState.businessWrites += 1;
      curMeta.liveManifestRevByScope[S] = nextManifest.manifestRev;
      krW.put(curMeta, RO_KEY_META);
      await idbTxComplete(wTx);
      return {
        committed: true,
        quarantinedBySessionId: nextQuarantined,
        manifestRev: nextManifest.manifestRev,
      };
    } finally {
      dbW.close();
    }
  });
}

export async function promoteValidatedQuarantineSurvivorsTx(params: {
  sourceOwner: SourceOwnerV2;
  validatedSessionIds: readonly string[];
  continuityToken: string;
  nowMs?: number;
  idbFactory?: IDBFactory;
}): Promise<{ promotedCount: number; manifestRev: number }> {
  const nowMs = params.nowMs ?? Date.now();
  const S = params.sourceOwner.scopeHash;
  const canonicalScope = buildCanonicalScope(
    params.sourceOwner.normalizedOrigin,
    params.sourceOwner.userId,
    params.sourceOwner.spaceId,
  );
  const validSet = new Set(params.validatedSessionIds);

  return withSharedL1SharedL2(S, async () => {
    const dbRead = await openReadonlyCacheDb(params.idbFactory);
    let metaSnap: CacheMetaV2;
    let keyring: StoredKeyringV2 | null = null;
    let manRow: EncryptedRecordRowV2 | undefined;
    try {
      const tx = dbRead.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawM, rawKr] = await Promise.all([
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx);
      metaSnap = normalizeCacheMeta(rawM);
      if (
        !matchesProducerFence(metaSnap, params.sourceOwner) ||
        !matchesScopeEpoch(metaSnap, params.sourceOwner) ||
        !isValidStoredKeyring(rawKr)
      ) {
        return { promotedCount: 0, manifestRev: 0 };
      }
      keyring = rawKr;
      const scopeEpoch = params.sourceOwner.startScopeEpoch;
      const manRecId = await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'manifest');
      const tx2 = dbRead.transaction([RO_STORE_RECORDS], 'readonly');
      manRow = await idbReq(tx2.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(S, manRecId)));
      await idbTxComplete(tx2);
    } finally {
      dbRead.close();
    }

    if (!keyring || !manRow) return { promotedCount: 0, manifestRev: 0 };
    const scopeEpoch = params.sourceOwner.startScopeEpoch;
    const manifest = await decryptBusinessJsonRecord<ScopeManifestV2>({
      keyring,
      canonicalScope,
      scopeEpoch,
      canonicalLogicalKey: 'manifest',
      row: manRow,
    });

    const nextTimelines: Record<string, TimelineInventoryItemV2> = {
      ...manifest.timelinesBySessionId,
    };
    const rejectedPks: string[] = [];
    let promotedCount = 0;

    for (const [sid, qMeta] of Object.entries(manifest.quarantinedTimelines)) {
      if (
        validSet.has(sid) &&
        !isSessionOrAncestorPrivacyDeleted(metaSnap, S, qMeta.sessionHash)
      ) {
        nextTimelines[sid] = {
          sessionId: sid,
          sessionHash: qMeta.sessionHash,
          recordId: qMeta.recordId,
          lastAccessedAtMs: nowMs,
          savedAtMs: qMeta.savedAtMs,
          sealedComplete: true,
          hasOlder: false,
          storedTimelineDigest: qMeta.storedTimelineDigest,
          storedMaxSeq: qMeta.storedMaxSeq,
          storedValidationCursor: qMeta.storedValidationCursor,
          oldestCreatedAt: '',
          oldestSeq: 0,
        };
        promotedCount += 1;
      } else {
        rejectedPks.push(buildRecordPrimaryKey(S, qMeta.recordId));
      }
    }

    const nextManifest: ScopeManifestV2 = {
      ...manifest,
      manifestRev: manifest.manifestRev + 1,
      continuityToken: params.continuityToken,
      timelinesBySessionId: nextTimelines,
      quarantinedTimelines: {},
      savedAtMs: nowMs,
    };
    const nextManRow = await encryptBusinessJsonRecord({
      keyring,
      canonicalScope,
      scopeHash: S,
      scopeEpoch,
      canonicalLogicalKey: 'manifest',
      encRev: manRow.encRev + 1,
      payload: nextManifest,
      savedAtMs: nowMs,
    });

    const dbW = await openReadonlyCacheDb(params.idbFactory);
    try {
      const wTx = dbW.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krW = wTx.objectStore(RO_STORE_KEYRINGS);
      const recW = wTx.objectStore(RO_STORE_RECORDS);
      const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
      if (
        !matchesProducerFence(curMeta, params.sourceOwner) ||
        !matchesScopeEpoch(curMeta, params.sourceOwner) ||
        (curMeta.liveManifestRevByScope[S] ?? 0) !== manifest.manifestRev
      ) {
        wTx.abort();
        await idbTxComplete(wTx).catch(() => undefined);
        return { promotedCount: 0, manifestRev: manifest.manifestRev };
      }
      for (const pk of rejectedPks) {
        recW.delete(pk);
        metricsState.adminDeletes += 1;
      }
      recW.put(nextManRow);
      metricsState.businessWrites += 1;
      metricsState.preRefillSurvivorHits += promotedCount;
      curMeta.liveManifestRevByScope[S] = nextManifest.manifestRev;
      krW.put(curMeta, RO_KEY_META);
      await idbTxComplete(wTx);
      return { promotedCount, manifestRev: nextManifest.manifestRev };
    } finally {
      dbW.close();
    }
  });
}

export async function hydrateCandidateSnapshotFromScope(params: {
  normalizedOrigin: string;
  userId: string;
  spaceId: string;
  nowMs?: number;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
  installedKeyringHint?: {
    meta: CacheMetaV2;
    keyring: StoredKeyringV2;
    scopeHash: string;
    prefetchedManifest?: WarmPrefetchedScopeHintV2;
  };
  onManifestReady?: (manifest: ScopeManifestV2) => void;
  onCheckpointReady?: (
    checkpoint: CachedInboxCheckpointV2 | null,
    archivedView: boolean,
    manifest: ScopeManifestV2,
  ) => void;
}): Promise<{
  status: 'ok' | 'empty_or_uninstalled' | 'corrupt_scope_isolated';
  candidate: CandidateSnapshotV2 | null;
  manifest: ScopeManifestV2 | null;
  scopeHash: string | null;
}> {
  const nowMs = params.nowMs ?? Date.now();
  const canonicalScope = buildCanonicalScope(
    params.normalizedOrigin,
    params.userId,
    params.spaceId,
  );

  let scopeHash: string;
  let hintKeyring: StoredKeyringV2 | null = null;
  let hintEpoch: number | null = null;

  if (
    params.installedKeyringHint &&
    params.installedKeyringHint.meta.boundSessionTag &&
    params.installedKeyringHint.meta.installedGen !== null &&
    isValidStoredKeyring(params.installedKeyringHint.keyring) &&
    params.installedKeyringHint.keyring.installedGen === params.installedKeyringHint.meta.installedGen
  ) {
    scopeHash = params.installedKeyringHint.scopeHash;
    if (params.installedKeyringHint.meta.corruptDisabledScopes[scopeHash]) {
      return {
        status: 'corrupt_scope_isolated',
        candidate: null,
        manifest: null,
        scopeHash,
      };
    }
    hintKeyring = params.installedKeyringHint.keyring;
    hintEpoch = params.installedKeyringHint.meta.retiredScopeEpochs[scopeHash] ?? 0;
  } else {
    // First read keyring + meta to compute scopeHash
    const db0 = await openReadonlyCacheDb(params.idbFactory);
    let meta0: CacheMetaV2;
    let kr0: StoredKeyringV2 | null = null;
    try {
      const tx0 = db0.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawM, rawKr] = await Promise.all([
        idbReq(tx0.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx0.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx0);
      meta0 = normalizeCacheMeta(rawM);
      if (
        !meta0.boundSessionTag ||
        meta0.installedGen === null ||
        !isValidStoredKeyring(rawKr) ||
        rawKr.installedGen !== meta0.installedGen
      ) {
        return {
          status: 'empty_or_uninstalled',
          candidate: null,
          manifest: null,
          scopeHash: null,
        };
      }
      kr0 = rawKr;
    } finally {
      db0.close();
    }

    scopeHash = await deriveScopeHash(kr0.hmacKey, canonicalScope);
    if (meta0.corruptDisabledScopes[scopeHash]) {
      return {
        status: 'corrupt_scope_isolated',
        candidate: null,
        manifest: null,
        scopeHash,
      };
    }
    hintKeyring = kr0;
    hintEpoch = meta0.retiredScopeEpochs[scopeHash] ?? 0;
  }

  return withSharedL1SharedL2(scopeHash, async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    let meta!: CacheMetaV2;
    let keyring!: StoredKeyringV2;
    let manRow: EncryptedRecordRowV2 | undefined;
    let scopeEpoch = 0;
    let resolvedManId: string | undefined;

    const pmHint = params.installedKeyringHint?.prefetchedManifest;
    let preloadedManifest: ScopeManifestV2 | null = null;
    let actRow: EncryptedRecordRowV2 | undefined;
    let arcRow: EncryptedRecordRowV2 | undefined;
    let resolvedActId: string | undefined;
    let resolvedArcId: string | undefined;
    let tlEntries: Array<[string, TimelineInventoryItemV2]> = [];
    let tlRows: Array<EncryptedRecordRowV2 | undefined> = [];
    let usedCombinedFastRead = false;

    if (pmHint && hintKeyring && pmHint.scopeHash === scopeHash) {
      try {
        const fastTlEntries = Object.entries(pmHint.manifest.timelinesBySessionId);
        const [actId, arcId] =
          pmHint.actId && pmHint.arcId
            ? [pmHint.actId, pmHint.arcId]
            : await Promise.all([
                deriveRecordId(hintKeyring.hmacKey, canonicalScope, pmHint.scopeEpoch, 'inbox:active'),
                deriveRecordId(hintKeyring.hmacKey, canonicalScope, pmHint.scopeEpoch, 'inbox:archived'),
              ]);
        const txCombined = db.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readonly');
        const krS = txCombined.objectStore(RO_STORE_KEYRINGS);
        const recS = txCombined.objectStore(RO_STORE_RECORDS);
        const [rawM, rawKr, fetchedAct, fetchedArc, ...fetchedTls] = await Promise.all([
          idbReq(krS.get(RO_KEY_META)),
          idbReq(krS.get(RO_KEY_KEYRING)),
          idbReq(recS.get(buildRecordPrimaryKey(scopeHash, actId))),
          idbReq(recS.get(buildRecordPrimaryKey(scopeHash, arcId))),
          ...fastTlEntries.map(([, inv]) => idbReq(recS.get(buildRecordPrimaryKey(scopeHash, inv.recordId)))),
        ]);
        await idbTxComplete(txCombined);
        const curMeta = normalizeCacheMeta(rawM);
        if (
          curMeta.boundSessionTag &&
          curMeta.installedGen !== null &&
          isValidStoredKeyring(rawKr) &&
          rawKr.keyId === hintKeyring.keyId &&
          !curMeta.corruptDisabledScopes[scopeHash] &&
          (curMeta.retiredScopeEpochs[scopeHash] ?? 0) === pmHint.scopeEpoch &&
          (curMeta.liveManifestRevByScope[scopeHash] ?? 0) === pmHint.manifest.manifestRev
        ) {
          meta = curMeta;
          keyring = rawKr;
          scopeEpoch = pmHint.scopeEpoch;
          manRow = pmHint.manRow;
          resolvedManId = pmHint.manRecId;
          preloadedManifest = pmHint.manifest;
          resolvedActId = actId;
          resolvedArcId = arcId;
          actRow = fetchedAct as EncryptedRecordRowV2 | undefined;
          arcRow = fetchedArc as EncryptedRecordRowV2 | undefined;
          tlEntries = fastTlEntries;
          tlRows = fetchedTls as Array<EncryptedRecordRowV2 | undefined>;
          usedCombinedFastRead = true;
          db.close();
        }
      } catch {
        usedCombinedFastRead = false;
      }
    }

    if (!usedCombinedFastRead) {
      try {
        const hintManId =
          hintKeyring && hintEpoch !== null
            ? await deriveRecordId(hintKeyring.hmacKey, canonicalScope, hintEpoch, 'manifest')
            : null;
        const tx = db.transaction(
          hintManId ? [RO_STORE_KEYRINGS, RO_STORE_RECORDS] : [RO_STORE_KEYRINGS],
          'readonly',
        );
        const krStore = tx.objectStore(RO_STORE_KEYRINGS);
        const [rawM, rawKr, hintedManRow] = await Promise.all([
          idbReq(krStore.get(RO_KEY_META)),
          idbReq(krStore.get(RO_KEY_KEYRING)),
          hintManId
            ? idbReq(tx.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(scopeHash, hintManId)))
            : Promise.resolve(undefined),
        ]);
        await idbTxComplete(tx);
        meta = normalizeCacheMeta(rawM);
        if (
          !meta.boundSessionTag ||
          meta.installedGen === null ||
          !isValidStoredKeyring(rawKr)
        ) {
          return {
            status: 'empty_or_uninstalled',
            candidate: null,
            manifest: null,
            scopeHash,
          };
        }
        keyring = rawKr;
        scopeEpoch = meta.retiredScopeEpochs[scopeHash] ?? 0;
        if (meta.corruptDisabledScopes[scopeHash]) {
          return { status: 'corrupt_scope_isolated', candidate: null, manifest: null, scopeHash };
        }

        if (hintManId && hintKeyring && keyring.keyId === hintKeyring.keyId && scopeEpoch === hintEpoch) {
          manRow = hintedManRow as EncryptedRecordRowV2 | undefined;
          resolvedManId = hintManId;
        } else {
          const manId = await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'manifest');
          resolvedManId = manId;
          const txMan = db.transaction([RO_STORE_RECORDS], 'readonly');
          manRow = await idbReq(txMan.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(scopeHash, manId)));
          await idbTxComplete(txMan);
        }
      } finally {
        db.close();
      }
    }

    const expectedLiveRev = meta.liveManifestRevByScope[scopeHash] ?? 0;
    if (!manRow) {
      if (expectedLiveRev > 0) {
        await isolateCorruptManifestScopeTx({
          scopeHash,
          expectedStartScopeEpoch: scopeEpoch,
          sessionTag: meta.boundSessionTag!,
          installedGen: meta.installedGen!,
          liveDataEpoch: meta.liveDataEpoch,
          idbFactory: params.idbFactory,
        });
        return { status: 'corrupt_scope_isolated', candidate: null, manifest: null, scopeHash };
      }
      const emptyCand: CandidateSnapshotV2 = {
        provenance: {
          sessionTag: meta.boundSessionTag!,
          installedGen: meta.installedGen!,
          liveDataEpoch: meta.liveDataEpoch,
          spaceId: params.spaceId,
          scopeHash,
          capturedDurableScopeRev: meta.durableScopeRev,
          scopeEpoch,
          manifestRev: 0,
        },
        activeCheckpoint: null,
        archivedCheckpoint: null,
        timelinesBySessionId: {},
      };
      return { status: 'ok', candidate: emptyCand, manifest: null, scopeHash };
    }

    let manifest: ScopeManifestV2;
    if (preloadedManifest) {
      manifest = preloadedManifest;
    } else {
      try {
        const dec = await decryptBusinessJsonRecord<ScopeManifestV2>({
          keyring,
          canonicalScope,
          scopeEpoch,
          canonicalLogicalKey: 'manifest',
          row: manRow,
          precomputedRecordId: resolvedManId,
        });
        if (!isValidScopeManifest(dec, scopeEpoch) || dec.manifestRev !== expectedLiveRev) {
          throw new Error('Invalid or mismatched ScopeManifestV2');
        }
        manifest = dec;
      } catch {
        // Criterion 7: Manifest corruption isolates ONLY affected scopeHash (preserving sibling scope T & privacy tombstones)!
        await isolateCorruptManifestScopeTx({
          scopeHash,
          expectedStartScopeEpoch: scopeEpoch,
          sessionTag: meta.boundSessionTag!,
          installedGen: meta.installedGen!,
          liveDataEpoch: meta.liveDataEpoch,
          idbFactory: params.idbFactory,
        });
        return { status: 'corrupt_scope_isolated', candidate: null, manifest: null, scopeHash };
      }
    }

    params.onManifestReady?.(manifest);

    // Fetch checkpoints + timelines together in a single RO_STORE_RECORDS transaction while network request is in flight!
    if (!usedCombinedFastRead) {
      tlEntries = Object.entries(manifest.timelinesBySessionId);
      const [actId, arcId] = await Promise.all([
        deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'inbox:active'),
        deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'inbox:archived'),
      ]);
      resolvedActId = actId;
      resolvedArcId = arcId;
      const dbRecs = await openReadonlyCacheDb(params.idbFactory);
      try {
        const txRecs = dbRecs.transaction([RO_STORE_RECORDS], 'readonly');
        const rs = txRecs.objectStore(RO_STORE_RECORDS);
        const [fetchedAct, fetchedArc, ...fetchedTls] = await Promise.all([
          idbReq(rs.get(buildRecordPrimaryKey(scopeHash, actId))),
          idbReq(rs.get(buildRecordPrimaryKey(scopeHash, arcId))),
          ...tlEntries.map(([, inv]) => idbReq(rs.get(buildRecordPrimaryKey(scopeHash, inv.recordId)))),
        ]);
        await idbTxComplete(txRecs);
        actRow = fetchedAct as EncryptedRecordRowV2 | undefined;
        arcRow = fetchedArc as EncryptedRecordRowV2 | undefined;
        tlRows = fetchedTls as Array<EncryptedRecordRowV2 | undefined>;
      } finally {
        dbRecs.close();
      }
    }

    const pksToPurge: string[] = [];
    let manifestDirty = false;
    const nextManifest: ScopeManifestV2 = {
      ...manifest,
      timelinesBySessionId: { ...manifest.timelinesBySessionId },
    };

    const loadCheckpoint = async (
      row: EncryptedRecordRowV2 | undefined,
      logicalKey: 'inbox:active' | 'inbox:archived',
      archivedView: boolean,
    ): Promise<CachedInboxCheckpointV2 | null> => {
      const refId = archivedView
        ? manifest.archivedCheckpointRecordId
        : manifest.activeCheckpointRecordId;
      if (!refId || !row) {
        if (row) pksToPurge.push(row.pk);
        return null;
      }
      try {
        const rawCp = await decryptBusinessJsonRecord<unknown>({
          keyring,
          canonicalScope,
          scopeEpoch,
          canonicalLogicalKey: logicalKey,
          row,
          precomputedRecordId: archivedView ? resolvedArcId : resolvedActId,
        });
        const cp = unpackInboxCheckpointFromStorage(rawCp) as CachedInboxCheckpointV2;
        if (!checkWarmCheckpointPrerequisites({ checkpoint: cp, expectedArchivedView: archivedView, nowMs })) {
          pksToPurge.push(row.pk);
          if (archivedView) {
            nextManifest.archivedCheckpointRecordId = null;
            nextManifest.archivedCheckpointHeader = null;
          } else {
            nextManifest.activeCheckpointRecordId = null;
            nextManifest.activeCheckpointHeader = null;
          }
          manifestDirty = true;
          return null;
        }
        metricsState.businessHits += 1;
        return cp;
      } catch {
        // Criterion 7: Single-record tamper removes ONLY the tampered item while keeping siblings readable!
        pksToPurge.push(row.pk);
        if (archivedView) {
          nextManifest.archivedCheckpointRecordId = null;
          nextManifest.archivedCheckpointHeader = null;
        } else {
          nextManifest.activeCheckpointRecordId = null;
          nextManifest.activeCheckpointHeader = null;
        }
        manifestDirty = true;
        return null;
      }
    };

    const timelinesBySessionId: Record<string, CachedTimelineRecordV2> = {};
    const decodeAllTimelines = async () => {
      if (tlEntries.length === 0) return;
      await Promise.all(
        tlEntries.map(async ([sid, inv], i) => {
          const row = tlRows[i];
          if (!row || nowMs - inv.savedAtMs > CACHE_TTL_MS) {
            if (row) pksToPurge.push(row.pk);
            delete nextManifest.timelinesBySessionId[sid];
            manifestDirty = true;
            return;
          }
          try {
            const tl = await decryptBusinessJsonRecord<CachedTimelineRecordV2>({
              keyring,
              canonicalScope,
              scopeEpoch,
              canonicalLogicalKey: `timeline:${sid}`,
              row,
            });
            if (
              !isPlainObject(tl) ||
              tl.schemaVersion !== 2 ||
              tl.sessionId !== sid ||
              nowMs - tl.savedAtMs > CACHE_TTL_MS ||
              !Array.isArray(tl.items)
            ) {
              throw new Error('Invalid or expired timeline record');
            }
            timelinesBySessionId[sid] = tl;
            metricsState.businessHits += 1;
          } catch {
            // Criterion 7: Single-item tamper purges ONLY this timeline!
            pksToPurge.push(row.pk);
            delete nextManifest.timelinesBySessionId[sid];
            manifestDirty = true;
          }
        }),
      );
    };

    const [activeCheckpoint, archivedCheckpoint] = await Promise.all([
      loadCheckpoint(actRow, 'inbox:active', false),
      loadCheckpoint(arcRow, 'inbox:archived', true),
      decodeAllTimelines(),
    ]);
    if (params.onCheckpointReady) {
      params.onCheckpointReady(activeCheckpoint, false, manifest);
      params.onCheckpointReady(archivedCheckpoint, true, manifest);
    }

    let finalManifestRev = manifest.manifestRev;
    if (manifestDirty || pksToPurge.length > 0) {
      nextManifest.manifestRev = manifest.manifestRev + 1;
      nextManifest.savedAtMs = nowMs;
      const repairedManRow = await encryptBusinessJsonRecord({
        keyring,
        canonicalScope,
        scopeHash,
        scopeEpoch,
        canonicalLogicalKey: 'manifest',
        encRev: manRow.encRev + 1,
        payload: nextManifest,
        savedAtMs: nowMs,
      });
      const dbClean = await openReadonlyCacheDb(params.idbFactory);
      try {
        const wTx = dbClean.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
        const krW = wTx.objectStore(RO_STORE_KEYRINGS);
        const recW = wTx.objectStore(RO_STORE_RECORDS);
        const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
        if (
          matchesRetainedDataOwner(curMeta, {
            sessionTag: meta.boundSessionTag!,
            installedGen: meta.installedGen!,
            liveDataEpoch: meta.liveDataEpoch,
          }) &&
          (curMeta.retiredScopeEpochs[scopeHash] ?? 0) === scopeEpoch &&
          (curMeta.liveManifestRevByScope[scopeHash] ?? 0) === manifest.manifestRev
        ) {
          for (const pk of dedupStrings(pksToPurge)) {
            recW.delete(pk);
            metricsState.adminDeletes += 1;
          }
          recW.put(repairedManRow);
          curMeta.liveManifestRevByScope[scopeHash] = nextManifest.manifestRev;
          krW.put(curMeta, RO_KEY_META);
          finalManifestRev = nextManifest.manifestRev;
        }
        await idbTxComplete(wTx);
      } finally {
        dbClean.close();
      }
    }

    const candidate: CandidateSnapshotV2 = {
      provenance: {
        sessionTag: meta.boundSessionTag!,
        installedGen: meta.installedGen!,
        liveDataEpoch: meta.liveDataEpoch,
        spaceId: params.spaceId,
        scopeHash,
        capturedDurableScopeRev: meta.durableScopeRev,
        scopeEpoch,
        manifestRev: finalManifestRev,
        manifestRecordPk: manRow.pk,
      },
      activeCheckpoint,
      archivedCheckpoint,
      timelinesBySessionId,
    };

    return {
      status: 'ok',
      candidate,
      manifest: manifestDirty ? nextManifest : manifest,
      scopeHash,
    };
  });
}

export async function isolateCorruptManifestScopeTx(params: {
  scopeHash: string;
  expectedStartScopeEpoch: number;
  sessionTag: string;
  installedGen: number;
  liveDataEpoch: number;
  idbFactory?: IDBFactory;
}): Promise<boolean> {
  const db = await openReadonlyCacheDb(params.idbFactory);
  try {
    const tx = db.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
    const kr = tx.objectStore(RO_STORE_KEYRINGS);
    const rec = tx.objectStore(RO_STORE_RECORDS);
    const meta = normalizeCacheMeta(await idbReq(kr.get(RO_KEY_META)));
    if (
      !matchesRetainedDataOwner(meta, params) ||
      (meta.retiredScopeEpochs[params.scopeHash] ?? 0) !== params.expectedStartScopeEpoch
    ) {
      tx.abort();
      await idbTxComplete(tx).catch(() => undefined);
      return false;
    }
    wipeScopePrimaryKeyRangeInTx(rec, meta, params.scopeHash, [], true);
    metricsState.adminDeletes += 1;
    kr.put(meta, RO_KEY_META);
    await idbTxComplete(tx);
    return true;
  } finally {
    db.close();
  }
}

export async function purgeScopeCheckpointsAndTimelinesTx(params: {
  sourceOwner: SourceOwnerV2;
  newContinuityToken?: string;
  idbFactory?: IDBFactory;
}): Promise<{ purged: boolean; nextScopeEpoch: number }> {
  const S = params.sourceOwner.scopeHash;
  return withSharedL1ExclusiveL2ExclusiveL3(S, async () => {
    const db = await openReadonlyCacheDb(params.idbFactory);
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const kr = tx.objectStore(RO_STORE_KEYRINGS);
      const rec = tx.objectStore(RO_STORE_RECORDS);
      const meta = normalizeCacheMeta(await idbReq(kr.get(RO_KEY_META)));
      if (!matchesRetainedDataOwner(meta, params.sourceOwner)) {
        tx.abort();
        await idbTxComplete(tx).catch(() => undefined);
        return { purged: false, nextScopeEpoch: meta.retiredScopeEpochs[S] ?? 0 };
      }
      const nextEpoch = wipeScopePrimaryKeyRangeInTx(rec, meta, S, [], true);
      metricsState.adminDeletes += 1;
      kr.put(meta, RO_KEY_META);
      await idbTxComplete(tx);
      return { purged: true, nextScopeEpoch: nextEpoch };
    } finally {
      db.close();
    }
  });
}

export async function deleteSingleTimelineFromScopeTx(params: {
  sourceOwner: SourceOwnerV2;
  sessionId: string;
  nowMs?: number;
  idbFactory?: IDBFactory;
}): Promise<{ deleted: boolean; manifestRev: number }> {
  const nowMs = params.nowMs ?? Date.now();
  const S = params.sourceOwner.scopeHash;
  const canonicalScope = buildCanonicalScope(
    params.sourceOwner.normalizedOrigin,
    params.sourceOwner.userId,
    params.sourceOwner.spaceId,
  );
  return withSharedL1SharedL2(S, async () => {
    const db0 = await openReadonlyCacheDb(params.idbFactory);
    let keyring: StoredKeyringV2 | null = null;
    let manRow: EncryptedRecordRowV2 | undefined;
    let scopeEpoch = params.sourceOwner.startScopeEpoch;
    try {
      const tx0 = db0.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawM, rawKr] = await Promise.all([
        idbReq(tx0.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx0.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx0);
      const meta0 = normalizeCacheMeta(rawM);
      if (
        !matchesProducerFence(meta0, params.sourceOwner) ||
        !matchesScopeEpoch(meta0, params.sourceOwner) ||
        !isValidStoredKeyring(rawKr)
      ) {
        return { deleted: false, manifestRev: 0 };
      }
      keyring = rawKr;
      scopeEpoch = meta0.retiredScopeEpochs[S] ?? 0;
      const manId = await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, 'manifest');
      const tx1 = db0.transaction([RO_STORE_RECORDS], 'readonly');
      manRow = await idbReq(tx1.objectStore(RO_STORE_RECORDS).get(buildRecordPrimaryKey(S, manId)));
      await idbTxComplete(tx1);
    } finally {
      db0.close();
    }
    if (!keyring || !manRow) return { deleted: false, manifestRev: 0 };
    let manifest: ScopeManifestV2;
    try {
      manifest = await decryptBusinessJsonRecord<ScopeManifestV2>({
        keyring,
        canonicalScope,
        scopeEpoch,
        canonicalLogicalKey: 'manifest',
        row: manRow,
      });
      if (!isValidScopeManifest(manifest, scopeEpoch)) return { deleted: false, manifestRev: 0 };
    } catch {
      return { deleted: false, manifestRev: 0 };
    }
    const existingInv = manifest.timelinesBySessionId[params.sessionId];
    const tlRecId =
      existingInv?.recordId ??
      (await deriveRecordId(keyring.hmacKey, canonicalScope, scopeEpoch, `timeline:${params.sessionId}`));
    const nextTls = { ...manifest.timelinesBySessionId };
    delete nextTls[params.sessionId];
    const nextMan: ScopeManifestV2 = {
      ...manifest,
      manifestRev: manifest.manifestRev + 1,
      timelinesBySessionId: nextTls,
      savedAtMs: nowMs,
    };
    const nextManRow = await encryptBusinessJsonRecord({
      keyring,
      canonicalScope,
      scopeHash: S,
      scopeEpoch,
      canonicalLogicalKey: 'manifest',
      encRev: manRow.encRev + 1,
      payload: nextMan,
      savedAtMs: nowMs,
    });
    const dbW = await openReadonlyCacheDb(params.idbFactory);
    try {
      const wTx = dbW.transaction([RO_STORE_KEYRINGS, RO_STORE_RECORDS], 'readwrite');
      const krW = wTx.objectStore(RO_STORE_KEYRINGS);
      const recW = wTx.objectStore(RO_STORE_RECORDS);
      const curMeta = normalizeCacheMeta(await idbReq(krW.get(RO_KEY_META)));
      if (
        !matchesProducerFence(curMeta, params.sourceOwner) ||
        !matchesScopeEpoch(curMeta, params.sourceOwner) ||
        (curMeta.liveManifestRevByScope[S] ?? 0) !== manifest.manifestRev
      ) {
        wTx.abort();
        await idbTxComplete(wTx).catch(() => undefined);
        return { deleted: false, manifestRev: manifest.manifestRev };
      }
      recW.delete(buildRecordPrimaryKey(S, tlRecId));
      metricsState.adminDeletes += 1;
      recW.put(nextManRow);
      metricsState.businessWrites += 1;
      curMeta.liveManifestRevByScope[S] = nextMan.manifestRev;
      krW.put(curMeta, RO_KEY_META);
      await idbTxComplete(wTx);
      return { deleted: true, manifestRev: nextMan.manifestRev };
    } finally {
      dbW.close();
    }
  });
}

export async function retireSingleScopeOnAccessLossTx(params: {
  normalizedOrigin: string;
  userId: string;
  spaceId: string;
  idbFactory?: IDBFactory;
}): Promise<boolean> {
  const canonicalScope = buildCanonicalScope(
    params.normalizedOrigin,
    params.userId,
    params.spaceId,
  );
  const db0 = await openReadonlyCacheDb(params.idbFactory);
  let kr0: StoredKeyringV2 | null = null;
  let meta0: CacheMetaV2;
  try {
    const tx0 = db0.transaction([RO_STORE_KEYRINGS], 'readonly');
    const [rawM, rawKr] = await Promise.all([
      idbReq(tx0.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
      idbReq(tx0.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
    ]);
    await idbTxComplete(tx0);
    meta0 = normalizeCacheMeta(rawM);
    if (!isValidStoredKeyring(rawKr)) return false;
    kr0 = rawKr;
  } finally {
    db0.close();
  }
  const scopeHash = await deriveScopeHash(kr0.hmacKey, canonicalScope);
  return withSharedL1ExclusiveL2ExclusiveL3(scopeHash, async () => {
    return isolateCorruptManifestScopeTx({
      scopeHash,
      expectedStartScopeEpoch: meta0.retiredScopeEpochs[scopeHash] ?? 0,
      sessionTag: meta0.boundSessionTag ?? '',
      installedGen: meta0.installedGen ?? -1,
      liveDataEpoch: meta0.liveDataEpoch,
      idbFactory: params.idbFactory,
    });
  });
}

// ============================================================================
// Protected External Store (`useSyncExternalStore`) & Unmount-Safe Privacy Hook
// ============================================================================

const INITIAL_PROTECTED_VIEW: ProtectedCacheViewSnapshot = {
  visible: false,
  fenceEpoch: 0,
  spaceId: null,
  scopeHash: null,
  sessions: [],
  selectedSessionId: null,
  timelineBySession: {},
  timelineHasOlder: {},
};

class ProtectedCacheExternalStore {
  private snapshot: ProtectedCacheViewSnapshot = INITIAL_PROTECTED_VIEW;
  private listeners = new Set<() => void>();

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  getSnapshot = (): ProtectedCacheViewSnapshot => this.snapshot;

  publish(next: Omit<ProtectedCacheViewSnapshot, 'fenceEpoch'>): void {
    this.snapshot = {
      ...next,
      fenceEpoch: this.snapshot.fenceEpoch + 1,
    };
    for (const l of this.listeners) l();
  }

  hideSynchronously(): void {
    if (!this.snapshot.visible && this.snapshot.sessions.length === 0) {
      this.snapshot = { ...INITIAL_PROTECTED_VIEW, fenceEpoch: this.snapshot.fenceEpoch + 1 };
    } else {
      this.snapshot = { ...INITIAL_PROTECTED_VIEW, fenceEpoch: this.snapshot.fenceEpoch + 1 };
    }
    for (const l of this.listeners) l();
  }
}

export const globalProtectedCacheStore = new ProtectedCacheExternalStore();

export function useProtectedReadonlyCacheSnapshot(): ProtectedCacheViewSnapshot {
  return useSyncExternalStore(
    globalProtectedCacheStore.subscribe,
    globalProtectedCacheStore.getSnapshot,
    globalProtectedCacheStore.getSnapshot,
  );
}

type PrivacyDeletionCompletionHandler = (params: {
  spaceId: string;
  userId: string;
  sessionId: string;
}) => Promise<void>;

let activePrivacyDeletionHandler: PrivacyDeletionCompletionHandler | null = null;

export function registerActivePrivacyDeletionHandler(
  handler: PrivacyDeletionCompletionHandler | null,
): () => void {
  activePrivacyDeletionHandler = handler;
  return () => {
    if (activePrivacyDeletionHandler === handler) {
      activePrivacyDeletionHandler = null;
    }
  };
}

export async function completeSessionPrivacyDeletionEviction(params: {
  spaceId: string;
  userId: string;
  sessionId: string;
  normalizedOrigin?: string;
  idbFactory?: IDBFactory;
  storage?: Storage | null;
}): Promise<void> {
  if (activePrivacyDeletionHandler) {
    await activePrivacyDeletionHandler({
      spaceId: params.spaceId,
      userId: params.userId,
      sessionId: params.sessionId,
    });
    return;
  }

  // Fallback direct eviction even if App / SessionContentDeletion unmounted!
  if (!hasWebLocksSupport()) return;
  try {
    const origin = normalizeOriginString(params.normalizedOrigin);
    const canonicalScope = buildCanonicalScope(origin, params.userId, params.spaceId);
    const db = await openReadonlyCacheDb(params.idbFactory);
    let meta: CacheMetaV2;
    let kr: StoredKeyringV2 | null = null;
    try {
      const tx = db.transaction([RO_STORE_KEYRINGS], 'readonly');
      const [rawM, rawKr] = await Promise.all([
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_META)),
        idbReq(tx.objectStore(RO_STORE_KEYRINGS).get(RO_KEY_KEYRING)),
      ]);
      await idbTxComplete(tx);
      meta = normalizeCacheMeta(rawM);
      if (isValidStoredKeyring(rawKr)) kr = rawKr;
    } finally {
      db.close();
    }
    if (!kr || !meta.boundSessionTag || meta.installedGen === null) return;
    const scopeHash = await deriveScopeHash(kr.hmacKey, canonicalScope);
    const sourceOwner = captureSourceOwner({
      meta,
      normalizedOrigin: origin,
      userId: params.userId,
      spaceId: params.spaceId,
      scopeHash,
    });
    if (!sourceOwner) return;
    await runScopedSessionEvictionWriter({
      sourceOwner,
      rootSessionId: params.sessionId,
      reason: 'privacy_delete',
      revocationProofKind: null,
      revokedTokenDigest: null,
      idbFactory: params.idbFactory,
      storage: params.storage,
    });
  } catch {
    // Best-effort post-unmount completion when storage/IDB unavailable
  }
}

export function installReadonlyCacheDebugBridge(): void {
  if (typeof window === 'undefined') return;
  window.__AGENTHUB_RO_CACHE_DEBUG__ = {
    getMetrics: getReadonlyCacheMetrics,
    resetMetrics: resetReadonlyCacheMetrics,
    getWriterId: getCurrentDocumentWriterId,
    rotateWriterIdForBfcacheRestore,
    setAuditForbiddenSentinels,
    deriveArbitratedIntent: (nowMs?: number) => deriveArbitratedIntent(nowMs),
    getSharedSignedOutSettlement: (nowMs?: number) => getSharedSignedOutSettlement(nowMs),
    ops: {
      CacheReaderRegistrationHandle,
      PolicyAttemptLatch,
      globalProtectedCacheStore,
      buildCanonicalScope,
      captureSourceOwner,
      captureWebPolicyBinding,
      classifyCookieAccountProbe,
      classifyScopedOpById,
      computeSessionTagFromRawCookie,
      deriveScopeHash,
      deriveSessionHash,
      deriveRecordId,
      evaluateSessionAclTombstoneRegrant,
      hydrateCandidateSnapshotFromScope,
      installPreparedKeyringTx,
      normalizeCacheMeta,
      openReadonlyCacheDb,
      persistInboxCheckpointInScope,
      persistTimelineInScope,
      projectSessionSummaryForCache,
      projectTimelineItemForCache,
      queryLiveReadersFromLocks,
      reconcileCrossDocumentSignedOutObservation,
      runAcyclicRetireRecovery,
      runCompensatingSignOutSettlement,
      runFiveStepRetireWriter,
      runLocklessAuthenticatedClaimFlow,
      runReservedTwoLegProbe,
      runScopedRecoveryCycle,
      runScopedSessionEvictionWriter,
      runTIssueTx,
      runTMeReconcileTx,
      runV0ToV2CandidateReveal,
      sha256Utf8Hex,
      switchActiveSpaceTx,
    },
  };
}

installReadonlyCacheDebugBridge();
