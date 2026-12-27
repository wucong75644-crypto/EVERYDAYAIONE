"""定时任务规划、权限策略与 Completion Gate 的纯逻辑测试。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.config import Settings, get_settings
import pytest

from services.scheduler.scheduled_task_workflow import (
    ScheduledExecutionPolicy,
    completion_gate,
    create_plan,
    stable_json_hash,
    validate_plan,
)


def test_config_hash_is_stable_across_key_order():
    assert stable_json_hash({"name": "日报", "prompt": "查数据"}) == stable_json_hash(
        {"prompt": "查数据", "name": "日报"},
    )


def test_plan_cannot_expand_to_unavailable_tool():
    with pytest.raises(ValueError, match="未授权工具"):
        validate_plan({
            "objective": "日报",
            "allowed_tools": ["erp_execute"],
            "steps": [{"tools": ["erp_execute"], "required": True}],
        }, available_tools={"erp_agent"}, timeout_sec=180)


def test_optional_step_does_not_become_required_tool():
    _, policy = validate_plan({
        "objective": "日报",
        "allowed_tools": ["erp_agent", "code_execute", "file_search"],
        "steps": [
            {"id": "query", "tools": ["erp_agent"], "required": True},
            {"id": "lookup", "tools": ["file_search"], "required": False},
            {"id": "report", "tools": ["code_execute"], "required": True},
        ],
    }, available_tools={"erp_agent", "code_execute", "file_search"}, timeout_sec=180)

    assert policy.required_tools == {"erp_agent", "code_execute"}


def test_completion_gate_rejects_wrap_up_even_with_text():
    policy = ScheduledExecutionPolicy.from_dict({
        "allowed_tools": ["erp_agent"], "required_tools": ["erp_agent"],
    }, timeout_sec=180)
    result = SimpleNamespace(
        stop_reason="wrap_up_failure", is_llm_synthesis=True,
        text="查询超时，我缩小范围后继续查询。", tools_called=["erp_agent"],
    )
    gate = completion_gate(result=result, policy=policy)
    assert gate["passed"] is False
    assert "loop_stopped:wrap_up_failure" in gate["reasons"]


def test_completion_gate_requires_user_confirmed_tool_coverage():
    policy = ScheduledExecutionPolicy.from_dict({
        "allowed_tools": ["erp_agent", "code_execute"],
        "required_tools": ["erp_agent", "code_execute"],
    }, timeout_sec=180)
    result = SimpleNamespace(
        stop_reason="", is_llm_synthesis=True, text="已完成", tools_called=["erp_agent"],
        tool_outcomes=[{"tool_name": "erp_agent", "status": "success",
                        "dispatch": "started", "business_status": "success"}],
    )
    gate = completion_gate(result=result, policy=policy)
    assert gate["passed"] is False
    assert "required_tools_missing:code_execute" in gate["reasons"]


def test_completion_gate_requires_required_tool_to_succeed_not_just_be_requested():
    policy = ScheduledExecutionPolicy.from_dict({
        "allowed_tools": ["erp_agent"], "required_tools": ["erp_agent"],
    }, timeout_sec=180)
    result = SimpleNamespace(
        stop_reason="", is_llm_synthesis=True, text="已完成", tools_called=["erp_agent"],
        tool_outcomes=[{"tool_name": "erp_agent", "status": "timeout"}],
    )
    gate = completion_gate(result=result, policy=policy)
    assert gate["passed"] is False
    assert "required_tools_missing:erp_agent" in gate["reasons"]


@pytest.mark.asyncio
async def test_create_plan_uses_gateway_stream_and_closes_session() -> None:
    async def stream_chat(**_kwargs):
        yield SimpleNamespace(
            content='{"objective":"日报","allowed_tools":["erp_agent"],"steps":[{"id":"query","intent":"查询数据","tools":["erp_agent"],"required":true}],"output_contract":{"allow_empty_result":false,"goals":[{"id":"data","kind":"result"}],"required_evidence":["data"]}}',
            prompt_tokens=4,
            completion_tokens=6,
            finish_reason="stop",
        )

    session = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    gateway = Mock(open_chat=Mock(return_value=session))
    settings = Settings(_env_file=None, database_url="postgresql://test", jwt_secret_key="test", agent_loop_model="qwen3.8-max")
    definition = {
        "name": "日报",
        "prompt": "查询日报",
        "schedule_type": "cron",
        "timeout_sec": 180,
        "push_target": {},
    }
    with (
        patch("core.config.get_settings", return_value=settings),
        patch("services.model_gateway.get_model_gateway", return_value=gateway),
    ):
        plan, policy = await create_plan(db=Mock(), org_id="org-1", definition=definition)

    assert plan["objective"] == "日报"
    assert policy.allowed_tools == frozenset({"erp_agent"})
    gateway.open_chat.assert_called_once()
    session.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("contract,error", [
    ({"allow_empty_result": False, "required_evidence": []}, "goals"),
    ({"goals": [{"id": "data", "kind": "result"}],
      "required_evidence": ["data", "生成新的日报文件"]}, "required_evidence"),
    ({"goals": [{"id": "note", "kind": "text"}],
      "required_evidence": ["生成新的日报文件"]}, "required_evidence"),
    ({"goals": [{"id": "note", "kind": "text"}]}, None),
])
async def test_new_plan_requires_explicit_goals_even_with_optional_steps(contract, error):
    import json

    async def stream_chat(**kwargs):
        raw = {"objective": "日报", "steps": [{"tools": ["web_search"], "required": False}],
               "output_contract": contract}
        yield SimpleNamespace(content=json.dumps(raw), prompt_tokens=1, completion_tokens=1, finish_reason="stop")

    session = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    definition = {"name": "日报", "prompt": "生成新的日报文件" if error else "解释日报",
                  "schedule_type": "daily", "timeout_sec": 180}
    with patch("services.model_gateway.get_model_gateway") as gateway:
        gateway.return_value.open_chat.return_value = session
        if error:
            with pytest.raises(ValueError, match=error):
                await create_plan(db=Mock(), org_id="org", definition=definition)
        else:
            plan, policy = await create_plan(db=Mock(), org_id="org", definition=definition)
            assert not policy.required_tools
            result = SimpleNamespace(text="说明", is_llm_synthesis=True, tool_outcomes=[])
            assert completion_gate(result=result, policy=policy, plan_snapshot=plan)["passed"]
    session.close.assert_awaited_once()


def _raw_plan():
    return {
        "objective": "查询", "allowed_tools": ["web_search", "file_search"],
        "steps": [{"tools": ["web_search"]}, {"tools": ["file_search"], "required": False}],
        "output_contract": {"allow_empty_result": True},
    }


def _compile(raw):
    return validate_plan(raw, available_tools={"web_search", "file_search"}, timeout_sec=180)


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, "", [], {}])
@pytest.mark.parametrize("field", ["required", "allow_empty_result", "output_contract"])
def test_invalid_plan_types(field, value):
    raw = _raw_plan()
    if field == "required":
        raw["steps"][1][field] = value
        error = "第 2 步.*required"
    elif field == "allow_empty_result":
        raw["output_contract"][field] = value
        error = r"output_contract\.allow_empty_result"
    else:
        if isinstance(value, dict):
            value = False
        raw[field] = value
        error = field
    with pytest.raises(ValueError, match=error):
        _compile(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
async def test_scheduled_release_roundtrip(allow):
    from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeSetService

    service = ScheduledTaskChangeSetService(Mock(), user_id="u", org_id="org")
    raw = _raw_plan()
    raw["output_contract"]["allow_empty_result"] = allow
    raw["required_permissions"] = ["invented"]
    plan, policy = _compile(raw)
    with patch("services.scheduler.scheduled_task_workflow.create_plan",
               AsyncMock(return_value=(plan, policy))) as planner:
        base = None
        for operation, prompt in [("create", "查询"), ("update", "查询2"), ("update", "查询2")]:
            snapshot = {"prompt": prompt, "cron_expr": f"0 {planner.await_count} * * *"}
            release = await service._build_release(operation, snapshot, {}, base=base)
            saved = dict(release.tool_policy)
            assert release.candidate["output_contract"]["allow_empty_result"] is allow
            assert saved["allow_empty_result"] is allow
            assert "invented" not in saved["required_permissions"]
            assert "risk_levels" in saved
            restored = ScheduledExecutionPolicy.from_dict(saved, timeout_sec=180)
            assert restored.required_tools == policy.required_tools == {"web_search"}
            assert restored.allowed_tools == policy.allowed_tools == {"web_search", "file_search"}
            result = SimpleNamespace(text="查询结果为空", is_llm_synthesis=True,
                                     tool_outcomes=[{"tool_name": "web_search", "status": "success",
                                                     "dispatch": "started", "business_status": "empty"}])
            assert completion_gate(result=result, policy=restored)["passed"] is allow
            base = dict(snapshot, execution_policy=saved, plan_snapshot=release.as_dict())
        assert planner.await_count == 2


@pytest.mark.parametrize("saved,expected", [
    ({}, False), ({"allow_empty_result": True}, True),
    ({"allow_empty_result": False}, False), ({"allow_empty_result": "false"}, False),
])
@pytest.mark.asyncio
async def test_time_only_uses_approved_policy_not_candidate(saved, expected):
    from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeSetService

    service = ScheduledTaskChangeSetService(Mock(), user_id="u", org_id="org")
    raw = _raw_plan()
    raw["output_contract"]["allow_empty_result"] = not expected
    plan, policy = _compile(raw)
    del plan["steps"][0]["required"]
    approved = policy.as_dict()
    del approved["allow_empty_result"]
    approved.update(saved)
    base = {"plan_snapshot": {"candidate": plan}, "execution_policy": approved}
    with patch("services.scheduler.scheduled_task_workflow.create_plan") as planner:
        release = await service._build_release("update", {"cron_expr": "0 8 * * *"}, {}, base=base)
    planner.assert_not_awaited()
    assert ("allow_empty_result" in release.tool_policy) == ("allow_empty_result" in saved)
    restored = ScheduledExecutionPolicy.from_dict(release.tool_policy, timeout_sec=180)
    assert restored.allow_empty_result is expected
    assert restored.required_tools == {"web_search"}


def test_default_contract_and_shared_required_tools():
    raw = _raw_plan()
    del raw["output_contract"]
    raw["steps"][0]["tools"].append("file_search")
    plan, policy = _compile(raw)
    assert plan["steps"][0]["required"] is True
    assert plan["output_contract"]["allow_empty_result"] is policy.allow_empty_result is False
    assert policy.required_tools == {"web_search", "file_search"}


@pytest.mark.parametrize("status,text,stop,reason", [
    ("failed", "查询结果为空", "", "required_tools_missing:web_search"),
    ("timeout", "查询结果为空", "", "required_tools_missing:web_search"),
    ("success", "", "", "empty_final_output"),
    ("success", "查询结果为空", "timeout", "loop_stopped:timeout"),
])
def test_allow_empty_still_requires_evidence(status, text, stop, reason):
    _, policy = _compile(_raw_plan())
    result = SimpleNamespace(text=text, stop_reason=stop, is_llm_synthesis=True,
                             tool_outcomes=[{"tool_name": "web_search", "status": status},
                                            {"tool_name": "file_search", "status": "success"}])
    gate = completion_gate(result=result, policy=policy)
    assert not gate["passed"] and reason in gate["reasons"]


@pytest.mark.asyncio
async def test_invalid_model_boolean_fails_draft_before_trial():
    from services.scheduler.scheduled_task_workflow import create_draft_and_preflight

    async def stream_chat(**kwargs):
        yield SimpleNamespace(content='{"objective":"日报","allowed_tools":["web_search"],'
                                      '"steps":[{"tools":["web_search"],"required":"false"}]}',
                              prompt_tokens=4, completion_tokens=6, finish_reason="stop")

    db = Mock()
    table = db.table.return_value
    table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [{}]
    session = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    with (
        patch("services.model_gateway.get_model_gateway") as gateway,
        patch("services.agent.scheduled_task_agent.ScheduledTaskAgent") as agent,
    ):
        gateway.return_value.open_chat.return_value = session
        await create_draft_and_preflight(db=db, user_id="u", org_id="org",
                                         definition={"name": "日报", "prompt": "查询", "schedule_type": "daily", "timeout_sec": 180})
    session.close.assert_awaited_once()
    agent.assert_not_called()
    table.update.assert_called_once()
    failure = table.update.call_args.args[0]
    assert failure["status"] == "failed" and "required" in failure["error_message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["begin", "propose"])
@pytest.mark.parametrize("allow,statuses,kind,text,passed", [
    (True, ["timeout"], "result", "查询结果为空", False),
    (True, ["error"], "result", "查询结果为空", False),
    (True, ["not_dispatched"], "result", "查询结果为空", False),
    (True, [], "result", "查询结果为空", False),
    (True, [], "result", "没有查到相关记录", False),
    (True, [], "text", "普通解释", True),
    (False, [], "text", "原文引用查询结果为空", True),
    (True, ["success"], "result", "查询结果为空", True),
    (True, ["success", "error"], "result", "查询结果为空", True),
    (False, ["success"], "result", "查询结果为空", False),
    (False, ["success"], "result", "没有查到相关记录", False),
])
async def test_preflight_and_execution_consume_same_release_once(entry, allow, statuses, kind, text, passed):
    import json
    from services.agent.loop_types import LoopResult
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeSetService
    from tests.test_scheduled_task_changeset_adapter import _Repo
    from tests.tool_runtime_support import IdentityDB

    db = IdentityDB("u1", "org1")
    repo = _Repo()
    service = ScheduledTaskChangeSetService(db, user_id="u1", org_id="org1")
    raw = _raw_plan()
    raw["steps"][0]["required"] = False
    raw["output_contract"]["allow_empty_result"] = allow

    raw["output_contract"]["goals"] = [{"id": "delivery", "kind": kind,
                                        "allow_empty": kind == "result" and allow}]

    async def stream_chat(**kwargs):
        yield SimpleNamespace(content=json.dumps(raw), prompt_tokens=4, completion_tokens=6, finish_reason="stop")

    definition = dict(name="日报", prompt="查询", timezone="Asia/Shanghai", schedule_type="daily",
                      cron_expr="0 9 * * *", push_target={"type": "web", "user_id": "u1"})
    loop = Mock()
    loop.run = AsyncMock(return_value=LoopResult(
        text=text, total_tokens=42, turns=2, is_llm_synthesis=True,
        tool_outcomes=[{"tool_name": name, "status": status, "dispatch": "started",
                        "origin": "local", "business_status": "empty" if status == "success" else status}
                       for name, status in zip(raw["allowed_tools"], statuses)],
    ))
    with (
        patch("services.scheduler.scheduled_task_change_adapter.ChangeSetRepository", return_value=repo),
        patch("services.permissions.checker.check_permission", AsyncMock(return_value=True)),
        patch("services.websocket_manager.ws_manager.send_to_user", AsyncMock()),
        patch.object(get_settings(), "file_workspace_enabled", True),
        patch("services.model_gateway.get_model_gateway") as gateway,
        patch.object(ScheduledTaskAgent, "_prepare_history_directory", AsyncMock()),
        patch.object(ScheduledTaskAgent, "_prepare_template", AsyncMock()),
        patch.object(ScheduledTaskAgent, "_build_tool_loop", return_value=(loop, Mock())),
        patch.object(ScheduledTaskAgent, "_generate_summary", AsyncMock(return_value="摘要")),
        patch("core.workspace.resolve_staging_dir", return_value="/tmp/staging"),
    ):
        gateway.return_value.open_chat.return_value.close = AsyncMock()
        gateway.return_value.open_chat.return_value.stream_chat = stream_chat
        if entry == "begin":
            with patch("asyncio.create_task") as schedule:
                await service.begin(operation="create", proposed_snapshot=definition)
            schedule.assert_called_once()
            await schedule.call_args.args[0]
        else:
            await service.propose(operation="create", proposed_snapshot=definition)
        loop.run.assert_awaited_once()
        snapshot = repo.row["proposed_snapshot"]
        assert snapshot["execution_policy"] == repo.row["tool_policy_snapshot"]
        assert snapshot["execution_policy"]["allow_empty_result"] is allow
        task = dict(snapshot, id="t", org_id="org1", user_id="u1")
        formal = await ScheduledTaskAgent(db, task).execute()
        assert loop.run.await_count == 2
    assert repo.checks[-1]["result"]["completion_gate"] == formal.completion_gate
    assert repo.row["status"] == ("awaiting_approval" if passed else "rejected")
    assert formal.status == ("success" if passed else "error")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["preflight", "production"])
@pytest.mark.parametrize("args,calls", [(None, 0), ("{}", 0), ('{"query":"日报"}', 1)])
@pytest.mark.parametrize("typed", [True, False])
async def test_optional_empty_query_real_loop(mode, args, calls, typed):
    from services.agent.agent_result import AgentResult
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    from tests.test_scheduled_task_agent_integration import FakeAdapter, make_task
    from tests.tool_runtime_support import MockHandlerExecutor

    raw = _raw_plan()
    raw["steps"][0]["required"] = False
    raw["output_contract"]["goals"] = [{"id": "query", "kind": "result", "allow_empty": True}]
    plan, policy = _compile(raw)
    task = make_task()
    task.update(plan_snapshot=plan, execution_policy=policy.as_dict())
    reply = {"text": "查询结果为空"}
    first = {"tool_calls": [{"id": "c1", "name": "web_search", "args": args}]} if args else reply
    adapter = FakeAdapter([first, reply])
    agent = ScheduledTaskAgent(Mock(), task, execution_mode=mode)
    executor = MockHandlerExecutor(
        user_id=agent.user_id, org_id=agent.org_id, conversation_id=agent.conversation_id,
        agent_domain="general", task_id=agent.task_id, execution_mode=agent.execution_mode,
        allowed_tool_names=policy.allowed_tools, tool_policy_snapshot=policy.as_dict(),
    )
    executor.handler.return_value = AgentResult(summary="查询结果为空", status="empty") if typed else "查询结果为空"
    with (
        patch("services.adapters.factory.create_chat_adapter", return_value=adapter),
        patch("services.agent.tool_executor.ToolExecutor", return_value=executor),
        patch.object(agent, "_prepare_history_directory", AsyncMock()),
        patch.object(agent, "_prepare_template", AsyncMock()),
        patch.object(agent, "_generate_summary", AsyncMock(return_value="摘要")),
        patch("core.workspace.resolve_staging_dir", return_value="/tmp/staging"),
    ):
        result = await agent.execute()
    assert executor.handler.await_count == calls
    verified_empty = typed and calls
    assert result.status == ("success" if verified_empty else "error")
    assert result.completion_gate["successful_tools"] == (["web_search"] if verified_empty else [])
    assert result.completion_gate["reasons"] == ([] if verified_empty else ["goal_missing:query"])


@pytest.mark.asyncio
async def test_news_plan_uses_only_step_tools_as_model_input():
    import json

    raw = _raw_plan()
    del raw["allowed_tools"]
    raw["output_contract"]["goals"] = [{"id": "news", "kind": "source"}]
    raw["steps"].append({"tools": ["web_search", "code_execute"], "required": True})
    seen = []

    async def stream_chat(**kwargs):
        seen.append(json.loads(kwargs["messages"][-1]["content"])["required_output_schema"])
        yield SimpleNamespace(content=json.dumps(raw), prompt_tokens=1, completion_tokens=1, finish_reason="stop")

    session = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    with (
        patch.object(get_settings(), "file_workspace_enabled", True),
        patch.object(get_settings(), "sandbox_enabled", True),
        patch("services.model_gateway.get_model_gateway") as gateway,
    ):
        gateway.return_value.open_chat.return_value = session
        plan, policy = await create_plan(db=Mock(), org_id="org", definition={
            "name": "新闻", "prompt": "联网搜索一条人工智能新闻，工作区资料可选",
            "schedule_type": "daily", "timeout_sec": 180,
        })
    assert len(seen) == 1 and "allowed_tools" not in seen[0]
    assert plan["candidate_tools"] == ["code_execute", "file_search", "web_search"]
    assert policy.allowed_tools == set(plan["candidate_tools"])
    assert policy.required_tools == {"web_search", "code_execute"}
    session.close.assert_awaited_once()


def test_explicit_tool_limit_cannot_be_widened_by_step():
    raw = _raw_plan()
    raw["allowed_tools"] = ["web_search"]
    raw["steps"][1] = {"tools": ["code_execute"], "required": True}
    with pytest.raises(ValueError, match="第 2 步工具不在允许范围内"):
        validate_plan(raw, available_tools={"web_search", "code_execute"}, timeout_sec=180)


@pytest.mark.parametrize("tools", [["unknown"], "web_search", None, {}, [], [1], [None]])
def test_step_only_plan_still_requires_authorized_tool_lists(tools):
    raw = _raw_plan()
    del raw["allowed_tools"]
    raw["steps"][1]["tools"] = tools
    with pytest.raises(ValueError, match="第 2 步"):
        _compile(raw)
