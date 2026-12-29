"""通用工具循环执行器（ToolLoopExecutor）

当前生产创建者是 ScheduledTaskAgent；ERPAgent 保留自己的内部编排。
行为差异通过 LoopConfig / LoopStrategy / LoopHook 注入，零代码重复。

设计参考：OpenAI Agents SDK Runner / LangGraph StateGraph /
Anthropic Claude Code AgentLoop 的"配置 + 策略 + 中间件"模式。

每次 ScheduledTaskAgent.execute() 构造一个新实例，
对应一次完整的工具循环生命周期，内部维护一个 ToolResultCache。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

from loguru import logger

from services.agent.erp_agent_types import is_context_length_error
from services.agent import scheduled_evidence
from services.agent.file_listing_archive import archive_field
from services.agent.loop_hooks import LoopHook, ToolAuditHook
from services.agent.loop_types import (
    HookContext, LoopConfig, LoopResult, LoopStrategy,
)
from services.tools.result import ToolResult
from services.agent.tool_loop_scope import LoopScope, write_like
from services.agent.tool_result_cache import ToolResultCache

# 产物通道:SandboxExecutor.execute 直接产出 AgentResult.emit_payloads
# (流派 2 多字段 IPC,沙盒 IO 统一协议)
# 此处只聚合 result.emit_payloads → self._emit_payloads,见 _register_result_files


def _model_messages(messages):
    """Archive eligibility belongs to the host, not the adapter protocol."""
    from services.tools.business_facts import with_facts

    projected = []
    for message in messages:
        if '_file_listing_archive' in message or '_retain_receipt' in message or '_business_facts' in message or '_loop_guard' in message:
            message = message.copy()
            message.pop('_file_listing_archive', None)
            message.pop('_retain_receipt', None)
            message.pop('_loop_guard', None)
            facts = message.pop('_business_facts', None)
            if facts and message['role'] == 'tool':
                message['content'] = with_facts(message['content'], facts)
        projected.append(message)
    return projected


class ToolLoopExecutor:
    """通用工具循环执行器

    构造参数：
        adapter:      兼容旧参数名；生产调用方传入 ModelGatewaySession
        executor:     ToolExecutor 实例
        all_tools:    可被自动扩展的全量工具集（仅 strategy.enable_tool_expansion=True 时使用）
        config:       数值配置（max_turns / max_tokens / tool_timeout / ...）
        strategy:     结构性策略（exit_signals / enable_tool_expansion）
        hooks:        Hook 链（progress / audit / temporal validation / failure reflection）
    """

    def __init__(
        self,
        adapter: Any,
        executor: Any,
        all_tools: List[Dict[str, Any]],
        config: LoopConfig,
        strategy: LoopStrategy,
        hooks: List[LoopHook] = None,
        file_registry: Any = None,
        skill_context: bool = False,
    ) -> None:
        # 兼容旧的构造参数名；生产调用方传入的是 ModelGatewaySession。
        self.adapter = adapter
        self.model_gateway = adapter
        self.consumed_attempt = None
        self.skill_context = skill_context
        self.executor = executor
        self.all_tools = all_tools
        self.config = config
        self.strategy = strategy
        self.hooks: List[LoopHook] = list(hooks or [])
        # 会话级读工具缓存（key=tool_name+args_hash → result, TTL 5 分钟）
        self._cache = ToolResultCache()
        self._emit_payloads: List[Dict[str, Any]] = []
        self._collected_artifact_sources: set[tuple] = set()
        # file_registry 已废弃（对齐 Claude 模式后不再需要）
        self._file_registry = None
        # 停止策略：本轮所有工具的原始结果（供 run() 中 classify 使用）
        # 每项: (tool_name, result, audit_status)
        self._scope = LoopScope()
        self._recent_calls: List[str] = []
        self._turn_tool_outcomes: List[Tuple[str, Any, str]] = []
        self._turn_receipts: dict[int, dict] = {}
        self._scheduled = getattr(executor, "execution_mode", None) in ("scheduled", "preflight")
        self._pending_evidence = []
        self._builtin_events: dict[tuple[str, str], dict] = {}

    # ========================================
    # 工具循环主逻辑
    # ========================================

    async def run(
        self,
        messages: List[Dict[str, Any]],
        selected_tools: List[Dict[str, Any]],
        tools_called: List[str],
        hook_ctx: HookContext,
        budget: Any = None,
    ) -> LoopResult:
        """运行工具循环

        Args:
            messages: 对话消息列表（运行过程中会被 mutate）
            selected_tools: 送往网关的候选工具集，扩展对后续请求生效
            tools_called: 已调用工具名列表（运行过程中会被 mutate）
            hook_ctx: Hook 上下文（hook_ctx.messages/tools_called/selected_tools 会同步绑定）
            budget: ExecutionBudget 实例（可选）

        Returns:
            LoopResult: 包含合成文本、token 数、轮次、合成标记
        """
        # 绑定可变状态到 hook_ctx，让 hooks 能读到最新状态
        hook_ctx.messages = messages
        hook_ctx.selected_tools = selected_tools
        hook_ctx.tools_called = tools_called
        hook_ctx.budget = budget
        selected_tools[:] = self.executor.tool_runtime.advertised(
            t["function"]["name"] for t in selected_tools if "function" in t
        )

        accumulated_text = ""
        total_tokens = 0
        is_llm_synthesis = False
        empty_turns = 0
        self._pending_evidence.clear()
        self._recent_calls.clear()
        previous_batch_rejected = False
        context_recovery_used = False
        self._emit_payloads = []
        self._collected_artifact_sources.clear()

        # ── 停止策略：初始化追踪器和配置 ──
        from services.agent.stop_policy import StopPolicyConfig
        stop_config = self.config.stop_config or StopPolicyConfig()
        runtime = self.executor.tool_runtime
        self._scope = LoopScope.restore(messages, runtime)
        stop_reason = ""
        wrap_up_reason = ""
        failure_message = ""
        tool_outcomes: List[Dict[str, Any]] = []

        for turn in range(self.config.max_turns):
            hook_ctx.turn = turn + 1

            if self._scope.check(runtime, budget):
                stop_reason = self._scope.stopped
                break
            should_continue = await self._pre_turn_checks(
                turn, total_tokens, hook_ctx,
            )
            if not should_continue:
                # ExecutionBudget 会在最后一个工具轮次之前预留一次无工具的
                # 最终合成。这个退出不是工具失败，必须进入 _finalize 的正式
                # synthesis 路径；此前这里直接 break，导致已完成的工具结果被
                # 兜底文本覆盖，headless 调用方只能看到 final_synthesis_missing。
                if hook_ctx.budget and hook_ctx.budget.stop_reason == "wrap_up_budget":
                    wrap_up_reason = "wrap_up_budget"
                elif hook_ctx.budget and hook_ctx.budget.stop_reason:
                    stop_reason = hook_ctx.budget.stop_reason
                break

            if self._scope.check(runtime, budget):
                stop_reason = self._scope.stopped
                break
            self._builtin_events.clear()
            try:
                tc_acc, turn_text, turn_tokens, _pt, _ct = await self._stream_one_turn(
                    messages, selected_tools,
                )
            except Exception as stream_err:
                if self._try_recover_from_context_error(
                    stream_err, messages, context_recovery_used, turn,
                ):
                    context_recovery_used = True
                    continue
                raise

            total_tokens += turn_tokens
            for event in self._builtin_events.values():
                tool_outcomes.append(dict(event, turn=hook_ctx.turn))

            if not tc_acc and self._scope.check(runtime, budget):
                stop_reason = self._scope.stopped
                break
            if not tc_acc:
                # 没有 tool_calls — 委托给 helper 决定是否中止/继续
                action, new_text, new_synth, empty_turns = (
                    self._handle_empty_response(
                        turn_text, bool(tools_called or any(
                            row['origin'] == 'local' for row in tool_outcomes)), empty_turns, messages,
                    )
                )
                if action == "break":
                    accumulated_text = new_text
                    is_llm_synthesis = new_synth and bool(new_text.strip())
                    if not is_llm_synthesis and turn + 1 < self.config.max_turns:
                        wrap_up_reason = "empty_response"
                    break
                # action == "continue"
                continue

            completed = list(tc_acc.values())

            from services.tools.argument_validation import ProposalArguments
            proposal = ProposalArguments(completed)
            if self._is_loop_detected(completed, self._recent_calls, proposal):
                if previous_batch_rejected and not failure_message:
                    failure_message = "工具参数连续未通过校验，相关调用未派发，已停止重复尝试。"
                stop_reason = "loop_detected"
                break

            originals = {c["id"]: (c["name"], c.get("arguments")) for c in completed}
            accumulated_text = await self._execute_tools(
                completed, selected_tools, turn_text, hook_ctx,
                turn_prompt_tokens=_pt, turn_completion_tokens=_ct, proposal=proposal,
            )

            # Validation and parallel execution finish in different orders.
            # Keep the sampling order even for repeats, rejections and exits.
            tool_outcomes.extend(self._turn_receipts[id(tc)] for tc in completed if id(tc) in self._turn_receipts)
            previous_batch_rejected = (
                len(self._turn_tool_outcomes) == len(completed)
                and all(status == "not_dispatched" for _, _, status in self._turn_tool_outcomes)
            )

            if self._scope.check(runtime, budget):
                stop_reason = self._scope.stopped
                break
            if self._exit_hit:
                is_llm_synthesis = bool(turn_text.strip())
                break

            failures, local = self._scope.assess(
                runtime, completed, self._records, self._replies, originals, stop_config,
                self.config.max_turns - turn - 1, self._invalid,
            )
            self._scope.record_progress(completed, self._records, self._offer, self._recent_calls)
            self._turn_tool_outcomes.clear()
            if runtime.resource_stop_reason:
                stop_reason = "resource_access_blocked"
                failure_message = "资源范围未通过核验或重复操作未取得进展。"
                break
            if failures:
                stop_reason = "wrap_up_failure"
                wrap_up_reason = "result_class=" + ",".join(sorted({rc.value for rc in failures}))
                failure_message = ("操作待确认或结果尚未核实，请核对原单，不要重复执行。"
                                   if self._scope.pending else "部分工具未能完成，已停止重复尝试。")
                break
            if local:
                from services.handlers.chat.failure_scope import notice
                messages.append(notice())

            logger.info(
                f"ToolLoop turn {turn + 1} | "
                f"tools={[tc['name'] for tc in completed]}"
            )

        return await self._finalize(
            accumulated_text, total_tokens, turn,
            is_llm_synthesis, hook_ctx,
            stop_reason=stop_reason, wrap_up_reason=wrap_up_reason,
            failure_message=failure_message, tool_outcomes=tool_outcomes,
        )

    def _is_loop_detected(
        self,
        completed: List[Dict[str, Any]],
        recent_calls: List[str], proposal=None,
    ) -> bool:
        """循环检测：连续 3 次相同调用判定为死循环。

        副作用：往 recent_calls 追加本次调用 key。
        """
        from services.tools.argument_validation import batch_fingerprint

        call_key = batch_fingerprint(completed, proposal=proposal)
        recent_calls.append(call_key)
        if len(recent_calls) >= 3 and len(set(recent_calls[-3:])) == 1:
            logger.warning(f"ToolLoop loop detected | call={call_key}")
            return True
        return False

    async def _finalize(
        self,
        accumulated_text: str,
        total_tokens: int,
        turn: int,
        is_llm_synthesis: bool,
        hook_ctx: HookContext,
        stop_reason: str = "",
        wrap_up_reason: str = "",
        failure_message: str = "",
        tool_outcomes: List[Dict[str, Any]] | None = None,
    ) -> LoopResult:
        """循环退出后的兜底文本 / wrap_up 合成 / hook 链 + 打包 LoopResult"""
        # ── wrap_up 合成（失败停止或预算预留） ──
        # wrap_up_budget 是预算协议预留给纯文本最终结论的一轮，不表示执行失败；
        # 所以使用 wrap_up_reason 触发合成，但不写入 stop_reason。
        synthesis_reason = wrap_up_reason or stop_reason
        if (synthesis_reason and not is_llm_synthesis and not self._scope.check(self.executor.tool_runtime, hook_ctx.budget)
                and turn + 1 < self.config.max_turns):
            from services.agent.stop_policy import synthesize_wrap_up
            synthesis = await synthesize_wrap_up(
                model_gateway=self.model_gateway,
                messages=_model_messages(hook_ctx.messages),
                emit_payloads=self._emit_payloads,
                reason=synthesis_reason,
                **({"skill_context": True} if self.skill_context else {}),
            )
            if synthesis and synthesis.strip():
                accumulated_text = synthesis
                is_llm_synthesis = True
                logger.info(
                    f"ToolLoop wrap_up synthesis OK | reason={synthesis_reason} | "
                    f"len={len(synthesis)}"
                )
            else:
                logger.warning(
                    f"ToolLoop wrap_up synthesis failed | reason={synthesis_reason}"
                )

        if self._scope.check(self.executor.tool_runtime, hook_ctx.budget):
            stop_reason = self._scope.stopped
            is_llm_synthesis = False
        if not is_llm_synthesis:
            from services.agent.stop_policy import fallback_progress
            logger.warning(
                f"ToolLoop exited without synthesis | "
                f"raw_len={len(accumulated_text)} | turns={turn + 1}"
            )
            progress = fallback_progress([
                {"type": "tool_step", "business_facts": row} for row in tool_outcomes or []
            ])
            accumulated_text = (f"{progress}。未生成完整结论。" if progress
                                else self.config.no_synthesis_fallback_text)
            if self._scope.pending:
                accumulated_text += "请先核对原单，不要重复执行。"
            if not failure_message:
                failure_message = stop_reason or "final_synthesis_missing"

        # Hook 链：合成阶段（LLM 合成时触发）
        if is_llm_synthesis and accumulated_text:
            for hook in self.hooks:
                accumulated_text = await hook.on_text_synthesis(
                    hook_ctx, accumulated_text,
                )
                if self._scope.check(self.executor.tool_runtime, hook_ctx.budget):
                    break

        if is_llm_synthesis and not stop_reason and self._pending_evidence:
            await scheduled_evidence.verify_workspace(
                self.executor.tool_runtime, self._pending_evidence, self._emit_payloads,
            )
        if is_llm_synthesis and self._scope.check(self.executor.tool_runtime, hook_ctx.budget):
            stop_reason = self._scope.stopped
            is_llm_synthesis = False
            accumulated_text = "执行条件已变化，请核对已有进度。"
            failure_message = stop_reason
        return LoopResult(
            text=accumulated_text,
            total_tokens=total_tokens,
            turns=min(turn + 1, self.config.max_turns),
            is_llm_synthesis=is_llm_synthesis,
            emit_payloads=[] if stop_reason in {"execution_unavailable", "resource_access_blocked"} else self._emit_payloads,
            stop_reason=stop_reason,
            wrap_up_reason=wrap_up_reason,
            failure_message=failure_message,
            tool_outcomes=tool_outcomes or [],
        )

    def _try_recover_from_context_error(
        self,
        stream_err: Exception,
        messages: List[Dict[str, Any]],
        already_recovered: bool,
        turn: int,
    ) -> bool:
        """上下文超限时尝试一次性压缩恢复。

        返回 True 表示已恢复（调用方应 continue），False 表示无法恢复（应 raise）。
        """
        if not is_context_length_error(stream_err) or already_recovered:
            return False

        from services.handlers.context_compressor import estimate_tokens

        logger.warning(
            f"ToolLoop context_length_exceeded | "
            f"turn={turn + 1} | attempting recovery (one-shot)"
        )
        notice = {"role": "system", "content": "上下文已压缩。摘要不代表已读取原文或获得新的授权。"}
        target = int(self.config.context_window * self.config.context_recovery_target)
        if not self._compact_context(messages, target - estimate_tokens([notice])):
            return False
        messages.append(notice)
        return True

    @staticmethod
    def _compact_context(messages, target):
        from services.handlers.context_compressor import compact_stale_tool_results, estimate_tokens

        # A scheduled run has one live request. Archive tool payloads within
        # their original pairs, never the request or the operation identities.
        if estimate_tokens(_model_messages(messages)) > target:
            compact_stale_tool_results(messages)
        return estimate_tokens(_model_messages(messages)) <= target

    def _handle_empty_response(
        self,
        turn_text: str,
        attempted_tool: bool,
        empty_turns: int,
        messages: List[Dict[str, Any]],
    ) -> Tuple[str, str, bool, int]:
        """处理 LLM 没调任何工具的情况。

        返回 (action, accumulated_text, is_llm_synthesis, empty_turns)
        action: "break" → 应中止循环；"continue" → 应继续下一轮
        """
        # An argument rejection is an attempt for sampling, never proof of delivery.
        if self.strategy.force_tool_use_first and not attempted_tool and not getattr(self, "_builtin_executed", False):
            empty_turns += 1
            logger.info(
                f"ToolLoop skip empty turn #{empty_turns} | "
                f"text={turn_text[:50] if turn_text else '(empty)'}"
            )
            if empty_turns >= 2:
                # 连续 2 次空响应：有文字就用，没文字就中止
                if turn_text:
                    return "break", turn_text, True, empty_turns
                return "break", "", False, empty_turns
            if turn_text:
                messages.append({"role": "assistant", "content": turn_text})
            return "continue", "", False, empty_turns

        # 允许直接回复 或 已调过工具 → 干净的合成结果
        return "break", turn_text, True, empty_turns

    def _register_result_files(self, result: Any, tool_name: str) -> None:
        """统一注册 emit_payloads(ToolOutput / AgentResult 共用)。
        Agent (ImageAgent/media_tool 等) 直接产 result.emit_payloads,
        此处聚合到 self._emit_payloads。
        """
        from services.handlers.emit_payloads import collect_agent_result_payloads

        source = result.artifact_source if isinstance(result, ToolResult) else None
        if source is not None and source in self._collected_artifact_sources:
            return
        payloads = result.collect_payloads("tool_loop") if isinstance(result, ToolResult) else collect_agent_result_payloads(result)
        if payloads:
            self._emit_payloads.extend(payloads)
            if source is not None:
                self._collected_artifact_sources.add(source)

    async def _pre_turn_checks(
        self,
        turn: int,
        total_tokens: int,
        hook_ctx: HookContext,
    ) -> bool:
        """循环开头的护栏 + 上下文压缩 + 进度推送 hook。

        返回 True 表示当前 turn 可以继续；False 表示应 break 出循环。
        """
        from services.handlers.context_compressor import estimate_tokens

        # 全局时间预算检查
        if hook_ctx.budget and not hook_ctx.budget.check_or_log(
            f"turn={turn + 1}"
        ):
            return False

        # 上下文压缩：基于模型窗口大小（对标大厂：每轮压缩到窗口内）
        estimated = estimate_tokens(_model_messages(hook_ctx.messages))
        threshold = int(
            self.config.context_window * self.config.context_compression_threshold
        )
        if estimated > threshold:
            logger.info(
                f"ToolLoop context compress | tokens={estimated} | "
                f"threshold={threshold}"
            )
            if not self._compact_context(hook_ctx.messages, threshold):
                raise RuntimeError("SCHEDULED_CONTEXT_BUDGET_EXCEEDED")

        # Hook 链：每轮开始（进度推送等）
        for hook in self.hooks:
            await hook.on_turn_start(hook_ctx)

        return True

    async def _stream_one_turn(
        self,
        messages: List[Dict[str, Any]],
        selected_tools: List[Dict[str, Any]],
    ) -> Tuple[Dict[int, Dict[str, Any]], str, int, int, int]:
        """流式调用 LLM 一轮，聚合 tool_calls + content + tokens。

        返回 (tc_acc, turn_text, turn_tokens, prompt_tokens, completion_tokens)。
        """
        tc_acc: Dict[int, Dict[str, Any]] = {}
        turn_text = ""
        turn_tokens = 0
        _prompt_tokens = 0
        _completion_tokens = 0
        self.consumed_attempt = None
        self._last_provider_output = None
        self._last_reasoning_content = ""
        self._builtin_executed = False
        events = {}
        self._builtin_events.clear()
        from services.adapters.dashscope.responses import CACHE_MODELS

        async for chunk in self.model_gateway.stream_chat(
            messages=_model_messages(messages), tools=selected_tools, temperature=0.1,
            **({"skill_context": True} if self.skill_context else {}),
            thinking_mode=self.config.thinking_mode,
            enable_builtin_tools=True,
        ):
            attempt = getattr(chunk, "attempt_context", None)
            if tc_acc and attempt is not self.consumed_attempt:
                raise RuntimeError("MODEL_TOOL_ATTEMPT_CHANGED")
            if attempt is not self.consumed_attempt:
                events.clear()
            self.consumed_attempt = attempt
            event = getattr(chunk, "builtin_tool_event", None)
            if isinstance(event, dict):
                events[event['name'], event['id']] = event
            if isinstance(getattr(chunk, "provider_output", None), dict):
                self._last_provider_output = chunk.provider_output
            if getattr(chunk, "thinking_content", None) and getattr(self.model_gateway, "model_id", "") in CACHE_MODELS:
                self._last_reasoning_content += chunk.thinking_content
            if chunk.content:
                turn_text += chunk.content
            if chunk.tool_calls:
                for tc_delta in chunk.tool_calls:
                    idx = tc_delta.index
                    if idx not in tc_acc:
                        tc_acc[idx] = {"id": "", "name": "", "arguments": ""}
                    entry = tc_acc[idx]
                    if tc_delta.id:
                        entry["id"] = tc_delta.id
                    if tc_delta.name:
                        entry["name"] = tc_delta.name
                    if tc_delta.arguments_delta:
                        entry["arguments"] += tc_delta.arguments_delta
            if chunk.prompt_tokens or chunk.completion_tokens:
                # 与 Chat execution_engine 的累计语义对齐：Provider 可能在
                # 多个 StreamChunk 报告 usage，不能只保留最后一帧。
                _prompt_tokens += chunk.prompt_tokens or 0
                _completion_tokens += chunk.completion_tokens or 0
                turn_tokens = _prompt_tokens + _completion_tokens

        from services.agent.tool_loop_helpers import builtin_outcome
        from services.model_tool_offer import consumed_functions
        sources = {}
        hosted = consumed_functions(self.consumed_attempt).hosted if events else ()
        for key, event in events.items():
            row, links = builtin_outcome(event, self.consumed_attempt, hosted)
            if self._scheduled:
                scheduled_evidence.hosted_evidence(row, self.consumed_attempt)
            self._builtin_events[key] = row
            if row['status'] == 'completed':
                self._builtin_executed = True
                sources.update(links)
        if sources:
            from services.handlers.chat.builtin_tools import source_text
            turn_text += source_text(sources)
        return tc_acc, turn_text, turn_tokens, _prompt_tokens, _completion_tokens

    # ========================================
    # 写操作确认（Phase 3 B5）
    # ========================================

    async def _request_user_confirm(
        self,
        tool_name: str,
        args: Dict[str, Any],
        tool_call_id: str,
        hook_ctx: HookContext,
    ) -> str | None:
        """向前端发起写操作确认，等待用户响应。

        Returns:
            None = 用户确认（继续执行）
            str = 拒绝/超时的提示文本（跳过执行）
        """
        if not hook_ctx.task_id:
            return "⚠ 无可用确认通道，操作未执行。"

        waiter = None
        try:
            from schemas.websocket_builders import build_tool_confirm_request, local_confirmation_window
            from services.websocket_manager import ws_manager

            tool_call_id, expires_at = local_confirmation_window(60)
            waiter = asyncio.create_task(ws_manager.wait_for_confirm(
                tool_call_id, timeout=60.0, task_id=hook_ctx.task_id,
                conversation_id=hook_ctx.conversation_id, actor_user_id=hook_ctx.user_id,
                org_id=hook_ctx.org_id or None, expires_at=expires_at, raise_on_timeout=True,
            ))
            await asyncio.sleep(0)  # register before publishing the request
            await ws_manager.send_to_task_or_user(
                hook_ctx.task_id,
                hook_ctx.user_id,
                build_tool_confirm_request(
                    task_id=hook_ctx.task_id,
                    conversation_id=hook_ctx.conversation_id,
                    message_id="",
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    arguments=args,
                    description=f"AI 要执行写操作: {tool_name}",
                    safety_level="dangerous",
                    timeout=60, expires_at=expires_at,
                ),
                org_id=hook_ctx.org_id or None,
            )

            approved = await waiter
            if approved is True:
                logger.info(
                    f"Tool confirm approved | tool={tool_name} | "
                    f"tool_call_id={tool_call_id}"
                )
                return None  # 继续执行

            if approved is not False:
                return "⚠ 无法核实确认结果，操作未执行。"
            logger.info(
                f"Tool confirm rejected | tool={tool_name} | "
                f"tool_call_id={tool_call_id}"
            )
            return (
                f"⚠ 用户已拒绝写操作 {tool_name}。"
                f"请告知用户操作未执行，询问是否需要重新确认。"
            )
        except asyncio.TimeoutError:
            return "⚠ 确认已超时，操作未执行。"
        except Exception as e:
            logger.warning(
                f"Tool confirm error | tool={tool_name} | error={e}"
            )
            return "⚠ 确认失败，操作未执行。"
        finally:
            if waiter is not None:
                if not waiter.done():
                    waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)


    # ========================================
    # 单轮工具执行
    # ========================================

    async def _execute_tools(
        self,
        completed: List[Dict[str, Any]],
        selected_tools: List[Dict[str, Any]],
        turn_text: str,
        hook_ctx: HookContext,
        turn_prompt_tokens: int = 0,
        turn_completion_tokens: int = 0,
        proposal=None,
    ) -> str:
        """执行一轮工具调用（含退出信号短路、缓存、超时、hook 触发、自动扩展）"""
        messages = hook_ctx.messages
        tools_called = hook_ctx.tools_called
        self._turn_tool_outcomes.clear()  # 清空上一轮残留
        self._turn_receipts.clear()
        self._records = {}
        self._invalid = {}
        from services.tools.argument_validation import ProposalArguments
        from services.handlers.chat.tool_argument_repairs import _target, _operation
        self._scope.proposal = proposal = proposal or ProposalArguments(completed)
        runtime = self.executor.tool_runtime
        guards = {}

        def record(tc, result, status, facts=None):
            self._records[tc["id"]] = result, status
            self._turn_tool_outcomes.append((tc['name'], result, status))
            self._turn_receipts[id(tc)] = dict(
                origin='local', turn=hook_ctx.turn,
                attempt_id=getattr(self.consumed_attempt, 'attempt_id', None),
                tool_name=tc['name'], tool_call_id=tc['id'], status=status,
                **(facts or dict(dispatch='not_started', business_status='not_started', coverage='unknown')),
            )
            if self._scheduled:
                scheduled_evidence.remember(self._pending_evidence, self._turn_receipts[id(tc)], result)

        asst_msg: Dict[str, Any] = {
            "role": "assistant", "content": turn_text or None,
        }
        asst_msg["tool_calls"] = [
            {
                "id": tc["id"], "type": "function",
                "function": {"name": tc["name"], "arguments": tc["arguments"]},
            }
            for tc in completed
        ]
        if getattr(self, "_last_provider_output", None):
            asst_msg["_dashscope_output"] = self._last_provider_output
        if getattr(self, "_last_reasoning_content", ""):
            asst_msg["reasoning_content"] = self._last_reasoning_content
        ids = [tc["id"] for tc in completed]
        if any(not isinstance(key, str) or not key.strip() for key in ids) or len(set(ids)) != len(ids):
            raise ValueError("Missing or duplicate tool call ID")
        # Hooks may append context; publish the complete protocol block ahead of it.
        insertion = len(messages)
        replies = self._replies = {}
        steer_message = None

        def steered():
            nonlocal steer_message
            if hook_ctx.task_id and not steer_message:
                from services.websocket_manager import ws_manager
                steer_message = ws_manager.check_steer(hook_ctx.task_id)
            return bool(steer_message)

        def unstarted(tc, reason, *, result=None, status="not_dispatched"):
            replies[tc["id"]] = {"role": "tool", "tool_call_id": tc["id"], "content": reason}
            record(tc, result, status)
            guard = self._scope.observe(tc, result, status, runtime)
            if guard and status != "not_dispatched":
                replies[tc["id"]]["_loop_guard"] = guard

        # ============================================================
        # 阶段 1：预处理（串行）
        # 退出信号短路 / JSON 解析 / 安全检查 / 参数校验
        # 通过的工具收集到 ready 列表，待并行执行
        # ============================================================
        from services.tools import ToolCall
        from services.model_tool_offer import consumed_functions
        from services.agent.tool_args_validator import missing_contract, validate_tool_args
        offer = self._offer = consumed_functions(self.consumed_attempt)

        accumulated = turn_text
        from services.tools.model_contracts import ModelArgumentError, decode_model_arguments

        ready: List[Tuple[Dict, str, Dict]] = []  # (tc, tool_name, args)
        self._exit_hit = False
        exit_call = None

        for tc in completed:
            tool_name = tc["name"]
            schema = offer.functions.get(tool_name, {}).get("parameters")
            if schema is None:
                accumulated = missing_contract(tool_name, offer.unavailable)
                unstarted(tc, accumulated)
                continue
            try:
                args = decode_model_arguments(tool_name, tc.get("arguments"), schema, proposal=proposal, call=tc)
            except ModelArgumentError as error:
                self._invalid[tc["id"]] = _target(tool_name)
                accumulated = str(error)
                unstarted(tc, accumulated)
                continue

            # 保留模型原参数，按当次公开合同校验。
            try:
                self.executor.tool_runtime.check_argument_scope(args)
            except PermissionError as error:
                from services.tools.feedback import classify, feedback
                denial = feedback(classify(error, handler_started=False), "not_started", model=True)
                unstarted(tc, denial, result=denial, status="error")
                accumulated = denial
                continue
            args, validation_error = validate_tool_args(
                tool_name, args, offer.functions, model_entrypoint=True,
            )
            if validation_error:
                self._invalid[tc["id"]] = _target(tool_name, _operation(args, schema))
                unstarted(tc, validation_error)
                accumulated = validation_error
                continue

            if tool_name in self.strategy.exit_signals:
                for other in completed:
                    if other is not tc and other["id"] not in replies:
                        unstarted(other, "本轮退出，未派发此调用。")
                ready.clear()
                exit_call = tc
                break
            ready.append((tc, tool_name, args))

        # ============================================================
        # 阶段 2：执行（并行，对齐 LangGraph ToolNode asyncio.gather）
        # 单工具走快路径，多工具 gather 并行
        # ============================================================
        from services.agent.tool_loop_helpers import invoke_tool_result_with_cache, outcome_facts

        async def _invoke_safe(
            tc: Dict, tool_name: str, args: Dict,
        ) -> Tuple[Dict, str, Dict, Any, str, bool, int]:
            """安全执行单个工具，异常不扩散（对齐行业 return_exceptions 模式）"""
            try:
                r, status, cached, ms = await invoke_tool_result_with_cache(
                    self.executor, self._cache, tool_name, args,
                    hook_ctx.budget, self.config.tool_timeout, call_id=tc["id"],
                )
                return tc, tool_name, args, r, status, cached, ms
            except Exception as e:
                from services.conversation_state import ConversationPauseRequested
                if isinstance(e, ConversationPauseRequested):
                    raise
                logger.opt(exception=True).error(f"ToolLoop parallel error | tool={tool_name} | error={e}")
                from services.tools.feedback import classify, feedback
                return tc, tool_name, args, feedback(classify(e), "uncertain", model=True), "error", False, 0

        by_id = {tc["id"]: (tc, name, args) for tc, name, args in ready}
        finished = {}
        audited = set()
        collected = set()
        image_blocks = []

        async def invoke(entry):
            # A sibling can interrupt gather after this handler has returned.
            result = await _invoke_safe(*entry)
            finished[entry[0]["id"]] = result

        try:
            if exit_call is not None:
                if steered():
                    unstarted(exit_call, "用户已补充要求，本轮未退出。")
                else:
                    self._exit_hit = True
                    replies[exit_call["id"]] = {"role": "tool", "tool_call_id": exit_call["id"], "content": "OK"}
                    accumulated = turn_text or ""

            from services.handlers.chat.content_tools import dependent_ids, references_lookup
            from services.tools.argument_validation import batch_fingerprint

            # A sibling result is not materialized yet, regardless of order.
            # A read cannot consume its own result. Keep prior failed IDs and
            # ambiguous self-references in writes under the original barrier.
            waiting = set()
            sources = set(ids)
            for tc, name, args in ready:
                providers = sources if write_like(runtime.registry.get(name), args) else sources - {tc["id"]}
                if references_lookup(args, providers | self._scope.blocked):
                    waiting.add(tc["id"])
            blocked = dependent_ids(completed, waiting | set(replies), proposal_arguments=proposal)
            planned = runtime.batches(
                ToolCall(tc["id"], name, args) for tc, name, args in ready
            ) if ready else ()
            from services.agent.stop_policy import StopPolicyConfig
            limit = (self.config.stop_config or StopPolicyConfig()).max_same_error_retries
            # Parallel calls reserve slots before dispatch. Carry failed slots
            # and explicit refusals into later serial batches of this proposal.
            attempts = dict(self._scope.tracker.attempts)
            barred = self._scope.barred.copy()
            for _, batch in planned:
                reserved = set()
                entries = []
                for call in batch:
                    tc, name, args = by_id[call.call_id]
                    if self._scope.check(runtime, hook_ctx.budget):
                        unstarted(tc, "执行条件已失效，本项未派发。")
                        continue
                    if call.call_id in blocked:
                        unstarted(tc, "本项依赖尚未核实的结果，未派发。")
                        continue
                    fingerprint = batch_fingerprint([tc], proposal=proposal)
                    if fingerprint in barred or attempts.get(fingerprint, 0) > limit:
                        unstarted(tc, "原操作不允许再次尝试，未派发。")
                        continue
                    spec = runtime.registry.get(name)
                    if write_like(spec, args):
                        if (self._scope.awaiting(tc, runtime)
                                or fingerprint in reserved or fingerprint in self._scope.writes):
                            unstarted(tc, "请核对原操作回执，本项未重复派发。")
                            continue
                        reserved.add(fingerprint)
                    attempts[fingerprint] = attempts.get(fingerprint, 0) + 1
                    entries.append((tc, name, args))
                if not entries:
                    continue
                for tc, name, args in entries:
                    if steered():
                        break
                    for hook in self.hooks:
                        await hook.on_tool_start(hook_ctx, name, args)
                if steered():
                    for tc, _, _ in entries:
                        unstarted(tc, "用户已补充要求，此调用尚未派发。")
                    continue
                if self._scope.check(runtime, hook_ctx.budget):
                    for tc, _, _ in entries:
                        unstarted(tc, "执行条件已失效，本项未派发。")
                    continue
                tools_called.extend(name for _, name, _ in entries)
                if len(entries) == 1:
                    await invoke(entries[0])
                else:
                    from services.tools.runtime import run_parallel
                    await run_parallel(invoke(entry) for entry in entries)
                for tc, _, _ in entries:
                    _, _, _, result, status, _, _ = finished[tc["id"]]
                    guard = guards[tc["id"]] = self._scope.observe(tc, result, status, runtime)
                    if guard.get("barred"):
                        barred.add(guard["barred"])
                    if not guard.get("blocked"):
                        attempts[batch_fingerprint([tc], proposal=proposal)] -= 1
                blocked = dependent_ids(completed, blocked | (self._scope.blocked & set(ids)), proposal_arguments=proposal)

            results = [finished[key] for key in ids if key in finished]
            for idx, (tc, tool_name, args, result, audit_status, is_cached, elapsed_ms) in enumerate(results):
                now_iso = datetime.now(timezone.utc).isoformat()

                # Both projections and artifacts come from the same live envelope.
                if isinstance(result, ToolResult):
                    warnings = result.validation_issues()
                    if warnings:
                        logger.warning(f"ToolOutput validation | tool={tool_name} | issues={warnings}")
                content = result.model_content("tool_loop") if isinstance(result, ToolResult) else result or ""
                collected.add(tc["id"])
                self._register_result_files(result, tool_name)
                is_truncated = False
                # Preserve the old AgentResult projection/budget; stage plain text only.
                if not isinstance(result, ToolResult) or result.kind == "string":
                    from services.agent.tool_result_envelope import wrap_for_erp_agent, PERSISTED_OUTPUT_TAG
                    content = wrap_for_erp_agent(tool_name, content, tight=False)
                    is_truncated = bool(content and (PERSISTED_OUTPUT_TAG in content or "⚠ 输出过长" in content))
                    if isinstance(result, ToolResult):
                        result = result.with_model_content("tool_loop", content, truncated=is_truncated)

                facts = outcome_facts(result)

                message = {"role": "tool", "tool_call_id": tc["id"],
                           "timestamp": now_iso, "content": content, "_business_facts": facts}
                if isinstance(result, ToolResult):
                    # Preserve the original model projection, including any
                    # recovery locator. Never infer acceptance from stdout.
                    message.update(archive_field(tool_name, result.raw))
                    artifacts = result.artifacts
                    if (artifacts.emit_payloads or artifacts.file_ref or guards[tc["id"]].get("pending")
                            or result.metadata.get("accepted") is True):
                        message["_retain_receipt"] = True
                if guards[tc["id"]]:
                    message["_loop_guard"] = guards[tc["id"]]
                replies[tc["id"]] = message
                accumulated = content
                if isinstance(result, ToolResult):
                    image_blocks.extend(result.model_image_blocks)

                # 停止策略：记录本轮工具结果（供 run() 中 classify 使用）
                record(tc, result, audit_status, facts)

                # Hook 链：单工具执行后（审计 + 失败反思等）
                for hook in self.hooks:
                    # Steering cannot discard evidence that constrains later
                    # synthesis, even when ordinary progress hooks are skipped.
                    if (steered() and not isinstance(hook, ToolAuditHook)
                            and not getattr(hook, "retain_on_steer", False)):
                        continue
                    if isinstance(hook, ToolAuditHook):
                        audited.add(tc["id"])  # reserve before await; audit failure is not a retry
                    await hook.on_tool_end(
                        hook_ctx, tool_name, args, result,
                        audit_status, elapsed_ms,
                        is_cached, is_truncated, tc["id"],
                        # These are model-turn totals, not per-tool usage. Attribute
                        # them once even when a turn dispatches several tools.
                        turn_prompt_tokens=turn_prompt_tokens if idx == 0 else 0,
                        turn_completion_tokens=turn_completion_tokens if idx == 0 else 0,
                    )

                # A change affects future suggestions, never the original receipt.
                if not steered() and self.strategy.enable_tool_expansion:
                    selected_tools[:] = self.executor.tool_runtime.advertised(
                        (t["function"]["name"] for t in selected_tools),
                        discovered_names=(tool_name,),
                    )

            if not self._exit_hit:
                steered()
            messages[insertion:insertion] = [asst_msg, *(replies[key] for key in ids)]
            if image_blocks:
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": "[系统：以下是工具返回的图片]"}, *image_blocks,
                ]})
            if steer_message:
                replies[ids[-1]].setdefault("_loop_guard", {})["input_changed"] = True
                self._recent_calls.clear()
                messages.append({"role": "system", "content": (
                    "以上回执只说明原要求下的执行状态，不能证明已满足新要求。按最新要求判断是否仍适用，"
                    "不得重复已完成的操作，受理或状态未知的先核对原单。"
                )})
                messages.append({"role": "user", "content": steer_message})
                accumulated = ""
        except (Exception, asyncio.CancelledError):
            if steer_message:
                # check_steer consumes the signal. Keep it in this turn even if
                # projection fails, without overwriting a later listener.
                self._recent_calls.clear()
                messages.extend([
                    {"role": "system", "content": "原工具回执未完整写入。先核对原单，不得据此重发操作。"},
                    {"role": "user", "content": steer_message},
                ])
            # Only returned calls are known. Never infer cancellation or non-dispatch
            # for the interrupted ones, and never replace the original exception.
            results = [finished[key] for key in ids if key in finished]
            for idx, (tc, name, args, result, status, cached, ms) in enumerate(results):
                key = tc["id"]
                if id(tc) not in self._turn_receipts:
                    try:
                        facts = outcome_facts(result)
                    except Exception:
                        # Broken metadata must not turn an observed return into
                        # an unstarted call or suppress the original interruption.
                        facts = outcome_facts(None)
                    record(tc, result, status, facts)
                if key not in collected:
                    try:
                        self._register_result_files(result, name)
                    except Exception:
                        logger.warning("tool_artifact_collection_failed | tool={}", name)
                if key not in audited:
                    for hook in self.hooks:
                        if isinstance(hook, ToolAuditHook):
                            try:
                                await hook.on_tool_end(
                                    hook_ctx, name, args, result, status, ms, cached, False, key,
                                    turn_prompt_tokens=turn_prompt_tokens if idx == 0 else 0,
                                    turn_completion_tokens=turn_completion_tokens if idx == 0 else 0,
                                )
                            except (Exception, asyncio.CancelledError):
                                logger.warning("tool_audit_interrupted | tool={}", name)
            raise
        return accumulated
