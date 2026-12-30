"""Host action unit contract. Synthetic rows only, no service connections."""
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from services.conversation_execution import GenerationClaim
from services.task_execution import host_action as host
from services.tools.context import ToolContext


CLAIM = GenerationClaim(
    task_id="t1", execution_token="attempt-one", conversation_id="conversation",
    turn_id="turn", input_message_id="message", base_context_revision=0,
    context_through_message_id=None, execution_attempt=1, execution_mode="interactive",
)
CONTEXT = ToolContext(
    actor_user_id="actor", workspace_owner_id="actor", org_id="org",
    context_scope="user", personal_context_allowed=True, agent_domain="general",
    permission_mode="ask", execution_mode="interactive",
    conversation_id=CLAIM.conversation_id, task_id=CLAIM.task_id,
)


@pytest.fixture
def transaction(monkeypatch):
    db = MagicMock()
    monkeypatch.setattr(host, "get_db", lambda: db)
    monkeypatch.setattr(host, "scope_database", lambda raw, actor, org: raw)
    monkeypatch.setattr(host, "active_task_identity", lambda tx, actor, org: True)
    scope = db.transaction.return_value
    cursor = scope.__enter__.return_value._cursor
    scope.__exit__.return_value = False

    def execute(limit, *, saved=None, confirmed=True, task="t1"):
        claim = replace(CLAIM, task_id=task)
        if saved:
            claim = replace(claim, execution_attempt=2, execution_token="attempt-two")
        context = replace(CONTEXT, action_limit=limit, task_id=task)
        delivery = saved or {host.PROTOCOL: 1, "actor": True, "channel": "web"}
        writes = []

        def response(sql, params):
            if "FROM conversations" in sql:
                row = {"id": claim.conversation_id}
            elif "SELECT delivery_context" in sql:
                row = {"delivery_context": delivery}
            elif "UPDATE tasks" in sql:
                updated = {**delivery, **params[0].obj}
                writes.append(updated)
                row = {"delivery_context": updated}
            elif "SELECT 1 FROM tasks" in sql:
                assert params == (task, claim.execution_token, claim.execution_attempt)
                row = (1,) if confirmed else None
            else:
                pytest.fail("Unexpected transaction operation")
            cursor.fetchone.return_value = row

        cursor.execute.side_effect = response
        result = host.bind_limit(claim=claim, context=context, replay=bool(saved))
        assert result == replace(context, action_limit=result.action_limit)
        return result.action_limit, writes

    return execute


def test_resume_read_only_without_rewriting(transaction):
    first, (saved,) = transaction("read")
    assert first == "read"
    assert transaction(None, saved=saved) == ("read", [])


def test_tightening_persists_on_resume(transaction):
    _, (saved,) = transaction("read")
    level, (updated,) = transaction("partial_read", saved=saved)
    assert level == "partial_read"
    assert updated[host.RECORD]["first"] == "read"
    assert updated[host.RECORD]["ceiling"] == "partial_read"
    assert transaction(None, saved=updated) == ("partial_read", [])


def test_new_task_has_independent_context(transaction):
    transaction("read")
    level, (saved,) = transaction(None, task="t2")
    assert level is None
    assert saved[host.RECORD]["ceiling"] == "unbounded"


@pytest.mark.parametrize("current", [None, "partial_read"])
def test_unconfirmed_claim_stops(transaction, current):
    _, (saved,) = transaction("read")
    with pytest.raises(host.TaskError, match="^REQUEST_CONTEXT_READ_UNCONFIRMED$"):
        transaction(current, saved=saved, confirmed=False)
