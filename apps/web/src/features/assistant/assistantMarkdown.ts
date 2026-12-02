import DOMPurify from 'dompurify';
import { marked } from 'marked';

const MAX_ASSISTANT_MD_CACHE = 128;
const MAX_ASSISTANT_MD_INPUT = 200_000;
const assistantMarkdownCache = new Map<string, string>();

const ASSISTANT_PURIFY_CONFIG = {
  ALLOWED_TAGS: ['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'ul', 'ol', 'li', 'pre', 'code', 'strong', 'em', 'del', 'a', 'br', 'hr', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'img', 'sup', 'sub'],
  ALLOWED_ATTR: ['href', 'title', 'alt', 'src', 'colspan', 'rowspan', 'start'],
  ALLOW_DATA_ATTR: false,
  FORBID_TAGS: ['style', 'script', 'iframe', 'form', 'object', 'embed', 'svg', 'math', 'button', 'input', 'textarea', 'select', 'video', 'audio'],
  FORBID_ATTR: ['style', 'class', 'id', 'onerror', 'onclick', 'onload', 'onsubmit', 'srcset'],
  ALLOW_UNKNOWN_PROTOCOLS: false,
  ALLOWED_URI_REGEXP: /^(?:(?:(?:f|ht)tps?|mailto|tel|callto|sms|cid|xmpp|matrix|blob):|[^a-z]|[a-z+.\-]+(?:[^a-z+.\-:]|$))/i,
};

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

function renderAssistantMarkdownUncached(text: string): string {
  const rawHtml = (marked.parse(text) as string)
    .replace(/<iframe\b[\s\S]*?<\/iframe>/gi, '')
    .replace(/<form\b[\s\S]*?<\/form>/gi, '');
  const clean = DOMPurify.sanitize(rawHtml, ASSISTANT_PURIFY_CONFIG);
  if (!clean.includes('<a') && !clean.includes('<img')) return clean;
  const template = document.createElement('template');
  template.innerHTML = clean;
  for (const link of template.content.querySelectorAll('a')) {
    const href = link.getAttribute('href') ?? '';
    const externalUrl = parseExternalHttpUrl(href);
    if (externalUrl) {
      link.setAttribute('href', externalUrl);
      link.setAttribute('target', '_blank');
      link.setAttribute('rel', 'noopener noreferrer');
    } else {
      // Source-relative files cannot be resolved without their workspace.
      // Keep their labels readable instead of navigating out of the draft.
      link.removeAttribute('href');
      link.removeAttribute('target');
      link.removeAttribute('rel');
    }
  }
  for (const img of template.content.querySelectorAll('img')) {
    const src = (img.getAttribute('src') ?? '').trim();
    const externalUrl = parseExternalHttpUrl(src);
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
    if (!isSameOriginSafeImageSrc(src)) {
      img.removeAttribute('src');
    }
  }
  return template.innerHTML;
}

// Reading material and model output share the control page, so they may not
// restyle it. Keep safe links separate from the conversation and its draft.
export function renderAssistantMarkdown(text: string): string {
  if (text.length > MAX_ASSISTANT_MD_INPUT) return renderAssistantMarkdownUncached(text);
  const hit = assistantMarkdownCache.get(text);
  if (hit !== undefined) {
    assistantMarkdownCache.delete(text);
    assistantMarkdownCache.set(text, hit);
    return hit;
  }
  const rendered = renderAssistantMarkdownUncached(text);
  if (assistantMarkdownCache.size >= MAX_ASSISTANT_MD_CACHE) {
    const oldest = assistantMarkdownCache.keys().next().value;
    if (oldest !== undefined) assistantMarkdownCache.delete(oldest);
  }
  assistantMarkdownCache.set(text, rendered);
  return rendered;
}
