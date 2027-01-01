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
    fireEvent.click(screen.getByRole('button', { name: /1 次调用失败/ }));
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
    expect(screen.getByText(/1 次调用失败/)).toBeVisible();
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

it.each([true, false])('keeps conflicting receipts neutral in either order, streaming=%s', streaming => {
  const opposite: ToolStepPart = { ...error, tool_call_id: 'b', output: 'sensitive' };
  for (const parts of [[fixed, opposite], [opposite, fixed], [fixed, opposite, fixed],
    [{ ...fixed, status: 'error' as const }]]) {
    const blocks: ToolStepPart[] = [];
    for (const part of parts) mergeToolStep(blocks, part.tool_call_id, part);
    const { unmount } = render(view(streaming ? blocks : parts, streaming));
    fireEvent.click(screen.getByRole('button', { name: /状态待核实/ }));
    expect(screen.getAllByText('状态待核实')).toHaveLength(2);
    expect(screen.queryByText(/已纠正|失败|sensitive|已完成/)).toBeNull();
    unmount();
  }
});

it.each([true, false])('distinguishes unsuccessful attempts from the task result, streaming=%s', streaming => {
  const { rerender } = render(view([error, { ...fixed, resolves_tool_call_ids: undefined }], streaming));
  expect(screen.getByRole('button')).toHaveTextContent('1 次调用失败');
  expect(screen.queryByText(/未解决|已纠正/)).toBeNull();
  rerender(view([{ ...error, execution_status: 'not_started', business_facts: {
    dispatch: 'not_started', coverage: 'unknown', business_status: 'not_started',
  } }, { ...error, tool_call_id: 'c', execution_status: 'cancelled' },
  { ...error, tool_call_id: 'd', execution_status: 'uncertain' },
  { ...error, tool_call_id: 'e', business_facts: { ...fixed.business_facts!, restricted: true } }], streaming));
  const group = screen.getByRole('button');
  expect(group).toHaveTextContent('1 次未执行');
  expect(group).toHaveTextContent('1 次已取消');
  expect(group).toHaveTextContent('状态待核实');
  expect(group).not.toHaveTextContent('失败');
});

it('preserves explicit links on duplicate success, but not across distinct sources or revocation', () => {
  const earlier = { ...fixed, resolves_tool_call_ids: undefined };
  const corrected = (items: ToolStepPart[]) => taskStepPresentation([error, fixed, ...items]).corrected.size;
  expect(corrected([earlier])).toBe(1);
  expect(corrected([{ ...earlier, business_facts: { ...fixed.business_facts!, source_ref: 'other' } }])).toBe(0);
  expect(corrected([{ ...earlier, business_facts: { ...fixed.business_facts!, restricted: true } }, fixed])).toBe(0);
  expect(corrected([{ ...earlier, business_facts: { ...fixed.business_facts!, truncated: true } }])).toBe(0);
});

it.each([true, false])('shows only a public category after expanding a failure, streaming=%s', streaming => {
  const failed = { ...error, error_category: 'arguments' as const };
  const { rerender } = render(view([failed], streaming));
  expect(screen.queryByText(/失败类别/)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: /失败/ }));
  expect(screen.getByText('失败类别：调用参数')).toBeVisible();
  rerender(view([{ ...failed, business_facts: { ...fixed.business_facts!, restricted: true } }], streaming));
  expect(screen.queryByText(/调用参数/)).toBeNull();
  rerender(view([{ ...failed, error_category: 'private' as never }], streaming));
  expect(screen.queryByText(/失败类别|private/)).toBeNull();
});

it('never counts corrected calls as completed calls', () => {
  render(view([error, fixed]));
  const summary = screen.getByRole('button');
  expect(summary).toHaveTextContent('1 项已纠正');
  expect(summary).not.toHaveTextContent('已完成');
});

it.each([true, false])('keeps single partial coverage consistent on expand and revocation, streaming=%s', streaming => {
  const partial = { ...fixed, business_facts: { ...fixed.business_facts!, coverage: 'partial' as const } };
  const { rerender } = render(view([partial], streaming));
  fireEvent.click(screen.getByRole('button', { name: /部分完成/ }));
  expect(screen.getAllByText('部分完成')).toHaveLength(2);
  expect(screen.queryByText(/已完成|已纠正/)).toBeNull();
  const restricted = { ...partial, execution_status: 'partial' as const,
    business_facts: { ...partial.business_facts, restricted: true } };
  rerender(view([restricted, error], streaming));
  expect(screen.getByText('无权查看')).toBeVisible();
  expect(screen.queryByText(/部分完成|已完成|已纠正/)).toBeNull();
});

const rejectedArgs: ToolStepPart = {
  ...error, error_category: 'arguments', execution_status: 'not_started',
  business_facts: { dispatch: 'not_started', business_status: 'not_started',
    submission_state: 'not_dispatched', coverage: 'unknown' },
};
const fixedArgs: ToolStepPart = {
  ...fixed, resolution_kind: 'arguments', business_facts: { ...fixed.business_facts!, coverage: 'unknown' },
};

it.each([true, false])('shows argument correction without inferring coverage, streaming=%s', streaming => {
  const blocks = [rejectedArgs, fixedArgs, { ...fixedArgs, resolution_kind: undefined, resolves_tool_call_ids: undefined }];
  render(view(blocks, streaming));
  const summary = screen.getByRole('button');
  expect(summary).toHaveTextContent('1 项参数已纠正');
  expect(summary).not.toHaveTextContent(/已完成|调用失败/);
  fireEvent.click(summary);
  expect(screen.getByText('未执行 · 参数已纠正')).toBeVisible();
  expect(restoreToolSteps(blocks)[1]).toMatchObject({ business_facts: { coverage: 'unknown' } });
});

it('requires a single verified pre-dispatch argument error and a non-partial success', () => {
  const count = (a: ToolStepPart, b: ToolStepPart) => taskStepPresentation([a, b]).corrected.size;
  expect(count(rejectedArgs, { ...fixedArgs, business_facts: fixed.business_facts })).toBe(1);
  for (const step of [error, { ...rejectedArgs, error_category: undefined }, { ...rejectedArgs, execution_status: undefined },
    { ...rejectedArgs, business_facts: fixed.business_facts }]) expect(count(step, fixedArgs)).toBe(0);
  for (const step of [{ ...fixedArgs, resolution_kind: undefined }, { ...fixedArgs, resolves_tool_call_ids: ['a', 'c'] },
    ...[{ truncated: true }, { has_more: true }, { restricted: true }, { coverage: 'partial' as const }].map(
      change => ({ ...fixedArgs, business_facts: { ...fixedArgs.business_facts!, ...change } }))]) {
    expect(count(rejectedArgs, step)).toBe(0);
  }
});
