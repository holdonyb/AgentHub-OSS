import { AgentHubApiError } from '@agenthub/client-core';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ActivityIndicator, Alert, AppState, KeyboardAvoidingView, Platform, Pressable,
  ScrollView, StyleSheet, Text, TextInput, View,
} from 'react-native';
import type { NativeCloudApi, NativeCloudRuntime, NativeCloudThread, NativeCloudThreadSummary, NativeCloudUsage } from '../api/mobileApi';
import { createThemedStyles, useThemeColors } from '../ui/theme';

type Submission = { threadId: string; text: string; key: string };
type Props = {
  api: NativeCloudApi;
  csrfToken: string;
  onRequestError(error: unknown): void;
  onClose(): void;
};

const machineLabels: Record<string, string> = {
  requested: '等待分配', provisioning: '正在准备执行机', starting: '正在唤醒',
  ready: '执行机在线', idle: '空闲，稍后自动停机', stopping: '正在停机', stopped: '已停机，发送后唤醒',
  deleting: '正在回收', deleted: '已回收，发送后重新分配', failed: '启动失败，可重试',
};

function issue(error: unknown) {
  if (!(error instanceof AgentHubApiError)) return '暂时无法连接，请检查网络后重试。';
  if (error.code === 'HOSTED_TURN_LIMIT_REACHED') return '本期云端额度已用完，恢复后可继续发送。';
  if (error.code === 'HOSTED_MACHINE_LIMIT_REACHED') return '云端执行机已满，请稍后再试。';
  if (error.code === 'ASSISTANT_BUSY') return '这段对话还有任务在处理，请先刷新进度。';
  if (error.status === 429) return '请求较多，请稍后重试。';
  if (error.status === 503) return '云端暂时不可用，请稍后重试。';
  if (error.status === 404 || error.status === 403) return '当前账号无法访问这段对话。';
  return error.message || '操作未完成，请稍后再试。';
}

function Action({ label, primary, disabled, onPress }: {
  label: string; primary?: boolean; disabled?: boolean; onPress(): void;
}) {
  const styles = useStyles();
  return (
    <Pressable accessibilityRole="button" accessibilityLabel={label} accessibilityState={{ disabled: Boolean(disabled) }}
      disabled={disabled} onPress={onPress}
      style={({ pressed }) => [styles.action, primary && styles.primary, (pressed || disabled) && styles.dim]}>
      <Text style={primary ? styles.primaryText : styles.link}>{label}</Text>
    </Pressable>
  );
}

