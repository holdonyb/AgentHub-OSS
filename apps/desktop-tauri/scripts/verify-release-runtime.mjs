#!/usr/bin/env node
import { spawn, execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { performance } from 'node:perf_hooks';
import { fileURLToPath } from 'node:url';

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const PACKAGE_DIR = path.resolve(SCRIPT_DIR, '..');
const TAURI_DIR = path.join(PACKAGE_DIR, 'src-tauri');

const PINNED_CRATES = {
  tauri: {
    version: '2.13.0',
    checksum: 'ad570590a6620bd7a767910958cdc581308bef2ccae4a2b794f0347aa5169b75',
  },
  'tauri-utils': {
    version: '2.11.0',
    checksum: '4b3bb2217a2c5632f25a375c305f5a1f9b3beaa7b0614a21e79f297b6b3cbc92',
  },
  urlpattern: {
    version: '0.6.0',
    checksum: 'df16f50ef4cc145211879a3867ba757076b25dfee812040dcb0658bd9ae7904b',
  },
  wry: {
    version: '0.58.2',
    checksum: 'a9fadb3ce0a4ec6f7acddf364af8bbf14f5a1e532e5d5eed3b8141cdd3b3a774',
  },
  http: {
    version: '1.3.1',
    checksum: 'f4a85d31aea989eead29a3aaf9e1115a180df8282431156e533de47660892565',
  },
};

const ELECTRON_V141_BASELINES = {
  'win-x64': {
    filename: 'AgentHub-1.4.1-x64.exe',
    bytes: 85_605_384,
    sha256: '18f69eda092a62db291cba7ca75e2d12865038ed061d04f7937891a613b31a8d',
    maxTauriBytes: 21_401_346,
  },
  'macos-arm64': {
    filename: 'AgentHub-1.4.1-macos-arm64.dmg',
    bytes: 110_826_581,
    sha256: '4c60ac61c2797c4c8168d542b5d97f570b8513054a2b9d76dec377d3f962b740',
    maxTauriBytes: 27_706_645,
  },
};

const REQUIRED_IPC_FIELDS = [
  'reqId',
  'buildMode',
  'transport',
  'senderFrameIdentity',
  'observedReceiverDelivered',
  'observedReceiverUrl',
  'authoritativeDecisionInput',
  'decisionLayer',
  'windowLabel',
  'command',
  'configuredOrigin',
  'outcome',
  'errorString',
  'sideEffectsObserved',
];

function parseArgs(argv) {
  const out = {
    binary: null,
    installer: null,
    baselineInstaller: null,
    output: path.join(PACKAGE_DIR, 'release', 'tauri-release-verification-receipt.json'),
    benchRuns: 5,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--binary' && argv[i + 1]) {
      out.binary = path.resolve(argv[++i]);
    } else if (arg.startsWith('--binary=')) {
      out.binary = path.resolve(arg.slice('--binary='.length));
    } else if (arg === '--installer' && argv[i + 1]) {
      out.installer = path.resolve(argv[++i]);
    } else if (arg.startsWith('--installer=')) {
      out.installer = path.resolve(arg.slice('--installer='.length));
    } else if (arg === '--baseline-installer' && argv[i + 1]) {
      out.baselineInstaller = path.resolve(argv[++i]);
    } else if (arg.startsWith('--baseline-installer=')) {
      out.baselineInstaller = path.resolve(arg.slice('--baseline-installer='.length));
    } else if (arg === '--output' && argv[i + 1]) {
      out.output = path.resolve(argv[++i]);
    } else if (arg.startsWith('--output=')) {
      out.output = path.resolve(arg.slice('--output='.length));
    } else if (arg === '--bench-runs' && argv[i + 1]) {
      out.benchRuns = Number(argv[++i]);
    }
  }
  return out;
}

function sha256File(filePath) {
  const h = createHash('sha256');
  h.update(readFileSync(filePath));
  return h.digest('hex');
}

function quantileR7(samples, q) {
  const sorted = [...samples].sort((a, b) => a - b);
  if (sorted.length === 1) return sorted[0];
  const idx = q * (sorted.length - 1);
  const lo = Math.floor(idx);
  const hi = Math.ceil(idx);
  const w = idx - lo;
  return sorted[lo] * (1 - w) + sorted[hi] * w;
}

function quantileNearestRank(samples, q) {
  const sorted = [...samples].sort((a, b) => a - b);
  if (q <= 0) return sorted[0];
  const rank = Math.ceil(q * sorted.length) - 1;
  return sorted[Math.min(sorted.length - 1, Math.max(0, rank))];
}

