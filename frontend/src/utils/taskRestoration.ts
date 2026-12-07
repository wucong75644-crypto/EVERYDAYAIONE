/**
 * 任务恢复工具 v4.0 - 两阶段架构
 *
 * 设计原则：切换对话（内存秒显） vs 刷新页面（API 加载）分离
 *
 * Phase 1（纯 HTTP，不等 WS）：
 * - hydrate 完成后立即执行
 * - fetch /tasks/pending → 创建占位符/恢复内容
 * - 与消息加载协调：骨架屏等两者都完成才消失
 *
 * Phase 2（WS 就绪后）：
 * - WS 连接成功后执行
 * - 对 Phase 1 中的 running 任务，subscribe 到 WS task channel
 * - 开始接收后续 chunk
 *
 * 任务类型处理：
 * - 聊天任务：Phase 1 创建占位符/恢复内容，Phase 2 订阅 WS
 * - 图片/视频：Phase 1 创建占位符，Phase 2 订阅 WS
 */

import { staleImageAttempt } from './chatImageAttempt';
import { useMessageStore, type Message } from '../stores/useMessageStore';
import { calcRemainingText } from './messageUtils';
import api from '../services/api';
import { TaskStatusQuery } from './taskStatusQuery';
import { toast } from 'react-hot-toast';
import { logger } from './logger';
import {
  IMAGE_TASK_TIMEOUT,
  VIDEO_TASK_TIMEOUT,
} from '../config/task';
import { getPlaceholderText, type MessageType } from '../constants/placeholder';
import { parseContentParts, parseProtocolString } from '../schemas/messageProtocol';
import { getMessages } from '../services/message';
import { normalizeMessage } from '../stores/useMessageStore';

interface TaskRequestParams {
  prompt?: string;
  model?: string;
  size?: string;
  output_format?: string;
  resolution?: string;
  aspect_ratio?: string;
  n_frames?: string;
  content?: string;
  thinking_effort?: string;
  thinking_mode?: string;
  _media_request_v1?: { model: string; source_task_id?: string; origin: { destination?: string } };
  _media_lifecycle_v1?: { phase: string };
  _agent_video_request_v1?: { model: string; aspect_ratio: string; duration_seconds: number };
  _agent_video_lifecycle_v1?: { phase: string };
  [key: string]: unknown;
}

export interface PendingTask {
  id: string;
  external_task_id: string;
  conversation_id: string;
  type: 'image' | 'video' | 'chat';
  status: string;
  request_params: TaskRequestParams;
  credits_locked: number;
  placeholder_message_id: string | null;
  placeholder_created_at: string | null;
  started_at: string;
  created_at?: string;
  last_polled_at: string | null;
  // WS 订阅用的客户端任务 ID
  client_task_id?: string | null;
  // chat 任务特有字段
  accumulated_content?: unknown;
  accumulated_blocks?: unknown;
  model_id?: string | null;
  error_message?: string | null;
  assistant_message_id?: string | null;
  message_context_revision?: number | null;
}

/**
 * 获取需要前端恢复/对账的任务
 *
 * 返回值说明：
 * - PendingTask[]: 成功获取，包含活跃、暂停和最近终态任务
 * - null: 请求失败（网络错误/超时等）
 *
 * 调用方应区分这两种情况：
 * - 空数组：无进行中任务，可以清理乐观消息
 * - null：请求失败，应保留乐观消息
 */
export const taskStatusQuery = new TaskStatusQuery<PendingTask[]>(async (signal) => {
  const response = await api.get<{ tasks: PendingTask[] }>('/tasks/pending', { signal });
  return response.data.tasks || [];
});

export function taskRecoveryContext() { return taskStatusQuery.contextKey(); }

export async function fetchPendingTasks(): Promise<PendingTask[] | null> {
  if (!localStorage.getItem('access_token')) return [];
  return taskStatusQuery.fetch();
}

/**
 * 恢复媒体任务（图片/视频）
 *
 * v3.0: 占位符已入库模式
 * - 占位符消息已在 generate 时 insert 到 messages 表
 * - 刷新后通过 loadMessages() 自然加载出 pending 状态的占位符
 * - 此函数只需标记强制刷新 + 等待 WS 推送，不再手动构造占位符
 */
