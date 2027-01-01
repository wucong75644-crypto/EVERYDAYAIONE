"""Chat 工具轮次的结构编排、结果回填与上下文收尾。"""

from __future__ import annotations

import asyncio
import json
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Collection

from loguru import logger

from schemas.multimodal import FileReadResult
from schemas.websocket import (
    build_content_block_add,
    build_message_chunk,
    build_tool_call,
)
from services.handlers.chat.stream_session import StreamDelivery
from services.handlers.chat_generate_mixin import unpack_tool_result
from services.handlers.emit_payloads import build_block_from_payload


async def current_tool_context(handler, prepared, registry):
    """Overlay fresh facts without writing temporary denials back to the host."""
    from dataclasses import replace
    from services.tools.runtime_context import prepare_initial_context

    host = prepared.execution_context
    if host is None or host.execution_mode != "interactive":
        return host
    host = replace(host, permission_mode=prepared.permission.mode.value)
    return await prepare_initial_context(handler, host, registry=registry)


def visible_schemas(registry, execution_context, permission, org_id, core_tools, discovered_names):
    """Resolve the host offer without appending model reminders."""
    from dataclasses import replace
    from services.tools import ToolPolicy, LegacyAdvertisement, build_legacy_catalog
    if execution_context is None:
        from services.tools.runtime_context import catalog_context
        execution_context = catalog_context(org_id, permission.mode.value)
    context = replace(execution_context, permission_mode=permission.mode.value)
    registry = registry or build_legacy_catalog()
    initial_names = None if core_tools is None else (
        tool if isinstance(tool, str) else tool["function"]["name"] for tool in core_tools
    )
    current_tools = registry.resolve(
        context, policy=ToolPolicy(registry),
        advertisement=LegacyAdvertisement(initial_names, registry=registry),
        discovered_names=discovered_names,
    ).advertised_schemas()

    return current_tools


def prepare_tool_turn(
    *,
    core_tools: list[str] | list[dict[str, Any]] | None,
    discovered_names: set[str],
    org_id: str | None,
    turn: int,
    messages: list[dict[str, Any]],
    tool_context: Any,
    permission: Any,
    execution_context: Any = None,
    registry=None,
) -> list[dict[str, Any]]:
    """构建本轮工具列表并追加退出附件与权限提醒。

    工具状态随结果一次性追加；此处不能重写已发送的历史前缀。
    """
    current_tools = visible_schemas(registry, execution_context, permission, org_id, core_tools, discovered_names)
    if permission.need_exit_attachment:
        messages.append(
            {
                "role": "system",
                "content": permission.consume_exit_attachment(),
            }
        )
    if turn > 0:
        reminder = permission.get_reminder(turn)
        if reminder:
            messages.append({"role": "system", "content": reminder})
    return current_tools


async def begin_tool_calls(
    *,
    completed_calls: list[dict[str, Any]],
    turn_text: str,
    turn: int,
    messages: list[dict[str, Any]],
    content_blocks: list[dict[str, Any]],
    delivery: StreamDelivery,
    websocket: Any,
    save_blocks: Callable[[str, list[dict[str, Any]]], Awaitable[None]],
) -> dict[str, float]:
    """追加 assistant tool_calls，推送调用事件并创建 running tool_step。"""
    messages.append(
        {
            "role": "assistant",
            "content": turn_text or None,
            "tool_calls": [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": call["arguments"],
                    },
                }
                for call in completed_calls
            ],
        }
    )
    await websocket.send_to_task_or_user(
        delivery.task_id,
        delivery.user_id,
        build_tool_call(
            task_id=delivery.task_id,
            conversation_id=delivery.conversation_id,
            message_id=delivery.message_id,
            tool_calls=[
                {"name": call["name"], "id": call["id"]}
                for call in completed_calls
            ],
            turn=turn + 1,
        ),
        org_id=delivery.org_id,
    )

    start_times: dict[str, float] = {}
    for call in completed_calls:
        block = build_running_step(call)
        content_blocks.append(block)
        start_times[call["id"]] = time.monotonic()
        try:
            await websocket.send_to_task_or_user(
                delivery.task_id,
                delivery.user_id,
                build_content_block_add(
                    task_id=delivery.task_id,
                    conversation_id=delivery.conversation_id,
                    message_id=delivery.message_id,
                    block=block,
                ),
                org_id=delivery.org_id,
            )
        except Exception as error:
            logger.warning(
                f"tool_step push failed | tc={call['id']} | {error}"
            )
    asyncio.create_task(save_blocks(delivery.task_id, content_blocks))
    return start_times


