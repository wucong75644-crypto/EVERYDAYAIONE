"""定时任务 REST API 路由测试

覆盖：
- 创建（含 cron 校验、权限检查）
- 列表（按权限自动过滤）
- 详情/暂停/恢复/删除/立即执行
- 自然语言解析
"""
from __future__ import annotations
import sys
from pathlib import Path

backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient


# ════════════════════════════════════════════════════════
# Fake DB
# ════════════════════════════════════════════════════════

class FakeQueryBuilder:
    def __init__(self, data=None):
        self._data = data if isinstance(data, list) else ([data] if data else [])
        self._is_single = False
        self._limit = None
        self._is_delete = False
        self._is_update = False

    def select(self, *a, **kw): return self
    def insert(self, data, **kw): return self
    def update(self, data, **kw):
        self._is_update = True
        return self
    def delete(self):
        self._is_delete = True
        return self
    @property
    def not_(self):
        self._not = True
        return self
    def is_(self, column, value):
        self._data = [r for r in self._data if (r.get(column) is not None) == getattr(self, "_not", False)]
        return self
    def eq(self, *a): return self
    def in_(self, *a): return self
    def order(self, *a, **kw): return self
    def limit(self, n):
        self._limit = n
        return self
    def single(self):
        self._is_single = True
        return self

    def execute(self):
        r = MagicMock()
        if self._is_single:
            r.data = self._data[0] if self._data else None
        elif self._is_delete or self._is_update:
            r.data = []
        else:
            r.data = self._data[: self._limit] if self._limit else self._data
        return r


class FakeDB:
    def __init__(self):
        self.pool = MagicMock()
        self._tables: dict = {}
        self._rpc_responses: dict = {}
        self.rpc_calls: list[tuple[str, dict | None]] = []

    def add(self, name, data):
        self._tables.setdefault(name, []).append(FakeQueryBuilder(data))

    def add_rpc(self, name, data):
        self._rpc_responses[name] = data

    def table(self, name):
        items = self._tables.get(name, [])
        if items:
            return items.pop(0)
        return FakeQueryBuilder([])

    def rpc(self, name, params=None):
        self.rpc_calls.append((name, params))
        result = MagicMock()
        result.execute.return_value = MagicMock(
            data=self._rpc_responses.get(name, [])
        )
        return result


def _build_app(db, user_id="user_1", org_id="org_1", with_perm=True):
    """构建 mock app"""
    from api.routes.scheduled_tasks import router
    from api.deps import get_current_user_id, get_org_context, get_scoped_db, OrgContext
    from core.database import get_db

    app = FastAPI()
    app.include_router(router, prefix="/api")

    from main import register_exception_handlers
    register_exception_handlers(app)

    app.dependency_overrides[get_current_user_id] = lambda: user_id
    app.dependency_overrides[get_org_context] = lambda: OrgContext(
        user_id=user_id, org_id=org_id, org_role="member"
    )
    app.dependency_overrides[get_scoped_db] = lambda: db
    app.dependency_overrides[get_db] = lambda: db

    return app


# ════════════════════════════════════════════════════════
# 1. POST /scheduled-tasks/drafts 规划与预检
# ════════════════════════════════════════════════════════

