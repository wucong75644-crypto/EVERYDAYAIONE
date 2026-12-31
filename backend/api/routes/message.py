"""
统一消息路由

提供统一的消息生成入口 /messages/generate。
支持聊天、图片、视频等多种生成类型。
"""

import asyncio
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from loguru import logger

from api.deps import CurrentUser, CurrentUserId, Database, OrgCtx, ScopedDB, TaskLimitSvc
from core.limiter import limiter, RATE_LIMITS
from core.exceptions import AppException
from schemas.message import (
    ConversationControlResponse,
    DeleteMessageResponse,
    GenerateRequest,
    GenerateResponse,
    GenerationType,
    Message,
    MessageListResult,
    MessageOperation,
    MessageResponse,
    MessageSearchResult,
)
from services.message_service import MessageService
from services.conversation_service import ConversationService
from services.handlers import get_handler
from services.user_activity_service import record_user_activity
from services.message_idempotency_service import MessageIdempotencyService

from api.routes.message_generation_helpers import (
    handle_retry_operation,
    handle_regenerate_or_send_operation,
    handle_regenerate_single_operation,
    start_generation_task,
    create_user_message,
    finalize_image_request_failure,
    prepare_assistant_message,
)
from api.routes.message_turn_anchors import resolve_existing_turn_anchor, validate_replay
from api.routes.message_request_preparation import (
    prepare_generation_request,
    resolve_generation_context,
)
from services.conversation_control_router import (
    ControlAction,
    ConversationControlRouter,
)
from services.conversation_control_service import (
    execute_control_action,
    load_control_tasks,
)

# 向后兼容别名：test_placeholder_to_db.py 使用了带下划线前缀的名称
_handle_retry_operation = handle_retry_operation
_handle_regenerate_or_send_operation = handle_regenerate_or_send_operation
_start_generation_task = start_generation_task
_create_user_message = create_user_message

router = APIRouter(prefix="/conversations/{conversation_id}/messages", tags=["消息"])
message_router = APIRouter(prefix="/messages", tags=["消息"])


def get_message_service(db: ScopedDB) -> MessageService:
    """获取消息服务实例（租户隔离）"""
    return MessageService(db)


def get_conversation_service(db: ScopedDB) -> ConversationService:
    """获取对话服务实例（租户隔离）"""
    return ConversationService(db)


# ============================================================
# 智能路由
# ============================================================


    # _resolve_generation_type / _legacy_resolve 已移除
    # Web 端保留显式类型/媒体模型/命令；其余自由文本由 ChatHandler 工具循环处理。
    # 企微端仍通过 wecom_ai_mixin 调用 AgentLoop


# ============================================================
# 用户反馈信号
# ============================================================


def _record_user_feedback_signal(
    db,
    user_id: str,
    operation: str,
    model: str | None,
    gen_type: str,
    original_message_id: str | None,
    conversation_id: str,
) -> None:
    """记录用户反馈信号到 knowledge_metrics（fire-and-forget）"""

    async def _do_record() -> None:
        try:
            # 从原消息提取原始模型
            original_model = None
            if original_message_id:
                try:
                    orig = db.table("messages").select(
                        "generation_params"
                    ).eq("id", original_message_id).maybe_single().execute()
                    if orig and orig.data:
                        import json as _json
                        gp = orig.data.get("generation_params") or {}
                        if isinstance(gp, str):
                            gp = _json.loads(gp)
                        original_model = gp.get("model")
                except Exception as e:
                    logger.warning(
                        f"Failed to get original model | msg_id={original_message_id} | {e}"
                    )

            from services.knowledge_service import record_metric
            await record_metric(
                task_type="user_feedback",
                model_id=model or "unknown",
                status="success",
                user_id=user_id,
                params={
                    "feedback_type": operation,
                    "original_model": original_model,
                    "new_model": model,
                    "original_task_type": gen_type,
                    "original_message_id": original_message_id,
                    "conversation_id": conversation_id,
                },
            )
        except Exception as e:
            logger.debug(f"User feedback signal record skipped | error={e}")

    asyncio.create_task(_do_record())


