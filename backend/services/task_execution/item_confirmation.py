"""User-authored confirmation conditions for numbered content plans."""
from services.task_execution.request_window import projection as request_projection

import json
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class WaitingConditions(BaseModel):
    """Future waiting conditions, with no fields capable of granting approval."""
    model_config = ConfigDict(extra='forbid', strict=True, json_schema_extra={'examples': [
        {'tool': 'generate_image', 'wait_for': [3], 'wait_all': False},
        {'tool': 'generate_image', 'wait_for': [], 'wait_all': True}], 'allOf': [
        {'if': {'anyOf': [
            {'required': ['wait_all'], 'properties': {'wait_all': {'const': True}}},
            {'required': ['wait_for'], 'properties': {'wait_for': {'minItems': 1}}}]},
         'then': {'required': ['tool'], 'properties': {'tool': {'type': 'string',
             'enum': ['generate_image', 'generate_video']}}}}]})
    tool: Literal['generate_image', 'generate_video'] | None = None
    wait_for: list[Annotated[int, Field(ge=1, le=100)]] = Field(default_factory=list, max_length=100, json_schema_extra={'uniqueItems': True})
    wait_all: bool = False

    @model_validator(mode='after')
    def bounded(self):
        if (self.wait_for or self.wait_all) and self.tool is None:
            raise ValueError('CONTENT_CONFIRMATION_TOOL_REQUIRED')
        if len(set(self.wait_for)) != len(self.wait_for):
            raise ValueError('CONTENT_CONFIRMATION_DUPLICATE_ITEM')
        return self


class MediaDirective(BaseModel):
    """One semantic decision, later bound to a real saved item and user event."""
    model_config = ConfigDict(extra='forbid', strict=True)
    tool: Literal['generate_image', 'generate_video'] | None = Field(default=None, description='等待或批准的目标工具；不是对整个会话新增审批。')
    wait_for: list[Annotated[int, Field(ge=1, le=100)]] = Field(default_factory=list, max_length=100)
    wait_all: bool = Field(default=False, description='用户要求该工具的全部成果等后续确认才执行；即使本轮尚未写出方案也要填写。')
    approved: list[Annotated[int, Field(ge=1, le=100)]] = Field(default_factory=list, max_length=100,
        description='本轮同意的真实待确认条目；普通选择ready方案不是新的审批。')
    confirmation_only: bool = Field(default=False, description='旧快照兼容字段；新请求用content_change表达修改范围，不用本字段决定是否改稿。', json_schema_extra={'deprecated': True})
    artifact_id: str | None = Field(default=None, min_length=1, max_length=200)
    revision: int | None = Field(default=None, ge=1)

    @model_validator(mode='after')
    def bounded(self):
        if (self.wait_for or self.wait_all or self.approved) and self.tool is None:
            raise ValueError('CONTENT_CONFIRMATION_TOOL_REQUIRED')
        if len(set(self.wait_for)) != len(self.wait_for) or len(set(self.approved)) != len(self.approved):
            raise ValueError('CONTENT_CONFIRMATION_DUPLICATE_ITEM')
        return self


def _proposal_source(runtime, request):
    """Opaque reference to the latest delivered input, never a grant."""
    from .request_resolution import ordinary_chat, context, current_source
    from .request_window import input_revision
    from .reducer import digest
    if not ordinary_chat(runtime):
        return None
    facts = runtime.chat_input_facts
    bounds = facts.get('host_bounds') or {}
    revision = input_revision(runtime, request)
    if (bounds.get('input_revision') != revision or bounds.get('subject') != digest(
            [request.user_id, request.conversation_id, request.task_id])):
        return None
    row = current_source(runtime, request, context(runtime))
    from .user_changes import turn_events
    changes = turn_events(runtime)
    if any(not item.delivered for item in changes) or getattr(runtime, '_steer_messages', ()):
        return None
    from .user_changes import followup_event
    # The adoption RPC registers the same authenticated turn as a delivered event.
    if not changes or changes[-1].event_id == followup_event(runtime.checkpoint_base, changes, runtime.task_id):
        if not changes and runtime.task_execution_state is not None:
            return None
        source = [row['message_id'], row['source_sha256']]
    else:
        source = [str(changes[-1].event_id), changes[-1].message_sha256]
        if changes[-1].attachments:
            source.append(changes[-1].model_dump(mode='json')['attachments'])
    return 'input_' + digest([bounds['subject'], revision, source])[:24]


