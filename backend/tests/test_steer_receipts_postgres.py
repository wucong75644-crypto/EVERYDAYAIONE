"""The user, the controller and the worker share one real PostgreSQL event."""
import asyncio
from functools import partial
from types import SimpleNamespace
from uuid import uuid4
import psycopg
import pytest

from api.routes.task_steer import WithdrawSteer
from core.exceptions import NotFoundError
from core.local_db import AsyncLocalDBClient, LocalDBClient
from services.conversation_commands import CommandType, ConversationCommand, SafePoint
from services.conversation_turn_runtime import ConversationTurnRuntime
from services.task_execution.steer_receipts import receipts
from services.task_execution import user_changes
from tests.test_task_execution_user_changes_postgres import (
    change_db, continuation_db, children_db, operation_db, task_db, composition_db, ecom_db,
    isolated_db, prepared, connect, steer, capture, save,
)


@pytest.fixture
def store(change_db):
    with psycopg.connect(change_db) as c:
        c.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS scope_type text DEFAULT 'user'")
        c.execute("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS client_task_id text, ADD COLUMN IF NOT EXISTS external_task_id text, ADD COLUMN IF NOT EXISTS created_at timestamptz DEFAULT now(), ADD COLUMN IF NOT EXISTS execution_attempt integer DEFAULT 1, ADD COLUMN IF NOT EXISTS assistant_message_id uuid")
    db = LocalDBClient(psycopg.conninfo.make_conninfo(change_db, user='everydayai'))
    try:
        yield db
    finally:
        db.close()


def setup_command(dsn, db, *, version=3):
    f, cp = prepared(dsn, binding_version=version)
    request = uuid4()
    with connect(f) as c:
        event = steer(c, f, key=f'steer:{request}')
    read = partial(receipts, db, user_id=f['user'], org_id=None, conversation_id=f['conv'])
    action = WithdrawSteer(conversation_id=f['conv'], task_id=f['task'], request_id=request, event_id=event)
    return f, cp, read, action


def test_exact_projection_and_capture_wins_over_withdraw(change_db, store):
    f, cp, read, action = setup_command(change_db, store)
    with connect(f) as c:
        other = steer(c, f, key=f'steer:{uuid4()}')
        assert other != str(action.event_id)
    assert len(read()['items']) == 2
    assert read(user_id=str(uuid4()))['items'] == []
    assert read(org_id=str(uuid4()))['items'] == []
    assert read(request_id=uuid4())['items'] == []
    [item] = read(request_id=action.request_id)['items']
    assert item['status'] == 'enqueued' and item['can_withdraw']
    with pytest.raises(NotFoundError):
        read(request_id=uuid4(), withdraw=action)
    with pytest.raises(NotFoundError):
        read(request_id=action.request_id, withdraw=action.model_copy(update={'task_id': str(uuid4())}))
    with connect(f) as c:
        box = capture(c, f, str(action.event_id))['inbox']
    result = read(request_id=action.request_id, withdraw=action)
    assert not result['can_withdraw'] and result['status'] == 'enqueued'
    box['items'][0]['delivered'] = True
    cp['_task_user_changes'] = box
    with connect(f) as c:
        save(c, f, cp, expected=cp['_task_execution']['revision'])
    assert read(request_id=action.request_id)['items'][0]['status'] == 'delivered'
    cp['_request_context_v1'] = {'catalog_version': 2}
    cp['_task_direct_seen'] = [str(action.event_id)]
    with connect(f) as c:
        save(c, f, cp, expected=cp['_task_execution']['revision'])
    [row] = read(request_id=action.request_id)['items']
    assert row['status'] == 'processed' and 'opaque_context' not in str(row)


@pytest.mark.asyncio
async def test_withdraw_wins_even_after_worker_load(change_db, store):
    f, cp, read, action = setup_command(change_db, store)
    runtime = ConversationTurnRuntime(conversation_id=f['conv'], task_id=f['task'], turn_id=f['turn'],
                                      cancellation_event=asyncio.Event(), execution_token=f['token'])
    runtime.task_execution_state = SimpleNamespace(image_binding_version=3, root_task_id=f['task'])
    runtime.push(ConversationCommand(str(action.event_id), CommandType.STEER, f['conv'], f['task'],
                                    payload={'message': '先只写提示词，不要生图'}, event_id=str(action.event_id)))
    for _ in range(2):
        assert read(request_id=action.request_id, withdraw=action)['status'] == 'withdrawn'
    with connect(f) as c:
        assert steer(c, f, key=f'steer:{action.request_id}') == str(action.event_id)
    db = AsyncLocalDBClient(psycopg.conninfo.make_conninfo(change_db, user='everydayai'))
    await db.open()
    try:
        async def run(event_id):
            return await user_changes.capture(db, actor_user_id=f['user'], org_id=None, task_id=f['task'],
                                              execution_token=f['token'], event_id=event_id)
        runtime.task_user_change_capture = run
        await runtime.safe_point(SafePoint.BEFORE_MODEL)
        assert not runtime.knowledge_input_changed
        assert [command.command_type for command in runtime.applied_commands] == [CommandType.USER_TURN]
        assert runtime.consume_steer_messages() == []
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            await run(str(uuid4()))
    finally:
        await db.close()
    assert read()['items'][0]['status'] == 'withdrawn'


