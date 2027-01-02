"""Dynamic media budgets over HTTP with isolated PostgreSQL, Redis and fake providers."""
import base64
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from services.adapters.types import ToolCallDelta
from tests import test_desktop_multimodal as mm
from tests.test_desktop_integrated import (  # noqa: F401
    api, playback_redis_socket, pool, q, queue_api, subject, tables,
)

clip = mm.clip


def ref(aid, field='image_url'):
    return {'type': field, field: {'asset_id': aid}}


def history(api, model, n, inline=False):
    body = mm.question(model=model)
    image = mm.image()
    body['messages'] = []
    for i in range(n):
        part = image if inline else ref(api.refs[i % 2])
        body['messages'].append(dict(role='user', content=[part, dict(type='text', text=str(i))]))
        if i + 1 < n:
            body['messages'].append(dict(role='assistant', content='ok'))
    return body


async def post(api, body):
    return await api.http.post(mm.PATH, json=body, headers={'Idempotency-Key': str(uuid4())})


def capture(api, model, tool=False):
    seen = []

    async def stream(**kwargs):
        seen.append(kwargs['messages'])
        if tool and len(seen) == 1:
            yield q.StreamChunk(tool_calls=[ToolCallDelta(0, 'id1', 'local_status', '{}')])
            yield q.StreamChunk(finish_reason='tool_calls', prompt_tokens=50, completion_tokens=2)
        else:
            yield q.StreamChunk(content='ok')
            yield q.StreamChunk(finish_reason='stop', prompt_tokens=50, completion_tokens=2)

    api.chat.open_chat.return_value = SimpleNamespace(
        model_id=model.model_id, stream_chat=stream, close=AsyncMock())
    return seen


@pytest.mark.parametrize('model', [mm.FAST, mm.MAX])
@pytest.mark.parametrize('inline', [False, True])
async def test_history_intact(api, pool, model, inline):
    # Provide enough isolated balance for Max's full-window authorization.
    if model == mm.MAX:
        with pool.connection() as conn:
            conn.execute('UPDATE users SET credits=650 WHERE id=%s', (api.actor.user_id,))
    api.catalog._chats[model.alias] = replace(model, vision=True)
    seen = capture(api, model)
    for n in (8, 9, 16, 30, 64, 100):
        body = history(api, model, n, inline)
        with patch.object(api.workspace, 'resolve', wraps=api.workspace.resolve) as reads:
            response = await post(api, body)
            assert response.status_code == 200, response.text
            assert reads.await_count == (0 if inline else 2)
        assert len(seen[-1]) == 2 * n - 1
        if inline:
            assert seen[-1] == body['messages']
        else:
            parts = [m['content'] for m in seen[-1][::2]]
            assert [p[1]['text'] for p in parts] == list(map(str, range(n)))
            assert [api.staged[urlsplit(p[0]['image_url']['url']).path[1:]] for p in parts] == [
                (q.PNG, q.JPEG)[i % 2] for i in range(n)]
    assert api.bucket.sign_url.call_count == (0 if inline else 12)


async def test_over_limit_no_side_effects(api, pool):
    model = replace(mm.FAST, vision=True, video_input=True, max_workspace_images=16,
                    max_workspace_videos=3, max_inline_images=12, max_inline_videos=2)
    api.catalog._chats[model.alias] = model
    items = (await api.http.get('/api/v1/models')).json()['data']
    caps = next(item['capabilities'] for item in items if item['id'] == model.alias)
    for field in ('max_workspace_images', 'max_workspace_videos', 'max_inline_images', 'max_inline_videos'):
        assert caps[field] == getattr(model, field)
    image = ref(api.refs[0])
    video = ref(api.refs[1], 'video_url')
    inline = mm.image()
    with patch.object(api.ledger, 'reserve', wraps=api.ledger.reserve) as reserve:
        for parts, label, count, limit in [
            ([image] * 17, '图片', 17, 16),
            ([inline] * 13, '图片', 13, 12),
            ([image] * 16 + [inline], '图片', 17, 16),
            ([video] * 4, '视频', 4, 3),
            ([mm.attachment('video/mp4', b'')] * 3, '视频', 3, 2),
        ]:
            response = await post(api, mm.question(*parts))
            mm.assert_error(response, 400, 'invalid_media')
            message = response.json()['error']['message']
            assert all(str(value) in message for value in (label, count, limit))
        reserve.assert_not_called()
    api.bucket.sign_url.assert_not_called()
    api.chat.open_chat.assert_not_called()
    assert q.db.balance(pool, api.actor) == 300


