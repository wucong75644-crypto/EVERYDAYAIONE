"""Isolated SQL receipts, synthetic vendor bytes. Never use paid endpoints."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import psycopg
import pytest

from services import desktop_output_archive as archive
from services.desktop_images import Reference
from services.desktop_recovery import DesktopRecovery
from services.desktop_video_provider import VideoReceipt
from tests import test_desktop_ledger as db, test_desktop_round4 as claims

api = claims.api

pool = db.pool
subject = db.subject
UP = (db.SQL / '412_desktop_workspace_archive.sql').read_text()
DOWN = (db.SQL / 'rollback/412_desktop_workspace_archive_rollback.sql').read_text()


def migrate(pool, sql):
    with pool.connection() as conn, conn.transaction():
        conn.execute(sql)


@pytest.fixture
def setup(pool, subject):
    migrate(pool, UP)
    assert archive.archive_available(pool)
    ledger, actor = subject
    ledger.archive_outputs = True
    images, videos, workspace = AsyncMock(), AsyncMock(), AsyncMock()
    workspace.available = Mock(return_value=True)
    workspace.archived.return_value = False
    workspace.archive.return_value = {'asset_id': str(uuid4())}
    images.retrieve.return_value = Reference(b'bytes', 'image/png')
    catalog = Mock()
    catalog.image.return_value = 'model'
    catalog.can_read_video.return_value = True
    worker = DesktopRecovery(ledger, images, videos, workspace=workspace, enabled_orgs={actor.org_id},
                             catalog=catalog)
    return SimpleNamespace(worker=worker, ledger=ledger, actor=actor, images=images,
                           videos=videos, workspace=workspace, archive=worker.archive)


def confirm(s, route='/api/v1/images/edits', refund=False):
    order = s.actor
    s.ledger.reserve(order, route, 'a'*64, 'b'*64, 'alias', 'model', 6, None)
    s.ledger.dispatch(order)
    s.ledger.accepted(order, str(uuid4()))
    if refund:
        return s.ledger.failed(order)
    return s.ledger.finish(order, 6, {'videos' if 'videos' in route else 'images': 1})


def due(s):
    with s.ledger._cursor(s.actor) as cur:
        cur.execute('UPDATE desktop_inference SET archive_due_at=now() WHERE id=%s AND archive_due_at IS NOT NULL',
                    (s.actor.request_id,))


def test_missing_optional_migration_does_not_block_billing(pool, setup):
    migrate(pool, DOWN)
    assert not archive.archive_available(pool)
    assert confirm(setup)
    assert db.balance(pool, setup.actor) == 94
    migrate(pool, UP)
    assert archive._claim(pool, [setup.actor.org_id]) is None


@pytest.mark.parametrize('route', ['/api/v1/images/generations', '/api/v1/images/edits'])
async def test_retry_after_restart_does_not_affect_receipt_or_original_claim(route, setup, pool):
    s = setup
    assert confirm(s, route)
    assert not s.ledger.finish(s.actor, 6, {'images': 1})
    before = s.ledger.status(s.actor, s.actor.request_id)
    s.workspace.available.return_value = False
    assert not await s.archive.step()
    s.images.retrieve.assert_not_called()
    s.workspace.available.return_value = True
    s.workspace.archive.side_effect = OSError('temporary')
    assert await s.archive.step()
    assert not await s.archive.step()
    assert s.ledger.image_result(s.actor, s.actor.request_id)['phase'] == 'confirmed'
    with pytest.raises(psycopg.errors.RaiseException, match='retries pending'):
        migrate(pool, DOWN)
    due(s)
    restored = DesktopRecovery(s.ledger, s.images, workspace=s.workspace, enabled_orgs={s.actor.org_id},
                               catalog=s.archive.catalog)
    s.workspace.archive.side_effect = None
    assert sum(await asyncio.gather(restored.archive.step(), s.archive.step())) == 1
    assert not await restored.archive.step()
    for call in s.workspace.archive.await_args_list:
        assert call.args[:3] == (s.actor, s.actor.request_id, 'image')
        assert not call.args[3].exists()
    assert s.workspace.archive.await_count == 2
    assert s.ledger.status(s.actor, s.actor.request_id) == before
    assert db.balance(pool, s.actor) == 94
    s.images.generate.assert_not_called()


async def test_stale_lease_and_already_saved_never_download_again(setup, pool):
    s = setup
    confirm(s)
    assert not archive._claim(pool, [str(uuid4())])
    old = archive._claim(pool, [s.actor.org_id])
    assert old and not await s.archive.step()
    due(s)
    s.workspace.archived.return_value = True
    assert await s.archive.step()
    archive._finish(pool, old, False)
    due(s)
    assert not await s.archive.step()
    s.images.retrieve.assert_not_called()
    s.workspace.archive.assert_not_called()


async def test_no_work_for_refunds(setup):
    confirm(setup, refund=True)
    assert not await setup.archive.step()


async def test_memory_and_access_rechecked_before_provider(setup, monkeypatch, pool):
    s = setup
    confirm(s)
    monkeypatch.setattr(archive, 'low_memory', lambda: True)
    assert not await s.archive.step()
    monkeypatch.setattr(archive, 'low_memory', lambda: False)
    with pool.connection() as conn:
        conn.execute("UPDATE users SET status='disabled' WHERE id=%s", (s.actor.user_id,))
    assert await s.archive.step()
    s.images.retrieve.assert_not_called()
    s.workspace.archived.assert_not_called()
    with pool.connection() as conn:
        conn.execute("UPDATE users SET status='active' WHERE id=%s", (s.actor.user_id,))
    due(s)
    assert await s.archive.step()


async def test_video_streams_from_verified_host_only(setup, monkeypatch, pool):
    s = setup
    confirm(s, '/api/v1/videos/generations')
    s.videos.result_hosts = {'test.invalid'}
    s.videos.query.return_value = VideoReceipt('success', url='https://other.invalid/video')
    fake = Mock()
    monkeypatch.setattr(archive.httpx, 'AsyncHTTPTransport', fake)
    assert await s.archive.step()
    fake.assert_not_called()
    s.videos.query.return_value = VideoReceipt('success', url='https://test.invalid/video')
    data = b'\x00\x00\x00\x20ftyp' + b'0' * (300 << 10)

    async def receive(request):
        assert request.method == 'GET' and str(request.url) == 'https://test.invalid/video'
        assert 'authorization' not in request.headers
        return httpx.Response(200, stream=httpx.ByteStream(data))

    async def save(actor, order, kind, path):
        assert kind == 'video' and path.read_bytes() == data and order == actor.request_id
        return {'asset_id': str(uuid4())}

    fake.return_value = httpx.MockTransport(receive)
    s.workspace.archive.side_effect = save
    due(s)
    assert await s.archive.step()
    assert not await s.archive.step()
    s.workspace.archive.assert_awaited_once()
    s.videos.submit.assert_not_called()
    assert db.balance(pool, s.actor) == 94


async def test_http_original_claim_does_not_wait_for_archive(api, setup, pool):
    claims.pending(api)
    assert api.ledger.finish(api.actor, 6, {'images': 1})
    s = setup
    started, release = asyncio.Event(), asyncio.Event()

    async def paused(actor, request, kind, path):
        assert path.read_bytes() == api.png
        started.set()
        await release.wait()
        return {'asset_id': str(uuid4())}

    s.archive.catalog.image.return_value = claims.MODEL
    s.archive.images = api.recovery.images
    s.workspace.archive.side_effect = paused
    task = asyncio.create_task(s.archive.step())
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        response = await asyncio.wait_for(api.http.get(api.path), timeout=3)
        claims.original_image(response, api)
        assert not task.done()
    finally:
        release.set()
        await task
    api.upstream.create_task_once.assert_not_called()
    claims.assert_one_debit(pool, api.actor)


async def test_retry_exhaustion_preserves_evidence_and_receipt(setup, pool):
    s = setup
    confirm(s)
    with s.ledger._cursor(s.actor) as cur:
        cur.execute('UPDATE desktop_inference SET archive_attempts=35 WHERE id=%s', (s.actor.request_id,))
    s.archive.catalog.image.return_value = 'changed'
    assert await s.archive.step()
    s.images.retrieve.assert_not_called()
    with s.ledger._cursor(s.actor) as cur:
        cur.execute('SELECT archive_attempts,archive_due_at,archived_at FROM desktop_inference WHERE id=%s',
                    (s.actor.request_id,))
        assert cur.fetchone() == dict(archive_attempts=36, archive_due_at=None, archived_at=None)
    assert not await s.archive.step()
    assert s.ledger.image_result(s.actor, s.actor.request_id)['phase'] == 'confirmed'
    assert db.balance(pool, s.actor) == 94
    with pytest.raises(psycopg.errors.RaiseException, match='retries pending'):
        migrate(pool, DOWN)
