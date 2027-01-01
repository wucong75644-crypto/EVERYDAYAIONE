/** Runtime protocol boundary for message content received from external sources. */

import { narrowHistory, publicStep } from '../utils/toolStepProjection';
import { isToolErrorCategory, type ToolErrorCategory } from '../constants/toolErrorCategories';
import { z } from 'zod';
import { isPresentationColor } from '../utils/messagePresentation';
import type { ContentPart, ToolStepPart } from '../types/message';
import { logger } from '../utils/logger';

const optionalString = z.string().optional();
const optionalNumber = z.number().optional();

// Older API responses were serialized with Pydantic's default model_dump(),
// which emitted null for every optional media field. Treat those nulls as the
// equivalent of an omitted field so historical user attachments remain
// renderable after a refresh.
const nullEquivalentFields: Record<string, readonly string[]> = {
  text: ['content_artifact_id', 'content_replaces_text', 'content_incomplete', 'content_delivery_id'],
  image: [
    'original_url', 'thumbnail_url', 'preview_url', 'download_url', 'asset_id',
    'width', 'height', 'alt', 'failed', 'error', 'error_code', 'name',
    'workspace_path', 'size', 'mime_type', 'task_id', 'source_task_id', 'source_message_id', 'source_content_index', 'has_transparency', 'quality_checks',
  ],
  video: ['duration', 'thumbnail'],
  audio: ['duration', 'transcript'],
  file: ['size', 'workspace_path', 'asset_id'],
  thinking: ['duration_ms'],
  tool_step: [
    'summary', 'code', 'output', 'elapsed_ms', 'input', 'cancelled_at',
  ],
  tool_result: ['files'],
  skill_step: ['name', 'revision', 'reason'],
  skill_proposal: ['title'],
  form: ['title', 'description', 'submit_text', 'cancel_text', 'change_set_id'],
  changeset: ['title', 'resource_type', 'snapshot'],
  chart: ['title', 'chart_type', 'spec_format'],
  diagram: ['title'],
  table: ['title', 'truncated'],
  ecom_plan: ['cost_estimate'],
};

function normalizeNullEquivalentFields(input: unknown): unknown {
  if (!input || typeof input !== 'object' || Array.isArray(input)) return input;
  const candidate = input as Record<string, unknown>;
  // A malformed optional field must not discard a revocation and leave prior output visible.
  if (candidate.type === 'tool_step' && (input as ToolStepPart).business_facts?.restricted) {
    return publicStep(input as ToolStepPart);
  }
  const fields = nullEquivalentFields[String(candidate.type)] ?? [];
  if (!fields.some((field) => candidate[field] === null)) return input;
  const normalized = { ...candidate };
  fields.forEach((field) => {
    if (normalized[field] === null) delete normalized[field];
  });
  return normalized;
}

function normalizeChartFormat(
  value: string,
): 'echarts' | 'plotly' | 'vegalite' | 'unknown' {
  if (value === 'echarts' || value === 'plotly' || value === 'vegalite') {
    return value;
  }
  return 'unknown';
}

const fileRefSchema = z.object({
  url: z.string(),
  name: z.string(),
  mime_type: z.string(),
  size: optionalNumber,
}).passthrough();

const formFieldSchema = z.object({
  type: z.enum(['text', 'textarea', 'select', 'checkbox_group', 'number', 'time', 'datetime-local', 'hidden']),
  name: z.string(),
  label: z.string(),
  required: z.boolean().optional(),
  default_value: z.union([
    z.string(),
    z.number(),
    z.array(z.number()),
    z.boolean(),
  ]).optional(),
  placeholder: optionalString,
  options: z.array(z.object({ label: z.string(), value: z.string() })).optional(),
  visible_when: z.object({ field: z.string(), value: z.union([z.string(), z.array(z.string())]), not: z.boolean().optional() }).optional(),
}).passthrough();

const legacyEcomPlanImageSchema = z.object({
      role: z.string(),
      purpose: z.string(),
      title: z.string(),
      subtitle: z.string(),
      prompt: z.string(),
      aspect_ratio: z.string(),
      has_text: z.boolean(),
      image_type: z.string(),
    }).passthrough();

const nativeEcomPlanImageSchema = z.object({
  item_id: z.string().min(1),
  position: z.number().int().positive(),
  name: z.string(),
  purpose: z.string(),
}).passthrough();

