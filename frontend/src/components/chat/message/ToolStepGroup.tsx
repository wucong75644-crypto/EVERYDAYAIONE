import { useId, useState, type ReactNode } from 'react';
import type { ToolStepPart } from '../../../types/message';
import { getToolCallText } from '../../../constants/placeholder';
import { getToolLabel, toolStepReceipt } from './toolStepReceipt';

export default function ToolStepGroup({ steps, firstLabel, children, corrected }: {
  firstLabel?: string;
  corrected: ReadonlyMap<ToolStepPart, '已纠正' | '参数已纠正'>;
  steps: ToolStepPart[];
  children: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const id = useId();
  const single = steps.length === 1 ? steps[0] : undefined;
  const running = steps.find(step => step.status === 'running' && !step.business_facts?.restricted);
  const states = steps.map(step => ({ ...toolStepReceipt(step), corrected: corrected.get(step) }));
  const errors = states.filter(state => state.failed && !state.corrected);
  const skipped = states.filter((state, i) => steps[i].status !== 'running' && state.undispatched && !state.corrected && !state.pending
    && !state.isCancelled && !state.restricted).length;
  const cancelled = states.filter(state => state.isCancelled && !state.restricted).length;
  const uncertain = states.some(state => state.uncertain);
  const accepted = states.filter(state => state.accepted).length;
  const repaired = states.filter(state => state.corrected === '已纠正').length;
  const argumentsFixed = states.filter(state => state.corrected === '参数已纠正').length;
  const completed = states.every(state => state.successful && !state.partial);
  return (
    <div className="min-w-0 py-0.5">
      <button type="button" aria-expanded={expanded} aria-controls={id}
        onClick={() => setExpanded(open => !open)}
        className="group flex flex-wrap min-h-8 max-w-full items-center gap-1.5 rounded-md text-left text-[13px] text-text-secondary hover:text-text-primary focus-visible:outline-offset-2">
        {running && <span aria-hidden="true" className="h-1.5 w-1.5 shrink-0 rounded-full bg-current motion-safe:animate-pulse" />}
        {single ? (
          <>
            <span className="truncate">{firstLabel || getToolLabel(single.tool_name || 'tool')}</span>
            <span className={errors.length ? 'text-amber-700 dark:text-amber-400' : undefined}>
              {states[0].corrected ?? states[0].receipt}
            </span>
          </>
        ) : <span className="shrink-0">{completed && '已完成 '}{steps.length} 次工具调用</span>}
        {!single && running && <span className="truncate">· {getToolCallText(running.tool_name)}</span>}
        {!single && errors.length > 0 && <span className="shrink-0 text-amber-700 dark:text-amber-400">· {errors.length} 次调用失败</span>}
        {!single && skipped > 0 && <span className="shrink-0">· {skipped} 次未执行</span>}
        {!single && cancelled > 0 && <span className="shrink-0">· {cancelled} 次已取消</span>}
        {!single && argumentsFixed > 0 && <span className="shrink-0">· {argumentsFixed} 项参数已纠正</span>}
        {!single && repaired > 0 && <span className="shrink-0">· {repaired} 项已纠正</span>}
        {!single && accepted > 0 && <span className="shrink-0">· {accepted} 项已受理</span>}
        {!single && states.some(state => state.partial) && <span className="shrink-0">· 部分完成</span>}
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
