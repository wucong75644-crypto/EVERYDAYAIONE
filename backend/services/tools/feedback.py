"""Public vocabulary for ToolError.kind on exceptions. Never infer from diagnostics."""
import asyncio

from psycopg import Error as DatabaseError


class LeaseExpired(TimeoutError):
    pass


class BudgetExhausted(TimeoutError):
    pass


class AcceptanceUnknown(RuntimeError):
    pass


class ArgumentScopeDenied(PermissionError):
    pass


class SourceChanged(PermissionError):
    pass


class DuplicateInvocation(PermissionError):
    pass


class ReplayScopeDenied(PermissionError):
    pass


class ModelArgumentError(ValueError):
    code = "MODEL_TOOL_ARGUMENTS_INVALID"


# Stable lookup key -> public category, reason, conditional recovery.
FEEDBACK = {
    "MCP_REPLAY_UNVERIFIED": ("verification", "无法核实原读取结果或引用已失效。", "请核对原任务和当前授权，不自动重新派发。"),
    "REQUEST_ACTION_RESTRICTED": ("access", "该操作超出用户本轮指定的范围。", "当前范围不支持此次操作。"),
    "replay_resource_scope_mismatch": ("access", "历史结果的文件超出当前工作区范围。", "请核对获准资源。"),
    "TOOL_ARGUMENT_SCOPE_DENIED": ("access", "参数中的身份或任务范围与当前授权不符。", "请使用当前会话的授权范围，不要指定其他身份。"),
    "CHAT_SOURCE_CHANGED": ("verification", "执行输入与已保存的来源不一致。", "请先核对原始内容和目标。"),
    "TOOL_DUPLICATE_INVOCATION": ("duplicate", "本次调用已登记，未重复执行。", "请核对原调用的结果，不要重新提交。"),
    "TASK_REVISION_CHANGED": ("task", "任务版本已变化。", "请先核对最新要求和已有进度。"),
    "TOOL_NOT_ACCEPTED": ("submission", "请求未受理。", "请核对请求条件。"),
    "TOOL_ACCEPTANCE_UNKNOWN": ("uncertain", "无法确认请求是否已受理。", "请先核对原单，不要重复执行。"),
    "TASK_USER_INPUT_CHANGED": ("task", "用户已追加要求。", "先核对最新要求和原有进度。"),
    "TASK_LEASE_EXPIRED": ("task", "本次任务的执行时限已到。", "继续前需重新核实任务状态和执行资格。"),
    "BUDGET_EXHAUSTED": ("budget", "本轮执行预算已用完。", "先确认剩余工作和可用预算。"),
    "TOOL_TIMEOUT": ("timeout", "等待工具响应超时。", "继续前请核实实际结果。"),
    "TOOL_PERMISSION_DENIED": ("access", "当前权限不允许这项操作。", "请先确认所需权限。"),
    "TASK_SUBMISSION_BLOCKED": ("verification", "无法核实当前任务的执行条件。", "请先核实任务状态和授权。"),
    "TASK_CANCELLED": ("cancelled", "本次执行已取消。", "继续前请核实已有结果。"),
    "TOOL_PREVIOUS_UNCERTAIN": ("uncertain", "此前调用的结果尚未确定。", "请核对原单或已有记录，不要重复执行。"),
    "confirmation_expired": ("confirmation", "确认等待已超时。", "请核对原请求，不要自动补发批准。"),
    "confirmation_unconfirmed": ("confirmation", "无法核实本次操作的确认结果。", "请核对原请求，不要推断用户已同意或拒绝。"),
    "confirmation_rejected": ("confirmation", "未获得本次操作的确认。", "请尊重用户选择，不要自动重发。"),
    "TOOL_CONFIRMATION_REQUIRED": ("confirmation", "此操作需要确认。", "请等待明确确认。"),
    "TOOL_POLICY_DENIED": ("policy", "当前条件不允许使用这项工具。", "请核对工具的可用范围。"),
    "TOOL_ARGUMENTS_INVALID": ("arguments", "工具参数不符合要求。", "请按工具定义核对参数。"),
    "TOOL_OUTCOME_UNKNOWN": ("uncertain", "操作结果尚未确定。", "请核对原单或已有记录，不要重复执行。"),
    "TOOL_EXECUTION_FAILED": ("execution", "工具执行失败。", "请先核对任务进度和已有结果。"),
}


def classify(error, *, handler_started=None):
    from services.task_execution.contracts import TaskError
    from .result import UncertainToolInvocationError
    if isinstance(error, UncertainToolInvocationError):
        return "TOOL_PREVIOUS_UNCERTAIN"
    if isinstance(error, TaskError):
        if error.args in (("TASK_USER_INPUT_CHANGED",), ("TASK_USER_CHANGE_REVIEW_REQUIRED",)):
            return "TASK_USER_INPUT_CHANGED"
        if error.args == ("TASK_SANDBOX_PREVIOUS_EXECUTION_UNCERTAIN",):
            return "TOOL_PREVIOUS_UNCERTAIN"
        if error.args == ("TASK_REVISION_STALE",):
            return "TASK_REVISION_CHANGED"
        if error.args == ("VIDEO_ACCEPTANCE_UNCONFIRMED",):
            return "TOOL_ACCEPTANCE_UNKNOWN"
        if error.args == ("TASK_BUDGET_EXHAUSTED",):
            return "BUDGET_EXHAUSTED"
        if error.args == ("TASK_SUBMISSION_BLOCKED",):
            return "TASK_SUBMISSION_BLOCKED"
    if handler_started is False and isinstance(error, DatabaseError):
        return "TASK_SUBMISSION_BLOCKED"
    for cls, code in (
        (asyncio.CancelledError, "TASK_CANCELLED"), (LeaseExpired, "TASK_LEASE_EXPIRED"),
        (BudgetExhausted, "BUDGET_EXHAUSTED"), (TimeoutError, "TOOL_TIMEOUT"),
        (ArgumentScopeDenied, "TOOL_ARGUMENT_SCOPE_DENIED"),
        (SourceChanged, "CHAT_SOURCE_CHANGED"), (DuplicateInvocation, "TOOL_DUPLICATE_INVOCATION"),
        (AcceptanceUnknown, "TOOL_ACCEPTANCE_UNKNOWN"),
        (ReplayScopeDenied, "replay_resource_scope_mismatch"),
    ):
        if isinstance(error, cls):
            return code
    return "TOOL_EXECUTION_FAILED"


def denial_code(decision):
    if decision.reason == "request_action_restricted":
        return "REQUEST_ACTION_RESTRICTED"
    if decision.outcome == "require_confirmation":
        return "TOOL_CONFIRMATION_REQUIRED"
    if decision.reason in {"confirmation_rejected", "confirmation_expired", "confirmation_unconfirmed"}:
        return decision.reason
    if decision.reason == "identity_or_authorization_unavailable":
        return "TASK_SUBMISSION_BLOCKED"
    if decision.reason.partition(":")[0] == "business_permission_required":
        return "TOOL_PERMISSION_DENIED"
    return "TOOL_POLICY_DENIED"


def feedback(code, state, *, model=False):
    category, reason, recovery = FEEDBACK[code]
    prefix = f"[{category}/{code} execution={state}] " if model else ""
    if category in {"uncertain", "duplicate"}:
        return prefix + reason + recovery
    if state == "uncertain":
        return prefix + reason + "外部执行结果尚未确定，请核对原单或已有记录，不要重复执行。"
    return prefix + reason + ("本次未执行。" if state == "not_started" else "") + recovery
