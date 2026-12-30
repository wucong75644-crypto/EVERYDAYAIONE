import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import api from '../../../services/api';
import { useAuthStore } from '../../../stores/useAuthStore';
import type { Catalog, Installation } from '../../../services/managedMcp';
import ManagedMcpSection from '../ManagedMcpSection';

const auth = useAuthStore.getState();
const original = api.defaults.adapter;
const adapter = vi.fn();
const row: Installation = {
  profile_id:'alpha', profile_version:'a'.repeat(64), profile_current:true, instance_id:'one', revision:3,
  credential_version:1, credential_configured:true, credential_mine:true, enabled:false,
  health:'connected', removed:false, approved:[], snapshot_digest:'d'.repeat(64),
  tools:[{ name:'stable', remote_name:'lookup', digest:'b'.repeat(64), description:'<img src=unsafe>',
    input_schema:{type:'object'}, output_schema:null, annotations:{}, examples:[] }],
};
let catalog: Catalog;
const writes = () => adapter.mock.calls.map(([config]) => config).filter(c => c.method === 'post');
const body = () => JSON.parse(writes()[0].data);
const click = (label: string) => fireEvent.click(screen.getByRole('button', { name:label }));
const mount = async () => {
  const view = render(<ManagedMcpSection orgId="home" />);
  await screen.findByRole('article', {name:'alpha'});
  return view;
};
beforeEach(() => {
  localStorage.setItem('user', JSON.stringify({id:'alice'}));
  localStorage.setItem('current_org_id', 'home');
  useAuthStore.setState({ user:{ id:'alice' } as never, isAuthenticated:true, currentOrgId:'home' });
  catalog = { available:true, profiles:[{profile_id:'alpha', label:'演示', profile_version:row.profile_version}], instances:[row] };
  api.defaults.adapter = adapter;
  adapter.mockImplementation(async config => ({config,status:200,data:{ success:true, data:structuredClone(catalog) }}));
});
afterEach(() => {
  cleanup();
  useAuthStore.setState(auth);
  api.defaults.adapter = original;
  localStorage.clear();
  sessionStorage.clear();
  vi.resetAllMocks();
});

it('sends only selected digests against the full snapshot and keeps two services separate', async () => {
  catalog.instances.push({...row, profile_id:'beta', instance_id:'two', credential_mine:false});
  await mount();
  expect(screen.getByRole('button',{name:'启用'})).toBeDisabled();
  expect(screen.getByText(/<img src=unsafe>/)).toBeInTheDocument();
  expect(document.querySelector('img')).toBeNull();
  expect(within(screen.getByRole('article',{name:'beta'})).queryByRole('checkbox')).toBeNull();
  fireEvent.click(screen.getByRole('checkbox'));
  adapter.mockImplementationOnce(async config => {
    catalog.instances[0] = { ...row, approved:[row.tools[0].digest], revision:4 };
    return {config,status:200,data:{success:true,data:{ ...JSON.parse(config.data),revision:4,pending:false }}};
  });
  click('保存批准范围');
  await waitFor(() => expect(screen.getByRole('button',{name:'启用'})).toBeEnabled());
  expect(body()).toEqual({ action:'approve', request_id:expect.any(String), instance_id:'one',
    expected_revision:3, snapshot_digest:row.snapshot_digest, digests:[row.tools[0].digest] });
  expect(writes()).toHaveLength(1);
});

it('clears a submitted secret and only looks up the same request after timeout and remount', async () => {
  const view = await mount();
  const field = screen.getByLabelText('新凭证');
  fireEvent.change(field,{target:{value:'synthetic-secret'}});
  adapter.mockRejectedValueOnce(new Error('synthetic-secret')).mockImplementationOnce(async config =>
    ({config,status:200,data:{success:true,data:{}}}));
  click('轮换凭证');
  expect(field).toHaveValue('');
  await screen.findByText(/结果待核实/);
  expect(adapter.mock.calls[2][0].url).toBe('/org/home/mcp-connectors/receipts/'+body().request_id);
  expect(document.body.textContent + JSON.stringify(sessionStorage)).not.toContain('synthetic-secret');
  view.unmount();
  await mount();
  adapter.mockImplementationOnce(async config => ({config,status:200,data:{success:true,data:{
    request_id:body().request_id, instance_id:'one', revision:4, action:'rotate', pending:true,
  }}}));
  click('核对原请求');
  await screen.findByText(/结果待核实/);
  expect(writes()).toHaveLength(1);
});

