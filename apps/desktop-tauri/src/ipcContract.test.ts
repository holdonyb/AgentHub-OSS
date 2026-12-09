import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import {
  CONSOLE_ALLOWED_PERMISSION_SLUGS,
  CUSTOM_PROTOCOL_INVOKE_KEY_HEADER,
  ELECTRON_BASELINE_PACKAGES,
  expectedReleaseAclError,
  INVOKE_KEY_TEMPLATE_PLACEHOLDER,
  isCompleteIpcAuditRecord,
  PINNED_CARGO_LOCK_PACKAGES,
  POST_MESSAGE_INVOKE_KEY_FIELD,
  quantileR7,
  SETUP_ALLOWED_PERMISSION_SLUGS,
  summarizeDistribution,
  TAURI_DECLARED_COMMANDS,
} from './ipcContract.js';

const SRC_DIR = path.dirname(fileURLToPath(import.meta.url));
const TAURI_DIR = path.resolve(SRC_DIR, '..', 'src-tauri');

function parseCargoLockPackages(lockContent: string) {
  const packages: Array<{ name: string; version: string; checksum: string | null }> = [];
  const blocks = lockContent.split('[[package]]').slice(1);
  for (const block of blocks) {
    const nameMatch = /^\s*name\s*=\s*"([^"]+)"/m.exec(block);
    const versionMatch = /^\s*version\s*=\s*"([^"]+)"/m.exec(block);
    const checksumMatch = /^\s*checksum\s*=\s*"([^"]+)"/m.exec(block);
    if (nameMatch && versionMatch) {
      packages.push({
        name: nameMatch[1]!,
        version: versionMatch[1]!,
        checksum: checksumMatch ? checksumMatch[1]! : null,
      });
    }
  }
  return packages;
}

describe('AgentHub Tauri v2 IPC, ACL, and Cargo Lock Contract', () => {
  it('uniquely locks the 5 mandated crates and exact SHA-256 checksums in Cargo.lock', () => {
    const cargoToml = readFileSync(path.join(TAURI_DIR, 'Cargo.toml'), 'utf8');
    expect(cargoToml).toContain(
      'tauri = { version = "=2.13.0", features = ["tray-icon", "dynamic-acl"] }',
    );
    expect(cargoToml).toContain('http = "=1.3.1"');

    const cargoLock = readFileSync(path.join(TAURI_DIR, 'Cargo.lock'), 'utf8');
    const packages = parseCargoLockPackages(cargoLock);

    for (const [crateName, expected] of Object.entries(PINNED_CARGO_LOCK_PACKAGES)) {
      const matches = packages.filter((pkg) => pkg.name === crateName);
      expect(matches).toHaveLength(1);
      expect(matches[0]).toEqual({
        name: crateName,
        version: expected.version,
        checksum: expected.checksum,
      });
    }
  });

  it('declares all 7 commands in build.rs and scopes permission sets strictly by role', () => {
    const buildRs = readFileSync(path.join(TAURI_DIR, 'build.rs'), 'utf8');
    for (const cmd of TAURI_DECLARED_COMMANDS) {
      expect(buildRs).toContain(`"${cmd}"`);
    }

    const setupPerm = readFileSync(
      path.join(TAURI_DIR, 'permissions', 'allow-setup-commands.toml'),
      'utf8',
    );
    const consolePerm = readFileSync(
      path.join(TAURI_DIR, 'permissions', 'allow-console-commands.toml'),
      'utf8',
    );

    for (const slug of SETUP_ALLOWED_PERMISSION_SLUGS) {
      expect(setupPerm).toContain(`"${slug}"`);
    }
    expect(setupPerm).not.toContain('"allow-show-main"');
    expect(setupPerm).not.toContain('"allow-show-island"');
    expect(setupPerm).not.toContain('"allow-open-external-console"');

    for (const slug of CONSOLE_ALLOWED_PERMISSION_SLUGS) {
      expect(consolePerm).toContain(`"${slug}"`);
    }
    expect(consolePerm).not.toContain('"allow-get-config"');
    expect(consolePerm).not.toContain('"allow-save-server-url"');
    expect(consolePerm).not.toContain('"allow-clear-server-url"');
  });

  it('separates the 3 Invoke-Key literals and validates 14-field audit records & NIST R-7 quantiles', () => {
    expect(INVOKE_KEY_TEMPLATE_PLACEHOLDER).toBe('__INVOKE_KEY__');
    expect(POST_MESSAGE_INVOKE_KEY_FIELD).toBe('__TAURI_INVOKE_KEY__');
    expect(CUSTOM_PROTOCOL_INVOKE_KEY_HEADER).toBe('Tauri-Invoke-Key');
    expect(expectedReleaseAclError('clear_server_url')).toBe(
      'Command clear_server_url not allowed by ACL',
    );

    const sampleRecord = {
      reqId: 'req-setup-ping-1',
      buildMode: 'release' as const,
      transport: 'postMessage' as const,
      senderFrameIdentity: 'top:setup-ep-1',
      observedReceiverDelivered: true,
      observedReceiverUrl: 'http://127.0.0.1:45123/__agenthub_setup',
      authoritativeDecisionInput: 'http://127.0.0.1:45123/__agenthub_setup',
      decisionLayer: 'handler-admitted' as const,
      windowLabel: 'setup-ep-1',
      command: 'ipc_transport_ping',
      configuredOrigin: null,
      outcome: 'ok' as const,
      errorString: null,
      sideEffectsObserved: 0,
    };
    expect(isCompleteIpcAuditRecord(sampleRecord)).toBe(true);
    expect(isCompleteIpcAuditRecord({ ...sampleRecord, reqId: '' })).toBe(false);

    // NIST R-7 linear interpolation quantile: index = q * (n - 1)
    expect(quantileR7([10, 20, 30, 40, 50], 0.5)).toBe(30);
    expect(quantileR7([10, 20, 30, 40, 50], 0.95)).toBeCloseTo(48, 6);
    const summary = summarizeDistribution([140, 120, 160, 130, 150]);
    expect(summary.r7.p50).toBe(140);
    expect(summary.max).toBe(160);

    // 75% reduction ceilings vs Electron v1.4.1
    expect(ELECTRON_BASELINE_PACKAGES['win-x64'].maxTauriBytes).toBe(21_401_346);
    expect(ELECTRON_BASELINE_PACKAGES['macos-arm64'].maxTauriBytes).toBe(27_706_645);
  });
});