const contentPartSchema = z.preprocess(normalizeNullEquivalentFields, z.discriminatedUnion('type', [
  z.object({ type: z.literal('text'), text: z.string(), content_artifact_id: optionalString, content_replaces_text: optionalString, content_incomplete: z.boolean().optional(), content_delivery_id: optionalString }).passthrough(),
  z.object({
    type: z.literal('image'),
    url: z.string().nullable(),
    original_url: optionalString,
    thumbnail_url: optionalString,
    preview_url: optionalString,
    download_url: optionalString,
    asset_id: optionalString,
    task_id: optionalString,
    source_task_id: optionalString,
    source_message_id: optionalString,
    source_content_index: z.number().int().nonnegative().optional(),
    has_transparency: z.boolean().optional(),
    quality_checks: z.object({ file_integrity: z.boolean().optional(),
      alpha_min: z.number().int().min(0).max(255).optional(), alpha_max: z.number().int().min(0).max(255).optional(),
      size_matches: z.boolean().optional(),
      product_fidelity: z.object({ status: z.enum(['checking','approved','rejected','uncertain']),
        issues: z.array(z.string()).optional(), model: optionalString, version: optionalString,
        input_sha256: optionalString }).optional(),
      actual: z.object({ width: z.number().int().positive(), height: z.number().int().positive(),
        aspect_ratio: z.string() }).optional(),
      target: z.object({ mode: optionalString, aspect_ratio: z.string(), resolution: z.string().nullable().optional(),
        source: optionalString, resolution_source: optionalString,
        approximate: z.boolean().optional(), requested_width: optionalNumber, requested_height: optionalNumber,
        width: optionalNumber, height: optionalNumber, original_width: optionalNumber, original_height: optionalNumber,
        reference_index: z.number().int().nonnegative().optional(), reference_sha256: optionalString,
        source_task_id: optionalString, source_message_id: optionalString }).optional(),
      error: optionalString }).optional(),
    width: optionalNumber,
    height: optionalNumber,
    alt: optionalString,
    failed: z.boolean().optional(),
    error: optionalString,
    error_code: optionalString,
    name: optionalString,
    workspace_path: optionalString,
    size: optionalNumber,
    mime_type: optionalString,
  }).passthrough(),
  z.object({
    type: z.literal('video'),
    url: z.string(),
    duration: optionalNumber,
    thumbnail: optionalString,
  }).passthrough(),
  z.object({
    type: z.literal('audio'),
    url: z.string(),
    duration: optionalNumber,
    transcript: optionalString,
  }).passthrough(),
  z.object({
    type: z.literal('file'),
    url: z.string(),
    name: z.string(),
    mime_type: z.string(),
    size: optionalNumber,
    workspace_path: optionalString,
  }).passthrough(),
  z.object({
    type: z.literal('thinking'),
    text: z.string(),
    duration_ms: optionalNumber,
  }).passthrough(),
  z.object({
    type: z.literal('tool_step'),
    error_category: z.custom<ToolErrorCategory>(isToolErrorCategory).optional().catch(undefined),
    resolution_kind: z.literal('arguments').optional().catch(undefined),
    resolves_tool_call_ids: z.array(z.string().min(1)).optional().catch(undefined),
    presentation: z.literal('model_directed').optional(),
    tool_name: z.string(),
    tool_call_id: z.string(),
    status: z.enum(['running', 'completed', 'error', 'cancelled', 'unknown']).catch('unknown'),
    execution_status: z.enum(['not_started', 'uncertain', 'partial', 'accepted', 'confirmation_required', 'cancelled'])
      .optional().catch(undefined),
    summary: optionalString,
    code: optionalString,
    output: optionalString,
    elapsed_ms: optionalNumber,
    input: optionalString,
    cancelled_at: optionalString,
  }).passthrough(),
  z.object({ type: z.literal('task_progress'), root_task_id: z.string().uuid(),
    presentation: z.literal('model_directed').optional(), plan_id: z.uuid().optional(), plan_revision: z.string().regex(/^[a-f0-9]{64}$/).optional() }),
  z.object({
    type: z.literal('skill_step'),
    step_id: z.string(),
    status: z.enum(['completed', 'error']),
    name: optionalString,
    revision: optionalString,
    reason: optionalString,
  }),
  z.object({
    type: z.literal('tool_result'),
    tool_name: z.string(),
    text: z.string(),
    files: z.array(fileRefSchema).optional(),
  }).passthrough(),
  z.object({
    type: z.literal('form'),
    form_type: z.string(),
    form_id: z.string(),
    title: optionalString,
    description: optionalString,
    fields: z.array(formFieldSchema),
    submit_text: optionalString,
    cancel_text: optionalString,
    status: z.enum(['open', 'submitting', 'cancelled', 'submitted']).optional(),
    result_message: optionalString,
    error_message: optionalString,
    change_set_id: optionalString,
  }).passthrough(),
  z.object({
    type: z.literal('changeset'),
    change_set_id: z.string(),
    title: optionalString,
    resource_type: optionalString,
    snapshot: z.record(z.string(), z.unknown()).optional(),
  }).passthrough(),
  z.object({
    type: z.literal('skill_proposal'),
    proposal_id: z.string(),
    title: optionalString,
  }),
  z.object({
    type: z.literal('chart'),
    option: z.record(z.string(), z.unknown()),
    title: optionalString,
    chart_type: optionalString,
    spec_format: z.string().transform(normalizeChartFormat).optional(),
  }).passthrough(),
  z.object({
    type: z.literal('diagram'),
    format: z.literal('mermaid'),
    source: z.string().min(1).max(100_000).refine((value) => value.trim().length > 0),
    title: optionalString,
  }).passthrough(),
  z.object({
    type: z.literal('table'),
    title: optionalString,
    columns: z.array(z.string()),
    rows: z.array(z.record(z.string(), z.unknown())),
    truncated: z.boolean().optional(),
    // 样式元数据异常不丢弃合法数据，旧客户端/历史消息可安全降级。
    cell_styles: z.array(z.record(z.string(), z.object({
      color: z.string().refine(isPresentationColor).optional(),
      bold: z.boolean().optional(),
    }).strict())).nullish().catch(undefined).transform((value) => value ?? undefined),
  }).passthrough(),
  z.object({
    type: z.literal('ecom_plan'),
    plan_id: z.string().min(1).optional(),
    revision: z.number().int().positive().optional(),
    status: z.string().optional(),
    product_insight: z.string(),
    visual_strategy: z.string(),
    images: z.array(z.union([legacyEcomPlanImageSchema, nativeEcomPlanImageSchema])),
    cost_estimate: z.object({
      estimated_credits: z.number(),
      image_count: z.number(),
    }).optional(),
  }).passthrough(),
  z.object({
    type: z.literal('interrupt_marker'),
    interrupted_at: z.string(),
    reason: z.enum(['user_cancel', 'user_pause', 'system_timeout', 'network_error']),
  }).passthrough(),
])).superRefine((part, ctx) => {
  if (part.type === 'ecom_plan' && part.images.some(image => !legacyEcomPlanImageSchema.safeParse(image).success)
      && (!part.plan_id || !part.revision)) {
    ctx.addIssue({ code: z.ZodIssueCode.custom, message: 'Native plans require their saved ID and revision' });
  }
});

