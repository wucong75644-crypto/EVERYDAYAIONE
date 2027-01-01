import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Message } from '../../../../types/message';
import MessageContentBlocks from '../MessageContentBlocks';
import { getTextContent, normalizeMessage } from '../../../../utils/messageUtils';
import { restoreToolSteps } from '../../../../utils/toolStepProjection';
import { scheduledTaskForm } from '../../../../test/fixtures/scheduledTaskForm';

afterEach(() => vi.unstubAllEnvs());

describe.each(['history', 'restored'])('projected step visibility in %s', source => {
  it('hides installation aliases while preserving ordinary tool names', () => {
    const alias = 'mcp_' + 'a'.repeat(40);
    draw(alias, ['completed']);
    expect(screen.getByText(/外部工具/)).toBeVisible();
    expect(document.body.textContent).not.toContain(alias);
    draw('mcp_test_lookup', ['completed']);
    expect(screen.getByText(/mcp_test_lookup/)).toBeVisible();
  });

  function draw(tool_name: string, statuses: string[]) {
    const message = normalizeMessage({
      id: 'projected', conversation_id: 'c1', role: 'assistant', status: 'completed',
      content: statuses.map(status => ({ type: 'tool_step', tool_name, tool_call_id: 'same',
        presentation: 'model_directed', status })),
    });
    if (source === 'restored') message.content = restoreToolSteps(message.content);
    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
  }

  it.each([['error', '失败'], ['cancelled', '已取消']])('keeps a single internal %s', (status, label) => {
    draw('start_task_execution', ['running', status]);
    expect(screen.getAllByText(label)).toHaveLength(1);
  });

  it('does not give a failed reuse the recovery label', () => {
    draw('read_task_text', ['running', 'error']);
    expect(screen.getByText('失败')).toBeInTheDocument();
    expect(screen.queryByText('查找与复用已有成果')).toBeNull();
  });

  it('ignores a superseded save error', () => {
    draw('save_task_text', ['error', 'completed']);
    expect(screen.queryByText(/保存状态尚未确认/)).toBeNull();
  });
});

describe('Internal content saving', () => {
  it.each([true, false])('keeps a recovered failure card hidden while streaming=%s', isStreaming => {
    const message = normalizeMessage({
      id: 'saved', conversation_id: 'c1', role: 'assistant', status: 'completed',
      content: [{ type: 'tool_step', tool_name: 'save_task_text', status: 'error',
        tool_call_id: 'first', output: 'CONTENT_PRESENTATION_ARGUMENTS_INVALID' },
      { type: 'text', text: '方案一与方案二的完整正文', content_artifact_id: 'saved-content' }],
    });
    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={isStreaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.getByText('方案一与方案二的完整正文')).toBeInTheDocument();
    expect(screen.queryByText(/保存规划草稿|CONTENT_PRESENTATION_ARGUMENTS_INVALID|保存状态尚未确认/)).not.toBeInTheDocument();
  });

  it.each([true, false])('preserves a readable final failure with existing notice=%s', hasNotice => {
    const message = normalizeMessage({
      id: 'unsaved', conversation_id: 'c1', role: 'assistant', status: 'completed',
      content: [{ type: 'tool_step', tool_name: 'save_task_text', status: 'error', tool_call_id: 'save' },
      { type: 'text', text: hasNotice ? '正文已保留，但尚未登记为可执行方案。' : '提示词正文',
        content_incomplete: hasNotice }],
    });
    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.queryByText(/保存规划草稿/)).not.toBeInTheDocument();
    if (hasNotice) {
      expect(screen.getByText('正文已保留，但尚未登记为可执行方案。')).toBeInTheDocument();
      expect(screen.queryByText(/保存状态尚未确认/)).not.toBeInTheDocument();
    } else {
      expect(screen.getByText(/保存状态尚未确认/)).toBeInTheDocument();
    }
  });
});

