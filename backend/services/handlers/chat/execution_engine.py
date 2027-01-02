"""通道无关的 Chat 模型流与工具循环执行内核。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable

from loguru import logger

from . import tool_progress

from schemas.message import ContentPart, TextPart
from services.handlers.chat.execution_sink import (
    CollectingExecutionSink,
    ExecutionSink,
)
from services.handlers.chat.outcome_builder import build_content_parts
from services.handlers.chat.stream_session import StreamTotals
from services.handlers.chat.stream_finalize import _build_digest
from services.handlers.tool_digest import record_hidden_receipt
from services.handlers.chat.stream_setup import prepare_chat_stream
from services.handlers.chat.tool_loop import (
    append_tool_images,
    apply_tool_results,
    build_running_step,
    mark_undispatched,
    with_start_feedback,
    compact_tool_context,
    current_tool_context,
    prepare_tool_turn,
    public_tool_step,
)
from services.handlers.chat_tool_mixin import accumulate_tool_call_delta
from services.conversation_commands import (
    CommandType,
    ConversationCommand,
    SafePoint,
)
from services.conversation_turn_runtime import ConversationTurnRuntime
from services.conversation_state import ConversationState, ConversationStopRequested
from services.skills.runtime import (ACTIVATE_SKILL, DEACTIVATE_SKILL,
    DEACTIVATE_SKILL_SCHEMA, SKILL_CONTROL_TOOLS, control_result, READ_SKILL_ASSET, READ_SKILL_ASSET_SCHEMA)
from services.skills.selection import SkillSelection
from services.skills.feedback import skill_step
from services.handlers.chat import content_tools, tool_argument_repairs
from services.task_execution import content_objects
from services.task_execution.model_directed import RETIRED_IMAGE_SAVE


@dataclass(frozen=True)
class ChatExecutionRequest:
    content: list[ContentPart]
    user_id: str
    conversation_id: str
    task_id: str
    message_id: str
    model_id: str
    context_anchor: Any
    model_request_id: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    selected_skill: SkillSelection | None = None
    permission_mode: str = "auto"
    needs_google_search: bool = False
    calculate_credits: bool = True
    execution_scope: Any = None
    replay_context: dict[str, Any] | None = None
    thinking_effort: str | None = None
    thinking_mode: str | None = None
    retry_context: Any = None
    on_model_retry: Callable[[str, int], Awaitable[None]] | None = None
    steer_reader: Callable[[], str | None] | None = None
    on_cancel: Callable[
        [list[dict[str, Any]], list[dict[str, Any]], str, str, str],
        Awaitable[None],
    ] | None = None


@dataclass(frozen=True)
class ChatExecutionResult:
    parts: list[ContentPart]
    content_blocks: list[dict[str, Any]]
    usage: dict[str, Any]
    credits_cost: int
    tool_digest: dict[str, Any] | None
    replay_context: dict[str, Any] | None = None
    model_id: str | None = None
    retry_context: Any = None


_REPEATED_TOOL_CALL_NUDGE = (
    "[运行时提示] 你刚刚再次请求了完全相同的工具调用。"
    "已受理或结果未知的操作须核实原单，不能重复提交。"
)
_REPEATED_TOOL_CALL_STOP = (
    "检测到模型连续重复相同的工具调用，已停止执行以避免重复副作用。"
    "请基于已经获得的工具结果调整后续处理。"
)


@dataclass
class _RepeatedToolCallGuard:
    """追踪连续相同的工具批次；状态可随 Actor checkpoint 恢复。"""

    _last_fingerprint: str = ""
    _consecutive_count: int = 0
    _input_revision: str | None = None
    _window: tuple[tuple[str, str, str], ...] = ()
    _prior: tuple[tuple[str, str, str], ...] = field(default=(), init=False)
    _proposal: str = field(default="", init=False)
    _stop_code: str = field(default="", init=False)
    _stop_scope: str = field(default="", init=False)

    @classmethod
    def from_replay_context(
        cls, replay_context: dict[str, Any] | None,
    ) -> "_RepeatedToolCallGuard":
        state = (replay_context or {}).get("repeated_tool_call_guard")
        if not isinstance(state, dict):
            return cls()
        fingerprint = state.get("fingerprint")
        count = state.get("consecutive_count")
        if (
            not isinstance(fingerprint, str)
            or len(fingerprint) != 64
            or not isinstance(count, int)
            or isinstance(count, bool)
            or count not in {1, 2}
        ):
            return cls()
        revision = state.get('input_revision')
        guard = cls(fingerprint, count, revision if isinstance(revision, str) else None)
        # Legacy stop codes only attested identical results, not repeated actions.
        guard._window = tool_progress.restore(state.get('observations'), fingerprint)
        if guard._window:
            code, scope = state.get('stop_code'), state.get('stop_scope')
            if (guard._input_revision and tool_progress.pattern(guard._window) == 'stop'
                    and isinstance(code, str) and code in tool_progress.REASONS
                    and isinstance(scope, str) and re.fullmatch('[a-f0-9]{64}', scope)):
                guard._stop_code, guard._stop_scope = code, scope
            elif code or scope or not guard._input_revision:
                guard.reset()
        return guard

    def observe(self, calls, *, input_revision=None, exploring=False, proposal=None):
        if input_revision is not None and input_revision != self._input_revision:
            self.reset()
            self._input_revision = input_revision
        self._prior, self._window = self._window, ()
        self._stop_code = self._stop_scope = ""
        from services.tools.argument_validation import batch_fingerprint
        pure_lookup = calls and all(c['name'] == content_tools.DISCOVER for c in calls)
        self._proposal = batch_fingerprint(calls, proposal=proposal) if len(calls) == 1 or pure_lookup else ""
        if exploring:
            # Reads can acquire new evidence even at identical arguments.
            self._last_fingerprint, self._consecutive_count = "", 0
            return "continue"
        return self._advance(self._fingerprint(calls, proposal=proposal))

    def observe_result(self, runtime, context, offer, outcome, *, limit=None):
        if not self._proposal or not outcome or context is None or not tool_progress.can_wrap(runtime):
            return
        scope = tool_progress.scope_identity(runtime, context, limit)
        if scope is None:
            return
        row = tool_progress.observation(scope, offer, self._proposal, outcome)
        if row is None:
            return
        self._window = tool_progress.extend(self._prior, row)
        self._last_fingerprint, self._consecutive_count = tool_progress.digest(row), 1
        self._proposal, self._prior = "", ()
        action = tool_progress.pattern(self._window)
        if action == "stop":
            self._stop_code, self._stop_scope = outcome[0], scope
        elif len(self._window) >= 2 and self._window[-2][2] == row[2]:
            # The same result for a different proposal is feedback only.
            return "nudge"
        return action

    async def stop_reason(self, revision, runtime, handler, prepared, request=None):
        if not self._stop_code or revision != self._input_revision:
            return ""
        from services.tools import build_legacy_catalog
        from services.task_execution.request_window import chat_action_limit
        live = await current_tool_context(handler, prepared, build_legacy_catalog())
        limit = chat_action_limit(runtime, request, prepared)
        if live is None or self._stop_scope != tool_progress.scope_identity(runtime, live, limit):
            self.reset()
            return ""
        return tool_progress.REASONS[self._stop_code]

    def reset(self):
        self._last_fingerprint = self._stop_code = self._stop_scope = ""
        self._consecutive_count = 0
        self._window = self._prior = ()
        self._proposal = ""

    def _advance(self, fingerprint):
        if fingerprint == self._last_fingerprint:
            self._consecutive_count += 1
        else:
            self._last_fingerprint = fingerprint
            self._consecutive_count = 1
        if self._consecutive_count >= 3:
            return "stop"
        if self._consecutive_count == 2:
            return "nudge"
        return "continue"

    def replay_state(self) -> dict[str, Any]:
        if not self._last_fingerprint or self._consecutive_count < 1:
            return {}
        return {
            "fingerprint": self._last_fingerprint,
            "consecutive_count": min(self._consecutive_count, 2),
            **({"observations": list(self._window)} if self._window else {}),
            **({"stop_code": self._stop_code, "stop_scope": self._stop_scope} if self._stop_code else {}),
            **({"input_revision": self._input_revision} if self._input_revision is not None else {}),
        }

    @staticmethod
    def _fingerprint(calls: list[dict[str, Any]], *, proposal=None) -> str:
        from services.task_execution.direct_loop import READ_CONTROLS
        from services.tools.argument_validation import batch_fingerprint

        return batch_fingerprint(calls, revision_fences=READ_CONTROLS, proposal=proposal)

    def history_changed(self):
        self._window = self._prior = ()
        self._proposal = self._stop_scope = self._stop_code = ""
        # This successful read is the first observation of the new source version.
        if self._last_fingerprint:
            self._consecutive_count = 1

    def discard_rejected_batch(self):
        # No dispatch occurred. The checkpointed correction ledger owns this retry.
        self.reset()


_EMPTY_NOTICE = "上一轮没有正文。本轮仅整理已有结果，未核实的操作状态仍未知。"
_LEGACY_EMPTY = "请根据刚才的工具执行结果，直接告诉我结论。"
_LEGACY_REPEAT = ("[运行时提示] 你刚刚再次请求了完全相同的工具调用。"
                  "请基于已经返回的工具结果继续推理或直接给出结论；"
                  "只有工具或参数发生变化时才可以继续调用工具。")


def _empty_notice(revision):
    return {"role": "system", "content": _EMPTY_NOTICE,
            "_host_context_kind": "empty_reply", "input_revision": revision}


def _is_empty_notice(message):
    return message.get("role") == "system" and message.get("_host_context_kind") == "empty_reply"


def _project_legacy_recovery(messages, request, runtime, guard):
    """Link historical host notices to recorded Actor rounds, never to prose alone."""
    from services.task_execution.request_window import input_revision

    replay = request.replay_context
    rows = replay.get('_model_responses_v1')
    if not runtime or 'host_message_version' in replay or not isinstance(rows, list):
        return
    rounds = {r['round']: r for r in rows if isinstance(r, dict) and type(r.get('round')) is int}
    # A rejected batch deliberately clears the repeat guard. The correction
    # ledger still binds that attempt to the authenticated input.
    repair = tool_argument_repairs.current(runtime, request)
    revision = guard._input_revision or (input_revision(runtime, request) if repair and repair.counts else None)
    if not revision:
        return
    recorded = {_actor_tool_preview_id(runtime.turn_id, n, 0): n for n, row in rounds.items()
                if isinstance(row.get('calls'), list) and row['calls']}
    previous = batch = None
    pending = set()
    inputs = []
    for index, message in enumerate(messages):
        role = message.get('role')
        if role == 'assistant':
            previous, batch = batch, None
            calls = message.get('tool_calls') or []
            if not calls or not all(isinstance(c, dict) and isinstance(c.get('id'), str)
                                    and isinstance(c.get('function'), dict) for c in calls):
                continue
            first = calls[0].get('id')
            number = recorded.get(first, recorded.get(first.rpartition(':')[0]))
            if number is None or len(calls) != len(rounds[number]['calls']):
                continue
            functions = [c['function'] for c in calls]
            if any(not isinstance(row, dict) or row.get('name') != f.get('name')
                   or row.get('argument_sha256') != hashlib.sha256(
                       str(f.get('arguments', '')).encode('utf-8', 'surrogatepass')).hexdigest()
                   for f, row in zip(functions, rounds[number]['calls'])):
                continue
            pending = {c['id'] for c in calls}
            batch = (number, guard._fingerprint(functions))
        elif role == 'tool':
            pending.discard(message.get('tool_call_id'))
        elif role == 'user' and batch and not pending:
            number, fingerprint = batch
            if (message == {'role': 'user', 'content': _LEGACY_REPEAT}
                    and previous == (number - 1, fingerprint)):
                messages[index] = {'role': 'system', 'content': _REPEATED_TOOL_CALL_NUDGE}
                previous = None
                continue
            if replay.get('next_model_round') == number + 2:
                inputs.append(index)

    if not inputs:
        return
    response = rounds.get(replay['next_model_round'] - 1, {})
    if response.get('calls') != [] or 'finish_reason' not in response:
        return
    # The old host appended its notice between sampling and the following
    # BEFORE_MODEL delivery. Only inputs on the sampled side belong to this
    # recovery. A completed stream can also have a later STEER.
    notices = [i for i in inputs if messages[i] == {'role': 'user', 'content': _LEGACY_EMPTY}]
    if not notices:
        return
    # Identical legacy inputs lack provenance in plain Actor history. Preserve
    # one authored copy and avoid redispatch unless a later input is evidenced.
    boundary = notices[0] if response['finish_reason'] is None else notices[-1]
    changes = runtime.task_user_changes
    if changes and len(inputs) > 1:
        from copy import copy
        count = len(inputs) - 1  # one host message, the rest are directives
        delivered = changes.items[-count:]
        # Reconstruct only the prior input identity, never mutate the inbox.
        prior = copy(runtime)
        prior.task_user_changes = changes.model_copy(update={'items': changes.items[:-count]})
        if (len(delivered) == count and input_revision(prior, request) == revision
                and all(item.delivered and str(item.owner_task_id) == str(runtime.task_id) for item in delivered)):
            # Delivery alone does not establish sampling. The restored cursor
            # disambiguates an authored directive identical to the old notice.
            if len(notices) > 1 and '_task_direct_seen' in replay:
                seen = runtime.task_direct_seen
                boundary = inputs[sum(str(item.event_id) in seen for item in delivered)]
            if (boundary not in notices or [item.message for item in delivered] !=
                    [messages[i]['content'] for i in inputs if i != boundary]):
                return
            revision = input_revision(runtime, request)
    if any(i > boundary for i in inputs):
        del messages[boundary]
        return
    if response['finish_reason'] is None:
        return
    messages[boundary] = _empty_notice(revision)


def _planner_entry(request, runtime):
    return any(record and (not getattr(runtime, 'chat_input_facts', None)
                           or isinstance(record, dict) and record.get('kind') == 'main_images')
               for record in (request.params.get('_ecom_workflow'), runtime.checkpoint_base.get('_ecom_workflow')))


def _platform_planner(skills, key):
    if not skills or key != 'ecommerce-main-images':
        return False
    candidate = skills.directory.get(key)
    return candidate is not None and candidate.scope_kind == 'platform'


def _selected_planner(skills):
    return bool(skills and (skills.manual_skill_id == 'ecommerce-main-images'
                or 'ecommerce-main-images' in skills.session_skill_ids
                or 'ecommerce-main-images' in skills.resident)
                and _platform_planner(skills, 'ecommerce-main-images'))


async def _prepare_planner(handler, request, runtime, prepared, *, recover_previous):
    context = prepared.execution_context
    if runtime is None or not hasattr(handler, 'db') or not context or context.execution_mode != 'interactive':
        return
    from services.agent.image.ecommerce_planner.workflow import EcommerceWorkflow
    workflow = EcommerceWorkflow(handler, request, runtime, prepared)
    workflow.allow_server_planning = (context.feature_flags.get('ecom_image_planning_enabled') is True
                                      and context.context_scope == 'user'
                                      and (not getattr(runtime, 'chat_input_facts', None)
                                           or context.feature_flags.get('chat_image_async_enabled') is True))
    await workflow.initialize(recover_previous=recover_previous, bound_only=True)
    return workflow


async def _load_planner(handler, request, runtime, prepared, *, recover_previous):
    workflow = await _prepare_planner(handler, request, runtime, prepared, recover_previous=recover_previous)
    if workflow is None:
        return
    if getattr(workflow, 'released_method', False):
        handler._ecom_workflow_pin = None
        prepared.messages[:] = [m for m in prepared.messages if not (
            m.get('role') == 'system' and isinstance(m.get('content'), str)
            and m['content'].startswith('[Server main-image workflow]'))]
        return
    prepared.ecom_workflow = workflow
    bound = workflow.requires_server_binding()
    handler._ecom_workflow_pin = workflow.value.skill if bound else None
    if bound:
        # Only the checked task binding may unlock the legacy planner. Skill
        # selection, prior conversation history and tool arguments cannot.
        context = prepared.execution_context
        prepared.execution_context = replace(context, feature_flags={**context.feature_flags, 'ecom_workflow_bound': True})


async def execute_chat(
    *,
    handler: Any,
    request: ChatExecutionRequest,
    cancellation_event: asyncio.Event | None = None,
    sink: ExecutionSink | None = None,
    runtime: ConversationTurnRuntime | None = None,
) -> ChatExecutionResult:
    """执行固定上下文的一次生成，不提交任务、消息或 revision 终态。"""
    event = cancellation_event or asyncio.Event()
    if runtime:
        from services.tools.mcp_checkpoint import restore_invocations
        runtime.mcp_invocations = restore_invocations(request.replay_context, runtime)
    output = sink or CollectingExecutionSink()
    if runtime:
        checkpoint = getattr(output, "flush_progress", None)
        if checkpoint is not None:
            runtime.set_checkpoint_callback(checkpoint)
    prepared = await prepare_chat_stream(
        handler=handler,
        content=request.content,
        user_id=request.user_id,
        conversation_id=request.conversation_id,
        task_id=request.task_id,
        model_id=request.model_id,
        model_request_id=request.model_request_id,
        permission_mode=request.permission_mode,
        needs_google_search=request.needs_google_search,
        params=request.params,
        context_anchor=request.context_anchor,
        replay_context=request.replay_context,
        cancellation_event=event,
        retry_context=request.retry_context,
        on_model_retry=request.on_model_retry,
    )
    if runtime is not None:
        runtime.knowledge_input_provider = None
    if runtime is not None and getattr(prepared, 'knowledge_input_facts', None) is not None:
        # Use the existing opaque checkpoint extension, including checkpoints
        # produced by task/Skill safe points outside this module.
        runtime.knowledge_input_provider = lambda: prepared.knowledge_input_facts.checkpoint(
            changed=getattr(runtime, 'knowledge_input_changed', False) is True,
            knowledge_used=(getattr(handler, '_knowledge_run', None) is not None
                            and getattr(handler._knowledge_run, 'knowledge_used', True)),
        )
    model_gateway = _get_model_gateway(prepared)
    handler._adapter = model_gateway
    previous_sink = getattr(handler, "_execution_sink", None)
    handler._execution_sink = output
    handler._pending_emit_payloads = []
    handler._pending_form_block = None
    handler._terminal_form_pending = False
    handler._terminal_image_pending = False
    handler._pending_change_set_blocks = []
    handler._terminal_change_set_pending = False
    handler._tool_result_stop_reason = ""
    handler._request_response_stop = False
    handler._content_delivery_closed = False
    handler._content_delivery_close_stopped = False
    # 保留 T3 的跨 Task 关联出口；模型 retry 已在 Gateway 内执行。
    handler._last_model_attempt_context = None
    totals = StreamTotals()
    from services.task_execution.replay import restore_task_usage
    usage=restore_task_usage(request.replay_context,task_id=request.task_id)
    if usage is not None:totals.usage=usage
    blocks: list[dict[str, Any]] = _initial_replay_blocks(
        request.replay_context,
    )
    repeated_tool_call_guard = _RepeatedToolCallGuard.from_replay_context(
        request.replay_context,
    )
    try:
        if request.replay_context:
            _project_legacy_recovery(prepared.messages, request, runtime, repeated_tool_call_guard)
        # Start the existing delivery stream before Skill/workflow IO. This only
        # acknowledges execution; activation success is reported separately.
        await output.start()
        skills = None
        selection_error = None
        if runtime is not None and prepared.execution_context is None:
            from services.task_execution.request_resolution import lost_input
            if lost_input(runtime, request):
                from services.task_execution.contracts import TaskError
                raise TaskError('REQUEST_CONTEXT_READ_UNCONFIRMED')
        if prepared.execution_context is not None:
            if request.replay_context:
                from services.tools.resource_access import project_workspace_receipts
                prepared.messages[:], blocks[:] = project_workspace_receipts(prepared.execution_context, prepared.messages, blocks)
            prepared.initial_request_limit = prepared.execution_context.action_limit
            if runtime is not None:
                from services.task_execution.request_window import chat_input
                runtime.chat_input_facts = chat_input(runtime, request, prepared.execution_context)
        prepared.ecom_workflow = None
        if runtime is not None:
            saved_skill_state = (request.replay_context or {}).get('skill_runtime')
            runtime.skill_coordination = not request.replay_context or (
                isinstance(saved_skill_state, dict) and saved_skill_state.get('version') == 2)
            runtime.committed_composition_revision = ((saved_skill_state or {}).get('composition') or {}).get('revision', 0)
        if runtime is not None and _planner_entry(request, runtime):
            await _load_planner(handler, request, runtime, prepared, recover_previous=True)
        if runtime is None and '_skill_intent' in request.params:
            from services.skills.retry import parse_intent
            from services.skills.runtime import SkillBindingError
            if parse_intent(request.params['_skill_intent']).required:
                raise SkillBindingError('当前聊天执行入口无法加载原任务 Skill，请检查设置后重试。')
        if runtime is not None or (request.replay_context or {}).get("skill_runtime") is not None:
            from services.skills.runtime import create_skill_runtime, SkillReplayError, SkillBindingError
            try:
                skills = await create_skill_runtime(
                    handler=handler, context=prepared.execution_context, runtime=runtime,
                    replay_context=request.replay_context, selection=request.selected_skill,
                    **({'intent': request.params['_skill_intent'], 'retry': request.params.get('_skill_retry') is True}
                       if '_skill_intent' in request.params else {}),
                )
            except (SkillReplayError, SkillBindingError):
                raise
            except Exception:
                if request.selected_skill is None or request.replay_context:
                    raise
                selection_error = control_result("SKILL_LOAD_UNAVAILABLE")
            if skills is not None:
                _apply_skill_context(prepared, skills)
        if runtime is not None and runtime.task_execution_state is not None:
            from services.task_execution.methods import validate_method_replay
            await validate_method_replay(runtime.task_execution_state, skills)
        if runtime is not None and (runtime.task_bootstrap is not None or runtime.task_execution_state is not None):
            from services.task_execution.image_resources import create_resolver
            runtime.task_image_resource_resolver=create_resolver(handler,request,prepared.execution_context)
            from services.task_execution.plan_fact_sources import create_source_provider
            runtime.task_plan_source_provider=create_source_provider(handler,request,prepared.execution_context)
            async def result_context():
                from services.tools.runtime_context import refresh_context
                from services.tools.catalog import build_capability_catalog
                from services.task_execution.contracts import TaskError
                executor=getattr(handler,'_tool_executor',None)
                if executor is None:
                    # A receipt continuation can precede the first business
                    # call in this Actor. Revalidate through the same identity
                    # and resource boundary; do not construct/dispatch a tool.
                    from types import SimpleNamespace
                    executor=SimpleNamespace(db=handler.db,execution_mode=prepared.execution_context.execution_mode,
                        execution_scope=getattr(handler,'execution_scope',None),
                        channel_scope_id=getattr(getattr(handler,'execution_scope',None),'channel_scope_id',None),
                        knowledge_run=getattr(handler,'_knowledge_run',None),
                        resource_manifest_loader=getattr(handler,'_tool_resource_manifest_loader',None),
                        resource_manifest=getattr(handler,'_resource_manifest',None),
                        resource_access_boundary=getattr(handler,'_resource_access_boundary',None))
                return await refresh_context(executor,prepared.execution_context,build_capability_catalog())
            runtime.task_result_context_provider=result_context
        completed_phase_ids = set()
        if runtime is not None and runtime.task_execution_state is not None:
            from services.task_execution.methods import completed_phase_bindings
            completed_phase_ids = {binding.skill_key for binding in completed_phase_bindings(runtime.task_execution_state)}
            if skills is not None:
                completed_phase_ids.update(skills.resident)
        selected_planner = _selected_planner(skills)
        workflow = getattr(prepared, "ecom_workflow", None)
        if workflow and not selected_planner:
            question = workflow.entry_question()
            if question and not any(b.get("ecom_entry_question") is True for b in blocks):
                block = {"type": "text", "text": question, "ecom_entry_question": True}
                blocks.append(block)
                await output.on_block(block)
        if skills is not None and not request.replay_context:
            if prepared.ecom_workflow:
                # Pin the action before a pause can freeze the initial empty set.
                await prepared.ecom_workflow.coordinate(skills)
            # Freeze session configuration before the first pause/cancel
            # boundary, including the empty binding set. Resume never rereads it.
            await runtime.safe_point(
                SafePoint.BEFORE_MODEL,
                replay_payload=_build_replay_context(
                    prepared.messages, blocks, prepared.budget.turns_used,
                    next_model_round=0,
                    repeated_tool_call_guard=repeated_tool_call_guard,
                ),
            )
        dependency_ids = ()
        if skills is not None:
            # Freeze configuration before loading bodies; activate the complete
            # locked set together, including when resuming its initial snapshot.
            manual_finished = any(b.get('step_id') == 'manual-skill' for b in blocks)
            if skills.checkpoint_version == 2 and not manual_finished:
                required = await skills.activate_required(**(
                    {'completed_phase_ids': completed_phase_ids} if completed_phase_ids else {}))
                dependency_ids = required.get('dependency_ids', ())
                if not required['ok']:
                    reason = skill_step(required, skills, step_id='required-skills')['reason']
                    if skills.session_skill_ids:
                        raise SkillBindingError('会话固定的 Skill 无法启用：' + reason)
                    if required.get('dependency_failed') or required.get('code') in {
                        'SKILL_WORKFLOW_CONFLICT', 'SKILL_DEPENDENCY_UNAVAILABLE',
                    }:
                        raise SkillBindingError(reason)
                    # Preserve the existing safe manual-selection feedback. A
                    # failed load must not be retried or silently called active.
                    selection_error = required
                if prepared.ecom_workflow:
                    await prepared.ecom_workflow.coordinate(skills)
                _apply_skill_context(prepared, skills)
            for skill_id in skills.session_skill_ids:
                if skill_id in completed_phase_ids:
                    continue
                step_id = "session-skill:" + skill_id
                if any(b.get('step_id') == step_id for b in blocks):
                    continue
                await runtime.safe_point(SafePoint.BEFORE_TOOL)
                await _check_cancelled(event, request, prepared.messages, blocks, totals, "before_skill")
                result = await skills.activate_session(skill_id)
                block = skill_step(result, skills, step_id=step_id)
                if not result.get("ok"):
                    # Never continue without the bound restriction. No model or
                    # business IO has started. Do not checkpoint partial failure.
                    raise SkillBindingError("会话固定的 Skill 无法启用：" + block["reason"])
                blocks.append(block)
                _apply_skill_context(prepared, skills)
                await runtime.safe_point(
                    SafePoint.AFTER_SKILL_ACTIVATION,
                    replay_payload=_build_replay_context(
                        prepared.messages, blocks, prepared.budget.turns_used,
                        next_model_round=_initial_model_round(request.replay_context),
                        repeated_tool_call_guard=repeated_tool_call_guard,
                    ),
                )
                await output.on_block(block)
        if request.selected_skill is not None and request.selected_skill.skill_id not in completed_phase_ids and not any(
            b.get("type") == "skill_step" and b.get("step_id") == "manual-skill" for b in blocks
        ):
            if runtime:
                await runtime.safe_point(SafePoint.BEFORE_TOOL)
            await _check_cancelled(event, request, prepared.messages, blocks, totals, "before_skill")
            result = selection_error or control_result("SKILL_RUNTIME_DISABLED")
            if skills is not None and selection_error is None:
                result = await skills.activate_manual(request.selected_skill)
            # Commit the complete selection and its public steps in one checkpoint.
            dependency_steps = [
                skill_step(control_result('SKILL_ALREADY_ACTIVE', ok=True, skill_id=key), skills,
                           step_id='dependency-skill:' + key)
                for key in dependency_ids if result.get('ok')
            ]
            blocks.extend(dependency_steps)
            block = skill_step(result, skills, step_id="manual-skill")
            blocks.append(block)
            if skills is not None:
                _apply_skill_context(prepared, skills)
            if not result.get('ok'):
                boundary = next((i for i, message in enumerate(prepared.messages)
                                 if message.get('role') != 'system'), len(prepared.messages))
                prepared.messages.insert(boundary, {'role': 'system', 'content': (
                    '用户本轮指定的 Skill 未能启用，原因：' + block['reason']
                    + ' 不得声称按该 Skill 或其附件完成任务。若当前请求依赖此 Skill，'
                    '说明需要重新选择或修复；仅在请求可独立完成时按普通聊天处理。'
                )})
            if runtime:
                await runtime.safe_point(
                    SafePoint.AFTER_SKILL_ACTIVATION,
                    replay_payload=_build_replay_context(
                        prepared.messages, blocks, prepared.budget.turns_used,
                        next_model_round=_initial_model_round(request.replay_context),
                        repeated_tool_call_guard=repeated_tool_call_guard,
                    ),
                )
            for dependency_step in dependency_steps:
                await output.on_block(dependency_step)
            await output.on_block(block)
        workflow = getattr(prepared, "ecom_workflow", None)
        if workflow and workflow.requires_server_binding():
            if skills is None:
                raise SkillBindingError("原主图工作流的 Skill 当前不可用，已停止执行。")
            if workflow.server_skill_key() is None:
                await runtime.safe_point(SafePoint.BEFORE_TOOL)
                await _check_cancelled(event, request, prepared.messages, blocks, totals, "before_workflow_skill")
                key = workflow.value.skill.get("skill_key", "ecommerce-main-images")
                if key == 'ecommerce-main-images' and not _platform_planner(skills, key):
                    raise SkillBindingError("原主图工作流的 Skill 当前不可用，已停止执行。")
                result = await skills.activate(json.dumps({"skill_id": key}))
                if not result.get("ok"):
                    raise SkillBindingError("主图入口 Skill 无法启用，已停止执行：" + result.get("code", "SKILL_UNAVAILABLE"))
                block = skill_step(result, skills, step_id="workflow-skill")
                blocks.append(block)
                await output.on_block(block)
                _apply_skill_context(prepared, skills)
                await runtime.safe_point(SafePoint.AFTER_SKILL_ACTIVATION, replay_payload=_build_replay_context(
                    prepared.messages, blocks, prepared.budget.turns_used,
                    next_model_round=_initial_model_round(request.replay_context),
                    repeated_tool_call_guard=repeated_tool_call_guard,
                ))
        if workflow:
            await workflow.activated()
        finalized_parts = None

        async def finalize_output(form_hint=None):
            nonlocal finalized_parts
            if finalized_parts is None:
                finalized_parts = await _finalize_output_parts(handler=handler, prepared=prepared,
                    totals=totals, blocks=blocks, sink=output, cancellation_event=event,
                    runtime=runtime, form_hint=form_hint, request=request)
            return finalized_parts

        form_hint = await _run_loop(
            handler=handler,
            request=request,
            prepared=prepared,
            cancellation_event=event,
            sink=output,
            totals=totals,
            blocks=blocks,
            runtime=runtime,
            model_round=_initial_model_round(request.replay_context),
            repeated_tool_call_guard=repeated_tool_call_guard,
            finalize_task=finalize_output,
        )
        parts = await finalize_output(form_hint)
        await output.flush()
        return ChatExecutionResult(
            model_id=getattr(model_gateway, "model_id", request.model_id),
            retry_context=getattr(model_gateway, "retry_context", None),
            parts=parts,
            content_blocks=blocks,
            usage=totals.usage,
            credits_cost=(
                handler._calculate_credits(totals.usage)
                if request.calculate_credits else 0
            ),
            tool_digest=_build_digest(
                prepared.messages,
                request.conversation_id,
                prepared.budget.turns_used, blocks=blocks, tool_context=getattr(prepared, 'tool_context', None),
            ) if parts or getattr(runtime, 'task_image_completion', None) is None else None,
            replay_context=_build_replay_context(
                prepared.messages,
                blocks,
                prepared.budget.turns_used,
                repeated_tool_call_guard=repeated_tool_call_guard,
                skill_runtime=runtime.skill_runtime if runtime else None,
            ),
        )
    except BaseException as error:
        handler._last_model_attempt_context = getattr(
            model_gateway,
            "last_attempt_context",
            None,
        )
        from services.model_gateway import ModelGatewayError

        if isinstance(error, ModelGatewayError) and error.result.partial_output:
            # 错误终态仍由 Web/Actor 原机制负责；先保存不足一个批次的 partial。
            flush_progress = getattr(output, "flush_progress", None)
            if flush_progress is not None:
                await flush_progress()
        raise
    finally:
        candidates = getattr(prepared, 'knowledge_candidates', None)
        if candidates is not None:
            await candidates.close()
            if getattr(handler, '_knowledge_candidates', None) is candidates:
                handler._knowledge_candidates = None
        from services.knowledge_workspace.chat import KnowledgeRun
        knowledge_run=getattr(handler,'_knowledge_run',None)
        if isinstance(knowledge_run,KnowledgeRun):
            from services.knowledge_workspace.materialize import cleanup
            try:
                await asyncio.to_thread(cleanup,knowledge_run)
            except Exception:
                logger.warning("knowledge input cleanup failed")
        if getattr(handler, "_tool_executor_scope", None) == (request.task_id, request.conversation_id, request.user_id, handler.org_id):
            handler._tool_executor = None
            handler._tool_executor_scope = None
        await model_gateway.close()
        if getattr(handler, "_adapter", None) is model_gateway:
            handler._adapter = None
        if getattr(handler, "_execution_sink", None) is output:
            handler._execution_sink = previous_sink


async def _finalize_output_parts(*, handler, prepared, totals, blocks, sink,
                                 cancellation_event, runtime, form_hint=None, request=None):
    """Canonical output finalization, shared by normal return and logical commit."""
    from services.knowledge_workspace.chat import KnowledgeRun
    knowledge_run = getattr(handler, '_knowledge_run', None)
    if isinstance(knowledge_run, KnowledgeRun):
        # Budget synthesis also receives retained source messages.
        await asyncio.to_thread(knowledge_run.revalidate)
    if prepared is not None:
        from services.tools.resource_access import project_workspace_receipts
        prepared.messages[:], blocks[:] = project_workspace_receipts(prepared.execution_context, prepared.messages, blocks)
    # New tasks already saved an explicit bounded partial result; do not invoke
    # an extra uncounted synthesis model after their task budget is exhausted.
    if not any(block.get('content_delivery_final') is True for block in blocks) and (
        runtime is None or (runtime.task_execution_state is None and getattr(runtime,'task_requirement_review',None) is None)
    ):
        await _apply_budget_stop(prepared, totals, blocks, sink,
            cancellation_event=cancellation_event, runtime=runtime, request=request)
    await _consume_emit_payloads(handler, blocks, sink)
    if (getattr(runtime, 'task_image_completion', None) is not None
            and runtime.task_execution_state.status == 'completed'
            and not blocks and not totals.text and not totals.thinking and not form_hint):
        return []
    parts = build_content_parts(blocks, fallback_text=totals.text, fallback_thinking=totals.thinking)
    if isinstance(knowledge_run, KnowledgeRun):
        for part in parts:
            if isinstance(part, TextPart):
                part.text = await asyncio.to_thread(knowledge_run.normalize_citations, part.text)
        totals.text = await asyncio.to_thread(knowledge_run.normalize_citations, totals.text)
        for block in blocks:
            if block.get('type') == 'text' and isinstance(block.get('text'), str):
                block['text'] = await asyncio.to_thread(knowledge_run.normalize_citations, block['text'])
        footer = await asyncio.to_thread(knowledge_run.evidence_footer)
        if footer:
            parts.append(TextPart(text=footer))
            totals.text += footer
            if blocks:
                evidence = {'type': 'text', 'text': footer}
                blocks.append(evidence)
                await sink.on_block(evidence)
            else:
                await sink.on_text(footer)
    if form_hint:
        parts.append(TextPart(text=form_hint))
    return parts


def _superseded_input_failure(runtime, reason):
    # This checkpoint field records a rejected input, never a reservation,
    # resource stop, approval, or supplier result. Re-enter the model only.
    if not reason or not getattr(runtime, 'chat_input_facts', None):
        return False
    state = content_tools.checkpoint_state(runtime)
    if state.get('stop_message') != reason:
        return False
    seen = runtime.task_direct_seen
    if not any(str(item.owner_task_id) == str(runtime.task_id) and str(item.event_id) not in seen
               for item in getattr(getattr(runtime, 'task_user_changes', None), 'items', ())):
        return False
    state.pop('stop_message')
    return True


def _turn_registry(prepared, runtime, request, registry=None):
    """Resolve discovery and delivery facts afresh, including during pending replay."""
    from services.tools import build_legacy_catalog
    registry = registry or build_legacy_catalog()
    if runtime is not None:
        runtime._chat_turn_registry = registry
    outputs = content_tools.requested_deliveries(request, runtime)
    prepared.delivery_candidates = registry.delivery_candidates(outputs)
    discovered_names = set(prepared.tool_context.discovered_tools)
    skills = getattr(runtime, 'skill_runtime', None)
    if skills and skills.active and prepared.execution_context.execution_mode == 'interactive':
        # Project actual method dependencies for this request, never persist
        # the authorization ceiling as a discovery receipt.
        from services.skills.workflow_contracts import required_protocol_tools
        required = required_protocol_tools(skills.composition) if skills.composition else set()
        capabilities = {cap for key in skills.active
                        for cap in skills.directory[key].catalog_metadata.required_capabilities}
        if capabilities:
            from services.tools.catalog import build_capability_catalog
            required.update(build_capability_catalog(registry=registry).capability_tools(capabilities))
        discovered_names.update(required & skills.effective_allowed_tool_names)
    if runtime:
        from .discovery import restore_names
        discovered_names.update(restore_names(content_tools.checkpoint_state(runtime), registry))
        if (content_tools.enabled(runtime, prepared.execution_context)
                and not runtime.checkpoint_base.get('_continuation_input')):
            for names in prepared.delivery_candidates.values():
                discovered_names.update(names)
            from services.task_execution import item_confirmation
            media = item_confirmation.directive(request, runtime)
            confirmed_indices = media.approved if media.confirmation_only else []
            if any(index is not None for index in confirmed_indices):
                discovered_names.update(row['confirmation_tool'] for row in item_confirmation.confirmation_rows(runtime)
                    if row.get('confirmation_tool') and any(item['item_index'] in confirmed_indices and item.get('awaiting_confirmation')
                                                           for item in row['items']))
    return registry, outputs, discovered_names


async def _content_offer(tools, prepared, runtime, request, handler, outputs, limit):
    """Project the current model contract without appending any chat messages."""
    from services.tools import ToolPolicy
    workflow = getattr(prepared, 'ecom_workflow', None)
    from services.task_execution.direct_loop import content_followup_state
    from services.task_execution.inline_image_action import allowed_for_offer
    content_state = runtime.task_execution_state or content_followup_state(runtime)
    server_image_plan = content_tools.uses_server_image_plan(prepared)
    from services.task_execution.request_resolution import groups as content_groups, ordinary_chat
    saved_source_available = bool(content_groups(runtime)) if ordinary_chat(runtime) else bool(
        content_objects.objects(content_state) or getattr(runtime, 'task_content_groups', ()))
    prepared.saved_image_repeat = (saved_source_available and not server_image_plan
                                   and content_tools.repeats_saved_image(request, runtime))
    reuse_source = content_tools.selects_previous_item(request, runtime) or prepared.saved_image_repeat
    first_delivery = (getattr(request.context_anchor, 'base_revision', None) == 0
                      and not content_objects.objects(content_state)
                      and not getattr(runtime, 'task_content_groups', ()))
    inline_image = allowed_for_offer(runtime, request=request, server_image_plan=server_image_plan, reuse_source=reuse_source)
    from core.config import get_settings
    single_image_edit = (inline_image and get_settings().chat_single_image_edit_enabled
                         and not content_tools.has_newer_image_input(runtime)
                         and content_tools.is_single_generated_image_edit(request, runtime))
    explicit_edit = (content_tools.semantic_intent(request, runtime) == 'edit'
        and len(content_objects.current_source_images(request)) == 1)
    single_image_edit = single_image_edit or (inline_image and explicit_edit
        and get_settings().chat_single_image_edit_enabled and not content_tools.has_newer_image_input(runtime))
    previous_image_reference = None
    if inline_image and content_tools.requests_generated_image_edit(request, runtime=runtime):
        from services.task_execution.inline_image_action import previous_result_reference
        previous_image_reference = await asyncio.to_thread(previous_result_reference,
            content_state, handler, request, prepared.execution_context)
    from services.task_execution.image_reference_catalog import for_runtime
    selected_context = content_tools.semantic_context(request, runtime)
    prepared.image_plan_authoring = (not server_image_plan and not reuse_source
        and content_tools.authors_image_plan(request, runtime, selected_context)
        and not (selected_context and selected_context.target
                 and selected_context.target.kind in {'content', 'ambiguous'}))
    tools = [*content_tools.model_tools(
        tools, selectable_source_images=content_objects.has_selectable_source_images(content_state),
        saved_text_available=saved_source_available,
        server_image_plan=server_image_plan, reuse_source=reuse_source,
        revise_saved=content_tools.revises_saved_item(request, runtime),
        selected_saved=bool(selected_context and selected_context.target and selected_context.target.kind == 'content'),
        planned_image_count=getattr(getattr(workflow,'value',None),'image_count',None),
        inline_image=inline_image, single_image_edit=single_image_edit,
        inline_only=(inline_image and (single_image_edit or explicit_edit)
                     and not content_tools.authored_text_request(request, runtime)
                     and not outputs),
        generated_image_edit=(content_tools.requests_generated_image_edit(request, runtime=runtime)
            and not any(str(a.source_task_id) == str(runtime.task_id) for a in content_objects.objects(content_state))),
        previous_image_reference=previous_image_reference,
        current_images=content_objects.current_source_images(request),
        first_delivery=first_delivery,
        image_reference_catalog=for_runtime(runtime),
        execution_requested=content_tools.requires_continued_delivery(request, runtime)
            or content_tools.image_execution_request(request, runtime),
        writing_new=(not ordinary_chat(runtime)
                     and content_tools.semantic_intent(request, runtime) == 'write'
                     and not content_tools.revises_saved_item(request, runtime)),
    ), *content_tools.SCHEMAS]
    if limit:
        from .tool_loop import control_operation
        tools = [tool for tool in tools if (operation := control_operation(tool['function']['name'])) is None
                 or ToolPolicy.allows_request_action(limit, operation)]
    if (not getattr(runtime, "chat_input_facts", None) and content_tools.image_writing_only_request(request, runtime)
            and not content_tools.requires_continued_delivery(request, runtime)):
        for tool in tools:
            if tool['function']['name'] == content_objects.SAVE:
                tool['function']['parameters']['properties']['continue_execution']['const'] = False
    from services.task_execution import item_confirmation
    item_confirmation.offer_proposal(tools, runtime, request, content_state)
    return (tools, content_state, server_image_plan, reuse_source, selected_context,
            saved_source_available, single_image_edit)


async def _run_loop(
    *,
    handler: Any,
    request: ChatExecutionRequest,
    prepared: Any,
    cancellation_event: asyncio.Event,
    sink: ExecutionSink,
    totals: StreamTotals,
    blocks: list[dict[str, Any]],
    runtime: ConversationTurnRuntime | None,
    model_round: int = 0,
    repeated_tool_call_guard: _RepeatedToolCallGuard | None = None,
    finalize_task=None,
) -> str | None:
    from services.task_execution.model_directed import enabled as direct_enabled
    if runtime is not None:
        runtime._content_delivery_request = request

    async def stop_strict_replay(target):
        from services.task_execution.content_delivery import strict_stop, UNCONFIRMED
        stop = strict_stop(runtime, request)
        if not stop:
            return False
        if not any(b.get('content_incomplete') and b.get('content_delivery_final')
                   and (stop != UNCONFIRMED or b.get('text') == stop) for b in blocks):
            notice = {'type': 'text', 'text': stop, 'content_incomplete': True, 'content_delivery_final': True}
            blocks.append(notice)
            await target.on_block(notice)
        return True

    if await stop_strict_replay(sink):
        return None
    original_sink = sink
    if runtime is not None:
        from services.task_execution.save_parameter_repair import RepairNoticeSink
        sink = RepairNoticeSink(sink, runtime, request)
    if direct_enabled(runtime):
        from services.task_execution.request_resolution import ordinary_chat
        if not ordinary_chat(runtime):
            from services.task_execution.inline_image_action import read_record
            read_record(runtime)
        stopped = content_tools.checkpoint_state(runtime).get('stop_message')
        if stopped and not _superseded_input_failure(runtime, stopped):
            blocks.append({'type': 'text', 'text': stopped})
            totals.text += stopped
            await sink.on_block(blocks[-1])
            return None
    if runtime and runtime.task_execution_state is not None:
        from services.task_execution.user_changes import activate_for_delivery
        from services.task_execution.requirement_changes import refresh as refresh_user_changes
        await refresh_user_changes(runtime)
        candidate = activate_for_delivery(runtime.task_execution_state, getattr(runtime,'task_user_changes',None),unreviewed=bool(runtime.task_unreviewed_changes))
        if candidate is not runtime.task_execution_state:
            from services.task_execution.model_bridge import commit_projection
            await commit_projection(runtime=runtime,candidate=candidate,prepared=prepared,blocks=blocks,
                point=SafePoint.BEFORE_MODEL,build_checkpoint=_build_replay_context,
                turn=prepared.budget.turns_used,next_model_round=model_round,
                repeated_tool_call_guard=repeated_tool_call_guard)
    from .native_plan_delivery import deliver as deliver_native_plan
    async def commit_native_delivery():
        await runtime.safe_point(SafePoint.AFTER_TOOL,replay_payload=_build_replay_context(
            prepared.messages,blocks,prepared.budget.turns_used,next_model_round=model_round,
            repeated_tool_call_guard=repeated_tool_call_guard))
    await deliver_native_plan(runtime,request,blocks,sink,totals,commit=commit_native_delivery)
    from services.task_execution.save_parameter_repair import read as read_save_repair
    blocked_repair = read_save_repair(runtime, request)
    from services.task_execution.content_delivery import input_revision as request_input_revision

    async def restore_response():
        response = getattr(runtime, 'checkpoint_base', {}).get('_request_response_v1')
        if not response or response['input_revision'] != request_input_revision(runtime, request):
            return False
        if not any(block.get('request_response_final') for block in blocks):
            text = response.get('rendered_text') or content_tools.response_text(runtime, request, blocks, response)
            notice = {'type': 'text', 'text': text, 'request_response_final': True}
            blocks.append(notice)
            totals.text += text
            await sink.on_block(notice)
        return True

    if (runtime and runtime.task_execution_state is not None and runtime.task_execution_state.status != 'active'
            and not (blocked_repair and blocked_repair['status'] == 'blocked')):
        # A crash may occur after logical completion was saved and before the
        # executor's commit_ready save. Reuse the saved blocks without sampling.
        await restore_response()
        return None
    if runtime and (runtime.task_execution_state is not None or runtime.task_bootstrap is not None):
        runtime.task_usage=totals.usage
    async def terminal_task_result():
        from schemas.message import serialize_content_parts
        parts = (await finalize_task() if finalize_task is not None else build_content_parts(
            blocks, fallback_text=totals.text, fallback_thinking=totals.thinking))
        from services.website_chat_cost import settlement_snapshot
        return {'checkpoint_kind': 'commit_ready',
                **settlement_snapshot(totals.usage, getattr(handler, 'org_id', None) if request.calculate_credits else None),
                'result_content': serialize_content_parts(parts),
                'usage': dict(totals.usage),
                'credits_cost': handler._calculate_credits(totals.usage) if request.calculate_credits else 0,
                'tool_digest': _build_digest(prepared.messages, request.conversation_id, prepared.budget.turns_used,
                                             blocks=blocks, tool_context=getattr(prepared, 'tool_context', None))
                    if parts or getattr(runtime, 'task_image_completion', None) is None else None}

    async def finish_argument_repair(turn_index, next_round, message):
        state = getattr(runtime, 'task_execution_state', None)
        if state is not None and state.model_directed and state.status == 'active':
            from services.task_execution.model_bridge import review_model_completion
            await review_model_completion(runtime=runtime, prepared=prepared, blocks=blocks,
                build_checkpoint=_build_replay_context, turn=turn_index, next_model_round=next_round,
                repeated_tool_call_guard=repeated_tool_call_guard, sink=sink,
                terminal_result=terminal_task_result, completion_notice=message)
        else:
            notice = {'type': 'text', 'text': message, 'content_incomplete': True}
            blocks.append(notice)
            totals.text += message
            await sink.on_block(notice)

    async def stop_parameter_repair(turn_index, next_round, *, exhausted=False):
        from services.task_execution.save_parameter_repair import read, failure_notice
        record = read(runtime, request)
        if record is None or not (exhausted or record['status'] == 'blocked'):
            return False
        from .content_stream import upsert
        from services.task_execution.content_delivery import current
        # Parameter previews have already reached the sink. Keep that same
        # delivery in the aggregate even when no saved artifact replaces it.
        key = current(runtime, request)['logical_delivery_id']
        preview = next((b for b in blocks if b.get('content_delivery_id') == key), None)
        if preview is not None:
            totals.text = upsert(blocks, preview, totals.text)
        notice = failure_notice(runtime, request)
        totals.text = upsert(blocks, notice, totals.text)
        state = runtime.task_execution_state
        if state is not None and state.status == 'active':
            from services.task_execution.model_bridge import commit_projection
            await commit_projection(runtime=runtime,
                candidate=state.model_copy(update={'revision': state.revision + 1, 'status': 'partial'}),
                prepared=prepared, blocks=blocks, point=SafePoint.AFTER_TOOL,
                build_checkpoint=_build_replay_context, turn=turn_index, next_model_round=next_round,
                repeated_tool_call_guard=repeated_tool_call_guard)
        else:
            await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                prepared.messages, blocks, turn_index, next_model_round=next_round,
                repeated_tool_call_guard=repeated_tool_call_guard))
        await sink.on_block(notice)
        return True

    if await stop_parameter_repair(prepared.budget.turns_used, model_round):
        return None

    async def finish_saved_delivery(turn_index, next_round) -> bool | None:
        from services.task_execution.user_changes import has_unprocessed_input
        if has_unprocessed_input(runtime):
            return None
        from services.task_execution.delivery_evidence import read
        from services.task_execution.completion import delivery_blocked
        from services.task_execution.content_completion import phase
        delivery = read(runtime, request, blocks=blocks)
        if (delivery.state != 'complete' or delivery.publication != 'committed' or delivery_blocked(runtime)
                or phase(runtime, request, prepared=prepared, blocks=blocks)):
            return None
        from services.task_execution.model_bridge import review_model_completion
        if runtime.task_execution_state is not None:
            again = await review_model_completion(runtime=runtime, prepared=prepared, blocks=blocks,
                build_checkpoint=_build_replay_context, turn=turn_index, next_model_round=next_round,
                repeated_tool_call_guard=repeated_tool_call_guard, sink=sink, terminal_result=terminal_task_result)
            return not again
        return True

    async def finish_inline_receipt(turn_index, next_round):
        from services.task_execution import request_resolution, inline_image_action
        from services.task_execution.content_delivery import input_revision
        from services.task_execution.model_bridge import review_model_completion
        if (request_resolution.context(runtime) is None
                or content_tools.requires_continued_delivery(request, runtime)):
            return False
        from services.task_execution.selection_offer import accepted_receipt, owns_receipt
        batch = accepted_receipt(runtime, request)
        if batch:
            status_key, status_text = batch
        elif owns_receipt(runtime):
            return False
        else:
            target = request_resolution.binding(runtime)
            state = runtime.task_execution_state
            if (not target or target['input_revision'] != input_revision(runtime, request)
                    or state is None):
                return False
            from services.task_execution.reducer import digest
            record = inline_image_action.read_record(runtime)
            single_saved = target['target']['kind'] == 'content' and len(target['target']['item_indices']) == 1
            calls = [b for b in state.call_bindings if b.tool_name == 'generate_image'
                     and b.input_sha256 == digest(sorted(getattr(runtime, 'task_direct_seen', ())))
                     and (record is not None and b.call_id == record.call_id or single_saved)]
            accepted = [op for op in state.operations if op.step_id in {b.step_id for b in calls} and op.status == 'accepted'
                        and str(op.owner_task_id) == target['execution_task_id'] and op.receipt_ref]
            if len(accepted) != 1:
                return False
            status_key = accepted[0].id
            status_text = request_resolution.image_status_reply(runtime, request)
        if not any(block.get('image_receipt_status') == status_key for block in blocks):
            notice = {'type': 'text', 'text': status_text,
                      'image_receipt_status': status_key}
            blocks.append(notice); totals.text += notice['text']
            await sink.on_block(notice)
        again = await review_model_completion(runtime=runtime, prepared=prepared, blocks=blocks,
            build_checkpoint=_build_replay_context, turn=turn_index, next_model_round=next_round,
            repeated_tool_call_guard=repeated_tool_call_guard, sink=sink, terminal_result=terminal_task_result)
        return not again
    thinking_mode = request.thinking_mode
    entry_question = next((b for b in blocks if b.get("ecom_entry_question") is True), None)
    if entry_question:
        totals.text += entry_question["text"]
        return None
    revision = request_input_revision(runtime, request)
    prepared.messages[:] = [m for m in prepared.messages
                            if not _is_empty_notice(m) or m.get('input_revision') == revision]
    prepared.empty_output_retried = any(_is_empty_notice(m) for m in prepared.messages)
    if await restore_response():
        return None
    repeated_tool_call_guard = repeated_tool_call_guard or _RepeatedToolCallGuard()
    prepared.progress_stop_reason = ""
    from services.handlers.chat.image_argument_correction import ImageArgumentCorrection
    image_arguments = ImageArgumentCorrection(blocks)
    prepared.image_arguments = image_arguments
    prepared.ecom_arguments = None
    if any(isinstance(b.get('ecom_argument_correction'), dict) for b in blocks):
        from services.agent.image.ecommerce_planner.arguments import PlannerArgumentCorrection
        prepared.ecom_arguments = PlannerArgumentCorrection(blocks)
    repair_checkpoint = tool_argument_repairs.read(runtime) if runtime is not None else None
    if runtime and (runtime.task_execution_state is not None or repair_checkpoint or getattr(runtime,"chat_input_facts",None)):
        from services.task_execution.pending_batch import recover_pending_batch
        await recover_pending_batch(prepared=prepared, runtime=runtime, request=request, handler=handler,
            sink=sink, totals=totals, blocks=blocks, cancellation_event=cancellation_event,
            model_round=model_round, execute_tools=_execute_tools, repeated_tool_call_guard=repeated_tool_call_guard)
    # A saved document closes its own publication only. Recover any calls
    # still pending in that same assistant message before accepting completion.
    if any(block.get('content_delivery_final') is True for block in blocks):
        if await finish_saved_delivery(prepared.budget.turns_used, model_round):
            return None
    if runtime and (runtime.task_execution_state is not None or repair_checkpoint):
        if await finish_inline_receipt(prepared.budget.turns_used, model_round):
            return None
        if runtime.task_execution_state is not None and runtime.task_execution_state.status != 'active':
            return None
        from services.task_execution.request_window import action
        from services.task_execution.completion import delivery_blocked, image_progress
        from services.task_execution.content_completion import phase
        from services.task_execution.delivery_evidence import read
        # A current action plus verified published results can close without
        # sending the saved document back through the authoring loop.
        resolved = action(runtime, request)
        if (resolved and resolved.intent and _image_delivery_can_finish_silently(runtime)
                and not delivery_blocked(runtime)
                and not phase(runtime, request, prepared=prepared, blocks=blocks)):
            delivery = read(runtime, request, blocks=blocks)
            text_complete = delivery.state == 'complete' and delivery.publication == 'committed'
            progress = image_progress(runtime, request)
            if (progress and progress['published'] == progress['expected'] and (
                    text_complete or delivery.state == 'missing' and resolved.intent != 'write_then_submit_images')):
                from services.task_execution.model_bridge import review_model_completion
                await review_model_completion(runtime=runtime, prepared=prepared, blocks=blocks,
                    build_checkpoint=_build_replay_context, turn=prepared.budget.turns_used,
                    next_model_round=model_round, repeated_tool_call_guard=repeated_tool_call_guard,
                    sink=sink, terminal_result=terminal_task_result)
                return None
    while not prepared.budget.stop_reason:
        # A batch can persist a host wait without producing a form (for example
        # a missing native receipt). Local tool blockers leave the task active.
        if runtime and runtime.task_execution_state is not None and (
            runtime.task_execution_state.status in {'waiting_approval', 'waiting_dependencies'}
        ):
            return None
        correcting = image_arguments.start_round(model_round)
        if prepared.ecom_arguments:
            prepared.ecom_arguments.before_model()
        if prepared.ecom_arguments and prepared.ecom_arguments.stop_message:
            blocks.append({"type": "text", "text": prepared.ecom_arguments.stop_message})
            totals.text += prepared.ecom_arguments.stop_message
            await sink.on_block(blocks[-1])
            return None
        workflow = getattr(prepared, "ecom_workflow", None)
        prepared.sealed_narrative = ""
        prepared.defer_ecom_narrative = False
        if workflow:
            if (runtime is not None and runtime.skill_runtime is not None and hasattr(workflow, 'coordinate')
                    and not getattr(workflow, '_coordinated', False)):
                await workflow.coordinate(runtime.skill_runtime)
            prepared.defer_ecom_narrative = await workflow.needs_planner(blocks)
            message = workflow.context_message()
            prepared.messages[:] = [m for m in prepared.messages if not (
                m.get("role") == "system" and isinstance(m.get("content"), str)
                and m["content"].startswith("[Server main-image workflow]"))]
            if message:
                prepared.messages.append(message)
        if image_arguments.stop_message:
            totals.usage["image_argument_metrics"] = image_arguments.summary()
            blocks.append({"type": "text", "text": image_arguments.stop_message})
            totals.text += image_arguments.stop_message
            await sink.on_block(blocks[-1])
            return None
        if runtime:
            if runtime.skill_runtime is not None:
                _apply_skill_context(prepared, runtime.skill_runtime)
            from services.task_execution.model_bridge import controller_for
            task_controller = controller_for(runtime)
            from services.task_execution.model_directed import enabled as direct_enabled
            if direct_enabled(runtime):
                from services.task_execution.direct_loop import context_message as direct_context
                prepared.messages[:]=[m for m in prepared.messages if not (
                    m.get('role')=='system' and isinstance(m.get('content'),str)
                    and m['content'].startswith('[Model-directed execution]'))]
                prepared.messages.append(direct_context(runtime))
            if task_controller is not None:
                if runtime.task_execution_state.budget_rounds_used >= runtime.task_execution_state.model_round_limit:
                    from services.task_execution.model_bridge import review_model_completion
                    await review_model_completion(runtime=runtime, prepared=prepared, blocks=blocks,
                        build_checkpoint=_build_replay_context, turn=prepared.budget.turns_used,
                        next_model_round=model_round, repeated_tool_call_guard=repeated_tool_call_guard,
                        exhausted=True, sink=sink, terminal_result=terminal_task_result)
                    return None
                from services.task_execution.model_bridge import model_round_candidate
                task_candidate = model_round_candidate(runtime)
                prepared.messages[:] = [m for m in prepared.messages if not (
                    m.get('role') == 'system' and isinstance(m.get('content'), str)
                    and m['content'].startswith('[Current task execution facts]'))]
                if not direct_enabled(runtime):
                    prepared.messages.append(controller_for(runtime, state=task_candidate).context_message())
                else:
                    prepared.messages[:]=[m for m in prepared.messages if not (
                        m.get('role')=='system' and isinstance(m.get('content'),str)
                        and m['content'].startswith('[Model-directed execution]'))]
                    prepared.messages.append(direct_context(runtime,state=task_candidate))
            runtime.set_state(ConversationState.RUNNING_MODEL)
            if task_controller is not None:
                from services.task_execution.model_bridge import commit_projection
                await commit_projection(runtime=runtime, candidate=task_candidate,
                    prepared=prepared, blocks=blocks, point=SafePoint.BEFORE_MODEL,
                    build_checkpoint=_build_replay_context, turn=prepared.budget.turns_used,
                    next_model_round=model_round, repeated_tool_call_guard=repeated_tool_call_guard)
            else:
                await runtime.safe_point(
                    SafePoint.BEFORE_MODEL,
                    replay_payload=_build_replay_context(
                        prepared.messages,
                        blocks,
                        prepared.budget.turns_used,
                        next_model_round=model_round,
                        repeated_tool_call_guard=repeated_tool_call_guard,
                    ),
                )
            _inject_subtask_completions(
                prepared.messages,
                runtime.consume_subtask_completions(),
            )
            from services.task_execution.direct_loop import recover_handoff
            await recover_handoff(runtime, prepared, request, blocks, prepared.budget.turns_used,
                                  model_round, _build_replay_context)
            had_steers = bool(getattr(runtime, '_steer_messages', ()))
            await _inject_runtime_steers(runtime, prepared, repeated_tool_call_guard)
            if had_steers:
                await runtime.safe_point(SafePoint.BEFORE_MODEL, replay_payload=_build_replay_context(
                    prepared.messages, blocks, prepared.budget.turns_used, next_model_round=model_round,
                    repeated_tool_call_guard=repeated_tool_call_guard))
        await _refresh_knowledge_after_steer(handler, request, prepared)
        await _check_cancelled(
            cancellation_event, request, prepared.messages, blocks,
            totals, "loop_top",
        )
        from services.task_execution.requirement_changes import refresh as refresh_user_changes
        if runtime is not None:
            await refresh_user_changes(runtime)
            from services.task_execution.followup import settle_images
            await settle_images(runtime,prepared,blocks,turn=prepared.budget.turns_used,model_round=model_round,build_checkpoint=_build_replay_context)
            from services.task_execution.model_directed import enabled as direct_enabled
            if direct_enabled(runtime) and getattr(runtime,'task_native_event_pending',False):
                from services.task_execution.direct_loop import advance_results
                from services.task_execution.model_bridge import commit_projection
                candidate=await advance_results(runtime,prepared,reconcile_pending=True)
                if candidate is not runtime.task_execution_state:
                    await commit_projection(runtime=runtime,candidate=candidate,prepared=prepared,blocks=blocks,
                        point=SafePoint.BEFORE_MODEL,build_checkpoint=_build_replay_context,turn=prepared.budget.turns_used,
                        next_model_round=model_round,repeated_tool_call_guard=repeated_tool_call_guard)
                runtime.task_native_event_pending=False
        if runtime is not None and tool_argument_repairs.stopped(runtime, request):
            await finish_argument_repair(prepared.budget.turns_used, model_round,
                                         tool_argument_repairs.stop_message(runtime))
            return None
        if direct_enabled(runtime) and content_objects.save_repair_exhausted(prepared.messages, runtime, request):
            break
        if tool_progress.can_wrap(runtime):
            reason = await repeated_tool_call_guard.stop_reason(
                request_input_revision(runtime, request), runtime, handler, prepared, request)
            if reason:
                prepared.progress_stop_reason = reason
                return None
        prepared.budget.use_turn()
        turn = prepared.budget.turns_used - 1
        followup=getattr(runtime,'task_followup_candidate',None) if runtime else None
        if followup is not None and runtime.task_execution_state is None and followup.get('state',{}).get('model_directed') is not True:
            import copy
            from services.task_execution.followup import review_messages as followup_messages,apply as apply_followup
            isolated=copy.copy(prepared);isolated.messages=followup_messages(followup)
            text,_thinking,review_calls,_preview=await _read_turn(isolated,[],cancellation_event,CollectingExecutionSink(),
                StreamTotals(usage=totals.usage),[],runtime,request=request,model_round=model_round,task_review=True)
            model_round+=1
            await apply_followup(runtime,prepared,blocks,text,bool(review_calls),model_round=model_round,turn=turn,build_checkpoint=_build_replay_context)
            continue
        from services.task_execution.requirement_review import RequirementReview,review_messages,apply_review,reusable_observation
        requirement_review = getattr(runtime,'task_requirement_review',None) if runtime else None
        if isinstance(requirement_review,RequirementReview) and requirement_review.pending is not None:
            cached = reusable_observation(requirement_review, prepared.messages)
            if cached is not None:
                await apply_review(runtime=runtime,prepared=prepared,blocks=blocks,
                    text=cached.observation.model_dump_json(),has_tool_calls=False,
                    model_round=cached.model_round,next_model_round=model_round,
                    build_checkpoint=_build_replay_context,turn=turn,sink=sink)
                continue
            import copy
            isolated=copy.copy(prepared)
            isolated.messages=review_messages(requirement_review)
            review_totals=StreamTotals(usage=totals.usage)
            text,_thinking,review_calls,_preview=await _read_turn(
                isolated,[],cancellation_event,CollectingExecutionSink(),review_totals,[],runtime,
                request=request,model_round=model_round,task_review=True)
            model_round+=1
            await apply_review(runtime=runtime,prepared=prepared,blocks=blocks,text=text,
                has_tool_calls=bool(review_calls),model_round=model_round-1,next_model_round=model_round,
                build_checkpoint=_build_replay_context,turn=turn,sink=sink)
            continue
        from services.task_execution.requirement_review import clarification_question
        question=clarification_question(requirement_review,prepared.messages)
        if question:
            notice={'type':'text','text':question,'task_status':'waiting_input'}
            blocks.append(notice)
            await sink.on_block(notice)
            return None
        if (isinstance(requirement_review,RequirementReview) and not requirement_review.approved_proposal_sha256
                and len(requirement_review.attempts)>=3):
            notice={'type':'text','text':'任务交付要求尚未核对完整，已保留原请求与核对记录，未启动外部执行。',
                'task_status':'partial'}
            blocks.append(notice)
            await sink.on_block(notice)
            return None
        from services.task_execution.requirement_changes import pending as revision_pending,apply_review as apply_revision_review
        if revision_pending(runtime):
            import copy
            from services.task_execution.requirement_changes import review_messages as revision_messages
            isolated=copy.copy(prepared)
            isolated.messages=revision_messages(runtime.task_execution_state,runtime.task_revision_review)
            text,_thinking,review_calls,_preview=await _read_turn(isolated,[],cancellation_event,
                CollectingExecutionSink(),StreamTotals(usage=totals.usage),[],runtime,request=request,
                model_round=model_round,task_review=True)
            model_round+=1
            await apply_revision_review(runtime=runtime,prepared=prepared,blocks=blocks,text=text,has_tool_calls=bool(review_calls),
                model_round=model_round-1,next_model_round=model_round,build_checkpoint=_build_replay_context,turn=turn)
            continue
        from services.task_execution.requirement_changes import exhausted as revision_exhausted
        if revision_exhausted(runtime):
            from services.task_execution.model_bridge import review_model_completion
            await review_model_completion(runtime=runtime,prepared=prepared,blocks=blocks,
                build_checkpoint=_build_replay_context,turn=turn,next_model_round=model_round,
                exhausted=True,sink=sink)
            return None
        from services.task_execution.plan_facts import pending_review
        if pending_review(runtime):
            import copy
            from services.task_execution.plan_facts import review_messages as plan_review_messages,apply_review as apply_plan_review
            pending=runtime.task_plan_reviews.pending
            source_error=None;text='';review_calls=[]
            try:
                _sources,pictures=await runtime.task_plan_source_provider(snapshot=pending.sources,images=True)
            except (ValueError,PermissionError,OSError) as error:
                source_error=type(error).__name__
            if source_error is None:
                isolated=copy.copy(prepared)
                previous_attempt=next((a for a in reversed(runtime.task_plan_reviews.attempts)
                    if a.request.artifact_id==pending.artifact_id and a.request.artifact_sha256==pending.artifact_sha256
                    and a.request.sources.get('sha256')==pending.sources.get('sha256')),None)
                isolated.messages=plan_review_messages(runtime.task_execution_state,pending,pictures,
                    repair_issues=previous_attempt.issues if previous_attempt and previous_attempt.status=='uncertain' else ())
                text,_thinking,review_calls,_preview=await _read_turn(
                    isolated,[],cancellation_event,CollectingExecutionSink(),StreamTotals(usage=totals.usage),[],runtime,
                    request=request,model_round=model_round,task_review='plan_facts')
            model_round+=1
            await apply_plan_review(runtime=runtime,prepared=prepared,blocks=blocks,text=text,
                has_tool_calls=bool(review_calls),model_round=model_round-1,next_model_round=model_round,
                build_checkpoint=_build_replay_context,turn=turn,sink=sink,repeated_tool_call_guard=repeated_tool_call_guard,
                source_error=source_error)
            continue
        if getattr(handler, '_knowledge_run', None) is not None and prepared.execution_context is not None:
            # Access to retained source content is still checked before sending
            # it to the model; this is not an answer review or display policy.
            await asyncio.to_thread(handler._knowledge_run.revalidate)
            from services.knowledge_workspace.answer_plan import refresh_route
            await refresh_route(prepared, handler._knowledge_run)
            from dataclasses import replace
            prepared.execution_context = replace(prepared.execution_context, feature_flags={
                **prepared.execution_context.feature_flags, 'knowledge_refs_present': True})
        _flush_visual_receipt(runtime, prepared.messages)
        from services.task_execution.request_window import chat_action_limit
        limit = chat_action_limit(runtime, request, prepared)
        if not limit and runtime is not None and content_tools.enabled(runtime, prepared.execution_context):
            from services.task_execution.content_source import prepare_selected
            if not getattr(runtime, 'chat_input_facts', None):
                await prepare_selected(runtime, request, prepared.execution_context)
        from services.tools import ToolPolicy
        from .turn_catalog import sample
        registry, outputs, discovered_names = _turn_registry(prepared, runtime, request, await sample(handler, prepared))
        prepared.turn_catalog = registry
        prepared.image_offer_variant = None
        prepared.sampled_catalog = registry
        prepared.turn_action_limit = limit
        turn_context = await current_tool_context(handler, prepared, registry)
        if turn_context and turn_context.action_limit != limit:
            from dataclasses import replace
            turn_context = replace(turn_context, action_limit=limit)
        prepared.turn_authorization = turn_context
        # A partial argument stream cannot establish that a mixed call is a read.
        # Let the normal post-admission running step start these previews.
        prepared.deferred_previews = frozenset(
            spec.name for spec in registry.specs() if ToolPolicy.requires_read_action_check(spec, turn_context)
        ) if limit and turn_context else frozenset()
        tools = prepare_tool_turn(
            registry=registry,
            core_tools=prepared.core_tools,
            discovered_names=discovered_names,
            org_id=handler.org_id,
            turn=turn,
            messages=prepared.messages,
            tool_context=prepared.tool_context,
            permission=prepared.permission,
            execution_context=turn_context,
        )
        from services.task_execution.selection_offer import phase
        phase(runtime, request)
        if (runtime and runtime.skill_runtime is not None and runtime.skill_runtime.allows_dynamic_activation
                and (activation_schema := runtime.skill_runtime.activation_schema())):
            tools.append(activation_schema)
        if runtime and runtime.skill_runtime and runtime.skill_runtime.allows_dynamic_activation:
            exit_schema = _exit_schema(runtime, getattr(prepared, 'ecom_workflow', None))
            if exit_schema:
                tools.append(exit_schema)
        if runtime and runtime.skill_runtime is not None:
            if runtime.skill_runtime.has_deferred_assets:
                tools.append(READ_SKILL_ASSET_SCHEMA)
            tools = runtime.skill_runtime.filter_protocol_tools(tools)
        knowledge_plan=getattr(prepared,'knowledge_answer_plan',None)
        fast_knowledge=(knowledge_plan and knowledge_plan.get('mode') in ('answer','missing')
                        and content_tools.semantic_intent(request, runtime) == 'explain'
                        and not content_tools.requires_continued_delivery(request, runtime))
        prepared.knowledge_answer_only = bool(fast_knowledge)
        if fast_knowledge:
            tools=[]
        from services.task_execution.model_directed import enabled as direct_enabled
        if direct_enabled(runtime) and not fast_knowledge:
            from services.task_execution.direct_loop import active_image_profiles, saved_image_plans, schemas as direct_schemas
            from services.task_execution.model_bridge import controller_for
            plans = saved_image_plans(runtime.task_execution_state)
            if active_image_profiles(runtime) or plans:
                tools = [tool for tool in tools if tool['function']['name'] != 'image_agent']
                if not plans and not content_tools.enabled(runtime, prepared.execution_context):
                    from services.task_execution.direct_loop import existing_image_source_schema
                    prepared.image_offer_variant = 'existing_source'
                    tools = [existing_image_source_schema(tool) if tool['function']['name'] == 'generate_image'
                             else tool for tool in tools]
            tools.extend(direct_schemas(runtime,controller_for(runtime)))
        elif runtime and runtime.task_execution_state is not None and not fast_knowledge:
            from services.task_execution.model_bridge import controller_for
            tools.extend(controller_for(runtime).schemas())
        elif runtime and runtime.task_bootstrap is not None and not fast_knowledge:
            from services.task_execution.bootstrap import START_TASK_SCHEMA
            tools.append(START_TASK_SCHEMA)
        if runtime and (runtime.task_execution_state is not None or runtime.task_bootstrap is not None) and not direct_enabled(runtime):
            from services.task_execution.methods import blocked_tool_names
            from services.tools.catalog import build_capability_catalog
            from services.task_execution.dispatch import annotate_task_tools, plan_dispatch_blockers
            catalog = build_capability_catalog(registry=registry)
            prepared.image_offer_variant = 'task'
            tools = annotate_task_tools(tools, catalog)
            blocked = blocked_tool_names(runtime.task_execution_state, catalog, runtime.skill_runtime)
            blocked |= plan_dispatch_blockers(runtime.task_execution_state, catalog).keys()
            tools = [tool for tool in tools if tool['function']['name'] not in blocked]
        from services.task_execution.requirement_review import coverage_blocked
        if coverage_blocked(runtime):
            from services.task_execution.bootstrap import START_TASK_SCHEMA
            tools=[START_TASK_SCHEMA]
        from services.task_execution.requirement_changes import blocked as revision_blocked,SCHEMA as REVISION_SCHEMA,phase_repair
        if runtime and runtime.task_execution_state is not None and revision_blocked(runtime):
            tools=[REVISION_SCHEMA]
            if phase_repair(runtime) and runtime.skill_runtime is not None:
                if schema := runtime.skill_runtime.activation_schema():
                    tools.append(schema)
                tools.append(DEACTIVATE_SKILL_SCHEMA)
        prepared.content_controls_available = (content_tools.enabled(runtime, prepared.execution_context)
            and not fast_knowledge and not coverage_blocked(runtime)
            and not (runtime.task_execution_state is not None and revision_blocked(runtime)))
        prepared.content_output_available = False
        prepared.content_preview_available = False
        prepared.reply_content_available = False
        prepared.image_plan_authoring = False
        prepared.saved_image_repeat = False
        prepared.allow_image_call_repair = False
        prepared.image_call_repair_needed = False
        prepared.delivery_call_repair = ()
        prepared.saved_delivery_available = False
        if prepared.content_controls_available:
            (tools, content_state, server_image_plan, reuse_source, selected_context,
             saved_source_available, single_image_edit) = await _content_offer(
                tools, prepared, runtime, request, handler, outputs, limit)
            from services.task_execution import item_confirmation
            media = item_confirmation.directive(request, runtime)
            waits = tuple(media.wait_for)
            wait_all = media.wait_all
            if (waits or wait_all) and not server_image_plan:
                save_tool = next((tool['function'] for tool in tools
                                  if tool['function']['name'] == content_objects.SAVE), None)
                if save_tool is not None:
                    label = '整组逐条确认' if wait_all else f'分别确认编号 {list(waits)}'
                    if reuse_source or content_tools.revises_saved_item(request, runtime):
                        save_tool['description'] += (' 原稿其他条目的等待条件由后台保留，本次只修订用户选定条目。'
                            '条目批准仅由真实请求及后台决策绑定，不在confirmation填写approved，不重新保存整组。')
                    else:
                        save_tool['description'] += (
                            f' 用户要求{label}。保存整组并保留原编号顺序；'
                            '用户要求立即执行其中任何条目时，必须设置 continue_execution=true，'
                            '保存整组后仅调用当前已获准的条目。'
                            + ('文生视频条目按当前工具默认参数输出，options 留空。'
                               '图片和文件仅供镜头分析时用 usage=analysis，镜头描述写进 body。'
                               if media.tool == 'generate_video' else
                               '图片条目的options填写各自已确定的比例和清晰度；'
                               '实际传给生图模型的主体、风格和颜色参考均用usage=input，仅供分析的资料才用analysis。'))
            if not server_image_plan:
                from services.task_execution.content_revision import offer as revision_offer
                tools = revision_offer(runtime, request, tools)
            from services.task_execution.save_parameter_repair import offer as repair_offer
            tools = repair_offer(runtime, request, tools)
            from services.task_execution.content_block_contract import offer_reference_drafts
            tools = offer_reference_drafts(runtime, request, tools)
            # Text-only registration cannot carry the model's per-draft selection.
            method_choice = any(content_objects.offer_draft_method(runtime, tool['function'])
                                for tool in tools if tool['function']['name'] == content_objects.SAVE)
            from services.task_execution.content_delivery import current as current_delivery, inherited_receipt
            from services.task_execution.content_blocks import authoring_format
            current_response = current_delivery(runtime, request)
            from services.task_execution import reply_content_source
            from .content_stream import is_reply_source
            if (not method_choice and (reply_content_source.enabled() or is_reply_source(runtime, request)) and authoring_format() and not server_image_plan and not reuse_source
                    and selected_context is not None and (prepared.image_plan_authoring
                        or getattr(getattr(runtime, 'skill_runtime', None), 'has_active_skills', False))
                    and content_tools.semantic_intent(request, runtime) in {'write', 'write_then_submit_images'}
                    and not content_tools.revises_saved_item(request, runtime)
                    and not (selected_context.target and selected_context.target.kind in {'content', 'ambiguous'})
                    and not (current_response.get('phase') == 'committed' and current_response.get('delivery_complete'))
                    and current_response.get('phase') != 'proposed'
                    and inherited_receipt(runtime, request)['state'] != 'complete'):
                for index, tool in enumerate(tools):
                    parameters = tool['function'].get('parameters', {})
                    if (tool['function']['name'] == content_objects.SAVE
                            and 'document' in parameters.get('properties', {})
                            and 'base' not in parameters['properties']
                            and 'ContentBlock' in parameters.get('$defs', {})):
                        tools[index] = reply_content_source.offer(tool, image_plan=prepared.image_plan_authoring)
                        prepared.reply_content_available = True
            prepared.content_output_available = not server_image_plan
            prepared.content_preview_available = any(
                t.get('function', {}).get('name') == content_objects.SAVE for t in tools)
            if content_tools.image_writing_only_request(request, runtime):
                tools = [tool for tool in tools if tool.get('function', {}).get('name') != 'generate_image']
            prepared.saved_delivery_available = saved_source_available and not server_image_plan
            input_id = content_tools.image_input_id(request)
            input_changed = content_tools.has_newer_image_input(runtime)
            if input_changed:
                prepared.messages[:] = [message for message in prepared.messages
                                       if message != {'role': 'system', 'content': content_tools.IMAGE_CALL_REPAIR}]
            prepared.allow_image_call_repair = bool(
                input_id and not server_image_plan and not input_changed
                and getattr(runtime, 'task_image_completion', None) is None
                and content_tools.checkpoint_state(runtime).get('image_call_repair_input') != input_id
                and (saved_source_available and reuse_source or single_image_edit)
                and not (media.wait_for or media.wait_all)
                and not any(block.get('type') == 'tool_step' and block.get('tool_name') not in content_tools.controls(runtime)
                            for block in blocks))
        from . import existing_image_delivery
        tools = existing_image_delivery.offer(runtime, request, tools)
        from services.tools.model_contracts import project_model_tool
        tools = [project_model_tool(tool) for tool in tools]
        from services.task_execution import request_resolution
        prepared.content_visible_tools = {tool['function']['name']: tool['function'] for tool in tools if 'function' in tool}
        prepared.content_visible_tool_names = set(prepared.content_visible_tools)
        # Authenticated handoffs and recovery do not consume a new model call.
        prepared.consumed_attempt = None
        prepared.model_visible_tools = {}
        prepared.model_offer = None
        from services.task_execution import pending_batch
        from services.task_execution.request_window import input_revision
        sampled_revision = input_revision(runtime, request) if getattr(runtime, 'chat_input_facts', None) else None
        choices = pending_batch.revision_offer(runtime, request, tools, prepared.execution_context, prepared.messages) if sampled_revision else {}
        from services.tools.argument_validation import ProposalArguments, decode_tool_arguments
        proposal_arguments = ProposalArguments(())
        sampled = False
        current_model_round = model_round
        if direct_enabled(runtime):
            from services.task_execution.direct_loop import context_message as direct_context
            prepared.messages[:]=[m for m in prepared.messages if not (
                m.get('role')=='system' and isinstance(m.get('content'),str)
                and m['content'].startswith('[Model-directed execution]'))]
            prepared.messages.append(direct_context(runtime))
        direct_snapshot=tuple(str(i.event_id) for i in runtime.task_user_changes.items if i.delivered) if (
            direct_enabled(runtime) and runtime.task_user_changes is not None) else ()
        from . import existing_image_delivery
        async def display_calls(calls):
            prepared.last_provider_output = None
            prepared.last_reasoning_content = ''
            await _execute_tools(handler=handler, request=request, prepared=prepared,
                turn=turn, turn_text='', calls=calls, previewed_call_ids=set(),
                next_model_round=model_round, cancellation_event=cancellation_event,
                sink=sink, blocks=blocks, runtime=runtime, totals=totals,
                repeated_tool_call_guard=repeated_tool_call_guard)
        async def display_failure(text):
            block = {'type': 'text', 'text': text}
            blocks.append(block)
            totals.text += text
            await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                prepared.messages, blocks, turn, next_model_round=model_round,
                repeated_tool_call_guard=repeated_tool_call_guard))
            await sink.on_block(block)
        if await existing_image_delivery.deliver(runtime, request, prepared, blocks,
                execute=display_calls, finish=display_failure):
            return None
        if existing_image_delivery.action(runtime, request) == 'display_existing':
            prepared.messages[:] = [m for m in prepared.messages if not (m.get('role') == 'system'
                and isinstance(m.get('content'), str) and m['content'].startswith('[Existing image delivery]'))]
            prepared.messages.append({'role': 'system', 'content': existing_image_delivery.recovery_context(runtime, request, blocks),
                                     '_host_context_kind': 'existing_image_delivery'})
        before_usage = dict(totals.usage) if correcting else {}
        try:
            restored = []
            if prepared.content_controls_available:
                from services.task_execution.direct_loop import restored_content_calls
                restored = restored_content_calls(runtime, prepared.content_visible_tool_names, request,
                                                  messages=prepared.messages)
            from services.task_execution.content_delivery import pending_response
            if await stop_strict_replay(original_sink):
                return None
            proposal = pending_response(runtime, request) if runtime and not restored else None
            prepared.legacy_content_replay = bool(proposal and proposal.get('version') == 1)
            if prepared.legacy_content_replay:
                prepared.content_preview_available = False
            if proposal:
                turn_text, turn_thinking, calls, previewed_call_ids = proposal['text'], '', proposal['calls'], set()
                if proposal.get('control_pending'):
                    # Keep the original rejection paired; retry the unchanged
                    # proposal as a new invocation, never a new authored draft.
                    import copy
                    calls = copy.deepcopy(calls)
                    for call in calls:
                        call['id'] = _stable_actor_tool_call_id(runtime.turn_id, current_model_round, 0,
                            call['name'], call['arguments'])
                totals.last_finish_reason = proposal.get('finish_reason')
                prepared.content_output_references = ''
                prepared.last_provider_output = None
                prepared.last_reasoning_content = ''
                if turn_text and proposal.get('reply_source'):
                    totals.text += turn_text
                elif turn_text and not (prepared.legacy_content_replay and content_objects.is_content_output(turn_text)):
                    totals.text += turn_text
                    await sink.on_text(turn_text)
            elif restored:
                # The original model round consumed this authenticated user input.
                # Dispatch still goes through the current scope, revision and tool gates.
                turn_text, turn_thinking, calls, previewed_call_ids = "", "", restored, set()
                prepared.last_provider_output = None
                prepared.last_reasoning_content = ""
            else:
                from services.task_execution.saved_image_dispatch import prepare as prepare_saved_images
                scheduled = await prepare_saved_images(runtime, request, prepared)
                if scheduled:
                    turn_text, turn_thinking, calls, previewed_call_ids = '', '', scheduled, set()
                    prepared.last_provider_output = None
                    prepared.last_reasoning_content = ''
                    totals.last_finish_reason = 'tool_calls'
                else:
                    sampled = True
                    turn_text, turn_thinking, calls, previewed_call_ids = await _read_turn(
                        prepared, tools, cancellation_event, sink, totals, blocks, runtime,
                        request.thinking_effort, thinking_mode, request,
                        model_round=current_model_round, proposal_arguments=proposal_arguments,
                    )
        finally:
            if correcting:
                image_arguments.record_usage(before_usage, totals.usage, _get_model_gateway(prepared))
            image_metrics = image_arguments.summary()
            if image_metrics is not None:
                totals.usage["image_argument_metrics"] = image_metrics
        model_round += 1
        if direct_enabled(runtime):runtime.task_direct_seen=tuple(sorted(set(runtime.task_direct_seen)|set(direct_snapshot)))
        if fast_knowledge and calls:
            raise RuntimeError('KNOWLEDGE_ANSWER_UNEXPECTED_TOOL_CALL')
        if await _input_changed_after_model(runtime):
            if sampled and sampled_revision and calls:
                withdrawn = pending_batch.sampled_proposals(runtime, request, calls, sampled_revision, prepared.model_visible_tools, proposal_arguments=proposal_arguments)
                if withdrawn:
                    runtime.checkpoint_base.setdefault(pending_batch.WITHDRAWN, {}).update(withdrawn)
            for block in blocks:
                if block.get('tool_call_id') in previewed_call_ids:
                    block.update(status='cancelled', output='已收到补充素材，按更新后的要求继续。')
                    await sink.on_block_update(block)
            if prepared.budget.stop_reason:
                await _report_pending_input(runtime, prepared, totals, blocks, sink)
                return None
            continue
        if sampled and sampled_revision:
            if any(c.get('name') == pending_batch.REVISE for c in calls):
                prepared.last_provider_output = None
            pending_batch.resolve_revisions(runtime, calls, choices, prepared.model_visible_tools, sampled_revision)
            runtime._sampled_proposals = pending_batch.sampled_proposals(
                runtime, request, calls, sampled_revision, prepared.model_visible_tools, proposal_arguments=proposal_arguments) or {}
        from services.task_execution.selection_offer import expand
        calls = expand(runtime, request, prepared, calls, proposal_arguments)
        if not calls and read_save_repair(runtime, request) is not None:
            if await stop_parameter_repair(turn, model_round, exhausted=True):
                return None
        from services.task_execution.content_completion import phase as content_phase, incomplete_text
        pending_content = content_phase(runtime, request)
        # Native image correction owns its existing one-round budget. The
        # shared completion projection must not open a second repair loop.
        native_image_repair = bool(pending_content and pending_content['stage'] == 'execute_required'
            and (prepared.allow_image_call_repair or (
                content_tools.image_input_id(request) and content_tools.checkpoint_state(runtime).get(
                    'image_call_repair_input') == content_tools.image_input_id(request))))
        from .content_stream import is_reply_source, reply_text
        reply_source = is_reply_source(runtime, request)
        active_reply = reply_source and not (runtime.checkpoint_base.get('_content_response_v1', {}).get('phase') == 'committed')
        if active_reply and sampled:
            preview = runtime.checkpoint_base['_content_preview_v1']
            if preview.get('reply_protocol') == 'strict_json' and preview.get('failure'):
                from services.task_execution.content_delivery import reject_draft
                reject_draft(runtime, request, preview, current_model_round)
                if turn_text:
                    prepared.messages.append({'role': 'assistant', 'content': turn_text})
                notice = {'type': 'text', 'text': preview['failure_notice'],
                          'content_incomplete': True, 'content_delivery_final': True}
                blocks.append(notice)
                await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                    prepared.messages, blocks, turn, next_model_round=model_round))
                await sink.on_block(notice)
                return None
        if active_reply and turn_text and (getattr(prepared, 'reply_content_available', False)
                or proposal and proposal.get('reply_source')):
            from services.task_execution.content_delivery import finish_response, stage_response
            incomplete = totals.last_finish_reason in {None, 'length', 'incomplete'}
            document = runtime.checkpoint_base['_content_preview_v1'].get('reply_document')
            if incomplete or not document:
                strict_draft = runtime.checkpoint_base['_content_preview_v1'].get('reply_protocol') == 'strict_json'
                if proposal is None:
                    await stage_response(runtime, request, prepared, blocks, turn, current_model_round,
                        turn_text, [], totals.last_finish_reason, _build_replay_context, reply_source=True)
                prepared.messages.append({'role': 'assistant', 'content': turn_text})
                finish_response(runtime, None, {'ok': False, 'code':
                    'CONTENT_REPLY_CONTINUATION_REQUIRED' if incomplete and not strict_draft
                    else 'CONTENT_REPLY_BOUNDARY_INVALID'}, request=request)
                if strict_draft or getattr(prepared, 'image_plan_authoring', False) and not incomplete:
                    notice = {'type': 'text', 'text': '（正文已保留，校验未通过，尚未保存为可执行方案。）',
                              'content_incomplete': True, 'content_delivery_final': True}
                    blocks.append(notice)
                    await sink.on_block(notice)
                await runtime.safe_point(SafePoint.AFTER_TOOL if strict_draft else SafePoint.AFTER_MODEL,
                    replay_payload=_build_replay_context(prepared.messages, blocks, turn, next_model_round=model_round))
                if incomplete and not strict_draft:
                    continue
                return None
            if not calls:
                from services.task_execution.content_delivery import reply_arguments
                arguments = reply_arguments(runtime, request, image_plan=getattr(prepared, 'image_plan_authoring', False),
                    strict=runtime.checkpoint_base['_content_preview_v1'].get('reply_protocol') == 'strict_json')
                from services.task_execution.content_delivery import current as current_delivery
                previous = current_delivery(runtime, request)
                if previous.get('error_code') == 'CONTENT_REPLY_SOURCE_MISSING':
                    # The provider may send valid plan metadata before it sends
                    # any text. Keep that input for the next ordinary reply.
                    arguments = previous['calls'][0]['arguments']
                calls = [{'id': _stable_actor_tool_call_id(runtime.turn_id, current_model_round, 0,
                         content_objects.SAVE, arguments), 'name': content_objects.SAVE, 'arguments': arguments}]
        if active_reply and not calls and not turn_text and getattr(prepared, 'reply_content_available', False):
            if (runtime.checkpoint_base['_content_preview_v1'].get('reply_protocol') == 'strict_json'
                    or getattr(prepared, 'image_plan_authoring', False)):
                await _append_turn_blocks(blocks, sink, thinking='', text='（本轮未收到可保存的方案正文。）')
            return None
        if not calls and pending_content and not proposal and not native_image_repair:
            from services.task_execution.text_delivery import check as check_delivery
            from services.task_execution.reference_boundary import for_runtime as reference_boundary
            rejection = check_delivery(runtime, request, {'purpose': 'explanation'})
            if turn_text:
                prepared.messages.append({'role': 'assistant', 'content': turn_text})
            if rejection['stopped'] or prepared.budget.stop_reason:
                if runtime.task_execution_state is not None:
                    from services.task_execution.model_bridge import review_model_completion
                    before_notice = len(blocks)
                    await review_model_completion(runtime=runtime, prepared=prepared, blocks=blocks,
                        build_checkpoint=_build_replay_context, turn=prepared.budget.turns_used,
                        next_model_round=model_round, repeated_tool_call_guard=repeated_tool_call_guard,
                        exhausted=True, sink=sink, terminal_result=terminal_task_result,
                        completion_notice=incomplete_text(pending_content))
                    totals.text += ''.join(block.get('text', '') for block in blocks[before_notice:])
                    return None
                notice = {'type': 'text', 'text': incomplete_text(pending_content), 'content_incomplete': True}
                blocks.append(notice); totals.text += notice['text']
                await sink.on_block(notice)
                return None
            prepared.messages.append({'role': 'system', 'content': '[Current content action correction]\n'
                + json.dumps(reference_boundary(runtime).value(rejection), ensure_ascii=False)})
            await runtime.safe_point(SafePoint.AFTER_MODEL, replay_payload=_build_replay_context(
                prepared.messages, blocks, turn, next_model_round=model_round,
                repeated_tool_call_guard=repeated_tool_call_guard))
            continue
        if not calls and existing_image_delivery.action(runtime, request) == 'display_existing' and not existing_image_delivery.complete(runtime, request, blocks):
            if totals.last_finish_reason != 'length' and existing_image_delivery.request_continuation(runtime, request, prepared, blocks):
                await runtime.safe_point(SafePoint.AFTER_MODEL, replay_payload=_build_replay_context(
                    prepared.messages, blocks, turn, next_model_round=model_round,
                    repeated_tool_call_guard=repeated_tool_call_guard))
                continue
        if calls and not proposal_arguments.bound:
            proposal_arguments.reset(calls)
        save_rejected = False
        if (direct_enabled(runtime) and not proposal
                and (prepared.model_offer is None or all(c['name'] in prepared.model_visible_tools for c in calls))
                and any(c['name'] == content_objects.SAVE for c in calls)):
            from services.task_execution.content_delivery import stage_response
            staged_validation = await stage_response(
                runtime, request, prepared, blocks, turn, current_model_round,
                reply_text(runtime, request) if active_reply else turn_text, calls,
                totals.last_finish_reason, _build_replay_context, source='tool', proposal_arguments=proposal_arguments,
                reply_source=active_reply or getattr(prepared, 'reply_content_available', False),
                wire_parameters=(prepared.model_visible_tools[content_objects.SAVE]['parameters']
                                 if prepared.model_offer else None))
            # Staging may have published a rejection instead of a usable checkpoint.
            # Its structural result cannot authorize a later mutable wire contract.
            save_rejected = bool(staged_validation and staged_validation[0])
        if prepared.delivery_call_repair and not prepared.budget.stop_reason:
            state = content_tools.checkpoint_state(runtime)
            targets = prepared.delivery_call_repair
            runtime.checkpoint_base[content_tools.STATE] = {
                **state, 'delivery_call_repairs': sorted(set(state.get('delivery_call_repairs', ())) | set(targets)),
            }
            prepared.messages.append({'role': 'system', 'content':
                '[Delivery check] ' + content_tools.delivery_notice(targets, ())})
            continue
        if prepared.delivery_call_repair:
            turn_text = content_tools.delivery_notice(prepared.delivery_call_repair, ())
            totals.text += turn_text
            await sink.on_text(turn_text)
        if prepared.image_call_repair_needed and not prepared.budget.stop_reason:
            state = content_tools.checkpoint_state(runtime)
            runtime.checkpoint_base[content_tools.STATE] = {
                **state, 'image_call_repair_input': content_tools.image_input_id(request),
            }
            prepared.messages.append({'role': 'system', 'content': content_tools.IMAGE_CALL_REPAIR})
            continue
        if prepared.image_call_repair_needed:
            turn_text = content_tools.IMAGE_NOT_SUBMITTED
            totals.text += turn_text
            await sink.on_text(turn_text)
        tagged = bool(getattr(prepared, 'legacy_content_replay', False)
            and prepared.content_output_available and content_objects.is_content_output(turn_text))
        indexed = None
        mixed_draft = False
        if len(calls) == 1 and calls[0]['name'] == content_objects.SAVE:
            try:
                draft = decode_tool_arguments(calls[0]['arguments'], proposal=proposal_arguments, call=calls[0])
                mixed_draft = isinstance(draft, dict) and 'document' in draft and not draft.get('continue_execution')
            except (ValueError, TypeError, RecursionError):
                pass
        if (prepared.content_output_available and (not getattr(prepared, 'content_preview_available', False)
                     or getattr(prepared, 'legacy_content_replay', False))
                and not tagged and totals.last_finish_reason != 'length'
                and (not calls or mixed_draft)):
            from services.task_execution.content_groups import index_document
            try:
                indexed = index_document(turn_text, allow_plain=content_tools.authored_text_request(request, runtime))
                if (indexed is None and not calls and not getattr(runtime, 'chat_input_facts', None)
                        and content_tools.semantic_runtime(runtime)
                        and content_tools.semantic_intent(request,runtime) is None):
                    candidate=index_document(turn_text,allow_plain=True)
                    workflow=getattr(prepared,'ecom_workflow',None)
                    if candidate is not None and workflow is not None:
                        from services.task_execution.content_delivery import stage_response,KEY as delivery_key
                        # Persist the exact visible reply before the metadata
                        # roundtrip. Recovery never asks the author to rewrite it.
                        await stage_response(runtime,request,prepared,blocks,turn,current_model_round,
                            turn_text,[],totals.last_finish_reason,_build_replay_context,
                            source='visible_text',control_pending=True)
                        bound=await workflow.bind_authored_response(len(candidate.document.items))
                        await runtime.safe_point(SafePoint.AFTER_MODEL)
                        inbox=runtime.task_user_changes
                        if inbox and any(not item.delivered for item in inbox.items):
                            runtime.checkpoint_base[delivery_key]['phase']='superseded'
                            continue
                        if bound:
                            indexed=candidate
                        else:
                            runtime.checkpoint_base[delivery_key]['phase']='superseded'
                if indexed:
                    document = indexed.document
            except ValueError:
                indexed = None  # An unindexable answer is still the user's completed reply.
        if indexed or tagged:
            await _append_turn_blocks(blocks, sink, thinking=turn_thinking, text='',
                                      thinking_duration_ms=getattr(prepared, 'last_thinking_duration_ms', None))
            # A content delivery is terminal for this round. It must not be
            # combined with a model tool request, including business effects.
            if not indexed:
                document = None
            rejection = 'mixed_tool_call' if calls else 'incomplete_output'
            if not indexed and not calls and totals.last_finish_reason != 'length':
                try:
                    document = content_objects.document_from_output(turn_text, references=prepared.content_output_references)
                except ValueError:
                    rejection = 'invalid_structure'
            if document is not None:
                if not calls and proposal is None:
                    # Register exactly this completed visible reply after a crash;
                    # never ask the model to author a replacement on recovery.
                    from services.task_execution.content_delivery import stage_response
                    await stage_response(runtime, request, prepared, blocks, turn, current_model_round,
                                         turn_text, [], totals.last_finish_reason, _build_replay_context,
                                         source='visible_text')
                arguments = json.dumps({'document': document.model_dump(mode='json', exclude_unset=True)}, ensure_ascii=False)
                save_call = {'id': _stable_actor_tool_call_id(runtime.turn_id, current_model_round, 0, content_objects.SAVE, arguments),
                             'name': content_objects.SAVE, 'arguments': arguments}
                await _execute_tools(handler=handler, request=request, prepared=prepared, turn=turn, turn_text='',
                    calls=[save_call], previewed_call_ids=set(), next_model_round=model_round,
                    cancellation_event=cancellation_event, sink=sink, blocks=blocks, runtime=runtime,
                    totals=totals, repeated_tool_call_guard=repeated_tool_call_guard, content_output_registration=True,
                    indexed_gaps=indexed.gaps if indexed else ())
                if blocks and blocks[-1].get('content_delivery_final') is True:
                    return None
                rejection = 'registration_rejected'
            text = turn_text if indexed else content_objects.render_unregistered_output(turn_text) + prepared.content_output_references
            logger.info('Legacy draft shown without registration | task={} | reason={} | chars={} | finish={}',
                        request.task_id, rejection, len(turn_text), totals.last_finish_reason)
            notice = {'type': 'text', 'text': text or content_objects.SAVE_FAILED_TEXT,
                      'content_delivery_final': True, 'content_incomplete': True}
            notice['text'] += '\n\n（正文已保留，但尚未登记为可执行方案。）'
            if totals.last_finish_reason == 'length':
                notice.update(text=notice['text'] + '\n\n（本轮输出未写完。）', content_incomplete=True)
            for block in blocks:
                if block.get('tool_call_id') in previewed_call_ids:
                    mark_undispatched(block)
                    block['output'] = '工具未执行，已保留本轮正文。'
                    await sink.on_block_update(block)
            blocks.append(notice)
            if not indexed:
                totals.text += notice['text']
            prepared.messages.append({'role': 'assistant', 'content': notice['text']})
            await sink.on_block(notice)
            return None
        saving_content = direct_enabled(runtime) and any(c['name'] == content_objects.SAVE for c in calls)
        if prepared.defer_ecom_narrative:
            if not calls:
                notice = '本轮尚未完成服务器策划，正文尚未登记为可按编号执行的方案，未提交图片。'
                if totals.last_finish_reason == 'length':
                    notice += '模型输出未写完。'
                message = (turn_text + '\n\n' if turn_text else '') + '（' + notice + '）'
                totals.text += message
                blocks.append({"type": "text", "text": message, "content_incomplete": True})
                await sink.on_block(blocks[-1])
                return None
            turn_thinking = ""
            if not saving_content:
                turn_text = ""
        if (prepared.content_output_available and totals.last_finish_reason == 'length'
                and not active_reply
                and not (saving_content and getattr(prepared, 'content_preview_available', False))):
            await _append_turn_blocks(blocks, sink, thinking=turn_thinking, text='',
                                      thinking_duration_ms=getattr(prepared, 'last_thinking_duration_ms', None))
            for block in blocks:
                if block.get('tool_call_id') in previewed_call_ids:
                    mark_undispatched(block)
                    block['output'] = '本轮输出未写完，工具未执行。'
                    await sink.on_block_update(block)
            notice = {'type': 'text', 'text': turn_text.removeprefix(prepared.sealed_narrative) + '\n\n（本轮输出未写完。）',
                      'content_incomplete': True, 'content_delivery_final': True}
            blocks.append(notice)
            await sink.on_block(notice)
            return None
        if (not calls and direct_enabled(runtime)
                and tool_argument_repairs.image_repair_can_resume(runtime, request, prepared.messages, blocks)):
            nudge = {'role': 'system', 'content': tool_argument_repairs.IMAGE_REPAIR_NUDGE}
            from services.task_execution.completion import awaiting_user_input, delivery_blocked
            if (nudge not in prepared.messages and not prepared.budget.stop_reason
                    and not awaiting_user_input(runtime, request) and not delivery_blocked(runtime)):
                prepared.messages.append(nudge)
                await runtime.safe_point(SafePoint.AFTER_MODEL, replay_payload=_build_replay_context(
                    prepared.messages, blocks, turn, next_model_round=model_round,
                    repeated_tool_call_guard=repeated_tool_call_guard))
                continue
            await finish_argument_repair(turn, model_round, tool_argument_repairs.IMAGE_REPAIR_STOP)
            return None
        await _append_turn_blocks(
            blocks,
            sink,
            thinking=turn_thinking,
            thinking_duration_ms=getattr(prepared, 'last_thinking_duration_ms', None),
            text='' if active_reply and turn_text == reply_text(runtime, request)
                or saving_content and prepared.defer_ecom_narrative
                or turn_text and runtime and turn_text == runtime.checkpoint_base.get(
                    '_content_preview_v1', {}).get('narrative_text') else turn_text.removeprefix(prepared.sealed_narrative),
        )
        if not calls:
            if direct_enabled(runtime) and content_objects.retry_pending(prepared.messages):
                # A prose claim cannot close a failed structured delivery.
                break
            has_task = runtime is not None and runtime.task_execution_state is not None
            missing_reply = sampled and not turn_text.strip() and getattr(prepared, 'public_reply_missing', False)
            fallback_text = "本轮未能生成回复。"
            if not turn_text.strip() and (not has_task or missing_reply):
                if not prepared.empty_output_retried and not prepared.budget.stop_reason:
                    prepared.empty_output_retried = True
                    if thinking_mode != 'disabled':
                        thinking_mode = None
                    prepared.messages.append(_empty_notice(request_input_revision(runtime, request)))
                    continue
                if (not prepared.empty_output_retried and prepared.budget.stop_reason == 'wrap_up_budget'
                        and prepared.budget.remaining > 0 and any(b.get('type') == 'tool_step' for b in blocks)):
                    # The reserved synthesis is the first opportunity to summarize.
                    prepared.messages.append(_empty_notice(request_input_revision(runtime, request)))
                    return None
            if has_task:
                from services.task_execution.model_bridge import review_model_completion
                if turn_text:
                    prepared.messages.append({'role': 'assistant', 'content': turn_text})
                if await review_model_completion(runtime=runtime, prepared=prepared, blocks=blocks,
                        build_checkpoint=_build_replay_context, turn=turn, next_model_round=model_round,
                        repeated_tool_call_guard=repeated_tool_call_guard, sink=sink,
                        exhausted=bool(fast_knowledge), terminal_result=terminal_task_result,
                        completion_notice=fallback_text if missing_reply else None):
                    continue
                return None
            if not turn_text.strip():
                totals.text += fallback_text
                blocks.append({"type": "text", "text": fallback_text, "content_delivery_final": True,
                               "content_incomplete": True})
                await sink.on_block(blocks[-1])
            return None
        if content_tools.repeats_delivered_image(runtime, request, calls, blocks):
            return None
        guard_calls=calls
        if direct_enabled(runtime):
            from services.task_execution.direct_loop import plan_guard_calls
            guard_calls=plan_guard_calls(calls, proposal_arguments=proposal_arguments)
        from services.task_execution.content_delivery import input_revision
        repeated_tool_call_action = repeated_tool_call_guard.observe(
            guard_calls, input_revision=input_revision(runtime, request), proposal=proposal_arguments,
            exploring=tool_progress.can_wrap(runtime) and (
                all(c['name'] == content_tools.DISCOVER for c in calls)))
        if repeated_tool_call_action == "stop":
            if all(call['name'] == content_objects.SAVE for call in calls):
                if await stop_parameter_repair(turn, model_round, exhausted=True):
                    return None
                notice = {'type': 'text', 'text': content_objects.SAVE_FAILED_TEXT,
                          'content_delivery_final': True, 'content_incomplete': True}
                blocks.append(notice)
                totals.text += notice['text']
                await sink.on_block(notice)
                return None
            summarize = (tool_progress.can_wrap(runtime)
                         and any(m.get('role') == 'tool' for m in prepared.messages)
                         and tool_progress.read_only(calls))
            await _stop_repeated_tool_calls(
                summarize=summarize, calls=calls,
                previewed_call_ids=previewed_call_ids,
                blocks=blocks,
                sink=sink,
                totals=totals,
            )
            if summarize:
                prepared.progress_stop_reason = '已停止重复的相同读取请求，最后一次请求未启动。'
            return None
        form_hint = await _execute_tools(
            handler=handler,
            request=request,
            prepared=prepared,
            turn=turn,
            turn_text=turn_text,
            calls=calls,
            model_offer=prepared.model_offer, save_rejected=save_rejected, proposal_arguments=proposal_arguments,
            previewed_call_ids=previewed_call_ids,
            next_model_round=model_round,
            cancellation_event=cancellation_event,
            sink=sink,
            blocks=blocks,
            runtime=runtime,
            totals=totals,
            repeated_tool_call_guard=repeated_tool_call_guard,
            repeated_tool_call_nudge=(
                _REPEATED_TOOL_CALL_NUDGE
                if repeated_tool_call_action == "nudge" else None
            ),
        )
        if saving_content and await stop_strict_replay(original_sink):
            return None
        if await stop_parameter_repair(turn, model_round):
            return None
        if runtime is not None and tool_argument_repairs.stopped(runtime, request):
            await finish_argument_repair(turn, model_round, tool_argument_repairs.stop_message(runtime))
            return None
        if getattr(handler, '_content_delivery_close_stopped', False):
            handler._content_delivery_close_stopped = False
            return None
        delivery_closed = bool(getattr(handler, '_content_delivery_closed', False))
        handler._content_delivery_closed = False
        delivery_final = bool(blocks and blocks[-1].get('content_delivery_final') is True)
        if saving_content:
            response = runtime.checkpoint_base.get('_content_response_v1') or {}
            delivery_final = delivery_final or (response.get('phase') == 'committed' and response.get('delivery_complete')
                    and any(b.get('content_artifact_id') == response.get('artifact_id')
                            and b.get('content_delivery_final') for b in blocks))
        if delivery_final or delivery_closed:
            decision = await finish_saved_delivery(turn, model_round)
            if decision is True:
                return None
            if decision is False:
                continue
        if saving_content and content_objects.save_repair_exhausted(prepared.messages, runtime, request):
            if await stop_parameter_repair(turn, model_round, exhausted=True):
                return None
            break
        executor = getattr(handler, "_tool_executor", None)
        image_metrics = image_arguments.summary()
        if image_metrics is not None:
            totals.usage["image_argument_metrics"] = image_metrics
        resource_stop = ("" if tool_progress.can_wrap(runtime) else
                         getattr(getattr(executor, "_tool_runtime", None), "resource_stop_reason", ""))
        if await finish_inline_receipt(turn, model_round):
            return None
        result_stop = getattr(handler, "_tool_result_stop_reason", "")
        if getattr(handler, '_request_response_stop', False):
            response = getattr(runtime, 'checkpoint_base', {}).get('_request_response_v1')
            if response and response['input_revision'] != request_input_revision(runtime, request):
                handler._request_response_stop = False
                handler._tool_result_stop_reason = ''
                if (response.get('projected') and runtime.task_execution_state is not None
                        and runtime.task_execution_state.status == 'waiting_input'):
                    from services.task_execution.model_bridge import commit_projection
                    candidate = runtime.task_execution_state.model_copy(update={
                        'revision': runtime.task_execution_state.revision + 1, 'status': 'active'})
                    await commit_projection(runtime=runtime, candidate=candidate, prepared=prepared,
                        blocks=blocks, point=SafePoint.BEFORE_MODEL, build_checkpoint=_build_replay_context,
                        turn=turn, next_model_round=model_round,
                        repeated_tool_call_guard=repeated_tool_call_guard)
                continue  # A delivered answer/attachment superseded the question.
            if response and response.get('projected'):
                return None  # Question and waiting state were committed together.
        if getattr(handler, "_terminal_image_pending", False) and not resource_stop and not direct_enabled(runtime):
            return None
        if not resource_stop and _superseded_input_failure(runtime, result_stop):
            handler._tool_result_stop_reason = ''
            continue
        stop_message = resource_stop or result_stop
        if isinstance(stop_message, str) and stop_message:
            blocks.append({"type": "text", "text": stop_message})
            if getattr(runtime, 'checkpoint_base', {}).get('_request_response_v1'):
                blocks[-1]['request_response_final'] = True
            totals.text += stop_message
            await sink.on_block(blocks[-1])
            return None
        # FormBlockResult 是一个完整的交付物，不再发起额外的模型回合。
        # 这样既避免重复文案，也保证表单是该消息唯一的确认入口。
        if getattr(handler, "_terminal_form_pending", False):
            return None
        if getattr(handler, "_terminal_change_set_pending", False):
            return None
        if form_hint:
            return form_hint
    if await stop_parameter_repair(prepared.budget.turns_used, model_round, exhausted=True):
        return None
    if direct_enabled(runtime) and tool_argument_repairs.unresolved_image_batch(runtime, request, prepared.messages, blocks):
        await finish_argument_repair(prepared.budget.turns_used, model_round, tool_argument_repairs.IMAGE_REPAIR_STOP)
        return None
    if direct_enabled(runtime) and content_objects.retry_pending(prepared.messages):
        notice = {'type': 'text', 'text': content_objects.SAVE_FAILED_TEXT, 'content_delivery_final': True, 'content_incomplete': True}
        blocks.append(notice)
        totals.text += notice['text']
        await sink.on_block(notice)
        return None
    if runtime and runtime.task_execution_state is not None:
        from services.task_execution.model_bridge import review_model_completion
        await review_model_completion(runtime=runtime, prepared=prepared, blocks=blocks,
            build_checkpoint=_build_replay_context, turn=prepared.budget.turns_used,
            next_model_round=model_round, repeated_tool_call_guard=repeated_tool_call_guard,
            exhausted=True, sink=sink, terminal_result=terminal_task_result)
    elif runtime and getattr(runtime,'task_requirement_review',None) is not None:
        notice={'type':'text','text':'已达到本次执行预算，任务交付要求尚未核对完成；原请求与核对记录已保留，未启动外部执行。',
            'task_status':'partial'}
        blocks.append(notice)
        await sink.on_block(notice)
    return None


_IMAGE_DELIVERY_COMPLETE = '<image-delivery-complete/>'


def _image_delivery_can_finish_silently(runtime):
    """Only an applied image event with a complete physical outcome can close silently."""
    from services.task_execution.completion import awaiting_user_input
    if awaiting_user_input(runtime, getattr(runtime, '_content_delivery_request', None)):
        return False
    event = getattr(runtime, 'task_image_completion', None)
    if event is None or not event.event_artifact_ids or runtime.task_unreviewed_changes:
        return False
    state = runtime.task_execution_state
    if not state.model_directed:
        return False
    from services.task_execution.direct_loop import end_candidate

    return end_candidate(state).status == 'completed'


async def _read_turn(
    prepared: Any, tools: list[dict[str, Any]], cancellation_event: asyncio.Event,
    sink: ExecutionSink, totals: StreamTotals, blocks: list[dict[str, Any]],
    runtime: ConversationTurnRuntime | None, thinking_effort: str | None = None,
    thinking_mode: str | None = None, request: ChatExecutionRequest | None = None,
    model_round: int = 0, task_review: bool | str = False, proposal_arguments=None,
) -> tuple[str, str, list[dict[str, Any]], set[str]]:
    from services.agent.observability.model_request import capture_requests, record_turn_projection
    book = getattr(prepared, 'recovery_receipts', None)
    if book and not book.current(runtime, request):
        prepared.recovery_receipts = None
    rows = []
    with capture_requests(rows):
        try:
            result = await _read_turn_impl(
                prepared, tools, cancellation_event, sink, totals, blocks, runtime, thinking_effort,
                thinking_mode, request, model_round, task_review, proposal_arguments)
            record_turn_projection(rows, result[0], bool(result[2]))
            return result
        finally:
            from services.task_execution.image_visual_input import clear
            clear(runtime)
            if runtime is not None and rows:
                # Only bounded tool schemas enter the private checkpoint.
                # Scalar logs retain digests/sizes, never prompts or schemas.
                from services.agent.observability.model_request import checkpoint_requests
                checkpoint_requests(runtime.checkpoint_base, rows, model_round, thinking_mode, thinking_effort)


async def _read_turn_impl(
    prepared: Any,
    tools: list[dict[str, Any]],
    cancellation_event: asyncio.Event,
    sink: ExecutionSink,
    totals: StreamTotals,
    blocks: list[dict[str, Any]],
    runtime: ConversationTurnRuntime | None,
    thinking_effort: str | None = None,
    thinking_mode: str | None = None,
    request: ChatExecutionRequest | None = None,
    model_round: int = 0,
    task_review: bool | str = False,
    proposal_arguments=None,
) -> tuple[str, str, list[dict[str, Any]], set[str]]:
    from services.task_execution.save_parameter_repair import read as read_save_repair
    silent_save_repair = not task_review and read_save_repair(runtime, request) is not None
    turn_text = ""
    turn_thinking = ""
    calls: dict[int, dict[str, Any]] = {}
    prepared.consumed_attempt = None
    prepared.model_offer = None
    prepared.model_visible_tools = {}
    response_tools = None
    prepared.last_provider_output = None
    prepared.last_reasoning_content = ""
    prepared.content_output_references = ""
    totals.last_finish_reason = None
    reply_authoring = not task_review and getattr(prepared, 'reply_content_available', False)
    from .content_stream import append_reply, delivery_id, reply_text
    pending_reply = reply_text(runtime, request) if reply_authoring else ''
    from services.task_execution.content_delivery import current as current_delivery
    response = current_delivery(runtime, request) if reply_authoring else {}
    reply_continuation = bool(pending_reply and response.get('error_code') == 'CONTENT_REPLY_CONTINUATION_REQUIRED')
    reply_retry = bool(pending_reply and response.get('phase') == 'rejected' and not reply_continuation)
    reply_key = delivery_id(runtime) if reply_continuation else None
    if reply_authoring and not reply_retry:
        from services.task_execution.reply_content_source import ReplyDocument
        image_plan_reply = (runtime.checkpoint_base['_content_preview_v1'].get('image_plan_reply', False)
                            if reply_continuation else getattr(prepared, 'image_plan_authoring', False))
        reply_document = ReplyDocument(image_plan=image_plan_reply)
        previous_markup = runtime.checkpoint_base.get('_content_preview_v1', {}).get('reply_markup', '') if reply_continuation else ''
        if previous_markup:
            reply_document.feed(previous_markup)
        reply_markup = previous_markup

        async def publish_reply(visible):
            if not visible:
                return
            preview = runtime.checkpoint_base['_content_preview_v1']
            offset = len(preview['visible_text'].encode('utf-8'))
            preview['visible_text'] += visible
            append_reply(blocks, visible, reply_key)
            totals.text += visible
            await sink.on_text(visible, content_delivery_id=reply_key, content_offset=offset, from_reply=True)
    builtin_sources: dict[str, str] = {}
    previewed_indices: set[int] = set()
    preview_ids: dict[int, str] = {}
    model_gateway = _get_model_gateway(prepared)
    # Old in-band delivery markers must never be emitted as text. Ordinary
    # response chunks use the chat stream directly, independently of tools.
    probing_legacy = (not task_review and getattr(prepared, 'legacy_content_replay', False)
                      and getattr(prepared, 'content_output_available', False))
    from services.task_execution.direct_loop import followup_source
    awaiting_content_owner = runtime is not None and runtime.task_execution_state is None and followup_source(runtime) is not None
    defer_narrative = getattr(prepared, "defer_ecom_narrative", False)
    image_completion = not task_review and getattr(runtime, 'task_image_completion', None) is not None
    image_reply = (not task_review and not image_completion and request is not None and not defer_narrative
                   and (content_tools.image_execution_request(request, runtime)
                        or getattr(prepared, 'saved_image_repeat', False)))
    silent_delivery = image_completion and _image_delivery_can_finish_silently(runtime)
    image_repair_pending = (not task_review and runtime is not None
        and tool_argument_repairs.image_repair_can_resume(runtime, request, prepared.messages, blocks))
    native_continuation = bool(getattr(runtime, 'checkpoint_base', {}).get('_continuation_input'))
    delivery = (content_tools.requested_deliveries(request, runtime)
                if not task_review and not native_continuation and not image_completion
                and request is not None and not defer_narrative else {})
    video_receipts = set(getattr(prepared, 'video_acceptance_by_task', {}).values()) if (
        not task_review and not native_continuation) else set()
    missing_delivery, attempted = {}, set()
    video_pending = False
    if video_receipts and 'video' not in delivery:
        delivery['video'] = '视频'
    for kind, label in delivery.items():
        status, tried = content_tools.delivery_evidence(runtime, prepared, blocks, kind)
        if status == 'accepted':
            video_pending = True
        elif status is None:
            missing_delivery[kind] = label
            if tried:
                attempted.add(kind)
    prepared.delivery_status_incomplete = bool(missing_delivery)
    from . import existing_image_delivery
    display_pending = (existing_image_delivery.action(runtime, request) == 'display_existing'
                       and not existing_image_delivery.complete(runtime, request, blocks))
    from services.task_execution.content_completion import phase as content_phase
    draft_pending = content_phase(runtime, request) if not task_review else None
    stream_narrative = (not reply_authoring and not defer_narrative and not image_reply
        and not silent_delivery and not missing_delivery and not video_pending and not display_pending
        and bool(draft_pending) and draft_pending['stage'] == 'author_required'
        and content_tools.semantic_intent(request, runtime) == 'write'
        and not content_objects.catalog(runtime.task_execution_state)
        and not getattr(getattr(runtime, 'skill_runtime', None), 'has_active_skills', False)
        and not probing_legacy)
    defer_narrative = (defer_narrative or image_reply or silent_delivery or bool(missing_delivery)
                       or video_pending or display_pending or bool(draft_pending) or image_repair_pending)
    # An optional planning method may still produce a protected planner batch.
    # Hold its prose until the calls are known, retaining each preview position.
    workflow = getattr(prepared, 'ecom_workflow', None)
    method_pending = (not defer_narrative and not reply_authoring and not task_review
                      and not probing_legacy and getattr(workflow, "method_only", None)
                      and workflow.method_only())
    pending_previews: list[tuple[dict[str, Any], int]] = []
    sealed = 0

    async def publish_preview(block: dict[str, Any], offset: int) -> None:
        nonlocal sealed
        if offset > sealed:
            # Close only the public prefix. The assistant tool message still needs
            # the whole model turn, including any suffix following this preview.
            segment = {"type": "text", "text": turn_text[sealed:offset]}
            if method_pending:
                totals.text += segment["text"]
                await sink.on_text(segment["text"])
            blocks.append(segment)
            await sink.on_block(segment)
            sealed = offset
            prepared.sealed_narrative = turn_text[:offset]
        blocks.append(block)
        await sink.on_block(block)

    from services.handlers.interrupt_anchor import project_interrupt_history

    skills = runtime.skill_runtime if runtime and not task_review else None
    messages = project_interrupt_history(prepared.messages)
    messages = [{"role": "system", "content": _EMPTY_NOTICE} if _is_empty_notice(m) else m for m in messages]
    if image_completion:
        from services.task_execution.image_continuation import model_recovery_facts

        instruction = (
            '这是已核验的图片任务完成事件。图片结果已由系统发布，按完成事件处理原目标剩余的要求。'
            '如有失败，按已记录的结果说明，不自动重提交失败的图片。'
        )
        failures = model_recovery_facts(runtime)
        if failures:
            instruction += (' 以下为原任务的失败判定。受理未知时查询原任务；'
                            '继续可独立完成的交付并保留已发布成果。\n'
                            + json.dumps(failures, ensure_ascii=False))
        if silent_delivery:
            instruction += (
                '如果已发布的图片已满足用户全部要求，且没有待处理的追加要求，'
                '只返回 ' + _IMAGE_DELIVERY_COMPLETE + '，无需再发完成通知。'
                '如果用户还要求其他交付，直接完成那些工作。'
            )
        messages = [*messages, {'role': 'system', 'content': instruction}]
    strict_request = False
    if reply_authoring and not (reply_continuation or reply_retry or pending_reply or response.get('phase')):
        from services.task_execution import structured_skill_reply
        strict_request = (structured_skill_reply.supported(model_gateway)
                          and not structured_skill_reply.requires_skill_tools(skills))
    # Private reviews inherit the prepared stream, but must report any stray
    # tool call to the verdict validator even after a summary retry.
    summary_only = not task_review and getattr(prepared, 'empty_output_retried', False)
    # Text recovery is a provider protocol, not merely a tool-choice hint.
    # Re-evaluate it on each round so a later registration can use tools again.
    recovering_text = reply_authoring and response.get('error_code') in {
        'CONTENT_REPLY_SOURCE_MISSING', 'CONTENT_REPLY_CONTINUATION_REQUIRED'}
    answer_only = not task_review and getattr(prepared, 'knowledge_answer_only', False)
    text_only = strict_request or summary_only or recovering_text or answer_only
    if text_only or task_review:
        tools = []
    model_messages = skills.model_messages(messages, tools) if skills else messages
    # Production gateways bind the projection to each attempt after refreshing access.
    if not getattr(prepared, 'project_receipts_on_attempt', False):
        from services.tools.business_facts import project_messages
        from .managed_receipts import project as project_managed
        model_messages = project_messages(project_managed(model_messages, None, lambda _: False, None))
    visual_input = None
    if runtime is not None and not task_review:
        from services.task_execution.image_visual_input import prepare as prepare_visual_input
        visual_input = prepare_visual_input(runtime, model_messages)
        from services.task_execution.direct_loop import context_message
        model_messages = [context_message(runtime) if m.get('_host_context_kind') == 'task_execution' else
            {**m, 'content': existing_image_delivery.recovery_context(runtime, request, blocks)}
            if m.get('_host_context_kind') == 'existing_image_delivery' else m for m in model_messages]
    if not task_review and (visual_notice := content_tools.visual_context_notice(model_messages)):
        model_messages = [*model_messages, {'role': 'system', 'content': visual_notice}]
    from services.task_execution.image_reference_catalog import for_runtime
    image_references = for_runtime(runtime) if not task_review else None
    from services.task_execution.reference_boundary import ModelReferenceBoundary
    model_messages, tools = ModelReferenceBoundary(image_references).model_input(model_messages, tools)
    strict_reply = None
    strict_calls = False
    if strict_request:
        from services.task_execution.request_window import action as resolved_action
        action = resolved_action(runtime, request)
        frame = content_tools.semantic_context(request, runtime)
        images = content_objects.current_source_images(request, runtime)
        image_plan = getattr(prepared, 'image_plan_authoring', False)
        fixed_materials = structured_skill_reply.inherit_material_selection(frame, images, image_plan=image_plan)
        choose_materials = image_plan and not fixed_materials and bool(images or (frame and frame.materials))
        image_count = action.image_count if action else None
        response_format = structured_skill_reply.response_format(image_count,
            inherit_materials=fixed_materials, require_materials=choose_materials, image_plan=image_plan)
        strict_reply = structured_skill_reply.SkillDraft(response_format, '\n'.join(
            m['content'] for m in model_messages if m['role'] in {'system', 'developer'} and isinstance(m.get('content'), str)),
            image_count=image_count)
        # Bind even a zero-chunk response to the input sampled here.
        from services.task_execution.content_delivery import input_revision
        reply_key = delivery_id(runtime, new=True, rotate=True)
        runtime.checkpoint_base['_content_preview_v1'].update(
            reply_source=True, visible_text='', reply_input_revision=input_revision(runtime, request),
            image_plan_reply=image_plan, reply_protocol='strict_json')
        material_notice = (' 本轮素材用途已确定，由后台绑定；方案中省略 materials。' if fixed_materials else
            ' 阅读用户原话并核对目录，为每项明确选择图片用途。要让生图模型参考产品或风格时用 input；'
            '只理解资料时用 analysis。确认该项无需任何图片时填 []。' if choose_materials else '')
        image_guidance = structured_skill_reply.IMAGE_PLAN_GUIDANCE if image_plan else ''
        model_messages.append({'role': 'system', 'content':
            structured_skill_reply.GUIDANCE + image_guidance + material_notice})
    if reply_retry:
        model_messages.append({'role': 'system', 'content':
            '上一份普通回复已显示，板块已由平台记录。本轮仅处理登记，不再输出正文。'})
    if reply_continuation:
        model_messages.append({'role': 'system', 'content':
            '上一份正文被截断，只从断点继续输出缺少的部分，后续方案和板块使用已说明的标记。'
            '不要重写已显示正文，也不要重复已有标记。'})
    elif reply_authoring and strict_reply is None and not reply_retry:
        from services.task_execution.reply_content_source import guidance as reply_guidance
        model_messages.append({'role': 'system', 'content':
            '当前是新稿创作，正文直接写在普通助手回复。以下传输规则适用于全部可见板块。'
            + reply_guidance(image_plan=getattr(prepared, 'image_plan_authoring', False))})
    if draft_pending and not reply_authoring:
        from services.task_execution.content_revision import model_view as content_model_view
        action_instruction = ('仅按当前修复Schema提交，禁止document整组重交；原稿保留，成功回执前不能宣称已保存。'
            if draft_pending['stage'] == 'save_repair_required' else
            '按当前next_tool继续。需要修订时按实际读取条目填写base+updates；'
            '要求出图时continue_execution=true，只改文字为false。保存成功回执才表示已保存；'
            '实际执行回执才表示已提交。缺少必要信息时用clarification询问，不以说明代替保存或执行。')
        model_messages.append({'role': 'system', 'content': '[Current saved draft action]\n'
            + json.dumps(content_model_view(runtime, draft_pending), ensure_ascii=False) + '\n' + action_instruction})
    if stream_narrative:
        model_messages.append({'role': 'system', 'content': content_tools.ORDINARY_DRAFT_INSTRUCTION})
        tools = content_tools.ordinary_draft_tools(tools)
    from services.task_execution.selection_offer import aggregate, project
    tools, model_messages = project(runtime, request, prepared, tools, aggregate(runtime, model_messages))
    stream_kwargs = {
        "messages": model_messages,
        "tools": tools,
        "reasoning_effort": thinking_effort,
        "thinking_mode": thinking_mode,
        **prepared.stream_kwargs,
    }
    if text_only or task_review:
        stream_kwargs.update(tools=[], enable_builtin_tools=False)
        stream_kwargs.pop('tool_choice', None)
    if strict_reply is not None:
        # Keep the application-side save definition for validation and recovery.
        # The provider authors only the structured draft in this sampling round.
        stream_kwargs.update(response_format=response_format)
        stream_kwargs.pop('max_tokens', None)
        stream_kwargs.pop('max_completion_tokens', None)
    if task_review:
        from services.model_reasoning import supports_off
        review_mode = ('disabled' if supports_off(getattr(model_gateway, 'model_id', ''),
                       getattr(model_gateway, 'provider', '')) else None)
        stream_kwargs.update(max_tokens=6000 if task_review == 'plan_facts' else 2048, thinking_mode=review_mode)
    # 旧测试/兼容入口仍可注入 adapter-shaped double；只有永久 Gateway
    # 消费本地 turn_index，不能把该内部字段转发给旧 Provider adapter。
    from services.model_gateway import ModelGatewaySession

    if isinstance(model_gateway, ModelGatewaySession):
        stream_kwargs["turn_index"] = model_round
        stream_kwargs['skill_context'] = bool(skills and skills.has_active_skills)
    # Apply the public text contract only to ordinary chat, after projection.
    # Dedicated authoring/review protocols already own their response format.
    public_output = None
    if getattr(prepared, 'public_reply_contract', False) and not (
            task_review or reply_authoring or probing_legacy or draft_pending or silent_save_repair
            or stream_kwargs.get('response_format')):
        from .public_output import PublicOutput, enable
        stream_kwargs['messages'] = enable(stream_kwargs['messages'])
        public_output = PublicOutput()
    prepared.public_reply_missing = False
    # A verified delivery can acknowledge completion without a public message.
    # Track only the exact protocol token, never retain unframed model prose.
    silent_ack = '' if silent_delivery and public_output is not None else None
    from services.agent.observability.chat_stream import ModelTurnTiming
    from services.agent.observability.chat_lifecycle import chat_phase
    chat_phase('model.begin', task_id=request.task_id if request else None, model_round=model_round)
    model_timing = ModelTurnTiming()
    stream = model_gateway.stream_chat(
        **stream_kwargs,
    )
    from .content_stream import PromptPreview
    prompt_preview = (PromptPreview(runtime) if runtime is not None and not task_review
                      and not reply_authoring and not reply_text(runtime, request)
                      and getattr(prepared, 'content_preview_available', False) else None)
    # Only the draft parameters are previewable for a bound registration.
    # Free narration has no committed receipt, even after a tool delta.
    from services.task_execution.request_resolution import binding
    bound_registration = stream_narrative and bool((binding(runtime) or {}).get('action'))
    narrative_preview = (prompt_preview or PromptPreview(runtime)) if stream_narrative and not bound_registration else None
    from services.adapters.dashscope.chat_adapter import DashScopeStreamProtocolError
    from services.model_gateway_retry import ModelGatewayError
    async def receive_text(text: str) -> None:
        # Only the public projection is checkpointed, echoed to the UI or
        # replayed as assistant text. Protocol receipts remain separate.
        nonlocal turn_text, probing_legacy
        if not text:
            return
        turn_text += text
        if narrative_preview is not None:
            await narrative_preview.update_narrative(turn_text, blocks, sink, totals)
        if defer_narrative or method_pending:
            return
        if probing_legacy:
            prefix = turn_text.lstrip()
            if content_objects.OUTPUT_START.startswith(prefix) or content_objects.is_content_output(prefix):
                return
            probing_legacy = False
            text = turn_text
        totals.text += text
        await sink.on_text(text)

    from services.website_chat_cost import TurnMeter
    meter = TurnMeter()
    stream_iterator = stream.__aiter__()
    while True:
        next_chunk = asyncio.create_task(stream_iterator.__anext__())
        cancel_waiter = asyncio.create_task(cancellation_event.wait())
        command_waiter = (
            asyncio.create_task(runtime.wait_for_command())
            if runtime is not None else None
        )
        wait_set = {next_chunk}
        wait_set.add(cancel_waiter)
        if command_waiter is not None:
            wait_set.add(command_waiter)
        try:
            done, _ = await asyncio.wait(
                wait_set,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            # 外层 execute_chat/Actor 在等待竞争任务时被取消，也必须收口
            # __anext__；否则 Gateway 的 Provider stream 会脱离主任务继续
            # 运行，最终产生未领取的 provider 异常或继续产生输出。
            pending_tasks = [
                task for task in (next_chunk, cancel_waiter, command_waiter)
                if task is not None
            ]
            for task in pending_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending_tasks, return_exceptions=True)
            raise

        # 命令先到时主动结束 provider stream；随后 safe_point 会刷盘并
        # 把 PAUSE/CANCEL 归约为控制流异常。不会每个 token 查询数据库。
        if cancel_waiter in done and next_chunk not in done:
            next_chunk.cancel()
            await asyncio.gather(next_chunk, return_exceptions=True)
            if command_waiter is not None:
                command_waiter.cancel()
                await asyncio.gather(command_waiter, return_exceptions=True)
            await _check_cancelled(
                cancellation_event, request, prepared.messages, blocks,
                totals, "stream",
            )

        if command_waiter is not None and command_waiter in done and next_chunk not in done:
            next_chunk.cancel()
            await asyncio.gather(next_chunk, return_exceptions=True)
            cancel_waiter.cancel()
            await asyncio.gather(cancel_waiter, return_exceptions=True)
            await runtime.safe_point(SafePoint.MODEL_CHUNK)
            break

        if command_waiter is not None and not command_waiter.done():
            command_waiter.cancel()
            await asyncio.gather(command_waiter, return_exceptions=True)
        if not cancel_waiter.done():
            cancel_waiter.cancel()
        await asyncio.gather(cancel_waiter, return_exceptions=True)

        try:
            chunk = next_chunk.result()
            attempt = getattr(chunk, "attempt_context", None)
            if response_tools is not None and attempt is not prepared.consumed_attempt:
                raise RuntimeError("MODEL_TOOL_ATTEMPT_CHANGED")
            if response_tools is None:
                from services.model_tool_offer import consumed_functions
                prepared.consumed_attempt = attempt
                response_tools = consumed_functions(attempt)
                prepared.model_visible_tools = response_tools.functions
                if content_objects.SAVE not in prepared.model_visible_tools:
                    prompt_preview = None
        except StopAsyncIteration:
            if public_output is not None:
                prepared.public_reply_missing = (
                    not calls and not turn_text.strip()
                    and (not defer_narrative or silent_delivery and silent_ack != _IMAGE_DELIVERY_COMPLETE)
                )
            break
        except (DashScopeStreamProtocolError, ModelGatewayError, ConnectionError, TimeoutError) as error:
            original = getattr(error, 'original', error)
            if strict_reply is not None:
                from .content_stream import interrupted_reply
                if not interrupted_reply(original, received=response_tools is not None):
                    raise
                totals.last_finish_reason = 'incomplete'
                break
            if not isinstance(original, DashScopeStreamProtocolError):
                raise
            visible_reply = reply_authoring and bool(turn_text)
            if not visible_reply and (
                    not prompt_preview or not prompt_preview.text or len(calls) != 1
                    or any(c.get('name') != content_objects.SAVE for c in calls.values())):
                raise
            totals.last_finish_reason = 'incomplete'
            break
        if runtime:
            await runtime.safe_point(SafePoint.MODEL_CHUNK)
            if runtime.task_user_changes and any(item.attachments and not item.delivered
                                                 for item in runtime.task_user_changes.items):
                _accumulate_usage(totals, chunk, meter)
                close = getattr(stream_iterator, 'aclose', None)
                if close is not None:
                    await close()
                break
        await _check_cancelled(
            cancellation_event, request, prepared.messages, blocks,
            totals, "stream",
        )
        provider_output = getattr(chunk, "provider_output", None)
        if isinstance(provider_output, dict):
            prepared.last_provider_output = provider_output
        event = getattr(chunk, "builtin_tool_event", None)
        if strict_reply is not None and (chunk.tool_calls or event):
            # No provider action can enter the host-only save/clarification path.
            strict_calls = True
            event = None
        if isinstance(event, dict) and event:
            from services.handlers.chat.builtin_tools import present_builtin_event
            block = present_builtin_event(event)
            existing = next((i for i, b in enumerate(blocks) if b.get("tool_call_id") == block["tool_call_id"]), None)
            if existing is None:
                blocks.append(block)
                await sink.on_block(block)
            else:
                blocks[existing] = block
                await sink.on_block_update(block)
            for source in event.get("sources", []):
                builtin_sources[source["url"]] = source.get("title") or source["url"]
        # A text-only correction is not a second public reasoning step.
        if chunk.thinking_content and not silent_save_repair and not (summary_only and public_output is not None):
            model_timing.on_thinking()
            turn_thinking += chunk.thinking_content
            if not defer_narrative and not method_pending:
                totals.thinking += chunk.thinking_content
                await sink.on_thinking(chunk.thinking_content)
        if chunk.content and not silent_save_repair and not reply_retry:
            model_timing.on_text()
            if model_timing.chunks == 1:
                chat_phase('model.first_body', task_id=request.task_id if request else None, model_round=model_round)
            if reply_authoring:
                if reply_key is None:
                    from services.task_execution.content_delivery import input_revision
                    previous = runtime.checkpoint_base.get('_content_preview_v1', {})
                    reply_key = delivery_id(runtime, new=True, rotate=bool(previous.get('visible_text')))
                    runtime.checkpoint_base['_content_preview_v1'].update(
                        reply_source=True, visible_text='', reply_input_revision=input_revision(runtime, request),
                        image_plan_reply=getattr(prepared, 'image_plan_authoring', False))
                if strict_reply is not None:
                    visible = strict_reply.feed(chunk.content)
                else:
                    reply_markup += chunk.content
                    visible = reply_document.feed(chunk.content)
                turn_text += visible
                await publish_reply(visible)
                if strict_reply is not None and strict_reply.invalid:
                    _accumulate_usage(totals, chunk, meter)
                    totals.last_finish_reason = 'incomplete'
                    await stream_iterator.aclose()
                    break
            else:
                if silent_ack is not None:
                    token = (silent_ack + chunk.content).lstrip()
                    if token.startswith(_IMAGE_DELIVERY_COMPLETE):
                        token = token.rstrip()
                    silent_ack = token if _IMAGE_DELIVERY_COMPLETE.startswith(token) else None
                await receive_text(public_output.feed(chunk.content) if public_output is not None else chunk.content)
        if chunk.tool_calls and not text_only:
            # Even missing evidence produces a closed offer. Only host-created
            # calls (e.g. strict draft registration) have no model batch.
            prepared.model_offer = response_tools
            accumulate_tool_call_delta(calls, chunk.tool_calls)
            if narrative_preview is not None:
                await narrative_preview.update_narrative(turn_text, blocks, sink, totals, force=True)
            if prompt_preview is not None and (not turn_text.strip() or stream_narrative):
                await prompt_preview.update(calls, blocks, sink,
                    narrative_totals=totals if narrative_preview is not None else None)
            if runtime is not None and not task_review:
                for index, call in calls.items():
                    if (index in previewed_indices or call.get("name") not in prepared.model_visible_tools
                            or call["name"] in getattr(prepared, "deferred_previews", ())
                            or not public_tool_step(call["name"])
                            or (awaiting_content_owner and call["name"] in content_tools.INPUT_TOOLS)):
                        continue
                    preview_id = _actor_tool_preview_id(
                        runtime.turn_id, model_round, index,
                    )
                    preview_ids[index] = preview_id
                    previewed_indices.add(index)
                    preview_block = {
                        "type": "tool_step",
                        "tool_name": call["name"],
                        "tool_call_id": preview_id,
                        "status": "running",
                        "execution_status": "not_started",
                    }
                    from services.task_execution.model_directed import enabled as direct_enabled
                    if direct_enabled(runtime):preview_block['presentation']='model_directed'
                    if not any(
                        block.get("tool_call_id") == preview_id
                        for block in blocks
                    ):
                        if method_pending:
                            pending_previews.append((preview_block, len(turn_text)))
                        else:
                            public = not (reply_authoring or defer_narrative or probing_legacy)
                            await publish_preview(preview_block, len(turn_text) if public else 0)
        _accumulate_usage(totals, chunk, meter)
    if narrative_preview is not None:
        await narrative_preview.update_narrative(turn_text, blocks, sink, totals, force=True)
    if prompt_preview is not None and (not turn_text.strip() or stream_narrative):
        await prompt_preview.update(calls, blocks, sink, force=True,
            narrative_totals=totals if narrative_preview is not None else None)
    from services.adapters.dashscope.responses import CACHE_MODELS
    prepared.last_reasoning_content = turn_thinking if getattr(model_gateway, "model_id", "") in CACHE_MODELS else ""
    content_output = (not task_review and getattr(prepared, 'legacy_content_replay', False)
                      and getattr(prepared, 'content_output_available', False) and content_objects.is_content_output(turn_text))
    # Citations accompany an answer, never turn a withheld draft into one.
    if builtin_sources and (public_output is None or turn_text.strip()):
        from services.handlers.chat.builtin_tools import source_text
        references = source_text(builtin_sources)
        if content_output:
            prepared.content_output_references = references
        else:
            turn_text += references
            if not defer_narrative and not method_pending and not probing_legacy:
                totals.text += references
                await sink.on_text(references)
    ordered_indices = sorted(calls)
    ordered_calls = [calls[index] for index in ordered_indices]
    if method_pending:
        turn_thinking = ""
        if any(c["name"] in {"plan_ecommerce_images", content_objects.SAVE, "generate_image"}
               for c in ordered_calls):
            turn_text = ""
        for block, offset in pending_previews:
            await publish_preview(block, min(offset, len(turn_text)))
        if turn_text[sealed:]:
            totals.text += turn_text[sealed:]
            await sink.on_text(turn_text[sealed:])
    if probing_legacy and not method_pending and not content_output and not defer_narrative and turn_text:
        if turn_text.lstrip().startswith('<content-'):
            turn_text = turn_text[:len(turn_text)-len(turn_text.lstrip())]
        if turn_text:
            totals.text += turn_text
            await sink.on_text(turn_text)
    previewed_call_ids: set[str] = set()
    if runtime:
        # Provider references in arguments survive the switch to stable actor IDs.
        # Discovery has its own receipt barrier and field-path syntax.
        prepared.result_provider_ids = {
            c['id'] for c in ordered_calls if c.get('id') and c.get('name') != content_tools.DISCOVER}
        prepared.discovery_provider_ids = {
            c['id'] for c in ordered_calls if c.get('name') == content_tools.DISCOVER and c.get('id')}
        for index, call in zip(ordered_indices, ordered_calls):
            if index in preview_ids:
                call["id"] = preview_ids[index]
                previewed_call_ids.add(call["id"])
            else:
                call["id"] = _stable_actor_tool_call_id(
                    runtime.turn_id,
                    model_round,
                    index,
                    call.get("name", ""),
                    call.get("arguments", ""),
                )
    else:
        ordered_calls.sort(key=lambda call: call.get("id", ""))
    from services.agent.observability.model_request import record_response
    if proposal_arguments is not None:
        # Only complete, stable calls belong to this sampling boundary.
        proposal_arguments.reset(ordered_calls)
    record_response(runtime, model_round, totals.last_finish_reason, ordered_calls,
                    proposal_arguments=proposal_arguments)
    from services.task_execution.image_visual_input import commit as commit_visual_input
    if visual_input is not None and totals.last_finish_reason is not None:
        commit_visual_input(runtime, visual_input)
    chat_phase('model.end', task_id=request.task_id if request else None, model_round=model_round)
    strict_document = None
    if strict_reply is not None:
        outcome = strict_reply.finalize(totals.last_finish_reason, has_calls=strict_calls)
        strict_document = outcome.document
        if outcome.failure:
            runtime.checkpoint_base['_content_preview_v1'].update(
                failure=outcome.failure, failure_notice=outcome.notice)
        elif outcome.clarification:
            from services.task_execution.request_resolution import RESPOND
            arguments = json.dumps({'purpose': 'clarification', 'text': outcome.clarification}, ensure_ascii=False)
            ordered_calls = [{'id': _stable_actor_tool_call_id(runtime.turn_id, model_round, 0, RESPOND, arguments),
                              'name': RESPOND, 'arguments': arguments}]
    if reply_authoring and not reply_retry and reply_key is not None:
        preview = runtime.checkpoint_base['_content_preview_v1']
        if strict_reply is not None:
            preview['reply_document'] = strict_document
        elif totals.last_finish_reason in {None, 'length', 'incomplete'}:
            preview['reply_markup'] = reply_markup
            preview.pop('reply_document', None)
        else:
            preview.pop('reply_markup', None)
            await publish_reply(reply_document.feed('', final=True))
            preview['reply_document'] = reply_document.completed()
        if reply_continuation and preview.get('reply_markup') == previous_markup:
            ordered_calls = []
            turn_text = ''
        else:
            turn_text = preview['visible_text']
    # A delivery turn has separate authored sources and native receipts.
    # Free-form narration is neither. Preserve it only for internal recovery.
    delivery_reply = (bool(missing_delivery) or video_pending) and not content_output and not reply_authoring
    if delivery_reply:
        content_tools.retain_delivery_narrative(runtime, request, model_round, turn_text)
        turn_text = ''
    if draft_pending and ordered_calls and not reply_authoring:
        turn_text = ''  # Publish the actual saved document/receipt after commit.
    prepared.last_thinking_duration_ms = model_timing.thinking_duration_ms
    timing = model_timing.summary(held=False,
                                  review=task_review)
    if not hasattr(prepared, 'model_turn_timings'):
        prepared.model_turn_timings = []
    timings = prepared.model_turn_timings
    if len(timings) < 48:
        timings.append({'round': model_round, **timing})
    logger.info('Chat model timing | task={} | round={} | metrics={}',
                request.task_id if request else None, model_round, timing)
    if image_reply and not content_output and not reply_authoring:
        from services.task_execution.request_resolution import context as request_context, image_status_reply
        if request_context(runtime) is not None:
            turn_text = '' if ordered_calls else image_status_reply(runtime, request)
        if not getattr(prepared, 'image_receipt_seen', False) and not any(
                c['name'] == content_objects.SAVE for c in ordered_calls):
            if request_context(runtime) is None or ordered_calls:
                turn_text = content_tools.unconfirmed_image_reply(turn_text, bool(ordered_calls))
            if (not ordered_calls
                    and getattr(prepared, 'allow_image_call_repair', False)
                    and totals.last_finish_reason != 'length'
                    and 'generate_image' in prepared.model_visible_tools):
                prepared.image_call_repair_needed = True
                turn_text = ''
    if delivery_reply and missing_delivery and not ordered_calls:
        repairs = content_tools.checkpoint_state(runtime).get('delivery_call_repairs', ()) if runtime else ()
        offered = set(prepared.model_visible_tools)
        from services.task_execution.request_window import delivery_kinds
        repairs = delivery_kinds(repairs)
        candidates = getattr(prepared, 'delivery_candidates', {})
        repairable = {kind: label for kind, label in missing_delivery.items()
                      if (offered.intersection(candidates.get(kind, ())) or content_tools.DISCOVER in offered)
                      and kind not in attempted and kind not in repairs}
        if (repairable and getattr(prepared, 'saved_delivery_available', False) and runtime is not None
                and content_tools.image_input_id(request) and not content_tools.has_newer_image_input(runtime)
                and totals.last_finish_reason != 'length'):
            prepared.delivery_call_repair = repairable
            turn_text = ''
        else:
            notice = content_tools.delivery_notice(missing_delivery, attempted)
            turn_text = turn_text + '\n\n' + notice if image_reply and turn_text else notice
    if display_pending:
        prepared.pending_display_narrative = turn_text if not ordered_calls else None
        pending_retry = (not ordered_calls and totals.last_finish_reason != 'length'
                         and existing_image_delivery.can_continue(runtime, request, prepared))
        turn_text = '' if ordered_calls or pending_retry else existing_image_delivery.MISSING
    if silent_delivery:
        if turn_text.strip() == _IMAGE_DELIVERY_COMPLETE:
            turn_text = ''
        if not turn_text.strip() and not ordered_calls:
            turn_text = turn_thinking = ''
    if delivery_reply and video_pending and not ordered_calls and not getattr(prepared, 'delivery_call_repair', None):
        turn_text = '\n\n'.join(filter(None, (turn_text, content_tools.video_acceptance_notice(video_receipts))))
    if ((image_reply or silent_delivery or missing_delivery or video_pending or display_pending)
            and not content_output and turn_text and not draft_pending and not reply_authoring
            and not image_repair_pending):
        totals.text += turn_text
        await sink.on_text(turn_text)
    return turn_text, turn_thinking, ordered_calls, previewed_call_ids


def _get_model_gateway(prepared: Any) -> Any:
    """读取 Gateway 会话；兼容旧测试注入的 adapter-shaped doubles。"""
    model_gateway = getattr(prepared, "model_gateway", None)
    if model_gateway is not None:
        return model_gateway
    return prepared.adapter


def _initial_model_round(replay_context: dict[str, Any] | None) -> int:
    """恢复 Actor 时从 checkpoint 继续使用稳定的模型回合号。"""
    if not replay_context:
        return 0
    next_model_round = replay_context.get("next_model_round")
    if (
        isinstance(next_model_round, int)
        and not isinstance(next_model_round, bool)
    ):
        return max(0, next_model_round)
    turn_index = replay_context.get("turn_index")
    if isinstance(turn_index, int) and not isinstance(turn_index, bool):
        # 兼容旧 checkpoint：旧 payload 只记录已完成的本地回合索引。
        return max(0, turn_index + 1)
    return 0


def _actor_tool_preview_id(
    turn_id: str,
    model_round: int,
    index: int,
) -> str:
    """Return one ID shared by a streamed call's preview and final step."""
    return f"actor-call:{turn_id}:round:{model_round}:index:{index}"


