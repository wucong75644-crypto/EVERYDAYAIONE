"""media ToolSpec ownership. Business handlers are unchanged."""

from dataclasses import dataclass

from ..spec import DiscoveryEntry, Exposure, ToolAvailability, ToolPolicyRules, ToolSpec


def image_output_properties():
    """Fresh native fields shared by the image tool and draft authoring."""
    return {
        "size_requirement":{"type":"object","additionalProperties":False,
            "properties":{
                "mode":{"type":"string","enum":["explicit","inherit_reference","auto"]},
                "reference_index":{"type":"integer","minimum":0,"description":"沿用画布的参考图在references中的索引；多图比例不同需用户选定"},
                "width":{"type":"integer","minimum":1,"description":"仅精确成品像素宽度；选择1K/2K/4K档位时不要换算填写"},
                "height":{"type":"integer","minimum":1,"description":"仅精确成品像素高度；必须与width同时填写，不是素材原图尺寸"},
            }, "description":"独立目标尺寸要求；精确像素必须同时提供宽高，接口不支持时在受理前解释并等待用户选择"},
        "aspect_ratio":{"type":"string","description":"目标画布比例，如1:1；产品形状不能决定它，非精确像素"},
        "resolution":{"type":"string","enum":["1K","2K","4K"],"description":"清晰度档位，仅填写默认模型实际支持的1K/2K/4K；不承诺精确1000/2000/4000像素，不同时换算成width/height"},
        "output_format":{"type":"string","enum":["png","jpeg","jpg","webp"],"description":"小写输出格式，必须为默认模型实际支持"},
    }


def _schema_generate_image_async(*, allow_background=True):
    import json
    from core.config import get_settings
    from services.handlers.chat_image_request import image_capabilities
    from services.handlers.image_size_requirements import SIZE_GUIDANCE
    limits=get_settings()
    capabilities = image_capabilities()
    if not allow_background:
        capabilities = [dict(row, backgrounds=[]) for row in capabilities]
    return {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": (
                "持久化接受一个独立图片任务，立即返回 submitted、task_id、message_id、排队阶段和服务器预估积分。"
                "接受不表示图片完成；结果随后由独立图片消息展示。每次只生成一张；只展示选中的方案名称，图片占位符由系统显示；不输出任务ID、提交汇总、排队解释或技术细节。"
                "模型由服务器使用平台默认模型及其图生图配对，不能由你选择或切换；不要询问模型偏好，不传 model 或 model_name。"
                "普通图片调用明确指定 text_to_image 或 image_to_image；用于分析的图片不自动成为生成参考图。"
                "主图策划完成后仅传plan_source中的plan_id/revision/item_id；正文、参考图和画幅从已保存的原稿读取，禁止修改或混传。"
                "仅使用本次 parameters 定义的字段。比例用 aspect_ratio、分辨率用 resolution、格式用小写 output_format；不传 size 或 format。"
                '无参考图的调用示例：{"mode":"text_to_image","prompt":"完整原文","aspect_ratio":"1:1","resolution":"1K","output_format":"png"}。'
                "prompt 是完整最终原文，不再二次改写。只选本次用户指定的原图引用，按用途和顺序传 references。"
                "历史图片按上下文给出的 message_id/content_index 原样复制；缺少真实定位时不能编造 file_id。"
                "先看样张时只提交样张。variant_id 是稳定变体身份，不能扩大服务器预算。"
                "遇到素材或提示词版本歧义先询问；失败不自动无限重试。"
                f"每用户跨对话共享最多{limits.rate_limit_global_tasks}个活跃任务（聊天本身也占槽位），满额时图片排队，完成或失败后释放；不是累计生成张数上限。本轮图片累计预算{limits.chat_image_max_credits}积分。"
                + SIZE_GUIDANCE +
                "服务器默认模型的实际能力与单张积分（model为服务器事实，不是可填写参数）：" + json.dumps(capabilities,ensure_ascii=False,separators=(',',':'))
            ),
            "parameters": {
                "type": "object", "additionalProperties": False,
                "oneOf": [{"required":["mode","prompt"]},{"required":["plan_source"]}],
                "properties": {
                    "mode": {"type":"string", "enum":["text_to_image","image_to_image"]},
                    "prompt": {"type":"string", "minLength":1, "description":"一张图的完整最终提示词原文"},
                    "references": {"type":"array", "maxItems":16,
                        "description":"仅用户明确选定的原图；引用身份从附件/历史/搜索结果原样复制，禁止猜测编号", "items": {
                        "type":"object", "x-reference-kind":"image", "additionalProperties":False, "required":["role"],
                        "properties": {
                            "resource_ref":{"type":"string"}, "file_id":{"type":"string"},
                            "asset_id":{"type":"string"}, "message_id":{"type":"string"},
                            "content_index":{"type":"integer","minimum":0},
                            "role":{"type":"string","minLength":1,"maxLength":200},
                        },
                        "oneOf":[{"required":[key]} for key in ("resource_ref","file_id","asset_id","message_id")],
                        "dependentRequired":{"message_id":["content_index"]},
                    }},
                    **image_output_properties(),
                    **({"background":{"type":"string","enum":["opaque","transparent"],"description":"默认图片模型支持；透明输出需保存后验证真实alpha"}} if allow_background and limits.chat_image_transparent_enabled else {}),
                    "plan_item_id":{"type":"string","minLength":1,"maxLength":200},
                    "variant_id":{"type":"string","minLength":1,"maxLength":200},
                    "source_task_id":{"type":"string"},
                    "source_prompt":{"type":"object","additionalProperties":False,
                        "description":"提示词原文的消息或历史图片任务定位。后台核对原文并计算sha256，可省略sha256；不要自行编造校验值。",
                        "oneOf":[{"required":["message_id","content_index"]},{"required":["task_id"]},{"required":["handoff"]},{"required":["content_object"]}],"properties":{
                            "handoff":{"type":"object","description":"后台核验后的输入映射凭据，不能自行构造或修改"},
                            "content_object":{"type":"object","description":"宿主从已登记对象组装的完整执行凭据，模型不能自行构造"},
                            "task_id":{"type":"string"},
                            "message_id":{"type":"string"},"content_index":{"type":"integer","minimum":0},
                            "sha256":{"type":"string","pattern":"^[0-9a-f]{64}$"},
                            "bundle":{"type":"object","description":"后台返回的完整内容凭据，原样传回；不要自行构造"},
                            "adaptation":{"type":"string","description":"后台组装改编输入时保留的改编要求，不替代原始方案"},
                        }},
                    "plan_source":{"type":"object","additionalProperties":False,
                        "required":["plan_id","revision","item_id"],"properties":{
                            "plan_id":{"type":"string","minLength":36,"maxLength":36},
                            "revision":{"type":"integer","minimum":1},
                            "item_id":{"type":"string","minLength":36,"maxLength":36}}},
                },
            },
        },
    }


