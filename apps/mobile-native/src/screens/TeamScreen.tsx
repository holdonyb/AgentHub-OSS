import { memo, useCallback, useEffect, useRef, useState } from 'react';
import { ActivityIndicator, AppState, FlatList, Platform, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import type { MobileApi, NativeSharedSession, NativeSharedSessionItem, NativeSharedSessionPage, NativeSharedSessions, NativeTeamObjective, NativeTeamOverview, NativeUser } from '../api/mobileApi';
import { createThemedStyles, useThemeColors } from '../ui/theme';
import { parseApiDate } from './resourcePresentation';

type TeamApi = Pick<MobileApi, 'getSettings' | 'getTeamOverview' | 'getTeamObjective' | 'getTeamWork' | 'decideTeamWork' | 'getTeamEvidence' | 'getTeamSessions' | 'getTeamSessionPage' | 'acceptTeamAssignment'>;
type ErrorHandler = (error: unknown) => void;
const workLabels: Record<string, string> = {
  not_started: '尚未开始', queued: '排队中', running: '执行中', succeeded: '执行完成',
  failed: '执行失败', blocked: '受阻', cancelled: '已取消', accepted: '已验收',
  active: '执行中', released: '已释放', expired: '已过期', revoked: '已撤权',
  read_workspace: '只读', write_workspace: '可写', git_diff: '差异格式', sensitive_paths: '敏感路径',
  python_syntax: 'Python 语法', unittest: 'Python 单元测试', pytest: 'pytest',
  npm_test: 'Node 测试', npm_build: 'Node 构建', npm_typecheck: '类型检查',
  provider_busy: '模型繁忙，请稍后重试',
  provider_login: '需重新登录', provider_rate_limit: '服务商限流', provider_quota: '服务商额度不足',
  workspace_changed: '请检查工作区和提交状态', authorization_required: '需重新授权',
  worker_incompatible: '执行节点不兼容', timeout: '已超时', verification_failed: '检查未通过',
  accept: '已验收', reject: '拒绝交付', request_changes: '已要求修改', propose_completion: '申请验收',
  pending: '待验收', rejected: '需要返工', not_requested: '尚未验收',
};

function Action({ title, label = title, onPress, disabled = false }: { title: string; label?: string; onPress(): void; disabled?: boolean }) {
  const styles = useStyles();
  return <Pressable accessibilityRole="button" accessibilityLabel={label} disabled={disabled} onPress={onPress} style={({ pressed }) => [styles.button, (disabled || pressed) && styles.dim]}><Text style={styles.buttonText}>{title}</Text></Pressable>;
}

// Abort both navigation races and stale background requests. Every read is reauthorized by the API.
function useTeamRead<T>(load: (signal: AbortSignal) => Promise<T>, onError?: ErrorHandler) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const active = useRef<AbortController | null>(null);
  const inFlight = useRef(false);
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;
  const refresh = useCallback(async (silent = false) => {
    // Let a slow mobile request finish; polling must not cancel its own progress.
    // Explicit refresh and navigation still replace the request immediately.
    if (silent && inFlight.current) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    inFlight.current = true;
    if (!silent) setBusy(true);
    try {
      const next = await load(controller.signal);
      if (!controller.signal.aborted) { setData(next); setError(''); }
    } catch (cause) {
      if (!controller.signal.aborted) {
        setData(null);
        setError(cause instanceof Error ? cause.message : '暂时无法读取，请刷新重试。');
        onErrorRef.current?.(cause);
      }
    } finally {
      if (active.current === controller) {
        inFlight.current = false;
        if (!controller.signal.aborted) setBusy(false);
      }
    }
  }, [load]);
  useEffect(() => {
    setData(null);
    void refresh();
    const timer = setInterval(() => { if (AppState.currentState !== 'background' && AppState.currentState !== 'inactive') void refresh(true); }, 10000);
    const subscription = AppState.addEventListener('change', (state) => {
      active.current?.abort(); setData(null);
      if (state === 'active') void refresh();
    });
    return () => { clearInterval(timer); subscription.remove(); active.current?.abort(); };
  }, [refresh]);
  return { data, error, busy, refresh };
}

