"""
任务管理路由

提供任务查询、恢复等接口
"""

from datetime import datetime, timezone, timedelta
from typing import Dict, Any
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, Path, Request, Response
from loguru import logger
from pydantic import BaseModel, Field

from api.deps import CurrentUser, Database, OrgCtx, ScopedDB
from core.exceptions import (
    AppException,
    NotFoundError,
    ValidationError,
    PermissionDeniedError,
)
from core.limiter import limiter
from services.task_limit_service import release_task_slot


class MarkTaskFailedRequest(BaseModel):
    """标记任务失败请求"""
    reason: str = Field(
        default="用户取消或超时",
        max_length=500,
        description="失败原因"
    )


router = APIRouter(prefix="/tasks", tags=["任务管理"])


def _image_scope(db, ctx):
    from core.db_scope import ScopedDatabaseClient, DatabaseScope, DatabaseAccessKind
    return ScopedDatabaseClient(getattr(db, "_db", db), DatabaseScope(ctx.user_id, ctx.org_id, DatabaseAccessKind.RUNTIME))


class ReplayImageRequest(BaseModel):
    request_id: UUID
    model_config = {"extra": "forbid"}


class ImageEstimateRequest(BaseModel):
    mode: Literal["text_to_image", "image_to_image"]
    model: str | None = None
    aspect_ratio: str = "1:1"
    resolution: str | None = None
    output_format: str = "png"
    background: Literal["opaque", "transparent"] | None = None
    reference_count: int = Field(default=0, ge=0, le=16)
    image_count: int = Field(default=1, ge=1, le=100)
    model_config = {"extra": "forbid"}


@router.post("/image/estimate", summary="服务器图片成本预览（不创建任务）")
async def estimate_image(body: ImageEstimateRequest, ctx: OrgCtx):
    from core.config import get_settings
    from services.handlers.chat_image_request import validate_single_image_request, chat_image_acceptance_allowed
    args=body.model_dump(exclude={"reference_count","image_count"},exclude_none=True)
    try: result=validate_single_image_request({**args,"prompt":"cost preview"},body.reference_count)
    except ValueError as error: raise ValidationError(str(error)) from error
    settings=get_settings()
    total=result["estimated_credits"]*body.image_count
    return {"model":result["model"], "resolution":result["resolution"],
        "per_image_credits":result["estimated_credits"], "total_credits":total,
        "image_count":body.image_count,
        "background":result.get("background"),
        "acceptance_enabled":chat_image_acceptance_allowed(settings, ctx.user_id) and (body.background!="transparent" or settings.chat_image_transparent_enabled),
        "within_budget":total<=settings.chat_image_max_credits,
        "max_concurrent_requests":settings.chat_image_max_requests,
        "max_requests":settings.chat_image_max_requests,"max_credits":settings.chat_image_max_credits}


@router.get("/{root_task_id}/execution", summary="查看原任务真实执行进度")
@limiter.limit("120/minute")
async def get_execution_progress(request: Request, response: Response, root_task_id: UUID, message_id: UUID, ctx: OrgCtx, db: ScopedDB):
    from services.task_execution.progress import read
    response.headers["Cache-Control"] = "no-store"
    return read(db, root_task_id=root_task_id, message_id=message_id, user_id=ctx.user_id, org_id=ctx.org_id)


@router.get("/{task_id}/image", summary="查看聊天图片实际冻结输入")
async def get_image_input(task_id: UUID, ctx: OrgCtx, db: ScopedDB):
    from services.handlers.chat_image_controls import ChatImageControls
    return await ChatImageControls(_image_scope(db, ctx), ctx.user_id, ctx.org_id).details(str(task_id))


@router.post("/{task_id}/image/replay", summary="按原始快照重试图片；失败复用消息，成功创建新版本")
@limiter.limit("15/minute")
async def replay_image(request: Request, task_id: UUID, body: ReplayImageRequest, ctx: OrgCtx, db: ScopedDB):
    from services.handlers.chat_image_controls import ChatImageControls
    return await ChatImageControls(_image_scope(db, ctx), ctx.user_id, ctx.org_id).replay(str(task_id), str(body.request_id))


@router.post("/{task_id}/image/stop", summary="停止尚未领取的聊天图片")
async def stop_image(task_id: UUID, ctx: OrgCtx, db: ScopedDB):
    from services.handlers.chat_image_controls import ChatImageControls
    return await ChatImageControls(_image_scope(db, ctx), ctx.user_id, ctx.org_id).stop(str(task_id))


