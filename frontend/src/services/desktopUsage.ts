import { request, type RequestOwner } from './api';

export type Period = '今日' | '近7天' | '本月';
export interface ReceiptGroup {
  alias: string;
  user_id: string;
  model_id: string;
  phase: string;
  requests: number;
  credits: number;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  reasoning_tokens: number | null;
  cache_reported_requests: number | null;
  cache_eligible_prompt_tokens: number | null;
  cached_tokens: number | null;
  cache_creation_input_tokens: number | null;
  bailian_cost_nano_cny: number | null;
  bailian_baseline_nano_cny: number | null;
  bailian_priced_requests: number;
  kie_cost_micros: number | null;
  kie_baseline_micros: number | null;
  kie_priced_requests: number;
}

export function interval(period: Period, now = Date.now()) {
  const hour = 3600000;
  const local = new Date(now + 8 * hour);
  const day = period === '本月' ? 1 : local.getUTCDate() - (period === '今日' ? 0 : 6);
  const start = Date.UTC(local.getUTCFullYear(), local.getUTCMonth(), day) - 8 * hour;
  return { since: new Date(start).toISOString(), until: new Date(Math.max(start + 1, now)).toISOString() };
}

export async function desktopUsage(period: Period, signal: AbortSignal, expectedOwner: RequestOwner) {
  const { data } = await request<{ data: ReceiptGroup[] }>({
    method: 'GET', url: '/org/desktop/usage', expectedOwner,
    params: interval(period), signal,
  });
  return data.filter(row => row.phase === 'confirmed' && row.cache_reported_requests != null);
}

export function ratio(num: number | null, den: number | null) {
  return num == null || !den ? '—' : (100 * num / den).toFixed(2) + '%';
}

export function summary(rows: ReceiptGroup[]) {
  function sum(key: keyof ReceiptGroup) {
    const values = rows.flatMap(r => r[key] == null ? [] : [Number(r[key])]);
    return values.length ? values.reduce((a,b) => a+b, 0) : null;
  }
  const requests = sum('requests');
  const reported = sum('cache_reported_requests');
  const priced = (sum('bailian_priced_requests') ?? 0) + (sum('kie_priced_requests') ?? 0);
  const comparable = priced === requests && rows.every(r =>
    r.kie_cost_micros != null ? r.kie_baseline_micros != null : r.bailian_baseline_nano_cny != null);
  function savings(cost: number | null, baseline: number | null) {
    return comparable && baseline != null && cost != null ? baseline - cost : null;
  }
  const cny = sum('bailian_cost_nano_cny');
  const kie = sum('kie_cost_micros');
  return {
    requests, credits: sum('credits'), coverage: ratio(reported, requests),
    hits: ratio(sum('cached_tokens'), sum('cache_eligible_prompt_tokens')),
    cny, kie, incomplete: priced !== requests, comparable,
    savedCny: savings(cny, sum('bailian_baseline_nano_cny')),
    savedKie: savings(kie, sum('kie_baseline_micros')),
  };
}
