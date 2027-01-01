"""Index real ordinary authoring shapes without model formatting calls."""
import pytest
from services.task_execution.content_groups import index_document


def test_chinese_numbered_prompts_preserve_full_visible_sections_and_constraints():
    text=('设计建议\n\n### 方案一：简约\n**设计思路：** 保留主体。\n**提示词参考：**\n'
        '> 修改背景为浅蓝。\n禁止新增商品页数。\n\n'
        '### 方案二：温暖\n**设计思路：** 原装订不变。\n**提示词参考：**\n'
        '> 修改背景为米灰。\n\n---\n使用图片中原有结构，不改尺寸。')
    assert index_document(text) is None  # Method-specific boundary rules stay strict.
    result=index_document(text,allow_plain=True)
    assert result and len(result.document.items)==2
    assert '禁止新增商品页数' in result.document.items[0].body
    assert '使用图片中原有结构，不改尺寸' in result.document.items[1].body
    rebuilt=result.gaps[0]
    for i,item in enumerate(result.document.items):
        assert item.body==text[slice(*result.ranges[i])]
        rebuilt+=item.body+result.gaps[i+1]
    assert rebuilt==text


def test_ordinary_items_keep_fenced_and_plain_text_with_post_fence_constraints():
    sections=['```text\n白色商品摄影。\n```\n不得改动商品文字。',
              '灰色商品摄影。\n不得改变装订。']
    text='### 方案一：白色\n'+sections[0]+'\n\n### 方案二：灰色\n'+sections[1]
    indexed=index_document(text,allow_plain=True)
    assert indexed and [item.body for item in indexed.document.items]==sections
    assert index_document(text) is None
    assert all(text[slice(*span)]==item.body for span,item in zip(indexed.ranges,indexed.document.items))


def test_explicit_author_size_outranks_model_body_and_structured_options():
    from services.task_execution.content_groups import bind_group
    from services.task_execution.content_objects import ContentDocument,ContentItem
    document=ContentDocument(title='原稿',items=(ContentItem(title='第一套',body='模型建议1:1、1K。',
        options={'aspect_ratio':'3:4','resolution':'4K'}),))
    from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
    saved=bind_group(document,[],'每套输出16:9、2K。',
        semantic_context=ImageRequestContext(size={'aspect_ratio':'16:9','resolution':'2K'}))
    assert saved.items[0].options=={'aspect_ratio':'16:9','resolution':'2K'}
    assert saved.items[0].body==document.items[0].body


@pytest.mark.parametrize('headings',[
    ('方案一：甲','方案三：乙'),('方案一：甲','方案一：乙'),
    ('第一章','第二章'),('方案二：甲','方案三：乙'),
])
def test_ambiguous_or_nonconsecutive_chinese_labels_are_not_silently_numbered(headings):
    assert index_document('\n\n'.join('### '+heading+'\n完整正文' for heading in headings),allow_plain=True) is None


