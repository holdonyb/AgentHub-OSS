import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { clearActiveSpace } from '../../api';
import {
  claimHostedWelcome,
  classifyHostedSendError,
  classifyRegistrationError,
  cloudMachineStoppable,
  cloudPhase,
  fetchCloudRuntime,
  fetchHostedUsage,
  hostedCloudReady,
  isHostedQuotaCode,
  normalizeCloudRuntime,
  normalizeHostedStatus,
  normalizeUsage,
  parseServerTime,
  probeHosted,
  quotaView,
  registrationOpen,
  requestRegistrationCode,
  SELF_HOSTED_STATUS,
  stopCloudRuntime,
  submitRegistration,
} from './hostedApi';

const json = (payload: unknown, status = 200) => new Response(JSON.stringify(payload), { status });
const apiError = (status: number, code?: string, detail?: unknown) => new AgentHubApiError({ status, code, message: 'synthetic', detail });

beforeEach(() => {
  clearActiveSpace();
  sessionStorage.clear();
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('hosted capability probe', () => {
  it('enables a capability only for a literal true, so unrelated payloads stay self-hosted', () => {
    expect(normalizeHostedStatus({ enabled: true, registration_enabled: true, cloud_enabled: true, verification_required: true }))
      .toEqual({ enabled: true, registration_enabled: true, cloud_enabled: true, verification_required: true });
    for (const payload of [null, undefined, 'ok', [], { items: [] }, { enabled: 'true', registration_enabled: 1, cloud_enabled: 'yes' }]) {
      expect(normalizeHostedStatus(payload)).toEqual(SELF_HOSTED_STATUS);
    }
  });

  it('requires the hosted switch before registration or the cloud default applies', () => {
    const cloudOnly = normalizeHostedStatus({ enabled: false, registration_enabled: true, cloud_enabled: true });
    expect(registrationOpen(cloudOnly)).toBe(false);
    expect(hostedCloudReady(cloudOnly)).toBe(false);
    const hosted = normalizeHostedStatus({ enabled: true, registration_enabled: false, cloud_enabled: true });
    expect(registrationOpen(hosted)).toBe(false);
    expect(hostedCloudReady(hosted)).toBe(true);
    expect(registrationOpen(null)).toBe(false);
  });

  it('reads the hosted entry without credentials-bearing side effects', async () => {
    const request = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => json({ enabled: true, registration_enabled: true, cloud_enabled: false, verification_required: true }));
    vi.stubGlobal('fetch', request);
    await expect(probeHosted()).resolves.toEqual({ state: 'ready', status: { enabled: true, registration_enabled: true, cloud_enabled: false, verification_required: true } });
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toBe('/api/auth/hosted');
    expect(request.mock.calls[0][1]?.method).toBeUndefined();
    expect(request.mock.calls[0][1]?.body).toBeUndefined();
  });

  it.each([404, 405, 410, 501])('treats a server without the hosted entry (%s) as self-hosted', async (status) => {
    vi.stubGlobal('fetch', vi.fn(async () => json({}, status)));
    await expect(probeHosted()).resolves.toEqual({ state: 'ready', status: SELF_HOSTED_STATUS });
  });

  it.each([500, 502, 503, 429])('reports a transient failure (%s) as unreachable instead of guessing', async (status) => {
    vi.stubGlobal('fetch', vi.fn(async () => json({}, status)));
    await expect(probeHosted()).resolves.toEqual({ state: 'unreachable' });
  });

  it('reports a network failure as unreachable', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline'); }));
    await expect(probeHosted()).resolves.toEqual({ state: 'unreachable' });
  });
});

