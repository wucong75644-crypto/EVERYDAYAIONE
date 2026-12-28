/**
 * 消息工具函数
 *
 * 从 useMessageStore 提取的辅助函数。
 */

import type {
  Message,
  MessageStatus,
  ContentPart,
  ImagePart,
  ImageAsset,
  VideoPart,
  FilePart,
  FormPart,
} from '../types/message';
import { pickOriginalImageUrl } from './imageUrlRules';
import { parseContentParts } from '../schemas/messageProtocol';

// ============================================================
// 内容提取函数
// ============================================================

/** 从 Message 提取文本内容（多 text block 时拼接所有文本） */
export function getTextContent(message: Message): string {
  // 兼容旧格式（content 可能是字符串而非 ContentPart[]）
  const rawContent = (message as unknown as { content: unknown }).content;
  if (typeof rawContent === 'string') {
    return rawContent;
  }

  if (!Array.isArray(message.content)) return '';

  const texts: string[] = [];
  for (const part of message.content) {
    if (part.type === 'text' && part.text) {
      texts.push(part.text);
    }
  }
  return texts.join('\n\n');
}

/**
 * 计算 blocks 之外的剩余流式文字。
 * blocks 中的 text 块覆盖历史轮次，accumulated 包含全部文字，
 * 返回差值（当前轮正在流式输出的文字）。
 */
export function calcRemainingText(
  blocks: ContentPart[],
  accumulated: string | null | undefined,
): string {
  const blocksText = blocks
    .filter((b) => b.type === 'text')
    .map((b) => (b as { text?: string }).text || '')
    .join('');
  if (accumulated && accumulated.startsWith(blocksText)) {
    return accumulated.slice(blocksText.length);
  }
  return accumulated || '';
}

export function resolveImageOriginalUrl(part: ImagePart): string | null {
  return pickOriginalImageUrl(part.original_url, part.download_url, part.preview_url, part.url) || null;
}

/** 从 Message 提取图片资产，保留原图/缩略图语义 */
export function getImageAssets(message: Message): ImageAsset[] {
  if (!Array.isArray(message.content)) return [];

  return message.content
    .map((p, index): ImageAsset | null => {
      if (p.type !== 'image') return null;
      const originalUrl = resolveImageOriginalUrl(p);
      if (!originalUrl) return null;
      return {
        originalUrl,
        ...(p.thumbnail_url ? { thumbnailUrl: p.thumbnail_url } : {}),
        ...(p.alt ? { alt: p.alt } : {}),
        ...(p.width ? { width: p.width } : {}),
        ...(p.height ? { height: p.height } : {}),
        ...(p.name ? { filename: p.name } : {}),
        sourcePart: p,
        sourceContentIndex: index,
      };
    })
    .filter((asset): asset is ImageAsset => !!asset);
}

/** 从 Message 提取视频 URL */
export function getVideoUrls(message: Message): string[] {
  if (!Array.isArray(message.content)) return [];

  return message.content
    .filter((p): p is VideoPart => p.type === 'video')
    .map((p) => p.url);
}

/** 从 Message 提取文件列表 */
export function getFiles(message: Message): FilePart[] {
  if (!Array.isArray(message.content)) return [];

  return message.content.filter(
    (p): p is FilePart => p.type === 'file' && (!!p.url || !!(p as FilePart).workspace_path),
  );
}

// ============================================================
// 消息转换函数
// ============================================================

/** API 返回的原始消息（content 可能是字符串或数组） */
export interface RawApiMessage {
  id: string;
  conversation_id: string;
  role: string;
  content: string | ContentPart[];
  status?: string;
  is_error?: boolean;
  [key: string]: unknown;
}

/** 推断 MessageStatus：优先使用已有值，否则根据 is_error 推断 */
function resolveStatus(status?: string, isError?: boolean): MessageStatus {
  if (
    status === 'pending'
    || status === 'streaming'
    || status === 'completed'
    || status === 'failed'
    || status === 'interrupted'
  ) {
    return status;
  }
  return isError ? 'failed' : 'completed';
}

/** 转换旧格式消息为新格式（兼容 Message 和 API 原始数据） */
export function normalizeMessage(msg: RawApiMessage | Message): Message {
  const status = resolveStatus(msg.status as string | undefined, msg.is_error);
  const context = {
    messageId: msg.id,
    conversationId: msg.conversation_id,
    source: 'normalizeMessage',
  };

  // 外部数组必须经过运行时协议解析，不能仅依赖 TypeScript 类型断言。
  if (Array.isArray(msg.content)) {
    return { ...msg, content: parseContentParts(msg.content, context), status } as Message;
  }

  // 检查是否为 JSON 字符串数组（后端保存为 JSONB 但返回为字符串的情况）
  if (typeof msg.content === 'string' && msg.content.startsWith('[')) {
    try {
      const parsed = JSON.parse(msg.content);
      if (Array.isArray(parsed)) {
        return { ...msg, content: parseContentParts(parsed, context), status } as Message;
      }
    } catch {
      // 不是有效 JSON，继续正常处理
    }
  }

  // 转换旧格式（纯文本 content）
  const content: ContentPart[] = [];

  if (typeof msg.content === 'string' && msg.content) {
    content.push({ type: 'text', text: msg.content });
  }

  return { ...msg, content, status } as Message;
}

/** A form can live inside a preflight chain. Never guess between duplicate IDs. */
export function findUniqueForm(content: ContentPart[], formId: string): FormPart | undefined {
  let match: FormPart | undefined;
  for (const part of content) {
    if (part.type !== 'form') continue;
    for (let row: FormPart | undefined = part as FormPart; row; row = row.next_form) {
      if (row.form_id !== formId) continue;
      if (match) return;
      match = row;
    }
  }
  return match;
}

/** 将表单提交结果同步到内存消息缓存，支持 next_form 的递归确认链。 */
export function applyFormSubmitResult(
  content: ContentPart[],
  result: {
    formId: string;
    success: boolean;
    status?: FormPart['status'];
    message?: string;
    nextForm?: FormPart;
    changeSetId?: string;
    replanOf?: string;
  },
): ContentPart[] {
  let changed = false;
  const resolvedStatus = result.status ?? (result.success ? 'submitted' : 'open');

  const original = findUniqueForm(content, result.formId);
  if (!original || original.status === 'cancelled') return content;
  if (result.replanOf && original.change_set_id !== result.replanOf) return content;
  if (original.status === 'submitted') {
    if (resolvedStatus !== 'submitted' || !result.success || original.next_form) return content;
    if (original.change_set_id && !result.replanOf) return content;
    if (!result.changeSetId && !result.nextForm) return content;
  }

  const updateForm = (form: FormPart): FormPart => {
    const nextForm = form.next_form ? updateForm(form.next_form) : undefined;
    if (form.form_id !== result.formId) {
      if (nextForm === form.next_form) return form;
      return { ...form, next_form: nextForm };
    }

    changed = true;
    const updated: FormPart = {
      ...form,
      status: resolvedStatus,
      ...(nextForm !== form.next_form ? { next_form: nextForm } : {}),
    };
    if (result.success) {
      if (result.message) updated.result_message = result.message;
      if (resolvedStatus !== 'open') delete updated.error_message;
    } else if (result.message) {
      updated.error_message = result.message;
    }
    if (result.nextForm) updated.next_form = result.nextForm;
    if (result.changeSetId) updated.change_set_id = result.changeSetId;
    return updated;
  };

  const updatedContent = content.map((part) => (
    part.type === 'form' ? updateForm(part as FormPart) : part
  ));
  return changed ? updatedContent : content;
}