describe('Skill feedback', () => {
  it.each([true, false])('shows activated name and version while streaming=%s and after persistence', (isStreaming) => {
    vi.stubEnv('VITE_SKILL_UI_ENABLED', 'true');
    const message = normalizeMessage({
      id: 'skill-message', conversation_id: 'c1', role: 'assistant', status: 'completed',
      content: JSON.stringify([{ type: 'skill_step', step_id: 'manual-skill',
        status: 'completed', name: '订单摘要', revision: 'v2', body: '/private/nas/SKILL.md' }]),
    });
    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={isStreaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.getByText('已启用 Skill · 订单摘要 · v2')).toBeInTheDocument();
    expect(screen.queryByText(/private/)).not.toBeInTheDocument();
  });

  it('shows a readable failure and hides the feedback with UI flag off', () => {
    vi.stubEnv('VITE_SKILL_UI_ENABLED', 'true');
    const message = normalizeMessage({
      id: 'skill-failed', conversation_id: 'c1', role: 'assistant', status: 'completed',
      content: [{ type: 'skill_step', step_id: 'manual-skill', status: 'error',
        reason: '该 Skill 当前不可用或你暂无使用权限，请重新选择。' }],
    });
    const view = render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.getByText(/Skill 未启用 · 该 Skill 当前不可用/)).toBeInTheDocument();
    vi.stubEnv('VITE_SKILL_UI_ENABLED', 'false');
    view.rerender(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.queryByText(/Skill 未启用/)).not.toBeInTheDocument();
  });
});

vi.mock('../DiagramBlock', () => ({
  default: ({
    diagram,
    messageId,
  }: {
    diagram: { source: string };
    messageId: string;
  }) => (
    <div data-testid="diagram-dispatch">
      {messageId}:{diagram.source}
    </div>
  ),
}));

vi.mock('../SkillChatProposalCard', () => ({
  default: ({ proposalId, fallbackTitle, messageId, conversationId }: { proposalId: string; fallbackTitle?: string; messageId?: string; conversationId?: string }) => (
    <div data-testid="skill-proposal-card" data-source={messageId} data-conversation={conversationId}>{proposalId}:{fallbackTitle}</div>
  ),
}));

it.each([true, false])('renders the entire saved body alongside an image call when streaming=%s', isStreaming => {
  const savedBody = [
    '# 参考图判断\n\n- 产品摄影参考图',
    '# 方案1｜改换封面',
    '## 方案内容\n\n- 更换封面图案',
    '## 视觉设定\n\n- 哑光纸质',
    '## 参考图使用方式\n\n- 沿用原图的构图',
    '## 完整生图提示词\n\n改换封面。',
    '## 负面提示词\n\n说明：保留装订孔和原有材质。',
  ].join('\n\n');
  const message = normalizeMessage({
    id: 'saved-image-plan', conversation_id: 'c1', role: 'assistant', status: 'completed',
    content: JSON.stringify([
      { type: 'tool_step', tool_name: 'generate_image', tool_call_id: 'image', status: 'completed' },
      { type: 'text', text: savedBody, content_artifact_id: 'content-1' },
    ]),
  });
  render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={isStreaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
  for (const heading of ['参考图判断', '方案1｜改换封面', '方案内容', '视觉设定',
    '参考图使用方式', '完整生图提示词', '负面提示词']) {
    expect(screen.getAllByRole('heading', { name: heading })).toHaveLength(1);
  }
  expect(screen.getAllByText('说明：保留装订孔和原有材质。')).toHaveLength(1);
});

describe('MessageContentBlocks Skill proposals', () => {
  it('renders a proposal reference from persisted message JSON', () => {
    const message = normalizeMessage({
      id: 'proposal-message', conversation_id: 'proposal-conversation', role: 'assistant', status: 'completed',
      content: JSON.stringify([{
        type: 'skill_proposal', proposal_id: 'proposal-1', title: '商品图风格拆解',
      }]),
    });

    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);

    expect(screen.getByTestId('skill-proposal-card'))
      .toHaveTextContent('proposal-1:商品图风格拆解');
    expect(screen.getByTestId("skill-proposal-card")).toHaveAttribute("data-source", "proposal-message");
    expect(screen.getByTestId("skill-proposal-card")).toHaveAttribute("data-conversation", "proposal-conversation");
  });
});