describe('registration requests', () => {
  it('requests a verification code with the email only', async () => {
    const request = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => json({ ok: true }));
    vi.stubGlobal('fetch', request);
    await requestRegistrationCode('new.member@example.test');
    expect(request.mock.calls[0][0]).toBe('/api/auth/register/request');
    expect(request.mock.calls[0][1]?.method).toBe('POST');
    expect(JSON.parse(String(request.mock.calls[0][1]?.body))).toEqual({ email: 'new.member@example.test' });
    expect(request.mock.calls[0][1]?.headers).not.toHaveProperty('X-AgentHub-Space');
  });

  it('submits email, password and the trimmed code, and omits an absent code', async () => {
    const request = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => json({ user: { id: 'u-1' }, csrf_token: 'csrf' }));
    vi.stubGlobal('fetch', request);
    await submitRegistration({ email: 'new.member@example.test', password: 'Synthetic Passphrase 2026', code: ' 482913 ' });
    await submitRegistration({ email: 'new.member@example.test', password: 'Synthetic Passphrase 2026' });
    expect(request.mock.calls[0][0]).toBe('/api/auth/register');
    expect(JSON.parse(String(request.mock.calls[0][1]?.body))).toEqual({ email: 'new.member@example.test', password: 'Synthetic Passphrase 2026', code: '482913' });
    expect(JSON.parse(String(request.mock.calls[1][1]?.body))).toEqual({ email: 'new.member@example.test', password: 'Synthetic Passphrase 2026' });
  });

  it.each([
    [new TypeError('offline'), 'network'],
    [apiError(429, 'RATE_LIMITED'), 'rate_limited'],
    [apiError(400, 'REGISTRATION_CODE_INVALID'), 'code_invalid'],
    [apiError(400, 'VERIFICATION_EXPIRED'), 'code_invalid'],
    [apiError(410), 'code_invalid'],
    [apiError(409, 'EMAIL_ALREADY_REGISTERED'), 'email_taken'],
    [apiError(409), 'email_taken'],
    [apiError(422, 'PASSWORD_TOO_SHORT'), 'password_weak'],
    [apiError(400, 'EMAIL_DOMAIN_NOT_ALLOWED'), 'email_invalid'],
    [apiError(403, 'REGISTRATION_DISABLED'), 'closed'],
    [apiError(404), 'closed'],
    [apiError(422, undefined, { detail: [{ loc: ['body', 'password'], msg: 'too short' }] }), 'password_weak'],
    [apiError(422, undefined, { detail: [{ loc: ['body', 'email'], msg: 'invalid' }] }), 'email_invalid'],
    [apiError(422, undefined, { detail: [{ loc: ['body', 'code'], msg: 'missing' }] }), 'code_invalid'],
    [apiError(500), 'unknown'],
  ])('classifies a registration failure without exposing raw server text: %s', (error, issue) => {
    expect(classifyRegistrationError(error)).toBe(issue);
  });
});

