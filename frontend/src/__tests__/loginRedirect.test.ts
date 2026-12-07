import {
  LOGIN_REDIRECT_KEY,
  consumeLoginRedirect,
  loginRedirectUrl,
  rememberLoginRedirect,
  safeLoginRedirect
} from '@/lib/loginRedirect';
import { beforeEach, describe, expect, it } from 'vitest';

beforeEach(() => {
  sessionStorage.clear();
});

describe('safeLoginRedirect', () => {
  it.each([
    ['/prompt/abc?version=1', '/prompt/abc?version=1'],
    ['/skill/abc', '/skill/abc'],
    ['/', '/']
  ])('accepts same-origin path %p', (value, expected) => {
    expect(safeLoginRedirect(value)).toBe(expected);
  });

  it.each([
    '//evil.example',
    'https://evil.example',
    'javascript:alert(1)',
    '',
    null
  ])('rejects %p', (value) => {
    expect(safeLoginRedirect(value)).toBeNull();
  });
});

describe('rememberLoginRedirect', () => {
  it('round-trips a share path through sessionStorage', () => {
    expect(rememberLoginRedirect('/prompt/abc?x=1')).toBe('/prompt/abc?x=1');
    expect(sessionStorage.getItem(LOGIN_REDIRECT_KEY)).toBe('/prompt/abc?x=1');
    expect(consumeLoginRedirect()).toBe('/prompt/abc?x=1');
    expect(sessionStorage.getItem(LOGIN_REDIRECT_KEY)).toBeNull();
  });

  it('clears a stale target when no valid redirect is supplied', () => {
    rememberLoginRedirect('/prompt/abc');
    expect(rememberLoginRedirect(null)).toBe('/');
    expect(sessionStorage.getItem(LOGIN_REDIRECT_KEY)).toBeNull();
  });

  it('falls back to the default route after consumption', () => {
    rememberLoginRedirect('/prompt/abc');
    consumeLoginRedirect();
    expect(consumeLoginRedirect()).toBe('/');
  });
});

describe('loginRedirectUrl', () => {
  it('encodes the current page into the login query', () => {
    expect(loginRedirectUrl('/prompt/abc', '?version=1', '')).toBe(
      '/login?redirect=%2Fprompt%2Fabc%3Fversion%3D1'
    );
  });

  it('honours a router basename without doubling the slash', () => {
    expect(loginRedirectUrl('/app/prompt/abc', '', '/app/')).toBe(
      '/app/login?redirect=%2Fapp%2Fprompt%2Fabc'
    );
  });
});