def test_no_legacy_withdrawal_or_unproved_processing(change_db, store):
    f, cp, read, action = setup_command(change_db, store, version=1)
    assert not read(request_id=action.request_id, withdraw=action)['can_withdraw']
    with psycopg.connect(change_db) as c:
        c.execute("UPDATE tasks SET status='failed' WHERE id=%s", (f['task'],))
    assert read()['items'][0]['status'] == 'unprocessed'


def test_http_owned_and_keyed_recovery(change_db, store):
    from api.deps import get_org_context, get_scoped_db
    from api.routes.task import router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    f, _, _, action = setup_command(change_db, store)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_org_context] = lambda: SimpleNamespace(user_id=f['user'], org_id=None)
    app.dependency_overrides[get_scoped_db] = lambda: store
    with TestClient(app) as client:
        params = {'conversation_id': f['conv'], 'request_id': str(action.request_id)}
        response = client.get('/tasks/steer/receipts', params=params)
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        assert response.json()['items'][0]['can_withdraw']
        posted = client.post('/tasks/steer/withdraw', json=action.model_dump(mode='json'))
        assert posted.status_code == 200 and posted.json()['status'] == 'withdrawn'
        assert client.get('/tasks/steer/receipts', params=params).json()['items'] == [posted.json()]
        with psycopg.connect(change_db) as c:
            c.execute("UPDATE users SET status='inactive' WHERE id=%s", (f['user'],))
        assert client.get('/tasks/steer/receipts', params=params).json() == {'items': []}


@pytest.mark.asyncio
async def test_ignored_event_cannot_be_rerouted_to_control(change_db, store, monkeypatch):
    from api.routes import ws
    from unittest.mock import AsyncMock
    f, _, read, action = setup_command(change_db, store)
    row = read(request_id=action.request_id, withdraw=action)
    monkeypatch.setattr(ws, 'get_db', lambda: store)
    monkeypatch.setattr(ws, 'load_control_tasks', lambda *a, **k: pytest.fail('rerouted a withdrawn input'))
    send = AsyncMock()
    monkeypatch.setattr(ws.ws_manager, 'send_to_connection', send)
    for text in (row['message'], '取消原任务'):
        await ws._handle_message('conn', f['user'], {'type': 'user_steer', 'payload': {
            'task_id': f['task'], 'conversation_id': f['conv'], 'message': text,
            'request_id': str(action.request_id), 'retry': True,
        }}, org_id=None)
        assert send.await_args.args[1]['payload']['outcome'] == 'unconfirmed'


