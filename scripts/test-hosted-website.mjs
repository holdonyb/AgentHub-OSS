#!/usr/bin/env node
/*
 * Checks for the public website in website/. Node built-ins only, synthetic
 * data only, loopback only. Nothing here reaches GitHub or a hosted instance.
 *
 *   node scripts/test-hosted-website.mjs
 *       Run every check.
 *
 *   node scripts/test-hosted-website.mjs --strict-deploy
 *       Also fail when scripts/deploy-website.sh does not publish a website
 *       file or does not fill in the hosted app placeholder.
 *
 *   node scripts/test-hosted-website.mjs --serve [--port 43190]
 *                                        [--hosted-app-url /console/] [--no-mirror]
 *       Preview the staged site on 127.0.0.1 with a synthetic download mirror.
 *       A same-origin --hosted-app-url also serves a stand-in console there,
 *       so the register / login handoff can be followed by hand.
 */
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { mkdtempSync, rmSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const websiteRoot = path.join(repoRoot, 'website');
const args = process.argv.slice(2);
const flag = (name) => args.includes(name);
const option = (name, fallback) => {
  const index = args.indexOf(name);
  return index >= 0 && args[index + 1] !== undefined ? args[index + 1] : fallback;
};

const SITE_ORIGIN = 'https://myagenthub.dev';
const REPO_PLACEHOLDER = '__AGENTHUB_GITHUB_REPO__';
const HOSTED_PLACEHOLDER = '__AGENTHUB_HOSTED_APP_URL__';
/* The deploy script's default repository. It is not a real GitHub owner, so
   the staged pages never look up a release over the network. */
const STAGE_REPO = 'YOUR_ORG/AgentHub-OSS';
const SYNTHETIC_HOSTED_ORIGIN = 'https://hosted.synthetic-agenthub.dev';
const SYNTHETIC_REPO = 'synthetic-org/AgentHub-OSS';
const PAGE_PATHS = ['/', '/download/', '/install/', '/release/', '/press/', '/app/'];
const LOCALES = [
  { code: 'zh', lang: 'zh-CN', prefix: '' },
  { code: 'en', lang: 'en', prefix: '/en' },
];
const TEXT_EXTENSIONS = new Set(['.html', '.json', '.xml', '.txt']);
/* Files that scripts/deploy-website.sh copies in from outside website/. */
const DEPLOY_ASSETS = [
  ['scripts/install.sh', '/install.sh'],
  ['scripts/install-docker.sh', '/install-docker.sh'],
  ['scripts/install-docker.ps1', '/install-docker.ps1'],
  ['docs/assets/agenthub-readme-hero.png', '/assets/agenthub-readme-hero.png'],
  ['docs/assets/agenthub-architecture-overview.png', '/assets/agenthub-architecture-overview.png'],
  ['docs/assets/agenthub-release-showcase.svg', '/assets/agenthub-release-showcase.svg'],
  ['docs/assets/agenthub-android-login-raw.png', '/assets/agenthub-android-login-raw.png'],
  ['docs/assets/agenthub-android-approval-real.png', '/assets/agenthub-android-approval-real.png'],
  ['docs/assets/agenthub-web-approval-real.png', '/assets/agenthub-web-approval-real.png'],
  ['docs/assets/agenthub-web-codex-real.png', '/assets/agenthub-web-codex-real.png'],
  ['docs/assets/agenthub-web-worker-status-real.png', '/assets/agenthub-web-worker-status-real.png'],
  ['assets/brand/agenthub-mark.svg', '/assets/agenthub-mark.svg'],
  ['assets/brand/agenthub-mark.svg', '/favicon.svg'],
  ['assets/brand/agenthub-icon.png', '/assets/agenthub-icon.png'],
];
/* Stable file names that every release publishes. */
const RELEASE_ASSETS = [
  'agenthub-android-release.apk',
  'agenthub-native-android-release.apk',
  'SHA256SUMS',
  'agenthub-worker-windows.zip',
  'agenthub-worker-linux.tar.gz',
  'agenthub-worker-macos.tar.gz',
  'worker-bundles-manifest.json',
];
const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.json': 'application/json',
  '.xml': 'application/xml',
  '.txt': 'text/plain; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.sh': 'text/x-shellscript; charset=utf-8',
  '.ps1': 'text/plain; charset=utf-8',
  '.apk': 'application/vnd.android.package-archive',
  '.exe': 'application/octet-stream',
};

/* ---------- Staging ---------- */

function walk(directory, prefix = '') {
  const found = [];
  const entries = readdirSync(directory, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name));
  for (const entry of entries) {
    const relative = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isDirectory()) found.push(...walk(path.join(directory, entry.name), relative));
    else if (entry.isFile()) found.push(relative);
  }
  return found;
}

function sha256(buffer) {
  return createHash('sha256').update(buffer).digest('hex');
}

function addSyntheticMirror(files) {
  const native = Buffer.from('synthetic native apk for local website checks\n');
  const webview = Buffer.from('synthetic webview apk for local website checks\n');
  const installer = Buffer.from('synthetic windows installer for local website checks\n');
  const sums = [
    `${sha256(native)}  agenthub-native-android-release.apk`,
    `${sha256(webview)}  agenthub-android-release.apk`,
    `${sha256(installer)}  AgentHub-9.9.9-x64.exe`,
  ];
  const manifest = {
    version: '9.9.9',
    tag: 'v9.9.9',
    packages: { 'win-x64': { filename: 'AgentHub-9.9.9-x64.exe', sha256: sha256(installer), size: installer.length } },
  };
  files.set('/downloads/agenthub-native-android-release.apk', native);
  files.set('/downloads/agenthub-android-release.apk', webview);
  files.set('/downloads/SHA256SUMS', Buffer.from(`${sums.join('\n')}\n`));
  files.set('/downloads/desktop/AgentHub-9.9.9-x64.exe', installer);
  files.set('/downloads/desktop/desktop-updates-manifest.json', Buffer.from(JSON.stringify(manifest)));
}

/* Builds the site in memory the way the deploy step publishes it: every file
   under website/, the two placeholders filled in, plus the copied-in assets. */
function buildSite({ hostedAppUrl = '', mirror = false } = {}) {
  const files = new Map();
  for (const relative of walk(websiteRoot)) {
    let body = readFileSync(path.join(websiteRoot, ...relative.split('/')));
    if (TEXT_EXTENSIONS.has(path.extname(relative))) {
      const text = body.toString('utf8').replaceAll(REPO_PLACEHOLDER, STAGE_REPO).replaceAll(HOSTED_PLACEHOLDER, hostedAppUrl);
      body = Buffer.from(text, 'utf8');
    }
    files.set(`/${relative}`, body);
  }
  for (const [source, target] of DEPLOY_ASSETS) {
    files.set(target, readFileSync(path.join(repoRoot, ...source.split('/'))));
  }
  files.set('/site-release.json', Buffer.from(JSON.stringify({
    schema: 'agenthub.site-release.v1', github_repo: STAGE_REPO, hosted_app_url: hostedAppUrl || null,
    entry: { register: '/app/?mode=register', login: '/app/?mode=login' }, locales: ['en', 'zh-CN'],
  })));
  if (mirror) addSyntheticMirror(files);
  return files;
}

function resolveFile(files, urlPath) {
  if (files.has(urlPath)) return urlPath;
  const directory = urlPath.endsWith('/') ? urlPath : `${urlPath}/`;
  return files.has(`${directory}index.html`) ? `${directory}index.html` : null;
}

function mimeOf(file) {
  return MIME[path.extname(file)] || 'text/plain; charset=utf-8';
}