describe('cloud machine and usage', () => {
  it('normalizes the lease and ignores payloads that are not a machine status', () => {
    expect(normalizeCloudRuntime({ enabled: true, lease: null })).toEqual({ enabled: true, lease: null });
    expect(normalizeCloudRuntime({ thread_id: 'thread-a', turns: [] })).toEqual({ enabled: false, lease: null });
    const snapshot = normalizeCloudRuntime({ enabled: true, lease: {
      lease_id: 'lease-1', profile: 'default', lifecycle_state: 'ready', worker_id: 'cloud-abc', provider_instance_name: 'ah-abc',
      idle_deadline: '2026-12-20T10:15:00', retention_deadline: null, last_error: '',
    } });
    expect(snapshot.lease).toEqual({
      profile: 'default', lifecycle_state: 'ready', idle_deadline: '2026-12-20T10:15:00', retention_deadline: null,
      last_activity_at: null, stopped_at: null, deleted_at: null, last_error: null,
    });
    // Infrastructure identifiers are never carried into the interface.
    expect(JSON.stringify(snapshot)).not.toContain('cloud-abc');
    expect(JSON.stringify(snapshot)).not.toContain('ah-abc');
  });

  it.each([
    [null, 'unavailable'],
    [{ enabled: false, lease: null }, 'unavailable'],
    [{ enabled: true, lease: null }, 'standby'],
    [{ enabled: true, lease: { lifecycle_state: 'requested' } }, 'starting'],
    [{ enabled: true, lease: { lifecycle_state: 'provisioning' } }, 'starting'],
    [{ enabled: true, lease: { lifecycle_state: 'starting' } }, 'starting'],
    [{ enabled: true, lease: { lifecycle_state: 'ready' } }, 'ready'],
    [{ enabled: true, lease: { lifecycle_state: 'idle' } }, 'idle'],
    [{ enabled: true, lease: { lifecycle_state: 'stopping' } }, 'stopping'],
    [{ enabled: true, lease: { lifecycle_state: 'stopped' } }, 'stopped'],
    [{ enabled: true, lease: { lifecycle_state: 'deleting' } }, 'reclaiming'],
    [{ enabled: true, lease: { lifecycle_state: 'deleted' } }, 'reclaimed'],
    [{ enabled: true, lease: { lifecycle_state: 'failed' } }, 'failed'],
    [{ enabled: true, lease: { lifecycle_state: 'something-new' } }, 'standby'],
  ])('maps the lifecycle %j to the phase %s', (payload, phase) => {
    expect(cloudPhase(payload ? normalizeCloudRuntime(payload) : null)).toBe(phase);
  });

  it('offers stop only for a starting or running machine', () => {
    expect((['starting', 'ready', 'idle'] as const).every(cloudMachineStoppable)).toBe(true);
    expect((['standby', 'stopping', 'stopped', 'reclaiming', 'reclaimed', 'failed', 'unavailable'] as const).some(cloudMachineStoppable)).toBe(false);
  });

  it('accepts only complete, non-negative usage figures', () => {
    expect(normalizeUsage({ active_machines: 1, machine_limit: 1, turns_used: 12, turn_limit: 50 }))
      .toEqual({ active_machines: 1, machine_limit: 1, turns_used: 12, turn_limit: 50 });
    expect(normalizeUsage({ active_machines: 1, machine_limit: 1, turns_used: 12 })).toBeNull();
    expect(normalizeUsage({ active_machines: -1, machine_limit: 1, turns_used: 0, turn_limit: 5 })).toBeNull();
    expect(normalizeUsage({ active_machines: '1', machine_limit: 1, turns_used: 0, turn_limit: 5 })).toBeNull();
    expect(normalizeUsage(null)).toBeNull();
  });

  it('derives remaining, low and exhausted allowance, and never blocks on a missing limit', () => {
    expect(quotaView(null)).toMatchObject({ turnsLimited: false, turnsExhausted: false, machinesFull: false });
    expect(quotaView({ active_machines: 0, machine_limit: 0, turns_used: 900, turn_limit: 0 }))
      .toMatchObject({ turnsLimited: false, turnsRemaining: null, turnsExhausted: false, machinesLimited: false, machinesFull: false });
    expect(quotaView({ active_machines: 0, machine_limit: 1, turns_used: 12, turn_limit: 50 }))
      .toMatchObject({ turnsRemaining: 38, turnsExhausted: false, turnsLow: false, machinesFull: false });
    expect(quotaView({ active_machines: 1, machine_limit: 1, turns_used: 46, turn_limit: 50 }))
      .toMatchObject({ turnsRemaining: 4, turnsLow: true, turnsExhausted: false, machinesFull: true });
    expect(quotaView({ active_machines: 1, machine_limit: 1, turns_used: 57, turn_limit: 50 }))
      .toMatchObject({ turnsRemaining: 0, turnsLow: false, turnsExhausted: true });
  });

  it('reads the machine and usage inside the member space and stops only on request', async () => {
    const request = vi.fn(async (url: RequestInfo | URL, _init?: RequestInit) => String(url).endsWith('/stop')
      ? json({ ok: true, lease: { profile: 'default', lifecycle_state: 'stopped' } })
      : String(url).endsWith('/usage')
        ? json({ active_machines: 0, machine_limit: 1, turns_used: 3, turn_limit: 20 })
        : json({ enabled: true, lease: null }));
    vi.stubGlobal('fetch', request);
    await expect(fetchCloudRuntime('space-a')).resolves.toEqual({ enabled: true, lease: null });
    await expect(fetchHostedUsage('space-a')).resolves.toEqual({ active_machines: 0, machine_limit: 1, turns_used: 3, turn_limit: 20 });
    expect(request.mock.calls.map(([url, init]) => [String(url), init?.method])).toEqual([
      ['/api/assistant/cloud-runtime', undefined],
      ['/api/auth/usage', undefined],
    ]);
    for (const [, init] of request.mock.calls) expect(init?.headers).toMatchObject({ 'X-AgentHub-Space': 'space-a' });
    await expect(stopCloudRuntime('space-a', 'csrf-token')).resolves.toMatchObject({ lifecycle_state: 'stopped' });
    expect(request.mock.calls[2][0]).toBe('/api/assistant/cloud-runtime/stop');
    expect(request.mock.calls[2][1]?.headers).toMatchObject({ 'X-AgentHub-Space': 'space-a', 'X-CSRF-Token': 'csrf-token' });
    expect(JSON.parse(String(request.mock.calls[2][1]?.body))).toEqual({ profile: 'default' });
  });
});

