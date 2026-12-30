import type { SkillAssetSummary, SkillTemplateVariable } from './skillAdmin';
import api, { request } from './api';
import { sendOwner } from './sendReceipts';
import type { ChangeSet } from '../types/changeset';

interface ApiResponse<T> { success: boolean; data: T }

export interface SkillCandidateEdit {
  expected_revision: number;
  name: string;
  description: string;
  body: string;
  task_modes: string[];
  triggers: string[];
  input_requirements: string[];
  open_questions: string[];
}

export interface SkillTrialEstimate {
  image_trial_enabled?: boolean;
  text_to_image: { model_id: string; image_count: number; estimated_credits: number };
  image_to_image: { model_id: string; image_count: number; estimated_credits: number };
  reference_images: Array<{ url: string; preview_url: string; name: string; message_id: string }>;
}

export interface SkillTrialRequest {
  expected_revision: number;
  content_sha256: string;
  mode: 'text' | 'image';
  input_text: string;
  idempotency_key: string;
  aspect_ratio?: string;
  reference_image_urls?: string[];
}

export interface SkillTrialResult {
  trial_id: string;
  candidate_revision: number;
  content_sha256: string;
  mode: 'text' | 'image';
  output: string;
  model_id: string;
  images?: Array<{ url: string; thumbnail_url?: string; name: string }>;
  estimated_credits?: number;
  replayed: boolean;
  feedback_rating?: 'helpful' | 'not_helpful' | null;
  status?: 'running' | 'completed' | 'failed' | 'cancelled';
  image_task_id?: string;
  submission_state?: string;
  error?: string;
}

export interface SkillTrialHistory {
  enabled: boolean;
  runs: SkillTrialResult[];
}

export interface SkillChatProposal {
  access_preview?: { warnings: string[]; image: string } | null;
  conversation_id?: string;
  decision_reason?: string | null;
  id: string;
  skill_key: string;
  operation?: 'create' | 'update';
  target_package_id?: string | null;
  target_revision?: string | null;
  content: {
    description: string; body: string; catalog_metadata?: Record<string, unknown>;
    asset_summaries?: SkillAssetSummary[];
    template_variables?: Record<string, SkillTemplateVariable>;
  };
  content_sha256: string;
  version: number;
  status: 'awaiting_confirmation' | 'awaiting_review' | 'committed' | 'cancelled' | 'rejected' | 'expired';
  target_scope?: 'personal' | 'org' | 'platform' | null;
  result?: { message?: string; package_id?: string; status?: string };
  source_message_refs?: Array<{ message_id: string; role: string; content_sha256: string }>;
  source_scope?: string;
  feedback_rating?: 'helpful' | 'not_helpful' | null;
  available_targets?: { personal: boolean; org: boolean; platform: boolean };
}

