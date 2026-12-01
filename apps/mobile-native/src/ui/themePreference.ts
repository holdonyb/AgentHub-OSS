import { Appearance } from 'react-native';
import { expoSecureStore } from '../storage/expoSecureStore';

export type NativeThemeMode = 'dark' | 'light' | 'system';
const preferenceKey = 'agenthub.appearance';

async function readSavedThemePreference(): Promise<NativeThemeMode | null> {
  try {
    const saved = await expoSecureStore.getItem(preferenceKey);
    return saved === 'system' || saved === 'dark' || saved === 'light' ? saved : null;
  } catch { return null; }
}

export async function readThemePreference(fallback: NativeThemeMode): Promise<NativeThemeMode> {
  return (await readSavedThemePreference()) ?? fallback;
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
    const saved = await readSavedThemePreference();
    if (saved) {
      applyThemePreference(saved);
      return true;
    }
    applyThemePreference(await load());
    return true;
  } catch {
    return false;
  }
}
