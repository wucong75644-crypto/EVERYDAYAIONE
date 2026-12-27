"""A bounded, owner-scoped proposal journal, outside model-readable history.

Only text registration and control-only closure can resume here. Business effects still use their
original operation ledgers, current authorization and input-revision fences.
"""
from __future__ import annotations

import copy
import hashlib
import json
import time

from services.conversation_commands import SafePoint
from . import content_objects as co

KEY = '_content_response_v1'
MAX_BYTES = 1024 * 1024
CONTRACT_VERSION = 1


def input_revision(runtime, request):
    from .request_window import input_revision as identity
    return identity(runtime, request or getattr(runtime, '_content_delivery_request', None))


def current(runtime, request):
    if runtime is None:
        return {}
    value = (getattr(runtime, 'checkpoint_base', {}) or {}).get(KEY) or {}
    return value if (value.get('owner_task_id') == str(runtime.task_id)
        and value.get('input_revision') == input_revision(runtime, request)) else {}


def checked_size(value):
    if len(json.dumps(value, ensure_ascii=False).encode()) > MAX_BYTES:
        from core.exceptions import AppException
        raise AppException('CONTENT_RESPONSE_TOO_LARGE', '本轮可恢复交付记录已达上限，已提交稿件保留，尚未提交的内容没有保存。', 422)
    return value


def saved_batches(runtime, request, *, state=None):
    """Verify the current window's index against immutable committed artifacts."""
    return _saved_batches(runtime, current(runtime, request), str(getattr(runtime, 'task_id', None)), state=state)


def _saved_batches(runtime, value, owner, *, state=None):
    state = state if state is not None else getattr(runtime, 'task_execution_state', None)
    artifacts = {a.id: a for a in co.objects(state)}
    if value.get('contract_version') not in (None, CONTRACT_VERSION):
        return []
    entries = value.get('saved_batches', ())
    if not entries and value.get('phase') == 'committed' and value.get('artifact_id') in artifacts:
        owned = [a for a in artifacts.values() if str(a.delivery_task_id) == owner
                 and co.is_current(state, a.id)]
        if value.get('delivery_complete') is True or len(owned) == 1:
            entries = [{'artifact_id': value['artifact_id']}]  # Proven legacy completion/single batch.
    latest = {}
    for entry in entries:
        artifact = artifacts.get(entry.get('artifact_id'))
        if artifact is None or str(artifact.delivery_task_id) != owner:
            continue
        record = co.ContentRecord.model_validate_json(artifact.inline_text)
        if hashlib.sha256(artifact.inline_text.encode()).hexdigest() != artifact.sha256:
            from .contracts import TaskError
            raise TaskError('CONTENT_OBJECT_CHANGED')
        if (entry.get('revision', record.revision) != record.revision
                or entry.get('sha256', artifact.sha256) != artifact.sha256):
            from .contracts import TaskError
            raise TaskError('CONTENT_BASE_VERSION_CHANGED')
        if not co.is_current(state, artifact.id):
            continue
        latest[record.object_key] = {**entry, 'artifact_id': artifact.id, 'object_key': record.object_key,
            'revision': record.revision, 'sha256': artifact.sha256, 'item_count': len(record.document.items)}
    return list(latest.values())


def receipt(runtime, request, *, state=None):
    value = current(runtime, request)
    batches = _saved_batches(runtime, value, str(getattr(runtime, 'task_id', None)), state=state)
    return _receipt(value, batches, expected=_expected_items(runtime, value))


def inherited_receipt(runtime, request):
    """Read the committed authoring journal without transferring its write ownership."""
    from .request_resolution import binding
    selected = binding(runtime) or {}
    source = selected.get('continuation_source') or {}
    owner = source.get('owner_task_id')
    journal = (getattr(runtime, 'checkpoint_base', {}) or {}).get(KEY) or {}
    if (not owner or getattr(runtime, 'task_image_completion', None) is None
            or selected.get('input_revision') != input_revision(runtime, request)
            or selected.get('execution_task_id') != str(runtime.task_id)
            or journal.get('owner_task_id') != owner
            or journal.get('input_revision') != source.get('input_revision')):
        return _receipt({}, [])
    return _receipt(journal, _saved_batches(runtime, journal, owner), expected=_expected_items(runtime, selected))


