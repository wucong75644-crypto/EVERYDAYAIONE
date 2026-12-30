"""Acceptance boundary for a chat-authored skill. The ordinary suite only uses synthetic replies."""
import base64
import json
from pathlib import Path

import pytest

from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat import content_tools
from services.prompt_builder.layers.static_layer import StaticLayer
from services.prompt_builder.layers.user_layer import UserLayer, UserMessageInput
from services.handlers.chat_context.image_sources import image_sources
from services.task_execution.image_visual_input import SOURCES
from tests.test_chat_created_reference_chain import (
    _create_from_chat, _select_second, _publish_and_verify,
    environment, isolated_db, postgres_socket, socket_only,  # noqa: F401
)
from tests.tool_runtime_support import sampled_attempt


class ChatTrial:
    creation_request = '帮我建个个人 Skill，上传商品图后给两个主图方案，选好再出图。'
    plan_request = '做两个主图方案'

    def __init__(self):
        self.image = (Path(__file__).parents[2] / 'frontend/public/data/previews/img2img_001.jpg').read_bytes()
        self.image_url = 'data:image/jpeg;base64,' + base64.b64encode(self.image).decode()
        self.calls = {}

    def prepare(self, prepared):
        self.prepared = prepared
        prepared.messages[0]['content'] = StaticLayer.render()

    def attach(self, monkeypatch, original, marker):
        self.marker = marker
        self.original = original
        # Attach before visual receipts and tool projection, never at the HTTP boundary.
        current = self.prepared.messages[-1]
        assert current['role'] == 'user' and current['content'] == self.plan_request
        row = dict(id=original['message_id'], role='user', content=[
            dict(type='text', text=current['content']),
            dict(type='image', name='bag.png', workspace_path='bag.png')])
        sources = image_sources(row, visible_indices=[original['content_index']])
        self.upload = UserLayer.render(UserMessageInput(
            text=current['content'], image_sources=sources, image_urls=[self.image_url])).user_message
        assert self.upload[SOURCES] == [{'reference': original, 'url': self.image_url}]
        self.prepared.messages[-1] = self.upload

        def view(handler, request, context, ref):
            assert all(str(ref[k]) == str(v) for k, v in original.items())
            return {'reference': ref, 'visually_present': True}, self.image_url

        monkeypatch.setattr(content_tools, 'read_image_view', view)

    def stream(self, stage):
        async def infer(**kwargs):
            messages, tools = kwargs['messages'], kwargs['tools']
            if stage == 'plan':
                assert self.marker in '\n'.join(str(m['content']) for m in messages)
            if stage in self.calls:
                raise AssertionError(f'{stage} already proposed. Do not replace the original call.')
            response = await self.request(stage, messages, tools, kwargs.get('tool_choice'))
            message = response['message']
            calls = message.get('tool_calls') or []
            if not calls:
                raise AssertionError(f"{stage}: model ended without a tool call, finish_reason={response.get('finish_reason')}")
            for call in calls:
                fn = call['function']
                if fn['name'] in ('prepare_skill_draft', 'save_task_text', 'generate_image'):
                    assert len(calls) == 1
                    assert fn['name'] == dict(create='prepare_skill_draft', plan='save_task_text',
                                              choose='generate_image')[stage]
                    self.calls[stage] = json.loads(fn['arguments'])
                    if stage == 'create':
                        self.created = self.calls[stage]
            yield StreamChunk(
                attempt_context=sampled_attempt(tools, kwargs.get('tool_choice')),
                content=message.get('content') or '', finish_reason=response['finish_reason'],
                tool_calls=[ToolCallDelta(index=i, id=call['id'], name=call['function']['name'],
                                          arguments_delta=call['function']['arguments'])
                            for i, call in enumerate(calls)])
        return infer

    def verify_first(self, runtime, result, transcript):
        receipt = runtime.checkpoint_base.get('_content_response_v1') or {}
        assert receipt.get('phase') == 'committed', (
            'plan did not commit', receipt.get('phase'), receipt.get('error_code'))
        self.drafts = self.calls['plan']['document']['items']
        assert len(self.drafts) == 2
        visible = '\n'.join(b['text'] for b in result.content_blocks if b['type'] == 'text')
        for draft in self.drafts:
            assert any(b['text'] in visible for b in draft['blocks'] if b.get('purpose') == 'input')
        transcript.extend([self.upload, dict(role='assistant', content=visible)])

    def selection(self, group):
        source = self.calls['choose']['content_source']
        assert source['content_ref'] == group['content_ref'] and source['item_index'] == 2
        return source

    def check_submission(self, args, original):
        ref, = args['references']
        assert all(ref[k] == v for k, v in original.items())
        self.prompt = args['prompt']
        required = [b for b in self.drafts[1]['blocks'] if b.get('purpose') == 'input']
        second = {b['text'] for b in required}
        first = {b['text'] for b in self.drafts[0]['blocks'] if b.get('purpose') == 'input'}
        shared = {b['text'] for b in self.calls['plan']['document'].get('shared_blocks', [])
                  if b.get('purpose') == 'input'}
        assert first - second and second - first
        assert all(text in self.prompt for text in second | shared)
        assert not any(text in self.prompt for text in first - second - shared)
        assert args.get('num_images', 1) == 1