def _stable_actor_tool_call_id(
    turn_id: str,
    model_round: int,
    index: int,
    tool_name: str,
    arguments: str,
) -> str:
    """为 Actor 重试生成稳定调用 ID，避免供应商 ID 变化导致重复副作用。"""
    fingerprint = hashlib.sha256(
        f"{tool_name}\n{arguments}".encode("utf-8")
    ).hexdigest()[:24]
    return f"actor-call:{turn_id}:round:{model_round}:index:{index}:{fingerprint}"


def _actor_tool_completion_command_id(
    task_id: str,
    turn_id: str,
    tool_call_ids: list[str],
) -> str:
    """生成有界且稳定的工具批次去重键；原始 ID 仍保存在事件 payload。"""
    encoded_ids = json.dumps(
        tool_call_ids,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    fingerprint = hashlib.sha256(encoded_ids).hexdigest()[:32]
    return f"tool-batch:{task_id}:{turn_id}:{len(tool_call_ids)}:{fingerprint}"


async def _append_turn_blocks(
    blocks: list[dict[str, Any]],
    sink: ExecutionSink,
    *,
    thinking: str,
    text: str,
    thinking_duration_ms: int | None = None,
) -> None:
    if text and not thinking and getattr(sink, "emit_empty_thinking", False):
        block = {"type": "thinking", "text": "", "duration_ms": 0}
        blocks.append(block)
        await sink.on_block(block)
    for block in (
        {"type": "thinking", "text": thinking, "duration_ms": thinking_duration_ms} if thinking else None,
        {"type": "text", "text": text} if text else None,
    ):
        if block:
            blocks.append(block)
            await sink.on_block(block)


async def _execute_tools(**kwargs):
    from services.task_execution.model_directed import enabled as direct_enabled
    runtime=kwargs.get('runtime')
    if not direct_enabled(runtime):return await _execute_tools_impl(**kwargs)
    import copy
    sequence=runtime.replay_save_sequence
    original_state=runtime.task_execution_state
    original_skills=runtime.skill_runtime
    original_checkpoint=copy.deepcopy(runtime.checkpoint_base)
    from services.task_execution.request_window import capture_projection, restore_projection
    original_workflow = getattr(kwargs['prepared'], 'ecom_workflow', None)
    window_projection = capture_projection(runtime, kwargs['prepared'], kwargs['request'])
    original_plan=runtime.task_direct_plan
    original_plan_owner=runtime.task_direct_plan_owner
    original_plan_id=runtime.task_direct_plan_id
    messages=copy.deepcopy(kwargs['prepared'].messages)
    blocks=copy.deepcopy(kwargs['blocks'])
    try:return await _execute_tools_impl(**kwargs)
    except BaseException:
        if runtime.replay_save_sequence==sequence:
            runtime.task_execution_state=original_state
            runtime.skill_runtime=original_skills
            runtime.checkpoint_base=original_checkpoint
            if original_workflow is None and getattr(kwargs['prepared'], 'ecom_workflow', None) is not None:
                kwargs['prepared'].ecom_workflow = None
            restore_projection(runtime, kwargs['prepared'], kwargs['request'], window_projection)
            runtime.task_direct_plan=original_plan
            runtime.task_direct_plan_owner=original_plan_owner
            runtime.task_direct_plan_id=original_plan_id
            kwargs['prepared'].messages[:]=messages
            kwargs['blocks'][:]=blocks
        raise


def _flush_visual_receipt(runtime, messages):
    marker = getattr(runtime, 'checkpoint_base', {}).get('_pending_visual_receipt')
    if not marker:
        return
    from services.task_execution.pending_batch import pending_calls
    pending, index = pending_calls(messages)
    if pending or index is None:
        return
    replies = {m.get('tool_call_id') for m in messages[index+1:] if m.get('role') == 'tool'}
    if set(marker['ids']) <= replies:
        append_tool_images(messages, marker['urls'], references=marker['references'])
        runtime.checkpoint_base.pop('_pending_visual_receipt')


def _kernel_scope_error(runtime, context, call):
    # A stateful workspace executor cannot enforce a narrower file scope.
    # A successful precheck still goes through native approval and dispatch.
    registry = getattr(runtime, '_chat_turn_registry', None)
    if registry is None:
        from services.tools import build_legacy_catalog
        registry = build_legacy_catalog()
    spec = registry.get(call['name'])
    if not spec or 'kernel_state' not in spec.effects:
        return None
    from services.tools import ToolPolicy
    from services.sandbox.workspace_scope import full_workspace
    unavailable = ('REQUEST_TARGET_ACTION_REQUIRED', '当前环境未核实完整执行范围，改选目标不能扩大权限。')
    if 'workspace_artifacts' in spec.effects and (
            not context.feature_flags.get('file_workspace_enabled') or not full_workspace(context)):
        return unavailable
    try:
        args = json.loads(call.get('arguments') or '{}')
    except (ValueError, TypeError):
        return unavailable
    decision = ToolPolicy(registry).decide(call['name'], context, args)
    if decision.outcome == 'deny':
        return unavailable
    return None


async def _execute_tools_impl(
    *,
    handler: Any,
    request: ChatExecutionRequest,
    prepared: Any,
    turn: int,
    turn_text: str,
    calls: list[dict[str, Any]],
    previewed_call_ids: set[str],
    cancellation_event: asyncio.Event,
    sink: ExecutionSink,
    blocks: list[dict[str, Any]],
    runtime: ConversationTurnRuntime | None,
    next_model_round: int | None = None,
    totals: StreamTotals | None = None,
    repeated_tool_call_guard: _RepeatedToolCallGuard | None = None,
    repeated_tool_call_nudge: str | None = None,
    assistant_already_present: bool = False,
    recovery_only: bool = False,
    content_output_registration: bool = False,
    indexed_gaps: tuple[str, ...] = (),
    model_offer=None, save_rejected=False, proposal_arguments=None,
) -> str | None:
    if any(c['name'] == RETIRED_IMAGE_SAVE for c in calls):
        # Close the original batch before any sibling is dispatched. Historical data stays readable.
        if not assistant_already_present:
            prepared.messages.append(_assistant_tool_message(turn_text, calls))
        for c in calls:
            retired = c['name'] == RETIRED_IMAGE_SAVE
            code = ('CONTENT_SAVE_PATH_RETIRED' if retired else
                    'TASK_BATCH_RECOVERY_NOT_REPLAYED' if recovery_only else 'TASK_BATCH_NOT_DISPATCHED')
            prepared.messages.append({'role':'tool','tool_call_id':c['id'],'content':json.dumps({
                'ok':False, 'code':code, 'submission_state':'unknown' if recovery_only and not retired else 'not_dispatched',
                'instruction':'旧保存入口已停用，本次不派发。历史操作按原单查证，不得重放或自动转为新请求。'})})
        if runtime is not None:
            await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                prepared.messages, blocks, turn, next_model_round=next_model_round,
                repeated_tool_call_guard=repeated_tool_call_guard))
        return None
    if proposal_arguments is None:
        from services.tools.argument_validation import ProposalArguments
        proposal_arguments = ProposalArguments(calls)
    # Any rewritten proposal must retain the existing conservative stop policy.
    original_inputs = {c['id']: (c['name'], c.get('arguments')) for c in calls}
    totals = totals or StreamTotals()
    if runtime is not None:
        runtime._content_delivery_request = request
    from services.task_execution.request_window import input_guard
    from services.task_execution.request_window import input_revision
    proposal_revision = input_revision(runtime, request) if getattr(runtime, 'chat_input_facts', None) else None
    prepared_inline_ids = set()
    restored_unstarted = set()
    sampled_input = input_guard(runtime, input_only=True) if (
        getattr(runtime, 'chat_input_facts', None) and not recovery_only) else None
    from services.task_execution.model_bridge import TASK_CONTROL_TOOLS, execute_control_batch
    from services.task_execution.model_directed import enabled as direct_enabled
    from services.task_execution.requirement_review import coverage_blocked
    from services.task_execution.plan_facts import pending_review
    from services.task_execution.requirement_changes import refresh as refresh_user_changes,blocked as revision_blocked,phase_repair
    if runtime is not None:await refresh_user_changes(runtime)
    hosted = {name.casefold() for name in model_offer.hosted} if model_offer else set()
    from services.task_execution.request_window import chat_action_limit
    limit = chat_action_limit(runtime, request, prepared)
    from services.tools.catalog import build_capability_catalog
    from services.tools.mcp_spec import managed_binding
    from .catalog_recovery import Capture
    from . import turn_catalog
    if recovery_only:
        prepared.sampled_catalog = await turn_catalog.restore(handler, prepared, runtime, calls)
    sampled = getattr(prepared, "sampled_catalog", None)
    turn_catalog.remember(runtime, calls, sampled, model_offer if not recovery_only else None)
    if runtime is not None and sampled is not None:
        runtime._chat_turn_registry = sampled
    receipts = Capture(prepared, runtime, request, calls, model_offer)
    catalog = None
    checked_reads = {}
    checked_context = None
    denied_dependents = set()
    if limit and calls:
        from dataclasses import replace
        from .tool_loop import publish_request_denials, request_rejections
        catalog = build_capability_catalog(registry=sampled)
        checked_context = replace(prepared.execution_context, action_limit=limit)
        denied = request_rejections(calls, checked_context, registry=catalog, reads=checked_reads, proposal=proposal_arguments)
        if denied:
            for denied_call, denied_result, _, _ in denied.values():
                receipts.result(denied_call, denied_result)
            if not assistant_already_present:
                prepared.messages.append(_assistant_tool_message(turn_text, calls))
            denial_scope = await publish_request_denials(denied, prepared=prepared, handler=handler, runtime=runtime,
                                          request=request, blocks=blocks, sink=sink, registry=catalog, offer=model_offer, proposal=proposal_arguments)
            denied_dependents = content_tools.dependent_ids(calls, denied, proposal_arguments=proposal_arguments) - denied.keys()
            calls = [c for c in calls if c['id'] not in denied]
            assistant_already_present = True
            if not calls:
                if repeated_tool_call_guard and not recovery_only:
                    feedback = repeated_tool_call_guard.observe_result(
                        runtime, denial_scope or checked_context, model_offer,
                        tool_progress.denial_result(denied), limit=limit)
                    if feedback == 'nudge':
                        prepared.messages.append(tool_progress.notice())
                if runtime is not None:
                    await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                        prepared.messages, blocks, turn, next_model_round=next_model_round,
                        repeated_tool_call_guard=repeated_tool_call_guard))
                return None
    from services.task_execution.image_reference_catalog import for_runtime
    image_references = for_runtime(runtime)
    from services.task_execution.reference_boundary import ModelReferenceBoundary, NativeToolCall, NativeContext
    reference_boundary = ModelReferenceBoundary(image_references)
    model_call_arguments = receipts.arguments
    control_errors = {}
    repair_wire_arguments = {}
    invalid_syntax = {}

    def history_message(batch):
        from services.task_execution.image_reference_catalog import RejectedSyntax
        message = _assistant_tool_message(turn_text, batch, original_arguments=repair_wire_arguments)
        for source, entry in zip(batch, message['tool_calls']):
            rejected = invalid_syntax.get(id(source))
            if (rejected and rejected[0] is source and rejected[1] == source
                    and entry['function']['arguments'] == source.get('arguments')):
                entry['function'] = RejectedSyntax(entry['function'])
        return message

    from services.task_execution import save_parameter_repair
    repair_chat_images = direct_enabled(runtime)
    legacy_image_guard = (model_offer is not None and not repair_chat_images
                          and getattr(prepared, 'image_arguments', None) is not None)
    native_tools = getattr(prepared, 'content_visible_tools', {})
    public_tools = model_offer.functions if model_offer else getattr(prepared, 'model_visible_tools', {})
    offered_tools = public_tools if model_offer else native_tools
    contract_errors = {
        call['id']: tool_argument_repairs.unavailable_feedback(model_offer.unavailable)
        for call in calls if model_offer and call['name'] not in offered_tools
    }
    for key in denied_dependents:
        contract_errors.setdefault(key, content_tools.dependency_rejection())
    for call in calls:
        if call.get('_withdrawal'):
            cancelled = call['_withdrawal'] == 'cancelled'
            contract_errors[call['id']] = dict(ok=cancelled, status=call['_withdrawal'],
                submission_state='not_dispatched',code='PROPOSAL_CANCELLED' if cancelled else 'INVALID_PROPOSAL_REFERENCE')
    eligible = [c for c in calls if c['id'] not in contract_errors] if contract_errors else calls
    syntax_owners = {*TASK_CONTROL_TOOLS, *SKILL_CONTROL_TOOLS, 'update_task_plan'}
    if getattr(prepared, 'content_controls_available', False) or direct_enabled(runtime):
        syntax_owners.discard(content_objects.SAVE)  # Structured drafts own their strict save contract.
    from services.task_execution.request_resolution import ordinary_chat
    observation_batch = (repair_chat_images and content_tools.observation_batch(eligible)
        and (ordinary_chat(runtime) or getattr(prepared, 'content_controls_available', False)))
    if observation_batch and not ordinary_chat(runtime):
        # Without an authenticated chat window, keep the original paired
        # discovery protocol. No newly discovered name is usable in this sample.
        from services.tools import build_legacy_catalog
        registry = sampled or build_legacy_catalog()
        observation_batch = not recovery_only and all(
            c['name'] == content_tools.DISCOVER or (c['name'] in public_tools
                and registry.get(c['name']) and registry.get(c['name']).static_safe_read)
            for c in eligible)
    if observation_batch:
        syntax_owners.update(c['name'] for c in eligible)
    # Host deliveries use canonical calls and never pass through model decoding.
    for native_call in calls:
        if isinstance(native_call, NativeToolCall):
            reference_boundary.native_call(native_call)
    # Preserve the entire sample for Batch.prepare, including malformed siblings.
    # Control batches retain their own parser and barrier.
    repair_barriers = {*TASK_CONTROL_TOOLS, *SKILL_CONTROL_TOOLS, *content_tools.controls(runtime),
                       content_objects.SAVE}
    from services.task_execution.direct_loop import plan_siblings
    syntax_calls = plan_siblings(eligible) if direct_enabled(runtime) else eligible
    batch_owns_arguments = runtime is not None and not recovery_only and (
        observation_batch or not any(c['name'] in repair_barriers for c in syntax_calls))
    repair_names = set()
    if batch_owns_arguments:
        repair_names.update(
            c['name'] for c in syntax_calls
            if tool_argument_repairs.owns(c['name'], offered_tools.get(c['name'], {}), repair_chat_images, sampled)
        )
        syntax_owners.update(repair_names)
    if calls:
        from services.task_execution.contracts import TaskError
        from services.tools.argument_validation import decode_tool_arguments
        from services.task_execution.reference_boundary import ArgumentSyntaxError
        decoded_calls = []
        reference_errors = {}
        save_issues = None
        syntax_errors = {}
        from services.tools.model_contracts import offered_argument_error
        # No same-sample result has been materialized into model arguments.
        sources = set()
        if not recovery_only:
            if runtime is not None:
                sources.update(getattr(prepared, 'result_provider_ids', ()))
            sources.update(c['id'] for c in calls if c['name'] != content_tools.DISCOVER)
        for call in calls:
            name = call['name']
            if call['id'] in contract_errors:
                continue
            try:
                try:
                    checked = checked_reads.get(call['id'])
                    if checked and checked[0] == call.get('arguments') and checked[1].name == call['name']:
                        from services.tools.spec import thaw
                        raw = thaw(checked[1].arguments)
                    else:
                        raw = decode_tool_arguments(call.get('arguments'), proposal=proposal_arguments, call=call)
                except (ValueError, TypeError, RecursionError) as error:
                    raise ArgumentSyntaxError(call.get('arguments'), error, call['name']) from error
                if sources and not isinstance(call, NativeToolCall) and content_tools.references_lookup(raw, sources):
                    contract_errors[call['id']] = content_tools.dependency_rejection()
                    continue
                model_call_arguments[call['id']] = raw
                # Only the actual repair batch and specialized save/target parsers own
                # their wire validation. Ordinary Web has no Actor repair batch.
                if (model_offer and name not in repair_names and not (legacy_image_guard and name == 'generate_image') and
                        not (repair_chat_images and (name == content_objects.SAVE or name in content_tools.planner_controls(runtime)))):
                    rejection = offered_argument_error(name, raw, offered_tools[name]['parameters'], public=True)
                    if rejection:
                        # Preserve the complete observation declaration at BEFORE_TOOL.
                        # Its controls close at the same fence, including invalid ones.
                        if observation_batch and name in content_tools.CONTROLS:
                            control_errors[call['id']] = json.loads(rejection)
                            decoded_calls.append(call)
                        else:
                            contract_errors[call['id']] = json.loads(rejection)
                        continue
                if name == content_objects.SAVE and save_rejected:
                    from services.task_execution.reference_prompt_format import FormatArgumentsError
                    offered = public_tools.get(name)
                    if offered:
                        issues, save_issues = save_parameter_repair.validate_arguments(raw, offered['parameters'])
                        if issues:
                            raise FormatArgumentsError(issues, code=content_objects.INVALID_OBJECT)
                    # A new contract cannot retroactively stage the rejected call.
                    raise TaskError('CHAT_PROPOSAL_CHANGED')
                from services.task_execution.content_delivery import current as current_proposal
                if (call['name'] == content_objects.SAVE and current_proposal(runtime, request).get('finish_reason')
                        in {'length', 'incomplete'} and not ({'repair','continuation'} & raw.keys())):
                    raise TaskError('CONTENT_RESPONSE_INCOMPLETE')
                proposal = current_proposal(runtime, request)
                from_reply = (call['name'] == content_objects.SAVE and proposal.get('reply_source')
                              and not ({'repair', 'continuation'} & raw.keys()))
                projected = raw
                if from_reply:
                    from services.task_execution.reply_content_source import materialize, offer as reply_offer
                    from services.task_execution.reference_prompt_format import FormatArgumentsError
                    offered = public_tools.get(call['name'])
                    if model_offer is None and (offered is None or 'reply_text' not in offered['parameters'].get('properties', {})):
                        native = native_tools.get(call['name'])
                        offered = reference_boundary.schema(reply_offer({'function': native},
                            image_plan=getattr(prepared, 'image_plan_authoring', False)))['function'] if native else None
                    if offered is None:
                        raise TaskError('CONTENT_REPLY_SOURCE_UNAVAILABLE')
                    issues, save_issues = save_parameter_repair.validate_arguments(raw, offered['parameters'])
                    if issues:
                        raise FormatArgumentsError(issues, code=content_objects.INVALID_OBJECT)
                    if not proposal['text'].strip():
                        raise FormatArgumentsError([{'path': '$', 'reason': '本轮已经收到登记参数，先输出完整普通正文。'}],
                                                   code='CONTENT_REPLY_SOURCE_MISSING')
                    try:
                        projected = materialize(raw, runtime.checkpoint_base.get('_content_preview_v1', {}).get('reply_document'))
                    except TaskError as error:
                        reason = '分块或方案元数据与已显示原稿不符，请核对方案数量和顺序。'
                        raise FormatArgumentsError([{'path': '$.document', 'reason': reason}], code=str(error)) from error
                    repair_wire_arguments[call['id']] = call['arguments']
                if call['name'] == content_objects.SAVE and not isinstance(call, NativeToolCall):
                    projected = save_parameter_repair.expand(runtime, request, projected)
                    if 'repair' in raw or 'continuation' in raw:
                        repair_wire_arguments[call['id']] = call['arguments']
                decoded = (reference_boundary.native_call(call) if isinstance(call, NativeToolCall)
                           else reference_boundary.arguments(projected, tool=call['name']))
                if call['id'] in repair_wire_arguments and not from_reply:
                    save_parameter_repair.note_expansion(runtime, request, call['id'], decoded)
                # Authenticated handoffs already contain canonical native args.
                # All original read, scope, target and version gates still run below.
                if (call['name'] == content_objects.SAVE and not recovery_only
                        and not content_output_registration and not from_reply
                        and not getattr(prepared, 'legacy_content_replay', False)
                        and not isinstance(call, NativeToolCall)):
                    offered = public_tools.get(call['name'])
                    if model_offer is None and offered is None:
                        native_offered = native_tools.get(call['name'])
                        offered = reference_boundary.schema({'function': native_offered})['function'] if native_offered else None
                    if offered is not None:
                        from services.task_execution.reference_prompt_format import FormatArgumentsError
                        issues, save_issues = save_parameter_repair.validate_arguments(raw, offered['parameters'])
                        if issues:
                            raise FormatArgumentsError(issues, code=content_objects.INVALID_OBJECT)
                decoded_calls.append(NativeToolCall(name=call['name'], arguments=decoded, call_id=call['id'])
                    if image_references is not None or (call['name'] == content_objects.SAVE
                        and call['name'] not in syntax_owners) else call)
            except ArgumentSyntaxError as error:
                invalid_syntax[id(call)] = (call, call.copy())
                if (call['name'] in syntax_owners
                        or (call['name'] == 'generate_image' and not repair_chat_images)):
                    # Keep the original control in its batch. Its strict parser
                    # owns the domain receipt, barrier and correction allowance.
                    decoded_calls.append(call)
                else:
                    syntax_errors[call['id']] = error
            except TaskError as error:
                reference_errors[call['id']] = error
        if reference_errors or syntax_errors or contract_errors:
            failed = set(reference_errors) | set(syntax_errors) | set(contract_errors)
            from services.task_execution.request_resolution import ordinary_chat
            if reference_errors and not ordinary_chat(runtime):
                # Legacy/professional requests have no authenticated per-call window.
                # A source may be shared across the entire operation.
                for call in decoded_calls:
                    contract_errors[call['id']] = content_tools.dependency_rejection()
                decoded_calls = []
            if direct_enabled(runtime):
                for key in content_tools.dependent_ids(calls, failed, proposal_arguments=proposal_arguments) - failed:
                    contract_errors[key] = content_tools.dependency_rejection()
                decoded_calls = [c for c in decoded_calls if c['id'] not in contract_errors]
            rejected_calls = [c for c in calls if c['id'] in failed or c['id'] in contract_errors]
            syntax_batch = None
            if syntax_errors and runtime is not None and not recovery_only:
                malformed = [c for c in rejected_calls if c['id'] in syntax_errors]
                syntax_batch = tool_argument_repairs.Batch.prepare(runtime, request, malformed,
                    offered_tools, repair_chat_images=repair_chat_images, proposal=proposal_arguments)
            if contract_errors and runtime is not None and not recovery_only:
                selection_errors = tool_argument_repairs.selection_rejections(rejected_calls, contract_errors)
                if selection_errors:
                    selection_calls = [c for c in rejected_calls if c['id'] in selection_errors]
                    syntax_batch = tool_argument_repairs.Batch.with_sources(
                        runtime, request, selection_calls, selection_errors, syntax_batch)
            if syntax_batch and len(rejected_calls) < len(calls):
                syntax_batch.state.stopped = False
            if any(
                    call['name'] == content_objects.SAVE and call['id'] not in contract_errors
                    for call in rejected_calls):
                from services.task_execution.content_delivery import finish_response
                offered = (public_tools.get(content_objects.SAVE)
                           or native_tools.get(content_objects.SAVE) or {})
                save_parameter_repair.arm(runtime, request, blocks, offered.get('parameters'),
                                          issues=save_issues, proposal_arguments=proposal_arguments)
                code = ('CONTENT_REPLY_SOURCE_MISSING' if any(str(e) == 'CONTENT_REPLY_SOURCE_MISSING' for e in reference_errors.values())
                        else content_objects.INVALID_OBJECT)
                if not save_rejected:
                    finish_response(runtime, None, {'ok': False, 'code': code}, request=request)
            if not assistant_already_present:
                prepared.messages.append(history_message(calls))
            for call in rejected_calls:
                offered = public_tools.get(call['name'])
                if model_offer is None and offered is None:
                    offered = native_tools.get(call['name'])
                result = contract_errors.get(call['id'])
                if result is None:
                    result = reference_boundary.repair(reference_errors.get(call['id']) or syntax_errors[call['id']], offered,
                                                       projected=model_offer is not None)
                if syntax_batch and call['id'] in syntax_batch.rejections:
                    prior = json.loads(syntax_batch.rejections[call['id']])
                    result.update({key: prior[key] for key in ('code', 'recovery', 'message') if key in prior})
                if call['name'] == content_objects.SAVE and call['id'] not in contract_errors:
                    result = save_parameter_repair.feedback(runtime, request, result)
                rejected_activation = call['name'] == ACTIVATE_SKILL and call['id'] in contract_errors
                if rejected_activation:
                    skills = getattr(runtime, 'skill_runtime', None)
                    status = (await skills.rejected_activation_status(call.get('arguments'), proposal=proposal_arguments, call=call)
                              if skills and model_offer.functions and not model_offer.target else None)
                    if status:
                        result = {**status, 'submission_state': 'not_dispatched'}
                    elif offered:
                        block = skill_step(result, skills, step_id=call['id'])
                        blocks.append(block)
                        await sink.on_block(block)
                receipts.reject(call, result)
                output = json.dumps(result, ensure_ascii=False)
                if syntax_batch and call['id'] in syntax_batch.rejections:
                    syntax_batch.rejections[call['id']] = output
                prepared.messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': output})
                internal = bool(repair_chat_images and syntax_batch and call['id'] in syntax_batch.rejections
                    and tool_argument_repairs.internal_image_rejection(call['name'], output))
                block = next((b for b in blocks if b.get('tool_call_id') == call['id']), None)
                if block is not None:
                    mark_undispatched(block, result)
                    block['output'] = tool_argument_repairs.display_rejection(output) if internal else output
                    if not internal:
                        await sink.on_block_update(block)
                elif call['name'] == content_objects.SAVE or rejected_activation or (model_offer and call['name'] not in offered_tools):
                    record_hidden_receipt(prepared, call, 'cancelled' if call.get('_withdrawal') == 'cancelled'
                                          else 'not_dispatched')
                else:
                    block = {'type': 'tool_step', 'tool_call_id': call['id'], 'tool_name': call['name'],
                             'input': call['arguments'], 'output': output}
                    mark_undispatched(block, result)
                    blocks.append(block)
                    if not internal:
                        await sink.on_block(block)
            if syntax_batch:
                syntax_batch.record(runtime, prepared.messages, blocks, internal_images=repair_chat_images)
                if syntax_batch.state.stopped:
                    handler._tool_result_stop_reason = tool_argument_repairs.stop_message(runtime)
            if runtime is not None and not decoded_calls:
                await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                    prepared.messages, blocks, turn, next_model_round=next_model_round))
            if not decoded_calls:
                return None
            assistant_already_present = True
        calls = decoded_calls
        proposal_arguments.bind_calls(calls)
    from services.task_execution import delivery_finish
    if runtime is not None and any(delivery_finish.is_call(call) for call in calls):
        finish_assistant = history_message(calls)
        if getattr(prepared, 'last_provider_output', None):
            finish_assistant['_dashscope_output'] = prepared.last_provider_output
        if getattr(prepared, 'last_reasoning_content', ''):
            finish_assistant['reasoning_content'] = prepared.last_reasoning_content
        await delivery_finish.execute(runtime=runtime, request=request, prepared=prepared,
            handler=handler, calls=calls, blocks=blocks, sink=sink, turn=turn,
            next_model_round=next_model_round, build_checkpoint=_build_replay_context,
            assistant_message=finish_assistant, recovery_only=recovery_only,
            assistant_already_present=assistant_already_present,
            repeated_tool_call_guard=repeated_tool_call_guard)
        return None
    direct_errors={}
    input_rejections = {}
    waiting_slots = {}
    from . import repair_receipts
    from services.public_tool_steps import public_step
    repair_batch = None
    lookup_context = None
    reads = []
    if observation_batch:
        reads = content_tools.independent_calls(calls, model_call_arguments,
                                                getattr(prepared, 'discovery_provider_ids', ()))
        if reads and not recovery_only:
            registry = await turn_catalog.refresh(handler, prepared, prepared.execution_context)
            lookup_context = await current_tool_context(handler, prepared, registry)
            from services.tools.policy import ToolPolicy
            policy = ToolPolicy(registry)
            reads = [c for c in reads if c['name'] in public_tools and (
                not registry.get(c['name']) or registry.check_access(c['name'], lookup_context, policy=policy).allowed)]
            offered_tools = public_tools
    # Use decoded calls here. The original assistant retains the full ordered batch.
    repair_calls = reads or (plan_siblings(calls) if direct_enabled(runtime) else calls)
    use_repair_contract = runtime is not None and not any(
        call['name'] in repair_barriers for call in repair_calls
    )
    if use_repair_contract and not recovery_only:
        repair_batch = tool_argument_repairs.Batch.prepare(
            runtime, request, repair_calls, offered_tools, repair_chat_images=repair_chat_images, registry=sampled,
            proposal=proposal_arguments, model_arguments=model_call_arguments if model_offer is not None else None)
    repair_rejections = repair_batch.rejections if repair_batch else {}
    prior_targets = repair_batch.targets if repair_batch else {}
    direct_reused=[]
    bound_sources = {}
    if direct_enabled(runtime):
        from services.task_execution.direct_loop import (
            can_resume_content_calls, content_followup_state, resume_from_model, retire_saved_image_method,
            stage_plan_calls, stage_native_calls,
        )
        assistant=history_message(calls)
        scoped_content = content_tools.enabled(runtime, prepared.execution_context)
        from services.task_execution import request_resolution
        from services.task_execution import item_confirmation
        media = item_confirmation.directive(request, runtime)
        confirmation_items = tuple(media.wait_for)
        if content_tools.semantic_runtime(runtime) or content_tools.semantic_context(request, runtime) is not None:
            runtime.checkpoint_base.setdefault('_media_decisions_v1', {'version': 1, 'items': []})
        server_image_plan = scoped_content and content_tools.uses_server_image_plan(prepared)
        current_images = content_objects.current_source_images(request) if scoped_content else ()
        if getattr(prepared,'last_provider_output',None):assistant['_dashscope_output']=prepared.last_provider_output
        if getattr(prepared,'last_reasoning_content',''):assistant['reasoning_content']=prepared.last_reasoning_content
        from services.task_execution import inline_image_action
        ordinary = request_resolution.ordinary_chat(runtime)
        if ordinary and not recovery_only:
            from services.task_execution.pending_batch import record_proposals
            record_proposals(runtime, request, calls, public_tools, proposal_arguments=proposal_arguments)
        inline_ids = {c['id'] for c in calls if c['id'] not in repair_rejections
                      and inline_image_action.is_inline_call(c)}
        inline_barrier = bool(inline_ids and len(calls) != 1 and not ordinary)
        if inline_barrier and recovery_only:
            raise ConversationStopRequested('inline_image_batch_checkpoint_invalid')
        if inline_barrier or any(c['name'] in content_tools.controls(runtime) for c in calls):
            if not assistant_already_present:
                prepared.messages.append(assistant)
            if ordinary and observation_batch and not recovery_only:
                await runtime.safe_point(SafePoint.BEFORE_TOOL,replay_payload=_build_replay_context(
                    prepared.messages,blocks,turn,next_model_round=next_model_round,
                    repeated_tool_call_guard=repeated_tool_call_guard))
                # This entire observation batch is still before its first operation.
                # Close the old declarations before any read or disclosure.
                from services.task_execution.user_changes import has_unprocessed_input
                if has_unprocessed_input(runtime):
                    from services.task_execution.pending_batch import withdraw_recorded
                    withdraw_recorded(runtime, calls, proposal_revision)
                    result = json.dumps(dict(ok=False, code='TASK_USER_INPUT_CHANGED',
                                             status='superseded', submission_state='not_dispatched'))
                    for call in calls:
                        prepared.messages.append(dict(role='tool', tool_call_id=call['id'], content=result))
                    for block in blocks:
                        if block.get('tool_call_id') in {call['id'] for call in calls}:
                            block.update(status='cancelled', output=result)
                    await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                        prepared.messages, blocks, turn, next_model_round=next_model_round,
                        repeated_tool_call_guard=repeated_tool_call_guard))
                    return None
            state = content_tools.checkpoint_state(runtime)
            from . import discovery
            versions = dict(state.get('candidate_versions') or {})
            observed = dict(state.get('observed_history', {}))
            from services.tools.model_contracts import offered_argument_error

            context = prepared.execution_context
            discovery_offers = public_tools if model_offer else getattr(prepared, 'model_visible_tools', native_tools)
            read_ids = {c['id'] for c in reads}
            read_parameters = native_tools.get(content_tools.READ, {}).get('parameters', content_tools.READ_PARAMETERS)
            viewed_images = []
            viewed_references = []
            delivered_images = []
            lookup_results = []
            record_query = False
            response_wait_state = None
            response_notice = None
            from . import existing_image_delivery
            for call in calls:
                if call['id'] in read_ids:
                    continue
                result = {'ok': False, 'code': 'CHAT_CONTENT_CONTROL_BARRIER'}
                if inline_barrier:
                    result.update(code='CHAT_INLINE_IMAGE_BATCH_REQUIRED',
                                  message='单张即时生成必须单独提交 draft。多张图使用已保存的分条方案。')
                elif call['id'] in control_errors:
                    result = {**control_errors[call['id']], 'ok': False}
                elif call['name'] in content_tools.controls(runtime):
                    selection_parameters = None
                    try:
                        if recovery_only:
                            from services.task_execution.pending_batch import matches_proposal
                            if (not ordinary or not observation_batch or not scoped_content
                                    or not matches_proposal(runtime, call['id'], call['name'], model_call_arguments.get(call['id']))):
                                raise PermissionError('CHAT_CONTENT_CONTROL_UNAVAILABLE')
                        elif not getattr(prepared, 'content_controls_available', False):
                            raise PermissionError('CHAT_CONTENT_CONTROL_UNAVAILABLE')
                        # The public declaration was checked before reference decoding.
                        # Internal controls use the same native arguments in every batch.
                        try:
                            args = decode_tool_arguments(call.get('arguments'), proposal=proposal_arguments, call=call)
                        except RecursionError as error:
                            raise ValueError('CHAT_CONTENT_ARGUMENTS_INVALID') from error
                        if call['name'] == content_tools.LIST_IMAGES:
                            from services.task_execution.image_history import page, SCHEMA as history_schema
                            rejection = offered_argument_error(call['name'], args, history_schema['function']['parameters'])
                            if rejection:
                                result = {'ok': False, **json.loads(rejection)}
                            else:
                                result = await asyncio.to_thread(page, handler, request, context, runtime, args)
                        elif call['name'] == 'respond_without_execution':
                            from services.task_execution.request_resolution import context as request_context, RESPONSE_SCHEMA
                            from services.task_execution.content_delivery import input_revision
                            if (len(calls) != 1 or request_context(runtime) is None
                                    or offered_argument_error(call['name'], args, RESPONSE_SCHEMA['function']['parameters'])):
                                raise ValueError('CHAT_RESPONSE_CONTROL_INVALID')
                            from services.task_execution.text_delivery import check as check_text_delivery
                            rejection = check_text_delivery(runtime, request, args)
                            if rejection:
                                result = rejection
                                if rejection['stopped']:
                                    handler._tool_result_stop_reason = rejection['message']
                                    handler._request_response_stop = True
                            else:
                                from services.task_execution.completion import image_effects
                                effects = image_effects(runtime, request)
                                effect = effects['status'] == 'native_effect'
                                rendered = content_tools.response_text(runtime, request, blocks, args, effects)
                                runtime.checkpoint_base['_request_response_v1'] = {
                                    'input_revision': input_revision(runtime, request),
                                    'purpose': args['purpose'], 'text': args['text'], 'status': 'native_effect' if effect else 'not_submitted',
                                    'rendered_text': rendered}
                                handler._tool_result_stop_reason = rendered
                                handler._request_response_stop = True
                                result = {'ok': True, 'accepted': False, **effects}
                                if args['purpose'] == 'clarification':
                                    from services.task_execution.completion import clarification_candidate, question_events
                                    response_wait_state = clarification_candidate(runtime.task_execution_state)
                                    status = response_wait_state.status if response_wait_state is not None else 'waiting_input'
                                    runtime.checkpoint_base['_request_response_v1'].update(
                                        projected=True, waiting_for_input=True, task_status=status,
                                        root_task_id=str(response_wait_state.root_task_id) if response_wait_state is not None else None,
                                        question_event_ids=question_events(runtime))
                                    response_notice = {'type': 'text', 'text': rendered,
                                        'request_response_final': True, 'task_status': status}
                                    blocks.append(response_notice)
                                    result['task_status'] = status
                        elif call['name'] == request_resolution.SELECT:
                            offered = public_tools.get(call['name'])
                            if model_offer is None and offered is None:
                                offered = reference_boundary.schema(request_resolution.selection_schema(runtime))['function']
                            selection_parameters = offered['parameters']
                            original = model_call_arguments[call['id']]
                            if len(calls) != 1 or request_resolution.context(runtime) is None:
                                raise ValueError('CHAT_TARGET_CONTROL_INVALID')
                            rejection = offered_argument_error(call['name'], original,
                                request_resolution.selection_contract(selection_parameters, original))
                            if rejection:
                                result = {**json.loads(rejection), 'ok': False, 'accepted': False}
                                if image_references is not None:
                                    result = image_references.selection_repair(result,
                                        original, selection_parameters, projected=True)
                                else:
                                    result['parameters'] = selection_parameters
                            else:
                                result = await request_resolution.select(runtime, request, prepared, args)
                        elif call['name'] == content_tools.DISCOVER and (error := content_tools.lookup_error(args)):
                            result = error
                        elif call['name'] == content_tools.DISCOVER:
                            registry = await turn_catalog.refresh(handler, prepared, prepared.execution_context)
                            if lookup_context is None:
                                lookup_context = await current_tool_context(handler, prepared, registry)
                            if lookup_context.authorization_snapshot.get('access_denied_reason'):
                                raise PermissionError('CHAT_CONTENT_CONTROL_UNAVAILABLE')
                            from services.task_execution.direct_loop import active_image_profiles, saved_image_plans
                            blocked = {'image_agent'} if (active_image_profiles(runtime)
                                or saved_image_plans(runtime.task_execution_state)) else set()
                            from services.task_execution.saved_image_revision import pending_execution
                            pending_revisions = pending_execution(runtime, request)
                            restricted = bool(model_offer and model_offer.target)
                            live_offers = {name: offer for name, offer in discovery_offers.items()
                                           if registry.get(name) or sampled is None
                                           or not managed_binding(sampled.get(name))}
                            if 'generate_image' in live_offers:
                                projected = turn_catalog.image_offer(
                                    {'function': live_offers.pop('generate_image')}, registry,
                                    getattr(prepared, 'image_offer_variant', None))
                                if projected:
                                    live_offers['generate_image'] = projected['function']
                            if 'mode' in args:
                                scope = (request.user_id, lookup_context.org_id, request.conversation_id,
                                         lookup_context.actor_user_id, lookup_context.workspace_owner_id,
                                         lookup_context.context_scope)
                                reader = content_tools.CATALOG_READERS[args['mode']]
                                result = reader(lookup_context, args, scope=scope, registry=registry,
                                                offers=live_offers, hosted=hosted, blocked=blocked,
                                                restricted=restricted, pending_revision=bool(pending_revisions),
                                                **({'capture': receipts, 'query_id': call['id']}
                                                   if args['mode'] == 'recovery' else {}))
                            else:
                                result, candidates = discovery.search(
                                    args['query'], runtime=runtime, request=request, context=lookup_context,
                                    registry=registry, offers=live_offers, hosted=hosted, blocked=blocked,
                                    restricted=restricted, pending_revisions=pending_revisions)
                                record_query = True
                                for name in candidates:
                                    versions[name] = discovery.definition_version(registry.require(name))
                        elif (call['name'] == content_tools.READ and set(args) == {'show_image'}
                              and (selection_error := existing_image_delivery.selection_rejection(runtime, request, args['show_image']))):
                            result = selection_error
                        elif call['name'] == content_tools.READ and (rejection := offered_argument_error(
                            call['name'], args, read_parameters
                        )):
                            result = {'ok': False, **json.loads(rejection)}
                        elif call['name'] == content_tools.READ and set(args) == {'content_source'}:
                            result = {'ok': True, **await content_tools.read_saved_item(
                                runtime, handler.db, context, args['content_source'], request=request)}
                        elif call['name'] == content_tools.READ and set(args) == {'view_image'}:
                            if len(viewed_images) >= content_tools.visual_budget_remaining(prepared.messages):
                                raise ValueError('CHAT_IMAGE_VISUAL_BUDGET_EXHAUSTED')
                            image, url = await asyncio.to_thread(content_tools.read_image_view,
                                handler, request, context, args['view_image'])
                            viewed_images.append(url)
                            viewed_references.append(args['view_image'])
                            from services.task_execution.image_history import mark_viewed
                            mark_viewed(runtime, args['view_image'])
                            result = {'ok': True, **image}
                            if not request_resolution.ordinary_chat(runtime) and ((runtime.checkpoint_base.get('_request_context_v1') or {}).get('image_reference_version') == 1):
                                from services.task_execution.image_history import selection_recovery, selection_purpose
                                from services.task_execution.request_resolution import binding
                                if (binding(runtime) or {}).get('status') != 'resolved':
                                    intent, action = selection_purpose(runtime) or ('explain', 'display_existing')
                                    result['next_step'] = selection_recovery(runtime, args['view_image'], intent=intent, image_action=action)
                                else:
                                    result['next_step'] = {'action': 'continue_current_action',
                                        'instruction': '图片已读取，保留已绑定目标和用户动作；看图不等于展示或生成。'}
                        elif call['name'] == content_tools.READ and set(args) == {'show_image'}:
                            from services.task_execution.request_resolution import check_display, recover_display_selection
                            if len(calls) == 1:
                                await recover_display_selection(runtime, request, prepared, args['show_image'])
                            check_display(runtime, request, args['show_image'])
                            image = await asyncio.to_thread(content_tools.show_image,
                                handler, request, context, args['show_image'])
                            if not any(block.get('source_message_id') == image['source_message_id']
                                       and block.get('source_content_index') == image['source_content_index']
                                       for block in blocks):
                                blocks.append(image)
                                delivered_images.append(image)
                            result = {'ok': True, 'status': 'delivered_existing', 'accepted': False,
                                      'delivery_complete': True,
                                      'message': '已有图片已经交付给用户，没有创建新的图片任务。不要重复展示；没有其他要求时结束本轮。'}
                            from services.task_execution.content_delivery import input_revision
                            previous = runtime.checkpoint_base.get('_displayed_image_delivery_v1') or {}
                            same_input = (previous.get('input_revision') == input_revision(runtime, request)
                                          and previous.get('owner_task_id') == str(runtime.task_id))
                            images = list(previous.get('images', ())) if same_input else []
                            reference = {'message_id': image['source_message_id'], 'content_index': image['source_content_index']}
                            if reference not in images:
                                images.append(reference)
                            runtime.checkpoint_base['_displayed_image_delivery_v1'] = {
                                'images': images,
                                'input_revision': input_revision(runtime, request),
                                'owner_task_id': str(runtime.task_id),
                                'source_message_id': image['source_message_id'],
                                'source_content_index': image['source_content_index']}
                        elif call['name'] == content_tools.READ and set(args) == {'image_task_status'}:
                            result = {'ok': True, **await asyncio.to_thread(content_tools.read_image_task_status,
                                runtime, handler.db, context, args['image_task_status'])}
                        elif call['name'] == content_tools.READ and set(args) == {'image_task_id'}:
                            result = {'ok': True, **await asyncio.to_thread(content_tools.read_image_recipe,
                                handler, request, context, args['image_task_id'])}
                        elif call['name'] == content_tools.READ and args.get('list_tool_steps') is True:
                            result = {'ok': True, **await asyncio.to_thread(content_tools.source_text,
                                handler.db, request.task_id, context, args)}
                        elif (call['name'] == content_tools.READ and args.get('list_images') is True
                              and set(args) <= {'message_id', 'list_images'}):
                            result = {'ok': True, **await asyncio.to_thread(content_tools.source_text,
                                handler.db, request.task_id, context, args)}
                        elif call['name'] == content_tools.READ and set(args) <= {'message_id', 'text_exact', 'text_exacts'}:
                            result = {'ok': True, **await asyncio.to_thread(content_tools.source_text,
                                handler.db, request.task_id, context, args)}
                            for part in result.get('messages', ()):
                                if not part.get('requires_explicit_read'):
                                    key = f"{part['message_id']}:{part['content_index']}"
                                    version = {k: part[k] for k in ('sha256', 'context_revision')}
                                    if key in observed and observed[key] != version and repeated_tool_call_guard:
                                        repeated_tool_call_guard.history_changed()
                                    observed[key] = version
                        else:
                            raise ValueError('CHAT_CONTENT_ARGUMENTS_INVALID')
                    except (ValueError, TypeError, PermissionError, KeyError) as error:
                        code = str(error)
                        result = {'ok': False, 'code': code if code.startswith(('CHAT_', 'REQUEST_TARGET_')) else 'CHAT_CONTENT_UNAVAILABLE'}
                        if selection_parameters is not None:
                            result.update(parameters=selection_parameters)
                            if code == 'REQUEST_TARGET_FOCUS_MISMATCH':
                                result.update(active_request_message_id=request_resolution.active_request(
                                    request_resolution.context(runtime)), issues=[{
                                    'path': '$.request_context.target.basis',
                                    'reason': 'active_request 与当前历史焦点不匹配'}])
                            if code == 'REQUEST_TARGET_FOCUS_CONFLICT':
                                result.update(issues=[{'path': '$.request_context.focus',
                                    'reason': '执行或重做已保存稿件时必须为selected_target'}],
                                    message='本次未执行。保留所选稿件身份及用户要求，将request_context.focus改为selected_target后单独重试目标纠正。')
                        if result['code'] == 'REQUEST_TARGET_ACTION_MISMATCH':
                            from services.task_execution.action_target_contract import GUIDANCE
                            result['message'] = '本次未修改动作、目标或保存稿，尚未执行。' + GUIDANCE
                        elif result['code'] == 'CHAT_IMAGE_VISUAL_BUDGET_EXHAUSTED':
                            result['message'] = '本轮视觉预算已用完。现有定位仍可用，但不要声称看到了未加载的图。'
                        elif result['code'] == 'CHAT_CONTENT_VERSION_UNAVAILABLE':
                            result['message'] = '请核对实际稿件和版本。旧版内容可读取对应原消息，不自动替换成新版。'
                        elif call['name'] in {content_tools.READ, content_tools.LIST_IMAGES}:
                            from services.task_execution.control_hints import SOURCE_UNVERIFIED
                            result['message'] = SOURCE_UNVERIFIED
                if call['name'] in (content_tools.DISCOVER, content_tools.LIST_IMAGES):
                    # A control's native response is authoritative. An empty page,
                    # hosted tool or outstanding prerequisite is not a search miss.
                    if result.get('submission_state') == 'not_dispatched':
                        record_hidden_receipt(prepared, call, 'not_dispatched')
                    elif result.get('ok') is True:
                        miss = call['name'] == content_tools.DISCOVER and result.get('status') == 'no_match'
                        record_hidden_receipt(prepared, call, 'miss' if miss else 'returned')
                    elif result.get('ok') is False:
                        record_hidden_receipt(prepared, call, 'error')
                if call['name'] == content_tools.DISCOVER:
                    lookup_results.append(result)
                    if (len(lookup_results) == len(calls) and not assistant_already_present
                            and repeated_tool_call_guard and not recovery_only):
                        feedback = repeated_tool_call_guard.observe_result(
                            runtime, lookup_context, model_offer, tool_progress.discovery_result(lookup_results),
                            limit=limit)
                        if feedback == 'nudge':
                            result['progress'] = 'unchanged'
                output = json.dumps(result, ensure_ascii=False)
                prepared.messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': output})
                for block in blocks:
                    if block.get('tool_call_id') == call['id']:
                        block.update(status='completed' if result['ok'] else 'error', output=output)
                        if result.get('submission_state') == 'not_dispatched' and not result['ok']:
                            mark_undispatched(block, result)
                        elif block.get('execution_status') == 'not_started':
                            block.pop('execution_status')
            if viewed_images and reads:
                # Keep the visual payload outside the transcript until siblings close.
                runtime.checkpoint_base['_pending_visual_receipt'] = dict(
                    urls=viewed_images, references=viewed_references, ids=sorted(read_ids))
            else:
                append_tool_images(prepared.messages, viewed_images, references=viewed_references)
            # A read-only page must not create or normalize candidate state.
            if record_query or observed != state.get('observed_history', {}):
                runtime.checkpoint_base[content_tools.STATE] = {
                    **state, 'names': sorted(versions), 'candidate_versions': versions,
                    'observed_history': dict(list(observed.items())[-32:]),
                }
            if reads:
                # Keep the original declaration. Only unresolved siblings continue.
                assistant_already_present = True
                calls = reads
                for block in blocks:
                    if block.get('tool_call_id') in previewed_call_ids - read_ids:
                        await sink.on_block_update(block)
            else:
                if response_wait_state is not None:
                    from services.task_execution.model_bridge import commit_projection
                    await commit_projection(runtime=runtime, candidate=response_wait_state, prepared=prepared,
                        blocks=blocks, point=SafePoint.AFTER_TOOL, build_checkpoint=_build_replay_context,
                        turn=turn, next_model_round=next_model_round,
                        repeated_tool_call_guard=repeated_tool_call_guard)
                else:
                    await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                        prepared.messages, blocks, turn, next_model_round=next_model_round,
                        repeated_tool_call_guard=repeated_tool_call_guard))
                if response_notice is not None:
                    totals.text += response_notice['text']
                    await sink.on_block(response_notice)
                for block in blocks:
                    if block.get('tool_call_id') in previewed_call_ids:
                        await sink.on_block_update(block)
                for image in delivered_images:
                    await sink.on_block(image)
                return None
        pending = set()
        changed = False
        ceiling = None
        recovery_offer = None
        if recovery_only and ordinary:
            from services.task_execution.pending_batch import unreserved_calls
            from services.task_execution.user_changes import has_unprocessed_input
            pending = unreserved_calls(runtime, calls)
            changed = has_unprocessed_input(runtime)
            ceiling = prepared.execution_context.authorized_tool_names
            if pending:
                from .tool_loop import visible_schemas
                registry, outputs, names = _turn_registry(prepared, runtime, request, sampled)
                live = await current_tool_context(handler, prepared, registry)
                schemas = visible_schemas(registry, live, prepared.permission, handler.org_id, prepared.core_tools, names)
                if runtime.skill_runtime is not None:
                    schemas = runtime.skill_runtime.filter_protocol_tools(schemas)
                schemas, *_ = await _content_offer(schemas, prepared, runtime, request, handler, outputs, limit)
                recovery_offer = {t['function']['name']: t['function'] for t in schemas}

        async def close_rejected(batch, errors, *, legacy_code=None, retained=None):
            """Close just the failed declarations, keeping one transcript through adoption."""
            nonlocal assistant_already_present
            if not errors:
                return batch
            if not assistant_already_present:
                prepared.messages.append(assistant)
                assistant_already_present = True
            if ordinary:
                failed = content_tools.dependent_ids(batch, errors, proposal_arguments=proposal_arguments)
                if recovery_only:
                    failed.intersection_update(pending)
            elif legacy_code:
                failed = {c['id'] for c in batch}
            else:
                reads = content_tools.unaffected_reads(batch, errors, prepared.execution_context)
                failed = {c['id'] for c in batch if c not in reads}
            for call in batch:
                key = call['id']
                if key not in failed:
                    continue
                result = errors.get(key)
                if result is None:
                    result = content_tools.dependency_rejection()
                    if legacy_code:
                        result['code'] = legacy_code
                if call['name'] == content_objects.SAVE and key != retained:
                    from services.task_execution.content_delivery import finish_response
                    finish_response(runtime, None, result, request=request)
                if result.get('code') == 'CONTENT_IMAGE_REVISION_STOPPED':
                    handler._tool_result_stop_reason = result['message']
                receipts.reject(call, result)
                output = json.dumps(result, ensure_ascii=False)
                receipt = {'role': 'tool', 'tool_call_id': key, 'content': output}
                if key in input_rejections:
                    receipt['_workspace_input_rejection'] = input_rejections[key]
                prepared.messages.append(receipt)
                block = next((b for b in blocks if b.get('tool_call_id') == key), None)
                repair = key in repair_rejections
                if block is None and repair:
                    block = dict(type='tool_step', tool_call_id=key, tool_name=call['name'],
                                 input=call.get('arguments',''))
                    blocks.append(block)
                if block is None:
                    record_hidden_receipt(prepared, call, 'not_dispatched')
                else:
                    mark_undispatched(block, result)
                    block['output'] = tool_argument_repairs.display_rejection(output) if repair else output
                    marked = repair_receipts.mark_waiting(block, waiting_slots)
                    if repair and tool_argument_repairs.internal_image_rejection(call['name'], output):
                        block['internal_image_repair'] = True
                    elif key in previewed_call_ids:
                        await sink.on_block_update(public_step(block) if marked else block)
                    elif repair:
                        await sink.on_block(public_step(block) if marked else block)
            if repair_batch and repair_rejections.keys() <= failed:
                repair_batch.record(runtime, prepared.messages, blocks, internal_images=repair_chat_images)
            remaining = [c for c in batch if c['id'] not in failed]
            if not remaining:
                await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                    prepared.messages, blocks, turn, next_model_round=next_model_round,
                    repeated_tool_call_guard=repeated_tool_call_guard))
            return remaining

        if ordinary and repair_rejections and len(repair_rejections) < len(calls):
            # Capture argument failures before considering any handoff. The
            # successful siblings still run their own native checks below.
            errors = {key: json.loads(raw) for key, raw in repair_rejections.items()}
            calls = await close_rejected(calls, errors)
            if not calls:
                return None
            repair_batch, repair_rejections = None, {}
        target_errors = {}
        for call in calls:
            if recovery_only and call['id'] not in pending:
                continue  # Reconcile an existing binding using its original lifecycle.
            if recovery_only and changed:
                target_errors[call['id']] = ('TASK_USER_INPUT_CHANGED', '输入已更新，本次不续派旧提议。')
                continue
            if recovery_offer is not None and registry.get(call['name']):
                current = recovery_offer.get(call['name'])
                if not current:
                    target_errors[call['id']] = ('CHAT_TOOL_UNAVAILABLE', '当前工具目录已不包含该调用。')
                    continue
                # Content references have already been expanded to native IDs.
                # Their versioned input is checked by the content compiler below.
                from services.task_execution.direct_loop import content_reference
                raw = json.loads(call['arguments'])
                # Prepared drafts already contain expanded material IDs. Their
                # binding, recipe and original arguments are checked by restore.
                try:
                    record = inline_image_action.read_record(runtime) if inline_image_action.is_inline_call(call) else None
                    if record and record.call_id == call['id']:
                        inline_image_action.restore(runtime, record, call, raw)
                except ValueError:
                    # An invalid pending marker must not be advertised as a
                    # completed preparation on the next sibling checkpoint.
                    # Keep its evidence, binding and rejection. Reserved calls
                    # have already been routed to reconciliation above.
                    base = runtime.checkpoint_base
                    if inline_image_action.KEY in base:
                        base.setdefault('_invalid_inline_actions', {})[call['id']] = base.pop(inline_image_action.KEY)
                    target_errors[call['id']] = ('CHAT_INLINE_IMAGE_CHECKPOINT_INVALID','无法核实本图的准备记录。')
                    continue
                prepared_draft = record is not None and record.call_id == call['id']
                if not prepared_draft and content_reference(call['name'], raw) is None and offered_argument_error(
                        call['name'], raw, current['parameters']):
                    target_errors[call['id']] = ('CHAT_TOOL_ARGUMENTS_CHANGED', '原参数不符合当前工具定义。')
                    continue
            if recovery_only and (str(prepared.execution_context.actor_user_id) != str(request.user_id)
                                  or ceiling is not None and call['name'] not in ceiling):
                target_errors[call['id']] = ('CHAT_TOOL_UNAVAILABLE', '当前范围已不包含该调用。')
                continue
            error = request_resolution.check(runtime, request, call, proposal_arguments=proposal_arguments)
            if not error and getattr(runtime, 'chat_input_facts', None):
                error = _kernel_scope_error(runtime, prepared.execution_context, call)
                if error:
                    # Only the host's pre-dispatch denial code may survive restricted projection.
                    input_rejections[call['id']] = error[0]
            if not error and call['id'] in inline_ids and len(inline_ids) > 1:
                error = ('CHAT_INLINE_IMAGE_BATCH_REQUIRED', '多张独立草图请先保存为分条稿件。')
            if error:
                target_errors[call['id']] = error
        if target_errors and not content_output_registration:
            target_results = {}
            retained = None
            for call in calls:
                error = target_errors.get(call['id'])
                if not error:
                    continue
                result = {'ok': False, 'accepted': False, 'code': error[0], 'message': error[1]}
                if image_references is not None and error[0] == 'REQUEST_TARGET_CONTENT_MISMATCH':
                    target = (request_resolution.binding(runtime) or {}).get('target') or {}
                    field = 'base' if call['name'] == content_objects.SAVE else 'content_source'
                    actual = json.loads(call.get('arguments') or '{}').get(field) or {}
                    key = 'content_ref' if actual.get('artifact_id') != target.get('artifact_id') else 'item_index'
                    result.update(submission_state='not_dispatched',
                        issues=[{'path': '$.' + field + '.' + key, 'reason': '引用有效但与本次已选择的目标或条目不一致'}],
                        recovery={'action': 'repair_arguments', 'expected_target': reference_boundary.context(
                            NativeContext(target))},
                        message='本次未保存或派发。核对用户选择与expected_target；目标本身有误先纠正选择，否则复制其content_ref及条目编号，不自动换稿。')
                if call['name'] == content_objects.SAVE:
                    from services.task_execution.content_delivery import current as current_delivery
                    proposal = current_delivery(runtime, request)
                    retain_proposal = (error[0] == 'REQUEST_TARGET_UNRESOLVED' and len(calls) == 1
                            and getattr(runtime.skill_runtime, 'has_active_skills', False)
                            and proposal.get('phase') == 'proposed' and len(proposal.get('calls', [])) == 1
                            and proposal['calls'][0]['id'] == call['id'])
                    if retain_proposal:
                        proposed_call = proposal['calls'][0]
                        # Compare the same native representation as the validated call.
                        proposed_arguments = (reference_boundary.native_call(proposed_call)
                            if isinstance(proposed_call, NativeToolCall) else reference_boundary.arguments(
                                json.loads(proposed_call['arguments']), tool=content_objects.SAVE))
                        retain_proposal = proposed_arguments == json.loads(call['arguments'])
                    if retain_proposal:
                        proposal.update(control_pending=True, error_code=error[0])
                        result['message'] += ' 原正文提案已保留；先单独解析目标，后台随后重新校验保存，不重写正文。'
                        retained = call['id']
                target_results[call['id']] = result
            calls = await close_rejected(calls, target_results, retained=retained)
            if not calls:
                return None
        if scoped_content and not recovery_only and not content_output_registration:
            from services.task_execution.content_revision import check_call as check_revision_read, materialize_sections
            from services.task_execution.content_source import prepare_calls, call_state
            source_errors = await prepare_calls(runtime, request, calls, prepared.execution_context, proposal_arguments=proposal_arguments)
            read_errors, normalized_calls = {}, []
            for call in calls:
                if call['id'] in source_errors:
                    read_errors[call['id']] = reference_boundary.repair(source_errors[call['id']],
                        public_tools.get(call['name']), projected=model_offer is not None)
                    continue
                result = check_revision_read(runtime, request, call)
                if result is not None:
                    read_errors[call['id']] = result
                    continue
                try:
                    normalized_calls.append(materialize_sections(runtime, request, call, proposal_arguments=proposal_arguments))
                except (ValueError, TypeError, KeyError) as error:
                    read_errors[call['id']] = reference_boundary.repair(error,
                        native_tools.get(call['name']))
            if read_errors:
                remaining = await close_rejected(calls, read_errors)
                if not remaining:
                    return None
                keep = {call['id'] for call in remaining}
                normalized_calls = [c for c in normalized_calls if c['id'] in keep]
            calls = normalized_calls
            proposal_arguments.bind_calls(calls)
            if not assistant_already_present:
                assistant = history_message(calls)
        # Only a real shared document/confirmation or an explicit result
        # reference conflicts with a save. A separate lookup is still pending.
        saves = {c['id'] for c in calls if c['name'] == content_objects.SAVE}
        if saves and len(calls) > 1:
            conflicts = content_tools.dependent_ids(calls, saves, proposal_arguments=proposal_arguments) - saves
            if len(saves) > 1 or content_tools.dependent_ids(calls, {c['id'] for c in calls} - saves, proposal_arguments=proposal_arguments) & saves:
                conflicts.update(saves)
            if not ordinary:
                conflicts.update(c['id'] for c in calls)
            if conflicts:
                calls = await close_rejected(calls, {key: dict(ok=False, accepted=False,
                    code='CONTENT_SAVE_DEPENDENCY_CONFLICT', submission_state='not_dispatched',
                    message='本项需要先取得保存回执，或与同一次登记的版本冲突。') for key in conflicts})
                if not calls:
                    return None
        handoff_proposals = None
        if scoped_content and not recovery_only and not content_output_registration:
            from services.task_execution.content_source import call_state
            confirmation_gates = {}
            proposal_field = item_confirmation.current_proposal_field(model_offer, runtime, request)
            for call in calls:
                confirmation_state = call_state(runtime, call, proposal_arguments=proposal_arguments)
                gate = item_confirmation.check(call, confirmation_state, '', semantic=media,
                    proposal_field=proposal_field,
                    allow_new=(content_tools.semantic_intent(request,runtime) in {'generate','edit','write_then_submit_images'}
                        or (call['name'] == 'generate_video' and 'video' in content_tools.requested_deliveries(request,runtime))))
                if gate is not None:
                    confirmation_gates[call['id']] = gate
                elif media is not None and call['name'] in item_confirmation.MEDIA:
                    item_confirmation.record_decision(runtime, request, confirmation_state, media)
            if not direct_errors and not repair_rejections:
                checked_calls = item_confirmation.resolve_proposals(runtime, request, calls, confirmation_gates)
                if checked_calls is not calls and runtime.task_execution_state is None:
                    handoff_proposals = calls
                calls = checked_calls
            if confirmation_gates:
                waiting_slots = repair_receipts.waiting_slots(runtime, request, calls, confirmation_gates)
            if ordinary and confirmation_gates and len(confirmation_gates) < len(calls):
                calls = await close_rejected(calls, {key: dict(ok=False, accepted=False, code=code,
                    message=message, submission_state='not_dispatched')
                    for key, (code, message) in confirmation_gates.items()})
                if not calls:
                    return None
            else:
                direct_errors.update(confirmation_gates)
        if scoped_content and not recovery_only and not content_output_registration and not direct_errors and not repair_rejections:
            from services.task_execution import saved_image_revision
            from services.task_execution.content_source import call_state
            revision_errors = {}
            for call in calls:
                revision_errors.update(saved_image_revision.check(runtime, request, [call], call_state(runtime, call, proposal_arguments=proposal_arguments)))
            if revision_errors:
                calls = await close_rejected(calls, revision_errors, legacy_code='CONTENT_IMAGE_REVISION_BATCH_BLOCKED')
                if not calls:
                    return None
        if handoff_proposals:
            keep = {c['id'] for c in calls}
            handoff_proposals = [c for c in handoff_proposals if c['id'] in keep]
        handoff = None
        if scoped_content and not recovery_only and not content_output_registration:
            from services.task_execution.direct_loop import resolve_content_handoff
            handoff = await resolve_content_handoff(runtime, calls, proposal_arguments=proposal_arguments)
        references_verified = (
            not recovery_only and getattr(prepared, 'content_controls_available', False)
            and scoped_content and not direct_errors and not repair_rejections
            and can_resume_content_calls(runtime, calls, request, server_image_plan=server_image_plan, source=handoff,
                                         proposal_arguments=proposal_arguments)
        )
        explicit = any(c['name'] == 'resume_task_execution' for c in calls)
        if references_verified or explicit:
            calls = await resume_from_model(
                runtime, prepared, blocks, handoff_proposals or calls, assistant, turn=turn,
                model_round=next_model_round, build_checkpoint=_build_replay_context,
                source=handoff, request=request, assistant_present=assistant_already_present,
                references_verified=references_verified)
            if not calls:
                return None
            # Only independent reads after a definitive local rejection.
            assistant_already_present = True
            handoff_proposals = None
        if handoff_proposals:
            for call in handoff_proposals:
                if call['name'] == 'generate_image':
                    direct_errors.setdefault(call['id'], ('CONTENT_CONFIRMATION_REFERENCE_REQUIRED',
                        '未接回对应稿件，未派发。'))
        save_call = next((c for c in calls if c['name'] == content_objects.SAVE), None)
        if save_call is not None:
            content_save_started = time.monotonic()
            from services.task_execution.model_bridge import commit_projection
            from services.tools.catalog import build_capability_catalog
            from services.task_execution.contracts import TaskError
            candidate = runtime.task_execution_state
            if not content_output_registration and not assistant_already_present:
                prepared.messages.append(assistant)
                assistant_already_present = True
            saved_block = None
            preview_position = None
            call = save_call
            try:
                if recovery_only or not scoped_content:
                    raise TaskError('CONTENT_SAVE_UNAVAILABLE')
                if server_image_plan and not content_output_registration:
                    raise TaskError('ECOM_PLAN_SERVER_AUTHOR_REQUIRED')
                save_value = content_objects.SaveContent.model_validate_json(call['arguments'])
                execution_override = None
                from services.task_execution.request_window import action as current_action
                action = current_action(runtime, request)
                if (not request_resolution.ordinary_chat(runtime) and not recovery_only and not server_image_plan and save_value.document is not None
                        and (request_resolution.context(runtime) or {}).get('catalog_version') == 2
                        and action and action.intent in {'write', 'write_then_submit_images'}
                        and ((action.request_context.get('target') or {}).get('kind') == 'current'
                             or getattr(prepared, 'image_plan_authoring', False))):
                    # Keep the wire parameters for checkpoint recovery and replay.
                    execution_override = (action.intent == 'write_then_submit_images'
                        or content_tools.requires_continued_delivery(request, runtime))
                    save_value = save_value.model_copy(update={'continue_execution': execution_override,
                        **({} if execution_override else {'new_content': None})})
                from services.task_execution.saved_image_revision import approves_revision, bind_approval
                if (media.approved and media.confirmation_only
                        and not approves_revision(candidate or content_followup_state(runtime), save_value,
                            content_tools.semantic_context(request, runtime))):
                    raise TaskError('CONTENT_CONFIRMATION_EXISTING_ITEM_REQUIRED')
                from services.task_execution.item_confirmation import MediaDirective
                requested = content_tools.semantic_context(request, runtime)
                conditions = (save_value.confirmation or (requested.confirmation if requested else None)
                    or (MediaDirective() if save_value.base is not None else media))
                # The content owner expands future conditions after resolving the full document.
                from services.task_execution.content_delivery import KEY as delivery_key, input_revision
                delivery_record = runtime.checkpoint_base.get(delivery_key) or {}
                visible_draft = (delivery_record.get('visible_draft') if delivery_record.get('input_revision')
                                 == input_revision(runtime, request) else None)
                structured_draft = bool(save_value.document and any(item.blocks for item in save_value.document.items))
                if not structured_draft and not content_tools.semantic_runtime(runtime) and visible_draft and (save_value.document is None
                        or visible_draft not in content_objects.render(save_value.document)):
                    raise TaskError(content_objects.DRAFT_CONFLICT)
                visible_prefix = content_objects.matches_visible_prefix(save_value, turn_text)
                # New turns keep assistant commentary and the published
                # document as separate visible blocks. Only the document
                # is registered as executable text; neither is replaced.
                # Old replay proposals retain their original contract.
                if (not structured_draft and not content_tools.semantic_runtime(runtime) and turn_text.strip() and not visible_prefix
                        and (not save_value.continue_execution or save_value.show_content)):
                    raise TaskError(content_objects.DRAFT_CONFLICT)
                from services.task_execution.content_source import call_state
                related_state = candidate or call_state(runtime, call, proposal_arguments=proposal_arguments)
                # Old saved-item proposals cannot replace the selected
                # original with newly authored text on replay.
                if (not getattr(runtime, 'chat_input_facts', None) and save_value.document is not None
                        and not server_image_plan and (content_tools.selects_previous_item(request, runtime)
                            or content_tools.revises_saved_item(request, runtime))):
                    raise TaskError('CONTENT_EXECUTION_SOURCE_REQUIRED')
                checked_message = None
                if save_value.message_source is not None:
                    if not getattr(prepared, 'content_controls_available', False) or server_image_plan:
                        raise TaskError('CONTENT_MESSAGE_SOURCE_UNAVAILABLE')
                    checked_message = await asyncio.to_thread(content_tools.prepare_message_content, handler.db,
                        request.task_id, prepared.execution_context, save_value.message_source,
                        content_tools.checkpoint_state(runtime).get('observed_history', {}))
                    if candidate is None and content_objects.message_artifact(related_state, checked_message[2]):
                        raise TaskError('CONTENT_MESSAGE_SOURCE_ALREADY_REGISTERED')
                save_context = requested
                if not request_resolution.ordinary_chat(runtime):
                    workflow_value = getattr(getattr(prepared, 'ecom_workflow', None), 'value', None)
                    save_context = getattr(workflow_value, 'request_context', None) or requested
                # An unrelated upload is not a material of a standalone
                # document. Explicit references still use native validation.
                registration_images = ()
                if (not getattr(runtime, 'chat_input_facts', None) or save_context or server_image_plan
                        or getattr(prepared, 'image_plan_authoring', False) or not save_value.document
                        or any(item.materials for item in save_value.document.items)):
                    registration_images = content_objects.registration_source_images(request, runtime,
                        semantic_context=save_context,
                        document=save_value.document if getattr(prepared, 'image_plan_authoring', False) else None)
                staged_candidate, artifact, document, value = content_objects.save(
                    runtime, call, build_capability_catalog(),
                    has_image_attachments=bool(registration_images),
                    source_images=registration_images, current_images=content_objects.current_source_images(request, runtime),
                    checked_message=checked_message, display_gaps=indexed_gaps,
                    author_request=content_tools.visual_author_request(request, content_output_registration, runtime),
                    allow_implicit_execution_materials=server_image_plan,
                    request_context=save_context, waiting_conditions=conditions, execution_override=execution_override,
                    image_plan=getattr(prepared, 'image_plan_authoring', False) and (
                        prepared.reply_content_available or delivery_record.get('reply_source')
                        or action is not None and action.request_context.get('image_plan') is True),
                    repair_image_boundary=((request_resolution.context(runtime) or {}).get('catalog_version') == 2
                        and action is not None and action.intent in {'execute_saved', 'repeat'}),

                )
                record = content_objects.ContentRecord.model_validate_json(artifact.inline_text)
                from .content_stream import reply_text
                proposal = current_proposal(runtime, request)
                original_reply = reply_text(runtime, request) if proposal.get('reply_source') else ''
                display_text = original_reply or content_objects.render(document, record.display_gaps)
                preview = runtime.checkpoint_base.get('_content_preview_v1', {})
                if (not original_reply and save_value.document is not None and preview.get('visible_text')
                        and preview.get('text_format') == 'markdown_complete_v1'
                        and not indexed_gaps):
                    from .content_stream import partial_text
                    # Validate the same authored source, not the artifact's
                    # separate assembly order for shared reusable blocks.
                    display_text = partial_text(call['arguments'], preview['text_format']) or display_text
                save_parameter_repair.verify_display(runtime, request, display_text)
                candidate = staged_candidate
                result = {'ok':True,'object':next(row for row in content_objects.catalog(candidate, for_model=True)
                                                 if row['artifact_id']==artifact.id)}
                from services.task_execution.content_revision import record_save
                record_save(runtime, request, value, artifact)
                approval = bind_approval(runtime, request, related_state, save_value, artifact, candidate)
                if approval is not None:
                    result['approved_execution'] = approval
                if original_reply or not value.continue_execution or value.show_content:
                    saved_block = {'type': 'text', 'text': display_text,
                                   'content_artifact_id': artifact.id}
                    saved_object = result['object']
                    if saved_object.get('confirmation_tool') == 'generate_image' and any(
                            item.get('awaiting_confirmation') and not item.get('image_status')
                            for item in saved_object['items']):
                        saved_block['image_confirmation_pending'] = True
            except (ValueError,TypeError,KeyError,PermissionError) as error:
                code = str(error)
                result = {'ok':False,'code':code if isinstance(error,TaskError) or code.startswith(
                    ('CONTENT_MESSAGE_SOURCE_', 'CHAT_SOURCE_', 'CHAT_INPUT_RANGE_')) else content_objects.INVALID_OBJECT}
                if result['code'] == 'CONTENT_CONFIRMATION_EXISTING_ITEM_REQUIRED':
                    result['message'] = '用户确认的是已保存的条目。请读取该条目并按原内容执行。'
                if result['code'] == 'ECOM_PLAN_SERVER_AUTHOR_REQUIRED':
                    result['message'] = ('当前电商工作流由 plan_ecommerce_images 生成并保存方案；'
                        '请调用该工具，完整正文与可执行编号由后台交付，无需另行登记普通文本。')
                if result['code'] == 'CONTENT_CONFIRMATION_ITEMS_REQUIRED':
                    result['message'] = '请按用户编号保存整组内容，包括尚未确认的条目，保留每条实际编号和顺序。'
                if result['code'] == content_objects.DRAFT_CONFLICT:
                    result['message'] = (
                        '上一条回复同时含聊天草稿和登记内容，尚未保存。请重新独立登记，'
                        '按当前工具定义保留原版Markdown，每个方案的完整正文和限制放进blocks[].text，'
                        '按原条目保留素材和规格。不要再输出聊天正文。'
                    )
                if result['code'] == 'CONTENT_AUTHOR_MATERIALS_REQUIRED':
                    result.update(stage='validate', recovery={'action': 'repair_arguments', 'preserve_original': True},
                        message='请核对用户原话和素材目录，按方案只补正 materials。未来要送给生图模型的图用input，仅供理解用analysis；用途确实不明确时问用户。')
                if result['code'] in {'CONTENT_IMAGE_PROMPT_BOUNDARY_REQUIRED', 'CONTENT_IMAGE_PROMPT_ORIGINAL_CHANGED'}:
                    result['message'] = ('为选中方案明确标记完整提示词和限制为input，说明为display。'
                        '按原文顺序拆分，保留全部原句。无法确定执行哪段时向用户澄清。')
                if result['code'] == content_objects.ATTACHMENT_USAGE_REQUIRED:
                    result.update(
                        stage='validate', recovery={'action': 'repair_arguments'},
                        issues=[{'path': f'$.document.items[{index}].materials', 'reason': '缺少素材用途'}
                                for index, item in enumerate(save_value.document.items) if not item.materials][:16],
                        references=content_tools.material_candidates(current_images),
                        message='请补全缺失条目的 materials。' + content_objects.MATERIAL_GUIDANCE
                                + '保留完整正文和规格。素材用途不明确时先询问。',
                    )
                    if result['references']:
                        result['material_example'] = {
                            'reference': result['references'][0], 'role': '编辑底图', 'usage': 'input',
                        }
                if result['code'] == 'CONTENT_IMAGE_OPTIONS_INVALID':
                    from services.handlers.image_size_requirements import SIZE_GUIDANCE
                    result.update(stage='validate', recovery={'action': 'repair_arguments'}, message=SIZE_GUIDANCE)
                if result['code'] == content_objects.PRESENTATION_INCOMPLETE:
                    from services.task_execution.methods import REFERENCE_PROMPTS_PRESENTATION
                    result['message'] = REFERENCE_PROMPTS_PRESENTATION
                    result.update(issues=getattr(error, 'issues', []),
                        format_contract=getattr(error, 'format_contract', {}),
                        recovery={'action': 'repair_arguments', 'preserve_original': True})
                if result['code'] in {'CONTENT_EXECUTION_SOURCE_REQUIRED', 'CONTENT_MESSAGE_SOURCE_ALREADY_REGISTERED'}:
                    result['message'] = (
                        '执行已有方案请从成果目录选择；尚无成果时，读取并登记原消息整组。'
                        '只有本轮明确独立制作才用 document。'
                    )
                if result['code'] in {'CONTENT_OBJECT_TOO_LARGE', 'TASK_INLINE_ARTIFACT_BUDGET'}:
                    result.update(stage='save', recovery={'action': 'retain_draft'},
                        message='完整原稿已保留在本轮记录中。保留各条原文，按容量分次保存，'
                                '前几次delivery_complete=false，全部写完最后一次才为true。'
                                '不要把继续写稿改为continue_execution=true；任务总预算不足时明确说明未完成。')
                if result['code'] == content_objects.INVALID_OBJECT:
                    result.update(stage='validate', recovery={'action': 'repair_arguments'})
                    result['message'] = (
                        '按当前工具定义提交有效 JSON。单段文字用text，多方案用document.items和blocks，标题可省略；'
                        '修订用 base 和 updates。'
                    )
                if hasattr(error,'errors'):
                    result['issues']=error.errors(include_input=False,include_url=False,include_context=False)[:12]
                    if any('materials' in issue['loc'] for issue in result['issues']):
                        result['message'] += content_objects.MATERIAL_GUIDANCE
                from services.task_execution.image_reference_catalog import for_runtime
                references = for_runtime(runtime)
                if references is not None and result['code'] == content_objects.INVALID_OBJECT and not content_output_registration:
                    offered = native_tools.get(content_objects.SAVE)
                    references.save_repair(result, offered)
            if result.get('ok') is not True:
                offered = (public_tools.get(content_objects.SAVE)
                           or native_tools.get(content_objects.SAVE) or {})
                save_parameter_repair.arm(runtime, request, blocks, offered.get('parameters'),
                                          proposal_arguments=proposal_arguments)
                result = save_parameter_repair.feedback(runtime, request, result)
            if not content_output_registration:
                record_hidden_receipt(prepared, call, 'returned' if result.get('ok') is True else 'error')
                prepared.messages.append({'role':'tool','tool_call_id':call['id'],'content':json.dumps(result,ensure_ascii=False)})
            blocks[:] = [b for b in blocks if b.get('tool_call_id') != call['id']]
            from .content_stream import delivery_id, is_reply_source
            preview = runtime.checkpoint_base.get('_content_preview_v1', {})
            current_preview = not preview.get('reply_source') or is_reply_source(runtime, request)
            if (saved_block is not None and current_preview and len(calls) == 1
                    and not preview.get('narrative_text') and not preview.get('draft_text')
                    and getattr(prepared, 'content_preview_available', False)):
                saved_block.update(content_delivery_id=delivery_id(runtime), content_incomplete=False)
                if preview.get('visible_text'):
                    saved_block['content_append_only'] = True
                preview_position = next((i for i,b in enumerate(blocks)
                    if b.get('content_delivery_id') == saved_block['content_delivery_id']), None)
                blocks[:] = [b for b in blocks if b.get('content_delivery_id') != saved_block['content_delivery_id']]
            # If ordinary content already contains the complete registered body,
            # keep that display intact; execution still loads the saved document.
            narrative_key = preview.get('id')
            if (saved_block is not None and current_preview and not preview.get('draft_text')
                    and saved_block.get('text') and saved_block['text'] in preview.get('narrative_text', '')):
                narrative_key = str(preview.get('id')) + ':narrative'
                saved_block['text'] = preview['narrative_text']
                preview['draft_text'] = saved_block['text']
            narrative_published = bool(saved_block is not None and current_preview and preview.get('draft_text')
                and any(b.get('content_delivery_id') == narrative_key for b in blocks))
            if narrative_published:
                saved_block.update(content_delivery_id=narrative_key, content_incomplete=False)
                preview_position = next(i for i, b in enumerate(blocks) if b.get('content_delivery_id') == narrative_key)
                replacement = blocks[preview_position].get('content_replaces_text')
                if replacement:
                    saved_block['content_replaces_text'] = replacement
                # Use the same block projection as streaming and replay. Analysis
                # remains a separate display block without artifact metadata.
                from .content_stream import upsert
                totals.text = upsert(blocks, saved_block, totals.text, preview.get('display_offsets'))
                blocks.pop(preview_position)
            if saved_block is not None:
                prefix = save_value.document.display_prefix if save_value.document is not None else None
                text_index = next((i for i in range(len(blocks) - 1, -1, -1)
                                   if blocks[i].get('type') == 'text'), None)
                replaced = blocks[text_index].get('text') if text_index is not None else None
                if replaced and replaced == prefix and not current_proposal(runtime, request).get('reply_source') and not blocks[text_index].get('content_artifact_id'):
                    # Explicit prefix identity is independent of intervening
                    # thinking/status blocks and survives a corrective round.
                    saved_block['content_replaces_text'] = replaced
                    blocks.pop(text_index)
                    if totals.text.endswith(replaced):
                        totals.text = totals.text[:-len(replaced)]
                if preview_position is None:
                    blocks.append(saved_block)
                else:
                    blocks.insert(preview_position, saved_block)
                if content_output_registration:
                    assistant.pop('tool_calls', None)
                    prepared.messages.append({**assistant, 'content': saved_block['text']})
            from services.task_execution.content_delivery import finish_response
            finish_response(runtime, saved_block, result, request=request,
                delivery_complete=value.delivery_complete if result.get('ok') else True,
                source='visible_text' if content_output_registration
                    else 'tool', state=candidate)
            if result.get('ok'):
                from services.task_execution.content_delivery import receipt
                result['delivery'] = receipt(runtime, request, state=candidate)
                if saved_block is not None:
                    saved_block['content_delivery_final'] = result['delivery']['state'] == 'complete' and not value.continue_execution
                if not content_output_registration:
                    # Replace the paired receipt in the same atomic projection.
                    prepared.messages[-1]['content'] = json.dumps(result, ensure_ascii=False)
            save_notice = None
            if not result.get('ok') and current_preview and preview.get('reply_protocol') == 'strict_json':
                from services.task_execution.content_delivery import strict_stop
                reason = strict_stop(runtime, request)
                if reason:
                    save_notice = dict(type='text', text=reason, content_incomplete=True,
                                       content_delivery_final=True, task_status='partial')
                    blocks.append(save_notice)
            original_skills=runtime.skill_runtime
            runtime.skill_runtime=retire_saved_image_method(runtime,candidate)
            await commit_projection(runtime=runtime,candidate=candidate,prepared=prepared,blocks=blocks,
                point=SafePoint.AFTER_TOOL,build_checkpoint=_build_replay_context,turn=turn,
                next_model_round=next_model_round,repeated_tool_call_guard=repeated_tool_call_guard)
            if save_notice:
                await sink.on_block(save_notice)
            if runtime.skill_runtime is not original_skills:
                _apply_skill_context(prepared,runtime.skill_runtime)
            from services.agent.observability.chat_lifecycle import chat_phase
            chat_phase('content.registration.end', task_id=request.task_id,
                       elapsed_ms=(time.monotonic() - content_save_started) * 1000, metrics={'ok': result.get('ok') is True})
            from services.agent.observability.chat_lifecycle import completion_decision
            from services.task_execution.content_delivery import receipt
            completion_decision(runtime, request, status=receipt(runtime, request)['state'],
                reason='content_saved' if result.get('ok') else 'content_save_rejected')
            if saved_block is not None:
                if not narrative_published and not indexed_gaps and not current_proposal(runtime, request).get('reply_source'):
                    if preview_position is not None and turn_text and totals.text.endswith(turn_text):
                        totals.text = totals.text[:-len(turn_text)] + saved_block['text'] + turn_text
                    else:
                        totals.text += saved_block['text']
                from .content_stream import saved_status
                streamed = (narrative_published and preview['draft_text'] == saved_block['text'] or
                    saved_block.get('content_append_only') and
                    runtime.checkpoint_base.get('_content_preview_v1', {}).get('visible_text') == saved_block['text'])
                await sink.on_block(saved_status(saved_block) if streamed else saved_block)
                chat_phase('content.published', task_id=request.task_id,
                           elapsed_ms=(time.monotonic() - content_save_started) * 1000,
                           metrics={'rendered_bytes': len(saved_block['text'].encode('utf-8'))})
            calls = [c for c in calls if c['id'] != save_call['id']]
            if not calls:
                return None
        calls, staged = stage_plan_calls(runtime, prepared, blocks, calls, assistant, proposal_arguments=proposal_arguments,
                                         assistant_already_present=assistant_already_present)
        assistant_already_present=assistant_already_present or staged
        planned_marker = None
        if staged:
            from services.task_execution.progress import plan_marker
            planned_marker = plan_marker(blocks, runtime)
            if planned_marker is not None and calls:
                if repair_batch:
                    repair_batch.record(runtime, prepared.messages, blocks, internal_images=repair_chat_images)
                await runtime.safe_point(SafePoint.BEFORE_TOOL, replay_payload=_build_replay_context(
                    prepared.messages, blocks, turn, next_model_round=next_model_round,
                    repeated_tool_call_guard=repeated_tool_call_guard))
                await sink.on_block(planned_marker)
        if not calls:
            await runtime.safe_point(SafePoint.AFTER_TOOL,replay_payload=_build_replay_context(
                prepared.messages,blocks,turn,next_model_round=next_model_round,
                repeated_tool_call_guard=repeated_tool_call_guard))
            if planned_marker is not None:await sink.on_block(planned_marker)
            return None
        from services.tools.model_contracts import REVIEWED_MODEL_TOOLS, decode_model_arguments, offered_argument_error

        projected_calls = []
        media_slots = {}
        for call in calls:
            recover_call = recovery_only
            if not recover_call and call['name'] == 'generate_image':
                from services.task_execution.request_resolution import check_image_execution
                if rejection := check_image_execution(runtime, request, call):
                    direct_errors.setdefault(call['id'], rejection)
                    projected_calls.append(call)
                    continue
            if call['id'] in repair_rejections or call['id'] in direct_errors:
                projected_calls.append(call)
                continue
            is_inline = call['id'] in inline_ids
            if is_inline:
                from services.tools.argument_validation import decode_tool_arguments
                from services.tools.catalog import build_capability_catalog

                record = inline_image_action.read_record(runtime)
                if recover_call and call['id'] in pending:
                    from services.task_execution.pending_batch import matches_proposal
                    if not matches_proposal(runtime, call['id'], call['name'], json.loads(call['arguments'])):
                        direct_errors[call['id']] = ('CHAT_INLINE_IMAGE_CHECKPOINT_INVALID', '无法核实原生图提议。')
                        projected_calls.append(call)
                        continue
                    if record is None or record.call_id != call['id']:
                        # A saved sibling can precede preparation. Never rebuild a missing recipe.
                        state = runtime.task_execution_state
                        if any(b.call_id == call['id'] for b in getattr(state, 'call_bindings', ())):
                            direct_errors[call['id']] = ('CHAT_INLINE_IMAGE_CHECKPOINT_INVALID', '缺少已准备的绘图记录。')
                            projected_calls.append(call)
                            continue
                        recover_call = False
                        prepared_inline_ids.add(call['id'])
                if recover_call and (record is None or record.call_id != call['id']):
                    raise ConversationStopRequested('inline_image_checkpoint_unconfirmed')
                inline_candidate = None
                try:
                    draft_args = decode_tool_arguments(call['arguments'], proposal=proposal_arguments, call=call)
                    if record and record.call_id == call['id']:
                        reference, started = inline_image_action.restore(runtime, record, call, draft_args)
                        if not started:
                            if record.input_sha256 != inline_image_action.input_version(runtime, request):
                                raise ValueError('CHAT_INLINE_IMAGE_INPUT_CHANGED')
                            from services.task_execution.request_resolution import check_image_execution
                            if rejection := check_image_execution(runtime, request, call):
                                direct_errors[call['id']] = rejection
                                projected_calls.append(call)
                                continue
                            # Only this binding proved it never reached reservation.
                            restored_unstarted.add(call['id'])
                            recover_call = False
                            prepared_inline_ids.add(call['id'])
                    else:
                        offer = (recovery_offer if recovery_offer is not None else offered_tools).get(call['name'], {})
                        properties = offer.get('parameters', {}).get('properties', {})
                        input_type = inline_image_action.request_type(properties, draft_args)
                        if (not scoped_content or input_type is None
                                or not inline_image_action.allowed_for_offer(runtime, request=request, server_image_plan=server_image_plan,
                                    reuse_source=content_tools.selects_previous_item(request, runtime))):
                            raise PermissionError('CHAT_INLINE_IMAGE_UNAVAILABLE')
                        version = inline_image_action.input_version(runtime, request)
                        if record and record.input_sha256 == version:
                            raise ValueError('CHAT_INLINE_IMAGE_ALREADY_PREPARED')
                        inline_candidate, record = await inline_image_action.prepare(
                            runtime, handler, request, prepared, call, draft_args, build_capability_catalog(), version=version)
                        reference = record.reference.model_dump(mode='json', exclude_none=True)
                except (ValueError, TypeError, PermissionError, KeyError, OSError, RecursionError) as error:
                    if recover_call and call['id'] not in pending:
                        raise ConversationStopRequested('inline_image_checkpoint_unconfirmed') from None
                    code = str(error)
                    from services.handlers.image_size_requirements import ImageSizeError
                    from services.task_execution.contracts import TaskError
                    trusted_code = isinstance(error, TaskError) and re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}', code)
                    code = code if isinstance(error, ImageSizeError) or trusted_code or code.startswith('CHAT_INLINE_IMAGE_') else 'CHAT_INLINE_IMAGE_INPUT_INVALID'
                    guidance = getattr(error, 'guidance', None) or '本次没有派发。请按本轮工具定义核对完整要求、素材和输出规格。'
                    if code == 'CHAT_INLINE_IMAGE_ALREADY_PREPARED':
                        guidance = '已记录本轮的图片动作。请查看原任务状态。多张图请使用分条方案。'
                    if getattr(error, 'issues', None):
                        guidance += ' ' + '；'.join(f"{issue['path']} {issue['reason']}" for issue in error.issues[:4])
                    direct_errors[call['id']] = (code, code + '：' + guidance)
                    projected_calls.append(call)
                    continue
                if inline_candidate is not None:
                    if not assistant_already_present:
                        prepared.messages.append(assistant)
                        assistant_already_present = True
                    from services.task_execution.model_bridge import commit_projection
                    await commit_projection(
                        runtime=runtime, candidate=inline_candidate, prepared=prepared, blocks=blocks,
                        point=SafePoint.BEFORE_TOOL, build_checkpoint=_build_replay_context, turn=turn,
                        next_model_round=next_model_round, repeated_tool_call_guard=repeated_tool_call_guard,
                        checkpoint_overlay=lambda: {inline_image_action.KEY: record.model_dump(mode='json')})
                args = {'content_source': reference}
            else:
                args = None
            check_format = tool_argument_repairs.checks_format(
                call['name'], scoped_content and not server_image_plan)
            try:
                if not is_inline:
                    if not recover_call and check_format:
                        args = decode_model_arguments(call['name'], call.get('arguments'), proposal=proposal_arguments, call=call)
                    else:
                        args = json.loads(call.get('arguments') or '{}')
            except (ValueError, TypeError, RecursionError) as error:
                if not recover_call and check_format:
                    direct_errors[call['id']] = ('MODEL_TOOL_ARGUMENTS_INVALID', str(error))
                    projected_calls.append(call)
                    continue
                args = None
            content_state = content_tools.checkpoint_state(runtime)
            saved_binding = content_state.get('bindings', {}).get(call['id'], {})
            if isinstance(args,dict) and saved_binding.get('kind') == 'content_object' and 'content_source' not in args:
                from services.task_execution.reducer import digest
                if digest(args) == saved_binding.get('arguments_sha256'):
                    args = {**saved_binding['input_arguments'], 'content_source':saved_binding['reference']}
            if (recover_call and saved_binding.get('kind')=='input_mapping'
                    and isinstance(args,dict)):
                from services.task_execution.reducer import digest
                if digest(args)==saved_binding.get('arguments_sha256'):
                    from services.handlers.chat_input_handoff import rebind_mapping
                    original=saved_binding['input_arguments']
                    resolved,source=await asyncio.to_thread(rebind_mapping,handler.db,
                        request.task_id,prepared.execution_context,call['name'],original,saved_binding['mapping'])
                    bound_sources[call['id']]=(original,source,resolved)
                    projected_calls.append({**call,'arguments':json.dumps(resolved,ensure_ascii=False)})
                    continue
            try:
                if not recover_call and isinstance(args, dict):
                    untrusted_proof = args.get('source_prompt')
                    if isinstance(untrusted_proof, dict) and 'content_object' in untrusted_proof:
                        raise ValueError('CONTENT_SOURCE_REQUIRED')
                if not model_offer and not recover_call and not use_repair_contract and call['name'] in REVIEWED_MODEL_TOOLS:
                    offer = offered_tools.get(call['name'])
                    if offer:
                        error = offered_argument_error(call['name'], args, offer['parameters'])
                        if error:
                            direct_errors[call['id']] = ('MODEL_TOOL_ARGUMENTS_INVALID', error)
                            projected_calls.append(call)
                            continue
                if scoped_content and (not recover_call or call['name'] == 'image_agent'):
                    content_tools.validate_model_input(call['name'], args, server_image_plan=server_image_plan)
                if isinstance(args,dict) and 'content_source' in args:
                    if not scoped_content or not (recover_call or is_inline or getattr(prepared, 'content_controls_available', False)):
                        raise PermissionError('CONTENT_SOURCE_DENIED')
                    original = dict(args); reference = original.pop('content_source')
                    if call['name'] == 'generate_image' and not is_inline:
                        if recover_call:
                            variant = saved_binding.get('input_arguments', {}).get('variant_id')
                            if variant is not None:
                                original['variant_id'] = variant
                        else:
                            reference, action = content_tools.bind_image_selection(
                                runtime, request, runtime.task_execution_state, reference)
                            original.update(action)
                    resolved, source = content_objects.compile_input(
                        runtime.task_execution_state, call['name'], original, reference,
                        allow_old=recover_call and not is_inline,
                        request_context=content_tools.semantic_context(request, runtime))
                    bound_sources[call['id']] = (original,source,resolved)
                    slot = item_confirmation.slot(runtime.task_execution_state, call['name'], source['reference'])
                    if slot is not None:
                        media_slots[call['id']] = slot
                        item_confirmation.record_slot(runtime, runtime.task_execution_state, call, source['reference'], compiled=resolved)
                    projected_calls.append({**call,'arguments':json.dumps(resolved,ensure_ascii=False)})
                    continue
                projected_calls.append(call)
            except (ValueError, TypeError, PermissionError, KeyError) as error:
                code = str(error)
                if isinstance(error, content_tools.InputContractError) and not recover_call:
                    input_rejections[call['id']] = code
                code = code if code.startswith(('CHAT_INPUT_', 'CHAT_SOURCE_', 'CONTENT_', 'ECOM_PLAN_')) else 'CHAT_INPUT_MAPPING_INVALID'
                guidance = {
                    'CONTENT_IMAGE_INPUT_REQUIRED': '当前请求要求参考图，但所选稿件没有可执行图片。先读取该方案的材料与source_images，按真实候选选择，或修订materials后执行；不要重写正文、猜图片或改成文生图。',
                    'CONTENT_MATERIAL_ROLE_TOO_LONG': '同图执行用途合并超过200字，请读取并精简该方案materials的role参数，保留图片身份、usage和完整正文。',
                    'CONTENT_IMAGE_REGENERATION_UNCONFIRMED': '未提交新的图片任务。请明确要重新生成哪个方案，或要查看哪张已有图片。',
                    'CONTENT_VIDEO_OPTIONS_UNSUPPORTED': '本次未提交视频。请检查该条 options，当前聊天视频工具固定采用横屏及默认参数。用户要求不同规格时请确认；其余镜头设想写入正文。',
                    'CONTENT_MATERIAL_NOT_SUPPORTED_BY_TOOL': '本次未派发。当前视频工具只接收文字脚本。素材仅作创作参考时，请修订该条，把素材用途设为 analysis 并保留正文后再提交；用户要求将原图作为视频输入时，请说明能力限制。',
                }.get(code, tool_argument_repairs.source_guidance(code))
                direct_errors[call['id']] = (code, guidance)
                projected_calls.append(call)
        calls = projected_calls
        proposal_arguments.bind_calls(calls)
        visible = getattr(prepared, 'content_visible_tool_names', None)
        if not recovery_only and visible is not None:
            for call in calls:
                if call['name'] == 'generate_video' and call['name'] not in visible and call['id'] not in direct_errors:
                    direct_errors[call['id']] = ('CHAT_TOOL_DISCOVERY_REQUIRED',
                        '请先查找可用的视频工具并按下一轮的实际定义调用。')
        if use_repair_contract and not recovery_only:
            repair_batch = tool_argument_repairs.Batch.with_sources(
                runtime, request, calls, direct_errors, repair_batch)
            repair_rejections = repair_batch.rejections if repair_batch else {}
        if bound_sources:
            state = content_tools.checkpoint_state(runtime)
            proofs = dict(state.get('bindings', {}))
            from services.task_execution.reducer import digest
            for call_id, (_args, source, resolved) in bound_sources.items():
                proof = {k: v for k, v in source.items() if k != 'text'}
                proof['arguments_sha256'] = digest(resolved)
                if call_id in proofs and proofs[call_id] != proof:
                    direct_errors[call_id] = ('CHAT_SOURCE_CHANGED', '引用或参数与已保存的调用不一致。')
                else:
                    proofs[call_id] = proof
            runtime.checkpoint_base[content_tools.STATE] = {**state, 'bindings': proofs}
        if not any(c['name'] in SKILL_CONTROL_TOOLS or c['name'] in TASK_CONTROL_TOOLS for c in calls):
            catalog = catalog or build_capability_catalog(registry=sampled)
            candidate, native_errors = stage_native_calls(runtime, prepared,
                [call for call in calls if call['id'] not in direct_errors and call['id'] not in repair_rejections], catalog,
                checked_reads={key: value for key, (_, value) in checked_reads.items()}
                if checked_context == prepared.execution_context else None,
                server_image_plan=server_image_plan, media_slots=media_slots, proposal_arguments=proposal_arguments)
            direct_errors.update(native_errors)
            if candidate is not runtime.task_execution_state:
                if not assistant_already_present:
                    prepared.messages.append(assistant);assistant_already_present=True
                if repair_batch:
                    repair_batch.record(runtime, prepared.messages, blocks, internal_images=repair_chat_images)
                from services.task_execution.model_bridge import commit_projection
                from services.task_execution.progress import marker
                progress_marker=marker(blocks,candidate,plan_id=runtime.task_direct_plan_id)
                await commit_projection(runtime=runtime,candidate=candidate,prepared=prepared,blocks=blocks,
                    point=SafePoint.BEFORE_TOOL,build_checkpoint=_build_replay_context,turn=turn,
                    next_model_round=next_model_round,repeated_tool_call_guard=repeated_tool_call_guard)
                if progress_marker is not None:await sink.on_block(progress_marker)
    # Exact native reuse takes place before effect reservation and charging.
    # Keep the original assistant tool call: its real result explains reuse.
    source_calls=calls
    if (runtime and not direct_enabled(runtime) and runtime.task_execution_state is not None and runtime.task_execution_state.image_binding_version>=3
            and runtime.task_execution_state.execution_identity.context_scope=='user' and not revision_blocked(runtime) and not pending_review(runtime) and not coverage_blocked(runtime)
            and hasattr(getattr(runtime,'task_artifact_reader',None),'reusable_images')):
        from services.task_execution.image_reuse import reuse,ReuseImageInput
        from services.task_execution.contracts import TaskError
        routed=[]
        for call in calls:
            mapped=call
            if call['name']=='generate_image':
                from services.tools.argument_validation import decode_image_arguments
                try:
                    args = decode_image_arguments(call.get('arguments', ''), proposal=proposal_arguments, call=call)
                except (ValueError, TypeError, RecursionError):
                    args = None
                if isinstance(args,dict):
                    value=ReuseImageInput(expected_revision=runtime.task_execution_state.revision,arguments=args)
                    route=True
                    try:
                        await reuse(runtime.task_execution_state,value,reader=runtime.task_artifact_reader,
                            resolver=runtime.task_image_resource_resolver,owner_task_id=runtime.task_id)
                    except TaskError as error:
                        route=str(error) not in {'TASK_REUSABLE_IMAGE_NOT_FOUND','TASK_IMAGE_REUSE_REGENERATION_REQUEST','TASK_IMAGE_REUSE_SIZE_UNRESOLVED','IMAGE_TOOL_ARGUMENTS_INVALID'}
                    # A denied/unverifiable existing output is not permission to
                    # buy a replacement silently. Return its real control error.
                    if route:mapped={**call,'name':'reuse_task_image','arguments':value.model_dump_json()}
            routed.append(mapped)
        calls=routed
    if (runtime and (runtime.task_execution_state is not None or runtime.task_bootstrap is not None)
            and (any(call['name'] in TASK_CONTROL_TOOLS for call in calls) or coverage_blocked(runtime) or pending_review(runtime) or (revision_blocked(runtime) and not (
                phase_repair(runtime)
                and all(c['name'] in SKILL_CONTROL_TOOLS for c in calls))))):
        assistant = _assistant_tool_message(turn_text, source_calls)
        if getattr(prepared, 'last_provider_output', None):
            assistant['_dashscope_output'] = prepared.last_provider_output
        if getattr(prepared, 'last_reasoning_content', ''):
            assistant['reasoning_content'] = prepared.last_reasoning_content
        await execute_control_batch(prepared=prepared, runtime=runtime, calls=calls, proposal_arguments=proposal_arguments,
            assistant=assistant, blocks=blocks, turn=turn, next_model_round=next_model_round,
            build_checkpoint=_build_replay_context, sink=sink,
            repeated_tool_call_guard=repeated_tool_call_guard,assistant_already_present=assistant_already_present)
        return None
    if runtime and any(call['name'] in SKILL_CONTROL_TOOLS for call in calls):
        # Honor queued cancellation before resource IO, without checkpointing
        # an assistant whose control results do not exist yet.
        runtime.set_state(ConversationState.WAITING_TOOL)
        await runtime.safe_point(SafePoint.BEFORE_TOOL)
        # Method controls read pinned bodies but dispatch no
        # business IO. Save the complete batch, rather than a pending assistant
        # tool_calls checkpoint which a resumed model cannot consume safely.
        import copy
        saved_messages, saved_blocks = copy.deepcopy(prepared.messages), copy.deepcopy(blocks)
        sequence = runtime.replay_save_sequence
        assistant = history_message(calls)
        if getattr(prepared, 'last_provider_output', None):
            assistant['_dashscope_output'] = prepared.last_provider_output
        if getattr(prepared, 'last_reasoning_content', ''):
            assistant['reasoning_content'] = prepared.last_reasoning_content
        if not assistant_already_present:prepared.messages.append(assistant)
        for call in calls:
            if call['name'] not in SKILL_CONTROL_TOOLS:
                blocks.append(build_running_step(call))
        try:
            await _execute_skill_batch(proposal_arguments=proposal_arguments, handler=handler, request=request, prepared=prepared, calls=calls, runtime=runtime,
                blocks=blocks, sink=sink, start_times={}, turn=turn,
                next_model_round=next_model_round, repeated_tool_call_guard=repeated_tool_call_guard)
        except BaseException:
            if runtime.replay_save_sequence == sequence:
                prepared.messages[:] = saved_messages
                blocks[:] = saved_blocks
            raise
        return None
    coordination_error = None
    task_blocked_names = frozenset()
    plan_blockers = {}
    image_operations, image_binding_errors = None, {}
    if runtime and (runtime.task_execution_state is not None or runtime.task_bootstrap is not None):
        from services.task_execution.methods import blocked_tool_names
        from services.tools.catalog import build_capability_catalog
        from services.task_execution.dispatch import plan_dispatch_blockers
        catalog = catalog or build_capability_catalog(registry=sampled)
        if direct_enabled(runtime):
            from services.task_execution.direct_loop import bind_image_recipes
            candidate,recipe_errors=await bind_image_recipes(runtime,
                [c for c in calls if c['id'] not in direct_errors and c['id'] not in repair_rejections],
                catalog, server_image_plan=server_image_plan, revalidate=restored_unstarted)
            direct_errors.update(recipe_errors)
            if candidate is not runtime.task_execution_state:
                from services.task_execution.model_bridge import commit_projection
                await commit_projection(runtime=runtime,candidate=candidate,prepared=prepared,blocks=blocks,
                    point=SafePoint.BEFORE_TOOL,build_checkpoint=_build_replay_context,turn=turn,
                    next_model_round=next_model_round,repeated_tool_call_guard=repeated_tool_call_guard)
            from services.task_execution.direct_loop import duplicate_image_plan_items, reuse_images
            candidate,direct_reused,reused_parts,reuse_errors=await reuse_images(runtime,
                [c for c in calls if c['id'] not in direct_errors and c['id'] not in repair_rejections])
            direct_errors.update(reuse_errors)
            if candidate is not runtime.task_execution_state:
                blocks.extend(reused_parts)
                await commit_projection(runtime=runtime,candidate=candidate,prepared=prepared,blocks=blocks,
                    point=SafePoint.BEFORE_TOOL,build_checkpoint=_build_replay_context,turn=turn,
                    next_model_round=next_model_round,repeated_tool_call_guard=repeated_tool_call_guard)
                for part in reused_parts:await sink.on_block(part)
            reused_ids = {result[0]['id'] for result in direct_reused}
            direct_errors.update(duplicate_image_plan_items(runtime.task_execution_state,
                [call for call in calls if call['id'] not in direct_errors and call['id'] not in reused_ids]))
        if not direct_enabled(runtime):
            task_blocked_names = blocked_tool_names(runtime.task_execution_state, catalog, runtime.skill_runtime)
            plan_blockers = plan_dispatch_blockers(runtime.task_execution_state, catalog)
        from services.task_execution.image_operations import prepare_image_operations
        image_operations, image_binding_errors = prepare_image_operations(runtime,
            [c for c in calls if c['name'] not in task_blocked_names and c['name'] not in plan_blockers and c['id'] not in direct_errors
                and c['id'] not in repair_rejections and c['id'] not in {r[0]['id'] for r in direct_reused}], catalog)
        image_binding_errors.update(direct_errors)
    if (runtime and runtime.skill_runtime is not None and runtime.skill_runtime.checkpoint_version == 2
            and not any(c['name'] in SKILL_CONTROL_TOOLS for c in calls)):
        from services.skills.contracts import SkillError
        try:
            runtime.skill_runtime.prepare_tool_action([c for c in calls
                if c['name'] not in task_blocked_names and c['name'] not in plan_blockers
                and c['id'] not in image_binding_errors and c['id'] not in repair_rejections], proposal=proposal_arguments)
            _apply_skill_context(prepared, runtime.skill_runtime)
        except SkillError as exc:
            coordination_error = control_result(str(exc), state_unchanged=True,
                conflicting_skills=list(getattr(exc, 'keys', ())))
    assistant = history_message(calls)
    if getattr(prepared, "last_provider_output", None):
        assistant["_dashscope_output"] = prepared.last_provider_output
    if getattr(prepared, "last_reasoning_content", ""):
        assistant["reasoning_content"] = prepared.last_reasoning_content
    if not assistant_already_present:
        prepared.messages.append(assistant)
    await _sink_tool_calls(sink, [c for c in calls if c["name"] not in SKILL_CONTROL_TOOLS], turn + 1)
    start_times: dict[str, float] = {}
    for call in calls:
        if call["name"] in SKILL_CONTROL_TOOLS:
            continue
        if call["id"] in repair_rejections:
            # Rejected input may not even decode to an object. Never present it as running.
            output = repair_rejections[call["id"]]
            detail = json.loads(output)
            receipts.reject(call, detail)
            block = {"type": "tool_step", "tool_call_id": call["id"], "tool_name": call["name"],
                     "input": call.get("arguments", ""), "output": tool_argument_repairs.display_rejection(output)}
            mark_undispatched(block, detail)
            if repair_chat_images and tool_argument_repairs.internal_image_rejection(call["name"], output):
                block["internal_image_repair"] = True
        else:
            block = build_running_step(call)
            start_times[call["id"]] = time.monotonic()
        if call["id"] in previewed_call_ids:
            for index, existing in enumerate(blocks):
                if existing.get("tool_call_id") == call["id"]:
                    blocks[index] = block
                    break
            else:
                blocks.append(block)
            await sink.on_block_update(block)
        else:
            blocks.append(block)
            await sink.on_block(block)
    if repair_batch and len(repair_rejections) == len(calls) and repeated_tool_call_guard:
        repeated_tool_call_guard.discard_rejected_batch()
        repeated_tool_call_nudge = None
    if repair_batch:
        repair_batch.record(runtime, prepared.messages, blocks, internal_images=repair_chat_images)
    guard = getattr(prepared, "image_arguments", None)
    recorded_recovery_ids = ({op.invocation_id for op in runtime.task_execution_state.operations
        if op.tool_name == 'generate_image' and str(op.owner_task_id) == str(runtime.task_id)}
        if recovery_only and runtime and runtime.task_execution_state is not None else set())
    if coordination_error:
        from services.agent.agent_result import AgentResult
        message = skill_step(coordination_error, runtime.skill_runtime, step_id='action-coordination')['reason']
        ready_calls = []
        rejected = [(call, AgentResult(message, status='error', error_message=coordination_error['code']),
                     True, message) for call in calls]
    else:
        if guard and recorded_recovery_ids:
            fresh, rejected = guard.filter_calls([c for c in calls if c['id'] not in recorded_recovery_ids], proposal=proposal_arguments)
            allowed = recorded_recovery_ids | {c['id'] for c in fresh}
            ready_calls = [c for c in calls if c['id'] in allowed]
        else:
            parameters = offered_tools.get('generate_image', {}).get('parameters') if legacy_image_guard else None
            ready_calls, rejected = guard.filter_calls(calls, parameters=parameters,
                arguments=model_call_arguments, proposal=proposal_arguments) if guard else (calls, [])
    if repair_rejections:
        rejected = [item for item in rejected if item[0]['id'] not in repair_rejections]
        rejected.extend((call, repair_rejections[call['id']], True, tool_argument_repairs.display_rejection(repair_rejections[call['id']]))
                        for call in calls if call['id'] in repair_rejections)
        ready_calls = [call for call in ready_calls if call['id'] not in repair_rejections]
    if task_blocked_names:
        from services.agent.agent_result import AgentResult
        message = '请先完成并保存所选方法要求的完整规划和逐图提示词，再执行图片生成。'
        rejected.extend((call, AgentResult(message, status='error', error_message='TASK_PREREQUISITE_INCOMPLETE'),
                         True, message) for call in ready_calls if call['name'] in task_blocked_names)
        ready_calls = [call for call in ready_calls if call['name'] not in task_blocked_names]
    if plan_blockers:
        from services.agent.agent_result import AgentResult
        from services.task_execution.dispatch import blocker_message
        for call in ready_calls:
            code = plan_blockers.get(call['name'])
            if code:
                message = blocker_message(code)
                rejected.append((call, AgentResult(message, status='error', error_message=code), True, message))
        ready_calls = [call for call in ready_calls if call['name'] not in plan_blockers]
    if image_binding_errors:
        from services.agent.agent_result import AgentResult
        for call in ready_calls:
            if call['id'] in image_binding_errors:
                code, message = image_binding_errors[call['id']]
                from services.handlers.image_size_requirements import size_user_message
                message = size_user_message(code) or message
                rejected.append((call, AgentResult(message, status='error', error_message=code), True, message))
        ready_calls = [call for call in ready_calls if call['id'] not in image_binding_errors]
    if direct_reused:
        ready_calls=[c for c in ready_calls if c['id'] not in {r[0]['id'] for r in direct_reused}]
    ecom_arguments = getattr(prepared, "ecom_arguments", None)
    if not ecom_arguments and any(c['name'] == 'plan_ecommerce_images' for c in ready_calls):
        from services.agent.image.ecommerce_planner.arguments import PlannerArgumentCorrection
        prepared.ecom_arguments = ecom_arguments = PlannerArgumentCorrection(blocks)
    if ecom_arguments:
        ready_calls, ecom_rejected = ecom_arguments.filter_calls(ready_calls)
        rejected.extend(ecom_rejected)
        ecom_arguments.reserve(ready_calls)
        if ecom_arguments.state and ecom_arguments.state.get("dispatch_reserved") and runtime is None:
            raise RuntimeError("ECOM_ARGUMENT_CORRECTION_CHECKPOINT_REQUIRED")
    workflow = getattr(prepared, "ecom_workflow", None)
    if workflow and not any(c["name"] in SKILL_CONTROL_TOOLS for c in calls):
        barrier = await workflow.barrier(ready_calls)
        if barrier:
            from services.agent.agent_result import AgentResult
            message, terminal = barrier
            rejected.extend((call, AgentResult(message, status="error", error_message="ECOM_WORKFLOW_ENTRY_REQUIRED",
                metadata={"stop_workflow": terminal}), True, message) for call in ready_calls)
            ready_calls = []
            if terminal:
                handler._tool_result_stop_reason = message
    # Never let native prechecks silently shrink a paid selection.
    batch_keys = set()
    if direct_enabled(runtime):
        from services.task_execution import image_batch
        from services.task_execution.contracts import TaskError
        slots = runtime.checkpoint_base.get('_media_decisions_v1', {}).get('bindings', {})
        batch_keys = {c['id'] for c in calls if c['name'] == 'generate_image'
                      and (c['id'] in media_slots or c['id'] in slots)
                      and slots.get(c['id'], {}).get('requires_review', True)} - recorded_recovery_ids
        if batch_keys:
            try:
                await image_batch.confirm(handler, request, runtime, ready_calls, image_operations,
                                          batch_keys, prepared.budget)
            except (ValueError, KeyError, TypeError, TimeoutError, PermissionError) as exc:
                from services.agent.agent_result import AgentResult
                message = {
                    'IMAGE_GRANT_OUT_OF_SCOPE': '选稿、张数或预计积分与本条授权不符，未提交。请核对后重新发送。',
                    'IMAGE_GRANT_USED': '本条生图授权已使用，请先核对原任务。',
                    'IMAGE_GRANT_STALE': '本条生图授权已失效，未提交。请核对后重新发送。',
                }.get(str(exc), '本批图片未确认或内容已变化，未提交。请核对选稿后再继续。')
                handler._tool_result_stop_reason = message
                rejected.extend((c, AgentResult(message, status='error', error_message='IMAGE_BATCH_NOT_APPROVED'),
                                 True, message) for c in ready_calls if c['name'] == 'generate_image')
                ready_calls = [c for c in ready_calls if c['name'] != 'generate_image']
                batch_keys.clear()
    if guard:
        guard.reserve_dispatch([c for c in ready_calls if c['id'] not in recorded_recovery_ids], proposal=proposal_arguments)
        if guard.repair and guard.repair.get("dispatch_reserved") and runtime is None:
            raise RuntimeError("IMAGE_ARGUMENT_CORRECTION_CHECKPOINT_REQUIRED")
    if runtime:
        runtime.set_state(ConversationState.WAITING_TOOL)
        if (repair_batch or runtime.task_execution_state is not None or direct_enabled(runtime)
                or (runtime.skill_runtime is not None and runtime.skill_runtime.checkpoint_version == 2)
                or (guard and guard.repair and guard.repair.get("dispatch_reserved"))
                or (ecom_arguments and ecom_arguments.state and ecom_arguments.state.get("dispatch_reserved"))):
            # Commit the paid correction boundary before any business IO. A
            # restart stops here; it cannot change the batch index/call ID.
            await runtime.safe_point(SafePoint.BEFORE_TOOL, replay_payload=_build_replay_context(
                prepared.messages, blocks, turn, next_model_round=next_model_round,
                repeated_tool_call_guard=repeated_tool_call_guard,
            ))
        else:
            await runtime.safe_point(SafePoint.BEFORE_TOOL)
    await _check_cancelled(
        cancellation_event, request, prepared.messages, blocks,
        totals, "before_tool",
    )
    if any(call["name"] in SKILL_CONTROL_TOOLS for call in calls):
        await _execute_skill_batch(
            proposal_arguments=proposal_arguments, handler=handler, request=request, prepared=prepared, calls=calls, runtime=runtime, blocks=blocks,
            sink=sink, start_times=start_times, turn=turn,
            next_model_round=next_model_round, repeated_tool_call_guard=repeated_tool_call_guard,
        )
        guard = getattr(prepared, "image_arguments", None)
        if guard and guard.repair and guard.repair.get("used"):
            guard.observe([])
            handler._tool_result_stop_reason = guard.stop_message
        return None
    # Previous completed listings contribute signed locators only. Only this
    # task's own completed steps can restore an implicit browsing scope.
    handler._tool_selection_history_task_id = request.task_id
    handler._tool_selection_history = tuple(
        dict(block) for block in blocks
        if block.get("type") == "tool_step" and block.get("tool_name") == "file_search"
        and block.get("status") == "completed"
    ) + tuple({"role": "assistant", "_workspace_sources": m["_workspace_sources"]}
              for m in prepared.messages if m.get("role") == "assistant" and "_workspace_sources" in m)
    async def persist_workflow_binding(value):
        workflow = getattr(prepared, 'ecom_workflow', None)
        if workflow is None or runtime is None:
            raise RuntimeError('SKILL_COMPOSITION_OWNER_UNAVAILABLE')
        saved = await workflow.commit_binding(value)
        await runtime.safe_point(SafePoint.BEFORE_TOOL, replay_payload=_build_replay_context(
            prepared.messages, blocks, turn, next_model_round=next_model_round,
            repeated_tool_call_guard=repeated_tool_call_guard))
        return saved

    if sampled_input and ready_calls:
        from services.task_execution.contracts import TaskError
        try:
            sampled_input()
        except TaskError as error:
            if str(error) != 'TASK_USER_INPUT_CHANGED':
                raise
            from services.agent.agent_result import AgentResult
            from services.task_execution.pending_batch import withdraw_recorded
            withdraw_recorded(runtime, ready_calls, proposal_revision)
            notice = '输入已更新，本次调用未派发。请按最新要求重新核对。'
            rejected.extend((call, AgentResult(notice, status='error', error_message=str(error)), True, notice)
                            for call in ready_calls)
            ready_calls = []
    # A successful save or preparation may have awaited a durable write.
    # Recheck the declaration after this boundary, before a fresh reservation.
    # Existing operations and replay-only lookups retain their own reconciliation.
    if ready_calls and ordinary_chat(runtime) and (model_offer or recovery_only):
        from services.task_execution.pending_batch import changed_declarations, unreserved_calls
        candidates = unreserved_calls(runtime, ready_calls)
        if recovery_only:
            candidates.intersection_update(prepared_inline_ids)
        check = [c for c in ready_calls if c['id'] in candidates]
        if check:
            invalid = changed_declarations(runtime, request, prepared.execution_context, prepared.messages, check,
                                           proposal_arguments=None if recovery_only else proposal_arguments)
            if invalid:
                from services.agent.agent_result import AgentResult
                notice = '原提议或执行身份已变化，本项未派发。'
                rejected.extend((c, AgentResult(notice, status='error', error_message='CHAT_PROPOSAL_CHANGED'), True, notice)
                                for c in check if c['id'] in invalid)
                ready_calls = [c for c in ready_calls if c['id'] not in invalid]
    if batch_keys and {c['id'] for c in ready_calls if c['name'] == 'generate_image'} != batch_keys:
        from services.agent.agent_result import AgentResult
        notice = '本批图片的执行条件发生变化，未派发。'
        rejected.extend((c, AgentResult(notice, status='error', error_message='IMAGE_BATCH_CHANGED'),
                         True, notice) for c in ready_calls if c['id'] in batch_keys)
        ready_calls = [c for c in ready_calls if c['id'] not in batch_keys]
    limit = chat_action_limit(runtime, request, prepared)
    from .tool_loop import call_order, ordered_receipts
    original_order = call_order(calls)
    dispatch_order = call_order(ready_calls)
    results = await with_start_feedback(handler._execute_tool_calls(
        ready_calls,
        request.task_id,
        request.conversation_id,
        request.message_id,
        request.user_id,
        turn + 1,
        proposal_arguments=proposal_arguments,
        messages=prepared.messages,
        budget=prepared.budget,
        cancellation_event=cancellation_event,
        permission_mode=prepared.permission.mode.value,
        agent_domain=prepared.execution_context.agent_domain,
        **({'action_limit': limit} if limit else {}),
        **({'task_image_operations': image_operations} if image_operations is not None else {}),
        **({'recovery_only': True} if recovery_only else {}),
        **({'prepared_inline_ids': frozenset(prepared_inline_ids)} if recovery_only and prepared_inline_ids else {}),
        **({'chat_source_bindings': bound_sources} if direct_enabled(runtime) and bound_sources else {}),
        authorized_tool_names=prepared.execution_context.authorized_tool_names,
        **({"ecom_workflow_bound": True} if prepared.execution_context.feature_flags.get('ecom_workflow_bound') is True else {}),
        **({"sampled_catalog": sampled} if sampled is not None else {}),
        **({"image_skill_snapshot": tuple({"skill_key": active.skill_key, "revision": active.revision,
                "body_sha256": active.body_sha256, "rendered_sha256": active.rendered_sha256}
                for active in runtime.skill_runtime.active.values())}
           if runtime and runtime.skill_runtime is not None and runtime.skill_runtime.has_active_skills
           else {}),
        **({'image_composition': runtime.skill_runtime.checkpoint()['composition'],
            'image_binding_writer': persist_workflow_binding}
           if runtime and runtime.skill_runtime is not None and runtime.skill_runtime.checkpoint_version == 2 else {}),
    ), blocks, sink) if ready_calls else []
    returned = ordered_receipts(dispatch_order, results)
    results = ordered_receipts(original_order, [*returned, *rejected, *direct_reused])
    if not recovery_only and returned:
        charged = tool_argument_repairs.Batch.returned(
            runtime, request, original_inputs, returned, sampled, prior_targets)
        if charged:
            repair_batch = charged
    for dispatched, outcome, _, _ in returned:
        receipts.result(dispatched, outcome)
    receipt_feedback = None
    if repeated_tool_call_guard and not recovery_only and tool_progress.can_wrap(runtime):
        scope = getattr(prepared, 'turn_authorization', None) or prepared.execution_context
        if not assistant_already_present:
            outcome, independent = tool_progress.result_facts(results)
            if independent:
                # The original proposal guard owns confirmations and uncertain
                # effects. Completed independent reads need fresh observations.
                repeated_tool_call_nudge = None
                if not outcome:
                    repeated_tool_call_guard.reset()
            receipt_feedback = repeated_tool_call_guard.observe_result(
                runtime, scope, model_offer, outcome, limit=limit)
    from . import failure_scope
    local = failure_scope.local_failures(
        runtime, results, direct_errors, rejected, proposal_arguments, original_inputs, recovery_only=recovery_only)
    owner = getattr(getattr(handler, '_tool_executor', None), '_tool_runtime', None)
    resource_stop = getattr(owner, 'resource_stop_reason', '')
    authority_stop = tool_progress.authorization_stop(results)
    if isinstance(resource_stop, str) and resource_stop:
        if authority_stop or (tool_progress.can_wrap(runtime) and repeated_tool_call_guard and not recovery_only):
            owner.consume_resource_stop()
        elif local:
            owner.consume_action_stop(result.exception for call, result, _, _ in returned if call['id'] in local)
    if ecom_arguments:
        ecom_arguments.observe(results)
        if ecom_arguments.stop_message:
            handler._tool_result_stop_reason = ecom_arguments.stop_message
    for call, result, is_error, _display in results:
        if not is_error:
            continue
        failure = getattr(result, 'error', None)
        if getattr(result, 'exception', None) is not None:
            code = getattr(failure, 'kind', '')
        else:
            code = str(getattr(failure, 'message', None) or getattr(result, 'error_message', None) or '')
        if call['id'] not in local and code.startswith(('CHAT_INPUT_', 'CHAT_SOURCE_')):
            direct_errors.setdefault(call['id'], (code, '执行输入未通过核验，请核对原始内容和目标。'))
    if not authority_stop and any(code.startswith(('CHAT_INPUT', 'CHAT_SOURCE', 'CONTENT_', 'IMAGE_SOURCE', 'IMAGE_ORIGINAL', 'IMAGE_REFERENCE',
                            'IMAGE_QUOTED', 'IMAGE_ASSET', 'IMAGE_CONTENT', 'IMAGE_LEGACY',
                            'RESOURCE_', 'TASK_IMAGE_INPUT', 'TASK_IMAGE_RESOURCE',
                            'IMAGE_SIZE', 'IMAGE_ASPECT', 'IMAGE_EXACT', 'IMAGE_CANVAS', 'IMAGE_DIMENSIONS',
                            'IMAGE_RESOLUTION')) and call_id not in repair_rejections
           for call_id, (code, _message) in direct_errors.items() if call_id not in local):
        from services.handlers.image_size_requirements import size_user_message
        reasons = list(dict.fromkeys(size_user_message(code) or message for code, message in direct_errors.values()))
        prefix = '' if all(size_user_message(code) for code, _ in direct_errors.values()) else '本轮已停止提交。'
        handler._tool_result_stop_reason = prefix + '\n'.join(reasons)
        if direct_enabled(runtime):
            state = content_tools.checkpoint_state(runtime)
            runtime.checkpoint_base[content_tools.STATE] = {**state, 'stop_message': handler._tool_result_stop_reason}
    for call, result, is_error, _display in results:
        if (call["name"] == "plan_ecommerce_images" and is_error
                and getattr(result, "metadata", {}).get("stop_workflow") is True):
            handler._tool_result_stop_reason = getattr(result, "summary", None) or _display
    # Confirmed child placeholders are the final delivery; never synthesize
    # another acknowledgement. Errors and mixed tool batches keep their flow.
    accepted_images = [call['id'] for call, result, is_error, _ in results
                       if call['name'] == 'generate_image' and not is_error
                       and getattr(result, 'metadata', {}).get('accepted') is True
                       and getattr(result, 'metadata', {}).get('task_id')]
    native_receipts = {call['name'] for call, result, is_error, _ in results
                       if call['name'] in content_tools.MEDIA_TOOLS and not is_error
                       and getattr(result, 'metadata', {}).get('accepted') is True
                       and getattr(result, 'metadata', {}).get('task_id')}
    if native_receipts:
        prepared.delivery_receipts = set(getattr(prepared, 'delivery_receipts', ())) | native_receipts
        video_acceptance = dict(getattr(prepared, 'video_acceptance_by_task', {}))
        for call, result, is_error, _ in results:
            if call['name'] != 'generate_video' or is_error:
                continue
            kind = content_tools.video_receipt_kind(result)
            if kind is not None:
                task_id = result.metadata['task_id']
                if video_acceptance.get(task_id) != 'new':
                    video_acceptance[task_id] = kind
        prepared.video_acceptance_by_task = video_acceptance
    if any(call['name'] == 'generate_image' for call, *_ in results):
        prepared.image_receipt_seen = len(accepted_images) == sum(call['name'] == 'generate_image' for call, *_ in results)
    handler._terminal_image_pending = bool(results) and len(accepted_images) == len(results)
    from services.task_execution.image_binding import managed_image_task
    managed_images = bool(runtime and managed_image_task(runtime.task_execution_state))
    if managed_images:
        from services.task_execution.image_binding import image_dependencies_waiting
        handler._terminal_image_pending = image_dependencies_waiting(runtime.task_execution_state)
    if guard:
        guard.observe(results, proposal=proposal_arguments)
        if guard.stop_message:
            handler._tool_result_stop_reason = getattr(handler, "_tool_result_stop_reason", "") or guard.stop_message
    if authority_stop:
        handler._tool_result_stop_reason = authority_stop
    if runtime:
        tool_call_ids = [call["id"] for call in calls]
        command_id = _actor_tool_completion_command_id(
            request.task_id,
            runtime.turn_id,
            tool_call_ids,
        )
        command = ConversationCommand(
            command_id=command_id,
            command_type=CommandType.TOOL_COMPLETED,
            conversation_id=request.conversation_id,
            task_id=request.task_id,
            turn_id=runtime.turn_id,
            payload={"tool_call_ids": tool_call_ids},
        )
        if runtime.command_store and runtime.execution_token:
            append = getattr(runtime.command_store, "append", None)
            if append is not None:
                await append(
                    conversation_id=request.conversation_id,
                    task_id=request.task_id,
                    turn_id=runtime.turn_id,
                    command_type=CommandType.TOOL_COMPLETED,
                    dedupe_key=command_id,
                    payload=command.payload or {},
                )
        runtime.push(command)
    image_sources = {}
    result_start = len(prepared.messages)
    stopped = {call['id'] for call, *_ in rejected}
    image_urls = apply_tool_results(
        image_sources=image_sources,
        tool_results=results,
        messages=prepared.messages,
        content_blocks=blocks,
        start_times=start_times,
        tool_context=prepared.tool_context,
        recorded_tool_call_ids=repair_rejections.keys(),
        undispatched_tool_call_ids=stopped,
        delivery_providers={name for names in getattr(prepared, 'delivery_candidates', {}).values()
                            for name in names},
    )
    if input_rejections:
        # Only a host rejection from this batch may contribute a public code.
        for message in prepared.messages[result_start:]:
            key = message.get('tool_call_id')
            if message.get('role') == 'tool' and key in stopped and key in input_rejections:
                message['_workspace_input_rejection'] = input_rejections[key]
    from .managed_receipts import mark
    mark(prepared.messages, results, sampled, prepared.execution_context)
    if assistant_already_present:
        content_tools.order_discovery_receipts(prepared.messages)
    from services.tools.resource_access import project_workspace_receipts
    _flush_visual_receipt(runtime, prepared.messages)
    append_tool_images(prepared.messages, image_urls, image_sources=image_sources)
    prepared.messages[:], blocks[:] = project_workspace_receipts(prepared.execution_context, prepared.messages, blocks)
    if stopped:
        # Match the last step as _complete_tool_step does. A reused transport
        # ID must never re-publish a previous attempt.
        latest = {b['tool_call_id']: b for b in blocks
                  if b.get('type') == 'tool_step' and b.get('tool_call_id') in stopped}
        for block in latest.values():
            if block.get('internal_image_repair'):
                continue
            if waiting_slots:
                repair_receipts.mark_waiting(block, waiting_slots)
            await sink.on_block_update(public_step(block))
    if not recovery_only:
        for block in repair_receipts.resolved_steps(runtime, request, blocks, results, batch_keys, guard):
            await sink.on_block_update(public_step(block))
        corrected = repair_receipts.argument_resolution(
            runtime, request, blocks, results, repair_rejections, offered_tools, proposal_arguments,
            prepared.execution_context)
        if corrected:
            await sink.on_block_update(public_step(corrected))
    # Cancellation sees completed, permission-filtered receipts. It must
    # still precede plan delivery, task advancement and the next model turn.
    await _check_cancelled(
        cancellation_event, request, prepared.messages, blocks,
        totals, "post_tool",
    )
    from .native_plan_delivery import stage as stage_native_plan
    stage_native_plan(runtime,request,results)
    if local:
        prepared.messages.append(failure_scope.notice())
    if receipt_feedback == 'nudge':
        prepared.messages.append(tool_progress.notice())
    if direct_enabled(runtime):
        from services.task_execution.direct_loop import advance_results,retire_not_dispatched
        runtime.task_execution_state=retire_not_dispatched(runtime.task_execution_state,{r[0]['id'] for r in rejected})
        runtime.task_execution_state=await advance_results(runtime,prepared)
        if getattr(runtime,'task_direct_result_issues',None):
            notice={'type':'text','text':'部分工具成果未通过当前可用性核验，未计入有效成果；执行记录已保留，将依据真实结果继续处理。'}
            blocks.append(notice)
            await sink.on_block(notice)
            runtime.task_direct_result_issues=[]
    if runtime:
        await runtime.safe_point(SafePoint.AFTER_TOOL)
        await _inject_runtime_steers(runtime, prepared, repeated_tool_call_guard)
    elif getattr(request, "steer_reader", None) is not None:
        steer_message = request.steer_reader()
        if steer_message:
            _inject_steer_messages(prepared.messages, [steer_message], prepared=prepared)
            if repeated_tool_call_guard:
                repeated_tool_call_guard.reset()
    if repeated_tool_call_nudge:
        prepared.messages.append({
            "role": "system",
            "content": repeated_tool_call_nudge,
        })
    form_hint = await _consume_emit_payloads(handler, blocks, sink)
    from .native_plan_delivery import deliver as deliver_native_plan
    async def commit_native_delivery():
        await runtime.safe_point(SafePoint.AFTER_TOOL,replay_payload=_build_replay_context(
            prepared.messages,blocks,turn,next_model_round=next_model_round,
            repeated_tool_call_guard=repeated_tool_call_guard))
    await deliver_native_plan(runtime,request,blocks,sink,totals,commit=commit_native_delivery)
    await compact_tool_context(
        messages=prepared.messages,
        conversation_source=handler._get_conv_source(request.conversation_id),
        summary_scope=(getattr(handler, "org_id", None), request.user_id, request.conversation_id),
        turn=turn,
        context_window=getattr(getattr(prepared, "model_gateway", None), "effective_context_window", None),
    )
    if runtime:
        from services.task_execution.scheduled_operations import pending_schedule
        waiting_schedule=pending_schedule(runtime.task_execution_state,force=bool(
            getattr(handler,'_terminal_form_pending',False) or getattr(handler,'_terminal_change_set_pending',False)))
        from services.task_execution.video_operations import pending as pending_video
        waiting_video=pending_video(runtime.task_execution_state)
        if waiting_schedule or (not direct_enabled(runtime) and ((managed_images and handler._terminal_image_pending) or waiting_video)):
            from services.task_execution.contracts import TaskState
            from services.task_execution.model_bridge import commit_projection
            current = runtime.task_execution_state
            if waiting_schedule and any(
                op.tool_name == 'manage_scheduled_task' and op.status in {'reserved', 'uncertain'}
                for op in current.operations
            ):
                notice = {'type': 'text', 'text': '定时任务的变更结果尚未确认，已保留当前记录。请先核对任务状态，避免重复提交。'}
                blocks.append(notice)
                totals.text += notice['text']
                await sink.on_block(notice)
            candidate = TaskState.model_validate({**current.model_dump(), 'revision': current.revision + 1,
                'status': 'waiting_dependencies' if (managed_images and handler._terminal_image_pending) or waiting_video else 'waiting_approval'})
            await commit_projection(runtime=runtime, candidate=candidate, prepared=prepared, blocks=blocks,
                point=SafePoint.AFTER_TOOL, build_checkpoint=_build_replay_context, turn=turn,
                next_model_round=next_model_round, tool_call_ids=[call['id'] for call in calls],
                repeated_tool_call_guard=repeated_tool_call_guard)
        else:
            await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=_build_replay_context(
                prepared.messages, blocks, turn, tool_call_ids=[call['id'] for call in calls],
                next_model_round=next_model_round, repeated_tool_call_guard=repeated_tool_call_guard))
    if repair_batch and repair_batch.state.stopped and tool_argument_repairs.stopped(runtime, request):
        handler._tool_result_stop_reason = tool_argument_repairs.stop_message(runtime)
    logger.info(
        f"Headless tool turn complete | task={request.task_id} | "
        f"turn={turn + 1} | tools={[call['name'] for call in calls]}"
    )
    return form_hint


