import type { AudioPart, TextQuote } from '../../types/message';
/**
 * 文本消息处理 Hook
 * 负责聊天消息的发送和流式响应
 *
 * 使用统一的 sendMessage API
 */

import { useDraftScope } from '../useDraftSlot';
import { sameOwner, sendOwner, keepPendingRecording } from '../../services/sendReceipts';
import { ApiRequestError } from '../../services/api';
import type { KnowledgeReference } from '../../services/knowledgeReferences';
import { type UnifiedModel } from '../../constants/models';
import { type Message } from '../../stores/useMessageStore';
import {
  sendMessage,
  createTextContent,
  createTextWithImages,
  createTextWithFiles,
  createTextWithAttachments,
  type ImageInputInfo,
  type OrderedAttachmentInput,
} from '../../services/messageSender';
import { useWebSocketContext } from '../../contexts/WebSocketContext';
import { tabSync } from '../../utils/tabSync';
import { logger } from '../../utils/logger';
import { type PermissionMode } from '../useSettingsManager';
import type { SkillSelection } from '../../services/skills';

interface UseTextMessageHandlerParams {
  selectedModel: UnifiedModel;
  thinkingEffort?: 'minimal' | 'low' | 'medium' | 'high';
  deepThinkMode?: boolean;
  permissionMode?: PermissionMode;
  temperature?: number;
  topP?: number;
  topK?: number;
  maxOutputTokens?: number;
  onMessagePending: (message: Message) => void;
  onMessageSent: (aiMessage?: Message | null) => void;
}

export function useTextMessageHandler({
  selectedModel,
  thinkingEffort,
  deepThinkMode,
  permissionMode,
  temperature,
  topP,
  topK,
  maxOutputTokens,
  onMessagePending,
}: UseTextMessageHandlerParams) {
  // 获取 WebSocket 订阅函数
  const { subscribeTaskWithMapping, unsubscribeTask } = useWebSocketContext();

  const owner = useDraftScope()?.owner ?? sendOwner();
  const handleChatMessage = async (
    messageContent: string,
    currentConversationId: string,
    imageUrls: string[] | ImageInputInfo[] | null = null,
    files: { url: string; name: string; mime_type: string; size: number; workspace_path?: string }[] | null = null,
    extraParams: Record<string, unknown> | null = null,
    orderedAttachments: OrderedAttachmentInput[] | null = null,
    selectedSkill?: SkillSelection,
    recording?: {part: AudioPart; blob: Blob},
    quote?: TextQuote,
  ) => {
    const clientRequestId = crypto.randomUUID();
    try {
      if (!sameOwner(owner)) throw new ApiRequestError('SESSION_CHANGED', '账号或组织已切换，请重新核对。', 403);
      const identifiers = {
        clientRequestId, userMessageId: crypto.randomUUID(),
        assistantMessageId: crypto.randomUUID(), clientTaskId: crypto.randomUUID(),
      };
      const {knowledge_refs: knowledgeRefs, ...modelExtraParams} = extraParams ?? {};
      const parts = orderedAttachments?.length
        ? createTextWithAttachments(messageContent, orderedAttachments)
        : files?.length
        ? createTextWithFiles(messageContent, imageUrls, files)
        : imageUrls?.length
          ? createTextWithImages(messageContent, imageUrls)
          : createTextContent(messageContent);

      const content = recording && !messageContent && !quote
        ? parts.filter(part => part.type !== 'text') : parts;
      if (quote) {
        const text = content.find(part => part.type === 'text');
        if (!text) throw new Error('缺少引用说明，请补充正文。');
        text.quote = quote;
      }
      if (recording) content.push(recording.part);

      // 立即触发侧边栏乐观更新（不等待 API 返回）
      onMessagePending({
        id: identifiers.userMessageId,
        client_request_id: identifiers.clientRequestId,
        conversation_id: currentConversationId,
        role: 'user',
        content,
        status: 'completed',
        created_at: new Date().toISOString(),
      } as Message);

      // 广播聊天开始事件给其他标签页
      tabSync.broadcast('chat_started', { conversationId: currentConversationId });

      // 调用统一发送器
      await sendMessage({
        expectedOwner: owner,
        identifiers,
        conversationId: currentConversationId,
        content,
        generationType: 'chat',
        model: selectedModel.id,
        selectedSkill,
        knowledgeRefs: knowledgeRefs as KnowledgeReference[] | undefined,
        params: {
          thinking_effort: thinkingEffort,
          thinking_mode: deepThinkMode ? 'deep_think'
            : selectedModel.capabilities.thinkingRequired ? 'default' : 'disabled',
          permission_mode: permissionMode || 'auto',
          temperature,
          top_p: topP,
          top_k: topK,
          max_output_tokens: maxOutputTokens,
          ...modelExtraParams,  // 电商图模式: image_task_meta 等
        },
        subscribeTask: subscribeTaskWithMapping,
        unsubscribeTask,
      });

      // 注意：流式内容由 WebSocketContext 处理（message_chunk 消息）
      // 消息完成也由 WebSocket 推送触发状态更新

    } catch (error) {
      if (recording && error instanceof ApiRequestError && error.sendDisposition === 'uncertain') {
        keepPendingRecording(clientRequestId, recording.blob);
      }
      logger.error('chatHandler', 'Chat message failed', error);
      throw error;
    }
  };

  return { handleChatMessage };
}