# ============================================================
# 统一消息生成 API
# ============================================================


@router.post(
    "/generate",
    response_model=GenerateResponse | ConversationControlResponse,
    summary="统一消息生成",
)
@limiter.limit(RATE_LIMITS["message_stream"])
async def generate_message(
    request: Request,
    conversation_id: str,
    body: GenerateRequest,
    ctx: OrgCtx,
    db: ScopedDB,
    task_limit_service: TaskLimitSvc,
):
    """
    统一消息生成入口

    根据 generation_type 或 content 自动路由到对应 Handler：
    - chat: 流式聊天（WebSocket 推送）
    - image: 图片生成（异步任务）
    - video: 视频生成（异步任务）

    支持三种操作：
    - send: 发送新消息（创建用户消息 + 创建 AI 消息）
    - retry: 重试失败的 AI 消息（不创建用户消息 + 原地更新）
    - regenerate: 重新生成成功的 AI 消息（创建用户消息 + 创建 AI 消息）
    """
    return await _submit_generation(request, conversation_id, body, ctx, db, task_limit_service)


async def _submit_generation(request, conversation_id, body, ctx, db, task_limit_service):
    user_id = ctx.user_id

    from services.chat_quotes import verify_submission_sources
    verify_submission_sources(db, user_id, ctx.org_id, conversation_id, body)
    idempotency_service = MessageIdempotencyService(db, user_id, ctx.org_id)
    idempotency_claim = idempotency_service.claim(request, conversation_id, body)
    if idempotency_claim and idempotency_claim.replay_response:
        return idempotency_claim.replay_response

    # 1. 检查任务限制，获取 slot_id
    slot_id: str | None = None
    slot_handed_off = False
    try:
        if task_limit_service:
            slot_id = await task_limit_service.check_and_acquire(
                user_id, conversation_id, org_id=ctx.org_id,
            )

        if slot_id:
            if body.params is None:
                body.params = {}
            body.params["_task_slot_id"] = slot_id

        restricted = {}
        if getattr(body, "single_file_ref", None):
            from services.single_file_turn import prepare_grant
            restricted["single_file_grant"] = await asyncio.to_thread(
                prepare_grant, db, ctx, conversation_id, body.single_file_ref, idempotency_claim)
        response = await _do_generate_message(
            **restricted,
            request=request,
            conversation_id=conversation_id,
            body=body,
            ctx=ctx,
            db=db,
            user_id=user_id,
        )
        # 控制命令没有创建新任务，不能吞掉本次临时 slot。
        slot_handed_off = not isinstance(response, ConversationControlResponse)
        idempotency_service.complete(idempotency_claim, response)
        return response
    except AppException as exc:
        idempotency_service.fail(idempotency_claim, exc)
        raise
    except Exception as exc:
        idempotency_service.fail_unexpected(idempotency_claim, exc)
        raise
    finally:
        if not slot_handed_off and slot_id and task_limit_service:
            await task_limit_service.release(
                user_id, conversation_id,
                org_id=ctx.org_id, slot_id=slot_id,
            )


