/**
 * taskRestoration 多图恢复单元测试
 *
 * 测试 restoreMediaTask 恢复多图占位符时：
 * - generation_params 包含 num_images
 * - 无 num_images 的旧任务正常恢复（向后兼容）
 * - 超时任务不恢复
 * - 无 conversation_id 的任务不恢复
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { restoreMediaTask, reconcileChatTaskStates, subscribeRestoredTasks, type PendingTask } from '../taskRestoration';
import { IMAGE_TASK_TIMEOUT } from '../../config/task';

// ============================================================
// Mock 依赖
// ============================================================

const streamingMessages = new Map<string, string>();
const mockSetMessages = vi.fn();
const mockGetMessages = vi.fn();
const mockGetPublishedMessage = vi.fn();
vi.mock('../../services/message', () => ({
  getMessages: (...args: unknown[]) => mockGetMessages(...args),
  getMessage: (...args: unknown[]) => mockGetPublishedMessage(...args),
}));
const mockGetMessage = vi.fn();
const mockAddMessage = vi.fn();
const mockMarkForceRefresh = vi.fn();
const mockUpdateMessage = vi.fn();
const mockClearStreaming = vi.fn();
const mockImageDetails = vi.fn();
vi.mock('../../services/chatImage', () => ({ chatImageService: { details: (...args: unknown[]) => mockImageDetails(...args) } }));

vi.mock('../../stores/useMessageStore', () => ({
  normalizeMessage: (message: unknown) => message,
  useMessageStore: {
    getState: () => ({
      currentConversationId: 'conv-1',
      markConversationUnread: vi.fn(),
      streamingMessages,
      setMessagesForConversation: mockSetMessages,
      addMessage: mockAddMessage,
      getMessage: mockGetMessage,
      markForceRefresh: mockMarkForceRefresh,
      updateMessage: mockUpdateMessage,
      clearConversationStreaming: mockClearStreaming,
    }),
  },
}));

vi.mock('../../services/api', () => ({
  default: { get: vi.fn() },
}));

vi.mock('react-hot-toast', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock('../logger', () => ({
  logger: {
    info: vi.fn(),
    debug: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  },
}));

// ============================================================
// 辅助函数
// ============================================================

function createPendingImageTask(overrides: Partial<PendingTask> = {}): PendingTask {
  return {
    id: 'task-1',
    external_task_id: 'ext-task-1',
    conversation_id: 'conv-1',
    type: 'image',
    status: 'running',
    request_params: {
      model: 'nano-banana',
      aspect_ratio: '1:1',
    },
    credits_locked: 5,
    placeholder_message_id: 'msg-1',
    placeholder_created_at: new Date().toISOString(),
    started_at: new Date().toISOString(),
    last_polled_at: null,
    client_task_id: 'client-task-1',
    ...overrides,
  };
}

// ============================================================
// 测试
// ============================================================

describe('restoreMediaTask', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('should include num_images in generation_params when present', () => {
    const task = createPendingImageTask({
      request_params: {
        model: 'nano-banana',
        aspect_ratio: '1:1',
        num_images: '4',
      },
    });

    restoreMediaTask(task);

    expect(mockAddMessage).toHaveBeenCalledOnce();
    const addedMessage = mockAddMessage.mock.calls[0][1];
    expect(addedMessage.generation_params.num_images).toBe('4');
    expect(addedMessage.generation_params.type).toBe('image');
    expect(addedMessage.generation_params.model).toBe('nano-banana');
  });

  it('should not include num_images when absent (backward compatibility)', () => {
    const task = createPendingImageTask({
      request_params: {
        model: 'nano-banana',
        aspect_ratio: '1:1',
        // no num_images
      },
    });

    restoreMediaTask(task);

    expect(mockAddMessage).toHaveBeenCalledOnce();
    const addedMessage = mockAddMessage.mock.calls[0][1];
    expect(addedMessage.generation_params).toEqual({
      type: 'image',
      model: 'nano-banana',
    });
    expect(addedMessage.generation_params).not.toHaveProperty('num_images');
  });

  it('should include num_images=1 for single image task', () => {
    const task = createPendingImageTask({
      request_params: {
        model: 'nano-banana',
        num_images: '1',
      },
    });

    restoreMediaTask(task);

    const addedMessage = mockAddMessage.mock.calls[0][1];
    expect(addedMessage.generation_params.num_images).toBe('1');
  });

  it('should not restore timed-out tasks', () => {
    const task = createPendingImageTask({
      started_at: new Date(Date.now() - IMAGE_TASK_TIMEOUT - 1000).toISOString(),
    });

    restoreMediaTask(task);

    expect(mockAddMessage).not.toHaveBeenCalled();
    expect(mockMarkForceRefresh).not.toHaveBeenCalled();
  });

  it.each([600, 804, 899, 900])('restores an image still pending after %i seconds', (elapsed) => {
    const now = Date.now();
    const clock = vi.spyOn(Date, 'now').mockReturnValue(now);
    try {
      expect(IMAGE_TASK_TIMEOUT).toBe(15 * 60 * 1000);
      restoreMediaTask(createPendingImageTask({
        started_at: new Date(now - elapsed * 1000).toISOString(),
      }));
      expect(mockMarkForceRefresh).toHaveBeenCalledWith('conv-1');
      expect(mockAddMessage).toHaveBeenCalledWith('conv-1', expect.objectContaining({ status: 'pending' }));
    } finally {
      clock.mockRestore();
    }
  });

  it('does not restore an image after fifteen minutes', () => {
    restoreMediaTask(createPendingImageTask({
      started_at: new Date(Date.now() - 901 * 1000).toISOString(),
    }));
    expect(mockAddMessage).not.toHaveBeenCalled();
    expect(mockMarkForceRefresh).not.toHaveBeenCalled();
  });

  it('still restores a twenty-minute video', () => {
    restoreMediaTask(createPendingImageTask({
      type: 'video',
      started_at: new Date(Date.now() - 20 * 60 * 1000).toISOString(),
    }));
    expect(mockAddMessage).toHaveBeenCalledOnce();
  });

  it('should not restore tasks without conversation_id', () => {
    const task = createPendingImageTask({
      conversation_id: '',
    });

    restoreMediaTask(task);

    expect(mockAddMessage).not.toHaveBeenCalled();
  });

  it('should mark force refresh for valid tasks', () => {
    const task = createPendingImageTask();

    restoreMediaTask(task);

    expect(mockMarkForceRefresh).toHaveBeenCalledWith('conv-1');
  });

  it('should use placeholder_message_id as message id', () => {
    const task = createPendingImageTask({
      placeholder_message_id: 'placeholder-msg-42',
    });

    restoreMediaTask(task);

    const addedMessage = mockAddMessage.mock.calls[0][1];
    expect(addedMessage.id).toBe('placeholder-msg-42');
  });

  it('should set pending status and loading text for image', () => {
    const task = createPendingImageTask();

    restoreMediaTask(task);

    const addedMessage = mockAddMessage.mock.calls[0][1];
    expect(addedMessage.status).toBe('pending');
    expect(addedMessage.content[0].text).toBe('图片生成中');
  });

  it('should restore video task with correct loading text', () => {
    const task = createPendingImageTask({
      type: 'video',
    });

    restoreMediaTask(task);

    const addedMessage = mockAddMessage.mock.calls[0][1];
    expect(addedMessage.content[0].text).toBe('视频生成中');
  });
  it('restores and subscribes to the same video placeholder before a provider ID exists', () => {
    const task = createPendingImageTask({
      type: 'video', external_task_id: '', client_task_id: null,
      request_params: {
        _agent_video_request_v1: { model: 'kling-2.6/text-to-video', aspect_ratio: 'landscape', duration_seconds: 10 },
        _agent_video_lifecycle_v1: { phase: 'queued' },
      },
    });
    restoreMediaTask(task);
    expect(mockAddMessage).toHaveBeenCalledWith(task.conversation_id, expect.objectContaining({
      id: task.placeholder_message_id, status: 'pending',
      generation_params: expect.objectContaining({ origin: 'agent_video', task_id: task.id, aspect_ratio: 'landscape' }),
    }));

    const subscribe = vi.fn();
    subscribeRestoredTasks({ chatTasks: [], mediaTasks: [task] }, subscribe);
    expect(subscribe).toHaveBeenCalledWith(task.id, task.conversation_id);
  });

});

describe('chat image recovery', () => {
  it.each(['detail_project','skill_trial'])('keeps %s image tasks out of chat recovery', async (destination) => {
    vi.clearAllMocks();
    const task=createPendingImageTask({status:'completed',request_params:{_media_request_v1:{model:'actual',origin:{destination}}}});
    restoreMediaTask(task);
    await reconcileChatTaskStates([task]);
    expect(mockAddMessage).not.toHaveBeenCalled();
    expect(mockImageDetails).not.toHaveBeenCalled();
    expect(mockMarkForceRefresh).not.toHaveBeenCalled();
  });

  it('restores an old queued child without the native media timeout', () => {
    vi.clearAllMocks();
    restoreMediaTask(createPendingImageTask({ started_at: '2020-01-01T00:00:00Z',
      request_params: { _media_request_v1: { model: 'actual', origin: {} }, _media_lifecycle_v1: { phase: 'queued' } },
    }));
    expect(mockAddMessage).toHaveBeenCalledWith('conv-1', expect.objectContaining({
      generation_params: expect.objectContaining({ origin: 'chat_image', task_id: 'task-1' }),
    }));
  });

  it('merges a terminal child while preserving an active parent stream', async () => {
    vi.clearAllMocks();
    mockImageDetails.mockResolvedValue({ message_id: 'image-msg', status: 'completed', result: [{ type: 'image', url: 'saved' }],
      input: { model: 'actual' }, submission_state: 'published' });
    const child = createPendingImageTask({ status: 'completed', request_params: { _media_request_v1: { model: 'actual', origin: {} } } });
    const parent = createPendingImageTask({ id: 'parent', type: 'chat', status: 'running' });
    await reconcileChatTaskStates([child, parent]);
    expect(mockImageDetails).toHaveBeenCalledWith('task-1');
    expect(mockUpdateMessage).toHaveBeenCalledWith('image-msg', expect.objectContaining({ status: 'completed' }));
    expect(mockClearStreaming).not.toHaveBeenCalled();
  });
});


describe('chat reconciliation ownership', () => {
  beforeEach(() => { vi.clearAllMocks(); streamingMessages.clear(); });
  const terminal = () => createPendingImageTask({ type: 'chat', status: 'completed', placeholder_message_id: 'old-reply' });
  it('does not clear a new send when only the previous query task is terminal', async () => {
    streamingMessages.set('conv-1', 'new-reply');
    await reconcileChatTaskStates([terminal()]);
    expect(mockClearStreaming).not.toHaveBeenCalled();
    expect(mockGetMessages).not.toHaveBeenCalled();
  });
  it('does not apply a history response after another send starts', async () => {
    streamingMessages.set('conv-1', 'old-reply');
    let resolve!: (value: { messages: unknown[] }) => void;
    mockGetMessages.mockReturnValue(new Promise(r => { resolve = r; }));
    const pending = reconcileChatTaskStates([terminal()]);
    await vi.waitFor(() => expect(mockGetMessages).toHaveBeenCalled());
    streamingMessages.set('conv-1', 'new-reply');
    resolve({ messages: [] });
    await pending;
    expect(mockClearStreaming).not.toHaveBeenCalled();
    expect(mockSetMessages).not.toHaveBeenCalled();
  });
  it('reconciles the terminal task that owns the current stream', async () => {
    streamingMessages.set('conv-1', 'old-reply');
    mockGetMessages.mockResolvedValue({ messages: [] });
    await reconcileChatTaskStates([terminal()]);
    expect(mockClearStreaming).toHaveBeenCalledWith('conv-1');
    expect(mockSetMessages).toHaveBeenCalledWith('conv-1', [], false);
  });
});

describe('retry slot restoration', () => {
  beforeEach(() => { vi.clearAllMocks(); mockGetMessage.mockReturnValue(undefined); });
  it.each([true, false])('keeps the original slot time when reconciling a completed retry (cached=%s)', async cached => {
    const originalTime = '2020-01-01T00:00:00Z';
    mockGetMessage.mockReturnValue(cached ? { id: 'slot', status: 'pending', created_at: originalTime,
      generation_params: { origin: 'chat_image', task_id: 'retry' } } : undefined);
    mockImageDetails.mockResolvedValue({ message_id: 'slot', status: 'completed', current_attempt: true,
      result: [{ type: 'image', url: 'saved' }], input: { model: 'actual' }, submission_state: 'published' });
    await reconcileChatTaskStates([createPendingImageTask({ id: 'retry', status: 'completed',
      created_at: '2026-10-13T00:00:00Z', placeholder_created_at: cached ? null : originalTime,
      request_params: { _media_request_v1: { model: 'actual', origin: {} } } })]);
    expect(mockUpdateMessage).toHaveBeenCalledWith('slot', expect.objectContaining({ created_at: originalTime }));
    expect(mockAddMessage).toHaveBeenCalledWith('conv-1', expect.objectContaining({ created_at: originalTime }));
  });
  it('restores a later retry over an old failed slot without adding another message', () => {
    mockGetMessage.mockReturnValue({ id: 'slot', status: 'failed', created_at: '2020-01-01T00:00:00Z', context_revision: 1,
      generation_params: { origin: 'chat_image', task_id: 'old' } });
    restoreMediaTask(createPendingImageTask({ id: 'retry', placeholder_message_id: 'slot', placeholder_created_at: null, message_context_revision: 2,
      request_params: { _media_request_v1: { model: 'actual', origin: {}, source_task_id: 'old' } } }));
    expect(mockUpdateMessage).toHaveBeenCalledWith('slot', expect.objectContaining({
      status: 'pending', created_at: '2020-01-01T00:00:00Z', generation_params: expect.objectContaining({ task_id: 'retry' }),
    }));
    expect(mockAddMessage).not.toHaveBeenCalled();
  });

  it('ignores an old terminal task after the slot has moved to its retry', async () => {
    mockGetMessage.mockReturnValue({ id: 'slot', status: 'pending', context_revision: 2,
      generation_params: { origin: 'chat_image', task_id: 'retry' } });
    mockImageDetails.mockResolvedValue({ message_id: 'slot', status: 'failed', current_attempt: false,
      context_revision: 2, result: [{ type: 'image', url: null, failed: true }], input: { model: 'actual' }, submission_state: 'published' });
    await reconcileChatTaskStates([createPendingImageTask({ id: 'old', status: 'failed',
      request_params: { _media_request_v1: { model: 'actual', origin: {} } } })]);
    expect(mockUpdateMessage).not.toHaveBeenCalled();
    expect(mockAddMessage).not.toHaveBeenCalled();
  });

  it('accepts a newer settled attempt even if several retries were missed', async () => {
    mockGetMessage.mockReturnValue({ id: 'slot', status: 'failed', context_revision: 1,
      generation_params: { origin: 'chat_image', task_id: 'old' } });
    mockImageDetails.mockResolvedValue({ message_id: 'slot', status: 'completed', current_attempt: true,
      context_revision: 5, result: [{ type: 'image', url: 'saved' }], input: { model: 'actual', source_task_id: 'intermediate' }, submission_state: 'published' });
    await reconcileChatTaskStates([createPendingImageTask({ id: 'latest', status: 'completed',
      request_params: { _media_request_v1: { model: 'actual', origin: {}, source_task_id: 'intermediate' } } })]);
    expect(mockUpdateMessage).toHaveBeenCalledWith('slot', expect.objectContaining({ status: 'completed', context_revision: 5 }));
  });

  it('does not turn a settled result back into pending during an overlapping refresh', () => {
    mockGetMessage.mockReturnValue({ id: 'slot', status: 'completed', context_revision: 3,
      generation_params: { origin: 'chat_image', task_id: 'retry' } });
    restoreMediaTask(createPendingImageTask({ id: 'retry', placeholder_message_id: 'slot',
      request_params: { _media_request_v1: { model: 'actual', origin: {}, source_task_id: 'old' } } }));
    expect(mockUpdateMessage).not.toHaveBeenCalled();
    expect(mockAddMessage).not.toHaveBeenCalled();
  });
});


describe('settled child reconciliation receipts', () => {
  it('does not read the same saved image twice and retries when its cache is removed', async () => {
    vi.clearAllMocks();
    let cached: unknown;
    mockGetMessage.mockImplementation(() => cached);
    mockAddMessage.mockImplementation((_cid, message) => { cached = message; });
    mockImageDetails.mockResolvedValue({ message_id: 'receipt-image', status: 'completed',
      result: [{ type: 'image', url: 'saved' }], input: { model: 'actual' }, submission_state: 'published' });
    const child = createPendingImageTask({ id: 'receipt-child', status: 'completed',
      request_params: { _media_request_v1: { model: 'actual', origin: {} } } });
    try {
      await reconcileChatTaskStates([child]);
      await reconcileChatTaskStates([child]);
      expect(mockImageDetails).toHaveBeenCalledTimes(1);
      cached = undefined;
      await reconcileChatTaskStates([child]);
      expect(mockImageDetails).toHaveBeenCalledTimes(2);
    } finally {
      mockGetMessage.mockReset(); mockAddMessage.mockReset();
    }
  });
});


it.each(['completed', 'failed'] as const)('reconciles a %s video card while chat is still streaming', async status => {
  vi.clearAllMocks();
  const task = createPendingImageTask({
    type: 'video', status, id: 'video-child', conversation_id: 'active-chat',
    assistant_message_id: 'video-card', placeholder_message_id: 'video-card',
    request_params: { _agent_video_request_v1: { model: 'kling', aspect_ratio: 'landscape', duration_seconds: 10 } },
  });
  const pending = { id: 'video-card', status: 'pending', context_revision: 1,
    generation_params: { origin: 'agent_video', type: 'video', task_id: task.id } };
  const complete = { ...pending, conversation_id: task.conversation_id, status, context_revision: 2 };
  mockGetMessage.mockReturnValue(pending);
  mockGetPublishedMessage.mockResolvedValue(complete);
  await reconcileChatTaskStates([task, { ...task, id: 'active', type: 'chat', status: 'running' }]);
  expect(mockGetPublishedMessage).toHaveBeenCalledWith('active-chat', 'video-card');
  expect(mockUpdateMessage).toHaveBeenCalledWith('video-card', complete);
  expect(mockSetMessages).not.toHaveBeenCalled();
  expect(mockClearStreaming).not.toHaveBeenCalled();
});
