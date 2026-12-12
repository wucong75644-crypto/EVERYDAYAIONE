"""Evidence-scoped output geometry. Named resolution tiers are never decoded facts."""
from copy import deepcopy
from fractions import Fraction

CHECKED_AT = '2026-12-11'
WAN_FLASH_DIMENSIONS = {
    '720p': {'16:9': [1280, 720], '9:16': [720, 1280], '1:1': [960, 960], '4:3': [1088, 832], '3:4': [832, 1088]},
    '1080p': {'16:9': [1920, 1080], '9:16': [1080, 1920], '1:1': [1440, 1440], '4:3': [1632, 1248], '3:4': [1248, 1632]},
}
KLING3_DIMENSIONS = {
    '720p': {'16:9': [1280, 720], '9:16': [720, 1280], '1:1': [720, 720]},
    '1080p': {'16:9': [1920, 1080], '9:16': [1080, 1920]},
    '4k': {'16:9': [3840, 2160], '9:16': [2160, 3840], '1:1': [2160, 2160]},
}


def output_spec(model):
    from services.kie_video_models import CATALOG
    c = CATALOG[model]
    family = c['family']
    result = {
        'checked_at': CHECKED_AT, 'supported_resolution_tiers': c['resolutions'],
        'mcp_default_resolution_tier': c.get('default_resolution'),
        'mcp_default_aspect_ratio': '16:9', 'upstream_default_aspect_ratio': None,
        'sources': [c['docs']], 'dimension_examples': {}, 'conflicts': [],
        'resolution_semantics': 'named_tier',
        'pixel_size_guaranteed': False,
        'explanation': 'resolution是该模型的档位/模式，不是跨模型通用的固定宽高；相同比例和档位在不同模型中可能对应不同尺寸。',
        'verification': '预测/文档示例不等于成片实测。成功后立即交付并结束等待；仅在用户要求验片时另行读取实际视频width、height、duration和音轨。没有实测就明确未知，不得用档位、文件名或播放器窗口尺寸冒充元数据。',
        'exact_size_guidance': '需要精确像素尺寸时先核对该接口是否支持；当前MCP不开放width/height或自动缩放、裁剪、补边。不要承诺仅靠720p或aspect_ratio即可得到720×720。',
    }
    if family == 'kling26':
        result.update(resolution_semantics='provider_default', resolution_parameter=None,
                      ratio_guidance=('文生接口发送aspect_ratio，支持1:1/16:9/9:16。' if c['image'] == 'none' else
                                      '图生接口只发送image_urls，不发送aspect_ratio；公开KIE schema未明确承诺精确输出尺寸及比例继承细则，需实测。'),
                      unknown_dimensions='当前MCP不开放resolution；不能把其他可灵模型的720p/1080p尺寸表套到2.6。')
    elif family == 'kling30':
        result.update(resolution_semantics='mode_tier', resolution_parameter='mode',
                      mode_mapping={'720p': 'std', '1080p': 'pro', '4k': '4K'},
                      dimension_examples=KLING3_DIMENSIONS,
                      ratio_guidance='文生时发送aspect_ratio；有首帧/尾帧时MCP不发送该字段，供应商按输入帧自适应比例。任意非标准比例不推算精确像素。',
                      unknown_dimensions='pro档1:1存在文档冲突；未列出的比例或尺寸需实测。')
        result['conflicts'] = [{'resolution_tier': '1080p', 'aspect_ratio': '1:1',
                                'document_body_dimensions': [1440, 1440], 'schema_description_dimensions': [1080, 1080],
                                'status': 'conflicting_documentation', 'expected_dimensions': None,
                                'explanation': '同页正文Pro表与mode参数说明不一致，不能据此承诺一个精确方形尺寸。'}]
    elif family == 'wanflash':
        result.update(resolution_semantics='approximate_pixel_budget', resolution_parameter='resolution',
                      ratio_guidance='图生视频近似跟随输入图片比例；MCP不向此接口发送aspect_ratio。800×800首帧选择720p档位可输出960×960，而非强制720×720。',
                      dimension_examples=WAN_FLASH_DIMENSIONS,
                      unknown_dimensions='表格是常见比例的文档示例；任意图片比例会缩放并按编码要求微调，不能自行插值或保证绝对精确尺寸。',
                      pixel_budget_examples={'720p': 921600, '1080p': 2073600},
                      alignment_note='阿里云图生说明按目标总像素缩放，长宽可微调为16的倍数；不将此规则套到其他模型。',
                      observed_examples=[{'resolution_tier': '720p', 'source_dimensions': [800, 800], 'actual_dimensions': [960, 960],
                                          'duration_seconds': 5, 'scope': '本账户一条成功任务实测，非所有任务保证'}])
        result['sources'] += ['https://help.aliyun.com/zh/model-studio/image-to-video-guide',
                              'https://runware.ai/docs/models/alibaba-wan2-6-flash']
    elif family in ('kling4ref', 'kling4key'):
        result['resolution_parameter'] = 'resolution'
        if c.get('hdr'):
            result['dimension_examples'] = {'720p': {'16:9': [1280, 720]}, '1080p': {'16:9': [1920, 1080]}, '4k': {'16:9': [3840, 2160]}}
        result['unknown_dimensions'] = '仅采用该接口文档明确给出的尺寸；其他比例和Flash的精确宽高未确认，不照搬Kling3或Wan的尺寸表。'
        if family == 'kling4ref':
            result.update(upstream_default_aspect_ratio='auto_with_references_else_16:9',
                          ratio_guidance='MCP显式发送aspect_ratio（默认16:9）；reference图片不等于首帧，不保证继承其中某一张图的比例。选auto才由参考素材自适应；上游省略参数的默认行为不等于本MCP默认。')
        else:
            result.update(upstream_default_aspect_ratio='16:9_for_text_only',
                          ratio_guidance='无帧时aspect_ratio控制文生比例；有输入帧时按帧比例生成，不能用aspect_ratio强改。' +
                          ('Flash首帧模式不发送aspect_ratio。' if not c.get('hdr') else
                           '标准版当前MCP仍发送aspect_ratio，但官方仅在无帧时使用该字段；有帧不能据此保证所填比例。'))
    else:
        result.update(resolution_parameter='resolution', upstream_default_aspect_ratio='adaptive',
                      ratio_guidance='MCP显式发送aspect_ratio，默认16:9；选择固定比例时按该比例请求，不能说上传图片就必然跟随原图。adaptive按输入素材和意图选择比例，不等于精确像素或逐像素保留。',
                      unknown_dimensions='已核对各分辨率档位与比例选项，官方未明确给出各组合的精确像素表；不套用Wan2.6的960×960等映射。')
        if family == 'happywan':
            result['ratio_guidance'] += '首尾帧推荐adaptive以跟随起始画面；edit/extend必须adaptive，跟随源视频构图/比例。仅尾帧时不臆测不存在的首帧尺寸。'
    return deepcopy(result)


