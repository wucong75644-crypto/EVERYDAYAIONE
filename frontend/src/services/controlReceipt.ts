import type { ControlReceipt, ControlResponse } from './message';
import type { Message } from '../types/message';

export const resumeOutcomes = new Set(['resumed', 'already_pending', 'enqueued', 'already_enqueued']);

export function matchesControl(receipt: ControlReceipt, source: Message) {
  if (receipt.conversation_id && receipt.conversation_id !== source.conversation_id) return false;
  if (receipt.assistant_message_id && receipt.assistant_message_id !== source.id) return false;
  if (source.task_id && ![receipt.task_id, receipt.external_task_id, receipt.client_task_id].includes(source.task_id)) return false;
  return source.execution_attempt === undefined || receipt.execution_attempt === source.execution_attempt;
}

/** Action feedback only. A returned count cannot overwrite a task snapshot. */
export function controlNotice(action: 'pause' | 'cancel', result?: ControlResponse, source?: Message) {
  const verb = action === 'pause' ? '暂停' : '停止';
  const unknown = `未确认${verb}，请核对原任务进度。`;
  if (!result?.success || result.tasks?.length !== 1) return unknown;
  const item = result.tasks[0];
  if (source && !matchesControl(item, source)) return unknown;
  if (item.outcome === 'requested' && result.requested_count === 1) {
    return action === 'pause' ? '已提交暂停请求，等待安全保存。' : '已提交停止请求，已派发操作仍需核实。';
  }
  if (action === 'pause' && result.paused_count === 1 && ['paused','already_paused'].includes(item.outcome)) {
    return '任务已确认暂停，等待同步进度。';
  }
  if (action === 'cancel' && result.cancelled_count === 1 && ['cancelled','already_cancelled'].includes(item.outcome)) {
    return '已确认停止任务，已派发操作仍需核实。';
  }
  if (item.outcome === 'terminal') return '任务已经结束，请核对实际结果。';
  return unknown;
}
