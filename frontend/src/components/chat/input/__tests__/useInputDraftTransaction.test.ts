import { act, renderHook } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { useInputDraftTransaction } from '../useInputDraftTransaction';

describe('useInputDraftTransaction', () => {
  it('clears immediately and does not merge a rejected draft with newer input', () => {
    const setPrompt = vi.fn();
    const { result, rerender } = renderHook(
      ({ prompt }) => useInputDraftTransaction({
        prompt, setPrompt,
      }),
      { initialProps: { prompt: '旧草稿' } },
    );

    act(() => result.current.clearPromptForSubmission());
    expect(setPrompt).toHaveBeenLastCalledWith('');

    rerender({ prompt: '等待期间的新草稿' });
    act(() => result.current.restorePromptAfterRejection('旧草稿'));
    expect(setPrompt).toHaveBeenCalledTimes(1);
  });
});

it('keeps only a scoped source selection apart from the instruction and supports removal', () => {
  const setPrompt = vi.fn();
  const { result } = renderHook(() => useInputDraftTransaction({ conversationId: 'c', prompt: '只看', setPrompt }));
  const quote = { source_message_id: 'm', excerpt: '确认', source_content_index: 1, start: 0, end: 2, source_sha256: 'a'.repeat(64) };
  const dispatch = (detail: unknown) => act(() => { window.dispatchEvent(new CustomEvent('chat:quote-text', { detail })); });
  dispatch({ text: '普通粘贴' });
  dispatch({ conversationId: 'other', quote });
  expect(result.current.quote).toBeNull();
  dispatch({ conversationId: 'c', quote });
  expect(result.current.quote).toEqual(quote);
  act(() => result.current.clearQuote());
  expect(result.current.quote).toBeNull();
  expect(setPrompt).not.toHaveBeenCalled();
});
