import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { pauseTaskByMessageId } from '../../../services/message';
import { controlNotice } from '../../../services/controlReceipt';
import { useMessageStore } from '../../../stores/useMessageStore';
import { useSteerCommand } from './useSteerCommand';
export type { SteerReceipt, SteerAttachment } from './useSteerCommand';

interface UseInputTaskControlsOptions {
  conversationId: string | null;
  isStreaming: boolean;
  streamingMessageId: string | null;
  menuOpen?: boolean;
}

export function useInputTaskControls({
  conversationId, isStreaming, streamingMessageId, menuOpen,
}: UseInputTaskControlsOptions) {
  const [pauseNotice, setNotice] = useState('');
  const pending = useRef<symbol | null>(null);
  const attempt = useMessageStore(s => streamingMessageId ? s.getMessage(streamingMessageId)?.execution_attempt : undefined);
  useLayoutEffect(() => {
    setNotice('');
    return () => { pending.current = null; };
  }, [conversationId, streamingMessageId, isStreaming, attempt]);

  const handlePause = useCallback(async () => {
    if (pending.current || !isStreaming || !streamingMessageId || !conversationId) return;
    const source = useMessageStore.getState().getMessage(streamingMessageId);
    if (source && source.conversation_id !== conversationId) return;
    const token = Symbol();
    pending.current = token;
    setNotice('正在请求暂停…');
    try {
      const receipt = await pauseTaskByMessageId(streamingMessageId);
      if (pending.current === token) setNotice(controlNotice('pause', receipt, source));
    } catch {
      if (pending.current === token) setNotice('暂停结果未确认，请核对原任务进度。');
    } finally {
      if (pending.current === token) pending.current = null;
    }
  }, [isStreaming, streamingMessageId, conversationId]);

  useEffect(() => {
    if (!isStreaming) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || event.keyCode === 229
          || event.repeat || menuOpen || document.querySelector('[role="dialog"],[role="menu"],[role="listbox"]')) return;
      event.preventDefault();
      void handlePause();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isStreaming, handlePause, menuOpen]);

  const steer = useSteerCommand(conversationId, streamingMessageId);
  return { handleStop: handlePause, handlePause, pauseNotice, ...steer };
}
