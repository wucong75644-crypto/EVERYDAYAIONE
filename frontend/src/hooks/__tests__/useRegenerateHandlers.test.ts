/**
 * useRegenerateHandlers Hook 单元测试
 *
 * 测试重新生成/重试的逻辑判断
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useRegenerateHandlers } from '../useRegenerateHandlers';
import type { Message, ContentPart } from '../../stores/useMessageStore';
import { toast } from 'react-hot-toast';

// ============================================================
// Mocks
// ============================================================

// Mock sendMessage
const mockSendMessage = vi.fn();
const mockImageReplay = vi.fn();
const mockDetails = vi.fn();
beforeEach(() => {
  mockDetails.mockImplementation(async (id: string) => ({
    can_replay: true, current_attempt: true, task_id: id, message_id: id === 'old' ? 'slot' : 'msg-1',
  }));
});
vi.mock('../../services/chatImage', () => ({ chatImageService: { details: (...args: unknown[]) => mockDetails(...args), replay: (...args: unknown[]) => mockImageReplay(...args) } }));
vi.mock('../../services/messageSender', async () => {
  const actual = await vi.importActual('../../services/messageSender');
  return {
    ...actual,
    sendMessage: (...args: unknown[]) => mockSendMessage(...args),
  };
});

// Mock useWebSocketContext
const mockSubscribeTaskWithMapping = vi.fn();
vi.mock('../../contexts/WebSocketContext', () => ({
  useWebSocketContext: () => ({
    subscribeTaskWithMapping: mockSubscribeTaskWithMapping,
  }),
}));

// Mock toast
vi.mock('react-hot-toast', () => ({
  toast: {
    error: vi.fn(),
  },
}));

// ============================================================
// 辅助函数
// ============================================================

function toContent(text: string): ContentPart[] {
  return [{ type: 'text', text }];
}

function createTestMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: 'msg-1',
    conversation_id: 'conv-1',
    role: 'assistant',
    content: toContent('test response'),
    status: 'completed',
    created_at: new Date().toISOString(),
    ...overrides,
  };
}

function createUserMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: 'user-msg-1',
    conversation_id: 'conv-1',
    role: 'user',
    content: toContent('user question'),
    status: 'completed',
    created_at: new Date().toISOString(),
    ...overrides,
  };
}

// ============================================================
// 测试
// ============================================================

describe('useRegenerateHandlers', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    mockSendMessage.mockResolvedValue('task-123');
  });

  it('uses server snapshot and a separate child for chat images, ignoring a later user message', async () => {
    const setMessages = vi.fn();
    mockImageReplay.mockResolvedValue({ task_id: 'new-child', message_id: 'new-image', submission_state: 'queued' });
    const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages }));
    const target = createTestMessage({ generation_params: { origin: 'chat_image', task_id: 'original-child' } });
    await act(async () => result.current.handleRegenerateSingle(target, 0, createUserMessage({ content: toContent('unrelated newest prompt') })));
    expect(mockSendMessage).not.toHaveBeenCalled();
    expect(mockImageReplay).toHaveBeenCalledWith('original-child', expect.any(String));
    expect(mockSubscribeTaskWithMapping).toHaveBeenCalledWith('new-child', 'conv-1');
    const old = createTestMessage();
    expect(setMessages.mock.calls[0][0]([old])).toEqual([old, expect.objectContaining({
      id: 'new-image', status: 'pending', generation_params: expect.objectContaining({ origin: 'chat_image' }),
    })]);
  });

  it('retains replay request identity across a lost response and remount', async () => {
    mockImageReplay.mockRejectedValueOnce(new Error('response lost'));
    const first = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages: vi.fn() }));
    const target = createTestMessage({ generation_params: { origin: 'chat_image', task_id: 'original-child' } });
    await act(async () => first.result.current.handleRegenerate(target, createUserMessage()));
    const requestId = mockImageReplay.mock.calls[0][1];
    first.unmount();
    mockImageReplay.mockResolvedValue({ task_id: 'accepted-child', message_id: 'accepted-image', submission_state: 'queued' });
    const second = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages: vi.fn() }));
    await act(async () => second.result.current.handleRegenerate(target, createUserMessage()));
    expect(mockImageReplay.mock.calls[1]).toEqual(['original-child', requestId]);
    expect(sessionStorage.length).toBe(0);
  });

  afterEach(() => {
    vi.resetAllMocks();
  });

  it('should not call sendMessage when conversationId is null', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: null,
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage();
    const userMessage = createUserMessage();

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).not.toHaveBeenCalled();
  });

  it('explicit regeneration creates a new request instead of inferring non-delivery from failure', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage({
      id: 'failed-msg',
      is_error: true,
      status: 'failed',
    });
    const userMessage = createUserMessage({
      content: toContent('原始问题'),
    });

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        operation: 'regenerate',
        originalMessageId: 'failed-msg',
        conversationId: 'conv-1',
      })
    );
  });

  it('does not reset a failed media slot merely because its status is failed', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({ conversationId: 'conv-1', setMessages: vi.fn() })
    );
    const targetMessage = createTestMessage({
      id: 'failed-image',
      is_error: false,
      status: 'failed',
      generation_params: { type: 'image' },
    });

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, createUserMessage());
    });

    expect(mockSendMessage).toHaveBeenCalledWith(expect.objectContaining({
      operation: 'regenerate',
      originalMessageId: 'failed-image',
    }));
  });

  it('should call sendMessage with "regenerate" operation for successful messages', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage({
      id: 'success-msg',
      is_error: false,
      status: 'completed',
    });
    const userMessage = createUserMessage();

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        operation: 'regenerate',
        originalMessageId: 'success-msg',
      })
    );
  });

  it('should pass user message content to sendMessage', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const userContent = toContent('用户的原始问题');
    const targetMessage = createTestMessage();
    const userMessage = createUserMessage({ content: userContent });

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        content: userContent,
      })
    );
  });

  it('should extract and pass model from generation_params', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage({
      generation_params: {
        model: 'gemini-3-pro',
        type: 'chat',
      },
    });
    const userMessage = createUserMessage();

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        model: 'gemini-3-pro',
      })
    );
  });

  it('should detect image type from generation_params', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage({
      generation_params: {
        type: 'image',
        model: 'google/nano-banana',
        aspect_ratio: '16:9',
      },
    });
    const userMessage = createUserMessage();

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        generationType: 'image',
        params: expect.objectContaining({
          aspect_ratio: '16:9',
        }),
      })
    );
  });

  it('should detect video type from content', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage({
      content: [
        { type: 'video', url: 'https://example.com/video.mp4' },
      ],
    });
    const userMessage = createUserMessage();

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        generationType: 'video',
      })
    );
  });

  it('should pass subscribeTask function', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage();
    const userMessage = createUserMessage();

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        subscribeTask: mockSubscribeTaskWithMapping,
      })
    );
  });

  it('should extract thinking params for chat regeneration', async () => {
    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage({
      generation_params: {
        type: 'chat',
        thinking_effort: 'high',
        thinking_mode: 'deep_think',
      },
    });
    const userMessage = createUserMessage();

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(mockSendMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        params: {
          _reply_source: { id: 'user-msg-1' },
          thinking_effort: 'high',
          thinking_mode: 'deep_think',
        },
      })
    );
  });

  it('should handle sendMessage errors gracefully', async () => {
    mockSendMessage.mockRejectedValue(new Error('网络错误'));

    const { result } = renderHook(() =>
      useRegenerateHandlers({
        conversationId: 'conv-1',
        setMessages: vi.fn(),
      })
    );

    const targetMessage = createTestMessage();
    const userMessage = createUserMessage();

    await act(async () => {
      await result.current.handleRegenerate(targetMessage, userMessage);
    });

    expect(toast.error).toHaveBeenCalledWith('网络错误');
  });
  it('preserves ecommerce mode and original inputs when regenerating one image', async () => {
    const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages: vi.fn() }));
    const target = createTestMessage({ generation_params: { type: 'image_ecom' } });
    const input = createUserMessage({ content: [{ type: 'image', url: 'original-product.png' }, { type: 'text', text: '' }] });
    await act(async () => { await result.current.handleRegenerateSingle(target, 2, input); });
    expect(mockSendMessage).toHaveBeenCalledWith(expect.objectContaining({
      generationType: 'image_ecom', operation: 'regenerate_single', originalMessageId: target.id,
      content: input.content, params: { image_index: 2, _reply_source: { id: input.id } },
    }));
  });

});

describe('chat image retry slot identity', () => {
  beforeEach(() => { vi.clearAllMocks(); sessionStorage.clear(); });

  it('updates a failed slot in place, clears its error and preserves its position', async () => {
    const setMessages = vi.fn();
    const original = createTestMessage({ id: 'slot', status: 'failed', is_error: true,
      error: { code: 'FAILED', message: 'old error' }, content: [{ type: 'image', url: null, failed: true }],
      generation_params: { origin: 'chat_image', task_id: 'old', model: 'original-model' } });
    mockImageReplay.mockResolvedValue({ task_id: 'retry', message_id: 'slot', submission_state: 'queued' });
    const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages }));
    await act(() => result.current.handleRegenerate(original, createUserMessage()));
    const after = setMessages.mock.calls[0][0]([original]);
    expect(after).toHaveLength(1);
    expect(after[0]).toMatchObject({ id: 'slot', status: 'pending', is_error: false, created_at: original.created_at,
      content: [{ type: 'image', url: null }], generation_params: { task_id: 'retry', model: 'original-model' } });
    expect(after[0].error).toBeUndefined();
    expect(mockSubscribeTaskWithMapping).toHaveBeenCalledWith('retry', 'conv-1');
  });

  it('does not duplicate a slot when HTTP replay returns the same receipt twice', async () => {
    const setMessages = vi.fn();
    const original = createTestMessage({ id: 'slot', status: 'failed', generation_params: { origin: 'chat_image', task_id: 'old' } });
    mockImageReplay.mockResolvedValue({ task_id: 'retry', message_id: 'slot', submission_state: 'queued' });
    const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages }));
    await act(() => result.current.handleRegenerate(original, createUserMessage()));
    const first = setMessages.mock.calls[0][0]([original]);
    await act(() => result.current.handleRegenerate(original, createUserMessage()));
    expect(setMessages.mock.calls[1][0](first)).toHaveLength(1);
  });

  it('does not reset a completion that arrives before its HTTP receipt', async () => {
    const setMessages = vi.fn();
    const original = createTestMessage({ id: 'slot', status: 'failed', generation_params: { origin: 'chat_image', task_id: 'old' } });
    mockImageReplay.mockResolvedValue({ task_id: 'retry', message_id: 'slot', submission_state: 'queued' });
    const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages }));
    await act(() => result.current.handleRegenerate(original, createUserMessage()));
    const completed = createTestMessage({ id: 'slot', generation_params: { origin: 'chat_image', task_id: 'retry' } });
    const previous = [completed];
    expect(setMessages.mock.calls[0][0](previous)).toBe(previous);
  });

  it('ignores an older HTTP receipt after a later attempt owns the slot', async () => {
    const setMessages = vi.fn();
    const original = createTestMessage({ id: 'slot', status: 'failed', generation_params: { origin: 'chat_image', task_id: 'old' } });
    mockImageReplay.mockResolvedValue({ task_id: 'retry', message_id: 'slot', submission_state: 'queued' });
    const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages }));
    await act(() => result.current.handleRegenerate(original, createUserMessage()));
    const previous = [createTestMessage({ id: 'slot', status: 'pending', generation_params: { origin: 'chat_image', task_id: 'later' } })];
    expect(setMessages.mock.calls[0][0](previous)).toBe(previous);
  });

  it('coalesces double clicks while accepting a retry', async () => {
    const setMessages = vi.fn();
    let resolve!: (value: unknown) => void;
    mockImageReplay.mockReturnValue(new Promise(r => { resolve = r; }));
    const original = createTestMessage({ id: 'slot', status: 'failed', generation_params: { origin: 'chat_image', task_id: 'old' } });
    const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages }));
    await act(async () => {
      const first = result.current.handleRegenerate(original, createUserMessage());
      const second = result.current.handleRegenerate(original, createUserMessage());
      await Promise.resolve();
      expect(mockImageReplay).toHaveBeenCalledOnce();
      resolve({ task_id: 'retry', message_id: 'slot', submission_state: 'queued' });
      await Promise.all([first, second]);
    });
    expect(setMessages).toHaveBeenCalledOnce();
  });
});

it('checks replay permission before sending a frozen image', async () => {
  vi.clearAllMocks();
  sessionStorage.clear();
  mockDetails.mockResolvedValueOnce({ task_id: 'old', message_id: 'slot', can_replay: false });
  const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages: vi.fn() }));
  const target = createTestMessage({ id: 'slot', generation_params: { origin: 'chat_image', task_id: 'old' } });
  await act(() => result.current.handleRegenerate(target, createUserMessage()));
  expect(mockImageReplay).not.toHaveBeenCalled();
  expect(mockSendMessage).not.toHaveBeenCalled();
});

it('refuses a conflicting turn or unknown submission and coalesces clicks on the same reply', async () => {
  vi.clearAllMocks();
  const { result } = renderHook(() => useRegenerateHandlers({ conversationId: 'conv-1', setMessages: vi.fn() }));
  const target = createTestMessage({ reply_to_message_id: 'original', turn_id: 'turn' });
  const source = createUserMessage({ id: 'original', turn_id: 'turn' });
  await act(() => result.current.handleRegenerate(target, createUserMessage({ id: 'other', turn_id: 'turn' })));
  await act(() => result.current.handleRegenerateSingle(target, 0, { ...source, turn_id: 'other' }));
  await act(() => result.current.handleRegenerate({ ...target, generation_params: { submission_state: 'uncertain' } }, source));
  expect(mockSendMessage).not.toHaveBeenCalled();
  await act(async () => {
    await Promise.all([result.current.handleRegenerate(target, source), result.current.handleRegenerate(target, source)]);
  });
  expect(mockSendMessage).toHaveBeenCalledOnce();
  expect(mockSendMessage.mock.calls[0][0].params._reply_source).toMatchObject({ id: source.id, turn: source.turn_id });
});
