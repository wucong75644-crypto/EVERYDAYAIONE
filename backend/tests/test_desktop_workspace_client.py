"""XL-01 client requests over ASGI with isolated SQL, Redis and fake providers."""
import base64
import hashlib
import io
import random
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from PIL import Image

from services.adapters.types import ToolCallDelta
from tests import test_desktop_multimodal as mm

from tests.test_desktop_integrated import (  # noqa: F401
    api, playback_redis_socket, pool, q, queue_api, subject, tables,
)

BASE = '/api/desktop/workspace/'
CHUNK = 524288


def product():
    output = io.BytesIO()
    Image.frombytes('RGB', (512, 512), random.Random(1).randbytes(512 * 512 * 3)).save(output, 'PNG')
    return output.getvalue()


async def prepare(api):
    client = api.http
    assert 'Idempotency-Key' not in client.headers
    raw = product()
    name, folder = '商品主图.png', '商品素材/主图'
    root = Path(api.workspace._executor(api.actor).workspace_root)
    (root / folder).mkdir(parents=True)
    facts = {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}
    manual = dict(facts, name=name, target_dir=folder)
    assert (await client.post(BASE + 'resolve', json=manual)).json() == {'asset': None}
    upload = await client.post(BASE + 'upload', data=dict(sha256=facts['sha256'], target_dir=folder),
                               files={'file': (name, raw, 'image/png')})
    assert upload.status_code == 200 and upload.headers['X-Request-Id']
    asset = upload.json()['asset']
    aid = asset['asset_id']
    assert re.fullmatch('[a-zA-Z0-9_-]{1,128}', aid)
    assert asset == dict(facts, asset_id=aid, name=name, mime='image/png', source='upload')
    assert (root / folder / name).read_bytes() == raw
    for query in (facts, manual):
        assert (await client.post(BASE + 'resolve', json=query)).json() == {'asset': asset}
    return asset, raw


async def test_workspace_download_to_order(api, pool):
    client = api.http
    asset, raw = await prepare(api)
    aid = asset['asset_id']
    for route, params in [('list', {'path': '商品素材/主图'}), ('search', {'path': '商品素材', 'q': '主图.png'})]:
        page = await client.get(BASE + route, params=dict(params, limit=24))
        assert page.status_code == 200 and len(page.content) < 1100000
        obj = page.json()
        assert obj['path'] == params['path'] and obj['next_cursor'] is None
        item, = obj['items']
        assert not item['is_dir'] and item['mime_type'] == 'image/png'
        assert all(item[k] == asset[k] for k in ('asset_id', 'name', 'size', 'sha256'))
        if route == 'search':
            assert item['workspace_path'] == '商品素材/主图/商品主图.png'
    path = BASE + 'assets/' + aid
    preview = await client.get(path + '/thumbnail')
    assert preview.content.startswith(b'\xff\xd8') and len(preview.content) <= 24576
    assert CHUNK < len(raw) < 2 * CHUNK
    digest = hashlib.sha256()
    for offset in (0, CHUNK):
        page = await client.get(path + '/content', params={'offset': offset, 'limit': CHUNK})
        assert page.status_code == 200 and page.headers['X-Request-Id']
        part = page.json()
        assert part['asset_id'] == aid and part['offset'] == offset
        decoded = base64.b64decode(part['data'], validate=True)
        assert decoded == raw[offset:offset + CHUNK]
        digest.update(decoded)
    assert digest.hexdigest() == asset['sha256']
    assert q.db.balance(pool, api.actor) == 300
    headers = {'Prefer': 'respond-async', 'Idempotency-Key': 'client-order'}
    body = dict(q.FORM, n=1, response_format='b64_json', image_asset_ids=[aid, api.refs[1]])
    rid = q.accepted(await client.post(q.EDIT, headers=headers, json=body))
    assert q.accepted(await client.post(q.EDIT, headers=headers, json=body)) == rid
    await api.queue.tick()
    urls = api.upstream.create_task_once.await_args.args[0].input['input_urls']
    assert [api.staged[urlsplit(url).path[1:]] for url in urls] == [raw, q.JPEG]
    task, = api.orders
    api.orders[task] = 'success'
    await api.recovery.notification(task)
    await api.queue.tick()
    await q.check(api, rid, 'confirmed', 6)
    assert await api.recovery.archive.step()
    saved = await client.get(BASE + 'list', params={'path': '下载', 'limit': 24})
    result, = saved.json()['items']
    assert result['source'] == 'generated' and result['sha256'] == hashlib.sha256(q.PNG).hexdigest()
    assert q.db.balance(pool, api.actor) == 294


