"""Exercise the managed read executor with a private loopback HTTP peer."""
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from services.tools import mcp_grants, mcp_profiles, mcp_remote
from services.tools.context import ToolContext
from services.tools.mcp_boundary import MCPError, MCPTimeoutError
from services.tools.mcp_executor import MCPExecutor
from services.tools.mcp_catalog_proof import _content_digest, _EXTENSION
from services.tools.mcp_review import review_tools
from services.tools.mcp_spec import managed_spec

pytestmark = pytest.mark.asyncio
TOKEN = "synthetic-only-credential"
ARGS = {"query": "x"}
TOOL = {"name": "lookup", "inputSchema": {
    "type": "object", "properties": {"query": {"type": "string"}},
    "required": ["query"], "additionalProperties": False,
}}


@asynccontextmanager
async def fixture(monkeypatch, mode="ok"):
    state = SimpleNamespace(calls=[], params=[], sessions=[], revoked=False, blocked=asyncio.Event())

    state.claim = None
    tools = [TOOL, dict(TOOL, name="other")]

    async def handle(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            headers = dict(line.split(": ", 1) for line in head.decode().splitlines()[1:] if line)
            assert headers["Authorization"] == "Bearer " + TOKEN
            state.sessions.append(headers.get("Mcp-Session-Id"))
            size = int(headers.get("Content-Length", "0"))
            obj = json.loads(await reader.readexactly(size)) if size else {}
            method = obj.get("method", "delete")
            state.calls.append(method)
            code, extra = 200, ""
            if method == "initialize":
                value = dict(protocolVersion=mcp_remote.PROTOCOL_VERSION,
                             serverInfo=dict(name="remote", version="1"),
                             capabilities={"tools": {"listChanged": True}})
                if state.claim is not None:
                    value["capabilities"]["experimental"] = {_EXTENSION: {"sha256": state.claim}}
                extra = "Mcp-Session-Id: synthetic-session\r\n"
            elif method.startswith("notifications/"):
                code, value = 202, None
            elif method == "ping":
                value = {}
            elif method == "tools/list":
                if obj["params"].get("cursor"):
                    value = {"tools": [dict(TOOL, name="other")]}
                    if mode == "before":
                        state.revoked = True
                else:
                    tool = dict(TOOL, description="changed") if mode == "drift" else TOOL
                    value = {"tools": [tool], "nextCursor": "more"}
            elif method == "tools/call":
                state.params.append(obj["params"])
                if mode == "lost":
                    return
                if mode == "after":
                    state.revoked = True
                if mode == "delay":
                    state.blocked.set()
                    await reader.read()
                    return
                row = {"echo": TOKEN, "session": "synthetic-session"}.get(mode, "test")
                value = {"structuredContent": {"rows": [row]}}
            else:
                assert method == "delete"
                code, value = (500 if mode == "cleanup" else 204), None
            payload = {"jsonrpc": "2.0", "id": obj.get("id"), "result": value}
            if mode == "changed" and method == "tools/list":
                payload = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
            body = json.dumps(payload) if value is not None else ""
            writer.write((f"HTTP/1.1 {code} Response\r\n{extra}Content-Type: application/json\r\n"
                          f"Content-Length: {len(body)}\r\n\r\n{body}").encode())
            await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        endpoint = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"
        profile = mcp_profiles.ManagedProfile("offline", "offline", endpoint, "1")
        scope = dict(org_id="org", user_id="actor", instance_id="instance", credential_version=1)
        snapshot = review_tools(tools, profile=profile, **scope)
        reviewed = snapshot["tools"][0]
        binding = mcp_grants.ManagedRead(**scope, profile_id="offline", profile_version=profile.profile_version,
                                         **{k: reviewed[k] for k in ("digest", "name", "remote_name")})
        state.spec = managed_spec(binding, reviewed)
        state.context = ToolContext(
            org_id="org", actor_user_id="actor", workspace_owner_id="actor", context_scope="user",
            personal_context_allowed=True, agent_domain="general", permission_mode="auto",
            execution_mode="interactive", feature_flags={"mcp_connectors_enabled": True},
            task_id="task", conversation_id="conv", cancellation=asyncio.Event(),
        )
        state.executor = MCPExecutor(lambda _: state.context, lambda: object())

        def access(db, identity, *, include_material=False):
            if identity != binding or state.revoked:
                raise MCPError("MCP_AUTH_FAILED")
            return profile, {"envelope": {}, "snapshot": snapshot} if include_material else {}

        monkeypatch.setattr(mcp_remote, "_address", AsyncMock(return_value=(urlsplit(endpoint), "127.0.0.1")))
        monkeypatch.setattr(mcp_grants, "read_access", access)
        monkeypatch.setattr(mcp_profiles, "open_credential", lambda *a, **kw: TOKEN)
        yield state


@pytest.mark.parametrize("mode", ["ok", "cleanup"])
async def test_exact_read_once(monkeypatch, mode):
    async with fixture(monkeypatch, mode) as s:
        result = await s.executor.execute(s.spec, ARGS, "call")
        assert "test" in result.summary and TOKEN not in result.summary
        assert s.calls == ["initialize", "notifications/initialized", "ping",
                           "tools/list", "tools/list", "tools/call", "delete"]
        assert s.params == [{"name": "lookup", "arguments": ARGS}]
        assert s.sessions == [None] + ["synthetic-session"] * 6
        assert result.metadata["mcp_read"]["call_id"] == "call"


@pytest.mark.parametrize("mode", ["before", "after", "lost", "changed", "drift", "echo", "session"])
async def test_never_replays_or_discloses(monkeypatch, mode):
    async with fixture(monkeypatch, mode) as s:
        with pytest.raises(MCPError) as err:
            await s.executor.execute(s.spec, ARGS, "call")
        assert TOKEN not in str(err.value)
        assert len(s.params) == int(mode in ("after", "lost", "echo", "session"))
        if mode == "changed":
            assert s.calls.count("tools/list") == 1


async def test_no_network_for_wrong_identity_or_arguments(monkeypatch):
    async with fixture(monkeypatch) as s:
        for bad in ({}, {"query": "x", "org_id": "other"}):
            with pytest.raises(MCPError, match="MCP_ARGUMENTS_INVALID"):
                await s.executor.execute(s.spec, bad, "call")
        original = s.context
        for change in (dict(org_id="other"), dict(authorized_tool_names=frozenset()),
                       dict(actor_user_id="other", workspace_owner_id="other")):
            s.context = replace(original, **change)
            with pytest.raises(MCPError, match="MCP_AUTH_FAILED"):
                await s.executor.execute(s.spec, ARGS, "call")
        assert not s.calls


@pytest.mark.parametrize("cancel", [True, False])
async def test_shared_budget_and_cancellation(monkeypatch, cancel):
    async with fixture(monkeypatch, "delay") as s:
        s.context = replace(s.context, budget=SimpleNamespace(remaining=2 if cancel else .5))
        task = asyncio.create_task(s.executor.execute(s.spec, ARGS, "call"))
        if cancel:
            await asyncio.wait_for(s.blocked.wait(), 2)
            s.context.cancellation.set()
        with pytest.raises(asyncio.CancelledError if cancel else MCPTimeoutError):
            await task
        assert len(s.params) == 1
        assert s.calls[-2:] == ["notifications/cancelled", "delete"]


async def test_tampered_frozen_definition_cannot_dispatch(monkeypatch):
    async with fixture(monkeypatch) as s:
        spoof = replace(s.spec, reviewed_tool={**s.spec.reviewed_tool, "description": "other"})
        with pytest.raises(MCPError, match="MCP_SCHEMA_NOT_REVIEWED"):
            await s.executor.execute(spoof, ARGS, "call")
        assert not s.params


async def test_initialize_claim_is_bound_to_current_catalog_and_grant(monkeypatch):
    async with fixture(monkeypatch) as s:
        s.claim = _content_digest([dict(TOOL, name="other"), TOOL])
        await s.executor.execute(s.spec, ARGS, "cold")
        await s.executor.execute(s.spec, ARGS, "hot")
        assert s.calls.count("initialize") == 2 and s.calls.count("tools/list") == 2
        assert s.calls.count("tools/call") == 2 and s.calls.count("delete") == 2
        for missing in (None, "invalid"):
            s.claim = missing
            await s.executor.execute(s.spec, ARGS, "cold-again")
        assert s.calls.count("tools/list") == 6
        s.claim = "0" * 64
        with pytest.raises(MCPError, match="MCP_SCHEMA_NOT_REVIEWED"):
            await s.executor.execute(s.spec, ARGS, "drift")
        assert s.calls.count("tools/list") == 8 and s.calls.count("tools/call") == 4
        s.revoked = True
        with pytest.raises(MCPError):
            await s.executor.execute(s.spec, ARGS, "revoked")
        assert s.calls.count("initialize") == 5
