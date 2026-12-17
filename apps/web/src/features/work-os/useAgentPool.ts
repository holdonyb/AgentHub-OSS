import { useCallback, useEffect, useRef, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import type { AgentAuthorityCeiling, AgentGrantV1, AgentProfileStatus, AgentProfileV1,
  AgentModelPolicyV1, OrchestrationAgentProvider, OrchestrationAgentRole, WorkProjectV2 } from '@agenthub/protocol';
import { apiGet, apiPatch, apiPost } from '../../api';

export interface CreateAgentProfileInput {
  displayName: string;
  ownerType: 'space' | 'user';
  provider: OrchestrationAgentProvider;
  workerIds: string[];
  capabilities: string[];
  allowedRoles: OrchestrationAgentRole[];
  modelPolicy?: AgentModelPolicyV1;
  maxConcurrency: number;
  costPriority: number;
}
export interface CreateAgentGrantInput {
  profileId: string;
  projectId: string;
  allowedRoles: OrchestrationAgentRole[];
  authorityCeiling: AgentAuthorityCeiling;
  expiresAt?: string | null;
}
interface Options { spaceId: string; csrfToken?: string; enabled: boolean; writable?: boolean }
type MutationResult = AgentProfileV1 | AgentGrantV1;
interface PendingMutation {
  key: string;
  url: string;
  method: 'post' | 'patch';
  body: Record<string, unknown>;
  spaceId: string;
  generation: number;
  uncertain?: boolean;
  apply: (result: MutationResult) => void;
}
const options = (spaceId: string, signal?: AbortSignal) => ({ headers: { 'X-AgentHub-Space': spaceId }, signal });
const unique = (values: string[]) => [...new Set(values.map((value) => value.trim()).filter(Boolean))];
const asError = (error: unknown) => error instanceof Error ? error : new Error(String(error));
function mutationId(kind: string) {
  const random = globalThis.crypto.randomUUID?.()
    ?? Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, '0')).join('');
  return `web-agent-pool-${kind}-${random}`;
}

