"""Smart-chat handover must follow the actual, authorized catalog."""
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from services.skills.contracts import PackageCreate, PublishRevision
from services.skills.resolver import SkillResolver
from services.skills.storage import SkillStorage
from services.handlers.chat.execution_engine import _apply_skill_context, _selected_planner
from services.tools import ToolPolicy, build_legacy_catalog
from services.tools.runtime_context import catalog_context
from tests.test_skill_resolver import candidate, context
from tests.test_skill_runtime import Source, state

SERVER = 'plan_ecommerce_images'


def unbound_ceiling(tools):
    from dataclasses import replace
    from services.skills.capability_state import available_tool_names
    context = replace(catalog_context(None), authorized_tool_names=frozenset(tools),
                      feature_flags={'ecom_image_planning_enabled': True, 'chat_image_async_enabled': True})
    return available_tool_names(build_legacy_catalog(), context)


def published(key, revision):
    path = Path(__file__).parents[2] / 'examples/skills/catalog/platform' / key / revision / 'SKILL.md'
    raw = path.read_bytes()
    result = SkillStorage.validate_bytes(PackageCreate(skill_key=key, source='platform', scope_kind='platform'),
        PublishRevision(revision=revision, content_sha256=sha256(raw).hexdigest(),
                        body_sha256=sha256(raw.split(b'---\n', 2)[2]).hexdigest()), raw)
    result.catalog_metadata.require_writable_scope()
    for asset in result.resources.assets:
        data = (path.parent / asset.path).read_bytes()
        assert len(data) == asset.bytes and sha256(data).hexdigest() == asset.sha256
    return candidate(skill_key=key, revision=revision, description=result.summary,
                     catalog_metadata=result.catalog_metadata), result


def catalog():
    legacy, _ = published('ecommerce-main-images', 'v4')
    inline, body = published('ecommerce-image-prompts', 'v4')
    scope = context(enabled_feature_flags={'skill_catalog_enabled', 'skill_runtime_enabled',
                                           'ecom_image_planning_enabled', 'chat_image_async_enabled'})
    return scope, legacy, inline, body


def test_smart_chat_never_falls_back_to_platform_server_planning():
    scope, legacy, inline, body = catalog()
    assert 'save_task_text' in body.body and 'content_source' in body.body
    resolver = SkillResolver()
    assert resolver.select(scope, [legacy, inline]) == [inline]
    assert resolver.select(scope, [legacy]) == []
    assert resolver.select(scope, [legacy], restoring=True) == [legacy]
    workbench = scope.model_copy(update={'task_mode': 'image-ecom'})
    assert resolver.select(workbench, [legacy, inline]) == [legacy]
    for update in ({'required_permissions': ('missing',)}, {'model_selectable': False}, {'coordination': None}):
        unavailable = inline.model_copy(update={'catalog_metadata': inline.catalog_metadata.model_copy(update=update)})
        assert legacy not in resolver.select(scope, [legacy, unavailable])
    renamed = inline.model_copy(update={'skill_key': 'another-platform-method'})
    assert resolver.select(scope, [legacy, renamed]) == [renamed]


@pytest.mark.asyncio
async def test_ordinary_catalog_narrows_raw_policy_before_activation():
    scope, legacy, inline, _ = catalog()
    registry = build_legacy_catalog()
    source = Source(SkillResolver().select(scope, [legacy, inline]))
    skills = state(source, platform_tool_names={s.name for s in registry.specs()})
    await skills.initialize()
    assert not _selected_planner(skills)
    assert [c.skill_key for c in skills.activation_candidates()] == [inline.skill_key]
    from dataclasses import replace
    ctx = replace(catalog_context(None), feature_flags={'ecom_image_planning_enabled': True,
                                                        'chat_image_async_enabled': True})
    prepared = SimpleNamespace(execution_context=ctx, messages=[])
    policy = ToolPolicy(registry)
    assert not registry.check_access(SERVER, ctx, policy=policy).allowed
    _apply_skill_context(prepared, skills)
    assert not registry.check_access(SERVER, prepared.execution_context, policy=policy).allowed
    assert registry.check_access('generate_image', prepared.execution_context, policy=policy).allowed
    source.load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('manual', [False, True, 'session'])