class TestCreateTaskDraft:

    @staticmethod
    async def _ready_preflight(**kwargs):
        """让路由测试聚焦输入校验与权限，不在这里重复 Agent 预检覆盖。"""
        return {
            "id": "draft_1",
            "status": "ready",
            "config_hash": "a" * 64,
            "definition": kwargs["definition"],
            "latest_preflight": {"status": "passed"},
        }

    def test_create_success(self):
        db = FakeDB()
        # 创建后没有查询，只是 insert
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.scheduled_task_workflow.create_draft_and_preflight",
            new=self._ready_preflight,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "每日销售日报",
                "prompt": "查询昨日销售",
                "cron_expr": "0 9 * * *",
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["status"] == "ready"
        assert data["definition"]["name"] == "每日销售日报"
        assert data["definition"]["cron_expr"] == "0 9 * * *"

    def test_create_no_permission(self):
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=False),
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "test",
                "prompt": "test",
                "cron_expr": "0 9 * * *",
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })
        assert resp.status_code == 403

    def test_create_invalid_cron(self):
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "test",
                "prompt": "test",
                "cron_expr": "invalid",
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })
        assert resp.status_code == 400

    def test_create_member_cannot_push_to_group(self):
        """member 职位推送到群聊 → 403（缺 task.push_to_others）"""
        db = FakeDB()
        app = _build_app(db)

        async def fake_check(db_, user_id_, org_id_, code, *a, **kw):
            return code != "task.push_to_others"

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=fake_check,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "test",
                "prompt": "test",
                "cron_expr": "0 9 * * *",
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })
        assert resp.status_code == 403
        assert "管理职位" in resp.json()["detail"]

    def test_create_member_can_push_to_self_via_web(self):
        """member 推送到 web 自己 → 200（不需要 push_to_others）"""
        db = FakeDB()
        app = _build_app(db, user_id="user_1")

        async def fake_check(db_, user_id_, org_id_, code, *a, **kw):
            # member 没有 task.push_to_others
            return code != "task.push_to_others"

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=fake_check,
        ), patch(
            "services.scheduler.scheduled_task_workflow.create_draft_and_preflight",
            new=self._ready_preflight,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "test",
                "prompt": "test",
                "cron_expr": "0 9 * * *",
                "push_target": {"type": "web", "user_id": "user_1"},
            })
        assert resp.status_code == 200

    def test_create_daily_via_schedule_type(self):
        """schedule_type=daily + time_str → 自动组装 cron"""
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.scheduled_task_workflow.create_draft_and_preflight",
            new=self._ready_preflight,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "每天 9 点",
                "prompt": "test",
                "schedule_type": "daily",
                "time_str": "09:00",
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["definition"]["schedule_type"] == "daily"
        assert data["definition"]["cron_expr"] == "0 9 * * *"

    def test_create_weekly_multi_days(self):
        """schedule_type=weekly + 多个 weekdays"""
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.scheduled_task_workflow.create_draft_and_preflight",
            new=self._ready_preflight,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "周一三五日报",
                "prompt": "test",
                "schedule_type": "weekly",
                "time_str": "09:00",
                "weekdays": [1, 3, 5],
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["definition"]["schedule_type"] == "weekly"
        assert data["definition"]["cron_expr"] == "0 9 * * 1,3,5"
        assert data["definition"]["weekdays"] == [1, 3, 5]

    def test_create_monthly(self):
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.scheduled_task_workflow.create_draft_and_preflight",
            new=self._ready_preflight,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "每月 15 日",
                "prompt": "test",
                "schedule_type": "monthly",
                "time_str": "09:00",
                "day_of_month": 15,
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["definition"]["schedule_type"] == "monthly"
        assert data["definition"]["cron_expr"] == "0 9 15 * *"
        assert data["definition"]["day_of_month"] == 15

    def test_create_once(self):
        """schedule_type=once + run_at → 单次任务，cron_expr 为 None"""
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.scheduled_task_workflow.create_draft_and_preflight",
            new=self._ready_preflight,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "今晚 22:00",
                "prompt": "test",
                "schedule_type": "once",
                "run_at": "2099-04-15T22:00:00+08:00",
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["definition"]["schedule_type"] == "once"
        assert data["definition"]["cron_expr"] is None
        assert data["definition"]["run_at"] is not None

    def test_create_once_in_past_rejected(self):
        """单次任务的 run_at 是过去时间 → 400"""
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "test",
                "prompt": "test",
                "schedule_type": "once",
                "run_at": "2000-01-01T09:00:00+08:00",  # 远古时间
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })
        assert resp.status_code == 400
        assert "执行时间" in resp.json()["detail"]

    def test_create_once_missing_run_at(self):
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "test",
                "prompt": "test",
                "schedule_type": "once",
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })
        assert resp.status_code == 400
        assert "run_at" in resp.json()["detail"]

    def test_create_weekly_missing_weekdays(self):
        db = FakeDB()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/drafts", json={
                "name": "test",
                "prompt": "test",
                "schedule_type": "weekly",
                "time_str": "09:00",
                "push_target": {"type": "wecom_group", "chatid": "x"},
            })
        assert resp.status_code == 400

    def test_direct_create_is_rejected_to_prevent_preflight_bypass(self):
        app = _build_app(FakeDB())

        resp = TestClient(app).post("/api/scheduled-tasks", json={
            "name": "禁止直建", "prompt": "test", "cron_expr": "0 9 * * *",
            "push_target": {"type": "wecom_group", "chatid": "x"},
        })

        assert resp.status_code == 409
        assert "规划与安全试跑" in resp.json()["detail"]

    def test_changeset_entry_returns_stable_projection(self):
        db = FakeDB()
        app = _build_app(db)
        with patch(
            "api.routes.scheduled_tasks._propose_task_change",
            new=AsyncMock(return_value={"id": "cs-1", "status": "draft"}),
        ) as propose, patch(
            "api.routes.change_sets._to_dto",
            return_value={"id": "cs-1", "status": "draft", "diff": {}, "checks": []},
        ):
            response = TestClient(app).post("/api/scheduled-tasks/changesets", json={
                "operation": "pause", "task_id": "task-1", "definition": {},
            })

        assert response.status_code == 200
        assert response.json()["data"]["status"] == "draft"
        propose.assert_awaited_once()


