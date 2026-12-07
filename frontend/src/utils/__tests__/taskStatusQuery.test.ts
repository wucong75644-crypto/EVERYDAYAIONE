import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TaskStatusQuery } from '../taskStatusQuery';
beforeEach(() => { vi.useFakeTimers(); localStorage.clear(); });
afterEach(() => vi.useRealTimers());
describe('task status HTTP budget', () => {
  it('coalesces callers without returning a stale snapshot during minimum spacing', async () => {
    let resolve!: (value: string[]) => void;
    const load = vi.fn(() => new Promise<string[]>(r => { resolve = r; }));
    const query = new TaskStatusQuery(load);
    const first = query.fetch();
    expect(query.fetch()).toBe(first);
    resolve(['task']);
    await expect(first).resolves.toEqual(['task']);
    await expect(query.fetch()).resolves.toBeNull();
    expect(load).toHaveBeenCalledTimes(1);
  });
  it.each(['seconds', 'date'])('respects Retry-After in %s format across triggers', async format => {
    const header = format === 'seconds' ? '60' : new Date(Date.now() + 60_000).toUTCString();
    const load = vi.fn().mockRejectedValue({ response: { status: 429, headers: { 'retry-after': header } } });
    const query = new TaskStatusQuery(load);
    await expect(query.fetch()).resolves.toBeNull();
    await vi.advanceTimersByTimeAsync(30_000);
    await query.fetch();
    expect(load).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(32_000);
    await query.fetch();
    expect(load).toHaveBeenCalledTimes(2);
  });
  it('backs off network failures and recovers without treating failure as empty', async () => {
    const load = vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue([]);
    const query = new TaskStatusQuery(load);
    await expect(query.fetch()).resolves.toBeNull();
    await query.fetch();
    expect(load).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(6000);
    await expect(query.fetch()).resolves.toEqual([]);
    expect(query.failures).toBe(0);
  });
  it('aborts and discards results from a previous organization', async () => {
    let resolve!: (value: string[]) => void;
    const load = vi.fn().mockImplementationOnce(() => new Promise<string[]>(r => { resolve = r; })).mockResolvedValue(['new']);
    const query = new TaskStatusQuery<string[]>(load);
    const old = query.fetch();
    const signal = load.mock.calls[0][0] as AbortSignal;
    localStorage.setItem('current_org_id', 'new-org');
    await expect(query.fetch()).resolves.toEqual(['new']);
    expect(signal.aborted).toBe(true);
    resolve(['old']);
    await expect(old).resolves.toBeNull();
    await expect(query.fetch()).resolves.toBeNull();
  });
});