class ImageFeedbackRequest(BaseModel):
    rating: Literal["helpful", "not_helpful"]
    model_config = {"extra": "forbid"}


@router.put("/{task_id}/image/feedback", summary="记录图片版本反馈")
async def feedback_image(task_id: UUID, body: ImageFeedbackRequest, ctx: OrgCtx, db: ScopedDB):
    from services.handlers.chat_image_controls import ChatImageControls
    return await ChatImageControls(_image_scope(db, ctx), ctx.user_id, ctx.org_id).feedback(str(task_id), body.rating)


def _current_image_attempts(db, tasks):
    """Historical failed attempts must not restore a slot now owned by a retry."""
    image_tasks = [t for t in tasks if (t.get("request_params") or {}).get("_media_request_v1")]
    ids = list({str(t.get("assistant_message_id") or t.get("placeholder_message_id")) for t in image_tasks
                if t.get("assistant_message_id") or t.get("placeholder_message_id")})
    if not ids:
        return tasks
    rows = db.table("messages").select("id,generation_params,context_revision,created_at").in_("id", ids).execute().data
    owners = {str(m["id"]): (m.get("generation_params") or {}).get("task_id") for m in rows}
    revisions = {str(m["id"]): m.get("context_revision") for m in rows}
    created = {str(m["id"]): m.get("created_at") for m in rows}
    result = []
    for task in tasks:
        if not (task.get("request_params") or {}).get("_media_request_v1"):
            result.append(task)
            continue
        message_id = str(task.get("assistant_message_id") or task.get("placeholder_message_id"))
        if owners.get(message_id) == str(task["id"]):
            result.append({**task, "message_context_revision": revisions.get(message_id),
                           "placeholder_created_at": created.get(message_id) or task.get("placeholder_created_at")})
    return result


@router.get("/pending", summary="获取用户活跃任务")
async def get_pending_tasks(
    request: Request,
    ctx: OrgCtx,
    db: ScopedDB,
) -> Dict[str, Any]:
    """
    获取当前用户需要前端恢复/对账的任务

    返回：
    - 进行中的任务 (status in ['pending', 'running', 'paused'])
    - 最近 5 分钟内终结的任务 (status in ['completed', 'failed', 'cancelled'])

    速率限制：每个已认证用户/企业每分钟最多 60 次，跨进程共享计数
    """
    from services.task_status_rate_limit import enforce_task_status_limit
    await enforce_task_status_limit(ctx.user_id, ctx.org_id)
    try:
        cutoff_time = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

        task_fields = (
            "id, external_task_id, client_task_id, conversation_id, type, status, "
            "request_params, credits_locked, placeholder_message_id, "
            "placeholder_created_at, started_at, last_polled_at, "
            "accumulated_content, accumulated_blocks, model_id, error_message, assistant_message_id, created_at"
        )

        # 查询进行中的任务（OrgScopedDB 自动加 org_id 过滤）
        pending_response = db.table("tasks").select(task_fields).eq(
            "user_id", ctx.user_id
        ).in_("status", ["pending", "running", "paused"]).order(
            "started_at", desc=False
        ).execute()

        # 查询最近 5 分钟内终结的任务
        recent_completed_response = db.table("tasks").select(task_fields).eq(
            "user_id", ctx.user_id
        ).in_("status", ["completed", "failed", "cancelled"]).gte(
            "completed_at", cutoff_time
        ).order("started_at", desc=False).execute()

        all_tasks = [task for task in pending_response.data + recent_completed_response.data
            if (task.get("request_params") or {}).get("_media_request_v1", {}).get("origin", {}).get("destination") not in {"skill_trial", "detail_project"}]

        all_tasks = _current_image_attempts(db, all_tasks)
        return {
            "tasks": all_tasks,
            "count": len(all_tasks),
        }
    except (
        ValidationError,
        NotFoundError,
        PermissionDeniedError,
        AppException,
    ):
        raise
    except Exception as e:
        logger.error(
            f"Get pending tasks failed | user_id={ctx.user_id} | error={str(e)}"
        )
        raise AppException(
            code="GET_PENDING_TASKS_ERROR",
            message="获取任务列表失败",
            status_code=500,
        )


