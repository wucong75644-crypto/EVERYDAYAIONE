import { useRef, useState } from 'react';
import toast from 'react-hot-toast';
import {
  controlDetailExecution, detailHistory, type ExecutionAction, type HistoryPage,
} from '../../services/detailProject';
import type { DetailGroup } from '../../types/detailPage';
import { Button } from '../ui/Button';

const labels = {pause: '暂停本组', resume: '恢复本组', terminate: '终止本组'};
const warnings = {
  pause: '暂停后不再批准新请求。已预约的调用仍可能发出，已受理的任务会继续结算。',
  resume: '恢复会允许本组继续执行，可能产生新的模型调用和费用。请先核对原任务。',
  terminate: '终止后本组无法恢复。已完成的结果会保留，已预约的调用仍可能发出，已受理的任务继续结算。',
};
const statusNames: Record<string, string> = {
  completed: '完成', failed: '失败', uncertain: '结果待确认', validation_failed: '校验未通过',
  rejected: '未受理', started: '已预约',
};

export function DetailExecutionControls({group, project, readOnly, refresh}: {
  group: DetailGroup; project: string; readOnly: boolean; refresh: () => void;
}) {
  const [confirm, setConfirm] = useState<ExecutionAction | null>(null);
  const [busy, setBusy] = useState(false);
  const [page, setPage] = useState<{kind: 'windows' | 'stages'; data: HistoryPage} | null>(null);
  const ids = useRef(new Map<ExecutionAction, string>());
  const guard = group.execution_guard;
  const run = group.run_id;
  if (!guard || !run) return null;
  const finished = group.status === 'cancelled' || (group.status === 'ready' &&
    group.count > 0 && new Set(group.tasks.filter(t => t.status === 'completed').map(t => t.item_id)).size === group.count);
  const changeable = ['planning', 'failed', 'ready'].includes(group.status) && !readOnly && !finished && guard.state !== 'terminated';
  const canResume = !guard.unresolved && guard.reason !== 'ECOM_PLAN_EXECUTION_UNCERTAIN';
  async function execute(action: ExecutionAction, run_id: string, expected_epoch: number) {
    if (busy) return;
    setBusy(true);
    if (!ids.current.has(action)) ids.current.set(action, crypto.randomUUID());
    try {
      await controlDetailExecution(project, group.plan_id, {
        action, run_id, expected_epoch, request_id: ids.current.get(action)!,
      });
      setConfirm(null);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : '操作结果待确认，请刷新查看');
    } finally {
      setBusy(false);
      refresh();
    }
  }
  async function load(kind: 'windows' | 'stages', before?: number) {
    setBusy(true);
    try { setPage({kind, data: await detailHistory(project, group.plan_id, kind, before)}); }
    catch { toast.error('暂时无法读取历史，请稍后重试'); }
    finally { setBusy(false); }
  }
  return <div className="mb-4 space-y-2 text-sm">
    <div className="flex flex-wrap items-center gap-3">
      {changeable && (guard.state === 'active' ?
        <Button size="sm" variant="secondary" disabled={busy} onClick={() => setConfirm('pause')}>暂停本组</Button>
        : <>
          {canResume && <Button size="sm" variant="secondary" disabled={busy} onClick={() => setConfirm('resume')}>恢复本组</Button>}
          <button type="button" disabled={busy} onClick={() => setConfirm('terminate')}>终止本组</button>
        </>)}
      <button type="button" disabled={busy} onClick={() => void load('stages')}>阶段记录</button>
      <button type="button" disabled={busy} onClick={() => void load('windows')}>恢复历史</button>
    </div>
    {changeable && confirm && <div role="group" aria-label={labels[confirm]} className="rounded-xl bg-[var(--s-surface-secondary)] p-3">
      <p>{warnings[confirm]}</p>
      <div className="mt-2 flex gap-4">
        <button type="button" disabled={busy} onClick={() => setConfirm(null)}>取消</button>
        <button type="button" disabled={busy} className="text-[var(--s-accent)]"
          onClick={() => void execute(confirm, run, guard.epoch)}>确认{labels[confirm]}</button>
      </div>
    </div>}
    {page && <section aria-label="执行记录" className="rounded-xl bg-[var(--s-surface-secondary)] p-3">
      <div className="flex justify-between">
        <strong>{page.kind === 'stages' ? '阶段记录' : '恢复历史'} · 共 {page.data.total} 条</strong>
        <button type="button" disabled={busy} onClick={() => setPage(null)}>收起记录</button>
      </div>
      <ol className="mt-2 max-h-56 overflow-y-auto break-all">
        {page.data.items.map(item => <li key={item.ordinal} className="py-1">
          #{item.ordinal} · {page.kind === 'windows' ? `执行预约 ${item.attempt_count ?? 0} 次`
            : `阶段 ${item.stage ?? '—'} · ${statusNames[item.status ?? ''] ?? '已记录'} ${item.code ?? ''}`}
        </li>)}
      </ol>
      {page.data.next_before != null && <button type="button" disabled={busy}
        onClick={() => void load(page.kind, page.data.next_before!)}>查看更早记录</button>}
    </section>}
  </div>;
}
