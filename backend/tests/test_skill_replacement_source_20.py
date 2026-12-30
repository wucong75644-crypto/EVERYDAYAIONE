import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from api.routes import message
from core.exceptions import AppException
from schemas.message import GenerateRequest, GenerationType
from services.agent.tool_executor import ToolExecutor
from services.skills import message_source as src
from services.skills.chat_creation import preview_digest
from tests.test_skill_chat_creation import admin_db, settings


@pytest.fixture
def candidate(monkeypatch):
    db = admin_db()
    ctx = db, 'actor-1', None, 'conversation-1'
    db.rows['conversations'].update(scope_id=ctx[1], org_id=None)
    content = dict(catalog_metadata={'name': '原稿'}, description='说明', body='待审内容')
    row = dict(operation='create', content=content, source_message_refs=[], content_sha256=preview_digest(content),
               version=1, status='awaiting_confirmation', active=True, result={})
    selected = dict(message_id=str(uuid4()), proposal_id=str(uuid4()), version=1, content_sha256=row['content_sha256'])
    db.rows['messages'] = dict(id=selected['message_id'], role='assistant', content=[
        dict(type='skill_proposal', proposal_id=str(uuid4())),
        dict(type='skill_proposal', proposal_id=selected['proposal_id']),
    ])
    monkeypatch.setattr('core.config.get_settings', settings)
    monkeypatch.setattr(src, '_proposal', lambda *args: row if args == (*ctx, selected['proposal_id']) else None)
    return ctx, row, selected


@pytest.mark.asyncio
async def test_send_to_model_and_executor(candidate, monkeypatch):
    ctx, row, selected = candidate
    db, uid, org, conversation = ctx
    params = {src.REPLACEMENT: selected, src.SOURCE: {'replacement': 'forged'}}
    body = GenerateRequest(content=[dict(type='text', text='仅修改名字')], params=params)
    monkeypatch.setattr(message, 'resolve_generation_context', AsyncMock(return_value=GenerationType.CHAT))
    monkeypatch.setattr(message, 'load_control_tasks', lambda *a, **k: pytest.fail('misrouted control'))
    class Checked(Exception):
        pass
    monkeypatch.setattr('services.knowledge_workspace.message_intent.prepare_knowledge_intent',
                        AsyncMock(side_effect=Checked))
    with pytest.raises(Checked):
        await message._do_generate_message(None, conversation, body, SimpleNamespace(org_id=org), db, uid)
    source = body.params[src.SOURCE]
    assert source['replacement'] == selected and src.REPLACEMENT not in body.params
    user = dict(role='user', content=body.content[0].text)
    view = src.project_reply(*ctx, source, [user], replay=False)
    assert view[1:] == [user] and view[0]['role'] == 'assistant'
    material = json.loads(view[0]['content'])
    assert material['supersedes_change_set_id'] == selected['proposal_id'] and material['body'] == '待审内容'
    executor = SimpleNamespace(db=db, user_id=uid, org_id=org, conversation_id=conversation, skill_draft_source=source)
    monkeypatch.setattr('services.skills.chat_creation.create_proposal', lambda *a, **kw: kw)
    result = await ToolExecutor._prepare_skill_draft(executor, {'name': '新名字'})
    assert result['replacement'] == selected and 'source_message_ids' not in result
    assert result['arguments'] == {'name': '新名字'}
    row.update(status='expired', decision_reason='superseded',
               result=dict(superseded_by=dict(version=1, proposal_id=str(uuid4()), content_sha256=row['content_sha256'])))
    assert src.project_reply(*ctx, source, view, replay=True) is view
    with pytest.raises(HTTPException):
        src.read_replacement(*ctx, selected)
    db.rows['messages']['content'].pop()
    with pytest.raises(HTTPException):
        src.project_reply(*ctx, source, view, replay=True)


@pytest.mark.parametrize('change', [dict(version=True), dict(version=2), dict(content_sha256='f'*64),
                                     dict(message_id=str(uuid4())), dict(proposal_id=str(uuid4())), dict(extra=True)])
def test_bad_binding(candidate, change):
    ctx, row, selected = candidate
    with pytest.raises(HTTPException):
        src.read_replacement(*ctx, {**selected, **change})


def test_scope_and_drift(candidate):
    ctx, row, selected = candidate
    for other in ('wrong', None):
        with pytest.raises(HTTPException):
            src.read_replacement(ctx[0], ctx[1] if other else 'another', other, ctx[3], selected)
    row['content']['body'] = '漂移'
    with pytest.raises(HTTPException):
        src.read_replacement(*ctx, selected)


@pytest.mark.asyncio
@pytest.mark.parametrize('text,extra', [('  ', {}), ('改稿', {'skill_draft_source_message_id': str(uuid4())})])
async def test_mixed_or_empty(candidate, monkeypatch, text, extra):
    (db, uid, org, conversation), _, selected = candidate
    body = GenerateRequest(content=[dict(type='text', text=text)], params={src.REPLACEMENT: selected, **extra})
    monkeypatch.setattr(message, 'resolve_generation_context', AsyncMock(return_value=GenerationType.CHAT))
    with pytest.raises(AppException, match='单独说明'):
        await message._do_generate_message(None, conversation, body, SimpleNamespace(org_id=org), db, uid)
