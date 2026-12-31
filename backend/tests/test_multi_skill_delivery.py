"""Two published methods in one chat, single save, second item, persisted delivery."""
import json

import pytest

from core.db_scope import DatabaseAccessKind, DatabaseScope
from services.skills.binding_repository import SkillBindingRepository
from services.task_execution.content_objects import objects
from tests.test_chat_skill_trial import (
    RecordedTrial, _create_from_chat, _publish_and_verify, _select_second,
    environment, isolated_db, postgres_socket, socket_only,  # noqa: F401
)


async def run_multi_trial(monkeypatch, isolated_db, environment, request, trial):
    _, pinned, pinned_body = await _create_from_chat(monkeypatch, environment, 'content-blocks-v1')
    settings, chosen, body = await _create_from_chat(monkeypatch, environment, None, evaluator=trial)
    repository = SkillBindingRepository(environment.pool, DatabaseScope(
        str(environment.actor), None, DatabaseAccessKind.RUNTIME_ADMIN, request_id='trial-pin'))
    repository.add_binding(environment.conversation, pinned)
    trial.methods = {chosen.skill_key, pinned.skill_key}
    trial.preferred = chosen.skill_key
    trial.pinned_body = pinned_body
    state, facts, db = await _select_second(monkeypatch, environment, request, isolated_db,
                                            settings, chosen, body, True, evaluator=trial)
    artifact, = objects(state)
    assert artifact.image_method.skill_key == trial.calls['plan']['method_skill_id']
    assert artifact.image_method.skill_key in trial.methods
    await _publish_and_verify(monkeypatch, db, settings, facts, state, evaluator=trial)


class CombinedTrial(RecordedTrial):
    async def request(self, stage, messages, tools, choice):
        response = await super().request(stage, messages, tools, choice)
        if stage == 'create':
            create = next(t['function'] for t in tools if t['function']['name'] == 'prepare_skill_draft')
            assert '不从工具名' in create['parameters']['properties']['required_capabilities']['description']
            assert 'workflow_output_profile' in create['description'] and 'save_task_text' in create['description']
            assert '输出规格由平台管理' in create['description']
            assert '普通选稿' in create['description'] and '等批准' in create['description']
        if stage in {'plan', 'choose'}:
            uploads = [m['content'] for m in messages if m['role'] == 'user' and isinstance(m['content'], list)]
            assert [part['type'] for part in uploads[0]] == ['text', 'text', 'image_url']
            assert uploads[0][0]['text'] == self.plan_request
            assert uploads[0][-1]['image_url']['url'] == self.image_url
            assert any(str(m.get('content')).startswith('[Current visual input]') for m in messages)
        if stage == 'plan':
            assert self.pinned_body in str(messages)
            save = next(t['function'] for t in tools if t['function']['name'] == 'save_task_text')
            assert '用户或已选方法' in save['parameters']['properties']['confirmation']['description']
            assert '上传图可见不等于已绑定' in save['description']
            material_help = str(save['parameters']['properties']['document'])
            assert '逐项绑定原图' in material_help and '只交付文字时可省略' not in material_help
            assert 'document.items[].materials' in save['description']
            assert '"usage": "input"' in save['description'] and '"image_ref"' in save['description']
            assert '普通选稿' in save['description'] and '等待条件' in save['description']
            current = next(m['content'] for m in messages if str(m.get('content')).startswith('[Current Skill task]'))
            assert save['description'].splitlines()[0] in current
            assert 'method_skill_id' in save['description'].splitlines()[0]
            assert all(key in save['description'].splitlines()[0] for key in self.methods)
            assert set(save['parameters']['properties']['method_skill_id']['enum']) == self.methods
            fn = response['message']['tool_calls'][0]['function']
            fn['arguments'] = json.dumps({**json.loads(fn['arguments']), 'method_skill_id': self.preferred})
        return response


@pytest.mark.asyncio
async def test_two_published_methods_through_delivery(monkeypatch, isolated_db, environment, request):
    await run_multi_trial(monkeypatch, isolated_db, environment, request, CombinedTrial())


@pytest.mark.parametrize('use_reference', [False, True])
async def test_catalog_methods_bind_only_selected_output(monkeypatch, use_reference):
    from dataclasses import replace
    from schemas.message import ImagePart
    from services.skills.selection import SkillSelection
    from services.task_execution import content_objects as co
    from services.task_execution.image_reference_catalog import for_runtime
    from tests.test_chat_input_facts import fresh_host, run_fresh_steps
    from tests.test_inline_planning_catalog import published
    from tests.test_skill_delivery_reliability import reference_document
    from tests.test_skill_runtime import Source

    primary, product = published('ecommerce-image-prompts', 'v4')
    secondary, reference = published('reference-image-prompts', 'v7')
    source = Source([primary, secondary])
    source.session_bindings.return_value = [primary]
    source.load.side_effect = lambda c, **kw: product if c.skill_key == primary.skill_key else reference
    r, p, h, q, row = fresh_host('做两个主图方案')
    q = replace(q, selected_skill=SkillSelection(skill_id=secondary.skill_key, revision=secondary.revision),
                content=[*q.content, ImagePart(name='商品.png', workspace_path='product.png')])
    image = dict(message_id=row['message_id'], content_index=1)
    row['images'] = [dict(name='商品.png', reference=image)]
    doc = reference_document(2)
    for entry in doc['items']:
        entry['materials'] = [dict(reference=for_runtime(r).encode(image), role='原图', usage='input')]
        entry['blocks'][0]['purpose'] = 'input'
    selected = secondary if use_reference else primary
    calls = [(co.SAVE, dict(document=doc, method_skill_id=selected.skill_key))]
    assert not await run_fresh_steps(monkeypatch, (r, p, h, q, row), calls, source=source)
    assert source.load.await_count == 2
    artifact, = objects(r.task_execution_state)
    assert artifact.image_method.skill_key == selected.skill_key
    assert artifact.image_method.profile_id == selected.catalog_metadata.task_stage.output_profile
