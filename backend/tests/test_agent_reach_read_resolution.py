"""Read resolution is per invocation, including retries and direct service calls."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest

from services.agent.agent_reach import handler, service, social_adapters
from services.agent.agent_reach.contracts import ReachError, ReachItem, ReachRequest, ReachResult


@pytest.fixture
def resolution(monkeypatch):
    resolve = Mock(wraps=service.resolve)
    monkeypatch.setattr(service, 'resolve', resolve)
    monkeypatch.setattr(handler, 'resolve', resolve)
    settings = SimpleNamespace(agent_reach_enabled=True, agent_reach_timeout_seconds=10,
                               agent_reach_platforms='bilibili,github', agent_reach_bin_dir='',
                               social_ops_enabled=True)
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    return resolve, settings


@pytest.mark.asyncio
async def test_admitted_request_reaches_adapter_once_per_call(monkeypatch, resolution):
    resolve, settings = resolution
    link = 'wref1_' + 'a' * 64
    executor = SimpleNamespace(execution_budget=None, user_id=str(uuid4()), org_id=str(uuid4()),
                               db=SimpleNamespace(pool=None), web_link_refs={})
    identity = str(uuid4())
    store = Mock()
    store.list.return_value = [{'platform': 'bilibili', 'id': identity}]
    store.load.side_effect = [{'account_id': 'demo', 'version': i} for i in range(4)]
    monkeypatch.setattr(handler, 'Connections', lambda *_: store)
    budget = Mock()
    monkeypatch.setattr('services.agent.agent_reach.access_budget.AccessBudgetService', lambda *_: budget)
    channel = AsyncMock()
    monkeypatch.setattr(social_adapters, 'query_social', channel)
    args = dict(task='字幕', url_ref=link, connection_id=identity)
    for i, video in enumerate(('BV1234567890', 'BV0123456789')):
        url = 'https://www.bilibili.com/video/' + video
        executor.web_link_refs[link] = url
        channel.return_value = ReachResult('bilibili', 'test', [ReachItem('字幕', url, '正文', 'transcript')])
        result = await handler.execute_reach(executor, args)
        assert result.status == 'success' and result.metadata['elapsed_ms'] >= 0
        assert resolve.call_count == channel.await_count == budget.reserve.call_count == budget.settle.call_count == i + 1
        request, _, account = channel.await_args.args
        assert request is budget.reserve.call_args.args[1]
        assert (request.action, request.url, request.connection_id) == ('transcript', url, identity)
        assert account['version'] == 2 * i + 1
    store.list.assert_not_called()
    assert store.load.call_args_list == [call(identity, 'bilibili', write=False)] * 4
    executor.web_link_refs.clear()
    rejected = await handler.execute_reach(executor, args)
    assert rejected.error_message == 'INVALID_URL_REFERENCE' and channel.await_count == 2


@pytest.mark.asyncio
async def test_direct_service_resolves_and_times_each_call(monkeypatch, resolution):
    resolve, settings = resolution
    request = ReachRequest(task='读页面', url='https://github.com/demo/repo')
    channel = AsyncMock(return_value=ReachResult('github', 'test'))
    monkeypatch.setattr(service, 'github', channel)
    clock = Mock(side_effect=[1.0, 1.25, 2.0])
    monkeypatch.setattr(service, 'time', SimpleNamespace(monotonic=clock))
    result = await service.execute(request, settings, timeout=5)
    assert result.metadata['elapsed_ms'] == 250
    assert channel.await_args.args[0].action == 'read'
    assert request.action == request.platform == 'auto'
    settings.agent_reach_platforms = 'bilibili'
    with pytest.raises(ReachError) as error:
        await service.execute(request, settings, timeout=5)
    assert error.value.code == 'CONFIG_REQUIRED'
    assert resolve.call_count == 2 and channel.await_count == 1


@pytest.mark.asyncio
async def test_channel_gate_preserves_list_and_checks_current_settings(monkeypatch, resolution):
    _, settings = resolution
    executor = SimpleNamespace(execution_budget=None, user_id=str(uuid4()), org_id=str(uuid4()),
                               db=SimpleNamespace(pool=None), web_link_refs={})
    store = Mock()
    store.list.return_value = []
    connections = Mock(return_value=store)
    monkeypatch.setattr(handler, 'Connections', connections)
    github = AsyncMock(return_value=ReachResult('github', 'test'))
    monkeypatch.setattr(service, 'github', github)
    args = dict(task='读页面', url='https://github.com/demo/repo')
    settings.agent_reach_platforms = '  github , bilibili '
    await service.execute(ReachRequest(**args), settings, timeout=5)
    await handler.execute_reach(executor, args)
    assert github.await_count == 2

    settings.agent_reach_platforms = 'github2, GITHUB'
    with pytest.raises(ReachError) as caught:
        await service.execute(ReachRequest(**args), settings, timeout=5)
    assert caught.value.code == 'CONFIG_REQUIRED'
    rejected = await handler.execute_reach(executor, {**args, 'connection_id': str(uuid4())})
    assert rejected.error_message == 'CONFIG_REQUIRED'
    assert '渠道尚未启用' in rejected.summary
    assert github.await_count == 2
    connections.assert_not_called()

    settings.agent_reach_platforms = ''
    listed = await handler.execute_reach(executor, dict(task='账号', action='list_connections'))
    assert listed.status == 'empty'
    store.list.assert_called_once_with()
