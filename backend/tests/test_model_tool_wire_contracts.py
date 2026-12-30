"""Compare provider-visible tool schemas with local argument admission."""
import copy
from dataclasses import replace
import json
from unittest.mock import AsyncMock, Mock

from jsonschema import Draft202012Validator
import pytest
from pydantic import ValidationError

from schemas.message import TextPart
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.adapters.dashscope.responses import response_tools
from services.adapters.types import StreamChunk
from services.handlers.chat import content_tools
from services.skills.runtime import ACTIVATE_SKILL_SCHEMA, DEACTIVATE_SKILL_SCHEMA
from services.task_execution import bootstrap, content_objects, controller, direct_loop, requirement_changes
from services.task_execution.inline_image_action import InlineRequest, SingleImageEdit
from services.tools.argument_validation import _issues, _local_schema_reference
from services.tools import build_legacy_catalog
from services.tools.catalog import build_capability_catalog
from services.tools.model_contracts import offered_argument_error, project_model_tool
from tests.test_content_objects import run_content_loop
from tests.test_model_directed_loop import case, execute
from tests.test_task_execution_model_bridge import call


def test_query_plan_tool_and_forced_choice_reach_the_existing_model_transport():
    from services.agent.plan_builder import QUERY_PLAN_TOOL
    adapter=DashScopeChatAdapter(api_key='test',model='deepseek-v4-pro')
    choice={'type':'function','function':{'name':'submit_query_plan'}}
    body=adapter._request_body([],stream=True,reasoning_effort=None,thinking_mode='disabled',tools=[QUERY_PLAN_TOOL],tool_choice=choice)
    assert body['tools']==[QUERY_PLAN_TOOL] and body['tool_choice']==choice
    schema=QUERY_PLAN_TOOL['function']['parameters']
    valid={'steps':[{'domain':'trade','params':{'doc_type':'order','order_scope':'valid','shop_name':'原店铺','time_range':'2026-10-01 ~ 2026-10-07','query_type':'summary'}}]}
    assert Draft202012Validator(schema).is_valid(valid)
    missing=copy.deepcopy(valid);del missing['steps'][0]['params']['order_scope']
    assert not Draft202012Validator(schema).is_valid(missing)
    for field in ('time_range','query_type'):
        incomplete=copy.deepcopy(valid);del incomplete['steps'][0]['params'][field]
        assert not Draft202012Validator(schema).is_valid(incomplete)
    invalid=copy.deepcopy(valid);invalid['steps'][0]['params']['order_scope']='invented'
    assert not Draft202012Validator(schema).is_valid(invalid)
    ordinary=adapter._request_body([],stream=True,reasoning_effort=None,thinking_mode='disabled')
    assert 'tool_choice' not in ordinary


async def image_wire_contracts(monkeypatch, text, *, single_image_edit=True, intent=None):
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), 'chat_inline_image_enabled', True)
    monkeypatch.setattr(get_settings(), 'chat_single_image_edit_enabled', single_image_edit)
    runtime, prepared, handler, request = case()
    request = replace(request, content=[TextPart(text=text)])
    if intent is not None:
        from tests.semantic_fixtures import semantic_request
        request=semantic_request(request,intent)
    prepared.messages = [{'role': 'user', 'content': text}]
    prepared.core_tools = [build_legacy_catalog().require('generate_image').to_schema()]
    sent = []

    async def stream(**kwargs):
        sent.append(copy.deepcopy(kwargs['tools']))
        yield StreamChunk(content='请选择参考素材', finish_reason='stop')

    await run_content_loop(runtime, prepared, handler, request, stream)
    tools, = sent
    adapter = DashScopeChatAdapter(api_key='test', model='qwen3.8-flash')
    body = adapter._request_body([], stream=True, reasoning_effort=None, thinking_mode=None, tools=tools)
    chat = {tool['function']['name']: tool['function']['parameters'] for tool in body['tools']}
    responses = {tool['name']: tool['parameters'] for tool in response_tools(tools, ())}
    assert chat == responses
    return chat


@pytest.fixture
async def wire_contracts(monkeypatch):
    return await image_wire_contracts(monkeypatch, '参考这张图的配色重新生成一张')


