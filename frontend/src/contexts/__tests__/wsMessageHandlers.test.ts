/**
 * wsMessageHandlers 单元测试
 *
 * 测试从 WebSocketContext 提取的纯函数 handler 工厂。
 * 由于是纯函数，不依赖 React，可以直接测试。
 *
 * 覆盖：
 * 1. createWSMessageHandlers 返回 8 个 handler
 * 2. message_start: 设置消息状态为 streaming
 * 3. message_chunk: 缓冲机制 + 流式回调
 * 4. message_progress: 更新任务进度
 * 5. message_done: 任务完成 + 幂等检查 + 回调
 * 6. message_error: 错误处理 + 缓冲清理
 * 7. credits_changed: 积分更新
 * 8. flushChunkBuffer: 批量刷新
 * 9. 边界情况
 */

import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { createWSMessageHandlers, flushChunkBuffer, type HandlerDeps, type MessageStoreActions } from '../wsMessageHandlers';
import type { Message } from '../../types/message';
import type { WSIncomingMessage } from '../wsMessageHandlerShared';
import { scheduledTaskForm } from '../../test/fixtures/scheduledTaskForm';
import realSupplier from '../../../../backend/tests/fixtures/chat_skill_real_supplier_delivery_20261122.json';
import { create } from 'zustand';
import { createMessageSlice, type MessageSlice, type MessageSliceDeps } from '../../stores/slices/messageSlice';

const scheduledStore = vi.hoisted(() => ({ optimisticUpdate: vi.fn(), fetchRuns: vi.fn(), fetchTasks: vi.fn() }));
vi.mock('../../stores/useScheduledTaskStore', () => ({ useScheduledTaskStore: { getState: () => scheduledStore } }));

// Mock 外部依赖
vi.mock('../../stores/useMessageStore', () => ({
  useMessageStore: vi.fn(),
  normalizeMessage: (msg: any) => ({
    ...msg,
    content: Array.isArray(msg.content) ? msg.content : [],
    status: msg.status || 'completed',
  }),
}));

const mockSetUser = vi.fn();
const mockAuthStore = {
  user: { id: 'user_123', credits: 100 } as any,
  setUser: mockSetUser,
  refreshUser: vi.fn().mockResolvedValue(undefined),
};

vi.mock('../../stores/useAuthStore', () => ({
  useAuthStore: {
    getState: () => mockAuthStore,
  },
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
  tabSync: { broadcast: vi.fn() },
}));

vi.mock('react-hot-toast', () => ({
  toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() }),
}));

// ============================================================
// 测试辅助
// ============================================================

function createMockStore(): MessageStoreActions {
  return {
    setStatus: vi.fn(),
    appendStreamingContent: vi.fn(),
    commitContentDelivery: vi.fn(),
    appendContent: vi.fn(),
    updateTaskProgress: vi.fn(),
    updateMessage: vi.fn(),
    addMessage: vi.fn(),
    completeTask: vi.fn(),
    failTask: vi.fn(),
    completeStreaming: vi.fn(),
    completeStreamingWithMessage: vi.fn(),
    registerStreamingId: vi.fn(),
    beginResumedStreaming: vi.fn(),
    markConversationCompleted: vi.fn(),
    setIsSending: vi.fn(),
    getMessage: vi.fn(),
    getStreamingMessageId: vi.fn().mockReturnValue('msg_1'),
    setStreamingContent: vi.fn(),
    restoreStreamingBlocks: vi.fn(),
    replaceLastTextBlock: vi.fn(),
    setAgentStepHint: vi.fn(),
    clearAgentStepHint: vi.fn(),
    appendStreamingThinking: vi.fn(),
    appendContentBlock: vi.fn(),
    updateContentBlock: vi.fn(),
    markForceRefresh: vi.fn(),
    setSuggestions: vi.fn(),
  };
}

function createMockDeps(store: MessageStoreActions): HandlerDeps {
  return {
    getStore: () => store,
    subscribedTasksRef: { current: new Set<string>() },
    taskConversationMapRef: { current: new Map<string, string>() },
    operationContextRef: { current: new Map() },
    chunkBufferRef: { current: new Map() },
    flushTimerRef: { current: null },
    unsubscribeTask: vi.fn(),
    send: vi.fn(),
  };
}

