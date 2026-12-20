const QUOTA_CODE = /QUOTA|BUDGET|(?:TURN|MACHINE|USAGE|LEASE|RUNTIME|SPEND|CONCURRENCY)S?_LIMIT|LIMIT_(?:REACHED|EXCEEDED)/;

/**
 * Recognises a usage-limit rejection by its error code. Assistant and Work
 * Graph codes describe a single request's shape, not the member's allowance,
 * and a rate limit is a retry-later signal rather than an exhausted quota.
 */
export function isHostedQuotaCode(code: string | null | undefined): boolean {
  if (!code || code === 'RATE_LIMITED' || code.startsWith('ASSISTANT_') || code.startsWith('WORK_GRAPH_')) return false;
  return QUOTA_CODE.test(code);
}