@pytest.mark.parametrize(('text', 'enabled', 'simple','intent'), [
    ('把你刚生成的那张图的桌面颜色调浅一点', True, True,'edit'),
    ('把你刚生成的那张图的桌面颜色调浅一点', False, True,'edit'),
    ('把你生成的第二张图的桌面颜色调浅一点', True, True,'edit'),
    ('把你刚生成的那张图改成竖版', True, False,None),
    ('把你刚生成的那张图调浅，并另外生成一张新图', True, False,None),
    ('把你刚生成的那张图调浅，同时生成一段视频', True, False,None),
])
async def test_single_edit_publishes_flat_contract_only_for_supported_requests(monkeypatch, text, enabled, simple,intent):
    contracts = await image_wire_contracts(monkeypatch, text, single_image_edit=enabled,intent=intent)
    parameters = contracts['generate_image']
    if not simple:
        assert 'edit_instruction' not in parameters['properties']
        return

    arguments = {
        'source_message_id': '4825ec68-a21c-49d0-b941-f3668ea7c228',
        'source_content_index': 0,
        'edit_instruction': '桌面调浅，保留福字主体',
    }
    assert set(parameters['properties']) == {*arguments, 'materials', 'source_reference'}
    assert parameters['required'] == ['edit_instruction']
    assert any(set(branch['required']) == {'source_message_id', 'source_content_index'} for branch in parameters['oneOf'])
    assert 'Material' in parameters['$defs']
    validator = Draft202012Validator(parameters)
    assert validator.is_valid(arguments)
    assert offered_argument_error('generate_image', arguments, parameters) is None
    edit = SingleImageEdit.model_validate(arguments)
    assert edit.content_item().body == arguments['edit_instruction']
    for invalid in ({**arguments, 'source_content_index': index} for index in (-1, '0', True)):
        assert not validator.is_valid(invalid)
        assert offered_argument_error('generate_image', invalid, parameters)
        with pytest.raises(ValidationError):
            SingleImageEdit.model_validate(invalid)
    assert offered_argument_error('generate_image', {**arguments, 'draft': {}}, parameters)


SOURCE = {'message_id': 'saved-message', 'content_index': 1}


@pytest.mark.parametrize(('reference', 'valid'), [
    ({'resource_ref': 'opaque'}, True), ({'asset_id': 'saved'}, True),
    ({'file_id': 'selected'}, True), (SOURCE, True),
    ({**SOURCE, 'resource_ref': None, 'asset_id': None}, True),
    ({}, False), ({'file_id': 'selected', 'asset_id': 'saved'}, False),
    ({'file_id': 'selected', 'message_id': 'other'}, False),
    ({'file_id': 'selected', 'content_index': 1}, False),
    ({'message_id': 'saved-message'}, False), ({'content_index': 1}, False),
    ({'file_id': ''}, False), ({**SOURCE, 'content_index': True}, False),
    ({**SOURCE, 'content_index': -1}, False),
])
async def test_image_and_save_admit_same_material_reference(wire_contracts, reference, valid):
    item = {'title': '新图', 'body': '按参考图的构图生成新图', 'materials': [
        {'reference': reference, 'role': '构图参考', 'usage': 'input'},
    ]}
    for name, arguments, model in (
        ('generate_image', {'draft': item}, InlineRequest),
        ('save_task_text', {'document': {'title': '新图', 'items': [{k:v for k,v in item.items() if k != 'body'} | {'blocks': [{'title': '完整提示', 'text': item['body']}]}]}}, content_objects.SaveContent),
    ):
        parameters = wire_contracts[name]
        assert Draft202012Validator(parameters).is_valid(arguments) is valid
        assert (offered_argument_error(name, arguments, parameters) is None) is valid
        if valid:
            model.model_validate(arguments)
        else:
            with pytest.raises(ValidationError):
                model.model_validate(arguments)


@pytest.mark.parametrize(('args', 'valid'), [
    ({}, True),
    ({'message_id': 'context'}, True),
    ({'list_images': True, 'message_id': 'context'}, True),
    ({'text_exact': '原文', 'message_id': 'context'}, True),
    ({'text_exacts': ['图一', '图二']}, True),
    ({'image_task_id': 'task'}, True),
    ({'image_task_status': 'task'}, True),
    ({'content_source': {'artifact_id': 'text', 'item_index': 1}}, True),
    ({'show_image': SOURCE}, True),
    ({'view_image': SOURCE}, True),
    ({'view_image': SOURCE, 'image_task_id': 'task'}, False),
    ({'show_image': SOURCE, 'view_image': SOURCE}, False),
    ({'list_images': False}, False),
    ({'list_images': True, 'text_exact': '原文'}, False),
    ({'text_exact': '原文', 'text_exacts': ['原文']}, False),
    ({'text_exacts': ['图一', '图一']}, False),
    ({'text_exact': ''}, False),
    ({'view_image': {'message_id': 'context'}}, False),
])
async def test_read_modes_match_actual_dispatch(wire_contracts, monkeypatch, args, valid):
    runtime, prepared, handler, request = case()
    prepared.content_controls_available = True
    handler.db = None  # External readers are mocked; validation and routing are live.
    prepared.content_visible_tools = {
        content_tools.READ: {'parameters': wire_contracts[content_tools.READ]},
    }
    calls = {
        'read_saved_item': AsyncMock(return_value={}),
        'read_image_view': Mock(return_value=({}, 'https://images.invalid/one.png')),
        'show_image': Mock(return_value={'type': 'image', 'source_message_id': 'saved-message',
                                        'source_content_index': 1}),
        'read_image_task_status': Mock(return_value={}),
        'read_image_recipe': Mock(return_value={}),
        'source_text': Mock(return_value={}),
    }
    for name, mocked in calls.items():
        monkeypatch.setattr(content_tools, name, mocked)

    assert Draft202012Validator(wire_contracts[content_tools.READ]).is_valid(args) is valid
    await execute(runtime, prepared, handler, request, [call(content_tools.READ, args, 'read-case')])
    reply = next(m['content'] for m in prepared.messages if m.get('tool_call_id') == 'read-case')
    result = json.loads(reply)
    assert result['ok'] is valid
    assert sum(mocked.call_count for mocked in calls.values()) == int(valid)
    if not valid:
        assert result['submission_state'] == 'not_dispatched'
        assert result['recovery']['action'] == 'repair_arguments'
        assert content_tools.READ_MODE_GUIDANCE in result['message']
    handler._execute_tool_calls.assert_not_awaited()