def _expected_items(runtime, journal):
    from .request_window import delivery_kinds
    from .request_resolution import binding
    selected = binding(runtime) or {}
    action = selected.get('action') or {}
    if (selected.get('input_revision') == journal.get('input_revision')
            and (selected.get('target') or {}).get('kind') in {'current', 'request'}
            and 'document' in delivery_kinds(action.get('request_context', {}).get('deliveries', ()))):
        return action.get('image_count')
    return None


def _receipt(value, batches, *, expected=None):
    count = sum(row['item_count'] for row in batches)
    remaining = max(0, (expected or 0) - count)
    complete = bool(batches and not remaining and value.get('delivery_complete') is True)
    unconfirmed = (value.get('phase') == 'proposed'
        or value.get('contract_version') not in (None, CONTRACT_VERSION)
        or value.get('phase') == 'committed' and value.get('artifact_id') and not batches)
    status = 'unconfirmed' if unconfirmed else ('complete' if complete else 'open') if batches else 'missing'
    return {'state': status, 'saved_sources': [
        {key: row[key] for key in ('artifact_id', 'revision')} for row in batches],
        'saved_item_count': count,
        **({'remaining_items': remaining} if remaining else {}),
        'allowed_actions': (['continue_writing'] if remaining else ['continue_writing', 'finish_delivery'])
                           if status == 'open' else []}


def is_open(runtime, request):
    return receipt(runtime, request)['state'] == 'open'


def pending_response(runtime, request):
    value = runtime.checkpoint_base.get(KEY)
    if not isinstance(value, dict) or value.get('version') not in (1, 2) or value.get('phase') != 'proposed':
        return None
    if value.get('handoff_root_task_id'):
        # Delivery evidence cannot submit a call. The fenced attempt owns recovery.
        return None
    if strict_stop(runtime, request):
        return None
    if value.get('input_revision') != input_revision(runtime, request):
        runtime.checkpoint_base[KEY] = {**value, 'phase': 'superseded'}
        return None
    if value.get('finish_reason') == 'length' and not (value.get('parameter_repair') or value.get('reply_source')):
        runtime.checkpoint_base[KEY] = {**value, 'phase': 'rejected', 'error_code': 'CONTENT_OUTPUT_INCOMPLETE'}
        return None
    if value.get('control_pending') and value.get('error_code') == 'REQUEST_TARGET_UNRESOLVED':
        from .request_resolution import unresolved
        if unresolved(runtime, request):
            return None  # The same proposal resumes only after its target is resolved.
    calls = value.get('calls') or []
    if value.get('version') == 2:
        from .reducer import digest
        from .contracts import TaskError
        if value.get('calls_sha256') != digest(calls):
            raise TaskError('CONTENT_PROPOSAL_CHANGED')
    if ((value.get('projection_source') == 'visible_text' or value.get('reply_source')) and not calls
            and isinstance(value.get('text'), str)
            and (value.get('reply_source') or value.get('finish_reason') != 'length')):
        return copy.deepcopy(value)
    if (isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict)
            and calls[0].get('name') == co.SAVE and isinstance(calls[0].get('arguments'), str)
            and isinstance(calls[0].get('id'), str) and isinstance(value.get('text'), str)):
        return copy.deepcopy(value)
    return None


