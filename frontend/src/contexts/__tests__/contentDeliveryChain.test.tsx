import type { ContentPart } from '../../types/message';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { create } from 'zustand';
import wire from '../../../../backend/tests/fixtures/content_delivery_wire.json';
import optionalContent from '../../../../backend/tests/fixtures/optional_content_display.json';
import realFailure from '../../../../backend/tests/fixtures/chat_skill_failures_20261122.json';
import realSupplier from '../../../../backend/tests/fixtures/chat_skill_real_supplier_delivery_20261122.json';
import formalDelivery from '../../../../backend/tests/fixtures/chat_skill_formal_delivery_20261123.json';
import image2Delivery from '../../../../backend/tests/fixtures/chat_skill_image2_delivery_20261123.json';
import { createMessageSlice, type MessageSlice } from '../../stores/slices/messageSlice';
import { createStreamingSlice, type StreamingSlice } from '../../stores/slices/streamingSlice';
import { createMessageStreamProjection } from '../messageStreamProjection';
import MessageItem from '../../components/chat/message/MessageItem';
import { startChatTiming, readChatTiming } from '../../utils/chatTiming';
import { createWSMessageHandlers } from '../wsMessageHandlers';
import type { HandlerDeps } from '../wsMessageHandlerShared';
import { calcRemainingText, normalizeMessage } from '../../utils/messageUtils';
import MessageContentBlocks from '../../components/chat/message/MessageContentBlocks';

function createDeliveryStore() {
  return create<StreamingSlice & MessageSlice>()((set, get, api) => ({
    ...createMessageSlice(set, get, api),
    ...createStreamingSlice(set, get, api),
  }));
}

afterEach(() => { cleanup(); vi.unstubAllEnvs(); });

it('H03 tracks the first body through WS and MessageItem without reusing it on resume', async () => {
  const store = createDeliveryStore();
  const id = 'h03-body';
  const send = vi.fn();
  store.getState().startStreaming('conv', id);
  const handlers = createWSMessageHandlers({
    getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) },
    deliveryCursorRef: { current: new Map() }, chunkBufferRef: { current: new Map() },
    flushTimerRef: { current: null }, operationContextRef: { current: new Map() }, send,
  } as unknown as HandlerDeps);
  const chunk = (attempt: number, seq: number, text: string, offset: number) => {
    const event = {
      type: 'message_chunk' as const, timestamp: Date.now(), message_id: id, conversation_id: 'conv', task_id: 'task',
      payload: { stream_id: 'stream-' + attempt, execution_attempt: attempt, delivery_seq: seq,
        chunk: text, content_delivery_id: 'draft', content_offset: offset },
    };
    handlers.message_chunk(event);
  };
  const current = () => store.getState().optimisticMessages.get('conv')![0];
  startChatTiming(id, 'task');
  const view = render(<MessageItem message={current()} isStreaming />);
  chunk(1, 0, '', 0);
  expect(readChatTiming(id)).toMatchObject({ chunks: 0, firstChunkMs: null, firstAppliedMs: null, firstDomFrameMs: null });
  chunk(1, 1, '甲', 0);
  expect(readChatTiming(id)).toMatchObject({ taskId: 'task', attempt: 1, streamId: 'stream-1', chunks: 1,
    firstChunkMs: expect.any(Number), firstAppliedMs: expect.any(Number), firstDomFrameMs: null });
  view.rerender(<MessageItem message={current()} isStreaming />);
  await waitFor(() => expect(readChatTiming(id)?.firstDomBeforeTerminal).toBe(true));
  expect(view.container.querySelector('[data-chat-body]')).toHaveTextContent('甲');
  chunk(1, 3, '缺口', 3);
  expect(send).toHaveBeenCalledExactlyOnceWith({ type: 'subscribe',
    payload: { task_id: 'task', last_index: 1, last_delivery_seq: 1 } });
  expect(readChatTiming(id)?.chunks).toBe(1);
  chunk(2, 1, '乙', 3);
  chunk(1, 2, '迟到', 6);
  chunk(2, 1, '重复', 6);
  expect(readChatTiming(id)).toMatchObject({ attempt: 2, streamId: 'stream-2', chunks: 1,
    firstChunkMs: null, firstAppliedMs: null, firstDomFrameMs: null });
  expect(current().content).toEqual([expect.objectContaining({ text: '甲乙', content_incomplete: true })]);
  view.unmount();
  const restored = normalizeMessage({ ...current(), content: JSON.stringify(current().content) });
  const reopened = render(<MessageItem message={restored} isStreaming />);
  await waitFor(() => expect(reopened.container.querySelector('[data-chat-body]')).toHaveTextContent('甲乙'));
  expect(readChatTiming(id)?.firstDomFrameMs).toBeNull();
  expect(send).toHaveBeenCalledTimes(1);
});

