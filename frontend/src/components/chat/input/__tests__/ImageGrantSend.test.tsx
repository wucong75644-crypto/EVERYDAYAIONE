import { imageGrantSource } from "../imageGrantSource";
import type { Message } from "../../../../types/message";
import { fireEvent, render, screen } from '@testing-library/react';
import { it, expect, vi } from 'vitest';
import ImageGrantSend from '../ImageGrantSend';
import { validImageGrant } from '../imageGrant';

it('sends only specified numbers once and forgets the grant', () => {
  const send = vi.fn(async () => {});
  render(<ImageGrantSend onSend={send}/>);
  fireEvent.click(screen.getByText('本条授权生图'));
  const button = screen.getByText('授权生图并发送');
  expect(button).toBeDisabled();
  fireEvent.change(screen.getByLabelText('总积分上限'), {target:{value:'40'}});
  fireEvent.change(screen.getByLabelText('指定稿号，每稿一张'), {target:{value:'2，2'}});
  expect(button).toBeDisabled();
  fireEvent.change(screen.getByLabelText('指定稿号，每稿一张'), {target:{value:'2、4'}});
  fireEvent.click(button);
  expect(send).toHaveBeenCalledExactlyOnceWith({items:[2,4], max_images:2, max_credits:40});
  fireEvent.click(screen.getByText('本条授权生图'));
  expect(screen.getByText('授权生图并发送')).toBeDisabled();
});
it('requires explicit delegation and a finite budget', () => {
  const send = vi.fn(async () => {});
  render(<ImageGrantSend onSend={send}/>);
  fireEvent.click(screen.getByText('本条授权生图'));
  fireEvent.click(screen.getByRole('checkbox'));
  fireEvent.change(screen.getByLabelText('最多生成张数'), {target:{value:'6'}});
  fireEvent.change(screen.getByLabelText('总积分上限'), {target:{value:'301'}});
  expect(screen.getByText('授权生图并发送')).toBeDisabled();
  fireEvent.change(screen.getByLabelText('总积分上限'), {target:{value:'120'}});
  fireEvent.click(screen.getByText('授权生图并发送'));
  expect(send).toHaveBeenCalledExactlyOnceWith({items:[], max_images:6, max_credits:120});
});
it.each([[0,1],[16,1],[1,0],[1,301],[1,1.1]])('rejects bad limits %i %i', (max_images,max_credits) => {
  expect(validImageGrant({items:[],max_images,max_credits})).toBe(false);
});

it('keeps only delegated limits in this conversation and requires a new click', async () => {
  const send = vi.fn(async () => {});
  const make = (scope:string, draftId:string) => <ImageGrantSend key={scope} draftId={draftId} onSend={send}/>;
  const {rerender} = render(make('a','first'));
  fireEvent.click(screen.getByText('本条授权生图'));
  fireEvent.click(screen.getByRole('checkbox'));
  fireEvent.change(screen.getByLabelText('最多生成张数'), {target:{value:'5'}});
  fireEvent.change(screen.getByLabelText('总积分上限'), {target:{value:'75'}});
  fireEvent.click(screen.getByText('授权生图并发送'));
  expect(screen.queryByText(/委托选稿并授权发送/)).toBeNull();
  rerender(make('a','second'));
  expect(send).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByText(/委托选稿并授权发送.*5 张.*75 积分/));
  expect(send).toHaveBeenLastCalledWith({items:[], max_images:5, max_credits:75});
  expect(send).toHaveBeenCalledTimes(2);
  rerender(make('a','third'));
  fireEvent.click(screen.getByText('清除限额'));
  expect(screen.queryByText(/委托选稿并授权发送/)).toBeNull();
  rerender(make('b','fourth'));
  expect(screen.queryByText(/委托选稿并授权发送/)).toBeNull();
});

it('hides the grant editor without a pending draft', () => {
  render(<ImageGrantSend enabled={false} onSend={vi.fn()}/>);
  expect(screen.queryByText('本条授权生图')).toBeNull();
});
it('uses display ordering, ignores internal and user rows, and never authorizes optimistic or unfinished text', () => {
  const row: Message = {id:crypto.randomUUID(), conversation_id:'c', role:'assistant', status:'completed',
    created_at:'2026-01-01',content:[{type:'text',text:'提示词',content_artifact_id:'art',image_confirmation_pending:true}]};
  const next: Message = {...row,id:crypto.randomUUID(),created_at:'2026-01-02'};
  expect(imageGrantSource('c',[row,{...next,content:[{type:'text',text:'普通回答'}]}])).toBeNull();
  expect(imageGrantSource('c',[row,{...next,content:[{type:'text',text:'普通稿',content_artifact_id:'b'}]}])).toBeNull();
  expect(imageGrantSource('c',[{...row,content:[...row.content,...row.content]}])).toBeNull();
  expect(imageGrantSource('c',[next,row])).toBe(next.id);
  expect(imageGrantSource('c',[row,{...next,message_kind:'tool_internal'},{...next,role:'user'}])).toBe(row.id);
  expect(imageGrantSource('c',[row],[next])).toBeNull();
  expect(imageGrantSource('c',[row,{...next,id:'temp-1'}])).toBeNull();
  expect(imageGrantSource('c',[row,{...next,status:'streaming'}])).toBeNull();
  expect(imageGrantSource('c',[row,{...next,status:'streaming',content:[]}])).toBe(row.id);
  expect(imageGrantSource('c',[row,{...next,content:[{type:'text',text:'稿',content_incomplete:true}]}])).toBeNull();
  expect(imageGrantSource('other',[row])).toBeNull();
});
