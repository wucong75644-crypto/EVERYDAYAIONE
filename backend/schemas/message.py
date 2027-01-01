"""
统一多模态消息模型

遵循 OpenAI GPT-4o 风格的 content: ContentPart[] 数组格式。
支持文本、图片、视频、音频、文件等多种内容类型。
"""

from datetime import datetime
from uuid import UUID
from enum import Enum
from typing import Annotated, Any, Dict, Iterable, List, Literal, Optional, Union
from pydantic import BaseModel, Field, field_validator, model_validator
import json

from config.message_presentation import validate_cell_styles
from schemas.knowledge_reference import KnowledgeReference
from schemas.chart import ChartPart
from schemas.tool_facts import BusinessFacts
from schemas.diagram import DiagramPart
from services.skills.selection import SkillSelection
from services.skills.contracts import SkillTaskMode
from schemas.media_parts import (
    AudioPart,
    FilePart,
    ImagePart,
    TextPart,
    VideoPart,
)


# ============================================================
# 枚举类型
# ============================================================


class MessageRole(str, Enum):
    """消息角色"""
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class MessageStatus(str, Enum):
    """消息状态"""
    PENDING = "pending"
    STREAMING = "streaming"
    GENERATING = "generating"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class MessageOperation(str, Enum):
    """消息操作类型"""
    SEND = "send"
    RETRY = "retry"
    REGENERATE = "regenerate"
    REGENERATE_SINGLE = "regenerate_single"


class GenerationType(str, Enum):
    """生成类型"""
    CHAT = "chat"
    IMAGE = "image"
    IMAGE_ECOM = "image_ecom"  # 电商图模式（专用 Handler，不走 ChatHandler）
    VIDEO = "video"
    AUDIO = "audio"


# 内容部件类型（OpenAI 风格）


class ThinkingPart(BaseModel):
    """思考过程内容块（持久化到 content，不再依赖 generation_params）

    对标 Vercel AI SDK 的 reasoning part。
    流式阶段通过 thinking_chunk WS 实时推送，
    完成时作为 content 首元素持久化到 DB。
    """
    type: Literal["thinking"] = "thinking"
    text: str
    duration_ms: Optional[int] = None


class ResultFile(BaseModel):
    ref: str = Field(pattern=r"^mcp-file-[a-f0-9]{32}-[a-f0-9]{64}$")
    name: Literal["result.txt"]
    expires_at: float


class ToolStepPart(BaseModel):
    """工具调用步骤块（折叠式卡片，持久化到 content）

    对标 Vercel AI SDK 的 tool-{toolName} part。
    状态机：running → completed / error。
    通过 content_block_add WS 推送，前端渲染为可折叠步骤卡片。
    """
    result_files: list[ResultFile] | None = Field(default=None, max_length=1)
    type: Literal["tool_step"] = "tool_step"
    tool_name: str
    presentation: Literal['model_directed'] | None = None
    tool_call_id: str
    error_category: str | None = None
    resolution_kind: Literal["arguments"] | None = None
    resolves_tool_call_ids: list[Annotated[str, Field(min_length=1, max_length=300)]] | None = Field(default=None, max_length=100)
    business_facts: BusinessFacts | None = None
    execution_status: Literal["not_started", "uncertain", "partial", "accepted", "confirmation_required", "cancelled"] | None = None
    status: str = "running"  # "running" | "completed" | "error"
    input: Optional[str] = None      # 所有工具：调用参数（JSON）
    code: Optional[str] = None       # code_execute 专用：语法高亮用的代码
    output: Optional[str] = None     # 所有工具：完整返回结果
    elapsed_ms: Optional[int] = None


class TaskProgressPart(BaseModel):
    """Discovery marker only; progress is fetched through authenticated reads."""
    type: Literal["task_progress"] = "task_progress"
    root_task_id: UUID
    presentation: Literal['model_directed'] | None = None
    plan_id: UUID | None = None
    plan_revision: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')


class SkillStepPart(BaseModel):
    """Public activation feedback; never carries instructions or policy."""
    type: Literal["skill_step"] = "skill_step"
    step_id: str
    status: Literal["completed", "error"]
    name: Optional[str] = None
    revision: Optional[str] = None
    reason: Optional[str] = None