it('renders main and secondary Markdown headings before completion and preserves levels after reload', async () => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const delivery = { type: 'text' as const, content_delivery_id: 'markdown-complete', content_incomplete: true };
  store.getState().appendContentBlock('conv', { ...delivery, text: '# 方案一\n\n' });
  const current = () => store.getState().optimisticMessages.get('conv')![0];
  const draw = (message = current()) => <MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={!message.content.some(part => part.type === 'text' && part.content_artifact_id)}
    isRegenerating={false} textContent="" onImageClick={vi.fn()} />;
  const view = await act(async () => render(draw()));
  expect(await screen.findByRole('heading', { name: '方案一', level: 1 })).toBeInTheDocument();
  const complete = '# 方案一\n\n## 画面要求\n\n柔和侧光，保留产品20cm真实宽度。';
  store.getState().appendContentBlock('conv', { ...delivery, text: complete });
  await act(async () => view.rerender(draw()));
  expect(await screen.findByRole('heading', { name: '画面要求', level: 2 })).toBeInTheDocument();
  expect(current().content[0]).toMatchObject({ content_incomplete: true });
  store.getState().appendContentBlock('conv', { ...delivery, text: complete,
    content_incomplete: false, content_artifact_id: 'markdown-saved', content_delivery_final: true });
  const restored = normalizeMessage({ ...current(), status: 'completed', content: JSON.stringify(current().content) });
  await act(async () => view.rerender(draw(restored)));
  expect(screen.getAllByRole('heading', { name: '方案一', level: 1 })).toHaveLength(1);
  expect(screen.getAllByRole('heading', { name: '画面要求', level: 2 })).toHaveLength(1);
  expect(restored.content[0]).toMatchObject({ text: complete, content_incomplete: false });
});