export function TeamScreen({ api, user, csrfToken, onRequestError }: { api: TeamApi; user: NativeUser; csrfToken: string; onRequestError?: ErrorHandler }) {
  const styles = useStyles();
  const colors = useThemeColors();
  const [objective, setObjective] = useState<NativeTeamObjective | null>(null);
  const [accepting, setAccepting] = useState(false);
  const acceptingRef = useRef(false);
  const [mutationError, setMutationError] = useState('');
  const requestKeys = useRef(new Map<string, string>());
  const load = useCallback(async (signal: AbortSignal): Promise<NativeTeamOverview | false> => {
    const settings = await api.getSettings();
    if (signal.aborted || settings.features?.organization_enabled !== true) return false;
    return api.getTeamOverview(signal);
  }, [api]);
  const resource = useTeamRead(load, onRequestError);
  const data = resource.data || null;
  const selected = data?.objectives.find((item) => item.id === objective?.id);
  // A revoked objective disappears immediately, including its nested session reader.
  useEffect(() => { if (!data || !selected) setObjective(null); }, [data, selected]);

  async function accept(id: string, version: number) {
    if (acceptingRef.current || user.role === 'viewer') return;
    acceptingRef.current = true; setAccepting(true); setMutationError('');
    const identity = `${id}:${version}`;
    let requestKey = requestKeys.current.get(identity);
    if (!requestKey) {
      requestKey = `native-handoff-${Date.now()}-${Math.random().toString(36).slice(2)}`;
      requestKeys.current.set(identity, requestKey);
    }
    try {
      await api.acceptTeamAssignment(id, { expected_version: version, request_key: requestKey }, csrfToken);
      requestKeys.current.delete(identity);
    } catch (cause) {
      setMutationError(cause instanceof Error ? cause.message : '接手未完成，请刷新后重试。');
      onRequestError?.(cause);
    } finally {
      await resource.refresh();
      acceptingRef.current = false; setAccepting(false);
    }
  }

  if (selected && data) return <ObjectiveSessions csrfToken={csrfToken} key={selected.id} api={api} objective={selected} members={data.members}
    user={user} accepting={accepting} mutationError={mutationError} onAccept={accept}
    onBack={() => { setMutationError(''); setObjective(null); }} onRequestError={onRequestError} />;
  return <ScrollView contentContainerStyle={styles.content}>
    <View style={styles.heading}><Text style={styles.title}>团队</Text><Action title="刷新团队" disabled={resource.busy || accepting} onPress={() => void resource.refresh()} /></View>
    {resource.busy && !data ? <ActivityIndicator color={colors.accent} /> : null}
    {resource.error ? <Text accessibilityRole="alert" style={styles.error}>{resource.error}</Text> : null}
    {mutationError ? <Text accessibilityRole="alert" style={styles.error}>{mutationError}</Text> : null}
    {resource.data === false ? <Text style={styles.hint}>当前服务器尚未开启团队协作。</Text> : null}
    {data ? <>
      <Text style={styles.body}>{data.settings.purpose || '共同管理目标、职责和交付结果。'}</Text>
      <Text style={styles.section}>共同目标</Text>
      {!data.objectives.length ? <Text style={styles.hint}>暂无共同目标。</Text> : null}
      {data.objectives.map((item) => <View key={item.id} style={styles.card}><Text style={styles.subtitle}>{item.title}</Text><Text selectable style={styles.body}>{item.description}</Text><Action title={`查看目标 ${item.title}`} onPress={() => setObjective(item)} /></View>)}
      <Text style={styles.section}>职责与交接</Text>
      {!data.responsibilities.length ? <Text style={styles.hint}>暂无职责交接。</Text> : null}
      {data.responsibilities.map((item) => <View key={item.id} style={styles.card}>
        <Text style={styles.subtitle}>{item.title}</Text><Text selectable style={styles.body}>{item.description}</Text>
        {item.assignments.filter((a) => a.state === 'active' || a.state === 'pending').map((assignment) => <View key={assignment.id} style={styles.assignment}>
          <Text style={styles.body}>{assignment.state === 'pending' ? '等待接手' : '当前负责人'}：{data.members.find((member) => member.user_id === assignment.user_id)?.label || '团队成员'}</Text>
          {assignment.checkpoint ? <Text selectable style={styles.body}>{assignment.checkpoint}</Text> : null}
          {assignment.state === 'pending' && assignment.user_id === user.id && user.role !== 'viewer' && item.state === 'active' ? <>
            <Text style={styles.hint}>确认后，你将成为这项职责的负责人，原负责人的运行授权随之结束。</Text>
            <Action title={`确认接手 ${item.title}`} disabled={accepting || resource.busy} onPress={() => void accept(assignment.id, item.version)} />
          </> : null}
        </View>)}
      </View>)}
    </> : null}
  </ScrollView>;
}

