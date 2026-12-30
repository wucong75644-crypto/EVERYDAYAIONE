"""A repeated input is not evidence that a saved draft is the latest reply."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from schemas.media_parts import TextPart
from services.handlers.chat.content_tools import bind_image_selection
from services.task_execution import request_resolution as rr
from services.task_execution.request_catalog import bind_regeneration


def setup():
    def row(turn, digest):
        return dict(message_id=str(uuid4()), task_id=str(uuid4()), root_task_id=str(uuid4()),
                    source_sha256=digest * 64, turn_number=turn, task_status='completed',
                    text_excerpt='请做两个方案', images=[])
    now, new, other, old = row(4, 'b'), row(3, 'a'), row(2, 'c'), row(1, 'a')
    now['text_excerpt'] = '第二个方案生成图片'
    snapshot = dict(input_message_id=now['message_id'], requests=[now, new, other, old],
                    version=1, catalog_version=2)
    runtime = SimpleNamespace(chat_input_facts={'message_id': now['message_id']},
                              checkpoint_base={rr.CONTEXT: snapshot}, task_content_groups=[])
    state = SimpleNamespace(artifacts=[])
    for name, source in (('old', old), ('new', new)):
        state.artifacts.append(SimpleNamespace(id=name, source_task_id=source['task_id']))
        runtime.task_content_groups.append(dict(artifact_id=name, revision=1, title='同名方案',
            creation_task_id=source['task_id'], root_task_id=source['root_task_id'], items=[]))
    return runtime, state, SimpleNamespace(content=[TextPart(text=now['text_excerpt'])])


async def bind(runtime, *, operation='regenerate', legacy=False, records=None):
    snapshot = rr.context(runtime)
    _, new, *_, old = snapshot['requests']
    query = MagicMock()
    query.table.return_value = query.select.return_value = query.eq.return_value = query.in_.return_value = query
    if records is None:
        records = [] if operation == 'send' else [dict(id=new['task_id'], original=None if legacy else old['message_id'])]
    query.execute = AsyncMock(return_value=SimpleNamespace(data=records))
    await bind_regeneration(query, snapshot, dict(user_id='u', conversation_id='c', org_id='o'))
    query.eq.assert_any_call("request_params->>'operation'", 'regenerate')
    query.eq.assert_any_call('user_id', 'u')
    query.eq.assert_any_call('conversation_id', 'c')
    query.eq.assert_any_call('org_id', 'o')


def select(runtime, request, state, name):
    return bind_image_selection(runtime, request, state, dict(artifact_id=name, item_index=2, revision=1))


@pytest.mark.parametrize('legacy', [True, False])
@pytest.mark.parametrize('saved', [False, True])
async def test_regenerated_draft_does_not_borrow_previous_version(legacy, saved):
    runtime, state, request = setup()
    if not saved:
        runtime.task_content_groups.pop()
        state.artifacts.pop()
    await bind(runtime, legacy=legacy)
    view = rr.native_context(runtime)
    assert view['saved_groups'][0]['superseded_by_regeneration']
    assert '无法核实' in view['instruction']
    with pytest.raises(ValueError, match='CONTENT_REGENERATED_SOURCE_AMBIGUOUS'):
        select(runtime, request, state, 'old')
    if saved:
        assert 'superseded_by_regeneration' not in view['saved_groups'][1]
        assert select(runtime, request, state, 'new')[0]['item_index'] == 2


async def test_plain_resend_does_not_supersede_and_exact_quote_preserves_access():
    runtime, state, request = setup()
    await bind(runtime, operation='send')
    assert select(runtime, request, state, 'old')[0]['artifact_id'] == 'old'
    await bind(runtime)
    request.content = [TextPart(text='还是这个', quote=dict(source_message_id=uuid4(),
        source_content_index=0, start=0, end=1, excerpt='稿', source_sha256='a'*64, source_artifact_id='old'))]
    assert select(runtime, request, state, 'old')[0]['artifact_id'] == 'old'


@pytest.mark.parametrize('intervening', [False, True])
@pytest.mark.parametrize('branch', ['chain', 'sibling', 'cycle'])
async def test_repeated_regeneration_preserves_lineage_across_turns(intervening, branch):
    runtime, state, request = setup()
    snapshot = rr.context(runtime)
    now, latest, middle, first = snapshot['requests']
    middle['source_sha256'] = first['source_sha256']
    independent = dict(first, message_id=str(uuid4()), task_id=str(uuid4()))
    sibling = dict(first, message_id=str(uuid4()), task_id=str(uuid4()))
    snapshot['requests'] = [now, latest, independent, sibling, middle, first]
    if intervening:
        snapshot['requests'].insert(1, dict(first, message_id=str(uuid4()), task_id=str(uuid4()),
                                            source_sha256='x'*64, text_excerpt='谢谢'))
    records = [
        dict(id=latest['task_id'], original=(first if branch == 'sibling' else middle)['message_id']),
        dict(id=middle['task_id'], original=first['message_id']),
        dict(id=sibling['task_id'], original=middle['message_id']),
    ]
    if branch == 'cycle':
        records.append(dict(id=first['task_id'], original=middle['message_id']))
    await bind(runtime, records=records)
    assert set(snapshot['regenerated_source_tasks']) == {first['task_id'], middle['task_id'], sibling['task_id']}
    with pytest.raises(ValueError, match='CONTENT_REGENERATED_SOURCE_AMBIGUOUS'):
        select(runtime, request, state, 'old')
    assert select(runtime, request, state, 'new')[0]['artifact_id'] == 'new'
    state.artifacts.append(SimpleNamespace(id='resend', source_task_id=independent['task_id']))
    assert select(runtime, request, state, 'resend')[0]['artifact_id'] == 'resend'
