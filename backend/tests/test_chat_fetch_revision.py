"""Exercise the deployed revision gate at the recovery transaction boundary."""
from types import SimpleNamespace
from uuid import uuid4
import psycopg
import pytest
from core.local_db import LocalDBClient
from services.handlers.chat_fetch_ledger import transition
from services.handlers.chat_image_lifecycle import ChatImageLifecycle
from services.handlers.chat_image_request import freeze_image_request, LIFECYCLE_KEY
from tests.test_chat_image_lifecycle_postgres import claim, worker_rpc
from tests.test_task_execution_children_postgres import child_case, accept_child
from tests.test_task_execution_requirement_changes_postgres import (
    child_gate_db, revision_db, change_db, continuation_db, children_db, operation_db,
    task_db, composition_db, ecom_db, isolated_db, steer, capture, connect,
)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['send', 'restage'])
async def test_pending_steer_blocks_recovery(child_gate_db, monkeypatch, action):
    f, _, original = await child_case(child_gate_db, monkeypatch, binding_version=3)
    snapshot = freeze_image_request(dict(mode='image_to_image', prompt=original['prompt']),
        [dict(workspace_path='original.png', content_sha256='a'*64, role='reference')],
        origin=original['origin'], max_requests=6, max_credits=100)
    child = accept_child(f, snapshot)['task_id']
    assert claim(f, child)['outcome'] == 'claimed'
    db = LocalDBClient(psycopg.conninfo.make_conninfo(child_gate_db, user='everydayai'),
                       min_size=1, max_size=3)
    try:
        svc = ChatImageLifecycle(db, SimpleNamespace())
        identity = dict(id=child, user_id=f['user'])
        token = (await svc.refresh(identity))['request_params'][LIFECYCLE_KEY]['claim_token']
        assert worker_rpc(f, 'mark_chat_image_dispatch', child, token)['outcome'] == 'dispatch'
        assert worker_rpc(f, 'bind_chat_image_submission', child, token, uuid4().hex)['outcome'] == 'accepted'
        task = await svc.refresh(identity)
        assert task['request_params']['_agent_task_dependency_v1']['root_task_id'] == f['task']
        failure = dict(status='failed', fail_code='400', error='Image fetch failed')
        assert await transition(svc, task, 'wait', payload=failure, window=120) == 'waiting'
        task = await svc.refresh(identity)
        with connect(f) as c:
            capture(c, f, steer(c, f, '暂停出图，先给我看方案'))
        assert await transition(svc, task, action) == 'ignored'
        state = (await svc.refresh(identity))['request_params'][LIFECYCLE_KEY]['chat_fetch']
        assert state['phase'] == 'waiting' and not state.get('restaged')
    finally:
        db.close()
