"""Ordinary, ungranted follow-up through actual draft storage and model selectors."""
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from schemas.media_parts import ImagePart
from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat import execution_engine as engine
from services.skills.selection import SkillSelection
from services.task_execution import content_objects as co, direct_loop, request_resolution as rr
from services.task_execution.contracts import TaskState
from services.task_execution.followup import FollowupRestart
from services.task_execution.image_reference_catalog import for_runtime
from services.task_execution.request_window import chat_input
from services.task_execution.user_changes import UserChange, UserChanges
from services.tools import build_legacy_catalog
from tests.test_chat_input_facts import fresh_host, install_image_acceptance, isolate_workflow_db
from tests.test_skill_runtime import Source, item
from tests.tool_runtime_support import IdentityDB, sampled_attempt


@pytest.mark.asyncio
@pytest.mark.parametrize('first_saved, selection, custom', [
    (True, 'input', False), (False, 'input', False), (True, 'input', True),
    (True, 'display', False), (True, 'overview', False), (True, 'recover', True),
    (True, 'automatic', False), (True, 'automatic', True), (False, 'automatic', False),
    (True, 'shared', False), (True, 'regenerated', True),
])
async def test_reference_five_then_second(monkeypatch, first_saved, selection, custom):
    skill = item('reference-image-prompts', revision='v5', tools=(), model_selectable=False)
    body = (Path(__file__).resolve().parents[2] / 'examples/skills/catalog/platform/reference-image-prompts/v5/SKILL.md').read_text().split('---\n', 2)[2]
    if custom:
        skill = item('custom-bag-photo', revision='v3', tools=(), model_selectable=False)
        body = '以当前商品为主体，提供保持材质和外形的摄影方案。'
    source = Source([skill], body=body)
    monkeypatch.setattr('services.skills.runtime_source.ActorSkillSource', lambda *_: source)
    marker = body if custom else '本方法负责输出提示词。用户随后要求执行已有方案时'
    await exercise_reference_chain(monkeypatch, skill, marker, first_saved, selection,
                                   direct_pair=selection == 'regenerated')
    source.load.assert_awaited_once()