async def _do_generate_message(
    request: Request,
    conversation_id: str,
    body: GenerateRequest,
    ctx: OrgCtx,
    db: ScopedDB,
    user_id: str,
    single_file_grant=None,
) -> GenerateResponse | ConversationControlResponse:
    """generate_message 的实际执行逻辑（拆分以支持 try/except 槽位释放）"""

    # Take the grant out of general/model parameters before saving either message.
    image_grant = image_target = None
    if body.params is not None and 'image_grant' in body.params:
        from core.config import get_settings
        from services.task_execution.chat_grant import ImageGrant
        if get_settings().new_chat_task_protocol != 'model_directed':
            raise AppException('IMAGE_GRANT_UNAVAILABLE', '当前聊天无法授权本次生图。', 422)
        image_grant = ImageGrant.model_validate(body.params.pop('image_grant'))
    from services.chat_audio import authorize_recording
    await authorize_recording(body, user_id, ctx.org_id)

    from services.skills.message_source import SOURCE, REPLACEMENT, read_reply, read_replacement
    verified_replacement = False
    if body.params is not None:
        body.params.pop(SOURCE, None)
        body.params.pop('_regenerated_input_id', None)
        if REPLACEMENT in body.params:
            gen_type = await resolve_generation_context(request, body)
            if (body.operation != MessageOperation.SEND or gen_type != GenerationType.CHAT
                    or 'skill_draft_source_message_id' in body.params
                    or not any(getattr(part, 'text', '').strip() for part in body.content
                               if getattr(part, 'type', None) == 'text')):
                raise AppException('SKILL_REPLACEMENT_INVALID', '请在聊天中单独说明如何修改所选候选', 422)
            try:
                source, _ = await asyncio.to_thread(read_replacement, db, user_id, ctx.org_id,
                                                    conversation_id, body.params.pop(REPLACEMENT))
            except HTTPException as exc:
                raise AppException('SKILL_REPLACEMENT_UNAVAILABLE', str(exc.detail), exc.status_code) from None
            body.params[SOURCE] = source
            verified_replacement = True

    # 控制语义不是新的业务 turn。先读取现有 Actor 状态，再让专用
    # Function Calling 路由器判断；普通消息继续沿用原生成链路。
    # 已核实的卡片改稿与明确生图授权属于定向输入，避免转为对话控制。
    if body.operation == MessageOperation.SEND and not verified_replacement and image_grant is None and single_file_grant is None:
        control_text = " ".join(
            str(getattr(part, "text", ""))
            for part in body.content
            if getattr(part, "text", None)
        ).strip()
        if control_text:
            control_tasks = load_control_tasks(
                db,
                conversation_id=conversation_id,
                user_id=user_id,
                org_id=ctx.org_id,
            )
            if control_tasks.running or control_tasks.paused:
                decision = await ConversationControlRouter().route(
                    control_text,
                    control_tasks.to_router_state(),
                    org_id=ctx.org_id,
                )
                if decision.action is not ControlAction.NONE:
                    result = execute_control_action(
                        db,
                        tasks=control_tasks,
                        action=decision.action,
                        user_id=user_id,
                        org_id=ctx.org_id,
                    )
                    from services.conversation_task import apply_control_delivery
                    await apply_control_delivery(decision.action.value, result, ctx.org_id)
                    return ConversationControlResponse(
                        action=decision.action.value,
                        outcome=str(result.get("outcome") or "unknown"),
                        conversation_id=conversation_id,
                        task_id=(
                            result.get("client_task_id")
                            or result.get("external_task_id")
                            or result.get("task_id")
                        ),
                        client_task_id=result.get("client_task_id"),
                        external_task_id=result.get("external_task_id"),
                        execution_attempt=result.get("execution_attempt"),
                        assistant_message_id=result.get("assistant_message_id"),
                    )

    # 1.5+2. 解析生成类型与请求位置上下文
    if not verified_replacement:
        gen_type = await resolve_generation_context(request, body)
    if single_file_grant is not None and gen_type != GenerationType.CHAT:
        raise HTTPException(422, '单文件会话只支持文字提问')

    from services.skills.media import resolve_task_mode
    from services.skills.retry import original_intent, capture_intent
    skill_intent = None
    if body.params is not None:
        if 'skill_draft_source_message_id' in body.params:
            if body.operation != MessageOperation.SEND or gen_type != GenerationType.CHAT:
                raise HTTPException(422, '请从聊天回复发起整理')
            source, _ = await asyncio.to_thread(read_reply, db, user_id, ctx.org_id, conversation_id,
                                                body.params.pop('skill_draft_source_message_id'))
            body.params[SOURCE] = source
    replay_source = None
    if body.operation in (MessageOperation.RETRY, MessageOperation.REGENERATE, MessageOperation.REGENERATE_SINGLE):
        await get_conversation_service(db).get_conversation(conversation_id, user_id, ctx.org_id)
        try:
            replay_source = await asyncio.to_thread(validate_replay, db, conversation_id, body)
        except HTTPException as error:
            raise AppException("REPLAY_SOURCE_UNAVAILABLE", str(error.detail), error.status_code) from None
        if body.params is None:
            body.params = {}
        if body.operation == MessageOperation.REGENERATE and gen_type == GenerationType.CHAT:
            body.params['_regenerated_input_id'] = replay_source['id']
        skill_intent = await original_intent(
            db, user_id=user_id, org_id=ctx.org_id, conversation_id=conversation_id,
            message_id=body.original_message_id,
            task_mode=resolve_task_mode(gen_type.value, None, body.content), params_to_restore=body.params,
        )
        body.selected_skill = skill_intent.selected_skill
        body.skill_task_mode = skill_intent.task_mode
    from services.knowledge_workspace.message_intent import prepare_knowledge_intent
    await prepare_knowledge_intent(db, body, user_id, ctx.org_id, conversation_id, gen_type,
                                   replay_source=replay_source)
    skill_task_mode = resolve_task_mode(gen_type.value, body.skill_task_mode, body.content)
    requested_turn_id = str(uuid.uuid4())

    # 3+4. 权限校验、图片积分预检和用户消息创建
    handler = get_handler(
        gen_type, db, org_id=ctx.org_id, user_id=user_id,
        request_id=request.headers.get("X-Request-Id", ""),
    )
    async def prepare_skill_intent():
        nonlocal skill_intent, image_target
        if image_grant is not None:
            result = (db.table('conversations').select('scope_type,user_id,org_id')
                      .eq('id', conversation_id).maybe_single().execute())
            current = result.data if result else None
            if (gen_type != GenerationType.CHAT or skill_task_mode != 'smart' or not current
                    or current.get('scope_type') != 'user' or str(current.get('user_id')) != user_id
                    or current.get('org_id') != ctx.org_id):
                raise AppException('IMAGE_GRANT_SCOPE', '只能在本人智能聊天中授权。', 422)
            from services.task_execution.chat_grant import snapshot
            from services.task_execution.user_control import scope_database
            try:
                with scope_database(db, user_id, ctx.org_id).transaction() as tx:
                    image_target = snapshot(tx._cursor, image_grant, user_id=user_id, org_id=ctx.org_id,
                                            conversation_id=conversation_id)
            except ValueError:
                raise AppException('IMAGE_GRANT_TARGET_CHANGED', '生图方案已变化，请核对最新方案后重新授权。', 409) from None
        if skill_intent is None:
            try:
                skill_intent = await capture_intent(
                    handler, user_id=user_id, conversation_id=conversation_id,
                    task_mode=skill_task_mode, selection=body.selected_skill, turn_id=requested_turn_id,
                )
            except HTTPException as exc:
                # The outer route persists AppException status/code for HTTP
                # idempotency. A normal Skill refusal must not replay as 500.
                raise AppException('SKILL_SELECTION_UNAVAILABLE', str(exc.detail), exc.status_code) from None
    handler, conversation, user_message = await prepare_generation_request(
        db=db, conversation_id=conversation_id, body=body, gen_type=gen_type,
        user_id=user_id, org_id=ctx.org_id, handler=handler,
        conversation_service=get_conversation_service(db),
        create_user_message_fn=create_user_message,
        turn_id=requested_turn_id,
        before_message=prepare_skill_intent if skill_intent is None else None,
    )

    if body.params is None:
        body.params = {}
    body.params["_prefetched_summary"] = conversation.get("context_summary")
    body.params["_org_id"] = ctx.org_id
    # Only the typed HTTP intent may populate this internal Actor input.
    from services.agent.image.ecommerce_planner.workflow import restore_retry_binding
    restored_workflow = None
    if body.operation != MessageOperation.SEND and gen_type == GenerationType.CHAT:
        restored_workflow = await restore_retry_binding(db, user_id=user_id, org_id=ctx.org_id,
            conversation_id=conversation_id, message_id=body.original_message_id, operation=body.operation.value)
    for private_key in ("_selected_skill", "_skill_task_mode", "_media_skills", "_skill_intent", "_skill_retry", "_ecom_workflow"):
        body.params.pop(private_key, None)
    if gen_type != GenerationType.CHAT:
        body.params["_skill_task_mode"] = skill_task_mode
    if body.selected_skill is not None:
        body.params["_selected_skill"] = body.selected_skill.model_dump()

    body.params['_skill_intent'] = skill_intent.model_dump(mode='json')
    body.params['_skill_retry'] = body.operation != MessageOperation.SEND
    if restored_workflow:
        body.params['_ecom_workflow'] = restored_workflow

    # 5. 处理助手消息（根据操作类型）
    if user_message:
        input_message_id, turn_id = user_message.id, requested_turn_id
    else:
        input_message_id, turn_id = replay_source["id"], replay_source["turn_id"]
    assistant_message_id, assistant_message = await prepare_assistant_message(
        db, conversation_id, body, gen_type, input_message_id=input_message_id, turn_id=turn_id,
    )
    if user_message:
        user_message.turn_id = turn_id
    assistant_message.turn_id = turn_id
    assistant_message.reply_to_message_id = input_message_id

    # 5.1 记录用户反馈信号（retry/regenerate = 用户对生成结果的隐式反馈）
    if body.operation in (
        MessageOperation.RETRY,
        MessageOperation.REGENERATE,
        MessageOperation.REGENERATE_SINGLE,
    ):
        _record_user_feedback_signal(
            db=db,
            user_id=user_id,
            operation=body.operation.value,
            model=body.model,
            gen_type=gen_type.value,
            original_message_id=body.original_message_id,
            conversation_id=conversation_id,
        )

    # 6. 启动生成任务
    try:
        external_task_id = await start_generation_task(
            db=db,
            handler=handler,
            assistant_message_id=assistant_message_id,
            conversation_id=conversation_id,
            user_id=user_id,
            content=body.content,
            model=body.model,
            params=body.params,
            client_task_id=body.client_task_id,
            placeholder_created_at=body.placeholder_created_at,
            operation=body.operation,
            input_message_id=input_message_id,
            turn_id=turn_id,
            **({'single_file_grant': single_file_grant} if single_file_grant else {}),
            **({'image_grant': image_grant, 'image_target': image_target} if image_grant is not None else {}),
        )
    except AppException as exc:
        if gen_type == GenerationType.IMAGE and exc.code == "IMAGE_GENERATION_FAILED":
            finalize_image_request_failure(
                db=db,
                message_id=assistant_message_id,
                operation=body.operation,
                params=body.params,
                error_code=exc.code,
                error_message=exc.message,
            )
        raise
    record_user_activity(
        db,
        user_id=user_id,
        event_type="task_created",
        org_id=ctx.org_id,
        source="web",
        resource_type="task",
        resource_id=external_task_id,
        metadata={
            "conversation_id": conversation_id,
            "generation_type": gen_type.value,
            "operation": body.operation.value,
        },
    )

    # 7. 确定返回的 client_task_id（Handler 已保存到数据库）
    client_task_id = body.client_task_id or external_task_id

    # 8. 返回结果
    return GenerateResponse(
        task_id=client_task_id,
        user_message=user_message,
        assistant_message=assistant_message,
        operation=body.operation,
        generation_type=gen_type.value,
    )


