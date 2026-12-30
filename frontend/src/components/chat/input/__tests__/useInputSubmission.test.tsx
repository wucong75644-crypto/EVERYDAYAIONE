import ImageGrantSend from '../ImageGrantSend';
import { act, fireEvent, render, renderHook, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { UnifiedModel } from '../../../../constants/models';
import { createConversation } from '../../../../services/conversation';
import { ApiRequestError } from '../../../../services/api';
import { uploadAudio } from '../../../../services/audio';
import {
  useInputSubmission,
  type UseInputSubmissionOptions,
} from '../useInputSubmission';
import { createAttachmentSubmissionSnapshot } from '../../attachments/attachmentSubmission';
import type { ChatAttachment } from '../../attachments/ChatAttachment.types';
import { useInputTaskControls } from '../useInputTaskControls';
import { useMessageStore } from '../../../../stores/useMessageStore';

vi.mock('../../../../services/conversation', () => ({
  createConversation: vi.fn(),
}));
vi.mock('../../../../services/audio', () => ({ uploadAudio: vi.fn() }));
vi.mock('react-hot-toast', () => ({ toast: { error: vi.fn() } }));

function image(name: string, originalUrl: string | null): ChatAttachment {
  return {
    id: `workspace:${name}`, sourceId: name, kind: 'image', source: 'workspace',
    status: originalUrl ? 'ready' : 'error', name, mimeType: `image/${name.split('.').pop()}`,
    size: 1024, previewUrl: 'https://cdn.example.com/thumbnail.webp', originalUrl,
    workspacePath: `上传/${name}`,
  };
}

function file(name: string, url: string): ChatAttachment {
  return {
    id: `workspace:${name}`, sourceId: name, kind: 'file', source: 'workspace', status: 'ready',
    name, mimeType: 'application/pdf', size: 4096, url, workspacePath: `上传/${name}`,
  };
}

const snapshot = (attachments: ChatAttachment[]) => createAttachmentSubmissionSnapshot(attachments);

function makeOptions(
  overrides: Partial<UseInputSubmissionOptions> = {},
): UseInputSubmissionOptions {
  return {
    conversationId: 'conversation-1',
    selectedModel: { id: 'model-1', type: 'chat' } as UnifiedModel,
    prompt: '保留这段输入',
    clearPromptForSubmission: vi.fn(),
    clearConfirmedSteer: vi.fn(),
    restorePromptAfterRejection: vi.fn(),
    audioBlob: null,
    clearRecording: vi.fn(),
    isSubmitting: false,
    setIsSubmitting: vi.fn(),
    setUploadError: vi.fn(),
    setSendError: vi.fn(),
    buildChatSettingsPayload: vi.fn(() => ({})),
    onConversationCreated: vi.fn(),
    onMessageSent: vi.fn(),
    handleChatMessage: vi.fn(async () => undefined),
    handleImageGeneration: vi.fn(async () => undefined),
    handleVideoGeneration: vi.fn(async () => undefined),
    isEcomMode: false,
    effectiveModelType: 'chat',
    smartSubMode: 'chat',
    isStreaming: false,
    sendSteer: vi.fn(),
    isUploading: false,
    hasImages: false,
    hasFiles: false,
    attachmentSnapshot: snapshot([]),
    getSendButtonState: vi.fn(() => ({ disabled: false })),
    detachAttachmentsForSubmission: vi.fn(() => ({ restore: vi.fn() })),
    ...overrides,
  };
}

describe('useInputSubmission', () => {
  beforeEach(() => vi.clearAllMocks());

  it('passes a manual Skill once, outside model params, and does not carry it to the next message', async () => {
    const selection = { skill_id: 'orders', revision: 'v2' };
    const takeSelectedSkill = vi.fn().mockReturnValueOnce(selection).mockReturnValue(undefined);
    const options = makeOptions({ takeSelectedSkill });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());
    expect(options.handleChatMessage).toHaveBeenLastCalledWith(
      '保留这段输入', 'conversation-1', null, null, null, [], selection,
    );
    await act(() => result.current.handleSubmit());
    expect(options.handleChatMessage).toHaveBeenLastCalledWith('保留这段输入', 'conversation-1', null, null);
    expect(options.buildChatSettingsPayload).not.toHaveBeenCalled();
  });

  it('keeps mixed attachment order and selected Skill separate from message text', async () => {
    const selection = { skill_id: 'reference-image-prompts', revision: 'v1' };
    const mixed = snapshot([image('reference.png', 'https://example.test/reference.png'), file('report.pdf', 'https://example.test/report.pdf')]);
    const options = makeOptions({ takeSelectedSkill: vi.fn(() => selection), hasImages: true, hasFiles: true, attachmentSnapshot: mixed });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());
    expect(options.handleChatMessage).toHaveBeenCalledWith('保留这段输入', 'conversation-1', mixed.imageInputs, mixed.files, null, mixed.orderedAttachments, selection);
  });

  it.each([
    { effectiveModelType: 'image', isEcomMode: false },
    { effectiveModelType: 'video', isEcomMode: false },
    { effectiveModelType: 'chat', isEcomMode: true },
  ] as const)('模式 $effectiveModelType 电商 $isEcomMode 不得丢弃文件后仅发送图片', async mode => {
    const options = makeOptions({
      ...mode, conversationId: null, hasImages: true, takeSelectedSkill: vi.fn(),
      attachmentSnapshot: snapshot([image('photo.png', 'https://example.test/photo.png'),
        file('report.pdf', 'https://example.test/report.pdf')]),
    });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());
    expect(options.setSendError).toHaveBeenCalledWith(expect.stringContaining('输入已保留'));
    expect(options.clearPromptForSubmission).not.toHaveBeenCalled();
    expect(options.detachAttachmentsForSubmission).not.toHaveBeenCalled();
    expect(options.takeSelectedSkill).not.toHaveBeenCalled();
    expect(createConversation).not.toHaveBeenCalled();
    expect(options.handleImageGeneration).not.toHaveBeenCalled();
    expect(options.handleVideoGeneration).not.toHaveBeenCalled();
    expect(options.handleChatMessage).not.toHaveBeenCalled();
  });

  it('does not consume a selection when submission is disabled or text is steering the active turn', async () => {
    const takeSelectedSkill = vi.fn();
    const options = makeOptions({ takeSelectedSkill, getSendButtonState: () => ({ disabled: true }) });
    const { result, rerender } = renderHook((o) => useInputSubmission(o), { initialProps: options });
    await act(() => result.current.handleSubmit());
    rerender({ ...options, getSendButtonState: () => ({ disabled: false }), isStreaming: true, sendSteer: async () => true });
    await act(() => result.current.handleSubmit());
    expect(takeSelectedSkill).not.toHaveBeenCalled();
  });

  it('流式任务中的文本只进入当前 turn，不重复创建 HTTP 任务', async () => {
    const sendSteer = vi.fn(async () => true);
    const options = makeOptions({ isStreaming: true, sendSteer });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(sendSteer).toHaveBeenCalledWith('保留这段输入');
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(options.clearConfirmedSteer).toHaveBeenCalledWith('保留这段输入', 'conversation-1');
    expect(options.clearPromptForSubmission).not.toHaveBeenCalled();
  });

  it('保留未收到服务器回执的补充要求，不启动新任务', async () => {
    const options = makeOptions({ isStreaming: true, sendSteer: vi.fn(async () => false) });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());
    expect(options.clearConfirmedSteer).not.toHaveBeenCalled();
    expect(options.clearPromptForSubmission).not.toHaveBeenCalled();
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(options.setSendError).toHaveBeenCalledWith(expect.stringContaining('输入已保留'));
  });

  it.each([true, false])('流式任务通过同一命令追加图片和文件，回执为 %s', async (accepted) => {
    const restore = vi.fn();
    const sendSteer = vi.fn(async () => accepted);
    const options = makeOptions({
      isStreaming: true,
      sendSteer,
      attachmentSnapshot: snapshot([image('参考.png', 'https://cdn.example.com/original.png'),
        file('资料.pdf', 'https://cdn.example.com/doc.pdf')]),
      detachAttachmentsForSubmission: vi.fn(() => ({ restore })),
    });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());

    expect(sendSteer).toHaveBeenCalledWith('保留这段输入', [
      { kind: 'image', workspace_path: '上传/参考.png' },
      { kind: 'file', workspace_path: '上传/资料.pdf' },
    ]);
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(restore).toHaveBeenCalledTimes(accepted ? 0 : 1);
    expect(options.clearConfirmedSteer).toHaveBeenCalledTimes(accepted ? 1 : 0);
  });

  it('后端拒绝请求时保留输入和附件', async () => {
    const options = makeOptions({
      handleChatMessage: vi.fn(async () => {
        throw new ApiRequestError(
          'INSUFFICIENT_CREDITS', '积分不足', 402, undefined, 'http', 'rejected',
        );
      }),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.clearPromptForSubmission).toHaveBeenCalledOnce();
    expect(options.restorePromptAfterRejection).toHaveBeenCalledWith('保留这段输入');
    expect(options.detachAttachmentsForSubmission).toHaveBeenCalledOnce();
    expect(options.setSendError).toHaveBeenCalledWith('积分不足');
    expect(options.onMessageSent).toHaveBeenCalledWith(null);
  });

  it('请求发出前立即清空输入和附件且接受后不恢复', async () => {
    const options = makeOptions();
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.clearPromptForSubmission).toHaveBeenCalledOnce();
    expect(options.detachAttachmentsForSubmission).toHaveBeenCalledOnce();
    expect(options.restorePromptAfterRejection).not.toHaveBeenCalled();
    expect(options.setSendError).not.toHaveBeenCalled();
  });

  it('发送结果未知时保持编辑器清空且不恢复附件', async () => {
    const restoreAttachments = vi.fn();
    const options = makeOptions({
      handleChatMessage: vi.fn(async () => {
        throw new ApiRequestError(
          'NETWORK_ERROR', '网络连接中断', undefined, undefined, 'network', 'uncertain',
        );
      }),
      detachAttachmentsForSubmission: vi.fn(() => ({ restore: restoreAttachments })),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.clearPromptForSubmission).toHaveBeenCalledOnce();
    expect(options.restorePromptAfterRejection).not.toHaveBeenCalled();
    expect(restoreAttachments).not.toHaveBeenCalled();
  });

  it('新对话创建后使用真实 conversation id 发送', async () => {
    vi.mocked(createConversation).mockResolvedValue({
      id: 'conversation-new',
      title: '新对话',
    });
    const options = makeOptions({ conversationId: null, prompt: '新对话' });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.onConversationCreated).toHaveBeenCalledWith('conversation-new', '新对话');
    expect(options.handleChatMessage).toHaveBeenCalledWith(
      '新对话',
      'conversation-new',
      null,
      null,
    );
  });

  it('新对话的图片动作保留引用图片完整输入', async () => {
    vi.mocked(createConversation).mockResolvedValue({
      id: 'conversation-image-new',
      title: '基于引用图生成',
    });
    const options = makeOptions({
      conversationId: null,
      effectiveModelType: 'image',
      smartSubMode: 'image-i2i',
      prompt: '基于引用图生成',
      attachmentSnapshot: snapshot([{
        ...image('quoted.png', 'https://cdn.example.com/quoted.png'),
        source: 'quote',
        assetId: 'asset-quoted',
        thumbnailUrl: 'https://cdn.example.com/quoted.thumb.webp',
      }]),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.handleImageGeneration).toHaveBeenCalledWith(
      'conversation-image-new',
      '基于引用图生成',
      [expect.objectContaining({
        url: 'https://cdn.example.com/quoted.png',
        original_url: 'https://cdn.example.com/quoted.png',
        thumbnail_url: 'https://cdn.example.com/quoted.thumb.webp',
        asset_id: 'asset-quoted',
      })],
    );
  });

  it('聊天模式将工作区图片作为图片、普通文件作为文件发送', async () => {
    const options = makeOptions({
      attachmentSnapshot: snapshot([
        { ...image('product.png', 'https://cdn.example.com/workspace/product.png'), size: 2048 },
        file('report.pdf', 'https://cdn.example.com/workspace/report.pdf'),
      ]),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.handleChatMessage).toHaveBeenCalledWith(
      '保留这段输入',
      'conversation-1',
      [expect.objectContaining({
        url: 'https://cdn.example.com/workspace/product.png',
        original_url: 'https://cdn.example.com/workspace/product.png',
        name: 'product.png',
        workspace_path: '上传/product.png',
        mime_type: 'image/png',
        size: 2048,
      })],
      [expect.objectContaining({
        url: 'https://cdn.example.com/workspace/report.pdf',
        name: 'report.pdf',
        mime_type: 'application/pdf',
        size: 4096,
        workspace_path: '上传/report.pdf',
      })],
      null,
      [
        {
          kind: 'image',
          image: expect.objectContaining({
            url: 'https://cdn.example.com/workspace/product.png',
          }),
        },
        {
          kind: 'file',
          file: expect.objectContaining({
            url: 'https://cdn.example.com/workspace/report.pdf',
          }),
        },
      ],
    );
  });

  it.each([
    ['image', 'handleImageGeneration'],
    ['video', 'handleVideoGeneration'],
  ] as const)('%s 模式会传递完整工作区图片输入', async (modelType, handlerName) => {
    const options = makeOptions({
      effectiveModelType: modelType,
      attachmentSnapshot: snapshot([
        image('reference.webp', 'https://cdn.example.com/workspace/reference.webp'),
      ]),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options[handlerName]).toHaveBeenCalledWith(
      'conversation-1',
      '保留这段输入',
      [expect.objectContaining({
        url: 'https://cdn.example.com/workspace/reference.webp',
        original_url: 'https://cdn.example.com/workspace/reference.webp',
        workspace_path: '上传/reference.webp',
      })],
    );
  });

  it('电商图模式会传递完整工作区图片输入', async () => {
    const options = makeOptions({
      isEcomMode: true,
      effectiveModelType: 'image',
      smartSubMode: 'image-ecom',
      attachmentSnapshot: snapshot([
        image('product.jpg', 'https://cdn.example.com/workspace/product.jpg'),
      ]),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.handleImageGeneration).toHaveBeenCalledWith(
      'conversation-1',
      '保留这段输入',
      [expect.objectContaining({
        url: 'https://cdn.example.com/workspace/product.jpg',
        original_url: 'https://cdn.example.com/workspace/product.jpg',
        workspace_path: '上传/product.jpg',
      })],
      { generation_type_override: 'image_ecom' },
    );
  });

  it('图生图模式接受工作区图片作为参考图', async () => {
    const options = makeOptions({
      effectiveModelType: 'image',
      smartSubMode: 'image-i2i',
      attachmentSnapshot: snapshot([
        image('reference.png', 'https://cdn.example.com/workspace/reference.png'),
      ]),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.handleImageGeneration).toHaveBeenCalledWith(
      'conversation-1',
      '保留这段输入',
      [expect.objectContaining({
        url: 'https://cdn.example.com/workspace/reference.png',
        original_url: 'https://cdn.example.com/workspace/reference.png',
        workspace_path: '上传/reference.png',
      })],
    );
  });

  it('媒体模式遇到无有效原图的工作区图片时不清空草稿', async () => {
    const options = makeOptions({
      effectiveModelType: 'video',
      attachmentSnapshot: snapshot([image('broken.jpg', null)]),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.handleVideoGeneration).not.toHaveBeenCalled();
    expect(options.clearPromptForSubmission).not.toHaveBeenCalled();
    expect(options.detachAttachmentsForSubmission).not.toHaveBeenCalled();
  });

  it('按合并后的本地与工作区图片数校验模型上限', async () => {
    const options = makeOptions({
      selectedModel: {
        id: 'model-1', type: 'chat', capabilities: { maxImages: 1 },
      } as UnifiedModel,
      attachmentSnapshot: snapshot([
        { ...image('upload.png', 'https://cdn.example.com/upload.png'), source: 'upload' },
        image('workspace.png', 'https://cdn.example.com/workspace.png'),
      ]),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(options.clearPromptForSubmission).not.toHaveBeenCalled();
  });

  it('发送按钮禁用时不启动草稿事务', async () => {
    const options = makeOptions({
      getSendButtonState: vi.fn(() => ({ disabled: true })),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.clearPromptForSubmission).not.toHaveBeenCalled();
    expect(options.handleChatMessage).not.toHaveBeenCalled();
  });

  it('图生图模式缺少所有参考图时不清空草稿', async () => {
    const options = makeOptions({ smartSubMode: 'image-i2i', effectiveModelType: 'image' });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.clearPromptForSubmission).not.toHaveBeenCalled();
    expect(options.handleImageGeneration).not.toHaveBeenCalled();
  });

  it('电商图模式的本地图片未上传完时不清空草稿', async () => {
    const options = makeOptions({
      smartSubMode: 'image-ecom',
      effectiveModelType: 'image',
      isEcomMode: true,
      hasImages: true,
      attachmentSnapshot: snapshot([{
        ...image('uploading.png', null), source: 'upload', status: 'uploading',
      }]),
    });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.clearPromptForSubmission).not.toHaveBeenCalled();
    expect(options.handleImageGeneration).not.toHaveBeenCalled();
  });

  it('有音频草稿时上传并发送语音消息', async () => {
    vi.mocked(uploadAudio).mockResolvedValue({
      audio_url: 'https://cdn.example.com/audio.webm', duration: 3, size: 100,
    });
    const options = makeOptions({ audioEnabled: true, audioBlob: new Blob(['audio'], { type: 'audio/webm' }) });
    const { result } = renderHook(() => useInputSubmission(options));

    await act(() => result.current.handleSubmit());

    expect(options.handleChatMessage).toHaveBeenCalledWith(
      options.prompt, 'conversation-1', null, null, null, [], undefined,
      {part:{type:'audio',url:'https://cdn.example.com/audio.webm',duration:3},blob:options.audioBlob}, undefined,
    );
    expect(options.clearRecording).toHaveBeenCalledOnce();
  });
});

describe('Skill media submission', () => {
  it.each(['image-i2i', 'image-t2i', 'image-ecom', 'video'] as const)('carries the method separately in %s with optional text', async mode => {
    const selection = { skill_id: 'routine', revision: 'v1' };
    const refs = mode === 'image-i2i' ? snapshot([image('item.png', 'https://example.test/item.png')]) : snapshot([]);
    const options = makeOptions({ prompt: '', hasSkillIntent: true, skillTaskMode: mode,
      effectiveModelType: mode === 'video' ? 'video' : 'image', smartSubMode: mode,
      isEcomMode: mode === 'image-ecom', attachmentSnapshot: refs, takeSelectedSkill: vi.fn(() => selection) });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());
    const handler = mode === 'video' ? options.handleVideoGeneration : options.handleImageGeneration;
    expect(handler).toHaveBeenCalledWith('conversation-1', '', refs.imageInputs.length ? refs.imageInputs : null,
      mode === 'image-ecom' ? { generation_type_override: 'image_ecom' } : null, selection, mode);
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(options.getSendButtonState).toHaveBeenCalledWith(false, false, true);
  });
  it('sends mode for a pinned method without a manual choice', async () => {
    const options = makeOptions({ prompt: '', hasSkillIntent: true, skillTaskMode: 'video', effectiveModelType: 'video' });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());
    expect(options.handleVideoGeneration).toHaveBeenCalledWith('conversation-1', '', null, null, undefined, 'video');
  });
  it('blocks submission during uncertain scope changes', async () => {
    const options = makeOptions({ skillScopeBlocked: true, takeSelectedSkill: vi.fn() });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(options.takeSelectedSkill).not.toHaveBeenCalled();
  });
  it('requires an image before consuming a Skill in image-to-image mode', async () => {
    const options = makeOptions({ prompt: '', hasSkillIntent: true, effectiveModelType: 'image',
      smartSubMode: 'image-i2i', skillTaskMode: 'image-i2i', takeSelectedSkill: vi.fn() });
    const { result } = renderHook(() => useInputSubmission(options));
    await act(() => result.current.handleSubmit());
    expect(options.handleImageGeneration).not.toHaveBeenCalled();
    expect(options.takeSelectedSkill).not.toHaveBeenCalled();
  });
});


describe('knowledge input submission',()=>{
  it('captures structured refs alongside attachments and Skill selection',async()=>{
    const refs=[{root:{kind:'object' as const,id:'root-1'},policy:'latest_saved' as const}];
    const options=makeOptions({knowledgeRefs:refs});
    const {result}=renderHook(()=>useInputSubmission(options));
    await act(()=>result.current.handleSubmit());
    expect(options.handleChatMessage).toHaveBeenCalledWith('保留这段输入','conversation-1',null,null,{knowledge_refs:refs},[],undefined);
  });
  it('does not turn a knowledge-scoped submission into a plain steer',async()=>{
    const refs=[{root:{kind:'container' as const,id:'root-1'},policy:'latest_saved' as const}];
    const options=makeOptions({knowledgeRefs:refs,isStreaming:true,sendSteer:vi.fn(async()=>true)});
    const {result}=renderHook(()=>useInputSubmission(options));
    await act(()=>result.current.handleSubmit());
    expect(options.sendSteer).not.toHaveBeenCalled();
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(options.setSendError).toHaveBeenCalledWith(expect.stringContaining('输入已保留'));
  });
});


it('retries an unconfirmed steer with the original task and request ID', async () => {
  const original = useMessageStore.getState();
  const store = vi.spyOn(useMessageStore, 'getState').mockReturnValue({
    ...original, getMessage: vi.fn(() => ({ task_id: 'target-task' })) as typeof original.getMessage,
  });
  const sends: { requestId: string; retry: boolean; taskId: string; onUnsent: () => void }[] = [];
  const listener = (event: Event) => {
    const payload = (event as CustomEvent).detail;
    sends.push(payload);
    if (sends.length === 1) payload.onUnsent();
    else window.dispatchEvent(new CustomEvent('chat:steer-result', { detail: {
      task_id: 'target-task', conversation_id: 'conversation-1',
      payload: { request_id: payload.requestId, outcome: 'enqueued' },
    } }));
  };
  window.addEventListener('chat:user-steer', listener);
  try {
    const { result, rerender } = renderHook(useInputTaskControls, { initialProps: {
      conversationId: 'conversation-1', isStreaming: true, streamingMessageId: 'chat-window' as string | null,
    } });
    await expect(result.current.sendSteer('改白底')).resolves.toBe(false);
    rerender({ conversationId: 'conversation-1', isStreaming: false, streamingMessageId: null });
    expect(result.current.hasPendingSteer('改白底')).toBe(true);
    await expect(result.current.sendSteer('改白底')).resolves.toBe(true);
    expect(sends.map(({ requestId, retry, taskId }) => ({ requestId, retry, taskId }))).toEqual([
      { requestId: sends[0].requestId, retry: false, taskId: 'target-task' },
      { requestId: sends[0].requestId, retry: true, taskId: 'target-task' },
    ]);
    expect(result.current.hasPendingSteer('改白底')).toBe(false);
  } finally {
    window.removeEventListener('chat:user-steer', listener);
    store.mockRestore();
  }
});

it.each([false, true])('retains input without creating a new task after a closed steer window, attachments=%s', async withAttachments => {
  const restore = vi.fn();
  const options = makeOptions({
    isStreaming: true,
    sendSteer: vi.fn(async () => 'window_closed' as const),
    attachmentSnapshot: snapshot(withAttachments ? [image('参考.png', 'https://cdn.example.com/original.png')] : []),
    detachAttachmentsForSubmission: vi.fn(() => ({ restore })),
  });
  const { result } = renderHook(() => useInputSubmission(options));
  await act(() => result.current.handleSubmit());
  expect(options.handleChatMessage).not.toHaveBeenCalled();
  expect(options.setSendError).toHaveBeenCalledWith(expect.stringContaining('原任务已关闭'));
  expect(options.clearConfirmedSteer).not.toHaveBeenCalled();
  expect(restore).toHaveBeenCalledTimes(withAttachments ? 1 : 0);
  expect(options.setSendError).not.toHaveBeenCalledWith(expect.stringContaining('送达状态未确认'));
});

import { DraftProvider, useDraftScope, useDraftState } from '../../../../hooks/useDraftSlot';
import { useTurnSkillSelection } from '../useTurnSkillSelection';
import { getAvailableSkills, type SkillSummary } from '../../../../services/skills';
import { useChatAttachments } from '../../attachments/useChatAttachments';
import type { ReactNode } from 'react';

vi.mock('../../../../services/skills', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../services/skills')>(), getAvailableSkills: vi.fn(),
}));

function renderEditor(options: Partial<UseInputSubmissionOptions> = {}) {
  let id = options.conversationId === undefined ? 'a' : options.conversationId;
  let actor = 'user';
  const base = makeOptions(options);
  const editor = renderHook(() => {
    const scope = useDraftScope()!;
    const [prompt, setPrompt] = useDraftState('');
    const [notice, setNotice] = useDraftState<string | null>(null, false);
    const [knowledge, selectKnowledge] = useDraftState<string>('');
    const skill = useTurnSkillSelection(id, true);
    const attachments = useChatAttachments();
    const { handleSubmit } = useInputSubmission({
      ...base, conversationId: id, prompt,
      setSendError(value) { setNotice(value); base.setSendError(value); },
      draftSkill: skill.selected ?? undefined,
      attachmentSnapshot: attachments.submissionSnapshot,
      knowledgeRefs: knowledge ? [{ root: { kind: 'object', id: knowledge }, policy: 'latest_saved' }] : [],
    });
    return { handleSubmit, notice, prompt, setPrompt, knowledge, selectKnowledge, skill, attachments, scope };
  }, { wrapper: ({children}: {children: ReactNode}) =>
    <DraftProvider key={actor} conversationId={id}>{children}</DraftProvider> });
  return { ...editor, base, select: (next: string | null, who = actor) => {
    id = next; actor = who; editor.rerender();
  }};
}

describe('scoped editor submission', () => {
  it('isolates a late rejection, preserving the entire original and newer draft separately', async () => {
    let fail!: (error: Error) => void;
    const sending = new Promise<void>((_, reject) => { fail = reject; });
    const handler = vi.fn(() => sending);
    const { result, select } = renderEditor({handleChatMessage: handler});
    const skill = {skill_id: 'orders', revision: 'v1'} as SkillSummary;
    vi.mocked(getAvailableSkills).mockResolvedValue([skill]);
    act(() => {
      result.current.setPrompt('  A原文 ');
      result.current.selectKnowledge('root');
      result.current.skill.select(skill, 'a');
      result.current.attachments.addQuotedImage({url:'https://cdn.example.com/p.png'});
    });
    let pending!: Promise<void>;
    await act(async () => { pending = result.current.handleSubmit(); void result.current.handleSubmit(); });
    expect(handler).toHaveBeenCalledTimes(1);
    expect(result.current.prompt).toBe('');
    expect(result.current.knowledge).toBe('');
    expect(result.current.attachments.attachments).toHaveLength(0);
    act(() => result.current.setPrompt('A新稿'));
    select('b');
    act(() => result.current.setPrompt('B新稿'));
    await act(async () => { fail(new Error('rejected')); await pending; });
    expect(result.current.prompt).toBe('B新稿');
    expect(result.current.notice).toBeNull();
    expect(result.current.scope.saved).toBe(false);
    select('a');
    expect(result.current.prompt).toBe('A新稿');
    expect(result.current.notice).toBeNull();
    expect(result.current.scope.saved).toBe(true);
    act(() => result.current.scope.toggle(false));
    expect(result.current.prompt).toBe('  A原文 ');
    expect(result.current.notice).toBe('未发送，内容已保留。rejected');
    expect(result.current.knowledge).toBe('root');
    expect(result.current.skill.selected).toEqual(skill);
    expect(result.current.attachments.attachments).toHaveLength(1);
    act(() => result.current.scope.toggle(false));
    expect(result.current.prompt).toBe('A新稿');
    expect(result.current.notice).toBeNull();
    select('a','other');
    expect(result.current.prompt).toBe('');
    expect(result.current.scope.saved).toBe(false);
  });

  it('restores a rejected first conversation and ignores callbacks to retired generations', async () => {
    vi.mocked(createConversation).mockRejectedValueOnce(new Error('not created'));
    const { result, base, select } = renderEditor({ conversationId: null });
    act(() => result.current.setPrompt('draft'));
    await act(() => result.current.handleSubmit());
    expect(result.current.prompt).toBe('draft');
    expect(base.handleChatMessage).not.toHaveBeenCalled();
    const stale = result.current.setPrompt;
    vi.mocked(createConversation).mockResolvedValueOnce({id:'c'} as Awaited<ReturnType<typeof createConversation>>);
    await act(() => result.current.handleSubmit());
    select('c');
    expect(result.current.prompt).toBe('');
    select('other');
    act(() => stale('late'));
    expect(result.current.prompt).toBe('');
  });

  it('does not expose unknown requests as drafts or resurrect stale Skill permissions', async () => {
    const handler = vi.fn().mockRejectedValue(new ApiRequestError('NETWORK_ERROR','lost',undefined,undefined,'network','uncertain'));
    const {result, base} = renderEditor({handleChatMessage: handler});
    act(() => result.current.setPrompt('active'));
    await act(() => result.current.handleSubmit());
    expect(result.current.scope.saved).toBe(false);
    expect(result.current.prompt).toBe('');
    vi.mocked(getAvailableSkills).mockResolvedValue([]);
    act(() => {
      result.current.skill.select({skill_id:'old', revision:'v1'} as SkillSummary,'a');
      result.current.setPrompt('active');
    });
    await act(() => result.current.handleSubmit());
    expect(base.setSendError).toHaveBeenCalledWith(expect.stringContaining('失效'));
    expect(handler).toHaveBeenCalledTimes(1);
  });
});

it.each(['unsupported','upload failed','rejected'])('retains the recording on %s', async reason => {
  vi.clearAllMocks();
  vi.mocked(uploadAudio).mockReset();
  const blob = new Blob(['recording']);
  if (reason === 'upload failed') vi.mocked(uploadAudio).mockRejectedValueOnce(new Error('请稍后重试'));
  else vi.mocked(uploadAudio).mockResolvedValueOnce({audio_url:'/audio/recordings/test',duration:3,size:512});
  const options = makeOptions({audioBlob:blob, audioEnabled:reason!=='unsupported', prompt:'',
    handleChatMessage:vi.fn().mockRejectedValue(new Error('rejected'))});
  const {result} = renderHook(() => useInputSubmission(options));
  await act(() => result.current.handleSubmit());
  expect(uploadAudio).toHaveBeenCalledTimes(reason==='unsupported' ? 0 : 1);
  expect(options.handleChatMessage).toHaveBeenCalledTimes(reason==='rejected' ? 1 : 0);
  expect(options.clearRecording).not.toHaveBeenCalled();
  expect(options.setSendError).toHaveBeenCalled();
});

it('does not label a pending receipt as a rejected draft', async () => {
  const {result} = renderEditor({handleChatMessage:vi.fn().mockRejectedValue(
    new ApiRequestError('TIMEOUT','timeout',undefined,undefined,'timeout','uncertain'),
  )});
  act(() => result.current.setPrompt('pending'));
  await act(() => result.current.handleSubmit());
  expect(result.current.notice).toBeNull();
  expect(result.current.prompt).toBe('');
  expect(result.current.scope.saved).toBe(false);
});

describe('one-message image grant', () => {
  const id = 'f1000000-1234-4000-8000-000000000001';
  const row = { id, role: 'assistant', status: 'completed', conversation_id: 'conversation-1',
    created_at:'2026-01-01', content:[{type:'text',text:'稿件一'}] } as const;
  beforeEach(() => {
    useMessageStore.setState({messages:{'conversation-1':[{...row,content:[...row.content]}]},optimisticMessages:new Map()});
  });
  const grant = {items: [2, 4], max_images: 2, max_credits: 60};
  const smart = () => makeOptions({selectedModel: {id:'auto', type:'chat'} as UnifiedModel, permissionMode:'auto'});
  it('keeps an ordinary follow-up separate from the new draft when reopening image authorization', async () => {
    const options = smart();
    const ordinary = '把刚才第二个方案原样保存好，先别出图';
    const generate = '用刚保存的第二稿和原图生成一张1K图';
    function Composer() {
      const [prompt, setPrompt] = useDraftState('');
      const submit = useInputSubmission({ ...options, prompt });
      return <>
        <textarea name="chat-input" value={prompt} onChange={e => setPrompt(e.target.value)} />
        <button onClick={submit.handleSubmit}>发送</button>
        <ImageGrantSend draftId={JSON.stringify([prompt, submit.grantSource])}
          enabled={submit.canGrantImage || submit.waitingForSource}
          waitingForSource={submit.waitingForSource} onSend={submit.sendWithImageGrant} />
      </>;
    }
    const mount = () => render(<DraftProvider conversationId="conversation-1"><Composer /></DraftProvider>);
    const first = mount();
    fireEvent.input(screen.getByRole('textbox'), {target: {value: ordinary}});
    await act(async () => { fireEvent.click(screen.getByText('发送')); });
    expect(options.handleChatMessage).toHaveBeenCalledExactlyOnceWith(ordinary, options.conversationId, null, null);
    expect(screen.getByRole('textbox')).toHaveValue('');
    first.unmount();
    mount();
    const editor = screen.getByRole('textbox');
    fireEvent.input(editor, {target: {value: generate}});
    fireEvent.click(screen.getByText('本条授权生图'));
    expect(editor).toHaveValue(generate);
    expect(options.handleChatMessage).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByLabelText('指定稿号，每稿一张'), {target: {value: '2'}});
    fireEvent.change(screen.getByLabelText('总积分上限'), {target: {value: '10'}});
    await act(async () => { fireEvent.click(screen.getByText('授权生图并发送')); });
    expect(options.handleChatMessage).toHaveBeenCalledTimes(2);
    expect(options.handleChatMessage).toHaveBeenLastCalledWith(generate, options.conversationId, null, null,
      {image_grant: {source_message_id: id, items: [2], max_images: 1, max_credits: 10}}, [], undefined);
    expect(editor).toHaveValue('');
  });
  it('blocks a stale grant if a newer answer arrives before dispatch', async () => {
    const options = smart();
    const {result} = renderHook(() => useInputSubmission(options));
    const send = result.current.sendWithImageGrant;
    act(() => useMessageStore.setState({messages:{'conversation-1':[{...row,content:[...row.content],id:crypto.randomUUID()}]}}));
    await act(() => send(grant));
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(options.setSendError).toHaveBeenCalledWith(expect.stringContaining('出稿'));
  });
  it('uses HTTP params only for the grant send', async () => {
    const options = smart();
    const {result} = renderHook(() => useInputSubmission(options));
    await act(() => result.current.sendWithImageGrant(grant));
    expect(options.handleChatMessage).toHaveBeenCalledWith(options.prompt, options.conversationId, null, null, {image_grant: {...grant,source_message_id:id}}, [], undefined);
    await act(() => result.current.handleSubmit());
    expect(options.handleChatMessage).toHaveBeenLastCalledWith(options.prompt, options.conversationId, null, null);
  });
  it.each([{isStreaming:true}, {hasPendingSteer:()=>true}])('blocks grants instead of falling back to steer %o', async state => {
    const options = {...smart(), ...state};
    const {result} = renderHook(() => useInputSubmission(options));
    expect(result.current.canGrantImage).toBe(false);
    await act(() => result.current.sendWithImageGrant({...grant,items:[]}));
    expect(options.sendSteer).not.toHaveBeenCalled();
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    await act(() => result.current.handleSubmit());
    expect(options.sendSteer).toHaveBeenCalledExactlyOnceWith(options.prompt);
  });
  it('rechecks streaming on click and only delegates over HTTP when idle', async () => {
    const options = smart();
    const {result} = renderHook(() => useInputSubmission(options));
    const delegated = {...grant,items:[]};
    const initial = useMessageStore.getState().streamingMessages;
    try {
      act(() => useMessageStore.setState({streamingMessages:new Map([['conversation-1','task']])}));
      await act(() => result.current.sendWithImageGrant(delegated));
      expect(options.handleChatMessage).not.toHaveBeenCalled();
      expect(options.sendSteer).not.toHaveBeenCalled();
    } finally {
      act(() => useMessageStore.setState({streamingMessages:initial}));
    }
    await act(() => result.current.sendWithImageGrant(delegated));
    expect(options.handleChatMessage).toHaveBeenCalledWith(options.prompt, options.conversationId,
      null, null, {image_grant:{...delegated,source_message_id:id}}, [], undefined);
  });
  it.each([
    {permissionMode:'plan'}, {isEcomMode:true}, {smartSubMode:'image-i2i'},
    {smartSubMode:'image-t2i'}, {hasImages:true}, {hasFiles:true},
    {recording:true}, {conversationId:null}, {isUploading:true}, {skillScopeBlocked:true},
  ])('does not dispatch a grant outside ordinary text chat %o', async overrides => {
    const options = {...smart(), ...overrides};
    const {result} = renderHook(() => useInputSubmission(options));
    expect(result.current.canGrantImage).toBe(false);
    await act(() => result.current.sendWithImageGrant(grant));
    expect(options.handleChatMessage).not.toHaveBeenCalled();
    expect(options.sendSteer).not.toHaveBeenCalled();
    expect(options.handleImageGeneration).not.toHaveBeenCalled();
  });
});
