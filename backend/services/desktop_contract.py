"""Offline export of the opt-in desktop routes, excluding all unrelated website APIs."""
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from api.routes.desktop import DesktopServices, mount_desktop
from services.desktop_chat_limits import CHAT_BYTES, INLINE_BYTES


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
        'realtime_notification': flag, 'batch_status': flag,
        'max_concurrent_tasks': number, 'image_claim_per_minute': number,
        'image_claim_concurrency': number,
        'async_queue': dict(type='boolean', description='图片模型支持 Prefer: respond-async，缺失按关闭处理'),
        **{f'max_{mode}_{kind}': dict(type='integer', minimum=0, maximum=2**53-1,
              description='单次全历史按出现次数计数，0 禁用。缺失或非法回退图片 8、视频 1。')
           for mode in ('workspace', 'inline') for kind in ('images', 'videos')},
        'max_chat_request_bytes': dict(type='integer', minimum=1, example=CHAT_BYTES,
            description='聊天完整 UTF-8 JSON 字节上限，含工具和历史。旧目录缺失时按 4194304。'),
        'max_inline_media_request_bytes': dict(type='integer', minimum=1, example=INLINE_BYTES,
            description='含任意内联媒体时的整包上限，与聊天总上限取较小值。缺失时按 4194304。'),
        'vision': dict(type='boolean', description='当前员工可输入图片，缺失按关闭处理'),
        'video_input': dict(type='boolean', description='当前员工可输入 MP4，独立于图片理解及视频生成'),
        'thinking': dict(type='boolean', description='当前是否启用深度思考，按模型选择，不在请求体中设置'),
    }
    message = _object(role=text, content=optional_text)
    message['properties']['tool_calls'] = _array(
        _object(id=text, type=text, function=_object(name=text, arguments=text)))
    caps = _object(chat=flag, image_generation=flag, image_edit=flag, embeddings=flag)
    caps['properties'].update(video_generation=flag, workspace=flag, workspace_edit=flag,
                              workspace_chat=flag, workspace_outputs=flag)
    usage = _object(prompt_tokens=number, completion_tokens=number, total_tokens=number)
    count = dict(type='integer', minimum=0)
    usage['properties'].update(
        prompt_tokens_details=dict(
            type='object', description='缓存读取和写入均已计入输入，缺报字段省略，0 表示确认未命中或未写入。',
            properties=dict(cached_tokens=count, cache_creation_input_tokens=count)),
        completion_tokens_details=dict(
            type='object', description='思考 Token 为输出明细，不重复加总。缺报字段省略。',
            properties=dict(reasoning_tokens=count)),
    )
    receipt_usage = {
        'type': 'object',
        'properties': {
            **usage['properties'],
            'bailian_cost_nano_cny': dict(type='integer', minimum=0, description='按回执及配置费率计算，十亿分之一元。读取缺报时省略。'),
            'bailian_cost_micros': dict(type='integer', minimum=0, description='本单折算的百万分之一积分，未含历史余数。'),
            'bailian_carry_micros': dict(type='integer', minimum=0, maximum=999999, description='本单结算后同企业同员工聊天共享余数，百万分之一积分。'),
            'kie_cost_micros': dict(type='integer', minimum=0,
                                    description='该笔 KIE 聊天的实际费用，1,000,000 单位为 1 积分。'),
            'kie_carry_micros': dict(type='integer', minimum=0, maximum=999999,
                                     description='该笔结算后同企业同员工百炼和 KIE 聊天共享的余数快照，1,000,000 单位为 1 积分。'),
        },
    }
    employee = _object(user_id=text, alias=text, model_id=text, phase=text,
                       requests=number, credits=optional_int, tokens=optional_int,
                       videos=optional_int, images=optional_int)
    ratio = dict(type=['number', 'null'], minimum=0, maximum=1)
    employee['properties'].update(
        prompt_tokens=optional_int, completion_tokens=optional_int,
        cached_tokens=optional_int, cache_creation_input_tokens=optional_int,
        reasoning_tokens=optional_int, cache_reported_requests=optional_int,
        cache_eligible_prompt_tokens=optional_int,
        cache_coverage=dict(ratio, description='可比较读取量的订单数除以本组订单数。'),
        cache_hit_rate=dict(ratio, description='已知读取量合计除以对应可比输入量，分母为零时为 null。'),
        bailian_cost_nano_cny=dict(optional_int, description='仅汇总有完整计价依据的百炼成本，十亿分之一元。'),
        kie_priced_requests=dict(type='integer', minimum=0, description='有实耗的 KIE 订单数。'),
        kie_baseline_micros=dict(optional_int, description='当前价无缓存估算，百万分之一 KIE credit，覆盖不全省略数值。'),
        bailian_baseline_nano_cny=dict(optional_int, description='当前价无缓存估算，十亿分之一元，覆盖不全省略数值。'),
        bailian_priced_requests=dict(type='integer', minimum=0, description='已计入人民币成本的百炼订单数。'),
        bailian_cost_micros=dict(optional_int, description='百炼订单结转前费用合计，百万分之一积分。'),
        kie_cost_micros=dict(optional_int, description='供应商实耗的百万分之一单位，不含员工历史余数。'),
        kie_credits=dict(type=['string', 'null'], pattern=r'^[0-9]+[.][0-9]{6}$',
                         description='KIE 实耗，十进制六位小数字符串。credits 仍为员工实扣整数积分。'),
    )
    return {
        'start': attempt, 'result': {'oneOf': [grant, status]}, 'cancel': _object(status={'const': 'cancelled'}),
        'phone': grant, 'password': grant, 'send-code': _object(message=text),
        'exchange': session, 'refresh': session, 'logout': _object(message=text),
        'bootstrap': _object(user=_object(id=text, display_name=text), org=_object(id=text, name=text),
                             credits=_object(balance=number, unit=text), model_base_url=text,
                             default_model=optional_text, capabilities=caps),
        'models': _object(object=text, data=_array(model)),
        'completions': _object(id=text, created=number, model=text, object=text,
                               usage=usage,
                               choices=_array(_object(index=number, message=message, finish_reason=text))),
        '{request_id}': _object(request_id=text, phase=text, actual=optional_int, usage=receipt_usage),
        'usage': _object(data=_array(employee)),
    }


