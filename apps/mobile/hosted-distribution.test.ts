import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import capacitorConfig from './capacitor.config.json';
import { applyHostedAppUrl, describeHostedBuild, HOSTED_APP_URL_ENV } from './scripts/hosted-app-url.mjs';

function source(relativePath: string): string {
  return readFileSync(new URL(relativePath, import.meta.url), 'utf-8');
}

const javaRoot = 'android/app/src/main/java/xin/ifix/agenthub';
const buildGradle = source('android/app/build.gradle');
const buildScript = source('scripts/build-apk.mjs');
const serverConfig = source(`${javaRoot}/AgentHubServerConfig.java`);
const hostedUrl = source(`${javaRoot}/AgentHubHostedUrl.java`);
const mainActivity = source(`${javaRoot}/MainActivity.java`);
const setupActivity = source(`${javaRoot}/ServerSetupActivity.java`);
const notificationService = source(`${javaRoot}/AgentHubNotificationService.java`);
const strings = source('android/app/src/main/res/values/strings.xml');
const manifest = source('android/app/src/main/AndroidManifest.xml');

describe('Capacitor hosted distribution build input', () => {
  it('uses the common build environment name and ships nothing when it is unset', () => {
    const env: Record<string, string | undefined> = { OTHER: 'kept' };

    expect(HOSTED_APP_URL_ENV).toBe('AGENTHUB_HOSTED_APP_URL');
    expect(applyHostedAppUrl(env)).toBeNull();
    expect(env).toEqual({ OTHER: 'kept' });

    const blank: Record<string, string | undefined> = { AGENTHUB_HOSTED_APP_URL: '   ' };
    expect(applyHostedAppUrl(blank)).toBeNull();
    expect('AGENTHUB_HOSTED_APP_URL' in blank).toBe(false);
    expect(describeHostedBuild(null)).toContain('first launch asks for a server URL');
  });

  it('hands Gradle only the canonical origin', () => {
    const env: Record<string, string | undefined> = { AGENTHUB_HOSTED_APP_URL: ' https://Cloud.AgentHub-Fixture.dev/ ' };

    expect(applyHostedAppUrl(env)).toBe('https://cloud.agenthub-fixture.dev');
    expect(env.AGENTHUB_HOSTED_APP_URL).toBe('https://cloud.agenthub-fixture.dev');
    expect(describeHostedBuild('https://cloud.agenthub-fixture.dev')).toContain('https://cloud.agenthub-fixture.dev');
  });

  it.each([
    'http://cloud.agenthub-fixture.dev',
    'https://agenthub.example.com',
    'https://cloud.agenthub-fixture.dev/console',
    'https://cloud.agenthub-fixture.dev?token=secret',
    'https://user:secret@cloud.agenthub-fixture.dev',
    'https://192.168.1.8',
    'https://agenthub.local',
  ])('stops the build instead of embedding %j', (value) => {
    expect(() => applyHostedAppUrl({ AGENTHUB_HOSTED_APP_URL: value })).toThrow(/AGENTHUB_HOSTED_APP_URL/);
  });

  it('validates before Gradle starts and exits cleanly on an untrusted value', () => {
    expect(buildScript).toContain("import { applyHostedAppUrl, describeHostedBuild } from './hosted-app-url.mjs';");
    expect(buildScript.indexOf('applyHostedAppUrl(buildEnv)')).toBeGreaterThan(0);
    expect(buildScript.indexOf('applyHostedAppUrl(buildEnv)')).toBeLessThan(buildScript.indexOf('spawnSync(gradlewPath'));
    expect(buildScript).toContain('process.exit(1);');
  });

  it('re-checks the origin inside Gradle and embeds it as a generated resource', () => {
    expect(buildGradle).toContain('System.getenv("AGENTHUB_HOSTED_APP_URL")');
    expect(buildGradle).toContain('throw new GradleException("AGENTHUB_HOSTED_APP_URL must be a canonical public https:// origin');
    expect(buildGradle).toContain('example|invalid|test|localhost|local|internal');
    expect(buildGradle).toContain('resValue "string", "agenthub_hosted_app_url", agentHubHostedAppUrl');
    expect(buildGradle).toContain('resValues true');
    expect(strings).not.toContain('agenthub_hosted_app_url');
    expect(buildGradle).toContain(
      'def agentHubHostedAppUrl = (System.getenv("AGENTHUB_HOSTED_APP_URL") ?: "").trim()',
    );
    expect(buildGradle.match(/agentHubHostedAppUrl\s*=(?!=)/g)).toHaveLength(1);
  });

  it('keeps the wrapper free of a bundled server address', () => {
    expect(capacitorConfig).not.toHaveProperty('server');
    for (const java of [serverConfig, hostedUrl, mainActivity, notificationService]) {
      expect(java).not.toMatch(/https:\/\/[a-z0-9-]+\.[a-z0-9.-]+/i);
    }
    expect(setupActivity.match(/https:\/\/[a-z0-9.-]+/gi)).toEqual([
      'https://agenthub.example.com',
      'https://agenthub.example.com',
      'https://agenthub.tailnet-name.ts.net',
    ]);
  });
});

