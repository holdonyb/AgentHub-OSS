export interface ReadingContext {
  source_type: 'session_message' | 'workspace_file' | 'pasted';
  source_id?: string;
  session_id?: string;
  title: string;
  content?: string;
  selection?: string;
  anchor?: string;
  version?: string;
}

export interface AssistantDispatch {
  receipt?: import('./JobProgress').CommandReceipt;
  job_id: string;
  session_id: string;
  session_title: string;
  status: string;
  result: string | null;
}

export interface AssistantTurn {
  turn_id: string;
  request_key: string;
  status: 'processing' | 'completed' | 'failed' | 'cancelled';
  context_available?: boolean;
  text: string;
  answer: string;
  error: string | null;
  reading: ReadingContext | null;
  target_session_id: string | null;
  created_at: string;
  dispatches: AssistantDispatch[];
  inference?: { source: AssistantRuntime & { cloud_runtime?: { profile?: string; backend?: string } | null }; billing_source: string; cost: number | null; receipt: import('./JobProgress').CommandReceipt } | null;
  api_progress?: { stage: string; round: number; model: string; billing_source: string; cost: number | null; received_at: string; updated_at: string } | null;
  work_items?: AssistantWorkItem[];
}

export interface AssistantWorkScope { project_ids: string[]; authority: 'read_workspace' | 'write_workspace'; objective_id?: string; mandate_id?: string; file_read_only?: boolean }
export interface AssistantWorkItem {
  task_head_id: string; project_id: string; title: string; run_id: string;
  execution_state: string; review_state: string; attention_state: string; control_state: string | null;
  steps: { step_id: string; title: string; status: string; session_id: string | null; receipt: import('./JobProgress').CommandReceipt | null }[];
}

export interface AssistantRuntime { worker_id: string; backend: string; model?: string }
export interface AssistantRuntimeOption extends AssistantRuntime {
  worker_name: string;
  status: string;
  supported: boolean;
  billing_source?: string;
  cloud_runtime?: { lease_id?: string; profile?: string; lifecycle_state: string; idle_deadline?: string | null; retention_deadline?: string | null; last_error?: string | null };
}

export interface AssistantCompanion {
  companion_id: string; name: string; instructions: string; memory: string; project_ids: string[];
  runtime: AssistantRuntime | null; version: number; unavailable_project_count?: number;
}

export interface AssistantThread {
  thread_id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface AssistantDetail extends AssistantThread {
  companion?: AssistantCompanion | null;
  turns: AssistantTurn[];
  provider_ready: boolean;
}

export interface AssistantTurnInput {
  request_key: string;
  text: string;
  reading?: ReadingContext;
  target_session_id?: string;
  allow_dispatch: boolean;
  runtime?: AssistantRuntime;
  cloud_runtime?: { profile?: string; backend?: string };
  work?: AssistantWorkScope;
}

const PREFIX = 'agenthub.assistant.v1:';
export const assistantStorageKey = (userId: string, spaceId: string) => `${PREFIX}${encodeURIComponent(userId)}:${encodeURIComponent(spaceId)}`;
export function clearAssistantRecovery(userId: string) {
  const prefix = `${PREFIX}${encodeURIComponent(userId)}:`;
  try {
    for (let index = sessionStorage.length - 1; index >= 0; index--) {
      const key = sessionStorage.key(index);
      if (key?.startsWith(prefix)) sessionStorage.removeItem(key);
    }
  } catch { /* A live conversation also works when browser storage is disabled. */ }
}

export function assistantRequestKey() {
  return `assistant-${crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, '0')).join('')}`;
}
