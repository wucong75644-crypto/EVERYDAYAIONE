"""Human instructions and explicit data bindings for existing, validated MCP recipes."""
from copy import deepcopy

from services.kie_video_output_spec import output_expectation


def recovery_cases():
    return [
        {'id': 'completed', 'when': 'next_action=deliver_and_finish', 'action': 'deliver_and_finish',
         'instruction': '立即交付播放地址并结束等待。归档由后台和原播放器更新；不额外查询、另开播放器或执行未请求的验片。'},
        {'id': 'media-repair', 'when': 'failure.category=image_fetch_failure且state=retry_wait', 'action': 'wait_same_task',
         'instruction': '服务端确认全部前次费用为零且价格预算有效后，最多一次将本MCP自有OSS原图转存KIE，再核实费用并在同一任务重试。只改地址，不改图片字节或创作参数；修复失败停止。'},
        {'id': 'receipt-lost', 'when': '创建响应丢失或MCP断线，已知原request_key', 'action': 'recover_same_request',
         'tool': 'recover_video_task', 'arguments': {'request_key': '$ORIGINAL_REQUEST_KEY'},
         'instruction': '只读恢复原任务。未找到仍可能在途，禁止换键重建。连续三次连接/查询失败后停止前台等待，报告暂时无法确认并保留恢复标识。'},
        {'id': 'submission-unconfirmed', 'when': 'next_action=report_unknown_and_finish', 'action': 'report_unknown_and_finish',
         'instruction': '提交超过120秒仍未确认，结束前台等待，明确结果未知并保留resume_call；后台继续恢复，不标记生成失败，不重新提交。'},
        {'id': 'upload-failed', 'when': '本地文件不可读、图片校验失败或OSS上传失败',
         'action': 'stop_before_create', 'instruction': '停止生成，说明上传错误；修正文件或上传故障后重新上传，成功后才使用实际url。'},
        {'id': 'invalid-arguments', 'when': 'create_video返回参数校验错误',
         'action': 'fix_before_create', 'instruction': '根据模型指南修正不支持的参数；校验失败发生在付费提交之前，不猜测模型参数。'},
        {'id': 'submission-unknown', 'when': 'state=submission_unknown',
         'action': 'wait_same_task', 'instruction': '保留request_key和local_task_id，按返回的task_id等待；它可能是本地ID。禁止换键重建。'},
        {'id': 'wait-timeout', 'when': 'continue_waiting=true且wait_timed_out=true',
         'action': 'wait_same_task', 'instruction': '生成尚未结束，继续等待同一task_id；不当成失败，不重新创建。'},
        {'id': 'query-error', 'when': 'query_error=TASK_QUERY_UNAVAILABLE',
         'action': 'retry_query_only', 'instruction': '只重试同一任务的查询；持续查询故障时报告故障并保存任务ID，恢复后继续，不能声称成功。'},
        {'id': 'generation-failed', 'when': 'state=fail或failed=true',
         'action': 'stop', 'instruction': '报告failure.provider_code/provider_message/category、recovery.stop_reason及已知累计费用。state=fail为最终失败，停止；费用未知不自动重试，不换模型、重建或承诺退款。'},
        {'id': 'generation-retry-scheduled', 'when': 'state=retry_wait且continue_waiting=true',
         'action': 'wait_same_task', 'tool': 'wait_video_task',
         'instruction': '这是服务端管理的恢复，不是最终失败。展示failure及recovery.attempt_number/max_attempts/next_retry_at/total_credits；继续等待同一task_id或local_task_id，禁止客户端创建新任务。最多2次重试，只在全部前次扣费明确为0且价格有效时执行，模型和生成参数保持不变。',
         'response_example': {'state': 'retry_wait', 'continue_waiting': True,
                              'failure': {'provider_code': '500', 'provider_message': 'Internal Error',
                                          'category': 'transient_provider_failure', 'charge_status': 'zero_confirmed'},
                              'recovery': {'status': 'retry_scheduled', 'attempt_number': 1, 'max_attempts': 3,
                                           'next_retry_at': '$SERVER_RETRY_TIME', 'total_credits': 0,
                                           'automatic_model_switch': False}}},
        {'id': 'archive-pending', 'when': 'state=success且storage_state不为stored',
         'action': 'deliver_and_finish', 'instruction': '创建卡片已自动显示，不再另开show_video。支持MCP Apps的播放器通过只读get_video_task自动预览并更新永久地址；其他客户端由助手主动提供状态和链接。立即交付现有播放地址并结束等待，归档由后台继续；不额外查询或重新生成。'},
        {'id': 'estimate-incomplete', 'when': '估价status为partial/unavailable/invalid_input',
         'action': 'explain_uncertainty', 'instruction': '核对missing_inputs、reason、warnings；预算存在时不可绕过，修正参数/素材信息或更新价表。没有总价不代表免费。编辑实际时长、取整及供应商锁价不能猜。'},
        {'id': 'client-disconnected', 'when': '客户端重启或丢失当前任务ID',
         'action': 'list_and_resume', 'tool': 'list_video_tasks', 'arguments': {'limit': 20},
         'instruction': '按模型、prompt_preview、创建时间辨认原任务；不确定时先核对，使用列表返回的task_id继续等待。'},
        {'id': 'no-inline-player', 'when': '客户端不支持MCP Apps或未显示播放器',
         'action': 'show_link', 'instruction': '展示show_video返回的fallback_urls普通链接；不把MP4写成Markdown图片，不声称已验证内嵌播放。'},
    ]


