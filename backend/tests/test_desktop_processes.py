"""Process boundaries around an accepted image order. No inherited PG pool or network."""

import asyncio
import getpass
from multiprocessing import get_context
from unittest.mock import AsyncMock
from uuid import uuid4

from psycopg.conninfo import make_conninfo
from psycopg_pool import ConnectionPool

from services.desktop_inference import InferenceError, Principal
from services.desktop_ledger import DesktopLedger
from services.desktop_recovery import DesktopRecovery
from tests import test_desktop_ledger as pg

pool = pg.pool
subject = pg.subject


def _process(socket, actor, provider, barrier, writer):
    dsn = make_conninfo(
        host=socket,
        dbname="postgres",
        user=getpass.getuser(),
        options="-c role=everydayai",
    )
    with ConnectionPool(
        dsn, min_size=1, max_size=2, kwargs={"autocommit": True}
    ) as connections:
        ledger = DesktopLedger(connections, price_version="test")
        if barrier is not None:
            barrier.wait(timeout=20)
            try:
                ledger.reserve(
                    actor,
                    "/api/v1/images/edits",
                    "a" * 64,
                    "b" * 64,
                    "alias",
                    "image",
                    6,
                    None,
                )
            except InferenceError as exc:
                assert exc.status == 409
                writer.send((exc.code, exc.request_id))
                return
            ledger.dispatch(actor)
            ledger.accepted(actor, provider)
            writer.send(("submitted", actor.request_id))
            return

        # Fresh interpreter has only the provider ID from the callback.
        async def reconcile(op, original, model, maximum):
            assert (original, model, maximum) == (provider, "image", 6)
            await op.finish(maximum, {"images": 1})
            return True

        images = AsyncMock()
        images.reconcile.side_effect = reconcile
        worker = DesktopRecovery(ledger, images)
        writer.send(asyncio.run(worker.notification(provider)))


def test_process_idempotency_and_restart(chat_image_postgres_socket, pool, subject):
    _, actor = subject
    ctx = get_context("spawn")
    provider = str(uuid4())

    def run(actors, barrier=None):
        workers = []
        try:
            for person in actors:
                reader, writer = ctx.Pipe(duplex=False)
                process = ctx.Process(
                    target=_process,
                    args=(
                        chat_image_postgres_socket,
                        person,
                        provider,
                        barrier,
                        writer,
                    ),
                )
                process.start()
                writer.close()
                workers.append((process, reader))
            for process, _ in workers:
                process.join(timeout=30)
                assert process.exitcode == 0
            return [reader.recv() for _, reader in workers]
        finally:
            for process, reader in workers:
                if process.is_alive():
                    process.terminate()
                    process.join()
                reader.close()
                process.close()

    second = Principal(actor.org_id, actor.user_id, str(uuid4()))
    outcomes = run([actor, second], ctx.Barrier(2))
    assert sorted(result for result, _ in outcomes) == [
        "request_in_progress",
        "submitted",
    ]
    first_id = outcomes[0][1]
    assert outcomes[1][1] == first_id
    assert pg.balance(pool, actor) == 94
    assert run([None]) == [True]
    assert run([None]) == [False]
    assert pg.balance(pool, actor) == 94
    with pool.connection() as conn:
        assert conn.execute(
            "SELECT change_amount,balance_after FROM credits_history WHERE related_id=%s",
            (first_id,),
        ).fetchall() == [(-6, 94)]


def test_website_multipart_upload_with_workspace_disabled(monkeypatch):
    """原网站的 OSS 兼容分支仍接受 file 并返回网站资源链接。"""
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from PIL import Image

    from api.deps import get_org_context, get_scoped_db
    from api.routes import image

    ctx = SimpleNamespace(user_id=str(uuid4()), org_id=str(uuid4()))
    app = FastAPI()
    app.include_router(image.router, prefix="/api")
    app.dependency_overrides[get_org_context] = lambda: ctx
    app.dependency_overrides[get_scoped_db] = lambda: object()
    monkeypatch.setattr(
        "core.config.get_settings",
        lambda: SimpleNamespace(file_workspace_enabled=False),
    )
    upload = AsyncMock(return_value="https://example.invalid/preview.png")
    monkeypatch.setattr(
        image, "StorageService", lambda db: SimpleNamespace(upload_image=upload)
    )
    monkeypatch.setattr(image, "register_web_upload_best_effort", Mock())
    file = BytesIO()
    Image.new("RGB", (2, 2)).save(file, format="PNG")
    with TestClient(app) as client:
        result = client.post(
            "/api/images/upload",
            files={"file": ("pic.png", file.getvalue(), "image/png")},
        )
    assert result.status_code == 200
    assert result.json()["url"] == upload.return_value
    upload.assert_awaited_once_with(
        user_id=ctx.user_id,
        org_id=ctx.org_id,
        file_data=file.getvalue(),
        filename="pic.png",
        content_type="image/png",
    )
