import { lazy, Suspense, useState } from 'react';
import { toast } from 'react-hot-toast';
import { formatRelativeCN } from '../../../utils/formatRelativeCN';
import api from '../../../services/api';
import { useMessageStore, type Message } from '../../../stores/useMessageStore';
import { resolveImageOriginalUrl } from '../../../utils/messageUtils';
import type { FilePart, ImageAsset, ImagePart } from '../../../types/message';
import { FailedMediaPlaceholder } from '../media/MediaPlaceholder';
import FileCardList from '../media/FileCard';
import ChartBlock from './ChartBlock';
import EcomPlanBlock from './EcomPlanBlock';
import FormBlock from './FormBlock';
import InlineChartImage from './InlineChartImage';
import { AiGeneratedImage } from './MessageImageBlocks';
import { getImagePlaceholderSize } from '../../../utils/settingsStorage';
import LoadingPlaceholder from './LoadingPlaceholder';
import MarkdownRenderer from './MarkdownRenderer';
import { TableBlock } from './TableBlock';
import ThinkingBlock from './ThinkingBlock';
import ToolStepGroup from './ToolStepGroup';
import { needsDirectAction, taskStepPresentation, toolRuns } from './taskStepPresentation';
import ToolResultBlock from './ToolResultBlock';
import ToolStepCard from './ToolStepCard';
import ChangeSetCard from './ChangeSetCard';
import SkillDraftCard from './SkillDraftCard';
import SkillChatProposalCard from './SkillChatProposalCard';
import { MESSAGE_CONTENT_LAYOUT } from './messageContentLayout';
import { isSkillUiEnabled } from '../../../config/featureFlags';
import { skillVersion } from '../../../services/skills';
import { streamingTextDisplayBaseline } from '../../../utils/streamingTextDisplay';

const DiagramBlock = lazy(() => import('./DiagramBlock'));

interface MessageContentBlocksProps {
  message: Message;
  imageAssets: ImageAsset[];
  fileBlocks: FilePart[];
  isStreaming: boolean;
  isRegenerating: boolean;
  textContent: string;
  agentStepHint?: string;
  streamingThinking?: string;
  thinkingStartTime?: number;
  onTaskResume?: (messageId: string) => Promise<boolean>;
  onImageClick: (index?: number) => void;
  onRegenerateSingle?: (imageIndex: number) => void;
  animateInitialTail?: boolean;
}

// Only the complete, historical confirmation template has an equivalent form.
const legacyConfirmation = /^配置表单已生成，任务尚未创建。\n\n任务预览：[^\r\n]+\n\n请确认是否创建此定时任务？$/u;

function LegacyConfirmation({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false);
  return (
    <div>
      <button type="button" className="text-sm text-text-secondary" aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}>
        {expanded ? '收起确认原文' : '展开确认原文'}
      </button>
      {expanded && <MarkdownRenderer timingBody content={text} />}
    </div>
  );
}