def _capture_skill_host(prepared):
    host = prepared.execution_context.authorized_tool_names
    if not getattr(prepared, "skill_host_scope_captured", False):
        prepared.skill_host_scope_captured = True
        prepared.skill_host_authorized_tool_names = host
    elif host is not None and host is not getattr(prepared, 'skill_projected_authorized_tool_names', None):
        # ToolContext freezes this set. Only our own last projection may be
        # widened on exit, never a replacement supplied by the host.
        previous = prepared.skill_host_authorized_tool_names
        prepared.skill_host_authorized_tool_names = host if previous is None else previous & host
    return prepared.skill_host_authorized_tool_names


def _apply_skill_context(prepared: Any, skills: Any) -> None:
    current = _capture_skill_host(prepared)
    if skills.has_active_skills or getattr(prepared, "skill_context_applied", False):
        prepared.skill_context_applied = True
        prepared.skill_catalog = getattr(skills, "capability_registry", None) if skills.has_active_skills else None
        if current is not None:
            skills.restrict_tools(current)
        snapshot = dict(prepared.execution_context.authorization_snapshot)
        if skills.scheduled_snapshot is not None:
            required = set(snapshot.get("required_permissions") or ())
            required.update(code for c in skills.directory.values() for code in c.catalog_metadata.required_permissions)
            snapshot["required_permissions"] = sorted(required)
        prepared.execution_context = replace(
            prepared.execution_context,
            authorized_tool_names=skills.effective_allowed_tool_names,
            authorization_snapshot=snapshot,
        )
        prepared.skill_projected_authorized_tool_names = prepared.execution_context.authorized_tool_names
    skills.ensure_messages(prepared.messages)