it.each([401,403])('discards data on %s without credential replay', async status => {
  await mount();
  adapter.mockImplementationOnce(async config => ({config,status,data:{}}));
  click('测试连接');
  await screen.findByText(/权限已失效/);
  expect(screen.queryByText(/lookup/)).toBeNull();
  expect(writes()).toHaveLength(1);
});

it('requires fresh selection on conflict even if the same definitions remain', async () => {
  await mount();
  fireEvent.click(screen.getByRole('checkbox'));
  adapter.mockImplementationOnce(async config => ({config,status:409,data:{}}));
  click('保存批准范围');
  await screen.findByText(/配置已变化/);
  await waitFor(() => expect(screen.getByRole('checkbox')).not.toBeChecked());
  expect(writes()).toHaveLength(1);
});

it('allows stopping checks while the service is unavailable', async () => {
  catalog = {...catalog, available:false, instances:[{...row,health:'checking', profile_current:false}]};
  await mount();
  click('停止检查并停用');
  click('确认停用');
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(body()).toMatchObject({action:'disable',instance_id:'one',expected_revision:3});
  expect(screen.getByRole('button',{name:'卸载'})).toBeEnabled();
});

it('clears tool material after an account switch', async () => {
  await mount();
  act(() => useAuthStore.setState({currentOrgId:'other'}));
  expect(screen.queryByText(/lookup/)).toBeNull();
  expect(writes()).toHaveLength(0);
});

it('can stop a pending local inspection using only its own reservation', async () => {
  await mount();
  const probe = Promise.withResolvers<never>();
  adapter.mockImplementationOnce(() => probe.promise);
  click('测试连接');
  await waitFor(() => expect(writes()).toHaveLength(1));
  adapter.mockImplementationOnce(async config => ({config,status:200,data:{success:true,data:{
    request_id:body().request_id,instance_id:'one',action:'probe',pending:true,revision:4,
  }}}));
  click('停止检查并停用');
  click('确认停用');
  await waitFor(() => expect(writes()).toHaveLength(2));
  expect(JSON.parse(writes()[1].data)).toMatchObject({action:'disable',instance_id:'one',expected_revision:4});
  await act(async () => { probe.reject(new Error('late')); });
  expect(writes()).toHaveLength(2);
});

it('shows differences after refresh without carrying forward approval of changed definitions', async () => {
  await mount();
  catalog.instances[0] = {...row, revision:4, snapshot_digest:'f'.repeat(64),
    tools:[{...row.tools[0],digest:'e'.repeat(64),description:'updated'}]};
  click('刷新列表');
  await screen.findByText(/已变更/);
  expect(screen.getByRole('checkbox')).not.toBeChecked();
  expect(screen.getByRole('button',{name:'启用'})).toBeDisabled();
});

it('reinstalls using only the current profile, never an old instance', async () => {
  catalog.instances[0] = {...row, removed:true, enabled:false};
  catalog.profiles = [{profile_id:'alpha',label:'演示服务',profile_version:row.profile_version}];
  render(<ManagedMcpSection orgId="home" />);
  fireEvent.click(await screen.findByRole('button',{name:'安装'}));
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(body()).toEqual({ action:'install', expected_revision:0, profile_id:'alpha',
    profile_version:row.profile_version, request_id:expect.any(String) });
  expect(screen.queryByRole('checkbox')).toBeNull();
});