class TestTaskRevisionDraft:
    def test_patch_creates_a_revision_draft_without_directly_changing_the_task(self):
        db = FakeDB()
        task = {
            "id": "task-1", "org_id": "org_1", "user_id": "user_1",
            "name": "旧日报", "prompt": "旧指令", "schedule_type": "daily",
            "cron_expr": "0 9 * * *", "timezone": "Asia/Shanghai",
            "push_target": {"type": "web", "user_id": "user_1"},
            "max_credits": 10, "retry_count": 1, "timeout_sec": 180,
        }
        db.add("scheduled_tasks", [task])
        app = _build_app(db)

        async def revision_preflight(**kwargs):
            return {
                "id": "draft-revision", "status": "ready", "config_hash": "a" * 64,
                "source_task_id": kwargs["source_task_id"], "definition": kwargs["definition"],
            }

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.scheduled_task_workflow.create_draft_and_preflight",
            new=revision_preflight,
        ):
            response = TestClient(app).patch("/api/scheduled-tasks/task-1", json={"name": "新日报"})

        assert response.status_code == 200
        data = response.json()["data"]
        assert data["source_task_id"] == "task-1"
        assert data["definition"]["name"] == "新日报"
        assert task["name"] == "旧日报"


# ════════════════════════════════════════════════════════
# 1.5 _is_push_to_self 辅助函数单测（覆盖 4 个分支）
# ════════════════════════════════════════════════════════

class TestIsPushToSelf:
    """直接单测 _is_push_to_self，避免只靠 HTTP 集成测试覆盖"""

    def test_web_target_self(self):
        from api.routes.scheduled_tasks import _is_push_to_self
        db = FakeDB()
        target = {"type": "web", "user_id": "user_zhangsan"}
        assert _is_push_to_self(db, "user_zhangsan", target) is True

    def test_web_target_other(self):
        from api.routes.scheduled_tasks import _is_push_to_self
        db = FakeDB()
        target = {"type": "web", "user_id": "user_lisi"}
        assert _is_push_to_self(db, "user_zhangsan", target) is False

    def test_wecom_user_self(self):
        from api.routes.scheduled_tasks import _is_push_to_self
        db = FakeDB()
        # 当前用户的 wecom_user_mappings 中存在该 wecom_userid
        db.add("wecom_user_mappings", [{"wecom_userid": "ww_zhangsan"}])
        target = {"type": "wecom_user", "wecom_userid": "ww_zhangsan"}
        assert _is_push_to_self(db, "user_zhangsan", target) is True

    def test_wecom_user_other(self):
        from api.routes.scheduled_tasks import _is_push_to_self
        db = FakeDB()
        # 当前用户的 wecom_user_mappings 中没有该 wecom_userid
        db.add("wecom_user_mappings", [])
        target = {"type": "wecom_user", "wecom_userid": "ww_other"}
        assert _is_push_to_self(db, "user_zhangsan", target) is False

    def test_wecom_user_missing_userid(self):
        from api.routes.scheduled_tasks import _is_push_to_self
        db = FakeDB()
        target = {"type": "wecom_user"}  # 缺 wecom_userid
        assert _is_push_to_self(db, "user_zhangsan", target) is False

    def test_wecom_group_never_self(self):
        from api.routes.scheduled_tasks import _is_push_to_self
        db = FakeDB()
        target = {"type": "wecom_group", "chatid": "group_xxx"}
        assert _is_push_to_self(db, "user_zhangsan", target) is False

    def test_multi_target_never_self(self):
        from api.routes.scheduled_tasks import _is_push_to_self
        db = FakeDB()
        target = {"type": "multi", "targets": []}
        assert _is_push_to_self(db, "user_zhangsan", target) is False

    def test_invalid_target_type(self):
        from api.routes.scheduled_tasks import _is_push_to_self
        db = FakeDB()
        # 不是 dict
        assert _is_push_to_self(db, "user_zhangsan", None) is False
        assert _is_push_to_self(db, "user_zhangsan", "invalid") is False


# ════════════════════════════════════════════════════════
# 2. GET /scheduled-tasks 列表
# ════════════════════════════════════════════════════════

class TestListTasks:

    def test_list_returns_tasks(self):
        db = FakeDB()
        tasks = [
            {
                "id": "t1", "user_id": "user_1", "org_id": "org_1",
                "name": "任务1", "cron_expr": "0 9 * * *",
                "status": "active", "push_target": {},
                "next_run_at": None, "run_count": 0,
            },
        ]
        tasks[0]["revision"] = 1
        db.add("scheduled_tasks", tasks)
        db.add("scheduled_tasks", tasks)
        # creator enrichment 需要的查询
        db.add("users", [])
        db.add("org_member_assignments", [])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "api.routes.scheduled_tasks.apply_data_scope",
            side_effect=lambda db, q, *a, **kw: q,
        ):
            client = TestClient(app)
            with patch("services.websocket_manager.active_task_identity", return_value=True):
                resp = client.get("/api/scheduled-tasks")

        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1
        assert body["data"][0]["name"] == "任务1"
        assert body["data"][0]["cron_readable"] == "每天 09:00"

    def test_list_view_mine(self):
        db = FakeDB()
        db.add("scheduled_tasks", [])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            client = TestClient(app)
            resp = client.get("/api/scheduled-tasks?view=mine")
        assert resp.status_code == 200