describe('Capacitor hosted distribution runtime', () => {
  it('validates the embedded origin again on the device with the shared rules', () => {
    expect(serverConfig).toContain('AgentHubHostedUrl.normalize(context.getString(R.string.agenthub_hosted_app_url))');
    expect(hostedUrl).toContain('raw.regionMatches(true, 0, "https://", 0, 8)');
    expect(hostedUrl).toContain('{ "example.com", "example.net", "example.org" }');
    expect(hostedUrl).toContain('{ "example", "invalid", "test", "localhost", "local", "internal" }');
    expect(hostedUrl).not.toContain('import android.');
  });

  it('prefers a server the user saved and falls back to the hosted console only when none exists', () => {
    expect(serverConfig).toContain('String stored = loadStoredServerUrl(context);');
    expect(serverConfig).toContain('return stored != null ? stored : hostedAppUrl(context);');
    expect(notificationService).toContain('AgentHubServerConfig.loadServerUrl(this)');
    expect(mainActivity).toContain('if (AgentHubServerConfig.loadServerUrl(this) == null) {');
  });

  it('opens hosted registration once, after the console really loaded, and keeps the self-hosted load path', () => {
    expect(hostedUrl).toContain('static final String ENTRY_MODE_REGISTER = "register";');
    expect(hostedUrl).toContain('return hostedUrl + "/?mode=" + mode;');
    expect(serverConfig).toContain('if (prefs.getBoolean(PREF_HOSTED_ENTRY_SEEN, false)) return null;');
    expect(mainActivity).toContain('String hostedEntryUrl = AgentHubServerConfig.hostedEntryUrl(this, configuredUrl);');
    expect(mainActivity).toContain('bridge.getWebView().loadUrl(hostedEntryUrl);');
    expect(mainActivity).toContain('bridge.getWebView().loadUrl(configuredUrl)');
    expect(mainActivity).toContain('if (!mainFrameFailed) activity.onConsolePageLoaded(view, url);');
    expect(mainActivity).toContain('if (request != null && request.isForMainFrame()) mainFrameFailed = true;');
    expect(mainActivity).toContain('AgentHubServerConfig.markHostedEntrySeen(this);');
  });

  it('reloads the console when the server choice changes and drops the previous history', () => {
    expect(mainActivity).toContain('public void onResume() {');
    expect(mainActivity).toContain('reloadIfServerChanged();');
    expect(mainActivity).toContain('if (configuredUrl.equals(loadedServerUrl)) return;');
    expect(mainActivity).toContain('view.clearHistory();');
  });

  it('offers retry and server settings when the console cannot be reached', () => {
    expect(mainActivity).toContain('public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error)');
    expect(mainActivity).toContain('if (request == null || !request.isForMainFrame()) return;');
    expect(mainActivity).toContain('.setPositiveButton("重试"');
    expect(mainActivity).toContain('.setNeutralButton("服务器设置"');
    expect(mainActivity).toContain('new android.app.AlertDialog.Builder(this)');
  });

  it('lets the user choose between the hosted console and a self-hosted server without exporting setup', () => {
    expect(setupActivity).toContain('boolean hostedAvailable = AgentHubServerConfig.hostedAppUrl(this) != null;');
    expect(setupActivity).toContain('hostedButton.setText("使用 AgentHub 云端");');
    expect(setupActivity).toContain('AgentHubServerConfig.clearServerUrl(this);');
    expect(setupActivity).toContain('String existing = AgentHubServerConfig.loadStoredServerUrl(this);');
    expect(setupActivity).toContain('"先连接到你的 AgentHub"');
    expect(manifest).toMatch(/android:name="\.ServerSetupActivity"\s+android:exported="false"/);
    expect(serverConfig).not.toContain('invalid-server-url');
  });

  it('tells the console which distribution it runs in only on the trusted origin', () => {
    expect(mainActivity).toMatch(
      /public String distributionMode\(\) \{\s+if \(!activity\.isCurrentWebViewOnConfiguredOrigin\(\)\) return "";/,
    );
    expect(mainActivity).toContain('? "hosted" : "self-hosted";');
    expect(mainActivity).toMatch(
      /public boolean openServerSetup\(\) \{\s+if \(!activity\.isCurrentWebViewOnConfiguredOrigin\(\)\) return false;/,
    );
  });
});