def confirmation_rows(runtime, state=None):
    from .content_objects import catalog
    from .request_resolution import groups
    active = getattr(runtime, 'task_execution_state', None)
    if active is not None:
        return catalog(active, for_model=True)
    return groups(runtime) or (catalog(state, for_model=True) if state else [])


PROPOSAL_GUIDANCE = (
    '仅当用户本条消息明确要求执行对应待确认项时，同时提交 content_source 和顶层 confirmation_proposal。'
    '原样复制当前工具 confirmation_proposal.enum 中的唯一值，不拼接消息编号，不猜测。'
    '目录中 awaiting_confirmation=true 表示该项正在等待。用户明确要求生成该项时，首次调用就要带上确认提议。'
    '选择偏好、询问评价或讨论方案不代表要求生成，没有明确确认时保持等待，不重复提交。'
    '有 input 板块的整项执行可省略 block_ids，不猜测板块编号。'
)


def proposal_guidance(field):
    values = field.get('enum') if isinstance(field, dict) else None
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
        return PROPOSAL_GUIDANCE
    example = json.dumps({'confirmation_proposal': values[0]}, ensure_ascii=False)
    return PROPOSAL_GUIDANCE + f'本轮顶层字段示例（另需同级 content_source）：{example}。'


def current_proposal_field(offer, runtime, request):
    """Show only a consumed field still bound to the same authenticated input."""
    if not offer:
        return None
    parameters = offer.functions.get('generate_image', {}).get('parameters', {})
    fields = parameters.get('properties', {})
    field = fields.get('confirmation_proposal')
    if 'content_source' in fields and isinstance(field, dict) and field.get('type') == 'string':
        source = _proposal_source(runtime, request)
        if source and field.get('enum') == [source]:
            return field
    return None


def offer_proposal(tools, runtime, request, state):
    """Only an existing waiting image item needs a confirmation proposal."""
    rows = confirmation_rows(runtime, state)
    if not any(row.get('confirmation_tool') == 'generate_image'
            and any(i.get('awaiting_confirmation') for i in row['items'])
            for row in rows):
        return
    tool = next((t['function'] for t in tools if t['function']['name'] == 'generate_image'), None)
    if not tool or 'content_source' not in tool['parameters']['properties']:
        return
    source = _proposal_source(runtime, request)
    if source:
        from .chat_grant import selection_hint
        description = tool.get('description', '')
        if not description.startswith(PROPOSAL_GUIDANCE):
            tool['description'] = proposal_guidance({'enum': [source]}) + description
        tool['parameters']['properties']['confirmation_proposal'] = {
            'type': 'string', 'enum': [source],
            'description': '仅在最新用户消息明确确认已有等待项时引用该消息，配合对应版本的content_source逐项提议。同一消息确认多项时在同一批逐项调用，不重复询问。' + selection_hint(runtime, request)}


