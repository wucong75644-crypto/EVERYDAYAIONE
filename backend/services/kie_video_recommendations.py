"""Explainable routing over the MCP allowlist; never invents media or submits jobs."""
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from services.kie_video_models import CATALOG, validate_video_capabilities, validate_url
from services.kie_video_output_spec import output_expectation
from services.kie_video_pricing import estimate_dimensions, estimate_request, validate_video_durations
from services.kie_video_requests import VideoRequest, input_contract


class VideoSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    type: Literal['image', 'video', 'audio']
    role: Literal['input', 'first_frame', 'last_frame', 'keyframe', 'reference'] = 'input'
    count: StrictInt = Field(default=1, ge=1, le=50)
    urls: list[str] | None = Field(default=None, max_length=50)
    duration_seconds: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False,
                                          description='One measured/declared clip only, with count=1; never a batch total.')
    duration_source: Literal['client_measured', 'user_declared'] | None = None
    width: StrictInt | None = Field(default=None, gt=0)
    height: StrictInt | None = Field(default=None, gt=0)

    @model_validator(mode='after')
    def check(self):
        if self.urls is not None:
            if len(self.urls) != self.count:
                raise ValueError('Source URLs must match source count')
            for url in self.urls:
                validate_url(url)
        if self.type != 'image' and self.role not in ('input', 'reference'):
            raise ValueError('Frame roles require image sources')
        if self.role in ('first_frame', 'last_frame') and self.count != 1:
            raise ValueError('Exactly one image per first/last frame')
        if self.duration_seconds is not None and (self.type != 'video' or self.count != 1 or self.duration_source is None):
            raise ValueError('A duration needs one video and duration_source; do not guess per-file durations')
        return self


