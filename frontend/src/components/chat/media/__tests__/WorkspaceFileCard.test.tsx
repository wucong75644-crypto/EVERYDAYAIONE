import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, it, expect, vi } from 'vitest';
import FileCardList from '../FileCard';
import api from '../../../../services/api';
import { useAuthStore } from '../../../../stores/useAuthStore';
import { downloadFile } from '../../../../utils/downloadFile';

vi.mock('../../../../utils/downloadFile', () => ({ downloadFile: vi.fn() }));
const initial = useAuthStore.getState();
const original = api.defaults.adapter;
const adapter = vi.fn();
const file = { type: 'file' as const, name: 'a.txt', url: 'https://cdn.example/workspace/org/home/alice/a.txt',
  workspace_path: 'a.txt', mime_type: 'text/plain' };
const revoke = vi.fn();
beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('preview text')));
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = () => 'blob:owned';
    static revokeObjectURL = revoke;
  });
  useAuthStore.setState({ isAuthenticated: true, currentOrgId: 'home', user: { id: 'alice' } as never });
  localStorage.setItem('user', JSON.stringify({id:'alice'}));
  localStorage.setItem('current_org_id','home');
  api.defaults.adapter = adapter;
  adapter.mockImplementation(async config => ({ config, data: new Blob(['preview text']) }));
});
afterEach(() => {
  cleanup();
  api.defaults.adapter = original;
  useAuthStore.setState(initial);
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.resetAllMocks();
});

it.each([403,404])('does not try another path or the CDN on %s', async status => {
  adapter.mockImplementationOnce(async config => { throw { config, response: {status} }; });
  render(<FileCardList files={[file]} />);
  fireEvent.click(screen.getByText('预览'));
  expect(await screen.findByText(/文件不可用/)).toBeVisible();
  expect(adapter).toHaveBeenCalledOnce();
  expect(adapter.mock.calls[0][0]).toMatchObject({ url: '/files/workspace/preview', params: {url: file.url},
    expectedOwner: {userId:'alice', orgId:'home'}, responseType: 'blob' });
  expect(fetch).not.toHaveBeenCalled();
  expect(downloadFile).not.toHaveBeenCalled();
});

it.each(['close','organization','download','unmount'])('revokes the preview on %s', async action => {
  const view = render(<FileCardList files={[{...file,url:''}]} />);
  expect(screen.getByText(/原版本未核实/)).toBeVisible();
  fireEvent.click(screen.getByText('预览'));
  expect(await screen.findByText('preview text')).toBeVisible();
  expect(fetch).toHaveBeenCalledWith('blob:owned');
  expect(adapter.mock.calls[0][0].params).toEqual({path:'a.txt'});
  if (action === 'organization') act(() => useAuthStore.setState({currentOrgId:'other'}));
  if (action === 'close') fireEvent.click(screen.getByLabelText('关闭'));
  if (action === 'unmount') view.unmount();
  if (action === 'download') {
    adapter.mockImplementationOnce(async config => { throw { config, response: {status:403} }; });
    fireEvent.click(screen.getByLabelText('下载'));
    expect(await screen.findByText(/文件不可用/)).toBeVisible();
    expect(adapter).toHaveBeenCalledTimes(2);
    expect(downloadFile).not.toHaveBeenCalled();
  }
  expect(revoke).toHaveBeenCalledWith('blob:owned');
  expect(screen.queryByText('preview text')).toBeNull();
});

it('does not download a response after another tab switches accounts', async () => {
  adapter.mockImplementationOnce(async config => {
    localStorage.setItem('user', JSON.stringify({id:'bob'}));
    return {config, data:new Blob(['secret'])};
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  render(<FileCardList files={[file]} />);
  fireEvent.click(screen.getByTitle('下载'));
  expect(await screen.findByText(/文件不可用/)).toBeVisible();
  expect(click).not.toHaveBeenCalled();
});

it.each([true,false])('passes one original Office reference to render (workspace URL %s)', async byUrl => {
  const url = byUrl ? file.url.replace('.txt','.pptx') : 'https://external.example/other/a.pptx';
  render(<FileCardList files={[{...file, name:'a.pptx',url,workspace_path:'other.pptx'}]} />);
  adapter.mockImplementationOnce(async config => { throw { config, response:{status:403} }; });
  fireEvent.click(screen.getByText('预览'));
  expect(await screen.findByText(/文件不可用/)).toBeVisible();
  expect(adapter).toHaveBeenCalledOnce();
  expect(adapter.mock.calls[0][0]).toMatchObject({url:'/files/workspace/preview/render',
    expectedOwner:{userId:'alice',orgId:'home'},
    data:JSON.stringify(byUrl ? { url } : { workspace_path:'other.pptx' })});
});

it('keeps ordinary attachment downloads independent', async () => {
  const url = 'https://cdn.example/files/workspace/a.txt';
  render(<FileCardList files={[{...file,url,workspace_path:undefined}]} />);
  fireEvent.click(screen.getByTitle('下载'));
  await waitFor(() => expect(downloadFile).toHaveBeenCalledWith(url,file.name));
  expect(adapter).not.toHaveBeenCalled();
});
