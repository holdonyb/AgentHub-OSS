import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ComponentProps, FormEvent } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentHubApiError } from '@agenthub/client-core';
import { clearActiveSpace } from '../../api';
import { AuthEntry } from './AuthEntry';
import { RegistrationLoadError, SELF_HOSTED_STATUS, type HostedProbe, type HostedRegistration, type HostedStatus } from './hostedApi';

const EMAIL = 'new.member@example.test';
const PASSWORD = 'Synthetic Passphrase 2026';

function hosted(overrides: Partial<HostedStatus> = {}): HostedProbe {
  return { state: 'ready', status: { enabled: true, registration_enabled: true, cloud_enabled: true, verification_required: true, ...overrides } };
}

function renderEntry(props: Partial<ComponentProps<typeof AuthEntry>> = {}) {
  const onLogin = vi.fn((event: FormEvent<HTMLFormElement>) => event.preventDefault());
  const onRegister = vi.fn(async (_input: HostedRegistration) => undefined);
  const onRetryProbe = vi.fn();
  const base: ComponentProps<typeof AuthEntry> = {
    locale: 'zh-CN',
    brandMark: () => null,
    probe: hosted(),
    onRetryProbe,
    requestedMode: null,
    signingIn: false,
    authError: '',
    onLogin,
    onRegister,
  };
  const view = render(<AuthEntry {...base} {...props} />);
  return { view, base, onLogin, onRegister, onRetryProbe };
}

beforeEach(() => {
  clearActiveSpace();
  vi.stubGlobal('fetch', vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => new Response('{}')));
});
afterEach(() => {
  window.history.replaceState({}, '', '/');
  vi.unstubAllGlobals();
});

describe('account entry on a self-hosted server', () => {
  it('offers sign-in only and keeps the established fields', () => {
    const { onLogin } = renderEntry({ probe: { state: 'ready', status: SELF_HOSTED_STATUS } });
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: 'owner@example.test' } });
    fireEvent.change(screen.getByLabelText('密码'), { target: { value: 'synthetic-secret' } });
    fireEvent.click(screen.getByRole('button', { name: '登录' }));
    expect(onLogin).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    for (const provider of ['Codex', 'Claude', 'Antigravity', 'Grok', 'DeepSeek', 'Gemini', 'AOAP']) {
      expect(screen.getByText(provider)).toBeInTheDocument();
    }
  });

  it('explains a requested sign-up it cannot offer and falls back to sign-in', () => {
    renderEntry({ probe: { state: 'ready', status: SELF_HOSTED_STATUS }, requestedMode: 'register' });
    expect(screen.getByRole('status')).toHaveTextContent('由团队自行部署');
    expect(screen.getByRole('button', { name: '登录' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '发送验证码' })).not.toBeInTheDocument();
  });

  it('stays a plain sign-in page when the capability was never probed', () => {
    renderEntry({ probe: { state: 'idle' }, requestedMode: 'register' });
    expect(screen.getByRole('button', { name: '登录' })).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument();
  });
});