_start_updates = ContextVar("chat_start_updates", default=None)


async def wait_for_start_update(call_id):
    updates = _start_updates.get()
    if updates and call_id in updates:
        await updates[call_id]


async def with_start_feedback(execution, blocks, sink):
    """Serialize actual starts before terminal updates, including parallel calls."""
    from services.tools.dispatcher import observe_dispatch_start

    pending = {b['tool_call_id']: b for b in blocks if b.get('type') == 'tool_step'
               and b.get('status') == 'running' and b.get('execution_status') == 'not_started'}
    updates = {}
    token = _start_updates.set(updates)
    lock = asyncio.Lock()

    async def publish(step):
        async with lock:
            try:
                await sink.on_block_update(step)
            except Exception:
                logger.exception("Tool start notification failed")

    def started(call_id):
        block = pending.pop(call_id, None)
        if block is not None:
            block.pop('execution_status')
            updates[call_id] = asyncio.create_task(publish(dict(block)))

    try:
        with observe_dispatch_start(started):
            return await execution
    finally:
        _start_updates.reset(token)
        pending.clear()
        if updates:
            await asyncio.gather(*updates.values())


def build_running_step(call: dict[str, Any]) -> dict[str, Any]:
    block: dict[str, Any] = {
        "type": "tool_step",
        "tool_name": call["name"],
        "tool_call_id": call["id"],
        "status": "running",
        "execution_status": "not_started",
    }
    raw_arguments = call.get("arguments", "")
    if raw_arguments:
        block["input"] = raw_arguments
    if call["name"] == "code_execute":
        try:
            code = json.loads(raw_arguments or "{}").get("code", "")
            if code:
                block["code"] = code
        except (TypeError, ValueError):
            pass
    return block


def call_order(calls):
    """Freeze identity before dispatch. A repeated ID cannot select a receipt."""
    expected = {}
    for call in calls:
        key = call["id"]
        if not isinstance(key, str) or not key.strip() or key in expected:
            raise ValueError("Missing or duplicate tool call ID")
        expected[key] = call["name"]
    return expected


def ordered_receipts(expected, rows):
    """Pair by the original call, independent of completion and rejection order."""
    indexed = {}
    for row in rows:
        call = row[0]
        key = call["id"]
        if key in indexed or key not in expected or call["name"] != expected[key]:
            raise ValueError("Unmatched tool receipt")
        indexed[key] = row
    if indexed.keys() != expected.keys():
        raise ValueError("Incomplete tool receipts")
    return [indexed[key] for key in expected]


def undispatched_facts():
    return dict(dispatch='not_started', business_status='not_started',
                submission_state='not_dispatched', coverage='unknown')


def mark_undispatched(block, detail=None):
    """For host-owned refusals only. Never derive dispatch facts from prose."""
    from .tool_argument_repairs import INVALID, EXHAUSTED
    block.update(status='error', execution_status='not_started', business_facts=undispatched_facts())
    if detail and detail.get('code') in (INVALID, EXHAUSTED) and not detail.get('original_code'):
        block['error_category'] = 'arguments'