async def test_catalog_body_authoring_and_execution_source(monkeypatch, manual):
    from dataclasses import replace
    from schemas.message import ImagePart
    from services.skills.selection import SkillSelection
    from services.task_execution import content_objects as co
    from services.task_execution.image_reference_catalog import for_runtime
    from tests.test_chat_input_facts import fresh_host, run_fresh_steps
    from tests.test_content_objects import ref

    scope, old, inline, body = catalog()
    source = Source(SkillResolver().select(scope, [old, inline]))
    source.load.side_effect = None
    source.load.return_value = body
    r, p, h, q, row = fresh_host('为蓝色笔袋策划两张主图，只写稿')
    q = replace(q, content=[*q.content, ImagePart(name='笔袋.png', workspace_path='bag.png')])
    image = dict(message_id=row['message_id'], content_index=1)
    row['images'] = [dict(name='笔袋.png', reference=image)]
    reference = for_runtime(r).encode(image)
    steps = []
    if manual == 'session':
        source.session_bindings.return_value = [inline]
    elif manual:
        q = replace(q, selected_skill=SkillSelection(skill_id=inline.skill_key, revision=inline.revision))
    else:
        steps.append(('activate_skill', dict(skill_id=inline.skill_key)))
    items = [dict(blocks=[dict(purpose='display', text='设计说明'), dict(purpose='input', text=prompt)],
                  materials=[dict(reference=reference, role='商品', usage='input')])
             for prompt in ('白色背景，展示蓝色笔袋正面。', '侧光，展示蓝色笔袋拉链。')]
    steps.append((co.SAVE, dict(document=dict(items=items), continue_execution=False)))
    saved = []
    save = co.save

    def observe(*args, **kwargs):
        result = save(*args, **kwargs)
        saved.append(result[0])
        return result

    monkeypatch.setattr(co, 'save', observe)
    assert not await run_fresh_steps(monkeypatch, (r, p, h, q, row), steps, source=source)
    source.load.assert_awaited_once()
    assert not p.ecom_workflow
    assert not r.skill_runtime.active
    assert r.skill_runtime.session_skill_ids == ((inline.skill_key,) if manual == 'session' else ())
    assert r.skill_runtime.resident[inline.skill_key].deferred_asset_ids == ("product-analysis-schema",)
    assert r.skill_runtime.resident[inline.skill_key].body_sha256 == body.body_sha256
    snapshot, = saved
    proof = snapshot.artifacts[-1].image_method
    assert proof.contract_source == 'declared' and proof.retire_on_complete
    assert proof.profile_id == 'content-blocks-v1' and proof.image_count == 2
    group, = co.catalog(snapshot)
    native, _ = co.compile_input(snapshot, 'generate_image', {}, ref(group, 2))
    assert native['prompt'] == items[1]['blocks'][1]['text']
    assert native['references'] == [dict(image, role='商品')]
    assert not snapshot.operations