export function restoreMediaTask(task: PendingTask) {
  const store = useMessageStore.getState();
  const snapshot = task.request_params?._media_request_v1;
  const video = task.request_params?._agent_video_request_v1;
  if (snapshot?.origin.destination === 'skill_trial' || snapshot?.origin.destination === 'detail_project') return;

  const maxDuration = task.type === 'image' ? IMAGE_TASK_TIMEOUT : VIDEO_TASK_TIMEOUT;
  const elapsed = Date.now() - new Date(task.started_at).getTime();

  // 超时检查：已超时的任务不恢复（后端会标记为失败）
  if (!snapshot && !video && elapsed > maxDuration) {
    logger.warn('task:restore', '任务已超时,跳过恢复', { taskId: task.external_task_id });
    return;
  }

  // 验证对话 ID 有效性
  if (!task.conversation_id) {
    logger.warn('task:restore', '任务没有关联对话,跳过恢复', { taskId: task.external_task_id });
    return;
  }

  // 1. 标记强制刷新，让 loadMessages 跳过缓存从 API 加载（含 DB 中的占位符）
  store.markForceRefresh(task.conversation_id);

  // 2. 同时添加占位符到 Store（防止 loadMessages 先执行时用了旧缓存）
  //    addMessage 有 ID 去重，loadMessages 从 API 加载后不会重复
  const placeholderId = task.placeholder_message_id || task.assistant_message_id || `restored-${task.external_task_id}`;
  const renderHints = task.request_params?._render as Record<string, string> | undefined;
  const loadingText = renderHints?.placeholder_text || getPlaceholderText(task.type as MessageType);

  const existing = store.getMessage(placeholderId);
  if (snapshot && staleImageAttempt(existing, task.id, { context_revision: task.message_context_revision, generation_params: {
    origin: 'chat_image', task_id: task.id, source_task_id: snapshot.source_task_id,
  } })) return;
  if ((snapshot || video) && existing?.generation_params?.task_id === task.id
      && (existing.status === 'completed' || existing.status === 'failed')) return;
  const restored: Message = {
    id: placeholderId, context_revision: task.message_context_revision ?? existing?.context_revision,
    conversation_id: task.conversation_id,
    role: 'assistant' as const,
    content: snapshot ? [{ type: 'image' as const, url: null }] : [{ type: 'text' as const, text: loadingText }],
    status: 'pending' as const,
    created_at: task.placeholder_created_at || existing?.created_at || task.created_at || new Date().toISOString(),
    generation_params: {
      type: task.type,
      model: snapshot?.model || video?.model || task.request_params?.model,
      ...(snapshot ? { origin: 'chat_image', task_id: task.id, num_images: 1,
        submission_state: task.request_params._media_lifecycle_v1?.phase, source_task_id: snapshot.source_task_id } : {}),
      ...(video ? { origin: 'agent_video', task_id: task.id, aspect_ratio: video.aspect_ratio,
        duration_seconds: video.duration_seconds, submission_state: task.request_params._agent_video_lifecycle_v1?.phase } : {}),
      ...(task.request_params?.num_images ? { num_images: task.request_params.num_images } : {}),
      ...(renderHints ? { _render: renderHints } : {}),
    },
  };
  if (existing && snapshot) store.updateMessage(placeholderId, { ...restored, error: undefined, is_error: false });
  else store.addMessage(task.conversation_id, restored);

  logger.info('task:restore', '媒体任务已恢复，等待 WebSocket 推送', {
    taskId: task.external_task_id,
    type: task.type,
    conversationId: task.conversation_id,
  });
}


// ============================================================
// Phase 1：纯 HTTP 恢复（不等 WS）
// ============================================================

/** Phase 1 恢复结果，传递给 Phase 2 使用 */
export interface RestorationResult {
  /** 需要 WS 订阅的 chat 任务 */
  chatTasks: PendingTask[];
  /** 需要 WS 订阅的 media 任务 */
  mediaTasks: PendingTask[];
}