# ════════════════════════════════════════════════════════
# 3. 任务操作（pause/resume/delete/run）
# ════════════════════════════════════════════════════════

class TestTaskOperations:

    def _make_task_db(self):
        db = FakeDB()
        task = {
            "id": "t1", "user_id": "user_1", "org_id": "org_1",
            "name": "测试", "cron_expr": "0 9 * * *",
            "timezone": "Asia/Shanghai",
            "status": "active", "push_target": {},
            "next_run_at": "2026-04-12T01:00:00Z", "run_count": 0,
        }
        return db, task

    def test_pause_task(self):
        db, task = self._make_task_db()
        db.add("scheduled_tasks", [task])
        # 第二次查询返回任务（用于 update 链）
        db.add("scheduled_tasks", [task])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "api.routes.scheduled_tasks._propose_task_change",
            new=AsyncMock(return_value={}),
        ), patch(
            "api.routes.change_sets._to_dto",
            return_value={},
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/t1/pause")
        assert resp.status_code == 200

    def test_pause_no_permission(self):
        db, task = self._make_task_db()
        db.add("scheduled_tasks", [task])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=False),
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/t1/pause")
        assert resp.status_code == 403

    def test_pause_not_found(self):
        db = FakeDB()
        db.add("scheduled_tasks", [])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/nonexistent/pause")
        assert resp.status_code == 404

    def test_resume_task(self):
        db, task = self._make_task_db()
        task["status"] = "paused"
        db.add("scheduled_tasks", [task])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "api.routes.scheduled_tasks._propose_task_change",
            new=AsyncMock(return_value={}),
        ), patch(
            "api.routes.change_sets._to_dto",
            return_value={},
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/t1/resume")
        assert resp.status_code == 200

    def test_resume_once_task_uses_its_run_at_without_cron(self):
        db, task = self._make_task_db()
        task.update({
            "status": "paused",
            "schedule_type": "once",
            "cron_expr": None,
            "run_at": "2030-01-01T09:00:00+08:00",
        })
        db.add("scheduled_tasks", [task])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "api.routes.scheduled_tasks._propose_task_change",
            new=AsyncMock(return_value={}),
        ), patch(
            "api.routes.change_sets._to_dto",
            return_value={},
        ):
            resp = TestClient(app).post("/api/scheduled-tasks/t1/resume")

        assert resp.status_code == 200

    def test_delete_task(self):
        db, task = self._make_task_db()
        db.add("scheduled_tasks", [task])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "api.routes.scheduled_tasks._propose_task_change",
            new=AsyncMock(return_value={}),
        ), patch(
            "api.routes.change_sets._to_dto",
            return_value={},
        ):
            client = TestClient(app)
            resp = client.delete("/api/scheduled-tasks/t1")
        assert resp.status_code == 200

    def test_run_now_no_execute_permission(self):
        db, task = self._make_task_db()
        db.add("scheduled_tasks", [task])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=False),
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/t1/run")
        assert resp.status_code == 403

    def test_run_now_claims_atomically_before_starting_executor(self):
        db, task = self._make_task_db()
        db.add("scheduled_tasks", [task])
        db.add_rpc("claim_scheduled_task_now", {
            "outcome": "claimed",
            "previous_status": "active",
            "task": task,
        })
        app = _build_app(db)

        def capture_task(coro):
            coro.close()
            return MagicMock()

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch("asyncio.create_task", side_effect=capture_task) as create_task:
            resp = TestClient(app).post("/api/scheduled-tasks/t1/run")

        assert resp.status_code == 200
        assert db.rpc_calls == [("claim_scheduled_task_now", {
            "p_task_id": "t1", "p_org_id": "org_1",
        })]
        assert create_task.called

    def test_run_now_rejects_task_already_claimed_by_scheduler(self):
        db, task = self._make_task_db()
        db.add("scheduled_tasks", [task])
        db.add_rpc("claim_scheduled_task_now", {"outcome": "already_running"})
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            resp = TestClient(app).post("/api/scheduled-tasks/t1/run")

        assert resp.status_code == 409


# ════════════════════════════════════════════════════════
# 4. 自然语言解析
# ════════════════════════════════════════════════════════

