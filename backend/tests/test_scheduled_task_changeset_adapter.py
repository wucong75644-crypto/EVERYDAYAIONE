from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.changeset.contracts import ChangeSetContext, CommitRequest, PreflightResult
from services.changeset.repository import ChangeSetIdempotencyConflict
from services.changeset.risk import RiskLevel
from services.planner import PlanCandidate, PlanRelease
from services.scheduler.scheduled_task_change_adapter import (
    ScheduledTaskChangeError,
    ScheduledTaskChangeAdapter,
    ScheduledTaskChangeSetService,
    build_scheduled_task_diff,
)


@pytest.fixture
def memory_resume(monkeypatch):
    """The in-memory adapter tests do not run SQL. Lock tests use a real PG cluster."""
    from contextlib import nullcontext
    monkeypatch.setattr(ScheduledTaskChangeAdapter, '_resume_transaction', lambda self: nullcontext(self.db))
    monkeypatch.setattr(ScheduledTaskChangeAdapter, '_lock_resume', lambda *_: True)
    monkeypatch.setattr('services.websocket_manager.active_task_identity', lambda *_: True)


class _Db:
    def __init__(self, rows=None, rpc_data=None):
        self.rows = rows or []
        self.rpc_data = rpc_data or {"outcome": "updated", "new_revision": 3}

    def table(self, _name):
        builder = MagicMock()
        for method in ("select", "eq", "limit", "is_"):
            getattr(builder, method).return_value = builder
        builder.execute.return_value = SimpleNamespace(data=deepcopy(self.rows))
        return builder

    def rpc(self, _name, _params):
        result = MagicMock()
        result.execute.return_value = SimpleNamespace(data=self.rpc_data)
        return result


class _Repo:
    def __init__(self):
        self.row = {
            "id": "cs1", "org_id": "org1", "resource_type": "scheduled_task",
            "resource_id": "task1", "operation": "pause", "base_revision": "2",
            "base_snapshot": {}, "proposed_snapshot": {}, "patch": [], "diff": {},
            "risk_level": "low", "policy_snapshot": {}, "plan_snapshot": {},
            "tool_policy_snapshot": {}, "check_summary": {}, "status": "draft",
            "idempotency_key": "key", "revision": 0,
        }
        self.checks = []

    def create(self, payload):
        self.row = {
            **self.row, **payload, "id": "cs1", "status": "draft",
            "created_by": payload.get("actor_id"),
        }
        return deepcopy(self.row)

    def get(self, _id, _org):
        return deepcopy(self.row)

    def get_by_idempotency_key(self, *, org_id, idempotency_key):
        if self.row.get("org_id") == org_id and self.row.get("idempotency_key") == idempotency_key:
            return deepcopy(self.row)
        return None

    def transition(self, *, next_status, **_kwargs):
        self.row["status"] = next_status
        return deepcopy(self.row)

    def enrich_proposal(self, **kwargs):
        self.row.update({
            "proposed_snapshot": deepcopy(kwargs["proposed_snapshot"]),
            "patch": deepcopy(kwargs["patch"]),
            "diff": deepcopy(kwargs["diff"]),
            "risk_level": kwargs["risk_level"],
            "policy_snapshot": deepcopy(kwargs["policy_snapshot"]),
            "plan_snapshot": deepcopy(kwargs["plan_snapshot"]),
            "tool_policy_snapshot": deepcopy(kwargs["tool_policy_snapshot"]),
            "check_summary": deepcopy(kwargs["check_summary"]),
        })
        return deepcopy(self.row)

    def record_check(self, **kwargs):
        self.checks.append(kwargs)
        return kwargs

    def list_checks(self, *_args):
        return deepcopy(self.checks)


class _RacingRepo(_Repo):
    def get_by_idempotency_key(self, *, org_id, idempotency_key):
        return None

    def create(self, payload):
        self.row = {
            **self.row, **payload, "id": "cs1", "status": "draft",
            "created_by": payload.get("actor_id"),
        }
        raise ChangeSetIdempotencyConflict(
            "idempotency key is already bound to another ChangeSet",
            existing=self.row,
        )