/* Mirrors the nginx vhost: real files and directory indexes first, then the
   home page for everything else (try_files $uri $uri/ /index.html). */
function createSiteServer(files, { consolePath = '' } = {}) {
  return http.createServer((request, response) => {
    const url = new URL(request.url, 'http://127.0.0.1');
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      response.writeHead(405);
      response.end();
      return;
    }
    let pathname = url.pathname;
    try {
      pathname = decodeURIComponent(url.pathname);
    } catch {
      /* Keep the raw path. */
    }
    let type;
    let body;
    if (consolePath && pathname === consolePath) {
      const requested = url.searchParams.get('mode');
      const mode = requested === 'register' || requested === 'login' ? requested : 'none';
      type = MIME['.html'];
      body = Buffer.from(
        `<!doctype html><html lang="en"><head><meta charset="UTF-8"><title>Synthetic hosted console</title></head>` +
          `<body><main data-console-mode="${mode}"><h1>Synthetic hosted console</h1>` +
          `<p>Local stand-in for the hosted app. Requested mode: ${mode}.</p><p><a href="/">Back to the website</a></p></main></body></html>`,
      );
    } else {
      const file = resolveFile(files, pathname) || '/index.html';
      type = mimeOf(file);
      body = files.get(file);
    }
    response.writeHead(200, {
      'Content-Type': type,
      'Content-Length': body.length,
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
    });
    response.end(request.method === 'HEAD' ? undefined : body);
  });
}

function listen(server, port = 0) {
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => resolve(`http://127.0.0.1:${server.address().port}`));
  });
}

function close(server) {
  return new Promise((resolve) => {
    if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
    server.close(() => resolve());
  });
}

/* ---------- A small HTML reader ---------- */

function stripNonMarkup(html) {
  return html.replace(/<!--[\s\S]*?-->/g, '').replace(/(<script\b[^>]*>)[\s\S]*?(<\/script>)/gi, '$1$2');
}

function decodeEntities(value) {
  return value.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&amp;/g, '&');
}

function parseTags(html) {
  const tags = [];
  for (const match of stripNonMarkup(html).matchAll(/<([a-zA-Z][a-zA-Z0-9]*)\b([^<>]*)>/g)) {
    const attrs = {};
    for (const attribute of match[2].matchAll(/([a-zA-Z_:][-a-zA-Z0-9_:.]*)(?:\s*=\s*"([^"]*)")?/g)) {
      attrs[attribute[1].toLowerCase()] = attribute[2] === undefined ? '' : decodeEntities(attribute[2]);
    }
    tags.push({ name: match[1].toLowerCase(), attrs });
  }
  return tags;
}

function has(tag, name) {
  return Object.prototype.hasOwnProperty.call(tag.attrs, name);
}

function visibleText(html) {
  return decodeEntities(stripNonMarkup(html).replace(/<[^>]*>/g, ' ')).replace(/\s+/g, ' ');
}

function loadPages(files) {
  const pages = [];
  for (const locale of LOCALES) {
    for (const base of PAGE_PATHS) {
      const urlPath = locale.prefix + base;
      const file = resolveFile(files, urlPath);
      const html = file ? files.get(file).toString('utf8') : '';
      const tags = parseTags(html);
      const ids = tags.filter((tag) => has(tag, 'id')).map((tag) => tag.attrs.id);
      pages.push({ locale, base, urlPath, file, html, tags, ids });
    }
  }
  return pages;
}

function metaContent(page, key, value) {
  const tag = page.tags.find((item) => item.name === 'meta' && item.attrs[key] === value);
  return tag ? tag.attrs.content || '' : null;
}

function linkTargets(page) {
  const links = [];
  for (const tag of page.tags) {
    if ((tag.name === 'a' || tag.name === 'link') && has(tag, 'href')) links.push({ tag, value: tag.attrs.href });
    if ((tag.name === 'img' || tag.name === 'script') && has(tag, 'src')) links.push({ tag, value: tag.attrs.src });
  }
  return links;
}

function splitInternal(value) {
  const hashAt = value.indexOf('#');
  const hash = hashAt >= 0 ? value.slice(hashAt + 1) : '';
  const beforeHash = hashAt >= 0 ? value.slice(0, hashAt) : value;
  const queryAt = beforeHash.indexOf('?');
  return {
    pathname: queryAt >= 0 ? beforeHash.slice(0, queryAt) : beforeHash,
    query: queryAt >= 0 ? beforeHash.slice(queryAt + 1) : '',
    hash,
  };
}

function githubProblem(rest) {
  if (rest === '/releases' || rest === '/releases/latest') return '';
  const asset = /^\/releases\/latest\/download\/([^/?#]+)$/.exec(rest);
  if (asset) return RELEASE_ASSETS.includes(asset[1]) ? '' : 'is not a file that releases publish';
  const entry = /^\/(tree|blob)\/main\/([A-Za-z0-9._/-]+)$/.exec(rest);
  if (entry && !entry[2].split('/').includes('..')) {
    const target = path.join(repoRoot, ...entry[2].split('/'));
    if (!existsSync(target)) return 'does not exist in this repository';
    return (entry[1] === 'tree') === statSync(target).isDirectory() ? '' : 'uses tree/blob for the wrong kind of path';
  }
  return 'is not an expected GitHub path';
}

function linkProblem(files, pageByFile, page, link) {
  const { tag, value } = link;
  if (value.startsWith('#')) {
    return value.length > 1 && page.ids.includes(value.slice(1)) ? '' : 'points to a missing section on this page';
  }
  if (value.startsWith('/') && !value.startsWith('//')) {
    const { pathname, query, hash } = splitInternal(value);
    if (pathname.startsWith('/downloads/')) return 'links a mirror file statically; mirror links are set only after the release check';
    const file = resolveFile(files, pathname);
    if (!file) return 'is not published by the site';
    if (file.endsWith('/index.html') && !pathname.endsWith('/')) return 'must end with a slash';
    if (query && !(/^mode=(register|login)$/.test(query) && /\/app\/$/.test(pathname))) return 'carries an unexpected query string';
    if (hash) {
      const target = pageByFile.get(file);
      if (!target || !target.ids.includes(hash)) return 'points to a missing section';
    }
    return '';
  }
  if (value.startsWith(`${SITE_ORIGIN}/`)) {
    if (tag.name !== 'link') return 'is an absolute site URL in the page body; use a root-relative path';
    return resolveFile(files, value.slice(SITE_ORIGIN.length)) ? '' : 'is not published by the site';
  }
  const github = `https://github.com/${STAGE_REPO}`;
  if (value === github) return '';
  if (value.startsWith(`${github}/`)) return githubProblem(value.slice(github.length));
  return 'is not an allowed link target';
}

function normalizeTarget(value) {
  if (!value.startsWith('/')) return value;
  const { pathname, query, hash } = splitInternal(value);
  const base = pathname === '/en/' ? '/' : pathname.startsWith('/en/') ? pathname.slice(3) : pathname;
  return base + (query ? `?${query}` : '') + (hash ? `#${hash}` : '');
}

function sortedUnique(values) {
  return [...new Set(values)].sort();
}

/* ---------- Synthetic fetch for the release checks ---------- */

function fakeResponse(status, type, body) {
  const text = typeof body === 'string' ? body : JSON.stringify(body);
  const headers = { 'content-type': type, 'content-length': String(Buffer.byteLength(text)) };
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => headers[String(name).toLowerCase()] || null },
    text: async () => text,
    json: async () => JSON.parse(text),
  };
}

