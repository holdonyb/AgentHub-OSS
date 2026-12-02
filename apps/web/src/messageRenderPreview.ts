import DOMPurify from 'dompurify';
import { marked } from 'marked';

export type MessageRenderKind = 'plain' | 'markdown' | 'html';

const HTML_TAG_PATTERN =
  /<(html|body|main|article|section|div|span|p|table|thead|tbody|tr|td|th|ul|ol|li|blockquote|pre|code|h[1-6])(\s|>)/i;
const MARKDOWN_PATTERN = /(^|\n)\s{0,3}(#{1,6}\s|\-\s|\*\s|\d+\.\s|```|\|.+\|)/m;
const BLOCKED_STYLE_PROPERTIES = new Set([
  'position',
  'z-index',
  'inset',
  'top',
  'right',
  'bottom',
  'left',
]);

const MARKDOWN_ALLOWED_TAGS = [
  'p',
  'h1',
  'h2',
  'h3',
  'h4',
  'h5',
  'h6',
  'blockquote',
  'ul',
  'ol',
  'li',
  'pre',
  'code',
  'strong',
  'em',
  'del',
  'a',
  'br',
  'hr',
  'table',
  'thead',
  'tbody',
  'tfoot',
  'tr',
  'th',
  'td',
  'img',
  'sup',
  'sub',
];

const INLINE_MARKDOWN_ALLOWED_TAGS = MARKDOWN_ALLOWED_TAGS.filter((tag) => tag !== 'img');

const MARKDOWN_ALLOWED_ATTR = ['href', 'title', 'alt', 'src', 'colspan', 'rowspan', 'start'];

const MARKDOWN_FORBID_TAGS = [
  'style',
  'script',
  'iframe',
  'form',
  'object',
  'embed',
  'svg',
  'math',
  'button',
  'input',
  'textarea',
  'select',
  'video',
  'audio',
];

const INLINE_MARKDOWN_FORBID_TAGS = [...MARKDOWN_FORBID_TAGS, 'img'];

const MARKDOWN_FORBID_ATTR = [
  'style',
  'class',
  'id',
  'onerror',
  'onclick',
  'onload',
  'onsubmit',
  'srcset',
];

const MARKDOWN_ALLOWED_URI_REGEXP =
  /^(?:(?:(?:f|ht)tps?|mailto|tel|callto|sms|cid|xmpp|matrix|blob):|[^a-z]|[a-z+.\-]+(?:[^a-z+.\-:]|$))/i;

const STATIC_SRCDOC_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src 'none'; connect-src 'none'; form-action 'none';";

const RUNTIME_SRCDOC_CSP =
  "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:; font-src data:; connect-src 'none'; form-action 'none';";

export function detectMessageRenderKind(text?: string | null): MessageRenderKind {
  const value = String(text ?? '').trim();
  if (!value) return 'plain';
  if (HTML_TAG_PATTERN.test(value) && /<\/[a-z0-9]+>/i.test(value)) return 'html';
  if (MARKDOWN_PATTERN.test(value) || /\[[^\]]+\]\([^)]+\)/.test(value)) return 'markdown';
  return 'plain';
}

function filterStyle(styleValue: string) {
  return styleValue
    .split(';')
    .map((part) => part.trim())
    .filter(Boolean)
    .filter((part) => {
      const key = part.split(':', 1)[0]?.trim().toLowerCase();
      return !BLOCKED_STYLE_PROPERTIES.has(key);
    })
    .join('; ');
}

