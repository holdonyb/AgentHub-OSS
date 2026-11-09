import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
const { darkColors, lightColors, renderColorsXml } = require('../plugins/withAgentHubThemeColors.cjs');

const palette = require('../../../packages/design-tokens/palette.json');
test('exports every shared semantic color into both Android resource themes', () => {
  for (const [theme, resources] of [['light', lightColors], ['dark', darkColors]]) {
    for (const [key, value] of Object.entries(palette[theme])) {
      const resource = `agenthub_${key.replace(/[A-Z]/g, letter => `_${letter.toLowerCase()}`)}`;
      assert.equal(resources[resource], value);
      assert.ok(renderColorsXml(resources).includes(`<color name="${resource}">${value}</color>`));
    }
  }
});
