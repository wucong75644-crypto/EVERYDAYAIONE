import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import type { FormPart } from '../../../../types/message';
import FormBlock from '../FormBlock';
import { useAuthStore } from '../../../../stores/useAuthStore';
import { useMessageStore } from '../../../../stores/useMessageStore';
import * as messages from '../../../../services/message';
import api from '../../../../services/api';
import type { ChangeSet } from '../../../../types/changeset';
import ChangeSetCard from '../ChangeSetCard';
import { scheduledTaskService } from '../../../../services/scheduledTask';

// The app provides LazyMotion; these field-contract tests render without animation.
vi.mock('framer-motion', () => ({
  AnimatePresence: ({ children }: { children: ReactNode }) => children,
  m: { div: ({ children, className }: { children: ReactNode; className?: string }) => <div className={className}>{children}</div> },
}));

vi.mock('../ChangeSetCard', () => ({
  default: vi.fn(({ changeSetId }: { changeSetId: string }) => <div data-testid="changeset-card">ChangeSet:{changeSetId}</div>),
}));

describe('FormBlock ChangeSet association', () => {
  it('reuses the scheduled Skill picker and submits fixed identities only after confirmation', async () => {
    const options = vi.spyOn(scheduledTaskService, 'skillOptions').mockResolvedValue([
      { skill_id: 'report', revision: 'v1', name: '日报方法', description: '已审核的方法' },
    ]);
    const listener = vi.fn();
    window.addEventListener('chat:form-submit', listener);
    try {
      render(<FormBlock form={{ type: 'form', form_type: 'scheduled_task_create', form_id: 'skills-form',
        title: '配置任务', fields: [{ type: 'hidden', name: 'skills', label: '固定 Skill', default_value: '[]' }],
      }} messageId="ms" conversationId="cs" />);
      fireEvent.click(screen.getByRole('button', { name: '选择固定 Skill' }));
      fireEvent.click(await screen.findByRole('button', { name: '选择', exact: true }));
      expect(listener).not.toHaveBeenCalled();
      expect(screen.getByText('日报方法 · v1')).toBeVisible();
      fireEvent.click(screen.getByRole('button', { name: '确认', exact: true }));
      const event = listener.mock.calls[0][0] as CustomEvent;
      expect(JSON.parse(event.detail.formData.skills)).toEqual([{ skill_id: 'report', revision: 'v1' }]);
    } finally {
      options.mockRestore();
      window.removeEventListener('chat:form-submit', listener);
    }
  });
  it('keeps form input separate from the server-owned ChangeSet reference', () => {
    const form: FormPart = {
      type: 'form', form_type: 'scheduled_task_create', form_id: 'form-1',
      title: '配置任务', change_set_id: 'change-1',
      fields: [{ type: 'text', name: 'name', label: '名称', default_value: '草案' }],
    };
    const listener = vi.fn();
    window.addEventListener('chat:form-submit', listener);
    render(<FormBlock form={form} messageId="message-1" conversationId="conversation-1" />);

    expect(screen.getByTestId('changeset-card')).toHaveTextContent('ChangeSet:change-1');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '新草案' } });
    fireEvent.click(screen.getByRole('button', { name: '确认' }));

    const submitted = listener.mock.calls[0]?.[0] as CustomEvent;
    expect(submitted.detail).toMatchObject({
      formData: { name: '新草案' },
      formId: 'form-1',
      messageId: 'message-1',
      conversationId: 'conversation-1',
    });
    expect(submitted.detail).not.toHaveProperty('changeSetId');
    window.removeEventListener('chat:form-submit', listener);
  });
  it('uses the live card instead of the initial checking receipt after submission', () => {
    render(<FormBlock form={{
      type: 'form', form_type: 'scheduled_task_create', form_id: 'form-2', title: '创建任务',
      fields: [], status: 'submitted', change_set_id: 'change-2',
      result_message: '正在检查创建请求，结果将在卡片中更新。',
    }} messageId="m2" conversationId="c2" />);
    expect(screen.getByTestId('changeset-card')).toHaveTextContent('change-2');
    expect(screen.queryByText(/正在检查创建请求/)).not.toBeInTheDocument();
  });

});