def _release():
    return PlanRelease.create(
        PlanCandidate(
            target={}, input_contract={}, output_contract={}, steps=(), candidate_tools=(),
            verification_conditions=(), risk_info={},
        ), tool_policy={"allowed_tools": [], "required_tools": []}, policy_version="policy.v1",
    )


def test_diff_has_machine_patch_and_required_user_sections():
    patch, diff = build_scheduled_task_diff(
        {"name": "旧", "prompt": "旧指令", "cron_expr": "0 9 * * *", "push_target": {"type": "web"}},
        {"name": "新", "prompt": "新指令", "cron_expr": "0 10 * * *", "push_target": {"type": "web"}},
        operation="update",
    )
    assert patch
    for key in ("frequency", "time", "task_instruction", "tool_scope", "data_scope", "recipient", "next_run_at"):
        assert key in diff
    assert diff["frequency"]["changed"] is True


@pytest.mark.asyncio
async def test_adapter_commit_uses_fixed_rpc_and_returns_conflict():
    db = _Db(rpc_data={"outcome": "conflict", "reason": "base_revision_mismatch", "current_revision": 4})
    adapter = ScheduledTaskChangeAdapter(db, user_id="u1", org_id="org1")
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="update", base_revision="3", base_snapshot={}, proposed_snapshot={"name": "n"},
        patch=(), diff={}, policy_snapshot={}, plan_snapshot={}, tool_policy_snapshot={},
    )
    from services.changeset.contracts import AuthorizationResult
    with patch.object(adapter, "authorize", AsyncMock(return_value=AuthorizationResult(True, {}))):
        result = await adapter.commit(CommitRequest(context=context, idempotency_key="k"))
    assert result.applied is False
    assert result.conflict["current_revision"] == 4


@pytest.mark.asyncio
async def test_duplicate_create_replays_without_replanning():
    repo = _Repo()
    db = _Db()
    service = ScheduledTaskChangeSetService(db, user_id="u1", org_id="org1")
    service._build_release = AsyncMock(return_value=_release())
    service.adapter.preflight = AsyncMock(return_value=PreflightResult(
        True, {"full_run": False, "mode": "deterministic_read_only"}, (),
    ))
    definition = {
        "name": "日报", "prompt": "查询淘宝销售额", "timezone": "Asia/Shanghai",
        "push_target": {"type": "web", "user_id": "u1"},
        "schedule_type": "daily", "cron_expr": "0 9 * * *",
    }
    with patch("services.scheduler.scheduled_task_change_adapter.ChangeSetRepository", return_value=repo), \
         patch("services.permissions.checker.check_permission", new=AsyncMock(return_value=True)):
        first = await service.propose(
            operation="create", proposed_snapshot=definition, idempotency_key="same-key",
        )
        second = await service.propose(
            operation="create", proposed_snapshot=definition, idempotency_key="same-key",
        )

    assert first["id"] == second["id"] == "cs1"
    assert service._build_release.await_count == 1


@pytest.mark.asyncio
async def test_begin_persists_draft_before_background_planning():
    repo = _Repo()
    repo.row["idempotency_key"] = "other-key"
    db = _Db()
    service = ScheduledTaskChangeSetService(db, user_id="u1", org_id="org1")
    service._build_release = AsyncMock(return_value=_release())
    definition = {
        "name": "日报", "prompt": "查询淘宝销售额", "timezone": "Asia/Shanghai",
        "push_target": {"type": "web", "user_id": "u1"},
        "schedule_type": "daily", "cron_expr": "0 9 * * *",
    }
    scheduled: list[object] = []

    def schedule(coro):
        scheduled.append(coro)
        return MagicMock()

    with patch("services.scheduler.scheduled_task_change_adapter.ChangeSetRepository", return_value=repo), \
         patch("services.permissions.checker.check_permission", new=AsyncMock(return_value=True)), \
         patch("asyncio.create_task", side_effect=schedule):
        result = await service.begin(
            operation="create", proposed_snapshot=definition, idempotency_key="new-key",
        )

    assert result["id"] == "cs1"
    assert result["status"] == "draft"
    service._build_release.assert_not_awaited()
    assert scheduled
    scheduled[0].close()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", [False, True])
