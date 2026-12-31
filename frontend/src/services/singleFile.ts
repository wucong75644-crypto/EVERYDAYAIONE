import { request, type RequestOwner } from './api';

export function singleFile(id: string, expectedOwner: RequestOwner) {
  const base = `/conversations/${encodeURIComponent(id)}/messages/single-file/v1`;
  const read = { method: 'GET', expectedOwner, headers: { 'Cache-Control': 'no-store' }, timeout: 5000 };
  return {
    capabilities: () => request<{ enabled: boolean; restricted?: boolean }>({
      ...read, url: base + '/capabilities',
    }),
    select: (path: string) => request<{ single_file_ref: string }>({
      method: 'POST', url: base + '/select', data: { path }, expectedOwner,
    }),
    generate: (ref: string, text: string, task: string) => {
      const requestId = crypto.randomUUID();
      return request({
        method: 'POST', url: base + '/generate', expectedOwner, timeout: 60000,
        headers: { 'Idempotency-Key': requestId },
        data: {
          operation: 'send', generation_type: 'chat', single_file_ref: ref,
          client_request_id: requestId, assistant_message_id: crypto.randomUUID(),
          client_task_id: task, content: [{ type: 'text', text }],
        },
      });
    },
    result: (signal: AbortSignal) => request<{ status: 'available' | 'unavailable'; text?: string }>({
      ...read, url: base + '/result', signal,
    }),
    revoke: () => request<{ status: 'revoked' | 'unavailable' }>({ method: 'POST', url: base + '/revoke', expectedOwner }),
  };
}
