"""Callbacks are untrusted wake-up hints, never trusted video results or download URLs."""
import re
from uuid import UUID

from fastapi import APIRouter, Request, HTTPException

router = APIRouter()


@router.post('/kie-mcp-callback/{local_id}', status_code=202)
async def receive_callback(local_id: UUID, request: Request):
    from services.kie_mcp_task_flow import store
    # Bound body before parsing to avoid unbounded callback memory usage.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            raise HTTPException(413, 'Callback too large')
        body.extend(chunk)
    import json
    try:
        payload = json.loads(body)
        data = payload.get('data') if isinstance(payload, dict) else None
        task_id = data.get('taskId') if isinstance(data, dict) else None
    except ValueError:
        task_id = None
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', task_id):
        raise HTTPException(400, 'Invalid callback')
    # Known IDs must match; unknown IDs require authoritative provider callback URL/input verification.
    await store.wake(local_id, task_id)
    return {'accepted': True}


@router.post('/kie-mcp-watch/{local_id}')
async def watch_task(local_id: UUID, request: Request):
    """Credentialless CORS + body capability scoped to one read-only task, never the account key."""
    from starlette.responses import StreamingResponse
    from services.kie_mcp_events import verify_watch, task_updates
    from services.kie_mcp_task_flow import store
    import json
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256:
            raise HTTPException(413, 'Watch capability too large')
        body.extend(chunk)
    try:
        token = body.decode('ascii')
    except UnicodeDecodeError:
        token = ''
    if not verify_watch(local_id, token):
        raise HTTPException(401, 'Invalid or expired watch capability')
    if not await store.get(str(local_id)):
        raise HTTPException(404, 'Task not found')
    async def events():
        from contextlib import aclosing
        async with aclosing(task_updates(str(local_id), store)) as updates:
            async for data in updates:
                if await request.is_disconnected():
                    return
                yield ': keepalive\n\n' if data is None else 'event: status\ndata: '+json.dumps(data, ensure_ascii=False)+'\n\n'
    return StreamingResponse(events(), media_type='text/event-stream', headers={
        'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no',
        # POST text/plain avoids preflight. No cookies and no account credential accepted.
        'Access-Control-Allow-Origin': '*', 'Vary': 'Origin',
    })
