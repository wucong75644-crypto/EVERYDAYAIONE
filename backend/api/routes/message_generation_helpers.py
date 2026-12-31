"""
消息生成辅助函数

从 message.py 提取的生成业务逻辑，包括：
- 用户消息创建
- retry / regenerate / send 操作处理
- 生成任务启动
- 消息重置
"""

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from loguru import logger

from schemas.message import (
    ContentPart,
    GenerationParams,
    GenerationType,
    Message,
    MessageOperation,
    MessageRole,
    MessageStatus,
    TextPart,
)
# 向后兼容：从 message_helpers.py 重新导出
from api.routes.message_helpers import (  # noqa: F401
    build_generation_params,
    create_user_message,
    reset_message_for_retry,
)


async def handle_retry_operation(
    db,
    conversation_id: str,
    original_message_id: Optional[str],
    gen_type: GenerationType,
    model: Optional[str],
    params: Optional[Dict[str, Any]],
) -> tuple[str, Message]:
    """
    处理 retry 操作

    Args:
        db: 数据库连接
        conversation_id: 对话 ID
        original_message_id: 原消息 ID
        gen_type: 生成类型
        model: 模型 ID
        params: 参数

    Returns:
        (assistant_message_id, assistant_message)

    Raises:
        HTTPException: 验证失败或消息状态不正确
    """
    if not original_message_id:
        raise HTTPException(status_code=400, detail="retry 操作必须提供 original_message_id")

    # 校验原消息状态
    original_msg = db.table("messages").select("id, status, conversation_id").eq(
        "id", original_message_id
    ).maybe_single().execute()

    if not original_msg.data:
        raise HTTPException(status_code=404, detail="原消息不存在")

    if original_msg.data["conversation_id"] != conversation_id:
        raise HTTPException(status_code=403, detail="消息不属于该对话")

    if original_msg.data["status"] != MessageStatus.FAILED.value:
        raise HTTPException(status_code=400, detail="retry 只能用于失败消息")

    # 检查是否有进行中的任务
    existing_task = db.table("tasks").select("id").eq(
        "placeholder_message_id", original_message_id
    ).in_("status", ["pending", "running"]).execute()

    if existing_task.data:
        raise HTTPException(status_code=409, detail="该消息正在处理中，请稍候")

    # 重置消息状态
    assistant_message_id = original_message_id
    assistant_message = await reset_message_for_retry(
        db=db,
        message_id=assistant_message_id,
        gen_type=gen_type,
        model=model,
        params=params,
    )

    return assistant_message_id, assistant_message


async def handle_regenerate_single_operation(
    db,
    conversation_id: str,
    original_message_id: Optional[str],
    params: Optional[Dict[str, Any]],
) -> tuple[str, Message]:
    """
    处理 regenerate_single 操作（单图重新生成）

    复用原消息 ID，仅将 content[image_index] 置为 null 占位。
    不创建用户消息，不创建新 AI 消息。

    Returns:
        (assistant_message_id, assistant_message)

    Raises:
        HTTPException: 验证失败
    """
    if not original_message_id:
        raise HTTPException(status_code=400, detail="regenerate_single 必须提供 original_message_id")

    image_index = params.get("image_index") if params else None
    if image_index is None:
        raise HTTPException(status_code=400, detail="regenerate_single 必须提供 image_index")

    # 校验原消息
    original_msg = db.table("messages").select(
        "id, status, conversation_id, content, generation_params"
    ).eq("id", original_message_id).maybe_single().execute()

    if not original_msg.data:
        raise HTTPException(status_code=404, detail="原消息不存在")

    if original_msg.data["conversation_id"] != conversation_id:
        raise HTTPException(status_code=403, detail="消息不属于该对话")

    msg_status = original_msg.data["status"]
    if msg_status not in (MessageStatus.COMPLETED.value, MessageStatus.FAILED.value):
        raise HTTPException(status_code=400, detail="只能对已完成或已失败的消息重新生成单图")

    # 校验 image_index 合法性
    content = original_msg.data.get("content", [])
    if isinstance(content, str):
        content = json.loads(content)
    gen_params = original_msg.data.get("generation_params", {})
    if isinstance(gen_params, str):
        gen_params = json.loads(gen_params)
    num_images = gen_params.get("num_images", len(content))
    if image_index < 0 or image_index >= num_images:
        raise HTTPException(status_code=400, detail=f"image_index 超出范围 [0, {num_images})")

    # 检查是否有进行中的任务（针对同一张图）
    existing_task = db.table("tasks").select("id").eq(
        "placeholder_message_id", original_message_id
    ).eq("image_index", image_index).in_(
        "status", ["pending", "running"]
    ).execute()
    if existing_task.data:
        raise HTTPException(status_code=409, detail="该图片正在重新生成中，请稍候")

    # 更新 content[image_index] 为进行中占位
    if isinstance(content, list) and image_index < len(content):
        content[image_index] = {"type": "image", "url": None}
        db.table("messages").update({"content": content}).eq("id", original_message_id).execute()

    # 构造返回对象（只提取 type 字段，gen_params 可能含 num_images 等额外字段）
    gen_type_str = gen_params.get("type") if gen_params else None
    generation_params_obj = GenerationParams(type=GenerationType(gen_type_str)) if gen_type_str else None

    assistant_message = Message(
        id=original_message_id,
        conversation_id=conversation_id,
        role=MessageRole.ASSISTANT,
        content=content,
        status=MessageStatus(msg_status),
        created_at=datetime.now(timezone.utc),
        generation_params=generation_params_obj,
    )

    return original_message_id, assistant_message


