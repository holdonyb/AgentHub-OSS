import { Appearance } from 'react-native';
import { loadAndApplyThemePreference, saveThemePreference, themePreferencePresentation } from './themePreference';
import { expoSecureStore } from '../storage/expoSecureStore';

jest.mock('../storage/expoSecureStore', () => ({ expoSecureStore: { getItem: jest.fn(async () => null), setItem: jest.fn(async () => undefined) } }));

afterEach(() => {
  jest.restoreAllMocks();
});

describe('native theme preference', () => {
  it('releases the native override when following the system', async () => {
    const setColorScheme = jest.spyOn(Appearance, 'setColorScheme').mockImplementation(() => undefined);
    await saveThemePreference('system');
    expect(expoSecureStore.setItem).toHaveBeenCalledWith('agenthub.appearance', 'system');
    expect(setColorScheme).toHaveBeenCalledWith('unspecified');
    expect(themePreferencePresentation('system').statusBar).toBe('auto');
  });

  it('preserves a saved system choice over the account theme at startup', async () => {
    jest.mocked(expoSecureStore.getItem).mockResolvedValueOnce('system');
    const setColorScheme = jest.spyOn(Appearance, 'setColorScheme').mockImplementation(() => undefined);
    await loadAndApplyThemePreference(async () => 'dark');
    expect(setColorScheme).toHaveBeenCalledWith('unspecified');
  });
  it('uses light system chrome for the light preference', () => {
    expect(themePreferencePresentation('light')).toEqual({ colorScheme: 'light', statusBar: 'dark' });
  });

  it('uses light status content over the dark preference', () => {
    expect(themePreferencePresentation('dark')).toEqual({ colorScheme: 'dark', statusBar: 'light' });
  });

  it('loads and applies the account theme before the main console mounts', async () => {
    const setColorScheme = jest.spyOn(Appearance, 'setColorScheme').mockImplementation(() => undefined);

    await expect(loadAndApplyThemePreference(async () => 'dark')).resolves.toBe(true);

    expect(setColorScheme).toHaveBeenCalledWith('dark');
  });

  it('falls back without blocking startup when settings cannot be loaded', async () => {
    const setColorScheme = jest.spyOn(Appearance, 'setColorScheme').mockImplementation(() => undefined);

    await expect(loadAndApplyThemePreference(async () => {
      throw new Error('offline');
    })).resolves.toBe(false);

    expect(setColorScheme).not.toHaveBeenCalled();
  });
});
