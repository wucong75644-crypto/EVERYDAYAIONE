"""Exercise the unassigned catalog source against the local resolver and chat runtime."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from schemas.message import ImagePart
from services.skills.contracts import PackageCreate, PublishRevision
from services.skills.resolver import SkillResolver
from services.skills.selection import SkillSelection
from services.skills.storage import SkillStorage
from services.task_execution import content_objects as co
from services.task_execution.image_reference_catalog import for_runtime
from services.task_execution.methods import profile_for
from tests.test_chat_input_facts import fresh_host, run_fresh_steps
from tests.test_content_objects import ref
from tests.test_skill_delivery_reliability import reference_document
from tests.test_skill_resolver import candidate, context
from tests.test_skill_runtime import Source


KEY = 'reference-image-prompts'


def read_skill(version):
    path = Path(__file__).parents[2] / 'examples/skills/catalog/platform' / KEY / version / 'SKILL.md'
    raw = path.read_bytes()
    publication = PublishRevision(revision=version, content_sha256=sha256(raw).hexdigest(),
                                  body_sha256=sha256(raw.split(b'---\n', 2)[2]).hexdigest())
    return SkillStorage.validate_bytes(
        PackageCreate(skill_key=KEY, source='platform', scope_kind='platform'), publication, raw)


def test_v6_visibility_does_not_extend_to_direct_image_modes():
    assert not read_skill('v5').catalog_metadata.model_selectable
    skill = read_skill('v6')
    skill.catalog_metadata.require_writable_scope()
    item = candidate(skill_key=KEY, revision=skill.revision, description=skill.summary,
                     catalog_metadata=skill.catalog_metadata)
    for mode in ('image-i2i', 'image-t2i', 'image-ecom', 'video'):
        assert not SkillResolver().select(context(task_mode=mode), [item])
    assert not SkillResolver().select(context(enabled_feature_flags=set()), [item])


@pytest.mark.asyncio
@pytest.mark.parametrize('manual,count', [(True, 5), (False, 6)])
async def test_reference_prompts_v6_activation_and_draft_delivery(monkeypatch, manual, count):
    # Exercise the legacy per-item wire independently of the installed revision.
    monkeypatch.setenv('CONTENT_MARKDOWN_COMPLETE_ENABLED', 'false')
    skill = read_skill('v6')
    item = candidate(skill_key=KEY, revision=skill.revision, description=skill.summary,
                     catalog_metadata=skill.catalog_metadata)
    source = Source(SkillResolver().select(context(), [item]))
    source.load.side_effect = None
    source.load.return_value = skill
    runtime, prepared, handler, request, row = fresh_host(f'请写{count}套参考图提示词，先看稿')
    request = replace(request, content=[*request.content, ImagePart(name='商品.png', workspace_path='product.png')])
    image = dict(message_id=row['message_id'], content_index=1)
    row['images'] = [dict(name='商品.png', reference=image)]
    material = dict(reference=for_runtime(runtime).encode(image), role='商品参考图', usage='input')
    steps = []
    if manual:
        request = replace(request, selected_skill=SkillSelection(skill_id=KEY, revision='v6'))
    else:
        steps.append(('activate_skill', dict(skill_id=KEY)))
    authored = reference_document(count)
    for entry in authored['items']:
        entry['materials'] = [material]
        entry['blocks'][0]['purpose'] = 'input'
    steps.append((co.SAVE, dict(document=authored, confirmation=dict(tool='generate_image', wait_all=True))))
    saved_states = []
    native_save = co.save

    def snapshot(*args, **kwargs):
        result = native_save(*args, **kwargs)
        saved_states.append(result[0])
        return result

    monkeypatch.setattr(co, 'save', snapshot)
    host = (runtime, prepared, handler, request, row)
    assert not await run_fresh_steps(monkeypatch, host, steps, source=source)
    source.load.assert_awaited_once()
    state, = saved_states
    saved, = co.catalog(state)
    assert len(saved['items']) == count
    artifact, _, _ = co.load(state, ref(saved))
    assert co.ContentRecord.model_validate_json(artifact.inline_text).confirmation_items == tuple(range(1, count + 1))
    for index, row in enumerate(authored['items'], 1):
        _, _, actual = co.load(state, ref(saved, index))
        assert actual.blocks[0].text == row['blocks'][0]['text']
        native, _ = co.compile_input(state, 'generate_image', {}, ref(saved, index))
        assert native['prompt'].endswith(actual.blocks[0].text)
        assert native['mode'] == 'image_to_image'
        assert native['references'] == [{'message_id': image['message_id'],
                                         'content_index': 1, 'role': '商品参考图'}]
    completed = runtime.skill_runtime.resident[KEY]
    assert completed.body_sha256 == skill.body_sha256
    assert profile_for(item, completed) == ('reference-prompts-v1', True, 'declared')
    assert not completed.effective_allowed_tool_names
    assert not state.operations
    handler._execute_tool_calls.assert_not_awaited()
