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
