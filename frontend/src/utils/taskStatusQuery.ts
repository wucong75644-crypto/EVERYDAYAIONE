/** One HTTP lane and one retry budget for every task recovery entry point. */
export function taskStatusScope(): string {
  let userId = '';
  try { userId = JSON.parse(localStorage.getItem('user') || 'null')?.id || ''; } catch { /* No local identity. */ }
  return `${userId}:${localStorage.getItem('current_org_id') || ''}`;
}

export class TaskStatusQuery<T> {
  private scope = '';
  private controller?: AbortController;
  private pending?: Promise<T | null>;
  private nextAt = 0;
  failures = 0;
  private epoch = 0;

  constructor(private load: (signal: AbortSignal) => Promise<T>) {}

  contextKey() {
    if (this.scope !== taskStatusScope()) this.reset();
    return `${this.scope}:${this.epoch}`;
  }

  reset() {
    this.epoch++;
    this.controller?.abort();
    this.controller = undefined;
    this.pending = undefined;
    this.nextAt = 0;
    this.failures = 0;
    this.scope = taskStatusScope();
  }

  waitMs() { return Math.max(0, this.nextAt - Date.now()); }

  fetch(): Promise<T | null> {
    if (this.scope !== taskStatusScope()) this.reset();
    if (this.pending) return this.pending;
    // Suppressed reads are unknown, never an old terminal snapshot that could
    // overwrite a newly resumed generation.
    if (this.waitMs()) return Promise.resolve(null);
    const controller = new AbortController();
    this.controller = controller;
    const scope = this.scope;
    const current = () => this.controller === controller && scope === taskStatusScope();
    const pending = this.load(controller.signal).then(value => {
      if (!current()) return null;
      this.failures = 0;
      this.nextAt = Date.now() + 1000;
      return value;
    }).catch((error: unknown) => {
      if (!current()) return null;
      this.failures++;
      const response = (error as { response?: { headers?: Record<string, unknown> } })?.response;
      const raw = response?.headers?.['retry-after'];
      const seconds = Number(raw);
      const retryMs = raw == null ? 0 : Number.isFinite(seconds)
        ? Math.max(0, seconds * 1000) : Math.max(0, Date.parse(String(raw)) - Date.now());
      const backoff = Math.min(30_000, 5000 * 2 ** Math.min(this.failures - 1, 3));
      this.nextAt = Date.now() + Math.max(Number.isFinite(retryMs) ? retryMs : 0, backoff) + Math.random() * 1000;
      return null;
    }).finally(() => {
      if (this.pending === pending) this.pending = undefined;
    });
    this.pending = pending;
    return pending;
  }
}