it.each(['manual', 'automatic'] as const)('keeps %s Skill metadata above streamed headings through commit and reload', async activation => {
  vi.stubEnv('VITE_SKILL_UI_ENABLED', 'true');
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const projection = createMessageStreamProjection({
    getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
  } as unknown as HandlerDeps);
  let sequence = 0;
  const project = (block: unknown) => projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1,
    { event_type: 'content_block_add', payload: { block }, delivery_seq: ++sequence });
  const skill = { type: 'skill_step', step_id: `${activation}-skill`, status: 'completed', name: '参考图多方案提示词', revision: 'v1' };
  if (activation === 'automatic') project({ type: 'text', text: '先核对参考图。' });
  project(skill);
  project({ type: 'text', text: '# 纸飞机航线\n\n## 画面要求\n\n- 保留本子结构。', content_delivery_id: 'heading-draft', content_incomplete: true });
  const current = () => store.getState().optimisticMessages.get('conv')![0];
  // The manual sequence reproduces the real empty-placeholder replacement.
  if (activation === 'manual') expect(current().content.map(p => p.type)).toEqual(['skill_step', 'text']);
  const check = () => {
    const status = screen.getByText('已启用 Skill · 参考图多方案提示词 · v1');
    const heading = screen.getByRole('heading', { name: '画面要求', level: 2 });
    expect(status.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getAllByText('已启用 Skill · 参考图多方案提示词 · v1')).toHaveLength(1);
  };
  const view = await act(async () => render(<MessageContentBlocks message={current()} imageAssets={[]} fileBlocks={[]}
    isStreaming={true} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  check();
  expect(current().content.some(p => p.type === 'text' && p.content_artifact_id)).toBe(false);
  const text = '# 纸飞机航线\n\n## 画面要求\n\n- 保留本子结构。\n- 柔和光线。';
  project({ type: 'text', text, content_delivery_id: 'heading-draft', content_artifact_id: 'saved-headings', content_incomplete: false });
  project(skill); // Deduplicated replay must not move the status or duplicate text.
  const persisted = normalizeMessage({ ...current(), status: 'completed', content: JSON.stringify(current().content) });
  await act(async () => view.rerender(<MessageContentBlocks message={persisted} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  check();
  expect(screen.getAllByRole('listitem')).toHaveLength(2);
  // Reconcile with the server snapshot and mount it again after reload.
  const server = normalizeMessage({ ...persisted, content: [skill, ...persisted.content.filter(p => p.type !== 'skill_step')] });
  await act(async () => view.rerender(<MessageContentBlocks message={server} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  check();
  view.unmount();
  await act(async () => render(<MessageContentBlocks message={server} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  check();
});

it('keeps commentary separate from the registered original through replay and reload', async () => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const projection = createMessageStreamProjection({
    getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
  } as unknown as HandlerDeps);
  const intro = '我看到了参考图，下面给你完整方案。';
  const body = '## 1. 浅蓝方案\n\n保留封面波点，背景浅蓝。\n禁止改变原有文字。';
  const events = [{ type: 'text', text: intro },
    { type: 'text', text: body, content_artifact_id: 'registered-original', content_delivery_final: true }]
    .map((block, index) => ({ event_type: 'content_block_add', payload: { block }, delivery_seq: index + 1 }));
  for (const event of [...events, ...events]) projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
  const message = store.getState().optimisticMessages.get('conv')![0];
  expect(message.content.filter(part => part.type === 'text')).toEqual([
    expect.objectContaining({ text: intro }),
    expect.objectContaining({ text: body, content_artifact_id: 'registered-original' }),
  ]);
  const persisted = normalizeMessage({ ...message, status: 'completed', content: JSON.stringify(message.content) });
  const view = await act(async () => render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={true} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  expect(screen.getAllByText(intro)).toHaveLength(1);
  expect(screen.getAllByRole('heading', { name: '1. 浅蓝方案' })).toHaveLength(1);
  await act(async () => view.rerender(<MessageContentBlocks message={persisted} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  expect(screen.getAllByText(intro)).toHaveLength(1);
  expect(screen.getAllByRole('heading', { name: '1. 浅蓝方案' })).toHaveLength(1);
  expect(persisted.content.find(part => part.type === 'text' && part.content_artifact_id))
    .toMatchObject({ text: body, content_artifact_id: 'registered-original' });
  expect(persisted.content.find(part => part.type === 'text' && part.text === intro))
    .not.toHaveProperty('content_artifact_id');
});

it.each([formalDelivery, image2Delivery])('replays a real formal-entry plan and its whole body once through render and reload ($provenance.source)', async delivery => {
  const planApi = await import('../../services/ecommerceImagePlans');
  const getPlan = vi.spyOn(planApi, 'getEcommerceImagePlan').mockResolvedValue({
    id: delivery.plan.plan_id, revision: delivery.plan.revision,
    status: 'ready', image_count: 3, images: [],
  });
  try {
    const store = createDeliveryStore();
    store.getState().startStreaming('conv', 'assistant');
    const projection = createMessageStreamProjection({
      getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
    } as unknown as HandlerDeps);
    for (const event of [...delivery.events, ...delivery.events]) {
      projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
    }
    const message = store.getState().optimisticMessages.get('conv')![0];
    expect(message.content.filter(part => part.type === 'text')).toHaveLength(1);
    expect(message.content.find(part => part.type === 'text')).toMatchObject({ text: delivery.canonical_text });
    const persisted = normalizeMessage({ ...message, status: 'completed', content: JSON.stringify(message.content) });
    const view = await act(async () => render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={true} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
    for (const image of delivery.plan.images) {
      expect(screen.getAllByRole('heading', { name: `${image.position}. ${image.name}` })).toHaveLength(1);
    }
    await act(async () => view.rerender(<MessageContentBlocks message={persisted} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
    expect(persisted.content.find(part => part.type === 'text')).toMatchObject({ text: delivery.canonical_text });
    expect(persisted.content.find(part => part.type === 'ecom_plan')).toMatchObject(delivery.plan);
    expect(calcRemainingText(persisted.content, delivery.canonical_text)).toBe('');
    for (const image of delivery.plan.images) {
      expect(screen.getAllByRole('heading', { name: `${image.position}. ${image.name}` })).toHaveLength(1);
    }
  } finally { getPlan.mockRestore(); }
});

describe('canonical authored delivery through replay, store, rendering and reload', () => {
  it.each([false, true])('displays every prompt once with interleaved thinking=%s and a persisted reload', withThinking => {
    const store = createDeliveryStore();
    store.getState().startStreaming('conv', 'assistant');
    const projection = createMessageStreamProjection({
      getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
    } as unknown as HandlerDeps);
    const pending = store.getState().optimisticMessages.get('conv')![0];
    const placeholder = render(<MessageContentBlocks message={pending} imageAssets={[]} fileBlocks={[]}
      isStreaming={true} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.getByText('AI 正在处理')).toBeInTheDocument();
    expect(screen.queryByText('AI 正在思考')).not.toBeInTheDocument();
    placeholder.unmount();
    const events = [...wire.events] as Array<{ event_type: string; payload: unknown; delivery_seq: number }>;
    if (withThinking) events.splice(1, 0, { event_type: 'content_block_add',
      payload: { block: { type: 'thinking', text: '核对正文。', duration_ms: 10 } }, delivery_seq: 2 });
    const ordered = events.map((event, index) => ({ ...event, delivery_seq: index + 1 }));
    for (const event of [...ordered, ...ordered]) {
      projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
    }
    const message = store.getState().optimisticMessages.get('conv')![0];
    const texts = message.content.filter(p => p.type === 'text' && p.text);
    expect(texts).toHaveLength(1);
    expect(texts[0]).toMatchObject({ content_artifact_id: 'canonical-artifact' });
    const canonical = wire.events[1].payload.block!.text;
    expect(calcRemainingText(message.content, canonical)).toBe('');
    const view = render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={true} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    for (const item of wire.proposal.items) {
      expect(screen.getAllByText(item.body.replace(/\s+/g, ' '), { exact: false })).toHaveLength(1);
    }
    const persisted = normalizeMessage({ ...message, status: 'completed', content: JSON.stringify(message.content) });
    view.rerender(<MessageContentBlocks message={persisted} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.getAllByText(wire.proposal.display_prefix)).toHaveLength(1);
    for (const item of wire.proposal.items) {
      expect(screen.getAllByText(item.body.replace(/\s+/g, ' '), { exact: false })).toHaveLength(1);
    }
    expect(persisted.content.find(p => p.type === 'text')).toMatchObject({ content_artifact_id: 'canonical-artifact' });
  });
});


describe('real failed five-plan reply through the delivery and render chain', () => {
  it('retains all five bodies once after duplicate replay and a persisted reload', () => {
    const store = createDeliveryStore();
    store.getState().startStreaming('conv', 'assistant');
    const projection = createMessageStreamProjection({
      getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
    } as unknown as HandlerDeps);
    for (const event of [...realFailure.wire_events, ...realFailure.wire_events]) {
      projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
    }
    const message = store.getState().optimisticMessages.get('conv')![0];
    const texts = message.content.filter(part => part.type === 'text' && part.text);
    expect(texts).toHaveLength(1);
    expect(texts[0]).toMatchObject({ text: realFailure.plan.response, content_artifact_id: 'failure-canonical-artifact' });
    const view = render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={true} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    for (const item of realFailure.plan.expected_items) {
      expect(screen.getAllByText(item.body, { exact: false })).toHaveLength(1);
    }
    const persisted = normalizeMessage({ ...message, status: 'completed', content: JSON.stringify(message.content) });
    view.rerender(<MessageContentBlocks message={persisted} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    for (const item of realFailure.plan.expected_items) {
      expect(screen.getAllByText(item.body, { exact: false })).toHaveLength(1);
    }
    expect(persisted.content.find(part => part.type === 'text')).toMatchObject({
      content_artifact_id: 'failure-canonical-artifact', text: realFailure.plan.response,
    });
    expect(calcRemainingText(persisted.content, realFailure.plan.response)).toBe('');
  });
});


describe('real supplier image display and persisted reload', () => {
  it.each([...realSupplier.cases, ...formalDelivery.image_cases, ...image2Delivery.image_cases])('renders $label with the actual file dimensions and retained asset', sample => {
    const raw = sample.done.payload.message;
    const message = normalizeMessage({ ...raw, content: JSON.stringify(raw.content) } as Parameters<typeof normalizeMessage>[0]);
    expect(message.content).toHaveLength(1);
    expect(message.content[0]).toMatchObject({ type: 'image', width: sample.actual_width, height: sample.actual_height,
      url: sample.expected_url, asset_id: expect.any(String), quality_checks: { size_matches: true } });
    expect(message.content[0]).toMatchObject({ quality_checks: raw.content[0].quality_checks });
    const click = vi.fn();
    const view = render(<MessageContentBlocks message={message} imageAssets={[{ originalUrl: sample.expected_url }]}
      fileBlocks={[]} isStreaming={false} isRegenerating={false} textContent="" onImageClick={click} />);
    const image = screen.getByRole('img', { hidden: true });
    expect(image).toHaveAttribute('src', sample.expected_url);
    fireEvent.load(image);
    fireEvent.click(screen.getByRole('img'));
    expect(click).toHaveBeenCalledWith(0);
    const reloaded = normalizeMessage({ ...message, content: JSON.stringify(message.content) });
    view.rerender(<MessageContentBlocks message={reloaded} imageAssets={[{ originalUrl: sample.expected_url }]}
      fileBlocks={[]} isStreaming={false} isRegenerating={false} textContent="" onImageClick={click} />);
    expect(screen.getAllByRole('img', { hidden: true })).toHaveLength(1);
    expect(reloaded.content[0]).toEqual(message.content[0]);
  });
});

it('replays native ready plan text once and preserves its saved number references after reload', async () => {
  const planApi = await import('../../services/ecommerceImagePlans');
  const getPlan = vi.spyOn(planApi, 'getEcommerceImagePlan').mockResolvedValue({
    id: 'native-saved-plan', revision: 1, status: 'ready', image_count: 2, images: [],
  });
  try {
    const store = createDeliveryStore();
    store.getState().startStreaming('conv', 'assistant');
    const projection = createMessageStreamProjection({
      getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
    } as unknown as HandlerDeps);
    const plan = { type: 'ecom_plan', plan_id: 'native-saved-plan', revision: 1, status: 'ready',
      product_insight: 'A5卡册', visual_strategy: '保留形态，只改背景', images: [
        { item_id: 'first-item', position: 1, name: '浅蓝方案', purpose: '展示封面' },
        { item_id: 'second-item', position: 2, name: '米灰方案', purpose: '展示细节' },
      ] };
    const text = '## 1. 浅蓝方案\n\n保留波点，背景浅蓝。\r\n禁止改变商标。\n\n## 2. 米灰方案\n\n保留装订，背景米灰。';
    const events = [plan, { type: 'text', text }].map((block, index) => ({
      event_type: 'content_block_add', payload: { block }, delivery_seq: index + 1,
    }));
    for (const event of [...events, ...events]) projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
    const streamed = store.getState().optimisticMessages.get('conv')![0];
    expect(streamed.content).toHaveLength(2);
    expect(streamed.content.find(part => part.type === 'ecom_plan')).toMatchObject(plan);
    expect(streamed.content.find(part => part.type === 'text')).toMatchObject({ text });
    const reloaded = normalizeMessage({ ...streamed, status: 'completed', content: JSON.stringify(streamed.content) });
    await act(async () => {
      render(<MessageContentBlocks message={reloaded} imageAssets={[]} fileBlocks={[]}
        isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    });
    expect(screen.getAllByText('浅蓝方案', { exact: false }).length).toBeGreaterThan(0);
    expect(screen.getAllByText('禁止改变商标。', { exact: false })).toHaveLength(1);
    expect(reloaded.content.find(part => part.type === 'ecom_plan')).toMatchObject({
      plan_id: 'native-saved-plan', revision: 1, images: [
        { item_id: 'first-item', position: 1 }, { item_id: 'second-item', position: 2 },
      ],
    });
    expect(calcRemainingText(reloaded.content, text)).toBe('');
    expect(screen.queryByRole('button', { name: /确认.*生成/ })).not.toBeInTheDocument();
  } finally { getPlan.mockRestore(); }
});

it('upserts streamed prompt previews and promotes the same block after save, including replay and reload', async () => {
  const wire = (await import('../../../../backend/tests/fixtures/prompt_streaming_wire.json')).default;
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const projection = createMessageStreamProjection({ getStore: () => store.getState(),
    taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn() } as unknown as HandlerDeps);
  const events = wire.blocks.map((block, index) => ({ event_type: 'content_block_add',
    payload: { block }, delivery_seq: index + 1 }));
  for (const event of events.slice(0, -1)) {
    projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
    const content = store.getState().optimisticMessages.get('conv')![0].content;
    expect(content).toHaveLength(1);
    expect(content[0]).toMatchObject({ content_incomplete: true, content_delivery_id: event.payload.block.content_delivery_id });
    expect(content[0]).not.toHaveProperty('content_artifact_id');
  }
  const pending = store.getState().optimisticMessages.get('conv')![0];
  const pendingView = render(<MessageContentBlocks message={pending} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
  expect(screen.getByText('已显示的内容尚未完整保存，暂不可用于生图。')).toBeInTheDocument();
  pendingView.unmount();
  for (const event of [...events, ...events]) projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
  const message = store.getState().optimisticMessages.get('conv')![0];
  expect(message.content).toHaveLength(1);
  expect(message.content[0]).toMatchObject({ text: wire.text, content_artifact_id: 'saved-plans-v1', content_incomplete: false });
  const restored = normalizeMessage({ ...message, status: 'completed', content: JSON.stringify(message.content) });
  expect(restored.content[0]).toMatchObject(message.content[0]);
  render(<MessageContentBlocks message={restored} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
  expect(screen.getAllByRole('heading', { name: '1. 方案一' })).toHaveLength(1);
  expect(screen.queryByText('已显示的内容尚未完整保存，暂不可用于生图。')).not.toBeInTheDocument();
});

it('keeps ordinary text separate from a preview and removes a repaired intro exactly once', () => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const draft = { type: 'text' as const, text: '原始预览', content_delivery_id: 'delivery', content_incomplete: true };
  store.getState().appendContentBlock('conv', draft);
  store.getState().appendStreamingContent('conv', '前言');
  const pending = store.getState().optimisticMessages.get('conv')![0];
  expect(pending.content).toHaveLength(2);
  expect(pending.content[0]).toMatchObject(draft);
  const final = { ...draft, text: '前言\n\n完整正文', content_artifact_id: 'saved',
    content_incomplete: false, content_replaces_text: '前言' };
  store.getState().appendContentBlock('conv', final);
  store.getState().appendContentBlock('conv', final);
  expect(store.getState().optimisticMessages.get('conv')![0].content).toEqual([final]);
});

it('keeps separate drafts in one turn and never downgrades a committed draft to a preview', () => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const first = { type: 'text' as const, text: '第一份完整稿', content_delivery_id: 'delivery:1',
    content_artifact_id: 'artifact:1', content_incomplete: false };
  const second = { type: 'text' as const, text: '第二份预览', content_delivery_id: 'delivery:2', content_incomplete: true };
  store.getState().appendContentBlock('conv', first);
  store.getState().appendContentBlock('conv', second);
  store.getState().appendContentBlock('conv', { type: 'text', text: '过期预览',
    content_delivery_id: 'delivery:1', content_incomplete: true });
  expect(store.getState().optimisticMessages.get('conv')![0].content).toEqual([first, second]);
});


it.each(optionalContent)('preserves optional headings and Markdown through preview, commit and reload ($name)', async fixture => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const id = 'optional-content-delivery';
  store.getState().appendContentBlock('conv', { type: 'text', text: fixture.text.slice(0, 20),
    content_delivery_id: id, content_incomplete: true });
  store.getState().appendContentBlock('conv', { type: 'text', text: fixture.text,
    content_delivery_id: id, content_artifact_id: 'optional-artifact', content_incomplete: false, content_delivery_final: true });
  store.getState().appendContentBlock('conv', { type: 'text', text: '过期预览', content_delivery_id: id, content_incomplete: true });
  const message = store.getState().optimisticMessages.get('conv')![0];
  expect(message.content).toHaveLength(1);
  expect(message.content[0]).toMatchObject({ text: fixture.text, content_artifact_id: 'optional-artifact', content_incomplete: false });
  const persisted = normalizeMessage({ ...message, status: 'completed', content: JSON.stringify(message.content) });
  const view = await act(async () => render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={true} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  const check = () => {
    expect(screen.queryByText('过期预览')).not.toBeInTheDocument();
    expect(screen.queryByText('仅供索引的名称')).not.toBeInTheDocument();
    if (fixture.name === 'plain') {
      expect(screen.queryByRole('heading')).not.toBeInTheDocument();
      expect(screen.getByText(/窗边的茶还温着/)).toBeInTheDocument();
    } else {
      expect(screen.getByRole('heading', { name: '共同原则', level: 1 })).toBeInTheDocument();
      expect(screen.getByRole('heading', { name: '方案1｜针脚情书', level: 1 })).toBeInTheDocument();
      expect(screen.getByRole('heading', { name: '画面要求', level: 2 })).toBeInTheDocument();
      expect(screen.getAllByRole('listitem')).toHaveLength(4);
      expect(screen.getAllByRole('table')).toHaveLength(1);
    }
  };
  check();
  await act(async () => view.rerender(<MessageContentBlocks message={persisted} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  check();
});

it('streams model deltas once and commits metadata without replacing the Markdown node', async () => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const projection = createMessageStreamProjection({ getStore: () => store.getState(),
    taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
  } as unknown as HandlerDeps);
  let seq = 0;
  const emit = (type: string, payload: Record<string, unknown>, sequence = ++seq) =>
    projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1,
      { event_type: type, payload, delivery_seq: sequence });
  const current = () => store.getState().optimisticMessages.get('conv')![0];
  const draw = (streaming = true) => <MessageContentBlocks message={current()} imageAssets={[]} fileBlocks={[]}
    isStreaming={streaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />;
  const first = '# 第一个方案😀\n\n## 光线\n\n柔光。';
  const position = { content_delivery_id: 'model-body', content_offset: 0 };
  emit('message_chunk', { chunk: first, ...position });
  const view = await act(async () => render(draw()));
  const heading = await screen.findByRole('heading', { level: 1, name: '第一个方案😀' });
  emit('message_chunk', { chunk: first, ...position });
  const suffix = '\n\n# 第二个方案\n\n夜景。';
  const bytes = (value: string) => new TextEncoder().encode(value).length;
  emit('message_chunk', { chunk: suffix, content_delivery_id: 'model-body', content_offset: bytes(first) });
  const status = { type: 'content_delivery_status', content_delivery_id: 'model-body',
    content_artifact_id: 'saved-1', content_incomplete: false, content_bytes: bytes(first + suffix) };
  emit('content_block_add', { block: { ...status, content_bytes: status.content_bytes + 1 } });
  expect(current().content[0]).not.toHaveProperty('content_artifact_id');
  emit('content_block_add', { block: status });
  await act(async () => view.rerender(draw()));
  expect(screen.getByRole('heading', { level: 1, name: '第一个方案😀' })).toBe(heading);
  expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(2);
  expect(current().content).toEqual([{ type: 'text', text: first + suffix, content_delivery_id: 'model-body',
    content_append_only: true, content_incomplete: false, content_artifact_id: 'saved-1' }]);
  await act(async () => view.rerender(draw(false)));
  expect(screen.getByRole('heading', { level: 1, name: '第一个方案😀' })).toBe(heading);
  emit('message_chunk', { chunk: suffix, content_delivery_id: 'model-body', content_offset: bytes(first) });
  expect((current().content[0] as { text: string }).text).toBe(first + suffix);
});

it('waits for matching text and resumes an identified snapshot without appending a second body', () => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const body = '# 已恢复😀\n\n原文。';
  const suffix = '\n\n继续。';
  const bytes = (value: string) => new TextEncoder().encode(value).length;
  const status = { type: 'content_delivery_status' as const, content_delivery_id: 'restore-body',
    content_artifact_id: 'saved', image_confirmation_pending: true, content_incomplete: false as const, content_bytes: bytes(body + suffix) };
  store.getState().commitContentDelivery('conv', status);
  const current = () => store.getState().optimisticMessages.get('conv')![0].content;
  expect(current().some(part => part.type === 'text' && part.content_artifact_id)).toBe(false);
  store.getState().restoreStreamingBlocks('conv', [{ type: 'text', text: body,
    content_delivery_id: 'restore-body', content_append_only: true, content_incomplete: true }], '');
  store.getState().commitContentDelivery('conv', status);
  expect(current()[0]).toMatchObject({ content_incomplete: true });
  // Replayed old prefix is ignored, while the matching remaining suffix is added once.
  store.getState().appendStreamingContent('conv', body, { content_delivery_id: 'restore-body', content_offset: 0 });
  store.getState().appendStreamingContent('conv', suffix, { content_delivery_id: 'restore-body', content_offset: bytes(body) });
  store.getState().commitContentDelivery('conv', status);
  expect(current()).toEqual([{ type: 'text', text: body + suffix,
    content_delivery_id: 'restore-body', content_append_only: true, content_incomplete: false, content_artifact_id: 'saved', image_confirmation_pending: true }]);
});

it.each([true, false])('updates one ordinary draft after save and replay without duplicate prose (identical=%s)', async (identical) => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const projection = createMessageStreamProjection({
    getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
  } as unknown as HandlerDeps);
  const draft = { type: 'text', content_delivery_id: 'ordinary-draft', content_incomplete: true };
  const text = '米白色手账本。保留扣带，中文😀不改写。';
  const saved = identical ? text : `正式原稿：${text}`;
  const blocks = [{ ...draft, text: text.slice(0, 8) }, { ...draft, text },
    identical ? { type: 'content_delivery_status', content_delivery_id: draft.content_delivery_id,
      content_bytes: new TextEncoder().encode(saved).length, content_artifact_id: 'saved-original',
      content_incomplete: false, content_delivery_final: true }
      : { ...draft, text: saved, content_artifact_id: 'saved-original', content_incomplete: false,
        content_delivery_final: true }];
  const events = blocks.map((block, index) => ({ event_type: 'content_block_add', payload: { block }, delivery_seq: index + 1 }));
  for (const event of [...events, ...events]) projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
  const message = store.getState().optimisticMessages.get('conv')![0];
  expect(message.content.filter(p => p.type === 'text')).toEqual([expect.objectContaining({
    text: saved, content_artifact_id: 'saved-original', content_incomplete: false,
  })]);
  const view = await act(async () => render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  expect(screen.getAllByText(saved)).toHaveLength(1);
  const restored = normalizeMessage({ ...message, status: 'completed', content: JSON.stringify(message.content) });
  await act(async () => view.rerender(<MessageContentBlocks message={restored} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />));
  expect(screen.getAllByText(saved)).toHaveLength(1);
});

it.each([false, true])('retains streamed analysis and commits only the draft, repeat=%s', repeated => {
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const projection = createMessageStreamProjection({
    getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
  } as unknown as HandlerDeps);
  const analysis = '先分析参考图。';
  const draft = repeated ? analysis + '\n\n完整提示词。' : '完整提示词。';
  const blocks = [
    { type: 'text', text: analysis, content_delivery_id: 'draft:narrative', content_incomplete: false },
    { type: 'text', text: draft, content_delivery_id: 'draft', content_incomplete: true,
      ...(repeated ? { content_replaces_text: analysis } : {}) },
    { type: 'content_delivery_status', content_delivery_id: 'draft', content_bytes: new TextEncoder().encode(draft).length,
      content_artifact_id: 'saved-draft', content_incomplete: false, content_delivery_final: true },
  ];
  const events = blocks.map((block, index) => ({ event_type: 'content_block_add', payload: { block }, delivery_seq: index + 1 }));
  for (const event of [...events, ...events]) projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1, event);
  const current = store.getState().optimisticMessages.get('conv')![0];
  const restored = normalizeMessage({ ...current, status: 'completed', content: JSON.stringify(current.content) });
  const texts = restored.content.filter(p => p.type === 'text');
  expect(texts.map(p => p.text)).toEqual(repeated ? [draft] : [analysis, draft]);
  expect(texts.filter(p => p.content_artifact_id)).toHaveLength(1);
  expect(texts.at(-1)).toMatchObject({ content_delivery_id: 'draft', content_artifact_id: 'saved-draft' });
  if (!repeated) expect(texts[0].content_artifact_id).toBeUndefined();
});

it.each([true, false])('preserves event order across updates, replay and reload (Skill first=%s)', skillFirst => {
  vi.stubEnv('VITE_SKILL_UI_ENABLED', 'true');
  const store = createDeliveryStore();
  store.getState().startStreaming('conv', 'assistant');
  const projection = createMessageStreamProjection({
    getStore: () => store.getState(), taskConversationMapRef: { current: new Map([['task', 'conv']]) }, send: vi.fn(),
  } as unknown as HandlerDeps);
  let seq = 0;
  const push = (block: ContentPart) => projection.projectBlock('conv', block);
  const replay = (block: ContentPart) => projection.projectReplayEvent('conv', 'assistant', 'task', 'stream', 1,
    { event_type: 'content_block_add', payload: { block }, delivery_seq: ++seq });
  const skill: ContentPart = { type: 'skill_step', step_id: 'activation', status: 'completed', name: '主图联验', revision: 'v1' };
  const search: ContentPart = { type: 'tool_step', tool_name: 'file_search', tool_call_id: 'search', status: 'running' };
  const plan: ContentPart = { ...search, tool_name: 'plan_ecommerce_images', tool_call_id: 'plan1', status: 'completed' };
  const card: ContentPart = { type: 'ecom_plan', plan_id: 'saved', revision: 2, product_insight: '', visual_strategy: '', images: [] };
  const current = () => store.getState().optimisticMessages.get('conv')![0];
  const draw = (message = current(), live = true) => <MessageContentBlocks message={message} imageAssets={[]}
    fileBlocks={[]} isStreaming={live} isRegenerating={false} textContent="" onImageClick={vi.fn()} />;
  const label = '已启用 Skill · 主图联验 · v1';
  const read = '查找文件';
  const order = skillFirst ? [label, read] : [read, label];
  const labels = () => {
    for (const button of screen.queryAllByRole('button', { name: /次工具调用/, expanded: false })) {
      fireEvent.click(button);
    }
    return screen.getAllByText(/已启用 Skill|查找文件|执行 plan_ecommerce_images|方案已保存/).map(el => el.textContent);
  };
  push(skillFirst ? skill : search);
  const view = render(draw());
  expect(labels()).toEqual(order.slice(0, 1));
  push(skillFirst ? search : skill);
  view.rerender(draw());
  expect(labels()).toEqual(order);
  const completed: ContentPart = { ...search, status: 'completed' };
  const events: ContentPart[] = [completed, skill, plan, card, { ...plan, tool_call_id: 'plan2' }];
  events.forEach(push);
  const expected = [...order, '执行 plan_ecommerce_images', '方案已保存', '执行 plan_ecommerce_images'];
  view.rerender(draw());
  expect(labels()).toEqual(expected);
  projection.restore('conv', 'assistant', skillFirst ? [skill, completed, plan, card] : [completed, skill, plan, card], '');
  events.forEach(replay);
  view.rerender(draw());
  expect(labels()).toEqual(expected);
  view.rerender(draw(current(), false));
  expect(labels()).toEqual(expected);
  view.unmount();
  render(draw(normalizeMessage({ ...current(), status: 'completed', content: JSON.stringify(current().content) }), false));
  expect(labels()).toEqual(expected);
});
