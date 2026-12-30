import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.handlers.chat.managed_receipts import checkpoint_copy, project_attempt
from services.handlers.context_compressor.summary import _build_loop_summary_input
from services.task_execution.contracts import PlanStep, WorkPlan
from services.task_execution.control_receipts import ACTIONS, KEY
from services.task_execution.native_results import import_result
from services.task_execution.reducer import complete_step, register_artifacts, revise_plan
from tests.test_mcp_read_recovery import native
from tests.test_task_execution_mcp_results import mcp_result
from tests.test_task_execution_model_bridge import setup_case, execute, call


async def run(state, ctx, record, artifact, action):
    if action != 'import_task_result':
        state = register_artifacts(state, [artifact])
    if action == 'reuse_task_text':
        state = complete_step(state, 'query', [artifact.id])
        state = revise_plan(state, WorkPlan(expected_revision=state.revision,
            steps=(*state.steps, PlanStep(id='reuse', title='复用真实查询'))))
        args = dict(step_id='reuse', source_logical_task_id=str(state.root_task_id), source_artifact_id=artifact.id)
    elif action == 'import_task_result':
        args = dict(tool_call_id=artifact.source_call_id, kind='text', step_id='query')
    else:
        args = dict(artifact_id=artifact.id)
    args.update(expected_revision=state.revision)
    saved = []

    async def save(point, payload):
        saved.append(deepcopy(payload))
        return {'outcome': 'saved'}

    runtime, prepared, handler, sink = setup_case(save, state)
    runtime.task_artifact_reader = SimpleNamespace(native_result=AsyncMock(return_value={'record': record}))
    prepared.execution_context = ctx
    blocks = []
    await execute(runtime, prepared, handler, sink, [call(action, args)], blocks)
    return runtime, prepared.messages, saved[-1], blocks


@pytest.mark.asyncio
@pytest.mark.parametrize('action', sorted(ACTIONS))
async def test_protected_control_rehydrates_per_attempt(native, action):
    state, ctx, _, artifact, body, record, current = native
    runtime, messages, saved, blocks = await run(state, ctx, record, artifact, action)
    assert KEY in messages[-1], messages[-1]
    assert 'isolated-evidence' not in str((messages, blocks, saved['messages'], saved['content_blocks']))
    assert 'isolated-evidence' not in _build_loop_summary_input(messages, list(range(len(messages))))

    async def wire(items, view=ctx):
        projected = await project_attempt(items, None, lambda _: False, view, db=object(), turn_id='turn', runtime=runtime)
        assert KEY not in projected[-1]
        return json.loads(projected[-1]['content'])

    assert (await wire(messages))['text'] == body['text']
    assert (await wire(saved['messages']))['text'] == body['text']
    assert not (await wire(messages, replace(ctx, task_id='another')))['ok']
    assert 'isolated-evidence' not in str(messages)
    old = deepcopy(saved)
    old['messages'][-1].pop(KEY)
    old['messages'][-1]['content'] = json.dumps(body)
    old['content_blocks'][0]['output'] = json.dumps(body)
    clean = checkpoint_copy(old)
    assert 'isolated-evidence' not in str((clean['messages'], clean['content_blocks']))
    assert not (await wire(clean['messages']))['ok']
    changed = deepcopy(messages)
    changed[-1][KEY]['args_sha256'] = '0' * 64
    assert not (await wire(changed))['ok']
    current.return_value = ()
    assert not (await wire(messages))['ok']
    assert not (await wire(saved['messages']))['ok']


@pytest.mark.asyncio
async def test_sample_control_still_visible():
    state, ctx, registry, record, value, _ = await mcp_result()
    artifact, _ = import_result(state, value, record, owner_task_id=state.root_task_id, context=ctx, registry=registry)
    _, messages, saved, blocks = await run(state, ctx, record, artifact, 'read_task_text')
    assert all('synthetic native sample' in str(item) for item in (messages, saved['messages'], blocks))


@pytest.mark.parametrize('malformed', [[], {'id': 'wrong'}])
def test_invalid_control_locator_cannot_break_checkpoint_or_reveal_text(native, malformed):
    state, _, _, artifact, *_ = native
    state = register_artifacts(state, [artifact])
    fn = dict(name='read_task_text', arguments=json.dumps(dict(artifact_id=malformed)))
    messages = [dict(role='assistant', tool_calls=[dict(id='bad', function=fn)]),
                dict(role='tool', tool_call_id='bad', content=json.dumps(dict(artifact_id=malformed, text='private')))]
    saved = checkpoint_copy(dict(messages=messages, _task_execution=state.model_dump(mode='json')))
    assert saved['messages'][-1][KEY] == {}
    assert 'private' not in str(saved['messages'])
