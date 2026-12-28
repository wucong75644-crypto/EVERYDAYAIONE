import { useCallback, useEffect, useRef, useState } from 'react';
import { getMessage } from '../../../services/message';
import { useAuthStore } from '../../../stores/useAuthStore';
import type { FormPart } from '../../../types/message';
import { applyFormSubmitResult, findUniqueForm, normalizeMessage } from '../../../utils/messageUtils';
import { formUpdate, missingReference, publishFormResult, type FormReceipt } from '../../../contexts/formReceipts';

export function useFormReceipt(form: FormPart, conversationId: string, messageId: string) {
  const [snapshot, setSnapshot] = useState(form);
  const [checking, setChecking] = useState(false);
  const [notice, setNotice] = useState('');
  const generation = useRef(0);
  const unresolved = snapshot.status === 'submitting' || missingReference(snapshot);

  useEffect(() => {
    setSnapshot(previous => {
      if (previous.status === 'cancelled') return previous;
      if (previous.status === 'submitted' && form.status !== 'submitted') return previous;
      if (previous.status === 'submitting' && (!form.status || form.status === 'open')) return previous;
      return form;
    });
  }, [form]);

  const invalidate = useCallback(() => {
    generation.current += 1;
    setChecking(false);
    setNotice('');
  }, []);

  useEffect(() => {
    const handleResult = (event: Event) => {
      const receipt = (event as CustomEvent<FormReceipt>).detail;
      if (receipt.form_id !== form.form_id || receipt.message_id !== messageId
          || receipt.conversation_id !== conversationId) return;
      invalidate();
      setSnapshot(previous => applyFormSubmitResult([previous], formUpdate(receipt))[0] as FormPart);
    };
    window.addEventListener('chat:form-submit-result', handleResult);
    return () => {
      generation.current += 1;
      window.removeEventListener('chat:form-submit-result', handleResult);
    };
  }, [conversationId, form.form_id, invalidate, messageId]);

  const check = useCallback(async () => {
    const { user, currentOrgId } = useAuthStore.getState();
    const owner = { userId: user?.id ?? null, orgId: currentOrgId };
    const ticket = ++generation.current;
    const current = () => {
      const auth = useAuthStore.getState();
      return ticket === generation.current && auth.user?.id === owner.userId && auth.currentOrgId === owner.orgId;
    };
    if (!owner.userId) return;
    setChecking(true);
    try {
      const message = normalizeMessage(await getMessage(conversationId, messageId, owner));
      if (!current()) return;
      const match = message.id === messageId && message.role === 'assistant'
        && message.conversation_id === conversationId && findUniqueForm(message.content, form.form_id);
      if (!match || match.form_type !== form.form_type || missingReference(match)) {
        setNotice('未查到唯一的表单结果，请稍后再核对。');
        return;
      }
      if (match.status === 'submitting') {
        setNotice('服务端仍在处理，请稍后再核对。');
        return;
      }
      const terminal = match.status === 'submitted' || match.status === 'cancelled';
      if (!terminal && snapshot.status === 'submitted') {
        setNotice('未核实已提交表单的关联记录。');
        return;
      }
      publishFormResult({
        conversation_id: conversationId, message_id: messageId, form_id: form.form_id,
        success: terminal, status: match.status || 'open',
        message: terminal ? match.result_message : match.error_message || '原表单仍可编辑，请核对后再操作。',
        change_set_id: match.change_set_id, next_form: match.next_form,
      });
    } catch {
      if (current()) setNotice('暂时无法核对原记录，请稍后再试。');
    } finally {
      if (current()) setChecking(false);
    }
  }, [conversationId, form.form_id, form.form_type, messageId, snapshot.status]);

  useEffect(() => {
    if (!unresolved) return;
    const timer = window.setTimeout(check, missingReference(snapshot) ? 0 : 5000);
    window.addEventListener('chat:forms-connected', check);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener('chat:forms-connected', check);
    };
  }, [check, unresolved, snapshot]);

  const begin = () => {
    invalidate();
    setSnapshot(previous => ({ ...previous, status: 'submitting', error_message: '' }));
  };
  return { snapshot, unresolved, begin, check, checking, notice };
}