@router.get("/{task_id}/content", summary="获取聊天任务累积内容")
@limiter.limit("60/minute")
async def get_chat_task_content(
    request: Request,
    task_id: str,
    ctx: OrgCtx,
    db: ScopedDB,
) -> Dict[str, Any]:
    """获取 chat 类型任务的当前状态和累积内容"""
    try:
        q = db.table("tasks").select(
            "id, status, accumulated_content, error_message, completed_at, "
            "conversation_id, assistant_message_id"
        ).eq("id", task_id).eq("user_id", ctx.user_id)
        if ctx.org_id:
            q = q.eq("org_id", ctx.org_id)
        else:
            q = q.is_("org_id", "null")
        task = q.single().execute()

        if not task.data:
            raise NotFoundError(resource="任务", resource_id=task_id)

        return {
            "task_id": task_id,
            "status": task.data["status"],
            "accumulated_content": task.data.get("accumulated_content"),
            "error_message": task.data.get("error_message"),
            "completed_at": task.data.get("completed_at"),
            "conversation_id": task.data.get("conversation_id"),
            "assistant_message_id": task.data.get("assistant_message_id"),
        }
    except (
        ValidationError,
        NotFoundError,
        PermissionDeniedError,
        AppException,
    ):
        raise
    except Exception as e:
        logger.error(
            f"Get chat task content failed | task_id={task_id} | "
            f"user_id={ctx.user_id} | error={str(e)}"
        )
        raise AppException(
            code="GET_CHAT_TASK_CONTENT_ERROR",
            message="获取任务内容失败",
            status_code=500,
        )


def _anchor_messages_immediately(
    db,
    message_id: str,
    conversation_id: str | None = None,
) -> None:
    """cancel API 同步落锚 messages 表：

    场景 A：message 已存在（chat_handler 在流式过程中已 _upsert）
      - status: streaming → interrupted
      - content 内 running tool_step → cancelled
      - content 末尾追加 interrupt_marker
      - update

    场景 B：message 不存在（chat 任务设计 lazy 创建——
      只有 on_complete 才通过 _upsert_assistant_message 写入。
      cancel 路径跳过了 _upsert，导致 message 行从未存在）
      → 主动 upsert 创建 stub message（含 interrupt_marker），
      保证 history_loader 加载得到中断标记

    详见 docs/document/TECH_用户中断与恢复机制.md §四.2
    """
    import json
    from datetime import datetime, timezone

    try:
        existing = (
            db.table("messages")
            .select("content")
            .eq("id", message_id)
            .execute()
        )
        now_iso = datetime.now(timezone.utc).isoformat()

        if not existing.data:
            # 场景 B：message 不存在 → 创建 stub
            if not conversation_id:
                logger.warning(
                    f"_anchor: message not exist + missing conversation_id, skipping | "
                    f"message_id={message_id}"
                )
                return

            stub_content = [{
                "type": "interrupt_marker",
                "interrupted_at": now_iso,
                "reason": "user_cancel",
            }]
            db.table("messages").upsert({
                "id": message_id,
                "conversation_id": conversation_id,
                "role": "assistant",
                "content": stub_content,
                "status": "interrupted",
                "credits_cost": 0,
            }, on_conflict="id").execute()
            logger.info(
                f"_anchor: created stub interrupted message | "
                f"message_id={message_id} | conv={conversation_id}"
            )
            return

        # 场景 A：message 已存在 → update
        raw_content = existing.data[0].get("content")
        if isinstance(raw_content, str):
            try:
                blocks = json.loads(raw_content)
                if not isinstance(blocks, list):
                    blocks = []
            except (json.JSONDecodeError, TypeError):
                blocks = []
        elif isinstance(raw_content, list):
            blocks = list(raw_content)
        else:
            blocks = []

        for blk in blocks:
            if (
                isinstance(blk, dict)
                and blk.get("type") == "tool_step"
                and blk.get("status") == "running"
            ):
                blk["status"] = "cancelled"
                blk["cancelled_at"] = now_iso

        # 末尾追加 interrupt_marker（仅当尚未存在）
        has_marker = any(
            isinstance(blk, dict) and blk.get("type") == "interrupt_marker"
            for blk in blocks
        )
        if not has_marker:
            blocks.append({
                "type": "interrupt_marker",
                "interrupted_at": now_iso,
                "reason": "user_cancel",
            })

        db.table("messages").update({
            "status": "interrupted",
            "content": blocks,
        }).eq("id", message_id).execute()
    except Exception as e:
        logger.warning(
            f"_anchor_messages_immediately failed | "
            f"message_id={message_id} | error={e}"
        )


