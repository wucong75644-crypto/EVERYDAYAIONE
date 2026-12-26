import { useEffect, useRef } from 'react';
import { toast } from 'react-hot-toast';
import { useMessageStore } from '../stores/useMessageStore';
import { taskStatusQuery } from '../utils/taskRestoration';

const NOTICE = 'task-status-sync';

export function hasTrackedTasks() {
  const state = useMessageStore.getState();
  return state.streamingMessages.size > 0 || Object.values(state.messages).some(messages =>
    messages.some(message => message.role === 'assistant'
      && ['pending', 'processing'].includes(message.status)
      && ['image', 'video'].includes(String(message.generation_params?.type))));
}

/** Scheduling only: existing task/message reconciliation owns all result merging. */
export function useTaskStatusSync(connected: boolean, identity: string, sync: () => Promise<void>, ready = true) {
  const readyRef = useRef(ready);
  readyRef.current = ready;
  const syncRef = useRef(sync);
  syncRef.current = sync;
  const connectedRef = useRef(connected);
  connectedRef.current = connected;
  const wakeRef = useRef<() => void>(() => {});

  useEffect(() => {
    let disposed = false;
    let running = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let disconnectedChecks = 0;
    const schedule = (delay: number) => {
      if (disposed || timer || running || document.visibilityState === 'hidden' || (!hasTrackedTasks() && !taskStatusQuery.failures)) return;
      timer = setTimeout(() => { timer = undefined; void run(); }, Math.max(delay, taskStatusQuery.waitMs()));
    };
    const run = async () => {
      if (disposed || running || !readyRef.current || document.visibilityState === 'hidden') return;
      if (taskStatusQuery.waitMs()) { schedule(taskStatusQuery.waitMs()); return; }
      running = true;
      try {
        await syncRef.current();
        if (disposed) return;
        if (taskStatusQuery.failures >= 3) toast('状态更新延迟，正在恢复', { id: NOTICE, duration: Infinity });
        else if (!taskStatusQuery.failures) toast.dismiss(NOTICE);
      } catch {
        // A result read can fail independently of the task snapshot. Preserve
        // existing UI and let the next reconciliation recover it.
      } finally {
        running = false;
        if (connectedRef.current) disconnectedChecks = 0;
        const delay = connectedRef.current ? 15_000
          : Math.min(30_000, 5000 * 2 ** Math.min(disconnectedChecks++, 3)) + Math.random() * 1000;
        schedule(delay);
      }
    };
    const wake = () => {
      if (timer) clearTimeout(timer);
      timer = undefined;
      if (document.visibilityState !== 'hidden') void run();
    };
    wakeRef.current = wake;
    const unsubscribe = useMessageStore.subscribe(() => {
      if (!hasTrackedTasks() && !taskStatusQuery.failures) {
        if (timer) clearTimeout(timer);
        timer = undefined;
      } else schedule(1500);
    });
    document.addEventListener('visibilitychange', wake);
    window.addEventListener('online', wake);
    schedule(1500);
    return () => {
      disposed = true;
      if (timer) clearTimeout(timer);
      unsubscribe();
      document.removeEventListener('visibilitychange', wake);
      window.removeEventListener('online', wake);
      taskStatusQuery.reset();
      toast.dismiss(NOTICE);
    };
  }, [identity]);

  const previous = useRef({ connected, identity, ready });
  useEffect(() => {
    const last = previous.current;
    previous.current = { connected, identity, ready };
    // An idle socket closing has no task to settle. Reconnect, identity and
    // hydration changes still wake the existing recovery path.
    if (last.connected && !connected && last.identity === identity && last.ready === ready
        && !hasTrackedTasks() && !taskStatusQuery.failures) return;
    wakeRef.current();
  }, [connected, identity, ready]);
}
