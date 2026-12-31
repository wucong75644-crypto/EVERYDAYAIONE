"""Model proposal -> canonical saved body -> delivery -> next-turn source."""
import copy
import json
from dataclasses import replace

import pytest

from services.adapters.types import StreamChunk
from services.conversation_commands import SafePoint
from services.handlers.chat.outcome_builder import build_content_parts
from services.handlers.chat_context.history_outcomes import project_completed_assistant
from services.task_execution import content_objects as co
from services.task_execution.content_delivery import KEY, pending_response, stage_response
from tests.test_content_objects import case, document as legacy_document, model_save_chunk, run_content_loop, ref
from services.task_execution.content_blocks import assign_document, render_plan


def document():
    value = legacy_document()
    value.pop("notes", None)
    for item in value["items"]:
        item["blocks"] = [{"title": "完整内容", "text": item.pop("body")}]
    return value


@pytest.mark.asyncio
async def test_explicit_intro_saves_displays_and_reuses_every_body_once():
    saved = []
    async def checkpoint(point, payload):
        saved.append((point, copy.deepcopy(payload)))
        return {'outcome': 'saved'}
    r, p, h, q = case(checkpoint)
    draft = document()
    intro = '下面是三条完整提示词。'
    async def stream(**kwargs):
        yield StreamChunk(content=intro)
        yield model_save_chunk(draft)
    from services.agent.observability.chat_lifecycle import capture_chat_lifecycle
    timings = []
    with capture_chat_lifecycle(timings):
        _, blocks, totals = await run_content_loop(r, p, h, q, stream)
    assert {'content.proposal_saved', 'content.registration.end', 'content.published'} <= {row['phase'] for row in timings}
    parts = build_content_parts(blocks, fallback_text=totals.text)
    part, = [p for p in parts if getattr(p, 'content_artifact_id', None)]
    canonical = co.render(assign_document(co.ContentDocument.model_validate(draft).model_copy(
        update={'text_format': 'markdown_complete_v1'}), 'expected'))
    assert part.text == canonical and totals.text == intro + canonical
    assert all(canonical.count(item['blocks'][0]['text']) == 1 for item in draft['items'])
    row, = co.catalog(r.task_execution_state)
    assert part.content_artifact_id == row['artifact_id']
    for i, item in enumerate(draft['items'], 1):
        native, _ = co.compile_input(r.task_execution_state, 'generate_image', {},
            {**ref(row, i), 'block_ids': [b['block_id'] for b in row['items'][i-1]['blocks']]})
        assert native['prompt'] == item['blocks'][0]['text']
        assert native['references'] == [{'message_id': 'original', 'content_index': 1, 'role': '原产品'}]
    proposed = next(value for point, value in saved if point == SafePoint.BEFORE_TOOL)
    assert proposed[KEY]['text'] == intro
    assert not any(m.get('tool_calls') for m in proposed['messages'])
    assert saved[-1][1][KEY]['phase'] == 'committed'
    history = project_completed_assistant([part.model_dump(mode='json')])
    assert '已登记并展示正文' in history and row['artifact_id'] in history
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('thinking_on_repair', [False, True])
async def test_intro_stays_separate_without_forcing_a_second_authoring_call(thinking_on_repair):
    r, p, h, q = case()
    draft, rounds = document(), []
    intro = '下面是三条完整提示词。'
    async def stream(**kwargs):
        rounds.append(kwargs)
        if thinking_on_repair:
            yield StreamChunk(thinking_content='核对原文。')
        yield StreamChunk(content=intro)
        yield model_save_chunk(draft)
    _, blocks, totals = await run_content_loop(r, p, h, q, stream)
    assert len(rounds) == 1 and len(co.catalog(r.task_execution_state)) == 1
    assert all(any(item['blocks'][0]['text'] in b.get('text', '') for b in blocks) for item in draft['items'])
    assert not any(b.get('content_incomplete') for b in blocks)
    assert len([b for b in blocks if b.get('type') == 'text']) == 2
    assert totals.text.count(intro) == 1
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_prose_after_failed_save_cannot_complete_delivery_even_without_task_state():
    r, p, h, q = case()
    rounds = 0
    async def stream(**kwargs):
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            yield StreamChunk(content='五条提示词已经保存。')
            invalid = document()
            del invalid['items'][0]['blocks'][0]['text']
            yield model_save_chunk(invalid)
        else:
            yield StreamChunk(content='已完成，直接使用即可。')
    _, blocks, totals = await run_content_loop(r, p, h, q, stream)
    assert rounds == 2 and not co.catalog(r.task_execution_state)
    assert blocks[-1]['content_incomplete'] is True
    parts = build_content_parts(blocks, fallback_text=totals.text)
    history = project_completed_assistant([x.model_dump(mode='json') for x in parts])
    assert '正文未完整交付' in history
    assert '已登记并展示正文' not in history


