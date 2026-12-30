import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import MessageItem from '../MessageItem';
import * as exporter from '../../../../utils/tableExport';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function openMenu(...blocks: string[]) {
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
  render(<MessageItem message={{
    id: 'message', conversation_id: 'conversation', role: 'assistant', status: 'completed', created_at: '2026-01-01',
    content: [{ type: 'tool_step', tool_name: 'search', tool_call_id: 'a', status: 'completed' },
      ...blocks.map(text => ({ type: 'text' as const, text }))],
  }} />);
  fireEvent.click(screen.getByTitle('更多'));
}

const table = '|项目|值|\n|---|---|\n|同文|1|';

it('does not offer export for fenced code and ordinary pipe lines', () => {
  openMenu('~~~md\n' + table + '\n~~~', '|非表格|');
  expect(screen.queryAllByRole('table')).toHaveLength(0);
  expect(document.querySelector('pre')?.textContent).toContain(table);
  expect(screen.queryByText('导出表格')).toBeNull();
});

it.each(['csv', 'excel'])('exports independent blocks with every header in %s', async format => {
  const csv = vi.spyOn(exporter, 'exportToCsv').mockImplementation(() => {});
  const excel = vi.spyOn(exporter, 'exportToExcel').mockResolvedValue();
  openMenu('```md\n' + table, table, table, '名称 | 价格\n--- | ---\n苹果 | 5');
  expect(screen.getAllByRole('table')).toHaveLength(3);
  fireEvent.click(screen.getByText('导出表格'));
  if (format === 'csv') fireEvent.click(screen.getByText('CSV (.csv)'));
  fireEvent.click(screen.getByText('导出'));
  await waitFor(() => expect(screen.queryByPlaceholderText('文件名')).toBeNull());
  expect((format === 'csv' ? csv : excel).mock.calls[0][0]).toEqual([
    ['项目', '值'], ['同文', '1'], ['项目', '值'], ['同文', '1'], ['名称', '价格'], ['苹果', '5'],
  ]);
});
