import {
  Camera,
  Check,
  Clipboard,
  Crosshair,
  Eye,
  Keyboard,
  Lock,
  Maximize2,
  Minimize2,
  Monitor,
  MousePointerClick,
  Pin,
  PowerOff,
  RefreshCw,
  Send,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Upload,
  Users,
  X,
} from 'lucide-react';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type DragEvent as ReactDragEvent,
  type FormEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type WheelEvent as ReactWheelEvent,
} from 'react';
import { createPortal } from 'react-dom';
import { AgentHubApiError } from '@agenthub/client-core';
import type { Role } from '@agenthub/protocol';
import { pickLocale, type LocaleCode } from '../../i18n';
import {
  AhrfCanvasRenderer,
  computeNormalizedCanvasPoint,
  mapKeyboardEventToWindowsVk,
  mapPointerButtonName,
  projectNormalizedPointToOverlay,
  type AhrfTelemetrySnapshot,
} from './ahrfClient';
import {
  approveRemoteAssistSession,
  buildRemoteAssistWsUrl,
  createRemoteAssistSession,
  denyRemoteAssistSession,
  enableRemoteAssistSystemBridge,
  getRemoteAssistSession,
  getStepUpStatus,
  isInferenceOnlyWorker,
  issueRemoteAssistWsTicket,
  listActiveRemoteAssistSessions,
  setRemoteAssistClipboard,
  stopRemoteAssistSession,
  verifyStepUpPassword,
  type RemoteAssistClientMode,
  type RemoteAssistMode,
  type RemoteAssistMonitorInfo,
  type RemoteAssistQualityMode,
  type RemoteAssistSessionRecord,
} from './remoteAssistApi';
import './remote-assist.css';

export interface RemoteAssistWorkerSummary {
  worker_id: string;
  machine_name?: string;
  os?: string;
  status?: string;
  inference_only?: boolean;
  capabilities?: Record<string, unknown>;
}

export interface RemoteAssistModalProps {
  open: boolean;
  spaceId: string;
  csrfToken?: string;
  locale: LocaleCode;
  userRole: Role;
  userEmail?: string;
  workers: RemoteAssistWorkerSummary[];
  initialWorkerId?: string | null;
  linkedSessionId?: string | null;
  linkedSessionTitle?: string | null;
  onClose: () => void;
}

interface PeerLaserState {
  id: string;
  nx: number;
  ny: number;
  email: string;
  updatedAt: number;
}

interface LaserRipple {
  id: number;
  nx: number;
  ny: number;
}

type NavigatorWithKeyboardLock = Navigator & {
  keyboard?: {
    lock?: (keyCodes?: string[]) => Promise<void>;
    unlock?: () => void;
  };
};

interface TelemetryUiState {
  hasFirstFrame: boolean;
  losslessPolished: boolean;
  screenWidth: number;
  screenHeight: number;
  fps: number;
  kbps: number;
  rttMs: number | null;
  flags: {
    cursorVisible: boolean;
    isSecureDesktop: boolean;
    uacElevationNeeded: boolean;
    inputEnabled: boolean;
  };
}

interface TelemetryHudStats {
  fps: number;
  kbps: number;
  rttMs: number | null;
}

const TELEMETRY_HUD_THROTTLE_MS = 400;

const INITIAL_TELEMETRY_UI: TelemetryUiState = {
  hasFirstFrame: false,
  losslessPolished: false,
  screenWidth: 0,
  screenHeight: 0,
  fps: 0,
  kbps: 0,
  rttMs: null,
  flags: {
    cursorVisible: false,
    isSecureDesktop: false,
    uacElevationNeeded: false,
    inputEnabled: true,
  },
};

export const MAX_TEXT_INPUT_CHARS = 2000;
export const TEXT_INPUT_CHUNK_CHARS = 1500;
export const MAX_REMOTE_DROP_FILE_BYTES = 50 * 1024 * 1024;

export type RemoteAssistAdaptiveQualityMode = 'auto' | 'sharp' | 'smooth';

export interface RemoteAssistFileDropResult {
  file_name: string;
  saved_path: string;
  size_bytes: number;
  sha256: string;
}

export function normalizeQualityModeOption(value: string): RemoteAssistAdaptiveQualityMode {
  if (value === 'sharp' || value === 'sharp_text') return 'sharp';
  if (value === 'smooth' || value === 'smooth_motion') return 'smooth';
  return 'auto';
}

export function normalizeQualityProfile(value: string): RemoteAssistQualityMode {
  if (value === 'sharp' || value === 'sharp_text') return 'sharp_text';
  if (value === 'smooth' || value === 'smooth_motion') return 'smooth_motion';
  return 'auto';
}

export async function uploadRemoteAssistFile(
  assistSessionId: string,
  file: File,
  csrfToken?: string,
  spaceId?: string | null,
): Promise<RemoteAssistFileDropResult> {
  const headers: Record<string, string> = {
    'Content-Type': file.type || 'application/octet-stream',
    'X-File-Name': encodeURIComponent(file.name),
  };
  if (csrfToken) headers['X-CSRF-Token'] = csrfToken;
  if (spaceId) headers['X-AgentHub-Space'] = spaceId;
  const response = await globalThis.fetch(
    `/api/remote-assist/sessions/${encodeURIComponent(assistSessionId)}/files`,
    {
      method: 'POST',
      credentials: 'include',
      headers,
      body: file,
    },
  );
  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as
      | { detail?: { message?: unknown; code?: unknown } | string; message?: unknown }
      | null;
    const detail = payload?.detail;
    const msg =
      (typeof detail === 'object' && detail && typeof detail.message === 'string' && detail.message) ||
      (typeof detail === 'string' && detail) ||
      (typeof payload?.message === 'string' && payload.message) ||
      `文件投递失败 (${response.status})`;
    const code =
      typeof detail === 'object' && detail && typeof detail.code === 'string' ? detail.code : null;
    throw new AgentHubApiError({ status: response.status, code, message: msg, detail: payload });
  }
  return (await response.json()) as RemoteAssistFileDropResult;
}

export function chunkTextInputPayload(text: string, maxChars = TEXT_INPUT_CHUNK_CHARS): string[] {
  const capped = Array.from(text).slice(0, MAX_TEXT_INPUT_CHARS);
  if (capped.length === 0) return [];
  const chunks: string[] = [];
  for (let index = 0; index < capped.length; index += maxChars) {
    chunks.push(capped.slice(index, index + maxChars).join(''));
  }
  return chunks;
}

