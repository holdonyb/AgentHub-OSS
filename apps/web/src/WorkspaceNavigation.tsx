import { Activity, Bot, UsersRound, ChevronRight, FileText, Folder, MessageCircle, Monitor, Moon, Server, Settings2, Sun } from 'lucide-react';
import { pickLocale, type LocaleCode } from './i18n';
import type { ThemePreference } from './appearance';
import type { ReactNode } from 'react';

type WorkspaceMode = 'cockpit' | 'session' | 'workbench';
type UtilityView = 'files' | 'workers' | 'me';

export function WorkspaceNavigation({ mode, utility, locale, attention, online, total, preference, brandMark, disabled = false, onTeam, onAssistant, onMode, onUtility, onAppearance }: {
  mode: WorkspaceMode;
  utility: string;
  locale: LocaleCode;
  attention: number;
  online: number;
  total: number;
  preference: ThemePreference;
  brandMark: ReactNode;
  disabled?: boolean;
  onTeam?: () => void;
  onAssistant?: () => void;
  onMode(mode: WorkspaceMode): void;
  onUtility(view: UtilityView): void;
  onAppearance(theme: ThemePreference): void;
}) {
  const utilities = ['files', 'workers', 'me'];
  const activeUtility = mode === 'session' && utilities.includes(utility) ? utility : null;
  return (
    <aside className="workspace-navigation" aria-label={pickLocale(locale, '主导航', 'Main navigation')}>
      <div className="navigation-brand"><span className="navigation-brand-mark" aria-hidden="true">{brandMark}</span><span>AgentHub<small>{pickLocale(locale, 'Agent 协作工作区', 'Your agent workspace')}</small></span></div>
      <span className="navigation-caption">{pickLocale(locale, '工作区', 'Workspace')}</span>
      <div className="app-mode-switch" role="group" aria-label="AgentHub mode">
        {([
          ['cockpit', Activity, pickLocale(locale, '运行总览', 'Runtime')],
          ['session', MessageCircle, pickLocale(locale, '会话', 'Sessions')],
          ['workbench', FileText, pickLocale(locale, '任务工作台', 'Workbench')],
        ] as const).map(([key, Icon, label]) => <button key={key} type="button" disabled={disabled} className={mode === key && !activeUtility ? 'selected' : ''} aria-label={label} aria-pressed={mode === key && !activeUtility} onClick={() => onMode(key)}><Icon size={18} /><span>{label}</span>{key === 'cockpit' && attention > 0 ? <em>{attention}</em> : null}</button>)}
      </div>
      <span className="navigation-caption navigation-tools-caption">{pickLocale(locale, '管理', 'Manage')}</span>
      <nav className="navigation-utilities">
        {onTeam ? <button type="button" disabled={disabled} aria-label={pickLocale(locale, '团队', 'Team')} title={pickLocale(locale, '团队', 'Team')} onClick={onTeam}><UsersRound size={18} /><span>{pickLocale(locale, '团队', 'Team')}</span></button> : null}
        {onAssistant ? <button type="button" disabled={disabled} aria-label={pickLocale(locale, '管家', 'Assistant')} title={pickLocale(locale, '管家', 'Assistant')} onClick={onAssistant}><Bot size={18} /><span>{pickLocale(locale, '管家', 'Assistant')}</span></button> : null}
        {([
          ['files', Folder, pickLocale(locale, '文件', 'Files')],
          ['workers', Server, pickLocale(locale, '节点', 'Workers')],
          ['me', Settings2, pickLocale(locale, '设置', 'Settings')],
        ] as const).map(([key, Icon, label]) => <button key={key} type="button" disabled={disabled} aria-label={label} title={label} className={activeUtility === key ? 'selected' : ''} aria-current={activeUtility === key ? 'page' : undefined} onClick={() => onUtility(key)}><Icon size={18} /><span>{label}</span></button>)}
      </nav>
      <div className="navigation-footer">
        <button className="navigation-health" aria-label={pickLocale(locale, '查看在线节点', 'View online workers')} title={pickLocale(locale, '查看在线节点', 'View online workers')} type="button" disabled={disabled} onClick={() => onUtility('workers')}><span className={`status-dot ${online > 0 ? 'status-good' : 'status-muted'}`} /><span>{pickLocale(locale, `${online} / ${total} 节点在线`, `${online} / ${total} workers online`)}</span><ChevronRight size={14} /></button>
        <div className="appearance-control" role="group" aria-label={pickLocale(locale, '外观模式', 'Appearance mode')}>
          {([
            ['light', Sun, pickLocale(locale, '浅色', 'Light')],
            ['dark', Moon, pickLocale(locale, '深色', 'Dark')],
            ['system', Monitor, pickLocale(locale, '跟随系统', 'System')],
          ] as const).map(([value, Icon, label]) => <button key={value} type="button" aria-label={label} title={label} aria-pressed={preference === value} className={preference === value ? 'selected' : ''} onClick={() => onAppearance(value)}><Icon size={16} /></button>)}
        </div>
      </div>
    </aside>
  );
}
