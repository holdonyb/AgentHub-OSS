import { readFileSync } from 'node:fs';
import { expect, it } from 'vitest';

const palette = JSON.parse(readFileSync('../../packages/design-tokens/palette.json', 'utf8'));
const tokens = readFileSync('src/tokens.css', 'utf8').toLowerCase();
function luminance(hex: string) {
  const values = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255).map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4);
  return values[0] * .2126 + values[1] * .7152 + values[2] * .0722;
}
function contrast(a: string, b: string) {
  const [low, high] = [luminance(a), luminance(b)].sort((x, y) => x - y);
  return (high + .05) / (low + .05);
}
for (const theme of ['light', 'dark']) {
  it(`${theme}: text, muted text, actions and semantic states meet 4.5:1 contrast`, () => {
    const p = palette[theme];
    for (const foreground of ['text', 'muted', 'accent']) {
      for (const surface of ['canvas', 'surface', 'surfaceMuted']) expect(contrast(p[foreground], p[surface]), `${foreground} on ${surface}`).toBeGreaterThanOrEqual(4.5);
    }
    expect(contrast(p.onAccent, p.accent)).toBeGreaterThanOrEqual(4.5);
    for (const state of ['danger', 'success', 'warning', 'approval']) expect(contrast(p[state], p[`${state}Soft`]), state).toBeGreaterThanOrEqual(4.5);
  });
  it(`${theme}: web and native share the same palette`, () => {
    for (const value of Object.values(palette[theme]) as string[]) expect(tokens).toContain(value.toLowerCase());
  });
}