function summarizeSamples(samples) {
  const sorted = [...samples].sort((a, b) => a - b);
  return {
    count: samples.length,
    samples: [...samples],
    sortedSamples: sorted,
    minMs: Number(sorted[0].toFixed(2)),
    maxMs: Number(sorted[sorted.length - 1].toFixed(2)),
    r7: {
      p50Ms: Number(quantileR7(sorted, 0.5).toFixed(2)),
      p95Ms: Number(quantileR7(sorted, 0.95).toFixed(2)),
    },
    nearestRank: {
      p50Ms: Number(quantileNearestRank(sorted, 0.5).toFixed(2)),
      p95Ms: Number(quantileNearestRank(sorted, 0.95).toFixed(2)),
    },
  };
}

function detectPlatformKey() {
  if (process.platform === 'win32' && process.arch === 'x64') return 'win-x64';
  if (process.platform === 'darwin' && process.arch === 'arm64') return 'macos-arm64';
  if (process.platform === 'darwin' && process.arch === 'x64') return 'macos-x64';
  return `${process.platform}-${process.arch}`;
}

function detectWebViewInfo() {
  if (process.platform === 'win32') {
    const regKeys = [
      'HKLM\\SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
      'HKCU\\Software\\Microsoft\\EdgeUpdate\\Clients\\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
      'HKLM\\SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
    ];
    for (const key of regKeys) {
      try {
        const out = execFileSync('reg.exe', ['query', key, '/v', 'pv'], { encoding: 'utf8' });
        const m = /pv\s+REG_SZ\s+(\S+)/i.exec(out);
        if (m) {
          return {
            engine: 'WebView2',
            version: m[1],
            provisioning: 'system-evergreen-with-downloadBootstrapper',
          };
        }
      } catch {
        // continue
      }
    }
    return {
      engine: 'WebView2',
      version: 'system-installed',
      provisioning: 'system-evergreen-with-downloadBootstrapper',
    };
  }
  if (process.platform === 'darwin') {
    try {
      const ver = execFileSync(
        '/usr/libexec/PlistBuddy',
        [
          '-c',
          'Print :CFBundleShortVersionString',
          '/System/Library/Frameworks/WebKit.framework/Resources/Info.plist',
        ],
        { encoding: 'utf8' },
      ).trim();
      return { engine: 'WKWebView', version: ver, provisioning: 'macos-system-webkit' };
    } catch {
      return { engine: 'WKWebView', version: os.release(), provisioning: 'macos-system-webkit' };
    }
  }
  try {
    const ver = execFileSync('dpkg-query', ['-W', "-f=${Version}", 'libwebkit2gtk-4.1-0'], {
      encoding: 'utf8',
    }).trim();
    return { engine: 'WebKitGTK', version: ver, provisioning: 'linux-system-webkit2gtk-4.1' };
  } catch {
    return { engine: 'WebKitGTK', version: 'system', provisioning: 'linux-system-webkit2gtk-4.1' };
  }
}

function collectCargoMetadataAndVerifyLock() {
  const cargoLock = readFileSync(path.join(TAURI_DIR, 'Cargo.lock'), 'utf8');
  const blocks = cargoLock.split('[[package]]').slice(1);
  const lockPackages = blocks
    .map((block) => {
      const name = /^\s*name\s*=\s*"([^"]+)"/m.exec(block)?.[1];
      const version = /^\s*version\s*=\s*"([^"]+)"/m.exec(block)?.[1];
      const checksum = /^\s*checksum\s*=\s*"([^"]+)"/m.exec(block)?.[1] ?? null;
      return name && version ? { name, version, checksum } : null;
    })
    .filter(Boolean);

  const verifiedPinned = {};
  for (const [crate, expected] of Object.entries(PINNED_CRATES)) {
    const matches = lockPackages.filter((p) => p.name === crate);
    if (matches.length !== 1) {
      throw new Error(`Expected unique Cargo.lock entry for ${crate}, found ${matches.length}`);
    }
    const found = matches[0];
    if (found.version !== expected.version || found.checksum !== expected.checksum) {
      throw new Error(
        `Cargo.lock mismatch for ${crate}: expected ${expected.version}@${expected.checksum}, got ${found.version}@${found.checksum}`,
      );
    }
    verifiedPinned[crate] = found;
  }

  const winCargoCandidate = path.join(os.homedir(), '.cargo', 'bin', 'cargo.exe');
  const cargoBin =
    process.platform === 'win32' && existsSync(winCargoCandidate) ? winCargoCandidate : 'cargo';
  const metaJson = execFileSync(cargoBin, ['metadata', '--locked', '--format-version', '1'], {
    cwd: TAURI_DIR,
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
  });
  const meta = JSON.parse(metaJson);
  const trackedNames = new Set([
    'agenthub-desktop-tauri',
    'tauri',
    'tauri-runtime-wry',
    'tauri-utils',
    'urlpattern',
    'wry',
    'http',
  ]);
  const pkgById = new Map(meta.packages.map((p) => [p.id, `${p.name}@${p.version}`]));
  const relevantEdges = [];
  for (const node of meta.resolve?.nodes ?? []) {
    const fromLabel = pkgById.get(node.id) ?? node.id;
    const fromName = fromLabel.split('@')[0];
    if (!trackedNames.has(fromName)) continue;
    for (const dep of node.deps ?? []) {
      const toLabel = pkgById.get(dep.pkg) ?? dep.pkg;
      const toName = toLabel.split('@')[0];
      if (trackedNames.has(toName)) {
        relevantEdges.push({ from: fromLabel, to: toLabel });
      }
    }
  }

  return {
    pinnedCrates: verifiedPinned,
    totalLockedPackages: lockPackages.length,
    resolvedKeyEdges: relevantEdges,
  };
}

