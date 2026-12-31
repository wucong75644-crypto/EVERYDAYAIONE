"""
ToolExecutor 单元测试

覆盖：execute 分发、web_search、get_conversation_context、
      search_knowledge、ERP 工具（query_erp_*）

注意：tool_executor.py 使用函数内延迟导入，patch 路径需指向原始模块。
"""

import sys
from pathlib import Path

backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.tool_executor import ToolExecutor
from tests.tool_runtime_support import IdentityDB


# ============================================================
# Helpers
# ============================================================


def _make_executor(org_id: str | None = "org-test") -> ToolExecutor:
    return ToolExecutor(db=IdentityDB("u1", org_id), user_id="u1", conversation_id="c1", org_id=org_id, agent_domain="erp")


# ============================================================
# TestExecuteDispatch
# ============================================================


class TestExecuteDispatch:

    @pytest.mark.asyncio
    async def test_unknown_tool_raises(self):
        """未知工具→ValueError"""
        exe = _make_executor()
        with pytest.raises(ValueError, match="Unknown sync tool"):
            await exe.execute("not_exist", {})

    @pytest.mark.asyncio
    async def test_dispatches_to_handler(self):
        """已注册工具→调用对应 handler"""
        exe = _make_executor()
        exe.agent_domain = "general"
        exe._handlers["web_search"] = AsyncMock(return_value="result")
        result = await exe.execute("web_search", {"search_query": "test"})
        assert result == "result"

    @pytest.mark.asyncio
    async def test_confirmed_policy_blocks_tool_outside_scope(self):
        exe = ToolExecutor(
            db=MagicMock(), user_id="u1", conversation_id="c1", org_id="org1",
            allowed_tool_names={"erp_agent"},
        )
        with pytest.raises(PermissionError, match="outside_authorized_scope"):
            await exe.execute("web_search", {"query": "x"})

    @pytest.mark.asyncio
    async def test_preflight_blocks_business_write_even_if_in_scope(self):
        exe = ToolExecutor(
            db=MagicMock(), user_id="u1", conversation_id="c1", org_id="org1",
            allowed_tool_names={"erp_execute"}, execution_mode="preflight", agent_domain="erp",
        )
        with pytest.raises(PermissionError, match="execution_mode_forbidden"):
            await exe.execute("erp_execute", {})


# ============================================================
# TestWebSearch
# ============================================================


# ============================================================
# TestGetConversationContext
# ============================================================


class TestGetConversationContext:

    @pytest.mark.asyncio
    @patch("services.message_service.MessageService")
    async def test_empty_messages(self, MockService):
        """无消息→返回提示"""
        mock_svc = AsyncMock()
        mock_svc.get_messages.return_value = {"messages": []}
        MockService.return_value = mock_svc

        exe = _make_executor()
        result = await exe._get_conversation_context({"limit": 10})
        assert "暂无历史消息" in result

    @pytest.mark.asyncio
    @patch("services.message_service.MessageService")
    async def test_text_messages_formatted(self, MockService):
        """文本消息→格式化为 [role] text"""
        mock_svc = AsyncMock()
        mock_svc.get_messages.return_value = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "你好"}],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "你好！"}],
                },
            ],
        }
        MockService.return_value = mock_svc

        exe = _make_executor()
        result = await exe._get_conversation_context({"limit": 10})
        assert "[user]" in result
        assert "[assistant]" in result
        assert "你好" in result

    @pytest.mark.asyncio
    @patch("services.message_service.MessageService")
    async def test_messages_with_images(self, MockService):
        """含图片消息→格式化包含图片 URL"""
        mock_svc = AsyncMock()
        mock_svc.get_messages.return_value = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "看这张图"},
                        {"type": "image", "url": "https://img.com/a.jpg"},
                    ],
                },
            ],
        }
        MockService.return_value = mock_svc

        exe = _make_executor()
        result = await exe._get_conversation_context({})
        assert "img.com/a.jpg" in result
        assert "[图片:" in result

    @pytest.mark.asyncio
    @patch("services.message_service.MessageService")
    async def test_limit_capped_at_20(self, MockService):
        """limit 超过 20→cap 到 20"""
        mock_svc = AsyncMock()
        mock_svc.get_messages.return_value = {"messages": []}
        MockService.return_value = mock_svc

        exe = _make_executor()
        await exe._get_conversation_context({"limit": 50})
        call_kwargs = mock_svc.get_messages.call_args
        assert call_kwargs.kwargs.get("limit") == 20

    @pytest.mark.asyncio
    @patch("services.message_service.MessageService")
    async def test_default_limit_is_10(self, MockService):
        """无 limit 参数→默认 10"""
        mock_svc = AsyncMock()
        mock_svc.get_messages.return_value = {"messages": []}
        MockService.return_value = mock_svc

        exe = _make_executor()
        await exe._get_conversation_context({})
        call_kwargs = mock_svc.get_messages.call_args
        assert call_kwargs.kwargs.get("limit") == 10

    @pytest.mark.asyncio
    @patch("services.message_service.MessageService")
    async def test_image_without_url_skipped(self, MockService):
        """image 无 url→不出现在结果中"""
        mock_svc = AsyncMock()
        mock_svc.get_messages.return_value = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "test"},
                        {"type": "image", "url": ""},
                    ],
                },
            ],
        }
        MockService.return_value = mock_svc

        exe = _make_executor()
        result = await exe._get_conversation_context({})
        assert "[图片:" not in result


