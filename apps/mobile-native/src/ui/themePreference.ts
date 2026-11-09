import { Appearance } from 'react-native';
import { expoSecureStore } from '../storage/expoSecureStore';

export type NativeThemeMode = 'dark' | 'light' | 'system';
const preferenceKey = 'agenthub.appearance';

export async function readThemePreference(fallback: NativeThemeMode): Promise<NativeThemeMode> {
  try {
    const saved = await expoSecureStore.getItem(preferenceKey);
    return saved === 'system' || saved === 'dark' || saved === 'light' ? saved : fallback;
  } catch { return fallback; }
}

export async function saveThemePreference(mode: NativeThemeMode): Promise<void> {
  await expoSecureStore.setItem(preferenceKey, mode);
  applyThemePreference(mode);
}

export function themePreferencePresentation(mode: NativeThemeMode) {
  return {
    colorScheme: mode === 'system' ? 'unspecified' as const : mode,
    statusBar: mode === 'system' ? 'auto' as const : mode === 'dark' ? 'light' as const : 'dark' as const,
  };
}

export function applyThemePreference(mode: NativeThemeMode): void {
  Appearance.setColorScheme(themePreferencePresentation(mode).colorScheme);
}

export async function loadAndApplyThemePreference(
  load: () => Promise<NativeThemeMode>,
): Promise<boolean> {
  try {
    applyThemePreference(await readThemePreference(await load()));
    return true;
  } catch {
    return false;
  }
}