def check_proposal(runtime, request, call, gate):
    """Consume proposal metadata here. Never copy it to native image arguments."""
    if call['name'] != 'generate_image':
        return gate
    try:
        args = json.loads(call['arguments'])
    except (KeyError, TypeError, ValueError):
        return gate
    if not isinstance(args, dict) or 'confirmation_proposal' not in args:
        return gate
    if gate and gate[0] != 'CHAT_MEDIA_AWAITING_USER':
        return gate
    source = _proposal_source(runtime, request)
    if (not source or args['confirmation_proposal'] != source or not gate
            or set(args) != {'content_source', 'confirmation_proposal'}):
        return ('CONTENT_CONFIRMATION_PROPOSAL_INVALID', '确认提议须引用当前消息和对应的待确认稿件条目。未派发。')
    from .request_window import input_guard
    from .contracts import TaskError
    from .content_source import call_state
    from .content_objects import is_current, _load_record
    reference = args['content_source']
    state = call_state(runtime, call)
    if not state or not isinstance(reference, dict) or not is_current(state, reference.get('artifact_id')):
        return ('CONTENT_BASE_VERSION_CHANGED', '稿件已变化，未派发。')
    guard = input_guard(runtime)
    if guard is None:
        return ('CONTENT_CONFIRMATION_PROPOSAL_INVALID', '无法核实输入，未派发。')
    try:
        guard()
        artifact, _, _ = _load_record(state, {k:reference[k] for k in (
            'artifact_id', 'sha256', 'item_index', 'revision', 'plan_id') if k in reference})
    except (ValueError, TaskError) as error:
        return (str(error), '当前输入已变化或尚未处理，未派发。')
    from .reducer import digest
    saved = next((b for b in state.call_bindings if b.call_id == artifact.source_call_id), None)
    seen = sorted(getattr(runtime, 'task_direct_seen', ()))
    if runtime.task_execution_state is None:
        return None  # Handoff only. No decision until adoption supplies the event.
    from .user_changes import turn_events
    latest = turn_events(runtime)[-1]
    if (not saved or str(latest.event_id) not in seen or saved.input_sha256 == digest(seen)):
        return ('CONTENT_CONFIRMATION_PROPOSAL_INVALID', '确认须来自该版本保存后送达的消息。')
    return None


def resolve_proposals(runtime, request, calls, gates):
    """Bind one model-selected set of waiting slots to one delivered user event."""
    from .content_source import call_state
    from .content_objects import _load_record
    from .contracts import TaskError
    proposals = {}
    for call in calls:
        if call['name'] != 'generate_image':
            continue
        try:
            args = json.loads(call['arguments'])
        except (ValueError, TypeError):
            continue
        if isinstance(args, dict) and 'confirmation_proposal' in args:
            proposals[call['id']] = (call, args)
    if not proposals:
        return calls
    invalid = ('CONTENT_CONFIRMATION_PROPOSAL_INVALID', '确认须对应同一版本的不同待确认条目。')
    selected = []
    identity = None
    cleaned = {}
    for key, (call, args) in proposals.items():
        error = check_proposal(runtime, request, call, gates.get(key))
        if error:
            gates[key] = error
            break
        ref = args['content_source']
        state = call_state(runtime, call)
        artifact, record, _ = _load_record(state, {k: ref[k] for k in ('artifact_id', 'item_index')})
        if (identity and identity != (artifact.id, record.revision)) or ref['item_index'] in selected:
            break
        identity = (artifact.id, record.revision)
        selected.append(ref['item_index'])
        cleaned[key] = dict(call, arguments=json.dumps({'content_source': ref}, ensure_ascii=False))
    else:
        decision = MediaDirective(tool='generate_image', approved=selected, confirmation_only=True,
                                  artifact_id=artifact.id, revision=record.revision)
        if not any(_check_directive(c, state, decision) for c in cleaned.values()):
            try:
                if runtime.task_execution_state is not None:
                    record_decision(runtime, request, state, decision, proposed=True)
            except TaskError as error:
                invalid = (str(error), '本次确认与已记录的条目不一致。')
            else:
                for key in cleaned:
                    gates.pop(key, None)
                return [cleaned.get(c['id'], c) for c in calls]
    for key in proposals:
        if not gates.get(key) or gates[key][0] == 'CHAT_MEDIA_AWAITING_USER':
            gates[key] = invalid
    return calls


def directive(request, runtime):
    projection = request_projection(runtime, request)
    raw = (projection.get('request_context') or {}).get('media')
    value = MediaDirective.model_validate(raw) if raw is not None else MediaDirective()
    change = (projection.get('request_context') or {}).get('content_change')
    if value.approved and change is not None:
        value = value.model_copy(update={'confirmation_only': change == 'none'})
    from .saved_image_revision import revised_approval
    return revised_approval(runtime, request, value)


