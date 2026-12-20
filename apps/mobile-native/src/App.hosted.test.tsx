import type { ReactElement } from 'react';
import App from './App';
import { createMobileApi } from './api/mobileApi';
import { bootstrapSession } from './auth/bootstrapSession';
import type { HostedAccess } from './screens/HostedRegisterForm';

const HOSTED_APP_URL = 'https://cloud.agenthub-fixture.dev';

jest.mock('./config/hostedDistribution', () => ({
  resolveHostedAppUrl: jest.fn(() => 'https://cloud.agenthub-fixture.dev'),
}));
jest.mock('./api/mobileApi', () => ({ createMobileApi: jest.fn() }));
jest.mock('./auth/bootstrapSession', () => ({ bootstrapSession: jest.fn() }));
jest.mock('./storage/expoSecureStore', () => {
  const values = new Map<string, string>();
  return {
    expoSecureStore: {
      values,
      getItem: jest.fn(async (key: string) => values.get(key) ?? null),
      setItem: jest.fn(async (key: string, value: string) => {
        values.set(key, value);
      }),
      deleteItem: jest.fn(async (key: string) => {
        values.delete(key);
      }),
    },
  };
});
jest.mock('./features/files/recentFiles', () => ({ clearRecentFiles: jest.fn(async () => undefined) }));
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
jest.mock('./screens/ServerSetupScreen', () => {
  const React = require('react');
  const { View } = require('react-native');
  return {
    ServerSetupScreen: (props: Record<string, unknown>) => React.createElement(View, { ...props, testID: 'server-setup' }),
  };
});
jest.mock('./screens/LoginScreen', () => {
  const React = require('react');
  const { View } = require('react-native');
  return { LoginScreen: (props: Record<string, unknown>) => React.createElement(View, { ...props, testID: 'login' }) };
});
jest.mock('./navigation/MainTabs', () => {
  const React = require('react');
  const { View } = require('react-native');
  return { MainTabs: (props: Record<string, unknown>) => React.createElement(View, { ...props, testID: 'main-tabs' }) };
});

