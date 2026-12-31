"""Like acknowledgements never establish the resulting remote state."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from services.agent.agent_reach import handler
from services.agent.agent_reach.contracts import ReachResult
from services.tools import build_legacy_catalog
from tests.test_catalog_usage_24 import context, lookup


@pytest.fixture
def like(monkeypatch):
    settings = SimpleNamespace(agent_reach_enabled=True, agent_reach_platforms='twitter',
                               agent_reach_timeout_seconds=10, agent_reach_bin_dir='',
                               agent_reach_media_staging_dir='', agent_reach_write_actions='twitter:set_like')
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    executor = SimpleNamespace(execution_budget=None, db=SimpleNamespace(pool=None),
                               user_id=str(uuid4()), org_id=str(uuid4()))
    args = dict(task='设置点赞', platform='twitter', action='set_like', liked=False,
                url='https://x.com/i/status/123', connection_id=str(uuid4()))
    store = Mock()
    store.load.return_value = {'account_id': 'demo', 'credential_version': 1}
    store.reserve.return_value = ('op', None)
    monkeypatch.setattr(handler, 'Connections', lambda *_: store)
    monkeypatch.setattr(handler, 'current_dispatch_call_id', lambda: 'call')
    send = AsyncMock()
    monkeypatch.setattr(handler, 'write', send)
    return executor, args, store, send


@pytest.mark.asyncio
@pytest.mark.parametrize('liked', [True, False])
@pytest.mark.parametrize('echo', [True, False])
async def test_like_acceptance_and_old_receipt_replay(like, liked, echo):
    executor, args, store, send = like
    args['liked'] = liked
    receipt = dict(action='set_like', target=args['url'])
    if echo:
        receipt['liked'] = liked
    send.return_value = ReachResult('twitter', 'test', receipt=receipt.copy())
    first = await handler.execute_reach(executor, args)
    store.settle.assert_called_once_with('op', 'succeeded', receipt)
    store.reserve.return_value = ('op', dict(state='succeeded', receipt=receipt.copy()))
    replay = await handler.execute_reach(executor, args)
    send.assert_awaited_once()
    for result in (first, replay):
        assert result.status == 'success' and result.metadata['receipt'] == receipt
        assert ('目标：点赞' if liked else '目标：取消点赞') in result.summary
        assert '已受理' in result.summary and '最终状态未核实' in result.summary
        assert '不要重发' in result.summary


@pytest.mark.asyncio
@pytest.mark.parametrize('replay', [True, False])
@pytest.mark.parametrize('damage', [None, {}, {'liked': True}, {'liked': 0}, {'target': 'other'}])
async def test_bad_like_receipt_stays_uncertain(like, replay, damage):
    executor, args, store, send = like
    receipt = dict(action='set_like', target=args['url']) | damage if damage else damage
    if replay:
        store.reserve.return_value = ('op', dict(state='succeeded', receipt=receipt))
    else:
        send.return_value = ReachResult('twitter', 'test', receipt=receipt)
    result = await handler.execute_reach(executor, args)
    assert result.metadata['submission_state'] == 'uncertain'
    code = 'TOOL_PREVIOUS_UNCERTAIN' if replay else 'TOOL_OUTCOME_UNKNOWN'
    assert result.metadata['public_error_code'] == code
    assert ('此前' in result.summary) is replay
    assert not result.metadata['retryable']
    assert result.status == 'error' and '已受理' not in result.summary
    if not replay:
        store.settle.assert_called_once_with('op', 'uncertain', {})
    store.reserve.return_value = ('op', dict(state='uncertain', receipt={}))
    repeated = await handler.execute_reach(executor, args)
    assert repeated.status == 'error' and not repeated.metadata['retryable']
    assert repeated.metadata['public_error_code'] == 'TOOL_PREVIOUS_UNCERTAIN'
    assert '此前' in repeated.summary
    assert send.await_count == (0 if replay else 1)


def test_like_guide_distinguishes_target_from_observation():
    ctx = context(feature_flags={'agent_reach_enabled': True})
    page = lookup(build_legacy_catalog(), 'agent_reach', 'set_like', ctx=ctx)
    assert '受理' in page['description'] and '最终状态未核实' in page['description']
