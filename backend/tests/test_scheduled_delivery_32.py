"""Approval and exact output evidence decide scheduled delivery."""
from types import SimpleNamespace

import pytest

from services.scheduler.scheduled_task_workflow import completion_gate, validate_plan
from tests.test_scheduled_goals_31 import compile_plan, target, receipt, proof


def gate(pair, *rows, text="结果", synthesis=True):
    result = SimpleNamespace(text=text, is_llm_synthesis=synthesis, tool_outcomes=rows)
    return completion_gate(result=result, policy=pair[1], plan_snapshot=pair[0])


@pytest.mark.parametrize("phrase", ["已生成日报.xlsx", "下载文件", "查询结果为空"])
def test_old_prose_never_attests_new_file(phrase):
    pair = validate_plan(dict(objective="生成最新日报.xlsx",
                              steps=[dict(id="one", tools=["code_execute"], required=False)],
                              output_contract={"required_evidence": ["本次实际生成的日报.xlsx"]}),
                         available_tools={"code_execute"}, timeout_sec=120)
    for rows in ([], [receipt(tool_name="code_execute")]):
        decision = gate(pair, *rows, text=phrase)
        assert not decision["passed"] and "unverified_required_evidence" in decision["reasons"]


def test_method_and_workbook_require_separate_proof():
    pair = compile_plan(target(kind="file", format="xlsx", sources=[]), required=True)
    assert not gate(pair, receipt())["passed"]
    old = receipt(proof(kind="file", fresh=False, format="xlsx"))
    assert not gate(pair, old)["passed"]
    current = receipt(proof(kind="file", fresh=True, format="xlsx"))
    assert gate(pair, current)["passed"]
    assert not gate(pair, dict(current, tool_name="other"))["passed"]


@pytest.mark.parametrize("allow", [False, True])
def test_partial_approval_preserves_explanation_and_protected_requirements(allow):
    pair = compile_plan(target(), dict(id="more", kind="result", minimum=2), allow_partial=allow)
    decision = gate(pair, receipt(proof()))
    assert decision["passed"] is allow
    assert decision["coverage"]["status"] == "partial"
    assert decision["coverage"]["reasons"] == ["goal_missing:more"]
    for other in (target("b"), dict(id="new", kind="file"), dict(id="fresh", kind="result", fresh=True)):
        protected = compile_plan(target(), other, allow_partial=allow)
        assert not gate(protected, receipt(proof()))["passed"]


def test_builtin_cannot_substitute_for_local_method():
    event = receipt(proof(), origin="builtin", attempt_id="id", attempt_verified=True,
                    dispatch="hosted", status="completed", sources=["a"])
    assert gate(compile_plan(target(allow_builtin=True)), event)["passed"]
    required = compile_plan(target(allow_builtin=True), required=True)
    assert not gate(required, event)["passed"]
    assert not gate(required, event, dict(tool_name="web_search", status="success"))["passed"]


def test_missing_plan_and_synthesis_are_never_assumed():
    plan, policy = compile_plan(target())
    assert not gate((None, policy), receipt(proof()))["passed"]
    assert not gate((plan, policy), receipt(proof()), synthesis="true")["passed"]


@pytest.mark.parametrize("phrase", ["查询结果为空", "没有查到相关记录"])
def test_legacy_required_method_needs_a_business_result_regardless_of_wording(phrase):
    pair = validate_plan(dict(objective="必查", steps=[dict(id="s", tools=["web_search"], required=True)]),
                         available_tools={"web_search"}, timeout_sec=120)
    for event in (dict(tool_name="web_search", status="success"), receipt(business_status="empty")):
        decision = gate(pair, event, text=phrase)
        assert not decision["passed"] and not decision["successful_tools"]
        assert "required_tools_missing:web_search" in decision["reasons"]
    assert gate(pair, receipt(), text=phrase)["passed"]


def test_approved_empty_query_is_explicit():
    pair = compile_plan(dict(id="query", kind="result", allow_empty=True), required=True)
    decision = gate(pair, receipt(business_status="empty"))
    assert decision["passed"] and decision["coverage"]["empty_tools"] == ["web_search"]


