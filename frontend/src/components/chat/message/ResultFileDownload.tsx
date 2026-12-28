import { useEffect, useRef, useState } from 'react';
import { Download } from 'lucide-react';
import { request } from '../../../services/api';
import { sameOwner, sendOwner } from '../../../services/sendReceipts';
import type { ToolStepPart } from '../../../types/message';

type FileRef = NonNullable<ToolStepPart['result_files']>[number];

/** Only a local authenticated fetch may turn a receipt reference into a file. */
export default function ResultFileDownload({ file, conversationId, callId }: {
  file: FileRef; conversationId: string; callId: string;
}) {
  const [state, setState] = useState<'idle' | 'pending' | 'error'>('idle');
  const [expired, setExpired] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const deadline = file?.expires_at * 1000;
  useEffect(() => () => pending.current?.abort(), [deadline]);
  useEffect(() => {
    if (!Number.isFinite(deadline)) return;
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, deadline - Date.now()));
    return () => window.clearTimeout(timer);
  }, [deadline]);

  if (!file || typeof file.ref !== 'string' || !/^[a-zA-Z0-9_-]{1,200}$/.test(file.ref)
      || typeof file.name !== 'string' || !/^[\p{L}\p{N}_-]{1,96}\.txt$/u.test(file.name)
      || /^(con|prn|aux|nul|com[0-9]|lpt[0-9])\./i.test(file.name) || typeof file.expires_at !== 'number' || !Number.isFinite(deadline)) return null;
  if (expired || deadline <= Date.now()) return <p className="px-3 pb-2 text-text-secondary">结果文件已过期</p>;

  async function download() {
    if (pending.current || deadline <= Date.now()) return;
    const controller = new AbortController();
    pending.current = controller;
    const owner = sendOwner();
    setState('pending');
    try {
      const blob = await request<Blob>({
        url: '/files/result/' + file.ref, responseType: 'blob', signal: controller.signal, expectedOwner: owner,
        params: { conversation_id: conversationId, call_id: callId },
      });
      if (controller.signal.aborted) return;
      if (!sameOwner(owner) || Date.now() >= deadline || !(blob instanceof Blob)
          || blob.type.split(';')[0] !== 'text/plain' || !blob.size) {
        setState('error');
        return;
      }
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement('a');
        link.href = url;
        link.download = file.name;
        link.click();
      } finally {
        URL.revokeObjectURL(url);
      }
      setState('idle');
    } catch {
      if (!controller.signal.aborted) setState('error');
    } finally {
      pending.current = null;
    }
  }

  return <div className="flex flex-wrap items-center gap-2 px-3 pb-2">
    <button type="button" onClick={download} disabled={state === 'pending'}
      className="inline-flex items-center gap-1 rounded-md border border-border-default px-2 py-1 hover:bg-hover">
      <Download className="h-3 w-3" aria-hidden />
      {state === 'pending' ? '正在核对文件权限' : '下载结果文件'}
    </button>
    {state === 'error' && <span role="alert">文件暂不可用，请核对权限和有效期。</span>}
  </div>;
}
