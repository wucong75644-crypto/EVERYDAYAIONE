import { sendOwner } from '../../../services/sendReceipts';
import type { AudioPart, TextQuote } from '../../../types/message';
import { useDraftScope } from '../../../hooks/useDraftSlot';
import { getAvailableSkills, type SkillSummary } from '../../../services/skills';
import type { KnowledgeReference } from '../../../services/knowledgeReferences';
import { useCallback, useRef, type Dispatch, type SetStateAction } from 'react';
import { toast } from 'react-hot-toast';
import { uploadAudio } from '../../../services/audio';
import type { SkillSelection, SkillTaskMode } from '../../../services/skills';
import { ApiRequestError } from '../../../services/api';
import { createConversation, type ChatSettings } from '../../../services/conversation';
import type { ModelType, UnifiedModel } from '../../../constants/models';
import type { ImageInputInfo, OrderedAttachmentInput } from '../../../services/messageSender';
import type { Message } from '../../../stores/useMessageStore';
import { logger } from '../../../utils/logger';
import type {
  AttachmentDraftTransaction,
  AttachmentSubmissionSnapshot,
} from '../attachments/ChatAttachment.types';

import type { SteerAttachment, SteerReceipt } from './useInputTaskControls';

export interface UseInputSubmissionOptions {
  knowledgeRefs?: KnowledgeReference[];
  draftSkill?: SkillSummary;
  actorCurrent?: () => boolean;
  takeSelectedSkill?: () => SkillSelection | undefined;
  hasSkillIntent?: boolean;
  skillTaskMode?: SkillTaskMode;
  skillScopeBlocked?: boolean;
  conversationId: string | null;
  selectedModel: UnifiedModel;
  prompt: string;
  clearPromptForSubmission: () => void;
  restorePromptAfterRejection: (submittedPrompt: string) => void;
  audioBlob: Blob | null;
  audioEnabled?: boolean;
  recording?: boolean;
  quote?: TextQuote | null;
  clearRecording: () => void;
  isSubmitting: boolean;
  setIsSubmitting: Dispatch<SetStateAction<boolean>>;
  setUploadError: Dispatch<SetStateAction<string | null>>;
  setSendError: Dispatch<SetStateAction<string | null>>;
  buildChatSettingsPayload: () => ChatSettings;
  onConversationCreated: (id: string, title: string) => void;
  onMessageSent: (message?: Message | null) => void;
  handleChatMessage: (
    content: string,
    conversationId: string,
    images?: string[] | ImageInputInfo[] | null,
    files?: Array<{ url: string; name: string; mime_type: string; size: number; workspace_path?: string }> | null,
    extraParams?: Record<string, unknown> | null,
    orderedAttachments?: OrderedAttachmentInput[] | null,
    selectedSkill?: SkillSelection,
    recording?: {part: AudioPart; blob: Blob},
    quote?: TextQuote,
  ) => Promise<void>;
  handleImageGeneration: (
    conversationId: string,
    prompt: string,
    images?: string[] | ImageInputInfo[] | null,
    params?: Record<string, unknown> | null,
    selectedSkill?: SkillSelection,
    skillTaskMode?: SkillTaskMode,
  ) => Promise<void>;
  handleVideoGeneration: (
    conversationId: string,
    prompt: string,
    images?: string[] | ImageInputInfo[] | null,
    params?: Record<string, unknown> | null,
    selectedSkill?: SkillSelection,
    skillTaskMode?: SkillTaskMode,
  ) => Promise<void>;
  isEcomMode: boolean;
  effectiveModelType: ModelType;
  smartSubMode: string;
  isStreaming: boolean;
  sendSteer: (message: string, attachments?: SteerAttachment[]) => Promise<SteerReceipt> | null;
  hasPendingSteer?: (message: string, attachments?: SteerAttachment[]) => boolean;
  clearConfirmedSteer: (message: string, conversationId: string | null) => void;
  isUploading: boolean;
  hasImages: boolean;
  hasFiles: boolean;
  attachmentSnapshot: AttachmentSubmissionSnapshot;
  getSendButtonState: (isSubmitting: boolean, isUploading: boolean, hasContent: boolean) => { disabled: boolean };
  detachAttachmentsForSubmission: () => AttachmentDraftTransaction;
}

