/**
 * 定时任务类型定义
 *
 * 设计文档: docs/document/UI_定时任务面板设计.md
 * 后端 schemas: backend/api/routes/scheduled_tasks.py
 */
import type { PositionCode, DepartmentType } from './auth';

export type TaskStatus = 'active' | 'paused' | 'error' | 'running';
export type ScheduleType = 'once' | 'daily' | 'weekly' | 'monthly' | 'cron' | 'interval';

export interface PushTarget {
  type: 'wecom_group' | 'wecom_user' | 'web' | 'multi';
  chatid?: string;
  chat_name?: string;
  wecom_userid?: string;
  name?: string;
  user_id?: string;
  conversation_id?: string;
  targets?: PushTarget[];
}

export interface TemplateFile {
  path: string;
  name: string;
  url?: string;
}

export interface ScheduledTaskCreator {
  name: string;
  avatar?: string | null;
  department_id?: string | null;
  department_name?: string | null;
  department_type?: DepartmentType | null;
  position_code?: PositionCode | null;
}

export interface TaskRunResult {
  status?: 'success' | 'failed';
  tokens?: number;
  turns?: number;
  files?: Array<{ url: string; name: string; mime?: string; size?: number }>;
}

export interface ScheduledSkillChoice {
  skill_id: string;
  revision: string;
  name?: string;
  description?: string;
}

export interface ScheduledSkillSnapshot {
  version: 1;
  skills: Array<{
    candidate: { skill_key: string; revision: string; catalog_metadata: { name?: string }; description: string };
    revision_id: string;
    body_sha256: string;
    content_sha256: string;
    allowed_tool_names: string[];
  }>;
}

export interface NotificationPolicy {
  mode: 'always' | 'conditional'; metric?: string; comparison?: 'value' | 'delta' | 'percent';
  threshold?: number; window_minutes?: number; repeat_increment?: number; cooldown_minutes?: number;
}

export interface ScheduledTask {
  config_revision?: string;
  skill_revision_snapshot?: ScheduledSkillSnapshot;
  id: string;
  org_id: string;
  user_id: string;
  creator?: ScheduledTaskCreator;

  name: string;
  prompt: string;
  // 频率字段（V2: 结构化）
  notification_policy?: NotificationPolicy;
  interval_minutes?: number | null;
  origin_conversation_id?: string | null;
  schedule_type: ScheduleType;
  cron_expr: string | null;
  cron_readable?: string;
  weekdays?: number[] | null;       // weekly: [0=日, 1=一, ..., 6=六]
  day_of_month?: number | null;     // monthly
  run_at?: string | null;           // once: ISO 8601
  timezone: string;

  push_target: PushTarget;
  template_file?: TemplateFile | null;

  status: TaskStatus;
  schedule_enabled?: boolean;
  max_credits: number;
  retry_count: number;
  timeout_sec: number;

  last_summary?: string | null;
  last_result?: TaskRunResult | null;

  next_run_at?: string | null;
  last_run_at?: string | null;
  run_count: number;
  consecutive_failures: number;

  created_at: string;
  updated_at: string;
  revision: string;
  execution_policy?: Record<string, unknown> | null;
  plan_snapshot?: Record<string, unknown> | null;
  data_scope?: Record<string, unknown> | null;
}

export type ScheduledTaskChangeOperation = 'create' | 'update' | 'pause' | 'resume' | 'delete';

export interface ScheduledTaskChangeRequest {
  operation: ScheduledTaskChangeOperation;
  task_id?: string;
  definition?: Record<string, unknown>;
  idempotency_key?: string;
  submission_mode?: 'proposal' | 'apply_if_allowed';
  /** 聊天表单的持久化引用定位，不承载 ChangeSet 状态。 */
  message_id?: string;
  conversation_id?: string;
  form_id?: string;
}

export interface RunDelivery {
  channel: 'web' | 'wecom_user' | 'wecom_group' | 'unknown';
  state: 'saved' | 'accepted' | 'partial' | 'pending' | 'reserved' | 'retryable' | 'stopped' | 'rejected' | 'unknown';
  accepted_count?: number;
  item_count?: number;
}

export type ArchivedTask = Pick<ScheduledTask, 'id' | 'name' | 'run_count' | 'last_run_at'> & {
  archived_at: string;
};

export type ArchivedRun = Pick<TaskRun, 'id' | 'task_id' | 'status' | 'started_at' | 'finished_at'
  | 'duration_ms' | 'credits_used' | 'push_status' | 'deliveries'> & { archived_at: string };

