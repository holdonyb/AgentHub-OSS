import { createHash } from 'node:crypto';
import { mkdtemp, readdir, readFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import {
  checkForDesktopUpdate,
  compareSemver,
  downloadVerifiedDesktopPackage,
  isAllowedUpdateOrigin,
  isSafeDesktopFilename,
  isValidDesktopPackageSize,
  MAX_DESKTOP_PACKAGE_BYTES,
  resolveDesktopManifestUrl,
  runDesktopUpdateFlow,
  validateDesktopUpdatesManifest,
} from './updateChecker.js';

const VALID_WIN_BYTES = Buffer.from('AgentHub-1.4.1-windows-portable-binary-payload', 'utf8');
const VALID_WIN_SHA256 = createHash('sha256').update(VALID_WIN_BYTES).digest('hex');
const VALID_MAC_ARM_SHA256 = 'a'.repeat(64);
const VALID_MAC_X64_SHA256 = 'b'.repeat(64);

function buildManifest(version = '1.4.2') {
  return {
    version,
    tag: `v${version}`,
    packages: {
      'win-x64': {
        filename: `AgentHub-${version}-x64.exe`,
        sha256: VALID_WIN_SHA256,
        size: VALID_WIN_BYTES.byteLength,
      },
      'macos-arm64': {
        filename: `AgentHub-${version}-macos-arm64.dmg`,
        sha256: VALID_MAC_ARM_SHA256,
        size: 1048576,
      },
      'macos-x64': {
        filename: `AgentHub-${version}-macos-x64.zip`,
        sha256: VALID_MAC_X64_SHA256,
        size: 1048576,
      },
    },
  };
}

describe('AgentHub Tauri Desktop Update Checker', () => {
  it('enforces stricter update origins (https or http://localhost / http://127.0.0.1 only, no credentials)', () => {
    expect(isAllowedUpdateOrigin('https://hub.example.com/console')).toBe('https://hub.example.com');
    expect(isAllowedUpdateOrigin('http://localhost:43080')).toBe('http://localhost:43080');
    expect(isAllowedUpdateOrigin('http://127.0.0.1:8019')).toBe('http://127.0.0.1:8019');
    expect(isAllowedUpdateOrigin('http://[::1]:8019')).toBeNull();
    expect(isAllowedUpdateOrigin('http://hub.example.com')).toBeNull();
    expect(isAllowedUpdateOrigin('http://10.0.0.12:8080')).toBeNull();
    expect(isAllowedUpdateOrigin('http://100.99.254.119:8019')).toBeNull();
    expect(isAllowedUpdateOrigin('http://worker.local:8019')).toBeNull();
    expect(isAllowedUpdateOrigin('https://user:pass@hub.example.com')).toBeNull();
    expect(isAllowedUpdateOrigin('http://user@127.0.0.1:8019')).toBeNull();

    expect(resolveDesktopManifestUrl('https://hub.example.com')).toBe(
      'https://hub.example.com/downloads/desktop/desktop-updates-manifest.json',
    );
    expect(() => resolveDesktopManifestUrl('http://10.0.0.12:8080')).toThrow(/HTTPS/);
  });

  it('validates semver, safe filenames, and strict positive safe integer package sizes <= 600 MiB', () => {
    expect(compareSemver('1.4.2', '1.4.1')).toBe(1);
    expect(compareSemver('1.4.1', '1.4.1-rc.1')).toBe(1);
    expect(compareSemver('1.4.1', '1.4.1')).toBe(0);
    expect(compareSemver('1.3.9', '1.4.1')).toBe(-1);

    expect(isSafeDesktopFilename('AgentHub-1.4.2-x64.exe')).toBe(true);
    expect(isSafeDesktopFilename('AgentHub-1.4.2-macos-arm64.dmg')).toBe(true);
    expect(isSafeDesktopFilename('AgentHub-1.4.2-macos-arm64.zip')).toBe(true);
    expect(isSafeDesktopFilename('AgentHub-1.4.2.msi')).toBe(false);
    expect(isSafeDesktopFilename('../AgentHub-1.4.2-x64.exe')).toBe(false);
    expect(isSafeDesktopFilename('AgentHub-1.4.2..exe')).toBe(false);

    expect(MAX_DESKTOP_PACKAGE_BYTES).toBe(629_145_600);
    expect(isValidDesktopPackageSize(1)).toBe(true);
    expect(isValidDesktopPackageSize(MAX_DESKTOP_PACKAGE_BYTES)).toBe(true);
    expect(isValidDesktopPackageSize(0)).toBe(false);
    expect(isValidDesktopPackageSize(-10)).toBe(false);
    expect(isValidDesktopPackageSize(128.5)).toBe(false);
    expect(isValidDesktopPackageSize(Number.NaN)).toBe(false);
    expect(isValidDesktopPackageSize(Number.POSITIVE_INFINITY)).toBe(false);
    expect(isValidDesktopPackageSize(MAX_DESKTOP_PACKAGE_BYTES + 1)).toBe(false);

    for (const invalidSize of [0, -1, 42.75, MAX_DESKTOP_PACKAGE_BYTES + 1]) {
      expect(() =>
        validateDesktopUpdatesManifest({
          version: '1.4.2',
          tag: 'v1.4.2',
          packages: {
            'win-x64': {
              filename: 'AgentHub-1.4.2-x64.exe',
              sha256: VALID_WIN_SHA256,
              size: invalidSize,
            },
          },
        }),
      ).toThrow(/文件大小/);
    }
  });

  it('rejects redirects during update check and package download', async () => {
    const redirectManifestFetch = vi.fn(async () => new Response('', { status: 302 }));
    const res = await checkForDesktopUpdate({
      serverOrigin: 'https://hub.example.com',
      currentVersion: '1.4.1',
      fetchImpl: redirectManifestFetch,
    });
    expect(res.status).toBe('error');

    const tempDir = await mkdtemp(path.join(os.tmpdir(), 'agenthub-tauri-redir-'));
    try {
      await expect(
        downloadVerifiedDesktopPackage({
          downloadUrl: 'https://hub.example.com/downloads/desktop/AgentHub-1.4.2-x64.exe',
          packageInfo: {
            filename: 'AgentHub-1.4.2-x64.exe',
            sha256: VALID_WIN_SHA256,
            size: VALID_WIN_BYTES.byteLength,
          },
          destinationDir: tempDir,
          fetchImpl: redirectManifestFetch,
        }),
      ).rejects.toThrow(/重定向/);
      expect(await readdir(tempDir).catch(() => [])).toEqual([]);
    } finally {
      await rm(tempDir, { recursive: true, force: true });
    }
  });

  it('enforces streaming cap, exact EOF byte count, SHA-256 verification, and zero .part residue', async () => {
    const tempDir = await mkdtemp(path.join(os.tmpdir(), 'agenthub-tauri-upd-'));
    try {
      const okFetch = vi.fn(async () => new Response(VALID_WIN_BYTES, { status: 200 }));
      const savedPath = await downloadVerifiedDesktopPackage({
        downloadUrl: 'http://127.0.0.1:43080/downloads/desktop/AgentHub-1.4.2-x64.exe',
        packageInfo: {
          filename: 'AgentHub-1.4.2-x64.exe',
          sha256: VALID_WIN_SHA256,
          size: VALID_WIN_BYTES.byteLength,
        },
        destinationDir: tempDir,
        fetchImpl: okFetch,
      });
      expect(await readFile(savedPath)).toEqual(VALID_WIN_BYTES);
      expect(await readdir(tempDir)).toEqual(['AgentHub-1.4.2-x64.exe']);

      // Truncated EOF stream (< declared size)
      const shortDir = path.join(tempDir, 'short');
      const shortFetch = vi.fn(
        async () => new Response(VALID_WIN_BYTES.subarray(0, 10), { status: 200 }),
      );
      await expect(
        downloadVerifiedDesktopPackage({
          downloadUrl: 'https://hub.example.com/downloads/desktop/AgentHub-1.4.2-x64.exe',
          packageInfo: {
            filename: 'AgentHub-1.4.2-x64.exe',
            sha256: VALID_WIN_SHA256,
            size: VALID_WIN_BYTES.byteLength,
          },
          destinationDir: shortDir,
          fetchImpl: shortFetch,
        }),
      ).rejects.toThrow(/大小/);
      expect(await readdir(shortDir).catch(() => [])).toEqual([]);

      // Tampered SHA-256
      const tamperedBytes = Buffer.from(VALID_WIN_BYTES);
      tamperedBytes[0] ^= 0xff;
      const tamperedDir = path.join(tempDir, 'tampered');
      const badFetch = vi.fn(async () => new Response(tamperedBytes, { status: 200 }));
      await expect(
        downloadVerifiedDesktopPackage({
          downloadUrl: 'https://hub.example.com/downloads/desktop/AgentHub-1.4.2-x64.exe',
          packageInfo: {
            filename: 'AgentHub-1.4.2-x64.exe',
            sha256: VALID_WIN_SHA256,
            size: tamperedBytes.byteLength,
          },
          destinationDir: tamperedDir,
          fetchImpl: badFetch,
        }),
      ).rejects.toThrow(/SHA-256/);
      expect(await readdir(tamperedDir).catch(() => [])).toEqual([]);

      // Streaming cap abort
      let chunksPulled = 0;
      const runawayDir = path.join(tempDir, 'runaway');
      const runawayStream = new ReadableStream<Uint8Array>({
        pull(controller) {
          chunksPulled += 1;
          controller.enqueue(new Uint8Array(32));
        },
      });
      const runawayFetch = vi.fn(async () => new Response(runawayStream, { status: 200 }));
      await expect(
        downloadVerifiedDesktopPackage({
          downloadUrl: 'https://hub.example.com/downloads/desktop/AgentHub-1.4.2-x64.exe',
          packageInfo: {
            filename: 'AgentHub-1.4.2-x64.exe',
            sha256: VALID_WIN_SHA256,
            size: 48,
          },
          destinationDir: runawayDir,
          fetchImpl: runawayFetch,
        }),
      ).rejects.toThrow(/大小/);
      expect(chunksPulled).toBeLessThanOrEqual(3);
      expect(await readdir(runawayDir).catch(() => [])).toEqual([]);
    } finally {
      await rm(tempDir, { recursive: true, force: true });
    }
  });

  it('drives interactive and background update dialog flows identically to Electron', async () => {
    const tempDir = await mkdtemp(path.join(os.tmpdir(), 'agenthub-tauri-flow-'));
    try {
      const fetchMock = vi.fn(async (url: string) => {
        if (url.endsWith('/desktop-updates-manifest.json')) {
          return new Response(JSON.stringify(buildManifest('1.4.2')), { status: 200 });
        }
        if (url.endsWith('/AgentHub-1.4.2-x64.exe')) {
          return new Response(VALID_WIN_BYTES, { status: 200 });
        }
        return new Response('not found', { status: 404 });
      });

      const showMessageBox = vi
        .fn()
        .mockResolvedValueOnce({ response: 0 })
        .mockResolvedValueOnce({ response: 0 });
      const openExternal = vi.fn();
      const showItemInFolder = vi.fn();

      await runDesktopUpdateFlow({
        serverOrigin: 'https://hub.example.com',
        currentVersion: '1.4.1',
        interactive: true,
        platform: 'win32',
        arch: 'x64',
        fetchImpl: fetchMock,
        ui: {
          showMessageBox,
          openExternal,
          showItemInFolder,
          getDownloadsDir: () => tempDir,
        },
      });

      expect(showMessageBox).toHaveBeenCalledTimes(2);
      expect(showItemInFolder).toHaveBeenCalledWith(path.join(tempDir, 'AgentHub-1.4.2-x64.exe'));
      expect(openExternal).not.toHaveBeenCalled();
    } finally {
      await rm(tempDir, { recursive: true, force: true });
    }
  });
});
