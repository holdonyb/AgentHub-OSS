import { pickLocale, type LocaleCode } from '../../i18n';
import { ReceiptView } from './JobProgress';
import type { AssistantWorkItem } from './assistantTypes';

export function ProjectWorkCard({ item, locale, onOpenWork, onOpenSession }: {
  item: AssistantWorkItem; locale: LocaleCode; onOpenWork?: (id: string) => void; onOpenSession: (id: string) => void;
}) {
  const t = (zh: string, en: string) => pickLocale(locale, zh, en);
  const labels: Record<string, string> = { not_started: t('等待开始', 'Waiting'), queued: t('已排队', 'Queued'),
    ready: t('等待执行者', 'Waiting for an executor'), leased: t('执行者已接手', 'Claimed'), running: t('正在执行', 'Running'),
    blocked: t('需要处理', 'Needs attention'), failed: t('执行失败', 'Failed'), cancelled: t('已停止', 'Stopped'), succeeded: t('执行完成', 'Execution completed') };
  return <section className="assistant-project-work" aria-label={item.title}>
    <strong>{item.title}</strong><p>{labels[item.execution_state] ?? t('等待更新', 'Awaiting update')} · {item.review_state === 'accepted' ? t('已验收', 'Accepted') : t('尚未验收', 'Not yet accepted')}</p>
    {item.control_state === 'paused' ? <p>{t('已暂停派发', 'Dispatch paused')}</p> : null}
    <details><summary>{t('查看执行步骤', 'View execution steps')} · {item.steps.length}</summary>
      {item.steps.map((step) => <div className="assistant-work-step" key={step.step_id}><strong>{step.title}</strong> · {labels[step.status] ?? t('等待更新', 'Awaiting update')}
        {step.receipt ? <ReceiptView receipt={step.receipt} locale={locale} /> : null}
        {step.session_id ? <button type="button" onClick={() => onOpenSession(step.session_id!)}>{t('查看执行过程', 'Open execution')}</button> : null}
      </div>)}
    </details>
    {onOpenWork ? <button type="button" onClick={() => onOpenWork(item.task_head_id)}>{t('打开任务、审查或返工', 'Open work, review or request changes')}</button> : null}
  </section>;
}
