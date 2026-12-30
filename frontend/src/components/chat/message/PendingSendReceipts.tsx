import { RecordingPlayer } from '../media/RecordingPlayer';
import { useCallback, useEffect, useState } from 'react';
import { useWebSocketContext } from '../../../contexts/WebSocketContext';
import { pendingRecordings, checkSend, sameOwner, usePendingReceipts } from '../../../services/sendReceipts';
import { useAuthStore } from '../../../stores/useAuthStore';

export function PendingSendReceipts({ conversationId }: { conversationId: string | null }) {
  const userId = useAuthStore(state => state.user?.id ?? null);
  const orgId = useAuthStore(state => state.currentOrgId);
  const { isConnected, subscribeTaskWithMapping, unsubscribeTask } = useWebSocketContext();
  const receipts = usePendingReceipts();
  const [checking, setChecking] = useState(false);
  const visible = receipts.filter(row => row.conversationId === conversationId && sameOwner(row, { userId, orgId }));
  const check = useCallback(async () => {
    const pending = usePendingReceipts.getState().filter(row =>
      row.conversationId === conversationId && sameOwner(row, { userId, orgId }));
    if (!pending.length) return;
    setChecking(true);
    try {
      await Promise.all(pending.map(row => checkSend(row, { subscribeTask: subscribeTaskWithMapping, unsubscribeTask })));
    } finally {
      setChecking(false);
    }
  }, [conversationId, userId, orgId, subscribeTaskWithMapping, unsubscribeTask]);

  useEffect(() => {
    void check();
    window.addEventListener('online', check);
    return () => window.removeEventListener('online', check);
  }, [check, isConnected]);

  if (!visible.length) return null;
  return (
    <div role="status" className="flex flex-wrap items-center justify-center gap-2 px-3 py-1 text-sm text-amber-800 dark:text-amber-200">
      <span>{visible.length} 条消息送达待核实，请勿重复发送。</span>
      {visible.map(key => {
        const audio = pendingRecordings.get(key);
        return audio && <RecordingPlayer key={key.clientRequestId} recording={audio} />;
      })}
      <button type="button"  className="underline" disabled={checking} onClick={check}>
        {checking ? '核对中…' : '核对送达'}
      </button>
    </div>
  );
}
