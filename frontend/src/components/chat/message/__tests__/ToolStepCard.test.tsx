/**
 * ToolStepCard 组件单元测试
 *
 * 覆盖：3 种状态渲染、折叠展开、code/output 展示、工具名映射、耗时格式化
 */

import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import ToolStepCard from '../ToolStepCard';

describe('ToolStepCard', () => {
  const baseProps = {
    toolName: 'web_search',
    toolCallId: 'tc_1',
    status: 'completed' as const,
    output: '找到3条结果',
    elapsedMs: 1500,
  };

  describe('状态渲染', () => {
    it.each(['code', 'input'])('待确认终态不展示流式合并残留的 %s', (field) => {
      const props = { ...baseProps, [field]: 'sensitive' };
      const { rerender } = render(<ToolStepCard {...props} status="running" />);
      rerender(<ToolStepCard {...props} status="error" executionStatus="confirmation_required" output="请确认" />);
      fireEvent.click(screen.getByRole('button'));
      expect(screen.getByText('待确认')).toBeDefined();
      expect(screen.queryByText('请确认')).toBeNull();
      expect(screen.queryByText('sensitive')).toBeNull();
    });

    it('未确认启动时只显示准备中', () => {
      render(<ToolStepCard {...baseProps} status="running" notStarted />);
      expect(screen.getByText('准备中')).toBeDefined();
      expect(screen.queryByText('执行中')).toBeNull();
    });

    it('running 状态显示"执行中"', () => {
      render(<ToolStepCard {...baseProps} status="running" />);
      expect(screen.getByText('执行中')).toBeDefined();
    });

    it('completed 状态显示耗时', () => {
      render(<ToolStepCard {...baseProps} status="completed" elapsedMs={2300} />);
      expect(screen.getByText('2.3s')).toBeDefined();
    });

    it('使用统一的紧凑宽度契约，而不是随工具名称伸缩', () => {
      const { container } = render(
        <ToolStepCard {...baseProps} toolName="a_very_long_tool_name_that_must_not_resize_the_card" />,
      );
      expect(container.firstElementChild).toHaveClass('w-full', 'min-w-0');
      expect(container.firstElementChild).not.toHaveClass('max-w-md');
    });

    it('error 状态显示"失败"', () => {
      render(<ToolStepCard {...baseProps} status="error" />);
      expect(screen.getByText('失败')).toBeDefined();
    });

    it('保留后端的正文引用错误，不替换成通用参数错误', () => {
      const output = '重新读取当前目录，使用选定条目的当前版本。（CONTENT_OBJECT_UNAVAILABLE_OR_CHANGED）';
      const { rerender } = render(
        <ToolStepCard toolName="code_execute" toolCallId="source-error" status="error" output={output} />,
      );
      fireEvent.click(screen.getByRole('button'));
      expect(screen.getByText(output)).toBeDefined();
      expect(screen.queryByText('工具参数未通过校验。')).toBeNull();
      // 同一已保存消息再次渲染，错误原因仍在。
      rerender(<ToolStepCard toolName="code_execute" toolCallId="source-error" status="error" output={output} />);
      expect(screen.getByText(output)).toBeDefined();
    });

    it('cancelled 状态显示"已取消"', () => {
      render(<ToolStepCard {...baseProps} status="cancelled" output={undefined} input='{"x":1}' />);
      expect(screen.getByText('已取消')).toBeDefined();
    });

    it('cancelled 状态无 output 时展开显示"已取消"', () => {
      render(<ToolStepCard {...baseProps} status="cancelled" output={undefined} input='{"x":1}' />);
      fireEvent.click(screen.getByRole('button'));
      expect(screen.getByText('已取消（结果不可用）')).toBeDefined();
    });

    it('毫秒级耗时显示 ms 单位', () => {
      render(<ToolStepCard {...baseProps} elapsedMs={500} />);
      expect(screen.getByText('500ms')).toBeDefined();
    });
  });

  describe('折叠展开', () => {
    it('completed 状态默认折叠，点击展开显示 output', () => {
      render(<ToolStepCard {...baseProps} />);
      // 默认折叠，output 不可见
      expect(screen.queryByText('找到3条结果')).toBeNull();

      // 点击展开
      fireEvent.click(screen.getByRole('button'));
      expect(screen.getByText('找到3条结果')).toBeDefined();
    });

    it('running 状态不可展开', () => {
      render(<ToolStepCard {...baseProps} status="running" output="进行中" />);
      fireEvent.click(screen.getByRole('button'));
      expect(screen.queryByText('进行中')).toBeNull();
    });

    it('无 output 时不可展开', () => {
      render(<ToolStepCard {...baseProps} output={undefined} />);
      fireEvent.click(screen.getByRole('button'));
      expect(screen.queryByText('Input')).toBeNull();
    });
  });

  describe('code_execute 展示', () => {
    it('展开后显示 Input 和 Result', () => {
      render(
        <ToolStepCard
          toolName="code_execute"
          toolCallId="tc_2"
          status="completed"
          code="import pandas as pd\ndf = pd.read_csv('data.csv')"
          output="处理了120条数据"
          elapsedMs={5100}
        />,
      );
      // 展开
      fireEvent.click(screen.getByRole('button'));
      expect(screen.getByText('Input')).toBeDefined();
      expect(screen.getByText('Result')).toBeDefined();
      expect(screen.getByText('处理了120条数据')).toBeDefined();
    });

    it('code_execute 使用 💻 图标', () => {
      const { container } = render(
        <ToolStepCard toolName="code_execute" toolCallId="tc_3" status="running" />,
      );
      expect(container.textContent).toContain('💻');
    });
  });

  describe('工具名映射', () => {
    it('erp_trade_query 显示"查询订单信息"（去掉"正在"前缀）', () => {
      render(<ToolStepCard toolName="erp_trade_query" toolCallId="tc_4" status="completed" elapsedMs={1000} />);
      expect(screen.getByText('查询订单信息')).toBeDefined();
    });

    it('未知工具名显示 "执行 {toolName}"', () => {
      render(<ToolStepCard toolName="unknown_tool" toolCallId="tc_5" status="completed" elapsedMs={100} />);
      expect(screen.getByText('执行 unknown_tool')).toBeDefined();
    });

    it('非 code_execute 使用 🔧 图标', () => {
      const { container } = render(
        <ToolStepCard toolName="web_search" toolCallId="tc_6" status="running" />,
      );
      expect(container.textContent).toContain('🔧');
    });
  });
});

