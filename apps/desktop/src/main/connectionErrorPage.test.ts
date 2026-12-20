import { describe, expect, it } from 'vitest';
import { buildConnectionErrorDocument, connectionErrorDataUrl } from './connectionErrorPage';

describe('desktop connection retry page', () => {
  it('offers retry and server settings for the hosted console', () => {
    const html = buildConnectionErrorDocument({
      retryUrl: 'https://cloud.agenthub-fixture.dev/?mode=register',
      hosted: true,
    });

    expect(html).toContain('暂时无法连接 AgentHub 云端');
    expect(html).toContain('<a id="retry" href="https://cloud.agenthub-fixture.dev/?mode=register">重新连接</a>');
    expect(html).toContain('<button id="setup" type="button">服务器设置</button>');
    expect(html).toContain('desktop.openServerSetup');
  });

  it('uses self-hosted wording when the user configured their own server', () => {
    const html = buildConnectionErrorDocument({ retryUrl: 'http://100.99.254.119:8019', hosted: false });

    expect(html).toContain('暂时无法连接服务器');
    expect(html).toContain('确认服务器地址仍然可用');
    expect(html).not.toContain('AgentHub 云端');
  });

  it('escapes the retry target and never calls privileged setup APIs', () => {
    const html = buildConnectionErrorDocument({
      retryUrl: 'https://cloud.agenthub-fixture.dev/?next="><script>alert(1)</script>&x=\'1\'',
      hosted: true,
    });

    expect(html).not.toContain('<script>alert(1)</script>');
    expect(html).toContain('href="https://cloud.agenthub-fixture.dev/?next=&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;&amp;x=&#39;1&#39;"');
    expect(html).not.toContain('saveServerUrl');
    expect(html).not.toContain('clearServerUrl');
    expect(html).not.toContain('getConfig');
  });

  it('is delivered as an inline document that is not a trusted console origin', () => {
    const url = connectionErrorDataUrl({ retryUrl: 'https://cloud.agenthub-fixture.dev', hosted: true });

    expect(url.startsWith('data:text/html;charset=utf-8,')).toBe(true);
    expect(decodeURIComponent(url.slice('data:text/html;charset=utf-8,'.length))).toContain('重新连接');
  });
});