def output_expectation(model, *, resolution=None, aspect_ratio='16:9', has_first_frame=False,
                       has_last_frame=False, keyframe_count=0, reference_task_type=None, source_dimensions=None):
    """Describes a planned request; never populates actual_dimensions before decoding."""
    from services.kie_video_models import CATALOG
    c = CATALOG[model]; family = c['family']; spec = output_spec(model)
    frames = has_first_frame or has_last_frame or keyframe_count > 0
    control = 'requested_ratio'
    effective_ratio = aspect_ratio if aspect_ratio not in ('auto', 'adaptive') else None
    sent = not (family == 'wanflash' or (family == 'kling26' and c['image'] == 'required') or
                (family == 'kling30' and frames) or (family == 'kling4key' and not c.get('hdr') and has_first_frame))
    if family == 'wanflash' or (frames and family in ('kling30', 'kling4key')):
        control = 'source_frame'
        effective_ratio = None
        if has_first_frame and source_dimensions:
            w, h = source_dimensions
            if type(w) is int and type(h) is int and w > 0 and h > 0:
                ratio = Fraction(w, h)
                effective_ratio = f'{ratio.numerator}:{ratio.denominator}'
    elif family == 'kling26' and c['image'] == 'required':
        control = 'provider_defined_image_ratio'
        effective_ratio = None
    elif aspect_ratio in ('auto', 'adaptive'):
        control = 'adaptive_media_and_intent'
    tier = resolution or c.get('default_resolution')
    dimensions = spec['dimension_examples'].get(tier, {}).get(effective_ratio)
    status = 'documented_example' if dimensions else 'unknown_until_measured'
    if any(x['resolution_tier'] == tier and x['aspect_ratio'] == effective_ratio for x in spec['conflicts']):
        status = 'conflicting_documentation'
    requested_effective = control == 'requested_ratio'
    conflict = control == 'source_frame' and effective_ratio is not None and aspect_ratio not in ('auto', 'adaptive') and effective_ratio != aspect_ratio
    notes = [spec['explanation'], spec['ratio_guidance'], spec['unknown_dimensions']]
    if conflict:
        notes.append('已知首帧比例与所填aspect_ratio不同，后者在此模式不控制输出；不能承诺该请求会强制改成所填比例。需核对素材构图或用户目标。')
    return {'resolution_tier': tier, 'resolution_semantics': spec['resolution_semantics'],
            'requested_aspect_ratio': aspect_ratio, 'aspect_ratio_sent_upstream': sent,
            'requested_aspect_ratio_controls_output': requested_effective, 'ratio_control': control,
            'expected_aspect_ratio': effective_ratio, 'ratio_conflict': conflict,
            'source_dimensions_reported': source_dimensions, 'source_dimensions_verified_by_server': False,
            'expected_dimensions': dimensions, 'dimension_status': status,
            'actual_dimensions': None, 'pixel_size_guaranteed': False, 'notes': notes,
            'checked_at': spec['checked_at'], 'sources': spec['sources'], 'verification': spec['verification']}
