import { createPortal } from 'react-dom';
import ConversationTasks from '../layout/ConversationTasks';
import { chatColumnLayout } from '../message/messageContentLayout';
/**
 * 消息区域组件（use-stick-to-bottom 版本）
 *
 * 显示对话消息列表，支持：
 * - 空状态显示
 * - 自动粘附底部滚动
 * - 加载更多历史消息
 * - 消息缓存（切换秒显）
 *
 * 重构记录：
 * - 2026-02-04：从 Virtua 迁移到 use-stick-to-bottom，彻底解决滚动问题
 */

import { useState, useEffect, useLayoutEffect, useCallback, useMemo, useRef } from 'react';
import { StickToBottom, useStickToBottomContext } from 'use-stick-to-bottom';
import { ArrowDown, MessageSquare } from 'lucide-react';
import {
  deleteMessage,
  cancelTaskByMessageId,
  resumeTaskByMessageId,
} from '../../../services/message';
import { useMessageStore, type Message, type ImageAsset, getTextContent, getImageAssets } from '../../../stores/useMessageStore';
import MessageItem from './MessageItem';
import { loadReplySource, localReplySource } from '../../../services/replySource';
import { sendOwner, sameOwner } from '../../../services/sendReceipts';
import { applyTaskResume } from '../../../services/taskResume';
import { groupChatImages, isChatImage } from './chatImageDisplay';
import EmptyState from '../layout/EmptyState';
import LoadingSkeleton from './LoadingSkeleton';
import { toast } from 'react-hot-toast';
import { logger } from '../../../utils/logger';
import { useMessageLoader } from '../../../hooks/useMessageLoader';
import { useRegenerateHandlers } from '../../../hooks/useRegenerateHandlers';
import { useUnifiedMessages } from '../../../hooks/useUnifiedMessages';
import { useTaskRestorationStore } from '../../../stores/useTaskRestorationStore';
import { useWebSocketContext } from '../../../contexts/WebSocketContext';

interface MessageAreaProps {
  taskStatusAnchor?: HTMLElement | null;
  conversationId: string | null;
  onDelete?: (messageId: string, newLastMessage?: string) => void;
  /** 紧凑模式：工作区打开时取消 max-w 限制 */
  compact?: boolean;
}

/**
 * 懒加载触发器组件（使用 Intersection Observer）
 */
function LoadMoreTrigger({
  hasMore,
  loadingMore,
  onLoadMore
}: {
  hasMore: boolean;
  loadingMore: boolean;
  onLoadMore: () => void;
}) {
  const triggerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!hasMore || loadingMore) return;

    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) {
          onLoadMore();
        }
      },
      { threshold: 0.1, rootMargin: '100px' }
    );

    const element = triggerRef.current;
    if (element) {
      observer.observe(element);
    }

    return () => {
      if (element) {
        observer.unobserve(element);
      }
    };
  }, [hasMore, loadingMore, onLoadMore]);

  if (!hasMore) return null;

  return (
    <div ref={triggerRef} className="h-1 w-full">
      {loadingMore && (
        <div className="flex justify-center py-4">
          <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-accent" />
        </div>
      )}
    </div>
  );
}

/**
 * 滚动到底部按钮（使用 StickToBottom Context）
 */
function ScrollToBottomButton() {
  const { isAtBottom, scrollToBottom } = useStickToBottomContext();
  const [hasNewMessages, setHasNewMessages] = useState(false);

  // 监听 isAtBottom 变化，管理新消息提示
  useLayoutEffect(() => {
    if (isAtBottom) {
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setHasNewMessages(false);
    }
  }, [isAtBottom]);

  // 监听消息变化（通过 Context 外部传入）
  // 注意：这里简化处理，实际的新消息检测在 MessageArea 中

  if (isAtBottom) return null;

  return (
    <button
      onClick={() => {
        scrollToBottom();
        setHasNewMessages(false);
      }}
      className={`absolute bottom-6 left-1/2 transform -translate-x-1/2 px-4 py-2 rounded-full shadow-lg flex items-center justify-center transition-base z-20 ${
        hasNewMessages
          ? 'bg-accent text-text-on-accent hover:bg-accent-hover'
          : 'bg-surface-card text-text-secondary hover:bg-hover border border-border-default'
      }`}
    >
      {hasNewMessages ? (
        <span className="text-sm font-medium">有新消息</span>
      ) : (
        <ArrowDown className="w-5 h-5" />
      )}
    </button>
  );
}

