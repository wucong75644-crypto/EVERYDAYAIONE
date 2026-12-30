/**
 * 统一媒体消息处理 Hook
 *
 * 合并图片/视频处理器，使用统一的 sendMessage API
 */

import { useDraftScope } from '../useDraftSlot';
import { sameOwner } from '../../services/sendReceipts';
import { ApiRequestError } from '../../services/api';
import { type UnifiedModel } from '../../constants/models';
import { type Message } from '../../stores/useMessageStore';
import {
  sendMessage,
  createTextContent,
  createTextWithImages,
  type GenerationType,
  type ImageInputInfo,
} from '../../services/messageSender';
import { useWebSocketContext } from '../../contexts/WebSocketContext';
import { logger } from '../../utils/logger';
import type { SkillSelection, SkillTaskMode } from '../../services/skills';

export type MediaType = 'image' | 'video';

interface UseMediaMessageHandlerParams {
  type: MediaType;
  selectedModel: UnifiedModel;

  // 图片参数
  aspectRatio?: string;
  outputFormat?: string;
  taobaoMainImage?: boolean;
  resolution?: string;
  numImages?: number;

  // 视频参数
  videoFrames?: string;
  videoAspectRatio?: string;
  removeWatermark?: boolean;

  // 回调
  onMessagePending: (message: Message) => void;
  onMessageSent: (aiMessage?: Message | null) => void;
  onMediaTaskSubmitted?: () => void;
}

export function useMediaMessageHandler(params: UseMediaMessageHandlerParams) {
  const {
    type,
    selectedModel,
    aspectRatio,
    resolution,
    outputFormat,
    taobaoMainImage,
    numImages,
    videoFrames,
    videoAspectRatio,
    removeWatermark,
    onMessagePending,
  } = params;

  // 获取 WebSocket 订阅/取消订阅函数
  const { subscribeTaskWithMapping, unsubscribeTask } = useWebSocketContext();

  const owner = useDraftScope()?.owner;
  const handleMediaGeneration = async (
    conversationId: string,
    prompt: string,
    images: string[] | ImageInputInfo[] | null = null,
    extraParams: Record<string, unknown> | null = null,
    selectedSkill?: SkillSelection,
    skillTaskMode?: SkillTaskMode,
  ) => {
    try {
      if (owner && !sameOwner(owner)) throw new ApiRequestError('SESSION_CHANGED', '账号或组织已切换，请重新核对。', 403);
      // 构建 content
      const content = images?.length
        ? createTextWithImages(prompt, images)
        : createTextContent(prompt);

      // 立即触发侧边栏乐观更新（不等待 API 返回）
      onMessagePending({
        id: 'temp-' + Date.now(),
        conversation_id: conversationId,
        role: 'user',
        content,
        status: 'completed',
        created_at: new Date().toISOString(),
      } as Message);

      // 构建类型特定参数（使用下划线命名匹配后端）
      const mediaParams: Record<string, unknown> = {};

      if (type === 'image') {
        mediaParams.aspect_ratio = aspectRatio ?? '1:1';
        mediaParams.resolution = resolution;
        mediaParams.output_format = outputFormat;
        mediaParams.num_images = numImages ?? 1;
        if (taobaoMainImage && mediaParams.aspect_ratio === '1:1') {
          mediaParams.taobao_main_image = true;
        }
      } else if (type === 'video') {
        mediaParams.n_frames = videoFrames;
        mediaParams.aspect_ratio = videoAspectRatio;
        mediaParams.remove_watermark = removeWatermark;
      }

      // 电商图模式覆盖 generationType
      const genType = extraParams?.generation_type_override
        ? String(extraParams.generation_type_override)
        : type;
      const cleanExtra = { ...extraParams };
      delete cleanExtra.generation_type_override;

      // 调用统一发送器
      await sendMessage({
        expectedOwner: owner,
        conversationId,
        content,
        generationType: genType as GenerationType,
        model: selectedModel.id,
        params: { ...mediaParams, ...cleanExtra },
        ...(selectedSkill ? { selectedSkill } : {}),
        ...(skillTaskMode ? { skillTaskMode } : {}),
        subscribeTask: subscribeTaskWithMapping,
        unsubscribeTask, // 🔥 传入取消订阅函数
      });

      // 注意：onMessageSent 现在由 WebSocketContext 处理
      // WebSocket 推送会触发相应的状态更新

    } catch (error) {
      logger.error('mediaHandler', 'Media generation failed', error);
      throw error;
    }
  };

  return { handleMediaGeneration };
}
