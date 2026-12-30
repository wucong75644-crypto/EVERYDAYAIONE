import { useEffect, useRef } from 'react';
import { useMessageStore, normalizeMessage } from '../stores/useMessageStore';
import { taskRecoveryContext } from '../utils/taskRestoration';
import { mergeLatest, readLatestMessages } from '../utils/messageHistory';
import { logger } from '../utils/logger';

/** Reconcile durable messages without replacing loaded history or active streams. */
export function useConversationResultSync(connected: boolean, orgId: string | null) {
  const wake = useRef<(reconnect: boolean) => void>(() => {});
  useEffect(() => {
    let disposed = false;
    let pending = false;
    let requested = false;
    let reconnectPending = false;
    const controller = new AbortController();
    const sync = async () => {
      if (disposed || document.visibilityState === 'hidden') return;
      if (pending) { requested = true; return; }
      const initial = useMessageStore.getState();
      const id = initial.currentConversationId;
      const cached = id ? initial.getCachedMessages(id) : null;
      // Initial loading belongs to MessageArea, not this reconciliation path.
      if (!id || !cached) return;
      const scope = taskRecoveryContext();
      pending = true;
      try {
        const isCurrent = () => !disposed && scope === taskRecoveryContext() &&
          useMessageStore.getState().currentConversationId === id;
        const response = await readLatestMessages(id, scope, isCurrent, { signal: controller.signal });
        if (!response || !isCurrent()) return;
        const fetched = response.messages.map(normalizeMessage);
        const store = useMessageStore.getState();
        const current = store.getCachedMessages(id);
        if (!current || current.messages !== cached.messages ||
            store.streamingMessages !== initial.streamingMessages) return;
        const known = new Map(current.messages.map(message => [message.id, message]));
        const incoming = fetched.reverse().filter(message => {
          const previous = known.get(message.id);
          if (message.id === store.streamingMessages.get(id)) return false;
          if (!previous) return true;
          // A tab completion may finish an existing placeholder. Do not
          // overwrite same-revision edits to an already settled message.
          return (message.context_revision ?? -1) > (previous.context_revision ?? -1)
            || (['pending', 'streaming'].includes(previous.status)
              && ['completed', 'failed', 'interrupted'].includes(message.status));
        });
        if (incoming.length) {
          store.setMessagesForConversation(id, mergeLatest(current.messages, incoming), current.hasMore);
        }
        reconnectPending = false;
        store.clearForceRefresh(id);
      } catch (error) {
        if (!disposed) logger.error('conversationSync', 'Message reconciliation failed', error);
      } finally {
        pending = false;
        // A reconnect joins a valid read. If that read failed or became
        // stale, the new connection still needs its own reconciliation.
        if ((requested || reconnectPending) && !disposed) {
          requested = false;
          reconnectPending = false;
          void sync();
        }
      }
    };
    const unsubscribe = useMessageStore.subscribe((state, previous) => {
      const id = state.currentConversationId;
      if (id && state.forceRefreshConversations.has(id) &&
          (state.forceRefreshConversations !== previous.forceRefreshConversations || id !== previous.currentConversationId)) {
        void sync();
      }
    });
    const onVisible = () => { if (!pending) void sync(); };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('online', onVisible);
    wake.current = reconnect => {
      if (!pending) void sync();
      else if (reconnect) reconnectPending = true;
    };
    void sync();
    return () => {
      disposed = true;
      controller.abort();
      unsubscribe();
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('online', onVisible);
      wake.current = () => {};
    };
  }, [orgId]);

  // Only the polling schedule belongs to the socket. An online event can
  // already be fetching older pages when the socket becomes connected.
  const previousConnection = useRef(connected);
  useEffect(() => {
    const reconnected = connected && !previousConnection.current;
    previousConnection.current = connected;
    if (reconnected) wake.current(true);
    if (connected) return;
    const timer = window.setInterval(() => wake.current(false), 30_000);
    return () => window.clearInterval(timer);
  }, [connected]);
}
