"""
ImageHandler 多图批次生成单元测试

测试统一批次路径的核心逻辑：
- num_images 参数解析（默认 1，上限 4）
- 循环创建 N 个 task
- 部分 API 失败时继续创建其余 task
- 全部失败时抛异常
- 任务预落库并传递 image_index 和 batch_id
- _build_task_data 包含多图字段
"""

import pytest
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timezone
from uuid import uuid4
import sys
from pathlib import Path

# 添加 backend 目录到 Python 路径
backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from services.adapters.types import ModelProvider
from services.handlers.image_handler import ImageHandler
from services.handlers.base import TaskMetadata


# ============ Mock Adapter ============

class MockAdapterResult:
    """Mock KIE adapter 返回值"""
    def __init__(self, task_id: str):
        self.task_id = task_id


class MockImageAdapter:
    """Mock 图片生成适配器"""

    def __init__(self, fail_indices: set = None):
        self.fail_indices = fail_indices or set()
        self.call_count = 0
        self.generate_calls = []
        self.provider = ModelProvider.KIE
        self.supports_resolution = False

    async def generate(self, **kwargs):
        assert kwargs["_legacy_single_submit"] is True
        assert kwargs["wait_for_result"] is False
        index = self.call_count
        self.call_count += 1
        self.generate_calls.append(kwargs)
        if index in self.fail_indices:
            raise Exception(f"API error at index {index}")
        return MockAdapterResult(task_id=f"ext_task_{index}")

    async def close(self):
        pass


# ============ Mock DB ============

class MockImageDB:
    """简化 DB mock"""

    def __init__(self):
        self.rows = {"tasks": [], "credit_transactions": [], "users": []}
        self.updates = []

    @property
    def _inserted_tasks(self):
        return self.rows["tasks"]

    @contextmanager
    def transaction(self):
        before = deepcopy(self.rows)
        try:
            yield self
        except BaseException:
            self.rows = before
            raise

    def table(self, name):
        return MockImageTableChain(self, name)

    def set_users(self, users):
        self.rows["users"] = deepcopy(users)

    def rpc(self, fn_name, params):
        assert fn_name == 'atomic_refund_credits'

        def execute():
            debit, = [d for d in self.rows["credit_transactions"] if d["id"] == params["p_transaction_id"]]
            assert debit["status"] == "pending"
            debit["status"] = "refunded"
            user, = [u for u in self.rows["users"] if u["id"] == debit["user_id"]]
            user["credits"] += debit["amount"]
            return SimpleNamespace(data={"refunded": True, "amount": debit["amount"], "user_id": user["id"]})

        return SimpleNamespace(execute=execute)


class MockImageTableChain:
    """Apply the real dispatch filters and return snapshots, including task CAS updates."""

    def __init__(self, db, table_name):
        self.db, self.name = db, table_name
        self.filters = {}
        self.one = False
        self.changes = self.new = None

    def select(self, fields="*"):
        return self

    def insert(self, data):
        self.new = deepcopy(data)
        if self.name == "tasks":
            self.new.setdefault("version", 1)
        if self.name == "credit_transactions":
            self.new.setdefault("expires_at", None)
        return self

    def update(self, data):
        self.changes = deepcopy(data)
        return self

    def eq(self, field, value):
        self.filters[field] = value
        return self

    def is_(self, field, value):
        assert value == "null"
        return self.eq(field, None)

    def single(self):
        self.one = True
        return self

    def execute(self):
        rows = self.db.rows[self.name]
        if self.new is not None:
            rows.append(self.new)
            return SimpleNamespace(data=[deepcopy(self.new)])
        matches = [row for row in rows if all(row[k] == v for k, v in self.filters.items())]
        if self.changes is not None:
            for row in matches:
                row.update(self.changes)
                if self.name == "tasks":
                    self.db.updates.append((row["id"], deepcopy(self.changes)))
        if self.one:
            assert len(matches) == 1
        return SimpleNamespace(data=deepcopy(matches[0] if self.one else matches))


# ============ 测试 ============