def test_nested_schema_reference_carries_root_and_reports_the_field():
    parameters = {
        'type': 'object', 'properties': {'items': {'$ref': '#/$defs/Items'}},
        '$defs': {
            'Items': {'type': 'array', 'items': {'$ref': '#/$defs/Record~1v1'}},
            'Record/v1': {'type': 'object', 'properties': {'usage': {'enum': ['input', 'analysis']}},
                          'required': ['usage'], 'additionalProperties': False},
        },
    }
    assert _issues({'items': [{'usage': 'input'}]}, parameters) == []
    issues = _issues({'items': [{'usage': 'description'}]}, parameters)
    assert [issue['path'] for issue in issues] == ['$.items[0].usage']
    for reference in ('#/$defs/Missing', 'https://tools.invalid/remote'):
        broken = {'$ref': reference}
        assert _issues({}, broken) == [{'path': '$', 'reason': '工具合同引用无效'}]
    assert _issues({}, {'$ref': '#'})


def catalog_tools(registry, *, exclude_erp=True, activation=None):
    from services.skills.resource_runtime import READ_SKILL_ASSET_SCHEMA
    from services.task_execution import image_history, request_resolution

    specs = [s for s in registry.specs() if not exclude_erp or (s.domain != 'erp'
             and not s.name.startswith(('erp_', 'local_', 'trigger_erp_', 'fetch_all_pages')))]
    registered = [spec.to_schema(variant) for spec in specs if spec.schema is not None
                  for variant in (None, *spec.schema_variants)]
    controls = [{'type': 'function', 'function': {
        'name': name, 'description': controller.CONTROL_DESCRIPTIONS[name], 'parameters': model.model_json_schema(),
    }} for name, model in controller.CONTROL_INPUTS.items()]
    main = [content_objects.SCHEMA, *content_tools.SCHEMAS, direct_loop.PLAN_SCHEMA, direct_loop.RESUME_SCHEMA,
            ACTIVATE_SKILL_SCHEMA, DEACTIVATE_SKILL_SCHEMA, READ_SKILL_ASSET_SCHEMA]
    if activation:
        main.append(activation)
    projections = [
        content_tools.model_tools([*registered, *main], **scenario)
        for scenario in (
            {'first_delivery': True, 'inline_image': True}, {'reuse_source': True, 'selectable_source_images': True},
            {'server_image_plan': True}, {'selected_saved': True, 'saved_text_available': True},
            {'inline_image': True, 'single_image_edit': True, 'inline_only': True},
            {'planned_image_count': 3, 'execution_requested': True},
            {'revise_saved': True, 'saved_text_available': True}, {'writing_new': True}, {},
        )
    ]
    legacy = [*controls, bootstrap.START_TASK_SCHEMA, requirement_changes.SCHEMA]
    style = {'type': 'function', 'function': {**content_objects.SCHEMA['function'],
             'parameters': content_objects.save_parameters(require_presentation=True)}}

    return [*registered, *main, *legacy, style, image_history.SCHEMA, request_resolution.RESPONSE_SCHEMA,
            request_resolution.selection_schema(), request_resolution.response_schema(case()[0]),
            *(t for group in projections for t in group)]


def test_registry_and_dynamic_tool_definitions_are_closed_over_local_schema_references():
    def check_refs(root, node):
        if isinstance(node, dict):
            if '$ref' in node:
                _local_schema_reference(root, node['$ref'])
            for value in node.values():
                check_refs(root, value)
        elif isinstance(node, list):
            for value in node:
                check_refs(root, value)

    for tool in catalog_tools(build_capability_catalog(), exclude_erp=False):
        function = project_model_tool(tool)['function']
        assert function['description'].strip(), function['name']
        parameters = function['parameters']
        Draft202012Validator.check_schema(parameters)
        check_refs(parameters, parameters)


