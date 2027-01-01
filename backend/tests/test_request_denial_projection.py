"""User-visible terminal receipts for requests stopped before dispatch."""
import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from services.model_tool_offer import ConsumedTools
from services.handlers.chat.execution_engine import _execute_tools, _build_replay_context
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.outcome_builder import build_content_parts
from tests.test_consumed_dispatch import paired, sampling_session
from tests.test_content_objects import run_content_loop
from tests.test_request_action_limit import route, call


async def setup(monkeypatch):
    r, p, h, q, _ = await route(monkeypatch, '只看列名，不要分析数据，不要生成文件。', 'read')
    p.execution_context = replace(p.execution_context, feature_flags={
        **p.execution_context.feature_flags, 'file_workspace_enabled': True, 'sandbox_enabled': True})
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    r.wait_for_command = asyncio.Event().wait
    return r, p, h, q


async def batch(case, calls, blocks, sink):
    r, p, h, q = case
    from services.tools import build_legacy_catalog
    search = build_legacy_catalog().require('file_search').to_schema()['function']
    await _execute_tools(runtime=r, prepared=p, handler=h, request=q, blocks=blocks,
                         calls=calls, model_offer=ConsumedTools(functions={'file_search': search}),
                         turn=0, turn_text='', next_model_round=1,
                         previewed_call_ids=set(), cancellation_event=r.cancellation_event, sink=sink)


async def test_actual_request_rejected_without_preview(monkeypatch):
    r, p, h, q = await setup(monkeypatch)
    wire = []
    p.model_gateway = sampling_session([('bad', 'file_delete', {'files':['private-path']})], wire, 'default')
    sink = CollectingExecutionSink()
    sink.on_block = AsyncMock(wraps=sink.on_block)
    try:
        _, blocks, _ = await run_content_loop(r, p, h, q, None, sink=sink)
    finally:
        await p.model_gateway.close()
    assert 'file_delete' not in {t['function']['name'] for t in wire[0]['tools']}
    receipts = paired(p.messages)
    assert len(receipts) == 1 and 'REQUEST_ACTION_RESTRICTED' in str(receipts)
    h._execute_tool_calls.assert_not_awaited()
    assert not any(c.args[0].get('status') == 'running' for c in sink.on_block.await_args_list)
    step, = [b for b in blocks if b['type'] == 'tool_step']
    assert step['execution_status'] == 'not_started'
    assert step['tool_call_id'] in receipts and step['status'] == 'error'
    assert '未执行' in step['output'] and 'private-path' not in str(step)
    assert step in sink.blocks


async def test_repeated_rejections_and_history(monkeypatch):
    case = await setup(monkeypatch)
    r, p, h, q = case
    blocks, sink = [], CollectingExecutionSink()
    for i in range(13):
        await batch(case, [call('file_delete', {'files':['private']}, f'a{i}')], blocks, sink)
        if i == 5:
            payload = _build_replay_context(p.messages, blocks, 0)
            blocks = payload['content_blocks']
            r.checkpoint_base = json.loads(json.dumps(r.checkpoint_base))
            sink = CollectingExecutionSink()
    await batch(case, [call('code_execute', {'code':'secret'}, 'b')], blocks, sink)
    ids = [m['tool_call_id'] for m in p.messages if m['role'] == 'tool']
    assert ids == [f'a{i}' for i in range(13)]+['b']
    assert len(blocks) == 2 and '13' in blocks[0]['output']
    assert blocks == sink.blocks
    history = build_content_parts(blocks, fallback_text='')
    assert all(x.execution_status == 'not_started' for x in history)
    assert [x.tool_call_id for x in history] == ['a0', 'b']
    assert all(x.status == 'error' and '未执行' in x.output and not x.input and not x.code for x in history)
    assert 'secret' not in str(history) and 'private' not in str(history)
    h._execute_tool_calls.assert_not_awaited()


async def test_actor_terminal_only_persists_once_and_replays(monkeypatch):
    from services.handlers.chat.actor_sink import ActorWebSink
    from tests.test_chat_actor_sink import _DB, _delivery, _DeliveryStore, _WebSocket

    case = await setup(monkeypatch)
    db, ws, store = _DB([]), _WebSocket(), _DeliveryStore()
    sink = ActorWebSink(db, _delivery(), asyncio.Event(), ws, store)
    await sink.start()
    blocks = []
    await batch(case, [call('file_delete', {'files':['private']}, str(i)) for i in range(13)]
                + [call('code_execute', {'code':'secret'}, 'c')], blocks, sink)
    assert case[2].db.reads == ['conversations']
    receipts = paired(case[1].messages)
    assert list(receipts) == [str(i) for i in range(13)] + ['c']
    assert all('REQUEST_ACTION_RESTRICTED' in str(value) for value in receipts.values())
    # The public denial must agree across live events, replay and storage.
    # A group must not inherit a single call's source, inputs or diagnostics.
    public = [dict(type='tool_step', tool_name=name, tool_call_id=key, status='error',
                   execution_status='not_started', error_category='access',
                   business_facts=dict(dispatch='not_started', business_status='not_started',
                                       submission_state='not_dispatched', coverage='unknown'))
              for name, key in [('file_delete', '0'), ('code_execute', 'c')]]
    assert [{k: v for k, v in block.items() if k != 'output'} for block in blocks] == public
    assert '13' in blocks[0]['output'] and all('未执行' in block['output'] for block in blocks)
    assert [data['block'] for kind, data in store.events if kind == 'content_block_add'] == public
    await sink.on_block_update(blocks[0])
    await sink.flush_progress()
    replay = public + [public[0]]
    assert [data['block'] for kind, data in store.events if kind == 'content_block_add'] == replay
    assert [msg['payload']['block'] for *_, msg in ws.messages if msg['type'] == 'content_block_add'] == replay
    assert db.calls[-1][1]['p_accumulated_blocks'].obj == store.snapshots[-1][1] == public
    assert all(value not in str((ws.messages, store.events, blocks)) for value in ('secret', 'private'))
    case[2]._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('boundary', ['success', 'other_error', 'permission', 'version', 'workspace', 'legacy', 'input'])
