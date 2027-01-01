import type { ToolErrorCategory } from '../constants/toolErrorCategories';

/**
 * 消息相关类型定义
 *
 * 从 useMessageStore 提取，提供统一的消息类型接口。
 */

// ============================================================
// 内容部件类型
// ============================================================

/** 内容部件类型（OpenAI 风格） */
export type ContentPart =
  | TextPart
  | ImagePart
  | VideoPart
  | AudioPart
  | FilePart
  | ThinkingPart
  | ToolStepPart
  | SkillStepPart
  | TaskProgressPart
  | ToolResultPart
  | FormPart
  | ChartPart
  | DiagramPart
  | TablePart
  | EcomPlanPart
  | ChangeSetPart
  | SkillProposalPart
  | InterruptMarkerPart;

export interface TextQuote {
  source_message_id: string;
  source_content_index: number;
  start: number;
  end: number;
  excerpt: string;
  source_sha256: string;
  source_artifact_id?: string;
}

export interface TextPart {
  quote?: TextQuote;
  type: 'text';
  text: string;
  image_confirmation_pending?: boolean;
  content_artifact_id?: string;
  content_replaces_text?: string;
  content_incomplete?: boolean;
  content_delivery_id?: string;
  content_append_only?: boolean;
  content_delivery_final?: boolean;
}

export interface TaskProgressPart {
  type: 'task_progress';
  root_task_id: string;
  presentation?: 'model_directed';
  plan_id?: string;
  plan_revision?: string;
}

export interface SkillStepPart {
  type: 'skill_step';
  step_id: string;
  status: 'completed' | 'error';
  name?: string;
  revision?: string;
  reason?: string;
}

export interface ImagePart {
  type: 'image';
  url: string | null;
  original_url?: string;
  thumbnail_url?: string;
  preview_url?: string;
  download_url?: string;
  asset_id?: string;
  task_id?: string;
  source_task_id?: string;
  source_message_id?: string;
  source_content_index?: number;
  image_presentation?: 'existing_image';
  has_transparency?: boolean;
  quality_checks?: { file_integrity?: boolean; alpha_min?: number; alpha_max?: number;
    product_fidelity?: { status: 'checking' | 'approved' | 'rejected' | 'uncertain';
      issues?: string[]; model?: string; version?: string; input_sha256?: string };
    size_matches?: boolean; actual?: { width: number; height: number; aspect_ratio: string };
    target?: { mode?: string; aspect_ratio: string; resolution?: string | null;
      source?: string; resolution_source?: string; width?: number; height?: number;
      approximate?: boolean; requested_width?: number; requested_height?: number;
      original_width?: number; original_height?: number; reference_index?: number; reference_sha256?: string;
      source_task_id?: string; source_message_id?: string }; error?: string };
  width?: number;
  height?: number;
  alt?: string;
  failed?: boolean;
  error?: string;
  error_code?: string;
  /** 工作区文件名（用户上传/引用时填充，AI 生成图不填）—— 后端用于注册 file_path_cache 和 attachments 渲染 */
  name?: string;
  /** 工作区相对路径（如 上传/2026-06/xxx.png）。有值时后端注册 file_path_cache，
   *  file_search 等工具按文件名查询可定位到本地路径。图片在视觉模型多模态注入后无需额外读取工具。 */
  workspace_path?: string;
  size?: number;
  mime_type?: string;
}

export interface ImageAsset {
  originalUrl: string;
  thumbnailUrl?: string;
  filename?: string;
  alt?: string;
  width?: number;
  height?: number;
  sourcePart?: ImagePart;
  sourceContentIndex?: number;
}

export interface VideoPart {
  type: 'video';
  url: string;
  duration?: number;
  thumbnail?: string;
}

export interface AudioPart {
  type: 'audio';
  url: string;
  duration?: number;
  transcript?: string;
}

export interface FilePart {
  type: 'file';
  url: string;
  name: string;
  mime_type: string;
  size?: number;
  /** 工作区相对路径（有值时后端注册 file_path_cache，AI 可用 code_execute 读取） */
  workspace_path?: string;
}

/** 工具结果内容块（独立渲染，不被主 Agent 文本覆盖） */
export interface ToolResultPart {
  type: 'tool_result';
  tool_name: string;
  text: string;
  files?: Array<{ url: string; name: string; mime_type: string; size?: number }>;
}

