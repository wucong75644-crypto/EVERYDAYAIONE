import { useEffect, useRef, useState } from 'react';
import { managedMcp, type Catalog, type Change, type Installation, type Receipt, type Ticket } from '../../services/managedMcp';
import { useAuthStore } from '../../stores/useAuthStore';
import { matchesStoredOwner } from '../../utils/accessToken';

const failures = {
  incompatible: '协议不兼容', timeout: '远端连接超时', failed: '连接失败', review_failed: '工具定义未通过检查',
};

const actions = ['install','rotate','probe','discover','approve','enable','disable','revoke','uninstall'];
const digest = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);

export function recoveryState(ticket: Ticket, catalog?: Catalog) {
  if (!catalog) return 'wait';
  const profile = catalog.profiles.find(p => p.profile_id === ticket.profile_id);
  if (ticket.action === 'install') {
    if (catalog.instances.some(row => !row.removed && row.profile_id === ticket.profile_id)) return 'obsolete';
    if (!catalog.available) return 'wait';
    return profile && profile.profile_version === ticket.profile_version && ticket.revision === 0 ? 'retry' : 'obsolete';
  }
  const row = catalog.instances.find(r => r.instance_id === ticket.instance_id);
  if (!row || row.removed || row.profile_id !== ticket.profile_id || row.profile_version !== ticket.profile_version
      || row.revision !== ticket.revision) return 'obsolete';
  if (['disable','revoke','uninstall'].includes(ticket.action)) return 'retry';
  if (!catalog.available || row.health === 'checking') return 'wait';
  if (!row.profile_current || profile?.profile_version !== ticket.profile_version) return 'obsolete';
  if (ticket.action === 'rotate') return 'retry';
  if (!row.credential_configured || !row.credential_mine) return 'obsolete';
  if (ticket.action === 'enable' && (row.enabled || !row.approved.length || !row.snapshot_digest || row.health !== 'connected')) return 'obsolete';
  if (ticket.action === 'approve' && (!row.snapshot_digest || row.snapshot_digest !== ticket.snapshot_digest
      || row.health !== 'connected' || !ticket.digests?.every(d => row.tools.some(t => t.digest === d)))) return 'obsolete';
  return 'retry';
}

function saved(key: string): Ticket[] {
  try {
    const rows = JSON.parse(sessionStorage.getItem(key) || '[]');
    if (!Array.isArray(rows)) return [];
    return rows.flatMap(t => {
      if (typeof t?.request_id !== 'string' || !/^[a-f0-9-]{36}$/i.test(t.request_id)
          || typeof t.profile_id !== 'string' || !actions.includes(t.action)
          || (t.action !== 'install' && typeof t.instance_id !== 'string')) return [];
      return [{ request_id:t.request_id, profile_id:t.profile_id, action:t.action,
        instance_id:t.action === 'install' ? undefined : t.instance_id,
        revision:Number.isInteger(t.revision) ? t.revision : -1,
        profile_version:digest(t.profile_version) ? t.profile_version : '',
        ...(t.action === 'approve' && digest(t.snapshot_digest) && Array.isArray(t.digests)
            && t.digests.every(digest) ? {snapshot_digest:t.snapshot_digest, digests:t.digests} : {}) }];
    });
  } catch { return []; }
}

