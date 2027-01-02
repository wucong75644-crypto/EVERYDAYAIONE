"""Desktop B/C, real gateway and adapter over an isolated, chunked HTTP transport."""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes.desktop_chat import chat_router
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.adapters.types import StreamChunk
from services.desktop_catalog import DESKTOP_CHATS, ChatModel, DesktopCatalog, IMAGE_ALIASES, SubscribedModels
from services.desktop_chat import bailian_credits
from services.desktop_inference import InferenceError, bind_inference
from services.model_gateway import ModelGateway

PATH = '/api/v1/chat/completions'
MODEL = 'qwen4-35b-a3b'
CHAT = ChatModel('xl-chat', MODEL, 1_000_000, 131072)
QUESTION = dict(model=CHAT.alias, messages=[dict(role='user', content='你好')])
TOOLS = [dict(type='function', function=dict(name='local_status', parameters={'type': 'object'}))]
USAGE = dict(prompt_tokens=100_000, completion_tokens=30_000, total_tokens=130_000)


class Data(httpx.AsyncByteStream):
    def __init__(self, events):
        self.events = events

    async def __aiter__(self):
        for item in self.events:
            if isinstance(item, Exception):
                raise item
            text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            payload = f'data: {text}\n\n'.encode()
            for index in range(0, len(payload), 3):
                yield payload[index:index + 3]


def part(reason=None, **delta):
    return {'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}


@pytest.fixture
def system(monkeypatch):
    monkeypatch.setattr("services.circuit_breaker.is_provider_available", lambda *_: True)
    monkeypatch.setattr("services.circuit_breaker.get_breaker", Mock())
    server = SimpleNamespace(
        ledger=Mock(), sessions=Mock(), status=200, posted=[], allowed={MODEL},
        events=[part(content='你好'), part('stop'), {'choices': [], 'usage': USAGE}, '[DONE]'],
    )
    server.sessions.access.return_value = 'employee'

    def transport(request):
        server.posted.append(json.loads(request.content))
        if hasattr(server, 'error_body'):
            return httpx.Response(server.status, json=server.error_body)
        return httpx.Response(server.status, stream=Data(server.events))

    def factory(model, **kwargs):
        assert model in server.allowed and kwargs['org_id'] == 'company'
        adapter = DashScopeChatAdapter('mock', model, session_cache_enabled=False)
        adapter._client = httpx.AsyncClient(base_url='https://invalid.example/',
                                           transport=httpx.MockTransport(transport))
        return adapter

    server.catalog = DesktopCatalog(
        allow=lambda org, user, model: org == 'company' and user == 'employee' and model in server.allowed,
        chats=DESKTOP_CHATS,
    )
    gateway = ModelGateway(adapter_factory=factory, event_publisher=Mock())
    app = FastAPI()
    bind_inference(app, sessions=server.sessions, ledger=server.ledger,
                   enforce_limit=Mock(), permits=server.catalog.permits)
    app.include_router(chat_router(catalog=server.catalog, provider=gateway))
    with TestClient(app, headers={'Authorization': 'Bearer sample', 'X-Org-Id': 'company',
                                  'Idempotency-Key': 'sample'}) as server.client:
        yield server


def test_catalog_and_direct_follow_revocation(system):
    alias, (gen, edit) = next(iter(IMAGE_ALIASES.items()))
    system.allowed.add(edit)
    listing = system.client.get('/api/v1/models').json()['data']
    assert [m['id'] for m in listing] == [CHAT.alias, alias]
    assert listing[-1]['capabilities'] == dict(type='image', generation=False, edit=True)
    assert system.catalog.image('company', 'employee', alias, True) == edit
    with pytest.raises(InferenceError):
        system.catalog.image('company', 'employee', alias, False)
    assert system.catalog('company', 'employee')['default_model'] == CHAT.alias
    system.allowed.clear()
    assert system.catalog('company', 'employee')['default_model'] is None
    assert system.client.get('/api/v1/models').json()['data'] == []
    assert system.client.post(PATH, json=QUESTION).status_code == 403
    assert not system.posted
    system.ledger.reserve.assert_not_called()


def test_subscription_is_not_enterprise_authorization():
    db = Mock()
    policy = SubscribedModels(db, lambda org, *_: org == 'company')
    db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
        {'model_id': MODEL},
    ]
    assert policy('company', 'employee', MODEL)
    assert not policy('other', 'employee', MODEL)
    assert not policy('company', 'employee', 'other')


