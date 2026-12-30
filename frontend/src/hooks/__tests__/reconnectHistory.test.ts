import { act, renderHook } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useConversationResultSync } from '../useConversationResultSync';
import { useMessageLoader } from '../useMessageLoader';
import { useMessageStore as store, type Message } from '../../stores/useMessageStore';
import { getMessages } from '../../services/message';
import { reconcileChatTaskStates, type PendingTask } from '../../utils/taskRestoration';

vi.mock('../../services/message', () => ({ getMessages: vi.fn() }));
const row = (id: string, conversation = 'open'): Message => ({
  id, conversation_id: conversation, role: 'assistant', content: [],
  created_at: '2026-12-01T00:00:00Z', status: 'completed',
});
const page = (...messages: Message[]) => ({ messages, total: messages.length, has_more: false });
const task = (id: string) => ({
  id, conversation_id: id, type: 'chat', status: 'completed', placeholder_message_id: id,
} as PendingTask);
const state = store.getState;
beforeEach(() => {
  vi.resetAllMocks();
  state().reset();
  state().setCurrentConversation('open', 'open');
  vi.mocked(getMessages).mockImplementation(async id => page(row(id, id)));
});

for (const size of [9, 10, 11, 35, 100]) {
  it.each([0, Math.floor(size / 2), size - 1])(`${size} conversations, foreground at %i`, async pos => {
    const tasks = Array.from({ length: size }, (_, i) => task(i === pos ? 'open' : String(i)));
    state().setMessagesForConversation('open', [row('old')]);
    await reconcileChatTaskStates(tasks);
    await reconcileChatTaskStates(tasks.reverse());
    expect(getMessages).toHaveBeenCalledTimes(1);
    expect(getMessages).toHaveBeenCalledWith('open', 30, 0);
    for (const item of tasks) {
      if (item.id !== 'open') state().setMessagesForConversation(item.id, [row(item.id, item.id)]);
    }
    expect(state().messages.open.map(m => m.id)).toEqual(['old', 'open']);
    expect(state().cacheAccessOrder.length).toBeLessThanOrEqual(10);
  });
}

it('keeps live, pending media and confirmation rows when there is no victim', () => {
  state().setMessagesForConversation('open', [row('open')]);
  for (let i = 1; i <= 9; i++) {
    state().setMessagesForConversation(String(i), [{ ...row(String(i)), status: i < 3 ? 'completed' : 'pending' }]);
  }
  store.setState({ streamingMessages: new Map([['1', 'stream']]),
    toolConfirmRequest: { conversationId: '2' } as NonNullable<ReturnType<typeof state>['toolConfirmRequest']> });
  state().setMessagesForConversation('other', []);
  expect(state().cacheAccessOrder).toEqual(['open', ...Array.from({ length: 9 }, (_, i) => String(i + 1))]);
  store.setState({ toolConfirmRequest: null });
});

it('prioritizes foreground and reconciles a background stream out of order without clearing confirmation', async () => {
  store.setState({ streamingMessages: new Map([['bg', 'bg']]),
    toolConfirmRequest: { conversationId: 'ask' } as NonNullable<ReturnType<typeof state>['toolConfirmRequest']> });
  let finish!: () => void;
  vi.mocked(getMessages).mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(page(row('open'))); }));
  const pending = reconcileChatTaskStates(['bg', 'ask', 'open'].map(task));
  await vi.waitFor(() => expect(state().hasUnreadMessages('bg')).toBe(true));
  expect(vi.mocked(getMessages).mock.calls.map(call => call[0])).toEqual(['open', 'bg']);
  finish();
  await pending;
  expect(state().messages.open[0].id).toBe('open');
  expect(state().toolConfirmRequest?.conversationId).toBe('ask');
  store.setState({ toolConfirmRequest: null });
});

it('coalesces concurrent reads and leaves pages and interjections intact', async () => {
  state().setMessagesForConversation('open', [row('old')], true);
  let finish!: () => void;
  vi.mocked(getMessages).mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(page(row('late'))); }));
  const hook = renderHook(() => useConversationResultSync(true, 'org'));
  const pending = reconcileChatTaskStates([task('open')]);
  await act(async () => {});
  await act(async () => {
    await Promise.resolve();
    state().prependMessages('open', [row('page')], false);
    state().addMessage('open', row('new'));
    finish();
    await pending;
  });
  expect(getMessages).toHaveBeenCalledTimes(1);
  expect(state().messages.open.map(m => m.id)).toEqual(['page', 'old', 'new']);
  expect(state().cacheMetadata.open.hasMore).toBe(false);
  hook.unmount();
});

