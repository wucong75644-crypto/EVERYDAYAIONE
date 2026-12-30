"""Resolve the original assistant form under the user's current organization."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import json
from typing import Any
from uuid import UUID

from services.task_execution.user_control import scope_database
from services.websocket_manager import active_task_identity
from services.scheduler.task_submission import submission_receipt


def reserved_chat_key(key: str | None) -> bool:
    return (key or "").startswith(("chat-form:", "chat-replan:"))


class InvalidForm(ValueError):
    pass


def _nodes(content):
    if isinstance(content, str):
        content = json.loads(content)
    if not isinstance(content, list):
        raise InvalidForm
    for index, node in enumerate(content):
        path = [str(index)]
        while isinstance(node, dict):
            if node.get("type") == "form":
                # The SQL RPC compares ->> text. Do not let a numeric ID shadow a string.
                if not isinstance(node.get("form_id"), str):
                    raise InvalidForm
                yield node, path
            path = [*path, "next_form"]
            node = node.get("next_form")


def _locate(content, form_id):
    """The RPC walks next_form chains. Require exactly one authoritative match."""
    matches = [(node, path) for node, path in _nodes(content) if node["form_id"] == form_id]
    if len(matches) != 1:
        raise InvalidForm
    return matches[0]


def find_form(content, form_id):
    return _locate(content, form_id)[0]


def submitted_values(form, values):
    fields = form.get("fields", [])
    allowed = {field["name"]: field for field in fields}
    if len(allowed) != len(fields) or values.keys() - allowed.keys():
        raise InvalidForm
    result = {}
    for name, field in allowed.items():
        if name in {"change_set_id", "idempotency_key", "approved", "org_id", "user_id"}:
            raise InvalidForm
        # The dedicated Skill picker edits a hidden JSON field.
        if field.get("type") == "hidden" and name != "skills":
            default = field.get("default_value")
            if name in values and (type(values[name]) is not type(default) or values[name] != default):
                raise InvalidForm
            result[name] = default
        elif name.startswith("_") or name == "task_id":
            raise InvalidForm
        elif name in values:
            result[name] = values[name]
    if form["form_type"] == "scheduled_task_update" and not result.get("task_id"):
        raise InvalidForm
    return result


@dataclass(frozen=True)
class ChatForm:
    user_id: str
    org_id: str
    conversation_id: str
    message_id: str
    form_id: str
    form_type: str

    @property
    def key(self):
        return f"chat-form:{self.conversation_id}:{self.message_id}:{self.form_id}"

    @contextmanager
    def locked(self, db, *, read_only=False):
        if (self.form_type not in {"scheduled_task_create", "scheduled_task_update", "scheduled_task_confirm"}
                or not self.form_id.strip()
                or any(str(UUID(value)) != value for value in (self.conversation_id, self.message_id))):
            raise InvalidForm
        with scope_database(db, self.user_id, self.org_id).transaction() as tx:
            if not self.org_id or not active_task_identity(tx, self.user_id, self.org_id):
                raise InvalidForm
            cur = tx._cursor
            cur.execute("""SELECT id FROM conversations WHERE id=%s AND user_id=%s
                           AND org_id=%s AND scope_type='user' FOR SHARE""",
                        (self.conversation_id, self.user_id, self.org_id))
            if not cur.fetchone():
                raise InvalidForm
            cur.execute("""SELECT content FROM messages WHERE id=%s AND conversation_id=%s
                           AND org_id=%s AND role='assistant' """ + ("FOR SHARE" if read_only else "FOR UPDATE"),
                        (self.message_id, self.conversation_id, self.org_id))
            message = cur.fetchone()
            if not message:
                raise InvalidForm
            form, path = _locate(message["content"], self.form_id)
            if form.get("form_type") != self.form_type:
                raise InvalidForm
            yield tx, form, path

    def original(self, tx, form):
        tx._cursor.execute("""SELECT id,created_by,created_by_type,resource_type,resource_id,
                               operation,status,recovery_of_id FROM change_sets
                               WHERE org_id=%s AND idempotency_key=%s FOR SHARE""",
                           (self.org_id, self.key))
        row = tx._cursor.fetchone()
        if row:
            op = self.form_type.removeprefix("scheduled_task_")
            if (row["recovery_of_id"] is not None or str(row["created_by"]) != self.user_id or row["created_by_type"] != "user"
                    or row["resource_type"] != "scheduled_task" or row["operation"] != op
                    or op == "update" and submitted_values(form, {})["task_id"] != str(row["resource_id"])):
                raise InvalidForm
        return row

    def transition(self, tx, expected, status, result=None):
        result = result or {}
        response = tx.rpc("transition_chat_form_state", {
            "p_message_id": self.message_id, "p_conversation_id": self.conversation_id,
            "p_form_id": self.form_id, "p_expected_status": expected, "p_next_status": status,
            "p_result_message": result.get("message") if status == "submitted" else None,
            "p_next_form": result.get("next_form"),
            "p_error_message": result.get("message") if status == "open" else None,
        }).execute().data
        if response.get("outcome") != "transitioned":
            raise InvalidForm

    def attach(self, tx, row):
        change_id = str(row["id"])
        message = submission_receipt(row)
        attached = tx.rpc("attach_chat_form_changeset", {
            "p_message_id": self.message_id, "p_conversation_id": self.conversation_id,
            "p_org_id": self.org_id, "p_form_id": self.form_id,
            "p_change_set_id": change_id, "p_result_message": message,
        }).execute().data
        if attached.get("outcome") not in {"transitioned", "existing"} or str(attached["change_set_id"]) != change_id:
            raise InvalidForm
        return dict(success=True, status="submitted", change_set_id=change_id, message=message)

    def claim(self, db, action, values):
        if action not in {"submit", "cancel"}:
            raise InvalidForm
        with self.locked(db) as (tx, form, _):
            status = form.get("status", "open")
            if status == "cancelled":
                return dict(status=status, success=action == "cancel", message="表单已取消"), None
            if status == "submitted":
                # The other device won. Fetch the original message for the current reference.
                return dict(status=status, success=action == "submit", message="该表单已提交"), None
            if status not in ("open", "submitting"):
                raise InvalidForm
            prior = self.original(tx, form)
            if prior:
                return self.attach(tx, prior), None
            if status == "submitting":
                return dict(success=False, status=status, message="请核对原表单处理结果"), None
            if action == "cancel":
                self.transition(tx, "open", "cancelled")
                return dict(success=True, status="cancelled", message="表单已取消"), None
            data = submitted_values(form, values)
            self.transition(tx, "open", "submitting")
            return None, {**data, "_origin_conversation_id": self.conversation_id}

    def finish(self, db, result: dict[str, Any] | None):
        with self.locked(db) as (tx, form, _):
            if form.get("status") not in ("submitting", "submitted"):
                raise InvalidForm
            prior = self.original(tx, form)
            if prior:
                if result and result.get("change_set_id") and str(prior["id"]) != str(result["change_set_id"]):
                    raise InvalidForm
                return self.attach(tx, prior)
            if not result or result.get("status") == "submitting" or result.get("change_set_id"):
                raise InvalidForm
            if result["success"]:
                if not isinstance(result.get("next_form"), dict):
                    raise InvalidForm
                status = "submitted"
            else:
                status = "cancelled" if result.get("status") == "cancelled" else "open"
            self.transition(tx, "submitting", status, result)
            return {**result, "status": status}


def _unattached(form):
    return (form.get("status") == "submitting" and not form.get("change_set_id")
            and not form.get("next_form")
            and form.get("form_type") in {"scheduled_task_create", "scheduled_task_update"})


def project_receipts(db, user_id, org_id, message):
    """Read a durable submission after an interrupted WS handler. Never repair on GET."""
    from loguru import logger

    try:
        candidates = [node for node, _ in _nodes(message["content"]) if _unattached(node)]
        if not candidates:
            return message
        result = deepcopy(message)
        for node in candidates:
            ref = ChatForm(user_id, org_id, message["conversation_id"], message["id"],
                           node["form_id"], node["form_type"])
            target = find_form(result["content"], ref.form_id)
            with ref.locked(db, read_only=True) as (tx, current, _):
                if current != node or not _unattached(current):
                    continue
                row = ref.original(tx, current)
                if row:
                    target.update(status="submitted", change_set_id=str(row["id"]),
                                  result_message=submission_receipt(row))
        return result
    except Exception as exc:
        logger.warning("Chat form receipt unavailable | error={}", type(exc).__name__)
        return message


def reconcile_replan(db, user_id, org_id, request):
    """Validate the source on every lookup, including retries after a lost reply.

    Return an already bound receipt or the server-side inputs for a new proposal.
    Business work runs outside the message transaction.
    """
    from services.scheduler.scheduled_task_workflow import stable_json_hash
    from services.scheduler.scheduled_task_change_adapter import task_request_from_snapshot

    key = request.idempotency_key or ""
    parts = key.split(":")
    if (len(parts) != 3 or parts[0] != "chat-replan" or request.operation not in {"create", "update"}
            or request.submission_mode != "proposal"):
        raise InvalidForm
    try:
        source_id = str(UUID(parts[1]))
    except ValueError as exc:
        raise InvalidForm from exc
    ref = ChatForm(user_id, org_id, request.conversation_id, request.message_id,
                   request.form_id, f"scheduled_task_{request.operation}")
    with ref.locked(db) as (tx, form, path):
        missing = _unattached(form)
        if not missing and (form.get("status") != "submitted" or not form.get("change_set_id")):
            raise InvalidForm
        cur = tx._cursor
        cur.execute("""SELECT id, revision, status, proposed_snapshot, resource_id FROM change_sets
                       WHERE org_id=%s AND id=%s AND created_by=%s AND created_by_type='user'
                         AND resource_type='scheduled_task' AND operation=%s FOR SHARE""",
                    (org_id, source_id, user_id, request.operation))
        old = cur.fetchone()
        if not old or old["status"] not in {"conflicted", "expired", "rejected"}:
            raise InvalidForm
        original_key = f"chat-replan:{source_id}:{old['revision']}"
        task_id = submitted_values(form, {}).get("task_id")
        if (key != original_key or request.task_id != task_id
                or request.operation == "update" and task_id != str(old["resource_id"])
                or stable_json_hash(request.definition) != stable_json_hash(old["proposed_snapshot"])):
            raise InvalidForm
        # Never accept a plan, capability grant or signed skill package as input.
        # Rebind the original selections under current permissions.
        definition = task_request_from_snapshot(old["proposed_snapshot"])
        if request.operation == "create":
            definition.update(origin_conversation_id=ref.conversation_id)
            definition.setdefault("status", "active")
        if missing:
            # Only explicit replan can persist the original reference after a
            # read-only projection. Any later validation failure rolls this back.
            source = ref.original(tx, form)
            if not source or str(source["id"]) != source_id:
                raise InvalidForm
            ref.attach(tx, source)
            form["change_set_id"] = source_id
        cur.execute("""SELECT to_jsonb(c) AS receipt FROM change_sets c
                       WHERE org_id=%s AND idempotency_key=%s FOR SHARE""", (org_id, original_key))
        found = cur.fetchone()
        if not found:
            if form["change_set_id"] != source_id:
                raise InvalidForm
            return None, dict(operation=request.operation, task_id=task_id, definition=definition,
                              idempotency_key=original_key, submission_mode="proposal")
        row = found["receipt"]
        submission = (row.get("policy_snapshot") or {}).get("submission") or {}
        expected = stable_json_hash(dict(operation=request.operation, resource_id=task_id,
                                         mode="proposal", definition=definition))
        if (row["recovery_of_id"] is not None or row["created_by"] != user_id or row["created_by_type"] != "user"
                or row["resource_type"] != "scheduled_task" or row["operation"] != request.operation
                or task_id and row["resource_id"] != task_id
                or submission.get("mode") != "proposal" or submission.get("request_hash") != expected):
            raise InvalidForm
        if form["change_set_id"] == row["id"]:
            return row, None
        if form["change_set_id"] != source_id:
            raise InvalidForm
        # RPC 250 deliberately cannot replace an existing reference. Only this
        # validated replan may CAS the two display fields on the locked node.
        cur.execute("""UPDATE messages SET content =
                          jsonb_set(content::jsonb, %s::text[], (content::jsonb #> %s::text[]) ||
                              jsonb_build_object('change_set_id', %s::text, 'result_message', %s::text), FALSE)
                       WHERE id=%s AND conversation_id=%s AND org_id=%s AND role='assistant'
                         AND content::jsonb #>> %s::text[] = %s RETURNING id""",
                    (path, path, row["id"], submission_receipt(row), ref.message_id, ref.conversation_id,
                     org_id, [*path, "change_set_id"], source_id))
        if not cur.fetchone():
            raise InvalidForm
        return row, None
