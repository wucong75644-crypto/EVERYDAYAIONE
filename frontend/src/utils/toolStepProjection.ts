import type { ContentPart, ToolStepPart } from '../types/message';
import { toolStepState } from './toolStepState';

function conflictStep(step: ToolStepPart): ToolStepPart {
  return {
    type: 'tool_step', tool_name: step.tool_name, tool_call_id: step.tool_call_id,
    status: 'unknown', projection_conflict: true, presentation: step.presentation,
    business_facts: { dispatch: 'unknown', coverage: 'unknown', business_status: 'unknown',
      source_ref: step.business_facts?.source_ref },
  };
}

const workspaceNotice = '操作已结束。仅显示当前可核实的工作区条目。';

/** A restricted receipt invalidates the whole call, including earlier attempts.
 * Only keep structural fields and the public notice, never the trailing listing. */
export function publicStep(step: ToolStepPart): ToolStepPart {
  if (!['running', 'completed', 'cancelled', 'error', 'unknown'].includes(step.status)) {
    step = { ...step, status: 'unknown' };
  }
  if (!step.business_facts?.restricted) {
    return step.projection_conflict || toolStepState(step).conflict ? conflictStep(step) : step;
  }
  return {
    type: 'tool_step', tool_name: step.tool_name, tool_call_id: step.tool_call_id,
    status: step.status, execution_status: step.execution_status,
    ...(step.presentation === 'model_directed' ? { presentation: step.presentation } : {}),
    business_facts: { restricted: true, dispatch: 'unknown', coverage: 'unknown', business_status: 'unknown' },
    ...(typeof step.output === 'string' && step.output.split('\n', 1)[0] === workspaceNotice ? { output: workspaceNotice } : {}),
  };
}

function identity(step: ToolStepPart) {
  return JSON.stringify([step.tool_call_id, step.tool_name]);
}

/** History keeps original slots because quotes and attachments refer to content indices. */
export function narrowHistory(parts: ContentPart[]): ContentPart[] {
  const denied = new Map<string, ToolStepPart>();
  for (const part of parts) {
    if (part.type === 'tool_step' && part.business_facts?.restricted && part.tool_call_id && part.tool_name) {
      denied.set(identity(part), publicStep(part));
    }
  }
  if (!denied.size) return parts;
  return parts.map(part => part.type === 'tool_step' ? denied.get(identity(part)) ?? part : part);
}

/** Select an exact receipt, or upgrade a single unbound preview. Never use display text. */
export function mergeToolStep(content: ContentPart[], callId: string, updates: Partial<ToolStepPart>) {
  if (updates.type === 'tool_step' && updates.tool_call_id === callId && updates.tool_name) {
    updates = publicStep(updates as ToolStepPart);
  }
  const complete = updates.type === 'tool_step' && updates.tool_call_id === callId && updates.tool_name && updates.status;
  const candidates: number[] = [];
  content.forEach((part, i) => {
    if (part.type === 'tool_step' && part.tool_call_id === callId
        && (!updates.tool_name || part.tool_name === updates.tool_name)) candidates.push(i);
  });
  const stepAt = (i: number) => content[i] as ToolStepPart;
  if (complete && updates.business_facts?.restricted) {
    const restricted = updates as ToolStepPart;
    if (!candidates.length) content.push(restricted);
    else {
      content[candidates[0]] = restricted;
      for (let i = candidates.length - 1; i > 0; i--) content.splice(candidates[i], 1);
    }
    return true;
  }
  if (candidates.some(i => stepAt(i).business_facts?.restricted)) return false;
  const source = updates.business_facts?.source_ref;
  const exact = candidates.filter(i => stepAt(i).business_facts?.source_ref === source);
  if (exact.length > 1 || (!updates.tool_name && candidates.length !== 1)) return false;
  let index = exact[0];
  if (index === undefined && candidates.length === 1) {
    const only = stepAt(candidates[0]);
    if ((!source && !complete) || (!only.business_facts?.source_ref && only.status === 'running')) {
      index = candidates[0];
    }
  }
  if (index === undefined) {
    if (!complete || (!source && updates.status === 'running' && candidates.length)) return false;
    content.push(updates as ToolStepPart);
    return true;
  }
  const previous = stepAt(index);
  if (previous.projection_conflict) return false;
  if (complete) {
    const next = updates as ToolStepPart;
    const oldState = toolStepState(previous);
    const newState = toolStepState(next);
    if (next.projection_conflict || (oldState.successful && newState.failed)
        || (oldState.failed && newState.successful)) {
      content[index] = conflictStep(next);
      return true;
    }
    if ((oldState.successful || oldState.failed) && newState.accepted) return false;
    // An earlier copy of the same terminal receipt may lack the later explicit correction.
    if (previous.resolves_tool_call_ids && !next.resolves_tool_call_ids
        && previous.execution_status === next.execution_status
        && JSON.stringify(previous.business_facts) === JSON.stringify(next.business_facts)
        && ((oldState.successful && newState.successful) || (oldState.accepted && newState.accepted))) {
      updates = { ...updates, resolution_kind: previous.resolution_kind, resolves_tool_call_ids: previous.resolves_tool_call_ids };
    }
  }
  if (updates.status === 'running' && (previous.status !== 'running'
      || (!previous.execution_status && updates.execution_status === 'not_started'))) return false;
  if (updates.status === 'unknown' && !['running', 'unknown'].includes(previous.status)) return false;
  content[index] = complete && previous.status !== 'running' ? updates as ToolStepPart : {
    ...previous, ...updates, execution_status: updates.status ? updates.execution_status : previous.execution_status,
    ...(complete && updates.status !== 'running' ? {
      resolution_kind: updates.resolution_kind, error_category: updates.error_category,
      business_facts: updates.business_facts, resolves_tool_call_ids: updates.resolves_tool_call_ids,
    } : {}),
    ...(updates.status && previous.result_files ? { result_files: updates.result_files } : {}),
  };
  return true;
}

/** The first slot of each distinct invocation remains the anchor across replay. */
export function projectToolSteps(content: readonly ContentPart[]): Map<number, ToolStepPart> {
  const groups = new Map<string, { steps: ToolStepPart[]; slots: number[] }>();
  const result = new Map<number, ToolStepPart>();
  content.forEach((part, index) => {
    if (part.type !== 'tool_step') return;
    if (!part.tool_call_id || !part.tool_name) {
      result.set(index, publicStep(part));
      return;
    }
    const key = identity(part);
    const group = groups.get(key) ?? { steps: [] as ToolStepPart[], slots: [] as number[] };
    groups.set(key, group);
    mergeToolStep(group.steps, part.tool_call_id, part);
    if (group.steps.length > group.slots.length) group.slots.push(index);
    group.slots.length = group.steps.length;
  });
  for (const { steps, slots } of groups.values()) {
    steps.forEach((step, index) => result.set(slots[index], step));
  }
  return result;
}

export function restoreToolSteps(content: ContentPart[]): ContentPart[] {
  const steps = projectToolSteps(content);
  return content.flatMap<ContentPart>((part, i) => part.type === 'tool_step' ? steps.get(i) ?? [] : part);
}
