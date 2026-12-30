import { SteerReceipts } from '../message/SteerReceipts';
import { TextQuotePreview } from '../message/TextQuotePreview';
import { useSubscriptionStore } from '../../../stores/useSubscriptionStore';
import { useDraftScope, useDraftState } from '../../../hooks/useDraftSlot';
import { PendingSendReceipts } from '../message/PendingSendReceipts';
import { chatColumnLayout } from '../message/messageContentLayout';
/**
 * 输入区域组件
 *
 * 统一聊天和图像生成界面，根据选择的模型自动判断功能
 */
import { useState, useEffect, useCallback } from 'react';
// lucide-react icons moved to InputControls (AI button now inside input)
import { createConversation, updateConversation } from '../../../services/conversation';
import { supportsSkillMode, type SkillTaskMode } from '../../../services/skills';
import { isSkillUiEnabled } from '../../../config/featureFlags';
import { useTurnSkillSelection } from './useTurnSkillSelection';
import { useSkillBindings } from './useSkillBindings';
import { useMessageHandlers } from '../../../hooks/useMessageHandlers';
import { useModelSelection } from '../../../hooks/useModelSelection';
import { useAudioRecording } from '../../../hooks/useAudioRecording';
import { useSettingsManager } from '../../../hooks/useSettingsManager';
import { type UnifiedModel, type ModelType } from '../../../constants/models';
import { isSmartModel } from '../../../constants/smartModel';
import { useMessageStore, type Message } from '../../../stores/useMessageStore';
import { useAuthStore } from '../../../stores/useAuthStore';
import { logger } from '../../../utils/logger';
import { useFileMention, type MentionResult } from '../../../hooks/useFileMention';
import type { KnowledgeReference } from '../../../services/knowledgeReferences';
import ConflictAlert from './ConflictAlert';
import InputControls from './InputControls';
import UploadErrorBar from './UploadErrorBar';
import { useInputTaskControls } from './useInputTaskControls';
import ImageGrantSend from './ImageGrantSend';
import { useInputSubmission } from './useInputSubmission';
import { useInputExternalEvents } from './useInputExternalEvents';
import { useInputDraftTransaction } from './useInputDraftTransaction';
import { ECOM_TAB_COMPLETIONS, ECOM_TAB_KEYS_SORTED } from './inputCompletions';
import { useChatAttachmentContext } from '../attachments/ChatAttachmentContext';
import { getPendingConversationSettings, saveConversationSettings } from '../../../utils/conversationSettingsPersistence';

interface InputAreaProps {
  conversationId: string | null;
  /** 当前对话保存的模型 ID（用于恢复模型选择） */
  conversationModelId?: string | null;
  /** 当前对话保存的聊天设置（用于恢复设置） */
  conversationChatSettings?: import('../../../services/conversation').ChatSettings | null;
  onConversationCreated: (id: string, title: string) => void;
  /** 消息开始发送时调用（乐观更新） */
  onMessagePending: (message: Message) => void;
  /** 消息发送完成时调用，传递 AI 回复 */
  onMessageSent: (aiMessage?: Message | null) => void;
  /** 模型变化时调用（同步给父组件，用于重新生成） */
  onModelChange?: (model: UnifiedModel) => void;
  /** 受控 prompt（状态提升到 Chat.tsx，切换工作区视图时不丢失） */
  prompt?: string;
  /** prompt 变更回调 */
  onPromptChange?: (value: string) => void;
  /** 切换工作区视图 */
  onOpenWorkspace?: () => void;
  /** 工作区是否已打开 */
  workspaceOpen?: boolean;
  /** 紧凑模式：工作区打开时取消 max-w 限制 */
  compact?: boolean;
}