async def test_chunk_boundaries_and_revocation(api, pool):
    asset, raw = await prepare(api)
    aid = asset['asset_id']
    endpoint = BASE + 'assets/' + aid + '/content'
    for params in ({'offset': len(raw) + 1}, {'limit': CHUNK + 1}, {'offset': -1}):
        error = await api.http.get(endpoint, params=params)
        assert error.status_code == 400 and error.headers['X-Request-Id']
        assert error.json()['error']['code'] == 'invalid_request'
    assert (await api.http.get(endpoint, params={'offset': 0})).status_code == 200
    with pool.connection() as conn:
        conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (aid,))
    assert (await api.http.get(endpoint, params={'offset': CHUNK})).status_code == 404
    body = dict(q.FORM, n=1, response_format='b64_json', image_asset_ids=[api.refs[1], aid])
    err = await api.http.post(q.EDIT, headers={**q.PREFER, 'Idempotency-Key': 'deleted'}, json=body)
    assert err.status_code == 404 and err.headers['X-Request-Id']
    assert not api.orders and q.db.balance(pool, api.actor) == 300


clip = mm.clip


@pytest.mark.parametrize('model', [mm.FAST, mm.MAX])
async def test_mixed_history_and_tool_continuation(api, pool, clip, model):
    # Provide enough isolated balance for Max's full-window authorization.
    if model == mm.MAX:
        with pool.connection() as conn:
            conn.execute('UPDATE users SET credits=650 WHERE id=%s', (api.actor.user_id,))
    api.catalog._chats[model.alias] = replace(model, vision=True, video_input=True)
    mp4 = base64.b64decode(clip['video_url']['url'].split(',')[1])
    data = {'sha256': hashlib.sha256(mp4).hexdigest()}
    video = await api.http.post(BASE + 'upload', data=data, files={'file': ('产品.mp4', mp4, 'video/mp4')})
    assert video.status_code == 200
    vid = video.json()['asset']['asset_id']
    seen = []

    async def stream(**kwargs):
        seen.append(kwargs['messages'])
        if len(seen) == 1:
            yield q.StreamChunk(tool_calls=[ToolCallDelta(0, 'id1', 'local_status', '{}')])
            yield q.StreamChunk(finish_reason='tool_calls', prompt_tokens=50, completion_tokens=2)
        else:
            yield q.StreamChunk(content='ok')
            yield q.StreamChunk(finish_reason='stop', prompt_tokens=50, completion_tokens=2)

    api.chat.open_chat.return_value = SimpleNamespace(
        model_id=model.model_id, stream_chat=stream, close=AsyncMock())
    images = [dict(type='image_url', image_url={'asset_id': ref}) for ref in api.refs[:2]]
    body = mm.question(*images, dict(type='video_url', video_url={'asset_id': vid}),
                       model=model, tools=mm.chat.TOOLS)
    first = await api.http.post(mm.PATH, json=body, headers={'Idempotency-Key': 'tool-start'})
    assert first.status_code == 200, first.text
    assistant = first.json()['choices'][0]['message']
    assert assistant['tool_calls'][0]['id'] == 'id1'
    body['messages'].extend([assistant, dict(role='tool', tool_call_id='id1', content='完成')])
    body.update(stream=True, stream_options={'include_usage': True})
    final = await api.http.post(mm.PATH, json=body, headers={'Idempotency-Key': 'tool-final'})
    assert final.status_code == 200 and final.text.endswith('data: [DONE]\n\n')
    assert 'ok' in final.text and 'desktop-input/' not in first.text + final.text
    assert len(seen) == 2 and seen[1][-1]['content'] == '完成'
    for messages in seen:
        parts = messages[0]['content'][:3]
        urls = [part[part['type']]['url'] for part in parts]
        assert [api.staged[urlsplit(url).path[1:]] for url in urls] == [q.PNG, q.JPEG, mp4]
    assert api.bucket.put_object_from_file.call_count == 3
    assert api.bucket.sign_url.call_count == 6