@router.post("/cancel-by-message/{message_id}", summary="通过消息ID取消关联任务")
@limiter.limit("60/minute")
async def cancel_task_by_message_id(
    request: Request,
    ctx: OrgCtx,
    db: ScopedDB,
    message_id: str = Path(
        ...,
        regex=r"^[a-zA-Z0-9_-]{1,100}$",
        description="消息ID（占位符消息或助手消息）"
    ),
) -> Dict[str, Any]:
    """
    通过消息 ID 取消关联的后台任务
    """
    try:
        for field in ("placeholder_message_id", "assistant_message_id"):
            q = db.table("tasks").select(
                "id, external_task_id, client_task_id, user_id, conversation_id, "
                "org_id, type, request_params, delivery_context, status"
            ).eq(
                field, message_id
            ).eq("user_id", ctx.user_id).in_(
                "status", ["pending", "running", "paused", "completed"]
            )
            if ctx.org_id:
                q = q.eq("org_id", ctx.org_id)
            else:
                q = q.is_("org_id", "null")
            result = q.execute()

            tasks = [task for task in result.data or [] if task.get('status')!='completed'
                or (task.get('request_params') or {}).get('_agent_task_root')]
            if tasks:
                from services.websocket_manager import ws_manager
                from services.conversation_task import (
                    control_actor_task,
                    is_actor_task,
                )

                actor_tasks_present = False
                media_outcomes = []
                for task in tasks:
                    if (task.get("request_params") or {}).get("_media_request_v1"):
                        actor_tasks_present = True  # child snapshot must not get a chat interrupt marker
                        media_outcomes.append(_image_scope(db,ctx).rpc("stop_queued_chat_image", {"p_task_id":task["id"],"p_org_id":ctx.org_id}).execute().data)
                        continue
                    actor_task = is_actor_task(task)
                    actor_control_outcome = None
                    if actor_task:
                        actor_tasks_present = True
                        control = control_actor_task(
                            db, task, ctx.user_id, ctx.org_id, "cancel",
                        )
                        actor_control_outcome = control.get("outcome")
                        if actor_control_outcome == "terminal":
                            continue
                        from services.conversation_task import actor_control_target
                        task = actor_control_target(task, control)
                    else:
                        db.table("tasks").update({
                            "status": "failed",
                            "error_message": "用户取消了任务",
                            "completed_at": datetime.now(timezone.utc).isoformat(),
                        }).eq("id", task["id"]).execute()

                    # 向运行中的 Agent 循环发送取消信号 + 标记 WS 闸门
                    # 闸门防止"工具鬼显"（旧 task 跑完后向已取消 task_id 推 WS）
                    # 详见 docs/document/TECH_用户中断与恢复机制.md §四.5
                    ext_id = (
                        task.get("client_task_id")
                        or task.get("external_task_id")
                    )
                    if ext_id:
                        # Phase 2: 记录取消起始时刻，供 cancel.latency metric 计算
                        from services.cancel_metrics import (
                            mark_cancel_start,
                            record_cancel_event,
                        )
                        mark_cancel_start(ext_id)
                        record_cancel_event(ext_id, org_id=ctx.org_id)
                        ws_manager.cancel_task(ext_id, org_id=ctx.org_id)
                        await ws_manager.publish_cancelled_gate(
                            ext_id, ctx.org_id, action="set",
                        )

                    # 直接 UPDATE 改 task 终态后，webhook/worker 都会因状态检查跳过 release，
                    # 必须由 cancel 路径主动释放 Redis 槽位（SREM 幂等，handler 再次释放也安全）
                    if not actor_task or actor_control_outcome != "requested":
                        await release_task_slot(task)

                    logger.info(
                        f"Task cancelled by user | task_id={task['id']} | "
                        f"ext={ext_id} | message_id={message_id} | user_id={ctx.user_id}"
                    )

                # 立即同步落锚 messages 表：marker + tool_step cancelled + status='interrupted'
                # 防止 race condition：用户在 chat_handler 后台落锚前发"继续"，
                # 导致 history_loader 检测不到 interrupt_marker → LLM 失忆。
                # 传 conversation_id 让 _anchor 在 message 不存在时（chat lazy 创建）
                # 主动创建 stub。
                # 详见 docs/document/TECH_用户中断与恢复机制.md §四.2
                if not actor_tasks_present:
                    _conv_id = tasks[0].get("conversation_id")
                    _anchor_messages_immediately(db, message_id, conversation_id=_conv_id)

                if media_outcomes:
                    return {"success":True,"cancelled_count":sum(item["outcome"]=="stopped" for item in media_outcomes),"media_outcomes":media_outcomes}
                return {"success": True, "cancelled_count": len(tasks)}

        return {"success": True, "cancelled_count": 0}
    except (
        ValidationError,
        NotFoundError,
        PermissionDeniedError,
        AppException,
    ):
        raise
    except Exception as e:
        logger.error(
            f"Cancel task by message_id failed | message_id={message_id} | "
            f"user_id={ctx.user_id} | error={str(e)}"
        )
        raise AppException(
            code="CANCEL_TASK_BY_MESSAGE_ERROR",
            message="取消任务失败",
            status_code=500,
        )


