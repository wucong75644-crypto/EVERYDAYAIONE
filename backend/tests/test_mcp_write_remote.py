"""A consumed approval allows one scoped operation. Only its status can be recovered."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest

from services.tools import mcp_write_remote as wire
from services.tools.mcp_remote import _Session
from services.tools.mcp_review import review_tools
from services.tools.mcp_audit import decorate_result, verify_managed_replay
from services.tools.mcp_boundary import MCPError
from services.tools.mcp_checkpoint import remember_invocation, restore_invocations
from services.tools.mcp_executor import MCPExecutor
from services.tools.mcp_grants import ManagedWrite
from services.tools.mcp_profiles import ManagedProfile
from services.tools.mcp_spec import managed_write_spec
from services.tools.policy import ToolCall
from services.tools.result import ToolResult
from services.task_execution.mcp_writes import _result
from tests.test_tool_execution import context


@pytest.fixture
def pair(monkeypatch):
    ctx = context(task_id="task", feature_flags={"mcp_connectors_enabled": True})
    profile = ManagedProfile("alpha", "Alpha", "https://alpha.invalid/mcp", "v1")
    tools = [
        dict(name=action, inputSchema=dict(type="object", properties={field: {"type": "string"}},
                                         additionalProperties=False, required=[field]),
             annotations=dict(readOnlyHint=action == "query", idempotentHint=True))
        for action, field in (("submit", "target"), ("query", "operation_id"))
    ]
    reviewed = review_tools(tools, profile=profile, org_id="org", user_id="actor",
                                 instance_id="instance", credential_version=1)
    lookup, action = reviewed["tools"]
    binding = ManagedWrite("org", "actor", "instance", "alpha", profile.profile_version, 1,
                           action["digest"], action["name"], action["remote_name"], 4,
                           reviewed["snapshot_digest"], lookup["digest"], lookup["name"],
                           lookup["remote_name"], "operation-v1")
    spec = managed_write_spec(binding, action)
    args = dict(db=object(), spec=spec, context=ctx, context_provider=lambda _: ctx,
                call_id="call", arguments={"target": "private"}, operation_id="c" * 64,
                envelope={}, recovery=False, before_send=AsyncMock())
    sent = []
    access = Mock(return_value=profile)
    monkeypatch.setattr(wire, "write_snapshot", lambda *_: (profile, reviewed))
    monkeypatch.setattr(wire, "write_access", access)
    monkeypatch.setattr(wire, "open_credential", lambda *_a, **_k: "private-key")

    async def inspect(profile, token, discover, authorize, *, prepare_call, before_send, catalog):
        await authorize()
        params = prepare_call(catalog.review(tools))
        await authorize()
        if before_send:
            await before_send()
        sent.append(params)
        return {"structuredContent": {"operation_id": args["operation_id"], "state": "accepted"}}, ""

    monkeypatch.setattr(wire, "_inspect", inspect)
    return SimpleNamespace(args=args, ctx=ctx, spec=spec, sent=sent, tools=tools, access=access)


@pytest.mark.asyncio
async def test_original_key_and_status_only_recovery(pair):
    op = pair.args["operation_id"]
    assert await wire.exchange(**pair.args) == {"operation_id": op, "state": "accepted"}
    assert pair.sent == [{"name": "submit", "arguments": {"target": "private"}, "_meta": {"operation_id": op}}]
    assert await wire.exchange(**dict(pair.args, recovery=True, before_send=None)) == {"operation_id": op, "state": "accepted"}
    pair.args["before_send"].assert_awaited_once_with()
    assert pair.sent[1:] == [{"name": "query", "arguments": {"operation_id": op}}]


@pytest.mark.parametrize("changed", ["actor", "write", "query", "grant", "direct", "args", "schedule"])
@pytest.mark.asyncio
async def test_no_send_on_scope_or_definition_change(pair, changed):
    if changed == "actor":
        pair.args["context_provider"] = lambda _: replace(pair.ctx, actor_user_id="other", workspace_owner_id="other")
    elif changed in {"write", "query"}:
        pair.tools[int(changed == "query")]["description"] = "unapproved"
    elif changed == "grant":
        pair.access.side_effect = [pair.access.return_value, MCPError("MCP_AUTH_FAILED")]
    elif changed == "args":
        pair.args["arguments"]["operation_id"] = "fake"
    elif changed == "schedule":
        pair.args["context"] = replace(pair.ctx, execution_mode="scheduled")
    with pytest.raises(MCPError):
        if changed == "direct":
            await MCPExecutor(lambda _: pair.ctx).execute(pair.spec, {"target": "private"}, "call")
        else:
            await wire.exchange(**pair.args)
    assert not pair.sent


@pytest.mark.asyncio
async def test_cancel_before_send(pair):
    event = asyncio.Event()
    event.set()
    with pytest.raises(asyncio.CancelledError):
        await wire.exchange(**dict(pair.args, context=replace(pair.ctx, cancellation=event)))
    pair.access.assert_not_called()
    assert not pair.sent


@pytest.mark.parametrize("raw", [
    {"content": [{"type": "text", "text": "completed"}]},
    {"structuredContent": {"operation_id": "other", "state": "completed"}},
    {"structuredContent": {"operation_id": "original", "state": "unknown"}},
    {"structuredContent": {"operation_id": "original", "state": "completed", "error": True}},
    {"structuredContent": {"operation_id": "original", "state": "completed"}, "isError": True},
])
def test_unproven_reply_is_never_completion(raw):
    with pytest.raises(MCPError):
        wire._receipt(raw, "original", None)


def test_marker_never_replays_a_write_as_a_read(pair):
    decision = wire.ToolPolicy(wire.ToolRegistry([pair.spec])).decide(pair.spec.name, pair.ctx, pair.args["arguments"])
    call = ToolCall("call", pair.spec.name, pair.args["arguments"])
    result = decorate_result(ToolResult.wrap(_result(pair.args["operation_id"], "accepted"),
                                             context=pair.ctx, decision=decision, call=call), pair.spec)
    actor = SimpleNamespace(task_id="task", turn_id="turn", conversation_id="conversation", mcp_invocations={})
    remember_invocation(actor, result)
    payload = {"mcp_invocations": list(actor.mcp_invocations.values())}
    assert "private" not in str(payload) and pair.args["operation_id"] not in str(payload)
    assert restore_invocations(payload, actor)["call"]["result"].keys() == {"managed_fingerprint"}
    assert not verify_managed_replay(replace(result, audit={"origin": result.audit}), spec=pair.spec,
                                     context=pair.ctx, call_id="call", arguments_hash="a" * 64)


@pytest.mark.asyncio
async def test_no_socket_bytes_before_claim():
    session = _Session(urlsplit("http://127.0.0.1/mcp"), "127.0.0.1", "fixture-only")
    writer = Mock(drain=AsyncMock())
    denied = AsyncMock(side_effect=MCPError("MCP_AUTH_FAILED"))
    with pytest.raises(MCPError):
        await session.exchange(None, writer, "tools/call", {}, before_send=denied)
    writer.write.assert_not_called()
    denied.assert_awaited_once_with()
    session.response = AsyncMock(return_value={})
    allowed = AsyncMock(side_effect=lambda: writer.write.assert_not_called())
    await session.exchange(None, writer, "tools/call", {}, before_send=allowed)
    assert writer.write.called
    await session.exchange(None, writer, "ping", {}, before_send=allowed)
    allowed.assert_awaited_once_with()


@pytest.mark.parametrize("changed", ["org_id", "user_id", "instance_id", "credential_version"])
def test_shared_tool_names_do_not_share_catalog_proofs(monkeypatch, pair, changed):
    from collections import OrderedDict
    from services.tools import mcp_catalog_proof as proofs
    monkeypatch.setattr(proofs, "_PROOFS", OrderedDict())
    scope = dict(org_id="org", user_id="actor", instance_id="instance", credential_version=1,
                 profile=ManagedProfile("alpha", "Alpha", "https://alpha.invalid/mcp", "v1"))
    snapshot = review_tools(pair.tools, **scope)
    hint = {"experimental": {proofs._EXTENSION: {"sha256": proofs._content_digest(pair.tools)}}}
    cold = proofs.CatalogProof(scope, snapshot)
    assert not cold.confirmed(hint)
    assert cold.review(pair.tools) == snapshot
    warm = proofs.CatalogProof(scope, snapshot)
    assert warm.confirmed(hint)
    assert warm.review(None) == snapshot
    assert wire._pair(warm.review(None), pair.spec)[1]["name"] == pair.spec.managed_write.status_name
    other = proofs.CatalogProof({**scope, changed: 2 if changed == "credential_version" else "other"}, snapshot)
    assert not other.confirmed(hint)
    with pytest.raises(MCPError):
        other.review(None)