async def exercise_reference_chain(monkeypatch, skill, marker, first_saved, selection, *, published=None, accept_image=None, direct_pair=False, markdown=None, evaluator=None):
    from core.config import get_settings as current_settings
    settings = current_settings().model_copy(update=dict(chat_image_async_enabled=True, intent_router_enabled=False,
        skill_catalog_enabled=True, skill_runtime_enabled=True, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    shared_prompt = '统一使用柔和侧光，禁止变形。'
    shared_display = '仅展示：参考图分析。'
    history = []
    states = []
    transcript = []
    requests = (('按参考图生成两个方案', '第二个方案生成图片') if direct_pair else
                ('按参考图给我一个方案', '生成五个方案', '第二个方案生成图片'))
    if evaluator:
        assert published and direct_pair and first_saved and selection == 'automatic' and not markdown
        requests = (evaluator.plan_request, requests[-1])
    target_count = 2 if direct_pair else 5
    for turn, text in enumerate(requests, 1):
        r, p, h, q, row = fresh_host(text)
        row.update(turn_number=turn, images=[])
        if evaluator:
            evaluator.prepare(p)
        p.messages[1:1] = deepcopy(transcript)
        if turn == 1:
            q = replace(q, selected_skill=SkillSelection(skill_id=skill.skill_key, revision=skill.revision))
            original = dict(message_id=row['message_id'], content_index=1)
            q = replace(q, content=[*q.content, ImagePart(url='https://invalid/bag.png', workspace_path='bag.png')])
            row['images'] = [dict(name='bag.png', reference=original)]
            identity = r.task_bootstrap
            if published is not None:
                identity = replace(identity, actor_user_id=published.actor, conversation_id=published.conversation,
                    execution_identity=identity.execution_identity.model_copy(
                        update={'workspace_owner_id': str(published.actor)}))
        if turn > 1 or published is not None:
            r.task_bootstrap = replace(r.task_bootstrap, actor_user_id=identity.actor_user_id,
                                       conversation_id=identity.conversation_id, execution_identity=identity.execution_identity)
            r.conversation_id = str(identity.conversation_id)
            q = replace(q, user_id=str(identity.actor_user_id), conversation_id=r.conversation_id)
            p.execution_context = replace(p.execution_context, actor_user_id=q.user_id,
                workspace_owner_id=q.user_id, conversation_id=r.conversation_id)
            h.db = IdentityDB(q.user_id, None)
        if published is not None:
            h.db.pool = published.pool
        if states:
            prior = states[-1]
            r.task_followup_candidate = dict(state=prior.model_dump(mode='json'), checkpoint=checkpoint,
                message=text, input_message_id=row['message_id'], execution_window_version=1,
                source_owner_task_id=str(prior.root_task_id), source_sha256='a' * 64)
            if turn == len(requests) and len(states) > 1:
                r.task_content_groups = [first_group]
        if selection == 'regenerated' and turn == 2:
            # The regenerated answer has the same titles, but no saved content.
            older = history[0]
            newer = dict(older, task_id=str(uuid4()), root_task_id=str(uuid4()),
                         message_id=str(uuid4()), task_status='completed', turn_number=2)
            history.insert(0, newer)
            row['turn_number'] = 3
            p.messages[-1:-1] = [dict(role='user', content=requests[0]),
                                 dict(role='assistant', content='方案1：海边。方案2：山间。')]
            rr.context(r)['regenerated_source_tasks'] = [older['task_id']]
        revision = 2 * (row['turn_number'] - 1)
        q = replace(q, context_anchor=type(q.context_anchor)(input_message_id=row['message_id'], base_revision=revision))
        rr.context(r).update(requests=[row, *history], context_revision=revision)
        r.chat_input_facts = chat_input(r, q, p.execution_context)
        assert rr.ordinary_chat(r) and not getattr(r, 'image_selection', None)
        view = rr.model_context(r)
        catalog = for_runtime(r)
        p.core_tools.append(build_legacy_catalog().require('generate_image').to_schema())
        p.stream_kwargs = {}
        monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
        isolate_workflow_db(monkeypatch, q)
        if turn == len(requests):
            break
        handle, = view['image_reference_catalog']
        material = dict(reference=dict(image_ref=handle['image_ref']), role='原产品', usage='input')
        items = [dict(title=f'方案{i}', blocks=[dict(purpose='display', text=f'## 方案{i}'), dict(purpose='input', text=f'第{turn}轮第{i}稿，原产品结构不变，明亮摄影棚。')],
                      materials=[material]) for i in range(1, 2 if turn == 1 and not direct_pair else target_count + 1)]
        seen = []
        attempts = []
        plain_reply = turn == 1 and not first_saved or turn == 2 and selection in {'overview', 'recover'}

        reply = '方案一，原产品置于摄影棚内。' if turn == 1 else '|序号|方向|\n|---|---|\n|1|白底|\n|2|窗边|\n|3|户外|\n|4|书桌|\n|5|商店|'

        async def model(**kwargs):
            assert (marker in str(kwargs['messages'])) == (turn == 1)
            functions = {t['function']['name']: t['function'] for t in kwargs['tools']}
            attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
            attempts.append(list(functions))
            if markdown == 'invalid' or (markdown == 'repair' and len(attempts) == 1):
                output = '\n\n'.join(block['text'] for plan in items for block in plan['blocks'])
                yield StreamChunk(attempt_context=attempt, content=output, finish_reason='tool_calls',
                    tool_calls=[ToolCallDelta(index=0, id='bad', name=co.SAVE, arguments_delta='{"document":{}}')])
                return
            if markdown == 'never':
                output = '\n\n'.join(block['text'] for plan in items for block in plan['blocks'])
                yield StreamChunk(attempt_context=attempt, content=output, finish_reason='stop')
                return
            if plain_reply:
                yield StreamChunk(attempt_context=attempt, content=reply, finish_reason='stop')
                return
            if seen:
                yield StreamChunk(attempt_context=attempt, content='已完成', finish_reason='stop')
                return
            fields = functions[co.SAVE]['parameters']['properties']
            assert handle['image_ref'] in str(kwargs['messages']) + str(fields)
            if 'shared_input' in fields:
                args = dict(shared_input=dict(image_ref=handle['image_ref'], role='原产品'),
                            document=dict(shared_blocks=[dict(purpose='display', text='参考图判断：帆布袋。')],
                                items=[dict(blocks=plan['blocks']) for plan in items]))
            else:
                args = dict(document=dict(title=text, items=items))
                if turn == 2 and selection == 'shared':
                    args['document']['shared_blocks'] = [
                        dict(purpose='display', text=shared_display),
                        dict(purpose='input', text=shared_prompt),
                    ]
            seen.append(args)
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id=f'save{turn}', name=co.SAVE, arguments_delta=json.dumps(args))])
        if evaluator:
            evaluator.attach(monkeypatch, original, marker)
        p.adapter.stream_chat = evaluator.stream("plan") if evaluator else model
        result = await engine.execute_chat(handler=h, request=q, runtime=r)
        if markdown:
            assert {co.SAVE, 'generate_image', 'read_conversation_text', 'file_search'} <= set(attempts[0])
            assert 'web_search' not in attempts[0]
            visible = '\n'.join(block['text'] for block in result.content_blocks if block['type'] == 'text')
            if markdown in {'never', 'invalid'}:
                assert not r.task_execution_state
                h._execute_tool_calls.assert_not_awaited()
                assert items[1]['blocks'][1]['text'] in visible
                assert (co.SAVE_FAILED_TEXT in visible) == (markdown == 'invalid')
                assert len(attempts) == (3 if markdown == 'invalid' else 1)
                transcript.extend([dict(role='user', content=text), dict(role='assistant', content=visible)])
                history.insert(0, row)
                continue
            assert co.SAVE_FAILED_TEXT not in visible
            assert len(attempts) == (2 if markdown == 'repair' else 1)
        history.insert(0, row)
        h._execute_tool_calls.assert_not_awaited()
        if plain_reply:
            transcript.extend([dict(role='user', content=text), dict(role='assistant', content=reply)])
            assert not r.task_execution_state
            continue
        if evaluator:
            evaluator.verify_first(r, result, transcript)
        else:
            assert seen
        assert r.task_execution_state and co.objects(r.task_execution_state), p.messages[-1]
        checkpoint = {**r.checkpoint_base, "messages": p.messages}
        states.append(r.task_execution_state)
        if turn == 1:
            first_group, = rr.groups(r)
    if markdown in {'never', 'invalid'}:
        assert not view['saved_groups']
        return await _recover_overview(monkeypatch, r, p, h, q, view, None, original,
            prior_prompt=items[1]['blocks'][1]['text'], accept_image=accept_image)
    if selection in {'overview', 'recover'}:
        selected, = view['saved_groups']
        assert len(selected['items']) == 1
        assert selected['source_request']['turn_number'] == 1
        if selection == 'recover':
            await _recover_overview(monkeypatch, r, p, h, q, view, selected, original)
            return
    else:
        selected, = [group for group in view['saved_groups'] if len(group['items']) == target_count]
        if evaluator:
            evaluator.group_ref = selected["content_ref"]
        if not evaluator:
            reference = catalog.decode(dict(content_ref=selected['content_ref'], item_index=2))
        assert rr.check_image_execution(r, q) is None
        if not evaluator:
            native, _ = co.compile_input(states[-1], 'generate_image', {}, reference)
            expected = items[1]['blocks'][1]['text']
            if selection == 'shared':
                expected = shared_prompt + '\n\n' + expected
            assert native['prompt'] == expected
            assert native['references'] == [{**original, 'role': '原产品'}]
    r.task_followup_adopt = AsyncMock(return_value=dict(outcome='saved', delivery_context=dict(input_kind='agent_task_followup')))

    proposed = []

    async def generate(**kwargs):
        tools = {t['function']['name']: t['function'] for t in kwargs['tools']}
        assert selected['content_ref'] in str(kwargs['messages'])
        assert 'content_source' in tools['generate_image']['parameters']['properties']
        wire = str(kwargs['messages']) + str(tools)
        assert '新格式图片执行须显式填写block_ids' not in wire
        assert '方案自身有purpose=input板块时可省略block_ids' in wire
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        if proposed and (selection != 'review' or len(proposed) > 2):
            yield StreamChunk(attempt_context=attempt, content='尚未执行。', finish_reason='stop')
            return
        args = dict(content_source=dict(content_ref=selected['content_ref'], item_index=2))
        if selection == 'review':
            from services.task_execution.item_confirmation import PROPOSAL_GUIDANCE
            assert PROPOSAL_GUIDANCE in tools['generate_image']['description']
            if proposed:
                assert PROPOSAL_GUIDANCE in str(kwargs['messages'])
            source, = tools['generate_image']['parameters']['properties']['confirmation_proposal']['enum']
            if proposed:
                args['confirmation_proposal'] = source if len(proposed) == 2 else 'input_expired'
            if len(proposed) == 2:
                assert 'not_dispatched' in str(kwargs['messages'])
        if selection not in {'automatic', 'shared', 'review'}:
            # The overview never registered five items. Try an invalid second item on the old draft.
            target = selected['items'][0 if selection == 'overview' else 1]
            purpose = 'display' if selection == 'display' else 'input'
            args['content_source']['block_ids'] = [
                block['block_id'] for block in target['blocks'] if block['purpose'] == purpose]
        proposed.append(args)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id=f'generate{len(proposed)}' if selection == 'review' else 'generate', name='generate_image',
                          arguments_delta=json.dumps(args))])
    p.adapter.stream_chat = evaluator.stream("choose") if evaluator else generate
    try:
        await engine.execute_chat(handler=h, request=q, runtime=r)
    except FollowupRestart:
        pass
    if selection in {'display', 'overview', 'regenerated'}:
        r.task_followup_adopt.assert_not_awaited()
        h._execute_tool_calls.assert_not_awaited()
        assert 'not_dispatched' in str(p.messages)
        return
    assert r.task_followup_adopt.await_count, str([m['content'] for m in p.messages if m.get('role')=='tool'])[:1000]
    r.task_followup_adopt.assert_awaited_once()
    h._execute_tool_calls.assert_not_awaited()

    if evaluator:
        reference = catalog.decode(evaluator.selection(selected))
        native, _ = co.compile_input(states[-1], 'generate_image', {}, reference)
        expected = native['prompt']
    saved = r.task_followup_adopt.await_args.args[2]
    r.task_execution_state = TaskState.model_validate(saved['_task_execution'])
    # Simulate only the isolated RPC receipt and the followup event it appends (407).
    change = UserChange(event_id=uuid4(), owner_task_id=r.task_id, message=text,
                        message_sha256=saved['_task_followup']['input_sha256'])
    r.task_user_changes = UserChanges(root_task_id=prior.root_task_id, items=(change,))
    saved['_task_user_changes'] = r.task_user_changes.model_dump(mode='json')
    r._steer_messages.append(text)
    r.checkpoint_base = saved
    r.task_followup_candidate = None
    direct_loop.restore_plan(r, saved)
    p.messages = deepcopy(saved['messages'])
    if accept_image is None:
        install_image_acceptance(monkeypatch, r, h)
    else:
        accept_image(r, h, q, original)

    async def finish(**kwargs):
        yield StreamChunk(attempt_context=sampled_attempt(kwargs['tools'], kwargs.get('tool_choice')),
                          content='已受理', finish_reason='stop')
    p.adapter.stream_chat = finish
    r._replay_checkpoint_callback = AsyncMock(return_value={'outcome':'saved'})
    await engine.execute_chat(handler=h, request=replace(q, replay_context=saved), runtime=r)
    if selection == 'review':
        assert len(proposed) == 3
        if not h._execute_tool_calls.await_count:
            return None
    assert h._execute_tool_calls.await_count == 1, [m['content'][:360] for m in p.messages if m.get('role') == 'tool'][-2:]
    raw, = h._execute_tool_calls.await_args.args[0]
    assert raw['name'] == 'generate_image'
    actual = json.loads(raw['arguments'])
    assert actual['prompt'] == expected
    if not evaluator:
        assert shared_display not in actual['prompt'] and '## 方案' not in actual['prompt']
    assert actual['references'] == native['references']
    return r.task_execution_state