function offline() {
  adapter.mockImplementation(async config => {
    if (config.method === 'post') throw new Error('offline');
    return {config,status:200,data:{success:true,data:config.url.includes('/receipts/') ? {} : structuredClone(catalog)}};
  });
}

it('requires a fresh explicit empty lookup and preserves the original installation number', async () => {
  offline();
  catalog.instances = [];
  const first = render(<ManagedMcpSection orgId="home"/>);
  fireEvent.click(await screen.findByText('安装'));
  await screen.findByText(/结果待核实/);
  first.unmount();
  render(<ManagedMcpSection orgId="home"/>);
  await screen.findByText('安装');
  expect(screen.queryByText(/同号重试/)).toBeNull();
  click('核对原请求');
  const retry = await screen.findByText('同号重试安装');
  expect(writes()).toHaveLength(1);
  fireEvent.click(retry);
  await waitFor(() => expect(writes()).toHaveLength(2));
  expect(JSON.parse(writes()[1].data)).toEqual(body());
});

it('unblocks the newer revision while retaining the old request number for lookup', async () => {
  offline();
  await mount();
  click('测试连接');
  await screen.findByText(/结果待核实/);
  catalog.instances[0] = {...row, revision:4};
  click('核对原请求');
  await screen.findByText(/原操作已不能/);
  expect(screen.getByText('核对原请求')).toBeEnabled();
  expect(screen.getByText('测试连接')).toBeEnabled();
  expect(screen.queryByText(/同号重试/)).toBeNull();
});

it('requires credential re-entry and never stores a secret or derivative', async () => {
  offline();
  await mount();
  fireEvent.change(screen.getByLabelText('新凭证'),{target:{value:'fake-value'}});
  click('轮换凭证');
  await screen.findByText(/结果待核实/);
  click('核对原请求');
  const input = await screen.findByLabelText('重新输入原凭证');
  expect(input).toHaveValue('');
  expect(JSON.parse(sessionStorage.getItem(sessionStorage.key(0)!)!)).toEqual([{
    request_id:body().request_id, revision:3, profile_id:'alpha', profile_version:row.profile_version,
    action:'rotate',instance_id:'one',
  }]);
  fireEvent.change(input,{target:{value:'fake-value'}});
  click('同号重试授权或轮换');
  await waitFor(() => expect(writes()).toHaveLength(2));
  expect(JSON.parse(writes()[1].data)).toEqual(body());
});

it('requires exact reselection of the original approval set', async () => {
  offline();
  await mount();
  fireEvent.click(screen.getByRole('checkbox'));
  click('保存批准范围');
  await screen.findByText(/结果待核实/);
  click('核对原请求');
  const retry = await screen.findByText('同号重试更新批准范围');
  expect(retry).toBeDisabled();
  fireEvent.click(screen.getByRole('checkbox',{name:/原选择/}));
  fireEvent.click(retry);
  await waitFor(() => expect(writes()).toHaveLength(2));
  expect(JSON.parse(writes()[1].data)).toEqual(body());
});

it('keeps the original approval order when two tools are reselected in reverse', async () => {
  offline();
  const second = {...row.tools[0], name:'second', remote_name:'list', digest:'e'.repeat(64)};
  catalog.instances[0] = {...row, tools:[row.tools[0], second]};
  await mount();
  const first = screen.getAllByRole('checkbox');
  fireEvent.click(first[1]);
  fireEvent.click(first[0]);
  click('保存批准范围');
  await screen.findByText(/结果待核实/);
  expect(body().digests).toEqual([second.digest, row.tools[0].digest]);
  click('核对原请求');
  const retry = await screen.findByText('同号重试更新批准范围');
  const choices = screen.getAllByRole('checkbox', {name:/原选择/});
  fireEvent.click(choices[0]);
  expect(retry).toBeDisabled();
  fireEvent.click(choices[1]);
  fireEvent.click(retry);
  await waitFor(() => expect(writes()).toHaveLength(2));
  expect(JSON.parse(writes()[1].data)).toEqual(body());
});