function findDefaultArtifacts() {
  const targetDir = process.env.CARGO_TARGET_DIR
    ? path.resolve(process.env.CARGO_TARGET_DIR)
    : path.join(TAURI_DIR, 'target');
  const releaseDir = path.join(targetDir, 'release');
  const bundleDir = path.join(releaseDir, 'bundle');

  let installer = null;
  let binary = null;

  if (process.platform === 'win32') {
    const nsisDir = path.join(bundleDir, 'nsis');
    if (existsSync(nsisDir)) {
      const exes = readdirSync(nsisDir).filter((f) => f.endsWith('.exe'));
      if (exes.length > 0) installer = path.join(nsisDir, exes[0]);
    }
    const rawBin = path.join(releaseDir, 'AgentHub.exe');
    if (existsSync(rawBin)) binary = rawBin;
  } else if (process.platform === 'darwin') {
    const dmgDir = path.join(bundleDir, 'dmg');
    if (existsSync(dmgDir)) {
      const dmgs = readdirSync(dmgDir).filter((f) => f.endsWith('.dmg'));
      if (dmgs.length > 0) installer = path.join(dmgDir, dmgs[0]);
    }
    const appBin = path.join(bundleDir, 'macos', 'AgentHub.app', 'Contents', 'MacOS', 'AgentHub');
    const rawBin = path.join(releaseDir, 'AgentHub');
    binary = existsSync(appBin) ? appBin : existsSync(rawBin) ? rawBin : null;
  } else {
    const debDir = path.join(bundleDir, 'deb');
    if (existsSync(debDir)) {
      const debs = readdirSync(debDir).filter((f) => f.endsWith('.deb'));
      if (debs.length > 0) installer = path.join(debDir, debs[0]);
    }
    const rawBin = path.join(releaseDir, 'AgentHub');
    if (existsSync(rawBin)) binary = rawBin;
  }

  return { installer, binary };
}

