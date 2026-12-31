"""scheduled_tasks 的 ChangeSet 业务适配器。

该模块是定时任务新入口的唯一业务写入边界。所有真实写入都进入
``commit_scheduled_task_changeset`` 这个固定参数 RPC；通用 ChangeSet
内核和 Planner 都不会根据模型 JSON 生成 SQL。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import NAMESPACE_URL, uuid4, uuid5

from loguru import logger

from core.exceptions import ValidationError as DomainValidationError

from services.changeset.contracts import (
    AuthorizationResult,
    AuthorizeRequest,
    ChangeSetContext,
    ChangeSetAdapter,
    CommitRequest,
    CommitResult,
    DiffRequest,
    DiffResult,
    NormalizeRequest,
    NormalizeResult,
    PreflightRequest,
    PreflightResult,
    RenderRequest,
    RenderResult,
    ResolveRequest,
    ResolveResult,
    RestoreRequest,
    RestoreResult,
    ValidateRequest,
    ValidationResult,
)
from services.changeset.repository import ChangeSetIdempotencyConflict, ChangeSetRepository
from services.changeset.risk import DefaultRiskPolicy
from services.changeset.service import ChangeSetService
from services.planner import (
    CapabilityRegistry,
    PlanCandidate,
    PlanRelease,
    PlanStep,
    PlannerFramework,
)
from services.scheduler.cron_utils import (
    calc_next_run,
    compose_cron,
    parse_cron_readable,
    validate_cron,
)


TASK_RESOURCE_TYPE = "scheduled_task"
_RESUME_FIELDS = "id, revision, status, user_id, org_id, push_target"
TASK_OPERATIONS = frozenset({"create", "update", "pause", "resume", "delete"})
DEFAULT_TASK_LIMITS = {
    "max_credits": 10,
    "retry_count": 1,
    "timeout_sec": 180,
}
TASK_FIELDS = (
    "name", "prompt", "cron_expr", "schedule_type", "weekdays", "day_of_month",
    "run_at", "timezone", "push_target", "template_file", "max_credits",
    "retry_count", "timeout_sec", "next_run_at", "status", "execution_policy",
    "plan_snapshot", "data_scope", "schedule_enabled", "skill_revision_snapshot",
    "origin_conversation_id", "notification_policy", "interval_minutes",
)


class ScheduledTaskChangeError(ValueError):
    def __init__(self, message: str, *, status_code: int = 422, details: list[str] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.details = details or []


def task_request_from_snapshot(snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    """取幂等请求身份，不把模型每次生成的发布快照算作用户请求差异。"""
    value = dict(snapshot or {})
    value.pop("execution_policy", None)
    value.pop("plan_snapshot", None)
    from services.skills.scheduled import EMPTY_SNAPSHOT
    snapshot = value.pop("skill_revision_snapshot", EMPTY_SNAPSHOT)
    value["skills"] = [{"skill_id": p["candidate"]["skill_key"], "revision": p["candidate"]["revision"]}
                       for p in snapshot["skills"]]
    return value


def _same_idempotent_request(
    existing: Mapping[str, Any], *, user_id: str, resource_id: str,
    operation: str, base_revision: str, base: Mapping[str, Any],
    normalized_snapshot: Mapping[str, Any],
) -> bool:
    return (
        str(existing.get("created_by")) == str(user_id)
        and str(existing.get("resource_type")) == TASK_RESOURCE_TYPE
        and str(existing.get("resource_id")) == resource_id
        and str(existing.get("operation")) == operation
        and str(existing.get("base_revision")) == base_revision
        and (existing.get("base_snapshot") or {}) == dict(base)
        and task_request_from_snapshot(existing.get("proposed_snapshot"))
        == task_request_from_snapshot(normalized_snapshot)
    )


def _complete_task_definition(
    proposed: Mapping[str, Any], base: Mapping[str, Any], *, operation: str,
) -> dict[str, Any]:
    """生成规划、Diff、试跑和提交共用的完整任务定义。

    聊天表单只提交用户可见字段；ChangeSet 适配器是唯一允许把它们
    扩展为业务完整快照的边界。更新时保留当前任务中未出现在表单里的
    受控字段，创建时使用与旧入口一致的默认值。
    """
    value = dict(base) if operation == "update" else {}
    value.update(dict(proposed))
    value.setdefault("timezone", "Asia/Shanghai")
    schedule_fields = {"schedule_type", "time_str", "weekdays", "day_of_month", "interval_minutes"}
    if operation == "update" and "cron_expr" not in proposed and schedule_fields.intersection(proposed):
        if any(proposed[key] != base.get(key) for key in schedule_fields.intersection(proposed)):
            from services.scheduler.task_definition_input import simple_task_time
            if "time_str" not in proposed and base.get("schedule_type") != "once":
                value["time_str"] = simple_task_time(base)
            value["cron_expr"] = None
    for key, default in DEFAULT_TASK_LIMITS.items():
        raw = value.get(key)
        if raw is None or raw == "":
            value[key] = default
            continue
        if isinstance(raw, bool):
            raise ScheduledTaskChangeError(f"{key} 必须是整数")
        try:
            value[key] = int(raw)
        except (TypeError, ValueError) as exc:
            raise ScheduledTaskChangeError(f"{key} 必须是整数") from exc
    limits = (("max_credits", 1, 1000), ("retry_count", 0, 5), ("timeout_sec", 10, 600))
    for key, lower, upper in limits:
        if not lower <= value[key] <= upper:
            raise ScheduledTaskChangeError(f"{key} 必须在 {lower} 到 {upper} 之间")
    value.setdefault("notification_policy", {"mode": "always"})
    from services.scheduler.monitoring import validate_policy
    try:
        value["notification_policy"] = validate_policy(value["notification_policy"])
    except ValueError as exc:
        raise ScheduledTaskChangeError(str(exc)) from exc
    if operation in {"create", "update"} and value.get("interval_minutes") and value.get("schedule_type") == "cron":
        if proposed.get("cron_expr") and "interval_minutes" not in proposed:
            value["interval_minutes"] = None  # Explicit advanced cron replaces the interval UI.
        else:
            value["schedule_type"] = "interval"
    value.setdefault("template_file", None)
    return value


def _normalize_schedule_fields(value: dict[str, Any], schedule_type: str) -> None:
    """把表单的字符串选择值收敛为 scheduled_tasks 的持久化形态。"""
    if schedule_type == "weekly":
        raw_weekdays = value.get("weekdays")
        if raw_weekdays is not None:
            try:
                value["weekdays"] = [int(day) for day in raw_weekdays]
            except (TypeError, ValueError) as exc:
                raise ScheduledTaskChangeError("weekdays 格式无效") from exc
    else:
        value["weekdays"] = None
    if schedule_type == "monthly" and value.get("day_of_month") is not None:
        try:
            value["day_of_month"] = int(value["day_of_month"])
        except (TypeError, ValueError) as exc:
            raise ScheduledTaskChangeError("day_of_month 格式无效") from exc
    elif schedule_type != "monthly":
        value["day_of_month"] = None


def task_snapshot(row: Mapping[str, Any] | None) -> dict[str, Any]:
    row = row or {}
    return {key: row[key] for key in TASK_FIELDS if key in row}


def _schedule_label(snapshot: Mapping[str, Any]) -> str:
    cron = snapshot.get("cron_expr")
    if cron:
        try:
            return parse_cron_readable(str(cron))
        except Exception:
            return str(cron)
    return "单次执行" if snapshot.get("schedule_type") == "once" else str(snapshot.get("schedule_type") or "未设置")


def _tool_scope(snapshot: Mapping[str, Any]) -> list[str]:
    policy = snapshot.get("execution_policy") or {}
    return sorted({str(name) for name in policy.get("allowed_tools", []) if str(name).strip()})


def _scope_expanded(base, policy):
    pinned = (base.get("execution_policy") or {}).get("managed_capabilities", {})
    return (bool(set(policy.get("allowed_tools", ())) - set(_tool_scope(base)))
            or any(pinned.get(name) != capability
                   for name, capability in policy.get("managed_capabilities", {}).items()))


def build_scheduled_task_diff(
    base: Mapping[str, Any], proposed: Mapping[str, Any], *, operation: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """生成同时适合 UI 展示和机器审计的语义 Diff。"""
    paths = {
        "name": "name", "prompt": "prompt", "cron_expr": "schedule",
        "schedule_type": "schedule", "weekdays": "schedule", "day_of_month": "schedule",
        "run_at": "schedule", "timezone": "schedule", "push_target": "recipient",
        "template_file": "template_file", "max_credits": "limits", "retry_count": "limits",
        "timeout_sec": "limits", "next_run_at": "next_run_at", "status": "status",
        "execution_policy": "tool_scope", "data_scope": "data_scope",
    }
    patch: list[dict[str, Any]] = []
    changed: dict[str, Any] = {}
    for key in TASK_FIELDS:
        before = base.get(key)
        after = proposed.get(key)
        if before == after:
            continue
        patch.append({"op": "replace" if key in base else "add", "path": f"/{key}", "value": after})
        changed[key] = {"before": before, "after": after, "category": paths.get(key, key)}

    def pair(key: str, before: Any, after: Any) -> dict[str, Any]:
        return {"before": before, "after": after, "changed": before != after}

    diff = {
        "version": "scheduled_task.diff.v1",
        "operation": operation,
        "fields": changed,
        "frequency": pair("frequency", _schedule_label(base), _schedule_label(proposed)),
        "time": pair("time", base.get("run_at") or base.get("cron_expr"), proposed.get("run_at") or proposed.get("cron_expr")),
        "task_instruction": pair("task_instruction", base.get("prompt"), proposed.get("prompt")),
        "tool_scope": pair("tool_scope", _tool_scope(base), _tool_scope(proposed)),
        "data_scope": pair("data_scope", base.get("data_scope", {"kind": "task_prompt"}), proposed.get("data_scope", {"kind": "task_prompt"})),
        "recipient": pair("recipient", base.get("push_target"), proposed.get("push_target")),
        "notification_policy": pair("notification_policy", base.get("notification_policy", {"mode": "always"}), proposed.get("notification_policy")),
        "origin_conversation_id": pair("origin_conversation_id", base.get("origin_conversation_id"), proposed.get("origin_conversation_id")),
        "next_run_at": pair("next_run_at", base.get("next_run_at"), proposed.get("next_run_at")),
    }
    if operation == "delete":
        diff["archive_contract_version"] = 1
        diff["retention_notice"] = "删除后停止运行且不可恢复，执行历史摘要仍可按权限查看。已发出的通知无法撤回，有待投递记录时暂不能删除。"
    return patch, diff


class ScheduledTaskChangeAdapter(ChangeSetAdapter):
    def __init__(self, db: Any, *, user_id: str, org_id: str) -> None:
        self.db = db
        self.user_id = str(user_id)
        self.org_id = str(org_id)

    async def resolve(self, request: ResolveRequest) -> ResolveResult:
        return ResolveResult(proposed_snapshot=dict(request.context.proposed_snapshot))

    async def normalize(self, request: NormalizeRequest) -> NormalizeResult:
        operation = request.context.operation
        value = _complete_task_definition(
            request.proposed_snapshot, request.context.base_snapshot, operation=operation,
        )
        if operation in {"create", "update"}:
            if (request.context.policy_snapshot.get("submission") or {}).get("mode") == "apply_if_allowed":
                from services.scheduler.task_submission import unfilled_shop_placeholder
                if unfilled_shop_placeholder(str(value.get("prompt") or "")):
                    raise ScheduledTaskChangeError("请将店铺占位文字替换为实际店铺名称后再提交。")
            for key in ("name", "prompt", "timezone", "push_target"):
                if not value.get(key):
                    raise ScheduledTaskChangeError(f"定时任务缺少 {key}")
            if not isinstance(value.get("push_target"), Mapping):
                raise ScheduledTaskChangeError("推送目标必须是对象")
            if not value.get("schedule_type"):
                raise ScheduledTaskChangeError("请选择执行频率")
            schedule_type = str(value["schedule_type"]).lower().strip()
            if schedule_type not in {"once", "daily", "weekly", "monthly", "cron", "interval"}:
                raise ScheduledTaskChangeError(f"不支持的 schedule_type: {schedule_type}")
            value["schedule_type"] = schedule_type
            if schedule_type != "interval":
                value["interval_minutes"] = None
            _normalize_schedule_fields(value, schedule_type)
            if schedule_type == "once":
                raw_run_at = value.get("run_at")
                if not raw_run_at:
                    raise ScheduledTaskChangeError("单次任务缺少 run_at")
                try:
                    run_at = datetime.fromisoformat(str(raw_run_at).replace("Z", "+00:00"))
                except ValueError as exc:
                    raise ScheduledTaskChangeError("run_at 格式无效") from exc
                if run_at.tzinfo is None:
                    raise ScheduledTaskChangeError("run_at 必须包含时区")
                if ((request.context.policy_snapshot.get("submission") or {}).get("mode") == "apply_if_allowed"
                        and run_at <= datetime.now(timezone.utc)):
                    raise ScheduledTaskChangeError("执行时间已过，请选择新的时间，或立即运行已有任务。")
                value["run_at"] = run_at.isoformat()
                value["cron_expr"] = None
                value["next_run_at"] = run_at.astimezone(timezone.utc).isoformat()
            else:
                cron_expr = value.get("cron_expr")
                if schedule_type == "interval":
                    try:
                        expected_cron = compose_cron("interval", interval_minutes=value.get("interval_minutes"))
                    except DomainValidationError as exc:
                        raise ScheduledTaskChangeError(str(exc)) from exc
                    if request.proposed_snapshot.get("cron_expr") and cron_expr != expected_cron:
                        raise ScheduledTaskChangeError("间隔分钟与实际cron安排不一致，请只保留一种时间配置")
                    cron_expr = expected_cron
                if not cron_expr and schedule_type != "cron":
                    try:
                        cron_expr = compose_cron(
                            schedule_type=schedule_type,
                            time_str=str(value.get("time_str") or ""),
                            weekdays=value.get("weekdays"),
                            day_of_month=value.get("day_of_month"),
                            interval_minutes=value.get("interval_minutes"),
                        )
                    except (ValueError, DomainValidationError) as exc:
                        raise ScheduledTaskChangeError(str(exc)) from exc
                if not cron_expr or not validate_cron(str(cron_expr)):
                    raise ScheduledTaskChangeError("cron_expr 无效")
                value["cron_expr"] = str(cron_expr)
                if schedule_type == "interval":
                    value["schedule_type"] = "cron"
                value["run_at"] = None
                try:
                    value["next_run_at"] = calc_next_run(
                        value["cron_expr"], str(value.get("timezone") or "Asia/Shanghai"),
                    ).isoformat()
                except Exception as exc:
                    raise ScheduledTaskChangeError("无法计算下次执行时间") from exc
            policy = value["notification_policy"]
            cadence = value.get("interval_minutes") or (1440 if schedule_type == "daily" else None)
            if policy.get("mode") == "conditional" and policy.get("comparison") != "value" and cadence:
                if policy["window_minutes"] < cadence or policy["window_minutes"] % cadence:
                    raise ScheduledTaskChangeError("增长比较窗口必须是执行间隔的整数倍，且不能短于执行间隔")
            if "data_scope" not in value:
                value["data_scope"] = request.context.base_snapshot.get(
                    "data_scope", {"kind": "task_prompt"},
                )
            if not isinstance(value["data_scope"], Mapping):
                raise ScheduledTaskChangeError("数据范围必须是对象")
        origin = value.get("origin_conversation_id")
        if origin and operation in {"create", "update"}:
            from services.conversation_service import ConversationService
            await ConversationService(self.db).get_conversation(str(origin), self._execution_owner(request.context), self.org_id)
        if operation == "resume" and (request.context.policy_snapshot.get("submission") or {}).get("mode") == "apply_if_allowed":
            from services.scheduler.task_submission import resume_time
            try:
                value["next_run_at"] = resume_time(value)
            except ValueError as exc:
                raise ScheduledTaskChangeError(str(exc), status_code=409) from exc
        if operation == "resume" and not value.get("next_run_at"):
            raise ScheduledTaskChangeError("恢复任务缺少 next_run_at")
        if operation in {"pause", "resume"}:
            value["schedule_enabled"] = operation == "resume"
        if operation in {"create", "update"}:
            from services.skills.scheduled import bind_scheduled_skills, EMPTY_SNAPSHOT, scheduled_snapshot_matches
            from services.skills.contracts import SkillError
            base = request.context.base_snapshot
            incoming = request.proposed_snapshot
            if "skill_revision_snapshot" in incoming and incoming["skill_revision_snapshot"] != base.get("skill_revision_snapshot"):
                raise ScheduledTaskChangeError("Skill 快照只能由服务端生成")
            try:
                snapshot = base.get("skill_revision_snapshot", dict(EMPTY_SNAPSHOT))
                if "skills" in value:
                    bound = await bind_scheduled_skills(self.db, owner=self._execution_owner(request.context),
                        org=self.org_id, task_id=request.context.resource_id, selections=value.pop("skills"))
                    if not scheduled_snapshot_matches(snapshot, bound):
                        snapshot = bound
                value["skill_revision_snapshot"] = snapshot
            except SkillError as exc:
                raise ScheduledTaskChangeError(str(exc), status_code=422) from None
        return NormalizeResult(proposed_snapshot=value, patch=())

    async def authorize(self, request: AuthorizeRequest) -> AuthorizationResult:
        permission = {
            "create": "task.create", "update": "task.edit", "pause": "task.edit",
            "resume": "task.edit", "delete": "task.delete",
        }.get(request.context.operation)
        if not permission:
            return AuthorizationResult(False, {}, ("unsupported_operation",))
        from services.permissions.checker import check_permission

        resource = dict(request.context.base_snapshot)
        if request.context.operation == "create":
            resource = {**request.context.proposed_snapshot, "user_id": self.user_id, "org_id": self.org_id}
        else:
            rows = self.db.table("scheduled_tasks").select("*").eq(
                "id", request.context.resource_id,
            ).eq("org_id", self.org_id).limit(1).execute()
            resource = (rows.data or [None])[0]
            if not resource:
                return AuthorizationResult(False, {}, ("task_not_found",))
        allowed = await check_permission(self.db, self.user_id, self.org_id, permission, resource)
        reasons: list[str] = []
        if not allowed:
            reasons.append(f"permission_denied:{permission}")
        target = request.context.proposed_snapshot.get("push_target") or {}
        if request.context.operation in {"create", "update"} and not await self._is_self_target(target):
            can_push = await check_permission(self.db, self.user_id, self.org_id, "task.push_to_others", resource)
            if not can_push:
                reasons.append("permission_denied:task.push_to_others")
        if allowed and request.context.operation in {"create", "update", "resume"}:
            from services.skills.scheduled import validate_scheduled_skills, EMPTY_SNAPSHOT
            from services.skills.contracts import SkillError
            try:
                await validate_scheduled_skills(self.db, owner=resource.get("user_id"), org=self.org_id,
                    task_id=request.context.resource_id,
                    snapshot=request.context.proposed_snapshot.get("skill_revision_snapshot", EMPTY_SNAPSHOT),
                    policy=request.context.proposed_snapshot.get("execution_policy") if request.context.plan_snapshot else None)
            except SkillError as exc:
                reasons.append(str(exc))
        return AuthorizationResult(
            allowed=not reasons,
            policy_snapshot={"version": "permission.v1", "permissions_checked": [permission], "actor_id": request.actor_id},
            reasons=tuple(reasons),
        )

    async def validate(self, request: ValidateRequest) -> ValidationResult:
        context = request.context
        if context.operation not in TASK_OPERATIONS:
            return ValidationResult(False, {}, ("unsupported_operation",))
        if context.operation != "create":
            current = self.db.table("scheduled_tasks").select("id, org_id, revision, status, archived_at").eq(
                "id", context.resource_id,
            ).eq("org_id", self.org_id).limit(1).execute()
            row = (current.data or [None])[0]
            if not row:
                return ValidationResult(False, {}, ("task_not_found",))
            if row.get("archived_at"):
                return ValidationResult(False, {}, ("task_archived",))
            if str(row.get("revision", 0)) != str(context.base_revision):
                return ValidationResult(False, {"current_revision": str(row.get("revision", 0))}, ("base_revision_conflict",))
            if row.get("status") == "running" and context.operation in {"update", "delete"}:
                return ValidationResult(False, {}, ("task_running",))
        if context.operation == "delete" and context.proposed_snapshot:
            return ValidationResult(True, {"destructive": True})
        return ValidationResult(True, {"validated": True})

    async def diff(self, request: DiffRequest) -> DiffResult:
        patch, diff = build_scheduled_task_diff(
            request.context.base_snapshot, request.context.proposed_snapshot,
            operation=request.context.operation,
        )
        return DiffResult(patch=patch, diff=diff)

    async def _resume_checks(self, context: ChangeSetContext, resource: Mapping[str, Any]) -> tuple[str, ...]:
        from services.scheduler.task_submission import resume_time, valid_execution_policy

        from services.permissions.checker import check_permission

        if not await self._is_self_target(resource.get("push_target")):
            if not await check_permission(self.db, self.user_id, self.org_id, "task.push_to_others", resource):
                return ("permission_denied:task.push_to_others",)
        value, base = context.proposed_snapshot, context.base_snapshot
        policy = value.get("execution_policy")
        if not valid_execution_policy(policy, value.get("plan_snapshot"), value):
            return ("execution_authorization_required",)
        reasons = await self._check_execution_scope(context, policy)
        if reasons:
            return reasons
        # Scope checks can take time. Check the frozen instant last, never roll it forward.
        now = datetime.now(timezone.utc)
        try:
            next_run = datetime.fromisoformat(str(value.get("next_run_at")).replace("Z", "+00:00"))
            if next_run.tzinfo is None or next_run <= now:
                return ("resume_time_invalid",)
            if not base.get("schedule_type") or base["schedule_type"] != value.get("schedule_type"):
                return ("resume_time_invalid",)
            if base["schedule_type"] == "once":
                if next_run != datetime.fromisoformat(resume_time(base, now=now)):
                    return ("resume_time_invalid",)
        except ValueError:
            return ("resume_time_invalid",)
        return ()

    async def preflight(self, request: PreflightRequest) -> PreflightResult:
        context = request.context
        if context.operation not in {"create", "update"}:
            fields = _RESUME_FIELDS if context.operation == "resume" else "id, revision, status"
            current = self.db.table("scheduled_tasks").select(fields).eq(
                "id", context.resource_id,
            ).eq("org_id", self.org_id).limit(1).execute()
            row = (current.data or [None])[0]
            if context.operation == "resume" and type((row or {}).get("revision")) is not int:
                return PreflightResult(False, {"full_run": False}, ("resume_revision_invalid",))
            passed = bool(row and str(row.get("revision", 0)) == str(context.base_revision))
            if passed and context.operation == "resume":
                reasons = await self._resume_checks(context, row)
                if reasons:
                    return PreflightResult(False, {"full_run": False}, reasons)
            return PreflightResult(
                passed=passed,
                result={"mode": "deterministic_read_only", "full_run": False},
                reasons=() if passed else ("resource_changed",),
            )

        release = context.plan_snapshot or {}
        tool_policy = dict(release.get("tool_policy") or context.tool_policy_snapshot or {})
        execution_policy = {
            **tool_policy,
            "allowed_tools": tool_policy.get("allowed_tools", []),
            "required_tools": tool_policy.get("required_tools", []),
        }
        from services.scheduler.scheduled_evidence import approved_contract
        from services.scheduler.scheduled_task_workflow import ScheduledExecutionPolicy
        from services.scheduler.task_submission import readonly_tool_scope, valid_execution_policy

        if not execution_policy["allowed_tools"] and not valid_execution_policy(tool_policy, release, context.proposed_snapshot):
            return PreflightResult(False, {"full_run": False}, ("scheduled_goal_snapshot_invalid",))

        try:
            approved_contract(release, ScheduledExecutionPolicy.from_dict(
                execution_policy, timeout_sec=context.proposed_snapshot.get("timeout_sec") or 180,
            ))
        except (TypeError, ValueError):
            return PreflightResult(False, {"full_run": False}, ("scheduled_goal_snapshot_invalid",))
        direct = (context.policy_snapshot.get("submission") or {}).get("mode") == "apply_if_allowed"
        if direct:
            reasons = await self._check_execution_scope(context, execution_policy)
            if reasons:
                return PreflightResult(False, {"mode": "validated_capability_scope", "full_run": False}, reasons)
        if (direct
                and context.policy_snapshot.get("requires_approval") is False
                and readonly_tool_scope(execution_policy, release)
                and (context.proposed_snapshot.get("notification_policy") or {}).get("mode") != "conditional"):
            return PreflightResult(True, {
                "mode": "validated_capability_scope", "full_run": False,
                "allowed_tools": list(execution_policy["allowed_tools"]),
            })
        task = {
            "id": context.resource_id,
            "org_id": self.org_id,
            "user_id": self._execution_owner(context),
            **task_snapshot(context.proposed_snapshot),
            "execution_policy": execution_policy,
            "plan_snapshot": release,
        }
        try:
            from services.agent.scheduled_task_agent import ScheduledTaskAgent
            result = await ScheduledTaskAgent(self.db, task, execution_mode="preflight").execute()
        except Exception as exc:
            return PreflightResult(False, {"mode": "scheduled_task_agent", "error": str(exc)[:500]}, ("preflight_exception",))
        gate = result.completion_gate or {}
        passed = result.status == "success" and gate.get("passed") is True
        return PreflightResult(
            passed=passed,
            result={
                "mode": "scheduled_task_agent", "full_run": True,
                "status": result.status, "summary": result.summary or result.text[:500],
                "completion_gate": gate, "tools_called": result.tools_called,
            },
            reasons=() if passed else tuple(gate.get("reasons", [])) or (result.error_message or "preflight_failed",),
        )

    def _execution_owner(self, context) -> str | None:
        if context.operation != "create":
            rows = self.db.table("scheduled_tasks").select("user_id").eq("id", context.resource_id).eq("org_id", self.org_id).limit(1).execute()
            return (rows.data or [{}])[0].get("user_id")
        return self.user_id

    async def _check_execution_scope(self, context, policy) -> tuple[str, ...]:
        """Reuse the execution boundary for cheap availability/identity checks; no tools run."""
        from services.agent.tool_executor import ToolExecutor
        from services.tools.runtime_context import refresh_context
        owner_id = self._execution_owner(context)
        if not owner_id:
            return ("task_owner_unavailable",)
        executor = ToolExecutor(
            db=self.db, user_id=owner_id, org_id=self.org_id, conversation_id=None,
            allowed_tool_names=frozenset(policy["allowed_tools"]), execution_mode="scheduled",
            tool_policy_snapshot=dict(policy), permission_mode="auto", task_id=context.resource_id,
            tool_entrypoint="model",
        )
        from services.scheduler.scheduled_task_workflow import bind_scheduled_catalog
        if not await bind_scheduled_catalog(executor, policy):
            return ("execution_authorization_unavailable",)
        runtime = executor.tool_runtime
        trusted = await refresh_context(executor, runtime.context(), runtime.registry)
        if not policy["allowed_tools"] and trusted.authorization_snapshot.get("access_denied_reason"):
            return ("execution_authorization_unavailable",)
        reasons = []
        for name in policy["allowed_tools"]:
            access = runtime.registry.check_access(name, trusted, policy=runtime.policy)
            if not access.allowed:
                reasons.append(f"{name}:{access.reason}")
        return tuple(reasons)

    def _resume_transaction(self):
        from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient, database_scope_from_client

        scope = database_scope_from_client(self.db)
        if scope is None:
            scope = DatabaseScope(self.user_id, self.org_id, DatabaseAccessKind.RUNTIME)
        if (scope.actor_user_id, scope.org_id) != (self.user_id, self.org_id):
            raise PermissionError("SCHEDULED_RESUME_IDENTITY_MISMATCH")
        return ScopedDatabaseClient(self.db, scope).transaction()

    def _lock_resume(self, tx, request):
        # Match 410 in order. Permission and Skill readers keep their original
        # scope; no external execution is performed while holding these rows.
        cur = tx._cursor
        context = request.context
        cur.execute("SET LOCAL lock_timeout = '2s'")
        cur.execute("""SELECT id FROM public.change_sets
                       WHERE org_id=%s AND id=%s AND resource_type='scheduled_task'
                         AND resource_id=%s AND operation=%s FOR UPDATE""",
                    (self.org_id, context.id, str(context.resource_id), context.operation))
        if not cur.fetchone():
            return False
        cur.execute("""SELECT task_id FROM public.scheduled_task_change_receipts
                       WHERE org_id=%s AND idempotency_key=%s FOR UPDATE""",
                    (self.org_id, request.idempotency_key))
        cur.execute("""SELECT user_id FROM public.scheduled_tasks
                       WHERE org_id=%s AND id=%s FOR UPDATE""", (self.org_id, context.resource_id))
        task = cur.fetchone()
        if not task:
            return False
        # Protect the editor's and execution owner's existing assignments
        # across the fresh grant checks and the RPC, without deriving rights.
        cur.execute("""SELECT user_id FROM public.org_member_assignments
                       WHERE org_id=%s AND user_id IN (%s, %s) AND is_primary
                       ORDER BY user_id FOR SHARE""", (self.org_id, self.user_id, task["user_id"]))
        return True

    async def commit(self, request: CommitRequest) -> CommitResult:
        if request.context.operation not in {"resume", "delete"}:
            return await self._commit_checked(request, self.db)
        from psycopg.errors import LockNotAvailable
        operation = request.context.operation
        try:
            with self._resume_transaction() as tx:
                if not await asyncio.to_thread(self._lock_resume, tx, request):
                    return CommitResult(False, None, conflict={"reason": f"{operation}_target_changed"})
                if operation == "delete":
                    from services.websocket_manager import active_task_identity
                    if not await asyncio.to_thread(active_task_identity, tx, self.user_id, self.org_id):
                        return CommitResult(False, None, conflict={"reason": "permission_revoked"})
                return await self._commit_checked(request, tx)
        except LockNotAvailable:
            return CommitResult(False, None, conflict={"reason": f"{operation}_lock_timeout"})

    async def _commit_checked(self, request: CommitRequest, tx) -> CommitResult:
        context = request.context
        # Permission can be revoked while planning or awaiting confirmation.
        authorization = await self.authorize(AuthorizeRequest(
            context=context, actor_id=self.user_id, actor_type="user",
        ))
        if not authorization.allowed:
            return CommitResult(False, None, conflict={"reason": "permission_revoked"})
        if context.operation == "resume":
            rows = self.db.table("scheduled_tasks").select(_RESUME_FIELDS).eq(
                "id", context.resource_id,
            ).eq("org_id", self.org_id).limit(1).execute()
            resource = (rows.data or [{}])[0] or {}
            revision = resource.get("revision")
            base = str(context.base_revision)
            if (type(revision) is not int or not 0 <= revision < 2**63
                    or not base.isascii() or not base.isdecimal() or len(base) > 19 or int(base) >= 2**63):
                return CommitResult(False, None, conflict={"reason": "resume_revision_invalid"})
            # With a changed revision the RPC can only replay a bound receipt or reject.
            if revision == int(base):
                reasons = await self._resume_checks(context, resource)
                if reasons:
                    return CommitResult(False, None, conflict={"reason": reasons[0]})
        response = tx.rpc("commit_scheduled_task_changeset", {
            "p_change_set_id": context.id,
            "p_org_id": self.org_id,
            "p_user_id": self.user_id,
            "p_task_id": context.resource_id,
            "p_operation": context.operation,
            "p_base_revision": int(context.base_revision),
            "p_definition": dict(context.proposed_snapshot),
            "p_idempotency_key": request.idempotency_key,
        }).execute()
        data = response.data if response else None
        if not isinstance(data, Mapping):
            raise RuntimeError("SCHEDULED_TASK_CHANGE_RESULT_INVALID")
        if data.get("outcome") == "conflict":
            return CommitResult(False, None, conflict=dict(data))
        if data.get("outcome") not in {"created", "updated", "paused", "resumed", "deleted", "duplicate"}:
            raise RuntimeError(str(data.get("error") or "SCHEDULED_TASK_CHANGE_FAILED"))
        result = data.get("result") if data["outcome"] == "duplicate" else data
        retention = {}
        if context.operation == "delete" and isinstance(result, Mapping) and result.get("retention") == "archived":
            retention = {"retention": "archived", "archived_at": result["archived_at"]}
        return CommitResult(
            applied=True,
            new_revision=str(data.get("new_revision")) if data.get("new_revision") is not None else None,
            receipt={"operation": context.operation, "task_id": context.resource_id, "outcome": data.get("outcome"), "task": data.get("task"), **retention},
        )

    async def restore(self, request: RestoreRequest) -> RestoreResult:
        return RestoreResult(False, None, conflict={"reason": "scheduled_task_restore_not_supported"})

    async def render(self, request: RenderRequest) -> RenderResult:
        diff = request.context.diff
        changed = [str(value.get("category")) for value in (diff.get("fields") or {}).values() if isinstance(value, Mapping)]
        title = f"定时任务{request.context.operation}变更"
        summary = f"将变更定时任务「{request.context.proposed_snapshot.get('name') or request.context.base_snapshot.get('name') or request.context.resource_id}」"
        if request.context.operation == "delete":
            summary += "。" + str(diff.get("retention_notice") or "删除后停止运行，历史摘要仍可查看，任务不可恢复。")
        return RenderResult(title=title, summary=summary, sections=[
            {"key": "diff", "title": "变更内容", "value": diff},
            {"key": "changed_categories", "title": "变更类别", "value": sorted(set(changed))},
        ])

    async def _is_self_target(self, target: Any) -> bool:
        if not isinstance(target, Mapping):
            return False
        if target.get("type") == "web":
            return target.get("user_id") == self.user_id
        if target.get("type") == "wecom_user" and target.get("wecom_userid"):
            result = self.db.table("wecom_user_mappings").select("wecom_userid").eq(
                "user_id", self.user_id,
            ).eq("org_id", self.org_id).eq(
                "wecom_userid", target["wecom_userid"],
            ).limit(1).execute()
            return bool(result.data)
        return False


class ScheduledTaskChangeSetService:
    """把 Planner + 适配器检查结果写入第一批 ChangeSet 内核。"""

    def __init__(self, db: Any, *, user_id: str, org_id: str) -> None:
        self.db = db
        self.user_id = str(user_id)
        self.org_id = str(org_id)
        self.adapter = ScheduledTaskChangeAdapter(db, user_id=user_id, org_id=org_id)

    async def begin(
        self, *, operation: str, proposed_snapshot: Mapping[str, Any],
        base_snapshot: Mapping[str, Any] | None = None, resource_id: str | None = None,
        idempotency_key: str | None = None,
        submission_mode: str = "proposal",
    ) -> dict[str, Any]:
        """先持久化可恢复的 ChangeSet，再后台执行耗时规划和只读试跑。"""
        operation = operation.lower().strip()
        if operation not in TASK_OPERATIONS:
            raise ScheduledTaskChangeError(f"不支持的定时任务操作: {operation}")
        if submission_mode not in {"proposal", "apply_if_allowed"}:
            raise ScheduledTaskChangeError("不支持的提交模式")
        base = task_snapshot(base_snapshot)
        repo = ChangeSetRepository(self.db)
        existing = repo.get_by_idempotency_key(org_id=self.org_id, idempotency_key=idempotency_key) if idempotency_key else None
        from services.scheduler.scheduled_task_workflow import stable_json_hash
        request_hash = stable_json_hash({
            "operation": operation, "resource_id": resource_id, "mode": submission_mode,
            "definition": dict(proposed_snapshot) if operation in {"create", "update"} else {},
        })
        if existing and submission_mode == "apply_if_allowed":
            submission = (existing.get("policy_snapshot") or {}).get("submission") or {}
            if (str(existing.get("created_by")) != self.user_id
                    or existing.get("resource_type") != TASK_RESOURCE_TYPE
                    or submission.get("request_hash") != request_hash):
                raise ScheduledTaskChangeError("该请求标识已绑定其他变更，请重新提交", status_code=409)
            return self._with_projection(existing, repo)
        # create 没有调用方提供的 resource_id。重复请求必须复用首个
        # ChangeSet 的资源标识，再用归一化后的用户请求进行比对。
        if existing and operation == "create":
            resource_id = str(existing.get("resource_id") or uuid4())
        elif operation == "create" and idempotency_key:
            resource_id = str(uuid5(NAMESPACE_URL, f"everydayai:scheduled-task:{self.org_id}:{idempotency_key}"))
        else:
            resource_id = str(resource_id or uuid4())
        base_revision = str((base_snapshot or {}).get("revision", 0))
        context = ChangeSetContext(
            id=str(uuid4()), org_id=self.org_id, resource_type=TASK_RESOURCE_TYPE,
            resource_id=resource_id, operation=operation, base_revision=base_revision,
            base_snapshot=base, proposed_snapshot=dict(proposed_snapshot), patch=(), diff={},
            policy_snapshot={"submission": {"mode": submission_mode}},
        )
        resolved = await self.adapter.resolve(ResolveRequest(context=context, intent=dict(proposed_snapshot)))
        normalized = await self.adapter.normalize(NormalizeRequest(context=context, proposed_snapshot=resolved.proposed_snapshot))
        normalized_snapshot = dict(normalized.proposed_snapshot)
        context = replace(context, proposed_snapshot=normalized_snapshot)
        if existing:
            if not _same_idempotent_request(
                existing, user_id=self.user_id, resource_id=resource_id,
                operation=operation, base_revision=base_revision,
                base=base, normalized_snapshot=normalized_snapshot,
            ):
                raise ScheduledTaskChangeError(
                    "该请求标识已绑定其他变更，请重新提交",
                    status_code=409,
                )
            return self._with_projection(existing, repo)
        if (base_snapshot or {}).get("archived_at"):
            raise ScheduledTaskChangeError("原任务已删除，不可恢复或修改", status_code=409)
        authorization = await self.adapter.authorize(AuthorizeRequest(context=context, actor_id=self.user_id, actor_type="user"))
        validation = await self.adapter.validate(ValidateRequest(context=context))
        if not authorization.allowed:
            raise ScheduledTaskChangeError("无权执行定时任务变更", status_code=403, details=list(authorization.reasons))
        if not validation.passed:
            raise ScheduledTaskChangeError("定时任务校验失败", details=list(validation.reasons))
        external = not await self.adapter._is_self_target(normalized_snapshot.get("push_target"))
        assessment = DefaultRiskPolicy().assess(
            resource_type=TASK_RESOURCE_TYPE, operation=operation,
            context={"destructive": operation == "delete", "external_effect": operation == "delete" or external,
                     "affects_many": normalized_snapshot.get("push_target", {}).get("type") == "multi", "tool_scope_expanded": operation == "create"},
        )
        diff = await self.adapter.diff(DiffRequest(context=context))
        create_payload = {
            "org_id": self.org_id, "resource_type": TASK_RESOURCE_TYPE, "resource_id": resource_id,
            "operation": operation, "base_revision": base_revision, "base_snapshot": base,
            "proposed_snapshot": normalized_snapshot, "patch": list(diff.patch), "diff": dict(diff.diff),
            "risk_level": assessment.level.value,
            "policy_snapshot": {**assessment.as_snapshot(), **authorization.policy_snapshot,
                                "submission": {"version": "scheduled_task.submit.v1", "mode": submission_mode,
                                               "actor_id": self.user_id, "request_hash": request_hash}},
            "plan_snapshot": None, "tool_policy_snapshot": None,
            "check_summary": {"authorization": {"passed": True, "reasons": []}, "validation": {"passed": True, "result": dict(validation.result), "reasons": []}, "preflight": {"pending": True}, "risk": assessment.as_snapshot()},
            "idempotency_key": idempotency_key or f"scheduled-task:{uuid4()}",
            "actor_id": self.user_id, "actor_type": "user",
            "audit_subject": {"user_id": self.user_id, "resource_type": TASK_RESOURCE_TYPE},
        }
        try:
            row = repo.create(create_payload)
        except ChangeSetIdempotencyConflict as exc:
            winner = exc.existing or (repo.get_by_idempotency_key(org_id=self.org_id, idempotency_key=idempotency_key) if idempotency_key else None)
            if winner and submission_mode == "apply_if_allowed" and str(winner.get("created_by")) == self.user_id and (
                (winner.get("policy_snapshot") or {}).get("submission") or {}
            ).get("request_hash") == request_hash:
                return self._with_projection(winner, repo)
            if winner and submission_mode == "proposal" and _same_idempotent_request(
                winner, user_id=self.user_id, resource_id=resource_id,
                operation=operation, base_revision=base_revision,
                base=base, normalized_snapshot=normalized_snapshot,
            ):
                return self._with_projection(winner, repo)
            raise ScheduledTaskChangeError(
                "该请求标识已绑定其他变更，请重新提交",
                status_code=409,
            ) from exc
        import asyncio
        if submission_mode == "apply_if_allowed" and operation in {"pause", "resume"}:
            await self.complete(str(row["id"]))
            row = repo.get(str(row["id"]), self.org_id)
        else:
            asyncio.create_task(self.complete(str(row["id"])))
        return self._with_projection(row, repo)

    async def complete(self, change_set_id: str) -> None:
        """推进 begin 已创建的同一条 ChangeSet；任何结果都只改变其状态。"""
        repo = ChangeSetRepository(self.db)
        service = ChangeSetService(repo)
        owns_planning = False
        try:
            row = repo.get(change_set_id, self.org_id)
            if row.get("status") != "draft":
                return
            await self._transition(service, change_set_id, "draft", "resolving", "planning_started")
            owns_planning = True
            context = ChangeSetContext(
                id=change_set_id, org_id=self.org_id, resource_type=TASK_RESOURCE_TYPE,
                resource_id=str(row["resource_id"]), operation=str(row["operation"]),
                base_revision=str(row["base_revision"]), base_snapshot=dict(row.get("base_snapshot") or {}),
                proposed_snapshot=dict(row.get("proposed_snapshot") or {}), patch=tuple(row.get("patch") or ()),
                diff=dict(row.get("diff") or {}), policy_snapshot=dict(row.get("policy_snapshot") or {}),
            )
            # 重新规划只生成待确认方案，不沿用失败请求的直提许可。
            if row.get("recovery_of_id"):
                policy = dict(context.policy_snapshot)
                policy.pop("submission", None)
                context = replace(context, policy_snapshot=policy)
            release = await self._build_release(context.operation, context.proposed_snapshot, context.policy_snapshot,
                                                base=context.base_snapshot, context=context)
            external = not await self.adapter._is_self_target(context.proposed_snapshot.get("push_target"))
            assessment = DefaultRiskPolicy().assess(
                resource_type=TASK_RESOURCE_TYPE, operation=context.operation,
                context={"destructive": context.operation == "delete", "external_effect": context.operation == "delete" or external,
                         "affects_many": context.proposed_snapshot.get("push_target", {}).get("type") == "multi",
                         "tool_scope_expanded": context.operation == "create" or _scope_expanded(context.base_snapshot, release.tool_policy)},
            )
            release = replace(
                release,
                candidate={**dict(release.candidate), "risk_info": assessment.as_snapshot()},
            )
            snapshot = dict(context.proposed_snapshot)
            if context.operation in {"create", "update"}:
                snapshot["execution_policy"] = dict(release.tool_policy)
                snapshot["plan_snapshot"] = release.as_dict()
            direct = (context.policy_snapshot.get("submission") or {}).get("mode") == "apply_if_allowed"
            if direct:
                from services.scheduler.task_submission import submission_assessment
                assessment = submission_assessment(
                    context.operation, context.base_snapshot, snapshot, self_target=not external,
                )
            release = replace(release, candidate={**dict(release.candidate), "risk_info": assessment.as_snapshot()})
            if context.operation in {"create", "update"}:
                snapshot["plan_snapshot"] = release.as_dict()
            context = replace(context, proposed_snapshot=snapshot, plan_snapshot=release.as_dict(), tool_policy_snapshot=release.tool_policy,
                              policy_snapshot={**context.policy_snapshot, **assessment.as_snapshot()})
            authorization = await self.adapter.authorize(AuthorizeRequest(context=context, actor_id=self.user_id, actor_type="user"))
            validation = await self.adapter.validate(ValidateRequest(context=context))
            diff = await self.adapter.diff(DiffRequest(context=context))
            context = replace(context, patch=diff.patch, diff=diff.diff)
            repo.enrich_proposal(
                change_set_id=change_set_id, org_id=self.org_id, expected_status="resolving",
                proposed_snapshot=context.proposed_snapshot, patch=list(context.patch), diff=context.diff,
                risk_level=assessment.level.value, policy_snapshot=context.policy_snapshot,
                plan_snapshot=release.as_dict(), tool_policy_snapshot=release.tool_policy,
                check_summary={"authorization": {"passed": True, "reasons": []}, "validation": {"passed": validation.passed, "result": dict(validation.result), "reasons": list(validation.reasons)}, "preflight": {"pending": True}, "risk": assessment.as_snapshot()},
            )
            await self._transition(service, change_set_id, "resolving", "proposed", "proposed")
            await self._record(repo, change_set_id, "authorization", authorization.allowed, authorization.policy_snapshot, authorization.reasons)
            if not authorization.allowed:
                await self._transition(service, change_set_id, "proposed", "failed", "authorization_failed", {"reasons": list(authorization.reasons)})
                return
            await self._transition(service, change_set_id, "proposed", "validating", "validation_started")
            await self._record(repo, change_set_id, "validation", validation.passed, validation.result, validation.reasons)
            if not validation.passed:
                await self._transition(service, change_set_id, "validating", "rejected", "validation_rejected", {"reasons": list(validation.reasons)})
                return
            await self._transition(service, change_set_id, "validating", "preflighting", "preflight_started")
            preflight = await self.adapter.preflight(PreflightRequest(context=context))
            await self._record(repo, change_set_id, "preflight", preflight.passed is True, preflight.result, preflight.reasons,
                               status="passed" if preflight.passed is True and preflight.result.get("full_run") is True else "skipped" if preflight.passed is True else "failed")
            if preflight.passed is True and direct and not assessment.requires_approval:
                await service.apply_requested(
                    change_set_id=change_set_id, org_id=self.org_id, actor_id=self.user_id, adapter=self.adapter,
                )
            else:
                await self._transition(service, change_set_id, "preflighting", "awaiting_approval" if preflight.passed is True else "rejected",
                                       "awaiting_approval" if preflight.passed is True else "preflight_rejected", {"reasons": list(preflight.reasons)})
        except Exception as exc:
            from services.scheduler.scheduled_task_workflow import PlanInputError

            # 仅记录受控校验原因。其他异常可能包含请求正文、模型输出或数据库信息。
            payload = {"error_type": type(exc).__name__}
            if isinstance(exc, PlanInputError):
                payload["error_message"] = str(exc)
            frame = exc.__traceback__
            while frame.tb_next:
                frame = frame.tb_next
            logger.warning(
                "scheduled_change_failed | change_set={} | source={}:{} | error={}",
                change_set_id, frame.tb_frame.f_code.co_name, frame.tb_lineno, payload,
            )
            try:
                current = repo.get(change_set_id, self.org_id)
                if owns_planning and current.get("status") in {"resolving", "proposed", "validating", "preflighting"}:
                    repo.transition(change_set_id=change_set_id, org_id=self.org_id, expected_status=current["status"], next_status="failed",
                                    actor_id=self.user_id, actor_type="system", event_type="planning_failed",
                                    payload=payload)
            except Exception:
                pass
        finally:
            try:
                from services.websocket_manager import ws_manager
                current = repo.get(change_set_id, self.org_id)
                await ws_manager.send_to_user(self.user_id, {"type": "changeset_updated", "payload": {"change_set_id": change_set_id, "status": current.get("status")}}, org_id=self.org_id)
            except Exception:
                pass

    async def propose(
        self,
        *,
        operation: str,
        proposed_snapshot: Mapping[str, Any],
        base_snapshot: Mapping[str, Any] | None = None,
        resource_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        operation = operation.lower().strip()
        if operation not in TASK_OPERATIONS:
            raise ScheduledTaskChangeError(f"不支持的定时任务操作: {operation}")
        base = task_snapshot(base_snapshot)
        repo = ChangeSetRepository(self.db)
        existing = (
            repo.get_by_idempotency_key(org_id=self.org_id, idempotency_key=idempotency_key)
            if idempotency_key else None
        )
        # create 没有外部 resource_id，首次请求会生成 UUID。重复请求必须先
        # 复用原 resource_id，否则即使表单完全相同也会被数据库误判为冲突。
        if existing and operation == "create":
            resource_id = str(existing.get("resource_id") or uuid4())
        elif operation == "create" and idempotency_key:
            # 在两个并发重复请求尚未看到对方行时，也必须生成同一个业务
            # resource_id；否则数据库无法识别它们是同一个 create 请求。
            resource_id = str(uuid5(
                NAMESPACE_URL,
                f"everydayai:scheduled-task:{self.org_id}:{idempotency_key}",
            ))
        else:
            resource_id = str(resource_id or uuid4())
        base_revision = str((base_snapshot or {}).get("revision", 0))
        context = ChangeSetContext(
            id=str(uuid4()), org_id=self.org_id, resource_type=TASK_RESOURCE_TYPE,
            resource_id=resource_id, operation=operation, base_revision=base_revision,
            base_snapshot=base, proposed_snapshot=dict(proposed_snapshot), patch=(), diff={},
            policy_snapshot={},
        )
        resolved = await self.adapter.resolve(ResolveRequest(context=context, intent=dict(proposed_snapshot)))
        normalized = await self.adapter.normalize(NormalizeRequest(context=context, proposed_snapshot=resolved.proposed_snapshot))
        normalized_snapshot = dict(normalized.proposed_snapshot)

        if existing:
            if not _same_idempotent_request(
                existing, user_id=self.user_id, resource_id=resource_id,
                operation=operation, base_revision=base_revision,
                base=base, normalized_snapshot=normalized_snapshot,
            ):
                raise ScheduledTaskChangeError(
                    "该请求标识已绑定其他变更，请重新提交",
                    status_code=409,
                )
            return self._with_projection(existing, repo)

        external = not await self.adapter._is_self_target(normalized_snapshot.get("push_target"))
        assessment = DefaultRiskPolicy().assess(
            resource_type=TASK_RESOURCE_TYPE,
            operation=operation,
            context={
                "destructive": operation == "delete",
                "external_effect": operation == "delete" or external,
                "affects_many": normalized_snapshot.get("push_target", {}).get("type") == "multi",
                "tool_scope_expanded": operation == "create" or bool(
                    set(_tool_scope(normalized_snapshot)) - set(_tool_scope(base))
                ),
            },
        )
        release = await self._build_release(operation, normalized_snapshot, assessment.as_snapshot(), base=base, context=context)
        # 工具范围由发布计划决定；对 update 重新比较一次，避免模型在计划阶段
        # 扩大工具白名单却仍沿用低风险标签。
        final_assessment = DefaultRiskPolicy().assess(
            resource_type=TASK_RESOURCE_TYPE,
            operation=operation,
            context={
                "destructive": operation == "delete",
                "external_effect": operation == "delete" or external,
                "affects_many": normalized_snapshot.get("push_target", {}).get("type") == "multi",
                "tool_scope_expanded": operation == "create" or _scope_expanded(base, release.tool_policy),
            },
        )
        assessment = final_assessment
        release = replace(
            release,
            candidate={**dict(release.candidate), "risk_info": assessment.as_snapshot()},
        )
        # 计划发布后，执行策略作为 ChangeSet 候选的一部分固化；提交 RPC
        # 只会消费这个明确字段，不会从模型输出临时推导权限。
        if operation in {"create", "update"}:
            normalized_snapshot["execution_policy"] = dict(release.tool_policy)
            normalized_snapshot["plan_snapshot"] = release.as_dict()
        context = replace(
            context,
            proposed_snapshot=normalized_snapshot,
            plan_snapshot=release.as_dict(),
            tool_policy_snapshot=release.tool_policy,
        )
        authorization = await self.adapter.authorize(AuthorizeRequest(context=context, actor_id=self.user_id, actor_type="user"))
        validation = await self.adapter.validate(ValidateRequest(context=context))
        if not authorization.allowed:
            raise ScheduledTaskChangeError("无权执行定时任务变更", status_code=403, details=list(authorization.reasons))
        if not validation.passed:
            raise ScheduledTaskChangeError("定时任务校验失败", details=list(validation.reasons))
        diff = await self.adapter.diff(DiffRequest(context=context))
        context = replace(
            context,
            patch=diff.patch,
            diff=diff.diff,
            policy_snapshot={**assessment.as_snapshot(), **authorization.policy_snapshot},
            check_summary={"authorization": authorization.reasons, "validation": validation.result},
        )
        preflight = await self.adapter.preflight(PreflightRequest(context=context))
        check_summary = {
            "authorization": {"passed": authorization.allowed, "reasons": list(authorization.reasons)},
            "validation": {"passed": validation.passed, "result": dict(validation.result), "reasons": list(validation.reasons)},
            "preflight": {"passed": preflight.passed is True, "result": dict(preflight.result), "reasons": list(preflight.reasons)},
            "risk": assessment.as_snapshot(),
        }
        create_payload = {
            "org_id": self.org_id, "resource_type": TASK_RESOURCE_TYPE, "resource_id": resource_id,
            "operation": operation, "base_revision": base_revision, "base_snapshot": base,
            "proposed_snapshot": normalized_snapshot, "patch": list(diff.patch), "diff": dict(diff.diff),
            "risk_level": assessment.level.value, "policy_snapshot": context.policy_snapshot,
            "plan_snapshot": release.as_dict(), "tool_policy_snapshot": release.tool_policy,
            "check_summary": check_summary, "idempotency_key": idempotency_key or f"scheduled-task:{uuid4()}",
            "actor_id": self.user_id, "actor_type": "user",
            "audit_subject": {"user_id": self.user_id, "resource_type": TASK_RESOURCE_TYPE},
        }
        try:
            row = repo.create(create_payload)
        except ChangeSetIdempotencyConflict as exc:
            if not idempotency_key:
                raise
            # 并发重复请求可能在规划阶段同时生成不同 release_id。以第一条
            # 已落库的候选为准，只比较用户请求身份，不把模型快照当成差异。
            winner = exc.existing or repo.get_by_idempotency_key(
                org_id=self.org_id, idempotency_key=idempotency_key,
            )
            if winner and _same_idempotent_request(
                winner, user_id=self.user_id, resource_id=resource_id,
                operation=operation, base_revision=base_revision,
                base=base, normalized_snapshot=normalized_snapshot,
            ):
                return self._with_projection(winner, repo)
            raise ScheduledTaskChangeError(
                "该请求标识已绑定其他变更，请重新提交",
                status_code=409,
            ) from exc
        change_set_id = str(row["id"])
        service = ChangeSetService(repo)
        await self._transition(service, change_set_id, "draft", "resolving", "resolved")
        await self._transition(service, change_set_id, "resolving", "proposed", "proposed")
        await self._record(repo, change_set_id, "authorization", authorization.allowed, authorization.policy_snapshot, authorization.reasons)
        await self._transition(service, change_set_id, "proposed", "validating", "validation_started")
        await self._record(repo, change_set_id, "validation", validation.passed, validation.result, validation.reasons)
        await self._transition(service, change_set_id, "validating", "preflighting", "preflight_started")
        await self._record(repo, change_set_id, "preflight", preflight.passed is True, preflight.result, preflight.reasons,
                           status="passed" if preflight.passed is True and preflight.result.get("full_run") is True else "skipped" if preflight.passed is True else "failed")
        if preflight.passed is not True:
            await self._transition(service, change_set_id, "preflighting", "rejected", "preflight_rejected", {"reasons": list(preflight.reasons)})
        else:
            await self._transition(service, change_set_id, "preflighting", "awaiting_approval", "awaiting_approval")
        return self._with_projection(repo.get(change_set_id, self.org_id), repo)

    async def _build_release(self, operation: str, snapshot: Mapping[str, Any], risk: Mapping[str, Any], *, base=None, context=None) -> PlanRelease:
        if operation in {"create", "update"}:
            from services.scheduler.task_submission import plan_inputs_unchanged
            from config.chat_tools import get_core_specs
            from services.scheduler.scheduled_task_workflow import planning_catalog
            from core.config import get_settings
            owner = None
            if context and getattr(get_settings(), "mcp_connectors_enabled", False) is True:
                if self.adapter._execution_owner(context) == self.user_id:
                    owner = self.user_id
            registry = await planning_catalog(self.db, self.org_id, owner) if owner else None
            managed = [s for s in registry.specs() if getattr(s, "managed_read", None)] if registry else []
            from services.scheduler.scheduled_evidence import text_only_contract
            framework = PlannerFramework(CapabilityRegistry.from_specs((*get_core_specs(org_id=self.org_id), *managed)),
                                         tool_free_contract=text_only_contract)
            if operation == "update" and base and plan_inputs_unchanged(base, snapshot):
                from services.scheduler.scheduled_evidence import approved_contract
                from services.scheduler.scheduled_task_workflow import ScheduledExecutionPolicy

                plan = base["plan_snapshot"]
                policy = ScheduledExecutionPolicy.from_dict(
                    base["execution_policy"], timeout_sec=base.get("timeout_sec") or 180,
                )
                approved_contract(plan, policy)
                saved = plan.get("candidate", plan)
                if isinstance(saved, Mapping) and saved.get("steps"):
                    candidate = PlanCandidate(
                        target={"resource_type": TASK_RESOURCE_TYPE, "operation": operation},
                        input_contract=saved.get("input_contract") or {}, output_contract=saved.get("output_contract") or {},
                        steps=tuple(PlanStep(
                            step_id=step["id"], intent=step["intent"], tools=tuple(step["tools"]),
                            input=step.get("input") or {}, required=step.get("required", True),
                            verification=step.get("verify") or "",
                        ) for step in saved["steps"]),
                        candidate_tools=tuple(base["execution_policy"]["allowed_tools"]),
                        verification_conditions=tuple(saved.get("verification_conditions") or ()), risk_info=dict(risk),
                    )
                    release = framework.release(candidate, execution_mode="scheduled")
                    retained = {**base["execution_policy"], **release.tool_policy,
                                "required_tools": sorted(policy.required_tools)}
                    return replace(release, tool_policy=retained)
                if policy.evidence_hash:
                    raise ValueError("scheduled_goal_snapshot_invalid")
            from services.scheduler.scheduled_task_workflow import create_plan
            legacy_plan, legacy_policy = await create_plan(db=self.db, org_id=self.org_id, definition=dict(snapshot),
                                                           registry=registry, owner=owner)
            candidate = PlanCandidate(
                target={"resource_type": TASK_RESOURCE_TYPE, "operation": operation},
                input_contract=legacy_plan.get("input_contract") or {"type": "scheduled_task_definition"},
                output_contract=legacy_plan["output_contract"],
                steps=tuple(PlanStep(
                    step_id=str(step.get("id") or f"step-{index}"), intent=str(step.get("intent") or "执行任务"),
                    tools=tuple(step.get("tools") or []), required=step["required"],
                    verification=str(step.get("verify") or ""),
                ) for index, step in enumerate(legacy_plan.get("steps") or [], start=1)),
                candidate_tools=tuple(sorted(legacy_policy.allowed_tools)),
                verification_conditions=tuple(legacy_plan.get("verification_conditions") or []),
                risk_info=dict(risk),
            )
            # legacy_plan 已由 scheduled_task_workflow 的白名单校验过；这里再次经过通用 Registry。
            release = framework.release(candidate, execution_mode="scheduled")
            return replace(release, tool_policy={
                **release.tool_policy,
                **({"managed_capabilities": dict(legacy_policy.managed_capabilities)}
                   if legacy_policy.managed_capabilities else {}),
                "allow_empty_result": legacy_policy.allow_empty_result,
                **({"evidence_hash": legacy_policy.evidence_hash} if legacy_policy.evidence_hash else {}),
            })
        candidate = PlanCandidate(
            target={"resource_type": TASK_RESOURCE_TYPE, "operation": operation},
            input_contract={"type": "scheduled_task_definition"}, output_contract={"result": "change_set"},
            steps=(), candidate_tools=(), verification_conditions=("提交时再次校验 revision",), risk_info=dict(risk),
        )
        return PlannerFramework(CapabilityRegistry()).release(candidate, execution_mode="scheduled")

    async def _transition(self, service: ChangeSetService, change_set_id: str, expected: str, target: str, event: str, payload: Mapping[str, Any] | None = None) -> None:
        repo = service.repository
        repo.transition(change_set_id=change_set_id, org_id=self.org_id, expected_status=expected, next_status=target,
                       actor_id=self.user_id, actor_type="user", event_type=event, payload=payload)

    async def _record(self, repo: ChangeSetRepository, change_set_id: str, key: str, passed: bool, result: Mapping[str, Any], reasons: Any, *, status: str | None = None) -> None:
        repo.record_check(change_set_id=change_set_id, org_id=self.org_id, check_type=key,
                          check_key=key, status=status or ("passed" if passed else "failed"),
                          input_data={}, result={**dict(result), "reasons": list(reasons)},
                          actor_id=self.user_id, actor_type="user")

    def _with_projection(self, row: dict[str, Any], repo: ChangeSetRepository) -> dict[str, Any]:
        row = dict(row)
        row["checks"] = repo.list_checks(str(row["id"]), self.org_id)
        return row


def outdated_archive_request(row: Mapping[str, Any]) -> bool:
    if (row.get("resource_type"), row.get("operation"), row.get("status")) != (
            "scheduled_task", "delete", "awaiting_approval"):
        return False
    diff = row.get("diff")
    version = diff.get("archive_contract_version") if isinstance(diff, Mapping) else None
    return type(version) is not int or version != 1


def build_change_set_approval_actions(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    status = str(row.get("status"))
    actions: list[dict[str, Any]] = []
    if status == "awaiting_approval":
        if not outdated_archive_request(row):
            actions.append({"action": "confirm", "enabled": True, "method": "POST", "path": f"/api/change-sets/{row.get('id')}/confirm"})
        actions.append({"action": "reject", "enabled": True, "method": "POST", "path": f"/api/change-sets/{row.get('id')}/cancel"})
    elif status in {"draft", "resolving", "proposed", "validating", "preflighting"}:
        actions.append({"action": "cancel", "enabled": True, "method": "POST", "path": f"/api/change-sets/{row.get('id')}/cancel"})
    return actions
