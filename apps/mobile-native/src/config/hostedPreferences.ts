import type { HostedEntryMode } from './hostedDistribution';
import type { SecureKeyValueStore } from './serverConfigRepository';

const HOSTED_RETURNING_KEY = 'agenthub.hosted-returning.v1';
const HOSTED_START_DISMISSED_KEY = 'agenthub.hosted-start-dismissed.v1';

async function hasFlag(storage: SecureKeyValueStore, key: string): Promise<boolean> {
  try {
    return (await storage.getItem(key)) === '1';
  } catch {
    return false;
  }
}

async function setFlag(storage: SecureKeyValueStore, key: string): Promise<void> {
  try {
    await storage.setItem(key, '1');
  } catch {
    return;
  }
}

export async function loadHostedEntryMode(storage: SecureKeyValueStore): Promise<HostedEntryMode> {
  return (await hasFlag(storage, HOSTED_RETURNING_KEY)) ? 'login' : 'register';
}

export function rememberHostedSignIn(storage: SecureKeyValueStore): Promise<void> {
  return setFlag(storage, HOSTED_RETURNING_KEY);
}

export function isHostedStartDismissed(storage: SecureKeyValueStore): Promise<boolean> {
  return hasFlag(storage, HOSTED_START_DISMISSED_KEY);
}

export function dismissHostedStart(storage: SecureKeyValueStore): Promise<void> {
  return setFlag(storage, HOSTED_START_DISMISSED_KEY);
}