@pytest.mark.parametrize("scenario,passed", [
    ("both", True), ("reverse", True), ("duplicate", False), ("lost_source", False),
    ("empty", True), ("fault", False), ("prose", True), ("prose_only", False),
])
async def test_daily_summary_preflight_and_run_share_source_requirements(scenario, passed):
    import json
    from unittest.mock import AsyncMock, Mock, patch

    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    from services.agent.web_search.contracts import SearchProviderError, SearchResponse, SearchSource
    from services.scheduler.task_executor import ScheduledTaskExecutor
    from tests.test_scheduled_task_agent_integration import FakeAdapter, make_task
    from tests.tool_runtime_support import IdentityDB

    urls = {"a": "https://a.example.com/news", "b": "https://b.example.com/news"}
    goals = [dict(id=k, kind="source", sources=[url]) for k, url in urls.items()]
    queries = ["a", "b"]
    required = True
    if scenario == "reverse":
        queries.reverse()
    elif scenario in {"empty", "fault"}:
        goals = [dict(id="records", kind="result", allow_empty=True)]
        queries = ["a"]
    elif scenario in {"prose", "prose_only"}:
        queries = []
        if scenario == "prose":
            goals = [dict(id="brief", kind="text")]
            required = False
    plan, policy = compile_plan(*goals, required=required)
    task = make_task(execution_policy=policy.as_dict(), plan_snapshot=plan, execution_id="run-40",
                     prompt="按已批准的日报约定汇总", last_summary="甲乙均已核实")
    turns = [{"tool_calls": [dict(id=f"call-{q}", name="web_search", args=json.dumps({"query": q}))]}
             for q in queries] + [{"text": "日报已汇总"}]

    async def provider(query, **kwargs):
        if scenario == "fault":
            raise SearchProviderError("upstream unavailable")
        if scenario == "empty":
            return SearchResponse("", status="empty")
        url = urls["a" if scenario == "duplicate" else query]
        sources = () if scenario == "lost_source" and query == "b" else (SearchSource(query, url),)
        return SearchResponse("日报内容", sources)

    db = IdentityDB(task["user_id"], task["org_id"])
    events, runs = Mock(), Mock()
    read = db.table
    db.table = lambda name: {"scheduled_task_execution_events": events,
                             "scheduled_task_runs": runs}.get(name) or read(name)
    runner = ScheduledTaskExecutor(db)
    runner._create_run = AsyncMock(return_value=task["execution_id"])
    for method in ("_push_ws_event", "_on_success", "_on_failure", "_save_result_message", "_push_web_result"):
        setattr(runner, method, AsyncMock())
    with (patch("services.adapters.factory.create_chat_adapter", side_effect=[FakeAdapter(turns), FakeAdapter(turns)]),
          patch("services.agent.web_search.service.search_web", side_effect=provider) as search,
          patch("services.credit_service.CreditService") as credits):
        trial = await ScheduledTaskAgent(db, dict(task, execution_id="trial-40"), execution_mode="preflight").execute()
        assert [c.args[0] for c in search.await_args_list] == queries, trial.error_message
        search.reset_mock()
        await runner.execute(json.loads(json.dumps(task)))
        assert [c.args[0] for c in search.await_args_list] == queries
    runs.update.return_value.eq.assert_called_once_with("id", task["execution_id"])
    decision = runs.update.call_args.args[0]["completion_gate"]
    assert decision == trial.completion_gate
    assert decision["passed"] is passed
    trace = events.insert.call_args.args[0]
    assert {(e["execution_id"], e["task_id"]) for e in trace} == {("run-40", task["id"])}
    assert trace[-1]["metadata"] == decision
    if scenario in {"duplicate", "lost_source"}:
        assert decision["reasons"] == ["goal_missing:b"]
    if scenario in {"empty", "fault"}:
        assert decision["coverage"]["empty_tools"] == (["web_search"] if passed else [])
    lock = credits.return_value.credit_lock.return_value.__aenter__.return_value
    assert lock.set_actual.call_count == runner._on_success.await_count == int(passed)
    assert runner._save_result_message.await_count == runner._push_web_result.await_count == int(passed)
    assert runner._on_failure.await_count == int(not passed)
