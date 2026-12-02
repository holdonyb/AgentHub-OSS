const fs = require('node:fs/promises');
const path = require('node:path');
const { withAndroidManifest, withDangerousMod } = require('@expo/config-plugins');

const NETWORK_SECURITY_CONFIG_XML = `<?xml version="1.0" encoding="utf-8"?>
<network-security-config>
    <base-config cleartextTrafficPermitted="true">
        <trust-anchors>
            <certificates src="system" />
        </trust-anchors>
    </base-config>
</network-security-config>
`;

async function writeNetworkSecurityConfig(platformProjectRoot) {
  const xmlDir = path.join(platformProjectRoot, 'app', 'src', 'main', 'res', 'xml');
  await fs.mkdir(xmlDir, { recursive: true });
  await fs.writeFile(path.join(xmlDir, 'network_security_config.xml'), NETWORK_SECURITY_CONFIG_XML, 'utf8');
}

function stripUnusedCustomSchemeIntentFilters(androidManifest) {
  const app = androidManifest?.manifest?.application?.[0];
  if (!app) return androidManifest;
  app.$ = app.$ || {};
  app.$['android:networkSecurityConfig'] = '@xml/network_security_config';
  if (Array.isArray(app.activity)) {
    for (const activity of app.activity) {
      if (!Array.isArray(activity['intent-filter'])) continue;
      activity['intent-filter'] = activity['intent-filter'].filter((filter) => {
        const dataItems = Array.isArray(filter.data) ? filter.data : [];
        return !dataItems.some((item) => item?.$?.['android:scheme'] === 'agenthub-native');
      });
    }
  }
  return androidManifest;
}

function withAgentHubAndroidSecurity(config) {
  const withXml = withDangerousMod(config, [
    'android',
    async (nextConfig) => {
      await writeNetworkSecurityConfig(nextConfig.modRequest.platformProjectRoot);
      return nextConfig;
    },
  ]);
  return withAndroidManifest(withXml, (nextConfig) => {
    nextConfig.modResults = stripUnusedCustomSchemeIntentFilters(nextConfig.modResults);
    return nextConfig;
  });
}

module.exports = withAgentHubAndroidSecurity;
module.exports.NETWORK_SECURITY_CONFIG_XML = NETWORK_SECURITY_CONFIG_XML;
module.exports.stripUnusedCustomSchemeIntentFilters = stripUnusedCustomSchemeIntentFilters;
