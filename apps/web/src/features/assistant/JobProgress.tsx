import { useEffect, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { apiGet } from '../../api';
import { subscribeAccessLoss } from '../../accessRecovery';
import { pickLocale, type LocaleCode } from '../../i18n';
import './jobProgress.css';

export interface CommandReceipt {
  job_id: string;
  stage: string;
  reason: string | null;
  worker_name: string;
  worker_online: boolean;
  backend: string | null;
  milestones: { stage: string; at: string | null }[];
  last_observed_at: string | null;
}

const labels: Record<string, [string, string]> = {
  received: ['服务端已接收', 'Server received'], queued: ['等待执行', 'Queued'],
  claimed: ['电脑已领取', 'Computer claimed'], executing: ['执行端正在处理', 'Executor working'],
  awaiting_input: ['等待你处理', 'Needs your input'], returning_result: ['正在回传结果', 'Returning result'],
  delivered: ['已送达会话，等待结果', 'Delivered to session; awaiting result'],
  result_received: ['结果已返回', 'Result received'], failed: ['执行失败', 'Failed'], cancelled: ['已停止', 'Stopped'],
};
const reasons: Record<string, [string, string]> = {
  worker_offline: ['电脑离线，指令已保存；上线后会继续领取。', 'Computer offline. The saved command is waiting for it to reconnect.'],
  worker_queue: ['正在等待这台电脑的执行名额。', 'Waiting for an execution slot on this computer.'],
  session_busy: ['这个会话还在处理上一条指令。', 'This session is still handling the previous instruction.'],
  worker_disconnected: ['执行端连接中断，目前无法确认最新进展。', 'Connection lost. Current execution progress is unconfirmed.'],
  permission_required: ['打开任务，查看需要回答的问题或授权。', 'Open the task to answer its question or review its permission request.'],
};

export function ReceiptView({ receipt, locale, cloud = false }: { receipt: CommandReceipt; locale: LocaleCode; cloud?: boolean }) {
  const label = (stage: string) => pickLocale(locale, ...(labels[stage] ?? ['状态待确认', 'Status unconfirmed']));
  const reason = receipt.reason && reasons[receipt.reason];
  return <div className={`command-receipt stage-${receipt.stage}`}>
    <div className="command-receipt-heading" role="status"><strong>{label(receipt.stage)}</strong><span>{receipt.worker_name}{!cloud && receipt.backend ? ` · ${receipt.backend}` : ''}</span></div>
    {reason ? <p>{pickLocale(locale, ...reason)}</p> : null}
    <details><summary>{pickLocale(locale, '查看指令进度', 'Command progress')}</summary><ol>{receipt.milestones.map((item, index) => <li key={`${item.stage}-${index}`}><span>{label(item.stage)}</span>{item.at ? <time dateTime={item.at}>{new Date(item.at).toLocaleTimeString(locale)}</time> : null}</li>)}</ol><small>{pickLocale(locale, '回执', 'Receipt')} · {receipt.job_id}</small></details>
  </div>;
}

export function JobProgress({ jobId, spaceId, locale }: { jobId: string; spaceId: string; locale: LocaleCode }) {
  const [receipt, setReceipt] = useState<CommandReceipt | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    setReceipt(null); setUnavailable(false);
    const unsubscribe = subscribeAccessLoss(() => { stopped = true; controller.abort(); setReceipt(null); });
    const poll = async () => {
      let terminal = false;
      try {
        const next = await apiGet<CommandReceipt>(`/api/jobs/${encodeURIComponent(jobId)}/receipt`, { headers: { 'X-AgentHub-Space': spaceId }, signal: controller.signal });
        if (stopped) return;
        setReceipt((old) => JSON.stringify(old) === JSON.stringify(next) ? old : next); setUnavailable(false);
        terminal = ['result_received', 'delivered', 'failed', 'cancelled'].includes(next.stage);
      } catch (error) {
        if (stopped || controller.signal.aborted) return;
        if (error instanceof AgentHubApiError && [401, 403, 404, 410].includes(error.status)) {
          setReceipt(null); stopped = true;
        }
        setUnavailable(true);
      }
      if (!stopped && !terminal) timer = setTimeout(poll, document.hidden ? 10000 : 2000);
    };
    void poll();
    return () => { stopped = true; controller.abort(); clearTimeout(timer); unsubscribe(); };
  }, [jobId, spaceId]);
  return <div>{receipt?.job_id === jobId ? <ReceiptView receipt={receipt} locale={locale} /> : null}{unavailable ? <p className="command-receipt-notice" role="status">{pickLocale(locale, '暂时无法核对指令进度。', 'Command progress is temporarily unavailable.')}</p> : null}</div>;
}
