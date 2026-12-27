import { z } from 'zod';

const state = z.enum(['complete', 'partial', 'missing']);
const count = z.number().int().nonnegative();

// The public projection uses plan order. Discard internal identifiers and sources.
export const goalProgress = z.object({
  kind: z.enum(['file', 'text', 'image', 'receipt', 'data', 'result', 'source', 'read']),
  status: state, matched: count, minimum: z.number().int().positive(), missing_sources: count.optional(),
});
export type GoalProgress = z.infer<typeof goalProgress>;

export const gateCoverage = z.object({
  passed: z.boolean(),
  coverage: z.object({ status: state, goals: z.array(goalProgress) }),
});
export type CompletionGate = {
  passed: boolean;
  reasons: string[];
  coverage?: z.infer<typeof gateCoverage>['coverage'];
};
