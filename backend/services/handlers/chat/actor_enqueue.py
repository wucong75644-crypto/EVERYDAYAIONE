"""Web Chat 到 Conversation Actor 持久队列的入口。"""

from __future__ import annotations

import uuid
from typing import Any

from loguru import logger
from psycopg.types.json import Jsonb

from core.config import get_settings
from services.handlers.base import TaskMetadata


_ACTOR_TASK_NAMESPACE = uuid.UUID("dad50f04-bfa6-4e49-853a-543f8f856998")


async def enqueue_web_chat(
    *,
    handler: Any,
    external_task_id: str,
    message_id: str,
    conversation_id: str,
    user_id: str,
    model_id: str,
    content: list[Any],
    params: dict[str, Any],
    metadata: TaskMetadata,
    task_protocol: str | None = None,
) -> str:
    """原子 enqueue Web Chat，并以 Redis 进行 best-effort 唤醒。"""
    from schemas.message import reject_unbound_workspace_scope
    reject_unbound_workspace_scope(params)
    if not metadata.input_message_id or not metadata.turn_id:
        raise RuntimeError("ACTOR_ENQUEUE_TURN_ANCHOR_MISSING")
    request_params = {
        "content": handler._extract_text_content(content),
        "model_id": model_id,
        **handler._serialize_params(params),
    }
    task_data = handler._build_task_data(
        task_id=external_task_id,
        message_id=message_id,
        conversation_id=conversation_id,
        user_id=user_id,
        task_type="chat",
        status="pending",
        model_id=model_id,
        request_params=request_params,
        metadata=metadata,
    )
    task_data["id"] = _stable_task_id(
        user_id=user_id,
        conversation_id=conversation_id,
        external_task_id=external_task_id,
    )
    from services.agent.observability.chat_lifecycle import chat_phase
    chat_phase('enqueue.begin', task_id=task_data['id'], turn_id=metadata.turn_id)
    delivery_context = {
        "actor": True, "channel": "web", "host_action_protocol": 1,
        "task_protocol": task_protocol or get_settings().new_chat_task_protocol,
    }
    if getattr(metadata, 'image_grant', None) is not None:
        from services.task_execution.chat_grant import ImageGrant, envelope
        if (not isinstance(metadata.image_grant, ImageGrant) or not metadata.image_target
                or delivery_context['task_protocol'] != 'model_directed'
                or params.get('operation') != 'send' or params.get('permission_mode') not in ('auto', 'ask')
                or len(content) != 1 or getattr(content[0], 'quote', None)):
            raise ValueError('IMAGE_GRANT_INVALID_SOURCE')
        delivery_context['image_grant'] = envelope(metadata.image_grant, task_id=task_data['id'],
            message=handler._extract_text_content(content), input_message_id=metadata.input_message_id,
            target=metadata.image_target)
    grant = getattr(metadata, 'single_file_grant', None)
    database, rpc, extra = handler.db, "enqueue_generation_turn", {}
    if grant is not None:
        from services.task_execution.user_control import scope_database
        if (not isinstance(grant, dict) or metadata.execution_mode != 'serial'
                or delivery_context.get('image_grant') or delivery_context['task_protocol'] != 'model_directed'
                or grant.get('workspace_owner_id') != user_id):
            raise ValueError('SINGLE_FILE_SCOPE_INVALID')
        database = scope_database(handler.db, user_id, handler.org_id)
        rpc = 'enqueue_single_file_turn_v1'
        delivery_context['workspace_mode'] = 'single_file_v1'
        task_data['request_params']['workspace_mode'] = 'single_file_v1'
        extra = {'p_org_id': handler.org_id, 'p_grant': Jsonb(grant)}
    response = database.rpc(
        rpc,
        {
            **extra,
            "p_task_data": Jsonb(task_data),
            "p_input_message_id": metadata.input_message_id,
            "p_turn_id": metadata.turn_id,
            "p_execution_mode": metadata.execution_mode,
            "p_delivery_context": Jsonb(delivery_context),
        },
    ).execute()
    result = response.data if response else None
    if not isinstance(result, dict) or not result.get("task_id"):
        raise RuntimeError("ACTOR_ENQUEUE_RESULT_INVALID")
    if not result.get('already_enqueued', False):
        chat_phase('enqueue.persisted', task_id=result['task_id'], turn_id=metadata.turn_id)
    await _publish_wakeup(conversation_id, handler.org_id)
    chat_phase('enqueue.wakeup', task_id=result['task_id'], turn_id=metadata.turn_id)
    logger.info(
        "actor_web_enqueued | "
        f"task_id={result['task_id']} | external_task_id={external_task_id} | "
        f"conversation_id={conversation_id} | turn_id={metadata.turn_id} | "
        f"already_enqueued={result.get('already_enqueued', False)}"
    )
    return external_task_id


def _stable_task_id(
    *,
    user_id: str,
    conversation_id: str,
    external_task_id: str,
) -> str:
    key = f"{user_id}:{conversation_id}:{external_task_id}"
    return str(uuid.uuid5(_ACTOR_TASK_NAMESPACE, key))


async def _publish_wakeup(
    conversation_id: str,
    org_id: str | None,
) -> None:
    from services.conversation_worker import RedisConversationWakeup

    await RedisConversationWakeup().publish(conversation_id, org_id)