@pytest.mark.parametrize('options,valid', [
    ({}, True),
    ({'size_requirement': {'mode': 'inherit_reference'}}, True),
    ({'aspect_ratio': '3:4', 'resolution': '1K'}, True),
    ({'aspect_ratio': '1024'}, False),
    ({'width': 1024, 'height': 1024}, False),
    ({'size_requirement': {'mode': 'explicit', 'width': 1024}}, False),
])
async def test_image_draft_and_reference_skill_publish_same_size_fields(wire_contracts, options, valid):
    item = {'title': '新图', 'body': '生成商品图', 'display_prefix': '展示', 'options': options}
    save = content_objects.save_parameters(require_presentation=True)
    inline = wire_contracts['generate_image']
    assert Draft202012Validator(save).is_valid({
        'document': {'title': '方案', 'display_prefix': '展示', 'items': [item]},
    }) is valid
    args = {'draft': {key: value for key, value in item.items() if key != 'display_prefix'}}
    assert Draft202012Validator(inline).is_valid(args) is valid
    assert (offered_argument_error('generate_image', args, inline) is None) is valid


@pytest.mark.parametrize('scenario',['unique','pending','ambiguous','explicit-multiple'])
def test_previous_result_source_is_the_receipt_output_and_not_its_old_input(monkeypatch,scenario):
    from types import SimpleNamespace
    from services.task_execution.inline_image_action import previous_result_reference
    task='00000000-0000-4000-8000-000000000001'
    other='00000000-0000-4000-8000-000000000002'
    operations=[SimpleNamespace(tool_name='generate_image',status='accepted',receipt_ref='task:'+task)]
    if scenario=='explicit-multiple':
        operations.append(SimpleNamespace(tool_name='generate_image',status='accepted',receipt_ref='task:'+other))
    state=SimpleNamespace(operations=operations)
    candidates=[({'id':'old-input','role':'assistant','status':'completed'},0,{'task_id':other}),
                ({'id':'new-output','role':'assistant','status':'running' if scenario=='pending' else 'completed'},
                 2,{'task_id':task})]
    if scenario=='ambiguous':
        candidates.append(({'id':'another-output','role':'assistant','status':'completed'},0,{'task_id':task}))
    native=SimpleNamespace(known_sources=lambda:candidates)
    monkeypatch.setattr('services.task_execution.image_resources.native_resolver',lambda *args:native)
    selected=previous_result_reference(state,object(),object(),object())
    assert selected==({'message_id':'new-output','content_index':2} if scenario=='unique' else None)


@pytest.mark.parametrize('previous', [False, True])
def test_previous_result_is_a_candidate_not_a_second_edit_contract(previous):
    from services.task_execution.inline_image_action import request_type, is_inline_call
    native = build_legacy_catalog().require('generate_image').to_schema()
    reference = {'message_id': '4825ec68-a21c-49d0-b941-f3668ea7c228', 'content_index': 2}
    projected, = content_tools.model_tools([native], inline_image=True, generated_image_edit=True,
        previous_image_reference=reference if previous else None)
    schema = projected['function']['parameters']
    assert set(schema['properties']) == {'source_message_id', 'source_content_index', 'edit_instruction', 'materials', 'source_reference'}
    assert len(schema['oneOf']) == 2  # Two locator shapes share one edit action.
    assert ('上一轮唯一已完成结果的候选引用' in projected['function']['description']) is previous
    args = {'source_message_id': reference['message_id'], 'source_content_index': 2,
            'edit_instruction': '背景改为浅灰，保留主体。'}
    assert Draft202012Validator(schema).is_valid(args)
    assert request_type(schema['properties'], args) is SingleImageEdit
    assert offered_argument_error('generate_image', args, schema, input_type=SingleImageEdit) is None
    assert is_inline_call({'name': 'generate_image', 'arguments': json.dumps(args)})
    assert not Draft202012Validator(schema).is_valid({'previous_result_edit': args['edit_instruction']})
    assert not Draft202012Validator(schema).is_valid({'content_source': {'artifact_id': 'saved', 'item_index': 1}})


def test_new_planner_calls_require_explicit_count_but_native_legacy_schema_stays_compatible():
    native=build_legacy_catalog().require('plan_ecommerce_images').to_schema()
    before=copy.deepcopy(native)
    projected,=content_tools.model_tools([native])
    args={'references':[{'file_id':'real-file','role':'product'}]}
    assert Draft202012Validator(native['function']['parameters']).is_valid(args)
    schema=projected['function']['parameters']
    assert schema['properties']['image_count']==native['function']['parameters']['properties']['image_count']
    assert not Draft202012Validator(schema).is_valid(args)
    assert Draft202012Validator(schema).is_valid({**args,'image_count':3})
    assert Draft202012Validator(schema).is_valid({'continue_plan_id':'4825ec68-a21c-49d0-b941-f3668ea7c228'})
    assert native==before


