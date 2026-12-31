"""
文件工具定义单元测试

P2 后：file_read 工具已删除，FILE_INFO_TOOLS 含 4 个工具。
图片读取走 file_search（命中单张图自动返回多模态）；
PDF/Word/PPT 走 code_execute + 对应库。
"""

from config.file_tools import (
    FILE_INFO_TOOLS,
    FILE_TOOL_SCHEMAS,
    FILE_ROUTING_PROMPT,
    build_file_tools,
)


class TestFileInfoTools:

    def test_has_four_tools(self):
        assert len(FILE_INFO_TOOLS) == 4

    def test_tool_names(self):
        expected = {"file_analyze", "file_delete", "file_search", "restore_file"}
        assert FILE_INFO_TOOLS == expected

    def test_file_read_removed(self):
        """file_read 工具已删除（多模态模型下冗余）"""
        assert "file_read" not in FILE_INFO_TOOLS


class TestFileToolSchemas:

    def test_all_tools_have_schema(self):
        for tool_name in FILE_INFO_TOOLS:
            assert tool_name in FILE_TOOL_SCHEMAS

    def test_file_delete_accepts_selector_alternatives(self):
        schema = FILE_TOOL_SCHEMAS["file_delete"]
        assert schema["required"] == []
        assert {"files", "file_ids", "resource_refs"} <= schema["properties"].keys()

    def test_file_search_no_required(self):
        schema = FILE_TOOL_SCHEMAS["file_search"]
        assert schema["required"] == []

    def test_no_file_read_schema(self):
        assert "file_read" not in FILE_TOOL_SCHEMAS


class TestBuildFileTools:

    def test_returns_four_tools(self):
        tools = build_file_tools()
        assert len(tools) == 4

    def test_all_function_type(self):
        tools = build_file_tools()
        for tool in tools:
            assert tool["type"] == "function"
            assert "function" in tool
            assert "name" in tool["function"]
            assert "parameters" in tool["function"]

    def test_tool_names_match(self):
        tools = build_file_tools()
        names = {t["function"]["name"] for t in tools}
        assert names == FILE_INFO_TOOLS

    def test_no_file_read_or_write_or_edit(self):
        """file_read（多模态模型下冗余）+ file_write/edit 已移除"""
        tools = build_file_tools()
        names = {t["function"]["name"] for t in tools}
        assert "file_read" not in names
        assert "file_write" not in names
        assert "file_edit" not in names


def test_file_discovery_distinguishes_location_analysis_and_deletion():
    from services.handlers.chat.content_tools import discover
    from services.tools.catalog import build_tool_catalog
    from services.tools.registry import ToolRegistry
    from tests.test_tool_policy import context

    catalog = build_tool_catalog()
    names = ("file_search", "file_analyze", "file_delete")
    files = ToolRegistry([catalog.require(name) for name in names])
    for query, expected in (
        ("定位文件", "file_search"),
        ("查找文件", "file_search"),
        ("文件是否存在", "file_search"),
        ("分析", "file_analyze"),
        ("表格分析", "file_analyze"),
        ("读取数据文件", "file_analyze"),
        ("数据文件", "file_analyze"),
        ("完整结构", "file_analyze"),
        ("特殊行检测", "file_analyze"),
        ("核对表头", "file_analyze"),
        ("读取文件", "file_analyze"),
        ("删除", "file_delete"),
    ):
        hits = discover(context(), query, registry=files)
        assert [hit["name"] for hit in hits] == [expected], query
    for query in ("内容", "另读内容", "计算", "数量", "位置"):
        assert not discover(context(), query, registry=files), query


def test_model_can_distinguish_search_evidence_from_reading_data():
    from services.tools.model_contracts import project_model_tool

    offered = {
        tool["function"]["name"]: project_model_tool(tool)["function"]
        for tool in build_file_tools()
    }
    search = offered["file_search"]["description"]
    analyze = offered["file_analyze"]["description"]
    assert "文件是否存在" in search and "结果不完整" in search
    assert "直接按命中项回答" in search and "resource_ref" in search
    parameters = offered["file_search"]["parameters"]
    pattern = parameters["properties"]["file_pattern"]["description"]
    assert "file_pattern" not in parameters.get("required", [])
    assert "*.csv" in pattern and "report*" in pattern and "未指定格式时可省略" in pattern
    assert "本次筛选无匹配" in pattern and "不能据此排除其他格式" in pattern
    assert "读取数据文件" in analyze and "Parquet 缓存" in analyze
    assert "status=raw 仅表示尚未处理" in analyze
    assert "样本数据" in analyze and "read_call" in analyze


class TestFileRoutingPrompt:

    def test_mentions_core_tools(self):
        for tool in ["file_search", "restore_file"]:
            assert tool in FILE_ROUTING_PROMPT

    def test_no_file_read_in_routing(self):
        """路由提示词不再引导 LLM 用已删除的 file_read"""
        assert "file_read" not in FILE_ROUTING_PROMPT

    def test_no_file_write_or_edit_in_routing(self):
        assert "file_write" not in FILE_ROUTING_PROMPT
        assert "file_edit" not in FILE_ROUTING_PROMPT

    def test_mentions_code_execute(self):
        assert "code_execute" in FILE_ROUTING_PROMPT

    def test_mentions_duckdb_for_data(self):
        """数据查询通过 file_analyze → code_execute + duckdb"""
        assert "duckdb" in FILE_ROUTING_PROMPT

    def test_mentions_multimodal_for_image(self):
        """图片走 file_search 自动多模态注入"""
        assert "多模态" in FILE_ROUTING_PROMPT or "视觉" in FILE_ROUTING_PROMPT
