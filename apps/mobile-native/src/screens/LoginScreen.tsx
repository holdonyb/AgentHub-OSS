import type { FetchLike } from '@agenthub/client-core';
import Constants from 'expo-constants';
import { useEffect, useRef, useState } from 'react';
import {
  KeyboardAvoidingView,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import {
  getLatestReleaseMetadata,
  NATIVE_ANDROID_APK_PATH,
  type NativeReleaseMetadata,
} from '../api/mobileApi';
import { isSafeExternalUrl, openSafeExternalUrl, resolveClientDownloadUrl } from '../navigation/openSafeExternalUrl';
import { presentReleaseStatus } from '../navigation/releasePresentation';
import { BrandHeader } from '../ui/BrandHeader';
import { createThemedStyles } from '../ui/theme';
import {
  HostedAccessNotice,
  HostedModeSwitch,
  HostedRegisterForm,
  useHostedAccess,
  type HostedAccess,
} from './HostedRegisterForm';

interface LoginScreenProps {
  serverUrl: string;
  busy: boolean;
  error: string | null;
  fetcher?: FetchLike;
  hosted?: HostedAccess;
  onLogin(email: string, password: string): Promise<void>;
  onChangeServer(): Promise<void>;
}

export function LoginScreen({
  serverUrl,
  busy,
  error,
  fetcher,
  hosted,
  onLogin,
  onChangeServer,
}: LoginScreenProps) {
  const styles = useStyles();
  const hostedAccess = useHostedAccess(hosted);
  const registering = Boolean(hosted) && hostedAccess.mode === 'register';
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [release, setRelease] = useState<NativeReleaseMetadata | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const mountedRef = useRef(true);
  const checkSeqRef = useRef(0);

  const currentVersion = (Constants.expoConfig?.version ?? '1.5.0').replace(/^v/i, '');
  const trimmedServerUrl = serverUrl.trim().replace(/\/+$/, '');
  const serverApkUrl = trimmedServerUrl ? `${trimmedServerUrl}${NATIVE_ANDROID_APK_PATH}` : '';
  const apkOrUpdatesUrl = resolveClientDownloadUrl(trimmedServerUrl);
  const canDownloadClient = Boolean(apkOrUpdatesUrl);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    if (!trimmedServerUrl || !isSafeExternalUrl(serverApkUrl)) {
      setRelease(null);
      setCheckingUpdate(false);
      return () => {
        cancelled = true;
      };
    }
    if (!fetcher && typeof globalThis.fetch !== 'function') {
      return () => {
        cancelled = true;
      };
    }
    const seq = ++checkSeqRef.current;
    setCheckingUpdate(true);
    void getLatestReleaseMetadata(fetcher, serverApkUrl)
      .then((metadata) => {
        if (!cancelled && mountedRef.current && checkSeqRef.current === seq) {
          setRelease(metadata);
        }
      })
      .catch(() => {
        // Ignore network errors cleanly in pre-login update check.
      })
      .finally(() => {
        if (!cancelled && mountedRef.current && checkSeqRef.current === seq) {
          setCheckingUpdate(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [fetcher, serverApkUrl, trimmedServerUrl]);

  async function handleCheckUpdate() {
    if (!trimmedServerUrl || !isSafeExternalUrl(serverApkUrl) || checkingUpdate) return;
    if (!fetcher && typeof globalThis.fetch !== 'function') return;
    const seq = ++checkSeqRef.current;
    setCheckingUpdate(true);
    try {
      const metadata = await getLatestReleaseMetadata(fetcher, serverApkUrl);
      if (mountedRef.current && checkSeqRef.current === seq) {
        setRelease(metadata);
      }
    } catch {
      // Ignore transient failure cleanly.
    } finally {
      if (mountedRef.current && checkSeqRef.current === seq) {
        setCheckingUpdate(false);
      }
    }
  }

  const releaseStatus = release
    ? presentReleaseStatus(currentVersion, release.version, release.source)
    : null;
  const hasNewVersion = Boolean(release?.version && releaseStatus?.action === 'download');
  const preferredDownloadUrl = Platform.OS === 'ios'
    ? apkOrUpdatesUrl
    : (release?.downloadUrl && isSafeExternalUrl(release.downloadUrl) ? release.downloadUrl : apkOrUpdatesUrl);

  const statusText = checkingUpdate
    ? '正在检测更新…'
    : hasNewVersion && release?.version
      ? `发现新版本 ${release.version}`
      : release?.version
        ? '已是最新版'
        : release
          ? '可直连下载安装包'
          : '支持免登录下载更新';

  return (
    <KeyboardAvoidingView
      behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      style={styles.keyboard}
    >
      <ScrollView contentContainerStyle={styles.screen} keyboardShouldPersistTaps="handled">
        <BrandHeader
          subtitle={hosted
            ? (registering ? '创建账号，开始第一项工作' : '登录后继续你的工作')
            : '登录你的控制平面'}
        />
        <View style={styles.serverRow}>
          <View style={styles.serverCopy}>
            <Text style={styles.serverLabel}>{hosted ? 'AgentHub 云端' : '当前服务器'}</Text>
            <Text numberOfLines={1} style={styles.serverUrl}>{serverUrl}</Text>
          </View>
          <Pressable
            accessibilityLabel={hosted ? '改用自托管服务器' : undefined}
            accessibilityRole="button"
            disabled={busy}
            onPress={() => void onChangeServer()}
          >
            <Text style={styles.link}>{hosted ? '自托管' : '更换'}</Text>
          </Pressable>
        </View>
        {hosted && (hostedAccess.phase !== 'ready' || hostedAccess.registrationOpen) ? (
          <HostedModeSwitch disabled={busy} mode={hostedAccess.mode} onChange={hostedAccess.setMode} />
        ) : null}
        {hasNewVersion && release?.version ? (
          <View accessibilityRole="summary" style={styles.updateBanner}>
            <View style={styles.updateBannerCopy}>
              <Text style={styles.updateBannerTitle}>{`发现新版本 ${release.version}`}</Text>
              <Text style={styles.updateBannerSubtitle}>无需登录即可直接下载覆盖更新</Text>
            </View>
            <Pressable
              accessibilityLabel="立即下载最新客户端"
              accessibilityRole="button"
              disabled={!canDownloadClient}
              onPress={() => void openSafeExternalUrl(preferredDownloadUrl)}
              style={({ pressed }) => [
                styles.updatePrimaryButton,
                pressed && styles.primaryButtonPressed,
                !canDownloadClient && styles.disabled,
              ]}
            >
              <Text style={styles.updatePrimaryButtonText}>立即下载最新客户端</Text>
            </Pressable>
          </View>
        ) : null}
        <View style={styles.form}>
          {hosted && registering ? (
            <>
              {error ? <Text style={styles.error}>{error}</Text> : null}
              {hostedAccess.phase === 'ready' && hostedAccess.status ? (
                <HostedRegisterForm
                  busy={busy}
                  onRegister={hosted.register}
                  onRequestCode={hosted.requestCode}
                  status={hostedAccess.status}
                />
              ) : (
                <HostedAccessNotice
                  onRetry={hostedAccess.retry}
                  phase={hostedAccess.phase === 'ready' ? 'unavailable' : hostedAccess.phase}
                />
              )}
            </>
          ) : (
            <>
              <View style={styles.field}>
                <Text style={styles.label}>{hostedAccess.status?.username_registration ? '用户名或邮箱' : '邮箱'}</Text>
                <TextInput
                  autoCapitalize="none"
                  autoComplete={hostedAccess.status?.username_registration ? 'username' : 'email'}
                  autoCorrect={false}
                  keyboardType={hostedAccess.status?.username_registration ? 'default' : 'email-address'}
                  onChangeText={setEmail}
                  style={styles.input}
                  value={email}
                />
              </View>
              <View style={styles.field}>
                <Text style={styles.label}>密码</Text>
                <TextInput
                  autoComplete="current-password"
                  onChangeText={setPassword}
                  secureTextEntry
                  style={styles.input}
                  value={password}
                />
              </View>
              {error ? <Text style={styles.error}>{error}</Text> : null}
              <Pressable
                accessibilityRole="button"
                disabled={busy || !email.trim() || !password}
                onPress={() => void onLogin(email.trim(), password)}
                style={({ pressed }) => [
                  styles.primaryButton,
                  pressed && styles.primaryButtonPressed,
                  (busy || !email.trim() || !password) && styles.disabled,
                ]}
              >
                <Text style={styles.primaryButtonText}>{busy ? '正在登录…' : '登录'}</Text>
              </Pressable>
              {hosted && hostedAccess.phase === 'ready' && !hostedAccess.registrationOpen ? (
                <Text style={styles.hostedHint}>当前暂未开放注册，已有账号可直接登录。</Text>
              ) : null}
            </>
          )}
          <View style={styles.updateFooter}>
            <Text style={styles.updateFooterMeta}>{`当前版本 v${currentVersion} · ${statusText}`}</Text>
            <View style={styles.updateFooterActions}>
              <Pressable
                accessibilityLabel="检查更新"
                accessibilityRole="button"
                disabled={checkingUpdate || !canDownloadClient}
                onPress={() => void handleCheckUpdate()}
                style={({ pressed }) => [
                  styles.secondaryActionButton,
                  pressed && styles.secondaryActionPressed,
                  (checkingUpdate || !canDownloadClient) && styles.disabled,
                ]}
              >
                <Text style={styles.secondaryActionText}>检查更新</Text>
              </Pressable>
              <Pressable
                accessibilityLabel="下载最新客户端"
                accessibilityRole="button"
                disabled={!canDownloadClient}
                onPress={() => void openSafeExternalUrl(apkOrUpdatesUrl)}
                style={({ pressed }) => [
                  styles.secondaryActionButton,
                  pressed && styles.secondaryActionPressed,
                  !canDownloadClient && styles.disabled,
                ]}
              >
                <Text style={styles.secondaryActionText}>下载最新客户端</Text>
              </Pressable>
            </View>
          </View>
        </View>
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

const useStyles = createThemedStyles((colors) => StyleSheet.create({
  keyboard: { backgroundColor: colors.canvas, flex: 1 },
  screen: {
    flexGrow: 1,
    gap: 24,
    justifyContent: 'center',
    paddingHorizontal: 24,
    paddingVertical: 44,
  },
  serverRow: {
    alignItems: 'center',
    borderBottomColor: colors.border,
    borderBottomWidth: 1,
    flexDirection: 'row',
    gap: 14,
    paddingBottom: 14,
  },
  serverCopy: { flex: 1, gap: 3 },
  serverLabel: { color: colors.muted, fontSize: 12 },
  serverUrl: { color: colors.text, fontSize: 14, fontWeight: '600' },
  link: { color: colors.accent, fontSize: 14, fontWeight: '700', padding: 8 },
  updateBanner: {
    backgroundColor: colors.accentSoft,
    borderColor: colors.accent,
    borderRadius: 12,
    borderWidth: 1,
    gap: 12,
    padding: 16,
  },
  updateBannerCopy: { gap: 4 },
  updateBannerTitle: { color: colors.text, fontSize: 15, fontWeight: '700' },
  updateBannerSubtitle: { color: colors.muted, fontSize: 13, lineHeight: 18 },
  updatePrimaryButton: {
    alignItems: 'center',
    backgroundColor: colors.accent,
    borderRadius: 10,
    justifyContent: 'center',
    minHeight: 44,
    paddingHorizontal: 14,
  },
  updatePrimaryButtonText: { color: colors.onAccent, fontSize: 14, fontWeight: '700' },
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
  error: { color: colors.danger, fontSize: 14, lineHeight: 20 },
  hostedHint: { color: colors.muted, fontSize: 13, lineHeight: 18, textAlign: 'center' },
  primaryButton: {
    alignItems: 'center',
    backgroundColor: colors.accent,
    borderRadius: 10,
    justifyContent: 'center',
    minHeight: 52,
  },
  primaryButtonPressed: { backgroundColor: colors.accentPressed },
  primaryButtonText: { color: colors.onAccent, fontSize: 16, fontWeight: '700' },
  updateFooter: {
    borderTopColor: colors.borderSoft,
    borderTopWidth: 1,
    gap: 10,
    paddingTop: 14,
  },
  updateFooterMeta: { color: colors.muted, fontSize: 12.5, textAlign: 'center' },
  updateFooterActions: { flexDirection: 'row', gap: 10, justifyContent: 'center' },
  secondaryActionButton: {
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderRadius: 10,
    borderWidth: 1,
    flex: 1,
    justifyContent: 'center',
    minHeight: 42,
    paddingHorizontal: 12,
  },
  secondaryActionPressed: { backgroundColor: colors.accentSoft },
  secondaryActionText: { color: colors.accent, fontSize: 13.5, fontWeight: '600' },
  disabled: { opacity: 0.5 },
}));