@pytest.mark.asyncio
async def test_saved_proposal_recovers_without_resampling_or_unpaired_history():
    r, p, h, q = case()
    from services.handlers.chat.execution_engine import _build_replay_context
    call = {'id': 'stable-save', 'name': co.SAVE, 'arguments': json.dumps({'document': document()})}
    await stage_response(r, q, p, [], 0, 0, '', [call], 'tool_calls', _build_replay_context)
    original = copy.deepcopy(p.messages)
    fresh_r, fresh_p, fresh_h, _ = case()
    fresh_r.task_bootstrap = r.task_bootstrap
    fresh_r.task_id, fresh_r.conversation_id, fresh_r.turn_id = r.task_id, r.conversation_id, r.turn_id
    fresh_r.checkpoint_base = json.loads(json.dumps(r.checkpoint_base))
    fresh_p.messages = original
    fresh_p.execution_context = p.execution_context
    r, p, h = fresh_r, fresh_p, fresh_h
    async def no_model(**kwargs):
        pytest.fail('Pure pending registration must resume through current validators')
        yield
    _, blocks, _ = await run_content_loop(r, p, h, q, no_model)
    assert co.catalog(r.task_execution_state) and blocks[-1]['content_artifact_id']
    assert p.messages[:len(original)] == original
    assert r.checkpoint_base[KEY]['phase'] == 'committed'
    assert pending_response(r, q) is None
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_input_and_business_batch_are_never_automatically_replayed():
    from types import SimpleNamespace
    from services.handlers.chat.execution_engine import _build_replay_context
    r, p, h, q = case()
    call = {'id': 'save', 'name': co.SAVE, 'arguments': json.dumps({'document': document()})}
    await stage_response(r, q, p, [], 0, 0, '', [call], None, _build_replay_context)
    changed = replace(q, context_anchor=SimpleNamespace(input_message_id='new', base_revision=1))
    assert pending_response(r, changed) is None
    assert r.checkpoint_base[KEY]['phase'] == 'superseded'
    await stage_response(r, q, p, [], 0, 0, '', [call, {'id': 'business', 'name': 'generate_image', 'arguments': '{}'}], None, _build_replay_context)
    assert pending_response(r, q) is None
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_actual_actor_events_match_the_frontend_replay_fixture():
    from pathlib import Path
    from services.handlers.chat.actor_sink import ActorWebSink
    from tests.test_chat_actor_sink import _DB, _WebSocket, _delivery, _DeliveryStore
    fixture = json.loads((Path(__file__).parent / 'fixtures/content_delivery_wire.json').read_text())
    r, p, h, q = case()
    events = _DeliveryStore()
    sink = ActorWebSink(_DB([]), _delivery(), r.cancellation_event, _WebSocket(), delivery_store=events)
    await sink.start()
    from services.handlers.chat.execution_engine import _build_replay_context
    old_call = {'id': 'legacy-durable', 'name': co.SAVE, 'arguments': json.dumps({'document': fixture['proposal']})}
    await stage_response(r, q, p, [], 0, 0, fixture['proposal']['display_prefix'], [old_call], 'tool_calls', _build_replay_context)
    r.checkpoint_base[KEY]['version'] = 1
    async def no_model(**kwargs):
        pytest.fail('Durable legacy proposals must replay without a model call')
        yield
    _, blocks, _ = await run_content_loop(r, p, h, q, no_model, sink=sink)
    observed = []
    for event, payload in events.events:
        if event == 'message_chunk' or (event == 'content_block_add' and payload['block'].get('content_artifact_id')):
            value = copy.deepcopy(payload)
            if event == 'content_block_add':
                value['block']['content_artifact_id'] = 'canonical-artifact'
            observed.append({'event_type': event, 'payload': value, 'delivery_seq': len(observed) + 1})
    assert observed == fixture['events']
    assert sink._text == blocks[-1]['text']
    assert sink._blocks[-1]['text'] == blocks[-1]['text']
    assert len([b for b in sink._blocks if b.get('type') == 'text']) == 1
    part, = build_content_parts(blocks, fallback_text='')
    assert part.text == fixture['events'][-1]['payload']['block']['text']