def test_frozen_user_count_is_owned_by_server_and_is_not_a_second_model_argument():
    native=build_legacy_catalog().require('plan_ecommerce_images').to_schema()
    before=copy.deepcopy(native)
    projected,=content_tools.model_tools([native],planned_image_count=3)
    schema=projected['function']['parameters']
    assert 'image_count' not in schema['properties']
    assert Draft202012Validator(schema).is_valid({'references':[{'file_id':'original','role':'product'}]})
    assert not Draft202012Validator(schema).is_valid({'references':[{'file_id':'original','role':'product'}],'image_count':10})
    assert native==before


def _wire_tools(tool, adapter=None):
    adapter = adapter or DashScopeChatAdapter(api_key='test', model='qwen3.8-flash')
    body = adapter._request_body([], stream=True, reasoning_effort=None, thinking_mode=None, tools=[tool])
    response, = response_tools([tool], ())
    chat, = body['tools']
    assert chat['type'] == response['type'] == 'function'
    assert chat['function']['name'] == response['name'] == tool['function']['name']
    return body['tools'], response


def check_catalog(registry, *, activation=None):
    """Exercise both transports and actual admission. No handler coverage implied."""
    from services.agent.tool_args_validator import validate_tool_args
    from services.tools.model_contracts import REVIEWED_MODEL_TOOLS, model_argument_error
    from services.tools.spec import Exposure

    adapter = DashScopeChatAdapter(api_key='test', model='qwen3.8-flash')
    seen = set()
    for definition in catalog_tools(registry, activation=activation):
        signature = json.dumps(definition, sort_keys=True)
        if signature in seen:
            continue
        seen.add(signature)
        tool = project_model_tool(definition)
        offered, response = _wire_tools(tool, adapter)
        chat = offered[0]['function']
        name, schema = chat['name'], chat['parameters']
        assert response['name'] == name and response['parameters'] == schema == tool['function']['parameters']
        Draft202012Validator.check_schema(schema)
        fields = schema.get('properties', {})
        assert set(schema.get('required', ())) <= fields.keys(), name
        spec = registry.get(name)
        legacy = spec and spec.to_legacy_validation_schema()
        if legacy and definition == spec.to_schema():
            assert legacy['properties'].keys() == fields.keys(), name
            assert set(legacy['required']) == set(schema.get('required', ())), name
            for key, field in legacy['properties'].items():
                forms = fields[key].get('anyOf', [fields[key]])
                assert any(field.get('type') == form.get('type') for form in forms), (name, key)
        # Seed simple required fields so a missing-field error cannot hide silent cleaning.
        seed = {key: fields[key].get('enum', ['sample'])[0] for key in schema.get('required', ())}
        for missing in seed:
            incomplete = {key: value for key, value in seed.items() if key != missing}
            error = offered_argument_error(name, incomplete, schema)
            assert error and any(i['path'] == '$.' + missing for i in json.loads(error)['issues']), (name, missing)
        probes = []
        if schema.get('additionalProperties') is False:
            probes.append(('unexpected_probe', True))
        elif spec and spec.exposure == Exposure.PUBLIC:
            # An omitted additionalProperties also admits extensions. Require a
            # valid witness so missing required fields cannot mask data loss.
            validator = Draft202012Validator(schema)
            extra = 'unexpected_probe'
            while extra in fields:
                extra += '_'
            samples = ({**seed, extra: value} for value in ('paper', 1, True, {}, [], None))
            witness = next(filter(validator.is_valid, samples), None)
            assert witness is not None, (name, 'need a valid open-schema sample')
            assert offered_argument_error(name, witness, schema) is None, name
            received, rejection = validate_tool_args(name, copy.deepcopy(witness), offered, model_entrypoint=True)
            assert rejection is None and received == witness, (name, 'open field lost or rejected', extra)
        for key, field in fields.items():
            if 'default' in field:
                assert Draft202012Validator(schema).evolve(schema=field).is_valid(field['default']), (name, key)
            if field.get('type') in ('string', 'integer', 'number', 'object', 'array'):
                probes.append((key, True))
            if 'enum' in field:
                probes.append((key, '__outside_enum__'))
            if 'maximum' in field:
                probes.append((key, field['maximum'] + 1))
            if 'minimum' in field:
                probes.append((key, field['minimum'] - 1))
        for key, value in probes:
            args = {**seed, key: value}
            assert not Draft202012Validator(schema).is_valid(args), (name, key)
            error = offered_argument_error(name, args, schema)
            assert error and any(i['path'] == '$.' + key for i in json.loads(error)['issues']), (name, key)
            if name in REVIEWED_MODEL_TOOLS:
                assert model_argument_error(name, args, schema) == error, (name, key)
            if spec and schema.get('additionalProperties') is False:
                original = copy.deepcopy(args)
                received, rejection = validate_tool_args(name, args, offered, model_entrypoint=True)
                assert received == original and rejection, (name, key)
                if name in REVIEWED_MODEL_TOOLS:
                    assert rejection == error, (name, key)


