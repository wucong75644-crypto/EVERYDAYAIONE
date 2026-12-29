import { useEffect } from 'react';
import { toast } from 'react-hot-toast';
import { useMessageStore } from '../../../stores/useMessageStore';
import { logger } from '../../../utils/logger';
import type { AttachmentSubmissionSnapshot } from '../attachments/ChatAttachment.types';
import type { ImageInputInfo } from '../../../services/messageSender';

interface ReplacementRequest {
  conversationId: string;
  text: string;
  selection: { proposal_id: string; version: number; content_sha256: string; message_id: string };
  sent?: Promise<void>;
}

export function requestSkillReplacement(conversationId: string, text: string, selection: ReplacementRequest['selection']) {
  const detail: ReplacementRequest = { conversationId, text, selection };
  window.dispatchEvent(new CustomEvent('chat:replace-skill', { detail }));
  if (!detail.sent) throw new Error('当前会话不可用，请返回原会话重试。');
  return detail.sent;
}

interface UseInputExternalEventsOptions {
  conversationId: string | null;
  prompt: string;
  attachmentSnapshot: AttachmentSubmissionSnapshot;
  handleImageGeneration: (
    conversationId: string,
    prompt: string,
    images?: string[] | ImageInputInfo[] | null,
    params?: Record<string, unknown> | null,
  ) => Promise<void>;
  handleChatMessage: (content: string, conversationId: string, images?: null, files?: null,
    params?: Record<string, unknown>) => Promise<void>;
}

export function useInputExternalEvents(options: UseInputExternalEventsOptions) {
  const {
    attachmentSnapshot, conversationId, handleChatMessage, handleImageGeneration, prompt,
  } = options;
  useEffect(() => {
    const handler = async (event: Event) => {
      const { images: eventImages, conversationId } = (event as CustomEvent).detail || {};
      if (!eventImages || !conversationId) return;
      try {
        const attachmentImages = attachmentSnapshot.imageInputs;
        const imageUrls = attachmentImages.map((image) => image.url);
        await handleImageGeneration(
          conversationId,
          prompt || '电商主图生成',
          attachmentImages,
          {
            generation_type_override: 'image_ecom',
            image_task_meta: eventImages,
            num_images: eventImages.length,
            product_image_urls: imageUrls,
            style_ref_urls: [],
          },
        );
      } catch (error) {
        logger.error('inputArea', '电商图生成失败', error);
        toast.error('图片生成失败，请重试');
      }
    };
    window.addEventListener('ecom:confirm-generate', handler);
    return () => window.removeEventListener('ecom:confirm-generate', handler);
  }, [attachmentSnapshot, handleImageGeneration, prompt]);

  useEffect(() => {
    const handler = async (event: Event) => {
      const text = (event as CustomEvent<{ text: string }>).detail?.text;
      if (!text || !conversationId) return;
      useMessageStore.getState().clearSuggestions(conversationId);
      window.dispatchEvent(new Event('chat:scroll-to-bottom'));
      try {
        await handleChatMessage(text, conversationId);
      } catch (error) {
        logger.error('inputArea', '发送建议失败', error);
      }
    };
    const createSkill = async (event: Event) => {
      const source = (event as CustomEvent).detail;
      if (!conversationId || source?.conversationId !== conversationId || !source.messageId) return;
      try {
        await handleChatMessage('把这条回复整理成可编辑的 Skill 候选。', conversationId, null, null,
          { skill_draft_source_message_id: source.messageId });
      } catch (error) {
        logger.error('inputArea', '发起 Skill 整理失败', error);
        toast.error('未能发起整理，请重试');
      }
    };
    const replaceSkill = (event: Event) => {
      const request = (event as CustomEvent<ReplacementRequest>).detail;
      if (!conversationId || request?.conversationId !== conversationId || request.sent || !request.text?.trim()) return;
      const selection = request.selection;
      if (!selection?.proposal_id || !selection.message_id || !selection.content_sha256 || !selection.version) return;
      request.sent = handleChatMessage(request.text, conversationId, null, null, { skill_draft_replacement: selection });
    };
    window.addEventListener('chat:replace-skill', replaceSkill);
    window.addEventListener('chat:create-skill', createSkill);
    window.addEventListener('chat:send-suggestion', handler);
    return () => {
      window.removeEventListener('chat:replace-skill', replaceSkill);
      window.removeEventListener('chat:create-skill', createSkill);
      window.removeEventListener('chat:send-suggestion', handler);
    };
  }, [conversationId, handleChatMessage]);
}