function stripUnsafeLinks(html: string) {
  return html.replace(/\s(href|src)\s*=\s*(['"])\s*(javascript:|data:)[^'"]*\2/gi, '');
}

function stripBlockedContainers(html: string) {
  return html
    .replace(/<iframe\b[\s\S]*?<\/iframe>/gi, '')
    .replace(/<form\b[\s\S]*?<\/form>/gi, '');
}

function stripInlineEventHandlers(html: string) {
  return html.replace(/\son[a-z]+\s*=\s*(['"]).*?\1/gi, '');
}

function filterStyleAttributes(html: string) {
  return html.replace(/style="([^"]*)"/gi, (_match: string, styleValue: string) => {
    const filtered = filterStyle(styleValue);
    return filtered ? `style="${filtered}"` : '';
  });
}

function parseExternalHttpUrl(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!/^https?:\/\//i.test(trimmed)) return null;
  try {
    const url = new URL(trimmed);
    if ((url.protocol !== 'http:' && url.protocol !== 'https:') || !url.hostname) return null;
    return trimmed;
  } catch {
    return null;
  }
}

function isSameOriginSafeImageSrc(rawSrc: string): boolean {
  const trimmed = rawSrc.trim();
  if (!trimmed) return false;
  if (/^blob:/i.test(trimmed)) return true;
  return trimmed.startsWith('/api/') && !trimmed.startsWith('//');
}

function isWorkspaceFileLinkCandidate(rawHref: string): boolean {
  const trimmed = rawHref.trim();
  if (!trimmed || trimmed.startsWith('#') || trimmed.startsWith('//')) return false;
  if (/^\/(api|oauth|auth)(\/|$)/i.test(trimmed)) return false;
  const withoutQueryOrHash = trimmed.split('#', 1)[0].split('?', 1)[0].trim();
  if (!withoutQueryOrHash) return false;
  if (/^file:\/\//i.test(withoutQueryOrHash)) {
    return /(?:^|\/)[^/]+\.[A-Za-z0-9][A-Za-z0-9._-]{0,15}$/.test(withoutQueryOrHash);
  }
  if (/^[A-Za-z][A-Za-z0-9+.-]*:/i.test(withoutQueryOrHash) && !/^[A-Za-z]:[\\/]/.test(withoutQueryOrHash)) {
    return false;
  }
  const normalized = withoutQueryOrHash.replace(/\\/g, '/');
  return /(?:^|\/)[^/]+\.[A-Za-z0-9][A-Za-z0-9._-]{0,15}$/.test(normalized);
}

function postProcessSanitizedMarkdown(cleanHtml: string, allowWorkspaceLinks: boolean): string {
  if (!cleanHtml.includes('<a') && !cleanHtml.includes('<img')) return cleanHtml;
  const template = document.createElement('template');
  template.innerHTML = cleanHtml;

  for (const link of template.content.querySelectorAll('a')) {
    const rawHref = link.getAttribute('href') ?? '';
    const externalUrl = parseExternalHttpUrl(rawHref);
    if (externalUrl) {
      link.setAttribute('href', externalUrl);
      link.setAttribute('target', '_blank');
      link.setAttribute('rel', 'noopener noreferrer');
      continue;
    }
    link.removeAttribute('href');
    link.removeAttribute('target');
    link.removeAttribute('rel');
    if (allowWorkspaceLinks && isWorkspaceFileLinkCandidate(rawHref)) {
      link.setAttribute('data-workspace-path', rawHref.trim());
      link.setAttribute('role', 'link');
    }
  }

  for (const img of template.content.querySelectorAll('img')) {
    const rawSrc = (img.getAttribute('src') ?? '').trim();
    const externalUrl = parseExternalHttpUrl(rawSrc);
    if (externalUrl) {
      const replacement = document.createElement('a');
      replacement.setAttribute('href', externalUrl);
      replacement.setAttribute('target', '_blank');
      replacement.setAttribute('rel', 'noopener noreferrer');
      const alt = (img.getAttribute('alt') ?? '').trim();
      replacement.textContent = alt || externalUrl;
      img.replaceWith(replacement);
      continue;
    }
    if (!isSameOriginSafeImageSrc(rawSrc)) {
      img.removeAttribute('src');
    }
  }

  return template.innerHTML;
}

const MAX_CACHE_ENTRIES = 256;
const MAX_CACHE_INPUT_LENGTH = 200_000;
const markdownPreviewCache = new Map<string, string>();
const inlineMarkdownCache = new Map<string, string>();
const htmlPreviewCache = new Map<string, string>();

function cachedLru(cache: Map<string, string>, maxSize: number, key: string, compute: () => string): string {
  if (key.length > MAX_CACHE_INPUT_LENGTH) return compute();
  const hit = cache.get(key);
  if (hit !== undefined) {
    cache.delete(key);
    cache.set(key, hit);
    return hit;
  }
  const value = compute();
  if (cache.size >= maxSize) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) cache.delete(oldest);
  }
  cache.set(key, value);
  return value;
}

export function sanitizeHtmlPreview(html: string) {
  return cachedLru(htmlPreviewCache, MAX_CACHE_ENTRIES, html, () => {
    const preStripped = stripBlockedContainers(html);
    const sanitized = DOMPurify.sanitize(preStripped, {
      FORBID_TAGS: ['script', 'iframe', 'form'],
      FORBID_ATTR: ['onerror', 'onclick', 'onload', 'onsubmit', 'srcset'],
      ALLOW_UNKNOWN_PROTOCOLS: false,
    });
    const strippedLinks = stripUnsafeLinks(stripBlockedContainers(sanitized));
    return filterStyleAttributes(strippedLinks);
  });
}

export function sanitizeRunnableHtml(html: string) {
  const stripped = stripBlockedContainers(stripUnsafeLinks(stripInlineEventHandlers(html)));
  return filterStyleAttributes(stripped);
}

function normalizeCjkStrongEmphasis(markdown: string): string {
  if (!markdown.includes('**')) return markdown;
  // Preserve fenced and inline code spans untouched while fixing CommonMark CJK
  // punctuation flanking edge cases such as `**...。**到` or `是**“...”**`.
  return markdown
    .split(/(```[\s\S]*?```|`[^`\n]+`)/g)
    .map((segment, index) => {
      if (index % 2 === 1) return segment;
      return segment.replace(/\*\*(?!\s)([^*\n<>`[\]]+?)(?<!\s)\*\*/g, (full, inner: string) =>
        /[\u3000-\u303f\uff00-\uffef“”‘’—…]/.test(inner) ? `<strong>${inner}</strong>` : full,
      );
    })
    .join('');
}

