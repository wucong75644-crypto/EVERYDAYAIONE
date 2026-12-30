import { useCallback, useLayoutEffect, useRef } from 'react';
import { useDraftScope } from '../../../hooks/useDraftSlot';
import { sameOwner, sendOwner } from '../../../services/sendReceipts';
import { useMessageStore } from '../../../stores/useMessageStore';
import { refreshSteers, lookupSteer } from '../../../services/steerReceipts';

export interface SteerAttachment {
  kind: 'image' | 'file';
  workspace_path: string;
}

export type SteerReceipt = boolean | 'window_closed' | 'unknown' | 'changed' | 'withdrawn' | 'unprocessed';
interface Command {
  conversationId: string;
  taskId: string;
  message: string;
  attachments?: SteerAttachment[];
  requestId: string;
  state: 'sending' | 'unsent' | 'unknown';
}

// A retry belongs to one editable draft and its original task. Body equality
// can invalidate that binding but never identifies a command across drafts.
export function useSteerCommand(conversationId: string | null, streamingMessageId: string | null) {
  const draft = useDraftScope();
  const commands = useRef(new Map<symbol | string, Command>());
  const key = draft?.slot ?? conversationId;
  useLayoutEffect(() => {
    for (const id of commands.current.keys()) {
      if (typeof id === 'symbol' && !draft?.live.has(id)) commands.current.delete(id);
    }
  }, [draft?.live]);

  const pending = useCallback((message: string, attachments?: SteerAttachment[]) => {
    const item = key ? commands.current.get(key) : undefined;
    return item?.conversationId === conversationId && item.message === message
      && JSON.stringify(item.attachments) === JSON.stringify(attachments) ? item : undefined;
  }, [key, conversationId]);
  const hasPendingSteer = useCallback((message: string, attachments?: SteerAttachment[]) =>
    !!pending(message, attachments), [pending]);

  const sendSteer = useCallback((message: string, attachments?: SteerAttachment[]): Promise<SteerReceipt> | null => {
    const owner = draft?.owner ?? sendOwner();
    if (!key || !conversationId || !sameOwner(owner)) return null;
    const active = streamingMessageId ? useMessageStore.getState().getMessage(streamingMessageId) : undefined;
    const previous = pending(message, attachments);
    if (previous?.state === 'sending') return null;
    if (previous?.state === 'unknown') {
      refreshSteers(conversationId);
      return lookupSteer(previous, owner).then(status => {
        if (!status) return 'unknown';
        if (commands.current.get(key) === previous) commands.current.delete(key);
        return status === 'withdrawn' || status === 'unprocessed' ? status : true;
      });
    }
    if (previous && active?.task_id && previous.taskId !== active.task_id) {
      commands.current.delete(key);
      return Promise.resolve('changed');
    }
    if (active?.conversation_id && active.conversation_id !== conversationId) return null;
    const taskId = active?.task_id ?? previous?.taskId;
    if (!taskId) return null;
    const command: Command = previous ?? {
      taskId, conversationId, message, attachments, requestId: crypto.randomUUID(), state: 'sending',
    };
    command.state = 'sending';
    commands.current.set(key, command);
    return new Promise(resolve => {
      const finish = (result: SteerReceipt) => {
        window.clearTimeout(timer);
        window.removeEventListener('chat:steer-result', receive);
        if (result === false || result === 'unknown') command.state = result === false ? 'unsent' : 'unknown';
        else if (commands.current.get(key) === command) commands.current.delete(key);
        if (sameOwner(owner) && result !== false) refreshSteers(conversationId);
        resolve(result);
      };
      const receive = (event: Event) => {
        const result = (event as CustomEvent).detail;
        if (!sameOwner(owner) || result?.task_id !== taskId || result.conversation_id !== conversationId
          || result.payload?.request_id !== command.requestId) return;
        const outcome = result.payload.outcome;
        finish(outcome === 'window_closed' ? 'window_closed'
          : outcome === 'enqueued' || outcome === 'control_applied' ? true : 'unknown');
      };
      const timer = window.setTimeout(() => finish('unknown'), 8_000);
      window.addEventListener('chat:steer-result', receive);
      window.dispatchEvent(new CustomEvent('chat:user-steer', {
        detail: { ...command, retry: !!previous, onUnsent: () => finish(false) },
      }));
    });
  }, [key, conversationId, draft?.owner, pending, streamingMessageId]);
  return {hasPendingSteer, sendSteer};
}
