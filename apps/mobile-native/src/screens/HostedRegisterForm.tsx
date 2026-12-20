import { useEffect, useRef, useState } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, Text, TextInput, View } from 'react-native';
import type { NativeHostedStatus, NativeRegistrationInput, NativeRegistrationReceipt } from '../api/mobileApi';
import {
  HOSTED_PASSWORD_MIN_LENGTH,
  isLikelyEmail,
  registrationErrorMessage,
  resendCooldownSeconds,
} from '../auth/hostedRegistration';
import type { HostedEntryMode } from '../config/hostedDistribution';
import { createThemedStyles, useThemeColors } from '../ui/theme';

export interface HostedAccess {
  initialMode: HostedEntryMode;
  loadStatus(): Promise<NativeHostedStatus>;
  requestCode(email: string): Promise<NativeRegistrationReceipt | undefined>;
  register(input: NativeRegistrationInput): Promise<void>;
}

export type HostedAccessPhase = 'checking' | 'ready' | 'unavailable';

export interface HostedAccessState {
  mode: HostedEntryMode;
  phase: HostedAccessPhase;
  status: NativeHostedStatus | null;
  registrationOpen: boolean;
  setMode(mode: HostedEntryMode): void;
  retry(): void;
}

export function useHostedAccess(hosted: HostedAccess | undefined): HostedAccessState {
  const hostedRef = useRef(hosted);
  hostedRef.current = hosted;
  const enabled = Boolean(hosted);
  const [requestedMode, setRequestedMode] = useState<HostedEntryMode>(hosted?.initialMode ?? 'login');
  const [phase, setPhase] = useState<HostedAccessPhase>('checking');
  const [status, setStatus] = useState<NativeHostedStatus | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const access = hostedRef.current;
    if (!access) return undefined;
    let active = true;
    setPhase('checking');
    access.loadStatus().then(
      (next) => {
        if (!active) return;
        setStatus(next);
        setPhase('ready');
      },
      () => {
        if (!active) return;
        setStatus(null);
        setPhase('unavailable');
      },
    );
    return () => {
      active = false;
    };
  }, [attempt, enabled]);

  const registrationOpen = Boolean(status?.enabled && status.registration_enabled);
  const registrationClosed = phase === 'ready' && !registrationOpen;
  return {
    mode: !enabled || registrationClosed ? 'login' : requestedMode,
    phase,
    status,
    registrationOpen,
    setMode: setRequestedMode,
    retry: () => setAttempt((current) => current + 1),
  };
}

export function HostedModeSwitch({
  mode,
  disabled,
  onChange,
}: {
  mode: HostedEntryMode;
  disabled: boolean;
  onChange(mode: HostedEntryMode): void;
}) {
  const styles = useStyles();
  return (
    <View accessibilityRole="tablist" style={styles.modeSwitch}>
      {(['login', 'register'] as const).map((option) => {
        const selected = mode === option;
        return (
          <Pressable
            accessibilityLabel={option === 'register' ? '注册新账号' : '登录已有账号'}
            accessibilityRole="tab"
            accessibilityState={{ selected }}
            disabled={disabled}
            key={option}
            onPress={() => onChange(option)}
            style={[styles.modeOption, selected && styles.modeOptionSelected]}
          >
            <Text style={[styles.modeOptionText, selected && styles.modeOptionTextSelected]}>
              {option === 'register' ? '注册' : '登录'}
            </Text>
          </Pressable>
        );
      })}
    </View>
  );
}

export function HostedAccessNotice({
  phase,
  onRetry,
}: {
  phase: Exclude<HostedAccessPhase, 'ready'>;
  onRetry(): void;
}) {
  const styles = useStyles();
  const colors = useThemeColors();
  if (phase === 'checking') {
    return (
      <View accessibilityRole="progressbar" style={styles.notice}>
        <ActivityIndicator color={colors.accent} />
        <Text style={styles.noticeText}>正在连接 AgentHub 云端…</Text>
      </View>
    );
  }
  return (
    <View style={styles.notice}>
      <Text style={styles.noticeText}>暂时无法连接 AgentHub 云端，请检查网络后重试。</Text>
      <Pressable
        accessibilityLabel="重新连接 AgentHub 云端"
        accessibilityRole="button"
        onPress={onRetry}
        style={({ pressed }) => [styles.secondaryButton, pressed && styles.secondaryButtonPressed]}
      >
        <Text style={styles.secondaryButtonText}>重试</Text>
      </Pressable>
    </View>
  );
}

