"""
base_handler 单元测试

测试 BaseHandler 的核心功能：
- 积分检查和扣除
- 积分锁定/确认/退回
- 任务状态管理
- 辅助方法（参数序列化、内容提取等）
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timezone
from uuid import uuid4
import sys
from pathlib import Path

# 添加 backend 目录到 Python 路径
backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from services.handlers.base import BaseHandler, TaskMetadata
from schemas.message import (
    ContentPart,
    GenerationType,
    Message,
    MessageRole,
    MessageStatus,
    TextPart,
    ImagePart,
)
from core.exceptions import InsufficientCreditsError

# 从 conftest.py 导入测试辅助函数（pytest 会自动加载 conftest.py）
# 这里我们直接定义需要的辅助函数，避免导入问题

def create_test_user(
    user_id: str = None,
    phone: str = "13800138000",
    nickname: str = "测试用户",
    credits: int = 100,
    status: str = "active",
    role: str = "user",
    password_hash: str = None,
) -> dict:
    """创建测试用户数据"""
    return {
        "id": user_id or str(uuid4()),
        "phone": phone,
        "nickname": nickname,
        "credits": credits,
        "status": status,
        "role": role,
        "password_hash": password_hash,
        "avatar_url": None,
        "login_methods": ["phone"],
        "created_by": "phone",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "last_login_at": None,
    }


def create_test_message(
    message_id: str = None,
    conversation_id: str = None,
    role: str = "user",
    content: str = "测试消息",
    credits_cost: int = 0,
) -> dict:
    """创建测试消息数据"""
    return {
        "id": message_id or str(uuid4()),
        "conversation_id": conversation_id or str(uuid4()),
        "role": role,
        "content": content,
        "image_url": None,
        "video_url": None,
        "credits_cost": credits_cost,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


# ============ Test Handler 实现 ============

class ConcreteHandler(BaseHandler):
    """
    用于测试的具体 Handler 实现
    """

    @property
    def handler_type(self) -> GenerationType:
        return GenerationType.CHAT

    async def start(
        self,
        message_id: str,
        conversation_id: str,
        user_id: str,
        content: list[ContentPart],
        params: dict,
        metadata: TaskMetadata,
    ) -> str:
        """测试实现：返回固定 task_id"""
        return "test_task_id"

    async def on_complete(
        self,
        task_id: str,
        result: list[ContentPart],
        credits_consumed: int = 0,
    ) -> Message:
        """测试实现：返回 mock 消息"""
        return create_test_message(message_id="msg_123")

    async def on_error(
        self,
        task_id: str,
        error_code: str,
        error_message: str,
    ) -> Message:
        """测试实现：返回 mock 错误消息"""
        return create_test_message(message_id="msg_123", content=error_message)

    def _convert_content_parts_to_dicts(self, result: list[ContentPart]) -> list[dict]:
        """测试实现：转换 ContentPart 到字典"""
        return [{"type": part.type, "text": getattr(part, "text", None)} for part in result]

    async def _handle_credits_on_complete(
        self,
        task: dict,
        credits_consumed: int,
    ) -> int:
        """测试实现：返回消耗的积分数"""
        return credits_consumed

    async def _handle_credits_on_error(self, task: dict) -> None:
        """测试实现：空实现"""
        pass


# ============ 辅助方法测试 ============

class TestBaseHandlerHelperMethods:
    """测试 BaseHandler 的辅助方法"""

    @pytest.fixture
    def handler(self, mock_db):
        return ConcreteHandler(mock_db)

    def test_serialize_params_basic_types(self, handler):
        """测试：序列化基本类型"""
        params = {
            "text": "测试文本",
            "num": 123,
            "float_val": 3.14,
            "bool_val": True,
            "list_val": [1, 2, 3],
            "dict_val": {"key": "value"},
        }

        result = handler._serialize_params(params)

        assert result == params

    def test_serialize_params_datetime(self, handler):
        """测试：序列化 datetime"""
        now = datetime.now(timezone.utc)
        params = {"created_at": now}

        result = handler._serialize_params(params)

        assert "created_at" in result
        assert result["created_at"] == now.isoformat()

    def test_serialize_params_none_values(self, handler):
        """测试：过滤 None 值"""
        params = {
            "key1": "value1",
            "key2": None,
            "key3": "value3",
        }

        result = handler._serialize_params(params)

        assert "key1" in result
        assert "key2" not in result
        assert "key3" in result

    def test_build_task_data_basic(self, handler):
        """测试：构建基本任务数据"""
        metadata = TaskMetadata(
            client_task_id="client_123",
            placeholder_created_at=datetime.now(timezone.utc),
        )

        task_data = handler._build_task_data(
            task_id="task_123",
            message_id="msg_123",
            conversation_id="conv_123",
            user_id="user_123",
            task_type="chat",
            status="running",
            model_id="gpt-4",
            request_params={"prompt": "Hello"},
            metadata=metadata,
        )

        assert task_data["external_task_id"] == "task_123"
        assert task_data["placeholder_message_id"] == "msg_123"
        assert task_data["conversation_id"] == "conv_123"
        assert task_data["user_id"] == "user_123"
        assert task_data["type"] == "chat"
        assert task_data["status"] == "running"
        assert task_data["model_id"] == "gpt-4"
        assert task_data["client_task_id"] == "client_123"

    def test_build_task_data_with_credits(self, handler):
        """测试：构建包含积分锁定的任务数据"""
        metadata = TaskMetadata(client_task_id="client_123")

        task_data = handler._build_task_data(
            task_id="task_123",
            message_id="msg_123",
            conversation_id="conv_123",
            user_id="user_123",
            task_type="image",
            status="pending",
            model_id="dall-e-3",
            request_params={"prompt": "cat"},
            metadata=metadata,
            credits_locked=50,
            transaction_id="tx_123",
        )

        assert task_data["credits_locked"] == 50
        assert task_data["credit_transaction_id"] == "tx_123"

    def test_insert_task_binds_turn_with_database_task_id(self):
        db = MagicMock()
        db.rpc.return_value.execute.return_value = MagicMock(data={"base_context_revision": 3})
        handler = ConcreteHandler(db)
        metadata = TaskMetadata(
            input_message_id="input_1", turn_id="turn_1", execution_mode="serial",
        )
        task_data = handler._build_task_data(
            task_id="external_1", message_id="assistant_1", conversation_id="conv_1",
            user_id="user_1", task_type="chat", status="running",
            model_id="model_1", request_params={}, metadata=metadata,
        )

        anchor = handler._insert_task_with_turn_binding(task_data, metadata)

        assert task_data["id"]
        assert anchor is metadata.context_anchor
        assert anchor is not None
        assert anchor.task_id == task_data["id"]
        assert anchor.base_revision == 3
        db.rpc.assert_called_once_with("bind_generation_turn", {
            "p_conversation_id": "conv_1",
            "p_task_id": task_data["id"],
            "p_input_message_id": "input_1",
            "p_turn_id": "turn_1",
            "p_execution_mode": "serial",
        })

    def test_insert_task_removes_row_when_turn_bind_fails(self):
        db = MagicMock()
        db.rpc.return_value.execute.side_effect = RuntimeError("bind failed")
        handler = ConcreteHandler(db)
        metadata = TaskMetadata(input_message_id="input_1", turn_id="turn_1")
        task_data = handler._build_task_data(
            task_id="external_1", message_id="assistant_1", conversation_id="conv_1",
            user_id="user_1", task_type="chat", status="running",
            model_id="model_1", request_params={}, metadata=metadata,
        )

        with pytest.raises(RuntimeError, match="bind failed"):
            handler._insert_task_with_turn_binding(task_data, metadata)

        db.table.return_value.delete.assert_called_once()

    def test_extract_text_content(self, handler):
        """测试：提取文本内容"""
        content = [
            TextPart(text="Hello"),
            TextPart(text=" World"),
        ]

        result = handler._extract_text_content(content)

        # _extract_text_content 只返回第一个文本部分
        assert result == "Hello"

    def test_extract_text_content_empty(self, handler):
        """测试：提取空内容"""
        content = []

        result = handler._extract_text_content(content)

        assert result == ""

    def test_extract_image_url(self, handler):
        """测试：提取图片 URL"""
        content = [
            TextPart(text="描述这张图"),
            ImagePart(url="https://example.com/image.png"),  # 使用 url 而不是 image_url
        ]

        result = handler._extract_image_url(content)

        assert result == "https://example.com/image.png"

    def test_extract_image_url_none(self, handler):
        """测试：没有图片时返回 None"""
        content = [TextPart(text="纯文本")]

        result = handler._extract_image_url(content)

        assert result is None


# ============ 积分相关测试 ============

class TestBaseHandlerCredits:
    """测试 BaseHandler 的积分处理逻辑（同步 DB 调用）"""

    @pytest.fixture
    def handler(self, mock_db):
        return ConcreteHandler(mock_db)

    def test_get_user_balance_success(self, handler, mock_db):
        """测试：获取用户余额成功"""
        user = create_test_user(credits=500)
        mock_db.set_table_data("users", [user])

        balance = handler._get_user_balance(user["id"])

        assert balance == 500

    def test_get_user_balance_user_not_found(self, handler, mock_db):
        """测试：用户不存在返回 0"""
        mock_db.set_table_data("users", [])

        balance = handler._get_user_balance("nonexistent")

        assert balance == 0

    def test_check_balance_sufficient(self, handler, mock_db):
        """测试：余额充足"""
        user = create_test_user(credits=100)
        mock_db.set_table_data("users", [user])

        balance = handler._check_balance(user["id"], required=50)

        assert balance == 100

    def test_check_balance_insufficient(self, handler, mock_db):
        """测试：余额不足抛出异常"""
        user = create_test_user(credits=10)
        mock_db.set_table_data("users", [user])

        with pytest.raises(InsufficientCreditsError) as exc_info:
            handler._check_balance(user["id"], required=100)

        assert "积分不足" in str(exc_info.value)

    def test_lock_credits_success(self, handler, mock_db):
        """测试：锁定积分成功"""
        user = create_test_user(credits=100)

        # 设置用户数据（用于 _get_user_balance 查询）
        mock_db.set_table_data("users", [user])

        # 设置空的 credit_transactions 表（用于 insert）
        mock_db.set_table_data("credit_transactions", [])

        tx_id = handler._lock_credits(
            task_id="task_123",
            user_id=user["id"],
            amount=10,
            reason="测试锁定",
        )

        assert tx_id is not None
        assert len(tx_id) == 36  # UUID 格式

    def test_lock_credits_insufficient(self, handler, mock_db):
        """测试：余额不足无法锁定"""
        user = create_test_user(credits=5)
        mock_db.set_table_data("users", [user])

        with pytest.raises(InsufficientCreditsError):
            handler._lock_credits(
                task_id="task_123",
                user_id=user["id"],
                amount=100,
                reason="测试锁定",
            )

    def test_confirm_deduct(self, handler, mock_db):
        """测试：确认扣除"""
        # _confirm_deduct 使用同步 DB 调用
        mock_db.set_table_data("credit_transactions", [{}])

        # 应该不抛异常
        handler._confirm_deduct("tx_123")

    def test_refund_credits_success(self, handler, mock_db):
        """测试：退回积分成功（原子RPC）"""
        mock_db.set_rpc_result("atomic_refund_credits", {
            "refunded": True,
            "user_id": "user_123",
            "amount": 10
        })

        # 应该不抛异常
        handler._refund_credits("tx_123")

    def test_deduct_directly_success(self, handler, mock_db):
        """测试：直接扣除积分成功"""
        mock_db.set_rpc_result("deduct_credits_atomic", {
            "success": True,
            "new_balance": 90
        })

        new_balance = handler._deduct_directly(
            user_id="user_123",
            amount=10,
            reason="测试扣除",
            change_type="usage",
        )

        assert new_balance == 90

    def test_deduct_directly_insufficient(self, handler, mock_db):
        """测试：直接扣除余额不足"""
        mock_db.set_rpc_result("deduct_credits_atomic", {
            "success": False
        })

        with pytest.raises(InsufficientCreditsError):
            handler._deduct_directly(
                user_id="user_123",
                amount=1000,
                reason="测试扣除",
                change_type="usage",
            )


# ============ 任务管理测试 ============

class TestBaseHandlerTaskManagement:
    """测试 BaseHandler 的任务管理功能（同步 DB 调用）"""

    @pytest.fixture
    def handler(self, mock_db):
        return ConcreteHandler(mock_db)

    def test_get_task_success(self, handler, mock_db):
        """测试：获取任务成功"""
        task_data = {
            "external_task_id": "task_123",
            "user_id": "user_123",
            "status": "running",
        }

        mock_db.set_table_data("tasks", [task_data])

        task = handler._get_task("task_123")

        assert task is not None
        assert task["external_task_id"] == "task_123"

    def test_get_task_not_found(self, handler, mock_db):
        """测试：任务不存在"""
        mock_db.set_table_data("tasks", [])

        task = handler._get_task("nonexistent")

        assert task is None

    def test_complete_task(self, handler, mock_db):
        """测试：完成任务"""
        task_data = {
            "external_task_id": "task_123",
            "status": "running",
            "version": 1,
        }
        mock_db.set_table_data("tasks", [task_data])

        # 应该不抛异常
        handler._complete_task("task_123")

    def test_fail_task(self, handler, mock_db):
        """测试：失败任务"""
        task_data = {
            "external_task_id": "task_123",
            "status": "running",
            "version": 1,
        }
        mock_db.set_table_data("tasks", [task_data])

        # 应该不抛异常
        handler._fail_task("task_123", "测试错误")

    def test_complete_task_with_preloaded_task(self, handler):
        """传入已查询的 task 数据，跳过 DB SELECT"""
        mock_db = MagicMock()
        mock_table = MagicMock()
        mock_table.update.return_value = mock_table
        mock_table.eq.return_value = mock_table
        mock_table.execute.return_value = MagicMock(data=[{}])
        mock_db.table.return_value = mock_table
        handler.db = mock_db

        task = {"version": 2, "started_at": "2026-03-13T00:00:00", "status": "running"}
        handler._complete_task("task_123", task=task)

        # started_at 已设置 → process_result 路径，只 update status
        mock_table.update.assert_called_once()
        update_args = mock_table.update.call_args.args[0]
        assert update_args["status"] == "completed"
        # 不应包含 version 更新（process_result 路径）
        assert "version" not in update_args

    def test_fail_task_with_preloaded_task(self, handler):
        """传入已查询的 task 数据进行失败标记"""
        mock_db = MagicMock()
        mock_table = MagicMock()
        mock_table.update.return_value = mock_table
        mock_table.eq.return_value = mock_table
        mock_table.execute.return_value = MagicMock(data=[{}])
        mock_db.table.return_value = mock_table
        handler.db = mock_db

        task = {"version": 3, "started_at": "2026-03-13T00:00:00", "status": "running"}
        handler._fail_task("task_123", "测试错误", task=task)

        # started_at 已设置 → process_result 路径
        mock_table.update.assert_called_once()
        update_args = mock_table.update.call_args.args[0]
        assert update_args["status"] == "failed"
        assert update_args["error_message"] == "测试错误"

    def test_complete_task_with_preloaded_terminal_state(self, handler):
        """传入终态 task，幂等性检查直接跳过"""
        mock_db = MagicMock()
        handler.db = mock_db

        task = {"version": 2, "started_at": "2026-03-13T00:00:00", "status": "completed"}
        handler._complete_task("task_123", task=task)

        # 终态应跳过，不应有任何 DB 操作
        mock_db.table.assert_not_called()


# ============ 积分处理集成测试 ============

class TestBaseHandlerCreditsIntegration:
    """测试 BaseHandler 的积分处理完整流程"""

    @pytest.fixture
    def handler(self, mock_db):
        return ConcreteHandler(mock_db)

    @pytest.mark.asyncio
    async def test_handle_credits_on_complete_image_task(self, handler, mock_db):
        """测试：图片任务完成时确认扣除"""
        task_data = {
            "external_task_id": "task_123",
            "type": "image",
            "credits_locked": 50,
            "credit_transaction_id": "tx_123",
        }

        mock_db.set_table_data("credit_transactions", [{}])

        # 应该不抛异常
        await handler._handle_credits_on_complete(task_data, credits_consumed=0)

    @pytest.mark.asyncio
    async def test_handle_credits_on_complete_chat_task(self, handler, mock_db):
        """测试：聊天任务完成时直接扣除"""
        task_data = {
            "external_task_id": "task_123",
            "type": "chat",
            "user_id": "user_123",
        }

        mock_db.set_rpc_result("deduct_credits_atomic", {
            "success": True,
            "new_balance": 90
        })

        # 应该不抛异常
        await handler._handle_credits_on_complete(task_data, credits_consumed=10)

    @pytest.mark.asyncio
    async def test_handle_credits_on_error_with_transaction(self, handler, mock_db):
        """测试：任务失败时退回积分"""
        task_data = {
            "external_task_id": "task_123",
            "type": "image",
            "credit_transaction_id": "tx_123",
        }

        tx_data = {
            "id": "tx_123",
            "user_id": "user_123",
            "amount": 50,
            "status": "pending",
        }
        mock_db.set_table_data("credit_transactions", [tx_data])

        # 应该不抛异常
        await handler._handle_credits_on_error(task_data)


# ============ 边界情况测试 ============

class TestBaseHandlerEdgeCases:
    """测试 BaseHandler 的边界情况"""

    @pytest.fixture
    def handler(self, mock_db):
        return ConcreteHandler(mock_db)

    def test_lock_zero_credits(self, handler, mock_db):
        """测试：锁定 0 积分"""
        user = create_test_user(credits=100)
        mock_db.set_table_data("users", [user])
        mock_db.set_table_data("credit_transactions", [])

        tx_id = handler._lock_credits(
            task_id="task_123",
            user_id=user["id"],
            amount=0,
            reason="零锁定",
        )

        assert tx_id is not None

    def test_lock_exact_balance(self, handler, mock_db):
        """测试：锁定恰好等于余额的积分"""
        user = create_test_user(credits=50)
        mock_db.set_table_data("users", [user])
        mock_db.set_table_data("credit_transactions", [])

        tx_id = handler._lock_credits(
            task_id="task_123",
            user_id=user["id"],
            amount=50,
            reason="全部锁定",
        )

        assert tx_id is not None

    def test_serialize_params_empty_dict(self, handler):
        """测试：序列化空字典"""
        params = {}

        result = handler._serialize_params(params)

        assert result == {}

    def test_convert_content_parts_to_dicts(self, handler):
        """测试：转换 ContentPart 到字典"""
        content = [
            TextPart(text="Hello"),
            ImagePart(url="https://example.com/image.png"),  # 使用 url
        ]

        result = handler._convert_content_parts_to_dicts(content)

        assert len(result) == 2
        assert result[0]["type"] == "text"
        assert result[0]["text"] == "Hello"


class TestChatHandlerFilePart:
    """ChatHandler._convert_content_parts_to_dicts FilePart 支持"""

    def test_file_part_serialized(self):
        """FilePart 正确序列化为 dict"""
        from services.handlers.chat_handler import ChatHandler
        from schemas.message import FilePart
        handler = ChatHandler(db=MagicMock())
        content = [
            TextPart(text="报表已生成"),
            FilePart(
                url="https://cdn.example.com/report.xlsx",
                name="订单报表.xlsx",
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                size=12345,
            ),
        ]
        result = handler._convert_content_parts_to_dicts(content)
        assert len(result) == 2
        assert result[0] == {"type": "text", "text": "报表已生成"}
        assert result[1]["type"] == "file"
        assert result[1]["url"] == "https://cdn.example.com/report.xlsx"
        assert result[1]["name"] == "订单报表.xlsx"
        assert result[1]["mime_type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert result[1]["size"] == 12345

    def test_mixed_text_image_file(self):
        """Text + Image + File 混合序列化"""
        from services.handlers.chat_handler import ChatHandler
        from schemas.message import FilePart
        handler = ChatHandler(db=MagicMock())
        content = [
            TextPart(text="结果"),
            ImagePart(url="https://cdn.example.com/chart.png"),
            FilePart(url="https://cdn.example.com/data.csv", name="data.csv",
                     mime_type="text/csv", size=500),
        ]
        result = handler._convert_content_parts_to_dicts(content)
        assert len(result) == 3
        assert result[0]["type"] == "text"
        assert result[1]["type"] == "image"
        assert result[2]["type"] == "file"

    def test_pending_emit_payloads_initialized(self):
        """ChatHandler 初始化时 _pending_emit_payloads 为空列表(沙盒 IO 统一协议)"""
        from services.handlers.chat_handler import ChatHandler
        handler = ChatHandler(db=MagicMock())
        assert hasattr(handler, "_pending_emit_payloads")
        assert handler._pending_emit_payloads == []


# ============ _handle_complete_common 集成测试 ============

class TestHandleCompleteCommonTaskReuse:
    """_handle_complete_common 复用已查询的 task 传给 _complete_task"""

    @pytest.fixture
    def handler(self, mock_db):
        return ConcreteHandler(mock_db)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("org_id", [None, "org_123"])
    async def test_passes_task_to_complete_task(self, handler, org_id):
        """_handle_complete_common 将 _get_task_context 结果传给 _complete_task(task=task)"""
        task_data = {
            "external_task_id": "task_123",
            "placeholder_message_id": "msg_123",
            "conversation_id": "conv_123",
            "user_id": "user_123", "org_id": org_id,
            "model_id": "test-model",
            "client_task_id": "client_t1",
            "status": "running",
            "version": 1,
            "started_at": None,
        }

        # Mock 依赖链
        handler._get_task_context = MagicMock(return_value=task_data)
        handler._check_idempotency = MagicMock(return_value=None)
        handler._upsert_assistant_message = MagicMock(return_value=(
            create_test_message(message_id="msg_123"),
            {"id": "msg_123", "content": [{"type": "text", "text": "hi"}], "created_at": "2026-03-13T00:00:00+00:00"},
        ))
        handler._extract_extra_gen_params = MagicMock(return_value=None)
        handler._complete_task = MagicMock()

        with patch("services.websocket_manager.ws_manager") as mock_ws:
            mock_ws.send_to_task_or_user = AsyncMock()

            await handler._handle_complete_common(
                task_id="task_123",
                result=[TextPart(text="hi")],
                credits_consumed=0,
            )

        mock_ws.send_to_task_or_user.assert_awaited_once()
        delivery = mock_ws.send_to_task_or_user.await_args
        assert delivery.args[:2] == ("client_t1", "user_123")
        assert delivery.kwargs == {"org_id": org_id}
        # 核心断言：_complete_task 收到 task=task_data
        handler._complete_task.assert_called_once_with("task_123", task=task_data)

    @pytest.mark.asyncio
    async def test_closes_bound_turn_before_completing_task(self, handler):
        task_data = {
            "id": "db_task_1", "external_task_id": "task_1",
            "placeholder_message_id": "assistant_1", "conversation_id": "conv_1",
            "user_id": "user_1", "org_id": "org_1", "model_id": "model_1", "status": "running",
            "version": 1, "turn_id": "turn_1", "input_message_id": "input_1",
            "base_context_revision": 4,
        }
        handler._get_task_context = MagicMock(return_value=task_data)
        handler._check_idempotency = MagicMock(return_value=None)
        handler._upsert_assistant_message = MagicMock(return_value=(
            create_test_message(message_id="assistant_1"),
            {"id": "assistant_1", "content": [], "created_at": "2026-03-13T00:00:00+00:00"},
        ))
        handler._extract_extra_gen_params = MagicMock(return_value=None)
        handler._complete_task = MagicMock()
        handler.db.rpc = MagicMock()
        handler.db.rpc.return_value.execute.return_value = MagicMock(
            data={"closed_revision": 5},
        )

        with patch("services.websocket_manager.ws_manager") as mock_ws:
            mock_ws.send_to_task_or_user = AsyncMock()
            await handler._handle_complete_common("task_1", [TextPart(text="ok")], 0)

        mock_ws.send_to_task_or_user.assert_awaited_once()
        assert mock_ws.send_to_task_or_user.await_args.kwargs == {"org_id": "org_1"}
        handler._complete_task.assert_called_once_with("task_1", task=task_data)
        handler.db.rpc.assert_called_once_with("close_generation_turn", {
            "p_conversation_id": "conv_1",
            "p_task_id": "db_task_1",
            "p_output_message_id": "assistant_1",
        })


# ============================================================
# TestCreditMixinOrgId — 积分操作 org_id 传递
# ============================================================


class TestCreditMixinOrgId:
    """验证 _lock_credits / _deduct_directly 正确传递 org_id"""

    @pytest.fixture
    def handler(self, mock_db):
        h = ConcreteHandler(mock_db)
        h.org_id = "org-test"
        return h

    def test_lock_credits_writes_org_id(self, handler, mock_db):
        """_lock_credits(org_id) INSERT credit_transactions 包含 org_id"""
        user = create_test_user(credits=100)
        mock_db.set_table_data("users", [user])
        mock_db.set_table_data("credit_transactions", [])

        tx_id = handler._lock_credits(
            task_id="task_1", user_id=user["id"], amount=10,
            reason="test", org_id="org-123",
        )
        assert tx_id is not None

        # 验证 credit_transactions 表中写入了 org_id
        rows = mock_db.table("credit_transactions")._data
        assert any(r.get("org_id") == "org-123" for r in rows)

    def test_lock_credits_none_org_id(self, handler, mock_db):
        """散客模式 org_id=None 也能正常工作"""
        user = create_test_user(credits=100)
        mock_db.set_table_data("users", [user])
        mock_db.set_table_data("credit_transactions", [])

        tx_id = handler._lock_credits(
            task_id="task_1", user_id=user["id"], amount=10,
        )
        assert tx_id is not None

    def test_deduct_directly_passes_org_id_to_rpc(self, handler, mock_db):
        """_deduct_directly(org_id) 将 p_org_id 传给 RPC"""
        mock_db.set_rpc_result("deduct_credits_atomic", {
            "success": True, "new_balance": 90,
        })

        rpc_calls = []
        original_rpc = mock_db.rpc

        def tracking_rpc(fn_name, params=None):
            rpc_calls.append((fn_name, params))
            return original_rpc(fn_name, params)

        mock_db.rpc = tracking_rpc

        handler._deduct_directly(
            user_id="u1", amount=10, reason="test",
            change_type="conversation_cost", org_id="org-456",
        )

        assert len(rpc_calls) == 1
        assert rpc_calls[0][1]["p_org_id"] == "org-456"

    def test_build_task_data_extracts_org_id(self, handler):
        """_build_task_data 从 request_params 中 pop _org_id 写入 task_data"""
        from services.handlers.base import TaskMetadata
        params = {"model": "test", "_org_id": "org-789"}
        metadata = TaskMetadata(client_task_id="ct1")

        task_data = handler._build_task_data(
            task_id="t1", message_id="m1", conversation_id="c1",
            user_id="u1", task_type="chat", status="running",
            model_id="test", request_params=params, metadata=metadata,
        )

        assert task_data["org_id"] == "org-789"
        assert "_org_id" not in params  # 已被 pop


# ============================================================
# TestBaseHandlerOrgIdDefault — BaseHandler.org_id 默认值
# ============================================================


class TestBaseHandlerOrgIdDefault:

    def test_default_org_id_is_none(self, mock_db):
        """BaseHandler 默认 org_id=None"""
        h = ConcreteHandler(mock_db)
        assert h.org_id is None

    def test_org_id_can_be_set(self, mock_db):
        """org_id 可以外部设置"""
        h = ConcreteHandler(mock_db)
        h.org_id = "org-test"
        assert h.org_id == "org-test"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
