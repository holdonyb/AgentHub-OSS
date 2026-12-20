// Validate installed modules in the workspace that actually uses them.
// A clean npm ci can succeed with a stale lock missing transitive packages.
import { createRequire } from 'node:module';

const web = createRequire(new URL('../apps/web/package.json', import.meta.url));
const speech = createRequire(web.resolve('byted-ailab-speech-sdk'));
speech('qs');
const native = createRequire(new URL('../apps/mobile-native/package.json', import.meta.url));
native('expo-notifications/app.plugin.js');
console.log('Web query parsing and Expo notification plugin dependencies loaded.');
