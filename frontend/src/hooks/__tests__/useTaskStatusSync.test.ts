import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useTaskStatusSync } from '../useTaskStatusSync';
const mocks = vi.hoisted(() => ({
  state: { streamingMessages: new Map(), messages: {} as Record<string, unknown[]> },
  listener: () => {},
  waitMs: vi.fn(() => 0), reset: vi.fn(), failures: 0,
}));
vi.mock('../../stores/useMessageStore', () => ({ useMessageStore: {
  getState: () => mocks.state,
  subscribe: (listener: () => void) => { mocks.listener = listener; return () => { mocks.listener = () => {}; }; },
} }));
vi.mock('../../utils/taskRestoration', () => ({ taskStatusQuery: mocks }));
vi.mock('react-hot-toast', () => ({ toast: Object.assign(vi.fn(), { dismiss: vi.fn() }) }));
beforeEach(() => {
  vi.useFakeTimers(); vi.clearAllMocks();
  mocks.waitMs.mockReturnValue(0);
  mocks.state.streamingMessages = new Map([['chat', 'message']]);
  mocks.state.messages = {};
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
});
afterEach(() => vi.useRealTimers());
const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
describe('task sync scheduler', () => {
  it('keeps live push independent and polls at 15 seconds, stopping on completion', async () => {
    const sync = vi.fn().mockResolvedValue(undefined);
    const { unmount } = renderHook(() => useTaskStatusSync(true, 'user:org', sync));
    await advance(0);
    expect(sync).toHaveBeenCalledTimes(1);
    await advance(14_999);
    expect(sync).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(sync).toHaveBeenCalledTimes(2);
    act(() => { mocks.state.streamingMessages.clear(); mocks.listener(); });
    await advance(60_000);
    expect(sync).toHaveBeenCalledTimes(2);
    unmount();
  });
  it('does not overlap slow reads or accumulate timer requests', async () => {
    let resolve!: () => void;
    const sync = vi.fn(() => new Promise<void>(r => { resolve = r; }));
    const { unmount } = renderHook(() => useTaskStatusSync(true, 'user:org', sync));
    await advance(60_000);
    act(() => window.dispatchEvent(new Event('online')));
    expect(sync).toHaveBeenCalledTimes(1);
    await act(async () => resolve());
    await advance(14_999);
    expect(sync).toHaveBeenCalledTimes(1);
    unmount();
  });
  it.each(['image', 'video'])('tracks %s without a streaming chat and pauses while hidden', async type => {
    mocks.state.streamingMessages.clear();
    mocks.state.messages = { chat: [{ role: 'assistant', status: 'pending', generation_params: { type } }] };
    const sync = vi.fn().mockResolvedValue(undefined);
    const { unmount } = renderHook(() => useTaskStatusSync(false, 'user:org', sync));
    await advance(0);
    expect(sync).toHaveBeenCalledTimes(1);
    await advance(6000);
    expect(sync).toHaveBeenCalledTimes(2);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    act(() => document.dispatchEvent(new Event('visibilitychange')));
    await advance(60_000);
    expect(sync).toHaveBeenCalledTimes(2);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    act(() => document.dispatchEvent(new Event('visibilitychange')));
    await advance(0);
    expect(sync).toHaveBeenCalledTimes(3);
    unmount();
  });
  it('reconnect and online triggers cannot bypass a shared cooldown', async () => {
    const sync = vi.fn().mockResolvedValue(undefined);
    const { rerender, unmount } = renderHook(({ connected }) => useTaskStatusSync(connected, 'user:org', sync), { initialProps: { connected: false } });
    await advance(0);
    const deadline = Date.now() + 60_000;
    mocks.waitMs.mockImplementation(() => Math.max(0, deadline - Date.now()));
    rerender({ connected: true });
    act(() => window.dispatchEvent(new Event('online')));
    await advance(59_999);
    expect(sync).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(sync).toHaveBeenCalledTimes(2);
    unmount();
  });
});

it('retries failed initial recovery even before any placeholder is available', async () => {
  mocks.state.streamingMessages.clear();
  mocks.failures = 1;
  const sync = vi.fn().mockResolvedValue(undefined);
  const { unmount } = renderHook(() => useTaskStatusSync(true, 'user:org', sync));
  await advance(0);
  await advance(15_000);
  expect(sync).toHaveBeenCalledTimes(2);
  mocks.failures = 0;
  unmount();
});

it('cancels old scheduling on organization change and on unmount', async () => {
  const sync = vi.fn().mockResolvedValue(undefined);
  const { rerender, unmount } = renderHook(({ identity }) => useTaskStatusSync(true, identity, sync), { initialProps: { identity: 'a' } });
  await advance(0);
  rerender({ identity: 'b' });
  await advance(0);
  expect(mocks.reset).toHaveBeenCalledTimes(1);
  expect(sync).toHaveBeenCalledTimes(2);
  unmount();
  await advance(60_000);
  expect(sync).toHaveBeenCalledTimes(2);
});

it('waits for persisted state hydration before recovery starts', async () => {
  const sync = vi.fn().mockResolvedValue(undefined);
  const { rerender, unmount } = renderHook(({ ready }) => useTaskStatusSync(true, 'user:org', sync, ready), { initialProps: { ready: false } });
  await advance(5000);
  expect(sync).not.toHaveBeenCalled();
  rerender({ ready: true });
  await advance(0);
  expect(sync).toHaveBeenCalledTimes(1);
  unmount();
});

it('skips idle disconnects but wakes on each reconnect', async () => {
  mocks.state.streamingMessages.clear();
  const sync = vi.fn().mockResolvedValue(undefined);
  const { rerender, unmount } = renderHook((connected: boolean) =>
    useTaskStatusSync(connected, 'user:org', sync), { initialProps: true });
  await advance(0);
  for (let count = 1; count <= 3; count++) {
    rerender(false);
    await advance(0);
    expect(sync).toHaveBeenCalledTimes(count);
    rerender(true);
    await advance(0);
    expect(sync).toHaveBeenCalledTimes(count + 1);
  }
  unmount();
});