class TestImageHandlerNumImages:
    """测试 num_images 参数解析"""

    @pytest.fixture
    def db(self):
        db = MockImageDB()
        db.set_users([{
            "id": "user_1", "credits": 1000, "status": "active",
        }])
        return db

    @pytest.fixture
    def handler(self, db):
        return ImageHandler(db)

    @pytest.fixture
    def metadata(self):
        return TaskMetadata(
            client_task_id="client_1",
            placeholder_created_at=datetime.now(timezone.utc),
        )

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_image_adapter")
    @patch("config.kie_models.calculate_image_cost")
    async def test_default_num_images_is_1(self, mock_cost, mock_factory, handler, db, metadata):
        """测试：默认 num_images=1"""
        mock_cost.return_value = {"user_credits": 5}
        adapter = MockImageAdapter()
        mock_factory.return_value = adapter

        with patch.object(handler, '_build_callback_url', return_value="http://cb"):
            await handler.start(
                message_id="msg_1",
                conversation_id="conv_1",
                user_id="user_1",
                content=[],
                params={"model": "nano-banana"},
                metadata=metadata,
            )

        assert adapter.call_count == 1
        mock_factory.assert_called_once_with(
            "nano-banana", shadow_user_id="user_1", shadow_org_id=handler.org_id,
        )
        assert len(db._inserted_tasks) == 1
        assert db._inserted_tasks[0]["image_index"] == 0

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_image_adapter")
    @patch("config.kie_models.calculate_image_cost")
    async def test_num_images_4(self, mock_cost, mock_factory, handler, db, metadata):
        """测试：num_images=4 创建 4 个 task"""
        mock_cost.return_value = {"user_credits": 20}
        adapter = MockImageAdapter()
        mock_factory.return_value = adapter

        with patch.object(handler, '_build_callback_url', return_value="http://cb"):
            with patch("services.handlers.image_handler.asyncio.sleep", new_callable=AsyncMock):
                await handler.start(
                    message_id="msg_1",
                    conversation_id="conv_1",
                    user_id="user_1",
                    content=[],
                    params={"model": "nano-banana", "num_images": 4},
                    metadata=metadata,
                )

        assert adapter.call_count == 4
        assert len(db._inserted_tasks) == 4
        # 验证 image_index 递增
        for i in range(4):
            assert db._inserted_tasks[i]["image_index"] == i
        # 验证 batch_id 相同
        batch_id = db._inserted_tasks[0]["batch_id"]
        assert batch_id is not None
        for t in db._inserted_tasks:
            assert t["batch_id"] == batch_id

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_image_adapter")
    @patch("config.kie_models.calculate_image_cost")
    async def test_num_images_clamped_to_4(self, mock_cost, mock_factory, handler, db, metadata):
        """测试：num_images 超过 4 被截断"""
        mock_cost.return_value = {"user_credits": 50}
        adapter = MockImageAdapter()
        mock_factory.return_value = adapter

        with patch.object(handler, '_build_callback_url', return_value="http://cb"):
            with patch("services.handlers.image_handler.asyncio.sleep", new_callable=AsyncMock):
                await handler.start(
                    message_id="msg_1",
                    conversation_id="conv_1",
                    user_id="user_1",
                    content=[],
                    params={"model": "nano-banana", "num_images": 10},
                    metadata=metadata,
                )

        assert adapter.call_count == 4  # 最多 4

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_image_adapter")
    @patch("config.kie_models.calculate_image_cost")
    async def test_num_images_min_1(self, mock_cost, mock_factory, handler, db, metadata):
        """测试：num_images=0 被截断为 1"""
        mock_cost.return_value = {"user_credits": 5}
        adapter = MockImageAdapter()
        mock_factory.return_value = adapter

        with patch.object(handler, '_build_callback_url', return_value="http://cb"):
            await handler.start(
                message_id="msg_1",
                conversation_id="conv_1",
                user_id="user_1",
                content=[],
                params={"model": "nano-banana", "num_images": 0},
                metadata=metadata,
            )

        assert adapter.call_count == 1