@pytest.mark.asyncio
async def test_live_catalog_and_session_pin_move_together_but_bound_task_keeps_server(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from services.skills.runtime_source import ActorSkillSource
    from services.skills.selection import SkillSelection
    from tests.test_skill_runtime_source import source_context

    scope, legacy, inline, _ = catalog()
    rows = [legacy, inline]
    repository = SimpleNamespace(scope=object(), catalog_candidates=Mock(
        side_effect=lambda *, skill_key=None: [c for c in rows if not skill_key or c.skill_key == skill_key]))
    monkeypatch.setattr('services.skills.runtime_source.SkillRepository', lambda *_: repository)
    monkeypatch.setattr('services.skills.runtime_source.SkillBindingRepository', lambda *_: SimpleNamespace(
        bindings=lambda _: [legacy], candidate=lambda row: row))
    handler = SimpleNamespace(db=SimpleNamespace(pool=object()))
    actor = ActorSkillSource(handler, source_context(), SimpleNamespace())
    actor._resolution_context = AsyncMock(return_value=scope)
    old = SkillSelection(skill_id=legacy.skill_key, revision=legacy.revision)
    skills = state(actor, platform_tool_names={SERVER, 'generate_image'},
                   authorized_tool_names=unbound_ceiling({SERVER, 'generate_image'}))
    await skills.initialize()
    assert list(skills.directory.values()) == [inline]
    assert not skills.session_skill_ids and SERVER not in skills.effective_allowed_tool_names
    assert not await actor.discover_selection(old)
    actor.bound_server_planning = True
    assert legacy in await actor.discover()
    assert await actor.session_bindings() == [legacy]
    actor.bound_server_planning = False
    rows.remove(inline)
    assert not await actor.discover_selection(old)
    assert not await actor.session_bindings()


@pytest.mark.asyncio
async def test_replay_retains_the_original_directory_and_never_expands_permissions():
    scope, legacy, inline, _ = catalog()
    tools = {SERVER, 'generate_image', 'file_search'}
    for initial in ([legacy], [inline]):
        original = state(Source(initial), platform_tool_names=tools, authorized_tool_names=unbound_ceiling(tools))
        await original.initialize()
        replay_source = Source([inline])
        restored = state(replay_source, platform_tool_names=tools, authorized_tool_names=tools - {'generate_image'})
        await restored.initialize(original.checkpoint())
        replay_source.discover.assert_not_awaited()
        assert list(restored.directory.values()) == initial
        assert ('generate_image' not in restored.effective_allowed_tool_names)
        assert SERVER not in restored.effective_allowed_tool_names


@pytest.mark.asyncio
async def test_existing_pin_stays_removable_while_ineligible_for_new_chat(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4
    from services.skills.bindings import ConversationSkillBindings
    from services.skills.binding_repository import SkillBindingRepository

    scope, old, inline, _ = catalog()
    repo = Mock()
    repo.candidate = SkillBindingRepository.candidate
    binding_id = uuid4()
    repo.bindings.return_value = [dict(old.model_dump(), id=binding_id, available=True)]
    repo.catalog_candidates.return_value = [old, inline]
    monkeypatch.setattr('services.skills.bindings.SkillBindingRepository', lambda *_: repo)
    service = ConversationSkillBindings(SimpleNamespace(pool=None), None, str(scope.actor_user_id),
                                         uuid4(), str(scope.org_id), str(scope.actor_user_id))
    service._resolution_context = AsyncMock(return_value=scope)
    result, = await service.list()
    assert result.binding_id == binding_id and not result.available
    repo.catalog_candidates.return_value = [old]
    active, = await service.list()
    assert active.binding_id == binding_id and not active.available
    repo.remove_binding.assert_not_called()


@pytest.mark.asyncio
async def test_failed_activation_preserves_no_server_fallback_or_grant():
    from services.skills.contracts import SkillError
    from tests.test_skill_runtime import activate
    scope, legacy, inline, _ = catalog()
    source = Source(SkillResolver().select(scope, [legacy, inline]))
    source.load.side_effect = SkillError('SKILL_ACCESS_DENIED')
    runtime = state(source, platform_tool_names={SERVER, 'generate_image', 'web_search'},
                    authorized_tool_names=unbound_ceiling({SERVER, 'web_search'}))
    await runtime.initialize()
    result = await runtime.activate(activate(inline.skill_key))
    assert not result['ok'] and result['code'] == 'SKILL_ACCESS_DENIED'
    assert not runtime.active and runtime.effective_allowed_tool_names == {'web_search'}
    assert not (await runtime.activate(activate(legacy.skill_key)))['ok']
    source.load.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['session_revision', 'directory_budget'])
async def test_blocked_inline_never_reactivates_retired_chat_planner(monkeypatch, reason):
    from unittest.mock import AsyncMock, Mock
    from services.skills.runtime_source import ActorSkillSource
    from tests.test_skill_runtime_source import source_context

    scope, legacy, inline, _ = catalog()
    prior, _ = published(inline.skill_key, 'v3')
    pins = [prior] if reason == 'session_revision' else []
    if reason == 'directory_budget':
        inline = inline.model_copy(update={'description': '长' * 500})
        monkeypatch.setattr('services.skills.runtime.MAX_DIRECTORY_BYTES', 1024)
    assert legacy not in SkillResolver().select(scope, [legacy, inline])
    repository = SimpleNamespace(scope=object(), catalog_candidates=Mock(return_value=[legacy, inline]))
    monkeypatch.setattr('services.skills.runtime_source.SkillRepository', lambda *_: repository)
    monkeypatch.setattr('services.skills.runtime_source.SkillBindingRepository', lambda *_: SimpleNamespace(
        bindings=lambda _: pins, candidate=lambda row: row))
    actor = ActorSkillSource(SimpleNamespace(db=SimpleNamespace(pool=object())), source_context(), SimpleNamespace())
    actor._resolution_context = AsyncMock(return_value=scope)
    runtime = state(actor, platform_tool_names={SERVER, 'generate_image'})
    await runtime.initialize()
    assert list(runtime.directory.values()) == pins
    assert runtime.session_skill_ids == tuple(c.skill_key for c in pins)
    assert not runtime.activation_candidates()


@pytest.mark.asyncio
async def test_bound_ready_workflow_restores_exact_server_revision_and_plan_source(monkeypatch):
    import asyncio
    import json
    from dataclasses import replace
    from unittest.mock import AsyncMock, MagicMock, Mock
    from uuid import uuid4
    from services.agent.image.ecommerce_planner.workflow import WorkflowBinding, KEY
    from services.handlers.chat.execution_engine import _load_planner
    from services.skills.runtime import create_skill_runtime
    from services.skills.runtime_source import ActorSkillSource
    from tests.test_skill_runtime_source import source_context

    scope, legacy, inline, _ = catalog()
    task, plan, item, conversation = (str(uuid4()) for _ in range(4))
    ctx = replace(source_context(), task_id=task, conversation_id=conversation,
                  feature_flags={'ecom_image_planning_enabled': True, 'chat_image_async_enabled': True})
    pin = dict(skill_key=legacy.skill_key, package_id=str(legacy.package_id), revision=legacy.revision,
               body_sha256=published(legacy.skill_key, legacy.revision)[1].body_sha256)
    old = WorkflowBinding(kind='main_images', root_task_id=task, window_task_id=task, mode='input',
                          generation_run_id=str(uuid4()), intent='execute_saved', plan_id=plan, skill=pin)
    request = SimpleNamespace(task_id=task, user_id=ctx.actor_user_id, conversation_id=conversation,
                              params={}, replay_context=None, selected_skill=None)
    runtime = SimpleNamespace(turn_id=task, skill_coordination=True, skill_runtime=None,
                              cancellation_event=asyncio.Event(), chat_input_facts={'current': True}, checkpoint_base={})
    prepared = SimpleNamespace(execution_context=ctx, messages=[])
    handler = SimpleNamespace(db=Mock(), org_id=ctx.org_id)
    query = MagicMock()
    for method in ['select', 'eq', 'single', 'maybe_single']:
        getattr(query, method).return_value = query
    query.execute.side_effect = [
        SimpleNamespace(data=dict(id=task, user_id=ctx.actor_user_id, org_id=ctx.org_id, conversation_id=conversation,
                                  status='running', input_message_id=str(uuid4()), request_params={KEY: old.model_dump(mode='json')})),
        SimpleNamespace(data=dict(role='user', content=[{'type': 'text', 'text': '第二个方案生成图片'}])),
        SimpleNamespace(data=dict(id=plan, status='ready', plan_revision=7,
                                  items=[dict(position=2, name='第二稿', item_id=item)]))]
    monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.ScopedDatabaseClient',
                        lambda *_: SimpleNamespace(table=lambda _: query))
    await _load_planner(handler, request, runtime, prepared, recover_previous=True)
    assert handler._ecom_workflow_pin == pin
    repo = Mock()
    repo.catalog_candidates.return_value = [inline]
    repo.pinned_candidates.return_value = [legacy]
    monkeypatch.setattr('services.skills.runtime_source.SkillRepository', lambda *_: repo)
    monkeypatch.setattr('services.skills.runtime_source.SkillBindingRepository', lambda *_: SimpleNamespace(bindings=lambda _: []))
    monkeypatch.setattr(ActorSkillSource, '_resolution_context', AsyncMock(return_value=scope))
    from core.config import get_settings
    settings = get_settings().model_copy(update=dict(skill_runtime_enabled=True, skill_catalog_enabled=True))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('services.tools.catalog.request_catalog', AsyncMock(return_value=build_legacy_catalog()))
    assert prepared.execution_context.feature_flags["ecom_workflow_bound"]
    skills = await create_skill_runtime(context=prepared.execution_context, runtime=runtime, handler=handler)
    repo.pinned_candidates.assert_called_once_with(legacy.skill_key, legacy.revision)
    assert skills.directory[legacy.skill_key] == legacy
    assert SERVER in skills.effective_allowed_tool_names
    message = json.loads(prepared.ecom_workflow.context_message()['content'].split('\n', 1)[1])
    assert message['items'][0]['plan_source'] == dict(plan_id=plan, revision=7, item_id=item)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['empty', 'released', 'shell', 'empty_legacy', 'shell_legacy'])
