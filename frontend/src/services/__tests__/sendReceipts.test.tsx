import { afterEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import api from '../api';
import { useAuthStore } from '../../stores/useAuthStore';
import { useMessageStore } from '../../stores/useMessageStore';
import { PendingSendReceipts } from '../../components/chat/message/PendingSendReceipts';
import { checkSend, registerSend, settleSend } from '../sendReceipts';
import { sendMessage } from '../messageSender';

vi.mock('../../contexts/WebSocketContext', () => ({ useWebSocketContext: () => ({ isConnected: true }) }));

const ids = { clientRequestId: 'r', userMessageId: 'u', assistantMessageId: 'a', clientTaskId: 't' };
function login(id: string, org: string) {
  useAuthStore.setState({ user: { id } as NonNullable<ReturnType<typeof useAuthStore.getState>['user']>, currentOrgId: org });
  localStorage.setItem('user', JSON.stringify({ id }));
  localStorage.setItem('current_org_id', org);
}

const original = api.defaults.adapter;
afterEach(() => {
  cleanup();
  api.defaults.adapter = original;
  useAuthStore.setState({ user: null, currentOrgId: null });
  useMessageStore.getState().reset();
  localStorage.clear();
});

it('shows pending sends only to their owner, rechecks on mount and manually without posting', async () => {
  login('one', 'org');
  const key = registerSend('conv', { ...ids, ...{ content: 'private' } });
  settleSend(key, true);
  expect(sessionStorage.getItem('chat.pending-receipts.v1')).not.toContain('private');
  const adapter = vi.fn().mockResolvedValueOnce({ data: { status: 'unknown' } })
    .mockResolvedValueOnce({ data: { status: 'accepted', kind: 'control' } });
  api.defaults.adapter = adapter;
  login('one', 'other');
  render(<PendingSendReceipts conversationId="conv" />);
  expect(screen.queryByRole('button')).toBeNull();
  act(() => login('two', 'org'));
  expect(screen.queryByRole('button')).toBeNull();
  expect(adapter).not.toHaveBeenCalled();
  act(() => login('one', 'org'));
  await waitFor(() => expect(adapter).toHaveBeenCalledTimes(1));
  fireEvent.click(await screen.findByText('核对送达'));
  await waitFor(() => expect(screen.queryByRole('button')).toBeNull());
  expect(adapter.mock.calls.map(([config]) => config.method)).toEqual(['get', 'get']);
});

it('does not send a queued message under a changed credentials scope', async () => {
  login('one', 'org');
  localStorage.setItem('current_org_id', 'other');
  const adapter = vi.fn();
  api.defaults.adapter = adapter;
  await expect(sendMessage({ conversationId: 'conv', identifiers: ids, content: [{ type: 'text', text: 'test' }] }))
    .rejects.toMatchObject({ code: 'SESSION_CHANGED' });
  expect(adapter).not.toHaveBeenCalled();
});

it('ignores late readback after a user change', async () => {
  login('one', 'org');
  const key = registerSend('conv', ids);
  const adapter = vi.fn().mockImplementation(async () => {
    login('two', 'org');
    return { data: { status: 'accepted', user_message_id: 'user', assistant_message_id: 'a' } };
  });
  api.defaults.adapter = adapter;
  expect(await checkSend(key)).toBe(false);
  expect(adapter).toHaveBeenCalledTimes(1);
  expect(useMessageStore.getState().getMessages('conv')).toEqual([]);
  settleSend(key);
});
