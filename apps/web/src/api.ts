import { createAgentHubClient, type RequestOptions } from '@agenthub/client-core';

const client = createAgentHubClient();

export function apiGet<T>(url: string, options?: RequestOptions): Promise<T> {
  return client.get<T>(url, options);
}

export function apiPost<T>(url: string, body: unknown, csrfToken?: string, options?: RequestOptions): Promise<T> {
  return client.post<T>(url, body, { ...options, csrfToken: csrfToken ?? options?.csrfToken });
}

export function apiPatch<T>(url: string, body: unknown, csrfToken?: string, options?: RequestOptions): Promise<T> {
  return client.patch<T>(url, body, { ...options, csrfToken: csrfToken ?? options?.csrfToken });
}

export function apiPutRaw<T>(url: string, body: BodyInit, contentType: string, csrfToken?: string): Promise<T> {
  return client.putRaw<T>(url, body, {
    csrfToken,
    headers: { 'Content-Type': contentType || 'application/octet-stream' },
  });
}