def record_decision(runtime, request, state, value, *, proposed=False):
    """Bind a validated semantic decision to an authenticated, delivered event."""
    from . import content_objects as content
    from .contracts import TaskError
    if not value.confirmation_only or not value.approved:
        return
    from .user_changes import turn_events
    changes = turn_events(runtime)
    source = next((c for c in reversed(changes) if c.delivered and str(c.owner_task_id)==str(runtime.task_id)), None)
    if source is None or str(source.event_id) not in getattr(runtime, 'task_direct_seen', ()):
        return
    pending = [row for row in content.catalog(state, for_model=True)
               if row.get('confirmation_tool')==value.tool
               and (value.artifact_id is None or row['artifact_id']==value.artifact_id)
               and all(any(i['item_index']==n and i.get('awaiting_confirmation') for i in row['items']) for n in value.approved)]
    if len(pending)!=1:
        raise TaskError('CONTENT_CONFIRMATION_AMBIGUOUS')
    artifact, record, _ = content._load_record(state, {'artifact_id':pending[0]['artifact_id'], 'item_index':value.approved[0]})
    if value.revision is not None and record.revision!=value.revision:
        raise TaskError('CONTENT_CONFIRMATION_AMBIGUOUS')
    proof = {'event_id':str(source.event_id), 'owner_task_id':str(source.owner_task_id),
        'message_sha256':source.message_sha256, 'artifact_id':artifact.id, 'object_key':record.object_key,
        'revision':record.revision, 'tool':value.tool, 'approved_items':sorted(value.approved)}
    if source.attachments:
        proof['attachments'] = source.model_dump(mode='json')['attachments']
    if record.version == 3:
        from .content_blocks import recipe_identity
        proof['recipes'] = recipe_identity(record, sorted(value.approved))
    ledger = runtime.checkpoint_base.setdefault('_media_decisions_v1', {'version':1, 'items':[]})
    previous = next((p for p in ledger['items'] if p['event_id']==proof['event_id']), None)
    if proposed:
        proof['proposed_items'] = proof.pop('approved_items')
    if previous is not None and 'proposed_items' in previous and not proposed:
        comparable = dict(previous)
        comparable['approved_items'] = comparable.pop('proposed_items')
        if comparable == proof:
            previous.update(proof)
            del previous['proposed_items']
    if previous is not None and previous!=proof:
        raise TaskError('CONTENT_CONFIRMATION_DECISION_CHANGED')
    if previous is None:
        ledger['items'].append(proof)


def record_slot(runtime, state, call, reference, *, compiled=None):
    from . import content_objects as content
    from .contracts import TaskError
    ledger = runtime.checkpoint_base.get('_media_decisions_v1')
    if ledger is None:
        return
    artifact, record, _ = content._load_record(state, {k:reference[k] for k in ('artifact_id','item_index','sha256') if k in reference})
    proof = {'artifact_id':artifact.id, 'object_key':record.object_key, 'revision':record.revision,
             'item_index':reference['item_index'], 'tool':call['name']}
    if record.version == 3:
        from .content_blocks import recipe_identity
        from .reducer import digest
        proof['recipes'] = recipe_identity(record, [reference['item_index']])
    if compiled is not None and (record.version == 3 or call['name'] == 'generate_image'):
        from .reducer import digest
        proof['compiled_arguments_sha256'] = digest({k:v for k,v in compiled.items() if k != 'source_prompt'})
    if call['name'] == 'generate_image' and reference['item_index'] not in record.confirmation_items:
        proof['requires_review'] = False
    bindings = ledger.setdefault('bindings', {})
    previous = bindings.get(call['id'])
    if previous is not None and previous!=proof:
        raise TaskError('CONTENT_CONFIRMATION_CALL_CHANGED')
    bindings[call['id']] = proof