def _queue_contract(operation, responses, path):
    receipt = _object(
        request_id={'type': 'string', 'format': 'uuid'},
        phase={'enum': ['queued', 'running']},
        actual={'type': 'null'},
    )
    terminal = _object(
        request_id={'type': 'string', 'format': 'uuid'},
        phase={'enum': ['confirmed', 'released', 'refunded']},
        actual={'type': 'integer', 'minimum': 0},
    )
    if path == '/api/desktop/requests/{request_id}/cancel':
        operation['description'] = '仅本人取消尚未开工的图片订单。无请求体。已结束时返回原终态，不重复退款。'
        responses['200']['content']['application/json']['schema'] = terminal
        responses['409'] = dict(responses['default'], description='task_already_running，继续查询原订单')
    elif path in ('/api/v1/images/generations', '/api/v1/images/edits'):
        header = _header('Prefer', False)
        header['schema']['enum'] = ['respond-async']
        operation['parameters'].append(header)
        operation['description'] = (
            '仅 async_queue=true 时使用 Prefer: respond-async。每张 n=1 并独立使用一个幂等键。'
            '202 表示订单已持久化。轮询原单，confirmed 后按 request_id 免费领取。'
            '不传 Prefer 沿用同步回包。'
        )
        if path.endswith('/edits'):
            operation['description'] += (
                'workspace_edit=true 时也可用 JSON image_asset_ids 按顺序引用 1–16 张本人 JPEG/PNG，'
                '不可与 multipart 混传。开工前验证员工权限与素材，成功后按原单独立归档。'
            )
        ok = responses['200']['content']['application/json']
        ok['schema'] = {'oneOf': [ok['schema'], terminal]}
        responses['202'] = {
            'description': '已排队或已开工，actual 为 null',
            'headers': dict(responses['200']['headers'], **{
                'Preference-Applied': {'schema': {'const': 'respond-async'}},
            }),
            'content': {'application/json': {
                'schema': receipt,
                'example': dict(request_id='3e9546bb-75b5-4729-86d5-7ccbc667cab0',
                                phase='queued', actual=None),
            }},
        }
    elif path in ('/api/desktop/requests/{request_id}', '/api/desktop/requests/lookup'):
        operation['description'] = operation.get('description', '') + (
            'actual 是本次从余额扣除的整数积分，未结算为 null。KIE 聊天按供应商实耗 1:1 累计，满 1 分才扣整分。'
            'confirmed 且 actual=0 也可能产生费用，百炼按缓存拆分计价，1 积分折合 0.035 元。两家共享同员工同企业的聊天余数。'
            '聊天订单可返回与聊天 usage 同结构的缓存与思考计数，缺报及旧记录不补零。'
            '图片队列订单返回 queued / running 和 actual=null，或 confirmed / released / refunded 和实际积分。'
        )
        schema = responses['200']['content']['application/json']['schema']
        schema['required'] = ['request_id', 'phase', 'actual']