export interface TaskRun {
  deliveries?: RunDelivery[];
  config_revision?: string;
  skill_revision_snapshot?: ScheduledSkillSnapshot;
  content_blocks?: import('./message').ContentPart[];
  id: string;
  task_id: string;
  org_id: string;
  status: 'running' | 'success' | 'failed' | 'timeout' | 'skipped';
  started_at: string;
  finished_at?: string | null;
  duration_ms?: number | null;
  result_summary?: string | null;
  result_text?: string | null;
  result_files?: Array<{ url: string; name: string }> | null;
  push_status?: 'queued' | 'retrying' | 'pushed' | 'push_failed' | 'partial' | 'skipped' | 'unknown' | null;
  error_message?: string | null;
  credits_used: number;
  tokens_used: number;
  notification_decision?: { status: string; counts?: Record<string, number>; reason?: string } | null;
  result_message_id?: string | null;
  completion_gate?: import('./deliveryGoal').CompletionGate | null;
  events?: Array<{
    event_type: string;
    tool_name?: string | null;
    status: string;
    summary?: string | null;
    elapsed_ms?: number | null;
  }>;
}

export interface ScheduledTaskPlanStep {
  id: string;
  intent: string;
  tools: string[];
  required: boolean;
  verify: string;
}

export interface ScheduledTaskDraft {
  id: string;
  config_hash: string;
  status: 'draft' | 'planning' | 'preflight_running' | 'ready' | 'failed' | 'confirmed' | 'expired';
  plan?: {
    objective: string;
    steps: ScheduledTaskPlanStep[];
    output_contract?: { allow_empty_result: boolean; required_evidence: string[] };
  } | null;
  execution_policy?: { allowed_tools: string[]; required_tools: string[] } | null;
  error_message?: string | null;
  latest_preflight?: {
    id: string;
    status: 'running' | 'passed' | 'failed' | 'timeout';
    result_summary?: string | null;
  result_text?: string | null;
    error_message?: string | null;
    notification_decision?: { status: string; counts?: Record<string, number>; reason?: string } | null;
  result_message_id?: string | null;
  completion_gate?: import('./deliveryGoal').CompletionGate | null;
    tool_trace?: Array<{ event_type: string; tool_name?: string | null; status: string; summary?: string | null }>;
  } | null;
}

export interface CreateTaskDto {
  skills?: Array<Pick<ScheduledSkillChoice, 'skill_id' | 'revision'>>;
  name: string;
  prompt: string;
  timezone?: string;
  push_target: PushTarget;
  template_file?: TemplateFile | null;
  max_credits?: number;
  retry_count?: number;
  timeout_sec?: number;
  // 频率字段
  notification_policy?: NotificationPolicy;
  interval_minutes?: number | null;
  origin_conversation_id?: string | null;
  schedule_type: ScheduleType;
  cron_expr?: string;
  time_str?: string;        // "HH:MM"
  weekdays?: number[];
  day_of_month?: number;
  run_at?: string;          // ISO 8601 (含时区)
}

export interface UpdateTaskDto {
  skills?: Array<Pick<ScheduledSkillChoice, 'skill_id' | 'revision'>>;
  name?: string;
  prompt?: string;
  timezone?: string;
  push_target?: PushTarget;
  template_file?: TemplateFile | null;
  max_credits?: number;
  retry_count?: number;
  timeout_sec?: number;
  // 频率字段
  notification_policy?: NotificationPolicy;
  interval_minutes?: number | null;
  origin_conversation_id?: string | null;
  schedule_type?: ScheduleType;
  cron_expr?: string;
  time_str?: string;
  weekdays?: number[];
  day_of_month?: number;
  run_at?: string;
}

export interface ParseNLResult {
  missing_fields?: string[];
  recipient?: string;
  output_format?: string;
  name: string;
  prompt: string;
  notification_policy?: NotificationPolicy;
  interval_minutes?: number | null;
  origin_conversation_id?: string | null;
  schedule_type: ScheduleType;
  cron_expr?: string | null;
  time_str?: string | null;
  weekdays?: number[] | null;
  day_of_month?: number | null;
  run_at?: string | null;
  cron_readable?: string | null;
  suggested_target: PushTarget | null;
}

export interface ChatTarget {
  chatid: string;
  chat_type: 'group' | 'single';
  chat_name?: string | null;
  last_active?: string | null;
}
