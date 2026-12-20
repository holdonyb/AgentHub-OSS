import {
  dismissHostedStart,
  isHostedStartDismissed,
  loadHostedEntryMode,
  rememberHostedSignIn,
} from './hostedPreferences';
import type { SecureKeyValueStore } from './serverConfigRepository';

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

const failingStore: SecureKeyValueStore = {
  getItem: async () => Promise.reject(new Error('Secure storage unavailable')),
  setItem: async () => Promise.reject(new Error('Secure storage unavailable')),
  deleteItem: async () => undefined,
};

describe('hosted device preferences', () => {
  it('opens registration on a new device and sign-in once an account was used here', async () => {
    const storage = new MemorySecureStore();

    await expect(loadHostedEntryMode(storage)).resolves.toBe('register');
    await rememberHostedSignIn(storage);
    await expect(loadHostedEntryMode(storage)).resolves.toBe('login');
  });

  it('remembers that the first-work card was dismissed', async () => {
    const storage = new MemorySecureStore();

    await expect(isHostedStartDismissed(storage)).resolves.toBe(false);
    await dismissHostedStart(storage);
    await expect(isHostedStartDismissed(storage)).resolves.toBe(true);
  });

  it('stores only non-sensitive markers', async () => {
    const storage = new MemorySecureStore();
    await rememberHostedSignIn(storage);
    await dismissHostedStart(storage);

    expect([...storage.values.entries()]).toEqual([
      ['agenthub.hosted-returning.v1', '1'],
      ['agenthub.hosted-start-dismissed.v1', '1'],
    ]);
  });

  it('degrades to the first-use defaults when secure storage is unavailable', async () => {
    await expect(loadHostedEntryMode(failingStore)).resolves.toBe('register');
    await expect(isHostedStartDismissed(failingStore)).resolves.toBe(false);
    await expect(rememberHostedSignIn(failingStore)).resolves.toBeUndefined();
    await expect(dismissHostedStart(failingStore)).resolves.toBeUndefined();
  });
});
