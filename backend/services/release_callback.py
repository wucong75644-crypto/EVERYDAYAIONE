"""Paused KIE intake, never a completion or payment source.

Only notify about already-bound, independently pollable originals. The normal
background scanner remains responsible for querying the provider and invoking
TaskCompletionService. Do not acknowledge unknown submissions or bind IDs here.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from starlette.requests import Request
from starlette.responses import JSONResponse


def _store(folder, external):
    if not folder.is_absolute() or folder.resolve() != folder:
        return False
    meta = folder.stat()
    if meta.st_uid != os.geteuid() or stat.S_IMODE(meta.st_mode) != 0o700:
        return False
    from core.database import get_db
    from services.background_task_worker import pollable
    from services.task_completion_service import TaskCompletionService
    task = TaskCompletionService(get_db()).get_task(external)
    if (not task or task.get("external_task_id") != external or not task.get("model_id")
            or task.get("type") not in ("image", "video")
            or task.get("status") not in ("pending", "running") or not pollable(task)):
        return False
    # An opaque lookup receipt only. Never store callback tokens, URLs, OCR,
    # user content, payment metadata or provider responses in the spool.
    key = hashlib.sha256(("kie\0" + external).encode()).hexdigest()
    target = folder / key
    record = json.dumps({"provider": "kie", "lookup": key}).encode()
    with tempfile.NamedTemporaryFile(dir=folder) as temp:
        temp.write(record)
        temp.flush()
        os.fsync(temp.fileno())
        try:
            os.link(temp.name, target)
        except FileExistsError:
            if target.is_symlink() or not target.is_file() or target.read_bytes() != record:
                return False
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return True


async def defer_kie(scope, receive):
    from api.routes.webhook import _is_authorized_callback, KieImageAdapter
    request = Request(scope, receive)
    pending = JSONResponse({"status": "reconciliation pending"}, status_code=503)
    try:
        if len(request.query_params.getlist("token")) != 1 or not _is_authorized_callback(request):
            return JSONResponse({"status": "unauthorized"}, status_code=401)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024 * 1024:
                return JSONResponse({"status": "too large"}, status_code=413)
            body.extend(chunk)
        external = KieImageAdapter.extract_task_id(json.loads(body))
        if not isinstance(external, str) or not 0 < len(external) <= 256:
            return pending
        folder = Path(os.environ["EVERYDAYAI_RELEASE_CALLBACKS"])
        if await asyncio.to_thread(_store, folder, external):
            return JSONResponse({"status": "deferred"}, status_code=202)
    except Exception:
        # Any unavailable or ambiguous binding must invite provider retry.
        return pending
    return pending
