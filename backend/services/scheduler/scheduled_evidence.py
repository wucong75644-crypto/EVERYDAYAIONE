"""Approved delivery requirements and coverage from the current scheduled run."""
from __future__ import annotations

from collections import Counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class DeliveryGoal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=80, pattern=r'^[\w.-]+$')
    kind: Literal["result", "source", "read", "file", "text"]
    tools: list[str] = Field(default_factory=list, max_length=100)
    sources: list[str] = Field(default_factory=list, max_length=100)
    source_mode: Literal["all", "any"] = "all"
    minimum: int = Field(default=1, ge=1, le=100)
    revision: str | None = Field(default=None, min_length=1, max_length=256)
    period: str | None = Field(default=None, min_length=1, max_length=128)
    format: str | None = Field(default=None, min_length=1, max_length=64)
    allow_empty: bool = False
    allow_builtin: bool = False
    fresh: bool = False


def compile_contract(contract, allowed):
    """Only validated delivery constraints enter the original plan snapshot."""
    labels = contract.get("required_evidence", [])
    if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
        raise ValueError("output_contract.required_evidence 必须是非空字符串数组或空数组")
    output = {"allow_empty_result": contract.get("allow_empty_result", False),
              "required_evidence": list(labels)}
    if not {"goals", "allow_partial", "evidence_version"}.intersection(contract):
        return output
    version = contract.get("evidence_version", 1)
    partial = contract.get("allow_partial", False)
    raw = contract.get("goals")
    if (type(version) is not int or version != 1 or type(partial) is not bool
            or not isinstance(raw, list) or not 1 <= len(raw) <= 100):
        raise ValueError("output_contract 目标、版本或部分交付条件无效")
    goals = {}
    for index, item in enumerate(raw, 1):
        try:
            goal = DeliveryGoal.model_validate(item)
        except ValidationError:
            raise ValueError(f"第 {index} 项交付目标格式无效") from None
        if (goal.id in goals or not set(goal.tools) <= allowed
                or any(not s.strip() or len(s) > 2048 for s in goal.sources)
                or len(set(goal.sources)) != len(goal.sources)
                or (goal.allow_builtin and goal.kind != "source")
                or (goal.format and goal.kind != "file")
                or (goal.allow_empty and goal.kind in {"text", "file"})
                or (goal.kind == "text" and (goal.tools or goal.sources or goal.period
                                              or goal.revision or goal.minimum != 1 or goal.fresh))):
            raise ValueError(f"第 {index} 项目标重复、超出授权或条件冲突")
        for prior in goals.values():
            if (prior["kind"] == goal.kind
                    # Text proof is the same final synthesis, even with no tool scope.
                    and (goal.kind == "text" or set(prior["tools"] or allowed).intersection(goal.tools or allowed))
                    and set(prior["sources"]) == set(goal.sources)
                    and all(prior.get(k) == getattr(goal, k) for k in ("period", "revision", "format"))):
                raise ValueError("相同目标请按不同来源、期间、版本或数量区分")
        goals[goal.id] = goal.model_dump(exclude_none=True)
    return dict(output, evidence_version=1, goals=list(goals.values()), allow_partial=partial)


def text_only_contract(contract):
    """Only a compiled, explicit text target can justify a zero-tool plan."""
    if not isinstance(contract, dict) or not contract.get("goals"):
        return False
    try:
        compiled = compile_contract(contract, set())
    except ValueError:
        return False
    goals = compiled["goals"]
    return (compiled == contract and all(goal["kind"] == "text" for goal in goals)
            and type(compiled["allow_empty_result"]) is bool
            and set(compiled["required_evidence"]) <= {goal["id"] for goal in goals})


def evidence_hash(candidate):
    """Bind the decision inputs across flat drafts and Planner release serialization."""
    from services.scheduler.scheduled_task_workflow import stable_json_hash
    pins = (candidate.get("input_contract") or {}).get("managed_capabilities")
    return stable_json_hash({
        **({"managed_capabilities": pins} if pins else {}),
        "output_contract": candidate["output_contract"],
        "steps": [{k: step[k] for k in ("id", "intent", "required", "tools", "verify")}
                  for step in candidate["steps"]],
        "tools": sorted(candidate["candidate_tools"]),
    })


