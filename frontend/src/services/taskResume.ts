import type { ResumeTaskResponse } from './message';
import { resumeOutcomes } from './controlReceipt';
type Delivery = {
  beginStreaming: (conversationId: string, messageId: string) => void;
  subscribe: (taskId: string, conversationId: string) => void;
  reload: () => Promise<void>;
};

/** Apply a real resume receipt; a continuation must never reset its source message. */
export async function applyTaskResume(
  response: ResumeTaskResponse, conversationId: string, sourceMessageId: string, delivery: Delivery,
): Promise<boolean> {
  if (!response.success || !response.resumed_count) return false;
  const tasks = response.tasks?.filter(item => resumeOutcomes.has(item.outcome ?? '')
    && (!item.conversation_id || item.conversation_id === conversationId));
  if (!tasks || tasks.length !== 1) return false;
  const [task] = tasks;
  const taskId = task.client_task_id || task.external_task_id || task.task_id;
  const separate = !!task.logical_task_id || task.outcome !== 'resumed'
    || (!!task.assistant_message_id && task.assistant_message_id !== sourceMessageId);
  if (!separate) {
    if (!taskId) return false;
    delivery.beginStreaming(conversationId, sourceMessageId);
    delivery.subscribe(taskId, conversationId);
    return true;
  } else if (taskId && task.assistant_message_id && (task.assistant_message_id !== sourceMessageId || !task.logical_task_id)) {
    delivery.subscribe(taskId, conversationId);
  }
  // The resume already committed. A failed read must not suggest resending it.
  try { await delivery.reload(); } catch { /* Later WS/history refresh recovers it. */ }
  return true;
}
