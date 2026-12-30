from copy import deepcopy
from dataclasses import replace
import json
from unittest.mock import AsyncMock
import pytest

from services.agent.agent_result import AgentResult
from services.handlers.chat import execution_engine as engine
from tests.test_tool_production_integration import setup  # noqa: F401

pytestmark = pytest.mark.asyncio

SHARED = ("RESOURCE_AUTHORIZATION_EXPIRED", "RESOURCE_AUTHORIZATION_UNAVAILABLE")
LOCAL = (
    "CHAT_INPUT_RANGE_INVALID",
    "CHAT_SOURCE_CHANGED",
    "RESOURCE_READ_DENIED",
    "ordinary",
    "typed_source",
    "RESOURCE_ACTION_DENIED",
)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "failure,has_state,scenario",
    [(code, state, "mixed") for state in (False, True) for code in (*LOCAL, *SHARED)]
    + [(code, state, "both_denied") for state in (False, True) for code in SHARED]
    + [(code, False, "restart") for code in ("typed_source", "ordinary", "RESOURCE_ACTION_DENIED")],
)
async def test_local_error_keeps_independent_followup(monkeypatch, failure, reverse, has_state, scenario):
    import asyncio
    from tests.test_chat_request_updates import restored
    from tests.test_chat_request_updates import setup
    from services.tools.runtime import ToolRuntime
    from services.tools.feedback import SourceChanged
    from services.tools.resource_access import ResourceAccessError
    from unittest.mock import MagicMock
    from tests.test_chat_input_facts import isolated_tools
    from tests.tool_runtime_support import sampled_attempt
    from core.config import get_settings
    from services import tools
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution import request_window

    from tests.test_content_objects import registered

    if has_state:
        r, p, h, q, _ = await registered()
    else:
        r, p, h, q = setup("按原始数据分别求两次和")
    registry = tools.build_legacy_catalog()
    specs, handlers, effects = isolated_tools("sum_values")
    for spec in specs:
        registry.register(spec)
    from tests.tool_runtime_support import install_test_catalog
    install_test_catalog(monkeypatch, registry)
    monkeypatch.setattr(
        "services.permissions.checker.PermissionChecker.check_many",
        AsyncMock(return_value={"fixture.calculate"}),
    )
    p.execution_context = replace(
        p.execution_context,
        authorization_snapshot={"permissions": {"fixture.calculate": True}},
        authorized_tool_names=frozenset({"sum_values"}),
    )
    p.core_tools = [registry.require("sum_values").to_schema()]
    p.stream_kwargs = {}
    settings = get_settings().model_copy(
        update=dict(
            intent_router_enabled=True,
            skill_catalog_enabled=False,
            skill_runtime_enabled=False,
            skill_recommendations_enabled=False,
        )
    )
    monkeypatch.setattr("core.config.get_settings", lambda: settings)
    monkeypatch.setattr(engine, "prepare_chat_stream", AsyncMock(return_value=p))
    owner = ToolRuntime(MagicMock())
    h._tool_executor = MagicMock(_tool_runtime=owner)
    compute = handlers["legacy", "sum_values"]
    attempts, sent = [], []

    async def guarded(args):
        attempts.append(args["numbers"])
        if args["numbers"] == [0]:
            return AgentResult("输入校验失败", status="error", error_message=failure)
        return await compute(args)

    handlers["legacy", "sum_values"] = guarded
    service = tools.ToolExecutionService(registry, tools.ToolDispatcher(handlers))
    seen = []
    batch = [("bad", [0]), ("good", [13, 8])]
    if scenario == "both_denied":
        batch = [("shared", [0]), ("local", [-1])]
    if reverse:
        batch.reverse()

    async def model(**kwargs):
        if len(seen) == 1 and not restarted:
            raise asyncio.CancelledError()
        seen.append(deepcopy(kwargs["messages"]))
        attempt = sampled_attempt(kwargs["tools"], kwargs.get("tool_choice"))
        if len(seen) > 2:
            yield StreamChunk(attempt_context=attempt, content="已完成", finish_reason="stop")
            return
        assert "sum_values" in {t["function"]["name"] for t in kwargs["tools"]}
        rows = batch if len(seen) == 1 else [("follow", [21, 10])]
        yield StreamChunk(
            attempt_context=attempt,
            finish_reason="tool_calls",
            tool_calls=[
                ToolCallDelta(
                    index=i, id=cid, name="sum_values", arguments_delta=json.dumps({"numbers": values})
                )
                for i, (cid, values) in enumerate(rows)
            ],
        )

    async def run(calls, *args, **kwargs):
        rows = []
        for c in calls:
            sent.append(c["id"])

            def check():
                if json.loads(c["arguments"])["numbers"] == [-1]:
                    raise ResourceAccessError("RESOURCE_ACTION_DENIED", "请核对文件动作")
                if json.loads(c["arguments"])["numbers"] != [0]:
                    return
                if failure == "typed_source":
                    raise SourceChanged("CHAT_SOURCE_CHANGED")
                if failure.startswith("RESOURCE_") and failure != "RESOURCE_READ_DENIED":
                    raise ResourceAccessError(failure, "无法读取目标")

            result = await service.execute(
                tools.ToolCall(c["id"], c["name"], json.loads(c["arguments"])),
                replace(p.execution_context, check_input=request_window.input_guard(r)),
                validate=check,
            )
            owner._observe_resource_result(result, p.execution_context)
            assert result.decision.outcome == "allow"
            rows.append(
                (c, result, result.is_failure, result.error.message if result.error else str(result.raw))
            )
        return rows

    p.adapter.stream_chat = model
    h._execute_tool_calls.side_effect = run
    if scenario == "restart":
        restarted = False
        with pytest.raises(asyncio.CancelledError):
            await engine.execute_chat(handler=h, request=q, runtime=r)
        assert effects == [21]
        r, p, h, q = await restored(r, p, q)
        p.core_tools = [registry.require("sum_values").to_schema()]
        p.stream_kwargs = {}
        monkeypatch.setattr(engine, "prepare_chat_stream", AsyncMock(return_value=p))
        p.adapter.stream_chat = model
        h._execute_tool_calls.side_effect = run
        owner = ToolRuntime(MagicMock())
        h._tool_executor = MagicMock(_tool_runtime=owner)
        service = tools.ToolExecutionService(registry, tools.ToolDispatcher(handlers))
    restarted = True
    answer = await engine.execute_chat(handler=h, request=q, runtime=r)
    if failure in SHARED:
        assert len(seen) == 1
        if scenario == "both_denied":
            assert not effects and not attempts
        else:
            assert effects == [21] and attempts == [[13, 8]]
        texts = [block["text"] for block in answer.content_blocks if block["type"] == "text"]
        assert any(failure in text for text in texts)
        return
    assert any("本批有局部失败" in str(m["content"]) for m in seen[1] if m["role"] == "system")
    assert effects == [21, 31], (attempts, len(seen), h._tool_result_stop_reason)
    assert len(seen) == 3 and len(sent) == 3
    receipts = [m for m in seen[1] if m["role"] == "tool" and m["tool_call_id"] != "write"]
    assert [m["tool_call_id"] for m in receipts] == sent[:2]
    assert "21" in next(m["content"] for m in receipts if m["tool_call_id"] == sent[0 if reverse else 1])


