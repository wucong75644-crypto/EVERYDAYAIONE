"""Frozen targets, provenance and quantity through both scheduled plan formats."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from services.agent.scheduled_evidence import source_key
from services.scheduler.scheduled_evidence import approved_contract, evidence_coverage
from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeSetService
from services.scheduler.scheduled_task_workflow import ScheduledExecutionPolicy, validate_plan


def compile_plan(*goals, required=False, count=1, **settings):
    steps = [dict(id=f"s{i}", tools=["web_search"], required=required) for i in range(count)]
    return validate_plan(dict(objective="查证", steps=steps,
                              output_contract={"goals": list(goals), **settings}),
                         available_tools={"web_search"}, timeout_sec=120)


def target(name="a", **kwargs):
    return {"id": name, "kind": "source", "sources": [name], **kwargs}


def proof(name="a", **kwargs):
    return {"source": source_key(name), "identity": name, "kind": "source", **kwargs}


def receipt(*items, **kwargs):
    return dict({"origin": "local", "dispatch": "started", "business_status": "success",
                 "status": "success", "tool_name": "web_search", "coverage": "complete",
                 "evidence": list(items)}, **kwargs)


def assess(pair, *outcomes):
    result = SimpleNamespace(text="查证完成", is_llm_synthesis=True, tool_outcomes=outcomes)
    return evidence_coverage(plan_snapshot=pair[0], policy=pair[1], result=result)


def test_two_goals_one_read_repeated_same_source_and_unrelated_text():
    pair = compile_plan(target(), target("b"), required=True, count=2)
    assert assess(pair, receipt(proof(), proof("b")))["status"] == "complete"
    partial = assess(pair, receipt(proof()), receipt(proof(identity="alias")))
    assert partial["status"] == "partial" and partial["goals"][1]["missing_sources"] == 1
    assert partial["goals"][0]["matched"] == 1 and "goal_missing:b" in partial["reasons"]
    text = compile_plan(dict(id="text", kind="text"), required=True, count=2)
    assert "step_coverage_unverified" in assess(text, receipt(proof()))["reasons"]


@pytest.mark.parametrize("kind", ["text", "source", "result"])
def test_indistinguishable_goals_need_real_discriminator(kind):
    with pytest.raises(ValueError):
        compile_plan(dict(id="a", kind=kind), dict(id="b", kind=kind))


def test_multi_source_and_quantity_are_independent():
    item = target(sources=["a", "b"])
    assert assess(compile_plan(item), receipt(proof()))["status"] == "partial"
    assert assess(compile_plan(dict(item, source_mode="any")), receipt(proof()))["status"] == "complete"
    pair = compile_plan(target(sources=[], minimum=2))
    assert assess(pair, receipt(proof(), proof(identity="different")))["status"] == "partial"
    assert assess(pair, receipt(proof(), proof("b")))["status"] == "complete"


@pytest.mark.parametrize("damage", ["revision", "period", "wrong_source", "replay", "cached", "partial",
                                    "truncated", "has_more", "unstarted", "tool", "stale", "error"])
@pytest.mark.parametrize("kind", ["read", "source"])
def test_read_requires_approved_version_period_and_complete_dispatch(damage, kind):
    pair = compile_plan(target(kind=kind, fresh=True, revision="v1", period="2026-10"))
    row = receipt(proof(kind="read", revision="v1", period="2026-10", fresh=True))
    assert assess(pair, row)["status"] == "complete"
    if damage in ("revision", "period"):
        row["evidence"][0][damage] = "wrong"
    elif damage == "wrong_source":
        row["evidence"][0]["source"] = source_key("wrong")
    elif damage == "stale":
        row["evidence"][0]["fresh"] = False
    elif damage in ("truncated", "has_more"):
        row[damage] = True
    else:
        row.update(dict(replay=dict(dispatch="replayed"), cached=dict(dispatch="cached"),
                        partial=dict(coverage="partial"), unstarted=dict(dispatch="not_started"),
                        error=dict(business_status="error"), tool=dict(tool_name="other"))[damage])
    assert assess(pair, row)["status"] == "missing"


def test_builtin_requires_verified_attempt_and_approved_alternative():
    event = receipt(proof(), origin="builtin", attempt_verified=True, status="completed",
                    sources=["a"], attempt_id="attempt", dispatch="hosted", coverage="unknown")
    assert assess(compile_plan(target()), event)["status"] == "missing"
    pair = compile_plan(target(allow_builtin=True))
    assert assess(pair, event)["status"] == "complete"
    for changes in ({"attempt_verified": False}, {"attempt_id": None}, {"sources": []},
                    {"evidence": []}, {"status": "failed"}):
        assert assess(pair, dict(event, **changes))["status"] == "missing"


@pytest.mark.parametrize("field", ["fresh", "allow_empty", "allow_builtin", "allow_partial"])
@pytest.mark.parametrize("invalid", [None, "false", 0, 1])
def test_approval_conditions_require_actual_boolean(field, invalid):
    option = {field: invalid}
    with pytest.raises(ValueError):
        if field == "allow_partial":
            compile_plan(target(), **option)
        else:
            compile_plan(target(**option))


@pytest.mark.parametrize("nested", [True, False])
async def test_approved_goals_survive_release_and_clock_only_update(nested):
    service = ScheduledTaskChangeSetService(Mock(), user_id="u", org_id="o")
    plan, policy = compile_plan(target(), target("b"))
    with patch("services.scheduler.scheduled_task_workflow.create_plan",
               AsyncMock(return_value=(plan, policy))) as planner:
        item = await service._build_release("create", {}, {})
        base = dict(execution_policy=dict(item.tool_policy), plan_snapshot=item.as_dict() if nested else plan)
        changed = await service._build_release("update", {"cron_expr": "0 8 * * *"}, {}, base=base)
        planner.assert_awaited_once()
    policy = ScheduledExecutionPolicy.from_dict(changed.tool_policy, timeout_sec=120)
    assert approved_contract(changed.as_dict(), policy) == plan["output_contract"]
    for key in ("goals", "allow_partial", "evidence_version"):
        broken = deepcopy(changed.as_dict())
        del broken["candidate"]["output_contract"][key]
        with pytest.raises(ValueError, match="scheduled_goal_snapshot_invalid"):
            approved_contract(broken, policy)
    with pytest.raises(ValueError, match="scheduled_goal_snapshot_invalid"):
        approved_contract({}, policy)


def test_current_workbook_requires_attested_file_not_text_audit_or_cache():
    pair = compile_plan(target(kind="file", sources=[], format="xlsx"))
    current = proof(kind="file", format="xlsx", fresh=True)
    assert assess(pair, receipt(current))["status"] == "complete"
    for row in (receipt(), receipt(proof()), receipt(dict(current, format="csv")),
                receipt(dict(current, fresh=False)), receipt(current, dispatch="cached"),
                receipt(current, dispatch="replayed"), receipt(current, business_status="waiting")):
        assert assess(pair, row)["status"] == "missing"


def test_raw_target_may_not_remove_or_expand_bound_conditions():
    plan, policy = compile_plan(target())
    for change in (dict(goals=[]), dict(allow_partial=True), dict(allow_empty_result=True)):
        changed = deepcopy(plan)
        changed["output_contract"].update(change)
        with pytest.raises(ValueError, match="scheduled_goal_snapshot_invalid"):
            approved_contract(changed, policy)
    with pytest.raises(ValueError):
        compile_plan(target(tools=["not_approved"]))
    with pytest.raises(ValueError):
        compile_plan(target(kind="file", allow_builtin=True))


@pytest.mark.parametrize("required", [False, True])
def test_read_covers_location_and_content_but_locator_does_not_cover_read(required):
    pair = compile_plan(target(), dict(target(kind="read"), id="content"), required=required, count=2)
    assert assess(pair, receipt(proof(kind="read")))["status"] == "complete"
    assert "goal_missing:content" in assess(pair, receipt(proof()))["reasons"]


@pytest.mark.parametrize("kind", ["source", "read"])
def test_observed_version_and_period_count_once_across_aliases(kind):
    general = target(kind=kind)
    specific = dict(general, id="specific", revision="v1", period="2026-10")
    pair = compile_plan(general, specific, count=2, required=True)
    item = proof(kind="read", revision="v1", period="2026-10")
    row = receipt(item, dict(item, identity="alias"))
    assert assess(pair, row)["reasons"] == ["step_coverage_unverified"]
    assert assess(pair, row, receipt(dict(item, revision="v2")))["status"] == "complete"
    quantity = compile_plan(dict(general, minimum=2))
    assert assess(quantity, row)["goals"][0]["matched"] == 1
