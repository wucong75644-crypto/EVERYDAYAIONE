import type { RequestOwner } from '../services/api';
import { createContext, useCallback, useContext, useLayoutEffect, useRef, useState,
  type Dispatch, type ReactNode, type SetStateAction } from 'react';

// A slot identifies one editable generation. Fields and asynchronous upload
// callbacks stay bound to it even after another conversation becomes active.
interface Drafts {
  active: symbol;
  pending?: symbol;
  saved?: symbol[];
}
interface DraftScope {
  owner?: RequestOwner;
  slot: symbol;
  live: Set<symbol>;
  edited: Set<symbol>;
  pending: boolean;
  saved: boolean;
  startQuote: () => () => boolean;
  cancelQuote: () => void;
  toggle: (empty: boolean) => void;
  adopt: (id: string) => boolean;
  begin: () => {
    bind: (id: string) => boolean;
    settle: (rejected: boolean) => void;
    current: () => boolean;
    mounted: () => boolean;
  } | null;
}
const DraftContext = createContext<DraftScope | null>(null);
export const useDraftScope = () => useContext(DraftContext);

/** Mounted once per authenticated actor and organization. No input goes into browser storage. */
export function DraftProvider({ owner: initialOwner, conversationId, children }: { owner?: RequestOwner; conversationId: string | null; children: ReactNode }) {
  const [owner] = useState(initialOwner);
  const [sessions, setSessions] = useState(() => new Map<string | null, Drafts>());
  const [edited] = useState(() => new Set<symbol>());
  const busy = useRef(new Set<symbol>());
  const focus = useRef(conversationId);
  const mounted = useRef(false);
  useLayoutEffect(() => {
    const remaining = new Set([...sessions.values()].flatMap(d => [d.active, d.pending, ...d.saved ?? []]));
    edited.forEach(key => { if (!remaining.has(key)) edited.delete(key); });
    focus.current = conversationId;
    mounted.current = true;
    return () => { mounted.current = false; };
  }, [conversationId, sessions, edited]);
  const selected = sessions.get(conversationId);
  // The menu closes immediately. Keep selection order with the editor, not the menu.
  const pendingQuote = useRef<symbol | null>(null);
  const cancelQuote = useCallback(() => { pendingQuote.current = null; }, []);
  useLayoutEffect(() => cancelQuote, [selected?.active, conversationId, cancelQuote]);
  const startQuote = () => {
    const token = Symbol('quote');
    pendingQuote.current = token;
    return () => mounted.current && pendingQuote.current === token;
  };
  if (!selected) {
    const active = Symbol('conversation');
    setSessions(new Map(sessions).set(conversationId, { active }));
    return null;
  }
  const live = new Set([...sessions.values()].flatMap(d => [d.active, ...(d.pending ? [d.pending] : []), ...d.saved ?? []]));
  const slot = selected.active;
  const adopt = (id: string) => {
    if (!mounted.current || conversationId || focus.current !== null) return false;
    setSessions(previous => {
      const fresh = previous.get(null);
      if (fresh?.active !== slot || previous.has(id)) return previous;
      const next = new Map(previous);
      next.delete(null);
      return next.set(id, fresh);
    });
    return true;
  };
  const begin = () => {
    if (selected.pending || busy.current.has(slot)) return null;
    cancelQuote();
    busy.current.add(slot);
    let owner = conversationId;
    const active = Symbol('next draft');
    setSessions(previous => new Map(previous).set(conversationId, { ...selected, active, pending: slot }));
    return {
      mounted: () => mounted.current,
      current: () => mounted.current && focus.current === owner,
      bind: (id: string) => {
        owner = id;
        setSessions(previous => {
          const draft = previous.get(conversationId);
          if (draft?.pending !== slot) return previous;
          const next = new Map(previous);
          next.delete(conversationId);
          return next.set(id, draft);
        });
        return mounted.current && focus.current === conversationId;
      },
      settle: (rejected: boolean) => {
        busy.current.delete(slot);
        const untouched = !edited.has(active);
        setSessions(previous => {
          const draft = previous.get(owner);
          if (draft?.pending !== slot) return previous;
          const next = { ...draft, pending: undefined };
          if (rejected) {
            if (untouched) next.active = slot;
            else next.saved = [slot, ...draft.saved ?? []];
          }
          return new Map(previous).set(owner, next);
        });

      },
    };
  };
  const toggle = (empty: boolean) => {
    if (!selected.saved?.length || selected.pending) return;
    cancelQuote();
    const [active, ...saved] = selected.saved;
    setSessions(previous => new Map(previous).set(conversationId, { active, saved: empty ? saved : [...saved, slot] }));
  };
  return <DraftContext.Provider value={{ owner, slot, live, edited, startQuote, cancelQuote,
    pending: !!selected.pending, saved: !!selected.saved?.length, adopt, begin, toggle }}>
    {children}
  </DraftContext.Provider>;
}

const unscoped = Symbol('unscoped');
export function useDraftState<T>(initial: T, trackEdits = true): [T, Dispatch<SetStateAction<T>>] {
  const scope = useDraftScope();
  const slot = scope?.slot ?? unscoped;
  const [values, setValues] = useState(() => new Map<symbol, T>());
  const [fallback] = useState(() => initial);
  const live = scope?.live;
  const edited = scope?.edited;
  const valid = useRef(live);
  useLayoutEffect(() => {
    valid.current = live;
    if (!live || ![...values.keys()].some(key => !live.has(key))) return;
    setValues(previous => new Map([...previous].filter(([key]) => live.has(key))));
  }, [live, values]);
  const set = useCallback<Dispatch<SetStateAction<T>>>(action => {
    if (valid.current && !valid.current.has(slot)) return;
    if (trackEdits) edited?.add(slot);
    setValues(previous => {
      const value = previous.has(slot) ? previous.get(slot)! : fallback;
      const next = typeof action === 'function' ? (action as (v: T) => T)(value) : action;
      return Object.is(value, next) ? previous : new Map(previous).set(slot, next);
    });
  }, [slot, fallback, edited, trackEdits]);
  return [values.has(slot) ? values.get(slot)! : fallback, set];
}
