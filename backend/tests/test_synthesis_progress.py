"""14d 隔离回放。历史记录只保留提议与局部结果，以下为重建输入。"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from services.agent import stop_policy as policy


def batch(messages, blocks, *receipts):
    calls = []
    messages.append(dict(role='assistant', content='', tool_calls=calls))
    for name, output, status in receipts:
        key = str(len(messages))
        calls.append(dict(id=key, type='function', function=dict(name=name, arguments='{}')))
        message = dict(role='tool', tool_call_id=key, content=output)
        step = dict(type='tool_step', tool_call_id=key, tool_name=name, status=status, output=output)
        if status == 'not_started':
            step.update(status='error', execution_status=status)
        if name in ('file_search', 'file_analyze') and status == 'completed':
            message.update(_workspace_sources={'list': ['fixture']}, _workspace_requires_boundary=True)
            step.update(_workspace_sources=message['_workspace_sources'])
        messages.append(message)
        blocks.append(step)


async def capture(messages, blocks):
    calls = []

    async def stream_chat(**kwargs):
        calls.append(kwargs)
        yield SimpleNamespace(content='mock')

    before = deepcopy((messages, blocks))
    await policy.synthesize_wrap_up(adapter=SimpleNamespace(stream_chat=stream_chat),
                                    messages=messages, content_blocks=blocks,
                                    emit_payloads=[dict(kind='file', name='unsafe title')])
    assert len(calls) == 1 and calls[0]['tools'] is None and not calls[0]['enable_builtin_tools']
    assert before == (messages, blocks)
    wire = calls[0]['messages']
    assert "unsafe title" not in str([m for m in wire if m["role"] == "system"])
    return wire


FIND = ('file_search', '测试合同.txt', 'completed')
DENIED = ('file_analyze', 'RESOURCE_TYPE_UNSUPPORTED', 'not_started')
DISCOVER = ('find_available_tools', 'no_match', 'completed')
ERP = ('erp_agent', 'error', 'error')
CODE = ('code_execute', 'TOOL_NOT_OFFERED', 'not_started')
TASKS = ('manage_scheduled_task', '任务列表为空', 'completed')


@pytest.mark.asyncio
@pytest.mark.parametrize('request_text,rounds', [
    ('帮我找一下合同', [[FIND], [CODE, DENIED]] + [[DISCOVER]] * 4 + [[FIND, FIND]]),
    ('查一下合同，顺便算125乘8', [[DISCOVER]] + [[ERP]] * 4 +
     [[('erp_agent', '1000', 'completed')], [FIND], [CODE, DENIED], [TASKS]] + [[ERP]] * 5),
    ('列出我的定时任务，再帮我找合同', [[TASKS], [DISCOVER], [FIND], [DENIED], [DISCOVER], [DISCOVER], [DENIED]]),
    ('查一下合同，再修改之前那张图片的背景，先不实际生成',
     [[DISCOVER, ('list_conversation_images', '图片列表为空', 'completed')], [DISCOVER, FIND], [CODE, DENIED], [DENIED]]),
    ('只帮我定位合同，不要分析内容', [[FIND]]),
])
async def test_history_five(request_text, rounds):
    messages, blocks = [dict(role='user', content=request_text)], []
    for receipts in rounds:
        batch(messages, blocks, *receipts)
    wire = await capture(messages, blocks)
    assert wire[:-1] == messages
    assert FIND[1] not in wire[-1]['content']
    if any(DENIED in r for r in rounds):
        assert 'not_started' in wire[-1]['content']


@pytest.mark.asyncio
@pytest.mark.parametrize('receipt', [
    DISCOVER, FIND, DENIED, ('file_analyze', '读取失败', 'error'),
    ('file_analyze', '受理情况未知', 'uncertain'),
    ('file_analyze', 'v1 日期 品类 销售金额', 'completed'),
    ('file_analyze', '月计300、400，合计700', 'completed'),
])
async def test_p8_two_turns(receipt):
    messages = [dict(role='user', content='只读取这个表格的列名，不要分析数据，不要生成文件')]
    blocks = []
    for _ in range(14):
        batch(messages, blocks, DISCOVER)
    prior = receipt[1].startswith('v1')
    if prior:
        batch(messages, blocks, receipt)
    messages.extend([dict(role='assistant', content=receipt[1] if prior else '未读取到任何列名'),
                     dict(role='user', content='现在请按月份和品类汇总销售金额，直接在聊天中展示结果，不要生成文件')])
    blocks = []
    if receipt != DISCOVER and not prior:
        batch(messages, blocks, receipt)
    for _ in range(27):
        batch(messages, blocks, DISCOVER)
    wire = await capture(messages, blocks)
    assert wire[:-1] == messages
    assert receipt[1] not in wire[-1]['content']


def test_mixed_status_and_safe_failure():
    blocks = []
    batch([], blocks, FIND, DENIED, ('x', 'secret', 'uncertain'), ERP)
    assert DENIED[1] in policy.build_synthesis_context(blocks)
    result = policy.fallback_progress(blocks)
    assert '未启动' in result and '未知' in result and '完成' in result
    assert 'secret' not in result and FIND[1] not in result


@pytest.mark.asyncio
@pytest.mark.parametrize('early', [True, False])
async def test_p8_checkpoint_to_budget_delivery(early):
    from unittest.mock import AsyncMock
    from services.handlers.chat.execution_engine import _apply_budget_stop, _build_replay_context
    from services.handlers.chat.stream_session import StreamTotals

    messages, blocks = [dict(role='user', content='只看列名')], []
    for _ in range(14):
        batch(messages, blocks, DISCOVER)
    messages.extend([dict(role='assistant', content='未读取到任何列名'),
                     dict(role='user', content='按月汇总，不要导出')])
    blocks = []
    for _ in range(27):
        batch(messages, blocks, DISCOVER)
    checkpoint = _build_replay_context(messages, blocks, 27)
    requests = []

    async def stream_chat(**kwargs):
        requests.append(kwargs)
        yield SimpleNamespace(content='隔离正文')

    prepared = SimpleNamespace(model_gateway=SimpleNamespace(stream_chat=stream_chat),
                               messages=checkpoint['messages'],
                               budget=SimpleNamespace(stop_reason='' if early else 'max_turns'),
                               progress_stop_reason='无新增结果' if early else '')
    sink, totals = SimpleNamespace(on_block=AsyncMock()), StreamTotals()
    await _apply_budget_stop(prepared, totals, checkpoint['content_blocks'], sink)
    assert len(requests) == 1 and requests[0]['tools'] is None
    assert requests[0]['messages'][:-1] == messages
    from services.handlers.context_compressor import estimate_tokens
    print(f'P8: early={early} projected={estimate_tokens(messages)} synthesis={estimate_tokens(requests[0]["messages"])}')
    assert checkpoint['content_blocks'][:-1] == blocks
    assert sink.on_block.await_args.args[0]['text'] == totals.text == '隔离正文'


@pytest.mark.asyncio
async def test_scope_rechecked_after_slimming_and_steering():
    from services.tools.resource_access import project_workspace_receipts

    messages = [dict(role='user', content='历史')] * 5 + [dict(role='user', content='原请求')]
    blocks = []
    batch(messages, blocks, FIND, TASKS)
    for i in range(5):
        messages.append(dict(role='user', content=f'补充 {i}'))
        batch(messages, blocks, DISCOVER)
    wire = await capture(messages, blocks)
    assert wire[1:-1] == messages[5:]
    revoked, _ = project_workspace_receipts(None, wire, [], wire=True)
    assert FIND[1] not in str(revoked) and '_workspace_sources' not in str(revoked)
    assert TASKS[1] in str(revoked)


def test_handler_return_does_not_override_business_failure():
    result = policy.fallback_progress([
        dict(type='tool_step', status='error', execution_status='succeeded'),
        dict(type='tool_step', status='error', execution_status='failed'),
        dict(type='tool_step', status='error', execution_status='uncertain'),
    ])
    assert '返回异常' in result and '执行失败' in result and '结果未知' in result
    assert '完成' not in result


@pytest.mark.asyncio
async def test_wrap_up_keeps_budgeted_large_receipts_without_reinserting_raw_blocks():
    from services.handlers.context_compressor import enforce_tool_budget, estimate_tokens

    messages, blocks = [dict(role='user', content='汇总')], []
    for _ in range(8):
        batch(messages, blocks, ('report', 'v1' + '大' * 8000, 'completed'))
    batch(messages, blocks, TASKS)
    batch(messages, blocks, DENIED)
    original = estimate_tokens(messages)
    enforce_tool_budget(messages, 6000)
    projected = estimate_tokens(messages)
    wire = await capture(messages, blocks)
    assert wire[:-1] == messages
    assert estimate_tokens(wire) < original and estimate_tokens(wire) - projected < 256
    print(f'large: {original=} {projected=} synthesis={estimate_tokens(wire)}')
