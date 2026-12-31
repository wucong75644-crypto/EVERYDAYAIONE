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

export function toolStepReceipt({
  business_facts: businessFacts, execution_status: executionStatus, status,
}: Pick<ToolStepPart, 'business_facts' | 'execution_status' | 'status'>, notStarted = false) {
  const business = businessFacts?.business_status;
  const stage = businessFacts?.submission_state;
  const restricted = businessFacts?.restricted === true;
  const pending = executionStatus === 'confirmation_required' || stage === 'confirmation_required';
  const isCancelled = executionStatus === 'cancelled' || business === 'cancelled' || status === 'cancelled';
  const undispatched = notStarted || executionStatus === 'not_started' || business === 'not_started' || businessFacts?.dispatch === 'not_started'
    || stage === 'not_dispatched' || stage === 'not_started' || stage === 'not_submitted';
  const unknown = !status || status === 'unknown';
  const allowDetails = !restricted && !pending && !undispatched && !unknown && status !== 'running';
  const receiptLabel = () => {
    if (restricted) return '无权查看';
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
    if (business && Object.hasOwn(businessLabels, business)) return businessLabels[business];
    return status === 'completed' ? '调用已返回' : '状态未知';
  };
  const receipt = receiptLabel();
  const successful = status === 'completed' && business === 'success' && !executionStatus
    && (!stage || stage === 'completed') && !undispatched && !restricted;
  const uncertain = unknown || restricted || executionStatus === 'uncertain' || business === 'unknown'
    || stage === 'uncertain' || stage === 'acceptance_unknown' || stage === 'outcome_unknown';
  const failed = status === 'error' || business === 'error' || business === 'timeout'
    || stage === 'not_accepted' || stage === 'failed';
  const partial = executionStatus === 'partial' || stage === 'partial' || business === 'partial'
    || businessFacts?.coverage === 'partial';
  const accepted = status === 'completed' && !uncertain && !failed && !pending && !isCancelled
    && !undispatched && !partial && (!business || business === 'waiting' || business === 'success')
    && (!stage || stage === 'accepted' || stage === 'submitted')
    && (executionStatus === 'accepted' || stage === 'accepted' || stage === 'submitted');
  return { receipt, successful, allowDetails, restricted, isCancelled, uncertain, failed, accepted, partial, pending };
}
