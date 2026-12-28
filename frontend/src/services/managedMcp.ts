import api, { type RequestOwner } from './api';

export interface Profile { profile_id: string; profile_version: string; label: string }
export interface Definition {
  name: string; remote_name: string; digest: string; description: string;
  input_schema: unknown; output_schema: unknown; annotations: unknown; examples: unknown[];
}
export interface Installation {
  instance_id: string; profile_id: string; profile_version: string; profile_current: boolean;
  credential_version: number; credential_configured: boolean; credential_mine: boolean;
  revision: number; enabled: boolean; removed: boolean;
  health: 'untested' | 'checking' | 'connected' | 'error';
  snapshot_digest: string | null; tools: Definition[]; approved: string[];
}
export interface Catalog { available: boolean; profiles: Profile[]; instances: Installation[] }
export type Change =
  | { action: 'install'; profile_id: string; profile_version: string }
  | { action: 'rotate'; credential: string }
  | { action: 'approve'; snapshot_digest: string; digests: string[] }
  | { action: 'enable' | 'disable' | 'uninstall' | 'revoke' | 'probe' | 'discover' };
export interface Ticket {
  request_id: string; action: Change['action']; instance_id?: string; profile_id: string;
  revision: number; profile_version: string;
  snapshot_digest?: string; digests?: string[];
}
export interface Receipt {
  request_id: string; action: Change['action']; instance_id: string; revision: number;
  pending: boolean; replayed: boolean; error?: 'incompatible' | 'timeout' | 'failed' | 'review_failed';
}

export function managedMcp(owner: RequestOwner, signal: AbortSignal) {
  const base = `/org/${encodeURIComponent(owner.orgId || '')}/mcp-connectors`;
  async function send<T>(path: string, data?: object): Promise<T> {
    // Preserve owner checks. Handle HTTP statuses here so the 401 interceptor never replays a change.
    const config = { url: base + path, method: data ? 'POST' : 'GET', data, signal,
      expectedOwner: owner, validateStatus: () => true };
    const response = await api.request<{ success: boolean; data: T }>(config);
    if (response.status !== 200 || response.data?.success !== true) {
      throw Object.assign(new Error('管理请求未核实'), { status: response.status });
    }
    return response.data.data;
  }
  return {
    list: () => send<Catalog>('/installations'),
    change: (ticket: Ticket, change: Change, revision: number) =>
      send<Receipt>('/changes', { ...change, request_id: ticket.request_id,
        expected_revision: revision, ...(ticket.instance_id ? { instance_id: ticket.instance_id } : {}) }),
    lookup: (id: string) => send<Partial<Receipt>>('/receipts/' + encodeURIComponent(id)),
  };
}
