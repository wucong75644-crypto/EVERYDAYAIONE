/**
 * 文字右键上下文菜单
 *
 * 在用户消息文字气泡上右键弹出：
 * - 引用：保留原消息、块、版本与所选范围
 * - 复制：把全文或当前选中片段复制到剪贴板
 *
 * 壳逻辑（位置/ESC/外部关闭/样式）走 BaseContextMenu，这里只负责拼业务回调。
 */

import { useActionScope } from '../message/useActionScope';
import { useDraftScope } from '../../../hooks/useDraftSlot';
import { bindQuote, type QuoteSelection } from '../message/textQuote';
import { Quote, Copy } from 'lucide-react';
import { toast } from 'react-hot-toast';
import BaseContextMenu, { type ContextMenuItem } from './BaseContextMenu';

interface TextContextMenuProps {
  x: number;
  y: number;
  /** 完整气泡文字（无选区时使用） */
  fullText: string;
  /** 当前选区文字（trim 后非空才生效） */
  selectedText: string;
  messageId: string;
  conversationId: string;
  source: QuoteSelection | null;
  closing?: boolean;
  onClose: () => void;
}

export default function TextContextMenu({
  x,
  y,
  fullText,
  selectedText,
  messageId,
  conversationId,
  source,
  closing = false,
  onClose,
}: TextContextMenuProps) {
  // 有选中片段就引用/复制片段，否则用全文
  const { current: active, invalid } = useActionScope();
  const draft = useDraftScope();
  const effectiveText = selectedText.trim() ? selectedText : fullText;

  const handleQuote = async () => {
    if (!active()) return;
    const slot = draft?.slot;
    const current = draft?.startQuote();
    onClose();
    if (!source) {
      toast.error('无法准确定位原文，请重新选择或复制文字');
      return;
    }
    if (Array.from(source.excerpt).length > 16000) {
      toast.error('引用最多支持 16000 个字符，请缩小选区');
      return;
    }
    try {
      const quote = await bindQuote(messageId, source);
      if (current && !current()) return;
      window.dispatchEvent(new CustomEvent('chat:quote-text', { detail: { conversationId, slot, quote } }));
    } catch {
      if (current && !current()) return;
      toast.error('无法核对原文版本，请复制文字');
    }
  };

  const handleCopy = async () => {
    if (!active()) return;
    try {
      await navigator.clipboard.writeText(effectiveText);
      if (active()) toast.success('已复制到剪贴板');
    } catch {
      if (active()) toast.error('复制失败');
    }
    onClose();
  };

  const items: ContextMenuItem[] = [
    { label: '引用', icon: Quote, onClick: handleQuote, tone: 'accent' },
    { label: '复制', icon: Copy, onClick: handleCopy, tone: 'secondary' },
  ];

  if (invalid) return null;
  return <BaseContextMenu x={x} y={y} items={items} closing={closing} onClose={onClose} />;
}
