/**
 * 聊天内嵌表单块
 *
 * 渲染后端推送的 FormPart（定时任务创建/修改等）。
 * 支持字段联动（visible_when）、表单校验、WS 提交。
 *
 * 提交流程：
 * 1. 用户修改表单字段
 * 2. 点击确认 → 派发 chat:form-submit 自定义事件
 * 3. WebSocketContext 监听事件 → 发 form_submit WS 消息
 * 4. 后端处理后返回 form_submit_result → 按原表单核对结果
 */

import { memo, useState, useCallback, useMemo, type ChangeEvent } from 'react';
import { m, AnimatePresence } from 'framer-motion';
import { CheckCircle2, Circle, Loader2, X } from 'lucide-react';
import type { FormPart, FormField } from '../../../types/message';
import { matchesStoredOwner } from '../../../utils/accessToken';
import type { RequestOwner } from '../../../services/api';
import { cn } from '../../../utils/cn';
import { formatFormValue } from '../../../utils/displayValue';
import { applyFormSubmitResult } from '../../../utils/messageUtils';
import { SOFT_SPRING } from '../../../utils/motion';
import { useFormReceipt } from './useFormReceipt';
import { useAuthStore } from '../../../stores/useAuthStore';
import { useMessageStore } from '../../../stores/useMessageStore';
import { FormBlockContent } from './FormBlockContent';
import { MESSAGE_CONTENT_LAYOUT } from './messageContentLayout';
import ChangeSetCard from './ChangeSetCard';
import type { ChangeSet } from '../../../types/changeset';
import { scheduledTaskService } from '../../../services/scheduledTask';
import { ScheduledSkillPicker } from '../../scheduled-tasks/ScheduledSkillPicker';
import type { ScheduledSkillChoice } from '../../../types/scheduledTask';

// ════════════════════════════════════════════════════════
// 子组件
// ════════════════════════════════════════════════════════

function isFormFieldVisible(field: FormField, values: Record<string, unknown>): boolean {
  if (!field.visible_when) return true;
  const actual = formatFormValue(values[field.visible_when.field]);
  const expected = field.visible_when.value;
  const equal = Array.isArray(expected) ? expected.includes(actual) : actual === expected;
  return field.visible_when.not ? !equal : equal;
}

function requiredFieldError(fields: FormField[], values: Record<string, unknown>): string {
  for (const field of fields) {
    if (!field.required || field.type === 'hidden' || !isFormFieldVisible(field, values)) continue;
    const value = values[field.name];
    const empty = Array.isArray(value) ? value.length === 0 : !formatFormValue(value).trim();
    if (empty) {
      const action = field.type === 'select' || field.type === 'checkbox_group' ? '选择' : '填写';
      return `请${action}${field.label || '必填信息'}`;
    }
  }
  return '';
}

function TextField({
  field,
  value,
  onChange,
}: {
  field: FormField;
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <input
      type="text"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder={field.placeholder}
      className={cn(
        'w-full rounded-[var(--s-radius-control)] border px-3 py-2 text-sm',
        'border-border-default bg-surface',
        'text-text-primary',
        'focus:border-accent focus:outline-none focus:ring-1 focus:ring-accent',
        'transition-colors duration-150',
      )}
    />
  );
}

function TextareaField({
  field,
  value,
  onChange,
}: {
  field: FormField;
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <textarea
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder={field.placeholder}
      rows={3}
      className={cn(
        'w-full rounded-[var(--s-radius-control)] border px-3 py-2 text-sm resize-none',
        'border-border-default bg-surface',
        'text-text-primary',
        'focus:border-accent focus:outline-none focus:ring-1 focus:ring-accent',
        'transition-colors duration-150',
      )}
    />
  );
}

function SelectField({
  field,
  value,
  onChange,
}: {
  field: FormField;
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <select
      value={value}
      onChange={(e: ChangeEvent<HTMLSelectElement>) => onChange(e.target.value)}
      className={cn(
        'w-full rounded-[var(--s-radius-control)] border px-3 py-2 text-sm',
        'border-border-default bg-surface',
        'text-text-primary',
        'focus:border-accent focus:outline-none focus:ring-1 focus:ring-accent',
        'transition-colors duration-150 appearance-none',
        'bg-no-repeat bg-[length:16px] bg-[right_8px_center]',
      )}
      style={{
        backgroundImage: `url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23888' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'/%3E%3C/svg%3E")`,
      }}
    >
      {!value && !(field.options || []).some((opt) => opt.value === '') && (
        <option value="" disabled>请选择</option>
      )}
      {(field.options || []).map((opt) => (
        <option key={opt.value} value={opt.value}>
          {opt.label}
        </option>
      ))}
    </select>
  );
}