export function RemoteAssistModal({
  open,
  spaceId,
  csrfToken,
  locale,
  userRole,
  userEmail,
  workers,
  initialWorkerId,
  linkedSessionId,
  linkedSessionTitle,
  onClose,
}: RemoteAssistModalProps) {
  const tr = useCallback(
    (zhHans: string, en: string, zhHant?: string) => pickLocale(locale, zhHans, en, zhHant),
    [locale],
  );

  const eligibleWorkers = useMemo(
    () => workers.filter((worker) => !isInferenceOnlyWorker(worker)),
    [workers],
  );

  const isPrivilegedRole = userRole === 'owner' || userRole === 'admin';
  const defaultMode: RemoteAssistMode = isPrivilegedRole ? 'unattended' : 'view';

  const [selectedWorkerId, setSelectedWorkerId] = useState<string>('');
  const [mode, setMode] = useState<RemoteAssistMode>(defaultMode);
  const [ttlMinutes, setTtlMinutes] = useState<number>(30);
  const [reason, setReason] = useState<string>('');
  const [shareOffer, setShareOffer] = useState<boolean>(false);

  const [stepUpChecked, setStepUpChecked] = useState<boolean>(false);
  const [stepUpVerified, setStepUpVerified] = useState<boolean>(false);
  const [stepUpExpiresAt, setStepUpExpiresAt] = useState<string | null>(null);
  const [stepUpPassword, setStepUpPassword] = useState<string>('');
  const [stepUpBusy, setStepUpBusy] = useState<boolean>(false);

  const [spaceSessions, setSpaceSessions] = useState<RemoteAssistSessionRecord[]>([]);
  const [activeSession, setActiveSession] = useState<RemoteAssistSessionRecord | null>(null);
  const [clientMode, setClientMode] = useState<RemoteAssistClientMode>('controller');
  const [stage, setStage] = useState<'launcher' | 'pending_consent' | 'connecting' | 'connected'>('launcher');

  const [busy, setBusy] = useState<boolean>(false);
  const [errorText, setErrorText] = useState<string>('');
  const [infoText, setInfoText] = useState<string>('');

  const [monitors, setMonitors] = useState<RemoteAssistMonitorInfo[]>([]);
  const [selectedMonitor, setSelectedMonitor] = useState<number>(0);
  const [qualityOption, setQualityOption] = useState<RemoteAssistAdaptiveQualityMode>('auto');
  const [scaleMode, setScaleMode] = useState<'fit' | 'actual'>('fit');
  const [isFullscreen, setIsFullscreen] = useState<boolean>(false);
  const [hudPinned, setHudPinned] = useState<boolean>(true);
  const [hudCollapsed, setHudCollapsed] = useState<boolean>(false);
  const [laserToolActive, setLaserToolActive] = useState<boolean>(false);
  const [dragOverlayActive, setDragOverlayActive] = useState<boolean>(false);
  const [fileDropBusy, setFileDropBusy] = useState<boolean>(false);
  const [fileDropStatus, setFileDropStatus] = useState<{
    tone: 'uploading' | 'success' | 'error';
    message: string;
    detail?: string;
  } | null>(null);

  const [openPopover, setOpenPopover] = useState<'keys' | 'text' | 'clipboard' | null>(null);
  const [textInputDraft, setTextInputDraft] = useState<string>('');
  const [clipboardEnabled, setClipboardEnabled] = useState<boolean>(false);
  const [clipboardBusy, setClipboardBusy] = useState<boolean>(false);
  const [clipboardDraft, setClipboardDraft] = useState<string>('');
  const [remoteClipboardText, setRemoteClipboardText] = useState<string>('');
  const [uacBannerDismissed, setUacBannerDismissed] = useState<boolean>(false);
  const [systemBridgeBusy, setSystemBridgeBusy] = useState<boolean>(false);
  const [systemBridgeRequestedWorkers, setSystemBridgeRequestedWorkers] = useState<Record<string, boolean>>({});
  const [pendingSystemBridgeAfterStepUp, setPendingSystemBridgeAfterStepUp] = useState<boolean>(false);

  const [telemetryControl, setTelemetryControl] = useState<TelemetryUiState>(INITIAL_TELEMETRY_UI);
  const hudStats = telemetryControl;
  const [canvasRect, setCanvasRect] = useState<{ width: number; height: number }>({ width: 0, height: 0 });
  const [localLaser, setLocalLaser] = useState<{ nx: number; ny: number; active: boolean }>({
    nx: 0.5,
    ny: 0.5,
    active: false,
  });
  const [peerLasers, setPeerLasers] = useState<PeerLaserState[]>([]);
  const [ripples, setRipples] = useState<LaserRipple[]>([]);

  const stageShellRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const remoteCursorRef = useRef<HTMLDivElement | null>(null);
  const cachedCanvasRectRef = useRef<{ left: number; top: number; width: number; height: number } | null>(null);
  const canvasRectDirtyRef = useRef<boolean>(true);
  const canvasRectStateRef = useRef<{ width: number; height: number }>({ width: 0, height: 0 });
  const selectedMonitorRef = useRef<number>(selectedMonitor);
  const telemetryUiRef = useRef<TelemetryUiState>(telemetryControl);
  const scaleModeRef = useRef<'fit' | 'actual'>(scaleMode);
  const latestScreenGeomRef = useRef<{ width: number; height: number }>({ width: 0, height: 0 });
  const latestCursorRef = useRef<{ x: number; y: number; visible: boolean }>({ x: 0, y: 0, visible: false });
  const statsThrottleTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastStatsCommitAtRef = useRef<number>(0);
  const pendingHudStatsRef = useRef<TelemetryHudStats | null>(null);
  const pointerMoveRafRef = useRef<number | null>(null);
  const pendingPointerMoveRef = useRef<{ clientX: number; clientY: number } | null>(null);
  const isLaserInteractionRef = useRef<boolean>(false);
  const canInjectInputRef = useRef<boolean>(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const dragDepthRef = useRef<number>(0);
  const fileToastTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const rendererRef = useRef<AhrfCanvasRenderer | null>(null);
  const pressedVksRef = useRef<Set<number>>(new Set());
  const lastPointerNormRef = useRef<{ nx: number; ny: number } | null>(null);
  const rippleSeqRef = useRef<number>(1);
  const rippleTimersRef = useRef<Set<ReturnType<typeof setTimeout>>>(new Set());
  const collapseTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pingTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const consentPollTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const consentAbortRef = useRef<AbortController | null>(null);
  const activeSessionRef = useRef<RemoteAssistSessionRecord | null>(null);
  const ownedSessionRef = useRef<boolean>(false);
  const csrfTokenRef = useRef<string | undefined>(csrfToken);
  const spaceIdRef = useRef<string>(spaceId);
  const qualityOptionRef = useRef<RemoteAssistAdaptiveQualityMode>(qualityOption);

  activeSessionRef.current = activeSession;
  csrfTokenRef.current = csrfToken;
  spaceIdRef.current = spaceId;
  qualityOptionRef.current = qualityOption;
  selectedMonitorRef.current = selectedMonitor;
  telemetryUiRef.current = telemetryControl;
  scaleModeRef.current = scaleMode;
  canvasRectStateRef.current = canvasRect;

  const updateRemoteCursorTransform = useCallback(() => {
    const cursorEl = remoteCursorRef.current;
    const cursorState = latestCursorRef.current;
    const screenGeom = latestScreenGeomRef.current;
    if (!cursorEl || !cursorState.visible || screenGeom.width <= 0 || screenGeom.height <= 0) return;
    const rectState = canvasRectStateRef.current;
    const box = {
      width: rectState.width || screenGeom.width || 1920,
      height: rectState.height || screenGeom.height || 1080,
    };
    const pos = projectNormalizedPointToOverlay(
      cursorState.x / Math.max(1, screenGeom.width),
      cursorState.y / Math.max(1, screenGeom.height),
      box,
      screenGeom.width,
      screenGeom.height,
      scaleModeRef.current,
    );
    cursorEl.style.transform = `translate3d(${pos.x}px, ${pos.y}px, 0)`;
  }, []);

  const bindRemoteCursorRef = useCallback(
    (node: HTMLDivElement | null) => {
      remoteCursorRef.current = node;
      if (node) {
        updateRemoteCursorTransform();
      }
    },
    [updateRemoteCursorTransform],
  );

  const cancelPendingPointerMove = useCallback(() => {
    if (pointerMoveRafRef.current !== null) {
      if (typeof globalThis.cancelAnimationFrame === 'function') {
        globalThis.cancelAnimationFrame(pointerMoveRafRef.current);
      }
      pointerMoveRafRef.current = null;
    }
    pendingPointerMoveRef.current = null;
  }, []);

  const clearStatsThrottle = useCallback(() => {
    if (statsThrottleTimerRef.current !== null) {
      clearTimeout(statsThrottleTimerRef.current);
      statsThrottleTimerRef.current = null;
    }
    pendingHudStatsRef.current = null;
    lastStatsCommitAtRef.current = 0;
  }, []);

  const commitHudStatsIfChanged = useCallback((next: TelemetryHudStats) => {
    const prev = telemetryUiRef.current;
    if (prev.fps === next.fps && prev.kbps === next.kbps && prev.rttMs === next.rttMs) {
      return;
    }
    const nextUi: TelemetryUiState = {
      ...prev,
      fps: next.fps,
      kbps: next.kbps,
      rttMs: next.rttMs,
    };
    telemetryUiRef.current = nextUi;
    setTelemetryControl(nextUi);
  }, []);

  const handleIncomingTelemetryThrottled = useCallback(
    (snapshot: AhrfTelemetrySnapshot) => {
      latestScreenGeomRef.current = {
        width: snapshot.screenWidth,
        height: snapshot.screenHeight,
      };
      latestCursorRef.current = {
        x: snapshot.cursorX,
        y: snapshot.cursorY,
        visible: snapshot.flags.cursorVisible,
      };
      updateRemoteCursorTransform();

      if (snapshot.flags.inputEnabled === false) {
        cancelPendingPointerMove();
      }

      if (selectedMonitorRef.current !== snapshot.monitorIndex) {
        selectedMonitorRef.current = snapshot.monitorIndex;
        setSelectedMonitor(snapshot.monitorIndex);
      }

      const hasFirstFrame = snapshot.lastFrameSeq !== null;
      const nextStats: TelemetryHudStats = {
        fps: snapshot.fps,
        kbps: snapshot.kbps,
        rttMs: snapshot.rttMs,
      };
      const now = Date.now();
      const elapsed = now - lastStatsCommitAtRef.current;
      const shouldCommitStatsNow = lastStatsCommitAtRef.current === 0 || elapsed >= TELEMETRY_HUD_THROTTLE_MS;

      if (shouldCommitStatsNow) {
        if (statsThrottleTimerRef.current !== null) {
          clearTimeout(statsThrottleTimerRef.current);
          statsThrottleTimerRef.current = null;
        }
        pendingHudStatsRef.current = null;
        lastStatsCommitAtRef.current = now;
      } else {
        pendingHudStatsRef.current = nextStats;
        if (statsThrottleTimerRef.current === null) {
          const remainingMs = Math.max(1, TELEMETRY_HUD_THROTTLE_MS - elapsed);
          statsThrottleTimerRef.current = setTimeout(() => {
            statsThrottleTimerRef.current = null;
            const pending = pendingHudStatsRef.current;
            pendingHudStatsRef.current = null;
            if (pending) {
              lastStatsCommitAtRef.current = Date.now();
              commitHudStatsIfChanged(pending);
            }
          }, remainingMs);
        }
      }

      const prev = telemetryUiRef.current;
      const controlUnchanged =
        prev.hasFirstFrame === hasFirstFrame &&
        prev.losslessPolished === snapshot.losslessPolished &&
        prev.screenWidth === snapshot.screenWidth &&
        prev.screenHeight === snapshot.screenHeight &&
        prev.flags.cursorVisible === snapshot.flags.cursorVisible &&
        prev.flags.isSecureDesktop === snapshot.flags.isSecureDesktop &&
        prev.flags.uacElevationNeeded === snapshot.flags.uacElevationNeeded &&
        prev.flags.inputEnabled === snapshot.flags.inputEnabled;
      const targetFps = shouldCommitStatsNow ? nextStats.fps : prev.fps;
      const targetKbps = shouldCommitStatsNow ? nextStats.kbps : prev.kbps;
      const targetRttMs = shouldCommitStatsNow ? nextStats.rttMs : prev.rttMs;
      const statsUnchanged =
        prev.fps === targetFps && prev.kbps === targetKbps && prev.rttMs === targetRttMs;

      if (!controlUnchanged || !statsUnchanged) {
        const nextUi: TelemetryUiState = {
          hasFirstFrame,
          losslessPolished: snapshot.losslessPolished,
          screenWidth: snapshot.screenWidth,
          screenHeight: snapshot.screenHeight,
          fps: targetFps,
          kbps: targetKbps,
          rttMs: targetRttMs,
          flags: {
            cursorVisible: snapshot.flags.cursorVisible,
            isSecureDesktop: snapshot.flags.isSecureDesktop,
            uacElevationNeeded: snapshot.flags.uacElevationNeeded,
            inputEnabled: snapshot.flags.inputEnabled,
          },
        };
        telemetryUiRef.current = nextUi;
        setTelemetryControl(nextUi);
      }
    },
    [cancelPendingPointerMove, commitHudStatsIfChanged, updateRemoteCursorTransform],
  );

  const sendWsJson = useCallback((payload: Record<string, unknown>) => {
    const socket = wsRef.current;
    if (!socket || socket.readyState !== WebSocket.OPEN) return false;
    socket.send(JSON.stringify(payload));
    return true;
  }, []);

  const releaseAllHeldKeys = useCallback(() => {
    if (pressedVksRef.current.size === 0) return;
    for (const vk of pressedVksRef.current) {
      sendWsJson({ type: 'key_event', vk, action: 'up' });
    }
    pressedVksRef.current.clear();
  }, [sendWsJson]);

  const teardownLiveTransport = useCallback(() => {
    cancelPendingPointerMove();
    clearStatsThrottle();
    releaseAllHeldKeys();
    if (pingTimerRef.current) {
      clearInterval(pingTimerRef.current);
      pingTimerRef.current = null;
    }
    if (collapseTimerRef.current) {
      clearTimeout(collapseTimerRef.current);
      collapseTimerRef.current = null;
    }
    if (fileToastTimerRef.current) {
      clearTimeout(fileToastTimerRef.current);
      fileToastTimerRef.current = null;
    }
    dragDepthRef.current = 0;
    setDragOverlayActive(false);
    for (const timer of rippleTimersRef.current) {
      clearTimeout(timer);
    }
    rippleTimersRef.current.clear();
    if (wsRef.current) {
      const socket = wsRef.current;
      wsRef.current = null;
      socket.onopen = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      try {
        if (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING) {
          socket.close(1000, 'client_disconnect');
        }
      } catch {
        // Ignore close errors on already closing sockets.
      }
    }
    if (rendererRef.current) {
      rendererRef.current.dispose();
      rendererRef.current = null;
    }
    try {
      (navigator as NavigatorWithKeyboardLock).keyboard?.unlock?.();
    } catch {
      // Optional browser capability.
    }
  }, [cancelPendingPointerMove, clearStatsThrottle, releaseAllHeldKeys]);

  // Select default machine when opening or when workers update.
  useEffect(() => {
    if (!open) return;
    setSelectedWorkerId((current) => {
      if (initialWorkerId && eligibleWorkers.some((w) => w.worker_id === initialWorkerId)) {
        return initialWorkerId;
      }
      if (current && eligibleWorkers.some((w) => w.worker_id === current)) {
        return current;
      }
      const online = eligibleWorkers.find((w) => w.status === 'online');
      return online?.worker_id ?? eligibleWorkers[0]?.worker_id ?? '';
    });
  }, [open, initialWorkerId, eligibleWorkers]);

  useEffect(() => {
    if (!open) return;
    if (linkedSessionId && !reason) {
      setReason(
        linkedSessionTitle
          ? tr(`协助处理会话「${linkedSessionTitle}」的桌面交互`, `Assist desktop interaction for "${linkedSessionTitle}"`)
          : tr('协助处理会话中的登录或系统弹窗', 'Assist with sign-in or system prompt in session'),
      );
    }
  }, [open, linkedSessionId, linkedSessionTitle, reason, tr]);

  const refreshLauncherData = useCallback(
    async (signal?: AbortSignal) => {
      const [stepResult, sessionsResult] = await Promise.allSettled([
        getStepUpStatus(spaceId, signal),
        listActiveRemoteAssistSessions(spaceId, signal),
      ]);
      if (signal?.aborted) return;
      if (stepResult.status === 'fulfilled') {
        const notExpired =
          !stepResult.value.expires_at || new Date(stepResult.value.expires_at).getTime() > Date.now();
        setStepUpVerified(Boolean(stepResult.value.verified && notExpired));
        setStepUpExpiresAt(stepResult.value.expires_at ?? null);
      }
      setStepUpChecked(true);
      if (sessionsResult.status === 'fulfilled') {
        setSpaceSessions(sessionsResult.value);
      }
    },
    [spaceId],
  );

  useEffect(() => {
    if (!open || stage !== 'launcher') return;
    const controller = new AbortController();
    void refreshLauncherData(controller.signal);
    const timer = setInterval(() => {
      void listActiveRemoteAssistSessions(spaceId, controller.signal)
        .then((items) => {
          if (!controller.signal.aborted) setSpaceSessions(items);
        })
        .catch(() => undefined);
    }, 3500);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, [open, stage, spaceId, refreshLauncherData]);

  const spawnRipple = useCallback((nx: number, ny: number) => {
    const id = rippleSeqRef.current++;
    setRipples((current) => [...current.slice(-6), { id, nx, ny }]);
    const timer = setTimeout(() => {
      rippleTimersRef.current.delete(timer);
      setRipples((current) => current.filter((item) => item.id !== id));
    }, 660);
    rippleTimersRef.current.add(timer);
  }, []);

  const connectSessionStream = useCallback(
    async (sessionRecord: RemoteAssistSessionRecord, isOwner: boolean) => {
      setBusy(true);
      setErrorText('');
      setInfoText('');
      setStage('connecting');
      setActiveSession(sessionRecord);
      setClipboardEnabled(Boolean(sessionRecord.clipboard_enabled));
      setUacBannerDismissed(false);
      ownedSessionRef.current = isOwner;

      try {
        const ticketResp = await issueRemoteAssistWsTicket(sessionRecord.assist_session_id, csrfToken, spaceId);
        teardownLiveTransport();

        const effectiveClientMode: RemoteAssistClientMode =
          sessionRecord.mode === 'view' ? 'viewer' : ticketResp.client_mode;
        setClientMode(effectiveClientMode);
        setLaserToolActive(effectiveClientMode === 'viewer');

        const renderer = new AhrfCanvasRenderer({
          canvas: canvasRef.current,
          onAck: (ack) => {
            sendWsJson(ack as unknown as Record<string, unknown>);
          },
          onTelemetry: (snapshot) => {
            handleIncomingTelemetryThrottled(snapshot);
          },
        });
        rendererRef.current = renderer;

        const wsUrl = buildRemoteAssistWsUrl(ticketResp.ws_path, ticketResp.ticket);
        const socket = new WebSocket(wsUrl);
        socket.binaryType = 'arraybuffer';
        wsRef.current = socket;

        socket.onopen = () => {
          setStage('connected');
          setBusy(false);
          sendWsJson({ type: 'quality_mode', mode: qualityOptionRef.current });
          const pingMsg = renderer.createPing();
          sendWsJson(pingMsg as unknown as Record<string, unknown>);
        };

        socket.onmessage = (event: MessageEvent) => {
          const { data } = event;
          if (data instanceof ArrayBuffer) {
            void renderer.pushFrame(data).catch(() => undefined);
            return;
          }
          if (ArrayBuffer.isView(data)) {
            const copy = new Uint8Array(data.byteLength);
            copy.set(new Uint8Array(data.buffer, data.byteOffset, data.byteLength));
            void renderer.pushFrame(copy.buffer).catch(() => undefined);
            return;
          }
          if (typeof Blob !== 'undefined' && data instanceof Blob) {
            void data
              .arrayBuffer()
              .then((buf) => renderer.pushFrame(buf))
              .catch(() => undefined);
            return;
          }
          if (typeof data === 'string') {
            try {
              const msg = JSON.parse(data) as Record<string, unknown>;
              const msgType = typeof msg.type === 'string' ? msg.type : '';
              if (msgType === 'hello' || msgType === 'monitors') {
                if (Array.isArray(msg.monitors)) {
                  const parsedMonitors = msg.monitors
                    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
                    .map((item, idx) => ({
                      index: typeof item.index === 'number' ? item.index : idx,
                      name: typeof item.name === 'string' ? item.name : undefined,
                      width: typeof item.width === 'number' ? item.width : 1920,
                      height: typeof item.height === 'number' ? item.height : 1080,
                      primary: Boolean(item.primary),
                      scale: typeof item.scale === 'number' ? item.scale : undefined,
                    }));
                  setMonitors(parsedMonitors);
                }
                if (typeof msg.active_monitor === 'number') {
                  selectedMonitorRef.current = msg.active_monitor;
                  setSelectedMonitor(msg.active_monitor);
                }
                if (typeof msg.clipboard_enabled === 'boolean') {
                  setClipboardEnabled(msg.clipboard_enabled);
                }
              } else if (msgType === 'pong') {
                renderer.recordPong(typeof msg.client_ts === 'number' ? msg.client_ts : undefined);
              } else if (msgType === 'desktop_changed') {
                const prevUi = telemetryUiRef.current;
                const nextUi: TelemetryUiState = {
                  ...prevUi,
                  flags: {
                    ...prevUi.flags,
                    isSecureDesktop:
                      typeof msg.is_secure_desktop === 'boolean'
                        ? msg.is_secure_desktop
                        : prevUi.flags.isSecureDesktop,
                    uacElevationNeeded:
                      typeof msg.uac_elevation_needed === 'boolean'
                        ? msg.uac_elevation_needed
                        : prevUi.flags.uacElevationNeeded,
                  },
                };
                telemetryUiRef.current = nextUi;
                setTelemetryControl(nextUi);
              } else if (msgType === 'peer_laser' || msgType === 'pointer_laser') {
                const nx = typeof msg.nx === 'number' ? msg.nx : 0.5;
                const ny = typeof msg.ny === 'number' ? msg.ny : 0.5;
                const email =
                  (typeof msg.actor_email === 'string' && msg.actor_email) ||
                  (typeof msg.email === 'string' && msg.email) ||
                  (typeof msg.sender_email === 'string' && msg.sender_email) ||
                  (typeof msg.user_email === 'string' && msg.user_email) ||
                  tr('协作成员', 'Teammate');
                const peerId =
                  (typeof msg.actor_id === 'string' && msg.actor_id) ||
                  (typeof msg.sender_id === 'string' && msg.sender_id) ||
                  email;
                if (msg.active === false) {
                  setPeerLasers((current) => current.filter((item) => item.id !== peerId));
                } else {
                  setPeerLasers((current) => [
                    ...current.filter((item) => item.id !== peerId),
                    { id: peerId, nx, ny, email, updatedAt: Date.now() },
                  ]);
                  if (msg.click_ripple === true || msg.click === true || msg.pressed === true) {
                    spawnRipple(nx, ny);
                  }
                }
              } else if (msgType === 'clipboard_data' || msgType === 'clipboard') {
                if (typeof msg.text === 'string') {
                  setRemoteClipboardText(msg.text);
                  void navigator.clipboard?.writeText?.(msg.text).catch(() => undefined);
                }
              } else if (msgType === 'revoked' || msgType === 'expired' || msgType === 'stopped') {
                teardownLiveTransport();
                setStage('launcher');
                setActiveSession(null);
                setInfoText(tr('远程协助会话已结束或授权已收回。', 'The remote assistance session ended or access was revoked.'));
              } else if (msgType === 'error' && typeof msg.message === 'string') {
                setErrorText(msg.message);
              }
            } catch {
              // Ignore malformed control payloads.
            }
          }
        };

        socket.onerror = () => {
          setBusy(false);
          setErrorText(tr('远端桌面通道连接中断，请重试。', 'Remote desktop stream interrupted. Please try again.'));
        };

        socket.onclose = (event) => {
          setBusy(false);
          if (wsRef.current === socket) {
            wsRef.current = null;
            renderer.dispose();
            rendererRef.current = null;
            setStage('launcher');
            setActiveSession(null);
            if (event.code !== 1000) {
              setInfoText(tr('远端桌面连接已关闭。', 'Remote desktop connection closed.'));
            }
          }
        };
      } catch (cause) {
        teardownLiveTransport();
        setBusy(false);
        setStage('launcher');
        setActiveSession(null);
        setErrorText(
          cause instanceof Error && cause.message
            ? cause.message
            : tr('无法建立远端桌面连接。', 'Could not establish remote desktop connection.'),
        );
      }
    },
    [csrfToken, handleIncomingTelemetryThrottled, sendWsJson, spaceId, spawnRipple, teardownLiveTransport, tr],
  );

  // Attach canvas ref whenever connected stage mounts or updates.
  useEffect(() => {
    if (rendererRef.current && canvasRef.current) {
      rendererRef.current.setCanvas(canvasRef.current);
    }
  }, [stage]);

  // Periodic ping RTT probe & stale peer laser cleanup while connected.
  useEffect(() => {
    if (stage !== 'connected') return;
    const pingTimer = setInterval(() => {
      const renderer = rendererRef.current;
      if (renderer) {
        const pingMsg = renderer.createPing();
        sendWsJson(pingMsg as unknown as Record<string, unknown>);
      }
      const cutoff = Date.now() - 2600;
      setPeerLasers((current) => (current.some((item) => item.updatedAt < cutoff) ? current.filter((item) => item.updatedAt >= cutoff) : current));
    }, 2000);
    pingTimerRef.current = pingTimer;
    return () => {
      clearInterval(pingTimer);
      if (pingTimerRef.current === pingTimer) {
        pingTimerRef.current = null;
      }
    };
  }, [stage, sendWsJson]);

  // Poll pending_consent session until approved, denied, or expired.
  useEffect(() => {
    if (!open || stage !== 'pending_consent' || !activeSession) return;
    const controller = new AbortController();
    consentAbortRef.current = controller;
    const sessionId = activeSession.assist_session_id;
    const poll = setInterval(() => {
      void getRemoteAssistSession(sessionId, spaceId, controller.signal)
        .then((latest) => {
          if (controller.signal.aborted) return;
          setActiveSession(latest);
          if (latest.state === 'active') {
            clearInterval(poll);
            if (consentPollTimerRef.current === poll) consentPollTimerRef.current = null;
            void connectSessionStream(latest, true);
          } else if (latest.state === 'denied') {
            clearInterval(poll);
            if (consentPollTimerRef.current === poll) consentPollTimerRef.current = null;
            setStage('launcher');
            setActiveSession(null);
            setErrorText(tr('对方已拒绝本次远程协助请求。', 'The remote host declined the assistance request.'));
          } else if (latest.state === 'expired' || latest.state === 'stopped') {
            clearInterval(poll);
            if (consentPollTimerRef.current === poll) consentPollTimerRef.current = null;
            setStage('launcher');
            setActiveSession(null);
            setInfoText(tr('远程协助请求已过期或已取消。', 'The assistance request expired or was cancelled.'));
          }
        })
        .catch(() => undefined);
    }, 1200);
    consentPollTimerRef.current = poll;
    return () => {
      controller.abort();
      if (consentAbortRef.current === controller) consentAbortRef.current = null;
      clearInterval(poll);
      if (consentPollTimerRef.current === poll) consentPollTimerRef.current = null;
    };
  }, [open, stage, activeSession, spaceId, connectSessionStream, tr]);

  // Track & cache canvas bounding box for accurate cursor, peer laser, and rAF pointer coalescing.
  useEffect(() => {
    if (stage !== 'connected') {
      cachedCanvasRectRef.current = null;
      canvasRectDirtyRef.current = true;
      return;
    }
    const updateRect = () => {
      const el = canvasRef.current;
      if (!el) return;
      const rect = el.getBoundingClientRect();
      cachedCanvasRectRef.current = {
        left: rect.left,
        top: rect.top,
        width: rect.width,
        height: rect.height,
      };
      canvasRectDirtyRef.current = rect.width <= 0 || rect.height <= 0;
      setCanvasRect((prev) =>
        prev.width === rect.width && prev.height === rect.height
          ? prev
          : { width: rect.width, height: rect.height },
      );
      updateRemoteCursorTransform();
    };
    const markRectDirty = () => {
      canvasRectDirtyRef.current = true;
    };
    updateRect();
    let resizeObserver: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined' && canvasRef.current) {
      resizeObserver = new ResizeObserver(() => {
        updateRect();
      });
      resizeObserver.observe(canvasRef.current);
    }
    window.addEventListener('resize', updateRect);
    window.addEventListener('scroll', markRectDirty, { capture: true, passive: true });
    return () => {
      resizeObserver?.disconnect();
      window.removeEventListener('resize', updateRect);
      window.removeEventListener('scroll', markRectDirty, true);
    };
  }, [stage, scaleMode, isFullscreen, updateRemoteCursorTransform]);

  // Track browser/Electron fullscreen state and release held keys on window blur.
  useEffect(() => {
    const onFullscreenChange = () => {
      const full = Boolean(document.fullscreenElement);
      setIsFullscreen(full);
      if (!full) {
        try {
          (navigator as NavigatorWithKeyboardLock).keyboard?.unlock?.();
        } catch {
          // Optional capability.
        }
      }
    };
    const onWindowBlur = () => releaseAllHeldKeys();
    document.addEventListener('fullscreenchange', onFullscreenChange);
    window.addEventListener('blur', onWindowBlur);
    return () => {
      document.removeEventListener('fullscreenchange', onFullscreenChange);
      window.removeEventListener('blur', onWindowBlur);
    };
  }, [releaseAllHeldKeys]);

  // Escape closes modal when in launcher stage (when connected, Escape goes to remote desktop).
  useEffect(() => {
    if (!open || stage !== 'launcher') return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !busy && !stepUpBusy) {
        event.preventDefault();
        onClose();
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [open, stage, busy, stepUpBusy, onClose]);

  // Clean up transport when open prop turns false.
  useEffect(() => {
    if (open) return;
    const current = activeSessionRef.current;
    const shouldStop = ownedSessionRef.current && current && (current.state === 'active' || current.state === 'pending_consent');
    teardownLiveTransport();
    setStage('launcher');
    setActiveSession(null);
    setOpenPopover(null);
    setFileDropStatus(null);
    setStepUpPassword('');
    if (shouldStop && current) {
      ownedSessionRef.current = false;
      void stopRemoteAssistSession(current.assist_session_id, csrfToken, spaceId).catch(() => undefined);
    }
  }, [open, csrfToken, spaceId, teardownLiveTransport]);

  // Dedicated unmount cleanup closure (handles direct parent unmounting of <RemoteAssistModal />).
  useEffect(() => {
    const unmountCleanup = teardownLiveTransport;
    return () => {
      if (consentAbortRef.current) {
        consentAbortRef.current.abort();
        consentAbortRef.current = null;
      }
      if (consentPollTimerRef.current) {
        clearInterval(consentPollTimerRef.current);
        consentPollTimerRef.current = null;
      }
      unmountCleanup();
      const current = activeSessionRef.current;
      if (ownedSessionRef.current && current && (current.state === 'active' || current.state === 'pending_consent')) {
        ownedSessionRef.current = false;
        void stopRemoteAssistSession(current.assist_session_id, csrfTokenRef.current, spaceIdRef.current).catch(() => undefined);
      }
    };
  }, [teardownLiveTransport]);

  const startRemoteSession = useCallback(
    async (requestedMode: RemoteAssistMode) => {
      if (!selectedWorkerId) {
        setErrorText(tr('请先选择目标机器。', 'Select a target machine first.'));
        return;
      }
      setBusy(true);
      setErrorText('');
      setInfoText('');
      try {
        const created = await createRemoteAssistSession(
          {
            worker_id: selectedWorkerId,
            mode: requestedMode,
            ttl_minutes: ttlMinutes,
            reason: reason.trim() || undefined,
            linked_session_id: linkedSessionId ?? null,
            share_offer: requestedMode === 'view' ? shareOffer : false,
          },
          csrfToken,
          spaceId,
        );
        if (created.state === 'pending_consent') {
          ownedSessionRef.current = true;
          setActiveSession(created);
          setStage('pending_consent');
          setBusy(false);
          return;
        }
        if (created.state === 'active') {
          await connectSessionStream(created, true);
          return;
        }
        setBusy(false);
        setErrorText(tr('远端协助会话未能激活。', 'Remote assistance session could not be activated.'));
      } catch (cause) {
        setBusy(false);
        if (
          cause instanceof AgentHubApiError &&
          (cause.status === 401 || cause.status === 403) &&
          requestedMode === 'unattended' &&
          /step.?up/i.test(`${cause.code ?? ''} ${cause.message}`)
        ) {
          setStepUpVerified(false);
          return;
        }
        setErrorText(
          cause instanceof Error && cause.message
            ? cause.message
            : tr('创建远程协助会话失败。', 'Failed to start remote assistance session.'),
        );
      }
    },
    [selectedWorkerId, ttlMinutes, reason, linkedSessionId, shareOffer, csrfToken, spaceId, connectSessionStream, tr],
  );

  const handleEnableSystemBridge = useCallback(
    async (targetWorkerId: string) => {
      const cleaned = targetWorkerId.trim();
      if (!cleaned || systemBridgeBusy) return;
      setSystemBridgeBusy(true);
      setErrorText('');
      try {
        await enableRemoteAssistSystemBridge(cleaned, csrfToken, spaceId);
        setSystemBridgeRequestedWorkers((prev) => ({ ...prev, [cleaned]: true }));
        setInfoText(
          tr(
            '已向被控电脑发送系统服务启用请求，请在被控端弹出的 Windows 授权窗口点击「是」即可永久生效。',
            'System desktop service request sent to the host. Click "Yes" on the Windows elevation prompt once to enable Lock Screen & UAC support permanently.',
          ),
        );
      } catch (cause) {
        if (
          cause instanceof AgentHubApiError &&
          (cause.status === 401 || cause.status === 403) &&
          /step.?up/i.test(`${cause.code ?? ''} ${cause.message}`)
        ) {
          setStepUpVerified(false);
          setPendingSystemBridgeAfterStepUp(true);
          return;
        }
        setErrorText(
          cause instanceof Error && cause.message
            ? cause.message
            : tr('发送系统服务启用请求失败。', 'Failed to request system desktop service setup.'),
        );
      } finally {
        setSystemBridgeBusy(false);
      }
    },
    [systemBridgeBusy, csrfToken, spaceId, tr],
  );

  const handleStepUpSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!stepUpPassword || stepUpBusy || busy) return;
    setStepUpBusy(true);
    setErrorText('');
    const submittedPassword = stepUpPassword;
    try {
      const res = await verifyStepUpPassword(submittedPassword, csrfToken, spaceId);
      setStepUpPassword('');
      if (!res.verified) {
        setErrorText(tr('密码核验未通过，请重试。', 'Password verification did not succeed. Please try again.'));
        return;
      }
      setStepUpVerified(true);
      setStepUpExpiresAt(res.expires_at);
      if (pendingSystemBridgeAfterStepUp) {
        setPendingSystemBridgeAfterStepUp(false);
        await handleEnableSystemBridge(selectedWorkerId);
        return;
      }
      await startRemoteSession('unattended');
    } catch (cause) {
      setErrorText(
        cause instanceof Error && cause.message
          ? cause.message
          : tr('密码核验失败，请检查后重试。', 'Password verification failed. Check your password and try again.'),
      );
    } finally {
      setStepUpBusy(false);
    }
  };

  const handleDisconnect = async () => {
    const current = activeSession;
    teardownLiveTransport();
    if (document.fullscreenElement) {
      void document.exitFullscreen?.().catch(() => undefined);
    }
    setActiveSession(null);
    setStage('launcher');
    setOpenPopover(null);
    telemetryUiRef.current = INITIAL_TELEMETRY_UI;
    setTelemetryControl(INITIAL_TELEMETRY_UI);
    latestScreenGeomRef.current = { width: 0, height: 0 };
    latestCursorRef.current = { x: 0, y: 0, visible: false };
    ownedSessionRef.current = false;
    if (current) {
      try {
        await stopRemoteAssistSession(current.assist_session_id, csrfToken, spaceId);
      } catch {
        // Best-effort server stop; WebSocket close already triggers server relay teardown.
      }
    }
    onClose();
  };

  const handleCancelPendingConsent = async () => {
    const current = activeSession;
    setActiveSession(null);
    setStage('launcher');
    ownedSessionRef.current = false;
    if (current) {
      await stopRemoteAssistSession(current.assist_session_id, csrfToken, spaceId).catch(() => undefined);
    }
  };

  const handleIncomingDecision = async (session: RemoteAssistSessionRecord, decision: 'approve' | 'deny') => {
    setBusy(true);
    setErrorText('');
    try {
      if (decision === 'approve') {
        await approveRemoteAssistSession(session.assist_session_id, csrfToken, spaceId);
        setInfoText(tr('已允许远程协助接入。', 'Approved incoming remote assistance request.'));
      } else {
        await denyRemoteAssistSession(session.assist_session_id, csrfToken, spaceId);
        setInfoText(tr('已拒绝该远程协助请求。', 'Declined incoming remote assistance request.'));
      }
      await refreshLauncherData();
    } catch (cause) {
      setErrorText(
        cause instanceof Error && cause.message
          ? cause.message
          : tr('处理接入请求失败。', 'Could not process incoming request.'),
      );
    } finally {
      setBusy(false);
    }
  };

  const handleMonitorChange = (nextIndex: number) => {
    flushPendingPointerMove();
    setSelectedMonitor(nextIndex);
    sendWsJson({ type: 'select_monitor', monitor_index: nextIndex });
    sendWsJson({ type: 'request_keyframe' });
  };

  const handleQualityChange = (nextQuality: string) => {
    flushPendingPointerMove();
    const nextOption = normalizeQualityModeOption(nextQuality);
    setQualityOption(nextOption);
    sendWsJson({ type: 'quality_mode', mode: nextOption });
  };

  const canDropFiles =
    clientMode === 'controller' &&
    activeSession !== null &&
    (activeSession.mode === 'control' || activeSession.mode === 'unattended') &&
    !telemetryControl.flags.isSecureDesktop;

  const handleUploadFiles = useCallback(
    async (fileList: File[] | FileList | null) => {
      if (!activeSession || !canDropFiles || fileDropBusy || !fileList) return;
      const files = Array.from(fileList);
      if (files.length === 0) return;

      if (fileToastTimerRef.current) {
        clearTimeout(fileToastTimerRef.current);
        fileToastTimerRef.current = null;
      }

      for (const candidate of files) {
        if (candidate.size > MAX_REMOTE_DROP_FILE_BYTES) {
          setFileDropStatus({
            tone: 'error',
            message: tr(
              `文件「${candidate.name}」超过 50 MB 上限，已取消投递。`,
              `File "${candidate.name}" exceeds the 50 MB limit.`,
            ),
          });
          return;
        }
      }

      setFileDropBusy(true);
      let lastResult: RemoteAssistFileDropResult | null = null;
      try {
        for (let idx = 0; idx < files.length; idx += 1) {
          const currentFile = files[idx];
          setFileDropStatus({
            tone: 'uploading',
            message:
              files.length > 1
                ? tr(
                    `正在加密投递（${idx + 1}/${files.length}）：${currentFile.name}…`,
                    `Uploading (${idx + 1}/${files.length}): ${currentFile.name}…`,
                  )
                : tr(`正在加密投递「${currentFile.name}」…`, `Uploading "${currentFile.name}"…`),
          });
          lastResult = await uploadRemoteAssistFile(
            activeSession.assist_session_id,
            currentFile,
            csrfToken,
            spaceId,
          );
        }
        if (lastResult) {
          const shortSha = lastResult.sha256 ? `${lastResult.sha256.slice(0, 12)}…` : '';
          setFileDropStatus({
            tone: 'success',
            message:
              files.length > 1
                ? tr(`已安全投递 ${files.length} 个文件至远端下载目录`, `Transferred ${files.length} files to remote host`)
                : tr(`已投递「${lastResult.file_name}」`, `Transferred "${lastResult.file_name}"`),
            detail: `${lastResult.saved_path || '~/Downloads/AgentHub-RemoteDrop'}${shortSha ? ` · SHA-256 ${shortSha}` : ''}`,
          });
          fileToastTimerRef.current = setTimeout(() => {
            fileToastTimerRef.current = null;
            setFileDropStatus(null);
          }, 8000);
        }
      } catch (cause) {
        setFileDropStatus({
          tone: 'error',
          message:
            cause instanceof Error && cause.message
              ? cause.message
              : tr('文件投递失败，请稍后重试。', 'File transfer failed. Please try again.'),
        });
      } finally {
        setFileDropBusy(false);
        if (fileInputRef.current) {
          fileInputRef.current.value = '';
        }
      }
    },
    [activeSession, canDropFiles, csrfToken, fileDropBusy, spaceId, tr],
  );

  const handleFileInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    void handleUploadFiles(event.target.files);
  };

  const hasDraggedFiles = (event: ReactDragEvent<HTMLElement>) => {
    const types = event.dataTransfer?.types;
    if (!types) return false;
    return Array.from(types).includes('Files');
  };

  const handleStageDragEnter = (event: ReactDragEvent<HTMLDivElement>) => {
    if (!canDropFiles || !hasDraggedFiles(event)) return;
    event.preventDefault();
    event.stopPropagation();
    dragDepthRef.current += 1;
    setDragOverlayActive(true);
  };

  const handleStageDragOver = (event: ReactDragEvent<HTMLDivElement>) => {
    if (!canDropFiles || !hasDraggedFiles(event)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.dataTransfer) {
      event.dataTransfer.dropEffect = 'copy';
    }
    if (!dragOverlayActive) setDragOverlayActive(true);
  };

  const handleStageDragLeave = (event: ReactDragEvent<HTMLDivElement>) => {
    if (!canDropFiles) return;
    event.preventDefault();
    event.stopPropagation();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setDragOverlayActive(false);
    }
  };

  const handleStageDrop = (event: ReactDragEvent<HTMLDivElement>) => {
    if (!canDropFiles) return;
    event.preventDefault();
    event.stopPropagation();
    dragDepthRef.current = 0;
    setDragOverlayActive(false);
    const dropped = event.dataTransfer?.files;
    if (dropped && dropped.length > 0) {
      void handleUploadFiles(dropped);
    }
  };

  const handleToggleFullscreen = async () => {
    try {
      if (document.fullscreenElement) {
        await document.exitFullscreen();
      } else if (stageShellRef.current?.requestFullscreen) {
        await stageShellRef.current.requestFullscreen();
        if (clientMode === 'controller') {
          await (navigator as NavigatorWithKeyboardLock).keyboard?.lock?.().catch(() => undefined);
        }
      }
    } catch {
      // Fullscreen may be restricted by browser user-gesture policy.
    }
  };

  const handleSendKeyCombo = (combo: 'ctrl_alt_del' | 'alt_tab' | 'win' | 'ctrl_shift_esc') => {
    flushPendingPointerMove();
    sendWsJson({ type: 'key_combo', combo });
    setOpenPopover(null);
    canvasRef.current?.focus();
  };

  const handleSendTextSubmit = (event: FormEvent) => {
    event.preventDefault();
    flushPendingPointerMove();
    const chunks = chunkTextInputPayload(textInputDraft, TEXT_INPUT_CHUNK_CHARS);
    if (chunks.length === 0) return;
    for (const chunk of chunks) {
      sendWsJson({ type: 'text_input', text: chunk });
    }
    setTextInputDraft('');
    setOpenPopover(null);
    canvasRef.current?.focus();
  };

  const handleToggleClipboardSync = async () => {
    if (!activeSession || clipboardBusy || telemetryControl.flags.isSecureDesktop || clientMode !== 'controller') return;
    const nextEnabled = !clipboardEnabled;
    setClipboardBusy(true);
    try {
      const result = await setRemoteAssistClipboard(activeSession.assist_session_id, nextEnabled, csrfToken, spaceId);
      setClipboardEnabled(result.clipboard_enabled ?? result.enabled ?? nextEnabled);
    } catch (cause) {
      setErrorText(
        cause instanceof Error && cause.message
          ? cause.message
          : tr('无法更新剪贴板同步状态。', 'Failed to update clipboard sync state.'),
      );
    } finally {
      setClipboardBusy(false);
    }
  };

  const handleReadRemoteClipboard = () => {
    if (!clipboardEnabled || telemetryControl.flags.isSecureDesktop) return;
    sendWsJson({ type: 'clipboard_get' });
  };

  const handleWriteRemoteClipboard = async () => {
    if (!clipboardEnabled || telemetryControl.flags.isSecureDesktop) return;
    let textToSend = clipboardDraft;
    if (!textToSend && navigator.clipboard?.readText) {
      try {
        textToSend = await navigator.clipboard.readText();
      } catch {
        textToSend = '';
      }
    }
    if (!textToSend) return;
    sendWsJson({ type: 'clipboard_set', text: textToSend });
    setClipboardDraft('');
  };

  const handleDownloadScreenshot = () => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const filename = `agenthub-remote-${activeSession?.worker_id ?? 'screen'}-${Date.now()}.png`;
    const triggerDownload = (href: string, revokeAfter = false) => {
      const anchor = document.createElement('a');
      anchor.href = href;
      anchor.download = filename;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      if (revokeAfter) {
        setTimeout(() => URL.revokeObjectURL(href), 1000);
      }
    };
    if (typeof canvas.toBlob === 'function') {
      canvas.toBlob((blob) => {
        if (!blob) return;
        const url = URL.createObjectURL(blob);
        triggerDownload(url, true);
      }, 'image/png');
    } else if (typeof canvas.toDataURL === 'function') {
      triggerDownload(canvas.toDataURL('image/png'));
    }
  };

  const scheduleAutoCollapse = useCallback(() => {
    if (hudPinned) {
      setHudCollapsed((prev) => (prev ? false : prev));
      return;
    }
    if (collapseTimerRef.current) clearTimeout(collapseTimerRef.current);
    collapseTimerRef.current = setTimeout(() => {
      setHudCollapsed(true);
    }, 3000);
  }, [hudPinned]);

  const isLaserInteraction = clientMode === 'viewer' || laserToolActive;
  const canInjectInput = clientMode === 'controller' && !laserToolActive && telemetryControl.flags.inputEnabled !== false;
  isLaserInteractionRef.current = isLaserInteraction;
  canInjectInputRef.current = canInjectInput;

  useEffect(() => {
    if (!canInjectInput && !isLaserInteraction) {
      cancelPendingPointerMove();
    }
  }, [canInjectInput, isLaserInteraction, cancelPendingPointerMove]);

  const getCachedCanvasRect = () => {
    const cached = cachedCanvasRectRef.current;
    if (!canvasRectDirtyRef.current && cached && cached.width > 0 && cached.height > 0) {
      return cached;
    }
    const canvas = canvasRef.current;
    if (!canvas) {
      return { left: 0, top: 0, width: 0, height: 0 };
    }
    const rect = canvas.getBoundingClientRect();
    const nextRect = {
      left: rect.left,
      top: rect.top,
      width: rect.width,
      height: rect.height,
    };
    cachedCanvasRectRef.current = nextRect;
    canvasRectDirtyRef.current = rect.width <= 0 || rect.height <= 0;
    return nextRect;
  };

  const resolveEventPoint = (clientX: number, clientY: number) => {
    const canvas = canvasRef.current;
    const rect = getCachedCanvasRect();
    const screenW = telemetryControl.screenWidth || latestScreenGeomRef.current.width || canvas?.width || 1920;
    const screenH = telemetryControl.screenHeight || latestScreenGeomRef.current.height || canvas?.height || 1080;
    return computeNormalizedCanvasPoint(clientX, clientY, rect, screenW, screenH, scaleModeRef.current);
  };

  function flushPendingPointerMove() {
    if (pointerMoveRafRef.current !== null) {
      if (typeof globalThis.cancelAnimationFrame === 'function') {
        globalThis.cancelAnimationFrame(pointerMoveRafRef.current);
      }
      pointerMoveRafRef.current = null;
    }
    const pending = pendingPointerMoveRef.current;
    pendingPointerMoveRef.current = null;
    if (!pending) return;
    scheduleAutoCollapse();
    const point = resolveEventPoint(pending.clientX, pending.clientY);
    lastPointerNormRef.current = { nx: point.nx, ny: point.ny };
    if (isLaserInteractionRef.current) {
      setLocalLaser({ nx: point.nx, ny: point.ny, active: true });
      sendWsJson({ type: 'pointer_laser', nx: point.nx, ny: point.ny, active: true, click_ripple: false });
      return;
    }
    if (canInjectInputRef.current) {
      sendWsJson({ type: 'mouse_move', nx: point.nx, ny: point.ny });
    }
  }

  const handleCanvasPointerMove = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (!isLaserInteraction && !canInjectInput) return;
    pendingPointerMoveRef.current = { clientX: event.clientX, clientY: event.clientY };
    if (pointerMoveRafRef.current !== null) return;
    if (typeof globalThis.requestAnimationFrame === 'function') {
      pointerMoveRafRef.current = globalThis.requestAnimationFrame(() => {
        pointerMoveRafRef.current = null;
        flushPendingPointerMove();
      });
    } else {
      flushPendingPointerMove();
    }
  };

  const handleCanvasPointerDown = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    flushPendingPointerMove();
    canvasRef.current?.focus();
    setOpenPopover(null);
    const point = resolveEventPoint(event.clientX, event.clientY);
    lastPointerNormRef.current = { nx: point.nx, ny: point.ny };
    if (isLaserInteraction) {
      setLocalLaser({ nx: point.nx, ny: point.ny, active: true });
      spawnRipple(point.nx, point.ny);
      sendWsJson({ type: 'pointer_laser', nx: point.nx, ny: point.ny, active: true, click_ripple: true });
      return;
    }
    if (canInjectInput) {
      try {
        event.currentTarget.setPointerCapture?.(event.pointerId);
      } catch {
        // Optional pointer capture in synthetic DOM tests.
      }
      sendWsJson({
        type: 'mouse_button',
        nx: point.nx,
        ny: point.ny,
        button: mapPointerButtonName(event.button),
        action: 'down',
      });
    }
  };

  const handleCanvasPointerUp = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    flushPendingPointerMove();
    if (isLaserInteraction) return;
    if (canInjectInput) {
      const point = resolveEventPoint(event.clientX, event.clientY);
      sendWsJson({
        type: 'mouse_button',
        nx: point.nx,
        ny: point.ny,
        button: mapPointerButtonName(event.button),
        action: 'up',
      });
    }
  };

  const handleCanvasPointerLeave = () => {
    cancelPendingPointerMove();
    if (isLaserInteraction && localLaser.active) {
      setLocalLaser((current) => ({ ...current, active: false }));
      sendWsJson({ type: 'pointer_laser', nx: localLaser.nx, ny: localLaser.ny, active: false, click_ripple: false });
    }
  };

  const handleCanvasWheel = (event: ReactWheelEvent<HTMLCanvasElement>) => {
    flushPendingPointerMove();
    if (isLaserInteraction || !canInjectInput) return;
    event.preventDefault();
    const hasWheelCoords =
      Number.isFinite(event.clientX) &&
      Number.isFinite(event.clientY) &&
      (event.clientX !== 0 || event.clientY !== 0);
    const point = hasWheelCoords
      ? resolveEventPoint(event.clientX, event.clientY)
      : (lastPointerNormRef.current ?? resolveEventPoint(0, 0));
    sendWsJson({
      type: 'mouse_wheel',
      nx: point.nx,
      ny: point.ny,
      delta_x: Math.round(event.deltaX),
      delta_y: Math.round(-event.deltaY),
    });
  };

  const handleCanvasKeyDown = (event: ReactKeyboardEvent<HTMLCanvasElement>) => {
    flushPendingPointerMove();
    if (isLaserInteraction || !canInjectInput) return;
    const vk = mapKeyboardEventToWindowsVk(event.code, event.key);
    if (vk === null) return;
    event.preventDefault();
    event.stopPropagation();
    pressedVksRef.current.add(vk);
    sendWsJson({ type: 'key_event', vk, code: event.code, key: event.key, action: 'down' });
  };

  const handleCanvasKeyUp = (event: ReactKeyboardEvent<HTMLCanvasElement>) => {
    flushPendingPointerMove();
    if (isLaserInteraction || !canInjectInput) return;
    const vk = mapKeyboardEventToWindowsVk(event.code, event.key);
    if (vk === null) return;
    event.preventDefault();
    event.stopPropagation();
    pressedVksRef.current.delete(vk);
    sendWsJson({ type: 'key_event', vk, code: event.code, key: event.key, action: 'up' });
  };

  if (!open) return null;

  const isSessionStage = stage === 'connecting' || stage === 'connected';
  const incomingPendingRequests = spaceSessions.filter(
    (item) => item.state === 'pending_consent' && item.assist_session_id !== activeSession?.assist_session_id,
  );
  const joinableActiveSessions = spaceSessions.filter(
    (item) => item.state === 'active' && item.assist_session_id !== activeSession?.assist_session_id,
  );

  const activeWorkerObj = workers.find((w) => w.worker_id === (activeSession?.worker_id || selectedWorkerId));
  const selectedWorkerObj = workers.find((w) => w.worker_id === selectedWorkerId);
  const showLauncherSystemBridgeCard = Boolean(
    isPrivilegedRole &&
      mode === 'unattended' &&
      selectedWorkerObj &&
      String(selectedWorkerObj.os ?? '').toLowerCase().includes('win') &&
      selectedWorkerObj.capabilities?.remote_uac_bridge_v1 === false,
  );
  const currentBridgeWorkerId = activeSession?.worker_id || selectedWorkerId;
  const currentBridgeRequested = Boolean(currentBridgeWorkerId && systemBridgeRequestedWorkers[currentBridgeWorkerId]);
  const machineLabel = activeWorkerObj?.machine_name || activeSession?.worker_id || selectedWorkerId || 'Worker';

  const effectiveMonitors: RemoteAssistMonitorInfo[] =
    monitors.length > 0
      ? monitors
      : [
          {
            index: 0,
            width: telemetryControl.screenWidth || 1920,
            height: telemetryControl.screenHeight || 1080,
            primary: true,
          },
        ];

  const overlayBox = {
    width: canvasRect.width || telemetryControl.screenWidth || 1920,
    height: canvasRect.height || telemetryControl.screenHeight || 1080,
  };
  const screenW = telemetryControl.screenWidth || 1920;
  const screenH = telemetryControl.screenHeight || 1080;

  const showRemoteCursor =
    telemetryControl.flags.cursorVisible &&
    telemetryControl.screenWidth > 0 &&
    telemetryControl.screenHeight > 0;

  const localLaserPos = localLaser.active
    ? projectNormalizedPointToOverlay(localLaser.nx, localLaser.ny, overlayBox, screenW, screenH, scaleMode)
    : null;

  const modeBadgeLabel =
    clientMode === 'viewer' || activeSession?.mode === 'view'
      ? tr('看屏排查（只读）', 'View Only · Laser', '看屏排查（唯讀）')
      : activeSession?.mode === 'unattended'
        ? tr('无人值守控制中', 'Unattended Control', '無人值守控制中')
        : tr('协同控制中', 'Attended Control', '協同控制中');

  const needsStepUpInline = mode === 'unattended' && stepUpChecked && !stepUpVerified;

  return createPortal(
    <div
      className={`ra-backdrop ${isSessionStage ? 'is-session-stage' : ''}`}
      role="presentation"
      onMouseDown={(event) => {
        if (!isSessionStage && event.target === event.currentTarget && !busy && !stepUpBusy) {
          onClose();
        }
      }}
    >
      <div
        className={`ra-dialog ${isSessionStage ? 'is-session-stage' : ''}`}
        role="dialog"
        aria-modal="true"
        data-dialog-focus="local"
        aria-label={tr('远程协助工作台', 'Remote Assistance Workbench', '遠端協助工作台')}
      >
        {!isSessionStage ? (
          <>
            <header className="ra-header">
              <div className="ra-header-title">
                <span className="ra-header-icon" aria-hidden="true">
                  <Monitor size={20} />
                </span>
                <div>
                  <h2>
                    {tr('远程协助与远端桌面', 'Remote Desktop & Assistance', '遠端桌面與協助')}
                    {linkedSessionId ? (
                      <span className="ra-linked-badge">
                        {tr('已关联当前会话', 'Linked to session', '已關聯目前會話')}
                      </span>
                    ) : null}
                  </h2>
                  <p>
                    {tr(
                      '按需唤醒低延迟高清桌面流，支持锐利代码无损文字、激光笔协同标注与锁屏/UAC 安全桌面。',
                      'On-demand low-latency desktop stream with lossless code sharpness, laser pointer, and UAC/Lock Screen support.',
                    )}
                  </p>
                </div>
              </div>
              <button
                type="button"
                className="ra-close-btn"
                aria-label={tr('关闭远程协助', 'Close remote assistance', '關閉遠端協助')}
                disabled={busy || stepUpBusy}
                onClick={onClose}
              >
                <X size={18} />
              </button>
            </header>

            <div className="ra-body">
              {errorText ? (
                <div className="ra-alert" role="alert">
                  <span>{errorText}</span>
                </div>
              ) : null}
              {infoText ? (
                <div className="ra-alert is-info" role="status">
                  <span>{infoText}</span>
                </div>
              ) : null}

              {incomingPendingRequests.length > 0 ? (
                <section
                  className="ra-incoming-section"
                  aria-label={tr('待确认的远程协助请求', 'Incoming assistance requests', '待確認的遠端協助請求')}
                >
                  <div className="ra-section-label">
                    <ShieldAlert size={15} />
                    {tr('收到远程协助接入请求', 'Incoming Remote Assistance Requests', '收到遠端協助接入請求')}
                  </div>
                  {incomingPendingRequests.map((req) => (
                    <div className="ra-request-row" key={req.assist_session_id}>
                      <div className="ra-request-meta">
                        <strong>
                          {req.initiator_email || tr('空间成员', 'Space member')} · {req.worker_id}
                        </strong>
                        <span>
                          {req.mode === 'view'
                            ? tr('请求看屏排查（只读 + 激光笔）', 'Requests read-only screen view + laser')
                            : tr('请求有人值守键鼠协助', 'Requests attended keyboard & mouse control')}
                          {req.reason ? ` — ${req.reason}` : ''}
                        </span>
                      </div>
                      <div className="ra-inline-actions">
                        <button
                          type="button"
                          className="ra-btn is-primary"
                          disabled={busy}
                          onClick={() => void handleIncomingDecision(req, 'approve')}
                        >
                          <Check size={14} />
                          {tr('允许接入', 'Approve', '允許接入')}
                        </button>
                        <button
                          type="button"
                          className="ra-btn is-danger"
                          disabled={busy}
                          onClick={() => void handleIncomingDecision(req, 'deny')}
                        >
                          <X size={14} />
                          {tr('拒绝', 'Deny', '拒絕')}
                        </button>
                      </div>
                    </div>
                  ))}
                </section>
              ) : null}

              {joinableActiveSessions.length > 0 ? (
                <section
                  className="ra-active-section"
                  aria-label={tr('空间内正在进行的排查共享', 'Active Space troubleshooting sessions', '空間內正在進行的排查共享')}
                >
                  <div className="ra-section-label">
                    <Users size={15} />
                    {tr('空间内正在进行的实时画面共享', 'Active Space Screen Sessions', '空間內正在進行的即時畫面共享')}
                  </div>
                  {joinableActiveSessions.map((sessionItem) => (
                    <div className="ra-request-row" key={sessionItem.assist_session_id}>
                      <div className="ra-request-meta">
                        <strong>
                          {sessionItem.worker_id}
                          {sessionItem.initiator_email ? ` · ${sessionItem.initiator_email}` : ''}
                        </strong>
                        <span>
                          {sessionItem.mode === 'view'
                            ? tr('看屏排查共享进行中（支持多人激光笔标注）', 'Read-only troubleshooting session active (laser pointer enabled)')
                            : tr('远程桌面会话进行中', 'Active remote desktop session')}
                          {sessionItem.reason ? ` — ${sessionItem.reason}` : ''}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="ra-btn is-primary"
                        disabled={busy}
                        onClick={() => void connectSessionStream(sessionItem, sessionItem.initiator_email === userEmail)}
                      >
                        <Eye size={14} />
                        {tr('一键加入排查', 'Join Session', '一鍵加入排查')}
                      </button>
                    </div>
                  ))}
                </section>
              ) : null}

              {stage === 'pending_consent' && activeSession ? (
                <section className="ra-consent-wait-card" role="status">
                  <div className="ra-step-up-head">
                    <RefreshCw className="spin-icon" size={18} />
                    <div>
                      <strong>
                        {tr(
                          `正在等待 ${activeSession.worker_id} 本机确认接入…`,
                          `Waiting for approval on ${activeSession.worker_id}…`,
                        )}
                      </strong>
                      <p>
                        {tr(
                          '对方在桌面弹窗或工作台点击「允许接入」后将立即自动打开远端画面。',
                          'The live screen will connect automatically as soon as the host approves.',
                        )}
                      </p>
                    </div>
                  </div>
                  <div className="ra-inline-actions">
                    <button type="button" className="ra-btn" onClick={() => void handleCancelPendingConsent()}>
                      {tr('取消请求', 'Cancel Request', '取消請求')}
                    </button>
                  </div>
                </section>
              ) : (
                <>
                  <div className="ra-field-row">
                    <label className="ra-field">
                      <span>{tr('目标机器', 'Target Machine', '目標機器')}</span>
                      <select
                        aria-label={tr('目标机器', 'Target Machine', '目標機器')}
                        value={selectedWorkerId}
                        disabled={busy || stepUpBusy || eligibleWorkers.length === 0}
                        onChange={(event) => setSelectedWorkerId(event.target.value)}
                      >
                        {eligibleWorkers.length === 0 ? (
                          <option value="">
                            {tr('暂无可远程接入的机器节点', 'No remote-capable machines available')}
                          </option>
                        ) : null}
                        {eligibleWorkers.map((worker) => (
                          <option key={worker.worker_id} value={worker.worker_id}>
                            {worker.machine_name && worker.machine_name !== worker.worker_id
                              ? `${worker.machine_name} (${worker.worker_id})`
                              : worker.worker_id}
                            {worker.os ? ` · ${worker.os}` : ''}
                            {worker.status ? ` · ${worker.status}` : ''}
                          </option>
                        ))}
                      </select>
                    </label>

                    <label className="ra-field">
                      <span>{tr('会话有效时长', 'Session Duration', '會話有效時長')}</span>
                      <select
                        aria-label={tr('会话有效时长', 'Session Duration', '會話有效時長')}
                        value={ttlMinutes}
                        disabled={busy || stepUpBusy}
                        onChange={(event) => setTtlMinutes(Number(event.target.value))}
                      >
                        <option value={15}>{tr('15 分钟', '15 minutes', '15 分鐘')}</option>
                        <option value={30}>{tr('30 分钟（推荐）', '30 minutes (Recommended)', '30 分鐘（推薦）')}</option>
                        <option value={60}>{tr('60 分钟', '60 minutes', '60 分鐘')}</option>
                        <option value={120}>{tr('120 分钟', '120 minutes', '120 分鐘')}</option>
                      </select>
                    </label>
                  </div>

                  <div
                    className="ra-mode-grid"
                    role="radiogroup"
                    aria-label={tr('协助模式', 'Assistance Mode', '協助模式')}
                  >
                    <button
                      type="button"
                      role="radio"
                      aria-checked={mode === 'unattended'}
                      className={`ra-mode-card ${mode === 'unattended' ? 'is-selected' : ''}`}
                      onClick={() => {
                        setMode('unattended');
                        setShareOffer(false);
                      }}
                    >
                      <div className="ra-mode-card-top">
                        <strong>
                          <Lock size={15} />
                          {tr('无人值守桌面', 'Unattended Desktop', '無人值守桌面')}
                        </strong>
                        <span className="ra-mode-tag">{tr('跨设备直连', 'Direct', '跨設備直連')}</span>
                      </div>
                      <p>
                        {tr(
                          '管理员与机器所有者专属，密码复核后秒连本机桌面，支持 Windows 锁屏与 UAC 提权界面。',
                          'Instant full control for machine owners and admins, including Windows Lock Screen and UAC prompts.',
                        )}
                      </p>
                    </button>

                    <button
                      type="button"
                      role="radio"
                      aria-checked={mode === 'view'}
                      className={`ra-mode-card ${mode === 'view' ? 'is-selected' : ''}`}
                      onClick={() => setMode('view')}
                    >
                      <div className="ra-mode-card-top">
                        <strong>
                          <Eye size={15} />
                          {tr('看屏排查', 'Screen View & Laser', '看屏排查')}
                        </strong>
                        <span className="ra-mode-tag">{tr('只读 + 激光笔', 'Read-only', '唯讀 + 雷射筆')}</span>
                      </div>
                      <p>
                        {tr(
                          '零误触只读看屏，物理拦截键鼠与剪贴板写入，点击画面可向同事发送高亮激光笔标注。',
                          'Zero-risk read-only screen view with interactive glowing laser pointer annotations.',
                        )}
                      </p>
                    </button>

                    <button
                      type="button"
                      role="radio"
                      aria-checked={mode === 'control'}
                      className={`ra-mode-card ${mode === 'control' ? 'is-selected' : ''}`}
                      onClick={() => {
                        setMode('control');
                        setShareOffer(false);
                      }}
                    >
                      <div className="ra-mode-card-top">
                        <strong>
                          <MousePointerClick size={15} />
                          {tr('请求键鼠协助', 'Attended Control', '請求鍵鼠協助')}
                        </strong>
                        <span className="ra-mode-tag">{tr('需对方确认', 'Consent', '需對方確認')}</span>
                      </div>
                      <p>
                        {tr(
                          '经被控端成员确认后协同控制键鼠，被控端顶部常驻提示胶囊，随时可一键物理掐断。',
                          'Co-control mouse and keyboard after host consent. Host can sever access instantly anytime.',
                        )}
                      </p>
                    </button>
                  </div>

                  {mode !== 'unattended' ? (
                    <div className="ra-options-box">
                      {mode === 'view' ? (
                        <label className="ra-checkbox-row">
                          <input
                            type="checkbox"
                            checked={shareOffer}
                            onChange={(event) => setShareOffer(event.target.checked)}
                          />
                          <span>
                            {tr(
                              '发起本机排查共享（开启后空间内授权同事可一键加入实时看屏与激光笔标注）',
                              'Start screen troubleshooting share (authorized Space teammates can join in 1 click)',
                            )}
                          </span>
                        </label>
                      ) : null}
                      <label className="ra-field">
                        <span>{tr('排查说明（可选）', 'Note / Reason (Optional)', '排查說明（選填）')}</span>
                        <input
                          type="text"
                          value={reason}
                          onChange={(event) => setReason(event.target.value)}
                          placeholder={tr(
                            '例如：协助扫码登录、查看本地终端报错或确认 UI 样式',
                            'e.g., Help scan login QR code or inspect local build issue',
                          )}
                        />
                      </label>
                    </div>
                  ) : null}

                  {showLauncherSystemBridgeCard ? (
                    <div className="ra-request-row" role="region" aria-label={tr('锁屏与 UAC 系统支持', 'Lock Screen & UAC System Support')}>
                      <div className="ra-request-meta">
                        <strong>
                          {tr('锁屏与 UAC 安全桌面增强可一键开启', 'Lock Screen & UAC Secure Desktop Ready to Enable')}
                        </strong>
                        <span>
                          {tr(
                            '常规桌面直连已就绪；开启系统桥接服务后，Windows 锁屏（Win+L）与管理员 UAC 弹窗也可不断流远程操作。',
                            'Standard desktop control is ready; enable the system desktop service once to control Windows Lock Screen and UAC prompts.',
                          )}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="ra-btn"
                        disabled={systemBridgeBusy || busy || stepUpBusy || Boolean(systemBridgeRequestedWorkers[selectedWorkerId])}
                        onClick={() => void handleEnableSystemBridge(selectedWorkerId)}
                      >
                        {systemBridgeRequestedWorkers[selectedWorkerId] ? <Check size={14} /> : <ShieldCheck size={14} />}
                        {systemBridgeRequestedWorkers[selectedWorkerId]
                          ? tr('已发送启用请求', 'Request Sent')
                          : systemBridgeBusy
                            ? tr('正在发送…', 'Sending…')
                            : tr('一键启用系统支持', 'Enable System Support')}
                      </button>
                    </div>
                  ) : null}

                  {needsStepUpInline ? (
                    <form className="ra-step-up-card" onSubmit={handleStepUpSubmit}>
                      <div className="ra-step-up-head">
                        <ShieldCheck size={19} />
                        <div>
                          <strong>{tr('无人值守安全二次核验', 'Unattended Security Confirmation', '無人值守安全二次核驗')}</strong>
                          <p>
                            {tr(
                              '为保障无人值守桌面安全，请确认一次登录密码（15 分钟内免重复输入）',
                              'Confirm your sign-in password once to protect unattended desktop access (valid for 15 minutes).',
                            )}
                          </p>
                        </div>
                      </div>
                      <div className="ra-step-up-controls">
                        <input
                          type="password"
                          autoComplete="current-password"
                          aria-label={tr('登录密码', 'Sign-in password', '登入密碼')}
                          placeholder={tr('输入当前账号登录密码', 'Enter your account password')}
                          value={stepUpPassword}
                          onChange={(event) => setStepUpPassword(event.target.value)}
                          disabled={stepUpBusy || busy}
                        />
                        <button
                          type="submit"
                          className="ra-btn is-primary"
                          disabled={!stepUpPassword || !selectedWorkerId || stepUpBusy || busy}
                        >
                          <Lock size={14} />
                          {stepUpBusy
                            ? tr('正在核验…', 'Verifying…')
                            : pendingSystemBridgeAfterStepUp
                              ? tr('确认密码并启用系统支持', 'Verify & Enable System Support', '確認密碼並啟用系統支援')
                              : tr('确认密码并立即连接', 'Verify & Connect Now', '確認密碼並立即連線')}
                        </button>
                      </div>
                    </form>
                  ) : (
                    <footer className="ra-footer">
                      <span className="ra-security-note">
                        <ShieldCheck size={14} />
                        {stepUpVerified && stepUpExpiresAt && mode === 'unattended'
                          ? tr('二次密码验证已就绪（15 分钟免重复输入）', 'Step-up verified for this session')
                          : tr('画面与键鼠仅内存态加密中继，零落盘留存', 'Encrypted in-memory relay · Zero frame storage')}
                      </span>
                      <div className="ra-inline-actions">
                        <button type="button" className="ra-btn" disabled={busy} onClick={onClose}>
                          {tr('取消', 'Cancel', '取消')}
                        </button>
                        <button
                          type="button"
                          className="ra-btn is-primary"
                          disabled={!selectedWorkerId || busy}
                          onClick={() => void startRemoteSession(mode)}
                        >
                          <Monitor size={15} />
                          {busy
                            ? tr('正在唤醒远端桌面…', 'Waking remote desktop…')
                            : mode === 'unattended'
                              ? tr('连接无人值守桌面', 'Connect Unattended Desktop', '連線無人值守桌面')
                              : mode === 'view'
                                ? shareOffer
                                  ? tr('发起本机排查共享', 'Start Troubleshooting Share', '發起本機排查共享')
                                  : tr('进入看屏排查', 'Start Screen View', '進入看屏排查')
                                : tr('发送协助请求', 'Request Remote Control', '傳送協助請求')}
                        </button>
                      </div>
                    </footer>
                  )}
                </>
              )}
            </div>
          </>
        ) : (
          <div
            ref={stageShellRef}
            className="ra-stage-shell"
            onDragEnter={handleStageDragEnter}
            onDragOver={handleStageDragOver}
            onDragLeave={handleStageDragLeave}
            onDrop={handleStageDrop}
          >
            <div
              className="ra-hud-hover-zone"
              onMouseEnter={() => {
                if (collapseTimerRef.current) clearTimeout(collapseTimerRef.current);
                setHudCollapsed(false);
              }}
              onMouseLeave={scheduleAutoCollapse}
            >
              <div
                className={`ra-hud-bar ${!hudPinned && hudCollapsed && !openPopover ? 'is-collapsed' : ''}`}
                role="toolbar"
                aria-label={tr('远程桌面控制栏', 'Remote desktop controls', '遠端桌面控制列')}
              >
                <div className="ra-hud-group">
                  <button
                    type="button"
                    className={`ra-hud-btn ${hudPinned ? 'is-active' : ''}`}
                    aria-label={hudPinned ? tr('切换为自动收起工具栏', 'Auto-hide toolbar') : tr('固定顶部工具栏', 'Pin toolbar')}
                    title={hudPinned ? tr('已固定（点击可自动收起）', 'Pinned (click to auto-hide)') : tr('自动收起中（点击固定）', 'Auto-hide enabled')}
                    onClick={() => {
                      const next = !hudPinned;
                      setHudPinned(next);
                      if (next) setHudCollapsed(false);
                    }}
                  >
                    <Pin size={13} />
                  </button>
                  <span className="ra-machine-title">{machineLabel}</span>
                  <span className={`ra-mode-pill ${clientMode === 'viewer' ? 'is-view' : ''}`}>{modeBadgeLabel}</span>
                  {telemetryControl.flags.isSecureDesktop ? (
                    <span className="ra-secure-pill">
                      {tr('🔒 Winlogon/UAC 安全桌面', '🔒 Winlogon/UAC Secure Desktop')}
                    </span>
                  ) : null}
                </div>

                <span className="ra-hud-divider" aria-hidden="true" />

                <div className="ra-hud-group">
                  <select
                    className="ra-hud-select"
                    aria-label={tr('切换显示器', 'Select monitor', '切換顯示器')}
                    value={selectedMonitor}
                    onChange={(event) => handleMonitorChange(Number(event.target.value))}
                  >
                    {effectiveMonitors.map((mon) => (
                      <option key={mon.index} value={mon.index}>
                        {tr(`显示器 ${mon.index + 1}`, `Display ${mon.index + 1}`, `顯示器 ${mon.index + 1}`)} · {mon.width}×{mon.height}
                      </option>
                    ))}
                  </select>

                  <div
                    className="ra-quality-pill"
                    role="group"
                    aria-label={tr('画质模式', 'Quality mode', '畫質模式')}
                  >
                    {(
                      [
                        { key: 'auto', label: tr('自动', 'Auto', '自動') },
                        { key: 'sharp', label: tr('代码无损', 'Lossless Code', '程式碼無損') },
                        { key: 'smooth', label: tr('弱网流畅', 'Smooth Low-BW', '弱網流暢') },
                      ] as const
                    ).map((opt) => (
                      <button
                        key={opt.key}
                        type="button"
                        aria-pressed={qualityOption === opt.key}
                        className={`ra-quality-pill-btn ${qualityOption === opt.key ? 'is-active' : ''}`}
                        onClick={() => handleQualityChange(opt.key)}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>

                  <button
                    type="button"
                    className="ra-hud-btn"
                    onClick={() => setScaleMode((current) => (current === 'fit' ? 'actual' : 'fit'))}
                  >
                    {scaleMode === 'fit'
                      ? tr('适应窗口', 'Fit Window', '適應視窗')
                      : tr('1:1 像素', '1:1 Pixel', '1:1 像素')}
                  </button>

                  <button type="button" className="ra-hud-btn" onClick={() => void handleToggleFullscreen()}>
                    {isFullscreen ? <Minimize2 size={13} /> : <Maximize2 size={13} />}
                    {isFullscreen ? tr('退出全屏', 'Exit Fullscreen') : tr('全屏', 'Fullscreen', '全螢幕')}
                  </button>
                </div>

                <span className="ra-hud-divider" aria-hidden="true" />

                <div className="ra-hud-group">
                  {clientMode === 'controller' ? (
                    <>
                      <button
                        type="button"
                        className={`ra-hud-btn ${laserToolActive ? 'is-active' : ''}`}
                        onClick={() => {
                          flushPendingPointerMove();
                          setLaserToolActive((value) => !value);
                        }}
                      >
                        <Crosshair size={13} />
                        {tr('激光笔', 'Laser', '雷射筆')}
                      </button>

                      <div className="ra-popover-anchor">
                        <button
                          type="button"
                          className={`ra-hud-btn ${openPopover === 'keys' ? 'is-active' : ''}`}
                          onClick={() => setOpenPopover((cur) => (cur === 'keys' ? null : 'keys'))}
                        >
                          <Keyboard size={13} />
                          {tr('系统热键', 'System Keys', '系統熱鍵')}
                        </button>
                        {openPopover === 'keys' ? (
                          <div className="ra-hud-popover" role="menu">
                            <div className="ra-section-label">{tr('发送远端组合键', 'Send System Shortcut')}</div>
                            <div className="ra-quick-keys-grid">
                              <button
                                type="button"
                                className="ra-btn"
                                onClick={() => handleSendKeyCombo('ctrl_alt_del')}
                              >
                                {tr('Ctrl+Alt+Del (安全桌面)', 'Ctrl+Alt+Del (SAS)')}
                              </button>
                              <button type="button" className="ra-btn" onClick={() => handleSendKeyCombo('alt_tab')}>
                                Alt+Tab
                              </button>
                              <button type="button" className="ra-btn" onClick={() => handleSendKeyCombo('win')}>
                                {tr('Win 键', 'Win Key', 'Win 鍵')}
                              </button>
                              <button
                                type="button"
                                className="ra-btn"
                                onClick={() => handleSendKeyCombo('ctrl_shift_esc')}
                              >
                                {tr('任务管理器', 'Task Manager', '工作管理員')}
                              </button>
                            </div>
                          </div>
                        ) : null}
                      </div>

                      <div className="ra-popover-anchor">
                        <button
                          type="button"
                          className={`ra-hud-btn ${openPopover === 'text' ? 'is-active' : ''}`}
                          onClick={() => setOpenPopover((cur) => (cur === 'text' ? null : 'text'))}
                        >
                          <Send size={13} />
                          {tr('发送文字', 'Send Text', '傳送文字')}
                        </button>
                        {openPopover === 'text' ? (
                          <form className="ra-hud-popover" onSubmit={handleSendTextSubmit}>
                            <div className="ra-section-label">
                              {tr('输入或粘贴中文 / 多行文本直达远端', 'Type or paste CJK / multi-line text')}
                            </div>
                            <textarea
                              aria-label={tr('要发送的文字', 'Text to send')}
                              maxLength={MAX_TEXT_INPUT_CHARS}
                              value={textInputDraft}
                              onChange={(event) => setTextInputDraft(event.target.value.slice(0, MAX_TEXT_INPUT_CHARS))}
                              placeholder={tr('在此输入中文或长命令…', 'Enter text or command…')}
                            />
                            <div className="ra-inline-actions">
                              <button type="submit" className="ra-btn is-primary" disabled={!textInputDraft}>
                                <Send size={13} />
                                {tr('立即输入远端', 'Send to Host')}
                              </button>
                            </div>
                          </form>
                        ) : null}
                      </div>

                      <div className="ra-popover-anchor">
                        <button
                          type="button"
                          className={`ra-hud-btn ${clipboardEnabled ? 'is-active' : ''}`}
                          disabled={telemetryControl.flags.isSecureDesktop}
                          title={
                            telemetryControl.flags.isSecureDesktop
                              ? tr('锁屏/UAC 安全桌面下已物理隔离剪贴板', 'Clipboard isolated on Winlogon/UAC desktop')
                              : tr('剪贴板同步', 'Clipboard sync')
                          }
                          onClick={() => setOpenPopover((cur) => (cur === 'clipboard' ? null : 'clipboard'))}
                        >
                          <Clipboard size={13} />
                          {tr('剪贴板同步', 'Clipboard', '剪貼簿同步')}
                        </button>
                        {openPopover === 'clipboard' ? (
                          <div className="ra-hud-popover is-right">
                            <label className="ra-checkbox-row">
                              <input
                                type="checkbox"
                                checked={clipboardEnabled}
                                disabled={clipboardBusy || telemetryControl.flags.isSecureDesktop}
                                onChange={() => void handleToggleClipboardSync()}
                              />
                              <span>{tr('允许当前会话读写剪贴板', 'Enable clipboard sync for this session')}</span>
                            </label>
                            {clipboardEnabled && !telemetryControl.flags.isSecureDesktop ? (
                              <>
                                <textarea
                                  aria-label={tr('剪贴板内容', 'Clipboard text')}
                                  value={clipboardDraft}
                                  onChange={(event) => setClipboardDraft(event.target.value)}
                                  placeholder={tr('留空则直接推送本机剪贴板，或在此粘贴内容…', 'Paste text or leave blank to push local clipboard…')}
                                />
                                <div className="ra-inline-actions">
                                  <button type="button" className="ra-btn" onClick={handleReadRemoteClipboard}>
                                    {tr('读取远端', 'Read Remote', '讀取遠端')}
                                  </button>
                                  <button
                                    type="button"
                                    className="ra-btn is-primary"
                                    onClick={() => void handleWriteRemoteClipboard()}
                                  >
                                    {tr('写入远端', 'Push to Remote', '寫入遠端')}
                                  </button>
                                </div>
                                {remoteClipboardText ? (
                                  <div className="ra-request-meta">
                                    <span>{tr('已读取远端剪贴板：', 'Remote clipboard:')}</span>
                                    <strong>{remoteClipboardText.slice(0, 140)}</strong>
                                  </div>
                                ) : null}
                              </>
                            ) : null}
                          </div>
                        ) : null}
                      </div>

                      <input
                        ref={fileInputRef}
                        type="file"
                        multiple
                        className="ra-hidden-file-input"
                        aria-label={tr('选择要投递的文件', 'Choose files to transfer')}
                        disabled={!canDropFiles || fileDropBusy}
                        onChange={handleFileInputChange}
                      />
                      <button
                        type="button"
                        className={`ra-hud-btn ${fileDropBusy ? 'is-active' : ''}`}
                        disabled={!canDropFiles || fileDropBusy}
                        title={
                          telemetryControl.flags.isSecureDesktop
                            ? tr('锁屏或安全桌面下已禁止投递文件', 'File transfer disabled on locked/secure desktop')
                            : tr('投递文件至远端 Downloads/AgentHub-RemoteDrop（上限 50 MB）', 'Send files to remote Downloads/AgentHub-RemoteDrop (max 50 MB)')
                        }
                        onClick={() => fileInputRef.current?.click()}
                      >
                        <Upload size={13} />
                        {fileDropBusy ? tr('传输中…', 'Uploading…') : tr('传文件', 'Send File', '傳檔案')}
                      </button>
                    </>
                  ) : (
                    <span className="ra-hud-btn is-active" aria-live="polite">
                      <Crosshair size={13} />
                      {tr('激光笔标注模式', 'Laser Pointer Active', '雷射筆標註模式')}
                    </span>
                  )}

                  <button type="button" className="ra-hud-btn" onClick={handleDownloadScreenshot}>
                    <Camera size={13} />
                    {tr('截图', 'Screenshot', '截圖')}
                  </button>
                </div>

                <span className="ra-hud-divider" aria-hidden="true" />

                <div className="ra-hud-group">
                  <span className="ra-telemetry-pill" aria-live="off">
                    <span>{hudStats.rttMs !== null ? `${hudStats.rttMs} ms` : '-- ms'}</span>
                    <span>·</span>
                    <span>{hudStats.fps} FPS</span>
                    {hudStats.kbps > 0 ? (
                      <>
                        <span>·</span>
                        <span>{hudStats.kbps} KB/s</span>
                      </>
                    ) : null}
                    {telemetryControl.losslessPolished ? (
                      <span className="ra-lossless-badge">
                        <Sparkles size={10} style={{ display: 'inline', marginRight: 3 }} />
                        {tr('无损文字', 'Lossless Text', '無損文字')}
                      </span>
                    ) : null}
                  </span>

                  <button
                    type="button"
                    className="ra-hud-btn is-disconnect"
                    onClick={() => void handleDisconnect()}
                  >
                    <PowerOff size={13} />
                    {tr('断开', 'Disconnect', '中斷連線')}
                  </button>
                </div>
              </div>
            </div>

            {telemetryControl.flags.uacElevationNeeded && !uacBannerDismissed ? (
              <div className="ra-uac-banner" role="status">
                <ShieldAlert size={16} />
                <span>
                  {currentBridgeRequested
                    ? tr(
                        '已向被控端发送系统服务启用请求，请在被控电脑弹出的 Windows 授权框点击「是」，完成后锁屏与 UAC 界面将自动接管。',
                        'System desktop service request sent. Click "Yes" on the host Windows elevation prompt to enable Lock Screen & UAC control.',
                      )
                    : tr(
                        '检测到 Windows 锁屏或 UAC 安全桌面。启用系统桥接服务后，即可直接远程输入锁屏密码与点击 UAC 授权。',
                        'Windows Lock Screen or UAC Secure Desktop detected. Enable the system desktop service once to control Lock Screen & UAC prompts.',
                      )}
                </span>
                <div className="ra-inline-actions">
                  {isPrivilegedRole && currentBridgeWorkerId ? (
                    <button
                      type="button"
                      className="ra-btn is-primary"
                      disabled={systemBridgeBusy || currentBridgeRequested}
                      onClick={() => void handleEnableSystemBridge(currentBridgeWorkerId)}
                    >
                      {currentBridgeRequested ? <Check size={13} /> : <ShieldCheck size={13} />}
                      {currentBridgeRequested
                        ? tr('已发送启用请求', 'Request Sent')
                        : systemBridgeBusy
                          ? tr('正在启用…', 'Enabling…')
                          : tr('一键启用锁屏 / UAC 支持', 'Enable Lock Screen & UAC')}
                    </button>
                  ) : null}
                  <button type="button" className="ra-btn" onClick={() => setUacBannerDismissed(true)}>
                    {tr('知道了', 'Dismiss')}
                  </button>
                </div>
              </div>
            ) : null}

            {fileDropStatus ? (
              <div
                className={`ra-file-drop-toast is-${fileDropStatus.tone}`}
                role={fileDropStatus.tone === 'error' ? 'alert' : 'status'}
              >
                <div className="ra-file-drop-toast-copy">
                  <strong>{fileDropStatus.message}</strong>
                  {fileDropStatus.detail ? <span>{fileDropStatus.detail}</span> : null}
                </div>
                <button
                  type="button"
                  className="ra-hud-btn"
                  aria-label={tr('关闭传输提示', 'Dismiss transfer notice')}
                  onClick={() => setFileDropStatus(null)}
                >
                  <X size={12} />
                </button>
              </div>
            ) : null}

            {dragOverlayActive && canDropFiles ? (
              <div className="ra-dropzone-overlay" role="status" aria-live="polite">
                <div className="ra-dropzone-card">
                  <Upload size={26} />
                  <strong>{tr('释放鼠标即可投递文件到远端电脑', 'Drop files to send to remote host')}</strong>
                  <span>
                    {tr(
                      '文件将加密传输并原子保存至 ~/Downloads/AgentHub-RemoteDrop（单文件上限 50 MB）',
                      'Encrypted relay · Saved atomically to ~/Downloads/AgentHub-RemoteDrop (up to 50 MB)',
                    )}
                  </span>
                </div>
              </div>
            ) : null}

            <div className="ra-viewport">
              <div className={`ra-canvas-wrap ${scaleMode === 'actual' ? 'is-actual' : ''}`}>
                <canvas
                  ref={canvasRef}
                  tabIndex={0}
                  aria-label={tr('远端桌面画面', 'Remote desktop canvas', '遠端桌面畫面')}
                  className={`ra-canvas ${scaleMode === 'actual' ? 'is-actual' : ''} ${isLaserInteraction ? 'is-laser' : ''}`}
                  onContextMenu={(event) => event.preventDefault()}
                  onPointerMove={handleCanvasPointerMove}
                  onPointerDown={handleCanvasPointerDown}
                  onPointerUp={handleCanvasPointerUp}
                  onMouseDown={() => flushPendingPointerMove()}
                  onMouseUp={() => flushPendingPointerMove()}
                  onPointerLeave={handleCanvasPointerLeave}
                  onWheel={handleCanvasWheel}
                  onKeyDown={handleCanvasKeyDown}
                  onKeyUp={handleCanvasKeyUp}
                  onBlur={releaseAllHeldKeys}
                />

                <div className="ra-overlay-layer" aria-hidden="true">
                  {showRemoteCursor ? (
                    <div
                      ref={bindRemoteCursorRef}
                      className="ra-remote-cursor"
                      style={{ left: '0px', top: '0px' }}
                    />
                  ) : null}

                  {localLaserPos ? (
                    <div
                      className="ra-laser-dot"
                      style={{ left: `${localLaserPos.x}px`, top: `${localLaserPos.y}px` }}
                    />
                  ) : null}

                  {peerLasers.map((peer) => {
                    const pos = projectNormalizedPointToOverlay(
                      peer.nx,
                      peer.ny,
                      overlayBox,
                      screenW,
                      screenH,
                      scaleMode,
                    );
                    return (
                      <div
                        key={peer.id}
                        className="ra-laser-dot is-peer"
                        style={{ left: `${pos.x}px`, top: `${pos.y}px` }}
                      >
                        <span className="ra-laser-tag">{peer.email}</span>
                      </div>
                    );
                  })}

                  {ripples.map((ripple) => {
                    const pos = projectNormalizedPointToOverlay(
                      ripple.nx,
                      ripple.ny,
                      overlayBox,
                      screenW,
                      screenH,
                      scaleMode,
                    );
                    return (
                      <div
                        key={ripple.id}
                        className="ra-laser-ripple"
                        style={{ left: `${pos.x}px`, top: `${pos.y}px` }}
                      />
                    );
                  })}
                </div>

                {stage === 'connecting' || !telemetryControl.hasFirstFrame ? (
                  <div className="ra-stage-placeholder">
                    <RefreshCw className="spin-icon" size={22} />
                    <span>
                      {stage === 'connecting'
                        ? tr('正在建立加密二进制桌面通道…', 'Connecting encrypted desktop stream…')
                        : tr('已连接，正在等待首帧高清画面…', 'Connected, awaiting first desktop frame…')}
                    </span>
                  </div>
                ) : null}
              </div>
            </div>
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}

export default RemoteAssistModal;
