"""Transport integration using independent IPv4 loopback HTTP peers only."""
import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import pytest

from services.tools import mcp_remote as remote
from services.tools.mcp_boundary import MCPError, MCPTimeoutError

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def peer(name="alpha", mode="normal"):
    calls, tokens, sessions = [], [], []
    blocked, closed = asyncio.Event(), asyncio.Event()

    async def handle(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            headers = dict(h.split(": ", 1) for h in head.decode().splitlines()[1:] if h)
            size = int(headers.get("Content-Length", 0))
            obj = json.loads(await reader.readexactly(size)) if size else {}
            method = obj.get("method", "delete")
            calls.append(method)
            tokens.append(headers["Authorization"])
            sessions.append(headers.get("Mcp-Session-Id"))
            code, kind, extra = 200, "application/json", ""
            if method == "initialize":
                result = dict(protocolVersion="old" if mode == "old" else remote.PROTOCOL_VERSION,
                              serverInfo=dict(name=name, version="1"),
                              capabilities={} if mode == "no-tools" else {"tools": {"listChanged": True}})
                extra = f"Mcp-Session-Id: {name}\r\n"
                if mode == "redirect":
                    code, extra = 307, "Location: /elsewhere\r\n"
            elif method.startswith("notifications/"):
                code, result = 202, None
            elif method == "delete":
                code, result = 204, None
            elif method == "ping":
                result = {}
            else:
                assert method == "tools/list"
                cursor = obj["params"].get("cursor")
                result = {"tools": [dict(name=name + (cursor or "1"))]}
                if not cursor or mode == "loop":
                    result["nextCursor"] = "2"
                if mode == "too-many":
                    result["nextCursor"] = str(len(calls))
                if cursor and mode == "disconnect":
                    return
                if mode == "huge":
                    result["extra"] = "x" * 65536
                if mode == "pause":
                    blocked.set()
                    await reader.read()
                    closed.set()
                    return
            payload = {"jsonrpc": "2.0", "id": obj.get("id"), "result": result}
            if method == "tools/list" and (mode == "changed" or (
                mode == "once" and calls.count("tools/list") == 2
            )):
                payload = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
            body = json.dumps(payload) if result is not None else ""
            if mode in ("sse", "changed", "once") and body:
                kind, body = "text/event-stream", f": open\r\n\r\ndata: {body}\r\n\r\n"
            writer.write((f"HTTP/1.1 {code} Reply\r\n{extra}Content-Type: {kind}\r\n"
                          f"Content-Length: {len(body)}\r\n\r\n{body}").encode())
            await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"
        profile = remote.ManagedProfile(name, name, url, "1")

        async def inspect(discover=True, authorize=None):
            return await remote.inspect_remote(profile=profile, token="test-" + name, discover=discover,
                                               authorize=authorize or AsyncMock())

        previous = remote._address

        async def loopback(endpoint):
            if endpoint == url:
                return urlsplit(url), "127.0.0.1"
            return await previous(endpoint)

        with patch.object(remote, "_address", loopback):
            yield inspect, calls, tokens, sessions, blocked, closed


async def test_two_peers_sessions_and_probe(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    async with peer() as a, peer("bravo", "sse") as b:
        assert await asyncio.gather(a[0](), b[0]()) == [
            [{"name": "alpha1"}, {"name": "alpha2"}], [{"name": "bravo1"}, {"name": "bravo2"}],
        ]
        for name, (_, calls, tokens, sessions, *_) in (("alpha", a), ("bravo", b)):
            assert calls == ["initialize", "notifications/initialized", "ping", "tools/list", "tools/list", "delete"]
            assert set(tokens) == {"Bearer test-" + name}
            assert sessions == [None] + [name] * 5
        assert await a[0](False) == []
        assert a[1][-4:] == ["initialize", "notifications/initialized", "ping", "delete"]


@pytest.mark.parametrize("mode", ["old", "no-tools", "loop", "changed", "huge", "redirect", "disconnect", "too-many"])
async def test_refuses_incomplete_snapshots(mode):
    async with peer(mode=mode) as (inspect, calls, *_):
        with pytest.raises(MCPError) as err:
            await inspect()
        assert "test-alpha" not in str(err.value)
        assert "tools/call" not in calls
        if mode == "redirect":
            assert calls == ["initialize"]
        elif mode == "too-many":
            assert calls.count("tools/list") == 8
        else:
            assert calls[-1] == "delete"


@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_timeout_close_socket(monkeypatch, cancel):
    async with peer(mode="pause") as (inspect, calls, _, _, blocked, closed):
        monkeypatch.setattr(remote, "_TIMEOUT", 1 if cancel else .25)
        task = asyncio.create_task(inspect())
        await asyncio.wait_for(blocked.wait(), 2)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else MCPTimeoutError):
            await task
        await asyncio.wait_for(closed.wait(), 1)
        assert calls[-2:] == ["notifications/cancelled", "delete"]


async def test_revoke_before_second_send():
    async with peer() as (inspect, calls, *_):
        with pytest.raises(PermissionError):
            await inspect(authorize=AsyncMock(side_effect=[None] * 4 + [PermissionError()]))
        assert calls == ["initialize"]


async def test_dns_answers_and_socket_are_both_checked(monkeypatch):
    loop = asyncio.get_running_loop()
    lookup = AsyncMock(return_value=[(0, 0, 0, "", (ip, 443)) for ip in ("8.8.8.8", "127.0.0.1")])
    monkeypatch.setattr(loop, "getaddrinfo", lookup)
    with pytest.raises(MCPError):
        await remote._address("https://example.org/mcp")
    lookup.return_value = lookup.return_value[:1]
    target, address = await remote._address("https://example.org/mcp")
    assert address == "8.8.8.8"
    from unittest.mock import MagicMock
    writer = MagicMock()
    writer.get_extra_info.return_value = ("127.0.0.1", 443)
    connect = AsyncMock(return_value=(None, writer))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    with pytest.raises(MCPError):
        await remote._Session(target, address, "fake").connect()
    assert connect.await_args.args == (address, 443)
    assert connect.await_args.kwargs["server_hostname"] == "example.org"
    writer.close.assert_called_once()
    writer.write.assert_not_called()


async def test_list_changed_discards_old_pages_and_restarts_once():
    async with peer(mode="once") as (inspect, calls, *_):
        assert await inspect() == [{"name": "alpha1"}, {"name": "alpha2"}]
        assert calls.count("tools/list") == 4
        assert calls.count("initialize") == 1
        assert "tools/call" not in calls
    async with peer(mode="changed") as (inspect, calls, *_):
        with pytest.raises(MCPError):
            await inspect()
        assert calls.count("tools/list") == 2


@pytest.mark.parametrize("endpoint", [
    "http://127.0.0.1:8123/mcp", "https://127.0.0.1:8123/mcp", "http://example.org/mcp",
])
async def test_unmanaged_endpoint_rejected_before_resolution_or_connection(monkeypatch, endpoint):
    lookup, connect = AsyncMock(), AsyncMock()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    profile = remote.ManagedProfile("unmanaged", "test", endpoint, "1")
    with pytest.raises(MCPError, match="MCP_PROTOCOL_ERROR"):
        await remote.inspect_remote(profile=profile, token="fake", discover=False, authorize=AsyncMock())
    lookup.assert_not_awaited()
    connect.assert_not_awaited()