describe('independent chat image delivery', () => {
  beforeEach(() => vi.clearAllMocks());
  const replayDir = process.env.CHAT_EXECUTION_WS_REPLAY_DIR;
  const scenarios = ['recorded-first', 'recorded-fifth', 'text-to-image', 'image-to-image'];
  for (const scenario of ['recorded-write-once', 'recorded-retired', 'recorded-third-output', 'recorded-quoted-output',
    'new-third-output', 'recorded-third-history', 'new-third-history',
    'continuity-ordinary-1', 'continuity-ordinary-2', 'continuity-ordinary-3',
    'continuity-ordinary-4', 'continuity-ordinary-5', 'continuity-ordinary-6',
    'continuity-skill-1', 'continuity-skill-2', 'continuity-skill-3']) {
    if (replayDir && existsSync(join(replayDir, scenario + '.json'))) scenarios.push(scenario);
  }
  it.skipIf(!replayDir).each(scenarios)('projects the actual local worker receipt for %s', scenario => {
    const dir = replayDir!;
    const [pending, done] = JSON.parse(readFileSync(join(dir, scenario + '.json'), 'utf8')) as WSIncomingMessage[];
    const store = createMockStore();
    const handlers = createWSMessageHandlers(createMockDeps(store));
    handlers.message_pending(pending);
    const placeholder = vi.mocked(store.addMessage).mock.calls[0][1];
    expect(placeholder.status).toBe('pending');
    expect(placeholder.content[0]).toMatchObject({ type: 'image', url: null });
    vi.mocked(store.getMessage).mockReturnValue(placeholder);
    handlers.message_done(done);
    const [messageId, final] = vi.mocked(store.updateMessage).mock.calls.at(-1)!;
    expect(messageId).toBe(placeholder.id);
    expect(final).toMatchObject({ status: 'completed', content: [{
      type: 'image', url: expect.stringMatching(scenario.startsWith('continuity-')
        ? /\/generated\/[\da-f-]+\.png$/ : /\/generated\/local-replay\.png$/),
      width: 30, height: ['image-to-image', 'new-third-output', 'new-third-history', 'continuity-ordinary-6', 'continuity-skill-3'].includes(scenario) ? 40 : 30,
    }] });
    vi.mocked(store.getMessage).mockReturnValue({ ...placeholder, ...final } as Message);
    handlers.message_pending(pending);
    expect(store.updateMessage).toHaveBeenCalledOnce();
    expect(store.completeStreaming).not.toHaveBeenCalled();
  });

  it('accepts a placeholder without registering parent streaming or sending state', () => {
    const store = createMockStore(); const deps = createMockDeps(store);
    const handlers = createWSMessageHandlers(deps);
    handlers.message_pending({ type: 'message_pending', task_id: 'image-task', payload: { message: {
      id: 'image-msg', conversation_id: 'conv', role: 'assistant', content: [{ type: 'image', url: null }],
      status: 'pending', generation_params: { origin: 'chat_image', task_id: 'image-task' },
    } } });
    expect(store.addMessage).toHaveBeenCalledOnce();
    expect(store.registerStreamingId).not.toHaveBeenCalled();
    expect(store.setIsSending).not.toHaveBeenCalled();
    expect(deps.send).toHaveBeenCalledWith({ type: 'subscribe', payload: { task_id: 'image-task' } });
  });

  it.each(['completed', 'failed'])('publishes a %s child without ending or flushing its parent', status => {
    const store = createMockStore(); const deps = createMockDeps(store);
    deps.chunkBufferRef.current.set('parent-msg', { chunk: 'unfinished parent text', conversationId: 'conv' });
    createWSMessageHandlers(deps).message_done({ type: 'message_done', task_id: 'image-task', conversation_id: 'conv',
      payload: { message: { id: 'image-msg', conversation_id: 'conv', role: 'assistant', status,
        content: [{ type: 'image', url: status === 'completed' ? 'saved' : null, failed: status === 'failed' }],
        generation_params: { origin: 'chat_image', task_id: 'image-task' } } } });
    expect(store.updateMessage).toHaveBeenCalledWith('image-msg', expect.objectContaining({ status }));
    expect(store.setIsSending).not.toHaveBeenCalled();
    expect(store.markConversationCompleted).not.toHaveBeenCalled();
    expect(store.completeStreaming).not.toHaveBeenCalled();
    expect(deps.chunkBufferRef.current.get('parent-msg')?.chunk).toBe('unfinished parent text');
    expect(mockAuthStore.refreshUser).toHaveBeenCalledOnce();
  });

  it('updates the accepted video placeholder in place without ending a chat stream', () => {
    const store = createMockStore();
    const deps = createMockDeps(store);
    const handlers = createWSMessageHandlers(deps);
    const taskId = 'video-task';
    const placeholder = {
      id: 'video-message', conversation_id: 'conv', role: 'assistant' as const,
      status: 'pending' as const, content: [{ type: 'text' as const, text: '视频任务排队中' }],
      generation_params: { origin: 'agent_video', type: 'video' as const, task_id: taskId },
    };
    const pending = { type: 'message_pending', task_id: taskId, payload: { message: placeholder } };
    handlers.message_pending(pending);
    expect(store.addMessage).toHaveBeenCalledWith('conv', expect.objectContaining({ id: placeholder.id, status: 'pending' }));
    expect(deps.send).toHaveBeenCalledWith({ type: 'subscribe', payload: { task_id: taskId } });

    vi.mocked(store.getMessage).mockReturnValue(placeholder as Message);
    deps.chunkBufferRef.current.set('parent-msg', { chunk: 'active chat', conversationId: 'conv' });
    const complete = { ...placeholder, status: 'completed' as const,
      content: [{ type: 'video' as const, url: 'https://example.com/video.mp4' }],
    };
    handlers.message_done({ type: 'message_done', task_id: taskId, conversation_id: 'conv',
      payload: { message: complete } });
    expect(store.updateMessage).toHaveBeenCalledWith(placeholder.id, expect.objectContaining({
      status: 'completed', content: complete.content,
    }));
    expect(store.completeStreaming).not.toHaveBeenCalled();
    expect(store.markConversationCompleted).not.toHaveBeenCalled();
    expect(deps.chunkBufferRef.current.get('parent-msg')?.chunk).toBe('active chat');
    expect(mockAuthStore.refreshUser).toHaveBeenCalledOnce();

    vi.mocked(store.getMessage).mockReturnValue(complete as Message);
    handlers.message_pending(pending);
    expect(store.updateMessage).toHaveBeenCalledOnce();
  });

  it('refreshes refunded credits on a child error without touching parent streaming', () => {
    const store = createMockStore(); const deps = createMockDeps(store);
    vi.mocked(store.getMessage).mockReturnValue({ id: 'image-msg', status: 'pending',
      generation_params: { origin: 'chat_image', type: 'image' }, content: [{ type: 'image', url: null }] } as any);
    deps.chunkBufferRef.current.set('parent-msg', { chunk: 'unfinished parent text', conversationId: 'conv' });
    createWSMessageHandlers(deps).message_error({ type: 'message_error', task_id: 'image-task',
      message_id: 'image-msg', conversation_id: 'conv', error: { message: 'generation failed' } });
    expect(mockAuthStore.refreshUser).toHaveBeenCalledOnce();
    expect(store.setIsSending).not.toHaveBeenCalled();
    expect(store.completeStreaming).not.toHaveBeenCalled();
    expect(deps.chunkBufferRef.current.get('parent-msg')?.chunk).toBe('unfinished parent text');
  });

  it('ignores delayed pending events after a child completed', () => {
    const store = createMockStore();
    vi.mocked(store.getMessage).mockReturnValue({ id: 'image-msg', status: 'completed' } as any);
    createWSMessageHandlers(createMockDeps(store)).message_pending({ type: 'message_pending', task_id: 'image-task',
      payload: { message: { id: 'image-msg', conversation_id: 'conv', status: 'pending',
        generation_params: { origin: 'chat_image', task_id: 'image-task' } } } });
    expect(store.addMessage).not.toHaveBeenCalled();
  });
});

// ============================================================
// 测试套件
// ============================================================

describe('scheduled task completion projection', () => {
  it.each(['scheduled_task_completed', 'scheduled_task_failed'] as const)('keeps persisted pause intent on %s and refreshes authoritative state', async (event) => {
    vi.clearAllMocks();
    const handlers = createWSMessageHandlers(createMockDeps(createMockStore()));
    handlers[event]({ type: event, data: { task_id: 'task-1', status: event === 'scheduled_task_completed' ? 'success' : 'failed',
      task_status: 'paused', schedule_enabled: false, next_run_at: null } });
    await vi.waitFor(() => expect(scheduledStore.optimisticUpdate).toHaveBeenCalledWith('task-1', expect.objectContaining({
      status: 'paused', schedule_enabled: false, next_run_at: null,
    })));
    expect(scheduledStore.fetchTasks).toHaveBeenCalledOnce();
    expect(scheduledStore.fetchRuns).toHaveBeenCalledWith('task-1');
  });
});