async def handle_regenerate_or_send_operation(
    db,
    conversation_id: str,
    operation: MessageOperation,
    original_message_id: Optional[str],
    assistant_message_id: Optional[str],
    placeholder_created_at: Optional[datetime],
    gen_type: GenerationType,
    model: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    *, input_message_id: str | None = None, turn_id: str | None = None,
) -> tuple[str, Message]:
    """
    处理 regenerate 或 send 操作

    Args:
        db: 数据库连接
        conversation_id: 对话 ID
        operation: 操作类型
        original_message_id: 原消息 ID
        assistant_message_id: 助手消息 ID
        placeholder_created_at: 占位符创建时间
        gen_type: 生成类型

    Returns:
        (assistant_message_id, assistant_message)

    Raises:
        HTTPException: regenerate 验证失败
    """
    if operation == MessageOperation.REGENERATE and original_message_id:
        # 校验原消息状态（必须是成功消息）
        original_msg = db.table("messages").select("id, status, conversation_id").eq(
            "id", original_message_id
        ).maybe_single().execute()

        if original_msg.data and original_msg.data["status"] == MessageStatus.FAILED.value:
            raise HTTPException(
                status_code=400,
                detail="regenerate 只能用于成功消息，失败消息请用 retry"
            )

    # 生成助手消息 ID
    assistant_message_id = assistant_message_id or str(uuid.uuid4())

    # 构建 generation_params（只设置 type，前端用来判断占位符类型）
    generation_params_obj = GenerationParams(type=gen_type)
    # 扁平化 generation_params（用于返回给前端，包含 aspect_ratio 等渲染参数）
    gen_params_flat: Optional[Dict[str, Any]] = None

    # 所有任务类型（chat / image / image_ecom / video）：placeholder insert 到 messages 表
    # 设计：预创建保证任何时点都能查到 message（防 cancel/失败/刷新 等场景丢消息）
    # - Chat: content=[], status='streaming'（流式 chunk 仍由前端 optimisticMessages 显示，
    #   不读 DB placeholder）
    # - Media: content=[占位文字], status='pending'（前端从 DB 读占位符渲染）
    if gen_type in (
        GenerationType.IMAGE,
        GenerationType.IMAGE_ECOM,
        GenerationType.VIDEO,
        GenerationType.CHAT,
    ):
        _PLACEHOLDER_TEXT_FALLBACK = {
            GenerationType.IMAGE: "图片生成中",
            GenerationType.IMAGE_ECOM: "电商图生成中",
            GenerationType.VIDEO: "视频生成中",
            GenerationType.CHAT: "",  # chat 不需要占位文案
        }
        # 优先使用大脑提供的渲染提示，兜底硬编码
        render = (params or {}).get("_render", {})
        placeholder_text = render.get("placeholder_text") or _PLACEHOLDER_TEXT_FALLBACK[gen_type]

        # 构建 generation_params（包含前端渲染占位符所需的参数）
        gen_params: Dict[str, Any] = {"type": gen_type.value}
        # 🔥 关键：model 必须写入占位符，否则 message_done 丢失时前端无法获取正确模型
        if model:
            gen_params["model"] = model
        if params:
            # 按类型提取前端渲染所需的参数
            _PARAM_KEYS = {
                GenerationType.IMAGE: ("num_images", "aspect_ratio", "resolution", "output_format", "taobao_main_image"),
                GenerationType.IMAGE_ECOM: ("num_images", "aspect_ratio", "taobao_main_image"),
                GenerationType.VIDEO: ("aspect_ratio", "n_frames", "remove_watermark"),
                GenerationType.CHAT: (),  # chat 无渲染参数
            }
            for key in _PARAM_KEYS.get(gen_type, ()):
                if key in params:
                    gen_params[key] = params[key]
            if '_skill_intent' in params:
                gen_params['_skill_intent'] = params['_skill_intent']
            # 写入大脑渲染提示（前端即时读取）
            if "_render" in params:
                gen_params["_render"] = params["_render"]

        gen_params_flat = gen_params  # 保存完整扁平参数，用于返回给前端

        # chat 用 streaming 状态 + 空 content；media 用 pending 状态 + 占位文字
        is_chat = gen_type == GenerationType.CHAT
        placeholder_data = {
            "id": assistant_message_id,
            "conversation_id": conversation_id,
            "role": MessageRole.ASSISTANT.value,
            "content": [] if is_chat else [{"type": "text", "text": placeholder_text}],
            "status": MessageStatus.STREAMING.value if is_chat else MessageStatus.PENDING.value,
            "generation_params": gen_params,
            "credits_cost": 0,
        }
        # Preserve the known input even if provider setup fails before
        # binding the task. The original binding RPC still checks both IDs.
        if input_message_id and turn_id:
            placeholder_data.update(reply_to_message_id=input_message_id, turn_id=turn_id)
        if placeholder_created_at:
            placeholder_data["created_at"] = placeholder_created_at.isoformat()

        try:
            db.table("messages").insert(placeholder_data).execute()
            logger.info(
                f"Placeholder saved to DB | "
                f"message_id={assistant_message_id} | type={gen_type.value}"
            )
        except Exception as e:
            # 任务 Turn 绑定必须能找到真实的助手消息，不能继续使用虚拟占位符。
            logger.warning(
                f"Failed to save placeholder to DB, aborting generation | "
                f"message_id={assistant_message_id} | error={e}"
            )
            raise

    # 构造返回用的 Message 对象
    # media 类型使用扁平 gen_params（包含 aspect_ratio 等前端占位符渲染参数）
    final_gen_params = GenerationParams(**gen_params_flat) if gen_params_flat else generation_params_obj
    assistant_message = Message(
        id=assistant_message_id,
        conversation_id=conversation_id,
        role=MessageRole.ASSISTANT,
        content=[],
        status=MessageStatus.PENDING,
        created_at=placeholder_created_at or datetime.now(timezone.utc),
        generation_params=final_gen_params,
    )

    return assistant_message_id, assistant_message


