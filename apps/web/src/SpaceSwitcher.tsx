import { useEffect, useState, type FormEvent } from 'react';
import { apiGet, apiPost } from './api';
import { pickLocale, type LocaleCode } from './i18n';

export interface SpaceSummary {
  space_id: string;
  name: string;
  slug: string;
  mode: string;
  role?: string | null;
}

interface SpaceSwitcherProps {
  currentSpace: SpaceSummary | null;
  initialSpaces?: SpaceSummary[];
  csrfToken: string;
  locale: LocaleCode;
  onSelect: (spaceId: string) => void;
  emptyState?: boolean;
}

export function SpaceSwitcher({ currentSpace, initialSpaces, csrfToken, locale, onSelect, emptyState = false }: SpaceSwitcherProps) {
  const [spaces, setSpaces] = useState<SpaceSummary[] | null>(initialSpaces ?? null);
  const [supported, setSupported] = useState(Boolean(initialSpaces));
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState('');
  const [mode, setMode] = useState<'private' | 'team'>('private');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const copy = (zh: string, en: string) => pickLocale(locale, zh, en);

  useEffect(() => {
    let active = true;
    if ((!currentSpace && !emptyState) || initialSpaces) return;
    apiGet<{ items: SpaceSummary[] }>('/api/spaces')
      .then((payload) => {
        if (!active) return;
        setSpaces(payload.items);
        setSupported(true);
      })
      .catch((cause: { status?: number }) => {
        if (!active || cause.status === 404 || cause.status === 405) return;
        setError(copy('暂时无法加载空间，请刷新重试。', 'Spaces could not be loaded. Refresh to try again.'));
      });
    return () => { active = false; };
  }, [currentSpace?.space_id, initialSpaces, locale, emptyState]);

  if ((!currentSpace && !emptyState) || (!supported && !error)) return null;

  function select(spaceId: string) {
    if (spaceId === currentSpace?.space_id) return;
    setError('');
    try {
      onSelect(spaceId);
    } catch {
      setError(copy('无法保存空间选择，请允许浏览器使用会话存储后重试。', 'Allow browser session storage to switch spaces.'));
    }
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!name.trim() || busy) return;
    setBusy(true);
    setError('');
    try {
      const payload = await apiPost<{ space: SpaceSummary }>('/api/spaces', { name: name.trim(), mode }, csrfToken);
      setSpaces((current) => [...(current ?? []), payload.space]);
      setCreating(false);
      setName('');
      select(payload.space.space_id);
    } catch {
      setError(copy('创建空间失败，请重试。', 'The space could not be created. Try again.'));
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className={`space-switcher${emptyState ? ' space-switcher-empty' : ''}`} open={emptyState || undefined} onKeyDown={(event) => { if (event.key === 'Escape' && !emptyState) event.currentTarget.open = false; }}>
      <summary aria-label={copy('切换空间', 'Switch space')} title={currentSpace?.name}>{currentSpace?.name ?? copy('选择空间', 'Choose a space')}</summary>
      <div className="space-switcher-panel">
      {supported ? (
        <>
          {spaces?.length ? <label className="space-select-label">
            <span>{copy('空间', 'Space')}</span>
            <select aria-label={copy('当前空间', 'Current space')} value={currentSpace?.space_id ?? ''} onChange={(event) => select(event.target.value)}>
              {!currentSpace ? <option value="" disabled>{copy('请选择', 'Select a space')}</option> : null}
              {spaces.map((space) => (
                <option key={space.space_id} value={space.space_id}>
                  {space.name} · {space.mode === 'team' ? copy('团队', 'Team') : copy('个人', 'Personal')}
                </option>
              ))}
            </select>
          </label> : <p>{copy('你还未加入任何空间。可以创建个人空间，或打开邀请链接加入团队。', 'You have not joined a space yet. Create a personal space or open an invitation link to join a team.')}</p>}
          {!emptyState ? <p>{copy('切换前请先保存未发送的内容。', 'Save any unsent work before switching spaces.')}</p> : null}
          <button type="button" className="space-create-trigger" aria-expanded={creating} onClick={() => { setCreating((value) => !value); setError(''); }}>
            {copy('新建空间', 'New space')}
          </button>
        </>
      ) : null}
      {creating ? (
        <form className="space-create-panel" onSubmit={create}>
          <strong>{copy('新建空间', 'New space')}</strong>
          <p>{copy('新空间初始仅你可用。邀请成员后，可按空间角色共享已接入的机器。', 'A new space is initially available only to you. Invite members to share its connected machines according to their space roles.')}</p>
          <label>
            {copy('空间名称', 'Space name')}
            <input aria-label={copy('空间名称', 'Space name')} autoFocus value={name} maxLength={120} required disabled={busy} onChange={(event) => setName(event.target.value)} />
          </label>
          <label>
            {copy('空间类型', 'Space type')}
            <select aria-label={copy('空间类型', 'Space type')} value={mode} disabled={busy} onChange={(event) => setMode(event.target.value as 'private' | 'team')}>
              <option value="private">{copy('个人', 'Personal')}</option>
              <option value="team">{copy('团队', 'Team')}</option>
            </select>
          </label>
          <div className="space-create-actions">
            <button type="button" disabled={busy} onClick={() => setCreating(false)}>{copy('取消', 'Cancel')}</button>
            <button type="submit" disabled={busy || !name.trim()}>{busy ? copy('正在创建…', 'Creating…') : copy('创建并进入', 'Create and open')}</button>
          </div>
        </form>
      ) : null}
      {error ? <p className="space-error" role="alert">{error}</p> : null}
      </div>
    </details>
  );
}
