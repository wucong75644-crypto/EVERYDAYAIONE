"""Model-only projection of host control receipts, including Actor replay."""

import json

from services.tools.argument_validation import _issues


def _forms(tools):
    for entry in tools or ():
        function = entry.get('function') if isinstance(entry, dict) else None
        if isinstance(function, dict) and isinstance(function.get('name'), str):
            schema = function.get('parameters')
            if isinstance(schema, dict) and schema.get('type') == 'object':
                yield function['name'], schema


def _offered(hint, forms):
    schema = forms.get(hint['tool'])
    if not schema:
        return False
    args = [hint['arguments']] if 'arguments' in hint else hint.get('calls', [])
    try:
        return isinstance(args, list) and bool(args) and all(isinstance(arg, dict) and not _issues(
            arg, schema, image_hints=False) for arg in args)
    except (AttributeError, TypeError, KeyError, ValueError, RecursionError):
        return False


def _narrow(record, forms):
    if not isinstance(record, dict):
        return False
    changed = False
    for field in ('next_step', 'recovery'):
        hint = record.get(field)
        if not isinstance(hint, dict) or not isinstance(hint.get('tool'), str) or _offered(hint, forms):
            continue
        changed = True
        if field == 'next_step':
            record.pop(field)
            record.pop('selection_arguments', None)
        else:
            hint.pop('tool')
            hint.pop('arguments', None)
            if 'calls' in hint:
                hint['required_sources'] = hint.pop('calls')
    return changed


def _images(group, forms):
    changed = False
    if isinstance(group, dict):
        for key in ('images', 'candidates', 'image_results', 'image_reference_catalog',
                    'new_uploads', 'quoted_images'):
            rows = group.get(key)
            if isinstance(rows, list):
                for row in rows:
                    changed |= _narrow(row, forms)
    return changed


READ_REQUIRED = '尚未读取所选版本的完整条目，本次不能修订。'
SOURCE_UNVERIFIED = (
    '无法核对所选来源，本次没有展示或生成。最近目录不代表全部历史；'
    '游标无效时从第一页重查，不沿用其他输入的游标或image_ref。定位候选不代表已核图。'
    'has_more=true表示还有后续页；没有更多结果或多个候选仍无法核实时请用户说明。')


def _host_notice(name, facts):
    """Rebuild known host slots on replay independently of historical wording."""
    from services.handlers.chat.content_tools import DISCOVER, READ, LIST_IMAGES
    from .content_revision import READ_GUIDANCE

    code = facts.get('code')
    if name == DISCOVER and facts.get('status') == 'read_before_revision':
        notice = READ_REQUIRED
    elif (name in (READ, LIST_IMAGES) and facts.get('ok') is False
          and set(facts) == {'ok', 'code', 'message'} and isinstance(code, str)
          and code.startswith('CHAT_') and code not in (
              'CHAT_IMAGE_VISUAL_BUDGET_EXHAUSTED', 'CHAT_CONTENT_VERSION_UNAVAILABLE')):
        notice = SOURCE_UNVERIFIED
    elif name == 'save_task_text' and code == 'CONTENT_READ_REQUIRED':
        notice = '尚未保存、接回任务或提交生成。' + READ_GUIDANCE
    else:
        return False
    if facts.get('message') == notice:
        return False
    facts['message'] = notice
    return True


def _discovery(facts, offered, candidate_allowed):
    """Old discovery text is evidence of a lookup, never a current definition."""
    from services.handlers.chat.content_tools import DISCOVER
    status = facts.get('status')
    rows = facts.get('tools')
    if status not in ('ready', 'check_next_turn') or not isinstance(rows, list) or not rows:
        return False
    current = []
    for row in rows:
        name = row.get('name') if isinstance(row, dict) else None
        if not isinstance(name, str):
            continue
        if status == 'ready':
            if name in offered:
                current.append(offered[name])
        elif name in offered or (DISCOVER in offered and (candidate_allowed is None or candidate_allowed(name))):
            # A lookup candidate need not have been loaded. Keep its identity,
            # without turning a past suggestion into an executable definition.
            current.append({'name': name})
    if current == rows:
        return False
    if not current:
        facts.update(historical_status=status, status='historical', match_count=len(rows))
    facts['tools'] = current
    return True


def project_control_hints(messages, tools, *, originals=None, candidate_allowed=None):
    """Project only paired host controls and marked context, never authored payloads."""
    from services.handlers.chat.content_tools import CONTROLS, DISCOVER
    from .request_resolution import SELECT
    from .content_objects import SAVE

    forms = dict(_forms(tools))
    offered = {f['name']: f for t in tools or () if isinstance(t, dict)
               and isinstance(f := t.get('function'), dict) and isinstance(f.get('name'), str)}
    controls = CONTROLS.union((SELECT, SAVE))
    result = list(messages)
    pending = {}
    for index, source in enumerate(originals if originals is not None else messages):
        role = source.get('role')
        name = None
        if role == 'assistant':
            pending = {call['id']: call['function'].get('name') for call in source.get('tool_calls') or ()
                       if isinstance(call, dict) and isinstance(call.get('id'), str)
                       and isinstance(call.get('function'), dict)}
            continue
        if role == 'tool':
            key = source.get('tool_call_id')
            name = pending.pop(key, None) if isinstance(key, str) else None
            if not isinstance(name, str) or name not in controls:
                continue
        elif role != 'system' or source.get('_host_context_kind') not in ('task_execution', 'existing_image_delivery'):
            continue
        if candidate_allowed is not None and name != DISCOVER:
            # Retry authorization only changes registered tools, not host controls.
            continue
        text = messages[index].get('content')
        if not isinstance(text, str):
            continue
        prefix, sep, body = text.rpartition('\n') if role == 'system' else ('', '', text)
        try:
            facts = json.loads(body)
        except (ValueError, RecursionError):
            continue
        if not isinstance(facts, dict):
            continue
        changed = _host_notice(name, facts) | _narrow(facts, forms) | _images(facts, forms)
        if name == DISCOVER:
            changed |= _discovery(facts, offered, candidate_allowed)
        request = facts.get('current_request')
        if role == 'system' and isinstance(request, dict):
            resolution = request.get('resolution')
            if isinstance(resolution, dict):
                changed |= _narrow(resolution.get('rejection'), forms)
            changed |= _images(request, forms)
            rows = request.get('recent_requests')
            if isinstance(rows, list):
                for row in rows:
                    changed |= _images(row, forms)
        if changed:
            result[index] = dict(messages[index], content=prefix + sep + json.dumps(facts, ensure_ascii=False))
    return result
