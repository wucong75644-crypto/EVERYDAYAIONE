"""Expanded envelope shape, fingerprint parity and workspace authorization."""
import hashlib
import json
from unittest.mock import AsyncMock

import pytest

from services import desktop_chat_capacity as capacity
from services.desktop_chat_limits import CHAT_BYTES, INLINE_BYTES
from services.desktop_inference import _chat_digest
from tests import test_desktop_asset_inputs as assets
from tests import test_desktop_multimodal as mm

system = mm.system


def test_canonical_fingerprint_equivalence():
    data = {'tools': [{'parameters': {'cache_control': ['商品📦', 0.1, None, True]}}],
            'messages': [{'role': 'user', 'content': '中文📦' * 90000}]}
    canonical = json.dumps(['xl-chat', data], ensure_ascii=False, sort_keys=True,
                           separators=(',', ':'), allow_nan=False).encode()
    assert _chat_digest('xl-chat', data) == hashlib.sha256(canonical).hexdigest()


def test_shape_counts_structure_only():
    capacity.check_structure(json.dumps({'content': ('"\\[{},]:' * 40000)}).encode())
    for raw in (b'[' * 65 + b']' * 65, b'[0' + b',0' * 100001 + b']', b'{}\x00'):
        with pytest.raises(ValueError):
            capacity.check_structure(raw)


def test_workspace_large_ref_and_mixed_rollback(system, monkeypatch):
    mm.enable(system)
    workspace = assets.attach(system.client)
    monkeypatch.setattr(capacity, 'acquire', AsyncMock())
    headers = {'Content-Type': 'application/json'}
    question = mm.question(assets.ref(), assets.ref(), mm.TEXT)
    raw = json.dumps(question).encode().ljust(CHAT_BYTES)
    result = system.client.post(mm.PATH, content=raw, headers=headers)
    assert result.status_code == 200
    assert workspace.resolve.await_count == 1
    assert workspace.check.await_count == 1
    assert system.posted[0]['messages'][0]['content'][0] == system.posted[0]['messages'][0]['content'][1]
    system.ledger.reserve.assert_called_once()
    mixed = json.dumps(mm.question(assets.ref(), mm.image())).encode().ljust(INLINE_BYTES + 1)
    result = system.client.post(mm.PATH, content=mixed, headers=headers)
    mm.assert_error(result, 400, 'invalid_request')
    assert workspace.resolve.await_count == 1
    system.ledger.reserve.assert_called_once()


def test_dense_objects_before_model_validation(system, monkeypatch):
    monkeypatch.setattr(capacity, 'acquire', AsyncMock())
    data = b'{"model":"xl-chat","messages":[' + b'{"role":"user","content":"ok"},' * 150000 + b'{}]}'
    result = system.client.post(mm.PATH, content=data, headers={'Content-Type':'application/json'})
    mm.assert_error(result, 400, 'invalid_request')
    assert '结构' in result.json()['error']['message']
    system.ledger.reserve.assert_not_called()
    assert not system.posted


@pytest.mark.parametrize('nested', [False, True])
def test_aggregate_claude_argument_budget(nested):
    from services.desktop_chat import Message
    args = '{"a":[' + '0,' * 51000 + '0]}'
    if nested:
        args = '{"a":' + '[' * 65 + '0' + ']' * 65 + '}'
    calls = [dict(id=str(i), type='function', function=dict(name='inspect', arguments=args))
             for i in range(2)]
    messages = [Message(role='assistant', content=None, tool_calls=calls)]
    with pytest.raises(ValueError):
        capacity.check_arguments(messages, 0)


def test_available_memory_falls_while_receiving(system, monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setattr('services.desktop_chat_media.low_memory', lambda: False)
    monkeypatch.setattr(capacity, 'available_mib', Mock(side_effect=[2048, 510]))
    raw = json.dumps(mm.chat.QUESTION).encode().ljust(1 << 20)
    headers = {'Content-Type': 'application/json'}
    response = system.client.post(mm.PATH, content=raw, headers=headers)
    mm.assert_error(response, 503, 'media_capacity')
    assert response.headers['Retry-After'] == '3'
    system.ledger.reserve.assert_not_called()
    assert not system.posted