# ============================================================
# 消息 CRUD API
# ============================================================


@router.get("", response_model=MessageListResult, summary="获取消息列表")
async def get_messages(
    conversation_id: str,
    ctx: OrgCtx,
    limit: int = Query(default=100, ge=1, le=1000, description="每页数量"),
    offset: int = Query(default=0, ge=0, description="偏移量"),
    before_id: Optional[str] = Query(default=None, description="获取此消息之前的消息"),
    service: MessageService = Depends(get_message_service),
):
    """
    获取对话的消息列表

    按创建时间降序返回（从新到旧），支持分页加载历史消息。
    """
    result = await service.get_messages(
        conversation_id=conversation_id,
        user_id=ctx.user_id,
        limit=limit,
        offset=offset,
        before_id=before_id,
        org_id=ctx.org_id,
    )
    return result


@router.get("/search", response_model=MessageSearchResult, summary="搜索消息")
async def search_messages(
    conversation_id: str,
    ctx: OrgCtx,
    q: str = Query(..., min_length=1, max_length=200, description="搜索关键词"),
    limit: int = Query(default=20, ge=1, le=100, description="返回数量上限"),
    service: MessageService = Depends(get_message_service),
):
    """
    在指定对话内全文搜索消息

    实现：JSONB content 字段 ILIKE 模糊匹配，按时间倒序返回最近的匹配消息。
    用于"翻不到的远期消息"场景，配合前端 SearchPanel 组件使用。

    注意：路由必须放在 /{message_id} 之前，否则会被贪婪 path 参数吃掉。
    """
    result = await service.search_messages(
        conversation_id=conversation_id,
        user_id=ctx.user_id,
        query=q,
        limit=limit,
        org_id=ctx.org_id,
    )
    return result


