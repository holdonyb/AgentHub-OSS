import { mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';

const { HOSTED_APP_URL_ENV, resolveHostedAppUrlFromEnv } = createRequire(import.meta.url)(
  '../../../packages/client-core/hosted-app-url.cjs',
);

export { HOSTED_APP_URL_ENV };
export const HOSTED_DISTRIBUTION_FILENAME = 'hosted-distribution.json';

export function hostedDistributionPath(desktopRoot) {
  return path.join(desktopRoot, 'dist', HOSTED_DISTRIBUTION_FILENAME);
}

export function syncHostedDistribution({ desktopRoot, env = process.env }) {
  const hostedAppUrl = resolveHostedAppUrlFromEnv(env);
  const filePath = hostedDistributionPath(desktopRoot);
  if (!hostedAppUrl) {
    rmSync(filePath, { force: true });
    return null;
  }
  mkdirSync(path.dirname(filePath), { recursive: true });
  writeFileSync(filePath, `${JSON.stringify({ hostedAppUrl }, null, 2)}\n`, 'utf8');
  return hostedAppUrl;
}

export function describeHostedDistribution(hostedAppUrl) {
  return hostedAppUrl
    ? `Embedding hosted console ${hostedAppUrl} (${HOSTED_APP_URL_ENV})`
    : `No hosted console embedded (${HOSTED_APP_URL_ENV} is unset); first launch asks for a self-hosted server`;
}
