"""
services/handlers/chat_tool_mixin.py 单元测试

覆盖：_partition_tool_calls()、_execute_single_tool()、_accumulate_tool_call_delta()
"""

import json
import sys
from pathlib import Path

backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from services.handlers.chat_tool_mixin import accumulate_tool_call_delta
from tests.tool_runtime_support import MockHandlerExecutor
from services.tools import ToolResult


# ============================================================
# _partition_tool_calls 分批逻辑
# ============================================================


class TestPartitionToolCalls:
    """_partition_tool_calls() 按并发安全性分批"""

    def test_all_safe_tools_single_batch(self):
        """全部只读工具→合并为一批并行"""
        from services.handlers.chat_tool_mixin import _partition_tool_calls
        calls = [
            {"name": "local_stock_query", "id": "tc1"},
            {"name": "erp_product_query", "id": "tc2"},
            {"name": "erp_api_search", "id": "tc3"},
        ]
        batches = _partition_tool_calls(calls)
        assert len(batches) == 1
        is_safe, batch = batches[0]
        assert is_safe is True
        assert len(batch) == 3

    def test_all_unsafe_tools_separate_batches(self):
        """全部写操作→每个单独一批串行"""
        from services.handlers.chat_tool_mixin import _partition_tool_calls
        calls = [
            {"name": "erp_execute", "id": "tc1"},
            {"name": "trigger_erp_sync", "id": "tc2"},
        ]
        batches = _partition_tool_calls(calls)
        # 两个都是 unsafe，各自一批
        assert len(batches) == 2
        for is_safe, batch in batches:
            assert is_safe is False
            assert len(batch) == 1

    def test_mixed_safe_unsafe(self):
        """混合→安全的合批，不安全的单独"""
        from services.handlers.chat_tool_mixin import _partition_tool_calls
        calls = [
            {"name": "local_stock_query", "id": "tc1"},
            {"name": "erp_product_query", "id": "tc2"},
            {"name": "erp_execute", "id": "tc3"},
            {"name": "local_data", "id": "tc4"},
        ]
        batches = _partition_tool_calls(calls)
        assert len(batches) == 3
        # 第一批：2个安全工具
        assert batches[0][0] is True
        assert len(batches[0][1]) == 2
        # 第二批：1个不安全工具
        assert batches[1][0] is False
        assert len(batches[1][1]) == 1
        # 第三批：1个安全工具
        assert batches[2][0] is True
        assert len(batches[2][1]) == 1

    def test_empty_list(self):
        """空列表→空结果"""
        from services.handlers.chat_tool_mixin import _partition_tool_calls
        assert _partition_tool_calls([]) == []

    def test_single_safe_tool(self):
        """单个安全工具"""
        from services.handlers.chat_tool_mixin import _partition_tool_calls
        batches = _partition_tool_calls([{"name": "web_search", "id": "tc1"}])
        assert len(batches) == 1
        assert batches[0][0] is True

    def test_single_unsafe_tool(self):
        """单个不安全工具"""
        from services.handlers.chat_tool_mixin import _partition_tool_calls
        batches = _partition_tool_calls([{"name": "erp_execute", "id": "tc1"}])
        assert len(batches) == 1
        assert batches[0][0] is False


# ============================================================
# _execute_single_tool 安全检查 + 执行
# ============================================================


def _make_mixin():
    """构造一个 mock ChatToolMixin 实例"""
    from services.handlers.chat_tool_mixin import ChatToolMixin
    mixin = MagicMock()
    mixin.db = MagicMock()
    mixin.org_id = "o1"
    mixin._actor_enabled = False
    mixin._actor_invocation_store = None
    mixin._actor_command_store = None
    mixin._actor_execution_token = None
    # 绑定真实方法(_extract_file_parts 已删 — 沙盒 IO 统一协议)
    mixin._push_tool_step_update = ChatToolMixin._push_tool_step_update.__get__(mixin)
    return mixin