describe('wsMessageHandlers', () => {
  let store: MessageStoreActions;
  let deps: HandlerDeps;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  let handlers: Record<string, (msg: any) => void>;

  beforeEach(() => {
    vi.useFakeTimers();
    store = createMockStore();
    deps = createMockDeps(store);
    handlers = createWSMessageHandlers(deps);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  // ========================================
  // 1. 工厂函数基本验证
  // ========================================

  describe('createWSMessageHandlers', () => {
    it('should return all 14 handlers', () => {
      const expectedTypes = [
        'message_start', 'message_chunk', 'message_progress',
        'message_done', 'message_error', 'image_partial_update',
        'credits_changed', 'subscribed', 'conversation_updated',
        'memory_extracted', 'thinking_chunk', 'agent_step',
        'routing_complete', 'error',
      ];

      for (const type of expectedTypes) {
        expect(handlers[type]).toBeDefined();
        expect(typeof handlers[type]).toBe('function');
      }
    });
  });

  // ========================================
  // 2. message_start
  // ========================================

  describe('control receipts', () => {
    const source = { id:'msg_1', conversation_id:'conv_1', status:'streaming', task_id:'task_1', execution_attempt:4 } as Message;
    it.each(['requested','terminal','paused','cancelled'])('does not derive execution state from %s', outcome => {
      vi.mocked(store.getMessage).mockReturnValue(source);
      handlers.control_result({task_id:'task_1', message_id:'msg_1', conversation_id:'conv_1',
        payload:{action:outcome==='cancelled' ? 'cancel':'pause',outcome,execution_attempt:4}});
      expect(store.completeStreaming).not.toHaveBeenCalled();
      expect(store.updateMessage).not.toHaveBeenCalled();
      expect(deps.unsubscribeTask).not.toHaveBeenCalled();
      expect(deps.send).toHaveBeenCalledTimes(outcome==='requested'?0:1);
    });
    it.each([['task_1',3,'msg_1'],['child',4,'msg_1'],['task_1',4,'other']])('ignores stale snapshot %s/%i/%s',(task,attempt,id)=>{
      vi.mocked(store.getMessage).mockReturnValue(source);
      handlers.subscribed({payload:{task_id:task,message_id:id,execution_attempt:attempt,delivery_status:'paused'}});
      expect(store.completeStreaming).not.toHaveBeenCalled();
      expect(store.updateMessage).not.toHaveBeenCalled();
    });
  });

  describe('message_start', () => {
    it('should rebind the active stream before setting status', () => {
      handlers.message_start({ message_id: 'msg_1', conversation_id: 'conv_1' });
      expect(store.registerStreamingId).toHaveBeenCalledWith('conv_1', 'msg_1');
      expect(store.setStatus).toHaveBeenCalledWith('msg_1', 'streaming');
    });

    it('should ignore messages without message_id', () => {
      handlers.message_start({});
      expect(store.setStatus).not.toHaveBeenCalled();
    });

    it('should bind the stream before status when conversation and message are present', () => {
      handlers.message_start({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
      });

      expect(store.registerStreamingId).toHaveBeenCalledWith('conv_1', 'msg_1');
      expect(store.setStatus).toHaveBeenCalledWith('msg_1', 'streaming');
    });

    it('should ignore a late start for a locally paused message', () => {
      (store.getStreamingMessageId as ReturnType<typeof vi.fn>).mockReturnValue(null);
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue({ status: 'interrupted' });

      handlers.message_start({ message_id: 'msg_1', conversation_id: 'conv_1' });

      expect(store.registerStreamingId).not.toHaveBeenCalled();
      expect(store.setStatus).not.toHaveBeenCalled();
    });
  });

  // ========================================
  // 3. message_chunk
  // ========================================

  describe('message_chunk', () => {
    it('routes identified model text directly and applies save status without a text replacement', () => {
      deps.chunkBufferRef.current.set('msg_1', { chunk: '前置说明。', conversationId: 'conv_1' });
      handlers.message_chunk({ type: 'message_chunk', conversation_id: 'conv_1', message_id: 'msg_1',
        payload: { chunk: '# 方案一', content_delivery_id: 'body', content_offset: 0 } });
      expect(store.appendStreamingContent).toHaveBeenNthCalledWith(1, 'conv_1', '前置说明。');
      expect(store.appendStreamingContent).toHaveBeenNthCalledWith(2, 'conv_1', '# 方案一',
        { content_delivery_id: 'body', content_offset: 0 });
      const status = { type: 'content_delivery_status', content_delivery_id: 'body',
        content_artifact_id: 'artifact', image_confirmation_pending: true, content_incomplete: false, content_bytes: 11 };
      handlers.content_block_add({ type: 'content_block_add', conversation_id: 'conv_1',
        message_id: 'msg_1', payload: { block: status } });
      expect(store.commitContentDelivery).toHaveBeenCalledWith('conv_1', status);
      expect(store.appendContentBlock).not.toHaveBeenCalled();
      expect(store.replaceLastTextBlock).not.toHaveBeenCalled();
      expect(deps.chunkBufferRef.current.size).toBe(0);
    });

    it('should immediately flush first chunk and buffer subsequent ones', () => {
      handlers.message_chunk({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        chunk: 'Hello ',
      });

      // 首字节立即 flush（不再缓冲）
      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_1', 'Hello ');

      // flush 后 buffer 保留空标记（防止后续 chunk 被当首字节）
      expect(deps.chunkBufferRef.current.size).toBe(1);
      expect(deps.chunkBufferRef.current.get('msg_1')?.chunk).toBe('');
    });

    it('should accumulate subsequent chunks in buffer', () => {
      handlers.message_chunk({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        chunk: 'Hello ',
      });

      // 首字节立即 flush
      expect(store.appendStreamingContent).toHaveBeenCalledTimes(1);
      store.appendStreamingContent.mockClear();

      // flush 后 buffer 中留有空标记（防止后续 chunk 被当首字节）
      expect(deps.chunkBufferRef.current.get('msg_1')?.chunk).toBe('');

      handlers.message_chunk({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        chunk: 'World',
      });

      // 第二个 chunk 被缓冲（不立即 flush）
      expect(store.appendStreamingContent).not.toHaveBeenCalled();
      expect(deps.chunkBufferRef.current.get('msg_1')?.chunk).toBe('World');
    });

    it('should trigger onStreamChunk callback immediately', () => {
      const onStreamChunk = vi.fn();
      deps.operationContextRef.current.set('task_1', {
        type: 'chat',
        operation: 'send',
        conversationId: 'conv_1',
        onStreamChunk,
      });

      handlers.message_chunk({
        message_id: 'msg_1',
        task_id: 'task_1',
        conversation_id: 'conv_1',
        chunk: 'Test',
      });

      expect(onStreamChunk).toHaveBeenCalledWith('Test', 'Test');
    });

    it('should resolve conversation from task mapping when event omits it', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_mapped');

      handlers.message_chunk({
        message_id: 'msg_1',
        task_id: 'task_1',
        chunk: 'mapped chunk',
      });

      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_mapped', 'mapped chunk');
    });

    it('should ignore late chunks for a locally paused message', () => {
      (store.getStreamingMessageId as ReturnType<typeof vi.fn>).mockReturnValue(null);
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue({ status: 'interrupted' });

      handlers.message_chunk({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        chunk: 'late chunk',
      });

      expect(store.registerStreamingId).not.toHaveBeenCalled();
      expect(store.appendStreamingContent).not.toHaveBeenCalled();
      expect(deps.chunkBufferRef.current.size).toBe(0);
    });

    it('should accept chunks after the user explicitly resumes the same message', () => {
      (store.getStreamingMessageId as ReturnType<typeof vi.fn>).mockReturnValue('msg_1');
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue({ status: 'interrupted' });

      handlers.message_chunk({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        chunk: 'resumed chunk',
      });

      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_1', 'resumed chunk');
    });

    it('should ignore a duplicate delivery sequence', () => {
      const event = {
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        delivery_seq: 8,
        chunk: 'once',
      };
      handlers.message_chunk(event);
      handlers.message_chunk({ ...event, chunk: 'duplicate' });

      expect(store.appendStreamingContent).toHaveBeenCalledTimes(1);
      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_1', 'once');
    });

    it('should flush subsequent chunks after 16ms', () => {
      // 首字节立即 flush
      handlers.message_chunk({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        chunk: 'Hello',
      });
      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_1', 'Hello');
      store.appendStreamingContent.mockClear();

      // 后续 chunk 被缓冲
      handlers.message_chunk({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        chunk: ' World',
      });

      // 16ms 后 flush
      vi.advanceTimersByTime(16);

      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_1', ' World');
      expect(deps.chunkBufferRef.current.size).toBe(0);
    });

    it('should ignore chunk without conversation_id', () => {
      handlers.message_chunk({
        message_id: 'msg_1',
        chunk: 'Test',
      });

      expect(deps.chunkBufferRef.current.size).toBe(0);
    });

    it('should reject object chunks instead of coercing them to object Object', () => {
      handlers.message_chunk({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        chunk: [{ type: 'text', text: 'invalid' }],
      });

      expect(store.appendStreamingContent).not.toHaveBeenCalled();
      expect(deps.chunkBufferRef.current.size).toBe(0);
    });
  });

  // ========================================
  // 4. message_progress
  // ========================================

  describe('message_progress', () => {
    it('should update task progress', () => {
      handlers.message_progress({ task_id: 'task_1', progress: 50 });
      expect(store.updateTaskProgress).toHaveBeenCalledWith('task_1', 50);
    });

    it('should ignore without task_id', () => {
      handlers.message_progress({ progress: 50 });
      expect(store.updateTaskProgress).not.toHaveBeenCalled();
    });
  });

  // ========================================
  // 5. message_done
  // ========================================

  describe('stream_end', () => {
    it('does not mark message completed before message_done', () => {
      handlers.stream_end({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
      });

      expect(store.setStatus).not.toHaveBeenCalledWith('msg_1', 'completed');
      expect(store.completeStreaming).not.toHaveBeenCalledWith('conv_1');
    });
  });

  describe('message_done', () => {
    it.each(['completed', 'partial', 'failed', 'pending_confirmation', 'not_started', 'accepted', 'unknown'])(
      'finishes the chat stream without claiming tool success (%s)', async (status) => {
        const { toast } = await import('react-hot-toast');
        const { tabSync } = await import('../../utils/tabSync');
        handlers.message_done({
          task_id: 'task_1', conversation_id: 'conv_1',
          message: { id: 'msg_1', role: 'assistant', status: 'completed', generation_params: { type: 'chat' },
            content: [{ type: 'tool_step', status }, { type: 'text', text: '本轮结束。' }] },
        });
        expect(toast.success).not.toHaveBeenCalled();
        expect(store.completeStreaming).toHaveBeenCalledWith('conv_1');
        expect(store.setIsSending).toHaveBeenCalledWith(false);
        expect(tabSync.broadcast).toHaveBeenCalledWith('message_completed', {
          conversationId: 'conv_1', messageId: 'msg_1',
        });
      },
    );

    it.each([
      ['image', 'chat_image'], ['video', 'agent_video'], ['image', undefined], ['video', undefined],
      ['image_ecom', undefined], ['audio', undefined],
    ])('notifies once for a delivered %s (%s)', async (type, origin) => {
      const { toast } = await import('react-hot-toast');
      const message = { id: 'media', role: 'assistant', status: 'completed',
        generation_params: { type, origin },
        content: [{ type: type === 'image_ecom' ? 'image' : type, url: 'https://example.com/result' }] };
      const event = { task_id: 'task_1', conversation_id: 'conv_1', payload: { message } };
      handlers.message_done(event);
      vi.mocked(store.getMessage).mockReturnValue(message as Message);
      handlers.message_done(event);
      expect(toast.success).toHaveBeenCalledTimes(1);
      expect(toast.success).toHaveBeenCalledWith('生成完成');
    });

    it('keeps ordinary replies and displayed historical images silent', async () => {
      const { toast } = await import('react-hot-toast');
      for (const content of [[{ type: 'text', text: '答复' }], [{ type: 'image', url: 'old' }]]) {
        handlers.message_done({ message: { id: 'msg_1', role: 'assistant', status: 'completed', content } });
      }
      expect(toast.success).not.toHaveBeenCalled();
    });

    it('does not announce missing, queued or partially delivered media', async () => {
      const { toast } = await import('react-hot-toast');
      handlers.message_done({ message_id: 'msg_1' });
      handlers.message_done({ message: { id: 'media', status: 'pending', generation_params: { type: 'video' },
        content: [{ type: 'video', url: 'preview' }] } });
      for (const content of [[], [{ type: 'image', url: null }], [{ type: 'image', url: 'one' }],
        [{ type: 'image', url: 'one' }, { type: 'image', failed: true, url: null }]]) {
        handlers.message_done({ task_id: 'task_1', conversation_id: 'conv_1',
          message: { id: 'media', status: 'completed', generation_params: { type: 'image', num_images: 2 }, content } });
      }
      expect(toast.success).not.toHaveBeenCalled();
    });

    it('keeps the failure notification for an actual failed message', async () => {
      const { toast } = await import('react-hot-toast');
      handlers.message_done({ task_id: 'task_1', conversation_id: 'conv_1',
        message: { id: 'msg_1', role: 'assistant', status: 'failed', content: [] } });
      expect(toast.error).toHaveBeenCalledWith('生成失败');
      expect(toast.success).not.toHaveBeenCalled();
    });

    it('should complete task with message data', () => {
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(null);

      handlers.message_done({
        task_id: 'task_1',
        conversation_id: 'conv_1',
        message: {
          id: 'msg_1',
          role: 'assistant',
          content: [{ type: 'text', text: 'Done' }],
          created_at: new Date().toISOString(),
        },
      });

      expect(store.updateMessage).toHaveBeenCalledWith(
        'msg_1',
        expect.objectContaining({ status: 'completed' })
      );
      expect(store.addMessage).toHaveBeenCalledWith('conv_1', expect.objectContaining({ id: 'msg_1' }));
      expect(store.completeTask).toHaveBeenCalledWith('task_1');
      expect(store.completeStreaming).toHaveBeenCalledWith('conv_1');
      expect(store.markConversationCompleted).toHaveBeenCalledWith('conv_1');
      expect(store.setIsSending).toHaveBeenCalledWith(false);
    });

    it('completes an empty assistant reply without a second completion toast', async () => {
      const { toast } = await import('react-hot-toast');
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(null);

      handlers.message_done({
        task_id: 'task_1',
        conversation_id: 'conv_1',
        message: { id: 'msg_1', role: 'assistant', status: 'completed', content: [] },
      });

      expect(store.completeTask).toHaveBeenCalledWith('task_1');
      expect(toast.success).not.toHaveBeenCalled();
    });

    it('should still updateMessage when already completed (DB data覆盖)', () => {
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue({
        id: 'msg_1',
        status: 'completed',
      });

      handlers.message_done({
        task_id: 'task_1',
        conversation_id: 'conv_1',
        message: {
          id: 'msg_1',
          role: 'assistant',
          content: [],
          created_at: new Date().toISOString(),
        },
      });

      // 即使已 completed，仍用 DB 返回的完整数据覆盖（含 credits_cost 等）
      expect(store.updateMessage).toHaveBeenCalledWith('msg_1', expect.objectContaining({
        id: 'msg_1',
        status: 'completed',
      }));
    });

    it('should trigger onComplete callback', () => {
      const onComplete = vi.fn();
      deps.operationContextRef.current.set('task_1', {
        type: 'chat',
        operation: 'send',
        conversationId: 'conv_1',
        onComplete,
      });

      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(null);

      handlers.message_done({
        task_id: 'task_1',
        conversation_id: 'conv_1',
        message: {
          id: 'msg_1',
          role: 'assistant',
          content: [],
          created_at: new Date().toISOString(),
        },
      });

      expect(onComplete).toHaveBeenCalledWith(expect.objectContaining({ id: 'msg_1' }));
      // context should be cleaned up
      expect(deps.operationContextRef.current.has('task_1')).toBe(false);
    });

    it('should flush chunk buffer before completing', () => {
      // Pre-fill buffer
      deps.chunkBufferRef.current.set('msg_1', { chunk: 'buffered', conversationId: 'conv_1' });

      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(null);

      handlers.message_done({
        task_id: 'task_1',
        conversation_id: 'conv_1',
        message: {
          id: 'msg_1',
          role: 'assistant',
          content: [],
          created_at: new Date().toISOString(),
        },
      });

      // Buffer should have been flushed
      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_1', 'buffered');
      expect(deps.chunkBufferRef.current.size).toBe(0);
    });

    it('should handle message_done with only message_id (no task)', () => {
      handlers.message_done({
        message_id: 'msg_1',
      });

      expect(store.setStatus).toHaveBeenCalledWith('msg_1', 'completed');
    });

    it('should keep streaming state at stream_end until message_done', () => {
      handlers.stream_end({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
      });

      expect(store.setStatus).not.toHaveBeenCalledWith('msg_1', 'completed');
      expect(store.completeStreaming).not.toHaveBeenCalled();
    });

    it('projects an authoritative paused snapshot and clears streaming', () => {
      handlers.stream_end({
        task_id: 'task_1',
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        payload: {
          delivery_status: 'paused',
          message: {
            id: 'msg_1',
            conversation_id: 'conv_1',
            role: 'assistant',
            status: 'interrupted',
            content: [{ type: 'interrupt_marker', reason: 'user_pause' }],
            created_at: '2026-08-30T00:00:00.000Z',
          },
        },
      });

      expect(store.completeStreamingWithMessage).toHaveBeenCalledWith(
        'conv_1', expect.objectContaining({ id: 'msg_1', status: 'interrupted' }),
      );
    });

    it('should fallback to taskConversationMap for conversationId', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_mapped');

      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(null);

      handlers.message_done({
        task_id: 'task_1',
        // no conversation_id
        message: {
          id: 'msg_1',
          role: 'assistant',
          content: [],
          created_at: new Date().toISOString(),
        },
      });

      expect(store.completeStreaming).toHaveBeenCalledWith('conv_mapped');
    });

    it('should cleanup task subscription on done', () => {
      deps.subscribedTasksRef.current.add('task_1');
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      handlers.message_done({
        task_id: 'task_1',
        message_id: 'msg_1',
      });

      expect(deps.subscribedTasksRef.current.has('task_1')).toBe(false);
      expect(deps.taskConversationMapRef.current.has('task_1')).toBe(false);
      expect(deps.unsubscribeTask).toHaveBeenCalledWith('task_1');
    });
  });

  // ========================================
  // 6. message_error
  // ========================================

  describe('message_error', () => {
    it('shows provider input rejection as a failed task without reporting an image submission', () => {
      const reason = '模型供应商未通过本次输入的内容检查，本次未完成。请核实或更换输入后重试。';
      handlers.message_start({ message_id: 'msg_1', conversation_id: 'conv_1', task_id: 'task_1' });
      handlers.message_error({
        message_id: 'msg_1', conversation_id: 'conv_1', task_id: 'task_1',
        error: { code: 'MODEL_INPUT_REJECTED', message: reason },
      });
      expect(store.failTask).toHaveBeenCalledWith('task_1', reason);
      expect(store.completeStreaming).toHaveBeenCalledWith('conv_1');
      expect(store.setStatus).not.toHaveBeenCalledWith('msg_1', 'completed');
      expect(store.appendContentBlock).not.toHaveBeenCalled();
    });
    it('handles Skill preparation failure after start without projecting a completed answer', () => {
      handlers.message_start({ message_id: 'msg_1', conversation_id: 'conv_1', task_id: 'task_1' });
      handlers.message_error({
        message_id: 'msg_1', conversation_id: 'conv_1', task_id: 'task_1',
        error: { message: '固定 Skill 已停用', code: 'SKILL_ACCESS_DENIED' },
      });
      expect(store.setStatus).toHaveBeenCalledWith('msg_1', 'streaming');
      expect(store.failTask).toHaveBeenCalledWith('task_1', '固定 Skill 已停用');
      expect(store.completeStreaming).toHaveBeenCalledWith('conv_1');
      expect(store.setStatus).not.toHaveBeenCalledWith('msg_1', 'completed');
      expect(store.appendStreamingContent).not.toHaveBeenCalled();
      expect(store.appendContentBlock).not.toHaveBeenCalled();
    });

    it('should update message status to failed', () => {
      handlers.message_error({
        task_id: 'task_1',
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        error: { code: 'TEST', message: '测试错误' },
      });

      expect(store.updateMessage).toHaveBeenCalledWith('msg_1', expect.objectContaining({
        status: 'failed',
        is_error: true,
        content: [{ type: 'text', text: '测试错误' }],
      }));
      expect(store.failTask).toHaveBeenCalledWith('task_1', '测试错误');
      expect(store.completeStreaming).toHaveBeenCalledWith('conv_1');
      expect(store.setIsSending).toHaveBeenCalledWith(false);
    });

    it('should keep image errors as failed media content', () => {
      vi.mocked(store.getMessage).mockReturnValue({
        id: 'msg_1',
        conversation_id: 'conv_1',
        role: 'assistant',
        status: 'pending',
        created_at: new Date().toISOString(),
        generation_params: { type: 'image', num_images: 2 },
        content: [],
      });

      handlers.message_error({
        task_id: 'task_1',
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        error: { code: 'TIMEOUT', message: '图片生成超时' },
      });

      expect(store.updateMessage).toHaveBeenCalledWith('msg_1', expect.objectContaining({
        status: 'failed',
        is_error: false,
        content: [
          expect.objectContaining({ type: 'image', failed: true, error_code: 'TIMEOUT' }),
          expect.objectContaining({ type: 'image', failed: true, error_code: 'TIMEOUT' }),
        ],
      }));
    });

    it('should clear chunk buffer for failed message', () => {
      deps.chunkBufferRef.current.set('msg_1', { chunk: 'stale', conversationId: 'conv_1' });

      handlers.message_error({
        message_id: 'msg_1',
        task_id: 'task_1',
        error: { message: 'Error' },
      });

      expect(deps.chunkBufferRef.current.has('msg_1')).toBe(false);
    });

    it('should trigger onError callback', () => {
      const onError = vi.fn();
      deps.operationContextRef.current.set('task_1', {
        type: 'chat',
        operation: 'send',
        conversationId: 'conv_1',
        onError,
      });

      handlers.message_error({
        task_id: 'task_1',
        message_id: 'msg_1',
        error: { message: '测试' },
      });

      expect(onError).toHaveBeenCalledWith(expect.any(Error));
      expect(onError.mock.calls[0][0].message).toBe('测试');
      // context should be cleaned up
      expect(deps.operationContextRef.current.has('task_1')).toBe(false);
    });

    it('should use default error message when error is missing', () => {
      handlers.message_error({
        message_id: 'msg_1',
      });

      expect(store.updateMessage).toHaveBeenCalledWith('msg_1', expect.objectContaining({
        content: [{ type: 'text', text: '生成失败' }],
      }));
    });
  });

  // ========================================
  // 7. credits_changed
  // ========================================

  describe('credits_changed', () => {
    beforeEach(() => {
      mockSetUser.mockClear();
      mockAuthStore.user = { id: 'user_123', credits: 100 };
    });

    it('should update user credits', () => {
      handlers.credits_changed({ credits: 200 });

      expect(mockSetUser).toHaveBeenCalledWith(expect.objectContaining({ credits: 200 }));
    });

    it('should ignore if no user', () => {
      mockAuthStore.user = null;

      handlers.credits_changed({ credits: 200 });

      expect(mockSetUser).not.toHaveBeenCalled();
    });

    it('should ignore if credits is undefined', () => {
      handlers.credits_changed({});

      expect(mockSetUser).not.toHaveBeenCalled();
    });
  });

  // ========================================
  // 8. subscribed
  // ========================================

  describe('subscribed', () => {
    it('should rebind the active message before restoring a running snapshot', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          message_id: 'msg_1',
          delivery_status: 'streaming',
          accumulated: '已恢复',
        },
      });

      expect(store.registerStreamingId).toHaveBeenCalledWith('conv_1', 'msg_1');
      expect(store.setStreamingContent).toHaveBeenCalledWith('conv_1', '已恢复');
    });

    it('should not bind a paused snapshot as an active stream', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');
      (store.getStreamingMessageId as ReturnType<typeof vi.fn>).mockReturnValue(null);

      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          message_id: 'msg_1',
          delivery_status: 'paused',
          accumulated: '暂停内容',
        },
      });

      expect(store.registerStreamingId).not.toHaveBeenCalled();
      expect(store.setStreamingContent).not.toHaveBeenCalled();
      expect(store.updateMessage).toHaveBeenCalledWith('msg_1', { status: 'interrupted' });
      expect(store.completeStreaming).toHaveBeenCalledWith('conv_1');
    });

    it('should start a blank projection for a pending resumed task without delivery progress', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');
      (store.getStreamingMessageId as ReturnType<typeof vi.fn>).mockReturnValue(null);
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue({ status: 'interrupted' });

      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          message_id: 'msg_1',
          delivery_status: 'pending',
          accumulated: '',
          accumulated_blocks: [],
        },
      });

      expect(store.beginResumedStreaming).toHaveBeenCalledWith('conv_1', 'msg_1');
      expect(store.registerStreamingId).not.toHaveBeenCalled();
      expect(store.setStreamingContent).not.toHaveBeenCalled();
    });

    it('should set streaming content from accumulated', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      handlers.subscribed({
        payload: { task_id: 'task_1', accumulated: 'Accumulated text' },
      });

      expect(store.setStreamingContent).toHaveBeenCalledWith('conv_1', 'Accumulated text');
    });

    it('should bind payload message_id before restoring replayed content', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          message_id: 'replayed_msg',
          accumulated: 'replayed text',
        },
      });

      expect(store.registerStreamingId).toHaveBeenCalledWith('conv_1', 'replayed_msg');
      expect(store.setStreamingContent).toHaveBeenCalledWith('conv_1', 'replayed text');
    });

    it('should ignore a running snapshot for a locally paused message', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');
      (store.getStreamingMessageId as ReturnType<typeof vi.fn>).mockReturnValue(null);
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue({ status: 'interrupted' });

      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          message_id: 'msg_1',
          delivery_status: 'streaming',
          accumulated: 'late snapshot',
        },
      });

      expect(store.registerStreamingId).not.toHaveBeenCalled();
      expect(store.setStreamingContent).not.toHaveBeenCalled();
    });

    it('should not set content if no task mapping', () => {
      handlers.subscribed({
        payload: { task_id: 'unknown', accumulated: 'Text' },
      });

      expect(store.setStreamingContent).not.toHaveBeenCalled();
    });

    it('should not set content if accumulated is empty', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      handlers.subscribed({
        payload: { task_id: 'task_1', accumulated: '' },
      });

      expect(store.setStreamingContent).not.toHaveBeenCalled();
    });

    it('should restore blocks with remaining text when accumulated_blocks present', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      const blocks = [
        { type: 'text', text: 'turn1' },
        { type: 'tool_step', tool_name: 'data_query', tool_call_id: 'call_1', status: 'completed' },
      ];
      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          accumulated: 'turn1final answer',
          accumulated_blocks: blocks,
        },
      });

      expect(store.restoreStreamingBlocks).toHaveBeenCalledWith(
        'conv_1', blocks, 'final answer',
      );
      expect(store.setStreamingContent).not.toHaveBeenCalled();
    });

    it('should fallback to setStreamingContent when blocks is empty array', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          accumulated: 'plain text',
          accumulated_blocks: [],
        },
      });

      expect(store.restoreStreamingBlocks).not.toHaveBeenCalled();
      expect(store.setStreamingContent).toHaveBeenCalledWith('conv_1', 'plain text');
    });

    it('should discard invalid restored blocks and keep valid accumulated text', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          accumulated: 'safe fallback',
          accumulated_blocks: [{ type: 'tool_result', tool_name: 'erp_agent', text: {} }],
        },
      });

      expect(store.restoreStreamingBlocks).not.toHaveBeenCalled();
      expect(store.setStreamingContent).toHaveBeenCalledWith('conv_1', 'safe fallback');
    });

    it('should handle blocks without accumulated text', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      const blocks = [
        { type: 'tool_step', tool_name: 'data_query', tool_call_id: 'call_1', status: 'running' },
      ];
      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          accumulated_blocks: blocks,
        },
      });

      expect(store.restoreStreamingBlocks).toHaveBeenCalledWith(
        'conv_1', blocks, '',
      );
    });

    it('should project replayed tool events after the snapshot', () => {
      deps.taskConversationMapRef.current.set('task_1', 'conv_1');

      handlers.subscribed({
        payload: {
          task_id: 'task_1',
          message_id: 'msg_1',
          stream_id: 'stream_1',
          execution_attempt: 1,
          snapshot_seq: 0,
          events: [{
            event_type: 'content_block_add',
            delivery_seq: 1,
            payload: {
              block: {
                type: 'tool_step',
                tool_name: 'erp_agent',
                tool_call_id: 'tool_replay',
                status: 'completed',
                output: 'replayed',
              },
            },
          }],
        },
      });

      expect(store.updateContentBlock).toHaveBeenCalledWith(
        'conv_1',
        'tool_replay',
        expect.objectContaining({ status: 'completed', output: 'replayed' }),
      );
    });
  });

  describe('content_block_add', () => {
    it('delivers Skill activation through the live protocol without private extra fields', () => {
      const block = { type: 'skill_step', step_id: 'manual-skill', status: 'completed',
        name: '订单摘要', revision: 'v2' };
      handlers.content_block_add({
        message_id: 'msg_1', conversation_id: 'conv_1',
        payload: { block: { ...block, body: 'private instructions', allowed_tool_names: ['internal'] } },
      });
      expect(store.appendContentBlock).toHaveBeenCalledWith('conv_1', block);
    });

    it('delivers the scheduled task completion form through the real protocol boundary', () => {
      handlers.content_block_add({
        message_id: 'msg_1', conversation_id: 'conv_1', payload: { block: scheduledTaskForm },
      });
      expect(store.appendContentBlock).toHaveBeenCalledWith('conv_1', scheduledTaskForm);
    });

    it('should append a validated content block', () => {
      const block = { type: 'file', url: '/a.txt', name: 'a.txt', mime_type: 'text/plain' };

      handlers.content_block_add({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        payload: { block },
      });

      expect(store.appendContentBlock).toHaveBeenCalledWith('conv_1', block);
    });

    it('should reject malformed content blocks before the store', () => {
      handlers.content_block_add({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        payload: { block: { type: 'tool_result', tool_name: 'erp_agent', text: {} } },
      });

      expect(store.appendContentBlock).not.toHaveBeenCalled();
      expect(store.replaceLastTextBlock).not.toHaveBeenCalled();
    });

    it('drains buffered deltas before closing the segment and ignores duplicate delivery', () => {
      const base = { conversation_id: 'conv_1', message_id: 'msg_1', task_id: 'task_1' };
      const seq = (delivery_seq: number) => ({ stream_id: 'stream', execution_attempt: 1, delivery_seq });
      handlers.message_chunk({ ...base, type: 'message_chunk', payload: { ...seq(1), chunk: '先' } });
      handlers.message_chunk({ ...base, type: 'message_chunk', payload: { ...seq(2), chunk: '查。' } });
      const complete = { ...base, type: 'content_block_add',
        payload: { ...seq(3), block: { type: 'text', text: '先查。' } } };
      handlers.content_block_add(complete);
      handlers.content_block_add(complete);
      expect(store.appendStreamingContent).toHaveBeenLastCalledWith('conv_1', '查。');
      expect(store.replaceLastTextBlock).toHaveBeenCalledTimes(1);
      expect(vi.mocked(store.appendStreamingContent).mock.invocationCallOrder[1])
        .toBeLessThan(vi.mocked(store.replaceLastTextBlock).mock.invocationCallOrder[0]);
    });

    it('should recover structured text before replacing the store block', () => {
      handlers.content_block_add({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        payload: { block: { type: 'text', text: { answer: 42 } } },
      });

      expect(store.replaceLastTextBlock).toHaveBeenCalledWith('conv_1', {
        type: 'text',
        text: '{\n  "answer": 42\n}',
      });
    });

    it('should project a terminal tool block even when running block was missed', () => {
      const block = {
        type: 'tool_step',
        tool_name: 'erp_agent',
        tool_call_id: 'tool_1',
        status: 'completed',
        output: 'query result',
      };
      handlers.content_block_add({
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        payload: { block },
      });

      expect(store.updateContentBlock).toHaveBeenCalledWith('conv_1', 'tool_1', block);
    });
  });

  // ========================================
  // 9. flushChunkBuffer
  // ========================================

  describe('flushChunkBuffer', () => {
    it('should flush all buffered chunks to store', () => {
      deps.chunkBufferRef.current.set('msg_1', { chunk: 'Hello', conversationId: 'conv_1' });
      deps.chunkBufferRef.current.set('msg_2', { chunk: 'World', conversationId: 'conv_2' });

      flushChunkBuffer(deps);

      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_1', 'Hello');
      expect(store.appendStreamingContent).toHaveBeenCalledWith('conv_2', 'World');
      expect(deps.chunkBufferRef.current.size).toBe(0);
    });

    it('should do nothing on empty buffer', () => {
      flushChunkBuffer(deps);
      expect(store.appendStreamingContent).not.toHaveBeenCalled();
    });

    it('should use appendContent fallback when no conversationId', () => {
      deps.chunkBufferRef.current.set('msg_1', { chunk: 'Test', conversationId: '' });

      flushChunkBuffer(deps);

      expect(store.appendContent).toHaveBeenCalledWith('msg_1', 'Test');
    });
  });

  // ========================================
  // 10. image_partial_update
  // ========================================

  describe('image_partial_update', () => {
    it('should update message content at specified image_index', () => {
      const existingMessage = {
        id: 'msg_1',
        content: [
          { type: 'image', url: null },
          { type: 'image', url: null },
        ],
      };
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(existingMessage);

      const contentPart = { type: 'image', url: 'https://oss/img0.png', width: 1024, height: 1024 };

      handlers.image_partial_update({
        message_id: 'msg_1',
        payload: {
          image_index: 0,
          content_part: contentPart,
          completed_count: 1,
          total_count: 2,
        },
      });

      expect(store.updateMessage).toHaveBeenCalledWith('msg_1', {
        content: expect.arrayContaining([contentPart]),
      });
      // 第二个 slot 仍为原始值
      const updateCall = (store.updateMessage as ReturnType<typeof vi.fn>).mock.calls[0];
      expect(updateCall[1].content[1]).toEqual({ type: 'image', url: null });
    });

    it('should handle error in partial update (failed image)', () => {
      const existingMessage = {
        id: 'msg_1',
        content: [
          { type: 'image', url: 'https://oss/img0.png' },
          { type: 'image', url: null },
        ],
      };
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(existingMessage);

      handlers.image_partial_update({
        message_id: 'msg_1',
        payload: {
          image_index: 1,
          content_part: null,
          completed_count: 2,
          total_count: 2,
          error: '模型超时',
          error_code: 'MODEL_TIMEOUT',
        },
      });

      const updateCall = (store.updateMessage as ReturnType<typeof vi.fn>).mock.calls[0];
      const content = updateCall[1].content;
      expect(content[0].url).toBe('https://oss/img0.png');
      expect(content[1].failed).toBe(true);
      expect(content[1].error).toBe('模型超时');
      expect(content[1].error_code).toBe('MODEL_TIMEOUT');
    });

    it('should expand content array if image_index exceeds length', () => {
      const existingMessage = {
        id: 'msg_1',
        content: [],
      };
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(existingMessage);

      const contentPart = { type: 'image', url: 'https://oss/img2.png' };

      handlers.image_partial_update({
        message_id: 'msg_1',
        payload: {
          image_index: 2,
          content_part: contentPart,
          completed_count: 1,
          total_count: 4,
        },
      });

      const updateCall = (store.updateMessage as ReturnType<typeof vi.fn>).mock.calls[0];
      const content = updateCall[1].content;
      expect(content.length).toBeGreaterThanOrEqual(3);
      expect(content[2]).toEqual(contentPart);
    });

    it('should ignore if message not found', () => {
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(null);

      handlers.image_partial_update({
        message_id: 'nonexistent',
        payload: {
          image_index: 0,
          content_part: { type: 'image', url: 'https://oss/img.png' },
          completed_count: 1,
          total_count: 1,
        },
      });

      expect(store.updateMessage).not.toHaveBeenCalled();
    });

    it('should ignore if message_id is missing', () => {
      handlers.image_partial_update({
        payload: { image_index: 0 },
      });

      expect(store.getMessage).not.toHaveBeenCalled();
      expect(store.updateMessage).not.toHaveBeenCalled();
    });

    it('should ignore if image_index is undefined', () => {
      handlers.image_partial_update({
        message_id: 'msg_1',
        payload: {},
      });

      expect(store.getMessage).not.toHaveBeenCalled();
    });

    it('should reject malformed partial image blocks', () => {
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue({
        id: 'msg_1',
        content: [{ type: 'image', url: null }],
      });

      handlers.image_partial_update({
        message_id: 'msg_1',
        payload: {
          image_index: 0,
          content_part: { type: 'image', url: { invalid: true } },
        },
      });

      expect(store.updateMessage).not.toHaveBeenCalled();
    });

    it('should dispatch workspace:changed when content_part has workspace_path (L3)', () => {
      const existingMessage = { id: 'msg_1', content: [{ type: 'image', url: null }] };
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(existingMessage);

      const wsHandler = vi.fn();
      window.addEventListener('workspace:changed', wsHandler);

      handlers.image_partial_update({
        message_id: 'msg_1',
        payload: {
          image_index: 0,
          content_part: {
            type: 'image',
            url: 'https://oss/workspace/.../IMG_xxx.png',
            workspace_path: '下载/AI图片/IMG_xxx.png',
            width: 1024, height: 1024,
          },
          completed_count: 1,
          total_count: 1,
        },
      });

      expect(wsHandler).toHaveBeenCalledTimes(1);
      window.removeEventListener('workspace:changed', wsHandler);
    });

    it('should NOT dispatch workspace:changed when content_part has no workspace_path (legacy)', () => {
      const existingMessage = { id: 'msg_1', content: [{ type: 'image', url: null }] };
      (store.getMessage as ReturnType<typeof vi.fn>).mockReturnValue(existingMessage);

      const wsHandler = vi.fn();
      window.addEventListener('workspace:changed', wsHandler);

      handlers.image_partial_update({
        message_id: 'msg_1',
        payload: {
          image_index: 0,
          content_part: { type: 'image', url: 'https://oss/img.png', width: 1024, height: 1024 },
          completed_count: 1,
          total_count: 1,
        },
      });

      expect(wsHandler).not.toHaveBeenCalled();
      window.removeEventListener('workspace:changed', wsHandler);
    });
  });

  // ========================================
  // 11. thinking_chunk handler
  // ========================================

  describe('thinking_chunk', () => {
    it('should call appendStreamingThinking with conversation_id and chunk', () => {
      (store as any).appendStreamingThinking = vi.fn();

      handlers.thinking_chunk({
        conversation_id: 'conv_1',
        chunk: '让我思考一下',
      });

      expect((store as any).appendStreamingThinking).toHaveBeenCalledWith(
        'conv_1',
        '让我思考一下',
      );
    });

    it('should handle chunk from payload.chunk fallback', () => {
      (store as any).appendStreamingThinking = vi.fn();

      handlers.thinking_chunk({
        conversation_id: 'conv_1',
        payload: { chunk: '思考内容' },
      });

      expect((store as any).appendStreamingThinking).toHaveBeenCalledWith(
        'conv_1',
        '思考内容',
      );
    });

    it('should ignore when conversation_id is missing', () => {
      (store as any).appendStreamingThinking = vi.fn();

      handlers.thinking_chunk({
        chunk: '无效',
      });

      expect((store as any).appendStreamingThinking).not.toHaveBeenCalled();
    });

    it('should ignore when chunk is empty', () => {
      (store as any).appendStreamingThinking = vi.fn();

      handlers.thinking_chunk({
        conversation_id: 'conv_1',
      });

      expect((store as any).appendStreamingThinking).not.toHaveBeenCalled();
    });
  });

  // ========================================
  // 12. conversation_updated
  // ========================================

  describe('conversation_updated', () => {
    it('should dispatch CustomEvent and markForceRefresh', () => {
      const dispatchSpy = vi.spyOn(window, 'dispatchEvent');

      handlers.conversation_updated({
        type: 'conversation_updated',
        conversation_id: 'conv_wecom_1',
        payload: {},
        timestamp: Date.now(),
      });

      // CustomEvent dispatched
      expect(dispatchSpy).toHaveBeenCalledTimes(1);
      const event = dispatchSpy.mock.calls[0][0] as CustomEvent;
      expect(event.type).toBe('conversation-list-refresh');
      expect(event.detail).toEqual({ conversationId: 'conv_wecom_1' });

      // markForceRefresh called
      expect((store as any).markForceRefresh).toHaveBeenCalledWith('conv_wecom_1');

      dispatchSpy.mockRestore();
    });

    it('should ignore when conversation_id is missing', () => {
      const dispatchSpy = vi.spyOn(window, 'dispatchEvent');

      handlers.conversation_updated({
        type: 'conversation_updated',
        payload: {},
        timestamp: Date.now(),
      });

      expect(dispatchSpy).not.toHaveBeenCalled();
      expect((store as any).markForceRefresh).not.toHaveBeenCalled();

      dispatchSpy.mockRestore();
    });
  });

  // ========================================
  // 13. error handler
  // ========================================

  describe('error', () => {
    it('should not throw on error event', () => {
      expect(() => {
        handlers.error({ message: 'WebSocket error' });
      }).not.toThrow();
    });
  });

  // ========================================
  // 14. suggestions_ready handler
  // ========================================

  describe('suggestions_ready', () => {
    it('should call setSuggestions with correct data', () => {
      handlers.suggestions_ready({
        conversation_id: 'conv_1',
        payload: { suggestions: ['按店铺分析', '和前天对比'] },
      });

      expect(store.setSuggestions).toHaveBeenCalledWith('conv_1', ['按店铺分析', '和前天对比']);
    });

    it('should ignore when conversation_id is missing', () => {
      handlers.suggestions_ready({
        payload: { suggestions: ['建议'] },
      });

      expect(store.setSuggestions).not.toHaveBeenCalled();
    });

    it('should ignore when suggestions is empty', () => {
      handlers.suggestions_ready({
        conversation_id: 'conv_1',
        payload: { suggestions: [] },
      });

      expect(store.setSuggestions).not.toHaveBeenCalled();
    });

    it('should ignore when suggestions is missing', () => {
      handlers.suggestions_ready({
        conversation_id: 'conv_1',
        payload: {},
      });

      expect(store.setSuggestions).not.toHaveBeenCalled();
    });
  });
});

