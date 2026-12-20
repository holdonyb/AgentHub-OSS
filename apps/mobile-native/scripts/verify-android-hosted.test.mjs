import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const verifier = fileURLToPath(new URL('./verify_android_hosted.py', import.meta.url));
const pythonProbe = spawnSync('python', ['-c', 'import zipfile, json'], { encoding: 'utf8' });
const skip = pythonProbe.error || pythonProbe.status !== 0 ? 'python is not available on PATH' : false;

const WRITE_APK = [
  'import sys, zipfile',
  'with zipfile.ZipFile(sys.argv[1], "w") as archive:',
  '    archive.writestr("AndroidManifest.xml", "")',
  '    if sys.argv[2] != "-":',
  '        archive.writestr("assets/app.config", sys.argv[2])',
].join('\n');

function withApk(config, callback) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'agenthub-native-hosted-'));
  try {
    const apkPath = path.join(directory, 'app.apk');
    const written = spawnSync(
      'python',
      ['-c', WRITE_APK, apkPath, config === null ? '-' : JSON.stringify(config)],
      { encoding: 'utf8' },
    );
    assert.equal(written.status, 0, written.stderr);
    callback(apkPath);
  } finally {
    fs.rmSync(directory, { recursive: true, force: true });
  }
}

function verify(apkPath, expected) {
  return spawnSync('python', [verifier, apkPath, `--expect-hosted-app-url=${expected}`], { encoding: 'utf8' });
}

test('accepts an APK that embeds exactly the requested hosted app URL', { skip }, () => {
  withApk({ name: 'AgentHub', extra: { agenthub: { hostedAppUrl: 'https://cloud.agenthub-fixture.dev' } } }, (apkPath) => {
    const result = verify(apkPath, 'https://cloud.agenthub-fixture.dev');
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /expected=https:\/\/cloud\.agenthub-fixture\.dev embedded=https:\/\/cloud\.agenthub-fixture\.dev/);
  });
});

test('accepts a self-hosted APK that embeds no hosted app URL', { skip }, () => {
  withApk({ name: 'AgentHub', extra: { eas: { projectId: 'self-host-project' } } }, (apkPath) => {
    assert.equal(verify(apkPath, '').status, 0);
  });
  withApk(null, (apkPath) => {
    assert.equal(verify(apkPath, '').status, 0);
  });
});

test('rejects a self-hosted build that would ship a hosted default', { skip }, () => {
  withApk({ extra: { agenthub: { hostedAppUrl: 'https://cloud.agenthub-fixture.dev' } } }, (apkPath) => {
    const result = verify(apkPath, '');
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /must not ship a hosted default/);
  });
});

test('rejects a hosted build whose APK is missing or disagrees with the requested URL', { skip }, () => {
  withApk({ extra: { agenthub: { hostedAppUrl: 'https://stale.agenthub-fixture.dev' } } }, (apkPath) => {
    const result = verify(apkPath, 'https://cloud.agenthub-fixture.dev');
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /does not match AGENTHUB_HOSTED_APP_URL/);
  });
  withApk({ extra: {} }, (apkPath) => {
    assert.notEqual(verify(apkPath, 'https://cloud.agenthub-fixture.dev').status, 0);
  });
  withApk(null, (apkPath) => {
    const result = verify(apkPath, 'https://cloud.agenthub-fixture.dev');
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /cannot be confirmed/);
  });
});

test('requires an explicit expectation so the check cannot be skipped by accident', { skip }, () => {
  withApk(null, (apkPath) => {
    const result = spawnSync('python', [verifier, apkPath], { encoding: 'utf8' });
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /usage: verify_android_hosted\.py/);
  });
});