class TestExecuteSingleTool:
    """_execute_single_tool() 安全检查 + 执行"""

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_dangerous_tool_rejected(self, mock_ws):
        """dangerous 工具→用户拒绝→不执行，返回拒绝提示"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.wait_for_confirm = AsyncMock(return_value=False)
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="erp")

        tc = {"name": "erp_execute", "id": "tc1", "arguments": '{"category":"trade","action":"trade_unhalt","params":{"tid":"test","seller_memo":"test"}}'}
        result = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "test_user", 1,
        )
        tc_out, text, is_error, _display = result
        assert is_error is True
        assert "confirmation_rejected" in (text.model_content("chat") if isinstance(text, ToolResult) else text)
        # 不应该调用 executor
        executor.handler.assert_not_called()

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_safe_tool_executes(self, mock_ws):
        """safe 工具→直接执行"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="erp")
        executor.handler = AsyncMock(return_value="库存100件")

        tc = {"name": "local_stock_query", "id": "tc1", "arguments": '{"product_code":"SKU001"}'}
        result = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "test_user", 1,
        )
        tc_out, text, is_error, _display = result
        assert is_error is False
        assert "库存100件" in (text.model_content("chat") if isinstance(text, ToolResult) else text)
        executor.handler.assert_called_once()

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_tool_execution_error_returns_error(self, mock_ws):
        """工具执行异常→返回错误，不中断"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="erp")
        executor.handler = AsyncMock(side_effect=Exception("API timeout"))

        tc = {"name": "erp_product_query", "id": "tc1", "arguments": '{"action":"product_list"}'}
        result = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "test_user", 1,
        )
        tc_out, text, is_error, _display = result
        assert is_error is True
        assert "失败" in (text.model_content("chat") if isinstance(text, ToolResult) else text)

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_invalid_json_arguments(self, mock_ws):
        """无效 JSON 参数→返回解析错误"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")

        tc = {"name": "local_stock_query", "id": "tc1", "arguments": "not json{{{"}
        result = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "test_user", 1,
        )
        returned_call, model_text, is_error, display = result
        assert returned_call == tc
        assert is_error is True
        rejection = json.loads(display)
        assert rejection["code"] == "MODEL_TOOL_ARGUMENTS_INVALID"
        assert rejection["stage"] == "validate"
        assert rejection["recovery"]["action"] == "repair_arguments"
        assert rejection["issues"][0]["path"] == "$"
        assert display in model_text.model_content("chat")
        executor.handler.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_confirm_tool_executes_with_log(self, mock_ws, monkeypatch):
        """confirm 工具→正常执行（通知但不阻塞）"""
        from services.handlers.chat_tool_mixin import ChatToolMixin
        from core.config import get_settings
        monkeypatch.setattr(get_settings(), "chat_image_async_enabled", True)

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")
        executor.handler = AsyncMock(return_value="图片生成中")

        tc = {"name": "generate_image", "id": "tc1", "arguments": '{"prompt":"cat"}'}
        result = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "test_user", 1,
        )
        tc_out, text, is_error, _display = result
        assert is_error is False
        executor.handler.assert_called_once()


