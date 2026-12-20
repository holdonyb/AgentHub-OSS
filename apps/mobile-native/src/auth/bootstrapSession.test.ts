import { AgentHubApiError } from '@agenthub/client-core';
import type { MobileApi, NativeAuthPayload } from '../api/mobileApi';
import type { ServerConfig } from '../config/serverConfig';
import { ServerConfigRepository } from '../config/serverConfigRepository';
import { bootstrapSession } from './bootstrapSession';

const config: ServerConfig = {
  serverUrl: 'https://agenthub.example.com',
  allowPrivateHttp: false,
};

const authPayload: NativeAuthPayload = {
  user: { id: 'user-1', email: 'owner@example.com', role: 'owner' },
  csrf_token: 'csrf',
};

function apiWithMe(me: MobileApi['me']): Pick<MobileApi, 'me'> {
  return { me };
}

describe('bootstrapSession', () => {
  it('routes first launch to server setup without creating an API client', async () => {
    const createApi = jest.fn();

    await expect(bootstrapSession({ load: async () => null }, createApi)).resolves.toEqual({
      route: 'server-setup',
      config: null,
      auth: null,
      error: null,
    });
    expect(createApi).not.toHaveBeenCalled();
  });

  it('routes SecureStore failures to setup with a visible error', async () => {
    const createApi = jest.fn();

    await expect(
      bootstrapSession(
        { load: async () => Promise.reject(new Error('Secure storage unavailable')) },
        createApi,
      ),
    ).resolves.toEqual({
      route: 'server-setup',
      config: null,
      auth: null,
      error: 'Secure storage unavailable',
    });
    expect(createApi).not.toHaveBeenCalled();
  });

  it('restores an authenticated cookie session', async () => {
    const createApi = jest.fn(() => apiWithMe(async () => authPayload));

    await expect(bootstrapSession({ load: async () => config }, createApi)).resolves.toEqual({
      route: 'main',
      config,
      auth: authPayload,
      error: null,
    });
  });

  it('routes expired sessions to login without hiding the configured server', async () => {
    const unauthorized = new AgentHubApiError({
      status: 401,
      code: 'AUTH_REQUIRED',
      message: 'Authentication required',
    });
    const createApi = jest.fn(() => apiWithMe(async () => Promise.reject(unauthorized)));

    await expect(bootstrapSession({ load: async () => config }, createApi)).resolves.toEqual({
      route: 'login',
      config,
      auth: null,
      error: null,
    });
  });

  it('keeps connection failures visible on the login route', async () => {
    const createApi = jest.fn(() => apiWithMe(async () => Promise.reject(new Error('Network request failed'))));

    await expect(bootstrapSession({ load: async () => config }, createApi)).resolves.toEqual({
      route: 'login',
      config,
      auth: null,
      error: 'Network request failed',
    });
  });
});

describe('bootstrapSession in a hosted distribution', () => {
  const hostedConfig: ServerConfig = {
    serverUrl: 'https://cloud.agenthub-fixture.dev',
    allowPrivateHttp: false,
    hosted: true,
  };
  const emptyStore = {
    getItem: async () => null,
    setItem: async () => undefined,
    deleteItem: async () => undefined,
  };

  it('takes a fresh install to hosted account entry without the server setup screen', async () => {
    const unauthorized = new AgentHubApiError({
      status: 401,
      code: 'AUTH_REQUIRED',
      message: 'Authentication required',
    });
    const createApi = jest.fn(() => apiWithMe(async () => Promise.reject(unauthorized)));
    const repository = new ServerConfigRepository(emptyStore, 'https://cloud.agenthub-fixture.dev');

    await expect(bootstrapSession(repository, createApi)).resolves.toEqual({
      route: 'login',
      config: hostedConfig,
      auth: null,
      error: null,
    });
    expect(createApi).toHaveBeenCalledWith('https://cloud.agenthub-fixture.dev');
  });

  it('restores a hosted session that is still signed in', async () => {
    const createApi = jest.fn(() => apiWithMe(async () => authPayload));
    const repository = new ServerConfigRepository(emptyStore, 'https://cloud.agenthub-fixture.dev');

    await expect(bootstrapSession(repository, createApi)).resolves.toEqual({
      route: 'main',
      config: hostedConfig,
      auth: authPayload,
      error: null,
    });
  });

  it('still asks for a server when the build embeds no hosted app', async () => {
    const createApi = jest.fn();

    await expect(bootstrapSession(new ServerConfigRepository(emptyStore), createApi)).resolves.toMatchObject({
      route: 'server-setup',
      config: null,
    });
    expect(createApi).not.toHaveBeenCalled();
  });
});
