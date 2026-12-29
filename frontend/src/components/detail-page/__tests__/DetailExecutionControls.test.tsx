import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { controlDetailExecution, detailHistory } from '../../../services/detailProject';
import type { DetailGroup } from '../../../types/detailPage';
import { DetailExecutionControls } from '../DetailExecutionControls';

vi.mock('../../../services/detailProject', () => ({
  controlDetailExecution: vi.fn(), detailHistory: vi.fn(),
}));

const group: DetailGroup = {
  plan_id: 'p', run_id: 'run', kind: 'main_images', count: 1, stage: 2, status: 'planning',
  tasks: [], items: [], execution_guard: {state: 'active', epoch: 1},
};
const props = {group, refresh: vi.fn(), readOnly: false, project: 'project'};

describe('详情页执行控制', () => {
  it('确认前不派发，操作携带当前批次和版本并刷新', async () => {
    render(<DetailExecutionControls {...props} />);
    fireEvent.click(screen.getByText('暂停本组'));
    expect(controlDetailExecution).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('确认暂停本组'));
    await waitFor(() => expect(props.refresh).toHaveBeenCalledOnce());
    expect(controlDetailExecution).toHaveBeenCalledWith('project','p',{
      run_id:'run', action:'pause', request_id:expect.any(String), expected_epoch:1,
    });
  });
  it('未知订单和已终止组不能恢复，历史按游标翻页', async () => {
    const {rerender} = render(<DetailExecutionControls {...props} group={{...group,
      execution_guard:{state:'manual',epoch:2,unresolved:true}}}/>);
    expect(screen.queryByText('恢复本组')).toBeNull();
    rerender(<DetailExecutionControls {...props} group={{...group,execution_guard:{state:'terminated',epoch:3}}}/>);
    expect(screen.queryByText('恢复本组')).toBeNull();
    expect(screen.queryByText('终止本组')).toBeNull();
    vi.mocked(detailHistory).mockResolvedValueOnce({items:[{ordinal:2}],total:2,next_before:2})
      .mockResolvedValueOnce({items:[{ordinal:1}],total:2,next_before:null});
    fireEvent.click(screen.getByText('恢复历史'));
    fireEvent.click(await screen.findByText('查看更早记录'));
    await screen.findByText(/#1 ·/);
    expect(detailHistory).toHaveBeenLastCalledWith('project','p','windows',2);
    expect(screen.queryByText('查看更早记录')).toBeNull();
  });
});
