import { memo, useMemo } from 'react';
import { StyleSheet, Text, View } from 'react-native';
import { ProtectedTextLeaf, type ProtectedSurfaceId } from '../storage/readonlySessionCache';
import { createThemedStyles } from '../ui/theme';
import { parseMarkdownBlocks, type MarkdownSpan } from './richMarkdownPresentation';

interface RichMarkdownProps {
  value: string;
  onLinkPress?(url: string): void;
  protectedSurfaceId?: ProtectedSurfaceId | string;
  protectedLeafPrefix?: string;
}

function InlineMarkdown({
  spans,
  onLinkPress,
  protectedSurfaceId,
  leafPrefix,
}: {
  spans: MarkdownSpan[];
  onLinkPress?: (url: string) => void;
  protectedSurfaceId?: ProtectedSurfaceId | string;
  leafPrefix: string;
}) {
  const styles = useStyles();
  if (spans.length === 0) {
    return null;
  }
  return (
    <Text selectable style={styles.body}>
      {spans.map((span, index) => {
        const key = `${span.kind}-${index}-${span.text}`;
        const spanLeafKey = `${leafPrefix}:s${index}`;
        if (span.kind === 'strong') {
          return protectedSurfaceId ? (
            <ProtectedTextLeaf
              key={key}
              leafKey={spanLeafKey}
              style={styles.strong}
              surfaceId={protectedSurfaceId}
              value={span.text}
            />
          ) : (
            <Text key={key} style={styles.strong}>
              {span.text}
            </Text>
          );
        }
        if (span.kind === 'code') {
          return protectedSurfaceId ? (
            <ProtectedTextLeaf
              key={key}
              leafKey={spanLeafKey}
              style={styles.code}
              surfaceId={protectedSurfaceId}
              value={span.text}
            />
          ) : (
            <Text key={key} style={styles.code}>
              {span.text}
            </Text>
          );
        }
        if (span.kind === 'link') {
          return protectedSurfaceId ? (
            <ProtectedTextLeaf
              accessibilityLabel={`链接 ${span.text}`}
              accessibilityRole="link"
              key={key}
              leafKey={spanLeafKey}
              onPress={() => onLinkPress?.(span.url)}
              style={styles.link}
              surfaceId={protectedSurfaceId}
              value={span.text}
            />
          ) : (
            <Text
              accessibilityLabel={`链接 ${span.text}`}
              accessibilityRole="link"
              key={key}
              onPress={() => onLinkPress?.(span.url)}
              style={styles.link}
            >
              {span.text}
            </Text>
          );
        }
        return protectedSurfaceId ? (
          <ProtectedTextLeaf
            key={key}
            leafKey={spanLeafKey}
            surfaceId={protectedSurfaceId}
            value={span.text}
          />
        ) : (
          <Text key={key}>{span.text}</Text>
        );
      })}
    </Text>
  );
}