def detailed_example(example, capabilities):
    e = deepcopy(example)
    args = e['create_video']['arguments']
    images = e['prepare_local_images']
    public = e['prepare_public_media']
    native_audio = capabilities['audio'] == 'native_requires_opt_in'
    audio_text = '需要声音，并接受该模型的原生音频' if args['sound'] else '不要声音'
    duration = '按模型实际输出时长计费' if args['duration_seconds'] == -1 else f"{args['duration_seconds']}秒"
    e['user_request_example'] = (
        f"使用{args['model']}，{e['scenario']}，{duration}，{audio_text}。"
        f"画面要求：{args['prompt']}"
    )
    roles = {'image_url': '首帧：确定起始画面', 'end_image_url': '尾帧：约束结束画面',
             'keyframe_urls': '中间关键帧：按数组顺序约束动作节点',
             'reference_image_urls': '参考图片：按数组顺序对应提示词中的素材编号'}
    e['input_checklist'] = {
        'local_images': [{'target': s['replace_create_argument'],
                          'role': roles[s['replace_create_argument'].split('[')[0]],
                          'path': s['arguments']['local_path']} for s in images],
        'public_video_audio': public,
        'image_rules': '使用真实附件路径；JPEG/PNG/GIF/WebP，单张不超过10MB。图片尺寸、比例及供应商素材限制还需按模型核对。已有公网HTTPS图片可以直接填入对应字段。',
        'text_only': not images and not public,
        'audio_consent_required': bool(args['sound']),
        'native_audio_cannot_mute': native_audio,
    }
    reasons = {
        'model': capabilities['use_for'],
        'request_key': '本次新创作使用新的8–80位字母、数字、下划线或连字符键；提交结果不确定时保留原键和参数。',
        'prompt': '说明主体、动作、镜头及保留细节；素材编号只能引用实际传入的素材。',
        'duration_seconds': '编辑模式用-1按实际输出时长计费，不能据此猜测固定长度或完整价格。' if args['duration_seconds'] == -1 else '本例使用明确的生成时长；调整时必须在该模型允许范围内。',
        'sound': capabilities['audio_guidance'],
    }
    for field in args:
        if field in roles:
            reasons[field] = roles[field] + '；不得与该模型禁止混用的其他素材模式同时传入。'
    if 'dynamic_range' in args:
        reasons['dynamic_range'] = 'HDR只用于标准版Kling 4.0的1080p/4K；额外费用及HEVC/HLG播放兼容性需确认。'
    if 'reference_task_type' in args:
        reasons['reference_task_type'] = 'edit修改源视频，extend在源视频后续写；都必须提供参考视频并使用adaptive。'
    for field in ('reference_video_urls', 'reference_audio_urls'):
        if field in args:
            reasons[field] = '使用真实公网HTTPS素材并保持数组编号；视频输入时长也计费，音频参考不等于自动开启输出声音。'
    geometry = output_expectation(args['model'], resolution=args.get('resolution'), aspect_ratio=args['aspect_ratio'],
        has_first_frame=bool(args.get('image_url')), has_last_frame=bool(args.get('end_image_url')),
        keyframe_count=len(args.get('keyframe_urls') or []), reference_task_type=args.get('reference_task_type'))
    reasons['aspect_ratio'] = '本例所填值：' + args['aspect_ratio'] + '。' + capabilities['output_spec']['ratio_guidance']
    if 'resolution' in args:
        reasons['resolution'] = '本例选择' + args['resolution'] + '档位；' + capabilities['output_spec']['explanation']
    e['output_expectation'] = geometry
    e['documented_dimension_examples'] = capabilities['output_spec']['dimension_examples']
    e['dimension_example_notice'] = '尺寸表仅适用于当前模型和所标比例；示例图片未解码，不假定它为16:9或方形。明确档位、实际比例、文档预测及成片实测的区别。'
    e['parameter_reasons'] = reasons
    bindings = []
    steps = []
    for index, upload in enumerate(images, 1):
        step_id = f'upload-{index}'
        sample = {'url': upload['sample_url_to_replace'], 'content_type': 'image/jpeg', 'size': 12345}
        steps.append({'id': step_id, 'title': f'上传第{index}张图片', 'call': {
            'tool': upload['tool'], 'arguments': upload['arguments']},
            'response_example': sample,
            'next': f"读取实际返回的url，填入create_video.arguments.{upload['replace_create_argument']}；示例URL不能使用。"})
        bindings.append({'from_step': step_id, 'response_field': 'url',
                         'to_step': 'create', 'argument_path': upload['replace_create_argument']})
    estimate_input = {k: v for k, v in args.items() if k != 'request_key'}
    e['estimate_video_cost'] = {'tool': 'estimate_video_cost', 'arguments': {'input': estimate_input}}
    for binding in list(bindings):
        bindings.append({**binding, 'to_step': 'estimate', 'argument_path': 'input.' + binding['argument_path']})
    steps += [
        {'id': 'estimate', 'title': '用最终真实参数估算，不把未知当零费用', 'call': e['estimate_video_cost'],
         'response_example': {'status': '$EXAMPLE_ESTIMATE_STATUS', 'estimated_credits': None, 'estimated_usd': None},
         'next': '完整估算才有条件总价；partial/unavailable时说明缺失视频时长、编辑自动时长、价表冲突或过期。不得猜价、忽略预算或自动执行案例。生成仍需用户真实授权。'},
        {'id': 'create', 'title': '检查实际素材、声音及费用后只提交一次', 'call': e['create_video'],
         'response_example': {'task_id': '$EXAMPLE_PROVIDER_TASK_ID', 'local_task_id': '$EXAMPLE_LOCAL_TASK_ID',
                              'state': 'submitted', 'continue_waiting': True},
         'next': 'create_video在支持MCP Apps的客户端立即打开占位卡片，收到任务ID后自动查询并原位播放或显示简洁失败图标；具体原因保留在任务返回值中；不需要用户要求展示。保存实际task_id/local_task_id和请求键；submission_unknown时仍只查原任务。'},
        {'id': 'wait', 'title': '等待同一个任务', 'call': {'tool': 'wait_video_task',
         'arguments': {'task_id': '$CREATE_RESULT_TASK_ID', 'wait_seconds': 40}},
         'response_example': {'task_id': '$EXAMPLE_PROVIDER_TASK_ID', 'state': 'success', 'failed': False,
                              'continue_waiting': False, 'wait_timed_out': False,
                              'storage_state': 'stored', 'video_urls': ['$EXAMPLE_RESULT_VIDEO_HTTPS_URL']},
         'next': '成功且有播放地址时立即交付并结束等待，不另开播放器。仅continue_waiting=true时继续等待原任务；连接故障按恢复分支处理。'},
        {'id': 'show', 'title': '按需重新查看或兼容旧客户端', 'optional': True,
         'when': '用户主动重新查看、恢复已有任务，或客户端需要单独展示工具；创建卡片正常显示时跳过', 'call': {'tool': 'show_video',
         'arguments': {'task_id': '$CREATE_RESULT_TASK_ID'}},
         'response_example': {'task_id': '$EXAMPLE_PROVIDER_TASK_ID', 'state': 'success', 'storage_state': 'stored',
                              'video_urls': ['$EXAMPLE_RESULT_VIDEO_HTTPS_URL'],
                              'fallback_urls': ['$EXAMPLE_RESULT_VIDEO_HTTPS_URL']},
         'next': '正常创建流程已自动预览并更新地址，此步骤可跳过。需兼容时由助手主动展示实际fallback_urls，不等用户再说展示。临时预览不等于永久保存；不重新创建。'},
    ]
    bindings += [{'from_step': 'create', 'response_field': 'task_id', 'to_step': target,
                  'argument_path': 'task_id'} for target in ('wait', 'show')]
    operation = {'edit': 'video-edit', 'extend': 'video-extend'}.get(args.get('reference_task_type'))
    if operation is None:
        operation = 'reference-to-video' if any(args.get(k) for k in ('reference_image_urls', 'reference_video_urls', 'reference_audio_urls')) else 'image-to-video' if images else 'text-to-video'
    sources = []
    for field, media_type, role in [('image_url', 'image', 'first_frame'), ('end_image_url', 'image', 'last_frame'),
                                   ('keyframe_urls', 'image', 'keyframe'), ('reference_image_urls', 'image', 'reference'),
                                   ('reference_video_urls', 'video', 'reference'), ('reference_audio_urls', 'audio', 'reference')]:
        values = args.get(field)
        if values:
            values = values if isinstance(values, list) else [values]
            sources.append({'type': media_type, 'role': role, 'count': len(values), 'urls': values})
    e['recommend_video_model'] = {'tool': 'recommend_video_model', 'arguments': {
        'task': e['user_request_example'], 'prompt': args['prompt'], 'operation': operation,
        'sources': sources, 'duration_seconds': args['duration_seconds'], 'aspect_ratio': args['aspect_ratio'],
        'audio_mode': 'native' if args['sound'] else 'none', 'requested_model': args['model'],
        **{k: args[k] for k in ('resolution', 'dynamic_range') if k in args}}}
    e.update({
        'steps': steps, 'response_bindings': bindings,
        'response_examples_are_synthetic': True,
        'response_example_notice': '仅演示返回结构，非真实上传/生成结果；实际可能包含更多字段。所有$EXAMPLE_*、$CREATE_*和占位URL必须用真实返回值替换。',
        'recovery': recovery_cases(),
        'completion_contract': '成功且有播放地址时立即交付并结束等待，不额外查询或另开播放器。以下是用户要求验片时的可选检查，不阻塞正常交付。',
        'result_checklist': ['核对商品轮廓、颜色、数量及原有文字。', '核对镜头运动、动作连续性、首尾帧与参考素材对应关系。',
                             '读取成片width/height、duration、音轨，与output_expectation核对；档位不是固定像素，文档预测不是成片实测。比例由素材控制时不要声称aspect_ratio强制生效。',
                             '需要修改成片时先说明问题；新的付费创作应对应用户的新需求，不自动重做。'],
    })
    return e


