"""Managed MCP installations. Management never grants model execution privileges."""

import json
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from api.deps import CurrentUserId, ScopedDB
from services.tools.mcp_management import Inspection, Management, ManagementError, validate_change

router = APIRouter(prefix="/{org_id}/mcp-connectors")


def _distinct(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _respond(response, db, org_id, user_id, method, *args):
    try:
        manager = Management(db, str(org_id), user_id)
        data = method(manager, *args)
    except ManagementError as error:
        raise HTTPException(error.status, error.message) from None
    except Exception:
        raise HTTPException(503, "连接器管理暂不可用") from None
    response.headers["Cache-Control"] = "no-store"
    return {"success": True, "data": data}


@router.get("/installations")
def installations(org_id: UUID, user_id: CurrentUserId, db: ScopedDB, response: Response):
    return _respond(response, db, org_id, user_id, Management.installations)


@router.get("/receipts/{request_id}")
def receipt(org_id: UUID, request_id: UUID, user_id: CurrentUserId, db: ScopedDB, response: Response):
    return _respond(response, db, org_id, user_id, Management.receipt, str(request_id))


@router.post("/changes")
async def change(org_id: UUID, user_id: CurrentUserId, db: ScopedDB, request: Request, response: Response):
    # Global validation errors log and echo invalid input. Keep secrets out of that path.
    try:
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise ValueError
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 65536:
                raise ValueError
            raw.extend(chunk)
        command = validate_change(json.loads(raw.decode(), object_pairs_hook=_distinct))
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(422, "连接器请求参数无效") from None
    if isinstance(command, Inspection):
        async def disconnected():
            while (await request.receive())["type"] != "http.disconnect":
                pass

        try:
            data = await Management(db, str(org_id), user_id).inspect(command, disconnected)
        except ManagementError as error:
            raise HTTPException(error.status, error.message) from None
        except Exception:
            raise HTTPException(503, "连接器管理暂不可用") from None
        response.headers["Cache-Control"] = "no-store"
        return {"success": True, "data": data}
    return await run_in_threadpool(_respond, response, db, org_id, user_id, Management.change, command)
