import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { createWriteStream, type WriteStream } from 'node:fs';
import { mkdir, rename, rm } from 'node:fs/promises';
import path from 'node:path';
import { finished } from 'node:stream/promises';

export type DesktopPlatformKey = 'win-x64' | 'macos-arm64' | 'macos-x64';

export interface DesktopUpdatePackage {
  filename: string;
  sha256: string;
  size: number;
}

export interface DesktopUpdatesManifest {
  version: string;
  tag: string;
  packages: Partial<Record<DesktopPlatformKey, DesktopUpdatePackage>>;
}

export type DesktopUpdateCheckResult =
  | {
      status: 'update-available';
      currentVersion: string;
      latestVersion: string;
      tag: string;
      platformKey: DesktopPlatformKey | null;
      packageInfo: DesktopUpdatePackage | null;
      updatesPageUrl: string;
      packageDownloadUrl: string | null;
    }
  | {
      status: 'up-to-date';
      currentVersion: string;
      latestVersion: string;
      updatesPageUrl: string;
    }
  | {
      status: 'error';
      error: string;
    };

export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

interface ParsedSemver {
  major: number;
  minor: number;
  patch: number;
  prerelease: string[];
}

const SEMVER_RE = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?$/;
const SHA256_HEX_RE = /^[0-9a-f]{64}$/i;
const SAFE_DESKTOP_FILENAME_RE = /^AgentHub-[0-9A-Za-z._-]+\.(?:exe|dmg|zip)$/;
const KNOWN_PLATFORM_KEYS: readonly DesktopPlatformKey[] = ['win-x64', 'macos-arm64', 'macos-x64'];
export const MAX_DESKTOP_PACKAGE_BYTES = 600 * 1024 * 1024; // 629_145_600

export function isAllowedUpdateOrigin(rawUrl: string | null | undefined): string | null {
  const trimmed = rawUrl?.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.username || parsed.password) return null;
    const host = parsed.hostname.trim().toLowerCase();
    if (!host) return null;
    if (parsed.protocol === 'https:') {
      return parsed.origin;
    }
    if (parsed.protocol === 'http:' && (host === 'localhost' || host === '127.0.0.1')) {
      return parsed.origin;
    }
    return null;
  } catch {
    return null;
  }
}

export function resolveDesktopManifestUrl(serverOrigin: string): string {
  const origin = isAllowedUpdateOrigin(serverOrigin);
  if (!origin) {
    throw new Error('桌面更新检查要求使用 HTTPS 服务器地址（本地开发仅限 localhost）');
  }
  return `${origin}/downloads/desktop/desktop-updates-manifest.json`;
}

export function resolveUpdatesPageUrl(serverOrigin: string): string {
  const origin = isAllowedUpdateOrigin(serverOrigin);
  if (!origin) {
    throw new Error('无效的更新服务器地址');
  }
  return `${origin}/updates/`;
}

export function parseSemver(raw: string): ParsedSemver | null {
  const cleaned = raw.trim().replace(/^v/, '');
  const match = SEMVER_RE.exec(cleaned);
  if (!match) return null;
  const prerelease = match[4] ? match[4].split('.').filter(Boolean) : [];
  if (match[4] && prerelease.length === 0) return null;
  return {
    major: Number(match[1]),
    minor: Number(match[2]),
    patch: Number(match[3]),
    prerelease,
  };
}