@router.post("/pause-by-message/{message_id}", summary="通过消息ID暂停关联任务")
@limiter.limit("60/minute")
async def pause_task_by_message_id(
    request: Request,
    ctx: OrgCtx,
    db: ScopedDB,
    message_id: str = Path(
        ...,
        regex=r"^[a-zA-Z0-9_-]{1,100}$",
        description="消息ID（占位符消息或助手消息）",
    ),
) -> Dict[str, Any]:
    """请求暂停 Actor 任务；运行中任务在安全点保存快照。"""
    try:
        from services.conversation_task import is_actor_task, pause_actor_task
        from services.websocket_manager import ws_manager

        for field in ("placeholder_message_id", "assistant_message_id"):
            query = db.table("tasks").select(
                "id, external_task_id, client_task_id, user_id, conversation_id, "
                "org_id, delivery_context, request_params, status"
            ).eq(field, message_id).eq(
                "user_id", ctx.user_id,
            ).in_("status", ["pending", "running", "completed"])
            if ctx.org_id:
                query = query.eq("org_id", ctx.org_id)
            else:
                query = query.is_("org_id", "null")
            result = query.execute()
            tasks = [task for task in result.data or [] if task.get('status')!='completed'
                or (task.get('request_params') or {}).get('_agent_task_root')]
            if not tasks:
                continue

            paused_count = 0
            requested_count = 0
            for task in tasks:
                if not is_actor_task(task):
                    continue
                control = pause_actor_task(db, task, ctx.user_id, ctx.org_id)
                outcome = control.get("outcome")
                from services.conversation_task import actor_control_target
                task = actor_control_target(task, control)
                if outcome in {"paused", "already_paused"}:
                    paused_count += 1
                    await release_task_slot(task)
                elif outcome == "requested":
                    requested_count += 1

                push_task_id = task.get("client_task_id") or task.get("external_task_id")
                if push_task_id:
                    # 立即关闭前端显示闸门，但不提前覆盖数据库快照。
                    ws_manager.cancel_task(push_task_id, org_id=ctx.org_id)
                    await ws_manager.publish_cancelled_gate(
                        str(push_task_id), ctx.org_id, action="set",
                    )

            return {
                "success": True,
                "paused_count": paused_count,
                "requested_count": requested_count,
            }

        return {"success": True, "paused_count": 0, "requested_count": 0}
    except (
        ValidationError,
        NotFoundError,
        PermissionDeniedError,
        AppException,
    ):
        raise
    except Exception as e:
        logger.error(
            f"Pause task by message_id failed | message_id={message_id} | "
            f"user_id={ctx.user_id} | error={str(e)}"
        )
        raise AppException(
            code="PAUSE_TASK_BY_MESSAGE_ERROR",
            message="暂停任务失败",
            status_code=500,
        )


