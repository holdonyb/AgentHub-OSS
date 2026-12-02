// @vitest-environment jsdom

import { describe, expect, it } from 'vitest';

import {
  buildSandboxedSrcDoc,
  detectMessageRenderKind,
  renderInlineMarkdown,
  renderMarkdownPreview,
  sanitizeHtmlPreview,
  sanitizeRunnableHtml,
} from './messageRenderPreview';

describe('messageRenderPreview helpers', () => {
  it('keeps inline markdown readable without allowing message CSS or interactive controls into the console', () => {
    const html = renderInlineMarkdown('# Progress\n\n- Ready\n\n<style>body{display:none}</style><button>Run</button><img src="https://example.com/track"><div id="root" class="topbar" style="position:fixed">Text</div>');
    expect(html).toContain('<h1>Progress</h1>');
    expect(html).toContain('<li>Ready</li>');
    expect(html).not.toMatch(/<style|<button|<img|id=|class=|style=/);
  });

  it('decouples renderMarkdownPreview from sanitizeHtmlPreview so style, class, id, svg, math, and controls are stripped', () => {
    const html = renderMarkdownPreview(
      '# Summary\n\n<style>.app-shell{display:none}</style><div id="spoof" class="banner" style="position:fixed;color:red">Note</div><svg onload="alert(1)"></svg><math></math><button>Approve</button><input value="x" /><textarea>y</textarea><select><option>z</option></select>',
    );
    expect(html).toContain('<h1>Summary</h1>');
    expect(html).toContain('Note');
    expect(html).not.toMatch(/<style|<svg|<math|<button|<input|<textarea|<select|style=|class=|id=/i);
  });

  it('allows only absolute http/https hrefs on markdown links and prevents SPA navigation to relative or non-http schemes', () => {
    const template = document.createElement('template');
    template.innerHTML = renderMarkdownPreview(
      '[Web](https://example.com/docs) [OAuth](/oauth/authorize?client_id=evil) [Mail](mailto:ops@example.com) [Script](javascript:alert(1)) [File](./README.md)',
    );
    const links = template.content.querySelectorAll('a');
    expect(links[0].getAttribute('href')).toBe('https://example.com/docs');
    expect(links[0].getAttribute('target')).toBe('_blank');
    expect(links[0].getAttribute('rel')).toBe('noopener noreferrer');

    expect(links[1].hasAttribute('href')).toBe(false);
    expect(links[1].hasAttribute('data-workspace-path')).toBe(false);
    expect(links[2].hasAttribute('href')).toBe(false);
    expect(links[3].hasAttribute('href')).toBe(false);
    expect(links[4].hasAttribute('href')).toBe(false);
    expect(links[4].getAttribute('data-workspace-path')).toBe('./README.md');
  });

  it('replaces external http/https markdown images with clickable links while preserving same-origin /api/ and blob: images', () => {
    const template = document.createElement('template');
    template.innerHTML = renderMarkdownPreview(
      '![Diagram](https://evil.example/beacon.png?token=secret) ![Local](/api/workspaces/files/transfers/1/content) <img src="blob:https://agenthub.local/123" alt="blob" /><img src="data:image/svg+xml,boom" alt="data" />',
    );
    const images = template.content.querySelectorAll('img');
    const links = template.content.querySelectorAll('a');

    expect(links).toHaveLength(1);
    expect(links[0].getAttribute('href')).toBe('https://evil.example/beacon.png?token=secret');
    expect(links[0].getAttribute('target')).toBe('_blank');
    expect(links[0].getAttribute('rel')).toBe('noopener noreferrer');
    expect(links[0].textContent).toBe('Diagram');

    expect(images).toHaveLength(3);
    expect(images[0].getAttribute('src')).toBe('/api/workspaces/files/transfers/1/content');
    expect(images[1].getAttribute('src')).toBe('blob:https://agenthub.local/123');
    expect(images[2].hasAttribute('src')).toBe(false);
  });

  it('detects markdown content', () => {
    expect(detectMessageRenderKind('# Title\n\n- item')).toBe('markdown');
  });

  it('detects html content before markdown when structured tags are present', () => {
    expect(detectMessageRenderKind('<div><h1>Title</h1><p>Body</p></div>')).toBe('html');
  });

  it('sanitizes dangerous html while keeping style attributes', () => {
    const html =
      '<div style="color:red;position:fixed" onclick="alert(1)"><script>alert(1)</script><p>Hello</p></div>';
    const sanitized = sanitizeHtmlPreview(html);
    expect(sanitized).toContain('style=');
    expect(sanitized).not.toContain('onclick');
    expect(sanitized).not.toContain('<script');
    expect(sanitized).not.toContain('position:fixed');
  });

  it('removes iframe and form content from html preview', () => {
    const sanitized = sanitizeHtmlPreview('<iframe src="https://evil"></iframe><form action="/x"><input /></form>');
    expect(sanitized).not.toContain('<iframe');
    expect(sanitized).not.toContain('<form');
  });

  it('strips unsafe javascript links from html preview', () => {
    const sanitized = sanitizeHtmlPreview('<a href="javascript:alert(1)">bad</a><a href="https://example.com">ok</a>');
    expect(sanitized).not.toContain('javascript:alert');
    expect(sanitized).toContain('https://example.com');
  });

  it('keeps script for runnable html while still stripping forms iframes and inline handlers', () => {
    const runnable = sanitizeRunnableHtml(
      '<div onclick="alert(1)"><script>window.__ok=1</script><iframe src="x"></iframe><form></form></div>',
    );
    expect(runnable).toContain('<script>window.__ok=1</script>');
    expect(runnable).not.toContain('onclick=');
    expect(runnable).not.toContain('<iframe');
    expect(runnable).not.toContain('<form');
  });

  it('builds a sandboxable srcdoc shell with strict static CSP', () => {
    const srcDoc = buildSandboxedSrcDoc('<p>Hello</p>');
    expect(srcDoc).toContain('<!doctype html>');
    expect(srcDoc).toContain('<p>Hello</p>');
    expect(srcDoc).toContain(
      `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src 'none'; connect-src 'none'; form-action 'none';" />`,
    );
  });

  it('builds a runnable srcdoc shell with offline-only script CSP and without hiding media when scripts are allowed', () => {
    const srcDoc = buildSandboxedSrcDoc('<img src="a.png" />', { allowScripts: true });
    expect(srcDoc).not.toContain('display:none !important');
    expect(srcDoc).toContain(
      `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:; font-src data:; connect-src 'none'; form-action 'none';" />`,
    );
  });

  it('renders strong emphasis around CJK punctuation immediately followed by CJK text while preserving code spans', () => {
    const html = renderInlineMarkdown(
      '**取完行李还能赶上，我就选直达大巴，当晚住拱北。**到那边大概凌晨一点半以后，而 `**保留原样。**不加粗` 保持代码块。',
    );
    expect(html).toContain('<strong>取完行李还能赶上，我就选直达大巴，当晚住拱北。</strong>到那边大概凌晨一点半以后');
    expect(html).toContain('<code>**保留原样。**不加粗</code>');
  });
});
