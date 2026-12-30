import { MESSAGE_ALIGNMENT } from '../message/messageContentLayout';
/**
 * 文件下载卡片组件
 *
 * 在消息中展示可下载/可预览的文件。
 */

import { WorkspaceFileCard } from './WorkspaceFileCard';
import { toast } from 'react-hot-toast';
import type { FilePart } from '../../../types/message';
import { downloadFile } from '../../../utils/downloadFile';
import { getFileIcon, formatFileSize } from '../../../utils/fileUtils';
import { usePreview } from '../../../preview/usePreview';
import PreviewHost from '../../../preview/PreviewHost';
import { canPreview } from '../../../preview/registry';
import { fromFilePart } from '../../../preview/toPreviewItem';

function hasWorkspaceUrl(file: FilePart) {
  if (!file.url) return false;
  try {
    const path = new URL(file.url, location.href).pathname.replace(/^\/+/, '');
    return decodeURIComponent(path).startsWith('workspace/');
  } catch {
    return /^(?:https?:\/\/[^/]+)?\/+workspace\//i.test(file.url);
  }
}

/** 文件卡片列表（含预览弹窗状态） */
export default function FileCardList({ files, role = 'assistant' }: { files: FilePart[]; role?: keyof typeof MESSAGE_ALIGNMENT }) {
  const preview = usePreview();

  return (
    <div className={`mt-3 flex w-full min-w-0 flex-wrap gap-2 ${MESSAGE_ALIGNMENT[role]}`} data-file-card-list>
      {files.map((file, i) => {
        const workspaceUrl = hasWorkspaceUrl(file) ? file.url : undefined;
        if (workspaceUrl || file.workspace_path) return (
          <WorkspaceFileCard key={JSON.stringify([file.url, file.workspace_path, file.name, i])} file={file} workspaceUrl={workspaceUrl}>
            {({ preview, download, notice }) => <FileCardItem file={file} onPreview={preview}
              onDownload={download} notice={notice} />}
          </WorkspaceFileCard>
        );
        const item = fromFilePart(file);
        const canShow = canPreview(item);
        return (
          <FileCardItem
            key={file.url || file.workspace_path || i}
            file={file}
            onPreview={canShow ? () => preview.open(item) : undefined}
          />
        );
      })}
      <PreviewHost
        state={preview.state}
        onClose={preview.close}
        onIndexChange={preview.setIndex}
      />
    </div>
  );
}

/** 单个文件卡片 */
function FileCardItem({ file, onPreview, onDownload, notice }: {
  file: FilePart; onPreview?: () => void; onDownload?: () => Promise<void>; notice?: string;
}) {
  const handleDownload = async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (onDownload) return onDownload();
    try {
      await downloadFile(file.url, file.name);
    } catch {
      toast.error('下载失败，请重试');
    }
  };

  return (
    <div
      data-file-card
      className={`flex w-full max-w-[280px] min-w-0 flex-[0_1_280px] items-center gap-3 rounded-xl border border-border-default bg-surface px-4 py-3 transition-base hover:bg-hover dark:border-border-dark dark:bg-surface-dark-card dark:hover:bg-surface-dark-card ${onPreview ? 'cursor-pointer' : ''}`}
      onClick={onPreview}
    >
      <span className="text-2xl flex-shrink-0">{getFileIcon(file.name)}</span>
      <div className="flex-1 min-w-0">
        <div className="text-sm font-medium text-text-primary dark:text-text-primary truncate">
          {file.name}
        </div>
        {notice && <div role="status" className="text-xs text-text-secondary">{notice}</div>}
        {file.size && (
          <div className="text-xs text-text-tertiary dark:text-text-disabled">
            {formatFileSize(file.size)}
          </div>
        )}
      </div>
      {onPreview && (
        <button type="button" className="text-xs text-accent flex-shrink-0">预览</button>
      )}
      {(file.url || onDownload) && (
        <button
          onClick={handleDownload}
          className="p-1.5 rounded-lg hover:bg-active dark:hover:bg-active transition-base flex-shrink-0"
          title="下载"
        >
          <svg className="w-4 h-4 text-text-tertiary" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" />
          </svg>
        </button>
      )}
    </div>
  );
}