interface HostedRegisterFormProps {
  status: NativeHostedStatus;
  busy: boolean;
  onRequestCode(email: string): Promise<NativeRegistrationReceipt | undefined>;
  onRegister(input: NativeRegistrationInput): Promise<void>;
}

export function HostedRegisterForm({ status, busy, onRequestCode, onRegister }: HostedRegisterFormProps) {
  const styles = useStyles();
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [codeSentTo, setCodeSentTo] = useState<string | null>(null);
  const [sendingCode, setSendingCode] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const coolingDown = cooldown > 0;
  useEffect(() => {
    if (!coolingDown) return undefined;
    const timer = setInterval(() => setCooldown((current) => Math.max(0, current - 1)), 1000);
    return () => clearInterval(timer);
  }, [coolingDown]);

  const trimmedEmail = email.trim();
  const usernameMode = status.username_registration && !status.verification_required;
  const emailReady = usernameMode ? /^[a-z][a-z0-9_-]{3,31}$/i.test(trimmedEmail) : isLikelyEmail(trimmedEmail);
  const needsCode = status.verification_required;
  const working = busy || submitting;
  const canRequestCode = emailReady && !sendingCode && !coolingDown && !working;
  const canSubmit = emailReady
    && password.length >= HOSTED_PASSWORD_MIN_LENGTH
    && (!needsCode || code.trim().length > 0)
    && !working;

  async function handleRequestCode() {
    if (!canRequestCode) return;
    setError(null);
    setSendingCode(true);
    try {
      const receipt = await onRequestCode(trimmedEmail);
      if (!mountedRef.current) return;
      setCodeSentTo(trimmedEmail);
      setCooldown(resendCooldownSeconds(receipt?.resend_after_seconds));
    } catch (requestError) {
      if (mountedRef.current) setError(registrationErrorMessage(requestError, '验证码发送失败，请稍后重试'));
    } finally {
      if (mountedRef.current) setSendingCode(false);
    }
  }

  async function handleRegister() {
    if (!canSubmit) return;
    setError(null);
    setSubmitting(true);
    try {
      await onRegister(usernameMode
        ? { username: trimmedEmail, password }
        : { email: trimmedEmail, password, ...(needsCode ? { code: code.trim() } : {}) });
    } catch (registerError) {
      if (mountedRef.current) setError(registrationErrorMessage(registerError, '注册未完成，请稍后重试'));
    } finally {
      if (mountedRef.current) setSubmitting(false);
    }
  }

  const codeButtonLabel = sendingCode
    ? '正在发送…'
    : coolingDown
      ? `${cooldown} 秒后可重发`
      : codeSentTo
        ? '重新获取'
        : '获取验证码';

  return (
    <View style={styles.form}>
      <View style={styles.field}>
        <Text style={styles.label}>{usernameMode ? '用户名' : '邮箱'}</Text>
        {usernameMode ? <Text style={styles.help}>4 到 32 位，以英文字母开头，可用数字、下划线和短横线。请保存密码，当前无法通过邮箱找回。</Text> : null}
        <TextInput
          accessibilityLabel={usernameMode ? '注册用户名' : '注册邮箱'}
          autoCapitalize="none"
          autoComplete={usernameMode ? 'username' : 'email'}
          autoCorrect={false}
          keyboardType={usernameMode ? 'default' : 'email-address'}
          onChangeText={setEmail}
          style={styles.input}
          value={email}
        />
      </View>
      {needsCode ? (
        <View style={styles.field}>
          <Text style={styles.label}>邮箱验证码</Text>
          <View style={styles.codeRow}>
            <TextInput
              accessibilityLabel="邮箱验证码"
              autoCapitalize="none"
              autoComplete="one-time-code"
              autoCorrect={false}
              onChangeText={setCode}
              style={[styles.input, styles.codeInput]}
              value={code}
            />
            <Pressable
              accessibilityLabel="获取邮箱验证码"
              accessibilityRole="button"
              disabled={!canRequestCode}
              onPress={() => void handleRequestCode()}
              style={({ pressed }) => [
                styles.codeButton,
                pressed && styles.secondaryButtonPressed,
                !canRequestCode && styles.disabled,
              ]}
            >
              <Text style={styles.secondaryButtonText}>{codeButtonLabel}</Text>
            </Pressable>
          </View>
          {codeSentTo ? (
            <Text accessibilityRole="summary" style={styles.help}>
              {`如果 ${codeSentTo} 可以注册，验证码会在几分钟内送达。请留意收件箱和垃圾邮件。`}
            </Text>
          ) : null}
        </View>
      ) : null}
      <View style={styles.field}>
        <Text style={styles.label}>设置密码</Text>
        <TextInput
          accessibilityLabel="设置密码"
          autoComplete="new-password"
          onChangeText={setPassword}
          secureTextEntry
          style={styles.input}
          value={password}
        />
        <Text style={styles.help}>{`至少 ${HOSTED_PASSWORD_MIN_LENGTH} 位。`}</Text>
      </View>
      {error ? <Text accessibilityRole="alert" style={styles.error}>{error}</Text> : null}
      <Pressable
        accessibilityLabel="注册并开始使用"
        accessibilityRole="button"
        disabled={!canSubmit}
        onPress={() => void handleRegister()}
        style={({ pressed }) => [
          styles.primaryButton,
          pressed && styles.primaryButtonPressed,
          !canSubmit && styles.disabled,
        ]}
      >
        <Text style={styles.primaryButtonText}>{submitting ? '正在注册…' : '注册并开始使用'}</Text>
      </Pressable>
      <Text style={styles.help}>
        {status.cloud_enabled
          ? '注册后会自动为你准备个人空间，云端执行机会在你发出任务时按需启动。'
          : '注册后会自动为你准备个人空间。'}
      </Text>
    </View>
  );
}

