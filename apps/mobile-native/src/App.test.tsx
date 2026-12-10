import type { ReactElement } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import App from './App';
import { createMobileApi } from './api/mobileApi';
import { bootstrapSession } from './auth/bootstrapSession';
import {
  clearSharedScopedSettingsCache,
  createInMemoryStorageDrivers,
  getSharedScopedSettings,
  isOriginAuthTransportLocked,
  resetDefaultMobileReadonlyCacheForTesting,
} from './storage/readonlySessionCache';

jest.mock('./api/mobileApi', () => ({ createMobileApi: jest.fn() }));
jest.mock('./auth/bootstrapSession', () => ({ bootstrapSession: jest.fn() }));
jest.mock('./storage/expoSecureStore', () => ({
  expoSecureStore: {
    getItem: jest.fn(async () => null),
    setItem: jest.fn(async () => undefined),
    deleteItem: jest.fn(async () => undefined),
  },
}));
jest.mock('./features/files/recentFiles', () => ({
  clearRecentFiles: jest.fn(async () => undefined),
}));
jest.mock('./notifications/nativeNotifications', () => ({
  clearNativeNotificationState: jest.fn(async () => undefined),
}));
jest.mock('./notifications/pushRegistration', () => ({
  clearPushDeviceId: jest.fn(async () => undefined),
  currentPushDeviceId: jest.fn(async () => 'device-1'),
  revokeCurrentPushDevice: jest.fn(async () => true),
}));
jest.mock('./ui/themePreference', () => ({ loadAndApplyThemePreference: jest.fn(async () => true) }));
jest.mock('expo-status-bar', () => ({ StatusBar: () => null }));
jest.mock('react-native-safe-area-context', () => {
  const React = require('react');
  const { View } = require('react-native');
  return { SafeAreaProvider: ({ children }: { children: unknown }) => React.createElement(View, null, children) };
});
jest.mock('./screens/LoadingScreen', () => ({ LoadingScreen: () => null }));
jest.mock('./screens/ServerSetupScreen', () => ({ ServerSetupScreen: () => null }));
jest.mock('./screens/LoginScreen', () => {
  const React = require('react');
  const { Text } = require('react-native');
  return { LoginScreen: ({ error }: { error: string | null }) => React.createElement(Text, null, error) };
});
jest.mock('./navigation/MainTabs', () => {
  const React = require('react');
  const { View, Text } = require('react-native');
  return {
    MainTabs: (props: Record<string, unknown>) => {
      const [privateContent] = React.useState('private controller history and file preview');
      React.useEffect(() => () => mockPrivateControllersUnmount(), []);
      return React.createElement(View, { ...props, testID: 'private-tabs' }, React.createElement(Text, null, privateContent));
    },
  };
});