export const skillCreationService = {
  async getChatProposal(proposalId: string): Promise<SkillChatProposal> {
    const response = await request<ApiResponse<SkillChatProposal>>({
      url: `/skills/authoring/proposals/chat/${encodeURIComponent(proposalId)}`, expectedOwner: sendOwner(),
    });
    if (!response.success || response.data.id !== proposalId) throw new Error('候选未核实');
    return response.data;
  },

  async confirmChatProposal(proposalId: string, data: {
    expected_version: number; content_sha256: string; target_scope: 'personal' | 'org' | 'platform';
    allow_model_selection?: boolean;
  }): Promise<SkillChatProposal> {
    const response = await api.post<ApiResponse<SkillChatProposal>>(
      `/skills/authoring/proposals/chat/${proposalId}/confirm`, data,
    );
    return response.data.data;
  },

  async cancelChatProposal(proposalId: string): Promise<boolean> {
    const response = await request<ApiResponse<{ proposal_id: string; cancelled: boolean }>>({
      method: 'POST', url: `/skills/authoring/proposals/chat/${encodeURIComponent(proposalId)}/cancel`,
      expectedOwner: sendOwner(),
    });
    return response.success && response.data.proposal_id === proposalId && response.data.cancelled === true;
  },

  async feedbackChatProposal(proposalId: string, rating: 'helpful' | 'not_helpful', feedback_text = ''): Promise<void> {
    const expectedOwner = sendOwner();
    if (!expectedOwner.userId || !proposalId) throw new Error('缺少反馈对象');
    const result = await request<ApiResponse<{saved: boolean}>>({ method: 'PUT', expectedOwner,
      url: `/skills/authoring/proposals/chat/${encodeURIComponent(proposalId)}/feedback`, data: { rating, feedback_text } });
    if (!result?.success || result.data?.saved !== true) throw new Error('反馈尚未核实');
  },

  async listPlatformChatProposals(): Promise<SkillChatProposal[]> {
    const response = await api.get<SkillChatProposal[] | ApiResponse<SkillChatProposal[]>>('/skills/admin/platform/chat-proposals');
    return Array.isArray(response.data) ? response.data : response.data.data;
  },

  async decidePlatformChatProposal(proposalId: string, action: 'approve' | 'reject', reason = ''): Promise<void> {
    await api.post(`/skills/admin/platform/chat-proposals/${proposalId}/decision`, { action, reason });
  },

  async revise(changeSetId: string, data: SkillCandidateEdit): Promise<ChangeSet> {
    const response = await api.put<ApiResponse<ChangeSet>>(
      `/skills/authoring/proposals/${changeSetId}/revision`, data,
    );
    return response.data.data;
  },

  async estimateTrial(changeSetId: string): Promise<SkillTrialEstimate> {
    const response = await api.get<ApiResponse<SkillTrialEstimate>>(
      `/skills/authoring/proposals/${changeSetId}/trials/estimate`,
    );
    return response.data.data;
  },

  async listTrials(changeSetId: string): Promise<SkillTrialHistory> {
    const response = await request<ApiResponse<Array<Record<string, unknown>>> & { trial_enabled?: boolean }>({
      url: `/skills/authoring/proposals/${encodeURIComponent(changeSetId)}/trials`, expectedOwner: sendOwner(),
    });
    return {
      enabled: response.trial_enabled === true,
      runs: response.data.filter((row) => row.status === 'completed' || row.mode === 'image').map((row) => ({
        ...(row.result as Omit<SkillTrialResult, 'trial_id' | 'replayed'>),
        output: (row.result as Partial<SkillTrialResult>).output || '',
        mode: row.mode as SkillTrialResult['mode'], model_id: String(row.model_id),
        trial_id: typeof row.id === 'string' ? row.id : '',
        candidate_revision: Number(row.candidate_revision),
        content_sha256: String(row.content_sha256),
        replayed: true,
        feedback_rating: row.feedback_rating as SkillTrialResult['feedback_rating'],
        status: row.status as SkillTrialResult['status'],
      })),
    };
  },

  async runTrial(changeSetId: string, data: SkillTrialRequest): Promise<SkillTrialResult> {
    const response = await api.post<ApiResponse<SkillTrialResult>>(
      `/skills/authoring/proposals/${changeSetId}/trials`, data,
    );
    return response.data.data;
  },

  async feedback(trialId: string, rating: 'helpful' | 'not_helpful', feedback_text = ''): Promise<void> {
    const expectedOwner = sendOwner();
    if (!expectedOwner.userId || !trialId) throw new Error('缺少反馈对象');
    const result = await request<ApiResponse<{trial_id: string; feedback_rating: string}>>({
      method: 'PUT', expectedOwner, url: `/skills/authoring/proposals/trials/${encodeURIComponent(trialId)}/feedback`,
      data: { rating, feedback_text },
    });
    if (!result?.success || result.data?.trial_id !== trialId || result.data?.feedback_rating !== rating) {
      throw new Error('反馈尚未核实');
    }
  },
};