/** 思考过程内容块（持久化，对标 Vercel AI SDK reasoning part） */
export interface ThinkingPart {
  type: 'thinking';
  text: string;
  duration_ms?: number;
}

/** 工具调用步骤块（折叠式卡片，对标 Vercel AI SDK tool part） */
export interface ToolStepPart {
  error_category?: ToolErrorCategory;
  /** Local projection only. Conflicting terminal receipts need an authoritative snapshot. */
  projection_conflict?: true;
  /** Earlier calls explicitly resolved by this trusted receipt, within this message. */
  resolution_kind?: 'arguments';
  resolves_tool_call_ids?: string[];
  type: 'tool_step';
  tool_name: string;
  presentation?: 'model_directed';
  tool_call_id: string;
  result_files?: Array<{ ref: string; name: string; expires_at: number }>;
  business_facts?: {
    business_status: 'success' | 'empty' | 'partial' | 'waiting' | 'error' | 'timeout' | 'plan' | 'unknown' | 'not_started' | 'cancelled';
    dispatch: 'started' | 'not_started' | 'unknown' | 'cached' | 'replayed';
    coverage: 'complete' | 'partial' | 'unknown';
    submission_state?: string;
    restricted?: boolean;
    source_ref?: string;
    artifact_ref?: string;
    has_more?: boolean;
    truncated?: boolean;
  };
  execution_status?: 'not_started' | 'uncertain' | 'partial' | 'accepted' | 'confirmation_required' | 'cancelled';
  status: 'running' | 'completed' | 'error' | 'cancelled' | 'unknown';
  summary?: string;
  code?: string;
  output?: string;
  elapsed_ms?: number;
  input?: string;
  cancelled_at?: string;
}

/** 中断标记块（数据层，前端不渲染独立卡片，仅用于检测） */
export interface InterruptMarkerPart {
  type: 'interrupt_marker';
  interrupted_at: string;
  reason: 'user_cancel' | 'user_pause' | 'system_timeout' | 'network_error';
}

/** 表单内容块（聊天内嵌表单，如定时任务创建/修改） */
export interface FormPart {
  type: 'form';
  form_type: string;
  form_id: string;
  title?: string;
  description?: string;
  fields: FormField[];
  submit_text?: string;
  cancel_text?: string;
  /** 服务端持久化的表单生命周期；刷新和跨端恢复同一状态。 */
  status?: 'open' | 'submitting' | 'cancelled' | 'submitted';
  result_message?: string;
  error_message?: string;
  next_form?: FormPart;
  /** ChangeSet 服务中的草案 ID；消息只作为展示引用。 */
  change_set_id?: string;
}

export interface ChangeSetPart {
  type: 'changeset';
  change_set_id: string;
  title?: string;
  resource_type?: string;
  snapshot?: Record<string, unknown>;
}

/** User-owned chat Skill candidate; scope is chosen explicitly in its card. */
export interface SkillProposalPart {
  type: 'skill_proposal';
  proposal_id: string;
  title?: string;
}

/** 电商图方案卡片内容块（用户确认后触发生成） */
export interface EcomPlanPart {
  type: 'ecom_plan';
  plan_id?: string;
  revision?: number;
  status?: string;
  product_insight: string;
  visual_strategy: string;
  images: EcomPlanImage[];
  cost_estimate?: { estimated_credits: number; image_count: number };
}

export interface EcomPlanImage {
  item_id?: string;
  position?: number;
  name?: string;
  role?: string;
  purpose?: string;
  title?: string;
  subtitle?: string;
  prompt?: string;
  aspect_ratio?: string;
  has_text?: boolean;
  image_type?: string;
}

/** 交互式图表内容块
 *
 * 三引擎产物协议 (Phase 2):
 * - spec_format='echarts' (默认) — emit_chart 显式 → ChartBlock ECharts 渲染
 * - spec_format='plotly'  — fig.show() / display(fig) → react-plotly 渲染
 * - spec_format='vegalite' — Chart.show() / altair → vega-embed 渲染
 *
 * 详见 docs/document/TECH_沙盒产物协议.md
 */
export interface ChartPart {
  type: 'chart';
  option: Record<string, unknown>;
  title?: string;
  chart_type?: string;
  spec_format?: 'echarts' | 'plotly' | 'vegalite' | 'unknown';
}

/** Mermaid 逻辑关系图；source 是持久化和复制使用的唯一可信数据。 */
export interface DiagramPart {
  type: 'diagram';
  format: 'mermaid';
  source: string;
  title?: string;
}

