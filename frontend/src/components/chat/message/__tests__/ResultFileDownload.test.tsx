import { afterEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { StrictMode } from 'react';
import ToolStepCard from '../ToolStepCard';
import { request } from '../../../../services/api';

const owner = { userId: 'user', orgId: 'org' };
vi.mock('../../../../services/api', () => ({ request: vi.fn() }));
vi.mock('../../../../services/sendReceipts', () => ({ sendOwner: () => owner, sameOwner: () => true }));

const file = { ref: 'receipt_561', name: '核验-1.txt', expires_at: Date.now() / 1000 + 500 };
const facts = { business_status: 'success', coverage: 'complete', dispatch: 'started' } as const;
const props = { conversationId: 'conv', toolCallId: 'call', toolName: 'example',
  status: 'completed' as const, businessFacts: facts, resultFiles: [file] };
afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); vi.unstubAllGlobals(); });

it('fetches each time under the current account and original receipt, with no reusable URL', async () => {
  const revokeObjectURL = vi.fn();
  const createObjectURL = vi.fn(() => 'blob:local-only');
  vi.stubGlobal('URL', { createObjectURL, revokeObjectURL });
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  vi.mocked(request).mockResolvedValueOnce(new Blob(['hello'], { type: 'text/plain;charset=utf-8' }))
    .mockRejectedValueOnce(new Error('revoked'));
  render(<StrictMode><ToolStepCard {...props} /></StrictMode>);
  fireEvent.click(screen.getByText('下载结果文件'));
  await waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect(request).toHaveBeenCalledWith(expect.objectContaining({
    url: '/files/result/receipt_561', expectedOwner: owner, params: { conversation_id: 'conv', call_id: 'call' },
  }));
  expect(revokeObjectURL).toHaveBeenCalledWith('blob:local-only');
  fireEvent.click(screen.getByText('下载结果文件'));
  expect(await screen.findByRole('alert')).toBeVisible();
  expect(request).toHaveBeenCalledTimes(2);
  expect(createObjectURL).toHaveBeenCalledOnce();
});

it('rejects forged paths, unsafe names, expired files, restricted and accepted-only steps', () => {
  const v = render(<ToolStepCard {...props} resultFiles={[{ ...file, expires_at: 1 }]} />);
  expect(screen.getByText('结果文件已过期')).toBeVisible();
  for (const invalid of [{ ref: 'https://example.invalid' }, { name: '../data.txt' }, { name: 'bad.exe' }]) {
    v.rerender(<ToolStepCard {...props} resultFiles={[{ ...file, ...invalid }]} />);
    expect(screen.queryByText('下载结果文件')).toBeNull();
  }
  v.rerender(<ToolStepCard {...props} businessFacts={{ ...facts, restricted: true }} />);
  expect(screen.queryByText('下载结果文件')).toBeNull();
  v.rerender(<ToolStepCard {...props} businessFacts={{ ...facts, submission_state: 'accepted' }} />);
  expect(screen.getByText('已受理')).toBeVisible();
  expect(screen.queryByText('下载结果文件')).toBeNull();
  v.rerender(<ToolStepCard {...props} status="cancelled" businessFacts={{ ...facts, submission_state: 'acceptance_unknown' }} />);
  expect(screen.getByText('已停止等待，结果待核实')).toBeVisible();
  expect(request).not.toHaveBeenCalled();
});

it('shows a partial receipt without success styling or download and removes it on restriction', () => {
  const partial = { ...facts, coverage: 'partial' as const };
  const view = render(<ToolStepCard {...props} businessFacts={partial} />);
  expect(screen.getByText('部分完成')).toBeVisible();
  expect(view.container.querySelector('.text-green-600')).toBeNull();
  expect(screen.queryByText(/已完成|下载结果文件/)).toBeNull();
  view.rerender(<ToolStepCard {...props} businessFacts={{ ...partial, restricted: true }} />);
  expect(screen.getByText('无权查看')).toBeVisible();
  expect(screen.queryByText(/部分完成|已完成|下载结果文件/)).toBeNull();
  expect(request).not.toHaveBeenCalled();
});
