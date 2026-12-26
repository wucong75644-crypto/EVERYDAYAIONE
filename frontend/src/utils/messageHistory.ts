import { getMessages } from '../services/message';
import { useMessageStore, type Message } from '../stores/useMessageStore';

type Page = Awaited<ReturnType<typeof getMessages>>;
type Reader = () => boolean;
interface HistoryRead {
  history?: Message[];
  bindings: Map<string, string>;
  readers: Set<Reader>;
  streamOwner?: Reader;
  controller: AbortController;
  result: Promise<Page | null>;
}
const pending = new Map<string, HistoryRead>();

// Never publish just the head of a gap. Otherwise it becomes a false
// overlap for every subsequent sync and hides missing rows permanently.
async function readThroughBoundary(id: string, history: Message[] | undefined,
  active: Reader, signal: AbortSignal): Promise<Page | null> {
  const first = await getMessages(id, 30, 0);
  if (!history?.length || !first?.messages || first.messages.length < 30) return first;
  const known = new Set(history.map(m => m.id));
  const cursors = new Set<string>();
  const messages = [...first.messages];
  let page = first;
  while (page.messages.length >= 30 && !page.messages.some(m => known.has(m.id))) {
    if (!active() || signal.aborted || useMessageStore.getState().messages?.[id] !== history) return null;
    const cursor = page.messages.at(-1)?.id;
    if (!cursor || cursors.has(cursor)) throw new Error('Message history cursor did not advance');
    cursors.add(cursor);
    page = await getMessages(id, 30, 0, cursor, signal);
    messages.push(...page.messages);
  }
  return { ...page, messages };
}

// Join the entire cursor walk, including when a second consumer starts
// after the first page. Leaving one view must not cancel another reader.
export function readLatestMessages(id: string, scope: string, current: Reader,
  { signal, settlingStream }: { signal?: AbortSignal; settlingStream?: string } = {}) {
  const { messages, streamingMessages: bindings } = useMessageStore.getState();
  const history = messages?.[id];
  const key = JSON.stringify([scope, id]);
  let read = pending.get(key);
  if (!read || read.history !== history || read.bindings !== bindings || read.controller.signal.aborted) {
    const readers = new Set<Reader>();
    const controller = new AbortController();
    const active = () => [...readers].some(valid => valid());
    const result = readThroughBoundary(id, history, active, controller.signal).finally(() => {
      if (pending.get(key)?.result === result) pending.delete(key);
    });
    read = { history, bindings, readers, controller, result };
    pending.set(key, read);
  }
  const { readers, controller, result } = read;
  const valid = () => !signal?.aborted && current();
  readers.add(valid);
  // Only the matching terminal task can retire a live binding. A parallel
  // view must not publish the same batch minus its last (streaming) row.
  if (settlingStream && bindings.get(id) === settlingStream) read.streamOwner = valid;
  const leave = () => {
    readers.delete(valid);
    if (!readers.size) controller.abort();
  };
  signal?.addEventListener('abort', leave, { once: true });
  const shared = read;
  return result.then(page => {
    if (!valid() || (shared.streamOwner !== valid && shared.streamOwner?.())) return null;
    return page;
  }).finally(() => signal?.removeEventListener('abort', leave));
}

// A first page is not a snapshot of all loaded pages. Keep older history,
// optimistic rows and newer revisions even if the server page is shorter.
export function mergeLatest(history: Message[] = [], latest: Message[], streamingId?: string) {
  if (!history.length) return latest;
  const rows = new Map(history.map(m => [m.id, m]));
  for (const message of latest) {
    const previous = rows.get(message.id);
    if (previous && (message.id === streamingId ||
        (previous.context_revision ?? -1) > (message.context_revision ?? -1))) continue;
    rows.set(message.id, message);
  }
  return [...rows.values()].sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at));
}
