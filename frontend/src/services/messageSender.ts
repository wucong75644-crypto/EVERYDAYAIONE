import { checkSend, pendingReply, registerSend, releaseUnconfirmedSend, sameOwner, sendOwner, settleSend } from './sendReceipts';
import { startChatTiming, acceptChatTiming } from '../utils/chatTiming';
/**
 * 统一消息发送器
 *
 * 简化设计：
 * 1. 单一入口：所有消息类型（chat/image/video）通过 sendMessage()
 * 2. 乐观更新：添加占位消息，后端确认后替换 ID
 * 3. WebSocket：完成通知由 WebSocketContext 处理
 *
 * 状态流转：
 * OPTIMISTIC (乐观更新) → PENDING (后端确认) → STREAMING/PROCESSING → COMPLETED
 */

import { ApiRequestError, request, toApiRequestError } from './api';
import { useMessageStore, type ContentPart, type Message } from '../stores/useMessageStore';
import { logger } from '../utils/logger';
import { pickOriginalImageUrl, toOriginalImageUrl } from '../utils/imageUrlRules';
import type { SkillSelection, SkillTaskMode } from './skills';
import {
  applyOptimisticUpdate,
  processApiResponse,
  rollbackOnError,
  getSendFailureDisposition,
  type MessageSendResponse,
  type GenerationType,
  type MessageOperation,
  type SendContext,
  type SendOptions,
} from './messageSendLifecycle';

export type { GenerationType, MessageOperation, SendOptions } from './messageSendLifecycle';

const RETRY_DELAYS_MS = [500, 1500] as const;

// ============================================================
// 类型定义
// ============================================================

/** API 请求格式 */
interface GenerateRequest {
  knowledge_refs?: import('./knowledgeReferences').KnowledgeReference[];
  selected_skill?: SkillSelection;
  skill_task_mode?: SkillTaskMode;
  operation: MessageOperation;
  content: ContentPart[];
  generation_type?: GenerationType;
  model?: string;
  params?: Record<string, unknown>;
  original_message_id?: string;
  client_request_id: string;
  created_at?: string;
  assistant_message_id?: string;
}

/** Phase 1: 乐观更新 — 创建用户消息 + 助手占位符 */
/**
 * 统一消息发送
 *
 * 使用方式：
 * ```ts
 * await sendMessage({
 *   conversationId: 'xxx',
 *   content: [{ type: 'text', text: 'Hello' }],
 *   generationType: 'chat',
 *   subscribeTask: (taskId) => ws.subscribe(taskId),
 * });
 * ```
 */
