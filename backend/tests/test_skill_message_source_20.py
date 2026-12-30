from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from services.agent.agent_reach.web_links import prepare_links
from services.agent.tool_executor import ToolExecutor
from services.skills.message_source import project_reply, read_reply
from tests.test_skill_chat_creation import admin_db


@pytest.fixture
def selection():
    db = admin_db()
    db.rows['conversations'].update(scope_id='actor-1', org_id=None)
    key = str(uuid4())
    db.rows['messages'] = dict(id=key, role='assistant', content=[
        dict(type='text', text='参考 https://example.org/page'),
        dict(type='thinking', text='private'),
    ])
    ctx = db, 'actor-1', None, 'conversation-1'
    return ctx, read_reply(*ctx, key)[0]


def test_selected_link_never_becomes_user_input(selection):
    ctx, source = selection
    original = [{'role': 'user', 'content': '整理为方法'}]
    view = project_reply(*ctx, source, original, replay=False)
    for replay in (False, True):
        if replay:
            view = project_reply(*ctx, source, view, replay=True)
        view, links = prepare_links(view, org_id=None, user_id=ctx[1], conversation_id=ctx[3])
        assert not links and view[1:] == original and view[0]['role'] == 'assistant'
        assert 'example.org' in view[0]['content'] and 'private' not in str(view)


def test_stale_or_foreign_selection(selection):
    ctx, source = selection
    db = ctx[0]
    with pytest.raises(HTTPException):
        read_reply(db, 'another', None, ctx[3], source['message_id'])
    with pytest.raises(HTTPException):
        read_reply(*ctx, str(uuid4()))
    db.rows['messages']['content'] = 'changed'
    with pytest.raises(HTTPException) as conflict:
        project_reply(*ctx, source, [], replay=True)
    assert conflict.value.status_code == 409
    db.rows['messages']['role'] = 'user'
    with pytest.raises(HTTPException):
        read_reply(*ctx, source['message_id'])


@pytest.mark.asyncio
async def test_executor_binds_server_selection(selection, monkeypatch):
    ctx, source = selection
    executor = SimpleNamespace(db=ctx[0], user_id=ctx[1], org_id=None,
                               conversation_id=ctx[3], skill_draft_source=source)
    monkeypatch.setattr('services.skills.chat_creation.create_proposal', lambda *a, **kw: kw)
    result = await ToolExecutor._prepare_skill_draft(executor, {'name': 'candidate'})
    assert tuple(map(str, result['source_message_ids'])) == (source['message_id'],)
    assert result['source_sha256'] == source['sha256']
