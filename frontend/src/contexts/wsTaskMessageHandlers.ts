/** WebSocket 任务完成、失败与图片 partial update 处理。 */

import { normalizeMessage, type Message } from '../stores/useMessageStore';
import { useAuthStore } from '../stores/useAuthStore';
import { toast } from 'react-hot-toast';
import { logger } from '../utils/logger';
import { tabSync } from '../utils/tabSync';
import { staleImageAttempt } from '../utils/chatImageAttempt';
import { parseContentPart } from '../schemas/messageProtocol';
import {
  cleanupTaskSubscription,
  flushChunkBuffer,
  isIndependentMediaChild,
  type HandlerDeps,
  type WSIncomingMessage,
} from './wsMessageHandlerShared';

type NormalizeInput = Parameters<typeof normalizeMessage>[0];


function handleTaskDoneWithMessage(
  deps: HandlerDeps,
  taskId: string,
  messageData: Record<string, unknown>,
  conversationId: string,
): boolean {
  const store = deps.getStore();
  const normalized = normalizeMessage(messageData as NormalizeInput);
  const existing = store.getMessage(normalized.id);
  const alreadyCompleted = existing?.status === 'completed';

  logger.info('ws:done', alreadyCompleted
    ? 'message already completed by stream_end, persisting DB data'
    : 'processing message', {
    taskId,
    conversationId,
    messageId: normalized.id,
  });

  const status = normalized.status === 'failed' ? 'failed' as const : 'completed' as const;
  const updateData = { ...normalized, status };
  store.updateMessage(normalized.id, updateData);
  store.addMessage(conversationId, updateData);

  if (status === 'failed') {
    store.failTask(taskId, '生成失败');
  } else {
    store.completeTask(taskId);
  }

  const context = deps.operationContextRef.current.get(taskId);
  context?.onComplete?.(normalized);
  deps.operationContextRef.current.delete(taskId);
  return !alreadyCompleted;
}

function handleTaskFailure(
  deps: HandlerDeps,
  taskId: string,
  error: { message?: string } | undefined,
): void {
  const message = error?.message || '生成失败';
  deps.getStore().failTask(taskId, message);
  const context = deps.operationContextRef.current.get(taskId);
  context?.onError?.(new Error(message));
  deps.operationContextRef.current.delete(taskId);
  cleanupTaskSubscription(deps, taskId);
}

function flushPendingChunks(deps: HandlerDeps): void {
  if (deps.chunkBufferRef.current.size === 0) return;
  if (deps.flushTimerRef.current) {
    clearTimeout(deps.flushTimerRef.current);
    deps.flushTimerRef.current = null;
  }
  flushChunkBuffer(deps);
}

function completeConversation(
  deps: HandlerDeps,
  conversationId: string | undefined,
  messageId: string | undefined,
  isNewlyCompleted: boolean,
): void {
  if (!conversationId || !isNewlyCompleted) return;
  const store = deps.getStore();
  const ownsStreamingSlot = !!messageId
    && store.getStreamingMessageId(conversationId) === messageId;
  if (ownsStreamingSlot) {
    store.completeStreaming(conversationId);
  }
  store.markConversationCompleted(conversationId);
  if (ownsStreamingSlot) {
    store.setIsSending(false);
  }
  tabSync.broadcast('message_completed', { conversationId, messageId });
}

function notifyMessageDone(message: Record<string, unknown> | undefined): void {
  if (message?.status === 'failed') {
    toast.error('生成失败');
    return;
  }
  // message_done closes a chat turn even when its tools never ran.
  // A media batch can also be marked completed with failed output slots.
  if (message?.status !== 'completed' || !Array.isArray(message.content)) return;
  const params = message.generation_params as Message['generation_params'];
  const generationType = params?.type ?? (params?.origin === 'chat_image' ? 'image'
    : params?.origin === 'agent_video' ? 'video' : undefined);
  const type = generationType === 'image_ecom' ? 'image' : generationType;
  if (type !== 'image' && type !== 'video' && type !== 'audio') return;
  const outputs = message.content.filter(part => part?.type === type);
  const expected = type === 'image' ? params?.num_images : 1;
  if (outputs.length > 0 && (expected == null || outputs.length === expected)
    && outputs.every(part => !part.failed && typeof part.url === 'string' && part.url.trim())) {
    toast.success('生成完成');
  }
}

