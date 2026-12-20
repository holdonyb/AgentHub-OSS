import { createRequire } from 'node:module';
import { describe, expect, it } from 'vitest';
import fixtures from '../hosted-app-url.fixtures.json';
import { inspectHostedAppUrl, normalizeHostedAppUrl } from './index';

interface BuildTimeHostedAppUrl {
  HOSTED_APP_URL_ENV: string;
  inspectHostedAppUrl(value: unknown): { ok: true; url: string } | { ok: false; reason: string };
  normalizeHostedAppUrl(value: unknown): string | null;
  resolveHostedAppUrlFromEnv(env?: Record<string, string | undefined>): string | null;
}

const buildTime = createRequire(import.meta.url)('../hosted-app-url.cjs') as BuildTimeHostedAppUrl;
const accepted = fixtures.accepted as Array<[string, string]>;
const rejected = fixtures.rejected as Array<[string, string]>;

describe('trusted hosted app URL', () => {
  it.each(accepted)('normalizes %j to a bare HTTPS origin', (input, expected) => {
    expect(inspectHostedAppUrl(input)).toEqual({ ok: true, url: expected });
    expect(normalizeHostedAppUrl(input)).toBe(expected);
  });

  it.each(rejected)('rejects %j as %s', (input, reason) => {
    expect(inspectHostedAppUrl(input)).toEqual({ ok: false, reason });
    expect(normalizeHostedAppUrl(input)).toBeNull();
  });

  it('never trusts non-string values', () => {
    for (const value of [undefined, null, 42, true, {}, ['https://cloud.agenthub-fixture.dev']]) {
      expect(normalizeHostedAppUrl(value)).toBeNull();
    }
  });

  it('keeps the build-time validator identical to the runtime validator', () => {
    for (const [input, expected] of accepted) {
      expect(buildTime.inspectHostedAppUrl(input)).toEqual({ ok: true, url: expected });
    }
    for (const [input, reason] of rejected) {
      expect(buildTime.inspectHostedAppUrl(input)).toEqual({ ok: false, reason });
      expect(buildTime.normalizeHostedAppUrl(input)).toBeNull();
    }
  });
});

describe('AGENTHUB_HOSTED_APP_URL build environment', () => {
  it('is optional and ships no default when unset or blank', () => {
    expect(buildTime.HOSTED_APP_URL_ENV).toBe('AGENTHUB_HOSTED_APP_URL');
    expect(buildTime.resolveHostedAppUrlFromEnv({})).toBeNull();
    expect(buildTime.resolveHostedAppUrlFromEnv({ AGENTHUB_HOSTED_APP_URL: '   ' })).toBeNull();
  });

  it('returns the canonical origin for a trusted value', () => {
    expect(
      buildTime.resolveHostedAppUrlFromEnv({ AGENTHUB_HOSTED_APP_URL: ' https://Cloud.AgentHub-Fixture.dev/ ' }),
    ).toBe('https://cloud.agenthub-fixture.dev');
  });

  it('fails the build instead of embedding an untrusted value and never echoes it', () => {
    expect(() =>
      buildTime.resolveHostedAppUrlFromEnv({ AGENTHUB_HOSTED_APP_URL: 'http://cloud.agenthub-fixture.dev' }),
    ).toThrow(/AGENTHUB_HOSTED_APP_URL must use https:\/\//);
    expect(() =>
      buildTime.resolveHostedAppUrlFromEnv({ AGENTHUB_HOSTED_APP_URL: 'https://agenthub.example.com' }),
    ).toThrow(/reserved example, test, or local-only domain/);

    let message = '';
    try {
      buildTime.resolveHostedAppUrlFromEnv({ AGENTHUB_HOSTED_APP_URL: 'https://owner:hunter2@cloud.agenthub-fixture.dev' });
    } catch (error) {
      message = error instanceof Error ? error.message : '';
    }
    expect(message).toContain('bare origin');
    expect(message).not.toContain('hunter2');
  });
});
