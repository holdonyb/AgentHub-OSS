import { ClipboardCheck, Clock3 } from 'lucide-react';
import type { WorkTaskDetailV2 } from '@agenthub/protocol';
import { pickLocale, type LocaleCode } from '../../i18n';
import { buildCriterionEvidence } from './workOsModel';

export function WorkContractSummary({ detail, locale }: { detail: WorkTaskDetailV2; locale: LocaleCode }) {
  const criteria = buildCriterionEvidence(detail);
  return <article className="work-contract-summary">
    <p className="work-contract-summary__state"><Clock3 aria-hidden="true" />{pickLocale(locale, '工作约定已保存，尚未开始执行。', 'Work Contract saved. Execution has not started.', '工作約定已儲存，尚未開始執行。')}</p>
    <section><h2>{pickLocale(locale, '工作目标', 'Work objective', '工作目標')}</h2><p>{detail.task.brief_markdown}</p></section>
    <section><h2><ClipboardCheck aria-hidden="true" />{pickLocale(locale, '验收条件', 'Acceptance criteria', '驗收條件')}</h2>
      <ol>{criteria.map((criterion) => <li key={criterion.key}>{criterion.label}</li>)}</ol>
    </section>
    <p className="work-contract-summary__next">{pickLocale(locale, '执行计划尚未建立。步骤、Agent 分配和交付证据会在执行准备完成后显示。', 'No execution plan yet. Steps, Agent assignments and delivery evidence will appear when execution is prepared.', '執行計畫尚未建立。步驟、Agent 分配和交付證據會在執行準備完成後顯示。')}</p>
  </article>;
}