export function useManagedMcp(userId: string, orgId: string) {
  const key = JSON.stringify(['mcp.requests', userId, orgId]);
  const [tickets, setTickets] = useState(() => saved(key));
  const [verifiedEmpty, setVerifiedEmpty] = useState<string[]>([]);
  const outstanding = useRef(tickets);
  const [catalog, setCatalog] = useState<Catalog>();
  const lastRows = useRef<Installation[]>([]);
  const [previous, setPrevious] = useState<Installation[]>([]);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [reset, setReset] = useState(0);
  const [active, setActive] = useState<Ticket[]>([]);
  const inflight = useRef(new Map<string, Ticket>());
  const controller = useRef<AbortController | null>(null);
  const sequence = useRef(0);

  function invalidate() {
    controller.current?.abort();
    setCatalog(undefined);
    lastRows.current = [];
    setPrevious([]);
    setTickets([]);
    setActive([]);
    setNotice('');
    setError('管理权限已失效，请重新核对账号和组织。');
  }
  function current(signal: AbortSignal) {
    if (signal.aborted) return false;
    const auth = useAuthStore.getState();
    if (auth.user?.id === userId && auth.currentOrgId === orgId && auth.isAuthenticated
      && matchesStoredOwner(userId, orgId)) return true;
    invalidate();
    return false;
  }
  function remember(ticket: Ticket, keep: boolean) {
    const next = outstanding.current.filter(t => t.request_id !== ticket.request_id);
    if (keep) next.push(ticket);
    outstanding.current = next;
    setTickets(next);
    // Only correlation and version identifiers. Never retain credentials or their derivatives.
    try {
      if (next.length) sessionStorage.setItem(key, JSON.stringify(next));
      else sessionStorage.removeItem(key);
    } catch { /* still available in this view */ }
  }
  async function refresh(signal = controller.current?.signal) {
    if (!signal || !current(signal)) return;
    const seq = ++sequence.current;
    try {
      const result = await managedMcp({ userId, orgId }, signal).list();
      if (!current(signal) || seq !== sequence.current) return;
      const prior = lastRows.current;
      setPrevious(history => result.instances.flatMap(row => {
        if (!row.credential_mine || !row.profile_current || row.removed) return [];
        const same = (old: Installation) => old.instance_id === row.instance_id
          && old.credential_version === row.credential_version && old.credential_mine && old.profile_current;
        const old = prior.find(same);
        if (!old) return [];
        if (old.snapshot_digest && old.snapshot_digest !== row.snapshot_digest) return [old];
        return history.filter(same);
      }));
      lastRows.current = result.instances;
      setCatalog(result);
      setReset(n => n + 1);
      return result;
    } catch (e) {
      if (!current(signal)) return;
      if ([401, 403].includes((e as { status?: number }).status || 0)) return invalidate();
      if (seq !== sequence.current) return;
      setVerifiedEmpty([]);
      setCatalog(old => old ? { ...old, available: false } : undefined);
      setError('暂时无法刷新，已显示的状态可能过时。');
    }
  }

  useEffect(() => {
    const control = new AbortController();
    controller.current = control;
    const check = () => { current(control.signal); };
    window.addEventListener('storage', check);
    void refresh(control.signal);
    return () => {
      control.abort();
      window.removeEventListener('storage', check);
    };
    // The session is keyed by actor and organization.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId, orgId]);

  const blocks = (t: Ticket) => recoveryState(t, catalog) !== 'obsolete';
  async function run(ticket: Ticket, change?: Change, row?: Installation, retry = false) {
    const signal = controller.current?.signal;
    if (!signal || !current(signal) || inflight.current.has(ticket.request_id)) return;
    const { request_id: id, action, instance_id: instance } = ticket;
    const existing = [...inflight.current.values(), ...outstanding.current];
    if (change && existing.some(t => t.request_id !== id && blocks(t) && t.profile_id === ticket.profile_id && t.instance_id === instance
      && (t.action === action || !['disable','revoke','uninstall'].includes(action)))) return;
    let empty = false;
    setVerifiedEmpty(old => old.filter(value => value !== id));
    const service = managedMcp({ userId, orgId }, signal);
    inflight.current.set(id, ticket);
    setActive([...inflight.current.values()]);
    setError('');
    setNotice('');
    if (change) remember(ticket, true);
    function accept(receipt?: Partial<Receipt>) {
      if (!receipt || receipt.request_id !== id || receipt.action !== action || !receipt.instance_id
          || (instance && instance !== receipt.instance_id) || !Number.isInteger(receipt.revision)
          || receipt.pending !== false) return;
      remember(ticket, false);
      if (receipt.error) setError(failures[receipt.error] || '检查未通过');
      else setNotice(`已收到请求回执 · ${receipt.instance_id} · 修订 ${receipt.revision}。请核对当前状态。`);
    }
    try {
      let revision = row?.revision ?? 0;
      // A local inspection reserves one revision before contacting the server.
      // Stop only that reservation, never adopt an unrelated newer revision.
      if (!retry && row && change && ['disable', 'revoke', 'uninstall'].includes(action) && row.health !== 'checking') {
        const check = existing.find(t => t.instance_id === instance && ['probe', 'discover'].includes(t.action));
        if (check) {
          const reservation = await service.lookup(check.request_id).catch(e => {
            if ([401, 403].includes(e.status)) throw e;
            return undefined;
          });
          if (!current(signal)) return;
          if (reservation?.pending && reservation.request_id === check.request_id && reservation.instance_id === instance
              && reservation.action === check.action && reservation.revision === revision + 1) revision++;
        }
      }
      if (change && revision !== ticket.revision) remember({ ...ticket, revision }, true);
      const receipt = change ? await service.change(ticket, change, revision) : await service.lookup(id);
      empty = !change && !!receipt && typeof receipt === 'object' && !Array.isArray(receipt) && !Object.keys(receipt).length;
      if (current(signal)) accept(receipt);
    } catch (e) {
      if (!current(signal)) return;
      const status = (e as {status?: number}).status;
      if (status === 401 || status === 403) {
        if (change && !retry) remember(ticket, false);
        return invalidate();
      }
      if (change && (status === 409 || status === 422)) {
        if (!retry) remember(ticket, false);
        setError(status === 409 ? '配置已变化，请核对刷新后的版本并重新选择。' : '请求参数不符合要求，请核对输入。');
      } else if (change) {
        try {
          const receipt = await service.lookup(id);
          if (current(signal)) accept(receipt);
        } catch (readError) {
          if ([401,403].includes((readError as {status?: number}).status || 0) && current(signal)) invalidate();
        }
      }
    } finally {
      if (current(signal)) {
        const result = await refresh(signal);
        if (result && empty && current(signal)) setVerifiedEmpty(old => [...old, id]);
        inflight.current.delete(id);
        if (current(signal)) setActive([...inflight.current.values()]);
      }
    }
  }
  function submit(change: Change, row?: Installation) {
    const profile_id = change.action === 'install' ? change.profile_id : row?.profile_id;
    if (!profile_id) return;
    void run({ request_id: crypto.randomUUID(), action: change.action, instance_id: row?.instance_id, profile_id,
      revision: row?.revision ?? 0, profile_version: change.action === 'install' ? change.profile_version : row!.profile_version,
      ...(change.action === 'approve' ? { snapshot_digest:change.snapshot_digest, digests:change.digests } : {}),
    }, change, row);
  }
  function retry(ticket: Ticket, change: Change) {
    if (!catalog || !verifiedEmpty.includes(ticket.request_id) || change.action !== ticket.action
        || recoveryState(ticket, catalog) !== 'retry') return;
    if (change.action === 'install' && (change.profile_id !== ticket.profile_id
        || change.profile_version !== ticket.profile_version)) return;
    const row = catalog.instances.find(r => r.instance_id === ticket.instance_id);
    if (change.action === 'approve') {
      const order = ticket.digests;
      if (!row || !order || change.snapshot_digest !== row.snapshot_digest || change.digests.length !== order.length
          || new Set(order).size !== order.length) return;
      // The server compares ordered arrays. Use saved IDs only to order the freshly checked definitions.
      const checked = new Set(change.digests);
      const selected = row.tools.filter(tool => checked.has(tool.digest));
      if (selected.length !== order.length || selected.some(tool => !order.includes(tool.digest))) return;
      const digests = selected.map(tool => tool.digest).sort((a, b) => order.indexOf(a) - order.indexOf(b));
      change = { ...change, digests };
    }
    void run({ ...ticket, instance_id:row?.instance_id }, change, row, true);
  }
  const waiting = [...tickets, ...active.filter(a => !tickets.some(t => t.request_id === a.request_id))];
  return { catalog, previous, error, notice, reset, tickets: waiting, active, submit, retry, verifiedEmpty, blocks,
    lookup: (ticket: Ticket) => void run(ticket), refresh: () => { setError(''); void refresh(); } };
}