export default function MessageContentBlocks({
  message,
  imageAssets,
  fileBlocks,
  isStreaming,
  isRegenerating,
  textContent,
  agentStepHint,
  streamingThinking,
  thinkingStartTime,
  onImageClick,
  onRegenerateSingle,
  animateInitialTail = false,
}: MessageContentBlocksProps) {
  const presentation = taskStepPresentation(message.content);
  const { steps, recovery, corrected } = presentation;
  const runs = toolRuns(message.content, presentation);
  const saveStatusUnconfirmed = !isStreaming && !isRegenerating
    && Array.from(steps.values()).some(part => part.tool_name === 'save_task_text' && ['error', 'cancelled'].includes(part.status))
    && !message.content.some(part => part.type === 'text'
      && (part.content_artifact_id || part.content_incomplete));
  const lastIndex = message.content.length - 1;
  const lastPart = message.content[lastIndex];
  const liveTextIndex = isStreaming && lastPart?.type === 'text' && !lastPart.content_artifact_id && !lastPart.content_delivery_id ? lastIndex : -1;
  const liveText = liveTextIndex >= 0 ? (lastPart as { text: string }).text : '';
  const liveBaseline = streamingTextDisplayBaseline(message.content, liveTextIndex);

  return (
    <div className={`${MESSAGE_CONTENT_LAYOUT.fill} space-y-1`}>
      {message.content.map((part, idx) => {
        // Progress remains persisted for recovery; the header owns its display.
        if (part.type === 'task_progress') return null;
        if (part.type === 'skill_step') {
          if (!isSkillUiEnabled()) return null;
          return (
            <div key={`skill-${part.step_id}`} role="status" className="py-1 text-xs text-text-tertiary">
              {part.status === 'completed'
                ? `已启用 Skill · ${part.name} · ${skillVersion(part.revision ?? '')}`
                : `Skill 未启用 · ${part.reason ?? '暂时无法启用，请稍后重试。'}`}
            </div>
          );
        }
        if (part.type === 'thinking') {
          const tp = part as { text?: string; duration_ms?: number };
          if (!tp.text && tp.duration_ms == null) return null;
          return (
            <div key={`thinking-${idx}`} className={MESSAGE_CONTENT_LAYOUT.compact}>
              <ThinkingBlock
                content={tp.text || ''}
                durationMs={tp.duration_ms}
              />
            </div>
          );
        }
        if (part.type === 'tool_step') {
          const run = runs.get(idx);
          if (!run) return null;
          const direct = needsDirectAction(steps.get(idx)!);
          const actionLabel = (index: number) => recovery.has(index) ? '查找与复用已有成果' : undefined;
          const cards = run.map(index => {
            const ts = steps.get(index)!;
            // Image slots own the preview. Raw generator diagnostics are not a user-facing result.
            const details = ts.tool_name === 'generate_image' ? undefined : ts;
            return (
              <div key={JSON.stringify([message.id, ts.tool_call_id, ts.tool_name, ts.business_facts?.source_ref, index])} className={MESSAGE_CONTENT_LAYOUT.compact}>
                <ToolStepCard
                  conflict={ts.projection_conflict}
                  errorCategory={ts.error_category}
                  corrected={corrected.get(ts)}
                  toolName={ts.tool_name || 'tool'}
                  initiallyExpanded={!direct && run.length === 1}
                  displayLabel={actionLabel(index)}
                  toolCallId={ts.tool_call_id || String(index)}
                  executionStatus={ts.execution_status}
                  businessFacts={ts.business_facts}
                  resultFiles={ts.result_files}
                  conversationId={message.conversation_id}
                  status={ts.status}
                  code={details?.code}
                  output={details?.output}
                  input={details?.input}
                  elapsedMs={ts.elapsed_ms}
                />
              </div>
            );
          });
          if (direct) return cards[0];
          return (
            <div key={JSON.stringify([message.id, 'tools', idx])} className={MESSAGE_CONTENT_LAYOUT.compact}>
              <ToolStepGroup corrected={corrected} firstLabel={actionLabel(idx)} steps={run.map(index => steps.get(index)!)}>
                {cards}
              </ToolStepGroup>
            </div>
          );
        }
        if (part.type === 'interrupt_marker') return null;
        if (part.type === 'text' && (part as { text: string }).text) {
          const rawText = (part as { text: string }).text;
          const previous = message.content[idx - 1];
          if (!isStreaming && !isRegenerating && message.status === 'completed' && message.role === 'assistant'
            && !part.content_artifact_id && !part.content_delivery_id && !part.content_incomplete
            && previous?.type === 'form' && previous.form_type === 'scheduled_task_confirm'
            && previous.fields?.length === 0 && legacyConfirmation.test(rawText)) {
            return <LegacyConfirmation key={`legacy-${previous.form_id}-${idx}`} text={rawText} />;
          }
          const text = rawText;
          if (!text) return null;
          if (part.content_delivery_id) {
            const baseline = streamingTextDisplayBaseline(message.content, idx);
            return <div key={part.content_delivery_id} data-quote-index={idx}><MarkdownRenderer timingBody content={text}
              isStreaming={isStreaming && part.content_incomplete === true}
              streamingSegment={`${message.id}:${part.content_delivery_id}`}
              streamingBaseline={baseline} animateInitial={animateInitialTail} /></div>;
          }
          if (idx === liveTextIndex) return null;
          return (
            <div key={idx} data-quote-index={idx}><MarkdownRenderer timingBody content={text} /></div>
          );
        }
        if (part.type === 'tool_result') {
          const tr = part as { tool_name: string; text: string; files?: Array<{ url: string; name: string; mime_type: string; size?: number }> };
          return (
            <ToolResultBlock
              key={idx}
              toolName={tr.tool_name}
              text={tr.text}
              files={tr.files}
            />
          );
        }
        if (part.type === 'image' && (part as { url?: string }).url) {
          const img = part as ImagePart;
          const originalUrl = resolveImageOriginalUrl(img) || img.url || '';
          if (!originalUrl) return null;
          const imgIndex = imageAssets.findIndex(asset => asset.sourceContentIndex === idx || asset.sourcePart === img);
          // Source identity also recognizes already-persisted show_image blocks.
          const existingImage = img.image_presentation === 'existing_image'
            || (typeof img.source_message_id === 'string' && Number.isInteger(img.source_content_index));
          if (existingImage) {
            const base = getImagePlaceholderSize('1:1').width;
            const ratio = img.width && img.height && img.width > 0 && img.height > 0 ? img.width / img.height : 1;
            const size = ratio >= 1 ? { width: base * ratio, height: base } : { width: base, height: base / ratio };
            return <AiGeneratedImage
              key={`${originalUrl}:${idx}`}
              imageAsset={imageAssets[imgIndex] || { originalUrl, sourcePart: img, sourceContentIndex: idx }}
              messageId={message.id}
              placeholderSize={size}
              isGenerating={false}
              onImageClick={() => onImageClick(imgIndex >= 0 ? imgIndex : 0)}
            />;
          }
          return (
            <InlineChartImage
              key={originalUrl}
              url={originalUrl}
              alt={img.alt || '生成的图表'}
              width={img.width}
              height={img.height}
              onClick={() => onImageClick(imgIndex >= 0 ? imgIndex : 0)}
            />
          );
        }
        if (part.type === 'image' && (part as { failed?: boolean }).failed) {
          const failedImg = part as {
            width?: number; height?: number; alt?: string;
            retry_context?: { task: string; image_urls: string[]; platform: string; style_directive: string };
          };
          const imageIdx = message.content
            .filter((p, i) => i < idx && p.type === 'image')
            .length;
          const ecomRetry = failedImg.retry_context ? async () => {
            try {
              const { data } = await api.post('/ecom-image/retry', {
                conversation_id: message.conversation_id,
                message_id: message.id,
                task: failedImg.retry_context!.task,
                image_urls: failedImg.retry_context!.image_urls,
                platform: failedImg.retry_context!.platform,
                style_directive: failedImg.retry_context!.style_directive,
                part_index: imageIdx,
              });
              if (data.success && data.image_url) {
                const newContent = [...message.content];
                newContent[idx] = {
                  type: 'image',
                  url: data.image_url,
                  width: failedImg.width || 800,
                  height: failedImg.height || 800,
                  alt: failedImg.alt || '',
                };
                useMessageStore.getState().updateMessage(message.id, { content: newContent });
                toast.success('图片重新生成成功');
              } else {
                toast.error(data.error || '重新生成失败');
              }
            } catch {
              toast.error('重新生成失败，请稍后再试');
            }
          } : undefined;
          const fallbackRetry = !ecomRetry && onRegenerateSingle
            ? () => onRegenerateSingle(imageIdx)
            : undefined;
          return (
            <div key={`failed-${idx}`} className="my-2">
              <FailedMediaPlaceholder
                type="image"
                width={failedImg.width || 280}
                height={failedImg.height || 280}
                retryLabel="重新生成"
                onRetry={ecomRetry || fallbackRetry}
              />
            </div>
          );
        }
        if (part.type === 'file') return null;
        if (part.type === 'chart') {
          const cp = part as import('../../../types/message').ChartPart;
          return (
            <div key={idx} className="my-3 group" style={{ maxWidth: '100%' }}>
              <ChartBlock
                option={cp.option}
                title={cp.title}
                spec_format={cp.spec_format}
                messageId={message.id}
              />
            </div>
          );
        }
        if (part.type === 'diagram') {
          return (
            <Suspense
              key={`diagram-${idx}`}
              fallback={<div className="my-3 p-4 text-sm text-text-disabled">关系图组件加载中...</div>}
            >
              <DiagramBlock diagram={part} messageId={message.id} />
            </Suspense>
          );
        }
        if (part.type === 'table') {
          const tp = part as import('../../../types/message').TablePart;
          return (
            <TableBlock
              key={idx}
              title={tp.title}
              columns={tp.columns}
              rows={tp.rows}
              truncated={tp.truncated}
              cell_styles={tp.cell_styles}
            />
          );
        }
        if (part.type === 'form') {
          const fp = part as import('../../../types/message').FormPart;
          return (
            <FormBlock
              key={fp.form_id}
              form={fp}
              messageId={message.id}
              conversationId={message.conversation_id}
            />
          );
        }
        if (part.type === 'changeset') {
          const reference = part as import('../../../types/message').ChangeSetPart;
          if (reference.resource_type === 'skill_draft') {
            return <SkillDraftCard key={JSON.stringify(['draft', message.conversation_id, message.id, reference.change_set_id, idx])} changeSetId={reference.change_set_id} fallbackTitle={reference.title} />;
          }
          return (
            <ChangeSetCard
              key={`changeset-${reference.change_set_id}-${idx}`}
              changeSetId={reference.change_set_id}
              fallbackTitle={reference.title}
              resourceType={reference.resource_type}
            />
          );
        }
        if (part.type === 'skill_proposal') {
          const proposal = part as import('../../../types/message').SkillProposalPart;
          return <SkillChatProposalCard key={JSON.stringify(['proposal', message.conversation_id, message.id, proposal.proposal_id, idx])}
            proposalId={proposal.proposal_id} fallbackTitle={proposal.title}
            conversationId={message.conversation_id}
            messageId={message.role === 'assistant' && message.status === 'completed' ? message.id : undefined} />;
        }
        if (part.type === 'ecom_plan') {
          const ep = part as import('../../../types/message').EcomPlanPart;
          return (
            <EcomPlanBlock
              key={`ecom-plan-${idx}`}
              plan={ep}
              onConfirm={(images) => {
                window.dispatchEvent(new CustomEvent('ecom:confirm-generate', {
                  detail: { images, conversationId: message.conversation_id },
                }));
              }}
            />
          );
        }
        return null;
      })}
      {/* A stable empty presenter survives tool steps before the next text delta. */}
      <MarkdownRenderer
        timingBody
        key="streaming-tail"
        content={liveText}
        isStreaming={isStreaming}
        streamingBaseline={liveBaseline}
        streamingSegment={`${message.id}:${liveTextIndex}`}
        animateInitial={animateInitialTail}
        className={liveTextIndex < 0 ? 'hidden' : undefined}
      />
      {message.status === 'interrupted' && (() => {
        const marker = message.content.find(
          (p) => p.type === 'interrupt_marker'
        ) as {
          interrupted_at?: string;
          reason?: 'user_cancel' | 'user_pause' | 'system_timeout' | 'network_error';
        } | undefined;
        if (!marker?.interrupted_at) return null;
        const ago = formatRelativeCN(marker.interrupted_at);
        return (
          <div
            className="mt-1 text-[10px] text-text-tertiary leading-none"
            data-testid="interrupt-hint"
          >
            {marker.reason === 'user_pause' ? '暂停于' : '停止于'} {ago}
          </div>
        );
      })()}
      {!isStreaming && fileBlocks.length > 0 && (
        <div className={`my-2 ${MESSAGE_CONTENT_LAYOUT.fill}`}>
          <FileCardList files={fileBlocks} />
        </div>
      )}
      {isStreaming && (() => {
        const lastBlock = message.content[message.content.length - 1];
        if (lastBlock?.type === 'text') return null;
        if (lastBlock?.type === 'thinking') return null;
        const committedLen = message.content
          .filter(p => p.type === 'thinking')
          .reduce((sum, p) => sum + ((p as { text?: string }).text?.length || 0), 0);
        const livePart = (streamingThinking || '').slice(committedLen);
        if (!livePart) return null;
        return (
          <ThinkingBlock
            content={livePart}
            isThinking
            thinkingStartTime={thinkingStartTime}
          />
        );
      })()}
      {!isStreaming && !isRegenerating && message.content.some(part => part.type === 'text'
        && part.content_delivery_id && part.content_incomplete && !part.content_artifact_id) && (
        <p role="status" className="text-sm text-text-secondary">
          已显示的内容尚未完整保存，暂不可用于生图。
        </p>
      )}
      {saveStatusUnconfirmed && (
        <p role="status" className="text-sm text-text-secondary">
          内容保存曾出现异常，保存状态尚未确认，请确认后再用于后续生成。
        </p>
      )}
      {(isStreaming || isRegenerating) && (
        <LoadingPlaceholder text={agentStepHint || (
          textContent ? 'AI 正在输出' : streamingThinking ? 'AI 正在思考' : 'AI 正在处理'
        )} />
      )}
    </div>
  );
}