async def test_stale_entry_cannot_recreate_planning_or_consult_previous_tasks(monkeypatch, case):
    from dataclasses import replace
    from unittest.mock import AsyncMock, MagicMock, Mock
    from uuid import uuid4
    from services.agent.image.ecommerce_planner.workflow import WorkflowBinding, KEY
    from services.handlers.chat.execution_engine import _load_planner
    from tests.test_skill_runtime_source import source_context
    task, conversation = str(uuid4()), str(uuid4())
    ctx = replace(source_context(), task_id=task, conversation_id=conversation,
                  feature_flags={'ecom_image_planning_enabled': True, 'chat_image_async_enabled': True})
    old = WorkflowBinding(kind='main_images', root_task_id=task, window_task_id=task,
                          generation_run_id=str(uuid4()), skill={'skill_key': 'ecommerce-main-images'})
    hint = old.model_dump(mode='json')
    row = {}
    if case == 'released':
        row = {KEY: hint, '_skill_composition': {'turn_id': task, 'workflow_links': {}}}
    if case.startswith('shell'):
        row = {KEY: {**hint, 'skill': {}}}
    request = SimpleNamespace(task_id=task, user_id=ctx.actor_user_id, conversation_id=conversation,
                              params={KEY: hint}, replay_context=None, selected_skill=None)
    runtime = SimpleNamespace(turn_id=task, skill_coordination=not case.endswith('_legacy'), skill_runtime=None,
                              chat_input_facts=None if case.endswith('_legacy') else {'current': True},
                              checkpoint_base={KEY: hint, 'keep': True}, workflow_projection=hint)
    prepared = SimpleNamespace(execution_context=ctx, messages=[], ecom_workflow=None)
    handler = SimpleNamespace(db=Mock(), org_id=ctx.org_id, _ecom_workflow_pin=old.skill)
    query = MagicMock()
    for method in ['select', 'eq', 'single']:
        getattr(query, method).return_value = query
    query.execute.return_value = SimpleNamespace(data=dict(id=task, user_id=ctx.actor_user_id, org_id=ctx.org_id,
        conversation_id=conversation, status='running', input_message_id=str(uuid4()), request_params=row))
    table = Mock(return_value=query)
    classify = AsyncMock()
    monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.ScopedDatabaseClient',
                        lambda *_: SimpleNamespace(table=table))
    monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.classify_workflow', classify)
    await _load_planner(handler, request, runtime, prepared, recover_previous=True)
    table.assert_called_once_with('tasks')
    classify.assert_not_awaited()
    assert runtime.checkpoint_base == {'keep': True} and not runtime.workflow_projection
    assert KEY not in request.params and handler._ecom_workflow_pin is None
    assert not prepared.ecom_workflow and not prepared.execution_context.feature_flags.get('ecom_workflow_bound')
    assert not build_legacy_catalog().check_access(SERVER, prepared.execution_context,
                                                   policy=ToolPolicy(build_legacy_catalog())).allowed