interface TestInstance {
  props: Record<string, unknown>;
  findByProps(props: Record<string, unknown>): TestInstance;
  findAllByProps(props: Record<string, unknown>): TestInstance[];
}
interface TestRenderer {
  root: TestInstance;
  unmount(): void;
}
interface TestRendererApi {
  act(callback: () => void | Promise<void>): void | Promise<void>;
  create(element: ReactElement): TestRenderer;
}
const { act, create } = jest.requireActual('react-test-renderer') as TestRendererApi;
(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const mounted: TestRenderer[] = [];
const secureStore = (jest.requireMock('./storage/expoSecureStore') as {
  expoSecureStore: { values: Map<string, string> };
}).expoSecureStore;

const hostedConfig = { serverUrl: HOSTED_APP_URL, allowPrivateHttp: false, hosted: true };
const hostedAuth = {
  user: { id: 'user-9', email: 'new@example.com', role: 'owner' as const },
  csrf_token: 'csrf-new',
  space: { space_id: 'personal-9', name: '个人空间', slug: 'personal-9', mode: 'personal', role: 'owner' },
};
const api = {
  getHostedStatus: jest.fn(async () => ({
    enabled: true,
    registration_enabled: true,
    cloud_enabled: true,
    verification_required: true,
  })),
  requestRegistrationCode: jest.fn(async () => undefined),
  register: jest.fn(async () => hostedAuth),
  login: jest.fn(async () => hostedAuth),
  logout: jest.fn(async () => ({ ok: true })),
};

beforeEach(() => {
  jest.clearAllMocks();
  secureStore.values.clear();
  jest.mocked(bootstrapSession).mockResolvedValue({ route: 'login', config: hostedConfig, auth: null, error: null });
  jest.mocked(createMobileApi).mockReturnValue(api as unknown as ReturnType<typeof createMobileApi>);
});

afterEach(async () => {
  await act(async () => {
    for (const renderer of mounted.splice(0)) renderer.unmount();
  });
});

async function settle(): Promise<void> {
  await act(async () => {
    for (let tick = 0; tick < 8; tick += 1) await Promise.resolve();
  });
}

async function renderApp(): Promise<TestRenderer> {
  let renderer!: TestRenderer;
  await act(async () => {
    renderer = create(<App />);
  });
  mounted.push(renderer);
  await settle();
  return renderer;
}

function hostedAccess(renderer: TestRenderer): HostedAccess {
  const hosted = renderer.root.findByProps({ testID: 'login' }).props.hosted as HostedAccess | undefined;
  if (!hosted) throw new Error('Expected the hosted entry on the login screen');
  return hosted;
}

describe('native hosted distribution first use', () => {
  it('opens hosted registration on a fresh install without any server setup', async () => {
    const renderer = await renderApp();
    const login = renderer.root.findByProps({ testID: 'login' });

    expect(renderer.root.findAllByProps({ testID: 'server-setup' })).toHaveLength(0);
    expect(login.props.serverUrl).toBe(HOSTED_APP_URL);
    expect(hostedAccess(renderer).initialMode).toBe('register');
    expect(createMobileApi).toHaveBeenCalledWith(HOSTED_APP_URL, undefined, undefined);

    await hostedAccess(renderer).loadStatus();
    await hostedAccess(renderer).requestCode('new@example.com');
    expect(api.getHostedStatus).toHaveBeenCalledTimes(1);
    expect(api.requestRegistrationCode).toHaveBeenCalledWith('new@example.com');
  });

  it('enters the workspace right after registration and remembers the account for next time', async () => {
    const renderer = await renderApp();

    await act(async () => {
      await hostedAccess(renderer).register({
        email: 'new@example.com',
        password: 'correct horse battery',
        code: '482913',
      });
    });
    await settle();

    const tabs = renderer.root.findByProps({ testID: 'main-tabs' });
    expect(api.register).toHaveBeenCalledWith({
      email: 'new@example.com',
      password: 'correct horse battery',
      code: '482913',
    });
    expect(tabs.props.csrfToken).toBe('csrf-new');
    expect(tabs.props.serverUrl).toBe(HOSTED_APP_URL);
    expect(tabs.props.hostedConsoleUrl).toBe(HOSTED_APP_URL);
    expect(secureStore.values.get('agenthub.hosted-returning.v1')).toBe('1');
    expect([...secureStore.values.values()].join(' ')).not.toContain('correct horse battery');
    expect([...secureStore.values.values()].join(' ')).not.toContain('csrf-new');
  });

  it('keeps a failed registration on the form so the user can correct it', async () => {
    api.register.mockRejectedValueOnce(new Error('验证码不正确或已过期，请重新获取'));
    const renderer = await renderApp();

    await act(async () => {
      await expect(
        hostedAccess(renderer).register({ email: 'new@example.com', password: 'correct horse battery', code: '000000' }),
      ).rejects.toThrow('验证码不正确或已过期，请重新获取');
    });
    await settle();

    expect(renderer.root.findAllByProps({ testID: 'main-tabs' })).toHaveLength(0);
    expect(secureStore.values.has('agenthub.hosted-returning.v1')).toBe(false);
  });

  it('starts returning devices on sign-in', async () => {
    secureStore.values.set('agenthub.hosted-returning.v1', '1');
    const renderer = await renderApp();

    expect(hostedAccess(renderer).initialMode).toBe('login');
  });

  it('restores an existing hosted session straight into the workspace', async () => {
    jest.mocked(bootstrapSession).mockResolvedValue({ route: 'main', config: hostedConfig, auth: hostedAuth, error: null });
    const renderer = await renderApp();

    expect(renderer.root.findByProps({ testID: 'main-tabs' }).props.hostedConsoleUrl).toBe(HOSTED_APP_URL);
    expect(renderer.root.findAllByProps({ testID: 'login' })).toHaveLength(0);
  });

  it('lets the user move to a self-hosted server and come back to the hosted service', async () => {
    const renderer = await renderApp();
    const onChangeServer = renderer.root.findByProps({ testID: 'login' }).props.onChangeServer as () => Promise<void>;
    await act(async () => {
      await onChangeServer();
    });

    const setup = renderer.root.findByProps({ testID: 'server-setup' });
    expect(typeof setup.props.onUseHosted).toBe('function');
    const onSave = setup.props.onSave as (config: { serverUrl: string; allowPrivateHttp: boolean }) => Promise<void>;
    await act(async () => {
      await onSave({ serverUrl: 'https://agenthub.example.com', allowPrivateHttp: false });
    });

    const selfHostedLogin = renderer.root.findByProps({ testID: 'login' });
    expect(selfHostedLogin.props.serverUrl).toBe('https://agenthub.example.com');
    expect(selfHostedLogin.props.hosted).toBeUndefined();
    expect(secureStore.values.has('agenthub.server-config.v1')).toBe(true);

    await act(async () => {
      await (selfHostedLogin.props.onChangeServer as () => Promise<void>)();
    });
    const onUseHosted = renderer.root.findByProps({ testID: 'server-setup' }).props.onUseHosted as () => Promise<void>;
    await act(async () => {
      await onUseHosted();
    });
    await settle();

    expect(secureStore.values.has('agenthub.server-config.v1')).toBe(false);
    expect(renderer.root.findByProps({ testID: 'login' }).props.serverUrl).toBe(HOSTED_APP_URL);
    expect(hostedAccess(renderer).initialMode).toBe('register');
  });

  it('treats a saved self-hosted server as self-hosted even in a hosted distribution', async () => {
    jest.mocked(bootstrapSession).mockResolvedValue({
      route: 'main',
      config: { serverUrl: 'http://100.64.12.34:43073', allowPrivateHttp: true },
      auth: hostedAuth,
      error: null,
    });
    const renderer = await renderApp();

    expect(renderer.root.findByProps({ testID: 'main-tabs' }).props.hostedConsoleUrl).toBeUndefined();
  });
});