@router.post("/resume-by-message/{message_id}", summary="通过消息ID继续关联任务")
@limiter.limit("60/minute")
async def resume_task_by_message_id(
    request: Request,
    ctx: OrgCtx,
    db: ScopedDB,
    message_id: str = Path(
        ...,
        regex=r"^[a-zA-Z0-9_-]{1,100}$",
        description="消息ID（助手消息）",
    ),
) -> Dict[str, Any]:
    """从最近 ReplayCheckpoint 继续 paused Actor task。"""
    try:
        from services.conversation_task import is_actor_task, resume_actor_task
        from services.conversation_worker import RedisConversationWakeup
        from services.websocket_manager import ws_manager

        query = db.table("tasks").select(
            "id, external_task_id, client_task_id, user_id, conversation_id, "
            "org_id, delivery_context, request_params, status"
        ).eq("assistant_message_id", message_id).eq(
            "user_id", ctx.user_id,
        ).in_("status", ["paused", "completed"])
        if ctx.org_id:
            query = query.eq("org_id", ctx.org_id)
        else:
            query = query.is_("org_id", "null")
        result = query.execute()
        if not result.data:
            return {"success": True, "resumed_count": 0}

        resumed: list[dict[str, Any]] = []
        for task in result.data:
            if task.get('status')=='completed' and not (task.get('request_params') or {}).get('_agent_task_root'):
                continue
            if not is_actor_task(task):
                continue
            outcome = resume_actor_task(db, task, ctx.user_id, ctx.org_id)
            from services.conversation_task import actor_control_target
            task = actor_control_target(task, outcome)
            if outcome.get("outcome") in {
                "resumed", "already_pending", "enqueued", "already_enqueued",
            }:
                push_task_id = task.get("client_task_id") or task.get("external_task_id")
                if push_task_id:
                    await ws_manager.clear_cancelled_gate(
                        str(push_task_id), org_id=ctx.org_id,
                    )
                    await ws_manager.publish_cancelled_gate(
                        str(push_task_id), ctx.org_id, action="clear",
                    )
                await RedisConversationWakeup().publish(
                    str(task["conversation_id"]), ctx.org_id,
                )
                resumed.append({**outcome, "status": "pending"})
            elif outcome.get("outcome") in {
                "busy", "checkpoint_missing", "terminal", "not_resumable",
            }:
                resumed.append(outcome)

        return {
            "success": True,
            "resumed_count": sum(
                1 for item in resumed if item.get("outcome") in {
                    "resumed", "already_pending", "enqueued", "already_enqueued",
                }
            ),
            "tasks": resumed,
        }
    except (
        ValidationError,
        NotFoundError,
        PermissionDeniedError,
        AppException,
    ):
        raise
    except Exception as e:
        logger.error(
            f"Resume task by message_id failed | message_id={message_id} | "
            f"user_id={ctx.user_id} | error={str(e)}"
        )
        raise AppException(
            code="RESUME_TASK_BY_MESSAGE_ERROR",
            message="继续任务失败",
            status_code=500,
        )


@router.post("/{external_task_id}/fail", summary="手动标记任务失败")
@limiter.limit("60/minute")
async def mark_task_failed(
    request: Request,
    ctx: OrgCtx,
    db: ScopedDB,
    external_task_id: str = Path(
        ...,
        regex=r"^[a-zA-Z0-9_-]{1,100}$",
        description="任务ID，只能包含字母、数字、下划线和连字符"
    ),
    body: MarkTaskFailedRequest = MarkTaskFailedRequest(),
) -> Dict[str, Any]:
    """
    手动标记任务为失败状态

    速率限制：每分钟最多 60 次请求
    """
    try:
        # 验证任务属于当前用户 + org 隔离
        q = db.table("tasks").select(
            "id, user_id, conversation_id, org_id, request_params"
        ).eq(
            "external_task_id", external_task_id
        ).eq("user_id", ctx.user_id)
        if ctx.org_id:
            q = q.eq("org_id", ctx.org_id)
        else:
            q = q.is_("org_id", "null")
        task = q.single().execute()

        if not task.data:
            raise NotFoundError(resource="任务", resource_id=external_task_id)
        if (task.data.get("request_params") or {}).get("_media_request_v1"):
            return {"success":True,**_image_scope(db,ctx).rpc("stop_queued_chat_image",{"p_task_id":task.data["id"],"p_org_id":ctx.org_id}).execute().data}

        # 更新状态（带 user_id 过滤防越权）
        db.table("tasks").update({
            "status": "failed",
            "error_message": body.reason,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }).eq("external_task_id", external_task_id).eq(
            "user_id", ctx.user_id
        ).execute()

        # 直接 UPDATE 改 task 终态后，webhook/worker 都会因状态检查跳过 release，
        # 必须由 fail 路径主动释放 Redis 槽位
        await release_task_slot(task.data)

        return {"success": True, "message": "任务已标记为失败"}
    except (
        ValidationError,
        NotFoundError,
        PermissionDeniedError,
        AppException,
    ):
        raise
    except Exception as e:
        logger.error(
            f"Mark task failed error | external_task_id={external_task_id} | "
            f"user_id={ctx.user_id} | reason={body.reason} | error={str(e)}"
        )
        raise AppException(
            code="MARK_TASK_FAILED_ERROR",
            message="标记任务失败时出错",
            status_code=500,
        )
