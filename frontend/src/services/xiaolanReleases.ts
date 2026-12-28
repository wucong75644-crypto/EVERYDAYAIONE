import { request } from './api';

const url = '/admin/xiaolan/releases';
const chunkSize = 8 * 1024 * 1024;
export const shaPattern = /^[0-9a-f]{64}$/;

export interface Release {
  version: string;
  notes: string;
  status: 'draft' | 'uploading' | 'uploaded' | 'pending' | 'approved' | 'published' | 'withdrawn' | 'superseded';
  name: string | null;
  sha256: string | null;
  bytes: number | null;
  uploadedBytes: number;
  publishedAt: number | null;
  signable: boolean;
  createdBy: string;
  submittedBy: string | null;
  approvedBy: string | null;
}

export interface ReleaseHistory {
  channel: 'withdrawn' | 'published' | 'unavailable';
  expiresAt: number | null;
  signerReady: boolean;
  versions: Release[];
  audit: { at: number; actor: string; action: string; version: string | null; detail: unknown }[];
}

export const getReleaseAccess = (signal: AbortSignal) =>
  request<{ allowed: boolean }>({ url: url + '/access', signal });

export const listReleases = (signal: AbortSignal) => request<ReleaseHistory>({ url, signal });

export const createRelease = (version: string, notes: string) =>
  request({ method: 'POST', url, data: { version, notes } });

export type ReleaseAction = 'edit' | 'submit' | 'approve' | 'publish' | 'withdraw';
export const changeRelease = (version: string, action: ReleaseAction, data: object) =>
  request({ method: 'POST', url: `${url}/${version}/${action}`, timeout: 180000, data });

export function validVersion(version: string) {
  const parts = version.split('.');
  return parts.length === 3 && parts.every(part => /^(0|[1-9][0-9]{0,4})$/.test(part) && Number(part) <= 65535);
}

export async function uploadRelease(
  row: Release, file: File, sha256: string, signal: AbortSignal, onProgress: (bytes: number) => void,
) {
  if (file.name !== `EverydayAi-${row.version}-win32-x64.exe`) throw Error('文件名与目标版本不匹配');
  if (!file.size || file.size > 2 ** 31) throw Error('请选择不超过 2 GiB 的非空安装包');
  if (!shaPattern.test(sha256)) throw Error('请填写签名后安装包的 64 位小写 SHA-256');
  const start = row.uploadedBytes ?? 0;
  if (start < 0 || start >= file.size || (start && (
    (row.sha256 && row.sha256 !== sha256) || (row.bytes && row.bytes !== file.size)
  ))) throw Error('续传信息不一致，请刷新并选择原文件');
  for (let offset = start; offset < file.size; offset += chunkSize) {
    signal.throwIfAborted();
    const end = Math.min(offset + chunkSize, file.size);
    const ack = await request<{ uploadedBytes: number }>({
      method: 'PUT', url: `${url}/${row.version}/upload`, signal, timeout: 180000,
      headers: {
        'Content-Type': 'application/octet-stream', 'X-Filename': file.name,
        'X-Sha256': sha256, 'X-Offset': String(offset), 'X-Total-Bytes': String(file.size),
      },
      data: file.slice(offset, end),
    });
    if (ack?.uploadedBytes !== end) throw Error('服务器确认的进度不一致，上传已暂停，请刷新记录核对');
    onProgress(end);
  }
}