def approved_contract(plan_snapshot, policy):
    """A deleted or incompatible goal set must never turn into a text-only task."""
    from services.planner import required_tools_for_steps

    snapshot = {} if plan_snapshot is None else plan_snapshot
    try:
        plan = snapshot.get("candidate", snapshot)
        pins = (plan.get("input_contract") or {}).get("managed_capabilities", {})
        if (pins != dict(policy.managed_capabilities)
                or snapshot.get("tool_policy", {}).get("managed_capabilities", pins) != pins):
            raise ValueError
        contract = plan.get("output_contract", {})
        if not isinstance(contract, dict):
            raise ValueError
        if not policy.allowed_tools:
            if (not policy.evidence_hash or not text_only_contract(contract)
                    or not plan["steps"] or any(s["tools"] != [] for s in plan["steps"])
                    or plan["candidate_tools"] != []):
                raise ValueError
            if "candidate" in snapshot:
                bound = snapshot["tool_policy"]
                if (bound["allowed_tools"] != [] or bound["required_tools"] != []
                        or bound["evidence_hash"] != policy.evidence_hash):
                    raise ValueError
        if (not policy.evidence_hash and not snapshot.get("tool_policy", {}).get("evidence_hash")
                and not {"goals", "allow_partial", "evidence_version"}.intersection(contract)):
            return contract
        if (contract.get("allow_empty_result") is policy.allow_empty_result
                and snapshot.get("tool_policy", {}).get("evidence_hash", policy.evidence_hash) == policy.evidence_hash
                and compile_contract(contract, policy.allowed_tools) == contract
                and all(type(step["required"]) is bool for step in plan["steps"])
                and required_tools_for_steps(plan["steps"]) == policy.required_tools
                and set(plan["candidate_tools"]) == policy.allowed_tools
                and evidence_hash(plan) == policy.evidence_hash):
            return contract
    except (TypeError, ValueError, KeyError, AttributeError):
        pass
    raise ValueError("scheduled_goal_snapshot_invalid")


def local_success(row, *, allow_empty=False):
    return (row.get("origin", "local") == "local" and row.get("status") == "success"
            and row.get("dispatch") in ("started", "cached", "replayed")
            and row.get("coverage") != "partial" and row.get("has_more") is not True
            and row.get("truncated") is not True
            and (row.get("business_status") == "success"
                 or (allow_empty and row.get("business_status") == "empty")))


def _proofs(goal, outcomes, allowed):
    for row in outcomes:
        builtin = row.get("origin") == "builtin"
        if builtin:
            if not (goal["allow_builtin"] and row.get("attempt_verified") is True
                    and row.get("dispatch") == "hosted"
                    and row.get("attempt_id") and row.get("status") == "completed"
                    and row.get("business_status") == "success" and row.get("sources")):
                continue
        elif (row.get("tool_name") not in allowed
              or goal["tools"] and row["tool_name"] not in goal["tools"]
              or not local_success(row, allow_empty=goal["allow_empty"])):
            continue
        if (goal["fresh"] or goal["kind"] == "file") and not builtin and row["dispatch"] != "started":
            continue
        # A single unrestricted business result needs no extra source or quantity proof.
        if (goal["kind"] == "result" and goal["minimum"] == 1 and not goal["sources"]
                and not any(goal.get(k) for k in ("period", "revision", "fresh"))):
            yield "result", None, row["tool_name"], None, row
            continue
        for item in row.get("evidence") or ():
            if not isinstance(item, dict) or not isinstance(item.get("identity"), str) or not item["identity"]:
                continue
            # A complete read proves where the content came from. A locator
            # alone never establishes that the content was read.
            if (goal["kind"] != "result" and item.get("kind") != goal["kind"]
                    and not (goal["kind"] == "source" and item.get("kind") == "read")):
                continue
            if any(item.get(k) != goal[k] for k in ("period", "revision", "format") if k in goal):
                continue
            if (goal["fresh"] or goal["kind"] == "file") and item.get("fresh") is not True:
                continue
            source = item.get("source")
            if not isinstance(source, str) or not source:
                continue
            if builtin:
                from services.agent.scheduled_evidence import source_key
                if not any(isinstance(s, str) and source_key(s) == source for s in row["sources"]):
                    continue
            # Different references to the same origin are only one source.
            identity = source if goal["kind"] in ("source", "read") else item["identity"]
            yield identity, source, None if builtin else row["tool_name"], item, row


