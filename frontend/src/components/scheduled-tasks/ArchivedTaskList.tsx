import { useEffect, useState } from 'react';
import { ArrowLeft, ChevronDown, ChevronRight } from 'lucide-react';
import { scheduledTaskService } from '../../services/scheduledTask';
import { useAuthStore } from '../../stores/useAuthStore';
import { useScheduledTaskStore } from '../../stores/useScheduledTaskStore';
import type { ArchivedRun, ArchivedTask } from '../../types/scheduledTask';
import { RunRow } from './TaskRunHistory';

// 归档只读摘要不能复用活动任务的正文缓存。切换身份、范围或折叠时丢弃响应。
function ArchivedHistory({ task }: { task: ArchivedTask }) {
  const [runs, setRuns] = useState<ArchivedRun[]>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    scheduledTaskService.listRuns(task.id).then((rows) => {
      if (!active) return;
      const summaries = rows.filter((row): row is ArchivedRun =>
        row.task_id === task.id && 'archived_at' in row && !!row.archived_at);
      if (summaries.length !== rows.length) setFailed(true);
      else setRuns(summaries);
    }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [task.id]);
  if (failed) return <p role="alert">无法读取执行历史，请重新打开查看。</p>;
  if (!runs) return <p role="status">正在读取执行历史…</p>;
  if (!runs.length) return <p>暂无执行记录</p>;
  return <>{runs.map((run) => <RunRow key={run.id} run={run} />)}</>;
}

function ArchiveRows({ view, dept }: { view: 'default' | 'mine' | 'dept'; dept: string | null }) {
  const [tasks, setTasks] = useState<ArchivedTask[]>();
  const [failed, setFailed] = useState(false);
  const [expanded, setExpanded] = useState<string | null>(null);
  useEffect(() => {
    let active = true;
    scheduledTaskService.listArchived(view, dept || undefined)
      .then((rows) => { if (active) setTasks(rows); })
      .catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [view, dept]);
  if (failed) return <p role="alert">无法读取已删除任务，请重新打开查看。</p>;
  if (!tasks) return <p role="status">正在读取已删除任务…</p>;
  if (!tasks.length) return <p>当前范围内没有已删除的任务</p>;
  return tasks.map((task) => {
    const open = task.id === expanded;
    const Icon = open ? ChevronDown : ChevronRight;
    return (
      <section key={task.id} className="rounded-lg border border-[var(--s-border-default)]">
        <button type="button" className="flex w-full items-center gap-2 p-3 text-left hover:bg-[var(--s-hover)]"
          aria-expanded={open} onClick={() => setExpanded(open ? null : task.id)}>
          <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span className="min-w-0">
            <span className="block break-words text-sm font-medium text-[var(--s-text-primary)]">{task.name}</span>
            <span>{new Date(task.archived_at).toLocaleString('zh-CN')} 删除 · 执行 {task.run_count} 次</span>
          </span>
        </button>
        {open && <div className="border-t border-[var(--s-border-default)] p-2"><ArchivedHistory task={task} /></div>}
      </section>
    );
  });
}

export function ArchivedTaskList({ onBack }: { onBack: () => void }) {
  const userId = useAuthStore((s) => s.user?.id);
  const orgId = useAuthStore((s) => s.currentOrgId);
  const view = useScheduledTaskStore((s) => s.viewMode);
  const dept = useScheduledTaskStore((s) => s.viewDeptId);
  return (
    <>
      <div className="flex items-center gap-2 border-b border-[var(--s-border-default)] px-4 py-3">
        <button type="button" onClick={onBack} aria-label="返回任务列表" className="rounded p-1 hover:bg-[var(--s-hover)]">
          <ArrowLeft className="h-4 w-4" />
        </button>
        <h2 className="text-sm font-medium text-[var(--s-text-primary)]">已删除</h2>
      </div>
      <div className="flex-1 space-y-3 overflow-y-auto px-4 py-3 text-xs text-[var(--s-text-secondary)]">
        <p>任务已停止，无法恢复。展开查看最近 20 次执行的摘要。</p>
        <ArchiveRows view={view} dept={dept} key={JSON.stringify([userId, orgId, view, dept])} />
      </div>
    </>
  );
}