export function HostedWorkScreen({ api, csrfToken, onRequestError, onClose }: Props) {
  const styles = useStyles();
  const colors = useThemeColors();
  const [threads, setThreads] = useState<NativeCloudThreadSummary[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<NativeCloudThread | null>(null);
  const [runtime, setRuntime] = useState<NativeCloudRuntime | null>(null);
  const [usage, setUsage] = useState<NativeCloudUsage | null>(null);
  const [draft, setDraft] = useState('');
  const [issueText, setIssue] = useState('');
  const [readError, setReadError] = useState('');
  const [reading, setReading] = useState(false);
  const [writing, setWriting] = useState(false);
  const [history, setHistory] = useState(false);
  const [foreground, setForeground] = useState(AppState.currentState !== 'background');
  const [refresh, setRefresh] = useState(0);
  const mounted = useRef(true);
  const lock = useRef(false);
  const activeRead = useRef<AbortController | null>(null);
  const pending = useRef<Submission | null>(null);
  const onError = useRef(onRequestError);
  onError.current = onRequestError;
  const scroll = useRef<ScrollView>(null);
  const last = detail?.turns[detail.turns.length - 1];
  const recentId = threads[0]?.thread_id;
  const working = detail?.turns.some((turn) => turn.status === 'processing') ?? false;
  const phase = runtime?.lease?.lifecycle_state;
  const canStop = !working && (phase === 'ready' || phase === 'idle');
  const restricted = Boolean(!foreground || (selected && !detail));
  const label = runtime == null ? '正在查询执行机' : !runtime.enabled ? '云端执行已暂停'
    : phase ? machineLabels[phase] ?? '正在更新状态' : '发送首项任务时启动';
  const reload = useCallback(() => setRefresh((n) => n + 1), []);

  useEffect(() => {
    mounted.current = true;
    const listener = AppState.addEventListener('change', (state) => {
      if (state !== 'active') {
        activeRead.current?.abort();
        setThreads([]);
        setDetail(null);
      }
      setForeground(state === 'active');
    });
    return () => {
      mounted.current = false;
      activeRead.current?.abort();
      listener.remove();
    };
  }, []);

  // Reads never allocate a machine. Stop polling in the background and never
  // let a stale response cross a thread change or overwrite a newer send.
  useEffect(() => {
    if (!foreground || writing || lock.current) return;
    const controller = new AbortController();
    const signal = controller.signal;
    activeRead.current = controller;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function load() {
      let delay = 20000;
      setReading(true);
      try {
        const [state, quota, current, recent] = await Promise.all([
          api.getCloudRuntime(signal), api.getCloudUsage(signal),
          selected ? api.getCloudThread(selected, signal) : null,
          history || !selected ? api.listCloudThreads(signal) : null,
        ]);
        if (signal.aborted) return;
        setRuntime(state);
        setUsage(quota);
        setReadError('');
        if (recent) setThreads(recent.threads);
        if (current) {
          setDetail(current);
          const outstanding = pending.current;
          if (outstanding && current.turns.some((t) => t.request_key === outstanding.key)) {
            pending.current = null;
            setDraft((text) => text.trim() === outstanding.text ? '' : text);
            setIssue('');
          }
        }
        if (current?.turns.some((t) => t.status === 'processing') ||
            ['requested', 'starting', 'provisioning', 'stopping', 'deleting'].includes(state.lease?.lifecycle_state ?? '')) {
          delay = 3500;
        }
      } catch (error) {
        if (signal.aborted) return;
        setReadError(issue(error));
        if (error instanceof AgentHubApiError && [401, 403, 404, 410].includes(error.status)) {
          setDetail(null);
          setThreads([]);
          if (error.status === 401 || error.code === 'SPACE_MISMATCH') onError.current(error);
          return;
        }
        delay = 8000;
      } finally {
        if (!signal.aborted) setReading(false);
      }
      if (!signal.aborted) timer = setTimeout(() => { void load(); }, delay);
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [api, selected, foreground, history, refresh, writing]);

  useEffect(() => {
    if (!last) return;
    const id = requestAnimationFrame(() => scroll.current?.scrollToEnd({ animated: false }));
    return () => cancelAnimationFrame(id);
  }, [last?.turn_id, last?.status, history]);

  function choose(threadId: string | null) {
    if (lock.current) return;
    if (threadId !== selected || threadId === null) {
      activeRead.current?.abort();
      setSelected(threadId);
      setDetail(null);
      setDraft('');
      setIssue('');
      setReadError('');
      pending.current = null;
    }
    setHistory(false);
    reload();
  }

  async function mutate(operation: () => Promise<void>) {
    if (!mounted.current || lock.current) return;
    lock.current = true;
    activeRead.current?.abort();
    setReading(false);
    setWriting(true);
    setIssue('');
    try {
      await operation();
    } catch (error) {
      if (!mounted.current) return;
      setIssue(issue(error));
      if (error instanceof AgentHubApiError && [403, 404, 410].includes(error.status)) {
        setDetail(null);
        setThreads([]);
      }
      if (error instanceof AgentHubApiError && (error.status === 401 || error.code === 'SPACE_MISMATCH')) {
        onError.current(error);
      }
    } finally {
      lock.current = false;
      if (mounted.current) setWriting(false);
    }
  }

  function submit(retry = false) {
    const text = retry ? last?.text : draft.trim();
    if (!text || working || restricted || !runtime?.enabled || (retry && (!last || last.status !== 'failed' || !last.context_available))) return;
    void mutate(async () => {
      let id = selected;
      if (!id) {
        const thread = await api.createCloudThread('云端任务 · ' + new Date().toLocaleString('zh-CN'), csrfToken);
        if (!mounted.current) return;
        id = thread.thread_id;
        setSelected(id);
        setDetail({ ...thread, turns: [] });
      }
      // Keep the same request key after an ambiguous response. The server can
      // return the existing receipt without buying another model turn.
      const prior = pending.current;
      const key = retry && last ? last.request_key :
        prior?.threadId === id && prior.text === text ? prior.key :
        'native-cloud-' + Date.now() + '-' + Math.random().toString(36).slice(2);
      pending.current = { threadId: id, text, key };
      const next = await api.sendCloudTurn(id, text, key, csrfToken);
      if (!mounted.current) return;
      pending.current = null;
      if (AppState.currentState !== 'background' && AppState.currentState !== 'inactive') setDetail(next);
      if (!retry) setDraft('');
    });
  }

  function confirmStop() {
    Alert.alert('停止云端执行机？', '执行机将停止，之后发送任务时自动唤醒。未完成的工作可能会中断。', [
      { text: '取消', style: 'cancel' },
      { text: '停机', onPress: () => void mutate(async () => {
        const state = await api.stopCloudRuntime(csrfToken);
        if (mounted.current) setRuntime(state);
      }) },
    ]);
  }

  return (
    <KeyboardAvoidingView style={styles.page} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
      <View style={styles.header}>
        <Action label="关闭" onPress={onClose} />
        <Text accessibilityRole="header" style={styles.title}>{history ? '最近对话' : '云端任务'}</Text>
        <Action label={history ? '返回' : '历史'} disabled={writing} onPress={() => setHistory(!history)} />
      </View>
      <View style={styles.status}>
        <View style={styles.flex}>
          <Text accessibilityLiveRegion="polite" style={styles.label}>{label}</Text>
          <Text style={styles.note}>{usage ? '本期已用 ' + usage.turns_used + ' / ' + usage.turn_limit + ' 轮' : '正在同步额度'}</Text>
        </View>
        {canStop && !history ? <Action label="停机" disabled={writing} onPress={confirmStop} /> : null}
        <Action label="新对话" disabled={writing} onPress={() => choose(null)} />
      </View>
      {readError || issueText ? <View style={styles.warning}>
        <Text accessibilityRole="alert" style={[styles.note, styles.flex, { color: colors.danger }]}>{readError || issueText}</Text>
        <Action label="刷新" onPress={reload} disabled={reading || writing} />
      </View> : null}
      <ScrollView style={styles.flex} contentContainerStyle={styles.content} keyboardShouldPersistTaps="handled" ref={scroll}>
        {history ? <>
          {!threads.length ? <Text style={styles.note}>{reading ? '正在查找对话…' : '还没有对话。发送任务后可以在这里继续。'}</Text> : null}
          {threads.map((thread) => (
            <Pressable key={thread.thread_id} accessibilityRole="button" accessibilityLabel={thread.title} style={styles.card}
              onPress={() => choose(thread.thread_id)}>
              <Text style={styles.label}>{thread.title}</Text>
            </Pressable>
          ))}
        </> : restricted ? <Text style={styles.note}>{reading ? '正在读取对话…' : '请刷新或新建对话。'}</Text>
          : !detail?.turns.length ? <>
            <Text style={styles.heading}>想先做什么？</Text>
            <Text style={styles.body}>直接描述任务。空闲时执行机会自动停机，到期后回收。访问本地文件需要单独授权。</Text>
            {['帮我看看当前有哪些项目', '写一个把 CSV 文件转成 Markdown 表格的小脚本，并说明用法。'].map((sample) =>
              <Pressable key={sample} accessibilityRole="button" accessibilityLabel={sample} style={styles.card} disabled={writing} onPress={() => setDraft(sample)}>
                <Text style={styles.link}>{sample}</Text>
              </Pressable>)}
            {recentId ? <Action label="继续最近的对话" onPress={() => choose(recentId)} disabled={writing} /> : null}
          </> : detail.turns.map((turn) => (
            <View key={turn.turn_id} style={styles.turn}>
              <View style={styles.question}><Text selectable style={styles.body}>{turn.context_available === false ? '引用来源已不可用' : turn.text}</Text></View>
              {turn.context_available !== false && turn.answer ? <Text selectable style={styles.body}>{turn.answer}</Text> : null}
              {turn.context_available === false ? <Text style={styles.note}>来源权限已变更，回答已隐藏。</Text>
                : turn.status === 'processing' ? <View style={styles.row}>
                  <ActivityIndicator color={colors.accent} size="small" />
                  <Text accessibilityLiveRegion="polite" style={[styles.note, styles.flex]}>正在处理，可以稍后从历史对话中查看结果。</Text>
                </View> : turn.status === 'failed' ? <>
                  <Text style={styles.error}>{turn.error || '任务未完成，请稍后重试。'}</Text>
                  {turn === last && turn.inference?.source?.cloud_runtime ? <Action label="重试本轮" disabled={writing} onPress={() => submit(true)} /> : null}
                </> : <Text style={styles.note}>{turn.status === 'cancelled' ? '已取消' : turn.inference?.source?.model || '已完成'}</Text>}
            </View>
          ))}
      </ScrollView>
      {!history ? <View style={styles.composer}>
        <TextInput accessibilityLabel="描述云端任务" value={draft} onChangeText={setDraft} multiline maxLength={8000}
          editable={!writing && !restricted} placeholder={last ? '继续追问…' : '描述你想完成的任务…'} placeholderTextColor={colors.muted} style={styles.input} />
        <Action primary label={writing ? '提交中' : '发送'} disabled={writing || working || restricted || !draft.trim() || !runtime?.enabled}
          onPress={() => submit()} />
      </View> : null}
    </KeyboardAvoidingView>
  );
}

const useStyles = createThemedStyles((c) => StyleSheet.create({
  page: { flex: 1, backgroundColor: c.canvas },
  flex: { flex: 1 },
  header: { paddingHorizontal: 8, backgroundColor: c.surface, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  title: { color: c.text, fontSize: 17, fontWeight: '700' },
  heading: { color: c.text, fontSize: 24, fontWeight: '700', marginTop: 20 },
  status: { paddingHorizontal: 16, paddingVertical: 10, gap: 4, alignItems: 'center', flexDirection: 'row', backgroundColor: c.surface, borderTopWidth: 1, borderColor: c.borderSoft },
  content: { padding: 16, paddingBottom: 26, gap: 14 },
  warning: { flexDirection: 'row', alignItems: 'center', paddingHorizontal: 14, paddingVertical: 6, backgroundColor: c.dangerSoft },
  row: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  label: { color: c.text, fontSize: 15, lineHeight: 22, fontWeight: '600' },
  note: { color: c.muted, fontSize: 13, lineHeight: 19 },
  error: { color: c.danger, fontSize: 14, lineHeight: 21 },
  body: { color: c.text, fontSize: 16, lineHeight: 25 },
  link: { color: c.accent, fontSize: 15, lineHeight: 22, fontWeight: '600' },
  card: { backgroundColor: c.surface, borderRadius: 14, padding: 15, borderWidth: 1, borderColor: c.borderSoft },
  turn: { gap: 12, paddingBottom: 8 },
  question: { alignSelf: 'flex-end', maxWidth: '94%', backgroundColor: c.accentSoft, padding: 12, borderRadius: 14 },
  composer: { flexDirection: 'row', padding: 12, gap: 8, alignItems: 'flex-end', backgroundColor: c.surface },
  input: { backgroundColor: c.surfaceMuted, borderRadius: 12, borderColor: c.border, borderWidth: 1, color: c.text, flex: 1, minHeight: 46, maxHeight: 136, fontSize: 16, paddingHorizontal: 12, paddingVertical: 10 },
  action: { minHeight: 44, paddingHorizontal: 10, alignItems: 'center', justifyContent: 'center', borderRadius: 10 },
  primary: { backgroundColor: c.accent, paddingHorizontal: 18, minHeight: 46 },
  primaryText: { color: c.onAccent, fontWeight: '700', fontSize: 15 },
  dim: { opacity: 0.48 },
}));