async def _recover_overview(monkeypatch, r, p, h, q, view, old, original, *, prior_prompt=None, accept_image=None):
    # A table is only an outline. The scripted model sees it in the conversation
    # and authors a separate executable item before requesting a single image.
    handle, = view['image_reference_catalog']
    prompt = prior_prompt or '将首图的帆布袋放在窗边，保持原有结构、材质、颜色，侧面自然光照亮布面。禁止变形。'
    if accept_image:
        accept_image(r, h, q, original)
    else:
        install_image_acceptance(monkeypatch, r, h)
    r.task_followup_adopt = AsyncMock()
    steps = []

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        wire = str(kwargs['messages'])
        if not steps:
            assert handle['image_ref'] in wire
            if prior_prompt:
                assert '## 方案2' in wire and prior_prompt in wire
            else:
                assert '|2|窗边|' in wire and old['content_ref'] in wire
            material = dict(reference=dict(image_ref=handle['image_ref']), role='原产品', usage='input')
            title = '方案2' if prior_prompt else '第二个方向：窗边'
            draft = dict(title=title, materials=[material], blocks=[
                dict(purpose='display', text='## ' + title), dict(purpose='input', text=prompt)])
            name = co.SAVE
            args = dict(document=dict(title=title, items=[draft]), continue_execution=True)
        elif len(steps) == 1:
            h._execute_tool_calls.assert_not_awaited()
            receipts = [m['content'] for m in kwargs['messages'] if m.get('role') == 'tool']
            receipt = json.JSONDecoder().raw_decode(receipts[-1])[0]
            assert receipt.get('ok'), str(receipt)[:300]
            ref = receipt['object']['content_ref']
            assert ref and (old is None or ref != old['content_ref'])
            name = 'generate_image'
            args = dict(content_source=dict(content_ref=ref, item_index=1))
        else:
            yield StreamChunk(attempt_context=attempt, content='已核对', finish_reason='stop')
            return
        assert name in [t['function']['name'] for t in kwargs['tools']]
        steps.append(name)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id=name, name=name, arguments_delta=json.dumps(args))])

    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert steps == [co.SAVE, 'generate_image']
    r.task_followup_adopt.assert_not_awaited()
    assert h._execute_tool_calls.await_count == 1, str(p.messages[-3:])[:600]
    raw, = h._execute_tool_calls.await_args.args[0]
    assert raw['name'] == 'generate_image'
    actual = json.loads(raw['arguments'])
    assert actual['prompt'] == prompt
    assert actual['references'] == [{**original, 'role': '原产品'}]
    return r.task_execution_state