async def run_trial(monkeypatch, isolated_db, environment, request, trial):
    settings, skill, body = await _create_from_chat(monkeypatch, environment, None, evaluator=trial)
    assert 'smart' in skill.catalog_metadata.task_modes
    state, facts, raw_db = await _select_second(monkeypatch, environment, request, isolated_db,
                                                settings, skill, body, True, evaluator=trial)
    await _publish_and_verify(monkeypatch, raw_db, settings, facts, state, evaluator=trial)


class RecordedTrial(ChatTrial):
    async def request(self, stage, messages, tools, choice):
        if stage == 'create':
            if not getattr(self, 'queried', False):
                self.queried = True
                return dict(message=dict(tool_calls=[dict(id='lookup', function=dict(
                    name='list_personal_skills_for_edit', arguments='{}'))]), finish_reason='tool_calls')
            name = 'prepare_skill_draft'
            args = dict(name='纸品摄影', description='为纸品撰写两个摄影方案。', body='依据原图给出两稿，待用户选定后再执行。',
                        intended_use='chat', workflow_output_profile='content-blocks-v1',
                        tool_scope=dict(mode='subset', names=['save_task_text', 'generate_image']))
        elif stage == 'plan':
            from re import search
            name = 'save_task_text'
            handle = search(r'img_[a-z0-9]+_\d+', str(messages) + str(tools)).group()
            material = dict(reference=dict(image_ref=handle), role='原产品', usage='input')
            args = dict(text='', show_content=True, delivery_complete=True, continue_execution=False,
                        document=dict(items=[dict(title=t, blocks=[dict(text=t, purpose='input')],
                                                  materials=[material]) for t in ['白底陈列', '窗边光影']],
                                      shared_blocks=[dict(text='保留原图封面', purpose='input')]))
        else:
            name = 'generate_image'
            args = dict(content_source=dict(content_ref=self.group_ref, item_index=2))
        assert name in [t['function']['name'] for t in tools]
        return dict(message=dict(tool_calls=[dict(id=stage, function=dict(name=name, arguments=json.dumps(args)))]),
                    finish_reason='tool_calls')

    async def submit(self, snapshot):
        assert snapshot['prompt'] == '保留原图封面\n\n窗边光影'
        return 'trial-second'

    async def result(self, provider_id):
        assert provider_id == 'trial-second'
        return 'https://invalid.test/second.png'


@pytest.mark.asyncio
async def test_first_save_through_delivery(monkeypatch, isolated_db, environment, request):
    await run_trial(monkeypatch, isolated_db, environment, request, RecordedTrial())



def test_creation_sources_are_optional_and_cannot_target_user_messages():
    from uuid import uuid4

    from services.skills.chat_creation import _source_message_refs
    from services.tools import build_legacy_catalog
    from tests.test_skill_chat_creation import FakeDb

    schema = build_legacy_catalog().require('prepare_skill_draft').to_schema()['function']['parameters']
    assert 'source_message_ids' not in schema['required']
    guide = schema['properties']['source_message_ids']['description']
    assert all(term in guide for term in ('省略', '历史助手回复', '用户消息'))
    message = uuid4()
    db = FakeDb(dict(conversations=dict(id='c', user_id='u', scope_type='user'),
                     messages=[dict(id=str(message), role='user', content='建个个人技能')]))
    scope = dict(actor_id='u', org_id=None, conversation_id='c', personal=True)
    assert _source_message_refs(db, **scope)[0]['message_id'] == str(message)
    with pytest.raises(PermissionError, match='SKILL_SOURCE_MESSAGE_UNAVAILABLE'):
        _source_message_refs(db, **scope, requested_message_ids=(message,))
    db.rows['messages'][0]['role'] = 'assistant'
    assert _source_message_refs(db, **scope, requested_message_ids=(message,))[0]['role'] == 'assistant'


@pytest.mark.asyncio
async def test_stop_without_call_reports_stage_and_never_fabricates_a_selection(monkeypatch):
    from unittest.mock import AsyncMock

    trial = ChatTrial()
    monkeypatch.setattr(trial, 'request', AsyncMock(return_value={
        'message': {'content': '停止'}, 'finish_reason': 'stop'}), raising=False)
    with pytest.raises(AssertionError, match='choose: .*finish_reason=stop'):
        await anext(trial.stream('choose')(messages=[], tools=[]))
    assert not trial.calls