class ToolResultPart(BaseModel):
    """工具结果内容块（独立渲染，不被主 Agent 文本覆盖）

    用于子 Agent（如 erp_agent）返回的结论，作为独立 content block
    直接展示给用户，主 Agent 后续文本追加在此块下方。
    """
    type: Literal["tool_result"] = "tool_result"
    tool_name: str
    text: str
    files: List[Dict[str, Any]] = Field(default_factory=list)


class ChangeSetPart(BaseModel):
    """Reference to server-owned operation state, preserved in final messages."""
    type: Literal["changeset"] = "changeset"
    change_set_id: str
    resource_type: Optional[str] = None


class SkillProposalPart(BaseModel):
    """Reference to a server-owned Skill proposal shown in the chat."""
    type: Literal["skill_proposal"] = "skill_proposal"
    proposal_id: str
    title: Optional[str] = None


class FormPart(BaseModel):
    """表单内容块（聊天内嵌表单，如定时任务创建/修改）

    前端 FormBlock 组件渲染，用户确认后通过 WS form_submit 提交。
    """
    type: Literal["form"] = "form"
    form_type: str
    form_id: str
    title: str = ""
    description: str = ""
    fields: List[Dict[str, Any]] = Field(default_factory=list)
    submit_text: str = "确认"
    cancel_text: str = "取消"
    # 表单是持久化会话内容的一部分；刷新/跨端时不能重新变成可提交状态。
    status: Literal["open", "submitting", "cancelled", "submitted"] = "open"
    result_message: str = ""
    error_message: str = ""
    next_form: Optional[Dict[str, Any]] = None
    change_set_id: Optional[str] = None


class TablePart(BaseModel):
    """结构化表格内容块（AgentResult TABLE / sandbox emit_table 共用）。"""
    type: Literal["table"] = "table"
    title: str = ""
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    truncated: bool = False
    cell_styles: Optional[List[Dict[str, Dict[str, Any]]]] = None

    @field_validator("cell_styles", mode="before")
    @classmethod
    def check_cell_styles(cls, value: Any):
        return validate_cell_styles(value)


class InterruptMarkerPart(BaseModel):
    """用户中断锚点；用于历史恢复和前端中断提示。"""
    type: Literal["interrupt_marker"] = "interrupt_marker"
    interrupted_at: str
    reason: Literal[
        "user_cancel", "user_pause", "system_timeout", "network_error"
    ]


class EcomPlanPart(BaseModel):
    """电商图方案卡片内容块

    历史方案卡片与服务器保存的三阶段方案共用该内容块。
    """
    type: Literal["ecom_plan"] = "ecom_plan"
    plan_id: Optional[str] = None
    revision: Optional[int] = None
    status: Optional[str] = None
    product_insight: str = ""
    visual_strategy: str = ""
    images: List[Dict[str, Any]] = []
    cost_estimate: Optional[Dict[str, Any]] = None


ContentPart = Annotated[
    Union[TextPart, ImagePart, VideoPart, AudioPart, FilePart,
          ThinkingPart, ToolStepPart, ToolResultPart, FormPart, ChangeSetPart, SkillProposalPart, ChartPart,
          DiagramPart, TablePart, InterruptMarkerPart, EcomPlanPart, SkillStepPart, TaskProgressPart],
    Field(discriminator="type"),
]


def serialize_content_part(part: ContentPart) -> Dict[str, Any]:
    """Serialize content using the wire format shared by DB and API responses.

    Optional metadata is omitted when absent so clients do not have to treat
    ``null`` and an omitted field as two different protocol shapes.  Image
    placeholders are the exception: ``url: null`` is meaningful and must be
    retained so an in-progress/failed slot remains visible.
    """
    serialized = part.model_dump(mode="json", exclude_none=True)
    if isinstance(part, ImagePart) and part.url is None:
        serialized["url"] = None
    return serialized


def serialize_content_parts(parts: Iterable[ContentPart]) -> List[Dict[str, Any]]:
    """Serialize a content collection without dropping meaningful placeholders."""
    return [serialize_content_part(part) for part in parts]


# ============================================================
# 生成参数
# ============================================================


