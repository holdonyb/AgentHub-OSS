import { describe, expect, it, vi } from 'vitest';
import { probeAgentHubServer, resolveHealthUrl } from './serverConnection.js';

describe('AgentHub Tauri desktop server connection', () => {
  it('probes the control-plane health endpoint at the configured origin', () => {
    expect(resolveHealthUrl('https://agenthub.example.com/console')).toBe(
      'https://agenthub.example.com/healthz',
    );
    expect(resolveHealthUrl('http://100.99.254.119:8019')).toBe(
      'http://100.99.254.119:8019/healthz',
    );
  });

  it('accepts a healthy 2xx AgentHub response with redirect=error', async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));

    await expect(probeAgentHubServer('https://agenthub.example.com', fetchImpl)).resolves.toEqual({
      ok: true,
    });
    expect(fetchImpl).toHaveBeenCalledWith(
      'https://agenthub.example.com/healthz',
      expect.objectContaining({ method: 'GET', redirect: 'error' }),
    );
  });

  it('rejects unhealthy, redirected, or unreachable servers', async () => {
    const unhealthy = vi.fn(async () => new Response('unavailable', { status: 503 }));
    const redirected = vi.fn(async () => {
      const res = new Response('ok', { status: 200 });
      Object.defineProperty(res, 'redirected', { value: true });
      return res;
    });
    const unreachable = vi.fn(async () => {
      throw new Error('connect ECONNREFUSED');
    });

    await expect(probeAgentHubServer('https://agenthub.example.com', unhealthy)).resolves.toEqual({
      ok: false,
      error: '服务器健康检查失败（HTTP 503）',
    });
    await expect(probeAgentHubServer('https://agenthub.example.com', redirected)).resolves.toEqual({
      ok: false,
      error: '服务器健康检查拒绝重定向响应',
    });
    await expect(probeAgentHubServer('https://agenthub.example.com', unreachable)).resolves.toEqual({
      ok: false,
      error: '无法连接服务器，请检查地址、网络和 HTTPS 证书',
    });
  });
});
