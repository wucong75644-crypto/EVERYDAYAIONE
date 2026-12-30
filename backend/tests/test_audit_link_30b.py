"""Chat and ToolLoop audit failures must identify the same invocation, without payloads."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from loguru import logger

from services.agent.loop_hooks import ToolAuditHook
from services.agent.observability import get_trace_id, set_trace_id
from services.agent.tool_audit import ToolAuditEntry, record_tool_audit
from services.handlers.chat_tool_mixin import ChatToolMixin
from services.handlers.chat_tool_result_mixin import ChatToolResultMixin, ToolResultContext


@pytest.fixture
def events():
    rows = []
    sink = logger.add(lambda message: rows.append(message.record))
    try:
        yield rows
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("match", [True, False])
async def test_chat_carries_only_own_trace(match):
    task = str(uuid4())
    host = SimpleNamespace(org_id="org", db=MagicMock())
    before = get_trace_id()
    try:
        set_trace_id(task if match else str(uuid4()))
        with patch("services.agent.tool_audit.record_tool_audit") as capture:
            ChatToolMixin._emit_tool_audit(
                host, task, "conv", "user", "file_search", "call", 1, {}, 5, 2, "success",
            )
            await asyncio.sleep(0)
            capture.assert_awaited_once()
            assert capture.await_args.args[1].trace_id == (task if match else "")
    finally:
        set_trace_id(before)


@pytest.mark.asyncio
async def test_dispatch_and_write_have_matching_safe_identity(events):
    task = str(uuid4())
    call = f"actor-call:{uuid4()}:round:10:index:2:" + "a" * 24
    failure = RuntimeError("private DB message")
    host = SimpleNamespace(_emit_tool_audit=MagicMock(side_effect=failure))
    context = ToolResultContext(task, "conv", "message", "user", "file_search", call, 1, {}, 4)
    ChatToolResultMixin._audit_tool_result(host, context, 2, "success")
    with patch("services.agent.tool_audit.build_args_hash", side_effect=failure):
        await ToolAuditHook().on_tool_end(
            SimpleNamespace(task_id=task, user_id="user", conversation_id="conv", org_id="org", turn=1),
            "file_search", {}, "ok", "success", 4, False, False, call,
        )
    db = MagicMock()
    db.table.side_effect = failure
    await record_tool_audit(db, ToolAuditEntry(
        task, "conv", "user", "org", "file_search", call, 1, "", 2, 4, "success",
    ))
    db.table.assert_called_once()
    assert len(events) == 3
    for stage, row in zip(("dispatch", "dispatch", "write"), events):
        assert row["level"].name == "WARNING"
        assert f"Tool audit {stage} failed" in row["message"]
        assert row["extra"]["task_id"] == task
        assert row["extra"]["tool_call_id"] == call
        assert "RuntimeError" in row["message"]
        assert "private DB message" not in str(row)


@pytest.mark.asyncio
async def test_untrusted_id_uses_stable_digest_without_corrupting_db_identity(events):
    db = MagicMock()
    db.table.return_value.insert.return_value.execute.side_effect = RuntimeError("secret")
    task = "private-task"
    calls = ["private-call\n" + "x" * 1000 + suffix for suffix in ("1", "1", "2")]
    for call in calls:
        await record_tool_audit(db, ToolAuditEntry(
            task, "conv", "user", "org", "file_search", call, 1, "", 2, 4, "success",
            trace_id=task, execution={"handler_started": True},
        ))
    assert [c.args[0]["tool_call_id"] for c in db.table.return_value.insert.call_args_list] == calls
    assert len(events) == 6
    ids = [r["extra"]["tool_call_id"] for r in events]
    assert ids[0] == ids[1] == ids[2] == ids[3] != ids[4] == ids[5]
    assert all("private-" not in str(r) and "secret" not in str(r) for r in events)