export function compareSemver(leftRaw: string, rightRaw: string): number {
  const left = parseSemver(leftRaw);
  const right = parseSemver(rightRaw);
  if (!left || !right) {
    throw new Error(`无效的版本号格式: ${leftRaw} vs ${rightRaw}`);
  }
  if (left.major !== right.major) return left.major > right.major ? 1 : -1;
  if (left.minor !== right.minor) return left.minor > right.minor ? 1 : -1;
  if (left.patch !== right.patch) return left.patch > right.patch ? 1 : -1;

  if (left.prerelease.length === 0 && right.prerelease.length === 0) return 0;
  if (left.prerelease.length === 0) return 1;
  if (right.prerelease.length === 0) return -1;

  const limit = Math.max(left.prerelease.length, right.prerelease.length);
  for (let i = 0; i < limit; i += 1) {
    const lPart = left.prerelease[i];
    const rPart = right.prerelease[i];
    if (lPart === undefined) return -1;
    if (rPart === undefined) return 1;
    if (lPart === rPart) continue;
    const lNum = /^\d+$/.test(lPart) ? Number(lPart) : null;
    const rNum = /^\d+$/.test(rPart) ? Number(rPart) : null;
    if (lNum !== null && rNum !== null) return lNum > rNum ? 1 : -1;
    if (lNum !== null) return -1;
    if (rNum !== null) return 1;
    return lPart > rPart ? 1 : -1;
  }
  return 0;
}

export function isValidSha256Hex(value: unknown): value is string {
  return typeof value === 'string' && SHA256_HEX_RE.test(value.trim());
}

export function isSafeDesktopFilename(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  const trimmed = value.trim();
  if (!trimmed || trimmed.includes('..') || trimmed.includes('/') || trimmed.includes('\\')) {
    return false;
  }
  return SAFE_DESKTOP_FILENAME_RE.test(trimmed);
}

export function isValidDesktopPackageSize(value: unknown): value is number {
  return (
    typeof value === 'number' &&
    Number.isSafeInteger(value) &&
    value > 0 &&
    value <= MAX_DESKTOP_PACKAGE_BYTES
  );
}

export function resolveDesktopPlatformKey(
  platform: NodeJS.Platform = process.platform,
  arch: string = process.arch,
): DesktopPlatformKey | null {
  if (platform === 'win32' && arch === 'x64') return 'win-x64';
  if (platform === 'darwin' && arch === 'arm64') return 'macos-arm64';
  if (platform === 'darwin' && arch === 'x64') return 'macos-x64';
  return null;
}

export function validateDesktopUpdatesManifest(payload: unknown): DesktopUpdatesManifest {
  if (!payload || typeof payload !== 'object') {
    throw new Error('更新清单格式无效');
  }
  const record = payload as Record<string, unknown>;
  const rawVersion = typeof record.version === 'string' ? record.version.trim() : '';
  if (!rawVersion || !parseSemver(rawVersion) || rawVersion.startsWith('v')) {
    throw new Error('更新清单中的版本号无效');
  }
  const rawTag = typeof record.tag === 'string' && record.tag.trim() ? record.tag.trim() : `v${rawVersion}`;
  if (!record.packages || typeof record.packages !== 'object') {
    throw new Error('更新清单缺少平台安装包信息');
  }
  const rawPackages = record.packages as Record<string, unknown>;
  const validatedPackages: Partial<Record<DesktopPlatformKey, DesktopUpdatePackage>> = {};

  for (const key of KNOWN_PLATFORM_KEYS) {
    const entry = rawPackages[key];
    if (entry === undefined || entry === null) continue;
    if (typeof entry !== 'object') {
      throw new Error(`更新清单中的 ${key} 安装包条目无效`);
    }
    const pkg = entry as Record<string, unknown>;
    if (!isSafeDesktopFilename(pkg.filename)) {
      throw new Error(`更新清单中的 ${key} 文件名不安全或无效`);
    }
    if (!isValidSha256Hex(pkg.sha256)) {
      throw new Error(`更新清单中的 ${key} SHA-256 校验值格式无效`);
    }
    if (!isValidDesktopPackageSize(pkg.size)) {
      throw new Error(`更新清单中的 ${key} 文件大小无效或超出 600 MiB 上限`);
    }
    validatedPackages[key] = {
      filename: pkg.filename.trim(),
      sha256: pkg.sha256.trim().toLowerCase(),
      size: pkg.size,
    };
  }

  if (Object.keys(validatedPackages).length === 0) {
    throw new Error('更新清单未包含任何受支持的桌面平台安装包');
  }

  return {
    version: rawVersion,
    tag: rawTag,
    packages: validatedPackages,
  };
}

