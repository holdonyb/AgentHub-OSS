import { ServerConfigRepository, type SecureKeyValueStore } from './serverConfigRepository';

class MemorySecureStore implements SecureKeyValueStore {
  values = new Map<string, string>();

  async getItem(key: string) {
    return this.values.get(key) ?? null;
  }

  async setItem(key: string, value: string) {
    this.values.set(key, value);
  }

  async deleteItem(key: string) {
    this.values.delete(key);
  }
}

describe('ServerConfigRepository', () => {
  it('persists and restores a validated server configuration', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage);

    await repository.save({
      serverUrl: 'http://100.64.12.34:43073',
      allowPrivateHttp: true,
    });

    await expect(repository.load()).resolves.toEqual({
      serverUrl: 'http://100.64.12.34:43073',
      allowPrivateHttp: true,
    });
  });

  it('rejects invalid configuration before writing SecureStore', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage);

    await expect(
      repository.save({ serverUrl: 'http://agenthub.example.com', allowPrivateHttp: true }),
    ).rejects.toThrow('private_http_only');
    expect(storage.values.size).toBe(0);
  });

  it('ignores corrupt or obsolete SecureStore values', async () => {
    const storage = new MemorySecureStore();
    storage.values.set('agenthub.server-config.v1', '{bad json');
    const repository = new ServerConfigRepository(storage);

    await expect(repository.load()).resolves.toBeNull();
    expect(storage.values.has('agenthub.server-config.v1')).toBe(false);
  });

  it('clears the persisted configuration', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage);
    await repository.save({ serverUrl: 'https://agenthub.example.com', allowPrivateHttp: false });

    await repository.clear();

    await expect(repository.load()).resolves.toBeNull();
  });
});

describe('ServerConfigRepository in a hosted distribution', () => {
  const hostedAppUrl = 'https://cloud.agenthub-fixture.dev';

  it('uses the embedded hosted app on a fresh install without writing anything', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage, hostedAppUrl);

    await expect(repository.load()).resolves.toEqual({
      serverUrl: hostedAppUrl,
      allowPrivateHttp: false,
      hosted: true,
    });
    expect(storage.values.size).toBe(0);
  });

  it('keeps a self-hosted server the user already saved', async () => {
    const storage = new MemorySecureStore();
    await new ServerConfigRepository(storage).save({
      serverUrl: 'http://100.64.12.34:43073',
      allowPrivateHttp: true,
    });

    await expect(new ServerConfigRepository(storage, hostedAppUrl).load()).resolves.toEqual({
      serverUrl: 'http://100.64.12.34:43073',
      allowPrivateHttp: true,
    });
  });

  it('returns to the hosted app after the saved server is cleared or found corrupt', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage, hostedAppUrl);
    await repository.save({ serverUrl: 'https://agenthub.example.com', allowPrivateHttp: false });
    await expect(repository.load()).resolves.toEqual({
      serverUrl: 'https://agenthub.example.com',
      allowPrivateHttp: false,
    });

    await repository.clear();
    await expect(repository.load()).resolves.toMatchObject({ serverUrl: hostedAppUrl, hosted: true });

    storage.values.set('agenthub.server-config.v1', '{bad json');
    await expect(repository.load()).resolves.toMatchObject({ serverUrl: hostedAppUrl, hosted: true });
    expect(storage.values.has('agenthub.server-config.v1')).toBe(false);
  });

  it('recognizes the hosted app when it was saved explicitly and never persists the marker', async () => {
    const storage = new MemorySecureStore();
    const repository = new ServerConfigRepository(storage, hostedAppUrl);

    await expect(
      repository.save({ serverUrl: `${hostedAppUrl}/`, allowPrivateHttp: false, hosted: false }),
    ).resolves.toEqual({ serverUrl: hostedAppUrl, allowPrivateHttp: false, hosted: true });
    expect(JSON.parse(storage.values.get('agenthub.server-config.v1') ?? '{}')).toEqual({
      serverUrl: hostedAppUrl,
      allowPrivateHttp: false,
    });
  });
});