interface TestInstance {
  props: Record<string, unknown>;
  findByProps(props: Record<string, unknown>): TestInstance;
}
interface TestRenderer {
  root: TestInstance;
  toJSON(): unknown;
  unmount(): void;
}
interface TestRendererApi {
  act(callback: () => void | Promise<void>): void | Promise<void>;
  create(element: ReactElement): TestRenderer;
}
const { act, create } = jest.requireActual('react-test-renderer') as TestRendererApi;
(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const mockPrivateControllersUnmount = jest.fn();
const mounted: TestRenderer[] = [];

beforeEach(() => {
  jest.clearAllMocks();
  jest.mocked(bootstrapSession).mockResolvedValue({
    route: 'main',
    config: { serverUrl: 'https://agenthub.example.com', allowPrivateHttp: false },
    auth: {
      user: { id: 'user-1', email: 'viewer@example.com', role: 'viewer' },
      csrf_token: 'csrf',
      space: { space_id: 'space-a', name: 'A', slug: 'a', mode: 'team', role: 'viewer' },
    },
    error: null,
  });
  jest.mocked(createMobileApi).mockReturnValue({} as ReturnType<typeof createMobileApi>);
});

afterEach(async () => {
  await act(async () => {
    for (const renderer of mounted.splice(0)) renderer.unmount();
  });
});

async function renderMain(): Promise<TestRenderer> {
  let renderer!: TestRenderer;
  await act(async () => {
    renderer = create(<App />);
  });
  mounted.push(renderer);
  await act(async () => { await Promise.resolve(); });
  expect(JSON.stringify(renderer.toJSON())).toContain('private controller history and file preview');
  return renderer;
}

function reportError(renderer: TestRenderer, error: AgentHubApiError): void {
  const onRequestError = renderer.root.findByProps({ testID: 'private-tabs' }).props.onRequestError;
  if (typeof onRequestError !== 'function') throw new Error('Missing private screen error handler');
  onRequestError(error);
}

describe('native account boundary', () => {
  it('seeds the persistent API with the Space recovered by bootstrap', async () => {
    await renderMain();
    expect(createMobileApi).toHaveBeenCalledWith('https://agenthub.example.com', undefined, 'space-a');
  });

  it.each([401, 403, 404, 410])('unmounts private controllers after HTTP %i', async (status) => {
    const renderer = await renderMain();
    await act(async () => reportError(renderer, new AgentHubApiError({ status, message: 'Unavailable' })));

    expect(mockPrivateControllersUnmount).toHaveBeenCalledTimes(1);
    expect(JSON.stringify(renderer.toJSON())).not.toContain('private controller history and file preview');
    expect(JSON.stringify(renderer.toJSON())).toContain('请重新登录');
  });

  it('clears private controllers when the bound Space changes unexpectedly', async () => {
    const renderer = await renderMain();
    await act(async () => reportError(renderer, new AgentHubApiError({
      status: 409, code: 'SPACE_MISMATCH', message: 'Space changed',
    })));

    expect(mockPrivateControllersUnmount).toHaveBeenCalledTimes(1);
    expect(JSON.stringify(renderer.toJSON())).not.toContain('private controller history and file preview');
  });

  it('leaves a confirmation-required operation error with its screen rather than signing out', async () => {
    const renderer = await renderMain();
    await act(async () => reportError(renderer, new AgentHubApiError({
      status: 409, code: 'VOICE_CONFIRMATION_REQUIRED', message: 'Explicit confirmation required',
    })));

    expect(mockPrivateControllersUnmount).not.toHaveBeenCalled();
    expect(JSON.stringify(renderer.toJSON())).toContain('private controller history and file preview');
  });

  it('calls best-effort logout and purges local recent-file and notification SecureStore keys on logout and server switch', async () => {
    const { clearRecentFiles } = jest.requireMock('./features/files/recentFiles') as { clearRecentFiles: jest.Mock };
    const { clearNativeNotificationState } = jest.requireMock('./notifications/nativeNotifications') as {
      clearNativeNotificationState: jest.Mock;
    };
    const { clearPushDeviceId, revokeCurrentPushDevice } = jest.requireMock('./notifications/pushRegistration') as {
      clearPushDeviceId: jest.Mock;
      revokeCurrentPushDevice: jest.Mock;
    };
    const logout = jest.fn(async () => ({ ok: true }));
    jest.mocked(createMobileApi).mockReturnValue({ logout } as unknown as ReturnType<typeof createMobileApi>);

    const renderer = await renderMain();
    const onChangeServer = renderer.root.findByProps({ testID: 'private-tabs' }).props.onChangeServer as () => Promise<void>;
    await act(async () => {
      await onChangeServer();
    });

    expect(revokeCurrentPushDevice).toHaveBeenCalledTimes(1);
    expect(logout).toHaveBeenCalledWith('csrf', 'device-1');
    expect(clearRecentFiles).toHaveBeenCalledTimes(1);
    expect(clearNativeNotificationState).toHaveBeenCalledTimes(1);
    expect(clearPushDeviceId).toHaveBeenCalledTimes(1);
  });

  it('claims originAuthTransportMap reservation lock BEFORE currentPushDeviceId lookup during logout and shares 6-field getSettings across consumers', async () => {
    const mem = createInMemoryStorageDrivers();
    const cache = resetDefaultMobileReadonlyCacheForTesting(mem.drivers);
    clearSharedScopedSettingsCache();
    await cache.bootPrePolicyZeroDecrypt();
    await cache.activateScopeAndCaptureBinding({
      origin: 'https://agenthub.example.com',
      userId: 'user-1',
      spaceId: 'space-a',
    });

    const { currentPushDeviceId } = jest.requireMock('./notifications/pushRegistration') as {
      currentPushDeviceId: jest.Mock;
    };
    let lockHeldDuringPushLookup = false;
    currentPushDeviceId.mockImplementationOnce(async () => {
      lockHeldDuringPushLookup = isOriginAuthTransportLocked('https://agenthub.example.com');
      return 'device-1';
    });

    const getSettings = jest.fn(async () => ({
      features: { readonly_local_cache_disabled: false, organization_enabled: true },
      preferences: {
        locale: 'zh-CN' as const,
        theme_mode: 'dark' as const,
        voice_mode: 'streaming' as const,
        voice_language: 'zh-CN',
        quick_replies: ['继续'],
      },
      worker_runtime_defaults: {
        max_concurrent_jobs: 2,
        job_poll_interval_seconds: 5,
        heartbeat_interval_seconds: 15,
      },
      options: { cache_continuity_token: 'cont_app_1' },
      limits: {},
    }));
    const logout = jest.fn(async () => ({ ok: true }));
    const mockApi = { getSettings, logout } as unknown as ReturnType<typeof createMobileApi>;
    jest.mocked(createMobileApi).mockReturnValue(mockApi);

    const { loadAndApplyThemePreference } = jest.requireMock('./ui/themePreference') as {
      loadAndApplyThemePreference: jest.Mock;
    };
    loadAndApplyThemePreference.mockImplementationOnce(async (loader: () => Promise<string>) => {
      await loader();
      return true;
    });

    const renderer = await renderMain();
    // Simulate SessionsScreen and MainTabs ProfileScreen concurrently requesting shared settings on 'main' entry
    const [sRes, pRes] = await Promise.all([
      getSharedScopedSettings({ api: mockApi, cache }),
      getSharedScopedSettings({ api: mockApi, cache }),
    ]);
    expect(sRes.admitted).toBe(true);
    expect(pRes.admitted).toBe(true);
    expect(getSettings).toHaveBeenCalledTimes(1);

    // Manual refresh in ProfileScreen bypasses shared cache and issues an independent getSettings()
    await getSharedScopedSettings({ api: mockApi, cache, forceRefresh: true });
    expect(getSettings).toHaveBeenCalledTimes(2);

    const onLogout = renderer.root.findByProps({ testID: 'private-tabs' }).props
      .onLogout as () => Promise<void>;
    await act(async () => {
      await onLogout();
    });
    expect(lockHeldDuringPushLookup).toBe(true);
    expect(logout).toHaveBeenCalledWith('csrf', 'device-1');
  });
});