class TestRunsAndChatTargets:
    """新增端点测试：/runs 和 /chat-targets"""

    @pytest.fixture(autouse=True)
    def active_identity(self):
        # The real identity lookup is exercised against PostgreSQL in test_scheduled_delivery_history.
        with patch("services.websocket_manager.active_task_identity", return_value=True) as active:
            yield active

    def test_inactive_run_viewer_is_denied_before_task_lookup(self, active_identity):
        active_identity.return_value = False
        db, _ = self._make_task_db_with_runs()
        response = TestClient(_build_app(db)).get("/api/scheduled-tasks/t1/runs")
        active_identity.assert_called_once_with(db, "user_1", "org_1")
        assert response.status_code == 403
        assert len(db._tables["scheduled_tasks"]) == 1
        db.pool.connection.assert_not_called()

    def _make_task_db_with_runs(self):
        db = FakeDB()
        task = {
            "id": "t1", "user_id": "user_1", "org_id": "org_1",
            "name": "测试", "cron_expr": "0 9 * * *",
            "timezone": "Asia/Shanghai",
            "status": "active", "push_target": {},
            "next_run_at": None, "run_count": 0,
        }
        task["revision"] = 1
        db.add("scheduled_tasks", [task])
        return db, task

    def test_list_runs_returns_history(self):
        db, _task = self._make_task_db_with_runs()
        db.add("scheduled_tasks", [_task])
        # 任务存在性查询会返回 task
        runs = [
            {
                "id": "r1", "task_id": "t1", "org_id": "org_1",
                "status": "success", "started_at": "2026-04-11T01:00:00Z",
                "finished_at": "2026-04-11T01:00:12Z",
                "duration_ms": 12000,
                "result_summary": "销售额 10w",
                "result_files": [
                    {"kind": "table", "title": "订单", "columns": ["平台"], "rows": [{"平台": "A"}]},
                    {"kind": "chart", "title": "趋势", "option": {"series": []}},
                    {"kind": "file", "url": "/report.csv", "name": "report.csv"},
                    {"url": "/legacy.csv", "name": "legacy.csv"},
                ],
                "credits_used": 3, "tokens_used": 1500,
            },
        ]
        db.add("scheduled_task_runs", runs)
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            client = TestClient(app)
            resp = client.get("/api/scheduled-tasks/t1/runs")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["data"]) == 1
        assert body["data"][0]["status"] == "success"
        assert body["data"][0]["credits_used"] == 3
        blocks = body["data"][0]["content_blocks"]
        assert [block["type"] for block in blocks] == ["table", "chart", "file", "file"]
        assert blocks[0]["rows"] == [{"平台": "A"}]
        assert blocks[-1]["url"] == "/legacy.csv"
        assert body["data"][0]["result_files"] == runs[0]["result_files"]


    def test_run_delivery_receipts_are_batched_and_owner_only(self):
        for actor in ("user_1", "auditor"):
            db, original = self._make_task_db_with_runs()
            db.add("scheduled_tasks", [original])
            db.add("scheduled_task_runs", [
                dict(id=key, task_id="t1", org_id="org_1", result_message_id="other-private-message")
                for key in ("r1", "r2")
            ])
            execute = db.pool.connection.return_value.__enter__.return_value.execute
            execute.return_value.fetchall.return_value = [
                dict(id="secret", target_context={"type": "wecom_group", "chatid": "private"},
                     run_id=key, status="delivered", evidence=None, attempt_count=1, saved=False)
                for key in ("r1", "r2")
            ]
            with patch("api.routes.scheduled_tasks.check_permission", new=AsyncMock(return_value=True)):
                response = TestClient(_build_app(db, user_id=actor)).get("/api/scheduled-tasks/t1/runs")
            assert response.status_code == 200
            assert "private" not in response.text and "secret" not in response.text
            rows = response.json()["data"]
            if actor == "user_1":
                execute.assert_called_once()
                assert execute.call_args.args[1][-1] == ["r1", "r2"]
                assert all(row["deliveries"] == [{"channel": "wecom_group", "state": "unknown"}]
                           for row in rows)
            else:
                execute.assert_not_called()
                assert all("deliveries" not in row for row in rows)

    def test_list_runs_no_permission_returns_403(self):
        db, _task = self._make_task_db_with_runs()
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=False),
        ):
            client = TestClient(app)
            resp = client.get("/api/scheduled-tasks/t1/runs")
        assert resp.status_code == 403

    def test_list_runs_task_not_found(self):
        db = FakeDB()
        db.add("scheduled_tasks", [])
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ):
            client = TestClient(app)
            resp = client.get("/api/scheduled-tasks/nonexistent/runs")
        assert resp.status_code == 404

    def test_list_chat_targets_returns_active_targets(self):
        db = FakeDB()
        targets = [
            {
                "chatid": "chat_a", "chat_type": "group",
                "chat_name": "运营群", "last_active": "2026-04-11T10:00:00Z",
            },
            {
                "chatid": "user_b", "chat_type": "single",
                "chat_name": "张三", "last_active": "2026-04-10T15:30:00Z",
            },
        ]
        db.add("wecom_chat_targets", targets)
        app = _build_app(db)

        client = TestClient(app)
        resp = client.get("/api/scheduled-tasks/chat-targets")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["data"]) == 2
        assert body["data"][0]["chat_name"] == "运营群"

    def test_list_chat_targets_empty(self):
        db = FakeDB()
        db.add("wecom_chat_targets", [])
        app = _build_app(db)

        client = TestClient(app)
        resp = client.get("/api/scheduled-tasks/chat-targets")

        assert resp.status_code == 200
        assert resp.json()["data"] == []

    def test_run_now_executes_immediately(self):
        db, task = self._make_task_db_with_runs()
        db.add_rpc("claim_scheduled_task_now", {
            "outcome": "claimed",
            "previous_status": "active",
            "task": task,
        })
        app = _build_app(db)

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.task_executor.ScheduledTaskExecutor"
        ) as mock_exec_cls:
            mock_executor = MagicMock()
            mock_executor.execute = AsyncMock(return_value=None)
            mock_exec_cls.return_value = mock_executor

            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/t1/run")

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert "已开始执行" in body["message"]


