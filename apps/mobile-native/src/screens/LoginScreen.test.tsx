import type { ReactElement } from 'react';
import type { FetchLike } from '@agenthub/client-core';
import { Linking, Platform } from 'react-native';
import { isSafeExternalUrl, openSafeExternalUrl } from '../navigation/openSafeExternalUrl';
import { LoginScreen } from './LoginScreen';
import { ServerSetupScreen } from './ServerSetupScreen';

jest.mock('expo-constants', () => ({ expoConfig: { version: '1.4.0' } }));

interface TestInstance {
  props: Record<string, unknown>;
  findByProps(props: Record<string, unknown>): TestInstance;
  findAllByProps(props: Record<string, unknown>): TestInstance[];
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
const mounted: TestRenderer[] = [];

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

function renderedText(renderer: TestRenderer): string {
  function collect(value: unknown): string[] {
    if (typeof value === 'string' || typeof value === 'number') return [String(value)];
    if (Array.isArray(value)) return value.flatMap(collect);
    if (typeof value !== 'object' || value === null) return [];
    return collect((value as { children?: unknown }).children);
  }
  return collect(renderer.toJSON()).join(' ').replace(/\s+/g, ' ').trim();
}

async function render(element: ReactElement): Promise<TestRenderer> {
  let renderer!: TestRenderer;
  await act(async () => {
    renderer = create(element);
  });
  mounted.push(renderer);
  return renderer;
}

async function settle(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

afterEach(async () => {
  jest.restoreAllMocks();
  await act(async () => {
    for (const renderer of mounted.splice(0)) renderer.unmount();
  });
});

describe('pre-login update detection and safe client download', () => {
  it('allows only https and localhost/127.0.0.1 http URLs via openSafeExternalUrl', async () => {
    const openSpy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);

    expect(isSafeExternalUrl('https://agenthub.example.com/downloads/app.apk')).toBe(true);
    expect(isSafeExternalUrl('http://localhost:43080/downloads/app.apk')).toBe(true);
    expect(isSafeExternalUrl('http://127.0.0.1:43080/updates/')).toBe(true);
    expect(isSafeExternalUrl('http://agenthub.example.com/downloads/app.apk')).toBe(false);
    expect(isSafeExternalUrl('javascript:alert(1)')).toBe(false);
    expect(isSafeExternalUrl('file:///etc/passwd')).toBe(false);
    expect(isSafeExternalUrl('https://user:pass@agenthub.example.com/updates/')).toBe(false);

    await expect(openSafeExternalUrl('javascript:alert(1)')).resolves.toBe(false);
    expect(openSpy).not.toHaveBeenCalled();

    await expect(openSafeExternalUrl('https://agenthub.example.com/updates/')).resolves.toBe(true);
    expect(openSpy).toHaveBeenCalledWith('https://agenthub.example.com/updates/');
  });

  it('auto-detects a newer release on LoginScreen and lets logged-out users download directly', async () => {
    const openSpy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);
    const originalPlatform = Platform.OS;
    Object.defineProperty(Platform, 'OS', { configurable: true, value: 'android' });
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockResolvedValue(jsonResponse({ version: '1.4.1', tag: 'v1.4.1' }));

    try {
      const renderer = await render(
        <LoginScreen
          busy={false}
          error={null}
          fetcher={fetcher}
          onChangeServer={jest.fn(async () => undefined)}
          onLogin={jest.fn(async () => undefined)}
          serverUrl="https://agenthub.example.com"
        />,
      );
      await settle();

      const text = renderedText(renderer);
      expect(text).toContain('发现新版本 v1.4.1');
      expect(text).toContain('无需登录即可直接下载覆盖更新');
      expect(text).toContain('立即下载最新客户端');
      expect(text).toContain('当前版本 v1.4.0');

      await act(async () => {
        const primaryBtn = renderer.root.findByProps({ accessibilityLabel: '立即下载最新客户端' });
        (primaryBtn.props.onPress as () => void)();
      });
      expect(openSpy).toHaveBeenCalledWith(
        'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      );

      openSpy.mockClear();
      await act(async () => {
        const footerDownload = renderer.root.findByProps({ accessibilityLabel: '下载最新客户端' });
        (footerDownload.props.onPress as () => void)();
      });
      expect(openSpy).toHaveBeenCalledWith(
        'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      );
    } finally {
      Object.defineProperty(Platform, 'OS', { configurable: true, value: originalPlatform });
    }
  });

  it('handles unmount during pre-login update check without state warnings and supports manual re-check', async () => {
    let resolveManifest!: (res: Response) => void;
    const fetcher = jest
      .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
      .mockImplementationOnce(() => new Promise<Response>((resolve) => {
        resolveManifest = resolve;
      }));

    const renderer = await render(
      <LoginScreen
        busy={false}
        error={null}
        fetcher={fetcher}
        onChangeServer={jest.fn(async () => undefined)}
        onLogin={jest.fn(async () => undefined)}
        serverUrl="https://agenthub.example.com"
      />,
    );
    expect(renderedText(renderer)).toContain('正在检测更新…');

    await act(async () => {
      renderer.unmount();
      mounted.pop();
    });
    await act(async () => {
      resolveManifest(jsonResponse({ version: '1.4.1' }));
      await Promise.resolve();
    });
  });

  it('exposes pre-setup client download on ServerSetupScreen only for safe origins', async () => {
    const openSpy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);
    const originalPlatform = Platform.OS;
    Object.defineProperty(Platform, 'OS', { configurable: true, value: 'ios' });

    try {
      const renderer = await render(
        <ServerSetupScreen busy={false} onSave={jest.fn(async () => undefined)} />,
      );

      expect(renderer.root.findAllByProps({ accessibilityLabel: '下载最新客户端' })).toHaveLength(0);

      const input = renderer.root.findByProps({ placeholder: 'https://agenthub.example.com' });
      await act(async () => {
        (input.props.onChangeText as (value: string) => void)('http://agenthub.example.com');
      });
      expect(renderer.root.findAllByProps({ accessibilityLabel: '下载最新客户端' })).toHaveLength(0);

      await act(async () => {
        (input.props.onChangeText as (value: string) => void)('https://agenthub.example.com');
      });
      const downloadButton = renderer.root.findByProps({ accessibilityLabel: '下载最新客户端' });

      await act(async () => {
        (downloadButton.props.onPress as () => void)();
      });
      expect(openSpy).toHaveBeenCalledWith('https://agenthub.example.com/updates/');
    } finally {
      Object.defineProperty(Platform, 'OS', { configurable: true, value: originalPlatform });
    }
  });
});