function ObjectiveSessions({ csrfToken, api, objective, members, user, accepting, mutationError, onAccept, onBack, onRequestError }: {
  csrfToken: string; api: TeamApi; objective: NativeTeamObjective; members: NativeTeamOverview['members']; user: NativeUser;
  accepting: boolean; mutationError: string; onAccept(id: string, version: number): Promise<void>;
  onBack(): void; onRequestError?: ErrorHandler;
}) {
  const styles = useStyles();
  const [selected, setSelected] = useState<NativeSharedSession | null>(null);
  const [cursors, setCursors] = useState([-1]);
  const list = useRef<FlatList<NativeSharedSessionItem>>(null);
  const after = cursors[cursors.length - 1];
  useEffect(() => { list.current?.scrollToOffset({ offset: 0, animated: false }); }, [after, selected]);
  const load = useCallback(async (signal: AbortSignal): Promise<{ overview: NativeSharedSessions; page: NativeSharedSessionPage | null }> => {
    const overview = await api.getTeamSessions(objective.id, signal);
    if (!selected || !overview.enabled || !overview.sessions.some((item) => item.id === selected.id && item.kind === selected.kind && item.shared)) return { overview, page: null };
    const page = await api.getTeamSessionPage(objective.id, selected, after, signal);
    return { overview, page };
  }, [api, objective.id, selected, after]);
  const resource = useTeamRead(load, onRequestError);
  const overview = resource.data?.overview;
  const page = resource.data?.page;
  const header = <View style={styles.content}>
    <Action title="返回共同目标" onPress={onBack} />
    <Text style={styles.title}>{objective.title}</Text>
    <ObjectiveHandoff csrfToken={csrfToken} api={api} objectiveId={objective.id} members={members} user={user} accepting={accepting}
      mutationError={mutationError} onAccept={onAccept} onRequestError={onRequestError} />
    <Text selectable style={styles.body}>{objective.description}</Text>
    {objective.criteria.map((criterion, index) => <Text selectable key={index} style={styles.body}>· {criterion}</Text>)}
    <View style={styles.heading}><Text style={styles.section}>任务会话</Text><Action title="刷新共享会话" disabled={resource.busy} onPress={() => void resource.refresh()} /></View>
    <Text style={styles.hint}>查看成员已共享的完整记录，包括工具输入输出。内容按页加载，刷新可查看新进展。</Text>
    {resource.error ? <Text accessibilityRole="alert" style={styles.error}>{resource.error}</Text> : null}
    {resource.busy ? <Text style={styles.hint}>正在读取…</Text> : null}
    {overview && !overview.enabled ? <Text style={styles.hint}>此目标的全透明模式已关闭。</Text> : null}
    {overview?.enabled ? <>
      {!overview.sessions.some((item) => item.shared) ? <Text style={styles.hint}>暂无已共享的任务会话。</Text> : null}
      {overview.sessions.filter((item) => item.shared).map((item) => <View key={`${item.kind}:${item.id}`} style={styles.assignment}>
        <Text style={styles.subtitle}>{item.title || '任务会话'}</Text>
        <Text style={styles.hint}>{item.automatic ? '自动共享' : '已共享'}</Text>
        <Action title="查看完整会话" label={`查看完整会话 ${item.title || '任务会话'}`} onPress={() => { setSelected(item); setCursors([-1]); }} />
      </View>)}
    </> : null}
    {page && selected ? <Text style={styles.subtitle}>{selected.title} · 第 {cursors.length} 页</Text> : null}
  </View>;
  return <FlatList ref={list} style={styles.screen} data={page?.items || []} initialNumToRender={12} maxToRenderPerBatch={10} removeClippedSubviews={Platform.OS === 'android'} windowSize={7} keyExtractor={(item) => String(item.seq)} renderItem={({ item }) => <SessionRecord item={item} />} ListHeaderComponent={header} ListFooterComponent={page ? <View style={styles.content}>
    {!page.items.length ? <Text style={styles.hint}>暂时没有记录。</Text> : null}
    {cursors.length > 1 ? <Action title="上一页记录" disabled={resource.busy} onPress={() => setCursors((old) => old.slice(0, -1))} /> : null}
    {page.has_more ? <Action title="下一页记录" disabled={resource.busy} onPress={() => setCursors((old) => [...old, page.next_after])} /> : <Text style={styles.hint}>已到当前记录末尾。</Text>}
  </View> : null} />;
}

