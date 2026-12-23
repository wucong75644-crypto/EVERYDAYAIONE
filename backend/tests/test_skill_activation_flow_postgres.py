"""Real authoring, PostgreSQL/RLS, filesystem, Actor source and model-loop simulation.

Only chat preparation/provider replies and checkpoint persistence are controlled.
Identity resolution, Skill publication/loading and tool dispatch are real.
"""
import copy
import json
import hashlib
from pathlib import Path
import yaml
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from core.local_db import LocalDBClient
from schemas.message import TextPart
from services.adapters.types import StreamChunk, ToolCallDelta
from services.conversation_commands import SafePoint, ConversationCommand, CommandType
from services.conversation_state import ConversationPauseRequested
from services.handlers.chat.execution_engine import execute_chat
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.skills.authoring_contracts import CreateSkill, DraftContent
from services.skills.runtime_source import ActorSkillSource
from services.skills.selection import SkillSelection
from tests.test_chat_execution_engine import _request
from tests.test_skill_authoring_postgres import publish
from tests.test_skill_personal_postgres import environment, postgres_socket  # noqa: F401
from tests.test_skill_runtime_actor import actor, prepared, handler
from tests.tool_context_test_utils import parse_json_tool_content


@pytest.mark.parametrize('scenario', ['manual', 'automatic', 'manual-repeat', 'manual-add-other',
                                      'automatic-repeat', 'automatic-forbidden', 'manual-only', 'manual-pause-repeat', 'manual-reference-repeat'])