class TestParseNL:
    """parse_nl_task 路由 — 走 LLM 解析或兜底，返回结构化字段"""

    def test_daily_inferred(self):
        db = FakeDB()
        app = _build_app(db)

        # mock LLM 返回每日类型
        async def fake_parse(text, tz="Asia/Shanghai"):
            return {
                "name": "每日销售日报",
                "prompt": "汇总并推送销售日报",
                "schedule_type": "daily",
                "time_str": "09:00",
            }

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.task_nl_parser.parse_task_nl",
            new=fake_parse,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/parse", json={
                "text": "每天9点推送销售日报"
            })
        body = resp.json()["data"]
        assert body["schedule_type"] == "daily"
        assert body["time_str"] == "09:00"
        assert body["cron_readable"] == "每天 09:00"

    def test_weekly_inferred(self):
        db = FakeDB()
        app = _build_app(db)

        async def fake_parse(text, tz="Asia/Shanghai"):
            return {
                "name": "经营周报",
                "prompt": "汇总并推送经营周报",
                "schedule_type": "weekly",
                "time_str": "09:00",
                "weekdays": [1],
            }

        with patch(
            "api.routes.scheduled_tasks.check_permission",
            new=AsyncMock(return_value=True),
        ), patch(
            "services.scheduler.task_nl_parser.parse_task_nl",
            new=fake_parse,
        ):
            client = TestClient(app)
            resp = client.post("/api/scheduled-tasks/parse", json={
                "text": "每周一推经营周报"
            })
        body = resp.json()["data"]
        assert body["schedule_type"] == "weekly"
        assert body["weekdays"] == [1]
        assert body["cron_readable"] == "每周一 09:00"


def test_legacy_parse_failure_preserves_form_with_422_and_no_schedule_write():
    from services.scheduler.task_definition_input import TaskDefinitionInputError
    db = FakeDB()
    app = _build_app(db)
    with patch('api.routes.scheduled_tasks.check_permission', AsyncMock(return_value=True)), patch(
        'services.scheduler.task_nl_parser.parse_task_nl', AsyncMock(side_effect=TaskDefinitionInputError('已有内容已保留'))):
        response = TestClient(app).post('/api/scheduled-tasks/parse', json={'text':'每周一上午给我订单日报'})
    assert response.status_code == 422
    assert response.json()['detail'] == '已有内容已保留'


