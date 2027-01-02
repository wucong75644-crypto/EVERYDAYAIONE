"""Single-attempt KIE desktop transport. No prompt, link or response logging."""
import asyncio
import json
from contextlib import aclosing, asynccontextmanager
from decimal import Decimal, InvalidOperation

from uuid import UUID

import httpx
from loguru import logger

from services.adapters.kie.client import KieClient
from services.adapters.types import StreamChunk
from services.desktop_kie_cache import CachePlan
from services.desktop_kie_rolling import RollingTicket
from services.desktop_kie_usage import normalize
from services.desktop_kie_messages import build_payload
from services.desktop_kie_output import ClaudeOutput, GeminiOutput, ResponsesOutput
from services.model_cache_usage import record_usage
from services.model_gateway import ModelGatewayTimeoutError
from services.model_tool_offer import stream_with_offer

_ROUTES = {
    'claude-haiku-5-5': ('/claude/v1/messages', ClaudeOutput),
    'claude-sonnet-5-6': ('/claude/v1/messages', ClaudeOutput),
    'gpt-6-1-terra': ('/codex/v1/responses', ResponsesOutput),
    'gemini-4-hydrogen': ('/gemini-4-hydrogen-openai/v1/chat/completions', GeminiOutput),
}
_REJECTED = {400, 401, 402, 403, 404, 413, 415, 422, 429}


class KieRejected(Exception):
    """Explicit pre-execution refusal. Network or billing ambiguity must never map here."""


class KieNotConnected(Exception):
    """The sole desktop HTTP attempt failed before it could send a request."""


class KieConnectionTimeout(ModelGatewayTimeoutError):
    """Preserve the gateway timeout contract and explicit pre-send evidence."""


@asynccontextmanager
async def _desktop_stream(model, api_key, protocol, path, payload, headers, order):
    # This override belongs only to desktop chat. KIE media and website
    # requests retain their original client defaults.
    timeout = httpx.Timeout(connect=15.0, read=KieClient.STREAM_TIMEOUT, write=10.0, pool=5.0)
    stage = 'connect'

    async def trace(event, _info):
        nonlocal stage
        # Once headers may have left the client no later transport failure
        # (even one named ConnectTimeout) is evidence of an unsent operation.
        if stage == 'connect' and ('.send_request_' in event or '.receive_response_' in event):
            stage = 'request'

    try:
        async with KieClient(api_key, timeout=KieClient.STREAM_TIMEOUT) as kie:
            client = await kie._get_client()
            async with stream_with_offer(client, protocol, 'POST', path, json=payload,
                                         headers=headers, timeout=timeout, follow_redirects=False,
                                         extensions={'trace': trace}) as response:
                stage = 'response'
                yield response
    except httpx.TransportError as exc:
        unsent = stage == 'connect' and isinstance(
            exc, (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout))
        if unsent and isinstance(exc, httpx.PoolTimeout):
            stage = 'pool'
        elif not unsent and stage == 'connect':
            stage = 'request'
        try:
            request_id = str(UUID(str(order)))
        except ValueError:
            request_id = 'unknown'
        logger.warning(
            'Desktop KIE transport failed | request_id={} model={} stage={} error={} unsent={}',
            request_id, model, stage, type(exc).__name__, unsent,
        )
        if not unsent:
            raise
        if isinstance(exc, httpx.TimeoutException):
            seconds = timeout.pool if stage == 'pool' else timeout.connect
            raise KieConnectionTimeout(model, seconds, stage) from None
        raise KieNotConnected() from None


def _json(raw):
    # Preserve the decimal spelling of the cost, without changing numeric tool args.
    event = json.loads(raw, parse_float=Decimal)
    if not isinstance(event, dict):
        raise ValueError('Invalid KIE event')
    return event


async def _events(response):
    if 'text/event-stream' not in response.headers.get('content-type', ''):
        yield _json(await response.aread())
        return
    fields = []
    async for line in response.aiter_lines():
        if line.startswith('data:'):
            fields.append(line[5:].lstrip())
        elif not line and fields:
            raw = '\n'.join(fields)
            fields.clear()
            if raw == '[DONE]':
                return
            yield _json(raw)
    if fields and fields != ['[DONE]']:
        yield _json('\n'.join(fields))


