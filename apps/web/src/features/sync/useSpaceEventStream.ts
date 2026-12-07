import { useCallback, useEffect, useRef, useState } from 'react';
import { buildSpaceStreamUrl } from '../../api';

export const STREAM_HEALTHY_POLL_INTERVAL_MS = 120_000;
export const STREAM_FALLBACK_POLL_INTERVAL_MS = 15_000;
export const STREAM_HEARTBEAT_WATCHDOG_MS = 40_000;
export const STREAM_RECONNECT_BASE_MS = 1_000;
export const STREAM_RECONNECT_MAX_MS = 30_000;

export type SpaceEventStreamStatus =
  | 'idle'
  | 'connecting'
  | 'healthy'
  | 'degraded'
  | 'recovering'
  | 'revoked';

export type SpaceEventStreamResyncReason = 'resync_required' | 'acl_changed';

export interface SpaceEventStreamRecoveryResult {
  streamCursor?: string | null;
}

export interface EventSourceLike {
  readonly url: string;
  readonly readyState: number;
  readonly withCredentials?: boolean;
  addEventListener(type: string, listener: (event: MessageEvent | Event) => void): void;
  removeEventListener(type: string, listener: (event: MessageEvent | Event) => void): void;
  close(): void;
}

export type EventSourceFactory = (url: string, init: EventSourceInit) => EventSourceLike;

export interface UseSpaceEventStreamOptions {
  enabled: boolean;
  spaceId: string | null | undefined;
  userId?: string | null | undefined;
  authSessionEpoch?: number;
  initialCursor: string;
  onCursorChange?: (cursor: string) => void;
  onIncrementalChange: () => Promise<void>;
  onFullResync: (reason: SpaceEventStreamResyncReason) => Promise<SpaceEventStreamRecoveryResult | void>;
  onAuthRevoked: () => void;
  onStreamDisconnect?: () => void;
  eventSourceFactory?: EventSourceFactory;
  random?: () => number;
}

export interface UseSpaceEventStreamState {
  status: SpaceEventStreamStatus;
  isHealthy: boolean;
  pollIntervalMs: number;
  lastCursor: string;
  recoveryPending: boolean;
  permanentlyRevoked: boolean;
  retryRecoveryIfPending: () => Promise<boolean>;
}

function defaultEventSourceFactory(url: string, init: EventSourceInit): EventSourceLike | null {
  if (typeof globalThis.EventSource !== 'function') {
    return null;
  }
  return new globalThis.EventSource(url, init);
}

export function computeReconnectBackoffMs(attempt: number, random: () => number = Math.random): number {
  const clampedAttempt = Math.max(0, Math.min(attempt, 10));
  const exponential = Math.min(STREAM_RECONNECT_MAX_MS, STREAM_RECONNECT_BASE_MS * 2 ** clampedAttempt);
  const jitterFactor = 0.75 + 0.5 * Math.max(0, Math.min(1, random()));
  return Math.max(250, Math.round(exponential * jitterFactor));
}

function readLastEventId(event: Event): string {
  const maybeMessage = event as Partial<MessageEvent>;
  return typeof maybeMessage.lastEventId === 'string' ? maybeMessage.lastEventId : '';
}

