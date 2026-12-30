import { create } from 'zustand';
import { useAuthStore } from '../stores/useAuthStore';
import { useMessageStore } from '../stores/useMessageStore';
import { normalizeMessage } from '../utils/messageUtils';
import { request, type RequestOwner } from './api';
import { getMessage } from './message';
import type { SendIdentifiers, SendOptions } from './messageSendLifecycle';

interface ReceiptKey extends SendIdentifiers, RequestOwner {
  conversationId: string;
  originalMessageId?: string;
}
type Tracking = Pick<SendOptions, 'subscribeTask' | 'unsubscribeTask'>;
interface Receipt {
  status: 'accepted' | 'unknown';
  kind?: 'control';
  user_message_id?: string | null;
  assistant_message_id?: string | null;
  task_id?: string | null;
}

export function sendOwner(): RequestOwner {
  const { user, currentOrgId } = useAuthStore.getState();
  return { userId: user?.id ?? null, orgId: currentOrgId };
}

export function sameOwner(owner: RequestOwner, current = sendOwner()) {
  return owner.userId === current.userId && owner.orgId === current.orgId;
}

// Save only correlation IDs, even when called with a larger SendContext.
// A tab reload can interrupt the original POST before the catch block runs.
const storageKey = 'chat.pending-receipts.v1';
function identity({ userId, orgId, conversationId, clientRequestId, userMessageId,
  assistantMessageId, clientTaskId, originalMessageId }: ReceiptKey): ReceiptKey {
  return { userId, orgId, conversationId, clientRequestId, userMessageId, assistantMessageId, clientTaskId,
    ...(originalMessageId ? { originalMessageId } : {}) };
}

function readSession(): ReceiptKey[] {
  try {
    const rows = JSON.parse(sessionStorage.getItem(storageKey) || '[]');
    if (!Array.isArray(rows)) return [];
    return rows.filter(Boolean).map(identity).filter(key => Object.entries(key).every(([name, id]) =>
      (name === 'orgId' && id === null) || (typeof id === 'string' && /^[\w-]{1,128}$/.test(id))));
  } catch {
    return [];
  }
}

// Audio bytes stay only in memory while an accepted response is unconfirmed.
export const pendingRecordings = new WeakMap<ReceiptKey, Blob>();
export function keepPendingRecording(requestId: string, blob: Blob) {
  const key = saved.find(row => sameOwner(row) && row.clientRequestId === requestId);
  if (key) {
    pendingRecordings.set(key, blob);
    publish();
  }
}
const saved = readSession();
useAuthStore.subscribe((current, prior) => {
  if (current.user?.id !== prior.user?.id || current.currentOrgId !== prior.currentOrgId) {
    saved.forEach(key => pendingRecordings.delete(key));
  }
});
const active = new Set<ReceiptKey>();
export const usePendingReceipts = create<ReceiptKey[]>(() => [...saved]);

function publish() {
  try {
    if (saved.length) sessionStorage.setItem(storageKey, JSON.stringify(saved));
    else sessionStorage.removeItem(storageKey);
  } catch { /* Storage may be disabled. Keep the same in-memory check available. */ }
  usePendingReceipts.setState(saved.filter(row => !active.has(row)), true);
}

export function pendingReply(conversationId: string, originalMessageId: string) {
  return saved.find(row => sameOwner(row) && row.conversationId === conversationId
    && (row.originalMessageId === originalMessageId || row.assistantMessageId === originalMessageId));
}

export function registerSend(conversationId: string, ids: SendIdentifiers, owner = sendOwner(), originalMessageId?: string) {
  const key = identity({ ...ids, conversationId, ...owner, originalMessageId });
  active.add(key);
  saved.push(key);
  publish();
  return key;
}

export function settleSend(key: ReceiptKey, unknown = false) {
  active.delete(key);
  const index = saved.indexOf(key);
  if (!unknown && index >= 0) { pendingRecordings.delete(key); saved.splice(index, 1); }
  publish();
}

function clearEmptyPlaceholder(key: ReceiptKey) {
  const store = useMessageStore.getState();
  const current = store.optimisticMessages?.get(key.conversationId)?.find(m => m.id === key.assistantMessageId);
  if (current?.status === 'streaming' && current.content.every(p => p.type === 'text' && !p.text)) {
    if (store.streamingMessages.get(key.conversationId) === key.assistantMessageId) {
      store.completeStreaming(key.conversationId);
    }
    store.removeOptimisticMessage(key.conversationId, key.assistantMessageId);
  }
}

