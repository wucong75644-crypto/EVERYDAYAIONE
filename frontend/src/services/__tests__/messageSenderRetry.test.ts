import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const store = {
  addMessage: vi.fn(),
  addOptimisticUserMessage: vi.fn(),
  removeOptimisticMessage: vi.fn(),
  updateMessage: vi.fn(),
  removeMessage: vi.fn(),
  startStreaming: vi.fn(),
  completeStreaming: vi.fn(),
  completeStreamingWithMessage: vi.fn(),
  setIsSending: vi.fn(),
  registerStreamingId: vi.fn(),
  getMessage: vi.fn(),
  createTask: vi.fn(),
};
const requestMock = vi.fn();

vi.mock('../../stores/useMessageStore', () => ({
  useMessageStore: { getState: () => store },
}));

vi.mock('../api', async () => {
  const actual = await vi.importActual<typeof import('../api')>('../api');
  return { ...actual, request: (...args: unknown[]) => requestMock(...args) };
});

import { ApiRequestError } from '../api';
import { sendMessage } from '../messageSender';

const identifiers = {
  clientRequestId: 'request-1',
  userMessageId: 'user-1',
  assistantMessageId: 'assistant-1',
  clientTaskId: 'task-1',
};

const response = {
  task_id: 'task-1',
  user_message: null,
  assistant_message: {
    id: 'assistant-1', conversation_id: 'conv-1', role: 'assistant',
    content: [], status: 'pending', created_at: '2026-07-16T00:00:00.000Z',
  },
  operation: 'send',
  generation_type: 'chat',
};

describe('sendMessage idempotent retry', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('reconciles the optimistic user ID with the persisted message', async () => {
    const userMessage = { id: 'persisted-user', conversation_id: 'conv-1', role: 'user',
      content: [{ type: 'image', url: 'https://example.com/original.png', workspace_path: '上传/original.png' }],
      status: 'completed', created_at: '2026-07-16T00:00:00.000Z' };
    requestMock.mockResolvedValue({ ...response, user_message: userMessage });
    await sendMessage({ conversationId: 'conv-1', content: [{ type: 'text', text: 'hello' }], identifiers });
    expect(store.addMessage).toHaveBeenCalledWith('conv-1', userMessage);
    expect(store.removeOptimisticMessage).toHaveBeenCalledWith('conv-1', 'user-1');
  });

  it('sends only explicit Skill intent and omits it on ordinary chat', async () => {
    requestMock.mockResolvedValue(response);
    await sendMessage({ conversationId: 'conv-1', content: [{ type: 'text', text: 'hello' }],
      identifiers, selectedSkill: { skill_id: 'orders', revision: 'v2' } });
    expect(requestMock.mock.calls[0][0].data.selected_skill).toEqual({ skill_id: 'orders', revision: 'v2' });
    await sendMessage({ conversationId: 'conv-1', content: [{ type: 'text', text: 'next' }], identifiers });
    expect(requestMock.mock.calls[1][0].data).not.toHaveProperty('selected_skill');
  });

  it('checks a timeout using the original IDs and loads the accepted history once', async () => {
    requestMock
      .mockRejectedValueOnce(new ApiRequestError(
        'REQUEST_TIMEOUT', '请求超时', undefined, undefined, 'timeout',
      ))
      .mockResolvedValueOnce({ status: 'accepted', user_message_id: 'actual-user', assistant_message_id: 'assistant-1' })
      .mockResolvedValueOnce({ id: 'actual-user', role: 'user', conversation_id: 'conv-1', content: 'hello' })
      .mockResolvedValueOnce(response.assistant_message);
    const subscribeTask = vi.fn();

    const pending = sendMessage({
      conversationId: 'conv-1', content: [{ type: 'text', text: 'hello' }],
      identifiers, subscribeTask,
    });
    await vi.runAllTimersAsync();
    await expect(pending).resolves.toBe('task-1');

    expect(requestMock.mock.calls.map(([options]) => options.method)).toEqual(['POST', 'GET', 'GET', 'GET']);
    expect(requestMock.mock.calls[1][0]).toMatchObject({
      url: '/conversations/conv-1/messages/receipt',
      params: { client_request_id: 'request-1', client_task_id: 'task-1', assistant_message_id: 'assistant-1' },
    });
    expect(store.addMessage).toHaveBeenCalledWith('conv-1', expect.objectContaining({ id: 'actual-user' }));
    expect(requestMock.mock.calls[0][0]).toMatchObject({
      headers: { 'Idempotency-Key': 'request-1' },
      data: {
        client_request_id: 'request-1', client_task_id: 'task-1',
        assistant_message_id: 'assistant-1',
      },
    });
    expect(store.addOptimisticUserMessage).toHaveBeenCalledTimes(1);
    expect(store.startStreaming).toHaveBeenCalledTimes(1);
    expect(subscribeTask).toHaveBeenCalledTimes(1);
  });

  it('starts an image streaming message before the task response', async () => {
    requestMock.mockResolvedValue({
      ...response,
      generation_type: 'image',
      assistant_message: {
        ...response.assistant_message,
        generation_params: { type: 'image' },
      },
    });

    await expect(sendMessage({
      conversationId: 'conv-1',
      content: [
        { type: 'text', text: '替换图片主体' },
        { type: 'image', url: 'https://cdn.example.com/reference.png' },
      ],
      generationType: 'image',
      model: 'gpt-image-2-image-to-image',
      identifiers,
    })).resolves.toBe('task-1');

    expect(store.startStreaming).toHaveBeenCalledWith(
      'conv-1',
      'assistant-1',
      expect.objectContaining({
        generationParams: expect.objectContaining({
          type: 'image',
        }),
      }),
    );
    expect(store.completeStreamingWithMessage).toHaveBeenCalledWith(
      'conv-1',
      expect.objectContaining({ status: 'pending' }),
    );
  });

  it.each([
    new ApiRequestError('NETWORK_ERROR', 'Network Error', undefined, undefined, 'network'),
    new ApiRequestError('IDEMPOTENCY_REQUEST_IN_PROGRESS', '处理中', 409, { retry_after: 1 }),
    new ApiRequestError('API_ERROR', 'Service Unavailable', 503),
  ])('only reads back an uncertain send (%s)', async error => {
    requestMock.mockRejectedValueOnce(error).mockResolvedValueOnce({ status: 'unknown' });
    await expect(sendMessage({
      conversationId: 'conv-1', content: [{ type: 'text', text: 'hello' }], identifiers,
    })).rejects.toMatchObject({ sendDisposition: 'uncertain' });
    await vi.runAllTimersAsync();
    expect(requestMock.mock.calls.map(([options]) => options.method)).toEqual(['POST', 'GET']);
    expect(store.removeMessage).not.toHaveBeenCalled();
    expect(store.addMessage).not.toHaveBeenCalled();
  });

  it('does not synthesize a user message for a control receipt', async () => {
    requestMock.mockRejectedValueOnce(new ApiRequestError('API_ERROR', 'timeout', 504))
      .mockResolvedValueOnce({ status: 'accepted', kind: 'control' });
    const unsubscribeTask = vi.fn();
    await sendMessage({ conversationId: 'conv-1', content: [{ type: 'text', text: '暂停' }], identifiers, unsubscribeTask });
    expect(requestMock.mock.calls.map(([options]) => options.method)).toEqual(['POST', 'GET']);
    expect(store.addMessage).not.toHaveBeenCalled();
    expect(unsubscribeTask).toHaveBeenCalledWith('task-1');
  });

  it('does not retry an explicit business rejection', async () => {
    requestMock.mockRejectedValue(new ApiRequestError(
      'INSUFFICIENT_CREDITS', '积分不足', 402,
    ));

    await expect(sendMessage({
      conversationId: 'conv-1', content: [{ type: 'text', text: 'hello' }], identifiers,
    })).rejects.toMatchObject({ sendDisposition: 'rejected' });

    expect(requestMock).toHaveBeenCalledTimes(1);
    expect(store.removeOptimisticMessage).toHaveBeenCalledWith('conv-1', 'user-1');
    expect(store.removeOptimisticMessage).toHaveBeenCalledWith('conv-1', 'assistant-1');
  });
});