describe('scheduled task original chat result', () => {
  beforeEach(() => vi.clearAllMocks());
  it('refreshes the persisted result conversation and shows one keyed online hint', async () => {
    const { toast } = await import('react-hot-toast');
    const store = createMockStore();
    createWSMessageHandlers(createMockDeps(store)).scheduled_task_result({ type: 'scheduled_task_result', payload: {
      conversation_id: 'original', message_id: 'saved-message', task_name: '素材监测',
    }, timestamp: Date.now() });
    expect(store.markForceRefresh).toHaveBeenCalledWith('original');
    expect(toast.success).toHaveBeenCalledWith(expect.stringContaining('素材监测'), expect.objectContaining({ id: 'scheduled:saved-message' }));
  });
  it('does not present transient legacy data as a saved result', async () => {
    const { toast } = await import('react-hot-toast');
    const store = createMockStore();
    createWSMessageHandlers(createMockDeps(store)).scheduled_task_result({ type: 'scheduled_task_result', payload: { text: 'legacy' }, timestamp: Date.now() });
    expect(store.markForceRefresh).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
  });
});

describe('chat image retry delivery fencing', () => {
  beforeEach(() => vi.clearAllMocks());
  it('ignores late completion and failure from the previous attempt', () => {
    const store = createMockStore(); const deps = createMockDeps(store);
    store.getMessage = vi.fn().mockReturnValue({ id: 'slot', status: 'pending',
      generation_params: { origin: 'chat_image', task_id: 'retry' } });
    const handlers = createWSMessageHandlers(deps);
    handlers.message_done({ type: 'message_done', task_id: 'old', conversation_id: 'conv', message: {
      id: 'slot', conversation_id: 'conv', role: 'assistant', status: 'failed', content: [],
      generation_params: { origin: 'chat_image', task_id: 'old' },
    } });
    handlers.message_error({ type: 'message_error', task_id: 'old', message_id: 'slot', error: { message: 'late' } });
    handlers.image_partial_update({ type: 'image_partial_update', task_id: 'old', message_id: 'slot', payload: {
      image_index: 0, error: 'late image failure',
    } });
    expect(store.updateMessage).not.toHaveBeenCalled();
    expect(store.failTask).not.toHaveBeenCalled();
  });

  it('accepts the next attempt completing before HTTP acceptance reaches the tab', () => {
    const store = createMockStore(); const deps = createMockDeps(store);
    store.getMessage = vi.fn().mockReturnValue({ id: 'slot', status: 'failed',
      generation_params: { origin: 'chat_image', task_id: 'old' } });
    createWSMessageHandlers(deps).message_done({ type: 'message_done', task_id: 'retry', conversation_id: 'conv', message: {
      id: 'slot', conversation_id: 'conv', role: 'assistant', status: 'completed', content: [{ type: 'image', url: 'saved' }],
      generation_params: { origin: 'chat_image', task_id: 'retry', source_task_id: 'old' },
    } });
    expect(store.updateMessage).toHaveBeenCalledWith('slot', expect.objectContaining({ status: 'completed' }));
  });

  it('updates a failed slot when subscription restores the next pending attempt', () => {
    const store = createMockStore(); const deps = createMockDeps(store);
    store.getMessage = vi.fn().mockReturnValue({ id: 'slot', status: 'failed',
      generation_params: { origin: 'chat_image', task_id: 'old' } });
    createWSMessageHandlers(deps).message_pending({ type: 'message_pending', task_id: 'retry', payload: { message: {
      id: 'slot', conversation_id: 'conv', role: 'assistant', status: 'pending', content: [{ type: 'image', url: null }],
      generation_params: { origin: 'chat_image', task_id: 'retry', source_task_id: 'old' },
    } } });
    expect(store.updateMessage).toHaveBeenCalledWith('slot', expect.objectContaining({ status: 'pending' }));
    expect(store.addMessage).not.toHaveBeenCalled();
  });

  it('does not project a newer message under an obsolete task envelope', () => {
    const store = createMockStore(); const deps = createMockDeps(store);
    createWSMessageHandlers(deps).message_done({ type: 'message_done', task_id: 'old', conversation_id: 'conv', message: {
      id: 'slot', conversation_id: 'conv', role: 'assistant', status: 'completed', content: [],
      generation_params: { origin: 'chat_image', task_id: 'retry' },
    } });
    expect(store.updateMessage).not.toHaveBeenCalled();
  });
});


