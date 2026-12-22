"""Attempt-local, in-memory tool parameters. No prompts or execution claims."""
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
import json
from typing import Any, Literal

import httpx


@dataclass(frozen=True)
class ModelToolOffer:
    """Keep one immutable snapshot per attempt. Decode only on explicit access."""
    protocol: str
    _tools: str = field(repr=False)
    _choice: str = field(repr=False)
    hosted_indices: tuple[int, ...]
    evidence: Literal["http_response", "transport_error", "sdk_response"]

    @property
    def tools(self) -> list[dict[str, Any]]:
        return json.loads(self._tools)

    @property
    def tool_choice(self) -> str | dict[str, Any] | None:
        return json.loads(self._choice)

    @property
    def functions(self):
        return tuple(tool.get("function", tool) for i, tool in enumerate(self.tools)
                     if i not in self.hosted_indices)

    @property
    def hosted(self):
        tools = self.tools
        return tuple(tools[i] for i in self.hosted_indices)


@dataclass
class OfferCapture:
    offer: ModelToolOffer | None = None


_capture: ContextVar[OfferCapture | None] = ContextVar("adapter_tool_offer", default=None)


@contextmanager
def capture_offer(target: OfferCapture):
    # Only the provider task inherits the binding. Never leave it bound across yield.
    token = _capture.set(target)
    try:
        yield
    finally:
        _capture.reset(token)


def _snapshot(body, protocol, evidence, hosted_indices=()):
    tools = body.get("tools") or []
    return ModelToolOffer(
        protocol, json.dumps(tools, ensure_ascii=False), json.dumps(body.get("tool_choice")),
        tuple(i for i, tool in enumerate(tools)
              if not isinstance(tool, dict) or tool.get("type") != "function" or i in hosted_indices),
        evidence,
    )


def sdk_offer(config, protocol):
    target = _capture.get()
    if target is not None:
        target.offer = _snapshot(config, protocol, "sdk_response")


@contextmanager
def _dispatch(body, protocol, hosted_indices):
    target = _capture.get()
    if target is None:
        yield None
        return
    # Snapshot just before HTTPX encodes the body. Publish only with evidence of
    # a response or a transport exception carrying the encoded request.
    try:
        snapshot = _snapshot(body, protocol, "http_response", hosted_indices)
    except (TypeError, ValueError, OverflowError, RecursionError):
        snapshot = None  # Leave validation/errors to the original transport.
    try:
        yield snapshot
    except httpx.TransportError as error:
        try:
            error.request
        except RuntimeError:
            pass
        else:
            if snapshot is not None and target.offer is None:
                target.offer = replace(snapshot, evidence="transport_error")
        raise


@asynccontextmanager
async def stream_with_offer(client, protocol, *args, hosted_indices=(), **kwargs):
    with _dispatch(kwargs["json"], protocol, hosted_indices) as offer:
        async with client.stream(*args, **kwargs) as response:
            target = _capture.get()
            if target is not None:
                target.offer = offer
            yield response


async def post_with_offer(client, protocol, *args, hosted_indices=(), **kwargs):
    with _dispatch(kwargs["json"], protocol, hosted_indices) as offer:
        response = await client.post(*args, **kwargs)
        target = _capture.get()
        if target is not None:
            target.offer = offer
        return response


def with_response_offer(method):
    """Legacy direct chat_sync has no gateway attempt identity."""
    @wraps(method)
    async def call(*args, **kwargs):
        target = OfferCapture()
        with capture_offer(target):
            response = await method(*args, **kwargs)
        response.tool_offer = target.offer
        return response
    return call
