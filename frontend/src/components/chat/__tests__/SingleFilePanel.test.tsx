import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import SingleFilePanel from '../SingleFilePanel';

const state = vi.hoisted(() => ({
  connected: true, request: vi.fn(), created: vi.fn(), broadcast: vi.fn(),
  subscribe: vi.fn(), hide: vi.fn() as (event: { conversationId: string }) => void,
}));
vi.mock('../../../contexts/WebSocketContext', () => ({
  useWebSocketContext: () => ({ isConnected: state.connected, subscribeTaskWithMapping: state.subscribe }),
}));
vi.mock('../../../services/sendReceipts', () => ({
  sendOwner: () => ({ userId: 'me', orgId: null }), sameOwner: () => true,
}));
vi.mock('../../../services/conversation', () => ({
  createConversation: async () => ({ id: 'fresh', title: '单文件分析' }),
}));
vi.mock('../../../services/api', () => ({ request: state.request }));
vi.mock('../../../utils/tabSync', () => ({
  tabSync: { broadcast: state.broadcast, on: (_: string, cb: typeof state.hide) => { state.hide = cb; return vi.fn(); } },
}));

const panel = (id: string | null = 'fresh') =>
  <SingleFilePanel conversationId={id} finished onCreated={state.created}>普通输入</SingleFilePanel>;
const click = (name: string) => fireEvent.click(screen.getByText(name));
const available = { status: 'available', text: '仅本人可见' };
beforeEach(() => {
  state.connected = true;
  state.request.mockReset().mockResolvedValue({ enabled: true, restricted: true });
});
afterEach(() => { vi.clearAllMocks(); vi.useRealTimers(); });

it('keeps ordinary chat on disabled entry and matching ordinary text', async () => {
  state.request.mockResolvedValue({ enabled: false, restricted: false });
  const view = render(panel(null));
  await act(async () => {});
  expect(screen.queryByText('单文件分析')).toBeNull();
  view.rerender(panel());
  await act(async () => {});
  expect(screen.getByText('普通输入')).toBeTruthy();
  expect(screen.queryByText('查看结果')).toBeNull();
});

it.each(['folder/data.tsv', ' folder/data.tsv'])('submits the exact path %s once and never retries unknown sends', async (selectedPath) => {
  render(panel(null));
  await screen.findByRole('button', { name: '单文件分析' });
  const path = screen.getByLabelText('工作区相对路径');
  fireEvent.change(path, { target: { value: '../data.csv' } });
  fireEvent.change(screen.getByLabelText('分析问题'), { target: { value: '统计' } });
  click('授权并分析');
  expect(state.request).toHaveBeenCalledTimes(1);
  fireEvent.change(path, { target: { value: selectedPath } });
  state.request.mockResolvedValueOnce({ single_file_ref: 'fref1_123' }).mockRejectedValueOnce(new Error());
  await act(async () => { click('授权并分析'); });
  expect(state.request).toHaveBeenCalledTimes(3);
  expect(state.request.mock.calls[1][0].data).toEqual({ path: selectedPath });
  const req = state.request.mock.calls[2][0];
  expect(req.url).toBe('/conversations/fresh/messages/single-file/v1/generate');
  expect(req.data).toEqual({
    operation: 'send', generation_type: 'chat', single_file_ref: 'fref1_123',
    content: [{ type: 'text', text: '统计' }], client_task_id: expect.any(String),
    client_request_id: req.headers['Idempotency-Key'], assistant_message_id: expect.any(String),
  });
  expect(state.created).toHaveBeenCalledWith('fresh', '单文件分析');
});

it('does not read before a click and drops stale results across tabs, disconnection and navigation', async () => {
  const view = render(panel());
  await screen.findByText('查看结果');
  expect(state.request).toHaveBeenCalledTimes(1);
  expect(screen.queryByText('普通输入')).toBeNull();
  state.request.mockResolvedValue(available);
  click('查看结果');
  await screen.findByText(available.text);
  act(() => state.hide({ conversationId: 'fresh' }));
  expect(screen.queryByText(available.text)).toBeNull();
  click('查看结果');
  await screen.findByText(available.text);
  state.connected = false;
  view.rerender(panel());
  expect(screen.queryByText(available.text)).toBeNull();
  state.connected = true;
  view.rerender(panel());
  click('查看结果');
  view.rerender(panel('other'));
  await act(async () => {});
  expect(screen.queryByText(available.text)).toBeNull();
});

it('hides on failed revalidation and never confirms an unavailable revoke', async () => {
  render(panel());
  await screen.findByText('查看结果');
  vi.useFakeTimers();
  state.request.mockResolvedValueOnce(available).mockRejectedValueOnce(new Error());
  await act(async () => { click('查看结果'); });
  expect(screen.getByText(available.text)).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.queryByText(available.text)).toBeNull();
  state.request.mockResolvedValue({ status: 'unavailable' });
  await act(async () => { click('撤回授权'); });
  expect(screen.getByText(/未能确认撤回/)).toBeTruthy();
  expect(state.broadcast).toHaveBeenCalledWith('single_file_hidden', { conversationId: 'fresh' });
});
