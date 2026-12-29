import { publicToolName } from '../../../constants/placeholder';
import { useEffect, useState } from 'react';
import { AlertTriangle } from 'lucide-react';
import Modal from '../../common/Modal';
import { Button } from '../../ui/Button';
import { formatDisplayValue } from '../../../utils/displayValue';
import { redactConfirmationArguments, redactConfirmationText } from '../../../utils/confirmationDisplay';

const TOOL_LABELS: Record<string, string> = {
  erp_execute: 'ERP 写操作',
  trigger_erp_sync: 'ERP 数据同步',
  file_delete: '文件删除',
  generate_image: '按选定方案生成图片',
};

export interface ToolConfirmRequest {
  toolCallId: string;
  taskId?: string;
  conversationId?: string;
  toolName: string;
  arguments: Record<string, unknown>;
  description: string;
  timeout: number;
  expiresAt?: string;
  status?: 'pending' | 'unsent' | 'checking' | 'unconfirmed' | 'expired' | 'recorded' | 'conflict';
  choice?: boolean;
  sent?: boolean;
  approved?: boolean;
  queueSize?: number;
  queueIndex?: number;
}

interface ToolConfirmModalProps {
  request: ToolConfirmRequest | null;
  onConfirm: (toolCallId: string) => void;
  onReject: (toolCallId: string) => void;
  onQuery?: (toolCallId: string) => void;
  onDismiss?: (toolCallId: string) => void;
  onNext?: (toolCallId: string) => void;
}

export default function ToolConfirmModal({ request, ...actions }: ToolConfirmModalProps) {
  if (!request) return null;
  // A new request must reset focus, scroll and the legacy relative timer.
  return <Confirmation key={JSON.stringify([request.conversationId, request.taskId, request.toolCallId])} request={request} {...actions} />;
}

function Confirmation({
  request, onConfirm, onReject, onQuery, onDismiss, onNext,
}: ToolConfirmModalProps & { request: ToolConfirmRequest }) {
  const { toolCallId: id, status = 'pending', choice, approved, queueSize = 1 } = request;
  const [now, setNow] = useState(Date.now);
  const [legacyEnd] = useState(() => Date.now() + request.timeout * 1000);
  const end = request.expiresAt ? Date.parse(request.expiresAt) : legacyEnd;
  const seconds = Math.ceil((end - now) / 1000);
  const expired = status === 'expired' || !(seconds > 0);
  const recorded = (status === 'recorded' || status === 'conflict') && typeof approved === 'boolean';
  const canAnswer = !expired && (status === 'pending' || status === 'unsent');

  useEffect(() => {
    if (expired || recorded) return;
    const timer = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(timer);
  }, [expired, recorded]);

  function answer(approve: boolean) {
    if (canAnswer && Date.now() < end) (approve ? onConfirm : onReject)(id);
  }

  const label = TOOL_LABELS[request.toolName] || redactConfirmationText(publicToolName(request.toolName));
  const entries = Object.entries(redactConfirmationArguments(request.arguments));
  const choiceLabel = choice === true ? '确认' : choice === false ? '拒绝' : '决定';
  const canDismiss = !canAnswer && !!onDismiss;

  function message() {
    if (recorded) {
      const prefix = status === 'conflict' ? '决定冲突，以原记录为准。' : '';
      return prefix + (approved ? '已记录同意，执行结果请查看任务。' : '已记录拒绝。');
    }
    if (expired) return '已到期，决定未核实。';
    if (status === 'checking') return request.sent ? choiceLabel + '已发送，等待核实。' : '正在核对原请求。';
    if (status === 'unsent') return choiceLabel + '未送出，请重新选择。';
    if (!canAnswer) return '暂时无法核实决定，请查询原请求。';
    return '';
  }

  return (
    <Modal
      isOpen title={request.toolName === 'generate_image' ? '确认生图方案和费用' : '写操作确认'}
      onClose={() => { if (canDismiss) onDismiss(id); }}
      closeOnOverlay={false} closeOnEsc={canDismiss} showCloseButton={false}
      footer={
        <div className="space-y-3">
          <p role="status" className="empty:hidden text-sm text-text-secondary">{message()}</p>
          <div className="flex flex-wrap items-center justify-end gap-2">
            {!recorded && !expired && (
              <span className="mr-auto text-xs text-text-secondary">{seconds} 秒后到期</span>
            )}
            {canAnswer ? (
              <>
                <Button variant="secondary" onClick={() => answer(false)}>拒绝</Button>
                <Button variant="accent" onClick={() => answer(true)}>确认执行</Button>
              </>
            ) : (
              <>
                {canDismiss && <Button variant="secondary" onClick={() => onDismiss(id)}>关闭</Button>}
                {!recorded && onQuery && (
                  <Button variant="accent" onClick={() => onQuery(id)}>查询原请求</Button>
                )}
              </>
            )}
          </div>
        </div>
      }
    >
      {queueSize > 1 && onNext && (
        <div className="mb-3 flex items-center justify-between text-sm text-text-secondary">
          <span>第 {request.queueIndex ?? 1} 项，共 {queueSize} 项</span>
          <Button variant="secondary" size="sm" onClick={() => onNext(id)}>下一项</Button>
        </div>
      )}
      <div className="flex items-start gap-3 [overflow-wrap:anywhere]">
        <AlertTriangle aria-hidden className="h-5 w-5 shrink-0 text-warning" />
        <div className="min-w-0">
          <p className="font-medium text-text-primary">{label}</p>
          {request.taskId && (
            <p className="mt-1 text-xs text-text-secondary">
              {request.conversationId && '会话 …' + request.conversationId.slice(-6) + ' · '}
              任务 …{request.taskId.slice(-6)}
            </p>
          )}
          {request.description && (
            <p className="mt-1 whitespace-pre-wrap text-sm text-text-secondary">
              {redactConfirmationText(request.description)}
            </p>
          )}
        </div>
      </div>
      {entries.length > 0 && (
        <dl className="mt-4 space-y-3 rounded-lg bg-hover p-3 text-sm [overflow-wrap:anywhere]">
          {entries.map(([key, value]) => (
            <div key={key}>
              <dt className="text-xs text-text-secondary">{key}</dt>
              <dd className="mt-1 whitespace-pre-wrap text-text-primary">
                {formatDisplayValue(value) || '（空）'}
              </dd>
            </div>
          ))}
        </dl>
      )}
    </Modal>
  );
}