describe('account entry on a hosted server', () => {
  it('opens sign-in for a normal arrival and offers sign-up next to it', () => {
    renderEntry();
    expect(screen.getByRole('tab', { name: '登录' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: '注册' })).toHaveAttribute('aria-selected', 'false');
    expect(screen.getByRole('button', { name: '登录' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('直接开始第一项工作');
    expect(screen.queryByText('Antigravity')).not.toBeInTheDocument();
  });

  it('opens the entry the website link asked for and mirrors tab changes in the address', () => {
    renderEntry({ requestedMode: 'register' });
    expect(screen.getByRole('tab', { name: '注册' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('button', { name: '发送验证码' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: '登录' }));
    expect(screen.getByRole('button', { name: '登录' })).toBeInTheDocument();
    expect(window.location.search).toBe('?mode=login');

    fireEvent.keyDown(screen.getByRole('tablist'), { key: 'ArrowRight' });
    expect(screen.getByRole('tab', { name: '注册' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: '注册' })).toHaveFocus();
    expect(window.location.search).toBe('?mode=register');
  });

  it('confirms the requested sign-up before showing a form, without flashing sign-in', () => {
    const { view, base } = renderEntry({ probe: { state: 'loading' }, requestedMode: 'register' });
    expect(screen.getByRole('status')).toHaveTextContent('正在确认注册入口');
    expect(screen.queryByLabelText('密码')).not.toBeInTheDocument();
    view.rerender(<AuthEntry {...base} requestedMode="register" probe={hosted()} />);
    expect(screen.getByRole('heading', { name: '创建账号' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '发送验证码' })).toBeInTheDocument();
  });

  it('explains closed registration and keeps sign-in available', () => {
    renderEntry({ probe: hosted({ registration_enabled: false }), requestedMode: 'register' });
    expect(screen.getByRole('status')).toHaveTextContent('当前暂未开放自助注册');
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '登录' })).toBeInTheDocument();
  });

  it('offers a retry when the entry cannot be confirmed', () => {
    const { onRetryProbe } = renderEntry({ probe: { state: 'unreachable' }, requestedMode: 'register' });
    expect(screen.getByRole('status')).toHaveTextContent('暂时无法确认注册入口');
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(onRetryProbe).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: '登录' })).toBeInTheDocument();
  });

  it('verifies the email first, then creates the account with the emailed code', async () => {
    const { onRegister } = renderEntry({ requestedMode: 'register' });
    expect(screen.queryByLabelText('设置密码')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: `  ${EMAIL} ` } });
    fireEvent.click(screen.getByRole('button', { name: '发送验证码' }));

    const code = await screen.findByLabelText('邮件验证码');
    const request = vi.mocked(fetch).mock.calls[0];
    expect(request[0]).toBe('/api/auth/register/request');
    expect(JSON.parse(String(request[1]?.body))).toEqual({ email: EMAIL });
    // The confirmation never states whether the address already has an account.
    expect(screen.getByRole('status')).toHaveTextContent(`如果 ${EMAIL} 可以注册`);
    expect(screen.getByRole('button', { name: /重新发送验证码（\d+ 秒后可用）/ })).toBeDisabled();
    await waitFor(() => expect(code).toHaveFocus());

    fireEvent.change(code, { target: { value: ' 482913 ' } });
    fireEvent.change(screen.getByLabelText('设置密码'), { target: { value: PASSWORD } });
    fireEvent.click(screen.getByRole('button', { name: '创建账号' }));
    await waitFor(() => expect(onRegister).toHaveBeenCalledTimes(1));
    expect(onRegister).toHaveBeenCalledWith({ email: EMAIL, password: PASSWORD, code: '482913' });
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1);
  });

  it('lets the member correct the address, sending a new code only for a different address', async () => {
    renderEntry({ requestedMode: 'register' });
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: EMAIL } });
    fireEvent.click(screen.getByRole('button', { name: '发送验证码' }));
    await screen.findByLabelText('邮件验证码');
    fireEvent.click(screen.getByRole('button', { name: '更换邮箱' }));
    expect(screen.getByLabelText('邮箱')).toHaveValue(EMAIL);
    expect(screen.queryByLabelText('邮件验证码')).not.toBeInTheDocument();

    // Going forward with the same address does not send a second code within the cooldown.
    fireEvent.click(screen.getByRole('button', { name: '发送验证码' }));
    await screen.findByLabelText('邮件验证码');
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: '更换邮箱' }));
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: 'corrected@example.test' } });
    fireEvent.click(screen.getByRole('button', { name: '发送验证码' }));
    await screen.findByLabelText('邮件验证码');
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(2);
    expect(JSON.parse(String(vi.mocked(fetch).mock.calls[1][1]?.body))).toEqual({ email: 'corrected@example.test' });
    expect(screen.getByRole('status')).toHaveTextContent('如果 corrected@example.test 可以注册');
  });

  it('keeps a local username separate from verified email identities', async () => {
    const { onRegister } = renderEntry({ probe: hosted({ verification_required: false, username_registration: true }), requestedMode: 'register' });
    fireEvent.change(screen.getByLabelText('用户名'), { target: { value: EMAIL } });
    fireEvent.change(screen.getByLabelText('设置密码'), { target: { value: PASSWORD } });
    fireEvent.click(screen.getByRole('button', { name: '创建账号' }));
    expect(onRegister).not.toHaveBeenCalled();
    expect(screen.getByText(/用户名需以英文字母开头/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('用户名'), { target: { value: 'alice_h' } });
    fireEvent.click(screen.getByRole('button', { name: '创建账号' }));
    await waitFor(() => expect(onRegister).toHaveBeenCalledWith({ username: 'alice_h', password: PASSWORD }));
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it('creates the account in one step when verification is not required', async () => {
    const { onRegister } = renderEntry({ probe: hosted({ verification_required: false }), requestedMode: 'register' });
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: EMAIL } });
    fireEvent.change(screen.getByLabelText('设置密码'), { target: { value: PASSWORD } });
    fireEvent.click(screen.getByRole('button', { name: '创建账号' }));
    await waitFor(() => expect(onRegister).toHaveBeenCalledTimes(1));
    expect(onRegister.mock.calls[0][0]).toStrictEqual({ email: EMAIL, password: PASSWORD });
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it('keeps a short password on the page instead of sending it', async () => {
    const { onRegister } = renderEntry({ probe: hosted({ verification_required: false }), requestedMode: 'register' });
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: EMAIL } });
    fireEvent.change(screen.getByLabelText('设置密码'), { target: { value: 'too short' } });
    fireEvent.submit(screen.getByRole('button', { name: '创建账号' }).closest('form')!);
    expect(await screen.findByRole('alert')).toHaveTextContent('密码至少需要 12 位');
    expect(onRegister).not.toHaveBeenCalled();
  });

  it('rejects an address that cannot receive mail before asking the server', async () => {
    renderEntry({ requestedMode: 'register' });
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: 'not-an-address' } });
    fireEvent.submit(screen.getByRole('button', { name: '发送验证码' }).closest('form')!);
    expect(await screen.findByRole('alert')).toHaveTextContent('请填写可以正常接收邮件的邮箱地址');
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it('reports throttling when a code is requested too often and stays on the same step', async () => {
    vi.mocked(fetch).mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'Rate limit exceeded', code: 'RATE_LIMITED' }), { status: 429 }));
    renderEntry({ requestedMode: 'register' });
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: EMAIL } });
    fireEvent.click(screen.getByRole('button', { name: '发送验证码' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('操作太频繁');
    expect(screen.queryByText('Rate limit exceeded')).not.toBeInTheDocument();
    expect(screen.getByLabelText('邮箱')).toHaveValue(EMAIL);
    expect(screen.queryByLabelText('邮件验证码')).not.toBeInTheDocument();
  });

  it('explains a wrong code without exposing server text and keeps the entries for another try', async () => {
    const onRegister = vi.fn(async (_input: HostedRegistration) => {
      throw new AgentHubApiError({ status: 400, code: 'REGISTRATION_CODE_INVALID', message: 'private raw server data' });
    });
    renderEntry({ requestedMode: 'register', onRegister });
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: EMAIL } });
    fireEvent.click(screen.getByRole('button', { name: '发送验证码' }));
    fireEvent.change(await screen.findByLabelText('邮件验证码'), { target: { value: '000000' } });
    fireEvent.change(screen.getByLabelText('设置密码'), { target: { value: PASSWORD } });
    fireEvent.click(screen.getByRole('button', { name: '创建账号' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('验证码不正确或已过期');
    expect(screen.queryByText('private raw server data')).not.toBeInTheDocument();
    expect(screen.getByLabelText('邮件验证码')).toHaveValue('000000');
    expect(screen.getByLabelText('设置密码')).toHaveValue(PASSWORD);
    expect(screen.getByRole('button', { name: '创建账号' })).toBeEnabled();
  });

  it('sends an existing member to sign-in with the address carried over', async () => {
    const onRegister = vi.fn(async (_input: HostedRegistration) => {
      throw new AgentHubApiError({ status: 409, code: 'EMAIL_ALREADY_REGISTERED', message: 'exists' });
    });
    renderEntry({ probe: hosted({ verification_required: false }), requestedMode: 'register', onRegister });
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: EMAIL } });
    fireEvent.change(screen.getByLabelText('设置密码'), { target: { value: PASSWORD } });
    fireEvent.click(screen.getByRole('button', { name: '创建账号' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('这个邮箱已有账号');
    fireEvent.click(screen.getByRole('button', { name: '去登录' }));
    expect(screen.getByRole('tab', { name: '登录' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByLabelText('邮箱')).toHaveValue(EMAIL);
    expect(screen.getByLabelText('密码')).toHaveValue('');
    expect(window.location.search).toBe('?mode=login');
  });

  it('continues with sign-in when the account exists but the workspace did not load', async () => {
    const onRegister = vi.fn(async (_input: HostedRegistration) => { throw new RegistrationLoadError(); });
    renderEntry({ probe: hosted({ verification_required: false }), requestedMode: 'register', onRegister });
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: EMAIL } });
    fireEvent.change(screen.getByLabelText('设置密码'), { target: { value: PASSWORD } });
    fireEvent.click(screen.getByRole('button', { name: '创建账号' }));
    expect(await screen.findByRole('status')).toHaveTextContent('账号已创建');
    expect(screen.getByLabelText('邮箱')).toHaveValue(EMAIL);
    expect(screen.getByRole('button', { name: '登录' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('reveals the password on request without renaming the field', () => {
    renderEntry({ probe: hosted({ verification_required: false }), requestedMode: 'register' });
    const password = screen.getByLabelText('设置密码');
    expect(password).toHaveAttribute('type', 'password');
    expect(password).toHaveAttribute('autocomplete', 'new-password');
    fireEvent.click(screen.getByRole('button', { name: '显示密码' }));
    expect(screen.getByLabelText('设置密码')).toHaveAttribute('type', 'text');
    expect(screen.getByRole('button', { name: '隐藏密码' })).toHaveAttribute('aria-pressed', 'true');
  });
});
