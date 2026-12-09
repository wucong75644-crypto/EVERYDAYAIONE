"""Published output rules survive transport changes and immutable revisions."""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from services.skills.contracts import SkillCatalogMetadata, SkillOutputContract
from services.task_execution import content_objects as co
from services.task_execution.skill_output_contract import (
    OutputBinding, SkillOutputError, active_bindings, validate, guidance,
)
from tests.test_content_objects import case, execute, call, ref
from tests.semantic_fixtures import observed_revision


def binding(headings=('Findings', 'Next steps'), skill='report-writer'):
    return OutputBinding(skill_key=skill, revision='r1',
        contract=SkillOutputContract(sections=[{'heading': h} for h in headings]))


def document(texts, **kwargs):
    return co.ContentDocument.model_validate({'text_format': 'markdown_complete_v1',
        'version': 3, 'items': [{'blocks': [{'text': t} for t in texts]}], **kwargs})


def test_metadata_is_optional_strict_and_not_invented_from_skill_prose():
    assert 'output_contract' not in SkillCatalogMetadata().model_dump()
    with pytest.raises(ValidationError):
        SkillOutputContract(sections=[{'heading': 'A'}, {'heading': 'A'}])
    runtime = SimpleNamespace(skill_runtime=SimpleNamespace(
        active={'translator': SimpleNamespace(revision='r1', rendered='Only translate, no heading')},
        directory={'translator': SimpleNamespace(catalog_metadata=SkillCatalogMetadata())}))
    assert active_bindings(runtime) == ()
    validate(document(['任意无标题正文']), ())


@pytest.mark.parametrize('names', [('Findings', 'Next steps'), ('费用说明', '待办事项')])
def test_rules_come_from_each_skill_and_not_the_backend(names):
    b = binding(names)
    validate(document([f'## {names[0]}\n\n正文。', f'## {names[1]}\n\n正文。']), (b,))
    with pytest.raises(SkillOutputError) as caught:
        validate(document(['正文一。', '正文二。']), (b,))
    assert [i['reason'] for i in caught.value.issues] == ['缺少必需章节：' + h for h in names]
    assert all(i['revision'] == 'r1' for i in caught.value.issues)
    assert all(h in guidance((b,)) for h in names)


@pytest.mark.parametrize('texts,reason', [
    (['```md\n## Findings\n示例\n## Next steps\n示例\n```'], '缺少必需章节'),
    (['## Findings', '## Next steps\n正文'], '必需章节正文为空'),
    (['## Next steps\n正文\n## Findings\n正文'], '必需章节顺序错误'),
    (['## Findings\n正文\n## Findings\n重复\n## Next steps\n正文'], '必需章节重复'),
])
def test_code_examples_empty_sections_order_and_duplicate_titles_do_not_pass(texts, reason):
    with pytest.raises(SkillOutputError) as caught:
        validate(document(texts), (binding(),))
    assert any(reason in i['reason'] for i in caught.value.issues)


def test_headings_and_body_can_be_separate_blocks_but_indices_do_not_count():
    validate(document(['## Findings', '结果。', '## Next steps', '行动。']), (binding(),))
    doc = document(['结果。', '行动。'])
    doc = doc.model_copy(update={'items': (doc.items[0].model_copy(update={'title': 'Findings'}),)})
    with pytest.raises(SkillOutputError):
        validate(doc, (binding(),))


def test_document_rules_and_item_rules_do_not_leak_between_schemes():
    contract = OutputBinding(skill_key='two-plans', revision='r2', contract=SkillOutputContract(sections=[
        {'heading': 'Overview', 'scope': 'document'}, {'heading': 'Plan'}]))
    doc = document(['## Plan\n第一份'], shared_blocks=[{'text': '## Overview\n共同说明'}])
    validate(doc, (contract,))
    doc = doc.model_copy(update={'items': (*doc.items, co.ContentItem(blocks=[{'text': '缺少章节'}]))})
    with pytest.raises(SkillOutputError) as caught:
        validate(doc, (contract,))
    assert caught.value.issues[0]['path'] == '$.document.items[1]'


