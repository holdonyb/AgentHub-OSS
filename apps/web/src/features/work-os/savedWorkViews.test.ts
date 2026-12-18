import { beforeEach, describe, expect, it } from 'vitest';

import {
  createSavedWorkViewId,
  readSavedWorkViews,
  writeSavedWorkViews,
} from './savedWorkViews';

describe('saved work views', () => {
  beforeEach(() => localStorage.clear());

  it('keeps saved filters isolated by user and space and ignores malformed entries', () => {
    writeSavedWorkViews('space-a', [{
      id: 'view-a', name: 'Needs review', lens: 'needs_review', query: 'release', state: 'review', projectId: 'project-a',
    }], 'user-a');
    writeSavedWorkViews('space-a', [{
      id: 'view-b', name: 'My work', lens: 'my_work', query: '', state: 'all', projectId: '',
    }], 'user-b');
    localStorage.setItem('agenthub.work-os.views.v1:user-a:space-a', JSON.stringify([
      { id: 'valid', name: '  Valid  ', lens: 'team_queue', query: '  bug ', state: 'failed', projectId: '' },
      { id: 'bad-state', name: 'Bad', lens: 'team_queue', query: '', state: 'unknown', projectId: '' },
      { id: 'bad-shape', name: 'Bad' },
    ]));

    expect(readSavedWorkViews('space-a', 'user-a')).toEqual([{
      id: 'valid', name: 'Valid', lens: 'team_queue', query: 'bug', state: 'failed', projectId: '',
    }]);
    expect(readSavedWorkViews('space-a', 'user-b')[0].name).toBe('My work');
    expect(readSavedWorkViews('space-b', 'user-a')).toEqual([]);
  });

  it('generates a non-empty identifier for a new view', () => {
    expect(createSavedWorkViewId()).toEqual(expect.any(String));
    expect(createSavedWorkViewId()).not.toBe('');
  });
});
