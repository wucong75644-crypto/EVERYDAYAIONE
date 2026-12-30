"""
Handler 基类

统一的消息处理器抽象接口。
所有类型（chat/image/video/audio）的 Handler 都继承此类。

积分处理：
- Chat: 完成后按实际 token 扣除
- Image/Video: 开始前预扣，完成后确认，失败后退回
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from datetime import datetime
import uuid

from loguru import logger


from schemas.message import (
    ContentPart,
    GenerationType,
    Message,
    TextPart,
)
from .mixins import TaskMixin, CreditMixin, MessageMixin

if TYPE_CHECKING:
    from services.handlers.context_snapshot import ContextAnchor


@dataclass
class TaskMetadata:
    """
    任务元数据（与业务参数分离）

    这些字段在数据库中有专门的列，不应混入 request_params
    """
    client_task_id: Optional[str] = None
    placeholder_created_at: Optional[datetime] = None
    input_message_id: Optional[str] = None
    turn_id: Optional[str] = None
    execution_mode: str = "serial"
    context_anchor: Optional["ContextAnchor"] = None
    image_grant: Any = None
    image_target: Optional[Dict[str, Any]] = None


class BaseHandler(TaskMixin, CreditMixin, MessageMixin, ABC):
    """
    统一的消息处理器基类

    职责：
    1. 创建助手消息占位符
    2. 启动生成任务（同步/异步）
    3. 处理完成/错误回调
    4. 推送 WebSocket 消息

    继承自：
    - TaskMixin: 任务状态管理
    - CreditMixin: 积分管理
    - MessageMixin: 消息处理
    """

    def __init__(self, db):
        self.db = db
        self.org_id: str | None = None
        self.request_ctx: "RequestContext | None" = None

    @property
    @abstractmethod
    def handler_type(self) -> GenerationType:
        """Handler 类型"""
        pass

    @abstractmethod
    async def start(
        self,
        message_id: str,
        conversation_id: str,
        user_id: str,
        content: List[ContentPart],
        params: Dict[str, Any],
        metadata: TaskMetadata,
    ) -> str:
        """
        启动处理任务

        Args:
            message_id: 助手消息 ID（占位符）
            conversation_id: 对话 ID
            user_id: 用户 ID
            content: 用户输入内容
            params: 业务参数（纯净，不包含元数据）
            metadata: 任务元数据（client_task_id、placeholder_created_at）

        Returns:
            task_id: 任务 ID（通常是 metadata.client_task_id 或生成的新 ID）
        """
        pass

    @abstractmethod
    async def on_complete(
        self,
        task_id: str,
        result: List[ContentPart],
        credits_consumed: int = 0,
    ) -> Message:
        """
        完成回调

        Args:
            task_id: 任务 ID
            result: 生成结果（ContentPart 数组）
            credits_consumed: 消耗积分

        Returns:
            更新后的消息
        """
        pass

    @abstractmethod
    async def on_error(
        self,
        task_id: str,
        error_code: str,
        error_message: str,
    ) -> Message:
        """
        错误回调

        Args:
            task_id: 任务 ID
            error_code: 错误代码
            error_message: 错误信息

        Returns:
            更新后的消息
        """
        pass

    # ========================================
    # 辅助方法
    # ========================================

    def _serialize_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        序列化业务参数用于 JSON 存储

        功能：
        1. 转换 datetime 为 ISO 字符串
        2. 转换 Pydantic 模型为字典
        3. 过滤 None 值
        4. 保留基础类型（str/int/float/bool/list/dict）

        Args:
            params: 业务参数字典（不包含元数据）

        Returns:
            序列化后的参数字典
        """
        serialized = {}

        for key, value in params.items():
            # 跳过 None 值
            if value is None:
                continue

            # 处理特殊类型
            if isinstance(value, datetime):
                serialized[key] = value.isoformat()
            elif hasattr(value, "model_dump"):  # Pydantic 模型
                serialized[key] = value.model_dump()
            elif isinstance(value, (list, dict, str, int, float, bool)):
                serialized[key] = value
            else:
                # 其他类型尝试转字符串
                logger.warning(
                    f"Unknown param type: {key}={type(value).__name__}, converting to str"
                )
                serialized[key] = str(value)

        return serialized

    def _build_task_data(
        self,
        task_id: str,
        message_id: str,
        conversation_id: str,
        user_id: str,
        task_type: str,
        status: str,
        model_id: str,
        request_params: Dict[str, Any],
        metadata: TaskMetadata,
        credits_locked: int = 0,
        transaction_id: Optional[str] = None,
        image_index: Optional[int] = None,
        batch_id: Optional[str] = None,
        local_task_id: Optional[str] = None,
        defer_external_task_id: bool = False,
    ) -> Dict[str, Any]:
        """
        构建标准 task_data 结构（所有 Handler 共用）

        Args:
            task_id: 外部任务 ID
            message_id: 占位符消息 ID
            conversation_id: 对话 ID
            user_id: 用户 ID
            task_type: 任务类型（chat/image/video）
            status: 初始状态（running/pending）
            model_id: 模型 ID
            request_params: 业务参数（已序列化）
            metadata: 任务元数据
            credits_locked: 锁定积分（仅 image/video）
            transaction_id: 积分事务 ID（仅 image/video）
            image_index: 图片在批次中的位置（0~3），仅图片任务
            batch_id: 批次 ID（同批次 task 共享），仅图片任务
            local_task_id: 本地任务 ID；未传时保持原有自动生成行为
            defer_external_task_id: 任务尚未提交 Provider 时暂不写入外部任务 ID

        Returns:
            标准 task_data 字典
        """
        # 从 request_params 提取 org_id（路由层注入），不存入 request_params
        org_id = request_params.pop("_org_id", None) if request_params else None

        task_data = {
            "id": local_task_id or str(uuid.uuid4()),
            "external_task_id": None if defer_external_task_id else task_id,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "org_id": org_id,
            "type": task_type,
            "status": status,
            "model_id": model_id,
            "placeholder_message_id": message_id,
            "assistant_message_id": message_id,
            "request_params": request_params,
            # 元数据字段
            "client_task_id": metadata.client_task_id,
            "placeholder_created_at": (
                metadata.placeholder_created_at.isoformat()
                if metadata.placeholder_created_at
                else None
            ),
        }

        # 可选字段（仅 image/video）
        if credits_locked > 0:
            task_data["credits_locked"] = credits_locked
        if transaction_id:
            task_data["credit_transaction_id"] = transaction_id

        # 多图批次字段（仅图片任务）
        if image_index is not None:
            task_data["image_index"] = image_index
        if batch_id:
            task_data["batch_id"] = batch_id

        return task_data

    def _insert_task_with_turn_binding(
        self,
        task_data: Dict[str, Any],
        metadata: TaskMetadata,
    ) -> Optional["ContextAnchor"]:
        """插入任务，并在需要时原子绑定输入 Turn 和上下文基线。"""
        from services.turn_binding import insert_task_with_turn_binding

        anchor = insert_task_with_turn_binding(
            self.db, task_data, metadata.input_message_id,
            metadata.turn_id, metadata.execution_mode,
        )
        metadata.context_anchor = anchor
        return anchor

    def _build_callback_url(self, provider_value: str) -> Optional[str]:
        """
        构建回调 URL，未配置则返回 None

        URL 格式：{base_url}/api/webhook/{provider}
        不同 Provider 走不同的回调路由。

        Args:
            provider_value: Provider 枚举值（如 "kie"、"google"）

        Returns:
            完整回调 URL，或 None（退回纯轮询模式）
        """
        from core.config import get_settings

        settings = get_settings()
        base_url = settings.callback_base_url
        callback_token = settings.callback_token
        if not base_url:
            return None
        if not callback_token:
            logger.error(
                "Webhook callback disabled: CALLBACK_TOKEN is not configured | "
                f"provider={provider_value}"
            )
            return None
        # 去掉末尾斜杠
        from urllib.parse import quote
        return (
            f"{base_url.rstrip('/')}/api/webhook/{provider_value}"
            f"?token={quote(callback_token, safe='')}"
        )

    def _extract_text_content(self, content: List[ContentPart]) -> str:
        """从 ContentPart 数组提取文本"""
        for part in content:
            if isinstance(part, TextPart):
                return part.text
            if isinstance(part, dict) and part.get("type") == "text":
                return part.get("text", "")
        return ""

    def _extract_image_url(self, content: List[ContentPart]) -> Optional[str]:
        """从 ContentPart 数组提取第一张图片 URL（单图场景：chat/video）"""
        from schemas.message import ImagePart
        for part in content:
            if isinstance(part, ImagePart):
                return part.original_url or part.download_url or part.preview_url or part.url
            if isinstance(part, dict) and part.get("type") == "image":
                return (
                    part.get("original_url")
                    or part.get("download_url")
                    or part.get("preview_url")
                    or part.get("url")
                )
        return None

    def _extract_image_urls(self, content: List[ContentPart]) -> List[str]:
        """从 ContentPart 数组提取所有图片 URL（多图场景：image editing）"""
        from schemas.message import ImagePart
        urls: List[str] = []
        for part in content:
            if isinstance(part, ImagePart):
                url = part.original_url or part.download_url or part.preview_url or part.url
                if url:
                    urls.append(url)
            elif isinstance(part, dict) and part.get("type") == "image":
                url = (
                    part.get("original_url")
                    or part.get("download_url")
                    or part.get("preview_url")
                    or part.get("url")
                )
                if url:
                    urls.append(url)
        return urls

    def _extract_file_urls(self, content: List[ContentPart]) -> List[str]:
        """从 ContentPart 数组提取「图片类」FilePart 的 URL（供多模态 image_url 块）。

        按 mime_type 分流：仅 image/* 的 FilePart.url 返回。
        PDF/Excel/Word/Zip 等非图片不再被错塞进 image_url 块给视觉模型。
        """
        from schemas.message import FilePart
        urls: List[str] = []
        for part in content:
            if isinstance(part, FilePart) and part.url:
                mime = (part.mime_type or "").lower()
                if mime.startswith("image/"):
                    urls.append(part.url)
            elif isinstance(part, dict) and part.get("type") == "file":
                url = part.get("url")
                mime = (part.get("mime_type") or "").lower()
                if url and mime.startswith("image/"):
                    urls.append(url)
        return urls

    def _extract_workspace_files(self, content: List[ContentPart]) -> List[Dict[str, Any]]:
        """提取所有含 workspace_path 的附件（FilePart + ImagePart 统一处理）。

        统一上传链路后图片也带 workspace_path，需一并收集，
        用于：
          - 注册到 file_path_cache（让 file_search/file_analyze 等工具能按文件名匹配）
          - 生成 <attachments> XML 块（让 LLM 看到文件名 + status 行动指引）
        """
        from schemas.message import FilePart, ImagePart
        files: List[Dict[str, Any]] = []
        for part in content:
            wp = None
            if isinstance(part, FilePart) and part.workspace_path:
                wp = {
                    "asset_id": part.asset_id,
                    "workspace_path": part.workspace_path,
                    "name": part.name,
                    "size": part.size,
                    "mime_type": part.mime_type,
                    "url": part.url,
                }
            elif isinstance(part, ImagePart) and part.workspace_path:
                wp = {
                    "workspace_path": part.workspace_path,
                    "name": part.name or "",
                    "size": part.size,
                    "mime_type": part.mime_type or "image/*",
                    "url": part.original_url or part.download_url or part.preview_url or part.url or "",
                    "width": part.width,
                    "height": part.height,
                    "asset_id": part.asset_id,
                    "source_message_id": part.source_message_id,
                    "source_content_index": part.source_content_index,
                    "source_task_id": part.source_task_id,
                }
            elif isinstance(part, dict):
                ptype = part.get("type")
                if ptype == "file" and part.get("workspace_path"):
                    wp = {
                        "asset_id": part.get("asset_id"),
                        "workspace_path": part["workspace_path"],
                        "name": part.get("name", ""),
                        "size": part.get("size"),
                        "mime_type": part.get("mime_type", ""),
                        "url": part.get("url", ""),
                    }
                elif ptype == "image" and part.get("workspace_path"):
                    wp = {
                        "workspace_path": part["workspace_path"],
                        "name": part.get("name", "") or "",
                        "size": part.get("size"),
                        "mime_type": part.get("mime_type", "") or "image/*",
                        "url": (
                            part.get("original_url")
                            or part.get("download_url")
                            or part.get("preview_url")
                            or part.get("url", "")
                            or ""
                        ),
                        "width": part.get("width"),
                        "height": part.get("height"),
                        **{key: part.get(key) for key in ("asset_id", "source_message_id", "source_content_index", "source_task_id")},
                    }
            if wp:
                files.append(wp)
        return files

    # ========================================
    # 智能重试方法
    # ========================================

    async def _route_retry(
        self,
        retry_ctx: "RetryContext",
        *, excluded_models=(),
    ) -> Optional["RoutingDecision"]:
        """调用千问大脑重新路由，选择替代模型"""
        from services.intent_router import IntentRouter, RoutingDecision

        router = IntentRouter()
        try:
            return await router.route_retry(
                original_content=retry_ctx.original_content,
                generation_type=retry_ctx.generation_type,
                failed_models=retry_ctx.failed_models,
                error_message=retry_ctx.failed_attempts[-1]["error"],
                **({"excluded_models": list(excluded_models)} if excluded_models else {}),
            )
        except Exception as e:
            logger.warning(f"Retry routing failed | error={e}")
            return None
        finally:
            await router.close()

    def _build_retry_context(
        self,
        params: Dict[str, Any],
        content: List[ContentPart],
        model_id: str,
        error: str,
        existing_ctx: Optional["RetryContext"] = None,
    ) -> Optional["RetryContext"]:
        """从 params 构建或更新重试上下文"""
        from services.intent_router import RetryContext

        is_smart = params.get("_is_smart_mode", False)
        if not is_smart:
            return None

        if existing_ctx:
            existing_ctx.add_failure(model_id, error)
            return existing_ctx

        text_content = self._extract_text_content(content)
        ctx = RetryContext(
            is_smart_mode=True,
            original_content=text_content,
            generation_type=self.handler_type,
        )
        ctx.add_failure(model_id, error)
        return ctx

    async def _send_retry_notification(
        self,
        task_id: str,
        conversation_id: str,
        user_id: str,
        new_model: str,
        attempt: int,
    ) -> None:
        """推送重试通知给前端"""
        from schemas.websocket import build_message_retry
        from services.websocket_manager import ws_manager

        retry_msg = build_message_retry(
            task_id=task_id,
            conversation_id=conversation_id,
            new_model=new_model,
            attempt=attempt,
        )
        await ws_manager.send_to_task_or_user(task_id, user_id, retry_msg, org_id=self.org_id)

    # ========================================
    # 知识库钩子（fire-and-forget）
    # ========================================

    async def _record_knowledge_metric(self, **kwargs) -> None:
        """记录任务指标到知识库（fire-and-forget）"""
        try:
            from services.knowledge_service import record_metric
            await record_metric(**kwargs)
        except Exception as e:
            logger.debug(f"Knowledge metric record skipped | error={e}")

    async def _extract_retry_knowledge(
        self, *, task_type: str, model_id: str, retry_from_model: str,
    ) -> None:
        """重试成功时提取知识（模型对比经验）"""
        try:
            from services.knowledge_extractor import extract_and_save
            await extract_and_save(
                task_type=task_type, model_id=model_id, status="retry_success",
                retry_from_model=retry_from_model,
            )
        except Exception as e:
            logger.debug(f"Knowledge retry extraction skipped | error={e}")

    async def _extract_failure_knowledge(
        self, *, task_type: str, model_id: str, error_message: str,
    ) -> None:
        """任务失败时提取知识（失败模式）"""
        try:
            from services.knowledge_extractor import extract_and_save
            await extract_and_save(
                task_type=task_type, model_id=model_id, status="failed",
                error_message=error_message,
            )
        except Exception as e:
            logger.debug(f"Knowledge failure extraction skipped | error={e}")

    # ========================================
    # 任务管理方法 → TaskMixin
    # 积分相关方法 → CreditMixin
    # 消息处理方法 → MessageMixin
    # ========================================

    # ========================================
    # 抽象方法（子类必须实现）
    # ========================================

    @abstractmethod
    def _convert_content_parts_to_dicts(self, result: List[ContentPart]) -> List[Dict[str, Any]]:
        """
        转换 ContentPart 为字典（子类实现）

        Args:
            result: ContentPart 列表

        Returns:
            字典列表
        """
        pass

    @abstractmethod
    async def _handle_credits_on_complete(
        self,
        task: Dict[str, Any],
        credits_consumed: int,
    ) -> int:
        """
        完成时的积分处理（子类实现）

        Args:
            task: 任务数据
            credits_consumed: 消耗的积分

        Returns:
            实际扣除的积分数
        """
        pass

    @abstractmethod
    async def _handle_credits_on_error(self, task: Dict[str, Any]) -> None:
        """
        错误时的积分处理（子类实现）

        Args:
            task: 任务数据
        """
        pass