async def prepare_assistant_message(
    db: Any,
    conversation_id: str,
    body: Any,
    gen_type: GenerationType,
    *, input_message_id: str | None = None, turn_id: str | None = None,
) -> tuple[str, Message]:
    """按操作类型创建或重置本次生成使用的助手消息。"""
    if body.operation == MessageOperation.RETRY:
        return await handle_retry_operation(
            db, conversation_id, body.original_message_id,
            gen_type, body.model, body.params,
        )
    if body.operation == MessageOperation.REGENERATE_SINGLE:
        return await handle_regenerate_single_operation(
            db, conversation_id, body.original_message_id, body.params,
        )
    return await handle_regenerate_or_send_operation(
        db=db,
        conversation_id=conversation_id,
        operation=body.operation,
        original_message_id=body.original_message_id,
        assistant_message_id=body.assistant_message_id,
        placeholder_created_at=body.placeholder_created_at,
        gen_type=gen_type,
        model=body.model,
        params=body.params,
        input_message_id=input_message_id, turn_id=turn_id,
    )


async def start_generation_task(
    db,
    handler,
    assistant_message_id: str,
    conversation_id: str,
    user_id: str,
    content: List[ContentPart],
    model: Optional[str],
    params: Optional[Dict[str, Any]],
    client_task_id: Optional[str],
    placeholder_created_at: Optional[datetime],
    operation: MessageOperation,
    input_message_id: str,
    turn_id: str,
    execution_mode: str = "serial",
    single_file_grant=None,
    image_grant=None,
    image_target=None,
) -> str:
    """
    启动生成任务

    Args:
        db: 数据库连接
        handler: Handler 实例
        assistant_message_id: 助手消息 ID
        conversation_id: 对话 ID
        user_id: 用户 ID
        content: 内容
        model: 模型 ID
        params: 参数
        client_task_id: 客户端任务 ID
        placeholder_created_at: 占位符创建时间
        operation: 操作类型

    Returns:
        external_task_id: 外部任务 ID
    """
    from services.handlers.base import TaskMetadata

    # 日志：接收到的 client_task_id
    logger.info(
        f"[message.py] Starting task | "
        f"operation={operation} | "
        f"client_task_id={client_task_id} | "
        f"assistant_message_id={assistant_message_id}"
    )

    # 构建元数据
    metadata = TaskMetadata(
        client_task_id=client_task_id,
        placeholder_created_at=placeholder_created_at,
        input_message_id=input_message_id,
        turn_id=turn_id,
        execution_mode=execution_mode,
        single_file_grant=single_file_grant,
        image_grant=image_grant,
        image_target=image_target,
    )

    # 构建纯业务参数（排除元数据字段）
    business_params = {}
    if params:
        for k, v in params.items():
            if k not in {"client_task_id", "placeholder_created_at"}:
                business_params[k] = v

    # 添加 model（如果有）
    if model:
        business_params["model"] = model

    # 添加 operation（handler 用于区分 regenerate_single 等操作）
    business_params["operation"] = operation.value

    # 启动任务
    external_task_id = await handler.start(
        message_id=assistant_message_id,
        conversation_id=conversation_id,
        user_id=user_id,
        content=content,
        params=business_params,
        metadata=metadata,
    )

    # 确定返回的 client_task_id
    final_client_task_id = client_task_id or external_task_id

    # 日志：返回给前端的 task_id
    logger.info(
        f"[message.py] Task started | "
        f"client_task_id={final_client_task_id} | "
        f"external_task_id={external_task_id} | "
        f"assistant_message_id={assistant_message_id}"
    )

    # 更新消息的 task_id（retry 和 regenerate_single 操作，因为消息已存在）
    if operation in (MessageOperation.RETRY, MessageOperation.REGENERATE_SINGLE):
        db.table("messages").update({
            "task_id": final_client_task_id,
        }).eq("id", assistant_message_id).execute()

    return external_task_id


