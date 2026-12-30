"""KIE Claude Messages conversion after desktop media admission and asset resolution."""
import json

from services.desktop_inference import InferenceError


def _invalid():
    return InferenceError(400, 'unsupported_capability', '请检查 Claude 的消息、工具参数和图片类型')


def _part(part):
    if part['type'] == 'text':
        return part
    if part['type'] != 'image_url':
        raise _invalid()
    url = part['image_url'].get('url', '')
    if url.startswith('https://'):
        # Only workspace-resolved URLs reach this converter.
        source = dict(type='url', url=url)
    else:
        header, _, data = url.partition(',')
        if not data or header not in ('data:image/png;base64', 'data:image/jpeg;base64',
                                      'data:image/webp;base64'):
            raise _invalid()
        source = dict(type='base64', media_type=header[5:-7], data=data)
    return dict(type='image', source=source)


def claude_payload(model_id, args, *, stream):
    messages, system = [], []
    for item in args['messages']:
        role, content = item['role'], item.get('content')
        if role == 'system':
            if messages:
                raise _invalid()
            system.append(dict(type='text', text=content))
            continue
        if role == 'tool':
            role = 'user'
            blocks = [dict(type='tool_result', tool_use_id=item['tool_call_id'], content=content)]
        elif isinstance(content, list):
            blocks = [_part(p) for p in content]
        else:
            blocks = [dict(type='text', text=content)] if content else []
        for call in item.get('tool_calls') or []:
            function = call['function']
            try:
                arguments = json.loads(function['arguments'])
                if not isinstance(arguments, dict):
                    raise _invalid()
                json.dumps(arguments, allow_nan=False)
            except (ValueError, RecursionError):
                raise _invalid() from None
            blocks.append(dict(type='tool_use', id=call['id'], name=function['name'], input=arguments))
        if not blocks:
            raise _invalid()
        if messages and messages[-1]['role'] == role:
            messages[-1]['content'].extend(blocks)
        else:
            messages.append(dict(role=role, content=blocks))
    if not messages or messages[0]['role'] != 'user':
        raise _invalid()
    body = dict(model=model_id, messages=messages, stream=stream, max_tokens=args['max_tokens'])
    if system:
        body['system'] = system
    if 'temperature' in args:
        if args['temperature'] > 1:
            raise _invalid()
        body['temperature'] = args['temperature']
    if args.get('tools'):
        body['tools'] = []
        for tool in args['tools']:
            f = tool['function']
            schema = f.get('parameters') or {'type': 'object', 'properties': {}}
            entry = dict(name=f['name'], input_schema=schema,
                         description=f.get('description') or f['name'])
            if f.get('strict'):
                entry['strict'] = True
            body['tools'].append(entry)
        choice = args.get('tool_choice', 'auto')
        if isinstance(choice, dict):
            body['tool_choice'] = dict(type='tool', name=choice['function']['name'])
        else:
            body['tool_choice'] = dict(type='any' if choice == 'required' else choice)
    return body


def _responses_payload(model_id, args):
    from services.adapters.kie.chat_adapter import KieChatAdapter

    inputs = []
    for msg in args['messages']:
        if msg['role'] == 'tool':
            inputs.append(dict(type='function_call_output', call_id=msg['tool_call_id'],
                               output=msg['content']))
            continue
        if msg.get('content'):
            inputs.extend(KieChatAdapter._responses_content([msg]))
        for call in msg.get('tool_calls') or []:
            function = call['function']
            inputs.append(dict(type='function_call', call_id=call['id'],
                               name=function['name'], arguments=function['arguments']))
    body = dict(model=model_id, input=inputs, max_output_tokens=args['max_tokens'],
                stream=args.get('stream', False))
    # KIE Responses only documents auto. Never silently weaken a forced tool.
    choice = args.get('tool_choice', 'auto')
    if choice not in ('auto', 'none'):
        raise InferenceError(400, 'unsupported_capability', 'GPT 工具选择仅支持 auto 或 none')
    if args.get('tools') and choice == 'auto':
        body['tools'] = [dict(type='function', **t['function']) for t in args['tools']]
        body['tool_choice'] = 'auto'
    return body


def _hydrogen_payload(args):
    messages = []
    for msg in args['messages']:
        if args.get('tools') or msg['role'] == 'tool' or msg.get('tool_calls'):
            raise InferenceError(400, 'unsupported_capability', '该模型不支持本地工具')
        if isinstance(msg.get('content'), list):
            # KIE's OpenAI-compatible Gemini endpoint uses image_url for all media.
            content = [dict(type='image_url', image_url=p['video_url'])
                       if p['type'] == 'video_url' else p for p in msg['content']]
            msg = dict(msg, content=content)
        messages.append(msg)
    return dict(messages=messages, stream=args.get('stream', False),
                include_thoughts=False, max_tokens=args['max_tokens'])


def build_payload(model_id, args):
    """Only after ChatRequest and desktop media admission; never forward internal flags."""
    args = {k: v for k, v in args.items() if v is not None}
    if model_id in ('claude-haiku-5-5', 'claude-sonnet-5-6'):
        body = claude_payload(model_id, args, stream=args.get('stream', False))
        if model_id == 'claude-haiku-5-5':
            body['thinkingFlag'] = False
        return body
    if model_id == 'gpt-6-1-terra':
        return _responses_payload(model_id, args)
    if model_id == 'gemini-4-hydrogen':
        return _hydrogen_payload(args)
    raise InferenceError(400, 'unsupported_capability', '不支持的模型')