describe('MessageContentBlocks structured diagrams', () => {
  it('shows the task form beside the completed tool step from persisted JSON', () => {
    const message = normalizeMessage({
      id: 'incident-message', conversation_id: 'incident-conversation', role: 'assistant', status: 'completed',
      content: JSON.stringify([
        { type: 'tool_step', tool_name: 'manage_scheduled_task', tool_call_id: 'incident-call', status: 'completed', output: '表单已展示' },
        scheduledTaskForm,
      ]),
    });
    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.getByText('补充任务信息')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '创建任务' })).toBeInTheDocument();
  });

  it('dispatches a diagram part through the dedicated structured renderer', async () => {
    const message: Message = {
      id: 'message-1',
      conversation_id: 'conversation-1',
      role: 'assistant',
      status: 'completed',
      created_at: '2026-07-18T00:00:00Z',
      content: [{
        type: 'diagram',
        format: 'mermaid',
        title: '订单流程',
        source: 'flowchart TD\nA-->B',
      }],
    };

    render(
      <MessageContentBlocks
        message={message}
        imageAssets={[]}
        fileBlocks={[]}
        isStreaming={false}
        isRegenerating={false}
        textContent=""
        onImageClick={vi.fn()}
      />,
    );

    expect(await screen.findByTestId('diagram-dispatch')).toHaveTextContent(
      'message-1:flowchart TD A-->B',
    );
  });

  it('renders a table part with its structured columns and rows', () => {
    const message: Message = {
      id: 'message-table',
      conversation_id: 'conversation-1',
      role: 'assistant',
      status: 'completed',
      created_at: '2026-07-18T00:00:00Z',
      content: [{
        type: 'table',
        title: '付款订单',
        columns: ['有效订单数', '有效金额'],
        rows: [{ '有效订单数': 128, '有效金额': 2260.5 }],
        cell_styles: [{ '有效金额': { color: 'blue', bold: true } }],
      }],
    };

    render(
      <MessageContentBlocks
        message={message}
        imageAssets={[]}
        fileBlocks={[]}
        isStreaming={false}
        isRegenerating={false}
        textContent=""
        onImageClick={vi.fn()}
      />,
    );

    expect(screen.getByRole('columnheader', { name: '有效订单数' })).toBeInTheDocument();
    expect(screen.getByText('128')).toBeInTheDocument();
    expect(screen.getByText('2,260.5').closest('[data-color]')).toHaveAttribute('data-color', 'blue');
    expect(screen.getByText('2,260.5').tagName).toBe('STRONG');
  });

  it('keeps the structured scheduled-task form but hides legacy duplicate confirmation copy', () => {
    const message: Message = {
      id: 'message-2',
      conversation_id: 'conversation-1',
      role: 'assistant',
      status: 'completed',
      created_at: '2026-07-18T00:00:00Z',
      content: [
        { type: 'text', text: '我来帮你创建每日付款订单汇报。' },
        {
          type: 'form',
          form_type: 'scheduled_task_confirm',
          form_id: 'confirm-1',
          title: '确认启用定时任务',
          fields: [],
        },
        {
          type: 'text',
          text: '配置表单已生成，任务尚未创建。\n\n任务预览：每天早上 8:30 汇总。\n\n请确认是否创建此定时任务？',
        },
      ],
    };

    render(
      <MessageContentBlocks
        message={message}
        imageAssets={[]}
        fileBlocks={[]}
        isStreaming={false}
        isRegenerating={false}
        textContent=""
        onImageClick={vi.fn()}
      />,
    );

    expect(screen.getByText('我来帮你创建每日付款订单汇报。')).toBeInTheDocument();
    expect(screen.getByText('确认启用定时任务')).toBeInTheDocument();
    expect(screen.queryByText(/配置表单已生成/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '展开确认原文' }));
    expect(screen.getByText(/配置表单已生成/)).toBeInTheDocument();
    expect(getTextContent(message)).toContain('请确认是否创建此定时任务？');
  });
});


it.each(['running', 'completed', 'cancelled', 'error'])('shows image tool step while status=%s', (status) => {
  const message = normalizeMessage({
    id: 'image-tools', conversation_id: 'c1', role: 'assistant', status: 'completed',
    content: [{ type: 'text', text: '方案1 · 星空音乐家' },
      { type: 'tool_step', tool_name: 'generate_image', tool_call_id: 'call1', status,
        output: 'private-task-id' }],
  });
  render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
  expect(screen.getByText('方案1 · 星空音乐家')).toBeInTheDocument();
  fireEvent.click(screen.getByText('生成图片'));
  expect(screen.queryByText('private-task-id')).not.toBeInTheDocument();
});

