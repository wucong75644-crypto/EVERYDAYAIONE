import { mergeMessages } from '../../../hooks/useUnifiedMessages';
import type { Message } from '../../../types/message';

const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i;

// Match the displayed chronology, never fall back past a newer visible answer.
export function imageGrantSource(conversation: string | null, persisted?: Message[], optimistic?: Message[]) {
  if (!conversation || !persisted?.length) return null;
  const rows = mergeMessages(persisted, optimistic);
  for (let i = rows.length - 1; i >= 0; i--) {
    const row = rows[i];
    if (row.conversation_id !== conversation || row.role !== 'assistant'
        || (row.message_kind && row.message_kind !== 'conversation')) continue;
    const visible = row.content.some(part => part.type === 'text' ? part.text?.trim()
      : ['image', 'audio', 'video', 'file'].includes(part.type));
    if (!visible) continue;
    if (row.status !== 'completed' || row.error || row.is_error || !uuid.test(row.id)
        || !persisted.includes(row) || !row.content.some(part => part.type === 'text' && part.text?.trim())
        || row.content.some(part => part.type === 'text' && part.content_incomplete)) return null;
    // UI hint only. The server still verifies the live target, ownership and limits.
    const pending = row.content.filter(part => part.type === 'text' && part.content_artifact_id
      && part.image_confirmation_pending === true && part.text?.trim());
    return pending.length === 1 ? row.id : null;
  }
  return null;
}
