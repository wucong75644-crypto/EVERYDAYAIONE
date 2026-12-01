"""Seeded synthetic author output: boundaries and native image inputs stay exact."""
import json
import random
from dataclasses import replace

import pytest

from schemas.message import ImagePart, TextPart
from services.adapters.types import StreamChunk, ToolCallDelta
from services.task_execution import content_objects as co
from tests.content_execution_fixtures import compile_all_saved_blocks
from services.task_execution.contracts import TaskError
from tests.semantic_fixtures import semantic_request
from tests.test_content_objects import ref, run_content_loop
from tests.test_prompt_items_delivery import prompt_case

SEEDS = range(32)
STYLES = [
    '{topic}，保留产品结构和标识；禁止水印和变形。',
    '# {topic}\n## 设计细节\n保留产品结构与标识。\n## 限制\n禁止水印、变形。',
    '| 主题 | 约束 |\n| --- | --- |\n| {topic} | 保留产品结构与标识，禁止水印 |\n',
    '```json\n{{"theme": "{topic}", "negative": "禁止水印、变形"}}\n```\n',
    '<content-delivery>\n{topic}；保留产品结构与标识。\n</content-delivery>',
    '{topic}\r\n  保留产品结构与标识。  \r\n禁止水印、变形。\r\n',
]


@pytest.mark.parametrize('seed', SEEDS)
async def test_random_plan_bodies_references_specs_and_stream_boundaries(seed, monkeypatch):
    rng = random.Random(seed)
    count, image_count = 1 + seed % 8, seed // 8
    r, p, h, q = await prompt_case()
    message = str(r.task_bootstrap.input_message_id)
    q = replace(q, content=[TextPart(text=f'写{count}个独立完整的产品提示词，先不生图。')] + [
        ImagePart(name=f'原图{i}.png', workspace_path=f'image-{i}.png') for i in range(1, image_count + 1)])
    rules, items, expected = [], [], []
    for index in range(1, count + 1):
        topic = f'{rng.choice(["小鹿", "海岸", "茶杯", "耳机", "文具", "背包"])}-{seed}-{index}-🦌 "设计" \\ 方案二'
        body = rng.choice(STYLES).format(topic=topic)
        body += '\n共享限制在本条写全：保留商品材质、轮廓和文字，不增加配件。\n'
        body += ''.join(rng.choices('木纹 淡蓝绣线自然光影🌿', k=rng.randint(1, 600)))
        options = {'aspect_ratio': rng.choice(['1:1', '3:4', '4:3', '16:9', '9:16']),
                   'resolution': rng.choice(['1K', '2K', '4K'])}
        rules.append({'scope': 'items', 'item_indices': [index], 'size': options})
        inputs, materials = [], []
        if image_count:
            choices = rng.sample(range(1, image_count + 1), rng.randint(1, image_count))
            for position, image_index in enumerate(choices):
                usage = 'input' if position == 0 or rng.choice([True, False]) else 'analysis'
                role = f'方案{index}素材{image_index}'
                locator = {'message_id': message, 'content_index': image_index}
                materials.append({'reference': locator, 'role': role, 'usage': usage})
                if usage == 'input': inputs.append({**locator, 'role': role})
        item = {'title': rng.choice(['方案', '设计 A', '任意标题', '方案二']) + f' {index}',
                'blocks': [{'title': '完整要求', 'text': body}], 'materials': materials, 'options': options}
        if rng.choice([True, False]): item['blocks'].append({'title': '补充要求', 'text': '保留留白与完整产品边缘。'})
        items.append(item)
        expected.append({'prompt': '\n\n'.join(b['text'] for b in item['blocks']), **options, 'references': inputs,
                         'mode': 'image_to_image' if inputs else 'text_to_image'})
    q = semantic_request(q, 'write', reference_usage='input' if image_count else None, size_rules=rules)
    authored = {'title': f'随机产品方案 {seed}', 'items': items}
    samples = []
    def no_parser(*args, **kwargs):
        raise AssertionError('Explicit item boundaries cannot be guessed from text')
    monkeypatch.setattr('services.task_execution.content_groups.index_document', no_parser)
    async def model(**kwargs):
        samples.append(kwargs)
        arguments = json.dumps({'document': authored}, ensure_ascii=rng.choice([True, False]))
        position = 0
        while position < len(arguments):
            width = rng.randint(1, 173)
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,
                **({'id': f'random-{seed}', 'name': co.SAVE} if position == 0 else {}),
                arguments_delta=arguments[position:position+width])])
            position += width
        yield StreamChunk(finish_reason='tool_calls')
    _, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert len(samples) == 1, 'No secondary extraction or rewrite model sample'
    frozen = type(r.task_execution_state).model_validate_json(r.task_execution_state.model_dump_json())
    row, = co.catalog(frozen)
    assert len(row['items']) == count
    for index, wanted in enumerate(expected, 1):
        native, _ = compile_all_saved_blocks(frozen, 'generate_image', {}, ref(row, index))
        assert {key: native[key] for key in wanted} == wanted, (seed, index)
        assert [b.text for b in co.load(frozen, ref(row, index))[2].blocks] == [b['text'] for b in items[index-1]['blocks']]
        assert '方案说明，仅供展示' not in native['prompt']
        # An injected replacement prompt cannot override the saved body.
        with pytest.raises(TaskError, match='CONTENT_ARGUMENT_CONFLICT'):
            compile_all_saved_blocks(frozen, 'generate_image', {'prompt': '替换原文'}, ref(row, index))
    shown, = [block for block in blocks if block['type'] == 'text']
    assert shown['content_artifact_id'] and not shown.get('content_incomplete')
    assert shown['text'] == totals.text
    assert not frozen.operations
    h._execute_tool_calls.assert_not_awaited()
