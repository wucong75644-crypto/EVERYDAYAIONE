import { act, fireEvent, renderHook } from '@testing-library/react';
import { it, expect, beforeEach, vi } from 'vitest';
import { useInputTaskControls } from '../input/useInputTaskControls';
import { useMessageStore } from '../../../stores/useMessageStore';
import { pauseTaskByMessageId, type ControlResponse } from '../../../services/message';

vi.mock('../../../services/message', () => ({ pauseTaskByMessageId: vi.fn() }));

const options = { conversationId: 'conv', streamingMessageId: 'msg', isStreaming: true };
const request = vi.mocked(pauseTaskByMessageId);
const requested = { success: true, paused_count: 0, requested_count: 1, tasks: [{
  outcome: 'requested', task_id:'task', execution_attempt: 3, assistant_message_id: 'msg', conversation_id: 'conv',
}] };

beforeEach(() => {
  request.mockReset();
  useMessageStore.setState({
    messages: {conv:[{
      id:'msg', conversation_id:'conv', role:'assistant', task_id:'task', execution_attempt:3, status:'streaming',
      created_at:'2026-12-28', content:[{type:'text',text:'已生成的内容'}, {type:'tool_step',status:'running'}],
    } as never]},
    streamingMessages:new Map([['conv','msg']]), streamingThinking:new Map([['conv','思考中']]), isSending:true,
  });
  useMessageStore.getState().setAgentStepHint('conv', '搜索中');
});

it.each([
  [requested,'等待安全保存'],
  [{success:true, paused_count:0, requested_count:0, tasks:[]},'未确认暂停'],
  [{success:true, paused_count:1},'未确认暂停'],
  [{...requested,tasks:[{...requested.tasks[0],execution_attempt:2}]},'未确认暂停'],
  [{...requested,tasks:[{...requested.tasks[0],task_id:'other'}]},'未确认暂停'],
  [{...requested,tasks:[{...requested.tasks[0],outcome:'terminal'}]},'已经结束'],
  [null,'暂停结果未确认'],
] as const)('retains real stream until an authoritative snapshot arrives %j',async (response, notice)=>{
  if (response) request.mockResolvedValue(response as ControlResponse);
  else request.mockRejectedValue(new Error('offline'));
  const {result} = renderHook(()=>useInputTaskControls(options));
  await act(()=>result.current.handleStop());
  expect(request).toHaveBeenCalledExactlyOnceWith('msg');
  expect(result.current.pauseNotice).toContain(notice);
  const store = useMessageStore.getState();
  expect(store.getMessage('msg')).toMatchObject({status:'streaming',content:[{text:'已生成的内容'},{status:'running'}]});
  expect(store.getStreamingMessageId('conv')).toBe('msg');
  expect(store.isSending).toBe(true);
  expect(store.streamingThinking.get('conv')).toBe('思考中');
  expect(store.agentStepHint.get('conv')).toBe('搜索中');
});

it.each([{conversationId:null},{streamingMessageId:null},{isStreaming:false}])('no target %j',async missing=>{
  const {result}=renderHook(()=>useInputTaskControls({...options,...missing}));
  await act(()=>result.current.handlePause());
  expect(request).not.toHaveBeenCalled();
});

it('deduplicates escape and click and ignores a late response on another conversation',async()=>{
  let resolve!:(receipt:ControlResponse)=>void;
  request.mockReturnValue(new Promise(r=>{resolve=r;}));
  const {result,rerender}=renderHook(useInputTaskControls,{initialProps:options});
  fireEvent.keyDown(window,{key:'Escape',isComposing:true});
  expect(request).not.toHaveBeenCalled();
  fireEvent.keyDown(window,{key:'Escape'});
  act(()=>{void result.current.handlePause();});
  expect(request).toHaveBeenCalledTimes(1);
  rerender({...options,conversationId:'other',streamingMessageId:'m2'});
  await act(async()=>resolve(requested));
  expect(result.current.pauseNotice).toBe('');
});