export async function sendMessage(options: SendOptions): Promise<string> {
  const { conversationId, content, generationType, model, params,
    operation = 'send', originalMessageId, subscribeTask } = options;

  const ordinary = operation === 'send' && (!generationType || generationType === 'chat');
  const owner = options.expectedOwner ?? sendOwner();
  if (!sameOwner(owner)) throw new ApiRequestError('SESSION_CHANGED', '账号或组织已切换，请重新核对。', 403);
  if (operation !== 'send' && originalMessageId) {
    const prior = pendingReply(conversationId, originalMessageId);
    if (prior) {
      if (await checkSend(prior, options)) return prior.clientTaskId;
      throw new ApiRequestError('REPLY_UNCONFIRMED', '原请求待核实，请核对送达状态，未重复提交。', 409);
    }
  }
  // 生成上下文 ID 和时间戳
  const now = new Date();
  const identifiers = options.identifiers;
  const ctx: SendContext = {
    clientRequestId: identifiers?.clientRequestId ?? crypto.randomUUID(),
    userMessageId: identifiers?.userMessageId ?? crypto.randomUUID(),
    assistantMessageId: identifiers?.assistantMessageId ?? (
      (operation === 'retry' || operation === 'regenerate_single') && originalMessageId
        ? originalMessageId
        : crypto.randomUUID()
    ),
    clientTaskId: identifiers?.clientTaskId ?? crypto.randomUUID(),
    now,
    placeholderCreatedAt: new Date(now.getTime() + 1).toISOString(),
  };
  if ((operation === 'retry' || operation === 'regenerate_single') && originalMessageId) {
    const original = useMessageStore.getState().getMessage(originalMessageId);
    if (original) ctx.originalAssistant = structuredClone(original);
  }

  logger.info('messageSender', 'sending message', {
    conversationId, operation, generationType,
    clientRequestId: ctx.clientRequestId, clientTaskId: ctx.clientTaskId,
  });

  if (generationType === 'chat' || generationType === undefined) startChatTiming(ctx.assistantMessageId, ctx.clientTaskId);

  // Phase 1: 乐观更新
  applyOptimisticUpdate(options, ctx);

  // Phase 1.5: 提前订阅（在发送请求前）
  if (subscribeTask) {
    subscribeTask(ctx.clientTaskId, conversationId);
    logger.info('messageSender', 'pre-subscribed to task', { clientTaskId: ctx.clientTaskId });
  }

  const key = ordinary || operation !== 'send'
    ? registerSend(conversationId, ctx, owner, operation !== 'send' ? originalMessageId : undefined)
    : null;
  try {
    // Phase 2: 调用后端 API
    const config: GenerateRequestConfig = {
      url: `/conversations/${conversationId}/messages/generate`,
      method: 'POST',
      timeout: 60000,
      headers: { 'Idempotency-Key': ctx.clientRequestId },
      data: {
        ...(options.knowledgeRefs?.length ? {knowledge_refs: options.knowledgeRefs} : {}),
        operation, content, generation_type: generationType,
        model, params, original_message_id: originalMessageId,
        ...(options.selectedSkill ? { selected_skill: options.selectedSkill } : {}),
        ...(options.skillTaskMode ? { skill_task_mode: options.skillTaskMode } : {}),
        client_request_id: ctx.clientRequestId,
        client_task_id: ctx.clientTaskId,
        created_at: ctx.now.toISOString(),
        assistant_message_id: ctx.assistantMessageId,
        placeholder_created_at: ctx.placeholderCreatedAt,
      } as GenerateRequest,
    };
    const response = key
      ? await request<MessageSendResponse>({ ...config, expectedOwner: owner })
      : await requestWithIdempotentRetry(options.expectedOwner ? { ...config, expectedOwner: owner } : config);
    if ((key || options.expectedOwner) && !sameOwner(owner)) {
      if (key) settleSend(key);
      return ctx.clientTaskId;
    }

    logger.info('messageSender', 'API response received', {
      kind: response.kind || 'generation',
      taskId: response.task_id,
      userMessageId: response.kind === 'control' ? undefined : response.user_message?.id,
      assistantMessageId: response.kind === 'control'
        ? response.assistant_message_id
        : response.assistant_message.id,
    });

    acceptChatTiming(ctx.assistantMessageId, response.task_id, response.kind === 'control' ? response.assistant_message_id : response.assistant_message.id, ctx.clientTaskId);

    // Phase 3-5: 状态更新 + 任务创建 + task_id 验证
    processApiResponse(response, options, ctx);
    if (key) settleSend(key);

    logger.info('messageSender', 'message sent successfully', {
      taskId: ctx.clientTaskId, backendTaskId: response.task_id,
    });

    return ctx.clientTaskId;

  } catch (error) {
    const apiError = error instanceof ApiRequestError ? error : toApiRequestError(error);
    const disposition = getSendFailureDisposition(apiError);
    if (key) {
      if (disposition === 'uncertain') {
        if (await checkSend(key, options)) return ctx.clientTaskId;
        releaseUnconfirmedSend(key);
      }
      settleSend(key, disposition === 'uncertain');
    }
    const classifiedError = new ApiRequestError(
      apiError.code, apiError.message, apiError.status, apiError.details,
      apiError.transport, disposition,
    );
    if (disposition !== 'uncertain' && sameOwner(owner)) rollbackOnError(classifiedError, options, ctx);
    throw classifiedError;
  }
}

