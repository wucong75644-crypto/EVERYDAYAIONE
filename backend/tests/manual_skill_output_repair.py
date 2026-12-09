"""Opt-in real provider / isolated Actor-loop acceptance for generic Skill output.

Run explicitly with RUN_SKILL_OUTPUT_LIVE=1 and an absolute private evidence dir.
No media, external tools, production database, business execution. At most one automatic correction per draft.
The normal test suite never collects this manual acceptance.
"""
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from dotenv import dotenv_values

from schemas.message import TextPart
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.agent.execution_budget import ExecutionBudget
from services.task_execution import content_objects as co
from services.task_execution.skill_output_contract import active_bindings, validate
from tests.semantic_fixtures import semantic_request
from tests.test_content_objects import case, run_content_loop, ref
from tests.test_skill_runtime import Source, item, state, activate

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv('RUN_SKILL_OUTPUT_LIVE') != '1',
                                                    reason='Explicit live text-only acceptance')]
SCENARIOS = [
    dict(key='meeting-notes', body='你整理会议纪要。每份稿件依次使用二级标题“议题摘要”“确定事项”“行动清单”，每节必须有具体正文。只输出一份纪要，不添加其他章节。',
         request='整理以下会议为一份简短纪要：产品页周三完成，林负责文案，周二交稿；周四由陈检查移动端。',
         headings=['议题摘要', '确定事项', '行动清单'], count=1),
    dict(key='english-memo', body='Write a reusable English decision memo. Each memo must contain ## Context, ## Recommendation, and ## Caveats, in that order, with substantive content. No additional sections.',
         request='Write one short memo comparing a weekly newsletter with a daily newsletter for a two-person team. Keep the whole memo under 130 words.',
         headings=['Context', 'Recommendation', 'Caveats'], count=1),
    dict(key='plain-translator', body='只把用户提供的英文翻译成中文。仅输出译文正文，不加任何标题、项目符号、前言或解释。不要为了平台承载格式增加可见内容。',
         request='Translate: A quiet morning can make room for a new idea.', headings=[], count=1),
    dict(key='two-cards', body='你为用户写两张不同主题的短贺卡。每张是独立条目，各自依次包含二级标题“主题”“祝福正文”，两节均有正文。两张卡都完整输出，不写同上。',
         request='给两位同事分别写一张短贺卡：第一位乔迁，第二位完成学习计划。每张祝福正文不超过40字。',
         headings=['主题', '祝福正文'], count=2),
    dict(key='shared-brief', body='交付两个独立的文案方案。整组先且仅出现一次二级标题“共同目标”和具体正文，放在共享内容中。每个方案各自依次包含二级标题“表达方向”“示例文案”，两节都有正文。不要复制共享目标到每份方案中。',
         request='为社区图书交换活动写两个不同方向的简短文案方案，鼓励居民带一本读过的书参加。',
         headings=['表达方向', '示例文案'], document_heading='共同目标', count=2),
]


def private_write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str))
    path.chmod(0o600)


REPLAY = os.getenv('SKILL_OUTPUT_LIVE_REJECTED_DRAFT')
CASES = [SCENARIOS[0], SCENARIOS[1], SCENARIOS[2], SCENARIOS[4],
    dict(key='three-image-plans', body='为用户写三份独立的产品图片方案，不生成图片。每份方案按顺序使用二级标题“设计说明”“画面描述”“限制条件”，每节有实际正文。设计说明为display；画面描述和限制条件正文为input，标题可作为display。', request='给米白笔记本写三个不同的咖啡馆主题产品摄影方案，不生图，每个方案控制在150字以内。', headings=['设计说明', '画面描述', '限制条件'], count=3, image_plan=True)]
if REPLAY:
    CASES.append({**SCENARIOS[3], 'key': 'two-cards-auto-repair', 'replay_from': REPLAY, 'preserve_from': REPLAY})


