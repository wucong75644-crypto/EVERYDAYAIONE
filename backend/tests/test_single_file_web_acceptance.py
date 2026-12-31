"""Offline Web → selected original → private stream → result/revoke contract."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.test_single_file_kernel import manager, staged_csv  # noqa: F401
from api.routes import single_file_turn as web
from core.config import get_settings
from core.exceptions import AppException
from schemas.message import GenerateRequest
from services import single_file_turn as files
from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat import single_file_session as session
from services.handlers.chat_handler import ChatHandler
from services.permissions.checker import PermissionChecker


@pytest.fixture
def selected(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, 'file_workspace_root', str(tmp_path))
    monkeypatch.setattr(settings, 'jwt_secret_key', 'local-only' * 5)
    monkeypatch.setattr(files, 'enabled', lambda: True)
    monkeypatch.setattr(session, 'enabled', lambda: True)
    ctx = NS(user_id=str(uuid4()), org_id=None)
    path = files.root(ctx.user_id, None) / 'sample.csv'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'name,value\nAlice,42\n')
    response = Response()
    ref = web.select_file(web.Selection(path=path.name), ctx, response)['single_file_ref']
    assert response.headers['cache-control'] == 'no-store'
    db = MagicMock(spec=['table', 'rpc'])
    row = dict(user_id=ctx.user_id, org_id=None, context_revision=0, scope_type='user',
               source='web', id='task')
    query = db.table.return_value
    query.select.return_value = query.eq.return_value = query.maybe_single.return_value = query
    query.execute.return_value = NS(data=row)
    return ctx, db, path, ref


def test_selected_request_cannot_degrade_to_normal_chat(selected):
    ctx, db, path, ref = selected
    body = dict(content=[dict(type='text', text='统计')], generation_type='chat',
                single_file_ref=ref, client_request_id=str(uuid4()),
                client_task_id=str(uuid4()), assistant_message_id=str(uuid4()))
    assert web.SingleFileRequest(**body).single_file_ref == ref
    with pytest.raises(ValidationError):
        GenerateRequest(**body)
    with pytest.raises(ValidationError):
        web.SingleFileRequest(**dict(body, params={'other': True}))
    path.write_bytes(b'new,version\n')
    with pytest.raises(AppException, match='原件'):
        files.prepare_grant(db, ctx, 'c', ref, NS(request_id='req'))


@pytest.mark.parametrize("first_failure", [None, "invalid", "error", "await", "async_for", "async_with"])
async def test_private_file_analysis_stream_and_result(selected, monkeypatch, staged_csv, manager, first_failure):
    import hashlib
    send = manager._send_and_recv
    async def execute(path, code, timeout, *, response_observer):
        if code == 'print(missing)':
            response_observer(dict(status="error", request_id="r", private_error={"category": "NameError", "user_line": 1},
                                   code_sha256=hashlib.sha256(code.encode()).hexdigest()))
            return "error", "", []
        return await send(path, code, timeout, response_observer=response_observer)
    monkeypatch.setattr(manager, "_send_and_recv", execute)
    claims, completed = [], []
    ctx, db, path, ref = selected
    grant = files.prepare_grant(db, ctx, 'c', ref, NS(request_id='req'))
    grant.update(outcome='active', workspace_mode=files.MODE, task_id='task', conversation_id='c',
                 input_message_id='input', turn_id='turn', assistant_message_id='answer',
                 user_id=ctx.user_id, org_id=None, grant_version=1, actions=['read', 'analysis'])
    stored = {}
    running = True

    def rpc(name, params):
        if name == 'read_running_single_file_grant_v1':
            assert running and params['p_execution_token'] == 'token'
        elif name == 'read_single_file_grant_v1':
            assert not running and 'p_execution_token' not in params
        if name == 'claim_single_file_operation_v1':
            claims.append(params['p_call_id'])
        if name == 'complete_tool_invocation':
            completed.append(params['p_result'].obj)
        if name == 'store_single_file_result_v1':
            stored['text'] = params['p_text']
        if name == 'revoke_single_file_grant_v1':
            grant['outcome'] = 'revoked'
        data = {'read_running_single_file_grant_v1': grant.copy(),
                'read_single_file_grant_v1': grant.copy(),
                'begin_tool_invocation': {'outcome': 'execute'},
                'complete_tool_invocation': {'outcome': params.get('p_status')},
                'claim_single_file_operation_v1': {'outcome': 'claimed'},
                'store_single_file_result_v1': {'outcome': 'stored'},
                'read_single_file_result_v1': dict(outcome='available', result_text=stored.get('text')),
                'revoke_single_file_grant_v1': {'outcome': 'revoked'}}[name]
        return NS(execute=lambda: NS(data=data))
    db.rpc.side_effect = rpc
    for module in (files, session):
        monkeypatch.setattr(module, 'scope_database', lambda client, *_: client)
    monkeypatch.setattr(PermissionChecker, 'check_many', AsyncMock(return_value=set()))
    async def stream_chat(messages, tools, **kwargs):
        assert {tool['function']['name'] for tool in tools} == {'code_execute'}
        if first_failure and messages[-1]['role'] == 'user':
            first_code = {"invalid": "print(", "error": "print(missing)", "await": "await work()",
                          "async_for": "async for x in rows:\n    pass",
                          "async_with": "async with data:\n    pass"}[first_failure]
            args = json.dumps({"code": first_code,
                               "description": "检查数据"})
            yield StreamChunk(tool_calls=[ToolCallDelta(0, 'first', 'code_execute', args)],
                              finish_reason='tool_calls')
            return
        if messages[-1]['role'] == 'user' or messages[-1].get('tool_call_id') == 'first':
            if first_failure:
                response = json.loads(messages[-1]['content'])
                assert response['submission_state'] == ('failed' if first_failure == 'error' else 'not_dispatched')
                assert response['code'] in response['message']
                assert 'PRIVATE_TRACEBACK' not in str(messages)
                assert '新的调用编号' in response['message']
                if first_failure in ('await', 'async_for', 'async_with'):
                    assert response['category'] == 'UnsupportedAsyncSyntax' and response['user_line'] == 1
                    assert '同步 Python' in response['message']
                if first_failure == 'error':
                    assert response['category'] == 'NameError' and response['user_line'] == 1
                assert completed == [{k: response[k] for k in ('status', 'code', 'submission_state')}]
            args = json.dumps({"code": "print(pd.read_csv('sample.csv').to_string(index=False))",
                               "description": "读取表格"})
            yield StreamChunk(tool_calls=[ToolCallDelta(0, 'call', 'code_execute', args)],
                              finish_reason='tool_calls')
        else:
            assert messages[-1]['role'] == 'tool' and 'Alice' in messages[-1]['content']
            yield StreamChunk(content='Alice 42', finish_reason='stop', credits_consumed=1)
    gateway = NS(stream_chat=stream_chat, close=AsyncMock())
    monkeypatch.setattr(session, 'get_model_gateway', lambda: NS(open_chat=lambda request: gateway))
    claim = NS(task_id='task', conversation_id='c', input_message_id='input',
               turn_id='turn', execution_token='token', execution_attempt=1)
    scope = NS(context_scope='user', personal_context_allowed=True,
               actor_user_id=ctx.user_id, workspace_owner_id=ctx.user_id)
    outcome = await session.run_restricted(
        ChatHandler(db), dict(grant, model_id='offline'), claim, scope,
        [NS(type='text', text='统计')], asyncio.Event())
    running = False
    assert claims == (['first', 'call'] if first_failure == 'error' else ['call'])
    assert outcome.result_content == [{'type': 'text', 'text': files.STATUS}]
    assert web.result('c', ctx, db, Response()) == {'status': 'available', 'text': 'Alice 42'}
    assert web.revoke('c', ctx, db) == {'status': 'revoked'}
    assert web.result('c', ctx, db, Response()) == {'status': 'unavailable'}
    gateway.close.assert_awaited_once()


def test_web_submit_with_slot(selected, monkeypatch):
    from api.routes import message
    ctx, db, path, ref = selected
    app = FastAPI()
    app.include_router(message.router)
    limit = NS(check_and_acquire=AsyncMock(return_value='slot'), release=AsyncMock())
    for dep, value in [(web.OrgCtx, ctx), (web.ScopedDB, db), (web.TaskLimitSvc, limit)]:
        app.dependency_overrides[dep.__metadata__[0].dependency] = (lambda x: lambda: x)(value)
    from services.task_execution import user_control
    monkeypatch.setattr(user_control, 'scope_database', lambda client, *_: client)
    db.rpc.return_value.execute.return_value = NS(data=dict(outcome='claimed', request_id='req'))
    monkeypatch.setattr(message.MessageIdempotencyService, 'complete', MagicMock())
    generate = AsyncMock(return_value={'status': 'pending'})
    monkeypatch.setattr(message, '_do_generate_message', generate)
    body = dict(operation='send', content=[dict(type='text', text='统计')], generation_type='chat',
                single_file_ref=ref, client_request_id=str(uuid4()),
                client_task_id=str(uuid4()), assistant_message_id=str(uuid4()))
    with TestClient(app) as client:
        response = client.post('/conversations/c/messages/single-file/v1/generate',
                               headers={'Idempotency-Key': body['client_request_id']}, json=body)
    assert response.status_code == 200, response.text
    assert db.rpc.call_args.args[0] == 'claim_single_file_request_v1'
    assert db.rpc.call_args.args[1]['p_resource_id'] == ref
    kwargs = generate.await_args.kwargs
    assert kwargs['single_file_grant']['resource_id'] == ref
    assert kwargs['body'].params == {'_task_slot_id': 'slot'}


@pytest.mark.parametrize('actor_tasks,directed,expected', [
    (False, True, False), (True, False, False), (True, True, True),
])
def test_web_capability_requires_matching_enqueue_protocol(monkeypatch, actor_tasks, directed, expected):
    from services.sandbox import single_file_jail
    settings = get_settings()
    for flag in ('conversation_actor_web_enabled', 'single_file_turn_enabled',
                 'file_workspace_enabled', 'sandbox_enabled'):
        monkeypatch.setattr(settings, flag, True)
    monkeypatch.setattr(settings, 'agent_task_execution_enabled', actor_tasks)
    monkeypatch.setattr(settings, 'agent_task_model_directed_enabled', directed)
    monkeypatch.setattr(single_file_jail, 'isolation_ready', lambda: True)
    assert web.capabilities('new', None, None, Response())['enabled'] is expected


async def test_actor_enqueue_carries_private_grant_separately(selected, monkeypatch):
    from schemas.message import TextPart
    from services.handlers.base import TaskMetadata
    from services.handlers.chat import actor_enqueue
    from services.task_execution import user_control

    ctx, db, _, ref = selected
    grant = files.prepare_grant(db, ctx, 'c', ref, NS(request_id=str(uuid4())))
    monkeypatch.setattr(get_settings(), 'agent_task_execution_enabled', True)
    monkeypatch.setattr(get_settings(), 'agent_task_model_directed_enabled', True)
    monkeypatch.setattr(user_control, 'scope_database', lambda client, *_: client)
    monkeypatch.setattr(actor_enqueue, '_publish_wakeup', AsyncMock())
    db.rpc.return_value.execute.return_value = NS(data={'task_id': 'task'})
    metadata = TaskMetadata(client_task_id=str(uuid4()), input_message_id=str(uuid4()),
                            turn_id=str(uuid4()), single_file_grant=grant)
    task = await ChatHandler(db).start(str(uuid4()), 'c', ctx.user_id, [TextPart(type='text', text='统计')],
                                       {'operation': 'send', '_task_slot_id': 'slot'}, metadata)
    assert task == metadata.client_task_id
    name, payload = db.rpc.call_args.args
    assert name == 'enqueue_single_file_turn_v1'
    assert payload['p_grant'].obj == grant
    assert payload['p_delivery_context'].obj['workspace_mode'] == files.MODE
    data = payload['p_task_data'].obj
    assert data['request_params']['workspace_mode'] == files.MODE
    assert data['external_task_id'] == metadata.client_task_id
    assert ref not in str(data)


@pytest.mark.asyncio
async def test_stale_offer_is_rejected_before_ledger():
    turn = object.__new__(session.RestrictedTurn)
    row = dict(name='file_analyze', id='stale', arguments='{}')
    assert await turn.run_call(row, {'file_analyze': {}}) == {
        'submission_state': 'not_dispatched', 'code': 'TOOL_NOT_OFFERED'}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unknown", "mismatch", "lost", "duplicate"])
async def test_unconfirmed_operation_stops_without_replay(monkeypatch, mode):
    turn = object.__new__(session.RestrictedTurn)
    turn.user, turn.org, turn.boundary, turn.version = "u", None, object(), ()
    turn.grant = {"resource_version": "v1"}
    turn.claim = NS(task_id="t", turn_id="r", execution_token="token", conversation_id="c")
    turn.authorize = AsyncMock()
    turn.policy = NS(decide=lambda *_: NS(outcome="allow"))
    turn.ledger = MagicMock()
    turn.ledger.begin.return_value = {"outcome": "duplicate" if mode == "duplicate" else "execute"}
    turn.ledger.complete.return_value = {"outcome": "ownership_lost" if mode == "lost" else "uncertain"}
    execution = dict(phase="unknown" if mode == "unknown" else "finished", kernel_status="error")
    result = NS(status="error", metadata=dict(code_execution=execution,
                verified_kernel_error=mode == "lost", public_error_code="TOOL_EXECUTION_FAILED",
                submission_state="failed"), summary="private")
    execute = AsyncMock(return_value=result)
    monkeypatch.setattr(session, "root", lambda *_: None)
    monkeypatch.setattr(session, "SingleFileKernel", lambda *a, **kw: NS(execute=execute))
    row = dict(name="code_execute", id="call", arguments='{"code":"print(1)","description":"test"}')
    offers = {"code_execute": dict(function=dict(parameters={"type": "object"}))}
    with pytest.raises(RuntimeError, match="SINGLE_FILE_"):
        await turn.run_call(row, offers)
    if mode == "duplicate":
        execute.assert_not_awaited()
        turn.ledger.complete.assert_not_called()
    else:
        execute.assert_awaited_once()
        assert turn.ledger.complete.call_args.kwargs["status"] == ("succeeded" if mode == "lost" else "uncertain")
        assert "private" not in str(turn.ledger.complete.call_args)
