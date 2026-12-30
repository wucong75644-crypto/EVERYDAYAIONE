import api, { request } from './api';
import { sendOwner } from './sendReceipts';
import type { ImagePart } from '../types/message';

export interface ChatImageInput {
  schema_version: number;
  prompt: string; prompt_sha256: string; request_hash: string;
  mode: 'text_to_image' | 'image_to_image'; model: string;
  aspect_ratio: string; resolution: string | null; output_format: string;
  estimated_credits: number; estimated_provider_credits: number;
  background?: 'opaque' | 'transparent';
  size_requirement?: { mode: 'explicit' | 'inherit_reference' | 'auto'; aspect_ratio: string;
    resolution: string | null; source: string; reference_index?: number;
    original_width?: number; original_height?: number };
  references: Array<{ role: string; workspace_path: string; content_sha256: string; size: number;
    asset_id?: string; message_id?: string; content_index?: number; resource_ref?: string; file_id?: string;
    width?: number; height?: number; aspect_ratio?: string;
    name?: string; source?: 'uploaded' | 'generated' | 'quoted' | 'file_search';
    source_message_id?: string; source_content_index?: number;
    quoted_message_id?: string; quoted_content_index?: number; source_asset_id?: string;
    occurrences?: Array<{ message_id: string; content_index: number }> }>;
  origin: { retry_of_task_id?: string; parent_task_id?: string; destination?: string; project_id?: string; [key: string]: unknown };
  budget: { max_requests: number; max_credits: number };
  source_prompt?: Record<string, unknown>;
  source_task_id?: string;
  plan_item_id?: string; variant_id?: string;
}
export interface ChatImageDetails {
  task_id: string; message_id: string | null; status: string; submission_state: string;
  input: ChatImageInput; result?: ImagePart[]; credits_used: number;
  reference_previews?: Array<{ index: number; url: string | null; available: boolean }>;
  current_attempt?: boolean; context_revision?: number | null;
  can_stop: boolean; can_replay: boolean; cancel_explanation: string;
  feedback?: { rating: 'helpful' | 'not_helpful' };
  platform_cost?: { reason: string; refunded_user_credits: number; estimated_provider_credits: number; evidence: string };
}
export interface ChatImageEstimate {
  per_image_credits: number; total_credits: number; image_count: number;
  acceptance_enabled: boolean; within_budget: boolean; max_requests: number; max_credits: number;
  max_concurrent_requests?: number;
}
export interface ChatImageReceipt {
  task_id: string; message_id: string; conversation_id: string;
  status: 'submitted'; submission_state: string; estimated_credits: number; context_revision?: number | null;
}
export const chatImageService = {
  async estimate(input: ChatImageInput): Promise<ChatImageEstimate> {
    return (await api.post<ChatImageEstimate>('/tasks/image/estimate', {
      mode: input.mode, model: input.model, aspect_ratio: input.aspect_ratio,
      resolution: input.resolution, output_format: input.output_format,
      ...(input.background ? { background: input.background } : {}),
      reference_count: input.references.length, image_count: 1,
    })).data;
  },
  async details(taskId: string): Promise<ChatImageDetails> {
    return request<ChatImageDetails>({ url: `/tasks/${encodeURIComponent(taskId)}/image`, expectedOwner: sendOwner() });
  },
  async replay(taskId: string, requestId: string): Promise<ChatImageReceipt> {
    return request<ChatImageReceipt>({ method: 'POST', url: `/tasks/${taskId}/image/replay`,
      expectedOwner: sendOwner(), data: { request_id: requestId } });
  },
  async stop(taskId: string): Promise<{ outcome: string; message?: string }> {
    return (await api.post(`/tasks/${taskId}/image/stop`)).data;
  },
  async feedback(taskId: string, rating: 'helpful' | 'not_helpful',
    origin?: { message_id: string; conversation_id: string }): Promise<void> {
    const expectedOwner = sendOwner();
    if (!expectedOwner.userId || !taskId) throw new Error('缺少反馈对象');
    const result = await request<{ rating: string }>({ method: 'PUT', expectedOwner,
      url: `/tasks/${encodeURIComponent(taskId)}/image/feedback`, data: { rating, ...origin } });
    if (result?.rating !== rating) throw new Error('反馈尚未核实');
  },
};