@pytest.mark.parametrize("reverse", [False, True])
async def test_real_file_and_web_survive_bad_query_and_its_consumer(setup, monkeypatch, reverse):
    from pathlib import Path
    from tests.test_discovery_reads import bind_workspace, mixed
    from tests.test_model_directed_loop import call, execute
    from tests.test_tool_production_integration import ChatHarness
    from services.file_executor import FileExecutor
    from services.agent.web_search.contracts import SearchResponse
    from services.handlers.chat.content_tools import DISCOVER
    from services.tools.catalog import build_tool_catalog
    from services.tools.spec import thaw

    r, p, h, q = mixed(monkeypatch)
    p.content_visible_tools["file_search"] = thaw(build_tool_catalog().require("file_search").schema)[
        "function"
    ]
    p.model_visible_tools["file_search"] = p.content_visible_tools["file_search"]
    harness = ChatHarness(h.db, org_id=None)
    harness._workspace_user_id = q.user_id
    bind_workspace(p, harness, q)
    root = Path(FileExecutor(str(setup[1]), q.user_id, None).workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "web_search.csv").write_text("fixture")
    web = AsyncMock(return_value=SearchResponse(answer="fixture web result"))
    monkeypatch.setattr("services.agent.web_search.service.search_web", web)
    h._execute_tool_calls = AsyncMock(wraps=harness._execute_tool_calls)
    calls = [
        call("web_search", {"query": "天气"}, "a"),
        call("web_search", {"query": ""}, "b"),
        call("web_search", {"query": "${b.answer}"}, "c"),
        call("file_search", {"keyword": "web_search.csv"}, "d"),
        call(DISCOVER, {"query": "web_search"}, "lookup"),
    ]
    if reverse:
        calls.reverse()
    await execute(r, p, h, q, calls)
    rows = {m["tool_call_id"]: str(m["content"]) for m in p.messages if m["role"] == "tool"}
    assert list(rows) == [c["id"] for c in calls]
    assert [c["id"] for c in h._execute_tool_calls.await_args.args[0]] == [
        c["id"] for c in calls if c["id"] in ("a", "d")
    ]
    web.assert_awaited_once()
    assert "fixture web result" in rows["a"] and "web_search.csv" in rows["d"]
    assert "DEPENDENCY" in rows["c"] and "ready" in rows["lookup"]
    assert not getattr(h, "_tool_result_stop_reason", None)


