import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { DraftProvider, useDraftScope } from '../../../hooks/useDraftSlot';
import { useInputDraftTransaction } from '../input/useInputDraftTransaction';
import TextContextMenu from '../menus/TextContextMenu';

function Editor() {
  const scope = useDraftScope()!;
  const { quote, clearQuote } = useInputDraftTransaction({
    conversationId: 'a', prompt: '输入', setPrompt: vi.fn(),
  });
  return <>
    <output>{quote?.excerpt ?? '无引用'}</output>
    <button onClick={() => scope.begin()?.settle(false)}>发送</button>
    <button onClick={() => scope.begin()?.settle(true)}>立即拒绝</button>
    {quote && <button onClick={clearQuote}>清除</button>}
  </>;
}

const view = (text: string, id = "a") => <DraftProvider conversationId={id}>
  <Editor />
  <TextContextMenu x={5} y={5} messageId={text} conversationId="a" selectedText="" fullText={text}
    source={{ index:0, start:0, excerpt:text, part:{type:'text',text} }} onClose={vi.fn()} />
</DraftProvider>;

let pending: ((value: ArrayBuffer) => void)[];
const complete = (index: number) => act(async () => { pending[index](new ArrayBuffer(32)); });
beforeEach(() => {
  pending = [];
  vi.stubGlobal('crypto', {subtle:{digest: () => new Promise<ArrayBuffer>(resolve => pending.push(resolve))}});
});
afterEach(() => { vi.unstubAllGlobals(); });

it.each(['发送','立即拒绝'])('invalidates pending digests at submission even after %s', async action => {
  render(view('旧稿引用'));
  fireEvent.click(screen.getByText('引用'));
  fireEvent.click(screen.getByText(action));
  await complete(0);
  expect(screen.getByRole('status')).toHaveTextContent('无引用');
});

it('preserves the latest selection when digests complete out of order', async () => {
  const { rerender } = render(view('旧选区'));
  fireEvent.click(screen.getByText('引用'));
  rerender(view('新选区'));
  fireEvent.click(screen.getByText('引用'));
  await complete(1);
  expect(screen.getByRole('status')).toHaveTextContent('新选区');
  await complete(0);
  expect(screen.getByRole('status')).toHaveTextContent('新选区');
});

it('does not resurrect a cleared quote when another selection is still pending', async () => {
  const { rerender } = render(view('首选区'));
  fireEvent.click(screen.getByText('引用'));
  await complete(0);
  rerender(view('待核选区'));
  fireEvent.click(screen.getByText('引用'));
  fireEvent.click(screen.getByText('清除'));
  await complete(1);
  expect(screen.getByRole('status')).toHaveTextContent('无引用');
});

it('invalidates a pending digest when leaving and returning to the same draft', async () => {
  const { rerender } = render(view('旧稿引用'));
  fireEvent.click(screen.getByText('引用'));
  rerender(view('切走', 'b'));
  rerender(view('旧稿引用'));
  await complete(0);
  expect(screen.getByRole('status')).toHaveTextContent('无引用');
});

it('allows the menu to close while verification completes', async () => {
  const { rerender } = render(view('正确引用'));
  fireEvent.click(screen.getByText('引用'));
  rerender(<DraftProvider conversationId="a"><Editor /></DraftProvider>);
  await complete(0);
  expect(screen.getByRole('status')).toHaveTextContent('正确引用');
});