function ObjectiveHandoff({ csrfToken, api, objectiveId, members, user, accepting, mutationError, onAccept, onRequestError }: {
  csrfToken: string; api: TeamApi; objectiveId: string; members: NativeTeamOverview['members']; user: NativeUser;
  accepting: boolean; mutationError: string; onAccept(id: string, version: number): Promise<void>;
  onRequestError?: ErrorHandler;
}) {
  const styles = useStyles();
  const load = useCallback((signal: AbortSignal) => api.getTeamObjective(objectiveId, signal), [api, objectiveId]);
  const resource = useTeamRead(load, onRequestError);
  const [openDecision, setOpenDecision] = useState<string | null>(null);
  const [openEvidence, setOpenEvidence] = useState<string | null>(null);
  const detail = resource.data;
  const handoff = detail?.handoff;
  const member = (id: string) => members.find((item) => item.user_id === id)?.label ?? '成员已离开';
  if (!handoff || !detail) {
    return resource.error ? <View style={styles.card}>
      <Text accessibilityRole="alert" style={styles.error}>{resource.error}</Text>
      <Action title="重新读取任务接手" onPress={() => void resource.refresh()} />
    </View> : resource.busy ? <Text style={styles.hint}>正在读取任务接手…</Text> : null;
  }
  const decision = handoff.decision;
  const work = detail.work.filter((item) => !item.superseded_by && item.objective_version === detail.content_version);
  return <View style={styles.card}>
    <Text style={styles.subtitle}>任务接手</Text>
    <Text style={styles.hint}>{decision?.kind === 'supersede' ? '最近正式决定（已更新）' : '最近正式决定'}</Text>
    {decision ? <>
      <Text selectable numberOfLines={openDecision === decision.id ? undefined : 3} style={styles.body}>{decision.note}</Text>
      {openDecision === decision.id ? <Text style={styles.hint}>{member(decision.created_by)} · {parseApiDate(decision.created_at)?.toLocaleString() ?? ''}</Text> : null}
      <Action title={openDecision === decision.id ? '收起决定原文' : '查看决定原文'}
        onPress={() => setOpenDecision(openDecision === decision.id ? null : decision.id)} />
    </> : <Text style={styles.hint}>当前目标版本尚无正式决定。</Text>}
    {mutationError ? <Text accessibilityRole="alert" style={styles.error}>{mutationError}</Text> : null}
    {!handoff.responsibilities.length ? <Text style={styles.hint}>关联工作后，此处显示相应负责人和交接。</Text> : null}
    {handoff.responsibilities.map((item) => {
      const owner = item.assignments.find((assignment) => assignment.state === 'active');
      const incoming = item.assignments.find((assignment) => assignment.state === 'pending');
      const checkpoint = (incoming ?? owner)?.checkpoint;
      return <View key={item.id} style={styles.assignment}>
        <Text style={styles.subtitle}>{item.title}</Text>
        <Text style={styles.body}>当前负责人 · {owner ? member(owner.user_id) : '待确认'}</Text>
        {incoming ? <Text style={styles.body}>等待接手 · {member(incoming.user_id)}</Text> : null}
        {checkpoint?.trim() ? <Text selectable style={styles.body}>交接说明 · {checkpoint}</Text> : null}
        {incoming?.user_id === user.id && user.role !== 'viewer' ? <Action title={`确认接手 ${item.title}`}
          disabled={accepting || resource.busy} onPress={() => {
            void onAccept(incoming.id, item.version).then(() => resource.refresh());
          }} /> : null}
      </View>;
    })}
    {work.map((item) => <View key={item.task_head_id} style={styles.assignment}>
      <Text style={styles.subtitle}>{item.title || '关联工作'}</Text>
      <Text style={styles.hint}>{[workLabels[item.execution_state], workLabels[item.review_state]].filter(Boolean).join(' · ') || '等待进展'}</Text>
      {item.blocked_reason ? <Text style={styles.hint}>{item.blocked_reason === 'ORGANIZATION_DEPENDENCY_WAIT'
        ? '等待依赖工作完成验收。' : '请检查目标、职责和运行授权。'}</Text> : null}
      {item.current_run_id && !item.superseded_by ? <TeamWork key={item.current_run_id} api={api} csrfToken={csrfToken}
        user={user} taskId={item.task_head_id} runId={item.current_run_id} onRequestError={onRequestError} onChanged={resource.refresh} /> : null}
      {item.evidence?.length ? <Text style={styles.hint}>本轮证据</Text> : null}
      {item.evidence?.map((evidence, index) => <View key={evidence.id} style={styles.assignment}>
        <Action title={openEvidence === evidence.id ? '收起证据' : `查看证据 ${index + 1}`}
          onPress={() => setOpenEvidence(openEvidence === evidence.id ? null : evidence.id)} />
        {openEvidence === evidence.id ? <HandoffEvidence api={api} taskId={item.task_head_id} evidenceId={evidence.id} /> : null}
      </View>)}
    </View>)}
  </View>;
}