export interface MessageProtocolContext {
  messageId?: string;
  conversationId?: string;
  source?: string;
}

export function parseProtocolString(
  input: unknown,
  field: string,
  context: MessageProtocolContext = {},
): string | null {
  if (typeof input === 'string') return input;
  if (input !== undefined && input !== null) {
    logger.warn('message:protocol', 'Non-string protocol field rejected', {
      ...context,
      field,
      receivedType: Array.isArray(input) ? 'array' : typeof input,
    });
  }
  return null;
}

function stringifyStructuredText(value: unknown): string | null {
  try {
    const serialized = JSON.stringify(value, null, 2);
    return serialized ?? null;
  } catch {
    return null;
  }
}

function recoverStructuredText(input: unknown): ContentPart | null {
  if (!input || typeof input !== 'object') return null;
  const candidate = input as Record<string, unknown>;
  if (candidate.type !== 'text' || typeof candidate.text === 'string') return null;
  const text = stringifyStructuredText(candidate.text);
  return text === null ? null : { ...candidate, type: 'text', text } as ContentPart;
}

export function parseContentPart(
  input: unknown,
  context: MessageProtocolContext = {},
): ContentPart | null {
  const result = contentPartSchema.safeParse(input);
  if (result.success) return result.data as ContentPart;

  const recovered = recoverStructuredText(input);
  logger.warn('message:protocol', recovered
    ? 'Structured value recovered as JSON text'
    : 'Invalid content block rejected', {
    ...context,
    blockType: input && typeof input === 'object' && 'type' in input
      ? String(input.type)
      : typeof input,
  });
  return recovered;
}

export function parseContentParts(
  input: unknown,
  context: MessageProtocolContext = {},
): ContentPart[] {
  if (!Array.isArray(input)) {
    logger.warn('message:protocol', 'Content array rejected', {
      ...context,
      receivedType: typeof input,
    });
    return [];
  }

  return narrowHistory(input.flatMap((part) => {
    const parsed = parseContentPart(part, context);
    return parsed ? [parsed] : [];
  }));
}
