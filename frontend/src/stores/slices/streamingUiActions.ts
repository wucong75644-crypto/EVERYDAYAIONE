/** Ephemeral streaming UI actions extracted from the main Zustand slice factory. */

import type { StateCreator } from 'zustand';
import type { ContentPart, ToolStepPart } from '../../types/message';
import type { StreamingSlice, StreamingSliceDeps } from './streamingSlice';
import { inheritStreamingTextDisplaySnapshot } from '../../utils/streamingTextDisplay';

type SliceState = StreamingSlice & StreamingSliceDeps;
type SetState = Parameters<StateCreator<SliceState, [], [], StreamingSlice>>[0];
type GetState = Parameters<StateCreator<SliceState, [], [], StreamingSlice>>[1];
type UiActionKeys =
  | 'appendStreamingThinking'
  | 'getStreamingThinking'
  | 'setAgentStepHint'
  | 'clearAgentStepHint'
  | 'setSuggestions'
  | 'clearSuggestions'
  | 'updateContentBlock'
  | 'setToolConfirmRequest'
  | 'setIsSending';

/** A terminal replay may arrive without a preview. Distinct receipts must not overwrite each other. */
export function mergeToolStep(content: ContentPart[], callId: string, updates: Partial<ToolStepPart>) {
  const source = updates.business_facts?.source_ref;
  const terminal = updates.status && updates.status !== 'running';
  const sameCall = (part: ContentPart): part is ToolStepPart => part.type === 'tool_step'
    && part.tool_call_id === callId && (!updates.tool_name || updates.tool_name === part.tool_name);
  const complete = updates.type === 'tool_step' && updates.tool_call_id === callId && updates.tool_name && updates.status;
  if (complete && updates.business_facts?.restricted) {
    // An authorization change invalidates previous outputs even on an incremental replay.
    const restricted = { ...updates } as ToolStepPart;
    delete restricted.input;
    delete restricted.code;
    const index = content.findIndex(sameCall);
    if (index < 0) content.push(restricted);
    else {
      content[index] = restricted;
      for (let i = content.length - 1; i > index; --i) {
        if (sameCall(content[i])) content.splice(i, 1);
      }
    }
    return true;
  }
  if (content.some(part => sameCall(part) && part.business_facts?.restricted)) return false;
  const index = content.findIndex(part => sameCall(part)
    && ((!terminal && !source) || part.status === 'running' || source === part.business_facts?.source_ref));
  const previous = content[index];
  if (previous?.type === 'tool_step') {
    if (updates.status === 'running' && (previous.status !== 'running'
      || (!previous.execution_status && updates.execution_status === 'not_started'))) return false;
    if (terminal && previous.status !== 'running' && !source && updates.tool_name && updates.tool_call_id === callId) {
      content[index] = updates as ToolStepPart;
      return true;
    }
    content[index] = { ...previous, ...updates,
      execution_status: updates.status ? updates.execution_status : previous.execution_status };
    return true;
  }
  if (!complete) return false;
  content.push(updates as ToolStepPart);
  return true;
}

export function createStreamingUiActions(
  set: SetState,
  get: GetState,
): Pick<StreamingSlice, UiActionKeys> {
  return {
    updateContentBlock: (conversationId, toolCallId, updates) => {
      set((state) => {
        const streamingId = state.streamingMessages.get(conversationId);
        const list = state.optimisticMessages.get(conversationId);
        if (!streamingId || !list) return state;
        const targetIndex = list.findIndex((message) => message.id === streamingId);
        if (targetIndex === -1) return state;
        const target = list[targetIndex];
        const content = inheritStreamingTextDisplaySnapshot([...target.content], target.content);
        if (!mergeToolStep(content, toolCallId, updates)) return state;
        const updatedList = [...list];
        updatedList[targetIndex] = { ...target, content };
        const optimisticMessages = new Map(state.optimisticMessages);
        optimisticMessages.set(conversationId, updatedList);
        return { optimisticMessages };
      });
    },
    appendStreamingThinking: (conversationId, chunk) => {
      set((state) => {
        const streamingThinking = new Map(state.streamingThinking);
        const previous = streamingThinking.get(conversationId) || '';
        streamingThinking.set(conversationId, previous + chunk);
        return { streamingThinking };
      });
    },
    getStreamingThinking: (conversationId) => (
      get().streamingThinking.get(conversationId) || ''
    ),
    setAgentStepHint: (conversationId, hint) => {
      set((state) => {
        const agentStepHint = new Map(state.agentStepHint);
        agentStepHint.set(conversationId, hint);
        return { agentStepHint };
      });
    },
    clearAgentStepHint: (conversationId) => {
      set((state) => {
        const agentStepHint = new Map(state.agentStepHint);
        agentStepHint.delete(conversationId);
        return { agentStepHint };
      });
    },
    setSuggestions: (conversationId, suggestions) => {
      set((state) => {
        const nextSuggestions = new Map(state.suggestions);
        nextSuggestions.set(conversationId, suggestions);
        return { suggestions: nextSuggestions };
      });
    },
    clearSuggestions: (conversationId) => {
      set((state) => {
        const nextSuggestions = new Map(state.suggestions);
        nextSuggestions.delete(conversationId);
        return { suggestions: nextSuggestions };
      });
    },
    setToolConfirmRequest: (request) => set({ toolConfirmRequest: request }),
    setIsSending: (sending) => set({ isSending: sending }),
  };
}
