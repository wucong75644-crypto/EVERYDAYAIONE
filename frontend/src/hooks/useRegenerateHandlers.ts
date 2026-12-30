/**
 * 重新生成处理器 Hook
 *
 * 提供统一的消息重新生成入口，使用 sendMessage 实现
 */

import { useCallback, useRef } from 'react';
import { type Message } from '../stores/useMessageStore';
import { sendMessage, determineMessageType, extractModelId, extractGenerationParams } from '../services/messageSender';
import { useWebSocketContext } from '../contexts/WebSocketContext';
import { toast } from 'react-hot-toast';
import { logger } from '../utils/logger';
import { sendOwner, sameOwner } from '../services/sendReceipts';
import { chatImageService } from '../services/chatImage';

interface RegenerateHandlersOptions {
  conversationId: string | null;
  setMessages: (updater: Message[] | ((prev: Message[]) => Message[])) => void;
}

export function useRegenerateHandlers(options: RegenerateHandlersOptions) {
  const { conversationId, setMessages } = options;
  const replayRequests = useRef(new Map<string, string>());
  const replayInFlight = useRef(new Set<string>());

  // 获取 WebSocket 上下文
  const { subscribeTaskWithMapping } = useWebSocketContext();

  const replayFrozenImage = useCallback(async (message: Message) => {
    const sourceId = message.generation_params?.task_id;
    if (typeof sourceId !== 'string' || !conversationId) throw new Error('图片缺少原始任务身份');
    const owner = sendOwner();
    const key = `chat-image-replay:${owner.userId}:${owner.orgId}:${conversationId}:${sourceId}`;
    if (replayInFlight.current.has(key)) return;
    replayInFlight.current.add(key);
    try {
      const previousId = replayRequests.current.get(key) || sessionStorage.getItem(key);
      if (!previousId) {
        const details = await chatImageService.details(sourceId);
        if (!sameOwner(owner) || details.task_id !== sourceId || details.message_id !== message.id
          || !details.can_replay || details.current_attempt === false) {
          throw new Error('该图片暂不可重新生成，请核对原任务状态和权限。');
        }
      }
      const requestId = previousId || crypto.randomUUID();
      replayRequests.current.set(key, requestId);
      sessionStorage.setItem(key, requestId);
      // Preserve this request ID after a lost HTTP response. The next click
      // recovers its receipt instead of creating a second paid generation.
      const accepted = await chatImageService.replay(sourceId, requestId);
      if (!sameOwner(owner) || (accepted.conversation_id && accepted.conversation_id !== conversationId)) return;
      replayRequests.current.delete(key);
      sessionStorage.removeItem(key);
      setMessages(previous => {
        const current = previous.find(item => item.id === accepted.message_id);
        // A completion can beat the HTTP response. Never turn that result back into pending.
        if (current?.generation_params?.task_id === accepted.task_id
            && (current.status === 'completed' || current.status === 'failed')) return previous;
        // A later retry may already own this same slot before an older HTTP response arrives.
        if (current?.generation_params?.task_id && current.generation_params.task_id !== sourceId
            && current.generation_params.task_id !== accepted.task_id) return previous;
        const pending: Message = {
          ...(current || message), id: accepted.message_id, conversation_id: conversationId, role: 'assistant',
          status: 'pending', is_error: false, error: undefined, credits_cost: 0,
          content: [{ type: 'image', url: null }],
          created_at: current?.created_at || (accepted.message_id === message.id ? message.created_at : new Date().toISOString()),
          context_revision: accepted.context_revision ?? current?.context_revision,
          generation_params: { ...(current || message).generation_params,
            origin: 'chat_image', task_id: accepted.task_id, type: 'image', num_images: 1,
            source_task_id: sourceId, submission_state: accepted.submission_state },
        };
        return current ? previous.map(item => item.id === accepted.message_id ? pending : item) : [...previous, pending];
      });
      subscribeTaskWithMapping(accepted.task_id, conversationId);
    } finally {
      replayInFlight.current.delete(key);
    }
  }, [conversationId, setMessages, subscribeTaskWithMapping]);

  const generate = useCallback(async (target: Message, user: Message, imageIndex?: number) => {
    if (!conversationId || target.conversation_id !== conversationId || target.role !== 'assistant') return;
    const key = JSON.stringify([conversationId, target.id]);
    if (replayInFlight.current.has(key)) return;
    replayInFlight.current.add(key);
    try {
      if (target.generation_params?.origin === 'chat_image') {
        await replayFrozenImage(target);
        return;
      }
      if (user.role !== 'user' || user.conversation_id !== conversationId ||
          (target.reply_to_message_id && user.id !== target.reply_to_message_id) ||
          (target.turn_id && target.turn_id !== user.turn_id)) {
        throw new Error('无法核对原始输入，请重新选择。');
      }
      const phase = target.generation_params?.submission_state;
      if ((target.status !== 'completed' && target.status !== 'failed') ||
          target.generation_params?.can_replay === false ||
          ['uncertain', 'unknown', 'acceptance_unknown', 'outcome_unknown'].includes(String(phase)) ||
          target.content.some(part => part.type === 'tool_step' && part.execution_status === 'uncertain')) {
        throw new Error('暂不可重新生成，请先核对原任务状态及权限。');
      }
      const type = determineMessageType(target);
      // A failed reply can still contain accepted work. The regenerate action
      // is explicit new work. Unconfirmed submissions use the receipt reader.
      await sendMessage({
        conversationId, expectedOwner: sendOwner(), content: user.content,
        generationType: imageIndex === undefined || type === 'image_ecom' ? type : 'image',
        model: extractModelId(target),
        operation: imageIndex === undefined ? 'regenerate' : 'regenerate_single',
        originalMessageId: target.id, subscribeTask: subscribeTaskWithMapping,
        params: {
          ...extractGenerationParams(target),
          ...(imageIndex === undefined ? {} : { image_index: imageIndex }),
          _reply_source: { id: user.id, turn: user.turn_id,
            revision: user.context_revision, reply_revision: target.context_revision },
        },
      });
    } catch (error) {
      logger.error('regenerate', 'Regenerate failed', error);
      toast.error(error instanceof Error ? error.message : '重新生成失败');
    } finally {
      replayInFlight.current.delete(key);
    }
  }, [conversationId, subscribeTaskWithMapping, replayFrozenImage]);
  const handleRegenerateSingle = useCallback((target: Message, index: number, user: Message) =>
    generate(target, user, index), [generate]);

  return { handleRegenerate: generate, handleRegenerateSingle };
}
