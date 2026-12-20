import type { ReactElement } from 'react';
import { Linking } from 'react-native';
import type { NativeNotificationRecord, NativeSettings } from '../api/mobileApi';
import { MainTabs, ProfileScreen } from './MainTabs';

jest.mock('@expo/vector-icons', () => ({ Ionicons: () => null }));
jest.mock('react-native-safe-area-context', () => {
  const React = require('react');
  const { View } = require('react-native');
  return {
    SafeAreaProvider: ({ children }: { children: unknown }) => React.createElement(View, null, children),
    SafeAreaView: ({ children, style }: { children: unknown; style?: unknown }) => React.createElement(View, { style }, children),
    useSafeAreaInsets: () => ({ top: 44, left: 0, right: 0, bottom: 34 }),
  };
});
jest.mock('@react-navigation/native', () => {
  const React = require('react');
  const { View } = require('react-native');
  return {
    DarkTheme: { colors: {} },
    DefaultTheme: { colors: {} },
    NavigationContainer: ({ children }: { children: unknown }) => React.createElement(View, null, children),
    createNavigationContainerRef: () => ({ isReady: () => false, navigate: jest.fn() }),
  };
});
jest.mock('@react-navigation/bottom-tabs', () => {
  const React = require('react');
  const { View } = require('react-native');
  return {
    createBottomTabNavigator: () => ({
      Navigator: ({ children }: { children: unknown }) => React.createElement(View, null, children),
      Screen: ({ name, children }: { name: string; children: () => unknown }) => (
        name === 'sessions' ? React.createElement(View, null, typeof children === 'function' ? children() : children) : null
      ),
    }),
  };
});
jest.mock('expo-constants', () => ({ expoConfig: { version: '1.0.2' } }));
jest.mock('expo-audio', () => ({
  useAudioPlayer: () => ({ pause: jest.fn(), play: jest.fn(), seekTo: jest.fn() }),
  useAudioPlayerStatus: () => ({ currentTime: 0, duration: 0, playing: false }),
}));
jest.mock('expo-video', () => ({ VideoView: () => null, useVideoPlayer: () => ({}) }));
jest.mock('expo-file-system/legacy', () => ({
  cacheDirectory: 'file:///cache/',
  deleteAsync: jest.fn(async () => undefined),
  downloadAsync: jest.fn(async () => ({ uri: 'file:///cache/download', status: 200, headers: {} })),
  writeAsStringAsync: jest.fn(async () => undefined),
  EncodingType: { Base64: 'base64' },
}));
jest.mock('expo-sharing', () => ({
  isAvailableAsync: jest.fn(async () => true),
  shareAsync: jest.fn(async () => undefined),
}));
jest.mock('expo-secure-store', () => ({
  getItemAsync: jest.fn(async () => null),
  setItemAsync: jest.fn(async () => undefined),
}));
jest.mock('../notifications/useNativeNotificationGuard', () => ({
  useNativeNotificationGuard: () => ({
    enabled: true,
    enable: jest.fn(async () => undefined),
    pendingCount: 0,
    refresh: jest.fn(async () => undefined),
    syncing: false,
  }),
}));
jest.mock('../screens/useNativeVoiceRecorder', () => ({
  useNativeVoiceRecorder: () => ({
    durationMillis: 0,
    isRecording: false,
    startRecording: jest.fn(async () => undefined),
    stopRecording: jest.fn(async () => null),
  }),
}));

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
const mounted: TestRenderer[] = [];

afterEach(async () => {
  await act(async () => {
    for (const renderer of mounted.splice(0)) renderer.unmount();
  });
});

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

function press(instance: TestInstance): void {
  const onPress = instance.props.onPress;
  if (typeof onPress !== 'function') throw new Error('Expected a pressable');
  onPress();
}