class TestConfirmFrozenSchedule:
    path = "/api/scheduled-tasks/drafts/d1/confirm"

    @pytest.mark.parametrize("revision", [False, True])
    @pytest.mark.parametrize("fields,cron,expected", [
        (dict(schedule_type="daily", time_str="00:17"), "17 0 * * *", "2030-02-01T00:17"),
        (dict(schedule_type="weekly", time_str="08:43", weekdays=[5, 1]), "43 8 * * 1,5", "2030-02-01T08:43"),
        (dict(schedule_type="monthly", time_str="08:43", day_of_month=31), "43 8 31 * *", "2030-03-31T08:43"),
        (dict(schedule_type="cron", cron_expr="*/15 * * * *"), "*/15 * * * *", "2030-02-01T00:00"),
        (dict(schedule_type="once", run_at="2030-02-02T11:12:00+09:00"), None, "2030-02-02T11:12"),
    ])
    def test_confirm(self, revision, fields, cron, expected):
        from copy import deepcopy
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import time_machine
        from services.scheduler.scheduled_task_workflow import stable_json_hash

        db = FakeDB()
        client = TestClient(_build_app(db))
        task = dict(id="t1", user_id="user_1", name="日报", prompt="查询",
                    timezone="Asia/Tokyo", push_target=dict(type="web", user_id="user_1"))

        async def preflight(**kwargs):
            definition = kwargs["definition"]
            return dict(id="d1", definition=definition, config_hash=stable_json_hash(definition),
                        source_task_id=kwargs.get("source_task_id"))

        with patch("api.routes.scheduled_tasks.check_permission", new=AsyncMock(return_value=True)), \
             patch("services.scheduler.scheduled_task_workflow.create_draft_and_preflight", new=preflight):
            with time_machine.travel("2030-01-01T00:00:00+00:00", tick=False):
                if revision:
                    db.add("scheduled_tasks", [{**task, **fields, "cron_expr": cron}])
                    result = client.patch("/api/scheduled-tasks/t1", json={"name": "新日报"})
                else:
                    result = client.post("/api/scheduled-tasks/drafts", json={**task, **fields})
            assert result.status_code == 200
            draft = result.json()["data"]
            frozen = deepcopy(draft)
            definition = draft["definition"]
            assert "time_str" not in definition and definition["cron_expr"] == cron
            db.add("scheduled_task_drafts", [draft])
            if revision:
                db.add("scheduled_tasks", [task])
            db.add_rpc("confirm_scheduled_task_draft", dict(outcome="updated" if revision else "created", task_id="t1"))
            db.add("scheduled_tasks", [dict(task, **definition)])
            with time_machine.travel("2030-01-31T14:59:00+00:00", tick=False):
                response = client.post(self.path, json=dict(config_hash=draft["config_hash"]))
        assert response.status_code == 200
        assert response.json()["data"]["schedule_type"] == fields["schedule_type"]
        (method, args), = db.rpc_calls
        assert method == "confirm_scheduled_task_draft" and draft == frozen
        assert args["p_config_hash"] == frozen["config_hash"]
        target = datetime.fromisoformat(expected).replace(tzinfo=ZoneInfo("Asia/Tokyo"))
        assert args["p_next_run_at"] == target.astimezone(timezone.utc).isoformat()

    @pytest.mark.parametrize("changes", [
        dict(cron_expr=None), dict(cron_expr="*/5 9 * * *"), dict(cron_expr="0 9 1 * *"),
        dict(schedule_type="weekly", cron_expr="0 9 * * 1,3", weekdays=[1]),
        dict(schedule_type="weekly", cron_expr="0 9 * * 1", weekdays=[1, 8]),
        dict(schedule_type="monthly", cron_expr="0 9 31 * *", day_of_month=30),
        dict(schedule_type="monthly", cron_expr="0 9 32 * *", day_of_month=32),
        dict(schedule_type="once", cron_expr=None, run_at="2000-01-01T00:00:00Z"),
        dict(schedule_type="cron", cron_expr="invalid"), dict(timezone="Bad/Zone"),
        dict(timezone=""), dict(timezone={}), dict(timezone=True),
    ])
    def test_invalid(self, changes):
        definition = dict(schedule_type="daily", cron_expr="0 9 * * *", timezone="Asia/Tokyo",
                          weekdays=None, day_of_month=None, run_at=None)
        db = FakeDB()
        db.add("scheduled_task_drafts", [dict(config_hash="a"*64, definition={**definition, **changes})])
        with patch("api.routes.scheduled_tasks.check_permission", new=AsyncMock(return_value=True)):
            response = TestClient(_build_app(db)).post(self.path, json=dict(config_hash="a"*64))
        assert response.status_code == 409 and not db.rpc_calls

    @pytest.mark.parametrize("guard,status", [
        ("scope", 404), ("create_denied", 403), ("edit_denied", 403),
        ("hash", 409), ("skills", 409), ("not_ready", 409), ("source_running", 409),
    ])
    def test_confirmation_guards(self, guard, status):
        from services.skills.contracts import SkillError

        db = FakeDB()
        revision = guard in {"edit_denied", "source_running"}
        draft = dict(config_hash="a" * 64, source_task_id="t1" if revision else None,
                     definition=dict(schedule_type="daily", cron_expr="17 0 * * *", timezone="Asia/Tokyo"))
        db.add("scheduled_task_drafts", [] if guard == "scope" else [draft])
        if revision:
            db.add("scheduled_tasks", [dict(id="t1", user_id="user_1")])
        db.add_rpc("confirm_scheduled_task_draft", dict(outcome=guard))
        permission = AsyncMock(return_value=not guard.endswith("_denied"))
        skills = AsyncMock(side_effect=SkillError("SKILL_SCHEDULED_TOOL_DENIED") if guard == "skills" else None)
        with patch("api.routes.scheduled_tasks.check_permission", new=permission), \
             patch("services.skills.scheduled.validate_scheduled_skills", new=skills):
            response = TestClient(_build_app(db)).post(
                self.path, json=dict(config_hash=("b" if guard == "hash" else "a") * 64),
            )
        assert response.status_code == status
        if guard != "scope":
            assert permission.await_args.args[3] == ("task.edit" if revision else "task.create")
        if guard in {"not_ready", "source_running"}:
            (method, args), = db.rpc_calls
            assert method == "confirm_scheduled_task_draft"
            assert (args["p_org_id"], args["p_user_id"]) == ("org_1", "user_1")
        else:
            assert not db.rpc_calls

    @pytest.mark.parametrize("zone", [{}, {"timezone": None}])
    @pytest.mark.parametrize("kind", ["cron", "daily"])
    def test_legacy_timezone(self, kind, zone):
        import time_machine

        db = FakeDB()
        definition = dict(schedule_type=kind, cron_expr="17 0 * * *", **zone)
        db.add("scheduled_task_drafts", [dict(config_hash="a" * 64, definition=definition)])
        db.add_rpc("confirm_scheduled_task_draft", dict(outcome="created", task_id="t1"))
        db.add("scheduled_tasks", [dict(id="t1")])
        with time_machine.travel("2030-01-31T15:59:00+00:00", tick=False), patch(
            "api.routes.scheduled_tasks.check_permission", new=AsyncMock(return_value=True)
        ):
            response = TestClient(_build_app(db)).post(self.path, json=dict(config_hash="a" * 64))
        assert response.status_code == 200
        (method, args), = db.rpc_calls
        assert method == "confirm_scheduled_task_draft"
        assert args["p_next_run_at"] == "2030-01-31T16:17:00+00:00"
        assert definition == dict(schedule_type=kind, cron_expr="17 0 * * *", **zone)


