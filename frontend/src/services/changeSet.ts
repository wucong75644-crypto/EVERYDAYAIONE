/** ChangeSet 状态/审计客户端；不提供直接写业务对象的通用方法。 */
import api, { request, type RequestOwner } from './api';
import type { ChangeSet, ChangeSetTimeline } from '../types/changeset';

interface ApiResponse<T> {
  success: boolean;
  data: T;
}

const BASE = '/change-sets';

export const changeSetService = {
  async get(id: string, expectedOwner?: RequestOwner): Promise<ChangeSet> {
    if (expectedOwner) {
      const result = await request<ApiResponse<ChangeSet>>({ url: `${BASE}/${encodeURIComponent(id)}`, expectedOwner });
      if (!result.success || result.data.id !== id) throw new Error('候选未核实');
      return result.data;
    }
    const res = await api.get<ApiResponse<ChangeSet>>(`${BASE}/${id}`);
    return res.data.data;
  },

  async listActive(resourceType?: string): Promise<ChangeSet[]> {
    const res = await api.get<ApiResponse<ChangeSet[]>>(`${BASE}/active`, {
      params: resourceType ? { resource_type: resourceType } : undefined,
    });
    return res.data.data;
  },

  async timeline(id: string): Promise<ChangeSetTimeline> {
    const res = await api.get<ApiResponse<ChangeSetTimeline>>(`${BASE}/${id}/timeline`);
    return res.data.data;
  },

  async cancel(id: string, reason = ''): Promise<ChangeSet> {
    const res = await api.post<ApiResponse<ChangeSet>>(`${BASE}/${id}/cancel`, { reason });
    return res.data.data;
  },

  async confirm(id: string, confirmation?: { expected_change_set_revision: number; content_sha256: string }, expectedOwner?: RequestOwner): Promise<ChangeSet> {
    if (expectedOwner) {
      const result = await request<ApiResponse<ChangeSet>>({
        method: 'POST', url: `${BASE}/${encodeURIComponent(id)}/confirm`, data: confirmation, expectedOwner,
      });
      if (!result.success || result.data.id !== id) throw new Error('确认结果未核实');
      return result.data;
    }
    const res = await api.post<ApiResponse<ChangeSet>>(`${BASE}/${id}/confirm`, confirmation);
    return res.data.data;
  },

  async recover(id: string, idempotencyKey?: string): Promise<ChangeSet> {
    const res = await api.post<ApiResponse<ChangeSet>>(`${BASE}/${id}/recover`, {
      ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
    });
    return res.data.data;
  },
};