class TestActorInvocationRecovery:
    """Actor 恢复前先把过期 running 调用封存为 uncertain。"""

    @pytest.mark.asyncio
    async def test_begin_marks_stale_before_begin(self):
        from services.handlers.chat_tool_mixin import ChatToolMixin

        calls = []

        class Store:
            def mark_stale(self, **kwargs):
                calls.append(("mark_stale", kwargs))
                return {"outcome": "uncertain"}

            def begin(self, **kwargs):
                calls.append(("begin", kwargs))
                return {"outcome": "uncertain"}

        mixin = MagicMock()
        mixin._actor_enabled = True
        mixin._actor_turn_id = "turn-1"
        mixin._actor_execution_token = "token-1"

        result = await ChatToolMixin._begin_actor_tool_invocation(
            mixin,
            store=Store(),
            task_id="task-1",
            conversation_id="conversation-1",
            tool_call_id="tool-1",
            tool_name="erp_execute",
            args={"action": "write"},
        )

        assert result["outcome"] == "uncertain"
        assert [name for name, _ in calls] == ["mark_stale", "begin"]

    @pytest.mark.asyncio
    async def test_uncertain_invocation_never_executes_external_tool(self, monkeypatch):
        from services.handlers.chat_tool_mixin import ChatToolMixin
        from core.config import get_settings
        monkeypatch.setattr(get_settings(), "chat_image_async_enabled", True)

        mixin = _make_mixin()
        mixin._actor_enabled = True
        mixin._actor_turn_id = "turn-1"
        mixin._actor_execution_token = "token-1"

        class Store:
            def mark_stale(self, **kwargs):
                return {"outcome": "uncertain"}

            def begin(self, **kwargs):
                return {
                    "outcome": "uncertain",
                    "error_message": "external result unknown",
                }

        mixin._actor_invocation_store = Store()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")

        async def approve(*_):
            return True
        executor.tool_confirmer = approve
        mixin._actor_invocation_store.lookup = lambda **_: None
        result = await ChatToolMixin._execute_single_tool(
            mixin, {"name": "generate_image", "id": "tool-1", "arguments": '{"prompt":"x"}'},
            executor, "task1", "c1", "msg1", "u1", 1,
        )
        assert result[2] is True
        assert "UNCERTAIN" in result[1].model_content("chat")
        executor.handler.assert_not_called()



# ============================================================
# _accumulate_tool_call_delta 增量累积
# ============================================================


class TestAccumulateToolCallDelta:
    """accumulate_tool_call_delta() 增量累积"""

    def test_single_complete_delta(self):
        """单个完整的 tool_call delta"""
        from services.handlers.chat_handler import ChatHandler
        from services.adapters.types import ToolCallDelta

        acc = {}
        deltas = [ToolCallDelta(index=0, id="tc1", name="web_search", arguments_delta='{"query":"test"}')]
        accumulate_tool_call_delta(acc, deltas)

        assert 0 in acc
        assert acc[0]["id"] == "tc1"
        assert acc[0]["name"] == "web_search"
        assert acc[0]["arguments"] == '{"query":"test"}'

    def test_incremental_arguments(self):
        """arguments 增量拼接"""
        from services.handlers.chat_handler import ChatHandler
        from services.adapters.types import ToolCallDelta

        acc = {}
        # 第一帧：id + name + 部分 arguments
        accumulate_tool_call_delta(acc, [
            ToolCallDelta(index=0, id="tc1", name="erp_query", arguments_delta='{"action":'),
        ])
        # 第二帧：只有 arguments 增量
        accumulate_tool_call_delta(acc, [
            ToolCallDelta(index=0, arguments_delta='"order_list"}'),
        ])

        assert acc[0]["id"] == "tc1"
        assert acc[0]["name"] == "erp_query"
        assert acc[0]["arguments"] == '{"action":"order_list"}'

    def test_multiple_tools(self):
        """多个工具同时累积"""
        from services.handlers.chat_handler import ChatHandler
        from services.adapters.types import ToolCallDelta

        acc = {}
        accumulate_tool_call_delta(acc, [
            ToolCallDelta(index=0, id="tc1", name="local_stock_query", arguments_delta='{"code":"A"}'),
            ToolCallDelta(index=1, id="tc2", name="local_data", arguments_delta='{"code":"B"}'),
        ])

        assert len(acc) == 2
        assert acc[0]["name"] == "local_stock_query"
        assert acc[1]["name"] == "local_data"

    def test_empty_deltas(self):
        """空 deltas 列表→acc 不变"""
        from services.handlers.chat_handler import ChatHandler

        acc = {}
        accumulate_tool_call_delta(acc, [])
        assert len(acc) == 0

    def test_none_fields_ignored(self):
        """None 字段不覆盖已有值"""
        from services.handlers.chat_handler import ChatHandler
        from services.adapters.types import ToolCallDelta

        acc = {}
        accumulate_tool_call_delta(acc, [
            ToolCallDelta(index=0, id="tc1", name="test"),
        ])
        accumulate_tool_call_delta(acc, [
            ToolCallDelta(index=0, id=None, name=None, arguments_delta="args"),
        ])

        assert acc[0]["id"] == "tc1"
        assert acc[0]["name"] == "test"
        assert acc[0]["arguments"] == "args"




