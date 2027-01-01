"""受控定时任务工作流：规划、预检、完成判定与配置指纹。"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List
from uuid import uuid4

from services.scheduler.scheduled_evidence import compile_contract, evidence_hash, text_only_contract
from services.planner import CapabilityRegistry, PlanCandidate, PlanStep, PlannerFramework


def __getattr__(name: str):
    if name == "_PREFLIGHT_BLOCKED_TOOLS":
        # Historical diagnostic import only. Actual preflight uses Registry +
        # Policy below, including availability and the frozen authorization.
        from services.tools.catalog import build_tool_catalog
        return frozenset(s.name for s in build_tool_catalog().specs()
                         if s.risk_level == "dangerous"
                         or s.policy_rules.operation in {"generation", "proposal"})
    raise AttributeError(name)


def stable_json_hash(value: Dict[str, Any]) -> str:
    """计算任务定义的稳定指纹，防止预检后被静默篡改。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def tool_name_set(tools: Iterable[Dict[str, Any]]) -> set[str]:
    return {
        item.get("function", {}).get("name", "")
        for item in tools
        if item.get("function", {}).get("name")
    }


def preflight_allowed_tool_names(org_id: str) -> set[str]:
    return set(_preflight_tools(org_id).advertised)


async def planning_catalog(db, org_id, owner):
    from services.tools.catalog import request_catalog
    from services.tools.runtime_context import catalog_context
    from dataclasses import replace

    context = replace(catalog_context(org_id), actor_user_id=str(owner), workspace_owner_id=str(owner),
                      execution_mode="preflight")
    return await request_catalog(db, context) if owner else None


async def bind_scheduled_catalog(executor, policy):
    """Bind only exact current versions selected in this approved schedule."""
    from services.tools.catalog import request_catalog
    from services.tools.registry import ToolRegistry

    pins = policy.get("managed_capabilities", {})
    if not pins:
        return True  # A fresh executor has static tools only.
    runtime = executor.tool_runtime
    if not isinstance(pins, dict) or not pins.keys() <= set(policy["allowed_tools"]):
        return False
    current = await request_catalog(executor.db, runtime.context())
    retained = [spec for spec in current.specs() if not getattr(spec, "managed_read", None)]
    for name, required in pins.items():
        spec = current.get(name)
        if not getattr(spec, "managed_read", None) or spec.capability != required:
            return False
        retained.append(spec)
    runtime.bind_catalog(ToolRegistry(retained))
    return True


def _preflight_tools(org_id: str, *, registry=None, owner=None):
    """预检可用工具：只允许读取或隔离沙盒计算，禁止业务副作用。"""
    from services.tools import build_legacy_catalog, ToolPolicy, ToolContext, LegacyAdvertisement
    from core.config import get_settings
    registry = registry or build_legacy_catalog()
    names = frozenset(s.name for s in registry.specs() if "preflight" in s.policy_rules.execution_modes)
    settings = get_settings()
    context = ToolContext(
        actor_user_id=owner or "preflight-catalog", workspace_owner_id=owner or "preflight-catalog",
        org_id=org_id, context_scope="user", personal_context_allowed=True,
        agent_domain="general", permission_mode="auto", execution_mode="preflight",
        task_id="preflight-catalog", authorized_tool_names=names,
        authorization_snapshot={"version": 1, "allowed_tools": sorted(names)},
        feature_flags={key: getattr(settings, key, False) is True for key in (
            "file_workspace_enabled", "sandbox_enabled", "crawler_enabled", "agent_reach_enabled",
            "kb_legacy_search_enabled", "mcp_connectors_enabled",
        )},
    )
    return registry.resolve(context, policy=ToolPolicy(registry),
                            advertisement=LegacyAdvertisement(names, registry=registry))


