"""进程内 Chat ModelGateway。

Gateway 是主 Chat、Actor Chat 和企微兼容入口共享的模型边界。它复用现有
模型注册表、adapter factory、RetryContext 与 IntentRouter，统一执行安全的
模型 attempt；工具编排、消息持久化和通道协议仍由上层负责。
"""

from __future__ import annotations

import asyncio
import math
from inspect import isawaitable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable
from uuid import uuid4
from weakref import WeakSet

from services.model_dispatch import DispatchEvidence, bind_dispatch
from services.model_tool_offer import (
    ModelToolOffer, OfferCapture, capture_offer, declared_functions, projection_slot,
)
from services.model_gateway_concurrency import ModelConcurrencyGate, ModelConcurrencyLease

from services.model_gateway_retry import (
    ModelAttemptResult,
    ModelCallResult,
    ModelGatewayError,
    ModelRetryPolicy,
)

from services.agent.observability.model_request import record_gateway_chunk
from services.agent.observability import website_wire
from services.agent.observability.model_sampling import (
    ModelSamplingEvent,
    ObservabilitySamplingEventPublisher,
    SamplingEventPublisher,
    SamplingEventType,
)

if TYPE_CHECKING:
    from services.adapters.base import StreamChunk


USAGE_KINDS = frozenset({
    "website_chat", "ecommerce_page", "ecommerce_planning", "requirement_assist",
    "scheduled_agent", "scheduled_workflow", "schedule_parser",
})


@dataclass(frozen=True)
class ModelAttemptContext:
    """一次尝试的关联字段。工具快照只供本次消费，不进入采样和持久记录。"""

    task_id: str | None
    trace_id: str | None
    request_id: str
    attempt_id: str
    model_id: str
    provider: str | None
    request_index: int
    turn_index: int | None = None
    tool_offer: ModelToolOffer | None = field(default=None, repr=False, compare=False)
    cache_scope: tuple[str, ...] = field(default=(), repr=False, compare=False)
    usage_kind: str | None = field(default=None, repr=False, compare=False)


_attempt_context: ContextVar[ModelAttemptContext | None] = ContextVar(
    "model_gateway_attempt_context",
    default=None,
)


class ModelGatewayTimeoutError(TimeoutError):
    """统一的永久 ModelGateway 请求超时。"""

    def __init__(self, model_id: str, timeout: float, phase: str) -> None:
        self.model_id = model_id
        self.timeout = timeout
        self.phase = phase
        super().__init__(
            f"ModelGateway request timed out | model={model_id} | "
            f"phase={phase} | timeout={timeout:.3f}s"
        )


@dataclass(frozen=True)
class ModelCallRequest:
    """一次模型会话的稳定请求边界。

    task_id 是业务任务 ID；trace_id 复用既有全链路追踪。request_id 可由
    调用方为单次模型请求显式指定；未指定时 Gateway 在真正开始 Provider 调用
    前生成。显式 timeout 和 cancel_token 由 Gateway 落实为请求 deadline 与取消边界；
    有执行预算且未指定 timeout 时，默认超时限制排队/首包与后续分块空闲，
    总耗时由不可续期的 budget.remaining 限制；辅助调用保留总 deadline。
    idle_timeout 可在有预算的请求中覆盖默认空闲时间，只有有效输出刷新此时间。
    retry_policy 注入既有 RetryContext/IntentRouter，Gateway 负责执行 attempt。
    未注入策略的辅助模型链路保持单次调用和原始异常兼容。
    """

    model_id: str
    org_id: str | None = None
    db: Any = None
    task_id: str | None = None
    trace_id: str | None = None
    request_id: str | None = None
    timeout: float | None = None
    cancel_token: Any = None
    retry_policy: Any = None
    budget: Any = None
    idle_timeout: float | None = None
    prepare_stream: Callable[[Any, dict[str, Any]], Any] | None = None
    before_provider: Callable[[], Awaitable[None]] | None = None
    dispatch_evidence: DispatchEvidence | None = field(default=None, repr=False, compare=False)
    cache_scope: tuple[str, ...] = field(default=(), repr=False, compare=False)
    usage_kind: str | None = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if self.idle_timeout is not None:
            if (not math.isfinite(self.idle_timeout) or self.idle_timeout <= 0
                    or self.timeout is not None
                    or not isinstance(getattr(self.budget, "remaining", None), (int, float))):
                raise ValueError("MODEL_GATEWAY_IDLE_TIMEOUT_REQUIRES_BUDGET")


