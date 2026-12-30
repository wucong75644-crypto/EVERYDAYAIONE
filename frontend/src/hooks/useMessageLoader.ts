/**
 * 消息加载自定义Hook
 *
 * 封装消息加载逻辑，包括缓存、竞态处理、后台刷新等
 *
 * 重构说明（方案B）：
 * - 删除了 toStoreMessage 和 convertCacheToApiMessages 格式转换函数
 * - 缓存直接存储 API Message 格式，无需转换
 * - 使用统一方法 setMessagesForConversation 写入缓存
 *
 * 懒加载支持：
 * - 首屏加载 30 条消息
 * - 支持向上滚动加载更多历史消息
 */

import { useState, useCallback, useRef } from 'react';
import { taskRecoveryContext } from '../utils/taskRestoration';
import { mergeLatest, readLatestMessages } from '../utils/messageHistory';
import { getMessages } from '../services/message';
import { useMessageStore, normalizeMessage } from '../stores/useMessageStore';
import { logger } from '../utils/logger';

// ========== 配置常量 ==========
/** 首屏加载消息数量 */
const INITIAL_LOAD_LIMIT = 30;
/** 加载更多时每次加载的数量 */
const LOAD_MORE_LIMIT = 30;

interface UseMessageLoaderOptions {
  conversationId: string | null;
  refreshTrigger?: number;
}

export function useMessageLoader({ conversationId, refreshTrigger = 0 }: UseMessageLoaderOptions) {
  const [loading, setLoading] = useState(true); // 初始为 true，避免滚动逻辑提前触发
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const lastRefreshTriggerRef = useRef(refreshTrigger);
  const [failedId, setFailedId] = useState<string | null>(null);
  const request = useRef(0);

  const loadMessages = useCallback(async (signal?: AbortSignal) => {
    if (!conversationId) return;
    const id = conversationId;
    const sequence = ++request.current;
    const scope = taskRecoveryContext();
    const store = useMessageStore.getState();
    const cached = store.getCachedMessages(id);
    const refresh = refreshTrigger !== lastRefreshTriggerRef.current;
    lastRefreshTriggerRef.current = refreshTrigger;
    setFailedId(null);
    if (cached) {
      store.touchCache(id);
      setHasMore(cached.hasMore);
      if (!refresh && !store.needsForceRefresh(id) && !store.isCacheExpired(id)) {
        setLoading(false);
        return;
      }
    }
    setLoading(true);
    // Chat publishes the route to Zustand in its parent effect, after the
    // child can already have started loading. Validate against the target.
    const current = () => !signal?.aborted && sequence === request.current &&
      scope === taskRecoveryContext() && useMessageStore.getState().currentConversationId === id;
    try {
      const response = await readLatestMessages(id, scope, current, { signal });
      if (!response || !current()) return;
      const now = useMessageStore.getState();
      if (now.messages[id] !== cached?.messages || now.streamingMessages.get(id) !== store.streamingMessages.get(id)
          || (store.streamingMessages.has(id) && now.streamingMessages !== store.streamingMessages)) return;
      const latest = response.messages.map(normalizeMessage).reverse();
      const more = cached?.lastFetchedAt ? cached.hasMore : latest.length >= INITIAL_LOAD_LIMIT;
      store.setMessagesForConversation(id, mergeLatest(cached?.messages, latest, store.streamingMessages.get(id)), more);
      store.clearForceRefresh(id);
      setHasMore(more);
    } catch (error) {
      if (!current()) return;
      logger.error('messageLoader', '加载消息失败', error);
      setFailedId(id);
    } finally {
      if (current()) setLoading(false);
    }
  }, [conversationId, refreshTrigger]);

  // 加载更多历史消息（向上滚动时触发）
  // 使用 cursor 分页（before_id），不再用 offset：
  // - 翻一万页和翻第二页一样快
  // - 翻页期间有新消息插入也不会重复/丢消息
  // - 大厂标准做法（Slack/Discord/WhatsApp 都用 cursor）
  const loadMore = useCallback(async () => {
    if (!conversationId || loadingMore) return;

    const store = useMessageStore.getState();
    const cached = store.getCachedMessages(conversationId);

    // 没有缓存或没有更多消息时不加载
    if (!cached || !cached.hasMore || cached.messages.length === 0) return;

    const scope = taskRecoveryContext();
    setLoadingMore(true);

    try {
      // cursor = 当前缓存里最旧的消息 id（messages 已按时间升序）
      // 后端用 before_id 找到该消息的 created_at，然后查 created_at < 该值的下一批
      const oldestMessage = cached.messages[0];
      const beforeId = oldestMessage?.id;

      const response = await getMessages(
        conversationId,
        LOAD_MORE_LIMIT,
        0, // offset 不再使用，传 0 让后端走 cursor 路径
        beforeId,
      );

      const now = useMessageStore.getState();
      if (scope !== taskRecoveryContext() || now.currentConversationId !== store.currentConversationId ||
          now.getCachedMessages(conversationId)?.messages[0]?.id !== beforeId) return;
      // 检查是否还有更多
      const newHasMore = response.messages.length >= LOAD_MORE_LIMIT;

      // ✅ 后端返回降序（从新到旧），前端反转为升序（从旧到新）
      // 使用 normalizeMessage 转换旧格式消息为新格式
      const messagesAsc = [...response.messages].reverse().map(normalizeMessage);

      // 向缓存顶部追加消息
      store.prependMessages(conversationId, messagesAsc, newHasMore);
      setHasMore(newHasMore);
    } catch (error) {
      logger.error('messageLoader', '加载更多消息失败', error);
    } finally {
      setLoadingMore(false);
    }
  }, [conversationId, loadingMore]);

  return {
    loading,
    failed: !!conversationId && failedId === conversationId,
    hasMore,
    loadMessages,
    loadMore,
    loadingMore,
  };
}