function TimeField({
  field,
  value,
  onChange,
}: {
  field: FormField;
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <input
      type={field.type === 'datetime-local' ? 'datetime-local' : 'time'}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className={cn(
        'w-40 rounded-[var(--s-radius-control)] border px-3 py-2 text-sm',
        'border-border-default bg-surface',
        'text-text-primary',
        'focus:border-accent focus:outline-none focus:ring-1 focus:ring-accent',
        'transition-colors duration-150',
      )}
    />
  );
}

function NumberField({
  field,
  value,
  onChange,
}: {
  field: FormField;
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <input
      type="number"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder={field.placeholder}
      min={1}
      max={31}
      className={cn(
        'w-24 rounded-[var(--s-radius-control)] border px-3 py-2 text-sm',
        'border-border-default bg-surface',
        'text-text-primary',
        'focus:border-accent focus:outline-none focus:ring-1 focus:ring-accent',
        'transition-colors duration-150',
      )}
    />
  );
}

function CheckboxGroupField({
  field,
  value,
  onChange,
}: {
  field: FormField;
  value: number[];
  onChange: (v: number[]) => void;
}) {
  const toggle = (val: number) => {
    if (value.includes(val)) {
      onChange(value.filter((v) => v !== val));
    } else {
      onChange([...value, val].sort());
    }
  };

  return (
    <div className="flex flex-wrap gap-2">
      {(field.options || []).map((opt) => {
        const numVal = parseInt(opt.value, 10);
        const checked = value.includes(numVal);
        return (
          <button
            key={opt.value}
            type="button"
            onClick={() => toggle(numVal)}
            className={cn(
              'rounded-[var(--s-radius-control)] border px-3 py-1.5 text-sm',
              'transition-all duration-150',
              checked
                ? 'border-accent bg-accent text-text-on-accent'
                : 'border-border-default bg-surface text-text-secondary hover:border-accent hover:text-text-primary',
            )}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}

// ════════════════════════════════════════════════════════
// 主组件
// ════════════════════════════════════════════════════════

interface FormBlockProps {
  form: FormPart;
  messageId: string;
  conversationId: string;
}

type FormStatus = 'open' | 'submitting' | 'submitted' | 'cancelled';

function ScheduledTaskWorkflowStage({
  formType,
  status,
}: {
  formType: string;
  status: FormStatus;
}) {
  if (!['scheduled_task_create', 'scheduled_task_update'].includes(formType)) return null;

  const activeStep = status === 'submitting' ? 2 : 1;
  const labels = ['填写配置', '等待结果', '查看方案', '确认提交'];

  return (
    <div className={`mt-3 ${MESSAGE_CONTENT_LAYOUT.fill} rounded-[var(--s-radius-card)] border border-border-default bg-surface px-3 py-2`}>
      <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,6rem),1fr))] gap-2" aria-label={`定时任务第 ${activeStep} 步，共 4 步`}>
        {labels.map((label, index) => {
          const step = index + 1;
          const complete = step < activeStep;
          const active = step === activeStep;
          return (
            <div key={label} className="flex min-w-0 items-center gap-1.5">
              {active && status === 'submitting'
                ? <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
                : complete
                  ? <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-success" />
                  : <Circle className={cn('h-3.5 w-3.5 shrink-0', active ? 'text-accent' : 'text-text-tertiary')} />}
              <span className={cn('min-w-0 text-[11px]', active ? 'font-medium text-text-primary' : complete ? 'text-text-secondary' : 'text-text-tertiary')}>
                {step}. {label}
              </span>
            </div>
          );
        })}
      </div>
      <p className="mt-1 text-[11px] text-text-secondary">
        {activeStep === 2 ? '正在等待服务端结果，请勿重复操作。' : (
          formType === 'scheduled_task_create' ? '尚未创建任务，请核对配置。' : '请核对要修改的任务配置。'
        )}
      </p>
    </div>
  );
}

function FormFields({
  fields,
  values,
  isVisible,
  onChange,
}: {
  fields: FormField[];
  values: Record<string, unknown>;
  isVisible: (field: FormField) => boolean;
  onChange: (name: string, value: unknown) => void;
}) {
  const renderField = (field: FormField) => {
    const value = formatFormValue(values[field.name]);
    const update = (next: unknown) => onChange(field.name, next);
    if (field.type === 'text') return <TextField field={field} value={value} onChange={update} />;
    if (field.type === 'textarea') return <TextareaField field={field} value={value} onChange={update} />;
    if (field.type === 'select') return <SelectField field={field} value={value} onChange={update} />;
    if (field.type === 'time' || field.type === 'datetime-local') return <TimeField field={field} value={value} onChange={update} />;
    if (field.type === 'number') return <NumberField field={field} value={value} onChange={update} />;
    if (field.type === 'checkbox_group') {
      const selected = Array.isArray(values[field.name]) ? values[field.name] as number[] : [];
      return <CheckboxGroupField field={field} value={selected} onChange={update} />;
    }
    return null;
  };

  return (
    <div className="space-y-3 px-4 py-3">
      <AnimatePresence mode="sync">
        {fields.map((field) => {
          if (field.type === 'hidden' || !isVisible(field)) return null;
          return (
            <m.div key={field.name} initial={{ opacity: 0, height: 0 }}
              animate={{ opacity: 1, height: 'auto' }} exit={{ opacity: 0, height: 0 }}
              transition={{ duration: 0.15 }}>
              {field.label && (
                <label className="mb-1 block text-xs font-medium text-text-secondary">
                  {field.label}{field.required && <span className="ml-0.5 text-red-500">*</span>}
                </label>
              )}
              {renderField(field)}
            </m.div>
          );
        })}
      </AnimatePresence>
    </div>
  );
}

const FormBlock = memo(function FormBlock(props: FormBlockProps) {
  const user = useAuthStore(state => state.user?.id);
  const org = useAuthStore(state => state.currentOrgId);
  const identity = [user, org, props.conversationId, props.messageId, props.form.form_id, props.form.form_type];
  return <FormInstance key={JSON.stringify(identity)} {...props} userId={user ?? null} orgId={org} />;
});

function FormInstance({ form, messageId, conversationId, userId, orgId }: FormBlockProps & RequestOwner) {
  // 初始化表单值
  const initialValues = useMemo(() => {
    const vals: Record<string, unknown> = {};
    for (const field of form.fields) {
      vals[field.name] = field.default_value ?? '';
    }
    return vals;
  }, [form.fields]);

  const [values, setValues] = useState<Record<string, unknown>>(initialValues);
  const { snapshot, unresolved, begin, check, checking, notice } = useFormReceipt(form, conversationId, messageId);
  const { status = 'open', next_form: nextForm, change_set_id: localChangeSetId, result_message: submittedMessage } = snapshot;
  const [validation, setFormError] = useState('');
  const formError = validation || snapshot.error_message;
  const submitted = status === 'submitted';
  const submitting = status === 'submitting';
  const cancelled = status === 'cancelled';
  const hasScheduledSkills = form.form_type.startsWith('scheduled_task_')
    && form.fields.some((field) => field.name === 'skills' && field.type === 'hidden');
  const selectedSkills = useMemo<ScheduledSkillChoice[]>(() => {
    if (!hasScheduledSkills || typeof values.skills !== 'string') return [];
    try {
      const selected: unknown = JSON.parse(values.skills);
      return Array.isArray(selected) ? selected.filter((item): item is ScheduledSkillChoice =>
        typeof item === 'object' && item !== null && typeof item.skill_id === 'string'
        && typeof item.revision === 'string') : [];
    } catch { return []; }
  }, [hasScheduledSkills, values.skills]);

  const replanChangeSet = useCallback(async (changeSet: ChangeSet): Promise<ChangeSet> => {
    const checkOwner = () => {
      const auth = useAuthStore.getState();
      if (!userId || !auth.isAuthenticated || userId !== auth.user?.id || orgId !== auth.currentOrgId
          || !matchesStoredOwner(userId, orgId)) {
        throw new Error('账号或组织已切换，请重新核对。');
      }
    };
    checkOwner();
    const operation = changeSet.operation === 'update' ? 'update' : 'create';
    const next = await scheduledTaskService.proposeChange({
      operation,
      ...(operation === 'update' ? { task_id: changeSet.resource_id } : {}),
      definition: changeSet.proposed_snapshot,
      idempotency_key: `chat-replan:${changeSet.id}:${changeSet.revision}`,
      message_id: messageId,
      conversation_id: conversationId,
      form_id: form.form_id,
    }, { userId, orgId });
    checkOwner();
    const store = useMessageStore.getState();
    const message = store.messages[conversationId]?.find((item) => item.id === messageId);
    if (message) {
      const content = applyFormSubmitResult(message.content, {
        formId: form.form_id,
        success: true,
        status: 'submitted',
        message: '已基于最新任务版本重新生成变更方案。',
        changeSetId: next.id,
        replanOf: changeSet.id,
      });
      if (content !== message.content) store.updateMessage(messageId, { content });
    } else {
      store.markForceRefresh(conversationId);
    }
    return next;
  }, [conversationId, form.form_id, messageId, userId, orgId]);

  const changeSetActionHandlers = useMemo(() => ({
    replan: replanChangeSet,
    resolve_conflict: replanChangeSet,
  }), [replanChangeSet]);

  const updateField = useCallback((name: string, value: unknown) => {
    setValues((prev) => ({ ...prev, [name]: value }));
    setFormError('');
  }, []);

  const handleSubmit = useCallback(() => {
    if (status !== 'open') return;
    const validationError = requiredFieldError(form.fields, values);
    if (validationError) {
      setFormError(validationError);
      return;
    }
    begin();
    setFormError('');

    window.dispatchEvent(
      new CustomEvent('chat:form-submit', {
        detail: {
          formType: form.form_type,
          formData: values,
          formId: form.form_id,
          messageId,
          conversationId,
          action: 'submit',
        },
      }),
    );
  }, [begin, conversationId, form.fields, form.form_id, form.form_type, messageId, status, values]);

  const handleCancel = useCallback(() => {
    if (status !== 'open') return;
    begin();
    window.dispatchEvent(
      new CustomEvent('chat:form-submit', {
        detail: {
          formType: form.form_type,
          formData: {},
          formId: form.form_id,
          messageId,
          conversationId,
          action: 'cancel',
        },
      }),
    );
  }, [begin, conversationId, form.form_id, form.form_type, messageId, status]);

  // 判断字段是否可见（visible_when 联动）
  const isFieldVisible = useCallback(
    (field: FormField) => isFormFieldVisible(field, values),
    [values],
  );

  const recovery = unresolved && (
    <div className="my-2 flex flex-wrap items-center gap-2 rounded-lg bg-hover p-3 text-sm">
      <span role="status" className="min-w-0 flex-1 text-text-secondary">
        {notice || (submitted ? '提交记录已收到，正在核对关联结果。' : '等待原表单结果，输入已保留。')}
      </span>
      <button type="button" disabled={checking} onClick={check}
        className="rounded-lg px-2 py-1 text-accent hover:bg-surface">
        {checking ? '核对中…' : '核对原记录'}
      </button>
    </div>
  );
  if (submitted && unresolved) return recovery;
  if (submitted || cancelled) {
    return (
      <>
        {!(submitted && localChangeSetId) && <m.div
          initial={{ opacity: 0, scale: 0.95 }}
          animate={{ opacity: 1, scale: 1 }}
          transition={SOFT_SPRING}
          className={cn(
            `my-2 ${MESSAGE_CONTENT_LAYOUT.fill} flex items-center gap-2 rounded-[var(--s-radius-card)] border p-3 text-sm`,
            submitted
              ? 'border-green-200 bg-green-50 text-green-700 dark:border-green-800 dark:bg-green-950/30 dark:text-green-300'
              : 'border-border-default bg-surface text-text-tertiary',
          )}
        >
          {submitted ? <CheckCircle2 size={16} /> : <X size={16} />}
          <span>{submitted
            ? (submittedMessage || `${form.title} — 已提交`)
            : (submittedMessage || `${form.title} — 已取消`)}</span>
        </m.div>}
        {localChangeSetId && (
          <ChangeSetCard changeSetId={localChangeSetId} fallbackTitle={form.title} actionHandlers={changeSetActionHandlers} />
        )}
        {nextForm && <FormBlock form={nextForm} messageId={messageId} conversationId={conversationId} />}
      </>
    );
  }

  return (
    <>
      {localChangeSetId && (
        <ChangeSetCard changeSetId={localChangeSetId} fallbackTitle={form.title} actionHandlers={changeSetActionHandlers} />
      )}
      {!localChangeSetId && values._submission_mode !== 'apply_if_allowed' && <ScheduledTaskWorkflowStage formType={form.form_type} status={status} />}
      <FormBlockContent form={form} submitting={submitting}
        onSubmit={handleSubmit} onCancel={handleCancel}
        fields={<fieldset className="min-w-0" disabled={submitting}><FormFields fields={form.fields} values={values}
          isVisible={isFieldVisible} onChange={updateField} />
          {hasScheduledSkills && <div className="px-4 pb-3"><ScheduledSkillPicker
            taskId={typeof values.task_id === 'string' ? values.task_id : undefined}
            selected={selectedSkills} disabled={submitting}
            onChange={(skills) => updateField('skills', JSON.stringify(skills.map(({ skill_id, revision }) => ({ skill_id, revision }))))}
          /></div>}</fieldset>} />
      {recovery}
      {formError && <p role="alert" className="mx-4 mt-2 text-xs text-red-600 dark:text-red-400">{formError}</p>}
    </>
  );
}

export default FormBlock;
