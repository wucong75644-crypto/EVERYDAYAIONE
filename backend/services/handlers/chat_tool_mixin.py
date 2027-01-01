"""
ChatHandler 工具执行 Mixin

将工具调用的安全检查、分批并行/串行执行、错误处理等逻辑
从 ChatHandler 主文件中拆分出来，保持单一职责。
"""

import asyncio
import json
from typing import Any, Dict, List, Optional

from loguru import logger
from services.conversation_state import ConversationPauseRequested, ConversationStopRequested

from schemas.websocket import (
    build_tool_result,
    build_tool_confirm_request,
    build_content_block_add,
)
from services.websocket_manager import ws_manager
from services.handlers.chat_tool_helpers import (
    accumulate_tool_call_delta,
    partition_tool_calls as _partition_tool_calls,
)
from services.handlers.chat_tool_result_mixin import (
    ChatToolResultMixin,
    ToolResultContext,
)


def _sync_serial_commit(executor, runtime, bootstrap, task_id):
    """Advance only between batches, never under an in-flight parallel reader."""
    old = executor._task_execution_state
    current = getattr(runtime, "task_execution_state", None)
    if current is old:
        return
    origin = old if old is not None else bootstrap
    if (origin is None or current is None or str(runtime.task_id) != str(task_id)
            or current.revision != getattr(runtime, "committed_task_execution_revision", None)
            or current.root_task_id != (old.root_task_id if old is not None else bootstrap.task_id)
            or current.source_message_ids != (old.source_message_ids if old is not None else (bootstrap.input_message_id,))
            or current.requirements_revision != (old.requirements_revision if old is not None else 0)
            or (old is not None and current.revision <= old.revision)
            or any(getattr(current, key) != getattr(origin, key) for key in (
                "conversation_id", "actor_user_id", "org_id", "branch_id", "execution_identity"))):
        raise ConversationStopRequested("task_operation_revision_changed")
    if executor.check_input is not None:
        executor.check_input()
    executor._task_execution_state = current


def _collect_interactive_agent_payloads(
    tool_name: str,
    result: Any,
) -> list[Dict[str, Any]]:
    """收集交互式展示产物，但不把 ERP 数据表当成第二个展示出口。

    ERPAgent 的 TABLE 是给主模型使用的数据契约；交互式 Web/Actor
    仍展示模型最终文本。文件、图片等显式产物继续沿用统一 emit 协议。
    定时任务不经过此函数，仍使用 ToolLoopExecutor 的统一收集路径。
    """
    from services.handlers.emit_payloads import collect_agent_result_payloads

    raw_payloads = getattr(result, "emit_payloads", None)
    if tool_name == "erp_agent":
        return [
            payload
            for payload in (raw_payloads or [])
            if isinstance(payload, dict) and payload.get("kind") != "table"
        ]
    return collect_agent_result_payloads(result)


