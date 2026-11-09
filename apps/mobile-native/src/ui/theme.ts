import { useColorScheme } from 'react-native';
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
