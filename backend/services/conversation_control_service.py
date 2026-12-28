"""Conversation control state lookup and execution.

The semantic router only decides *what the user means*.  This module owns the
authoritative task lookup and delegates the actual transition to the existing
PostgreSQL Actor RPCs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from services.conversation_control_router import (
    ConversationControlState,
    ControlAction,
)
from services.conversation_task import (
    control_actor_task,
    control_receipt,
    is_actor_task,
    pause_actor_task,
    resume_actor_task,
)


_CONTROL_STATUSES = ["pending", "running", "pausing", "paused"]
_TASK_FIELDS = (
    "id, external_task_id, client_task_id, conversation_id, turn_id, "
    "assistant_message_id, input_message_id, user_id, org_id, type, status, "
    "delivery_context, request_params, created_at, execution_attempt"
)


@dataclass(frozen=True)
class ConversationControlTasks:
    """Matching Actor windows. A nonunique target must be selected explicitly."""

    running: Mapping[str, Any] | None = None
    paused: Mapping[str, Any] | None = None
    multiple_running: bool = False
    multiple_paused: bool = False

    @property
    def state(self) -> str:
        if self.running:
            return "running"
        if self.paused:
            return "paused"
        return "idle"

    def to_router_state(self) -> ConversationControlState:
        return ConversationControlState(
            state=self.state,
            has_running_task=self.running is not None,
            has_paused_task=self.paused is not None,
            latest_task_summary="当前对话中的最近任务",
        )


def load_control_tasks(
    db: Any,
    *,
    conversation_id: str,
    user_id: str,
    org_id: str | None,
    task_id: str | None = None,
) -> ConversationControlTasks:
    """Load only user-owned Actor tasks in the requested tenant scope."""
    query = db.table("tasks").select(_TASK_FIELDS).eq(
        "conversation_id", conversation_id,
    ).eq("user_id", user_id).eq("type", "chat").in_(
        "status", _CONTROL_STATUSES,
    ).order("created_at", desc=True).limit(20)
    result = query.execute()
    rows = result.data if result and isinstance(result.data, list) else []

    def matches(task):
        return task_id is None or task_id in (
            task.get("id"), task.get("client_task_id"), task.get("external_task_id"),
        )

    running: Mapping[str, Any] | None = None
    paused: Mapping[str, Any] | None = None
    multiple_running = multiple_paused = False
    for task in rows:
        if not isinstance(task, Mapping) or not _org_matches(task, org_id):
            continue
        if not is_actor_task(task) or not matches(task):
            continue
        status = task.get("status")
        if status in {"pending", "running", "pausing"}:
            multiple_running |= running is not None
            running = running or task
        elif status == "paused":
            multiple_paused |= paused is not None
            paused = paused or task
    if running is None and paused is None:
        # Closed chat windows can still own a waiting logical goal. Old rows
        # without the server marker retain the original control behavior.
        result = (db.table('tasks').select(_TASK_FIELDS).eq('conversation_id',conversation_id)
            .eq('user_id',user_id).eq('type','chat').eq('status','completed')
            .order('created_at',desc=True).limit(200).execute())
        for task in result.data or []:
            root = (task.get('request_params') or {}).get('_agent_task_root')
            if not root or not matches(task) or not _org_matches(task,org_id) or not is_actor_task(task):
                continue
            from services.task_execution.user_control import scope_database
            found = (scope_database(db,user_id,org_id).table('agent_task_states').select('state,owner_task_id')
                .eq('root_task_id',root).eq('actor_user_id',user_id).eq('conversation_id',conversation_id).maybe_single().execute())
            logical = found.data if found else None
            if not logical or logical.get('owner_task_id') != task['id']:
                continue
            status = (logical.get('state') or {}).get('status')
            if status == 'paused':
                multiple_paused |= paused is not None
                paused = paused or {**task,'status':'paused'}
            if status == 'waiting_dependencies':
                multiple_running |= running is not None
                running = running or {**task,'status':'running'}
            if multiple_running and multiple_paused:
                break
    return ConversationControlTasks(running, paused, multiple_running, multiple_paused)


def execute_control_action(
    db: Any,
    *,
    tasks: ConversationControlTasks,
    action: ControlAction,
    user_id: str,
    org_id: str | None,
) -> dict[str, Any]:
    """Execute a classified action through the existing fenced RPC path."""
    if ((action is ControlAction.PAUSE and tasks.multiple_running)
            or (action is ControlAction.RESUME and tasks.multiple_paused)
            or (action is ControlAction.CANCEL and (tasks.multiple_running or tasks.multiple_paused
                                                    or (tasks.running and tasks.paused)))):
        return {"action": action.value, "outcome": "ambiguous_target"}
    if action is ControlAction.PAUSE:
        if not tasks.running:
            return {"action": action.value, "outcome": "no_running_task"}
        result = pause_actor_task(db, tasks.running, user_id, org_id)
        return _result(action, tasks.running, result)

    if action is ControlAction.CANCEL:
        task = tasks.running or tasks.paused
        if not task:
            return {"action": action.value, "outcome": "no_active_task"}
        result = control_actor_task(
            db, task, user_id, org_id, "cancel",
        )
        return _result(action, task, result)

    if action is ControlAction.RESUME:
        if not tasks.paused:
            return {"action": action.value, "outcome": "no_paused_task"}
        result = resume_actor_task(db, tasks.paused, user_id, org_id)
        return _result(action, tasks.paused, result)

    return {"action": ControlAction.NONE.value, "outcome": "ignored"}


def _result(
    action: ControlAction,
    task: Mapping[str, Any],
    result: Mapping[str, Any],
) -> dict[str, Any]:
    return {"action": action.value, **control_receipt(task, result)}


def _org_matches(task: Mapping[str, Any], org_id: str | None) -> bool:
    task_org_id = task.get("org_id")
    return task_org_id == org_id if org_id else task_org_id is None
