"""No grant is inferred from a request, a cached executor, or a result payload."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from schemas.message import GenerateRequest, TextPart
from services.handlers.chat.actor_enqueue import enqueue_web_chat
from services.handlers.chat.executor import _delivery_copy, _validate_task
from services.sandbox.executor import SandboxExecutor
from services.sandbox.workspace_scope import check_current, full_workspace
from services.tools.resource_access import ResourceAccessBoundary, ResourceRule, project_workspace_receipts
from tests.test_chat_actor_enqueue import _Handler, _metadata
from tests.test_chat_generation_executor import _task, _claim
from tests.test_task_execution_sandbox import case, execute, TaskController


FULL = ResourceAccessBoundary((ResourceRule(("read",), directories=(".",)),), "ordinary", True)
LIMITED = ResourceAccessBoundary((ResourceRule(("read",), paths=("one.csv",)),), "limited", True)


@pytest.mark.parametrize('key', ['resource_access', 'resource_access_boundary', 'resource_versions'])
async def test_unbound_scope_cannot_become_an_ordinary_request(key):
    scope = {key: LIMITED.as_dict()}
    body = {'content': [{'type': 'text', 'text': 'synthetic'}]}
    GenerateRequest.model_validate(body)
    for options in [scope, {'params': scope}]:
        with pytest.raises(ValueError, match='WORKSPACE_SCOPE_UNAVAILABLE'):
            GenerateRequest.model_validate(dict(body, **options))
    handler = _Handler()
    with pytest.raises(ValueError, match='WORKSPACE_SCOPE_UNAVAILABLE'):
        await enqueue_web_chat(handler=handler, external_task_id="task", message_id="m",
                               conversation_id="conv", user_id="u", model_id="model",
                               content=[TextPart(text="synthetic")], params=scope, metadata=_metadata())
    assert not handler.db.calls
    for field in ['request_params', 'delivery_context']:
        with pytest.raises(ValueError, match='WORKSPACE_SCOPE_UNAVAILABLE'):
            _validate_task({**_task(), field: scope}, _claim())


@pytest.mark.parametrize('when', ['lock', 'kernel', 'return'])
async def test_revocation_closes_submission_and_both_delivery_routes(monkeypatch, when):
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), "sandbox_enabled", True)
    monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
    live = FULL
    owner = SimpleNamespace(resource_access_boundary=FULL, _current_workspace_boundary=lambda: live)
    bound = SimpleNamespace(resource_access=FULL.as_dict())
    assert full_workspace(bound)
    check_current(owner, bound)
    writes = []
    async def run(*args, **kwargs):
        nonlocal live
        if when == 'kernel':
            live = LIMITED
        await kwargs['before_dispatch']()
        writes.append(1)
        live = LIMITED
        return 'ok', 'private', [{'kind': 'file'}]

    kernel = SimpleNamespace(get_or_create=AsyncMock(return_value=True), execute=run)
    sandbox = SandboxExecutor(kernel_manager=kernel, conversation_id='conv')
    sandbox._check_workspace = lambda: check_current(owner, bound)
    sandbox._upload_payload_files = AsyncMock()
    sandbox._auto_emit_missed = AsyncMock()
    if when == 'lock':
        live = LIMITED
    with pytest.raises(PermissionError):
        await sandbox.execute('print(1)')
    assert bool(writes) == (when == 'return')
    sandbox._upload_payload_files.assert_not_awaited()
    sandbox._auto_emit_missed.assert_not_awaited()


@pytest.mark.parametrize('status', ['completed', 'error'])
@pytest.mark.parametrize('name', ['code_execute', 'file_analyze'])
def test_old_receipts_and_new_output_are_rechecked_without_rewriting_history(name, status):
    step = dict(type='tool_step', tool_name=name, tool_call_id='c', status=status, output='private',
                input='private', code='private')
    sources = {'read': []} if name == 'file_analyze' else None
    protected = {'_workspace_sources': sources} if sources else {}
    messages = [{'role': 'assistant', 'content': 'unrelated'},
                {'role': 'assistant', 'tool_calls': [{'id': 'c', 'function': {'name': name, 'arguments': 'private'}}]},
                {'role': 'tool', 'tool_call_id': 'c', 'content': 'private', **protected},
                {'role': 'assistant', 'content': 'private'}]
    blocks = [step, {'type': 'text', 'text': 'private'}]
    payload = dict(messages=messages, content_blocks=blocks, result_content=blocks)
    original = deepcopy(payload)
    handler = SimpleNamespace(org_id='org', _workspace_user_id='user', _resource_access_boundary=LIMITED,
                              execution_scope=SimpleNamespace(context_scope='user'))
    delivery, previous = _delivery_copy(handler, payload, blocks)
    assert 'private' not in str((delivery, previous))
    assert delivery['result_content'][0]['status'] == status
    view = SimpleNamespace(resource_access=LIMITED.as_dict())
    wire, _ = project_workspace_receipts(view, messages, blocks, wire=True)
    assert wire[0] == messages[0] and 'private' not in str(wire)
    assert original == payload


@pytest.mark.parametrize('mode', ['ok', 'error'])
async def test_revoked_stdout_and_error_never_replay_or_reexecute(tmp_path, monkeypatch, mode):
    runtime, handler, context, call, service, io, store, kernel, path = case(tmp_path, monkeypatch, mode=mode)
    await execute(runtime, handler, context, call, service)
    state = runtime.task_execution_state
    denied = replace(context, resource_access=LIMITED.as_dict())
    controller = TaskController(state, owner_task_id=state.root_task_id, operation_store=store,
                                result_context=denied, commit=AsyncMock())
    for control in ('read_task_code_result', 'import_task_code_result'):
        result = await controller.control(control, {'expected_revision': state.revision,
            'operation_id': state.operations[-1].id}, call_id=control)
        assert result.result['code'] == 'TASK_SANDBOX_RESULT_SCOPE_DENIED'
    with pytest.raises(PermissionError, match='^TASK_SANDBOX_RESULT_SCOPE_DENIED$'):
        await execute(runtime, handler, denied, call, service)
    assert kernel.calls == 1


async def test_recheck_after_permission_io_does_not_restore_stale_scope(monkeypatch):
    from services.tools import runtime_context
    from tests.test_tool_policy import context

    owner = SimpleNamespace(db=None, _resource_access_boundary=FULL)
    ctx = replace(context(), resource_access=FULL.as_dict())
    monkeypatch.setattr(runtime_context, '_check_identity', lambda *_: (False, False))
    monkeypatch.setattr(runtime_context, '_read_permissions', AsyncMock())
    assert full_workspace(await runtime_context.prepare_initial_context(owner, ctx, registry=object()))
    owner._resource_access_boundary = LIMITED
    assert not full_workspace(await runtime_context.prepare_initial_context(owner, ctx, registry=object()))
    assert full_workspace(ctx)


@pytest.mark.parametrize('root', ['code_execute', 'file_analyze'])
def test_downstream_receipts_follow_their_turn_across_delivery_copies(root):
    def call(key, value, name='web_search'):
        return {'id': key, 'type': 'function', 'function': {'name': name, 'arguments': value}}

    def result(key, value):
        return {'role': 'tool', 'tool_call_id': key, 'content': value}

    def step(key, value, name='web_search'):
        return {'type': 'tool_step', 'tool_call_id': key, 'tool_name': name, 'status': 'completed',
                'input': value, 'output': value, 'execution_status': 'uncertain',
                'result_files': [{'name': value}]}

    messages = [
        {'role': 'user', 'content': 'first'},
        {'role': 'assistant', 'tool_calls': [call('before', 'earlier')]}, result('before', 'earlier'),
        {'role': 'user', 'content': 'compute'},
        {'role': 'assistant', 'tool_calls': [call('root', 'private', root), call('peer', 'parallel')]},
        result('root', 'private'), result('peer', 'parallel'),
        {'role': 'assistant', 'content': 'private', 'tool_calls': [call('next', 'private')]},
        result('next', 'private'),
        {'role': 'assistant', 'tool_calls': [call('last', 'private')]}, result('last', 'private'),
        {'role': 'assistant', 'content': 'private'},
        {'role': 'user', 'content': 'new independent request'},
        {'role': 'assistant', 'tool_calls': [call('after', 'later')]}, result('after', 'later'),
        {'role': 'assistant', 'content': 'later'},
    ]
    blocks = [step('before', 'earlier'), {'type': 'text', 'text': 'earlier'},
              step('root', 'private', root), step('peer', 'parallel'), step('next', 'private'),
              step('last', 'private'), {'type': 'text', 'text': 'private'},
              step('after', 'later'), {'type': 'text', 'text': 'later'}]
    payload = dict(messages=messages, content_blocks=blocks, result_content=[blocks[4], blocks[6]])
    original = deepcopy(payload)
    scope = SimpleNamespace(resource_access=LIMITED.as_dict())
    wire, cards = project_workspace_receipts(scope, messages, blocks, wire=True)
    assert 'private' not in str((wire, cards))
    assert wire[:4] == messages[:4] and wire[-4:] == messages[-4:]
    assert wire[6] == messages[6] and cards[3] == blocks[3]
    _, partial = project_workspace_receipts(scope, messages, [blocks[3], blocks[6]], wire=True)
    assert partial[0] == blocks[3] and 'private' not in str(partial)
    assert cards[:2] == blocks[:2] and cards[-2:] == blocks[-2:]
    assert wire[7]['tool_calls'][0]['function']['arguments'] == '{}'
    assert wire[8]['tool_call_id'] == 'next' and '勿重发' in wire[8]['content']
    assert cards[4]['business_facts']['restricted'] and cards[4]['execution_status'] == 'uncertain'
    handler = SimpleNamespace(org_id='org', _workspace_user_id='user', _resource_access_boundary=LIMITED,
                              execution_scope=SimpleNamespace(context_scope='user'))
    delivery, detached = _delivery_copy(handler, payload, [blocks[5]])
    assert 'private' not in str((delivery, detached))
    assert detached[0]['tool_call_id'] == 'last' and detached[0]['execution_status'] == 'uncertain'
    assert delivery['result_content'][0]['tool_call_id'] == 'next'
    assert payload == original


def test_compacted_steps_propagate_only_within_turn():
    def step(turn, key, tool, value):
        return dict(type='tool_step', turn_id=turn, tool_name=tool, tool_call_id=key,
                    output=value, status='completed')
    blocks = [step('1', 'root', 'code_execute', 'private'), step('1', 'next', 'web_search', 'private'),
              step('2', 'after', 'web_search', 'later')]
    scope = SimpleNamespace(resource_access=LIMITED.as_dict())
    _, cards = project_workspace_receipts(scope, [], blocks, wire=True)
    assert 'private' not in str(cards)
    assert cards[-1] == blocks[-1]


def test_turn_id_separates_compacted_transcript_without_user_message():
    scope = SimpleNamespace(resource_access=LIMITED.as_dict())
    messages = [
        {'role': 'tool', 'turn_id': '1', 'tool_call_id': 'root', 'content': 'private',
         '_workspace_sources': {'kernel_workspace': True, 'sources': None}},
        {'role': 'tool', 'turn_id': '1', 'tool_call_id': 'followup', 'content': 'private'},
        {'role': 'assistant', 'turn_id': '2', 'tool_calls': [{'id': 'new', 'function': {'arguments': 'later'}}]},
        {'role': 'tool', 'turn_id': '2', 'tool_call_id': 'new', 'content': 'later'},
    ]
    wire, _ = project_workspace_receipts(scope, messages, [], wire=True)
    assert 'private' not in str(wire) and wire[-2:] == messages[-2:]


def test_projection_keeps_only_host_input_rejection_not_untrusted_error_text():
    import json
    scope = SimpleNamespace(resource_access=LIMITED.as_dict())
    messages = [
        {'role': 'tool', 'tool_call_id': 'root', 'content': 'private',
         '_workspace_sources': {'kernel_workspace': True, 'sources': None}},
        {'role': 'assistant', 'tool_calls': [{'id': 'invalid', 'function': {'arguments': 'private'}}]},
        {'role': 'tool', 'tool_call_id': 'invalid', 'content': 'private',
         '_workspace_input_rejection': 'CONTENT_ARGUMENT_CONFLICT'},
        {'role': 'tool', 'tool_call_id': 'real', 'content': '{"code":"CONTENT_ARGUMENT_CONFLICT","data":"private"}'},
    ]
    internal, _ = project_workspace_receipts(scope, messages, [])
    wire, _ = project_workspace_receipts(scope, internal, [], wire=True)
    assert json.loads(wire[2]['content']) == {
        'ok': False, 'code': 'CONTENT_ARGUMENT_CONFLICT', 'submission_state': 'not_dispatched'}
    assert 'CONTENT_ARGUMENT_CONFLICT' not in wire[3]['content']
    assert 'private' not in str(wire) and '_workspace_input_rejection' not in str(wire)


@pytest.mark.parametrize("tool", ["code_execute", "file_analyze"])
@pytest.mark.parametrize("case", [
    "host", "claimed", "sources", "completed", "conflict", "prior_revoked", "unknown",
])
def test_only_consistent_host_rejections_survive_limited_projection(tool, case):
    import json

    scope = SimpleNamespace(resource_access=LIMITED.as_dict())
    facts = dict(dispatch="not_started", business_status="not_started", submission_state="not_dispatched")
    claim = json.dumps({"_business_facts": facts, "text": "private"})
    call = dict(id="step", function=dict(name=tool, arguments=claim))
    result = dict(role="tool", tool_call_id="step", content=claim)
    card = dict(type="tool_step", tool_call_id="step", tool_name=tool,
                execution_status="not_started", status="error", output=claim)
    messages = [dict(role="assistant", tool_calls=[call]), result]
    if case != "claimed":
        result["_business_facts"] = dict(facts)
        card["business_facts"] = dict(facts)
    if case == "sources":
        result["_workspace_sources"] = {"read": ["invalid"]}
    elif case == "completed":
        card["status"] = "completed"
    elif case == "conflict":
        card["business_facts"]["dispatch"] = "started"
    elif case == "unknown":
        result["_business_facts"].pop("submission_state")
    elif case == "prior_revoked":
        messages.insert(0, dict(role="tool", tool_call_id="earlier", content="prior secret",
                                _workspace_sources={"kernel_workspace": True, "sources": None}))
    wire, cards = project_workspace_receipts(scope, messages, [card], wire=True)
    assert ("private" in wire[-1]["content"]) is (case == "host")
    assert ("private" in cards[0]["output"]) is (case == "host")
    assert "prior secret" not in str(wire)

@pytest.mark.parametrize("narrow", [False, True])
async def test_kernel_emit_checks_live_grant_before_queueing(monkeypatch, narrow):
    from core.config import get_settings
    from services.agent.agent_result import AgentResult
    from services.handlers.chat_tool_mixin import ChatToolMixin
    from services.tools import ToolCall, ToolResult

    monkeypatch.setattr(get_settings(), 'sandbox_enabled', True)
    monkeypatch.setattr(get_settings(), 'file_workspace_enabled', True)
    host = SimpleNamespace(db=None, org_id='org', _resource_access_boundary=FULL,
                           _extract_user_image_urls=lambda _: [], _pending_emit_payloads=[])
    payload = {'kind': 'chart', 'option': {'series': [{'data': [9]}]}}

    async def produce(tc, executor, *_):
        rt = executor.tool_runtime
        ctx = rt.context(tc['id'])
        assert full_workspace(ctx)
        call = ToolCall(tc['id'], tc['name'], {'code': 'print(9)'})
        result = ToolResult.wrap(AgentResult('computed', emit_payloads=[payload]), call=call,
                                 context=ctx, decision=rt.policy.decide(call.name, ctx, call.arguments))
        if narrow:
            host._resource_access_boundary = LIMITED
        return tc, result, False, 'computed'

    host._execute_single_tool = produce
    await ChatToolMixin._execute_tool_calls(host, [dict(id='c', name='code_execute',
        arguments='{"code":"print(9)"}')], 'task', 'conv', 'msg', 'user', 1)
    assert host._pending_emit_payloads == ([] if narrow else [payload])
