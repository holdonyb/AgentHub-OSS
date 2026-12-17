import type { ProviderSnapshot } from '@agenthub/protocol';

export const NON_BACKEND_CAPABILITY_KEYS = new Set([
  'psmux',
  'tmux',
  'file_transfer_v2',
  'workspace_snapshot_v1',
  'assistant_inference_v1',
  'assistant_inference_only_v1',
  'work_execution_workspace_controls_v1',
  'work_execution_cancellation_v1',
  'work_execution_verification_v1',
  'work_execution_project_tests_v1',
  'work_execution_lease_watchdog_v1',
  'work_execution_preparation_v1',
  'work_execution_process_containment_v1',
  'remote_assist_v1',
  'remote_desktop_v1',
  'remote_uac_bridge_v1',
  'runtime_events_v1',
]);

export const CANONICAL_BACKEND_ORDER = [
  'codex',
  'claude',
  'agy',
  'dsh',
  'grok',
  'gemini',
  'kimi',
  'opencode',
  'zai',
  'qcode',
  'qwen',
  'pi',
  'workbuddy',
  'codebuddy',
] as const;

export const CLASSIC_DEFAULT_BACKENDS = ['codex', 'claude', 'kimi', 'opencode'] as const;

const CANONICAL_BACKEND_LABELS: Record<string, string> = {
  codex: 'Codex',
  claude: 'Claude',
  kimi: 'Kimi',
  opencode: 'OpenCode',
  agy: 'Antigravity',
  dsh: 'DSH',
  grok: 'Grok',
  gemini: 'Gemini',
  qwen: 'Qwen Code',
  pi: 'Pi',
  workbuddy: 'WorkBuddy',
  codebuddy: 'CodeBuddy',
  zai: 'Z.AI',
  qcode: 'QCode',
  cursor: 'Cursor',
  copilot: 'Copilot',
  goose: 'Goose',
  aider: 'Aider',
  droid: 'Droid',
  crush: 'Crush',
  hermes: 'Hermes',
  mcode: 'MCode',
  omp: 'OMP',
  open: 'Open',
};

const CANONICAL_ORDER_INDEX = new Map<string, number>(
  CANONICAL_BACKEND_ORDER.map((id, index) => [id, index]),
);

export function normalizeBackendId(value: string | null | undefined): string {
  return (value ?? '').trim().toLowerCase();
}

export function isBackendCapabilityKey(value: string | null | undefined): boolean {
  const normalized = normalizeBackendId(value);
  if (!normalized) return false;
  return !NON_BACKEND_CAPABILITY_KEYS.has(normalized);
}

export function filterBackendKeys(values: readonly string[] | null | undefined): string[] {
  if (!values) return [];
  const seen = new Set<string>();
  const result: string[] = [];
  for (const raw of values) {
    const normalized = normalizeBackendId(raw);
    if (!normalized || NON_BACKEND_CAPABILITY_KEYS.has(normalized) || seen.has(normalized)) continue;
    seen.add(normalized);
    result.push(normalized);
  }
  return result;
}

export function sortBackendIds(values: Iterable<string>): string[] {
  const unique = filterBackendKeys(Array.from(values));
  return unique.sort((left, right) => {
    const leftBase = left.split(':', 1)[0] ?? left;
    const rightBase = right.split(':', 1)[0] ?? right;
    const leftExact = CANONICAL_ORDER_INDEX.get(left);
    const rightExact = CANONICAL_ORDER_INDEX.get(right);
    if (leftExact !== undefined && rightExact !== undefined) return leftExact - rightExact;
    if (leftExact !== undefined) return -1;
    if (rightExact !== undefined) return 1;
    const leftBaseRank = CANONICAL_ORDER_INDEX.get(leftBase);
    const rightBaseRank = CANONICAL_ORDER_INDEX.get(rightBase);
    if (leftBaseRank !== undefined && rightBaseRank !== undefined && leftBaseRank !== rightBaseRank) {
      return leftBaseRank - rightBaseRank;
    }
    if (leftBaseRank !== undefined && rightBaseRank === undefined) return -1;
    if (leftBaseRank === undefined && rightBaseRank !== undefined) return 1;
    return left.localeCompare(right);
  });
}

export function backendLabel(
  value: string,
  providers?: ReadonlyArray<Pick<ProviderSnapshot, 'backend' | 'features'>>,
): string {
  const raw = (value ?? '').trim();
  if (!raw) return '';
  const normalized = raw.toLowerCase();
  if (providers && providers.length > 0) {
    const snapshot = providers.find((item) => normalizeBackendId(item.backend) === normalized);
    const displayName = snapshot?.features?.display_name;
    if (typeof displayName === 'string' && displayName.trim()) {
      return displayName.trim();
    }
  }
  if (CANONICAL_BACKEND_LABELS[normalized]) {
    return CANONICAL_BACKEND_LABELS[normalized];
  }
  const colonIndex = raw.indexOf(':');
  if (colonIndex > 0 && colonIndex < raw.length - 1) {
    const baseRaw = raw.slice(0, colonIndex).trim();
    const profileRaw = raw.slice(colonIndex + 1).trim();
    const baseNorm = baseRaw.toLowerCase();
    const profileNorm = profileRaw.toLowerCase();
    const baseFormatted =
      CANONICAL_BACKEND_LABELS[baseNorm] ??
      (baseNorm ? `${baseNorm.charAt(0).toUpperCase()}${baseNorm.slice(1)}` : baseRaw);
    const profileFormatted = CANONICAL_BACKEND_LABELS[profileNorm] ?? profileRaw;
    return `${baseFormatted} · ${profileFormatted}`;
  }
  return raw;
}