it('keeps unstructured legacy summaries intact', () => {
  const message = normalizeMessage({
    id: 'receipt', conversation_id: 'c1', role: 'assistant', status: 'completed',
    content: [{ type: 'text', text: '方案1 · 星空音乐家' },
      { type: 'tool_step', tool_name: 'generate_image', tool_call_id: 'call1', status: 'completed' },
      { type: 'text', text: '✅ 1张图片任务已全部提交成功！\n\n本次提交的任务：\n\n|任务ID|状态|\n|---|---|\n|private-task-id|排队中|\n\n说明：每张6积分' }],
  });
  render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
  expect(screen.getByText('方案1 · 星空音乐家')).toBeInTheDocument();
  expect(screen.getByText(/本次提交/)).toBeInTheDocument();
  expect(screen.getByText(/排队中/)).toBeInTheDocument();
  expect(screen.getByText(/private-task-id/)).toBeInTheDocument();
});

vi.mock('../TaskProgressCard', () => ({ default: ({ rootTaskId, messageId }: { rootTaskId: string; messageId: string }) =>
  <div data-testid="task-progress-source">{rootTaskId}:{messageId}</div> }));

describe('task progress discovery', () => {
  it('keeps persisted assistant markers out of the conversation body', () => {
    const root = '11111111-1111-4111-8111-111111111111';
    const message = normalizeMessage({ id: 'assistant-progress', conversation_id: 'c1', role: 'assistant', status: 'completed',
      content: JSON.stringify([{ type: 'task_progress', root_task_id: root, status: 'completed' }]) });
    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]} isStreaming={false}
      isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.queryByTestId('task-progress-source')).not.toBeInTheDocument();
  });
  it('does not display a progress marker uploaded as user content', () => {
    const message = normalizeMessage({ id: 'user-marker', conversation_id: 'c1', role: 'user', status: 'completed',
      content: [{ type: 'task_progress', root_task_id: '11111111-1111-4111-8111-111111111111' }] });
    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]} isStreaming={false}
      isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    expect(screen.queryByTestId('task-progress-source')).not.toBeInTheDocument();
  });
});


it.each([true, false])('keeps background source reads out of the message while streaming=%s', (isStreaming) => {
  const message = normalizeMessage({ id: 'source-read', conversation_id: 'c1', role: 'assistant', status: 'completed',
    content: [{ type: 'tool_step', tool_name: 'get_conversation_context', tool_call_id: 'read', status: 'completed',
      output: 'private source metadata' }, { type: 'text', text: '方案已准备好' }] });
  render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]} isStreaming={isStreaming}
    isRegenerating={false} textContent="方案已准备好" onImageClick={vi.fn()} />);
  expect(screen.queryByText(/get_conversation_context/)).not.toBeInTheDocument();
  expect(screen.queryByText(/private source metadata/)).not.toBeInTheDocument();
});

describe('Legacy receipt filtering requires a matching result', () => {
  it.each([
    ['generate_image', 'error', false],
    ['generate_image', 'error', true],
    ['generate_image', 'cancelled', false],
    ['generate_image', 'running', false],
    ['file_analyze', 'error', false],
    ['manage_scheduled_task', 'error', false],
  ] as const)('keeps ordinary text for %s status=%s with search=%s', async (name, status, search) => {
    const reply = name === 'manage_scheduled_task'
      ? '任务预览无法获取，未修改配置。'
      : '说明：当前只查看列名，没有开始生成图片。';
    const content = [
      ...(search ? [{ type: 'tool_step', tool_name: 'file_search', tool_call_id: 'search',
        status: 'completed', output: '已定位文件' }] : []),
      { type: 'tool_step', tool_name: name, tool_call_id: 'blocked', status, output: '本次未执行。' },
      { type: 'text', text: reply },
    ];
    const renderReply = (streaming: boolean, history = false) => {
      const message = normalizeMessage({
        id: 'ordinary', conversation_id: 'c1', role: 'assistant', status: streaming ? 'streaming' : 'completed',
        content: history ? JSON.stringify(content) : content,
      });
      return <MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
        isStreaming={streaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />;
    };
    const view = render(renderReply(true));
    expect(await screen.findByText(reply)).toBeInTheDocument();
    view.rerender(renderReply(false));
    expect(screen.getByText(reply)).toBeInTheDocument();
    view.unmount();
    render(renderReply(false, true));
    expect(screen.getByText(reply)).toBeInTheDocument();
    if (search && status === 'error') fireEvent.click(screen.getByRole('button', { name: /次工具调用/ }));
    if (status === 'error') expect(screen.getByText('失败')).toBeInTheDocument();
  });
});

describe('Request denial receipts', () => {
  it.each([true, false])('shows a non-start separately from execution failure, streaming=%s', streaming => {
    const content = [
      { type: 'tool_step', tool_name: 'generate_image', tool_call_id: 'denied', status: 'error',
        execution_status: 'not_started', output: '本次未执行。' },
      { type: 'tool_step', tool_name: 'file_search', tool_call_id: 'failed', status: 'error',
        output: '读取失败' },
      { type: 'text', text: '说明：本轮只查看资料，未生成图片。' },
    ];
    const message = normalizeMessage({
      id: 'decision', conversation_id: 'c1', role: 'assistant', status: streaming ? 'streaming' : 'completed',
      content: streaming ? content : JSON.stringify(content),
    });
    render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={streaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /次工具调用/ }));
    expect(screen.getByText('未执行')).toBeInTheDocument();
    expect(screen.getByText('失败')).toBeInTheDocument();
    expect(screen.getByText('说明：本轮只查看资料，未生成图片。')).toBeInTheDocument();
  });
});

