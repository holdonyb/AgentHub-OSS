import { Linking, Platform } from 'react-native';
import { NATIVE_ANDROID_APK_PATH } from '../api/mobileApi';

export function isSafeExternalUrl(url: string): boolean {
  if (typeof url !== 'string' || !url.trim()) return false;
  try {
    const parsed = new URL(url.trim());
    if (parsed.username || parsed.password) return false;
    if (parsed.protocol === 'https:') return true;
    if (parsed.protocol === 'http:') {
      const host = parsed.hostname.toLowerCase();
      return host === 'localhost' || host === '127.0.0.1';
    }
    return false;
  } catch {
    return false;
  }
}

export async function openSafeExternalUrl(url: string): Promise<boolean> {
  const trimmed = url.trim();
  if (!isSafeExternalUrl(trimmed)) return false;
  await Linking.openURL(trimmed);
  return true;
}

export function resolveClientDownloadUrl(serverUrl: string, platformOs: string = Platform.OS): string {
  const trimmed = serverUrl.trim().replace(/\/+$/, '');
  if (!trimmed) return '';
  const target = platformOs === 'ios' ? `${trimmed}/updates/` : `${trimmed}${NATIVE_ANDROID_APK_PATH}`;
  return isSafeExternalUrl(target) ? target : '';
}