def test_catalog_admission_and_transports():
    import asyncio
    from tests.test_skill_activation_consistency import manual_runtime
    runtime, _ = asyncio.run(manual_runtime())
    activation = runtime.activation_schema()
    assert activation['function']['parameters']['properties']['skill_id']['enum'] == ['other-method']
    check_catalog(build_capability_catalog(), activation=activation)


def test_catalog_finds_unlisted_conflicting_spec():
    from services.tools.registry import ToolRegistry
    template = build_capability_catalog().require('social_crawler')
    schema = template.to_schema()
    schema['function']['name'] = 'isolated_conflict'
    schema['function']['parameters']['properties']['keywords']['type'] = 'integer'
    isolated = replace(template, name='isolated_conflict', schema=schema)
    with pytest.raises(AssertionError, match='isolated_conflict'):
        check_catalog(ToolRegistry([isolated]))


@pytest.mark.parametrize('name,args,valid', [
    ('web_search', {'query': ' \t'}, False),
    ('web_search', {'query': '  ' + '文' * 4000 + '\n'}, True),
    ('web_search', {'query': '文' * 4001}, False),
    ('generate_video', {'prompt': '  '}, False),
    ('generate_video', {'prompt': '  保留原文  '}, True),
    ('generate_video', {'prompt': '夜景', 'model': 'override'}, False),
    ('code_execute', {'code': '', 'description': '空'}, False),
    ('search_knowledge', {'query': ''}, False),
    ('get_personal_skill_for_edit', {}, False),
    ('get_personal_skill_for_edit', {'name': 'a', 'skill_key': 'a'}, False),
    ('get_personal_skill_for_edit', {'skill_key': 'a'}, True),
    ('list_personal_skills_for_edit', {'limit': 51}, False),
    ('list_personal_skills_for_edit', {'limit': 50, 'offset': 0}, True),
    ('prepare_skill_draft', {'task_modes': []}, False),
    ('prepare_skill_draft', {'input_requirements': ['']}, False),
    ('prepare_skill_draft', {'open_questions': ['']}, False),
    ('prepare_skill_draft', {'expected_target_revision': 'a'}, False),
    ('prepare_skill_draft', {'task_modes': ['smart']}, True),
])
def test_handler_boundaries(name, args, valid):
    from services.skills.chat_creation import ChatSkillCandidate, PersonalSkillEditRequest, PersonalSkillQueryRequest
    from services.tools.model_contracts import model_argument_error

    if name == 'prepare_skill_draft':
        args = dict(name='测试', description='说明', body='正文', **args)
    schema = project_model_tool(build_capability_catalog().require(name).to_schema())['function']['parameters']
    assert Draft202012Validator(schema).is_valid(args) == valid
    assert (model_argument_error(name, args, schema) is None) == valid
    request = {'prepare_skill_draft': ChatSkillCandidate, 'get_personal_skill_for_edit': PersonalSkillEditRequest,
               'list_personal_skills_for_edit': PersonalSkillQueryRequest}.get(name)
    if request and 'expected_target_revision' not in args:
        if valid:
            request.model_validate(args)
        else:
            with pytest.raises(ValidationError):
                request.model_validate(args)


def test_social_contract_matches_platforms_and_defaults():
    from services.crawler.models import SUPPORTED_PLATFORMS
    schema = project_model_tool(build_capability_catalog().require('social_crawler').to_schema())['function']['parameters']
    fields = schema['properties']
    assert set(fields['platform']['enum']) == SUPPORTED_PLATFORMS
    assert fields['max_results']['default'] == 10
    assert fields['crawl_type']['default'] == 'search'
    for platform in SUPPORTED_PLATFORMS:
        for mode in ('search', 'detail'):
            args = dict(platform=platform, keywords='文具', max_results=1, crawl_type=mode)
            assert not offered_argument_error('social_crawler', args, schema)


