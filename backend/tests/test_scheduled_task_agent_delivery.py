"""Real scheduled loop and host evidence with isolated model and tool doubles."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.agent.agent_result import AgentResult
from services.agent.scheduled_task_agent import ScheduledTaskAgent
from services.scheduler.scheduled_task_workflow import validate_plan
from tests.test_scheduled_task_agent_integration import FakeAdapter, FakeToolExecutor, make_task


def approved_task(*goals, partial=False):
    plan, policy = validate_plan(
        dict(objective="生成日报", steps=[dict(id="generate", tools=["code_execute"], required=False)],
             output_contract=dict(goals=list(goals), allow_partial=partial)),
        available_tools={"code_execute"}, timeout_sec=180)
    return make_task(plan_snapshot=plan, execution_policy=policy.as_dict())


def adapter():
    return FakeAdapter([
        {"tool_calls": [{"id": "c1", "name": "code_execute",
                         "args": '{"code":"print(1)","description":"生成日报"}'}]},
        {"text": "已生成日报"},
    ])


@pytest.mark.parametrize("mode", ["empty", "absent", "valid"])
async def test_file_needs_current_host_evidence(mode, tmp_path, monkeypatch):
    from core.config import get_settings
    from services.file_executor import FileExecutor
    from services.sandbox.output_receipts import generated_outputs

    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    relative = "下载/report.txt"
    task = approved_task(dict(id="report", kind="file", sources=[relative], format="txt"))
    executor = FakeToolExecutor()
    files = FileExecutor(str(tmp_path), task["user_id"], task["org_id"])
    path = Path(files.workspace_root) / relative
    path.parent.mkdir(parents=True, exist_ok=True)

    async def generate(name, args):
        assert executor.scheduled_file_sources == (relative,)
        if mode == "absent":
            return AgentResult(summary="已生成日报")
        path.write_bytes(b"" if mode == "empty" else b"report")
        payloads = [dict(kind="file", name=path.name, workspace_path=relative, size=path.stat().st_size)]
        stamps = generated_outputs(files.workspace_root, path.parent, {}, payloads)
        return AgentResult(summary="已生成日报", emit_payloads=payloads,
                           metadata={"generated_output_digests": stamps})

    executor.handler.side_effect = generate
    with (patch("services.adapters.factory.create_chat_adapter", return_value=adapter()),
          patch("services.agent.tool_executor.ToolExecutor", return_value=executor)):
        result = await ScheduledTaskAgent(MagicMock(), task).execute()
    executor.handler.assert_awaited_once()
    gate = result.completion_gate
    assert gate["successful_tools"] == ["code_execute"]
    assert gate["passed"] is (mode == "valid")
    assert result.status == ("success" if mode == "valid" else "error")
    assert gate["coverage"]["goals"][0]["matched"] == int(mode == "valid")
    assert relative not in str(gate)


async def test_invalid_contract_stops_before_model():
    task = approved_task(dict(id="report", kind="file"))
    task["plan_snapshot"]["output_contract"]["goals"].clear()
    with patch("services.model_gateway.get_model_gateway") as gateway:
        result = await ScheduledTaskAgent(MagicMock(), task).execute()
    assert result.status == "error" and result.error_message == "scheduled_goal_snapshot_invalid"
    gateway.assert_not_called()


@pytest.mark.parametrize("partial", [True, False])
async def test_only_explicit_partial_delivery_marks_missing_goal(partial):
    task = approved_task(dict(id="analysis", kind="text"),
                         dict(id="records", kind="result", minimum=2), partial=partial)
    executor = FakeToolExecutor(results={"code_execute": AgentResult(summary="仅有摘要")})
    with (patch("services.adapters.factory.create_chat_adapter", return_value=adapter()),
          patch("services.agent.tool_executor.ToolExecutor", return_value=executor)):
        result = await ScheduledTaskAgent(MagicMock(), task).execute()
    assert result.completion_gate["coverage"]["status"] == "partial"
    assert result.completion_gate["passed"] is partial
    assert result.status == ("success" if partial else "error")
    if partial:
        assert result.text.startswith("【部分交付】") and "records" in result.text.splitlines()[0]
        assert result.summary.startswith(result.text.splitlines()[0])


@pytest.mark.parametrize("missing_gate", [False, True])
async def test_formal_run_no_receipt_no_settlement_or_push(missing_gate):
    from services.agent.scheduled_task_agent import ScheduledTaskResult
    from services.scheduler.task_executor import ScheduledTaskExecutor

    task = approved_task(dict(id="report", kind="file"))
    runner = ScheduledTaskExecutor(MagicMock())
    runner._create_run = AsyncMock(return_value="run1")
    for method in ("_push_ws_event", "_on_success", "_on_failure", "_save_result_message",
                   "_push_web_result", "_record_execution_trace"):
        setattr(runner, method, AsyncMock())
    executor = FakeToolExecutor(results={"code_execute": AgentResult(summary="仅有摘要")})
    with (patch("services.adapters.factory.create_chat_adapter", return_value=adapter()),
          patch("services.agent.tool_executor.ToolExecutor", return_value=executor),
          patch("services.credit_service.CreditService") as credits):
        lock = credits.return_value.credit_lock.return_value
        if missing_gate:
            with patch.object(ScheduledTaskAgent, "execute", return_value=ScheduledTaskResult(text="完成")):
                await runner.execute(task)
        else:
            await runner.execute(task)
    runner._on_failure.assert_awaited_once()
    exception = runner._on_failure.await_args.args[2]
    assert ("scheduled_delivery_unverified" if missing_gate else "goal_missing:report") in str(exception)
    lock.__aenter__.return_value.set_actual.assert_not_called()
    runner._on_success.assert_not_awaited()
    runner._save_result_message.assert_not_awaited()
    runner._push_web_result.assert_not_awaited()


@pytest.mark.parametrize("prompt,goal,accepted", [
    ("解释什么叫同比", dict(id="explain", kind="text"), True),
    ("根据已给的进度记录概括当前状态，当前完成一半", dict(id="progress", kind="text"), True),
    ("本次重新查证", dict(id="check", kind="source", fresh=True), False),
    ("生成新报表", dict(id="report", kind="file", format="xlsx"), False),
])
async def test_first_answer_is_evaluated_without_forced_retry(prompt, goal, accepted):
    task = approved_task(goal)
    task["prompt"] = prompt
    model = FakeAdapter([{"text": "根据所给信息答复。"}, {"text": "不应再次调用"}])
    executor = FakeToolExecutor()
    with (patch("services.adapters.factory.create_chat_adapter", return_value=model),
          patch("services.agent.tool_executor.ToolExecutor", return_value=executor)):
        result = await ScheduledTaskAgent(MagicMock(), task).execute()
    assert model.call_count == result.turns_used == 1
    executor.handler.assert_not_awaited()
    assert result.status == ("success" if accepted else "error")
    assert result.completion_gate["passed"] is accepted
    if not accepted:
        assert "goal_missing:" + goal["id"] in result.completion_gate["reasons"]


def test_prompt_projects_reviewed_constraints_without_source_credentials():
    task = approved_task(dict(id="report", kind="file", format="xlsx", fresh=True,
                              sources=["private/source?token=SECRET"], revision="PRIVATE_REV"))
    agent = ScheduledTaskAgent(MagicMock(), task)
    messages = agent._build_light_context(task["plan_snapshot"]["output_contract"])
    body = messages[-1]["content"]
    assert all(label in body for label in ("本次生成文件", "指定来源1项", "xlsx", "须匹配指定版本"))
    assert all(value not in body for value in ("SECRET", "PRIVATE_REV", "private/source"))
    assert "进度查询只读" in messages[0]["content"]


async def test_permitted_empty_result_has_visible_notice():
    task = approved_task(dict(id="records", kind="result", allow_empty=True))
    executor = FakeToolExecutor(results={"code_execute": AgentResult(status="empty", summary="无记录")})
    with (patch("services.adapters.factory.create_chat_adapter", return_value=adapter()),
          patch("services.agent.tool_executor.ToolExecutor", return_value=executor)):
        result = await ScheduledTaskAgent(MagicMock(), task).execute()
    assert result.status == "success"
    assert result.completion_gate["coverage"]["empty_tools"] == ["code_execute"]
    assert result.text.startswith("【空结果】") and result.summary.startswith("【空结果】")
