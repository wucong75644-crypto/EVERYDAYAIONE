"""Current-stream recovery evidence. Never infer a dispatch stage from a transcript."""
from dataclasses import dataclass, field
from uuid import UUID

from services.task_execution.reducer import digest
from services.task_execution.request_window import input_revision
from services.tools.result import ToolResult
from . import discovery, tool_argument_repairs


def _principal(context):
    return (context.actor_user_id, context.org_id, context.workspace_owner_id, context.context_scope)


def _scope(principal, runtime, request):
    return (principal, request.user_id, request.conversation_id, getattr(runtime, 'turn_id', None),
            getattr(request, 'message_id', None), input_revision(runtime, request))


def _stage(result):
    """Project only verified phases. Neither an error code nor a hint proves non-dispatch."""
    if not isinstance(result, ToolResult) or result.execution.cancelled:
        return None
    facts = result.business_facts()
    if stage := facts.get('submission_state'):
        return stage
    if facts['business_status'] == 'partial':
        return 'partial'
    if result.execution.status == 'failed':
        return 'failed'
    return None


@dataclass
class Receipts:
    """Only host errors and hashes, scoped to one input. Never checkpointed."""
    owner: tuple
    runtime: object = field(repr=False)
    request: object = field(repr=False)
    seen: set = field(default_factory=set)
    repeated: set = field(default_factory=set)
    errors: dict = field(default_factory=dict)
    pages: dict = field(default_factory=dict)

    def current(self, runtime, request):
        return (runtime is self.runtime and request is not None
                and self.owner == _scope(self.owner[0], runtime, request))

    def resolve(self, args, context, registry, offers):
        if self.owner[0] != _principal(context) or not self.current(self.runtime, self.request):
            return None
        name = args['tool']
        if name not in offers:
            return None
        matches = [(key, row) for key, row in self.errors.items()
                   if row[:3] == (name, args.get('action'), args['error_code'])
                   and ('call_id' not in args or args['call_id'] == key)]
        if len(matches) != 1:
            return None
        key, (_, _, _, shape, fact) = matches[0]
        if key in self.repeated or shape != _shape(registry, offers, name):
            return None
        return key, fact


def lookup_proof(spec, runtime, context, key, offers):
    """An in-scope registered child and a live read shape are both required."""
    from .content_tools import READ
    properties = offers.get(READ, {}).get('parameters', {}).get('properties', {})
    state = getattr(runtime, 'task_execution_state', None)
    if state is None or not spec.supports_lookup(properties) or not spec.lookup_guidance:
        return False
    if not key or not getattr(runtime, 'task_id', None) or str(runtime.task_id) != str(context.task_id):
        return False
    if (str(state.conversation_id), str(state.org_id), str(state.actor_user_id)) != (
            str(context.conversation_id), str(context.org_id), str(context.actor_user_id)):
        return False
    operations = [op for op in state.operations if op.tool_name == spec.name
                  and str(op.owner_task_id) == str(runtime.task_id) and op.invocation_id == key]
    if len(operations) != 1:
        return False
    ref = operations[0].receipt_ref or ''
    try:
        if isinstance(ref, str) and ref == 'task:' + str(UUID(ref.removeprefix('task:'))):
            return digest([spec.name, key, ref, str(runtime.task_id)])
        return False
    except ValueError:
        return False


def _shape(registry, offers, name):
    spec = registry.get(name)
    if spec:
        return discovery.definition_version(spec), digest(offers[name])
    from .catalog_usage import _control_offer
    control = _control_offer(name, offers)
    return ('control', digest(control)) if control else None


