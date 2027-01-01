"""
DashScope Chat 适配器

通过阿里云百炼 OpenAI 兼容接口调用第三方模型。
支持：DeepSeek V3.2/R1、Qwen3.8-Max/Flash、Kimi-K2.5、GLM-5。
"""

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
import regex
from loguru import logger

from .responses import BUILTIN_TOOLS, CACHE_MODELS, ResponseProviderError, ResponseStream, chat_messages, response_input, response_tools, stable_tools, usage_fields

from services.public_output import PublicOutput
from services.model_cache_usage import record_usage
from services.agent.observability.website_wire import accepted
from services.model_tool_offer import (
    declare_tools, post_with_offer, prepared_declaration, stream_with_offer, with_response_offer,
)
from ..base import (
    BaseChatAdapter,
    ChatResponse,
    CostEstimate as BaseCostEstimate,
    ModelProvider,
    StreamChunk,
    ToolCallDelta,
)


# An internal identity marker cannot be selected via JSON or website sampling options.
DESKTOP_SAMPLING = object()
STRICT_JSON_MODELS = frozenset({"qwen3.8-max", "qwen3.8-flash"})

# ============================================================
# 模型定价配置（积分/百万 token）
# ============================================================

@dataclass
class DashScopeModelPricing:
    """单个模型的积分定价"""
    credits_per_1m_input: int
    credits_per_1m_output: int


DASHSCOPE_PRICING: Dict[str, DashScopeModelPricing] = {
    "deepseek-v3.2": DashScopeModelPricing(credits_per_1m_input=29, credits_per_1m_output=113),
    "deepseek-r1": DashScopeModelPricing(credits_per_1m_input=57, credits_per_1m_output=225),
    "qwen3.8-max": DashScopeModelPricing(credits_per_1m_input=170, credits_per_1m_output=510),
    "qwen3.8-flash": DashScopeModelPricing(credits_per_1m_input=12, credits_per_1m_output=39),
    "kimi-k2.5": DashScopeModelPricing(credits_per_1m_input=57, credits_per_1m_output=295),
    "glm-5": DashScopeModelPricing(credits_per_1m_input=57, credits_per_1m_output=253),
}

# 默认超时（秒）— 当工厂未传入 stream_timeout 时的兜底值
_DEFAULT_STREAM_TIMEOUT = 120.0
CONNECT_TIMEOUT = 15.0


class _ToolContent:
    """Isolate reserved XML before public framing, independently of SSE cuts."""

    _tag = regex.compile(r"<(/?)(parameter|function|invoke)(?=[\s=>/])", regex.I)

    def __init__(self):
        self.public = PublicOutput()
        self.pending = ""
        self.redacted = False
        self.hidden = None
        self.depth = 0
        self.tag = False
        self.opening = False
        self.slash = False

    def finish(self):
        tail = self.pending if not self.depth else ""
        self.pending = ""
        return tail

    def feed(self, delta):
        if not delta or self.public.opened:
            return delta
        text = self.pending + delta
        self.pending = ""
        parts = []
        pos = 0
        while pos < len(text):
            if self.tag:
                end = text.find(">", pos)
                if end == -1:
                    self.slash = text.endswith("/")
                    break
                if self.opening and (self.slash if end == pos else text[end - 1] == "/"):
                    self.depth -= 1
                self.tag = False
                pos = end + 1
                continue
            match = self._tag.search(text, pos, partial=True)
            end = match.start() if match else len(text)
            if not self.depth:
                prefix = text[pos:end]
                if self.redacted and prefix:
                    prefix = self.public.after_redaction(prefix)
                    self.redacted = False
                self.public.feed(prefix)
                if self.public.opened:
                    parts.append(prefix + text[end:])
                    break
                parts.append(prefix)
            if not match or match.partial:
                # Only a possible reserved tag name survives across frames.
                self.pending = text[end:]
                break
            self.redacted = True
            name = match[2].lower()
            if not self.depth:
                self.hidden = name
            if name == self.hidden:
                self.depth = max(0, self.depth + (-1 if match[1] else 1))
            self.opening = name == self.hidden and not match[1]
            self.slash = False
            self.tag = True
            pos = match.end()
        return "".join(parts) or None


