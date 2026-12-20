export type AuthMode = 'login' | 'register';

const MODE_PARAM = 'mode';

/** Reads the entry the website asked for; anything else is a normal arrival. */
export function readAuthMode(search: string = window.location.search): AuthMode | null {
  const value = new URLSearchParams(search).get(MODE_PARAM);
  return value === 'login' || value === 'register' ? value : null;
}

function replaceModeParam(mode: AuthMode | null) {
  try {
    const url = new URL(window.location.href);
    if (mode) url.searchParams.set(MODE_PARAM, mode);
    else if (url.searchParams.has(MODE_PARAM)) url.searchParams.delete(MODE_PARAM);
    else return;
    // Only the entry parameter changes; deep links such as an authorization
    // resume or the island view keep every other part of the address.
    window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
  } catch {
    // The address bar is a convenience; the form keeps working without it.
  }
}

export function writeAuthMode(mode: AuthMode) {
  if (readAuthMode() !== mode) replaceModeParam(mode);
}

export function clearAuthMode() {
  replaceModeParam(null);
}
