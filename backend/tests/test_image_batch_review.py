"""Saved draft approval integration, isolated inputs and real receipt store."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
import pytest

from services.handlers.chat_tool_mixin import ChatToolMixin
from services.task_execution import image_batch as batch
from services.task_execution.contracts import TaskError
from services import tool_confirmation_receipts as receipts
from tests.test_tool_confirmation_receipts_postgres import (
    case, approvals, store, change_db, continuation_db, children_db, operation_db, task_db,
    composition_db, ecom_db, isolated_db,
)


@pytest.mark.parametrize('choice', [True, False])
async def test_batch_window_postgres(monkeypatch, case, choice):
    facts, scope = case
    request = SimpleNamespace(**scope, message_id=str(uuid4()))
    handler = ChatToolMixin()
    handler.org_id = None
    handler._actor_execution_token = facts['token']
    async def send(task_id, user_id, message, **kwargs):
        data = message['payload']
        assert data['tool_name'] == 'generate_image'
        assert list(data['arguments']) == ['方案 2', '方案 4']
        assert (task_id, user_id) == (request.task_id, request.user_id)
        key = data['tool_call_id']
        assert receipts.confirmation_receipt(**scope, tool_call_id=key, approved=choice)['status'] == 'recorded'
        assert receipts.confirmation_receipt(**scope, tool_call_id=key, approved=not choice)['status'] == 'conflict'
    monkeypatch.setattr('services.handlers.chat_tool_mixin.ws_manager.send_to_task_or_user', send)
    assert await batch.request_confirmation(handler, request, 'd'*64, '共2张',
                                             {'方案 2':'二','方案 4':'四'}, 12) is choice


def test_distinct_source_no_paths():
    ref = dict(message_id='first', content_index=0, workspace_path='hidden.png')
    assert batch._label(ref) != batch._label(dict(ref, message_id='second'))
    assert 'hidden' not in batch._label(ref)


@pytest.mark.parametrize('failure', ['reject','changed','timeout','missing','price','approved'])
async def test_six_items_once(monkeypatch, failure):
    import json
    from services.task_execution import user_changes
    from services.handlers.chat_image_request import validate_single_image_request
    from services.task_execution.reducer import digest
    ids = [str(i) for i in range(1,7)]
    slots = {}
    selected = list(range(1,7))
    proof = dict(artifact_id='art', owner_task_id='parent', message_sha256='a'*64, object_key='saved',
                 revision=2, event_id='event', proposed_items=selected, tool='generate_image')
    ledger = {'items':[proof], 'bindings':slots}
    runtime = SimpleNamespace(task_id='parent', checkpoint_base={'_media_decisions_v1':ledger},
                              task_execution_state=SimpleNamespace(artifacts=[]))
    operations = SimpleNamespace(runtime=runtime, bindings={})
    request = SimpleNamespace(user_id='u', conversation_id='c')
    calls = []
    for key in ids:
        args = dict(prompt='原稿'+key, mode='image_to_image')
        slots[key] = dict(item_index=int(key), artifact_id='art', revision=2, object_key='saved',tool='generate_image')
        item = dict(arguments_sha256=digest(args), normalized=args, resolved=[
            dict(message_id='source', content_index=1, workspace_path='secret.png', content_sha256='f'*64)])
        operations.bindings[key] = SimpleNamespace(arguments_sha256=digest(args), planning_artifact_id=key)
        runtime.task_execution_state.artifacts.append(SimpleNamespace(id=key, inline_text=json.dumps(item)))
        calls.append(dict(name='generate_image', id=key))
    event = SimpleNamespace(delivered=True, event_id='event', message_sha256='a'*64)
    monkeypatch.setattr(user_changes, 'turn_events', lambda _: [event])
    monkeypatch.setattr(batch, 'input_guard', lambda _: lambda: None)
    monkeypatch.setattr('core.config.get_settings', lambda: SimpleNamespace(chat_image_max_requests=6,chat_image_max_credits=300))
    async def respond(handler, request, binding, title, display, timeout):
        assert '共 6 张' in title and len(display)==6 and 'secret.png' not in str(display)
        assert 'approved_items' not in proof
        if failure == 'timeout':
            raise TimeoutError
        if failure == 'changed':
            slots['4']['revision'] = 3
        if failure == 'price':
            monkeypatch.setattr('services.handlers.chat_image_request.validate_single_image_request',
                lambda *a: {**validate_single_image_request(*a), 'estimated_credits': 41})
        return failure != 'reject'
    review = AsyncMock(side_effect=respond)
    monkeypatch.setattr(batch, 'request_confirmation', review)
    if failure == 'missing':
        calls.pop()
    async def run():
        await batch.confirm(None, request, runtime, calls, operations, set(ids), None)
    if failure == 'approved':
        await run()
        assert proof['approved_items'] == selected
        for key in ids:
            batch.require_approval(operations, key)
        operations.batch_approval['1']['expires'] = 0
        with pytest.raises(TaskError):
            batch.require_approval(operations, '1')
    else:
        with pytest.raises((TaskError, TimeoutError)):
            await run()
        assert 'approved_items' not in proof and not hasattr(operations, 'batch_approval')
    assert review.await_count == int(failure != 'missing')
