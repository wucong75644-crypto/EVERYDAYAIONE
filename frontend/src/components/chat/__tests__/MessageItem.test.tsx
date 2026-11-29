/**
 * MessageItem 单元测试（回调稳定性）
 *
 * 测试覆盖：
 * 1. handleImageClick useCallback 合并逻辑正确
 * 2. handleRegenerateSingle useCallback 正确绑定 message.id
 * 3. handleRegenerate useCallback 正确绑定 message.id
 * 4. 回调引用在 message 不变时保持稳定
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import MessageItem from '../message/MessageItem';
import type { Message } from '../../../stores/useMessageStore';

// ============================================================
// Mock 配置
// ============================================================

// 捕获 MessageMedia 接收到的 props
let capturedMediaProps: Record<string, unknown> = {};

vi.mock('../message/MessageMedia', () => ({
  default: (props: Record<string, unknown>) => {
    capturedMediaProps = props;
    return <div data-testid="message-media" />;
  },
}));

vi.mock('../message/MessageActions', () => ({
  default: () => <div data-testid="message-actions" />,
}));

vi.mock('../modals/DeleteMessageModal', () => ({
  default: () => null,
}));

vi.mock('../media/ImagePreviewModal', () => ({
  default: () => null,
}));

// 捕获 FailedMediaPlaceholder 渲染（电商图模式 failed ImagePart 测试用）
let capturedFailedPlaceholderProps: Record<string, unknown> | null = null;
vi.mock('../media/MediaPlaceholder', () => ({
  FailedMediaPlaceholder: (props: Record<string, unknown>) => {
    capturedFailedPlaceholderProps = props;
    return <div data-testid="failed-media-placeholder" />;
  },
}));

vi.mock('../../../services/api', () => ({
  default: { post: vi.fn() },
}));

vi.mock('../message/LoadingPlaceholder', () => ({
  default: ({ text }: { text: string }) => <span>{text}</span>,
}));

vi.mock('../../../utils/settingsStorage', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../../utils/settingsStorage')>(),
  getSavedSettings: () => ({
    image: { aspectRatio: '1:1' },
    video: { aspectRatio: 'landscape' },
  }),
}));

vi.mock('../../../hooks/useModalAnimation', () => ({
  useModalAnimation: () => ({
    isOpen: false,
    isClosing: false,
    open: vi.fn(),
    close: vi.fn(),
  }),
}));

vi.mock('../../../hooks/useMessageAnimation', () => ({
  useMessageAnimation: () => ({
    entryAnimationClass: '',
    deleteAnimationClass: '',
  }),
}));

const mockUpdateMessage = vi.fn();
vi.mock('../../../stores/useMessageStore', async () => ({
  useMessageStore: { getState: () => ({ updateMessage: mockUpdateMessage }) },
  getTextContent: (msg: Message) => {
    if (!msg.content || msg.content.length === 0) return '';
    const text = msg.content.find((p: { type: string }) => p.type === 'text');
    return text && 'text' in text ? (text as { text: string }).text : '';
  },
  getImageAssets: (msg: Message) =>
    msg.content
      .filter((p: { type: string }) => p.type === 'image' && 'url' in p && (p as { url: string | null }).url)
      .map((p: { type: string; original_url?: string; thumbnail_url?: string; url?: string }) => ({
        originalUrl: p.original_url || p.url!,
        thumbnailUrl: p.thumbnail_url,
      })),
  getVideoUrls: (await import('../../../utils/messageUtils')).getVideoUrls,
  getFiles: () => [],
}));

vi.mock('../../../constants/placeholder', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../constants/placeholder')>();
  return {
    ...actual,
    PLACEHOLDER_TEXT: {
      CHAT_THINKING: '思考中',
      IMAGE_GENERATING: '正在生成图片',
      VIDEO_GENERATING: '正在生成视频',
    },
  };
});

// ============================================================
// 测试
// ============================================================

function makeMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: 'msg-1',
    conversation_id: 'conv-1',
    role: 'assistant',
    content: [
      { type: 'image', url: 'https://img1.png' },
      { type: 'image', url: 'https://img2.png' },
    ],
    status: 'completed',
    generation_params: { type: 'image', num_images: 2 },
    created_at: '2026-01-01',
    ...overrides,
  };
}

describe('MessageItem 用户消息气泡', () => {
  it.each(['true', 'false'])('完整消息遵循 Skill UI 开关 %s 并保留失败原因', (enabled) => {
    vi.stubEnv('VITE_SKILL_UI_ENABLED', enabled);
    try {
      render(<MessageItem message={makeMessage({
        status: 'failed', is_error: true, generation_params: { type: 'chat' },
        content: [
          { type: 'skill_step', step_id: 'manual-skill', status: 'failed', reason: '当前无权使用此 Skill。' },
          { type: 'text', text: '模型响应超时，请重试。' },
        ],
      })} />);
      if (enabled === 'true') expect(screen.getByText('Skill 未启用 · 当前无权使用此 Skill。')).toBeInTheDocument();
      else expect(screen.queryByText(/Skill 未启用/)).not.toBeInTheDocument();
      expect(screen.getByText('模型响应超时，请重试。')).toBeInTheDocument();
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it.each(['streaming', 'completed', 'failed'] as const)('显示 %s 消息中的 Skill 和正文', (status) => {
    vi.stubEnv('VITE_SKILL_UI_ENABLED', 'true');
    try {
      render(<MessageItem message={makeMessage({
        status, is_error: status === 'failed', generation_params: { type: 'chat' },
        content: [
          { type: 'skill_step', step_id: 'manual-skill', status: 'completed', name: '参考图多方案提示词', revision: 'v1' },
          { type: 'text', text: '部分回答' },
          ...(status === 'failed' ? [{ type: 'text' as const, text: '模型响应超时，请重试。' }] : []),
        ],
      })} />);
      expect(screen.getByText('已启用 Skill · 参考图多方案提示词 · v1')).toBeInTheDocument();
      expect(screen.getByText('部分回答')).toBeInTheDocument();
      if (status === 'failed') expect(screen.getByText('模型响应超时，请重试。')).toBeInTheDocument();
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it('同时提供纯色背景和渐变背景，确保不支持渐变的浏览器仍可显示白色文字', () => {
    render(
      <MessageItem
        message={makeMessage({
          role: 'user',
          content: [{ type: 'text', text: '兼容性测试消息' }],
        })}
      />,
    );

    const bubble = screen.getByText('兼容性测试消息').closest('.rounded-2xl');
    expect(bubble).toHaveClass('bg-[#6366f1]', 'bg-gradient-to-r', 'text-text-on-accent');
  });

  it('有媒体时为媒体网格提供可用宽度', () => {
    const message = makeMessage({ role: 'user' });
    const { container } = render(
      <MessageItem
        message={message}
        allImageAssets={[{ originalUrl: 'https://img1.png' }, { originalUrl: 'https://img2.png' }]}
      />,
    );

    const messageContent = container.querySelector('[data-message-id="msg-1"] > div');
    expect(messageContent).toHaveClass('w-full');
    expect(messageContent).not.toHaveClass('max-w-[90%]');
    expect(capturedMediaProps.content).toEqual(message.content);
  });
});

describe('MessageItem 助手内容宽度', () => {
  it('为表单和工具等内容提供稳定的标准宽度容器', () => {
    const { container } = render(<MessageItem message={makeMessage({ role: 'assistant' })} />);
    const assistantContent = container.querySelector('[data-message-id="msg-1"] > div > div');
    expect(assistantContent).toHaveClass('w-full', 'min-w-0');
    expect(assistantContent).not.toHaveClass('max-w-[680px]');
  });

  it('table-only assistant messages enter structured block rendering', () => {
    render(
      <MessageItem
        message={makeMessage({
          content: [{
            type: 'table',
            columns: ['有效订单数'],
            rows: [{ '有效订单数': 128 }],
          }],
          generation_params: { type: 'chat' },
        })}
      />,
    );

    expect(screen.getByRole('columnheader', { name: '有效订单数' })).toBeInTheDocument();
    expect(screen.getByText('128')).toBeInTheDocument();
  });
});

describe('MessageItem 图片提交态', () => {
  it('图片任务在后端确认前显示处理文案而不虚报思考或启动媒体卡', () => {
    render(
      <MessageItem
        message={makeMessage({
          content: [],
          status: 'streaming',
          generation_params: {
            type: 'image',
          },
        })}
        isStreaming
      />,
    );

    expect(screen.getByText('AI 正在处理')).toBeInTheDocument();
    expect(capturedMediaProps.isGenerating).toBe(false);
  });
});

describe('MessageItem 回调稳定性', () => {
  beforeEach(() => {
    capturedMediaProps = {};
    capturedFailedPlaceholderProps = null;
    mockUpdateMessage.mockClear();
  });

  it('传递 handleImageClick 给 MessageMedia（非内联箭头）', () => {
    const msg = makeMessage();
    render(
      <MessageItem
        message={msg}
        allImageAssets={[{ originalUrl: 'https://img1.png' }, { originalUrl: 'https://img2.png' }]}
        currentImageIndex={0}
      />,
    );
    expect(screen.getByTestId('message-media')).toBeInTheDocument();
    expect(typeof capturedMediaProps.onImageClick).toBe('function');
  });

  it('handleRegenerateSingle 绑定 message.id 并正确传递 imageIndex', () => {
    const onRegenerateSingle = vi.fn();
    const msg = makeMessage();
    render(
      <MessageItem
        message={msg}
        onRegenerateSingle={onRegenerateSingle}
        allImageAssets={[{ originalUrl: 'https://img1.png' }, { originalUrl: 'https://img2.png' }]}
        currentImageIndex={0}
      />,
    );
    // MessageMedia 收到 onRegenerateSingle
    const handler = capturedMediaProps.onRegenerateSingle as (idx: number) => void;
    expect(typeof handler).toBe('function');

    // 调用时应绑定 message.id
    handler(1);
    expect(onRegenerateSingle).toHaveBeenCalledWith('msg-1', 1);
  });

  it('handleRegenerate 绑定 message.id', () => {
    const onRegenerate = vi.fn();
    const msg = makeMessage({ status: 'failed' });
    render(
      <MessageItem
        message={msg}
        onRegenerate={onRegenerate}
        allImageAssets={[]}
        currentImageIndex={0}
      />,
    );
    const handler = capturedMediaProps.onRegenerate as () => void;
    expect(typeof handler).toBe('function');

    handler();
    expect(onRegenerate).toHaveBeenCalledWith('msg-1');
  });

  it('onRegenerateSingle 未提供时 MessageMedia 收到 undefined', () => {
    const msg = makeMessage();
    render(
      <MessageItem
        message={msg}
        allImageAssets={[{ originalUrl: 'https://img1.png' }]}
        currentImageIndex={0}
      />,
    );
    expect(capturedMediaProps.onRegenerateSingle).toBeUndefined();
  });

  it('回调引用在相同 message 重渲染时保持稳定', () => {
    const onRegenerateSingle = vi.fn();
    const msg = makeMessage();
    const { rerender } = render(
      <MessageItem
        message={msg}
        onRegenerateSingle={onRegenerateSingle}
        allImageAssets={[{ originalUrl: 'https://img1.png' }, { originalUrl: 'https://img2.png' }]}
        currentImageIndex={0}
      />,
    );
    const firstRef = capturedMediaProps.onRegenerateSingle;

    // 相同 message 对象重渲染
    rerender(
      <MessageItem
        message={msg}
        onRegenerateSingle={onRegenerateSingle}
        allImageAssets={[{ originalUrl: 'https://img1.png' }, { originalUrl: 'https://img2.png' }]}
        currentImageIndex={0}
      />,
    );
    const secondRef = capturedMediaProps.onRegenerateSingle;

    // memo 组件 props 不变 → 不会重渲染 → props 引用应一致
    // 但即使重渲染了，useCallback 也保证引用稳定
    expect(firstRef).toBe(secondRef);
  });
});


// ============================================================
// Phase 5: 中断态视觉信号（灰字提示 + interrupt_marker 跳过）
// 详见 docs/document/TECH_用户中断与恢复机制.md §15.5
// ============================================================

function makeInterruptedMessage(overrides: Partial<Message> = {}): Message {
  const fiveMinAgo = new Date(Date.now() - 5 * 60 * 1000).toISOString();
  return {
    id: 'msg-interrupted',
    conversation_id: 'conv-1',
    role: 'assistant',
    content: [
      { type: 'text', text: '我先查最近订单' },
      {
        type: 'tool_step' as const,
        tool_name: 'erp_query',
        tool_call_id: 'call_A',
        status: 'cancelled' as const,
        cancelled_at: fiveMinAgo,
      },
      {
        type: 'interrupt_marker' as const,
        interrupted_at: fiveMinAgo,
        reason: 'user_cancel' as const,
      },
    ] as Message['content'],
    status: 'interrupted',
    created_at: '2026-06-05T10:00:00Z',
    ...overrides,
  };
}

describe('MessageItem 中断态渲染', () => {
  beforeEach(() => {
    capturedMediaProps = {};
    mockUpdateMessage.mockClear();
  });

  it('status=interrupted 且含 interrupt_marker → 显示灰字提示"停止于 X 前"', () => {
    const msg = makeInterruptedMessage();
    render(
      <MessageItem
        message={msg}
        allImageAssets={[]}
        currentImageIndex={0}
      />,
    );
    const hint = screen.getByTestId('interrupt-hint');
    expect(hint).toBeInTheDocument();
    expect(hint.textContent).toContain('停止于');
    expect(hint.textContent).toContain('分钟前');
  });

  it('status=interrupted 但无 interrupt_marker → 不显示提示', () => {
    const msg = makeInterruptedMessage({
      content: [
        { type: 'text', text: '部分内容' },
        {
          type: 'tool_step' as const,
          tool_name: 'erp_query',
          tool_call_id: 'call_A',
          status: 'cancelled' as const,
        },
      ] as Message['content'],
    });
    render(
      <MessageItem
        message={msg}
        allImageAssets={[]}
        currentImageIndex={0}
      />,
    );
    expect(screen.queryByTestId('interrupt-hint')).toBeNull();
  });

  it('status=completed 即使含 interrupt_marker 也不显示提示', () => {
    const msg = makeInterruptedMessage({ status: 'completed' });
    render(
      <MessageItem
        message={msg}
        allImageAssets={[]}
        currentImageIndex={0}
      />,
    );
    expect(screen.queryByTestId('interrupt-hint')).toBeNull();
  });

  it('interrupt_marker block 不渲染为独立卡片', () => {
    const msg = makeInterruptedMessage();
    const { container } = render(
      <MessageItem
        message={msg}
        allImageAssets={[]}
        currentImageIndex={0}
      />,
    );
    // 整个组件渲染后，DOM 内不应出现 "interrupt_marker" 字面量文本
    expect(container.textContent).not.toContain('interrupt_marker');
    expect(container.textContent).not.toContain('user_cancel');
  });
});


// ============================================================
// 电商图模式：failed ImagePart 渲染测试
// ============================================================

describe('MessageItem failed ImagePart', () => {
  beforeEach(() => {
    capturedFailedPlaceholderProps = null;
  });

  it('渲染 FailedMediaPlaceholder 当 content 包含 failed image', () => {
    const failedMessage = makeMessage({
      content: [
        { type: 'text', text: '图片生成失败' },
        {
          type: 'image',
          url: null,
          width: 800,
          height: 800,
          failed: true,
          error: '服务繁忙',
          retry_context: {
            task: '白底主图',
            image_urls: [],
            platform: 'taobao',
            style_directive: '',
          },
        },
      ],
      generation_params: { type: 'chat' },
      status: 'completed',
    });

    render(
      <MessageItem
        message={failedMessage}
        allImageAssets={[]}
        currentImageIndex={0}
      />,
    );

    // 验证 FailedMediaPlaceholder 被渲染
    expect(screen.getByTestId('failed-media-placeholder')).toBeTruthy();
    // 验证传入了正确的 props
    expect(capturedFailedPlaceholderProps).not.toBeNull();
    expect(capturedFailedPlaceholderProps?.type).toBe('image');
    expect(capturedFailedPlaceholderProps?.retryLabel).toBe('重新生成');
    // 验证 onRetry 回调存在（有 retry_context 时）
    expect(typeof capturedFailedPlaceholderProps?.onRetry).toBe('function');
  });

  it('正常图片不渲染 FailedMediaPlaceholder', () => {
    const normalMessage = makeMessage({
      content: [
        { type: 'text', text: '图片已生成' },
        { type: 'image', url: 'https://cdn/img.png', width: 800, height: 800 },
      ],
      generation_params: { type: 'chat' },
      status: 'completed',
    });

    render(
      <MessageItem
        message={normalMessage}
        allImageAssets={[{ originalUrl: 'https://cdn/img.png' }]}
        currentImageIndex={0}
      />,
    );

    // 正常图片不应渲染 FailedMediaPlaceholder
    expect(screen.queryByTestId('failed-media-placeholder')).toBeNull();
  });

  it('L3 失败图(无 retry_context)走 onRegenerateSingle fallback', () => {
    // L3 异步任务失败的 ImagePart 不带 retry_context,
    // 但有 onRegenerateSingle prop 时应该提供 onRetry(走 fallback 路径)
    const onRegenerateSingle = vi.fn();
    const l3FailedMessage = makeMessage({
      content: [
        { type: 'text', text: '图片生成失败' },
        {
          type: 'image',
          url: null,
          width: 800,
          height: 800,
          failed: true,
          error: '生成失败',
          // 关键:无 retry_context(L3 不填这个字段)
        },
      ],
      generation_params: { type: 'image' },
      status: 'completed',
    });

    render(
      <MessageItem
        message={l3FailedMessage}
        allImageAssets={[]}
        currentImageIndex={0}
        onRegenerateSingle={onRegenerateSingle}
      />,
    );

    // FailedMediaPlaceholder 仍然渲染
    expect(screen.getByTestId('failed-media-placeholder')).toBeTruthy();
    // onRetry 应该存在(走 onRegenerateSingle fallback)
    expect(typeof capturedFailedPlaceholderProps?.onRetry).toBe('function');
    // 触发 onRetry 应该调到 onRegenerateSingle
    capturedFailedPlaceholderProps?.onRetry?.();
    expect(onRegenerateSingle).toHaveBeenCalledTimes(1);
  });

  it('L3 失败图无 onRegenerateSingle prop 时不显示重试按钮', () => {
    const l3FailedMessage = makeMessage({
      content: [
        {
          type: 'image',
          url: null,
          failed: true,
          error: '生成失败',
        },
      ],
      generation_params: { type: 'image' },
      status: 'completed',
    });

    render(
      <MessageItem
        message={l3FailedMessage}
        allImageAssets={[]}
        currentImageIndex={0}
        // 不传 onRegenerateSingle
      />,
    );

    // 占位符渲染,但 onRetry 应为 undefined(无按钮)
    expect(screen.getByTestId('failed-media-placeholder')).toBeTruthy();
    expect(capturedFailedPlaceholderProps?.onRetry).toBeUndefined();
  });
});

it.each(['pending', 'completed'] as const)('chat images keep task details above media without completion prose (%s)', (status) => {
  render(<MessageItem message={makeMessage({
    role: 'assistant', status,
    content: [{ type: 'image', url: status === 'completed' ? 'https://example.com/image.png' : null }],
    generation_params: { type: 'image', origin: 'chat_image', task_id: 'child-1' },
  })} imageGridCell />);
  expect(screen.queryByText(/来看看生成的图片/)).not.toBeInTheDocument();
  const details = screen.getByRole('button', { name: '图片任务详情' });
  expect(details.compareDocumentPosition(screen.getByTestId('message-media')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

it('does not render an empty user bubble when only an attachment is sent', () => {
  const { container } = render(<MessageItem message={makeMessage({
    role: 'user', status: 'completed',
    content: [{ type: 'image', url: 'https://example.com/upload.png' }],
  })} />);
  expect(screen.getByTestId('message-media')).toBeInTheDocument();
  expect(container.querySelector('[class*="bg-gradient-to-r"]')).toBeNull();
});

it('does not turn a completed progress-only message into a cancelled placeholder', () => {
  const { container } = render(<MessageItem message={makeMessage({
    role: 'assistant', status: 'completed', content: [{ type: 'task_progress',
      root_task_id: '11111111-1111-4111-8111-111111111111', presentation: 'model_directed' }],
  })} />);
  expect(container.querySelector('[data-message-id]')).toBeNull();
  expect(screen.queryByText(/已取消/)).not.toBeInTheDocument();
});

it.each([
  { content: [] }, { content: [{ type: 'text' as const, text: '' }] },
])(
  'hides the completed internal reply after its media was published separately', ({ content }) => {
    const { container } = render(<MessageItem message={makeMessage({
      role: 'assistant', status: 'completed', content,
    })} />);
    expect(container.querySelector('[data-message-id]')).toBeNull();
  },
);

it('renders a video placeholder and replaces it with the player in the same message', () => {
  const queued = makeMessage({
    role: 'assistant', status: 'pending', content: [{ type: 'text', text: '视频任务排队中' }],
    generation_params: { type: 'video', origin: 'agent_video', task_id: 'video-child' },
  });
  const { rerender } = render(<MessageItem message={queued} />);
  expect(capturedMediaProps).toMatchObject({ isGenerating: true, generatingType: 'video' });

  rerender(<MessageItem message={{ ...queued, status: 'completed',
    content: [{ type: 'video', url: 'https://example.com/result.mp4' }],
  }} />);
  expect(capturedMediaProps).toMatchObject({
    isGenerating: false, videoUrls: ['https://example.com/result.mp4'],
  });
});

it('keeps the original answer when its task progress marker moves to the header', () => {
  render(<MessageItem message={makeMessage({ role: 'assistant', status: 'completed', content: [
    { type: 'task_progress', root_task_id: '11111111-1111-4111-8111-111111111111', presentation: 'model_directed' },
    { type: 'text', text: '原表格分析结果保留。' },
  ] })} />);
  expect(screen.getByText('原表格分析结果保留。')).toBeInTheDocument();
  expect(screen.queryByText('正在读取任务进度')).not.toBeInTheDocument();
});


it('retains original resume actions for an interrupted progress-only message', () => {
  const { container } = render(<MessageItem message={makeMessage({
    role: 'assistant', status: 'interrupted', content: [{ type: 'task_progress',
      root_task_id: '11111111-1111-4111-8111-111111111111', presentation: 'model_directed' }],
  })} onResume={vi.fn()} />);
  expect(container.querySelector('[data-message-id]')).toBeInTheDocument();
  expect(screen.getByTestId('message-actions')).toBeInTheDocument();
});


describe('已有图片交付的缩略图', () => {
  it.each([true, false])('新旧展示消息都使用媒体缩略图：新标记=%s', (marked) => {
    const { container } = render(<MessageItem message={makeMessage({
      generation_params: { type: 'chat' },
      content: [{ type: 'image', url: 'https://cdn/original.png', width: 1024, height: 1024,
        source_message_id: 'historical-message', source_content_index: 0,
        ...(marked ? { image_presentation: 'existing_image' as const } : {}),
      }],
    })} allImageAssets={[{ originalUrl: 'https://cdn/original.png' }]} currentImageIndex={0} />);
    const image = container.querySelector('img');
    expect(image).toBeTruthy();
    expect(image?.parentElement?.style.getPropertyValue('--max-width')).toBe('180px');
    expect(screen.getByRole('button', { name: '查看大图' })).toBeInTheDocument();
    expect(screen.queryByTestId('message-media')).not.toBeInTheDocument();
  });

  it('真正的图表保持原来的500宽度', () => {
    const { container } = render(<MessageItem message={makeMessage({
      generation_params: { type: 'chat' },
      content: [{ type: 'image', url: 'https://cdn/chart.png', width: 1024, height: 1024, alt: '销售图表' }],
    })} />);
    expect(container.querySelector('img')?.parentElement?.style.width).toBe('500px');
  });
});

it.each(['pending', 'streaming', 'completed'] as const)('hides unstarted internal continuation on reload: %s', status => {
  const { container } = render(<MessageItem message={makeMessage({ status, content: [],
    generation_params: { delivery_presentation: { origin: 'internal_continuation', output_started: false } },
  })} isStreaming={status === 'streaming'} />);
  expect(container.querySelector('[data-message-id]')).toBeNull();
});

it.each([
  { status: 'streaming' as const, content: [], delivery_presentation: { origin: 'internal_continuation' as const, output_started: true } },
  { status: 'streaming' as const, content: [], generation_params: { type: 'chat' as const } },
  { status: 'failed' as const, content: [], is_error: true },
  { status: 'streaming' as const, content: [{ type: 'text' as const, text: '我接着把两张图比较一下。' }] },
  { status: 'streaming' as const, content: [{ type: 'thinking' as const, text: '继续比较用户指定的两张图' }] },
])('keeps real output, failures and normal user requests visible %#', changes => {
  const { container } = render(<MessageItem message={makeMessage({
    generation_params: { delivery_presentation: { origin: 'internal_continuation', output_started: false } },
    ...changes,
  })} isStreaming />);
  expect(container.querySelector('[data-message-id]')).not.toBeNull();
});


it('hides the empty completed image receipt while keeping the independent image card', () => {
  const { container } = render(<MessageItem message={makeMessage({ role: 'assistant', status: 'completed',
    content: [{ type: 'tool_step', tool_name: 'generate_image', tool_call_id: 'accepted', status: 'completed' }],
  })} />);
  expect(container.querySelector('[data-message-id]')).toBeNull();
});

it('does not hide a real image tool failure as an empty receipt', () => {
  const { container } = render(<MessageItem message={makeMessage({ role: 'assistant', status: 'failed',
    content: [{ type: 'tool_step', tool_name: 'generate_image', tool_call_id: 'rejected', status: 'error', output: '图片未能提交' }],
  })} />);
  expect(container.querySelector('[data-message-id]')).not.toBeNull();
});