async def stage_response(runtime, request, prepared, blocks, turn, model_round, text, calls, finish, build_checkpoint, *, source='tool', control_pending=False, handoff=None, reply_source=False, wire_parameters=None, proposal_arguments=None):
    previous = current(runtime, request)
    value = {'version': 2, 'contract_version': CONTRACT_VERSION, 'phase': 'proposed',
             'owner_task_id': str(runtime.task_id), 'input_revision': input_revision(runtime, request),
             'model_round': model_round, 'text': text, 'calls': copy.deepcopy(calls), 'finish_reason': finish,
             'projection_source': source, 'saved_batches': saved_batches(runtime, request)}
    from services.handlers.chat.content_stream import delivery_id
    from .reducer import digest
    value.update(proposal_id=delivery_id(runtime), logical_delivery_id=delivery_id(runtime),
        calls_sha256=digest(value['calls']))
    if reply_source:
        value['reply_source'] = True
        preview = runtime.checkpoint_base['_content_preview_v1']
        if preview.get('reply_protocol') == 'strict_json':
            value.update(reply_protocol='strict_json', document_sha256=digest(preview.get('reply_document')))
    if previous.get('parameter_repair'):
        value['parameter_repair'] = copy.deepcopy(previous['parameter_repair'])
    text_format = runtime.checkpoint_base['_content_preview_v1'].get('text_format')
    if text_format:
        value['text_format'] = text_format
    if handoff is not None:
        from .reducer import digest
        value.update(handoff_root_task_id=str(handoff['state']['root_task_id']), owner_task_id=str(runtime.task_id),
            calls_sha256=digest(value['calls']))
    if control_pending:
        value['control_pending']=True
    if previous.get('input_revision') == value['input_revision'] and previous.get('control_rejections'):
        value['control_rejections'] = previous['control_rejections']
    if (previous.get('phase') == 'rejected' and previous.get('error_code') == co.DRAFT_CONFLICT
            and previous.get('input_revision') == value['input_revision']):
        value['visible_draft'] = previous.get('visible_draft', previous.get('text', ''))
    raw = json.dumps(value, ensure_ascii=False).encode()
    if len(raw) > MAX_BYTES:
        # Explicit refusal; never silently truncate arguments that might be saved.
        from core.exceptions import AppException
        raise AppException('CONTENT_RESPONSE_TOO_LARGE', '本轮方案超出可恢复记录上限，尚未保存，请分批提交。', 422)
    runtime.checkpoint_base[KEY] = checked_size(value)
    validation = None
    if source == 'tool' and len(calls) == 1 and calls[0].get('name') == co.SAVE:
        from services.tools.argument_validation import ProposalArguments, decode_tool_arguments
        if type(proposal_arguments) is ProposalArguments:
            proposal_arguments.bind_staged_copy(calls[0], value['calls'][0])
        incomplete = finish in {'length', 'incomplete'}
        try:
            arguments = decode_tool_arguments(calls[0]['arguments'], proposal=proposal_arguments, call=calls[0])
        except (ValueError, TypeError, RecursionError):
            incomplete = True
        else:
            if wire_parameters is not None:
                # This is the last point before a restart can register the draft
                # without sampling again. Never publish a wider native fallback.
                from .save_parameter_repair import validate_arguments
                validation = validate_arguments(arguments, wire_parameters)
                if validation[0]:
                    finish_response(runtime, None, {'ok': False, 'code': co.INVALID_OBJECT}, request=request)
                    return validation  # The paired rejection owns the next checkpoint.
        if incomplete:
            from .save_parameter_repair import arm
            offered = (getattr(prepared, 'model_visible_tools', {}).get(co.SAVE)
                       or getattr(prepared, 'content_visible_tools', {}).get(co.SAVE) or {})
            arm(runtime, request, blocks, offered.get('parameters'), proposal_arguments=proposal_arguments)
    if handoff is None and source == 'tool' and len(calls) > 1:
        # Mixed wire arguments are not a replayable save. The first durable
        # projection pairs the validated batch with its handoff attempt or
        # the committed document and the still-pending sibling calls.
        return validation
    started = time.monotonic()
    await runtime.safe_point(SafePoint.BEFORE_TOOL, replay_payload=build_checkpoint(
        prepared.messages, blocks, turn, next_model_round=model_round))
    from services.agent.observability.chat_lifecycle import chat_phase
    chat_phase('content.proposal_saved', task_id=runtime.task_id, model_round=model_round,
               elapsed_ms=(time.monotonic() - started) * 1000, metrics={'rendered_bytes': len(raw)})
    return validation


