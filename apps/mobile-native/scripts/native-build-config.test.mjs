import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  describeHostedBuild,
  expectedAndroidRuntimeConfig,
  hostedAppUrlFromEnvironment,
  hostedBuildEnvironment,
  hostedVerificationArgs,
  nativeSpawnOptions,
} from './native-build-config.mjs';

test('uses the Windows command shell for .cmd build tools', () => {
  assert.deepEqual(nativeSpawnOptions('win32'), { shell: true });
});

test('does not add a shell on Unix build hosts', () => {
  assert.deepEqual(nativeSpawnOptions('linux'), {});
  assert.deepEqual(nativeSpawnOptions('darwin'), {});
});

test('derives Android runtime flags from app.json', () => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'agenthub-native-build-config-'));
  fs.writeFileSync(
    path.join(tempRoot, 'app.json'),
    JSON.stringify({
      expo: {
        jsEngine: 'hermes',
        newArchEnabled: true,
      },
    }),
    'utf8',
  );

  assert.deepEqual(expectedAndroidRuntimeConfig(tempRoot), {
    newArchEnabled: true,
    hermesEnabled: true,
  });
});

test('treats the hosted app URL as optional and canonicalizes a trusted value', () => {
  assert.equal(hostedAppUrlFromEnvironment({}), null);
  assert.equal(hostedAppUrlFromEnvironment({ AGENTHUB_HOSTED_APP_URL: '   ' }), null);
  assert.equal(
    hostedAppUrlFromEnvironment({ AGENTHUB_HOSTED_APP_URL: ' https://Cloud.AgentHub-Fixture.dev/ ' }),
    'https://cloud.agenthub-fixture.dev',
  );
});

test('stops the native build before prebuild when the hosted app URL is not trustworthy', () => {
  for (const value of [
    'http://cloud.agenthub-fixture.dev',
    'https://agenthub.example.com',
    'https://cloud.agenthub-fixture.dev/console',
    'https://cloud.agenthub-fixture.dev?token=secret',
    'https://192.168.1.8',
  ]) {
    assert.throws(() => hostedAppUrlFromEnvironment({ AGENTHUB_HOSTED_APP_URL: value }), /AGENTHUB_HOSTED_APP_URL/);
  }
});

test('passes only the canonical hosted app URL to prebuild and Gradle', () => {
  assert.deepEqual(hostedBuildEnvironment('https://cloud.agenthub-fixture.dev'), {
    AGENTHUB_HOSTED_APP_URL: 'https://cloud.agenthub-fixture.dev',
  });
  assert.deepEqual(hostedBuildEnvironment(null), {});
  assert.match(describeHostedBuild('https://cloud.agenthub-fixture.dev'), /https:\/\/cloud\.agenthub-fixture\.dev/);
  assert.match(describeHostedBuild(null), /self-hosted/);
});

test('always verifies the hosted app URL embedded in the built APK', () => {
  assert.deepEqual(hostedVerificationArgs('android/app.apk', 'https://cloud.agenthub-fixture.dev'), [
    'scripts/verify_android_hosted.py',
    'android/app.apk',
    '--expect-hosted-app-url=https://cloud.agenthub-fixture.dev',
  ]);
  assert.deepEqual(hostedVerificationArgs('android/app.apk', null), [
    'scripts/verify_android_hosted.py',
    'android/app.apk',
    '--expect-hosted-app-url=',
  ]);

  for (const name of ['build-android-release.mjs', 'build-android-debug.mjs']) {
    const source = fs.readFileSync(new URL(`./${name}`, import.meta.url), 'utf8');
    const resolveIndex = source.indexOf('const hostedAppUrl = hostedAppUrlFromEnvironment();');
    const prebuildIndex = source.indexOf("['expo', 'prebuild'");
    const runtimeCheckIndex = source.indexOf("'scripts/verify_android_runtime.py'");
    const hostedCheckIndex = source.indexOf("run('python', hostedVerificationArgs(");

    assert.ok(resolveIndex > 0 && resolveIndex < prebuildIndex, `${name} resolves the hosted URL before prebuild`);
    assert.ok(runtimeCheckIndex > prebuildIndex, `${name} keeps the Android runtime guard`);
    assert.ok(hostedCheckIndex > runtimeCheckIndex, `${name} verifies the hosted URL in the built APK`);
    assert.match(source, /\.\.\.hostedBuildEnvironment\(hostedAppUrl\)/);
    assert.match(source, /enforceAndroidRuntimeConfig\(appRoot, expectedAndroidRuntimeConfig\(appRoot\)\)/);
  }
});