@dataclass(frozen=True)
class ScheduledExecutionPolicy:
    """用户确认后不可由模型扩张的执行边界。"""

    allowed_tools: frozenset[str]
    required_tools: frozenset[str]
    tool_timeout_sec: float
    erp_step_timeout_sec: float
    final_reserve_sec: float
    allow_empty_result: bool = False
    version: int = 1
    evidence_hash: str | None = None
    managed_capabilities: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_dict(cls, value: Dict[str, Any] | None, *, timeout_sec: int) -> "ScheduledExecutionPolicy":
        value = value or {}
        cap = max(10.0, float(timeout_sec))
        allowed = frozenset(str(x) for x in value.get("allowed_tools", []) if x)
        required = frozenset(str(x) for x in value.get("required_tools", []) if x)
        tool_timeout = min(float(value.get("tool_timeout_sec", 75.0)), cap - 5.0)
        erp_timeout = min(float(value.get("erp_step_timeout_sec", 60.0)), tool_timeout - 2.0)
        return cls(
            allowed_tools=allowed,
            required_tools=required,
            tool_timeout_sec=max(5.0, tool_timeout),
            erp_step_timeout_sec=max(3.0, erp_timeout),
            final_reserve_sec=max(3.0, min(float(value.get("final_reserve_sec", 15.0)), cap / 3)),
            allow_empty_result=value.get("allow_empty_result") is True,
            version=int(value.get("version", 1)),
            evidence_hash=value.get("evidence_hash"),
            managed_capabilities=tuple(sorted(value.get("managed_capabilities", {}).items())),
        )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            **({"managed_capabilities": dict(self.managed_capabilities)} if self.managed_capabilities else {}),
            **({"evidence_hash": self.evidence_hash} if self.evidence_hash else {}),
            "allowed_tools": sorted(self.allowed_tools),
            "required_tools": sorted(self.required_tools),
            "tool_timeout_sec": self.tool_timeout_sec,
            "erp_step_timeout_sec": self.erp_step_timeout_sec,
            "final_reserve_sec": self.final_reserve_sec,
            "allow_empty_result": self.allow_empty_result,
        }


class PlanInputError(ValueError):
    """可写入变更事件的校验原因。只使用固定文案和步骤序号。"""