it('submits the backend structured patch with its resolved ID and boolean marker', async () => {
  const { default: fixture } = await import('../../../../../../backend/tests/fixtures/scheduled_task_structured_form.json');
  const listener = vi.fn();
  window.addEventListener('chat:form-submit', listener);
  try {
    render(<FormBlock form={fixture as FormPart} messageId="m-patch" conversationId="c-patch" />);
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }));
    expect(listener).not.toHaveBeenCalled();
    expect(screen.getByText('请选择每周几')).toBeVisible();
    fireEvent.click(screen.getByText('周一'));
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }));
    const event = listener.mock.calls[0][0] as CustomEvent;
    expect(event.detail.formData).toEqual({
      task_id: 'task-a', schedule_type: 'weekly', weekdays: [1],
      _submission_mode: 'apply_if_allowed', _structured_input: true,
    });
  } finally {
    window.removeEventListener('chat:form-submit', listener);
  }
});

it.each(['confirm', 'cancel'])('waits for explicit %s on the complete backend creation form', async (action) => {
  const { default: fixture } = await import('../../../../../../backend/tests/fixtures/scheduled_task_creation_confirmation.json');
  const listener = vi.fn();
  window.addEventListener('chat:form-submit', listener);
  try {
    const { container } = render(<FormBlock form={fixture as FormPart} messageId="m-create" conversationId="c-create" />);
    expect(listener).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByDisplayValue(fixture.fields.find((f) => f.name === 'name')!.default_value as string)).toBeVisible());
    expect(container.querySelector('input[type="time"]')).toHaveValue('08:00');
    expect(screen.getByText(/尚未创建任务/)).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: action === 'confirm' ? '确认创建' : '取消' }));
    expect(listener).toHaveBeenCalledOnce();
    const detail = (listener.mock.calls[0][0] as CustomEvent).detail;
    if (action === 'cancel') expect(detail).toMatchObject({ action: 'cancel', formData: {} });
    else {
      expect(detail.formData).toMatchObject({ schedule_type: 'daily', time_str: '08:00', _structured_input: true });
      fireEvent.click(screen.getByRole('button', { name: /等待结果/ }));
      expect(listener).toHaveBeenCalledOnce();
    }
  } finally { window.removeEventListener('chat:form-submit', listener); }
});

