"""Real local kernel and tool entry points with isolated identity and handler adapters."""
from tests.test_tool_production_integration import setup, loop_for, tc, invoke, ChatHarness
from tests.tool_runtime_support import MockHandlerExecutor
from tests.test_kernel_manager import km, temp_dirs
from services.agent.agent_result import AgentResult
import pytest


@pytest.mark.parametrize("entry", ["scheduled", "chat"])
async def test_kernel_reads_current_state(setup, monkeypatch, km, temp_dirs, entry):
    scheduled = entry == "scheduled"
    options = dict(execution_mode="scheduled", tool_entrypoint="model", allowed_tool_names={"code_execute"},
                   tool_policy_snapshot={"version": 1, "allowed_tools": ["code_execute"]}) if scheduled else {}
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1", permission_mode="auto", **options)
    loop, context = loop_for(executor)
    chat = ChatHarness(executor.db)
    # Fresh snapshot virtualenvs can take over 10s to import worker dependencies.
    monkeypatch.setattr(km, "READY_TIMEOUT", 90.0)
    assert await km.get_or_create("c1", *temp_dirs())

    async def execute(name, args):
        status, stdout, _ = await km.execute("c1", args["code"], 10)
        assert status == "ok"
        return AgentResult(stdout.strip())

    executor.handler.side_effect = execute
    values = []
    for i, code in enumerate(("x=1; print(x)", "print(x)", "x=2; print(x)", "print(x)")):
        call = tc("code_execute", {"code": code, "description": "查看变量"}, str(i))
        if scheduled:
            await loop._execute_tools([call], context.selected_tools, "", context)
            values.append(context.messages[-1]["content"])
        else:
            result, = await invoke("chat", executor, [call], monkeypatch, chat)
            values.append(result.raw.summary)
    if scheduled:
        assert executor.db.reads == ["organizations", "org_members"] * 4
    assert values == ["1", "1", "2", "2"]
    assert executor.handler.await_count == 4