def _check_directive(call, state, value, *, allow_new=False, proposal_field=None):
    from . import content_objects as content
    approval = set(value.approved) if value.tool==call['name'] else set()
    current_wait = value.tool==call['name'] and bool(value.wait_all or value.wait_for)
    catalog = content.catalog(state, for_model=True)
    if not current_wait and not approval and not any(row.get('confirmation_tool') for row in catalog):
        return None  # Ordinary source validation/recovery belongs to the content protocol.
    pending = [row for row in catalog if row.get('confirmation_tool')==call['name']
               and any(item.get('awaiting_confirmation') for item in row['items'])]
    try:
        arguments = json.loads(call.get('arguments') or '{}')
        reference = arguments.get('content_source')
        if not isinstance(reference, dict):
            if call['name']=='generate_image' and isinstance(arguments.get('plan_source'),dict) and not pending:
                return None  # Native plan identity and its item conditions are checked at preparation.
            independent = isinstance(arguments.get('draft'), dict) and 'content_source' not in arguments
            if (pending and not (allow_new or independent)) or current_wait or approval:
                return ('CONTENT_CONFIRMATION_REFERENCE_REQUIRED', '确认必须绑定真实已保存条目。')
            return None
        artifact, record, _ = content._load_record(state, {k: reference[k] for k in ('artifact_id','item_index','sha256') if k in reference})
    except (ValueError, KeyError, TypeError, AttributeError):
        return ('CONTENT_CONFIRMATION_REFERENCE_REQUIRED', '请读取真实已保存条目。')
    index = reference['item_index']
    if record.confirmation_tool and record.confirmation_tool != call['name']:
        return ('CONTENT_CONFIRMATION_TOOL_MISMATCH', '该条目的交付工具与原确认条件不一致。')
    if approval:
        if value.tool != call['name'] or index not in approval:
            return ('CONTENT_CONFIRMATION_DIFFERENT_ITEM', '本轮没有确认该条目。')
        peers = [row for row in pending if all(any(i['item_index']==n and i.get('awaiting_confirmation') for i in row['items']) for n in approval)
                 and (value.artifact_id is None or row['artifact_id']==value.artifact_id)]
        if len(peers)!=1 or peers[0]['artifact_id']!=artifact.id or value.revision is not None and record.revision!=value.revision:
            return ('CONTENT_CONFIRMATION_AMBIGUOUS', '确认对象或版本不能唯一匹配当前待确认方案。')
    if (value.tool==call['name'] and (value.wait_all or index in value.wait_for) or index in record.confirmation_items) and index not in approval:
        message = f'第 {index} 项在等待用户确认，本次未派发。'
        if call['name'] == 'generate_image':
            message += '如本轮工具提供确认提议字段，' + proposal_guidance(proposal_field)
        return ('CHAT_MEDIA_AWAITING_USER', message)
    return None

MEDIA = frozenset({'generate_image', 'generate_video'})
def text(request):
    return '\n'.join(part.text for part in request.content if getattr(part, 'type', None) == 'text')


def requires_review(state, tool, reference):
    from .content_objects import _load_record
    selection = {key: reference[key] for key in ('artifact_id', 'item_index', 'sha256') if key in reference}
    _, record, _ = _load_record(state, selection)
    return record.confirmation_tool == tool and selection['item_index'] in record.confirmation_items


def slot(state, tool, reference):
    from . import content_objects as content

    if tool not in MEDIA:
        return None
    selection = {key: reference[key] for key in ('artifact_id', 'item_index', 'sha256') if key in reference}
    _, record, _ = content._load_record(state, selection)
    if record.confirmation_items and record.confirmation_tool == tool:
        return f"{record.object_key}:{selection['item_index']}"
    return None


def check(call, state, user_text, *, latest_directive=None, semantic=None, allow_new=False, proposal_field=None):
    if call['name'] not in MEDIA:
        return None
    # Missing semantics cannot approve anything. Previously committed conditions
    # still apply; the normal semantic/model path can identify their real target.
    return _check_directive(call, state, semantic or MediaDirective(), allow_new=allow_new,
                            proposal_field=proposal_field)
