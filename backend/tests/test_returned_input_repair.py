"""A handler return and a submitted business operation are different facts."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from services.handlers.chat import tool_argument_repairs as repair
from services.sandbox.executor import SandboxExecutor
from services.tools import ToolCall, ToolPolicy, build_legacy_catalog
from services.tools.result import ToolResult
from tests.test_tool_policy import context


@pytest.mark.asyncio
async def test_invalid_code_shares_budget_without_replaying_or_charging_uncertain_calls():
    registry = build_legacy_catalog()
    name = "code_execute"
    ctx = context()
    args = {"code": "print(", "description": "统计"}
    call = {"id": ctx.call_id, "name": name}
    decision = ToolPolicy(registry).decide(name, ctx, args)
    raw = await SandboxExecutor().execute(**args)

    def wrap(value):
        return ToolResult.wrap(value, call=ToolCall(ctx.call_id, name, args),
                               context=ctx, decision=decision)

    result = wrap(raw)
    assert result.outcome == "not_dispatched"
    assert {"type": "text", "text": "[TOOL_ARGUMENTS_INVALID outcome=not_dispatched]"} in result.model_content("chat")
    runtime = SimpleNamespace(turn_id="turn", checkpoint_base={})
    request = SimpleNamespace()

    def record(value, item=call):
        return repair.Batch.returned(runtime, request, [item], [(item, value, True, "")], registry, {})

    assert not record(result, dict(call, id="other"))
    for flag in ("cached", "replayed", "cancelled"):
        assert not record(replace(result, execution=replace(result.execution, **{flag: True})))
    for conflicting in (dict(accepted=True), dict(submission_state="uncertain"),
                        dict(submission_state="failed"), dict(retryable=False)):
        assert not record(wrap(replace(raw, metadata={**raw.metadata, **conflicting})))
    for i in range(repair.LIMIT):
        batch = record(result)
        assert batch.state.stopped == (i == repair.LIMIT - 1)
        assert repair.remaining(runtime, request, name) == repair.LIMIT - 1 - i
    assert batch.state.reason is None
    assert result.outcome == "not_dispatched"
