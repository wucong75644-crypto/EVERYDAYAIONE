import { toolStepState } from '../../../utils/toolStepState';
import { getToolCallText } from '../../../constants/placeholder';
import type { ToolStepPart } from '../../../types/message';

const receiptLabels: Partial<Record<NonNullable<ToolStepPart['execution_status']>, string>> = {
  not_started: '未执行',
  uncertain: '状态未知',
  partial: '部分完成',
  accepted: '已受理',
  confirmation_required: '待确认',
  cancelled: '已取消',
};

const businessLabels: Partial<Record<NonNullable<ToolStepPart['business_facts']>['business_status'], string>> = {
  success: '已完成',
  error: '失败',
  empty: '查询为空',
  partial: '部分完成',
  waiting: '等待处理',
  timeout: '执行超时',
  plan: '仅提供计划',
  unknown: '状态未知',
  not_started: '未执行',
  cancelled: '已取消',
};

/** 获取工具显示名（去掉"正在"前缀，保留动作） */
export function getToolLabel(toolName: string): string {
  const raw = getToolCallText(toolName);
  // "正在查询订单信息" → "查询订单信息"
  return raw.replace(/^正在/, '');
}

export function toolStepReceipt(step: Parameters<typeof toolStepState>[0], notStarted = false) {
  const { status, execution_status: executionStatus } = step;
  const state = toolStepState(step, notStarted);
  const { business, stage, restricted, pending, isCancelled, undispatched, unknown, conflict } = state;
  const allowDetails = !restricted && !conflict && !pending && !undispatched && !unknown && status !== 'running';
  const receiptLabel = () => {
    if (restricted) return '无权查看';
    if (conflict) return '状态待核实';
    if (isCancelled && (stage === 'accepted' || stage === 'submitted')) return '已停止等待，操作已受理';
    if (isCancelled && (stage === 'acceptance_unknown' || stage === 'outcome_unknown' || stage === 'uncertain')) {
      return '已停止等待，结果待核实';
    }
    if (isCancelled) return '已取消';
    if (pending) return '待确认';
    if (executionStatus === 'uncertain' || stage === 'uncertain'
        || stage === 'acceptance_unknown' || stage === 'outcome_unknown') return '状态未知';
    if (undispatched) return status === 'running' && !executionStatus && !business ? '准备中' : '未执行';
    if (stage === 'not_accepted') return '未受理';
    if (stage === 'failed') return '失败';
    if (stage === 'partial') return '部分完成';
    if (business === 'error' || business === 'timeout' || business === 'plan') return businessLabels[business];
    if (executionStatus && Object.hasOwn(receiptLabels, executionStatus)) return receiptLabels[executionStatus];
    if (business === 'partial' || business === 'unknown') return businessLabels[business];
    if (stage === 'accepted' || stage === 'submitted') return '已受理';
    if (status === 'error') return '失败';
    if (unknown) return '状态未知';
    if (status === 'running') return '执行中';
    if (state.partial && business === 'success') return '部分完成';
    if (business && Object.hasOwn(businessLabels, business)) return businessLabels[business];
    return status === 'completed' ? '调用已返回' : '状态未知';
  };
  const receipt = receiptLabel();
  return { ...state, receipt, allowDetails };
}
