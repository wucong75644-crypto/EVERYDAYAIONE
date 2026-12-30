"""Native quote and snapshot checks plus socket-only PostgreSQL races."""
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace as Obj
import time
from unittest.mock import Mock
import pytest

from services.handlers.chat_image_request import (
    ChatImageNotAcceptedError, freeze_image_request, validate_single_image_request,
)
from services.task_execution import batch_admission as admission
from tests.test_chat_image_lifecycle_postgres import ROOT, isolated_db as isolated_db, facts as facts


@pytest.fixture
def batch(monkeypatch):
    tx = Mock()
    tx._cursor.fetchone.side_effect = [{'id': 'conversation'}, {'id': 'parent'}, None, None,
                                    dict(credits=300, accepted=[], queued=0)]
    tx.rpc.return_value.execute.return_value.data = {'outcome': 'accepted'}
    ended = []

    @contextmanager
    def transaction():
        try:
            yield tx
        except Exception:
            ended.append('rollback')
            raise
        else:
            ended.append('commit')

    monkeypatch.setattr(admission, 'active_task_identity', lambda client, *_: client is tx)
    args = {'mode': 'image_to_image', 'prompt': '蓝色封面'}
    refs = [{'workspace_path': 'test.png', 'role': 'input', 'content_sha256': 'a' * 64}]
    snapshot = freeze_image_request(args, refs, origin={'tool_call_id': 'call', 'turn_id': 'turn'},
                                    max_requests=6, max_credits=300)
    proof = dict(guard=Mock(return_value=None), expires=time.monotonic() + 60,
                 settings=validate_single_image_request(args, 1), references=deepcopy(refs))
    ledger = {'bindings': {'call': {'tool': 'generate_image'}}}
    runtime = Obj(task_id='parent', checkpoint_base={'_media_decisions_v1': ledger})
    ops = Obj(runtime=runtime, batch_approval={'call': proof})
    owner = Obj(_task_image_operations=ops, task_id='parent', conversation_id='conversation',
                user_id='owner', org_id=None, image_execution_token='test', cancellation_event=None)
    return Obj(owner=owner, ops=ops, proof=proof, tx=tx, ended=ended, snapshot=snapshot,
               submit=lambda: admission.accept_reviewed(Obj(transaction=transaction), owner, snapshot, args))


def test_confirmation_only_applies_to_reviewed_chat_drafts(batch):
    assert admission.needs_review(batch.owner, 'call')
    assert not admission.needs_review(batch.owner, 'independent')
    assert not admission.needs_review(Obj(), 'independent')
    batch.ops.batch_approval.clear()
    assert admission.needs_review(batch.owner, 'call')
    batch.ops.runtime.checkpoint_base['_media_decisions_v1']['bindings']['call']['requires_review'] = False
    assert not admission.needs_review(batch.owner, 'call')


def test_inbox_checked_after_parent_lock_and_before_accept(batch):
    assert batch.submit() == {'outcome': 'accepted'}
    sql = [call.args[0] for call in batch.tx._cursor.execute.call_args_list]
    # FK checks by parallel tool registration need KEY SHARE on this row.
    assert 'FROM conversations' in sql[0] and sql[0].rstrip().endswith('FOR NO KEY UPDATE')
    assert 'FROM tasks' in sql[1] and 'FOR UPDATE' in sql[1]
    assert 'conversation_control_events' in sql[3] and 'steer' in sql[3]
    batch.proof['guard'].assert_called_once_with()
    batch.tx.rpc.assert_called_once_with('accept_chat_image_request', {
        'p_parent_task_id': 'parent', 'p_org_id': None,
        'p_snapshot': batch.snapshot, 'p_execution_token': 'test',
    })
    assert batch.ended == ['commit']


@pytest.mark.parametrize('issue', ['deadline', 'price', 'reference', 'prompt', 'missing', 'guard',
                                    'steer', 'cancel', 'turn', 'conversation', 'owner'])
def test_new_purchase_blocked_before_rpc(batch, issue):
    if issue == 'deadline':
        batch.proof['expires'] = time.monotonic() - 1
    elif issue == 'price':
        batch.proof['settings']['estimated_credits'] += 1
    elif issue == 'reference':
        batch.snapshot['references'][0]['content_sha256'] = 'b' * 64
    elif issue == 'prompt':
        batch.snapshot['prompt'] = 'different'
    elif issue == 'missing':
        batch.ops.batch_approval.clear()
    elif issue == 'guard':
        batch.proof['guard'].side_effect = ValueError('TASK_USER_INPUT_CHANGED')
    elif issue == 'steer':
        batch.tx._cursor.fetchone.side_effect = [True, True, None, True]
    elif issue == 'cancel':
        batch.owner.cancellation_event = Obj(is_set=lambda: True)
    elif issue == 'turn':
        batch.tx._cursor.fetchone.side_effect = [True, None]
    elif issue == 'conversation':
        batch.tx._cursor.fetchone.side_effect = [None]
    elif issue == 'owner':
        batch.ops.runtime.task_id = 'other'
    with pytest.raises(ChatImageNotAcceptedError, match='CHAT_IMAGE_BATCH_CHANGED'):
        batch.submit()
    batch.tx.rpc.assert_not_called()
    assert batch.ended == ['rollback']


