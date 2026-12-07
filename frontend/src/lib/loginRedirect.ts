import getRouterBasename from '@/lib/router';

export const LOGIN_REDIRECT_KEY = 'chainlit_login_redirect';

/** Accept only same-origin, root-relative paths. */
export function safeLoginRedirect(
  value: string | null | undefined
): string | null {
  if (!value || !value.startsWith('/') || value.startsWith('//')) {
    return null;
  }
  return value;
}

/**
 * Persist the path the user was trying to reach before login. OAuth leaves the
 * SPA, so the target must survive the provider round-trip in sessionStorage.
 */
export function rememberLoginRedirect(
  value: string | null | undefined
): string {
  const target = safeLoginRedirect(value);
  try {
    if (target) {
      sessionStorage.setItem(LOGIN_REDIRECT_KEY, target);
    } else {
      sessionStorage.removeItem(LOGIN_REDIRECT_KEY);
    }
  } catch {
    // Storage can be unavailable (private mode, disabled cookies); login still
    // works, it just returns to the default route.
  }
  return target ?? '/';
}

export function consumeLoginRedirect(): string {
  let target: string | null;
  try {
    target = safeLoginRedirect(sessionStorage.getItem(LOGIN_REDIRECT_KEY));
    sessionStorage.removeItem(LOGIN_REDIRECT_KEY);
  } catch {
    target = null;
  }
  return target ?? '/';
}

/** Build the login URL that carries the current page as the return target. */
export function loginRedirectUrl(
  pathname: string,
  search = '',
  basename = getRouterBasename()
): string {
  const login = `${basename.replace(/\/$/, '')}/login`;
  const target = `${pathname}${search}`;
  return `${login}?redirect=${encodeURIComponent(target)}`;
}
