import DOMPurify from 'dompurify';
import { marked } from 'marked';

const MAX_ASSISTANT_MD_CACHE = 128;
const MAX_ASSISTANT_MD_INPUT = 200_000;
const assistantMarkdownCache = new Map<string, string>();

const ASSISTANT_PURIFY_CONFIG = {
  ALLOWED_TAGS: ['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'ul', 'ol', 'li', 'pre', 'code', 'strong', 'em', 'del', 'a', 'br', 'hr', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'img', 'sup', 'sub'],
  ALLOWED_ATTR: ['href', 'title', 'alt', 'src', 'colspan', 'rowspan', 'start'],
  FORBID_TAGS: ['style', 'script', 'iframe', 'form'],
  FORBID_ATTR: ['style', 'onerror', 'onclick', 'onload', 'onsubmit', 'srcset'],
  ALLOW_UNKNOWN_PROTOCOLS: false,
};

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
    try {
      const url = new URL(href);
      if (!['https:', 'http:'].includes(url.protocol)) throw new Error('Unsupported link');
      link.setAttribute('target', '_blank');
      link.setAttribute('rel', 'noopener noreferrer');
    } catch {
      // Source-relative files cannot be resolved without their workspace.
      // Keep their labels readable instead of navigating out of the draft.
      link.removeAttribute('href');
      link.removeAttribute('target');
    }
  }
  for (const img of template.content.querySelectorAll('img')) {
    const src = (img.getAttribute('src') ?? '').trim();
    if (/^(javascript:|data:)/i.test(src)) {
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
