import type { ExpoConfig } from 'expo/config';
import appJson from './app.json';

type PushBuildEnvironment = Record<string, string | undefined>;

const { resolveHostedAppUrlFromEnv } = require('../../packages/client-core/hosted-app-url.cjs') as {
  resolveHostedAppUrlFromEnv(environment: PushBuildEnvironment): string | null;
};

export function buildAppConfig(environment: PushBuildEnvironment): ExpoConfig {
  const projectId = (
    environment.EXPO_PUBLIC_EAS_PROJECT_ID
    ?? environment.EAS_PROJECT_ID
    ?? ''
  ).trim();
  const googleServicesFile = (environment.GOOGLE_SERVICES_JSON ?? '').trim();
  const hostedAppUrl = resolveHostedAppUrlFromEnv(environment);
  const extra = {
    ...(projectId ? { eas: { projectId } } : {}),
    ...(hostedAppUrl ? { agenthub: { hostedAppUrl } } : {}),
  };
  return {
    ...appJson.expo,
    ...(Object.keys(extra).length > 0 ? { extra } : {}),
    ...(googleServicesFile ? {
      android: {
        ...appJson.expo.android,
        googleServicesFile,
      },
    } : {}),
  } as ExpoConfig;
}

export default (): ExpoConfig => buildAppConfig(process.env);
