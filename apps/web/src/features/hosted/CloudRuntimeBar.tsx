import { useEffect, useState } from 'react';
import { Cloud, Power, RefreshCw } from 'lucide-react';
import { pickLocale, type LocaleCode } from '../../i18n';
import {
  cloudMachineStoppable,
  cloudPhase,
  parseServerTime,
  quotaView,
  type CloudLease,
  type CloudPhase,
  type HostedUsage,
} from './hostedApi';
import type { HostedRuntime } from './useHostedRuntime';
import './hosted.css';

function futureTime(value: string | null | undefined): Date | null {
  const date = parseServerTime(value);
  return date && date.getTime() > Date.now() ? date : null;
}

function clock(date: Date, locale: LocaleCode) {
  return date.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit' });
}

function dayAndClock(date: Date, locale: LocaleCode) {
  return date.toLocaleString(locale, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

export function cloudPhaseLabel(phase: CloudPhase, locale: LocaleCode): string {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  switch (phase) {
    case 'starting': return t('正在启动', 'Starting');
    case 'ready': return t('已就绪', 'Ready');
    case 'idle': return t('空闲中', 'Idle');
    case 'stopping': return t('正在关停', 'Stopping');
    case 'stopped': return t('已关停', 'Stopped');
    case 'reclaiming': return t('正在回收', 'Reclaiming');
    case 'reclaimed': return t('已回收', 'Reclaimed');
    case 'failed': return t('启动未成功', 'Could not start');
    case 'unavailable': return t('尚未开通', 'Not available');
    default: return t('待命', 'Standing by');
  }
}

export function cloudPhaseDetail(phase: CloudPhase, lease: CloudLease | null, locale: LocaleCode): string {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const timedOut = /timed out/i.test(lease?.last_error ?? '');
  switch (phase) {
    case 'starting':
      return t('首次启动通常需要几分钟。任务已保存，就绪后会自动开始。', 'The first start usually takes a few minutes. Your task is saved and begins as soon as the machine is ready.');
    case 'ready': {
      const idleAt = futureTime(lease?.idle_deadline);
      return idleAt
        ? t(`可以直接发送任务。持续空闲到 ${clock(idleAt, locale)} 会自动关停。`, `Ready for tasks. It stops automatically if it stays idle until ${clock(idleAt, locale)}.`)
        : t('可以直接发送任务。空闲一段时间后会自动关停。', 'Ready for tasks. It stops automatically after a period of inactivity.');
    }
    case 'idle':
      return t('可以直接发送任务；继续空闲会自动关停。', 'Ready for tasks. It stops automatically if it stays idle.');
    case 'stopping':
      return t('正在关停执行机。关停后会暂时保留工作环境。', 'The machine is stopping. Its environment will be kept temporarily.');
    case 'reclaiming':
      return t('正在删除执行机和临时磁盘。回收后会释放名额。', 'The machine and its temporary disk are being deleted. The slot will be released when cleanup finishes.');
    case 'stopped': {
      const keptUntil = futureTime(lease?.retention_deadline);
      return keptUntil
        ? t(`再次发送任务时自动恢复。工作环境保留到 ${dayAndClock(keptUntil, locale)}，到期后回收。`, `It resumes when you send a task. The environment is kept until ${dayAndClock(keptUntil, locale)}, then reclaimed.`)
        : t('再次发送任务时自动恢复。', 'It resumes when you send a task.');
    }
    case 'reclaimed':
      return timedOut
        ? t('上次启动超时，已自动回收。再次发送任务时会重新创建。', 'The last start timed out and the machine was reclaimed. A new one is created when you send a task.')
        : t('执行机已回收，不再占用资源。再次发送任务时会重新创建。', 'The machine was reclaimed and no longer uses resources. A new one is created when you send a task.');
    case 'failed':
      return t('重新发送任务即可再试；若多次失败，请联系空间管理员。', 'Send the task again to retry. If it keeps failing, contact your space administrator.');
    case 'unavailable':
      return t('云端执行环境暂不可用。请联系空间管理员，或改用已连接的电脑。', 'Cloud execution is not available. Contact your space administrator or use a connected computer.');
    default:
      return t('发送任务时自动启动，无需安装或配置。', 'It starts when you send a task. Nothing to install or configure.');
  }
}

function UsageSummary({ usage, locale }: { usage: HostedUsage; locale: LocaleCode }) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const quota = quotaView(usage);
  const used = Math.min(usage.turns_used, usage.turn_limit);
  const percent = quota.turnsLimited ? Math.round((used / usage.turn_limit) * 100) : 0;
  return (
    <dl className="cloud-usage">
      <div>
        <dt>{t('任务用量', 'Task usage')}</dt>
        <dd>
          <span>{quota.turnsLimited
            ? t(`${usage.turns_used} / ${usage.turn_limit} 轮`, `${usage.turns_used} / ${usage.turn_limit} turns`)
            : t(`已用 ${usage.turns_used} 轮`, `${usage.turns_used} turns used`)}</span>
          {quota.turnsLimited ? (
            <span
              className={`cloud-meter ${quota.turnsExhausted ? 'is-full' : quota.turnsLow ? 'is-low' : ''}`}
              role="progressbar"
              aria-label={t('任务用量', 'Task usage')}
              aria-valuemin={0}
              aria-valuemax={usage.turn_limit}
              aria-valuenow={used}
            >
              <span style={{ width: `${percent}%` }} />
            </span>
          ) : null}
        </dd>
      </div>
      <div>
        <dt>{t('云机名额', 'Machine slots')}</dt>
        <dd>
          <span>{quota.machinesLimited
            ? t(`${usage.active_machines} / ${usage.machine_limit} 个已占用`, `${usage.active_machines} / ${usage.machine_limit} in use`)
            : t(`${usage.active_machines} 个已占用`, `${usage.active_machines} in use`)}</span>
        </dd>
      </div>
    </dl>
  );
}

export function CloudRuntimeBar({ locale, runtime, canOperate, busy = false }: {
  locale: LocaleCode;
  runtime: HostedRuntime;
  canOperate: boolean;
  /** A task is currently using the machine, so stopping it needs confirmation. */
  busy?: boolean;
}) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const [confirming, setConfirming] = useState(false);
  const phase = cloudPhase(runtime.snapshot);
  const lease = runtime.snapshot?.lease ?? null;
  const quota = quotaView(runtime.usage);
  const stoppable = canOperate && runtime.loaded && cloudMachineStoppable(phase);
  useEffect(() => {
    if (!stoppable) setConfirming(false);
  }, [stoppable]);

  const requestStop = () => {
    if (runtime.stopping) return;
    if (busy && !confirming) { setConfirming(true); return; }
    setConfirming(false);
    void runtime.stop();
  };

  return (
    <section className={`cloud-bar phase-${runtime.loaded ? phase : 'loading'}`} aria-label={t('云端执行机', 'Cloud machine')}>
      <div className="cloud-bar-main">
        <span className="cloud-bar-icon" aria-hidden="true"><Cloud size={17} /></span>
        <div className="cloud-bar-status" role="status" aria-live="polite">
          {runtime.loaded ? (
            <>
              <strong>{t('云端执行机', 'Cloud machine')} · {cloudPhaseLabel(phase, locale)}</strong>
              <p>{cloudPhaseDetail(phase, lease, locale)}</p>
            </>
          ) : (
            <>
              <strong>{t('云端执行机', 'Cloud machine')}</strong>
              <p>{runtime.stale
                ? t('暂时无法获取执行机状态，可以稍后刷新。', 'The machine status is unavailable right now. Refresh in a moment.')
                : t('正在确认执行机状态…', 'Checking the machine status…')}</p>
            </>
          )}
        </div>
        <div className="cloud-bar-actions">
          {stoppable && !confirming ? (
            <button type="button" className="cloud-bar-button" disabled={runtime.stopping} onClick={requestStop}>
              <Power size={14} />
              {runtime.stopping ? t('正在关停…', 'Stopping…') : t('关停云机', 'Stop machine')}
            </button>
          ) : null}
          <button
            type="button"
            className="cloud-bar-button is-icon"
            aria-label={t('刷新云机状态', 'Refresh machine status')}
            title={t('刷新云机状态', 'Refresh machine status')}
            onClick={() => void runtime.refresh()}
          >
            <RefreshCw size={14} />
          </button>
        </div>
      </div>
      {stoppable && confirming ? (
        <div className="cloud-bar-confirm" role="group" aria-label={t('确认关停云机', 'Confirm stopping the machine')}>
          <p>{t('当前任务正在这台执行机上运行，关停会中断它。', 'A task is running on this machine. Stopping it interrupts the task.')}</p>
          <button type="button" className="cloud-bar-button is-danger" disabled={runtime.stopping} onClick={requestStop}>{t('确认关停', 'Stop anyway')}</button>
          <button type="button" className="cloud-bar-button" onClick={() => setConfirming(false)}>{t('继续运行', 'Keep running')}</button>
        </div>
      ) : null}
      {runtime.stopFailed ? <p className="cloud-notice is-blocking" role="alert">{t('执行机暂时无法关停，请稍后重试。', 'The machine could not be stopped. Try again shortly.')}</p> : null}
      {runtime.loaded && runtime.stale ? <p className="cloud-notice">{t('状态暂时无法更新，稍后会自动重试。', 'Status could not be updated and will retry automatically.')}</p> : null}
      {runtime.usage ? <UsageSummary usage={runtime.usage} locale={locale} /> : null}
      {quota.turnsExhausted ? (
        <p className="cloud-notice is-blocking" role="status">{t('任务额度已用完，暂时无法发起新的云端任务。额度恢复后即可继续；如需调整，请联系空间管理员。', 'The task allowance is used up, so new cloud tasks cannot start. You can continue once it is restored; contact your space administrator to adjust it.')}</p>
      ) : quota.turnsLow ? (
        <p className="cloud-notice" role="status">{t(`任务额度还剩 ${quota.turnsRemaining} 轮。`, `${quota.turnsRemaining} turns left in the task allowance.`)}</p>
      ) : null}
      {quota.machinesFull && runtime.loaded && (phase === 'standby' || phase === 'reclaimed') && (!lease || lease.lifecycle_state === 'deleted') ? (
        <p className="cloud-notice" role="status">{t('云端执行机名额已满，已有执行机回收后可再试。', 'All cloud machine slots are in use. Try again once a machine has been reclaimed.')}</p>
      ) : null}
    </section>
  );
}
