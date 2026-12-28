import { useCallback, useEffect, useRef, useState } from 'react';
import { request } from '../../../services/api';
import { useAuthStore } from '../../../stores/useAuthStore';
import { matchesStoredOwner } from '../../../utils/accessToken';
import type { FilePart } from '../../../types/message';
import PreviewHost from '../../../preview/PreviewHost';
import { canPreview, resolveAdapter } from '../../../preview/registry';
import { fromFilePart } from '../../../preview/toPreviewItem';
import { usePreview } from '../../../preview/usePreview';
import type { ReactNode } from 'react';

type Actions = { preview?: () => void; download: () => Promise<void>; notice: string };

export function WorkspaceFileCard({ file, workspaceUrl, children }: {
  file: FilePart; workspaceUrl?: string; children: (actions: Actions) => ReactNode;
}) {
  const { state, open, close, setIndex } = usePreview();
  const [owner] = useState(() => {
    const auth = useAuthStore.getState();
    return { userId: auth.user?.id ?? null, orgId: auth.currentOrgId };
  });
  const [notice, setNotice] = useState('');
  const resource = useRef<string | null>(null);
  const pending = useRef<AbortController | null>(null);
  const valid = useCallback(() => {
    const auth = useAuthStore.getState();
    return auth.isAuthenticated && !!owner.userId && auth.user?.id === owner.userId
      && auth.currentOrgId === owner.orgId && matchesStoredOwner(owner.userId, owner.orgId);
  }, [owner]);
  const release = useCallback(() => {
    pending.current?.abort();
    pending.current = null;
    if (resource.current) URL.revokeObjectURL(resource.current);
    resource.current = null;
  }, []);
  const dismiss = useCallback(() => { release(); close(); }, [release, close]);
  const unavailable = useCallback(() => {
    dismiss();
    setNotice('文件不可用，请核对权限或文件是否存在。');
  }, [dismiss]);
  useEffect(() => {
    const check = () => { if (!valid()) unavailable(); };
    const unsubscribe = useAuthStore.subscribe(check);
    window.addEventListener('storage', check);
    return () => {
      unsubscribe();
      window.removeEventListener('storage', check);
      release();
    };
  }, [release, unavailable, valid]);

  async function access(download: boolean) {
    if (!valid()) return unavailable();
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    const config = { expectedOwner: owner, signal: controller.signal, responseType: 'blob' as const };
    setNotice('正在核对文件权限…');
    try {
      const item = fromFilePart(file);
      const convert = !download && resolveAdapter(item)?.id === 'pptx';
      // Both endpoints resolve the same original reference. Never retry a denied URL by path.
      const blob = await request<Blob>(convert ? {
        ...config, method: 'POST', url: '/files/workspace/preview/render',
        data: workspaceUrl ? { url: workspaceUrl } : { workspace_path: file.workspace_path },
      } : {
        ...config, url: '/files/workspace/preview', headers: { 'Cache-Control': 'no-cache' },
        params: workspaceUrl ? { url: workspaceUrl } : { path: file.workspace_path },
      });
      if (controller.signal.aborted) return;
      if (!valid()) return unavailable();
      setNotice('');
      const url = URL.createObjectURL(blob);
      if (download) {
        try {
          const link = document.createElement('a');
          link.href = url;
          link.download = file.name;
          link.click();
        } finally { URL.revokeObjectURL(url); }
      } else {
        if (resource.current) URL.revokeObjectURL(resource.current);
        resource.current = url;
        open({ url, previewBlob: blob, filename: convert ? file.name + '.pdf' : file.name,
          mimeType: convert ? 'application/pdf' : file.mime_type, onDownload: () => access(true) });
      }
    } catch {
      if (!controller.signal.aborted) unavailable();
    }
  }
  return <>
    {children({ download: () => access(true), preview: canPreview(fromFilePart(file)) ? () => access(false) : undefined,
      notice: notice || '打开工作区当前文件，原版本未核实' })}
    <PreviewHost state={state} onClose={dismiss} onIndexChange={setIndex} />
  </>;
}
