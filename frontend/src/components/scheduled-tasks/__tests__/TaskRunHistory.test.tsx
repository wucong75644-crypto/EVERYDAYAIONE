import { act, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { TaskRun } from '../../../types/scheduledTask';
import { TaskRunHistory } from '../TaskRunHistory';

const state = vi.hoisted(() => ({
  tasks: [{ id: 't1', status: 'running' }],
  runs: {} as Record<string, TaskRun[]>,
  fetchRuns: vi.fn().mockResolvedValue(undefined),
  fetchTasks: vi.fn().mockResolvedValue(undefined),
}));
vi.mock('../../../stores/useScheduledTaskStore', () => ({
  useScheduledTaskStore: (select: (s: typeof state) => unknown) => select(state),
}));
vi.mock('../../chat/message/ChartBlock', () => ({ default: ({ title }: { title: string }) => <div>图表:{title}</div> }));
vi.mock('../../chat/media/FileCard', () => ({ default: ({ files }: { files: { url: string; name: string }[] }) => <a href={files[0].url}>{files[0].name}</a> }));

beforeEach(() => {
  vi.clearAllMocks();
  state.tasks = [{ id: 't1', status: 'running' }];
  state.runs = {};
});
afterEach(() => vi.useRealTimers());

it('shows stored summary, table, chart and download without treating all payloads as files', () => {
  state.tasks[0].status = 'paused';
  state.runs.t1 = [{ id: 'r1', task_id: 't1', org_id: 'o1', status: 'success', started_at: new Date().toISOString(), credits_used: 1, tokens_used: 10,
    result_summary: '按平台汇总完成', content_blocks: [
      { type: 'table', title: '平台订单', columns: ['平台', '数量'], rows: [{ 平台: '测试商城', 数量: 12 }] },
      { type: 'chart', title: '平台分布', option: {} },
      { type: 'file', url: '/report.csv', name: 'report.csv', mime_type: 'text/csv' },
    ],
  }];
  render(<TaskRunHistory taskId="t1" />);
  expect(screen.getByText('按平台汇总完成')).toBeVisible();
  expect(screen.getByRole('cell', { name: '测试商城' })).toBeVisible();
  expect(screen.getByText('图表:平台分布')).toBeVisible();
  expect(screen.getByRole('link', { name: 'report.csv' })).toHaveAttribute('href', '/report.csv');
  expect(screen.queryByText(/已启用/)).not.toBeInTheDocument();
});

it('recovers a missed completion event by polling while running and stops after completion/unmount', async () => {
  vi.useFakeTimers();
  const { rerender, unmount } = render(<TaskRunHistory taskId="t1" />);
  expect(state.fetchRuns).toHaveBeenCalledWith('t1');
  await act(() => vi.advanceTimersByTimeAsync(5000));
  expect(state.fetchRuns).toHaveBeenCalledTimes(2);
  expect(state.fetchTasks).toHaveBeenCalledWith({ quiet: true });
  state.tasks[0].status = 'paused';
  state.runs.t1 = [];
  rerender(<TaskRunHistory taskId="t1" />);
  await act(() => vi.advanceTimersByTimeAsync(15000));
  expect(state.fetchRuns).toHaveBeenCalledTimes(2);
  state.tasks[0].status = 'running';
  rerender(<TaskRunHistory taskId="t1" />);
  unmount();
  await act(() => vi.advanceTimersByTimeAsync(15000));
  expect(state.fetchRuns).toHaveBeenCalledTimes(2);
});

it('keeps legacy file links readable', () => {
  state.tasks[0].status = 'paused';
  state.runs.t1 = [{ id: 'r1', task_id: 't1', org_id: 'o1', status: 'success', started_at: new Date().toISOString(), credits_used: 0, tokens_used: 0,
    result_files: [{ url: '/old.csv', name: 'old.csv' }],
  }];
  render(<TaskRunHistory taskId="t1" />);
  expect(screen.getByRole('link', { name: 'old.csv' })).toHaveAttribute('href', '/old.csv');
});

it.each([
  ['queued', '通知排队中'], ['retrying', '通知重试中'], ['pushed', '通知结果待核实'],
  ['push_failed', '通知结果待核实'], ['partial', '通知结果待核实'], ['skipped', '未安排通知'],
] as const)('separates successful execution from %s delivery', (push_status, label) => {
  state.tasks[0].status = 'paused';
  state.runs.t1 = [{ id: 'r1', task_id: 't1', org_id: 'o1', status: 'success',
    started_at: new Date().toISOString(), credits_used: 0, tokens_used: 0, push_status }];
  render(<TaskRunHistory taskId="t1" />);
  expect(screen.getByText('成功')).toBeVisible();
  expect(screen.getByText(label)).toBeVisible();
});

it.each([
  ['baseline', '首次基线 · 静默'], ['duplicate', '重复命中 · 静默'],
  ['below_threshold', '未达到条件 · 静默'], ['incomplete', '数据不完整 · 未判断'],
])('shows %s independently from execution success', (status, label) => {
  state.tasks[0].status = 'paused';
  state.runs.t1 = [{ id: 'r1', task_id: 't1', org_id: 'o1', status: 'success',
    started_at: new Date().toISOString(), credits_used: 1, tokens_used: 10,
    notification_decision: { status }, push_status: 'skipped' }];
  render(<TaskRunHistory taskId="t1" />);
  expect(screen.getByText('成功')).toBeVisible();
  expect(screen.getByText(label)).toBeVisible();
});

it('separates partial output from delivery failure without leaking gate reasons', () => {
  state.tasks[0].status = 'paused';
  state.runs.t1 = [{ id: 'r1', task_id: 't1', org_id: 'o1', status: 'success',
    started_at: new Date().toISOString(), credits_used: 0, tokens_used: 0, push_status: 'push_failed',
    completion_gate: { passed: true, reasons: ['goal_missing:private'], coverage: { status: 'partial',
      goals: [{ kind: 'source', matched: 0, minimum: 1, status: 'missing', missing_sources: 1 }] } },
    events: [{ event_type: 'completion_gate', status: 'passed', summary: 'goal_missing:private' }] }];
  render(<TaskRunHistory taskId="t1" />);
  expect(screen.getByText('部分交付')).toBeVisible();
  expect(screen.getByText('通知结果待核实')).toBeVisible();
  expect(screen.getByText(/还缺 1 个来源/)).toBeVisible();
  expect(screen.queryByText(/private/)).toBeNull();
});

it('keeps web persistence and item-level channel receipts separate from delivery and read proof', () => {
  state.tasks[0].status = 'paused';
  state.runs.t1 = [{ id: 'r', task_id: 't1', org_id: 'o', status: 'success',
    started_at: new Date().toISOString(), credits_used: 0, tokens_used: 0, push_status: 'pushed',
    deliveries: [
      { channel: 'web', state: 'saved' },
      { channel: 'wecom_group', state: 'accepted', accepted_count: 2, item_count: 2 },
      { channel: 'wecom_user', state: 'retryable', accepted_count: 1, item_count: 2 },
      { channel: 'wecom_user', state: 'accepted', accepted_count: 1, item_count: 3 },
      { channel: 'wecom_group', state: 'reserved' },
      { channel: 'wecom_user', state: 'rejected' },
    ] }];
  const { container } = render(<TaskRunHistory taskId="t1" />);
  expect(screen.getByText(/目标 1 · 网页已保存 · 已读未知/)).toBeVisible();
  expect(screen.getByText(/目标 2 · 企微群聊 · 渠道已受理 · 送达未知 · 已读未知/)).toBeVisible();
  expect(screen.getByText(/目标 3 .*已受理 1\/2 项，余项失败，可重试/)).toBeVisible();
  expect(screen.getByText(/目标 4 .*已受理 1\/3 项，余项受理状态未知/)).toBeVisible();
  expect(screen.getByText(/目标 5 .*受理状态未知/)).toBeVisible();
  expect(screen.getByText(/目标 6 .*渠道已拒绝/)).toBeVisible();
  expect(container.textContent).not.toMatch(/通知结果待核实|已送达|已投递/);
});

it('keeps accepted items visible when automatic retries have stopped', () => {
  state.tasks[0].status = 'paused';
  state.runs.t1 = [{ id: 'r', task_id: 't1', org_id: 'o', status: 'success',
    started_at: new Date().toISOString(), credits_used: 0, tokens_used: 0, push_status: 'partial',
    deliveries: [{ channel: 'wecom_group', state: 'stopped', accepted_count: 1, item_count: 2 }] }];
  render(<TaskRunHistory taskId="t1" />);
  expect(screen.getByText(/已受理 1\/2 项，余项已停止自动重试/)).toBeVisible();
  expect(screen.queryByText(/可重试/)).toBeNull();
});