async def test_public_feedback_does_not_cross_boundary(monkeypatch, boundary):
    case = await setup(monkeypatch)
    r, p, h, q = case
    blocks, sink = [], CollectingExecutionSink()
    await batch(case, [call('file_delete', {}, 'first')], blocks, sink)
    if boundary in ('success', 'other_error'):
        blocks.append(dict(type='tool_step', tool_call_id='business', tool_name='file_delete',
                           status='completed' if boundary == 'success' else 'error', output='real'))
    elif boundary == 'permission':
        p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset({'file_delete'}))
    elif boundary == 'input':
        q.context_anchor.base_revision += 1
    elif boundary == 'workspace':
        from services.tools.resource_access import ResourceAccessBoundary
        p.execution_context = replace(p.execution_context, resource_access=ResourceAccessBoundary().as_dict())
    elif boundary == 'version':
        p.execution_context = replace(p.execution_context, resource_versions={'file':'v2'})
    else:
        r.checkpoint_base.pop('_request_denials', None)
    await batch(case, [call('file_delete', {}, 'last')], blocks, sink)
    assert [b['tool_call_id'] for b in blocks if b.get('output') != 'real'] == ['first', 'last']
    if boundary in ('success', 'other_error'):
        assert blocks[1]['output'] == 'real'


async def test_controls_and_revoked_access_never_expose_private_calls(monkeypatch):
    case = await setup(monkeypatch)
    r, p, h, q = case
    p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset({'file_search'}))
    blocks, sink = [], CollectingExecutionSink()
    names = ('save_task_text', 'update_task_plan', 'get_conversation_context', 'file_delete', 'invented')
    await batch(case, [call(name, {'secret':'private'}, str(i)) for i, name in enumerate(names)], blocks, sink)
    assert not blocks and not sink.blocks
    assert len(paired(p.messages)) == len(names)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('failed', [True, False])
async def test_preview_terminal_and_mixed_dispatch(monkeypatch, failed, tmp_path):
    case = await setup(monkeypatch)
    r, p, h, q = case
    sink = CollectingExecutionSink()
    blocks = [dict(type='tool_step', tool_name='code_execute', tool_call_id='bad',
                   status='running', input='secret', code='secret')]
    from tests.test_chat_tool_loop import workspace_search_fixture
    search = await workspace_search_fixture(p, tmp_path, monkeypatch, 'sample')

    async def run(calls, *args, **kwargs):
        ok, = calls
        assert ok['id'] == 'good'
        output = '定位失败' if failed else search.summary
        return [(ok, output if failed else search, failed, output)]
    h._execute_tool_calls.side_effect = run
    await batch(case, [call('code_execute', {'code':'secret'}, 'bad'),
                      call('file_search', {'keyword':'sample'}, 'good')], blocks, sink)
    assert len(paired(p.messages)) == 2
    h._execute_tool_calls.assert_awaited_once()
    assert [(b['tool_call_id'], b['status']) for b in blocks] == [('bad', 'error'), ('good', 'error' if failed else 'completed')]
    assert blocks[1]['output'] == ('定位失败' if failed else search.summary)
    assert '未执行' in blocks[0]['output'] and 'secret' not in str(sink.blocks)


async def test_revocation_after_sampling_and_new_grant(monkeypatch):
    case = await setup(monkeypatch)
    r, p, h, q = case
    blocks, sink = [], CollectingExecutionSink()
    for i, active in enumerate((True, False, True)):
        h.db.conversation['user_id'] = q.user_id if active else 'different-owner'
        await batch(case, [call('file_delete', {'files':['private']}, str(i))], blocks, sink)
    assert [b['tool_call_id'] for b in blocks] == ['0', '2']
    assert 'private' not in str(blocks)
    assert len([m for m in p.messages if m['role'] == 'tool']) == 3
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('status', ['completed', 'error'])
async def test_in_place_completion_before_next_denial(monkeypatch, status):
    case = await setup(monkeypatch)
    search = dict(type='tool_step', tool_name='file_search', tool_call_id='search', status='running')
    blocks, sink = [search], CollectingExecutionSink()
    for i, count in enumerate((3, 4, 6)):
        calls = [call('file_delete', {}, f'{i}-{j}') for j in range(count)]
        if i == 1:
            calls.append(call('code_execute', {}, 'code'))
        await batch(case, calls, blocks, sink)
        if i == 0:
            search.update(status=status, output='real')
    assert [b['tool_call_id'] for b in blocks] == ['search', '0-0', '1-0', 'code']
    assert blocks[0]['output'] == 'real'
    assert '3 次' in blocks[1]['output'] and '10 次' in blocks[2]['output']
    messages = case[1].messages
    requested = [c['id'] for m in messages for c in m.get('tool_calls', [])]
    assert len(set(requested)) == 14
    assert requested == [m['tool_call_id'] for m in messages if m['role'] == 'tool']