function fakeFetch(routes, fallback = () => fakeResponse(404, 'text/plain', 'not found')) {
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    const method = String(init.method || 'GET').toUpperCase();
    calls.push(`${method} ${url}`);
    const route = routes[url];
    return route ? route(method) : fallback(method);
  };
  return { fetchImpl, calls };
}

const digest = (seed) => sha256(Buffer.from(seed));
const MIRROR = 'https://site.synthetic';
const githubApi = `https://api.github.com/repos/${SYNTHETIC_REPO}/releases/latest`;
const githubDownload = (tag, name) => `https://github.com/${SYNTHETIC_REPO}/releases/download/${tag}/${name}`;

function githubRelease(tag, names, digests = {}) {
  return {
    tag_name: tag,
    published_at: '2026-12-01T08:00:00Z',
    draft: false,
    prerelease: false,
    body: 'Synthetic release notes.',
    assets: names.map((name) => ({
      name,
      size: 1048576,
      browser_download_url: githubDownload(tag, name),
      digest: digests[name] ? `sha256:${digests[name]}` : null,
    })),
  };
}

/* ---------- Preview ---------- */

async function servePreview() {
  const hosted = option('--hosted-app-url', '');
  const consolePath = hosted.startsWith('/') && !hosted.startsWith('//') ? (hosted.endsWith('/') ? hosted : `${hosted}/`) : '';
  const files = buildSite({ hostedAppUrl: hosted, mirror: !flag('--no-mirror') });
  const origin = await listen(createSiteServer(files, { consolePath }), Number(option('--port', '43190')));
  console.log(`AgentHub website preview: ${origin}/  (English: ${origin}/en/)`);
  console.log(hosted ? `Hosted app URL: ${hosted}` : 'Hosted app URL: not set, so the site runs in self-hosted mode');
  console.log(flag('--no-mirror') ? 'Download mirror: off' : 'Download mirror: synthetic files under /downloads/');
  console.log('Press Ctrl+C to stop.');
}

/* ---------- Checks ---------- */