def _method_owner(workflow, key):
    value = getattr(workflow, 'value', None)
    return bool(key and value and value.kind == 'main_images'
                and key in {workflow.server_skill_key(), (value.skill or {}).get('skill_key')})


def _external_exit_blocker(runtime, workflow, key):
    task = runtime.task_execution_state
    if task and any(binding.skill_key == key for binding in task.method_bindings):
        return 'TASK_METHOD_PHASE_BOUND'
    if _method_owner(workflow, key) and not workflow.method_only():
        return 'SKILL_BINDING_LOCKED'
    return None


def _exit_schema(runtime, workflow):
    skills = runtime.skill_runtime
    keys = [key for key in skills.active if not skills.deactivation_blocker(key)
            and not _external_exit_blocker(runtime, workflow, key)]
    if keys:
        schema = copy.deepcopy(DEACTIVATE_SKILL_SCHEMA)
        schema['function']['parameters']['properties']['skill_id']['enum'] = keys
        return schema


async def _execute_skill_batch(**kwargs) -> None:
    """Do not expose staged state if preparation or persistence fails."""
    import copy
    runtime, prepared = kwargs['runtime'], kwargs['prepared']
    original = runtime.skill_runtime if runtime else None
    original_task = runtime.task_execution_state if runtime else None
    save_sequence = runtime.replay_save_sequence if runtime else 0
    if (original and original.has_active_skills and prepared.execution_context.authorized_tool_names
            is not getattr(prepared, 'skill_projected_authorized_tool_names', None)):
        # Revocation survives rollback. A pure exit can remove the method
        # needing a revoked capability. Validate all survivors before saving.
        current = _capture_skill_host(prepared)
        if current is not None:
            original.narrow_host_tools(current)
            prepared.execution_context = replace(prepared.execution_context,
                authorized_tool_names=original.effective_allowed_tool_names)
            prepared.skill_projected_authorized_tool_names = prepared.execution_context.authorized_tool_names
            prepared.skill_context_applied = True
        prepared.skill_catalog = getattr(original, "capability_registry", None)
    if (original and original.has_active_skills and getattr(prepared, 'skill_host_authorized_tool_names', None) is not None
            and any(call['name'] != DEACTIVATE_SKILL for call in kwargs['calls'])):
        original.restrict_tools(prepared.skill_host_authorized_tool_names)
    messages = copy.deepcopy(prepared.messages)
    blocks = copy.deepcopy(kwargs['blocks'])
    context = prepared.execution_context
    discovered = set(prepared.tool_context.discovered_tools)
    workflow = getattr(prepared, 'ecom_workflow', None)
    old_workflow = {name: copy.deepcopy(getattr(workflow, name))
                    for name in ('value', 'route', '_coordinated', 'ready_execution') if hasattr(workflow, name)}
    request_params = getattr(getattr(workflow, 'request', None) or kwargs.get('request'), 'params', None)
    old_base = runtime.checkpoint_base if runtime else None
    old_params = copy.deepcopy(request_params) if request_params is not None else None
    scope_fields = ('skill_catalog', 'skill_host_scope_captured', 'skill_host_authorized_tool_names',
                    'skill_context_applied', 'skill_projected_authorized_tool_names')
    context_flags = {name: getattr(prepared, name) for name in scope_fields if hasattr(prepared, name)}
    projection = copy.deepcopy(getattr(runtime, 'workflow_projection', None)) if runtime else None
    try:
        await _execute_skill_batch_impl(**kwargs)
    except BaseException:
        if runtime and runtime.replay_save_sequence != save_sequence:
            # Commands may stop execution after the new projection was saved.
            # Keep its task facts, Skill facts and closed call/result pairs.
            raise
        if runtime:
            runtime.skill_runtime = original
            runtime.task_execution_state = original_task
            runtime.workflow_projection = projection
            runtime.checkpoint_base = old_base
            prepared.ecom_workflow = workflow
        prepared.messages[:] = messages
        kwargs['blocks'][:] = blocks
        prepared.execution_context = context
        prepared.tool_context.discovered_tools.clear()
        prepared.tool_context.discovered_tools.update(discovered)
        if workflow is not None:
            for name in ('value', 'route', '_coordinated', 'ready_execution'):
                if name in old_workflow:
                    setattr(workflow, name, old_workflow[name])
                elif hasattr(workflow, name):
                    delattr(workflow, name)
        if request_params is not None:
            request_params.clear()
            request_params.update(old_params)
        for name in scope_fields:
            if name in context_flags:
                setattr(prepared, name, context_flags[name])
            elif hasattr(prepared, name):
                delattr(prepared, name)
        raise


