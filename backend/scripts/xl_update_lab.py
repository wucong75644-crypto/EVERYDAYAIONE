"""Run from backend with python -m scripts.xl_update_lab. Local test data only."""

import asyncio
import hashlib
import os
import secrets
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from scripts.xl_update_store import Lab
from services.xl_update_protocol import LIMIT, require, version_code, verified_file

PUBLIC = "/xiaolan/releases/"
ADMIN = "/admin/releases"
ROOT = Path.home() / ".local/share/xiaolan-update-lab"


class Form(BaseModel):
    version: str = ""
    notes: str = Field("", max_length=12000)
    sha256: str = ""
    reason: str = Field("", max_length=500)


def create_app(root, clock=lambda: time.time_ns() // 1000000):
    lab = Lab(Path(root), clock)

    def refresh():
        with lab.transaction() as db:
            lab.current(db)

    async def renew():
        while True:
            try:
                await run_in_threadpool(refresh)
            except Exception:
                import logging

                logging.error("XL lab signed directory unavailable")
            await asyncio.sleep(300)

    @asynccontextmanager
    async def lifespan(app):
        job = asyncio.create_task(renew())
        try:
            yield
        finally:
            job.cancel()
            with suppress(asyncio.CancelledError):
                await job

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])

    @app.middleware("http")
    async def headers(request, call_next):
        rid = secrets.token_hex(16)
        try:
            response = await call_next(request)
        except Exception:
            response = Response(status_code=503)
        if response.status_code >= 400:
            code = (
                "release_unavailable"
                if response.status_code >= 500
                else "release_rejected"
            )
            response = JSONResponse(
                dict(error=dict(code=code, message="Request failed"), request_id=rid),
                status_code=response.status_code,
            )
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Request-Id": rid,
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            }
        )
        return response

    def identity(req, allowed):
        value = req.headers.get("authorization", "").encode()
        for role in allowed:
            if secrets.compare_digest(lab.auth[role], value):
                return role
        raise HTTPException(403)

    @app.get("/admin")
    def panel():
        return HTMLResponse(Path(__file__).with_name("xl_update_lab.html").read_text())

    @app.get(ADMIN)
    def history(request: Request):
        role = identity(request, lab.auth)
        with lab.transaction() as db:
            return dict(
                role=role,
                versions=[
                    dict(r)
                    for r in db.execute("SELECT * FROM versions ORDER BY rowid DESC")
                ],
                audit=[
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM audit ORDER BY rowid DESC LIMIT 100"
                    )
                ],
            )

    @app.post(ADMIN)
    def create(request: Request, data: Form):
        role = identity(request, ["editor"])
        version_code(data.version)
        require(data.notes.strip(), 400)
        with lab.transaction() as db:
            require(
                db.execute(
                    "INSERT OR IGNORE INTO versions(version,notes,status) VALUES(?,?,'draft')",
                    (data.version, data.notes),
                ).rowcount
            )
            lab.audit(db, role, "create", data.version, data.notes)
        return {"ok": True}

    @app.put(ADMIN + "/{version}/upload")
    async def upload(request: Request, version: str):
        role = identity(request, ["editor"])
        version_code(version)
        name = f"EverydayAi-{version}-win32-x64.exe"
        require(request.headers.get("X-Filename") == name, 400)
        require(int(request.headers.get("content-length", "0")) <= LIMIT, 413)
        size, sha = 0, hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=lab.files) as temp:
            async for chunk in request.stream():
                size += len(chunk)
                require(size <= LIMIT, 413)
                sha.update(chunk)
                temp.write(chunk)
            digest = sha.hexdigest()
            require(size and request.headers.get("X-Sha256") == digest, 400)
            temp.flush()

            def register():
                with lab.transaction() as db:
                    require(
                        db.execute(
                            """UPDATE versions SET status='uploaded',name=?,sha256=?,bytes=?
                        WHERE version=? AND status='draft'""",
                            (name, digest, size, version),
                        ).rowcount
                    )
                    # Only a locked draft can have an orphan from an interrupted registration.
                    (lab.files / name).unlink(missing_ok=True)
                    os.link(temp.name, lab.files / name)
                    lab.audit(db, role, "upload", version, digest)

            await run_in_threadpool(register)
        return dict(name=name, bytes=size, sha256=digest)

    @app.post(ADMIN + "/{version}/{action}")
    def transition(request: Request, version: str, action: str, data: Form):
        roles = dict(
            edit="editor",
            submit="editor",
            approve="reviewer",
            publish="owner",
            withdraw="owner",
        )
        require(action in roles, 404)
        role = identity(request, [roles[action]])
        if action == "edit":
            require(data.notes.strip(), 400)
        lab.change(version, action, role, data)
        return {"ok": True}

    @app.get(PUBLIC + "stable.json")
    def manifest():
        with lab.transaction() as db:
            body, _ = lab.current(db)
        return Response(body, media_type="application/json; charset=utf-8")

    @app.get(PUBLIC + "{name}")
    def download(name: str):
        with lab.transaction() as db:
            _, row = lab.current(db)
            require(row and row["name"] == name, 404)
            f = verified_file(lab.files / name, row)
        return StreamingResponse(
            iter(lambda: f.read(1024 * 1024), b""),
            background=BackgroundTask(f.close),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(row["bytes"]),
                "Content-Disposition": f'attachment; filename="{name}"',
            },
        )

    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(ROOT), host="127.0.0.1", port=18798, access_log=False)