export function renderMarkdownPreview(text: string) {
  return cachedLru(markdownPreviewCache, MAX_CACHE_ENTRIES, text, () => {
    const rawHtml = stripBlockedContainers(marked.parse(normalizeCjkStrongEmphasis(text)) as string);
    const clean = DOMPurify.sanitize(rawHtml, {
      ALLOWED_TAGS: MARKDOWN_ALLOWED_TAGS,
      ALLOWED_ATTR: MARKDOWN_ALLOWED_ATTR,
      ALLOW_DATA_ATTR: false,
      FORBID_TAGS: MARKDOWN_FORBID_TAGS,
      FORBID_ATTR: MARKDOWN_FORBID_ATTR,
      ALLOW_UNKNOWN_PROTOCOLS: false,
      ALLOWED_URI_REGEXP: MARKDOWN_ALLOWED_URI_REGEXP,
    });
    return postProcessSanitizedMarkdown(clean, true);
  });
}

export function renderInlineMarkdown(text: string) {
  return cachedLru(inlineMarkdownCache, MAX_CACHE_ENTRIES, text, () => {
    const rawHtml = stripBlockedContainers(marked.parse(normalizeCjkStrongEmphasis(text)) as string);
    const clean = DOMPurify.sanitize(rawHtml, {
      ALLOWED_TAGS: INLINE_MARKDOWN_ALLOWED_TAGS,
      ALLOWED_ATTR: MARKDOWN_ALLOWED_ATTR,
      ALLOW_DATA_ATTR: false,
      FORBID_TAGS: INLINE_MARKDOWN_FORBID_TAGS,
      FORBID_ATTR: MARKDOWN_FORBID_ATTR,
      ALLOW_UNKNOWN_PROTOCOLS: false,
      ALLOWED_URI_REGEXP: MARKDOWN_ALLOWED_URI_REGEXP,
    });
    return postProcessSanitizedMarkdown(clean, true);
  });
}

export function buildSandboxedSrcDoc(html: string, options?: { allowScripts?: boolean }) {
  const allowScripts = options?.allowScripts ?? false;
  const csp = allowScripts ? RUNTIME_SRCDOC_CSP : STATIC_SRCDOC_CSP;
  return [
    '<!doctype html>',
    '<html><head><meta charset="utf-8" />',
    `<meta http-equiv="Content-Security-Policy" content="${csp}" />`,
    '<meta name="viewport" content="width=device-width, initial-scale=1" />',
    `<style>body{font-family:Inter,system-ui,sans-serif;padding:16px;line-height:1.6;word-break:break-word;}pre{white-space:pre-wrap;}table{border-collapse:collapse;max-width:100%;}td,th{border:1px solid #d7dce5;padding:6px 8px;}${
      allowScripts ? '' : 'img,video,audio{display:none !important;}'
    }</style>`,
    '</head><body>',
    html,
    '</body></html>',
  ].join('');
}
