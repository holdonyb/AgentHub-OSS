import { describe, expect, it } from 'vitest';
import { oauthAuthorizationResume } from './externalOAuth';

describe('OAuth authorization continuation', () => {
  it('preserves a same-origin authorization request after cookie sign-in', () => {
    const target = '/oauth/authorize?client_id=client-1&response_type=code&redirect_uri=https%3A%2F%2Fclient.test%2Fcallback&state=opaque&code_challenge=challenge&code_challenge_method=S256';
    expect(oauthAuthorizationResume(`?oauth_authorize=${encodeURIComponent(target)}`, 'https://agenthub.test')).toBe(target);
  });
  it.each(['https://evil.test/oauth/authorize?client_id=x', '//evil.test/oauth/authorize?client_id=x',
    '/oauth/token?client_id=x', '/oauth/authorize?client_id=x#fragment',
    '/oauth/authorize?client_id=x&client_id=y', '/oauth/authorize?client_id=x&next=https://evil.test',
    '/oauth/authorize/../token?client_id=x'])('rejects unsafe or ambiguous continuation %s', (target) => {
    expect(oauthAuthorizationResume(`?oauth_authorize=${encodeURIComponent(target)}`, 'https://agenthub.test')).toBeNull();
  });
  it('rejects duplicate continuation keys and does not redirect ordinary visits', () => {
    expect(oauthAuthorizationResume('?oauth_authorize=x&oauth_authorize=y', 'https://agenthub.test')).toBeNull();
    expect(oauthAuthorizationResume('', 'https://agenthub.test')).toBeNull();
  });
});