async def test_complete_enriches_same_changeset_and_notifies_client(recovery):
    repo = _Repo()
    repo.row.update({
        "operation": "create", "status": "draft", "base_snapshot": {},
        "proposed_snapshot": {
            "name": "日报", "prompt": "查询淘宝销售额", "timezone": "Asia/Shanghai",
            "push_target": {"type": "web", "user_id": "u1"},
            "schedule_type": "daily", "cron_expr": "0 9 * * *",
        },
        "policy_snapshot": {}, "patch": [], "diff": {},
    })
    if recovery:
        repo.row["recovery_of_id"] = "failed-create"
        repo.row["policy_snapshot"] = {"submission": {"mode": "apply_if_allowed"}}
    db = _Db()
    service = ScheduledTaskChangeSetService(db, user_id="u1", org_id="org1")
    service._build_release = AsyncMock(return_value=_release())
    service.adapter.preflight = AsyncMock(return_value=PreflightResult(
        True, {"full_run": False, "mode": "deterministic_read_only"}, (),
    ))
    with patch("services.scheduler.scheduled_task_change_adapter.ChangeSetRepository", return_value=repo), \
         patch("services.permissions.checker.check_permission", new=AsyncMock(return_value=True)), \
         patch("services.websocket_manager.ws_manager.send_to_user", new=AsyncMock()) as notify:
        await service.complete("cs1")

    assert repo.row["id"] == "cs1"
    assert repo.row["status"] == "awaiting_approval"
    assert "submission" not in repo.row["policy_snapshot"]
    service._build_release.assert_awaited_once()
    service.adapter.preflight.assert_awaited_once()
    assert repo.row["plan_snapshot"]
    notify.assert_awaited_once_with(
        "u1", {"type": "changeset_updated", "payload": {"change_set_id": "cs1", "status": "awaiting_approval"}},
        org_id="org1",
    )


@pytest.mark.asyncio
async def test_idempotency_key_collision_is_a_safe_conflict():
    repo = _Repo()
    repo.row["idempotency_key"] = "same-key"
    repo.row["created_by"] = "u1"
    repo.row["resource_id"] = "fixed-resource"
    db = _Db()
    service = ScheduledTaskChangeSetService(db, user_id="u1", org_id="org1")
    definition = {
        "name": "日报", "prompt": "不同请求", "timezone": "Asia/Shanghai",
        "push_target": {"type": "web", "user_id": "u1"},
        "schedule_type": "daily", "cron_expr": "0 9 * * *",
    }
    with patch("services.scheduler.scheduled_task_change_adapter.ChangeSetRepository", return_value=repo):
        with pytest.raises(ScheduledTaskChangeError) as exc_info:
            await service.propose(
                operation="create", resource_id="fixed-resource",
                proposed_snapshot=definition, idempotency_key="same-key",
            )
    assert getattr(exc_info.value, "status_code", None) == 409


@pytest.mark.asyncio
async def test_concurrent_duplicate_create_replays_database_winner():
    repo = _RacingRepo()
    db = _Db()
    service = ScheduledTaskChangeSetService(db, user_id="u1", org_id="org1")
    service._build_release = AsyncMock(return_value=_release())
    service.adapter.preflight = AsyncMock(return_value=PreflightResult(
        True, {"full_run": False, "mode": "deterministic_read_only"}, (),
    ))
    definition = {
        "name": "日报", "prompt": "查询淘宝销售额", "timezone": "Asia/Shanghai",
        "push_target": {"type": "web", "user_id": "u1"},
        "schedule_type": "daily", "cron_expr": "0 9 * * *",
    }
    with patch("services.scheduler.scheduled_task_change_adapter.ChangeSetRepository", return_value=repo), \
         patch("services.permissions.checker.check_permission", new=AsyncMock(return_value=True)):
        result = await service.propose(
            operation="create", proposed_snapshot=definition, idempotency_key="same-key",
        )

    assert result["id"] == "cs1"
    assert service._build_release.await_count == 1