async def _execute_skill_batch_impl(
    *, prepared, calls, runtime, blocks, sink, start_times, turn,
    next_model_round, repeated_tool_call_guard, handler=None, request=None, proposal_arguments=None,
) -> None:
    """Whole model batch barrier, including invalid/disabled activations."""
    skills = runtime.skill_runtime if runtime else None
    original_skills = skills
    save_sequence = runtime.replay_save_sequence if runtime else 0
    if skills is not None and hasattr(skills, 'staged'):
        skills = skills.staged()
        runtime.skill_runtime = skills
    results = []
    skill_blocks = []
    ordered_calls = skills.ordered_control_calls(calls, proposal=proposal_arguments) if skills is not None else calls
    for call in ordered_calls:
        key = None
        if call["name"] not in SKILL_CONTROL_TOOLS:
            result = control_result("SKILL_ACTIVATION_BARRIER", message="请下一轮重新请求")
        elif prepared.execution_context.execution_mode in {"scheduled", "preflight"}:
            result = control_result("SKILL_SCHEDULED_ACTIVATION_FORBIDDEN")
        elif skills is None:
            result = control_result("SKILL_RUNTIME_DISABLED")
        else:
            workflow = getattr(prepared, "ecom_workflow", None)
            try:
                from services.tools.argument_validation import decode_tool_arguments
                candidate_key = decode_tool_arguments(call.get('arguments'), proposal=proposal_arguments,
                                                      call=call).get('skill_id')
                key = candidate_key if isinstance(candidate_key, str) else None
            except (ValueError, TypeError, KeyError, RecursionError):
                key = None
            server_method = _platform_planner(skills, key)
            if call["name"] == READ_SKILL_ASSET:
                result = await skills.read_asset(call.get('arguments', ''))
            elif call["name"] == DEACTIVATE_SKILL:
                blocker = _external_exit_blocker(runtime, workflow, key)
                if blocker == 'TASK_METHOD_PHASE_BOUND':
                    result = control_result(blocker, message='当前方法仍关联任务交付，请先完成该阶段。')
                elif blocker:
                    result = control_result(blocker)
                else:
                    temporary = _method_owner(workflow, key)
                    old_messages = skills.messages()
                    result = await skills.deactivate(call.get("arguments", ""), proposal=proposal_arguments, call=call)
                    if result["ok"]:
                        prepared.messages[:] = [m for m in prepared.messages if m not in old_messages]
                        if temporary:
                            workflow.release_method(skills)
                            prepared.ecom_workflow = None
                            context = prepared.execution_context
                            prepared.execution_context = replace(context, feature_flags={
                                **context.feature_flags, 'ecom_workflow_bound': False})
                            prepared.messages[:] = [m for m in prepared.messages if not (
                                m.get('role') == 'system' and isinstance(m.get('content'), str)
                                and m['content'].startswith('[Server main-image workflow]'))]
            elif (server_method and key not in skills.active
                    and (not workflow or (getattr(runtime, "chat_input_facts", None)
                                          and not workflow.allow_server_planning))):
                result = control_result("SKILL_PLANNING_UNAVAILABLE", message="当前会话未启用主图策划服务。")
            elif (server_method and key not in skills.active and workflow
                    and not await workflow.allows_planning()):
                result = control_result("SKILL_NOT_APPLICABLE", message="当前方法与已绑定的策划协议不兼容。")
            else:
                from services.task_execution.methods import completed_phase_bindings
                retired = ({b.skill_key for b in completed_phase_bindings(runtime.task_execution_state)}
                           if runtime.task_execution_state is not None else set())
                if key in retired:
                    result = control_result('TASK_METHOD_PHASE_COMPLETED',
                        message='该方法阶段已经交付，请复用已保存的完整成果继续后续步骤。')
                else:
                    skills.task_execution_state = runtime.task_execution_state
                    activation_options = {}
                    if server_method and workflow and skills.action_context.action == 'other':
                        from services.skills.coordination import ActionContext
                        activation_options['action'] = ActionContext(action='plan', source='workflow')
                    result = await skills.activate(call.get("arguments", ""), proposal=proposal_arguments, call=call,
                                                   **activation_options)
                    if (result.get('ok') and result.get('code') != 'SKILL_ALREADY_ACTIVE'
                            and runtime.task_execution_state is not None):
                        from services.task_execution.methods import append_active_methods
                        runtime.task_execution_state = append_active_methods(runtime.task_execution_state, skills,
                            activated_skill_id=result['skill_id'])
                        result = {**result, 'task_revision': runtime.task_execution_state.revision}
        if call["name"] == ACTIVATE_SKILL and result.get('code') != 'SKILL_ALREADY_ACTIVE':
            block = skill_step(result, skills, step_id=call["id"])
            if (not result['ok'] and isinstance(key, str) and skills is not None
                    and key in skills.directory and key != skills.manual_skill_id and key not in skills.session_skill_ids):
                # Missing dependencies can be repaired by a later activation.
                if result['code'] != 'SKILL_DEPENDENCY_UNAVAILABLE':
                    block['candidate_skill_id'] = key
            skill_blocks.append(block)
        text = json.dumps(result, ensure_ascii=False)
        results.append((call, text, not result["ok"], text))
    apply_tool_results(
        tool_results=results, messages=prepared.messages, content_blocks=blocks,
        start_times=start_times, tool_context=prepared.tool_context,
    )
    blocks.extend(skill_blocks)
    legacy_activation = None
    if skills is not None:
        _apply_skill_context(prepared, skills)
        workflow = getattr(prepared, 'ecom_workflow', None)
        if workflow and hasattr(workflow, 'coordinate') and any(b.get('status') == 'completed' for b in skill_blocks):
            await workflow.coordinate(skills)
            if getattr(runtime, 'skill_coordination', False):
                await workflow.activated()
            elif workflow.server_skill_key() is not None:
                # Legacy workflows write directly. Wait for the Skill checkpoint.
                legacy_activation = workflow
    if runtime:
        # Save completed call/result pairs, rendered text and scope atomically
        # before pause/cancel reduction or any external delivery can interrupt.
        try:
            await runtime.safe_point(
                SafePoint.AFTER_SKILL_ACTIVATION,
                replay_payload=_build_replay_context(
                    prepared.messages, blocks, turn, tool_call_ids=[c["id"] for c in calls],
                    next_model_round=next_model_round,
                    repeated_tool_call_guard=repeated_tool_call_guard,
                ),
            )
        except BaseException:
            if runtime.replay_save_sequence == save_sequence:
                runtime.skill_runtime = original_skills
            raise  # No business IO may follow an unconfirmed composition save.
        if legacy_activation is not None and runtime.replay_save_sequence == save_sequence:
            raise RuntimeError('SKILL_ACTIVATION_NOT_SAVED')
        if original_skills is not None and skills is not original_skills:
            original_skills.adopt(skills)
            runtime.skill_runtime = original_skills
        if legacy_activation is not None:
            await legacy_activation.activated()
        await _inject_runtime_steers(runtime, prepared, repeated_tool_call_guard)
    for block in skill_blocks:
        await sink.on_block(block)
    call_ids = {call["id"] for call in calls}
    for block in blocks:
        if block.get("tool_call_id") in call_ids:
            await sink.on_block_update(block)


