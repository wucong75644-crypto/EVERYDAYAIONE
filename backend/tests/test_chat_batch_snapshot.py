"""Batch-boundary regressions. Real host, executor, policy and adopt; no business I/O."""
import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.handlers.chat_tool_mixin import ChatToolMixin
from services.task_execution.bootstrap import TaskBootstrap
from services.conversation_state import ConversationStopRequested
from services.task_execution.reach_operations import ReachOperationLifecycle
from tests.test_task_execution_reducer import state
from tests.tool_runtime_support import IdentityDB

pytestmark = pytest.mark.asyncio


class Host(ChatToolMixin):
    def __init__(self, *, bootstrap=False):
        s = self.base = state(org_id=uuid4(), image_binding_version=3)
        self.org_id = str(s.org_id)
        self.db = IdentityDB(str(s.actor_user_id), self.org_id)
        self._actor_enabled = True
        self._actor_execution_token = str(uuid4())
        self._actor_turn_id = str(uuid4())
        self._actor_runtime = SimpleNamespace(
            task_id=str(s.root_task_id), task_execution_state=None if bootstrap else s,
            committed_task_execution_revision=None if bootstrap else s.revision,
            replay_save_sequence=0, checkpoint_base={}, task_user_changes=None,
            task_bootstrap=TaskBootstrap(
                task_id=s.root_task_id, input_message_id=s.source_message_ids[0],
                conversation_id=s.conversation_id, actor_user_id=s.actor_user_id,
                execution_identity=s.execution_identity, org_id=s.org_id,
                original_goal=s.original_goal,
            ) if bootstrap else None,
        )
        self.seen = []

    def commit(self, **fields):
        runtime = self._actor_runtime
        previous = runtime.task_execution_state or self.base
        updated = previous.model_copy(update={'revision': previous.revision + 2, **fields})
        ReachOperationLifecycle.adopt(SimpleNamespace(runtime=runtime), SimpleNamespace(state=updated))

    async def run(self, actions, step):
        self.step = step
        calls = []
        for i, action in enumerate(actions):
            args = {'action': action}
            if action == 'update':
                args.update(task_name='测试日报', definition={'time_str': '09:05'})
            calls.append(dict(name='manage_scheduled_task', id=f'id{i}', arguments=json.dumps(args)))
        s = self.base
        return await self._execute_tool_calls(
            calls, str(s.root_task_id), str(s.conversation_id), 'msg', str(s.actor_user_id),
            0, permission_mode='plan',
        )

    async def _execute_single_tool(self, tc, executor, *unused):
        snapshot = executor._task_execution_state
        self.seen.append((tc['id'], snapshot, executor))
        await self.step(tc['id'], executor)
        return tc, 'ok', False, 'ok'


@pytest.mark.parametrize('actions,expected', [
    (['list', 'update'], [0, 0]),
    (['update', 'list'], [0, 2]),
    (['update', 'update', 'list'], [0, 2, 4]),
])
async def test_successive_commits_preserve_call_order(actions, expected):
    host = Host()

    async def invoke(key, executor):
        assert executor._task_execution_state is host._actor_runtime.task_execution_state
        if actions[int(key[2:])] == 'update':
            host.commit()

    results = await host.run(actions, invoke)
    assert [row[0]['id'] for row in results] == [f'id{i}' for i in range(len(actions))]
    assert [s.revision for _, s, _ in host.seen] == expected
    assert all(ex is host.seen[0][2] for _, _, ex in host.seen)


async def test_bootstrap_becomes_committed_task():
    host = Host(bootstrap=True)

    async def invoke(key, executor):
        if key == 'id0':
            assert executor._task_execution_state is None
            host.commit()
        else:
            assert executor._task_execution_state is host._actor_runtime.task_execution_state

    await host.run(['update', 'list'], invoke)
    assert len(host.seen) == 2


async def test_parallel_reads_share_frozen_batch_before_next_proposal():
    host = Host()
    ready = asyncio.Event()
    finished = set()

    async def invoke(key, executor):
        if key == 'id0':
            host.commit()
        elif key in ('id1', 'id2'):
            if key == 'id2':
                ready.set()
            await asyncio.wait_for(ready.wait(), 2)
            assert executor._task_execution_state is host._actor_runtime.task_execution_state
            finished.add(key)
        else:
            assert finished == {'id1', 'id2'}

    results = await host.run(['update', 'list', 'list', 'update'], invoke)
    assert [r[0]['id'] for r in results] == ['id0', 'id1', 'id2', 'id3']
    assert host.seen[1][1] is host.seen[2][1]


@pytest.mark.parametrize('change', ['input', 'uncommitted', 'rollback'])
async def test_no_unrelated_or_unconfirmed_state_is_adopted(change):
    host = Host()

    async def invoke(key, executor):
        if key == 'id0':
            if change == 'input':
                host.commit(requirements_revision=1)
            elif change == 'uncommitted':
                host.commit()
                host._actor_runtime.committed_task_execution_revision = 0
            else:
                host.commit()
        elif change == 'rollback' and key == 'id1':
            host.commit(revision=1)
        else:
            assert executor._task_execution_state is not host._actor_runtime.task_execution_state

    actions = ['update', 'update', 'list'] if change == 'rollback' else ['update', 'list']
    with pytest.raises(ConversationStopRequested):
        await host.run(actions, invoke)
    assert len(host.seen) == len(actions) - 1


@pytest.mark.parametrize('error', [asyncio.CancelledError, RuntimeError])
async def test_interrupted_parallel_read_drains_sibling_before_exit(error):
    host = Host()
    entered, closed = asyncio.Event(), asyncio.Event()

    async def invoke(key, executor):
        if key == 'id0':
            await asyncio.wait_for(entered.wait(), 2)
            raise error()
        assert key == 'id1'
        entered.set()
        try:
            await asyncio.sleep(5)
        finally:
            closed.set()

    with pytest.raises(error):
        await host.run(['list', 'list', 'update'], invoke)
    assert closed.is_set() and len(host.seen) == 2
