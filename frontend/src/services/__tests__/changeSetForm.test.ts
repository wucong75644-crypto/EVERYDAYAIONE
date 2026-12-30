import { describe, expect, it } from 'vitest';
import { buildScheduledTaskChangeRequest, isScheduledTaskChangeSetForm } from '../changeSetForm';

describe('changeSetForm', () => {
  const identity = { conversationId: 'conv-1', messageId: 'msg-1', formId: 'form-1' };

  it('builds a normalized create request with a stable idempotency key', () => {
    const formData = {
      name: '日报', prompt: '查询数据', schedule_type: 'daily', time_str: '09:00',
      weekdays: ['1', '3'], push_target: '{"type":"web"}',
    };
    const request = buildScheduledTaskChangeRequest('scheduled_task_create', formData, identity);

    expect(request.idempotency_key).toMatch(/^standalone-form:conv-1:msg-1:form-1:[a-f0-9]{8}$/);
    for (const key of ['conversation_id', 'message_id', 'form_id']) {
      expect(request).not.toHaveProperty(key);
    }
    expect(request.operation).toBe('create');
    expect(request.definition).toMatchObject({
      push_target: { type: 'web' }, weekdays: [1, 3], timezone: 'Asia/Shanghai',
    });
    expect(buildScheduledTaskChangeRequest('scheduled_task_create', formData, identity).idempotency_key)
      .toBe(request.idempotency_key);
  });

  it('keeps an update task id outside of its definition', () => {
    const request = buildScheduledTaskChangeRequest('scheduled_task_update', {
      task_id: 'task-1', name: '新日报', prompt: '查询数据', schedule_type: 'daily',
      time_str: '10:00', push_target: { type: 'web' },
    }, identity);

    const other = buildScheduledTaskChangeRequest('scheduled_task_update', {
      ...request.definition, task_id: 'task-2',
    }, identity);
    expect(other.definition).toEqual(request.definition);
    expect(other.idempotency_key).not.toBe(request.idempotency_key);
    expect(request.task_id).toBe('task-1');
    expect(request.definition).not.toHaveProperty('task_id');
  });

  it('recognizes only create and update form types', () => {
    expect(isScheduledTaskChangeSetForm('scheduled_task_create')).toBe(true);
    expect(isScheduledTaskChangeSetForm('scheduled_task_update')).toBe(true);
    expect(isScheduledTaskChangeSetForm('scheduled_task_confirm')).toBe(false);
  });
});
