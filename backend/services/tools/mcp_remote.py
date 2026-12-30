"""One private MCP session for inspection or one preauthorized tool call."""
import asyncio
import json
import re
import socket
import ssl
from ipaddress import ip_address
from urllib.parse import urlsplit

import h11

from .mcp_boundary import MAX_WIRE_BYTES, MCPError, bounded_json
from .mcp_client import PROTOCOL_VERSION, bounded_operation
from .mcp_profiles import ManagedProfile, _valid_endpoint, public_address

_TIMEOUT = 5.0
_MAX_PAGES = 8


def _check(condition, code="MCP_PROTOCOL_ERROR"):
    if not condition:
        raise MCPError(code)


async def _address(url):
    target = urlsplit(url)
    _check(_valid_endpoint(url))
    answers = await asyncio.get_running_loop().getaddrinfo(
        target.hostname, target.port or 443, type=socket.SOCK_STREAM,
    )
    _check(answers and all(public_address(row[4][0]) for row in answers), "MCP_UNAVAILABLE")
    return target, answers[0][4][0]


def _unique(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs))
    return result


class _ListChanged(MCPError):
    pass


def _result(data, request_id):
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    bounded_json(obj)
    _check(isinstance(obj, dict) and obj.get("jsonrpc") == "2.0")
    if obj.get("method") == "notifications/tools/list_changed":
        _check("id" not in obj and "result" not in obj and "error" not in obj)
        raise _ListChanged("MCP_PROTOCOL_ERROR")
    _check("method" not in obj and type(obj.get("id")) is int and obj["id"] == request_id)
    _check("error" not in obj, "MCP_REMOTE_ERROR")
    _check(isinstance(obj.get("result"), dict))
    return obj["result"]


def _header(headers, name):
    values = [v for k, v in headers if k == name]
    _check(len(values) <= 1)
    return values[0] if values else b""


class _Session:
    def __init__(self, target, address, token):
        self.target = target
        self.address = address
        self.token = token
        self.session_id = b""
        self.tls = ssl.create_default_context() if target.scheme == "https" else None
        self.request_id = 0
        self.pending = None

    async def connect(self):
        reader, writer = await asyncio.open_connection(
            self.address, self.target.port or 443, ssl=self.tls,
            server_hostname=self.target.hostname if self.tls else None,
        )
        if ip_address(writer.get_extra_info("peername")[0]) != ip_address(self.address):
            writer.close()
            raise MCPError("MCP_UNAVAILABLE")
        return reader, writer

    async def exchange(self, reader, writer, method, params, *, before_send=None):
        headers = [
            ("Host", self.target.netloc), ("Authorization", "Bearer " + self.token),
            ("Accept", "application/json, text/event-stream"), ("Connection", "close"),
        ]
        if method != "initialize":
            headers.append(("MCP-Protocol-Version", PROTOCOL_VERSION))
        if self.session_id:
            headers.append(("Mcp-Session-Id", self.session_id))
        data = b""
        pending = None
        if method:
            msg = {"jsonrpc": "2.0", "method": method, "params": params}
            if not method.startswith("notifications/"):
                self.request_id += 1
                msg["id"] = self.request_id
                if method != "initialize":
                    pending = self.request_id
            data = bounded_json(msg).encode()
            headers.extend([("Content-Type", "application/json"), ("Content-Length", str(len(data)))])
        conn = h11.Connection(h11.CLIENT)
        header = conn.send(h11.Request(
            method="POST" if method else "DELETE", target=self.target.path or "/", headers=headers,
        ))
        if method == "tools/call" and before_send is not None:
            # The socket is open and the body frozen. Do not yield between the
            # committed single-use claim and the first write to this socket.
            await before_send()
        self.pending = pending
        writer.write(header)
        writer.write(conn.send(h11.Data(data=data)))
        writer.write(conn.send(h11.EndOfMessage()))
        await writer.drain()
        result = await self.response(reader, conn, method)
        self.pending = None
        return result

    async def response(self, reader, conn, method):
        body = bytearray()
        sse = False
        received = 0
        while True:
            event = conn.next_event()
            if event is h11.NEED_DATA:
                raw = await reader.read(8192)
                received += len(raw)
                _check(received <= MAX_WIRE_BYTES + 16384, "MCP_PAYLOAD_LIMIT")
                conn.receive_data(raw)
            elif isinstance(event, h11.Response):
                if not method:
                    _check(event.status_code in (200, 202, 204, 405))
                    return
                session = _header(event.headers, b"mcp-session-id")
                if session and method == "initialize":
                    _check(re.fullmatch(rb"[!-~]{1,512}", session))
                    self.session_id = session
                _check(not session or session == self.session_id)
                if method.startswith("notifications/"):
                    _check(event.status_code == 202)
                    continue
                _check(event.status_code == 200, "MCP_REMOTE_ERROR")
                kind = _header(event.headers, b"content-type").split(b";")[0].strip().lower()
                _check(kind in (b"application/json", b"text/event-stream"))
                sse = kind == b"text/event-stream"
            elif isinstance(event, h11.Data):
                body.extend(event.data)
                _check(len(body) <= MAX_WIRE_BYTES, "MCP_PAYLOAD_LIMIT")
                if sse and b"\n" in event.data:
                    frames = body.replace(b"\r\n", b"\n").split(b"\n\n")
                    for frame in frames[:-1]:
                        data = b"\n".join(line[5:].lstrip(b" ") for line in frame.splitlines()
                                          if line.startswith(b"data:"))
                        if data:
                            return _result(data, self.request_id)
            elif isinstance(event, h11.EndOfMessage):
                if method.startswith("notifications/"):
                    _check(not body)
                    return
                _check(not sse)
                return _result(body, self.request_id)
            else:
                raise MCPError("MCP_PROTOCOL_ERROR")


