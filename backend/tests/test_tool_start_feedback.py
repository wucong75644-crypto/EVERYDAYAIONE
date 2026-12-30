import asyncio
import pytest

from services.handlers.chat import tool_loop
from services.tools import ToolDispatcher, ToolRegistry, build_legacy_catalog
from services.tools.execution import ToolExecutionService
from services.tools.policy import ToolCall
from tests.test_tool_policy import context


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['missing', 'success', 'failure', 'instant'])
async def test_dispatch_feedback(mode):
    name = 'knowledge_read'
    spec = build_legacy_catalog().require(name)
    scope = context(feature_flags={'knowledge_refs_present': True})
    block = tool_loop.build_running_step(dict(id='same', name=name))
    assert block['execution_status'] == 'not_started'
    events = []
    notified = asyncio.Event()

    class Sink:
        async def on_block_update(self, step):
            assert step['tool_call_id'] == 'same'
            assert not step.get('execution_status')
            events.append('running')
            notified.set()

    async def handler(args):
        events.append('entered')
        if mode != 'instant':
            await asyncio.wait_for(notified.wait(), 2)
        if mode == 'failure':
            raise ValueError('failed after entry')
        return 'ok'

    dispatcher = ToolDispatcher({} if mode == 'missing' else {('legacy', spec.handler_key): handler})
    service = ToolExecutionService(ToolRegistry([spec]), dispatcher)
    call = ToolCall('same', name, dict(root_handle='root', item_handles=['file']))
    from services.handlers.chat_tool_mixin import ChatToolMixin
    from services.handlers.chat_tool_result_mixin import ToolResultContext
    from unittest.mock import AsyncMock, Mock

    chat = ChatToolMixin()
    chat._emit_tool_audit = Mock()
    chat._execution_sink = AsyncMock()
    chat._execution_sink.on_block_update.side_effect = lambda step: events.append(step)
    ctx = ToolResultContext('t', 'c', 'm', 'u', name, 'same', 1, {}, 1)

    async def execute():
        result = await service.execute(call, scope)
        await chat._process_tool_result(dict(id='same', name=name), result, ctx)
        return result

    result = await tool_loop.with_start_feedback(execute(), [block], Sink())
    terminal = events.pop()
    assert terminal['status'] == ('error' if mode in ('missing', 'failure') else 'completed')
    assert bool(terminal.get('execution_status')) == (mode == 'missing')
    assert events == ([] if mode == 'missing' else ['entered', 'running'])
    assert result.execution.handler_started == (mode != 'missing')
    assert (result.status == 'success') == (mode in ('success', 'instant'))
    tool_loop._complete_tool_step([block], 'same', mode in ('missing', 'failure'), 'result', None,
                                  not_started=not result.execution.handler_started)
    assert bool(block.get('execution_status')) == (mode == 'missing')
