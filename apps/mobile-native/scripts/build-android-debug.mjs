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
  nativeSpawnOptions,
} from './native-build-config.mjs';

const appRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const hostedAppUrl = hostedAppUrlFromEnvironment();
const debugApk = 'android/app/build/outputs/apk/debug/app-debug.apk';
console.log(describeHostedBuild(hostedAppUrl));

function run(command, args, cwd = appRoot) {
  const result = spawnSync(command, args, {
    ...nativeSpawnOptions(),
    cwd,
    env: {
      ...process.env,
      EXPO_NO_GIT_STATUS: '1',
      NODE_ENV: process.env.NODE_ENV || 'development',
      ...hostedBuildEnvironment(hostedAppUrl),
    },
    stdio: 'inherit',
  });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status ?? 1);
}

run(executable('npx'), ['expo', 'prebuild', '--clean', '--platform', 'android', '--no-install']);
enforceAndroidRuntimeConfig(appRoot, expectedAndroidRuntimeConfig(appRoot));
run(
  androidGradleExecutable(),
  ['app:assembleDebug', '-PreactNativeArchitectures=arm64-v8a', '--no-daemon'],
  path.join(appRoot, 'android'),
);
run('python', ['scripts/verify_android_runtime.py', debugApk]);
run('python', hostedVerificationArgs(debugApk, hostedAppUrl));