@pytest.mark.parametrize('field', ['body', 'description'])
def test_skill_draft_preserves_nonblank_and_authority_checks(field):
    from services.skills.chat_creation import ChatSkillCandidate
    schema = build_capability_catalog().require('prepare_skill_draft').to_schema()['function']['parameters']
    draft = dict(name='草稿', body='正文', description='说明')
    for key in ('catalog_metadata', 'assets', 'template_variables', 'actor_id'):
        assert offered_argument_error('prepare_skill_draft', {**draft, key: {}}, schema)
    draft[field] = '  '
    assert offered_argument_error('prepare_skill_draft', draft, schema)
    with pytest.raises(ValueError, match='REQUIRED'):
        ChatSkillCandidate.model_validate(draft).draft_content()


def test_unlisted_closed_tool_cannot_silently_clean_model_arguments(monkeypatch):
    from services.agent import tool_args_validator
    from services.tools.registry import ToolRegistry

    template = build_capability_catalog().require('social_crawler')
    schema = template.to_schema()
    schema['function'].update(name='new_closed_tool', parameters={
        'type': 'object', 'additionalProperties': False, 'required': ['term'],
        'properties': {'term': {'type': 'string'}, 'limit': {'type': 'integer'}},
    })
    registry = ToolRegistry([replace(template, name='new_closed_tool', schema=schema, legacy_validation_schema=None)])
    check_catalog(registry)
    # Demonstrate the audit would catch the historical gateway behaviour.
    original = tool_args_validator.validate_tool_args

    def legacy(name, args, tools, **kwargs):
        return original(name, args, tools, model_entrypoint=False)

    monkeypatch.setattr(tool_args_validator, 'validate_tool_args', legacy)
    with pytest.raises(AssertionError, match='new_closed_tool'):
        check_catalog(registry)


@pytest.mark.parametrize('additional', [None, True, {'type': 'string'}])
def test_catalog_detects_silent_loss_in_unlisted_open_tool(additional):
    from services.tools.registry import ToolRegistry

    template = build_capability_catalog().require('social_crawler')
    schema = template.to_schema()
    schema['function']['name'] = 'probe_autodiscovery'
    parameters = schema['function']['parameters']
    assert 'additionalProperties' not in parameters
    if additional is not None:
        parameters['additionalProperties'] = additional
    isolated = replace(template, name='probe_autodiscovery', schema=schema, legacy_validation_schema=None)
    with pytest.raises(AssertionError, match='probe_autodiscovery.*open field lost or rejected'):
        check_catalog(ToolRegistry([isolated]))


def test_control_sources_by_host():
    from types import SimpleNamespace
    from tests.test_task_execution_reducer import state
    from services.skills.runtime import SKILL_CONTROL_TOOLS, READ_SKILL_ASSET_SCHEMA
    from services.task_execution import model_bridge, request_resolution

    def check(expected, definitions):
        names = [item['function']['name'] for item in definitions]
        assert sorted(names) == sorted(expected), (expected.symmetric_difference(names), names)

    current = state(image_binding_version=3)
    controls = controller.TaskController(current, owner_task_id=current.root_task_id, commit=AsyncMock()).schemas()
    check(model_bridge.TASK_CONTROL_TOOLS, [*controls, bootstrap.START_TASK_SCHEMA, requirement_changes.SCHEMA])
    assert direct_loop.READ_CONTROLS <= controller.CONTROL_INPUTS.keys()
    check(SKILL_CONTROL_TOOLS, [ACTIVATE_SKILL_SCHEMA, DEACTIVATE_SKILL_SCHEMA, READ_SKILL_ASSET_SCHEMA])
    ordinary = SimpleNamespace(chat_input_facts={'text': 'hello'})
    common = [*content_tools.SCHEMAS, request_resolution.RESPONSE_SCHEMA]
    check(content_tools.controls(ordinary), common)
    check(content_tools.controls(None), [*common, request_resolution.selection_schema()])
    check({'update_task_plan', 'resume_task_execution'}, [direct_loop.PLAN_SCHEMA, direct_loop.RESUME_SCHEMA])


def test_builtin_search_displaces_only_the_local_search_function():
    from services.adapters.dashscope.responses import BUILTIN_TOOLS

    registry = build_legacy_catalog()
    tools = [project_model_tool(registry.require(name).to_schema()) for name in ('web_search', 'file_search')]
    assert 'qwen3.8-flash' in BUILTIN_TOOLS
    for model, builtins in BUILTIN_TOOLS.items():
        for enabled in (True, False):
            adapter = DashScopeChatAdapter(api_key='test', model=model, builtin_tools_enabled=enabled)
            assert adapter.supports_builtin_search is enabled, model
            sent = response_tools(tools, builtins if adapter.supports_builtin_search else ())
            assert [t['type'] for t in sent].count('web_search') == int(enabled), model
            names = sorted(t['name'] for t in sent if t['type'] == 'function')
            assert names == (['file_search'] if enabled else ['file_search', 'web_search']), model


