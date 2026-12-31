"""Resource failure attribution, with real Runtime/search and mock analysis IO."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_file_target_execution import fixture
from tests.test_tool_production_integration import tc, loop_for
from tests.test_resource_scope_continuity import empty, grant, reference


def check_feedback(messages):
    errors = [m["content"] for m in messages if m["role"] == "tool" and "RESOURCE_NOT_FOUND" in str(m)]
    assert len(errors) == 2
    for error, name in zip(errors, ("a.csv", "b.csv")):
        assert "search_again" in error and name in error and "workspace" in error


INTERLEAVED = ("a.csv", "y.csv", "b.csv", "z.csv")
UNSUPPORTED = ("one/x.pdf", "two/x.pdf", "z.csv")
MISSING = ("a.csv", "b.csv", "c.csv", "d.csv")


def model_call(path, i, tool):
    if path == "search":
        return tc("file_search", {"scope": "workspace"}, str(i))
    if path == "current":
        return tc("file_analyze", {"path": "z.csv", "scope": "current"}, str(i))
    return tc(tool, {"path": path, "scope": "workspace"}, str(i))


BOTH_TOOLS = [(tool, sequence) for tool in ("file_analyze", "file_search")
              for sequence in (INTERLEAVED, ("a.csv", "b.csv", "z.csv"))]


@pytest.mark.parametrize("tool,sequence", BOTH_TOOLS + [
    ("file_analyze", MISSING), ("file_analyze", ("a.csv", "search", "z.csv")),
    ("file_analyze", ("current", "z.csv")), ("file_analyze", UNSUPPORTED),
])
async def test_scheduled(fixture, monkeypatch, tool, sequence):
    from services.agent.execution_budget import ExecutionBudget
    e, _, create = fixture
    empty(e)
    create("y.csv")
    create("z.csv")
    create("one/x.pdf")
    create("two/x.pdf")
    e.execution_mode, e.task_id = "scheduled", "task1"
    e.allowed_tool_names = {"file_search", "file_analyze"}
    e.tool_policy_snapshot = {"version": 1, "allowed_tools": list(e.allowed_tool_names)}
    e.resource_access_boundary = grant(directories=(".",))
    loop, ctx = loop_for(e)
    loop.config = replace(loop.config, max_turns=8)
    monkeypatch.setattr("services.agent.stop_policy.synthesize_wrap_up", AsyncMock(return_value="stop"))
    loop._stream_one_turn = AsyncMock(side_effect=[
        ({0: model_call(name, i, tool)}, "", 1, 1, 1) for i, name in enumerate(sequence)
    ] + [({}, "done", 1, 1, 1)])
    result = await loop.run([], e.tool_runtime.advertised(), [], ctx, ExecutionBudget(max_turns=8))
    if sequence == MISSING:
        assert result.stop_reason == "wrap_up_failure"
        assert loop._stream_one_turn.await_count == 3
        assert not e.tool_runtime.resource_stop_reason
        return
    assert result.text == "done", result.stop_reason
    if "b.csv" in sequence:
        check_feedback(ctx.messages)
    if tool == "file_analyze":
        assert e._handlers[tool].await_count == (2 if "y.csv" in sequence else 1)


@pytest.mark.parametrize("tool,sequence", BOTH_TOOLS + [("file_analyze", UNSUPPORTED)])
async def test_chat_actor_real_engine_uses_progress_across_model_rounds(fixture, monkeypatch, tool, sequence):
    from services.handlers.chat.execution_engine import _run_loop, ChatExecutionRequest
    from services.handlers.chat.stream_session import StreamTotals
    from services.agent.execution_budget import ExecutionBudget
    from tests.test_tool_production_integration import actor_harness, InvocationStore
    e, _, create = fixture
    analyze = e._handlers["file_analyze"]
    empty(e)
    e._handlers["file_analyze"] = AsyncMock(wraps=analyze)
    e.conversation_id, e.task_id = "c1", "task1"
    create("y.csv")
    create("z.csv")
    create("one/x.pdf")
    create("two/x.pdf")
    h = actor_harness(InvocationStore())
    h._resource_manifest = e.resource_manifest
    h._tool_executor = e
    h._tool_executor_scope = ("task1", "c1", "u1", "o1")
    prepared = SimpleNamespace(
        execution_context=e.tool_runtime.context(), budget=ExecutionBudget(max_turns=8),
        core_tools=e.tool_runtime.advertised(), messages=[],
        tool_context=SimpleNamespace(discovered_tools=set(), build_context_prompt=lambda: "",
                                     update_from_batch=lambda *_: None),
        permission=SimpleNamespace(mode=SimpleNamespace(value="auto"), need_exit_attachment=False,
                                   get_reminder=lambda _: ""),
    )
    turns = 0
    async def model(*_, **__):
        nonlocal turns
        turns += 1
        if turns > len(sequence):
            return "完成", "", [], set()
        call = model_call(sequence[turns - 1], turns, tool)
        return "", "", [call], set()
    monkeypatch.setattr("services.handlers.chat.execution_engine._read_turn", model)
    monkeypatch.setattr("services.handlers.chat.execution_engine.compact_tool_context", AsyncMock())
    sink = SimpleNamespace(on_tool_calls=AsyncMock(), on_tool_result=AsyncMock(), on_block=AsyncMock(),
                           on_block_update=AsyncMock(), on_text=AsyncMock())
    h._execution_sink = sink
    blocks = []
    await _run_loop(handler=h, request=ChatExecutionRequest(content=[], user_id="u1", conversation_id="c1",
        task_id="task1", message_id="m1", model_id="mock", context_anchor=None), prepared=prepared,
        cancellation_event=asyncio.Event(), sink=sink, totals=StreamTotals(), blocks=blocks, runtime=None)
    assert turns == len(sequence) + 1
    if "b.csv" in sequence:
        check_feedback(prepared.messages)
    if tool == "file_analyze":
        assert e._handlers[tool].await_count == (2 if "y.csv" in sequence else 1)


async def read(e, path):
    return await e.tool_runtime.execute("file_analyze", {"scope": "workspace", "path": path})


@pytest.mark.parametrize("intervening", ["folder", "empty", "other", "restored"])
async def test_only_live_same_target_success_clears_missing(fixture, intervening):
    e, _, create = fixture
    empty(e)
    create("folder/y.csv")
    assert (await read(e, "a.csv")).error.kind == "RESOURCE_NOT_FOUND"
    if intervening in ("folder", "empty"):
        query = {"path": "folder/"} if intervening == "folder" else {"keyword": "nothing"}
        result = await e.tool_runtime.execute("file_search", {"scope": "workspace", **query})
    elif intervening == "restored":
        path = create("a.csv")
        result = await read(e, "a.csv")
        path.unlink()
    else:
        result = await read(e, "folder/y.csv")
    assert not result.is_failure
    assert (await read(e, "./a.csv")).error.kind == "RESOURCE_NOT_FOUND"
    assert bool(e.tool_runtime.resource_stop_reason) == (intervening != "restored")


async def test_distinct_targets_and_manifest(fixture):
    from services.handlers.resource_manifest import ResourceAsset
    e, files, _ = fixture
    empty(e)
    for path in ("one/a.csv", "two/a.csv", "b.csv"):
        result = await read(e, path)
        assert path in result.model_content("chat")
        assert str(files.workspace_root) not in result.model_content("chat")
    assert not e.tool_runtime.resource_stop_reason
    asset = ResourceAsset("a", "b.csv", "b.csv", "text/csv", 4, "")
    e.resource_manifest = replace(e.resource_manifest, assets=(asset,))
    await read(e, "b.csv")
    assert not e.tool_runtime.resource_stop_reason
    await read(e, "b.csv")
    assert e.tool_runtime.resource_stop_reason


async def test_old_reference_tracks_observed_version(fixture):
    e, _, create = fixture
    empty(e)
    path = create("a.csv")
    found = await e.execute("file_search", {"scope": "workspace", "keyword": "a.csv"})
    args = {"resource_ref": reference(found.summary)}
    for content in ("changed", "changed again"):
        path.write_text(content)
        result = await e.tool_runtime.execute("file_analyze", args)
        assert result.error.kind == "RESOURCE_CHANGED"
        assert not e.tool_runtime.resource_stop_reason
    await e.tool_runtime.execute("file_analyze", args)
    assert e.tool_runtime.resource_stop_reason
    e._handlers["file_analyze"].assert_not_awaited()


async def test_structured_recovery_over_text(fixture):
    from services.agent.stop_policy import classify_tool_result, ResultClass
    e, _, _ = fixture
    empty(e)
    result = await read(e, "a.csv")

    def classify(r):
        return classify_tool_result(r, "error")

    assert classify(result) == ResultClass.RETRYABLE
    assert classify(replace(result, error=replace(result.error, retry_context=None))) == ResultClass.FATAL
    assert classify(replace(result, exception=ValueError("other"))) == ResultClass.FATAL
    e.resource_access_boundary = grant(paths=("allowed.csv",))
    denied = await read(e, "secret.csv")
    assert "secret.csv" not in denied.model_content("chat")
    assert classify(replace(denied, error=replace(denied.error, message="try again"))) == ResultClass.FATAL
    assert e.tool_runtime.resource_stop_reason


async def test_history_cannot_supply_recovery_authority(fixture):
    from services.agent.stop_policy import classify_tool_result, ResultClass
    from services.tools import ToolCall
    from services.tools.result_payload import encode_result, extension_of, restore_result

    e, _, _ = fixture
    empty(e)
    result = await read(e, "a.csv")
    payload = encode_result(result)
    assert set(extension_of(payload)["error"]) == {
        "message", "kind", "retryable", "safe_to_retry", "retry_context",
    }
    assert result.exception._resource_failure_key not in str(payload)
    assert result.exception._resource_failure_key not in result.model_content("chat")
    restored = restore_result(payload, call=ToolCall("old", "file_analyze", {}),
                              context=e.tool_runtime.context(), decision=result.decision)
    assert classify_tool_result(restored, "error") == ResultClass.FATAL
    assert restored.model_content("tool_loop") == result.model_content("tool_loop")
    restored.error.retry_context["private"] = "internal-value"
    assert "internal-value" not in restored.model_content("chat")


@pytest.mark.parametrize("progress", ["empty", "unrelated", "same"])
async def test_scoped_name_query_progress(fixture, progress):
    e, _, create = fixture
    empty(e)

    async def search(name, scope="workspace"):
        return await e.tool_runtime.execute("file_search", {"scope": scope, "path": name})

    first = await search("report.csv")
    assert first.error.kind == "RESOURCE_NOT_FOUND" and first.exception.target is None
    assert (await search("report.csv", "current")).error.kind == "RESOURCE_NOT_FOUND"
    assert not e.tool_runtime.resource_stop_reason
    if progress == "empty":
        await e.tool_runtime.execute("file_search", {"scope": "workspace", "keyword": "nothing"})
    else:
        path = create("report.csv" if progress == "same" else "other.csv")
        assert not (await search(path.name)).is_failure
        path.unlink()
    assert (await search("re-port.csv")).error.kind == "RESOURCE_NOT_FOUND"
    assert bool(e.tool_runtime.resource_stop_reason) == (progress != "same")


async def test_success_without_failures_skips_resource_hashing(fixture, monkeypatch):
    from unittest.mock import Mock
    from services.handlers.resource_manifest import ResourceAsset

    e, _, create = fixture
    empty(e)
    names = [f"report{i}.csv" for i in range(40)]
    for name in names:
        create(name)
    e.resource_manifest = replace(e.resource_manifest, assets=tuple(
        ResourceAsset(name, name, name, "text/csv", 4, "") for name in names
    ))
    e._handlers["file_delete"] = AsyncMock(return_value="ok")
    runtime = e.tool_runtime
    key = Mock(wraps=runtime._resource_key)
    monkeypatch.setattr(runtime, "_resource_key", key)
    assert not (await read(e, names[0])).is_failure
    assert not (await runtime.execute("file_delete", {"files": names[:10]})).is_failure
    e._handlers["file_delete"].assert_awaited_once()
    key.assert_not_called()
