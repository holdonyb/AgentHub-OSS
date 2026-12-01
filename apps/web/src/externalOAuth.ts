/** Resume only AgentHub's own authorization page after cookie sign-in. */
export function oauthAuthorizationResume(search: string, origin: string): string | null {
  const values = new URLSearchParams(search).getAll('oauth_authorize');
  if (values.length !== 1 || !values[0].startsWith('/oauth/authorize?') || values[0].length > 8250) return null;
  try {
    const target = new URL(values[0], origin);
    if (target.origin !== origin || target.pathname !== '/oauth/authorize' || target.hash || target.username || target.password) return null;
    const allowed = new Set(['client_id', 'response_type', 'redirect_uri', 'state', 'scope', 'resource', 'code_challenge', 'code_challenge_method']);
    if ([...target.searchParams.keys()].some((key) => !allowed.has(key) || target.searchParams.getAll(key).length !== 1)) return null;
    return `${target.pathname}${target.search}`;
  } catch { return null; }
}
