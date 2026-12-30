"""First-turn SAVE through the actual skill, wire-validation and checkpoint boundaries."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from services.tools.argument_validation import _issues

from core.config import get_settings
from schemas.media_parts import ImagePart
from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat import execution_engine as engine
from services.skills.selection import SkillSelection
from services.task_execution import content_objects as co, request_resolution as rr
from services.task_execution.request_window import chat_input
from services.tools import build_legacy_catalog
from tests.test_chat_input_facts import fresh_host, isolate_workflow_db
from tests.test_skill_runtime import Source, item
from tests.tool_runtime_support import sampled_attempt


@pytest.mark.asyncio
@pytest.mark.parametrize('condition, valid, stage, rounds', [
    ('normal', True, None, 1),
    ('empty_text', False, None, 1),
    ('length', True, 'blocked', 1),
    ('null', False, 'blocked', 1),
    ('mistyped', False, 'blocked', 1),
    ('ratio', False, 'ready', 3),
    ('material', False, 'ready', 3),
])
async def test_first_save(monkeypatch, condition, valid, stage, rounds):
    settings = get_settings().model_copy(update=dict(chat_image_async_enabled=True, intent_router_enabled=False,
        skill_catalog_enabled=True, skill_runtime_enabled=True, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    skill = item('generic-test', tools=(), model_selectable=False)
    source = Source([skill], body='按输入产品原图设计两份主图方案，等用户选择再生图。')
    monkeypatch.setattr('services.skills.runtime_source.ActorSkillSource', lambda *_: source)
    r,p,h,q,row = fresh_host('做两个主图方案')
    row.update(turn_number=1, images=[dict(name='bag.png',reference=dict(message_id=row['message_id'],content_index=1))])
    q=replace(q,selected_skill=SkillSelection(skill_id=skill.skill_key,revision=skill.revision),
              content=[*q.content, ImagePart(url='https://invalid/bag.png',workspace_path='bag.png')],
              context_anchor=type(q.context_anchor)(input_message_id=row['message_id'], base_revision=0))
    rr.context(r).update(requests=[row], context_revision=0)
    r.chat_input_facts=chat_input(r,q,p.execution_context)
    handle,=rr.model_context(r)['image_reference_catalog']
    p.core_tools.append(build_legacy_catalog().require('generate_image').to_schema())
    p.stream_kwargs={}
    monkeypatch.setattr(engine,'prepare_chat_stream',AsyncMock(return_value=p))
    isolate_workflow_db(monkeypatch,q)
    material=dict(reference=dict(image_ref=handle['image_ref']), role='原产品',usage='input')
    args=dict(document=dict(items=[dict(blocks=[dict(text=f'方案{i}',purpose='input')],materials=[material]) for i in (1,2)],
                            shared_blocks=[dict(text='共同限制',purpose='input')]))
    second=args['document']['items'][1]
    if condition == 'empty_text':
        args.update(text='', show_content=True, continue_execution=False, delivery_complete=True)
    if condition=='null':second['title']=None
    if condition=='material':second['materials']=[dict(reference=dict(image_ref='i2'),role='a',usage='input')]
    if condition=='ratio':second['options']=dict(aspect_ratio='10:7')
    if condition=='mistyped':second['blocks'][0]['purpose']='heading'
    checks=[]
    async def model(**kwargs):
        fn=next(t['function'] for t in kwargs['tools'] if t['function']['name']==co.SAVE)
        checks.append(not _issues(args, fn['parameters'], image_hints=False))
        attempt=sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        raw=json.dumps(args,ensure_ascii=False)
        yield StreamChunk(attempt_context=attempt,finish_reason=('length' if condition=='length' else 'tool_calls'),tool_calls=[
            ToolCallDelta(index=0,id='save'+str(len(checks)),name=co.SAVE,arguments_delta=raw)])
    p.adapter.stream_chat=model
    result=await engine.execute_chat(handler=h, request=q, runtime=r)
    response=r.checkpoint_base['_content_response_v1']
    repair=response.get('parameter_repair',{})
    visible=''.join(block['text'] for block in result.content_blocks if block['type']=='text')
    assert checks == [valid] * rounds
    assert '方案1' in visible and '方案2' in visible and '共同限制' in visible
    assert (co.SAVE_FAILED_TEXT in visible) == (stage is not None)
    assert repair.get('status') == stage
    assert response['finish_reason'] == ('length' if condition == 'length' else 'tool_calls')
    h._execute_tool_calls.assert_not_awaited()
    if stage:
        assert response['phase'] == 'rejected'
        assert response['error_code'] == co.INVALID_OBJECT
        assert not r.task_execution_state
    else:
        assert response['phase'] == 'committed'
        assert len(co.catalog(r.task_execution_state)) == 1
        if condition == 'empty_text':
            from tests.test_content_objects import ref
            assert json.loads(response['calls'][0]['arguments']) == args
            group, = co.catalog(r.task_execution_state)
            native, _ = co.compile_input(r.task_execution_state, 'generate_image', {}, ref(group, 2))
            assert '方案2' in native['prompt'] and '共同限制' in native['prompt']
            assert '方案1' not in native['prompt']
            assert native['references'] == [dict(row['images'][0]['reference'], role='原产品')]
            assert not r.task_execution_state.operations


@pytest.mark.parametrize('conflict', [
    {'text': '另一份正文'}, {'text': ' '}, {'text': None}, {'text': False},
    {'document': {}}, {'document': {'items': []}},
    {'document': {'items': [{'blocks': [{'text': ''}]}]}},
    {'base': {}}, {'message_source': {}}, {'updates': [{}]}, {'unexpected_field': 1},
])
def test_placeholder_never_bypasses_other_wire_checks(conflict):
    from services.task_execution import save_parameter_repair
    values = {'text': '', 'document': {'items': [{'blocks': [{'text': '完整原文'}]}]}, **conflict}
    params = co.save_schema(None)['function']['parameters']
    issues, _ = save_parameter_repair.validate_arguments(values, params)
    assert issues
