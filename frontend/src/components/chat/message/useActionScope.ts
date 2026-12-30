import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { useAuthStore } from '../../../stores/useAuthStore';
import { matchesStoredOwner } from '../../../utils/accessToken';

/** Keep a mounted action bound to the original account, including changes in another tab. */
export function useActionScope() {
  const [owner] = useState(() => {
    const auth = useAuthStore.getState();
    return { userId: auth.user?.id ?? null, orgId: auth.currentOrgId };
  });
  const active = useRef(false);
  const [invalid, setInvalid] = useState(false);
  const current = useCallback(() => {
    const auth = useAuthStore.getState();
    return active.current && (auth.user?.id ?? null) === owner.userId && auth.currentOrgId === owner.orgId
      && (!owner.userId || (auth.isAuthenticated && matchesStoredOwner(owner.userId, owner.orgId)));
  }, [owner]);
  useLayoutEffect(() => {
    active.current = true;
    const check = () => {
      if (!current()) { active.current = false; setInvalid(true); }
    };
    const unsubscribe = useAuthStore.subscribe(check);
    window.addEventListener('storage', check);
    return () => {
      active.current = false;
      unsubscribe();
      window.removeEventListener('storage', check);
    };
  }, [current]);
  return { owner, current, invalid };
}