async def test_mixed_tools_recheck_and_switch(api, clip, pool):
    model = replace(mm.FAST, vision=True, video_input=True, max_workspace_images=16,
                    max_inline_images=12, max_workspace_videos=3, max_inline_videos=2)
    api.catalog._chats[model.alias] = model
    mp4 = base64.b64decode(clip['video_url']['url'].split(',')[1])
    uploaded = await api.http.post('/api/desktop/workspace/upload', data={'sha256': sha256(mp4).hexdigest()},
                                  files={'file': ('clip.mp4', mp4, 'video/mp4')})
    video = ref(uploaded.json()['asset']['asset_id'], 'video_url')
    seen = capture(api, model, tool=True)
    body = mm.question(*([ref(api.refs[0])] * 4 + [mm.image()] * 12 + [clip, video, video]),
                       tools=mm.chat.TOOLS)
    first = await post(api, body)
    assert first.status_code == 200, first.text
    body['messages'].extend([first.json()['choices'][0]['message'],
                             dict(role='tool', tool_call_id='id1', content='完成')])
    body.update(stream=True, stream_options={'include_usage': True})
    final = await post(api, body)
    assert final.status_code == 200 and final.text.endswith('data: [DONE]\n\n')
    assert len(seen) == 2 and seen[1][-1]['content'] == '完成'
    assert len(seen[1][0]['content']) == 20
    assert api.bucket.sign_url.call_count == 4
    api.catalog._chats[mm.MAX.alias] = replace(mm.MAX, vision=True, video_input=True, max_inline_images=10)
    mm.assert_error(await post(api, dict(body, model=mm.MAX.alias)), 400, 'invalid_media')
    with pool.connection() as conn:
        conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (api.refs[0],))
    assert (await post(api, body)).status_code == 404
    assert len(seen) == 2 and api.bucket.sign_url.call_count == 4


def grouped(model, part, count):
    """Keep each content array legal even when the request itself is over quota."""
    messages = []
    while count:
        if messages:
            messages.append(dict(role='assistant', content='ok'))
        length = min(count, 63)
        messages.append(dict(role='user', content=[part] * length + [mm.TEXT]))
        count -= length
    return dict(model=model.alias, messages=messages, max_tokens=256)


@pytest.mark.parametrize('model,images', [(mm.FAST, 250), (mm.MAX, 2048)])
@pytest.mark.parametrize('inline', [False, True])
async def test_actual_default_limits(api, pool, clip, model, images, inline):
    # Provide enough isolated balance for Max's full-window authorization.
    if model == mm.MAX:
        with pool.connection() as conn:
            conn.execute('UPDATE users SET credits=650 WHERE id=%s', (api.actor.user_id,))
    api.catalog._chats[model.alias] = replace(model, vision=True, video_input=True)
    seen = capture(api, model)
    mode = 'inline' if inline else 'workspace'
    listing = (await api.http.get('/api/v1/models')).json()['data']
    caps = next(m['capabilities'] for m in listing if m['id'] == model.alias)
    if inline:
        image, video, images = mm.image(), clip, 250
    else:
        image = ref(api.refs[0])
        data = base64.b64decode(clip['video_url']['url'].split(',')[1])
        upload = await api.http.post('/api/desktop/workspace/upload', data={'sha256': sha256(data).hexdigest()},
                                     files={'file': ('tiny.mp4', data, 'video/mp4')})
        video = ref(upload.json()['asset']['asset_id'], 'video_url')
    for kind, item, maximum in [('image', image, images), ('video', video, 64)]:
        assert caps[f'max_{mode}_{kind}s'] == maximum
        response = await post(api, grouped(model, item, maximum))
        assert response.status_code == 200, response.text
        assert sum(len(m['content']) - 1 for m in seen[-1] if m['role'] == 'user') == maximum
        with patch.object(api.ledger, 'reserve', wraps=api.ledger.reserve) as reserve:
            over = await post(api, grouped(model, item, maximum + 1))
            mm.assert_error(over, 400, 'invalid_media')
            assert str(maximum + 1) in over.json()['error']['message']
            reserve.assert_not_called()
    assert api.chat.open_chat.call_count == 2
    assert api.bucket.sign_url.call_count == (0 if inline else 2)


async def test_max_rejects_insufficient_hold_before_dispatch(api, pool):
    model = mm.MAX
    api.catalog._chats[model.alias] = replace(model, vision=True)
    seen = capture(api, model)
    response = await post(api, history(api, model, 1))
    assert response.status_code == 402 and response.json()['error']['code'] == 'insufficient_credits'
    assert not seen and q.db.balance(pool, api.actor) == 300