class ChatParams(BaseModel):
    """聊天生成参数"""
    model: str = Field(..., max_length=100)
    thinking_effort: Optional[str] = None
    thinking_mode: Optional[str] = None


class ImageParams(BaseModel):
    """图片生成参数"""
    model: str = Field(..., max_length=100)
    aspect_ratio: str = "1:1"
    resolution: Optional[str] = None
    output_format: str = "png"
    taobao_main_image: bool = False


class VideoParams(BaseModel):
    """视频生成参数"""
    model: str = Field(..., max_length=100)
    aspect_ratio: str = "landscape"
    n_frames: str = "25"
    remove_watermark: bool = True


class GenerationParams(BaseModel):
    """统一生成参数（用于存储和重新生成）

    DB 中以扁平 JSON 存储（如 {"type":"image", "model":"...", "aspect_ratio":"16:9"}），
    允许额外字段透传给前端用于占位符渲染。
    """
    model_config = {"extra": "allow"}

    type: Optional[GenerationType] = None
    chat: Optional[ChatParams] = None
    image: Optional[ImageParams] = None
    video: Optional[VideoParams] = None


class MessageError(BaseModel):
    """消息错误信息"""
    code: str
    message: str


# ============================================================
# 统一消息模型
# ============================================================


class Message(BaseModel):
    """
    统一消息模型

    所有类型（text/image/video/audio）使用相同数据结构。
    content 为 ContentPart 数组，支持多模态内容。
    """
    knowledge_refs: List[KnowledgeReference] = Field(default_factory=list, max_length=8)
    id: str
    conversation_id: str
    role: MessageRole

    # 核心：统一的内容数组
    content: List[ContentPart] = Field(default_factory=list)

    # 状态
    status: MessageStatus = MessageStatus.COMPLETED

    # 生成相关
    task_id: Optional[str] = None
    generation_params: Optional[GenerationParams] = None
    turn_id: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    context_revision: Optional[int] = Field(None, ge=0)
    message_kind: Literal["conversation", "synthetic", "tool_internal"] = "conversation"

    # 计费
    credits_cost: int = 0

    # 错误信息
    error: Optional[MessageError] = None

    # 时间戳
    created_at: datetime
    updated_at: Optional[datetime] = None

    # 客户端请求 ID（用于乐观更新）
    client_request_id: Optional[str] = None

    @field_validator('content', mode='before')
    @classmethod
    def parse_content(cls, v: Any) -> Any:
        """Supabase JSONB 可能返回字符串，自动转 list"""
        if isinstance(v, str):
            try:
                return json.loads(v)
            except (json.JSONDecodeError, TypeError):
                return []
        return v

    @field_validator('generation_params', mode='before')
    @classmethod
    def parse_generation_params(cls, v: Any) -> Any:
        """Supabase JSONB 可能返回字符串，自动转 dict"""
        if isinstance(v, str):
            try:
                return json.loads(v)
            except (json.JSONDecodeError, TypeError):
                return None
        return v

    def get_text_content(self) -> str:
        """获取文本内容（便捷方法）"""
        for part in self.content:
            if isinstance(part, TextPart):
                return part.text
        return ""

    def get_image_urls(self) -> List[str]:
        """获取所有图片 URL（排除占位符）"""
        return [p.url for p in self.content if isinstance(p, ImagePart) and p.url]

    def get_video_urls(self) -> List[str]:
        """获取所有视频 URL"""
        return [p.url for p in self.content if isinstance(p, VideoPart)]


# ============================================================
# 请求模型
# ============================================================


# ❌ MessageCreate 已删除 - 请使用 GenerateRequest

def reject_unbound_workspace_scope(*sources):
    """Reject client-supplied authority, including on ordinary generation."""
    for source in sources:
        if isinstance(source, dict) and source.keys() & {"resource_access", "resource_access_boundary", "resource_versions", "single_file_grant"}:
            raise ValueError("WORKSPACE_SCOPE_UNAVAILABLE")


