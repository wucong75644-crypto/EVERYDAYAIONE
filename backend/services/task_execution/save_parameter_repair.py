"""Scoped metadata-only repair of an immutable, visible save proposal.

No second artifact store, business dispatch, or model-authored replacement body.
The expanded call still goes through the existing save checks and transaction.
"""
from __future__ import annotations

import copy
import json

from . import content_objects as co
from .contracts import TaskError
from .reducer import digest

FIELD = 'parameter_repair'
GUIDANCE = ('本轮完整原稿已由后台保留。仅用repair引用当前proposal_ref，按所附路径修正参数；'
            '不提交text/document/base，不重写正文、标题、方案数量或顺序，不输出保存说明。'
            '素材是数组，reference是对象；错放的非空参数须映射到合法位置，不能丢弃以通过校验。'
            '后台校验参数后用同一原稿保存；保存回执成功才表示已保存。')


def read(runtime, request=None):
    from .content_delivery import current
    record = current(runtime, request)
    repair = record.get(FIELD)
    if not repair or record.get('phase') == 'committed':
        return None
    if (repair.get('version') != 1 or repair.get('source_sha256') != digest(repair.get('arguments'))
            or repair.get('status') not in {'ready', 'blocked'}
            or repair.get('status') == 'ready' and repair.get('body_sha256') != digest(_body(repair['arguments']))
            or repair.get('display_sha256') != digest(repair.get('display_text'))):
        raise TaskError('CONTENT_REPAIR_PROPOSAL_CHANGED')
    return repair


def _body(args):
    if 'text' in args and 'document' not in args:
        co.SaveContent.model_validate({'text': args['text']})
        return {'text': args['text']}
    if 'document' not in args or any(k in args for k in ('text', 'base', 'message_source')):
        raise ValueError('not a complete authoring proposal')
    document = copy.deepcopy(args['document'])
    for item in document['items']:
        item.pop('materials', None)
        item.pop('options', None)
    co.ContentDocument.model_validate(document)
    return {'document': document}


def _item_properties(parameters):
    from services.tools.argument_validation import _local_schema_reference
    def resolve(node):
        if '$ref' in node:
            return resolve(_local_schema_reference(parameters, node['$ref']))
        if 'anyOf' in node:
            return resolve(next(n for n in node['anyOf'] if n.get('type') != 'null'))
        return node
    document = resolve(parameters['properties']['document'])
    return resolve(document['properties']['items']['items'])['properties']


def arm(runtime, request, blocks, parameters):
    """Capture only a complete new draft, before the rejection is committed."""
    from .content_delivery import current, KEY, checked_size
    value = current(runtime, request)
    if read(runtime, request) or value.get('phase') != 'proposed' or value.get('projection_source') != 'tool':
        return
    calls = value.get('calls') or []
    if (not parameters or value.get('finish_reason') != 'tool_calls'
            or len(calls) != 1 or calls[0].get('name') != co.SAVE):
        return
    try:
        args = json.loads(calls[0]['arguments'])
    except (ValueError, TypeError, KeyError):
        return
    if (not isinstance(args, dict) or any(k in args for k in ('base', 'message_source'))
            or sum(k in args for k in ('text', 'document')) != 1):
        return
    preview = next((b for b in blocks if b.get('content_delivery_id') == value.get('logical_delivery_id')), None)
    if preview is None or not preview.get('text'):
        return
    body_hash, paths, removals, definitions, status = None, {}, {}, {}, 'blocked'
    try:
        body = _body(args)
        body_hash = digest(body)
        document = co.SaveContent.model_validate({'text': body['text']}).document if 'text' in body else co.ContentDocument.model_validate(body['document'])
        structured = bool(document.shared_blocks or any(item.blocks for item in document.items))
        document = document.model_copy(update={'version': 3 if structured else document.version,
                                               'text_format': value.get('text_format')})
        if co.render(document) == preview['text']:
            props = _item_properties(parameters) if 'document' in body else {}
            fields = {k: copy.deepcopy(props[k]) for k in ('materials', 'options') if k in props}
            paths = {f'/document/items/{i}/{k}': node for i in range(len(args.get('document', {}).get('items', [])))
                     for k, node in fields.items()}
            removals = {f'/{k}': k for k in args if k not in parameters['properties'] and k in fields}
            definitions = copy.deepcopy(parameters.get('$defs', {}))
            if paths or removals:
                status = 'ready'
    except (ValueError, TypeError, KeyError, AttributeError, StopIteration):
        pass  # Preserve the visible text and stop if metadata repair is unsafe.
    repair = {'version': 1, 'status': status, 'proposal_ref': 'proposal_' + digest([
        str(runtime.task_id), value['input_revision'], value['proposal_id'], digest(args)])[:28],
        'arguments': args, 'source_sha256': digest(args), 'source_call_id': calls[0]['id'],
        'body_sha256': body_hash, 'display_text': preview['text'], 'display_sha256': digest(preview['text']),
        'text_format': value.get('text_format'), 'paths': paths, 'removals': removals,
        'definitions': definitions}
    runtime.checkpoint_base[KEY] = checked_size({**value, FIELD: repair})