def _chat_compatibility(schemas):
    """Describe tolerated input before ChatRequest removes provider cache hints."""
    hint = dict(description='兼容旧客户端，服务端忽略该提示，不向供应商透传。')
    for name in ('ChatRequest', 'Tool', 'Message', 'TextPart', 'ImagePart', 'VideoPart'):
        schemas[name]['properties']['cache_control'] = hint
    schemas['ChatRequest']['properties'].update(
        prompt_cache_key=hint, prompt_cache_retention=hint,
        store=dict(type='boolean', const=False, description='仅接受 false，忽略该值。不支持 previous_response_id。'),
    )
    tools = schemas['ChatRequest']['properties']['tools']
    tools['description'] = '空数组与未传工具等价，未定义工具时不能指定 tool_choice。'
    for option in tools.get('anyOf', ()):
        if option.get('type') == 'array':
            option.pop('minItems', None)
    schemas['Message']['allOf'] = [
        {'if': {'properties': {'role': {'const': 'system'}}},
         'then': {'properties': {'content': {'items': {'$ref': '#/components/schemas/TextPart'}}}}},
        {'if': {'properties': {'role': {'enum': ['assistant', 'tool']}}},
         'then': {'properties': {'content': {'type': ['string', 'null']}}}},
    ]
    schemas['Message']['properties']['content']['description'] = (
        'system 可用字符串或 1–64 个纯 text 段，依次无分隔拼接。'
        '仅 user 可传图片与视频。assistant 和 tool 不接受数组。'
    )


