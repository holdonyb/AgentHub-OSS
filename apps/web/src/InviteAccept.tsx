import { useState, type FormEvent } from 'react';
import { apiPost, clearActiveSpace, clearLocalSignOut, setAuthenticatedSpace } from './api';
import { pickLocale, type LocaleCode } from './i18n';
import type { SpaceSummary } from './SpaceSwitcher';

export function captureInviteToken(): string | null {
  const token = new URLSearchParams(window.location.hash.slice(1)).get('token') ?? new URLSearchParams(window.location.search).get('token');
  window.history.replaceState(window.history.state, '', window.location.pathname);
  return token;
}

export function InviteAccept({ token, navigate = () => window.location.replace('/') }: { token: string | null; navigate?: () => void }) {
  const [locale] = useState<LocaleCode>(() => {
    try {
      const value = localStorage.getItem('agenthub.locale');
      return value === 'en-US' || value === 'zh-TW' ? value : 'zh-CN';
    } catch { return 'zh-CN'; }
  });
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [accepted, setAccepted] = useState(false);
  const copy = (zh: string, en: string) => pickLocale(locale, zh, en);
  const unsupported = Boolean(window.AgentHubAndroid);

  async function accept(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || busy || unsupported) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    setBusy(true);
    setError('');
    clearActiveSpace();
    try {
      const result = await apiPost<{ space: SpaceSummary | null }>('/api/invites/accept', {
        invite_token: token,
        email: String(fields.get('email') ?? '').trim(),
        password: String(fields.get('password') ?? ''),
      });
      form.reset();
      if (!result.space?.space_id) throw new Error('Missing accepted space');
      setAuthenticatedSpace(result.space.space_id);
      clearLocalSignOut();
      setAccepted(true);
      navigate();
    } catch (cause) {
      const code = (cause as { code?: string }).code;
      setError(code === 'INVITE_INVALID'
        ? copy('邀请已失效或已被使用，请联系邀请人获取新链接。', 'This invitation has expired or was already used. Ask the sender for a new link.')
        : code === 'BAD_CREDENTIALS'
          ? copy('请使用该账号当前的密码。', 'Use the current password for this account.')
          : code === 'INVITE_EMAIL_MISMATCH'
            ? copy('请填写收到邀请的邮箱。', 'Enter the email address this invitation was sent to.')
            : copy('暂时无法加入空间，请重试。', 'The space could not be joined. Try again.'));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login-shell is-single text-ink bg-paper">
      <form className="login-panel" onSubmit={accept}>
        <div className="brand-row">AgentHub</div>
        <h1>{copy('加入空间', 'Join a space')}</h1>
        {unsupported ? (
          <p role="alert">{copy('请在浏览器中重新打开原始邀请链接。此客户端暂不支持加入其他空间。', 'Open the original invitation link in a browser. This client does not yet support joining another space.')}</p>
        ) : !token ? (
          <p role="alert">{copy('请重新打开完整的邀请链接。', 'Open the complete invitation link again.')}</p>
        ) : accepted ? (
          <p role="status">{copy('已加入空间，正在打开…', 'You have joined the space. Opening…')}</p>
        ) : (
          <>
            <p>{copy('已有账号请使用当前密码；首次使用请设置至少 12 位的密码。', 'Use your current account password, or choose a password of at least 12 characters if this is your first visit.')}</p>
            <label>{copy('邮箱', 'Email')}<input type="email" name="email" autoComplete="email" required disabled={busy} /></label>
            <label>{copy('密码', 'Password')}<input type="password" name="password" autoComplete="current-password" minLength={12} required disabled={busy} /></label>
            {error ? <p role="alert">{error}</p> : null}
            <button type="submit" disabled={busy}>{busy ? copy('正在加入…', 'Joining…') : copy('加入空间', 'Join space')}</button>
          </>
        )}
        <a href="/">{copy('返回登录', 'Back to sign in')}</a>
      </form>
    </main>
  );
}
