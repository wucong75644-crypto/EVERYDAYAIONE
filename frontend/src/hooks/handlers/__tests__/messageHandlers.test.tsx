import { renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useMediaMessageHandler } from '../useMediaMessageHandler';
import { useTextMessageHandler } from '../useTextMessageHandler';
import type { UnifiedModel } from '../../../constants/models';

const { sendMessageMock } = vi.hoisted(() => ({ sendMessageMock: vi.fn() }));

vi.mock('../../../services/messageSender', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../services/messageSender')>();
  return { ...actual, sendMessage: sendMessageMock };
});

vi.mock('../../../contexts/WebSocketContext', () => ({
  useWebSocketContext: () => ({
    subscribeTaskWithMapping: vi.fn(),
    unsubscribeTask: vi.fn(),
  }),
}));

vi.mock('../../../utils/tabSync', () => ({
  tabSync: { broadcast: vi.fn() },
}));

const selectedModel = { id: 'test-model', capabilities: {} } as UnifiedModel;

describe('message handlers error propagation', () => {
  beforeEach(() => {
    sendMessageMock.mockReset();
  });

  it('passes Skill identity as a top-level request intent without putting it in model params', async () => {
    sendMessageMock.mockResolvedValue('task-1');
    const { result } = renderHook(() => useTextMessageHandler({
      selectedModel, onMessagePending: vi.fn(), onMessageSent: vi.fn(),
    }));
    const selectedSkill = { skill_id: 'orders', revision: 'v2' };
    await result.current.handleChatMessage('汇总订单', 'conv-1', null, null, null, null, selectedSkill);
    const sent = sendMessageMock.mock.calls[0][0];
    expect(sent.selectedSkill).toEqual(selectedSkill);
    expect(sent.params).not.toHaveProperty('selected_skill');
  });

  it.each([false, true])('sends an explicit reasoning mode when enabled=%s', async enabled => {
    sendMessageMock.mockResolvedValue('task');
    const { result } = renderHook(() => useTextMessageHandler({
      selectedModel, thinkingEffort: 'low', deepThinkMode: enabled,
      onMessagePending: vi.fn(), onMessageSent: vi.fn(),
    }));
    await result.current.handleChatMessage('继续聊天', 'conv');
    expect(sendMessageMock.mock.calls[0][0].params).toMatchObject({
      thinking_mode: enabled ? 'deep_think' : 'disabled', thinking_effort: 'low',
    });
  });

  it.each([false, true])('keeps fixed reasoning and its depth setting enabled=%s', async enabled => {
    sendMessageMock.mockResolvedValue('task');
    const { result } = renderHook(() => useTextMessageHandler({
      selectedModel: { ...selectedModel, capabilities: { ...selectedModel.capabilities, thinkingRequired: true } },
      thinkingEffort: 'low', deepThinkMode: enabled, onMessagePending: vi.fn(), onMessageSent: vi.fn(),
    }));
    await result.current.handleChatMessage('继续聊天', 'conv');
    expect(sendMessageMock.mock.calls[0][0].params.thinking_mode).toBe(enabled ? 'deep_think' : 'default');
  });

  it('media handler rethrows a rejected send so the input layer can preserve content', async () => {
    const error = new Error('积分不足');
    sendMessageMock.mockRejectedValueOnce(error);
    const onMessageSent = vi.fn();
    const { result } = renderHook(() => useMediaMessageHandler({
      type: 'image',
      selectedModel,
      onMessagePending: vi.fn(),
      onMessageSent,
    }));

    await expect(result.current.handleMediaGeneration('conv-1', '生成图片')).rejects.toBe(error);
    expect(onMessageSent).not.toHaveBeenCalled();
  });

  it('media handler keeps complete image metadata for persisted user content', async () => {
    sendMessageMock.mockResolvedValueOnce('task-1');
    const onMessagePending = vi.fn();
    const { result } = renderHook(() => useMediaMessageHandler({
      type: 'image',
      selectedModel,
      onMessagePending,
      onMessageSent: vi.fn(),
    }));

    await result.current.handleMediaGeneration('conv-1', '基于这张图生成', [{
      url: 'https://cdn.example.com/reference.png',
      original_url: 'https://cdn.example.com/reference.png',
      thumbnail_url: 'https://cdn.example.com/reference.thumb.webp',
      asset_id: 'asset-1',
      workspace_path: '生成/reference.png',
      name: 'reference.png',
    }]);

    const pendingMessage = onMessagePending.mock.calls[0][0];
    expect(pendingMessage.content[1]).toMatchObject({
      type: 'image',
      url: 'https://cdn.example.com/reference.png',
      original_url: 'https://cdn.example.com/reference.png',
      thumbnail_url: 'https://cdn.example.com/reference.thumb.webp',
      asset_id: 'asset-1',
      workspace_path: '生成/reference.png',
      name: 'reference.png',
    });
    expect(sendMessageMock).toHaveBeenCalledWith(expect.objectContaining({
      content: pendingMessage.content,
    }));
  });

  it('text handler rethrows a rejected send without creating a duplicate error message', async () => {
    const error = new Error('积分不足');
    sendMessageMock.mockRejectedValueOnce(error);
    const onMessageSent = vi.fn();
    const { result } = renderHook(() => useTextMessageHandler({
      selectedModel,
      onMessagePending: vi.fn(),
      onMessageSent,
    }));

    await expect(result.current.handleChatMessage('保留这段输入', 'conv-1')).rejects.toBe(error);
    expect(onMessageSent).not.toHaveBeenCalled();
  });
});