describe('Tool execution receipts', () => {
  it.each([true, false])('shows explicit outcomes without a success or failure icon, streaming=%s', streaming => {
    const content = ['uncertain', 'partial', 'accepted', 'confirmation_required', 'cancelled'].map(execution_status => ({
      type: 'tool_step', tool_name: 'file_search', tool_call_id: execution_status, execution_status,
      status: execution_status === 'uncertain' ? 'error' : 'completed',
    }));
    const message = normalizeMessage({
      id: 'receipts', conversation_id: 'c1', role: 'assistant', status: streaming ? 'streaming' : 'completed',
      content: streaming ? content : JSON.stringify(content),
    });
    const { container } = render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={streaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /次工具调用/ }));
    for (const label of ['状态未知', '部分完成', '已受理', '待确认', '已取消']) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
    expect(screen.queryByText('失败')).toBeNull();
    expect(container.querySelector('.text-green-600, .text-red-500')).toBeNull();
  });
});

describe('Business facts at the chat boundary', () => {
  it.each([true, false])('same output with distinct receipts, streaming=%s', streaming => {
    const content = ['success', 'empty', 'plan', 'waiting', 'partial', 'timeout', 'error', 'unknown'].map(state => ({
      type: 'tool_step', tool_name: 'file_search', tool_call_id: state, output: '相同摘要',
      status: state === 'error' || state === 'timeout' ? 'error' : 'completed',
      business_facts: { business_status: state, coverage: 'unknown', dispatch: 'started' },
    }));
    const message = normalizeMessage({
      id: 'facts', conversation_id: 'c1', role: 'assistant', status: streaming ? 'streaming' : 'completed',
      content: streaming ? content : JSON.stringify(content),
    });
    const { container } = render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={streaming} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /次工具调用/ }));
    for (const label of ['查询为空', '仅提供计划', '等待处理', '部分完成', '执行超时', '失败', '状态未知']) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
    expect(container.querySelectorAll('.text-green-600')).toHaveLength(1);
  });
});

it.each([true, false])('preserves an ordinary quote after a form, streaming=%s', streaming => {
  const text = '任务预览：仅为引文，请保留原句。';
  const message = normalizeMessage({
    id: 'example', conversation_id: 'c1', role: 'assistant', status: 'completed',
    content: [
      { type: 'form', form_type: 'scheduled_task_confirm', form_id: 'old', title: '确认启用定时任务', fields: [] },
      { type: 'text', text },
    ],
  });
  expect(getTextContent(message)).toBe(text);
  const { container } = render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={streaming} isRegenerating={false} textContent={text} onImageClick={vi.fn()} />);
  expect(container.textContent).toContain(text);
});

it('keeps independent image receipts and repeated rows in two tables after a heading', () => {
  const table = '|方案|背景|\n|---|---|\n|二|浅灰色|\n|二|浅灰色|';
  const text = `说明：原始正文\n\n${table}\n\n${table}`;
  const message = normalizeMessage({
    id: 'm', conversation_id: 'c', role: 'assistant', status: 'completed',
    content: ['accepted', 'not_started'].map((execution_status, index) => ({
      type: 'tool_step', tool_name: 'generate_image', tool_call_id: index ? 'ab' : 'a',
      status: 'completed', execution_status, output: 'private',
      business_facts: { source_ref: index ? 'c' : 'bc', dispatch: index ? 'not_started' : 'started',
        coverage: 'unknown', business_status: index ? 'not_started' : 'waiting' },
    })),
  });
  message.content.push({ type: 'text', text });
  render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: /次工具调用/ }));
  fireEvent.click(screen.getByText('未执行'));
  expect(screen.queryByText('private')).toBeNull();
  expect(screen.getByText('已受理')).toBeVisible();
  expect(screen.getAllByRole('table')).toHaveLength(2);
  expect(screen.getAllByText('浅灰色')).toHaveLength(4);
  expect(getTextContent(message)).toContain(text);
});

