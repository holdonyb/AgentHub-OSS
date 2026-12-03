import { Ionicons } from '@expo/vector-icons';
import { AgentHubApiError } from '@agenthub/client-core';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ActivityIndicator,
   type GestureResponderEvent,
  Image,
  type LayoutChangeEvent,
  Modal,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import {
  computeMobileRemoteTap,
  createMobileRemoteAssistClient,
  parseMobileAhrfFrame,
  type MobileRemoteAssistApi,
  type MobileRemoteAssistQualityMode,
  type MobileRemoteAssistSessionRecord,
} from '../api';
import type { NativeAuthPayload, NativeWorkerSummary } from '../api/mobileApi';
import { createThemedStyles, useThemeColors } from '../ui/theme';

export type RemoteAssistApiAdapter = Partial<MobileRemoteAssistApi> & {
  me?: () => Promise<NativeAuthPayload>;
};

export interface MobileRemoteAssistModalProps {
  visible: boolean;
  worker: NativeWorkerSummary | null;
  initialMode: 'view' | 'unattended';
  canUnattended?: boolean;
  csrfToken: string;
  api: RemoteAssistApiAdapter;
  onClose(): void;
  onRequestError?(error: unknown): void;
}

type StageState = 'launcher' | 'pending_consent' | 'connecting' | 'connected';

function isStepUpError(error: unknown): boolean {
  if (!(error instanceof AgentHubApiError)) return false;
  if (error.status !== 401 && error.status !== 403) return false;
  return /step.?up/i.test(`${error.code ?? ''} ${error.message}`);
}