def finish_response(runtime, block, result, *, request=None, source='tool', delivery_complete=True, state=None):
    value = runtime.checkpoint_base.get(KEY)
    if not isinstance(value, dict):
        if request is None:
            return
        value = {'version': 2, 'input_revision': input_revision(runtime, request)}
    if request is not None and value.get('input_revision') != input_revision(runtime, request):
        runtime.checkpoint_base[KEY] = {**value, 'phase': 'superseded'}
        return
    # Included in the same atomic projection checkpoint as the artifact/blocks.
    updated = {**value,
        'phase': 'committed' if result.get('ok') is True else 'rejected',
        'artifact_id': block.get('content_artifact_id') if block else (result.get('object') or {}).get('artifact_id'),
        'projected': block is not None, 'projection_source': source,
        'owner_task_id': str(runtime.task_id),
        'delivery_complete': delivery_complete if result.get('ok') is True else value.get('delivery_complete', False),
        'error_code': result.get('code'),
        'identity_map': [{key: item[key] for key in ('item_index', 'plan_id', 'blocks') if key in item}
                         for item in (result.get('object') or {}).get('items', ())]}
    updated['contract_version'] = CONTRACT_VERSION
    if result.get('ok') is True:
        repair = updated.pop('parameter_repair', None)
        if repair:
            updated['repair_receipt'] = {key: repair[key] for key in (
                'proposal_ref', 'source_call_id', 'source_sha256', 'body_sha256', 'display_sha256')}
            updated['repair_receipt'].update({key: repair[key] for key in
                ('repair_call_id', 'canonical_sha256') if key in repair})
        obj = result['object']
        batch = {key: obj[key] for key in ('artifact_id', 'object_key', 'revision')}
        batch.update(source_call_id=(value.get('calls') or [{}])[0].get('id'),
                     content_delivery_id=(block or {}).get('content_delivery_id'))
        artifact = next((a for a in co.objects(state if state is not None else runtime.task_execution_state)
                         if a.id == batch['artifact_id']), None)
        if artifact is not None:
            batch['sha256'] = artifact.sha256
            batch['source_call_id'] = artifact.source_call_id
        updated['saved_batches'] = [entry for entry in value.get('saved_batches', ())
            if entry.get('object_key') != batch['object_key']] + [batch]
        updated.pop('closure', None)
    runtime.checkpoint_base[KEY] = checked_size(updated)


def reject_draft(runtime, request, preview, model_round):
    """Close a failed projection without staging a resumable save or its raw JSON."""
    from .reducer import digest
    runtime.checkpoint_base[KEY] = checked_size(dict(
        version=2, contract_version=CONTRACT_VERSION, owner_task_id=str(runtime.task_id),
        input_revision=preview['reply_input_revision'], model_round=model_round,
        proposal_id=preview['id'], logical_delivery_id=preview['id'], reply_source=True,
        calls=[], calls_sha256=digest([]), reply_protocol='strict_json', failure=preview['failure'],
        saved_batches=saved_batches(runtime, request)))
    finish_response(runtime, None, {'ok': False, 'code': 'CONTENT_REPLY_BOUNDARY_INVALID'}, request=request)


UNCONFIRMED = '保存结果尚未确认，请先核对原稿，避免重复保存。'


def reply_arguments(runtime, request, *, image_plan, strict):
    """Regenerate only host fields from current authority, never from replayed flags."""
    from services.handlers.chat import content_tools
    args = {'reply_text': True}
    if strict or image_plan:
        needs_images = content_tools.semantic_intent(request, runtime) == 'write_then_submit_images'
        if needs_images or content_tools.requires_continued_delivery(request, runtime):
            args['continue_execution'] = True
        if needs_images and not image_plan:
            args['new_content'] = True
    return json.dumps(args, separators=(',', ':'))


def _save_identity(runtime, value, preview):
    """Verify the original wire bytes without granting permission to dispatch."""
    from services.handlers.chat.execution_engine import _stable_actor_tool_call_id
    from .reducer import digest

    number = value.get('model_round')
    document = preview.get('reply_document')
    if (value.get('version') != 2 or value.get('projection_source') != 'tool'
            or type(number) is not int or number < 0 or value.get('control_pending')
            or value.get('finish_reason') != 'stop' or not isinstance(document, dict) or not document
            or not isinstance(value.get('text'), str) or not value['text'].strip()
            or value['text'] != preview.get('visible_text') or preview.get('failure')
            or value.get('reply_protocol') and value.get('document_sha256') != digest(document)):
        return None
    calls = value.get('calls')
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        return None
    arguments = calls[0].get('arguments')
    if not isinstance(arguments, str):
        return None
    key = _stable_actor_tool_call_id(runtime.turn_id, number, 0, co.SAVE, arguments)
    expected = [{'id': key, 'name': co.SAVE, 'arguments': arguments}]
    return key if calls == expected and value.get('calls_sha256') == digest(expected) else None


