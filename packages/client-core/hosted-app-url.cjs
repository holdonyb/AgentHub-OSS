'use strict';

const HOSTED_APP_URL_ENV = 'AGENTHUB_HOSTED_APP_URL';

const HOSTED_HOSTNAME_PATTERN = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const RESERVED_HOSTED_DOMAINS = ['example.com', 'example.net', 'example.org'];
const RESERVED_HOSTED_TLDS = ['example', 'invalid', 'test', 'localhost', 'local', 'internal'];

const HOSTED_APP_URL_REJECTIONS = {
  empty: 'is empty',
  invalid_url: 'is not a valid absolute https:// URL',
  https_required: 'must use https://',
  origin_only: 'must be a bare origin without credentials, path, query, or fragment',
  public_hostname_required: 'must use a public DNS hostname, not an IP literal or single-label host',
  reserved_domain: 'must not use a reserved example, test, or local-only domain',
};

function isReservedHostedHostname(hostname) {
  const tld = hostname.slice(hostname.lastIndexOf('.') + 1);
  if (RESERVED_HOSTED_TLDS.includes(tld)) return true;
  return RESERVED_HOSTED_DOMAINS.some((domain) => hostname === domain || hostname.endsWith(`.${domain}`));
}

function inspectHostedAppUrl(value) {
  const raw = typeof value === 'string' ? value.trim() : '';
  if (!raw) return { ok: false, reason: 'empty' };
  let url;
  try {
    url = new URL(raw);
  } catch {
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
  if (!HOSTED_HOSTNAME_PATTERN.test(hostname)) return { ok: false, reason: 'public_hostname_required' };
  if (isReservedHostedHostname(hostname)) return { ok: false, reason: 'reserved_domain' };
  return { ok: true, url: `https://${hostname}${url.port ? `:${url.port}` : ''}` };
}

function normalizeHostedAppUrl(value) {
  const result = inspectHostedAppUrl(value);
  return result.ok ? result.url : null;
}

function resolveHostedAppUrlFromEnv(env = process.env) {
  const raw = env[HOSTED_APP_URL_ENV];
  if (raw === undefined || raw === null || String(raw).trim() === '') return null;
  const result = inspectHostedAppUrl(String(raw));
  if (!result.ok) {
    throw new Error(`${HOSTED_APP_URL_ENV} ${HOSTED_APP_URL_REJECTIONS[result.reason]}.`);
  }
  return result.url;
}

module.exports = {
  HOSTED_APP_URL_ENV,
  inspectHostedAppUrl,
  normalizeHostedAppUrl,
  resolveHostedAppUrlFromEnv,
};