def _measure(goal, result, allowed, method_proofs, matched_reads):
    from services.agent.scheduled_evidence import source_key
    required = {source_key(s) for s in goal["sources"]}
    seen, identities = set(), set()
    if goal["kind"] == "text":
        if getattr(result, "is_llm_synthesis", False) is True and (result.text or "").strip():
            identities.add("text")
    else:
        for identity, source, tool, item, row in _proofs(goal, getattr(result, "tool_outcomes", ()) or (), allowed):
            if required and source not in required:
                continue
            seen.add(source)
            identities.add(identity)
            if tool and source:
                # Keep the exact matched item, never other evidence on the same call.
                if (matched_reads is not None and goal["kind"] in ("source", "read")
                        and item.get("kind") == "read" and item.get("metrics")):
                    matched_reads.append((row, item))
                observed = (source, item.get("period"), item.get("revision"))
                method_proofs.setdefault(tool, {}).setdefault(observed, set()).add(goal["kind"])
    missing = len(required - seen) if goal["source_mode"] == "all" else int(bool(required) and not seen)
    matched = len(identities)
    complete = not missing and matched >= goal["minimum"]
    return dict(id=goal["id"], kind=goal["kind"], minimum=goal["minimum"], matched=matched,
                missing_sources=missing, status="complete" if complete else "partial" if matched else "missing")


def evidence_coverage(*, result, policy, plan_snapshot):
    """Publish counts and missing goal IDs only. Never project private source locators."""
    contract = approved_contract(plan_snapshot, policy)
    return evaluate_coverage(contract, plan_snapshot, policy, result)


def evaluate_coverage(contract, plan_snapshot, policy, result, *, matched_reads=None):
    goals = contract.get("goals", [])
    method_proofs = {}
    details = [_measure(goal, result, policy.allowed_tools, method_proofs, matched_reads) for goal in goals]
    reasons = ["goal_missing:" + d["id"] for d in details if d["status"] != "complete"]
    # Prose has no trusted binding. Reading it as executable constraints would
    # silently change the user's approval. Keep the existing snapshot readable.
    ids = {goal["id"] for goal in goals}
    if any(label not in ids for label in contract.get("required_evidence", [])):
        reasons.append("unverified_required_evidence")
    snapshot = plan_snapshot or {}
    steps = snapshot.get("candidate", snapshot).get("steps", [])
    counts = Counter(tool for step in steps if step.get("required", True) is True
                     for tool in set(step.get("tools", ())))
    # Count observed objects once, except when both locating and reading
    # the same object are independently required by the approved plan.
    def verified_steps(tool):
        return sum(2 if {"source", "read"} <= kinds else 1
                   for kinds in method_proofs.get(tool, {}).values())

    if any(count > 1 and verified_steps(tool) < count for tool, count in counts.items()):
        reasons.append("step_coverage_unverified")
    status = "complete" if not reasons else "partial" if any(d["matched"] for d in details) else "missing"
    # Partial delivery can expose independently completed results. It cannot
    # waive a promised artifact, fixed source or current-period observation.
    partial = (status == "partial" and contract.get("allow_partial") is True
               and any(d["status"] == "complete" for d in details)
               and all(r.startswith("goal_missing:") for r in reasons)
               and all(g["kind"] == "result" and not g["sources"] and not g["fresh"]
                       and not g.get("period") and not g.get("revision")
                       for g, d in zip(goals, details) if d["status"] != "complete"))
    return dict(status=status, goals=details, reasons=reasons, partial_delivery=partial)
