import json

from services.handlers.chat.execution_engine import _apply_skill_context, _execute_skill_batch
from services.handlers.chat.execution_sink import CollectingExecutionSink
from tests.test_skill_runtime import Source, state, activate
from tests.test_skill_runtime_actor import actor, prepared, call


async def test_method_scope_is_not_discovery_or_image_intent():
    p, skills = prepared(), state(Source(body='report'))
    await skills.initialize()
    assert (await skills.activate(activate()))['ok']
    _apply_skill_context(p, skills)
    assert p.execution_context.authorized_tool_names == {'file_search'}
    assert not p.tool_context.discovered_tools
    text = json.dumps(skills.model_messages(p.messages, []), ensure_ascii=False)
    assert '生图' not in text and '写提示词' not in text


async def test_failed_history_does_not_veto_new_proposal():
    p, runtime = prepared(), actor()
    skills = runtime.skill_runtime = state()
    await skills.initialize()
    blocks = [{'type': 'skill_step', 'candidate_skill_id': 'report', 'status': 'failed'}]
    await _execute_skill_batch(prepared=p, calls=[call()], runtime=runtime, blocks=blocks,
        sink=CollectingExecutionSink(), start_times={}, turn=0, next_model_round=1, repeated_tool_call_guard=None)
    assert 'report' in skills.active
    assert blocks[0]['status'] == 'failed'


async def test_required_capability_is_projected_only_while_loaded():
    from services.handlers.chat.execution_engine import _turn_registry
    from tests.test_skill_resolver import candidate
    from tests.test_chat_execution_engine import _request
    p, runtime = prepared(), actor()
    source = Source([candidate(catalog_metadata={
        'model_selectable': True, 'tool_scope': {'mode': 'inherit'},
        'required_capabilities': ['workspace.file.search']})])
    skills = runtime.skill_runtime = state(source)
    await skills.initialize()
    assert (await skills.activate(activate()))['ok']
    _apply_skill_context(p, skills)
    assert _turn_registry(p, runtime, _request())[2] == {'file_search'}
    assert (await skills.deactivate('{"skill_id":"report"}'))['ok']
    _apply_skill_context(p, skills)
    assert not _turn_registry(p, runtime, _request())[2]


async def test_temporary_planner_exit_drops_checkpoint_but_order_is_locked():
    from dataclasses import replace
    from uuid import uuid4
    from services.handlers.chat.execution_engine import _exit_schema
    from tests.test_skill_image_routing import flow, WorkflowBinding
    from tests.test_skill_runtime import item
    key = 'ecommerce-main-images'
    server = item(key, tools=('plan_ecommerce_images',), coordination={
        'kind': 'workflow', 'claims': [
            {'scope': 'image.planning', 'method': 'ecommerce.server_plan', 'actions': ['plan']}]})
    runtime, p = actor(), prepared()
    runtime.skill_coordination = True
    runtime.chat_input_facts = {'current': True}
    p.execution_context = replace(p.execution_context, feature_flags={'ecom_workflow_bound': True})
    skills = runtime.skill_runtime = state(Source([server]), platform_tool_names={'plan_ecommerce_images'})
    await skills.initialize()
    w = p.ecom_workflow = flow()
    w.runtime = runtime
    w.request.params = {}
    w.request.replay_context = None
    w.allow_server_planning = True
    w.value = WorkflowBinding(kind='main_images', root_task_id=str(uuid4()),
                              window_task_id=w.request.task_id, generation_run_id=str(uuid4()))
    w.save = type(w).save.__get__(w)
    p.messages.append({'role':'user', 'content':'[Server main-image workflow]'})
    async def send(name):
        await _execute_skill_batch(prepared=p, calls=[call(name, json.dumps({'skill_id':key}), name)],
            runtime=runtime, blocks=[], sink=CollectingExecutionSink(), start_times={}, turn=0,
            next_model_round=1, repeated_tool_call_guard=None)
    await send('activate_skill')
    assert runtime.checkpoint_base['_ecom_workflow']['skill']['skill_key'] == key
    assert _exit_schema(runtime, w)['function']['parameters']['properties']['skill_id']['enum'] == [key]
    w.value.plan_id = str(uuid4())
    assert _exit_schema(runtime, w) is None
    await send('deactivate_skill')
    assert key in skills.active
    assert p.execution_context.feature_flags['ecom_workflow_bound']
    w.value.plan_id = None
    await send('deactivate_skill')
    assert not skills.active and not skills.composition.workflow_links
    assert not p.execution_context.feature_flags['ecom_workflow_bound']
    assert '_ecom_workflow' not in runtime.checkpoint_base and '_ecom_workflow' not in w.request.params
    assert p.ecom_workflow is None and {'role':'user', 'content':'[Server main-image workflow]'} in p.messages


async def test_legacy_activation_does_not_write_before_checkpoint():
    import pytest
    from unittest.mock import AsyncMock
    from tests.test_skill_image_routing import flow
    from tests.test_skill_runtime import item

    async def reject(*args):
        raise RuntimeError('checkpoint rejected')

    runtime, p = actor(reject), prepared()
    runtime.skill_coordination = False
    key = 'ecommerce-main-images'
    skills = runtime.skill_runtime = state(Source([item(key)]))
    await skills.initialize()
    w = p.ecom_workflow = flow()
    w.runtime = runtime
    w.allows_planning = AsyncMock(return_value=True)
    w.activated = AsyncMock()
    with pytest.raises(RuntimeError, match='checkpoint rejected'):
        await _execute_skill_batch(prepared=p, calls=[call(args=activate(key))], runtime=runtime,
            blocks=[], sink=CollectingExecutionSink(), start_times={}, turn=0,
            next_model_round=1, repeated_tool_call_guard=None)
    assert not skills.active
    w.activated.assert_not_awaited()


