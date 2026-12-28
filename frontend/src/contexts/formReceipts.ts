import type { FormPart } from '../types/message';
import { applyFormSubmitResult, findUniqueForm } from '../utils/messageUtils';
import { useMessageStore } from '../stores/useMessageStore';
import { notifyChangeSetUpdated } from '../services/changeSetEvents';

export interface FormReceipt {
  conversation_id: string;
  message_id: string;
  form_id: string;
  status?: FormPart['status'];
  success: boolean;
  message?: string;
  next_form?: FormPart;
  change_set_id?: string;
}

export function missingReference(form: FormPart) {
  return form.status === 'submitted' && !form.change_set_id && !form.next_form
    && ['scheduled_task_create', 'scheduled_task_update'].includes(form.form_type);
}

export function formUpdate(result: FormReceipt) {
  return {
    formId: result.form_id, status: result.status, success: result.success,
    message: result.message, nextForm: result.next_form, changeSetId: result.change_set_id,
  };
}

/** Publish one outcome to cached history and the mounted form. Unsent inputs stay local. */
export function publishFormResult(result: FormReceipt, persisted = true) {
  if (!result?.conversation_id || !result.message_id || !result.form_id) return;
  const { conversation_id: cid, message_id: mid, form_id: fid } = result;
  if (persisted) {
    const store = useMessageStore.getState();
    const message = store.messages[cid]?.find(item => item.id === mid);
    if (message) {
      if (message.role !== 'assistant' || !findUniqueForm(message.content, fid)) return;
      const content = applyFormSubmitResult(message.content, formUpdate(result));
      if (content === message.content) return;
      store.updateMessage(mid, { content });
    } else {
      store.markForceRefresh(cid);
    }
    if (result.change_set_id) {
      notifyChangeSetUpdated({ changeSetId: result.change_set_id, source: 'form_submit_result' });
    }
  }
  window.dispatchEvent(new CustomEvent('chat:form-submit-result', { detail: result }));
}
