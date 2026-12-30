/* eslint-disable react-refresh/only-export-components */
/**
 * WebSocket Context（统一版本）
 *
 * 简化设计：
 * 1. 统一消息处理：message_start/chunk/progress/done/error
 * 2. 使用 useMessageStore 统一状态管理
 * 3. 任务恢复走统一入口
 *
 * 消息处理器逻辑提取到 wsMessageHandlers.ts
 */

import { createContext, useContext, useEffect, useRef, useState, useCallback, type ReactNode } from 'react';
import { useWebSocket, type WSMessageType, type WSMessage } from '../hooks/useWebSocket';
import { useMessageStore, normalizeMessage, type Message } from '../stores/useMessageStore';
import { matchesStoredOwner } from '../utils/accessToken';
import { useAuthStore } from '../stores/useAuthStore';
import { useTaskRestorationStore } from '../stores/useTaskRestorationStore';
import {
  restoreTaskPlaceholders,
  subscribeRestoredTasks,
  reconcileChatTaskStates,
  taskRecoveryContext,
  type RestorationResult,
} from '../utils/taskRestoration';
import { readLatestMessages, mergeLatest } from '../utils/messageHistory';
import { logger } from '../utils/logger';
import { publishFormResult, type FormReceipt } from './formReceipts';
import { notifyChangeSetUpdated } from '../services/changeSetEvents';
import { createWSMessageHandlers } from './wsMessageHandlers';
import type { DeliveryCursor } from './wsMessageHandlerShared';
import { useTaskStatusSync } from '../hooks/useTaskStatusSync';
import { useConversationResultSync } from '../hooks/useConversationResultSync';
import { ToolConfirmationQueue, clearConfirmationIndex } from './toolConfirmationQueue';
import ToolConfirmModal from '../components/chat/modals/ToolConfirmModal';

/** 操作上下文（供完成回调使用） */
export interface OperationContext {
  type: 'chat' | 'image' | 'video' | 'audio';
  operation: 'send' | 'regenerate' | 'retry';
  conversationId: string;
  onComplete?: (message: Message) => void;
  onStreamChunk?: (chunk: string, accumulated: string) => void;
  onError?: (error: Error) => void;
}

/** Context 值类型 */
export interface WebSocketContextValue {
  isConnected: boolean;
  isConnecting: boolean;
  subscribe: (type: WSMessageType, handler: (msg: WSMessage) => void) => () => void;
  subscribeTask: (taskId: string, lastIndex?: number) => void;
  unsubscribeTask: (taskId: string) => void;
  subscribeTaskWithMapping: (taskId: string, conversationId: string) => void;
  registerOperation: (taskId: string, context: OperationContext) => void;
}

const WebSocketContext = createContext<WebSocketContextValue | null>(null);

interface WebSocketProviderProps {
  children: ReactNode;
}