def validate_plan(raw: Dict[str, Any], *, available_tools: set[str], timeout_sec: int, specs=None) -> tuple[Dict[str, Any], ScheduledExecutionPolicy]:
    """校验模型规划并编译为系统可执行的 policy，拒绝模型虚构的能力。"""
    if not isinstance(raw, dict):
        raise PlanInputError("规划结果不是对象")

    objective = str(raw.get("objective") or "").strip()
    if not objective:
        raise PlanInputError("规划缺少任务目标")

    # 新计划只声明步骤。旧格式显式提供的工具范围仍是额外上限，不能靠步骤扩大。
    ceiling = available_tools
    if "allowed_tools" in raw:
        declared = raw["allowed_tools"]
        if not isinstance(declared, list) or not all(
            isinstance(name, str) and name.strip() for name in declared
        ):
            raise PlanInputError("allowed_tools 必须是工具名数组")
        ceiling = {name.strip() for name in declared}
        if not ceiling <= available_tools:
            raise PlanInputError("规划包含未授权工具")

    allowed: set[str] = set()
    steps = raw.get("steps")
    if not isinstance(steps, list) or not steps:
        raise PlanInputError("规划缺少执行步骤")
    normalized_steps: List[Dict[str, Any]] = []
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise PlanInputError("规划步骤格式无效")
        names = step.get("tools")
        if not isinstance(names, list):
            raise PlanInputError(f"第 {index} 步缺少执行工具")
        if not all(isinstance(name, str) and name.strip() for name in names):
            raise PlanInputError(f"第 {index} 步工具名无效")
        tools = {name.strip() for name in names}
        if not tools <= ceiling:
            raise PlanInputError(f"第 {index} 步工具不在允许范围内")
        allowed.update(tools)
        required = step.get("required", True)
        if not isinstance(required, bool):
            raise PlanInputError(f"第 {index} 步 required 必须是布尔值")
        normalized_steps.append({
            "id": str(step.get("id") or f"step-{index}"),
            "intent": str(step.get("intent") or ("执行数据查询" if tools else "生成文字答复")).strip(),
            "tools": sorted(tools),
            "required": required,
            "verify": str(step.get("verify") or ("工具返回可用结果" if tools else "生成非空文字答复")).strip(),
        })

    contract = raw.get("output_contract", {})
    if not isinstance(contract, dict):
        raise PlanInputError("output_contract 必须是对象")
    allow_empty = contract.get("allow_empty_result", False)
    if not isinstance(allow_empty, bool):
        raise PlanInputError("output_contract.allow_empty_result 必须是布尔值")
    if len({step["id"] for step in normalized_steps}) != len(steps):
        raise PlanInputError("规划步骤编号重复")
    try:
        output = compile_contract(contract, allowed)
    except ValueError as exc:
        raise PlanInputError(str(exc)) from None
    for index, step in enumerate(normalized_steps, start=1):
        if not step["tools"] and (allowed or not text_only_contract(output)):
            raise PlanInputError(f"第 {index} 步缺少执行工具")
    evidence = output["required_evidence"]
    pins = {name: specs[name].capability for name in allowed if specs and getattr(specs[name], "managed_read", None)}
    candidate = PlanCandidate(
        target={"resource_type": "scheduled_task"},
        input_contract={"type": "scheduled_task_definition", **({"managed_capabilities": pins} if pins else {})},
        output_contract=output,
        steps=tuple(
            PlanStep(
                step_id=step["id"], intent=step["intent"], tools=step["tools"],
                required=step["required"], verification=step["verify"],
            )
            for step in normalized_steps
        ),
        candidate_tools=tuple(sorted(allowed)),
        verification_conditions=tuple(
            str(x)[:160] for x in evidence if str(x).strip()
        ),
        risk_info={"execution_mode": "scheduled"},
    )
    capabilities = (CapabilityRegistry.from_specs(specs[name] for name in available_tools)
                    if specs is not None else CapabilityRegistry.from_names(available_tools))
    validation = PlannerFramework(capabilities, tool_free_contract=text_only_contract).validator.validate(
        candidate, execution_mode="scheduled",
    )
    if not validation.valid:
        raise ValueError("计划校验失败: " + "; ".join(validation.errors))

    plan = {
        "version": 1,
        "contract_version": candidate.version,
        "objective": objective,
        "steps": normalized_steps,
        "target": dict(candidate.target),
        "input_contract": dict(candidate.input_contract),
        "candidate_tools": sorted(allowed),
        "verification_conditions": list(candidate.verification_conditions),
        "risk_info": dict(candidate.risk_info),
        "output_contract": dict(candidate.output_contract),
    }
    policy = ScheduledExecutionPolicy(
        allowed_tools=frozenset(allowed),
        managed_capabilities=tuple(sorted(pins.items())),
        required_tools=frozenset(validation.tool_policy["required_tools"]),
        tool_timeout_sec=min(75.0, max(10.0, timeout_sec - 15.0)),
        erp_step_timeout_sec=min(60.0, max(5.0, timeout_sec - 20.0)),
        final_reserve_sec=min(15.0, max(5.0, timeout_sec / 6)),
        allow_empty_result=allow_empty,
        evidence_hash=evidence_hash(plan) if output.get("goals") or evidence else None,
    )
    return plan, policy


def parse_json_object(text: str) -> Dict[str, Any]:
    """从模型回复提取一个 JSON 对象；不接受模糊自然语言降级。"""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.I)
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.S)
        if not match:
            raise PlanInputError("模型未返回 JSON 规划")
        value = json.loads(match.group(0))
    if not isinstance(value, dict):
        raise PlanInputError("模型规划不是 JSON 对象")
    return value


