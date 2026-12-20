import { AgentHubApiError, type RequestOptions } from '@agenthub/client-core';
import { apiGet, apiPost } from '../../api';
import { isHostedQuotaCode } from './quotaCodes';

export { isHostedQuotaCode };

export interface HostedStatus {
  enabled: boolean;
  registration_enabled: boolean;
  cloud_enabled: boolean;
  verification_required: boolean;
  username_registration?: boolean;
}

export type HostedProbe =
  | { state: 'idle' }
  | { state: 'loading' }
  | { state: 'ready'; status: HostedStatus }
  | { state: 'unreachable' };

export const SELF_HOSTED_STATUS: HostedStatus = Object.freeze({
  enabled: false,
  registration_enabled: false,
  cloud_enabled: false,
  verification_required: false,
});

export const MIN_PASSWORD_LENGTH = 12;

function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

// Only literal `true` enables a capability, so an older server, a proxy page or
// an unrelated JSON body can never switch the client into hosted behaviour.
export function normalizeHostedStatus(payload: unknown): HostedStatus {
  const value = record(payload);
  return {
    enabled: value?.enabled === true,
    registration_enabled: value?.registration_enabled === true,
    cloud_enabled: value?.cloud_enabled === true,
    verification_required: value?.verification_required === true,
    ...(value?.enabled === true && value?.username_registration === true && value?.verification_required === false
      ? { username_registration: true } : {}),
  };
}

export function registrationOpen(status: HostedStatus | null | undefined): boolean {
  return Boolean(status?.enabled && status.registration_enabled);
}

export function hostedCloudReady(status: HostedStatus | null | undefined): boolean {
  return Boolean(status?.enabled && status.cloud_enabled);
}

export function hostedStatusOf(probe: HostedProbe): HostedStatus | null {
  return probe.state === 'ready' ? probe.status : null;
}

export async function probeHosted(signal?: AbortSignal): Promise<HostedProbe> {
  try {
    return { state: 'ready', status: normalizeHostedStatus(await apiGet<unknown>('/api/auth/hosted', { signal })) };
  } catch (error) {
    // A server without the hosted entry is a self-hosted deployment, not an outage.
    if (error instanceof AgentHubApiError && [404, 405, 410, 501].includes(error.status)) {
      return { state: 'ready', status: SELF_HOSTED_STATUS };
    }
    return { state: 'unreachable' };
  }
}

export type HostedRegistration =
  | { email: string; password: string; code?: string }
  | { username: string; password: string };

export function requestRegistrationCode(email: string): Promise<unknown> {
  return apiPost<unknown>('/api/auth/register/request', { email });
}

export function submitRegistration<T>(input: HostedRegistration): Promise<T> {
  if ('username' in input) {
    return apiPost<T>('/api/auth/register', { username: input.username, password: input.password });
  }
  const code = input.code?.trim();
  return apiPost<T>('/api/auth/register', { email: input.email, password: input.password, ...(code ? { code } : {}) });
}

/** The account exists and is signed in, but the first workspace load did not finish. */
export class RegistrationLoadError extends Error {
  constructor() {
    super('Workspace load did not finish after registration');
    this.name = 'RegistrationLoadError';
  }
}

export type RegistrationIssue =
  | 'network' | 'rate_limited' | 'closed' | 'code_invalid'
  | 'email_taken' | 'email_invalid' | 'password_weak' | 'unknown';

function validationFields(error: AgentHubApiError): string[] {
  const detail = record(error.detail)?.detail;
  if (!Array.isArray(detail)) return [];
  return detail.flatMap((item) => {
    const location = record(item)?.loc;
    return Array.isArray(location) ? location.filter((part): part is string => typeof part === 'string') : [];
  });
}