it('keeps media Skill selection and mode separate from content and generation settings', async () => {
  requestMock.mockResolvedValue({ ...response, generation_type: 'image' });
  const content = [{ type: 'text' as const, text: '' }, { type: 'image' as const, url: 'https://example.test/item.png' }];
  const params = { num_images: 2, aspect_ratio: '16:9' };
  await sendMessage({ conversationId: 'conv-1', content, generationType: 'image', params, identifiers,
    selectedSkill: { skill_id: 'white-background', revision: 'v1' }, skillTaskMode: 'image-i2i' });
  expect(requestMock).toHaveBeenLastCalledWith(expect.objectContaining({ data: expect.objectContaining({
    content, params, generation_type: 'image', skill_task_mode: 'image-i2i',
    selected_skill: { skill_id: 'white-background', revision: 'v1' },
  }) }));
});

it('queries the original receipt after a lost regeneration instead of creating another request', async () => {
  vi.clearAllMocks();
  requestMock.mockRejectedValueOnce(new ApiRequestError('NETWORK_ERROR', '断线', undefined, {}, 'network'))
    .mockResolvedValue({ status: 'unknown' });
  const command = {
    operation: 'regenerate' as const, originalMessageId: 'original', conversationId: 'lost-conversation',
    content: [{ type: 'text' as const, text: '甲' }], generationType: 'chat' as const, identifiers,
  };
  await expect(sendMessage(command)).rejects.toMatchObject({sendDisposition: 'uncertain'});
  await expect(sendMessage(command)).rejects.toMatchObject({code: 'REPLY_UNCONFIRMED'});
  expect(requestMock.mock.calls.map(([config]) => config.method)).toEqual(['POST', 'GET', 'GET']);
  expect(requestMock.mock.calls[2][0].params).toEqual(requestMock.mock.calls[1][0].params);
});
