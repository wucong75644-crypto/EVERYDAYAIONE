"""Restricted image subscriptions on the website's one-time ticket and WS bus."""
import asyncio
import json
from contextlib import suppress
from uuid import UUID, uuid4

from fastapi import Request, WebSocketDisconnect
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from services.desktop_inference import InferenceError, Principal, _header, authorize
from services.desktop_sessions import AccessExpired, Denied, DesktopSessions, _digest
from services.ws_ticket import WS_TICKET_TTL_SECONDS, consume_desktop_ticket, issue_desktop_ticket

SYNC_SECONDS = 15
_FIELDS = ('request_id', 'phase', 'actual', 'result_ready', 'sequence', 'updated_at')


class DesktopTicket(BaseModel):
    ticket: str
    expires_in: int


def bind_desktop_ws(app, receipts, config):
    app.state.desktop_ws = config if config.image_queue is not None else None

    @receipts.post('/api/desktop/ws-ticket', response_model=DesktopTicket)
    async def issue(request: Request):
        actor = await authorize(request)
        if app.state.desktop_ws is None:
            raise InferenceError(400, 'unsupported_capability', '暂不支持图片通知')
        token = _header(request, 'authorization').partition(' ')[2]
        sid = DesktopSessions._session_key(token, 'xa').rsplit(':', 1)[1]
        ticket = await issue_desktop_ticket(actor.user_id, actor.org_id, sid, _digest(token))
        return DesktopTicket(ticket=ticket, expires_in=WS_TICKET_TTL_SECONDS)


def _subscription(raw):
    if len(raw) > 4096:
        raise ValueError
    message = json.loads(raw)
    if message == {'type': 'ping'}:
        return None
    if not isinstance(message, dict) or set(message) != {'type', 'request_ids'}:
        raise ValueError
    ids = message['request_ids']
    if (message['type'] != 'desktop.image.subscribe' or not isinstance(ids, list)
            or not 1 <= len(ids) <= 50 or not all(isinstance(i, str) for i in ids)):
        raise ValueError
    normalized = [str(UUID(i)) for i in ids]
    if len(set(normalized)) != len(ids):
        raise ValueError
    return normalized


async def _send(ws, frame):
    async with asyncio.timeout(5):
        await ws.send_json(frame)


async def _pump(ws, config, actor, verify, signal, subscribed):
    """One reader, one writer. Notifications only wake a scoped, batched SQL read."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SYNC_SECONDS
    window, count = loop.time(), 0
    seen = {}
    reader = asyncio.create_task(ws.receive_text())
    wake = asyncio.create_task(signal.wait())
    try:
        while True:
            done, _ = await asyncio.wait((reader, wake), timeout=max(0, deadline - loop.time()),
                                         return_when=asyncio.FIRST_COMPLETED)
            changed = False
            if reader in done:
                if loop.time() - window >= 60:
                    window, count = loop.time(), 0
                count += 1
                if count > 60:
                    raise ValueError
                ids = _subscription(reader.result())
                reader = asyncio.create_task(ws.receive_text())
                if ids is None:
                    await _send(ws, {'type': 'pong'})
                else:
                    subscribed.clear()
                    subscribed.update(ids)
                    seen.clear()
                    changed = True
            if wake in done:
                signal.clear()
                wake = asyncio.create_task(signal.wait())
            elif not changed and loop.time() < deadline:
                continue
            await verify()
            deadline = loop.time() + SYNC_SECONDS
            if not subscribed:
                continue
            rows = await run_in_threadpool(config.ledger.image_statuses, actor, list(subscribed))
            # Never disclose whether an omitted order exists in another account.
            subscribed.intersection_update(str(row['request_id']) for row in rows)
            if changed:
                await _send(ws, {'type': 'desktop.image.subscribed',
                                 'request_ids': [i for i in ids if i in subscribed]})
            for row in rows:
                rid = str(row['request_id'])
                if rid not in subscribed or seen.get(rid, -1) >= row['sequence']:
                    continue
                event = {key: row[key] for key in _FIELDS}
                event.update(type='desktop.image.updated', request_id=rid)
                await _send(ws, event)
                seen[rid] = row['sequence']
                # Terminal snapshots need no further SQL polls on an idle socket.
                if row['result_ready'] or row['phase'] in ('released', 'refunded'):
                    subscribed.discard(rid)
    finally:
        reader.cancel()
        wake.cancel()
        await asyncio.gather(reader, wake, return_exceptions=True)


async def serve_desktop(ws, ticket, manager):
    """Never register a desktop socket for website broadcasts or command routing."""
    try:
        config = getattr(ws.app.state, 'desktop_ws', None)
        claim = await consume_desktop_ticket(ticket)
        if not config or not claim or list(ws.query_params.multi_items()) != [('ticket', ticket)]:
            raise Denied
        actor = Principal(claim['org_id'], claim['user_id'], str(uuid4()))

        async def verify():
            user = await run_in_threadpool(config.sessions.websocket_user, claim['session_id'],
                                           claim['access_hash'], actor.org_id)
            if str(user) != actor.user_id:
                raise Denied

        await verify()
        key = actor.org_id, actor.user_id
        devices = manager.desktop_signals.setdefault(key, {})
        if len(devices) >= 8:
            await ws.close(code=1013)
            return
        signal = asyncio.Event()
        devices[signal] = set()
        try:
            await ws.accept()
            await _pump(ws, config, actor, verify, signal, devices[signal])
        finally:
            devices.pop(signal, None)
            if not devices:
                manager.desktop_signals.pop(key, None)
    except WebSocketDisconnect:
        return
    except AccessExpired:
        code = 4002
    except (Denied, InferenceError):
        code = 4001
    except (ValueError, KeyError, RecursionError):
        code = 1008
    except Exception:
        code = 1013
    else:
        return
    with suppress(RuntimeError, WebSocketDisconnect, OSError):
        await ws.close(code=code)
