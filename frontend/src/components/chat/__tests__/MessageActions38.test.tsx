import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import MessageActions from '../message/MessageActions';

const props = { conversationId: 'c', messageId: 'm', content:'同文', isUser:false,
  isErrorMessage:false, isRegenerating:false, visible:true, markdownBlocks:['同文'],
  onMouseEnter: vi.fn(), onMouseLeave: vi.fn() };
it('only offers real message actions', () => {
  render(<MessageActions {...props} />);
  for (const title of ['朗读','有帮助','没有帮助']) expect(screen.queryByTitle(title)).toBeNull();
});
it('does not share empty text', () => {
  render(<MessageActions {...props} content="" />);
  expect(screen.queryByTitle('分享')).toBeNull();
  expect(screen.queryByTitle('复制')).toBeNull();
});
it('does not transfer a clipboard acknowledgement to another identical message', async () => {
  const success = Promise.withResolvers<void>();
  Object.defineProperty(navigator, 'clipboard', {configurable:true, value:{writeText: vi.fn(() => success.promise)}});
  const view = render(<MessageActions {...props} />);
  fireEvent.click(screen.getByTitle('复制'));
  view.rerender(<MessageActions {...props} messageId="other" />);
  success.resolve();
  await new Promise(resolve => setTimeout(resolve,10));
  expect(screen.queryByTitle('已复制')).toBeNull();
});