def tutorial(guide):
    return {
        'title': f"{guide['model']} 使用教程",
        'quick_start': ['上传图片或用文字说明想生成什么，指定时长、比例与是否需要声音。',
                        '先读模型目录和当前指南，选择与素材、时长、声音要求匹配的案例。',
                        '按案例准备素材，替换全部占位参数，确认每张图的作用及声音要求。',
                        '未指定模型可调用recommend_video_model；上传后以最终参数调用estimate_video_cost。未知价格明确说明，不能猜。',
                        '确认实际素材、声音、估算及已有授权后只创建一次，保存返回的任务ID。',
                        '等待同一个任务；成功即交付播放地址并结束等待，不另开播放器、不额外验片。未读取成片元数据时只报告请求档位，不把720p写为720×720；用户要求验片时另行读取实际宽高。'],
        'output_geometry': guide['output_spec'],
        'how_to_ask': [e['user_request_example'] for e in guide['examples'][:2]],
        'reading_paths': {'beginner': '先看quick_start，再选example_index中的案例，阅读input_checklist和steps。',
                          'developer': '查看parameter_usage、parameter_reasons及response_bindings；步骤中的call使用实际MCP工具参数。'},
        'display_guidance': '用户问怎么用时展示快速上手和自然语言示例；问某模型特点时展示场景及限制；准备生成时读取匹配案例并用真实素材执行，只展示必要说明及结果。不得把示例返回值当成实际执行结果。',
        'recovery': recovery_cases(),
    }
