import type { ReactElement } from 'react';
import { AgentHubApiError, type FetchLike } from '@agenthub/client-core';
import type { NativeHostedStatus } from '../api/mobileApi';
import type { HostedAccess } from './HostedRegisterForm';
import { LoginScreen } from './LoginScreen';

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

const openHosted: NativeHostedStatus = {
  enabled: true,
  registration_enabled: true,
  cloud_enabled: true,
  verification_required: true,
};

function jsonResponse(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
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

async function settle(): Promise<void> {
  await act(async () => {
    for (let tick = 0; tick < 8; tick += 1) await Promise.resolve();
  });
}

function hostedAccess(overrides: Partial<HostedAccess> = {}): jest.Mocked<HostedAccess> {
  return {
    initialMode: 'register',
    loadStatus: jest.fn(async () => openHosted),
    requestCode: jest.fn(async () => undefined),
    register: jest.fn(async () => undefined),
    ...overrides,
  } as jest.Mocked<HostedAccess>;
}

async function renderHosted(hosted: HostedAccess, onChangeServer = jest.fn(async () => undefined)) {
  const onLogin = jest.fn(async () => undefined);
  const fetcher = jest
    .fn<ReturnType<FetchLike>, Parameters<FetchLike>>()
    .mockResolvedValue(jsonResponse({ version: '1.4.0', tag: 'v1.4.0' }));
  let renderer!: TestRenderer;
  await act(async () => {
    renderer = create(
      <LoginScreen
        busy={false}
        error={null}
        fetcher={fetcher}
        hosted={hosted}
        onChangeServer={onChangeServer}
        onLogin={onLogin}
        serverUrl="https://cloud.agenthub-fixture.dev"
      />,
    );
  });
  mounted.push(renderer);
  await settle();
  return { renderer, onLogin, onChangeServer };
}

async function type(renderer: TestRenderer, accessibilityLabel: string, value: string): Promise<void> {
  await act(async () => {
    (renderer.root.findByProps({ accessibilityLabel }).props.onChangeText as (text: string) => void)(value);
  });
}

async function press(renderer: TestRenderer, accessibilityLabel: string): Promise<void> {
  await act(async () => {
    (renderer.root.findByProps({ accessibilityLabel }).props.onPress as () => void)();
  });
  await settle();
}

afterEach(async () => {
  await act(async () => {
    for (const renderer of mounted.splice(0)) renderer.unmount();
  });
});

describe('hosted first-use entry on the native login screen', () => {
  it('opens registration first on a fresh hosted install and keeps the update path', async () => {
    const { renderer } = await renderHosted(hostedAccess());
    const text = renderedText(renderer);

    expect(text).toContain('创建账号，开始第一项工作');
    expect(text).toContain('AgentHub 云端');
    expect(text).toContain('https://cloud.agenthub-fixture.dev');
    expect(text).toContain('注册并开始使用');
    expect(text).toContain('云端执行机会在你发出任务时按需启动');
    expect(text).not.toContain('登录你的控制平面');
    expect(text).toContain('当前版本 v1.4.0');
    expect(renderer.root.findAllByProps({ accessibilityLabel: '检查更新' })).not.toHaveLength(0);
  });

  it('verifies the email, then registers with the code in the request body only', async () => {
    const hosted = hostedAccess();
    const { renderer } = await renderHosted(hosted);

    await press(renderer, '获取邮箱验证码');
    expect(hosted.requestCode).not.toHaveBeenCalled();

    await type(renderer, '注册邮箱', ' new@example.com ');
    await press(renderer, '获取邮箱验证码');
    expect(hosted.requestCode).toHaveBeenCalledWith('new@example.com');
    expect(renderedText(renderer)).toContain('如果 new@example.com 可以注册，验证码会在几分钟内送达。');
    expect(renderedText(renderer)).toContain('60 秒后可重发');

    await press(renderer, '获取邮箱验证码');
    expect(hosted.requestCode).toHaveBeenCalledTimes(1);

    await type(renderer, '邮箱验证码', ' 482913 ');
    await type(renderer, '设置密码', 'too-short');
    await press(renderer, '注册并开始使用');
    expect(hosted.register).not.toHaveBeenCalled();

    await type(renderer, '设置密码', 'correct horse battery');
    await press(renderer, '注册并开始使用');
    expect(hosted.register).toHaveBeenCalledWith({
      email: 'new@example.com',
      password: 'correct horse battery',
      code: '482913',
    });
  });

  it('waits as long as the hosted service asks before offering another code', async () => {
    const hosted = hostedAccess({ requestCode: jest.fn(async () => ({ resend_after_seconds: 45 })) });
    const { renderer } = await renderHosted(hosted);

    await type(renderer, '注册邮箱', 'new@example.com');
    await press(renderer, '获取邮箱验证码');

    expect(renderedText(renderer)).toContain('45 秒后可重发');
  });

  it('registers a username without claiming a mailbox', async () => {
    const hosted = hostedAccess({
      loadStatus: jest.fn(async () => ({ ...openHosted, verification_required: false, username_registration: true })),
    });
    const { renderer } = await renderHosted(hosted);
    expect(renderer.root.findAllByProps({ accessibilityLabel: '获取邮箱验证码' })).toHaveLength(0);
    await type(renderer, '注册用户名', 'test_user');
    await type(renderer, '设置密码', 'correct horse battery');
    await press(renderer, '注册并开始使用');
    expect(hosted.register).toHaveBeenCalledWith({ username: 'test_user', password: 'correct horse battery' });
  });

  it('skips the code step when the server does not require verification', async () => {
    const hosted = hostedAccess({
      loadStatus: jest.fn(async () => ({ ...openHosted, verification_required: false, cloud_enabled: false })),
    });
    const { renderer } = await renderHosted(hosted);

    expect(renderer.root.findAllByProps({ accessibilityLabel: '获取邮箱验证码' })).toHaveLength(0);
    expect(renderedText(renderer)).toContain('注册后会自动为你准备个人空间。');
    expect(renderedText(renderer)).not.toContain('云端执行机');
    await type(renderer, '注册邮箱', 'new@example.com');
    await type(renderer, '设置密码', 'correct horse battery');
    await press(renderer, '注册并开始使用');

    expect(hosted.register).toHaveBeenCalledWith({ email: 'new@example.com', password: 'correct horse battery' });
  });

  it('explains a rejected registration in plain language and stays on the form', async () => {
    const hosted = hostedAccess({
      register: jest.fn(async () => {
        throw new AgentHubApiError({ status: 400, code: 'INVALID_VERIFICATION_CODE', message: 'Invalid code' });
      }),
    });
    const { renderer } = await renderHosted(hosted);

    await type(renderer, '注册邮箱', 'new@example.com');
    await type(renderer, '邮箱验证码', '000000');
    await type(renderer, '设置密码', 'correct horse battery');
    await press(renderer, '注册并开始使用');

    const text = renderedText(renderer);
    expect(text).toContain('验证码不正确或已过期，请重新获取');
    expect(text).not.toContain('Invalid code');
    expect(text).toContain('注册并开始使用');
  });

  it('falls back to sign-in with a clear note when registration is closed or hosted mode is off', async () => {
    for (const status of [
      { ...openHosted, registration_enabled: false },
      { enabled: false, registration_enabled: false, cloud_enabled: false, verification_required: true },
    ]) {
      const { renderer, onLogin } = await renderHosted(hostedAccess({ loadStatus: jest.fn(async () => status) }));
      const text = renderedText(renderer);

      expect(text).toContain('登录后继续你的工作');
      expect(text).toContain('当前暂未开放注册，已有账号可直接登录。');
      expect(text).not.toContain('注册并开始使用');
      expect(renderer.root.findAllByProps({ accessibilityLabel: '注册新账号' })).toHaveLength(0);
      expect(onLogin).not.toHaveBeenCalled();
    }
  });

  it('offers a retry when the hosted service cannot be reached and still allows sign-in', async () => {
    const loadStatus = jest
      .fn<Promise<NativeHostedStatus>, []>()
      .mockRejectedValueOnce(new Error('无法连接服务器，请检查网络或服务器地址后重试。'))
      .mockResolvedValueOnce(openHosted);
    const { renderer } = await renderHosted(hostedAccess({ loadStatus }));

    expect(renderedText(renderer)).toContain('暂时无法连接 AgentHub 云端，请检查网络后重试。');
    expect(renderer.root.findAllByProps({ accessibilityLabel: '登录已有账号' })).not.toHaveLength(0);

    await press(renderer, '重新连接 AgentHub 云端');
    expect(loadStatus).toHaveBeenCalledTimes(2);
    expect(renderedText(renderer)).toContain('注册并开始使用');
  });

  it('starts returning users on sign-in and lets them switch to registration', async () => {
    const { renderer } = await renderHosted(hostedAccess({ initialMode: 'login' }));

    expect(renderedText(renderer)).toContain('登录后继续你的工作');
    expect(renderedText(renderer)).not.toContain('注册并开始使用');

    await press(renderer, '注册新账号');
    expect(renderedText(renderer)).toContain('注册并开始使用');
  });

  it('keeps the manual self-hosted path one tap away', async () => {
    const onChangeServer = jest.fn(async () => undefined);
    const { renderer } = await renderHosted(hostedAccess(), onChangeServer);

    await press(renderer, '改用自托管服务器');
    expect(onChangeServer).toHaveBeenCalledTimes(1);
  });
});