export function useInputSubmission(options: UseInputSubmissionOptions) {
  const draft = useDraftScope();
  const owner = draft?.owner ?? sendOwner();
  const currentConversation = useRef(options.conversationId);
  currentConversation.current = options.conversationId;
  const handleSubmit = useCallback(async () => {
    if (options.skillScopeBlocked || draft?.pending || options.actorCurrent?.() === false) return;
    if (options.recording || options.isSubmitting) return;
    const recording = options.audioBlob;
    if (options.quote && (options.isStreaming || options.effectiveModelType !== 'chat' || options.isEcomMode)) {
      options.setSendError('请等待当前任务完成，在聊天模式下发送原文引用。');
      return;
    }
    if (recording && (!options.audioEnabled || options.effectiveModelType !== 'chat' || options.isEcomMode)) {
      options.setSendError('此模型暂不支持录音，请切换到支持音频的聊天模型或移除录音。');
      return;
    }
    if (recording && options.isStreaming) {
      options.setSendError('当前任务还在运行，录音已保留，请完成后再发送。');
      return;
    }
    const hasAttachments = options.attachmentSnapshot.attachments.length > 0;
    const state = options.getSendButtonState(
      options.isSubmitting,
      options.isUploading,
      !!(recording || options.prompt.trim() || options.hasImages || options.hasFiles || hasAttachments || options.hasSkillIntent),
    );
    if (state.disabled) return;
    const attachments = options.attachmentSnapshot;
    if ((options.effectiveModelType !== 'chat' || options.isEcomMode)
        && attachments.attachments.some(item => item.kind === 'file')) {
      options.setSendError('当前模式无法发送文件，输入已保留。请切换到聊天模式或移除文件。');
      return;
    }
    const hasSubmissionImages = attachments.imageInputs.length > 0;
    if (options.smartSubMode === 'image-i2i' && !hasSubmissionImages) {
      toast.error('图生图模式请先上传参考图片');
      return;
    }
    if (options.smartSubMode === 'image-ecom'
      && options.hasImages
      && attachments.imageInputs.length === 0) {
      toast.error('图片还在上传中，请稍候');
      return;
    }
    if (options.effectiveModelType !== 'chat' && attachments.invalidImages.length > 0) {
      toast.error('图片缺少可用原图地址');
      return;
    }
    if (options.effectiveModelType === 'chat' && attachments.orderedAttachments.length !== attachments.attachments.length) {
      options.setSendError('还有未就绪的附件，请等待上传完成或移除失败项。');
      return;
    }
    const maxImages = options.selectedModel.capabilities?.maxImages;
    if (maxImages && attachments.imageInputs.length > maxImages) {
      toast.error(`最多只能上传 ${maxImages} 张图片`);
      return;
    }

    const message = options.prompt.trim();
    const canSteer = !options.quote && !recording && !options.knowledgeRefs?.length && !options.hasSkillIntent
      && (!hasAttachments || (options.effectiveModelType === 'chat' && !options.isEcomMode));
    const steerAttachments = hasAttachments ? attachments.orderedAttachments.flatMap(item => {
      const path = item.kind === 'image' ? item.image.workspace_path : item.file.workspace_path;
      return path ? [{ kind: item.kind, workspace_path: path }] : [];
    }) : undefined;
    const steerMessage = message || '请将本条附件用于当前任务。';
    if ((message || hasAttachments) && canSteer
        && (options.isStreaming || options.hasPendingSteer?.(steerMessage, steerAttachments))) {
      if (hasAttachments && (steerAttachments?.length !== attachments.attachments.length
          || steerAttachments.length > 16)) {
        options.setSendError('追加素材需要已上传的工作区文件，每次最多 16 个。');
        return;
      }
      const receipt = steerAttachments
        ? options.sendSteer(steerMessage, steerAttachments) : options.sendSteer(steerMessage);
      if (receipt) {
        const transaction = hasAttachments ? options.detachAttachmentsForSubmission() : null;
        let windowClosed = false;
        options.setIsSubmitting(true);
        try {
          const accepted = await receipt;
          windowClosed = accepted === 'window_closed';
          if (accepted !== true) transaction?.restore();
          if (currentConversation.current !== options.conversationId) return;
          if (accepted === true) {
            options.clearConfirmedSteer(message, options.conversationId);
            options.setSendError(null);
          } else if (!windowClosed) {
            options.setSendError('补充要求的送达状态未确认，输入已保留。可重试发送这条补充。');
          } else {
            options.setSendError(null);
          }
        } finally {
          if (currentConversation.current === options.conversationId) options.setIsSubmitting(false);
        }
        // A scoped server receipt proves this input was never enqueued. Use
        // the normal new-message path; unknown receipts keep the original ID.
        if (!windowClosed) return;
      } else if (hasAttachments) {
        options.setSendError('尚未找到可接收素材的当前任务，输入已保留。');
        return;
      }
    }
    const imageInputs = attachments.imageInputs.length ? attachments.imageInputs : null;
    const fileData = attachments.files.length ? attachments.files : null;
    // The provider moves the complete submitted generation out of the editor.
    // The standalone hook still supports controlled field transactions.
    const transaction = draft?.begin();
    if (transaction === null) return;
    const chosen = options.draftSkill;
    const selectedSkill = transaction
      ? chosen && { skill_id: chosen.skill_id, revision: chosen.revision }
      : options.takeSelectedSkill?.();
    const attachmentTransaction = transaction ? null : options.detachAttachmentsForSubmission();
    if (!transaction) {
      options.clearPromptForSubmission();
      options.setIsSubmitting(true);
    }
    let rejected = false;
    window.dispatchEvent(new Event('chat:scroll-to-bottom'));
    try {
      const title = message.slice(0, 20) || (recording ? '语音对话' : '新对话');
      let currentId = options.conversationId;
      if (!currentId) {
        const conversation = await createConversation({
          title,
          model_id: options.selectedModel.id,
          chat_settings: options.buildChatSettingsPayload(),
        }, owner);
        currentId = conversation.id;
        if (options.actorCurrent?.() === false || transaction?.mounted() === false) return;
        if (!transaction || transaction.bind(currentId)) options.onConversationCreated(currentId, title);
      }

      if (transaction && selectedSkill) {
        const catalog = await getAvailableSkills(currentId, options.skillTaskMode, owner);
        if (!catalog.some(skill => skill.skill_id === selectedSkill.skill_id && skill.revision === selectedSkill.revision)) {
          throw new Error('本轮 Skill 已失效，请重新选择或移除。');
        }
        if (options.actorCurrent?.() === false || !transaction.mounted()) return;
      }
      if (options.isEcomMode) {
        const params = { generation_type_override: 'image_ecom' };
        if (selectedSkill || options.skillTaskMode) {
          await options.handleImageGeneration(currentId, message, imageInputs, params, selectedSkill, ...(options.skillTaskMode ? [options.skillTaskMode] as const : []));
        } else {
          await options.handleImageGeneration(currentId, message, imageInputs, params);
        }
      } else if (options.effectiveModelType === 'chat') {
        if (recording || options.quote) {
          const uploaded = recording ? await uploadAudio(recording, owner) : null;
          if (options.actorCurrent?.() === false || transaction?.mounted() === false) return;
          await options.handleChatMessage(message, currentId, imageInputs, fileData,
            options.knowledgeRefs?.length ? { knowledge_refs: options.knowledgeRefs } : null,
            attachments.orderedAttachments, selectedSkill, uploaded && recording ? {
              part: {type: 'audio', url: uploaded.audio_url, duration: uploaded.duration}, blob: recording,
            } : undefined, options.quote ?? undefined);
          if (recording && !transaction) options.clearRecording();
        } else if (options.knowledgeRefs?.length) {
          await options.handleChatMessage(message, currentId, imageInputs, fileData, {knowledge_refs: options.knowledgeRefs}, attachments.orderedAttachments, selectedSkill);
        } else if (selectedSkill) {
          await options.handleChatMessage(message, currentId, imageInputs, fileData,
            null, attachments.orderedAttachments, selectedSkill);
        } else if (attachments.orderedAttachments.length > 0) {
          await options.handleChatMessage(
            message,
            currentId,
            imageInputs,
            fileData,
            null,
            attachments.orderedAttachments,
          );
        } else {
          await options.handleChatMessage(message, currentId, imageInputs, fileData);
        }
      } else if (options.effectiveModelType === 'video') {
        if (selectedSkill || options.skillTaskMode) {
          await options.handleVideoGeneration(currentId, message, imageInputs, null, selectedSkill, ...(options.skillTaskMode ? [options.skillTaskMode] as const : []));
        } else {
          await options.handleVideoGeneration(currentId, message, imageInputs);
        }
      } else {
        if (selectedSkill || options.skillTaskMode) {
          await options.handleImageGeneration(currentId, message, imageInputs, null, selectedSkill, ...(options.skillTaskMode ? [options.skillTaskMode] as const : []));
        } else {
          await options.handleImageGeneration(currentId, message, imageInputs);
        }
      }

    } catch (error) {
      logger.error('inputArea', '发送消息失败', error);
      const disposition = error instanceof ApiRequestError
        ? error.sendDisposition ?? 'rejected'
        : 'rejected';
      rejected = disposition === 'rejected';
      if (options.actorCurrent?.() === false) return;
      if (rejected && !transaction && currentConversation.current === options.conversationId) {
        options.restorePromptAfterRejection(options.prompt);
        attachmentTransaction?.restore();
      }
      if (transaction) {
        if (!rejected) return;
        // This setter belongs to the rejected generation, including when saved offscreen.
        options.setSendError('未发送，内容已保留。' + (error instanceof Error ? error.message : '请检查后重试。'));
        if (transaction.current()) options.onMessageSent(null);
        return;
      }
      const fallbackMessage = disposition === 'uncertain'
        ? '发送状态确认中，请勿重复发送'
        : '发送失败，请重试';
      options.setSendError(error instanceof Error ? error.message : fallbackMessage);
      options.onMessageSent(null);
    } finally {
      if (transaction) {
        transaction.settle(rejected);
      } else if (currentConversation.current === options.conversationId) options.setIsSubmitting(false);
    }
  }, [draft, owner, options]);

  return { handleSubmit };
}
