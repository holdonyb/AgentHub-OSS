import { AgentHubApiError } from '@agenthub/client-core';
import {
  beginResourceLoad,
  createResourceState,
  failResourceLoad,
  finishResourceLoad,
} from './asyncResource';

describe('async resource state', () => {
  it('starts in a loading state and becomes ready with data', () => {
    const initial = createResourceState<string[]>();

    expect(initial).toEqual({ data: null, error: null, loading: true, refreshing: false });
    expect(finishResourceLoad(initial, ['first'])).toEqual({
      data: ['first'],
      error: null,
      loading: false,
      refreshing: false,
    });
  });

  it('keeps current data visible during refresh and exposes a retryable error', () => {
    const ready = finishResourceLoad(createResourceState<string[]>(), ['first']);
    const refreshing = beginResourceLoad(ready);

    expect(refreshing).toEqual({
      data: ['first'],
      error: null,
      loading: false,
      refreshing: true,
    });
    expect(failResourceLoad(refreshing, new Error('network unavailable'))).toEqual({
      data: ['first'],
      error: 'network unavailable',
      loading: false,
      refreshing: false,
    });
  });

  it('keeps an existing resource visually idle during a silent refresh', () => {
    const ready = finishResourceLoad(createResourceState<string[]>(), ['first']);

    expect(beginResourceLoad(ready, { silent: true })).toEqual({
      data: ['first'],
      error: null,
      loading: false,
      refreshing: false,
    });
  });

  it('uses a stable fallback for non-Error failures', () => {
    expect(failResourceLoad(createResourceState(), null).error).toBe('请求失败，请稍后重试');
  });

  it.each([401, 403, 404, 410])('removes cached private content after HTTP %i', (status) => {
    const ready = finishResourceLoad(createResourceState<string[]>(), ['private session history']);
    const denied = new AgentHubApiError({ status, message: 'Resource unavailable' });

    expect(failResourceLoad(beginResourceLoad(ready), denied)).toEqual({
      data: null,
      error: 'Resource unavailable',
      loading: false,
      refreshing: false,
    });
  });
});