export default function InputArea({
  conversationId,
  conversationModelId,
  conversationChatSettings,
  onConversationCreated,
  onMessagePending,
  onMessageSent,
  onModelChange,
  prompt: controlledPrompt,
  onPromptChange: controlledOnPromptChange,
  onOpenWorkspace,
  workspaceOpen = false,
  compact = false,
}: InputAreaProps) {
  // 基础状态 — prompt 支持受控和非受控两种模式（向后兼容）
  const draft = useDraftScope();
  const [internalPrompt, setInternalPrompt] = useDraftState('');
  const prompt = controlledPrompt ?? internalPrompt;
  const setPrompt = controlledOnPromptChange ?? setInternalPrompt;
  const [localSubmitting, setIsSubmitting] = useDraftState(false, false);
  const isSubmitting = localSubmitting || !!draft?.pending;
  const [isPreparingSkillConversation, setIsPreparingSkillConversation] = useState(false);
  const [uploadError, setUploadError] = useDraftState<string | null>(null, false);
  const [sendError, setSendError] = useDraftState<string | null>(null, false);
  // 用户积分（用于禁用积分不足的数量选项）
  const userCredits = useAuthStore((s) => s.user?.credits);
  const settingsUserId = useAuthStore((s) => s.user?.id) ?? 'anonymous';
  // 设置管理 Hook（图像/视频/聊天参数，含智能模式子模式）
  const {
    imageSettings,
    setImageSetting,
    videoSettings,
    setVideoSetting,
    chatSettings,
    setChatSetting,
    saveSettings: handleSaveSettings,
    resetSettings: handleResetSettings,
  } = useSettingsManager(conversationId, conversationChatSettings);

  // 智能模式子模式：从 chatSettings 获取（对话级持久化）
  const smartSubMode = chatSettings.smartSubMode;
  const setSmartSubMode = useCallback((mode: string) => {
    setChatSetting('smartSubMode', mode as import('../../../hooks/useSettingsManager').SmartSubMode);
  }, [setChatSetting]);

  const {
    attachments, submissionSnapshot,
    isUploading, hasImages, hasQuotedImage, hasFiles, uploadError: attachmentUploadError,
    addLocalFiles, addWorkspaceFile, removeAttachment,
    clearImages, detachForSubmission, clearUploadErrors,
  } = useChatAttachmentContext();

  // 音频录制 Hook
  const {
    recordingState,
    audioBlob,
    audioDuration,
    startRecording,
    stopRecording,
    clearRecording,
    error: audioRecordingError,
  } = useAudioRecording();

  // @ 文件提及 Hook
  const fileMention = useFileMention();
  const orgKey = useAuthStore(s => s.currentOrgId);
  const referenceKey = `${settingsUserId}:${orgKey ?? 'personal'}:${conversationId ?? 'new'}`;
  const [knowledgeDraft, setKnowledgeDraft] = useDraftState<Array<{ref: KnowledgeReference; title: string}>>([]);
  const knowledgeRefs = knowledgeDraft.map(x => x.ref);
  const consumeMention = fileMention.consumeMention;
  const closeMention = fileMention.close;
  useEffect(() => {closeMention();}, [referenceKey,closeMention]);
  // 构建当前 chat_settings 快照（创建对话时保存）
  const buildChatSettingsPayload = useCallback(() => ({
    smart_sub_mode: chatSettings.smartSubMode,
    deep_think_mode: chatSettings.deepThinkMode,
    thinking_effort: chatSettings.thinkingEffort,
    temperature: chatSettings.temperature,
    top_p: chatSettings.topP,
    top_k: chatSettings.topK,
    max_output_tokens: chatSettings.maxOutputTokens,
    image_aspect_ratio: imageSettings.aspectRatio,
    image_resolution: imageSettings.resolution,
    image_output_format: imageSettings.outputFormat,
    image_num_images: imageSettings.numImages,
    image_taobao_main_image: imageSettings.taobaoMainImage,
    video_frames: videoSettings.frames,
    video_aspect_ratio: videoSettings.aspectRatio,
    video_remove_watermark: videoSettings.removeWatermark,
  }), [chatSettings, imageSettings, videoSettings]);

  const handleConversationCreated = useCallback((id: string, title: string) => {
    const pending = getPendingConversationSettings(settingsUserId, 'new');
    const settings = pending?.settings ?? buildChatSettingsPayload();
    if (pending || settings.image_taobao_main_image) {
      // Preserve the draft while the new conversation's detail request is loading.
      saveConversationSettings(settingsUserId, id, settings);
    }
    onConversationCreated(id, title);
  }, [settingsUserId, orgKey, referenceKey, buildChatSettingsPayload, onConversationCreated]);

  // 自动保存模型到对话的回调
  const handleAutoSaveModel = useCallback((modelId: string) => {
    if (conversationId) {
      updateConversation(conversationId, { model_id: modelId }).catch((error) => {
        logger.error('inputArea', '保存模型选择失败', error);
      });
    }
  }, [conversationId]);

  const hasWorkspaceImage = attachments.some(
    (item) => item.kind === 'image' && item.source === 'workspace' && item.status === 'ready',
  );
  const {
    selectedModel,
    modelConflict,
    modelJustSwitched,
    availableModels,
    handleUserSelectModel,
    getSendButtonState,
    getEstimatedCredits,
    getModelSelectorLockState,
  } = useModelSelection({
    hasImage: hasImages || hasWorkspaceImage,
    conversationId,
    conversationModelId,
    onAutoSaveModel: handleAutoSaveModel,
  });

  // 统一上传入口：一次传入完整 File[]，由附件控制器分流并分配统一序号。
  // 不能在这里先拆成图片/文件两次调用，否则跨类型的原始选择顺序会丢失。
  // 两条 hook 内部都走 /images/upload 或 /files/upload，P0 后已落 上传/{YYYY-MM}/。
  // 注：必须放在 useModelSelection 之后（依赖 selectedModel.capabilities）
  const handleUnifiedFiles = useCallback(
    (incoming: File[]) => {
      if (incoming.length === 0) return;
      void addLocalFiles(incoming, {
        maxImages: selectedModel.capabilities.maxImages,
        maxImageSizeMB: selectedModel.capabilities.maxFileSize,
        maxFileSizeMB: selectedModel.capabilities.maxPDFSize,
      });
    },
    [addLocalFiles, selectedModel],
  );

  // 实际生效的模型类型：智能模式用子模式，单模型用模型自身类型
  // 电商图模式走专用 EcomImageHandler（和 ImageHandler 同级），不走 ChatHandler
  const isSmart = isSmartModel(selectedModel.id);
  const effectiveModelType: ModelType = isSmart
    ? (smartSubMode.startsWith('image') ? 'image'  // 图生图/文生图/电商图都走 image 路径
      : smartSubMode as ModelType)
    : selectedModel.type;
  // @ 提及选中文件：添加到 workspaceFiles + 用 hook 精准移除 @keyword
  const handleMentionSelect = useCallback((file: MentionResult) => {
    if (file.knowledge_ref) {
      if (effectiveModelType !== 'chat') {setSendError('知识引用仅支持主对话问答，请先切换到聊天模式。');return;}
      const ref = file.knowledge_ref;
      if (knowledgeDraft.length >= 8 && !knowledgeDraft.some(x => x.ref.root.kind === ref.root.kind && x.ref.root.id === ref.root.id)) {
        setSendError('每次最多引用 8 个知识总分支，请先移除一个引用。');return;
      }
      setKnowledgeDraft(current => {
        if (current.length >= 8 || current.some(x => x.ref.root.id === ref.root.id && x.ref.root.kind === ref.root.kind)) return current;
        return [...current, {ref, title: file.name}];
      });
    } else addWorkspaceFile(file);
    // consumeMention 用 hook 内部记录的精准 @ 起始位置做替换，不依赖 lastIndexOf
    setPrompt(consumeMention(prompt));
  }, [addWorkspaceFile, consumeMention, prompt, setPrompt, referenceKey, knowledgeDraft, effectiveModelType, setKnowledgeDraft]);

  const isEcomMode = smartSubMode === 'image-ecom';
  // 切换到非智能模型时重置子模式
  useEffect(() => {
    if (!isSmart) setSmartSubMode('chat');
  }, [isSmart]);

  // 流式状态检测
  const isStreaming = useMessageStore((s) =>
    conversationId ? s.streamingMessages.has(conversationId) : false
  );
  const streamingMessageId = useMessageStore((s) =>
    conversationId ? s.streamingMessages.get(conversationId) ?? null : null
  );
  const skillUiVisible = isSkillUiEnabled();
  const skillTaskMode: SkillTaskMode = effectiveModelType === 'chat' ? 'smart'
    : effectiveModelType === 'video' ? 'video' : isEcomMode ? 'image-ecom'
    : smartSubMode === 'image-i2i' || smartSubMode === 'image-t2i' ? smartSubMode
    : submissionSnapshot.imageInputs.length ? 'image-i2i' : 'image-t2i';
  const turnSkill = useTurnSkillSelection(conversationId, skillUiVisible && !isStreaming, skillTaskMode);
  const skillBindings = useSkillBindings(conversationId, skillUiVisible, skillTaskMode);
  const hasSkillIntent = !!turnSkill.selected || skillBindings.bindings.some(binding => binding.available && supportsSkillMode(binding, skillTaskMode));
  const actorCurrent = () => {
    const auth = useAuthStore.getState();
    return (auth.user?.id ?? 'anonymous') === settingsUserId && auth.currentOrgId === orgKey;
  };
  const ensureSkillConversation = async () => {
    if (conversationId) return conversationId;
    const title = prompt.trim().slice(0, 20) || '新对话';
    setIsPreparingSkillConversation(true);
    try {
      const conversation = await createConversation({
        title, model_id: selectedModel.id, chat_settings: buildChatSettingsPayload(),
      }, draft?.owner);
      if (!actorCurrent() || (draft && !draft.adopt(conversation.id))) throw new Error('会话已切换，请重新选择 Skill。');
      handleConversationCreated(conversation.id, title);
      return conversation.id;
    } finally {
      setIsPreparingSkillConversation(false);
    }
  };

  const { handleStop, handlePause, pauseNotice, sendSteer, hasPendingSteer } = useInputTaskControls({
    conversationId,
    isStreaming,
    streamingMessageId, menuOpen: fileMention.showDropdown,
  });
  // 对话切换时重置提交状态
  useEffect(() => {
    setIsSubmitting(false);
  }, [conversationId]);

  // 同步 selectedModel 给父组件（用于 MessageArea 重新生成）
  useEffect(() => {
    onModelChange?.(selectedModel);
  }, [selectedModel, onModelChange]);

  // 消息处理 Hook
  const { handleChatMessage, handleImageGeneration, handleVideoGeneration } = useMessageHandlers({
    selectedModel,
    aspectRatio: imageSettings.aspectRatio,
    resolution: imageSettings.resolution,
    outputFormat: imageSettings.outputFormat,
    taobaoMainImage: imageSettings.taobaoMainImage,
    numImages: imageSettings.numImages,
    videoFrames: videoSettings.frames,
    videoAspectRatio: videoSettings.aspectRatio,
    removeWatermark: videoSettings.removeWatermark,
    thinkingEffort: chatSettings.thinkingEffort,
    deepThinkMode: chatSettings.deepThinkMode,
    permissionMode: chatSettings.permissionMode,
    temperature: chatSettings.temperature,
    topP: chatSettings.topP,
    topK: chatSettings.topK,
    maxOutputTokens: chatSettings.maxOutputTokens,
    onMessagePending,
    onMessageSent,
  });

  // 同步上传错误（移到 useEffect 避免渲染期间 setState）
  useEffect(() => {
    if (attachmentUploadError && !uploadError) {
      setUploadError(attachmentUploadError);
    }
  }, [attachmentUploadError, uploadError]);

  useEffect(() => {
    if (audioRecordingError && !uploadError) {
      setUploadError(audioRecordingError);
    }
  }, [audioRecordingError, uploadError]);

  const { clearPromptForSubmission, restorePromptAfterRejection, clearConfirmedSteer, quote, clearQuote } = useInputDraftTransaction({
    prompt, setPrompt, conversationId,
  });
  const emptyDraft = !quote && !prompt && !attachments.length && !knowledgeDraft.length && !turnSkill.selected && !audioBlob;
  const audioEnabled = useSubscriptionStore(s => s.modelInfoMap[selectedModel.id]?.audio_input === true)
    && effectiveModelType === 'chat' && !isEcomMode;
  const recording = recordingState === 'recording' || recordingState === 'paused';
  const { handleSubmit, sendWithImageGrant, grantSource, waitingForSource, canGrantImage } = useInputSubmission({
    permissionMode: chatSettings.permissionMode,
    recording, audioEnabled, quote,
    knowledgeRefs: effectiveModelType === 'chat' ? knowledgeRefs : [],
    takeSelectedSkill: turnSkill.take,
    draftSkill: turnSkill.selected ?? undefined,
    actorCurrent,
    hasSkillIntent, skillTaskMode: skillUiVisible && effectiveModelType !== 'chat' ? skillTaskMode : undefined, skillScopeBlocked: skillBindings.blocked,
    conversationId, selectedModel, prompt, clearPromptForSubmission, clearConfirmedSteer,
    restorePromptAfterRejection, audioBlob, clearRecording,
    isSubmitting: isSubmitting || isPreparingSkillConversation, setIsSubmitting, setUploadError, setSendError,
    buildChatSettingsPayload, onConversationCreated: handleConversationCreated, onMessageSent,
    handleChatMessage, handleImageGeneration, handleVideoGeneration,
    isEcomMode, effectiveModelType, smartSubMode, isStreaming, sendSteer, hasPendingSteer,
    isUploading, hasImages, hasFiles,
    attachmentSnapshot: submissionSnapshot,
    getSendButtonState, detachAttachmentsForSubmission: detachForSubmission,
  });

  // 键盘快捷键（Tab 补全用模块级常量 ECOM_TAB_COMPLETIONS / ECOM_TAB_KEYS_SORTED）
  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    // @ 提及键盘导航优先拦截
    if (fileMention.showDropdown) {
      const handled = fileMention.handleKeyDown(e);
      if (handled) {
        // Enter 选中当前高亮项
        if (e.key === 'Enter' && fileMention.results[fileMention.activeIndex]) {
          handleMentionSelect(fileMention.results[fileMention.activeIndex]);
        }
        return;
      }
    }
    // Tab 补全（仅电商图模式，用模块级预排序常量避免重建）
    if (e.key === 'Tab' && isEcomMode && prompt.trim()) {
      e.preventDefault();
      for (const key of ECOM_TAB_KEYS_SORTED) {
        if (prompt.endsWith(key)) {
          setPrompt(prompt.slice(0, -key.length) + ECOM_TAB_COMPLETIONS[key]);
          return;
        }
      }
    }
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSubmit();
    }
  };

  useInputExternalEvents({
    conversationId,
    prompt,
    attachmentSnapshot: submissionSnapshot,
    handleImageGeneration,
    handleChatMessage,
  });

  const anyUploadingState = isUploading;
  const sendButtonState = getSendButtonState(isSubmitting || isPreparingSkillConversation, anyUploadingState, !!(audioBlob || prompt.trim() || attachments.length > 0 || hasSkillIntent));

  // 输入变化时清除发送错误状态 + 隐藏建议
  const handlePromptChange = useCallback((value: string) => {
    setPrompt(value);
    if (sendError) setSendError(null);
    // 用户开始输入时清除建议
    if (value && conversationId) {
      useMessageStore.getState().clearSuggestions(conversationId);
    }
  }, [sendError, conversationId, setPrompt, setSendError]);

  return (
    <div className="bg-surface-card">
      <div className={`${chatColumnLayout(compact)} pb-4`}>
        {conversationId && <SteerReceipts key={conversationId} conversationId={conversationId} running={isStreaming} />}
        {pauseNotice && <div role="status" className="px-3 py-1 text-sm text-text-secondary">{pauseNotice}</div>}
        <PendingSendReceipts conversationId={conversationId} />
        {draft?.saved && <div role="status" className="flex items-center justify-between gap-2 px-3 py-2 text-sm">
          <span>此会话有未发送的草稿</span>
          <button type="button" className="shrink-0 underline" disabled={isSubmitting || isUploading || recording}
            onClick={() => draft.toggle(emptyDraft)}>{emptyDraft ? '恢复原稿' : '保留当前内容并切换草稿'}</button>
        </div>}
        {/* 上传错误提示条 */}
        <UploadErrorBar
          error={uploadError}
          onDismiss={() => {
            setUploadError(null);
            clearUploadErrors();
          }}
        />

        {/* 模型冲突警告条（不显示 requires_image 类型，改用输入框内引导） */}
        <ConflictAlert
          conflict={modelConflict?.type === 'requires_image' ? null : modelConflict}
          onSwitchModel={handleUserSelectModel}
          onRemoveImage={clearImages}
        />

        {quote && <TextQuotePreview quote={quote} onRemove={clearQuote} />}
        {/* 主输入控件 */}
        {effectiveModelType === 'chat' && knowledgeDraft.length > 0 && <div aria-label="已引用知识总分支" className="flex flex-wrap gap-2 px-3 py-2">
          {knowledgeDraft.map(({ref,title}) => <button type="button" key={`${ref.root.kind}:${ref.root.id}`} aria-label={`移除知识引用 ${title}`}
            onClick={() => setKnowledgeDraft(previous => previous.filter(x => x.ref !== ref))}
            className="text-sm border rounded px-2 py-1">◇ {title} ×</button>)}
        </div>}
        {isSmart && effectiveModelType === 'chat' && conversationId && <ImageGrantSend
          key={JSON.stringify([referenceKey, chatSettings.permissionMode])}
          draftId={JSON.stringify([streamingMessageId, prompt, turnSkill.selected?.skill_id, grantSource])}
          waitingForSource={waitingForSource}
          enabled={canGrantImage || waitingForSource}
          onSend={sendWithImageGrant}
        />}
        <InputControls
          skillBindingsState={skillBindings}
          skillSelector={skillUiVisible ? {
            taskMode: skillTaskMode,
            conversationId, ensureConversation: ensureSkillConversation,
            selected: turnSkill.selected, disabled: isSubmitting || isStreaming,
            onSelect: turnSkill.select,
          } : undefined}
          prompt={prompt}
          onPromptChange={handlePromptChange}
          onSubmit={handleSubmit}
          sendError={sendError}
          audioEnabled={audioEnabled}
          onKeyDown={handleKeyDown}
          isSubmitting={isSubmitting}
          sendButtonDisabled={sendButtonState.disabled || recording || (!!audioBlob && !audioEnabled)}
          sendButtonTooltip={sendButtonState.tooltip}
          selectedModel={selectedModel}
          availableModels={availableModels}
          modelSelectorLocked={getModelSelectorLockState(isUploading).locked}
          modelSelectorLockTooltip={getModelSelectorLockState(isUploading).tooltip}
          onSelectModel={handleUserSelectModel}
          estimatedCredits={getEstimatedCredits(imageSettings.resolution)}
          creditsHighlight={modelJustSwitched}
          aspectRatio={imageSettings.aspectRatio}
          onAspectRatioChange={(v) => setImageSetting('aspectRatio', v)}
          resolution={imageSettings.resolution}
          onResolutionChange={(v) => setImageSetting('resolution', v)}
          outputFormat={imageSettings.outputFormat}
          onOutputFormatChange={(v) => setImageSetting('outputFormat', v)}
          taobaoMainImage={imageSettings.taobaoMainImage}
          onTaobaoMainImageChange={(v) => setImageSetting('taobaoMainImage', v)}
          numImages={imageSettings.numImages}
          onNumImagesChange={(v) => setImageSetting('numImages', v)}
          userCredits={userCredits}
          videoFrames={videoSettings.frames}
          onVideoFramesChange={(v) => setVideoSetting('frames', v)}
          videoAspectRatio={videoSettings.aspectRatio}
          onVideoAspectRatioChange={(v) => setVideoSetting('aspectRatio', v)}
          removeWatermark={videoSettings.removeWatermark}
          onRemoveWatermarkChange={(v) => setVideoSetting('removeWatermark', v)}
          thinkingEffort={chatSettings.thinkingEffort}
          onThinkingEffortChange={(v) => setChatSetting('thinkingEffort', v)}
          deepThinkMode={chatSettings.deepThinkMode}
          onDeepThinkModeChange={(v) => setChatSetting('deepThinkMode', v)}
          permissionMode={chatSettings.permissionMode}
          onPermissionModeChange={(v) => setChatSetting('permissionMode', v)}
          temperature={chatSettings.temperature}
          onTemperatureChange={(v) => setChatSetting('temperature', v)}
          topP={chatSettings.topP}
          onTopPChange={(v) => setChatSetting('topP', v)}
          topK={chatSettings.topK}
          onTopKChange={(v) => setChatSetting('topK', v)}
          maxOutputTokens={chatSettings.maxOutputTokens}
          onMaxOutputTokensChange={(v) => setChatSetting('maxOutputTokens', v)}
          onSaveSettings={handleSaveSettings}
          onResetSettings={handleResetSettings}
          attachments={attachments}
          onRemoveAttachment={removeAttachment}
          onOpenWorkspace={onOpenWorkspace}
          onUnifiedFiles={handleUnifiedFiles}
          workspaceOpen={workspaceOpen}
          recordingState={recordingState}
          audioBlob={audioBlob}
          audioDuration={audioDuration}
          onStartRecording={startRecording}
          onStopRecording={stopRecording}
          onClearRecording={clearRecording}
          requiresImageUpload={modelConflict?.type === 'requires_image'}
          hasQuotedImage={hasQuotedImage}
          isStreaming={isStreaming}
          onStop={handleStop}
          onPause={handlePause}
          effectiveModelType={effectiveModelType}
          smartSubMode={isSmart ? smartSubMode : undefined}
          onSmartSubModeChange={isSmart ? setSmartSubMode : undefined}
          isEnhancing={false}
          onEnhancePrompt={undefined /* v2: 表单提交替代 AI 按钮 */}
          mentionDropdownVisible={fileMention.showDropdown}
          mentionResults={fileMention.results}
          mentionActiveIndex={fileMention.activeIndex}
          mentionLoading={fileMention.loading}
          onMentionSelect={handleMentionSelect}
          onMentionHover={(index: number) => fileMention.setActiveIndex(index)}
          onMentionInputChange={fileMention.handleInputChange}
        />
      </div>
    </div>
  );
}