@pytest.mark.asyncio
@pytest.mark.parametrize('after_confirmed_save', [False, True])
async def test_journal_and_artifact_follow_the_existing_checkpoint_commit_fence(after_confirmed_save):
    from services.conversation_commands import CommandType, ConversationCommand
    from services.conversation_state import ConversationPauseRequested
    async def checkpoint(point, payload):
        if point == SafePoint.AFTER_TOOL:
            if not after_confirmed_save:
                raise RuntimeError('checkpoint rejected')
            r.push(ConversationCommand('pause', CommandType.PAUSE, r.conversation_id, r.task_id, r.turn_id))
        return {'outcome': 'saved'}
    r, p, h, q = case(checkpoint)
    original = copy.deepcopy(p.messages)
    async def stream(**kwargs):
        yield model_save_chunk(document())
    error = ConversationPauseRequested if after_confirmed_save else RuntimeError
    with pytest.raises(error):
        await run_content_loop(r, p, h, q, stream)
    if after_confirmed_save:
        assert co.catalog(r.task_execution_state)
        assert r.checkpoint_base[KEY]['phase'] == 'committed'
        assert r.checkpoint_base['content_blocks'][-1]['content_artifact_id']
        assert len([m for m in p.messages if m.get('tool_call_id')]) == 1
    else:
        assert not co.catalog(r.task_execution_state)
        assert r.checkpoint_base[KEY]['phase'] == 'proposed'
        assert p.messages == original or all(not m.get('tool_calls') for m in p.messages)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_input_after_rejected_draft_does_not_inherit_old_visible_constraint():
    from types import SimpleNamespace
    from services.handlers.chat.execution_engine import _build_replay_context
    from services.task_execution.content_delivery import finish_response
    r, p, h, q = case()
    call = {'id': 'old-save', 'name': co.SAVE, 'arguments': json.dumps({'document': document()})}
    await stage_response(r, q, p, [], 0, 0, '旧的可见原文', [call], None, _build_replay_context)
    finish_response(r, None, {'ok': False, 'code': co.DRAFT_CONFLICT}, request=q)
    # Authenticated subsequent input, not a model-provided substitute.
    changed = replace(q, context_anchor=SimpleNamespace(input_message_id='new-input', base_revision=1))
    new_draft = document()
    new_call = {**call, 'id': 'new-save', 'arguments': json.dumps({'document': new_draft})}
    await stage_response(r, changed, p, [], 1, 1, '', [new_call], None, _build_replay_context)
    assert 'visible_draft' not in r.checkpoint_base[KEY]
    proposal = pending_response(r, changed)
    assert proposal and proposal['calls'][0]['id'] == 'new-save'
    assert pending_response(r, q) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('flags', [{}, {'continue_execution': False}])
async def test_text_only_new_content_mistake_gets_specific_repair_without_execution_grant(flags):
    from tests.test_task_execution_model_bridge import call
    from tests.test_model_directed_loop import execute
    r, p, h, q = case()
    await execute(r, p, h, q, [call(co.SAVE, {'document': document(), 'new_content': True, **flags}, 'invalid-new')])
    failure = json.loads(p.messages[-1]['content'])
    assert failure['ok'] is False
    assert failure['recovery']['action'] == 'repair_arguments'
    assert 'new_content=true' not in failure['message']
    assert 'continue_execution=true' not in failure['message']
    assert not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


def test_legacy_execution_marker_is_private_and_still_validated():
    import jsonschema
    parameters = co.save_parameters()
    invalid = {'document': document(), 'new_content': True}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(invalid, parameters)
    jsonschema.validate({'document': document()}, parameters)
    for marker in (None, True):
        legacy = {'document': document(), 'new_content': marker, 'continue_execution': True}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(legacy, parameters)
        assert co.SaveContent.model_validate(legacy).model_dump()['new_content'] is marker
    revision = {'base': {'artifact_id': 'saved', 'item_index': 1},
                'updates': [{'item_index': 1, 'item': {'body': '修订正文'}}], 'continue_execution': True}
    jsonschema.validate(revision, parameters)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**revision, 'new_content': True}, parameters)
    with pytest.raises(ValueError, match='CONTENT_NEW_SOURCE_INVALID'):
        co.SaveContent.model_validate(invalid)


@pytest.mark.parametrize('projection', [{'first_delivery': True}, {}, {'saved_text_available': True}])
def test_ordinary_draft_never_advertises_internal_execution_marker(projection):
    from services.handlers.chat.content_tools import model_tools, ordinary_draft_tools

    tool, = ordinary_draft_tools(model_tools([co.save_schema(None)], **projection))
    assert 'new_content' not in json.dumps(tool)
    fields = tool['function']['parameters']['properties']
    assert {'text', 'document', 'continue_execution'} <= fields.keys()
    if projection.get('saved_text_available'):
        assert {'base', 'updates', 'message_source'} <= fields.keys()


@pytest.mark.asyncio
async def test_new_group_from_existing_draft_preserves_both_without_execution():
    from schemas.message import TextPart
    from tests.test_content_objects import registered, execute, call

    r, p, h, q, prior = await registered()
    q = replace(q, content=[TextPart(text='参考之前的再给我两个方案')])
    draft = {'items': [{'blocks': [{'text': text, 'purpose': 'input'}]}
                       for text in ('第一份新稿', '第二份新稿')]}
    block, = await execute(r, p, h, q, [call(co.SAVE, {
        'document': draft, 'continue_execution': False,
    }, 'new-group')])
    assert block['content_delivery_final'] and '第二份新稿' in block['text']
    state = r.task_execution_state
    new, = [row for row in co.catalog(state) if row['artifact_id'] != prior['artifact_id']]
    assert co.compile_input(state, 'generate_image', {}, ref(new, 2))[0]['prompt'] == '第二份新稿'
    assert 'ORIGINAL-2' in co.compile_input(state, 'generate_image', {}, ref(prior, 2))[0]['prompt']
    h._execute_tool_calls.assert_not_awaited()
