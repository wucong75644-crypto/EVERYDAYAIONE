"""Offline checks of Claude wire boundaries without network or model calls."""
from copy import deepcopy
from dataclasses import FrozenInstanceError, fields
from uuid import UUID

import pytest

from services.desktop_kie_messages import build_payload
from services.desktop_kie_prefix import Point, mark, snapshot


MODEL = 'claude-sonnet-5-6'
DOCS = 'https://docs.openclaw.ai/tools/browser'
TOOLS = [dict(type='function', function=dict(
    name=f'lookup_{n}', description=f'Read reference topic {n}. See {DOCS}',
    parameters={'type': 'object', 'properties': {'topic': {'type': 'string'}}})) for n in range(50)]


def _history(rounds, system=True):
    history = [dict(role='system', content='Short rules.')] if system else []
    for n in range(rounds):
        identity = str(UUID(int=n+1))
        history.extend([
            dict(role='user', content=f'question {n}'),
            dict(role='assistant', content=f'check {n}', tool_calls=[dict(
                id=identity, type='function', function=dict(name='lookup_0', arguments='{"topic":"one"}'))]),
            dict(role='tool', tool_call_id=identity, content=f'result {n}'),
            dict(role='assistant', content=f'answer {n}'),
        ])
    return history


def _wire(messages, tools=TOOLS, choice='auto'):
    return build_payload(MODEL, dict(messages=messages, max_tokens=420, tools=tools, tool_choice=choice))


@pytest.mark.parametrize('system', [True, False])
def test_twenty_rounds_fifty_tools(system):
    payload = _wire(_history(20, system))
    before = deepcopy(payload)
    points = snapshot(payload)
    assert payload == before
    assert len(points) == 100 + int(system)
    assert points[0].length >= 8192
    assert [p.kind for p in points[-5:]] == ['text', 'text', 'tool_use', 'tool_result', 'text']
    assert points[0].kind == ('system' if system else 'text')
    assert points[0].message == (-1 if system else 0)
    assert all(a.length < b.length for a, b in zip(points, points[1:]))
    assert snapshot(_wire(_history(21, system)))[:len(points)] == points
    assert [f.name for f in fields(Point)] == ['digest', 'length', 'kind', 'message', 'block']
    assert all(len(p.digest) == 64 and p.digest.isalnum() for p in points)
    with pytest.raises(FrozenInstanceError):
        points[-1].length = 0
    for point in points[-5:] + points[:1]:
        marked = deepcopy(payload)
        assert mark(marked, point)
        assert not mark(marked, point)
        blocks = marked['system'] if point.message < 0 else marked['messages'][point.message]['content']
        assert blocks[point.block].pop('cache_control') == {'type': 'ephemeral'}
        assert marked == before


def test_choices_schema_order_tool_ids_roles_and_block_boundaries():
    history = _history(1)
    points = snapshot(_wire(history))
    assert points[0].digest != snapshot(_wire(history, TOOLS[::-1]))[0].digest
    assert points[0].digest != snapshot(_wire(history, choice='required'))[0].digest
    changed = deepcopy(TOOLS)
    changed[0]['function']['parameters']['properties']['topic']['type'] = 'integer'
    assert points[0].digest != snapshot(_wire(history, changed))[0].digest
    history[2]['tool_calls'][0]['id'] = history[3]['tool_call_id'] = 'toolu-42'
    changed = snapshot(_wire(history))
    assert changed[:3] == points[:3] and changed[-1] != points[-1]
    payload = _wire(history)
    payload['messages'][-1]['role'] = 'user'
    assert snapshot(payload)[-1].digest != changed[-1].digest
    payload = _wire(history)
    payload['messages'][-1]['content'] = [dict(type='text', text='answer '), dict(type='text', text='0')]
    assert snapshot(payload)[-1].digest != changed[-1].digest


@pytest.mark.parametrize('url', [
    'https://docs.openclaw.ai', 'https://docs.openclaw.ai/', DOCS,
    'https://docs.openclaw.ai/zh-CN/tools/tool-use.md', f'请参阅 [手册]({DOCS})。',
])
def test_static_docs(url):
    assert snapshot(_wire([dict(role='user', content=url)], []))


@pytest.mark.parametrize('risk', [
    DOCS + '?key=secret', DOCS + '#fragment', DOCS + '%3Fsig', DOCS + '/../../other',
    'http://docs.openclaw.ai', 'https://docs.openclaw.ai:443/',
    'https://docs.openclaw.ai.example.invalid/', 'https://docs.openclaw.ai@other.invalid/',
    'https://user:pass@docs.openclaw.ai/', 'https://docs.openclaw.ai\\other',
    DOCS + ' https://file.invalid/private', '2027-01-01', 'request_id=identifier',
    str(UUID(int=42)), 'timestamp=100', 'data:image/png;base64,AA==', 'Bearer secret',
    'x-oss-signature', 'x-amz-signature', 'A' * 256,
])
def test_stop_at_transient_without_mutating_history(risk):
    payload = _wire(_history(2))
    first = snapshot(payload)
    payload['messages'][2]['content'][0]['content'] = risk
    before = deepcopy(payload)
    assert snapshot(payload) == first[:4]
    assert payload == before
    payload['tools'][0]['description'] = risk
    assert snapshot(payload) == []


def test_media_stops_and_valid_first_text_uses_wire_copy():
    original = [dict(role='user', content=[
        dict(type='text', text='before'),
        dict(type='image_url', image_url={'url': 'https://private.invalid/example'}),
        dict(type='text', text='after')])]
    before = deepcopy(original)
    wire = _wire(original, [])
    point, = snapshot(wire)
    assert point.message == 0 and point.block == 0
    assert mark(wire, point)
    assert original == before
    assert wire['messages'][0]['content'][1]['type'] == 'image'
    assert wire['messages'][0]['content'][2]['text'] == 'after'


def test_long_history_memory_bound_and_change_detection():
    # >600,000 ordinary characters. No model/tokenizer required for this test.
    history = [dict(role='user' if n % 2 == 0 else 'assistant',
                    content='ordinary sample paragraph. ' * 80) for n in range(300)]
    payload = _wire(history, [])
    points = snapshot(payload)
    assert len(points) == 256 and points[0].message == 0 and points[-1].message == 299
    assert points[-1].length == sum(len(m['content']) for m in history)
    payload['messages'][20]['content'][0]['text'] += 'edited'
    other = snapshot(payload)
    assert other[0] == points[0] and all(a.digest != b.digest for a, b in zip(points[1:], other[1:]))


@pytest.mark.parametrize('block', [
    {}, dict(type='thinking', thinking='unknown'), dict(type='text', text=''),
    dict(type='tool_result', content=[dict(type='image')], tool_use_id='call'),
    dict(type='text', text='pre-marked', cache_control={'type': 'ephemeral'}),
])
def test_uncertain_blocks_stop_extension(block):
    wire = _wire(_history(1))
    wire['messages'][0]['content'][0] = block
    point, = snapshot(wire)
    assert point.kind == 'system'


@pytest.mark.parametrize('sensitive', ['HTTPS://other.invalid', 'A' * 256, 'apiKey=hidden',
                                       '{"Password":"private"}', str(UUID(int=42))])
def test_scan_slice_boundary(sensitive):
    history = [dict(role='user', content='好' * 65535 + sensitive)]
    assert not snapshot(_wire(history, []))