def _assistant_tool_message(
    text: str,
    calls: list[dict[str, Any]],
    *, original_arguments=None,
) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": text or None,
        "tool_calls": [
            {
                "id": call["id"],
                "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": (original_arguments or {}).get(call["id"], call["arguments"]),
                },
            }
            for call in calls
        ],
    }


def _build_replay_context(
    messages: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    turn_index: int,
    *,
    tool_call_ids: list[str] | None = None,
    next_model_round: int | None = None,
    repeated_tool_call_guard: _RepeatedToolCallGuard | None = None,
    skill_runtime: Any = None,
) -> dict[str, Any]:
    """构造模型可重放上下文；不把 token 级 DeliveryProgress 当 checkpoint。"""
    def legacy_default(value):
        from services.tools.result import ToolResult
        if isinstance(value, ToolResult):
            raise TypeError("Project ToolResult into model messages/content blocks before checkpoint")
        return str(value)

    payload = {
        "messages": json.loads(
            json.dumps(messages, ensure_ascii=False, default=legacy_default),
        ),
        "content_blocks": json.loads(
            json.dumps(blocks, ensure_ascii=False, default=legacy_default),
        ),
        "host_message_version": 1,
        "turn_index": turn_index,
        "tool_call_ids": list(tool_call_ids or []),
    }
    if next_model_round is not None:
        payload["next_model_round"] = next_model_round
    if skill_runtime is not None:
        payload["skill_runtime"] = skill_runtime.checkpoint()
    if repeated_tool_call_guard is not None:
        # Actor merges this patch into checkpoint_base. An empty state explicitly
        # invalidates a previous stop when an unversioned user steer arrives.
        payload["repeated_tool_call_guard"] = repeated_tool_call_guard.replay_state()
    from .managed_receipts import checkpoint_copy
    return checkpoint_copy(payload)


