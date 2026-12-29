/** Per-send authority. Never store it in a draft, conversation settings or retries. */
export type ImageGrantOptions = { max_images: number; max_credits: number; items: number[] };

export type ImageGrant = ImageGrantOptions & { source_message_id: string };

export function validImageGrant(grant: ImageGrantOptions) {
  return Number.isInteger(grant.max_images) && grant.max_images >= 1 && grant.max_images <= 15
    && Number.isInteger(grant.max_credits) && grant.max_credits >= 1 && grant.max_credits <= 300
    && Array.isArray(grant.items) && (!grant.items.length || grant.items.length === grant.max_images)
    && grant.items.every(i => Number.isSafeInteger(i) && i >= 1 && i <= 100)
    && new Set(grant.items).size === grant.items.length;
}