/**
 * Phase 1：获取 pending 任务并创建占位符（纯 HTTP，不等 WS）
 *
 * 调用时机：hydrate 完成后立即执行
 * 与消息加载并行，骨架屏等两者都完成才消失
 *
 * 职责：
 * 1. 获取所有进行中的任务
 * 2. 创建占位符 / 恢复部分内容
 * 3. 返回需要 WS 订阅的任务列表（交给 Phase 2）
 */
export async function restoreTaskPlaceholders(providedTasks?: PendingTask[]): Promise<RestorationResult | null> {
  const scope = taskRecoveryContext();
  try {
    // 1. 获取所有进行中的任务
    const tasks = providedTasks ?? await fetchPendingTasks();

    if (tasks === null || scope !== taskRecoveryContext()) {
      logger.warn('task:restore:p1', 'API 请求失败，跳过恢复');
      return null;
    }

    // 2. 先用数据库终态对账 paused/terminal 任务。
    //    markForceRefresh 只是标记，不能替代实际加载；这里直接回读 messages，
    //    确保刷新后不会因为错过 message_done 而残留 streaming/thinking。
    await reconcileChatTaskStates(tasks);
    if (scope !== taskRecoveryContext()) return null;

    // 3. 分类任务
    const chatTasks = tasks.filter(
      t => t.type === 'chat' && (t.status === 'pending' || t.status === 'running')
    );
    const mediaTasks = tasks.filter(
      t => (t.type === 'image' || t.type === 'video') && (t.status === 'pending' || t.status === 'running')
    );

    logger.info('task:restore:p1', '获取进行中任务', {
      total: tasks.length,
      chat: chatTasks.length,
      media: mediaTasks.length,
    });

    // 4. 创建聊天任务占位符（不订阅 WS）
    for (const task of chatTasks) {
      createChatPlaceholder(task);
    }

    // 5. 恢复媒体任务
    for (const task of mediaTasks) {
      try {
        restoreMediaTask(task);
      } catch (error) {
        logger.error('task:restore:p1', '恢复媒体任务失败', error, { taskId: task.id });
      }
    }

    // 6. 显示恢复提示
    const totalRestored = chatTasks.length + mediaTasks.length;
    if (totalRestored > 0) {
      toast.success(`正在恢复 ${totalRestored} 个任务`);
    }

    return { chatTasks, mediaTasks };
  } catch (error) {
    logger.error('task:restore:p1', '任务恢复异常', error);
    return null;
  }
}

const ACTIVE_TASK_STATUSES = new Set(['pending', 'running']);
const RECONCILE_TASK_STATUSES = new Set(['paused', 'completed', 'failed', 'cancelled']);

/**
 * 用后端任务状态校正前端聊天状态。
 *
 * 这是刷新和 WS 重连共同使用的终态对账入口：
 * - active：保留 streaming，等待/继续订阅 WS
 * - paused：清理 streaming，回读已保存的 interrupted partial
 * - terminal：清理 streaming，回读数据库最终消息
 *
 * 同一对话如果同时存在旧 terminal task 和新 active task，以 active 为准，
 * 避免旧任务的对账清掉新一轮生成。
 */
// All callers share one recovery lane; timer/reconnect overlap joins the same
// fetch, while explicit restoration snapshots are queued rather than discarded.
let reconciliationTail: Promise<unknown> = Promise.resolve();
let reconciliationScope = '';
let pollingScope = '';
let pollingReconciliation: Promise<PendingTask[] | null> | undefined;
const reconciledChats = new Map<string, { signature: string; messages: readonly Message[] }>();
const reconciledImages = new Map<string, { signature: string; message: Message; messageId: string }>();

