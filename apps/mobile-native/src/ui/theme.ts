import { StyleSheet, useColorScheme } from 'react-native';
import palette from '../../../../packages/design-tokens/palette.json';

export { palette };
export type ThemeColors = typeof palette.light;

export function useThemeColors(): ThemeColors {
  return useColorScheme() === 'dark' ? palette.dark : palette.light;
}

// Explicit color values invalidate cached native text and view styles on an
// appearance change. PlatformColor alone can leave mounted Android views stale.
export function createThemedStyles<T>(create: (colors: ThemeColors) => T) {
  const light = create(palette.light);
  const dark = create(palette.dark);
  return function useThemedStyles(): T {
    return useColorScheme() === 'dark' ? dark : light;
  };
}

export const radii = { control: 10, card: 14, sheet: 22 } as const;
export const spacing = { xs: 4, sm: 8, md: 12, lg: 16, xl: 24 } as const;
export const hairline = StyleSheet.hairlineWidth;
export const hitSlop = { top: 8, bottom: 8, left: 8, right: 8 } as const;
export const typography = {
  title: { fontSize: 17, fontWeight: '600' as const, lineHeight: 24 },
  cardTitle: { fontSize: 15, fontWeight: '600' as const, lineHeight: 22 },
  body: { fontSize: 14, fontWeight: '400' as const, lineHeight: 21 },
  meta: { fontSize: 12, fontWeight: '400' as const, lineHeight: 17 },
  pill: { fontSize: 12, fontWeight: '500' as const, lineHeight: 16 },
} as const;
