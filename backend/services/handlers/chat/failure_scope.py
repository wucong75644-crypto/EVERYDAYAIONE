"""Scope of a failed proposal, with separate entrypoint eligibility. This does not grant dispatch or retries."""

from services.task_execution.request_resolution import ordinary_chat
from services.tools.argument_validation import proposal_input
from services.tools.feedback import SourceChanged
from services.tools.resource_access import ResourceAccessError
from services.tools.result import ToolResult

from . import content_tools


# Only host rejections before dispatch. Image repair, saved binding changes,
# missing authority and unknown outcomes retain their existing barriers.
_LOCAL_INPUT = {
    "CHAT_INPUT_RANGE_INVALID",
    "CHAT_INPUT_RANGE_AMBIGUOUS",
    "CHAT_INPUT_MAPPING_INVALID",
    "CHAT_INPUT_SOURCE_INVALID",
    "CHAT_INPUT_SOURCE_UNAVAILABLE",
    "CHAT_INPUT_TARGET_CONFLICT",
    "CHAT_INPUT_SOURCE_CONFLICT",
    "CHAT_INPUT_MAPPING_REQUIRED",
    "CHAT_INPUT_FILE_CODE_REQUIRED",
    "CHAT_SOURCE_SELECTION_CONFLICT",
    "CHAT_SOURCE_TEXT_INVALID",
    "CHAT_SOURCE_TOO_LARGE_SELECT_FEWER_FRAGMENTS",
    "CHAT_SOURCE_UNAVAILABLE_OR_AMBIGUOUS",
    "CHAT_SOURCE_OVERLAPPING_UNITS_SELECT_COMPLETE_ITEM",
    "CONTENT_OBJECT_UNAVAILABLE_OR_CHANGED",
    "CONTENT_BASE_VERSION_CHANGED",
    "CONTENT_ITEM_UNAVAILABLE",
    "CONTENT_SOURCE_REQUIRED",
}


def _observation(call, result, *, returned_read_errors):
    if not isinstance(result, ToolResult):
        return False
    decision, execution = result.decision, result.execution
    if (
        result.audit.get("tool_call_id") != call["id"]
        or result.audit.get("tool_name") != call["name"]
        or execution.cancelled
        or execution.cached
        or execution.replayed
        or execution.status not in ("not_started", "succeeded", "failed")
        or result.status == "confirmation_required"
        or result.business_facts().get("submission_state") == "confirmation_required"
        or result.metadata.get("accepted")
        or result.metadata.get("submission_state")
    ):
        return False
    # The resource policy may have rejected this item before a handler existed.
    # A rejection never licenses a fallback operation.
    if decision.outcome != "allow":
        return (
            isinstance(result.exception, ResourceAccessError)
            and result.exception.code == "RESOURCE_ACTION_DENIED"
            and execution.status == "not_started"
            and not execution.handler_started
        )
    return (
        decision.operation in ("read", "analysis")
        and decision.risk_level == "safe"
        and (
            "unknown" not in decision.effects
            or (
                decision.operation == "read"
                and (result.status in ("success", "empty") or (
                    returned_read_errors and result.status in ("error", "timeout")
                    and result.error is not None and result.error.category == "tool"
                ))
                and execution.status == "succeeded"
                and execution.handler_started
            )
        )
    )


def local_failures(runtime, results, direct_errors, rejected, proposal, original_inputs, *, recovery_only):
    """Require live, independently successful work in the same verified input window."""
    from services.task_execution.model_directed import enabled

    if recovery_only or len(results) < 2 or not (ordinary_chat(runtime) or enabled(runtime)):
        return set()
    projection = getattr(runtime, "workflow_projection", None)
    if isinstance(projection, dict) and projection.get("kind") == "main_images":
        return set()
    rejected_ids = {row[0]["id"] for row in rejected}
    for call, *_ in rejected:
        if (
            not ordinary_chat(runtime)
            or direct_errors.get(call["id"], (None,))[0] not in _LOCAL_INPUT
            or call["name"] in content_tools.MEDIA_TOOLS
        ):
            return set()
    return independent_failures(results, rejected_ids, proposal, original_inputs)


def independent_failures(results, rejected_ids, proposal, original_inputs, *, returned_read_errors=False):
    """Both loops require live outcomes, stable inputs and a genuinely independent success."""
    failed, successes = set(), set()
    calls = [row[0] for row in results]
    from services.task_execution.direct_loop import content_reference

    documents = {}
    if len(original_inputs) != len(results):
        return set()
    for call, result, error, _ in results:
        key = call["id"]
        if original_inputs.get(key) != (call["name"], call.get("arguments")):
            return set()
        try:
            args = proposal_input(call, proposal)
        except (TypeError, ValueError, RecursionError):
            return set()
        if not isinstance(args, dict):
            return set()
        ref = content_reference(call["name"], args)
        if ref is not None:
            if not isinstance(ref, dict):
                return set()
            identity = ref.get("artifact_id") or ref.get("content_ref")
            if not isinstance(identity, str) or not identity:
                return set()
            documents.setdefault(identity, set()).add(key)
        if key in rejected_ids:
            failed.add(key)
            continue
        if not _observation(call, result, returned_read_errors=returned_read_errors):
            return set()
        execution = result.execution
        if bool(error) != result.is_failure:
            return set()
        if not error:
            if (
                execution.status == "succeeded"
                and execution.handler_started
                and result.status in ("success", "empty")
            ):
                successes.add(key)
            else:
                return set()
            continue
        if isinstance(result.exception, (SourceChanged, ResourceAccessError)):
            if execution.handler_started or execution.status != "not_started":
                return set()
            if (
                isinstance(result.exception, ResourceAccessError)
                and result.exception.code != "RESOURCE_ACTION_DENIED"
            ):
                return set()
        elif result.exception is not None or execution.status != "succeeded" or not execution.handler_started:
            return set()
        failed.add(key)

    if not failed or not successes:
        return set()
    affected = content_tools.dependent_ids(calls, failed, proposal_arguments=proposal)
    # A read-only sibling may also rely on the same unavailable document.
    for consumers in documents.values():
        if consumers & affected:
            affected.update(consumers)
    return failed if not successes.intersection(affected) else set()


def notice():
    return {
        "role": "system",
        "content": (
            "本批有局部失败。按原调用编号核对回执，保留已完成项，不要重做。"
            "依赖失败项的操作先等待，核对原目标、参数和引用版本；缺少权限或输入时请用户补充。"
            "只继续无依赖且已获授权的步骤。受理或结果未知时先核对原单，不要重发。"
        ),
    }