class GenerateRequest(BaseModel):
    """
    统一消息生成请求

    支持三种操作：
    - send: 发送新消息（创建用户消息 + 创建 AI 消息）
    - retry: 重试失败的 AI 消息（不创建用户消息 + 原地更新）
    - regenerate: 重新生成成功的 AI 消息（创建用户消息 + 创建 AI 消息）
    """
    knowledge_refs: List[KnowledgeReference] = Field(default_factory=list, max_length=8)

    @field_validator("knowledge_refs")
    @classmethod
    def deduplicate_knowledge_refs(cls, refs):
        return list({(r.root.kind, str(r.root.id)): r for r in refs}.values())

    # 操作类型
    operation: MessageOperation = MessageOperation.SEND

    # 用户输入内容（统一格式）
    content: List[ContentPart] = Field(default_factory=list)

    # 生成类型（自动推断或显式指定）
    generation_type: Optional[GenerationType] = None

    # 模型配置
    model: Optional[str] = None

    # 类型特定参数
    params: Optional[Dict[str, Any]] = None
    selected_skill: Optional[SkillSelection] = None
    skill_task_mode: Optional[SkillTaskMode] = None

    # 重新生成时的原消息 ID
    original_message_id: Optional[str] = Field(None, max_length=100)

    # 前端预分配 ID（用于乐观更新）
    client_request_id: Optional[str] = Field(None, max_length=100)
    client_task_id: Optional[str] = Field(None, max_length=100)  # 🔥 前端生成的 task_id（用于提前订阅）
    created_at: Optional[datetime] = None
    assistant_message_id: Optional[str] = Field(None, max_length=100)
    placeholder_created_at: Optional[datetime] = None  # 占位符创建时间（确保前后端时间戳一致）

    @model_validator(mode="before")
    @classmethod
    def reject_untrusted_workspace_fields(cls, data):
        # Check before unknown top-level fields can be discarded or replayed.
        if isinstance(data, dict):
            reject_unbound_workspace_scope(data, data.get("params"))
            if ("single_file_ref" in data and "single_file_ref" not in cls.model_fields
                    or "workspace_mode" in data or isinstance(data.get("params"), dict)
                    and {"single_file_ref", "workspace_mode"} & data["params"].keys()):
                raise ValueError("WORKSPACE_SCOPE_UNAVAILABLE")
        return data

    def model_post_init(self, __context) -> None:
        """验证操作参数完整性"""
        if self.params and 'image_grant' in self.params:
            from services.task_execution.chat_grant import ImageGrant
            chat_options = {'image_grant', 'permission_mode', 'thinking_effort', 'thinking_mode',
                            'temperature', 'top_p', 'top_k', 'max_output_tokens'}
            if (self.operation != MessageOperation.SEND or self.generation_type != GenerationType.CHAT
                    or self.skill_task_mode not in (None, 'smart')
                    or not self.client_request_id or not self.client_task_id or self.original_message_id
                    or self.knowledge_refs or self.selected_skill
                    or self.params.get('permission_mode') not in ('auto', 'ask')
                    or self.params.keys() - chat_options
                    or len(self.content) != 1 or not isinstance(self.content[0], TextPart)
                    or self.content[0].model_dump(exclude_none=True).keys() - {'type', 'text'}
                    or not self.content[0].text.strip()):
                raise ValueError('IMAGE_GRANT_REQUIRES_CURRENT_CHAT_TEXT')
            ImageGrant.model_validate(self.params['image_grant'])
        if self.operation == MessageOperation.SEND:
            if not self.content:
                raise ValueError('send 操作必须提供 content')
        # 注：original_message_id 为可选参数，用于追踪原消息（目前未使用）


class GenerateResponse(BaseModel):
    """统一消息生成响应"""
    # 任务 ID（所有类型都有）
    task_id: str

    # 用户消息（send/regenerate 操作）
    user_message: Optional[Message] = None

    # 助手消息（占位符）
    assistant_message: Message

    # 预估完成时间（毫秒）
    estimated_time_ms: Optional[int] = None

    # 操作类型（回显）
    operation: MessageOperation

    # 后端路由确认的真实生成类型
    generation_type: str = "chat"


