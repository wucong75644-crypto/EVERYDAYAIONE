import { isToolErrorCategory, toolErrorCategories } from '../../../constants/toolErrorCategories';
/**
 * 工具调用步骤折叠卡片
 *
 * 对标 Vercel AI SDK 的 <Tool> 组件。
 * 展示工具调用的名称、状态（running/completed/error）、耗时，
 * 折叠区可展开查看 Input（调用参数）+ Result（返回结果）。
 */

import { useState, memo } from 'react';
import { getToolLabel, toolStepReceipt } from './toolStepReceipt';
import ResultFileDownload from './ResultFileDownload';
import { MESSAGE_CONTENT_LAYOUT } from './messageContentLayout';
import type { ToolStepPart } from '../../../types/message';

interface ToolStepCardProps {
  businessFacts?: ToolStepPart['business_facts'];
  resultFiles?: ToolStepPart['result_files'];
  conversationId?: string;
  executionStatus?: ToolStepPart['execution_status'];
  toolName: string;
  toolCallId: string;
  notStarted?: boolean;
  conflict?: true;
  errorCategory?: ToolStepPart['error_category'];
  status?: ToolStepPart['status'];
  code?: string;
  output?: string;
  input?: string;
  elapsedMs?: number;
  displayLabel?: string;
  initiallyExpanded?: boolean;
  corrected?: '已纠正' | '参数已纠正';
}

/** 格式化耗时 */
function formatElapsed(ms: number): string {
  if (ms < 1000) return `${ms}ms`;
  const s = (ms / 1000).toFixed(1);
  return `${s}s`;
}

const isCodeTool = (name: string) => name === 'code_execute';

/** 尝试格式化 JSON 字符串，失败则原样返回 */
function tryFormatJson(raw: string): string {
  try {
    return JSON.stringify(JSON.parse(raw), null, 2);
  } catch {
    return raw;
  }
}

export default memo(function ToolStepCard({
  toolName,
  toolCallId,
  executionStatus,
  businessFacts,
  resultFiles,
  conversationId,
  notStarted,
  conflict,
  errorCategory,
  status,
  code: streamedCode,
  output: streamedOutput,
  input: streamedInput,
  elapsedMs,
  initiallyExpanded = false,
  corrected,
  displayLabel,
}: ToolStepCardProps) {
  const [expanded, setExpanded] = useState(initiallyExpanded);
  const label = displayLabel || getToolLabel(toolName);
  const { receipt, successful, failed, allowDetails, restricted, isCancelled } = toolStepReceipt({
    projection_conflict: conflict, business_facts: businessFacts, execution_status: executionStatus, status: status ?? 'unknown',
  }, notStarted);
  const category = failed && isToolErrorCategory(errorCategory) ? toolErrorCategories[errorCategory] : undefined;
  const canExpand = allowDetails && !!(category || streamedCode || streamedOutput || streamedInput);
  const code = streamedCode;
  const input = streamedInput;
  const output = streamedOutput;

  return (
    <div
      key={toolCallId}
      className={`my-1.5 ${MESSAGE_CONTENT_LAYOUT.fill} rounded-lg border overflow-hidden text-xs ${
        isCancelled
          ? 'border-l-2 border-l-yellow-500 border-border-default/60 bg-bg-subtle/30'
          : 'border-border-default/60 bg-bg-subtle/40'
      }`}
    >
      {/* Header — 始终可见 */}
      <button
        type="button"
        aria-expanded={canExpand ? expanded : undefined}
        aria-disabled={!canExpand}
        onClick={() => canExpand && setExpanded((p) => !p)}
        className={`flex w-full flex-wrap items-center gap-2 px-3 py-2 text-left ${
          canExpand ? 'cursor-pointer hover:bg-bg-subtle/80' : 'cursor-default'
        }`}
      >
        {/* 展开箭头（仅可展开时显示） */}
        {canExpand ? (
          <svg
            className={`w-3 h-3 shrink-0 text-text-tertiary transition-transform duration-200 ${
              expanded ? 'rotate-90' : ''
            }`}
            fill="none" viewBox="0 0 24 24" stroke="currentColor"
          >
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
          </svg>
        ) : (
          <span className="w-3 shrink-0" />
        )}

        {/* 工具图标 */}
        <span className="shrink-0">
          {isCodeTool(toolName) ? '💻' : '🔧'}
        </span>

        {/* 工具名 */}
        <span className="font-medium text-text-secondary min-w-0 flex-auto basis-20 [overflow-wrap:anywhere]">
          {label}
        </span>

        {/* 状态标签 */}
        <span className={`flex min-w-0 flex-wrap items-center gap-1 ${successful
          ? 'text-green-600 dark:text-green-400' : 'text-text-secondary'}`}>
          <span>{receipt}{corrected && !restricted && <> · {corrected}</>}</span>
          {!restricted && elapsedMs != null && <span className="text-text-disabled">{formatElapsed(elapsedMs)}</span>}
        </span>
      </button>
      {successful && conversationId && Array.isArray(resultFiles) && resultFiles.length === 1 && (
        <ResultFileDownload key={JSON.stringify([conversationId, toolCallId, resultFiles[0]?.ref, resultFiles[0]?.expires_at])}
          file={resultFiles[0]} conversationId={conversationId} callId={toolCallId} />
      )}

      {/* 折叠内容区：Input（调用参数）+ Result（返回结果），对齐 Claude 风格 */}
      {expanded && canExpand && (
        <div className="border-t border-border-default/40 px-3 py-2 space-y-2">
          {category && <div>失败类别：{category}</div>}
          {/* Input：调用参数（code_execute 显示代码，其他工具显示 JSON 参数） */}
          {code && (
            <div>
              <div className="text-[10px] font-medium text-text-tertiary mb-1 uppercase tracking-wider">Input</div>
              <pre className="rounded-md bg-[var(--color-bg-primary)] border border-border-default/40 p-2 overflow-x-auto text-[11px] leading-relaxed text-text-secondary max-h-60 overflow-y-auto">
                <code>{code}</code>
              </pre>
            </div>
          )}
          {input && !code && (
            <div>
              <div className="text-[10px] font-medium text-text-tertiary mb-1 uppercase tracking-wider">Input</div>
              <pre className="rounded-md bg-[var(--color-bg-primary)] border border-border-default/40 p-2 overflow-x-auto text-[11px] leading-relaxed text-text-secondary max-h-60 overflow-y-auto">
                <code>{tryFormatJson(input)}</code>
              </pre>
            </div>
          )}

          {/* Result：返回结果 */}
          {output && (
            <div>
              <div className="text-[10px] font-medium text-text-tertiary mb-1 uppercase tracking-wider">Result</div>
              <pre className={`rounded-md p-2 overflow-x-auto text-[11px] leading-relaxed max-h-60 overflow-y-auto whitespace-pre-wrap ${
                status === 'error'
                  ? 'bg-red-50 text-red-600 dark:bg-red-950/30 dark:text-red-400'
                  : 'bg-[var(--color-bg-primary)] border border-border-default/40 text-text-secondary'
              }`}>
                {output}
              </pre>
            </div>
          )}
          {/* Cancelled：显式提示用户中断（无 output 时） */}
          {isCancelled && !output && (
            <div className="text-[11px] text-yellow-700 dark:text-yellow-500 flex items-center gap-1.5">
              <span>⏸</span>
              <span>已取消（结果不可用）</span>
            </div>
          )}
        </div>
      )}
    </div>
  );
});