def test_action_surface_detects_forbidden_advertising():
    from services.agent.agent_reach.contracts import READ_ACTIONS, WRITE_ACTIONS
    from tests.test_action_offers import CHANGES, REACH, TASK, schemas, scope

    registry = build_legacy_catalog()
    domains = {'agent_reach': (REACH, READ_ACTIONS, WRITE_ACTIONS), 'scheduled_task': (TASK, {'list'}, CHANGES)}
    actual = {(s.policy_rules.action_rule, s.name) for s in registry.specs()
              if s.domain != 'erp' and s.policy_rules.action_rule}
    assert actual == {(rule, target[0]) for rule, target in domains.items()}
    for name, reads, writes in domains.values():
        for ctx, allowed in [(scope(), reads | writes), (scope(action_limit='read'), reads)]:
            tool = {'type': 'function', 'function': schemas(registry, ctx)[name]}

            def check(function):
                actions = function['parameters']['properties']['action']['enum']
                assert sorted(actions) == sorted(allowed), (name, 'enum', actions)
                for forbidden in writes - allowed:
                    assert forbidden not in json.dumps(function), (name, 'guidance', forbidden)

            offered, response = _wire_tools(tool)
            for function in (offered[0]['function'], response):
                check(function)
                if allowed == reads:
                    forbidden = sorted(writes)[0]
                    changed = copy.deepcopy(function)
                    changed['parameters']['properties']['action']['enum'].append(forbidden)
                    with pytest.raises(AssertionError, match=f'{name}.*enum'):
                        check(changed)
                    with pytest.raises(AssertionError, match=f'{name}.*guidance.*{forbidden}'):
                        check({**function, 'description': function['description'] + ' ' + forbidden})
                    check(function)


async def test_search_requires_query_before_dispatch():
    from services.agent.agent_reach.contracts import ReachRequest
    from services.tools import ToolCall
    from services.tools.dispatcher import ToolDispatcher
    from services.tools.execution import ToolExecutionService
    from tests.test_action_offers import REACH, request, scope

    receiver = AsyncMock(return_value='found')
    service = ToolExecutionService(build_legacy_catalog(), ToolDispatcher({('legacy', REACH): receiver}))
    valid = request('search')
    missing = {key: value for key, value in valid.items() if key != 'query'}
    with pytest.raises(ValidationError, match='query'):
        ReachRequest.model_validate(missing)
    for key, args in [('before', valid), ('missing', missing), ('after', valid)]:
        receiver.reset_mock()
        result = await service.execute(ToolCall(key, REACH, args), scope())
        if key == 'missing':
            assert result.execution.status == 'not_started'
            assert result.decision.reason == 'invalid_agent_reach_arguments'
            assert result.error.kind == 'TOOL_POLICY_DENIED'
            receiver.assert_not_called()
        else:
            assert result.raw == 'found'
            receiver.assert_awaited_once_with(valid)


@pytest.mark.parametrize('materialize', [False, True])
async def test_copy_effect_and_explicit_value_reach_receiver(materialize):
    from services.agent.tool_args_validator import validate_tool_args
    from services.tools import ToolCall
    from services.tools.action_rules import resolve_action
    from services.tools.dispatcher import ToolDispatcher
    from services.tools.execution import ToolExecutionService
    from tests.test_tool_policy import context

    name = 'knowledge_read'
    registry = build_legacy_catalog()
    spec = registry.require(name)
    ctx = context(feature_flags={'knowledge_refs_present': True})
    receiver = AsyncMock(return_value='read')
    service = ToolExecutionService(registry, ToolDispatcher({('legacy', name): receiver}))
    tool = project_model_tool(spec.to_schema())
    args = dict(root_handle='root', item_handles=['file'], materialize=materialize)

    def check(declaration, received):
        assert received.get('materialize') is materialize, 'knowledge_read.materialize'
        assert resolve_action(declaration, received).derived_effects == (
            ('workspace_artifacts',) if materialize else ()
        ), 'knowledge_read.workspace_artifacts'

    offered, response = _wire_tools(tool)
    for index, offer in enumerate((offered, {response['name']: response})):
        received, error = validate_tool_args(name, copy.deepcopy(args), offer, model_entrypoint=True)
        assert error is None
        check(spec, received)
        if materialize:
            drift = replace(spec, policy_rules=replace(spec.policy_rules, optional_effects=()))
            with pytest.raises(AssertionError, match='knowledge_read.workspace_artifacts'):
                check(drift, received)
        else:
            with pytest.raises(AssertionError, match='knowledge_read.materialize'):
                check(spec, {k: v for k, v in received.items() if k != 'materialize'})
        receiver.reset_mock()
        result = await service.execute(ToolCall(str(index), name, received), ctx)
        assert result.raw == 'read'
        receiver.assert_awaited_once_with(args)
        check(spec, receiver.await_args.args[0])
