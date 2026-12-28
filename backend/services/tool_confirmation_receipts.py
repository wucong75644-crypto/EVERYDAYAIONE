"""Scoped, single-use tool approval windows. Only approval_result records decisions."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import secrets

from psycopg.types.json import Jsonb

from core.database import get_db
from core.workspace import build_wecom_channel_workspace_owner
from services.conversation_command_store import DatabaseConversationCommandStore
from services.conversation_commands import CommandType
from services.conversation_task import is_actor_task
from services.task_execution.user_control import scope_database
from services.websocket_manager import active_task_identity

_WINDOWS = "_tool_confirmation_windows"
ACTOR_CONFIRMATION_PREFIX = "approval2:"


class InvalidConfirmation(ValueError):
    """No usable evidence for this actor, request or execution."""


def _fingerprint(*parts):
    return sha256(json.dumps(parts, default=str, separators=(",", ":")).encode()).hexdigest()


@contextmanager
def _locked(user_id, org_id, task_id, conversation_id):
    """Use the same identity → conversation → task lock order as steer admission."""
    if not all(isinstance(value, str) and value.strip() and "\x00" not in value
               for value in (user_id, task_id, conversation_id)):
        raise InvalidConfirmation
    with scope_database(get_db(), user_id, org_id).transaction() as tx:
        if not active_task_identity(tx, user_id, org_id):
            raise InvalidConfirmation
        cur = tx._cursor
        cur.execute("""SELECT user_id, scope_type, scope_id, source FROM conversations
            WHERE id=%s AND org_id IS NOT DISTINCT FROM %s::uuid FOR UPDATE""",
                    (conversation_id, org_id))
        conversation = cur.fetchone()
        if not conversation:
            raise InvalidConfirmation
        cur.execute("""SELECT id, turn_id, conversation_id, user_id, org_id, status,
                   execution_attempt, execution_token, lease_expires_at, delivery_context
            FROM tasks WHERE user_id=%s AND org_id IS NOT DISTINCT FROM %s::uuid
              AND conversation_id=%s AND type='chat'
              AND (id::text=%s OR client_task_id=%s OR external_task_id=%s)
            ORDER BY id LIMIT 2 FOR UPDATE""",
                    (user_id, org_id, conversation_id, task_id, task_id, task_id))
        rows = cur.fetchall()
        if len(rows) != 1:
            raise InvalidConfirmation
        task = rows[0]
        delivery = task["delivery_context"] or {}
        # Match resolve_execution_scope on the locked facts, including group ownership.
        owner = user_id
        if conversation["scope_type"] == "channel":
            chat = delivery.get("chatid")
            if (conversation["user_id"] is not None or conversation["source"] != "wecom"
                    or not chat or str(conversation["scope_id"]) != chat
                    or delivery.get("channel") != "wecom" or delivery.get("chattype") != "group"
                    or not delivery.get("corp_id")):
                raise InvalidConfirmation
            owner = build_wecom_channel_workspace_owner(delivery["corp_id"], chat)
        elif conversation["scope_type"] != "user" or str(conversation["user_id"]) != user_id:
            raise InvalidConfirmation
        task["scope"] = _fingerprint(task["id"], task["conversation_id"], task["user_id"],
                                     task["org_id"], owner)
        # A continuation can copy delivery_context. Never inherit another owner's window.
        task["generation"] = _fingerprint(task["scope"], task["turn_id"], task["execution_attempt"],
                                          task["execution_token"])
        task["windows"] = delivery.get(_WINDOWS, {})
        yield tx, task


def _now(tx):
    tx._cursor.execute("SELECT clock_timestamp() AS instant")
    return tx._cursor.fetchone()["instant"].astimezone(timezone.utc)


def _live(task, now):
    return (is_actor_task(task) and task["status"] == "running" and task["turn_id"]
            and task["execution_token"] and task["execution_attempt"] is not None
            and task["lease_expires_at"] and task["lease_expires_at"] > now)


def _require_owner(task, token):
    if not token or str(task["execution_token"]) != token or not is_actor_task(task):
        raise InvalidConfirmation


def _save(tx, task):
    # Update only the locked private key. Keep all other channel metadata intact.
    tx._cursor.execute("""UPDATE tasks SET delivery_context =
        (delivery_context - %s::text) || %s WHERE id=%s RETURNING id""",
        (_WINDOWS, Jsonb({_WINDOWS: task["windows"]} if task["windows"] else {}), task["id"]))
    if not tx._cursor.fetchone():
        raise InvalidConfirmation


def issue_confirmation(*, execution_token, binding_digest, timeout, mcp=None, **scope):
    """Register before publishing. Resume a live identical binding without extending it."""
    if not isinstance(binding_digest, str) or not binding_digest or not 0 < timeout <= 60:
        raise InvalidConfirmation
    with _locked(**scope) as (tx, task):
        _require_owner(task, execution_token)
        now = _now(tx)
        if not _live(task, now):
            raise InvalidConfirmation
        windows = task["windows"]
        for key, window in list(windows.items()):
            if (window["generation"] != task["generation"]
                    or datetime.fromisoformat(window["expires_at"]) <= now):
                del windows[key]
            elif window["binding"] == binding_digest and window.get("mcp") == mcp:
                return dict(tool_call_id=key, expires_at=window["expires_at"])
        key = ACTOR_CONFIRMATION_PREFIX + secrets.token_urlsafe(24)
        expiry = (now + timedelta(seconds=timeout)).isoformat()
        windows[key] = dict(binding=binding_digest, generation=task["generation"], expires_at=expiry)
        if mcp is not None:
            windows[key]["mcp"] = mcp
        _save(tx, task)
        return dict(tool_call_id=key, expires_at=expiry)


def close_confirmation(*, execution_token, tool_call_id, **scope):
    with _locked(**scope) as (tx, task):
        _require_owner(task, execution_token)
        window = task["windows"].get(tool_call_id)
        if window and window["generation"] == task["generation"]:
            del task["windows"][tool_call_id]
            _save(tx, task)


def _decision(tx, task, key):
    # The Actor watcher may already have acknowledged the event. An acknowledgment
    # alone proves neither that the matching call consumed it nor that it executed.
    tx._cursor.execute("""SELECT payload, status, event_type, turn_id FROM conversation_control_events
        WHERE task_id=%s AND conversation_id=%s AND dedupe_key=%s""",
        (task["id"], task["conversation_id"], "approval:" + key))
    row = tx._cursor.fetchone()
    if not row:
        return None
    data = row["payload"]
    if (row["event_type"] != "approval_result" or row["status"] not in ("pending", "applied")
            or data.get("turn_id") != str(row["turn_id"])
            or data.get("scope") != task["scope"] or data.get("tool_call_id") != key
            or data.get("user_id") != str(task["user_id"]) or type(data.get("approved")) is not bool):
        raise InvalidConfirmation
    return data


def confirmation_receipt(*, tool_call_id, approved=None, **scope):
    """None is strictly a query. Never wake a worker on read, conflict or replay."""
    if ((approved is not None and type(approved) is not bool)
            or not isinstance(tool_call_id, str) or not tool_call_id.strip()
            or "\x00" in tool_call_id or len("approval:" + tool_call_id) > 200):
        return dict(status="unconfirmed")
    try:
        with _locked(**scope) as (tx, task):
            if not is_actor_task(task):
                if task["status"] == "running" and not tool_call_id.startswith(ACTOR_CONFIRMATION_PREFIX):
                    return dict(status="legacy")
                raise InvalidConfirmation
            if not tool_call_id.startswith(ACTOR_CONFIRMATION_PREFIX):
                raise InvalidConfirmation
            previous = _decision(tx, task, tool_call_id)
            if previous:
                conflict = approved is not None and approved is not previous["approved"]
                return dict(status="conflict" if conflict else "recorded",
                            approved=previous["approved"], expires_at=previous["expires_at"])
            window = task["windows"].get(tool_call_id)
            if not window or window["generation"] != task["generation"]:
                raise InvalidConfirmation
            now = _now(tx)
            expiry = window["expires_at"]
            if datetime.fromisoformat(expiry) <= now:
                return dict(status="expired", expires_at=expiry)
            if not _live(task, now):
                raise InvalidConfirmation
            if approved is None:
                return dict(status="pending", expires_at=expiry)
            data = dict(window, scope=task["scope"], approved=approved, tool_call_id=tool_call_id,
                        user_id=str(task["user_id"]), turn_id=str(task["turn_id"]))
            result = DatabaseConversationCommandStore(tx).append_locked(
                conversation_id=str(task["conversation_id"]), task_id=str(task["id"]),
                turn_id=str(task["turn_id"]), command_type=CommandType.APPROVAL_RESULT,
                dedupe_key="approval:" + tool_call_id, payload=data)
            if result.get("outcome") != "enqueued" or result.get("already_enqueued") is not False:
                raise InvalidConfirmation
            return dict(status="recorded", approved=approved, expires_at=expiry)
    except InvalidConfirmation:
        return dict(status="unconfirmed")


def consume_confirmation(*, execution_token, tool_call_id, binding_digest, **scope):
    """Only the exact worker can exchange a live window for one recorded answer."""
    with _locked(**scope) as (tx, task):
        _require_owner(task, execution_token)
        window = task["windows"].get(tool_call_id)
        now = _now(tx)
        if (not _live(task, now) or not window or window["generation"] != task["generation"]
                or window["binding"] != binding_digest or datetime.fromisoformat(window["expires_at"]) <= now):
            raise InvalidConfirmation
        data = _decision(tx, task, tool_call_id)
        if data is None:
            return None
        if data["turn_id"] != str(task["turn_id"]) or any(
                data.get(key) != value for key, value in window.items()):
            raise InvalidConfirmation
        if data["approved"] and "mcp" in window:
            # Claim the exact live answer before deleting its window. A close,
            # an applied event or a duplicate click alone never grants dispatch.
            tx._cursor.execute("SELECT public.consume_mcp_approval(%s,%s,%s,%s) AS consumed",
                               (task["id"], execution_token, tool_call_id, binding_digest))
            if tx._cursor.fetchone()["consumed"] is not True:
                raise InvalidConfirmation
        del task["windows"][tool_call_id]
        _save(tx, task)
        return data["approved"]