async def _stop_repeated_tool_calls(
    *,
    calls: list[dict[str, Any]],
    previewed_call_ids: set[str],
    blocks: list[dict[str, Any]],
    sink: ExecutionSink,
    totals: StreamTotals,
    summarize: bool = False,
) -> None:
    """终止已被 Actor 预览的第三次相同调用，并交付可见停止说明。"""
    for call in calls:
        call_id = call["id"]
        if call_id not in previewed_call_ids:
            continue
        for block in blocks:
            if block.get("tool_call_id") != call_id:
                continue
            mark_undispatched(block)
            block.update({
                "output": _REPEATED_TOOL_CALL_STOP,
                "elapsed_ms": 0,
            })
            await sink.on_block_update(block)
            break
    if summarize:
        return
    block = {"type": "text", "text": _REPEATED_TOOL_CALL_STOP}
    blocks.append(block)
    totals.text += _REPEATED_TOOL_CALL_STOP
    await sink.on_block(block)


def _inject_subtask_completions(
    messages: list[dict[str, Any]],
    completions: list[dict[str, Any]],
) -> None:
    """把安全点归约后的子任务结果注入下一次模型输入。

    子任务不是模型 tool_call，因此使用受控 system 事件承载结果，
    避免伪造未发生的 tool_call/tool_result 配对；消费列表由 Runtime
    一次性清空，重复 Redis/控制事件不会重复注入。
    """
    for completion in completions:
        result = json.dumps(
            completion.get("result") or {},
            ensure_ascii=False,
            default=str,
        )
        status = completion.get("status") or "failed"
        error_message = completion.get("error_message") or ""
        suffix = f"；错误：{error_message}" if error_message else ""
        messages.append({
            "role": "system",
            "content": (
                "[子任务完成回传] "
                f"child_task_id={completion.get('child_task_id')} "
                f"status={status} result={result}{suffix}"
            ),
        })