class TestImageHandlerPartialFailure:
    """测试部分 API 调用失败"""

    @pytest.fixture
    def db(self):
        db = MockImageDB()
        db.set_users([{
            "id": "user_1", "credits": 1000, "status": "active",
        }])
        return db

    @pytest.fixture
    def handler(self, db):
        return ImageHandler(db)

    @pytest.fixture
    def metadata(self):
        return TaskMetadata(client_task_id="client_1")

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_image_adapter")
    @patch("config.kie_models.calculate_image_cost")
    async def test_partial_failure_continues(self, mock_cost, mock_factory, handler, db, metadata):
        """测试：部分失败时继续创建其余 task"""
        mock_cost.return_value = {"user_credits": 20}
        # index=1 和 index=3 失败
        adapter = MockImageAdapter(fail_indices={1, 3})
        mock_factory.return_value = adapter

        with patch.object(handler, '_build_callback_url', return_value="http://cb"):
            with patch("services.handlers.image_handler.asyncio.sleep", new_callable=AsyncMock):
                result = await handler.start(
                    message_id="msg_1",
                    conversation_id="conv_1",
                    user_id="user_1",
                    content=[],
                    params={"model": "nano-banana", "num_images": 4},
                    metadata=metadata,
                )

        assert adapter.call_count == 4  # 全部尝试
        assert len(db._inserted_tasks) == 4  # 每个 Provider 尝试都先落本地 task
        assert [row["external_task_id"] for row in db._inserted_tasks] == [
            "ext_task_0", None, "ext_task_2", None,
        ]
        assert [row["status"] for row in db.rows["credit_transactions"]] == [
            "pending", "refunded", "pending", "refunded",
        ]

    @pytest.mark.asyncio
    async def test_local_task_is_saved_before_provider_and_then_bound(self, db, metadata):
        """Provider 返回的外部 ID 应回填同一条预先创建的本地 task。"""
        handler = ImageHandler(db)
        adapter = MockImageAdapter()
        handler._lock_credits = MagicMock(wraps=handler._lock_credits)
        handler._save_task = MagicMock(wraps=handler._save_task)
        before_send = []

        async def send(**kwargs):
            before_send.append(deepcopy(db._inserted_tasks))
            return await MockImageAdapter.generate(adapter, **kwargs)

        adapter.generate = send

        result = await handler._create_single_task(
            adapter=adapter,
            index=0,
            batch_id="batch_1",
            generate_kwargs={"prompt": "test", "wait_for_result": False},
            message_id="msg_1",
            conversation_id="conv_1",
            user_id="user_1",
            model_id="test-model",
            per_image_credits=5,
            params={},
            prompt="test",
            metadata=metadata,
        )

        assert result == "ext_task_0"
        local_task_id = handler._lock_credits.call_args.kwargs["task_id"]
        save_kwargs = handler._save_task.call_args.kwargs
        assert save_kwargs["local_task_id"] == local_task_id
        assert save_kwargs["task_id"] == local_task_id
        assert save_kwargs["defer_external_task_id"] is True
        [saved], = before_send
        assert saved["id"] == local_task_id and saved["external_task_id"] is None
        assert saved["request_params"]["_legacy_dispatch_v1"]["phase"] == "submitting"
        (bound_id, receipt), = [(key, row) for key, row in db.updates if row.get("external_task_id")]
        assert bound_id == local_task_id
        assert receipt["external_task_id"] == "ext_task_0"
        assert receipt["request_params"]["_legacy_dispatch_v1"]["phase"] == "accepted"

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_image_adapter")
    @patch("config.kie_models.calculate_image_cost")
    async def test_all_failure_raises(self, mock_cost, mock_factory, handler, db, metadata):
        """测试：全部失败时抛异常"""
        mock_cost.return_value = {"user_credits": 20}
        adapter = MockImageAdapter(fail_indices={0, 1, 2, 3})
        mock_factory.return_value = adapter

        with patch.object(handler, '_build_callback_url', return_value="http://cb"):
            with patch("services.handlers.image_handler.asyncio.sleep", new_callable=AsyncMock):
                with pytest.raises(Exception, match="图片生成服务暂时不可用"):
                    await handler.start(
                        message_id="msg_1",
                        conversation_id="conv_1",
                        user_id="user_1",
                        content=[],
                        params={"model": "nano-banana", "num_images": 4},
                        metadata=metadata,
                    )


class TestImageHandlerBatchFields:
    """测试 batch_id 和 image_index 在 task_data 中"""

    @pytest.fixture
    def db(self):
        db = MockImageDB()
        db.set_users([{
            "id": "user_1", "credits": 1000, "status": "active",
        }])
        return db

    @pytest.fixture
    def handler(self, db):
        return ImageHandler(db)

    @pytest.fixture
    def metadata(self):
        return TaskMetadata(client_task_id="client_1")

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_image_adapter")
    @patch("config.kie_models.calculate_image_cost")
    async def test_task_data_has_batch_fields(self, mock_cost, mock_factory, handler, db, metadata):
        """测试：保存的 task 包含 image_index 和 batch_id"""
        mock_cost.return_value = {"user_credits": 10}
        adapter = MockImageAdapter()
        mock_factory.return_value = adapter

        with patch.object(handler, '_build_callback_url', return_value="http://cb"):
            with patch("services.handlers.image_handler.asyncio.sleep", new_callable=AsyncMock):
                await handler.start(
                    message_id="msg_1",
                    conversation_id="conv_1",
                    user_id="user_1",
                    content=[],
                    params={"model": "nano-banana", "num_images": 2},
                    metadata=metadata,
                )

        assert len(db._inserted_tasks) == 2

        task_0 = db._inserted_tasks[0]
        task_1 = db._inserted_tasks[1]

        # batch_id 相同且非空
        assert task_0["batch_id"] is not None
        assert task_0["batch_id"] == task_1["batch_id"]

        # image_index 不同
        assert task_0["image_index"] == 0
        assert task_1["image_index"] == 1

        # 类型正确
        assert task_0["type"] == "image"
        assert task_1["type"] == "image"

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_image_adapter")
    @patch("config.kie_models.calculate_image_cost")
    async def test_single_image_also_has_batch_id(self, mock_cost, mock_factory, handler, db, metadata):
        """测试：单图也有 batch_id（统一路径）"""
        mock_cost.return_value = {"user_credits": 5}
        adapter = MockImageAdapter()
        mock_factory.return_value = adapter

        with patch.object(handler, '_build_callback_url', return_value="http://cb"):
            await handler.start(
                message_id="msg_1",
                conversation_id="conv_1",
                user_id="user_1",
                content=[],
                params={"model": "nano-banana", "num_images": 1},
                metadata=metadata,
            )

        assert len(db._inserted_tasks) == 1
        assert db._inserted_tasks[0]["batch_id"] is not None
        assert db._inserted_tasks[0]["image_index"] == 0


