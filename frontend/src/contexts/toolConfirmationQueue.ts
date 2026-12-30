import type { ToolConfirmRequest } from '../components/chat/modals/ToolConfirmModal';
import type { UseWebSocketReturn, WSMessage } from '../hooks/useWebSocket';
import { redactConfirmationArguments, redactConfirmationText } from '../utils/confirmationDisplay';

type Entry = ToolConfirmRequest & {
  taskId: string;
  conversationId: string;
  readOnly?: boolean;
  sent?: boolean;
};
const key = (entry: Entry) => JSON.stringify([entry.conversationId, entry.taskId, entry.toolCallId]);
const decided = (entry: Entry) => entry.status === 'recorded' || entry.status === 'conflict';
const valid = (id: unknown): id is string => typeof id === 'string' && !!id.trim();
const expired = (entry: Entry) => !(Date.parse(entry.expiresAt || '') > Date.now());
const INDEX = 'chat:confirmation:pending:';
const WAIT_MS = 5000;

export function clearConfirmationIndex(owner: string) {
  try { sessionStorage.removeItem(INDEX + owner); } catch { /* storage unavailable */ }
}

/** Restore only identifiers for read-back. A reload can never create an actionable dialog. */
function restore(owner: string): Entry[] {
  try {
    const rows = JSON.parse(sessionStorage.getItem(INDEX + owner) || '[]');
    if (!Array.isArray(rows)) return [];
    return rows.flatMap(row => {
      const { conversationId, taskId, toolCallId, expiresAt } = row ?? {};
      if (![conversationId, taskId, toolCallId, expiresAt].every(valid)
          || !Number.isFinite(Date.parse(expiresAt))) return [];
      return [{ conversationId, taskId, toolCallId, expiresAt, timeout: 0,
        toolName: '工具操作', description: '仅核对原操作记录', arguments: {},
        readOnly: true, status: 'unconfirmed' }];
    });
  } catch { return []; }
}

export class ToolConfirmationQueue {
  private rows: Entry[];
  private dismissed = new Map<string, number>();
  private timers = new Map<string, ReturnType<typeof setTimeout>>();
  private active = true;
  private index = 0;
  private expiryTimer?: ReturnType<typeof setTimeout>;

  constructor(private owner: string, private send: UseWebSocketReturn['send'],
    private current: () => boolean, private render: (rows: Entry[]) => void) {
    this.rows = restore(owner);
  }

  private publish() {
    if (!this.active || !this.current()) return;
    // Release all recovery guards at their own deadlines, including hidden dialogs.
    clearTimeout(this.expiryTimer);
    let next = Infinity;
    for (const row of this.rows) {
      if (decided(row) || row.status === 'expired') continue;
      if (expired(row)) row.status = 'expired';
      else next = Math.min(next, Date.parse(row.expiresAt!));
    }
    if (Number.isFinite(next)) {
      this.expiryTimer = setTimeout(() => this.publish(), Math.min(2147483647, next - Date.now()));
    }
    const index = this.rows.map(({ conversationId, taskId, toolCallId, expiresAt }) =>
      ({ conversationId, taskId, toolCallId, expiresAt }));
    if (!index.length) clearConfirmationIndex(this.owner);
    else {
      try { sessionStorage.setItem(INDEX + this.owner, JSON.stringify(index)); }
      catch { /* The in-memory queue still works when storage is disabled. */ }
    }
    this.render([...this.rows]);
  }

  dispose() {
    this.active = false;
    clearTimeout(this.expiryTimer);
    this.timers.forEach(clearTimeout);
    this.timers.clear();
    this.rows = [];
  }