@pytest.mark.asyncio
async def test_all_mutating_operations_create_changeset_without_old_draft_write():
    repo = _Repo()
    db = _Db(rows=[{"id": "task1", "org_id": "org1", "user_id": "u1", "revision": 2, "status": "paused"}])
    service = ScheduledTaskChangeSetService(db, user_id="u1", org_id="org1")
    service._build_release = AsyncMock(return_value=_release())
    service.adapter.preflight = AsyncMock(return_value=PreflightResult(
        True, {"full_run": False, "mode": "deterministic_read_only"}, (),
    ))
    with patch("services.scheduler.scheduled_task_change_adapter.ChangeSetRepository", return_value=repo), \
         patch("services.permissions.checker.check_permission", new=AsyncMock(return_value=True)):
        for operation in ("create", "update", "pause", "resume", "delete"):
            base = {} if operation == "create" else db.rows[0]
            proposed = {"name": "日报", "prompt": "查询", "timezone": "Asia/Shanghai", "push_target": {"type": "web", "user_id": "u1"}, "schedule_type": "daily", "cron_expr": "0 9 * * *", "next_run_at": "2030-01-01T01:00:00+00:00"}
            if operation not in {"create", "update"}:
                proposed = {**base, "next_run_at": "2030-01-01T01:00:00+00:00"}
            row = await service.propose(
                operation=operation, resource_id=None if operation == "create" else "task1",
                base_snapshot=base, proposed_snapshot=proposed,
            )
            assert row["status"] == "awaiting_approval"
    assert repo.checks


@pytest.mark.asyncio
async def test_revision_conflict_is_rejected_before_commit():
    db = _Db(rows=[{"id": "task1", "org_id": "org1", "revision": 9, "status": "paused"}])
    adapter = ScheduledTaskChangeAdapter(db, user_id="u1", org_id="org1")
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="update", base_revision="8", base_snapshot={}, proposed_snapshot={},
        patch=(), diff={}, policy_snapshot={},
    )
    result = await adapter.validate(SimpleNamespace(context=context))
    assert result.passed is False
    assert "base_revision_conflict" in result.reasons


@pytest.mark.asyncio
async def test_normalize_rejects_invalid_schedule_without_writing():
    adapter = ScheduledTaskChangeAdapter(_Db(), user_id="u1", org_id="org1")
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="update", base_revision="1", base_snapshot={}, proposed_snapshot={},
        patch=(), diff={}, policy_snapshot={},
    )
    with pytest.raises(ValueError, match="cron_expr 无效"):
        await adapter.normalize(SimpleNamespace(
            context=context,
            proposed_snapshot={
                "name": "日报", "prompt": "查询", "timezone": "Asia/Shanghai",
                "push_target": {"type": "web", "user_id": "u1"},
                "schedule_type": "cron", "cron_expr": "not-cron",
            },
        ))


@pytest.mark.asyncio
async def test_normalize_completes_create_definition_before_planning():
    adapter = ScheduledTaskChangeAdapter(_Db(), user_id="u1", org_id="org1")
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="create", base_revision="0", base_snapshot={}, proposed_snapshot={},
        patch=(), diff={}, policy_snapshot={},
    )
    result = await adapter.normalize(SimpleNamespace(
        context=context,
        proposed_snapshot={
            "name": "日报", "prompt": "查询订单", "timezone": "Asia/Shanghai",
            "push_target": {"type": "web", "user_id": "u1"},
            "schedule_type": "daily", "time_str": "09:00",
        },
    ))

    assert result.proposed_snapshot["max_credits"] == 10
    assert result.proposed_snapshot["retry_count"] == 1
    assert result.proposed_snapshot["timeout_sec"] == 180
    assert result.proposed_snapshot["template_file"] is None
    assert result.proposed_snapshot["cron_expr"] == "0 9 * * *"


