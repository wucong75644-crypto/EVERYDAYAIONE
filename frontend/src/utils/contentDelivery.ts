/** Host delivery metadata never carries or reconstructs the model's body. */
export type ContentTextPosition = { content_delivery_id: string; content_offset: number };
export type ContentDeliveryStatus = {
  type: 'content_delivery_status';
  content_delivery_id: string;
  image_confirmation_pending?: boolean;
  content_artifact_id: string;
  content_incomplete: false;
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
  if (row.type === 'content_delivery_status' && typeof row.content_delivery_id === 'string'
    && row.content_delivery_id && typeof row.content_artifact_id === 'string' && row.content_artifact_id
    && row.content_incomplete === false && Number.isSafeInteger(row.content_bytes)
    && (row.content_bytes as number) >= 0) {
    return { type: 'content_delivery_status', content_delivery_id: row.content_delivery_id,
      content_artifact_id: row.content_artifact_id, content_incomplete: false, content_bytes: row.content_bytes as number,
      ...(row.image_confirmation_pending === true ? { image_confirmation_pending: true } : {}),
      ...(typeof row.content_delivery_final === 'boolean' ? { content_delivery_final: row.content_delivery_final } : {}) };
  }
}
