import { projectToolSteps } from '../../../utils/toolStepProjection';
import { toolStepReceipt } from './toolStepReceipt';
import type { Message, ToolStepPart } from '../../../types/message';

const internal = new Set([
  'resume_task_execution',
  'start_task_execution', 'propose_task_revision', 'update_task_plan',
  'save_task_text', 'complete_task_step', 'review_task_plan',
  'bind_task_image_sources', 'import_task_result', 'import_task_receipt',
  'import_task_code_result', 'read_task_result', 'read_task_write_result',
  'read_task_scheduled_result', 'read_task_code_result',
]);
const reuse = new Set([
  'find_task_text', 'read_task_text', 'reuse_task_text',
  'reuse_task_image', 'import_task_source',
]);

// Derive the correction only from explicit links on the current, permission-filtered
// message. An old receipt, matching name or subsequent success is insufficient.
function correctedSteps(steps: Map<number, ToolStepPart>, hidden: Set<number>) {
  const corrected = new Map<ToolStepPart, '已纠正' | '参数已纠正'>();
  const byId = new Map<string, number | null>();
  steps.forEach((step, index) => {
    const id = step.tool_call_id;
    if (typeof id === 'string' && id.trim()) byId.set(id, byId.has(id) ? null : index);
  });
  steps.forEach((step, index) => {
    const links = step.resolves_tool_call_ids;
    if (hidden.has(index) || byId.get(step.tool_call_id) !== index || !Array.isArray(links)) return;
    const result = toolStepReceipt(step);
    const facts = step.business_facts;
    if (facts?.dispatch !== 'started' || facts.has_more || facts.truncated || result.partial) return;
    const submitted = result.accepted && facts.business_status === 'waiting'
      && (facts.submission_state === 'accepted' || facts.submission_state === 'submitted');
    const argumentsOnly = step.resolution_kind === 'arguments';
    if (argumentsOnly) {
      if (links.length !== 1 || !result.successful || !['complete', 'unknown'].includes(facts.coverage)) return;
    } else if (!submitted && !(result.successful && facts.coverage === 'complete')) return;
    for (const id of links) {
      const target = byId.get(id);
      if (target == null || target >= index || hidden.has(target)) continue;
      const previous = steps.get(target)!;
      const prior = toolStepReceipt(previous);
      const old = previous.business_facts;
      if (argumentsOnly && (previous.error_category !== 'arguments' || previous.execution_status !== 'not_started'
          || old?.dispatch !== 'not_started' || old.business_status !== 'not_started'
          || old.submission_state !== 'not_dispatched')) continue;
      if (step.tool_name && previous.tool_name === step.tool_name && previous.status === 'error'
          && !prior.uncertain && !prior.partial && !prior.isCancelled && !prior.pending
          && previous.execution_status !== 'accepted'
          && (!previous.business_facts || ['error', 'timeout', 'not_started'].includes(previous.business_facts.business_status))
          && !['accepted', 'submitted', 'completed'].includes(previous.business_facts?.submission_state ?? '')) {
        corrected.set(previous, argumentsOnly ? '参数已纠正' : '已纠正');
      }
    }
  });
  return corrected;
}

export function taskStepPresentation(content: Message['content']) {
  // Other legacy steps keep their original presentation. Internal saving is
  // hidden in both old and new transcripts without deleting diagnostic data.
  const steps = projectToolSteps(content);
  const modern = content.some(part => part.type === 'task_progress' && part.presentation === 'model_directed')
    || Array.from(steps.values()).some(step => step.presentation === 'model_directed');
  // Saving is an internal operation, including in persisted older messages.
  // Terminal save failures are explained by the delivered business notice.
  const hidden = new Set<number>();
  const recovery = new Set<number>();
  steps.forEach((part, index) => {
    if (part.tool_name === 'save_task_text') {
      hidden.add(index);
      return;
    }
    if (!modern) return;
    // Keep actionable failures visible until a real final task status is
    // available. Coalescing must not turn an unsuccessful reuse into success.
    if (part.status === 'error' || part.status === 'cancelled') return;
    if (internal.has(part.tool_name)) hidden.add(index);
    if (reuse.has(part.tool_name)) {
      recovery.add(index);
    }
  });
  return { steps, hidden, recovery, corrected: correctedSteps(steps, hidden) };
}

export function needsDirectAction(step: ToolStepPart) {
  return step.execution_status === 'confirmation_required'
    || step.business_facts?.submission_state === 'confirmation_required'
    || !!step.result_files?.length;
}

/** Only group visible neighbours. Keep original offsets for quotes and media. */
export function toolRuns(content: Message['content'], { steps, hidden }: ReturnType<typeof taskStepPresentation>) {
  const runs = new Map<number, number[]>();
  let current: number[] | undefined;
  content.forEach((part, index) => {
    if (part.type === 'task_progress' || (part.type === 'text' && !part.text)
        || (part.type === 'thinking' && !part.text && part.duration_ms == null)) return;
    if (part.type !== 'tool_step') {
      current = undefined;
      return;
    }
    const step = steps.get(index);
    if (!step || hidden.has(index) || step.tool_name === 'save_task_image_plan'
        || step.tool_name === 'get_conversation_context') return;
    // A confirmation or a download must remain directly accessible.
    if (needsDirectAction(step)) {
      runs.set(index, [index]);
      current = undefined;
      return;
    }
    if (!current) {
      current = [];
      runs.set(index, current);
    }
    current.push(index);
  });
  return runs;
}