export function reconcileChatTaskStates(providedTasks?: PendingTask[] | null): Promise<PendingTask[] | null> {
  const context = taskRecoveryContext();
  if (context !== reconciliationScope) {
    reconciledChats.clear();
    reconciledImages.clear();
    reconciliationScope = context;
  }
  if (providedTasks === undefined && pollingReconciliation && pollingScope === taskRecoveryContext()) return pollingReconciliation;
  const scope = taskRecoveryContext();
  const result = reconciliationTail.then(() => scope === taskRecoveryContext() ? reconcileChatTaskStatesOnce(providedTasks) : null);
  reconciliationTail = result.catch(() => undefined);
  if (providedTasks === undefined) {
    pollingScope = scope;
    pollingReconciliation = result;
    void result.finally(() => { if (pollingReconciliation === result) pollingReconciliation = undefined; }).catch(() => undefined);
  }
  return result;
}

async function reconcileChatTaskStatesOnce(
  providedTasks?: PendingTask[] | null,
): Promise<PendingTask[] | null> {
  const scope = taskRecoveryContext();
  const currentScope = () => scope === taskRecoveryContext();
  const bindingsAtStart = useMessageStore.getState().streamingMessages;
  const streamingAtStart = new Map(bindingsAtStart);
  const tasks = providedTasks === undefined ? await fetchPendingTasks() : providedTasks;
  if (!tasks || !currentScope()) return null;

  const activeConversations = new Set(
    tasks
      .filter((task) => task.type === 'chat' && ACTIVE_TASK_STATUSES.has(task.status))
      .map((task) => task.conversation_id)
      .filter(Boolean),
  );
  const conversations = new Set<string>();
  for (const conversationId of activeConversations) reconciledChats.delete(conversationId);
  const signatureFor = (conversationId: string) => JSON.stringify(tasks
    .filter(t => t.type === 'chat' && t.conversation_id === conversationId)
    .map(t => [t.id, t.status, t.placeholder_message_id, t.assistant_message_id, t.message_context_revision])
    .sort((a, b) => String(a[0]).localeCompare(String(b[0]))));

  // A late child completion must merge only its own result, even while the
  // parent chat is streaming. Never replace the conversation's partial turn.
  const childResults = tasks.filter(task => task.type === 'image'
    && task.request_params?._media_request_v1
    && task.request_params._media_request_v1.origin.destination !== 'skill_trial'
    && task.request_params._media_request_v1.origin.destination !== 'detail_project'
    && RECONCILE_TASK_STATUSES.has(task.status) && task.conversation_id);
  await Promise.all(childResults.map(async task => {
    const store = useMessageStore.getState();
    const signature = JSON.stringify([task.status, task.message_context_revision]);
    const receipt = reconciledImages.get(task.id);
    if (receipt?.signature === signature && store.getMessage(receipt.messageId) === receipt.message) return;
    store.markForceRefresh(task.conversation_id);
    try {
      const { chatImageService } = await import('../services/chatImage');
      const result = await chatImageService.details(task.id);
      if (!currentScope()) return;
      if (!result.message_id || result.current_attempt === false || staleImageAttempt(store.getMessage(result.message_id), task.id, {
        context_revision: result.context_revision, generation_params: { origin: 'chat_image', task_id: task.id, source_task_id: result.input.source_task_id },
      })) return;
      const completedMessage = {
        id: result.message_id, context_revision: result.context_revision ?? undefined, conversation_id: task.conversation_id, role: 'assistant',
        content: result.result || [], status: result.status === 'completed' ? 'completed' : 'failed',
        created_at: task.placeholder_created_at || store.getMessage(result.message_id)?.created_at
          || task.created_at || new Date().toISOString(),
        generation_params: { origin: 'chat_image', task_id: task.id, type: 'image', num_images: 1,
          model: result.input.model, source_task_id: result.input.source_task_id, submission_state: result.submission_state },
      } as const;
      store.updateMessage(result.message_id, completedMessage);
      store.addMessage(task.conversation_id, completedMessage);
      const cached = useMessageStore.getState().getMessage(result.message_id);
      if (cached) {
        reconciledImages.delete(task.id);
        reconciledImages.set(task.id, { signature, message: cached, messageId: result.message_id });
        if (reconciledImages.size > 200) reconciledImages.delete(reconciledImages.keys().next().value!);
      }
    } catch (error) { logger.error('task:reconcile', '图片完成消息读取失败，保留刷新标记', error); }
  }));

  const completedVideos = tasks.filter(task => task.type === 'video'
    && task.request_params?._agent_video_request_v1
    && RECONCILE_TASK_STATUSES.has(task.status) && task.conversation_id);
  await Promise.all(completedVideos.map(async task => {
    const messageId = task.assistant_message_id || task.placeholder_message_id;
    if (!messageId) return;
    const store = useMessageStore.getState();
    const current = store.getMessage(messageId);
    if (current?.generation_params?.task_id === task.id
        && (current.status === 'completed' || current.status === 'failed')) return;
    try {
      const { getMessage } = await import('../services/message');
      const raw = await getMessage(task.conversation_id, messageId);
      if (!currentScope()) return;
      const result = normalizeMessage(raw);
      if (result.id !== messageId || result.conversation_id !== task.conversation_id
          || result.generation_params?.origin !== 'agent_video'
          || result.generation_params.task_id !== task.id
          || (result.status !== 'completed' && result.status !== 'failed')) return;
      const latest = store.getMessage(messageId);
      if (latest?.context_revision != null && (result.context_revision ?? -1) < latest.context_revision) return;
      store.updateMessage(messageId, result);
      store.addMessage(task.conversation_id, result);
    } catch (error) {
      if (!currentScope()) return;
      store.markForceRefresh(task.conversation_id);
      logger.error('task:reconcile', '视频完成消息读取失败', error, { conversationId: task.conversation_id, taskId: task.id });
    }
  }));

  for (const task of tasks) {
    if (
      task.type !== 'chat'
      || !task.conversation_id
      || !RECONCILE_TASK_STATUSES.has(task.status)
      || activeConversations.has(task.conversation_id)
    ) {
      continue;
    }
    const streamingId = streamingAtStart.get(task.conversation_id);
    const taskMessageId = task.placeholder_message_id || task.assistant_message_id;
    if (streamingId && streamingId !== taskMessageId) continue;
    const receipt = reconciledChats.get(task.conversation_id);
    const current = useMessageStore.getState();
    if (!streamingId && receipt?.signature === signatureFor(task.conversation_id)
        && receipt.messages === current.messages?.[task.conversation_id]) continue;
    conversations.add(task.conversation_id);
  }

  if (conversations.size === 0) return tasks;

  const store = useMessageStore.getState();
  await Promise.all([...conversations].map(async (conversationId) => {
    const expectedStreamingId = streamingAtStart.get(conversationId);
    if (useMessageStore.getState().streamingMessages.get(conversationId) !== expectedStreamingId) return;

    // Resume can reuse the same message ID. Its immutable binding Map changes,
    // so ID equality alone cannot authorize an older in-flight history read.
    if (expectedStreamingId && useMessageStore.getState().streamingMessages !== bindingsAtStart) return;
    const bindingsBeforeRead = useMessageStore.getState().streamingMessages;
    try {
      const response = await getMessages(conversationId, 30, 0);
      if (!currentScope() || !response?.messages) return;

      // A new send can start while either task or message reads are in flight.
      // A terminal task may reconcile only the stream it actually belongs to.
      if (useMessageStore.getState().streamingMessages.get(conversationId) !== expectedStreamingId) return;
      if (expectedStreamingId && useMessageStore.getState().streamingMessages !== bindingsBeforeRead) return;
      store.clearConversationStreaming(conversationId);
      store.markForceRefresh(conversationId);
      const messagesAsc = [...response.messages].map(normalizeMessage).reverse();
      store.setMessagesForConversation(
        conversationId,
        messagesAsc,
        response.messages.length >= 30,
      );
      // Bind successful reconciliation to the actual cached history. Clearing,
      // reloading or replacing it invalidates the receipt (including logout).
      const cached = useMessageStore.getState().messages?.[conversationId];
      if (cached) {
        reconciledChats.delete(conversationId);
        reconciledChats.set(conversationId, { signature: signatureFor(conversationId), messages: cached });
        if (reconciledChats.size > 200) reconciledChats.delete(reconciledChats.keys().next().value!);
      }
      logger.info('task:reconcile', '聊天任务状态已与数据库对账', {
        conversationId,
        messageCount: messagesAsc.length,
      });
    } catch (error) {
      // 保留 forceRefresh，让当前对话下次加载时继续走 API；不能把网络失败
      // 当成任务终态，也不能用空数据覆盖已有 partial。
      logger.error('task:reconcile', '聊天任务消息对账失败', error, { conversationId });
    }
  }));

  return tasks;
}

