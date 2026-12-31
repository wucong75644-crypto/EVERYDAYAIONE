import { useId, useState, type ReactNode } from 'react';
import type { ToolStepPart } from '../../../types/message';
import { getToolCallText } from '../../../constants/placeholder';
import { getToolLabel, toolStepReceipt } from './toolStepReceipt';

export default function ToolStepGroup({ steps, firstLabel, children }: {
  firstLabel?: string;
  steps: ToolStepPart[];
  children: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const id = useId();
  const single = steps.length === 1 ? steps[0] : undefined;
  const running = steps.find(step => step.status === 'running');
  const errors = steps.filter(step => step.status === 'error'
    || step.business_facts?.business_status === 'error'
    || step.business_facts?.business_status === 'timeout'
    || step.business_facts?.submission_state === 'not_accepted'
    || step.business_facts?.submission_state === 'failed');
  const uncertain = steps.some(step => step.status === 'unknown' || step.execution_status === 'uncertain'
    || ['uncertain', 'acceptance_unknown', 'outcome_unknown'].includes(step.business_facts?.submission_state ?? '')
    || step.business_facts?.business_status === 'unknown');
  return (
    <div className="min-w-0 py-0.5">
      <button type="button" aria-expanded={expanded} aria-controls={id}
        onClick={() => setExpanded(open => !open)}
        className="group flex min-h-8 max-w-full items-center gap-1.5 rounded-md text-left text-[13px] text-text-secondary hover:text-text-primary focus-visible:outline-offset-2">
        {running && <span aria-hidden="true" className="h-1.5 w-1.5 shrink-0 rounded-full bg-current motion-safe:animate-pulse" />}
        {single ? (
          <>
            <span className="truncate">{firstLabel || getToolLabel(single.tool_name || 'tool')}</span>
            <span className={errors.length ? 'text-amber-700 dark:text-amber-400' : undefined}>
              {toolStepReceipt(single).receipt}
            </span>
          </>
        ) : <span className="shrink-0">{steps.length} 次工具调用</span>}
        {!single && running && <span className="truncate">· {getToolCallText(running.tool_name)}</span>}
        {!single && errors.length > 0 && <span className="shrink-0 text-amber-700 dark:text-amber-400">· {errors.length} 项异常</span>}
        {!single && uncertain && <span className="shrink-0">· 状态待核实</span>}
        <svg aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor"
          className={`h-3.5 w-3.5 shrink-0 motion-safe:transition-transform ${expanded ? 'rotate-90' : ''}`}>
          <path d="m6 3.5 4.5 4.5L6 12.5" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      </button>
      <div id={id} hidden={!expanded} className="ml-1 border-l border-border-default pl-3">
        {expanded && children}
      </div>
    </div>
  );
}
