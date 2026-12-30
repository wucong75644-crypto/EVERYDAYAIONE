"""Independent card 27 behavioral checks. Real codec, policy, cache, transcript parsers."""
from types import SimpleNamespace
import pytest

from services.agent.agent_result import AgentResult
from services.agent.tool_result_cache import ToolResultCache
from services.tools.result_payload import encode_result, ToolPayloadError
from services.task_execution.pending_batch import pending_calls, unreserved_calls
from tests.test_tool_result_persistence_06 import envelope, restore
from tests.test_tool_production_integration import setup
from tests.tool_runtime_support import MockHandlerExecutor


@pytest.mark.parametrize("status, metadata, expected", [
    ("empty", {}, "empty"),
    ("success", {"submission_state": "partial"}, "partial"),
    ("success", {"accepted": True}, "waiting"),
    ("success", {"submission_state": "uncertain"}, "unknown"),
    ("success", {"completed": True}, "success"),
    ("success", {"submission_state": "not_accepted"}, "error"),
    ("success", {"has_more": True}, "partial"),
    ("success", {"change_set": {"status": "awaiting_approval"}}, "waiting"),
])
def test_identical_summary_roundtrip_twice(status, metadata, expected):
    original, binding = envelope(AgentResult("已处理", status=status, metadata=metadata, tokens_used=43))
    previous = original.with_model_content("tool_loop", "已…", truncated=True)
    call, context, decision = binding
    for _ in range(2):
        previous = restore(encode_result(previous), binding).reused(
            call=call, context=context, decision=decision, replayed=True)
        facts = previous.business_facts()
        assert facts["business_status"] == expected
        assert facts["source_ref"] == original.business_facts()["source_ref"]
        assert facts["truncated"] is True and facts["dispatch"] == "replayed"
        assert previous.chargeable_tokens == 0


@pytest.mark.parametrize("metadata", [
    {"submission_state":"uncertain"}, {"accepted":True}, {"coverage":"partial"},
    {"has_more":True}, {"truncated":True}, {"submission_state":"not_accepted"},
])
async def test_success_shell_incomplete_must_not_be_cached(setup, metadata):
    executor = MockHandlerExecutor(agent_domain="general")
    cache = ToolResultCache()
    executor.handler.return_value = AgentResult("已处理", metadata=metadata)
    runtime = executor.tool_runtime
    first = await runtime.execute("social_crawler", {"file":"overview"}, call_id="first", cache=cache)
    assert first.business_facts()["business_status"] in {"unknown", "waiting", "partial", "error"}
    executor.handler.return_value = AgentResult("current")
    second = await runtime.execute("social_crawler", {"file":"overview"}, call_id="second", cache=cache)
    assert not second.execution.cached
    assert second.raw.summary == "current" and executor.handler.await_count == 2


def test_missing_legacy_status_does_not_prove_success():
    _, binding = envelope("binding")
    recovered = restore({"kind":"agent_result", "summary":"已处理"}, binding)
    assert recovered.business_facts()["business_status"] == "unknown"


@pytest.mark.parametrize("field, broken", [("status","invalid"), ("cancelled","false"), ("handler_started", 2)])
def test_corrupt_execution_is_not_success(field, broken):
    result, binding = envelope(AgentResult("已处理"))
    payload = encode_result(result)
    payload["tool_result"]["execution"][field] = broken
    try:
        restored = restore(payload, binding)
    except ToolPayloadError:
        return
    assert restored.business_facts()["business_status"] != "success"


@pytest.mark.parametrize("order", ["abcd", "dcba"])
def test_mixed_same_name_pending_uses_ids(order):
    calls = [{"id": cid, "function":{"name":"file_search","arguments":"{}"}} for cid in order]
    messages = [{"role":"assistant","tool_calls":calls},
                {"role":"tool","tool_call_id":"a","content":"已处理"},
                {"role":"tool","tool_call_id":"b","content":"已处理"}]
    runtime = SimpleNamespace(task_execution_state=SimpleNamespace(
        operations=[SimpleNamespace(invocation_id=cid) for cid in "abd"]))
    pending, _ = pending_calls(messages)
    assert {item["id"] for item in pending} == {"c","d"}
    assert unreserved_calls(runtime,pending) == {"c"}


@pytest.mark.parametrize("damage", ["actor","org","conversation","call","record_call","waiting","unknown","partial"])
async def test_native_loaded_data_is_still_authorized_and_proven(damage):
    from dataclasses import replace
    from uuid import uuid4
    from services.task_execution.contracts import TaskError
    from services.task_execution.controller import ImportNativeResult
    from services.task_execution.native_results import import_result, read_result
    from tests.test_task_execution_native_results import execute_case

    state, context, _, _, service, call, _, io, _, record = await execute_case()
    value = ImportNativeResult(expected_revision=state.revision, step_id="query", tool_call_id=call.call_id)
    artifact, body = import_result(state, value, record, owner_task_id=state.root_task_id,
                                   context=context, registry=service.registry)
    assert read_result(state, artifact, record, context=context)["data"] == body["data"]
    changed = str(uuid4())
    if damage == "actor":
        context = replace(context, actor_user_id=changed, workspace_owner_id=changed)
    elif damage == "org":
        context = replace(context, org_id=changed)
    elif damage == "conversation":
        context = replace(context, conversation_id=changed)
    elif damage == "call":
        record["result"]["tool_result"]["audit"]["tool_call_id"] = changed
    elif damage == "record_call":
        record["tool_call_id"] = changed
    else:
        record["result"]["tool_result"]["raw"]["metadata"] = {
            "waiting":{"accepted":True}, "unknown":{"submission_state":"uncertain"},
            "partial":{"has_more":True}
        }[damage]
    try:
        current = read_result(state, artifact, record, context=context)
    except TaskError:
        pass
    else:
        assert damage in {"waiting","unknown","partial"}
        assert current["result_status"] != "success"
    io.assert_awaited_once()