it.each(['user', 'current_org_id', 'switch'])('discards late history on %s change', async key => {
  let finish!: () => void;
  vi.mocked(getMessages).mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(page(row('late'))); }));
  const hook = renderHook(() => useMessageLoader({ conversationId: 'open' }));
  const old = localStorage.getItem(key);
  try {
    await act(async () => {
      const pending = hook.result.current.loadMessages();
      if (key === 'switch') state().setCurrentConversation('other', 'other');
      else localStorage.setItem(key, JSON.stringify({ id: 'other' }));
      finish();
      await pending;
    });
    expect(state().messages.open).toBeUndefined();
  } finally {
    if (old === null) localStorage.removeItem(key);
    else localStorage.setItem(key, old);
    hook.unmount();
  }
});

it('distinguishes timeout from confirmed empty and retries without losing history', async () => {
  const hook = renderHook(() => useMessageLoader({ conversationId: 'open' }));
  const load = () => act(async () => { await hook.result.current.loadMessages(); });
  vi.mocked(getMessages).mockRejectedValueOnce(new Error('timeout')).mockResolvedValueOnce(page());
  await load();
  expect(hook.result.current.failed).toBe(true);
  expect(state().messages.open).toBeUndefined();
  await load();
  expect(hook.result.current.failed).toBe(false);
  expect(state().messages.open).toEqual([]);
  state().setMessagesForConversation('open', [row('saved')]);
  state().markForceRefresh('open');
  vi.mocked(getMessages).mockRejectedValueOnce(new Error('timeout'));
  await load();
  expect(state().messages.open[0].id).toBe('saved');
  expect(state().needsForceRefresh('open')).toBe(true);
  hook.unmount();
});

it.each([false, true])('accepts the route id synchronized by the parent after the child starts loading (failure %s)', async failure => {
  state().setCurrentConversation(null, '');
  const hook = renderHook(() => useMessageLoader({ conversationId: 'open' }));
  if (failure) vi.mocked(getMessages).mockRejectedValueOnce(new Error('timeout'));
  await act(async () => {
    const pending = hook.result.current.loadMessages();
    state().setCurrentConversation('open', 'open');
    await pending;
  });
  expect(hook.result.current.loading).toBe(false);
  expect(hook.result.current.failed).toBe(failure);
  if (!failure) expect(state().messages.open[0].id).toBe('open');
  hook.unmount();
});

it('settles multiple matching background streams and keeps the live foreground untouched', async () => {
  state().setMessagesForConversation('open', [row('live')]);
  store.setState({ streamingMessages: new Map([['open', 'live'], ['a', 'a'], ['b', 'b']]) });
  await reconcileChatTaskStates(['a', 'open', 'b'].map(task));
  expect(state().streamingMessages).toEqual(new Map([['open', 'live']]));
  expect(state().unreadConversations).toEqual(new Set(['a', 'b']));
  expect(state().messages.open[0].id).toBe('live');
});

it('reconciles a tab completion without replacing a newer revision or loaded pages', async () => {
  const older = Array.from({ length: 80 }, (_, index) => row(String(index)));
  state().setMessagesForConversation('open', [...older, { ...row('edit'), context_revision: 9 },
    { ...row('pending'), status: 'pending' }], false);
  vi.mocked(getMessages).mockResolvedValue(page(row('pending'), { ...row('edit'), context_revision: 2 }));
  const hook = renderHook(() => useConversationResultSync(true, 'org'));
  await act(async () => {});
  expect(state().messages.open).toHaveLength(82);
  expect(state().messages.open.at(-1)?.status).toBe('completed');
  expect(state().messages.open.at(-2)?.context_revision).toBe(9);
  expect(state().cacheMetadata.open.hasMore).toBe(false);
  hook.unmount();
});

const numbered = (i: number) => ({
  ...row('m' + i), created_at: new Date(1700000000000 + i * 1000).toISOString(),
});
const terminal = { ...task('open'), placeholder_message_id: 'm31', assistant_message_id: 'm31' };
function gap() {
  const oldest = { ...numbered(0), context_revision: 4 };
  state().setMessagesForConversation('open', [numbered(-1), oldest], true);
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  vi.mocked(getMessages).mockImplementation(async (_, __, ___, cursor) => {
    if (!cursor) return page(...Array.from({ length: 30 }, (__, i) => numbered(31 - i)));
    expect(cursor).toBe('m2');
    await gate;
    return page(numbered(1), numbered(0));
  });
  return release;
}

function completeGap() {
  expect(state().messages.open.map(m => m.id)).toEqual(
    Array.from({ length: 33 }, (_, i) => 'm' + (i - 1)));
  expect(state().messages.open[1].context_revision).toBe(4);
  expect(state().cacheMetadata.open.hasMore).toBe(true);
  expect(getMessages).toHaveBeenCalledTimes(2);
}

