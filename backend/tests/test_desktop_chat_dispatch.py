"""A single desktop attempt may either close unused or enter its HTTP boundary."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.model_dispatch import DispatchEvidence, bind_dispatch
from services.model_gateway import ModelCallRequest, ModelGateway
from services.model_tool_offer import stream_with_offer
from tests.test_desktop_chat import PATH, QUESTION, system  # noqa: F401


@pytest.mark.parametrize('stream', [False, True])
def test_client_acquisition_timeout_releases_unsubmitted_reservation(system, monkeypatch, stream):
    async def unavailable(_self):
        raise TimeoutError('local client unavailable')

    monkeypatch.setattr(DashScopeChatAdapter, '_get_client', unavailable)
    result = system.client.post(PATH, json=dict(QUESTION, stream=stream))
    assert result.status_code == (200 if stream else 504)
    assert not system.posted
    system.ledger.failed.assert_called_once()
    system.ledger.uncertain.assert_not_called()
    system.ledger.finish.assert_not_called()


@pytest.mark.parametrize('seal_first', [True, False])
async def test_late_child_and_settlement_cannot_both_win(seal_first):
    evidence = DispatchEvidence()
    resume, entered = asyncio.Event(), asyncio.Event()
    requests = []

    async def transport(request):
        requests.append(request)
        entered.set()
        raise httpx.ReadTimeout('no reply', request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        async def send():
            await resume.wait()
            async with stream_with_offer(client, 'dashscope.chat_completions', 'POST',
                                         'https://offline.invalid', json={}):
                pytest.fail('unexpected response')

        with bind_dispatch(evidence):
            child = asyncio.create_task(send())
        if seal_first:
            assert evidence.seal_if_unsent()
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await child
            assert not requests
        else:
            resume.set()
            await asyncio.wait_for(entered.wait(), 2)
            assert not evidence.seal_if_unsent()
            with pytest.raises(httpx.ReadTimeout):
                await child
            assert len(requests) == 1
        assert not evidence.seal_if_unsent()


@pytest.mark.parametrize('responses', [True, False])
async def test_native_http_timeouts_remain_unresolved(responses):
    model = 'qwen3.8-max'
    evidence = DispatchEvidence()
    sent = []

    async def post(request):
        sent.append(request.url.path)
        assert b'dispatch_evidence' not in request.content
        raise httpx.ReadTimeout('no reply', request=request)

    adapter = DashScopeChatAdapter('synthetic', model)
    adapter._client = httpx.AsyncClient(base_url='https://offline.invalid', transport=httpx.MockTransport(post))
    session = ModelGateway(adapter_factory=Mock(return_value=adapter), event_publisher=Mock()).open_chat(
        ModelCallRequest(model_id=model, dispatch_evidence=evidence))
    try:
        with pytest.raises(TimeoutError):
            await anext(session.stream_chat(messages=QUESTION['messages'], enable_builtin_tools=responses,
                        tools=[dict(type='function', function=dict(name='web_search', parameters={'type': 'object'}))]))
        assert sent == ['/responses' if responses else '/chat/completions']
        assert not evidence.seal_if_unsent()
    finally:
        await session.close()


async def test_opaque_adapter_is_marked_before_factory_call():
    evidence = DispatchEvidence()
    observed = []

    def opaque(**kwargs):
        observed.append((evidence.seal_if_unsent(), 'dispatch_evidence' in kwargs))
        raise RuntimeError('possibly dispatched')

    adapter = SimpleNamespace(stream_chat=opaque, close=AsyncMock())
    session = ModelGateway(adapter_factory=Mock(return_value=adapter), event_publisher=Mock()).open_chat(
        ModelCallRequest(model_id='synthetic', dispatch_evidence=evidence))
    try:
        with pytest.raises(RuntimeError, match='possibly dispatched'):
            await anext(session.stream_chat(messages=[]))
        assert observed == [(False, False)]
    finally:
        await session.close()