def finalize_image_request_failure(
    db,
    message_id: str,
    operation: MessageOperation,
    params: Optional[Dict[str, Any]],
    error_code: str,
    error_message: str,
) -> None:
    """将尚未创建外部任务的图片请求收尾成可持久化的失败媒体消息。"""
    failure_part = {
        "type": "image",
        "url": None,
        "failed": True,
        "error": error_message,
    }
    request_params = params or {}

    if operation == MessageOperation.REGENERATE_SINGLE:
        result = db.table("messages").select("content").eq(
            "id", message_id
        ).maybe_single().execute()
        content = result.data.get("content", []) if result.data else []
        if isinstance(content, str):
            content = json.loads(content)
        image_index = int(request_params.get("image_index", 0))
        if not isinstance(content, list):
            content = []
        while len(content) <= image_index:
            content.append({"type": "image", "url": None})
        content[image_index] = failure_part
        has_success = any(
            part.get("type") == "image" and part.get("url")
            for part in content if isinstance(part, dict)
        )
        status = MessageStatus.COMPLETED.value if has_success else MessageStatus.FAILED.value
    else:
        num_images = max(1, min(4, int(request_params.get("num_images", 1))))
        content = [dict(failure_part) for _ in range(num_images)]
        status = MessageStatus.FAILED.value

    db.table("messages").update({
        "content": content,
        "status": status,
        "is_error": False,
    }).eq("id", message_id).execute()
    logger.warning(
        f"Image request finalized as media failure | message_id={message_id} | "
        f"operation={operation.value} | code={error_code}"
    )
