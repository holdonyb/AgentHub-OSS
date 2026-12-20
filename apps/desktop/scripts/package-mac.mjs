import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describeHostedDistribution, syncHostedDistribution } from './hosted-distribution.mjs';
import { hasNotarizationCredentials, macBuilderArgs } from './package-mac-config.mjs';
import { assertDesktopPackagingNodeVersion, resolveElectronBuilderCli } from './package-runtime.mjs';

if (process.platform !== 'darwin') {
  throw new Error('macOS desktop packages must be built on a macOS host');
}

assertDesktopPackagingNodeVersion();
const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
console.log(describeHostedDistribution(syncHostedDistribution({ desktopRoot, env: process.env })));
const cli = resolveElectronBuilderCli();
const signed = Boolean(process.env.CSC_LINK || process.env.CSC_NAME);
const notarized = signed && hasNotarizationCredentials(process.env);
const result = spawnSync(process.execPath, [cli, ...macBuilderArgs({ signed, notarized })], {
  env: process.env,
  stdio: 'inherit',
});

if (result.error) throw result.error;
process.exit(result.status ?? 1);
