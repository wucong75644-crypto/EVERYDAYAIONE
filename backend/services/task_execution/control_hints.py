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


def _control_batch(messages, index, discover):
    """Pair a single assistant batch. Never infer a lookup from the reply text."""
    pending, lookups = {}, {}
    for call in messages[index].get('tool_calls') or ():
        if not isinstance(call, dict) or not isinstance(key := call.get('id'), str):
            continue
        fn = call.get('function')
        fn = fn if isinstance(fn, dict) else {}
        if fn.get('name') != discover:
            pending[key] = fn.get('name')
        elif key in lookups or not key.strip() or call.get('type') != 'function':
            lookups[key] = None
        else:
            lookups[key] = fn

    # Duplicate replies still require visibility filtering, but cannot prove
    # a unique query or recovery ID. Non-discovery controls remain single-use.
    if lookups:
        seen = set()
        for i in range(index + 1, len(messages)):
            if messages[i].get('role') != 'tool':
                break
            key = messages[i].get('tool_call_id')
            if isinstance(key, str) and key in lookups:
                if key in seen:
                    lookups[key] = None
                seen.add(key)
    return pending, lookups, pending.keys() & lookups.keys()


def _hosted_query(raw, hosted):
    """An empty exact result has no name. Only its paired request can identify it."""
    from services.handlers.chat.content_tools import discovery_key, lookup_error
    from services.tools.argument_validation import decode_tool_arguments

    if not hosted or not isinstance(raw, str):
        return False
    try:
        args = decode_tool_arguments(raw)
        return (set(args) == {'query'} and not lookup_error(args)
                and discovery_key(args['query']) in hosted)
    except (ValueError, TypeError, RecursionError):
        return False


def _discovery(facts, offered, candidate_allowed, browse_visible, usage_visible, query_id,
               hosted, arguments):
    """Reproject each visible lookup item, never treating history as a definition."""
    from services.handlers.chat.content_tools import DISCOVER
    mode = facts.get('mode')
    if mode in ('browse', 'usage', 'recovery') and facts.get('ok') is True:
        visible = usage_visible if mode != 'browse' else browse_visible
        if mode == 'recovery' and query_id is None:
            visible = None
        options = {'query_id': query_id} if mode == 'recovery' else {}
        # Keep the original page for the gateway's per-attempt scope check.
        # An altered page would falsely imply the same continuation boundary.
        if DISCOVER in offered and (candidate_allowed is None or (
                visible is not None and visible(facts, offered, **options))):
            return False
        facts.clear()
        facts.update(ok=True, mode=mode, status='historical')
        return True
    status = facts.get('status')
    if (status == 'revision_before_execution' and candidate_allowed is not None
            and not candidate_allowed('generate_image')):
        facts.clear()
        facts.update(ok=True, status='historical', tools=[])
        return True
    rows = facts.get('tools')
    if status == 'hosted' and rows == []:
        # Reference filtering runs first. The provider has not selected its
        # protocol yet, so defer only while discovery itself is still offered.
        if DISCOVER in offered and (candidate_allowed is None or _hosted_query(arguments, hosted)):
            return False
        facts.clear()
        facts.update(ok=True, status='historical', tools=[])
        return True
    if status not in ('ready', 'check_next_turn', 'mixed', 'hosted', 'prerequisite') or not isinstance(rows, list) or not rows:
        return False
    itemized = status == 'mixed' or any(isinstance(row, dict) and 'status' in row for row in rows)
    current = []
    for row in rows:
        name = row.get('name') if isinstance(row, dict) else None
        if not isinstance(name, str):
            continue
        state = row.get('status') if itemized else status
        if state not in ('ready', 'check_next_turn', 'hosted', 'prerequisite'):
            continue
        if hosted is not None and state == 'hosted' and name.casefold() not in hosted:
            continue
        if name not in offered and (state == 'ready' or DISCOVER not in offered
                                    or (candidate_allowed is not None and not candidate_allowed(name))):
            continue
        if not itemized:
            # Legacy receipts and exact lookup keep their original wire format.
            current.append(offered[name] if state == 'ready' else {'name': name})
            continue
        # Never copy an old action description, schema or prerequisites onto a
        # retry. A hosted result or a missing condition is only a previous fact.
        item = {'name': name, 'status': state}
        # The adapter may still replace a local function with a hosted tool.
        # A preliminary offer can never promote an old candidate to ready.
        if ((state == 'hosted' and hosted is None) or state == 'prerequisite'
                or (state == 'check_next_turn' and name in offered)):
            item['historical_status'] = state
        current.append(item)
    if not current:
        facts.update(historical_status=status, status='historical')
    elif itemized:
        states = {item['status'] for item in current}
        facts['status'] = next(iter(states)) if len(states) == 1 else 'mixed'
    facts['tools'] = current
    return current != rows or status != facts['status']


def project_control_hints(messages, tools, *, originals=None, candidate_allowed=None, browse_visible=None,
                          usage_visible=None, hosted=None):
    """Project only paired host controls and marked context, never authored payloads."""
    from services.handlers.chat.content_tools import CONTROLS, DISCOVER
    from .request_resolution import SELECT
    from .content_objects import SAVE

    forms = dict(_forms(tools))
    offered = {f['name']: f for t in tools or () if isinstance(t, dict)
               and isinstance(f := t.get('function'), dict) and isinstance(f.get('name'), str)}
    controls = CONTROLS.union((SELECT, SAVE))
    result = list(messages)
    sources = originals if originals is not None else messages
    pending, lookups, mixed = {}, {}, set()
    for index, source in enumerate(sources):
        role = source.get('role')
        name = None
        mixed_source = False
        if role == 'assistant':
            pending, lookups, mixed = _control_batch(sources, index, DISCOVER)
            continue
        if role != 'tool':
            pending.clear()
            lookups.clear()
            mixed.clear()
        if role == 'tool':
            key = source.get('tool_call_id')
            if not isinstance(key, str):
                continue
            name = pending.pop(key, None)
            if key in lookups:
                name = DISCOVER
                mixed_source = key in mixed
                query = None if mixed_source else lookups[key]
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
        # A conflicting external call ID cannot identify authored JSON as
        # a control. Only the exact anonymous hosted marker is recognizable.
        if mixed_source and facts != {'ok': True, 'status': 'hosted', 'tools': []}:
            continue
        changed = _host_notice(name, facts) | _narrow(facts, forms) | _images(facts, forms)
        if name == DISCOVER:
            changed |= _discovery(facts, offered, candidate_allowed, browse_visible, usage_visible,
                                  key if query else None, hosted, query.get('arguments') if query else None)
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