export function classifyRegistrationError(error: unknown): RegistrationIssue {
  if (!(error instanceof AgentHubApiError)) return 'network';
  if (error.status === 429) return 'rate_limited';
  const code = (error.code ?? '').toUpperCase();
  if (code === 'HOSTED_REGISTRATION_FULL') return 'closed';
  if (/(^|_)(CODE|OTP)(_|$)|VERIF/.test(code)) return 'code_invalid';
  if (/EXISTS|TAKEN|ALREADY|DUPLICATE|REGISTERED/.test(code)) return 'email_taken';
  if (code.includes('PASSWORD')) return 'password_weak';
  if (code.includes('EMAIL')) return 'email_invalid';
  if (/DISABLED|CLOSED|NOT_ENABLED|NOT_ALLOWED|UNAVAILABLE|FORBIDDEN/.test(code)) return 'closed';
  if ([403, 404, 405, 501].includes(error.status)) return 'closed';
  if (error.status === 409) return 'email_taken';
  if (error.status === 410) return 'code_invalid';
  if (error.status === 400 || error.status === 422) {
    const fields = validationFields(error);
    if (fields.includes('password')) return 'password_weak';
    if (fields.includes('email')) return 'email_invalid';
    if (fields.includes('code')) return 'code_invalid';
  }
  return 'unknown';
}

export interface CloudLease {
  profile: string;
  lifecycle_state: string;
  idle_deadline: string | null;
  retention_deadline: string | null;
  last_activity_at: string | null;
  stopped_at: string | null;
  deleted_at: string | null;
  last_error: string | null;
}

export interface CloudRuntimeSnapshot {
  enabled: boolean;
  lease: CloudLease | null;
}

export interface HostedUsage {
  active_machines: number;
  machine_limit: number;
  turns_used: number;
  turn_limit: number;
}

export function normalizeCloudLease(value: unknown): CloudLease | null {
  const lease = record(value);
  const lifecycle = lease?.lifecycle_state;
  if (!lease || typeof lifecycle !== 'string' || !lifecycle) return null;
  const text = (key: string) => {
    const field = lease[key];
    return typeof field === 'string' && field ? field : null;
  };
  return {
    profile: text('profile') ?? 'default',
    lifecycle_state: lifecycle,
    idle_deadline: text('idle_deadline'),
    retention_deadline: text('retention_deadline'),
    last_activity_at: text('last_activity_at'),
    stopped_at: text('stopped_at'),
    deleted_at: text('deleted_at'),
    last_error: text('last_error'),
  };
}

export function normalizeCloudRuntime(payload: unknown): CloudRuntimeSnapshot {
  const value = record(payload);
  return { enabled: value?.enabled === true, lease: normalizeCloudLease(value?.lease) };
}

export function normalizeUsage(payload: unknown): HostedUsage | null {
  const value = record(payload);
  if (!value) return null;
  const count = (key: keyof HostedUsage) => {
    const field = value[key];
    return typeof field === 'number' && Number.isFinite(field) && field >= 0 ? Math.floor(field) : null;
  };
  const active_machines = count('active_machines');
  const machine_limit = count('machine_limit');
  const turns_used = count('turns_used');
  const turn_limit = count('turn_limit');
  if (active_machines === null || machine_limit === null || turns_used === null || turn_limit === null) return null;
  return { active_machines, machine_limit, turns_used, turn_limit };
}

const scoped = (spaceId: string, signal?: AbortSignal): RequestOptions => ({ headers: { 'X-AgentHub-Space': spaceId }, signal });

export function fetchCloudRuntime(spaceId: string, signal?: AbortSignal): Promise<CloudRuntimeSnapshot> {
  return apiGet<unknown>('/api/assistant/cloud-runtime', scoped(spaceId, signal)).then(normalizeCloudRuntime);
}

export function fetchHostedUsage(spaceId: string, signal?: AbortSignal): Promise<HostedUsage | null> {
  return apiGet<unknown>('/api/auth/usage', scoped(spaceId, signal)).then(normalizeUsage);
}