async function registerChecks() {
  await import(pathToFileURL(path.join(websiteRoot, 'site.js')).href);
  const site = globalThis.AgentHubSite;
  const files = buildSite();
  const pages = loadPages(files);
  const pageByFile = new Map(pages.filter((page) => page.file).map((page) => [page.file, page]));
  const siteSource = readFileSync(path.join(websiteRoot, 'site.js'), 'utf8');

  test('every page exists in Chinese and English', () => {
    assert.equal(typeof site, 'object', 'website/site.js must expose AgentHubSite');
    const missing = pages.filter((page) => !page.file).map((page) => page.urlPath);
    assert.deepEqual(missing, []);
  });

  test('pages are well formed, accessible and indexable', () => {
    const problems = [];
    for (const page of pages) {
      const expect = (condition, message) => {
        if (!condition) problems.push(`${page.urlPath}: ${message}`);
      };
      const { tags } = page;
      const canonical = SITE_ORIGIN + page.urlPath;
      const counterpart = (prefix) => SITE_ORIGIN + prefix + page.base;
      const linkHref = (rel, hreflang) => {
        const tag = tags.find((item) => item.name === 'link' && item.attrs.rel === rel && (!hreflang || item.attrs.hreflang === hreflang));
        return tag ? tag.attrs.href : null;
      };
      const title = (/<title>([^<]*)<\/title>/i.exec(page.html) || [])[1] || '';
      const description = metaContent(page, 'name', 'description') || '';

      expect(/^<!doctype html>/i.test(page.html), 'must start with <!doctype html>');
      expect((tags.find((tag) => tag.name === 'html') || { attrs: {} }).attrs.lang === page.locale.lang, `html lang must be ${page.locale.lang}`);
      expect(tags.filter((tag) => tag.name === 'h1').length === 1, 'must have exactly one h1');
      expect(tags.filter((tag) => tag.name === 'main').length === 1, 'must have exactly one main landmark');
      expect((tags.find((tag) => tag.name === 'main') || { attrs: {} }).attrs.id === 'main', 'main must have id="main"');
      expect(tags.filter((tag) => tag.name === 'nav').length >= 2, 'must have header and footer navigation');
      expect(title.length >= 10 && title.length <= 70, `title length ${title.length} is outside 10-70`);
      expect(title.includes('AgentHub'), 'title must name AgentHub');
      expect(description.length >= 30 && description.length <= 320, `description length ${description.length} is outside 30-320`);
      expect(linkHref('canonical') === canonical, 'canonical must be this page');
      expect(linkHref('alternate', 'zh-CN') === counterpart(''), 'hreflang zh-CN must point to the Chinese page');
      expect(linkHref('alternate', 'en') === counterpart('/en'), 'hreflang en must point to the English page');
      expect(linkHref('alternate', 'x-default') === counterpart(''), 'hreflang x-default must point to the Chinese page');
      expect(metaContent(page, 'property', 'og:url') === canonical, 'og:url must equal the canonical URL');
      for (const property of ['og:title', 'og:description', 'og:locale', 'og:site_name']) {
        expect(Boolean(metaContent(page, 'property', property)), `${property} is missing`);
      }
      const image = metaContent(page, 'property', 'og:image') || '';
      expect(image.startsWith(`${SITE_ORIGIN}/`) && Boolean(resolveFile(files, image.slice(SITE_ORIGIN.length))), 'og:image must be a published file');
      expect(metaContent(page, 'name', 'viewport') !== null, 'viewport meta is missing');

      const hostedMeta = tags.findIndex((tag) => tag.name === 'meta' && tag.attrs.name === 'agenthub:hosted-app-url');
      const repoMeta = tags.findIndex((tag) => tag.name === 'meta' && tag.attrs.name === 'agenthub:github-repo');
      const script = tags.findIndex((tag) => tag.name === 'script' && tag.attrs.src === '/site.js');
      expect(hostedMeta >= 0 && repoMeta >= 0, 'hosted app and repository meta tags are required');
      expect(script > hostedMeta && script > repoMeta, 'site.js must load after the configuration meta tags');
      expect(tags.some((tag) => tag.name === 'link' && tag.attrs.rel === 'stylesheet' && tag.attrs.href === '/styles.css'), 'must load /styles.css');

      const firstLink = tags.find((tag) => tag.name === 'a');
      expect(Boolean(firstLink) && firstLink.attrs.href === '#main' && (firstLink.attrs.class || '').includes('skip-link'), 'the first link must be the skip link');
      expect(new Set(page.ids).size === page.ids.length, 'ids must be unique');

      for (const tag of tags) {
        for (const reference of ['aria-controls', 'aria-labelledby', 'aria-describedby', 'for', 'data-copy']) {
          if (!has(tag, reference)) continue;
          for (const id of tag.attrs[reference].split(/\s+/).filter(Boolean)) {
            expect(page.ids.includes(id), `${reference}="${id}" has no matching id`);
          }
        }
        if (tag.name === 'img') {
          expect(has(tag, 'alt'), `image ${tag.attrs.src} needs an alt attribute`);
          expect(/^\d+$/.test(tag.attrs.width || '') && /^\d+$/.test(tag.attrs.height || ''), `image ${tag.attrs.src} needs width and height`);
        }
        if (tag.name === 'button') expect(has(tag, 'type'), 'every button needs a type');
        if (tag.name === 'a') expect(has(tag, 'href'), 'every link needs an href');
        if (tag.name === 'input' && tag.attrs.type !== 'hidden') expect(has(tag, 'id'), 'every input needs an id for its label');
        if (has(tag, 'tabindex')) expect(tag.attrs.tabindex === '0' || tag.attrs.tabindex === '-1', 'tabindex must not reorder focus');
        expect(!has(tag, 'style'), `inline style on <${tag.name}>`);
        expect(!has(tag, 'target'), `target attribute on <${tag.name}>`);
        expect(!Object.keys(tag.attrs).some((name) => /^on[a-z]+$/.test(name)), `inline event handler on <${tag.name}>`);
      }
      for (const input of tags.filter((tag) => tag.name === 'input' && has(tag, 'id'))) {
        expect(tags.some((tag) => tag.name === 'label' && tag.attrs.for === input.attrs.id), `input #${input.attrs.id} needs a label`);
      }

      for (const block of page.html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
        if (/\bsrc="/.test(block[1])) {
          expect(block[2].trim() === '', 'a script with src must be empty');
        } else {
          expect(/type="application\/ld\+json"/.test(block[1]), 'inline scripts are not allowed');
          let parsed = null;
          try {
            parsed = JSON.parse(block[2]);
          } catch {
            parsed = null;
          }
          expect(parsed !== null && parsed['@type'] === 'SoftwareApplication', 'structured data must be valid JSON-LD');
          expect(parsed === null || (!('offers' in parsed) && !('aggregateRating' in parsed)), 'structured data must not claim offers or ratings');
        }
      }
    }
    assert.deepEqual(problems, []);
  });

  test('links resolve to published files, real documents and real release files', () => {
    const problems = [];
    for (const page of pages) {
      for (const link of linkTargets(page)) {
        const problem = linkProblem(files, pageByFile, page, link);
        if (problem) problems.push(`${page.urlPath}: ${link.value} ${problem}`);
      }
    }
    assert.deepEqual(problems, []);

    const releaseWorkflow = readFileSync(path.join(repoRoot, '.github', 'workflows', 'release.yml'), 'utf8');
    const bundleScript = readFileSync(path.join(repoRoot, 'scripts', 'build-worker-bundle.py'), 'utf8');
    for (const name of RELEASE_ASSETS) {
      assert.ok(releaseWorkflow.includes(name) || bundleScript.includes(name), `${name} is not produced by the release pipeline`);
    }
  });

  test('copy stays truthful: no prices, statistics, filler, stale versions or invented hosts', () => {
    const forbidden = [
      [/lorem ipsum|\bTODO\b|\bTBD\b|placeholder|coming soon/i, 'filler text'],
      [/占位|敬请期待|即将上线|即将推出/, 'filler text'],
      [/v0\.1\.1/, 'a stale version number'],
      [/[¥$€£]\s?\d|\d\s?(元|美元|USD|CNY)\b|\bper (month|seat|user)\b|\/\s?(月|month)\b/i, 'a price'],
      [/免费试用|限时|折扣|优惠|free trial|discount|money-back/i, 'an offer'],
      [/\d[\d,.]*\s*\+?\s*(万|亿)?\s*(名|位|个|家)?\s*(用户|团队|企业|客户|开发者)/, 'a usage statistic'],
      [/\d[\d,.]*\s*\+?\s*(k|m|million|thousand)?\s*\+?\s*(users|customers|teams|companies|developers)\b/i, 'a usage statistic'],
    ];
    const problems = [];
    for (const page of pages) {
      const text = visibleText(page.html);
      for (const [pattern, label] of forbidden) {
        const match = pattern.exec(text);
        if (match) problems.push(`${page.urlPath}: contains ${label}: "${match[0]}"`);
      }
    }
    for (const relative of walk(websiteRoot)) {
      const source = readFileSync(path.join(websiteRoot, ...relative.split('/')), 'utf8');
      if (/https:\/\/app\./.test(source) || /(?<!my)agenthub\.dev/.test(source)) problems.push(`${relative}: names a hosted origin instead of using the placeholder`);
    }
    assert.deepEqual(problems, []);
  });

  test('strings that the self-host onboarding contract relies on are preserved', () => {
    const read = (...parts) => readFileSync(path.join(websiteRoot, ...parts), 'utf8');
    const expected = [
      [read('index.html'), ['href="/download/"', 'href="/install/"', 'href="/press/"', 'href="/release/"', 'href="/assets/agenthub-mark.svg"', '先选安装模式']],
      [read('download', 'index.html'), ['下载 release 资产', '更新当前版', '安装原生版', 'agenthub-worker-windows.zip', 'SHA256SUMS', 'Claude / Codex / Kimi']],
      [read('release', 'index.html'), ['AgentHub 当前稳定版', 'Claude / Codex / Kimi']],
      [read('press', 'index.html'), ['Launch copy, links, and assets', 'docs/LAUNCH_COPY.md', '中文长版']],
      [read('install', 'index.html'), ['本机模式', 'Docker 模式', 'VM 模式', 'npm run local:dev', 'http://localhost:43073']],
    ];
    const android = ['agenthub-android-release.apk', 'agenthub-native-android-release.apk', 'xin.ifix.agenthub', 'dev.myagenthub.mobile', '可与当前版共存', 'releases/latest', 'SHA256SUMS'];
    expected.push([read('download', 'index.html'), android], [read('release', 'index.html'), android]);
    const missing = [];
    expected.forEach(([source, needles], index) => {
      for (const needle of needles) if (!source.includes(needle)) missing.push(`group ${index + 1}: ${needle}`);
    });
    assert.deepEqual(missing, []);
  });

  test('Chinese and English pages stay in step', () => {
    const profile = (page) => {
      const values = (attribute) => page.tags.filter((tag) => has(tag, attribute)).map((tag) => tag.attrs[attribute]).sort();
      return {
        ids: [...page.ids].sort(),
        targets: sortedUnique(linkTargets(page).filter((link) => link.tag.name !== 'link').map((link) => normalizeTarget(link.value))),
        entries: values('data-app-entry'),
        hostedOnly: values('data-hosted-only').length,
        selfhostOnly: values('data-selfhost-only').length,
        releaseAssets: values('data-release-asset'),
        tabs: values('data-tab'),
        states: values('data-state-set'),
        copies: values('data-copy'),
        stageSteps: values('data-stage-on'),
        routerStates: values('data-router-when'),
      };
    };
    for (const base of PAGE_PATHS) {
      const chinese = pages.find((page) => page.locale.code === 'zh' && page.base === base);
      const english = pages.find((page) => page.locale.code === 'en' && page.base === base);
      assert.deepEqual(profile(english), profile(chinese), `${base} differs between locales`);
      const switchTo = (page, target) => page.tags.filter((tag) => tag.name === 'a' && tag.attrs['data-locale-switch'] === target).map((tag) => tag.attrs.href);
      assert.ok(switchTo(chinese, 'en').length >= 2 && switchTo(chinese, 'en').every((href) => href === `/en${base}`), `${base}: Chinese page must link to its English page`);
      assert.ok(switchTo(english, 'zh').length >= 2 && switchTo(english, 'zh').every((href) => href === base), `/en${base}: English page must link to its Chinese page`);
    }
  });

  test('sitemap, robots and the site release manifest describe the same site', () => {
    const sitemap = files.get('/sitemap.xml').toString('utf8');
    const listed = [...sitemap.matchAll(/<loc>([^<]+)<\/loc>/g)].map((match) => match[1]).sort();
    assert.deepEqual(listed, pages.map((page) => SITE_ORIGIN + page.urlPath).sort());

    const robots = files.get('/robots.txt').toString('utf8');
    assert.ok(robots.includes(`Sitemap: ${SITE_ORIGIN}/sitemap.xml`));
    assert.ok(!/^Disallow:\s*\/\s*$/m.test(robots), 'robots.txt must not block the whole site');

    const source = JSON.parse(files.get('/site-release.json').toString('utf8'));
    assert.equal(source.schema, 'agenthub.site-release.v1');
    assert.equal(source.hosted_app_url, null);
    assert.equal(source.github_repo, STAGE_REPO);
    for (const [mode, entry] of Object.entries(source.entry)) {
      assert.equal(entry, `/app/?mode=${mode}`);
      assert.ok(site.ENTRY_MODES.includes(mode));
    }
    assert.deepEqual(Object.keys(source.entry).sort(), [...site.ENTRY_MODES].sort());
  });

  test('the hosted app setting is one placeholder, and unset means self-hosted', () => {
    for (const relative of walk(websiteRoot).filter((name) => name.endsWith('.html'))) {
      const source = readFileSync(path.join(websiteRoot, ...relative.split('/')), 'utf8');
      assert.equal(source.split(HOSTED_PLACEHOLDER).length - 1, 1, `${relative} must carry the hosted placeholder exactly once`);
      assert.ok(source.includes(`<meta name="agenthub:hosted-app-url" content="${HOSTED_PLACEHOLDER}" />`), `${relative} must carry it in the hosted meta tag`);
      assert.ok(source.includes(`<meta name="agenthub:github-repo" content="${REPO_PLACEHOLDER}" />`), `${relative} must carry the repository meta tag`);
    }
    for (const page of pages) {
      assert.equal(site.resolveAppUrl(HOSTED_PLACEHOLDER, SITE_ORIGIN + page.urlPath), null, 'an unreplaced placeholder is not a hosted app');
      assert.equal(site.resolveAppUrl(metaContent(page, 'name', 'agenthub:hosted-app-url'), SITE_ORIGIN + page.urlPath), null, 'an empty setting is not a hosted app');
    }

    const hostedFiles = buildSite({ hostedAppUrl: SYNTHETIC_HOSTED_ORIGIN });
    assert.equal(JSON.parse(hostedFiles.get('/site-release.json').toString('utf8')).hosted_app_url, SYNTHETIC_HOSTED_ORIGIN);
    for (const page of loadPages(hostedFiles)) {
      const target = site.resolveAppUrl(metaContent(page, 'name', 'agenthub:hosted-app-url'), SITE_ORIGIN + page.urlPath);
      assert.deepEqual(target, { kind: 'origin', href: `${SYNTHETIC_HOSTED_ORIGIN}/` }, page.urlPath);
      assert.equal(site.buildEntryUrl(target, 'register'), `${SYNTHETIC_HOSTED_ORIGIN}/?mode=register`);
      assert.equal(site.buildEntryUrl(target, 'login'), `${SYNTHETIC_HOSTED_ORIGIN}/?mode=login`);
    }
  });

  test('only a trusted https origin or a same-origin path can be the hosted app', () => {
    const page = `${SITE_ORIGIN}/download/`;
    const rejected = [
      '',
      '   ',
      HOSTED_PLACEHOLDER,
      'hosted.synthetic-agenthub.dev',
      'http://hosted.synthetic-agenthub.dev',
      'javascript:alert(1)',
      'data:text/html,hello',
      '//hosted.synthetic-agenthub.dev',
      'https://user:secret@hosted.synthetic-agenthub.dev',
      'https://hosted.synthetic-agenthub.dev/console',
      'https://hosted.synthetic-agenthub.dev/?mode=register',
      'https://hosted.synthetic-agenthub.dev#welcome',
      'https://hosted.synthetic-agenthub.dev\\@evil.synthetic',
      'https://localhost',
      'https://127.0.0.1',
      'https://[::1]',
      'https://agenthub.example.com',
      'https://agenthub.test',
      SITE_ORIGIN,
      `${SITE_ORIGIN}/`,
      '/',
      '/app/',
      '/en/app/',
      '/download/',
      '/en/press/',
      '/\\evil.synthetic',
      '/console/?next=https://evil.synthetic',
      '/console/#section',
      '/console /',
      'console/',
      '../console/',
    ];
    for (const value of rejected) assert.equal(site.resolveAppUrl(value, page), null, `must reject ${JSON.stringify(value)}`);
    assert.equal(site.resolveAppUrl('/download', page), null, 'the page cannot be its own hosted app');
    assert.equal(site.resolveAppUrl('/console/', 'not a url'), null);

    assert.deepEqual(site.resolveAppUrl(` ${SYNTHETIC_HOSTED_ORIGIN}/ `, page), { kind: 'origin', href: `${SYNTHETIC_HOSTED_ORIGIN}/` });
    assert.deepEqual(site.resolveAppUrl('HTTPS://Hosted.Synthetic-AgentHub.dev:8443', page), { kind: 'origin', href: 'https://hosted.synthetic-agenthub.dev:8443/' });
    assert.deepEqual(site.resolveAppUrl('/console', page), { kind: 'path', href: `${SITE_ORIGIN}/console/` });
    assert.deepEqual(site.resolveAppUrl('/console/', 'http://127.0.0.1:43190/app/?mode=login'), { kind: 'path', href: 'http://127.0.0.1:43190/console/' });

    const target = site.resolveAppUrl('/console/', page);
    assert.equal(site.buildEntryUrl(target, 'register'), `${SITE_ORIGIN}/console/?mode=register`);
    assert.equal(site.buildEntryUrl(target, 'LOGIN'), `${SITE_ORIGIN}/console/?mode=login`);
    for (const mode of ['', null, undefined, 'admin', 'register&next=https://evil.synthetic', 'https://evil.synthetic']) {
      assert.equal(site.normalizeMode(mode), '');
      assert.equal(site.buildEntryUrl(target, mode), `${SITE_ORIGIN}/console/`);
    }

    const fixturePath = path.join(repoRoot, 'packages', 'client-core', 'hosted-app-url.fixtures.json');
    if (existsSync(fixturePath)) {
      const fixtures = JSON.parse(readFileSync(fixturePath, 'utf8'));
      for (const [input, expected] of fixtures.accepted) assert.deepEqual(site.inspectHostedAppUrl(input), { ok: true, url: expected }, `client fixture ${JSON.stringify(input)}`);
      for (const [input, reason] of fixtures.rejected) assert.deepEqual(site.inspectHostedAppUrl(input), { ok: false, reason }, `client fixture ${JSON.stringify(input)}`);
    }
  });

  test('register and login always go through /app/ with a known mode', () => {
    for (const page of pages) {
      const prefix = page.locale.prefix;
      const entries = page.tags.filter((tag) => has(tag, 'data-app-entry'));
      assert.ok(entries.some((tag) => tag.attrs['data-app-entry'] === 'register') && entries.some((tag) => tag.attrs['data-app-entry'] === 'login'), `${page.urlPath} needs register and login links`);
      for (const tag of entries) {
        assert.ok(site.ENTRY_MODES.includes(tag.attrs['data-app-entry']), `${page.urlPath}: unknown entry mode`);
        assert.equal(tag.attrs.href, `${prefix}/app/?mode=${tag.attrs['data-app-entry']}`, `${page.urlPath}: entry links must use the public entry`);
      }
      for (const tag of page.tags.filter((item) => item.name === 'a' && (item.attrs.href || '').includes('mode='))) {
        assert.ok(has(tag, 'data-app-entry'), `${page.urlPath}: ${tag.attrs.href} must be an entry link`);
      }
      const header = page.tags.filter((tag) => (tag.attrs.class || '').split(/\s+/).some((name) => name === 'link-quiet' || name === 'button--small'));
      assert.ok(header.some((tag) => has(tag, 'data-hosted-only')) && header.some((tag) => has(tag, 'data-selfhost-only')), `${page.urlPath}: header needs hosted and self-hosted actions`);
    }

    for (const page of pages.filter((item) => item.base === '/app/')) {
      assert.ok(page.tags.some((tag) => has(tag, 'data-app-router')), `${page.urlPath} must be the entry router`);
      const panels = page.tags.filter((tag) => has(tag, 'data-router-when'));
      assert.deepEqual(panels.map((tag) => tag.attrs['data-router-when']).sort(), ['choose', 'forwarding', 'selfhost']);
      for (const panel of panels) {
        assert.equal(has(panel, 'hidden'), panel.attrs['data-router-when'] !== 'selfhost', `${page.urlPath}: only the self-hosted panel is visible before scripting`);
      }
      assert.ok(page.tags.some((tag) => tag.name === 'a' && has(tag, 'data-router-continue')), `${page.urlPath} needs a manual continue link`);
    }

    assert.equal((siteSource.match(/location\.replace\(/g) || []).length, 1, 'site.js may navigate away in exactly one place');
    assert.match(siteSource, /const destination = buildEntryUrl\(config\.app, mode\);[\s\S]{0,240}root\.location\.replace\(destination\);/);
    assert.doesNotMatch(siteSource, /location\.assign|location\.href\s*=|window\.open|\.innerHTML|\.outerHTML|document\.write|\beval\(|new Function|insertAdjacentHTML|document\.referrer/);
  });

  test('downloads prefer a verified mirror and fall back truthfully', async () => {
    const native = 'agenthub-native-android-release.apk';
    const webview = 'agenthub-android-release.apk';
    const installer = 'AgentHub-2.0.0-x64.exe';
    const apk = () => fakeResponse(200, 'application/vnd.android.package-archive', 'binary');
    const binary = () => fakeResponse(200, 'application/octet-stream', 'binary');
    const manifest = (version) => ({
      version,
      tag: `v${version}`,
      packages: { 'win-x64': { filename: `AgentHub-${version}-x64.exe`, sha256: digest(`installer ${version}`), size: 73400320 } },
    });
    const sums = (entries) => () => fakeResponse(200, 'text/plain', `${Object.entries(entries).map(([name, hash]) => `${hash}  ${name}`).join('\n')}\n`);
    const fresh = { [native]: digest('native 2.0.0'), [webview]: digest('webview 2.0.0'), [installer]: digest('installer 2.0.0') };

    {
      const hosted = manifest('2.0.0');
      hosted.channel = 'hosted';
      hosted.hosted_app_url = SYNTHETIC_HOSTED_ORIGIN;
      hosted.packages['win-x64'].size = 6;
      hosted.packages['android-native'] = { filename: native, size: 6, sha256: fresh[native] };
      hosted.packages['android-webview'] = { filename: webview, size: 6, sha256: fresh[webview] };
      const app = { kind: 'origin', href: hosted.hosted_app_url + '/' };
      const { fetchImpl, calls } = fakeFetch({
        [MIRROR + '/downloads/SHA256SUMS']: sums(fresh),
        [MIRROR + '/downloads/desktop/desktop-updates-manifest.json']: () => fakeResponse(200, 'application/json', hosted),
        [MIRROR + '/downloads/' + native]: apk,
        [MIRROR + '/downloads/' + webview]: apk,
        [MIRROR + '/downloads/desktop/' + installer]: binary,
      });
      const resolve = () => site.resolveRelease({ fetchImpl, origin: MIRROR, repo: SYNTHETIC_REPO, app });
      const current = await resolve();
      assert.equal(current.source, 'hosted');
      assert.equal(current.assets['win-x64'].url, '/downloads/desktop/' + installer);
      assert.equal(current.assets['android-native'].url, '/downloads/' + native);
      assert.equal(current.hashes.length, 3);
      assert.equal(current.assets.sha256sums.url, '/downloads/SHA256SUMS');
      hosted.packages['android-native'].sha256 = digest('different apk');
      hosted.packages['win-x64'].size += 1;
      const broken = await resolve();
      assert.equal(broken.assets['android-native'].state, 'unavailable');
      assert.equal(broken.assets['win-x64'].url, '');
      assert.equal(broken.assets['android-webview'].state, 'hosted');
      hosted.hosted_app_url = 'https://unrelated.invalid';
      const other = await resolve();
      assert.equal(other.version, '');
      assert.equal(other.hashes.length, 0);
      assert.ok(!calls.some((call) => call.includes('api.github.com')));
    }

    {
      const captured = [];
      const { fetchImpl, calls } = fakeFetch({
        [`${MIRROR}/downloads/SHA256SUMS`]: sums(fresh),
        [`${MIRROR}/downloads/desktop/desktop-updates-manifest.json`]: () => fakeResponse(200, 'application/json', manifest('2.0.0')),
        [`${MIRROR}/downloads/${native}`]: apk,
        [`${MIRROR}/downloads/${webview}`]: apk,
        [`${MIRROR}/downloads/desktop/${installer}`]: binary,
        [githubApi]: () => fakeResponse(200, 'application/json', githubRelease('v2.0.0', [native, webview, installer, 'SHA256SUMS'], fresh)),
      });
      const release = await site.resolveRelease({ fetchImpl, origin: MIRROR, repo: SYNTHETIC_REPO, onGithubData: (data) => captured.push(data) });
      assert.equal(release.version, '2.0.0');
      assert.equal(release.drift, false);
      assert.equal(release.source, 'mixed');
      assert.equal(release.pageUrl, `https://github.com/${SYNTHETIC_REPO}/releases/tag/v2.0.0`);
      assert.deepEqual(release.assets['android-native'], { state: 'mirror', url: `/downloads/${native}`, name: native, sha256: fresh[native], size: 6 });
      assert.equal(release.assets['android-webview'].state, 'mirror');
      assert.deepEqual(release.assets['win-x64'], { state: 'mirror', url: `/downloads/desktop/${installer}`, name: installer, sha256: digest('installer 2.0.0'), size: 73400320 });
      assert.equal(release.assets.sha256sums.url, '/downloads/SHA256SUMS');
      assert.equal(captured.length, 1, 'a valid GitHub answer is offered to the cache once');
      assert.ok(calls.includes(`HEAD ${MIRROR}/downloads/${native}`), 'a mirror file is used only after it is probed');
      assert.deepEqual(site.matchChecksum(fresh[native].toUpperCase(), 'renamed.apk', release.hashes), { state: 'match', name: native });
      assert.deepEqual(site.matchChecksum(digest('tampered'), native, release.hashes), { state: 'mismatch', name: native });
      assert.deepEqual(site.matchChecksum(digest('tampered'), 'unrelated.bin', release.hashes), { state: 'unknown', name: '' });

      const cached = fakeFetch({});
      const again = await site.resolveRelease({ fetchImpl: cached.fetchImpl, origin: MIRROR, repo: SYNTHETIC_REPO, githubData: captured[0] });
      assert.ok(!cached.calls.some((call) => call.includes('api.github.com')), 'cached release data avoids a second API call');
      assert.equal(again.assets['android-native'].state, 'github');
    }

    {
      const page = () => fakeResponse(200, 'text/html; charset=utf-8', '<!doctype html><title>AgentHub</title>');
      const { fetchImpl } = fakeFetch({ [githubApi]: () => fakeResponse(403, 'application/json', { message: 'rate limited' }) }, page);
      const release = await site.resolveRelease({ fetchImpl, origin: MIRROR, repo: SYNTHETIC_REPO });
      assert.equal(release.version, '');
      assert.equal(release.source, 'none');
      for (const key of ['android-native', 'android-webview', 'win-x64', 'sha256sums']) {
        assert.equal(release.assets[key].state, 'unknown', `${key} must keep its static link when nothing can be confirmed`);
        assert.equal(release.assets[key].url, '');
      }
    }

    {
      const stale = { [native]: digest('native 1.9.0'), [webview]: fresh[webview] };
      const { fetchImpl, calls } = fakeFetch({
        [`${MIRROR}/downloads/SHA256SUMS`]: sums(stale),
        [`${MIRROR}/downloads/desktop/desktop-updates-manifest.json`]: () => fakeResponse(200, 'application/json', manifest('1.9.0')),
        [`${MIRROR}/downloads/${native}`]: apk,
        [`${MIRROR}/downloads/${webview}`]: apk,
        [`${MIRROR}/downloads/desktop/AgentHub-1.9.0-x64.exe`]: binary,
        [githubApi]: () => fakeResponse(200, 'application/json', githubRelease('v2.0.0', [native, webview, installer, 'SHA256SUMS'], fresh)),
      });
      const release = await site.resolveRelease({ fetchImpl, origin: MIRROR, repo: SYNTHETIC_REPO });
      assert.equal(release.drift, true, 'a mirror that disagrees with the latest release is reported');
      assert.equal(release.assets['android-native'].url, githubDownload('v2.0.0', native));
      assert.equal(release.assets['android-webview'].state, 'mirror', 'a mirror file that still matches stays usable');
      assert.equal(release.assets['win-x64'].url, githubDownload('v2.0.0', installer));
      assert.equal(release.assets.sha256sums.url, githubDownload('v2.0.0', 'SHA256SUMS'));
      assert.ok(!calls.includes(`HEAD ${MIRROR}/downloads/${native}`), 'a stale mirror file is not offered');
    }

    {
      const { fetchImpl } = fakeFetch({ [githubApi]: () => fakeResponse(200, 'application/json', githubRelease('v2.0.0', [native, webview, 'SHA256SUMS'])) });
      const release = await site.resolveRelease({ fetchImpl, origin: MIRROR, repo: SYNTHETIC_REPO });
      assert.equal(release.assets['android-native'].state, 'github');
      assert.deepEqual(release.assets['win-x64'], { state: 'missing', url: '', name: '', sha256: '', size: 0 });
    }

    {
      const hostile = githubRelease('v2.0.0', [webview]);
      hostile.assets.push(
        { name: native, size: 1, browser_download_url: `https://evil.synthetic/${native}`, digest: null },
        { name: installer, size: 1, browser_download_url: `https://github.com/other-org/other/releases/download/v2.0.0/${installer}`, digest: null },
      );
      const { fetchImpl } = fakeFetch({ [githubApi]: () => fakeResponse(200, 'application/json', hostile) });
      const release = await site.resolveRelease({ fetchImpl, origin: MIRROR, repo: SYNTHETIC_REPO });
      assert.equal(release.assets['android-native'].state, 'missing', 'a download on another host is ignored');
      assert.equal(release.assets['win-x64'].state, 'missing', 'a download from another repository is ignored');
      assert.equal(release.assets['android-webview'].state, 'github');
      assert.equal(site.parseGithubRelease({ ...hostile, tag_name: '<script>alert(1)</script>' }, SYNTHETIC_REPO), null);
      assert.equal(site.parseGithubRelease({ ...hostile, prerelease: true }, SYNTHETIC_REPO), null);
    }

    assert.deepEqual(site.parseSha256Sums('<!doctype html>'), {});
    assert.deepEqual(site.parseSha256Sums(`${fresh[native]} *${native}\r\nnot a checksum line\n`), { [native]: fresh[native] });
    assert.equal(site.parseDesktopManifest({ version: 'latest' }), null);
    assert.deepEqual(site.parseDesktopManifest({ version: '2.0.0', packages: { 'win-x64': { filename: '../evil.exe' } } }), { version: '2.0.0', win: null });
    assert.equal(site.parseRepo(STAGE_REPO), '', 'the unconfigured repository default never triggers a release lookup');
    assert.equal(site.parseRepo(REPO_PLACEHOLDER), '');
    assert.equal(site.parseRepo(SYNTHETIC_REPO), SYNTHETIC_REPO);
  });

  test('platform and locale choices follow the device without redirecting', () => {
    assert.equal(site.detectPlatform('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'), 'windows');
    assert.equal(site.detectPlatform('Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Mobile'), 'android');
    assert.equal(site.detectPlatform('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15'), 'other');
    assert.equal(site.detectPlatform('Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X)'), 'other');
    assert.equal(site.detectPlatform(''), 'other');
    for (const page of pages.filter((item) => item.base === '/download/')) {
      assert.deepEqual(page.tags.filter((tag) => has(tag, 'data-tab')).map((tag) => tag.attrs['data-tab']), ['windows', 'android', 'other']);
      assert.ok(page.tags.some((tag) => has(tag, 'data-platform-tabs')));
    }

    assert.equal(site.localeSuggestion('zh', ['en-US', 'zh-CN'], null), 'en');
    assert.equal(site.localeSuggestion('zh', ['ja-JP'], null), 'en');
    assert.equal(site.localeSuggestion('zh', ['zh-TW'], null), '');
    assert.equal(site.localeSuggestion('en', ['zh-CN'], null), 'zh');
    assert.equal(site.localeSuggestion('zh', ['en-US'], 'zh'), '', 'an explicit choice is never second-guessed');
    assert.equal(site.localeSuggestion('zh', [], null), '');
    assert.equal(site.localizedPath('/download/', 'en'), '/en/download/');
    assert.equal(site.localizedPath('/en/download/index.html', 'zh'), '/download/');
    assert.equal(site.localizedPath('/en/', 'zh'), '/');
    assert.equal(site.localizedPath('/', 'en'), '/en/');
    assert.doesNotMatch(siteSource, /location\.(replace|assign)\([^)]*locale/i, 'a language suggestion must not redirect');
  });

  test('the home demo follows the lease rules: no machine starts without a task', () => {
    const { STAGE_FLOW, STAGE_STEPS, stageNext } = site;
    for (const step of STAGE_STEPS) {
      for (const action of ['auto', 'allow', 'deny', 'skip', 'anything-else']) {
        const next = stageNext(step, action);
        if (['none', 'stopped', 'deleted'].includes(STAGE_FLOW[step].vm)) {
          assert.equal(next, step, `${step} must not move on ${action}`);
        }
        assert.ok(STAGE_STEPS.includes(next));
      }
      assert.equal(stageNext(step, 'reset'), 'start');
    }
    const story = [
      ['send', 'provisioning'],
      ['auto', 'running'],
      ['auto', 'grant'],
      ['allow', 'idle'],
      ['skip', 'stopped'],
      ['send', 'waking'],
      ['auto', 'running2'],
      ['auto', 'idle2'],
      ['skip', 'deleted'],
      ['send', 'deleted'],
    ];
    let step = 'start';
    for (const [action, expected] of story) {
      step = stageNext(step, action);
      assert.equal(step, expected, `after ${action}`);
    }
    assert.equal(STAGE_FLOW.start.vm, 'none', 'signing up and browsing start with no machine');
    assert.equal(stageNext('grant', 'deny'), 'idle');

    const machineStates = sortedUnique(Object.values(STAGE_FLOW).map((flow) => flow.vm));
    for (const page of pages.filter((item) => item.base === '/')) {
      const values = (attribute) => page.tags.filter((tag) => has(tag, attribute)).map((tag) => tag.attrs[attribute]);
      assert.deepEqual([...values('data-stage-note')].sort(), [...STAGE_STEPS].sort(), `${page.urlPath}: one note per step`);
      assert.deepEqual(sortedUnique(values('data-stage-on')), [...STAGE_STEPS].sort(), `${page.urlPath}: every step adds to the session`);
      assert.deepEqual(sortedUnique(values('data-vm-state')), machineStates, `${page.urlPath}: machine states`);
      const visibleNotes = page.tags.filter((tag) => has(tag, 'data-stage-note') && !has(tag, 'hidden'));
      assert.deepEqual(visibleNotes.map((tag) => tag.attrs['data-stage-note']), ['deleted'], `${page.urlPath}: without scripting the finished story is shown`);
      const chip = page.tags.find((tag) => has(tag, 'data-stage-chip'));
      for (const key of ['start', 'starting', 'running', 'grant', 'settled', 'settled-deny']) assert.ok(chip.attrs[`data-label-${key}`], `${page.urlPath}: chip label ${key}`);
      const skip = page.tags.find((tag) => has(tag, 'data-stage-skip'));
      assert.ok(skip.attrs['data-label-idle'] && skip.attrs['data-label-idle2'] && has(skip, 'hidden'));
      const input = page.tags.find((tag) => has(tag, 'data-stage-input'));
      assert.ok(input.attrs['data-sample-start'] && input.attrs['data-sample-stopped']);
      assert.deepEqual(sortedUnique(values('data-stage-grant')), ['allow', 'deny']);
      assert.equal(page.tags.find((tag) => has(tag, 'data-stage-log')).attrs['aria-live'], 'off', 'autoplay must not be announced');
    }
  });

  test('the staged site is served like the production host', async () => {
    const hostedFiles = buildSite({ hostedAppUrl: '/console/', mirror: true });
    const server = createSiteServer(hostedFiles, { consolePath: '/console/' });
    const origin = await listen(server);
    try {
      const localAssets = new Set();
      for (const page of loadPages(hostedFiles)) {
        const response = await fetch(origin + page.urlPath);
        const body = await response.text();
        assert.equal(response.status, 200, page.urlPath);
        assert.match(response.headers.get('content-type'), /^text\/html/);
        assert.ok(body.includes('<h1') && body.includes('content="/console/"') && !body.includes('__AGENTHUB_'), `${page.urlPath} must be fully staged`);
        for (const link of linkTargets(page)) {
          if (link.value.startsWith('/') && !link.value.startsWith('//')) localAssets.add(splitInternal(link.value).pathname);
        }
      }
      for (const asset of [...localAssets, '/site-release.json', '/robots.txt', '/sitemap.xml', '/favicon.svg']) {
        const response = await fetch(origin + asset, { method: 'HEAD' });
        const file = resolveFile(hostedFiles, asset);
        assert.ok(file, `${asset} must be a real file`);
        assert.equal(response.status, 200, asset);
        assert.equal(response.headers.get('content-type'), mimeOf(file), `${asset} content type`);
        assert.ok(Number(response.headers.get('content-length')) > 0, `${asset} must not be empty`);
      }
      assert.equal((await (await fetch(`${origin}/site-release.json`)).json()).hosted_app_url, '/console/');

      const target = site.resolveAppUrl('/console/', `${origin}/app/?mode=register`);
      for (const mode of site.ENTRY_MODES) {
        const destination = site.buildEntryUrl(target, mode);
        assert.equal(destination, `${origin}/console/?mode=${mode}`);
        assert.ok((await (await fetch(destination)).text()).includes(`data-console-mode="${mode}"`), `${mode} reaches the hosted app with its mode`);
      }

      const release = await site.resolveRelease({ fetchImpl: fetch, origin, repo: STAGE_REPO });
      assert.equal(release.version, '9.9.9');
      assert.equal(release.source, 'mirror');
      assert.equal(release.assets['android-native'].state, 'mirror');
      assert.equal(release.assets['android-webview'].state, 'mirror');
      assert.equal(release.assets['win-x64'].url, '/downloads/desktop/AgentHub-9.9.9-x64.exe');
      assert.equal(release.assets['win-x64'].sha256, sha256(hostedFiles.get('/downloads/desktop/AgentHub-9.9.9-x64.exe')));
      assert.equal(release.assets.sha256sums.state, 'mirror');
    } finally {
      await close(server);
    }

    const plainServer = createSiteServer(files);
    const plainOrigin = await listen(plainServer);
    try {
      const missing = await fetch(`${plainOrigin}/downloads/agenthub-native-android-release.apk`, { method: 'HEAD' });
      assert.equal(missing.status, 200, 'the static host answers unknown paths with its home page');
      assert.match(missing.headers.get('content-type'), /^text\/html/);
      const release = await site.resolveRelease({ fetchImpl: fetch, origin: plainOrigin, repo: STAGE_REPO });
      assert.equal(release.source, 'none');
      for (const key of Object.keys(release.assets)) assert.equal(release.assets[key].state, 'unknown', `${key} must not be offered from a host without the file`);
    } finally {
      await close(plainServer);
    }
  });

  test('the deploy script renders and hashes every website file', () => {
    const deploy = readFileSync(path.join(repoRoot, 'scripts', 'deploy-website.sh'), 'utf8');
    const renderer = deploy.match(/<<'AGENTHUB_WEBSITE_BUILD'\r?\n([\s\S]*?)\r?\nAGENTHUB_WEBSITE_BUILD/);
    assert.ok(renderer, 'release renderer must be available');
    const tmp = mkdtempSync(path.join(tmpdir(), 'agenthub-site-'));
    try {
      const target = path.join(tmp, 'site');
      const proc = spawnSync(process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3'),
        ['-', repoRoot, target, 'test', SYNTHETIC_REPO, SYNTHETIC_HOSTED_ORIGIN, path.join(tmp, 'downloads'), '0', 'test'],
        { input: renderer[1], encoding: 'utf8', env: { ...process.env, PYTHONUTF8: '1' } });
      assert.equal(proc.status, 0, proc.stderr || String(proc.error));
      const manifest = JSON.parse(readFileSync(path.join(target, 'site-release.json'), 'utf8'));
      const expected = JSON.parse(buildSite({ hostedAppUrl: SYNTHETIC_HOSTED_ORIGIN }).get('/site-release.json'));
      assert.equal(manifest.schema, expected.schema);
      assert.equal(manifest.github_repo, SYNTHETIC_REPO);
      assert.equal(manifest.hosted_app_url, SYNTHETIC_HOSTED_ORIGIN);
      assert.deepEqual(manifest.entry, expected.entry);
      assert.deepEqual(manifest.locales, expected.locales);
      const hashes = new Map(manifest.files.map((entry) => [entry.path, entry.sha256]));
      for (const relative of walk(websiteRoot)) {
        const body = readFileSync(path.join(target, relative));
        assert.equal(hashes.get(relative), createHash('sha256').update(body).digest('hex'), relative);
        if (relative.endsWith('.html')) assert.ok(body.includes(SYNTHETIC_HOSTED_ORIGIN), relative);
      }
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
}

if (flag('--help') || flag('-h')) {
  console.log(readFileSync(fileURLToPath(import.meta.url), 'utf8').split('*/')[0].replace(/^#!.*\n\/\*\n?/, '').replace(/^ \* ?/gm, ''));
} else if (flag('--serve')) {
  await servePreview();
} else {
  await registerChecks();
}