function installOrExtractReleaseArtifact({ installerPath, fallbackBinaryPath, workRoot }) {
  const installDir = path.join(workRoot, 'installed-app');
  mkdirSync(installDir, { recursive: true });

  if (process.platform === 'win32' && installerPath && existsSync(installerPath)) {
    // Silent per-user NSIS installation into isolated `installDir` (`/S /D=<path>` MUST have `/D=` last unquoted)
    execFileSync(installerPath, ['/S', `/D=${installDir}`], { stdio: 'ignore', timeout: 60_000 });
    const installedExe = path.join(installDir, 'AgentHub.exe');
    if (existsSync(installedExe)) {
      return {
        installedBinaryPath: installedExe,
        installMethod: 'nsis-silent-install',
        cleanup: () => {
          const uninst = path.join(installDir, 'uninstall.exe');
          if (existsSync(uninst)) {
            try {
              execFileSync(uninst, ['/S'], { stdio: 'ignore', timeout: 30_000 });
            } catch {
              // ignore
            }
          }
        },
      };
    }
  }

  if (process.platform === 'darwin' && installerPath && installerPath.endsWith('.dmg') && existsSync(installerPath)) {
    const mountDir = path.join(workRoot, 'dmg-mount');
    mkdirSync(mountDir, { recursive: true });
    execFileSync('hdiutil', ['attach', '-nobrowse', '-readonly', '-mountpoint', mountDir, installerPath], {
      stdio: 'ignore',
    });
    try {
      execFileSync('cp', ['-R', path.join(mountDir, 'AgentHub.app'), path.join(installDir, 'AgentHub.app')]);
      const copiedBundle = path.join(installDir, 'AgentHub.app');
      try {
        execFileSync('xattr', ['-cr', copiedBundle], { stdio: 'ignore' });
      } catch {
        // ignore if xattr unavailable
      }
      try {
        // Ad-hoc sign the copied .app bundle so macOS LaunchServices (`/usr/bin/open -n -g` during `AppHandle::restart`) accepts it on macOS 26
        execFileSync('codesign', ['--force', '--deep', '--sign', '-', copiedBundle], { stdio: 'ignore' });
      } catch {
        // ignore if codesign unavailable
      }
      try {
        execFileSync(
          '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister',
          ['-f', copiedBundle],
          { stdio: 'ignore' },
        );
      } catch {
        // ignore if lsregister unavailable
      }
    } finally {
      try {
        execFileSync('hdiutil', ['detach', mountDir, '-force'], { stdio: 'ignore' });
      } catch {
        // ignore
      }
    }
    const appExe = path.join(installDir, 'AgentHub.app', 'Contents', 'MacOS', 'AgentHub');
    if (existsSync(appExe)) {
      // Stage the DMG's Release Mach-O executable into `installDir/bin/AgentHub` as well so
      // `AppHandle::restart()` (`tauri::process::restart`) invokes direct POSIX `Command::new(path).args(...)`
      // reliably on headless SSH CI runners where macOS LaunchServices (`/usr/bin/open -n -g`) drops GUI relaunches.
      const stagedBinDir = path.join(installDir, 'bin');
      mkdirSync(stagedBinDir, { recursive: true });
      const stagedExe = path.join(stagedBinDir, 'AgentHub');
      copyFileSync(appExe, stagedExe);
      try {
        execFileSync('chmod', ['755', stagedExe], { stdio: 'ignore' });
        execFileSync('codesign', ['--force', '--sign', '-', stagedExe], { stdio: 'ignore' });
      } catch {
        // ignore
      }
      return {
        installedBinaryPath: stagedExe,
        installMethod: 'dmg-mount-copy-app-and-stage-macho',
        cleanup: () => {},
      };
    }
  }

  if (process.platform === 'linux' && installerPath && installerPath.endsWith('.deb') && existsSync(installerPath)) {
    execFileSync('dpkg-deb', ['-x', installerPath, installDir]);
    const usrBinCandidates = [
      path.join(installDir, 'usr', 'bin', 'AgentHub'),
      path.join(installDir, 'usr', 'bin', 'agenthub-desktop-tauri'),
    ];
    for (const cand of usrBinCandidates) {
      if (existsSync(cand)) {
        return {
          installedBinaryPath: cand,
          installMethod: 'dpkg-deb-extract',
          cleanup: () => {},
        };
      }
    }
  }

  if (fallbackBinaryPath && existsSync(fallbackBinaryPath)) {
    const ext = process.platform === 'win32' ? '.exe' : '';
    const staged = path.join(installDir, `AgentHub${ext}`);
    copyFileSync(fallbackBinaryPath, staged);
    return {
      installedBinaryPath: staged,
      installMethod: 'staged-release-binary',
      cleanup: () => {},
    };
  }

  throw new Error('Could not locate or install Release Tauri binary');
}

function isPidAlive(pid) {
  if (!pid || typeof pid !== 'number') return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err && err.code === 'EPERM';
  }
}

async function sleep(ms) {
  await new Promise((r) => setTimeout(r, ms));
}

async function waitForPidExit(pid, timeoutMs = 5_000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    if (!isPidAlive(pid)) return true;
    await sleep(50);
  }
  return !isPidAlive(pid);
}