def _initial_replay_blocks(
    replay_context: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if replay_context is None:
        return []
    raw_blocks = replay_context.get("content_blocks", [])
    if not isinstance(raw_blocks, list) or not all(
        isinstance(block, dict) for block in raw_blocks
    ):
        raise RuntimeError("ACTOR_REPLAY_CONTEXT_BLOCKS_INVALID")
    return [dict(block) for block in raw_blocks]


async def _consume_emit_payloads(
    handler: Any,
    blocks: list[dict[str, Any]],
    sink: ExecutionSink,
) -> str | None:
    from services.handlers.emit_payloads import build_block_from_payload

    for payload in handler._pending_emit_payloads:
        block = build_block_from_payload(payload)
        # A replay has its own tool receipt, but the same saved version
        # appears only once in this assistant message and its live stream.
        if (block and block.get("type") == "ecom_plan" and block.get("plan_id") and block.get("revision")
                and any(b.get("type") == "ecom_plan" and b.get("plan_id") == block["plan_id"]
                        and b.get("revision") == block["revision"] for b in blocks)):
            continue
        if (block and block.get("type") == "file" and block.get("workspace_path")
                and block.get("delivery_version") and any(
                    b.get("type") == "file" and not b.get("failed")
                    and b.get("workspace_path") == block["workspace_path"]
                    and b.get("delivery_version") == block["delivery_version"]
                    for b in blocks)):
            continue
        if block:
            blocks.append(block)
            await sink.on_block(block)
    handler._pending_emit_payloads = []
    for reference in getattr(handler, "_pending_change_set_blocks", []):
        identity = ("proposal_id", reference.get("proposal_id")) if reference.get("type") == "skill_proposal" else ("change_set_id", reference.get("change_set_id"))
        if not any(block.get("type") == reference.get("type") and block.get(identity[0]) == identity[1]
                   for block in blocks):
            blocks.append(reference)
            await sink.on_block(reference)
    handler._pending_change_set_blocks = []
    form = getattr(handler, "_pending_form_block", None)
    form_hint = None
    if form:
        blocks.append(form)
        await sink.on_block(form)
        handler._pending_form_block = None
        form_hint = "请在上方表单中确认信息后点击提交。"
        await sink.on_text(form_hint)
    return form_hint


async def _input_changed_after_model(runtime):
    """Reduce commands before publishing either streamed or buffered model results."""
    if runtime is None:
        return False
    await runtime.safe_point(SafePoint.AFTER_MODEL)
    inbox = runtime.task_user_changes
    return bool(runtime._steer_messages) or (inbox is not None and any(not item.delivered for item in inbox.items))


async def _report_pending_input(runtime, prepared, totals, blocks, sink):
    # Managed inputs remain undelivered in the durable inbox. Ordinary commands
    # need their original text in the replay payload before commit_ready.
    if runtime.task_user_changes is None:
        _inject_steer_messages(prepared.messages, runtime._steer_messages, prepared=prepared)
    pending = ('已收到补充要求，本轮已提前停止，补充要求尚未处理。'
               if getattr(prepared, 'progress_stop_reason', '') else
               '已收到补充要求，本轮执行预算已用完，补充要求尚未处理。')
    notice = {'type': 'text', 'text': pending,
              'content_delivery_final': True, 'content_incomplete': True}
    blocks.append(notice)
    totals.text += notice['text']
    await sink.on_block(notice)


async def _apply_budget_stop(
    prepared: Any,
    totals: StreamTotals,
    blocks: list[dict[str, Any]],
    sink: ExecutionSink,
    *,cancellation_event=None,runtime=None,request=None,
) -> None:
    progress_reason = getattr(prepared, 'progress_stop_reason', '')
    if not prepared.budget.stop_reason and not progress_reason:
        return
    if runtime is not None and request is not None:
        from services.task_execution.content_completion import phase, incomplete_text
        pending = phase(runtime, request)
        if pending:
            notice = {'type': 'text', 'text': incomplete_text(pending), 'content_incomplete': True}
            blocks.append(notice); totals.text += notice['text']
            await sink.on_block(notice)
            return
    from . import existing_image_delivery
    if (runtime is not None and request is not None
            and existing_image_delivery.action(runtime, request) == 'display_existing'
            and not existing_image_delivery.complete(runtime, request, blocks)):
        notice = {'type': 'text', 'text': '已达到本次处理上限，旧图展示尚未完成，没有重新生成图片。',
                  'content_incomplete': True}
        blocks.append(notice)
        totals.text += notice['text']
        await sink.on_block(notice)
        return
    if getattr(prepared, "empty_output_retried", False):
        return
    from services.agent.stop_policy import synthesize_wrap_up
    from services.handlers.chat.stream_finalize import stop_message

    skills = getattr(runtime, 'skill_runtime', None)
    messages = [m for m in prepared.messages if not _is_empty_notice(m)]
    reserved_recovery = len(messages) != len(prepared.messages)
    prior_credits = totals.usage.get("api_credits")

    from services.website_chat_cost import TurnMeter
    meter = TurnMeter()

    def account_summary(chunk):
        _accumulate_usage(totals, chunk, meter)
        # The provider may repeat its cumulative snapshot within this request.
        if prior_credits is not None and getattr(chunk, "credits_consumed", None) is not None and not meter.previous:
            totals.usage["api_credits"] = prior_credits + chunk.credits_consumed

    # Budget synthesis uses a separate, tool-free model request. Its output
    # must pass the same boundary before joining public blocks.
    summary_messages = skills.model_messages(messages, []) if skills else messages
    public_output = None
    if getattr(prepared, 'public_reply_contract', False):
        from .public_output import PublicOutput, enable
        summary_messages = enable(summary_messages)
        public_output = PublicOutput()
    synthesis = await synthesize_wrap_up(
        model_gateway=_get_model_gateway(prepared),
        messages=summary_messages,
        content_blocks=blocks,
        reason=progress_reason or stop_message(prepared.budget.stop_reason),
        on_usage=account_summary,
        **({'skill_context': True} if skills and skills.has_active_skills else {}),
    )
    if await _input_changed_after_model(runtime):
        await _report_pending_input(runtime, prepared, totals, blocks, sink)
        return
    if synthesis and public_output is not None:
        synthesis = public_output.feed(synthesis)
    if progress_reason and not synthesis:
        from services.agent.stop_policy import fallback_progress
        progress = fallback_progress(blocks)
        synthesis = progress_reason + (f" {progress}。" if progress else "")
    if synthesis:
        totals.text = synthesis
        block = {"type": "text", "text": synthesis}
        blocks.append(block)
        await sink.on_block(block)
    elif not totals.text:
        if not reserved_recovery:
            raise RuntimeError("CHAT_BUDGET_EXHAUSTED_WITHOUT_OUTPUT")
        totals.text = "本轮未能生成回复。"
        block = {"type": "text", "text": totals.text, "content_delivery_final": True, "content_incomplete": True}
        blocks.append(block)
        await sink.on_block(block)
    else:
        warning = (
            f"\n\n> ⚠️ 已达到执行上限（{stop_message(prepared.budget.stop_reason)}），"
            "以上为部分结果。"
        )
        totals.text += warning
        block = {"type": "text", "text": warning}
        blocks.append(block)
        await sink.on_block(block)


def _accumulate_usage(totals: StreamTotals, chunk: Any, meter=None) -> None:
    if meter is not None and meter.observe(totals.usage, chunk):
        if getattr(chunk, "finish_reason", None):
            totals.last_finish_reason = chunk.finish_reason
        return
    totals.usage["prompt_tokens"] += getattr(chunk, "prompt_tokens", 0) or 0
    totals.usage["completion_tokens"] += getattr(chunk, "completion_tokens", 0) or 0
    for key in ("cached_tokens", "cache_creation_input_tokens"):
        value = getattr(chunk, key, 0)
        if type(value) is int and value:
            totals.usage[key] = totals.usage.get(key, 0) + value
    for name, count in (getattr(chunk, "builtin_tool_usage", None) or {}).items():
        key = f"{name}_calls"
        totals.usage[key] = totals.usage.get(key, 0) + count
    if getattr(chunk, "credits_consumed", None) is not None:
        totals.usage["api_credits"] = chunk.credits_consumed
    if getattr(chunk, "finish_reason", None):
        totals.last_finish_reason = chunk.finish_reason


async def _check_cancelled(
    event: asyncio.Event,
    request: ChatExecutionRequest | None,
    messages: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    totals: StreamTotals,
    location: str,
) -> None:
    if not event.is_set():
        return
    if request is not None and request.on_cancel is not None:
        await request.on_cancel(
            messages,
            blocks,
            totals.text,
            totals.thinking,
            location,
        )
    raise asyncio.CancelledError


async def _sink_tool_calls(
    sink: ExecutionSink,
    calls: list[dict[str, Any]],
    turn: int,
) -> None:
    callback = getattr(sink, "on_tool_calls", None)
    if callback is not None:
        await callback(calls, turn)


async def _inject_runtime_steers(runtime, prepared, guard=None):
    from services.task_execution import request_resolution
    from services.task_execution.request_window import refresh_chat_input
    def refresh(owner):
        if not getattr(owner, 'chat_input_facts', None):
            return
        refresh_chat_input(owner, prepared.execution_context)

    inbox = getattr(runtime, 'task_user_changes', None)
    pending = [item for item in inbox.items if not item.delivered] if inbox else []
    steers = list(runtime._steer_messages)
    if inbox is not None and steers != [item.message for item in pending]:
        raise ConversationStopRequested('steer_attachment_checkpoint_mismatch')
    if steers:
        # Project the whole ordered batch before touching Actor state. A failed
        # attachment must not turn its message into a delivered text-only order.
        staged = copy.copy(prepared)
        staged.messages = list(prepared.messages)
        # The transfer already copied the user turn into messages. Consume
        # its receipt for replay, without appending it after a newer update.
        from services.task_execution.user_changes import followup_event
        receipt = followup_event(runtime.checkpoint_base, inbox.items, runtime.task_id) if pending else None
        for index, message in enumerate(steers):
            if receipt and pending[index].event_id == receipt:
                continue
            _inject_steer_messages(staged.messages, [message], prepared=staged)
            if not pending or not pending[index].attachments:
                continue
            from types import SimpleNamespace
            from services.task_execution.steer_attachments import project
            context = prepared.execution_context
            if context.context_scope != 'user' or context.execution_mode != 'interactive':
                raise ConversationStopRequested('steer_attachment_scope_mismatch')
            owner = SimpleNamespace(user_id=context.actor_user_id, workspace_user_id=context.workspace_owner_id,
                org_id=context.org_id, conversation_id=context.conversation_id, context_scope=context.context_scope)
            notice, images = await asyncio.to_thread(project, owner, pending[index].attachments,
                visual_budget=content_tools.visual_budget_remaining(staged.messages))
            text = message + notice
            staged.messages[-1]['content'] = [{'type': 'text', 'text': text}, *images] if images else text

        if runtime.task_user_changes is not inbox or runtime._steer_messages != steers:
            raise ConversationStopRequested('steer_attachment_checkpoint_mismatch')
        cancellation = getattr(runtime, 'cancellation_event', None)
        if cancellation is not None and cancellation.is_set():
            raise ConversationStopRequested('steer_delivery_cancelled')
        trial = copy.copy(runtime)
        trial.consume_steer_messages()
        refresh(trial)
        # No await between installing the complete batch and acknowledging it.
        prepared.messages[:] = staged.messages
        for field in ('empty_output_retried', 'knowledge_steer_pending', 'knowledge_pending_directives'):
            if hasattr(staged, field):
                setattr(prepared, field, getattr(staged, field))
        runtime.consume_steer_messages()
        if inbox is None and guard:
            # Legacy steers have no inbox revision. Discard the previous
            # observation before checkpointing the newly delivered input.
            guard.reset()
        if getattr(runtime, 'chat_input_facts', None):
            runtime.chat_input_facts = trial.chat_input_facts
    else:
        refresh(runtime)
    workflow = getattr(prepared, 'ecom_workflow', None)
    if workflow is not None and hasattr(workflow, 'refresh_action'):
        value = getattr(workflow, 'value', None)
        if not getattr(runtime, 'chat_input_facts', None) or getattr(value, 'kind', None) == 'main_images':
            await workflow.refresh_action()


def _inject_steer_messages(
    messages: list[dict[str, Any]],
    steer_messages: list[str],
    *, prepared=None,
) -> None:
    if prepared is not None and any(steer_messages):
        prepared.empty_output_retried = False
        messages[:] = [m for m in messages if not _is_empty_notice(m)]
        prepared.knowledge_steer_pending = True
        prepared.knowledge_pending_directives = [
            *getattr(prepared, 'knowledge_pending_directives', []),
            *(message for message in steer_messages if message),
        ]
    for message in steer_messages:
        if message:
            messages.append({"role": "user", "content": message})


async def _refresh_knowledge_after_steer(handler, request, prepared):
    if not getattr(prepared, 'knowledge_steer_pending', False):
        return
    # Only authenticated runtime directives change the question. Attachment
    # locators, preferences and other rendered packets are not directives.
    directives = getattr(prepared, 'knowledge_pending_directives', [])
    question = directives[-1] if directives else ''
    prepared.knowledge_question = question or getattr(prepared, 'text_content', '')
    if getattr(prepared, 'knowledge_input_facts', None) is not None:
        from dataclasses import replace
        prepared.knowledge_input_facts = replace(prepared.knowledge_input_facts,
            question=prepared.knowledge_question, changed=True)
    candidates = getattr(prepared, 'knowledge_candidates', None)
    if candidates is not None:
        await candidates.close()
        prepared.knowledge_candidates = None
        if getattr(handler, '_knowledge_candidates', None) is candidates:
            handler._knowledge_candidates = None
    # Actual bound knowledge remains bound. A new directive alone never creates
    # a default audit guard or starts an automatic knowledge tool chain.
    if getattr(prepared, 'knowledge_answer_plan', None):
        from services.knowledge_workspace.answer_plan import invalidate_for_steer
        invalidate_for_steer(prepared, handler._knowledge_run)
    prepared.knowledge_steer_pending = False
    prepared.knowledge_pending_directives = []