it.each(['task', 'sync'])('shares the pending cursor when %s arrives first', async first => {
  const release = gap();
  let work: Promise<unknown> | undefined;
  if (first === 'task') work = reconcileChatTaskStates([terminal]);
  const mounted = () => renderHook(() => useConversationResultSync(true, 'org'));
  const early = first === 'sync' ? mounted() : undefined;
  await act(async () => {});
  expect(getMessages).toHaveBeenCalledTimes(2);
  const hook = early ?? mounted();
  work ??= reconcileChatTaskStates([terminal]);
  await act(async () => {});
  expect(state().messages.open).toHaveLength(2);
  await act(async () => { release(); await work; });
  completeGap();
  hook.unmount();
});

it('loads a deferred background gap on return even without a mounted result synchronizer', async () => {
  const release = gap();
  state().setCurrentConversation('other', 'other');
  await reconcileChatTaskStates([terminal]);
  expect(getMessages).not.toHaveBeenCalled();
  expect(state().needsForceRefresh('open')).toBe(true);
  state().setCurrentConversation('open', 'open');
  const hook = renderHook(() => useMessageLoader({ conversationId: 'open' }));
  await act(async () => { release(); await hook.result.current.loadMessages(); });
  completeGap();
  expect(state().needsForceRefresh('open')).toBe(false);
  hook.unmount();
});

it('does not cancel a task reader when the sharing view unmounts', async () => {
  const release = gap();
  const hook = renderHook(() => useConversationResultSync(true, 'org'));
  const work = reconcileChatTaskStates([terminal]);
  await act(async () => {});
  hook.unmount();
  expect(vi.mocked(getMessages).mock.calls[1][4]?.aborted).toBe(false);
  release();
  await work;
  completeGap();
});

it.each(['cancel', 'switch', 'newer', 'org'])('does not commit stale cursor results after %s', async reason => {
  const release = gap();
  const hook = renderHook(() => useConversationResultSync(true, 'org'));
  await act(async () => {});
  const old = localStorage.getItem('current_org_id');
  try {
    if (reason === 'cancel') {
      hook.unmount();
      expect(vi.mocked(getMessages).mock.calls[1][4]?.aborted).toBe(true);
    }
    if (reason === 'switch') state().setCurrentConversation('other', 'other');
    if (reason === 'newer') state().addMessage('open', numbered(32));
    if (reason === 'org') localStorage.setItem('current_org_id', 'changed');
    const current = state().messages.open;
    await act(async () => release());
    expect(state().messages.open).toBe(current);
  } finally {
    hook.unmount();
    if (old === null) localStorage.removeItem('current_org_id');
    else localStorage.setItem('current_org_id', old);
  }
});

it('completes a matching stream even when result sync started the cursor first', async () => {
  const release = gap();
  store.setState({ streamingMessages: new Map([['open', 'm31']]) });
  const hook = renderHook(() => useConversationResultSync(true, 'org'));
  const work = reconcileChatTaskStates([terminal]);
  await act(async () => {});
  await act(async () => { release(); await work; });
  completeGap();
  expect(state().streamingMessages.has('open')).toBe(false);
  hook.unmount();
});

it('keeps the original boundary on cursor failure and retries the entire gap', async () => {
  gap();
  const original = state().messages.open;
  const first = page(...Array.from({ length: 30 }, (_, i) => numbered(31 - i)));
  vi.mocked(getMessages).mockResolvedValueOnce(first).mockRejectedValueOnce(new Error('cursor unavailable'))
    .mockResolvedValueOnce(first).mockResolvedValueOnce(page(numbered(1), numbered(0)));
  await reconcileChatTaskStates([terminal]);
  expect(state().messages.open).toBe(original);
  await reconcileChatTaskStates([terminal]);
  expect(state().messages.open.map(m => m.id)).toEqual(Array.from({ length: 33 }, (_, i) => 'm' + (i - 1)));
  expect(vi.mocked(getMessages).mock.calls.map(call => call[3])).toEqual([undefined, 'm2', undefined, 'm2']);
});

it('does not commit a partial batch from a non-advancing cursor', async () => {
  gap();
  const original = state().messages.open;
  vi.mocked(getMessages).mockResolvedValue(page(...Array.from({ length: 30 }, (_, i) => numbered(31 - i))));
  await reconcileChatTaskStates([terminal]);
  expect(state().messages.open).toBe(original);
  expect(getMessages).toHaveBeenCalledTimes(2);
});
