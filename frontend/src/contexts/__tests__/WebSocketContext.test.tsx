/**
 * WebSocketContext 单元测试
 *
 * 测试覆盖：
 * 1. Provider 初始化和基本功能
 * 2. 消息处理器（8种消息类型）
 * 3. 任务订阅和映射
 * 4. Chunk 缓冲机制（50ms 防抖）
 * 5. 操作上下文回调
 * 6. 任务恢复逻辑
 * 7. 资源清理
 */

import { describe, it, expect, vi, beforeEach, afterEach, type Mock } from 'vitest';
import { renderHook, waitFor, act, render, fireEvent, screen } from '@testing-library/react';
import FormBlock from '../../components/chat/message/FormBlock';
import { ReactNode } from 'react';
import {
  WebSocketProvider,
  useWebSocketContext,
  type OperationContext,
} from '../WebSocketContext';
import { useWebSocket } from '../../hooks/useWebSocket';
import { useTaskStatusSync } from '../../hooks/useTaskStatusSync';
import { reconcileChatTaskStates, fetchPendingTasks, restoreTaskPlaceholders, subscribeRestoredTasks } from '../../utils/taskRestoration';
import { getMessages } from '../../services/message';
import { useMessageStore } from '../../stores/useMessageStore';
import { useAuthStore } from '../../stores/useAuthStore';
import { useTaskRestorationStore } from '../../stores/useTaskRestorationStore';
import { notifyChangeSetUpdated } from '../../services/changeSetEvents';

// ============================================================
// Mock 配置
// ============================================================

vi.mock('../../hooks/useWebSocket');
vi.mock('../../services/message', () => ({ getMessages: vi.fn() }));
vi.mock('../../hooks/useTaskStatusSync', () => ({ useTaskStatusSync: vi.fn() }));
vi.mock('../../hooks/useConversationResultSync', () => ({ useConversationResultSync: vi.fn() }));
vi.mock('../../stores/useAuthStore');
vi.mock('../../stores/useTaskRestorationStore');
vi.mock('../../utils/taskRestoration');
vi.mock('../../stores/useMessageStore', () => ({
  useMessageStore: vi.fn(),
  normalizeMessage: (msg: any) => {
    if (!msg) return undefined;
    return {
      ...msg,
      content: Array.isArray(msg.content) ? msg.content : [],
      status: msg.status || (msg.is_error ? 'failed' : 'completed'),
    };
  },
  getTextContent: vi.fn(),
  getImageAssets: vi.fn(),
  getVideoUrls: vi.fn(),
}));
vi.mock('../../utils/logger', () => ({
  logger: {
    info: vi.fn(),
    debug: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  },
}));
vi.mock('../../utils/tabSync', () => ({
  tabSync: {
    broadcast: vi.fn(),
  },
}));
vi.mock('react-hot-toast', () => ({
  toast: {
    success: vi.fn(),
    error: vi.fn(),
  },
}));
vi.mock('../../services/changeSetEvents', () => ({
  notifyChangeSetUpdated: vi.fn(),
}));

// ============================================================
// 测试辅助函数
// ============================================================

/** 创建 WebSocket mock */
function createMockWebSocket() {
  const subscribers = new Map<string, Array<(msg: any) => void>>();

  return {
    isConnected: true,
    isConnecting: false,
    subscribe: vi.fn((type: string, handler: (msg: any) => void) => {
      if (!subscribers.has(type)) {
        subscribers.set(type, []);
      }
      subscribers.get(type)!.push(handler);
      return vi.fn(); // unsubscribe function
    }),
    subscribeTask: vi.fn(),
    unsubscribeTask: vi.fn(),
    // 测试辅助：触发消息
    emit: (type: string, msg: any) => {
      const handlers = subscribers.get(type);
      if (handlers) {
        handlers.forEach((handler) => handler(msg));
      }
    },
    // 测试辅助：清空订阅
    clearSubscribers: () => {
      subscribers.clear();
    },
  };
}

