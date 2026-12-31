from copy import deepcopy
from unittest.mock import AsyncMock, Mock, patch

import pytest

from services.agent.scheduled_task_agent import ScheduledTaskAgent
from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeSetService
from services.scheduler.scheduled_task_workflow import validate_plan
from services.scheduler.task_submission import valid_execution_policy, submission_assessment
from tests.test_scheduled_task_agent_integration import FakeAdapter, make_task


def plan(**changes):
    raw = dict(objective="文字提醒", steps=[{"tools": []}],
               output_contract={"goals": [{"id": "a", "kind": "text"}]})
    return validate_plan({**raw, **changes}, available_tools={"web_search"}, timeout_sec=120)


@pytest.mark.parametrize("raw", [
    {"steps": [{}]}, {"steps": [{"tools": None}]}, {"steps": [{"tools": [""]}]},
    {"steps": [{"tools": []}, {"tools": ["web_search"]}]},
    {"output_contract": {}}, {"output_contract": {"goals": []}},
    {"output_contract": {"goals": [{"id": "a", "kind": "text", "sources": ["x"]}]}},
    *({"output_contract": {"goals": [{"id": "a", "kind": kind}]}}
      for kind in ["source", "file", "read", "result"]),
])
def test_empty_scope_requires_only_text(raw):
    with pytest.raises(ValueError):
        plan(**raw)


async def test_release_and_clock_only_update_preserve_empty_scope():
    service = ScheduledTaskChangeSetService(Mock(), user_id="u", org_id="o")
    pair = plan(allowed_tools=[])
    with patch("services.scheduler.scheduled_task_workflow.create_plan", AsyncMock(return_value=pair)) as planner:
        item = await service._build_release("create", {}, {})
        base = dict(execution_policy=dict(item.tool_policy), plan_snapshot=item.as_dict(), schedule_type="daily")
        changed = await service._build_release("update", {"cron_expr": "0 8 * * *"}, {}, base=base)
        planner.assert_awaited_once()
    assert not submission_assessment("create", {}, base, self_target=True).requires_approval
    assert not submission_assessment("resume", base, base, self_target=True).requires_approval
    assert changed.tool_policy["allowed_tools"] == changed.tool_policy["required_tools"] == []
    assert valid_execution_policy(changed.tool_policy, changed.as_dict())
    broken = deepcopy(changed.as_dict())
    broken["candidate"]["steps"][0]["intent"] = "changed"
    assert not valid_execution_policy(changed.tool_policy, broken)


@pytest.mark.parametrize("mode", ["preflight", "scheduled"])
async def test_no_tool_execution_reaches_real_loop_without_advertising_tools(mode):
    snapshot, policy = plan()
    raw = policy.as_dict()
    invalid = [dict(raw, **{key: val}) for key, val in [
        ("version", True), ("allowed_tools", None), ("required_tools", ["web_search"]),
        ("evidence_hash", ""), ("evidence_hash", "x"), ("managed_capabilities", {"x": "y"})]]
    invalid += [{k: v for k, v in raw.items() if k != key} for key in ("allowed_tools", "required_tools")]
    assert all(not valid_execution_policy(row, snapshot) for row in invalid)
    assert not valid_execution_policy(raw)
    assert not valid_execution_policy(raw, snapshot, {"template_file": {"name": "x"}})
    assert not valid_execution_policy(raw, snapshot, {"notification_policy": {"mode": "conditional"}})

    class Adapter(FakeAdapter):
        async def stream_chat(self, messages=None, tools=None, **kwargs):
            assert not tools
            async for chunk in super().stream_chat(messages=messages, tools=tools, **kwargs):
                yield chunk

    adapter = Adapter([{"text": "文字提醒", "tool_calls": []}])
    agent = ScheduledTaskAgent(Mock(), make_task(prompt="文字提醒", plan_snapshot=snapshot, execution_policy=raw),
                               execution_mode=mode)
    with patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
         patch("services.tools.runtime_context._check_identity", return_value=(False, True)), \
         patch.object(agent, "_prepare_template") as template, patch.object(agent, "_prepare_history_directory") as history:
        result = await agent.execute()
    template.assert_not_awaited()
    history.assert_not_awaited()
    assert result.status == "success", result.error_message
    assert result.tools_called == [] and result.completion_gate["passed"] and adapter.call_count == 1


async def test_direct_empty_scope_still_rechecks_owner_access():
    from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeAdapter
    adapter = ScheduledTaskChangeAdapter(Mock(), user_id="u", org_id="o")
    context = Mock(operation="create", resource_id="task")
    _, policy = plan()
    with patch("services.tools.runtime_context._check_identity", side_effect=PermissionError):
        reasons = await adapter._check_execution_scope(context, policy.as_dict())
    assert reasons == ("execution_authorization_unavailable",)


async def test_unoffered_tool_request_never_dispatches_in_text_only_run():
    snapshot, policy = plan()
    task = make_task(prompt="文字提醒", plan_snapshot=snapshot, execution_policy=policy.as_dict())
    adapter = FakeAdapter([{"tool_calls": [{"id": "x", "name": "web_search", "args": '{"query":"example"}'}]},
                           {"text": "文字提醒", "tool_calls": []}])
    with patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
         patch("services.tools.runtime_context._check_identity", return_value=(False, True)), \
         patch("services.agent.tool_loop_helpers.invoke_tool_result_with_cache", new_callable=AsyncMock) as dispatch:
        result = await ScheduledTaskAgent(Mock(), task).execute()
    dispatch.assert_not_awaited()
    assert result.tools_called == [] and adapter.call_count >= 1


def test_duplicate_text_goals_cannot_count_the_same_final_reply_twice():
    with pytest.raises(ValueError, match="相同目标"):
        plan(output_contract={"goals": [{"id": "a", "kind": "text"}, {"id": "b", "kind": "text"}]})