/**
 * 创建聊天任务占位符（Phase 1 使用，不订阅 WS）
 */
function createChatPlaceholder(task: PendingTask) {
  if (!task.conversation_id) {
    logger.warn('task:restore:p1', '聊天任务没有关联对话', { taskId: task.external_task_id });
    return;
  }

  const store = useMessageStore.getState();
  const messageId = task.placeholder_message_id || task.assistant_message_id;
  const streamingId = messageId || task.id;

  // 任务已入库 = 已路由完成，必须设置 type 以跳过旋转圆点（Phase 1）
  const generationParams = {
    type: 'chat' as const,
    ...(task.model_id ? { model: task.model_id } : {}),
  };

  // 标记强制刷新，让 loadMessages 跳过旧缓存拉取最新数据
  store.markForceRefresh(task.conversation_id);

  // 创建 streaming 占位符（幂等）
  store.startStreaming(task.conversation_id, streamingId, { generationParams });

  // 如果有累积内容，立即显示
  const accumulatedContent = parseProtocolString(
    task.accumulated_content,
    'accumulated_content',
    { source: 'task:restore', conversationId: task.conversation_id },
  );
  const accumulatedBlocks = task.accumulated_blocks === undefined || task.accumulated_blocks === null
    ? []
    : parseContentParts(task.accumulated_blocks, {
      source: 'task:restore',
      conversationId: task.conversation_id,
    });
  if (accumulatedBlocks.length > 0) {
    const remaining = calcRemainingText(accumulatedBlocks, accumulatedContent);
    store.restoreStreamingBlocks(task.conversation_id, accumulatedBlocks, remaining);
    logger.debug('task:restore:p1', '设置累积 blocks', {
      taskId: task.id,
      blocksCount: accumulatedBlocks.length,
      remainingLen: remaining.length,
    });
  } else if (accumulatedContent) {
    store.setStreamingContent(task.conversation_id, accumulatedContent);
    logger.debug('task:restore:p1', '设置累积内容', {
      taskId: task.id,
      contentLen: accumulatedContent.length,
    });
  }

  logger.info('task:restore:p1', '聊天占位符已创建', {
    taskId: task.id,
    streamingId,
    hasContent: !!(accumulatedContent || accumulatedBlocks.length),
  });
}