class ChatToolMixin(ChatToolResultMixin):
    """工具执行 Mixin：安全检查 + 并行/串行分批 + 错误回传"""

    async def _execute_tool_calls(
        self,
        tool_calls: List[Dict[str, Any]],
        task_id: str,
        conversation_id: str,
        message_id: str,
        user_id: str,
        turn: int,
        messages: Optional[List[Dict[str, Any]]] = None,
        budget=None,
        cancellation_event: asyncio.Event | None = None,
        permission_mode: str = "auto",
        agent_domain: str = "general",
        authorized_tool_names: frozenset[str] | None = None,
        image_skill_snapshot: tuple = (),
        image_composition: dict | None = None,
        image_binding_writer=None,
        ecom_workflow_bound=False,
        task_image_operations=None,
        recovery_only=False,
        prepared_inline_ids=frozenset(),
        chat_source_bindings=None,
        action_limit=None,
        proposal_arguments=None,
        sampled_catalog=None,
    ) -> List[tuple]:
        """执行工具调用：安全检查 → 并行/串行分批 → 返回结果

        Args:
            messages: 当前对话 messages（传给 erp_agent 做上下文筛选）
            budget: ExecutionBudget 实例（约束 sandbox 超时）

        Returns:
            List of (tool_call_dict, result, is_error, display_text)
        """
        from services.tools import ToolCall
        from services.tool_executor import ToolExecutor

        # request_ctx 由入口（HTTP/WS/企微）注入到 handler，全链路不可变
        _request_ctx = getattr(self, "request_ctx", None)
        if _request_ctx is None:
            # 防御性 fallback（不应该走到这里，说明入口未注入）
            from utils.time_context import RequestContext
            _request_ctx = RequestContext.build(
                user_id=user_id, org_id=self.org_id,
                request_id=conversation_id or "",
            )
            logger.warning("request_ctx fallback in _execute_tool_calls — entry point should inject it")

        scope = getattr(self, "execution_scope", None)
        executor_kwargs = dict(
            db=self.db, user_id=user_id,
            conversation_id=conversation_id, org_id=self.org_id,
            request_ctx=_request_ctx,
            workspace_user_id=getattr(self, "_workspace_user_id", user_id),
            resource_manifest=getattr(self, "_resource_manifest", None),
            web_link_refs=getattr(self, "_web_link_refs", None),
            knowledge_run=getattr(self, "_knowledge_run", None),
            resource_manifest_loader=getattr(self, "_tool_resource_manifest_loader", None),
            resource_access_boundary=getattr(self, "_resource_access_boundary", None),
            execution_budget=budget,
            cancellation_event=cancellation_event,
            permission_mode=permission_mode, agent_domain=agent_domain, task_id=task_id,
            context_scope=getattr(scope, "context_scope", "user"),
            personal_context_allowed=getattr(self, "_personal_context_allowed", True),
            execution_scope=scope, channel_scope_id=getattr(scope, "channel_scope_id", None),
            tool_entrypoint="model",
            allowed_tool_names=authorized_tool_names,
            image_execution_token=getattr(self, "_actor_execution_token", None),
            image_skill_snapshot=image_skill_snapshot,
            image_composition=image_composition,
            image_binding_writer=image_binding_writer,
            tool_confirmer=lambda call, ctx, decision: ChatToolMixin._confirm_tool_call(
                self, call, ctx, decision, message_id, spec=executor.tool_runtime.registry.get(call.name),
            ),
        )
        # Request-local coordinator; never stored on a shared tool registry.
        executor_scope = (task_id, conversation_id, user_id, self.org_id)
        executor = getattr(self, "_tool_executor", None)
        knowledge_candidates = getattr(self, '_knowledge_candidates', None)
        if getattr(self, "_tool_executor_scope", None) != executor_scope or executor is None:
            executor = ToolExecutor(**executor_kwargs)
            self._tool_executor, self._tool_executor_scope = executor, executor_scope
        else:
            # Same request service across model rounds; refresh only trusted
            # round facts, retaining consumed IDs and scoped confirmations.
            for key, value in executor_kwargs.items():
                setattr(executor, key, value)
        from services.task_execution.request_window import input_guard
        selected = getattr(self, '_skill_draft_source', None)
        executor.skill_draft_source = selected[1] if isinstance(selected, tuple) and selected[0] == task_id else None
        executor.ecom_workflow_bound = ecom_workflow_bound
        executor.action_limit = action_limit
        runtime = getattr(self, "_actor_runtime", None)
        bootstrap = getattr(runtime, "task_bootstrap", None)
        executor.check_input = input_guard(runtime)
        executor._current_workspace_boundary = lambda: getattr(self, "_resource_access_boundary", None)
        executor.knowledge_candidates = knowledge_candidates
        executor._chat_input_facts = getattr(getattr(self, '_actor_runtime', None), 'chat_input_facts', None)
        executor._task_image_operations = task_image_operations
        executor._task_execution_state = getattr(runtime, "task_execution_state", None)
        executor._task_user_changes = getattr(getattr(self,'_actor_runtime',None),'task_user_changes',None)
        executor._task_recovery_ids = frozenset(
            call['id'] for call in tool_calls if recovery_only and call['id'] not in prepared_inline_ids
        )
        executor._chat_source_bindings = chat_source_bindings or {}
        if sampled_catalog is not None:
            from .chat import turn_catalog
            executor.tool_runtime.bind_catalog(turn_catalog.for_execution(sampled_catalog),
                                               after_wait=turn_catalog.after_wait)
        executor.tool_runtime.context()  # clear any previous execution identity before restore
        if getattr(self, "_tool_selection_history_task_id", None) == task_id:
            executor.tool_runtime.resource_selections.restore(
                executor, getattr(self, "_tool_selection_history", ()),
            )
        # 每轮上下文
        executor._task_id = task_id
        executor._message_id = message_id
        executor._parent_messages = messages
        # 提取当前用户消息中的图片 URLs（供 image_agent 自动注入）
        executor._current_message_images = self._extract_user_image_urls(messages)
        results: List[tuple] = []

        # Scheduling and execution inspect independent copies of the same proposal.
        from services.tools.argument_validation import ProposalArguments, decode_tool_arguments
        from services.tools.model_contracts import REVIEWED_MODEL_TOOLS
        if proposal_arguments is None:
            proposal_arguments = ProposalArguments(tool_calls)
        originals = {}
        normalized = []
        for tc in tool_calls:
            try:
                if tc["id"] not in executor._task_recovery_ids and tc["name"] in REVIEWED_MODEL_TOOLS:
                    args = decode_tool_arguments(tc.get("arguments"), proposal=proposal_arguments, call=tc)
                else:
                    args = json.loads(tc["arguments"]) if tc.get("arguments") else {}
                normalized.append(ToolCall(tc["id"], tc["name"], args))
            except (TypeError, ValueError, RecursionError):
                normalized.append(ToolCall(tc["id"], tc["name"], {}))
            originals[id(normalized[-1])] = tc
        batches = executor.tool_runtime.batches(normalized, isolate_single_read=True)

        # Prepare independent image requests concurrently, but publish their
        # durable placeholders in model call order. Always release a failed
        # predecessor so a rejected image cannot strand the rest of the batch.
        image_predecessors = {}
        previous = None
        for tc in tool_calls:
            if tc["name"] == "generate_image":
                finished = asyncio.Event()
                image_predecessors[tc["id"]] = (previous, finished)
                previous = finished
        executor._image_acceptance_order = image_predecessors

        async def execute_call(tc):
            try:
                return await self._execute_single_tool(
                    tc, executor, task_id, conversation_id, message_id, user_id, turn, proposal_arguments,
                )
            finally:
                if tc["id"] in image_predecessors:
                    image_predecessors[tc["id"]][1].set()

        after_serial = False
        for use_tasks, calls in batches:
            # A serial operation may have published a new committed state.
            # Keep the original input guard and executor for the entire round.
            if after_serial and runtime is not None:
                if getattr(self, "_actor_runtime", None) is not runtime:
                    raise ConversationStopRequested("task_operation_revision_changed")
                _sync_serial_commit(executor, runtime, bootstrap, task_id)
            after_serial = not use_tasks
            batch = [originals[id(call)] for call in calls]
            if use_tasks:
                # 只读工具：并行执行
                tasks = [
                    execute_call(tc) for tc in batch
                ]
                from services.tools.runtime import run_parallel
                batch_results = await run_parallel(tasks)
                results.extend(batch_results)
            else:
                # 写操作：逐个执行（含安全检查）
                for tc in batch:
                    result = await execute_call(tc)
                    results.append(result)

        # ── AgentResult 处理:聚合 emit_payloads (沙盒 IO 统一协议) ──
        from services.tools.result import ToolResult
        for tc, result, _is_error, _display in results:
            if not isinstance(result, ToolResult) or result.kind != "agent":
                continue
            payloads = result.collect_payloads("chat")
            computation = tc["name"] in {"code_execute", "file_analyze"}
            display = _display if computation else result.display["text"]
            # Progress delivery awaited the transport. Recheck before enqueuing
            # files or images from a result whose scope may now have narrowed.
            if payloads and computation:
                from services.tools.resource_access import computation_view
                view = computation_view(executor.tool_runtime.context(tc["id"]), result.workspace_sources,
                                        kernel=tc["name"] == "code_execute",
                                        isolated=result.metadata.get("isolated_file_analysis") is True)
                if view.protected_output:
                    payloads = []
                    display = view.replacement
            logger.info(
                f"AgentResult emit_payloads check | tool={tc['name']} | "
                f"count={len(payloads)} | "
                f"kinds={[p.get('kind') for p in payloads]}"
            )
            if payloads:
                if not hasattr(self, "_pending_emit_payloads"):
                    self._pending_emit_payloads = []
                self._pending_emit_payloads.extend(payloads)
            # 展示文本(供 content_block_add 推送)
            self._last_erp_display_text = display
            self._last_erp_display_files = payloads
            # token 统计
            self._erp_agent_tokens = (
                getattr(self, "_erp_agent_tokens", 0) + result.chargeable_tokens
            )

        # 清理遗留 _pending_schemas(兼容 fetch_all_pages 等仍写入的场景)
        if executor._pending_schemas:
            executor._pending_schemas.clear()

        self._knowledge_run = executor.knowledge_run
        return results

    async def _execute_single_tool(
        self,
        tc: Dict[str, Any],
        executor: Any,
        task_id: str,
        conversation_id: str,
        message_id: str,
        user_id: str,
        turn: int,
        proposal_arguments=None,
    ) -> tuple:
        """校验单个工具调用，执行后委托结果分类器处理。"""
        import time
        from dataclasses import replace

        from services.task_execution.native_results import lifecycle_for
        from services.tools.model_contracts import REVIEWED_MODEL_TOOLS, ModelArgumentError, decode_model_arguments
        started_at = time.monotonic()
        args = {}
        result_ctx = ToolResultContext(
            task_id=task_id, conversation_id=conversation_id, message_id=message_id,
            user_id=user_id, tool_name=tc["name"], tool_call_id=tc["id"],
            turn=turn, args=args, elapsed_ms=0,
        )
        try:
            runtime = executor.tool_runtime
            recovery_only = tc['id'] in getattr(executor, '_task_recovery_ids', ())
            if (tc["name"] == "generate_image" and runtime.registry.get(tc["name"]) is not None
                    and runtime.context(tc["id"]).entrypoint == "model"):
                from services.tools.argument_validation import parse_model_image_arguments
                args = parse_model_image_arguments(runtime.registry.require(tc["name"]), tc.get("arguments"),
                                                   proposal=proposal_arguments, call=tc)
            else:
                args = decode_model_arguments(tc["name"], tc.get("arguments"),
                                              strict=not recovery_only and tc["name"] in REVIEWED_MODEL_TOOLS,
                                              proposal=proposal_arguments, call=tc)
            result_ctx = replace(result_ctx, args=args)
            lifecycle = (executor._task_image_operations.lifecycle(self, runtime.context(tc['id']), tc['id'],
                    recovery_only=recovery_only)
                if getattr(executor, '_task_image_operations', None) is not None
                and tc['id'] in executor._task_image_operations.bindings
                else lifecycle_for(
                    self,runtime.context(tc['id']),runtime.registry,tc['name'],
                    recovery_only=recovery_only))
            envelope = await runtime.execute(
                tc["name"], args, call_id=tc["id"],
                lifecycle=lifecycle,
            )
            actor_runtime=getattr(self,'_actor_runtime',None)
            from services.task_execution.model_directed import enabled as direct_enabled
            if direct_enabled(actor_runtime):
                if not hasattr(actor_runtime,'task_direct_results'):actor_runtime.task_direct_results={}
                actor_runtime.task_direct_results[tc['id']]=envelope
            from services.tools.mcp_audit import connector_facts
            if connector_facts(runtime.registry.get(tc["name"])) and envelope.decision.replay_requirement == "record_required":
                actor_runtime = getattr(self, "_actor_runtime", None)
                if actor_runtime is not None:
                    from services.tools.mcp_checkpoint import remember_invocation
                    remember_invocation(actor_runtime, envelope)
            result = envelope
        except asyncio.CancelledError:
            raise
        except ConversationPauseRequested:
            raise
        except Exception as error:
            result_ctx = replace(result_ctx, elapsed_ms=int((time.monotonic() - started_at) * 1000))
            from services.tools.argument_validation import ToolArgumentValidationError
            from services.tools.feedback import BudgetExhausted, LeaseExpired
            if isinstance(error, (ToolArgumentValidationError, ModelArgumentError, BudgetExhausted, LeaseExpired)):
                from services.tools import ToolCall
                from services.tools.result import ToolResult
                context = runtime.context(tc["id"])
                call = ToolCall(tc["id"], tc["name"], args)
                result = ToolResult.from_exception(error, call=call, context=context,
                    decision=runtime.policy.decide(tc["name"], context, args), handler_started=False)
                return await ChatToolResultMixin._process_tool_result(self, tc, result, result_ctx)
            return await ChatToolResultMixin._process_tool_exception(self, tc, error, result_ctx)
        result_ctx = replace(result_ctx, elapsed_ms=int((time.monotonic() - started_at) * 1000))
        from services.tools.resource_access import workspace_result
        if workspace_result(tc['name']) or tc['name'] == 'code_execute':
            result_ctx = replace(result_ctx, execution_context=runtime.context(tc['id']))
        # Delivery errors are outside the business/ledger completion boundary.
        try:
            return await ChatToolResultMixin._process_tool_result(self, tc, result, result_ctx)
        except Exception as error:
            logger.warning(f"tool_result_delivery_failed | call={tc['id']} | error={type(error).__name__}")
            raise

    async def _begin_actor_tool_invocation(
        self,
        *,
        store: Any,
        task_id: str,
        conversation_id: str,
        tool_call_id: str,
        tool_name: str,
        args: Dict[str, Any],
        before_begin=None,
    ) -> Dict[str, Any] | None:
        if (
            getattr(self, "_actor_enabled", False) is not True
            or store is None
            or not getattr(self, "_actor_turn_id", None)
            or not getattr(self, "_actor_execution_token", None)
        ):
            return None
        from services.tool_invocation_store import hash_tool_arguments
        turn_id, token = self._actor_turn_id, self._actor_execution_token
        mark_stale = getattr(store, "mark_stale", None)
        if mark_stale is not None:
            await asyncio.to_thread(
                mark_stale,
                task_id=task_id,
                turn_id=turn_id,
                tool_call_id=tool_call_id,
                execution_token=token,
            )
        if before_begin is not None:
            store = await before_begin()
        return await asyncio.to_thread(
            store.begin,
            task_id=task_id,
            conversation_id=conversation_id,
            turn_id=turn_id,
            execution_token=token,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            args_hash=hash_tool_arguments(args),
        )

    async def _complete_actor_tool_invocation(
        self,
        *,
        store: Any,
        task_id: str,
        turn_id: str | None,
        tool_call_id: str,
        status: str,
        result: Any,
        error_message: str = "",
    ) -> None:
        if (
            getattr(self, "_actor_enabled", False) is not True
            or store is None
            or not turn_id
            or not getattr(self, "_actor_execution_token", None)
        ):
            return
        from services.tool_invocation_store import serialize_tool_result
        await asyncio.to_thread(
            store.complete,
            task_id=task_id,
            turn_id=turn_id,
            tool_call_id=tool_call_id,
            execution_token=self._actor_execution_token,
            status=status,
            result=serialize_tool_result(result),
            error_message=error_message,
        )

    async def _confirm_tool_call(self, call, context, decision, message_id, *, spec=None):
        from dataclasses import asdict
        from services.tools.policy import _digest
        from services.tools.spec import thaw
        binding_digest = _digest(asdict(decision.confirmation_binding))
        scope = dict(user_id=context.actor_user_id, org_id=context.org_id or None,
                     task_id=context.task_id, conversation_id=context.conversation_id)

        mcp = None
        preview_data = None
        if getattr(spec, "managed_write", None) is not None:
            if getattr(self, "_actor_enabled", False) is not True:
                raise ValueError("confirmation_scope_missing")
            from .chat.mcp_confirmation import preview
            mcp, *preview_data = await preview(self.db, spec, call, context, decision)

        async def publish(request_id, expires_at, timeout):
            description, display_arguments = preview_data or (f"AI 要执行写操作: {call.name}", thaw(call.arguments))
            if call.name == "file_delete":
                from core.config import get_settings
                from services.file_executor import FileExecutor
                files = FileExecutor(get_settings().file_workspace_root, context.workspace_owner_id,
                                     context.org_id, create_root=False)
                from pathlib import Path
                prepared_paths=[item[0] for item in context.resource_versions.get('files',())]
                effective_paths=prepared_paths or call.arguments.get("files", ())
                paths = [str(files.resolve_safe_path(path).relative_to(Path(files.workspace_root)))
                         for path in effective_paths]
                resuming=len(paths)<len(call.arguments.get('files',()))
                description = (f"继续删除原批次剩余 {len(paths)} 个文件：\n" if resuming else f"删除 {len(paths)} 个文件：\n") + "\n".join(paths)
                if resuming:display_arguments={**display_arguments,'files':list(effective_paths)}
            await ws_manager.send_to_task_or_user(
                context.task_id, context.actor_user_id,
                build_tool_confirm_request(
                    task_id=context.task_id, conversation_id=context.conversation_id,
                    message_id=message_id, tool_call_id=request_id, tool_name=call.name,
                    arguments=display_arguments, description=description,
                    safety_level="dangerous", timeout=timeout, expires_at=expires_at,
                ),
                org_id=scope["org_id"],
            )

        timeout = min(60.0, context.budget.remaining) if context.budget else 60.0
        if timeout <= 0:
            raise asyncio.TimeoutError
        if getattr(self, "_actor_enabled", False) is True:
            return await ChatToolMixin._wait_for_tool_confirmation(
                self, scope=scope, tool_call_id=call.call_id, binding_digest=binding_digest,
                timeout=timeout, publish=publish, mcp=mcp,
            )

        from schemas.websocket_builders import local_confirmation_window
        request_id, expires_at = local_confirmation_window(timeout)
        waiter = asyncio.create_task(ws_manager.wait_for_confirm(
            request_id, timeout=timeout, task_id=context.task_id,
            conversation_id=context.conversation_id, actor_user_id=context.actor_user_id,
            org_id=scope["org_id"], expires_at=expires_at, raise_on_timeout=True,
        ))
        try:
            await asyncio.sleep(0)  # Install listener before publishing.
            await publish(request_id, expires_at, timeout)
            return await waiter
        finally:
            if not waiter.done():
                waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def _wait_for_tool_confirmation(
        self, *, scope, tool_call_id, binding_digest, timeout, publish, mcp=None,
    ) -> bool:
        """Actor decisions travel only through the owner-bound durable window."""
        from datetime import datetime, timezone
        from services import tool_confirmation_receipts as receipts
        from services.conversation_state import ConversationState

        token = getattr(self, "_actor_execution_token", None)
        if not token or not tool_call_id:
            raise ValueError("confirmation_scope_missing")
        runtime = getattr(self, "_actor_runtime", None)
        # Cancelling to_thread does not stop a running transaction. Wait for the
        # issued identifier on cancellation so no abandoned prompt remains live.
        issuing = asyncio.create_task(asyncio.to_thread(
            receipts.issue_confirmation, **scope, execution_token=token,
            binding_digest=binding_digest, timeout=timeout, mcp=mcp,
        ))
        try:
            ticket = await asyncio.shield(issuing)
        except asyncio.CancelledError:
            try:
                ticket = await issuing
                await asyncio.to_thread(receipts.close_confirmation, **scope, execution_token=token,
                                        tool_call_id=ticket["tool_call_id"])
            except Exception as error:
                logger.warning(f"Abandoned confirmation cleanup failed | error={type(error).__name__}")
            raise
        request_id = ticket["tool_call_id"]
        owner = dict(**scope, execution_token=token, tool_call_id=request_id)
        try:
            # A resumed owner can already have the exact decision. Never consult
            # an unrelated pending page or accept a local answer in its place.
            decision = await asyncio.to_thread(
                receipts.consume_confirmation, **owner, binding_digest=binding_digest,
            )
            if decision is not None:
                return decision
            expires_at = ticket["expires_at"]
            remaining = (datetime.fromisoformat(expires_at) - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                raise asyncio.TimeoutError
            if runtime is not None:
                runtime.set_state(ConversationState.WAITING_APPROVAL)
            await publish(request_id, expires_at, min(remaining, timeout))
            return await ChatToolMixin._poll_durable_tool_confirmation(
                self, scope=scope, token=token, tool_call_id=request_id,
                binding_digest=binding_digest, timeout=min(remaining, timeout),
            )
        finally:
            if runtime is not None and runtime.state == ConversationState.WAITING_APPROVAL:
                runtime.set_state(ConversationState.RUNNING_MODEL)
            await asyncio.to_thread(receipts.close_confirmation, **owner)

    async def _poll_durable_tool_confirmation(
        self, *, scope, token, tool_call_id, binding_digest, timeout,
    ) -> bool:
        from services.tool_confirmation_receipts import consume_confirmation

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        cancellation_event = getattr(self, "_actor_cancellation_event", None)
        while loop.time() < deadline:
            if cancellation_event is not None and cancellation_event.is_set():
                raise asyncio.CancelledError()
            decision = await asyncio.to_thread(
                consume_confirmation, **scope, execution_token=token,
                tool_call_id=tool_call_id, binding_digest=binding_digest,
            )
            if decision is not None:
                return decision
            await asyncio.sleep(min(0.5, max(0, deadline - loop.time())))
        raise asyncio.TimeoutError

    async def _push_tool_step_update(
        self, task_id: str, conversation_id: str, message_id: str,
        user_id: str, tool_name: str, tool_call_id: str,
        success: bool, output: str, elapsed_ms: int, *, refinement: str | None = None,
        business_facts: dict | None = None, result_files=None, error_category: str | None = None,
    ) -> None:
        """推送 tool_step 完成/失败更新到前端（通过 content_block_add）"""
        _step_update: Dict[str, Any] = {
            "type": "tool_step",
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "status": "completed" if success else "error",
            "output": output,
            "elapsed_ms": elapsed_ms,
        }
        if error_category:
            _step_update["error_category"] = error_category
        if result_files:
            _step_update["result_files"] = result_files
        if business_facts:
            _step_update["business_facts"] = business_facts
        if refinement:
            _step_update["execution_status"] = refinement
        sink = self.__dict__.get("_execution_sink")
        if sink is None and self.__dict__.get("_actor_enabled") is True:
            sink = self.__dict__.get("_actor_sink")
        on_block_update = getattr(sink, "on_block_update", None)
        if on_block_update is not None:
            result = on_block_update(_step_update)
            if hasattr(result, "__await__"):
                await result
                return
        try:
            await ws_manager.send_to_task_or_user(
                task_id, user_id,
                build_content_block_add(
                    task_id=task_id,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    block=_step_update,
                ),
                org_id=self.org_id,
            )
        except Exception as e:
            logger.warning(f"tool_step update push failed | tc={tool_call_id} | {e}")

    def _emit_tool_audit(
        self, task_id: str, conversation_id: str, user_id: str,
        tool_name: str, tool_call_id: str, turn: int,
        args: dict, result_length: int, elapsed_ms: int,
        status: str, is_truncated: bool = False,
        *, is_cached: bool = False, execution: dict | None = None,
        mcp_audit: dict | None = None,
    ) -> None:
        """[C1] fire-and-forget 审计日志"""
        from services.agent.tool_audit import (
            ToolAuditEntry, build_args_hash, mcp_audit_columns, record_tool_audit,
        )
        from services.agent.observability import get_trace_id

        trace = get_trace_id()
        mcp_columns = mcp_audit_columns(mcp_audit or {})
        asyncio.create_task(record_tool_audit(self.db, ToolAuditEntry(
            task_id=task_id, conversation_id=conversation_id,
            user_id=user_id, org_id=self.org_id or "",
            tool_name=tool_name, tool_call_id=tool_call_id,
            turn=turn, args_hash=build_args_hash(args),
            result_length=result_length, elapsed_ms=elapsed_ms,
            status=status, is_truncated=is_truncated, is_cached=is_cached,
            execution=execution or {}, trace_id=trace if trace == task_id else "",
            **mcp_columns,
        )))

    @staticmethod
    def _extract_user_image_urls(messages: list) -> list[str]:
        """从 LLM messages 中提取最后一条 user 消息的图片 URLs。"""
        for msg in reversed(messages or []):
            if msg.get("role") != "user":
                continue
            content = msg.get("content")
            if isinstance(content, list):
                return [
                    p["image_url"]["url"]
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "image_url"
                    and isinstance(p.get("image_url"), dict) and p["image_url"].get("url")
                ]
            break
        return []