@pytest.mark.parametrize('changed', [False, True])
def test_accepted_child_replays_only_exact_snapshot_without_rebuy(batch, changed):
    batch.ops.batch_approval.clear()
    prior = {'id': 'old', 'assistant_message_id': 'message', 'phase': 'queued',
             'snapshot': deepcopy(batch.snapshot)}
    batch.tx._cursor.fetchone.side_effect = [True, True, prior]
    if changed:
        prior['snapshot']['prompt'] = 'changed'
        with pytest.raises(ChatImageNotAcceptedError):
            batch.submit()
    else:
        assert batch.submit() == dict(outcome='replay', task_id='old', message_id='message',
                                      submission_state='queued')
    batch.tx.rpc.assert_not_called()


def test_rpc_timeout_remains_unknown(batch):
    batch.tx.rpc.return_value.execute.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        batch.submit()
    batch.tx.rpc.assert_called_once()


# Share the socket-only, test-owned Actor schema. Only the inbox table and
# the installed 339 admission definition are needed beyond its 299 baseline.
@pytest.fixture(scope='module')
def batch_schema(isolated_db):
    import psycopg
    with psycopg.connect(isolated_db) as db:
        db.execute('''CREATE TABLE conversation_control_events (
            task_id uuid, id uuid PRIMARY KEY DEFAULT gen_random_uuid(), event_type text, status text
        )''')
        db.execute('GRANT SELECT ON conversation_control_events TO everydayai')
        migration = (ROOT / 'migrations/339_skill_composition.sql').read_text()
        marker = 'CREATE OR REPLACE FUNCTION public.accept_chat_image_request('
        body = marker + migration.split(marker, 1)[1].split('$$;', 1)[0] + '$$;'
        db.execute('SET LOCAL ROLE everydayai_owner')
        db.execute(body)


@pytest.mark.parametrize('scenario', ['steer', 'replay', 'short', 'exact'])
def test_review_and_pending_steer_serialize_on_parent(batch_schema, facts, scenario):
    import psycopg
    from concurrent.futures import ThreadPoolExecutor
    from core.local_db import LocalDBClient
    from services.task_execution.user_control import scope_database

    snapshot = facts['snapshot']
    origin = snapshot['origin']
    args = {'mode': 'text_to_image', 'prompt': 'exact'}
    grant = dict(guard=lambda: None, expires=time.monotonic() + 30,
                 settings=validate_single_image_request(args, 0), references=[])
    owner = Obj(task_id=facts['parent'], user_id=facts['user'], org_id=None, image_execution_token=facts['token'],
                conversation_id=origin['conversation_id'], cancellation_event=None,
                _task_image_operations=Obj(batch_approval={'call-1': grant}, runtime=Obj(task_id=facts['parent'])))
    client = LocalDBClient(psycopg.conninfo.make_conninfo(facts['dsn'], user='everydayai'))
    scoped = scope_database(client, owner.user_id, None)
    try:
        with psycopg.connect(facts['dsn']) as inbox, ThreadPoolExecutor(max_workers=2) as pool:
            inbox.execute('SELECT id FROM tasks WHERE id=%s FOR UPDATE', (owner.task_id,))
            if scenario in ('short', 'exact'):
                owner._task_image_operations.batch_approval['call-2'] = deepcopy(grant)
                # Set capacity on the locked parent, prior to either admission.
                inbox.execute("""UPDATE tasks SET request_params = request_params ||
                    jsonb_build_object('_media_retry_budget_v1', jsonb_build_object(
                       'requests', 1, 'max_requests', 3, 'reserved_credits', 1,
                       'max_credits', %s::int)) WHERE id=%s""",
                              (2 * snapshot['estimated_credits'] + int(scenario == 'exact'), owner.task_id))
            jobs = [pool.submit(admission.accept_reviewed, scoped, owner, snapshot, args) for _ in range(2)]
            if scenario == 'steer':
                inbox.execute("""INSERT INTO conversation_control_events(task_id,event_type,status)
                    VALUES (%s,'steer','pending')""", (owner.task_id,))
            inbox.commit()
            if scenario in ('steer', 'short'):
                for job in jobs:
                    with pytest.raises(ChatImageNotAcceptedError):
                        job.result(timeout=10)
            else:
                results = [job.result(timeout=10) for job in jobs]
                assert sorted(row['outcome'] for row in results) == ['accepted', 'replay']
                assert results[0]['task_id'] == results[1]['task_id']
            count = {'steer': 0, 'short': 0, 'exact': 2, 'replay': 1}[scenario]
            if scenario == 'exact':
                second = freeze_image_request(args, [], origin={**origin, 'tool_call_id': 'call-2'},
                                              max_requests=4, max_credits=100)
                assert admission.accept_reviewed(scoped, owner, second, args)['outcome'] == 'accepted'
            assert inbox.execute("""SELECT count(*) FROM tasks WHERE type='image' AND conversation_id=%s""",
                                 (owner.conversation_id,)).fetchone()[0] == count
            budget = inbox.execute("SELECT request_params->'_media_budget_v1' FROM tasks WHERE id=%s",
                                   (owner.task_id,)).fetchone()[0]
            if scenario in ('steer', 'short'):
                assert budget is None
            else:
                assert budget['requests'] == count and budget['reserved_credits'] == count * snapshot['estimated_credits']
    finally:
        client.close()