export async function checkForDesktopUpdate({
  serverOrigin,
  currentVersion,
  platform = process.platform,
  arch = process.arch,
  fetchImpl = fetch,
  timeoutMs = 10_000,
}: {
  serverOrigin: string | null | undefined;
  currentVersion: string;
  platform?: NodeJS.Platform;
  arch?: string;
  fetchImpl?: FetchLike;
  timeoutMs?: number;
}): Promise<DesktopUpdateCheckResult> {
  const origin = isAllowedUpdateOrigin(serverOrigin);
  if (!origin) {
    return {
      status: 'error',
      error: '桌面更新检查仅支持 HTTPS 服务器地址（本地开发仅限 localhost）',
    };
  }
  if (!parseSemver(currentVersion)) {
    return {
      status: 'error',
      error: `当前客户端版本号格式无效（${currentVersion}）`,
    };
  }

  const manifestUrl = `${origin}/downloads/desktop/desktop-updates-manifest.json`;
  const updatesPageUrl = `${origin}/updates/`;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  try {
    const response = await fetchImpl(manifestUrl, {
      method: 'GET',
      redirect: 'error',
      signal: controller.signal,
      headers: {
        Accept: 'application/json',
        'Cache-Control': 'no-cache',
      },
    });
    if (response.redirected || (response.status >= 300 && response.status < 400)) {
      return {
        status: 'error',
        error: '获取桌面更新清单失败（拒绝重定向响应）',
      };
    }
    if (!response.ok) {
      return {
        status: 'error',
        error: `获取桌面更新清单失败（HTTP ${response.status}）`,
      };
    }

    const rawJson: unknown = await response.json();
    const manifest = validateDesktopUpdatesManifest(rawJson);
    const cmp = compareSemver(manifest.version, currentVersion);
    if (cmp <= 0) {
      return {
        status: 'up-to-date',
        currentVersion: currentVersion.trim().replace(/^v/, ''),
        latestVersion: manifest.version,
        updatesPageUrl,
      };
    }

    const platformKey = resolveDesktopPlatformKey(platform, arch);
    const packageInfo = platformKey ? (manifest.packages[platformKey] ?? null) : null;
    const packageDownloadUrl = packageInfo
      ? `${origin}/downloads/desktop/${encodeURIComponent(packageInfo.filename)}`
      : null;

    return {
      status: 'update-available',
      currentVersion: currentVersion.trim().replace(/^v/, ''),
      latestVersion: manifest.version,
      tag: manifest.tag,
      platformKey,
      packageInfo,
      updatesPageUrl,
      packageDownloadUrl,
    };
  } catch (error) {
    return {
      status: 'error',
      error: error instanceof Error && error.message ? error.message : '无法连接服务器检查更新',
    };
  } finally {
    clearTimeout(timer);
  }
}

