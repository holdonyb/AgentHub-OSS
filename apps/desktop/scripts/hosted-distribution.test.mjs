import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  HOSTED_APP_URL_ENV,
  describeHostedDistribution,
  hostedDistributionPath,
  syncHostedDistribution,
} from './hosted-distribution.mjs';

const tempDirs = [];

function desktopRoot() {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'agenthub-desktop-package-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(() => {
  for (const dir of tempDirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe('desktop hosted distribution packaging', () => {
  it('embeds the canonical hosted origin into the packaged dist directory', () => {
    const root = desktopRoot();

    expect(
      syncHostedDistribution({ desktopRoot: root, env: { AGENTHUB_HOSTED_APP_URL: ' https://Cloud.AgentHub-Fixture.dev/ ' } }),
    ).toBe('https://cloud.agenthub-fixture.dev');
    expect(hostedDistributionPath(root)).toBe(path.join(root, 'dist', 'hosted-distribution.json'));
    expect(JSON.parse(readFileSync(hostedDistributionPath(root), 'utf8'))).toEqual({
      hostedAppUrl: 'https://cloud.agenthub-fixture.dev',
    });
  });

  it('removes a stale hosted file so a self-hosted package never inherits it', () => {
    const root = desktopRoot();
    mkdirSync(path.join(root, 'dist'), { recursive: true });
    writeFileSync(hostedDistributionPath(root), JSON.stringify({ hostedAppUrl: 'https://cloud.agenthub-fixture.dev' }), 'utf8');

    expect(syncHostedDistribution({ desktopRoot: root, env: {} })).toBeNull();
    expect(existsSync(hostedDistributionPath(root))).toBe(false);
    expect(syncHostedDistribution({ desktopRoot: root, env: { AGENTHUB_HOSTED_APP_URL: '  ' } })).toBeNull();
  });

  it('fails packaging instead of embedding an untrusted address', () => {
    const root = desktopRoot();

    for (const value of [
      'http://cloud.agenthub-fixture.dev',
      'https://agenthub.example.com',
      'https://cloud.agenthub-fixture.dev/console',
      'https://cloud.agenthub-fixture.dev?token=secret',
      'https://10.0.0.8',
    ]) {
      expect(() => syncHostedDistribution({ desktopRoot: root, env: { AGENTHUB_HOSTED_APP_URL: value } })).toThrow(
        /AGENTHUB_HOSTED_APP_URL/,
      );
    }
    expect(existsSync(hostedDistributionPath(root))).toBe(false);
  });

  it('reports the packaging mode without ambiguity', () => {
    expect(HOSTED_APP_URL_ENV).toBe('AGENTHUB_HOSTED_APP_URL');
    expect(describeHostedDistribution('https://cloud.agenthub-fixture.dev')).toContain('https://cloud.agenthub-fixture.dev');
    expect(describeHostedDistribution(null)).toContain('self-hosted');
  });

  it('runs before electron-builder in both platform packaging scripts and ships with the dist files', () => {
    const packageJson = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
    const winScript = readFileSync(new URL('./package-win.mjs', import.meta.url), 'utf8');
    const macScript = readFileSync(new URL('./package-mac.mjs', import.meta.url), 'utf8');

    expect(packageJson.build.files).toContain('dist/**/*');
    expect(packageJson.scripts['package:win']).toBe('npm run build && node scripts/package-win.mjs');
    expect(packageJson.scripts['package:mac']).toBe('npm run build && node scripts/package-mac.mjs');
    for (const script of [winScript, macScript]) {
      expect(script).toContain('syncHostedDistribution({ desktopRoot');
      expect(script.indexOf('syncHostedDistribution(')).toBeLessThan(script.indexOf('spawnSync('));
    }
  });
});
