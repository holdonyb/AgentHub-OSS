import { useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from 'react';
import { Eye, EyeOff, LogIn, RefreshCw, UserPlus } from 'lucide-react';
import { pickLocale, type LocaleCode } from '../../i18n';
import { writeAuthMode, type AuthMode } from './authMode';
import {
  classifyRegistrationError,
  hostedStatusOf,
  MIN_PASSWORD_LENGTH,
  registrationOpen,
  RegistrationLoadError,
  requestRegistrationCode,
  type HostedProbe,
  type HostedRegistration,
  type RegistrationIssue,
} from './hostedApi';

const RESEND_COOLDOWN_SECONDS = 60;

interface AuthEntryProps {
  locale: LocaleCode;
  brandMark: (size: number) => ReactNode;
  probe: HostedProbe;
  onRetryProbe: () => void;
  /** The entry requested by the website link; null for a normal arrival. */
  requestedMode: AuthMode | null;
  signingIn: boolean;
  authError: string;
  onLogin: (event: FormEvent<HTMLFormElement>) => void;
  onRegister: (input: HostedRegistration) => Promise<void>;
  banner?: ReactNode;
  extras?: ReactNode;
  footer?: ReactNode;
}

function issueMessage(issue: RegistrationIssue, phase: 'request' | 'submit', locale: LocaleCode): string {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  switch (issue) {
    case 'network': return t('网络连接不稳定，请检查后重试。', 'The connection is unstable. Check your network and try again.');
    case 'rate_limited': return t('操作太频繁，请稍等一会儿再试。', 'Too many attempts. Wait a moment and try again.');
    case 'closed': return t('当前暂未开放自助注册。已有账号可以直接登录，也可以向空间管理员索取邀请链接。', 'Sign-up is not open right now. Sign in with an existing account, or ask a space administrator for an invitation link.');
    case 'code_invalid': return t('验证码不正确或已过期。请核对后重试，或重新获取验证码。', 'The verification code is incorrect or has expired. Check it and try again, or request a new code.');
    case 'email_taken': return t('这个邮箱已有账号，请直接登录。', 'This email already has an account. Sign in instead.');
    case 'email_invalid': return t('请填写可以正常接收邮件的邮箱地址。', 'Enter an email address that can receive mail.');
    case 'password_weak': return t(`密码至少需要 ${MIN_PASSWORD_LENGTH} 位，请换一个更长的密码。`, `The password needs at least ${MIN_PASSWORD_LENGTH} characters. Choose a longer one.`);
    default: return phase === 'request'
      ? t('验证码暂时没有发出，请稍后重试。', 'The verification code could not be sent. Try again shortly.')
      : t('注册没有完成，请稍后重试。', 'Sign-up did not complete. Try again shortly.');
  }
}

function RegisterForm({ locale, verificationRequired, usernameMode, onRegister, onContinueWithLogin }: {
  locale: LocaleCode;
  verificationRequired: boolean;
  usernameMode: boolean;
  onRegister: (input: HostedRegistration) => Promise<void>;
  onContinueWithLogin: (email: string, hint: string) => void;
}) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [step, setStep] = useState<'email' | 'details'>(verificationRequired ? 'email' : 'details');
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [busy, setBusy] = useState<'request' | 'submit' | null>(null);
  const [issue, setIssue] = useState<{ kind: RegistrationIssue; text: string } | null>(null);
  const [cooldown, setCooldown] = useState(0);
  const [sentTo, setSentTo] = useState('');
  const codeInput = useRef<HTMLInputElement>(null);
  const mounted = useRef(true);
  const passwordId = useId();
  const passwordHintId = useId();

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (cooldown <= 0) return undefined;
    const timer = setTimeout(() => setCooldown((seconds) => Math.max(0, seconds - 1)), 1000);
    return () => clearTimeout(timer);
  }, [cooldown]);

  useEffect(() => {
    if (verificationRequired && step === 'details' && !busy) codeInput.current?.focus();
  }, [verificationRequired, step, busy]);

  const address = email.trim();
  const emailLooksValid = /^[^\s@]+@[^\s@]+$/.test(address);

  const sendCode = async () => {
    if (busy) return;
    if (!emailLooksValid) {
      setIssue({ kind: 'email_invalid', text: issueMessage('email_invalid', 'request', locale) });
      return;
    }
    if (cooldown > 0 && address === sentTo) {
      // The code for this address is already on its way; a corrected address is sent at once.
      setIssue(null);
      setStep('details');
      return;
    }
    setBusy('request');
    setIssue(null);
    try {
      await requestRegistrationCode(address);
      if (!mounted.current) return;
      setSentTo(address);
      setCooldown(RESEND_COOLDOWN_SECONDS);
      setStep('details');
    } catch (error) {
      if (!mounted.current) return;
      const kind = classifyRegistrationError(error);
      setIssue({ kind, text: issueMessage(kind, 'request', locale) });
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (busy) return;
    if (verificationRequired && step === 'email') { await sendCode(); return; }
    if (usernameMode && !/^[a-z][a-z0-9_-]{3,31}$/i.test(address)) {
      setIssue({ kind: 'email_invalid', text: t('用户名需以英文字母开头，长度为 4 到 32 位，可包含数字、下划线和短横线。', 'Use 4 to 32 characters. Start with a letter and use letters, numbers, underscores or hyphens.') });
      return;
    }
    if (!usernameMode && !emailLooksValid) {
      setIssue({ kind: 'email_invalid', text: issueMessage('email_invalid', 'submit', locale) });
      return;
    }
    if (verificationRequired && !code.trim()) {
      setIssue({ kind: 'code_invalid', text: t('请填写邮件中的验证码。', 'Enter the verification code from the email.') });
      return;
    }
    if (password.length < MIN_PASSWORD_LENGTH) {
      setIssue({ kind: 'password_weak', text: issueMessage('password_weak', 'submit', locale) });
      return;
    }
    setBusy('submit');
    setIssue(null);
    try {
      await onRegister(usernameMode
        ? { username: address, password }
        : { email: address, password, ...(verificationRequired ? { code: code.trim() } : {}) });
    } catch (error) {
      if (!mounted.current) return;
      if (error instanceof RegistrationLoadError) {
        onContinueWithLogin(address, t('账号已创建，但工作区没有加载完成。请直接登录继续。', 'Your account was created, but the workspace did not finish loading. Sign in to continue.'));
        return;
      }
      const kind = classifyRegistrationError(error);
      setIssue({ kind, text: usernameMode && kind === 'email_taken'
        ? t('这个用户名已被使用，请换一个或直接登录。', 'That username is taken. Try another or sign in.')
        : issueMessage(kind, 'submit', locale) });
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const changeEmail = () => {
    setStep('email');
    setCode('');
    setIssue(null);
  };

  const collectingEmail = verificationRequired && step === 'email';
  return (
    <form className="auth-form" onSubmit={(event) => void submit(event)} noValidate aria-busy={busy !== null}>
      <div className="login-welcome">
        <h2>{t('创建账号', 'Create your account')}</h2>
        <p>{usernameMode
          ? t('用用户名和密码登录。请妥善保存，当前无法通过邮箱找回密码。', 'Save your username and password. Email recovery is unavailable for this account.')
          : collectingEmail
          ? t('先验证邮箱，再设置密码。注册后会自动为你准备个人空间。', 'Verify your email, then choose a password. A personal space is prepared for you after sign-up.')
          : verificationRequired
            ? t('填写邮件中的验证码并设置密码，即可进入工作区。', 'Enter the code from the email and choose a password to enter your workspace.')
            : t('注册后会自动为你准备个人空间，可以直接开始第一项工作。', 'A personal space is prepared for you after sign-up, so you can start your first task right away.')}</p>
      </div>
      {verificationRequired && step === 'details' ? (
        <div className="auth-step-summary">
          {/* Lets a password manager save the new password under this address. */}
          <input className="sr-only" type="email" name="email" autoComplete="username" value={address} readOnly tabIndex={-1} aria-hidden="true" />
          <p role="status">{t(`如果 ${address} 可以注册，验证码会在几分钟内送达。请留意收件箱和垃圾邮件。`, `If ${address} can be registered, a verification code arrives within a few minutes. Check your inbox and spam folder.`)}</p>
          <button type="button" className="auth-link" disabled={busy !== null} onClick={changeEmail}>{t('更换邮箱', 'Use another email')}</button>
        </div>
      ) : (
        usernameMode ? <>
          <label>
            {t('用户名', 'Username')}
            <input name="username" type="text" autoCapitalize="none" autoComplete="username" maxLength={32} required disabled={busy !== null} value={email} onChange={(event) => setEmail(event.target.value)} />
          </label>
          <small>{t('4 到 32 位，以英文字母开头，可用数字、下划线和短横线。', '4 to 32 characters. Start with a letter. Numbers, underscores and hyphens are allowed.')}</small>
        </> : <label>
          {t('邮箱', 'Email')}
          <input name="email" type="email" autoComplete="email" inputMode="email" required disabled={busy !== null} value={email} onChange={(event) => setEmail(event.target.value)} />
        </label>
      )}
      {verificationRequired && step === 'details' ? (
        <label>
          {t('邮件验证码', 'Verification code')}
          <input ref={codeInput} name="code" type="text" autoComplete="one-time-code" autoCapitalize="none" spellCheck={false} maxLength={32} required disabled={busy !== null} value={code} onChange={(event) => setCode(event.target.value)} />
        </label>
      ) : null}
      {!collectingEmail ? (
        <div className="auth-password">
          <label htmlFor={passwordId}>{t('设置密码', 'Choose a password')}</label>
          <div className="auth-password-field">
            <input id={passwordId} name="password" type={showPassword ? 'text' : 'password'} autoComplete="new-password" minLength={MIN_PASSWORD_LENGTH} required disabled={busy !== null} aria-describedby={passwordHintId} value={password} onChange={(event) => setPassword(event.target.value)} />
            <button type="button" className="auth-password-toggle" aria-pressed={showPassword} aria-label={showPassword ? t('隐藏密码', 'Hide password') : t('显示密码', 'Show password')} title={showPassword ? t('隐藏密码', 'Hide password') : t('显示密码', 'Show password')} onClick={() => setShowPassword((visible) => !visible)}>
              {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
            </button>
          </div>
          <small id={passwordHintId}>{t(`至少 ${MIN_PASSWORD_LENGTH} 位。一句容易记住的短语通常比复杂的短密码更安全。`, `At least ${MIN_PASSWORD_LENGTH} characters. A memorable phrase is usually safer than a short complex password.`)}</small>
        </div>
      ) : null}
      {issue ? (
        <div className="login-error" role="alert">
          <span>{issue.text}</span>
          {issue.kind === 'email_taken' ? <button type="button" className="auth-link" onClick={() => onContinueWithLogin(address, '')}>{t('去登录', 'Go to sign in')}</button> : null}
        </div>
      ) : null}
      <button type="submit" disabled={busy !== null} aria-busy={busy !== null}>
        <UserPlus size={17} />
        {collectingEmail
          ? busy === 'request' ? t('正在发送…', 'Sending…') : t('发送验证码', 'Send verification code')
          : busy === 'submit' ? t('正在创建账号…', 'Creating account…') : t('创建账号', 'Create account')}
      </button>
      {verificationRequired && step === 'details' ? (
        <button type="button" className="login-secondary-btn" disabled={busy !== null || cooldown > 0} onClick={() => void sendCode()}>
          <RefreshCw className={busy === 'request' ? 'spin-icon' : ''} size={14} />
          {busy === 'request'
            ? t('正在发送…', 'Sending…')
            : cooldown > 0
              ? t(`重新发送验证码（${cooldown} 秒后可用）`, `Resend code (available in ${cooldown}s)`)
              : t('重新发送验证码', 'Resend code')}
        </button>
      ) : null}
    </form>
  );
}

export function AuthEntry({ locale, brandMark, probe, onRetryProbe, requestedMode, signingIn, authError, onLogin, onRegister, banner, extras, footer }: AuthEntryProps) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const status = hostedStatusOf(probe);
  const hosted = Boolean(status?.enabled);
  const canRegister = registrationOpen(status);
  const [mode, setMode] = useState<AuthMode>(requestedMode === 'register' ? 'register' : 'login');
  const [loginHint, setLoginHint] = useState('');
  const [loginEmail, setLoginEmail] = useState('');
  const baseId = useId();
  const panelId = `${baseId}-panel`;
  const tabs = useRef<Record<AuthMode, HTMLButtonElement | null>>({ login: null, register: null });
  const registering = mode === 'register' && canRegister;
  // While the requested sign-up is still being confirmed, the sign-in form is not flashed first.
  const confirmingEntry = mode === 'register' && probe.state === 'loading';
  const active: AuthMode = registering ? 'register' : 'login';

  const switchMode = (next: AuthMode) => {
    setMode(next);
    setLoginHint('');
    writeAuthMode(next);
  };
  const continueWithLogin = (email: string, hint: string) => {
    setLoginEmail(email);
    setMode('login');
    setLoginHint(hint);
    writeAuthMode('login');
  };
  const onTabKey = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const next: AuthMode = active === 'login' ? 'register' : 'login';
    switchMode(next);
    tabs.current[next]?.focus();
  };

  // A requested sign-up that this server cannot offer is explained, never silently dropped.
  const registerNotice = mode !== 'register' || canRegister ? null
    : probe.state === 'unreachable' ? t('暂时无法确认注册入口，请检查网络后重试。已有账号可以直接登录。', 'Sign-up availability could not be confirmed. Check your network and retry. You can still sign in with an existing account.')
    : probe.state !== 'ready' ? null
    : hosted ? t('当前暂未开放自助注册。已有账号可以直接登录，也可以向空间管理员索取邀请链接。', 'Sign-up is not open right now. Sign in with an existing account, or ask a space administrator for an invitation link.')
    : t('这个 AgentHub 由团队自行部署，账号通过管理员的邀请链接开通。已有账号请直接登录。', 'This AgentHub is run by your team, and accounts are opened through an administrator’s invitation link. Sign in if you already have an account.');

  return (
    <main className="login-shell">
      <section className="login-intro">
        <div className="login-wordmark">{brandMark(32)}AgentHub</div>
        <span className="login-eyebrow">YOUR AGENTS. YOUR WORKSPACE.</span>
        {hosted && status?.cloud_enabled ? (
          <>
            <h1>{canRegister
              ? t('注册后，\n直接开始第一项工作。', 'Sign up and start\nyour first task.')
              : t('登录后，\n直接交给云端执行机。', 'Sign in and hand work\nto a cloud machine.')}</h1>
            <p>{t('无需安装客户端或自建 Worker。会话、任务和交付物，在一个工作区里井然有序。', 'No client to install and no worker to run. Sessions, tasks and deliverables, together in one workspace.')}</p>
            <ul className="login-facts">
              <li>{t('发送任务时，云端执行机才按需启动', 'A cloud machine starts only when you send a task')}</li>
              <li>{t('空闲后自动关停，再次使用时恢复', 'It stops when idle and resumes when you return')}</li>
              <li>{t('访问你电脑上的文件，需要你明确授权', 'Files on your computer are reached only with your explicit consent')}</li>
            </ul>
          </>
        ) : (
          <>
            <h1>{t('让每一份工作，\n都有清晰的进展。', 'A clear view of\nevery agent at work.')}</h1>
            <p>{t('连接你的机器，与 Agent 协作。会话、任务和交付物，在一个工作区里井然有序。', 'Connect your machines and work with your agents. Sessions, tasks and deliverables, together in one workspace.')}</p>
            <div className="login-providers"><span>Codex</span><span>Claude</span><span>Antigravity</span><span>Grok</span><span>DeepSeek</span><span>Gemini</span><span>AOAP</span></div>
          </>
        )}
      </section>
      <section className="login-panel auth-panel" aria-label={t('账号入口', 'Account access')}>
        <div className="brand-row">
          {brandMark(24)}
          <span>AgentHub</span>
        </div>
        {canRegister ? (
          <div className="auth-tabs" role="tablist" aria-label={t('登录或注册', 'Sign in or sign up')} onKeyDown={onTabKey}>
            {(['login', 'register'] as const).map((value) => (
              <button
                key={value}
                ref={(node) => { tabs.current[value] = node; }}
                type="button"
                role="tab"
                id={`${baseId}-tab-${value}`}
                className="auth-tab"
                aria-selected={active === value}
                aria-controls={panelId}
                tabIndex={active === value ? 0 : -1}
                onClick={() => switchMode(value)}
              >
                {value === 'login' ? t('登录', 'Sign in') : t('注册', 'Sign up')}
              </button>
            ))}
          </div>
        ) : null}
        <div className="auth-view" id={panelId} role={canRegister ? 'tabpanel' : undefined} aria-labelledby={canRegister ? `${baseId}-tab-${active}` : undefined}>
          {registering ? (
            <RegisterForm
              key={status?.verification_required ? 'verified' : 'direct'}
              locale={locale}
              verificationRequired={Boolean(status?.verification_required)}
              usernameMode={Boolean(status?.username_registration)}
              onRegister={onRegister}
              onContinueWithLogin={continueWithLogin}
            />
          ) : confirmingEntry ? (
            <div className="auth-form">
              <div className="login-welcome">
                <h2>{t('创建账号', 'Create your account')}</h2>
                <p role="status">{t('正在确认注册入口…', 'Checking whether sign-up is available…')}</p>
              </div>
              <span className="loading-line" aria-hidden="true" />
            </div>
          ) : (
            <form className="auth-form" onSubmit={onLogin}>
              <div className="login-welcome"><h2>{t('欢迎回来', 'Welcome back')}</h2><p>{t('登录并继续你的工作', 'Sign in to continue your work')}</p></div>
              {registerNotice ? (
                <div className="auth-info" role="status">
                  <span>{registerNotice}</span>
                  {probe.state === 'unreachable' ? <button type="button" className="auth-link" onClick={onRetryProbe}>{t('重试', 'Retry')}</button> : null}
                </div>
              ) : null}
              {loginHint ? <p className="auth-info" role="status">{loginHint}</p> : null}
              {banner}
              <label>
                {status?.username_registration ? t('用户名或邮箱', 'Username or email') : t('邮箱', 'Email')}
                <input key={loginEmail} name="email" type={status?.username_registration ? 'text' : 'email'} autoComplete={status?.username_registration ? 'username' : 'email'} autoCapitalize="none" required defaultValue={loginEmail} />
              </label>
              <label>
                {t('密码', 'Password')}
                <input name="password" type="password" autoComplete="current-password" required />
              </label>
              {authError ? <p className="login-error" role="alert">{authError}</p> : null}
              {extras}
              <button type="submit" disabled={signingIn} aria-busy={signingIn}>
                <LogIn size={17} />
                {signingIn ? t('正在登录…', 'Signing in…') : t('登录', 'Sign in')}
              </button>
            </form>
          )}
        </div>
        {footer}
      </section>
    </main>
  );
}
