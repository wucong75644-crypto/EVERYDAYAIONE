import { beforeEach, describe, expect, it, vi } from 'vitest';
import api from '../api';
import { scheduledTaskService } from '../scheduledTask';
vi.mock('../api', () => ({ default: { post: vi.fn(), get: vi.fn(), delete: vi.fn() } }));
describe('scheduled task structured parser transport', () => {
  beforeEach(() => vi.mocked(api.post).mockResolvedValue({ data: { data: { prompt: '学习建议' } } }));
  it.each(['create', 'update'] as const)('uses structured fields for panel %s', async (operation) => {
    expect(await scheduledTaskService.parseNL('学习建议', operation)).toEqual({ prompt: '学习建议' });
    expect(api.post).toHaveBeenLastCalledWith('/scheduled-tasks/parse', {
      text: '学习建议', operation, explicit_fields_only: true, structured_fields: true,
    });
  });
  it('keeps the old invocation contract', async () => {
    await scheduledTaskService.parseNL('学习建议');
    expect(api.post).toHaveBeenLastCalledWith('/scheduled-tasks/parse', { text: '学习建议' });
  });
});


it('requests only deleted tasks in the selected department and ignores unmarked rows', async () => {
  const row = { id: 'archived', archived_at: '2026-12-31T00:00:00Z' };
  vi.mocked(api.get).mockResolvedValueOnce({ data: { data: [row, { id: 'active' }] } });
  expect(await scheduledTaskService.listArchived('dept', 'd1')).toEqual([row]);
  expect(api.get).toHaveBeenCalledWith('/scheduled-tasks', {
    params: { archived: true, view: 'dept', dept_id: 'd1' },
  });
});

it('returns a pending proposal without converting it to deletion success', async () => {
  const proposal = { id: 'proposal', status: 'awaiting_approval' };
  vi.mocked(api.delete).mockResolvedValueOnce({ data: { data: proposal } });
  expect(await scheduledTaskService.delete('t1')).toEqual(proposal);
  expect(api.delete).toHaveBeenCalledWith('/scheduled-tasks/t1');
});