@pytest.mark.asyncio
async def test_actual_websocket_addition_and_duplicate(change_db, store, monkeypatch):
    from api.routes import ws
    from unittest.mock import AsyncMock
    f, _ = prepared(change_db, binding_version=3)
    with psycopg.connect(change_db) as c:
        c.execute("UPDATE tasks SET client_task_id='web-id' WHERE id=%s", (f['task'],))
    db = AsyncLocalDBClient(psycopg.conninfo.make_conninfo(change_db, user='everydayai'))
    await db.open()
    monkeypatch.setattr(ws, 'get_db', lambda: store)
    monkeypatch.setattr(ws, 'get_async_db', AsyncMock(return_value=db))
    route = AsyncMock(return_value=SimpleNamespace(action=ws.ControlAction.NONE))
    monkeypatch.setattr(ws.ConversationControlRouter, 'route', route)
    monkeypatch.setattr('services.conversation_worker.RedisConversationWakeup.publish', AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr(ws.ws_manager, 'send_to_connection', send)
    request = str(uuid4())
    payload = {'task_id': 'web-id', 'conversation_id': f['conv'], 'message': '金额含税', 'request_id': request}
    try:
        for text in ('金额含税', '金额含税', '取消任务'):
            await ws._handle_message('conn', f['user'], {'type': 'user_steer', 'payload': {
                **payload, 'message': text,
            }}, org_id=None)
        assert [c.args[1]['payload']['outcome'] for c in send.await_args_list] == ['enqueued', 'enqueued', 'unconfirmed']
        assert route.await_count == 1
        [item] = receipts(store, user_id=f['user'], org_id=None, conversation_id=f['conv'])['items']
        assert item['request_id'] == request and item['task_id'] == 'web-id' and item['message'] == payload['message']
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('revoked', ['user','organization','member','repeat'])
async def test_ws_checks_live_identity_and_control_number(change_db, store, monkeypatch, revoked):
    from api.routes import ws
    from unittest.mock import AsyncMock, Mock
    f, _ = prepared(change_db, binding_version=3)
    org = str(uuid4()) if revoked in {'organization','member'} else None
    with psycopg.connect(change_db) as c:
        if org:
            c.execute('INSERT INTO organizations(id) VALUES(%s)', (org,))
            c.execute('INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)', (org,f['user']))
            c.execute('UPDATE tasks SET org_id=%s WHERE id=%s', (org,f['task']))
            c.execute('UPDATE conversations SET org_id=%s WHERE id=%s', (org,f['conv']))
        if revoked == 'user':
            c.execute("UPDATE users SET status='inactive' WHERE id=%s", (f['user'],))
        if revoked == 'organization':
            c.execute("UPDATE organizations SET status='inactive' WHERE id=%s", (org,))
        if revoked == 'member':
            c.execute("UPDATE org_members SET status='inactive' WHERE org_id=%s", (org,))
    monkeypatch.setattr(ws, 'get_db', lambda: store)
    route = AsyncMock(return_value=SimpleNamespace(action=ws.ControlAction.PAUSE))
    monkeypatch.setattr(ws.ConversationControlRouter, 'route', route)
    command = Mock(return_value=dict(outcome='requested',task_id=f['task']))
    monkeypatch.setattr(ws, 'execute_control_action', command)
    monkeypatch.setattr('services.conversation_task.apply_control_delivery', AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr(ws.ws_manager, 'send_to_connection', send)
    payload = dict(task_id=f['task'], conversation_id=f['conv'], message='暂停', request_id=str(uuid4()))
    for i in range(2):
        await ws._handle_message('conn', f['user'], {'type':'user_steer','payload':payload},org_id=org)
        if revoked == 'repeat':
            with psycopg.connect(change_db) as c:
                c.execute('UPDATE tasks SET execution_attempt=execution_attempt+1 WHERE id=%s',(f['task'],))
    assert (route.await_count, command.call_count) == ((1,1) if revoked == 'repeat' else (0,0))
    with psycopg.connect(change_db) as c:
        assert c.execute('SELECT count(*) FROM conversation_control_events WHERE task_id=%s', (f['task'],)).fetchone()[0] == int(revoked == 'repeat')
    if revoked == 'repeat':
        from services.task_execution.steer_admission import fingerprint
        read = partial(receipts, store, conversation_id=f['conv'], user_id=f['user'], org_id=None)
        assert read()['items'] == []
        [item] = read(request_id=payload['request_id'])['items']
        assert item['status'] == 'control_accepted' and item['message_sha256'] == fingerprint(payload['message'])
        assert send.await_args.args[1]['payload']['outcome'] == 'control_applied'
        await ws._handle_message('conn', f['user'], {'type':'user_steer','payload':{**payload, 'message':'取消'}},org_id=org)
        assert send.await_args.args[1]['payload']['outcome'] == 'unconfirmed'
        assert route.await_count == command.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('decision', ['pause','none'])
async def test_revocation_during_classification_never_admits(change_db, store, monkeypatch, decision):
    from api.routes import ws
    from unittest.mock import AsyncMock, Mock
    f, _ = prepared(change_db, binding_version=3)
    monkeypatch.setattr(ws, 'get_db', lambda: store)
    async def revoke(*a, **k):
        with psycopg.connect(change_db) as c:
            c.execute("UPDATE users SET status='inactive' WHERE id=%s", (f['user'],))
        return SimpleNamespace(action=ws.ControlAction(decision))
    monkeypatch.setattr(ws.ConversationControlRouter, 'route', revoke)
    command = Mock()
    monkeypatch.setattr(ws, 'execute_control_action', command)
    send = AsyncMock()
    monkeypatch.setattr(ws.ws_manager, 'send_to_connection', send)
    payload = dict(task_id=f['task'], conversation_id=f['conv'], message='暂停', request_id=str(uuid4()))
    await ws._handle_message('conn', f['user'], {'type':'user_steer','payload':payload}, org_id=None)
    assert send.await_args.args[1]['payload']['outcome'] == 'unconfirmed'
    command.assert_not_called()
    with psycopg.connect(change_db) as c:
        assert c.execute('SELECT count(*) FROM conversation_control_events WHERE task_id=%s',
                         (f['task'],)).fetchone()[0] == 0


def test_conflicting_control_receipt_rolls_back_same_transaction(change_db, store):
    from services.task_execution import steer_admission
    from services.task_execution.user_control import scope_database
    f, _ = prepared(change_db, binding_version=3)
    db = scope_database(store, f['user'], None)
    candidate = db.table('tasks').select('id,conversation_id,turn_id,execution_attempt,status').eq(
        'id', f['task']).maybe_single().execute().data
    request = str(uuid4())
    with pytest.raises(steer_admission.SteerConflict):
        with steer_admission.admission(db, candidate, f['user'], None, request) as tx:
            scoped = scope_database(tx, f['user'], None)
            assert scoped._cursor is tx._cursor
            scoped._cursor.execute("UPDATE tasks SET execution_attempt=execution_attempt+1 WHERE id=%s", (f['task'],))
            for _ in range(2):
                steer_admission.record_control(scoped, candidate, request, '暂停', 'pause',
                    dict(task_id=f['task'],outcome='requested'))
    with connect(f) as c:
        assert c.execute('SELECT execution_attempt FROM tasks WHERE id=%s', (f['task'],)).fetchone()[0] == candidate['execution_attempt']
        assert c.execute('SELECT count(*) FROM conversation_control_events WHERE task_id=%s', (f['task'],)).fetchone()[0] == 0
