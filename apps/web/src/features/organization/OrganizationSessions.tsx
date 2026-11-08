import { useEffect, useMemo, useRef, useState } from 'react';
import { apiGet, apiPut } from '../../api';
import { pickLocale, type LocaleCode } from '../../i18n';
import { organizationRequest } from './organizationRecovery';

interface Session { id: string; kind: string; title: string; shared: boolean; can_share: boolean; publication_version: number; publisher?: string }
interface Overview { enabled: boolean; version: number; sessions: Session[] }
interface Item { seq: number; role?: string; item_type: string; text: string; answer?: string; tools?: unknown; payload?: unknown; tool_name?: string; error?: string; created_at?: string }
interface Page { items: Item[]; next_after: number; has_more: boolean }
interface Props { objectiveId: string; userId: string; spaceId: string; csrfToken: string; locale: LocaleCode; canManage: boolean; refresh: number; members?: { user_id: string; label: string }[] }

export function OrganizationSessions({ objectiveId, userId, spaceId, csrfToken, locale, canManage, refresh, members = [] }: Props) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const options = useMemo(() => ({ headers: { 'X-AgentHub-Space': spaceId } }), [spaceId]);
  const base = `/api/organization/objectives/${encodeURIComponent(objectiveId)}/sessions`;
  const [overview, setOverview] = useState<Overview | null>(null);
  const [selected, setSelected] = useState<Session | null>(null);
  const [page, setPage] = useState<Page | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const active = useRef(0);
  const request = useRef<AbortController | null>(null);
  const live = useRef({ selected, page });
  live.current = { selected, page };
  useEffect(() => () => { active.current++; request.current?.abort(); }, []);
  useEffect(() => {
    const controller = new AbortController();
    void apiGet<Overview>(base, { ...options, signal: controller.signal }).then((value) => {
      if (controller.signal.aborted) return;
      setOverview(value);
      setSelected((previous) => {
        if (previous && (!value.enabled || !value.sessions.some((item) => item.id === previous.id && item.kind === previous.kind && item.shared))) {
          active.current++; request.current?.abort(); setPage(null); return null;
        }
        return previous;
      });
    }).catch((cause: unknown) => {
      if (!controller.signal.aborted) { active.current++; request.current?.abort(); setOverview(null); setSelected(null); setPage(null); setError(cause instanceof Error ? cause.message : t('会话不可访问。', 'Sessions are unavailable.')); }
    });
    return () => controller.abort();
  }, [base, options, refresh, revision]);

  useEffect(() => {
    const { selected: current, page: currentPage } = live.current;
    if (!current || !currentPage || currentPage.has_more) return;
    const controller = new AbortController();
    const generation = active.current;
    // Re-read the visible tail as streamed records can change in place.
    const after = currentPage.items.length > 40 ? currentPage.items[currentPage.items.length - 41].seq : -1;
    void apiGet<Page>(`${base}/${current.kind}/${encodeURIComponent(current.id)}?after=${after}`, { ...options, signal: controller.signal }).then((next) => {
      if (controller.signal.aborted || generation !== active.current) return;
      setPage((previous) => previous ? { ...next, items: [...new Map([...previous.items, ...next.items].map((item) => [item.seq, item])).values()].sort((a, b) => a.seq - b.seq) } : null);
    }).catch(() => { if (!controller.signal.aborted && generation === active.current) { setPage(null); setSelected(null); } });
    return () => controller.abort();
  }, [refresh, base, options]);

  const role = (item: Item) => item.tool_name || ({ user_assistant: t('成员', 'Member'), user: t('成员', 'Member'), assistant: 'Agent',
    tool_call: t('工具调用', 'Tool call'), tool_result: t('工具结果', 'Tool result'), system: t('系统事件', 'System event') } as Record<string, string>)[item.role || item.item_type] || t('会话记录', 'Session record');

  async function update(path: string, value: object) {
    if (busy) return;
    setBusy(true); setError('');
    try {
      const recovery = await organizationRequest(userId, spaceId, base + path + JSON.stringify(value), value);
      await apiPut(base + path, { ...value, request_key: recovery.requestKey }, csrfToken, options);
      recovery.complete(); setRevision((v) => v + 1);
    } catch (cause) { setError(cause instanceof Error ? cause.message : t('共享设置未保存，请刷新后重试。', 'Could not save sharing settings. Refresh and retry.')); }
    finally { setBusy(false); }
  }

  async function read(session: Session, more = false) {
    request.current?.abort();
    const controller = new AbortController(); request.current = controller;
    const generation = ++active.current;
    setSelected(session); setError('');
    if (!more) setPage(null);
    try {
      const next = await apiGet<Page>(`${base}/${session.kind}/${encodeURIComponent(session.id)}?after=${more ? page?.next_after ?? -1 : -1}`, { ...options, signal: controller.signal });
      if (generation === active.current && !controller.signal.aborted) setPage((old) => ({ ...next, items: more && old ? [...old.items, ...next.items] : next.items }));
    } catch (cause) {
      if (generation === active.current && !controller.signal.aborted) { setPage(null); setError(cause instanceof Error ? cause.message : t('会话内容已不可访问。', 'Session content is no longer accessible.')); }
    }
  }

  return <section className="organization-transparency" aria-label={t('任务会话', 'Task sessions')}>
    <div className="organization-section-head"><h4>{t('任务会话', 'Task sessions')}</h4>{canManage && overview ? <button disabled={busy} onClick={() => void update('/mode', { enabled: !overview.enabled, expected_version: overview.version })}>{overview.enabled ? t('关闭全透明模式', 'Disable full transparency') : t('开启全透明模式', 'Enable full transparency')}</button> : null}</div>
    <p>{t('成员共享后，拥有此目标访问权的团队成员可查看完整对话、工具记录和后续更新。操作电脑与接手工作需要另行授权。', 'Once shared, members with access to this objective can read the complete conversation, tool records and future updates. Computer control and handoffs require separate authorization.')}</p>
    {error ? <p role="alert">{error}</p> : null}
    {!overview ? <p role="status">{error ? t('会话不可用。', 'Sessions unavailable.') : t('正在读取会话…', 'Loading sessions…')}</p> : <>
      <p>{overview.enabled ? t('全透明模式已开启', 'Full transparency is enabled') : t('全透明模式已关闭', 'Full transparency is disabled')}</p>
      {!overview.sessions.length ? <p>{t('尚无可查看的任务会话。任务开始后，成员可以在这里共享关联的完整 session。', 'No task sessions are available yet. Members can share linked sessions here once work starts.')}</p> : overview.sessions.map((session) => <article className="organization-card" key={session.kind + session.id}>
        <strong>{session.title || t('任务会话', 'Task session')}</strong><div className="organization-actions">
          <span>{session.shared ? t('已共享', 'Shared') : t('尚未共享', 'Not shared')}</span>
          {session.shared && session.publisher ? <small>{t('共享人：', 'Shared by: ')}{members.find((person) => person.user_id === session.publisher)?.label ?? t('团队成员', 'Team member')}</small> : null}
          {session.shared ? <button onClick={() => void read(session)}>{t('查看完整会话', 'Read full session')}</button> : null}
          {session.can_share ? <button disabled={busy || !overview.enabled} onClick={() => void update(`/${session.kind}/${encodeURIComponent(session.id)}/sharing`, { shared: !session.shared, expected_version: session.publication_version })}>{session.shared ? t('停止共享', 'Stop sharing') : t('共享完整会话及后续内容', 'Share full session and future content')}</button> : null}
        </div>
      </article>)}
    </>}
    {selected ? <section aria-label={t('会话内容', 'Session content')}><div className="organization-section-head"><h4>{selected.title}</h4><button onClick={() => void read(selected)}>{t('刷新会话', 'Refresh session')}</button></div>
      <p>{t('展示系统已记录的全部内容，按时间分页加载。', 'All recorded content is available through pagination.')}</p>
      {!page ? <p role="status">{error ? t('内容不可用。', 'Content unavailable.') : t('正在读取内容…', 'Loading content…')}</p> : <>
        {!page.items.length ? <p>{t('暂时没有记录。', 'No records yet.')}</p> : page.items.map((item) => <article className="organization-session-entry" key={item.seq}>
          <small>{role(item)}{item.created_at ? ' · ' + new Date(/[zZ]|[+-]\d\d:\d\d$/.test(item.created_at) ? item.created_at : item.created_at + 'Z').toLocaleString(locale) : ''}</small><pre>{item.text}</pre>
          {item.answer ? <><small>Agent</small><pre>{item.answer}</pre></> : null}
          {item.error ? <p role="alert">{item.error}</p> : null}
          {item.payload || item.tools ? <details><summary>{t('工具与事件详情', 'Tool and event details')}</summary><pre>{JSON.stringify(item.payload ?? item.tools, null, 2)}</pre></details> : null}
        </article>)}
        {page.has_more ? <button onClick={() => void read(selected, true)}>{t('加载后续记录', 'Load more records')}</button> : <p>{t('已显示当前全部记录，可刷新查看新进展。', 'All current records are shown. Refresh for updates.')}</p>}
      </>}
    </section> : null}
  </section>;
}