/** 交互式表格内容块(沙盒 emit_table 触发,前端 TableBlock 渲染) */
export interface TablePart {
  type: 'table';
  title?: string;
  columns: string[];
  rows: Record<string, unknown>[];
  truncated?: boolean;
  cell_styles?: import('../utils/messagePresentation').TableCellStyles;
}

/** 表单字段定义 */
export interface FormField {
  type: 'text' | 'textarea' | 'select' | 'checkbox_group' | 'number' | 'time' | 'datetime-local' | 'hidden';
  name: string;
  label: string;
  required?: boolean;
  default_value?: string | number | number[] | boolean;
  placeholder?: string;
  options?: Array<{ label: string; value: string }>;
  /** 条件显示：当指定字段等于指定值时才显示此字段 */
  visible_when?: { field: string; value: string | string[]; not?: boolean };
}

// ============================================================
// 消息类型
// ============================================================

/** 消息角色 */
export type MessageRole = 'user' | 'assistant' | 'system';

/** 消息状态 */
export type MessageStatus = 'pending' | 'streaming' | 'completed' | 'failed' | 'interrupted';

/** 消息错误 */
export interface MessageError {
  code: string;
  message: string;
}

/** 生成参数 */
export interface GenerationParams {
  type?: 'chat' | 'image' | 'image_ecom' | 'video' | 'audio';
  model?: string;
  taobao_main_image?: boolean;
  /** 思考过程内容（持久化在 generation_params 中） */
  thinking_content?: string;
  [key: string]: unknown;
}

/** 统一消息模型 */
export interface Message {
  id: string;
  conversation_id: string;
  role: MessageRole;
  content: ContentPart[];
  status: MessageStatus;
  task_id?: string;
  execution_attempt?: number;
  generation_params?: GenerationParams;
  credits_cost?: number;
  error?: MessageError;
  created_at: string;
  updated_at?: string;
  client_request_id?: string;
  turn_id?: string;
  knowledge_refs?: import('../services/knowledgeReferences').KnowledgeReference[];
  reply_to_message_id?: string;
  context_revision?: number;
  message_kind?: 'conversation' | 'synthetic' | 'tool_internal';
  is_error?: boolean;
  /** AI 主动沟通：消息交互类型 */
  interaction_type?: 'response' | 'question';
  /** AI 主动沟通：pending_interaction ID（恢复时用） */
  interaction_id?: string;
  /** AI 主动沟通：快捷选项（前端渲染为可点击按钮） */
  interaction_options?: string[];
}

// ============================================================
// 任务类型
// ============================================================

/** 任务状态 */
export interface TaskState {
  taskId: string;
  messageId: string;
  conversationId: string;
  type: 'chat' | 'image' | 'image_ecom' | 'video' | 'audio';
  status: 'pending' | 'processing' | 'completed' | 'failed';
  progress: number;
  createdAt: number;
  error?: string;
}

/** 聊天任务 */
export interface ChatTask {
  conversationId: string;
  conversationTitle: string;
  status: 'pending' | 'streaming' | 'error';
  startTime: number;
  content?: string;
}

/** 媒体任务 */
export interface MediaTask {
  taskId: string;
  conversationId: string;
  conversationTitle: string;
  type: 'image' | 'video';
  status: 'pending' | 'processing' | 'completed' | 'failed' | 'error';
  startTime: number;
  placeholderId: string;
}

// ============================================================
// 对话和缓存类型
// ============================================================

/** 对话信息 */
export interface Conversation {
  id: string;
  title: string;
  lastMessage: string;
  updatedAt: string;
}

/** 消息缓存条目 */
export interface MessageCacheEntry {
  messages: Message[];
  hasMore: boolean;
  lastFetchedAt: number;
  isSending?: boolean;
}

/** 完成通知 */
export interface CompletedNotification {
  id: string;
  conversationId: string;
  conversationTitle: string;
  type: 'chat' | 'image' | 'video';
  isRead: boolean;
  timestamp: number;
}

// ============================================================
// API 类型（兼容旧格式）
// ============================================================

/** 删除消息请求参数 */
export interface DeleteMessageParams {
  messageId: string;
}

/** 删除消息响应 */
export interface DeleteMessageResponse {
  code: number;
  message: string;
  data: {
    id: string;
    conversation_id: string;
  };
}