describe('form recovery', () => {
  const form: FormPart = {
    type: 'form', form_type: 'scheduled_task_create', form_id: 'f', title: '编辑',
    fields: [{ type: 'text', name: 'name', label: '名称' }],
  };
  const identity = { message_id: 'm', conversation_id: 'c', form_id: 'f' };
  function reply(data: object) {
    fireEvent(window, new CustomEvent('chat:form-submit-result', { detail: { ...identity, ...data } }));
  }

  it.each([true, false])('reads only the original nested form after reconnect (owner changed %s)', async (changed) => {
    const state = useAuthStore.getState();
    const auth = vi.spyOn(useAuthStore, 'getState').mockReturnValue({
      ...state, user: { ...state.user, id: 'test-user' } as NonNullable<typeof state.user>, currentOrgId: 'test-org',
    });
    const getter = vi.spyOn(messages, 'getMessage').mockResolvedValue({
      id: 'm', role: 'assistant', conversation_id: 'c', content: [
        { ...form, form_id: 'parent', status: 'submitted',
          next_form: { ...form, status: 'submitted', change_set_id: 'original' } },
      ],
    });
    const send = vi.fn();
    window.addEventListener('chat:form-submit', send);
    try {
      render(<FormBlock form={form} messageId="m" conversationId="c" />);
      fireEvent.click(screen.getByRole('button', { name: '确认' }));
      await act(async () => {
        fireEvent(window, new Event('chat:forms-connected'));
        if (changed) auth.mockReturnValue({ ...state, currentOrgId: 'other-org' });
      });
      if (changed) expect(screen.queryByTestId('changeset-card')).toBeNull();
      else expect(await screen.findByTestId('changeset-card')).toHaveTextContent('original');
      expect(getter).toHaveBeenCalledWith('c', 'm', { userId: 'test-user', orgId: 'test-org' });
      expect(send).toHaveBeenCalledOnce();
    } finally {
      window.removeEventListener('chat:form-submit', send);
      getter.mockRestore();
      auth.mockRestore();
    }
  });

  it('unlocks local pending input when both history and the readback are open', async () => {
    const state = useAuthStore.getState();
    const auth = vi.spyOn(useAuthStore, 'getState').mockReturnValue({
      ...state, user: { ...state.user, id: 'test-user' } as NonNullable<typeof state.user>, currentOrgId: 'test-org',
    });
    const record = {
      id: 'm', conversation_id: 'c', role: 'assistant' as const,
      content: [{ ...form, status: 'open' as const }], status: 'completed' as const, created_at: '2026-12-12',
    };
    const store = vi.spyOn(useMessageStore, 'getState').mockReturnValue({
      ...useMessageStore.getState(), messages: { c: [record] }, updateMessage: vi.fn(),
    });
    const getter = vi.spyOn(messages, 'getMessage').mockResolvedValue(record);
    try {
      render(<FormBlock form={form} messageId="m" conversationId="c" />);
      fireEvent.change(screen.getByRole('textbox'), { target: { value: '输入留存' } });
      fireEvent.click(screen.getByRole('button', { name: '取消' }));
      expect(screen.getByRole('textbox')).toBeDisabled();
      fireEvent(window, new Event('chat:forms-connected'));
      await waitFor(() => expect(screen.getByRole('textbox')).toBeEnabled());
      expect(screen.getByRole('textbox')).toHaveValue('输入留存');
    } finally {
      getter.mockRestore();
      store.mockRestore();
      auth.mockRestore();
    }
  });

  it('does not let a late error or duplicate approval overwrite the original draft', () => {
    render(<FormBlock form={form} messageId="m" conversationId="c" />);
    reply({ success: true, status: 'submitted', change_set_id: 'original' });
    reply({ success: false, status: 'open', message: 'old error' });
    reply({ success: true, status: 'submitted', change_set_id: 'different' });
    expect(screen.getByTestId('changeset-card')).toHaveTextContent('original');
    expect(screen.queryByText('old error')).toBeNull();
  });

  it('keeps an unknown approval locked and resets the draft on a different form', () => {
    const { rerender } = render(<FormBlock form={form} messageId="m" conversationId="c" />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '旧输入' } });
    reply({ success: false, status: 'submitting', message: '处理中' });
    expect(screen.getByRole('textbox')).toBeDisabled();
    expect(screen.getByText('取消').closest('button')).toBeDisabled();
    reply({ success: true, status: 'submitted' });
    expect(screen.getByText('核对原记录')).toBeInTheDocument();
    expect(screen.queryByText(/已提交/)).toBeNull();
    rerender(<FormBlock form={{ ...form, form_id: 'next' }} messageId="m" conversationId="c" />);
    reply({ success: true, status: 'cancelled' });
    expect(screen.getByRole('textbox')).toHaveValue('');
  });
});

it.each(['before', 'during', 'same'])('guards the chat replan owner (%s)', async phase => {
  const original = useAuthStore.getState();
  const adapter = api.defaults.adapter;
  const refresh = vi.spyOn(useMessageStore.getState(), 'markForceRefresh');
  const send = vi.fn(async config => {
    if (phase === 'during') localStorage.setItem('current_org_id', 'other');
    return { config, data: { data: { id: 'new' } } };
  });
  api.defaults.adapter = send;
  useAuthStore.setState({
    user: { id: 'alice' } as NonNullable<typeof original.user>, currentOrgId: 'home', isAuthenticated: true,
  });
  localStorage.setItem('user', JSON.stringify({ id: 'alice' }));
  localStorage.setItem('current_org_id', 'home');
  const form: FormPart = {
    type: 'form', form_type: 'scheduled_task_create', form_id: 'f', fields: [],
    status: 'submitted', change_set_id: 'old',
  };
  const view = render(<FormBlock form={form} messageId="m" conversationId="c" />);
  try {
    const handler = vi.mocked(ChangeSetCard).mock.calls.at(-1)![0].actionHandlers!.replan!;
    if (phase === 'before') localStorage.setItem('user', JSON.stringify({ id: 'bob' }));
    const result = handler({ id: 'old', revision: 1, operation: 'create', proposed_snapshot: {} } as ChangeSet);
    if (phase === 'same') {
      await expect(result).resolves.toEqual({ id: 'new' });
      expect(refresh).toHaveBeenCalledWith('c');
    } else {
      await expect(result).rejects.toThrow();
      expect(refresh).not.toHaveBeenCalled();
    }
    if (phase === 'before') expect(send).not.toHaveBeenCalled();
    else expect(send.mock.calls[0][0].expectedOwner).toEqual({ userId: 'alice', orgId: 'home' });
  } finally {
    view.unmount();
    api.defaults.adapter = adapter;
    refresh.mockRestore();
    useAuthStore.setState(original);
    localStorage.clear();
  }
});