class DashScopeChatAdapter(BaseChatAdapter):
    """
    DashScope Chat 适配器

    通过 OpenAI 兼容 API 调用百炼平台上的模型。
    复用同一客户端，支持 Chat Completions 与 Responses 内置工具协议。
    """

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
        stream_timeout: Optional[float] = None,
        builtin_tools_enabled: bool = True,
        session_cache_enabled: bool = True,
    ):
        from config.model_aliases import canonical_model_id
        super().__init__(canonical_model_id(model))
        self._builtin_tools_enabled = builtin_tools_enabled
        self._session_cache_enabled = session_cache_enabled
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._stream_timeout = stream_timeout or _DEFAULT_STREAM_TIMEOUT
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        """获取或创建 HTTP 客户端"""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                timeout=httpx.Timeout(
                    connect=CONNECT_TIMEOUT,
                    read=self._stream_timeout,
                    write=30.0,
                    pool=30.0,
                ),
            )
        return self._client

    @property
    def provider(self) -> ModelProvider:
        return ModelProvider.DASHSCOPE

    @property
    def supports_streaming(self) -> bool:
        return True

    @property
    def supports_builtin_search(self) -> bool:
        return self._builtin_tools_enabled and bool(BUILTIN_TOOLS.get(self._model_id))

    @property
    def effective_context_window(self) -> int | None:
        # Responses reserves approximately 20% for tool execution and generation.
        return 800_000 if self.supports_builtin_search and self._model_id in CACHE_MODELS else None

    @property
    def tool_preparer(self):
        # Wrapped/overridden streams cannot promise to use the same encoder.
        return self._prepare_tools if uses_deferred_dispatch(self) else None

    def _uses_responses(self, kwargs):
        return (kwargs.get("enable_builtin_tools", False) and self.supports_builtin_search
                and any(tool.get("type") == "function" and tool.get("function", {}).get("name") == "web_search"
                        for tool in kwargs.get("tools") or ()))

    def _chat_tools(self, kwargs):
        tools = kwargs.get("tools")
        if not tools:
            return {}
        fields = {"tools": stable_tools(tools) if self._model_id in CACHE_MODELS else tools}
        if kwargs.get("tool_choice") is not None:
            fields["tool_choice"] = kwargs["tool_choice"]
        return fields

    def _response_tools(self, kwargs, effort):
        builtins = BUILTIN_TOOLS[self._model_id]
        # web_extractor is rejected by Bailian in non-thinking mode.
        if effort == "none":
            builtins = tuple(name for name in builtins if name != "web_extractor")
        fields = {"tools": response_tools(kwargs.get("tools") or [], builtins)}
        if choice := kwargs.get("tool_choice"):
            fields["tool_choice"] = (choice if isinstance(choice, str) else
                                     {"type": "function", "name": choice["function"]["name"]})
        return fields

    def _prepare_tools(self, kwargs, thinking_mode, reasoning_effort):
        if self._uses_responses(kwargs):
            from services.model_reasoning import dashscope_effort
            effort = dashscope_effort(self._model_id, thinking_mode, reasoning_effort)
            return declare_tools(self._response_tools(kwargs, effort), "dashscope.responses")
        return declare_tools(self._chat_tools(kwargs), "dashscope.chat_completions")

    async def _stream_responses(self, messages, thinking_mode, reasoning_effort, **kwargs):
        from services.model_reasoning import dashscope_effort
        effort = dashscope_effort(self._model_id, thinking_mode, reasoning_effort)
        declaration = prepared_declaration(self)
        request = {
            "model": self._model_id, "input": response_input(messages, self._model_id),
            "stream": True, "store": False,
            **(declaration.fields() if declaration else self._response_tools(kwargs, effort)),
        }
        if self._model_id == "kimi-k3":
            request["enable_thinking"] = True
        else:
            request["reasoning"] = {"effort": effort}
        if kwargs.get("temperature") is not None:
            request["temperature"] = kwargs["temperature"]
        if kwargs.get("max_tokens") is not None:
            request["max_output_tokens"] = kwargs["max_tokens"]
        # Full replay, store=False and no previous_response_id. Never pay to
        # start a fresh Session cache for this stateless protocol.
        headers = {"x-dashscope-session-cache": "disable"}
        from services.agent.observability.model_request import record_request, record_responses_event
        record_request(request, 'dashscope.responses')
        parser = ResponseStream(self._model_id)
        client = await self._get_client()
        try:
            async with stream_with_offer(client, "dashscope.responses", "POST", "/responses", json=request, headers=headers) as response:
                if response.status_code != 200:
                    raise DashScopeAPIError.from_http(await response.aread(), response.status_code,
                        getattr(response, "headers", {}).get("x-request-id"))
                accepted()
                terminal = False
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        terminal = True
                        break
                    event = json.loads(data)
                    # Bailian can send an admission error as a data frame with HTTP 200.
                    if isinstance(event, dict) and not event.get("type") and (event.get("error") or event.get("code")):
                        raise DashScopeAPIError.from_http(data.encode(), response.status_code,
                            getattr(response, "headers", {}).get("x-request-id"))
                    record_responses_event(event)
                    for chunk in parser.consume(event):
                        if chunk.finish_reason and (event.get("response") or {}).get("usage"):
                            record_usage(self._model_id, "dashscope.responses", chunk,
                                         desktop=kwargs.get("desktop_sampling") is DESKTOP_SAMPLING)
                        yield chunk
                if not parser.finished:
                    raise DashScopeAPIError("Responses stream ended without a terminal response")
        except ResponseProviderError as error:
            detail = error.detail or {"message": str(error)}
            raise DashScopeAPIError.from_http(
                json.dumps({"error": detail, "request_id": error.request_id}).encode(),
                response.status_code, response.headers.get("x-request-id"),
            ) from error
        except DashScopeAPIError:
            raise
        except httpx.TimeoutException as error:
            raise DashScopeAPIError(f"Request timeout: {error}") from error
        except Exception as error:
            raise DashScopeAPIError(f"Responses stream failed: {error}") from error

    # ============================================================
    # 统一接口实现
    # ============================================================

    def _check_desktop_access(self, kwargs):
        from services.adapters.factory import DESKTOP_QWEN
        if self._model_id in DESKTOP_QWEN and kwargs.get('desktop_sampling') is not DESKTOP_SAMPLING:
            raise ValueError('Desktop-only model')

    def _request_body(self, messages, *, stream, reasoning_effort, thinking_mode, **kwargs):
        from services.model_reasoning import validate_reasoning
        validate_reasoning(self._model_id, 'dashscope', thinking_mode)
        body = {"model": self._model_id, "messages": chat_messages(messages, cache=False), "stream": stream,
                "enable_thinking": self._model_id == "kimi-k3" or (thinking_mode in ("enabled", "deep_think") and reasoning_effort != "none")}
        if stream:
            body["stream_options"] = {"include_usage": True}
        declaration = prepared_declaration(self) if stream else None
        body.update(declaration.fields() if declaration else self._chat_tools(kwargs))
        if kwargs.get("temperature") is not None:
            body["temperature"] = kwargs["temperature"]
        desktop = kwargs.get("desktop_sampling") is DESKTOP_SAMPLING
        if desktop and self._model_id in {"qwen4-35b-a3b", "qwen4-max"}:
            body["max_completion_tokens"] = kwargs["max_tokens"]
            if self._model_id == "qwen4-max":
                body["reasoning_effort"] = "high"
                # Desktop tool continuations carry only messages and tool results.
                body["preserve_thinking"] = False
        desktop_cap = desktop and self._model_id in {"deepseek-v4-pro", "kimi-k2.5"}
        if (desktop_cap or self._model_id in {"qwen3.8-max", "qwen3.8-flash"}) and kwargs.get("max_tokens") is not None:
            body["max_tokens"] = kwargs["max_tokens"]
        if self._model_id in STRICT_JSON_MODELS:
            response_format = kwargs.get("response_format")
            if response_format is not None:
                schema = response_format.get("json_schema") if isinstance(response_format, dict) else None
                strict = (isinstance(schema, dict) and response_format.get("type") == "json_schema"
                          and schema.get("strict") is True and isinstance(schema.get("schema"), dict))
                if response_format != {"type": "json_object"} and not strict:
                    raise ValueError("QWEN_RESPONSE_FORMAT_UNSUPPORTED")
                body["response_format"] = response_format
        if self._model_id == "kimi-k3":
            if reasoning_effort is not None:
                if reasoning_effort not in {"low", "high", "max"}:
                    raise ValueError("KIMI_REASONING_EFFORT_INVALID")
                body["reasoning_effort"] = reasoning_effort
            if kwargs.get("enable_search"):
                raise ValueError("KIMI_NATIVE_SEARCH_UNSUPPORTED")
            response_format = kwargs.get("response_format")
            if response_format is not None:
                if response_format != {"type": "json_object"}:
                    raise ValueError("KIMI_RESPONSE_FORMAT_UNSUPPORTED")
                body["response_format"] = response_format
        # Explicit opt-in for the deployed DeepSeek V4 chat endpoint. Never
        # silently drop a requested JSON contract or change ordinary chat calls.
        if self._model_id in {"deepseek-v4-pro", "deepseek-v4-flash"}:
            response_format = kwargs.get("response_format")
            if response_format is not None:
                if response_format != {"type": "json_object"}:
                    raise ValueError("DEEPSEEK_RESPONSE_FORMAT_UNSUPPORTED")
                body["response_format"] = response_format
                if kwargs.get("max_tokens") is not None:
                    body["max_tokens"] = kwargs["max_tokens"]
        return body

    def _transport_options(self, body):
        if self._model_id == "kimi-k3" and any(
                isinstance(message.get("content"), list) and any(
                    isinstance(part, dict) and part.get("type") == "image_url"
                    and str((part.get("image_url") or {}).get("url", "")).startswith("data:image/")
                    for part in message["content"]) for message in body["messages"]):
            # The Gateway still owns the absolute deadline; allow its remaining
            # time to upload a bounded inline body instead of an unrelated 30s cap.
            return {"timeout": httpx.Timeout(connect=CONNECT_TIMEOUT, read=self._stream_timeout,
                write=max(30, min(self._stream_timeout, 120)), pool=30)}
        return {}

    async def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        reasoning_effort: Optional[str] = None,
        thinking_mode: Optional[str] = None,
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        """流式聊天（统一接口）"""

        self._check_desktop_access(kwargs)
        tools = kwargs.get("tools")
        # Only replace the search function actually offered for this attempt.
        declaration = prepared_declaration(self)
        if (declaration.protocol == "dashscope.responses" if declaration else self._uses_responses(kwargs)):
            async for chunk in self._stream_responses(messages, thinking_mode, reasoning_effort, **kwargs):
                yield chunk
            return
        request_body = self._request_body(messages, stream=True, reasoning_effort=reasoning_effort,
            thinking_mode=thinking_mode, **kwargs)
        from .prefix_cache import admit_prefix
        ticket = await admit_prefix(request_body, messages, self._session_cache_enabled)
        from services.agent.observability.model_request import record_request
        if not (kwargs.get("desktop_sampling") is DESKTOP_SAMPLING
                and any(isinstance(m.get('content'), list) for m in messages)):
            record_request(request_body, 'dashscope.chat_completions')

        client = await self._get_client()

        try:
            async with stream_with_offer(client, "dashscope.chat_completions",
                "POST",
                "/chat/completions",
                json=request_body,
                **self._transport_options(request_body),
            ) as response:
                if response.status_code != 200:
                    error_body = await response.aread()
                    raise DashScopeAPIError.from_http(
                        error_body, response.status_code,
                        getattr(response, "headers", {}).get("x-request-id"),
                    )

                tool_content = _ToolContent() if tools else None
                desktop = kwargs.get("desktop_sampling") is DESKTOP_SAMPLING
                pending_usage = None
                usage_sent = False
                accepted()
                terminal = False
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue

                    data = line[5:].strip()
                    if data == "[DONE]":
                        terminal = True
                        break

                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError as error:
                        raise DashScopeStreamProtocolError("Invalid JSON in SSE frame") from error

                    # 检查错误
                    if chunk.get("error"):
                        raise DashScopeAPIError(
                            f"Stream error: {chunk['error'].get('message', str(chunk['error']))}",
                            status_code=chunk["error"].get("code", 0) if isinstance(chunk["error"].get("code"), int) else 0,
                            error_code=chunk["error"].get("code"), request_id=chunk.get("request_id"),
                        )

                    # 提取内容
                    content = None
                    thinking_content = None
                    finish_reason = None
                    tc_deltas = None
                    choices = chunk.get("choices", [])
                    if choices:
                        delta = choices[0].get("delta", {})
                        content = delta.get("content")
                        thinking_content = delta.get("reasoning_content")
                        finish_reason = choices[0].get("finish_reason")
                        terminal = terminal or bool(finish_reason)

                        # 提取 tool_calls 增量
                        raw_tcs = delta.get("tool_calls")
                        if raw_tcs:
                            tc_deltas = [
                                ToolCallDelta(
                                    index=tc.get("index", 0),
                                    id=tc.get("id"),
                                    name=tc.get("function", {}).get("name"),
                                    arguments_delta=tc.get("function", {}).get("arguments"),
                                )
                                for tc in raw_tcs
                            ]

                    if tool_content:
                        content = tool_content.feed(content)
                        if finish_reason and (tail := tool_content.finish()):
                            content = (content or "") + tail

                    # Token counts on content frames can be cumulative. Emit one
                    # receipt, preferring the final standalone usage frame.
                    usage = chunk.get("usage")
                    if choices and not usage_sent:
                        pending_usage = usage if finish_reason else None
                    if not choices and usage:
                        if usage_sent and desktop:
                            # Preserve the desktop ledger's ambiguous-receipt guard.
                            yield StreamChunk(**usage_fields(usage, responses=False))
                        elif not usage_sent:
                            usage_sent = True
                            yield await self._chat_receipt(usage, desktop, ticket)
                        continue
                    yield StreamChunk(content=content, thinking_content=thinking_content,
                                      finish_reason=finish_reason, tool_calls=tc_deltas)

                if terminal and pending_usage and not usage_sent:
                    yield await self._chat_receipt(pending_usage, desktop, ticket)
                if terminal and tool_content and (tail := tool_content.finish()):
                    yield StreamChunk(content=tail)
                if not terminal:
                    raise DashScopeStreamProtocolError("Stream ended without a terminal event")
        except DashScopeAPIError:
            raise
        except httpx.TimeoutException as e:
            raise DashScopeAPIError(f"Request timeout: {e}") from e
        except Exception as e:
            logger.error(f"DashScope stream error | model={self._model_id} | kind={type(e).__name__}")
            raise DashScopeAPIError(f"Stream failed: {e}") from e

    async def _chat_receipt(self, usage, desktop, ticket):
        from services.model_cache_usage import token_count
        if desktop and any(token_count(usage.get(field)) is None
                           for field in ("prompt_tokens", "completion_tokens")):
            raise DashScopeStreamProtocolError("Incomplete final usage")
        receipt = StreamChunk(**usage_fields(usage, responses=False))
        record_usage(self._model_id, "dashscope.chat_completions", receipt, desktop=desktop)
        await ticket.finish(receipt.prompt_tokens, receipt.prompt_tokens_details or {})
        return receipt

    @with_response_offer
    async def chat_sync(
        self,
        messages: List[Dict[str, Any]],
        reasoning_effort: Optional[str] = None,
        thinking_mode: Optional[str] = None,
        **kwargs,
    ) -> ChatResponse:
        """非流式聊天（统一接口）"""
        self._check_desktop_access(kwargs)
        request_body = self._request_body(messages, stream=False, reasoning_effort=reasoning_effort,
            thinking_mode=thinking_mode, **kwargs)
        from .prefix_cache import admit_prefix
        ticket = await admit_prefix(request_body, messages, self._session_cache_enabled)
        from services.agent.observability.model_request import record_request
        if not (kwargs.get("desktop_sampling") is DESKTOP_SAMPLING
                and any(isinstance(m.get('content'), list) for m in messages)):
            record_request(request_body, 'dashscope.chat_completions')

        client = await self._get_client()

        try:
            response = await post_with_offer(client, "dashscope.chat_completions", "/chat/completions", json=request_body, **self._transport_options(request_body))

            if response.status_code != 200:
                raise DashScopeAPIError.from_http(response.content, response.status_code,
                    response.headers.get("x-request-id"))

            data = response.json()
            choices = data.get("choices", [])
            usage = data.get("usage") or {}

            content = ""
            finish_reason = None
            if choices:
                content = choices[0].get("message", {}).get("content", "")
                finish_reason = choices[0].get("finish_reason")

            result = ChatResponse(
                content=content,
                finish_reason=finish_reason,
                **{k: v for k, v in usage_fields(usage, responses=False).items() if k != "builtin_tool_usage"},
            )
            if usage:
                record_usage(self._model_id, "dashscope.chat_completions", result,
                             desktop=kwargs.get("desktop_sampling") is DESKTOP_SAMPLING)
                await ticket.finish(result.prompt_tokens, result.prompt_tokens_details or {})
            return result

        except DashScopeAPIError:
            raise
        except Exception as e:
            logger.error(f"DashScope sync error | model={self._model_id} | error={e}")
            raise DashScopeAPIError(f"Sync chat failed: {e}") from e

    def estimate_cost_unified(
        self, input_tokens: int, output_tokens: int,
    ) -> BaseCostEstimate:
        """积分消耗估算"""
        pricing = DASHSCOPE_PRICING.get(self._model_id)
        if not pricing:
            return BaseCostEstimate(
                model=self._model_id,
                estimated_cost_usd=Decimal("0"),
                estimated_credits=1,
            )

        input_credits = int(
            Decimal(input_tokens) * pricing.credits_per_1m_input / 1_000_000
        )
        output_credits = int(
            Decimal(output_tokens) * pricing.credits_per_1m_output / 1_000_000
        )
        total = input_credits + output_credits

        return BaseCostEstimate(
            model=self._model_id,
            estimated_cost_usd=Decimal(str(total)) / 100,
            estimated_credits=max(1, total) if total > 0 else 0,
            breakdown={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "input_credits": input_credits,
                "output_credits": output_credits,
            },
        )

    async def close(self) -> None:
        """关闭 HTTP 客户端"""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    # ============================================================
    # 内部工具
    # ============================================================

    @staticmethod
    def _parse_error(body: bytes) -> str:
        """解析错误响应"""
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                return body.decode("utf-8", errors="replace")[:500]
            detail = data.get("error", data)
            if isinstance(detail, dict):
                message = detail.get("message")
                return str(message if message is not None else detail)
            return str(detail)
        except (json.JSONDecodeError, AttributeError):
            return body.decode("utf-8", errors="replace")[:500]