def export():
    app = FastAPI(title='EverydayAi 小蓝', version='1.10.0-rc.1')
    # Generate schemas without constructing a provider or a DB connection.
    stub = SimpleNamespace(permits=None, redis=None, archive_outputs=False)
    mount_desktop(app, DesktopServices(**{field: stub for field in DesktopServices.__annotations__}))
    doc = app.openapi()
    doc['components']['securitySchemes'] = {
        name: dict(type='http', scheme='bearer') for name in ['DesktopSession', 'WebsiteAdmin']
    }
    doc['x-desktop-websocket'] = {
        'path': '/api/ws?ticket={ticket}', 'ticket': 'POST /api/desktop/ws-ticket',
        'subscription': {'type': 'desktop.image.subscribe', 'request_ids': ['<UUID>']},
        'ack': 'desktop.image.subscribed', 'event': 'desktop.image.updated',
        'payload': {'$ref': '#/components/schemas/DesktopImageSnapshot'},
        'description': '每次重连需要新票据。1–50 个不同 UUID，替换订阅。按订单只应用更大的 sequence。',
    }
    _chat_compatibility(doc['components']['schemas'])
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
            if path == '/api/org/desktop/usage':
                operation['description'] = (
                    '只允许网站当前企业 owner 或 admin。按创建时间筛选，since 包含、until 不含，'
                    '均带时区，区间大于零且不超过 31 天。按 user_id、alias、model_id、phase 分组。'
                    '缓存、思考和百炼、KIE 费用汇总仅适用于已确认聊天。可比订单需输入为正且明确上报读取量，含实报零。'
                    '缺少可比样本时命中率为 null。不要将 KIE 实耗与员工积分相加。'
                )
            if path == '/api/v1/models':
                operation['description'] = (
                    '按当前企业、员工和后端配置返回可选模型。蓝创可选 KIE 聊天 ID 包括 claude-haiku-5-5、'
                    'claude-sonnet-5-6、gpt-6-1-terra、gemini-4-hydrogen。以实时目录和 capabilities 为准。'
                )
            if path == '/api/desktop/requests/lookup':
                operation['parameters'].extend([_header('Idempotency-Key'), _header('X-Original-Path')])
                operation['parameters'][-1]['schema']['enum'] = [
                    '/api/v1/images/edits', '/api/v1/images/generations',
                    '/api/v1/chat/completions', '/api/v1/videos/generations',
                ]
                operation['description'] = '按原 POST 的完整路径和幂等键找回本人原单，不发起推理。'
            if path == '/api/v1/images/{request_id}':
                operation['description'] = '限原员工已结算图片，重新取回临时结果，不提交任务或再次扣费。'
            if path == '/api/desktop/workspace/assets/{asset_id}/content':
                operation['parameters'].append(_header('Range', False))
                for status in ('200', '206'):
                    responses[status]['content'] = {
                        mime: {'schema': {'type': 'string', 'format': 'binary'}}
                        for mime in ('image/png', 'image/jpeg', 'image/webp', 'video/mp4')
                    }
                for status in ('206', '416'):
                    responses[status]['headers'] = {'Content-Range': {'schema': {'type': 'string'}}}
                from api.routes.desktop_workspace import Chunk
                responses['200']['content']['application/json'] = {'schema': Chunk.model_json_schema()}
                operation['description'] = 'offset 或 limit 使用原始字节偏移、裸 Base64 JSON，单块最大 524288 字节。无参数时保留原二进制及 Range。'
            if path == '/api/desktop/workspace/upload':
                operation['parameters'].append(_header('Idempotency-Key', False))
                operation['description'] = '单文件最多 32000000 字节。新版 file + sha256，可加 target_dir，返回 asset。旧版仅 file 需幂等键，返回原对象。'
            if path.startswith('/api/v1/') and method == 'post':
                operation['parameters'].extend([_header('Idempotency-Key'), _header('X-Task-Id', False)])
                responses['202' if '202' in responses else '200']['headers'] = {'X-Request-Id': {'schema': {'type': 'string'}}}
                if path.endswith('completions'):
                    branch = _header('X-Cache-Branch', False)
                    branch['schema'].update(pattern=r'^[A-Za-z0-9_-]{16,128}$')
                    branch['description'] = (
                        'Haiku 5.5、Sonnet 5.6 可选缓存观察。同一会话分支使用同一随机标识。切换账号、组织、模型、权限、分支或重置对话后更换。同一分支原生压缩后保留原值，由服务端重新评估。'
                        '缺失时仅允许经服务端审核的企业公共前缀参与显式写入。'
                        '重复或非法时禁止显式写入。有效值还可参与个人分支观察，不替代认证或幂等键，不保证命中。'
                    )
                    operation['parameters'].append(branch)
                    operation['description'] = (
                        f'UTF-8 JSON 整包最多 {CHAT_BYTES} 字节，必须提供 Content-Length。保留字符串正文。'
                        f'历史或当前消息含内联媒体时整包最多 {INLINE_BYTES} 字节。工作区 asset_id 不算内联媒体。'
                        '按模型目录 max_chat_request_bytes 和 max_inline_media_request_bytes 预检。'
                        'system 可传 1–64 个纯 text 段，按顺序无分隔拼接。user 可传 1–64 段多模态内容，按目录 vision / video_input 分别授权。'
                        '忽略顶层 cache_control、prompt_cache_key、prompt_cache_retention 和 store=false。拒绝 store=true 与 previous_response_id。'
                        '忽略工具、消息、内容段外层 cache_control，工具参数 schema 内的同名属性保持原样。'
                        '全历史按模型 max_workspace_images/videos 与 max_inline_images/videos 分项计数，混合时同类总数不超过两上限较大值。每段仅允许标准 Base64 data URI 或本人当前企业工作区的 asset_id，二者互斥。'
                        '仅 tools=true 时提交工具定义、调用和续传结果。新一轮工具结果使用新幂等键。'
                        '流式请求设置 stream_options.include_usage=true 后，成功的用量帧与普通 JSON 的 usage 结构一致，只统计一次。'
                        '只按聊天实际用量结算。百炼及 KIE 聊天的费用和余数见原订单查询，不从聊天 Token 数推算实扣。'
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
                _queue_contract(operation, responses, path)
                if path == '/api/v1/chat/completions':
                    responses['400'] = dict(responses['default'], description='请求校验失败。整包超限返回 invalid_request。')
                    responses['503'] = dict(responses['default'],
                        description='资源繁忙 media_capacity 时返回 Retry-After，其他服务故障可能不含该头。',
                        headers={'Retry-After': {'schema': {'type': 'integer', 'const': 3},
                                                 'description': 'media_capacity 时至少等待 3 秒。'}})
                if path == '/api/desktop/ws-ticket':
                    operation['description'] = '空 POST，沿用小蓝登录和组织头，申请一次性 60 秒图片通知票据。'
                if path == '/api/desktop/images/status':
                    operation['description'] = '只读批量补查本人图片。request_ids 最多 50 项，或传 recover=true 恢复最近 50 张未终结或未交付的成功订单。'
                if path == '/api/v1/images/{request_id}':
                    responses['429'] = dict(responses['default'], description='领取限频或并发繁忙',
                                            headers={'Retry-After': {'schema': {'type': 'integer', 'minimum': 1}}})
    return doc


if __name__ == '__main__':
    output = Path(__file__).resolve().parents[2] / 'docs/document/xiaolan-openapi.json'
    output.write_text(json.dumps(export(), ensure_ascii=False, indent=2, sort_keys=True) + '\n')
