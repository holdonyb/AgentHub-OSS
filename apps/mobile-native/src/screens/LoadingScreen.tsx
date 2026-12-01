import { ActivityIndicator, StyleSheet, Text, View } from 'react-native';
import { createThemedStyles, useThemeColors } from '../ui/theme';

export function LoadingScreen() {
  const styles = useStyles();
  const colors = useThemeColors();
  return (
    <View style={styles.screen}>
      <ActivityIndicator color={colors.accent} size="large" />
      <Text style={styles.text}>正在连接 AgentHub</Text>
    </View>
  );
}

const useStyles = createThemedStyles((colors) => StyleSheet.create({
  screen: {
    alignItems: 'center',
    backgroundColor: colors.canvas,
    flex: 1,
    gap: 14,
    justifyContent: 'center',
  },
  text: {
    color: colors.muted,
    fontSize: 15,
  },
}));
