"""Fold completed, host-owned observations into the existing repeated-batch guard."""

from services.task_execution.reducer import digest
from services.tools.spec import thaw


REASONS = {
    'read': '读取请求和回执持续重复，已结束本轮探索。',
    'resource': '当前资源范围或目标无法继续核实，已停止相关工具调用。',
    'empty': '当前可见范围内反复查找没有新增匹配，已停止查找。',
    'candidates': '工具查找没有新增候选，已停止重复查找。',
    'restricted': '重复请求的操作超出本轮允许范围，相关操作未启动。',
}


def discovery_result(results):
    """Keep each host receipt aligned with its proposal in the ordered batch."""
    if any(row.get('mode') in ('browse', 'usage', 'recovery') for row in results):
        return None  # Read-only pages cannot establish a repeated candidate search.
    statuses = {row.get('status') for row in results}
    if all(row.get('code') == 'CHAT_CONTENT_CONTROL_UNAVAILABLE' for row in results):
        return None  # unavailable authority cannot prove an unchanged candidate scope
    if statuses == {'no_match'}:
        return 'empty', []
    if statuses <= {'no_match', 'check_next_turn', 'ready', 'mixed', 'hosted', 'prerequisite'} and (
            statuses & {'check_next_turn', 'ready', 'mixed'}):
        # Keep the ordered per-item states in the evidence. A changed candidate
        # (e.g. loading completed) must break an otherwise repeated lookup.
        return 'candidates', [(row['status'], row['tools']) for row in results]
    return None  # corrections, revision requests and other control barriers own their recovery


def denial_result(denied):
    return 'restricted', sorted({(call['name'], result.decision.operation, result.error.kind)
                                 for call, result, _, _ in denied.values()})


def scope_identity(runtime, context, limit=None):
    """Comparison only. Neither the scope nor a grant can be restored from this hash."""
    from services.task_execution.request_resolution import binding
    from services.task_execution.request_window import effective_limit

    if context.authorization_snapshot.get('access_denied_reason'):
        return None
    return _identity([
        (binding(runtime) or {}).get('target'),
        context.actor_user_id, context.org_id, context.workspace_owner_id, context.context_scope,
        effective_limit(context.action_limit, limit), context.permission_mode,
        sorted(context.authorized_tool_names) if context.authorized_tool_names is not None else None,
        thaw(context.authorization_snapshot), thaw(context.feature_flags),
        thaw(context.resource_access), thaw(context.resource_versions), thaw(context.resource_manifest),
    ])


def _identity(value):
    try:
        return digest(value)
    except (TypeError, ValueError, RecursionError):
        return None


def observation(scope, offer, proposal, outcome):
    visible = [sorted(offer.functions), sorted(offer.hosted), offer.target] if offer else None
    boundary, evidence = _identity([scope, visible]), _identity(outcome)
    if boundary and evidence:
        return boundary, proposal, evidence
    return None


def restore(window, fingerprint):
    if not isinstance(window, list) or not 0 < len(window) <= 6:
        return ()
    import re
    for row in window:
        if not isinstance(row, (tuple, list)) or len(row) != 3 or not all(
                isinstance(k, str) and re.fullmatch('[a-f0-9]{64}', k) for k in row):
            return ()
    return tuple(map(tuple, window)) if digest(window[-1]) == fingerprint else ()


def extend(window, observation):
    scope, proposal, evidence = observation
    if any(old_scope != scope or (old_call == proposal and old_evidence != evidence)
           for old_scope, old_call, old_evidence in window):
        return (observation,)
    return (*window[-5:], observation)


def result_facts(results):
    """Two independent checks share only immutable definitions within this batch."""
    from functools import cache
    from services.tools.catalog import build_capability_catalog
    catalog = cache(build_capability_catalog)
    return resource_result(results, catalog=catalog), independent_reads(results, catalog=catalog)


def resource_result(results, *, catalog=None):
    """Only retries classified by the resource owner are comparable across checkpoints."""
    from services.tools.result import ToolResult
    if len(results) != 1:
        return None
    call, result, failed, _ = results[0]
    if not isinstance(result, ToolResult):
        return None
    if result.status == 'confirmation_required' or result.execution.status == 'uncertain':
        return None
    if failed:
        key = getattr(result.exception, '_resource_failure_key', None)
        if isinstance(key, str) and result.execution.status == 'not_started':
            return 'resource', key
    elif (result.execution.status == 'succeeded' and not result.execution.cancelled
          and (result.resource_revision or read_only([call], catalog=catalog))):
        artifacts = result.artifacts
        if artifacts.emit_payloads or artifacts.form or artifacts.file_ref or artifacts.image_url:
            return None
        return 'read', [result.status, result.resource_revision, result.workspace_sources,
                        result.model_content('chat')]
    return None


def pattern(window):
    """A repeated cycle first returns feedback. A complete further cycle confirms it."""
    for width in (1, 2):
        last = window[-width:]
        if len(window) >= 2 * width and window[-2 * width:-width] == last:
            if len(window) >= 3 * width and window[-3 * width:-2 * width] == last:
                return 'stop'
            return 'nudge'
    return 'continue'


def notice():
    return {'role': 'system', 'content': '{"tool_call_progress":"unchanged"}'}


def can_wrap(runtime):
    return (getattr(runtime, 'task_execution_state', None) is None
            and getattr(runtime, 'task_requirement_review', None) is None)


def read_only(calls, *, catalog=None):
    """Keep the hard stop for unknown or potentially effectful proposals."""
    from services.tools.catalog import build_capability_catalog

    registry = (catalog or build_capability_catalog)()
    return all((spec := registry.get(call['name'])) is not None
               and 'unknown' not in spec.effects
               and spec.policy_rules.operation == 'read' and not spec.policy_rules.optional_effects
               and not spec.policy_rules.action_rule for call in calls)


def authorization_stop(results):
    """Missing authority is terminal. An action-specific denial is not."""
    from services.tools.resource_access import ResourceAccessError
    for _, result, _, _ in results:
        error = getattr(result, 'exception', None)
        if (isinstance(error, ResourceAccessError) and error.recovery == 'stop'
                and error.code in {'RESOURCE_AUTHORIZATION_UNAVAILABLE', 'RESOURCE_AUTHORIZATION_EXPIRED'}):
            return error.code + '：当前资源授权已失效或无法核验，请重新确认授权后继续。'
    return ''


def independent_reads(results, *, catalog=None):
    from services.tools.result import ToolResult
    return bool(results) and all(
        isinstance(result, ToolResult) and result.status != 'confirmation_required'
        and result.execution.status in ('not_started', 'succeeded', 'failed')
        for _, result, _, _ in results
    ) and read_only([call for call, _, _, _ in results], catalog=catalog)