def apply_tool_results(
    *,
    tool_results: list[tuple[Any, Any, bool, str]],
    messages: list[dict[str, Any]],
    content_blocks: list[dict[str, Any]],
    start_times: dict[str, float],
    tool_context: Any,
    recorded_tool_call_ids: Collection[str] = (),
    undispatched_tool_call_ids: Collection[str] = (),
    delivery_providers: Collection[str] = (),
    image_sources=None,
) -> list[str]:
    """把工具结果写回模型消息和 tool_step，返回待注入的图片 URL。"""
    image_urls: list[str] = []
    from services.tools.result import ToolResult
    from services.tools.argument_validation import ToolArgumentValidationError
    from services.agent.agent_result import AgentResult
    from services.tools.resource_access import workspace_result
    from services.handlers.chat.content_tools import video_receipt_kind
    from services.handlers.tool_loop_context import append_context_metadata
    from services.handlers.tool_digest import execution_status, record_attempt, step_state

    tool_context.update_from_batch(tool_results)
    for call, result, is_error, display_text in tool_results:
        previous = len(image_urls)
        if isinstance(result, ToolResult):
            image_urls.extend(block["image_url"]["url"] for block in result.model_image_blocks)
        elif (
            isinstance(result, FileReadResult)
            and result.type == "image"
            and result.image_url
        ):
            image_urls.append(result.image_url)
        raw = result.raw if isinstance(result, ToolResult) else result
        from services.agent.file_listing_archive import archive_field
        from services.file_resources import result_sources
        sources = result_sources(raw)
        if isinstance(raw, FileReadResult) and (raw._resource_ref or workspace_result(call['name'])):
            sources = {'list': [raw._resource_ref]}
            if image_sources is not None:
                for index in range(previous, len(image_urls)):
                    image_sources[index] = (call['id'], raw._resource_ref)
        if is_error:
            sources = None
        elif workspace_result(call['name']) and not sources:
            sources = {}
        # An error line or stdout without a path can contain workspace data too.
        if call['name'] == 'code_execute' and isinstance(raw, AgentResult):
            sources = {'kernel_workspace': True, 'sources': sources}
        facts = result.business_facts() if isinstance(result, (ToolResult, AgentResult)) else None
        undispatched = call["id"] in recorded_tool_call_ids or call["id"] in undispatched_tool_call_ids
        if undispatched:
            facts = undispatched_facts()
        if call["id"] in recorded_tool_call_ids:
            # The argument validator already appended this receipt. Keep the
            # same host dispatch evidence on the message and its step.
            if call["name"] == "code_execute":
                for message in reversed(messages):
                    if message.get("role") == "tool" and message.get("tool_call_id") == call["id"]:
                        message["_business_facts"] = facts
                        break
        else:
            content = unpack_tool_result(result)
            receipt = video_receipt_kind(result) if call['name'] == 'generate_video' and not is_error else None
            if receipt:
                fact = ('本轮首次提交并获得新受理回执，正在生成。' if receipt == 'new'
                        else '本轮返回已有任务的受理回执，没有新建视频任务。')
                content = append_context_metadata(content, fact)
            messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": content,
                **archive_field(call["name"], raw),
                **({"_business_facts": facts} if facts else {}),
                **({'_workspace_sources': sources} if sources is not None else {}),
            })
        closed = _complete_tool_step(
            content_blocks,
            call["id"],
            is_error,
            display_text,
            start_times.get(call["id"]),
            sources=sources, business_facts=facts,
            # Pre-dispatch repairs already have a host rejection and return plain
            # text. They must not lose that fact when the batch is finalized.
            not_started=(undispatched or isinstance(result, ToolArgumentValidationError) or
                         isinstance(result, ToolResult) and result.execution.status == "not_started"),
            refinement=execution_status(result) if isinstance(result, ToolResult) else None,
            artifacts=(result.artifacts if call['name'] in delivery_providers and isinstance(result, ToolResult)
                       and result.kind == 'agent' and result.status == 'success'
                       and result.outcome == 'succeeded' and not result.execution.cancelled else None),
        )
        if closed and not is_error and call["id"] not in recorded_tool_call_ids:
            from services.tools.mcp_resource import result_files
            if files := result_files(result):
                closed["result_files"] = files
        if closed and is_error:
            if isinstance(result, ToolResult) and result.error and result.error.category != "tool":
                closed["error_category"] = result.error.category
            elif isinstance(result, ToolArgumentValidationError):
                closed["error_category"] = "arguments"
        if closed and facts:
            record_attempt(messages, tool_context, call, step_state(closed))
    if tool_results:
        message = messages[-1]
        message["content"] = append_context_metadata(
            message["content"], tool_context.build_context_prompt(),
        )
    return image_urls