class TestBuildTaskDataMultiImage:
    """测试 _build_task_data 的 image_index/batch_id 参数"""

    @pytest.fixture
    def handler(self):
        return ImageHandler(MockImageDB())

    def test_build_task_data_with_batch_fields(self, handler):
        """测试：_build_task_data 包含 image_index 和 batch_id"""
        metadata = TaskMetadata(client_task_id="client_1")

        task_data = handler._build_task_data(
            task_id="ext_1",
            message_id="msg_1",
            conversation_id="conv_1",
            user_id="user_1",
            task_type="image",
            status="pending",
            model_id="nano-banana",
            request_params={"prompt": "cat"},
            metadata=metadata,
            image_index=2,
            batch_id="batch_abc",
        )

        assert task_data["image_index"] == 2
        assert task_data["batch_id"] == "batch_abc"

    def test_build_task_data_without_batch_fields(self, handler):
        """测试：_build_task_data 不传 batch 字段时为 None"""
        metadata = TaskMetadata(client_task_id="client_1")

        task_data = handler._build_task_data(
            task_id="ext_1",
            message_id="msg_1",
            conversation_id="conv_1",
            user_id="user_1",
            task_type="chat",
            status="running",
            model_id="gpt-4",
            request_params={"prompt": "hello"},
            metadata=metadata,
        )

        # 非图片任务不应有 batch 字段（或为 None）
        assert task_data.get("image_index") is None
        assert task_data.get("batch_id") is None


# ============ 错误处理改造测试 ============


class TestImageHandlerErrorHandling:
    """任务预落库和 _refund_credits 失败场景"""

    def _make_handler(self):
        db = MagicMock()
        handler = ImageHandler(db=db)
        return handler, db

    @pytest.mark.asyncio
    async def test_pre_save_failure_does_not_crash(self):
        """任务预落库失败 → 不调用 Provider，退积分 + 返回 None

        任务必须在 Provider 调用前落库，避免外部任务已创建但本地没有映射。
        """
        handler, db = self._make_handler()

        # Provider 不应在本地 task 预落库失败时被调用
        mock_adapter = MagicMock()
        mock_adapter.generate = AsyncMock()
        mock_adapter.close = AsyncMock()
        mock_adapter.provider = MagicMock(value="kie")

        # _lock_credits 成功
        handler._lock_credits = MagicMock(return_value="tx_1")

        # 任务预落库失败
        handler._save_task = MagicMock(side_effect=Exception("DB down"))
        # _refund_credits 应被调用
        handler._refund_credits = MagicMock()

        # 不应触发 Provider 重试
        handler._attempt_image_sync_retry = AsyncMock()

        metadata = TaskMetadata(client_task_id="client_1")

        result = await handler._create_single_task(
            adapter=mock_adapter,
            index=0,
            batch_id="batch_1",
            generate_kwargs={"prompt": "test", "wait_for_result": False},
            message_id="msg_1",
            conversation_id="conv_1",
            user_id="user_1",
            model_id="test-model",
            per_image_credits=5,
            params={},
            prompt="test",
            metadata=metadata,
        )

        # 返回 None（task 未落库 → 不该传给 batch_completion）
        assert result is None
        # _save_task 被调用（虽然失败了）
        handler._save_task.assert_called_once()
        mock_adapter.generate.assert_not_awaited()
        # 必须退积分，避免积分永久锁定
        handler._refund_credits.assert_called_once_with("tx_1")

    @pytest.mark.asyncio
    async def test_refund_failure_in_api_error_path_no_crash(self):
        """API 失败 + refund 也失败 → 不崩溃"""
        db = MockImageDB()
        db.set_users([{"id": "user_1", "credits": 1000, "status": "active"}])
        handler = ImageHandler(db)
        mock_adapter = MockImageAdapter(fail_indices={0})

        # _refund_credits 也失败
        handler._refund_credits = MagicMock(side_effect=Exception("refund DB down"))

        # 不触发 smart mode 重试
        handler._attempt_image_sync_retry = AsyncMock(return_value=None)

        metadata = TaskMetadata(client_task_id="client_1")

        # 不崩溃，返回 None
        result = await handler._create_single_task(
            adapter=mock_adapter,
            index=0,
            batch_id="batch_1",
            generate_kwargs={"prompt": "test", "wait_for_result": False},
            message_id="msg_1",
            conversation_id="conv_1",
            user_id="user_1",
            model_id="test-model",
            per_image_credits=5,
            params={},
            prompt="test",
            metadata=metadata,
        )

        assert result is None
        assert mock_adapter.call_count == 1
        handler._refund_credits.assert_called_once_with(db._inserted_tasks[0]["credit_transaction_id"])
        assert db._inserted_tasks[0]["status"] == "failed"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


