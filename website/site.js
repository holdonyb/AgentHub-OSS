/*
 * AgentHub public website behaviour.
 *
 * Plain script with no dependencies and no build step. It is loaded from
 * <head> so the hosted / self-hosted state is known before first paint, and
 * it can be imported from Node by scripts/test-hosted-website.mjs.
 */
(function (root) {
  'use strict';

  const PLACEHOLDER = /__AGENTHUB_[A-Z0-9_]+__/;
  const ENTRY_MODES = ['register', 'login'];
  const SITE_PATHS = ['/', '/app/', '/download/', '/install/', '/release/', '/press/'];
  const LOCALE_KEY = 'agenthub.site.locale';
  const RELEASE_CACHE_KEY = 'agenthub.site.release.v1';
  const RELEASE_CACHE_MS = 10 * 60 * 1000;
  const GITHUB_API = 'https://api.github.com/repos/';
  const SEMVER = /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/;
  const SHA256 = /^[0-9a-f]{64}$/;
  const ASSET_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
  const WINDOWS_INSTALLER = /^AgentHub-\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?-x64\.exe$/;
  const DESKTOP_MIRROR = '/downloads/desktop/';
  const DESKTOP_MANIFEST = DESKTOP_MIRROR + 'desktop-updates-manifest.json';
  const SUMS_MIRROR = '/downloads/SHA256SUMS';
  const ANDROID_ASSETS = {
    'android-native': { name: 'agenthub-native-android-release.apk', mirror: '/downloads/agenthub-native-android-release.apk' },
    'android-webview': { name: 'agenthub-android-release.apk', mirror: '/downloads/agenthub-android-release.apk' },
  };

  /* Same rule set as packages/client-core/hosted-app-url.cjs, so the website
     never links to an origin that the Web, desktop or mobile clients refuse. */
  const HOSTED_HOSTNAME = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
  const RESERVED_HOSTED_DOMAINS = ['example.com', 'example.net', 'example.org'];
  const RESERVED_HOSTED_TLDS = ['example', 'invalid', 'test', 'localhost', 'local', 'internal'];

  const STAGE_STEPS = ['start', 'provisioning', 'running', 'grant', 'idle', 'stopped', 'waking', 'running2', 'idle2', 'deleted'];
  const STAGE_FLOW = {
    start: { vm: 'none', chip: 'start' },
    provisioning: { vm: 'starting', chip: 'starting', next: 'running', delay: 1500 },
    running: { vm: 'running', chip: 'running', next: 'grant', delay: 1700 },
    grant: { vm: 'running', chip: 'grant' },
    idle: { vm: 'idle', chip: 'settled' },
    stopped: { vm: 'stopped', chip: 'settled' },
    waking: { vm: 'starting', chip: 'starting', next: 'running2', delay: 1300 },
    running2: { vm: 'running', chip: 'running', next: 'idle2', delay: 1600 },
    idle2: { vm: 'idle', chip: 'settled' },
    deleted: { vm: 'deleted', chip: 'settled' },
  };

  const TEXT = {
    zh: {
      separator: ' · ',
      copied: '已复制',
      copyFailed: '复制失败，请手动选择文本',
      releaseLatest: '最新发布 {version}',
      releasePublished: '{date} 发布',
      releaseSource_hosted: '官网版 · 已预设云端地址',
      releaseSource_mirror: '本站镜像已核对',
      asset_hosted: '官网直下',
      asset_unavailable: '安装包暂不可用，请先使用网页版',
      releaseSource_github: '信息来自 GitHub Release',
      releaseSource_mixed: '本站镜像与 GitHub Release',
      releaseUnknown: '暂时无法自动确认最新版本，下载链接指向 GitHub 最新发布。',
      releaseDrift: '本站镜像与 GitHub 最新发布不一致，已改用 GitHub 上的文件。',
      asset_mirror: '本站镜像',
      asset_github: 'GitHub Release',
      asset_missing: '最新发布未包含此文件，请到 Release 页面查看',
      asset_unknown: '未能自动确认，链接指向 GitHub 最新发布',
      downloadNamed: '下载 {name}',
      verifyUnsupported: '当前浏览器无法在本地计算 SHA-256，请使用下面的命令校验。',
      verifyTooLarge: '文件过大，请使用下面的命令校验。',
      verifyWorking: '正在本地计算 SHA-256…',
      verifyMatch: '校验通过：与发布的 {name} 一致。',
      verifyMismatch: '校验未通过：这个文件与发布的 {name} 不一致，请重新下载。',
      verifyUnknown: '已算出 SHA-256，请与 SHA256SUMS 中对应的一行比对。',
      verifyFailed: '读取文件失败，请重试。',
    },
    en: {
      separator: ' · ',
      copied: 'Copied',
      copyFailed: 'Copy failed. Select the text manually.',
      releaseLatest: 'Latest release {version}',
      releasePublished: 'published {date}',
      releaseSource_hosted: 'official build · hosted address included',
      releaseSource_mirror: 'verified against this site’s mirror',
      asset_hosted: 'Official build',
      asset_unavailable: 'Download unavailable. Open the web app instead.',
      releaseSource_github: 'from GitHub Releases',
      releaseSource_mixed: 'this site’s mirror and GitHub Releases',
      releaseUnknown: 'The latest version could not be confirmed automatically. Download links point to the latest GitHub release.',
      releaseDrift: 'This site’s mirror differs from the latest GitHub release, so the links use GitHub.',
      asset_mirror: 'This site’s mirror',
      asset_github: 'GitHub Release',
      asset_missing: 'Not part of the latest release. Check the release page.',
      asset_unknown: 'Not confirmed automatically. The link points to the latest GitHub release.',
      downloadNamed: 'Download {name}',
      verifyUnsupported: 'This browser cannot compute SHA-256 locally. Use the commands below instead.',
      verifyTooLarge: 'The file is too large to check here. Use the commands below instead.',
      verifyWorking: 'Computing SHA-256 locally…',
      verifyMatch: 'Verified: matches the published {name}.',
      verifyMismatch: 'Not verified: this file differs from the published {name}. Download it again.',
      verifyUnknown: 'SHA-256 computed. Compare it with the matching line in SHA256SUMS.',
      verifyFailed: 'The file could not be read. Try again.',
    },
  };

  /* ---------- Pure helpers (shared with the Node checks) ---------- */

  function normalizePath(pathname) {
    let path = String(pathname || '/').replace(/\/index\.html$/i, '/');
    if (!path.startsWith('/')) path = '/' + path;
    if (!path.endsWith('/')) path += '/';
    return path;
  }

  function pageLocale(lang) {
    return /^en\b/i.test(String(lang || '')) ? 'en' : 'zh';
  }

  function stripLocale(pathname) {
    const path = normalizePath(pathname);
    if (path === '/en/') return '/';
    return path.startsWith('/en/') ? path.slice(3) : path;
  }

  function localizedPath(pathname, locale) {
    const base = stripLocale(pathname);
    return locale === 'en' ? '/en' + base : base;
  }

  function localeSuggestion(current, languages, stored) {
    if (stored === 'zh' || stored === 'en') return '';
    let preferred = '';
    for (const item of Array.isArray(languages) ? languages : []) {
      const tag = String(item || '').trim().toLowerCase();
      if (!tag) continue;
      preferred = tag.startsWith('zh') ? 'zh' : 'en';
      break;
    }
    return preferred && preferred !== current ? preferred : '';
  }

  function normalizeMode(value) {
    const mode = String(value == null ? '' : value).trim().toLowerCase();
    return ENTRY_MODES.includes(mode) ? mode : '';
  }

  function inspectHostedAppUrl(value) {
    const raw = typeof value === 'string' ? value.trim() : '';
    if (!raw) return { ok: false, reason: 'empty' };
    let url;
    try {
      url = new URL(raw);
    } catch (error) {
      return { ok: false, reason: 'invalid_url' };
    }
    if (url.protocol !== 'https:') return { ok: false, reason: 'https_required' };
    if (!/^https:\/\/[^/]/i.test(raw) || /[\s\\]/.test(raw)) return { ok: false, reason: 'invalid_url' };
    if (
      url.username ||
      url.password ||
      raw.includes('@') ||
      raw.includes('?') ||
      raw.includes('#') ||
      (url.pathname !== '' && url.pathname !== '/')
    ) {
      return { ok: false, reason: 'origin_only' };
    }
    const hostname = url.hostname.toLowerCase();
    if (!HOSTED_HOSTNAME.test(hostname)) return { ok: false, reason: 'public_hostname_required' };
    const tld = hostname.slice(hostname.lastIndexOf('.') + 1);
    const reserved = RESERVED_HOSTED_TLDS.includes(tld) || RESERVED_HOSTED_DOMAINS.some((domain) => hostname === domain || hostname.endsWith('.' + domain));
    if (reserved) return { ok: false, reason: 'reserved_domain' };
    return { ok: true, url: 'https://' + hostname + (url.port ? ':' + url.port : '') };
  }

  /*
   * The hosted app comes only from deploy-time configuration
   * (AGENTHUB_HOSTED_APP_URL). It is either a trusted bare https:// origin or
   * a same-origin path. Everything else, including an unreplaced placeholder,
   * means "this site has no hosted entry" and the site stays self-hosted.
   */
  function resolveAppUrl(raw, pageHref) {
    const value = String(raw == null ? '' : raw).trim();
    if (!value || PLACEHOLDER.test(value)) return null;
    let page;
    try {
      page = new URL(pageHref);
    } catch (error) {
      return null;
    }
    if (value.startsWith('/')) {
      if (value.startsWith('//') || /[\s\\?#\u0000-\u001f\u007f]/.test(value)) return null;
      let target;
      try {
        target = new URL(value, page.origin);
      } catch (error) {
        return null;
      }
      if (target.origin !== page.origin) return null;
      const targetPath = normalizePath(target.pathname);
      if (targetPath === normalizePath(page.pathname) || SITE_PATHS.includes(stripLocale(targetPath))) return null;
      return { kind: 'path', href: target.origin + targetPath };
    }
    const inspected = inspectHostedAppUrl(value);
    if (!inspected.ok || inspected.url === page.origin) return null;
    return { kind: 'origin', href: inspected.url + '/' };
  }

  function buildEntryUrl(target, mode) {
    const safeMode = normalizeMode(mode);
    return target.href + (safeMode ? '?mode=' + safeMode : '');
  }

  function parseRepo(raw) {
    const value = String(raw == null ? '' : raw).trim();
    return /^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9._-]+$/.test(value) ? value : '';
  }

  function parseSha256Sums(text) {
    const sums = {};
    if (typeof text !== 'string' || text.length > 200000 || text.includes('<')) return sums;
    for (const line of text.split(/\r?\n/)) {
      const match = /^([0-9a-fA-F]{64})[ \t]+\*?([A-Za-z0-9][A-Za-z0-9._-]*)$/.exec(line.trim());
      if (match) sums[match[2]] = match[1].toLowerCase();
    }
    return sums;
  }

  function parseDesktopManifest(data) {
    if (!data || typeof data !== 'object') return null;
    const version = typeof data.version === 'string' ? data.version.trim() : '';
    if (!SEMVER.test(version)) return null;
    const pkg = data.packages && typeof data.packages === 'object' ? data.packages['win-x64'] : null;
    const name = pkg && typeof pkg.filename === 'string' ? pkg.filename : '';
    if (!WINDOWS_INSTALLER.test(name)) return { version, win: null };
    const sha256 = typeof pkg.sha256 === 'string' ? pkg.sha256.toLowerCase() : '';
    return {
      version,
      win: {
        name,
        sha256: SHA256.test(sha256) ? sha256 : '',
        size: Number.isFinite(pkg.size) && pkg.size > 0 ? pkg.size : 0,
      },
    };
  }

  function trimGithubRelease(data) {
    if (!data || typeof data !== 'object') return null;
    return {
      tag_name: data.tag_name,
      published_at: data.published_at,
      draft: Boolean(data.draft),
      prerelease: Boolean(data.prerelease),
      body: typeof data.body === 'string' ? data.body.slice(0, 20000) : '',
      assets: (Array.isArray(data.assets) ? data.assets : []).slice(0, 80).map((item) => ({
        name: item && item.name,
        size: item && item.size,
        browser_download_url: item && item.browser_download_url,
        digest: item && item.digest,
      })),
    };
  }

  function parseGithubRelease(data, repo) {
    if (!repo || !data || typeof data !== 'object' || data.draft || data.prerelease) return null;
    const tag = typeof data.tag_name === 'string' ? data.tag_name.trim() : '';
    if (!/^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(tag)) return null;
    const prefix = ('https://github.com/' + repo + '/releases/download/').toLowerCase();
    const assets = {};
    for (const item of Array.isArray(data.assets) ? data.assets : []) {
      if (!item || typeof item.name !== 'string' || typeof item.browser_download_url !== 'string') continue;
      if (!ASSET_NAME.test(item.name) || /[\s\\"'<>]/.test(item.browser_download_url)) continue;
      if (!item.browser_download_url.toLowerCase().startsWith(prefix)) continue;
      const digest = typeof item.digest === 'string' ? item.digest.toLowerCase() : '';
      assets[item.name] = {
        name: item.name,
        url: item.browser_download_url,
        size: Number.isFinite(item.size) && item.size > 0 ? item.size : 0,
        sha256: /^sha256:[0-9a-f]{64}$/.test(digest) ? digest.slice(7) : '',
      };
    }
    const published = typeof data.published_at === 'string' && !Number.isNaN(Date.parse(data.published_at)) ? data.published_at : '';
    return {
      tag,
      version: tag.replace(/^v/, ''),
      publishedAt: published,
      pageUrl: 'https://github.com/' + repo + '/releases/tag/' + encodeURIComponent(tag),
      notes: typeof data.body === 'string' ? data.body.slice(0, 20000).trim() : '',
      assets,
    };
  }

  function headerValue(response, name) {
    try {
      return (response.headers && response.headers.get && response.headers.get(name)) || '';
    } catch (error) {
      return '';
    }
  }

  function timeoutInit(ms) {
    return typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function' ? { signal: AbortSignal.timeout(ms) } : {};
  }

  async function fetchText(request, url) {
    try {
      const response = await request(url);
      if (!response || !response.ok || /text\/html/i.test(headerValue(response, 'content-type'))) return '';
      return await response.text();
    } catch (error) {
      return '';
    }
  }

  async function fetchJson(request, url, init) {
    try {
      const response = await request(url, init);
      if (!response || !response.ok || /text\/html/i.test(headerValue(response, 'content-type'))) return null;
      return await response.json();
    } catch (error) {
      return null;
    }
  }

  /* A mirror file only counts when the server really has it; a static host
     that answers every path with its HTML fallback must not look like a download. */
  async function probeFile(request, url) {
    try {
      const response = await request(url, { method: 'HEAD' });
      if (!response || !response.ok || /text\/html/i.test(headerValue(response, 'content-type'))) return null;
      const size = Number(headerValue(response, 'content-length'));
      return { size: Number.isFinite(size) && size > 0 ? size : 0 };
    } catch (error) {
      return null;
    }
  }

  /*
   * Works out where each download really is. Order of trust: a same-origin
   * mirror whose checksums agree with the latest GitHub release, then the
   * GitHub release itself, then the static "latest" links already in the page.
   */
  async function hostedRelease(request, origin, target, manifest, sums) {
    if (!target || target.kind !== 'origin' || !manifest || manifest.channel !== 'hosted') return null;
    // An installed app must open the same console as the site. A GitHub
    // build may have the same version but be built for self-hosting.
    const parsed = parseDesktopManifest(manifest);
    const matches = target.href === manifest.hosted_app_url + '/';
    const version = matches && parsed ? parsed.version : '';
    const result = {
      source: 'hosted', version, tag: version ? 'v' + version : '', pageUrl: '', notes: '',
      publishedAt: version && typeof manifest.published_at === 'string' ? manifest.published_at : '',
      drift: false, assets: {}, hashes: [],
    };
    const unavailable = { state: 'unavailable', url: '', name: '', sha256: '', size: 0 };
    const desktop = 'AgentHub-' + version + '-x64.exe';
    const specs = { ...ANDROID_ASSETS, 'win-x64': { name: desktop, mirror: DESKTOP_MIRROR + desktop } };
    await Promise.all(Object.entries(specs).map(async ([key, spec]) => {
      const pkg = version && manifest.packages && manifest.packages[key];
      result.assets[key] = unavailable;
      if (!pkg || pkg.filename !== spec.name || !SHA256.test(pkg.sha256) || sums[spec.name] !== pkg.sha256 ||
          !Number.isSafeInteger(pkg.size) || pkg.size <= 0) return;
      const probe = await probeFile(request, origin + spec.mirror);
      if (!probe || probe.size !== pkg.size) return;
      result.assets[key] = { state: 'hosted', name: spec.name, url: spec.mirror, size: pkg.size, sha256: pkg.sha256 };
      result.hashes.push({ name: spec.name, sha256: pkg.sha256, source: 'hosted' });
    }));
    result.assets.sha256sums = result.hashes.length
      ? { state: 'hosted', url: SUMS_MIRROR, name: 'SHA256SUMS', sha256: '', size: 0 }
      : unavailable;
    return result;
  }

  async function resolveRelease(options) {
    const fetchImpl = options.fetchImpl;
    const origin = options.origin || '';
    const repo = parseRepo(options.repo);
    const timeoutMs = options.timeoutMs || 7000;
    const request = (url, init) => fetchImpl(url, Object.assign({ cache: 'no-store' }, timeoutInit(timeoutMs), init || {}));

    let githubData = options.githubData || null;
    const [sumsText, manifestData] = await Promise.all([
      fetchText(request, origin + SUMS_MIRROR), fetchJson(request, origin + DESKTOP_MANIFEST),
    ]);
    const sums = parseSha256Sums(sumsText);
    const hosted = await hostedRelease(request, origin, options.app, manifestData, sums);
    if (hosted) return hosted;
    const fetched = repo && !githubData && await fetchJson(request, GITHUB_API + repo + '/releases/latest', {
      headers: { Accept: 'application/vnd.github+json' },
    });
    if (fetched) {
      githubData = trimGithubRelease(fetched);
      if (typeof options.onGithubData === 'function' && parseGithubRelease(githubData, repo)) options.onGithubData(githubData);
    }

    const manifest = parseDesktopManifest(manifestData);
    const github = parseGithubRelease(githubData, repo);
    const result = { version: '', tag: '', publishedAt: '', pageUrl: '', notes: '', source: 'none', drift: false, assets: {}, hashes: [] };
    if (github) {
      result.version = github.version;
      result.tag = github.tag;
      result.publishedAt = github.publishedAt;
      result.pageUrl = github.pageUrl;
      result.notes = github.notes;
    } else if (manifest) {
      result.version = manifest.version;
      result.tag = 'v' + manifest.version;
    }
    const fallbackState = github ? 'missing' : 'unknown';

    for (const key of Object.keys(ANDROID_ASSETS)) {
      const spec = ANDROID_ASSETS[key];
      const mirrorSha = sums[spec.name] || '';
      const remote = github ? github.assets[spec.name] : null;
      let entry = null;
      if (mirrorSha) {
        if (remote && remote.sha256 && remote.sha256 !== mirrorSha) {
          result.drift = true;
        } else {
          const probe = await probeFile(request, origin + spec.mirror);
          if (probe) entry = { state: 'mirror', url: spec.mirror, name: spec.name, sha256: mirrorSha, size: probe.size };
        }
      }
      if (!entry && remote) entry = { state: 'github', url: remote.url, name: remote.name, sha256: remote.sha256, size: remote.size };
      result.assets[key] = entry || { state: fallbackState, url: '', name: spec.name, sha256: '', size: 0 };
    }

    let win = null;
    const remoteWin = github ? Object.values(github.assets).find((asset) => WINDOWS_INSTALLER.test(asset.name)) : null;
    if (manifest && manifest.win) {
      if (github && github.version !== manifest.version) {
        result.drift = true;
      } else {
        const probe = await probeFile(request, origin + DESKTOP_MIRROR + manifest.win.name);
        if (probe) {
          win = { state: 'mirror', url: DESKTOP_MIRROR + manifest.win.name, name: manifest.win.name, sha256: manifest.win.sha256, size: manifest.win.size || probe.size };
        }
      }
    }
    if (!win && remoteWin) win = { state: 'github', url: remoteWin.url, name: remoteWin.name, sha256: remoteWin.sha256, size: remoteWin.size };
    result.assets['win-x64'] = win || { state: fallbackState, url: '', name: '', sha256: '', size: 0 };

    const hasMirrorSums = Object.keys(sums).length > 0;
    const remoteSums = github ? github.assets.SHA256SUMS : null;
    if (hasMirrorSums && !result.drift) result.assets.sha256sums = { state: 'mirror', url: SUMS_MIRROR, name: 'SHA256SUMS', sha256: '', size: 0 };
    else if (remoteSums) result.assets.sha256sums = { state: 'github', url: remoteSums.url, name: 'SHA256SUMS', sha256: '', size: remoteSums.size };
    else if (hasMirrorSums) result.assets.sha256sums = { state: 'mirror', url: SUMS_MIRROR, name: 'SHA256SUMS', sha256: '', size: 0 };
    else result.assets.sha256sums = { state: fallbackState, url: '', name: 'SHA256SUMS', sha256: '', size: 0 };

    const states = Object.values(result.assets).map((asset) => asset.state);
    const usesMirror = states.includes('mirror');
    const usesGithub = states.includes('github') || Boolean(github);
    result.source = usesMirror && usesGithub ? 'mixed' : usesMirror ? 'mirror' : usesGithub ? 'github' : 'none';

    for (const name of Object.keys(sums)) result.hashes.push({ name, sha256: sums[name], source: 'mirror' });
    if (github) {
      for (const asset of Object.values(github.assets)) {
        if (asset.sha256) result.hashes.push({ name: asset.name, sha256: asset.sha256, source: 'github' });
      }
    }
    return result;
  }

  function matchChecksum(hex, fileName, hashes) {
    const value = String(hex || '').toLowerCase();
    const list = Array.isArray(hashes) ? hashes : [];
    const same = list.find((item) => item.sha256 === value);
    if (same) return { state: 'match', name: same.name };
    const named = list.find((item) => item.name === fileName);
    if (named) return { state: 'mismatch', name: named.name };
    return { state: 'unknown', name: '' };
  }

  function detectPlatform(userAgent) {
    const agent = String(userAgent || '');
    if (/Android/i.test(agent)) return 'android';
    if (/Windows/i.test(agent)) return 'windows';
    return 'other';
  }

  function formatBytes(size) {
    if (!Number.isFinite(size) || size <= 0) return '';
    if (size >= 1048576) return (size / 1048576).toFixed(1) + ' MB';
    return Math.max(1, Math.round(size / 1024)) + ' KB';
  }

  function formatDate(iso, locale) {
    const time = Date.parse(iso || '');
    if (Number.isNaN(time)) return '';
    try {
      return new Date(time).toLocaleDateString(locale === 'en' ? 'en-US' : 'zh-CN', { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' });
    } catch (error) {
      return new Date(time).toISOString().slice(0, 10);
    }
  }

  /* The demo follows the real lease rules: a machine only starts or wakes
     when a task is sent, and nothing brings it back on its own. */
  function stageNext(step, action) {
    if (action === 'reset') return 'start';
    if (action === 'auto') return (STAGE_FLOW[step] && STAGE_FLOW[step].next) || step;
    if (action === 'send') return step === 'start' ? 'provisioning' : step === 'stopped' ? 'waking' : step;
    if (action === 'allow' || action === 'deny') return step === 'grant' ? 'idle' : step;
    if (action === 'skip') return step === 'idle' ? 'stopped' : step === 'idle2' ? 'deleted' : step;
    return step;
  }

  root.AgentHubSite = {
    ENTRY_MODES,
    SITE_PATHS,
    STAGE_FLOW,
    STAGE_STEPS,
    TEXT,
    buildEntryUrl,
    detectPlatform,
    formatBytes,
    inspectHostedAppUrl,
    localeSuggestion,
    localizedPath,
    matchChecksum,
    normalizeMode,
    normalizePath,
    parseDesktopManifest,
    parseGithubRelease,
    parseRepo,
    parseSha256Sums,
    resolveAppUrl,
    resolveRelease,
    stageNext,
    stripLocale,
  };

  if (typeof document === 'undefined' || !document.documentElement) return;

  /* ---------- Browser wiring ---------- */

  const html = document.documentElement;
  const locale = pageLocale(html.lang);
  const text = TEXT[locale];
  const metaContent = (name) => {
    const element = document.querySelector('meta[name="' + name + '"]');
    return element ? element.getAttribute('content') || '' : '';
  };
  const config = {
    app: resolveAppUrl(metaContent('agenthub:hosted-app-url'), root.location.href),
    registrationClosed: metaContent('agenthub:registration') === 'closed',
    repo: parseRepo(metaContent('agenthub:github-repo')),
  };
  const store = {
    get(key) {
      try {
        return root.localStorage.getItem(key);
      } catch (error) {
        return null;
      }
    },
    set(key, value) {
      try {
        root.localStorage.setItem(key, value);
      } catch (error) {
        /* Storage is optional. */
      }
    },
  };
  const tabGroups = [];
  let knownHashes = [];
  let liveRegion = null;

  html.classList.add('js');
  html.dataset.hosted = config.app ? 'on' : 'off';
  if (config.app && config.registrationClosed) html.dataset.registration = 'closed';
  if (localeSuggestion(locale, root.navigator.languages || [root.navigator.language], store.get(LOCALE_KEY))) {
    html.dataset.localeHint = 'on';
  }

  function reducedMotion() {
    return Boolean(root.matchMedia && root.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function announce(message) {
    if (!liveRegion) {
      liveRegion = document.createElement('div');
      liveRegion.className = 'sr-only';
      liveRegion.setAttribute('role', 'status');
      liveRegion.setAttribute('aria-live', 'polite');
      document.body.appendChild(liveRegion);
    }
    liveRegion.textContent = '';
    root.setTimeout(() => {
      liveRegion.textContent = message;
    }, 60);
  }

  function initEntryLinks() {
    if (!config.app) return;
    document.querySelectorAll('a[data-app-entry]').forEach((link) => {
      link.href = buildEntryUrl(config.app, link.dataset.appEntry);
    });
  }

  function initLocale() {
    const mode = normalizeMode(new URLSearchParams(root.location.search).get('mode'));
    const hash = /^#[A-Za-z][\w-]*$/.test(root.location.hash) ? root.location.hash : '';
    const suffix = (mode ? '?mode=' + mode : '') + hash;
    document.querySelectorAll('a[data-locale-switch]').forEach((link) => {
      const target = link.dataset.localeSwitch === 'en' ? 'en' : 'zh';
      if (suffix) link.href = link.getAttribute('href').split(/[?#]/)[0] + suffix;
      link.addEventListener('click', () => store.set(LOCALE_KEY, target));
    });
    document.querySelectorAll('[data-locale-dismiss]').forEach((button) => {
      button.addEventListener('click', () => {
        store.set(LOCALE_KEY, locale);
        delete html.dataset.localeHint;
      });
    });
  }

  function initNav() {
    const header = document.querySelector('[data-site-header]');
    if (!header) return;
    const onScroll = () => header.toggleAttribute('data-scrolled', root.scrollY > 4);
    onScroll();
    root.addEventListener('scroll', onScroll, { passive: true });

    const toggle = header.querySelector('[data-nav-toggle]');
    if (!toggle) return;
    const setOpen = (open) => {
      header.toggleAttribute('data-menu-open', open);
      toggle.setAttribute('aria-expanded', String(open));
    };
    toggle.addEventListener('click', () => setOpen(!header.hasAttribute('data-menu-open')));
    header.querySelectorAll('[data-site-menu] a').forEach((link) => link.addEventListener('click', () => setOpen(false)));
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && header.hasAttribute('data-menu-open')) {
        setOpen(false);
        toggle.focus();
      }
    });
    document.addEventListener('click', (event) => {
      if (header.hasAttribute('data-menu-open') && !header.contains(event.target)) setOpen(false);
    });
  }

  /* Tab lists start as plain in-page links to visible sections; this turns
     them into an ARIA tab interface when scripting is available. */
  function initTabs() {
    document.querySelectorAll('[data-tabs]').forEach((container) => {
      const list = container.querySelector('[data-tabs-list]');
      if (!list) return;
      const tabs = Array.from(list.querySelectorAll('a[data-tab]'));
      const panels = tabs.map((tab) => document.getElementById((tab.getAttribute('href') || '').slice(1)));
      if (!tabs.length || panels.some((panel) => !panel)) return;
      const vertical = container.dataset.tabs === 'vertical';
      const select = (index, focus) => {
        tabs.forEach((tab, position) => {
          const active = position === index;
          tab.setAttribute('aria-selected', String(active));
          tab.tabIndex = active ? 0 : -1;
          panels[position].hidden = !active;
        });
        container.dataset.activeTab = tabs[index].dataset.tab;
        if (focus) tabs[index].focus();
      };
      list.setAttribute('role', 'tablist');
      if (list.dataset.tabsLabel) list.setAttribute('aria-label', list.dataset.tabsLabel);
      if (vertical) list.setAttribute('aria-orientation', 'vertical');
      tabs.forEach((tab, index) => {
        const panel = panels[index];
        if (!tab.id) tab.id = panel.id + '-tab';
        tab.setAttribute('role', 'tab');
        tab.setAttribute('aria-controls', panel.id);
        panel.setAttribute('role', 'tabpanel');
        panel.setAttribute('aria-labelledby', tab.id);
        panel.tabIndex = 0;
        tab.addEventListener('click', (event) => {
          event.preventDefault();
          select(index, false);
        });
        tab.addEventListener('keydown', (event) => {
          const last = tabs.length - 1;
          const forward = event.key === 'ArrowRight' || (vertical && event.key === 'ArrowDown');
          const backward = event.key === 'ArrowLeft' || (vertical && event.key === 'ArrowUp');
          let next = -1;
          if (forward) next = index === last ? 0 : index + 1;
          else if (backward) next = index === 0 ? last : index - 1;
          else if (event.key === 'Home') next = 0;
          else if (event.key === 'End') next = last;
          else if (event.key === ' ' || event.key === 'Spacebar') next = index;
          if (next < 0) return;
          event.preventDefault();
          select(next, true);
        });
      });
      const hashIndex = () => tabs.findIndex((tab) => tab.getAttribute('href') === root.location.hash);
      const initial = hashIndex();
      select(initial >= 0 ? initial : 0, false);
      tabGroups.push({
        container,
        fromHash: initial >= 0,
        selectByName(name) {
          const index = tabs.findIndex((tab) => tab.dataset.tab === name);
          if (index >= 0) select(index, false);
        },
        syncHash() {
          const index = hashIndex();
          if (index < 0) return;
          select(index, false);
          container.scrollIntoView({ block: 'nearest' });
        },
      });
    });
    if (tabGroups.length) root.addEventListener('hashchange', () => tabGroups.forEach((group) => group.syncHash()));
  }

  function initStateScopes() {
    document.querySelectorAll('[data-state-scope]').forEach((scope) => {
      const own = (selector) => Array.from(scope.querySelectorAll(selector)).filter((element) => element.closest('[data-state-scope]') === scope);
      const buttons = own('[data-state-set]');
      const views = own('[data-state-when]');
      const apply = (value) => {
        scope.dataset.state = value;
        buttons.forEach((button) => button.setAttribute('aria-pressed', String(button.dataset.stateSet === value)));
        views.forEach((view) => {
          view.hidden = !view.dataset.stateWhen.split(/\s+/).includes(value);
        });
      };
      buttons.forEach((button) => button.addEventListener('click', () => apply(button.dataset.stateSet)));
      apply(scope.dataset.state || (buttons[0] ? buttons[0].dataset.stateSet : ''));
    });
  }

  async function copyText(value) {
    try {
      if (root.navigator.clipboard && root.navigator.clipboard.writeText) {
        await root.navigator.clipboard.writeText(value);
        return true;
      }
    } catch (error) {
      /* Fall back to the selection-based copy below. */
    }
    try {
      const area = document.createElement('textarea');
      area.value = value;
      area.setAttribute('readonly', '');
      area.className = 'sr-only';
      document.body.appendChild(area);
      area.select();
      const copied = document.execCommand('copy');
      area.remove();
      return copied;
    } catch (error) {
      return false;
    }
  }

  function initCopy() {
    document.querySelectorAll('button[data-copy]').forEach((button) => {
      const label = button.textContent;
      let timer = 0;
      button.addEventListener('click', async () => {
        const source = document.getElementById(button.dataset.copy);
        if (!source) return;
        const copied = await copyText(source.textContent.trim());
        announce(copied ? text.copied : text.copyFailed);
        if (!copied) return;
        button.textContent = text.copied;
        root.clearTimeout(timer);
        timer = root.setTimeout(() => {
          button.textContent = label;
        }, 1600);
      });
    });
  }

  function initReveal() {
    const items = document.querySelectorAll('[data-reveal]');
    if (!items.length || !('IntersectionObserver' in root) || reducedMotion()) return;
    const observer = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          entry.target.classList.add('is-visible');
          observer.unobserve(entry.target);
        });
      },
      { rootMargin: '0px 0px -6% 0px', threshold: 0.05 },
    );
    html.classList.add('reveal-on');
    items.forEach((item) => observer.observe(item));
  }

  function initRail() {
    const rail = document.querySelector('[data-rail]');
    if (!rail) return;
    let frame = 0;
    const update = () => {
      frame = 0;
      const rect = rail.getBoundingClientRect();
      const progress = (root.innerHeight * 0.6 - rect.top) / Math.max(rect.height, 1);
      rail.style.setProperty('--rail-progress', Math.min(1, Math.max(0, progress)).toFixed(4));
    };
    const schedule = () => {
      if (!frame) frame = root.requestAnimationFrame(update);
    };
    update();
    root.addEventListener('scroll', schedule, { passive: true });
    root.addEventListener('resize', schedule);
  }

  function initStage() {
    const stage = document.querySelector('[data-stage]');
    if (!stage) return;
    const log = stage.querySelector('[data-stage-log]');
    const form = stage.querySelector('[data-stage-form]');
    const input = stage.querySelector('[data-stage-input]');
    const send = stage.querySelector('[data-stage-send]');
    if (!log || !form || !input || !send) return;
    const skip = stage.querySelector('[data-stage-skip]');
    const reset = stage.querySelector('[data-stage-reset]');
    const chip = stage.querySelector('[data-stage-chip]');
    const grantActions = stage.querySelector('[data-stage-grant-actions]');
    const events = Array.from(stage.querySelectorAll('[data-stage-on]'));
    const notes = Array.from(stage.querySelectorAll('[data-stage-note]'));
    const vmItems = Array.from(stage.querySelectorAll('[data-vm-state]'));
    const echoes = Array.from(stage.querySelectorAll('[data-stage-echo]')).map((element) => ({ element, initial: element.textContent }));
    const label = (element, key) => (element && element.dataset['label' + key.charAt(0).toUpperCase() + key.slice(1)]) || '';
    let step = 'start';
    let grant = '';
    let timer = 0;
    let engaged = false;

    const render = () => {
      const index = STAGE_STEPS.indexOf(step);
      const flow = STAGE_FLOW[step];
      const focused = document.activeElement;
      const canSend = step === 'start' || step === 'stopped';
      stage.dataset.step = step;
      stage.dataset.vm = flow.vm;
      stage.dataset.grant = grant || 'pending';
      events.forEach((item) => {
        const at = STAGE_STEPS.indexOf(item.dataset.stageOn);
        const branch = item.dataset.stageBranch;
        item.hidden = !(at >= 0 && at <= index && (!branch || branch === grant));
      });
      notes.forEach((note) => {
        note.hidden = note.dataset.stageNote !== step;
      });
      vmItems.forEach((item) => {
        if (item.dataset.vmState === flow.vm) item.setAttribute('aria-current', 'step');
        else item.removeAttribute('aria-current');
      });
      if (grantActions) grantActions.hidden = step !== 'grant';
      send.setAttribute('aria-disabled', String(!canSend));
      input.readOnly = !canSend;
      if (skip) {
        const skipLabel = label(skip, step);
        skip.hidden = !skipLabel;
        if (skipLabel) skip.textContent = skipLabel;
      }
      if (chip) {
        const settledDeny = flow.chip === 'settled' && grant === 'deny';
        const chipLabel = (settledDeny && label(chip, 'settledDeny')) || label(chip, flow.chip);
        if (chipLabel) chip.textContent = chipLabel;
        chip.dataset.tone = settledDeny ? 'grant' : flow.chip;
      }
      log.scrollTop = log.scrollHeight;
      if (focused && focused !== document.body && stage.contains(focused) && focused.closest('[hidden]')) {
        const fallback = [skip, canSend ? input : null, reset].find((element) => element && !element.hidden);
        if (fallback) fallback.focus();
      }
    };

    const go = (next) => {
      root.clearTimeout(timer);
      if (next === 'start') {
        grant = '';
        input.value = input.dataset.sampleStart || '';
        echoes.forEach((item) => {
          item.element.textContent = item.initial;
        });
      }
      if (next === 'stopped') input.value = input.dataset.sampleStopped || '';
      step = next;
      render();
      const flow = STAGE_FLOW[step];
      if (flow.next) timer = root.setTimeout(() => go(flow.next), flow.delay);
    };
    const act = (action) => {
      const next = stageNext(step, action);
      if (next !== step || action === 'reset') go(next);
    };
    const engage = () => {
      if (engaged) return;
      engaged = true;
      log.setAttribute('aria-live', 'polite');
    };

    form.addEventListener('submit', (event) => {
      event.preventDefault();
      engage();
      if (send.getAttribute('aria-disabled') === 'true') return;
      const echo = stage.querySelector('[data-stage-echo="' + (step === 'start' ? 'first' : 'second') + '"]');
      const typed = input.value.trim();
      if (echo && typed) echo.textContent = typed;
      act('send');
    });
    input.addEventListener('focus', engage);
    stage.querySelectorAll('[data-stage-grant]').forEach((button) => {
      button.addEventListener('click', () => {
        engage();
        if (step !== 'grant') return;
        grant = button.dataset.stageGrant === 'allow' ? 'allow' : 'deny';
        act(grant);
      });
    });
    if (skip) {
      skip.addEventListener('click', () => {
        engage();
        act('skip');
      });
    }
    if (reset) {
      reset.addEventListener('click', () => {
        engage();
        act('reset');
      });
    }

    go('start');
    if (reducedMotion()) return;
    const autoplay = () => {
      root.setTimeout(() => {
        if (!engaged && step === 'start') act('send');
      }, 1100);
    };
    if (!('IntersectionObserver' in root)) {
      autoplay();
      return;
    }
    const watcher = new IntersectionObserver(
      (entries) => {
        if (!entries.some((entry) => entry.isIntersecting)) return;
        watcher.disconnect();
        autoplay();
      },
      { threshold: 0.3 },
    );
    watcher.observe(stage);
  }

  /*
   * /app/ is the stable public entry. It forwards to the configured hosted
   * app only for the two known modes; it never reads a destination from the
   * address bar, storage or the referrer.
   */
  function initAppRouter() {
    const router = document.querySelector('[data-app-router]');
    if (!router) return;
    const mode = normalizeMode(new URLSearchParams(root.location.search).get('mode'));
    const forward = mode && !(config.registrationClosed && mode === 'register');
    const state = config.app ? (forward ? 'forwarding' : 'choose') : 'selfhost';
    router.dataset.state = state;
    router.dataset.mode = mode || 'none';
    router.querySelectorAll('[data-router-when]').forEach((element) => {
      element.hidden = !element.dataset.routerWhen.split(/\s+/).includes(state);
    });
    router.querySelectorAll('[data-router-mode]').forEach((element) => {
      element.hidden = !element.dataset.routerMode.split(/\s+/).includes(mode || 'none');
    });
    if (state !== 'forwarding') return;
    const destination = buildEntryUrl(config.app, mode);
    const manual = router.querySelector('a[data-router-continue]');
    if (manual) manual.href = destination;
    root.location.replace(destination);
  }

  function initPlatform() {
    const group = tabGroups.find((item) => item.container.hasAttribute('data-platform-tabs'));
    const platform = detectPlatform(root.navigator.userAgent);
    html.dataset.platform = platform;
    if (group && !group.fromHash) group.selectByName(platform);
  }

  function readReleaseCache() {
    try {
      const cached = JSON.parse(root.sessionStorage.getItem(RELEASE_CACHE_KEY) || 'null');
      if (cached && cached.repo === config.repo && Date.now() - cached.at < RELEASE_CACHE_MS && cached.data) return cached.data;
    } catch (error) {
      /* The cache is optional. */
    }
    return null;
  }

  function writeReleaseCache(data) {
    try {
      root.sessionStorage.setItem(RELEASE_CACHE_KEY, JSON.stringify({ repo: config.repo, at: Date.now(), data }));
    } catch (error) {
      /* The cache is optional. */
    }
  }

  function applyRelease(release) {
    const summary = document.querySelector('[data-release-summary]');
    const status = document.querySelector('[data-release-status]');
    const known = Boolean(release.version);
    if (summary) summary.dataset.state = release.drift ? 'drift' : known ? 'ready' : 'unknown';
    if (status) {
      if (!known) {
        status.textContent = release.source === 'hosted' ? text.asset_unavailable : text.releaseUnknown;
      } else {
        const date = formatDate(release.publishedAt, locale);
        const parts = [
          text.releaseLatest.replace('{version}', 'v' + release.version),
          date ? text.releasePublished.replace('{date}', date) : '',
          text['releaseSource_' + release.source] || '',
        ];
        status.textContent = parts.filter(Boolean).join(text.separator) + (release.drift ? ' ' + text.releaseDrift : '');
      }
    }
    if (known) {
      document.querySelectorAll('[data-release-version]').forEach((element) => {
        element.textContent = 'v' + release.version;
      });
    }
    if (release.pageUrl) {
      document.querySelectorAll('a[data-release-link]').forEach((link) => {
        link.href = release.pageUrl;
      });
    }
    document.querySelectorAll('[data-release-asset]').forEach((row) => {
      const entry = release.assets[row.dataset.releaseAsset];
      if (!entry) return;
      row.dataset.assetState = entry.state;
      const notice = row.querySelector('[data-unsigned-notice]');
      if (notice) notice.hidden = entry.state !== 'hosted';
      const link = row.querySelector('a[data-asset-link]');
      if (link) {
        link.removeAttribute('aria-disabled');
        if (entry.state === 'unavailable') {
          link.removeAttribute('href');
          link.setAttribute('aria-disabled', 'true');
          link.textContent = text.asset_unavailable;
        } else if (entry.url) link.href = entry.url;
        else if (entry.state === 'missing' && release.pageUrl) link.href = release.pageUrl;
        const linkLabel = link.querySelector('[data-asset-label="named"]');
        if (linkLabel && entry.url && entry.name) linkLabel.textContent = text.downloadNamed.replace('{name}', entry.name);
      }
      const fileName = row.querySelector('[data-asset-name]');
      if (fileName && entry.url && entry.name) fileName.textContent = entry.name;
      const source = row.querySelector('[data-asset-source]');
      if (source) source.textContent = text['asset_' + entry.state] || '';
      const size = row.querySelector('[data-asset-size]');
      if (size) {
        size.hidden = !entry.size;
        if (entry.size) size.textContent = formatBytes(entry.size);
      }
      const shaRow = row.querySelector('[data-asset-sha-row]');
      const sha = row.querySelector('[data-asset-sha]');
      if (shaRow && sha) {
        shaRow.hidden = !entry.sha256;
        if (entry.sha256) sha.textContent = entry.sha256;
      }
    });
    const notes = document.querySelector('[data-release-notes]');
    const notesBody = document.querySelector('[data-release-notes-body]');
    if (notes && notesBody && release.notes) {
      notesBody.textContent = release.notes;
      notes.hidden = false;
    }
  }

  function initRelease() {
    const summary = document.querySelector('[data-release-summary]');
    if (!summary && !document.querySelector('[data-release-asset]')) return;
    if (typeof root.fetch !== 'function') return;
    if (summary) summary.dataset.state = 'checking';
    document.querySelectorAll('a[data-asset-link]').forEach((link) => {
      link.setAttribute('aria-disabled', 'true');
      link.addEventListener('click', (event) => {
        if (link.getAttribute('aria-disabled') === 'true') event.preventDefault();
      });
    });
    resolveRelease({
      fetchImpl: root.fetch.bind(root),
      origin: root.location.origin,
      repo: config.repo,
      app: config.app,
      githubData: readReleaseCache(),
      onGithubData: writeReleaseCache,
    })
      .then((release) => {
        knownHashes = release.hashes;
        applyRelease(release);
      })
      .catch(() => {
        if (summary) summary.dataset.state = 'unknown';
        if (config.app) {
          document.querySelectorAll('a[data-asset-link]').forEach((link) => {
            link.removeAttribute('href');
            link.textContent = text.asset_unavailable;
          });
        } else {
          document.querySelectorAll('a[data-asset-link]').forEach((link) => link.removeAttribute('aria-disabled'));
        }
        const status = document.querySelector('[data-release-status]');
        if (status) status.textContent = config.app ? text.asset_unavailable : text.releaseUnknown;
      });
  }

  function initVerify() {
    const scope = document.querySelector('[data-verify]');
    if (!scope) return;
    const input = scope.querySelector('[data-verify-input]');
    const output = scope.querySelector('[data-verify-result]');
    const hashRow = scope.querySelector('[data-verify-hash-row]');
    const hash = scope.querySelector('[data-verify-hash]');
    if (!input || !output) return;
    const show = (state, message) => {
      scope.dataset.verify = state;
      output.textContent = message;
    };
    input.addEventListener('change', async () => {
      const file = input.files && input.files[0];
      if (hashRow) hashRow.hidden = true;
      if (!file) return;
      if (!(root.crypto && root.crypto.subtle && typeof file.arrayBuffer === 'function')) {
        show('unknown', text.verifyUnsupported);
        return;
      }
      if (file.size > 1024 * 1024 * 1024) {
        show('unknown', text.verifyTooLarge);
        return;
      }
      show('working', text.verifyWorking);
      try {
        const digest = await root.crypto.subtle.digest('SHA-256', await file.arrayBuffer());
        const hex = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
        const verdict = matchChecksum(hex, file.name, knownHashes);
        if (hash && hashRow) {
          hash.textContent = hex;
          hashRow.hidden = false;
        }
        if (verdict.state === 'match') show('match', text.verifyMatch.replace('{name}', verdict.name));
        else if (verdict.state === 'mismatch') show('mismatch', text.verifyMismatch.replace('{name}', verdict.name));
        else show('unknown', text.verifyUnknown);
      } catch (error) {
        show('unknown', text.verifyFailed);
      }
    });
  }

  function start() {
    [initEntryLinks, initLocale, initNav, initTabs, initStateScopes, initCopy, initReveal, initRail, initStage, initAppRouter, initPlatform, initRelease, initVerify].forEach((init) => {
      try {
        init();
      } catch (error) {
        if (root.console && root.console.error) root.console.error(error);
      }
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
})(typeof globalThis !== 'undefined' ? globalThis : this);
