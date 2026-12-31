"""Attempt-local, in-memory tool parameters. No prompts or execution claims."""
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
import json
from typing import Any, Callable, Literal

import httpx

from services.model_dispatch import mark_http_possible


@dataclass(frozen=True)
class ToolDeclaration:
    """Immutable provider fields for projection. No evidence of a sent request."""
    protocol: str
    _tools: str = field(repr=False)
    _choice: str = field(repr=False)
    hosted_indices: tuple[int, ...]

    @property
    def tools(self) -> list[dict[str, Any]]:
        return json.loads(self._tools)

    @property
    def tool_choice(self) -> str | dict[str, Any] | None:
        return json.loads(self._choice)

    def fields(self):
        tools = self.tools
        fields = {"tools": tools} if tools else {}
        choice = self.tool_choice
        if choice is not None:
            fields["tool_choice"] = choice
        return fields

    @property
    def functions(self):
        return tuple(tool.get("function", tool) for i, tool in enumerate(self.tools)
                     if i not in self.hosted_indices)

    @property
    def hosted(self):
        tools = self.tools
        return tuple(tools[i] for i in self.hosted_indices)


@dataclass(frozen=True)
class ModelToolOffer(ToolDeclaration):
    """A transport observation, separate from a prepared declaration."""
    evidence: Literal["http_response", "transport_error", "sdk_response"]


@dataclass
class OfferCapture:
    offer: ModelToolOffer | None = None
    prepared: ToolDeclaration | None = None
    adapter: Any = field(default=None, repr=False)
    model: str | None = None


@dataclass
class _Projection:
    active: bool = True
    project: Callable | None = None


_projection: ContextVar[_Projection | None] = ContextVar("attempt_tool_projection", default=None)


@contextmanager
def projection_slot(enabled):
    # wait_for may run prepare_stream in a child task. Close the shared slot
    # when that hook returns, before the host performs its final narrowing.
    slot = _Projection(active=enabled)
    token = _projection.set(slot)
    try:
        yield slot
    finally:
        slot.active = False
        _projection.reset(token)


def defer_tool_projection(project):
    """Return False for direct preparation and adapters without a wire declaration."""
    slot = _projection.get()
    if slot is None or not slot.active:
        return False
    if slot.project is not None:
        raise ValueError("DUPLICATE_TOOL_PROJECTION")
    slot.project = project
    return True


_capture: ContextVar[OfferCapture | None] = ContextVar("adapter_tool_offer", default=None)


@contextmanager
def capture_offer(target: OfferCapture):
    # Only the provider task inherits the binding. Never leave it bound across yield.
    token = _capture.set(target)
    try:
        yield
    finally:
        _capture.reset(token)


def prepared_declaration(adapter):
    target = _capture.get()
    if target is None or target.prepared is None:
        return None
    if target.adapter is not adapter or target.model != adapter.model_id:
        raise ValueError("TOOL_DECLARATION_MISMATCH")
    return target.prepared


def _fields(body, protocol, hosted_indices):
    tools = body.get("tools") or []
    return (
        protocol, json.dumps(tools, ensure_ascii=False), json.dumps(body.get("tool_choice")),
        tuple(i for i, tool in enumerate(tools)
              if not isinstance(tool, dict) or tool.get("type") != "function" or i in hosted_indices),
    )


def declare_tools(body, protocol):
    return ToolDeclaration(*_fields(body, protocol, ()))


def _snapshot(body, protocol, evidence, hosted_indices=()):
    return ModelToolOffer(*_fields(body, protocol, hosted_indices), evidence)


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
    if target.prepared is not None:
        if (snapshot is None or body.get("model") != target.model
                or ToolDeclaration(snapshot.protocol, snapshot._tools, snapshot._choice,
                                   snapshot.hosted_indices) != target.prepared):
            raise ValueError("TOOL_DECLARATION_MISMATCH")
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
        mark_http_possible()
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


@dataclass(frozen=True)
class ConsumedTools:
    """Public definitions for one consumed response, never an execution grant."""
    functions: dict[str, dict] = field(default_factory=dict)
    hosted: frozenset[str] = frozenset()
    target: str | None = None
    unavailable: str = 'TOOL_NOT_OFFERED'


def consumed_functions(attempt) -> ConsumedTools:
    offer = getattr(attempt, 'tool_offer', None)
    if not isinstance(offer, ModelToolOffer) or offer.evidence not in ('http_response', 'sdk_response'):
        return ConsumedTools(unavailable='TOOL_OFFER_UNVERIFIED')
    return declared_functions(offer)


def declared_functions(offer: ToolDeclaration) -> ConsumedTools:
    """Decode the effective shape without granting dispatch or consumption."""
    choice = offer.tool_choice
    target = None
    if isinstance(choice, dict) and choice.get('type') == 'function':
        function = choice.get('function', choice)
        target = function.get('name') if isinstance(function, dict) else None
        if not isinstance(target, str) or not target:
            return ConsumedTools()
    elif choice not in (None, 'auto', 'required'):
        return ConsumedTools()
    functions = {
        f['name']: f for f in offer.functions
        if isinstance(f, dict) and isinstance(f.get('name'), str)
        and (target is None or f['name'] == target) and isinstance(f.get('parameters'), dict)
    }
    hosted = set()
    if offer.hosted_indices and target is None:
        for tool in offer.hosted:
            if isinstance(tool, dict):
                function = tool.get('function') or {}
                name = function.get('name') if tool.get('type') == 'function' else tool.get('type')
                if isinstance(name, str) and name not in functions:
                    hosted.add(name)
    return ConsumedTools(functions, frozenset(hosted), target)