const useStyles = createThemedStyles((colors) => StyleSheet.create({
  modeSwitch: {
    backgroundColor: colors.surfaceMuted,
    borderRadius: 12,
    flexDirection: 'row',
    gap: 4,
    padding: 4,
  },
  modeOption: {
    alignItems: 'center',
    borderRadius: 9,
    flex: 1,
    justifyContent: 'center',
    minHeight: 40,
  },
  modeOptionSelected: { backgroundColor: colors.surface },
  modeOptionText: { color: colors.muted, fontSize: 15, fontWeight: '600' },
  modeOptionTextSelected: { color: colors.text },
  notice: { alignItems: 'center', gap: 14, paddingVertical: 28 },
  noticeText: { color: colors.muted, fontSize: 14, lineHeight: 20, textAlign: 'center' },
  form: { gap: 20 },
  field: { gap: 8 },
  label: { color: colors.text, fontSize: 15, fontWeight: '600' },
  input: {
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    color: colors.text,
    fontSize: 16,
    minHeight: 52,
    paddingHorizontal: 14,
  },
  codeRow: { flexDirection: 'row', gap: 10 },
  codeInput: { flex: 1 },
  codeButton: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    justifyContent: 'center',
    minHeight: 52,
    minWidth: 116,
    paddingHorizontal: 12,
  },
  help: { color: colors.muted, fontSize: 13, lineHeight: 18 },
  error: { color: colors.danger, fontSize: 14, lineHeight: 20 },
  primaryButton: {
    alignItems: 'center',
    backgroundColor: colors.accent,
    borderRadius: 10,
    justifyContent: 'center',
    minHeight: 52,
  },
  primaryButtonPressed: { backgroundColor: colors.accentPressed },
  primaryButtonText: { color: colors.onAccent, fontSize: 16, fontWeight: '700' },
  secondaryButton: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    justifyContent: 'center',
    minHeight: 44,
    minWidth: 96,
    paddingHorizontal: 16,
  },
  secondaryButtonPressed: { backgroundColor: colors.accentSoft },
  secondaryButtonText: { color: colors.accent, fontSize: 14, fontWeight: '600' },
  disabled: { opacity: 0.5 },
}));
