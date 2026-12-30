import { z } from 'zod';
import { gateCoverage, type GoalProgress } from '../../types/deliveryGoal';

const labels = {
  file: '文件', text: '正文', image: '图片', receipt: '回执', data: '数据',
  source: '来源', read: '原文读取', result: '业务结果',
};
const statuses = { complete: '已满足', partial: '部分满足', missing: '缺少证据' };

export function GoalProgressList({ rows }: { rows?: GoalProgress[] }) {
  if (!rows?.length) return null;
  return <ol aria-label="交付目标核验" className="mt-1 space-y-1 text-xs text-text-secondary">
    {rows.map((goal, index) => <li key={index} className="break-words">
      目标 {index + 1} · {labels[goal.kind]} {goal.matched}/{goal.minimum} · {statuses[goal.status]}
      {!!goal.missing_sources && <span> · 还缺 {goal.missing_sources} 个来源</span>}
    </li>)}
  </ol>;
}

export function DeliveryCoverage({ gate }: { gate: unknown }) {
  const parsed = gateCoverage.safeParse(gate);
  if (!parsed.success) return null;
  const { coverage, passed } = parsed.data;
  return <div className="mt-1 text-xs">
    {coverage.status === 'partial' && <p className="text-warning">
      {passed ? '仅满足部分目标，允许部分交付' : '仅满足部分目标，未通过交付检查'}
    </p>}
    <GoalProgressList rows={coverage.goals} />
  </div>;
}

const contract = z.object({
  evidence_version: z.literal(1), allow_partial: z.boolean().default(false),
  goals: z.array(z.object({
    kind: z.enum(['file', 'text', 'source', 'read', 'result']),
    sources: z.array(z.string()).default([]), source_mode: z.enum(['all', 'any']).default('all'),
    minimum: z.number().int().positive().default(1), format: z.string().optional(),
    allow_builtin: z.boolean().default(false), fresh: z.boolean().default(false), allow_empty: z.boolean().default(false),
    tools: z.array(z.string()).default([]), revision: z.string().optional(), period: z.string().optional(),
  })).min(1),
});

function sourceLabel(source: string, ordinal: number) {
  const label = `来源 ${ordinal}`;
  if (!/^https?:\/\//i.test(source)) return label;
  try {
    const { hostname } = new URL(source);
    return `${label}（${hostname}）`;
  } catch {
    return label;
  }
}

export function ApprovedGoals({ snapshot }: { snapshot?: Record<string, unknown> | null }) {
  const plan = snapshot?.candidate ?? snapshot;
  const raw = z.object({ output_contract: contract }).safeParse(plan);
  if (!raw.success) return null;
  const { goals, allow_partial } = raw.data.output_contract;
  const sources = [...new Set(goals.flatMap(goal => goal.sources))];
  return <div className="mt-2 space-y-1 text-xs text-text-secondary">
    <p className="font-medium">交付要求 · {allow_partial ? '允许部分交付' : '须全部满足'}</p>
    <ol className="space-y-1">
      {goals.map((goal, index) => <li key={index} className="break-words">
        {[
          `目标 ${index + 1} · ${labels[goal.kind]}至少 ${goal.minimum} 项`,
          goal.sources.length > 0 && `${goal.sources.length} 个指定来源${goal.source_mode === 'all' ? '均需满足' : '任选其一'}`,
          goal.sources.map(source => sourceLabel(source, sources.indexOf(source) + 1)).join('、'),
          goal.format && /^[a-zA-Z0-9]{1,12}$/.test(goal.format) && goal.format.toUpperCase(),
          (goal.fresh || goal.kind === 'file') && '本次新取得',
          goal.period && (/^[0-9年月日季度周至到昨今本上个近天一二三四五六七八九十小时末Q ~–—-]{1,48}$/.test(goal.period)
            ? `期间 ${goal.period}` : '限定期间'), goal.revision && '限定版本',
          goal.tools.length > 0 && `限定 ${goal.tools.length} 种可选方法`,
          goal.allow_builtin && '允许内置来源', goal.allow_empty && '允许空结果',
        ].filter(Boolean).join(' · ')}
      </li>)}
    </ol>
  </div>;
}
