import DOMPurify from 'dompurify';
import { renderMarkdownPreview } from '../../messageRenderPreview';

// Reading material and model output share the control page, so they may not
// restyle it. Keep safe links separate from the conversation and its draft.
export function renderAssistantMarkdown(text: string): string {
  const clean = DOMPurify.sanitize(renderMarkdownPreview(text), {
    ALLOWED_TAGS: ['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'ul', 'ol', 'li', 'pre', 'code', 'strong', 'em', 'del', 'a', 'br', 'hr', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'img', 'sup', 'sub'],
    ALLOWED_ATTR: ['href', 'title', 'alt', 'src', 'colspan', 'rowspan', 'start'],
    FORBID_TAGS: ['style', 'script', 'iframe', 'form'],
    FORBID_ATTR: ['style'],
  });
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
      link.removeAttribute('href'); link.removeAttribute('target');
    }
  }
  return template.innerHTML;
}
