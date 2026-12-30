/**
 * TextContextMenu 单测
 *
 * 覆盖：
 * - 渲染两个菜单项（引用/复制）
 * - 有选区时引用使用选区文字
 * - 无选区时引用使用全文
 * - 复制走 clipboard.writeText
 * - ESC / 点击外部关闭菜单
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { webcrypto } from 'node:crypto';
import { render, waitFor, screen, fireEvent } from '@testing-library/react';
import TextContextMenu from '../menus/TextContextMenu';

describe('TextContextMenu', () => {
  const baseProps = {
    x: 100,
    y: 200,
    fullText: '这是完整文字',
    selectedText: '',
    messageId: 'msg-123',
    conversationId: 'conv',
    source: { index: 2, part: { type: 'text' as const, text: '这是完整文字' }, start: 0, excerpt: '这是完整文字' },
    onClose: vi.fn(),
  };

  beforeEach(() => {
    vi.clearAllMocks();
    Object.defineProperty(crypto, "subtle", { configurable: true, value: webcrypto.subtle });
  });

  it('renders 引用 and 复制', () => {
    render(<TextContextMenu {...baseProps} />);
    expect(screen.getByText('引用')).toBeInTheDocument();
    expect(screen.getByText('复制')).toBeInTheDocument();
  });

  it('dispatches chat:quote-text with full text when no selection', async () => {
    const handler = vi.fn();
    window.addEventListener('chat:quote-text', handler);

    render(<TextContextMenu {...baseProps} />);
    fireEvent.click(screen.getByText('引用'));

    await waitFor(() => expect(handler).toHaveBeenCalledTimes(1));
    const detail = (handler.mock.calls[0][0] as CustomEvent).detail;
    expect(detail.quote.excerpt).toBe('这是完整文字');
    expect(detail.quote.source_message_id).toBe('msg-123');
    expect(baseProps.onClose).toHaveBeenCalled();

    window.removeEventListener('chat:quote-text', handler);
  });

  it('dispatches chat:quote-text with selected text when selection present', async () => {
    const handler = vi.fn();
    window.addEventListener('chat:quote-text', handler);

    render(<TextContextMenu {...baseProps} selectedText="部分选中" source={{
      index: 2, part: { type: 'text', text: '第二稿部分选中', content_artifact_id: 'rev' }, start: 3, excerpt: '部分选中',
    }} />);
    fireEvent.click(screen.getByText('引用'));

    await waitFor(() => expect(handler).toHaveBeenCalledTimes(1));
    const detail = (handler.mock.calls[0][0] as CustomEvent).detail;
    expect(detail.quote).toMatchObject({ excerpt: '部分选中', source_artifact_id: 'rev', start: 3, end: 7 });
    expect(detail.quote.source_sha256).toMatch(/^[a-f0-9]{64}$/);

    window.removeEventListener('chat:quote-text', handler);
  });

  it('copies effective text via clipboard.writeText', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });

    render(<TextContextMenu {...baseProps} selectedText="一段选区" />);
    fireEvent.click(screen.getByText('复制'));

    // 异步 microtask
    await Promise.resolve();
    expect(writeText).toHaveBeenCalledWith('一段选区');
  });

  it('closes on ESC', () => {
    const onClose = vi.fn();
    render(<TextContextMenu {...baseProps} onClose={onClose} />);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).toHaveBeenCalled();
  });

  it('closes on outside click', () => {
    const onClose = vi.fn();
    render(<TextContextMenu {...baseProps} onClose={onClose} />);
    fireEvent.mouseDown(document.body);
    expect(onClose).toHaveBeenCalled();
  });
});

import { locateSelection } from '../message/textQuote';
it('locates the second occurrence using the selected block and Unicode code points', () => {
  const text = '🙂价格待核。价格待核';
  const block = document.createElement('span');
  block.dataset.quoteIndex = '1';
  block.textContent = text;
  const range = document.createRange();
  range.setStart(block.firstChild!, 7);
  range.setEnd(block.firstChild!, 11);
  const message = { content: [{ type: 'text', text }, { type: 'text', text, content_artifact_id: 'second' }] };
  expect(locateSelection(message as never, block, range)).toMatchObject({
    index: 1, start: 6, excerpt: '价格待核', part: { content_artifact_id: 'second' },
  });
  message.content[1].text = '**' + text + '**';
  expect(locateSelection(message as never, block, range)).toBeNull();
});
