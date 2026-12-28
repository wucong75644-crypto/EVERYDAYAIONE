import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { FormPart } from '../../../../types/message';
import FormBlock from '../FormBlock';
import { TableBlock } from '../TableBlock';
import { normalizeMessage } from '../../../../utils/messageUtils';
import { scheduledTaskForm } from '../../../../test/fixtures/scheduledTaskForm';
import scheduledTaskContentForm from '../../../../test/fixtures/scheduledTaskContentForm.json';
import type { ReactNode } from 'react';

// Protocol/field contract test: render content without the app's LazyMotion provider.
vi.mock('framer-motion', () => ({
  AnimatePresence: ({ children }: { children: ReactNode }) => children,
  m: { div: ({ children, className }: { children: ReactNode; className?: string }) => <div className={className}>{children}</div> },
}));

describe('structured message consumers', () => {
  it('keeps a missing frequency local, then submits the corrected schedule without losing input', async () => {
    const form = { ...scheduledTaskForm, fields: scheduledTaskForm.fields.map((field) => (
      field.name === 'schedule_type' ? { ...field, default_value: '' }
        : field.name === 'time_str' ? { ...field, default_value: '08:00' } : field
    )) };
    render(<FormBlock form={form} messageId="missing-frequency-submit" conversationId="c1" />);
    const listener = vi.fn();
    window.addEventListener('chat:form-submit', listener);
    try {
      fireEvent.click(screen.getByRole('button', { name: '创建任务' }));
      expect(listener).not.toHaveBeenCalled();
      expect(screen.getByRole('alert')).toHaveTextContent('请选择执行频率');
      expect(screen.getByRole('button', { name: '创建任务' })).toBeEnabled();
      expect(screen.getByRole('textbox')).toHaveValue('汇总A店昨天销售');
      fireEvent.change(screen.getByRole('combobox'), { target: { value: 'daily' } });
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: '创建任务' }));
      expect(listener).toHaveBeenCalledOnce();
      expect((listener.mock.calls[0][0] as CustomEvent).detail.formData).toMatchObject({
        schedule_type: 'daily', time_str: '08:00', prompt: '汇总A店昨天销售',
      });
    } finally { window.removeEventListener('chat:form-submit', listener); }
  });

  it('validates only visible required fields and leaves cancellation available', () => {
    const form = { ...scheduledTaskForm, fields: scheduledTaskForm.fields.map((field) => (
      field.name === 'schedule_type' ? { ...field, default_value: 'once' } : field
    )) };
    render(<FormBlock form={form} messageId="once-missing-date" conversationId="c1" />);
    const listener = vi.fn();
    window.addEventListener('chat:form-submit', listener);
    try {
      fireEvent.click(screen.getByRole('button', { name: '创建任务' }));
      expect(listener).not.toHaveBeenCalled();
      expect(screen.getByRole('alert')).toHaveTextContent('请填写执行日期和时间（北京时间）');
      expect(screen.getByRole('alert')).not.toHaveTextContent('请填写执行时间');
      fireEvent.click(screen.getByRole('button', { name: '取消' }));
      expect((listener.mock.calls[0][0] as CustomEvent).detail).toMatchObject({ action: 'cancel', formData: {} });
    } finally { window.removeEventListener('chat:form-submit', listener); }
  });

  it('shows backend-extracted business content after refresh and submits it without the creation command', async () => {
    const message = normalizeMessage({
      id: 'task-content-message', conversation_id: 'task-content-conversation', role: 'assistant',
      content: JSON.stringify([scheduledTaskContentForm]), status: 'completed',
    });
    const { container } = render(<FormBlock form={message.content[0] as FormPart}
      messageId={message.id} conversationId={message.conversation_id} />);
    expect(screen.getByDisplayValue('查询昨天的付款订单数按照平台划分')).toHaveValue('查询昨天的付款订单数按照平台划分');
    expect(screen.getByText(/你的原始要求：创建一个定时任务/)).toBeInTheDocument();
    const frequency = screen.getByRole('option', { name: '每天' }).closest('select')!;
    const notification = screen.getByRole('option', { name: '推送给我（网页）' }).closest('select')!;
    await waitFor(() => expect(notification).toBeVisible());
    expect(JSON.parse(notification.value)).toEqual({ type: 'web', user_id: 'u1' });
    expect(frequency).toHaveValue('');
    fireEvent.change(frequency, { target: { value: 'daily' } });
    fireEvent.change(container.querySelector('input[type="time"]')!, { target: { value: '08:00' } });
    const listener = vi.fn();
    window.addEventListener('chat:form-submit', listener);
    fireEvent.click(screen.getByRole('button', { name: '确认创建' }));
    expect(listener).toHaveBeenCalledOnce();
    expect((listener.mock.calls[0][0] as CustomEvent).detail.formData).toMatchObject({
      prompt: '查询昨天的付款订单数按照平台划分', schedule_type: 'daily', time_str: '08:00',
    });
    window.removeEventListener('chat:form-submit', listener);
  });

  it('does not visually default an unparsed schedule to the first option', () => {
    const form = { ...scheduledTaskForm, fields: scheduledTaskForm.fields.map((field) => (
      field.name === 'schedule_type' ? { ...field, default_value: '' } : field
    )) };
    render(<FormBlock form={form} messageId="missing-frequency" conversationId="conversation-1" />);
    expect(screen.getByRole('combobox')).toHaveValue('');
    expect(screen.getByRole('option', { name: '请选择' })).toHaveProperty('selected', true);
  });

  it('renders a persisted scheduled form after refresh and submits the visible schedule fields', () => {
    const message = normalizeMessage({
      id: 'message-date', conversation_id: 'conversation-date', role: 'assistant',
      content: JSON.stringify([scheduledTaskForm]), status: 'completed',
    });
    expect(message.content).toEqual([scheduledTaskForm]);
    const { container } = render(<FormBlock form={message.content[0] as FormPart}
      messageId={message.id} conversationId={message.conversation_id} />);
    expect(screen.getByText('补充任务信息')).toBeInTheDocument();
    expect(container.querySelector('input[type="time"]')).toBeInTheDocument();
    expect(container.querySelector('input[type="datetime-local"]')).toBeNull();
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'once' } });
    expect(container.querySelector('input[type="time"]')).toBeNull();
    const date = container.querySelector('input[type="datetime-local"]');
    expect(date).toBeInTheDocument();
    fireEvent.change(date!, { target: { value: '2099-10-01T09:00' } });
    const submit = vi.fn();
    window.addEventListener('chat:form-submit', submit);
    fireEvent.click(screen.getByRole('button', { name: '创建任务' }));
    expect(submit).toHaveBeenCalledOnce();
    expect((submit.mock.calls[0][0] as CustomEvent).detail.formData).toMatchObject({
      schedule_type: 'once', run_at: '2099-10-01T09:00', _submission_mode: 'apply_if_allowed',
    });
    window.removeEventListener('chat:form-submit', submit);
  });

  it('TableBlock renders structured and circular cells without crashing', () => {
    const circular: { self?: unknown } = {};
    circular.self = circular;

    render(
      <TableBlock
        columns={['object', 'circular', 'bigint']}
        rows={[{ object: { answer: 42 }, circular, bigint: 10n }]}
      />,
    );

    expect(screen.getByText('{"answer":42}')).toBeInTheDocument();
    expect(screen.getByText('[无法显示的结构化数据]')).toBeInTheDocument();
    expect(screen.getByText('10')).toBeInTheDocument();
    expect(document.body.textContent).not.toContain('[object Object]');
  });

  it('TableBlock formats numeric, empty and truncated data', () => {
    render(
      <TableBlock
        title="统计"
        columns={['integer', 'decimal', 'empty']}
        rows={[{ integer: 1000, decimal: 1.234567, empty: null }]}
        truncated
      />,
    );
    expect(screen.getByText('统计')).toBeInTheDocument();
    expect(screen.getByText('1,000')).toBeInTheDocument();
    expect(screen.getByText(/1\.2346/)).toBeInTheDocument();
    expect(screen.getByText(/预览前 1 行/)).toBeInTheDocument();
  });

  it('TableBlock detects numeric and non-numeric string columns', () => {
    const { container } = render(
      <TableBlock
        columns={['numeric', 'text', 'blank']}
        rows={[{ numeric: '12.5', text: 'abc', blank: '' }]}
      />,
    );
    const headers = container.querySelectorAll('th');
    expect(headers[0]).toHaveClass('text-right');
    expect(headers[1]).toHaveClass('text-left');
    expect(headers[2]).toHaveClass('text-left');
  });

  it('FormBlock rejects a malformed structured scalar default', () => {
    const form = {
      type: 'form',
      form_type: 'test',
      form_id: 'form-1',
      fields: [{
        type: 'text',
        name: 'title',
        label: '标题',
        default_value: { unsafe: true },
      }],
    } as unknown as FormPart;

    render(<FormBlock form={form} messageId="message-1" conversationId="conversation-1" />);

    expect(screen.getByRole('textbox')).toHaveValue('');
    expect(document.body.textContent).not.toContain('[object Object]');
  });

  it('FormBlock supports every field type and conditional visibility', () => {
    const form: FormPart = {
      type: 'form', form_type: 'schedule', form_id: 'form-all',
      title: '创建任务', description: '填写配置', submit_text: '保存', cancel_text: '放弃',
      fields: [
        { type: 'select', name: 'mode', label: '模式', default_value: 'daily', options: [
          { label: '每天', value: 'daily' }, { label: '每周', value: 'weekly' },
        ] },
        { type: 'text', name: 'name', label: '名称', required: true, placeholder: '任务名' },
        { type: 'textarea', name: 'note', label: '备注' },
        { type: 'time', name: 'time', label: '时间', default_value: '09:00' },
        { type: 'number', name: 'day', label: '日期', default_value: 1 },
        { type: 'checkbox_group', name: 'weeks', label: '星期', default_value: [1], options: [
          { label: '周一', value: '1' }, { label: '周二', value: '2' },
        ] },
        { type: 'text', name: 'weeklyName', label: '每周名称', visible_when: { field: 'mode', value: 'weekly' } },
        { type: 'hidden', name: 'token', label: '隐藏', default_value: 'secret' },
      ],
    };
    const { container } = render(<FormBlock form={form} messageId="message-1" conversationId="conversation-1" />);

    expect(screen.getByText('创建任务')).toBeInTheDocument();
    expect(screen.getByText('填写配置')).toBeInTheDocument();
    expect(screen.queryByText('每周名称')).toBeNull();
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'weekly' } });
    expect(screen.getByText('每周名称')).toBeInTheDocument();
    fireEvent.change(screen.getAllByRole('textbox')[0], { target: { value: '新任务' } });
    fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '12' } });
    fireEvent.click(screen.getByRole('button', { name: '周二' }));
    fireEvent.click(screen.getByRole('button', { name: '周一' }));
    expect(container.textContent).not.toContain('隐藏');
    expect(screen.getByRole('button', { name: '保存' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '放弃' })).toBeInTheDocument();
  });

  it('FormBlock submits current values and handles success', () => {
    const form: FormPart = {
      type: 'form', form_type: 'test', form_id: 'submit', title: '提交测试',
      fields: [{ type: 'text', name: 'name', label: '名称', default_value: 'old' }],
    };
    const submitListener = vi.fn();
    window.addEventListener('chat:form-submit', submitListener);
    render(<FormBlock form={form} messageId="message-1" conversationId="conversation-1" />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'new' } });
    fireEvent.click(screen.getByRole('button', { name: '确认' }));

    expect(submitListener).toHaveBeenCalled();
    const event = submitListener.mock.calls[0][0] as CustomEvent;
    expect(event.detail).toEqual({
      formType: 'test', formData: { name: 'new' }, formId: 'submit',
      messageId: 'message-1', conversationId: 'conversation-1', action: 'submit',
    });
    expect(screen.getByRole('button', { name: /等待结果/ })).toBeDisabled();
    fireEvent(window, new CustomEvent('chat:form-submit-result', { detail: {
      success: true, form_id: 'submit', message_id: 'message-1', conversation_id: 'conversation-1',
    } }));
    expect(screen.getByText(/已提交/)).toBeInTheDocument();
    window.removeEventListener('chat:form-submit', submitListener);
  });

  it('FormBlock renders a preflight confirmation form returned by the server', () => {
    const form: FormPart = {
      type: 'form', form_type: 'scheduled_task_create', form_id: 'preflight', title: '试跑', fields: [],
    };
    render(<FormBlock form={form} messageId="message-1" conversationId="conversation-1" />);
    expect(screen.getByText('1. 填写配置')).toBeInTheDocument();
    expect(screen.getByText(/尚未创建任务/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '确认' }));
    expect(screen.getByText('2. 等待结果')).toBeInTheDocument();
    fireEvent(window, new CustomEvent('chat:form-submit-result', { detail: {
      success: true,
      form_id: 'preflight', message_id: 'message-1', conversation_id: 'conversation-1',
      next_form: {
        type: 'form', form_type: 'scheduled_task_confirm', form_id: 'confirm',
        title: '确认启用定时任务',
        description: '步骤 3/4 · 预检已通过，正式任务仍未创建。',
        fields: [], submit_text: '确认启用', cancel_text: '取消',
      },
    } }));
    expect(screen.getByText(/正式任务仍未创建/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '确认启用' })).toBeInTheDocument();
  });

  it('FormBlock recovers from submit failure and supports cancellation', () => {
    const form: FormPart = {
      type: 'form', form_type: 'test', form_id: 'failure', title: '失败测试', fields: [],
    };
    const { rerender } = render(<FormBlock form={form} messageId="message-1" conversationId="conversation-1" />);
    fireEvent.click(screen.getByRole('button', { name: '确认' }));
    fireEvent(window, new CustomEvent('chat:form-submit-result', {
      detail: { success: false, message: '服务拒绝', form_id: 'failure', message_id: 'message-1', conversation_id: 'conversation-1' },
    }));
    expect(screen.getByText('服务拒绝')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '确认' })).toBeEnabled();

    rerender(<FormBlock form={{ ...form, form_id: 'cancel' }} messageId="message-1" conversationId="conversation-1" />);
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    fireEvent(window, new CustomEvent('chat:form-submit-result', { detail: {
      success: true, status: 'cancelled', form_id: 'cancel', message_id: 'message-1', conversation_id: 'conversation-1',
    } }));
    expect(screen.getByText(/已取消/)).toBeInTheDocument();
  });

  it('FormBlock ignores a result belonging to another form and renders persisted cancellation after refresh', () => {
    const form: FormPart = {
      type: 'form', form_type: 'test', form_id: 'persisted', title: '持久化测试', fields: [],
    };
    const { rerender } = render(<FormBlock form={form} messageId="message-1" conversationId="conversation-1" />);
    fireEvent.click(screen.getByRole('button', { name: '确认' }));
    fireEvent(window, new CustomEvent('chat:form-submit-result', { detail: {
      success: true, form_id: 'other-form', message_id: 'message-1', conversation_id: 'conversation-1',
    } }));
    expect(screen.getByRole('button', { name: /等待结果/ })).toBeDisabled();

    rerender(<FormBlock form={{ ...form, status: 'cancelled' }} messageId="message-1" conversationId="conversation-1" />);
    expect(screen.getByText('持久化测试 — 已取消')).toBeInTheDocument();
  });
});
