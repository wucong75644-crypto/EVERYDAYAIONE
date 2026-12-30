"""ChatGenerationExecutor 单元测试。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from schemas.message import ImagePart, TextPart
from services.conversation_execution import GenerationClaim
from services.handlers.chat.execution_engine import ChatExecutionResult
from services.handlers.chat.executor import ChatGenerationExecutor


class _Query:
    def __init__(self, row):
        self._row = row

    def select(self, _fields):
        return self

    def eq(self, _field, _value):
        return self

    def maybe_single(self):
        return self

    async def execute(self):
        return SimpleNamespace(data=self._row)


class _DB:
    def __init__(self, row, conversation=None):
        self.rows = {
            "messages": row,
            "conversations": conversation or {
                "id": "conv-1",
                "org_id": "org-1",
                "user_id": "user-1",
                "source": "wecom",
                "scope_type": "user",
                "scope_id": "user-1",
            },
        }

    def table(self, name):
        return _Query(self.rows[name])


class _ReplayCheckpointStore:
    def __init__(self):
        self.calls = []
        self.read_calls = []
        self.read_result = {"outcome": "not_found"}

    async def write(self, **kwargs):
        self.calls.append(kwargs)
        return {"outcome": "written"}

    async def read_latest(self, **kwargs):
        self.read_calls.append(kwargs)
        return self.read_result


@pytest.mark.asyncio
async def test_executor_before_tool_checkpoint_reaches_existing_store():
    from services.conversation_commands import SafePoint
    from services.replay_checkpoint_store import ReplayCheckpointBoundary
    store = _ReplayCheckpointStore()
    store.write = AsyncMock(return_value={"outcome": "saved"})
    executor = ChatGenerationExecutor(_DB({}), lambda _: SimpleNamespace(org_id=None), replay_checkpoint_store=store)
    payload = {"content_blocks": [{"image_argument_validation": {"repair": {"dispatch_reserved": True}}}]}
    result = await executor._build_replay_checkpoint_callback(_claim())(SafePoint.BEFORE_TOOL, payload)
    assert result["outcome"] == "saved"
    assert store.write.await_args.kwargs["boundary"] == ReplayCheckpointBoundary.BEFORE_TOOL
    assert store.write.await_args.kwargs["payload"] == payload


def _claim() -> GenerationClaim:
    return GenerationClaim(
        task_id="task-1",
        execution_token="token-1",
        conversation_id="conv-1",
        turn_id="turn-1",
        input_message_id="input-1",
        base_context_revision=4,
        context_through_message_id="closed-1",
        execution_attempt=1,
        execution_mode="serial",
    )


def _task() -> dict:
    return {
        "id": "task-1",
        "conversation_id": "conv-1",
        "assistant_message_id": "output-1",
        "user_id": "user-1",
        "org_id": "org-1",
        "model_id": "auto",
        "request_params": {"permission_mode": "auto"},
    }


@pytest.mark.asyncio
async def test_executor_uses_actor_scoped_store_for_both_bootstrap_read_and_save(monkeypatch):
    from services.replay_checkpoint_store import DatabaseReplayCheckpointStore
    from services.conversation_commands import SafePoint

    raw = DatabaseReplayCheckpointStore(object())
    bound = _ReplayCheckpointStore()
    bound.write = AsyncMock(side_effect=lambda **kwargs: bound.calls.append(kwargs) or {'outcome':'saved'})
    scopes = []

    def bind(self, **scope):
        assert self is raw
        scopes.append(scope)
        return bound

    async def chat(**kwargs):
        await kwargs['runtime'].safe_point(SafePoint.BEFORE_TOOL, replay_payload={'messages': []})
        return ChatExecutionResult(parts=[TextPart(text='完成')], content_blocks=[], usage={},
                                   credits_cost=0, tool_digest=None)

    monkeypatch.setattr(DatabaseReplayCheckpointStore, 'for_scope', bind)
    monkeypatch.setattr('services.handlers.chat.executor.execute_chat', chat)
    executor = ChatGenerationExecutor(
        _DB({'id':'input-1','conversation_id':'conv-1','turn_id':'turn-1','role':'user',
             'content':[{'type':'text','text':'写方案'}]}),
        lambda _: SimpleNamespace(org_id=None), handler_db_factory=object, replay_checkpoint_store=raw)
    await executor.execute(_task(), _claim(), asyncio.Event())
    assert scopes == [{'actor_user_id':'user-1', 'org_id':'org-1'}]
    assert bound.read_calls and len(bound.calls) == 2
    assert bound.calls[0]['boundary'].value == 'before_tool'
    assert bound.calls[-1]['payload']['checkpoint_kind'] == 'commit_ready'
    assert all(call['execution_token'] == 'token-1' for call in bound.calls)
    assert executor._replay_checkpoint_store is raw


@pytest.mark.asyncio
async def test_executor_loads_multimodal_content_from_input_message(monkeypatch):
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": json.dumps([
            {"type": "text", "text": "分析图片"},
            {"type": "image", "url": "https://cdn.example.com/a.png"},
        ]),
    }
    captured = {}

    async def fake_execute_chat(**kwargs):
        captured["request"] = kwargs["request"]
        return ChatExecutionResult(
            parts=[
                TextPart(text="完成"),
                ImagePart(url="https://cdn.example.com/result.png"),
            ],
            content_blocks=[{"type": "text", "text": "完成"}],
            usage={"prompt_tokens": 3, "completion_tokens": 2},
            credits_cost=2,
            tool_digest=None,
        )

    monkeypatch.setattr(
        "services.handlers.chat.executor.execute_chat",
        fake_execute_chat,
    )
    handler_db = object()
    received_db = {}

    def build_handler(db):
        received_db["value"] = db
        received_db["handler"] = SimpleNamespace(org_id=None)
        return received_db["handler"]

    executor = ChatGenerationExecutor(
        _DB(row),
        build_handler,
        handler_db_factory=lambda: handler_db,
    )

    outcome = await executor.execute(_task(), _claim(), asyncio.Event())

    assert isinstance(captured["request"].content[0], TextPart)
    assert isinstance(captured["request"].content[1], ImagePart)
    assert captured["request"].context_anchor.base_revision == 4
    assert received_db["value"] is handler_db
    assert received_db["handler"].org_id == "org-1"
    context = received_db["handler"].request_ctx
    assert (context.user_id, context.org_id, context.request_id) == ("user-1", "org-1", "task-1")
    assert received_db["handler"].execution_scope.context_scope == "user"
    assert received_db["handler"]._workspace_user_id == "user-1"
    assert received_db["handler"]._personal_context_allowed is True
    assert outcome.result_content == [
        {"type": "text", "text": "完成"},
        {"type": "image", "url": "https://cdn.example.com/result.png"},
    ]
    assert outcome.credits_cost == 2


@pytest.mark.asyncio
async def test_executor_rejects_input_message_scope_mismatch():
    row = {
        "id": "input-1",
        "conversation_id": "other",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "text", "text": "test"}],
    }
    executor = ChatGenerationExecutor(
        _DB(row),
        AsyncMock(),
        handler_db_factory=lambda: object(),
    )

    with pytest.raises(RuntimeError, match="ACTOR_INPUT_MESSAGE_SCOPE_MISMATCH"):
        await executor.execute(_task(), _claim(), asyncio.Event())


@pytest.mark.asyncio
async def test_executor_propagates_generation_error(monkeypatch):
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "text", "text": "test"}],
    }

    async def fail_execute_chat(**_kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(
        "services.handlers.chat.executor.execute_chat",
        fail_execute_chat,
    )
    executor = ChatGenerationExecutor(
        _DB(row),
        lambda _db: SimpleNamespace(org_id=None),
        handler_db_factory=lambda: object(),
    )

    with pytest.raises(RuntimeError, match="provider down"):
        await executor.execute(_task(), _claim(), asyncio.Event())


@pytest.mark.asyncio
async def test_executor_rejects_invalid_input_content():
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "unknown"}],
    }
    executor = ChatGenerationExecutor(
        _DB(row),
        lambda _db: SimpleNamespace(org_id=None),
        handler_db_factory=lambda: object(),
    )

    with pytest.raises(ValueError):
        await executor.execute(_task(), _claim(), asyncio.Event())


@pytest.mark.asyncio
async def test_executor_injects_task_scoped_sink(monkeypatch):
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "text", "text": "test"}],
    }
    sink = object()
    captured = {}

    async def fake_execute_chat(**kwargs):
        captured["sink"] = kwargs["sink"]
        return ChatExecutionResult(
            parts=[TextPart(text="完成")],
            content_blocks=[],
            usage={},
            credits_cost=0,
            tool_digest=None,
        )

    monkeypatch.setattr(
        "services.handlers.chat.executor.execute_chat",
        fake_execute_chat,
    )
    executor = ChatGenerationExecutor(
        _DB(row),
        lambda _db: SimpleNamespace(org_id=None),
        handler_db_factory=lambda: object(),
        sink_factory=lambda task, claim, event: sink,
    )

    await executor.execute(_task(), _claim(), asyncio.Event())

    assert captured["sink"] is sink


@pytest.mark.asyncio
async def test_executor_writes_before_commit_replay_checkpoint(monkeypatch):
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "text", "text": "test"}],
    }
    store = _ReplayCheckpointStore()

    async def fake_execute_chat(**_kwargs):
        return ChatExecutionResult(
            parts=[TextPart(text="完成")],
            content_blocks=[{"type": "text", "text": "完成"}],
            usage={},
            credits_cost=0,
            tool_digest=None,
            replay_context={
                "messages": [{"role": "assistant", "content": "完成"}],
                "content_blocks": [{"type": "text", "text": "完成"}],
                "turn_index": 1,
                "tool_call_ids": [],
            },
        )

    monkeypatch.setattr(
        "services.handlers.chat.executor.execute_chat",
        fake_execute_chat,
    )
    executor = ChatGenerationExecutor(
        _DB(row),
        lambda _db: SimpleNamespace(org_id=None),
        handler_db_factory=lambda: object(),
        replay_checkpoint_store=store,
    )

    await executor.execute(_task(), _claim(), asyncio.Event())

    assert len(store.calls) == 1
    assert store.calls[0]["boundary"].value == "before_commit"
    assert store.calls[0]["execution_token"] == "token-1"
    assert store.calls[0]["payload"]["turn_index"] == 1


@pytest.mark.asyncio
async def test_executor_consumes_latest_replay_context(monkeypatch):
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "text", "text": "test"}],
    }
    store = _ReplayCheckpointStore()
    store.read_result = {
        "outcome": "found",
        "boundary": "after_tool",
        "payload": {
            "messages": [{"role": "user", "content": "冻结上下文"}],
            "content_blocks": [{"type": "tool_step", "tool_name": "search"}],
            "turn_index": 1,
            "tool_call_ids": ["actor-call:turn-1:0:abc"],
        },
    }
    captured = {}

    async def fake_execute_chat(**kwargs):
        context = kwargs["handler"].request_ctx
        assert (context.user_id, context.org_id, context.request_id) == ("user-1", "org-1", "task-1")
        captured["request"] = kwargs["request"]
        return ChatExecutionResult(
            parts=[TextPart(text="继续完成")],
            content_blocks=[{"type": "text", "text": "继续完成"}],
            usage={},
            credits_cost=0,
            tool_digest=None,
        )

    monkeypatch.setattr(
        "services.handlers.chat.executor.execute_chat",
        fake_execute_chat,
    )
    executor = ChatGenerationExecutor(
        _DB(row),
        lambda _db: SimpleNamespace(org_id=None),
        handler_db_factory=lambda: object(),
        replay_checkpoint_store=store,
    )

    await executor.execute(_task(), _claim(), asyncio.Event())

    assert store.read_calls[0]["task_id"] == "task-1"
    assert captured["request"].replay_context["messages"][0]["content"] == "冻结上下文"


@pytest.mark.asyncio
async def test_executor_reuses_commit_ready_checkpoint_without_model_call(monkeypatch):
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "text", "text": "test"}],
    }
    store = _ReplayCheckpointStore()
    store.read_result = {
        "outcome": "found",
        "boundary": "before_commit",
        "payload": {
            "checkpoint_kind": "commit_ready",
            "result_content": [{"type": "text", "text": "已完成"}],
            "usage": {"completion_tokens": 3},
            "credits_cost": 2,
            "tool_digest": None,
        },
    }
    execute_chat = AsyncMock()
    monkeypatch.setattr(
        "services.handlers.chat.executor.execute_chat",
        execute_chat,
    )
    executor = ChatGenerationExecutor(
        _DB(row),
        lambda _db: SimpleNamespace(org_id=None),
        handler_db_factory=lambda: object(),
        replay_checkpoint_store=store,
    )

    outcome = await executor.execute(_task(), _claim(), asyncio.Event())

    assert outcome.result_content == [{"type": "text", "text": "已完成"}]
    assert outcome.credits_cost == 2
    execute_chat.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('new_orchestration', [False, True])
async def test_executor_builds_channel_scope_from_conversation(monkeypatch, new_orchestration):
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), 'agent_task_execution_enabled', new_orchestration)
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "text", "text": "分析群文件"}],
    }
    conversation = {
        "id": "conv-1",
        "org_id": "org-1",
        "user_id": None,
        "source": "wecom",
        "scope_type": "channel",
        "scope_id": "group-1",
    }
    task = _task()
    task["delivery_context"] = {
        "channel": "wecom",
        "chattype": "group",
        "corp_id": "corp-1",
        "chatid": "group-1",
    }
    captured = {}

    async def fake_execute_chat(**kwargs):
        captured["request"] = kwargs["request"]
        captured["runtime"] = kwargs["runtime"]
        return ChatExecutionResult(
            parts=[TextPart(text="完成")],
            content_blocks=[],
            usage={},
            credits_cost=0,
            tool_digest=None,
        )

    monkeypatch.setattr(
        "services.handlers.chat.executor.execute_chat",
        fake_execute_chat,
    )
    handler = SimpleNamespace(org_id=None)
    executor = ChatGenerationExecutor(
        _DB(row, conversation),
        lambda _db: handler,
        handler_db_factory=lambda: object(),
        replay_checkpoint_store=_ReplayCheckpointStore(),
    )

    await executor.execute(task, _claim(), asyncio.Event())

    scope = captured["request"].execution_scope
    assert scope.context_scope == "channel"
    assert scope.actor_user_id == "user-1"
    assert scope.personal_context_allowed is False
    assert scope.workspace_owner_id.startswith("channels/wecom/")
    assert handler._workspace_user_id == scope.workspace_owner_id

    assert captured["runtime"].task_bootstrap is None
    assert captured["runtime"].task_execution_state is None


@pytest.mark.asyncio
async def test_executor_rejects_channel_delivery_scope_mismatch():
    row = {
        "id": "input-1",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "role": "user",
        "content": [{"type": "text", "text": "test"}],
    }
    conversation = {
        "id": "conv-1",
        "org_id": "org-1",
        "user_id": None,
        "source": "wecom",
        "scope_type": "channel",
        "scope_id": "group-1",
    }
    task = _task()
    task["delivery_context"] = {
        "channel": "wecom",
        "chattype": "group",
        "corp_id": "corp-1",
        "chatid": "other-group",
    }
    executor = ChatGenerationExecutor(
        _DB(row, conversation),
        lambda _db: SimpleNamespace(org_id=None),
        handler_db_factory=lambda: object(),
    )

    with pytest.raises(RuntimeError, match="ACTOR_EXECUTION_SCOPE_MISMATCH"):
        await executor.execute(task, _claim(), asyncio.Event())


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["generated", "failed", "paused", "cancelled"])
async def test_executor_finishes_stream_diagnostics_without_changing_outcome(monkeypatch, outcome):
    from unittest.mock import Mock
    from services.conversation_state import ConversationPauseRequested

    row = {"id": "input-1", "conversation_id": "conv-1", "turn_id": "turn-1",
           "role": "user", "content": [{"type": "text", "text": "private input"}]}
    failure = {"failed": RuntimeError("provider down"),
               "paused": ConversationPauseRequested(),
               "cancelled": asyncio.CancelledError()}.get(outcome)
    sink = SimpleNamespace(finish_diagnostics=Mock())

    async def execute(**_kwargs):
        if failure is not None:
            raise failure
        return ChatExecutionResult(parts=[TextPart(text="done")], content_blocks=[],
                                   usage={}, credits_cost=0, tool_digest=None)

    monkeypatch.setattr("services.handlers.chat.executor.execute_chat", execute)
    executor = ChatGenerationExecutor(
        _DB(row), lambda _: SimpleNamespace(org_id=None), handler_db_factory=lambda: object(),
        sink_factory=lambda *_: sink,
    )
    if failure is None:
        assert (await executor.execute(_task(), _claim(), asyncio.Event())).result_content == [{"type": "text", "text": "done"}]
    else:
        with pytest.raises(type(failure)) as caught:
            await executor.execute(_task(), _claim(), asyncio.Event())
        assert caught.value is failure
    sink.finish_diagnostics.assert_called_once_with(outcome)


@pytest.mark.asyncio
async def test_executor_diagnostics_error_preserves_original_generation_error(monkeypatch):
    from unittest.mock import Mock

    row = {"id": "input-1", "conversation_id": "conv-1", "turn_id": "turn-1",
           "role": "user", "content": [{"type": "text", "text": "input"}]}
    failure = RuntimeError("original provider error")
    sink = SimpleNamespace(finish_diagnostics=Mock(side_effect=RuntimeError("diagnostic failure")))

    async def execute(**_kwargs):
        raise failure

    monkeypatch.setattr("services.handlers.chat.executor.execute_chat", execute)
    executor = ChatGenerationExecutor(
        _DB(row), lambda _: SimpleNamespace(org_id=None), handler_db_factory=lambda: object(),
        sink_factory=lambda *_: sink,
    )
    with pytest.raises(RuntimeError) as caught:
        await executor.execute(_task(), _claim(), asyncio.Event())
    assert caught.value is failure
    sink.finish_diagnostics.assert_called_once_with("failed")


@pytest.mark.asyncio
async def test_executor_reconciles_lost_argument_repair_checkpoint_ack():
    from services.conversation_commands import SafePoint
    from services.handlers.chat.tool_argument_repairs import KEY
    store = _ReplayCheckpointStore()
    store.write = AsyncMock(side_effect=ConnectionError('local response lost'))
    payload = {'messages': [], KEY: {'version': 1, 'stopped': True}}
    store.read_result = {'outcome': 'found', 'payload': {**payload, 'safe_point': 'before_tool'}}
    executor = ChatGenerationExecutor(_DB({}), replay_checkpoint_store=store)

    callback = executor._build_replay_checkpoint_callback(_claim())
    assert await callback(SafePoint.BEFORE_TOOL, payload) == {'outcome': 'saved', 'reconciled': True}
    store.read_result = {'outcome': 'found', 'payload': {'messages': [], 'safe_point': 'before_tool'}}
    with pytest.raises(RuntimeError, match='TOOL_ARGUMENT_REPAIR_SAVE_UNCONFIRMED'):
        await callback(SafePoint.BEFORE_TOOL, payload)


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['before_model','after_tool'])
@pytest.mark.parametrize('directed', [False, True])
@pytest.mark.parametrize('flip', [False, True])
async def test_channel_checkpoint_scope(monkeypatch, boundary, directed, flip):
    from core.config import get_settings
    from services.wecom.actor_enqueue import _delivery_context
    from services.conversation_commands import SafePoint

    settings = get_settings()
    monkeypatch.setattr(settings, 'agent_task_execution_enabled', True)
    monkeypatch.setattr(settings, 'agent_task_model_directed_enabled', directed)
    row = dict(id='input-1', conversation_id='conv-1', turn_id='turn-1', role='user',
               content=[dict(type='text', text='分析群文件')])
    conversation = dict(id='conv-1', org_id='org-1', user_id=None, source='wecom',
                        scope_type='channel', scope_id='group-1')
    sender = SimpleNamespace(channel='smart_robot', corp_id='corp-1', org_id='org-1',
                             chatid='group-1', chattype='group', wecom_userid='member')
    task = _task()
    task['delivery_context'] = _delivery_context(sender, task['id'], None)
    store = _ReplayCheckpointStore()
    entered = []

    async def enter(runtime, request, handler, **kwargs):
        scope = request.execution_scope
        assert scope.context_scope == 'channel' and not scope.personal_context_allowed
        assert scope.channel_scope_id == sender.chatid and scope.actor_user_id == task['user_id']
        assert handler._workspace_user_id == scope.workspace_owner_id
        assert scope.workspace_owner_id.startswith('channels/wecom/')
        assert runtime.task_bootstrap is None and runtime.task_execution_state is None
        assert '_request_context_v1' not in runtime.checkpoint_base
        entered.append((scope.workspace_owner_id, request.replay_context is not None))
        await runtime.safe_point(SafePoint(boundary), replay_payload={
            'messages':[{'role':'user','content':'分析群文件'}], 'turn_index':1,
            'tool_call_ids':[], 'content_blocks':[]})
        return ChatExecutionResult(parts=[TextPart(text='完成')],content_blocks=[],
                                   usage={},credits_cost=0,tool_digest=None)

    monkeypatch.setattr('services.handlers.chat.executor.execute_chat', enter)
    async def run():
        executor = ChatGenerationExecutor(_DB(row,conversation), lambda _: SimpleNamespace(org_id=None),
            handler_db_factory=lambda: object(), replay_checkpoint_store=store)
        return await executor.execute(task, _claim(), asyncio.Event())

    await run()
    saved = next(x for x in store.calls if x['boundary'].value == boundary)
    assert '_request_context_v1' not in saved['payload']
    store.read_result = dict(outcome='found', boundary=boundary, payload=json.loads(json.dumps(saved['payload'])))
    if flip:
        monkeypatch.setattr(settings, 'agent_task_model_directed_enabled', not directed)
    await run()
    assert entered == [(entered[0][0], False), (entered[0][0], True)]
    for key in ('id','scope_id','org_id'):
        with monkeypatch.context() as patch:
            patch.setitem(conversation, key, 'wrong')
            with pytest.raises(RuntimeError, match='ACTOR_EXECUTION_SCOPE_MISMATCH'):
                await run()
    assert len(entered)==2
    ready = store.calls[-1]['payload']
    assert ready['checkpoint_kind']=='commit_ready'
    assert not ready['tool_call_ids'] and '_task_execution' not in ready
    store.read_result = dict(outcome='found', payload=json.loads(json.dumps(ready)))
    outcome = await run()
    assert outcome.result_content==ready['result_content'] and outcome.credits_cost==0
    assert len(entered)==2


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["allowed", "narrow", "expired", "changed", "other_owner"])
async def test_commit_ready_listing_rechecks_current_files(monkeypatch, tmp_path, state):
    from pathlib import Path
    from core.config import get_settings
    from services.file_executor import FileExecutor
    from services.file_resources import FileReferenceCodec, file_version
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule

    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    folder = Path(FileExecutor(str(tmp_path), "user-1", "org-1").workspace_root)
    codec = FileReferenceCodec(org_id="org-1", owner_id="user-1")
    rows = []
    for name in ("合同.xlsx", "公开.xlsx"):
        path = folder / name
        path.write_text(name)
        ref = codec.issue(name, file_version(path))
        rows.append(f'{name}\n    resource_ref: {ref}')
    if state == "changed":
        (folder / "合同.xlsx").write_text("已换版且长度改变")
    if state == "other_owner":
        rows[0] = "合同.xlsx\n    resource_ref: " + FileReferenceCodec(
            org_id="org-1", owner_id="user-2").issue("合同.xlsx", file_version(folder / "合同.xlsx"))
    rule = ResourceRule(("list",), paths=("公开.xlsx",)) if state == "narrow" else ResourceRule(("list",), directories=(".",))
    scope = ResourceAccessBoundary((rule,), "selection", True, expires_at=1 if state == "expired" else None)
    payload = dict(checkpoint_kind="commit_ready", usage={}, credits_cost=2, result_content=[
        dict(type="tool_step", tool_name="file_search", tool_call_id="search", status="completed", output="\n".join(rows)),
        dict(type="text", text="查询结束")])
    store = _ReplayCheckpointStore()
    store.read_result = dict(outcome="found", boundary="before_commit", payload=payload)
    db = _DB(dict(id="input-1", conversation_id="conv-1", turn_id="turn-1", role="user", content=[dict(type="text", text="查询")]))
    chat = AsyncMock()
    monkeypatch.setattr("services.handlers.chat.executor.execute_chat", chat)
    executor = ChatGenerationExecutor(db, lambda _: SimpleNamespace(_resource_access_boundary=scope),
                                      handler_db_factory=object, replay_checkpoint_store=store)
    for _ in range(2):
        result = await executor.execute(_task(), _claim(), asyncio.Event())
        output = result.result_content[0]["output"]
        assert ("合同.xlsx" in output) == (state == "allowed")
        assert ("公开.xlsx" in output) == (state != "expired")
        assert result.credits_cost == 2 and result.result_content[1]["text"] == "查询结束"
    assert rows[0] in payload["result_content"][0]["output"]
    chat.assert_not_awaited()


@pytest.mark.parametrize("reverse", [False, True])
def test_view_receipt_waits_for_sibling_across_replay(reverse):
    from services.handlers.chat.execution_engine import _flush_visual_receipt
    from services.task_execution.pending_batch import pending_calls

    calls = [dict(id=i, function=dict(name=n, arguments="{}")) for i,n in
             (("see","read_conversation_text"), ("query","file_search"))]
    messages = [dict(role="assistant",tool_calls=calls[::-1] if reverse else calls),
                dict(role="tool",tool_call_id="see",content="ok")]
    state = dict(_pending_visual_receipt=dict(ids=["query"], urls=["https://invalid/photo.png"],
                 references=[dict(message_id="m",content_index=1)]))
    _flush_visual_receipt(SimpleNamespace(checkpoint_base=state), messages)
    assert len(messages) == 2 and pending_calls(messages)[0][0]["id"] == "query"
    runtime = SimpleNamespace(checkpoint_base=json.loads(json.dumps(state)))
    messages.append(dict(role="tool",tool_call_id="query",content="done"))
    for _ in range(2):
        _flush_visual_receipt(runtime, messages)
    assert not pending_calls(messages)[0]
    assert [m["role"] for m in messages] == ["assistant","tool","tool","user"]
    assert messages[-1]["content"][1]["image_url"]["url"] == "https://invalid/photo.png"


@pytest.mark.parametrize("order", ["012", "021", "102", "120", "201", "210"])
@pytest.mark.parametrize("case", ["allowed", "partial", "expired", "missing", "conflict",
                                  "owner", "changed", "lost_scope", "unavailable"])
def test_workspace_copies_share_one_decision(tmp_path, monkeypatch, order, case):
    from copy import deepcopy
    from pathlib import Path
    from core.config import get_settings
    from services import file_resources
    from services.file_executor import FileExecutor
    from services.handlers.chat.executor import _delivery_copy
    from services.tools.resource_access import (
        WorkspaceReceipts, ResourceAccessBoundary, ResourceRule, receipt_copy,
    )

    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    root = Path(FileExecutor(str(tmp_path), "user", None).workspace_root)
    folder, file = root / "hidden", root / "ok.txt"
    folder.mkdir()
    file.write_text("ok")
    codec = file_resources.FileReferenceCodec(org_id=None, owner_id="user")
    sources = {"browse": [codec.issue(folder.name, file_resources.directory_version(folder))],
               "list": [codec.issue(file.name, file_resources.file_version(file))]}
    raw = "hidden ok.txt"
    private = {} if case == "missing" else {"_workspace_sources": sources, "_workspace_requires_boundary": True}
    message = dict(role="tool", tool_call_id="call", content=raw, **private)
    step = dict(type="tool_step", tool_name="file_search", tool_call_id="call", output=raw, status="completed")
    block = dict(step, **private)
    if case == "conflict":
        block["_workspace_sources"] = {"list": sources["list"]}
    if case == "changed":
        (folder / "new").touch()
    unchanged = dict(type="text", text="独立结果")
    payload = dict(messages=[message], content_blocks=[block], result_content=[step, unchanged])
    original = deepcopy(payload)
    scope = ResourceRule(("list",), paths=("ok.txt",)) if case == "partial" else ResourceRule(
        ("list",), directories=(".",))
    boundary = ResourceAccessBoundary((scope,), "selection", True, expires_at=1 if case == "expired" else None)
    if case == "lost_scope":
        boundary = None
    if case == "unavailable":
        boundary = object()
    handler = SimpleNamespace(_workspace_user_id="other" if case == "owner" else "user",
                              org_id=None, execution_scope=SimpleNamespace(context_scope="user"),
                              _resource_access_boundary=boundary)
    calls = []
    check = file_resources.workspace_view

    def traced(*args, **kwargs):
        calls.append(1)
        return check(*args, **kwargs)

    monkeypatch.setattr(file_resources, "workspace_view", traced)
    for cycle in (1, 2):
        result, _ = _delivery_copy(handler, payload, [block])
        assert calls == [1] * cycle
        assert payload == original and result["result_content"][1] == unchanged
        assert "_workspace" not in str(result["result_content"])
        for value in (result["messages"][0]["content"], result["content_blocks"][0]["output"],
                      result["result_content"][0]["output"]):
            assert ("hidden" in value) == (case == "allowed")
            assert ("ok.txt" in value) == (case in {"allowed", "partial", "changed"})
    copies = list(payload.values())
    context = SimpleNamespace(workspace_owner_id=handler._workspace_user_id, org_id=None, context_scope="user",
                              resource_access=boundary.as_dict() if isinstance(boundary, ResourceAccessBoundary) else {})
    ordered = [copies[int(i)] for i in order]
    views = WorkspaceReceipts([], *ordered).evaluate(context)
    for i in order:
        assert receipt_copy(copies[int(i)], views, public=i == "2") == result[list(payload)[int(i)]]
    assert payload == original