function changeText(instance: TestInstance, value: string): void {
  const onChangeText = instance.props.onChangeText;
  if (typeof onChangeText !== 'function') throw new Error('Expected a text input');
  onChangeText(value);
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

function settings(preferences: Partial<NativeSettings['preferences']> = {}): NativeSettings {
  return {
    preferences: {
      locale: 'zh-CN',
      theme_mode: 'light',
      voice_mode: 'streaming',
      voice_language: 'zh-CN',
      quick_replies: ['继续', '不对，重新来'],
      ...preferences,
    },
    worker_runtime_defaults: {
      max_concurrent_jobs: 2,
      job_poll_interval_seconds: 5,
      heartbeat_interval_seconds: 15,
    },
    options: {
      voice_languages: [
        { value: 'zh-CN', label: '中文' },
        { value: 'en-US', label: 'English' },
      ],
    },
    limits: {},
  };
}

function notification(overrides: Partial<NativeNotificationRecord> = {}): NativeNotificationRecord {
  return {
    notification_id: 'notification-1',
    notification_type: 'approval',
    source_type: 'permission',
    source_id: 'permission-1',
    session_id: 'session-1',
    title: '需要选择部署方式',
    body: '请选择 Tailscale 或 HTTPS relay。',
    severity: 'warning',
    status: 'pending',
    created_at: '2026-07-19T08:00:00Z',
    updated_at: '2026-07-19T08:00:00Z',
    delivered_at: null,
    read_at: null,
    acknowledged_at: null,
    dismissed_at: null,
    ...overrides,
  };
}

describe('native profile settings', () => {
  it('updates voice language and newline-separated quick replies', async () => {
    const patchPreferences = jest.fn(async (payload: Partial<NativeSettings['preferences']>) => ({
      preferences: { ...settings().preferences, ...payload },
    }));
    const api = {
      dismissNotification: jest.fn(),
      getLatestRelease: jest.fn(async () => ({
        version: '1.0.2',
        source: 'github',
        downloadUrl: 'https://example.com/app.apk',
      })),
      getSettings: jest.fn(async () => settings()),
      listNotifications: jest.fn(async () => ({ items: [] })),
      markAllNotificationsRead: jest.fn(),
      markNotificationRead: jest.fn(),
      patchPreferences,
    };
    const renderer = await render(
      <ProfileScreen
        api={api as never}
        busy={false}
        csrfToken="csrf-token"
        error={null}
        notificationEnabled
        notificationPendingCount={0}
        notificationSyncing={false}
        onChangeServer={jest.fn(async () => undefined)}
        onEnableNotifications={jest.fn(async () => undefined)}
        onLogout={jest.fn(async () => undefined)}
        onOpenSession={jest.fn()}
        onOpenTask={jest.fn()}
        onRefreshNotifications={jest.fn(async () => undefined)}
        serverUrl="https://agenthub.example.com"
        user={{ email: 'owner@example.com', role: 'owner' } as never}
      />,
    );
    await settle();

    await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '使用 English 语音语言' })));
    expect(patchPreferences).toHaveBeenCalledWith({ voice_language: 'en-US' }, 'csrf-token');

    await act(async () => changeText(
      renderer.root.findByProps({ accessibilityLabel: '快捷回复，每行一条' }),
      '继续推进\n换个方案\n继续推进',
    ));
    await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '保存快捷回复' })));

    expect(patchPreferences).toHaveBeenLastCalledWith(
      { quick_replies: ['继续推进', '换个方案'] },
      'csrf-token',
    );
  });

  it('marks the notification inbox read and dismisses individual notifications', async () => {
    const markAllNotificationsRead = jest.fn(async () => ({ updated: 2 }));
    const dismissNotification = jest.fn(async () => ({ notification: notification({ status: 'dismissed' }), claimed: false }));
    const api = {
      dismissNotification,
      getLatestRelease: jest.fn(async () => ({ version: '1.0.2', source: 'github', downloadUrl: null })),
      getSettings: jest.fn(async () => settings()),
      listNotifications: jest.fn(async () => ({
        items: [
          notification(),
          notification({ notification_id: 'notification-2', title: '任务失败', source_type: 'job', source_id: 'job-1' }),
        ],
      })),
      markAllNotificationsRead,
      markNotificationRead: jest.fn(),
      patchPreferences: jest.fn(),
    };
    const renderer = await render(
      <ProfileScreen
        api={api as never}
        busy={false}
        csrfToken="csrf-token"
        error={null}
        notificationEnabled
        notificationPendingCount={2}
        notificationSyncing={false}
        onChangeServer={jest.fn(async () => undefined)}
        onEnableNotifications={jest.fn(async () => undefined)}
        onLogout={jest.fn(async () => undefined)}
        onOpenSession={jest.fn()}
        onOpenTask={jest.fn()}
        onRefreshNotifications={jest.fn(async () => undefined)}
        serverUrl="https://agenthub.example.com"
        user={{ email: 'owner@example.com', role: 'owner' } as never}
      />,
    );
    await settle();

    await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '打开通知收件箱' })));
    await settle();
    expect(renderedText(renderer)).toContain('需要选择部署方式');
    expect(renderedText(renderer)).toContain('任务失败');

    await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '全部通知标为已读' })));
    await settle();
    expect(markAllNotificationsRead).toHaveBeenCalledWith('csrf-token');
    expect(renderedText(renderer)).toContain('已读');

    await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '收起通知 任务失败' })));
    await settle();
    expect(dismissNotification).toHaveBeenCalledWith('notification-2', 'csrf-token');
    expect(renderedText(renderer)).not.toContain('任务失败');
  });

  it('opens a permission notification at its exact session approval', async () => {
    const markNotificationRead = jest.fn(async () => ({ notification: notification({ status: 'read' }), claimed: false }));
    const onOpenSession = jest.fn();
    const api = {
      dismissNotification: jest.fn(),
      getLatestRelease: jest.fn(async () => ({ version: '1.0.2', source: 'github', downloadUrl: null })),
      getSettings: jest.fn(async () => settings()),
      listNotifications: jest.fn(async () => ({ items: [notification()] })),
      markAllNotificationsRead: jest.fn(),
      markNotificationRead,
      patchPreferences: jest.fn(),
    };
    const renderer = await render(
      <ProfileScreen
        api={api as never}
        busy={false}
        csrfToken="csrf-token"
        error={null}
        notificationEnabled
        notificationPendingCount={1}
        notificationSyncing={false}
        onChangeServer={jest.fn(async () => undefined)}
        onEnableNotifications={jest.fn(async () => undefined)}
        onLogout={jest.fn(async () => undefined)}
        onOpenSession={onOpenSession}
        onOpenTask={jest.fn()}
        onRefreshNotifications={jest.fn(async () => undefined)}
        serverUrl="https://agenthub.example.com"
        user={{ email: 'owner@example.com', role: 'owner' } as never}
      />,
    );
    await settle();

    await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '打开通知收件箱' })));
    await settle();
    await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '打开通知 需要选择部署方式' })));
    await settle();

    expect(markNotificationRead).toHaveBeenCalledWith('notification-1', 'csrf-token');
    expect(onOpenSession).toHaveBeenCalledWith('session-1', 'permission-1');
  });

  it('provides an always-available direct client download in ProfileScreen without double-fetching controlled release state', async () => {
    const openSpy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);
    const getLatestRelease = jest.fn();
    const onCheckRelease = jest.fn(async () => undefined);
    const api = {
      dismissNotification: jest.fn(),
      getLatestRelease,
      getSettings: jest.fn(async () => settings()),
      listNotifications: jest.fn(async () => ({ items: [] })),
      markAllNotificationsRead: jest.fn(),
      markNotificationRead: jest.fn(),
      patchPreferences: jest.fn(),
    };

    try {
      const renderer = await render(
        <ProfileScreen
          api={api as never}
          busy={false}
          csrfToken="csrf-token"
          error={null}
          notificationEnabled
          notificationPendingCount={0}
          notificationSyncing={false}
          onChangeServer={jest.fn(async () => undefined)}
          onCheckRelease={onCheckRelease}
          onEnableNotifications={jest.fn(async () => undefined)}
          onLogout={jest.fn(async () => undefined)}
          onOpenSession={jest.fn()}
          onOpenTask={jest.fn()}
          onRefreshNotifications={jest.fn(async () => undefined)}
          release={{
            version: 'v1.0.2',
            publishedAt: '2026-12-03T05:00:00Z',
            releaseUrl: 'https://agenthub.example.com/updates/',
            downloadUrl: 'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
            source: 'server',
          }}
          releaseBusy={false}
          serverUrl="https://agenthub.example.com"
          user={{ email: 'owner@example.com', role: 'owner' } as never}
        />,
      );
      await settle();

      expect(getLatestRelease).not.toHaveBeenCalled();
      await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '检查原生 APK 更新' })));
      expect(onCheckRelease).toHaveBeenCalledTimes(1);

      await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '下载最新客户端' })));
      expect(openSpy).toHaveBeenCalledWith(
        'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      );
    } finally {
      openSpy.mockRestore();
    }
  });

  it('auto-checks updates on MainTabs mount and shows a dismissible top update banner when a newer release exists', async () => {
    const openSpy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);
    const getLatestRelease = jest.fn(async () => ({
      version: 'v1.4.1',
      publishedAt: '2026-12-03T05:00:00Z',
      releaseUrl: 'https://agenthub.example.com/updates/',
      downloadUrl: 'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      source: 'server' as const,
    }));
    const api = {
      getLatestRelease,
      listSessions: jest.fn(async () => ({ items: [] })),
      listWorkers: jest.fn(async () => ({ items: [] })),
      listTasks: jest.fn(async () => ({ items: [] })),
      listPermissions: jest.fn(async () => ({ items: [] })),
      listJobs: jest.fn(async () => ({ items: [] })),
      listNotifications: jest.fn(async () => ({ items: [] })),
      getSettings: jest.fn(async () => settings()),
    };

    try {
      const renderer = await render(
        <MainTabs
          api={api as never}
          busy={false}
          csrfToken="csrf-token"
          error={null}
          onChangeServer={jest.fn(async () => undefined)}
          onLogout={jest.fn(async () => undefined)}
          onRequestError={jest.fn()}
          serverUrl="https://agenthub.example.com"
          user={{ id: 'user-1', email: 'owner@example.com', role: 'owner' } as never}
        />,
      );
      await settle();

      expect(getLatestRelease).toHaveBeenCalledTimes(1);
      expect(renderedText(renderer)).toContain('发现新版本 v1.4.1');

      await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '下载最新客户端' })));
      expect(openSpy).toHaveBeenCalledWith(
        'https://agenthub.example.com/downloads/agenthub-native-android-release.apk',
      );

      await act(async () => press(renderer.root.findByProps({ accessibilityLabel: '关闭更新提示' })));
      expect(renderedText(renderer)).not.toContain('发现新版本 v1.4.1');
    } finally {
      openSpy.mockRestore();
    }
  });
});