def _schema_generate_video():
    from config.kie_models import KLING_TEXT_VIDEO, get_model_config

    limit = (get_model_config(KLING_TEXT_VIDEO) or {}).get("max_prompt_length")
    length_hint = f"最多 {limit} 个字符。" if limit else ""
    return {
        "type": "function",
        "function": {
            "name": "generate_video",
            "description": (
                "根据文字描述生成短视频，时长 10 秒。原生任务仅支持本人工作区。用 prompt 描述场景、动作和风格。"
                "仅接收文字，不支持使用指定素材或修改已有片段。遇到这类要求请说明限制，不要忽略素材提交。"
                "仅收到受理回执时，等待独立视频消息交付成片。若已返回成片链接，可直接使用。"
                "受理状态未明时，先核对原任务，不要重复提交。"
            ),
            "parameters": {
                "type": "object",
                "required": ["prompt"],
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": (
                            f"视频内容描述，包含场景、动作、风格等。{length_hint}"
                            "e.g. '一只橘猫在阳光下的窗台上伸懒腰，慢动作，温暖色调'"
                        ),
                    },
                },
            },
        },
    }


def _schema_image_agent():
    return {
        "type": "function",
        "function": {
            "name": "image_agent",
            "description": (
                "生成单张电商商品图片（白底主图、场景氛围图、详情页卖点图、SKU 展示图），"
                "输出符合目标平台规范。每次 1 张，前端自动展示。\n\n"
                "Guidelines:\n"
                "- 有 image_task_meta 时按 images[i].description 逐项调用，每张完成后简短确认即可。\n"
                "- 生成后不要描述图片内容，不要问后续问题，不要提及下载。\n"
                "- 生成失败时前端自动显示重试按钮，不需要道歉或额外处理。\n"
                "- image_urls 和 style 由系统自动注入，不需要传这两个参数。\n"
                "- 非电商画图（插画/logo/创意图）→ 用 generate_image，不要用此工具。\n"
                "- 局部修图（抠图/换背景）→ 不支持。"
            ),
            "parameters": {
                "type": "object",
                "required": ["task"],
                "properties": {
                    "task": {
                        "type": "string",
                        "description": (
                            "单张图片的完整描述。格式：图片类型 尺寸：主体+背景+光线+构图。"
                            "e.g. '白底主图 800×800：运动鞋居中，纯白背景，柔光箱45度布光，自然底部投影'；"
                            "'场景图 750×950：咖啡杯置于原木桌面，背景虚化书房，暖色侧逆光'"
                        ),
                    },
                    "platform": {
                        "type": "string",
                        "enum": ["taobao", "tmall", "jd", "pdd", "douyin", "xiaohongshu"],
                        "description": (
                            "目标电商平台，决定输出尺寸裁切规范。默认 taobao。"
                            "e.g. taobao=800×800主图, jd=800×800, pdd=750×352轮播"
                        ),
                    },
                },
            },
        },
    }


