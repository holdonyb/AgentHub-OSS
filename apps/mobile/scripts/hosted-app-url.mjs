import { createRequire } from 'node:module';

const { HOSTED_APP_URL_ENV, resolveHostedAppUrlFromEnv } = createRequire(import.meta.url)(
  '../../../packages/client-core/hosted-app-url.cjs',
);

export { HOSTED_APP_URL_ENV };

export function applyHostedAppUrl(env = process.env) {
  const hostedAppUrl = resolveHostedAppUrlFromEnv(env);
  if (hostedAppUrl) {
    env[HOSTED_APP_URL_ENV] = hostedAppUrl;
  } else {
    delete env[HOSTED_APP_URL_ENV];
  }
  return hostedAppUrl;
}

export function describeHostedBuild(hostedAppUrl) {
  return hostedAppUrl
    ? `Embedding hosted console ${hostedAppUrl} (${HOSTED_APP_URL_ENV}).`
    : `No hosted console embedded (${HOSTED_APP_URL_ENV} is unset); first launch asks for a server URL.`;
}
