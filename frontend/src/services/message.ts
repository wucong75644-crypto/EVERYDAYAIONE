/**
 * 消息相关 API 服务
 *
 * 注意：消息发送请使用 messageSender.ts 中的 sendMessage()
 * 本文件仅保留消息查询和删除 API
 */

import { request, type RequestOwner } from './api';
import { useMessageStore } from '../stores/useMessageStore';
import { useAuthStore } from '../stores/useAuthStore';
import type { DeleteMessageResponse } from '../types/message';
import type { RawApiMessage } from '../utils/messageUtils';
import type {
  AspectRatio,
  ImageResolution,
  ImageOutputFormat,
  VideoFrames,
  VideoAspectRatio,
} from '../constants/models';

// ============================================================
// 类型定义
// ============================================================

/** 图片生成参数 */
export interface ImageGenerationParams {
  aspectRatio: AspectRatio;
  resolution?: ImageResolution;  // 可选：部分模型不支持 resolution
  outputFormat: ImageOutputFormat;
  model: string;
}

/** 视频生成参数 */
export interface VideoGenerationParams {
  frames: VideoFrames;
  aspectRatio: VideoAspectRatio;
  removeWatermark: boolean;
  model: string;
}

/** 聊天生成参数 */
export interface ChatGenerationParams {
  model: string;
  thinkingEffort?: string;
  thinkingMode?: 'default' | 'deep_think' | 'disabled';
}

/** 生成参数（用于重新生成时继承） */
export interface GenerationParams {
  image?: ImageGenerationParams;
  video?: VideoGenerationParams;
  chat?: ChatGenerationParams;
}

/** 消息状态（与后端保持一致） */
export type MessageStatus = 'pending' | 'streaming' | 'completed' | 'failed' | 'interrupted';

/** 消息列表响应（原始 API 格式，需要通过 normalizeMessage 转换） */
export interface MessageListResponse {
  messages: RawApiMessage[];  // 原始 API 数据，由 normalizeMessage 转换为 Message
  total: number;
  has_more: boolean;
}

/** 消息搜索响应 */
export interface MessageSearchResponse {
  messages: RawApiMessage[];
  total: number;
  query: string;  // 原始查询词，用于前端高亮
}

// ============================================================
// API 函数
// ============================================================

/**
 * 获取消息列表
 * @param conversationId 对话ID
 * @param limit 每页数量
 * @param offset 偏移量
 * @param beforeId 获取此消息之前的消息
 * @param signal AbortSignal for request cancellation
 */
export async function getMessages(
  conversationId: string,
  limit = 100,
  offset = 0,
  beforeId?: string,
  signal?: AbortSignal
): Promise<MessageListResponse> {
  return request<MessageListResponse>({
    url: `/conversations/${conversationId}/messages`,
    method: 'GET',
    params: { limit, offset, before_id: beforeId },
    signal,
  });
}

/** Read one persisted message without replacing the conversation history. */
export function getMessage(conversationId: string, messageId: string, expectedOwner?: RequestOwner): Promise<RawApiMessage> {
  return request<RawApiMessage>({
    ...(expectedOwner && { expectedOwner }),
    url: `/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}`,
    method: 'GET',
  });
}

/**
 * 搜索对话内消息（关键词模糊匹配）
 *
 * 用于"翻不到的远期消息"场景，配合 SearchPanel UI 使用。
 * 后端用 PostgreSQL ILIKE 在 JSONB content 字段上做模糊匹配。
 *
 * @param conversationId 对话 ID
 * @param query 搜索关键词（≥1 字符，≤200 字符）
 * @param limit 返回上限（默认 20，硬上限 100）
 * @param signal AbortSignal 用于取消请求
 */
export async function searchMessages(
  conversationId: string,
  query: string,
  limit = 20,
  signal?: AbortSignal,
): Promise<MessageSearchResponse> {
  return request<MessageSearchResponse>({
    url: `/conversations/${conversationId}/messages/search`,
    method: 'GET',
    params: { q: query, limit },
    signal,
  });
}

/**
 * 删除消息
 * @param messageId 消息ID
 * @returns 删除结果
 */
export async function deleteMessage(messageId: string): Promise<DeleteMessageResponse> {
  return request<DeleteMessageResponse>({
    url: `/messages/${messageId}`,
    method: 'DELETE',
  });
}

export interface ControlReceipt {
  outcome: string;
  logical_task_id?: string;
  task_id?: string;
  client_task_id?: string;
  external_task_id?: string;
  conversation_id?: string;
  assistant_message_id?: string;
  execution_attempt?: number;
  status?: string;
}

export interface ControlResponse {
  success: boolean;
  paused_count?: number;
  requested_count?: number;
  cancelled_count?: number;
  tasks?: ControlReceipt[];
}

export interface ResumeTaskResponse extends ControlResponse {
  resumed_count: number;
}

// A simultaneous click from the composer and the progress card must address
// the same attempt. Never retain an acceptance as permission for a later one.
const controls = new Map<string, Promise<ControlResponse>>();
async function controlByMessage(action: 'cancel' | 'pause' | 'resume', messageId: string) {
  const { user, currentOrgId } = useAuthStore.getState();
  const expectedOwner = {userId: user?.id ?? null, orgId: currentOrgId};
  const source = useMessageStore.getState().getMessage(messageId);
  const params = source?.task_id
    ? { task_id: source.task_id, execution_attempt: source.execution_attempt } : undefined;
  const key = JSON.stringify([expectedOwner, messageId, params, action]);
  const current = controls.get(key);
  if (current) return current;
  const pending = request<ControlResponse>({
    url: `/tasks/${action}-by-message/${encodeURIComponent(messageId)}`,
    method: 'POST', expectedOwner, params,
  }).then(result => {
    const latest = useMessageStore.getState().getMessage(messageId);
    if (source && (source.task_id !== latest?.task_id || source.conversation_id !== latest?.conversation_id
        || (source.execution_attempt !== undefined && source.execution_attempt !== latest?.execution_attempt))) {
      throw new Error('任务已切换，请核对最新进度');
    }
    return result;
  }).finally(() => {
    controls.delete(key);
    const identity = useAuthStore.getState();
    if (source && identity.user?.id === expectedOwner.userId && identity.currentOrgId === expectedOwner.orgId) {
      useMessageStore.getState().markForceRefresh(source.conversation_id);
    }
  });
  controls.set(key, pending);
  return pending;
}

export function cancelTaskByMessageId(messageId: string) {
  return controlByMessage('cancel', messageId);
}

export function pauseTaskByMessageId(messageId: string) {
  return controlByMessage('pause', messageId);
}

export function resumeTaskByMessageId(messageId: string) {
  return controlByMessage('resume', messageId) as Promise<ResumeTaskResponse>;
}