def recommend(task, operation=None, sources=None, duration_seconds=None, aspect_ratio='16:9',
              resolution=None, audio_mode='none', requested_model=None, priority='balanced',
              dynamic_range=None, prompt=None, max_estimated_credits=None):
    sources = [VideoSource.model_validate(s) for s in sources or []]
    result = {'decision_status': 'needs_info', 'model': None, 'candidates': [], 'excluded': [],
              'missing_inputs': [], 'unverified_requirements': [], 'next_call': None,
              'warnings': ['推荐基于当前MCP能力及公开价表，不是质量、成功率或实际耗时排名；不触发生成。']}
    if not task.strip():
        result['missing_inputs'] = ['task']
        return result
    if operation is None:
        result['missing_inputs'] = ['operation: 请将需求明确为文生、首帧、参考、编辑或续写，服务端不猜自然语言意图']
        return result
    if requested_model and requested_model not in CATALOG:
        result.update(decision_status='incompatible_requested_model', excluded=[{'model': requested_model, 'reason': '不在当前MCP模型目录中，不自动替换。'}])
        return result
    frame = {'image_url': [], 'end_image_url': [], 'keyframe_urls': [],
             'reference_image_urls': [], 'reference_video_urls': [], 'reference_audio_urls': []}
    counts = {key: 0 for key in frame}
    video_metadata = []
    all_ready = True
    video_sources = []
    for source in sources:
        if source.type == 'image':
            if source.role == 'input' and operation != 'image-to-video' and operation != 'reference-to-video':
                result['missing_inputs'] = ['图片作用：请指定first_frame、last_frame、keyframe或reference']
                return result
            field = {'first_frame': 'image_url', 'last_frame': 'end_image_url', 'keyframe': 'keyframe_urls',
                     'reference': 'reference_image_urls'}.get(source.role, 'image_url' if operation == 'image-to-video' else 'reference_image_urls')
        else:
            field = 'reference_video_urls' if source.type == 'video' else 'reference_audio_urls'
        if field in ('image_url', 'end_image_url') and counts[field] + source.count > 1:
            result['missing_inputs'] = ['首/尾帧各限一张；多图请明确用途，不能自动丢弃图片']
            return result
        offset = counts[field]
        counts[field] += source.count
        frame[field].extend(source.urls or [])
        all_ready &= source.urls is not None
        if source.type == 'video':
            video_sources.append(source)
            if source.urls and source.duration_seconds is not None:
                video_metadata.append({'index': offset, 'url': source.urls[0],
                                       'duration_seconds': str(source.duration_seconds), 'source': source.duration_source})
    if operation == 'text-to-video' and sources:
        result['missing_inputs'] = ['text-to-video不能忽略已提供的素材；请明确素材用途或更正operation']
        return result
    if operation == 'image-to-video' and not (counts['image_url'] or counts['end_image_url']):
        result['missing_inputs'] = ['首帧或尾帧图片素材']
        return result
    if operation == 'reference-to-video' and not any(counts[k] for k in ('reference_image_urls', 'reference_video_urls', 'reference_audio_urls')):
        result['missing_inputs'] = ['参考图片、视频或音频素材']
        return result
    if operation in ('video-edit', 'video-extend') and not counts['reference_video_urls']:
        result['missing_inputs'] = ['参考视频']
        return result
    if operation == 'video-edit' and duration_seconds is None:
        result['missing_inputs'] = ['duration_seconds=-1（编辑实际时长计费）']
        return result
    duration = duration_seconds if duration_seconds is not None else 5
    mode = {'video-edit': 'edit', 'video-extend': 'extend'}.get(operation)
    sound = audio_mode == 'native'
    all_durations = all(s.duration_seconds is not None and s.count == 1 for s in video_sources)
    total_input = sum((s.duration_seconds for s in video_sources), Decimal(0)) if all_durations else None
    declared = any(s.duration_source == 'user_declared' for s in video_sources)
    fractional = any(s.duration_seconds is not None and s.duration_seconds != s.duration_seconds.to_integral_value() for s in video_sources)
    first_source = next((s for s in sources if s.type == 'image' and (s.role == 'first_frame' or
                         (s.role == 'input' and operation == 'image-to-video'))), None)
    source_dimensions = [first_source.width, first_source.height] if first_source and first_source.width and first_source.height else None
    ready_arguments = {}
    for model in ([requested_model] if requested_model else CATALOG):
        c = CATALOG[model]
        try:
            validate_video_capabilities(model, duration, aspect_ratio, bool(counts['image_url']), sound, resolution,
                                        bool(counts['end_image_url']), counts['reference_image_urls'], counts['reference_video_urls'],
                                        counts['reference_audio_urls'], counts['keyframe_urls'], dynamic_range, mode)
            if not c['prompt_min'] <= len(prompt or task) <= c['prompt_max']:
                raise ValueError('prompt length is outside model bounds')
            validate_video_durations(model, duration, [s.duration_seconds for s in video_sources if s.duration_seconds is not None])
            args = {'model': model, 'prompt': prompt or task, 'duration_seconds': duration,
                    'aspect_ratio': aspect_ratio, 'sound': sound}
            if resolution is not None:
                args['resolution'] = resolution
            if dynamic_range is not None:
                args['dynamic_range'] = dynamic_range
            if mode:
                args['reference_task_type'] = mode
            for field, values in frame.items():
                if values:
                    args[field] = values[0] if field in ('image_url', 'end_image_url') else values
            if all_ready:
                quote = estimate_request(VideoRequest(**args), video_metadata)
            else:
                quote = estimate_dimensions(model, duration, resolution, sound, video_count=counts['reference_video_urls'],
                                            input_seconds=total_input, declared=declared, fractional=fractional, dynamic_range=dynamic_range)
            # Routing always leads to the explicit estimate tool, never a nested paid draft.
            for key in ('next_call', 'normalized_input', 'request_fingerprint', 'reference_video_metadata'):
                quote.pop(key, None)
            if max_estimated_credits is not None and (quote['status'] != 'complete' or declared or Decimal(quote['estimated_credits']) > Decimal(str(max_estimated_credits))):
                raise ValueError('估算不完整、素材时长未核验或超过估算预算，无法确定在预算内')
            ready_arguments[model] = args if all_ready else None
            geometry = output_expectation(model, resolution=resolution, aspect_ratio=aspect_ratio,
                has_first_frame=bool(counts['image_url']), has_last_frame=bool(counts['end_image_url']),
                keyframe_count=counts['keyframe_urls'], reference_task_type=mode, source_dimensions=source_dimensions)
            result['candidates'].append({'model': model, 'reason': c['use_for'], 'estimate': quote, 'output_expectation': geometry})
        except ValueError as error:
            result['excluded'].append({'model': model, 'reason': str(error)})
    if not result['candidates']:
        result['decision_status'] = 'incompatible_requested_model' if requested_model else 'no_match'
        return result
    candidates = result['candidates']
    if priority == 'cost':
        result['cost_comparison_scope'] = {'basis': 'requested_model_tier', 'equal_pixel_dimensions_verified': False,
            'guidance': '同名分辨率档位的费用比较，不代表像素尺寸、总像素量或画质相同；逐个查看候选output_expectation。'}
        result['warnings'].append(result['cost_comparison_scope']['guidance'])
        if any(c['estimate']['status'] != 'complete' for c in candidates):
            result.update(decision_status='needs_info', missing_inputs=['候选价格信息不完整，无法确定最低价；可明确模型或补齐价格/素材时长'])
            return result
        # A common effective output tier is required for a fair cheapest-model claim.
        tiers = {resolution or CATALOG[c['model']].get('default_resolution', 'provider_default') for c in candidates}
        if len(tiers) != 1:
            result['missing_inputs'] = ['resolution: 请明确输出分辨率以比较相同条件下费用']
            return result
        candidates.sort(key=lambda c: Decimal(c['estimate']['estimated_credits']))
    elif priority == 'speed':
        candidates.sort(key=lambda c: 0 if 'flash' in c['model'] or c['model'] == 'wan/3-0-video-prime' else 1)
        result['warnings'].append('仅按供应商Flash/高速定位优先，无账户耗时实测，不保证最快或按时完成。')
    elif priority == 'quality':
        result['unverified_requirements'].append('无模型成片质量对照证据，不能提供质量最优保证；以下为能力匹配。')
    selected = candidates[0]
    model = selected['model']
    result.update(decision_status='selected', model=model, reason=selected['reason'], input_contract=input_contract(model),
                  estimate=selected['estimate'], output_expectation=selected['output_expectation'], guide_tool={'name': 'get_video_model_guide', 'arguments': {'model': model, 'include_examples': False}})
    if selected['estimate']['status'] != 'complete':
        result['warnings'].append('价格尚不确定：请阅读estimate的status、reason、missing_inputs和warnings，未知总价不是零费用。')
    geometry = selected['output_expectation']
    if geometry['ratio_conflict']:
        result['warnings'].append('首帧比例与所填aspect_ratio不一致，当前模式不会强制改比例；请核对output_expectation，不能声称满足所填固定比例。')
    if geometry['dimension_status'] != 'documented_example':
        result['unverified_requirements'].append('实际输出宽高未确认：查看output_expectation的unknown/conflict规则，不能按分辨率档位猜像素。')
    if counts['image_url'] or counts['end_image_url']:
        result['unverified_requirements'].append('客户端素材尺寸尚未由服务端解码核验；实际比例控制方式见该模型output_expectation。')
    from services.kie_video_model_guides import model_guide
    guide = model_guide(model)
    case = mode or ('middle-frames-hdr' if counts['keyframe_urls'] else 'first-last' if counts['image_url'] and counts['end_image_url'] else
                    'last-frame' if counts['end_image_url'] else 'first-frame' if counts['image_url'] else
                    'multimodal-references' if counts['reference_video_urls'] or counts['reference_audio_urls'] else
                    'image-references' if counts['reference_image_urls'] else 'text')
    entry = next((e for e in guide['example_index'] if e['id'] == case), None)
    result['example_tool'] = entry['detail_tool'] if entry else None
    if all_ready:
        result['next_call'] = {'tool': 'estimate_video_cost', 'arguments': {
            'input': ready_arguments[model], 'reference_video_metadata': video_metadata}}
    else:
        result['missing_inputs'] = ['先准备实际素材URL；本地图片用upload_local_image，不能编造路径或URL']
        result['asset_bindings'] = [{'argument_path': key, 'count': value} for key, value in counts.items() if value]
        result['next_call'] = {'tool': 'get_video_model_example', 'arguments': entry['detail_tool']['arguments']} if entry else None
    return result