@pytest.mark.asyncio
async def test_save_rejects_before_artifact_registration_and_reports_specific_rules(monkeypatch):
    import services.task_execution.skill_output_contract as contract_module
    r, p, h, q = case()
    monkeypatch.setattr(contract_module, 'active_bindings', lambda *a, **kw: (binding(),))
    await execute(r, p, h, q, [call(co.SAVE, {'document': {'items': [{'blocks': [
        {'text': 'No headings.'}]}]}}, 'bad-content')])
    result = json.loads(p.messages[-1]['content'])
    assert result['code'] == 'CONTENT_SKILL_OUTPUT_INCOMPLETE'
    assert result['recovery']['action'] == 'retain_draft'
    assert result['issues'][0]['reason'] == '缺少必需章节：Findings'
    assert not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_rules_survive_switching_skill_and_block_edits(monkeypatch):
    import services.task_execution.skill_output_contract as contract_module
    r, p, h, q = case()
    monkeypatch.setattr(contract_module, 'active_bindings', lambda *a, **kw: (binding(),))
    draft = {'items': [{'blocks': [{'text': '## Findings\n结果'}, {'text': '## Next steps\n行动'}]}]}
    await execute(r, p, h, q, [call(co.SAVE, {'document': draft}, 'good-content')])
    row, = co.catalog(r.task_execution_state)
    artifact, doc, item = co.load(r.task_execution_state, ref(row))
    record = co.ContentRecord.model_validate_json(artifact.inline_text)
    assert record.output_requirements == (binding(),)
    assert row['format_contract']['skill_output'][0]['skill_key'] == 'report-writer'
    observed_revision(r, q, row)
    monkeypatch.setattr(contract_module, 'active_bindings', lambda *a, **kw: (binding(('Other heading',), 'other-skill'),))
    await execute(r, p, h, q, [call(co.SAVE, {'base': ref(row), 'updates': [{'plan_id': item.id, 'item': {
        'block_ops': [{'op': 'replace', 'block_id': item.blocks[0].id, 'text': 'Removed required heading'}]}}]}, 'bad-revision')])
    result = json.loads(p.messages[-1]['content'])
    assert result['code'] == 'CONTENT_SKILL_OUTPUT_INCOMPLETE'
    assert result['issues'][0]['skill_key'] == 'report-writer'
    assert co.catalog(r.task_execution_state)[0]['revision'] == 1
    assert co.load(r.task_execution_state, ref(row))[1] == doc


def test_explicit_contract_is_bound_to_revision_and_overrides_legacy_format():
    metadata = SkillCatalogMetadata(output_contract=binding(('Summary',)).contract,
        task_stage={'output_profile': 'reference-prompts-v1'})
    runtime = SimpleNamespace(skill_runtime=SimpleNamespace(
        active={'summarizer': SimpleNamespace(revision='r7')},
        directory={'summarizer': SimpleNamespace(catalog_metadata=metadata)}))
    resolved, = active_bindings(runtime)
    assert resolved.skill_key == 'summarizer' and resolved.revision == 'r7'
    assert [s.heading for s in resolved.contract.sections] == ['Summary']
    validate(document(['## Summary\nA concise result.']), (resolved,))


def test_existing_declared_protocol_is_adapted_without_transport_bypass():
    from services.task_execution.methods import content_format_contract
    metadata = SkillCatalogMetadata(task_stage={'output_profile': 'reference-prompts-v1'})
    legacy = content_format_contract(metadata.task_stage.output_profile)
    template = '\n\n'.join('## '+h+'\n正文' for h in (
        *legacy['document_sections'], *legacy['display_sections'][1:], *legacy['body_sections']))
    runtime = SimpleNamespace(skill_runtime=SimpleNamespace(
        active={'legacy-method': SimpleNamespace(revision='r3', rendered=template)},
        directory={'legacy-method': SimpleNamespace(catalog_metadata=metadata)}))
    assert active_bindings(runtime, include_legacy=False) == ()
    rules, = active_bindings(runtime)
    from services.task_execution.methods import content_format_contract
    legacy = content_format_contract(metadata.task_stage.output_profile)
    assert [s.heading for s in rules.contract.sections if s.scope == 'item'] == (
        legacy['display_sections'][1:] + legacy['body_sections'])
    with pytest.raises(SkillOutputError):
        validate(document(['Only body, no sections.']), (rules,))