describe('淘宝主图 request snapshot', () => {
  it.each([['1:1', true, true], ['1:1', false, false], ['auto', true, false], ['16:9', true, false]] as const)(
    'sends option for %s with selected=%s', async (aspectRatio, taobaoMainImage, enabled) => {
      sendMessageMock.mockResolvedValue('task-1');
      const { result } = renderHook(() => useMediaMessageHandler({
        type: 'image', selectedModel, aspectRatio, taobaoMainImage,
        onMessagePending: vi.fn(), onMessageSent: vi.fn(),
      }));
      await result.current.handleMediaGeneration('conv-1', '基于这张图生成', ['https://cdn.example.com/reference.png']);
      const params = sendMessageMock.mock.calls.at(-1)![0].params;
      if (enabled) expect(params.taobao_main_image).toBe(true);
      else expect(params).not.toHaveProperty('taobao_main_image');
    },
  );
});

describe('real input blocks', () => {
  it.each(['', '保留正文'])('sends one audio block with original text %s', async text => {
    sendMessageMock.mockReset().mockResolvedValue('task');
    const pending = vi.fn();
    const {result} = renderHook(() => useTextMessageHandler({selectedModel, onMessagePending: pending, onMessageSent: vi.fn()}));
    const part = {type: 'audio' as const, url: '/audio/recordings/test', duration: 3};
    const skill = {skill_id: 'orders', revision: 'v1'};
    await result.current.handleChatMessage(text, 'conv', null, null, null, [], skill, {part, blob: new Blob()});
    const content = text ? [{type: 'text', text}, part] : [part];
    expect(sendMessageMock).toHaveBeenCalledOnce();
    expect(sendMessageMock.mock.calls[0][0]).toMatchObject({content, selectedSkill: skill});
    expect(pending.mock.calls[0][0].content).toEqual(content);
    expect(sendMessageMock.mock.calls[0][0].params).not.toHaveProperty('blob');
  });

  it('preserves a quoted selection separately from the instruction', async () => {
    const quote = {source_message_id:'m2',source_content_index:1,start:1,end:3,excerpt:'取消',source_sha256:'1'.repeat(64)};
    sendMessageMock.mockReset().mockResolvedValue('task');
    const {result} = renderHook(() => useTextMessageHandler({selectedModel, onMessagePending: vi.fn(), onMessageSent: vi.fn()}));
    await result.current.handleChatMessage('仅查看','conv',null,null,null,[],undefined,undefined,quote);
    expect(sendMessageMock.mock.calls[0][0].content).toEqual([{type:'text', text:'仅查看', quote}]);
  });
});
