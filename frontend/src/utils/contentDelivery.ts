/** Host delivery metadata never carries or reconstructs the model's body. */
export type ContentTextPosition = { content_delivery_id: string; content_offset: number };
export type ContentDeliveryStatus = {
  type: 'content_delivery_status';
  content_delivery_id: string;
  content_artifact_id?: string;
  content_incomplete?: boolean;
  content_body_state?: 'streaming' | 'complete' | 'interrupted';
  content_registration_state?: 'not_required' | 'pending' | 'committed' | 'failed' | 'unconfirmed';
  content_bytes: number;
  content_delivery_final?: boolean;
};

export const textBytes = (text: string): number => new TextEncoder().encode(text).length;

export function contentTextPosition(value: unknown): ContentTextPosition | undefined {
  if (!value || typeof value !== 'object') return;
  const row = value as Record<string, unknown>;
  if (typeof row.content_delivery_id === 'string' && row.content_delivery_id
    && Number.isSafeInteger(row.content_offset) && (row.content_offset as number) >= 0) {
    return { content_delivery_id: row.content_delivery_id, content_offset: row.content_offset as number };
  }
}

export function contentDeliveryStatus(value: unknown): ContentDeliveryStatus | undefined {
  if (!value || typeof value !== 'object') return;
  const row = value as Record<string, unknown>;
  if (row.type !== 'content_delivery_status' || typeof row.content_delivery_id !== 'string'
    || !row.content_delivery_id || !Number.isSafeInteger(row.content_bytes) || (row.content_bytes as number) < 0) return;
  const body = row.content_body_state;
  const registration = row.content_registration_state;
  const identified = typeof row.content_artifact_id === 'string' && !!row.content_artifact_id;
  const modern = body !== undefined || registration !== undefined;
  if (modern) {
    if (body !== undefined && !['streaming', 'complete', 'interrupted'].includes(body as string)) return;
    if (registration !== undefined && !['not_required', 'pending', 'committed', 'failed', 'unconfirmed'].includes(registration as string)) return;
    if (registration === 'committed' && (!identified || body === 'interrupted')) return;
    if (identified && registration !== 'committed') return;
  } else if (!identified || row.content_incomplete !== false) return;
  return { type: 'content_delivery_status', content_delivery_id: row.content_delivery_id,
    content_bytes: row.content_bytes as number,
    ...(identified ? { content_artifact_id: row.content_artifact_id as string } : {}),
    ...(typeof row.content_incomplete === 'boolean' ? { content_incomplete: row.content_incomplete } : {}),
    ...(body !== undefined ? { content_body_state: body as ContentDeliveryStatus['content_body_state'] } : {}),
    ...(registration !== undefined ? { content_registration_state: registration as ContentDeliveryStatus['content_registration_state'] } : {}),
    ...(typeof row.content_delivery_final === 'boolean' ? { content_delivery_final: row.content_delivery_final } : {}) };
}