class ConversationControlResponse(BaseModel):
    """Response for a semantic pause/resume/cancel command.

    A control command is not a new model turn, so it intentionally has no
    user/assistant message pair.  The existing task/message IDs let the UI
    re-subscribe to a resumed Actor task without creating a duplicate turn.
    """

    kind: Literal["control"] = "control"
    action: Literal["pause", "resume", "cancel"]
    outcome: str
    conversation_id: str
    task_id: Optional[str] = None
    client_task_id: Optional[str] = None
    external_task_id: Optional[str] = None
    execution_attempt: Optional[int] = None
    assistant_message_id: Optional[str] = None


# ============================================================
# 响应模型（向后兼容 + 简化版本）
# ============================================================


class MessageResponse(BaseModel):
    """
    消息响应（对外 API）

    使用统一的新格式：content 数组
    """
    knowledge_refs: List[KnowledgeReference] = Field(default_factory=list, max_length=8)
    id: str
    conversation_id: str
    role: MessageRole

    # 统一内容数组（新格式）
    content: Union[str, List[Dict[str, Any]]]

    # 状态
    status: MessageStatus = MessageStatus.COMPLETED
    is_error: bool = False

    # 生成相关
    task_id: Optional[str] = None
    generation_params: Optional[Dict[str, Any]] = None
    turn_id: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    context_revision: Optional[int] = Field(None, ge=0)
    message_kind: Literal["conversation", "synthetic", "tool_internal"] = "conversation"

    @field_validator('generation_params', mode='before')
    @classmethod
    def parse_generation_params(cls, v: Any) -> Any:
        """Supabase JSONB 可能返回字符串，自动转 dict"""
        if isinstance(v, str):
            try:
                return json.loads(v)
            except (json.JSONDecodeError, TypeError):
                return None
        return v

    # 计费
    credits_cost: int = 0

    # 时间戳
    created_at: datetime

    # 客户端请求 ID
    client_request_id: Optional[str] = None

    @classmethod
    def from_message(cls, msg: Message) -> "MessageResponse":
        """从 Message 模型转换"""
        # 提取文本内容
        text_content = msg.get_text_content()

        # 构建 content
        # 如果只有文本，返回字符串；否则返回数组
        if (len(msg.content) == 1 and isinstance(msg.content[0], TextPart)
                and set(serialize_content_part(msg.content[0])) == {"type", "text"}):
            content_value: Union[str, List[Dict[str, Any]]] = text_content
        else:
            content_value = serialize_content_parts(msg.content)

        return cls(
            id=msg.id,
            conversation_id=msg.conversation_id,
            role=msg.role,
            content=content_value,
            status=msg.status,
            is_error=msg.error is not None,
            task_id=msg.task_id,
            generation_params=msg.generation_params.model_dump() if msg.generation_params else None,
            turn_id=msg.turn_id,
            reply_to_message_id=msg.reply_to_message_id,
            context_revision=msg.context_revision,
            message_kind=msg.message_kind,
            credits_cost=msg.credits_cost,
            created_at=msg.created_at,
            client_request_id=msg.client_request_id,
        )


class MessageListResult(BaseModel):
    """消息列表结果"""
    messages: List[MessageResponse]
    total: int
    has_more: bool = False


class MessageSearchResult(BaseModel):
    """消息搜索结果

    专门用于 GET /messages/search 端点，比 MessageListResult 多一个 query
    字段供前端做关键词高亮，少一个 has_more 字段（搜索一次性返回硬上限内的全部）。
    """
    messages: List[MessageResponse]
    total: int
    query: str


class DeleteMessageResponse(BaseModel):
    """删除消息响应"""
    id: str
    conversation_id: str


# ============================================================
# 工具函数
# ============================================================


# ❌ content_parts_from_legacy 已删除 - 请直接使用新格式 ContentPart 数组

def infer_generation_type(content: List[ContentPart]) -> GenerationType:
    """
    仅识别明确命令语法；自由文本交给聊天模型选择结构化工具调用。
    """
    text_parts = [p for p in content if isinstance(p, TextPart)]

    if not text_parts:
        return GenerationType.CHAT

    text = text_parts[0].text.lower()

    # 显式指定
    if text == '/image' or text.startswith('/image '):
        return GenerationType.IMAGE
    if text == '/video' or text.startswith('/video '):
        return GenerationType.VIDEO

    return GenerationType.CHAT