def has_child_reference(tool_name, metadata):
    """Even malformed child references contradict a definitive non-submission."""
    return tool_name in ('generate_image', 'generate_video') and any(
        metadata.get(key) is not None for key in ('task_id', 'message_id'))


@dataclass(frozen=True, kw_only=True)
class ImageSpec(ToolSpec):
    def intersect(self, previous):
        """A retry may drop background support but cannot add it mid-turn."""
        from dataclasses import replace
        if ('background' in self.schema['function']['parameters']['properties']
                and 'background' not in previous.schema['function']['parameters']['properties']):
            schema = self.to_schema()
            parameters = schema['function']['parameters']
            if 'background' in parameters.get('required', ()):
                return None
            # Keep current constraints, including new requirements. Only
            # the capability description needs a fresh projection.
            del parameters['properties']['background']
            limited = _schema_generate_image_async(allow_background=False)
            schema['function']['description'] = limited['function']['description']
            return replace(self, schema=schema)
        return self

    requires_saved_revision = True
    lookup_field = 'image_task_status'
    lookup_guidance = '可用 read_conversation_text 的 image_task_status 核对当前任务已登记的原图片任务。'


def build_specs():
    return (
        ImageSpec(
            discovery=(DiscoveryEntry(aliases=('生成主图', '主图生成', '图生图', '文生图')),
                       DiscoveryEntry(actions=('出图', '生图'), objects=('稿', '方案', '稿件'))),
            name='generate_image', capability='platform.generate_image', schema=_schema_generate_image_async(),
            domain='general', availability=ToolAvailability(requires_personal_context=True, feature_flags=('chat_image_async_enabled',)),
            risk_level='confirm', parallelizable=True, cacheable=False,
            effects=('unknown',), executor_type="legacy", handler_key='generate_image',
            exposure=Exposure.PUBLIC,
            source="services.tools.definitions.media.build_specs", definition_kind="explicit",
            catalog_order=29, catalog_groups=('common_tools',), core=True, legacy_plan_visible=False,
            compatibility_notes=(),
            policy_rules=ToolPolicyRules(
                operation='generation',
                plan_allowed=False,
                execution_modes=('interactive',),
                action_rule=None,
                required_permissions=(),
            ),
        ),
        ToolSpec(
            delivery_kinds=('video',),
            name='generate_video', capability='platform.generate_video', schema=_schema_generate_video(),
            domain='general', availability=ToolAvailability(),
            risk_level='confirm', parallelizable=False, cacheable=False,
            effects=('unknown',), executor_type="legacy", handler_key='generate_video',
            exposure=Exposure.PUBLIC,
            source="services.tools.definitions.media.build_specs", definition_kind="explicit",
            catalog_order=30, catalog_groups=('common_tools',), core=False, legacy_plan_visible=True,
            compatibility_notes=(),
            policy_rules=ToolPolicyRules(
                operation='generation',
                plan_allowed=False,
                execution_modes=('interactive',),
                action_rule=None,
                required_permissions=(),
            ),
        ),
        ToolSpec(
            name='image_agent', capability='platform.image_agent', schema=_schema_image_agent(),
            domain='general', availability=ToolAvailability(),
            risk_level='confirm', parallelizable=False, cacheable=False,
            effects=('unknown',), executor_type="legacy", handler_key='image_agent',
            exposure=Exposure.LEGACY_INTERNAL,
            source="services.tools.definitions.media.build_specs", definition_kind="explicit",
            # Native ecommerce keeps its internal handler; models cannot select
            # this legacy route, including through restored Skill/tool history.
            catalog_order=31, catalog_groups=(), core=False, legacy_plan_visible=False,
            compatibility_notes=(),
            policy_rules=ToolPolicyRules(
                operation='generation',
                plan_allowed=False,
                execution_modes=('interactive', 'scheduled'),
                action_rule=None,
                required_permissions=(),
            ),
        ),
    )