def _complete_tool_step(
    blocks: list[dict[str, Any]],
    call_id: str,
    is_error: bool,
    output: str,
    started_at: float | None,
    *, artifacts=None, sources=None, not_started=False, refinement=None, business_facts=None,
) -> dict | None:
    elapsed_ms = (
        int((time.monotonic() - started_at) * 1000)
        if started_at else 0
    )
    for block in reversed(blocks):
        if (
            block.get("type") == "tool_step"
            and block.get("tool_call_id") == call_id
        ):
            if business_facts:
                block["business_facts"] = business_facts
            block["status"] = "error" if is_error else "completed"
            block.pop("execution_status", None)
            # Persist refinements with the step itself. A summary can be omitted,
            # truncated, or rebuilt after a checkpoint without this live result.
            if refinement or not_started:
                block["execution_status"] = refinement or 'not_started'
            if not_started or refinement == "not_started":
                block.pop("input", None)
                block.pop("code", None)
            block["elapsed_ms"] = elapsed_ms
            block["output"] = output
            if sources is not None:
                block["_workspace_sources"] = sources
            if not is_error and artifacts is not None:
                # file_ref may be internal staging data. Only emitted outputs
                # belong to this call's public delivery protocol.
                block['emitted_kinds'] = sorted({p['kind'] for p in artifacts.emit_payloads or ()
                    if isinstance(p, dict) and isinstance(p.get('kind'), str)})
            return block


def append_tool_images(
    messages: list[dict[str, Any]],
    image_urls: list[str],
    *, references: list[dict[str, Any]] | None = None, image_sources=None,
) -> None:
    if not image_urls:
        return
    parts: list[dict[str, Any]] = [
        {"type": "text", "text": "[系统：以下是工具返回的图片]"}
    ]
    parts.extend(
        {
            "type": "image_url",
            "image_url": {"url": image_url},
        }
        for image_url in image_urls
    )
    for index, source in (image_sources or {}).items():
        parts[index + 1]['_workspace_image'] = list(source)
    message = {"role": "user", "content": parts}
    if references:
        from services.task_execution.image_visual_input import SOURCES
        message[SOURCES] = [{'reference': reference, 'url': url} for reference, url in zip(references, image_urls)]
    messages.append(message)


async def push_emit_payloads(
    *,
    payloads: list[dict[str, Any]],
    content_blocks: list[dict[str, Any]],
    delivery: StreamDelivery,
    websocket: Any,
    save_blocks: Callable[[str, list[dict[str, Any]]], Awaitable[None]],
) -> None:
    if not payloads:
        return
    for payload in payloads:
        block = build_block_from_payload(payload)
        if not block:
            continue
        content_blocks.append(block)
        await websocket.send_to_task_or_user(
            delivery.task_id,
            delivery.user_id,
            build_content_block_add(
                task_id=delivery.task_id,
                conversation_id=delivery.conversation_id,
                message_id=delivery.message_id,
                block=block,
            ),
            org_id=delivery.org_id,
        )
    asyncio.create_task(save_blocks(delivery.task_id, content_blocks))
    logger.info(
        f"Emit payloads pushed | count={len(payloads)} | "
        f"kinds={[payload.get('kind') for payload in payloads]} | "
        f"task={delivery.task_id}"
    )


async def push_form_block(
    *,
    form: dict[str, Any] | None,
    content_blocks: list[dict[str, Any]],
    delivery: StreamDelivery,
    websocket: Any,
    save_blocks: Callable[[str, list[dict[str, Any]]], Awaitable[None]],
) -> str:
    if not form:
        return ""
    content_blocks.append(form)
    await websocket.send_to_task_or_user(
        delivery.task_id,
        delivery.user_id,
        build_content_block_add(
            task_id=delivery.task_id,
            conversation_id=delivery.conversation_id,
            message_id=delivery.message_id,
            block=form,
        ),
        org_id=delivery.org_id,
    )
    hint = "请在上方表单中确认信息后点击提交。"
    await websocket.send_to_task_or_user(
        delivery.task_id,
        delivery.user_id,
        build_message_chunk(
            task_id=delivery.task_id,
            conversation_id=delivery.conversation_id,
            message_id=delivery.message_id,
            chunk=hint,
        ),
        org_id=delivery.org_id,
    )
    asyncio.create_task(save_blocks(delivery.task_id, content_blocks))
    logger.info(f"FormBlock pushed + persisted | task={delivery.task_id}")
    return hint