@router.get("/{message_id}/source", summary="核对原回复对应的用户消息")
async def get_reply_source(
    conversation_id: uuid.UUID, message_id: uuid.UUID, response: Response, ctx: OrgCtx, db: ScopedDB,
) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    await get_conversation_service(db).get_conversation(str(conversation_id), ctx.user_id, ctx.org_id)
    source, turn = await asyncio.to_thread(resolve_existing_turn_anchor, db, str(conversation_id), str(message_id))
    return {"id": source, "turn_id": turn}


@router.get("/receipt", summary="只读核对原消息请求是否已受理")
async def get_message_receipt(
    conversation_id: uuid.UUID,
    response: Response,
    ctx: OrgCtx,
    db: ScopedDB,
    assistant_message_id: uuid.UUID,
    client_request_id: str = Query(..., min_length=1, max_length=100),
    client_task_id: str = Query(..., min_length=1, max_length=100),
) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    await get_conversation_service(db).get_conversation(
        str(conversation_id), ctx.user_id, ctx.org_id,
    )
    return MessageIdempotencyService(db, ctx.user_id, ctx.org_id).receipt(
        str(conversation_id), client_request_id, client_task_id, str(assistant_message_id),
    )


@router.get("/{message_id}", response_model=MessageResponse, summary="获取消息详情")
async def get_message(
    conversation_id: str,
    message_id: str,
    ctx: OrgCtx,
    service: MessageService = Depends(get_message_service),
):
    """获取单条消息的详细信息"""
    result = await service.get_message(
        conversation_id=conversation_id,
        message_id=message_id,
        user_id=ctx.user_id,
        org_id=ctx.org_id,
    )
    return result


# ==================== 独立消息路由 ====================


@message_router.delete("/{message_id}", response_model=DeleteMessageResponse, summary="删除消息")
async def delete_message(
    message_id: str,
    ctx: OrgCtx,
    service: MessageService = Depends(get_message_service),
):
    """
    删除单条消息

    权限验证：只能删除自己对话中的消息
    """
    result = await service.delete_message(
        message_id=message_id,
        user_id=ctx.user_id,
        org_id=ctx.org_id,
    )
    return result


from api.routes.single_file_turn import router as single_file_router
router.include_router(single_file_router)
