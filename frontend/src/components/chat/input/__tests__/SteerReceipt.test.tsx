import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { useSteerCommand } from '../useSteerCommand';
import { useMessageStore } from '../../../../stores/useMessageStore';
import { lookupSteer } from '../../../../services/steerReceipts';
import { sendOwner } from '../../../../services/sendReceipts';
import { request } from '../../../../services/api';
import { SteerReceipts } from '../../message/SteerReceipts';

vi.mock('../../../../contexts/WebSocketContext', () => ({useWebSocketContext: () => ({isConnected:true})}));
vi.mock('../../../../services/api', async original => ({
  ...await original<typeof import('../../../../services/api')>(), request:vi.fn(),
}));
const api = vi.mocked(request);
const row = {event_id:'event', request_id:'one', task_id:'first', conversation_id:'a',
  message:'金额含税', status:'enqueued', can_withdraw:true};
type Sent = {requestId:string; taskId:string; onUnsent:() => void};
let listener: EventListener;
function wire(accept: (e: Sent) => void) {
  const store = useMessageStore.getState();
  vi.spyOn(useMessageStore, 'getState').mockReturnValue({...store,
    getMessage: vi.fn((id:string) => ({task_id:id,conversation_id:'a'})) as typeof store.getMessage,
  });
  listener = e => accept((e as CustomEvent).detail);
  window.addEventListener('chat:user-steer', listener);
}
afterEach(() => {
  if (listener) window.removeEventListener('chat:user-steer', listener);
  vi.useRealTimers(); vi.restoreAllMocks(); api.mockReset();
});
it('does not mistake two accepted equal inputs for one command', async () => {
  const sent: string[] = [];
  wire(c => {
    sent.push(c.requestId);
    window.dispatchEvent(new CustomEvent('chat:steer-result', {detail:{task_id:c.taskId,
      conversation_id:'a',payload:{request_id:c.requestId,outcome:'enqueued'}}}));
  });
  const {result} = renderHook(() => useSteerCommand('a','first'));
  expect(await result.current.sendSteer(row.message)).toBe(true);
  expect(await result.current.sendSteer(row.message)).toBe(true);
  expect(new Set(sent).size).toBe(2);
});
it('checks the original request without dispatching or claiming a different task receipt after timeout', async () => {
  vi.useFakeTimers();
  const sent: Sent[] = [];
  wire(c => sent.push(c));
  const {result} = renderHook(() => useSteerCommand('a','first'));
  const first = result.current.sendSteer(row.message);
  expect(result.current.sendSteer(row.message)).toBeNull();
  await vi.advanceTimersByTimeAsync(8001);
  expect(await first).toBe('unknown');
  const actual = {...row,request_id:sent[0].requestId};
  api.mockResolvedValueOnce({items:[{...actual,task_id:'other'}]}).mockResolvedValueOnce({items:[actual]});
  expect(await result.current.sendSteer(row.message)).toBe('unknown');
  expect(await result.current.sendSteer(row.message)).toBe(true);
  expect(sent).toHaveLength(1);
  expect(api.mock.calls.every(([config]) => config.method === 'GET')).toBe(true);
});
it('does not move an unsent draft to the previous task after a switch', async () => {
  const calls:string[] = [];
  wire(c => { calls.push(c.taskId); c.onUnsent(); });
  const {result,rerender}=renderHook((id:string) => useSteerCommand('a',id),{initialProps:'first'});
  await result.current.sendSteer(row.message);
  rerender('new');
  expect(await result.current.sendSteer(row.message)).toBe('changed');
  expect(calls).toEqual(['first']);
});
it('rechecks the event after a withdrawal races capture and never claims success from the click', async () => {
  api.mockResolvedValueOnce({items:[row]}).mockResolvedValueOnce({...row,status:'delivered'})
     .mockResolvedValue({items:[{...row,status:'delivered',can_withdraw:false}]});
  render(<SteerReceipts conversationId="a" running />);
  fireEvent.click(await screen.findByRole('button',{name:'撤回'}));
  await screen.findByText(/追加 · 已送达/);
  expect(screen.getByRole('alert')).toHaveTextContent('未确认撤回');
  expect(screen.queryByText(/已撤回/)).toBeNull();
  expect(api.mock.calls[1][0].data).toEqual({conversation_id:'a',task_id:'first',event_id:'event',request_id:'one'});
});
it('ignores a late projection after another refresh, with no timer-driven processing inference', async () => {
  let done!: (value:unknown) => void;
  api.mockImplementationOnce(() => new Promise(resolve => {done=resolve;}))
    .mockResolvedValue({items:[{...row,status:'unprocessed',can_withdraw:false}]});
  render(<SteerReceipts conversationId="a" running={false} />);
  window.dispatchEvent(new Event('online'));
  await screen.findByText(/未处理/);
  await act(async () => done({items:[row]}));
  await waitFor(() => expect(screen.queryByRole('button',{name:'撤回'})).toBeNull());
});

it('keeps an unprocessed draft after checking a timeout and requires a fresh action for a new ID', async () => {
  vi.useFakeTimers();
  const sent: Sent[] = [];
  wire(c => sent.push(c));
  const {result} = renderHook(() => useSteerCommand('a','first'));
  const attachments = [{kind:'file' as const,workspace_path:'资料/说明.pdf'}];
  const first = result.current.sendSteer(row.message,attachments);
  await vi.advanceTimersByTimeAsync(8001);
  expect(await first).toBe('unknown');
  api.mockResolvedValueOnce({items:[{...row,request_id:sent[0].requestId,status:'unprocessed'}]});
  expect(await result.current.sendSteer(row.message,attachments)).toBe('unprocessed');
  expect(sent).toHaveLength(1);
  const next = result.current.sendSteer(row.message,attachments);
  expect(sent[1].requestId).not.toBe(sent[0].requestId);
  sent[1].onUnsent();
  expect(await next).toBe(false);
});

it('checks request identity and original content before accepting a delayed control receipt', async () => {
  const command = {conversationId:'a',taskId:'first',requestId:'one',message:'暂停'};
  const control = {...row,status:'control_accepted',message:'',message_sha256:'8d12fc0d4eb26021d93db693a076e474b8fc6e01f8808666744816c8ba72b746'};
  api.mockResolvedValue({items:[control]});
  expect(await lookupSteer(command,sendOwner())).toBe('control_accepted');
  expect(await lookupSteer({...command,message:'继续'},sendOwner())).toBeUndefined();
  expect(await lookupSteer({...command,attachments:[{}]},sendOwner())).toBeUndefined();
  api.mockResolvedValue({items:[{...control,status:'unknown_future_stage'}]});
  expect(await lookupSteer(command,sendOwner())).toBeUndefined();
});
