import { act, renderHook } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { createAttachmentSubmissionSnapshot } from '../../attachments/attachmentSubmission';
import { requestSkillReplacement, useInputExternalEvents } from '../useInputExternalEvents';

describe('useInputExternalEvents', () => {
  it('外部电商生成事件使用统一快照中的工作区原图', async () => {
    const handleImageGeneration = vi.fn(async () => undefined);
    const attachmentSnapshot = createAttachmentSubmissionSnapshot([{
      id: 'workspace:product', sourceId: 'product.png', kind: 'image', source: 'workspace',
      status: 'ready', name: 'product.png', previewUrl: 'https://cdn.example.com/thumb.webp',
      originalUrl: 'https://cdn.example.com/product.png', mimeType: 'image/png', size: 10,
    }]);
    renderHook(() => useInputExternalEvents({
      conversationId: 'conversation-1', prompt: '生成主图', attachmentSnapshot,
      handleImageGeneration, handleChatMessage: vi.fn(async () => undefined),
    }));

    await act(async () => window.dispatchEvent(new CustomEvent('ecom:confirm-generate', {
      detail: { images: [{ id: 'task-1' }], conversationId: 'conversation-1' },
    })));

    expect(handleImageGeneration).toHaveBeenCalledWith(
      'conversation-1', '生成主图', [expect.objectContaining({
        url: 'https://cdn.example.com/product.png',
        original_url: 'https://cdn.example.com/product.png',
        name: 'product.png',
      })],
      expect.objectContaining({
        product_image_urls: ['https://cdn.example.com/product.png'],
      }),
    );
  });

  it('建议事件使用当前对话发送文本', async () => {
    const handleChatMessage = vi.fn(async () => undefined);
    renderHook(() => useInputExternalEvents({
      conversationId: 'conversation-1', prompt: '',
      attachmentSnapshot: createAttachmentSubmissionSnapshot([]),
      handleImageGeneration: vi.fn(async () => undefined), handleChatMessage,
    }));

    await act(async () => window.dispatchEvent(new CustomEvent('chat:send-suggestion', {
      detail: { text: '继续完善' },
    })));

    expect(handleChatMessage).toHaveBeenCalledWith('继续完善', 'conversation-1');
  });
});

it('整理回复只携带本会话来源，不发授权语句或内部工具指令', async () => {
  const handleChatMessage = vi.fn(async () => undefined);
  renderHook(() => useInputExternalEvents({
    conversationId: 'active', prompt: '',
    attachmentSnapshot: createAttachmentSubmissionSnapshot([]),
    handleImageGeneration: vi.fn(async () => undefined), handleChatMessage,
  }));
  for (const conversationId of ['other', 'active']) {
    await act(async () => window.dispatchEvent(new CustomEvent('chat:create-skill', {
      detail: { messageId: 'reply-b', conversationId, text: '同意发布' },
    })));
  }
  expect(handleChatMessage).toHaveBeenCalledTimes(1);
  expect(handleChatMessage).toHaveBeenCalledWith('把这条回复整理成可编辑的 Skill 候选。', 'active',
    null, null, { skill_draft_source_message_id: 'reply-b' });
});

it('sends a replacement once in the active conversation with no quote or draft attachments', async () => {
  const handleChatMessage = vi.fn(async () => undefined);
  const options = { conversationId: 'c', prompt: '未发送的选文',
    attachmentSnapshot: createAttachmentSubmissionSnapshot([]), handleImageGeneration: vi.fn(), handleChatMessage };
  renderHook(() => useInputExternalEvents(options));
  renderHook(() => useInputExternalEvents(options));
  const selection = { proposal_id: 'A', version: 3, content_sha256: 'a'.repeat(64), message_id: 'm' };
  expect(() => requestSkillReplacement('other', '改稿', selection)).toThrow();
  await requestSkillReplacement('c', ' 修改要求 ', selection);
  expect(handleChatMessage).toHaveBeenCalledExactlyOnceWith(' 修改要求 ', 'c', null, null, { skill_draft_replacement: selection });
});