# ============================================================
# TestSearchKnowledge
# ============================================================


class TestSearchKnowledge:

    @pytest.mark.asyncio
    async def test_empty_query(self):
        """空 query→返回提示"""
        exe = _make_executor()
        result = await exe._search_knowledge({"query": ""})
        assert "不能为空" in result

    @pytest.mark.asyncio
    async def test_missing_query(self):
        """无 query 键→返回提示"""
        exe = _make_executor()
        result = await exe._search_knowledge({})
        assert "不能为空" in result

    @pytest.mark.asyncio
    @patch(
        "services.knowledge_service.search_relevant",
        new_callable=AsyncMock,
    )
    async def test_search_with_results(self, mock_search):
        """有结果→格式化返回"""
        mock_search.return_value = [
            {"title": "模型A", "content": "表现很好"},
            {"title": "模型B", "content": "偶尔超时"},
        ]
        exe = _make_executor()
        result = await exe._search_knowledge({"query": "模型表现"})
        assert "模型A" in result
        assert "表现很好" in result
        assert "模型B" in result

    @pytest.mark.asyncio
    @patch(
        "services.knowledge_service.search_relevant",
        new_callable=AsyncMock,
    )
    async def test_search_no_results(self, mock_search):
        """无结果→返回未找到提示"""
        mock_search.return_value = []
        exe = _make_executor()
        result = await exe._search_knowledge({"query": "不存在"})
        assert "未找到" in result


# ============================================================
# TestERPTools — ERP 工具统一测试
# ============================================================


