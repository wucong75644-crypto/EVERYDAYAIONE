"""One verified output binding, independent of compatible writer load order."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from services.skills.coordination import ActionContext, CompositionConflict, validate_configuration
from services.task_execution import content_objects as co
from services.task_execution.contracts import TaskError
from services.task_execution.direct_loop import verify_image_method, retire_saved_image_method
from services.task_execution.inline_image_action import allowed_for_offer
from services.tools.catalog import build_capability_catalog
from tests.test_content_objects import document, ref
from tests.test_model_directed_loop import case
from tests.test_skill_coordination import TOOLS, prepared, workflow
from tests.test_skill_runtime import activate, item, state
from tests.test_task_execution_model_bridge import call


async def writers(*, mixed=False, action='plan'):
    protocol = workflow('image.prompt', 'image.prompting')
    proposals = [item(key, tools=TOOLS, coordination=workflow() if mixed and key == 'second' else protocol,
                      task_stage={'output_profile': 'content-blocks-v1', 'restriction_scope': 'phase'})
                 for key in ('first', 'second')]
    skills, source = await prepared(*proposals, action=action)
    for candidate in proposals:
        assert (await skills.activate(activate(candidate.skill_key)))['ok']
    return skills, source


@pytest.mark.parametrize('mixed', [False, True])
async def test_compatible_writers_are_composable_and_replayable(mixed):
    skills, source = await writers(mixed=mixed, action='other')
    skills.set_action(ActionContext(action='plan'))
    assert skills.workflow_method('image.prompting') == 'image.prompt'
    assert not skills.filter_protocol_tools([{'function': {'name': 'plan_ecommerce_images'}}])
    if not mixed:
        assert not skills.composition.owners
        with pytest.raises(CompositionConflict):
            validate_configuration([p.model_copy(update={'sources': ('scheduled',)})
                                    for p in skills.composition.participants])
    restored = state(source, platform_tool_names=TOOLS)
    await restored.initialize(deepcopy(skills.checkpoint()))
    assert restored.checkpoint() == skills.checkpoint()
    assert set(restored.active) == {'first', 'second'}


@pytest.mark.parametrize('chosen', ['first', 'second'])
async def test_only_selected_method_binds_then_revision_preserves_binding(chosen):
    r, *_ = case()
    r.skill_runtime, _ = await writers()
    registry = build_capability_catalog()
    schema = co.save_schema(r)['function']['parameters']
    assert set(schema['properties']['method_skill_id']['enum']) == {'first', 'second'}
    original = deepcopy(schema)
    assert co.offer_draft_method(r, {'parameters': schema}) and schema == original
    validator = Draft202012Validator(schema)
    validator.validate({'text': '两种查验方法的摘要', 'method_skill_id': chosen})
    assert not validator.is_valid({'text': '缺少标识'})
    for args, error in [({}, 'CONTENT_METHOD_SELECTION_REQUIRED'),
                        ({'method_skill_id': 'not-active'}, 'CONTENT_METHOD_NOT_ACTIVE')]:
        with pytest.raises(TaskError, match=error):
            co.save(r, call(co.SAVE, {'document': document(), **args}), registry)
        assert r.task_execution_state is None
    draft = call(co.SAVE, dict(document=document(), method_skill_id=chosen))
    saved, artifact, before, _ = co.save(r, draft, registry)
    assert artifact.image_method.skill_key == chosen
    assert artifact.image_method.package_id == r.skill_runtime.directory[chosen].package_id
    assert not saved.operations
    r.skill_runtime = retire_saved_image_method(r, saved)
    assert set(r.skill_runtime.active) == {'first', 'second'} - {chosen}
    assert set(r.skill_runtime.resident) == {chosen}
    r.task_execution_state = saved
    assert co.save(r, draft, registry)[1] == artifact
    row, = co.catalog(saved)
    patch = dict(base=ref(row, 2), updates=[dict(item_index=2, item=dict(body='新版第二稿'))])
    with pytest.raises(ValueError, match='CONTENT_METHOD_REBIND_FORBIDDEN'):
        co.save(r, call(co.SAVE, dict(**patch, method_skill_id='first'), 'edit'), registry)
    revised, current, after, _ = co.save(r, call(co.SAVE, patch, 'edit'), registry)
    assert current.image_method.skill_key == chosen
    assert current.image_method.revision == artifact.image_method.revision
    await verify_image_method(r, revised, current.id)
    assert after.items[0] == before.items[0] and after.items[2] == before.items[2]
    head, = co.catalog(revised)
    compiled, _ = co.compile_input(revised, 'generate_image', {}, ref(head, 2))
    assert compiled['prompt'] == '新版第二稿'
    assert compiled['references'] == [{'message_id': 'original', 'content_index': 1, 'role': '原产品'}]
    assert not revised.operations


@pytest.mark.parametrize(('intent', 'available'), [
    ('generate', True), ('edit', True), ('write', False), ('write_then_submit_images', False),
    ('execute_saved', False), (None, False)])
async def test_direct_entry_uses_current_intent_without_superseding_a_saved_target(monkeypatch, intent, available):
    from services.handlers.chat import content_tools
    monkeypatch.setattr('core.config.get_settings', lambda: SimpleNamespace(chat_inline_image_enabled=True))
    monkeypatch.setattr(content_tools, 'semantic_intent', lambda *_: intent)
    skills, _ = await writers()
    r = SimpleNamespace(skill_runtime=skills, task_execution_state=None)
    assert allowed_for_offer(r, request=object(), server_image_plan=False, reuse_source=False) == available
    assert not allowed_for_offer(r, request=object(), server_image_plan=False, reuse_source=True)
    assert not allowed_for_offer(r, request=object(), server_image_plan=True, reuse_source=False)


@pytest.mark.parametrize('invalid', [None, 'not-active', 'misplaced'])
async def test_visible_draft_can_repair_only_a_missing_or_invalid_method(invalid):
    from tests.test_prompt_items_delivery import prompt_case, delivery_document, TEXTS
    from tests.test_content_objects import run_content_loop
    from tests.test_save_parameter_repair import chunks
    from services.task_execution import save_parameter_repair as repair

    r, p, h, q = await prompt_case()
    r.skill_runtime, _ = await writers()
    draft = delivery_document(TEXTS[:2])
    attempts = []

    async def model(**kwargs):
        fields = next(t['function']['parameters']['properties'] for t in kwargs['tools']
                      if t['function']['name'] == co.SAVE)
        attempts.append(set(fields))
        if len(attempts) == 1:
            assert set(fields['method_skill_id']['enum']) == {'first', 'second'}
            args = {'document': draft}
            if invalid == 'misplaced':
                draft['items'][1]['method_skill_id'] = 'second'
            elif invalid:
                args['method_skill_id'] = invalid
        else:
            assert len(attempts) == 2 and set(fields) == {'repair'}
            pending = repair.read(r)
            assert list(pending['paths']) == ['/method_skill_id']
            args = {'repair': {'proposal_ref': pending['proposal_ref'], 'patches': [
                {'op': 'set', 'path': '/method_skill_id', 'value': 'second'}]}}
            if invalid == 'misplaced':
                args['repair']['patches'].append({'op': 'remove', 'path': '/document/items/1/method_skill_id'})
        for chunk in chunks(args):
            yield chunk

    await run_content_loop(r, p, h, q, model)
    assert len(attempts) == 2
    artifact, = co.objects(r.task_execution_state)
    assert artifact.image_method.skill_key == 'second'
    saved = co.ContentRecord.model_validate_json(artifact.inline_text)
    assert [row.blocks[0].text for row in saved.document.items] == TEXTS[:2]
    h._execute_tool_calls.assert_not_awaited()


async def test_format_only_writer_cannot_coauthor_an_exclusive_server_plan():
    writer = item('writer', tools=TOOLS, coordination={'kind': 'guidance'},
                  task_stage={'output_profile': 'content-blocks-v1', 'restriction_scope': 'phase'})
    server = item('server', tools=TOOLS, coordination=workflow('ecommerce.server_plan'))
    skills, _ = await prepared(server, writer)
    assert (await skills.activate(activate('server')))['ok']
    before = skills.checkpoint()
    failure = await skills.activate(activate('writer'))
    assert failure['code'] == 'SKILL_WORKFLOW_CONFLICT'
    assert skills.checkpoint() == before


@pytest.mark.parametrize('mixed', [False, True])
async def test_no_implicit_writer_even_with_different_method_roles(mixed):
    r, *_ = case()
    r.skill_runtime, _ = await writers(mixed=mixed, action='other')
    r.skill_runtime.set_action(ActionContext(action='plan'))
    registry = build_capability_catalog()
    choices = co.save_schema(r)['function']['parameters']['properties']['method_skill_id']
    assert set(choices['enum']) == {'first', 'second'} and 'default' not in choices
    with pytest.raises(TaskError, match='CONTENT_METHOD_SELECTION_REQUIRED'):
        co.save(r, call(co.SAVE, {'document': document()}), registry)
    assert r.task_execution_state is None
    for key in ('second', 'first'):
        _, artifact, *_ = co.save(r, call(co.SAVE, {'document': document(), 'method_skill_id': key}), registry)
        assert artifact.image_method.skill_key == key


def test_current_declaration_precedes_historical_identity_and_binding_replay_stays_exact():
    from services.task_execution.contracts import MethodBinding
    from services.task_execution.methods import PROFILES, binding_profile, profile_for

    for (package, key, revision, checksum), (profile, retire) in PROFILES.items():
        active = SimpleNamespace(revision=revision, body_sha256=checksum)
        old = item(key).model_copy(update={'package_id': package})
        assert profile_for(old, active) == (profile, retire, 'reviewed')
        current = item(key, task_stage={'output_profile': 'content-blocks-v1', 'restriction_scope': 'phase'})
        current = current.model_copy(update={'package_id': package})
        assert profile_for(current, active) == ('content-blocks-v1', True, 'declared')
        binding = MethodBinding(package_id=package, skill_key=key, revision=revision, body_sha256=checksum,
                                profile_id=profile, retire_on_complete=retire, requirement_ids=('req',))
        assert binding_profile(MethodBinding.model_validate_json(binding.model_dump_json())) == (profile, retire)
        with pytest.raises(TaskError, match='TASK_METHOD_PROFILE_UNAVAILABLE'):
            binding_profile(binding.model_copy(update={'body_sha256': '0' * 64}))


def test_bound_planner_can_resume_without_reviving_on_fresh_chat():
    from services.skills.resolver import SkillResolver
    from tests.test_skill_resolver import context

    ctx = context(task_mode='smart')
    planner = item('ecommerce-main-images')
    current = item('writer')
    resolver = SkillResolver()
    assert resolver.select(ctx, [planner, current]) == [current]
    assert resolver.select(ctx, [planner], restoring=True) == [planner]
    assert resolver.select(ctx, [planner], bound_server_planning=True) == [planner]
    assert resolver.select(ctx, [planner]) == []
    personal = planner.model_copy(update={'scope_kind': 'personal', 'assignment_org_id': None,
                                          'package_user_id': ctx.actor_user_id})
    assert resolver.select(ctx, [personal]) == [personal]
