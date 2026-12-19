import type { WorkInboxLens, WorkInboxStateFilter } from '@agenthub/protocol';

export interface SavedWorkView {
  id: string;
  name: string;
  lens: WorkInboxLens;
  query: string;
  state: WorkInboxStateFilter;
  projectId: string;
}

const STORAGE_PREFIX = 'agenthub.work-os.views.v1:';
const MAX_VIEWS = 12;
const MAX_NAME_LENGTH = 80;
const MAX_QUERY_LENGTH = 160;
const lenses = new Set<WorkInboxLens>(['my_work', 'needs_attention', 'needs_review', 'team_queue']);
const states = new Set<WorkInboxStateFilter>([
  'all', 'not_started', 'queued', 'running', 'blocked', 'succeeded', 'failed',
  'cancelled', 'review', 'accepted', 'changes_requested', 'rejected', 'attention',
]);

function storageKey(spaceId: string, userId: string) {
  return `${STORAGE_PREFIX}${encodeURIComponent(userId || 'anonymous')}:${encodeURIComponent(spaceId)}`;
}

function validView(value: unknown): value is SavedWorkView {
  if (!value || typeof value !== 'object') return false;
  const view = value as Partial<SavedWorkView>;
  return typeof view.id === 'string' && view.id.length > 0 && view.id.length <= 80
    && typeof view.name === 'string' && view.name.trim().length > 0 && view.name.length <= MAX_NAME_LENGTH
    && typeof view.query === 'string' && view.query.length <= MAX_QUERY_LENGTH
    && typeof view.projectId === 'string' && view.projectId.length <= 64
    && typeof view.lens === 'string' && lenses.has(view.lens)
    && typeof view.state === 'string' && states.has(view.state);
}

export function readSavedWorkViews(spaceId: string, userId = 'anonymous'): SavedWorkView[] {
  if (!spaceId || typeof window === 'undefined') return [];
  try {
    const raw = window.localStorage.getItem(storageKey(spaceId, userId));
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(validView).slice(0, MAX_VIEWS).map((view) => ({
      ...view,
      name: view.name.trim(),
      query: view.query.trim(),
    }));
  } catch {
    return [];
  }
}

export function writeSavedWorkViews(spaceId: string, views: SavedWorkView[], userId = 'anonymous') {
  if (!spaceId || typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(storageKey(spaceId, userId), JSON.stringify(views.slice(0, MAX_VIEWS)));
  } catch {
    // Local view persistence is optional. The queue remains usable when storage is blocked.
  }
}

export function createSavedWorkViewId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  return `view-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export const savedWorkViewLimits = {
  maxViews: MAX_VIEWS,
  maxNameLength: MAX_NAME_LENGTH,
  maxQueryLength: MAX_QUERY_LENGTH,
};