def _charge(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError('Invalid KIE credits') from None
    if not amount.is_finite() or amount < 0:
        raise ValueError('Invalid KIE credits')
    return amount


def _check_event(event, first):
    if first and event.get('code') in _REJECTED and not any(
            k in event for k in ('usage', 'credits_consumed', 'output', 'choices', 'content')):
        raise KieRejected()
    if event.get('error') or event.get('type') in ('error', 'response.failed', 'response.incomplete'):
        raise ValueError('KIE generation failed')


async def stream_kie(model_id, api_key, args):
    payload = await asyncio.to_thread(build_payload, model_id, args)
    path, output_type = _ROUTES[model_id]
    headers = {'anthropic-version': '2023-06-01'} if output_type is ClaudeOutput else {}
    output = output_type()
    plan = args.get('_kie_cache')
    rolling = isinstance(plan, CachePlan) and isinstance(plan.ticket, RollingTicket)
    matched = False
    if output_type is ClaudeOutput and isinstance(plan, CachePlan):
        matched = await asyncio.to_thread(plan.mark, payload, args) if rolling else plan.mark(payload, args)
    if isinstance(plan, CachePlan) and not matched:
        # The approved breakpoint was never sent. Do not record this ordinary
        # request against a stale scope or hold up its other eligible callers.
        await plan.ticket.abandon()
    first = True
    amount = None
    async with _desktop_stream(model_id, api_key, output.protocol, path, payload, headers,
                               args.get('_kie_order')) as response:
        if response.status_code in _REJECTED:
            raise KieRejected()
        if response.status_code != 200:
            raise ValueError('KIE response unavailable')
        async with aclosing(_events(response)) as events:
            async for event in events:
                _check_event(event, first)
                first = False
                for chunk in output.consume(event):
                    yield chunk
                response_body = event.get('response') or {}
                message = event.get('message') or {}
                for obj in (event, response_body, message, event.get('usage'),
                            response_body.get('usage') if isinstance(response_body, dict) else None,
                            message.get('usage') if isinstance(message, dict) else None):
                    if isinstance(obj, dict) and 'credits_consumed' in obj:
                        charge = _charge(obj['credits_consumed'])
                        if amount is not None and amount != charge:
                            raise ValueError('Conflicting KIE credits')
                        amount = charge
    if amount is None or not output.finish:
        raise ValueError('Missing KIE receipt')
    usage = normalize(output)
    if matched and rolling:
        await plan.ticket.report(usage, amount)
    elif matched:
        await plan.ticket.finish(usage['prompt_tokens'], usage['prompt_tokens_details'] or {})
    chunk = StreamChunk(finish_reason=output.finish, credits_consumed=amount, **usage)
    def diagnostic(read, write):
        from services.desktop_kie_usage import cache_sources

        # Only the server-issued order UUID and fixed labels. Never serialize args.
        info = args.get('_kie_decision', {})
        requested = matched and bool(plan)
        scope = info.get('scope', 'none')
        reason = info.get('reason', 'unavailable')
        if output_type is ResponsesOutput:
            scope, reason = 'provider', 'automatic'
        elif output_type is GeminiOutput:
            scope, reason = 'none', 'unsupported'
        elif plan is not None and not matched:
            reason = 'wire_recheck_failed'
        read_source, write_source = cache_sources(output)
        outcome = ('cache_hit' if read else 'cache_created' if write else
                   'usage_unavailable' if read is None else 'cache_miss' if requested
                   or output_type is ResponsesOutput else 'no_write_requested')
        result = dict(request_id=str(UUID(str(args['_kie_order']))), scope=scope,
                      reason=reason, write_requested=requested, read_source=read_source,
                      write_source=write_source, outcome=outcome)
        if rolling:
            result.update({k: info[k] for k in ('turn', 'matched_chars', 'boundary', 'change', 'observations_required') if k in info})
            result['feedback'] = plan.ticket.feedback
        if scope == 'personal':
            for field in ('candidate_blocks', 'safe_prefix_chars', 'rejected_block_type',
                          'rejected_block_index', 'rejection_reason'):
                if field in info:
                    result[field] = info[field]
            tool_index = info.get('rejected_tool_index')
            if (info.get('rejected_block_type') == 'tools' and type(tool_index) is int
                    and 0 <= tool_index < len(payload.get('tools') or [])):
                result['rejected_tool_index'] = tool_index
                if info.get('rejected_tool_part') in ('name', 'description', 'input_schema', 'other'):
                    result['rejected_tool_part'] = info['rejected_tool_part']
                if info.get('rejected_tool_rule') in ('assignment', 'credential_field', 'inline_media',
                                                       'opaque_or_auth', 'volatile_content', 'unapproved_url'):
                    result['rejected_tool_rule'] = info['rejected_tool_rule']
        if 'public_reason' in info:
            result['public_reason'] = info['public_reason']
        return result

    record_usage(model_id, output.protocol, chunk, desktop=True, kie_credits=amount,
                 cache_decision=diagnostic if args.get('_kie_order') else None)
    yield chunk