def test_non_stream_actual_only(system):
    result = system.client.post(PATH, json=QUESTION | dict(max_completion_tokens=30000))
    assert result.status_code == 200, result.text
    assert result.json()['usage'] == USAGE
    assert result.json()['choices'][0]['message']['content'] == '你好'
    assert len(system.posted) == 1 and system.posted[0]['max_completion_tokens'] == 30000
    assert system.posted[0]['model'] == MODEL
    assert system.ledger.finish.call_args.args[1:] == (Decimal("2.057143"), USAGE)
    assert bailian_credits(MODEL, dict(USAGE, cached_tokens=0)) == Decimal("3.200000")
    system.ledger.dispatch.assert_called_once()


def stream_events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: {')]


def test_stream_and_usage(system):
    r = system.client.post(PATH, json=QUESTION | dict(stream=True, stream_options={'include_usage': True}))
    assert r.headers['x-accel-buffering'] == 'no'
    assert r.text.endswith('data: [DONE]\n\n')
    start, stop, usage = stream_events(r)
    assert start['choices'][0]['delta'] == {'role': 'assistant', 'content': '你好'}
    assert stop['choices'][0]['finish_reason'] == 'stop'
    assert usage['usage'] == USAGE and usage['choices'] == []
    assert start['id'] == stop['id'] == usage['id']


@pytest.mark.parametrize('chat,cost', zip(DESKTOP_CHATS, ("2.057143", "25.714286", "20.571429", "18"), strict=True))
@pytest.mark.parametrize('stream', [True, False])
def test_parallel_tools_and_local_rejection(system, stream, chat, cost):
    system.allowed = {chat.model_id}
    first = [dict(index=i, id=f'call-{i}', type='function',
                  function=dict(name='local_status', arguments='{')) for i in (0, 1)]
    tails = [dict(index=i, function=dict(arguments='}')) for i in (1, 0)]
    system.events = [part(tool_calls=first), part(tool_calls=tails), part('tool_calls'),
                     {'usage': USAGE}, '[DONE]']
    r = system.client.post(PATH, json=QUESTION | dict(model=chat.alias, stream=stream,
                                                      tools=TOOLS, tool_choice='auto', max_tokens=30000))
    expected = chat.model_id
    assert system.posted[0]['model'] == expected
    cap = 'max_completion_tokens' if expected.startswith('qwen4-') else 'max_tokens'
    assert system.posted[0][cap] == 30000
    assert system.ledger.finish.call_args.args[1:] == (Decimal(cost), USAGE)
    assert r.status_code == 200, r.text
    assert system.posted[0]['tool_choice'] == 'auto'
    if stream:
        a, b, end = stream_events(r)
        assert a['choices'][0]['delta']['tool_calls'] == first
        assert b['choices'][0]['delta']['tool_calls'] == tails
        assert end['choices'][0]['finish_reason'] == 'tool_calls'
        return
    assistant = r.json()['choices'][0]['message']
    assert [call['function']['arguments'] for call in assistant['tool_calls']] == ['{}', '{}']
    history = [*QUESTION['messages'], assistant,
               dict(role='tool', tool_call_id='call-1', content='员工拒绝'),
               dict(role='tool', tool_call_id='call-0', content='在线')]
    system.events = [part('stop', content='收到'), {'usage': USAGE}, '[DONE]']
    r = system.client.post(PATH, json=dict(model=chat.alias, messages=history),
                           headers={'Idempotency-Key': 'next'})
    assert r.status_code == 200
    assert system.posted[-1]['messages'][-2:] == history[-2:]
    assert system.ledger.finish.call_count == 2


@pytest.mark.parametrize('extra', [
    {'max_tokens': 100, 'max_completion_tokens': 100}, {'max_tokens': 131073},
    {'desktop_sampling': True}, {'provider_model': 'siliconflow/deepseek-v3.2'},
    {'api_key': 'not-allowed'}, {'messages': [dict(role='tool', content='wrong', tool_call_id='bad')]},
    {'tools': TOOLS, 'tool_choice': dict(type='function', function={'name': 'unknown'})},
    {'messages': [dict(role='assistant', tool_calls=[dict(type='function', id='x',
                   function=dict(name='local_status', arguments='{}'))])]},
])
def test_invalid_input_before_reservation(system, extra):
    assert system.client.post(PATH, json=QUESTION | extra).status_code == 400
    system.ledger.reserve.assert_not_called()
    assert not system.posted


@pytest.mark.parametrize('with_usage', [False, True])
def test_partial_error_has_no_done_or_retry(system, with_usage):
    system.events = [part(content='前缀')]
    if with_usage:
        system.events.append({'usage': USAGE})
    system.events.append({'error': {'message': 'private detail'}})
    r = system.client.post(PATH, json=QUESTION | {'stream': True})
    assert 'event: error' in r.text and '前缀' in r.text
    assert 'private detail' not in r.text and '[DONE]' not in r.text
    assert len(system.posted) == 1
    system.ledger.failed.assert_not_called()
    assert system.ledger.finish.call_count == int(with_usage)
    assert system.ledger.uncertain.call_count == int(not with_usage)


def test_rejected_and_unconfirmed_are_distinct(system):
    system.status = 400
    r = system.client.post(PATH, json=QUESTION)
    assert r.status_code == 502
    system.ledger.failed.assert_called_once()
    system.status = 200
    system.events = [part('stop', content='unknown cost'), '[DONE]']
    assert system.client.post(PATH, json=QUESTION).status_code == 502
    system.ledger.uncertain.assert_called_once()


@pytest.mark.parametrize('stage', ['headers', 'body'])
async def test_disconnect_never_replays_or_confuses_dispatch(stage):
    from unittest.mock import AsyncMock
    from api.routes.desktop_chat import _EventStream, _events
    from services.desktop_chat import ChatRequest, Completion

    async def provider(**params):
        yield StreamChunk(content='first')
        raise AssertionError('The provider stream was resumed after disconnect')

    session = SimpleNamespace(stream_chat=Mock(side_effect=provider), close=AsyncMock())
    op = AsyncMock()
    body = ChatRequest(**QUESTION, stream=True)
    iterator = _events(session, {}, op, Completion('demo', body), 12, False)
    response = _EventStream(iterator, session, op)

    async def disconnected(message):
        if stage == 'headers' or message['type'] == 'http.response.body':
            raise OSError('client closed connection')

    with pytest.raises(OSError):
        await response.stream_response(disconnected)
    session.close.assert_awaited_once()
    assert op.failed.await_count == int(stage == 'headers')
    assert op.uncertain.await_count == int(stage == 'body')
    assert session.stream_chat.call_count == int(stage == 'body')
    op.finish.assert_not_called()


def test_model_disabled_after_reservation(system):
    system.ledger.reserve.side_effect = lambda *_: system.allowed.clear()
    result = system.client.post(PATH, json=QUESTION)
    assert result.status_code == 403
    system.ledger.failed.assert_called_once()
    system.ledger.dispatch.assert_not_called()
    assert not system.posted


def test_conflicting_usage_requires_reconciliation(system):
    system.events = [part('stop', content='完成'), {'usage': USAGE}, {'usage': USAGE}, '[DONE]']
    assert system.client.post(PATH, json=QUESTION).status_code == 502
    system.ledger.uncertain.assert_called_once()
    system.ledger.finish.assert_not_called()


def test_tiny_output_carries_without_agent_markup(system):
    system.events = [part('stop', content='ok'),
                     {'usage': dict(prompt_tokens=5, completion_tokens=2)}, '[DONE]']
    result = system.client.post(PATH, json=QUESTION)
    assert result.status_code == 200
    assert system.ledger.finish.call_args.args[1] == Decimal("0.000137")


@pytest.mark.parametrize('stream', [False, True])
def test_model_revocation_while_waiting_for_gateway_slot(system, monkeypatch, stream):
    from services.model_gateway_concurrency import ModelConcurrencyGate

    acquire = ModelConcurrencyGate.acquire

    async def revoke_before_admission(gate):
        system.ledger.dispatch.assert_called_once()
        system.allowed.clear()
        return await acquire(gate)

    monkeypatch.setattr(ModelConcurrencyGate, 'acquire', revoke_before_admission)
    r = system.client.post(PATH, json=QUESTION | dict(stream=stream))
    if stream:
        assert 'event: error' in r.text and '[DONE]' not in r.text
        assert stream_events(r)[0]['error']['code'] == 'model_forbidden'
    else:
        assert r.status_code == 403 and r.json()['error']['code'] == 'model_forbidden'
    assert not system.posted
    system.ledger.failed.assert_called_once()
    system.ledger.finish.assert_not_called()
    system.ledger.uncertain.assert_not_called()


def test_video_catalog_default_off_and_per_variant_policy(monkeypatch):
    monkeypatch.setattr('services.desktop_catalog.video_available', lambda: True)
    allowed = {'kling-4.0/reference-to-video'}

    def allow(org, user, model):
        return model in allowed

    default = DesktopCatalog(allow=allow)
    assert 'video_generation' not in default('company', 'employee')['capabilities']
    assert not default.permits('company', 'employee', 'kling-4.0/reference-to-video')
    live = DesktopCatalog(allow=allow, videos=True)
    assert [m['id'] for m in live.models('company', 'employee')['data']] == ['everydayai-kling-4']
    assert live.permits('company', 'employee', 'kling-4.0/reference-to-video')
    assert not live.permits('company', 'employee', 'kling-4.0/keyframe-to-video')
    allowed.clear()
    assert not live('company', 'employee')['capabilities']['video_generation']
    assert not live.permits('company', 'employee', 'kling-4.0/reference-to-video')


@pytest.mark.parametrize('stream', [False, True])
def test_desktop_deepseek_v4(system, stream):
    model = 'deepseek-v4-pro'
    system.allowed = {model}
    body = dict(QUESTION, model=model, max_tokens=160, stream=stream)
    system.events = [part('stop', content='你好'), {'usage': dict(
        prompt_tokens=40000, completion_tokens=3, total_tokens=40003)}, '[DONE]']
    result = system.client.post(PATH, json=body)
    assert result.status_code == 200
    assert (stream_events(result)[0] if stream else result.json())['model'] == model
    assert 'siliconflow' not in result.text
    assert len(system.posted) == 1
    posted = system.posted[0]
    assert posted['model'] == model
    assert posted['max_tokens'] == 160 and posted['enable_thinking'] is False
    assert 'desktop_sampling' not in posted and posted['stream'] is True
    assert system.ledger.reserve.call_args.args[4:6] == (model, model)
    assert system.ledger.reserve.call_args.args[6] == 343
    assert system.ledger.finish.call_args.args[1] == Decimal("0.002057")
    assert system.client.post(PATH, json=dict(body, model='siliconflow/deepseek-v3.2')).status_code == 403
    assert len(system.posted) == 1


def test_website_deepseek_not_rerouted():
    adapter = DashScopeChatAdapter('mock', 'deepseek-v3.2')
    for kwargs in ({}, {'desktop_sampling': True}):
        body = adapter._request_body(QUESTION['messages'], stream=True, reasoning_effort=None,
                                     thinking_mode=None, max_tokens=160, **kwargs)
        assert body['model'] == 'deepseek-v3.2' and 'max_tokens' not in body


@pytest.mark.parametrize('stream', [False, True])
def test_desktop_deepseek_rejection_is_refunded_once(system, stream, monkeypatch):
    system.allowed = {'deepseek-v4-pro'}
    system.status = 400
    system.error_body = {'error': {'code': 'InvalidParameter', 'message': 'invalid max_tokens PRIVATE'}}
    report = Mock()
    monkeypatch.setattr('api.routes.desktop_chat.logger', report)
    response = system.client.post(PATH, json=dict(QUESTION, model='deepseek-v3.2', stream=stream))
    assert response.status_code == (200 if stream else 502)
    assert 'upstream_error' in response.text and '[DONE]' not in response.text
    assert len(system.posted) == 1
    system.ledger.failed.assert_called_once()
    system.ledger.finish.assert_not_called()
    system.ledger.uncertain.assert_not_called()
    assert report.warning.call_args.args[1:] == (
        response.headers['x-request-id'], 'deepseek-v4-pro', 400, True, 'InvalidParameter', 'max_tokens')


def test_cached_deepseek_alias_requires_v4_grant(system):
    body = dict(QUESTION, model='deepseek-v3.2', max_tokens=160)
    system.allowed = {'deepseek-v3.2'}
    assert system.client.post(PATH, json=body).status_code == 403
    system.ledger.reserve.assert_not_called()
    system.allowed = {'deepseek-v4-pro'}
    result = system.client.post(PATH, json=body)
    assert result.status_code == 200 and result.json()['model'] == body['model']
    assert system.posted[0]['model'] == 'deepseek-v4-pro'
    assert system.ledger.reserve.call_args.args[4:6] == ('deepseek-v4-pro', 'deepseek-v4-pro')
    assert system.ledger.finish.call_args.args[1] == Decimal("20.571429")


def test_deepseek_v4_price_and_redaction():
    from api.routes.desktop_chat import _safe_rejection
    from services.adapters.dashscope.chat_adapter import DashScopeAPIError
    from services.desktop_bailian_rates import reserve_points

    assert reserve_points('deepseek-v4-pro', 1_000_000, 65_536) == 388
    assert reserve_points('deepseek-v4-pro', 1, 160) == 1
    assert bailian_credits('deepseek-v4-pro', dict(USAGE, cached_tokens=100000)) == Decimal("23.428571")
    exc = DashScopeAPIError('private', 400, error_code='not_a_safe_code', provider_message='secret')
    assert _safe_rejection(exc) == ('other', 'unspecified')


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('alias,model,thinking,hold,cost', [
    ('xl-chat', 'qwen4-35b-a3b', False, 15, Decimal('0.008229')),
    ('qwen4-max', 'qwen4-max', True, 358, Decimal('0.102857')),
])
def test_qwen4_modes(system, stream, alias, model, thinking, hold, cost):
    system.allowed = {model}
    item, = system.client.get('/api/v1/models').json()['data']
    assert item['id'] == alias and item['capabilities']['thinking'] is thinking
    assert item['display_name'].startswith('Qwen4')
    assert system.catalog('company', 'employee')['default_model'] == (None if thinking else 'xl-chat')
    usage = dict(prompt_tokens=100000, completion_tokens=120, total_tokens=100120)
    system.events = [part(reasoning_content='private'), part('stop', content='ok'),
                     {'usage': usage}, '[DONE]']
    r = system.client.post(PATH, json=dict(QUESTION, model=alias, stream=stream, max_tokens=160))
    assert r.status_code == 200 and 'private' not in r.text and 'ok' in r.text
    posted, = system.posted
    assert posted['model'] == model and posted['enable_thinking'] is thinking
    assert posted.get('reasoning_effort') == ('high' if thinking else None)
    assert posted['max_completion_tokens'] == 160 and 'max_tokens' not in posted
    assert system.ledger.reserve.call_args.args[6] == hold
    assert system.ledger.finish.call_args.args[1] == cost


def test_qwen4_desktop_only(system):
    from services.adapters.factory import DESKTOP_QWEN, get_all_models
    from services.subscription_service import KNOWN_MODEL_IDS
    assert not DESKTOP_QWEN.intersection(get_all_models())
    assert not DESKTOP_QWEN.intersection(KNOWN_MODEL_IDS)
    assert system.client.post(PATH, json=dict(QUESTION, model='qwen4-max')).status_code == 403
    assert system.client.post(PATH, json=dict(QUESTION, enable_thinking=True)).status_code == 400
    system.ledger.reserve.assert_not_called()


@pytest.mark.parametrize('model', ['qwen4-35b-a3b', 'qwen4-max'])
@pytest.mark.parametrize('options', [{}, {'desktop_sampling': True, 'enable_builtin_tools': True}])
async def test_website_direct_qwen4_cannot_reach_transport(model, options):
    adapter = DashScopeChatAdapter('mock', model)
    adapter._get_client = Mock(side_effect=AssertionError('unexpected provider request'))
    with pytest.raises(ValueError, match='Desktop-only'):
        await adapter.chat_sync(QUESTION['messages'], **options)
    with pytest.raises(ValueError, match='Desktop-only'):
        await anext(adapter.stream_chat(QUESTION['messages'], **options))
    adapter._get_client.assert_not_called()