def test_archive_is_summary_only_and_cannot_be_restarted():
    task = dict(id='t1', user_id='user_1', org_id='org_1', name='日报', revision=2, archived_at='2026-01-01T00:00:00Z',
                prompt='private', push_target={'chatid': 'private'}, run_count=1, last_run_at=None)
    run = dict(id='r1', task_id='t1', status='success', result_message_id='private', result_files=['private'],
               error_message='private', observations=['private'], result_text='private')
    db = FakeDB()
    for _ in range(7):
        db.add('scheduled_tasks', [task])
    db.add('scheduled_task_runs', [run])
    client = TestClient(_build_app(db))
    with patch('api.routes.scheduled_tasks.check_permission', AsyncMock(return_value=True)), \
         patch('api.routes.scheduled_tasks.apply_data_scope', side_effect=lambda _db, query, *_: query), \
         patch('services.websocket_manager.active_task_identity', return_value=True):
        listing = client.get('/api/scheduled-tasks?archived=true').json()['data']
        assert set(listing[0]) == {'id','name','archived_at','last_run_at','run_count'}
        assert client.get('/api/scheduled-tasks').json()['data'] == []
        assert client.get('/api/scheduled-tasks/t1').status_code == 404
        assert client.post('/api/scheduled-tasks/t1/run').status_code == 404
        assert client.post('/api/scheduled-tasks/t1/resume').status_code == 404
        history = client.get('/api/scheduled-tasks/t1/runs')
        assert history.json()['data'][0]['archived_at'] == task['archived_at']
        assert 'private' not in history.text
        assert db.rpc_calls == []


def test_archived_view_rechecks_active_identity():
    with patch('api.routes.scheduled_tasks.check_permission', AsyncMock(return_value=True)), \
         patch('services.websocket_manager.active_task_identity', return_value=False):
        client = TestClient(_build_app(FakeDB()))
        assert client.get('/api/scheduled-tasks?archived=true').status_code == 403
        assert client.get('/api/scheduled-tasks/t1/runs').status_code == 403


@pytest.mark.parametrize('change,code', [
    ('archive',409), ('revision',409), ('owner',409), ('organization',409),
    ('lost_grant',403), ('inactive',403), ('missing',409)
])
async def test_run_view_rechecks_after_inflight_projection(change, code):
    import asyncio
    from types import SimpleNamespace
    from fastapi import HTTPException
    from api.routes.scheduled_tasks import list_runs

    task = dict(id='t1', user_id='user_1', org_id='org_1', revision=1, archived_at=None)
    db = FakeDB()
    db.add('scheduled_tasks', [task])
    db.add('scheduled_task_runs', [dict(id='r1',task_id='t1',result_text='private',result_files=[])])
    started, resume = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def project(*_):
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(resume.wait(), loop).result(timeout=3)

    with patch('services.websocket_manager.active_task_identity', side_effect=[True, change != 'inactive']), \
         patch('api.routes.scheduled_tasks.check_permission', AsyncMock(side_effect=[True, change != 'lost_grant'])), \
         patch('services.scheduler.delivery_history.project_run_deliveries', side_effect=project):
        pending = asyncio.create_task(list_runs('t1','user_1',SimpleNamespace(org_id='org_1'),db,db,20))
        await asyncio.wait_for(started.wait(), timeout=3)
        altered = dict(archive={'archived_at':'now'}, revision={'revision':2}, owner={'user_id':'other'},
                       organization={'org_id':'other'}).get(change, {})
        db.add('scheduled_tasks', [] if change == 'missing' else [{**task, **altered}])
        resume.set()
        with pytest.raises(HTTPException) as exc:
            await pending
        assert exc.value.status_code == code and 'private' not in exc.value.detail
