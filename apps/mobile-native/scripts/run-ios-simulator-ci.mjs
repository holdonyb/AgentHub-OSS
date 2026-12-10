import { createHash } from 'node:crypto';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { performance } from 'node:perf_hooks';
import { fileURLToPath } from 'node:url';
import { executable, nativeSpawnOptions } from './native-build-config.mjs';

if (process.platform !== 'darwin') {
  throw new Error('The AgentHub iOS Simulator CI runner must be executed on macOS with Xcode');
}

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const appRoot = path.resolve(scriptDir, '..');
const repoRoot = path.resolve(appRoot, '..', '..');
const bundleId = 'dev.myagenthub.mobile';
const expectedDesktopTreeSha = 'a3a10506af867d9597da408500bbb843666e1542';

function runChecked(command, args, options = {}) {
  const result = spawnSync(command, args, {
    ...nativeSpawnOptions(),
    cwd: options.cwd ?? appRoot,
    env: { ...process.env, ...(options.env ?? {}) },
    encoding: 'utf8',
    stdio: options.capture ? ['ignore', 'pipe', 'pipe'] : 'inherit',
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    const stderr = options.capture ? `\n${result.stderr || ''}` : '';
    throw new Error(`Command failed (${result.status}): ${command} ${args.join(' ')}${stderr}`);
  }
  return result;
}

function computeNistR7(sortedAsc, q) {
  if (sortedAsc.length === 0) return 0;
  if (sortedAsc.length === 1) return sortedAsc[0];
  const idx = q * (sortedAsc.length - 1);
  const lo = Math.floor(idx);
  const hi = Math.ceil(idx);
  const frac = idx - lo;
  return sortedAsc[lo] + frac * (sortedAsc[hi] - sortedAsc[lo]);
}

function computeNearestRank(sortedAsc, q) {
  if (sortedAsc.length === 0) return 0;
  const rank = Math.max(1, Math.ceil(q * sortedAsc.length));
  return sortedAsc[Math.min(sortedAsc.length - 1, rank - 1)];
}

function summarizeSamples(samples) {
  const sorted = [...samples].sort((a, b) => a - b);
  return {
    count: samples.length,
    samples: [...samples],
    r7P50: computeNistR7(sorted, 0.5),
    r7P95: computeNistR7(sorted, 0.95),
    nearestRankP50: computeNearestRank(sorted, 0.5),
    nearestRankP95: computeNearestRank(sorted, 0.95),
    max: sorted.length > 0 ? sorted[sorted.length - 1] : 0,
  };
}

function sha256File(filePath) {
  const hash = createHash('sha256');
  hash.update(fs.readFileSync(filePath));
  return hash.digest('hex');
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function resolveGitHeadSha() {
  return runChecked('git', ['rev-parse', 'HEAD'], { cwd: repoRoot, capture: true }).stdout.trim();
}

function verifyDesktopTreeUnmodified() {
  const treeSha = runChecked('git', ['rev-parse', 'HEAD:apps/desktop'], {
    cwd: repoRoot,
    capture: true,
  }).stdout.trim();
  if (treeSha !== expectedDesktopTreeSha) {
    throw new Error(
      `apps/desktop tree SHA mismatch: expected ${expectedDesktopTreeSha}, got ${treeSha}`,
    );
  }
  return treeSha;
}

function ensureReleaseSimulatorAppHasSha(expectedSha) {
  const simAppPath = path.join(
    appRoot,
    'dist',
    'ios-simulator',
    'Build',
    'Products',
    'Release-iphonesimulator',
    'AgentHub.app',
  );
  const jsBundlePath = path.join(simAppPath, 'main.jsbundle');
  let hasMatchingSha = false;
  if (fs.existsSync(jsBundlePath)) {
    const bundleBytes = fs.readFileSync(jsBundlePath);
    hasMatchingSha = bundleBytes.includes(Buffer.from(expectedSha, 'utf8'));
  }

  if (!hasMatchingSha) {
    console.log(
      `[run-ios-simulator-ci] Re-bundling Simulator Release .app with EXPO_PUBLIC_GIT_COMMIT_SHA=${expectedSha}...`,
    );
    if (fs.existsSync(simAppPath)) {
      fs.rmSync(simAppPath, { recursive: true, force: true });
    }
    const baseXcodeArgs = [
      '-workspace',
      'ios/AgentHub.xcworkspace',
      '-scheme',
      'AgentHub',
      '-configuration',
      'Release',
      '-sdk',
      'iphonesimulator',
      '-derivedDataPath',
      'dist/ios-simulator',
      'CODE_SIGNING_ALLOWED=NO',
    ];
    runChecked('xcodebuild', [...baseXcodeArgs, 'build'], {
      cwd: appRoot,
      env: {
        EXPO_NO_GIT_STATUS: '1',
        EXPO_PUBLIC_GIT_COMMIT_SHA: expectedSha,
      },
    });
    const rebuiltHasSha =
      fs.existsSync(jsBundlePath) &&
      fs.readFileSync(jsBundlePath).includes(Buffer.from(expectedSha, 'utf8'));
    if (!rebuiltHasSha) {
      console.log(
        `[run-ios-simulator-ci] Incremental bundle did not embed ${expectedSha}; running clean Release build...`,
      );
      runChecked('xcodebuild', [...baseXcodeArgs, 'clean', 'build'], {
        cwd: appRoot,
        env: {
          EXPO_NO_GIT_STATUS: '1',
          EXPO_PUBLIC_GIT_COMMIT_SHA: expectedSha,
        },
      });
    }
  }

  if (!fs.existsSync(simAppPath)) {
    throw new Error(`Simulator Release .app not found at ${simAppPath}`);
  }
  return simAppPath;
}

function bootIosSimulator() {
  const listRaw = runChecked('xcrun', ['simctl', 'list', 'devices', 'available', '-j'], {
    capture: true,
  }).stdout;
  const parsed = JSON.parse(listRaw);
  const devicesByRuntime = parsed.devices || {};

  let chosen = null;
  const runtimeKeys = Object.keys(devicesByRuntime)
    .filter((k) => k.toLowerCase().includes('ios'))
    .sort()
    .reverse();

  for (const rk of runtimeKeys) {
    const list = devicesByRuntime[rk] || [];
    const bootedIphone = list.find((d) => d.isAvailable !== false && d.state === 'Booted' && d.name.includes('iPhone'));
    if (bootedIphone) {
      chosen = bootedIphone;
      break;
    }
  }
  if (!chosen) {
    for (const rk of runtimeKeys) {
      const list = devicesByRuntime[rk] || [];
      const anyIphone = list.find((d) => d.isAvailable !== false && d.name.includes('iPhone'));
      if (anyIphone) {
        chosen = anyIphone;
        break;
      }
    }
  }
  if (!chosen) {
    throw new Error('No available iPhone Simulator device found via xcrun simctl');
  }

  if (chosen.state !== 'Booted') {
    spawnSync('xcrun', ['simctl', 'boot', chosen.udid], { stdio: 'inherit' });
  }
  runChecked('xcrun', ['simctl', 'bootstatus', chosen.udid, '-b']);
  return chosen;
}

async function runSimulatorDiagnosticStep(udid, step, timeoutMs = 45_000) {
  spawnSync('xcrun', ['simctl', 'terminate', udid, bundleId], { stdio: 'ignore' });
  const containerDir = runChecked(
    'xcrun',
    ['simctl', 'get_app_container', udid, bundleId, 'data'],
    { capture: true },
  ).stdout.trim();
  const receiptPath = path.join(
    containerDir,
    'Documents',
    'agenthub-phase3-diag-receipt.json',
  );
  if (fs.existsSync(receiptPath)) {
    fs.rmSync(receiptPath, { force: true });
  }

  const deepLink = `agenthub-native://__phase3_diag?step=${encodeURIComponent(step)}`;
  runChecked('xcrun', ['simctl', 'openurl', udid, deepLink]);

  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (fs.existsSync(receiptPath)) {
      try {
        const raw = fs.readFileSync(receiptPath, 'utf8');
        const parsed = JSON.parse(raw);
        if (parsed && parsed.step === step) {
          spawnSync('xcrun', ['simctl', 'terminate', udid, bundleId], { stdio: 'ignore' });
          if (!parsed.ok) {
            throw new Error(
              `Simulator diagnostic step '${step}' failed: ${parsed.error || 'unknown error'}`,
            );
          }
          return parsed;
        }
      } catch (err) {
        if (err instanceof SyntaxError) {
          // Partial write in progress; retry
        } else {
          throw err;
        }
      }
    }
    await sleep(300);
  }
  spawnSync('xcrun', ['simctl', 'terminate', udid, bundleId], { stdio: 'ignore' });
  throw new Error(`Timed out waiting for Simulator diagnostic receipt on step '${step}'`);
}

function findMacElectronBinary(releaseDir) {
  const entries = fs.existsSync(releaseDir) ? fs.readdirSync(releaseDir) : [];
  for (const entry of entries) {
    if (entry.startsWith('mac')) {
      const candidate = path.join(releaseDir, entry, 'AgentHub.app', 'Contents', 'MacOS', 'AgentHub');
      if (fs.existsSync(candidate)) return candidate;
    }
  }
  const direct = path.join(releaseDir, 'AgentHub.app', 'Contents', 'MacOS', 'AgentHub');
  if (fs.existsSync(direct)) return direct;
  throw new Error(`Could not locate packaged macOS AgentHub.app binary under ${releaseDir}`);
}

async function runMacElectronRehearsal() {
  const desktopReleaseDir = path.join(repoRoot, 'apps', 'desktop', 'release');
  if (fs.existsSync(desktopReleaseDir)) {
    fs.rmSync(desktopReleaseDir, { recursive: true, force: true });
  }

  try {
    runChecked(executable('npm'), ['run', 'desktop:package:mac'], {
      cwd: repoRoot,
      env: {
        CSC_IDENTITY_AUTO_DISCOVERY: 'false',
      },
    });

    const releaseFiles = fs.readdirSync(desktopReleaseDir);
    const dmgName = releaseFiles.find((f) => f.endsWith('.dmg')) ?? null;
    const dmgStats = dmgName
      ? {
          fileName: dmgName,
          sizeBytes: fs.statSync(path.join(desktopReleaseDir, dmgName)).size,
          sha256: sha256File(path.join(desktopReleaseDir, dmgName)),
        }
      : null;

    const electronBin = findMacElectronBinary(desktopReleaseDir);
    const mainBinaryBytes = fs.statSync(electronBin).size;

    let currentReadyResolver = null;
    const server = http.createServer((req, res) => {
      if (req.url === '/healthz') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ ok: true }));
        return;
      }
      if (req.method === 'POST' && req.url === '/__shell_ready') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ ok: true }));
        if (currentReadyResolver) {
          const r = currentReadyResolver;
          currentReadyResolver = null;
          r(performance.now());
        }
        return;
      }
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(`<!doctype html><html><body><div id="app">AgentHub Shell Ready Probe</div><script>
        requestAnimationFrame(() => {
          fetch('/__shell_ready', { method: 'POST' }).catch(() => {});
        });
      </script></body></html>`);
    });

    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    const addr = server.address();
    const port = typeof addr === 'object' && addr ? addr.port : 0;
    const targetUrl = `http://127.0.0.1:${port}`;

    const launchSamplesMs = [];
    try {
      for (let runIdx = 0; runIdx < 5; runIdx++) {
        const isolatedHome = fs.mkdtempSync(path.join(os.tmpdir(), `ah-elec-mac-${runIdx}-`));
        try {
          const readyPromise = new Promise((resolve, reject) => {
            const timer = setTimeout(() => {
              currentReadyResolver = null;
              reject(new Error(`Electron macOS launch ${runIdx + 1} timed out waiting for /__shell_ready`));
            }, 30_000);
            currentReadyResolver = (t1) => {
              clearTimeout(timer);
              resolve(t1);
            };
          });

          const t0 = performance.now();
          const child = spawn(electronBin, [`--url=${targetUrl}`], {
            env: {
              ...process.env,
              HOME: isolatedHome,
              AGENTHUB_DESKTOP_URL: targetUrl,
            },
            stdio: 'ignore',
          });

          try {
            const t1 = await readyPromise;
            launchSamplesMs.push(Number((t1 - t0).toFixed(2)));
          } finally {
            child.kill('SIGTERM');
            await sleep(250);
            if (child.exitCode === null) {
              child.kill('SIGKILL');
            }
          }
        } finally {
          fs.rmSync(isolatedHome, { recursive: true, force: true });
        }
      }
    } finally {
      await new Promise((resolve) => server.close(() => resolve()));
    }

    return {
      dmgStats,
      mainBinaryBytes,
      shellReadyTimingMs: summarizeSamples(launchSamplesMs),
      releaseDirCleanedAfterRehearsal: true,
    };
  } finally {
    if (fs.existsSync(desktopReleaseDir)) {
      fs.rmSync(desktopReleaseDir, { recursive: true, force: true });
    }
  }
}