function notifyWorkspaceChanged(messageData: Record<string, unknown> | undefined): void {
  const content = messageData?.content;
  if (!Array.isArray(content)) return;
  const hasWorkspaceFile = content.some((part) => (
    part && typeof part === 'object' && typeof part.workspace_path === 'string'
  ));
  if (hasWorkspaceFile) window.dispatchEvent(new CustomEvent('workspace:changed'));
}

function finishMessageWithoutTask(
  deps: HandlerDeps,
  messageId: string | undefined,
  messageData: Record<string, unknown> | undefined,
): void {
  const store = deps.getStore();
  if (messageData) {
    const normalized = normalizeMessage(messageData as NormalizeInput);
    const status = normalized.status === 'failed' ? 'failed' as const : 'completed' as const;
    store.updateMessage(messageId || normalized.id, { ...normalized, status });
  } else if (messageId) {
    store.setStatus(messageId, 'completed');
  }
}

export function handleMessageDone(deps: HandlerDeps, msg: WSIncomingMessage): void {
  const { task_id, message_id, conversation_id } = msg;
  const messageData = (msg.message ?? msg.payload?.message) as Record<string, unknown> | undefined;
  const effectiveMessageId = message_id
    || (typeof messageData?.id === 'string' ? messageData.id : undefined);
  const params = messageData?.generation_params as Record<string, unknown> | undefined;
  const existing = effectiveMessageId ? deps.getStore().getMessage(effectiveMessageId) : undefined;
  const childMedia = isIndependentMediaChild(params?.origin)
    || isIndependentMediaChild(existing?.generation_params?.origin);
  if (staleImageAttempt(existing, task_id, messageData)) {
    if (task_id) cleanupTaskSubscription(deps, task_id);
    return;
  }
  if (!childMedia) flushPendingChunks(deps);

  logger.info('ws:message', 'done received', {
    taskId: task_id,
    messageId: effectiveMessageId,
    conversationId: conversation_id,
  });

  const effectiveConversationId = conversation_id
    || (task_id ? deps.taskConversationMapRef.current.get(task_id) : undefined);
  let isNewlyCompleted = true;

  if (task_id) {
    if (messageData && effectiveConversationId) {
      isNewlyCompleted = handleTaskDoneWithMessage(
        deps,
        task_id,
        messageData,
        effectiveConversationId,
      );
    } else if (message_id) {
      const store = deps.getStore();
      store.setStatus(message_id, 'completed');
      store.completeTask(task_id);
    }
    cleanupTaskSubscription(deps, task_id);
  } else {
    finishMessageWithoutTask(deps, message_id, messageData);
  }

  if (!childMedia) completeConversation(deps, effectiveConversationId, effectiveMessageId, isNewlyCompleted);
  // Child tasks have no input-operation callback to refresh their settled balance.
  if (childMedia && isNewlyCompleted) void useAuthStore.getState().refreshUser();
  const replay = existing?.status === messageData?.status
    && (!task_id || !existing?.generation_params?.task_id || existing.generation_params.task_id === task_id);
  if (isNewlyCompleted && !replay) notifyMessageDone(messageData);
  notifyWorkspaceChanged(messageData);
}

function buildImageFailureContent(existing: Message, errorText: string, errorCode?: string): Message['content'] {
  const count = Math.max(1, Number(existing.generation_params?.num_images ?? 1));
  return Array.from({ length: count }, (_, index) => {
    const part = existing.content[index];
    if (part?.type === 'image' && part.url) return part;
    return { type: 'image' as const, url: null, failed: true, error: errorText, error_code: errorCode };
  });
}

function failMessage(
  deps: HandlerDeps,
  messageId: string,
  error: { code?: string; message?: string } | undefined,
  snapshot?: Record<string, unknown>,
): void {
  const store = deps.getStore();
  const errorText = error?.message || '生成失败';
  const existing = store.getMessage(messageId);
  if (existing?.generation_params?.type === 'image') {
    store.updateMessage(messageId, {
      status: 'failed', is_error: false,
      error: { code: error?.code ?? 'UNKNOWN', message: errorText },
      content: buildImageFailureContent(existing, errorText, error?.code),
    });
    return;
  }
  const content = snapshot?.id === messageId
    ? normalizeMessage(snapshot as NormalizeInput).content
    : existing?.content ?? [];
  const last = content[content.length - 1];
  const hasErrorText = last?.type === 'text' && last.text.trim() === errorText;
  store.updateMessage(messageId, {
    status: 'failed', is_error: true,
    error: { code: error?.code ?? 'UNKNOWN', message: errorText },
    content: hasErrorText ? content : [
      ...content,
      { type: 'text', text: `${content.length ? '\n\n' : ''}${errorText}` },
    ],
  });
}