describe('send failures', () => {
  it.each([
    ['HOSTED_QUOTA_EXCEEDED', true], ['TURN_LIMIT_REACHED', true], ['MACHINE_LIMIT_EXCEEDED', true], ['USAGE_BUDGET_EXHAUSTED', true],
    ['RATE_LIMITED', false], ['ASSISTANT_RETRY_LIMIT', false], ['ASSISTANT_TOOL_LIMIT', false], ['ASSISTANT_QUOTA_EXHAUSTED', false],
    ['WORK_GRAPH_LIMIT_EXCEEDED', false], ['ATTACHMENT_LIMIT', false], ['RESOURCE_ACCESS_DENIED', false], [null, false], [undefined, false],
  ])('recognises %s as an allowance rejection: %s', (code, expected) => {
    expect(isHostedQuotaCode(code as string | null | undefined)).toBe(expected);
  });

  it('separates allowance, missing cloud configuration, failed start and throttling', () => {
    expect(classifyHostedSendError(apiError(403, 'HOSTED_QUOTA_EXCEEDED'))).toBe('quota');
    expect(classifyHostedSendError(apiError(402))).toBe('quota');
    expect(classifyHostedSendError(apiError(503, 'CLOUD_RUNTIME_DISABLED'))).toBe('cloud_disabled');
    expect(classifyHostedSendError(apiError(503, 'CLOUD_RUNTIME_PROVISIONING'))).toBe('cloud_start_failed');
    expect(classifyHostedSendError(apiError(429, 'RATE_LIMITED'))).toBe('rate_limited');
    expect(classifyHostedSendError(apiError(409, 'ASSISTANT_BUSY'))).toBeNull();
    expect(classifyHostedSendError(apiError(403))).toBeNull();
    expect(classifyHostedSendError(new TypeError('offline'))).toBeNull();
  });
});

describe('helpers', () => {
  it('reads zone-less server datetimes as UTC', () => {
    expect(parseServerTime('2026-12-20T10:15:00')?.toISOString()).toBe('2026-12-20T10:15:00.000Z');
    expect(parseServerTime('2026-12-20T10:15:00Z')?.toISOString()).toBe('2026-12-20T10:15:00.000Z');
    expect(parseServerTime('2026-12-20T18:15:00+08:00')?.toISOString()).toBe('2026-12-20T10:15:00.000Z');
    expect(parseServerTime('not a date')).toBeNull();
    expect(parseServerTime(null)).toBeNull();
  });

  it('welcomes a member once per browser session and keeps members and spaces apart', () => {
    expect(claimHostedWelcome('user-a', 'space-a')).toBe(true);
    expect(claimHostedWelcome('user-a', 'space-a')).toBe(false);
    expect(claimHostedWelcome('user-b', 'space-a')).toBe(true);
    expect(claimHostedWelcome('user-a', 'space-b')).toBe(true);
  });
});
