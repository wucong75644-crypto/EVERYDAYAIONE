"""Production orchestration. Business handlers and old result/ledger payloads stay intact."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import uuid4

from .dispatcher import ToolDispatcher
from .execution import ToolExecutionService, completion_result
from .feedback import DuplicateInvocation
from .legacy import LegacyAdvertisement, build_legacy_catalog
from .legacy_handler import build_legacy_handlers
from .policy import ToolCall, ToolConfirmation
from .result import ToolResult, UncertainToolInvocationError
from .runtime_context import (
    executor_context, current_request, request_scope, refresh_context,
    check_result_resources,
)
from .spec import thaw
from .file_calls import FILE_TOOLS, resolve_file_call, resolve_restore_record
from services.workspace_coordination import workspace_lock
from services.conversation_state import ConversationPauseRequested


async def run_parallel(operations):
    """Keep cancellation inside the current batch; do not leave sibling IO running."""
    tasks = [asyncio.create_task(operation) for operation in operations]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ToolRuntime:
    def __init__(self, executor):
        self.executor = executor
        self.registry = build_legacy_catalog()
        self._after_wait = None
        from .mcp_executor import MCPExecutor
        self.service = ToolExecutionService(self.registry, ToolDispatcher(
            build_legacy_handlers(executor), mcp_executor=MCPExecutor(
                self.context, db_provider=lambda: self.executor.db,
            )))
        self.policy = self.service.policy
        self._refused_bindings = set()
        self._pending_bindings = set()
        from .resource_access import ResourceSelections
        self.resource_selections = ResourceSelections()
        self.resource_stop_reason = ""
        self._resource_failures = {}
        self._action_stop = None
        self._selection_identity = None
        self._failed_kernel_codes: set[str] = set()
        self._kernel_uncertain = False

    def bind_catalog(self, registry, *, after_wait=None):
        """Install one sampled turn before its batch, preserving invocation and refusal state."""
        self._after_wait = after_wait
        self.registry = self.service.registry = self.policy.registry = registry

    def consume_resource_stop(self):
        """Chat evaluates the entire batch. Discard the legacy signal, retaining resource evidence."""
        self.resource_stop_reason = ""
        self._action_stop = None

    def consume_action_stop(self, errors):
        """Consume only this batch's single, first action-specific refusal."""
        if self._action_stop is not None and any(
            getattr(exc, "_resource_failure_key", None) == self._action_stop for exc in errors
        ):
            self.consume_resource_stop()
            return True
        return False

    def context(self, call_id=None):
        context = executor_context(self.executor, call_id=call_id)
        identity = request_scope(context)
        if self._selection_identity is not None and self._selection_identity != identity:
            from .resource_access import ResourceSelections
            self.resource_selections = ResourceSelections()
            self.consume_resource_stop()
            self._resource_failures.clear()
            self._failed_kernel_codes.clear()
            self._kernel_uncertain = False
        self._selection_identity = identity
        return context

    def advertised(self, initial_names=None, discovered_names=()):
        from .model_contracts import project_model_tool

        schemas = self.registry.resolve(
            self.context(), policy=self.policy,
            advertisement=LegacyAdvertisement(initial_names, registry=self.registry), discovered_names=discovered_names,
        ).advertised_schemas()
        return [project_model_tool(tool) for tool in schemas]

    def batches(self, calls, *, isolate_single_read=False):
        """Return scheduling hints and original calls, never execution decisions."""
        calls = tuple(calls)
        if len(calls) == 1:
            use_task = isolate_single_read and self.policy.uses_child_task(calls[0], self.context)
            return ((use_task, calls),)
        return tuple(
            (batch[0].decision.parallelizable, tuple(item.call for item in batch))
            for batch in self.policy.plan_batches(calls, self.context())
        )

    def check_argument_scope(self, arguments):
        context = self.context()
        expected = {"user_id": context.actor_user_id, "actor_user_id": context.actor_user_id,
                    "workspace_owner_id": context.workspace_owner_id,
                    "workspace_user_id": context.workspace_owner_id, "org_id": context.org_id,
                    "conversation_id": context.conversation_id}
        if any(key in arguments and arguments[key] != value for key, value in expected.items()):
            from .feedback import ArgumentScopeDenied
            raise ArgumentScopeDenied("tool_scope_mismatch: 工具未执行")

    check_lifetime = ToolExecutionService.check_lifetime

    def _static_read(self, call, context):
        """Only static reads with no preparation before service policy."""
        spec = self.registry.require(call.name)
        if (context.entrypoint != "model" or context.execution_mode != "interactive"
                or context.scheduled_publish_grant is not None
                or not spec.static_safe_read or call.name in FILE_TOOLS
                or call.call_id in getattr(self.executor, "_task_recovery_ids", ())
                or call.call_id in getattr(self.executor, "_chat_source_bindings", {})):
            return False
        return True

    async def execute(self, name, arguments, *, call_id=None, cache=None, lifecycle=None):
        call = ToolCall(call_id or str(uuid4()), name, arguments)
        context = self.context(call.call_id)
        original = context
        completed = None
        confirmation_owner = None
        selections = self.resource_selections.snapshot()
        self.check_lifetime(context)
        decision = self.policy.decide(name, context, call.arguments)
        # Organization-admin status is a database-backed fact and deliberately
        # starts false in executor_context. Let refresh_context resolve that
        # one dynamic gate before returning a denial; all other early denials
        # still avoid authorization I/O.
        needs_identity_refresh = decision.reason == "feature_unavailable:skill_org_admin"
        if (decision.outcome == "deny"
                and not decision.reason.startswith("business_permission_required:")
                and not needs_identity_refresh):
            return self._observe_resource_result(ToolResult.not_executed(call=call, context=context, decision=decision), context)
        try:
            self.check_argument_scope(call.arguments)
            context = await refresh_context(self.executor, context, self.registry)
            self.check_lifetime(context)
            from services.task_execution.requirement_changes import gate as user_change_gate

            static_read = self._static_read(call, context)
            needs_replay = getattr(lifecycle, "needs_replay", None)
            continuous = static_read and decision.outcome == "allow" and (lifecycle is None or (
                needs_replay is not None and not needs_replay(decision)
            ))
            managed = False
            original_call = call

            async def verify_chat_source():
                binding = getattr(self.executor, '_chat_source_bindings', {}).get(call.call_id)
                if binding is None:
                    return
                original, source, expected = binding
                if source.get('kind')=='content_object':
                    from services.task_execution.content_objects import compile_input
                    current,_=compile_input(self.executor._task_execution_state,call.name,original,source['reference'],allow_old=source.get('allow_old',False))
                elif call.call_id in getattr(self.executor, '_task_recovery_ids', ()):
                    from services.handlers.chat_input_handoff import rebind_call
                    current = await asyncio.to_thread(rebind_call, self.executor.db, context.task_id,
                        context, call.name, original, source)
                else:
                    raise PermissionError('CONTENT_INPUT_PATH_RETIRED')
                # File target resolution has its own policy/version proof and
                # durable canonical binding. Check the proposed source mapping
                # against its original arguments, before that native conversion.
                if current != expected or thaw(original_call.arguments) != expected:
                    from .feedback import SourceChanged
                    raise SourceChanged('CHAT_SOURCE_CHANGED')

            # Replay existing accepted calls first. Fresh model calls must use
            # the same platform contract as advertisement, before approval,
            # invocation reservation or any generation business IO.
            async def verify_personal_access(binding):
                from .mcp_grants import read_access
                from .runtime_context import check_delivery
                check_delivery(self.executor, original, name)
                await asyncio.to_thread(read_access, self.executor.db, binding)
                check_delivery(self.executor, original, name)

            async def verified_replay(result):
                spec = self.registry.get(name)
                binding = getattr(spec, "managed_read", None)
                if binding is None:
                    return result
                from services.tool_invocation_store import hash_tool_arguments
                from .mcp_audit import decorate_result, verify_managed_replay
                from .mcp_boundary import MCPError
                try:
                    await verify_personal_access(binding)
                    valid = verify_managed_replay(
                        result, spec=spec, context=context, call_id=call.call_id,
                        arguments_hash=hash_tool_arguments(thaw(call.arguments)),
                    )
                except Exception:
                    valid = False
                self.check_lifetime(context)
                if not valid:
                    raise MCPError("MCP_REPLAY_UNVERIFIED")
                return decorate_result(result, spec)

            def validate_new_call(spec=self.registry.get(name)):
                if name == "generate_image" and context.entrypoint == "model":
                    from .argument_validation import validate_model_image_arguments
                    validate_model_image_arguments(spec, call.arguments)
                from .mcp_spec import managed_binding
                if managed_binding(spec) is not None:
                    from .feedback import ModelArgumentError
                    error = spec.argument_error(thaw(call.arguments))
                    if error:
                        raise ModelArgumentError(error)
                elif context.entrypoint == "model" and not getattr(lifecycle, "recovery_only", False):
                    from .model_contracts import REVIEWED_MODEL_TOOLS, model_argument_error, ModelArgumentError
                    if name in REVIEWED_MODEL_TOOLS:
                        parameters = spec.to_schema()["function"]["parameters"]
                        error = model_argument_error(name, original_call.arguments, parameters)
                        if error:
                            raise ModelArgumentError(error)
                if continuous:
                    self.check_lifetime(context)

            file_call = receipt = None
            preparation_waited = False
            if not continuous:
                decision = self.policy.decide(name, context, call.arguments)
                if decision.outcome == "deny":
                    return self._observe_resource_result(ToolResult.not_executed(call=call, context=context, decision=decision), context)
                binding = getattr(self.registry.get(name), "managed_read", None)
                if binding is not None:
                    # Direct calls and recovered records both pass this gate before lookup.
                    try:
                        await verify_personal_access(binding)
                    except Exception:
                        denied = replace(decision, outcome="deny", reason="mcp_access_unavailable")
                        return ToolResult.not_executed(call=call, context=context, decision=denied)
                    self.check_lifetime(context)
                file_call = resolve_file_call(self.executor, name, call.arguments, selections=selections,
                                              check=lambda: self.check_lifetime(context))
                if file_call is not None:
                    call = ToolCall(call.call_id, name, file_call.arguments)
                    await resolve_restore_record(file_call)
                self.check_lifetime(context)
                if file_call is not None:
                    decision = self.policy.decide(name, context, call.arguments)
                    if decision.outcome == "deny":
                        return self._observe_resource_result(ToolResult.not_executed(call=call, context=context, decision=decision), context)
                bind_resolved=getattr(lifecycle,'bind_resolved_arguments',None)
                if file_call is not None and bind_resolved is not None:
                    await bind_resolved(original_call,call,context,decision)
                await verify_chat_source()
                requires_admission = getattr(lifecycle, "requires_admission", None)
                managed = requires_admission is not None and requires_admission(decision) is True
                if managed:
                    row = await lifecycle.lookup(call, context, decision, executor=self.executor, original_call=original_call)
                    self.check_lifetime(context)
                    if row and row["status"] == "succeeded":
                        _, _, result = await self.service.admit_invocation(call, lifecycle.admission(
                            self.executor, call, context, row, verify_chat_source, None,
                        ))
                        return await verified_replay(result)
                    # A fresh forced reservation refreshes authorization inside
                    # admission. No replay or preparation consumes it here.
                    fresh_record = row is None and not lifecycle.recovery_only and not lifecycle.importable_read
                    if not fresh_record:
                        context = await refresh_context(
                            self.executor, current_request(self.executor, context), self.registry,
                        )
                        self.check_lifetime(context)
                    # Only a genuine miss without further preparation can go straight
                    # to the service. Recovery and recorded calls need a decision here.
                    continuous = row is None and not lifecycle.recovery_only and static_read
                    if not continuous and not fresh_record:
                        decision = self.policy.decide(name, context, call.arguments)
                        if decision.outcome != "allow":
                            return ToolResult.not_executed(call=call, context=context, decision=decision)
                        if row:
                            await verify_chat_source()
                            deadline = await user_change_gate(self.executor)
                            self.check_lifetime(context, deadline)
                        replay = await lifecycle.replay_record(row, call, context, decision)
                        if replay is not None:
                            return await verified_replay(replay)
                elif lifecycle is not None:
                    replay = await lifecycle.replay(call, context, decision)
                    if replay is not None:
                        self.check_lifetime(context)
                        return await verified_replay(replay)
                if not continuous:
                    validate_new_call()
                if file_call is not None:
                    prepare_resume=getattr(lifecycle,'prepare_file_resume',None)
                    if prepare_resume is not None:
                        await prepare_resume(file_call,call,context)
                    async with workspace_lock(file_call.resolver.root,
                                              check=lambda: self.check_lifetime(context)) as preparation_waited:
                        await file_call.prepare()
                    context = replace(context, resource_versions=file_call.binding)
                    decision = self.policy.decide(name, context, call.arguments)
                if decision.outcome == "require_confirmation":
                    binding = decision.confirmation_binding
                    # Only this invocation may carry an approval across refresh
                    # and admission. Never share its awaitable or positive answer.
                    if binding in self._pending_bindings or self.service.is_reserved(call, context, binding):
                        raise DuplicateInvocation(f"Tool call already claimed: {call.call_id}")
                    if binding in self._refused_bindings:
                        receipt = ToolConfirmation(binding, "rejected")
                    else:
                        self._pending_bindings.add(binding)
                        confirmation_owner = binding
                        receipt = await self._confirm(call, context, decision)
                        if receipt.status == "rejected":
                            self._refused_bindings.add(binding)
                    # Fresh identity, flags, mode, authorization and resource facts.
                    context = await refresh_context(self.executor, self.context(call.call_id), self.registry)
                    if file_call is not None:
                        context = replace(context, resource_versions=file_call.binding)
                self.check_lifetime(context)
                if decision.reason == "resource_notice":
                    from loguru import logger
                    logger.info(f"Tool confirm notify | tool={name} | task={context.task_id}")

            async def verify_inputs():
                await verify_chat_source()
                if file_call is not None:
                    file_call.recheck_access(force=True)
                    await file_call.verify()
                    file_call.recheck_access()

            from services.agent.tool_result_cache import ToolResultCache, reusable_result

            admitted_cache_args = None

            def cached_result(call, context, decision):
                nonlocal admitted_cache_args
                # Both dispatch paths converge here after waiting, before
                # cache use or a new effect. A read reservation can still
                # roll back. Never revalidate an already replayed result.
                if self._after_wait is not None:
                    from .mcp_spec import managed_binding
                    bound = self.registry.require(name)
                    if managed_binding(bound) is None:
                        live = self._after_wait(bound)
                        if live is None:
                            raise PermissionError("TOOL_DEFINITION_CHANGED")
                        validate_new_call(live)
                if cache is not None and decision.cacheable and not getattr(lifecycle,'requires_fresh_read',False):
                    try:
                        admitted_cache_args = cache_arguments(call, context)
                        raw = cache.get(name, admitted_cache_args)
                    except Exception as error:
                        from loguru import logger
                        logger.warning(f"tool_cache_read_failed | error={type(error).__name__}")
                        raise
                    if raw is not None:
                        check_result_resources(context, raw)
                        if isinstance(raw, dict) and "tool_result" in raw:
                            from .result_payload import check_result_origin, restore_result
                            result = restore_result(raw, call=call, context=context, decision=decision)
                            check_result_origin(result, call, context, cached=True)
                        else:
                            result = ToolResult.wrap(raw, call=call, context=context, decision=decision)
                            if isinstance(cache, ToolResultCache):
                                result = replace(result, artifact_cache_source=cache.source_id(name, admitted_cache_args))
                        if result.execution.cancelled:
                            raise asyncio.CancelledError()
                        if result.execution.status != "succeeded" or result.outcome == "uncertain":
                            raise UncertainToolInvocationError("CACHED_TOOL_RESULT_NOT_COMPLETED")
                        if isinstance(raw, dict) and not reusable_result(result):
                            return None
                        return result.reused(call=call, context=context, decision=decision, cached=True)
                return None

            def invocation_admission(call, context):
                return lifecycle.admission(self.executor, call, context, None, verify_inputs, cached_result)

            async def before_dispatch(call, context, service_decision):
                self.check_lifetime(context)
                deadline = workspace_deadline
                if file_call is None and name != "code_execute":
                    deadline = await user_change_gate(self.executor)
                    await verify_inputs()
                self.check_lifetime(context, deadline)
                cached = cached_result(call, context, service_decision)
                if deadline is not None:
                    if cache is not None:
                        self.check_lifetime(context, deadline)
                    if cached is None and lifecycle is not None:
                        context = replace(context, task_deadline=deadline)
                if cached is not None or lifecycle is None:
                    return cached
                # Each lifecycle owns its last wait. In particular the Actor
                # transaction must still be able to withdraw its own insert.
                return await lifecycle.begin(call, context, service_decision)

            async def on_result(result):
                nonlocal completed
                completed = result
                # Completion is independent of display/audit delivery. A failure
                # writing/consuming a completed result never redoes business IO.
                if lifecycle is not None:
                    result = completion_result(result, await lifecycle.complete(result))
                    completed = result
                if cache is not None and result.exception is None and result.decision.cacheable:
                    try:
                        cache.put(name, admitted_cache_args or cache_arguments(call, context), result)
                    except Exception as error:
                        from loguru import logger
                        logger.warning(f"tool_cache_write_failed | error={type(error).__name__}")

                return result

            def cache_arguments(call, context):
                args = thaw(call.arguments)
                args["_tool_cache_scope"] = [context.actor_user_id, context.workspace_owner_id,
                    context.org_id, context.conversation_id, context.task_id, context.context_scope,
                    context.execution_mode, context.agent_domain]
                if context.agent_domain == "general":
                    # Bind to the actual admission, including a deliberately empty
                    # method ceiling. Old unbound entries cannot supply this proof.
                    from .policy import _digest
                    args["_tool_cache_scope"].append(_digest([
                        context.permission_mode, context.entrypoint, context.personal_context_allowed,
                        sorted(context.authorized_tool_names) if context.authorized_tool_names is not None else None,
                        context.authorization_snapshot, context.resource_manifest,
                        context.resource_versions, context.feature_flags,
                        # A fixed file is re-authorized by path and digest. A
                        # directory inventory depends on the entire current scope.
                        None if file_call is not None else context.resource_access,
                    ]))
                if context.action_limit:
                    args["_action_limit"] = context.action_limit
                if file_call is not None:
                    args["_resource_versions"] = thaw(context.resource_versions)
                    if file_call.search_coverage is not None:
                        args["_search_coverage"] = thaw(file_call.search_coverage)
                    if not file_call.targets:
                        args["_resource_access"] = file_call.resolver.access.as_dict()
                return args

            workspace_deadline = None

            async def prepare_workspace(waited):
                nonlocal context, workspace_deadline
                if managed:
                    return  # Admission owns verification and the final locked refresh.
                from .runtime_context import refresh_authorization, check_delivery
                workspace_deadline = await user_change_gate(self.executor)
                self.check_lifetime(context, workspace_deadline)
                await verify_inputs()
                # A fixed target requires asynchronous digest/backup verification.
                # A directory inventory is synchronous unless either lock queued.
                if waited or preparation_waited or (file_call is not None and file_call.targets):
                    context = await refresh_authorization(
                        self.executor, context, self.registry,
                        latest_request=lambda: current_request(self.executor, context),
                    )
                    if file_call is not None:
                        file_call.recheck_access()
                try:
                    check_delivery(self.executor, original, name)
                except PermissionError as error:
                    from .feedback import ArgumentScopeDenied
                    raise ArgumentScopeDenied() from error
                self.check_lifetime(context, workspace_deadline)

            @asynccontextmanager
            async def execution_guard():
                if name == "code_execute":
                    from services.file_resources import FileTargetResolver
                    root = FileTargetResolver(self.executor).root
                    async with workspace_lock(root, write=True, check=lambda: self.check_lifetime(context)) as waited:
                        await prepare_workspace(waited)
                        if lifecycle is not None or context.execution_mode not in ("scheduled", "preflight"):
                            yield
                            return
                        # 同轮调用也会排队。只在持有工作区写锁时核对、记录本次任务的执行事实。
                        from .policy import _digest
                        if self._kernel_uncertain:
                            raise UncertainToolInvocationError("TASK_SANDBOX_PREVIOUS_EXECUTION_UNCERTAIN")
                        code_key = _digest(call.arguments.get("code"))
                        if code_key in self._failed_kernel_codes:
                            raise DuplicateInvocation("Previously failed kernel code")
                        try:
                            yield
                        except asyncio.CancelledError as error:
                            # ToolExecutionService 在取消异常上保留实际派发状态。
                            interrupted = getattr(error, "tool_result", None)
                            if interrupted is not None and interrupted.execution.handler_started:
                                self._kernel_uncertain = True
                            raise
                        if completed is not None:
                            outcome = completed.outcome
                            if outcome == "uncertain":
                                self._kernel_uncertain = True
                            elif outcome == "failed":
                                self._failed_kernel_codes.add(code_key)
                elif file_call is None:
                    yield
                else:
                    async with workspace_lock(file_call.resolver.root, write=file_call.write,
                                              check=lambda: self.check_lifetime(context)) as waited:
                        await prepare_workspace(waited)
                        with file_call.activate():
                            yield

            async with execution_guard():
                result = await self.service.execute(call, context, confirmation=receipt,
                                                    validate=validate_new_call if continuous else None,
                                                    invocation_admission=invocation_admission if managed else None,
                                                    before_dispatch=None if managed else before_dispatch,
                                                    on_result=on_result)
                if result.execution.replayed:
                    result = await verified_replay(result)
                if file_call is not None and result.exception is None and result.status in {"success", "empty"}:
                    self.resource_selections.record(file_call)
                    live = (result.execution.handler_started and not result.execution.cached
                            and not result.execution.replayed)
                    if live and not file_call.write and context.resource_versions:
                        from .policy import _digest
                        result = replace(result, resource_revision=_digest(context.resource_versions))
                    if live and self._resource_failures and result.status == "success":
                        identities = [file_call.target_identity(target) for target in file_call.targets]
                        if file_call.resolver.name_query:
                            identities.append(file_call.resolver.name_query)
                        for identity in identities:
                            key = self._resource_key(context, "RESOURCE_NOT_FOUND", identity)
                            self._resource_failures.pop(key, None)
                            if not self._resource_failures:
                                break
                    if name == "file_search":
                        text = getattr(result.raw, "summary", None) or getattr(result.raw, "text", "")
                        self.resource_selections.record_image_result(self.executor, text)
                return self._observe_resource_result(result, context)
        except asyncio.CancelledError:
            raise
        except ConversationPauseRequested:
            raise
        except Exception as error:
            return self._observe_resource_result(ToolResult.from_exception(error, call=call, context=context,
                decision=decision, handler_started=bool(completed and completed.execution.handler_started)), context)
        finally:
            if confirmation_owner is not None:
                self._pending_bindings.discard(confirmation_owner)

    @staticmethod
    def _resource_key(context, code, target, version=None):
        from .policy import _digest
        return _digest((code, context.resource_access, context.resource_manifest, target, version))

    def _observe_resource_result(self, result, context):
        from .resource_access import ResourceAccessError
        from services.file_resources import FileTargetError
        error = result.exception
        if isinstance(error, (ResourceAccessError, FileTargetError)):
            if isinstance(error, FileTargetError):
                identity = error.target or error.query or error.scope
                key = self._resource_key(context, error.code, identity, error.observed_version)
            else:
                key = self._resource_key(context, error.code, error.scope)
            error._resource_failure_key = key
            self._resource_failures[key] = self._resource_failures.get(key, 0) + 1
            if error.recovery == "stop" or self._resource_failures[key] >= 2:
                self._action_stop = (
                    key if not self.resource_stop_reason and self._resource_failures[key] == 1
                    and error.code == "RESOURCE_ACTION_DENIED" else None
                )
                self.resource_stop_reason = str(error) + " 已停止无进展的工具调用，请明确资源范围或处理授权后继续。"
        return result

    async def _confirm(self, call, context, decision):
        waits = []
        try:
            confirmation = asyncio.create_task(self.executor.tool_confirmer(call, context, decision))
            waits.append(confirmation)
            if context.cancellation is not None:
                cancelled = asyncio.create_task(context.cancellation.wait())
                waits.append(cancelled)
            done, _ = await asyncio.wait(waits, timeout=min(60.0, context.budget.remaining)
                                        if context.budget else 60.0, return_when=asyncio.FIRST_COMPLETED)
            self.check_lifetime(context)
            if confirmation not in done:
                raise asyncio.TimeoutError
            answer = confirmation.result()
            status = "approved" if answer is True else "rejected" if answer is False else "unconfirmed"
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            status = "expired"
        except Exception:
            status = "unconfirmed"
        finally:
            for task in waits:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*waits, return_exceptions=True)
        return ToolConfirmation(decision.confirmation_binding, status)