export function useSpaceEventStream({
  enabled,
  spaceId,
  userId,
  authSessionEpoch = 0,
  initialCursor,
  onCursorChange,
  onIncrementalChange,
  onFullResync,
  onAuthRevoked,
  onStreamDisconnect,
  eventSourceFactory,
  random = Math.random,
}: UseSpaceEventStreamOptions): UseSpaceEventStreamState {
  const normalizedSpaceId = typeof spaceId === 'string' ? spaceId.trim() : '';
  const normalizedUserId = typeof userId === 'string' ? userId.trim() : '';
  const scopeIdentity = `${normalizedUserId}|${normalizedSpaceId}|${authSessionEpoch}`;

  const [status, setStatus] = useState<SpaceEventStreamStatus>('idle');
  const statusRef = useRef<SpaceEventStreamStatus>('idle');
  const updateStatus = useCallback((next: SpaceEventStreamStatus) => {
    statusRef.current = next;
    if (mountedRef.current) {
      setStatus(next);
    }
  }, []);
  const [lastCursor, setLastCursor] = useState<string>(initialCursor || '');
  const [recoveryPending, setRecoveryPending] = useState(false);
  const [permanentlyRevoked, setPermanentlyRevoked] = useState(false);

  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;
  const spaceIdRef = useRef(normalizedSpaceId);
  spaceIdRef.current = normalizedSpaceId;
  const scopeIdentityRef = useRef(scopeIdentity);
  const initialCursorRef = useRef(initialCursor);
  initialCursorRef.current = initialCursor;
  const onCursorChangeRef = useRef(onCursorChange);
  onCursorChangeRef.current = onCursorChange;
  const onIncrementalChangeRef = useRef(onIncrementalChange);
  onIncrementalChangeRef.current = onIncrementalChange;
  const onFullResyncRef = useRef(onFullResync);
  onFullResyncRef.current = onFullResync;
  const onAuthRevokedRef = useRef(onAuthRevoked);
  onAuthRevokedRef.current = onAuthRevoked;
  const onStreamDisconnectRef = useRef(onStreamDisconnect);
  onStreamDisconnectRef.current = onStreamDisconnect;
  const eventSourceFactoryRef = useRef(eventSourceFactory);
  eventSourceFactoryRef.current = eventSourceFactory;
  const randomRef = useRef(random);
  randomRef.current = random;

  const mountedRef = useRef(true);
  const activeSourceRef = useRef<EventSourceLike | null>(null);
  const activeSourceCleanupRef = useRef<(() => void) | null>(null);
  const watchdogTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const reconnectAttemptRef = useRef(0);

  const lastCursorRef = useRef(initialCursor || '');
  const preRecoveryCursorRef = useRef<string | null>(null);
  const recoveryPendingRef = useRef(false);
  const recoveryReasonRef = useRef<SpaceEventStreamResyncReason>('resync_required');
  const recoveryInFlightRef = useRef(false);
  const trailingRecoveryNeededRef = useRef(false);
  const permanentlyRevokedRef = useRef(false);

  const refreshInFlightRef = useRef(false);
  const trailingRefreshNeededRef = useRef(false);
  const latestChangeEventIdRef = useRef('');

  const connectRef = useRef<() => void>(() => undefined);
  const runRecoveryRef = useRef<(reason: SpaceEventStreamResyncReason) => Promise<boolean>>(async () => false);

  const clearWatchdogTimer = useCallback(() => {
    if (watchdogTimerRef.current !== null) {
      globalThis.clearTimeout(watchdogTimerRef.current);
      watchdogTimerRef.current = null;
    }
  }, []);

  const clearReconnectTimer = useCallback(() => {
    if (reconnectTimerRef.current !== null) {
      globalThis.clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
  }, []);

  const closeActiveEventSource = useCallback(() => {
    clearWatchdogTimer();
    const detach = activeSourceCleanupRef.current;
    activeSourceCleanupRef.current = null;
    detach?.();
    const source = activeSourceRef.current;
    activeSourceRef.current = null;
    if (source) {
      try {
        source.close();
      } catch {
        // Closing an already-closed EventSource is safe to ignore.
      }
    }
  }, [clearWatchdogTimer]);

  const commitCursor = useCallback((nextCursor: string) => {
    lastCursorRef.current = nextCursor;
    if (mountedRef.current) {
      setLastCursor(nextCursor);
    }
    onCursorChangeRef.current?.(nextCursor);
  }, []);

  // Synchronously adopt initialCursor when we do not yet have a stream cursor and are not locked in recovery/revocation.
  if (
    scopeIdentityRef.current === scopeIdentity &&
    !recoveryPendingRef.current &&
    !permanentlyRevokedRef.current &&
    !lastCursorRef.current &&
    initialCursor
  ) {
    lastCursorRef.current = initialCursor;
  }

  const scheduleReconnect = useCallback(
    (mode: 'connect' | 'recovery') => {
      clearReconnectTimer();
      if (!mountedRef.current || permanentlyRevokedRef.current || !enabledRef.current || !spaceIdRef.current) {
        return;
      }
      const attempt = reconnectAttemptRef.current;
      reconnectAttemptRef.current = attempt + 1;
      const delayMs = computeReconnectBackoffMs(attempt, randomRef.current);
      const scheduledScope = scopeIdentityRef.current;
      reconnectTimerRef.current = globalThis.setTimeout(() => {
        reconnectTimerRef.current = null;
        if (
          !mountedRef.current ||
          scopeIdentityRef.current !== scheduledScope ||
          permanentlyRevokedRef.current ||
          !enabledRef.current ||
          !spaceIdRef.current
        ) {
          return;
        }
        if (mode === 'recovery' || recoveryPendingRef.current) {
          void runRecoveryRef.current(recoveryReasonRef.current);
        } else {
          connectRef.current();
        }
      }, delayMs);
    },
    [clearReconnectTimer],
  );

  const triggerIncrementalRefresh = useCallback(
    (incomingEventId?: string) => {
      if (
        !mountedRef.current ||
        permanentlyRevokedRef.current ||
        recoveryPendingRef.current ||
        !enabledRef.current ||
        !spaceIdRef.current
      ) {
        return;
      }
      if (incomingEventId) {
        latestChangeEventIdRef.current = incomingEventId;
      }
      if (refreshInFlightRef.current) {
        trailingRefreshNeededRef.current = true;
        return;
      }

      const capturedScope = scopeIdentityRef.current;
      refreshInFlightRef.current = true;
      void (async () => {
        try {
          while (true) {
            trailingRefreshNeededRef.current = false;
            const targetEventId = latestChangeEventIdRef.current;
            if (
              !mountedRef.current ||
              scopeIdentityRef.current !== capturedScope ||
              permanentlyRevokedRef.current ||
              recoveryPendingRef.current ||
              !enabledRef.current
            ) {
              break;
            }
            await onIncrementalChangeRef.current();
            if (
              !mountedRef.current ||
              scopeIdentityRef.current !== capturedScope ||
              permanentlyRevokedRef.current ||
              recoveryPendingRef.current ||
              !enabledRef.current
            ) {
              break;
            }
            if (targetEventId) {
              commitCursor(targetEventId);
              if (latestChangeEventIdRef.current === targetEventId) {
                latestChangeEventIdRef.current = '';
              }
            }
            if (!trailingRefreshNeededRef.current) {
              break;
            }
          }
        } catch {
          // Retain lastCursorRef on delta error so reconnect/poll replays missed updates.
        } finally {
          refreshInFlightRef.current = false;
          if (
            trailingRefreshNeededRef.current &&
            mountedRef.current &&
            scopeIdentityRef.current === capturedScope &&
            !permanentlyRevokedRef.current &&
            !recoveryPendingRef.current &&
            enabledRef.current
          ) {
            trailingRefreshNeededRef.current = false;
            triggerIncrementalRefresh();
          }
        }
      })();
    },
    [commitCursor],
  );

  const runRecoveryCatchUp = useCallback(
    async (reason: SpaceEventStreamResyncReason): Promise<boolean> => {
      if (!mountedRef.current || permanentlyRevokedRef.current) {
        return false;
      }
      recoveryReasonRef.current = reason;
      closeActiveEventSource();
      clearReconnectTimer();
      trailingRefreshNeededRef.current = false;
      latestChangeEventIdRef.current = '';

      if (preRecoveryCursorRef.current === null) {
        preRecoveryCursorRef.current = lastCursorRef.current;
      }
      recoveryPendingRef.current = true;
      setRecoveryPending(true);
      updateStatus('recovering');

      if (recoveryInFlightRef.current) {
        trailingRecoveryNeededRef.current = true;
        return false;
      }

      const capturedScope = scopeIdentityRef.current;
      recoveryInFlightRef.current = true;
      try {
        while (true) {
          trailingRecoveryNeededRef.current = false;
          const activeReason = recoveryReasonRef.current;
          // Ensure pre-recovery anchor is strictly retained before attempting 4-view catch-up.
          if (preRecoveryCursorRef.current !== null) {
            lastCursorRef.current = preRecoveryCursorRef.current;
          }
          const result = await onFullResyncRef.current(activeReason);
          if (
            !mountedRef.current ||
            scopeIdentityRef.current !== capturedScope ||
            permanentlyRevokedRef.current
          ) {
            return false;
          }
          if (trailingRecoveryNeededRef.current) {
            continue;
          }

          // All 4 views succeeded: unlock recoveryPending, promote page1StreamCursor, and reopen EventSource!
          const promotedCursor =
            result && typeof result.streamCursor === 'string'
              ? result.streamCursor
              : preRecoveryCursorRef.current ?? lastCursorRef.current;
          preRecoveryCursorRef.current = null;
          recoveryPendingRef.current = false;
          reconnectAttemptRef.current = 0;
          setRecoveryPending(false);
          commitCursor(promotedCursor);

          if (enabledRef.current && spaceIdRef.current && !permanentlyRevokedRef.current) {
            connectRef.current();
          } else {
            updateStatus('idle');
          }
          return true;
        }
      } catch {
        if (
          mountedRef.current &&
          scopeIdentityRef.current === capturedScope &&
          !permanentlyRevokedRef.current
        ) {
          // Keep recoveryPending = true and retain pre-recovery cursor so next retry replays all 4 views!
          if (preRecoveryCursorRef.current !== null) {
            lastCursorRef.current = preRecoveryCursorRef.current;
            setLastCursor(preRecoveryCursorRef.current);
          }
          recoveryPendingRef.current = true;
          setRecoveryPending(true);
          updateStatus('recovering');
          scheduleReconnect('recovery');
        }
        return false;
      } finally {
        recoveryInFlightRef.current = false;
      }
    },
    [clearReconnectTimer, closeActiveEventSource, commitCursor, scheduleReconnect],
  );
  runRecoveryRef.current = runRecoveryCatchUp;

  const armWatchdog = useCallback(
    (source: EventSourceLike, capturedScope: string) => {
      clearWatchdogTimer();
      watchdogTimerRef.current = globalThis.setTimeout(() => {
        watchdogTimerRef.current = null;
        if (
          !mountedRef.current ||
          scopeIdentityRef.current !== capturedScope ||
          activeSourceRef.current !== source ||
          permanentlyRevokedRef.current
        ) {
          return;
        }
        // 40s elapsed with no SSE frame -> close EventSource, degrade to 15s HTTP delta polling, and backoff reconnect.
        const wasHealthy = statusRef.current === 'healthy';
        closeActiveEventSource();
        updateStatus('degraded');
        if (wasHealthy) {
          onStreamDisconnectRef.current?.();
        }
        triggerIncrementalRefresh();
        scheduleReconnect('connect');
      }, STREAM_HEARTBEAT_WATCHDOG_MS);
    },
    [clearWatchdogTimer, closeActiveEventSource, scheduleReconnect, triggerIncrementalRefresh],
  );

  const connect = useCallback(() => {
    if (
      !mountedRef.current ||
      permanentlyRevokedRef.current ||
      recoveryPendingRef.current ||
      !enabledRef.current ||
      !spaceIdRef.current
    ) {
      return;
    }

    closeActiveEventSource();
    clearReconnectTimer();

    if (!lastCursorRef.current && initialCursorRef.current) {
      lastCursorRef.current = initialCursorRef.current;
    }

    const url = buildSpaceStreamUrl(spaceIdRef.current, lastCursorRef.current);
    const factory = eventSourceFactoryRef.current ?? defaultEventSourceFactory;
    let source: EventSourceLike | null = null;
    try {
      source = factory(url, { withCredentials: true });
    } catch {
      source = null;
    }

    if (!source) {
      updateStatus('degraded');
      return;
    }

    const capturedScope = scopeIdentityRef.current;
    activeSourceRef.current = source;
    updateStatus('connecting');
    armWatchdog(source, capturedScope);

    const isCurrentActiveSource = () =>
      mountedRef.current &&
      scopeIdentityRef.current === capturedScope &&
      activeSourceRef.current === source &&
      !permanentlyRevokedRef.current;

    const handleOpen = () => {
      if (!isCurrentActiveSource()) return;
      armWatchdog(source!, capturedScope);
    };

    const handleReady = (event: Event) => {
      if (!isCurrentActiveSource() || recoveryPendingRef.current) return;
      armWatchdog(source!, capturedScope);
      reconnectAttemptRef.current = 0;
      const eventId = readLastEventId(event);
      if (eventId) {
        commitCursor(eventId);
      }
      updateStatus('healthy');
    };

    const handleHeartbeat = () => {
      if (!isCurrentActiveSource() || recoveryPendingRef.current) return;
      armWatchdog(source!, capturedScope);
    };

    const handleChange = (event: Event) => {
      if (!isCurrentActiveSource() || recoveryPendingRef.current) return;
      armWatchdog(source!, capturedScope);
      reconnectAttemptRef.current = 0;
      updateStatus('healthy');
      const eventId = readLastEventId(event);
      triggerIncrementalRefresh(eventId || undefined);
    };

    const handleResyncRequired = () => {
      if (!isCurrentActiveSource()) return;
      void runRecoveryCatchUp('resync_required');
    };

    const handleAclChanged = () => {
      if (!isCurrentActiveSource()) return;
      void runRecoveryCatchUp('acl_changed');
    };

    const handleAuthRevoked = () => {
      if (!mountedRef.current || scopeIdentityRef.current !== capturedScope || permanentlyRevokedRef.current) {
        return;
      }
      permanentlyRevokedRef.current = true;
      recoveryPendingRef.current = false;
      trailingRecoveryNeededRef.current = false;
      trailingRefreshNeededRef.current = false;
      latestChangeEventIdRef.current = '';
      preRecoveryCursorRef.current = null;
      closeActiveEventSource();
      clearReconnectTimer();
      setRecoveryPending(false);
      setPermanentlyRevoked(true);
      updateStatus('revoked');
      onAuthRevokedRef.current();
    };

    const handleError = () => {
      if (!isCurrentActiveSource()) return;
      const wasHealthy = statusRef.current === 'healthy';
      closeActiveEventSource();
      if (permanentlyRevokedRef.current) return;
      if (wasHealthy) {
        onStreamDisconnectRef.current?.();
      }
      if (recoveryPendingRef.current) {
        updateStatus('recovering');
        scheduleReconnect('recovery');
        return;
      }
      updateStatus('degraded');
      scheduleReconnect('connect');
    };

    source.addEventListener('open', handleOpen);
    source.addEventListener('ready', handleReady);
    source.addEventListener('heartbeat', handleHeartbeat);
    source.addEventListener('change', handleChange);
    source.addEventListener('resync_required', handleResyncRequired);
    source.addEventListener('acl_changed', handleAclChanged);
    source.addEventListener('auth_revoked', handleAuthRevoked);
    source.addEventListener('error', handleError);

    activeSourceCleanupRef.current = () => {
      source?.removeEventListener('open', handleOpen);
      source?.removeEventListener('ready', handleReady);
      source?.removeEventListener('heartbeat', handleHeartbeat);
      source?.removeEventListener('change', handleChange);
      source?.removeEventListener('resync_required', handleResyncRequired);
      source?.removeEventListener('acl_changed', handleAclChanged);
      source?.removeEventListener('auth_revoked', handleAuthRevoked);
      source?.removeEventListener('error', handleError);
    };
  }, [
    armWatchdog,
    clearReconnectTimer,
    closeActiveEventSource,
    commitCursor,
    runRecoveryCatchUp,
    scheduleReconnect,
    triggerIncrementalRefresh,
    updateStatus,
  ]);
  connectRef.current = connect;

  // Reset all stream, recovery, and revocation states cleanly when user/space/authEpoch changes.
  useEffect(() => {
    if (scopeIdentityRef.current !== scopeIdentity) {
      scopeIdentityRef.current = scopeIdentity;
      closeActiveEventSource();
      clearReconnectTimer();
      reconnectAttemptRef.current = 0;
      permanentlyRevokedRef.current = false;
      recoveryPendingRef.current = false;
      recoveryInFlightRef.current = false;
      trailingRecoveryNeededRef.current = false;
      refreshInFlightRef.current = false;
      trailingRefreshNeededRef.current = false;
      latestChangeEventIdRef.current = '';
      preRecoveryCursorRef.current = null;
      lastCursorRef.current = initialCursorRef.current || '';
      setPermanentlyRevoked(false);
      setRecoveryPending(false);
      setLastCursor(lastCursorRef.current);
      updateStatus('idle');
    }
  }, [clearReconnectTimer, closeActiveEventSource, scopeIdentity, updateStatus]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      closeActiveEventSource();
      clearReconnectTimer();
    };
  }, [clearReconnectTimer, closeActiveEventSource]);

  useEffect(() => {
    if (!enabled || !normalizedSpaceId) {
      closeActiveEventSource();
      clearReconnectTimer();
      if (!permanentlyRevokedRef.current && !recoveryPendingRef.current) {
        updateStatus('idle');
      }
      return;
    }
    if (permanentlyRevokedRef.current) {
      closeActiveEventSource();
      clearReconnectTimer();
      updateStatus('revoked');
      return;
    }
    if (recoveryPendingRef.current) {
      if (!recoveryInFlightRef.current) {
        void runRecoveryRef.current(recoveryReasonRef.current);
      }
      return;
    }
    if (!activeSourceRef.current) {
      connectRef.current();
    }
  }, [clearReconnectTimer, closeActiveEventSource, enabled, normalizedSpaceId, scopeIdentity, updateStatus]);

  const retryRecoveryIfPending = useCallback(async (): Promise<boolean> => {
    if (permanentlyRevokedRef.current || !recoveryPendingRef.current) {
      return false;
    }
    return runRecoveryRef.current(recoveryReasonRef.current);
  }, []);

  const isHealthy =
    enabled &&
    Boolean(normalizedSpaceId) &&
    status === 'healthy' &&
    !recoveryPending &&
    !permanentlyRevoked;

  const pollIntervalMs = isHealthy
    ? STREAM_HEALTHY_POLL_INTERVAL_MS
    : STREAM_FALLBACK_POLL_INTERVAL_MS;

  return {
    status,
    isHealthy,
    pollIntervalMs,
    lastCursor,
    recoveryPending,
    permanentlyRevoked,
    retryRecoveryIfPending,
  };
}
