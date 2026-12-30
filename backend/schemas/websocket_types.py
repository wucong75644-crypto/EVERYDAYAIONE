"""
WebSocket 消息类型定义

枚举 + Payload 模型。从 websocket.py 拆分出来。
"""

import time
from enum import Enum
from typing import Any, Dict, Optional, Union

from pydantic import BaseModel, Field


class WSMessageType(str, Enum):
    """
    WebSocket 消息类型枚举

    命名规范：
    - 服务端 → 客户端：snake_case（如 message_start）
    - 客户端 → 服务端：snake_case（如 subscribe）
    """
    # === 消息生命周期 ===
    MESSAGE_PENDING = "message_pending"
    MESSAGE_START = "message_start"
    MESSAGE_CHUNK = "message_chunk"
    THINKING_CHUNK = "thinking_chunk"
    MESSAGE_PROGRESS = "message_progress"
    STREAM_END = "stream_end"
    MESSAGE_DONE = "message_done"
    MESSAGE_ERROR = "message_error"
    MESSAGE_RETRY = "message_retry"
    IMAGE_PARTIAL_UPDATE = "image_partial_update"

    # === Agent 工具循环 ===
    ROUTING_COMPLETE = "routing_complete"
    AGENT_STEP = "agent_step"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    TOOL_CONFIRM_REQUEST = "tool_confirm_request"
    TOOL_CONFIRM_RESPONSE = "tool_confirm_response"
    TOOL_CONFIRM_QUERY = "tool_confirm_query"
    TOOL_CONFIRM_RECEIPT = "tool_confirm_receipt"
    CONTENT_BLOCK_ADD = "content_block_add"
    SUGGESTIONS_READY = "suggestions_ready"

    # === 文件处理 ===
    FILE_PROCESSING = "file_processing"           # 后端 → 前端：文件处理进度

    # === 表单交互 ===
    FORM_SUBMIT = "form_submit"                   # 前端 → 后端：表单提交
    FORM_SUBMIT_RESULT = "form_submit_result"     # 后端 → 前端：表单提交结果
    CHANGESET_UPDATED = "changeset_updated"       # 后端 → 前端：重新读取 ChangeSet

    # === 用户打断 ===
    STEER_RESULT = "steer_result"                 # 后端 → 前端：追加消息持久化回执
    USER_STEER = "user_steer"                     # 前端 → 后端：打断当前执行
    CONTROL_RESULT = "control_result"             # 后端 → 前端：语义控制结果

    # === 积分变化 ===
    CREDITS_CHANGED = "credits_changed"

    # === 系统消息 ===
    SUBSCRIBE = "subscribe"
    UNSUBSCRIBE = "unsubscribe"
    SUBSCRIBED = "subscribed"

    # === 连接管理 ===
    PING = "ping"
    PONG = "pong"
    ERROR = "error"

    # === 系统相关 ===
    SERVER_RESTARTING = "server_restarting"


# ============================================================
# 基础消息模型
# ============================================================


class WSBaseMessage(BaseModel):
    """WebSocket 基础消息"""
    type: WSMessageType
    payload: Dict[str, Any] = Field(default_factory=dict)
    timestamp: int = Field(description="Unix 时间戳（毫秒）")
    task_id: Optional[str] = None
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None


# ============================================================
# 客户端发送的消息
# ============================================================


class SubscribePayload(BaseModel):
    """订阅消息的 payload"""
    task_id: str
    last_index: int = -1  # 旧客户端字段；现在表示 delivery_seq
    last_delivery_seq: Optional[int] = None


class UnsubscribePayload(BaseModel):
    """取消订阅消息的 payload"""
    task_id: str


class ClientMessage(BaseModel):
    """客户端发送的消息"""
    type: WSMessageType
    payload: Union[SubscribePayload, UnsubscribePayload, Dict[str, Any]] = Field(
        default_factory=dict
    )


# ============================================================
# 统一消息 Payload 模型
# ============================================================


class MessagePendingPayload(BaseModel):
    """任务已提交的 payload"""
    message_id: str
    estimated_time_ms: Optional[int] = None


class MessageStartPayload(BaseModel):
    """开始生成的 payload"""
    model: Optional[str] = None


class MessageChunkPayload(BaseModel):
    """流式内容块的 payload"""
    chunk: str
    accumulated: Optional[str] = None


class MessageProgressPayload(BaseModel):
    """进度更新的 payload"""
    progress: int  # 0-100
    message: Optional[str] = None


class MessageDonePayload(BaseModel):
    """生成完成的 payload"""
    message: Dict[str, Any]  # 完整消息对象
    credits_consumed: Optional[int] = None


class MessageErrorPayload(BaseModel):
    """生成失败的 payload"""
    error: Dict[str, str]  # { code, message }


class CreditsChangedPayload(BaseModel):
    """积分变化的 payload"""
    credits: int
    delta: int
    reason: str
    task_id: Optional[str] = None


class SubscribedPayload(BaseModel):
    """订阅确认的 payload"""
    task_id: str
    accumulated: str = ""
    current_index: int = -1
    delivery_session_id: Optional[str] = None
    stream_id: Optional[str] = None
    execution_attempt: Optional[int] = None
    delivery_status: Optional[str] = None
    next_seq: Optional[int] = None
    snapshot_seq: Optional[int] = None
    events: list[Dict[str, Any]] = Field(default_factory=list)


class ErrorPayload(BaseModel):
    """错误消息的 payload"""
    message: str
    code: Optional[str] = None


class FileProcessingPayload(BaseModel):
    """文件处理进度的 payload

    stage 分为用户可见和内部两类：
    - 用户可见：reading / structuring / indexing / ready / failed
    - 仅内部（不推送）：l2_fixing / l2_retry
    """
    stage: str                          # reading | structuring | indexing | ready | failed
    file: str                           # 文件名
    progress: float = 0.0               # 0.0 ~ 1.0
    message: Optional[str] = None       # 用户可见的进度文案
    details: Dict[str, Any] = Field(default_factory=dict)
