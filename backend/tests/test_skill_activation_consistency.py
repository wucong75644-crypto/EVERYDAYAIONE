"""Manual/model entrypoints share exact state, candidates and authority checks."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import pytest
from services.skills.contracts import SkillError
from services.skills.selection import SkillSelection
from services.skills.runtime_source import ActorSkillSource
from tests.test_skill_runtime import Source, state, item, activate
from tests.test_skill_runtime_actor import actor, prepared, batch, call
from tests.test_skill_runtime_source import source_context
from tests.test_skill_resolver import context
from tests.tool_context_test_utils import parse_json_tool_content

async def manual_runtime():
    source=Source([item('reference-image-prompts',model_selectable=False),item('other-method')],body='Reviewed method.')
    runtime=state(source)
    await runtime.initialize(selection=SkillSelection(skill_id='reference-image-prompts',revision='v1'))
    assert (await runtime.activate_required())['ok']
    return runtime,source

async def test_manual_repeat_retains_exact_state_without_reload():
    runtime,source=await manual_runtime();before=copy.deepcopy(runtime.checkpoint())
    result=await runtime.activate(activate('reference-image-prompts'))
    assert result=={'ok':True,'code':'SKILL_ALREADY_ACTIVE','skill_id':'reference-image-prompts','revision':'v1'}
    assert runtime.checkpoint()==before
    source.load.assert_awaited_once();source.verify_active.assert_awaited_once()

async def test_catalog_schema_and_execution_share_remaining_candidates():
    runtime,source=await manual_runtime();schema=runtime.activation_schema()
    ids=schema['function']['parameters']['properties']['skill_id']['enum'];assert ids==['other-method']
    host={'role':'system','content':[{'type':'text','text':'Host policy','cache_control':{'type':'ephemeral'}}]}
    original=[host,*runtime.messages(),{'role':'user','content':'写提示词'}]
    saved=copy.deepcopy(original)
    messages=runtime.model_messages(original,[schema])
    assert messages[0]==host and original==saved
    catalog,=[m['content'] for m in messages if isinstance(m.get('content'),str) and m['content'].startswith('[Turn Skill catalog]')]
    assert [c['skill_id'] for c in json.loads(catalog.split('\n',1)[1])]==ids
    current=next(m['content'] for m in messages if isinstance(m.get('content'),str) and m['content'].startswith('[Current Skill task]'))
    active = [{'skill_id': 'reference-image-prompts', 'revision': 'v1', 'selection': 'user'}]
    assert json.loads(current.splitlines()[1]) == {'active_skills': active, 'available_tools': ['activate_skill']}
    assert 'active_skills 中的方法已由平台加载，正文已提供，无需重复加载。' in current
    assert 'deactivate_skill' not in current and 'read_skill_asset' not in current
    without_tools = runtime.model_messages(original, [])
    plain, = [m['content'] for m in without_tools if isinstance(m.get('content'), str)
              and m['content'].startswith('[Current Skill task]')]
    assert json.loads(plain.splitlines()[1]) == {'active_skills': active, 'available_tools': []}
    assert '当前没有可调用工具' in plain and 'activate_skill' not in plain and 'read_skill_asset' not in plain
    assert original == saved
    assert (await runtime.activate(activate('other-method')))['ok']
    assert runtime.activation_schema() is None
    assert not any(isinstance(m.get('content'),str) and m['content'].startswith('[Turn Skill catalog]') for m in runtime.model_messages(messages,[]))

async def test_model_cannot_newly_activate_manual_only_method():
    runtime=state(Source([item('manual-only',model_selectable=False)]))
    await runtime.initialize(selection=SkillSelection(skill_id='manual-only',revision='v1'))
    assert (await runtime.activate(activate('manual-only')))['code']=='SKILL_NOT_AVAILABLE'
    assert not runtime.active and runtime.activation_schema() is None

async def test_finished_phase_is_not_reactivated():
    runtime,_=await manual_runtime()
    runtime.resident['reference-image-prompts']=runtime.active.pop('reference-image-prompts')
    before=copy.deepcopy(runtime.checkpoint())
    assert (await runtime.activate(activate('reference-image-prompts')))['code']=='TASK_METHOD_PHASE_COMPLETED'
    assert runtime.checkpoint()==before
    assert runtime.activation_schema()['function']['parameters']['properties']['skill_id']['enum']==['other-method']

async def test_actor_repeat_keeps_receipt_and_checkpoint_without_duplicate_step():
    skills,source=await manual_runtime();runtime=actor();runtime.skill_runtime=skills;p=prepared()
    from tests.test_task_execution_reducer import state as task_state
    runtime.task_execution_state=task_state()
    before=runtime.task_execution_state.model_dump()
    _,blocks=await batch(runtime,p,[call(args=activate('reference-image-prompts'))])
    result=parse_json_tool_content(next(m['content'] for m in p.messages if m.get('role')=='tool'))
    assert result['code']=='SKILL_ALREADY_ACTIVE'
    assert not [b for b in blocks if b.get('type')=='skill_step']
    assert runtime.replay_save_sequence>0
    assert runtime.task_execution_state.model_dump()==before
    source.load.assert_awaited_once()

@pytest.mark.parametrize('failure',[None,'access','grant','metadata','hash','revision'])
async def test_repeat_rechecks_actual_source_access_and_pin_without_storage_read(failure):
    runtime,source=await manual_runtime();c=runtime.directory['reference-image-prompts'];active=runtime.active[c.skill_key]
    reader=ActorSkillSource(SimpleNamespace(db=SimpleNamespace(pool=object())),source_context(),SimpleNamespace())
    reader._resolution_context=AsyncMock(return_value=context())
    revision=SimpleNamespace(revision=c.revision,catalog_metadata=c.catalog_metadata,body_sha256=active.body_sha256)
    reader.repository=SimpleNamespace(assigned_revision=Mock(return_value=revision),
        get_package=Mock(return_value=SimpleNamespace(skill_key=c.skill_key)))
    if failure=='access':reader._resolution_context.side_effect=SkillError('SKILL_ACCESS_DENIED')
    if failure=='grant':reader.repository.assigned_revision.side_effect=SkillError('SKILL_PINNED_REVISION_UNAVAILABLE')
    if failure=='metadata':revision.catalog_metadata=item('changed').catalog_metadata
    if failure=='hash':revision.body_sha256='0'*64
    if failure=='revision':revision.revision='different-version'
    source.verify_active.side_effect=reader.verify_active;before=copy.deepcopy(runtime.checkpoint())
    with patch('services.skills.runtime_source.SkillStorage',side_effect=AssertionError('must not reload body')):
        result=await runtime.activate(activate(c.skill_key))
    assert result['ok'] is (failure is None)
    if failure:assert result['code'] in {'SKILL_ACCESS_DENIED','SKILL_PINNED_REVISION_UNAVAILABLE','SKILL_PINNED_METADATA_MISMATCH'}
    assert runtime.checkpoint()==before
    source.load.assert_awaited_once()

async def test_final_filtered_tools_remove_activation_recommendations_and_catalog():
    runtime,source=await manual_runtime()
    # A real candidate catalog exists, but the final tools for this request omit activation.
    messages=runtime.model_messages(runtime.messages(),[])
    assert not any(isinstance(m.get('content'),str) and m['content'].startswith('[Turn Skill catalog]') for m in messages)
    assert not any('Skill suggestions' in m['content'] for m in messages)
    assert set(runtime.directory)=={'reference-image-prompts','other-method'}
    source.load.assert_awaited_once()


async def test_authoring_guidance_tracks_actual_tools_and_preserves_model_choice():
    from services.prompt_builder.layers.static_layer import render_static_system
    from services.tools import build_legacy_catalog

    runtime = state(Source([item('photo-method')]))
    await runtime.initialize()
    activation = runtime.activation_schema()
    create = build_legacy_catalog().require('prepare_skill_draft').to_schema()
    assert '编写方法还是执行方法' in render_static_system()
    assert '编写 Skill' in activation['function']['description']
    for request in ('创建一个先给多套商品摄影方案再按选稿生图的技能', '执行摄影方案'):
        messages = [*runtime.messages(), {'role': 'user', 'content': request}]
        offered = runtime.model_messages(messages, [activation, create])
        selection = offered[-2]['content']
        assert '按 prepare_skill_draft 的要求准备候选' in selection
        assert 'activate_skill' in selection
        assert 'prepare_skill_draft' not in runtime.model_messages(messages, [activation])[-2]['content']
        assert not runtime.active
    assert (await runtime.activate(activate('photo-method')))['ok']
    exit_tool = {'function': {'name': 'deactivate_skill', 'parameters': {
        'properties': {'skill_id': {'enum': ['photo-method']}}}}}
    active = runtime.model_messages(runtime.messages(), [exit_tool])
    assert '先退出误选方法' in str(active)
    assert 'prepare_skill_draft' not in str(active)
    assert '先退出误选方法' not in str(runtime.model_messages(runtime.messages(), []))