export function RemoteAssistModal({
  visible,
  worker,
  initialMode,
  canUnattended = false,
  csrfToken,
  api,
  onClose,
  onRequestError,
}: MobileRemoteAssistModalProps) {
  const styles = useStyles();
  const colors = useThemeColors();

  const resolvedApi: MobileRemoteAssistApi = useMemo(() => {
    const fallback = createMobileRemoteAssistClient({ me: api.me });
    return {
      getRemoteAssistStepUpStatus:
        api.getRemoteAssistStepUpStatus ?? fallback.getRemoteAssistStepUpStatus,
      verifyRemoteAssistStepUp:
        api.verifyRemoteAssistStepUp ?? fallback.verifyRemoteAssistStepUp,
      createRemoteAssistSession:
        api.createRemoteAssistSession ?? fallback.createRemoteAssistSession,
      getRemoteAssistSession:
        api.getRemoteAssistSession ?? fallback.getRemoteAssistSession,
      issueRemoteAssistWsTicket:
        api.issueRemoteAssistWsTicket ?? fallback.issueRemoteAssistWsTicket,
      stopRemoteAssistSession:
        api.stopRemoteAssistSession ?? fallback.stopRemoteAssistSession,
      buildRemoteAssistWsUrl:
        api.buildRemoteAssistWsUrl ?? fallback.buildRemoteAssistWsUrl,
    };
  }, [api]);

  const [mode, setMode] = useState<'view' | 'unattended'>(
    initialMode === 'unattended' && canUnattended ? 'unattended' : 'view',
  );
  const [qualityMode, setQualityMode] = useState<MobileRemoteAssistQualityMode>('smooth');
  const [stage, setStage] = useState<StageState>('launcher');
  const [stepUpChecked, setStepUpChecked] = useState(false);
  const [stepUpVerified, setStepUpVerified] = useState(false);
  const [stepUpPassword, setStepUpPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [noticeText, setNoticeText] = useState<string | null>(null);

  const [activeSession, setActiveSession] = useState<MobileRemoteAssistSessionRecord | null>(null);
  const [clientMode, setClientMode] = useState<'controller' | 'viewer'>('viewer');
  const [frameUri, setFrameUri] = useState<string | null>(null);
  const [screenSize, setScreenSize] = useState<{ width: number; height: number }>({
    width: 1920,
    height: 1080,
  });
  const [viewportBox, setViewportBox] = useState<{ width: number; height: number }>({
    width: 360,
    height: 220,
  });
  const [tapMarker, setTapMarker] = useState<{ nx: number; ny: number } | null>(null);
  const [isSecureDesktop, setIsSecureDesktop] = useState(false);

  const wsRef = useRef<WebSocket | null>(null);
  const activeSessionRef = useRef<MobileRemoteAssistSessionRecord | null>(null);
  const pollTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const qualityRef = useRef<MobileRemoteAssistQualityMode>(qualityMode);

  activeSessionRef.current = activeSession;
  qualityRef.current = qualityMode;

  const sendWsJson = useCallback((payload: Record<string, unknown>) => {
    const socket = wsRef.current;
    if (!socket || socket.readyState !== WebSocket.OPEN) return false;
    socket.send(JSON.stringify(payload));
    return true;
  }, []);

  const closeSocketOnly = useCallback(() => {
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (wsRef.current) {
      const sock = wsRef.current;
      wsRef.current = null;
      sock.onopen = null;
      sock.onmessage = null;
      sock.onerror = null;
      sock.onclose = null;
      try {
        if (sock.readyState === WebSocket.OPEN || sock.readyState === WebSocket.CONNECTING) {
          sock.close(1000, 'mobile_disconnect');
        }
      } catch {
        // Ignore already closed WebSocket errors.
      }
    }
  }, []);

  useEffect(() => {
    if (!visible) {
      const current = activeSessionRef.current;
      closeSocketOnly();
      setStage('launcher');
      setActiveSession(null);
      setFrameUri(null);
      setStepUpPassword('');
      setErrorText(null);
      setNoticeText(null);
      setTapMarker(null);
      if (current) {
        activeSessionRef.current = null;
        void resolvedApi.stopRemoteAssistSession(current.assist_session_id, csrfToken).catch(() => undefined);
      }
      return;
    }
    const nextMode = initialMode === 'unattended' && canUnattended ? 'unattended' : 'view';
    setMode(nextMode);
    setErrorText(null);
    setNoticeText(null);
  }, [visible, initialMode, canUnattended, closeSocketOnly, resolvedApi, csrfToken]);

  useEffect(() => {
    if (!visible || stage !== 'launcher') return;
    let active = true;
    setStepUpChecked(false);
    void resolvedApi
      .getRemoteAssistStepUpStatus()
      .then((status) => {
        if (!active) return;
        const notExpired =
          !status.expires_at || new Date(status.expires_at).getTime() > Date.now();
        setStepUpVerified(Boolean(status.verified && notExpired));
        setStepUpChecked(true);
      })
      .catch((err) => {
        if (!active) return;
        setStepUpChecked(true);
        if (!isStepUpError(err)) {
          onRequestError?.(err);
        }
      });
    return () => {
      active = false;
    };
  }, [visible, stage, resolvedApi, onRequestError]);

  const connectStream = useCallback(
    async (sessionRecord: MobileRemoteAssistSessionRecord) => {
      setBusy(true);
      setErrorText(null);
      setStage('connecting');
      setActiveSession(sessionRecord);
      setFrameUri(null);
      try {
        const ticketResp = await resolvedApi.issueRemoteAssistWsTicket(
          sessionRecord.assist_session_id,
          csrfToken,
        );
        closeSocketOnly();
        const effectiveClientMode =
          sessionRecord.mode === 'view' ? 'viewer' : ticketResp.client_mode;
        setClientMode(effectiveClientMode);
        const wsPath =
          ticketResp.ws_path ||
          sessionRecord.ws_path ||
          `/api/remote-assist/ws/${sessionRecord.assist_session_id}`;
        const wsUrl = await resolvedApi.buildRemoteAssistWsUrl(wsPath, ticketResp.ticket);
        const sock = new WebSocket(wsUrl);
        sock.binaryType = 'arraybuffer';
        wsRef.current = sock;

        sock.onopen = () => {
          setBusy(false);
          setStage('connected');
          sendWsJson({
            type: 'client_profile',
            client: 'mobile-native',
            full_frame_tiles: true,
          });
          sendWsJson({
            type: 'quality_mode',
            mode: qualityRef.current,
          });
          sendWsJson({ type: 'request_keyframe' });
        };

        sock.onmessage = (event: MessageEvent) => {
          const payload = event.data as unknown;
          const handleBuffer = (buf: ArrayBuffer) => {
            try {
              const parsed = parseMobileAhrfFrame(buf);
              if (parsed.screenWidth > 0 && parsed.screenHeight > 0) {
                setScreenSize({ width: parsed.screenWidth, height: parsed.screenHeight });
              }
              setIsSecureDesktop(parsed.flags.isSecureDesktop);
              if (parsed.imageUri) {
                setFrameUri(parsed.imageUri);
              }
              sendWsJson({
                type: 'ack',
                frame_seq: parsed.frameSeq,
                capture_ts_ms: parsed.captureTsMs,
              });
            } catch {
              // Ignore malformed binary frame.
            }
          };

          if (payload instanceof ArrayBuffer) {
            handleBuffer(payload);
            return;
          }
          if (ArrayBuffer.isView(payload)) {
            const copy = new Uint8Array(payload.byteLength);
            copy.set(new Uint8Array(payload.buffer, payload.byteOffset, payload.byteLength));
            handleBuffer(copy.buffer);
            return;
          }
          if (typeof payload === 'string') {
            try {
              const msg = JSON.parse(payload) as Record<string, unknown>;
              const mtype = typeof msg.type === 'string' ? msg.type : '';
              if (mtype === 'hello' && Array.isArray(msg.monitors)) {
                const first = msg.monitors[0] as Record<string, unknown> | undefined;
                if (
                  first &&
                  typeof first.width === 'number' &&
                  typeof first.height === 'number'
                ) {
                  setScreenSize({ width: first.width, height: first.height });
                }
              } else if (mtype === 'desktop_changed') {
                if (typeof msg.is_secure_desktop === 'boolean') {
                  setIsSecureDesktop(msg.is_secure_desktop);
                }
              } else if (mtype === 'error' && typeof msg.message === 'string') {
                setErrorText(msg.message);
              } else if (mtype === 'revoked' || mtype === 'stopped' || mtype === 'expired') {
                closeSocketOnly();
                setStage('launcher');
                setActiveSession(null);
                setNoticeText('远控会话已结束或权限已变更。');
              }
            } catch {
              // Ignore non-JSON control text.
            }
          }
        };

        sock.onerror = () => {
          setBusy(false);
          setErrorText('桌面画面连接中断，请检查网络后重试。');
        };

        sock.onclose = () => {
          setBusy(false);
          if (wsRef.current === sock) {
            wsRef.current = null;
            setStage('launcher');
            setActiveSession(null);
          }
        };
      } catch (err) {
        closeSocketOnly();
        setBusy(false);
        setStage('launcher');
        setActiveSession(null);
        if (!isStepUpError(err)) {
          onRequestError?.(err);
        }
        setErrorText(err instanceof Error ? err.message : '无法建立远端桌面连接');
      }
    },
    [closeSocketOnly, csrfToken, onRequestError, resolvedApi, sendWsJson],
  );

  useEffect(() => {
    if (!visible || stage !== 'pending_consent' || !activeSession) return;
    const sessionId = activeSession.assist_session_id;
    const timer = setInterval(() => {
      void resolvedApi
        .getRemoteAssistSession(sessionId)
        .then((latest) => {
          setActiveSession(latest);
          if (latest.state === 'active') {
            clearInterval(timer);
            if (pollTimerRef.current === timer) pollTimerRef.current = null;
            void connectStream(latest);
          } else if (latest.state === 'denied') {
            clearInterval(timer);
            if (pollTimerRef.current === timer) pollTimerRef.current = null;
            setStage('launcher');
            setActiveSession(null);
            setErrorText('被控电脑拒绝了本次看屏请求。');
          } else if (latest.state === 'expired' || latest.state === 'stopped') {
            clearInterval(timer);
            if (pollTimerRef.current === timer) pollTimerRef.current = null;
            setStage('launcher');
            setActiveSession(null);
            setNoticeText('看屏请求已超时或被取消。');
          }
        })
        .catch(() => undefined);
    }, 1200);
    pollTimerRef.current = timer;
    return () => {
      clearInterval(timer);
      if (pollTimerRef.current === timer) pollTimerRef.current = null;
    };
  }, [visible, stage, activeSession, resolvedApi, connectStream]);

  const startSession = useCallback(
    async (targetMode: 'view' | 'unattended') => {
      if (!worker || busy) return;
      setBusy(true);
      setErrorText(null);
      setNoticeText(null);
      try {
        const session = await resolvedApi.createRemoteAssistSession(
          {
            worker_id: worker.worker_id,
            mode: targetMode,
            ttl_minutes: 30,
            reason: targetMode === 'unattended' ? '移动端应急接管' : '移动端看屏排查',
          },
          csrfToken,
        );
        if (session.state === 'pending_consent') {
          setActiveSession(session);
          setStage('pending_consent');
          setBusy(false);
          return;
        }
        if (session.state === 'active') {
          await connectStream(session);
          return;
        }
        setBusy(false);
        setErrorText('远控会话未能启动');
      } catch (err) {
        setBusy(false);
        if (isStepUpError(err)) {
          setStepUpVerified(false);
          setErrorText('请先输入登录密码完成二次安全验证');
          return;
        }
        onRequestError?.(err);
        setErrorText(err instanceof Error ? err.message : '启动远控失败');
      }
    },
    [worker, busy, resolvedApi, csrfToken, connectStream, onRequestError],
  );

  const handleVerifyStepUpAndStart = async () => {
    if (!stepUpPassword.trim() || busy) return;
    setBusy(true);
    setErrorText(null);
    try {
      const verified = await resolvedApi.verifyRemoteAssistStepUp(stepUpPassword, csrfToken);
      setStepUpPassword('');
      if (!verified.verified) {
        setBusy(false);
        setErrorText('密码验证未通过，请重试');
        return;
      }
      setStepUpVerified(true);
      setBusy(false);
      await startSession('unattended');
    } catch (err) {
      setBusy(false);
      if (!isStepUpError(err)) {
        onRequestError?.(err);
      }
      setErrorText(err instanceof Error ? err.message : '登录密码核验失败，请检查后重试');
    }
  };

  const handleDisconnect = async () => {
    const current = activeSession;
    closeSocketOnly();
    setActiveSession(null);
    setFrameUri(null);
    setStage('launcher');
    if (current) {
      await resolvedApi
        .stopRemoteAssistSession(current.assist_session_id, csrfToken)
        .catch(() => undefined);
    }
    onClose();
  };

  const handleQualitySwitch = (next: MobileRemoteAssistQualityMode) => {
    setQualityMode(next);
    sendWsJson({ type: 'quality_mode', mode: next });
  };

  const handleViewportLayout = (event: LayoutChangeEvent) => {
    const { width, height } = event.nativeEvent.layout;
    if (width > 0 && height > 0) {
      setViewportBox({ width, height });
    }
  };

  const canControl =
    stage === 'connected' &&
    clientMode === 'controller' &&
    activeSession?.mode === 'unattended';

  const handleScreenTap = (event: GestureResponderEvent) => {
    if (stage !== 'connected') return;
    const locX = event.nativeEvent.locationX ?? viewportBox.width / 2;
    const locY = event.nativeEvent.locationY ?? viewportBox.height / 2;
    const mapped = computeMobileRemoteTap(
      locX,
      locY,
      viewportBox.width,
      viewportBox.height,
      screenSize.width,
      screenSize.height,
    );
    setTapMarker({ nx: mapped.nx, ny: mapped.ny });

    if (canControl) {
      sendWsJson({ type: 'mouse_move', nx: mapped.nx, ny: mapped.ny });
      sendWsJson({
        type: 'mouse_button',
        nx: mapped.nx,
        ny: mapped.ny,
        button: 'left',
        action: 'down',
      });
      sendWsJson({
        type: 'mouse_button',
        nx: mapped.nx,
        ny: mapped.ny,
        button: 'left',
        action: 'up',
      });
    } else {
      sendWsJson({
        type: 'pointer_laser',
        nx: mapped.nx,
        ny: mapped.ny,
        active: true,
        click_ripple: true,
      });
    }
  };

  const sendQuickKey = (action: 'enter' | 'esc' | 'tab' | 'space' | 'lock') => {
    if (!canControl) return;
    if (action === 'lock') {
      sendWsJson({ type: 'key_combo', combo: 'win_l' });
      return;
    }
    const keyMap: Record<
      Exclude<typeof action, 'lock'>,
      { vk: number; code: string; key: string }
    > = {
      enter: { vk: 0x0d, code: 'Enter', key: 'Enter' },
      esc: { vk: 0x1b, code: 'Escape', key: 'Escape' },
      tab: { vk: 0x09, code: 'Tab', key: 'Tab' },
      space: { vk: 0x20, code: 'Space', key: ' ' },
    };
    const item = keyMap[action];
    sendWsJson({ type: 'key_event', vk: item.vk, code: item.code, key: item.key, action: 'down' });
    sendWsJson({ type: 'key_event', vk: item.vk, code: item.code, key: item.key, action: 'up' });
  };

  if (!visible || !worker) return null;

  const workerTitle = worker.machine_name || worker.worker_id;
  const isLiveStage = stage === 'connecting' || stage === 'connected';
  const needsStepUp = mode === 'unattended' && (!stepUpChecked || !stepUpVerified);

  return (
    <Modal animationType="slide" onRequestClose={() => void handleDisconnect()} visible={visible}>
      <SafeAreaView style={styles.container}>
        <View style={styles.header}>
          <View style={styles.headerCopy}>
            <Text style={styles.eyebrow}>
              {isLiveStage
                ? canControl
                  ? '应急接管控制中'
                  : '只读看屏排查中'
                : '远程桌面与应急处理'}
            </Text>
            <Text numberOfLines={1} style={styles.title}>
              {workerTitle}
            </Text>
          </View>
          <Pressable
            accessibilityLabel="断开远控"
            accessibilityRole="button"
            onPress={() => void handleDisconnect()}
            style={({ pressed }) => [styles.disconnectButton, pressed && styles.pressed]}
          >
            <Ionicons color="#ffffff" name="power" size={15} />
            <Text style={styles.disconnectText}>断开远控</Text>
          </Pressable>
        </View>

        {!isLiveStage ? (
          <ScrollView contentContainerStyle={styles.launcherBody}>
            {errorText ? (
              <Text accessibilityRole="alert" style={styles.errorBanner}>
                {errorText}
              </Text>
            ) : null}
            {noticeText ? <Text style={styles.noticeBanner}>{noticeText}</Text> : null}

            <View style={styles.modeRow}>
              <Pressable
                accessibilityLabel="切换看屏排查模式"
                accessibilityRole="button"
                accessibilityState={{ selected: mode === 'view' }}
                onPress={() => {
                  setMode('view');
                  setErrorText(null);
                }}
                style={({ pressed }) => [
                  styles.modeCard,
                  mode === 'view' && styles.modeCardSelected,
                  pressed && styles.pressed,
                ]}
              >
                <Text style={styles.modeCardTitle}>看屏排查</Text>
                <Text style={styles.modeCardHint}>只读查看桌面画面，点击可发送激光笔标记</Text>
              </Pressable>

              {canUnattended ? (
                <Pressable
                  accessibilityLabel="切换应急接管模式"
                  accessibilityRole="button"
                  accessibilityState={{ selected: mode === 'unattended' }}
                  onPress={() => {
                    setMode('unattended');
                    setErrorText(null);
                  }}
                  style={({ pressed }) => [
                    styles.modeCard,
                    mode === 'unattended' && styles.modeCardSelected,
                    pressed && styles.pressed,
                  ]}
                >
                  <Text style={styles.modeCardTitle}>应急接管</Text>
                  <Text style={styles.modeCardHint}>点按触控点击远端屏幕，支持弹窗确认与快速锁屏</Text>
                </Pressable>
              ) : null}
            </View>

            {stage === 'pending_consent' ? (
              <View style={styles.card}>
                <ActivityIndicator color={colors.accent} />
                <Text style={styles.cardTitle}>正在等待被控电脑确认接入…</Text>
                <Text style={styles.cardBody}>
                  对方在桌面弹窗点击「允许接入」后将自动显示实时画面。
                </Text>
              </View>
            ) : needsStepUp ? (
              <View style={styles.card}>
                <Text style={styles.cardTitle}>二次密码验证</Text>
                <Text style={styles.cardBody}>
                  应急接管可直接操作远端桌面，请输入当前账号登录密码核验身份（15 分钟内免重复输入）。
                </Text>
                <TextInput
                  accessibilityLabel="二次核验登录密码"
                  autoCapitalize="none"
                  editable={!busy}
                  onChangeText={setStepUpPassword}
                  placeholder="输入当前账号登录密码"
                  placeholderTextColor={colors.muted}
                  secureTextEntry
                  style={styles.passwordInput}
                  value={stepUpPassword}
                />
                <Pressable
                  accessibilityLabel="确认密码并开启应急接管"
                  accessibilityRole="button"
                  disabled={busy || !stepUpPassword.trim()}
                  onPress={() => void handleVerifyStepUpAndStart()}
                  style={({ pressed }) => [
                    styles.primaryButton,
                    (busy || !stepUpPassword.trim()) && styles.disabled,
                    pressed && styles.pressed,
                  ]}
                >
                  <Text style={styles.primaryButtonText}>
                    {busy ? '正在核验…' : '确认密码并开启应急接管'}
                  </Text>
                </Pressable>
              </View>
            ) : (
              <Pressable
                accessibilityLabel={mode === 'unattended' ? '立即开启应急接管' : '立即开启看屏排查'}
                accessibilityRole="button"
                disabled={busy}
                onPress={() => void startSession(mode)}
                style={({ pressed }) => [
                  styles.primaryButton,
                  busy && styles.disabled,
                  pressed && styles.pressed,
                ]}
              >
                <Text style={styles.primaryButtonText}>
                  {busy
                    ? '正在唤醒远端画面…'
                    : mode === 'unattended'
                      ? '立即开启应急接管'
                      : '立即开启看屏排查'}
                </Text>
              </Pressable>
            )}
          </ScrollView>
        ) : (
          <View style={styles.liveStage}>
            <View style={styles.liveToolbar}>
              <Text style={styles.resolutionLabel}>
                {screenSize.width}×{screenSize.height}
                {isSecureDesktop ? ' · 安全桌面' : ''}
              </Text>
              <View style={styles.qualityGroup}>
                {(['smooth', 'auto', 'sharp'] as const).map((q) => {
                  const label = q === 'smooth' ? '弱网流畅' : q === 'auto' ? '自动' : '代码无损';
                  const active = qualityMode === q;
                  return (
                    <Pressable
                      accessibilityLabel={`画质 ${label}`}
                      accessibilityRole="button"
                      accessibilityState={{ selected: active }}
                      key={q}
                      onPress={() => handleQualitySwitch(q)}
                      style={[styles.qualityChip, active && styles.qualityChipActive]}
                    >
                      <Text
                        style={[styles.qualityChipText, active && styles.qualityChipTextActive]}
                      >
                        {label}
                      </Text>
                    </Pressable>
                  );
                })}
              </View>
            </View>

            {errorText ? (
              <Text accessibilityRole="alert" style={styles.errorBanner}>
                {errorText}
              </Text>
            ) : null}

            <Pressable
              accessibilityLabel="远端桌面触控画布"
              accessibilityRole="button"
              onLayout={handleViewportLayout}
              onPress={handleScreenTap}
              style={styles.viewport}
            >
              {frameUri ? (
                <Image
                  accessibilityLabel="远端实时画面"
                  resizeMode="contain"
                  source={{ uri: frameUri }}
                  style={styles.remoteImage}
                />
              ) : (
                <View style={styles.waitingBox}>
                  <ActivityIndicator color={colors.accent} />
                  <Text style={styles.waitingText}>
                    {stage === 'connecting'
                      ? '正在建立加密桌面通道…'
                      : '已连接，正在接收首帧画面…'}
                  </Text>
                </View>
              )}
              {tapMarker ? (
                <View
                  pointerEvents="none"
                  style={[
                    styles.tapIndicator,
                    {
                      left: `${Math.round(tapMarker.nx * 100)}%`,
                      top: `${Math.round(tapMarker.ny * 100)}%`,
                    },
                  ]}
                />
              ) : null}
            </Pressable>

            {canControl ? (
              <View style={styles.quickKeysBar}>
                <Text style={styles.quickKeysHint}>点按画面即可左键点击 · 常用应急按键：</Text>
                <ScrollView
                  contentContainerStyle={styles.quickKeysRow}
                  horizontal
                  showsHorizontalScrollIndicator={false}
                >
                  {(
                    [
                      { key: 'enter', label: '确认 Enter' },
                      { key: 'esc', label: '取消 Esc' },
                      { key: 'tab', label: 'Tab' },
                      { key: 'space', label: '空格' },
                      { key: 'lock', label: '锁定' },
                    ] as const
                  ).map((btn) => (
                    <Pressable
                      accessibilityLabel={`发送快捷键 ${btn.label}`}
                      accessibilityRole="button"
                      key={btn.key}
                      onPress={() => sendQuickKey(btn.key)}
                      style={({ pressed }) => [styles.quickKeyButton, pressed && styles.pressed]}
                    >
                      <Text style={styles.quickKeyText}>{btn.label}</Text>
                    </Pressable>
                  ))}
                </ScrollView>
              </View>
            ) : (
              <View style={styles.quickKeysBar}>
                <Text style={styles.quickKeysHint}>
                  当前为只读看屏模式，点按画面可向远端发送高亮激光笔指示。
                </Text>
              </View>
            )}
          </View>
        )}
      </SafeAreaView>
    </Modal>
  );
}

const useStyles = createThemedStyles((colors) =>
  StyleSheet.create({
    container: { backgroundColor: colors.canvas, flex: 1 },
    header: {
      alignItems: 'center',
      borderBottomColor: colors.border,
      borderBottomWidth: 1,
      flexDirection: 'row',
      gap: 10,
      justifyContent: 'space-between',
      paddingHorizontal: 16,
      paddingVertical: 12,
    },
    headerCopy: { flex: 1, gap: 2 },
    eyebrow: { color: colors.accent, fontSize: 11, fontWeight: '700' },
    title: { color: colors.text, fontSize: 17, fontWeight: '700' },
    disconnectButton: {
      alignItems: 'center',
      backgroundColor: colors.danger,
      borderRadius: 8,
      flexDirection: 'row',
      gap: 5,
      minHeight: 36,
      paddingHorizontal: 12,
    },
    disconnectText: { color: '#ffffff', fontSize: 13, fontWeight: '700' },
    launcherBody: { gap: 14, padding: 16 },
    errorBanner: {
      backgroundColor: colors.dangerSoft,
      borderRadius: 8,
      color: colors.danger,
      fontSize: 13,
      lineHeight: 19,
      padding: 11,
    },
    noticeBanner: {
      backgroundColor: colors.accentSoft,
      borderRadius: 8,
      color: colors.accent,
      fontSize: 13,
      lineHeight: 19,
      padding: 11,
    },
    modeRow: { gap: 10 },
    modeCard: {
      backgroundColor: colors.surface,
      borderColor: colors.border,
      borderRadius: 12,
      borderWidth: 1,
      gap: 4,
      padding: 14,
    },
    modeCardSelected: {
      backgroundColor: colors.accentSoft,
      borderColor: colors.accent,
    },
    modeCardTitle: { color: colors.text, fontSize: 15, fontWeight: '700' },
    modeCardHint: { color: colors.muted, fontSize: 12, lineHeight: 18 },
    card: {
      backgroundColor: colors.surface,
      borderColor: colors.border,
      borderRadius: 12,
      borderWidth: 1,
      gap: 10,
      padding: 16,
    },
    cardTitle: { color: colors.text, fontSize: 15, fontWeight: '700' },
    cardBody: { color: colors.muted, fontSize: 13, lineHeight: 19 },
    passwordInput: {
      backgroundColor: colors.canvas,
      borderColor: colors.border,
      borderRadius: 8,
      borderWidth: 1,
      color: colors.text,
      fontSize: 14,
      minHeight: 42,
      paddingHorizontal: 12,
    },
    primaryButton: {
      alignItems: 'center',
      backgroundColor: colors.accent,
      borderRadius: 10,
      justifyContent: 'center',
      minHeight: 44,
      paddingHorizontal: 16,
    },
    primaryButtonText: { color: '#ffffff', fontSize: 14, fontWeight: '700' },
    liveStage: { flex: 1, gap: 8, padding: 12 },
    liveToolbar: {
      alignItems: 'center',
      flexDirection: 'row',
      justifyContent: 'space-between',
    },
    resolutionLabel: { color: colors.muted, fontSize: 12, fontWeight: '600' },
    qualityGroup: { flexDirection: 'row', gap: 6 },
    qualityChip: {
      backgroundColor: colors.surface,
      borderColor: colors.border,
      borderRadius: 6,
      borderWidth: 1,
      paddingHorizontal: 9,
      paddingVertical: 5,
    },
    qualityChipActive: {
      backgroundColor: colors.accentSoft,
      borderColor: colors.accent,
    },
    qualityChipText: { color: colors.muted, fontSize: 11, fontWeight: '600' },
    qualityChipTextActive: { color: colors.accent },
    viewport: {
      alignItems: 'center',
      backgroundColor: '#05080f',
      borderRadius: 12,
      flex: 1,
      justifyContent: 'center',
      overflow: 'hidden',
      position: 'relative',
    },
    remoteImage: { height: '100%', width: '100%' },
    waitingBox: { alignItems: 'center', gap: 10, padding: 20 },
    waitingText: { color: '#9fb0c7', fontSize: 13 },
    tapIndicator: {
      backgroundColor: 'rgba(56, 189, 248, 0.35)',
      borderColor: '#38bdf8',
      borderRadius: 12,
      borderWidth: 2,
      height: 24,
      marginLeft: -12,
      marginTop: -12,
      position: 'absolute',
      width: 24,
    },
    quickKeysBar: {
      backgroundColor: colors.surface,
      borderColor: colors.border,
      borderRadius: 12,
      borderWidth: 1,
      gap: 8,
      padding: 12,
    },
    quickKeysHint: { color: colors.muted, fontSize: 12 },
    quickKeysRow: { flexDirection: 'row', gap: 8 },
    quickKeyButton: {
      alignItems: 'center',
      backgroundColor: colors.surfaceMuted,
      borderColor: colors.border,
      borderRadius: 8,
      borderWidth: 1,
      justifyContent: 'center',
      minHeight: 38,
      paddingHorizontal: 14,
    },
    quickKeyText: { color: colors.text, fontSize: 13, fontWeight: '700' },
    disabled: { opacity: 0.45 },
    pressed: { opacity: 0.65 },
  }),
);