@pytest.mark.parametrize('scenario', CASES, ids=[s['key'] for s in CASES])
async def test_live_skill_output_repair(scenario):
    directory = Path(os.environ['SKILL_OUTPUT_LIVE_EVIDENCE'])
    assert directory.is_absolute()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = scenario['key']
    credential_path = Path(os.environ['SKILL_OUTPUT_LIVE_CREDENTIAL_FILE'])
    credential = dotenv_values(credential_path).get('DASHSCOPE_API_KEY')
    assert credential, 'Configured provider credential is required; its value is never logged'
    sections = [{'heading': h, 'scope': 'item'} for h in scenario['headings']]
    if scenario.get('document_heading'):
        sections.insert(0, {'heading': scenario['document_heading'], 'scope': 'document'})
    metadata = {'output_contract': {'sections': sections}} if sections else {}
    r, p, h, q = case()
    r.task_bootstrap = replace(r.task_bootstrap, original_goal=scenario['request'])
    source = Source([item(key, tools=(), **metadata)], body=scenario['body'])
    skills = state(source, turn_id=r.turn_id, platform_tool_names=set(), authorized_tool_names=set())
    await skills.initialize()
    assert (await skills.activate(activate(key)))['ok']
    r.skill_runtime = skills
    p.messages = [
        {'role': 'system', 'content': '你是文字助手。按用户选择的Skill写稿，只交付文字，不调用任何外部业务或媒体工具。'},
        {'role': 'user', 'content': scenario['request']},
    ]
    p.core_tools = []
    p.legacy_tool_argument_fixture = False
    p.budget = ExecutionBudget(max_turns=4, max_wall_time=180)
    q = replace(q, content=[TextPart(text=scenario['request'])], model_id='qwen3.8-flash')
    q = semantic_request(q, 'write')
    if scenario.get('image_plan'):
        from services.task_execution import request_resolution as rr
        from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
        anchor = str(r.task_bootstrap.input_message_id)
        r.checkpoint_base[rr.CONTEXT] = {'input_message_id': anchor, 'requests': [], 'catalog_version': 2, 'image_reference_version': 1}
        rr.freeze_frame(r, q, ImageRequestContext(image_plan=True, target=rr.Target(kind='current', basis='current_input'), focus='current_request'), 'write', image_count=scenario['count'])
    adapter = DashScopeChatAdapter(credential, 'qwen3.8-flash', builtin_tools_enabled=False,
                                  session_cache_enabled=False, stream_timeout=90)
    raw_chunks = []
    usage = {}
    calls = 0
    paid_calls = 0
    replies = []

    async def capture_request(request):
        assert request.method == 'POST'
        assert str(request.url) == 'https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions'
        body = json.loads(request.content)
        assert body['model'] == 'qwen3.8-flash' and body['enable_thinking'] is False
        assert not body.get('tools') and not body.get('enable_search')
        assert body.get('response_format', {}).get('json_schema', {}).get('strict') is True
        assert len(json.dumps(body).encode()) < 90_000 and body['max_tokens'] == 1600
        # Exclusive reservation blocks accidental duplicate paid requests on retry.
        reservation = directory / (key + f'.request-{paid_calls}.json')
        with reservation.open('x') as f:
            json.dump({'scenario': key, 'body': body, 'reserved_at': time.time()}, f, ensure_ascii=False)
        reservation.chmod(0o600)

    adapter._client = httpx.AsyncClient(
        base_url='https://dashscope.aliyuncs.com/compatible-mode/v1',
        headers={'Authorization': 'Bearer ' + credential},
        transport=httpx.AsyncHTTPTransport(retries=0), timeout=90, trust_env=False,
        event_hooks={'request': [capture_request]})
    p.adapter = adapter
    real_stream = adapter.stream_chat

    async def stream(**kwargs):
        nonlocal calls, paid_calls
        calls += 1
        assert calls <= 2, 'Only one automatic correction is allowed'
        if calls == 1 and scenario.get('replay_from'):
            from services.adapters.types import StreamChunk
            previous = json.loads(Path(scenario['replay_from']).read_text())
            assert previous['status'] == 'failed'
            yield StreamChunk(content=previous['raw_model_output'])
            yield StreamChunk(finish_reason='stop')
            return
        paid_calls += 1
        reply = []
        replies.append(reply)
        kwargs.update(max_tokens=1600, thinking_mode='disabled', temperature=0)
        async for chunk in real_stream(**kwargs):
            if chunk.content:
                raw_chunks.append(chunk.content)
                reply.append(chunk.content)
            for field in ('prompt_tokens', 'completion_tokens', 'cache_creation_input_tokens'):
                value = getattr(chunk, field, None)
                if value is not None:
                    usage[field] = value
            yield chunk

    started = time.monotonic()
    report = {'scenario': key, 'model': 'qwen3.8-flash', 'status': 'started',
              'scope': 'real provider and Actor/parser/validator/artifact code; isolated Skill source, checkpoint callback and DB seams'}
    private_write(directory / (key + '.skill.json'), {'scenario': scenario, 'catalog_metadata': metadata})
    try:
        sink, blocks, totals = await run_content_loop(r, p, h, q, stream)
        rows = co.catalog(r.task_execution_state)
        report.update(artifact_count=len(rows), blocks=blocks, visible_text=sink.text,
                      parser_output_issues=r.checkpoint_base.get('_content_preview_v1', {}).get('output_issues', []))
        assert 1 <= calls <= 2 and len(rows) == 1, 'Model output must validate and save exactly one document'
        row = rows[0]
        artifact, document, _ = co.load(r.task_execution_state, ref(row))
        report['saved_record'] = json.loads(artifact.inline_text)
        assert len(document.items) == scenario['count']
        validate(document, active_bindings(r))
        rendered = co.render(document)
        assert rendered == sink.text == totals.text
        report.update(item_count=len(document.items), exact_stream_save_match=True,
                      saved_contract_count=len(co.ContentRecord.model_validate_json(artifact.inline_text).output_requirements))
        if scenario.get('preserve_from'):
            previous = json.loads(Path(scenario['preserve_from']).read_text())
            previous_value = json.loads(previous['raw_model_output'])
            position = 0
            for old_item in previous_value['items']:
                for old_block in old_item['blocks']:
                    old_text = old_block['markdown']
                    body = (old_text.split('\n', 1)[1] if old_text.lstrip().startswith('#') else old_text).strip()
                    found = rendered.find(body, position)
                    assert found >= position, 'Correction changed an original body or its order'
                    position = found + len(body)
            report['original_bodies_preserved'] = True
        if not scenario['headings']:
            assert not any(line.lstrip().startswith('#') for line in rendered.splitlines())
            assert 'output_contract' not in metadata
        assert not r.task_execution_state.operations
        h._execute_tool_calls.assert_not_awaited()
        if scenario.get('replay_from'):
            assert calls == 2 and paid_calls == 1
            assert r.checkpoint_base['_content_output_repair_v1']['status'] == 'validated'
            assert any(b.get('content_replaces_delivery_id') for b in blocks)
        report['status'] = 'passed'
    except Exception as error:
        report.update(status='failed', error_type=type(error).__name__, error=str(error)[:800])
        raise
    finally:
        report.update(elapsed_seconds=round(time.monotonic() - started, 3), model_calls=calls, paid_model_calls=paid_calls, replay_from=scenario.get("replay_from"), usage=usage,
                      raw_model_output=''.join(raw_chunks), model_replies=[''.join(reply) for reply in replies], business_dispatch_count=h._execute_tool_calls.await_count)
        private_write(directory / (key + '.result.json'), report)
        await adapter.close()