@pytest.mark.asyncio
async def test_normalize_update_merges_hidden_limits_from_current_task():
    adapter = ScheduledTaskChangeAdapter(_Db(), user_id="u1", org_id="org1")
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="update", base_revision="7", base_snapshot={
            "name": "旧日报", "prompt": "旧查询", "timezone": "Asia/Shanghai",
            "push_target": {"type": "web", "user_id": "u1"},
            "schedule_type": "daily", "cron_expr": "0 9 * * *",
            "max_credits": 42, "retry_count": 3, "timeout_sec": 240,
        }, proposed_snapshot={}, patch=(), diff={}, policy_snapshot={},
    )
    result = await adapter.normalize(SimpleNamespace(
        context=context,
        proposed_snapshot={"name": "新日报", "prompt": "新查询"},
    ))

    assert result.proposed_snapshot["name"] == "新日报"
    assert result.proposed_snapshot["max_credits"] == 42
    assert result.proposed_snapshot["retry_count"] == 3
    assert result.proposed_snapshot["timeout_sec"] == 240
    assert result.proposed_snapshot["cron_expr"] == "0 9 * * *"


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency", [None, ""])
async def test_missing_frequency_is_rejected_with_user_facing_message(frequency):
    db = _Db()
    adapter = ScheduledTaskChangeAdapter(db, user_id="u1", org_id="org1")
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="create", base_revision="0", base_snapshot={}, proposed_snapshot={},
        patch=(), diff={}, policy_snapshot={},
    )
    with pytest.raises(ScheduledTaskChangeError, match="^请选择执行频率$"):
        await adapter.normalize(SimpleNamespace(context=context, proposed_snapshot={
            "name": "日报", "prompt": "查询昨天付款订单数", "time_str": "08:00",
            "schedule_type": frequency, "push_target": {"type": "wecom_user", "wecom_userid": "wx1"},
        }))


@pytest.mark.asyncio
@pytest.mark.parametrize("step,reason", [
    ({"tools": ["web_search"], "required": "false"}, "第 1 步 required 必须是布尔值"),
    ({"tools": []}, "第 1 步缺少执行工具"),
    ({"tools": ["private-input"]}, "第 1 步工具不在允许范围内"),
])
async def test_planning_failure_preserves_safe_reason_before_preflight(step, reason):
    from services.scheduler.scheduled_task_workflow import validate_plan

    repo = _Repo()
    repo.row.update(operation="create", proposed_snapshot={"prompt": "private-input"})
    repo.transition = MagicMock(wraps=repo.transition)
    service = ScheduledTaskChangeSetService(_Db(), user_id="u1", org_id="org1")
    service.adapter.preflight = AsyncMock()

    async def plan(**kwargs):
        return validate_plan(
            {"objective": "private-input", "allowed_tools": ["web_search"], "steps": [step]},
            available_tools={"web_search"}, timeout_sec=180,
        )

    with (
        patch("services.scheduler.scheduled_task_change_adapter.ChangeSetRepository", return_value=repo),
        patch("services.scheduler.scheduled_task_workflow.create_plan", plan),
        patch("services.websocket_manager.ws_manager.send_to_user", AsyncMock()),
    ):
        await service.complete("cs1")

    failure = repo.transition.call_args.kwargs
    assert failure["event_type"] == "planning_failed"
    assert failure["next_status"] == "failed"
    assert failure["payload"]["error_message"] == reason
    assert "private-input" not in str(failure["payload"])
    service.adapter.preflight.assert_not_awaited()


