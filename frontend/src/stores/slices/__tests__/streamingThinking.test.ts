/**
 * StreamingSlice 思考内容方法单元测试
 *
 * 覆盖：appendStreamingThinking 追加、getStreamingThinking 查询、清理逻辑
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { create } from 'zustand';
import { createStreamingSlice, type StreamingSlice, type StreamingSliceDeps } from '../streamingSlice';

type TestStore = StreamingSlice & StreamingSliceDeps;

function createTestStore() {
  return create<TestStore>()((set, get, api) => ({
    messages: {},
    ...createStreamingSlice(set, get, api),
  }));
}

describe('streamingSlice - thinking methods', () => {
  let store: ReturnType<typeof createTestStore>;

  beforeEach(() => {
    store = createTestStore();
  });

  it('keeps Skill feedback during streaming and deduplicates checkpoint replay', () => {
    store.getState().startStreaming('conv_1', 'msg_1');
    const block = { type: 'skill_step' as const, step_id: 'manual-skill',
      status: 'completed' as const, name: '订单摘要', revision: 'v2' };
    store.getState().appendContentBlock('conv_1', block);
    store.getState().appendContentBlock('conv_1', block);
    expect(store.getState().optimisticMessages.get('conv_1')?.[0].content).toEqual([{ type: 'text', text: '' }, block]);
  });

  it('promotes the identical streamed draft to the saved item once', () => {
    const state = store.getState();
    state.startStreaming('conv_1', 'msg_1');
    state.appendStreamingContent('conv_1', '原文');
    state.appendStreamingContent('conv_1', '与限制。');
    const saved = { type: 'text' as const, content_artifact_id: 'content-1', text: '原文与限制。' };
    state.appendContentBlock('conv_1', saved);
    state.appendContentBlock('conv_1', saved);
    expect(store.getState().optimisticMessages.get('conv_1')?.[0].content).toEqual([saved]);
  });

  it('retains same-text independent blocks and folds only identical restored receipts', () => {
    const state = store.getState();
    state.startStreaming('conv_1', 'msg_1');
    const receipt = { type: 'tool_step', tool_call_id: 'a', tool_name: 'search', status: 'completed' } as const;
    const table = { type: 'text', text: '|方案|背景|\n|---|---|\n|二|浅灰色|\n' } as const;
    state.restoreStreamingBlocks('conv_1', [table, receipt, receipt, table], '');
    const saved = { ...table, content_artifact_id: 'another' };
    state.appendContentBlock('conv_1', saved);
    expect(store.getState().optimisticMessages.get('conv_1')?.[0].content).toEqual([table, receipt, table, saved]);
  });

  it('does not fold independent delivery IDs or replace their same-text prefixes', () => {
    const state = store.getState();
    state.startStreaming('conv_1', 'msg_1');
    const first = { type: 'text', text: '相同前言', content_delivery_id: 'other' } as const;
    const legacy = { type: 'text', text: first.text, content_artifact_id: 'old' } as const;
    const second = { type: 'text', text: first.text + '\n\n后续正文', content_delivery_id: 'body',
      content_replaces_text: first.text } as const;
    state.restoreStreamingBlocks('conv_1', [first], '');
    state.appendContentBlock('conv_1', legacy);
    state.appendContentBlock('conv_1', second);
    expect(store.getState().optimisticMessages.get('conv_1')?.[0].content).toEqual([first, legacy, second]);
  });

  it('keeps saved content separate from later progress and deduplicates replay', () => {
    const state = store.getState();
    state.startStreaming('conv_1', 'msg_1');
    const saved = { type: 'text' as const, content_artifact_id: 'content-1', text: '完整原文' };
    state.appendContentBlock('conv_1', saved);
    state.appendContentBlock('conv_1', saved);
    state.appendStreamingContent('conv_1', '已受理');
    state.replaceLastTextBlock('conv_1', { type: 'text', text: '已受理。' });
    const messages = store.getState().optimisticMessages.get('conv_1');
    expect(messages?.[0].content.filter(part => part.type === 'text' && part.text)).toEqual([
      saved, { type: 'text', text: '已受理。' },
    ]);
  });

  it('preserves a committed native delivery during later clarification and replay', () => {
    const state = store.getState();
    state.startStreaming('conv_1', 'msg_1');
    const saved = { type: 'text' as const, text: '# 完整正文',
      content_delivery_id: 'native-plan-delivery:one', content_incomplete: false };
    state.appendContentBlock('conv_1', saved);
    state.appendContentBlock('conv_1', { ...saved, text: '迟到的旧预览', content_incomplete: true });
    state.replaceLastTextBlock('conv_1', { type: 'text', text: '请选择下一步。' });
    state.appendContentBlock('conv_1', saved);
    expect(store.getState().optimisticMessages.get('conv_1')?.[0].content
      .filter(part => part.type === 'text' && part.text)).toEqual([
      saved, { type: 'text', text: '请选择下一步。' },
    ]);
  });

  it('replaces an incomplete preview even when it has a delivery ID', () => {
    const state = store.getState();
    state.startStreaming('conv_1', 'msg_1');
    state.appendContentBlock('conv_1', { type: 'text', text: '尚未完成',
      content_delivery_id: 'preview', content_incomplete: true });
    state.replaceLastTextBlock('conv_1', { type: 'text', text: '当前完整预览' });
    expect(store.getState().optimisticMessages.get('conv_1')?.[0].content
      .filter(part => part.type === 'text' && part.text)).toEqual([
      { type: 'text', text: '当前完整预览' },
    ]);
  });

  it('promotes the unchanged visible draft after silent parameter repair and ignores late previews', () => {
    const state = store.getState();
    state.startStreaming('conv_1', 'msg_1');
    const draft = { type: 'text' as const, text: '# 原稿\n\n完整正文和限制。',
      content_delivery_id: 'proposal-one', content_incomplete: true };
    state.appendContentBlock('conv_1', draft);
    // Parameter repair emits no replacement text; success adds storage identity.
    const saved = { ...draft, content_artifact_id: 'content-one', content_incomplete: false };
    state.appendContentBlock('conv_1', saved);
    state.appendContentBlock('conv_1', { ...draft, text: '# 迟到的旧片段' });
    expect(store.getState().optimisticMessages.get('conv_1')?.[0].content).toEqual([saved]);
  });

  describe('appendStreamingThinking', () => {
    it('should append chunk to empty thinking', () => {
      store.getState().appendStreamingThinking('conv_1', '思考');
      expect(store.getState().streamingThinking.get('conv_1')).toBe('思考');
    });

    it('should accumulate multiple chunks', () => {
      const { appendStreamingThinking } = store.getState();
      appendStreamingThinking('conv_1', '第一');
      appendStreamingThinking('conv_1', '第二');
      appendStreamingThinking('conv_1', '第三');

      expect(store.getState().streamingThinking.get('conv_1')).toBe('第一第二第三');
    });

    it('should maintain separate thinking per conversation', () => {
      const { appendStreamingThinking } = store.getState();
      appendStreamingThinking('conv_a', 'A的思考');
      appendStreamingThinking('conv_b', 'B的思考');

      expect(store.getState().streamingThinking.get('conv_a')).toBe('A的思考');
      expect(store.getState().streamingThinking.get('conv_b')).toBe('B的思考');
    });
  });

  describe('getStreamingThinking', () => {
    it('should return accumulated thinking for existing conversation', () => {
      store.getState().appendStreamingThinking('conv_1', '内容');
      expect(store.getState().getStreamingThinking('conv_1')).toBe('内容');
    });

    it('should return empty string for unknown conversation', () => {
      expect(store.getState().getStreamingThinking('nonexistent')).toBe('');
    });
  });

  describe('completeStreaming clears thinking', () => {
    it('should clear streamingThinking on completeStreaming', () => {
      const state = store.getState();
      // Setup: start streaming and add thinking
      state.startStreaming('conv_1', 'msg_1');
      state.appendStreamingThinking('conv_1', '思考中');

      expect(store.getState().streamingThinking.get('conv_1')).toBe('思考中');

      // Complete streaming should clear thinking
      store.getState().completeStreaming('conv_1');

      expect(store.getState().streamingThinking.get('conv_1')).toBeUndefined();
    });
  });

  describe('clearConversationStreaming', () => {
    it('clears transient stream state but preserves interrupted messages', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_streaming');
      state.appendStreamingThinking('conv_1', '思考中');
      state.setAgentStepHint('conv_1', '正在调用工具');
      state.setSuggestions('conv_1', ['继续']);
      const interrupted = {
        ...store.getState().optimisticMessages.get('conv_1')![0],
        status: 'interrupted' as const,
      };
      store.setState({
        optimisticMessages: new Map([['conv_1', [interrupted]]]),
      });
      state.addOptimisticMessage('conv_1', {
        id: 'msg_completed',
        conversation_id: 'conv_1',
        role: 'assistant',
        content: [{ type: 'text', text: '已提交' }],
        status: 'completed',
        created_at: new Date().toISOString(),
      });
      state.addOptimisticMessage('conv_1', {
        id: 'msg_image_pending',
        conversation_id: 'conv_1',
        role: 'assistant',
        content: [{ type: 'text', text: '图片生成中' }],
        status: 'pending',
        created_at: new Date().toISOString(),
        generation_params: { type: 'image' },
      });

      state.clearConversationStreaming('conv_1');

      const next = store.getState();
      expect(next.streamingMessages.has('conv_1')).toBe(false);
      expect(next.streamingThinking.has('conv_1')).toBe(false);
      expect(next.agentStepHint.has('conv_1')).toBe(false);
      expect(next.suggestions.has('conv_1')).toBe(false);
      expect(next.optimisticMessages.get('conv_1')?.map((m) => m.id)).toEqual([
        'msg_streaming',
        'msg_completed',
        'msg_image_pending',
      ]);
    });
  });
});

// ============================================================
// suggestions 相关测试
// ============================================================

describe('streamingSlice - suggestions', () => {
  let store: ReturnType<typeof createTestStore>;

  beforeEach(() => {
    store = createTestStore();
  });

  describe('setSuggestions', () => {
    it('should set suggestions for a conversation', () => {
      store.getState().setSuggestions('conv_1', ['建议一', '建议二']);
      expect(store.getState().suggestions.get('conv_1')).toEqual(['建议一', '建议二']);
    });

    it('should overwrite existing suggestions', () => {
      store.getState().setSuggestions('conv_1', ['旧建议']);
      store.getState().setSuggestions('conv_1', ['新建议']);
      expect(store.getState().suggestions.get('conv_1')).toEqual(['新建议']);
    });

    it('should maintain separate suggestions per conversation', () => {
      store.getState().setSuggestions('conv_a', ['A建议']);
      store.getState().setSuggestions('conv_b', ['B建议']);
      expect(store.getState().suggestions.get('conv_a')).toEqual(['A建议']);
      expect(store.getState().suggestions.get('conv_b')).toEqual(['B建议']);
    });
  });

  describe('clearSuggestions', () => {
    it('should clear suggestions for a conversation', () => {
      store.getState().setSuggestions('conv_1', ['建议']);
      store.getState().clearSuggestions('conv_1');
      expect(store.getState().suggestions.get('conv_1')).toBeUndefined();
    });

    it('should not affect other conversations', () => {
      store.getState().setSuggestions('conv_a', ['A']);
      store.getState().setSuggestions('conv_b', ['B']);
      store.getState().clearSuggestions('conv_a');
      expect(store.getState().suggestions.get('conv_a')).toBeUndefined();
      expect(store.getState().suggestions.get('conv_b')).toEqual(['B']);
    });
  });

  describe('completeStreaming clears suggestions', () => {
    it('should clear suggestions on completeStreaming', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');
      state.setSuggestions('conv_1', ['建议']);

      store.getState().completeStreaming('conv_1');

      expect(store.getState().suggestions.get('conv_1')).toBeUndefined();
    });

    it('should clear suggestions on completeStreamingWithMessage', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');
      state.setSuggestions('conv_1', ['建议']);

      store.getState().completeStreamingWithMessage('conv_1', {
        id: 'msg_1',
        conversation_id: 'conv_1',
        role: 'assistant',
        content: [{ type: 'text', text: '回复' }],
        status: 'completed',
        created_at: new Date().toISOString(),
      });

      expect(store.getState().suggestions.get('conv_1')).toBeUndefined();
    });
  });

  describe('updateContentBlock', () => {
    it('同一调用的迟到预览不能覆盖启动或终态', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');
      const running = { type: 'tool_step', tool_name: 'x', tool_call_id: 'x', status: 'running' } as const;
      const preview = { ...running, execution_status: 'not_started' } as const;
      const blocks = () => store.getState().optimisticMessages.get('conv_1')![0].content.filter(b => b.type === 'tool_step');
      for (const block of [preview, running, preview]) state.appendContentBlock('conv_1', block);
      expect(blocks()).toEqual([running]);
      state.updateContentBlock('conv_1', 'x', { ...running, status: 'error' });
      state.appendContentBlock('conv_1', running);
      expect(blocks()).toEqual([{ ...running, status: 'error' }]);
    });

    it('回放保留不同尝试的终态，迟到名称和重复回执不覆盖前项', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');
      const step = { type: 'tool_step', tool_name: 'x', tool_call_id: 'same', status: 'completed' } as const;
      const first = { ...step, business_facts: { business_status: 'empty', dispatch: 'started', coverage: 'complete', source_ref: 'a' } } as const;
      const next = { ...step, business_facts: { ...first.business_facts, source_ref: 'b', business_status: 'success' } } as const;
      state.updateContentBlock('conv_1', 'same', first);
      state.appendContentBlock('conv_1', next);
      state.updateContentBlock('conv_1', 'same', next);
      state.updateContentBlock('conv_1', 'same', { ...step, status: 'running', execution_status: 'not_started' });
      const blocks = store.getState().optimisticMessages.get('conv_1')![0].content.filter(b => b.type === 'tool_step');
      expect(blocks).toEqual([first, next]);
      const denied = { ...step, status: 'error', execution_status: 'not_started' } as const;
      state.updateContentBlock('conv_1', 'same', denied);
      const restored = store.getState().optimisticMessages.get('conv_1')![0].content.filter(b => b.type === 'tool_step');
      expect(restored).toEqual([first, next, denied]);
      const narrowed = { ...step, business_facts: { business_status: 'unknown', dispatch: 'unknown', coverage: 'unknown', restricted: true } } as const;
      state.updateContentBlock('conv_1', 'same', narrowed);
      state.updateContentBlock('conv_1', 'same', { ...first, output: 'private' });
      const safe = store.getState().optimisticMessages.get('conv_1')![0].content.filter(b => b.type === 'tool_step');
      expect(safe).toEqual([narrowed]);
    });

    it('should update matching tool_step block by tool_call_id', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');
      // 追加一个 running tool_step
      state.appendContentBlock('conv_1', {
        type: 'tool_step',
        tool_name: 'web_search',
        tool_call_id: 'tc_1',
        status: 'running',
      });

      // 更新为 completed
      store.getState().updateContentBlock('conv_1', 'tc_1', {
        status: 'completed',
        summary: '找到3条结果',
        elapsed_ms: 1500,
      });

      const msgs = store.getState().optimisticMessages.get('conv_1')!;
      const block = msgs[msgs.length - 1].content.find(
        (b: Record<string, unknown>) => b.type === 'tool_step',
      ) as Record<string, unknown>;
      expect(block.status).toBe('completed');
      expect(block.summary).toBe('找到3条结果');
      expect(block.elapsed_ms).toBe(1500);
    });

    it('should not modify other blocks when updating', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');
      state.appendContentBlock('conv_1', {
        type: 'tool_step', tool_name: 'a', tool_call_id: 'tc_a', status: 'running',
      });
      state.appendContentBlock('conv_1', {
        type: 'tool_step', tool_name: 'b', tool_call_id: 'tc_b', status: 'running',
      });

      store.getState().updateContentBlock('conv_1', 'tc_b', { status: 'completed' });

      const msgs = store.getState().optimisticMessages.get('conv_1')!;
      const blocks = msgs[msgs.length - 1].content.filter(
        (b: Record<string, unknown>) => b.type === 'tool_step',
      ) as Array<Record<string, unknown>>;
      expect(blocks[0].status).toBe('running');   // tc_a 不变
      expect(blocks[1].status).toBe('completed'); // tc_b 更新
    });

    it('should be no-op when conversation has no streaming message', () => {
      // 不应抛异常
      store.getState().updateContentBlock('nonexistent', 'tc_1', { status: 'completed' });
    });

    it('should be no-op when tool_call_id does not match', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');
      state.appendContentBlock('conv_1', {
        type: 'tool_step', tool_name: 'a', tool_call_id: 'tc_a', status: 'running',
      });

      store.getState().updateContentBlock('conv_1', 'tc_nonexistent', { status: 'completed' });

      const msgs = store.getState().optimisticMessages.get('conv_1')!;
      const block = msgs[msgs.length - 1].content.find(
        (b: Record<string, unknown>) => b.type === 'tool_step',
      ) as Record<string, unknown>;
      expect(block.status).toBe('running'); // 未匹配，不变
    });

    it('should insert a complete tool block when terminal event arrives first', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');

      state.updateContentBlock('conv_1', 'tc_terminal', {
        type: 'tool_step',
        tool_name: 'erp_agent',
        tool_call_id: 'tc_terminal',
        status: 'completed',
        output: 'done',
      });

      const msgs = store.getState().optimisticMessages.get('conv_1')!;
      expect(msgs[0].content[1]).toEqual({
        type: 'tool_step',
        tool_name: 'erp_agent',
        tool_call_id: 'tc_terminal',
        status: 'completed',
        output: 'done',
      });
    });

    it('keeps one terminal denial on replay without hiding a completed sibling', () => {
      const state = store.getState();
      state.startStreaming('conv_1', 'msg_1');
      const denied = {
        type: 'tool_step' as const, tool_name: 'file_analyze', tool_call_id: 'blocked',
        status: 'error' as const, output: '超出本轮范围，本次未执行。',
      };
      const completed = {
        type: 'tool_step' as const, tool_name: 'file_search', tool_call_id: 'ok',
        status: 'completed' as const, output: '定位成功',
      };
      for (const block of [denied, completed, denied]) {
        state.updateContentBlock('conv_1', block.tool_call_id, block);
      }
      const updated = { ...denied, output: '共 13 次请求，均未执行' };
      state.updateContentBlock('conv_1', 'blocked', updated);
      const msgs = store.getState().optimisticMessages.get('conv_1')!;
      expect(msgs[0].content.slice(1)).toEqual([updated, completed]);
    });

    it('should create a streaming placeholder when binding is restored first', () => {
      store.getState().registerStreamingId('conv_1', 'restored_msg');

      expect(store.getState().streamingMessages.get('conv_1')).toBe('restored_msg');
      expect(store.getState().optimisticMessages.get('conv_1')).toEqual([
        expect.objectContaining({
          id: 'restored_msg',
          role: 'assistant',
          status: 'streaming',
          content: [],
        }),
      ]);
    });

    it('starts a resumed attempt with blank delivery content', () => {
      const paused = {
        id: 'paused_msg',
        conversation_id: 'conv_1',
        role: 'assistant' as const,
        content: [
          { type: 'text' as const, text: '旧 partial' },
          { type: 'interrupt_marker' as const, reason: 'user_pause' as const },
        ],
        status: 'interrupted' as const,
        created_at: new Date().toISOString(),
      };
      store.setState({ messages: { conv_1: [paused] } });
      store.getState().appendStreamingThinking('conv_1', '旧思考');
      store.getState().setAgentStepHint('conv_1', '旧工具状态');

      store.getState().beginResumedStreaming('conv_1', 'paused_msg');

      expect(store.getState().messages.conv_1[0]).toEqual(paused);
      expect(store.getState().streamingMessages.get('conv_1')).toBe('paused_msg');
      expect(store.getState().optimisticMessages.get('conv_1')).toEqual([
        expect.objectContaining({
          id: 'paused_msg',
          status: 'streaming',
          content: [],
        }),
      ]);
      expect(store.getState().streamingThinking.has('conv_1')).toBe(false);
      expect(store.getState().agentStepHint.has('conv_1')).toBe(false);
    });
  });
});

it('keeps already visible append-only drafts on stale or conflicting preview events', () => {
  const store = createTestStore();
  store.getState().startStreaming('c', 'm');
  const draft = { type: 'text' as const, text: '# 标题\n\n已经显示的正文', content_delivery_id: 'same', content_incomplete: true, content_append_only: true };
  store.getState().appendContentBlock('c', draft);
  store.getState().appendContentBlock('c', { ...draft, text: '# 标题' });
  store.getState().appendContentBlock('c', { ...draft, text: '# 新稿\n\n换掉的正文' });
  expect(store.getState().optimisticMessages.get('c')?.[0].content).toEqual([draft]);
  const saved = { ...draft, text: draft.text + '，以及后续内容。', content_incomplete: false, content_artifact_id: 'saved' };
  store.getState().appendContentBlock('c', saved);
  expect(store.getState().optimisticMessages.get('c')?.[0].content).toEqual([saved]);
});

it('seals anonymous text at each step and preserves equal independent segments after replay', () => {
  const store = createTestStore();
  const state = store.getState();
  state.startStreaming('conv', 'msg');
  const text = { type: 'text' as const, text: '继续。' };
  const step = { type: 'tool_step' as const, tool_name: 'file_search', tool_call_id: 'one', status: 'running' as const };
  state.appendStreamingContent('conv', '继');
  state.appendStreamingContent('conv', '续。');
  state.replaceLastTextBlock('conv', text);
  state.appendContentBlock('conv', step);
  state.replaceLastTextBlock('conv', { ...text });
  const current = () => store.getState().optimisticMessages.get('conv')![0].content;
  expect(current()).toEqual([text, step, text]);
  state.restoreStreamingBlocks('conv', [text, step], '继');
  state.replaceLastTextBlock('conv', { ...text });
  state.appendStreamingContent('conv', '继续。');
  state.replaceLastTextBlock('conv', { ...text });
  expect(current()).toEqual([text, step, text, text]);
});
