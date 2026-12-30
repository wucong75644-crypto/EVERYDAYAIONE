import { Fragment } from 'react';
import type { ImageAsset, Message } from '../../../stores/useMessageStore';
import type { FilePart } from '../../../types/message';
import LoadingPlaceholder from './LoadingPlaceholder';
import { useState } from 'react';
import MarkdownRenderer from './MarkdownRenderer';
import { streamingTextDisplayBaseline } from '../../../utils/streamingTextDisplay';
import MessageContentBlocks from './MessageContentBlocks';
import ThinkingBlock from './ThinkingBlock';
import { MESSAGE_CONTENT_LAYOUT } from './messageContentLayout';

interface BubbleTextInfo {
  text: string;
  hasAnimation: boolean;
}

interface MessageBubbleContentProps {
  message: Message;
  isUser: boolean;
  hasMultiBlocks: boolean;
  imageAssets: ImageAsset[];
  fileBlocks: FilePart[];
  isStreaming: boolean;
  isRegenerating: boolean;
  textContent: string;
  thinkingContent?: string;
  hasImage: boolean;
  hasVideo: boolean;
  hasFiles: boolean;
  isErrorMessage: boolean;
  suggestions?: string[];
  bubbleTextInfo: BubbleTextInfo | null;
  agentStepHint?: string;
  streamingThinking?: string;
  thinkingStartTime?: number;
  onTaskResume?: (messageId: string) => Promise<boolean>;
  onImageClick: (index?: number) => void;
  onRegenerateSingle?: (imageIndex: number) => void;
}

export default function MessageBubbleContent({
  message,
  isUser,
  hasMultiBlocks,
  imageAssets,
  fileBlocks,
  isStreaming,
  isRegenerating,
  textContent,
  thinkingContent,
  hasImage,
  hasVideo,
  hasFiles,
  isErrorMessage,
  suggestions,
  bubbleTextInfo,
  agentStepHint,
  streamingThinking,
  thinkingStartTime,
  onImageClick,
  onTaskResume,
  onRegenerateSingle,
}: MessageBubbleContentProps) {
  const thinkingFromContent = !hasMultiBlocks
    ? message.content.find(p => p.type === 'thinking') as import('../../../types/message').ThinkingPart | undefined
    : undefined;
  const thinkingText = streamingThinking || thinkingFromContent?.text || thinkingContent || '';
  const thinkingDurationMs = thinkingFromContent?.duration_ms;
  const isThinkingNow = !!(isStreaming && !thinkingFromContent && !textContent && thinkingText);
  const shouldShowSingleThinking = !isUser
    && !hasMultiBlocks
    && (thinkingText || isThinkingNow || thinkingDurationMs != null);
  const loadingText = agentStepHint || (isThinkingNow ? 'AI 正在思考' : 'AI 正在处理');
  const showPlainMarkdown = !isUser && !hasMultiBlocks && !bubbleTextInfo && !isErrorMessage;
  const [observed, setObserved] = useState({
    id: message.id, streaming: isStreaming, content: message.content, animateInitialTail: false,
  });
  if (observed.id !== message.id || observed.content !== message.content || observed.streaming !== isStreaming) {
    const previousTail = observed.content[message.content.length - 1];
    // Preserve the live boundary when React batches plain text -> tool -> text.
    setObserved({
      id: message.id, streaming: isStreaming, content: message.content,
      animateInitialTail: observed.id === message.id && observed.streaming && isStreaming
        && (previousTail?.type !== 'text' || !previousTail.text),
    });
  }

  return (
    <>
      {shouldShowSingleThinking && (
        <div className={MESSAGE_CONTENT_LAYOUT.compact}>
          <ThinkingBlock
            content={thinkingText}
            isThinking={isThinkingNow}
            thinkingStartTime={thinkingStartTime}
            durationMs={thinkingDurationMs}
          />
        </div>
      )}

      <div className={isUser ? 'text-[15px] leading-relaxed whitespace-pre-wrap' : ''}>
        {((isRegenerating || isStreaming) && !textContent && !hasMultiBlocks) ? (
          <LoadingPlaceholder text={loadingText} />
        ) : (!isUser && !textContent && !hasImage && !hasVideo && !hasFiles && !hasMultiBlocks && !isErrorMessage && !isStreaming && !isRegenerating && !(suggestions && suggestions.length > 0)) ? (
          <span className="text-text-disabled text-sm italic">已取消，点击「重新生成」重试</span>
        ) : bubbleTextInfo ? (
          bubbleTextInfo.hasAnimation ? (
            <LoadingPlaceholder text={bubbleTextInfo.text} />
          ) : (
            <span>{bubbleTextInfo.text}</span>
          )
        ) : isErrorMessage && !hasMultiBlocks ? (
          <span className="text-[15px]">{textContent || 'Error occurred'}</span>
        ) : isUser ? (
          Array.isArray(message.content) ? message.content.map((part, index, parts) =>
            part.type === 'text' && part.text ? <Fragment key={index}>
              <span data-quote-index={index}>{part.text}</span>
              {parts.slice(index + 1).some(p => p.type === 'text' && p.text) && '\n\n'}
            </Fragment> : null) : textContent
        ) : hasMultiBlocks ? (
          <MessageContentBlocks
            message={message}
            onTaskResume={onTaskResume}
            imageAssets={imageAssets}
            fileBlocks={fileBlocks}
            isStreaming={isStreaming}
            isRegenerating={isRegenerating}
            textContent={textContent}
            agentStepHint={agentStepHint}
            streamingThinking={streamingThinking}
            thinkingStartTime={thinkingStartTime}
            onImageClick={onImageClick}
            onRegenerateSingle={onRegenerateSingle}
            animateInitialTail={observed.animateInitialTail}
          />
        ) : null}
        {/* Keep the presenter mounted through the empty live placeholder. */}
        {showPlainMarkdown && <div data-quote-index={Array.isArray(message.content) ? message.content.findIndex(part => part.type === 'text' && part.text) : undefined}><MarkdownRenderer
          timingBody
          content={textContent}
          isStreaming={isStreaming}
          streamingBaseline={streamingTextDisplayBaseline(message.content)}
        /></div>}
      </div>

      {!isUser && (isStreaming || isRegenerating) && textContent && !hasMultiBlocks && (
        <div className="mt-1.5">
          <LoadingPlaceholder text={agentStepHint || 'AI 正在输出'} />
        </div>
      )}
    </>
  );
}
