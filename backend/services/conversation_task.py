"""Conversation Actor 任务识别与取消入口。"""

from __future__ import annotations

import json
from typing import Any, Mapping

from loguru import logger
from psycopg.types.json import Jsonb


def is_actor_task(task: Mapping[str, Any]) -> bool:
    context = task.get("delivery_context")
    if isinstance(context, str):
        try:
            context = json.loads(context)
        except (TypeError, ValueError):
            return False
    return isinstance(context, dict) and context.get("actor") is True


def actor_control_target(task, result):
    """Use the actual controlled window for websocket gates and slot release."""
    target = {**task, "id": result.get("task_id", task["id"])}
    # A continuation owns its own message, attempt and slot.
    changed = target["id"] != task["id"]
    for key in ("client_task_id", "external_task_id", "assistant_message_id", "execution_attempt"):
        if key in result or changed:
            target[key] = result.get(key)
    if "task_slot_id" in result or changed:
        target["request_params"] = {
            **(task.get("request_params") or {}), "_task_slot_id": result.get("task_slot_id"),
        }
    return target


PAUSED = {"paused", "already_paused"}
CANCELLED = {"cancelled", "already_cancelled"}
RESUMED = {"resumed", "already_pending", "enqueued", "already_enqueued"}


def control_receipt(task: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
    """Project the RPC's actual owner. Never return its private payload or slot."""
    target = actor_control_target(task, result)
    public = {k: target.get(k) for k in (
        "client_task_id", "external_task_id", "assistant_message_id",
        "conversation_id", "execution_attempt",
    ) if target.get(k) is not None}
    public.update({k: result[k] for k in ("logical_task_id", "status", "event_id") if k in result})
    return {**public, "task_id": str(target["id"]), "outcome": result.get("outcome") or "unknown"}


async def apply_control_delivery(action: str, receipt: Mapping[str, Any], org_id: str | None) -> None:
    """Only confirmed cancellations close the gate. Paused Actors publish their own snapshot."""
    from services.websocket_manager import ws_manager

    push_id = receipt.get("client_task_id") or receipt.get("external_task_id")
    outcome = receipt.get("outcome")
    try:
        if action == "cancel" and outcome in CANCELLED and push_id:
            ws_manager.cancel_task(str(push_id), org_id=org_id)
            await ws_manager.publish_cancelled_gate(str(push_id), org_id, action="set")
        elif action == "resume" and outcome in RESUMED:
            from services.conversation_worker import RedisConversationWakeup

            try:
                if push_id:
                    await ws_manager.clear_cancelled_gate(str(push_id), org_id=org_id)
                    await ws_manager.publish_cancelled_gate(str(push_id), org_id, action="clear")
            finally:
                await RedisConversationWakeup().publish(str(receipt["conversation_id"]), org_id)
    except Exception as exc:
        # The control RPC has already committed. Preserve its result for recovery.
        logger.warning("Control notification unavailable | action={} | error={}", action, type(exc).__name__)


def control_actor_task(
    db: Any,
    task: Mapping[str, Any],
    user_id: str,
    org_id: str | None,
    control: str,
    _logical_delegate: bool = False,
) -> dict[str, Any]:
    if control not in {"cancel", "pause"}:
        raise ValueError("unsupported actor control")
    if not _logical_delegate and (task.get('request_params') or {}).get('_agent_task_root'):
        from services.task_execution.user_control import control as logical_control
        return logical_control(db,task,user_id=user_id,org_id=org_id,action=control)

    if control == "cancel":
        rpc_name = (
            "cancel_paused_generation_turn"
            if task.get("status") == "paused"
            else "cancel_generation_turn"
        )
        response = db.rpc(
            rpc_name,
            {
                "p_task_id": str(task["id"]),
                "p_user_id": user_id,
                "p_org_id": org_id,
            },
        ).execute()
        result = response.data if response else None
        if not isinstance(result, dict):
            raise RuntimeError("ACTOR_CANCEL_RESULT_INVALID")
        return result

    if task.get("status") == "paused":
        return {"outcome": "already_paused"}
    if task.get("status") == "pending":
        return {"outcome": "not_running"}
    payload = {"reason": "user_pause", "user_id": user_id}
    if task.get("execution_attempt") is not None:
        payload["execution_attempt"] = task["execution_attempt"]
    response = db.rpc(
        "append_conversation_control_command",
        {
            "p_conversation_id": str(task["conversation_id"]),
            "p_task_id": str(task["id"]),
            "p_turn_id": task.get("turn_id"),
            "p_event_type": "pause",
            "p_dedupe_key": f"pause:{task['id']}",
            "p_payload": Jsonb(payload),
            "p_org_id": org_id,
        },
    ).execute()
    result = response.data if response else None
    if not isinstance(result, dict):
        raise RuntimeError("ACTOR_CONTROL_RESULT_INVALID")
    if result.get("outcome") == "enqueued":
        return {**result, "outcome": "requested"}
    return result


def cancel_actor_task(
    db: Any,
    task: Mapping[str, Any],
    user_id: str,
    org_id: str | None,
) -> bool:
    result = control_actor_task(db, task, user_id, org_id, "cancel")
    outcome = result.get("outcome")
    if outcome in {"cancelled", "already_cancelled", "requested"}:
        return True
    if outcome == "terminal":
        return False
    raise RuntimeError(f"ACTOR_CANCEL_FAILED:{outcome or 'unknown'}")


def pause_actor_task(
    db: Any,
    task: Mapping[str, Any],
    user_id: str,
    org_id: str | None,
) -> dict[str, Any]:
    """请求暂停；运行中只入队，必须由 Runtime 安全点完成快照。"""
    result = control_actor_task(db, task, user_id, org_id, "pause")
    if result.get("outcome") not in {
        "requested", "paused", "already_paused",
    }:
        if result.get("outcome") in {"terminal", "stale_attempt", "not_running"}:
            return result
        raise RuntimeError(
            f"ACTOR_PAUSE_FAILED:{result.get('outcome') or 'unknown'}"
        )
    return result


def resume_actor_task(
    db: Any,
    task: Mapping[str, Any],
    user_id: str,
    org_id: str | None,
    _logical_delegate: bool = False,
) -> dict[str, Any]:
    """把 paused Actor task 原子放回 pending，等待新 execution token。"""
    if not _logical_delegate and (task.get('request_params') or {}).get('_agent_task_root'):
        from services.task_execution.user_control import control as logical_control
        return logical_control(db,task,user_id=user_id,org_id=org_id,action='resume')
    response = db.rpc(
        "resume_paused_generation_turn",
        {
            "p_task_id": str(task["id"]),
            "p_user_id": user_id,
            "p_org_id": org_id,
        },
    ).execute()
    result = response.data if response else None
    if not isinstance(result, dict):
        raise RuntimeError("ACTOR_RESUME_RESULT_INVALID")
    return result
