import { useState } from 'react';
import * as ReactNative from 'react-native';
import { StyleSheet, TextInput, View } from 'react-native';
import { createThemedStyles, palette, useThemeColors } from './theme';

const { act, create } = jest.requireActual('react-test-renderer');
(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const useStyles = createThemedStyles((colors) => StyleSheet.create({
  page: { backgroundColor: colors.canvas },
  input: { color: colors.text, borderColor: colors.border },
}));

function DraftScreen() {
  const styles = useStyles();
  const colors = useThemeColors();
  const [draft, setDraft] = useState('');
  return <View testID="page" style={styles.page}>
    <TextInput testID="draft" style={styles.input} placeholderTextColor={colors.muted} value={draft} onChangeText={setDraft} />
  </View>;
}

it('recolors mounted native surfaces and text in both directions without losing a draft', async () => {
  const scheme = jest.spyOn(ReactNative, 'useColorScheme').mockReturnValue('light');
  let renderer: ReturnType<typeof create>;
  try {
    await act(async () => { renderer = create(<DraftScreen />); });
    await act(async () => { renderer.root.findByProps({ testID: 'draft' }).props.onChangeText('Keep my reply'); });
    for (const mode of ['dark', 'light'] as const) {
      scheme.mockReturnValue(mode);
      await act(async () => { renderer.update(<DraftScreen />); });
      const input = renderer.root.findByProps({ testID: 'draft' });
      expect(input.props.value).toBe('Keep my reply');
      expect(StyleSheet.flatten(input.props.style).color).toBe(palette[mode].text);
      expect(input.props.placeholderTextColor).toBe(palette[mode].muted);
      expect(StyleSheet.flatten(renderer.root.findByProps({ testID: 'page' }).props.style).backgroundColor).toBe(palette[mode].canvas);
    }
  } finally {
    await act(async () => { renderer?.unmount(); });
    scheme.mockRestore();
  }
});
