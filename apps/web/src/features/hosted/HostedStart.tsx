import { useEffect, useId, useRef } from 'react';
import { ArrowRight, Cloud } from 'lucide-react';
import { pickLocale, type LocaleCode } from '../../i18n';
import { CloudRuntimeBar } from './CloudRuntimeBar';
import { useHostedRuntime } from './useHostedRuntime';
import './hosted.css';

interface HostedScope {
  locale: LocaleCode;
  spaceId: string;
  csrfToken: string;
  /** The server reports usage for hosted members. */
  usageEnabled: boolean;
  canOperate: boolean;
}

export function hostedTaskSuggestions(locale: LocaleCode): string[] {
  return [
    pickLocale(locale, '写一个把 CSV 文件转成 Markdown 表格的小脚本，并说明用法。', 'Write a small script that converts a CSV file into a Markdown table, and explain how to use it.'),
    pickLocale(locale, '把下面的需求拆成可以逐项完成的任务清单：', 'Break the following requirement into a checklist of tasks that can be completed one by one:'),
  ];
}

/** Landing surface for a hosted member without sessions: one clear way to hand over work. */
export function HostedStart({ locale, spaceId, csrfToken, usageEnabled, canOperate, covered = false, onStart }: HostedScope & {
  /** Another surface is on top and already shows the machine, so this one stops reading. */
  covered?: boolean;
  onStart: (text?: string) => void;
}) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const headingId = useId();
  const runtime = useHostedRuntime({ enabled: true, usageEnabled, spaceId, csrfToken, visible: !covered });
  const { refresh } = runtime;
  const wasCovered = useRef(covered);
  useEffect(() => {
    // Coming back into view, the machine may have started or stopped in the meantime.
    if (wasCovered.current && !covered) void refresh();
    wasCovered.current = covered;
  }, [covered, refresh]);
  return (
    <div className="hosted-start-pane">
      <section className="hosted-start" aria-labelledby={headingId}>
        <span className="hosted-start-eyebrow"><Cloud size={14} aria-hidden="true" />{t('云端执行', 'Cloud execution')}</span>
        <h2 id={headingId}>{t('把工作交给云端执行机', 'Hand your work to a cloud machine')}</h2>
        <p className="hosted-start-lead">{t('直接描述要完成的事。发送后，执行机按需启动并开始处理，无需安装客户端或自建 Worker。', 'Describe what you want done. After you send it, a machine starts on demand and gets to work. There is no client to install and no worker to set up.')}</p>
        <ul className="hosted-start-facts">
          <li>{t('发送任务时才会启动执行机，浏览页面不会占用资源。', 'A machine starts only when you send a task. Browsing never uses resources.')}</li>
          <li>{t('空闲后自动关停，再次使用时恢复。', 'It stops when idle and resumes when you return.')}</li>
          <li>{t('云端执行机不会读取你电脑上的文件；需要处理本地项目时，再连接自己的电脑并明确授权。', 'The cloud machine never reads files on your computer. To work on a local project, connect your own computer and grant access explicitly.')}</li>
        </ul>
        <div className="hosted-start-actions">
          <button type="button" className="hosted-start-primary" disabled={!canOperate} onClick={() => onStart()}>
            {t('开始一项工作', 'Start a task')}
            <ArrowRight size={16} aria-hidden="true" />
          </button>
          {!canOperate ? <small>{t('当前角色只能查看。需要发起任务时，请联系空间管理员调整权限。', 'Your role is view-only. Ask your space administrator for permission to start tasks.')}</small> : null}
        </div>
        {canOperate ? (
          <div className="hosted-start-suggestions" role="group" aria-label={t('可以这样开始', 'Ways to start')}>
            {hostedTaskSuggestions(locale).map((suggestion) => (
              <button type="button" key={suggestion} onClick={() => onStart(suggestion)}>{suggestion}</button>
            ))}
          </div>
        ) : null}
        <CloudRuntimeBar locale={locale} runtime={runtime} canOperate={canOperate} />
      </section>
    </div>
  );
}

/** Compact entry shown in an empty session list, where the landing card is out of view on phones. */
export function HostedStartLink({ locale, canOperate, onStart }: { locale: LocaleCode; canOperate: boolean; onStart: () => void }) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  return (
    <div className="hosted-start-inline">
      <p>{t('可以直接把工作交给云端执行机，无需安装或配置。', 'Hand your work to a cloud machine. Nothing to install or configure.')}</p>
      <button type="button" disabled={!canOperate} onClick={onStart}>
        <Cloud size={15} aria-hidden="true" />
        {t('交给云端执行机', 'Use a cloud machine')}
      </button>
    </div>
  );
}

/** Settings card where a member can check usage and stop their machine at any time. */
export function HostedAccountCard({ locale, spaceId, csrfToken, usageEnabled, canOperate }: HostedScope) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const runtime = useHostedRuntime({ enabled: true, usageEnabled, spaceId, csrfToken, visible: true });
  return (
    <div className="mobile-panel-card hosted-account-card">
      <strong>{t('云端执行与用量', 'Cloud execution and usage')}</strong>
      <p>{t('执行机按需启动、空闲关停。用量由服务端记录，可随时在这里核对。', 'Machines start on demand and stop when idle. Usage is recorded by the server and can be checked here anytime.')}</p>
      <CloudRuntimeBar locale={locale} runtime={runtime} canOperate={canOperate} />
    </div>
  );
}