async def compact_tool_context(
    *,
    messages: list[dict[str, Any]],
    conversation_source: str,
    turn: int,
    context_window: int | None = None,
    summary_scope=None,
) -> None:
    """按 Web/企微既有预算压缩已完成工具轮次。"""
    from core.config import get_settings
    from services.handlers.context_compressor import (
        compact_loop_with_summary,
        compact_stale_by_user_turns,
        compact_stale_tool_results,
        enforce_history_budget_sync,
        enforce_tool_budget,
    )

    settings = get_settings()
    if conversation_source == "wecom":
        compact_stale_tool_results(
            messages,
            settings.context_tool_keep_turns,
        )
        enforce_tool_budget(messages, settings.context_tool_token_budget)
        enforce_history_budget_sync(
            messages,
            settings.context_history_token_budget,
        )
        if turn >= 3:
            await compact_loop_with_summary(
                messages,
                settings.context_max_tokens,
                settings.context_loop_summary_trigger, summary_scope=summary_scope,
            )
        return

    compact_stale_by_user_turns(
        messages,
        keep_user_turns=settings.context_web_keep_user_turns,
        capacity_trigger=settings.context_web_compact_trigger,
        max_tokens=min(settings.context_web_max_tokens, context_window or settings.context_web_max_tokens),
    )
    enforce_tool_budget(messages, settings.context_web_tool_token_budget)
    enforce_history_budget_sync(
        messages,
        settings.context_web_history_token_budget,
    )
    if turn >= 3:
        await compact_loop_with_summary(
            messages,
            min(settings.context_web_max_tokens, context_window or settings.context_web_max_tokens),
            settings.context_web_compact_trigger, summary_scope=summary_scope, website=True,
        )
    from services.handlers.context_compressor.archive import archive_long_tool_run
    archive_long_tool_run(
        messages, min(settings.context_web_max_tokens, context_window or settings.context_web_max_tokens),
        settings.context_web_compact_trigger,
    )


def control_operation(name):
    from services.task_execution.direct_loop import READ_CONTROLS
    from services.task_execution.controller import CONTROL_INPUTS
    from . import content_tools

    if name in READ_CONTROLS or name in (content_tools.READ, content_tools.LIST_IMAGES):
        return 'read'
    if name in CONTROL_INPUTS:
        return 'proposal'
    return None


def request_rejections(calls, context, *, registry=None, reads=None, proposal=None):
    """Check only the user boundary before reference binding or any read/reuse."""
    from services.tools.action_rules import resolve_action
    from services.tools.argument_validation import decode_tool_arguments
    from services.task_execution.direct_loop import plan_siblings
    from services.tools import ToolCall, ToolPolicy, ToolResult, build_legacy_catalog

    registry = registry or build_legacy_catalog()
    policy = ToolPolicy(registry)
    denied = {}
    for item in plan_siblings(calls):
        name = item['name']
        spec = registry.get(name)
        derived_effects = ()
        restricted = False
        if spec is not None:
            operation = spec.policy_rules.operation
            if policy.requires_read_action_check(spec, context):
                try:
                    args = decode_tool_arguments(item.get('arguments'), proposal=proposal, call=item)
                except (ValueError, TypeError, RecursionError):
                    continue  # The existing argument parser owns malformed calls.
                facts = resolve_action(spec, args, context=context)
                operation = facts.operation
                restricted = facts.denied_reason == 'request_action_restricted'
                derived_effects = facts.derived_effects
                if not derived_effects and reads is not None and operation == 'read' and not facts.denied_reason:
                    reads[item['id']] = (item.get('arguments'), ToolCall(item['id'], name, args))
        else:
            operation = control_operation(name)
            if operation is None:
                continue
        if not restricted and policy.allows_request_action(
                context.action_limit, operation, spec=spec, derived_effects=derived_effects):
            continue
        call = ToolCall(item['id'], name, {})
        decision = policy.request_denial(spec, operation, derived_effects=derived_effects)
        result = ToolResult.not_executed(call=call, context=context, decision=decision)
        denied[item['id']] = (item, result, True, result.public_failure())
    return denied


def public_tool_step(name):
    """Internal controls have their own presentation, including on early denial."""
    from services.skills.runtime import SKILL_CONTROL_TOOLS
    from services.task_execution import content_objects
    from services.task_execution.model_directed import RETIRED_IMAGE_SAVE
    from . import content_tools

    return (name not in SKILL_CONTROL_TOOLS and name not in content_tools.CONTROLS
            and name not in {RETIRED_IMAGE_SAVE, content_objects.SAVE, "get_conversation_context"})