// Never turn an unconfirmed message into a running task or a retry button.
export function releaseUnconfirmedSend(key: ReceiptKey) {
  if (!sameOwner(key)) return;
  clearEmptyPlaceholder(key);
  useMessageStore.getState().removeOptimisticMessage(key.conversationId, key.userMessageId);
}

async function reconcile(key: ReceiptKey, tracking: Tracking): Promise<boolean> {
  const { conversationId, userId, orgId } = key;
  if (!sameOwner(key)) return false;
  const owner = { userId, orgId };
  try {
    const receipt = await request<Receipt>({
      method: 'GET', url: `/conversations/${encodeURIComponent(conversationId)}/messages/receipt`,
      params: {
        client_request_id: key.clientRequestId,
        client_task_id: key.clientTaskId,
        assistant_message_id: key.assistantMessageId,
      },
      expectedOwner: owner,
    });
    if (receipt.status !== 'accepted' || !sameOwner(key)) return false;
    if (receipt.kind === 'control') {
      releaseUnconfirmedSend(key);
      tracking.unsubscribeTask?.(key.clientTaskId);
    } else if (key.originalMessageId === key.assistantMessageId) {
      // An in-place regeneration has no new user row. Never let a delayed
      // receipt overwrite a newer execution that now owns this slot.
      if (receipt.assistant_message_id !== key.assistantMessageId) return false;
      const assistant = await getMessage(conversationId, key.assistantMessageId, owner);
      if (!sameOwner(key) || assistant.id !== key.assistantMessageId ||
          assistant.conversation_id !== conversationId || assistant.role !== 'assistant') return false;
      if (assistant.task_id === key.clientTaskId || (receipt.task_id && assistant.task_id === receipt.task_id)) {
        const store = useMessageStore.getState();
        store.addMessage(conversationId, normalizeMessage(assistant));
        if (assistant.status === 'streaming' || assistant.status === 'pending') {
          tracking.subscribeTask?.(key.clientTaskId, conversationId);
        }
      }
    } else {
      if (!receipt.user_message_id || receipt.assistant_message_id !== key.assistantMessageId) return false;
      const [user, assistant] = await Promise.all([
        getMessage(conversationId, receipt.user_message_id, owner),
        getMessage(conversationId, key.assistantMessageId, owner),
      ]);
      if (!sameOwner(key) || user.id !== receipt.user_message_id || assistant.id !== key.assistantMessageId ||
          user.conversation_id !== conversationId || assistant.conversation_id !== conversationId ||
          user.role !== 'user' || assistant.role !== 'assistant') return false;
      const store = useMessageStore.getState();
      const original = normalizeMessage(user);
      const reply = normalizeMessage(assistant);
      store.addMessage(conversationId, original);
      store.removeOptimisticMessage(conversationId, key.userMessageId);
      const current = store.getMessage(reply.id);
      const terminal = (status?: string) => status === 'completed' || status === 'failed' || status === 'interrupted';
      if (!terminal(current?.status) && terminal(reply.status)) {
        if (store.streamingMessages?.get(conversationId) === reply.id) store.completeStreaming(conversationId);
        store.removeOptimisticMessage(conversationId, reply.id);
        store.updateMessage(reply.id, reply);
      }
      store.addMessage(conversationId, reply);
      if (terminal(current?.status) || terminal(reply.status)) {
        tracking.unsubscribeTask?.(key.clientTaskId);
      } else {
        if (!active.has(key)) tracking.subscribeTask?.(key.clientTaskId, conversationId);
        if (receipt.task_id && key.clientTaskId !== receipt.task_id) {
          tracking.subscribeTask?.(receipt.task_id, conversationId);
        }
      }
    }
    settleSend(key);
    return true;
  } catch {
    // A receipt or history read failure cannot prove rejection.
    return false;
  }
}

const checks = new Map<ReceiptKey, Promise<boolean>>();
export function checkSend(key: ReceiptKey, tracking: Tracking = {}) {
  const current = checks.get(key);
  if (current) return current;
  const check = reconcile(key, tracking).finally(() => checks.delete(key));
  checks.set(key, check);
  return check;
}