async def create_plan(*, db: Any, org_id: str, definition: Dict[str, Any], registry=None, owner=None) -> tuple[Dict[str, Any], ScheduledExecutionPolicy]:
    """由模型选择工具和初始路径；系统随后验证并收敛权限。"""
    from core.config import get_settings
    from services.model_gateway import (
        ModelCallRequest,
        _collect_stream_response,
        get_model_gateway,
    )

    resolved = _preflight_tools(org_id, registry=registry, owner=owner)
    from services.skills.scheduled import snapshot_ceiling, EMPTY_SNAPSHOT
    available = snapshot_ceiling(definition.get("skill_revision_snapshot", EMPTY_SNAPSHOT), resolved.advertised, registry=registry)
    from services.tools.model_contracts import offered_description
    tool_descriptions = [
        {"name": name, "description": description[:280]}
        for name in sorted(available)
        if (description := offered_description(resolved.advertised[name], resolved.context, resolved.policy)) is not None
    ]
    target = definition.get("push_target") or {}
    if isinstance(target, dict) and target.get("type") == "multi":
        target_types = sorted({
            str(child.get("type"))
            for child in target.get("targets", [])
            if isinstance(child, dict) and child.get("type")
        })
    elif isinstance(target, dict) and target.get("type"):
        target_types = [str(target["type"])]
    else:
        target_types = []
    prompt = {
        "task": {
            "name": definition["name"],
            "prompt": definition["prompt"],
            "schedule_type": definition["schedule_type"],
        },
        "delivery": {
            "managed_by": "scheduler",
            "target_types": target_types,
            "instruction": "调度器会按任务配置负责最终投递；计划只负责取数、计算和生成结果，不规划发送消息、查找 webhook 或调用发送工具。",
        },
        "available_tools": tool_descriptions,
        "evidence_rules": (
            "将每一项必交成果分别放在 goals，工具步骤可选不代表成果可选。纯说明用 text，仅需文字且无需外部操作时所有步骤显式填 tools: []，不要填占位工具。"
            "来源定位用 source，原文读取用 read，真实业务结果用 result，新文件用 file 并可指定 format 扩展名。"
            "保留指定来源、期间 period、版本 revision、最新 fresh、数量 minimum。未指定条件省略，禁止编造。"
            "同一来源要求全部命中选 all，明确可替代才选 any。仅用户允许时才声明允许空、部分或内置来源。"
            "步骤 required 表示指定工具本身必须执行，任选方法列在目标 tools，步骤设可选。"
        ),
        "required_output_schema": {
            "objective": "string",
            "steps": [{"id": "string", "intent": "string", "tools": ["tool name; only from available_tools"], "required": "boolean; true only when the step is necessary for the result", "verify": "string"}],
            "output_contract": {
                "allow_empty_result": False, "allow_partial": False,
                "goals": [{"id": "stable_id", "kind": "text|result|source|read|file",
                           "tools": ["allowed alternative method"], "sources": ["exact URL or relative path"],
                           "source_mode": "all|any", "minimum": 1, "fresh": False,
                           "allow_empty": False, "allow_builtin": False}],
            },
        },
    }
    settings = get_settings()
    from services.scheduler.managed_stream import ManagedStream
    guard = ManagedStream(db, resolved.context, (resolved.advertised[t["name"]] for t in tool_descriptions))
    model_gateway = get_model_gateway().open_chat(
        ModelCallRequest(
            usage_kind="scheduled_workflow",
            model_id=getattr(settings, "agent_loop_model", None) or "qwen3.8-flash",
            org_id=org_id,
            db=db,
            prepare_stream=guard.prepare_stream if guard.bindings else None,
        )
    )
    try:
        response = await _collect_stream_response(
            model_gateway,
            messages=[
                {"role": "system", "content": "你是定时任务规划器。只输出符合 schema 的 JSON；不执行任务，不虚构工具。调度器独立负责结果投递，绝不要把发送到网页/企微、查 webhook、发送消息等交付动作编入步骤；任务指令中的交付措辞只作为结果目标理解。"},
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
        )
        raw = parse_json_object(getattr(response, "content", ""))
        plan, policy = validate_plan(
            raw, available_tools={tool["name"] for tool in tool_descriptions}, specs=resolved.advertised,
            timeout_sec=int(definition["timeout_sec"]),
        )
        # Only fresh planner output must declare every delivery goal. Existing
        # approved snapshots remain readable without inventing new conditions.
        contract = plan["output_contract"]
        goal_ids = {goal["id"] for goal in contract.get("goals", ())}
        if not goal_ids:
            raise PlanInputError("新计划必须在 output_contract.goals 中列出交付目标")
        if not goal_ids.issuperset(contract["required_evidence"]):
            raise PlanInputError("required_evidence 必须全部对应已声明的交付目标编号")
        return plan, policy
    finally:
        await model_gateway.close()


def completion_gate(*, result: Any, policy: ScheduledExecutionPolicy, plan_snapshot=None) -> Dict[str, Any]:
    """决定一段文本能否成为可计费、可投递的定时任务结果。"""
    from services.scheduler.scheduled_evidence import approved_contract, evaluate_coverage, local_success

    reasons: List[str] = []
    stop_reason = str(getattr(result, "stop_reason", "") or "")
    if stop_reason:
        reasons.append(f"loop_stopped:{stop_reason}")
    if getattr(result, "is_llm_synthesis", False) is not True:
        reasons.append("final_synthesis_missing")
    if not isinstance(getattr(result, "text", None), str) or not result.text.strip():
        reasons.append("empty_final_output")
    matched_reads = []
    try:
        contract = approved_contract(plan_snapshot, policy)
        coverage = evaluate_coverage(contract, plan_snapshot, policy, result, matched_reads=matched_reads)
    except (TypeError, ValueError, AttributeError, KeyError):
        contract = {}
        coverage = dict(status="missing", goals=[], reasons=["scheduled_goal_snapshot_invalid"])

    successful, empty, nonempty = set(), set(), set()
    for row in getattr(result, "tool_outcomes", ()) or ():
        if not isinstance(row, dict) or row.get("tool_name") not in policy.allowed_tools:
            continue
        name = row["tool_name"]
        if local_success(row):
            nonempty.add(name)
            successful.add(name)
        elif local_success(row, allow_empty=True):
            empty.add(name)
            if policy.allow_empty_result or any(
                goal["allow_empty"] and (not goal["tools"] or name in goal["tools"])
                for goal in contract.get("goals", ())
            ):
                successful.add(name)

    coverage["empty_tools"] = sorted((empty & successful) - nonempty)
    from services.scheduler.monitoring import metric_proofs
    proofs = metric_proofs(matched_reads)
    missing = policy.required_tools - successful
    if missing:
        reasons.append(f"required_tools_missing:{','.join(sorted(missing))}")
    if empty and not successful and not contract.get("goals"):
        reasons.append("empty_business_result")
    if not coverage.get("partial_delivery"):
        reasons.extend(coverage["reasons"])
    return {
        "passed": not reasons,
        "reasons": reasons,
        "coverage": coverage,
        **({"metric_proofs": proofs} if proofs and not reasons else {}),
        "tools_called": sorted(set(getattr(result, "tools_called", []) or [])),
        "successful_tools": sorted(successful),
        "required_tools": sorted(policy.required_tools),
    }


def _trace_rows(*, org_id: str, execution_kind: str, execution_id: str, task_id: str | None,
                plan: Dict[str, Any], result: Any, gate: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for index, step in enumerate(plan.get("candidate", plan).get("steps", []), start=1):
        rows.append({
            "org_id": org_id, "execution_kind": execution_kind, "execution_id": execution_id,
            "task_id": task_id, "step_order": index, "event_type": "planned_step",
            "tool_name": ",".join(step.get("tools", [])), "status": "planned",
            "summary": step.get("intent", ""), "metadata": {"verify": step.get("verify", "")},
        })
    for offset, tool_name in enumerate(getattr(result, "tools_called", []) or [], start=1):
        rows.append({
            "org_id": org_id, "execution_kind": execution_kind, "execution_id": execution_id,
            "task_id": task_id, "step_order": 100 + offset, "event_type": "tool_called",
            "tool_name": tool_name, "status": "completed" if gate.get("passed") is True else "checked",
            "summary": "工具调用已完成；详见工具审计记录", "metadata": {},
        })
    rows.append({
        "org_id": org_id, "execution_kind": execution_kind, "execution_id": execution_id,
        "task_id": task_id, "step_order": 999, "event_type": "completion_gate",
        "tool_name": None, "status": "passed" if gate.get("passed") is True else "failed",
        "summary": "; ".join(gate.get("reasons") or (gate.get("coverage") or {}).get("reasons", []))
                   or ("满足结果契约" if gate.get("passed") is True else "未核实交付条件"),
        "metadata": gate,
    })
    return rows


async def create_draft_and_preflight(
    *,
    db: Any,
    org_id: str,
    user_id: str,
    definition: Dict[str, Any],
    source_task_id: str | None = None,
    execution_owner_id: str | None = None,
) -> Dict[str, Any]:
    """保存不可执行草稿，规划并以同一 Agent 引擎做零额度预检。"""
    draft_id = str(uuid4())
    from services.skills.scheduled import bind_scheduled_skills, EMPTY_SNAPSHOT
    definition = dict(definition)
    if "skills" in definition:
        definition["skill_revision_snapshot"] = await bind_scheduled_skills(
            db, owner=execution_owner_id or user_id, org=org_id, task_id=source_task_id or draft_id, selections=definition.pop("skills"))
    definition.setdefault("skill_revision_snapshot", dict(EMPTY_SNAPSHOT))
    config_hash = stable_json_hash(definition)
    db.table("scheduled_task_drafts").insert({
        "id": draft_id, "org_id": org_id, "user_id": user_id,
        "definition": definition, "config_hash": config_hash, "status": "planning",
        "source_task_id": source_task_id,
    }).execute()
    try:
        owner = user_id if (execution_owner_id or user_id) == user_id else None
        registry = await planning_catalog(db, org_id, owner)
        plan, policy = await create_plan(db=db, org_id=org_id, definition=definition, registry=registry, owner=owner)
        preflight_id = str(uuid4())
        db.table("scheduled_task_drafts").update({
            "status": "preflight_running", "plan": plan,
            "execution_policy": policy.as_dict(), "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", draft_id).execute()
        db.table("scheduled_task_preflight_runs").insert({
            "id": preflight_id, "draft_id": draft_id, "org_id": org_id,
            "config_hash": config_hash, "definition_snapshot": definition,
            "plan_snapshot": plan, "policy_snapshot": policy.as_dict(), "status": "running",
        }).execute()
        started = time.monotonic()
        from services.agent.scheduled_task_agent import ScheduledTaskAgent
        from services.scheduler.scheduled_task_change_adapter import task_snapshot
        preflight_task = {
            "id": preflight_id, "org_id": org_id, "user_id": execution_owner_id or user_id,
            **task_snapshot(definition), "execution_policy": policy.as_dict(), "plan_snapshot": plan, "last_summary": None,
        }
        result = await ScheduledTaskAgent(
            db, preflight_task, execution_mode="preflight",
        ).execute()
        gate = result.completion_gate or completion_gate(result=result, policy=policy, plan_snapshot=plan)
        passed = result.status == "success" and gate.get("passed") is True
        final_status = "passed" if passed else ("timeout" if result.status == "timeout" else "failed")
        trace = _trace_rows(
            org_id=org_id, execution_kind="preflight", execution_id=preflight_id,
            task_id=None, plan=plan, result=result, gate=gate,
        )
        db.table("scheduled_task_preflight_runs").update({
            "status": final_status, "result_summary": result.summary or result.text[:500],
            "error_message": None if passed else (result.error_message or result.text[:500]),
            "completion_gate": gate, "tool_trace": trace,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "duration_ms": int((time.monotonic() - started) * 1000),
        }).eq("id", preflight_id).execute()
        if trace:
            db.table("scheduled_task_execution_events").insert(trace).execute()
        db.table("scheduled_task_drafts").update({
            "status": "ready" if passed else "failed", "latest_preflight_id": preflight_id,
            "preflight_config_hash": config_hash if passed else None,
            "error_message": None if passed else (result.error_message or result.text[:500]),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", draft_id).execute()
    except Exception as exc:
        db.table("scheduled_task_drafts").update({
            "status": "failed", "error_message": str(exc)[:500],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", draft_id).execute()

    data = db.table("scheduled_task_drafts").select("*").eq("id", draft_id).limit(1).execute().data
    if not data:
        raise RuntimeError("预检草稿读取失败")
    draft = data[0]
    if draft.get("latest_preflight_id"):
        preflight = db.table("scheduled_task_preflight_runs").select("*").eq(
            "id", draft["latest_preflight_id"],
        ).limit(1).execute().data
        draft["latest_preflight"] = preflight[0] if preflight else None
    return draft
