import { useCallback, useEffect, useRef, useState } from 'react';

export type ResolvedTheme = 'light' | 'dark';
export type ThemePreference = ResolvedTheme | 'system';
export const THEME_STORAGE_KEY = 'agenthub.theme';

export function readThemePreference(): ThemePreference {
  try {
    const stored = localStorage.getItem(THEME_STORAGE_KEY);
    return stored === 'light' || stored === 'dark' ? stored : 'system';
  } catch {
    return 'system';
  }
}

export function resolveTheme(preference: ThemePreference, systemDark: boolean): ResolvedTheme {
  return preference === 'system' ? (systemDark ? 'dark' : 'light') : preference;
}

export function useAppearance() {
  const [preference, updatePreference] = useState<ThemePreference>(readThemePreference);
  const hasDevicePreference = useRef((() => {
    try { return ['light', 'dark', 'system'].includes(localStorage.getItem(THEME_STORAGE_KEY) ?? ''); }
    catch { return false; }
  })());
  const setPreference = useCallback((next: ThemePreference) => {
    hasDevicePreference.current = true;
    updatePreference(next);
  }, []);
  const adoptAccountTheme = useCallback((next: ResolvedTheme) => {
    if (hasDevicePreference.current) return;
    hasDevicePreference.current = true;
    updatePreference(next);
  }, []);
  const [systemDark, setSystemDark] = useState(() => window.matchMedia?.('(prefers-color-scheme: dark)').matches ?? false);
  const theme = resolveTheme(preference, systemDark);

  useEffect(() => {
    const media = window.matchMedia?.('(prefers-color-scheme: dark)');
    if (!media) return;
    const update = () => setSystemDark(media.matches);
    update();
    media.addEventListener('change', update);
    return () => media.removeEventListener('change', update);
  }, []);

  useEffect(() => {
    try { localStorage.setItem(THEME_STORAGE_KEY, preference); } catch { /* WebView storage can be unavailable. */ }
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', theme === 'dark' ? '#10151d' : '#f5f7fa');
  }, [preference, theme]);

  return { theme, preference, setPreference, adoptAccountTheme };
}
