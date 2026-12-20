import { afterEach, describe, expect, it } from 'vitest';
import { clearAuthMode, readAuthMode, writeAuthMode } from './authEntry';
import { oauthAuthorizationResume } from '../../externalOAuth';

afterEach(() => {
  window.history.replaceState({}, '', '/');
});

describe('website entry mode', () => {
  it.each([
    ['?mode=register', 'register'],
    ['?mode=login', 'login'],
    ['?view=island&mode=register', 'register'],
    ['', null],
    ['?mode=admin', null],
    ['?mode=', null],
    ['?Mode=register', null],
  ])('reads %s as %s', (search, mode) => {
    expect(readAuthMode(String(search))).toBe(mode);
  });

  it('keeps the requested entry in the address so a refresh returns to the same form', () => {
    window.history.replaceState({ kept: true }, '', '/');
    writeAuthMode('register');
    expect(window.location.search).toBe('?mode=register');
    expect(readAuthMode()).toBe('register');
    expect(window.history.state).toEqual({ kept: true });
    writeAuthMode('login');
    expect(window.location.search).toBe('?mode=login');
  });

  it('changes only the entry parameter and keeps deep links intact', () => {
    const authorize = '/oauth/authorize?client_id=synthetic-client&response_type=code&state=abc';
    window.history.replaceState({}, '', `/?view=island&oauth_authorize=${encodeURIComponent(authorize)}&mode=register#section`);
    clearAuthMode();
    expect(readAuthMode()).toBeNull();
    const params = new URLSearchParams(window.location.search);
    expect(params.get('view')).toBe('island');
    expect(params.get('oauth_authorize')).toBe(authorize);
    expect(window.location.hash).toBe('#section');
    expect(oauthAuthorizationResume(window.location.search, window.location.origin)).toBe(authorize);
  });

  it('leaves an address without the entry parameter untouched', () => {
    window.history.replaceState({}, '', '/?signed_out=1&server_revoke=failed');
    clearAuthMode();
    expect(window.location.search).toBe('?signed_out=1&server_revoke=failed');
  });
});