def schema(runtime, request=None):
    repair = read(runtime, request)
    if repair is None:
        return None
    branches = []
    for path, value in repair['paths'].items():
        branches.append({'type': 'object', 'additionalProperties': False,
            'required': ['op', 'path', 'value'], 'properties': {
                'op': {'const': 'set'}, 'path': {'const': path}, 'value': copy.deepcopy(value)}})
    for path in repair['removals']:
        branches.append({'type': 'object', 'additionalProperties': False,
            'required': ['op', 'path'], 'properties': {'op': {'const': 'remove'}, 'path': {'const': path}}})
    # A text-only body with no supported metadata has no safe parameter repair.
    patch = {'oneOf': branches} if branches else {'not': {}}
    definitions, needed = {}, list(branches)
    while needed:
        node = needed.pop()
        if isinstance(node, dict):
            ref = node.get('$ref', '')
            if ref.startswith('#/$defs/') and ref[8:] not in definitions:
                definitions[ref[8:]] = copy.deepcopy(repair['definitions'][ref[8:]])
                needed.append(definitions[ref[8:]])
            needed.extend(node.values())
        elif isinstance(node, list):
            needed.extend(node)
    return {'type': 'object', 'additionalProperties': False, 'required': ['repair'],
        '$defs': definitions, 'properties': {'repair': {
            'type': 'object', 'additionalProperties': False, 'required': ['proposal_ref', 'patches'],
            'properties': {'proposal_ref': {'type': 'string', 'const': repair['proposal_ref']},
                'patches': {'type': 'array', 'minItems': 1, 'maxItems': max(1, len(branches)), 'items': patch}}}}}


def offer(runtime, request, tools):
    parameters = schema(runtime, request)
    if parameters is None:
        return tools
    result = copy.deepcopy(tools)
    for tool in result:
        if tool.get('function', {}).get('name') == co.SAVE:
            tool['function'].update(description=GUIDANCE, parameters=parameters)
    return result


def feedback(runtime, request, result):
    parameters = schema(runtime, request)
    if parameters is None:
        return result
    repair = read(runtime, request)
    return {**{k: v for k, v in result.items() if k not in ('parameters', 'required_fields', 'allowed_forms', 'message')},
        'message': GUIDANCE, 'parameters': parameters, 'proposal_ref': repair['proposal_ref'],
        'recovery': {'action': 'repair_parameters'},
        'allowed_repairs': list(repair['paths']) + list(repair['removals'])}


def _normalized(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _preserved(value, targets):
    value = _normalized(value)
    if value in (None, '', [], {}):
        return True
    if isinstance(value, list):
        return all(any(item in target for target in targets if isinstance(target, list)) for item in value)
    return any(value == target for target in targets)


def expand(runtime, request, raw):
    repair = read(runtime, request)
    if repair is None:
        if 'repair' in raw:
            raise TaskError('CONTENT_REPAIR_PROPOSAL_UNAVAILABLE')
        return raw
    if repair['status'] == 'blocked':
        raise TaskError('CONTENT_REPAIR_UNAVAILABLE')
    from jsonschema import Draft202012Validator
    error = next(Draft202012Validator(schema(runtime, request)).iter_errors(raw), None)
    if error is not None:
        from .reference_prompt_format import FormatArgumentsError
        raise FormatArgumentsError([{'path': '$.repair', 'reason': '只接受当前proposal_ref及所列参数路径；不重新提交正文。'}], code=co.INVALID_OBJECT)
    candidate = copy.deepcopy(repair['arguments'])
    seen, removed = set(), []
    for patch in raw['repair']['patches']:
        path = patch['path']
        if path in seen:
            raise TaskError('CONTENT_REPAIR_PATH_DUPLICATE')
        seen.add(path)
        parts = path.split('/')[1:]
        if patch['op'] == 'remove':
            removed.append((repair['removals'][path], candidate.pop(parts[0], None)))
        else:
            candidate['document']['items'][int(parts[2])][parts[3]] = copy.deepcopy(patch['value'])
    for field, value in removed:
        targets = [item.get(field) for item in candidate.get('document', {}).get('items', [])]
        if not _preserved(value, targets):
            raise TaskError('CONTENT_REPAIR_MAPPING_REQUIRED')
    if digest(_body(candidate)) != repair['body_sha256']:
        raise TaskError('CONTENT_REPAIR_BODY_CHANGED')
    return candidate


def verify_display(runtime, request, text):
    repair = read(runtime, request)
    if repair is not None and (text != repair['display_text'] or digest(text) != repair['display_sha256']):
        raise TaskError('CONTENT_REPAIR_BODY_CHANGED')


def note_expansion(runtime, request, call_id, arguments):
    repair = read(runtime, request)
    if repair is not None:
        repair['repair_call_id'] = call_id
        repair['canonical_sha256'] = digest(arguments)


class RepairNoticeSink:
    """Keep necessary questions/failure notices separate from the frozen draft."""
    def __init__(self, target, runtime, request):
        self.target, self.runtime, self.request = target, runtime, request

    def __getattr__(self, name):
        return getattr(self.target, name)

    def _project(self, block):
        if (block.get('type') == 'text' and not block.get('content_delivery_id')
                and not block.get('content_artifact_id') and read(self.runtime, self.request) is not None):
            from .content_delivery import current
            identity = current(self.runtime, self.request)['logical_delivery_id']
            block['content_delivery_id'] = identity + ':save-status:' + digest(block.get('text', ''))[:20]

    async def on_block(self, block):
        self._project(block)
        await self.target.on_block(block)

    async def on_block_update(self, block):
        self._project(block)
        await self.target.on_block_update(block)


def failure_notice(runtime, request):
    from .content_delivery import current
    value = current(runtime, request)
    return {'type': 'text', 'text': co.SAVE_FAILED_TEXT,
            'content_delivery_id': value['logical_delivery_id'] + ':save-status:' + digest(co.SAVE_FAILED_TEXT)[:20],
            'content_incomplete': True, 'content_delivery_final': True, 'task_status': 'partial'}