class ModelGatewaySession:
    """由 ModelGateway 管理生命周期的单次 Chat adapter 会话。"""

    def __init__(
        self,
        adapter: Any,
        request: ModelCallRequest,
        event_publisher: SamplingEventPublisher | None = None,
        provider: str | None = None,
        adapter_factory: Callable[[str], Any] | None = None,
        open_error: Exception | None = None,
        concurrency_gate: ModelConcurrencyGate | None = None,
    ) -> None:
        self._adapter = adapter
        self.request = request
        self._closed = False
        self._event_publisher = event_publisher or ObservabilitySamplingEventPublisher()
        self._provider = provider
        self._request_index = 0
        self._website_wire = {}
        self._last_attempt_context: ModelAttemptContext | None = None
        self._adapter_factory = adapter_factory
        self._open_error = open_error
        self._attempt_results: list[ModelAttemptResult] = []
        self.last_result: ModelCallResult | None = None
        self._output_started = False
        self._concurrency_gate = concurrency_gate or get_model_gateway()._concurrency_gate
        self._lease: ModelConcurrencyLease | None = None
        self._acquire_task: asyncio.Task[Any] | None = None
        self._routing_task: asyncio.Task[Any] | None = None
        self._next_chunk: asyncio.Task[Any] | None = None
        self._provider_iterator: Any = None
        self._call_active = False
        self._cancel_attempt: Callable[[], None] | None = None
        # 延迟解析默认 timeout：open_chat 本身不能发起 Provider 请求，且
        # headless/测试注入器可能只构造会话而不消费模型流。
        self._stream_timeout = (
            float(request.timeout) if request.timeout is not None else request.idle_timeout
        )

    @property
    def model_id(self) -> str:
        return self.request.model_id

    @property
    def adapter_name(self) -> str:
        return type(self._adapter).__name__

    @property
    def task_id(self) -> str | None:
        """业务任务标识；没有任务上下文的独立调用保持为空。"""
        return self.request.task_id

    @property
    def trace_id(self) -> str | None:
        """优先复用入口 trace，未设置时按既有 task 追踪语义回退。"""
        return _resolve_trace_id(self.request)

    @property
    def provider(self) -> str | None:
        return self._provider

    @property
    def last_attempt_context(self) -> ModelAttemptContext | None:
        """最近一次 Provider 调用的关联字段，供跨 Task 的既有重试层显式传递。"""
        return self._last_attempt_context

    @property
    def retry_context(self) -> Any:
        policy = self.request.retry_policy
        return policy.context if isinstance(policy, ModelRetryPolicy) else None

    @property
    def supports_builtin_search(self) -> bool:
        return getattr(self._adapter, "supports_builtin_search", False) is True

    @property
    def effective_context_window(self) -> int | None:
        value = getattr(self._adapter, "effective_context_window", None)
        return value if isinstance(value, int) else None

    @property
    def supports_google_search(self) -> bool:
        return bool(getattr(self._adapter, "supports_google_search", False))

    def create_google_search_tool(self) -> dict[str, Any]:
        return self._adapter.create_google_search_tool()

    def estimate_cost_unified(self, input_tokens: int, output_tokens: int) -> Any:
        return self._adapter.estimate_cost_unified(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        reasoning_effort: str | None = None,
        thinking_mode: str | None = None,
        *,
        turn_index: int | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        """同一会话的工具回合顺序消费；不同会话共享进程内准入。"""
        if self._call_active:
            raise RuntimeError("MODEL_GATEWAY_SESSION_BUSY")
        self._call_active = True
        stream = self._stream_chat(
            messages, reasoning_effort, thinking_mode, turn_index=turn_index, **kwargs,
        )
        try:
            async for chunk in stream:
                yield chunk
        finally:
            try:
                await stream.aclose()
            finally:
                self._call_active = False

    async def _stream_chat(
        self,
        messages: list[dict[str, Any]],
        reasoning_effort: str | None = None,
        thinking_mode: str | None = None,
        *,
        turn_index: int | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        """一个请求内执行 attempt；首个 chunk 一旦交付就禁止重放。"""
        if self._closed:
            raise RuntimeError("MODEL_GATEWAY_SESSION_CLOSED")
        request_index = self._request_index
        self._request_index += 1
        request_id = self._next_request_id(request_index)
        self._attempt_results = []
        self.last_result = None
        policy = self.request.retry_policy
        while True:
            attempt_stream = self._stream_attempt(
                messages=messages,
                reasoning_effort=reasoning_effort,
                thinking_mode=thinking_mode,
                request_index=request_index,
                request_id=request_id,
                turn_index=turn_index,
                **kwargs,
            )
            try:
                async for chunk in attempt_stream:
                    yield chunk
            except (asyncio.CancelledError, GeneratorExit):
                await attempt_stream.aclose()
                self._finish_result(request_id, "cancelled", error_code="MODEL_CANCELLED")
                raise
            except Exception as error:
                from core.error_classifier import classify_error

                classified = classify_error(error, model_call=True)
                if self._attempt_results:
                    self._attempt_results[-1] = replace(
                        self._attempt_results[-1], error_code=classified.error_code,
                    )
                # 工具回合共享一个 Chat 会话；之前回合已有输出也不能换模，
                # 避免重放工具或把前一模型的累计 usage 按新模型重新计价。
                partial = self._output_started
                if classified.should_record_breaker:
                    self._record_breaker(success=False, error=error)
                stop_reason = "not_retryable"
                try:
                    # 取消优先于已完成的失败；路由、通知与工厂之间也检查取消。
                    _raise_if_cancelled(self.request.cancel_token, self.task_id)
                    if partial:
                        stop_reason = "partial_output"
                    elif classified.is_retryable and isinstance(policy, ModelRetryPolicy):
                        policy.context = policy.build_context(self.model_id, error, policy.context)
                        if policy.context is None:
                            stop_reason = "retry_disabled"
                        elif not policy.context.can_retry:
                            stop_reason = "retry_exhausted"
                        else:
                            # 失败 adapter 在异步路由期间就释放，不与下一 attempt 重叠。
                            await self._close_attempt_adapter()
                            decision = await self._await_retry_routing(policy.route(policy.context))
                            _raise_if_cancelled(self.request.cancel_token, self.task_id)
                            new_model = getattr(decision, "recommended_model", None)
                            format = kwargs.get('response_format') or {}
                            if isinstance(format, dict) and format.get('type') == 'json_schema':
                                from services.adapters.dashscope.chat_adapter import STRICT_JSON_MODELS
                                if new_model not in STRICT_JSON_MODELS:
                                    new_model = None
                            if self._valid_retry_model(new_model, policy, thinking_mode=thinking_mode):
                                previous = self._last_attempt_context
                                self.request = replace(self.request, model_id=new_model)
                                self._provider = _resolve_provider(new_model)
                                if policy.on_retry is not None:
                                    await policy.on_retry(new_model, len(policy.context.failed_attempts))
                                _raise_if_cancelled(self.request.cancel_token, self.task_id)
                                self.record_retry_started(
                                    request_id=request_id,
                                    previous_attempt_id=previous.attempt_id if previous else None,
                                    turn_index=turn_index,
                                    request_index=request_index,
                                )
                                continue
                            stop_reason = "no_candidate"
                except asyncio.CancelledError:
                    self._finish_result(request_id, "cancelled", error_code="MODEL_CANCELLED")
                    await self._close_attempt_adapter()
                    raise
                # timeout 保留 T4 错误码；部分结果显式失败，绝不伪装成功结算。
                error_code = (
                    "MODEL_TIMEOUT" if classified.error_code == "MODEL_TIMEOUT"
                    else "MODEL_PARTIAL_OUTPUT" if partial
                    else "GENERATION_FAILED" if classified.is_retryable
                    else classified.error_code
                )
                self._finish_result(
                    request_id, "failed", error_code=error_code,
                    stop_reason=stop_reason, classified_error=classified,
                )
                if isinstance(policy, ModelRetryPolicy):
                    await self._close_attempt_adapter()
                    raise ModelGatewayError(self.last_result, error) from error
                raise
            else:
                self._record_breaker(success=True)
                self._finish_result(request_id, "completed")
                return
            finally:
                await attempt_stream.aclose()

    async def _stream_attempt(
        self,
        *,
        messages: list[dict[str, Any]],
        reasoning_effort: str | None,
        thinking_mode: str | None,
        request_index: int,
        request_id: str,
        turn_index: int | None,
        skill_context: bool = False,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        """T3/T4 的单次 Provider 生命周期、deadline 和资源清理边界。"""
        if self._closed:
            raise asyncio.CancelledError
        from services.adapters.types import StreamChunk

        attempt_id = _new_identifier("attempt")
        attempt_context = ModelAttemptContext(
            task_id=self.task_id,
            trace_id=self.trace_id,
            request_id=request_id,
            attempt_id=attempt_id,
            model_id=self.model_id,
            provider=self.provider,
            request_index=request_index,
            turn_index=turn_index,
            cache_scope=self.request.cache_scope,
            usage_kind=self.request.usage_kind,
        )
        # stream 可能由调用方放进独立 asyncio Task 消费；ContextVar 不会
        # 回传到父 Task，因此同时保存一份会话级只读关联信息给 retry 显式使用。
        self._last_attempt_context = attempt_context
        _set_attempt_context(attempt_context)
        capture = OfferCapture()
        usage: dict[str, int | float] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
        first_chunk_emitted = False
        terminal_emitted = False
        wait_started = asyncio.get_running_loop().time()
        queue_wait_ms = 0.0
        rejection_reason: str | None = None

        def emit(
            event_type: SamplingEventType,
            *,
            error_type: str | None = None,
        ) -> None:
            nonlocal terminal_emitted
            if event_type in {
                SamplingEventType.COMPLETED,
                SamplingEventType.FAILED,
                SamplingEventType.CANCELLED,
            }:
                if terminal_emitted:
                    return
                terminal_emitted = True
                self._attempt_results.append(ModelAttemptResult(
                    context=(attempt_context if first_chunk_emitted else
                             replace(attempt_context, tool_offer=capture.offer)),
                    status=event_type.value,
                    usage=dict(usage),
                    partial_output=first_chunk_emitted,
                    error_code=error_type,
                ))
            self._emit_event(
                ModelSamplingEvent(
                    event=event_type,
                    task_id=self.task_id,
                    trace_id=self.trace_id,
                    request_id=request_id,
                    attempt_id=attempt_id,
                    model_id=self.model_id,
                    provider=self.provider,
                    request_index=request_index,
                    turn_index=turn_index,
                    usage=dict(usage),
                    error_type=error_type,
                    queue_wait_ms=queue_wait_ms,
                    rejection_reason=rejection_reason,
                )
            )

        emit(SamplingEventType.STARTED)
        def cancel_attempt() -> None:
            if not terminal_emitted:
                emit(SamplingEventType.CANCELLED)
                self._finish_result(request_id, "cancelled", error_code="MODEL_CANCELLED")
        self._cancel_attempt = cancel_attempt
        provider_iterator: Any = None
        next_chunk: asyncio.Task[Any] | None = None
        cancel_waiter: asyncio.Task[Any] | None = None
        stream_timeout: float | None = None
        try:
            _raise_if_cancelled(self.request.cancel_token, self.task_id)
            self._check_provider_available()
            if self._open_error is not None:
                open_error, self._open_error = self._open_error, None
                raise open_error
            if self._adapter is None:
                self._adapter = self._adapter_factory(self.model_id)
            policy = self.request.retry_policy
            from services.model_reasoning import validate_reasoning
            validate_reasoning(self.model_id, self._provider, thinking_mode)
            stream_timeout = self._stream_timeout
            if stream_timeout is None:
                stream_timeout = _resolve_request_timeout(self.request)
            use_idle_timeout = self.request.timeout is None and isinstance(
                getattr(self.request.budget, "remaining", None), (int, float),
            )
            loop = asyncio.get_running_loop()
            deadline = loop.time() + stream_timeout
            wait_started = loop.time()
            try:
                self._lease = await self._acquire_slot(deadline, stream_timeout)
            except ModelGatewayTimeoutError:
                queue_wait_ms = (loop.time() - wait_started) * 1000
                rejection_reason = "queue_timeout"
                emit(SamplingEventType.CONCURRENCY_REJECTED)
                raise
            finally:
                queue_wait_ms = (loop.time() - wait_started) * 1000
            # 创建会话和实际开始调用之间可能已被同 Provider 的其他请求熔断。
            self._check_provider_available()
            # Neither preparation nor admission renews the first-chunk budget.
            def check_dispatch() -> float:
                _raise_if_cancelled(self.request.cancel_token, self.task_id)
                if self._closed:
                    raise asyncio.CancelledError
                remaining = self._remaining_timeout(deadline)
                if remaining <= 0:
                    raise ModelGatewayTimeoutError(self.model_id, stream_timeout, "first_chunk")
                return remaining

            # The lease wait can outlive a grant. Prepare the entire outgoing
            # request from the original turn on each attempt, including fallback.
            check_dispatch()
            outgoing = {**kwargs, "messages": messages}
            # Retry projection runs first. The host's authorization boundary
            # also covers single-attempt requests without a routing policy.
            preparer = getattr(type(self._adapter), "tool_preparer", None)
            prepare_tools = self._adapter.tool_preparer if preparer is not None else None
            project = None
            hooks = (policy.prepare_stream if isinstance(policy, ModelRetryPolicy) else None,
                     self.request.prepare_stream)
            for index, prepare in enumerate(hooks):
                if prepare is None:
                    continue
                with projection_slot(index == 0 and prepare_tools is not None) as slot:
                    outgoing = prepare(self, outgoing)
                    if isawaitable(outgoing):
                        try:
                            outgoing = await asyncio.wait_for(outgoing, timeout=self._remaining_timeout(deadline))
                        except asyncio.TimeoutError as error:
                            raise ModelGatewayTimeoutError(self.model_id, stream_timeout, "first_chunk") from error
                if slot.project is not None:
                    project = slot.project
                check_dispatch()
            if project is not None:
                capture.adapter = self._adapter
                capture.model = self._adapter.model_id
                capture.prepared = prepare_tools(outgoing, thinking_mode, reasoning_effort)
                visible = declared_functions(capture.prepared)
                choice = outgoing.get("tool_choice")
                if ((isinstance(choice, dict) and visible.target not in visible.functions)
                        or (choice == "required" and not (visible.functions or visible.hosted))):
                    raise ValueError("TOOL_CHOICE_UNAVAILABLE")
                outgoing = {**outgoing, "messages": project(outgoing["messages"], visible)}
                check_dispatch()
            if skill_context:
                from services.skills.context_budget import assess_context
                assess_context(outgoing["messages"], outgoing.get("tools"),
                               self.effective_context_window, outgoing.get("max_tokens"))

            remaining = check_dispatch()
            if self.request.before_provider is not None:
                self._check_provider_available()
                try:
                    async with asyncio.timeout(remaining):
                        await self.request.before_provider()
                except asyncio.TimeoutError as error:
                    raise ModelGatewayTimeoutError(self.model_id, stream_timeout, "first_chunk") from error
                check_dispatch()
                self._check_provider_available()
            if capture.prepared is not None and (
                self._adapter is not capture.adapter or self._adapter.tool_preparer != prepare_tools
                or self.model_id != attempt_context.model_id
            ):
                raise ValueError("TOOL_DECLARATION_MISMATCH")
            evidence = self.request.dispatch_evidence
            if evidence is not None:
                from services.adapters.dashscope.chat_adapter import uses_deferred_dispatch
                if not uses_deferred_dispatch(self._adapter):
                    # An opaque factory may send synchronously, even before __aiter__.
                    evidence.mark_possible()
                    evidence = None
            self._website_wire.pop("pending", None)
            self._website_wire.pop("summary", None)
            self._website_wire["attempt"] = len(self._attempt_results) + 1
            provider_stream = self._adapter.stream_chat(
                reasoning_effort=reasoning_effort,
                thinking_mode=thinking_mode,
                **outgoing,
            )
            provider_iterator = provider_stream.__aiter__()
            self._provider_iterator = provider_iterator
            while True:
                if self._closed:
                    raise asyncio.CancelledError
                _raise_if_cancelled(self.request.cancel_token, self.task_id)
                remaining = self._remaining_timeout(deadline)
                if remaining <= 0:
                    await self._stop_provider_stream(provider_iterator)
                    raise ModelGatewayTimeoutError(
                        self.model_id,
                        stream_timeout,
                        "first_chunk" if not first_chunk_emitted else "stream",
                    )

                with capture_offer(capture), bind_dispatch(evidence):
                    # The caller may await each SSE frame in a different Task.
                    # Bind only the provider task, never leak across a yield.
                    attempt_token = _attempt_context.set(attempt_context)
                    wire_token = website_wire.current.set(
                        self._website_wire if attempt_context.usage_kind == "website_chat" else None)
                    try:
                        next_chunk = asyncio.create_task(provider_iterator.__anext__())
                    finally:
                        website_wire.current.reset(wire_token)
                        _attempt_context.reset(attempt_token)
                self._next_chunk = next_chunk
                cancel_waiter = _create_cancel_waiter(
                    self.request.cancel_token,
                    self.task_id,
                )
                wait_set: set[asyncio.Task[Any]] = {next_chunk}
                if cancel_waiter is not None:
                    wait_set.add(cancel_waiter)
                done, _ = await asyncio.wait(
                    wait_set,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel_waiter is not None and cancel_waiter in done:
                    await self._stop_provider_stream(provider_iterator, next_chunk)
                    next_chunk = None
                    raise asyncio.CancelledError
                if self._is_cancelled():
                    await self._stop_provider_stream(provider_iterator, next_chunk)
                    next_chunk = None
                    raise asyncio.CancelledError
                if next_chunk not in done:
                    await self._stop_provider_stream(provider_iterator, next_chunk)
                    next_chunk = None
                    raise ModelGatewayTimeoutError(
                        self.model_id,
                        stream_timeout,
                        "first_chunk" if not first_chunk_emitted else "stream",
                    )
                if cancel_waiter is not None and not cancel_waiter.done():
                    cancel_waiter.cancel()
                if cancel_waiter is not None:
                    await asyncio.gather(cancel_waiter, return_exceptions=True)
                    cancel_waiter = None

                try:
                    chunk = next_chunk.result()
                except StopAsyncIteration:
                    next_chunk = None
                    break
                next_chunk = None
                if self._is_cancelled():
                    raise asyncio.CancelledError
                _accumulate_usage(usage, chunk)
                if isinstance(policy, ModelRetryPolicy) and getattr(chunk, "finish_reason", None) in {"content_filter", "safety", "SAFETY"}:
                    from core.exceptions import ValidationError

                    raise ValidationError("模型拒绝了本次请求")
                if not first_chunk_emitted:
                    attempt_context = replace(attempt_context, tool_offer=capture.offer)
                    self._last_attempt_context = attempt_context
                    _set_attempt_context(attempt_context)
                    first_chunk_emitted = True
                    emit(SamplingEventType.FIRST_CHUNK)
                if use_idle_timeout and (self.request.idle_timeout is None or any(
                    getattr(chunk, key, None) for key in ("content", "thinking_content", "tool_calls")
                )):
                    # 活跃流不能被普通模型的 60s 总时限截断；整轮预算仍由
                    # _remaining_timeout 约束。排队与首包仍共享初始 deadline。
                    deadline = loop.time() + stream_timeout
                if isinstance(chunk, StreamChunk):
                    chunk = replace(chunk, attempt_context=attempt_context)
                    record_gateway_chunk(chunk)
                self._output_started = True
                yield chunk
            emit(SamplingEventType.COMPLETED)
        except ModelGatewayTimeoutError as error:
            emit(SamplingEventType.FAILED, error_type=type(error).__name__)
            raise
        except (asyncio.CancelledError, GeneratorExit):
            # A consumer can discard one stream while keeping the chat alive
            # for a newly received user input. The request token still owns
            # terminal cancellation.
            await self._stop_provider_stream(provider_iterator, next_chunk, close_session=self._is_cancelled())
            emit(SamplingEventType.CANCELLED)
            raise
        except Exception as error:
            from core.error_classifier import classify_error

            classified = classify_error(error, model_call=True)
            if classified.error_code in {"RATE_LIMIT", "KIE_RATE_LIMIT"} or _provider_overloaded(error):
                emit(SamplingEventType.PROVIDER_OVERLOADED, error_type=classified.error_code)
            if classified.error_code == "PROVIDER_UNAVAILABLE":
                rejection_reason = "circuit_open"
                emit(SamplingEventType.PROVIDER_REJECTED, error_type=classified.error_code)
            if _is_timeout_error(error):
                await self._stop_provider_stream(provider_iterator)
                timeout_error = ModelGatewayTimeoutError(
                    self.model_id,
                    stream_timeout or 0.0,
                    "provider",
                )
                emit(
                    SamplingEventType.FAILED,
                    error_type=type(timeout_error).__name__,
                )
                raise timeout_error from error
            emit(SamplingEventType.FAILED, error_type=type(error).__name__)
            raise
        finally:
            try:
                if cancel_waiter is not None and not cancel_waiter.done():
                    cancel_waiter.cancel()
                if cancel_waiter is not None:
                    await asyncio.gather(cancel_waiter, return_exceptions=True)
                if provider_iterator is not None:
                    close_iterator = getattr(provider_iterator, "aclose", None)
                    if close_iterator is not None:
                        try:
                            await close_iterator()
                        except Exception:
                            pass
            finally:
                self._release_slot()
                self._provider_iterator = None
                self._next_chunk = None
                self._cancel_attempt = None

    async def _acquire_slot(self, deadline: float, timeout: float) -> ModelConcurrencyLease:
        pending = asyncio.create_task(self._concurrency_gate.acquire())
        self._acquire_task = pending
        cancel_waiter = _create_cancel_waiter(self.request.cancel_token, self.task_id)
        transferred = False
        try:
            waiters = {pending}
            if cancel_waiter is not None:
                waiters.add(cancel_waiter)
            while True:
                done, _ = await asyncio.wait(
                    waiters, timeout=max(0, min(0.05, self._remaining_timeout(deadline))),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if done or self._remaining_timeout(deadline) <= 0:
                    break
                # 沿用进程内熔断器的同步状态；排队时 Provider 变为 OPEN
                # 也能及时退出，不等待无关 Provider 的长流释放槽位。
                self._check_provider_available()
            _raise_if_cancelled(self.request.cancel_token, self.task_id)
            if self._closed or (cancel_waiter is not None and cancel_waiter in done):
                raise asyncio.CancelledError
            if pending not in done or self._remaining_timeout(deadline) <= 0:
                raise ModelGatewayTimeoutError(self.model_id, timeout, "queue")
            lease = pending.result()
            self._lease = lease
            transferred = True
            return lease
        finally:
            for waiter in (pending, cancel_waiter):
                if waiter is not None and not waiter.done():
                    waiter.cancel()
            try:
                await asyncio.gather(*(w for w in (pending, cancel_waiter) if w is not None), return_exceptions=True)
            finally:
                # cancel/timeout 与 acquire 同时完成时，成功得到的 lease
                # 也必须归还；清理期间再次 Task.cancel 不能跳过归还。
                if not transferred and pending.done() and not pending.cancelled() and pending.exception() is None:
                    pending.result().release()
                self._acquire_task = None

    def _release_slot(self) -> None:
        lease, self._lease = self._lease, None
        if lease is not None:
            lease.release()

    def _check_provider_available(self) -> None:
        from services.adapters.factory import MODEL_REGISTRY, DEFAULT_MODEL_ID
        from services.adapters.types import ProviderUnavailableError
        from services.circuit_breaker import is_provider_available

        config = MODEL_REGISTRY.get(self.model_id)
        if config is None and self.provider is not None:
            config = MODEL_REGISTRY.get(DEFAULT_MODEL_ID)
        if config is not None and not is_provider_available(config.provider):
            raise ProviderUnavailableError("Provider circuit is open", provider=config.provider)

    def _record_breaker(self, *, success: bool, error: Exception | None = None) -> None:
        policy = self.request.retry_policy
        if isinstance(policy, ModelRetryPolicy):
            policy.record_breaker(self.model_id, success=success, **({"error": error} if error else {}))
        else:
            # 辅助模型链路同样计入现有 Provider 熔断器，不增加一套统计。
            from services.adapters.factory import MODEL_REGISTRY
            from services.circuit_breaker import get_breaker

            config = MODEL_REGISTRY.get(self.model_id)
            if config is not None:
                breaker = get_breaker(config.provider)
                if success:
                    breaker.record_success()
                else:
                    breaker.record_failure()

    def record_retry_started(
        self,
        *,
        request_id: str,
        previous_attempt_id: str | None = None,
        turn_index: int | None = None,
        request_index: int | None = None,
    ) -> None:
        """沿用 T3 重试关联事件；每个实际 attempt 独占一个 attempt_id。"""
        self._emit_event(
            ModelSamplingEvent(
                event=SamplingEventType.RETRY_STARTED,
                task_id=self.task_id,
                trace_id=self.trace_id,
                request_id=request_id,
                attempt_id=None,
                previous_attempt_id=previous_attempt_id,
                model_id=self.model_id,
                provider=self.provider,
                request_index=self._request_index if request_index is None else request_index,
                turn_index=turn_index,
            )
        )

    def _finish_result(self, request_id: str, status: str, **kwargs: Any) -> None:
        last = self._attempt_results[-1] if self._attempt_results else None
        self.last_result = ModelCallResult(
            request_id=request_id,
            model_id=last.context.model_id if last else self.model_id,
            status=status,
            attempts=tuple(self._attempt_results),
            usage=dict(last.usage) if last else {},
            partial_output=self._output_started and status != "completed",
            **kwargs,
        )
        if status == "failed" and last is not None:
            # attempt FAILED 与逻辑请求最终失败分开记录；不重复创建
            # Langfuse generation，也不把 retry 的中间失败当成最终失败。
            context = last.context
            self._emit_event(ModelSamplingEvent(
                event=SamplingEventType.REQUEST_FAILED,
                request_id=request_id, attempt_id=context.attempt_id,
                model_id=context.model_id, provider=context.provider,
                task_id=context.task_id, trace_id=context.trace_id,
                request_index=context.request_index, turn_index=context.turn_index,
                error_code=self.last_result.error_code, stop_reason=self.last_result.stop_reason,
            ))

    def _valid_retry_model(self, model_id: str | None, policy: ModelRetryPolicy, *, thinking_mode=None) -> bool:
        if not model_id or model_id in policy.context.failed_models or self._adapter_factory is None:
            return False
        from services.adapters.factory import MODEL_REGISTRY

        # 工厂会把未知 ID 静默映射为默认模型；retry 不能借此绕过失败模型排除。
        if model_id not in MODEL_REGISTRY:
            return False
        from services.model_reasoning import supports_off
        return thinking_mode != 'disabled' or supports_off(model_id, MODEL_REGISTRY[model_id].provider)

    async def _await_retry_routing(self, routing: Any) -> Any:
        """路由期间响应同一取消 token/执行预算，不新增退避次数或 deadline。"""
        if self._closed:
            routing.close()
            raise asyncio.CancelledError
        pending = asyncio.create_task(routing)
        self._routing_task = pending
        cancel_waiter = _create_cancel_waiter(self.request.cancel_token, self.task_id)
        try:
            waiters = {pending}
            if cancel_waiter is not None:
                waiters.add(cancel_waiter)
            remaining = getattr(self.request.budget, "remaining", None)
            timeout = float(remaining) if isinstance(remaining, (float, int)) else None
            done, _ = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            _raise_if_cancelled(self.request.cancel_token, self.task_id)
            if cancel_waiter is not None and cancel_waiter in done:
                raise asyncio.CancelledError
            if pending not in done:
                # 原始 Provider 失败已经记录；预算用尽时不给下一 attempt。
                return None
            return pending.result()
        finally:
            for waiter in (pending, cancel_waiter):
                if waiter is not None and not waiter.done():
                    waiter.cancel()
            await asyncio.gather(*(w for w in (pending, cancel_waiter) if w is not None), return_exceptions=True)
            self._routing_task = None

    async def _close_attempt_adapter(self) -> None:
        adapter, self._adapter = self._adapter, None
        if adapter is not None:
            try:
                await adapter.close()
            except Exception:
                # 清理不能掩盖已记录的模型失败或取消。
                pass

    def _next_request_id(self, request_index: int) -> str:
        if request_index == 0 and self.request.request_id:
            return self.request.request_id
        return _new_identifier("request")

    def _emit_event(self, event: ModelSamplingEvent) -> None:
        try:
            self._event_publisher.publish(event)
        except Exception:
            # 采样不能破坏或阻塞既有模型流；不要在该热路径同步记录异常。
            pass

    async def close(self) -> None:
        """幂等关闭 Provider adapter，兼容异常与取消收尾。"""
        if self._closed:
            return
        self._closed = True
        self._website_wire.clear()
        pending = [task for task in (self._acquire_task, self._routing_task) if task is not None]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            await self._stop_provider_stream(self._provider_iterator, self._next_chunk)
        finally:
            self._release_slot()
            if self._cancel_attempt is not None:
                self._cancel_attempt()

    def _is_cancelled(self) -> bool:
        return self._closed or _is_cancelled(self.request.cancel_token, self.task_id)

    def _remaining_timeout(self, deadline: float) -> float:
        remaining = deadline - asyncio.get_running_loop().time()
        budget_remaining = getattr(self.request.budget, "remaining", None)
        if isinstance(budget_remaining, (int, float)):
            remaining = min(remaining, float(budget_remaining))
        return remaining

    async def _stop_provider_stream(
        self,
        provider_iterator: Any,
        next_chunk: asyncio.Task[Any] | None = None,
        *,
        close_session: bool = True,
    ) -> None:
        """Stop the provider attempt; close the adapter on terminal exits."""
        if next_chunk is not None and not next_chunk.done():
            next_chunk.cancel()
        if next_chunk is not None:
            await asyncio.gather(next_chunk, return_exceptions=True)
        if provider_iterator is not None:
            close_iterator = getattr(provider_iterator, "aclose", None)
            if close_iterator is not None:
                try:
                    await close_iterator()
                except Exception:
                    pass
        if close_session:
            self._closed = True
            await self._close_attempt_adapter()


class ModelGateway:
    """永久进程内的模型调用门面。"""

    def __init__(
        self,
        adapter_factory: Callable[..., Any] | None = None,
        event_publisher: SamplingEventPublisher | None = None,
        max_concurrency: int | None = None,
    ) -> None:
        self._adapter_factory = adapter_factory
        self._event_publisher = event_publisher or ObservabilitySamplingEventPublisher()
        self._concurrency_gate = ModelConcurrencyGate(max_concurrency)
        self._sessions: WeakSet[ModelGatewaySession] = WeakSet()
        self._closed = False

    def open_chat(self, request: ModelCallRequest) -> ModelGatewaySession:
        """按现有工厂选择模型并创建一个可复用的 Chat 会话。"""
        if self._closed:
            raise RuntimeError("MODEL_GATEWAY_CLOSED")
        # 让 pre-stream factory 异常也有完整的 request 生命周期；正常会话
        # 的首个 stream 会复用该 request_id，而后续工具回合自行生成新 ID。
        if request.request_id is None:
            request = replace(request, request_id=_new_identifier("request"))
        from config.model_aliases import canonical_model_id
        request = replace(request, model_id=canonical_model_id(request.model_id))
        provider = _resolve_provider(request.model_id)
        if self._adapter_factory is None:
            # 运行时读取模块属性，保留现有测试和配置注入对 factory
            # 的替换能力。
            from services.adapters import factory

            adapter_factory = factory.create_chat_adapter
        else:
            adapter_factory = self._adapter_factory

        factory_kwargs: dict[str, Any] = {
            "org_id": request.org_id,
            "db": request.db,
        }
        if request.timeout is not None:
            factory_kwargs["stream_timeout"] = request.timeout
        elif request.idle_timeout is not None:
            # Provider socket reads must honor the request's stream inactivity limit.
            factory_kwargs["stream_timeout"] = request.idle_timeout
        try:
            adapter = adapter_factory(request.model_id, **factory_kwargs)
        except Exception as error:
            if isinstance(request.retry_policy, ModelRetryPolicy):
                # 同步 open 无法调用异步 IntentRouter。将这个确定的 factory
                # 失败交给首个 attempt 处理，只记录一次失败且不重复建同一模型。
                session = ModelGatewaySession(
                    None, request, event_publisher=self._event_publisher,
                    provider=provider,
                    adapter_factory=lambda model: adapter_factory(model, **factory_kwargs),
                    open_error=error,
                    concurrency_gate=self._concurrency_gate,
                )
                self._sessions.add(session)
                return session
            attempt_id = _new_identifier("attempt")
            _set_attempt_context(ModelAttemptContext(
                task_id=request.task_id,
                trace_id=_resolve_trace_id(request),
                request_id=request.request_id,
                attempt_id=attempt_id,
                model_id=request.model_id,
                provider=provider,
                request_index=0,
            ))
            self._publish_open_failure(
                request=request,
                provider=provider,
                attempt_id=attempt_id,
                error=error,
            )
            raise
        session = ModelGatewaySession(
            adapter,
            request,
            event_publisher=self._event_publisher,
            provider=provider,
            adapter_factory=lambda model: adapter_factory(model, **factory_kwargs),
            concurrency_gate=self._concurrency_gate,
        )
        self._sessions.add(session)
        return session

    async def close(self) -> None:
        """服务退出时停止排队和在途模型流；不修改业务任务状态。"""
        self._closed = True
        await asyncio.gather(*(session.close() for session in tuple(self._sessions)))

    def record_retry_started(
        self,
        *,
        task_id: str,
        model_id: str,
        attempt_context: ModelAttemptContext | None = None,
    ) -> str | None:
        """记录既有重试层已决定的重试，不参与其路由或次数决策。"""
        previous = attempt_context or get_model_attempt_context()
        if previous is None or previous.task_id != task_id:
            return None
        event = ModelSamplingEvent(
            event=SamplingEventType.RETRY_STARTED,
            task_id=previous.task_id,
            trace_id=previous.trace_id,
            request_id=previous.request_id,
            attempt_id=None,
            previous_attempt_id=previous.attempt_id,
            model_id=model_id,
            provider=_resolve_provider(model_id),
            request_index=previous.request_index,
            turn_index=previous.turn_index,
        )
        try:
            self._event_publisher.publish(event)
        except Exception:
            # 采样失败不能影响既有 retry 路径。
            pass
        return previous.request_id

    def _publish_open_failure(
        self,
        *,
        request: ModelCallRequest,
        provider: str | None,
        attempt_id: str,
        error: Exception,
    ) -> None:
        shared = {
            "task_id": request.task_id,
            "trace_id": _resolve_trace_id(request),
            "request_id": request.request_id or _new_identifier("request"),
            "attempt_id": attempt_id,
            "model_id": request.model_id,
            "provider": provider,
            "request_index": 0,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        }
        try:
            self._event_publisher.publish(
                ModelSamplingEvent(event=SamplingEventType.STARTED, **shared)
            )
            self._event_publisher.publish(
                ModelSamplingEvent(
                    event=SamplingEventType.FAILED,
                    error_type=type(error).__name__,
                    **shared,
                )
            )
        except Exception:
            # 观测不能覆盖原始的 adapter factory 异常。
            pass


async def _collect_stream_response(
    session: ModelGatewaySession,
    *,
    messages: list[dict[str, Any]],
    reasoning_effort: str | None = None,
    thinking_mode: str | None = None,
    **kwargs: Any,
) -> Any:
    """收集现有流式边界的文本响应；不引入第二套模型调用协议。"""
    content = ""
    finish_reason: str | None = None
    usage: dict[str, int | float] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
    }
    attempt_context = None
    async for chunk in session.stream_chat(
        messages=messages,
        reasoning_effort=reasoning_effort,
        thinking_mode=thinking_mode,
        **kwargs,
    ):
        attempt_context = getattr(chunk, "attempt_context", None)
        if getattr(chunk, "content", None):
            content += chunk.content
        _accumulate_usage(usage, chunk)
        if getattr(chunk, "finish_reason", None):
            finish_reason = chunk.finish_reason
    return SimpleNamespace(
        attempt_context=attempt_context,
        content=content,
        finish_reason=finish_reason,
        prompt_tokens=int(usage["prompt_tokens"]),
        completion_tokens=int(usage["completion_tokens"]),
        api_credits=usage.get("api_credits"),
        cached_tokens=int(usage.get("cached_tokens", 0)),
        cache_creation_input_tokens=int(usage.get("cache_creation_input_tokens", 0)),
    )


def _accumulate_usage(usage: dict[str, int | float], chunk: Any) -> None:
    """与 Chat execution_engine 一致地聚合每个 StreamChunk 的用量。"""
    usage["prompt_tokens"] += getattr(chunk, "prompt_tokens", 0) or 0
    usage["completion_tokens"] += getattr(chunk, "completion_tokens", 0) or 0
    for key in ("cached_tokens", "cache_creation_input_tokens"):
        value = getattr(chunk, key, 0)
        if type(value) is int and value:
            usage[key] = usage.get(key, 0) + value
    for name, count in (getattr(chunk, "builtin_tool_usage", None) or {}).items():
        key = f"{name}_calls"
        usage[key] = usage.get(key, 0) + count
    credits = getattr(chunk, "credits_consumed", None)
    if credits is not None:
        # Provider credits 是既有最终帧语义，保留最近一次报告值而不在 Gateway 结算。
        usage["api_credits"] = credits


def _resolve_request_timeout(request: ModelCallRequest) -> float:
    if request.timeout is not None:
        return float(request.timeout)
    if request.idle_timeout is not None:
        return float(request.idle_timeout)
    from services.timeout_resolver import resolve_stream_timeout

    return float(resolve_stream_timeout(request.model_id))


def _is_cancelled(token: Any, task_id: str | None) -> bool:
    if token is None:
        return False
    is_set = getattr(token, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    is_signalled = getattr(token, "is_signalled", None)
    if callable(is_signalled) and task_id:
        return bool(is_signalled(task_id))
    return False


def _raise_if_cancelled(token: Any, task_id: str | None) -> None:
    if _is_cancelled(token, task_id):
        raise asyncio.CancelledError


def _create_cancel_waiter(
    token: Any,
    task_id: str | None,
) -> asyncio.Task[Any] | None:
    if token is None:
        return None
    wait = getattr(token, "wait", None)
    if callable(wait):
        return asyncio.create_task(wait())
    if callable(getattr(token, "is_set", None)) or callable(
        getattr(token, "is_signalled", None)
    ):
        return asyncio.create_task(_poll_cancel(token, task_id))
    return None


async def _poll_cancel(token: Any, task_id: str | None) -> None:
    while not _is_cancelled(token, task_id):
        await asyncio.sleep(0.05)


def _is_timeout_error(error: BaseException) -> bool:
    """识别 Provider 已包装的 connect/read timeout，不误判普通错误文本。"""
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (TimeoutError, asyncio.TimeoutError)):
            return True
        if "timeout" in type(current).__name__.lower():
            return True
        current = current.__cause__ or current.__context__
    return False


def _provider_overloaded(error: BaseException) -> bool:
    """只读取结构化 HTTP 状态，不检查可能带正文的异常文本。"""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None) or getattr(error, "status_code", None)
        if str(status) in {"429", "503", "529"}:
            return True
        error = error.__cause__
    return False


def _new_identifier(kind: str) -> str:
    return f"{kind}_{uuid4().hex}"


def _resolve_provider(model_id: str) -> str | None:
    """仅从现有注册表读取 Provider 名称；绝不读取或输出凭据。"""
    try:
        from services.adapters.factory import DEFAULT_MODEL_ID, MODEL_REGISTRY

        config = MODEL_REGISTRY.get(model_id) or MODEL_REGISTRY.get(DEFAULT_MODEL_ID)
        return config.provider.value if config else None
    except Exception:
        return None


def _resolve_trace_id(request: ModelCallRequest) -> str | None:
    if request.trace_id:
        return request.trace_id
    try:
        from services.agent.observability import get_trace_id

        trace_id = get_trace_id()
    except Exception:
        trace_id = ""
    return trace_id or request.task_id


def _set_attempt_context(context: ModelAttemptContext) -> None:
    _attempt_context.set(context)


def get_model_attempt_context() -> ModelAttemptContext | None:
    """读取当前协程最近一次 attempt，仅用于现有 retry 的关联。"""
    return _attempt_context.get()


def record_retry_started(
    *,
    task_id: str,
    model_id: str,
    attempt_context: ModelAttemptContext | None = None,
) -> str | None:
    """给既有 retry 层的窄接口；不改变其任何重试行为。"""
    return get_model_gateway().record_retry_started(
        task_id=task_id,
        model_id=model_id,
        attempt_context=attempt_context,
    )


_MODEL_GATEWAY = ModelGateway()


def get_model_gateway() -> ModelGateway:
    """返回应用进程内唯一的 Chat ModelGateway。"""
    return _MODEL_GATEWAY


__all__ = [
    "ModelCallRequest",
    "ModelAttemptContext",
    "ModelGatewayTimeoutError",
    "ModelRetryPolicy",
    "ModelCallResult",
    "ModelGatewayError",
    "ModelGateway",
    "ModelGatewaySession",
    "get_model_attempt_context",
    "get_model_gateway",
    "record_retry_started",
]
