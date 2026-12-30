import { useEffect, useState } from 'react';
import { useWebSocketContext } from '../../../contexts/WebSocketContext';
import { sendOwner } from '../../../services/sendReceipts';
import { readSteers, refreshSteers, withdrawSteer, type SteerRow } from '../../../services/steerReceipts';

const labels: Record<SteerRow['status'], string> = {
  enqueued: '已入队，等待送达', delivered: '已送达，处理待核实', processed: '已处理',
  unprocessed: '未处理', withdrawn: '已撤回', control_accepted: '控制请求已受理',
};

// Parent remounts on actor, organization or conversation changes. Only
// server-projected stages survive reload. A timer requests facts, never infers them.
export function SteerReceipts({ conversationId, running }: { conversationId: string; running: boolean }) {
  const [owner] = useState(sendOwner);
  const [rows, setRows] = useState<SteerRow[]>([]);
  const [unavailable, setUnavailable] = useState(false);
  const [busy, setBusy] = useState<string>();
  const [warning, setWarning] = useState('');
  const [expanded, setExpanded] = useState(false);
  const { isConnected } = useWebSocketContext();

  useEffect(() => {
    let version = 0;
    let pending = false;
    let timer: number | undefined;
    const check = async () => {
      const current = ++version;
      window.clearTimeout(timer);
      try {
        const items = await readSteers(conversationId, owner);
        if (current === version) {
          pending = items.some(r => r.status === 'enqueued' || r.status === 'delivered');
          setRows(items);
          setUnavailable(false);
        }
      } catch {
        if (current === version) { setRows([]); setUnavailable(true); }
      } finally {
        if (current === version && (running || pending)) {
          timer = window.setTimeout(() => { if (!document.hidden) void check(); }, 5000);
        }
      }
    };
    const refresh = (e: Event) => {
      if (e.type === 'chat:refresh-steers' && (e as CustomEvent).detail !== conversationId) return;
      if (!document.hidden) void check();
    };
    void check();
    window.addEventListener('online', refresh);
    document.addEventListener('visibilitychange', refresh);
    window.addEventListener('chat:refresh-steers', refresh);
    return () => {
      version++;
      window.clearTimeout(timer);
      window.removeEventListener('online', refresh);
      document.removeEventListener('visibilitychange', refresh);
      window.removeEventListener('chat:refresh-steers', refresh);
    };
  }, [owner, conversationId, running, isConnected]);

  async function withdraw(row: SteerRow) {
    if (busy) return;
    setBusy(row.event_id);
    setWarning('');
    try {
      if (!await withdrawSteer(row, owner)) setWarning('未确认撤回，可能已送达。请核对原任务。');
    } catch {
      setWarning('撤回结果待核实，请核对原任务。');
    } finally {
      setBusy(undefined);
      refreshSteers(conversationId);
    }
  }
  if (!rows.length && !warning && !(unavailable && running)) return null;
  return <div className="max-h-36 overflow-y-auto px-3 py-1 text-sm text-text-secondary">
    {unavailable && <button type="button" className="underline" onClick={() => refreshSteers(conversationId)}>追加状态暂不可用，重新核对</button>}
    {warning && <div role="alert">{warning}</div>}
    <div role="status">
      {(expanded ? rows : rows.slice(0, 1)).map(row =>
        <div key={row.event_id} className="flex flex-wrap items-center gap-x-2">
          <span className="font-medium">追加 · {labels[row.status]}</span>
          <span className={expanded ? 'break-all' : 'min-w-0 flex-1 truncate'}>{row.message}</span>
          {row.status === 'enqueued' && row.can_withdraw && <button type="button" disabled={!!busy}
            className="underline" onClick={() => void withdraw(row)}>{busy === row.event_id ? '核对中…' : '撤回'}</button>}
        </div>)}
    </div>
    {rows.length > 1 && <button type="button" className="underline" aria-expanded={expanded}
      onClick={() => setExpanded(!expanded)}>{expanded ? '收起' : '展开近期追加记录'}</button>}
  </div>;
}
