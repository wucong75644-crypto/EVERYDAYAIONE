"""代码执行工具集成测试

验证 code_execute 工具从定义到注册的完整链路。
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config.code_tools import (
    CODE_INFO_TOOLS,
    CODE_ROUTING_PROMPT,
    CODE_TOOL_SCHEMAS,
    build_code_tools,
)


class TestCodeToolsDefinition:
    """工具定义测试"""

    def test_info_tools_set(self):
        assert "code_execute" in CODE_INFO_TOOLS

    def test_schema_has_required_fields(self):
        schema = CODE_TOOL_SCHEMAS["code_execute"]
        assert "code" in schema["required"]
        assert "description" in schema["required"]

    def test_build_returns_one_tool(self):
        tools = build_code_tools()
        assert len(tools) == 1
        assert tools[0]["function"]["name"] == "code_execute"

    def test_tool_has_parameters(self):
        tool = build_code_tools()[0]
        params = tool["function"]["parameters"]
        assert "code" in params["properties"]
        assert "description" in params["properties"]

    def test_sandbox_is_pure_computation(self):
        """code_execute 是纯计算沙盒,不再注入旧时代沙盒内数据获取函数"""
        tool = build_code_tools()[0]
        desc = tool["function"]["description"]
        # 旧时代沙盒里有 erp_query() / fetch_all_pages() 函数,新协议已删除
        # description 可以引用同名"工具"(WHEN NOT TO USE 段),但不能教用户在沙盒里调函数
        assert "erp_query(" not in desc
        assert "fetch_all_pages(" not in desc
        assert "staging" in desc  # 路径协议存在

    def test_parquet_staging_documented(self):
        """code_execute 描述中说明 Parquet 读取协议"""
        tool = build_code_tools()[0]
        desc = tool["function"]["description"]
        assert "parquet" in desc.lower()
        assert "staging/" in desc  # 相对路径协议

    def test_routing_prompt_not_empty(self):
        assert "code_execute" in CODE_ROUTING_PROMPT
        assert "fetch_all_pages" in CODE_ROUTING_PROMPT

    def test_graphic_protocol_has_explicit_renderer_boundaries(self):
        desc = build_code_tools()[0]["function"]["description"]
        assert "emit_chart" in desc
        assert "emit_diagram" in desc
        assert "Plotly/Vega-Lite 仅供历史消息读取" in desc
        assert "emit_chart(option" in desc and "ECharts" in desc
        assert "emit_diagram(source" in desc and "format='mermaid'" in desc
        assert "禁止同时生成" not in desc
        assert "plotly.express + fig.show()" not in desc

    @pytest.mark.parametrize("order", [("chart", "diagram"), ("diagram", "chart")])
    def test_same_data_survives_both_renderers_in_one_message(self, order):
        from schemas.message import Message
        from services.handlers.chat.outcome_builder import build_content_parts
        from services.handlers.emit_payloads import build_content_blocks_from_payloads
        from services.sandbox.emit_protocol import install_emit_in_globals

        title = "订单流转"
        option = {"xAxis": {"type": "category", "data": ["下单", "发货"]},
                  "yAxis": {"type": "value"}, "series": [{"type": "bar", "data": [10, 8]}]}
        source = "flowchart LR\nA[下单 10] --> B[发货 8]"
        namespace, payloads = {}, []
        install_emit_in_globals(namespace, payloads)
        for kind in order:
            namespace[f"emit_{kind}"](option if kind == "chart" else source, title=title)

        blocks = build_content_blocks_from_payloads(payloads)
        message = Message(id="m1", conversation_id="c1", role="assistant",
                          created_at="2026-12-20T00:00:00Z",
                          content=build_content_parts(blocks, fallback_text=""))
        parts = Message.model_validate_json(message.model_dump_json()).content
        assert tuple(part.type for part in parts) == order
        assert all(part.title == title for part in parts)
        chart, diagram = parts[order.index("chart")], parts[order.index("diagram")]
        assert chart.spec_format == "echarts" and chart.option == option
        assert diagram.format == "mermaid" and diagram.source == source

    def test_routing_prompt_prefers_structured_graphic_protocols(self):
        assert "emit_chart(ECharts option)" in CODE_ROUTING_PROMPT
        assert "emit_diagram(Mermaid source)" in CODE_ROUTING_PROMPT
        assert "新消息禁止生成 Plotly/Vega-Lite" in CODE_ROUTING_PROMPT

    def test_routing_prompt_mentions_fetch_all_pages(self):
        """CODE_ROUTING_PROMPT 包含 fetch_all_pages 协议"""
        assert "fetch_all_pages" in CODE_ROUTING_PROMPT
        assert "staging" in CODE_ROUTING_PROMPT

    def test_routing_prompt_no_erp_query(self):
        """CODE_ROUTING_PROMPT 不再提及 erp_query"""
        assert "erp_query（" not in CODE_ROUTING_PROMPT
        assert "erp_query_all" not in CODE_ROUTING_PROMPT

    def test_routing_prompt_parquet_format(self):
        """CODE_ROUTING_PROMPT 说明 Parquet 格式(新协议:duckdb 读相对路径)"""
        assert "parquet" in CODE_ROUTING_PROMPT.lower()
        # 新协议用 duckdb.sql() 读 staging/x.parquet,不要求 read_parquet 字面量
        assert "staging" in CODE_ROUTING_PROMPT

    def test_code_execute_desc_parquet(self):
        """code_execute 描述中包含 Parquet 读取协议和产物输出协议"""
        tool = build_code_tools()[0]
        desc = tool["function"]["description"]
        assert "parquet" in desc.lower()
        assert "下载/" in desc  # 产物落地目录(替代旧 OUTPUT_DIR 变量协议)

    def test_routing_prompt_no_local_db_export(self):
        """CODE_ROUTING_PROMPT 不再提及已删除的 local_db_export"""
        assert "local_db_export" not in CODE_ROUTING_PROMPT

    # ---- 架构隔离测试 ----

    def test_base_version_uses_relative_path_protocol(self):
        """路径协议是相对路径(不再有 *_DIR 变量教学)"""
        tool = build_code_tools(include_workspace=False)[0]
        desc = tool["function"]["description"]
        # 新协议:LLM 用相对路径字符串,不用 OUTPUT_DIR/STAGING_DIR 变量
        assert "staging/" in desc
        assert "上传/" in desc or "下载/" in desc

    def test_workspace_version_has_staging_hint(self):
        """主 Agent 版包含 staging 路径协议"""
        tool = build_code_tools(include_workspace=True)[0]
        desc = tool["function"]["description"]
        assert "staging" in desc

    def test_architecture_isolation_symmetric(self):
        """两版工具名和参数完全相同(新协议:description 也统一,LLM 看 attachments 自主决策)"""
        base = build_code_tools(include_workspace=False)[0]
        ws = build_code_tools(include_workspace=True)[0]
        assert base["function"]["name"] == ws["function"]["name"]
        assert base["function"]["parameters"] == ws["function"]["parameters"]
        # 新协议:两版描述相同(include_workspace 参数仅为 API 兼容保留)
        assert base["function"]["description"] == ws["function"]["description"]

    def test_referenced_tool_names_exist(self):
        """description 的 WHEN NOT TO USE 段引用的工具名必须在主 Agent 工具集里
        防止未来工具改名时 description 文案漂移成幽灵引用。
        """
        from config.chat_tools import _CORE_TOOLS
        desc = build_code_tools()[0]["function"]["description"]
        for tool_name in ("erp_agent", "web_search", "file_search"):
            if tool_name in desc:
                assert tool_name in _CORE_TOOLS, (
                    f"description 引用了 {tool_name} 但主 Agent 核心工具集里没有,"
                    f"改名/删除时需同步更新 _DESCRIPTION"
                )

    def test_workspace_version_has_parquet_hint(self):
        """主 Agent 版包含 Parquet 说明"""
        tool = build_code_tools(include_workspace=True)[0]
        desc = tool["function"]["description"]
        assert "Parquet" in desc or "duckdb" in desc

    def test_base_version_no_doc_generation(self):
        """ERP Agent 版不提及文档生成库"""
        tool = build_code_tools(include_workspace=False)[0]
        desc = tool["function"]["description"]
        assert "reportlab" not in desc
        assert "docx" not in desc.split("pandas")[0]  # docx 不在描述中（排除巧合匹配）

    def test_routing_prompt_no_workspace_dir(self):
        """CODE_ROUTING_PROMPT（ERP Agent 用）不含 WORKSPACE_DIR"""
        assert "WORKSPACE_DIR" not in CODE_ROUTING_PROMPT

    # ---- Code-as-Query 模式测试 ----

    def test_workspace_version_has_output_protocol(self):
        """主 Agent 版包含产物输出协议(下载目录或 emit_file)"""
        tool = build_code_tools(include_workspace=True)[0]
        desc = tool["function"]["description"]
        assert "下载/" in desc
        assert "emit_file" in desc  # 新产物输出协议

    def test_workspace_version_mentions_subprocess_forbidden(self):
        """主 Agent 版提及 subprocess/sys 禁用说明"""
        tool = build_code_tools(include_workspace=True)[0]
        desc = tool["function"]["description"]
        assert "subprocess" in desc or "sys" in desc


class TestAgentToolsIntegration:
    """agent_tools.py 集成测试"""

    def test_code_execute_in_info_tools(self):
        from config.agent_tools import INFO_TOOLS
        assert "code_execute" in INFO_TOOLS

    def test_code_execute_in_all_tools(self):
        from config.agent_tools import ALL_TOOLS
        assert "code_execute" in ALL_TOOLS

    def test_code_execute_in_schemas(self):
        from config.agent_tools import TOOL_SCHEMAS
        assert "code_execute" in TOOL_SCHEMAS

    def test_validate_tool_call_accepts(self):
        from config.agent_tools import validate_tool_call
        assert validate_tool_call(
            "code_execute",
            {"code": "1+1", "description": "test"},
        )

    def test_validate_tool_call_rejects_missing_required(self):
        from config.agent_tools import validate_tool_call
        assert not validate_tool_call(
            "code_execute",
            {"code": "1+1"},  # missing description
        )

    def test_code_execute_in_tool_schemas(self):
        """code_execute schema registered with required fields"""
        from config.agent_tools import TOOL_SCHEMAS
        schema = TOOL_SCHEMAS["code_execute"]
        assert "code" in schema["required"]
        assert "description" in schema["required"]


class TestConfigSettings:
    """core/config.py 沙盒配置测试"""

    def test_sandbox_defaults(self):
        from core.config import Settings
        # 验证默认值（不加载 .env）
        fields = Settings.model_fields
        assert "sandbox_enabled" in fields
        assert "sandbox_timeout" in fields
        assert "sandbox_max_result_chars" in fields
        assert "sandbox_api_concurrency" in fields
        assert "sandbox_max_pages" in fields

    def test_sandbox_default_values(self):
        from core.config import Settings
        defaults = {
            name: field.default
            for name, field in Settings.model_fields.items()
            if name.startswith("sandbox_")
        }
        assert defaults["sandbox_enabled"] is True
        assert defaults["sandbox_timeout"] == 120.0
        assert defaults["sandbox_max_result_chars"] == 50000
        assert defaults["sandbox_api_concurrency"] == 10
        assert defaults["sandbox_max_pages"] == 200

    def test_context_tool_keep_turns_default(self):
        """keep_turns 默认值为 10（安全网兜底，主力归档靠 token 预算）"""
        from core.config import Settings
        assert Settings.model_fields["context_tool_keep_turns"].default == 10


class TestToolExecutorRegistration:
    """tool_executor.py handler 注册测试"""

    def test_code_execute_handler_registered(self):
        from services.tool_executor import ToolExecutor
        mock_db = MagicMock()
        executor = ToolExecutor(mock_db, "user1", "conv1")
        assert "code_execute" in executor._handlers

    def test_fetch_all_pages_registered_for_org(self):
        """企业用户注册 fetch_all_pages"""
        from services.tool_executor import ToolExecutor
        mock_db = MagicMock()
        executor = ToolExecutor(mock_db, "user1", "conv1", org_id="org1")
        assert "fetch_all_pages" in executor._handlers

    def test_fetch_all_pages_not_for_guest(self):
        """散客不注册 fetch_all_pages"""
        from services.tool_executor import ToolExecutor
        mock_db = MagicMock()
        executor = ToolExecutor(mock_db, "user1", "conv1", org_id=None)
        assert "fetch_all_pages" not in executor._handlers


class TestFetchAllPagesExecution:
    """_fetch_all_pages 执行逻辑测试"""

    def _make_executor(self):
        from services.tool_executor import ToolExecutor
        return ToolExecutor(MagicMock(), "user1", "conv1", org_id="org1")

    @pytest.mark.asyncio
    async def test_missing_tool_param(self):
        """缺少 tool 参数返回错误"""
        executor = self._make_executor()
        result = await executor._fetch_all_pages({"action": "order_list"})
        assert result.is_failure

    @pytest.mark.asyncio
    async def test_missing_action_param(self):
        """缺少 action 参数返回错误"""
        executor = self._make_executor()
        result = await executor._fetch_all_pages({"tool": "erp_trade_query"})
        assert result.is_failure

    @pytest.mark.asyncio
    async def test_page_size_min_20(self):
        """page_size 最小值为 20"""
        executor = self._make_executor()
        mock_dispatcher = AsyncMock()
        mock_dispatcher.execute_raw.return_value = {"list": [], "total": 0}

        with patch.object(executor, "_get_erp_dispatcher", return_value=mock_dispatcher), \
             patch("core.config.get_settings") as mock_s:
            mock_s.return_value.sandbox_api_concurrency = 10
            mock_s.return_value.file_workspace_root = "/tmp/test_workspace"
            result = await executor._fetch_all_pages({
                "tool": "erp_trade_query", "action": "order_list",
                "page_size": 5,  # 小于20
            })
        # page_size 被强制为 20
        call_params = mock_dispatcher.execute_raw.call_args[0][2]
        assert call_params["page_size"] >= 20

    @pytest.mark.asyncio
    async def test_path_traversal_sanitized(self):
        """tool_name 包含 ../ 时路径安全"""
        executor = self._make_executor()
        mock_dispatcher = AsyncMock()
        mock_dispatcher.execute_raw.return_value = {
            "list": [{"id": 1}], "total": 1,
        }

        with patch.object(executor, "_get_erp_dispatcher", return_value=mock_dispatcher), \
             patch("core.config.get_settings") as mock_s:
            mock_s.return_value.sandbox_api_concurrency = 10
            mock_s.return_value.file_workspace_root = "/tmp/test_workspace"
            result = await executor._fetch_all_pages({
                "tool": "../../../etc", "action": "passwd",
            })
        # 文件名中不包含 ../
        assert "../" not in result.summary

    @pytest.mark.asyncio
    async def test_empty_result(self):
        """查询结果为空"""
        executor = self._make_executor()
        mock_dispatcher = AsyncMock()
        mock_dispatcher.execute_raw.return_value = {"list": [], "total": 0}

        with patch.object(executor, "_get_erp_dispatcher", return_value=mock_dispatcher), \
             patch("core.config.get_settings") as mock_s:
            mock_s.return_value.sandbox_api_concurrency = 10
            mock_s.return_value.file_workspace_root = "/tmp/test_workspace"
            result = await executor._fetch_all_pages({
                "tool": "erp_trade_query", "action": "order_list",
            })
        assert "为空" in result.summary


class TestFix1DuckDBDialectHints:
    """DuckDB 方言提示(新协议:极简 hint,只留陷阱型差异)"""

    def test_workspace_version_has_cast_hint(self):
        """新协议:ts::DATE 简写(替代 CAST AS DATE)"""
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=True)[0]["function"]["description"]
        assert "::DATE" in desc or "CAST" in desc, "必须明示 DATE 类型转换方式"

    def test_workspace_version_has_date_trunc(self):
        """DuckDB 日期分桶提示存在"""
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=True)[0]["function"]["description"]
        assert "DATE_TRUNC" in desc

    def test_workspace_version_has_full_duckdb_hints(self):
        """DuckDB 方言四要素必备:中文列名双引号 + 日期转换 + 拼接 + 日期分桶"""
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=True)[0]["function"]["description"]
        assert "中文列名" in desc or "双引号" in desc, "中文列名引号规则缺失"
        assert "::DATE" in desc, "日期转换语法缺失"
        assert "||" in desc, "字符串拼接语法缺失"
        assert "DATE_TRUNC" in desc, "日期分桶函数缺失"

    def test_base_version_has_cast_hint(self):
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=False)[0]["function"]["description"]
        assert "::DATE" in desc or "CAST" in desc

    def test_base_version_has_date_trunc_hint(self):
        """DuckDB 日期分桶提示存在(取代旧'不是 DATE()'字面警告)"""
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=False)[0]["function"]["description"]
        assert "DATE_TRUNC" in desc


class TestFix2ExcelExportPattern:
    """Excel 导出:引导用 df.to_excel + 明示 xlsxwriter 自动处理 NaN"""

    def test_workspace_version_uses_to_excel(self):
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=True)[0]["function"]["description"]
        assert "to_excel" in desc, "必须引导用 df.to_excel"

    def test_workspace_version_mentions_nan_handling(self):
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=True)[0]["function"]["description"]
        assert "NaN" in desc, "必须明示 to_excel 自动处理 NaN"

    def test_workspace_version_uses_xlsxwriter(self):
        """新协议:engine='xlsxwriter' 自动处理 NaN/Timestamp"""
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=True)[0]["function"]["description"]
        assert "xlsxwriter" in desc

    def test_base_version_uses_to_excel(self):
        from config.code_tools import build_code_tools
        desc = build_code_tools(include_workspace=False)[0]["function"]["description"]
        assert "to_excel" in desc