@pytest.mark.parametrize(
    "case",
    [
        "literal",
        "same_document",
        "reference",
        "changed",
        "replay",
        "cancelled",
        "uncertain",
        "write",
        "recovery",
        "wrong_id",
        "unconfirmed",
        "bad_json",
    ],
)
async def test_only_verified_independent_reads_qualify(case):
    from services.handlers.chat.failure_scope import local_failures
    from services.tools.feedback import SourceChanged
    from services.tools.policy import ToolDecision
    from services.tools.result import ToolExecutionMetadata, ToolResult
    from tests.test_chat_request_updates import setup as chat_setup

    runtime, *_ = chat_setup("读取两个文件")
    document = {"content_source": {"artifact_id": "doc1"}}
    good = {"query": "file_search.csv"}
    if case == "same_document":
        good = document
    if case in ("reference", "changed"):
        good = {"query": "{{bad.answer}}"}
    calls = [
        dict(id=k, name="file_search", arguments=json.dumps(a))
        for k, a in [("bad", document), ("good", good)]
    ]
    if case == "bad_json":
        calls[1]["arguments"] = "{"
    original = {c["id"]: (c["name"], c["arguments"]) for c in calls}
    if case == "changed":
        calls[1]["arguments"] = "{}"
    decision = ToolDecision("allow", "test", "safe", "read", True, False, ("file_index",), "none")
    rows = []
    for c in calls:
        failed = c["id"] == "bad"
        status = "not_started" if failed else ("uncertain" if case == "uncertain" else "succeeded")
        execution = ToolExecutionMetadata(
            status,
            not failed,
            decision.effects,
            0,
            1,
            cancelled=case == "cancelled",
            replayed=case == "replay",
        )
        result = ToolResult(
            "",
            "string",
            "error" if failed else ("pending" if case == "unconfirmed" else "success"),
            replace(decision, operation="write") if case == "write" else decision,
            execution,
            dict(tool_call_id="other" if case == "wrong_id" else c["id"], tool_name=c["name"]),
            exception=SourceChanged("CHAT_SOURCE_CHANGED") if failed else None,
        )
        rows.append((c, result, failed, ""))
    assert local_failures(runtime, rows, {}, [], None, original, recovery_only=case == "recovery") == (
        {"bad"} if case == "literal" else set()
    )
