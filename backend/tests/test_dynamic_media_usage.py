"""Exercise the public, projected model contracts without sending media."""
import json

import pytest

from services.handlers.chat.content_tools import model_tools
from services.tools import build_legacy_catalog
from services.tools.definitions.recovery import recovery_guide
from services.tools.model_contracts import offered_argument_error
from tests.test_catalog_usage_24 import actor, lookup, offered

SOURCE = dict(artifact_id='content-example', revision=1, item_index=2)
DRAFT = dict(body='白底铅笔')
OPTIONS = dict(resolution='1K')


def page(name='generate_image', **flags):
    registry = build_legacy_catalog()
    wire = model_tools([{'function': offered(registry, name, actor())}], **flags)[0]['function']
    return lookup(registry, name, offers={name: wire})


@pytest.mark.parametrize('args', [
    dict(content_source=SOURCE, draft=DRAFT, options=OPTIONS),
    dict(content_source=dict(SOURCE, options=OPTIONS)),
    dict(content_source=SOURCE, draft=DRAFT),
])
def test_booked_source_repair(args):
    usage = page(inline_image=True)
    error = json.loads(offered_argument_error('generate_image', args, usage['parameters'], public=True))
    assert error['submission_state'] == 'not_dispatched'
    for text in ('只传content_source', 'save_task_text', 'draft.options'):
        assert text in error['message'] and text in usage['description']
    guide = recovery_guide(usage, error['code'], dict(error, remaining=1))
    assert set(guide['examples']['valid']) == {'content_source'}
    assert 'examples' not in recovery_guide(usage, error['code'], dict(error, remaining=0))


@pytest.mark.parametrize('name, flags, key', [
    ('generate_image', {}, 'content_source'),
    ('generate_image', dict(selectable_source_images=True), 'content_source'),
    ('generate_image', dict(server_image_plan=True), 'plan_source'),
    ('generate_image', dict(inline_image=True, single_image_edit=True), 'edit_instruction'),
    ('generate_video', {}, 'content_source'),
])
def test_projected_media_guide(name, flags, key):
    usage = page(name, **flags)
    assert usage['example_status'] == 'verified'
    assert key in usage['examples']['valid']


def test_inline_content_contract():
    usage = page(inline_image=True)
    schema = usage['parameters']
    assert '旧稿' not in schema['properties']['draft']['properties']['body']['description']
    assert usage['create']['examples']['valid']['draft']['options'] == OPTIONS
    for draft in [{}, {'body': ' '}, dict(DRAFT, blocks=[{'text': '重复'}])]:
        assert offered_argument_error('generate_image', {'draft': draft}, schema, public=True)
    for draft in [DRAFT, dict(DRAFT, blocks=[]), {'blocks': [{'text': '铅笔'}]}]:
        assert not offered_argument_error('generate_image', {'draft': draft}, schema, public=True)


@pytest.mark.parametrize('term, name', [
    ('生成主图', 'generate_image'), ('第二稿出图', 'generate_image'),
    ('文件搜索', 'file_search'), ('文件分析', 'code_execute'),
    ('图生图', 'generate_image'), ('修图', 'generate_image'),
    ('分析文件', 'code_execute'), ('找文件', 'file_search'),
])
def test_directory_terms_only_return_visible_tools(term, name):
    from services.handlers.chat.content_tools import discover_by_key
    registry = build_legacy_catalog()
    assert discover_by_key(actor(), term, registry=registry)[0]['name'] == name
    assert name not in {row['name'] for row in discover_by_key(actor(), term, registry=registry, blocked={name})}


def test_size_and_time_guidance_is_scoped():
    from services.handlers.image_size_requirements import SIZE_GUIDANCE
    for inline in (True, False):
        usage = page(inline_image=inline)
        assert SIZE_GUIDANCE not in usage['description']
        assert json.dumps(usage['parameters'], ensure_ascii=False).count(SIZE_GUIDANCE) <= 1
    assert '120 秒' not in offered(build_legacy_catalog(), 'code_execute', actor())['description']


@pytest.mark.parametrize('flags', [{}, {'inline_image': True}, {'inline_image': True, 'single_image_edit': True}])
def test_chat_public_references(flags):
    from services.task_execution.image_reference_catalog import ImageReferences
    from tests.test_image_reference_catalog import snapshot
    refs = ImageReferences(snapshot())
    refs.contents.add(dict(artifact_id='fixture', revision=1))
    registry = build_legacy_catalog()
    name = 'generate_image'
    tools = model_tools([{'function': offered(registry, name, actor())}], **flags)
    wire = refs.tools(tools)[0]['function']
    guide = lookup(registry, name, offers={name: wire})
    assert guide['example_status'] == 'verified'
    example = guide['examples']['valid']
    assert not offered_argument_error(name, example, wire['parameters'], public=True)
    if flags.get('single_image_edit'):
        assert example['image_ref'] in refs.references
    else:
        assert example['content_source']['content_ref'] in refs.contents.available()
    assert 'artifact_id' not in json.dumps(example)


@pytest.mark.parametrize('inline', [False, True])
@pytest.mark.parametrize('manual', [False, True])
def test_short_form_saved_block_constraints(inline, manual):
    from services.task_execution.image_reference_catalog import ImageReferences
    from services.task_execution.reference_boundary import ModelReferenceBoundary
    from tests.test_saved_image_block_offer import group
    saved = group(2)
    if manual:
        saved['items'] = saved['items'][:1]
    else:
        saved['items'][0]['blocks'][0]['purpose'] = 'input'
        saved['items'][1]['blocks'][1].pop('purpose')
    refs = ImageReferences({'input_message_id': 'synthetic', 'saved_groups': [saved]})
    registry = build_legacy_catalog()
    name = 'generate_image'
    tools = model_tools([{'function': offered(registry, name, actor())}], inline_image=inline)
    _, final = ModelReferenceBoundary(refs).model_input([], tools)
    wire = final[0]['function']
    guide = lookup(registry, name, offers={name: wire})
    assert guide['example_status'] == 'verified'
    example = guide['examples']['valid']
    assert not offered_argument_error(name, example, wire['parameters'], public=True)
    assert example['content_source']['item_index'] == 1
    assert ('block_ids' in example['content_source']) is manual
    assert refs.decode(example)['content_source']['artifact_id'] == saved['artifact_id']