interface GenerateRequestConfig {
  expectedOwner?: SendOptions['expectedOwner'];
  url: string;
  method: 'POST';
  timeout: number;
  headers: Record<string, string>;
  data: GenerateRequest;
}

async function requestWithIdempotentRetry(
  config: GenerateRequestConfig,
): Promise<MessageSendResponse> {
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await request<MessageSendResponse>(config);
    } catch (error) {
      const apiError = toApiRequestError(error);
      if (attempt >= RETRY_DELAYS_MS.length || !isSafelyRetryable(apiError)) throw apiError;
      const delay = apiError.retryAfterMs ?? RETRY_DELAYS_MS[attempt];
      await new Promise<void>(resolve => setTimeout(resolve, delay));
    }
  }
}

function isSafelyRetryable(error: ApiRequestError): boolean {
  if (error.transport === 'timeout' || error.transport === 'network') return true;
  if (error.code === 'IDEMPOTENCY_REQUEST_IN_PROGRESS' && error.status === 409) return true;
  if (error.code !== 'API_ERROR') return false;
  return error.status === 502 || error.status === 503 || error.status === 504;
}

// ============================================================
// 辅助函数
// ============================================================

/**
 * 创建文本消息内容
 */
export function createTextContent(text: string): ContentPart[] {
  return [{ type: 'text', text }];
}

/** 用户上传/引用图片的完整元数据（构造 ImagePart 时使用） */
export interface ImageInputInfo {
  url: string;
  original_url?: string;
  thumbnail_url?: string;
  preview_url?: string;
  download_url?: string;
  asset_id?: string;
  source_message_id?: string;
  source_content_index?: number;
  source_task_id?: string;
  /** 工作区文件名，有值时后端注册 file_path_cache */
  name?: string;
  /** 工作区相对路径（如 上传/2026-06/xxx.png） */
  workspace_path?: string;
  mime_type?: string;
  size?: number;
  width?: number;
  height?: number;
}

export interface FileInputInfo {
  url: string;
  name: string;
  mime_type: string;
  size: number;
  workspace_path?: string;
}

/** 用户提交时的附件顺序；顺序由输入区分配并贯穿到消息 content。 */
export type OrderedAttachmentInput =
  | { kind: 'image'; image: ImageInputInfo }
  | { kind: 'file'; file: FileInputInfo };

function createOriginalImagePart(url: string): ContentPart {
  return {
    type: 'image',
    url: toOriginalImageUrl(url),
  };
}

function toImagePart(image: string | ImageInputInfo): ContentPart {
  if (typeof image === 'string') return createOriginalImagePart(image);
  return {
    type: 'image',
    url: pickOriginalImageUrl(image.url, image.original_url, image.download_url, image.preview_url),
    original_url: pickOriginalImageUrl(image.original_url, image.download_url, image.preview_url, image.url),
    ...(image.thumbnail_url ? { thumbnail_url: image.thumbnail_url } : {}),
    preview_url: pickOriginalImageUrl(image.preview_url, image.original_url, image.download_url, image.url),
    download_url: pickOriginalImageUrl(image.download_url, image.original_url, image.preview_url, image.url),
    ...(image.asset_id ? { asset_id: image.asset_id } : {}),
    ...(image.source_message_id ? { source_message_id: image.source_message_id } : {}),
    ...(image.source_content_index !== undefined ? { source_content_index: image.source_content_index } : {}),
    ...(image.source_task_id ? { source_task_id: image.source_task_id } : {}),
    ...(image.name ? { name: image.name } : {}),
    ...(image.workspace_path ? { workspace_path: image.workspace_path } : {}),
    ...(image.mime_type ? { mime_type: image.mime_type } : {}),
    ...(image.size ? { size: image.size } : {}),
    ...(image.width ? { width: image.width } : {}),
    ...(image.height ? { height: image.height } : {}),
  };
}

/**
 * 创建图文混合内容（多图）
 *
 * 接收字符串数组（旧接口，仅 url）或对象数组（含 workspace_path/name 等元数据）。
 * 对象数组时 ImagePart 会带上 name + workspace_path，后端可注册到 file_path_cache
 * 并在 <attachments> XML 块中展示文件名给 LLM。
 */