async def test_full_published_skill_entrypoints(environment, monkeypatch, scenario):
    env=environment
    manual_key='reference-image-prompts' if scenario=='manual-reference-repeat' else 'manual-method'
    reference_body=None
    with env.pool.connection(privileged=True) as c:
        c.execute('ALTER TABLE conversations ADD COLUMN source TEXT DEFAULT \'web\'')
    config=env.config.model_copy(update={'skill_runtime_enabled':True,'mcp_connectors_enabled':False,
        'skill_recommendations_enabled':False,'chat_image_async_enabled':False})
    monkeypatch.setattr('core.config.get_settings',lambda:config)
    author=env.service(user=env.other,org_id=env.org,owner_scope='org')
    versions={}
    entries=[(manual_key,False)] + ([] if scenario=='manual-only' else [('auto-helper',True)])
    for key,selectable in entries:
        body='Reviewed instructions for '+key+'.'
        metadata={'name':key,'model_selectable':selectable,'tool_policy':'restricted',
                  'allowed_tool_names':['file_search','web_search']}
        if key=='reference-image-prompts':
            raw=(Path(__file__).parents[2]/'examples/skills/catalog/platform/reference-image-prompts/v4/SKILL.md').read_text()
            _,frontmatter,reference_body=raw.split('---\n',2)
            metadata=yaml.safe_load(frontmatter)['catalog']
            metadata.update(task_stage={'version':1,'output_profile':'reference-prompts-v1','restriction_scope':'phase'},
                coordination={'version':1,'kind':'workflow','claims':[
                    {'scope':'image.prompting','method':'image.prompt','actions':['plan']}]})
            body=reference_body
        pid=author.create(CreateSkill(skill_key=key,content=DraftContent(description=key,
            body=body,catalog_metadata=metadata)))['package_id']
        versions[key]=publish(author,pid)['draft']['revision']

    class ClientPool:
        @contextmanager
        def connection(self):
            with env.pool.connection() as c:
                c.commit()  # Test pool SET ROLE must finish before fluent reads set autocommit.
                yield c
    db=object.__new__(LocalDBClient);db._pool=ClientPool()
    h=handler();h.db=db;h.org_id=str(env.org)
    snapshots=[];pause_requested=False
    async def checkpoint(point,payload):
        nonlocal pause_requested
        snapshots.append((point,copy.deepcopy(payload)))
        if scenario=='manual-pause-repeat' and point is SafePoint.AFTER_SKILL_ACTIVATION and not pause_requested:
            pause_requested=True
            runtime.push(ConversationCommand('pause',CommandType.PAUSE,'conv-1','task-1','turn-1'))
        return {'outcome':'saved'}
    runtime=actor(checkpoint)
    captures=[];loads=[]
    original_load=ActorSkillSource.load
    async def tracked_load(self,candidate,**kwargs):
        loads.append(candidate.skill_key)
        return await original_load(self,candidate,**kwargs)
    monkeypatch.setattr(ActorSkillSource,'load',tracked_load)

    from tests.tool_runtime_support import sampled_stream

    @sampled_stream
    async def provider(**kwargs):
        captures.append(copy.deepcopy({'messages':kwargs['messages'],'tools':kwargs['tools']}))
        index=len(captures)-1
        target=None
        if index==0 and scenario not in {'manual','manual-only'}:
            target=manual_key if scenario in {'manual-repeat','manual-pause-repeat','manual-reference-repeat','automatic-forbidden'} else 'auto-helper'
        if index==1 and scenario=='automatic-repeat':target='auto-helper'
        if target:
            args=json.dumps({'skill_id':target})
            # Exercise real incremental argument accumulation, not _read_turn mocking.
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='provider-'+str(index),
                name='activate_skill',arguments_delta=args[:8])])
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,arguments_delta=args[8:])],finish_reason='tool_calls')
        else:
            yield StreamChunk(content='测试完成',finish_reason='stop')

    def prepare(**kwargs):
        p=prepared()
        p.execution_context=replace(p.execution_context,actor_user_id=str(env.actor),workspace_owner_id=str(env.actor),
            org_id=str(env.org),conversation_id=str(env.conversation),authorized_tool_names=frozenset({'file_search','web_search'}))
        p.tool_context.org_id=str(env.org)
        p.messages=(copy.deepcopy(kwargs['replay_context']['messages']) if kwargs.get('replay_context') else
            [{'role':'system','content':'Host policy'}, {'role':'user','content':'使用所选方法整理文字'}])
        p.stream_kwargs={};p.adapter.stream_chat=provider
        return p
    monkeypatch.setattr('services.handlers.chat.execution_engine.prepare_chat_stream',AsyncMock(side_effect=prepare))
    selection=SkillSelection(skill_id=manual_key,revision=versions[manual_key]) if scenario.startswith('manual') else None
    request=replace(_request(),user_id=str(env.actor),conversation_id=str(env.conversation),
        content=[TextPart(text='使用所选方法整理文字')],selected_skill=selection)
    sink=CollectingExecutionSink()
    if scenario=='manual-pause-repeat':
        with pytest.raises(ConversationPauseRequested):
            await execute_chat(handler=h,request=request,runtime=runtime,sink=sink)
        assert captures==[]
        request=replace(request,replay_context=snapshots[-1][1])
        runtime=actor(checkpoint);sink=CollectingExecutionSink()
    result=await execute_chat(handler=h,request=request,runtime=runtime,sink=sink)
    assert ''.join(b.get('text','') for b in result.content_blocks if b.get('type')=='text')=='测试完成'
    first=captures[0]
    first_schema=next((t['function'] for t in first['tools'] if t['function']['name']=='activate_skill'),None)
    if scenario=='manual-only':assert first_schema is None
    else:assert first_schema['parameters']['properties']['skill_id']['enum']==['auto-helper']
    first_context=next((m['content'] for m in first['messages'] if m.get('role')=='system'
        and isinstance(m.get('content'),str) and m['content'].startswith('[Current Skill task]')), '')
    assert (manual_key in first_context) is bool(selection)
    if reference_body is not None:
        assert '基于参考图的多方案生图提示词生成器' in str(first['messages'])
        assert runtime.skill_runtime.active[manual_key].body_sha256==hashlib.sha256(reference_body.encode()).hexdigest()
    else:
        assert (('Reviewed instructions for '+manual_key+'.') in str(first['messages'])) is bool(selection)
    for capture in captures:
        schema=next((t['function'] for t in capture['tools'] if t['function']['name']=='activate_skill'),None)
        catalogs=[m['content'] for m in capture['messages'] if m.get('role')=='system'
                  and isinstance(m.get('content'),str) and m['content'].startswith('[Turn Skill catalog]')]
        if schema:
            # Unactivated view embeds the catalog within Current Skill selection.
            if not catalogs:
                selection_message=next(m['content'] for m in capture['messages'] if m.get('role')=='system'
                    and isinstance(m.get('content'),str) and m['content'].startswith('[Current Skill selection]'))
                catalogs=[selection_message[selection_message.index('[Turn Skill catalog]'):]]
            assert len(catalogs)==1
            assert {c['skill_id'] for c in json.loads(catalogs[0].split('\n',1)[1])}==set(
                schema['parameters']['properties']['skill_id']['enum'])
        else:assert not catalogs
    active=set(runtime.skill_runtime.active)
    expected=({manual_key} if scenario in {'manual','manual-only','manual-repeat','manual-pause-repeat','manual-reference-repeat'} else
              {manual_key,'auto-helper'} if scenario=='manual-add-other' else
              set() if scenario=='automatic-forbidden' else {'auto-helper'})
    assert active==expected
    expected_loads=list(expected)+([manual_key] if scenario=='manual-pause-repeat' else [])
    assert sorted(loads)==sorted(expected_loads)
    steps=[b for b in result.content_blocks if b.get('type')=='skill_step']
    if scenario=='automatic-forbidden':assert len(steps)==1 and steps[0]['status']=='error'
    else:assert len(steps)==len(expected) and all(b['status']=='completed' for b in steps)
    tool_results=[]
    for _,snapshot in snapshots:
        for message in snapshot.get('messages',[]):
            if message.get('role')=='tool':tool_results.append(parse_json_tool_content(message['content']))
    if scenario.endswith('repeat'):
        repeated = [r for r in tool_results if r.get('code') == 'SKILL_ALREADY_ACTIVE']
        assert repeated and all(r['submission_state'] == 'not_dispatched' for r in repeated)
    assert runtime.skill_runtime.effective_allowed_tool_names== (set() if reference_body is not None else {'file_search','web_search'})
    h._execute_tool_calls.assert_not_awaited()
    print('FLOW_RESULT',json.dumps({'scenario':scenario,'model_rounds':len(captures),
        'body_loads':loads,'active':sorted(active),'skill_steps':[b['status'] for b in steps]},ensure_ascii=False))