@pytest.mark.parametrize('issue', ['count', 'budget', 'retry_cost', 'wallet', 'queued'])
def test_shortfall_for_second_item_rejects_first_purchase(batch, issue):
    batch.ops.batch_approval['second'] = deepcopy(batch.proof)
    cost = batch.proof['settings']['estimated_credits']
    parent = {'id': 'parent', 'budget': {}, 'retry': {}}
    wallet = dict(credits=2 * cost, accepted=[], queued=0)
    if issue == 'count':
        batch.snapshot['budget']['max_requests'] = 1
    elif issue == 'budget':
        parent['budget'].update(max_credits=2 * cost - 1)
    elif issue == 'retry_cost':
        parent['budget'].update(max_credits=2 * cost)
        parent['retry'].update(reserved_credits=1)
    elif issue == 'wallet':
        wallet['credits'] -= 1
    elif issue == 'queued':
        wallet['queued'] = 1
    batch.tx._cursor.fetchone.side_effect = [True, parent, None, None, wallet]
    with pytest.raises(ChatImageNotAcceptedError, match='BUDGET_EXCEEDED'):
        batch.submit()
    batch.tx.rpc.assert_not_called()


def test_prior_sibling_not_double_charged(batch):
    batch.ops.batch_approval['first'] = deepcopy(batch.proof)
    cost = batch.proof['settings']['estimated_credits']
    parent = dict(budget=dict(requests=1, max_requests=2, reserved_credits=cost, max_credits=2 * cost))
    wallet = dict(credits=cost, accepted=['first'], queued=0)
    batch.tx._cursor.fetchone.side_effect = [True, parent, None, None, wallet]
    assert batch.submit() == {'outcome': 'accepted'}


def test_six_new_items_after_twelve_completed(batch_schema, facts):
    import psycopg
    from core.local_db import LocalDBClient
    from services.task_execution.user_control import scope_database

    args = {'mode': 'text_to_image', 'prompt': 'exact'}
    origin = facts['snapshot']['origin']
    grant = dict(guard=lambda: None, expires=time.monotonic() + 30,
                 settings=validate_single_image_request(args, 0), references=[])
    grants = {f'new-{index}': deepcopy(grant) for index in range(6)}
    owner = Obj(task_id=facts['parent'], user_id=facts['user'], org_id=None, image_execution_token=facts['token'],
                conversation_id=origin['conversation_id'], cancellation_event=None,
                _task_image_operations=Obj(batch_approval=grants, runtime=Obj(task_id=facts['parent'])))
    with psycopg.connect(facts['dsn']) as db:
        db.execute('UPDATE users SET credits=300 WHERE id=%s', (owner.user_id,))
        db.execute("""UPDATE tasks SET request_params = request_params ||
            '{"_media_budget_v1":{"requests":12,"reserved_credits":12,"max_requests":15,"max_credits":300}}'
            WHERE id=%s""", (owner.task_id,))
        db.execute("""INSERT INTO tasks(user_id,conversation_id,type,status,request_params)
            SELECT %s,%s,'image','completed',jsonb_build_object('_media_request_v1',jsonb_build_object(
                    'estimated_credits',1,'origin',jsonb_build_object('parent_task_id',%s::text,
                    'tool_call_id','old-'||i))) FROM generate_series(1,12) i""",
                   (owner.user_id, owner.conversation_id, owner.task_id))
    client = LocalDBClient(psycopg.conninfo.make_conninfo(facts['dsn'], user='everydayai'))
    try:
        scoped = scope_database(client, owner.user_id, None)
        for key in grants:
            snapshot = freeze_image_request(args, [], origin={**origin, 'tool_call_id': key},
                                            max_requests=15, max_credits=300)
            assert admission.accept_reviewed(scoped, owner, snapshot, args)['outcome'] == 'accepted'
        with psycopg.connect(facts['dsn']) as db:
            budget = db.execute("SELECT request_params->'_media_budget_v1' FROM tasks WHERE id=%s",
                                (owner.task_id,)).fetchone()[0]
            assert budget['requests'] == 18
            assert budget['reserved_credits'] == 12 + 6 * grant['settings']['estimated_credits']
    finally:
        client.close()