def _original_save(runtime, request, value, preview, key):
    """Only an uncommitted proposal needs a fresh check of execution authority."""
    number = value['model_round']
    from services.handlers.chat import content_tools
    for checkpoint in (getattr(request, 'replay_context', None), runtime.checkpoint_base):
        if checkpoint and 'next_model_round' in checkpoint:
            recorded = checkpoint['next_model_round']
            if type(recorded) is not int or recorded != number:
                return False
    image_plan = content_tools.authors_image_plan(request, runtime)
    if preview.get('image_plan_reply') is not image_plan:
        return False
    arguments = reply_arguments(runtime, request, image_plan=image_plan, strict=True)
    return (value['calls'][0]['arguments'] == arguments
            and not any(item.source_call_id == key for item in co.objects(runtime.task_execution_state)))


def _committed_save(runtime, request, value, key):
    """Bind the current batch and the materialized object to the same original SAVE."""
    state = runtime.task_execution_state
    owned = [a for a in co.objects(state) if str(a.delivery_task_id) == str(runtime.task_id)]
    matches = [a for a in owned if a.source_call_id == key]
    if len(matches) != 1 or matches[0].id != value.get('artifact_id'):
        return False
    rows = value.get('saved_batches')
    if rows is None:
        # Only a legacy journal without a batch index can use this proof.
        if ('saved_batches' in value or 'reply_protocol' in value
                or sum(co.is_current(state, a.id) for a in owned) != 1):
            return False
    else:
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return False
        delivery = value['logical_delivery_id']
        bound = [row for row in rows if row.get('artifact_id') == matches[0].id
                 or row.get('source_call_id') == key or row.get('content_delivery_id') == delivery]
        if (len(bound) != 1 or bound[0].get('artifact_id') != matches[0].id
                or bound[0].get('source_call_id') != key or bound[0].get('content_delivery_id') != delivery):
            return False
    try:
        return any(row['artifact_id'] == matches[0].id for row in saved_batches(runtime, request))
    except (ValueError, TypeError, AttributeError):
        return False


def strict_stop(runtime, request):
    """Check the raw journal before current() can hide a missing or foreign owner."""
    checkpoint = getattr(runtime, 'checkpoint_base', None) or {}
    preview = checkpoint.get('_content_preview_v1')
    value = checkpoint.get(KEY)
    preview = preview if isinstance(preview, dict) else {}
    value = value if isinstance(value, dict) else {}
    if value.get('reply_protocol') != 'strict_json' and preview.get('reply_protocol') != 'strict_json':
        return None
    revision = input_revision(runtime, request)
    if not value:
        # A question or a response not yet authored has no registration journal.
        if preview.get('reply_input_revision') not in (None, revision):
            return None
        if KEY in checkpoint or preview.get('reply_document') or preview.get('visible_text') or preview.get('failure'):
            return UNCONFIRMED
        return None
    if value.get('input_revision') and value['input_revision'] != revision:
        return UNCONFIRMED if preview.get('reply_input_revision') == revision else None
    if value.get('phase') == 'superseded':
        return UNCONFIRMED
    if (not value.get('input_revision') or value.get('owner_task_id') != str(runtime.task_id)
            or value.get('contract_version') not in (None, CONTRACT_VERSION)):
        return UNCONFIRMED
    if value.get('handoff_root_task_id'):
        # Real handoffs carry native calls, never a strict reply registration.
        return UNCONFIRMED if value.get('reply_source') or value.get('reply_protocol') else None
    if (value.get('reply_source') is not True or preview.get('reply_source') is not True
            or preview.get('reply_protocol') != 'strict_json' or preview.get('reply_input_revision') != revision
            or preview.get('owner') != f'{runtime.task_id}:{runtime.turn_id}'
            or not preview.get('id') or value.get('proposal_id') != preview['id']
            or value.get('logical_delivery_id') != preview['id']):
        return UNCONFIRMED
    phase = value.get('phase')
    if phase == 'proposed' and 'parameter_repair' in value:
        return UNCONFIRMED
    if phase == 'rejected':
        return '正文未通过校验，尚未保存。' if value.get('failure') else '正文已保留，保存请求未通过，尚未保存。'
    key = _save_identity(runtime, value, preview)
    if key and phase == 'committed' and _committed_save(runtime, request, value, key):
        return None
    if key and phase == 'proposed' and _original_save(runtime, request, value, preview, key):
        return None
    return UNCONFIRMED
