"""Cross-entry invariants for business facts, recovery guidance and domain ownership."""
import pytest

from services.agent.agent_result import AgentResult
from services.handlers.chat.catalog_recovery import _stage
from services.tools import build_legacy_catalog
from services.tools.definitions.recovery import recovery_guide
from tests.test_tool_result_persistence_06 import envelope


@pytest.mark.parametrize("meta, expected", [
    (dict(submission_state="not_dispatched"), "not_dispatched"),
    (dict(submission_state="not_dispatched", task_id="private"), "uncertain"),
    (dict(submission_state="not_submitted", accepted=True), "uncertain"),
    (dict(submission_state="not_accepted", accepted=False, completed=True), "uncertain"),
    (dict(submission_state="not_accepted", accepted=False, message_id="private"), "uncertain"),
    (dict(submission_state="submitted"), "submitted"),
    (dict(submission_state="outcome_unknown"), "outcome_unknown"),
])
def test_business_evidence_agrees_with_recovery(meta, expected):
    result, _ = envelope(AgentResult("fixture", status="error", metadata={
        "public_error_code": "TOOL_EXECUTION_FAILED", **meta,
    }))
    code = result.recovery_code
    page = recovery_guide(dict(tool="generate_image", status="ready"), code,
                          dict(submission_state=_stage(result), code=code, handler_started=True, business_stage=True))
    assert page["submission_state"] == result.business_facts()["submission_state"] == expected
    assert "private" not in str(page)
    if expected == "uncertain":
        assert result.outcome == expected
        assert "不要重复" in page["guidance"]


def test_targets_are_comparison_only_and_domain_specific():
    catalog = build_legacy_catalog()
    task, read = catalog.require("manage_scheduled_task"), catalog.require("web_search")
    args = dict(action="pause", task_id="abcd1234")
    assert task.operation_target(args) == ({"action": "pause"}, "abcd1234")
    assert task.targets_overlap("abcd", "abcd1234")
    assert not task.targets_overlap("abcd", "abce")
    assert task.operation_target(dict(args, task_name="ambiguous")) is None
    assert task.operation_target({"action": "list"}) is None
    assert read.operation_target(args) is None
    assert read.targets_overlap("abcd", "abce")


@pytest.mark.parametrize("left,right,overlap", [
    ("C", "E", False), ("C", "folder/C", True), ("a/C", "b/C", False),
    ("A", "Ａ", True), ("É", "e\u0301", True), ("C", "CC", False),
    ("../C", "E", True), ("./C", "E", True), ("/C", "E", True),
    ("C\\D", "E", True), ("C//D", "E", True), ("", "E", True),
])
def test_restore_uses_exact_or_slash_delimited_suffix(left, right, overlap):
    spec = build_legacy_catalog().require("restore_file")
    a, b = (spec.operation_target(dict(filename=name))[1] for name in (left, right))
    assert spec.targets_overlap(a, b) is overlap
    assert spec.pending_targets_overlap(b, a) is overlap


def test_deletion_record_distinct_from_destination():
    spec = build_legacy_catalog().require("restore_file")
    first = spec.operation_target(dict(record_id=44))[1]
    other = spec.operation_target(dict(record_id=45))[1]
    assert spec.operation_target(dict(record_id=44, filename="old"))[1] == first
    assert not spec.targets_overlap(first, other)
    assert spec.pending_targets_overlap(first, other)
    for args in [dict(filename="old"), dict(record_id=True), dict(record_id=-1), dict(record_id=2**64)]:
        assert spec.targets_overlap(first, spec.operation_target(args)[1])


def test_action_classification_requires_fresh_task_list_only():
    from services.tools import ToolPolicy
    from tests.test_catalog_usage_24 import actor

    catalog = build_legacy_catalog()
    policy = ToolPolicy(catalog)
    read = policy.decide("manage_scheduled_task", actor(), {"action": "list"})
    assert read.outcome == "allow" and read.operation == "read" and not read.cacheable
    assert policy.decide("file_search", actor(), {"keyword": "test"}).cacheable
    assert catalog.require("manage_scheduled_task").cacheable_for("proposal")


def test_legacy_uncertainty_never_becomes_a_negative_receipt():
    from dataclasses import replace
    from tests.test_tool_result_persistence_06 import restore
    from services.tools.result_payload import encode_result

    result, binding = envelope(AgentResult("unknown", status="error", metadata={"submission_state": "uncertain"}))
    replay = restore(encode_result(result), binding)
    assert replay.outcome == "uncertain"
    conflict = replace(replay, execution=replace(replay.execution, status="not_started", handler_started=False))
    assert conflict.outcome == _stage(conflict) == "uncertain"


def test_catalog_projection_follows_new_domain_and_live_lookup():
    from dataclasses import dataclass
    from types import SimpleNamespace as NS
    from uuid import uuid4
    from services.handlers.chat.catalog_recovery import lookup_proof
    from services.handlers.chat.content_tools import READ
    from services.handlers.chat.discovery import definition_version, offer_status
    from services.tools import ToolRegistry
    from services.tools.spec import ToolSpec
    from tests.test_catalog_usage_24 import actor, lookup

    @dataclass(frozen=True, kw_only=True)
    class OtherSpec(ToolSpec):
        requires_saved_revision = True
        lookup_field = "other_status"
        lookup_guidance = "other lookup"

        def describe_usage(self, context, actions, parameters=None):
            return "other guide"

    original = build_legacy_catalog().require("web_search")
    spec = OtherSpec(**vars(original))
    registry = ToolRegistry([spec])
    assert definition_version(original) != definition_version(spec)
    assert offer_status(spec, {}, set(), True) == "prerequisite"
    assert lookup(registry, spec.name, offers={})["description"] == "other guide"
    assert not lookup(registry, spec.name, offers={}, blocked={spec.name})["ok"]
    ctx = actor(task_id="task")
    operation = NS(tool_name=spec.name, invocation_id="call", owner_task_id="task", receipt_ref="task:" + str(uuid4()))
    state = NS(conversation_id=ctx.conversation_id, org_id=ctx.org_id, actor_user_id=ctx.actor_user_id,
               operations=[operation])
    runtime = NS(task_id="task", task_execution_state=state)
    offers = {READ: {"parameters": {"properties": {"other_status": {}}}}}
    proof = lookup_proof(spec, runtime, ctx, "call", offers)
    assert proof and not lookup_proof(original, runtime, ctx, "call", offers)
    operation.receipt_ref = "task:" + str(uuid4())
    assert proof != lookup_proof(spec, runtime, ctx, "call", offers)
    state.operations.append(operation)
    assert not lookup_proof(spec, runtime, ctx, "call", offers)
