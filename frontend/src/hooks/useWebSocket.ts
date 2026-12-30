/**
 * WebSocket Hook
 *
 * 参考实现:
 * - https://github.com/robtaussig/react-use-websocket
 *
 * 功能:
 * - 自动连接/重连
 * - 心跳保活
 * - 消息订阅
 * - 断点续传支持
 */

import { useEffect, useLayoutEffect, useRef, useCallback, useState } from 'react';
import { useAuthStore } from '../stores/useAuthStore';
import { logger } from '../utils/logger';
import { logoutOnce, silentRefresh } from '../utils/tokenManager';
import { request, type RequestOwner } from '../services/api';
import { isAccessTokenExpired, matchesStoredOwner } from '../utils/accessToken';

export { isAccessTokenExpired } from '../utils/accessToken';

// === 配置常量 ===

// WebSocket URL（自动从 API URL 推导）
function getWebSocketUrl(): string {
  // 优先使用环境变量
  if (import.meta.env.VITE_WS_URL) {
    return import.meta.env.VITE_WS_URL;
  }

  // 从 API URL 推导
  const apiBaseUrl = import.meta.env.VITE_API_BASE_URL || '';

  if (apiBaseUrl.startsWith('http://')) {
    return apiBaseUrl.replace('http://', 'ws://') + '/ws';
  }
  if (apiBaseUrl.startsWith('https://')) {
    return apiBaseUrl.replace('https://', 'wss://') + '/ws';
  }

  // 相对路径：使用当前页面的协议和主机
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const host = window.location.host;
  return `${protocol}//${host}/api/ws`;
}

const HEARTBEAT_INTERVAL = 30000; // 30秒
const RECONNECT_INTERVAL_BASE = 1000; // 基础重连间隔
const RECONNECT_INTERVAL_MAX = 30000; // 最大重连间隔（之后每30s重试，无上限）

// === 消息类型 ===

export type WSMessageType =
  // 统一消息类型
  | 'message_pending'
  | 'message_start'
  | 'message_chunk'
  | 'message_progress'
  | 'message_done'
  | 'stream_end'
  | 'message_error'
  | 'agent_step'
  | 'routing_complete'
  // 系统消息
  | 'credits_changed'
  | 'memory_extracted'
  | 'notification'
  | 'ping'
  | 'pong'
  | 'subscribe'
  | 'unsubscribe'
  | 'subscribed'
  | 'conversation_updated'
  | 'scheduled_task_result'
  | 'server_restarting'
  | 'error'
  // 工具确认
  | 'tool_call'
  | 'tool_result'
  | 'tool_confirm_request'
  | 'tool_confirm_response'
  | 'tool_confirm_query'
  | 'tool_confirm_receipt'
  | 'content_block_add'
  | 'suggestions_ready'
  | 'thinking_chunk'
  | 'image_partial_update'
  // 表单交互
  | 'form_submit'
  | 'form_submit_result'
  | 'changeset_updated'
  // 用户打断
  | 'user_steer'
  | 'control_result'
  | 'steer_result';

export interface WSMessage {
  type: WSMessageType;
  payload: Record<string, unknown>;
  timestamp: number;
  task_id?: string;
  conversation_id?: string;
  message_index?: number;
}

// === 连接状态 ===

export type ConnectionState = 'connecting' | 'connected' | 'reconnecting' | 'disconnected';

// === 订阅回调 ===

type MessageHandler = (message: WSMessage) => void;

// === Hook 返回类型 ===

export interface UseWebSocketReturn {
  sessionValid: boolean;
  sessionEpoch: number;
  connectionState: ConnectionState;
  isConnected: boolean;
  isConnecting: boolean;
  subscribe: (type: WSMessageType, handler: MessageHandler) => () => void;
  subscribeTask: (taskId: string, lastIndex?: number) => void;
  unsubscribeTask: (taskId: string) => void;
  send: (message: Omit<WSMessage, 'timestamp'>) => boolean;
}

// === 获取 Token 函数 ===

function getToken(): string | null {
  return localStorage.getItem('access_token');
}

function isAuthenticated(expected?: RequestOwner): boolean {
  const { user, currentOrgId, isAuthenticated } = useAuthStore.getState();
  const token = getToken();
  return !!(token && isAuthenticated && user?.id &&
    (!expected || (expected.userId === user.id && expected.orgId === currentOrgId)) &&
    matchesStoredOwner(user.id, currentOrgId, token));
}

/**
 * WebSocket 握手失败时浏览器不会暴露服务端的 HTTP 401/403，通常只会
 * 触发 code=1006。连接前主动检查 JWT 的 exp，避免用过期 token 无限重连。
 */