export const RichMarkdown = memo(function RichMarkdown({
  value,
  onLinkPress,
  protectedSurfaceId,
  protectedLeafPrefix = 'md',
}: RichMarkdownProps) {
  const styles = useStyles();
  const blocks = useMemo(() => parseMarkdownBlocks(value), [value]);
  return (
    <View accessibilityLabel="Markdown 内容" style={styles.container}>
      {blocks.map((block, index) => {
        const key = `${block.kind}-${index}`;
        const blockPrefix = `${protectedLeafPrefix}:b${index}`;
        if (block.kind === 'heading') {
          const headingStyle =
            block.level === 1
              ? styles.headingOne
              : block.level === 2
                ? styles.headingTwo
                : styles.headingThree;
          return protectedSurfaceId ? (
            <ProtectedTextLeaf
              key={key}
              leafKey={`${blockPrefix}:h`}
              selectable
              style={[styles.heading, headingStyle]}
              surfaceId={protectedSurfaceId}
              value={block.text}
            />
          ) : (
            <Text key={key} selectable style={[styles.heading, headingStyle]}>
              {block.text}
            </Text>
          );
        }
        if (block.kind === 'code_block') {
          return (
            <View key={key} style={styles.codeBlock}>
              {block.language ? (
                protectedSurfaceId ? (
                  <ProtectedTextLeaf
                    leafKey={`${blockPrefix}:lang`}
                    style={styles.codeLanguage}
                    surfaceId={protectedSurfaceId}
                    value={block.language}
                  />
                ) : (
                  <Text style={styles.codeLanguage}>{block.language}</Text>
                )
              ) : null}
              {protectedSurfaceId ? (
                <ProtectedTextLeaf
                  leafKey={`${blockPrefix}:code`}
                  selectable
                  style={styles.codeBlockText}
                  surfaceId={protectedSurfaceId}
                  value={block.text}
                />
              ) : (
                <Text selectable style={styles.codeBlockText}>
                  {block.text}
                </Text>
              )}
            </View>
          );
        }
        if (block.kind === 'unordered_list' || block.kind === 'ordered_list') {
          return (
            <View key={key} style={styles.list}>
              {block.items.map((item, itemIndex) => {
                const markerText =
                  block.kind === 'ordered_list' ? `${itemIndex + 1}.` : '•';
                return (
                  <View key={`${key}-${itemIndex}`} style={styles.listRow}>
                    {protectedSurfaceId ? (
                      <ProtectedTextLeaf
                        leafKey={`${blockPrefix}:li${itemIndex}:m`}
                        style={styles.listMarker}
                        surfaceId={protectedSurfaceId}
                        value={markerText}
                      />
                    ) : (
                      <Text style={styles.listMarker}>{markerText}</Text>
                    )}
                    <View style={styles.listContent}>
                      <InlineMarkdown
                        leafPrefix={`${blockPrefix}:li${itemIndex}`}
                        onLinkPress={onLinkPress}
                        protectedSurfaceId={protectedSurfaceId}
                        spans={item}
                      />
                    </View>
                  </View>
                );
              })}
            </View>
          );
        }
        return (
          <InlineMarkdown
            key={key}
            leafPrefix={blockPrefix}
            onLinkPress={onLinkPress}
            protectedSurfaceId={protectedSurfaceId}
            spans={block.spans}
          />
        );
      })}
    </View>
  );
});

const useStyles = createThemedStyles((colors) =>
  StyleSheet.create({
    container: { gap: 10 },
    body: { color: colors.text, fontSize: 15, lineHeight: 24 },
    strong: { fontWeight: '600' },
    code: {
      backgroundColor: colors.surfaceMuted,
      borderColor: colors.border,
      borderRadius: 4,
      borderWidth: 1,
      fontFamily: 'monospace',
      paddingHorizontal: 4,
    },
    link: { color: colors.accent, textDecorationLine: 'underline' },
    heading: { color: colors.text, fontWeight: '600' },
    headingOne: { fontSize: 23, lineHeight: 30 },
    headingTwo: { fontSize: 19, lineHeight: 26 },
    headingThree: { fontSize: 16, lineHeight: 23 },
    list: { gap: 7 },
    listRow: { alignItems: 'flex-start', flexDirection: 'row', gap: 8 },
    listMarker: { color: colors.accent, fontSize: 16, lineHeight: 24, width: 16 },
    listContent: { flex: 1 },
    codeBlock: {
      backgroundColor: colors.surfaceMuted,
      borderColor: colors.border,
      borderRadius: 8,
      borderWidth: 1,
      gap: 6,
      padding: 10,
    },
    codeLanguage: {
      color: colors.muted,
      fontFamily: 'monospace',
      fontSize: 11,
      fontWeight: '700',
      textTransform: 'uppercase',
    },
    codeBlockText: {
      color: colors.text,
      fontFamily: 'monospace',
      fontSize: 13,
      lineHeight: 20,
    },
  }),
);