@pytest.mark.asyncio
@pytest.mark.parametrize('ratio,batch_ratio,enabled', [('1:1', None, True), ('16:9', None, False), ('1:1', '3:4', False)])
async def test_taobao_option_is_task_metadata_and_does_not_change_model_request(ratio, batch_ratio, enabled):
    db = MockImageDB()
    db.set_users([{'id': 'user_1', 'credits': 1000, 'status': 'active'}])
    handler = ImageHandler(db)
    adapter = MockImageAdapter()
    params = {'model': 'nano-banana', 'aspect_ratio': ratio, 'taobao_main_image': True}
    if batch_ratio:
        params['_batch_prompts'] = [{'prompt': 'product photo', 'aspect_ratio': batch_ratio}]
    with patch('services.adapters.factory.create_image_adapter', return_value=adapter), \
         patch('config.kie_models.calculate_image_cost', return_value={'user_credits': 5}) as cost, \
         patch.object(handler, '_build_callback_url', return_value='http://cb'):
        await handler.start('msg_1', 'conv_1', 'user_1', [], params, TaskMetadata())
    assert len(db._inserted_tasks) == adapter.call_count == 1
    assert db._inserted_tasks[0]['request_params']['taobao_main_image'] is enabled
    assert 'taobao_main_image' not in adapter.generate_calls[0]
    assert cost.call_args.kwargs['image_count'] == 1
    params['taobao_main_image'] = False
    assert db._inserted_tasks[0]['request_params']['taobao_main_image'] is enabled


@pytest.mark.parametrize('selected', [True, False])
def test_legacy_image_completion_and_error_keep_taobao_option(selected):
    handler = ImageHandler(MockImageDB())
    extra = handler._extract_extra_gen_params({'request_params': {'aspect_ratio': '1:1', 'taobao_main_image': selected}})
    assert extra['taobao_main_image'] is selected


@pytest.mark.asyncio
async def test_single_retry_uses_original_batch_index_prompt_and_references():
    db = MockImageDB()
    db.set_users([{'id': 'user_1', 'credits': 1000, 'status': 'active'}])
    handler = ImageHandler(db)
    adapter = MockImageAdapter()
    params = {'model': 'nano-banana', 'operation': 'regenerate_single', 'image_index': 2,
              'num_images': 3, '_batch_prompts': [
                  {'prompt': 'first'}, {'prompt': 'second'},
                  {'prompt': 'third original method', 'aspect_ratio': '4:3', 'image_urls': ['original-third-image']},
              ]}
    with patch('services.adapters.factory.create_image_adapter', return_value=adapter), \
         patch('config.kie_models.calculate_image_cost', return_value={'user_credits': 5}), \
         patch.object(handler, '_build_callback_url', return_value='http://cb'):
        await handler.start('msg_1', 'conv_1', 'user_1', [], params, TaskMetadata(client_task_id='retry'))
    assert len(adapter.generate_calls) == 1
    assert adapter.generate_calls[0]['prompt'] == 'third original method'
    assert adapter.generate_calls[0]['image_urls'] == ['original-third-image']
    assert db._inserted_tasks[0]['image_index'] == 2
