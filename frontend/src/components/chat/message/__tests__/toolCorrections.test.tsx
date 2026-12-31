import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ToolStepPart } from '../../../../types/message';
import { normalizeMessage } from '../../../../utils/messageUtils';
import { mergeToolStep, restoreToolSteps } from '../../../../utils/toolStepProjection';
import MessageContentBlocks from '../MessageContentBlocks';
import { taskStepPresentation } from '../taskStepPresentation';

const error: ToolStepPart = {
  type: 'tool_step', tool_name: 'read_file', tool_call_id: 'a', status: 'error',
};
const fixed: ToolStepPart = {
  ...error, tool_call_id: 'b', status: 'completed', resolves_tool_call_ids: ['a'],
  business_facts: { business_status: 'success', dispatch: 'started', coverage: 'complete' },
};

function view(content: ToolStepPart[], streaming = false) {
  const message = normalizeMessage({
    id: 'm', conversation_id: 'c', role: 'assistant', status: 'completed', content,
  });
  if (!streaming) message.content = restoreToolSteps(message.content);
  return <MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={streaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />;
}

describe('explicit tool correction receipts', () => {
  it('updates the summary without collapsing the expanded original failure, including on reload', () => {
    const steps = [error, { ...error, tool_call_id: 'b', status: 'running' as const }];
    const { rerender, unmount } = render(view(steps, true));
    fireEvent.click(screen.getByRole('button', { name: /1 项异常未解决/ }));
    expect(screen.getByText('执行中')).toBeVisible();
    expect(mergeToolStep(steps, 'b', fixed)).toBe(true);
    rerender(view(steps, true));
    expect(screen.getByText('失败 · 已纠正')).toBeVisible();
    expect(screen.queryByText(/未解决/)).toBeNull();
    unmount();
    render(view(steps));
    expect(screen.getByRole('button', { name: /1 项已纠正/ })).toHaveAttribute('aria-expanded', 'false');
  });

  it('separates acceptance from completion and preserves unrelated failures', () => {
    render(view([{ ...error, execution_status: 'not_started', business_facts: {
      business_status: 'not_started', dispatch: 'not_started', coverage: 'unknown', submission_state: 'not_dispatched',
    } }, { ...error, tool_call_id: 'c' }, {
      ...fixed, execution_status: 'accepted', business_facts: {
        business_status: 'waiting', dispatch: 'started', coverage: 'unknown', submission_state: 'accepted',
      },
    }]));
    expect(screen.getByText(/1 项已纠正/)).toBeVisible();
    expect(screen.getByText(/1 项已受理/)).toBeVisible();
    expect(screen.getByText(/1 项异常未解决/)).toBeVisible();
    expect(screen.queryByText(/已完成/)).toBeNull();
  });

  it.each<[string, ToolStepPart[]]>([
    ['unlinked', [error, { ...fixed, resolves_tool_call_ids: undefined }]],
    ['out of order', [fixed, error]],
    ['foreign tool', [error, { ...fixed, tool_name: 'other' }]],
    ['ambiguous', [error, { ...error, tool_name: 'other' }, fixed]],
    ['restricted', [error, { ...fixed, business_facts: { ...fixed.business_facts!, restricted: true } }]],
    ['uncertain', [{ ...error, execution_status: 'uncertain' }, fixed]],
    ['not dispatched', [error, { ...fixed, execution_status: 'not_started' }]],
    ['partial', [error, { ...fixed, business_facts: { ...fixed.business_facts!, coverage: 'partial' } }]],
    ['unknown dispatch', [error, { ...fixed, business_facts: { ...fixed.business_facts!, dispatch: 'unknown' } }]],
    ['more pages', [error, { ...fixed, business_facts: { ...fixed.business_facts!, has_more: true } }]],
    ['no facts', [error, { ...fixed, business_facts: undefined }]],
  ])('does not infer correction for %s', (_, steps) => {
    expect(taskStepPresentation(steps).corrected.size).toBe(0);
  });
});
