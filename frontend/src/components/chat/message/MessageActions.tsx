import { MESSAGE_ALIGNMENT } from './messageContentLayout';
/**
 * 消息操作工具栏组件
 *
 * 提供消息的各种操作按钮：复制、重新生成、分享、删除
 * 支持悬停显示/隐藏，包含更多菜单
 */

import { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { Trash2, FileSpreadsheet, BookOpen } from 'lucide-react';
import { useActionScope } from './useActionScope';
import { useModalAnimation } from '../../../hooks/useModalAnimation';
import { logger } from '../../../utils/logger';
import { extractTables } from '../../../utils/tableExport';
import TableExportModal from '../modals/TableExportModal';

interface MessageActionsProps {
  /** 消息 ID */
  conversationId: string;
  messageId: string;
  /** 消息内容（用于复制/分享） */
  content: string;
  /** 是否为用户消息 */
  isUser: boolean;
  /** 是否为错误消息 */
  isErrorMessage: boolean;
  /** 是否正在重新生成 */
  isRegenerating: boolean;
  /** 是否正在生成中（图片/视频占位符状态） */
  isGenerating?: boolean;
  /** 工具栏是否可见 */
  visible: boolean;
  /** 重新生成回调 */
  onRegenerate?: (messageId: string) => void;
  onResume?: (messageId: string) => void;
  /** 原始 Markdown 内容（用于表格导出检测） */
  markdownBlocks: readonly string[];
  /** 删除回调（打开确认弹框） */
  onDeleteClick?: () => void;
  /** 鼠标进入工具栏 */
  onMouseEnter: () => void;
  /** 鼠标离开工具栏 */
  onMouseLeave: () => void;
}

export default function MessageActions(props: MessageActionsProps) {
  return <ActionBar key={JSON.stringify([props.conversationId, props.messageId])} {...props} />;
}

function ActionBar({
  conversationId,
  messageId,
  content,
  isUser,
  isErrorMessage,
  isRegenerating,
  isGenerating = false,
  visible,
  markdownBlocks,
  onRegenerate,
  onResume,
  onDeleteClick,
  onMouseEnter,
  onMouseLeave,
}: MessageActionsProps) {
  const { current, invalid } = useActionScope();
  const [copiedText, setCopied] = useState<string | null>(null);
  const copied = copiedText === content;
  const sharing = useRef(false);
  const copying = useRef(false);
  const hasText = !!content.trim();
  const [showExportModal, setShowExportModal] = useState(false);
  const moreMenuRef = useRef<HTMLDivElement>(null);

  // 复制状态重置定时器 ref（用于组件卸载时清理）
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // 组件卸载时清理定时器
  useEffect(() => {
    return () => {
      if (copyTimerRef.current) {
        clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  // 使用自定义 Hook 管理更多菜单动画
  const {
    isOpen: showMoreMenu,
    isClosing: moreMenuClosing,
    open: openMoreMenu,
    close: closeMoreMenu,
  } = useModalAnimation();

  const tables = useMemo(() => (
    !isUser && (showMoreMenu || showExportModal) ? markdownBlocks.flatMap(extractTables) : []
  ), [isUser, showMoreMenu, showExportModal, markdownBlocks]);

  // 复制功能
  const handleCopy = useCallback(async () => {
    if (!current() || copying.current || !hasText) return;
    copying.current = true;
    try {
      await navigator.clipboard.writeText(content);
      if (!current()) return;
      setCopied(content);
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => {
        setCopied(null);
        copyTimerRef.current = null;
      }, 2000);
    } catch (error) {
      logger.error('messageActions', '复制失败', error);
    } finally { copying.current = false; }
  }, [content, current, hasText]);

  // 分享功能
  const handleShare = useCallback(async () => {
    if (!hasText || !current() || sharing.current) return;
    if (navigator.share) {
      sharing.current = true;
      try {
        await navigator.share({
          title: '分享消息',
          text: content,
        });
      } catch {
        // 用户取消分享，静默处理
      } finally { sharing.current = false; }
    } else {
      // 降级方案：复制到剪贴板
      handleCopy();
    }
  }, [content, handleCopy, current, hasText]);

  // 点击外部关闭更多菜单
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (moreMenuRef.current && !moreMenuRef.current.contains(event.target as Node)) {
        if (showMoreMenu) {
          closeMoreMenu();
        }
      }
    };

    if (showMoreMenu) {
      document.addEventListener('mousedown', handleClickOutside);
      return () => document.removeEventListener('mousedown', handleClickOutside);
    }
  }, [showMoreMenu, closeMoreMenu]);

  // AI 消息始终显示工具栏，用户消息悬停时显示
  if (invalid) return null;
  const shouldShow = !isUser || visible;

  return (
    <div
      className={`mt-1.5 flex min-w-0 max-w-full flex-wrap items-center gap-1 transition-opacity duration-300 ${
        MESSAGE_ALIGNMENT[isUser ? 'user' : 'assistant']
      } ${shouldShow ? 'opacity-100' : 'opacity-0 pointer-events-none'}`}
      onMouseEnter={onMouseEnter}
      onMouseLeave={onMouseLeave}
    >
      {/* 复制按钮 */}
      {hasText && (<button
        onClick={handleCopy}
        className="p-1.5 text-text-tertiary hover:text-text-secondary hover:bg-hover rounded-lg transition-base"
        title={copied ? '已复制' : '复制'}
      >
        {copied ? (
          <svg className="w-4 h-4 text-success" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
          </svg>
        ) : (
          <svg className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" />
          </svg>
        )}
      </button>)}

      {/* 重新生成/重试按钮（所有 AI 消息显示，生成中禁用） */}
      {!isUser && onResume && (
        <button
          onClick={() => onResume(messageId)}
          disabled={isRegenerating || isGenerating}
          className="p-1.5 text-text-tertiary hover:text-accent hover:bg-hover rounded-lg transition-base disabled:opacity-50 disabled:cursor-not-allowed"
          title="继续原任务" aria-label="继续原任务"
        >
          <svg className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M8 5v14l11-7L8 5z" />
          </svg>
        </button>
      )}

      {/* 重新生成/重试按钮（所有 AI 消息显示，生成中禁用） */}
      {!isUser && onRegenerate && (
        <button
          onClick={() => onRegenerate(messageId)}
          disabled={isRegenerating || isGenerating}
          className="inline-flex max-w-full items-center gap-1 whitespace-normal p-1.5 text-text-secondary hover:text-accent hover:bg-hover rounded-lg transition-base disabled:opacity-50 disabled:cursor-not-allowed"
          aria-label="重新生成，新请求可能计费"
          title={isGenerating ? '生成中...' : isRegenerating ? '处理中...' : '重新生成（新请求，可能计费）'}
        >
          <span className="min-w-0 text-xs">重新生成（新请求，可能计费）</span>
          {isRegenerating ? (
            <svg className="w-4 h-4 animate-spin" fill="none" viewBox="0 0 24 24">
              <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
              <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" />
            </svg>
          ) : (
            <svg className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
            </svg>
          )}
        </button>
      )}

      {/* 分享按钮 */}
      {hasText && (<button
        onClick={handleShare}
        className="p-1.5 text-text-tertiary hover:text-text-secondary hover:bg-hover rounded-lg transition-base"
        title="分享"
      >
        <svg className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8.684 13.342C8.886 12.938 9 12.482 9 12c0-.482-.114-.938-.316-1.342m0 2.684a3 3 0 110-2.684m0 2.684l6.632 3.316m-6.632-6l6.632-3.316m0 0a3 3 0 105.367-2.684 3 3 0 00-5.367 2.684zm0 9.316a3 3 0 105.368 2.684 3 3 0 00-5.368-2.684z" />
        </svg>
      </button>)}

      {/* 更多按钮（包含下拉菜单） */}
      <div className="relative" ref={moreMenuRef}>
        <button
          onClick={() => showMoreMenu ? closeMoreMenu() : openMoreMenu()}
          className={`p-1.5 rounded-lg transition-all duration-150 ${
            showMoreMenu
              ? 'text-text-primary bg-active'
              : 'text-text-tertiary hover:text-text-secondary hover:bg-hover'
          }`}
          title="更多"
        >
          <svg className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 5v.01M12 12v.01M12 19v.01M12 6a1 1 0 110-2 1 1 0 010 2zm0 7a1 1 0 110-2 1 1 0 010 2zm0 7a1 1 0 110-2 1 1 0 010 2z" />
          </svg>
        </button>

        {/* 下拉菜单（向上展开，避免被底部遮挡） */}
        {showMoreMenu && (
          <div
            className={`absolute top-full left-0 mt-1.5 bg-surface-card rounded-xl shadow-lg border border-border-default p-1 z-10 ${
              moreMenuClosing ? 'animate-popup-exit' : 'animate-popup-enter'
            }`}
          >
            {/* 导出表格（仅 AI 消息且包含表格时显示） */}
            {tables.length > 0 && (
              <button
                onClick={() => {
                  closeMoreMenu();
                  setShowExportModal(true);
                }}
                className="flex items-center gap-1.5 whitespace-nowrap px-2.5 py-1.5 text-xs text-text-secondary hover:bg-hover rounded-lg transition-base"
              >
                <FileSpreadsheet className="w-3.5 h-3.5 flex-shrink-0" />
                <span>导出表格</span>
              </button>
            )}
            {!isUser && !isErrorMessage && !isGenerating && (
              <button
                onClick={() => {
                  closeMoreMenu();
                  window.dispatchEvent(new CustomEvent('chat:create-skill', {
                    detail: { conversationId, messageId },
                  }));
                }}
                className="flex items-center gap-1.5 whitespace-nowrap px-2.5 py-1.5 text-xs text-text-secondary hover:bg-hover rounded-lg transition-base"
              >
                <BookOpen className="w-3.5 h-3.5 flex-shrink-0" />
                <span>整理为 Skill</span>
              </button>
            )}
            {onDeleteClick && (
              <button
                onClick={() => {
                  closeMoreMenu();
                  onDeleteClick();
                }}
                className="flex items-center gap-1.5 whitespace-nowrap px-2.5 py-1.5 text-xs text-error hover:bg-error-light rounded-lg transition-base"
              >
                <Trash2 className="w-3.5 h-3.5 flex-shrink-0" />
                <span>删除</span>
              </button>
            )}
          </div>
        )}

        {/* 表格导出弹窗 */}
        {showExportModal && tables.length > 0 && (
          <TableExportModal
            tables={tables}
            onClose={() => setShowExportModal(false)}
          />
        )}
      </div>
    </div>
  );
}
