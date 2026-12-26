import { textBytes, type ContentTextPosition, type ContentDeliveryStatus } from '../../utils/contentDelivery';
/**
 * 流式消息 Slice
 *
 * 管理流式消息状态和乐观更新
 */

import type { StateCreator } from 'zustand';
import type { ContentPart, Message, GenerationParams, TextPart, ToolStepPart } from '../../types/message';
import { createOptimisticMessageActions } from './optimisticMessageActions';
import { createStreamingLifecycleActions } from './streamingLifecycleActions';
import { createStreamingUiActions } from './streamingUiActions';
import { inheritStreamingTextDisplaySnapshot, markStreamingTextDisplaySnapshot } from '../../utils/streamingTextDisplay';

// ============================================================
// 类型定义
// ============================================================

function removeInitialPlaceholder(content: ContentPart[]) {
  const first = content[0];
  if (first?.type === 'text' && !first.text && !first.content_delivery_id && !first.content_artifact_id) {
    content.shift();
  }
}

// Only provisional plain text can absorb another chunk or its final block.
// Weak identity keeps this local to the stream, outside persisted messages.
const openText = new WeakSet<TextPart>();
function streamingText(text: string): TextPart {
  const part: TextPart = { type: 'text', text };
  openText.add(part);
  return part;
}

export interface StreamingSlice {
  /** 发送状态 */
  isSending: boolean;

  /** 流式消息状态: conversationId -> messageId */
  streamingMessages: Map<string, string>;

  /** 乐观消息: conversationId -> messages */
  optimisticMessages: Map<string, Message[]>;

  // 流式消息操作
  startStreaming: (conversationId: string, messageId: string, options?: {
    initialContent?: string;
    createdAt?: string;
    generationParams?: GenerationParams;
  }) => void;
  registerStreamingId: (conversationId: string, messageId: string) => void;
  /** 暂停任务继续成功后，开始一轮不携带旧 partial 的新交付投影。 */
  beginResumedStreaming: (conversationId: string, messageId: string) => void;
  appendStreamingContent: (conversationId: string, chunk: string, position?: ContentTextPosition) => void;
  commitContentDelivery: (conversationId: string, status: ContentDeliveryStatus) => void;
  appendContentBlock: (conversationId: string, block: ContentPart) => void;
  /** text block 去重：替换最后一个 text block（message_chunk 已累积），不追加重复 */
  replaceLastTextBlock: (conversationId: string, block: TextPart) => void;
  setStreamingContent: (conversationId: string, content: string) => void;
  /** 刷新恢复：设置结构化 content blocks + 剩余流式文字 */
  restoreStreamingBlocks: (conversationId: string, blocks: ContentPart[], remainingText: string) => void;
  completeStreaming: (conversationId: string) => void;
  /** 刷新/终态对账：清理前端瞬态流状态，不删除已中断消息 */
  clearConversationStreaming: (conversationId: string) => void;
  completeStreamingWithMessage: (conversationId: string, message: Message) => void;
  getStreamingMessageId: (conversationId: string) => string | null;

  // 乐观消息操作
  addOptimisticMessage: (conversationId: string, message: Message) => void;
  addOptimisticUserMessage: (conversationId: string, message: Message) => void;
  updateOptimisticMessageId: (conversationId: string, clientRequestId: string, newId: string) => void;
  addErrorMessage: (conversationId: string, errorMessage: Message) => void;
  removeOptimisticMessage: (conversationId: string, messageId: string) => void;
  getOptimisticMessages: (conversationId: string) => Message[];

  /** 按 tool_call_id 更新已有 content block（tool_step 状态更新） */
  updateContentBlock: (conversationId: string, toolCallId: string, updates: Partial<ToolStepPart>) => void;

  // 思考内容流式状态
  /** 流式思考内容: conversationId -> accumulated thinking text */
  streamingThinking: Map<string, string>;
  appendStreamingThinking: (conversationId: string, chunk: string) => void;
  getStreamingThinking: (conversationId: string) => string;

  // Agent Loop 步骤提示
  /** Agent Loop 步骤提示: conversationId -> "正在搜索..." */
  agentStepHint: Map<string, string>;
  setAgentStepHint: (conversationId: string, hint: string) => void;
  clearAgentStepHint: (conversationId: string) => void;

  // 建议问题: conversationId -> suggestions（不持久化，刷新消失）
  suggestions: Map<string, string[]>;
  setSuggestions: (conversationId: string, suggestions: string[]) => void;
  clearSuggestions: (conversationId: string) => void;

  // 工具写操作确认请求（Phase 3 B5）
  toolConfirmRequest: {
    toolCallId: string;
    taskId: string;
    conversationId: string;
    toolName: string;
    arguments: Record<string, unknown>;
    description: string;
    timeout: number;
  } | null;
  setToolConfirmRequest: (request: StreamingSlice['toolConfirmRequest']) => void;

  // 发送状态
  setIsSending: (sending: boolean) => void;
}

// Store 依赖类型（用于跨 slice 访问）
export interface StreamingSliceDeps {
  messages: Record<string, Message[]>;
}

// ============================================================
// Slice 创建器
// ============================================================