it('keeps the chosen disclosure state as calls arrive, without swallowing reply text', () => {
  const step = (tool_call_id: string, status = 'completed') => ({
    type: 'tool_step', tool_name: 'file_search', tool_call_id, status,
  });
  const view = (done: boolean) => {
    const message = normalizeMessage({
      id: 'group', conversation_id: 'c1', role: 'assistant', status: done ? 'completed' : 'streaming',
      content: [step('a'), step('b', done ? 'completed' : 'running'),
        ...(done ? [step('c', 'error'), { type: 'text', text: '已找到表格' }, step('d'), step('e')] : [])],
    });
    return <MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming={!done} isRegenerating={false} textContent="" onImageClick={vi.fn()} />;
  };
  const { rerender } = render(view(false));
  const group = screen.getByRole('button', { name: /2 次工具调用.*正在查找文件/ });
  expect(group).toHaveAttribute('aria-expanded', 'false');
  fireEvent.click(group);
  rerender(view(true));
  expect(group).toHaveAttribute('aria-expanded', 'true');
  expect(group).toHaveTextContent('3 次工具调用');
  expect(screen.getByText('失败')).toBeVisible();
  fireEvent.click(group);
  expect(screen.queryByText('失败')).toBeNull();
  expect(group).toHaveTextContent('1 次调用失败');
  expect(screen.getByText('已找到表格')).toBeVisible();
  expect(screen.getByRole('button', { name: /2 次工具调用/ })).toHaveAttribute('aria-expanded', 'false');
});

it.each(['uncertain', 'acceptance_unknown', 'outcome_unknown'])('surfaces %s and rejection while folded', state => {
  const message = normalizeMessage({
    id: 'submission', conversation_id: 'c1', role: 'assistant', status: 'completed',
    content: [state, 'not_accepted'].map(submission_state => ({
      type: 'tool_step', tool_name: 'generate_image', tool_call_id: submission_state, status: 'completed',
      business_facts: { business_status: 'waiting', coverage: 'unknown', dispatch: 'started', submission_state },
    })),
  });
  render(<MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
    isStreaming={false} isRegenerating={false} textContent="" onImageClick={vi.fn()} />);
  const group = screen.getByRole('button', { name: /次工具调用/ });
  expect(group).toHaveTextContent('状态待核实');
  expect(group).toHaveTextContent('1 次调用失败');
});

it('updates the first action in place and keeps the chosen disclosure when calls arrive', () => {
  const view = (...statuses: string[]) => {
    const message = normalizeMessage({
      id: 'first', conversation_id: 'c', role: 'assistant', status: 'streaming',
      content: statuses.map((status, i) => ({
        type: 'tool_step', tool_name: 'file_search', tool_call_id: String(i), status,
        output: i === 0 ? '首项内容' : undefined,
      })),
    });
    return <MessageContentBlocks message={message} imageAssets={[]} fileBlocks={[]}
      isStreaming isRegenerating={false} textContent="" onImageClick={vi.fn()} />;
  };
  const { rerender } = render(view('running'));
  const summary = screen.getByRole('button', { name: /查找文件.*执行中/ });
  expect(summary).toHaveAttribute('aria-expanded', 'false');
  fireEvent.click(summary);
  expect(screen.queryByText('首项内容')).toBeNull();
  rerender(view('completed'));
  expect(screen.getByText('首项内容')).toBeVisible();
  rerender(view('completed', 'running'));
  expect(screen.getByRole('button', { name: /2 次工具调用/ })).toBe(summary);
  expect(summary).toHaveAttribute('aria-expanded', 'true');
  fireEvent.click(summary);
  rerender(view('completed', 'completed', 'error'));
  expect(summary).toHaveAttribute('aria-expanded', 'false');
  expect(summary).toHaveTextContent('3 次工具调用');
  expect(summary).toHaveTextContent('1 次调用失败');
  expect(screen.queryByText('首项内容')).toBeNull();
});