@pytest.mark.parametrize("case", ["expired", "missing_policy", "revoked", "valid", "missing_revision", "zero"])
async def test_resume_proposal_preflight_preserves_time_and_checks_scope(case):
    db = _Db(rows=[{"id": "task1", "revision": 3, "status": "paused",
                    "push_target": {"type": "web", "user_id": "u1"}}])
    if case == "missing_revision":
        db.rows[0].pop("revision")
    elif case == "zero":
        db.rows[0]["revision"] = 0
    query = db.table("scheduled_tasks")
    db.table = MagicMock(return_value=query)
    adapter = ScheduledTaskChangeAdapter(db, user_id="u1", org_id="org1")
    adapter._check_execution_scope = AsyncMock(return_value=("denied",) if case == "revoked" else ())
    run_at = "2000-01-01T00:00:00Z" if case == "expired" else "2099-01-01T00:00:00Z"
    value = {"schedule_type": "once", "run_at": run_at, "next_run_at": run_at,
             "execution_policy": {} if case == "missing_policy" else {"version": 1, "allowed_tools": ["file_search"]}}
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="resume", base_revision="0" if case in {"missing_revision", "zero"} else "3",
        base_snapshot=dict(value), proposed_snapshot=value,
        patch=(), diff={}, policy_snapshot={"submission": {"mode": "proposal"}},
    )
    result = await adapter.preflight(SimpleNamespace(context=context))
    query.select.assert_called_once_with("id, revision, status, user_id, org_id, push_target")
    assert result.passed is (case in {"valid", "zero"})
    assert value["next_run_at"] == run_at
    if case in {"valid", "revoked"}:
        adapter._check_execution_scope.assert_awaited_once()


@pytest.mark.parametrize("case", [
    "expired", "crossed", "naive", "retimed", "scope_revoked", "edit_revoked",
    "missing", "malformed", "valid", "duplicate", "conflict",
])
async def test_resume_commit_checks_frozen_time_without_blocking_receipts(case, memory_resume):
    from datetime import datetime, timezone

    revision = {"missing": None, "malformed": True, "duplicate": 4, "conflict": 4}.get(case, 3)
    outcome = case if case in {"duplicate", "conflict"} else "resumed"
    db = _Db(rows=[{"revision": revision, "user_id": "u1"}], rpc_data={"outcome": outcome})
    db.rpc = MagicMock(wraps=db.rpc)
    adapter = ScheduledTaskChangeAdapter(db, user_id="u1", org_id="org1")
    when = "2035-01-01T09:00:00+00:00"
    clock = [datetime(2035, 1, 1, 8, tzinfo=timezone.utc)]
    if case in {"expired", "duplicate", "conflict"}:
        clock[0] = datetime.fromisoformat(when)

    async def check_scope(*args):
        if case == "crossed":
            clock[0] = datetime.fromisoformat(when)
        return ("revoked",) if case == "scope_revoked" else ()

    adapter._check_execution_scope = AsyncMock(side_effect=check_scope)
    base = {"schedule_type": "once", "run_at": when}
    proposed = dict(base, next_run_at=when, execution_policy={"version": 1, "allowed_tools": ["file_search"]})
    if case == "naive":
        proposed["next_run_at"] = when[:19]
    if case == "retimed":
        proposed["run_at"] = proposed["next_run_at"] = "2035-01-01T10:00:00Z"
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="resume", base_revision="3", base_snapshot=base, proposed_snapshot=proposed,
        patch=(), diff={}, policy_snapshot={},
    )
    with patch("services.permissions.checker.check_permission", AsyncMock(return_value=case != "edit_revoked")), \
         patch("services.scheduler.scheduled_task_change_adapter.datetime", wraps=datetime) as dates:
        dates.now.side_effect = lambda tz: clock[0]
        result = await adapter.commit(CommitRequest(context=context, idempotency_key="original"))
    if case in {"valid", "duplicate", "conflict"}:
        db.rpc.assert_called_once()
        assert db.rpc.call_args.args[1]["p_definition"]["next_run_at"] == when
        assert db.rpc.call_args.args[1]["p_idempotency_key"] == "original"
        assert result.applied is (case != "conflict")
        if case != "valid":
            adapter._check_execution_scope.assert_not_awaited()
    else:
        db.rpc.assert_not_called()
        assert not result.applied
        assert result.conflict["reason"] == {
            "missing": "resume_revision_invalid", "malformed": "resume_revision_invalid",
            "edit_revoked": "permission_revoked", "scope_revoked": "revoked",
        }.get(case, "resume_time_invalid")


