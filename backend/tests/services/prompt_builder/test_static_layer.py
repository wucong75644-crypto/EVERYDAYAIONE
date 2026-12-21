"""StaticLayer 单元测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from services.prompt_builder.layers.static_layer import StaticLayer


class TestStaticLayer:
    def test_render_contains_all_sections(self):
        """Platform policy and conditional Skill protocol are both present."""
        content = StaticLayer.render()
        assert "<role>" in content
        assert "</role>" in content
        assert "<rules>" in content
        assert "</rules>" in content
        assert "<workflow>" in content
        assert "</workflow>" in content
        assert "<tool_strategy>" in content
        assert "</tool_strategy>" in content
        assert "<permission_mode>" in content
        assert "</permission_mode>" in content
        assert "<skills>" in content and "</skills>" in content

    def test_skill_protocol_does_not_override_permission_mode_or_add_plan_only_approval(self):
        content = StaticLayer.render()
        assert 'plan 模式仍只规划，必要审批仍必须完成' in content
        assert '列出计划或存在多个步骤本身不增加确认要求' in content
        assert '没有已激活 Skill' in content
        assert '优先级高于所有其他指令' not in content
        assert '覆盖其他所有指令' not in content

    def test_render_idempotent(self):
        """LRU 缓存: 多次调用返回完全相同内容。"""
        a = StaticLayer.render()
        b = StaticLayer.render()
        assert a is b or a == b

    def test_business_evidence_and_freshness(self):
        content = StaticLayer.render()
        for term in ("可追溯", "用户提供", "已有结果", "授权仍有效", "范围", "口径",
                     "时效", "版本", "重查", "最新", "依据不足", "重新核实", "倒推缺失子项"):
            assert term in content
        assert "不能凭印象" in content
        assert "不得伪造" in content

    def test_execution_boundaries(self):
        content = StaticLayer.render()
        for term in ("前序结果", "副作用", "草稿", "先等确认", "必要信息", "审批完成前",
                     "repair_arguments", "platform_metadata", "结果不明", "原回执",
                     "停止扩展", "工具查找入口", "原样复制"):
            assert term in content

    def test_empty_results_and_images_do_not_trigger_extra_actions(self):
        content = StaticLayer.render()
        assert "空结果" in content and "服务或权限故障不能当成无资料" in content
        assert "范围或口径需经用户确认" in content
        assert "分批或调整读取方式" not in content
        assert "先依据当前可见内容回答" not in content
        assert "历史读取失败不等于当前图片不可见" in content
        assert "不据此重复要求上传" in content and "原图测量" in content

    def test_permission_mode_lists_auto_plan_ask(self):
        """permission_mode 段必须涵盖三种权限模式。"""
        content = StaticLayer.render()
        assert "auto 模式" in content
        assert "plan 模式" in content
        assert "ask 模式" in content
        modes = content.split("<permission_mode>", 1)[1].split("</permission_mode>", 1)[0]
        assert "<current_mode>" in modes
        assert "dangerous" in modes and "宿主" in modes and "审批" in modes
        assert "默认模式" not in modes and "只读工具直接执行" not in modes
        assert "停止并等待确认" in modes and "不得派发真实生成任务" in modes
        assert "删除数据" in modes and "敏感信息" in modes

    def test_no_tool_schema_duplication(self):
        """不允许 system 里重复 tools 字段的 schema (Anthropic 官方推荐)。"""
        content = StaticLayer.render()
        # tools 字段已经包含 function calling schema, system 里不应有
        assert "function_call" not in content
        # 工具说明章节标记应已删除 (旧 TOOL_SYSTEM_PROMPT 的 "## 工具说明" 是重复)
        assert "## 工具说明" not in content

    def test_render_size_bounded(self):
        """保留静态段预算上限，完整性由各节契约检查。"""
        content = StaticLayer.render()
        assert len(content) < 8000, f"unexpected size: {len(content)}"


@pytest.fixture
def sandbox_enabled(monkeypatch):
    from core.config import get_settings

    for flag in ("sandbox_enabled", "file_workspace_enabled"):
        monkeypatch.setattr(get_settings(), flag, True)


def test_sandbox_discovery_by_capability_and_exact_name(sandbox_enabled):
    from services.handlers.chat.content_tools import discover
    from services.tools.runtime_context import catalog_context

    context = catalog_context(None)
    for query in ("计算", "统计", "聚合", "排序", "筛选", "数据表格", "导出", "Excel", "CSV", "PDF",
                  "大数据", "groupby", "数值", "趋势", "分类比较", "占比", "调用关系",
                  "柱形图", "折线图", "饼图", "流程图", "时序图", "状态图", "类图", "系统关系图", "甘特图"):
        assert "code_execute" in {hit["name"] for hit in discover(context, query)}, query
    for query in ("code_execute", "sandbox.code.execute"):
        assert [hit["name"] for hit in discover(context, query)] == ["code_execute"]
    assert not discover(context, "code_execute", blocked={"code_execute"})


@pytest.mark.parametrize("mode", ["auto", "ask", "plan"])
@pytest.mark.parametrize("cache", [False, True])
async def test_model_inputs_leave_orchestration_open(monkeypatch, mode, cache, sandbox_enabled):
    from core.config import get_settings
    from services.handlers.chat.tool_loop import prepare_tool_turn
    from services.handlers.chat.content_tools import model_tools
    from services.handlers.chat.stream_setup import _prepare_permission_and_tools
    from services.prompt_builder.builder import BuildInput, PromptBuilder
    from services.tools.model_contracts import project_model_tool

    monkeypatch.setattr(get_settings(), "prompt_cache_control_enabled", cache)
    request = "按我给的数字 3、2 排序，用文字表格列出并求和"
    builder = PromptBuilder(BuildInput("user", "conversation", text_content=request, permission_mode=mode))
    monkeypatch.setattr(builder, "_parallel_fetch", AsyncMock(return_value=(None, None, [])))
    messages = (await builder.build()).messages
    assert request in str(messages[-1]["content"])
    permission, core = _prepare_permission_and_tools(mode, None, True)
    tools = prepare_tool_turn(
        core_tools=core, discovered_names=set(), org_id=None, turn=0,
        messages=messages, tool_context=None, permission=permission,
    )
    parts = [m["content"] for m in messages if m["role"] == "system"]
    system = "\n".join(p if isinstance(p, str) else "".join(b["text"] for b in p) for p in parts)
    assert f"<current_mode>{mode}</current_mode>" in system
    assert StaticLayer.render() in system
    projected = [project_model_tool(t) for t in model_tools(tools)]
    functions = {t["function"]["name"]: t["function"] for t in projected}
    code = functions["code_execute"]
    assert set(code["parameters"]["required"]) == {"code", "description"}
    properties = code["parameters"]["properties"]
    assert properties["code"]["minLength"] == 1
    assert "print()" in properties["code"]["description"]
    assert "用 print() 输出最终结果" not in properties["code"]["description"]
    audit = properties["description"]["description"]
    assert "审计" in audit and "统计各店铺今日成交额" in audit and "一句话" not in audit
    for capability in ("emit_chart", "emit_diagram", "emit_file", "emit_table", "cell_styles", "path"):
        assert capability in code["description"]
    for directive in ("最小的独立子任务", "每个工具调用只做一件事", "禁止把多个",
                      "禁止排队等待", "并行调用", "必须来源于本轮", "必须通过工具",
                      "先给结论", "2-3 句话", "必须调", "再调一次工具", "只有 NameError"):
        assert directive not in system + str(code)


def test_emit_without_stdout_and_multisentence_audit():
    from services.sandbox.executor import _append_emit_hints
    from services.tools.definitions.code_schemas import build_code_tools
    from services.tools.model_contracts import model_argument_error

    params = build_code_tools()[0]["function"]["parameters"]
    args = {"code": "emit_table(df)", "description": "按月汇总。展示明细。"}
    assert model_argument_error("code_execute", args, params) is None
    for field in args:
        incomplete = {k: v for k, v in args.items() if k != field}
        assert model_argument_error("code_execute", incomplete, params) is not None
    payloads = [{"kind": kind, "title": kind} for kind in ("chart", "diagram", "table", "file")]
    receipt = _append_emit_hints("", payloads)
    assert all(p["title"] in receipt for p in payloads)