@pytest.mark.asyncio
async def test_professional_pair_then_select_second_in_fresh_chat(monkeypatch):
    from tests.test_reference_followup_chain import exercise_reference_chain
    _, _, skill, body = catalog()
    source = Source([skill])
    source.load.side_effect = None
    source.load.return_value = body
    monkeypatch.setattr('services.skills.runtime_source.ActorSkillSource', lambda *_: source)
    await exercise_reference_chain(monkeypatch, skill, '商品分析协议原文', True, 'automatic', direct_pair=True)


@pytest.mark.asyncio
async def test_professional_asset_is_actually_loaded_on_request(tmp_path):
    from unittest.mock import AsyncMock
    from tests.test_skill_runtime import activate
    from tests.test_skill_on_demand_assets import request

    _, _, skill, body = catalog()
    source = Source([skill])
    source.load.side_effect = None
    source.load.return_value = body
    storage = SkillStorage(str(Path(__file__).parents[2] / 'examples/skills/catalog'), workspace_root=str(tmp_path))
    source.load_assets = AsyncMock(side_effect=lambda _, validated, ids: storage.read_assets(validated, ids))
    runtime = state(source, maximum_body=262144, maximum_rendered=393216, maximum_turn_rendered=1048576)
    await runtime.initialize()
    assert (await runtime.activate(activate(skill.skill_key)))['ok']
    source.load_assets.assert_not_awaited()
    asset, = body.resources.assets
    data = storage.read_assets(body, [asset.id])[asset.id]
    assert data not in runtime.active[skill.skill_key].rendered
    assert (await runtime.read_asset(request(skill.skill_key, asset.id)))['ok']
    assert data in runtime.active[skill.skill_key].rendered
    source.load_assets.assert_awaited_once()


@pytest.mark.asyncio
async def test_declared_method_remains_until_last_batch(monkeypatch):
    from services.task_execution import content_objects as co
    from tests.test_chat_input_facts import fresh_host, run_fresh_steps

    _, _, skill, body = catalog()
    source = Source([skill])
    source.load.side_effect = None
    source.load.return_value = body
    host = fresh_host('分两批写两套主图方案。')
    steps = [('activate_skill', dict(skill_id=skill.skill_key))]
    for index in (1, 2):
        item = dict(blocks=[dict(purpose='input', text=f'第{index}稿，产品居中。')])
        steps.append((co.SAVE, dict(document=dict(items=[item]), delivery_complete=index == 2,
                                    continue_execution=False)))
    saves = []
    original = co.save

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        saves.append(result[1].image_method)
        return result

    monkeypatch.setattr(co, 'save', observe)
    assert not await run_fresh_steps(monkeypatch, host, steps, source=source)
    assert len(saves) == 2 and all(method and method.skill_key == skill.skill_key for method in saves)
    assert skill.skill_key in host[0].skill_runtime.resident