/**
 * 监听 chat:scroll-to-bottom 事件，触发滚动到底部
 * 用于发送消息时自动滚动（用户可能在上方浏览历史）
 */
function ScrollOnSend() {
  const { scrollToBottom } = useStickToBottomContext();

  useEffect(() => {
    const handler = () => scrollToBottom();
    window.addEventListener('chat:scroll-to-bottom', handler);
    return () => window.removeEventListener('chat:scroll-to-bottom', handler);
  }, [scrollToBottom]);

  return null;
}

/**
 * 监听 chat:jump-to-message 事件，跳转到指定消息位置
 * 用于 SearchPanel 点击搜索结果后定位 + 闪烁高亮
 *
 * 实现：用 [data-message-id] 选择器找 DOM，scrollIntoView 居中，
 * 然后加 .animate-message-flash class 闪 1.4s，结束后清理。
 *
 * 注意：消息可能不在当前 DOM 里（懒加载分页只加载了最近 30 条），
 * 这种情况下选择器找不到 → 后续可加"如果找不到则按 cursor 加载到该位置"逻辑，
 * 当前先处理"消息已经在 DOM 里"的简单场景。
 */
function JumpToMessage() {
  useEffect(() => {
    const handler = (e: Event) => {
      const customEvent = e as CustomEvent<{ messageId: string }>;
      const messageId = customEvent.detail?.messageId;
      if (!messageId) return;

      // 延迟一帧让 SearchPanel 关闭动画先开始
      requestAnimationFrame(() => {
        const el = document.querySelector<HTMLElement>(
          `[data-message-id="${CSS.escape(messageId)}"]`,
        );
        if (!el) {
          logger.warn('messageArea', '跳转目标消息不在 DOM 中，可能未加载', {
            messageId,
          });
          return;
        }

        // 滚动到消息位置（block: 'center' 让消息在视口中央）
        el.scrollIntoView({ behavior: 'smooth', block: 'center' });

        // 加闪烁高亮 class，动画结束后移除
        el.classList.add('animate-message-flash');
        const timeoutId = window.setTimeout(() => {
          el.classList.remove('animate-message-flash');
        }, 1500);
        // 防止重复触发时累积 timer：用 dataset 标记
        el.dataset.flashTimer = String(timeoutId);
      });
    };

    window.addEventListener('chat:jump-to-message', handler);
    return () => window.removeEventListener('chat:jump-to-message', handler);
  }, []);

  return null;
}

