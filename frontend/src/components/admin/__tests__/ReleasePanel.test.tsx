import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AdminPanel from '../AdminPanel';
import ReleasePanel from '../ReleasePanel';
import { request } from '../../../services/api';
import { uploadRelease, validVersion, type Release } from '../../../services/xiaolanReleases';

const { user } = vi.hoisted(() => ({ user: { role: 'super_admin', id: 'a' } }));
vi.mock('../../../services/api', () => ({ request: vi.fn() }));
vi.mock('../../../stores/useAuthStore', () => ({ useAuthStore: () => ({ user, currentOrg: {role: 'owner'} }) }));
vi.mock('../../settings/ReachConnections', () => ({ default: () => null }));
vi.mock('../SuperAdminPanel', () => ({ default: () => null }));
vi.mock('../OrgManagePanel', () => ({ default: () => null }));
vi.mock('../../integrations/KuaimaiIntegrationPanel', () => ({ default: () => null }));
vi.mock('../SkillAdminPanel', () => ({ default: () => null }));

const url = '/admin/xiaolan/releases';
const sha256 = 'b'.repeat(64);
const version = '0.2.1';
const name = 'EverydayAi-0.2.1-win32-x64.exe';
const item: Release = {
  version, name, bytes: 3, uploadedBytes: 3, sha256, status: 'approved', notes: '新说明',
  signable: true, createdBy: 'a', submittedBy: 'a', approvedBy: 'b', publishedAt: null,
};
const api = vi.mocked(request);
function load(status: Release['status'], signable = true, signerReady = true) {
  api.mockResolvedValue({ signerReady, versions: [{ ...item, status, signable }], audit: [], channel: 'withdrawn', expiresAt: null });
}
beforeEach(() => {
  user.role = 'super_admin';
  user.id = 'a';
  window.history.replaceState(null, '', '/admin?tab=releases');
  api.mockReset();
  load('approved');
});
afterEach(() => vi.restoreAllMocks());

describe('小蓝版本权限和发布流程', () => {
  it('hides the deep link from organization owners', async () => {
    user.role = 'user';
    render(<AdminPanel />);
    expect(screen.queryByText('小蓝发布中心')).not.toBeInTheDocument();
    expect(api).not.toHaveBeenCalled();
  });

  it('keeps a direct link pending until the named administrator is confirmed', async () => {
    let resolve!: (value: { allowed: boolean }) => void;
    api.mockReturnValueOnce(new Promise(done => { resolve = done; }));
    render(<AdminPanel />);
    expect(screen.getByText('正在确认管理权限…')).toBeInTheDocument();
    expect(screen.queryByText('小蓝发布中心')).not.toBeInTheDocument();
    expect(window.location.search).toBe('?tab=releases');
    expect(api).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ url: url + '/access' }));
    resolve({ allowed: true });
    expect(await screen.findByText('员工不会收到更新提示')).toBeInTheDocument();
    expect(api).toHaveBeenCalledTimes(2);
    expect(api).toHaveBeenNthCalledWith(2, expect.objectContaining({ url }));
  });

  it.each(['denied','error','invalid'])('hides releases and never fetches history if access is %s', async mode => {
    if (mode === 'error') api.mockRejectedValueOnce(Error('offline'));
    else api.mockResolvedValueOnce({ allowed: mode === 'denied' ? false : 'true' });
    render(<AdminPanel />);
    await waitFor(() => expect(screen.queryByText('正在确认管理权限…')).not.toBeInTheDocument());
    expect(screen.queryByText('小蓝发布中心')).not.toBeInTheDocument();
    expect(api).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ url: url + '/access' }));
  });

  it('does not carry permission across administrators', async () => {
    api.mockResolvedValueOnce({ allowed: true });
    const { rerender } = render(<AdminPanel />);
    expect(await screen.findByText('员工不会收到更新提示')).toBeInTheDocument();
    user.id = 'other';
    api.mockResolvedValueOnce({ allowed: false });
    rerender(<AdminPanel />);
    await waitFor(() => expect(screen.queryByText('正在确认管理权限…')).not.toBeInTheDocument());
    expect(screen.queryByText('小蓝发布中心')).not.toBeInTheDocument();
    expect(api).toHaveBeenCalledTimes(3);
  });

  it('allows navigating away while permission is loading', async () => {
    api.mockResolvedValueOnce({ allowed: true });
    render(<AdminPanel />);
    fireEvent.click(screen.getByRole('button', { name: '企业管理' }));
    await screen.findByRole('button', { name: '小蓝发布中心' });
    expect(window.location.search).toBe('?tab=org');
    expect(api).toHaveBeenCalledTimes(1);
  });

  it('creates a draft but never submits or publishes it', async () => {
    api.mockResolvedValue({ versions: [], audit: [], channel: 'unavailable', expiresAt: null });
    render(<ReleasePanel userId="a" />);
    fireEvent.change(await screen.findByLabelText('版本号'), { target: { value: version } });
    fireEvent.change(screen.getByLabelText('更新说明'), { target: { value: '新说明' } });
    fireEvent.click(screen.getByText('创建草稿'));
    await waitFor(() => expect(api).toHaveBeenCalledTimes(3));
    expect(api).toHaveBeenNthCalledWith(2, { url, method: 'POST', data: { version, notes: item.notes } });
  });

  it('lets the submitting owner approve after checking the digest', async () => {
    load('pending');
    render(<ReleasePanel userId="a" />);
    const input = await screen.findByLabelText(/独立核对/);
    fireEvent.change(input, { target: { value: 'c'.repeat(64) } });
    expect(screen.getByText('批准版本')).toBeDisabled();
    fireEvent.change(input, { target: { value: sha256 } });
    fireEvent.click(screen.getByText('批准版本'));
    await waitFor(() => expect(api).toHaveBeenCalledTimes(3));
    expect(api).toHaveBeenNthCalledWith(2, { url: url+'/'+version+'/approve', method: 'POST', timeout: 180000, data: { sha256 } });
  });

  it.each(['approved', 'published'] as const)('blocks unauthorized %s actions', async status => {
    load(status, false);
    render(<ReleasePanel userId="a" />);
    expect(await screen.findByText(/当前版本暂时无法/)).toBeInTheDocument();
    if (status === 'published') {
      fireEvent.change(screen.getByLabelText('撤回原因'), { target: { value: '回归问题' } });
    } else {
      expect(screen.queryByText('复制待签版本 JSON')).not.toBeInTheDocument();
    }
    expect(screen.getByText(status === 'approved' ? '正式发布' : '撤回版本')).toBeDisabled();
    expect(api).toHaveBeenCalledTimes(1);
  });

  it('blocks release when the signing service is unavailable', async () => {
    load('approved', true, false);
    render(<ReleasePanel userId="a" />);
    expect(await screen.findByText(/签名服务尚未就绪/)).toBeInTheDocument();
    expect(screen.getByText('正式发布')).toBeDisabled();
  });

  it.each(['publish', 'withdraw'] as const)('requires signing authorization and confirmation for %s', async action => {
    const publish = action === 'publish';
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    load(publish ? 'approved' : 'published');
    render(<ReleasePanel userId="a" />);
    const button = await screen.findByText(publish ? '正式发布' : '撤回版本');
    expect(screen.queryByLabelText(/目录签名/)).not.toBeInTheDocument();
    if (!publish) {
      expect(button).toBeDisabled();
      fireEvent.change(screen.getByLabelText('撤回原因'), { target: { value: '回归问题' } });
    }
    fireEvent.click(button);
    expect(confirm).toHaveBeenCalled();
    expect(api).toHaveBeenCalledTimes(1);
    confirm.mockReturnValue(true);
    fireEvent.click(button);
    await waitFor(() => expect(api).toHaveBeenCalledTimes(3));
    expect(api).toHaveBeenNthCalledWith(2, {
      url: url+'/'+version+'/'+action, method: 'POST', timeout: 180000, data: publish ? {} : { reason: '回归问题' },
    });
  });
});