class Capture:
    """Collect typed errors at existing rejection and handler boundaries, never parse tool text."""
    def __init__(self, prepared, runtime, request, calls, offer):
        self.arguments = {}
        self.book = None
        self.registry = None
        if not offer or not offer.functions or getattr(prepared, 'execution_context', None) is None:
            return
        owner = _scope(_principal(prepared.execution_context), runtime, request)
        book = getattr(prepared, 'recovery_receipts', None)
        if not isinstance(book, Receipts) or book.owner != owner or book.runtime is not runtime:
            prepared.recovery_receipts = book = Receipts(owner, runtime, request)
        book.pages.clear()
        for call in calls:
            key = call['id']
            if key in book.seen:
                book.repeated.add(key)
            book.seen.add(key)
        self.book = book
        self.offers = offer.functions
        self.registry = getattr(prepared, 'sampled_catalog', None)
        self.context = prepared.execution_context
        self.runtime, self.request = runtime, request

    def result(self, call, result):
        if not self.book or not isinstance(result, ToolResult):
            return
        detail = tool_argument_repairs.correction(self.registry.get(call['name']), result) if self.registry else None
        code = detail['code'] if detail else result.recovery_code
        if not code:
            return
        state = 'failed' if detail else _stage(result)
        audit = result.audit
        if (audit.get('tool_call_id') != call['id'] or audit.get('tool_name') != call['name']
                or any(audit.get(k) != getattr(self.context, k) for k in (
                    'actor_user_id', 'org_id', 'workspace_owner_id', 'conversation_id', 'task_id'))):
            return
        self.reject(call, dict(code=code, submission_state=state, business_stage=result.kind == 'agent',
                               handler_started=result.execution.handler_started))

    def reject(self, call, detail):
        name, key = call['name'], call['id']
        if (not self.book or name not in self.offers or not detail.get('submission_state')
                or not isinstance(detail.get('code'), str)):
            return
        if self.registry is None:
            from services.tools import build_legacy_catalog
            self.registry = build_legacy_catalog()
        shape = _shape(self.registry, self.offers, name)
        if shape is None:
            return
        arguments = self.arguments.get(key, {})
        action = arguments.get('action')
        if action is not None and not isinstance(action, str):
            return
        fact = {k: detail[k] for k in ('code', 'submission_state', 'handler_started', 'business_stage') if k in detail}
        # Keep the submitted shape locally, never the user's argument values.
        if key in self.arguments and fact['code'] == tool_argument_repairs.INVALID:
            fact['argument_fields'] = frozenset(arguments)
        fact['issues'] = [{'path': item['path']} for item in detail.get('issues') or ()
                          if isinstance(item, dict) and isinstance(item.get('path'), str)]
        if isinstance(detail.get('recovery'), dict) and detail['recovery'].get('action') == 'stop':
            fact['recovery'] = {'action': 'stop'}
        self.book.errors[key] = (name, action, fact['code'], shape, fact)

    def lookup(self, context, args, registry, offers):
        match = self.book.resolve(args, context, registry, offers) if self.book else None
        if not match:
            return None
        key, fact = match
        spec = registry.get(args['tool'])
        proof = spec and lookup_proof(spec, self.runtime, context, key, offers)
        if proof:
            fact = dict(fact, lookup_available=True, lookup_proof=(key, proof))
        if fact['code'] == tool_argument_repairs.INVALID and self.runtime is not None:
            remaining = tool_argument_repairs.remaining(self.runtime, self.request, args['tool'], args.get('action'))
            return dict(fact, remaining=remaining)
        return fact


def recovery(context, args, *, capture=None, query_id=None, **options):
    from .catalog_usage import usage
    from services.tools.definitions.recovery import recovery_guide

    guide = usage(context, args, **options)
    if not guide.get('ok'):
        return dict(ok=False, mode='recovery', error='unavailable')
    receipt = capture.lookup(context, args, options['registry'], options['offers']) if capture else None
    page = recovery_guide(guide, args['error_code'], receipt, spec=options['registry'].get(args['tool']))
    if capture and capture.book and query_id and query_id not in capture.book.repeated:
        capture.book.pages[query_id] = (digest(page), guide['version'], receipt and receipt.get('lookup_proof'))
    return page
