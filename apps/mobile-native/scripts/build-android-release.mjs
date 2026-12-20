import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  androidGradleExecutable,
  describeHostedBuild,
  enforceAndroidRuntimeConfig,
  expectedAndroidRuntimeConfig,
  executable,
  hostedAppUrlFromEnvironment,
  hostedBuildEnvironment,
  hostedVerificationArgs,
  missingAndroidSigningEnvironment,
  nativeSpawnOptions,
} from './native-build-config.mjs';

const appRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const missing = missingAndroidSigningEnvironment();
if (missing.length > 0) {
  throw new Error(`Native Android release signing is missing: ${missing.join(', ')}`);
}
const hostedAppUrl = hostedAppUrlFromEnvironment();
const releaseApk = 'android/app/build/outputs/apk/release/app-release.apk';
console.log(describeHostedBuild(hostedAppUrl));

function run(command, args, cwd = appRoot) {
  const result = spawnSync(command, args, {
    ...nativeSpawnOptions(),
    cwd,
    env: { ...process.env, EXPO_NO_GIT_STATUS: '1', ...hostedBuildEnvironment(hostedAppUrl) },
    stdio: 'inherit',
  });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status ?? 1);
}

run(executable('npx'), ['expo', 'prebuild', '--clean', '--platform', 'android', '--no-install']);
enforceAndroidRuntimeConfig(appRoot, expectedAndroidRuntimeConfig(appRoot));
run(
  androidGradleExecutable(),
  ['app:assembleRelease', 'app:bundleRelease', '--no-daemon'],
  path.join(appRoot, 'android'),
);
run('python', ['scripts/verify_android_runtime.py', releaseApk]);
run('python', hostedVerificationArgs(releaseApk, hostedAppUrl));
