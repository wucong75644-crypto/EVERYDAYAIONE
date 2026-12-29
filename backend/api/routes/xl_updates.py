"""Website-authenticated release management; distribution does not require a login."""

from functools import lru_cache
import secrets
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from api.deps import CurrentUserId, Database
from services.xl_signing import LocalSigning
from services.xl_local import RemoteStore, call
from core.config import get_settings
from services.xl_update_protocol import require
from services.xl_updates import CHUNK, ReleaseStore

router = APIRouter(tags=["xiaolan-releases"])
ADMIN = "/api/admin/xiaolan/releases"
PUBLIC = "/xiaolan/releases/"
ROOT = Path("/var/lib/everydayai/xiaolan-updates")
CONFIG = Path("/etc/xiaolan-update")
PUBLIC_KEY = CONFIG / "public.pem"
OUTBOX = Path("/var/lib/xiaolan-outbox")


@lru_cache(maxsize=2)
def configured_store(root, pem, outbox):
    key = load_pem_public_key(pem) if pem else None
    require(key is None or isinstance(key, Ed25519PublicKey), 503)
    store = ReleaseStore(root, key, outbox=outbox)
    store.signing = LocalSigning(
        CONFIG, timer_lock=Path("/var/lib/xiaolan-signer/timer.lock")
    )
    return store


def get_store():
    if CONFIG == Path("/etc/xiaolan-update"):
        require(get_settings().is_production, 503)
        return RemoteStore()
    require(
        get_settings().is_production and bound_owner() and PUBLIC_KEY.is_file(), 503
    )
    pem = PUBLIC_KEY.read_bytes() if PUBLIC_KEY.exists() else None
    store = configured_store(ROOT, pem, OUTBOX)
    store.sync()
    return store


class Form(BaseModel):
    version: str = Field("", max_length=17)
    notes: str = Field("", max_length=12000)
    sha256: str = Field("", max_length=64)
    reason: str = Field("", max_length=500)
    model_config = {"extra": "forbid"}


def bound_owner():
    if CONFIG == Path("/etc/xiaolan-update"):
        if get_settings().is_production:
            try:
                return call("owner")
            except HTTPException:
                return ""
        return ""
    try:
        return (CONFIG / "owner").read_text().strip()
    except OSError:
        return ""


@router.get(ADMIN + "/access")
def access(user: CurrentUserId, db: Database, owner=Depends(bound_owner)):
    if not owner or str(user) != owner:
        return {"allowed": False}
    row = (
        db.table("users").select("role, status").eq("id", user).maybe_single().execute()
    )
    return {
        "allowed": bool(
            row
            and row.data
            and row.data["role"] == "super_admin"
            and row.data["status"] == "active"
        )
    }


def admin(user: CurrentUserId, permission=Depends(access)):
    require(permission["allowed"], 403)
    return str(user)


@router.get(ADMIN)
def history(actor=Depends(admin), store=Depends(get_store)):
    return store.history(actor) if isinstance(store, RemoteStore) else store.history()


@router.post(ADMIN)
def create(data: Form, actor=Depends(admin), store=Depends(get_store)):
    store.create(actor, data.version, data.notes)
    return {"ok": True}


async def bounded(request, limit):
    data = bytearray()
    async for part in request.stream():
        require(len(data) + len(part) <= limit, 413)
        data.extend(part)
    return data


@router.put(ADMIN + "/{version}/upload")
async def upload(
    version: str, request: Request, actor=Depends(admin), store=Depends(get_store)
):
    headers = request.headers
    try:
        args = (
            headers["x-filename"],
            headers["x-sha256"],
            int(headers["x-offset"]),
            int(headers["x-total-bytes"]),
        )
    except (ValueError, KeyError):
        raise HTTPException(400, "missing_upload_metadata") from None
    return await run_in_threadpool(
        store.upload, actor, version, *args, await bounded(request, CHUNK)
    )


@router.post(ADMIN + "/{version}/{action}")
def change(
    version: str,
    action: str,
    data: Form,
    actor=Depends(admin),
    store=Depends(get_store),
):
    store.change(actor, version, action, data)
    return {"ok": True}


def headers():
    return {"Cache-Control": "no-store", "X-Request-Id": secrets.token_hex(16)}


@router.get(PUBLIC + "stable.json")
def manifest(store=Depends(get_store)):
    if isinstance(store, RemoteStore):
        body = store.manifest()
    else:
        with store.transaction(False) as db:
            body, _, _ = store.current(db)
    return Response(
        body, media_type="application/json; charset=utf-8", headers=headers()
    )


@router.get(PUBLIC + "{name}")
def download(name: str, store=Depends(get_store)):
    f, size = store.download(name)
    try:
        return StreamingResponse(
            iter(lambda: f.read(1024 * 1024), b""),
            background=BackgroundTask(f.close),
            media_type="application/octet-stream",
            headers=headers()
            | {
                "Content-Length": str(size),
                "Content-Disposition": f'attachment; filename="{name}"',
            },
        )
    except BaseException:
        f.close()
        raise
