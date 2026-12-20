import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import fixtures from '../../../../packages/client-core/hosted-app-url.fixtures.json';
import {
  HOSTED_APP_URL_ENV,
  hostedDistributionPath,
  normalizeHostedAppUrl,
  readEmbeddedHostedAppUrl,
  resolveHostedAppUrl,
  resolveHostedEntryMode,
} from './hostedDistribution';

const accepted = fixtures.accepted as Array<[string, string]>;
const rejected = fixtures.rejected as Array<[string, string]>;
const tempDirs: string[] = [];

function appPath(hostedDistribution?: string): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'agenthub-desktop-hosted-'));
  tempDirs.push(dir);
  if (hostedDistribution !== undefined) {
    mkdirSync(path.join(dir, 'dist'), { recursive: true });
    writeFileSync(hostedDistributionPath(dir), hostedDistribution, 'utf-8');
  }
  return dir;
}

afterEach(() => {
  for (const dir of tempDirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe('desktop hosted console URL', () => {
  it.each(accepted)('accepts %j as %s, matching the shared release contract', (input, expected) => {
    expect(normalizeHostedAppUrl(input)).toBe(expected);
  });

  it.each(rejected)('rejects %j (%s), matching the shared release contract', (input) => {
    expect(normalizeHostedAppUrl(input)).toBeNull();
  });

  it('never trusts non-string values', () => {
    for (const value of [undefined, null, 42, {}, ['https://cloud.agenthub-fixture.dev']]) {
      expect(normalizeHostedAppUrl(value)).toBeNull();
    }
  });
});

describe('desktop embedded hosted distribution', () => {
  it('uses the common build environment name', () => {
    expect(HOSTED_APP_URL_ENV).toBe('AGENTHUB_HOSTED_APP_URL');
  });

  it('reads the origin written by the packaging step', () => {
    const dir = appPath(JSON.stringify({ hostedAppUrl: 'https://cloud.agenthub-fixture.dev' }));

    expect(readEmbeddedHostedAppUrl(dir)).toBe('https://cloud.agenthub-fixture.dev');
    expect(resolveHostedAppUrl({ appPath: dir, isPackaged: true, env: {} })).toBe('https://cloud.agenthub-fixture.dev');
  });

  it('ignores a missing, corrupt, or untrusted embedded file', () => {
    expect(readEmbeddedHostedAppUrl(appPath())).toBeNull();
    expect(readEmbeddedHostedAppUrl(appPath('{not json'))).toBeNull();
    expect(readEmbeddedHostedAppUrl(appPath('null'))).toBeNull();
    expect(readEmbeddedHostedAppUrl(appPath(JSON.stringify({ hostedAppUrl: 'http://cloud.agenthub-fixture.dev' })))).toBeNull();
    expect(
      readEmbeddedHostedAppUrl(appPath(JSON.stringify({ hostedAppUrl: 'https://agenthub.example.com' }))),
    ).toBeNull();
  });

  it('ignores the runtime environment in packaged builds', () => {
    expect(
      resolveHostedAppUrl({
        appPath: appPath(),
        isPackaged: true,
        env: { AGENTHUB_HOSTED_APP_URL: 'https://cloud.agenthub-fixture.dev' },
      }),
    ).toBeNull();
  });

  it('honors the environment only for unpackaged development runs and still validates it', () => {
    expect(
      resolveHostedAppUrl({
        appPath: appPath(),
        isPackaged: false,
        env: { AGENTHUB_HOSTED_APP_URL: 'https://cloud.agenthub-fixture.dev/' },
      }),
    ).toBe('https://cloud.agenthub-fixture.dev');
    expect(
      resolveHostedAppUrl({
        appPath: appPath(),
        isPackaged: false,
        env: { AGENTHUB_HOSTED_APP_URL: 'http://localhost:43080' },
      }),
    ).toBeNull();
    expect(resolveHostedAppUrl({ appPath: appPath(), isPackaged: false, env: {} })).toBeNull();
  });
});

describe('desktop hosted entry mode', () => {
  it('opens sign-up only for the first hosted launch', () => {
    expect(resolveHostedEntryMode({ source: 'hosted', onboardingSeen: false })).toBe('register');
    expect(resolveHostedEntryMode({ source: 'hosted', onboardingSeen: true })).toBeNull();
  });

  it('never adds an entry mode for self-hosted or locked consoles', () => {
    for (const source of ['stored', 'argv', 'desktop_env', 'public_env', 'setup']) {
      expect(resolveHostedEntryMode({ source, onboardingSeen: false })).toBeNull();
    }
  });
});