def _denial_groups(runtime, request, scope, offer, blocks, steps):
    """Checkpoint only presentation identities, never payloads or a reusable grant."""
    from services.task_execution.request_window import input_revision
    from services.task_execution.reducer import digest
    from services.tools.spec import thaw
    from services.task_execution.request_resolution import binding

    target = (binding(runtime) or {}).get('target')
    fence = digest([input_revision(runtime, request), target, scope.action_limit, scope.permission_mode,
                    sorted(scope.authorized_tool_names) if scope.authorized_tool_names is not None else None,
                    thaw(scope.authorization_snapshot), thaw(scope.feature_flags), thaw(scope.resource_versions),
                    scope.actor_user_id, scope.org_id, scope.workspace_owner_id, scope.context_scope,
                    thaw(scope.resource_access), thaw(scope.resource_manifest), sorted(offer.functions)])
    state = runtime.checkpoint_base.get('_request_denials', {})
    def boundary(anchors):
        return digest([(b.get('tool_call_id'), b.get('status')) for b in blocks
                       if b.get('type') not in ('text', 'thinking') and b.get('tool_call_id') not in anchors])

    if state.get('fence') == fence:
        groups = state['groups']
        anchors = {ids[0] for ids in groups.values()}
        # A completed sibling, different outcome or old/missing block ends the series.
        if (all(steps.get(k, {}).get('status') == 'error' for k in anchors)
                and boundary(anchors) == state['boundary']):
            return groups
    state = {'boundary': boundary(set()), 'fence': fence, 'groups': {}}
    runtime.checkpoint_base['_request_denials'] = state
    return state['groups']


async def publish_request_denials(denied, *, prepared, handler, runtime, request, blocks, sink, registry, offer, proposal=None):
    """Keep one model receipt per call. Only the public view folds repeated non-starts."""
    from dataclasses import replace
    from services.tools import ToolPolicy
    from services.tools.argument_validation import batch_fingerprint
    from services.tools.spec import Exposure

    steps = {b['tool_call_id']: b for b in blocks if b.get('type') == 'tool_step'}
    # Never overwrite a real terminal outcome with an unstarted attempt.
    changed = {k: b for k, b in steps.items() if k in denied and b.get('status') == 'running'}
    for block in changed.values():
        block.pop('input', None)
        block.pop('code', None)
    apply_tool_results(tool_results=list(denied.values()), messages=prepared.messages,
                       content_blocks=list(changed.values()), start_times={}, tool_context=prepared.tool_context)

    missing = [row for key, row in denied.items() if key not in steps and public_tool_step(row[0]['name'])
               and (spec := registry.get(row[0]['name'])) and spec.exposure is Exposure.PUBLIC]
    scope = None
    if missing and offer and offer.functions:
        # Check name visibility independently of the restriction being explained.
        # This local view never enters discovery, sampling or execution.
        scope = await current_tool_context(handler, prepared, registry)
        visibility = replace(scope, action_limit=None)
        policy = ToolPolicy(registry)
        groups = _denial_groups(runtime, request, scope, offer, blocks, steps) if runtime is not None else {}
        visible = {name for name in {row[0]['name'] for row in missing}
                   if (not offer.target or name == offer.target)
                   and registry.check_access(name, visibility, policy=policy).allowed}
        for call, result, _, output in missing:
            name, key = call['name'], call['id']
            if name not in visible:
                continue
            # Different actions of a mixed tool cannot share one denial.
            rules = registry.require(name).policy_rules
            action = batch_fingerprint([call], proposal=proposal) if rules.action_rule or rules.optional_effects else name
            ids = groups.setdefault(f'{action}:{result.decision.operation}:{result.error.kind}', [])
            if key in ids:
                continue
            ids.append(key)
            anchor = ids[0]
            if anchor not in steps:
                steps[anchor] = {'type': 'tool_step', 'tool_name': name, 'tool_call_id': anchor, 'status': 'error'}
                blocks.append(steps[anchor])
            block = steps[anchor]
            # A folded denial has no single source receipt. Per-call IDs remain
            # on the individual model results, never on this shared summary.
            mark_undispatched(block)
            if result.error.category != 'tool':
                block['error_category'] = result.error.category
            block['output'] = output if len(ids) == 1 else f'{output}（共 {len(ids)} 次请求，均未执行）'
            changed[anchor] = block
    for block in changed.values():
        await sink.on_block_update(block)
    return scope
