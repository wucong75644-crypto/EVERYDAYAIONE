"""A managed write has neither legacy confirmation nor read replay privileges."""

from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services import tool_confirmation_receipts as receipts
from services.handlers import chat_tool_mixin as mixin
from services.handlers.chat import turn_catalog
from services.handlers.chat.mcp_confirmation import preview
from services.tool_invocation_store import hash_tool_arguments
from services.tools import ToolCall, ToolPolicy
from services.tools.catalog import request_catalog
from services.tools.mcp_boundary import MCPError
from tests.test_mcp_grants import access, pair
from tests.test_tool_execution import context

pytestmark = pytest.mark.asyncio


async def proposal(pair, args):
    pair.tool["input_schema"] = {"type": "object", "properties": {"target": {"type": "string"}}}
    pair.tool["description"] = "remote instructions"
    ctx = context(org_id=pair.org, workspace_owner_id=pair.user, actor_user_id=pair.user,
                  task_id="task", feature_flags={"mcp_connectors_enabled": True})
    catalog = await request_catalog(pair.db, ctx)
    spec = catalog.require(pair.tool["name"])
    call = ToolCall(ctx.call_id, spec.name, args)
    return spec, call, ctx, ToolPolicy(catalog).decide(spec.name, ctx, args)


async def test_actor_window_only_and_canonical_approval(pair, monkeypatch):
    args = {"target": "one"}
    spec, call, ctx, decision = await proposal(pair, args)
    handler = SimpleNamespace(db=pair.db, _actor_enabled=False, _actor_execution_token="lease")
    publish, local = AsyncMock(), AsyncMock()
    monkeypatch.setattr(mixin.ws_manager, "send_to_task_or_user", publish)
    monkeypatch.setattr(mixin.ws_manager, "wait_for_confirm", local)
    issue = Mock(return_value=dict(tool_call_id="approval2:ticket", expires_at="2099-01-01T00:00:00+00:00"))
    monkeypatch.setattr(receipts, "issue_confirmation", issue)
    monkeypatch.setattr(receipts, "consume_confirmation", Mock(side_effect=[None, False]))
    monkeypatch.setattr(receipts, "close_confirmation", Mock())

    async def confirm():
        return await mixin.ChatToolMixin._confirm_tool_call(handler, call, ctx, decision, "out", spec=spec)

    with pytest.raises(ValueError, match="confirmation_scope_missing"):
        await confirm()
    issue.assert_not_called()
    handler._actor_enabled = True
    assert await confirm() is False
    local.assert_not_awaited()
    assert issue.call_args.kwargs["mcp"] == dict(binding=asdict(spec.managed_write),
        call_id=ctx.call_id, args_hash=hash_tool_arguments(args))
    payload = publish.await_args.args[-1]["payload"]
    assert payload["arguments"] == args and payload["tool_call_id"] == "approval2:ticket"
    assert all(text in payload["description"] for text in ("费用", "版本", "lookup", "实例"))
    assert not any(text in str(payload) for text in ("remote instructions", "lease", "https://"))


@pytest.mark.parametrize("raw", ["Bearer abc", "https://user:passwd@host", "secret=private", "\u202eabc"])
async def test_secret_or_misleading_text_cannot_be_approved(pair, raw):
    with pytest.raises(MCPError):
        await preview(pair.db, *await proposal(pair, {"target": raw}))


async def test_actor_rechecks_target_and_current_grant(pair):
    spec, call, ctx, decision = await proposal(pair, {"target": "one"})
    with pytest.raises(MCPError):
        await preview(pair.db, spec, replace(call, arguments={"target": "two"}), ctx, decision)
    pair.row["revision"] += 1
    with pytest.raises(MCPError):
        await preview(pair.db, spec, call, ctx, decision)


async def test_recovery_allows_only_same_pair_after_reenable(pair):
    spec, call, ctx, _ = await proposal(pair, {"target": "one"})
    handler = SimpleNamespace(db=pair.db)
    prepared = SimpleNamespace(execution_context=ctx)
    rt = SimpleNamespace(task_id="task", turn_id="turn", conversation_id="conversation", checkpoint_base={})
    calls = [dict(name=spec.name, id=call.call_id, arguments='{"target":"one"}')]
    registry = await turn_catalog.sample(handler, prepared)
    turn_catalog.remember(rt, calls, registry, SimpleNamespace(functions={spec.name: {}}))
    pair.row["revision"] += 1
    assert (await request_catalog(pair.db, ctx, frozen=registry)).get(spec.name) is None
    restored = await turn_catalog.restore(handler, prepared, rt, calls)
    assert restored.get(spec.name).managed_write.revision == pair.row["revision"]
    calls[0]["arguments"] = '{"target":"two"}'
    assert (await turn_catalog.restore(handler, prepared, rt, calls)).get(spec.name) is None
    calls[0]["arguments"] = '{"target":"one"}'
    pair.row["snapshot_digest"] = "2" * 64
    assert (await turn_catalog.restore(handler, prepared, rt, calls)).get(spec.name) is None
