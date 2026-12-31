import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { ArchivedTaskList } from '../ArchivedTaskList';
import { scheduledTaskService } from '../../../services/scheduledTask';
import type { ArchivedRun, ArchivedTask, TaskRun } from '../../../types/scheduledTask';

const auth = vi.hoisted(() => ({ user: { id: 'u1' }, currentOrgId: 'org1' }));
vi.mock('../../../stores/useAuthStore', () => ({ useAuthStore: (select: (s: typeof auth) => unknown) => select(auth) }));
vi.mock('../../../stores/useScheduledTaskStore', () => ({
  useScheduledTaskStore: (select: (s: object) => unknown) => select({
    viewMode: 'dept', viewDeptId: 'd1', runs: { old: [{ result_text: '活动缓存' }] },
  }),
}));
vi.mock('../../../services/scheduledTask', () => ({ scheduledTaskService: { listArchived: vi.fn(), listRuns: vi.fn() } }));
vi.mock('../../chat/message/ChartBlock', () => ({ default: () => null }));
vi.mock('../../chat/media/FileCard', () => ({ default: () => null }));

const archivedAt = '2026-12-29T10:00:00Z';
const task: ArchivedTask = { id: 'old', name: '日报', archived_at: archivedAt, run_count: 1 };
const run: ArchivedRun = {
  id: 'r1', task_id: task.id, archived_at: archivedAt, status: 'success',
  started_at: '2026-12-27T01:23:45Z', credits_used: 3, push_status: 'unknown',
};
beforeEach(() => {
  vi.resetAllMocks();
  auth.currentOrgId = 'org1';
  vi.mocked(scheduledTaskService.listArchived).mockResolvedValue([task]);
});

it('shows only archived summaries for the selected task and never reuses live bodies', async () => {
  const row = { ...run, result_text: '完整正文', result_files: [{ name: '旧附件', url: '/old' }] };
  vi.mocked(scheduledTaskService.listRuns).mockResolvedValue([row]);
  const onBack = vi.fn();
  render(<ArchivedTaskList onBack={onBack} />);
  fireEvent.click(await screen.findByRole('button', { name: /日报/ }));
  expect(scheduledTaskService.listArchived).toHaveBeenCalledWith('dept', 'd1');
  expect(scheduledTaskService.listRuns).toHaveBeenCalledWith(task.id);
  expect(await screen.findByText('通知结果待核实')).toBeVisible();
  expect(screen.getByText('3 积分')).toBeVisible();
  expect(screen.queryByText(/旧附件|活动缓存|完整正文/)).toBeNull();
  expect(screen.queryByRole('button', { name: /^(编辑|恢复|立即执行|删除)$/ })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '返回任务列表' }));
  expect(onBack).toHaveBeenCalledOnce();
});

it('discards a late response after an organization switch', async () => {
  let finish!: (runs: ArchivedRun[]) => void;
  vi.mocked(scheduledTaskService.listRuns).mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  const { rerender } = render(<ArchivedTaskList onBack={vi.fn()} />);
  fireEvent.click(await screen.findByRole('button', { name: /日报/ }));
  vi.mocked(scheduledTaskService.listArchived).mockResolvedValue([]);
  auth.currentOrgId = 'org2';
  rerender(<ArchivedTaskList onBack={vi.fn()} />);
  await act(async () => finish([run]));
  expect(await screen.findByText('当前范围内没有已删除的任务')).toBeVisible();
  expect(screen.queryByText(/日报|3 积分/)).toBeNull();
});

it.each([{ task_id: 'other' }, { archived_at: undefined }])('refuses unrelated or unmarked runs %o', async (patch) => {
  vi.mocked(scheduledTaskService.listRuns).mockResolvedValue([{ ...run, ...patch } as TaskRun | ArchivedRun]);
  render(<ArchivedTaskList onBack={vi.fn()} />);
  fireEvent.click(await screen.findByRole('button', { name: /日报/ }));
  expect(await screen.findByRole('alert')).toHaveTextContent('无法读取执行历史');
  expect(screen.queryByText('3 积分')).toBeNull();
});