@pytest.mark.parametrize('decision', ['missing', 'declined', 'approved'])
async def test_corrected_proposal_keeps_second_item_review_required(monkeypatch, decision):
    from services.task_execution import image_batch
    from services.skills.resolver import SkillResolver
    from tests.test_reference_prompts_v6 import KEY, read_skill
    from tests.test_skill_resolver import candidate, context
    package = read_skill('v7')
    skill = candidate(skill_key=KEY, revision=package.revision, description=package.summary,
                      catalog_metadata=package.catalog_metadata)
    body = package.body.strip().splitlines()[0]
    source = Source(SkillResolver().select(context(), [skill]))
    source.load.side_effect = None
    source.load.return_value = package
    monkeypatch.setattr('services.skills.runtime_source.ActorSkillSource', lambda *_: source)
    # No Actor confirmation scope is installed in this isolated handler.
    review = (AsyncMock(wraps=image_batch.request_confirmation) if decision == 'missing'
              else AsyncMock(return_value=decision == 'approved'))
    monkeypatch.setattr(image_batch, 'request_confirmation', review)
    state = await exercise_reference_chain(monkeypatch, skill, body, True, 'review', direct_pair=True)
    review.assert_awaited_once()
    assert list(review.await_args.args[4]) == ['方案 2']
    if decision == 'missing':
        assert not getattr(review.await_args.args[0], '_actor_execution_token', None)
    assert (state is not None) == (decision == 'approved')
