import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, afterEach, expect, vi, it } from 'vitest';
import api from '../../services/api';
import { useWebSocket } from '../useWebSocket';

vi.mock('../../stores/useAuthStore', () => ({
  useAuthStore: {
    subscribe: () => () => {},
    getState: () => ({ user: { id: 'alice' }, currentOrgId: 'home', isAuthenticated: true }),
  },
}));
const original = api.defaults.adapter;
const sockets: Socket[] = [];
const adapter = vi.fn();
class Socket {
  static OPEN = 1;
  readyState = 1;
  onopen = vi.fn();
  onmessage = vi.fn();
  send = vi.fn();
  close = vi.fn();
  constructor() { sockets.push(this); }
}
const token = (sub: string, ver = 0) => 'header.' + btoa(JSON.stringify({ sub, ver })) + '.sig';
const store = (key: string | null) => window.dispatchEvent(new StorageEvent('storage', { key }));
const frame = { type: 'tool_confirm_response' as const, payload: { approved: true } };
const incoming = {data: JSON.stringify({ type: 'tool_confirm_request', payload: {} })};
beforeEach(() => {
  localStorage.setItem('user', JSON.stringify({id: 'alice'}));
  localStorage.setItem('access_token', token('alice'));
  localStorage.setItem('current_org_id', 'home');
  vi.stubGlobal('WebSocket', Socket);
  adapter.mockImplementation(async config => ({ config, data: { ticket: 'local' } }));
  api.defaults.adapter = adapter;
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  api.defaults.adapter = original;
  adapter.mockReset();
  sockets.length = 0;
  localStorage.clear();
});

it.each(['user', 'current_org_id', 'access_token', null])('revokes old frames and subscriptions on storage change %s', async key => {
  const { result } = renderHook(useWebSocket);
  await waitFor(() => expect(sockets).toHaveLength(1));
  expect(adapter.mock.calls[0][0].expectedOwner).toEqual({userId:'alice', orgId:'home'});
  const receive = vi.fn();
  result.current.subscribe('tool_confirm_request', receive);
  const ws = sockets[0];
  act(() => { ws.onopen(); });
  if (key === null) localStorage.clear();
  else if (key === 'user') localStorage.setItem(key, JSON.stringify({id:'bob'}));
  else localStorage.setItem(key, key === 'access_token' ? token('bob') : 'other');
  // Even before the browser schedules the storage event.
  ws.onmessage(incoming);
  expect(result.current.send(frame)).toBe(false);
  result.current.subscribeTask('task');
  expect(ws.send).not.toHaveBeenCalled();
  act(() => { store(key); });
  expect(result.current.sessionValid).toBe(false);
  expect(result.current.isConnected).toBe(false);
  expect(ws.close).toHaveBeenCalledOnce();
  act(() => { window.dispatchEvent(new Event('online')); });
  expect(adapter).toHaveBeenCalledTimes(1);
  expect(receive).not.toHaveBeenCalled();
  localStorage.setItem('user', JSON.stringify({id:'alice'}));
  localStorage.setItem('access_token', token('alice',2));
  localStorage.setItem('current_org_id', 'home');
  act(() => { store('access_token'); });
  await waitFor(() => expect(sockets).toHaveLength(2));
  ws.onmessage(incoming);
  expect(receive).not.toHaveBeenCalled();
  sockets[1].onmessage(incoming);
  expect(receive).toHaveBeenCalledOnce();
});

it('discards a late ticket when the old owner has returned', async () => {
  let resume!: () => void;
  adapter.mockImplementationOnce(config => new Promise(resolve => {
    resume = () => resolve({config, data:{ticket:'stale'}});
  }));
  renderHook(useWebSocket);
  await waitFor(() => expect(resume).toBeDefined());
  localStorage.setItem('current_org_id','other');
  act(() => { store('current_org_id'); });
  localStorage.setItem('current_org_id','home');
  act(() => { store('current_org_id'); });
  await waitFor(() => expect(sockets).toHaveLength(1));
  await act(async () => resume());
  expect(sockets).toHaveLength(1);
});

it('retains the same socket and queue identity across same-subject renewal', async () => {
  const {result} = renderHook(useWebSocket);
  await waitFor(() => expect(sockets).toHaveLength(1));
  const epoch = result.current.sessionEpoch;
  localStorage.setItem('access_token', token('alice',1));
  act(() => { store('access_token'); });
  expect(result.current.send(frame)).toBe(true);
  expect(result.current.sessionEpoch).toBe(epoch);
  expect(sockets[0].close).not.toHaveBeenCalled();
  expect(adapter).toHaveBeenCalledOnce();
});