export const createStreamingSlice: StateCreator<
  StreamingSlice & StreamingSliceDeps,
  [],
  [],
  StreamingSlice
> = (set, get) => ({
  // 初始状态
  isSending: false,
  streamingMessages: new Map<string, string>(),
  optimisticMessages: new Map<string, Message[]>(),
  streamingThinking: new Map<string, string>(),
  agentStepHint: new Map<string, string>(),
  suggestions: new Map<string, string[]>(),
  toolConfirmRequest: null,
  ...createStreamingLifecycleActions(set, get),
  ...createOptimisticMessageActions(set, get),
  ...createStreamingUiActions(set, get),

  // ========================================
  // 流式消息操作
  // ========================================

  appendStreamingContent: (conversationId, chunk, position) => {
    if (!chunk) return;
    set((state) => {
      const streamingId = state.streamingMessages.get(conversationId);
      if (!streamingId) return state;

      const list = state.optimisticMessages.get(conversationId);
      if (!list) return state;

      const targetIndex = list.findIndex((m) => m.id === streamingId);
      if (targetIndex === -1) return state;

      const target = list[targetIndex];
      const content = inheritStreamingTextDisplaySnapshot([...target.content], target.content);

      // 多块模式：追加到最后一个 text block
      // 如果最后一个 block 不是 text（如 tool_result），创建新 text block
      const lastIndex = content.length - 1;
      const lastPart = content[lastIndex];
      if (position) {
        const index = content.findIndex(part => part.type === 'text'
          && part.content_delivery_id === position.content_delivery_id);
        const previous = index >= 0 ? content[index] as TextPart : undefined;
        if (previous?.content_artifact_id || textBytes(previous?.text || '') !== position.content_offset) return state;
        const part: TextPart = { type: 'text', text: (previous?.text || '') + chunk,
          content_delivery_id: position.content_delivery_id, content_append_only: true, content_incomplete: true };
        if (index >= 0) content[index] = part;
        else if (lastPart?.type === 'text' && !lastPart.text && !lastPart.content_delivery_id) content[lastIndex] = part;
        else content.push(part);
      } else if (lastPart?.type === 'text' && !lastPart.content_artifact_id && !lastPart.content_delivery_id
          && (!lastPart.text || openText.has(lastPart))) {
        content[lastIndex] = streamingText(lastPart.text + chunk);
      } else {
        // 没有 text block 或最后一个不是 text → 创建新 text block
        removeInitialPlaceholder(content);
        content.push(streamingText(chunk));
      }

      const updatedList = [...list];
      updatedList[targetIndex] = { ...target, content };

      const optimisticMessages = new Map(state.optimisticMessages);
      optimisticMessages.set(conversationId, updatedList);
      return { optimisticMessages };
    });
  },

  commitContentDelivery: (conversationId, status) => {
    set(state => {
      const streamingId = state.streamingMessages.get(conversationId);
      const list = state.optimisticMessages.get(conversationId);
      const index = list?.findIndex(message => message.id === streamingId) ?? -1;
      if (!list || index < 0) return state;
      const target = list[index];
      const partIndex = target.content.findIndex(part => part.type === 'text'
        && part.content_delivery_id === status.content_delivery_id);
      const part = target.content[partIndex];
      // Never mark a missing/truncated body as saved; recovery uses the chat snapshot.
      if (part?.type !== 'text' || textBytes(part.text) !== status.content_bytes) return state;
      const content = inheritStreamingTextDisplaySnapshot([...target.content], target.content);
      content[partIndex] = { ...part, content_artifact_id: status.content_artifact_id, content_incomplete: false,
        ...(status.content_delivery_final !== undefined ? { content_delivery_final: status.content_delivery_final } : {}) };
      const updated = [...list];
      updated[index] = { ...target, content };
      return { optimisticMessages: new Map(state.optimisticMessages).set(conversationId, updated) };
    });
  },

  appendContentBlock: (conversationId, block) => {
    set((state) => {
      const streamingId = state.streamingMessages.get(conversationId);
      if (!streamingId) return state;

      const list = state.optimisticMessages.get(conversationId);
      if (!list) return state;

      const targetIndex = list.findIndex((m) => m.id === streamingId);
      if (targetIndex === -1) return state;

      const target = list[targetIndex];
      const content = inheritStreamingTextDisplaySnapshot([...target.content], target.content);
      if (block.type === 'text' && block.content_delivery_id) {
        if (block.content_replaces_text && block.text.includes(block.content_replaces_text)) {
          const introIndex = content.map(part => part.type === 'text'
            && !part.content_artifact_id && part.text === block.content_replaces_text
            && ((!part.content_delivery_id && block.text.startsWith(block.content_replaces_text + '\n\n'))
              || part.content_delivery_id === block.content_delivery_id + ':narrative')).lastIndexOf(true);
          if (introIndex >= 0) content.splice(introIndex, 1);
        }
        const existingIndex = content.findIndex(part => part.type === 'text'
          && part.content_delivery_id === block.content_delivery_id);
        const placeholderIndex = content.findIndex(part => part.type === 'text'
          && !part.text && !part.content_artifact_id && !part.content_delivery_id);
        if (existingIndex >= 0) {
          const previous = content[existingIndex];
          if (previous.type === 'text' && previous.content_append_only && !block.text.startsWith(previous.text)) return state;
          if (previous.type === 'text' && !block.content_artifact_id
            && (previous.content_artifact_id || (previous.content_incomplete === false && block.content_incomplete !== false))) return state;
          content[existingIndex] = block;
        }
        else {
          // An empty initial slot has no event position ahead of intervening steps.
          if (placeholderIndex >= 0) content.splice(placeholderIndex, 1);
          content.push(block);
        }
      } else if (block.type === 'tool_step' && block.tool_call_id) {
        const existingIndex = content.findIndex((part) => (
          part.type === 'tool_step' && part.tool_call_id === block.tool_call_id
        ));
        if (existingIndex >= 0) {
          const previous = content[existingIndex];
          if (previous.type !== 'tool_step') return state;
          if (block.status === 'running' && (previous.status !== 'running'
            || (!previous.execution_status && block.execution_status === 'not_started'))) return state;
          content[existingIndex] = { ...previous, ...block, execution_status: block.execution_status };
        } else {
          content.push(block);
        }
      } else if (block.type === 'text' && block.content_artifact_id) {
        const existingIndex = content.findIndex((part) => (
          part.type === 'text' && part.content_artifact_id === block.content_artifact_id
        ));
        const lastTextIndex = content.map(part => part.type).lastIndexOf('text');
        const last = content[lastTextIndex];
        if (existingIndex >= 0) {
          content[existingIndex] = block;
        } else if (last?.type === 'text' && !last.content_artifact_id && (last.text === block.text ||
          (block.content_replaces_text === last.text && block.text.startsWith(last.text + '\n\n')))) {
          content.splice(lastTextIndex, 1);
          content.push(block);
        } else {
          content.push(block);
        }
      } else if (block.type === 'ecom_plan' && block.plan_id && block.revision) {
        const existingIndex = content.findIndex(part => part.type === 'ecom_plan'
          && part.plan_id === block.plan_id && part.revision === block.revision);
        if (existingIndex >= 0) content[existingIndex] = block;
        else content.push(block);
      } else if (block.type === 'skill_step') {
        const existingIndex = content.findIndex((part) => part.type === 'skill_step' && part.step_id === block.step_id);
        if (existingIndex >= 0) content[existingIndex] = block;
        else content.push(block);
      } else {
        content.push(block);
      }

      const updatedList = [...list];
      updatedList[targetIndex] = { ...target, content };

      const optimisticMessages = new Map(state.optimisticMessages);
      optimisticMessages.set(conversationId, updatedList);
      return { optimisticMessages };
    });
  },

  replaceLastTextBlock: (conversationId, block) => {
    set((state) => {
      const streamingId = state.streamingMessages.get(conversationId);
      if (!streamingId) return state;

      const list = state.optimisticMessages.get(conversationId);
      if (!list) return state;

      const targetIndex = list.findIndex((m) => m.id === streamingId);
      if (targetIndex === -1) return state;

      const target = list[targetIndex];
      const content = inheritStreamingTextDisplaySnapshot([...target.content], target.content);

      const last = content[content.length - 1];
      if (last?.type === 'text' && !last.content_artifact_id &&
          (last.content_delivery_id ? last.content_incomplete === true : !last.text || openText.has(last))) {
        content[content.length - 1] = block;
      } else {
        removeInitialPlaceholder(content);
        content.push(block);
      }

      const updatedList = [...list];
      updatedList[targetIndex] = { ...target, content };

      const optimisticMessages = new Map(state.optimisticMessages);
      optimisticMessages.set(conversationId, updatedList);
      return { optimisticMessages };
    });
  },

  setStreamingContent: (conversationId, content) => {
    set((state) => {
      const streamingId = state.streamingMessages.get(conversationId);
      if (!streamingId) return state;

      const optimisticMessages = new Map(state.optimisticMessages);
      const list = optimisticMessages.get(conversationId);
      if (!list) return state;

      const updatedList = list.map((m) =>
        m.id === streamingId
          ? { ...m, content: markStreamingTextDisplaySnapshot([streamingText(content)]) }
          : m
      );

      optimisticMessages.set(conversationId, updatedList);
      return { optimisticMessages };
    });
  },

  restoreStreamingBlocks: (conversationId, blocks, remainingText) => {
    set((state) => {
      const streamingId = state.streamingMessages.get(conversationId);
      if (!streamingId) return state;

      const optimisticMessages = new Map(state.optimisticMessages);
      const list = optimisticMessages.get(conversationId);
      if (!list) return state;

      // 构建 content：结构化 blocks + 剩余流式文字
      const content = [...blocks];
      if (remainingText) {
        content.push(streamingText(remainingText));
      }
      markStreamingTextDisplaySnapshot(content);

      const updatedList = list.map((m) =>
        m.id === streamingId
          ? { ...m, content }
          : m
      );

      optimisticMessages.set(conversationId, updatedList);
      return { optimisticMessages };
    });
  },

});