async def _safe(operation):
    try:
        return await operation
    except MCPError:
        raise
    except (ValueError, h11.ProtocolError, RecursionError):
        raise MCPError("MCP_PROTOCOL_ERROR") from None
    except Exception:
        raise MCPError("MCP_UNAVAILABLE") from None


async def _inspect(profile, token, discover, authorize, *, prepare_call=None, before_send=None, catalog=None):
    _check(isinstance(profile, ManagedProfile) and re.fullmatch(r"[!-~]{1,4096}", token))
    await authorize()
    target, address = await _safe(_address(profile.endpoint))
    session = _Session(target, address, token)

    async def request(method, params=None):
        await authorize()
        reader, writer = await _safe(session.connect())
        try:
            await authorize()
            return await _safe(session.exchange(reader, writer, method, params or {}, before_send=before_send))
        finally:
            writer.close()

    try:
        tools = await _negotiate(request, discover, refresh=prepare_call is None, catalog=catalog)
        if prepare_call is not None:
            # Tool calls are never retried. Any change during discovery or dispatch
            # invalidates this attempt, even if the server stays connected.
            params = prepare_call(catalog.review(tools))
            result = await request("tools/call", params)
            await authorize()
    except (MCPError, asyncio.CancelledError):
        # Best effort only, never evidence of remote cancellation. Revocation
        # still stops both cleanup requests before any credentials are sent.
        try:
            async with asyncio.timeout(.25):
                if session.pending is not None:
                    await request("notifications/cancelled", {"requestId": session.pending})
                if session.session_id:
                    await request(None)
        except Exception:
            pass
        raise
    if prepare_call is None:
        if session.session_id:
            await request(None)
        return tools
    if session.session_id:
        # A failed DELETE cannot turn an observed result into a retry signal.
        try:
            async with asyncio.timeout(.25):
                await request(None)
        except (TimeoutError, MCPError):
            pass
    return result, session.session_id.decode("ascii")


async def _negotiate(request, discover, *, refresh, catalog=None):
    info = await request("initialize", {
        "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
        "clientInfo": {"name": "everydayai", "version": "1"},
    })
    capabilities = info.get("capabilities")
    _check(info.get("protocolVersion") == PROTOCOL_VERSION and isinstance(capabilities, dict)
           and isinstance(capabilities.get("tools"), dict), "MCP_INCOMPATIBLE")
    server = info.get("serverInfo")
    _check(isinstance(server, dict) and all(isinstance(server.get(k), str) and server[k]
                                            for k in ("name", "version")))
    _check(type(capabilities["tools"].get("listChanged", False)) is bool)
    await request("notifications/initialized")
    _check(await request("ping") == {})
    tools = []
    if discover:
        if catalog is not None and catalog.confirmed(capabilities):
            return None
        cursor = None
        seen = set()
        refreshed = False
        for _ in range(_MAX_PAGES):
            try:
                page = await request("tools/list", {"cursor": cursor} if cursor else {})
            except _ListChanged as exc:
                if not refresh or not capabilities["tools"].get("listChanged") or refreshed:
                    raise MCPError("MCP_PROTOCOL_ERROR") from exc
                # Discard every old page. One full restart shares the same
                # deadline and page allowance; never replay business requests.
                refreshed = True
                tools.clear()
                seen.clear()
                cursor = None
                continue
            rows = page.get("tools")
            _check(isinstance(rows, list) and all(isinstance(row, dict) for row in rows))
            tools.extend(rows)
            bounded_json(tools)
            if "nextCursor" not in page:
                break
            cursor = page["nextCursor"]
            _check(isinstance(cursor, str) and 0 < len(cursor) <= 1024 and cursor not in seen)
            seen.add(cursor)
        else:
            raise MCPError("MCP_PAYLOAD_LIMIT")
    return tools


async def inspect_remote(*, profile: ManagedProfile, token: str, discover: bool, authorize) -> list[dict]:
    """Keep the existing total time budget across DNS, TLS, all pages and cleanup."""
    return await bounded_operation(_inspect(profile, token, discover, authorize), timeout=_TIMEOUT)