  receive = (msg: WSMessage) => {
    if (!this.active || !this.current()) return;
    const { conversation_id: conversationId, task_id: taskId, payload: p } = msg;
    if (!valid(conversationId) || !valid(taskId) || !valid(p?.tool_call_id)) return;
    const id = JSON.stringify([conversationId, taskId, p.tool_call_id]);
    const row = this.rows.find(item => key(item) === id);
    if (msg.type === 'tool_confirm_request') {
      this.dismissed.forEach((until, old) => { if (until <= Date.now()) this.dismissed.delete(old); });
      if (row || this.dismissed.has(id) || !valid(p.tool_name) || !valid(p.expires_at)
          || !Number.isFinite(Date.parse(p.expires_at)) || !p.arguments
          || typeof p.arguments !== 'object' || Array.isArray(p.arguments)) return;
      const entry: Entry = {
        toolCallId: p.tool_call_id, conversationId, taskId,
        toolName: redactConfirmationText(p.tool_name),
        description: redactConfirmationText(valid(p.description) ? p.description : ''),
        arguments: redactConfirmationArguments(p.arguments as Record<string, unknown>),
        timeout: Number(p.timeout), expiresAt: p.expires_at, status: 'pending',
      };
      if (expired(entry)) entry.status = 'expired';
      this.rows.push(entry);
      this.publish();
      return;
    }
    if (msg.type !== 'tool_confirm_receipt' || !row || decided(row)
        || p.conversation_id !== conversationId || p.task_id !== taskId) return;
    if ((p.status === 'recorded' || p.status === 'conflict') && typeof p.approved === 'boolean') {
      row.approved = p.approved;
      row.status = row.choice !== undefined && row.choice !== p.approved ? 'conflict' : p.status;
    } else if (p.status === 'expired' || expired(row) || row.status === 'expired') {
      row.status = 'expired';
    } else if (p.status === 'pending' && !row.readOnly && !row.sent) {
      row.status = row.choice === undefined ? 'pending' : 'unsent';
    } else {
      row.status = 'unconfirmed';
    }
    this.clearTimer(id);
    this.publish();
  };

  show() { this.publish(); }

  reconnect() {
    for (const row of this.rows) if (!decided(row)) this.transmit(row);
  }

  private clearTimer(id: string) {
    clearTimeout(this.timers.get(id));
    this.timers.delete(id);
  }

  private transmit(row: Entry, answer?: boolean) {
    if (!this.active || !this.current() || decided(row)) return;
    if (answer !== undefined) {
      if (row.readOnly || row.sent || !['pending', 'unsent'].includes(row.status || '')) return;
      if (expired(row)) { row.status = 'expired'; this.publish(); return; }
      row.choice = answer;
      row.sent = true;
    }
    const id = key(row);
    this.clearTimer(id);
    const query = answer === undefined;
    const payload = { task_id: row.taskId, conversation_id: row.conversationId,
      tool_call_id: row.toolCallId, ...(query ? {} : { approved: answer }) };
    let accepted = false;
    if (row.status !== 'expired') row.status = 'checking';
    try {
      accepted = this.send({ type: query ? 'tool_confirm_query' : 'tool_confirm_response', payload });
    } catch { /* Synchronous socket failure, retain the user's selection. */ }
    if (decided(row)) return;
    if (!accepted) {
      if (!query) row.sent = false;
      row.status = row.status === 'expired' || expired(row) ? 'expired' : query ? 'unconfirmed' : 'unsent';
    } else if (row.status === 'checking') {
      this.timers.set(id, setTimeout(() => {
        this.timers.delete(id);
        if (!query) this.transmit(row);
        else { row.status = expired(row) ? 'expired' : 'unconfirmed'; this.publish(); }
      }, WAIT_MS));
    }
    this.publish();
  }

  props(rows: Entry[]) {
    const row = rows[this.index];
    const live = (id: string) => row && row === this.rows[this.index] && row.toolCallId === id;
    return {
      request: row ? { ...row, queueSize: rows.length, queueIndex: this.index + 1 } : null,
      onConfirm: (id: string) => { if (live(id)) this.transmit(row, true); },
      onReject: (id: string) => { if (live(id)) this.transmit(row, false); },
      onQuery: (id: string) => { if (live(id)) this.transmit(row); },
      onNext: (id: string) => {
        if (!live(id) || this.rows.length < 2) return;
        this.index = (this.index + 1) % this.rows.length;
        this.publish();
      },
      onDismiss: (id: string) => {
        if (!live(id)) return;
        this.clearTimer(key(row));
        this.dismissed.set(key(row), Date.parse(row.expiresAt || ''));
        this.rows.splice(this.index, 1);
        if (this.index >= this.rows.length) this.index = 0;
        this.publish();
      },
    };
  }
}