export function createTextWithImages(
  text: string,
  images: string[] | ImageInputInfo[],
): ContentPart[] {
  return [
    { type: 'text', text },
    ...(images as Array<string | ImageInputInfo>).map(toImagePart),
  ];
}

/** 创建按用户加入顺序排列的图片/文件混合内容。 */
export function createTextWithAttachments(
  text: string,
  attachments: OrderedAttachmentInput[],
): ContentPart[] {
  return [
    { type: 'text', text },
    ...attachments.map((attachment) => attachment.kind === 'image'
      ? toImagePart(attachment.image)
      : {
        type: 'file' as const,
        url: attachment.file.url,
        name: attachment.file.name,
        mime_type: attachment.file.mime_type,
        size: attachment.file.size,
        ...(attachment.file.workspace_path
          ? { workspace_path: attachment.file.workspace_path }
          : {}),
      }),
  ];
}

/**
 * 创建带文件（PDF）的混合内容
 *
 * imageUrls 既接受字符串数组（旧调用）也接受对象数组（含 workspace_path 等）。
 */
export function createTextWithFiles(
  text: string,
  imageUrls: string[] | ImageInputInfo[] | null,
  files: FileInputInfo[],
): ContentPart[] {
  const images = (imageUrls || []) as Array<string | ImageInputInfo>;
  return [
    { type: 'text', text },
    ...images.map(toImagePart),
    ...files.map(f => ({
      type: 'file' as const,
      url: f.url,
      name: f.name,
      mime_type: f.mime_type,
      size: f.size,
      ...(f.workspace_path ? { workspace_path: f.workspace_path } : {}),
    })),
  ];
}

/**
 * 从 ContentPart[] 提取文本
 */
export function getTextFromContent(content: ContentPart[]): string {
  for (const part of content) {
    if (part.type === 'text') {
      return part.text;
    }
  }
  return '';
}

/**
 * 推断生成类型
 */
export function inferGenerationType(content: ContentPart[]): GenerationType {
  const text = getTextFromContent(content).toLowerCase();

  // 图片生成关键词
  if (/生成图片|画一|generate image|\/image/i.test(text)) {
    return 'image';
  }

  // 视频生成关键词
  if (/生成视频|做个视频|generate video|\/video/i.test(text)) {
    return 'video';
  }

  // 默认聊天
  return 'chat';
}

/**
 * 判断消息类型（用于重新生成）
 */
export function determineMessageType(message: Message): GenerationType {
  // 优先从 generation_params 判断
  if (message.generation_params?.type) {
    return message.generation_params.type as GenerationType;
  }

  // 从内容判断
  for (const part of message.content) {
    if (part.type === 'video') return 'video';
    if (part.type === 'image') return 'image';
  }

  return 'chat';
}

/**
 * 提取模型 ID（用于重新生成）
 */
export function extractModelId(message: Message): string | undefined {
  return message.generation_params?.model as string | undefined;
}

/**
 * 提取生成参数（用于重新生成，保持原参数）
 * 返回的参数已转换为后端期望的下划线格式
 */
export function extractGenerationParams(message: Message): Record<string, unknown> {
  const params: Record<string, unknown> = {};
  const gp = message.generation_params;

  if (!gp) return params;

  // 聊天参数
  if (gp.thinking_effort) params.thinking_effort = gp.thinking_effort;
  if (gp.thinking_mode) params.thinking_mode = gp.thinking_mode;

  // 图片参数
  if (gp.aspect_ratio) params.aspect_ratio = gp.aspect_ratio;
  if (gp.resolution) params.resolution = gp.resolution;
  if (gp.output_format) params.output_format = gp.output_format;
  if (gp.num_images) params.num_images = gp.num_images;
  if (gp.taobao_main_image !== undefined) params.taobao_main_image = gp.taobao_main_image;

  // 视频参数
  if (gp.n_frames) params.n_frames = gp.n_frames;
  if (gp.remove_watermark !== undefined) params.remove_watermark = gp.remove_watermark;

  return params;
}