class TestERPTools:

    @pytest.fixture(autouse=True)
    def mock_config_resolver(self):
        """所有 ERP API 测试自动 mock OrgConfigResolver，返回假凭证"""
        with patch("services.org.config_resolver.OrgConfigResolver") as MockResolver:
            mock_instance = MagicMock()
            mock_instance.get_erp_credentials.return_value = {
                "kuaimai_app_key": "test_key",
                "kuaimai_app_secret": "test_secret",
                "kuaimai_access_token": "test_token",
                "kuaimai_refresh_token": "test_refresh",
            }
            MockResolver.return_value = mock_instance
            yield

    @pytest.mark.asyncio
    async def test_step1_returns_param_doc(self):
        """两步调用 Step 1：无 params 时返回参数文档（纯本地）"""
        exe = _make_executor()
        result = await exe._erp_dispatch(
            "erp_trade_query", {"action": "order_list"},
        )
        assert "order_list" in result
        assert "参数" in result
        assert "order_id" in result

    @pytest.mark.asyncio
    async def test_erp_not_configured(self):
        """企业 ERP 未配置→返回友好提示"""
        with patch("services.org.config_resolver.OrgConfigResolver") as MockRes:
            mock_inst = MagicMock()
            mock_inst.get_erp_credentials.side_effect = ValueError(
                "企业 ERP 未配置 kuaimai_app_key，请联系管理员"
            )
            MockRes.return_value = mock_inst

            exe = _make_executor()
            result = await exe._erp_dispatch(
                "erp_trade_query",
                {"action": "order_list", "params": {"order_id": "123"}},
            )
            assert "未配置" in result

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_trade_query_success(self, MockClient, MockDispatcher):
        """交易查询成功→返回结果（两步调用 Step 2）"""
        from services.agent.tool_output import ToolOutput
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.return_value = ToolOutput(summary="订单数据", source="erp")
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        exe = _make_executor()
        result = await exe._erp_dispatch("erp_trade_query", {
            "action": "order_list",
            "params": {
                "start_date": "2026-03-01",
                "end_date": "2026-03-10",
            },
        })
        assert result.summary.startswith("订单数据")
        mock_disp.execute.assert_called_once_with(
            "erp_trade_query", "order_list",
            {"start_date": "2026-03-01", "end_date": "2026-03-10"},
        )

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_trade_query_exception(self, MockClient, MockDispatcher):
        """交易查询异常→返回错误提示"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.side_effect = Exception("API timeout")
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        exe = _make_executor()
        result = await exe._erp_dispatch(
            "erp_trade_query",
            {"action": "order_list", "params": {"order_id": "123"}},
        )
        assert "失败" in result

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_product_query_success(self, MockClient, MockDispatcher):
        """商品查询成功→返回结果"""
        from services.agent.tool_output import ToolOutput
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.return_value = ToolOutput(summary="商品列表", source="erp")
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        exe = _make_executor()
        result = await exe._erp_dispatch("erp_product_query", {
            "action": "product_list",
            "params": {"keyword": "手机壳"},
            "page": 1,
        })
        assert result.summary.startswith("商品列表")

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_product_query_exception(self, MockClient, MockDispatcher):
        """商品查询异常→返回错误提示"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.side_effect = Exception("网络异常")
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        exe = _make_executor()
        result = await exe._erp_dispatch(
            "erp_product_query",
            {"action": "product_list", "params": {"keyword": "测试"}},
        )
        assert "失败" in result

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_product_stock_query(self, MockClient, MockDispatcher):
        """库存查询走 erp_product_query（两步调用 Step 2）"""
        from services.agent.tool_output import ToolOutput
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.return_value = ToolOutput(summary="库存数据", source="erp")
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        exe = _make_executor()
        result = await exe._erp_dispatch("erp_product_query", {
            "action": "stock_status",
            "params": {"outer_id": "SKU001"},
        })
        assert result.summary.startswith("库存数据")
        mock_disp.execute.assert_called_once_with(
            "erp_product_query", "stock_status", {"outer_id": "SKU001"},
        )

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_missing_action(self, MockClient, MockDispatcher):
        """缺少 action 参数→返回提示"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        exe = _make_executor()
        result = await exe._erp_dispatch("erp_trade_query", {})
        assert "action" in result

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_erp_execute_write(self, MockClient, MockDispatcher):
        """erp_execute 写操作→通过 category 路由"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.return_value = "操作成功"
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        # Redis 可用时正常执行
        mock_redis = AsyncMock()
        mock_redis.get = AsyncMock(return_value=None)  # 未执行过
        mock_redis.set = AsyncMock()
        with patch(
            "core.redis.get_redis",
            new_callable=AsyncMock, return_value=mock_redis,
        ), patch(
            "core.redis.RedisClient.acquire_lock",
            new_callable=AsyncMock, return_value="lock_token_123",
        ), patch(
            "core.redis.RedisClient.release_lock",
            new_callable=AsyncMock,
        ):
            exe = _make_executor()
            result = await exe._erp_dispatch("erp_execute", {
                "category": "trade",
                "action": "order_cancel",
                "params": {"order_id": "T123"},
            })
            assert result == "操作成功"
            mock_disp.execute.assert_called_once_with(
                "erp_trade_query", "order_cancel", {"order_id": "T123"},
            )

    @pytest.mark.asyncio
    @patch("core.redis.get_redis", new_callable=AsyncMock)
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_erp_execute_idempotency_blocks_duplicate(
        self, MockClient, MockDispatcher, mock_get_redis,
    ):
        """B5: 10分钟内相同写操作被拦截"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.return_value = "操作成功"
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        # Redis 返回 "1" 表示已执行过
        mock_redis = AsyncMock()
        mock_redis.get.return_value = "1"
        mock_get_redis.return_value = mock_redis

        exe = _make_executor()
        result = await exe._erp_dispatch("erp_execute", {
            "category": "trade",
            "action": "order_cancel",
            "params": {"order_id": "T123"},
        })
        assert "已执行过" in result
        # dispatcher 不应被调用
        mock_disp.execute.assert_not_called()

    @pytest.mark.asyncio
    @patch("core.redis.get_redis", new_callable=AsyncMock)
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_erp_execute_idempotency_blocks_concurrent(
        self, MockClient, MockDispatcher, mock_get_redis,
    ):
        """B5: 相同操作正在执行中被拦截"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        # Redis: 未完成但锁被占
        mock_redis = AsyncMock()
        mock_redis.get.return_value = None  # 未完成
        mock_get_redis.return_value = mock_redis

        with patch("core.redis.RedisClient.acquire_lock", new_callable=AsyncMock, return_value=None):
            exe = _make_executor()
            result = await exe._erp_dispatch("erp_execute", {
                "category": "trade",
                "action": "order_cancel",
                "params": {"order_id": "T123"},
            })
        assert "正在执行中" in result
        mock_disp.execute.assert_not_called()

    @pytest.mark.asyncio
    @patch("core.redis.get_redis", new_callable=AsyncMock, return_value=None)
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_erp_execute_redis_unavailable_rejects_write(
        self, MockClient, MockDispatcher, mock_get_redis,
    ):
        """B5: Redis 不可用时拒绝写操作（幂等性无保障）"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        exe = _make_executor()
        result = await exe._erp_dispatch("erp_execute", {
            "category": "trade",
            "action": "order_cancel",
            "params": {"order_id": "T123"},
        })
        assert "缓存服务暂时不可用" in result
        assert "写操作已暂停" in result
        # 不应执行任何 API 调用
        mock_disp.execute.assert_not_called()

    @pytest.mark.asyncio
    @patch("core.redis.get_redis", new_callable=AsyncMock)
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_erp_execute_success_marks_result_key(
        self, MockClient, MockDispatcher, mock_get_redis,
    ):
        """B5: 执行成功后 Redis 写入完成标记"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.return_value = "操作成功"
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        mock_redis = AsyncMock()
        mock_redis.get.return_value = None  # 未执行过
        mock_get_redis.return_value = mock_redis

        with patch("core.redis.RedisClient.acquire_lock", new_callable=AsyncMock, return_value="token123"), \
             patch("core.redis.RedisClient.release_lock", new_callable=AsyncMock):
            exe = _make_executor()
            result = await exe._erp_dispatch("erp_execute", {
                "category": "trade", "action": "order_cancel",
                "params": {"order_id": "T123"},
            })

        assert result == "操作成功"
        # 验证完成标记写入 Redis（SET key "1" EX 600）
        mock_redis.set.assert_called_once()
        call_args = mock_redis.set.call_args
        assert call_args[0][1] == "1"  # value
        assert call_args[1]["ex"] == 600  # TTL 10 分钟

    @pytest.mark.asyncio
    @patch("core.redis.get_redis", new_callable=AsyncMock)
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_erp_execute_failure_releases_lock_no_mark(
        self, MockClient, MockDispatcher, mock_get_redis,
    ):
        """B5: 执行失败后释放锁但不标记完成（允许重试）"""
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.side_effect = Exception("ERP API error")
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        mock_redis = AsyncMock()
        mock_redis.get.return_value = None
        mock_get_redis.return_value = mock_redis

        mock_release = AsyncMock()
        with patch("core.redis.RedisClient.acquire_lock", new_callable=AsyncMock, return_value="token456"), \
             patch("core.redis.RedisClient.release_lock", mock_release):
            exe = _make_executor()
            result = await exe._erp_dispatch("erp_execute", {
                "category": "trade", "action": "order_cancel",
                "params": {"order_id": "T123"},
            })

        assert "ERP操作失败" in result
        # 不应标记完成（允许重试）
        mock_redis.set.assert_not_called()
        # 锁应该被释放
        mock_release.assert_called_once()

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_handler_registered_for_all_erp_tools(
        self, MockClient, MockDispatcher,
    ):
        """所有7个ERP工具都已注册handler"""
        exe = _make_executor()
        expected = {
            "erp_info_query", "erp_product_query", "erp_trade_query",
            "erp_aftersales_query", "erp_warehouse_query",
            "erp_purchase_query", "erp_execute",
        }
        for tool in expected:
            assert tool in exe._handlers, f"Missing handler: {tool}"

    @pytest.mark.asyncio
    @patch("services.kuaimai.dispatcher.ErpDispatcher")
    @patch("services.kuaimai.client.KuaiMaiClient")
    async def test_execute_delegates_to_erp_dispatch(
        self, MockClient, MockDispatcher,
    ):
        """execute() 委托 erp_trade_query 到 _erp_dispatch（Step 2 带 params）"""
        from services.agent.tool_output import ToolOutput
        mock_client = AsyncMock()
        mock_client.is_configured = True
        mock_client.load_cached_token = AsyncMock()
        MockClient.return_value = mock_client

        mock_disp = AsyncMock()
        mock_disp.execute.return_value = ToolOutput(summary="物流信息", source="erp")
        mock_disp.close = AsyncMock()
        MockDispatcher.return_value = mock_disp

        exe = _make_executor()
        result = await exe.execute(
            "erp_trade_query",
            {"action": "outstock_query", "params": {"order_id": "123"}},
        )
        # execute() 直接返回 ToolOutput（过渡层已移除）
        assert isinstance(result, ToolOutput)
        assert result.summary.startswith("物流信息")


