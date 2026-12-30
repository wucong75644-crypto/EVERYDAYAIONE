import type { Message, TextPart, TextQuote } from '../../../types/message';

export type QuoteSelection = {
  part: TextPart;
  index: number;
  start: number;
  excerpt: string;
};

export function locateSelection(message: Message, element: HTMLElement, range: Range | null): QuoteSelection | null {
  const index = Number(element.dataset.quoteIndex);
  const part = message.content[index];
  if (part?.type !== 'text' || part.content_incomplete || !part.text.trim()) return null;
  if (!range) return { part, index, start: 0, excerpt: part.text };
  if (!element.contains(range.commonAncestorContainer)) return null;
  const excerpt = range.toString();
  if (!excerpt.trim()) return null;
  // A DOM range uses UTF-16 offsets. The wire format uses Unicode code points.
  const prefix = range.cloneRange();
  prefix.selectNodeContents(element);
  prefix.setEnd(range.startContainer, range.startOffset);
  let offset = prefix.toString().length;
  if (element.textContent !== part.text) {
    // Markdown punctuation may be absent in the rendered selection. Only
    // infer the raw offset when there is exactly one matching occurrence.
    offset = part.text.indexOf(excerpt);
    if (offset < 0 || offset !== part.text.lastIndexOf(excerpt)) return null;
  }
  if (!part.text.startsWith(excerpt, offset)) return null;
  return { part, index, start: Array.from(part.text.slice(0, offset)).length, excerpt };
}

export async function bindQuote(messageId: string, source: QuoteSelection): Promise<TextQuote> {
  const { part, index, start, excerpt } = source;
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(part.text));
  return {
    source_message_id: messageId,
    source_content_index: index,
    start,
    end: start + Array.from(excerpt).length,
    excerpt,
    source_sha256: Array.from(new Uint8Array(digest), n => n.toString(16).padStart(2, '0')).join(''),
    ...(part.content_artifact_id && { source_artifact_id: part.content_artifact_id }),
  };
}
