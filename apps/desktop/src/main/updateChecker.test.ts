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
  MAX_DESKTOP_PACKAGE_BYTES,
  resolveDesktopManifestUrl,
  runDesktopUpdateFlow,
  validateDesktopUpdatesManifest,
} from './updateChecker.js';

const VALID_WIN_BYTES = Buffer.from('AgentHub-1.4.0-windows-portable-binary-payload', 'utf8');
const VALID_WIN_SHA256 = createHash('sha256').update(VALID_WIN_BYTES).digest('hex');
const VALID_MAC_ARM_SHA256 = 'a'.repeat(64);
const VALID_MAC_X64_SHA256 = 'b'.repeat(64);

function buildManifest(version = '1.4.0') {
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
        filename: `AgentHub-${version}-macos-x64.dmg`,
        sha256: VALID_MAC_X64_SHA256,
        size: 1048576,
      },
    },
  };
}

describe('Desktop Update Checker', () => {
  it('enforces HTTPS for remote update origins while allowing localhost dev', () => {
    expect(isAllowedUpdateOrigin('https://hub.example.com/console')).toBe('https://hub.example.com');
    expect(isAllowedUpdateOrigin('http://localhost:43080')).toBe('http://localhost:43080');
    expect(isAllowedUpdateOrigin('http://127.0.0.1:8019')).toBe('http://127.0.0.1:8019');
    expect(isAllowedUpdateOrigin('http://hub.example.com')).toBeNull();
    expect(isAllowedUpdateOrigin('http://10.0.0.12:8080')).toBeNull();
    expect(isAllowedUpdateOrigin('https://user:pass@hub.example.com')).toBeNull();

    expect(resolveDesktopManifestUrl('https://hub.example.com')).toBe(
      'https://hub.example.com/downloads/desktop/desktop-updates-manifest.json',
    );
    expect(() => resolveDesktopManifestUrl('http://hub.example.com')).toThrow(/HTTPS/);
  });

  it('validates semver ordering, SHA-256 hex digests, and safe filenames', () => {
    expect(compareSemver('1.4.0', '1.3.0')).toBe(1);
    expect(compareSemver('1.4.0', '1.4.0-rc.1')).toBe(1);
    expect(compareSemver('1.4.0', '1.4.0')).toBe(0);
    expect(compareSemver('1.3.9', '1.4.0')).toBe(-1);

    const parsed = validateDesktopUpdatesManifest(buildManifest('1.4.0'));
    expect(parsed.version).toBe('1.4.0');
    expect(parsed.packages['win-x64']?.sha256).toBe(VALID_WIN_SHA256);

    expect(() =>
      validateDesktopUpdatesManifest({
        ...buildManifest('1.4.0'),
        version: 'v1.4.0',
      }),
    ).toThrow(/版本号/);

    expect(() =>
      validateDesktopUpdatesManifest({
        version: '1.4.0',
        tag: 'v1.4.0',
        packages: {
          'win-x64': {
            filename: '../AgentHub-1.4.0-x64.exe',
            sha256: VALID_WIN_SHA256,
            size: 100,
          },
        },
      }),
    ).toThrow(/文件名/);

    expect(() =>
      validateDesktopUpdatesManifest({
        version: '1.4.0',
        tag: 'v1.4.0',
        packages: {
          'win-x64': {
            filename: 'AgentHub-1.4.0-x64.exe',
            sha256: 'not-a-valid-sha256',
            size: 100,
          },
        },
      }),
    ).toThrow(/SHA-256/);

    expect(() =>
      validateDesktopUpdatesManifest({
        version: '1.4.0',
        tag: 'v1.4.0',
        packages: {
          'win-x64': {
            filename: 'AgentHub-1.4.0-x64.exe',
            sha256: VALID_WIN_SHA256,
            size: MAX_DESKTOP_PACKAGE_BYTES + 1,
          },
        },
      }),
    ).toThrow(/文件大小/);
  });

  it('detects available updates for the current platform and reports up-to-date accurately', async () => {
    const fetchMock = vi.fn(
      async () => new Response(JSON.stringify(buildManifest('1.4.0')), { status: 200 }),
    );

    const updateAvailable = await checkForDesktopUpdate({
      serverOrigin: 'https://hub.example.com',
      currentVersion: '1.3.0',
      platform: 'win32',
      arch: 'x64',
      fetchImpl: fetchMock,
    });
    expect(updateAvailable).toEqual({
      status: 'update-available',
      currentVersion: '1.3.0',
      latestVersion: '1.4.0',
      tag: 'v1.4.0',
      platformKey: 'win-x64',
      packageInfo: {
        filename: 'AgentHub-1.4.0-x64.exe',
        sha256: VALID_WIN_SHA256,
        size: VALID_WIN_BYTES.byteLength,
      },
      updatesPageUrl: 'https://hub.example.com/updates/',
      packageDownloadUrl: 'https://hub.example.com/downloads/desktop/AgentHub-1.4.0-x64.exe',
    });

    const upToDate = await checkForDesktopUpdate({
      serverOrigin: 'https://hub.example.com',
      currentVersion: '1.4.0',
      platform: 'darwin',
      arch: 'arm64',
      fetchImpl: fetchMock,
    });
    expect(upToDate).toEqual({
      status: 'up-to-date',
      currentVersion: '1.4.0',
      latestVersion: '1.4.0',
      updatesPageUrl: 'https://hub.example.com/updates/',
    });
  });

  it('downloads and verifies SHA-256 atomically and aborts on tampered payloads', async () => {
    const tempDir = await mkdtemp(path.join(os.tmpdir(), 'agenthub-desktop-upd-'));
    try {
      const okFetch = vi.fn(async () => new Response(VALID_WIN_BYTES, { status: 200 }));
      const savedPath = await downloadVerifiedDesktopPackage({
        downloadUrl: 'https://hub.example.com/downloads/desktop/AgentHub-1.4.0-x64.exe',
        packageInfo: {
          filename: 'AgentHub-1.4.0-x64.exe',
          sha256: VALID_WIN_SHA256,
          size: VALID_WIN_BYTES.byteLength,
        },
        destinationDir: tempDir,
        fetchImpl: okFetch,
      });
      expect(await readFile(savedPath)).toEqual(VALID_WIN_BYTES);

      const tamperedBytes = Buffer.from(VALID_WIN_BYTES);
      tamperedBytes[0] ^= 0xff;
      const tamperedDir = path.join(tempDir, 'tampered');
      const badFetch = vi.fn(async () => new Response(tamperedBytes, { status: 200 }));
      await expect(
        downloadVerifiedDesktopPackage({
          downloadUrl: 'https://hub.example.com/downloads/desktop/AgentHub-1.4.0-x64.exe',
          packageInfo: {
            filename: 'AgentHub-1.4.0-x64.exe',
            sha256: VALID_WIN_SHA256,
            size: tamperedBytes.byteLength,
          },
          destinationDir: tamperedDir,
          fetchImpl: badFetch,
        }),
      ).rejects.toThrow(/SHA-256/);
      const leftover = await readdir(tamperedDir).catch(() => []);
      expect(leftover).toEqual([]);

      // Oversized streaming body aborts immediately once receivedBytes > packageInfo.size without buffering trailing chunks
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
          downloadUrl: 'https://hub.example.com/downloads/desktop/AgentHub-1.4.0-x64.exe',
          packageInfo: {
            filename: 'AgentHub-1.4.0-x64.exe',
            sha256: VALID_WIN_SHA256,
            size: 48,
          },
          destinationDir: runawayDir,
          fetchImpl: runawayFetch,
        }),
      ).rejects.toThrow(/大小/);
      expect(chunksPulled).toBeLessThanOrEqual(3);
      const runawayLeftover = await readdir(runawayDir).catch(() => []);
      expect(runawayLeftover).toEqual([]);
    } finally {
      await rm(tempDir, { recursive: true, force: true });
    }
  });

  it('drives native dialog choices for verified download, opening /updates/, and silent background checks', async () => {
    const tempDir = await mkdtemp(path.join(os.tmpdir(), 'agenthub-desktop-flow-'));
    try {
      const fetchMock = vi.fn(async (url: string) => {
        if (url.endsWith('/desktop-updates-manifest.json')) {
          return new Response(JSON.stringify(buildManifest('1.4.0')), { status: 200 });
        }
        if (url.endsWith('/AgentHub-1.4.0-x64.exe')) {
          return new Response(VALID_WIN_BYTES, { status: 200 });
        }
        return new Response('not found', { status: 404 });
      });

      const showMessageBox = vi
        .fn()
        .mockResolvedValueOnce({ response: 0 }) // click "下载并校验安装包"
        .mockResolvedValueOnce({ response: 0 }); // click "在文件夹中显示"
      const openExternal = vi.fn();
      const showItemInFolder = vi.fn();

      await runDesktopUpdateFlow({
        serverOrigin: 'https://hub.example.com',
        currentVersion: '1.3.0',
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
      expect(showItemInFolder).toHaveBeenCalledWith(path.join(tempDir, 'AgentHub-1.4.0-x64.exe'));
      expect(openExternal).not.toHaveBeenCalled();

      // Choosing "打开更新页面" opens /updates/
      showMessageBox.mockReset().mockResolvedValueOnce({ response: 1 });
      await runDesktopUpdateFlow({
        serverOrigin: 'https://hub.example.com',
        currentVersion: '1.3.0',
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
      expect(openExternal).toHaveBeenCalledWith('https://hub.example.com/updates/');

      // Non-intrusive check stays silent when already up-to-date
      showMessageBox.mockReset();
      await runDesktopUpdateFlow({
        serverOrigin: 'https://hub.example.com',
        currentVersion: '1.4.0',
        interactive: false,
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
      expect(showMessageBox).not.toHaveBeenCalled();
    } finally {
      await rm(tempDir, { recursive: true, force: true });
    }
  });
});