export function stopCloudRuntime(spaceId: string, csrfToken: string): Promise<CloudLease | null> {
  return apiPost<unknown>('/api/assistant/cloud-runtime/stop', { profile: 'default' }, csrfToken, scoped(spaceId))
    .then((payload) => normalizeCloudLease(record(payload)?.lease));
}

export type CloudPhase = 'unavailable' | 'standby' | 'starting' | 'ready' | 'idle' | 'stopping' | 'stopped' | 'reclaiming' | 'reclaimed' | 'failed';

export function cloudPhase(snapshot: CloudRuntimeSnapshot | null): CloudPhase {
  if (!snapshot?.enabled) return 'unavailable';
  switch (snapshot.lease?.lifecycle_state) {
    case 'requested':
    case 'provisioning':
    case 'starting':
      return 'starting';
    case 'ready':
      return 'ready';
    case 'idle':
      return 'idle';
    case 'stopping':
      return 'stopping';
    case 'stopped':
      return 'stopped';
    case 'deleting':
      return 'reclaiming';
    case 'deleted':
      return 'reclaimed';
    case 'failed':
      return 'failed';
    default:
      return 'standby';
  }
}

/** A stop action is useful only while the instance is starting or running. */
export function cloudMachineStoppable(phase: CloudPhase): boolean {
  return phase === 'starting' || phase === 'ready' || phase === 'idle';
}

export interface QuotaView {
  turnsLimited: boolean;
  turnsRemaining: number | null;
  turnsExhausted: boolean;
  turnsLow: boolean;
  machinesLimited: boolean;
  machinesFull: boolean;
}

// A non-positive limit carries no client-side meaning; the server stays the
// authority and the client never blocks on it.
export function quotaView(usage: HostedUsage | null): QuotaView {
  const turnsLimited = Boolean(usage && usage.turn_limit > 0);
  const turnsRemaining = usage && turnsLimited ? Math.max(0, usage.turn_limit - usage.turns_used) : null;
  const turnsExhausted = turnsRemaining === 0;
  const machinesLimited = Boolean(usage && usage.machine_limit > 0);
  return {
    turnsLimited,
    turnsRemaining,
    turnsExhausted,
    turnsLow: Boolean(usage && turnsRemaining !== null && !turnsExhausted && turnsRemaining <= Math.max(1, Math.ceil(usage.turn_limit * 0.1))),
    machinesLimited,
    machinesFull: Boolean(usage && machinesLimited && usage.active_machines >= usage.machine_limit),
  };
}

export type HostedSendIssue = 'quota' | 'cloud_disabled' | 'cloud_start_failed' | 'rate_limited';

export function classifyHostedSendError(error: unknown): HostedSendIssue | null {
  if (!(error instanceof AgentHubApiError)) return null;
  if (error.code === 'CLOUD_RUNTIME_DISABLED') return 'cloud_disabled';
  if (error.code === 'CLOUD_RUNTIME_PROVISIONING') return 'cloud_start_failed';
  if (error.status === 402 || isHostedQuotaCode(error.code)) return 'quota';
  if (error.status === 429) return 'rate_limited';
  return null;
}

// AgentHub API datetimes without a zone designator are UTC.
export function parseServerTime(value: string | null | undefined): Date | null {
  if (!value) return null;
  const zoned = !value.includes('T') || /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value) ? value : `${value}Z`;
  const date = new Date(zoned);
  return Number.isNaN(date.getTime()) ? null : date;
}

const WELCOME_PREFIX = 'agenthub.hosted.welcome.v1:';

/** True the first time a browser session lands in this member's hosted workspace. */
export function claimHostedWelcome(userId: string, spaceId: string): boolean {
  const key = `${WELCOME_PREFIX}${encodeURIComponent(userId)}:${encodeURIComponent(spaceId)}`;
  try {
    if (sessionStorage.getItem(key)) return false;
    sessionStorage.setItem(key, '1');
  } catch {
    // Without storage the welcome simply appears again on the next load.
  }
  return true;
}