class DashScopeAPIError(Exception):
    """Keep provider evidence; a stream error never proves pre-inference rejection."""

    _DOWNLOAD_CODES = {"InvalidURL.Timeout", "BadRequest.InputDownloadFailed", "GatewayTimeout.InputDownload"}
    _UNAVAILABLE_CODES = {"ServiceUnavailable", "ModelUnavailable"}
    _QUOTA_CODES = {"Throttling.AllocationQuota", "insufficient_quota", "CommodityNotPurchased"}
    _DOWNLOAD_MESSAGES = {
        "Failed to download multimodal content.",
        "Download the media resource timed out during the data inspection process.",
        "Unable to download the media resource during the data inspection process.",
        "download image failed", "Failed to download input files.", "oss download error.",
    }

    def __init__(self, message: str, status_code: int = 0, *, error_code=None,
                 request_id=None, request_rejected=False, provider_message=""):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = self._identifier(error_code)
        self.request_id = self._identifier(request_id)
        self.request_rejected = request_rejected
        self.provider_message = provider_message
        self.quota_rejection = self.error_code in self._QUOTA_CODES
        # This signature is from the captured HTTP-200 Responses failure. Its
        # outer server_error must not turn a deterministic rejection into retry.
        self.content_rejection = (self.error_code == "DataInspectionFailed" or (
            self.error_code == "server_error" and bool(re.fullmatch(
                r"<400>\s+InternalError\.Algo\.DataInspectionFailed:\s*"
                r"Input (?:image )?data may contain inappropriate content\.?\s*",
                provider_message,
            ))))
        if self.content_rejection:
            self.args = ("模型供应商未通过本次输入的内容检查，本次未完成。请核实或更换输入后重试。",)

    @staticmethod
    def _identifier(value):
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else None

    @classmethod
    def from_http(cls, body, status_code, request_id=None):
        try:
            payload = json.loads(body)
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        detail = payload.get("error", payload)
        if not isinstance(detail, dict):
            detail = {}
        code = cls._identifier(detail.get("code"))
        message = DashScopeChatAdapter._parse_error(body)
        rejected = (400 <= status_code < 500 and status_code != 408
                    or code in cls._DOWNLOAD_CODES
                    or status_code == 503 and code in cls._UNAVAILABLE_CODES)
        return cls(f"DashScope API error: {message}", status_code, error_code=code,
            request_id=request_id or payload.get("request_id") or detail.get("request_id"),
            request_rejected=rejected, provider_message=message)

    @property
    def retryable_rejection(self):
        # Official error-code table: URL/media download failures and admission
        # throttling can be replayed. Bad parameters, safety rejection and opaque
        # inference timeouts cannot be turned into free, definite rejections.
        return not self.content_rejection and self.request_rejected and (
            self.status_code == 429 and self.error_code not in self._QUOTA_CODES
            or self.error_code in self._DOWNLOAD_CODES
            or self.status_code == 503 and self.error_code in self._UNAVAILABLE_CODES
            or self.error_code in {"InvalidParameter", "InvalidParameter.DataInspection"}
                and self.provider_message.strip() in self._DOWNLOAD_MESSAGES
            or self.error_code == "invalid_parameter_error"
                and self.provider_message.strip() == "<400> InternalError.Algo.InvalidParameter: Download multimodal file timed out")


class DashScopeStreamProtocolError(DashScopeAPIError):
    """A partial response is not a completed model/tool proposal."""


# Only these implementations are known to defer both HTTP paths to stream_with_offer.
_NATIVE_STREAM = DashScopeChatAdapter.stream_chat
_NATIVE_RESPONSES = DashScopeChatAdapter._stream_responses


def uses_deferred_dispatch(adapter):
    return (type(adapter) is DashScopeChatAdapter
            and getattr(adapter.stream_chat, '__func__', None) is _NATIVE_STREAM
            and getattr(adapter._stream_responses, '__func__', None) is _NATIVE_RESPONSES)