async function main() {
  const expectedGitSha = resolveGitHeadSha();
  const desktopTreeSha = verifyDesktopTreeUnmodified();
  const simAppPath = ensureReleaseSimulatorAppHasSha(expectedGitSha);
  const simDevice = bootIosSimulator();

  runChecked('xcrun', ['simctl', 'install', simDevice.udid, simAppPath]);

  const seedReceipt = await runSimulatorDiagnosticStep(simDevice.udid, 'seed', 90_000);
  if (seedReceipt.gitCommitSha !== expectedGitSha) {
    throw new Error(
      `Simulator reported gitCommitSha=${seedReceipt.gitCommitSha}, expected=${expectedGitSha}`,
    );
  }
  if (
    typeof seedReceipt.profilerStaleTransitions !== 'string' ||
    !seedReceipt.profilerStaleTransitions.startsWith('0 / ') ||
    Number(seedReceipt.profilerStaleTransitions.split('/')[1]?.trim() ?? 0) <= 0 ||
    typeof seedReceipt.viewSampleStaleCount !== 'string' ||
    !seedReceipt.viewSampleStaleCount.startsWith('0 / ') ||
    Number(seedReceipt.viewSampleStaleCount.split('/')[1]?.trim() ?? 0) <= 0
  ) {
    throw new Error(
      `Simulator seed profiler/view assertions failed: profiler=${seedReceipt.profilerStaleTransitions}, view=${seedReceipt.viewSampleStaleCount}`,
    );
  }

  const reopenReceipt = await runSimulatorDiagnosticStep(simDevice.udid, 'reopen_verify');
  if (
    reopenReceipt.gitCommitSha !== expectedGitSha ||
    reopenReceipt.restartPositiveDecryptPassed !== true ||
    reopenReceipt.sameNonceAadKeyRotationRejected !== true ||
    reopenReceipt.rotatedNewKeyRoundtripPassed !== true
  ) {
    throw new Error('Simulator reopen_verify assertions failed');
  }

  const wipeReceipt = await runSimulatorDiagnosticStep(simDevice.udid, 'wipe_verify');
  if (
    wipeReceipt.gitCommitSha !== expectedGitSha ||
    wipeReceipt.populatedDisableRestartWiped !== true ||
    wipeReceipt.pendingWipeRestartCleared !== true ||
    wipeReceipt.physicalSlotCountAfterWipe !== 0 ||
    wipeReceipt.physicalDirCountAfterWipe !== 0
  ) {
    throw new Error('Simulator wipe_verify assertions failed');
  }

  const macElectron = await runMacElectronRehearsal();

  const combinedReceipt = {
    schemaVersion: 2,
    gitCommitSha: expectedGitSha,
    desktopTreeSha,
    simulatorDevice: {
      name: simDevice.name,
      udid: simDevice.udid,
      runtime: simDevice.osVersion ?? null,
    },
    iosSimulatorReceipts: {
      seed: seedReceipt,
      reopenVerify: reopenReceipt,
      wipeVerify: wipeReceipt,
    },
    macElectronRehearsal: macElectron,
    verifiedAtIso: new Date().toISOString(),
  };

  const outReceiptPath = path.join(
    appRoot,
    'dist',
    'ios-simulator',
    'phase3-ios-simulator-and-mac-electron-receipt.json',
  );
  fs.mkdirSync(path.dirname(outReceiptPath), { recursive: true });
  fs.writeFileSync(outReceiptPath, JSON.stringify(combinedReceipt, null, 2), 'utf8');
  console.log(`PHASE3_IOS_SIMULATOR_CI_RECEIPT_JSON:${JSON.stringify(combinedReceipt)}`);
}

await main();
