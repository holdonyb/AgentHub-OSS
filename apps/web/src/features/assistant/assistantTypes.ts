export interface ReadingContext {
  source_type: 'session_message' | 'workspace_file' | 'pasted';
  source_id?: string;
  session_id?: string;
  title: string;
  content: string;
  selection?: string;
  anchor?: string;
  version?: string;
}

export interface AssistantDispatch {
  job_id: string;
  session_id: string;
  session_title: string;
  status: string;
  result: string | null;
}

export interface AssistantTurn {
  turn_id: string;
  request_key: string;
  status: 'processing' | 'completed' | 'failed';
  context_available?: boolean;
  text: string;
  answer: string;
  error: string | null;
  reading: ReadingContext | null;
  target_session_id: string | null;
  created_at: string;
  dispatches: AssistantDispatch[];
}

export interface AssistantThread {
  thread_id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface AssistantDetail extends AssistantThread {
  turns: AssistantTurn[];
  provider_ready: boolean;
}

export interface AssistantTurnInput {
  request_key: string;
  text: string;
  reading?: ReadingContext;
  target_session_id?: string;
  allow_dispatch: boolean;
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