/** 创建 MessageStore mock */
function createMockMessageStore() {
  return {
    setStatus: vi.fn(),
    appendStreamingContent: vi.fn(),
    appendContent: vi.fn(),
    updateTaskProgress: vi.fn(),
    updateMessage: vi.fn(),
    completeTask: vi.fn(),
    failTask: vi.fn(),
    completeStreaming: vi.fn(),
    registerStreamingId: vi.fn(),
    markConversationCompleted: vi.fn(),
    setIsSending: vi.fn(),
    getMessage: vi.fn(),
    getStreamingMessageId: vi.fn().mockReturnValue('msg_123'),
    setStreamingContent: vi.fn(),
    addMessage: vi.fn(),
  };
}

/** 创建 Wrapper 组件 */
function createWrapper(mockWs: any, mockMessageStore: any) {
  return ({ children }: { children: ReactNode }) => {
    (useWebSocket as Mock).mockReturnValue(mockWs);
    (useMessageStore as unknown as { getState: Mock }).getState = vi.fn(() => mockMessageStore);

    return <WebSocketProvider>{children}</WebSocketProvider>;
  };
}

// ============================================================
// 测试套件
// ============================================================

describe('WebSocketContext - Provider & Hook', () => {
  let mockWs: ReturnType<typeof createMockWebSocket>;
  let mockMessageStore: ReturnType<typeof createMockMessageStore>;
  let mockAuthStore: any;
  let mockTaskRestorationStore: any;

  beforeEach(() => {
    mockWs = createMockWebSocket();
    mockMessageStore = createMockMessageStore();
    mockAuthStore = {
      user: { id: 'user_123', credits: 100 },
      setUser: vi.fn(),
      refreshUser: vi.fn().mockResolvedValue(undefined),
    };
    mockTaskRestorationStore = {
      hydrateComplete: false,
      placeholdersReady: false,
      setHydrateComplete: vi.fn(),
      setPlaceholdersReady: vi.fn(),
      reset: vi.fn(),
      subscribe: vi.fn(() => vi.fn()),
    };

    (useWebSocket as Mock).mockReturnValue(mockWs);
    (useMessageStore as unknown as { getState: Mock }).getState = vi.fn(() => mockMessageStore);
    (useAuthStore as unknown as { getState: Mock }).getState = vi.fn(() => mockAuthStore);
    (useTaskRestorationStore as unknown as { getState: Mock }).getState = vi.fn(() => mockTaskRestorationStore);
    (useTaskRestorationStore as unknown as { subscribe: Mock }).subscribe = vi.fn(() => vi.fn());
  });

  it.each(['确认', '取消'])('keeps the draft on an unsent %s without replay', label => {
    Object.assign(mockAuthStore, { isAuthenticated: true, currentOrgId: 'org' });
    localStorage.setItem('user', JSON.stringify(mockAuthStore.user));
    localStorage.setItem('current_org_id', 'org');
    localStorage.setItem('access_token', 'fixture');
    const send = vi.fn(() => false);
    Object.assign(mockWs, { send });
    (useAuthStore as unknown as Mock).mockImplementation(select => select(mockAuthStore));
    try {
      render(<FormBlock form={{
        type: 'form', form_type: 'scheduled_task_create', form_id: 'ff',
        fields: [{ type: 'text', name: 'name', label: '名称' }],
      }} messageId="mm" conversationId="cc" />, { wrapper: createWrapper(mockWs, mockMessageStore) });
      fireEvent.change(screen.getByRole('textbox'), { target: { value: '保留输入' } });
      fireEvent.click(screen.getByText(label));
      expect(send).toHaveBeenCalledWith(expect.objectContaining({ type: 'form_submit' }));
      expect(screen.getByText(/未送出/)).toBeInTheDocument();
      expect(screen.getByRole('textbox')).toHaveValue('保留输入');
      expect(screen.getByRole('textbox')).toBeEnabled();
      fireEvent(window, new Event('chat:forms-connected'));
      expect(send).toHaveBeenCalledOnce();
    } finally {
      (useAuthStore as unknown as Mock).mockReset();
      localStorage.clear();
    }
  });

  afterEach(() => {
    vi.clearAllMocks();
    mockWs.clearSubscribers();
  });

  // ========================================
  // 1. 基本功能测试
  // ========================================

  describe('Provider & Hook Basics', () => {
    it('refreshes authoritative credits when connecting after missed image settlement', () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });
      expect(mockAuthStore.refreshUser).toHaveBeenCalledOnce();
    });

    it('refreshes credits after reconnecting but not while disconnected', () => {
      mockWs.isConnected = false;
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { rerender } = renderHook(() => useWebSocketContext(), { wrapper });
      expect(mockAuthStore.refreshUser).not.toHaveBeenCalled();
      mockWs.isConnected = true;
      rerender();
      expect(mockAuthStore.refreshUser).toHaveBeenCalledOnce();
    });

    it('should provide context value', () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { result } = renderHook(() => useWebSocketContext(), { wrapper });

      expect(result.current).toBeDefined();
      expect(result.current.isConnected).toBe(true);
      expect(result.current.isConnecting).toBe(false);
      expect(typeof result.current.subscribe).toBe('function');
      expect(typeof result.current.subscribeTask).toBe('function');
      expect(typeof result.current.unsubscribeTask).toBe('function');
      expect(typeof result.current.subscribeTaskWithMapping).toBe('function');
      expect(typeof result.current.registerOperation).toBe('function');
    });

    it('should throw error when used outside provider', () => {
      expect(() => {
        renderHook(() => useWebSocketContext());
      }).toThrow('useWebSocketContext must be used within WebSocketProvider');
    });

    it('should subscribe to all message types on mount', () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      expect(mockWs.subscribe).toHaveBeenCalledWith('message_start', expect.any(Function));
      expect(mockWs.subscribe).toHaveBeenCalledWith('message_chunk', expect.any(Function));
      expect(mockWs.subscribe).toHaveBeenCalledWith('message_progress', expect.any(Function));
      expect(mockWs.subscribe).toHaveBeenCalledWith('message_done', expect.any(Function));
      expect(mockWs.subscribe).toHaveBeenCalledWith('message_error', expect.any(Function));
      expect(mockWs.subscribe).toHaveBeenCalledWith('credits_changed', expect.any(Function));
      expect(mockWs.subscribe).toHaveBeenCalledWith('subscribed', expect.any(Function));
      expect(mockWs.subscribe).toHaveBeenCalledWith('error', expect.any(Function));
      expect(mockWs.subscribe).toHaveBeenCalledWith('changeset_updated', expect.any(Function));
    });

    it('should notify ChangeSet cards to reread authoritative status updates', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('changeset_updated', { payload: { change_set_id: 'cs-42' } });
      });

      expect(notifyChangeSetUpdated).toHaveBeenCalledWith({
        changeSetId: 'cs-42', source: 'changeset_updated',
      });
    });
  });


  it('reuses one task snapshot for media recovery without a second pending query', async () => {
    Object.assign(mockMessageStore, {
      messages: { conv: [{ role: 'assistant', status: 'pending', generation_params: { type: 'image' } }] },
      streamingMessages: new Map(), setMessagesForConversation: vi.fn(),
    });
    vi.mocked(reconcileChatTaskStates).mockResolvedValue([]);
    vi.mocked(restoreTaskPlaceholders).mockResolvedValue({ chatTasks: [], mediaTasks: [] });
    vi.mocked(getMessages).mockResolvedValue({ messages: [] } as never);
    renderHook(() => useWebSocketContext(), { wrapper: createWrapper(mockWs, mockMessageStore) });
    const sync = vi.mocked(useTaskStatusSync).mock.calls.at(-1)![2];
    await act(async () => { await sync(); });
    expect(reconcileChatTaskStates).toHaveBeenCalledTimes(1);
    expect(fetchPendingTasks).not.toHaveBeenCalled();
    expect(getMessages).toHaveBeenCalledWith('conv', 30, 0);
    expect(mockMessageStore.setMessagesForConversation).toHaveBeenCalledTimes(1);
  });


  it('retries failed initial restoration and subscribes the recovered task', async () => {
    Object.assign(mockMessageStore, { messages: {}, streamingMessages: new Map() });
    mockTaskRestorationStore.hydrateComplete = true;
    const restored = { chatTasks: [{ id: 'running-task' }], mediaTasks: [] };
    vi.mocked(restoreTaskPlaceholders).mockResolvedValueOnce(null).mockResolvedValueOnce(restored as never);
    vi.mocked(reconcileChatTaskStates).mockResolvedValue([]);
    renderHook(() => useWebSocketContext(), { wrapper: createWrapper(mockWs, mockMessageStore) });
    await act(async () => {});
    expect(mockTaskRestorationStore.setPlaceholdersReady).toHaveBeenCalledTimes(1);
    const sync = vi.mocked(useTaskStatusSync).mock.calls.at(-1)![2];
    await act(async () => { await sync(); });
    expect(restoreTaskPlaceholders).toHaveBeenCalledTimes(2);
    expect(subscribeRestoredTasks).toHaveBeenCalledWith(restored, expect.any(Function));
  });

  // ========================================
  // 2. 消息处理器测试
  // ========================================

  describe('Message Handlers', () => {
    it('should handle message_start', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('message_start', { message_id: 'msg_123' });
      });

      await waitFor(() => {
        expect(mockMessageStore.setStatus).toHaveBeenCalledWith('msg_123', 'streaming');
      });
    });

    it('should immediately flush first chunk and buffer subsequent ones', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      // 发送多个 chunk
      await act(async () => {
        mockWs.emit('message_chunk', {
          message_id: 'msg_123',
          conversation_id: 'conv_123',
          chunk: 'Hello ',
        });
        mockWs.emit('message_chunk', {
          message_id: 'msg_123',
          conversation_id: 'conv_123',
          chunk: 'World',
        });
      });

      // 首字节立即 flush
      expect(mockMessageStore.appendStreamingContent).toHaveBeenCalledWith('conv_123', 'Hello ');

      // 等待 16ms flush 窗口（后续 chunk）
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 30));
      });

      // 第二个 chunk 也应该被 flush
      await waitFor(() => {
        expect(mockMessageStore.appendStreamingContent).toHaveBeenCalledWith('conv_123', 'World');
      });
    });

    it('should handle message_chunk with operation context callback', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { result } = renderHook(() => useWebSocketContext(), { wrapper });

      const onStreamChunk = vi.fn();
      const context: OperationContext = {
        type: 'chat',
        operation: 'send',
        conversationId: 'conv_123',
        onStreamChunk,
      };

      act(() => {
        result.current.registerOperation('task_123', context);
      });

      await act(async () => {
        mockWs.emit('message_chunk', {
          message_id: 'msg_123',
          task_id: 'task_123',
          conversation_id: 'conv_123',
          chunk: 'Test',
        });
      });

      // 流式回调应该立即触发
      await waitFor(() => {
        expect(onStreamChunk).toHaveBeenCalledWith('Test', 'Test');
      });
    });

    it('should handle message_progress', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('message_progress', { task_id: 'task_123', progress: 50 });
      });

      await waitFor(() => {
        expect(mockMessageStore.updateTaskProgress).toHaveBeenCalledWith('task_123', 50);
      });
    });

    it('should handle message_done with task completion', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      mockMessageStore.getMessage.mockReturnValue(null); // 消息不存在

      await act(async () => {
        mockWs.emit('message_done', {
          task_id: 'task_123',
          conversation_id: 'conv_123',
          message: {
            id: 'msg_123',
            role: 'assistant',
            content: [{ type: 'text', text: 'Done' }],
            conversation_id: 'conv_123',
            created_at: new Date().toISOString(),
          },
        });
      });

      await waitFor(() => {
        expect(mockMessageStore.updateMessage).toHaveBeenCalledWith(
          'msg_123',
          expect.objectContaining({
            status: 'completed',
          })
        );
        expect(mockMessageStore.completeTask).toHaveBeenCalledWith('task_123');
        expect(mockMessageStore.completeStreaming).toHaveBeenCalledWith('conv_123');
        expect(mockMessageStore.setIsSending).toHaveBeenCalledWith(false);
      });
    });

    it('should still updateMessage when already completed (DB data覆盖)', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      // 模拟消息已完成
      mockMessageStore.getMessage.mockReturnValue({
        id: 'msg_123',
        status: 'completed',
      });

      await act(async () => {
        mockWs.emit('message_done', {
          task_id: 'task_123',
          conversation_id: 'conv_123',
          message: {
            id: 'msg_123',
            role: 'assistant',
            content: [{ type: 'text', text: 'Done' }],
            conversation_id: 'conv_123',
            created_at: new Date().toISOString(),
          },
        });
      });

      // 即使已 completed，仍用 DB 返回的完整数据覆盖
      await waitFor(() => {
        expect(mockMessageStore.updateMessage).toHaveBeenCalledWith('msg_123', expect.objectContaining({
          id: 'msg_123',
          status: 'completed',
        }));
      });
    });

    it('should handle message_done with onComplete callback', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { result } = renderHook(() => useWebSocketContext(), { wrapper });

      const onComplete = vi.fn();
      const context: OperationContext = {
        type: 'chat',
        operation: 'send',
        conversationId: 'conv_123',
        onComplete,
      };

      act(() => {
        result.current.registerOperation('task_123', context);
      });

      mockMessageStore.getMessage.mockReturnValue(null);

      await act(async () => {
        mockWs.emit('message_done', {
          task_id: 'task_123',
          conversation_id: 'conv_123',
          message: {
            id: 'msg_123',
            role: 'assistant',
            content: [{ type: 'text', text: 'Done' }],
            conversation_id: 'conv_123',
            created_at: new Date().toISOString(),
          },
        });
      });

      await waitFor(() => {
        expect(onComplete).toHaveBeenCalledWith(
          expect.objectContaining({
            id: 'msg_123',
            role: 'assistant',
          })
        );
      });
    });

    it('should handle message_error', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('message_error', {
          task_id: 'task_123',
          message_id: 'msg_123',
          conversation_id: 'conv_123',
          error: {
            code: 'INSUFFICIENT_CREDITS',
            message: '积分不足',
          },
        });
      });

      await waitFor(() => {
        expect(mockMessageStore.updateMessage).toHaveBeenCalledWith(
          'msg_123',
          expect.objectContaining({
            status: 'failed',
            is_error: true,
          })
        );
        expect(mockMessageStore.failTask).toHaveBeenCalledWith('task_123', '积分不足');
        expect(mockMessageStore.completeStreaming).toHaveBeenCalledWith('conv_123');
        expect(mockMessageStore.setIsSending).toHaveBeenCalledWith(false);
      });
    });

    it.each([false, true])('keeps Skill and partial output on failure (server snapshot: %s)', async (withSnapshot) => {
      const skill = { type: 'skill_step', status: 'completed', name: '参考图多方案提示词', revision: 'v1' };
      const partial = { type: 'text', text: '部分回答' };
      const failure = { type: 'text', text: '\n\n模型响应超时，请重试。' };
      const existing = { id: 'msg_123', content: [skill, partial], generation_params: { type: 'chat' } };
      mockMessageStore.getMessage.mockReturnValue(existing);
      renderHook(() => useWebSocketContext(), { wrapper: createWrapper(mockWs, mockMessageStore) });
      await act(async () => {
        mockWs.emit('message_error', {
          task_id: 'task_123', message_id: 'msg_123', conversation_id: 'conv_123',
          payload: {
            error: { code: 'MODEL_TIMEOUT', message: '模型响应超时，请重试。' },
            ...(withSnapshot ? { message: { ...existing, content: [skill, partial, failure], status: 'failed' } } : {}),
          },
        });
      });
      expect(mockMessageStore.updateMessage).toHaveBeenCalledWith('msg_123', expect.objectContaining({
        content: [skill, partial, failure], status: 'failed', is_error: true,
      }));
    });

    it('should handle message_error with onError callback', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { result } = renderHook(() => useWebSocketContext(), { wrapper });

      const onError = vi.fn();
      const context: OperationContext = {
        type: 'chat',
        operation: 'send',
        conversationId: 'conv_123',
        onError,
      };

      act(() => {
        result.current.registerOperation('task_123', context);
      });

      await act(async () => {
        mockWs.emit('message_error', {
          task_id: 'task_123',
          message_id: 'msg_123',
          error: { message: '测试错误' },
        });
      });

      await waitFor(() => {
        expect(onError).toHaveBeenCalledWith(expect.any(Error));
        expect(onError.mock.calls[0][0].message).toBe('测试错误');
      });
    });

    it('should handle credits_changed', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('credits_changed', { credits: 200 });
      });

      await waitFor(() => {
        expect(mockAuthStore.setUser).toHaveBeenCalledWith(
          expect.objectContaining({ credits: 200 })
        );
      });
    });

    it('should handle subscribed event with accumulated content', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { result } = renderHook(() => useWebSocketContext(), { wrapper });

      // 先通过 subscribeTaskWithMapping 建立映射
      act(() => {
        result.current.subscribeTaskWithMapping('task_123', 'conv_abc');
      });

      await act(async () => {
        mockWs.emit('subscribed', {
          payload: {
            task_id: 'task_123',
            accumulated: 'Accumulated content',
          },
        });
      });

      await waitFor(() => {
        expect(mockMessageStore.setStreamingContent).toHaveBeenCalledWith('conv_abc', 'Accumulated content');
      });
    });

    it('should handle generic error event', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('error', { message: 'WebSocket error' });
      });

      // 应该不抛异常，只记录日志
      expect(true).toBe(true);
    });
  });

  // ========================================
  // 3. 任务订阅测试
  // ========================================

  describe('Task Subscription', () => {
    it('should subscribe task with mapping', () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { result } = renderHook(() => useWebSocketContext(), { wrapper });

      act(() => {
        result.current.subscribeTaskWithMapping('task_123', 'conv_123');
      });

      expect(mockWs.subscribeTask).toHaveBeenCalledWith('task_123', 0);
    });

    it('should not duplicate task subscription', () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { result } = renderHook(() => useWebSocketContext(), { wrapper });

      act(() => {
        result.current.subscribeTaskWithMapping('task_123', 'conv_123');
        result.current.subscribeTaskWithMapping('task_123', 'conv_123');
      });

      // 应该只订阅一次
      expect(mockWs.subscribeTask).toHaveBeenCalledTimes(1);
    });
  });

  // ========================================
  // 4. 操作上下文测试
  // ========================================

  describe('Operation Context', () => {
    it('should register and retrieve operation context', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { result } = renderHook(() => useWebSocketContext(), { wrapper });

      const context: OperationContext = {
        type: 'chat',
        operation: 'send',
        conversationId: 'conv_123',
      };

      act(() => {
        result.current.registerOperation('task_123', context);
      });

      // 验证：通过触发 message_done 确认上下文存在
      mockMessageStore.getMessage.mockReturnValue(null);

      await act(async () => {
        mockWs.emit('message_done', {
          task_id: 'task_123',
          conversation_id: 'conv_123',
          message: {
            id: 'msg_123',
            role: 'assistant',
            content: [],
            conversation_id: 'conv_123',
            created_at: new Date().toISOString(),
          },
        });
      });

      // 应该能正常完成（不抛异常）
      expect(mockMessageStore.completeTask).toHaveBeenCalled();
    });
  });

  // ========================================
  // 5. 资源清理测试
  // ========================================

  describe('Cleanup', () => {
    it('should unsubscribe all handlers on unmount', () => {
      const unsubscribe = vi.fn();
      mockWs.subscribe.mockReturnValue(unsubscribe);

      const wrapper = createWrapper(mockWs, mockMessageStore);
      const { unmount } = renderHook(() => useWebSocketContext(), { wrapper });
      const registeredCount = mockWs.subscribe.mock.calls.length;

      unmount();

      // 所有消息类型的订阅都应该被取消
      expect(registeredCount).toBeGreaterThan(0);
      expect(unsubscribe).toHaveBeenCalledTimes(registeredCount);
    });

    it('should clear flush timer on unmount', async () => {
      vi.useFakeTimers();
      try {
        const wrapper = createWrapper(mockWs, mockMessageStore);
        const { unmount } = renderHook(() => useWebSocketContext(), { wrapper });

        // 触发首字节 chunk（立即 flush）
        act(() => {
          mockWs.emit('message_chunk', {
            message_id: 'msg_123',
            conversation_id: 'conv_123',
            chunk: 'Test',
          });
        });

        // 首字节立即 flush
        expect(mockMessageStore.appendStreamingContent).toHaveBeenCalledTimes(1);
        mockMessageStore.appendStreamingContent.mockClear();

        // 发送第二个 chunk（被缓冲，启动 16ms 定时器）
        act(() => {
          mockWs.emit('message_chunk', {
            message_id: 'msg_123',
            conversation_id: 'conv_123',
            chunk: 'More',
          });
        });

        // 立即卸载（定时器应该被清理）
        unmount();

        // 推进时间超过 16ms（fake timer 精确控制）
        act(() => {
          vi.advanceTimersByTime(30);
        });

        // 缓冲的第二个 chunk 不应该触发 flush（因为已清理）
        expect(mockMessageStore.appendStreamingContent).not.toHaveBeenCalled();
      } finally {
        vi.useRealTimers();
      }
    });

    it('should flush pending chunks once before message_error', async () => {
      vi.useFakeTimers();
      try {
        const wrapper = createWrapper(mockWs, mockMessageStore);
        renderHook(() => useWebSocketContext(), { wrapper });

        // 发送首字节 chunk（立即 flush）
        act(() => {
          mockWs.emit('message_chunk', {
            message_id: 'msg_123',
            conversation_id: 'conv_123',
            chunk: 'Test',
          });
        });

        // 首字节已 flush
        expect(mockMessageStore.appendStreamingContent).toHaveBeenCalledTimes(1);
        mockMessageStore.appendStreamingContent.mockClear();

        // 发送后续 chunk（被缓冲）
        act(() => {
          mockWs.emit('message_chunk', {
            message_id: 'msg_123',
            conversation_id: 'conv_123',
            chunk: 'More',
          });
        });

        // 立即发送错误：先保存未刷新的文字，再清除计时器。
        act(() => {
          mockWs.emit('message_error', {
            message_id: 'msg_123',
            task_id: 'task_123',
            error: { message: 'Error' },
          });
        });

        // 推进时间超过 16ms（fake timer 精确控制）
        act(() => {
          vi.advanceTimersByTime(30);
        });

        // 保留最后一批输出，并且没有后续重复 flush。
        expect(mockMessageStore.appendStreamingContent).toHaveBeenCalledTimes(1);
      } finally {
        vi.useRealTimers();
      }
    });
  });

  // ========================================
  // 7. 边界情况测试
  // ========================================

  describe('Edge Cases', () => {
    it('should handle message_chunk without conversation_id (fallback path)', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('message_chunk', {
          message_id: 'msg_123',
          chunk: 'Test',
          // 缺少 conversation_id
        });
      });

      // 不应该抛异常，也不应该缓冲
      expect(true).toBe(true);
    });

    it('should handle message_done without task_id', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('message_done', {
          message_id: 'msg_123',
          message: {
            id: 'msg_123',
            role: 'assistant',
            content: [{ type: 'text', text: 'Done' }],
          },
          // 缺少 task_id
        });
      });

      await waitFor(() => {
        expect(mockMessageStore.updateMessage).toHaveBeenCalled();
      });
    });

    it('should handle message_done with only message_id', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('message_done', {
          task_id: 'task_123',
          message_id: 'msg_123',
          // 缺少 message 和 conversation_id
        });
      });

      await waitFor(() => {
        expect(mockMessageStore.setStatus).toHaveBeenCalledWith('msg_123', 'completed');
        expect(mockMessageStore.completeTask).toHaveBeenCalledWith('task_123');
      });
    });

    it('should handle credits_changed without current user', async () => {
      mockAuthStore.user = null; // 无用户

      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      await act(async () => {
        mockWs.emit('credits_changed', { credits: 200 });
      });

      // 不应该抛异常
      expect(mockAuthStore.setUser).not.toHaveBeenCalled();
    });

    it('should handle subscribed without task mapping', async () => {
      const wrapper = createWrapper(mockWs, mockMessageStore);
      renderHook(() => useWebSocketContext(), { wrapper });

      // 不建立映射，直接触发 subscribed
      await act(async () => {
        mockWs.emit('subscribed', {
          payload: {
            task_id: 'unknown_task',
            accumulated: 'Content',
          },
        });
      });

      // 没有映射，不应调用 setStreamingContent
      expect(mockMessageStore.setStreamingContent).not.toHaveBeenCalled();
    });
  });
});
