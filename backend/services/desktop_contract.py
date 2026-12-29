"""Offline export of the opt-in desktop routes, excluding all unrelated website APIs."""
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from api.routes.desktop import DesktopServices, mount_desktop


def _header(name, required=True):
    return dict(name=name, required=required, schema={'type': 'string'}, **{'in': 'header'})



def _object(**fields):
    return {'type': 'object', 'required': list(fields), 'properties': fields}


def _array(item):
    return {'type': 'array', 'items': item}


def _responses():
    text, number, flag = ({'type': name} for name in ('string', 'integer', 'boolean'))
    optional_text = {'type': ['string', 'null']}
    optional_int = {'type': ['integer', 'null']}
    session = _object(access_token=text, refresh_token=text, expires_in=number, token_type=text,
                      org_id=text, session_id=text, user_id=text)
    grant = _object(status={'const': 'ready'}, code=text, state=text)
    attempt = _object(attempt_id=text, attempt_secret=text, expires_in=number)
    attempt['properties'].update(qr_page_url=text, authorization_url=text)
    status = _object(status={'enum': ['cancelled', 'expired', 'pending']})
    model = _object(id=text, object=text, created=number, owned_by=text,
                    capabilities={'type': 'object'})
    model['properties'].update(context_window=number, max_output_tokens=number, display_name=text)
    model['properties']['capabilities']['properties'] = {
        'type': text, 'stream': flag, 'tools': flag,
        'vision': dict(type='boolean', description='当前员工可输入图片，缺失按关闭处理'),
        'video_input': dict(type='boolean', description='当前员工可输入 MP4，独立于图片理解及视频生成'),
        'thinking': dict(type='boolean', description='千问 4 当前是否启用深度思考，按模型选择，不在请求体中设置'),
    }
    message = _object(role=text, content=optional_text)
    message['properties']['tool_calls'] = _array(
        _object(id=text, type=text, function=_object(name=text, arguments=text)))
    caps = _object(chat=flag, image_generation=flag, image_edit=flag, embeddings=flag)
    caps['properties']['video_generation'] = flag
    return {
        'start': attempt, 'result': {'oneOf': [grant, status]}, 'cancel': _object(status={'const': 'cancelled'}),
        'phone': grant, 'password': grant, 'send-code': _object(message=text),
        'exchange': session, 'refresh': session, 'logout': _object(message=text),
        'bootstrap': _object(user=_object(id=text, display_name=text), org=_object(id=text, name=text),
                             credits=_object(balance=number, unit=text), model_base_url=text,
                             default_model=optional_text, capabilities=caps),
        'models': _object(object=text, data=_array(model)),
        'completions': _object(id=text, created=number, model=text, object=text,
                               usage=_object(prompt_tokens=number, completion_tokens=number,
                                             total_tokens=number),
                               choices=_array(_object(index=number, message=message, finish_reason=text))),
        '{request_id}': _object(request_id=text, phase=text, actual=optional_int, usage={'type': 'object'}),
        'usage': _object(data=_array(_object(user_id=text, alias=text, model_id=text, phase=text,
                                             requests=number, credits=optional_int, tokens=optional_int,
                                             videos=optional_int, images=optional_int))),
    }


def export():
    app = FastAPI(title='EverydayAi 小蓝', version='1.5')
    # Generate schemas without constructing a provider or a DB connection.
    stub = SimpleNamespace(permits=None, redis=None)
    mount_desktop(app, DesktopServices(**{field: stub for field in DesktopServices.__annotations__}))
    doc = app.openapi()
    doc['components']['securitySchemes'] = {
        name: dict(type='http', scheme='bearer') for name in ['DesktopSession', 'WebsiteAdmin']
    }
    schemas = _responses()
    for path, methods in doc['paths'].items():
        for method, operation in methods.items():
            responses = operation['responses']
            name = path.rsplit('/', 1)[1]
            if name == 'lookup':
                name = '{request_id}'
            if name in schemas and '/videos/' not in path and '/images/' not in path:
                responses['200']['content']['application/json']['schema'] = schemas[name]
            admin = path.startswith('/api/org/')
            if not admin:
                responses.pop('422', None)
            if '/auth/' not in path or path.endswith('/logout'):
                operation['security'] = [{'WebsiteAdmin' if admin else 'DesktopSession': []}]
                params = [p for p in operation.get('parameters', [])
                          if p['name'].lower() not in ('authorization', 'x-org-id')]
                operation['parameters'] = params + [_header('X-Org-Id')]
            if path == '/api/desktop/requests/lookup':
                operation['parameters'].extend([_header('Idempotency-Key'), _header('X-Original-Path')])
                operation['parameters'][-1]['schema']['enum'] = [
                    '/api/v1/images/edits', '/api/v1/images/generations',
                    '/api/v1/chat/completions', '/api/v1/videos/generations',
                ]
                operation['description'] = '按原 POST 的完整路径和幂等键找回本人原单，不发起推理。'
            if path == '/api/v1/images/{request_id}':
                operation['description'] = '限原员工已结算图片，重新取回临时结果，不提交任务或再次扣费。'
            if path.startswith('/api/v1/') and method == 'post':
                operation['parameters'].extend([_header('Idempotency-Key'), _header('X-Task-Id', False)])
                responses['202' if '202' in responses else '200']['headers'] = {'X-Request-Id': {'schema': {'type': 'string'}}}
                if path.endswith('completions'):
                    operation['description'] = (
                        'UTF-8 JSON 整包最多 4194304 字节，必须提供 Content-Length。保留字符串正文。'
                        '仅 user 可传 1–64 段内容数组。按目录 vision / video_input 分别授权。'
                        '全历史共至多 8 张 PNG/JPEG/WebP 和 1 个 MP4，使用标准 Base64 data URI。'
                        '只按聊天实际用量结算。新一轮工具结果使用新幂等键。'
                    )
                    responses['200']['content']['text/event-stream'] = {'schema': {'type': 'string'}}
            if not admin:
                responses['default'] = {
                    'description': '错误码与客户端处理参见接口契约',
                    'content': {'application/json': {'schema': {
                        'type': 'object', 'required': ['error', 'request_id'],
                        'properties': {'request_id': {'type': 'string'}, 'error': {
                            'type': 'object', 'required': ['code', 'message', 'type'],
                            'properties': {k: {'type': 'string'} for k in ('code', 'type', 'message')},
                        }},
                    }}},
                }
    return doc


if __name__ == '__main__':
    output = Path(__file__).resolve().parents[2] / 'docs/document/xiaolan-openapi.json'
    output.write_text(json.dumps(export(), ensure_ascii=False, indent=2, sort_keys=True) + '\n')