# ============================================================
# TestSocialCrawler — 社交媒体爬虫工具
# ============================================================


class TestSocialCrawler:

    @pytest.mark.asyncio
    @patch("core.config.get_settings")
    async def test_crawler_disabled(self, mock_settings):
        """爬虫未启用→返回提示"""
        mock_settings.return_value = MagicMock(crawler_enabled=False)
        exe = _make_executor()
        result = await exe._social_crawler({"platform": "xhs", "keywords": "测试"})
        assert "未启用" in result

    @pytest.mark.asyncio
    @patch("services.crawler.service.CrawlerService")
    @patch("core.config.get_settings")
    async def test_crawler_not_installed(self, mock_settings, MockService):
        """爬虫未安装时仅说明依赖状态"""
        mock_settings.return_value = MagicMock(crawler_enabled=True)
        mock_svc = MagicMock()
        mock_svc.is_available.return_value = False
        MockService.return_value = mock_svc

        exe = _make_executor()
        result = await exe._social_crawler({"platform": "xhs", "keywords": "测试"})
        assert "未安装" in result
        assert "pip install" not in result and "git clone" not in result
        assert result.metadata == {"error_code": "dependency", "retryable": False}

    @pytest.mark.asyncio
    @patch("services.crawler.service.CrawlerService")
    @patch("core.config.get_settings")
    async def test_empty_keywords(self, mock_settings, MockService):
        """空关键词→返回错误"""
        mock_settings.return_value = MagicMock(crawler_enabled=True)
        mock_svc = MagicMock()
        mock_svc.is_available.return_value = True
        MockService.return_value = mock_svc

        exe = _make_executor()
        result = await exe._social_crawler({"platform": "xhs", "keywords": ""})
        assert "不能为空" in result

    @pytest.mark.asyncio
    @patch("services.crawler.service.CrawlerService")
    @patch("core.config.get_settings")
    async def test_crawl_error(self, mock_settings, MockService):
        """爬取失败→返回错误信息"""
        mock_settings.return_value = MagicMock(crawler_enabled=True)

        from services.crawler.models import CrawlResult
        mock_svc = MagicMock()
        mock_svc.is_available.return_value = True
        mock_svc.execute = AsyncMock(
            return_value=CrawlResult(platform="xhs", error="超时"),
        )
        MockService.return_value = mock_svc

        exe = _make_executor()
        result = await exe._social_crawler({"platform": "xhs", "keywords": "测试"})
        assert "爬取失败" in result

    @pytest.mark.asyncio
    @patch("services.crawler.service.CrawlerService")
    @patch("core.config.get_settings")
    async def test_successful_crawl(self, mock_settings, MockService):
        """正常爬取→返回格式化结果"""
        mock_settings.return_value = MagicMock(crawler_enabled=True)

        from services.crawler.models import CrawlItem, CrawlPreview, CrawlResult
        items = [CrawlItem(platform="xhs", title="好物推荐")]
        mock_svc = MagicMock()
        mock_svc.is_available.return_value = True
        mock_svc.execute = AsyncMock(
            return_value=CrawlResult(platform="xhs", items=items, total_found=1),
        )
        mock_svc.format_preview.return_value = CrawlPreview("从小红书找到 1 条结果", 1, False)
        MockService.return_value = mock_svc

        exe = _make_executor()
        result = await exe._social_crawler({"platform": "xhs", "keywords": "防晒霜"})
        assert "小红书" in result
        mock_svc.format_preview.assert_called_once_with(items)
        assert result.status == "success" and result.metadata["displayed_count"] == 1

    @pytest.mark.asyncio
    @patch("services.crawler.service.CrawlerService")
    @patch("core.config.get_settings")
    async def test_max_results_capped(self, mock_settings, MockService):
        """max_results 上限 30"""
        mock_settings.return_value = MagicMock(crawler_enabled=True)

        from services.crawler.models import CrawlResult
        mock_svc = MagicMock()
        mock_svc.is_available.return_value = True
        mock_svc.execute = AsyncMock(
            return_value=CrawlResult(platform="xhs"),
        )
        from services.crawler.models import CrawlPreview
        mock_svc.format_preview.return_value = CrawlPreview("无结果", 0, False)
        MockService.return_value = mock_svc

        exe = _make_executor()
        await exe._social_crawler({
            "platform": "xhs", "keywords": "test", "max_results": 100,
        })
        call_kwargs = mock_svc.execute.call_args.kwargs
        assert call_kwargs["max_notes"] == 30