// === Hook 实现 ===

export function useWebSocket(): UseWebSocketReturn {
  const [sessionEpoch, setSessionEpoch] = useState(0);
  const [sessionValid, setSessionValid] = useState(() => isAuthenticated());
  const generation = useRef(0);
  const wsRef = useRef<WebSocket | null>(null);
  const handlersRef = useRef<Map<WSMessageType, Set<MessageHandler>>>(new Map());
  const reconnectAttemptsRef = useRef(0);
  const reconnectTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const heartbeatIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const isCleaningUpRef = useRef(false);
  // 服务器重启期间的重连不应被误判为认证失败
  const isServerRestartingRef = useRef(false);
  // 用于打破 handleServerRestart <-> connect 循环依赖
  const connectRef = useRef<(() => void) | null>(null);
  // WS 未连接时缓存订阅请求，连接后自动重发
  const pendingSubscriptionsRef = useRef<Map<string, number>>(new Map());
  // 多次重连只允许共享同一个 Token 刷新请求。
  const tokenRefreshRef = useRef<Promise<string> | null>(null);

  const [connectionState, setConnectionState] = useState<ConnectionState>('disconnected');

  // 清理函数
  const cleanup = useCallback(() => {
    generation.current++;
    isCleaningUpRef.current = true;

    if (reconnectTimeoutRef.current) {
      clearTimeout(reconnectTimeoutRef.current);
      reconnectTimeoutRef.current = null;
    }
    if (heartbeatIntervalRef.current) {
      clearInterval(heartbeatIntervalRef.current);
      heartbeatIntervalRef.current = null;
    }
    if (wsRef.current) {
      wsRef.current.close(1000, 'Client cleanup');
      wsRef.current = null;
    }

    isCleaningUpRef.current = false;
  }, []);

  // 分发消息给订阅者
  const dispatchMessage = useCallback((message: WSMessage) => {
    const handlers = handlersRef.current.get(message.type);
    if (handlers) {
      handlers.forEach((handler) => {
        try {
          handler(message);
        } catch (error) {
          logger.error('ws:dispatch', 'Handler error', error);
        }
      });
    }
  }, []);

  // 启动心跳
  const startHeartbeat = useCallback(() => {
    if (heartbeatIntervalRef.current) {
      clearInterval(heartbeatIntervalRef.current);
    }

    heartbeatIntervalRef.current = setInterval(() => {
      if (isAuthenticated() && wsRef.current?.readyState === WebSocket.OPEN) {
        wsRef.current.send(
          JSON.stringify({
            type: 'pong',
            payload: {},
            timestamp: Date.now(),
          })
        );
      }
    }, HEARTBEAT_INTERVAL);
  }, []);

  // 计算重连延迟（指数退避）
  const getReconnectDelay = useCallback(() => {
    const delay = Math.min(
      RECONNECT_INTERVAL_BASE * Math.pow(2, reconnectAttemptsRef.current),
      RECONNECT_INTERVAL_MAX
    );
    return delay;
  }, []);

  // 处理服务器重启消息
  const handleServerRestart = useCallback(() => {
    logger.info('ws:connection', 'Server restarting, will reconnect with jitter');
    isServerRestartingRef.current = true;
    cleanup();

    // 增加随机抖动（3-8秒），错开重连峰值，给后端足够启动时间
    const jitter = 3000 + Math.random() * 5000;
    reconnectAttemptsRef.current = 0; // 重置重连计数

    reconnectTimeoutRef.current = setTimeout(() => {
      // 使用 ref 调用 connect，打破循环依赖
      connectRef.current?.();
    }, jitter);
  }, [cleanup]);

  // 连接 WebSocket
  const connect = useCallback(async () => {
    const beforeRefresh = generation.current;
    const auth = useAuthStore.getState();
    const expectedOwner = { userId: auth.user?.id ?? null, orgId: auth.currentOrgId };
    let token = getToken();
    if (!token || !isAuthenticated(expectedOwner)) {
      logger.info('ws:connection', 'Not authenticated, skip connection');
      return;
    }

    if (wsRef.current?.readyState === WebSocket.OPEN) {
      return;
    }

    if (isCleaningUpRef.current) {
      return;
    }

    if (isAccessTokenExpired(token)) {
      logger.info('ws:connection', 'Access token expired or near expiry, refreshing before connect');
      const refreshPromise = tokenRefreshRef.current || (tokenRefreshRef.current = silentRefresh());
      try {
        token = await refreshPromise;
      } catch {
        return;
      } finally {
        if (tokenRefreshRef.current === refreshPromise) {
          tokenRefreshRef.current = null;
        }
      }
      if (!token || !isAuthenticated(expectedOwner) || isCleaningUpRef.current) {
        return;
      }
    }

    if (beforeRefresh !== generation.current) return;
    const orgId = expectedOwner.orgId;
    cleanup();
    const attempt = generation.current;
    setConnectionState('connecting');

    let ticket: string;
    try {
      const response = await request<{ ticket: string }>({
        url: '/auth/ws-ticket', method: 'POST', expectedOwner,
      });
      ticket = response.ticket;
    } catch (error) {
      logger.warn('ws:connection', 'Failed to create connection ticket', {
        reason: error instanceof Error ? error.message : String(error),
      });
      return;
    }
    if (!isAuthenticated(expectedOwner) || isCleaningUpRef.current || generation.current !== attempt) {
      return;
    }

    const wsUrl = `${getWebSocketUrl()}?ticket=${encodeURIComponent(ticket)}`;
    logger.info('ws:connection', 'Connecting');

    const ws = new WebSocket(wsUrl);
    wsRef.current = ws;

    ws.onopen = () => {
      if (wsRef.current !== ws || generation.current !== attempt || !isAuthenticated(expectedOwner)) return;
      logger.info('ws:connection', 'Connected');
      isServerRestartingRef.current = false;
      setConnectionState('connected');
      reconnectAttemptsRef.current = 0;
      startHeartbeat();

      // 重连后重发 pending 订阅（WS 断线期间缓存的任务订阅）
      // 多租户隔离：如果 org 已切换，清空旧 org 的 pending 订阅
      if (pendingSubscriptionsRef.current.size > 0) {
        const currentOrg = localStorage.getItem('current_org_id') || '';
        const wsOrg = orgId || '';
        if (currentOrg !== wsOrg) {
          logger.info('ws:connection', 'Org changed, clearing pending subscriptions', {
            oldOrg: wsOrg, newOrg: currentOrg,
          });
          pendingSubscriptionsRef.current.clear();
        } else {
          logger.info('ws:connection', 'Flushing pending subscriptions', {
            count: pendingSubscriptionsRef.current.size,
          });
          pendingSubscriptionsRef.current.forEach((lastIndex, taskId) => {
            ws.send(JSON.stringify({
              type: 'subscribe',
              payload: {
                task_id: taskId,
                last_index: lastIndex,
                last_delivery_seq: lastIndex,
              },
              timestamp: Date.now(),
            }));
          });
          pendingSubscriptionsRef.current.clear();
        }
      }
    };

    ws.onclose = (event) => {
      if (wsRef.current !== ws || generation.current !== attempt || !isAuthenticated(expectedOwner)) return;
      logger.info('ws:connection', 'Closed', { code: event.code, reason: event.reason });
      setConnectionState('disconnected');

      if (heartbeatIntervalRef.current) {
        clearInterval(heartbeatIntervalRef.current);
        heartbeatIntervalRef.current = null;
      }

      // 认证失败：只有后端明确返回 4001/4002 才是 token 无效
      // 1006 是"异常关闭"（网络断开/服务器重启），不代表认证失败
      const isAuthError =
        event.code === 4001 ||
        event.code === 4002;

      if (isAuthError) {
        logger.warn('ws:connection', 'Auth failed, unified logout', { code: event.code });
        logoutOnce();
        return;
      }

      // 非主动清理时自动重连（含服务器重启 code=1000 的场景）
      if (
        !isCleaningUpRef.current &&
        isAuthenticated()
      ) {
        setConnectionState('reconnecting');
        const delay = getReconnectDelay();
        reconnectAttemptsRef.current++;
        logger.info('ws:connection', 'Reconnecting', { delay, attempt: reconnectAttemptsRef.current });

        reconnectTimeoutRef.current = setTimeout(() => {
          // 使用 ref 调用 connect，避免声明顺序问题
          connectRef.current?.();
        }, delay);
      }
    };

    ws.onerror = () => {
      logger.error('ws:connection', 'WebSocket error');
    };

    ws.onmessage = (event) => {
      if (wsRef.current !== ws || generation.current !== attempt || !isAuthenticated(expectedOwner)) return;
      try {
        const message: WSMessage = JSON.parse(event.data);

        // 处理心跳
        if (message.type === 'ping') {
          ws.send(
            JSON.stringify({
              type: 'pong',
              payload: {},
              timestamp: Date.now(),
            })
          );
          return;
        }

        // 处理服务器重启通知
        if (message.type === 'server_restarting') {
          handleServerRestart();
          return;
        }

        // 分发消息
        dispatchMessage(message);
      } catch (error) {
        logger.error('ws:message', 'Message parse error', error);
      }
    };
  }, [cleanup, startHeartbeat, getReconnectDelay, dispatchMessage, handleServerRestart]);

  // 更新 connectRef，供 handleServerRestart 使用（避免渲染期间修改 ref）
  useLayoutEffect(() => {
    connectRef.current = connect;
  });

  // 订阅消息类型
  const subscribe = useCallback((type: WSMessageType, handler: MessageHandler) => {
    if (!handlersRef.current.has(type)) {
      handlersRef.current.set(type, new Set());
    }
    handlersRef.current.get(type)!.add(handler);

    // 返回取消订阅函数
    return () => {
      handlersRef.current.get(type)?.delete(handler);
    };
  }, []);

  // 订阅任务（WS 未连接时入队列，连接后自动重发）
  const subscribeTask = useCallback((taskId: string, lastIndex: number = -1) => {
    if (!isAuthenticated()) return;
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(
        JSON.stringify({
          type: 'subscribe',
          payload: {
            task_id: taskId,
            last_index: lastIndex,
            last_delivery_seq: lastIndex,
          },
          timestamp: Date.now(),
        })
      );
      logger.info('ws:subscribe', 'Subscribed to task', { taskId });
    } else {
      pendingSubscriptionsRef.current.set(taskId, lastIndex);
      logger.info('ws:subscribe', 'Queued pending subscription', { taskId });
    }
  }, []);

  // 取消订阅任务
  const unsubscribeTask = useCallback((taskId: string) => {
    if (!isAuthenticated()) return;
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(
        JSON.stringify({
          type: 'unsubscribe',
          payload: { task_id: taskId },
          timestamp: Date.now(),
        })
      );
      logger.info('ws:subscribe', 'Unsubscribed from task', { taskId });
    }
  }, []);

  // 发送消息
  const send = useCallback((message: Omit<WSMessage, 'timestamp'>) => {
    if (!isAuthenticated()) return false;
    const socket = wsRef.current;
    if (socket?.readyState !== WebSocket.OPEN) return false;
    socket.send(JSON.stringify({ ...message, timestamp: Date.now() }));
    return true;
  }, []);

  // 页面可见性变化：切回前台时检查并重连
  useEffect(() => {
    const handleVisibilityChange = () => {
      if (
        document.visibilityState === 'visible' &&
        wsRef.current?.readyState !== WebSocket.OPEN &&
        isAuthenticated()
      ) {
        logger.info('ws:connection', 'Tab visible, reconnecting');
        reconnectAttemptsRef.current = 0;
        connectRef.current?.();
      }
    };

    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => document.removeEventListener('visibilitychange', handleVisibilityChange);
  }, []);

  // 网络恢复：offline → online 时重连
  useEffect(() => {
    const handleOnline = () => {
      if (
        wsRef.current?.readyState !== WebSocket.OPEN &&
        isAuthenticated()
      ) {
        logger.info('ws:connection', 'Network online, reconnecting');
        reconnectAttemptsRef.current = 0;
        connectRef.current?.();
      }
    };

    window.addEventListener('online', handleOnline);
    return () => window.removeEventListener('online', handleOnline);
  }, []);

  // 监听认证状态变化（Zustand 状态驱动，同 tab 登录/退出也能感知）
  useEffect(() => {
    let valid = isAuthenticated();
    const reconcile = (changed: boolean) => {
      const next = isAuthenticated();
      if (!changed && next === valid) return;
      valid = next;
      pendingSubscriptionsRef.current.clear();
      cleanup();
      setConnectionState('disconnected');
      setSessionEpoch(n => n + 1);
      setSessionValid(next);
      if (next) void connect();
    };
    const unsubscribe = useAuthStore.subscribe((state, prev) => {
      reconcile(state.user?.id !== prev.user?.id || state.currentOrgId !== prev.currentOrgId
        || state.isAuthenticated !== prev.isAuthenticated);
    });
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || ['access_token', 'user', 'current_org_id'].includes(event.key)) {
        reconcile(event.key === null);
      }
    };
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener('storage', onStorage);
      unsubscribe();
    };
  }, [connect, cleanup]);

  // 自动连接
  useEffect(() => {
    if (isAuthenticated()) {
      // eslint-disable-next-line react-hooks/set-state-in-effect
      connect();
    }
    return cleanup;
  }, [connect, cleanup]);

  return {
    sessionValid, sessionEpoch, connectionState,
    isConnected: connectionState === 'connected',
    isConnecting: connectionState === 'connecting' || connectionState === 'reconnecting',
    subscribe,
    subscribeTask,
    unsubscribeTask,
    send,
  };
}