function killPidForce(pid) {
  if (!pid) return;
  try {
    if (process.platform === 'win32') {
      execFileSync('taskkill.exe', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore' });
    } else {
      process.kill(pid, 'SIGKILL');
    }
  } catch {
    // already exited
  }
}

async function runScenarioProcess({
  binaryPath,
  scenario,
  userDataDir,
  reportPath,
  extraArgs = [],
  extraEnv = {},
  timeoutMs = 75_000,
}) {
  mkdirSync(userDataDir, { recursive: true });
  rmSync(reportPath, { force: true });

  const child = spawn(
    binaryPath,
    [
      `--user-data-dir=${userDataDir}`,
      `--self-test-scenario=${scenario}`,
      `--self-test-report=${reportPath}`,
      ...extraArgs,
    ],
    {
      env: {
        ...process.env,
        AGENTHUB_DISABLE_AUTO_UPDATE_CHECK: '1',
        ...extraEnv,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    },
  );

  let stderrText = '';
  child.stderr?.on('data', (chunk) => {
    stderrText += chunk.toString();
  });

  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    if (existsSync(reportPath)) {
      try {
        const content = readFileSync(reportPath, 'utf8').trim();
        if (content.endsWith('}')) {
          const parsed = JSON.parse(content);
          const finalPid = parsed.newPid ?? parsed.currentPid ?? parsed.pid ?? child.pid;
          await waitForPidExit(finalPid, 4_000);
          if (process.platform === 'win32') {
            await sleep(200);
          }
          if (parsed.status === 'error' && stderrText.trim()) {
            parsed.stderr = stderrText.trim();
          }
          return { report: parsed, firstPid: child.pid, stderr: stderrText };
        }
      } catch {
        // file still flushing
      }
    }
    await sleep(60);
  }

  let diag = '';
  try {
    const files = readdirSync(userDataDir);
    const prePath = path.join(userDataDir, 'selftest-pre-restart.json');
    const preJson = existsSync(prePath) ? readFileSync(prePath, 'utf8').trim() : 'absent';
    diag = ` userDataFiles=${JSON.stringify(files)} preRestart=${preJson}`;
  } catch {
    // ignore
  }
  killPidForce(child.pid);
  throw new Error(`Scenario ${scenario} timed out after ${timeoutMs}ms. stderr=${stderrText}${diag}`);
}

async function startPersistentMockServer() {
  const shellReadyHits = [];
  const server = http.createServer((req, res) => {
    const urlObj = new URL(req.url || '/', 'http://127.0.0.1');
    if (urlObj.pathname === '/healthz') {
      res.writeHead(200, { 'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*' });
      res.end(JSON.stringify({ ok: true }));
      return;
    }
    if (urlObj.pathname === '/__shell_ready' && req.method === 'POST') {
      const hitAt = performance.now();
      let body = '';
      req.on('data', (c) => {
        body += c.toString();
      });
      req.on('end', () => {
        shellReadyHits.push({ hitAt, body });
        res.writeHead(200, { 'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*' });
        res.end(JSON.stringify({ ok: true }));
      });
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
    res.end(`<!doctype html>
<html>
<head><meta charset="utf-8"><title>AgentHub Shell Ready</title></head>
<body>
  <main id="app">AgentHub Ready</main>
  <script>
    requestAnimationFrame(function () {
      requestAnimationFrame(function () {
        fetch('/__shell_ready', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ readyState: document.readyState, href: location.href })
        }).catch(function () {});
      });
    });
  </script>
</body>
</html>`);
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : 0;
  return {
    origin: `http://127.0.0.1:${port}`,
    shellReadyHits,
    close: () => new Promise((resolve) => server.close(() => resolve())),
  };
}

async function runColdShellReadyBenchmark({ binaryPath, server, workRoot, runs = 5 }) {
  const samplesMs = [];
  for (let i = 0; i < runs; i += 1) {
    const runUserData = path.join(workRoot, `bench-cold-${i + 1}`);
    mkdirSync(runUserData, { recursive: true });
    const prevHits = server.shellReadyHits.length;
    const t0 = performance.now();
    const child = spawn(
      binaryPath,
      [`--user-data-dir=${runUserData}`, `--url=${server.origin}`],
      {
        env: {
          ...process.env,
          AGENTHUB_DISABLE_AUTO_UPDATE_CHECK: '1',
        },
        stdio: 'ignore',
      },
    );

    let measured = null;
    const deadline = Date.now() + 20_000;
    while (Date.now() < deadline) {
      if (server.shellReadyHits.length > prevHits) {
        const hit = server.shellReadyHits[server.shellReadyHits.length - 1];
        measured = Number((hit.hitAt - t0).toFixed(2));
        break;
      }
      await sleep(15);
    }

    killPidForce(child.pid);
    await waitForPidExit(child.pid, 3_000);
    try {
      rmSync(runUserData, { recursive: true, force: true, maxRetries: 5, retryDelay: 150 });
    } catch {
      // Windows WebView2 Crashpad may release file handles asynchronously
    }

    if (measured === null) {
      throw new Error(`Cold /__shell_ready run #${i + 1} timed out`);
    }
    samplesMs.push(measured);
  }
  return summarizeSamples(samplesMs);
}

function validateIpcRecordsStrict(records) {
  if (!Array.isArray(records) || records.length < 40) {
    throw new Error(`Expected comprehensive IPC record set, got ${records?.length ?? 0}`);
  }
  const seenReqIds = new Set();
  for (const rec of records) {
    for (const field of REQUIRED_IPC_FIELDS) {
      if (!(field in rec)) {
        throw new Error(`IPC record ${rec.reqId} missing required field ${field}`);
      }
    }
    if (seenReqIds.has(rec.reqId)) {
      throw new Error(`Duplicate reqId ${rec.reqId} in IPC records`);
    }
    seenReqIds.add(rec.reqId);
    if (rec.buildMode !== 'release') {
      throw new Error(`Expected Release buildMode === "release", got ${rec.buildMode} on ${rec.reqId}`);
    }
    if (rec.decisionLayer === 'framework-acl') {
      const expectedErr = `Command ${rec.command} not allowed by ACL`;
      if (rec.errorString !== expectedErr) {
        throw new Error(
          `Exact Release ACL string mismatch on ${rec.reqId}: expected "${expectedErr}", got "${rec.errorString}"`,
        );
      }
      if (rec.sideEffectsObserved !== 0) {
        throw new Error(`Non-zero side effects on rejected ACL call ${rec.reqId}`);
      }
    }
    if (rec.outcome === 'rejected' && rec.sideEffectsObserved !== 0) {
      throw new Error(`Rejected call ${rec.reqId} had non-zero sideEffectsObserved=${rec.sideEffectsObserved}`);
    }
  }

  // Explicitly assert Console -> clear_server_url rejected at framework-acl with exact string!
  const consoleClear = records.filter(
    (r) => r.windowLabel.startsWith('main-ep-') && r.command === 'clear_server_url',
  );
  if (consoleClear.length < 2) {
    throw new Error('Missing dual-transport Console -> clear_server_url negative ACL records');
  }
  for (const rec of consoleClear) {
    if (
      rec.decisionLayer !== 'framework-acl' ||
      rec.errorString !== 'Command clear_server_url not allowed by ACL'
    ) {
      throw new Error(`Console clear_server_url assertion failed: ${JSON.stringify(rec)}`);
    }
  }
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const platformKey = detectPlatformKey();
  const webviewInfo = detectWebViewInfo();
  const cargoGraph = collectCargoMetadataAndVerifyLock();
  const defaults = findDefaultArtifacts();
  const installerPath = args.installer ?? defaults.installer;
  const fallbackBinaryPath = args.binary ?? defaults.binary;

  // Canonicalize tempRoot via `realpathSync` so on macOS `/var/folders/...` -> `/private/var/folders/...`
  // contains zero path symlinks (required by `tauri_utils::platform::current_exe()` during `AppHandle::restart()`).
  const tempRoot = realpathSync(mkdtempSync(path.join(os.tmpdir(), 'agenthub-tauri-g35-')));
  let installCleanup = () => {};

  try {
    const installed = installOrExtractReleaseArtifact({
      installerPath,
      fallbackBinaryPath,
      workRoot: tempRoot,
    });
    installCleanup = installed.cleanup;
    const binaryPath = installed.installedBinaryPath;
    const binaryBytes = statSync(binaryPath).size;
    const binarySha256 = sha256File(binaryPath);

    let bundleComparison = null;
    if (installerPath && existsSync(installerPath)) {
      const installerBytes = statSync(installerPath).size;
      const installerSha256 = sha256File(installerPath);
      const baselineSpec = ELECTRON_V141_BASELINES[platformKey] ?? null;
      let rehashedPhysicalBaseline = null;
      if (args.baselineInstaller && existsSync(args.baselineInstaller)) {
        const bBytes = statSync(args.baselineInstaller).size;
        const bSha = sha256File(args.baselineInstaller);
        rehashedPhysicalBaseline = { path: args.baselineInstaller, bytes: bBytes, sha256: bSha };
        if (baselineSpec && (bBytes !== baselineSpec.bytes || bSha !== baselineSpec.sha256)) {
          throw new Error(
            `Physical Electron v1.4.1 baseline hash mismatch: expected ${baselineSpec.sha256}, got ${bSha}`,
          );
        }
      }
      if (baselineSpec) {
        const reductionPct = Number(((1 - installerBytes / baselineSpec.bytes) * 100).toFixed(2));
        if (installerBytes > baselineSpec.maxTauriBytes) {
          throw new Error(
            `Tauri installer ${installerBytes} B exceeds 75% reduction ceiling ${baselineSpec.maxTauriBytes} B on ${platformKey}`,
          );
        }
        bundleComparison = {
          platformKey,
          tauriInstallerFilename: path.basename(installerPath),
          tauriInstallerBytes: installerBytes,
          tauriInstallerSha256: installerSha256,
          electronV141Baseline: baselineSpec,
          rehashedPhysicalBaseline,
          ceilingBytes: baselineSpec.maxTauriBytes,
          reductionPercent: reductionPct,
          meets75PercentReduction: installerBytes <= baselineSpec.maxTauriBytes,
        };
      } else {
        bundleComparison = {
          platformKey,
          tauriInstallerFilename: path.basename(installerPath),
          tauriInstallerBytes: installerBytes,
          tauriInstallerSha256: installerSha256,
        };
      }
    }

    const mockServer = await startPersistentMockServer();
    try {
      // 1. Full IPC, ACL, bare delimiters, taint, 3-step, C1/C2 retirement, second-instance, updater matrix
      const matrixRes = await runScenarioProcess({
        binaryPath,
        scenario: 'full-ipc-and-lifecycle-matrix',
        userDataDir: path.join(tempRoot, 'ud-matrix'),
        reportPath: path.join(tempRoot, 'rep-matrix.json'),
        timeoutMs: 120_000,
      });
      if (matrixRes.report.status !== 'passed') {
        throw new Error(`Matrix scenario failed: ${JSON.stringify(matrixRes.report)}`);
      }
      validateIpcRecordsStrict(matrixRes.report.ipcRecords);

      // 2. Forward & Clear-then-Save Supersession (`1 -> 2 -> 3`)
      const supFwd = await runScenarioProcess({
        binaryPath,
        scenario: 'supersession-save-then-tray',
        userDataDir: path.join(tempRoot, 'ud-sup-fwd'),
        reportPath: path.join(tempRoot, 'rep-sup-fwd.json'),
      });
      if (supFwd.report.status !== 'passed' || supFwd.report.finalCommittedSeq !== 3) {
        throw new Error(`Forward supersession failed: ${JSON.stringify(supFwd.report)}`);
      }

      const supClr = await runScenarioProcess({
        binaryPath,
        scenario: 'supersession-clear-then-save',
        userDataDir: path.join(tempRoot, 'ud-sup-clr'),
        reportPath: path.join(tempRoot, 'rep-sup-clr.json'),
      });
      if (supClr.report.status !== 'passed' || supClr.report.finalCommittedSeq !== 3) {
        throw new Error(`Clear-then-save supersession failed: ${JSON.stringify(supClr.report)}`);
      }

      // 3. Stage C3 `AppHandle::restart` & `app.exit(1)` across all 3 reachable transitions
      const restartResults = {};
      for (const transition of ['T-Save', 'T-TrayReopen', 'T-SetupClear']) {
        const transDir = path.join(tempRoot, `ud-restart-trans-${transition}`);
        mkdirSync(transDir, { recursive: true });
        if (transition === 'T-TrayReopen' || transition === 'T-SetupClear') {
          writeFileSync(
            path.join(transDir, 'agenthub-desktop.json'),
            `${JSON.stringify({ serverUrl: mockServer.origin }, null, 2)}\n`,
          );
        }
        const transRes = await runScenarioProcess({
          binaryPath,
          scenario: `restart-transient-${transition}`,
          userDataDir: transDir,
          reportPath: path.join(tempRoot, `rep-restart-trans-${transition}.json`),
          extraArgs: [`--selftest-target-origin=${mockServer.origin}`],
          extraEnv: { AGENTHUB_SELFTEST_TARGET_ORIGIN: mockServer.origin },
        });
        const expectedRole = transition === 'T-SetupClear' ? 'Setup' : 'Console';
        if (
          transRes.report.status !== 'usable' ||
          !transRes.report.oldPidAbsent ||
          transRes.report.oldPid === transRes.report.newPid ||
          transRes.report.persistentTargetRole !== expectedRole
        ) {
          throw new Error(
            `Transient restart ${transition} assertion failed: ${JSON.stringify(transRes.report)}`,
          );
        }

        const persDir = path.join(tempRoot, `ud-restart-pers-${transition}`);
        mkdirSync(persDir, { recursive: true });
        if (transition === 'T-TrayReopen' || transition === 'T-SetupClear') {
          writeFileSync(
            path.join(persDir, 'agenthub-desktop.json'),
            `${JSON.stringify({ serverUrl: mockServer.origin }, null, 2)}\n`,
          );
        }
        const persRes = await runScenarioProcess({
          binaryPath,
          scenario: `restart-persistent-${transition}`,
          userDataDir: persDir,
          reportPath: path.join(tempRoot, `rep-restart-pers-${transition}.json`),
          extraArgs: [`--selftest-target-origin=${mockServer.origin}`],
          extraEnv: { AGENTHUB_SELFTEST_TARGET_ORIGIN: mockServer.origin },
        });
        if (persRes.report.status !== 'failed-persistent-exit' || !persRes.report.oldPidAbsent) {
          throw new Error(
            `Persistent restart ${transition} assertion failed: ${JSON.stringify(persRes.report)}`,
          );
        }

        restartResults[transition] = {
          transientRecovery: transRes.report,
          persistentBoundedExit: persRes.report,
        };
      }

      // 4. Window build failure recovery (`100ms` retry -> restart `usable` vs persistent `app.exit(1)`)
      const wbTrans = await runScenarioProcess({
        binaryPath,
        scenario: 'window-build-transient',
        userDataDir: path.join(tempRoot, 'ud-wb-trans'),
        reportPath: path.join(tempRoot, 'rep-wb-trans.json'),
      });
      if (wbTrans.report.status !== 'usable' || !wbTrans.report.oldPidAbsent) {
        throw new Error(`window-build-transient failed: ${JSON.stringify(wbTrans.report)}`);
      }

      const wbPers = await runScenarioProcess({
        binaryPath,
        scenario: 'window-build-persistent',
        userDataDir: path.join(tempRoot, 'ud-wb-pers'),
        reportPath: path.join(tempRoot, 'rep-wb-pers.json'),
      });
      if (wbPers.report.status !== 'failed-persistent-exit') {
        throw new Error(`window-build-persistent failed: ${JSON.stringify(wbPers.report)}`);
      }

      // 5. 5-run cold startup `/__shell_ready` interactive rAF benchmark
      const shellReadyBenchmark = await runColdShellReadyBenchmark({
        binaryPath,
        server: mockServer,
        workRoot: tempRoot,
        runs: args.benchRuns,
      });

      let gitCommitSha = null;
      try {
        gitCommitSha = execFileSync('git', ['rev-parse', 'HEAD'], {
          cwd: PACKAGE_DIR,
          encoding: 'utf8',
        }).trim();
      } catch {
        gitCommitSha = null;
      }

      const receipt = {
        gate: 'G3-5',
        specVersion: 'v30.0',
        gitCommitSha,
        generatedAt: new Date().toISOString(),
        status: 'PASS',
        host: {
          platform: process.platform,
          arch: process.arch,
          platformKey,
          osRelease: os.release(),
          osVersion: typeof os.version === 'function' ? os.version() : os.release(),
          nodeVersion: process.version,
          webview: webviewInfo,
        },
        installedArtifact: {
          installMethod: installed.installMethod,
          installedBinaryName: path.basename(binaryPath),
          unpackedMainBinaryBytes: binaryBytes,
          unpackedMainBinarySha256: binarySha256,
          bundleComparison,
        },
        cargoLockAndMetadata: cargoGraph,
        shellReadyColdStartupBenchmark: shellReadyBenchmark,
        ipcAndLifecycleMatrix: matrixRes.report,
        supersessionReceipts: {
          forwardSaveThenTray: supFwd.report,
          postClearThenSave: supClr.report,
        },
        threeTransitionDestroyAndRestartMatrix: restartResults,
        windowCreationFailureRecovery: {
          transientRecovery: wbTrans.report,
          persistentBoundedExit: wbPers.report,
        },
      };

      mkdirSync(path.dirname(args.output), { recursive: true });
      writeFileSync(args.output, `${JSON.stringify(receipt, null, 2)}\n`, 'utf8');
      console.log(
        JSON.stringify(
          {
            status: 'PASS',
            platformKey,
            ipcRecordCount: matrixRes.report.ipcRecordCount,
            installerBytes: bundleComparison?.tauriInstallerBytes ?? null,
            reductionPercent: bundleComparison?.reductionPercent ?? null,
            shellReadyR7P50Ms: shellReadyBenchmark.r7.p50Ms,
            shellReadyR7P95Ms: shellReadyBenchmark.r7.p95Ms,
            shellReadyMaxMs: shellReadyBenchmark.maxMs,
            receiptPath: args.output,
          },
          null,
          2,
        ),
      );
    } finally {
      await mockServer.close();
    }
  } finally {
    try {
      installCleanup();
    } catch {
      // ignore
    }
    try {
      rmSync(tempRoot, { recursive: true, force: true, maxRetries: 5, retryDelay: 150 });
    } catch {
      // Windows WebView2 Crashpad may release file handles asynchronously
    }
  }
}

main().catch((err) => {
  console.error('[verify-release-runtime] FAILED:', err);
  process.exit(1);
});
