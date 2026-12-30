import { request, type RequestOwner } from './api';
import { sameOwner } from './sendReceipts';

const stages = ['enqueued', 'delivered', 'processed', 'unprocessed', 'withdrawn', 'control_accepted'] as const;
export interface SteerRow {
  conversation_id: string;
  task_id: string;
  event_id: string;
  request_id: string;
  status: typeof stages[number];
  message_sha256?: string;
  can_withdraw: boolean;
  message: string;
}

export function refreshSteers(conversationId: string) {
  window.dispatchEvent(new CustomEvent('chat:refresh-steers', {detail: conversationId}));
}

export async function readSteers(conversationId: string, owner: RequestOwner, requestId?: string) {
  const result = await request<{items: SteerRow[]}>({
    method: 'GET', url: '/tasks/steer/receipts', expectedOwner: owner,
    params: {conversation_id: conversationId, request_id: requestId},
  });
  if (!sameOwner(owner) || !Array.isArray(result?.items)) throw new Error('无法核对追加状态');
  return result.items.filter(row => row.conversation_id === conversationId &&
    stages.includes(row.status) && !!row.event_id && !!row.task_id && !!row.request_id &&
    (row.status !== 'control_accepted' || !!requestId));
}

export async function lookupSteer(command: {conversationId: string; taskId: string; requestId: string; message: string; attachments?: unknown[]}, owner: RequestOwner) {
  try {
    const items = await readSteers(command.conversationId, owner, command.requestId);
    const matches = items.filter(row => row.task_id === command.taskId && row.request_id === command.requestId);
    if (matches.length !== 1) return undefined;
    const row = matches[0];
    if (row.status === 'control_accepted') {
      if (command.attachments?.length || !row.message_sha256) return undefined;
      const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(command.message.trim()));
      const hex = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('');
      if (row.message_sha256 !== hex || !sameOwner(owner)) return undefined;
    } else if (row.message !== command.message.trim()) return undefined;
    return row.status;
  } catch {
    return undefined;
  }
}

export async function withdrawSteer(row: SteerRow, owner: RequestOwner) {
  const {conversation_id, task_id, request_id, event_id} = row;
  const updated = await request<SteerRow>({
    method: 'POST', url: '/tasks/steer/withdraw', expectedOwner: owner,
    data: {conversation_id, task_id, request_id, event_id},
  });
  return sameOwner(owner) && updated?.conversation_id === conversation_id && updated.task_id === task_id &&
    updated.request_id === request_id && updated.event_id === event_id && updated.status === 'withdrawn';
}