export function WebSocketProvider({ children }: WebSocketProviderProps) {
  const ws = useWebSocket();
  const currentOrgId = useAuthStore((state) => state.currentOrgId);
  const userId = useAuthStore((state) => state.user?.id);
  const hydrationReady = useTaskRestorationStore((state) => state.hydrateComplete);
  useConversationResultSync(ws.isConnected, `${userId || ''}:${currentOrgId || ''}`);
  useTaskStatusSync(ws.isConnected, `${userId || ''}:${currentOrgId || ''}`, recoverMissedCompletions, hydrationReady);
  // 注意：不订阅整个 store（会导致每次 state 变化重建 handler）
  // handler 内部通过 useMessageStore.getState() 获取最新状态和方法

  // 已订阅任务（防止重复）
  const subscribedTasksRef = useRef<Set<string>>(new Set());

  // 任务 → 对话映射
  const taskConversationMapRef = useRef<Map<string, string>>(new Map());

  // 操作上下文映射
  const operationContextRef = useRef<Map<string, OperationContext>>(new Map());

  // L1: chunk 缓冲（50ms 批量刷新，避免每个 token 都触发渲染）
  // 改进：同时存储 conversationId，避免额外映射维护
  const chunkBufferRef = useRef<Map<string, { chunk: string; conversationId: string }>>(new Map());
  const flushTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 每个 task 的回放游标，避免重连后重复显示或跳过工具事件。
  const deliveryCursorRef = useRef<Map<string, DeliveryCursor>>(new Map());

  // ws ref（避免回调重建）
  const wsRef = useRef(ws);
  wsRef.current = ws;

  // 统一消息处理
  useEffect(() => {
    const deps = {
      getStore: () => useMessageStore.getState(),
      subscribedTasksRef,
      taskConversationMapRef,
      operationContextRef,
      chunkBufferRef,
      flushTimerRef,
      unsubscribeTask: ws.unsubscribeTask,
      send: ws.send,
      deliveryCursorRef,
    };

    const handlers = createWSMessageHandlers(deps);

    // 注册所有处理器
    const unsubscribes = Object.entries(handlers).map(([type, handler]) =>
      ws.subscribe(type as WSMessageType, handler)
    );

    return () => {
      unsubscribes.forEach((unsub) => unsub());
      // L1: 清理定时器
      if (flushTimerRef.current) {
        clearTimeout(flushTimerRef.current);
        flushTimerRef.current = null;
      }
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps -- handler 通过 getState() 获取最新 store，无需依赖 messageStore
  }, [ws]);

  // 订阅任务（带映射）
  const subscribeTaskWithMapping = useCallback((taskId: string, conversationId: string) => {
    if (subscribedTasksRef.current.has(taskId)) {
      logger.debug('ws:subscribe', 'already subscribed', { taskId });
      return;
    }

    subscribedTasksRef.current.add(taskId);
    taskConversationMapRef.current.set(taskId, conversationId);
    const cursor = deliveryCursorRef.current.get(taskId);
    wsRef.current.subscribeTask(taskId, cursor?.lastSeq ?? 0);

    logger.debug('ws:subscribe', 'subscribed', { taskId, conversationId });
  }, []);

  // WebSocket 重连后主动恢复已有任务订阅，并携带最后确认的 delivery_seq。
  // Redis Pub/Sub 不提供断线回放，回放游标必须由客户端重新发送给服务端。
  useEffect(() => {
    if (!ws.isConnected) return;
    // Reconcile settlements that happened while this browser was disconnected.
    void useAuthStore.getState().refreshUser();
    subscribedTasksRef.current.forEach((taskId) => {
      const cursor = deliveryCursorRef.current.get(taskId);
      ws.subscribeTask(taskId, cursor?.lastSeq ?? 0);
    });
  }, [ws.isConnected, ws.subscribeTask]);

  // subscribeTaskWithMapping ref（用于任务恢复，避免循环依赖）
  const subscribeTaskWithMappingRef = useRef(subscribeTaskWithMapping);
  subscribeTaskWithMappingRef.current = subscribeTaskWithMapping;

  // 任务恢复逻辑（两阶段）
  // Phase 1 结果缓存（供 Phase 2 使用）
  const restorationResultRef = useRef<RestorationResult | null>(null);

  // 企业上下文变化后，旧连接的所有临时映射都必须失效。
  useEffect(() => {
    subscribedTasksRef.current.clear();
    taskConversationMapRef.current.clear();
    operationContextRef.current.clear();
    chunkBufferRef.current.clear();
    deliveryCursorRef.current.clear();
    restorationResultRef.current = null;
    if (flushTimerRef.current) {
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
    }
  }, [currentOrgId, userId]);
  // Phase 1：hydrate 完成后立即执行（不等 WS）
  // 使用 zustand subscribe 监听 hydrateComplete，避免空依赖 useEffect 的竞态
  useEffect(() => {
    let disposed = false;
    const scope = taskRecoveryContext();
    const runPhase1 = () => {
      if (!useTaskRestorationStore.getState().hydrateComplete) return;
      // 防重复：restorationResultRef 从 null → 非 null 表示已启动
      if (restorationResultRef.current !== null) return;
      restorationResultRef.current = { chatTasks: [], mediaTasks: [] };

      logger.info('ws:restore', 'Phase 1: Starting placeholder restoration (HTTP only)');
      restoreTaskPlaceholders().then((result) => {
        if (disposed || scope !== taskRecoveryContext()) return;
        if (!result) restorationResultRef.current = null;
        if (result) {
          restorationResultRef.current = result;
          logger.info('ws:restore', 'Phase 1 complete', {
            chat: result.chatTasks.length,
            media: result.mediaTasks.length,
          });
        }
        // 无论成功失败都标记就绪（不阻塞骨架屏）
        useTaskRestorationStore.getState().setPlaceholdersReady();

        // 如果 WS 已连接，立即执行 Phase 2
        if (result && wsRef.current.isConnected) {
          logger.info('ws:restore', 'Phase 2: WS already connected, subscribing immediately');
          subscribeRestoredTasks(result, subscribeTaskWithMappingRef.current);
        }
      });
    };

    // 立即检查（hydrate 可能已完成）
    runPhase1();

    // 订阅变化（hydrate 可能在挂载后异步完成）
    const unsub = useTaskRestorationStore.subscribe((state, previous) => {
      if (state.hydrateComplete && !previous.hydrateComplete) runPhase1();
    });
    return () => { disposed = true; unsub(); };
  }, [currentOrgId, userId]);

  // Phase 2：WS 就绪后，对 Phase 1 的任务执行 subscribe
  // 幂等：subscribedTasksRef 防止重复订阅
  useEffect(() => {
    if (!ws.isConnected) return;
    const result = restorationResultRef.current;
    if (!result || (result.chatTasks.length === 0 && result.mediaTasks.length === 0)) return;

    logger.info('ws:restore', 'Phase 2: WS connected, subscribing restored tasks');
    subscribeRestoredTasks(result, subscribeTaskWithMappingRef.current);
  }, [ws.isConnected]);

  // WS 重连恢复：聊天和媒体都以数据库状态为准，补偿可能遗漏的终态事件。
  async function recoverMissedCompletions() {
    const scope = taskRecoveryContext();
    const tasks = await reconcileChatTaskStates();
    if (!tasks || scope !== taskRecoveryContext()) return;
    if (restorationResultRef.current === null) {
      const restored = await restoreTaskPlaceholders(tasks);
      if (scope !== taskRecoveryContext()) return;
      if (restored) {
        restorationResultRef.current = restored;
        if (wsRef.current.isConnected) subscribeRestoredTasks(restored, subscribeTaskWithMappingRef.current);
      }
    }

    const store = useMessageStore.getState();
    const bindings = store.streamingMessages;

    // 1. 从 store 中找出有 pending 媒体消息的对话
    const pendingMediaConversations: string[] = [];
    for (const [conversationId, messages] of Object.entries(store.messages)) {
      const hasPendingMedia = messages.some(
        (m: Message) =>
          m.role === 'assistant' &&
          m.status === 'pending' &&
          m.generation_params?.type &&
          ['image', 'video'].includes(m.generation_params.type)
      );
      if (hasPendingMedia) {
        pendingMediaConversations.push(conversationId);
      }
    }

    if (pendingMediaConversations.length === 0) return;

    logger.info('ws:reconnect', 'Checking for missed media completions', {
      conversations: pendingMediaConversations.length,
    });

    // 媒体任务仍复用原有占位符检查；聊天任务由 reconcileChatTaskStates 统一处理。

    // 3. 仍在运行的任务对应的对话
    const stillRunningConversations = new Set(
      tasks
        .filter((t) => t.status === 'pending' || t.status === 'running')
        .map((t) => t.conversation_id)
    );

    // 4. 前端认为 pending，但后端已完成 → 断连期间完成的任务
    const completedConversations = pendingMediaConversations.filter(
      (cid) => !stillRunningConversations.has(cid)
    );

    if (completedConversations.length === 0) return;

    logger.info('ws:reconnect', 'Recovering missed media completions', {
      conversations: completedConversations,
    });

    // 5. 重新从 API 加载这些对话的消息，替换 store 中的旧数据
    for (const cid of completedConversations) {
      try {
        const messagesBeforeRead = useMessageStore.getState().messages[cid];
        const response = await readLatestMessages(cid, scope, () => scope === taskRecoveryContext());
        if (scope !== taskRecoveryContext()) return;
        if (useMessageStore.getState().streamingMessages !== bindings
            || useMessageStore.getState().messages[cid] !== messagesBeforeRead) continue;
        if (response?.messages) {
          const messagesAsc = [...response.messages].map(normalizeMessage).reverse();
          store.setMessagesForConversation(cid, mergeLatest(messagesBeforeRead, messagesAsc, bindings.get(cid)),
            store.cacheMetadata?.[cid]?.hasMore ?? response.messages.length >= 30);
          if (store.currentConversationId !== cid && messagesAsc.length) store.markConversationUnread(cid);
        }
      } catch (error) {
        logger.error('ws:reconnect', 'Failed to refresh messages', error, {
          conversationId: cid,
        });
      }
    }
  }

  // 注册操作上下文
  const registerOperation = useCallback((taskId: string, context: OperationContext) => {
    operationContextRef.current.set(taskId, context);
    logger.debug('ws:operation', 'registered', { taskId, type: context.type });
  }, []);

  // 用户打断（steer）— InputArea 通过 CustomEvent 触发
  useEffect(() => {
    const handler = (e: Event) => {
      const { taskId, conversationId, message, attachments, requestId, retry, onUnsent } = (e as CustomEvent).detail;
      if (!taskId || !message) return;
      try {
        const sent = ws.send({
          type: 'user_steer',
          payload: { task_id: taskId, conversation_id: conversationId, message, attachments, request_id: requestId, retry },
        });
        if (sent === false) onUnsent?.();
      } catch {
        onUnsent?.();
      }
    };
    const unsubscribe = ws.subscribe('steer_result', msg => {
      window.dispatchEvent(new CustomEvent('chat:steer-result', { detail: msg }));
    });
    window.addEventListener('chat:user-steer', handler);
    return () => {
      unsubscribe();
      window.removeEventListener('chat:user-steer', handler);
    };
  }, [ws]);

  const subscribeForm = ws.subscribe;
  useEffect(() => {
    const current = () => {
      const auth = useAuthStore.getState();
      return !!userId && auth.user?.id === userId && auth.currentOrgId === currentOrgId
        && auth.isAuthenticated && matchesStoredOwner(userId, currentOrgId);
    };
    const handler = (event: Event) => {
      const { formType, formData, formId, messageId, conversationId, action } = (event as CustomEvent).detail;
      if (!formType || !formId || !messageId || !conversationId || !action) return;
      let sent = false;
      try {
        sent = current() && wsRef.current.send({
          type: 'form_submit',
          payload: {
            form_type: formType, form_data: formData || {}, form_id: formId,
            message_id: messageId, conversation_id: conversationId, action,
          },
        });
      } catch { /* The socket can close between the ready check and send. */ }
      if (sent) {
        // A remount must resolve the original request before another write.
        useMessageStore.getState().markForceRefresh(conversationId);
      } else {
        publishFormResult({
          form_id: formId, message_id: messageId, conversation_id: conversationId,
          success: false, status: 'open', message: (action === 'cancel' ? '取消' : '提交') + '未送出，输入已保留。',
        }, false);
      }
    };
    const stop = subscribeForm('form_submit_result', msg => {
      if (!current()) return;
      const receipt = msg.payload as unknown as FormReceipt;
      if (msg.conversation_id && msg.conversation_id !== receipt?.conversation_id) return;
      publishFormResult(receipt);
    });
    window.addEventListener('chat:form-submit', handler);
    return () => {
      stop();
      window.removeEventListener('chat:form-submit', handler);
    };
  }, [subscribeForm, userId, currentOrgId]);

  useEffect(() => {
    if (ws.isConnected) window.dispatchEvent(new Event('chat:forms-connected'));
  }, [ws.isConnected]);

  useEffect(() => ws.subscribe('changeset_updated' as never, (msg) => {
    const payload = msg.payload as { change_set_id?: string };
    if (payload?.change_set_id) {
      notifyChangeSetUpdated({ changeSetId: payload.change_set_id, source: 'changeset_updated' });
    }
  }), [ws]);

  const contextValue: WebSocketContextValue = {
    isConnected: ws.isConnected,
    isConnecting: ws.isConnecting,
    subscribe: ws.subscribe,
    subscribeTask: ws.subscribeTask,
    unsubscribeTask: ws.unsubscribeTask,
    subscribeTaskWithMapping,
    registerOperation,
  };

  return (
    <WebSocketContext.Provider value={contextValue}>
      {children}
      {userId && ws.sessionValid && <ConfirmationDialogs key={JSON.stringify([userId, currentOrgId, ws.sessionEpoch])}
        owner={JSON.stringify([userId, currentOrgId])} ws={ws} />}
    </WebSocketContext.Provider>
  );
}

function ConfirmationDialogs({ owner, ws }: { owner: string; ws: ReturnType<typeof useWebSocket> }) {
  const [dialog, setDialog] = useState<ReturnType<ToolConfirmationQueue['props']>>();
  const queueRef = useRef<ToolConfirmationQueue | null>(null);
  const { send, subscribe, isConnected } = ws;
  useEffect(() => {
    const current = () => {
      const auth = useAuthStore.getState();
      return auth.isAuthenticated && !!auth.user?.id && !!localStorage.getItem('access_token')
        && matchesStoredOwner(auth.user.id, auth.currentOrgId)
        && JSON.stringify([auth.user.id, auth.currentOrgId]) === owner;
    };
    const queue = new ToolConfirmationQueue(owner, send, current, rows => {
      const waiting = rows.filter(row => row.status !== 'recorded' && row.status !== 'conflict' && row.status !== 'expired');
      useMessageStore.getState().setToolConfirmRequest(waiting.length
        ? { ...waiting[0], queuedConversationIds: waiting.map(item => item.conversationId) } : null);
      setDialog(queue.props(rows));
    });
    queueRef.current = queue;
    const stopRequest = subscribe('tool_confirm_request', queue.receive);
    const stopReceipt = subscribe('tool_confirm_receipt', queue.receive);
    queue.show();
    return () => {
      stopRequest();
      stopReceipt();
      queue.dispose();
      queueRef.current = null;
      useMessageStore.getState().setToolConfirmRequest(null);
      if (!current()) clearConfirmationIndex(owner);
    };
  }, [owner, send, subscribe]);
  useEffect(() => {
    if (isConnected) queueRef.current?.reconnect();
  }, [isConnected, owner, send, subscribe]);
  return dialog ? <ToolConfirmModal {...dialog} /> : null;
}

export function useWebSocketContext(): WebSocketContextValue {
  const context = useContext(WebSocketContext);
  if (!context) {
    throw new Error('useWebSocketContext must be used within WebSocketProvider');
  }
  return context;
}