export default function MessageArea({
  conversationId,
  onDelete,
  compact = false,
  taskStatusAnchor,
}: MessageAreaProps) {
  // 使用消息加载 Hook（负责从后端加载并写入缓存）
  const { loading, failed, hasMore, loadMessages, loadMore, loadingMore } = useMessageLoader({ conversationId });
  const { subscribeTaskWithMapping } = useWebSocketContext();

  // Phase 1 占位符是否就绪（刷新后需要等 pending tasks API 返回才能渲染）
  const placeholdersReady = useTaskRestorationStore((s) => s.placeholdersReady);

  // 持久化消息是否已加载（骨架屏判断用，不含乐观消息/占位符）
  const hasLoadedMessages = useMessageStore((state) =>
    conversationId ? (state.messages[conversationId]?.length ?? 0) > 0 : false
  );

  const historyMissing = useMessageStore(state => !!conversationId &&
    !state.messages[conversationId]?.length && !state.cacheMetadata[conversationId]);
  const confirmedEmpty = useMessageStore(state => !!conversationId &&
    state.messages[conversationId]?.length === 0 && !!state.cacheMetadata[conversationId]);

  // Agent Loop 步骤提示（"正在搜索..." 等动态文字）
  const agentStepHint = useMessageStore((state) =>
    conversationId ? state.agentStepHint.get(conversationId) : undefined
  );

  // 流式思考内容
  const streamingThinking = useMessageStore((state) =>
    conversationId ? state.streamingThinking.get(conversationId) : undefined
  );

  // 建议问题（message_done 后异步生成）
  const suggestions = useMessageStore((state) =>
    conversationId ? state.suggestions.get(conversationId) : undefined
  );

  // 使用统一消息读取 Hook（自动合并持久化消息和临时消息）
  const mergedMessages = useUnifiedMessages(conversationId);

  // 最后一条已完成的 AI 消息 ID（用于显示建议按钮）
  const lastCompletedAiId = useMemo(() => {
    for (let i = mergedMessages.length - 1; i >= 0; i--) {
      if (mergedMessages[i].role === 'assistant' && mergedMessages[i].status !== 'streaming') {
        return mergedMessages[i].id;
      }
    }
    return null;
  }, [mergedMessages]);

  // 使用 ref 存储 mergedMessages，避免 setMessages 依赖导致频繁重建
  const mergedMessagesRef = useRef(mergedMessages);
  useLayoutEffect(() => {
    mergedMessagesRef.current = mergedMessages;
  });

  // 注意：use-stick-to-bottom 会自动处理滚动，无需手动判断流式状态

  // 获取统一操作方法
  const { removeMessage, replaceMessage, appendMessage, removeOptimisticMessage } = useMessageStore();

  // 兼容层：为重新生成策略提供 setMessages 接口
  const setMessages = useCallback(
    (updater: Message[] | ((prev: Message[]) => Message[])) => {
      if (!conversationId) return;

      if (typeof updater === 'function') {
        const currentMessages = mergedMessagesRef.current;
        const newMessages = updater(currentMessages);
        const oldMessagesMap = new Map(currentMessages.map(m => [m.id, m]));

        newMessages.forEach((newMsg) => {
          const oldMsg = oldMessagesMap.get(newMsg.id);

          if (oldMsg && oldMsg !== newMsg) {
            replaceMessage(conversationId, oldMsg.id, newMsg);
          } else if (!oldMsg && newMsg && !newMsg.id.startsWith('temp-') && newMsg.status !== 'streaming') {
            appendMessage(conversationId, newMsg);
          }
        });
      }
    },
    [conversationId, replaceMessage, appendMessage]
  );

  // Build the preview and its message offsets in the same pass. Different
  // messages and blocks can refer to the same display URL.
  const { allImageAssets, imageOffsets } = useMemo(() => {
    const allImageAssets: ImageAsset[] = [];
    const imageOffsets = new Map<string, number>();
    for (const message of mergedMessages) {
      const assets = getImageAssets(message);
      if (assets.length) imageOffsets.set(message.id, allImageAssets.length);
      allImageAssets.push(...assets);
    }
    return { allImageAssets, imageOffsets };
  }, [mergedMessages]);

  // 重新生成相关状态（由 message.status 管理）

  // 加载消息（等 Phase 1 完成后再执行，避免与占位符创建竞态）
  useEffect(() => {
    if (!placeholdersReady) return;

    const abortController = new AbortController();
    loadMessages(abortController.signal);

    return () => {
      abortController.abort();
    };
  }, [loadMessages, placeholdersReady, historyMissing]);

  const selected = useRef(conversationId);
  useLayoutEffect(() => {
    selected.current = conversationId;
    return () => { selected.current = null; };
  }, [conversationId]);
  const deleting = useRef(new Set<string>());
  const handleDelete = useCallback(async (messageId: string) => {
    const targetMsg = mergedMessages.find(m => m.id === messageId);
    if (!targetMsg || targetMsg.conversation_id !== conversationId || deleting.current.has(messageId)) return;
    deleting.current.add(messageId);
    const owner = sendOwner();
    try {
      const textContent = targetMsg ? getTextContent(targetMsg) : '';
      const isTemporaryMessage = messageId.startsWith('temp-') ||
                                 messageId.startsWith('error-') ||
                                 targetMsg?.status === 'streaming' ||
                                 (targetMsg?.status === 'pending' && !textContent);

      if (!isTemporaryMessage) {
        await deleteMessage(messageId);
      }

      // 如果是 streaming/pending 占位符，取消后端关联的任务（防止刷新后重新出现）
      if (targetMsg?.status === 'streaming' || (targetMsg?.status === 'pending' && !textContent)) {
        const receipt = await cancelTaskByMessageId(messageId);
        if (!sameOwner(owner) || selected.current !== conversationId) return;
        const current = useMessageStore.getState().getMessage(messageId);
        if (!receipt?.success || !receipt.cancelled_count || receipt.requested_count
            || current?.status === 'completed' || current?.status === 'failed'
            || !receipt.tasks?.length || receipt.cancelled_count !== receipt.tasks.length
            || receipt.tasks.some(task => !['cancelled', 'already_cancelled', 'stopped'].includes(task.outcome)
              || (task.assistant_message_id && task.assistant_message_id !== messageId)
              || (task.conversation_id && task.conversation_id !== conversationId))) {
          toast.error('取消结果未确认，已保留消息，请核对原任务进度');
          return;
        }
      }

      if (!sameOwner(owner) || selected.current !== conversationId) return;
      if (conversationId) {
        removeMessage(messageId);
        removeOptimisticMessage(conversationId, messageId);
      }

      const updatedMergedMessages = mergedMessages.filter((msg) => msg.id !== messageId);
      const newLastMessage = updatedMergedMessages.length > 0
        ? getTextContent(updatedMergedMessages[updatedMergedMessages.length - 1])
        : undefined;

      onDelete?.(messageId, newLastMessage);
      toast.success('消息已删除');
    } catch (error) {
      logger.error('messageArea', '删除消息失败', error);
      if (sameOwner(owner) && selected.current === conversationId) toast.error('删除失败，已保留消息，请核对原任务。');
    } finally {
      deleting.current.delete(messageId);
    }
  }, [conversationId, mergedMessages, removeMessage, removeOptimisticMessage, onDelete]);

  // 媒体加载完成回调（use-stick-to-bottom 会自动处理，这里保留接口兼容性）
  const handleMediaLoaded = useCallback(() => {
    // use-stick-to-bottom 的 resize="smooth" 会自动处理高度变化
  }, []);

  const { handleRegenerate: doRegenerate, handleRegenerateSingle: doRegenerateSingle } = useRegenerateHandlers({
    conversationId,
    setMessages,
  });

  const resolving = useRef(new Set<string>());
  const regenerate = useCallback(async (messageId: string, imageIndex?: number) => {
    const target = mergedMessages.find(row => row.id === messageId);
    if (!conversationId || !target || target.role !== 'assistant'
        || target.conversation_id !== conversationId || resolving.current.has(messageId)) return;
    const owner = sendOwner();
    resolving.current.add(messageId);
    try {
      const user = localReplySource(target, mergedMessages) ?? await loadReplySource(target, owner);
      if (!sameOwner(owner) || selected.current !== conversationId) return;
      if (imageIndex === undefined) await doRegenerate(target, user);
      else await doRegenerateSingle(target, imageIndex, user);
    } catch {
      toast.error('无法核对原回复与输入，请重新选择原始输入后发送。');
    } finally {
      resolving.current.delete(messageId);
    }
  }, [conversationId, mergedMessages, doRegenerate, doRegenerateSingle]);
  const handleRegenerate = useCallback((messageId: string) => regenerate(messageId), [regenerate]);
  const handleRegenerateSingle = useCallback((messageId: string, index: number) =>
    regenerate(messageId, index), [regenerate]);

  const resuming = useRef(new Set<string>());
  const handleResume = useCallback(async (messageId: string): Promise<boolean> => {
    if (!conversationId || resuming.current.has(messageId)) return false;
    resuming.current.add(messageId);
    try {
      const response = await resumeTaskByMessageId(messageId);
      const accepted = await applyTaskResume(response, conversationId, messageId, {
        beginStreaming: (conversation, message) => useMessageStore.getState().beginResumedStreaming(conversation, message),
        subscribe: subscribeTaskWithMapping,
        reload: () => loadMessages(),
      });
      if (!accepted) toast.error('该任务没有可用的恢复快照');
      return accepted;
    } catch (error) {
      logger.error('messageArea', '继续任务失败', error);
      toast.error('继续请求结果未确认，请先刷新任务进度');
      return false;
    } finally {
      resuming.current.delete(messageId);
    }
  }, [conversationId, subscribeTaskWithMapping, loadMessages]);

  // 空状态
  if (!conversationId && mergedMessages.length === 0) {
    return <EmptyState hasConversation={false} />;
  }

  // 综合加载状态：消息加载中 OR 占位符未就绪
  if (conversationId && failed && !mergedMessages.length) {
    return <div role="alert" className="flex-1 flex items-center justify-center gap-2">
      消息加载失败<button type="button" onClick={() => void loadMessages()}>重试</button>
    </div>;
  }
  const isLoading = loading || !placeholdersReady || historyMissing;

  // 加载中骨架屏（基于持久化消息判断，不受占位符影响）
  if (conversationId && !hasLoadedMessages && isLoading) {
    return <LoadingSkeleton />;
  }

  // 对话已选择但无消息
  if (conversationId && confirmedEmpty && mergedMessages.length === 0 && !isLoading) {
    return (
      <div className="flex-1 flex items-center justify-center bg-surface-card">
        <div className="text-center max-w-md px-4">
          <div className="w-16 h-16 bg-hover rounded-full flex items-center justify-center mx-auto mb-4">
            <MessageSquare className="w-8 h-8 text-text-disabled" />
          </div>
          <h2 className="text-lg font-medium text-text-primary mb-2">暂无消息</h2>
          <p className="text-text-tertiary text-sm">在下方输入框中输入内容开始对话</p>
        </div>
      </div>
    );
  }

  return (
    <div className="flex-1 overflow-hidden relative">
      {taskStatusAnchor && createPortal(<ConversationTasks key={conversationId} messages={mergedMessages} onResume={handleResume} />, taskStatusAnchor)}
      {failed && (
        <button type="button" className="absolute top-2 right-4 z-10 bg-surface-card p-2 rounded shadow"
          onClick={() => void loadMessages()}>消息更新失败，重试</button>
      )}
      {/* use-stick-to-bottom 核心容器 */}
      <StickToBottom
        key={conversationId}  // 切换对话时重新挂载，避免加载历史消息时触发初始滚动
        className="h-full bg-surface-card"
        resize="smooth"      // 图片/视频加载时平滑调整
        initial="instant"    // 初始加载瞬时滚动到底部
      >
        <StickToBottom.Content className="pt-6 pb-2">
          {/* 懒加载触发器（放在顶部） */}
          <LoadMoreTrigger
            hasMore={hasMore}
            loadingMore={loadingMore}
            onLoadMore={loadMore}
          />

          {/* 消息列表
              性能保护：消息数 > 50 时禁用 framer layout 动画，避免长对话卡顿 */}
          <div className={`${chatColumnLayout(compact)} space-y-4`}>
            {(() => {
              const enableLayoutAnimation = mergedMessages.length <= 50;

              const renderMessage = (message: Message, imageGridCell = false) => {
                const isMessageStreaming = message.status === 'streaming';
                const isPausedMessage = message.status === 'interrupted'
                  && message.content.some(
                    (part) => part.type === 'interrupt_marker'
                      && part.reason === 'user_pause',
                  );
                const imageIndex = imageOffsets.get(message.id) ?? -1;
                const isLastAi = message.id === lastCompletedAiId;

                return (
                  <MessageItem
                    key={message.id}
                    message={message}
                    imageGridCell={imageGridCell}
                    isStreaming={isMessageStreaming}
                    agentStepHint={isMessageStreaming ? agentStepHint : undefined}
                    streamingThinking={isMessageStreaming ? streamingThinking : undefined}
                    onRegenerate={handleRegenerate}
                    onResume={isPausedMessage ? handleResume : undefined}
                    onTaskResume={handleResume}
                    onDelete={handleDelete}
                    onMediaLoaded={handleMediaLoaded}
                    allImageAssets={allImageAssets}
                    currentImageIndex={imageIndex >= 0 ? imageIndex : 0}
                    skipEntryAnimation={loading || loadingMore}
                    onRegenerateSingle={handleRegenerateSingle}
                    enableLayoutAnimation={enableLayoutAnimation}
                    suggestions={isLastAi ? suggestions : undefined}
                  />
                );
              };
              return groupChatImages(mergedMessages).map((group) => isChatImage(group[0]) ? (
                <div key={`images-${group[0].id}`} data-chat-image-grid
                  className="grid grid-cols-2 md:grid-cols-4 gap-3 items-start">
                  {group.map(message => renderMessage(message, true))}
                </div>
              ) : renderMessage(group[0]));
            })()}
          </div>
        </StickToBottom.Content>

        {/* 滚动到底部按钮（使用 Context） */}
        <ScrollToBottomButton />

        {/* 监听发送事件，自动滚动到底部 */}
        <ScrollOnSend />

        {/* 监听搜索跳转事件，scrollIntoView + 闪烁高亮（V3 Phase 5） */}
        <JumpToMessage />
      </StickToBottom>
    </div>
  );
}