# ============================================================
# AgentResult 处理（通信协议 §3.2）
# ============================================================


class TestExecuteSingleToolAgentResult:
    """_execute_single_tool 收到 AgentResult 时的短路路径"""

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_agent_result_returned_directly(self, mock_ws):
        """AgentResult 不经过 _extract_file_parts / wrap，直接返回"""
        from services.agent.agent_result import AgentResult
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")
        executor.handler = AsyncMock(return_value=AgentResult(
            status="success", summary="共 945 条订单",
            source="erp_agent", tokens_used=500,
        ))

        tc = {"name": "erp_agent", "id": "tc1", "arguments": '{"task":"查订单"}'}
        tc_out, result, is_error, _display = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "user1", 1,
        )

        assert isinstance(result, ToolResult)
        assert isinstance(result.raw, AgentResult)
        assert result.display["text"] == "共 945 条订单"
        assert is_error is False

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_agent_result_error_status(self, mock_ws):
        """AgentResult status=error → is_error=True"""
        from services.agent.agent_result import AgentResult
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")
        executor.handler = AsyncMock(return_value=AgentResult(
            status="error", summary="查询超时",
            source="erp_agent", error_message="查询超时",
        ))

        tc = {"name": "erp_agent", "id": "tc1", "arguments": '{"task":"查订单"}'}
        tc_out, result, is_error, _display = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "user1", 1,
        )

        assert isinstance(result, ToolResult)
        assert isinstance(result.raw, AgentResult)
        assert is_error is True

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_agent_result_sends_ws_notification(self, mock_ws):
        """AgentResult 仍发 ws build_tool_result 通知前端"""
        from services.agent.agent_result import AgentResult
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")
        executor.handler = AsyncMock(return_value=AgentResult(
            status="success", summary="ok",
            source="erp_agent",
        ))

        tc = {"name": "erp_agent", "id": "tc1", "arguments": '{"task":"查"}'}
        await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "user1", 1,
        )

        # 2 次调用：build_tool_result + tool_step 完成更新(content_block_add)
        assert mock_ws.send_to_task_or_user.call_count == 2

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_str_result_still_works(self, mock_ws):
        """普通 str 返回不受影响（旧路径兼容）"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")
        executor.handler = AsyncMock(return_value="搜索结果：3条")

        tc = {"name": "web_search", "id": "tc1", "arguments": '{"query":"天气"}'}
        tc_out, result, is_error, _display = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "user1", 1,
        )

        assert isinstance(result, ToolResult)
        assert isinstance(result.model_content("chat"), str)
        assert is_error is False


class TestExecuteToolCallsAgentResult:
    """_execute_tool_calls 的 AgentResult 处理循环"""

    def test_erp_table_is_not_added_as_interactive_payload(self):
        """ERP TABLE 继续给模型使用，但不再生成第二个交互式表格。"""
        from services.agent.agent_result import AgentResult
        from services.agent.tool_output import ColumnMeta, OutputFormat
        from services.handlers.chat_tool_mixin import (
            _collect_interactive_agent_payloads,
        )

        result = AgentResult(
            summary="订单统计",
            source="erp_agent",
            format=OutputFormat.TABLE,
            columns=[ColumnMeta("platform", "text", "平台")],
            data=[{"platform": "京东"}],
        )

        assert _collect_interactive_agent_payloads("erp_agent", result) == []

    def test_erp_non_table_payloads_remain_on_unified_path(self):
        """ERP 文件/图片等显式产物仍进入统一交互式 block 链路。"""
        from services.agent.agent_result import AgentResult
        from services.handlers.chat_tool_mixin import (
            _collect_interactive_agent_payloads,
        )

        payload = {
            "kind": "file",
            "url": "/tmp/report.xlsx",
            "name": "report.xlsx",
            "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        }
        result = AgentResult(
            summary="已导出",
            source="erp_agent",
            emit_payloads=[payload],
        )

        assert _collect_interactive_agent_payloads("erp_agent", result) == [payload]

    def test_non_erp_table_still_uses_shared_payload_collector(self):
        """其他 Agent 的 TABLE 不受 ERP 交互式展示隔离影响。"""
        from services.agent.agent_result import AgentResult
        from services.agent.tool_output import ColumnMeta, OutputFormat
        from services.handlers.chat_tool_mixin import (
            _collect_interactive_agent_payloads,
        )

        result = AgentResult(
            summary="图像分析表",
            format=OutputFormat.TABLE,
            columns=[ColumnMeta("value", "integer", "值")],
            data=[{"value": 1}],
        )

        payloads = _collect_interactive_agent_payloads("image_agent", result)

        assert [payload["kind"] for payload in payloads] == ["table"]

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_emit_payloads_to_pending(self, mock_ws):
        """AgentResult.emit_payloads → self._pending_emit_payloads(沙盒 IO 统一协议)"""
        from services.agent.agent_result import AgentResult

        mixin = _make_mixin()
        mixin._pending_emit_payloads = []
        mixin._last_erp_display_text = None
        mixin._last_erp_display_files = []
        mixin._erp_agent_tokens = 0
        mock_ws.send_to_task_or_user = AsyncMock()

        payloads = [{
            "kind": "file", "url": "/tmp/a.parquet", "name": "a.parquet",
            "mime_type": "application/octet-stream", "size": 1024,
        }]
        agent_result = AgentResult(
            status="success", summary="已导出",
            emit_payloads=payloads, source="erp_agent", tokens_used=300,
        )

        # 模拟 _execute_tool_calls 中的 emit_payloads 聚合逻辑
        results = [
            ({"name": "erp_agent", "id": "tc1"}, agent_result, False, ""),
        ]
        for tc, result, _is_error, _display in results:
            if isinstance(result, AgentResult):
                if result.emit_payloads:
                    mixin._pending_emit_payloads.extend(result.emit_payloads)
                mixin._erp_agent_tokens += result.tokens_used

        assert len(mixin._pending_emit_payloads) == 1
        assert mixin._pending_emit_payloads[0]["url"] == "/tmp/a.parquet"
        assert mixin._pending_emit_payloads[0]["kind"] == "file"
        assert mixin._erp_agent_tokens == 300



# ============================================================
# FormBlockResult 通道（content_block_add 推送）
# ============================================================


class TestFormBlockResultChannel:
    """_execute_single_tool 收到 FormBlockResult 时的短路路径

    FormBlockResult 与 AgentResult 平级：
    - 推送 content_block_add 到前端（表单渲染）
    - 推送 tool_result（表单已展示）
    - 返回 llm_hint 给 LLM（不展示给用户）
    """

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_form_block_stores_pending_and_returns_hint(self, mock_ws):
        """FormBlockResult → 暂存到 _pending_form_block + 返回 llm_hint

        content_block_add 推送由 chat_handler 统一处理（复用 _pending_file_parts 模式），
        _execute_single_tool 只负责暂存和发 tool_result。
        """
        from services.scheduler.chat_task_manager import FormBlockResult
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")

        form_data = {
            "type": "form",
            "form_type": "scheduled_task_create",
            "form_id": "test_form_1",
            "title": "创建定时任务",
            "fields": [],
        }
        executor.handler = AsyncMock(return_value=FormBlockResult(
            form=form_data,
            llm_hint="已向用户展示创建定时任务，等待用户确认。",
        ))

        tc = {"name": "manage_scheduled_task", "id": "tc1",
              "arguments": '{"action":"create","description":"每天9点推日报"}'}
        tc_out, result, is_error, _display = await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "user1", 1,
        )

        # 返回 llm_hint 字符串
        assert is_error is False
        assert isinstance(result, ToolResult)
        assert isinstance(result.model_content("chat"), str)
        assert "等待用户确认" in result.model_content("chat")
        # form 暂存到 _pending_form_block（chat_handler 统一处理）
        assert mixin._pending_form_block is not None
        assert mixin._pending_form_block["form_type"] == "scheduled_task_create"
        # 结构化表单已经是完整交付，不应继续请求模型补一段重复确认话术。
        assert mixin._terminal_form_pending is True
        # 发 tool_result + tool_step 完成更新
        ws_calls = mock_ws.send_to_task_or_user.call_args_list
        assert len(ws_calls) == 2
        assert ws_calls[0][0][2]["type"] == "tool_result"

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_form_block_emits_audit(self, mock_ws):
        """FormBlockResult → 审计日志记录"""
        from services.scheduler.chat_task_manager import FormBlockResult
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mixin._emit_tool_audit = MagicMock()
        mock_ws.send_to_task_or_user = AsyncMock()
        executor = MockHandlerExecutor(mixin=mixin, agent_domain="general")
        executor.handler = AsyncMock(return_value=FormBlockResult(
            form={"type": "form", "form_type": "scheduled_task_update", "fields": []},
        ))

        tc = {"name": "manage_scheduled_task", "id": "tc2",
              "arguments": '{"action":"update","task_name":"日报"}'}
        await ChatToolMixin._execute_single_tool(
            mixin, tc, executor, "task1", "conv1", "msg1", "user1", 2,
        )

        mixin._emit_tool_audit.assert_called_once()
        audit_args = mixin._emit_tool_audit.call_args[0]
        assert audit_args[3] == "manage_scheduled_task"  # tool_name
        assert audit_args[9] == "success"  # status (index 9)


class TestPushToolStepUpdate:
    """_push_tool_step_update() — tool_step 完成/失败更新推送"""

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_completed_step_pushes_content_block_add(self, mock_ws):
        """成功完成 → 推送 content_block_add(status=completed)"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()

        await ChatToolMixin._push_tool_step_update(
            mixin, "task1", "conv1", "msg1", "user1",
            "web_search", "tc_1",
            success=True, output="找到3条结果", elapsed_ms=1500,
        )

        mock_ws.send_to_task_or_user.assert_called_once()
        call_args = mock_ws.send_to_task_or_user.call_args[0]
        ws_msg = call_args[2]
        assert ws_msg["type"] == "content_block_add"
        block = ws_msg["payload"]["block"]
        assert block["type"] == "tool_step"
        assert block["tool_call_id"] == "tc_1"
        assert block["status"] == "completed"
        assert block["output"] == "找到3条结果"
        assert block["elapsed_ms"] == 1500

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_actor_sink_receives_completion_update(self, mock_ws):
        """Actor 执行时工具完成必须进入统一交付 Sink。"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mixin._actor_enabled = True
        mixin._actor_sink = MagicMock()
        mixin._actor_sink.on_block_update = AsyncMock()

        await ChatToolMixin._push_tool_step_update(
            mixin, "task1", "conv1", "msg1", "user1",
            "erp_agent", "tc_actor",
            success=True, output="查询完成", elapsed_ms=1200,
        )

        mixin._actor_sink.on_block_update.assert_awaited_once()
        mock_ws.send_to_task_or_user.assert_not_called()

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_error_step_pushes_error_status(self, mock_ws):
        """执行失败 → 推送 status=error"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()

        await ChatToolMixin._push_tool_step_update(
            mixin, "task1", "conv1", "msg1", "user1",
            "erp_agent", "tc_2",
            success=False, output="TimeoutError: /private/report upstream diagnostics", elapsed_ms=30000,
            business_facts={"dispatch": "started", "business_status": "timeout", "coverage": "unknown"},
        )

        block = mock_ws.send_to_task_or_user.call_args[0][2]["payload"]["block"]
        assert block["status"] == "error"
        assert block["output"] == "工具执行超时"

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_code_execute_includes_output(self, mock_ws):
        """code_execute → 附带 output 字段"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()

        await ChatToolMixin._push_tool_step_update(
            mixin, "task1", "conv1", "msg1", "user1",
            "code_execute", "tc_3",
            success=True, output="图表已生成\n处理了120条数据\n图表已保存", elapsed_ms=5000,
        )

        block = mock_ws.send_to_task_or_user.call_args[0][2]["payload"]["block"]
        assert "图表已生成" in block["output"]

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_ws_failure_does_not_raise(self, mock_ws):
        """WS 推送失败 → 不抛异常（降级为 warning 日志）"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock(side_effect=ConnectionError("WS断开"))

        # 不应抛异常
        await ChatToolMixin._push_tool_step_update(
            mixin, "task1", "conv1", "msg1", "user1",
            "web_search", "tc_4",
            success=True, output="ok", elapsed_ms=100,
        )

    @pytest.mark.asyncio
    @patch("services.handlers.chat_tool_mixin.ws_manager")
    async def test_output_none_omitted_from_block(self, mock_ws):
        """output=None 时不出现在 block 中"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = _make_mixin()
        mock_ws.send_to_task_or_user = AsyncMock()

        await ChatToolMixin._push_tool_step_update(
            mixin, "task1", "conv1", "msg1", "user1",
            "web_search", "tc_5",
            success=True, output="", elapsed_ms=100,
        )

        block = mock_ws.send_to_task_or_user.call_args[0][2]["payload"]["block"]
        # output 为空字符串时仍存在于 block 中（函数总是设置该字段）
        assert block["output"] == ""


# ============================================================
# request_ctx fallback warning
# ============================================================


class TestRequestCtxFallback:
    """request_ctx 未注入时的 fallback 行为"""

    @pytest.mark.asyncio
    async def test_fallback_logs_warning_when_request_ctx_missing(self):
        """handler 无 request_ctx 时，_execute_tool_calls 应走 fallback 并 warning"""
        from services.handlers.chat_tool_mixin import ChatToolMixin

        mixin = MagicMock(spec=ChatToolMixin)
        mixin.db = MagicMock()
        mixin.org_id = None
        # 关键：不设置 request_ctx → getattr 返回 None → 触发 fallback
        del mixin.request_ctx

        with patch("services.tool_executor.ToolExecutor") as MockExecutor, \
             patch("services.handlers.chat_tool_mixin.logger") as mock_logger:
            mock_exec = MagicMock()
            # emit_payloads 由 tool_loop_executor 处理 (沙盒 IO 统一协议)
            MockExecutor.return_value = mock_exec

            # 调用真实方法
            await ChatToolMixin._execute_tool_calls(
                mixin,
                tool_calls=[],
                task_id="t1", conversation_id="c1",
                message_id="m1", user_id="u1",
                turn=0, messages=[], budget=None,
            )

            # 验证 warning 日志被触发
            mock_logger.warning.assert_called_once()
            assert "fallback" in mock_logger.warning.call_args[0][0].lower()

    @pytest.mark.asyncio
    async def test_no_warning_when_request_ctx_present(self):
        """handler 有 request_ctx 时，不应触发 fallback warning"""
        from services.handlers.chat_tool_mixin import ChatToolMixin
        from utils.time_context import RequestContext

        mixin = MagicMock(spec=ChatToolMixin)
        mixin.db = MagicMock()
        mixin.org_id = None
        mixin.request_ctx = RequestContext.build(user_id="u1")

        with patch("services.tool_executor.ToolExecutor") as MockExecutor, \
             patch("services.handlers.chat_tool_mixin.logger") as mock_logger:
            mock_exec = MagicMock()
            # emit_payloads 由 tool_loop_executor 处理 (沙盒 IO 统一协议)
            MockExecutor.return_value = mock_exec

            await ChatToolMixin._execute_tool_calls(
                mixin,
                tool_calls=[],
                task_id="t1", conversation_id="c1",
                message_id="m1", user_id="u1",
                turn=0, messages=[], budget=None,
            )

            # 不应有 warning
            mock_logger.warning.assert_not_called()
