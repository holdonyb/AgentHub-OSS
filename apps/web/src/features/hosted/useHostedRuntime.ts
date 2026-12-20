import { useCallback, useEffect, useRef, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import {
  cloudPhase,
  fetchCloudRuntime,
  fetchHostedUsage,
  stopCloudRuntime,
  type CloudRuntimeSnapshot,
  type HostedUsage,
} from './hostedApi';

export interface HostedRuntime {
  snapshot: CloudRuntimeSnapshot | null;
  usage: HostedUsage | null;
  /** The machine state has been read at least once for this member and space. */
  loaded: boolean;
  /** The latest read failed; the values shown are the last confirmed ones. */
  stale: boolean;
  stopping: boolean;
  stopFailed: boolean;
  refresh: () => Promise<void>;
  stop: () => Promise<boolean>;
}

interface HostedRuntimeOptions {
  enabled: boolean;
  usageEnabled: boolean;
  spaceId: string;
  csrfToken: string;
  /** The status is on screen, so it is kept reasonably fresh. */
  visible: boolean;
  /** A task is waiting on this machine, so the status matters even off screen. */
  urgent?: boolean;
}

const STEADY_INTERVAL_MS = 20000;
const WARMING_INTERVAL_MS = 4000;
const CLOUD_OFF: CloudRuntimeSnapshot = { enabled: false, lease: null };

const endpointMissing = (error: unknown) => error instanceof AgentHubApiError && [404, 405, 501].includes(error.status);
const unchanged = <T,>(current: T, next: T) => JSON.stringify(current) === JSON.stringify(next);

/**
 * Reads the member's cloud machine and usage. Every request here is a read:
 * viewing a page never creates, starts or wakes a machine.
 */
export function useHostedRuntime({ enabled, usageEnabled, spaceId, csrfToken, visible, urgent = false }: HostedRuntimeOptions): HostedRuntime {
  const [snapshot, setSnapshot] = useState<CloudRuntimeSnapshot | null>(null);
  const [usage, setUsage] = useState<HostedUsage | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [stale, setStale] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [stopFailed, setStopFailed] = useState(false);
  const options = useRef({ enabled, usageEnabled, spaceId, csrfToken });
  options.current = { enabled, usageEnabled, spaceId, csrfToken };
  const scope = useRef({ generation: 0, request: 0, cloudMissing: false, usageMissing: false });
  const mounted = useRef(true);
  const stopInFlight = useRef(false);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const refresh = useCallback(async (): Promise<void> => {
    const current = options.current;
    if (!current.enabled) return;
    const state = scope.current;
    const generation = state.generation;
    const request = ++state.request;
    const [cloud, quota] = await Promise.allSettled([
      state.cloudMissing ? Promise.resolve(CLOUD_OFF) : fetchCloudRuntime(current.spaceId),
      current.usageEnabled && !state.usageMissing ? fetchHostedUsage(current.spaceId) : Promise.resolve(null),
    ]);
    // The newest read for the current member and space wins.
    if (!mounted.current || state.generation !== generation || state.request !== request) return;
    let failed = false;
    if (cloud.status === 'fulfilled') {
      const next = cloud.value;
      setSnapshot((previous) => (unchanged(previous, next) ? previous : next));
      setLoaded(true);
    } else if (endpointMissing(cloud.reason)) {
      state.cloudMissing = true;
      setSnapshot(CLOUD_OFF);
      setLoaded(true);
    } else {
      failed = true;
    }
    if (quota.status === 'fulfilled') {
      const next = quota.value;
      setUsage((previous) => (unchanged(previous, next) ? previous : next));
    } else if (endpointMissing(quota.reason)) {
      state.usageMissing = true;
      setUsage(null);
    } else {
      failed = true;
    }
    setStale(failed);
  }, []);

  useEffect(() => {
    const state = scope.current;
    state.generation += 1;
    state.cloudMissing = false;
    state.usageMissing = false;
    setSnapshot(null);
    setUsage(null);
    setLoaded(false);
    setStale(false);
    setStopFailed(false);
    if (enabled) void refresh();
  }, [enabled, spaceId, refresh]);

  const previousUsageEnabled = useRef(usageEnabled);
  useEffect(() => {
    if (previousUsageEnabled.current === usageEnabled) return;
    previousUsageEnabled.current = usageEnabled;
    if (enabled) void refresh();
  }, [enabled, usageEnabled, refresh]);

  // Refresh more often during transitions without polling a hidden tab.
  const interval = !enabled || !(visible || urgent)
    ? 0
    : ['starting', 'stopping', 'reclaiming'].includes(cloudPhase(snapshot)) ? WARMING_INTERVAL_MS : STEADY_INTERVAL_MS;
  useEffect(() => {
    if (!interval) return undefined;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const schedule = () => {
      timer = setTimeout(async () => {
        if (document.visibilityState !== 'hidden') await refresh();
        if (!stopped) schedule();
      }, interval);
    };
    const onVisibility = () => {
      if (document.visibilityState === 'visible') void refresh();
    };
    document.addEventListener('visibilitychange', onVisibility);
    schedule();
    return () => {
      stopped = true;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [interval, spaceId, refresh]);

  const stop = useCallback(async (): Promise<boolean> => {
    const current = options.current;
    if (!current.enabled || stopInFlight.current) return false;
    stopInFlight.current = true;
    setStopping(true);
    setStopFailed(false);
    const state = scope.current;
    const generation = state.generation;
    let stopped = false;
    try {
      const lease = await stopCloudRuntime(current.spaceId, current.csrfToken);
      stopped = true;
      if (mounted.current && state.generation === generation && lease) {
        // Supersede any read that started before the machine was stopped.
        state.request += 1;
        setSnapshot((previous) => (previous ? { ...previous, lease } : previous));
      }
    } catch {
      if (mounted.current && state.generation === generation) setStopFailed(true);
    } finally {
      stopInFlight.current = false;
      if (mounted.current) setStopping(false);
    }
    await refresh();
    return stopped;
  }, [refresh]);

  return { snapshot, usage, loaded, stale, stopping, stopFailed, refresh, stop };
}