@pytest.mark.asyncio
async def test_strict_stream_failure_stays_draft_without_extra_model_call(monkeypatch):
    from services.adapters.types import StreamChunk
    from tests.test_prompt_items_delivery import prompt_case
    from tests.test_content_objects import run_content_loop
    import services.task_execution.skill_output_contract as contract_module
    r, p, h, q = await prompt_case(ordinary_reply=True)
    p.adapter.provider = 'dashscope'
    p.adapter.model_id = 'qwen3.8-flash'
    monkeypatch.setattr(contract_module, 'active_bindings', lambda *a, **kw: (binding(),))
    count = 0

    async def model(**kwargs):
        nonlocal count
        count += 1
        assert any('Findings' in str(m['content']) and '本轮 Skill 输出约定' in str(m['content'])
                   for m in kwargs['messages'])
        yield StreamChunk(content=json.dumps({'shared_blocks': [], 'items': [{'blocks': [
            {'markdown': 'The draft without required headings.', 'purpose': 'input'}]}]}))
        yield StreamChunk(finish_reason='stop')

    _, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert count == 1
    assert not co.catalog(r.task_execution_state)
    assert any('缺少必需章节：Findings' in b.get('text', '') for b in blocks)
    assert not any(b.get('content_artifact_id') for b in blocks)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_loaded_skill_declaration_reaches_save_without_mocking_validator():
    from tests.test_skill_runtime import Source, item, state, activate
    r, p, h, q = case()
    metadata = binding(('Scope', 'Result'), 'audit-writer').contract.model_dump(mode='json')
    source = Source([item('audit-writer', output_contract=metadata)], body='Write Scope and Result sections.')
    skills = state(source)
    await skills.initialize()
    assert (await skills.activate(activate('audit-writer')))['ok']
    r.skill_runtime = skills
    await execute(r, p, h, q, [call(co.SAVE, {'document': {'items': [{'blocks': [
        {'text': '## Scope\nA bounded review.'}, {'text': 'Missing the second section.'}]}]}}, 'loaded-bad')])
    result = json.loads(p.messages[-1]['content'])
    assert result['code'] == 'CONTENT_SKILL_OUTPUT_INCOMPLETE'
    assert result['issues'][0]['reason'] == '缺少必需章节：Result'
    assert not co.catalog(r.task_execution_state)
    await execute(r, p, h, q, [call(co.SAVE, {'document': {'items': [{'blocks': [
        {'text': '## Scope\nA bounded review.'}, {'text': '## Result\nNo outstanding issues.'}]}]}}, 'loaded-good')])
    row, = co.catalog(r.task_execution_state)
    assert row['format_contract']['skill_output'][0]['skill_key'] == 'audit-writer'
    source.load.assert_awaited_once()


def test_strict_content_validation_does_not_decode_public_material_selectors():
    from services.task_execution.structured_skill_reply import SkillDraft, response_format
    value = {'shared_blocks': [], 'items': [{'blocks': [
        {'markdown': '## Findings\nResult.', 'purpose': 'display'},
        {'markdown': '## Next steps\nExecute the plan.', 'purpose': 'input'}],
        'materials': [{'reference': {'image_ref': 'i1'}, 'role': 'Actual source image', 'usage': 'input'}]}]}
    parser = SkillDraft(response_format(1, image_plan=True, require_materials=True), '',
                        image_count=1, output_bindings=(binding(),))
    parser.feed(json.dumps(value))
    result = parser.completed()
    assert result is not None
    assert result['items'][0]['materials'] == value['items'][0]['materials']


