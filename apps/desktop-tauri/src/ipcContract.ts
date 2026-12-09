export const TAURI_DECLARED_COMMANDS = [
  'get_config',
  'save_server_url',
  'clear_server_url',
  'show_main',
  'show_island',
  'open_external_console',
  'ipc_transport_ping',
] as const;

export type TauriDeclaredCommand = (typeof TAURI_DECLARED_COMMANDS)[number];

export const SETUP_ALLOWED_PERMISSION_SLUGS = [
  'allow-get-config',
  'allow-save-server-url',
  'allow-clear-server-url',
  'allow-ipc-transport-ping',
] as const;

export const CONSOLE_ALLOWED_PERMISSION_SLUGS = [
  'allow-show-main',
  'allow-show-island',
  'allow-open-external-console',
  'allow-ipc-transport-ping',
] as const;

export const INVOKE_KEY_TEMPLATE_PLACEHOLDER = '__INVOKE_KEY__';
export const POST_MESSAGE_INVOKE_KEY_FIELD = '__TAURI_INVOKE_KEY__';
export const CUSTOM_PROTOCOL_INVOKE_KEY_HEADER = 'Tauri-Invoke-Key';

export const PINNED_CARGO_LOCK_PACKAGES = {
  tauri: {
    version: '2.13.0',
    checksum: 'ad570590a6620bd7a767910958cdc581308bef2ccae4a2b794f0347aa5169b75',
  },
  'tauri-utils': {
    version: '2.11.0',
    checksum: '4b3bb2217a2c5632f25a375c305f5a1f9b3beaa7b0614a21e79f297b6b3cbc92',
  },
  urlpattern: {
    version: '0.6.0',
    checksum: 'df16f50ef4cc145211879a3867ba757076b25dfee812040dcb0658bd9ae7904b',
  },
  wry: {
    version: '0.58.2',
    checksum: 'a9fadb3ce0a4ec6f7acddf364af8bbf14f5a1e532e5d5eed3b8141cdd3b3a774',
  },
  http: {
    version: '1.3.1',
    checksum: 'f4a85d31aea989eead29a3aaf9e1115a180df8282431156e533de47660892565',
  },
} as const;

export const ELECTRON_BASELINE_PACKAGES = {
  'win-x64': {
    filename: 'AgentHub-1.4.1-x64.exe',
    bytes: 85_605_384,
    sha256: '18f69eda092a62db291cba7ca75e2d12865038ed061d04f7937891a613b31a8d',
    maxTauriBytes: 21_401_346,
  },
  'macos-arm64': {
    filename: 'AgentHub-1.4.1-macos-arm64.dmg',
    bytes: 110_826_581,
    sha256: '4c60ac61c2797c4c8168d542b5d97f570b8513054a2b9d76dec377d3f962b740',
    maxTauriBytes: 27_706_645,
  },
} as const;

export type IpcDecisionLayer =
  | 'handler-admitted'
  | 'framework-acl'
  | 'host-url-guard'
  | 'handler-retired'
  | 'bridge-absent'
  | 'invoke-key-rejected'
  | 'sender-init-guard'
  | 'frame-event-unsubscribed';

export const IPC_AUDIT_RECORD_FIELDS = [
  'reqId',
  'buildMode',
  'transport',
  'senderFrameIdentity',
  'observedReceiverDelivered',
  'observedReceiverUrl',
  'authoritativeDecisionInput',
  'decisionLayer',
  'windowLabel',
  'command',
  'configuredOrigin',
  'outcome',
  'errorString',
  'sideEffectsObserved',
] as const;

export interface IpcAuditRecord {
  reqId: string;
  buildMode: 'release' | 'debug';
  transport: 'postMessage' | 'custom-protocol';
  senderFrameIdentity: string;
  observedReceiverDelivered: boolean;
  observedReceiverUrl: string | null;
  authoritativeDecisionInput: string;
  decisionLayer: IpcDecisionLayer;
  windowLabel: string;
  command: string;
  configuredOrigin: string | null;
  outcome: 'ok' | 'rejected';
  errorString: string | null;
  sideEffectsObserved: number;
}

export function isCompleteIpcAuditRecord(value: unknown): value is IpcAuditRecord {
  if (!value || typeof value !== 'object') return false;
  const record = value as Record<string, unknown>;
  for (const field of IPC_AUDIT_RECORD_FIELDS) {
    if (!(field in record)) return false;
  }
  return (
    typeof record.reqId === 'string' &&
    record.reqId.length > 0 &&
    (record.buildMode === 'release' || record.buildMode === 'debug') &&
    (record.transport === 'postMessage' || record.transport === 'custom-protocol') &&
    typeof record.senderFrameIdentity === 'string' &&
    typeof record.observedReceiverDelivered === 'boolean' &&
    (record.observedReceiverUrl === null || typeof record.observedReceiverUrl === 'string') &&
    typeof record.authoritativeDecisionInput === 'string' &&
    typeof record.decisionLayer === 'string' &&
    typeof record.windowLabel === 'string' &&
    typeof record.command === 'string' &&
    (record.configuredOrigin === null || typeof record.configuredOrigin === 'string') &&
    (record.outcome === 'ok' || record.outcome === 'rejected') &&
    (record.errorString === null || typeof record.errorString === 'string') &&
    typeof record.sideEffectsObserved === 'number' &&
    Number.isInteger(record.sideEffectsObserved) &&
    record.sideEffectsObserved >= 0
  );
}

export function expectedReleaseAclError(command: string): string {
  return `Command ${command} not allowed by ACL`;
}

export function quantileR7(samples: readonly number[], q: number): number {
  if (samples.length === 0) throw new Error('quantileR7 requires at least one sample');
  if (q < 0 || q > 1) throw new Error(`Invalid quantile q=${q}`);
  const sorted = [...samples].sort((a, b) => a - b);
  if (sorted.length === 1) return sorted[0]!;
  const index = q * (sorted.length - 1);
  const lower = Math.floor(index);
  const upper = Math.ceil(index);
  const weight = index - lower;
  return sorted[lower]! * (1 - weight) + sorted[upper]! * weight;
}

export function quantileNearestRank(samples: readonly number[], q: number): number {
  if (samples.length === 0) throw new Error('quantileNearestRank requires at least one sample');
  const sorted = [...samples].sort((a, b) => a - b);
  if (q <= 0) return sorted[0]!;
  const rank = Math.ceil(q * sorted.length) - 1;
  return sorted[Math.min(sorted.length - 1, Math.max(0, rank))]!;
}

export function summarizeDistribution(samples: readonly number[]) {
  if (samples.length === 0) throw new Error('summarizeDistribution requires non-empty samples');
  const sorted = [...samples].sort((a, b) => a - b);
  return {
    count: samples.length,
    samples: [...samples],
    sortedSamples: sorted,
    min: sorted[0]!,
    max: sorted[sorted.length - 1]!,
    r7: {
      p50: Number(quantileR7(sorted, 0.5).toFixed(3)),
      p95: Number(quantileR7(sorted, 0.95).toFixed(3)),
    },
    nearestRank: {
      p50: Number(quantileNearestRank(sorted, 0.5).toFixed(3)),
      p95: Number(quantileNearestRank(sorted, 0.95).toFixed(3)),
    },
  };
}
