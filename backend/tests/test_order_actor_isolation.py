"""Offline actor scheduling regression. Only the provider and persistence are fakes."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from config.default_classification_rules import DEFAULT_ORDER_RULES
from core import database
from services.adapters.types import StreamChunk
from services.conversation_worker import ConversationWorker
from services.kuaimai.erp_unified_query import UnifiedQueryEngine
from services.kuaimai.order_classifier import OrderClassifier
from services.model_gateway import ModelCallRequest, ModelGateway, ModelGatewayTimeoutError
from tests.test_conversation_worker import _DB, _Execution
from tests.test_erp_order_scope import BASE, ROWS


def clients(monkeypatch):
    sync, asynchronous = MagicMock(), MagicMock()
    monkeypatch.setattr(database, '_local_db_client', sync)
    monkeypatch.setattr(database, '_async_db_client', asynchronous)
    monkeypatch.setattr(OrderClassifier, '_cache', {'a': (DEFAULT_ORDER_RULES, time.time()+300)})
    return sync, asynchronous


async def summary(db, org='a'):
    return await UnifiedQueryEngine(db, org).execute(
        'order', 'summary', BASE, order_scope='valid', query_type='summary',
    )


@pytest.mark.parametrize('delay,ready,thread_control', [
    (0, False, False), (.42, True, False), (.42, False, False), (.42, False, True),
])
async def test_order_does_not_freeze_actor(monkeypatch, delay, ready, thread_control):
    sync, asynchronous = clients(monkeypatch)
    reading, entered, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    marks, output, ticks = {}, [], []
    clock = time.monotonic

    def blocking():
        entered.set()
        time.sleep(delay)
        return SimpleNamespace(data=ROWS)

    async def cooperative():
        entered.set()
        if thread_control:
            # Reference only. Never send a real client or asyncio.Event to the thread.
            await asyncio.to_thread(time.sleep, delay)
        else:
            await asyncio.sleep(delay)
        return SimpleNamespace(data=ROWS)

    sync.rpc.return_value.execute.side_effect = blocking
    asynchronous.rpc.return_value.execute = cooperative

    async def stream(**kwargs):
        yield StreamChunk(content='')
        reading.set()
        await entered.wait()
        if not ready:
            await asyncio.sleep(.035)
        for _ in range(14):
            yield StreamChunk(content='x')
            await asyncio.sleep(.035)

    adapter = SimpleNamespace(stream_chat=stream, close=AsyncMock(), supports_google_search=False)
    gateway = ModelGateway(adapter_factory=lambda *a, **kw: adapter, max_concurrency=2,
                           event_publisher=SimpleNamespace(publish=lambda event: None))

    class Execution(_Execution):
        async def execute_claim(self, claim):
            key = claim.conversation_id
            if key == 'video':
                session = gateway.open_chat(ModelCallRequest(
                    model_id='fake', task_id=key, budget=SimpleNamespace(remaining=4),
                    idle_timeout=.3,
                ))
                try:
                    async for chunk in session.stream_chat(messages=[]):
                        if chunk.content:
                            output.append(clock())
                except ModelGatewayTimeoutError:
                    marks['timeout'] = session.last_result.partial_output
                finally:
                    await session.close()
                    finished.set()
            elif key == 'order':
                marks['start'] = clock()
                marks['result'] = await summary(sync)
                marks['end'] = clock()
            else:
                marks[key] = clock()
            return {'outcome': 'committed'}

    worker = ConversationWorker(_DB(), Execution())
    runner = asyncio.create_task(worker.start())
    try:
        async with asyncio.timeout(3):
            await worker.wake('video')
            await reading.wait()
            ticks.append(clock())
            await worker.wake('order')
            await entered.wait()
            await worker.wake('new')
            while 'end' not in marks or not finished.is_set() or 'new' not in marks:
                await asyncio.sleep(.015)
                ticks.append(clock())
    finally:
        await worker.stop()
        await runner
        await gateway.close()
    assert marks['result'].data[0]['doc_count'] == 10
    progress = sum(marks['start'] < t < marks['end'] for t in output)
    gap = max(b-a for a,b in zip(ticks, ticks[1:]))
    print(f'{delay=} {ready=} {thread_control=} {progress=} {gap=:.3f} partial_timeout={marks.get("timeout")}')
    assert 'timeout' not in marks
    assert len(output) == 14
    if delay:
        assert progress >= 2
        assert marks['new'] < marks['end']
        assert gap < .3


async def test_slow_order_spans_scan_renewal_and_pause(monkeypatch):
    from services.conversation_execution import ConversationExecutionService, GenerationClaim
    from tests.test_conversation_execution import _FakeDB, _SuccessExecutor, _PausingExecutor, _claimed
    from tests.test_conversation_worker import _row

    sync, peer = clients(monkeypatch)
    entered = asyncio.Event()
    control = _FakeDB()
    control.queue('commit_generation_turn', {'outcome': 'committed'})

    async def slow():
        entered.set()
        await asyncio.sleep(5.4)
        return SimpleNamespace(data=ROWS)

    peer.rpc.return_value.execute = slow

    class Order(_SuccessExecutor):
        async def execute(self, task, claim, cancellation_event):
            result = await summary(sync)
            assert result.data[0]['doc_count'] == 10
            return await super().execute(task, claim, cancellation_event)

    service = ConversationExecutionService(control, Order(), renew_interval_seconds=5)
    claim = GenerationClaim.from_rpc(_claimed(), 'conv-1', 'serial')
    db, execution = _DB(), _Execution()
    worker = ConversationWorker(db, execution)
    runner = asyncio.create_task(worker.start())
    order = asyncio.create_task(service.execute_claim(claim))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        db.rows = [_row('other', 'other')]
        pause_db = _FakeDB()
        pause_db.queue('pause_generation_turn_owned', {'outcome': 'paused'})
        pause = ConversationExecutionService(pause_db, _PausingExecutor())
        pause_db.task.update(id='pause-task', conversation_id='pause-conv')
        pause_claim = GenerationClaim.from_rpc(
            dict(_claimed(), task_id='pause-task', execution_token='pause-token'), 'pause-conv', 'serial')
        assert (await pause.execute_claim(pause_claim))['outcome'] == 'paused'
        assert not order.done()
        await asyncio.wait_for(execution.started.wait(), 3)
        db.rows = []
        assert not order.done()
        assert (await order)['outcome'] == 'committed'
        assert [name for name, _ in control.calls] == ['renew_generation_lease', 'commit_generation_turn']
        assert control.calls[1][1]['p_credits_cost'] == 3
    finally:
        await worker.stop()
        await runner
        if not order.done():
            order.cancel()
            await asyncio.gather(order, return_exceptions=True)


def rules_query(client):
    return (client.table.return_value.select.return_value.eq.return_value.eq.return_value
            .eq.return_value.is_.return_value.order.return_value.order.return_value)


async def test_cold_load_invalidation_and_org_isolation(monkeypatch):
    sync, peer = clients(monkeypatch)
    OrderClassifier.invalidate_cache()
    entered, release = asyncio.Event(), asyncio.Event()
    old = [{'rule_name': 'old'}]
    fresh = [{'rule_name': 'new'}]

    async def read():
        if not entered.is_set():
            entered.set()
            await release.wait()
            return SimpleNamespace(data=old)
        return SimpleNamespace(data=fresh)

    rules_query(peer).execute = read
    first = asyncio.create_task(OrderClassifier.load_for_stats(sync, 'a'))
    await asyncio.wait_for(entered.wait(), 1)
    OrderClassifier.invalidate_cache('a')
    second = await OrderClassifier.load_for_stats(sync, 'a')
    release.set()
    assert (await first).rules == second.rules == fresh
    assert OrderClassifier.for_org(sync, 'a').rules == fresh
    rules_query(peer).execute = AsyncMock(return_value=SimpleNamespace(data=old))
    assert (await OrderClassifier.load_for_stats(sync, 'b')).rules == old
    assert OrderClassifier.for_org(sync, 'a').rules == fresh
    sync.table.assert_not_called()


async def test_scoped_database_is_never_unwrapped(monkeypatch):
    from core.db_scope import ScopedDatabaseClient
    sync, peer = clients(monkeypatch)
    bound = ScopedDatabaseClient(sync, MagicMock())
    bound._cursor = MagicMock()
    assert database.active_async_peer(bound) is None
    assert database.active_async_peer(MagicMock()) is None
    assert database.active_async_peer(sync) is peer


async def test_async_compare_keeps_org_and_period(monkeypatch):
    sync, peer = clients(monkeypatch)
    peer.rpc.return_value.execute = AsyncMock(return_value=SimpleNamespace(data=ROWS))
    result = await UnifiedQueryEngine(sync, 'a').execute(
        'order', 'summary', BASE, order_scope='valid', query_type='compare', compare_range='wow')
    assert result.data[0]['current_doc_count'] == result.data[0]['prev_doc_count'] == 10
    current, previous = [call.args[1] for call in peer.rpc.call_args_list]
    assert current['p_org_id'] == previous['p_org_id'] == 'a'
    assert current['p_start'] != previous['p_start']
    sync.rpc.assert_not_called()


@pytest.mark.parametrize('step_timeout', [.05, 2])
async def test_trade_plan_obeys_step_deadline(monkeypatch, step_timeout):
    from services.agent.erp_agent import ERPAgent
    sync, peer = clients(monkeypatch)
    agent = ERPAgent(sync, 'user', 'conversation', 'a', step_timeout_sec=step_timeout)
    agent._push_thinking = AsyncMock()
    agent._llm_extract = AsyncMock(return_value=([('trade', {
        'doc_type': 'order', 'order_scope': 'valid', 'query_type': 'summary',
        'time_range': '2026-10-15 ~ 2026-10-15',
    })], None, 'parallel'))
    plan = await agent._extract_plan('查询昨天订单数量')
    released = asyncio.Event()

    async def slow():
        try:
            await asyncio.sleep(.15)
            return SimpleNamespace(data=ROWS)
        finally:
            released.set()

    peer.rpc.return_value.execute = slow
    [(domain, result)] = await agent._execute_plan(plan, '查询昨天订单数量', time.monotonic()+8)
    assert domain == 'trade' and released.is_set(), result
    assert peer.rpc.call_args.args[1]['p_org_id'] == 'a'
    assert peer.rpc.call_count == 1
    if step_timeout < .15:
        assert isinstance(result, TimeoutError)
    else:
        assert result.data[0]['doc_count'] == 10


async def test_loss_of_ownership_discards_late_order_result(monkeypatch):
    from services.conversation_execution import ConversationExecutionService, GenerationClaim
    from tests.test_conversation_execution import _FakeDB, _claimed
    sync, peer = clients(monkeypatch)
    control = _FakeDB()
    control.queue('renew_generation_lease', {'outcome': 'ownership_lost'})
    returned = asyncio.Event()

    async def late():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Simulate a backend that completes just as cancellation arrives.
            returned.set()
            return SimpleNamespace(data=ROWS)

    peer.rpc.return_value.execute = late

    class Order:
        async def execute(self, task, claim, cancellation_event):
            from services.conversation_execution import GenerationOutcome
            result = await summary(sync)
            return GenerationOutcome(result_content=result.data, usage={}, credits_cost=0)

    service = ConversationExecutionService(control, Order(), renew_interval_seconds=.05)
    claim = GenerationClaim.from_rpc(_claimed(), 'conv-1', 'serial')
    outcome = await asyncio.wait_for(service.execute_claim(claim), 2)
    assert returned.is_set()
    assert outcome == {'outcome': 'ownership_lost'}
    assert [name for name, _ in control.calls] == ['renew_generation_lease']


async def test_provider_idle_after_empty_event_still_times_out():
    calls = []

    async def stream(**kwargs):
        calls.append('stream')
        yield StreamChunk(content='')
        await asyncio.sleep(.42)
        yield StreamChunk(content='late')

    adapter = SimpleNamespace(stream_chat=stream, close=AsyncMock(), supports_google_search=False)
    gateway = ModelGateway(adapter_factory=lambda *a, **kw: adapter,
                           event_publisher=SimpleNamespace(publish=lambda event: None))
    session = gateway.open_chat(ModelCallRequest(
        model_id='fake', task_id='idle', budget=SimpleNamespace(remaining=4), idle_timeout=.3,
    ))
    visible = []
    try:
        with pytest.raises(ModelGatewayTimeoutError):
            async for chunk in session.stream_chat(messages=[]):
                if chunk.content:
                    visible.append(chunk.content)
        assert session.last_result.partial_output
        assert calls == ['stream']
        assert not visible
    finally:
        await session.close()
        await gateway.close()