def test_workflow_profile_alone_does_not_impose_business_sections():
    runtime = SimpleNamespace(skill_runtime=SimpleNamespace(
        active={'free-form': SimpleNamespace(revision='r1', rendered='Write an arbitrary plan.')},
        directory={'free-form': SimpleNamespace(catalog_metadata=SkillCatalogMetadata(
            task_stage={'output_profile': 'reference-prompts-v1'}))}))
    assert active_bindings(runtime) == ()
    validate(document(['A plan without any headings.']), active_bindings(runtime))


def test_chat_skill_edit_preserves_replaces_or_explicitly_clears_output_rules():
    from services.skills.authoring_contracts import DraftContent
    from services.skills.chat_creation import ChatSkillCandidate
    original = binding().contract
    base = DraftContent(description='A report', body='Create a report.',
                        catalog_metadata=SkillCatalogMetadata(output_contract=original))
    fields = dict(name='Report', description='A report', body='Create a revised report.')
    unchanged = ChatSkillCandidate(**fields).draft_content(base)
    assert unchanged.catalog_metadata.output_contract == original
    replacement = binding(('Updated section',)).contract
    replaced = ChatSkillCandidate(**fields, catalog_metadata={'output_contract': replacement}).draft_content(base)
    assert replaced.catalog_metadata.output_contract == replacement
    cleared = ChatSkillCandidate(**fields, catalog_metadata={'output_contract': None}).draft_content(base)
    assert cleared.catalog_metadata.output_contract is None


@pytest.mark.asyncio
async def test_readable_document_with_only_display_blocks_saves_normally(monkeypatch):
    from services.adapters.types import StreamChunk
    from tests.test_content_objects import run_content_loop
    from tests.test_skill_runtime import Source, item, state, activate
    from tests.semantic_fixtures import semantic_request
    from dataclasses import replace
    from schemas.message import TextPart
    r, p, h, q = case()
    source = Source([item('readable-report', tools=(), output_contract=binding().contract.model_dump(mode='json'))],
                    body='Write Findings and Next steps, no execution task.')
    skills = state(source, turn_id=r.turn_id)
    await skills.initialize()
    assert (await skills.activate(activate('readable-report')))['ok']
    r.skill_runtime = skills
    p.adapter.provider = 'dashscope'
    p.adapter.model_id = 'qwen3.8-flash'
    q = semantic_request(replace(q, content=[TextPart(text='写一份阅读用报告，不执行任何操作。')]), 'write')
    count = 0

    async def model(**kwargs):
        nonlocal count
        count += 1
        yield StreamChunk(content=json.dumps({'shared_blocks': [], 'items': [{'blocks': [
            {'markdown': '## Findings\nResult.', 'purpose': 'display'},
            {'markdown': '## Next steps\nFollow up.', 'purpose': 'display'}]}]}))
        yield StreamChunk(finish_reason='stop')

    sink, _, totals = await run_content_loop(r, p, h, q, model)
    row, = co.catalog(r.task_execution_state)
    _, doc, _ = co.load(r.task_execution_state, ref(row))
    assert co.render(doc) == sink.text == totals.text
    assert all(block.purpose == 'display' for block in doc.items[0].blocks)
    assert count == 1
    assert not r.task_execution_state.operations
    h._execute_tool_calls.assert_not_awaited()


def test_image_plan_still_requires_input_when_readable_skills_do_not():
    from services.task_execution.structured_skill_reply import SkillDraft, response_format
    raw = json.dumps({'shared_blocks': [], 'items': [{'blocks': [
        {'markdown': '## Findings\nResult.', 'purpose': 'display'},
        {'markdown': '## Next steps\nFollow up.', 'purpose': 'display'}]}]})
    readable = SkillDraft(response_format(1), '', output_bindings=(binding(),))
    readable.feed(raw)
    assert readable.completed() is not None
    image_plan = SkillDraft(response_format(1, image_plan=True), '', image_count=1, output_bindings=(binding(),))
    image_plan.feed(raw)
    assert image_plan.completed() is None
