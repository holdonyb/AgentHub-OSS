const fs = require('node:fs/promises');
const path = require('node:path');
const { withDangerousMod } = require('@expo/config-plugins');

const palette = require('../../../packages/design-tokens/palette.json');
const resources = (colors) => Object.freeze(Object.fromEntries(Object.entries(colors).map(([name, value]) => [
  `agenthub_${name.replace(/[A-Z]/g, letter => `_${letter.toLowerCase()}`)}`, value,
])));
const lightColors = resources(palette.light);
const darkColors = resources(palette.dark);

function renderColorsXml(colors) {
  const entries = Object.entries(colors)
    .map(([name, value]) => `  <color name="${name}">${value}</color>`)
    .join('\n');
  return `<resources>\n${entries}\n</resources>\n`;
}

async function writeThemeColors(projectRoot) {
  const resourceRoot = path.join(projectRoot, 'app', 'src', 'main', 'res');
  const lightRoot = path.join(resourceRoot, 'values');
  const darkRoot = path.join(resourceRoot, 'values-night');
  await Promise.all([
    fs.mkdir(lightRoot, { recursive: true }),
    fs.mkdir(darkRoot, { recursive: true }),
  ]);
  await Promise.all([
    fs.writeFile(path.join(lightRoot, 'agenthub_colors.xml'), renderColorsXml(lightColors), 'utf8'),
    fs.writeFile(path.join(darkRoot, 'agenthub_colors.xml'), renderColorsXml(darkColors), 'utf8'),
  ]);
}

function withAgentHubThemeColors(config) {
  return withDangerousMod(config, [
    'android',
    async (nextConfig) => {
      await writeThemeColors(nextConfig.modRequest.platformProjectRoot);
      return nextConfig;
    },
  ]);
}

module.exports = withAgentHubThemeColors;
module.exports.darkColors = darkColors;
module.exports.lightColors = lightColors;
module.exports.renderColorsXml = renderColorsXml;
module.exports.writeThemeColors = writeThemeColors;
