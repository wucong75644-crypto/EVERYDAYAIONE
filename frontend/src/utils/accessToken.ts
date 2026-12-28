/** Local hints only. Authentication and authorization still happen on the server. */
function claims(token: string): { exp?: unknown; sub?: unknown } | undefined {
  const payloadPart = token.split('.')[1];
  if (!payloadPart) return undefined;
  try {
    const normalized = payloadPart.replace(/-/g, '+').replace(/_/g, '/');
    const padded = normalized.padEnd(Math.ceil(normalized.length / 4) * 4, '=');
    return JSON.parse(atob(padded));
  } catch {
    return undefined;
  }
}

export function isAccessTokenExpired(
  token: string,
  nowMs: number = Date.now(),
  skewMs: number = 30000,
): boolean {
  const exp = claims(token)?.exp;
  return typeof exp === 'number' && exp * 1000 <= nowMs + skewMs;
}

/** A cross-tab login can replace the token before the cached user changes. */
export function matchesStoredOwner(userId: string | null, orgId: string | null,
  token = localStorage.getItem('access_token')) {
  try {
    const account = JSON.parse(localStorage.getItem('user') || 'null')?.id ?? null;
    const subject = token && claims(token)?.sub;
    return userId === account && orgId === localStorage.getItem('current_org_id')
      && (subject == null || subject === userId);
  } catch {
    return false;
  }
}