@pytest.mark.parametrize("case", ["web", "bound", "unbound", "other", "group", "allowed", "replay"])
async def test_resume_uses_live_recipient_and_current_actor(case, memory_resume):
    target = {
        "web": {"type": "web", "user_id": "editor"},
        "other": {"type": "web", "user_id": "owner"},
        "bound": {"type": "wecom_user", "wecom_userid": "wx"},
        "unbound": {"type": "wecom_user", "wecom_userid": "wx"},
    }.get(case, {"type": "wecom_group", "chat_id": "group"})
    row = {"id": "task1", "revision": 4 if case == "replay" else 3, "user_id": "owner",
           "org_id": "org1", "push_target": target}
    db = _Db(rows=[row], rpc_data={"outcome": "duplicate" if case == "replay" else "resumed"})
    db.rpc = MagicMock(wraps=db.rpc)
    mapping = _Db(rows=[{"wecom_userid": "wx"}] if case == "bound" else []).table("wecom_user_mappings")
    tasks = db.table
    db.table = lambda name: mapping if name == "wecom_user_mappings" else tasks(name)
    adapter = ScheduledTaskChangeAdapter(db, user_id="editor", org_id="org1")
    adapter._check_execution_scope = AsyncMock(return_value=())
    snapshot = {"schedule_type": "daily", "next_run_at": "2099-01-01T00:00:00Z",
                "push_target": {"type": "web", "user_id": "editor"},
                "execution_policy": {"version": 1, "allowed_tools": ["file_search"]}}
    context = ChangeSetContext(
        id="cs1", org_id="org1", resource_type="scheduled_task", resource_id="task1",
        operation="resume", base_revision="3", base_snapshot=dict(snapshot), proposed_snapshot=snapshot,
        patch=(), diff={}, policy_snapshot={},
    )
    granted = True

    async def permission(database, actor, org, key, resource):
        assert database is db and (actor, org, resource) == ("editor", "org1", row)
        assert key in {"task.edit", "task.push_to_others"}
        return key == "task.edit" or granted

    with patch("services.permissions.checker.check_permission", side_effect=permission) as check:
        if case != "replay":
            assert (await adapter.preflight(SimpleNamespace(context=context))).passed
            granted = case == "allowed"
            assert (await adapter.preflight(SimpleNamespace(context=context))).passed is (
                case in {"web", "bound", "allowed"}
            )
        else:
            granted = False
        check.reset_mock()
        result = await adapter.commit(CommitRequest(context=context, idempotency_key="original"))
    assert [c.args[3] for c in check.await_args_list] == (
        ["task.edit"] if case in {"web", "bound", "replay"} else ["task.edit", "task.push_to_others"]
    )
    assert result.applied is (case in {"web", "bound", "allowed", "replay"})
    assert db.rpc.call_count == int(result.applied)
    if case in {"bound", "unbound"}:
        assert {c.args for c in mapping.eq.call_args_list} == {
            ("org_id", "org1"), ("user_id", "editor"), ("wecom_userid", "wx"),
        }


@pytest.mark.parametrize("version", [None, True, "1", 2])
async def test_old_archive_card_cannot_be_confirmed(version):
    from fastapi import HTTPException
    from api.routes.change_sets import confirm_change_set
    from services.scheduler.scheduled_task_change_adapter import build_change_set_approval_actions

    row = {"id": "card", "resource_type": "scheduled_task", "operation": "delete", "status": "awaiting_approval",
           "diff": {"archive_contract_version": version}}
    assert [a["action"] for a in build_change_set_approval_actions(row)] == ["reject"]
    with patch("api.routes.change_sets._get_owned", return_value=row), \
         patch("api.routes.change_sets.ChangeSetService.confirm", AsyncMock()) as confirm:
        with pytest.raises(HTTPException) as exc:
            await confirm_change_set("card", "user", SimpleNamespace(org_id="org"), _Db(), _Db())
        assert exc.value.status_code == 409
        confirm.assert_not_awaited()
    _, row["diff"] = build_scheduled_task_diff({}, {}, operation="delete")
    assert row["diff"]["archive_contract_version"] == 1
    assert [a["action"] for a in build_change_set_approval_actions(row)] == ["confirm", "reject"]