async def test_reconnect_discards_exited_projection_from_merged_task_params(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from uuid import uuid4
    from tests.test_skill_image_routing import flow, WorkflowBinding
    from services.agent.image.ecommerce_planner.workflow import KEY
    w = flow()
    w.allow_server_planning = True
    w.runtime = actor()
    w.runtime.skill_coordination = True
    w.runtime.chat_input_facts = {'current': True}
    w.request.user_id, w.request.conversation_id = 'u', 'c'
    stale = WorkflowBinding(kind='main_images', root_task_id=w.request.task_id,
        window_task_id=w.request.task_id, generation_run_id=str(uuid4()),
        skill={'skill_key':'ecommerce-main-images'}).model_dump(mode='json')
    w.request.params = {KEY: stale}
    w.scope = query = MagicMock()
    for method in ('table', 'select', 'eq', 'single'):
        getattr(query, method).return_value = query
    query.execute.side_effect = [SimpleNamespace(data=dict(user_id='u', org_id=None, conversation_id='c',
        status='running', input_message_id='i', request_params={KEY: stale, '_skill_composition': {
            'turn_id': w.runtime.turn_id, 'workflow_links': {}}})), SimpleNamespace(data={'role':'user'})]
    monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.previous_chat_plan', lambda *args: None)
    await w.initialize()
    assert KEY not in w.request.params and not w.requires_server_binding()
    assert w.value is None and w.context_message() is None
    w.save.assert_not_awaited()


async def test_host_replacement_survives_exit_and_failed_checkpoint():
    from dataclasses import replace
    import pytest

    async def reject(*args):
        raise RuntimeError('checkpoint rejected')

    runtime, p = actor(reject), prepared()
    skills = runtime.skill_runtime = state()
    await skills.initialize()
    assert (await skills.activate(activate()))['ok']
    _apply_skill_context(p, skills)
    p.execution_context = replace(p.execution_context, authorized_tool_names={'web_search'})
    with pytest.raises(RuntimeError, match='checkpoint rejected'):
        await _execute_skill_batch(prepared=p, calls=[call('deactivate_skill', '{"skill_id":"report"}')],
            runtime=runtime, blocks=[], sink=CollectingExecutionSink(), start_times={}, turn=0,
            next_model_round=1, repeated_tool_call_guard=None)
    assert 'report' in skills.active and not skills.effective_allowed_tool_names
    assert not p.execution_context.authorized_tool_names
    assert (await skills.deactivate('{"skill_id":"report"}'))['ok']
    _apply_skill_context(p, skills)
    assert p.execution_context.authorized_tool_names == {'web_search'}


def test_personal_namesake_never_opens_platform_planner():
    from types import SimpleNamespace
    from services.handlers.chat.execution_engine import _planner_entry, _selected_planner
    from tests.test_skill_runtime import item
    key = 'ecommerce-main-images'
    request = SimpleNamespace(selected_skill=SimpleNamespace(skill_id=key), params={})
    assert not _planner_entry(request, actor())
    for manual in (True, False):
        skills = state()
        skills.manual_skill_id = key if manual else None
        skills.session_skill_ids = () if manual else (key,)
        skills.directory[key] = item(key).model_copy(update={'scope_kind': 'personal'})
        assert not _selected_planner(skills)
        skills.directory[key] = item(key)
        assert _selected_planner(skills)


async def test_revoked_required_tool_still_permits_exit():
    from dataclasses import replace
    from tests.test_skill_resolver import candidate

    runtime, p = actor(), prepared()
    skills = runtime.skill_runtime = state(Source([candidate(catalog_metadata={
        'model_selectable': True, 'tool_scope': {'mode': 'inherit'},
        'required_capabilities': ['workspace.file.search']})]))
    await skills.initialize()
    assert (await skills.activate(activate()))['ok']
    _apply_skill_context(p, skills)
    p.execution_context = replace(p.execution_context, authorized_tool_names={'web_search'})
    await _execute_skill_batch(prepared=p, calls=[call('deactivate_skill', '{"skill_id":"report"}')],
        runtime=runtime, blocks=[], sink=CollectingExecutionSink(), start_times={}, turn=0,
        next_model_round=1, repeated_tool_call_guard=None)
    assert not skills.active
    assert p.execution_context.authorized_tool_names == {'web_search'}


async def test_legacy_missing_binding_does_not_classify_intent():
    from unittest.mock import AsyncMock
    from tests.test_skill_image_routing import flow
    w = flow()
    w.identify = AsyncMock()
    assert not await w.allows_planning()
    w.identify.assert_not_awaited()


async def test_legacy_unconfirmed_checkpoint_never_adopts():
    from unittest.mock import AsyncMock
    import pytest

    runtime, p = actor(AsyncMock(return_value={'outcome':'unknown'})), prepared()
    runtime.skill_coordination = False
    skills = runtime.skill_runtime = state()
    skills.checkpoint_version = 1
    await skills.initialize()
    with pytest.raises(RuntimeError, match='SKILL_ACTIVATION_NOT_SAVED'):
        await _execute_skill_batch(prepared=p, calls=[call()], runtime=runtime, blocks=[],
            sink=CollectingExecutionSink(), start_times={}, turn=0, next_model_round=1,
            repeated_tool_call_guard=None)
    assert not skills.active and not runtime.skill_runtime.active and not p.messages