describe('Windows x64 安装包', () => {
  it('validates version ranges without leading zeros', () => {
    expect(validVersion('65535.0.1')).toBe(true);
    for (const v of ['0.1', '0.1.01', '65536.0.1', '1.2.3-beta']) expect(validVersion(v)).toBe(false);
  });

  it('resumes from the server offset using 8 MiB chunks and stops on error', async () => {
    const part = 8 * 1024 * 1024;
    const file = new File([new Uint8Array(2*part+1)], name);
    const row = { ...item, bytes: file.size, uploadedBytes: part };
    const progress = vi.fn();
    api.mockResolvedValueOnce({ uploadedBytes: 2*part }).mockRejectedValueOnce(new Error('timeout'));
    await expect(uploadRelease(row, file, sha256, new AbortController().signal, progress)).rejects.toThrow('timeout');
    expect(api).toHaveBeenCalledTimes(2);
    expect(api.mock.calls[0][0].data.size).toBe(part);
    expect(api.mock.calls[1][0].data.size).toBe(1);
    expect(api.mock.calls[0][0].headers).toMatchObject({
      'X-Offset': String(part), 'X-Total-Bytes': String(file.size), 'X-Filename': name, 'X-Sha256': sha256,
    });
    expect(progress).toHaveBeenCalledExactlyOnceWith(2*part);
  });

  it('stops if the server does not acknowledge the chunk', async () => {
    const progress = vi.fn();
    api.mockResolvedValue({ uploadedBytes: 2 });
    await expect(uploadRelease({ ...item, uploadedBytes: 0 }, new File(['abc'], name), sha256,
      new AbortController().signal, progress)).rejects.toThrow('进度不一致');
    expect(progress).not.toHaveBeenCalled();
  });

  it('rejects a different installer on resume', async () => {
    const file = new File(['abc'], name);
    await expect(uploadRelease({ ...item, uploadedBytes: 1 }, file, 'c'.repeat(64),
      new AbortController().signal, vi.fn())).rejects.toThrow('续传信息不一致');
    expect(api).not.toHaveBeenCalled();
  });
});
