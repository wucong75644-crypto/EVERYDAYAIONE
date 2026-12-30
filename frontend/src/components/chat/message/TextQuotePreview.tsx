import type { TextQuote } from '../../../types/message';

export function TextQuotePreview({ quote, onRemove }: { quote: TextQuote; onRemove?: () => void }) {
  return (
    <div className="my-1 flex max-w-full items-start gap-2 border-l-2 border-current pl-2 text-sm">
      <blockquote className="min-w-0 flex-1 break-words">
        <span className="text-xs opacity-75">引用原文</span>
        <p className="line-clamp-3 whitespace-pre-wrap">{quote.excerpt}</p>
      </blockquote>
      {onRemove && <button type="button" className="shrink-0 underline" onClick={onRemove}>移除引用</button>}
    </div>
  );
}