@pytest.mark.parametrize('text,count', [
    ('帮我写5套图片提示词，先不要生图', 5),
    ('写一个图片提示词，先不要生图', 1),
    ('参考这张图写提示词，不要生图', 1),
])
async def test_ordinary_authoring_offers_save_once_and_never_executes_images(text, count):
    from dataclasses import replace
    from schemas.message import TextPart
    from services.task_execution import content_objects as co
    from tests.test_content_objects import case, run_content_loop, ref
    from tests.test_prompt_items_delivery import delivery_chunks, delivery_document
    from tests.semantic_fixtures import semantic_request

    r, p, h, q = case()
    q = semantic_request(replace(q, content=[TextPart(text=text)]), 'write')
    bodies = [f'第{i}稿，保留原形。' for i in range(1, count + 1)]
    offers = []

    async def model(**kwargs):
        names = [tool['function']['name'] for tool in kwargs['tools']]
        offers.append(names)
        assert names.count(co.SAVE) == 1 and 'generate_image' not in names
        params = next(t['function']['parameters'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        assert 'document' in params['properties'] and 'base' not in params['properties']
        assert params['properties']['continue_execution']['const'] is False
        for chunk in delivery_chunks(delivery_document(bodies)):
            yield chunk

    await run_content_loop(r, p, h, q, model)
    assert len(offers) == 1
    row, = co.catalog(r.task_execution_state)
    saved = co.load(r.task_execution_state, ref(row))[1]
    assert [item.blocks[0].text for item in saved.items] == bodies
    h._execute_tool_calls.assert_not_awaited()


async def test_additional_material_and_frozen_execution_keep_distinct_offers():
    from types import SimpleNamespace
    from services.handlers.chat.execution_engine import _content_offer
    from services.task_execution.direct_loop import schemas
    from services.tools import build_legacy_catalog
    from tests.test_model_directed_loop import case
    from tests.semantic_fixtures import semantic_request

    r, p, h, q = case()
    q = semantic_request(q, 'write')
    r.task_user_changes = SimpleNamespace(items=(SimpleNamespace(owner_task_id=r.task_id,
        message='补充一张观察照片，背景浅灰色。', delivered=True, message_sha256='a'*64),))

    async def offer():
        source = [*schemas(r), build_legacy_catalog().require('generate_image').to_schema()]
        tools, _, server, reuse, *_ = await _content_offer(source, p, r, q, h, [], None)
        assert not server
        return reuse, {t['function']['name']: t['function']['parameters']['properties'] for t in tools}

    reuse, first = await offer()
    assert not reuse and 'document' in first['save_task_text']
    assert first['save_task_text']['continue_execution']['const'] is False
    r.task_user_changes.items += (SimpleNamespace(owner_task_id=r.task_id,
        message='现在生成第一套图片', delivered=True, message_sha256='b'*64),)
    r.workflow_projection = {'intent': 'execute_saved', 'request_context': {
        'media': {'tool': 'generate_image', 'wait_for': [1]}}}
    reuse, second = await offer()
    assert reuse and 'document' not in second['save_task_text']
    assert 'content_source' in second['generate_image'] and 'draft' not in second['generate_image']
    h._execute_tool_calls.assert_not_awaited()


def test_explicit_prompt_fences_keep_presentation_and_summary_out_of_execution_without_losing_visible_bytes():
    from services.task_execution.content_objects import render
    text=('## 1. 奶白款\n设计说明：保持封面。\n```prompt\n奶白封面，禁止修改原有印刷。\n```\n\n---\n\n'
          '## 2. 浅灰款\n设计说明：只换背景。\n```prompt\n背景浅灰，商品保持不变。\n```\n\n'
          '## 总结\n第一套温暖，第二套简约。要生成哪一套？')
    result=index_document(text,allow_plain=True)
    assert result and [item.body for item in result.document.items]==[
        '奶白封面，禁止修改原有印刷。','背景浅灰，商品保持不变。']
    assert render(result.document,result.gaps)==text
    assert all(text[slice(*span)]==item.body for span,item in zip(result.ranges,result.document.items))
    assert '设计说明' not in ''.join(item.body for item in result.document.items)
    assert '总结' not in ''.join(item.body for item in result.document.items)


def test_declared_blocks_keep_presentation_outside_execution_and_conserve_legacy_bytes():
    from services.task_execution import content_objects as co
    from services.tools.catalog import build_capability_catalog
    from tests.test_content_objects import case, ref
    from tests.test_task_execution_model_bridge import call

    r, *_ = case()
    items = [dict(blocks=[dict(purpose='display', text=f'### 方案{i}：方向{i}\n解释{i}'),
                          dict(purpose='input', text=f'完整执行稿{i}，禁止变形。')]) for i in range(1, 4)]
    items[-1]['blocks'].append(dict(purpose='display', text='**比较说明**\n这些是给用户看的介绍，包括对限制的解释。'))
    saved, _, doc, _ = co.save(r, call(co.SAVE, dict(document=dict(items=items))), build_capability_catalog())
    row, = co.catalog(saved)
    for i, item in enumerate(doc.items, 1):
        assert [b.text for b in item.blocks] == [b['text'] for b in items[i - 1]['blocks']]
        selection = dict(ref(row, i), block_ids=[item.blocks[1].id])
        args, _ = co.compile_input(saved, 'generate_image', {}, selection)
        assert args['prompt'] == f'完整执行稿{i}，禁止变形。'

    text='简介\n\n'+ '\n\n'.join(
        f'### 方案{i}：方向{i}\n解释{i}\n\n```prompt\n完整执行稿{i}，禁止变形。\n```'
        for i in range(1,4))+'\n\n---\n\n**比较说明**\n这些是给用户看的介绍，包括对限制的解释。'
    # Existing untyped documents retain their original conservative tail handling.
    legacy=index_document(text,allow_plain=True)
    assert '**比较说明**' in legacy.document.items[-1].body
    from services.task_execution.content_objects import render
    assert render(legacy.document, legacy.gaps) == text
