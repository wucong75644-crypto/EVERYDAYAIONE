import { afterEach, describe, it, expect, vi } from 'vitest';
import { ToolConfirmationQueue } from '../toolConfirmationQueue';
import type { WSMessage } from '../../hooks/useWebSocket';

const request = (task = 'task', conversation = 'chat', tool = 'request'): WSMessage => ({
  type: 'tool_confirm_request', timestamp: Date.now(),
  task_id: task, conversation_id: conversation,
  payload: { tool_call_id: tool, tool_name: 'file_delete', timeout: 60,
    arguments: { token: 'privateValue', files: ['draft'] }, description: 'password=privateValue',
    expires_at: new Date(Date.now() + 60000).toISOString() },
});

function receipt(status: string, approved?: boolean, base = request()): WSMessage {
  return { ...base, type: 'tool_confirm_receipt', payload: { tool_call_id: base.payload.tool_call_id,
    task_id: base.task_id, conversation_id: base.conversation_id, status, approved } };
}

function setup(owner = 'owner') {
  const send = vi.fn((_frame: Omit<WSMessage, 'timestamp'>) => true);
  let dialog: ReturnType<ToolConfirmationQueue['props']>;
  let active = true;
  const queue = new ToolConfirmationQueue(owner, send, () => active, rows => { dialog = queue.props(rows); });
  queue.show();
  return { queue, send, dialog: () => dialog, revoke: () => { active = false; } };
}

afterEach(() => {
  vi.useRealTimers();
  sessionStorage.clear();
});

describe('scoped decisions', () => {
  it('queues equal IDs independently, deduplicates retries and ignores a stale click', () => {
    const { queue, dialog, send } = setup();
    queue.receive(request());
    const first = dialog();
    queue.receive(request());
    queue.receive(request('second'));
    queue.receive(request('task', 'other'));
    expect(dialog().request?.queueSize).toBe(3);
    expect(JSON.stringify(dialog())).not.toContain('privateValue');
    first.onNext('request');
    first.onConfirm('request');
    expect(send).not.toHaveBeenCalled();
    dialog().onReject('request');
    dialog().onConfirm('request');
    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0]).toEqual([{ type: 'tool_confirm_response',
      payload: { task_id: 'second', conversation_id: 'chat', tool_call_id: 'request', approved: false } }]);
    queue.receive(receipt('recorded', true));
    expect(dialog().request?.status).toBe('checking');
    queue.receive(receipt('recorded', true, request('second')));
    expect(dialog().request?.status).toBe('conflict');
    queue.receive(receipt('pending', undefined, request('second')));
    expect(dialog().request?.approved).toBe(true);
    dialog().onDismiss('request');
    queue.receive(request('second'));
    expect(dialog().request?.queueSize).toBe(2);
    queue.dispose();
  });

  it.each([true, false])('retains unsent choice %s, only queries on reconnect', answer => {
    vi.useFakeTimers();
    const { queue, dialog, send } = setup();
    queue.receive(request());
    send.mockImplementationOnce(() => { if (answer) throw Error(); return false; });
    const decide = () => (answer ? dialog().onConfirm : dialog().onReject)('request');
    decide();
    expect(dialog().request).toMatchObject({ status: 'unsent', choice: answer });
    queue.reconnect();
    expect(dialog().request?.sent).toBe(false);
    vi.advanceTimersByTime(5000);
    expect(dialog().request?.status).toBe('unconfirmed');
    dialog().onQuery('request');
    queue.receive(receipt('pending'));
    expect(dialog().request?.status).toBe('unsent');
    decide();
    vi.advanceTimersByTime(10000);
    expect(dialog().request?.status).toBe('unconfirmed');
    queue.reconnect();
    queue.receive(receipt('pending'));
    decide();
    expect(send.mock.calls.map(args => args[0].type)).toEqual([
      'tool_confirm_response', 'tool_confirm_query', 'tool_confirm_query',
      'tool_confirm_response', 'tool_confirm_query', 'tool_confirm_query',
    ]);
    queue.receive(receipt('recorded', answer));
    expect(dialog().request).toMatchObject({ status: 'recorded', approved: answer });
    queue.dispose();
  });

  it('reload retains only read-back identity and never authorizes from a stored index', () => {
    const old = setup();
    old.queue.receive(request());
    old.dialog().onConfirm('request');
    const data = sessionStorage.getItem(sessionStorage.key(0)!)!;
    expect(data).not.toMatch(/privateValue|draft|choice|token|approved|file_delete/);
    old.revoke();
    old.dialog().onQuery('request');
    expect(old.send).toHaveBeenCalledTimes(1);
    old.queue.dispose();
    expect(setup('other').dialog().request).toBeNull();
    const { queue, dialog, send } = setup();
    queue.reconnect();
    queue.receive(receipt('pending'));
    dialog().onConfirm('request');
    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0][0]).not.toHaveProperty('payload.approved');
    queue.receive(receipt('recorded', false));
    expect(dialog().request?.approved).toBe(false);
    dialog().onDismiss('request');
    expect(sessionStorage.length).toBe(0);
    queue.dispose();
  });

  it('releases expired windows independently even when not at the front', () => {
    vi.useFakeTimers();
    const { queue, dialog, send } = setup();
    queue.receive(request());
    const other = request('second');
    other.payload.expires_at = new Date(Date.now() + 1000).toISOString();
    queue.receive(other);
    vi.advanceTimersByTime(1001);
    expect(dialog().request?.status).toBe('pending');
    dialog().onNext('request');
    expect(dialog().request).toMatchObject({ status: 'expired', queueIndex: 2 });
    dialog().onReject('request');
    expect(send).not.toHaveBeenCalled();
    dialog().onQuery('request');
    queue.receive(receipt('recorded', true, other));
    expect(dialog().request?.approved).toBe(true);
    queue.dispose();
  });

  it('late answer can establish a decision after expiry, elapsed time cannot', () => {
    vi.useFakeTimers();
    const { queue, dialog, send } = setup();
    queue.receive(request());
    vi.advanceTimersByTime(60001);
    dialog().onReject('request');
    expect(send).not.toHaveBeenCalled();
    expect(dialog().request?.status).toBe('expired');
    queue.receive(receipt('recorded'));
    expect(dialog().request?.status).toBe('expired');
    queue.receive(receipt('recorded', true));
    expect(dialog().request?.status).toBe('recorded');
    queue.dispose();
  });
});