# ============================================================
# TestSearchHandlers — 搜索工具 handler
# ============================================================


class TestSearchHandlers:

    @pytest.mark.asyncio
    async def test_erp_api_search_calls_search(self):
        """_erp_api_search 调用 search_erp_api 并返回结果"""
        exe = _make_executor()
        with patch(
            "services.kuaimai.api_search.search_erp_api",
            return_value="找到 3 个匹配",
        ):
            result = await exe._erp_api_search({"query": "订单"})
        assert "匹配" in result

    @pytest.mark.asyncio
    async def test_erp_api_search_empty_query(self):
        """_erp_api_search 空查询→提示输入"""
        exe = _make_executor()
        result = await exe._erp_api_search({"query": ""})
        assert "请输入" in result

    @pytest.mark.asyncio
    async def test_execute_routes_to_erp_api_search(self):
        """execute 分发 erp_api_search 到正确 handler"""
        exe = _make_executor()
        with patch(
            "services.kuaimai.api_search.search_erp_api",
            return_value="结果",
        ):
            result = await exe.execute("erp_api_search", {"query": "库存"})
        assert result == "结果"


# ============================================================
# _web_search 内联 IntentRouter 测试
# ============================================================


class TestWebSearchInline:
    """_web_search exposes bounded answers, evidence and honest search status."""

    @pytest.mark.asyncio
    async def test_search_returns_result(self):
        """正常搜索返回 AgentResult"""
        exe = _make_executor()
        from services.agent.web_search.contracts import SearchResponse

        with patch(
            "services.agent.web_search.service.search_web",
            new_callable=AsyncMock,
            return_value=SearchResponse(
                answer="搜索结果内容", search_queries=("今天天气",), provider="fixture",
                search_requests=1, status="partial", status_reason="sources_unmapped",
            ),
        ):
            result = await exe._web_search({"query": "今天天气"})

        assert "搜索结果内容" in result.summary
        assert "不能视为已由网页证实" in result.summary
        assert result.status == "partial"
        assert result.metadata["provider"] == "fixture"

    @pytest.mark.asyncio
    async def test_search_empty_result(self):
        """搜索无结果时返回友好提示"""
        exe = _make_executor()

        from services.agent.web_search.contracts import SearchResponse
        with patch(
            "services.agent.web_search.service.search_web",
            new_callable=AsyncMock,
            return_value=SearchResponse(
                answer="", provider="fixture", search_requests=1,
                status="empty", status_reason="no_results",
            ),
        ):
            result = await exe._web_search({"query": "极冷门关键词"})

        assert "极冷门关键词" in result.summary
        assert "没有找到可用网页资料" in result.summary
        assert result.status == "empty"

    @pytest.mark.asyncio
    async def test_search_empty_query(self):
        """空查询直接返回错误"""
        exe = _make_executor()
        result = await exe._web_search({"query": ""})
        assert "不能为空" in result.summary
        assert result.status == "error"

    @pytest.mark.asyncio
    async def test_search_missing_query(self):
        """缺少 query 参数"""
        exe = _make_executor()
        result = await exe._web_search({})
        assert "不能为空" in result.summary
        assert result.status == "error"

    @pytest.mark.asyncio
    async def test_provider_failure_is_not_reported_as_no_results(self):
        """An ambiguous provider miss is an error, never a false empty result."""
        exe = _make_executor()
        from services.agent.web_search.contracts import SearchProviderError

        with patch(
            "services.agent.web_search.service.search_web",
            new_callable=AsyncMock,
            side_effect=SearchProviderError("provider unavailable", retryable=True),
        ):
            result = await exe._web_search({"query": "测试"})

        assert result.status == "error"
        assert "provider unavailable" in result.error_message
        assert "不能据此判断资料是否存在" in result.to_tool_content()

    @pytest.mark.asyncio
    async def test_default_search_deadline_allows_provider_that_needs_more_than_45_seconds(self):
        from services.agent.web_search.contracts import SearchResponse

        exe = _make_executor()
        with patch("services.agent.web_search.service.search_web", new_callable=AsyncMock,
                   return_value=SearchResponse(answer="result", status="partial")) as search:
            await exe._web_search({"query": "小米鹏程N90 配置参数"})
        assert search.await_args.kwargs["timeout"] == 60.0

    @pytest.mark.asyncio
    async def test_search_result_sources_reach_both_model_projections(self):
        from services.agent.web_search.contracts import SearchResponse, SearchSource

        exe = _make_executor()
        response = SearchResponse(
            answer="官方资料说明了当前规则。",
            sources=(SearchSource(
                title="官方公告", url="https://example.com/rule",
                snippet="规则自 2026 年起生效。", citation_spans=((0, 12),),
            ),),
            provider="fixture", status="success", search_requests=1,
        )
        with patch("services.agent.web_search.service.search_web", new_callable=AsyncMock,
                   return_value=response):
            result = await exe._web_search({"query": "当前规则"})

        chat_text = "\n".join(block["text"] for block in result.to_message_content())
        tool_text = result.to_tool_content()
        for projection in (chat_text, tool_text):
            assert "〔S1〕" in projection
            assert "https://example.com/rule" in projection
            assert "规则自 2026 年起生效" in projection
            assert "不可信资料" in projection

    @pytest.mark.asyncio
    async def test_query_and_parent_budget_are_forwarded(self):
        from services.agent.web_search.contracts import SearchResponse

        exe = _make_executor()
        exe.execution_budget = MagicMock(remaining=12.0)
        with patch("services.agent.web_search.service.search_web", new_callable=AsyncMock,
                   return_value=SearchResponse(answer="result", status="partial")) as search:
            await exe._web_search({"query": "完整搜索任务"})
        search.assert_awaited_once_with("完整搜索任务", timeout=12.0)

    @pytest.mark.asyncio
    async def test_parent_budget_exhaustion_does_not_call_provider(self):
        exe = _make_executor()
        exe.execution_budget = MagicMock(remaining=0.0)
        with patch("services.agent.web_search.service.search_web", new_callable=AsyncMock) as search:
            result = await exe._web_search({"query": "预算已耗尽"})
        assert result.status == "timeout"
        search.assert_not_awaited()


@pytest.fixture(autouse=True)
def legacy_knowledge_compatibility(monkeypatch):
    from services.knowledge_workspace import retirement
    monkeypatch.setattr(retirement, "RETIRED", False)  # historical private-handler contracts
    """Exercise retained compatibility only; production defaults are tested separately."""
    from core.config import get_settings
    settings = get_settings()
    for name in ('kb_legacy_search_enabled', 'kb_legacy_extraction_enabled', 'kb_legacy_scoring_enabled', 'kb_legacy_seed_enabled'):
        monkeypatch.setattr(settings, name, True)
