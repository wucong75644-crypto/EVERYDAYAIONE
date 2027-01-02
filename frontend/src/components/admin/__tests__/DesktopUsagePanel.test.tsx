import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { request } from '../../../services/api';
import { interval, summary, type ReceiptGroup } from '../../../services/desktopUsage';
import DesktopUsagePanel from '../DesktopUsagePanel';

vi.mock('../../../services/api', () => ({ request: vi.fn() }));
vi.mock('../../../services/org', () => ({ listMembers: async () => [{ user_id: 'a', nickname: 'Alice' }] }));

const row: ReceiptGroup = {
  user_id: 'a', alias: 'fast', model_id: 'qwen', phase: 'confirmed', requests: 2,
  credits: 1, prompt_tokens: 110, completion_tokens: 20, reasoning_tokens: null,
  cache_reported_requests: 1, cache_eligible_prompt_tokens: 100, cached_tokens: 75,
  cache_creation_input_tokens: null, bailian_cost_nano_cny: 5000000,
  bailian_baseline_nano_cny: 4000000, bailian_priced_requests: 2, kie_cost_micros: null,
  kie_baseline_micros: null, kie_priced_requests: 0,
};
const other = {
  ...row, user_id: 'b', alias: 'sonnet', model_id: 'claude', requests: 1,
  cache_eligible_prompt_tokens: 50, cached_tokens: 0, bailian_cost_nano_cny: null,
  bailian_baseline_nano_cny: null, bailian_priced_requests: 0, kie_cost_micros: 2000000,
  kie_baseline_micros: 3000000, kie_priced_requests: 1,
};

describe('小蓝成本', () => {
  it('按北京时间跨年统计近七个自然日', () => {
    const now = Date.parse('2027-01-02T16:03:00Z');
    expect(interval('今日',now).since).toBe('2027-01-02T16:00:00.000Z');
    expect(interval('本月',now).since).toBe('2026-12-31T16:00:00.000Z');
    expect(interval('近7天',now).since).toBe('2026-12-27T16:00:00.000Z');
  });
  it('按可测输入加权，明确零命中与缺失分开，两个币种不相加', () => {
    expect(summary([row,other])).toMatchObject({
      hits: '50.00%', coverage: '66.67%', savedKie: 1000000, savedCny: -1000000,
    });
    expect(summary([other]).hits).toBe('0.00%');
    expect(summary([{...row, cache_reported_requests: 0, cached_tokens: null,
      cache_eligible_prompt_tokens: null, bailian_priced_requests: 1}])).toMatchObject({
      hits: '—', coverage: '0.00%', savedCny: null, incomplete: true,
    });
  });
  it('排除非聊天、未确认订单，支持筛选、刷新和权限异常清空', async () => {
    vi.mocked(request).mockResolvedValueOnce({ data: [row,other,{ ...row, phase: 'unknown', model_id: 'pending' },
      { ...row, cache_reported_requests: null, model_id: 'image' }] }).mockRejectedValueOnce(new Error('403'));
    render(<DesktopUsagePanel orgId="org" userId="owner" />);
    expect(await screen.findByText('66.67%')).toBeTruthy();
    expect(request).toHaveBeenCalledWith(expect.objectContaining({
      url: '/org/desktop/usage', expectedOwner: {orgId:'org',userId:'owner'},
    }));
    expect(screen.getByRole('alert').textContent).toContain('负节省');
    expect(screen.queryByText('image')).toBeNull();
    expect(screen.queryByText('pending')).toBeNull();
    fireEvent.change(screen.getByLabelText('员工'),{target:{value:'a'}});
    expect(screen.queryByText('sonnet · claude')).toBeNull();
    fireEvent.change(screen.getByLabelText('模型'),{target:{value:'claude'}});
    expect(screen.getByText('没有匹配的订单。')).toBeTruthy();
    fireEvent.click(screen.getByText('刷新'));
    expect((await screen.findByRole('alert')).textContent).toContain('查询失败');
    expect(screen.queryByText('fast · qwen')).toBeNull();
  });
});
