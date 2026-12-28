import { act, fireEvent, render as renderComponent, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { LazyMotion, domAnimation } from 'framer-motion';
import ToolConfirmModal from '../ToolConfirmModal';

function render(ui: React.ReactElement) {
  return renderComponent(ui, {
    wrapper: ({ children }) => <LazyMotion features={domAnimation}>{children}</LazyMotion>,
  });
}

describe('ToolConfirmModal', () => {
  it('keeps the reviewed action and target visible without exposing the installation alias', async () => {
    const alias = 'mcp_' + 'f'.repeat(40);
    const onConfirm = vi.fn();
    render(<ToolConfirmModal onConfirm={onConfirm} onReject={vi.fn()} request={{
      toolCallId: 'original', toolName: alias, arguments: { target: 'B-106' },
      description: '向乙服务提交申请，费用未知', timeout: 60,
    }} />);
    await waitFor(() => expect(screen.getByText('外部工具')).toBeVisible());
    expect(screen.getByText('向乙服务提交申请，费用未知')).toBeVisible();
    expect(screen.getByText('B-106')).toBeVisible();
    expect(document.body.textContent).not.toContain(alias);
    fireEvent.click(screen.getByRole('button', { name: '确认执行' }));
    expect(onConfirm).toHaveBeenCalledWith('original');
  });

  it('renders nothing without an active request', () => {
    const { container } = render(
      <ToolConfirmModal request={null} onConfirm={vi.fn()} onReject={vi.fn()} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it('renders structured and circular arguments safely', () => {
    const circular: { self?: unknown } = {};
    circular.self = circular;

    render(
      <ToolConfirmModal
        request={{
          toolCallId: 'call-1',
          toolName: 'erp_execute',
          description: '确认更新',
          timeout: 60,
          arguments: { payload: { answer: 42 }, circular },
        }}
        onConfirm={vi.fn()}
        onReject={vi.fn()}
      />,
    );

    expect(screen.getByText('{"answer":42}')).toBeInTheDocument();
    expect(screen.getByText('[无法显示的结构化数据]')).toBeInTheDocument();
    expect(document.body.textContent).not.toContain('[object Object]');
  });

  it('submits only explicit decisions and never rejects on timeout', () => {
    vi.useFakeTimers();
    const onConfirm = vi.fn();
    const onReject = vi.fn();
    const request = {
      toolCallId: 'call-2', toolName: 'custom_tool', arguments: {},
      description: '', timeout: 2,
    };
    const { rerender } = render(
      <ToolConfirmModal request={request} onConfirm={onConfirm} onReject={onReject} />,
    );
    fireEvent.click(screen.getByRole('button', { name: '确认执行' }));
    expect(onConfirm).toHaveBeenCalledWith('call-2');
    fireEvent.click(screen.getByRole('button', { name: '拒绝' }));
    expect(onReject).toHaveBeenCalledWith('call-2');

    act(() => vi.advanceTimersByTime(2000));
    expect(onReject).toHaveBeenCalledWith('call-2');
    expect(onReject).toHaveBeenCalledTimes(1);
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('status')).toHaveTextContent('已到期');
    rerender(<ToolConfirmModal request={null} onConfirm={onConfirm} onReject={onReject} />);
    expect(screen.queryByText('写操作确认')).toBeNull();
    vi.useRealTimers();
  });
});

describe('Tool confirmation receipts', () => {
  const request = {
    toolCallId: 'original', toolName: 'example', timeout: 60,
    description: '账号:myaccount bearer testCred https://name:pass@example.org/path?a=secretExample',
    arguments: {
      operation: 'post', targets: ['targetA', 'targetB'], visibility: '公开', media: [{ role: 'cover' }],
      auth: { apiKey: 'secretExample', profiles: [{ access_token: 'secretExample' }] },
      amount: 960.25, account_id: 'myaccount', destination: 'https://example.org?value=secretExample',
    },
  };

  it('shows all effects while masking account and nested credentials', () => {
    render(<ToolConfirmModal request={request} onConfirm={vi.fn()} onReject={vi.fn()} />);
    const content = document.body.textContent;
    expect(content).toContain('960.25');
    expect(content).toContain('m••••unt');
    expect(content).toContain('targetB');
    expect(content).toContain('cover');
    expect(content).not.toMatch(/secretExample|myaccount|name:pass|testCred/);
    expect(document.activeElement).not.toBe(screen.getByRole('button', { name: '确认执行' }));
  });

  it.each([true, false])('retains unsent choice %s, and queries only the original request when uncertain', async choice => {
    const actions = { onConfirm: vi.fn(), onReject: vi.fn(), onQuery: vi.fn(), onDismiss: vi.fn(), onNext: vi.fn() };
    const { rerender } = render(<ToolConfirmModal {...actions} request={{ ...request, choice, status: 'unsent', queueSize: 2, queueIndex: 2 }} />);
    await waitFor(() => expect(screen.getByText(choice ? /确认未送出/ : /拒绝未送出/)).toBeVisible());
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(actions.onDismiss).not.toHaveBeenCalled();
    expect(screen.getByText('第 2 项，共 2 项')).toBeVisible();
    fireEvent.click(screen.getByText('下一项'));
    expect(actions.onNext).toHaveBeenCalledWith('original');
    rerender(<ToolConfirmModal {...actions} request={{ ...request, choice, status: 'checking', sent: true }} />);
    expect(screen.queryByText('确认执行')).toBeNull();
    fireEvent.click(screen.getByText('查询原请求'));
    expect(actions.onQuery).toHaveBeenCalledWith('original');
    rerender(<ToolConfirmModal {...actions} request={{ ...request, choice, status: 'conflict', approved: !choice }} />);
    expect(screen.getByText(choice ? /已记录拒绝/ : /已记录同意/)).toBeVisible();
    fireEvent.click(screen.getByText('关闭'));
    expect(actions.onDismiss).toHaveBeenCalledWith('original');
    expect(actions.onReject).not.toHaveBeenCalled();
    expect(actions.onConfirm).not.toHaveBeenCalled();
  });

  it('honors an elapsed server deadline even with a positive relative timeout', async () => {
    render(<ToolConfirmModal request={{ ...request, expiresAt: new Date(0).toISOString() }}
      onConfirm={vi.fn()} onReject={vi.fn()} />);
    expect(screen.queryByText('确认执行')).toBeNull();
    await waitFor(() => expect(screen.getByText(/已到期，决定未核实/)).toBeVisible());
  });
});

it('masks connection references in both labels and structured data, keeping media and audience intact', () => {
  const id = 'fabe7867-b5c1-4ffa-b728-08252f0fd456';
  const request = {
    toolCallId: 'sample', toolName: 'example', timeout: 30,
    description: 'connection_id=' + id + '，"connectionId": "' + id + '"，账号：exampleBrand',
    arguments: {
      connection_id: id,
      media: [{ connectionId: id, role: 'poster', version: 'draft-21', visibility: 'followers' }],
    },
  };
  render(<ToolConfirmModal request={request} onConfirm={vi.fn()} onReject={vi.fn()} />);
  const text = document.body.textContent || '';
  expect(text).not.toContain(id);
  expect(text).not.toContain('exampleBrand');
  expect(text.match(/f••••456/g)).toHaveLength(4);
  for (const key of ['poster', 'draft-21', 'followers']) expect(text).toContain(key);
});