// ============================================================
// Phase 2：WS 订阅（WS 就绪后执行）
// ============================================================

/**
 * Phase 2：为 Phase 1 中的任务订阅 WS
 *
 * 调用时机：WS 连接成功后
 */
export function subscribeRestoredTasks(
  result: RestorationResult,
  subscribeToTask: (taskId: string, conversationId: string) => void
) {
  // 订阅 chat 任务（优先用 client_task_id，与后端推送 ID 一致）
  for (const task of result.chatTasks) {
    if (task.conversation_id) {
      const subscribeId = task.request_params._media_request_v1 ? task.id : task.client_task_id || task.external_task_id;
      subscribeToTask(subscribeId, task.conversation_id);
      logger.info('task:restore:p2', 'Chat 任务已订阅 WS', {
        taskId: subscribeId,
        conversationId: task.conversation_id,
      });
    }
  }

  // 聊天内派发的媒体按本地子任务 ID 推送，其余媒体沿用客户端或供应商 ID。
  for (const task of result.mediaTasks) {
    if (task.conversation_id) {
      const managed = task.request_params._media_request_v1 || task.request_params._agent_video_request_v1;
      const subscribeId = managed ? task.id : task.client_task_id || task.external_task_id;
      subscribeToTask(subscribeId, task.conversation_id);
      logger.info('task:restore:p2', 'Media 任务已订阅 WS', {
        taskId: subscribeId,
        conversationId: task.conversation_id,
      });
    }
  }
}