export async function downloadVerifiedDesktopPackage({
  downloadUrl,
  packageInfo,
  destinationDir,
  fetchImpl = fetch,
  timeoutMs = 120_000,
}: {
  downloadUrl: string;
  packageInfo: DesktopUpdatePackage;
  destinationDir: string;
  fetchImpl?: FetchLike;
  timeoutMs?: number;
}): Promise<string> {
  if (!isAllowedUpdateOrigin(downloadUrl)) {
    throw new Error('安装包下载必须使用 HTTPS 地址（本地开发仅限 localhost）');
  }
  if (!isSafeDesktopFilename(packageInfo.filename)) {
    throw new Error('安装包文件名无效');
  }
  if (!isValidSha256Hex(packageInfo.sha256)) {
    throw new Error('安装包 SHA-256 校验值格式无效');
  }
  if (!isValidDesktopPackageSize(packageInfo.size)) {
    throw new Error('安装包文件大小无效或超出 600 MiB 上限');
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const tempPath = path.join(
    destinationDir,
    `.${packageInfo.filename}.${process.pid}.${Date.now()}.part`,
  );
  const finalPath = path.join(destinationDir, packageInfo.filename);
  let outStream: WriteStream | null = null;

  try {
    const response = await fetchImpl(downloadUrl, {
      method: 'GET',
      redirect: 'error',
      signal: controller.signal,
    });
    if (response.redirected || (response.status >= 300 && response.status < 400)) {
      throw new Error('下载桌面安装包失败（拒绝重定向响应）');
    }
    if (!response.ok) {
      throw new Error(`下载桌面安装包失败（HTTP ${response.status}）`);
    }

    await mkdir(destinationDir, { recursive: true });
    outStream = createWriteStream(tempPath, { flags: 'wx' });
    const hash = createHash('sha256');
    let receivedBytes = 0;

    if (response.body) {
      const reader = response.body.getReader();
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          if (!value || value.byteLength === 0) continue;
          receivedBytes += value.byteLength;
          if (receivedBytes > packageInfo.size || receivedBytes > MAX_DESKTOP_PACKAGE_BYTES) {
            controller.abort();
            await reader.cancel().catch(() => undefined);
            throw new Error(
              `安装包大小校验不匹配（预期 ${packageInfo.size} 字节，已接收 ${receivedBytes} 字节，超出上限）`,
            );
          }
          hash.update(value);
          if (!outStream.write(value)) {
            await once(outStream, 'drain');
          }
        }
      } finally {
        reader.releaseLock();
      }
    }

    await new Promise<void>((resolve, reject) => {
      outStream!.end((err?: Error | null) => (err ? reject(err) : resolve()));
    });
    await finished(outStream);

    if (receivedBytes !== packageInfo.size) {
      throw new Error(
        `安装包大小校验不匹配（预期 ${packageInfo.size} 字节，实际 ${receivedBytes} 字节）`,
      );
    }
    const computedSha256 = hash.digest('hex').toLowerCase();
    if (computedSha256 !== packageInfo.sha256.toLowerCase()) {
      throw new Error('安装包 SHA-256 完整性校验未通过，已中止保存');
    }

    await rename(tempPath, finalPath);
    return finalPath;
  } catch (error) {
    if (outStream && !outStream.closed) {
      outStream.destroy();
      await finished(outStream).catch(() => undefined);
    }
    await rm(tempPath, { force: true }).catch(() => undefined);
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

export interface UpdateDialogAdapter {
  showMessageBox: (options: {
    type: 'info' | 'warning' | 'error';
    title: string;
    message: string;
    detail?: string;
    buttons: string[];
    defaultId?: number;
    cancelId?: number;
    noLink?: boolean;
  }) => Promise<{ response: number }>;
  openExternal: (url: string) => void;
  showItemInFolder: (fullPath: string) => void;
  getDownloadsDir: () => string;
  onRequireSetup?: () => void;
}

export async function runDesktopUpdateFlow({
  serverOrigin,
  currentVersion,
  interactive,
  ui,
  platform = process.platform,
  arch = process.arch,
  fetchImpl = fetch,
}: {
  serverOrigin: string | null | undefined;
  currentVersion: string;
  interactive: boolean;
  ui: UpdateDialogAdapter;
  platform?: NodeJS.Platform;
  arch?: string;
  fetchImpl?: FetchLike;
}): Promise<DesktopUpdateCheckResult | null> {
  if (!serverOrigin?.trim()) {
    if (interactive) {
      const choice = await ui.showMessageBox({
        type: 'info',
        title: '检查更新',
        message: '尚未配置 AgentHub 服务器地址',
        detail: '请先连接你的自托管 AgentHub 服务器，再检查桌面客户端更新。',
        buttons: ['配置服务器', '关闭'],
        defaultId: 0,
        cancelId: 1,
        noLink: true,
      });
      if (choice.response === 0) ui.onRequireSetup?.();
    }
    return null;
  }

  const result = await checkForDesktopUpdate({
    serverOrigin,
    currentVersion,
    platform,
    arch,
    fetchImpl,
  });

  if (result.status === 'update-available') {
    const hasVerifiedPackage = Boolean(result.packageInfo && result.packageDownloadUrl);
    const detailLines = [
      hasVerifiedPackage && result.packageInfo
        ? `镜像安装包：${result.packageInfo.filename}\nSHA-256 校验：${result.packageInfo.sha256.slice(0, 16)}…`
        : '可前往当前站点的下载与更新页面获取最新桌面安装包。',
    ];
    const buttons = hasVerifiedPackage
      ? ['下载并校验安装包', '打开更新页面', '稍后']
      : ['打开更新页面', '稍后'];
    const choice = await ui.showMessageBox({
      type: 'info',
      title: '发现新版本',
      message: `发现 AgentHub v${result.latestVersion}（当前版本 v${result.currentVersion}）`,
      detail: detailLines.join('\n'),
      buttons,
      defaultId: 0,
      cancelId: buttons.length - 1,
      noLink: true,
    });

    if (hasVerifiedPackage && choice.response === 0 && result.packageDownloadUrl && result.packageInfo) {
      try {
        const savedPath = await downloadVerifiedDesktopPackage({
          downloadUrl: result.packageDownloadUrl,
          packageInfo: result.packageInfo,
          destinationDir: ui.getDownloadsDir(),
          fetchImpl,
        });
        const doneChoice = await ui.showMessageBox({
          type: 'info',
          title: '下载完成',
          message: '安装包已通过 SHA-256 校验并保存',
          detail: savedPath,
          buttons: ['在文件夹中显示', '关闭'],
          defaultId: 0,
          cancelId: 1,
          noLink: true,
        });
        if (doneChoice.response === 0) {
          ui.showItemInFolder(savedPath);
        }
      } catch (downloadErr) {
        const errChoice = await ui.showMessageBox({
          type: 'warning',
          title: '安装包下载失败',
          message: downloadErr instanceof Error ? downloadErr.message : '安装包下载或校验未通过',
          detail: '你也可以打开更新页面手动下载并核对 SHA256SUMS。',
          buttons: ['打开更新页面', '关闭'],
          defaultId: 0,
          cancelId: 1,
          noLink: true,
        });
        if (errChoice.response === 0) {
          ui.openExternal(result.updatesPageUrl);
        }
      }
    } else if (
      (hasVerifiedPackage && choice.response === 1) ||
      (!hasVerifiedPackage && choice.response === 0)
    ) {
      ui.openExternal(result.updatesPageUrl);
    }
    return result;
  }

  if (!interactive) {
    return result;
  }

  if (result.status === 'up-to-date') {
    const choice = await ui.showMessageBox({
      type: 'info',
      title: '检查更新',
      message: `当前已是最新版本（v${result.currentVersion}）`,
      detail: '无需更新；你也可以打开下载与更新页面查看移动端或连接器安装包。',
      buttons: ['确定', '打开更新页面'],
      defaultId: 0,
      cancelId: 0,
      noLink: true,
    });
    if (choice.response === 1) {
      ui.openExternal(result.updatesPageUrl);
    }
    return result;
  }

  const fallbackOrigin = isAllowedUpdateOrigin(serverOrigin);
  const buttons = fallbackOrigin ? ['打开更新页面', '关闭'] : ['关闭'];
  const errChoice = await ui.showMessageBox({
    type: 'warning',
    title: '检查更新',
    message: '暂时无法获取桌面更新清单',
    detail: result.error,
    buttons,
    defaultId: 0,
    cancelId: buttons.length - 1,
    noLink: true,
  });
  if (fallbackOrigin && errChoice.response === 0) {
    ui.openExternal(`${fallbackOrigin}/updates/`);
  }
  return result;
}