function TeamWork({ api, user, taskId, runId, csrfToken, onRequestError, onChanged }: {
  api: TeamApi; user: NativeUser; taskId: string; runId: string; csrfToken: string;
  onRequestError?: ErrorHandler; onChanged(): Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const styles = useStyles();
  return <View style={styles.assignment}>
    <Action title={open ? '收起执行详情' : '执行详情与验收'} onPress={() => setOpen(!open)} />
    {open ? <TeamWorkReview api={api} user={user} taskId={taskId} runId={runId} csrfToken={csrfToken}
      onRequestError={onRequestError} onChanged={onChanged} /> : null}
  </View>;
}

function TeamWorkReview({ api, user, taskId, runId, csrfToken, onRequestError, onChanged }: {
  api: TeamApi; user: NativeUser; taskId: string; runId: string; csrfToken: string;
  onRequestError?: ErrorHandler; onChanged(): Promise<void>;
}) {
  const styles = useStyles();
  const [pastRun, setPastRun] = useState('');
  const load = useCallback((signal: AbortSignal) => api.getTeamWork(taskId, signal, pastRun || undefined), [api, taskId, pastRun]);
  const { data, error, refresh, busy } = useTeamRead(load, onRequestError);
  const [confirm, setConfirm] = useState<{ id: string; decision: 'accept' | 'reject' } | null>(null);
  const [note, setNote] = useState('');
  const [saving, setSaving] = useState(false);
  const [failure, setFailure] = useState('');
  const [evidenceId, setEvidenceId] = useState('');
  const savingRef = useRef(false);
  const request = useRef<{ key: string; id: string } | null>(null);
  function selectRun(id: string) {
    if (savingRef.current) return;
    setConfirm(null);
    setEvidenceId('');
    setFailure('');
    setNote('');
    request.current = null;
    setPastRun(id);
  }
  const back = pastRun ? <Action title="返回当前轮次" onPress={() => selectRun('')} /> : null;
  if (!data) return error ? <>{back}<Text accessibilityRole="alert" style={styles.error}>执行记录暂不可用。</Text></> : <ActivityIndicator />;
  if (data.task.task_head_id !== taskId || data.task.current_run_id !== runId ||
      (data.observed_run_id ?? data.task.current_run_id) !== (pastRun || runId)) {
    return <>{back}<Text style={styles.hint}>执行版本已变更，请刷新目标。</Text></>;
  }
  const proposal = pastRun ? null : data.current_proposal;
  const reviewable = user.role !== 'viewer' && proposal?.is_current && proposal.run_id === runId
    && proposal.task_version === data.task.version && data.task.review_state === 'pending'
    && data.runs.some((run) => run.run_id === runId && run.state === 'active' && run.revision === proposal.run_revision);
  async function submit() {
    if (!proposal || !reviewable || busy || savingRef.current || !confirm || confirm.id !== proposal.proposal_id) return;
    const decision = confirm.decision;
    const text = note.trim();
    if (decision === 'reject' && !text) { setFailure('请说明拒绝原因。'); return; }
    const key = JSON.stringify([confirm.id, decision, text, proposal.task_version, proposal.run_revision]);
    if (request.current?.key !== key) request.current = { key, id: 'native-review-' + Date.now() + '-' + Math.random().toString(36).slice(2) };
    savingRef.current = true;
    setSaving(true);
    setFailure('');
    try {
      await api.decideTeamWork(proposal.proposal_id, {
        mutation_id: request.current.id, decision, note_markdown: text || '已核对本轮交付证据。',
        expected_task_version: proposal.task_version, expected_run_revision: proposal.run_revision,
      }, csrfToken);
      setConfirm(null);
      setNote('');
      await Promise.all([refresh(), onChanged()]);
    } catch (cause) {
      setFailure('尚未确认验收结果。请核对当前版本和审批权限后重试。');
      onRequestError?.(cause);
      await refresh();
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }
  return <View style={styles.assignment}>
    <Text selectable style={styles.subtitle}>{data.task.title} · {pastRun ? '历史记录 · 只读' : 'v' + data.task.version}</Text>
    {back}
    {data.runs.filter((run) => run.run_id !== runId && run.run_id !== pastRun).map((run) =>
      <Action key={run.run_id} title={'查看第 ' + run.revision + ' 轮'} disabled={saving} onPress={() => selectRun(run.run_id)} />)}
    {data.task.task_revision_digest ? <Text selectable style={styles.hint}>需求版本 · {data.task.task_revision_digest}</Text> : null}
    {data.executions.map((attempt) => <View style={styles.assignment} key={attempt.execution_link_id}>
      <Text style={styles.body}>{data.steps.find((s) => s.step_id === attempt.step_id)?.title} · 第 {attempt.attempt_number} 次 · {workLabels[attempt.job_status ?? ''] ?? '等待状态'}</Text>
      <Text selectable style={styles.hint}>{[attempt.worker_id, attempt.profile_id, attempt.provider, attempt.selected_model].filter(Boolean).join(' · ')}</Text>
      {attempt.session_id ? <Text selectable style={styles.hint}>会话 · {attempt.session_id}</Text> : null}
      {attempt.failure_category ? <Text style={styles.error}>{workLabels[attempt.failure_category] ?? '执行失败'}</Text> : null}
      {attempt.lease_state ? <Text style={styles.hint}>租约 v{attempt.lease_version} · {workLabels[attempt.lease_state] ?? '等待状态'} · {workLabels[attempt.authority_ceiling ?? '']}</Text> : null}
      {attempt.grants?.map((grant, index) => <Text key={index} selectable style={styles.hint}>{grant.action} · v{grant.version}</Text>)}
      {attempt.verification ? <>
        <Text selectable style={styles.hint}>基准提交 · {attempt.verification.base}</Text>
        <Text selectable style={styles.body}>候选提交 · {attempt.verification.candidate}</Text>
        {attempt.verification.results.map((row) => <Text style={styles.hint} key={row.preset}>{workLabels[row.preset] ?? row.preset} · {row.timed_out ? '超时' : row.exit_code === 0 ? '通过' : '未通过'} · {row.duration_ms} ms</Text>)}
      </> : null}
    </View>)}
    {data.evidence.map((item) => <View style={styles.assignment} key={item.artifact_evidence_id}>
      <Action title={item.title || '查看证据原文'} onPress={() => setEvidenceId(evidenceId === item.artifact_evidence_id ? '' : item.artifact_evidence_id)} />
      <Text selectable style={styles.hint}>SHA-256 · {item.sha256}</Text>
      {evidenceId === item.artifact_evidence_id ? <HandoffEvidence api={api} taskId={taskId} evidenceId={evidenceId} /> : null}
    </View>)}
    {data.checkpoints?.map((point) => <Text key={point.checkpoint_id} selectable style={styles.body}>检查点 · {point.summary_markdown}</Text>)}
    {data.handoffs?.map((handoff) => <Text key={handoff.handoff_id} selectable style={styles.hint}>交接 · {handoff.requested_role} · {handoff.receipt_decision === 'accepted' ? '已接手' : handoff.receipt_decision === 'rejected' ? '已拒绝' : '待接手'}</Text>)}
    {data.reviews?.filter((review) => !review.run_id || review.run_id === (pastRun || runId)).map((review) =>
      <Text key={review.review_decision_id} selectable style={styles.hint}>{workLabels[review.decision]} · {review.reviewer_actor_id ?? review.reviewer_actor_class} · {review.note_markdown}</Text>)}
    {proposal && !proposal.is_current ? <Text style={styles.hint}>提案已过期，请重新提交。</Text> : null}
    {reviewable && proposal ? <>
      <Text selectable style={styles.body}>{proposal.note_markdown}</Text>
      <TextInput accessibilityLabel="验收意见" style={styles.body} editable={!saving} maxLength={2000} multiline
        placeholder="填写验收意见" value={note} onChangeText={setNote} />
      {confirm?.id === proposal.proposal_id ? <>
        <Text style={styles.hint}>决定将记录在当前任务版本上。</Text>
        <Action title={confirm.decision === 'accept' ? '确认验收' : '确认拒绝'} disabled={busy || saving} onPress={() => void submit()} />
        <Action title="取消决定" disabled={saving} onPress={() => setConfirm(null)} />
      </> : <>
        <Action title="验收交付" disabled={busy || saving} onPress={() => setConfirm({ id: proposal.proposal_id, decision: 'accept' })} />
        <Action title="拒绝交付" disabled={busy || saving} onPress={() => setConfirm({ id: proposal.proposal_id, decision: 'reject' })} />
      </>}
    </> : null}
    {failure ? <Text accessibilityRole="alert" style={styles.error}>{failure}</Text> : null}
  </View>;
}

function HandoffEvidence({ api, taskId, evidenceId }: { api: TeamApi; taskId: string; evidenceId: string }) {
  const styles = useStyles();
  const load = useCallback((signal: AbortSignal) => api.getTeamEvidence(taskId, evidenceId, signal), [api, taskId, evidenceId]);
  const resource = useTeamRead(load);
  if (resource.error) return <Text accessibilityRole="alert" style={styles.error}>{resource.error}</Text>;
  return resource.data ? <Text selectable style={styles.body}>{resource.data.content_markdown}</Text>
    : <Text style={styles.hint}>正在读取证据…</Text>;
}

const SessionRecord = memo(function SessionRecord({ item }: { item: NativeSharedSessionItem }) {
  const styles = useStyles();
  return <View style={styles.record}>
    <Text style={styles.hint}>{item.tool_name || ({ user: '成员', user_assistant: '成员与 Agent', assistant: 'Agent', tool: '工具', system: '系统' } as Record<string, string>)[item.role || ''] || '会话记录'} · {item.seq}</Text>
    <Text selectable style={styles.body}>{item.text}</Text>
    {item.answer ? <Text selectable style={styles.body}>{item.answer}</Text> : null}
    {item.error ? <Text selectable style={styles.error}>{item.error}</Text> : null}
    {item.payload != null ? <><Text style={styles.hint}>工具与事件详情</Text><Text selectable style={styles.code}>{JSON.stringify(item.payload, null, 2)}</Text></> : null}
    {item.tools != null ? <><Text style={styles.hint}>工具输入输出</Text><Text selectable style={styles.code}>{JSON.stringify(item.tools, null, 2)}</Text></> : null}
  </View>;
});

const useStyles = createThemedStyles((colors) => StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.canvas },
  content: { padding: 20, gap: 12, backgroundColor: colors.canvas },
  heading: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 12 },
  title: { color: colors.text, fontSize: 22, fontWeight: '600', flexShrink: 1 },
  section: { color: colors.text, fontSize: 18, fontWeight: '600', marginTop: 8 },
  subtitle: { color: colors.text, fontSize: 16, fontWeight: '600' },
  body: { color: colors.text, fontSize: 14, lineHeight: 22 },
  code: { color: colors.text, fontFamily: 'monospace', fontSize: 12, lineHeight: 19 },
  hint: { color: colors.muted, fontSize: 12, lineHeight: 19 },
  error: { color: colors.danger, fontSize: 14, lineHeight: 22 },
  card: { backgroundColor: colors.surface, padding: 16, borderColor: colors.border, borderWidth: 1, borderRadius: 14, gap: 10 },
  assignment: { gap: 8, borderTopWidth: 1, borderTopColor: colors.borderSoft, paddingTop: 12 },
  record: { marginHorizontal: 20, marginBottom: 12, padding: 16, gap: 8, backgroundColor: colors.surface, borderColor: colors.border, borderWidth: 1, borderRadius: 14 },
  button: { alignSelf: 'flex-start', minHeight: 44, justifyContent: 'center', paddingHorizontal: 12, borderWidth: 1, borderColor: colors.border, borderRadius: 10, backgroundColor: colors.surface },
  buttonText: { color: colors.accent, fontSize: 14, fontWeight: '600' },
  dim: { opacity: 0.5 },
}));
