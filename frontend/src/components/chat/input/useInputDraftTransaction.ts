import { useDraftScope, useDraftState } from '../../../hooks/useDraftSlot';
import type { TextQuote } from '../../../types/message';
import { useCallback, useEffect, useRef } from 'react';

interface DraftTransactionOptions {
  conversationId?: string | null;
  prompt: string;
  setPrompt: (value: string) => void;
}

/** 管理编辑器草稿的立即移出和明确拒绝恢复，不覆盖等待期间的新草稿。 */
export function useInputDraftTransaction(options: DraftTransactionOptions) {
  const { prompt, setPrompt, conversationId } = options;
  const draft = useDraftScope();
  const slot = draft?.slot;
  const [quote, setQuote] = useDraftState<TextQuote | null>(null);
  const promptRef = useRef(prompt);
  const conversationRef = useRef(conversationId);
  conversationRef.current = conversationId;

  useEffect(() => {
    promptRef.current = prompt;
  }, [prompt]);

  useEffect(() => {
    const handleQuoteText = (event: Event) => {
      const detail = (event as CustomEvent<{ conversationId: string; slot?: symbol; quote: TextQuote }>).detail;
      if (!conversationId || detail?.conversationId !== conversationId || !detail.quote?.excerpt) return;
      if (slot !== detail.slot) return;
      setQuote(detail.quote);
    };
    window.addEventListener('chat:quote-text', handleQuoteText);
    return () => window.removeEventListener('chat:quote-text', handleQuoteText);
  }, [conversationId, slot, setQuote]);

  const clearPromptForSubmission = useCallback(() => {
    promptRef.current = '';
    setPrompt('');
  }, [setPrompt]);

  const clearConfirmedSteer = useCallback((submittedPrompt: string, submittedConversation: string | null) => {
    if (conversationRef.current === submittedConversation && promptRef.current.trim() === submittedPrompt) {
      clearPromptForSubmission();
    }
  }, [clearPromptForSubmission]);

  const restorePromptAfterRejection = useCallback((submittedPrompt: string) => {
    if (conversationRef.current !== conversationId || promptRef.current) return;
    promptRef.current = submittedPrompt;
    setPrompt(submittedPrompt);
  }, [conversationId, setPrompt]);

  return {
    quote,
    clearQuote: () => { draft?.cancelQuote(); setQuote(null); },
    clearPromptForSubmission,
    clearConfirmedSteer,
    restorePromptAfterRejection,
  };
}