it('removes even expanded previews on revocation, including stale code and output', () => {
  const props = { toolName: 'code_execute', toolCallId: 'a', status: 'completed' as const,
    code: 'private-code', input: 'private-input', output: 'private-output' };
  const view = render(<ToolStepCard {...props} />);
  fireEvent.click(screen.getByRole('button'));
  expect(screen.getByText('private-output')).toBeVisible();
  view.rerender(<ToolStepCard {...props} businessFacts={{
    restricted: true, business_status: 'unknown', dispatch: 'unknown', coverage: 'unknown',
  }} />);
  expect(screen.getByText('无权查看')).toBeVisible();
  fireEvent.click(screen.getByRole('button'));
  expect(screen.queryByText(/private-/)).toBeNull();
});

it('keeps an explicit cancellation ahead of stale running and missing status neutral', () => {
  const props = { toolName: 'file_search', toolCallId: 'b' };
  const view = render(<ToolStepCard {...props} />);
  expect(screen.getByText('状态未知')).toBeVisible();
  view.rerender(<ToolStepCard {...props} executionStatus="cancelled" status="running" />);
  expect(screen.getByText('已取消')).toBeVisible();
  expect(screen.queryByText('执行中')).toBeNull();
});

it('does not reveal undispatched previews even when the invocation says completed', () => {
  render(<ToolStepCard toolName="file_search" toolCallId="a" status="completed"
    executionStatus="not_started" input="private-input" output="private-result" />);
  fireEvent.click(screen.getByText('未执行'));
  expect(screen.queryByText(/private-/)).toBeNull();
});
