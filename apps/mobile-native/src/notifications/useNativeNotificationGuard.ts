import { AgentHubApiError } from '@agenthub/client-core';
import { useCallback, useEffect, useRef, useState } from 'react';
import { AppState, type AppStateStatus } from 'react-native';
import type { MobileApi } from '../api/mobileApi';
import {
  consumeLastNotificationResponse,
  deliverClaimedNotification,
  deliverNewNotifications,
  confirmStagedNotification,
  discardStagedNotification,
  enableNativeNotifications,
  nativeNotificationsEnabled,
  retryStagedNotifications,
  stageNotification,
  subscribeToNotificationResponses,
} from './nativeNotifications';
import { notificationSignals } from './notificationSignals';
import { syncNotificationLedger } from './notificationLedger';
import { registerCurrentPushDevice } from './pushRegistration';

const PUSH_REGISTRATION_RETRY_MS = 60_000;
const PUSH_REGISTRATION_REFRESH_MS = 24 * 60 * 60 * 1_000;

type NotificationApi = Pick<
  MobileApi,
  'listJobs' | 'listNotifications' | 'listPermissions' | 'markNotificationDelivered' | 'markNotificationRead' | 'upsertPushDevice' | 'revokePushDevice'
>;

export interface NativeNotificationGuardState {
  enabled: boolean;
  pendingCount: number;
  syncing: boolean;
  enable(): Promise<void>;
  refresh(): Promise<void>;
}

export function useNativeNotificationGuard(
  api: NotificationApi,
  csrfToken: string,
  onError?: (error: unknown) => void,
  onOpenSession?: (sessionId: string, permissionId?: string | null) => void,
  onOpenTask?: (taskId: string) => void,
): NativeNotificationGuardState {
  const [enabled, setEnabled] = useState(false);
  const [pendingCount, setPendingCount] = useState(0);
  const [syncing, setSyncing] = useState(false);
  const inFlight = useRef(false);
  const pushRegistrationNextAttemptAt = useRef(0);
  const handledResponses = useRef(new Set<string>());

  const reportGuardError = useCallback(
    (error: unknown, silentTransientErrors: boolean) => {
      if (!silentTransientErrors) {
        onError?.(error);
        return;
      }
      if (error instanceof AgentHubApiError && (error.status === 401 || error.status === 403)) {
        onError?.(error);
      }
    },
    [onError],
  );

  const runRefresh = useCallback(
    async (options: { silentTransientErrors?: boolean } = {}) => {
      if (inFlight.current) return;
      const silentTransientErrors = Boolean(options.silentTransientErrors);
      inFlight.current = true;
      setSyncing(true);
      try {
        const permissionGranted = await nativeNotificationsEnabled();
        setEnabled(permissionGranted);
        const now = Date.now();
        if (permissionGranted && now >= pushRegistrationNextAttemptAt.current) {
          pushRegistrationNextAttemptAt.current = now + PUSH_REGISTRATION_RETRY_MS;
          try {
            const registered = await registerCurrentPushDevice(api, csrfToken);
            if (registered) {
              pushRegistrationNextAttemptAt.current = now + PUSH_REGISTRATION_REFRESH_MS;
            }
          } catch (error) {
            reportGuardError(error, silentTransientErrors);
          }
        }
        if (permissionGranted) await retryStagedNotifications();
        const ledger = await syncNotificationLedger(
          api,
          csrfToken,
          deliverClaimedNotification,
          permissionGranted,
          {
            stage: stageNotification,
            confirm: confirmStagedNotification,
            discard: discardStagedNotification,
          },
        );
        if (ledger.available) {
          setPendingCount(ledger.pendingCount);
          return;
        }
        const [permissionPayload, jobPayload] = await Promise.all([
          api.listPermissions(undefined, 'pending'),
          api.listJobs(),
        ]);
        const legacySignals = notificationSignals(permissionPayload.items, jobPayload.items);
        setPendingCount(legacySignals.length);
        await deliverNewNotifications(legacySignals);
      } catch (error) {
        reportGuardError(error, silentTransientErrors);
      } finally {
        inFlight.current = false;
        setSyncing(false);
      }
    },
    [api, csrfToken, reportGuardError],
  );

  const refresh = useCallback(async () => {
    await runRefresh({ silentTransientErrors: false });
  }, [runRefresh]);

  useEffect(() => {
    const isForegroundState = (state: AppStateStatus | string | null | undefined) =>
      state !== 'background' && state !== 'inactive';

    let currentAppState: AppStateStatus | string | null | undefined = AppState.currentState;
    let pollTimer: ReturnType<typeof setInterval> | null = null;

    const stopPolling = () => {
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    };

    const startPolling = () => {
      if (pollTimer !== null) return;
      pollTimer = setInterval(() => {
        if (!isForegroundState(currentAppState)) return;
        void runRefresh();
      }, 30_000);
    };

    if (isForegroundState(currentAppState)) {
      void runRefresh();
      startPolling();
    }

    const subscription = AppState.addEventListener?.('change', (nextState) => {
      const wasForeground = isForegroundState(currentAppState);
      const nextIsForeground = isForegroundState(nextState);
      currentAppState = nextState;
      if (!nextIsForeground) {
        stopPolling();
        return;
      }
      if (!wasForeground && nextState === 'active') {
        void runRefresh({ silentTransientErrors: true });
      }
      startPolling();
    });

    return () => {
      stopPolling();
      subscription?.remove?.();
    };
  }, [runRefresh]);

  const handleNotificationResponse = useCallback(({ notificationId, sessionId, permissionId, taskId, legacy }: {
    notificationId: string;
    sessionId: string | null;
    permissionId?: string | null;
    taskId?: string | null;
    legacy?: boolean;
  }) => {
    if (handledResponses.current.has(notificationId)) return;
    handledResponses.current.add(notificationId);
    if (taskId) onOpenTask?.(taskId);
    else if (sessionId) {
      if (permissionId) onOpenSession?.(sessionId, permissionId);
      else onOpenSession?.(sessionId);
    }
    if (!legacy) {
      void api.markNotificationRead(notificationId, csrfToken).catch((error) => onError?.(error));
    }
  }, [api, csrfToken, onError, onOpenSession, onOpenTask]);

  useEffect(() => {
    let active = true;
    const unsubscribe = subscribeToNotificationResponses((target) => {
      if (active) handleNotificationResponse(target);
    });
    void consumeLastNotificationResponse()
      .then((target) => {
        if (active && target) handleNotificationResponse(target);
      })
      .catch((error) => onError?.(error));
    return () => {
      active = false;
      unsubscribe();
    };
  }, [handleNotificationResponse, onError]);

  const enable = useCallback(async () => {
    try {
      setEnabled(await enableNativeNotifications());
      pushRegistrationNextAttemptAt.current = 0;
      await refresh();
    } catch (error) {
      onError?.(error);
    }
  }, [onError, refresh]);

  return { enabled, pendingCount, syncing, enable, refresh };
}