export function handleMessageError(deps: HandlerDeps, msg: WSIncomingMessage): void {
  const { task_id, message_id, conversation_id } = msg;
  const error = (msg.error ?? msg.payload?.error) as { code?: string; message?: string } | undefined;
  const snapshot = (msg.message ?? msg.payload?.message) as Record<string, unknown> | undefined;

  const childMedia = isIndependentMediaChild(message_id
    ? deps.getStore().getMessage(message_id)?.generation_params?.origin : undefined);
  if (staleImageAttempt(message_id ? deps.getStore().getMessage(message_id) : undefined, task_id, snapshot)) {
    if (task_id) cleanupTaskSubscription(deps, task_id);
    return;
  }
  if (!childMedia) flushPendingChunks(deps);

  logger.error('ws:message', 'error received', undefined, {
    taskId: task_id,
    messageId: message_id,
    error,
  });

  const store = deps.getStore();
  if (message_id) failMessage(deps, message_id, error, snapshot);

  if (task_id) handleTaskFailure(deps, task_id, error);
  const ownsStreamingSlot = !!conversation_id
    && !!message_id
    && store.getStreamingMessageId(conversation_id) === message_id;
  if (ownsStreamingSlot && !childMedia) {
    store.completeStreaming(conversation_id);
    store.setIsSending(false);
  }
  if (childMedia) void useAuthStore.getState().refreshUser();
  toast.error(error?.message || '生成失败');
}

export function handleImagePartialUpdate(
  deps: HandlerDeps,
  msg: WSIncomingMessage,
): void {
  const { message_id } = msg;
  const payload = (msg.payload || {}) as {
    image_index?: number;
    content_part?: unknown;
    completed_count?: number;
    total_count?: number;
    error?: string;
    error_code?: string;
  };
  const { image_index, content_part, completed_count, total_count, error, error_code } = payload;
  if (!message_id || image_index === undefined) return;

  logger.info('ws:image', 'partial update', {
    messageId: message_id,
    imageIndex: image_index,
    progress: `${completed_count}/${total_count}`,
    hasError: !!error,
  });

  const store = deps.getStore();
  const existing = store.getMessage(message_id);
  if (!existing || staleImageAttempt(existing, msg.task_id)) return;
  const content = [...(existing.content || [])];
  while (content.length <= image_index) {
    content.push({ type: 'image', url: null } as Message['content'][number]);
  }

  if (error) {
    content[image_index] = {
      type: 'image', url: null, failed: true, error, error_code,
    } as Message['content'][number];
  } else if (content_part) {
    const parsed = parseContentPart(content_part, {
      messageId: message_id,
      source: 'ws:image_partial_update',
    });
    if (!parsed || parsed.type !== 'image') return;
    content[image_index] = parsed;
  }
  store.updateMessage(message_id, { content });

  const updatedPart = content[image_index];
  if (updatedPart.type === 'image' && updatedPart.workspace_path) {
    window.dispatchEvent(new CustomEvent('workspace:changed'));
  }
}

/** Apply the acknowledgement for a natural-language pause/cancel command. */
export function handleControlResult(
  deps: HandlerDeps,
  msg: WSIncomingMessage,
): void {
  const payload = (msg.payload || {}) as {
    action?: 'pause' | 'resume' | 'cancel';
    outcome?: string;
  };
  const action = payload.action;
  const conversationId = msg.conversation_id;
  const messageId = msg.message_id
    || (conversationId ? deps.getStore().getStreamingMessageId(conversationId) : undefined);
  if (!action || !conversationId) return;

  logger.info('ws:control', 'control_result', {
    action,
    outcome: payload.outcome,
    taskId: msg.task_id,
    messageId,
  });

  if (action === 'resume') return;
  if (messageId) {
    const existing = deps.getStore().getMessage(messageId);
    const alreadyMarked = existing?.content.some((part) => part.type === 'interrupt_marker');
    const reason = action === 'pause' ? 'user_pause' : 'user_cancel';
    deps.getStore().updateMessage(messageId, {
      status: 'interrupted',
      content: alreadyMarked
        ? existing!.content
        : [
            ...(existing?.content || []),
            {
              type: 'interrupt_marker',
              interrupted_at: new Date().toISOString(),
              reason,
            },
          ],
    });
  }
  if (msg.task_id) cleanupTaskSubscription(deps, msg.task_id);
  deps.getStore().completeStreaming(conversationId);
  deps.getStore().setIsSending(false);
}
