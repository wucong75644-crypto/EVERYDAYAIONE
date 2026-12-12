"""Typed input shared by read-only estimates and the existing flattened create tool."""
import hashlib
import json
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from services.kie_video_models import CATALOG, VideoModel, build_video_input


class VideoRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    model: VideoModel = 'kling-2.6/text-to-video'
    prompt: str
    duration_seconds: StrictInt | None = None
    aspect_ratio: Literal['16:9', '9:16', '1:1', '4:3', '3:4', 'adaptive', 'auto', '21:9'] = Field(default='16:9', description='比例控制随模型与模式变化，首帧模式可能不发送或不采用此字段；见output_spec，不承诺强制改图比例。')
    image_url: str | None = None
    sound: StrictBool = False
    resolution: Literal['480p', '720p', '1080p', '4k'] | None = Field(default=None, description='模型档位，不等于固定高/宽或跨模型通用像素表；实际宽高需读成片元数据。')
    end_image_url: str | None = None
    reference_image_urls: list[str] | None = Field(default=None, max_length=50)
    reference_video_urls: list[str] | None = Field(default=None, max_length=10)
    reference_audio_urls: list[str] | None = Field(default=None, max_length=10)
    keyframe_urls: list[str] | None = Field(default=None, max_length=8)
    dynamic_range: Literal['sdr', 'hdr'] | None = None
    reference_task_type: Literal['reference', 'edit', 'extend'] | None = None

    def upstream(self):
        return build_video_input(**self.model_dump())

    def arguments(self):
        return self.model_dump(mode='json', exclude_none=True)


class ReferenceVideoMetadata(BaseModel):
    model_config = ConfigDict(extra='forbid')
    index: StrictInt = Field(ge=0)
    url: str
    duration_seconds: Decimal = Field(gt=0, allow_inf_nan=False)
    source: Literal['client_measured', 'user_declared']


def request_fingerprint(model, upstream):
    return hashlib.sha256(json.dumps({'model': model, 'input': upstream}, sort_keys=True).encode()).hexdigest()


def input_contract(model):
    from services.kie_video_output_spec import output_spec
    c = CATALOG[model]
    schema = VideoRequest.model_json_schema()
    schema['properties']['model'] = {'type': 'string', 'const': model}
    schema['required'].append('model')
    fields = schema['properties']
    fields['duration_seconds'] = {'type': 'integer', 'enum': c['durations'] + ([-1] if 'edit' in c.get('reference_task_types', []) else []), 'default': c['default_duration']}
    fields['aspect_ratio'] = {'type': 'string', 'enum': c['aspect_ratios'], 'default': '16:9', 'description': output_spec(model)['ratio_guidance']}
    fields['sound'] = {'type': 'boolean', 'enum': [True] if c['audio'] == 'native_requires_opt_in' else [False, True]}
    if c['audio'] != 'native_requires_opt_in':
        fields['sound']['default'] = False
    else:
        schema['required'].append('sound')
    features = {'image_url': c['image'] != 'none', 'end_image_url': c.get('end_frame'),
                'keyframe_urls': c.get('keyframes'), 'reference_image_urls': c.get('reference_images'),
                'reference_video_urls': c.get('reference_videos'), 'reference_audio_urls': c.get('reference_audios'),
                'resolution': c['resolutions'], 'dynamic_range': c.get('hdr'),
                'reference_task_type': c.get('reference_task_types')}
    for field, enabled in features.items():
        if not enabled:
            fields.pop(field)
    if c['image'] == 'required':
        schema['required'].append('image_url')
    if c['resolutions']:
        fields['resolution'] = {'type': 'string', 'enum': c['resolutions'], 'default': c['default_resolution'], 'description': output_spec(model)['explanation']}
    if c.get('reference_task_types'):
        fields['reference_task_type'] = {'type': 'string', 'enum': c['reference_task_types']}
    for field, cap in [('keyframe_urls', 'keyframes'), ('reference_image_urls', 'reference_images'),
                       ('reference_video_urls', 'reference_videos'), ('reference_audio_urls', 'reference_audios')]:
        if field in fields:
            fields[field]['maxItems'] = c[cap]
    return {'input_schema': schema, 'output_spec': output_spec(model), 'conditional_rules': [
        output_spec(model)['ratio_guidance'],
        'resolution表示本模型档位；参考output_spec，不把档位、预测像素或示例尺寸当成成片实测。',
        '首/尾/中间帧与参考数组互斥；仅HappyWan允许单独尾帧。',
        'edit/extend需要reference_video_urls和adaptive；edit必须显式duration_seconds=-1。',
        'HDR仅标准Kling4且1080p/4k；所有约束最终仍由create_video实际校验。',
        '原生音频不可关闭的模型必须有用户接受声音的依据，不自动设true。',
    ]}
