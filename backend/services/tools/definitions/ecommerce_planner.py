"""The planning entry point is a normal Policy-gated chat tool."""
from ..spec import Exposure, ToolAvailability, ToolPolicyRules, ToolSpec


def _planner_schema():
    return {"type":"function","function":{"name":"plan_ecommerce_images",
        "description":("仅用于当前适用的电商主图/详情页策划。方法正文尚未加载时先 activate_skill 激活 ecommerce-main-images；已经加载时直接调用，无需重复激活。内部串行执行商品卖点、整套视觉规范、逐图完整执行稿三阶段。"
            "用户原话由服务器从本轮真实消息直接读取，不能总结或重写。首次策划传references，必须按用户图片顺序标明role；商品图的role填写字符串product，风格参考填写字符串style_reference；例如references=[{\"role\":\"product\",\"file_id\":\"真实编号\"}]。服务器明确允许续接或用户重试失败方案时，以及回答needs_input时，传continue_plan_id和image_count（仅用户改了张数时填写），服务器沿用已保存的原图及其顺序。两种调用不能同时传。"
            "风格有要求时保留原文并按要求补充，没要求时依商品定位设计。默认10张，允许1至15。"
            "不要在本工具前自行拆卖点或prompt。ready返回plan_id/revision与逐图item_id；只有用户要求出图时，才为其选择的条目调用generate_image的plan_source。"
            "needs_input时把问题直接问用户；insufficient时解释资料限制；error是调用失败，读取结构化retry_context.recovery.action决定下一步：repair_arguments只等价纠正一次参数；resume_plan只续接返回的plan_id；wait_existing等待已有执行；report_error准确反馈并停止。自动额度由服务端保存，不能另起调用绕过。不能当成缺资料，不能自行编写方案或绕过策划生图；只策划请求不要生成图片。"),
            "parameters":{"type":"object","additionalProperties":False,
        "oneOf":[{"required":["references"]},{"required":["continue_plan_id"]}],"properties":{
            "continue_revision":{"type":"integer","minimum":1,"description":"跨轮续改时复制 optional_previous_plan.plan_revision。"},
            "continue_plan_id":{"type":"string","minLength":36,"maxLength":36},
            "references":{"type":"array","minItems":1,"maxItems":16,"items":{
                "type":"object","x-reference-kind":"image","additionalProperties":False,"required":["role"],
                "properties":{"resource_ref":{"type":"string"},"file_id":{"type":"string"},
                    "asset_id":{"type":"string"},"message_id":{"type":"string"},
                    "content_index":{"type":"integer","minimum":0},
                    "role":{"type":"string","minLength":1,"maxLength":200,
                        "description":"填写product（商品图）、detail（商品细节）或style_reference（风格参考）之一；至少一张商品图用于确定画布，风格图只影响视觉方向。"}},
                "oneOf":[{"required":[key]} for key in ("resource_ref","file_id","asset_id","message_id")],
                "dependentRequired":{"message_id":["content_index"]}}},
            "source_message_ids":{"type":"array","maxItems":8,"items":{"type":"string"},
                "description":"仅选定确需沿用的历史用户文字消息ID；当前消息由服务端读取。"},
            "image_count":{"type":"integer","minimum":1,"maximum":15,
                "description":"本轮需要交付的逐图方案项总数。按完整用户要求理解数量和分组，多个方案组需计入各组图数；只追加图片、背景等要求不会重置原数量。只有完整请求均未指定数量时使用默认10。首次调用必须填写；续接时仅用户改变数量才填写。"},
            "task_type":{"type":"string","enum":["main_images","detail_page"]}},
        }}}


def build_specs():
    return (ToolSpec(name="plan_ecommerce_images",capability="platform.plan_ecommerce_images",
        schema=_planner_schema(),domain="general",
        availability=ToolAvailability(requires_personal_context=True,
            feature_flags=("ecom_image_planning_enabled","chat_image_async_enabled","ecom_workflow_bound")),
        risk_level="safe",parallelizable=False,cacheable=False,effects=("unknown",),
        executor_type="legacy",handler_key="plan_ecommerce_images",exposure=Exposure.PUBLIC,
        source="services.tools.definitions.ecommerce_planner.build_specs",definition_kind="explicit",
        catalog_order=28,catalog_groups=("common_tools",),core=False,legacy_plan_visible=False,
        compatibility_notes=(),policy_rules=ToolPolicyRules(operation="analysis",plan_allowed=False,
            execution_modes=("interactive",),action_rule=None,required_permissions=())),)