describe('actual paid supplier delivery vectors', () => {
  beforeEach(() => vi.clearAllMocks());
  it.each(realSupplier.cases)('publishes $label into its own slot without closing parent chat', sample => {
    const actual = create<MessageSlice & MessageSliceDeps>()((set, get, api) => ({
      optimisticMessages: new Map(), ...createMessageSlice(set, get, api),
    }));
    const store = createMockStore();
    store.getMessage = vi.fn(id => actual.getState().getMessage(id));
    store.addMessage = vi.fn((conversationId, message) => actual.getState().addMessage(conversationId, message));
    store.updateMessage = vi.fn((id, updates) => actual.getState().updateMessage(id, updates));
    const deps = createMockDeps(store);
    deps.chunkBufferRef.current.set('parent-stream', { chunk: '尚未结束的聊天正文', conversationId: 'parent-conversation' });
    const handlers = createWSMessageHandlers(deps);
    handlers.message_pending(sample.pending as unknown as WSIncomingMessage);
    const placeholder = vi.mocked(store.addMessage).mock.calls[0][1];
    expect(placeholder.content[0]).toMatchObject({ type: 'image', url: null });
    expect(placeholder.status).toBe('pending');
    handlers.message_done(sample.done as unknown as WSIncomingMessage);
    const [id, published] = vi.mocked(store.updateMessage).mock.calls.at(-1)!;
    expect(id).toBe(placeholder.id);
    expect(published).toMatchObject({ status: 'completed', content: [{
      type: 'image', url: sample.expected_url, width: sample.actual_width, height: sample.actual_height,
      asset_id: expect.any(String), quality_checks: { size_matches: true },
    }] });
    handlers.message_pending(sample.pending as unknown as WSIncomingMessage);
    const displayed = actual.getState().messages[placeholder.conversation_id];
    expect(displayed).toHaveLength(1);
    expect(displayed[0]).toMatchObject({ id: placeholder.id, status: 'completed' });
    expect(displayed[0].content).toEqual(published.content);
    expect(store.completeStreaming).not.toHaveBeenCalled();
    expect(store.markConversationCompleted).not.toHaveBeenCalled();
    expect(deps.chunkBufferRef.current.get('parent-stream')?.chunk).toBe('尚未结束的聊天正文');
  });
});