describe('native hosted work', () => {
  const hostedStatus = {
    enabled: true,
    registration_enabled: true,
    cloud_enabled: true,
    verification_required: true,
  };

  function hostedApi(status = hostedStatus) {
    return {
      getHostedStatus: jest.fn(async () => status),
      getCloudUsage: jest.fn(async () => ({ turns_used: 1, turn_limit: 10 })),
      getCloudRuntime: jest.fn(async () => ({ enabled: true, lease: null })),
      listCloudThreads: jest.fn(async () => ({ threads: [] })),
      getCloudThread: jest.fn(async () => ({ thread_id: 'th1', title: '工作', turns: [] as unknown[] })),
      createCloudThread: jest.fn(async () => ({ thread_id: 'th1', title: '工作' })),
      sendCloudTurn: jest.fn(async (_id: string, _text: string, _key: string, _csrf: string) => ({
        thread_id: 'th1', title: '工作', turns: [] as unknown[],
      })),
      getLatestRelease: jest.fn(async () => ({
        version: 'v1.0.2',
        publishedAt: null,
        releaseUrl: 'https://cloud.agenthub-fixture.dev/updates/',
        downloadUrl: 'https://cloud.agenthub-fixture.dev/downloads/agenthub-native-android-release.apk',
        source: 'server' as const,
      })),
      listSessions: jest.fn(async () => ({ items: [] })),
      listWorkers: jest.fn(async () => ({ items: [] })),
      listTasks: jest.fn(async () => ({ items: [] })),
      listPermissions: jest.fn(async () => ({ items: [] })),
      listJobs: jest.fn(async () => ({ items: [] })),
      listNotifications: jest.fn(async () => ({ items: [] })),
      getSettings: jest.fn(async () => settings()),
    };
  }

  async function renderTabs(api: ReturnType<typeof hostedApi>, hostedConsoleUrl?: string) {
    const renderer = await render(
      <MainTabs
        api={api as never}
        busy={false}
        csrfToken="csrf-token"
        error={null}
        hostedConsoleUrl={hostedConsoleUrl}
        onChangeServer={jest.fn(async () => undefined)}
        onLogout={jest.fn(async () => undefined)}
        onRequestError={jest.fn()}
        serverUrl="https://cloud.agenthub-fixture.dev"
        user={{ id: 'user-9', email: 'new@example.com', role: 'owner' } as never}
      />,
    );
    await act(async () => {
      for (let tick = 0; tick < 10; tick += 1) await Promise.resolve();
    });
    return renderer;
  }

  it('starts a native cloud task only on Send and continues in the same thread without a browser', async () => {
    const SecureStore = jest.requireMock('expo-secure-store') as { setItemAsync: jest.Mock };
    const openSpy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);

    try {
      const api = hostedApi();
      const completed = { thread_id: 'th1', title: '工作', turns: [
        { turn_id: 'first', request_key: 'first', text: '查项目', status: 'completed', answer: '暂无项目', context_available: true,
          inference: { source: { model: 'Qwen3-8B' } } },
      ] };
      api.getCloudThread.mockResolvedValue(completed);
      api.sendCloudTurn.mockResolvedValue(completed);
      const renderer = await renderTabs(api, 'https://cloud.agenthub-fixture.dev');
      expect(renderedText(renderer)).toContain('开始第一项工作');
      expect(renderedText(renderer)).toContain('无需自建 Worker');

      const button = (accessibilityLabel: string) => renderer.root.findByProps({ accessibilityLabel });
      await act(async () => press(button('发起云端任务')));
      expect(renderedText(renderer)).toContain('本期已用 1 / 10 轮');
      await act(async () => changeText(button('描述云端任务'), '查项目'));
      expect(api.createCloudThread).not.toHaveBeenCalled();
      expect(api.sendCloudTurn).not.toHaveBeenCalled();
      await act(async () => { press(button('发送')); press(button('发送')); });
      expect(api.sendCloudTurn).toHaveBeenCalledTimes(1);
      expect(api.sendCloudTurn).toHaveBeenCalledWith('th1', '查项目', expect.stringMatching(/^native-cloud-/), 'csrf-token');
      expect(renderedText(renderer)).toContain('暂无项目');
      expect(renderedText(renderer)).toContain('Qwen3-8B');
      await act(async () => changeText(button('描述云端任务'), '再查一次'));
      await act(async () => press(button('发送')));
      expect(api.createCloudThread).toHaveBeenCalledTimes(1);
      expect(api.sendCloudTurn).toHaveBeenCalledTimes(2);
      expect(api.sendCloudTurn.mock.calls[0]?.[2]).not.toEqual(api.sendCloudTurn.mock.calls[1]?.[2]);
      expect(openSpy).not.toHaveBeenCalled();
      await act(async () => press(button('关闭')));
      expect(renderedText(renderer)).not.toContain('开始第一项工作');
      expect(SecureStore.setItemAsync).toHaveBeenCalledWith(
        'agenthub.hosted-start-dismissed.v1',
        '1',
        expect.anything(),
      );
    } finally {
      openSpy.mockRestore();
    }
  });

  it('reuses the key after a lost response and hides data on revoked access', async () => {
    const api = hostedApi();
    api.sendCloudTurn.mockRejectedValueOnce(new Error('offline'));
    const renderer = await renderTabs(api, 'https://cloud.agenthub-fixture.dev');
    const button = (accessibilityLabel: string) => renderer.root.findByProps({ accessibilityLabel });
    await act(async () => press(button('发起云端任务')));
    await act(async () => changeText(button('描述云端任务'), '任务'));
    await act(async () => press(button('发送')));
    expect(renderedText(renderer)).toContain('检查网络');
    const hidden = { thread_id: 'th1', title: '工作', turns: [
      { turn_id: '1', request_key: '1', status: 'completed', text: 'private question', answer: 'private answer', context_available: false },
    ] };
    api.sendCloudTurn.mockResolvedValue(hidden);
    api.getCloudThread.mockResolvedValue(hidden);
    await act(async () => press(button('发送')));
    expect(api.sendCloudTurn.mock.calls[1]).toEqual(api.sendCloudTurn.mock.calls[0]);
    expect(api.createCloudThread).toHaveBeenCalledTimes(1);
    expect(renderedText(renderer)).toContain('回答已隐藏');
    expect(renderedText(renderer)).not.toContain('private');
  });

  it('stays out of the way for self-hosted servers and when cloud execution is not offered', async () => {
    const selfHosted = hostedApi();
    const selfHostedRenderer = await renderTabs(selfHosted);
    expect(renderedText(selfHostedRenderer)).not.toContain('开始第一项工作');
    expect(selfHosted.getHostedStatus).not.toHaveBeenCalled();

    const withoutCloud = await renderTabs(hostedApi({ ...hostedStatus, cloud_enabled: false }), 'https://cloud.agenthub-fixture.dev');
    expect(renderedText(withoutCloud)).not.toContain('开始第一项工作');
  });

  it('does not bring the card back after the user dismissed it', async () => {
    const SecureStore = jest.requireMock('expo-secure-store') as { getItemAsync: jest.Mock };
    SecureStore.getItemAsync.mockImplementation(async (key: string) => (
      key === 'agenthub.hosted-start-dismissed.v1' ? '1' : null
    ));

    try {
      const renderer = await renderTabs(hostedApi(), 'https://cloud.agenthub-fixture.dev');
      expect(renderedText(renderer)).not.toContain('开始第一项工作');
    } finally {
      SecureStore.getItemAsync.mockImplementation(async () => null);
    }
  });

  it('keeps the web console reachable from the profile of a hosted account', async () => {
    const openSpy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);
    const api = {
      dismissNotification: jest.fn(),
      getLatestRelease: jest.fn(async () => ({ version: '1.0.2', source: 'github', downloadUrl: null })),
      getSettings: jest.fn(async () => settings()),
      listNotifications: jest.fn(async () => ({ items: [] })),
      markAllNotificationsRead: jest.fn(),
      markNotificationRead: jest.fn(),
      patchPreferences: jest.fn(),
    };
    const profileProps = {
      api: api as never,
      busy: false,
      csrfToken: 'csrf-token',
      error: null,
      notificationEnabled: true,
      notificationPendingCount: 0,
      notificationSyncing: false,
      onChangeServer: jest.fn(async () => undefined),
      onEnableNotifications: jest.fn(async () => undefined),
      onLogout: jest.fn(async () => undefined),
      onOpenSession: jest.fn(),
      onOpenTask: jest.fn(),
      onRefreshNotifications: jest.fn(async () => undefined),
      serverUrl: 'https://cloud.agenthub-fixture.dev',
      user: { email: 'new@example.com', role: 'owner' } as never,
    };

    try {
      const hosted = await render(<ProfileScreen {...profileProps} hostedConsoleUrl="https://cloud.agenthub-fixture.dev" />);
      await settle();
      await act(async () => press(hosted.root.findByProps({ accessibilityLabel: '在浏览器打开网页控制台' })));
      expect(openSpy).toHaveBeenCalledWith('https://cloud.agenthub-fixture.dev/?mode=login');
      expect(renderedText(hosted)).toContain('更换服务器');

      const selfHosted = await render(<ProfileScreen {...profileProps} />);
      await settle();
      expect(renderedText(selfHosted)).not.toContain('网页控制台');
    } finally {
      openSpy.mockRestore();
    }
  });
});