export function useAgentPool({ spaceId, csrfToken, enabled, writable = true }: Options) {
  const [profiles, setProfiles] = useState<AgentProfileV1[]>([]);
  const [projects, setProjects] = useState<WorkProjectV2[]>([]);
  const [grantsByProfile, setGrantsByProfile] = useState<Record<string, AgentGrantV1[]>>({});
  const [loading, setLoading] = useState(Boolean(enabled && spaceId));
  const [error, setError] = useState<Error | null>(null);
  const [activeMutation, setActiveMutation] = useState<string | null>(null);
  const [mutationError, setMutationError] = useState<Error | null>(null);
  const [uncertain, setUncertain] = useState(false);
  const [reload, setReload] = useState(0);
  const lifecycle = useRef(0);
  const scope = useRef({ spaceId, enabled, writable });
  scope.current = { spaceId, enabled, writable };
  const pending = useRef<PendingMutation | null>(null);
  const inFlight = useRef(false);
  const readAccess = useRef(false);

  useEffect(() => {
    ++lifecycle.current;
    pending.current = null;
    inFlight.current = false;
    readAccess.current = false;
    setProfiles([]);
    setProjects([]);
    setGrantsByProfile({});
    setActiveMutation(null);
    setMutationError(null);
    setUncertain(false);
    return () => { ++lifecycle.current; readAccess.current = false; };
  }, [spaceId, enabled]);

  useEffect(() => {
    const controller = new AbortController();
    const generation = lifecycle.current;
    const current = () => !controller.signal.aborted && lifecycle.current === generation && scope.current.spaceId === spaceId;
    setLoading(Boolean(spaceId && enabled));
    setError(null);
    readAccess.current = false;
    if (!spaceId || !enabled) return () => controller.abort();
    const requestOptions = options(spaceId, controller.signal);
    Promise.all([
      apiGet<{ items: AgentProfileV1[] }>('/api/orchestration/v1/agent-profiles', requestOptions),
      apiGet<{ items: WorkProjectV2[] }>('/api/work-graph/v2/projects', requestOptions),
    ]).then(async ([profilePayload, projectPayload]) => {
      if (!current()) return;
      const entries = await Promise.all(profilePayload.items.map(async (profile) => {
        const payload = await apiGet<{ items: AgentGrantV1[] }>(
          `/api/orchestration/v1/agent-profiles/${encodeURIComponent(profile.profile_id)}/grants`, requestOptions,
        );
        return [profile.profile_id, payload.items] as const;
      }));
      if (!current()) return;
      readAccess.current = true;
      setProfiles(profilePayload.items);
      setProjects(projectPayload.items);
      setGrantsByProfile(Object.fromEntries(entries));
    }).catch((caught) => {
      if (!current()) return;
      readAccess.current = false;
      setError(asError(caught));
      if (caught instanceof AgentHubApiError && [401, 403, 404].includes(caught.status)) {
        setProfiles([]);
        setProjects([]);
        setGrantsByProfile({});
      }
    })
      .finally(() => { if (current()) setLoading(false); });
    return () => controller.abort();
  }, [enabled, reload, spaceId]);

  const retry = useCallback(() => setReload((value) => value + 1), []);
  const execute = useCallback(async (request: PendingMutation): Promise<MutationResult> => {
    if (inFlight.current) throw new Error('AGENT_POOL_MUTATION_IN_PROGRESS');
    if (!readAccess.current || !scope.current.enabled || !scope.current.writable || scope.current.spaceId !== request.spaceId
      || lifecycle.current !== request.generation) throw new Error('AGENT_POOL_WRITE_UNAVAILABLE');
    inFlight.current = true;
    setActiveMutation(request.key);
    setMutationError(null);
    const current = () => lifecycle.current === request.generation && scope.current.spaceId === request.spaceId && scope.current.enabled;
    try {
      const send = request.method === 'patch' ? apiPatch : apiPost;
      const result = await send<MutationResult>(request.url, request.body, csrfToken, options(request.spaceId));
      if (current()) {
        request.apply(result);
        pending.current = null;
        setUncertain(false);
      }
      return result;
    } catch (caught) {
      if (current()) {
        const accessDenied = caught instanceof AgentHubApiError && [401, 403, 404].includes(caught.status);
        // A denied replay cannot establish whether an earlier uncertain attempt committed.
        const definitive = caught instanceof AgentHubApiError && caught.status >= 400 && caught.status < 500
          && caught.status !== 408 && !(request.uncertain && accessDenied);
        request.uncertain = !definitive;
        setMutationError(asError(caught));
        setUncertain(!definitive);
        if (accessDenied) {
          readAccess.current = false;
          setError(asError(caught));
          setProfiles([]);
          setProjects([]);
          setGrantsByProfile({});
        }
        if (definitive) {
          pending.current = null;
          if (caught.status === 409) retry();
        }
      }
      throw caught;
    } finally {
      if (current()) { inFlight.current = false; setActiveMutation(null); }
    }
  }, [csrfToken, retry]);

  const mutate = useCallback(<T extends MutationResult>(
    key: string, url: string, method: 'post' | 'patch', body: Record<string, unknown>, apply: (result: T) => void,
  ): Promise<T> => {
    if (pending.current || inFlight.current) return Promise.reject(new Error('AGENT_POOL_MUTATION_PENDING'));
    if (!readAccess.current || !enabled || !writable || !spaceId || !scope.current.enabled || !scope.current.writable
      || scope.current.spaceId !== spaceId) return Promise.reject(new Error('AGENT_POOL_WRITE_UNAVAILABLE'));
    const request: PendingMutation = { key, url, method, body: { ...body, mutation_id: mutationId(key) }, spaceId,
      generation: lifecycle.current, apply: (result) => apply(result as T) };
    pending.current = request;
    return execute(request) as Promise<T>;
  }, [enabled, execute, spaceId, writable]);

  const createProfile = useCallback((input: CreateAgentProfileInput) => mutate<AgentProfileV1>(
    'create', '/api/orchestration/v1/agent-profiles', 'post', {
      expected_version: 0, display_name: input.displayName.trim(), owner_type: input.ownerType,
      provider: input.provider, worker_selector: { worker_ids: unique(input.workerIds) },
      capabilities: unique(input.capabilities), allowed_roles: [...new Set(input.allowedRoles)],
      model_policy: input.modelPolicy ?? { default_model: null, role_models: {}, fallback_models: [] },
      max_concurrency: input.maxConcurrency, cost_priority: input.costPriority, status: 'paused',
    }, (result) => {
      setProfiles((current) => [...current.filter((item) => item.profile_id !== result.profile_id), result]);
      setGrantsByProfile((current) => ({ ...current, [result.profile_id]: [] }));
    },
  ), [mutate]);
  const updateProfile = useCallback((profile: AgentProfileV1, update: { displayName: string; status: AgentProfileStatus; modelPolicy?: AgentModelPolicyV1 }) => mutate<AgentProfileV1>(
    'update', `/api/orchestration/v1/agent-profiles/${encodeURIComponent(profile.profile_id)}`, 'patch',
    { expected_version: profile.version, display_name: update.displayName.trim(), status: update.status,
      ...(update.modelPolicy ? { model_policy: update.modelPolicy } : {}) },
    (result) => setProfiles((current) => current.map((item) => item.profile_id === result.profile_id ? result : item)),
  ), [mutate]);
  const createGrant = useCallback((input: CreateAgentGrantInput) => mutate<AgentGrantV1>(
    'grant', `/api/orchestration/v1/agent-profiles/${encodeURIComponent(input.profileId)}/grants`, 'post', {
      expected_version: 0, project_id: input.projectId, task_head_id: null,
      allowed_roles: [...new Set(input.allowedRoles)], authority_ceiling: input.authorityCeiling, expires_at: input.expiresAt ?? null,
    }, (result) => setGrantsByProfile((current) => ({ ...current,
      [result.profile_id]: [...(current[result.profile_id] ?? []).filter((item) => item.grant_id !== result.grant_id), result],
    })),
  ), [mutate]);
  const revokeGrant = useCallback((grant: AgentGrantV1) => mutate<AgentGrantV1>(
    'revoke', `/api/orchestration/v1/agent-grants/${encodeURIComponent(grant.grant_id)}/revoke`, 'post',
    { expected_version: grant.version }, (result) => setGrantsByProfile((current) => ({ ...current,
      [result.profile_id]: (current[result.profile_id] ?? []).map((item) => item.grant_id === result.grant_id ? result : item),
    })),
  ), [mutate]);
  const reauthorizeGrant = useCallback((grant: AgentGrantV1, input: Pick<CreateAgentGrantInput, 'allowedRoles' | 'authorityCeiling' | 'expiresAt'>) => mutate<AgentGrantV1>(
    'reauthorize', `/api/orchestration/v1/agent-grants/${encodeURIComponent(grant.grant_id)}/reauthorize`, 'post',
    { expected_version: grant.version, allowed_roles: [...new Set(input.allowedRoles)],
      authority_ceiling: input.authorityCeiling, expires_at: input.expiresAt ?? null },
    (result) => setGrantsByProfile((current) => ({ ...current,
      [result.profile_id]: (current[result.profile_id] ?? []).map((item) => item.grant_id === result.grant_id ? result : item),
    })),
  ), [mutate]);
  const retryMutation = useCallback(async () => {
    if (!pending.current) return;
    await execute(pending.current);
  }, [execute]);
  return { profiles, projects, grantsByProfile, loading, error, activeMutation, mutationError, uncertain,
    retry, retryMutation, createProfile, updateProfile, createGrant, revokeGrant, reauthorizeGrant };
}
export type AgentPoolState = ReturnType<typeof useAgentPool>;
