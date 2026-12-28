"""Control replies referencing native MCP evidence. Only a provider copy gets text."""
import asyncio
import json

from .reducer import digest

KEY = '_managed_control'
ACTIONS = {'import_task_result', 'read_task_text', 'read_task_result', 'reuse_task_text'}
UNAVAILABLE = '{"ok":false,"code":"TASK_NATIVE_RESULT_UNVERIFIED"}'


def _get(obj, field):
    return obj.get(field) if isinstance(obj, dict) else getattr(obj, field, None)


def _managed(state):
    # Import requires the exact capability of the validated journal entry.
    # A reused artifact may belong to a different step. Follow the original reference.
    from .native_results import MCP_VALIDATOR
    from services.tools.mcp_allowlist import TOOLS
    samples = {tool.capability for tool in TOOLS.values()}
    steps = {_get(s, 'id'): _get(s, 'capability') for s in _get(state, 'steps') or ()}
    artifacts = [a for a in _get(state, 'artifacts') or ()
                 if MCP_VALIDATOR in (_get(a, 'validations') or ())]
    synthetic = {(_get(a, 'reference'), _get(a, 'source_call_id')) for a in artifacts
                 if steps.get(_get(a, 'step_id')) in samples and str(_get(a, 'id')).startswith('native-read-')}
    return {_get(a, 'id'): a for a in artifacts
            if (_get(a, 'reference'), _get(a, 'source_call_id')) not in synthetic}


def _proof(key, action, args, artifact):
    return dict(call_id=key, action=action, args_sha256=digest(args), artifact_id=artifact.id,
                source_task_id=str(artifact.source_task_id), source_call_id=artifact.source_call_id,
                reference=artifact.reference, result_sha256=artifact.sha256)


def protect(message, state, action, args, result):
    if action not in ACTIONS or not result.get('ok'):
        return
    artifact = _managed(state).get(result.get('imported_artifact_id') or result.get('reused_artifact_id')
                                   or result.get('artifact_id') or args.get('artifact_id'))
    if artifact is not None:
        message[KEY] = _proof(message['tool_call_id'], action, args, artifact)
        message['content'] = UNAVAILABLE


def _json(value):
    try:
        data = json.loads(value)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError, RecursionError):
        return {}


def declarations(messages):
    return {c['id']: c['function'] for m in messages if m.get('role') == 'assistant'
            for c in m.get('tool_calls') or () if isinstance(c, dict) and c.get('id')
            and isinstance(c.get('function'), dict) and isinstance(c['function'].get('name'), str)
            and c['function']['name'] in ACTIONS}


def protected(messages, state, blocks=()):
    """Old checkpoints have no marker. Match control arguments or returned artifact IDs."""
    keys = {m.get('tool_call_id') for m in messages if KEY in m}
    artifacts = _managed(state)
    if not artifacts:
        return keys
    calls = {_get(a, 'source_call_id') for a in artifacts.values()}
    controls = declarations(messages)
    for key, fn in controls.items():
        args = _json(fn.get('arguments'))
        selectors = ('artifact_id', 'source_artifact_id', 'tool_call_id')
        if (not args or any(k in args and args[k] is not None and not isinstance(args[k], str) for k in selectors)
                or args.get('artifact_id') in artifacts or args.get('source_artifact_id') in artifacts
                or args.get('tool_call_id') in calls):
            keys.add(key)
    for item in (*messages, *blocks):
        if not isinstance(item, dict):
            continue
        key = item.get('tool_call_id')
        if key in controls or item.get('tool_name') in ACTIONS:
            body = _json(item.get('content') or item.get('output'))
            if any(isinstance(body.get(k), str) and body[k] in artifacts
                   for k in ('artifact_id', 'imported_artifact_id', 'reused_artifact_id')):
                keys.add(key)
    return keys


def reference(message):
    proof = message.get(KEY)
    fields = ('call_id', 'action', 'args_sha256', 'artifact_id', 'source_task_id',
              'source_call_id', 'reference', 'result_sha256')
    return {'role': 'tool', 'tool_call_id': message.get('tool_call_id'), 'content': UNAVAILABLE,
            KEY: {k: proof[k] for k in fields if isinstance(proof, dict) and isinstance(proof.get(k), str)}}


async def resolve(runtime, context, message, fn):
    from .native_results import read_result
    from services.tools.mcp_allowlist import TOOL_NAME
    state = runtime.task_execution_state
    proof = message[KEY]
    action = fn['name']
    args = _json(fn['arguments'])
    artifact = _managed(state)[proof['artifact_id']]
    if (str(runtime.task_id) != context.task_id or context.task_id != str(artifact.source_task_id)
            or str(artifact.delivery_task_id) != context.task_id
            or proof != _proof(message['tool_call_id'], action, args, artifact)):
        return
    if action == 'import_task_result':
        if args.get('tool_call_id') != artifact.source_call_id or args.get('step_id') != artifact.step_id:
            return
    elif action == 'reuse_task_text':
        source = _managed(state)[args['source_artifact_id']]
        if (args.get('source_logical_task_id') != str(state.root_task_id) or args.get('step_id') != artifact.step_id
                or (source.reference, source.sha256, source.source_call_id) !=
                   (artifact.reference, artifact.sha256, artifact.source_call_id)):
            return
    elif args.get('artifact_id') != artifact.id:
        return
    found = await runtime.task_artifact_reader.native_result(state, artifact_id=artifact.id)
    row = found['record']
    if row['tool_name'] == TOOL_NAME:
        return
    verified = await asyncio.to_thread(read_result, state, artifact, row, context=context)
    result = dict(ok=True, revision=state.revision)
    if action in {'import_task_result', 'read_task_result'}:
        result.update(verified)
        if action == 'import_task_result':
            result['imported_artifact_id'] = artifact.id
    elif action == 'reuse_task_text':
        result.update(text=verified['text'], reused_artifact_id=artifact.id)
    else:
        result.update(text=verified['text'], artifact_id=artifact.id, sha256=artifact.sha256)
    return dict(role='tool', tool_call_id=message['tool_call_id'], content=json.dumps(result, ensure_ascii=False))
