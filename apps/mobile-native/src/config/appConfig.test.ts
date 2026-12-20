import appConfig from '../../app.json';
import packageConfig from '../../package.json';
import { buildAppConfig } from '../../app.config';

const { readFileSync } = jest.requireActual('fs') as {
  readFileSync(path: string, encoding: string): string;
};

const javaKeywords = new Set([
  'abstract', 'assert', 'boolean', 'break', 'byte', 'case', 'catch', 'char', 'class',
  'const', 'continue', 'default', 'do', 'double', 'else', 'enum', 'extends', 'final',
  'finally', 'float', 'for', 'goto', 'if', 'implements', 'import', 'instanceof', 'int',
  'interface', 'long', 'native', 'new', 'package', 'private', 'protected', 'public',
  'return', 'short', 'static', 'strictfp', 'super', 'switch', 'synchronized', 'this',
  'throw', 'throws', 'transient', 'try', 'void', 'volatile', 'while',
]);

describe('Expo native identifiers', () => {
  it('uses a Java-safe Android package that matches the iOS bundle identifier', () => {
    const androidPackage = appConfig.expo.android.package;
    expect(androidPackage).toBe(appConfig.expo.ios.bundleIdentifier);
    expect(androidPackage.split('.').some((part) => javaKeywords.has(part))).toBe(false);
  });

  it('allows the saved appearance preference to switch native system chrome', () => {
    expect(appConfig.expo.userInterfaceStyle).toBe('automatic');
  });

  it('keeps release metadata inside the Expo configuration object', () => {
    expect(appConfig).not.toHaveProperty('version');
    expect(appConfig.expo.version).toBe(packageConfig.version);
  });

  it('limits the iOS insecure transport exception to Tailscale DNS', () => {
    const ats = appConfig.expo.ios.infoPlist.NSAppTransportSecurity;
    expect(ats.NSAllowsLocalNetworking).toBe(true);
    expect(ats.NSExceptionDomains).toEqual({
      'ts.net': {
        NSIncludesSubdomains: true,
        NSExceptionAllowsInsecureHTTPLoads: true,
      },
    });
  });

  it('pins Android network security trust anchors to system CAs while keeping opt-in private/Tailscale HTTP support and omitting unused browsable custom scheme', () => {
    const buildProps = (appConfig.expo.plugins as unknown[]).find(
      (entry) => Array.isArray(entry) && entry[0] === 'expo-build-properties',
    ) as [string, { android?: { usesCleartextTraffic?: boolean } }] | undefined;
    expect(buildProps?.[1]?.android?.usesCleartextTraffic).toBe(true);
    expect(appConfig.expo.plugins).toContain('./plugins/withAgentHubAndroidSecurity.cjs');

    const { NETWORK_SECURITY_CONFIG_XML, stripUnusedCustomSchemeIntentFilters } = require(
      '../../plugins/withAgentHubAndroidSecurity.cjs',
    ) as {
      NETWORK_SECURITY_CONFIG_XML: string;
      stripUnusedCustomSchemeIntentFilters(manifest: Record<string, unknown>): {
        manifest: {
          application: Array<{
            $?: Record<string, string>;
            activity?: Array<{ 'intent-filter'?: Array<{ data?: Array<{ $?: Record<string, string> }> }> }>;
          }>;
        };
      };
    };

    const patched = stripUnusedCustomSchemeIntentFilters({
      manifest: {
        application: [
          {
            $: {},
            activity: [
              {
                'intent-filter': [
                  { data: [{ $: { 'android:scheme': 'agenthub-native' } }] },
                  { data: [{ $: { 'android:scheme': 'https' } }] },
                ],
              },
            ],
          },
        ],
      },
    });
    expect(patched.manifest.application[0]?.$?.['android:networkSecurityConfig']).toBe(
      '@xml/network_security_config',
    );
    expect(patched.manifest.application[0]?.activity?.[0]?.['intent-filter']).toEqual([
      { data: [{ $: { 'android:scheme': 'https' } }] },
    ]);
    expect(NETWORK_SECURITY_CONFIG_XML).toContain('<certificates src="system" />');
  });
});

describe('Expo push configuration', () => {
  it('injects the self-host operator EAS project id without hardcoding one', () => {
    const configured = buildAppConfig({ EXPO_PUBLIC_EAS_PROJECT_ID: 'self-host-project' });

    expect(configured.extra).toEqual({ eas: { projectId: 'self-host-project' } });
    expect(appConfig.expo).not.toHaveProperty('extra.eas.projectId');
  });

  it('leaves push transport disabled when no EAS project id is configured', () => {
    expect(buildAppConfig({}).extra).toBeUndefined();
  });

  it('injects the Android Firebase registration file only when configured', () => {
    const configured = buildAppConfig({
      EXPO_PUBLIC_EAS_PROJECT_ID: 'self-host-project',
      GOOGLE_SERVICES_JSON: '/runner/google-services.json',
    });

    expect(configured.android?.googleServicesFile).toBe('/runner/google-services.json');
    expect(buildAppConfig({}).android?.googleServicesFile).toBeUndefined();
  });

  it('embeds a trusted hosted app URL at release time next to the push project id', () => {
    const configured = buildAppConfig({
      EXPO_PUBLIC_EAS_PROJECT_ID: 'self-host-project',
      AGENTHUB_HOSTED_APP_URL: ' https://Cloud.AgentHub-Fixture.dev/ ',
    });

    expect(configured.extra).toEqual({
      eas: { projectId: 'self-host-project' },
      agenthub: { hostedAppUrl: 'https://cloud.agenthub-fixture.dev' },
    });
    expect(buildAppConfig({ AGENTHUB_HOSTED_APP_URL: 'https://cloud.agenthub-fixture.dev' }).extra).toEqual({
      agenthub: { hostedAppUrl: 'https://cloud.agenthub-fixture.dev' },
    });
  });

  it('ships no hosted default and fails the build on an untrusted hosted app URL', () => {
    expect(buildAppConfig({ AGENTHUB_HOSTED_APP_URL: '  ' }).extra).toBeUndefined();
    expect(JSON.stringify(appConfig)).not.toContain('hostedAppUrl');
    for (const value of [
      'http://cloud.agenthub-fixture.dev',
      'https://agenthub.example.com',
      'https://cloud.agenthub-fixture.dev/console',
      'https://cloud.agenthub-fixture.dev?token=secret',
      'https://127.0.0.1',
    ]) {
      expect(() => buildAppConfig({ AGENTHUB_HOSTED_APP_URL: value })).toThrow(/AGENTHUB_HOSTED_APP_URL/);
    }
  });

  it('passes the repository EAS project id into Android and release builds', () => {
    const workflowRoot = `${process.cwd().replace(/\\/g, '/')}/../../.github/workflows`;
    for (const workflow of ['android-apk.yml', 'release.yml']) {
      const source = readFileSync(`${workflowRoot}/${workflow}`, 'utf8');
      expect(source).toContain('EXPO_PUBLIC_EAS_PROJECT_ID: ${{ vars.EXPO_PUBLIC_EAS_PROJECT_ID }}');
      expect(source).toContain('AGENTHUB_ANDROID_GOOGLE_SERVICES_JSON_BASE64');
      expect(source).toContain('GOOGLE_SERVICES_JSON=$RUNNER_TEMP/google-services.json');
    }
  });
});
