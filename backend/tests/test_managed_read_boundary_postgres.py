"""Managed reads through the real chat adapter, scoped Actor ledger and revision gate."""
import asyncio
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import psycopg
import pytest

from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient
from core.local_db import LocalDBClient
from services.agent.web_search.contracts import SearchResponse
from services.task_execution.contracts import TaskState
from services.task_execution.direct_loop import stage_native_calls
from services.tool_invocation_store import DatabaseToolInvocationStore
from services.tools.catalog import build_capability_catalog
from services.tools.runtime_context import chat_context
from tests.test_skill_composition_postgres import seed
from tests.test_task_execution_postgres import save, task_payload
from tests.test_task_execution_user_changes_postgres import steer
from tests.test_tool_production_integration import ChatHarness, tc

pytest_plugins = ["tests.test_content_objects_postgres"]


@pytest.fixture(scope="module")
def read_db(content_db):
    migration = (Path(__file__).parents[1] / "migrations/239_conversation_actor_production_contract_compat.sql").read_text()
    start = migration.index("CREATE OR REPLACE FUNCTION public.mark_stale_tool_invocation_uncertain(")
    with psycopg.connect(content_db) as c:
        c.execute((Path(__file__).parents[1] / "migrations/393_agent_task_revision_lease.sql").read_text())
        queue = (Path(__file__).parents[1] / "migrations/121_conversation_actor_queue.sql").read_text()
        renew = queue.index("CREATE OR REPLACE FUNCTION renew_generation_lease(")
        c.execute(queue[renew:queue.index("$$;", renew) + 3])
        c.execute(migration[start:migration.index("$$;", start) + 3])
        c.execute("ALTER TABLE organizations ADD COLUMN IF NOT EXISTS features jsonb DEFAULT '{}'")
        c.execute("""CREATE TABLE IF NOT EXISTS org_member_assignments(
            id uuid,user_id uuid,org_id uuid,department_id uuid,position_id uuid,job_title text,
            data_scope text,data_scope_dept_ids uuid[],perm_version int,is_primary boolean)""")
        c.execute("""CREATE TABLE IF NOT EXISTS task_attachment_refs(
            attachment_id uuid,attachment_set_id uuid,turn_id uuid,input_message_id uuid,task_id uuid,org_id uuid)""")
        c.execute("GRANT SELECT ON org_member_assignments,task_attachment_refs TO everydayai")
        c.execute("GRANT UPDATE(id) ON org_member_assignments TO everydayai")
    return content_db


@pytest.fixture
def request_case(read_db, monkeypatch):
    with managed_case(read_db, monkeypatch) as case:
        yield case


@contextmanager
def managed_case(read_db, monkeypatch, *, model_call=None):
    f = seed(read_db)
    org = str(uuid4())
    with psycopg.connect(read_db) as c:
        c.execute("INSERT INTO organizations(id) VALUES(%s)", (org,))
        c.execute("INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)", (org, f["user"]))
        c.execute("UPDATE tasks SET org_id=%s WHERE id=%s", (org, f["task"]))
        c.execute("UPDATE conversations SET org_id=%s WHERE id=%s", (org, f["conv"]))
    dsn = psycopg.conninfo.make_conninfo(read_db, user="everydayai")
    scope = DatabaseScope(f["user"], org, DatabaseAccessKind.RUNTIME)

    def connect():
        c = psycopg.connect(dsn)
        c.execute("SELECT set_config('app.actor_user_id',%s,true),set_config('app.org_id',%s,true),"
                  "set_config('app.access_kind','runtime',true)", (f["user"], org))
        return c

    payload = task_payload(f)
    payload["_task_execution"].update(org_id=org, image_binding_version=3)
    if model_call:
        from dataclasses import replace
        from uuid import UUID
        from services.task_execution.model_directed import record_calls
        from tests.test_model_directed_records import bootstrap
        b = bootstrap()
        b = replace(b, task_id=UUID(f["task"]), actor_user_id=UUID(f["user"]), org_id=UUID(org),
                    conversation_id=UUID(f["conv"]), input_message_id=UUID(f["message"]),
                    execution_identity=b.execution_identity.model_copy(update={"workspace_owner_id": f["user"]}))
        payload["_task_execution"] = record_calls(None, b, [model_call], build_capability_catalog()).model_dump(mode="json")
        payload["_task_direct_seen"] = []
    state = TaskState.model_validate(payload["_task_execution"])
    with connect() as c:
        assert save(c, f, payload)["outcome"] == "saved"
    search = AsyncMock(return_value=SearchResponse(answer="private result"))
    monkeypatch.setattr("services.agent.web_search.service.search_web", search)
    monkeypatch.setattr("services.handlers.chat_tool_mixin.ws_manager.send_to_task_or_user", AsyncMock())
    client = LocalDBClient(dsn, min_size=1, max_size=4)
    db = ScopedDatabaseClient(client, scope)
    store = DatabaseToolInvocationStore(db)
    budget = SimpleNamespace(remaining=30)
    cancel = asyncio.Event()

    handlers = []

    async def run(raw=False, resource_db=None, cache=None, allowed=None, sample=None, operations=None,
                  recovery_only=False, *, ecom_workflow_bound=False):
        h = ChatHarness(resource_db or (client if raw else db), org)
        if resource_db:
            from services.handlers.resource_manifest import build_resource_manifest

            async def load_resources():
                return await asyncio.to_thread(
                    build_resource_manifest, h.db, task_id=f["task"], input_message_id=f["message"],
                    conversation_id=f["conv"], turn_id=f["turn"], org_id=org, input_content=[],
                )

            h._tool_resource_manifest_loader = load_resources
        handlers.append(h)
        h._workspace_user_id = f["user"]
        h._actor_enabled = True
        h._actor_turn_id = f["turn"]
        h._actor_execution_token = f["token"]
        h._actor_invocation_store = DatabaseToolInvocationStore(h.db) if raw or resource_db else store
        h._actor_runtime = SimpleNamespace(task_execution_state=state, task_id=f["task"])
        if operations:
            if len(handlers) > 1:
                h._actor_runtime.task_execution_state = handlers[-2]._actor_runtime.task_execution_state
            h._actor_runtime.task_operation_store = operations
            h._actor_runtime.replay_save_sequence = 0
        if sample:
            name, args, dispatch = sample
            monkeypatch.setattr("services.tools.runtime.build_legacy_handlers",
                                lambda executor: {("legacy", name): dispatch})
        if cache is not None:
            from services.agent.tool_executor import ToolExecutor
            from services.task_execution.native_results import lifecycle_for
            executor = ToolExecutor(
                h.db, f["user"], f["conv"], org, task_id=f["task"], tool_entrypoint="model",
                execution_budget=budget, cancellation_event=cancel, image_execution_token=f["token"],
            )
            h._tool_executor = executor
            executor._task_execution_state = h._actor_runtime.task_execution_state
            executor._handlers["file_search"] = AsyncMock(side_effect=AssertionError("cache miss"))
            runtime = executor.tool_runtime
            if not sample:
                name, args = "file_search", {"scope": "workspace"}
            lifecycle = lifecycle_for(h, runtime.context("original"), runtime.registry, name)
            return await runtime.execute(name, args, call_id="original",
                                         cache=cache, lifecycle=lifecycle)
        calls = [tc(name, args, "original")] if sample else [tc("web_search", {"query": "x"}, "original")]
        context = chat_context(h, permission_mode="auto", user_id=f["user"], conversation_id=f["conv"], task_id=f["task"])
        if not operations:
            candidate, errors = stage_native_calls(h._actor_runtime, SimpleNamespace(execution_context=context),
                                                   calls, build_capability_catalog())
            assert candidate == state and not errors
        item, = await h._execute_tool_calls(calls, f["task"], f["conv"], f["message"], f["user"], 1,
                                            authorized_tool_names=allowed, recovery_only=recovery_only,
                                            ecom_workflow_bound=ecom_workflow_bound,
                                            budget=budget, cancellation_event=cancel)
        assert item[0]["id"] == "original"
        return item[1]

    def change(kind):
        if kind in {"revoke", "resume"}:
            with psycopg.connect(read_db) as c:
                c.execute("UPDATE org_members SET status=%s WHERE org_id=%s",
                          ("inactive" if kind == "revoke" else "active", org))
            if kind == "resume":
                cancel.clear()
                budget.remaining = 30
        elif kind == "budget_handle":
            for h in handlers:
                h._tool_executor.execution_budget = SimpleNamespace(remaining=30)
        elif kind == "narrow":
            for h in handlers:
                h._tool_executor.allowed_tool_names = frozenset({"web_search"})
        elif kind == "permission":
            for h in handlers:
                h._tool_executor.allowed_tool_names = frozenset()
        elif kind == "steer":
            with connect() as c:
                steer(c, f, "停止检索")
        elif kind == "cancel":
            cancel.set()
        elif kind == "timeout":
            budget.remaining = 0

    def status():
        with connect() as c:
            return c.execute("SELECT status FROM tool_invocations WHERE task_id=%s AND tool_call_id='original'",
                             (f["task"],)).fetchall()

    try:
        yield SimpleNamespace(run=run, change=change, status=status, store=store, search=search,
                              facts=f, connect=connect, dsn=dsn, handlers=handlers, org=org,
                              executor=SimpleNamespace(db=db, user_id=f["user"], org_id=org, _task_id=f["task"],
                                                       image_execution_token=f["token"], _task_execution_state=state,
                                                       execution_budget=budget, cancellation_event=cancel))
    finally:
        client.close()


def assert_membership_denial(result):
    assert result.status == "denied"
    assert result.decision.outcome == "deny"
    assert result.decision.reason == "identity_or_authorization_unavailable"
    for text in (result.model_content("chat"), result.display["text"]):
        assert "PL/pgSQL" not in text and "CONTEXT:" not in text
        assert "TASK_REVISION_SCOPE_DENIED" not in text and "private result" not in text


async def test_normal(request_case):
    case = request_case
    result = await case.run()
    assert result.execution.handler_started, repr(result.exception)
    assert (await case.run()).execution.replayed
    assert case.status() == [("succeeded",)]
    case.search.assert_awaited_once()


@pytest.mark.parametrize("point", ["mark_stale", "begin", "lookup"])
@pytest.mark.parametrize("change", ["revoke", "permission", "steer", "cancel", "timeout"])
async def test_blocked_read(request_case, monkeypatch, point, change):
    case = request_case
    original = getattr(DatabaseToolInvocationStore, point)

    observed = []

    def intercept(store, **kwargs):
        # Steer and begin serialize on the same task row. Commit the new
        # instruction before begin takes that lock, never behind our own lock.
        if point == "begin" and change == "steer":
            case.change(change)
        value = original(store, **kwargs)
        observed.append(point)
        if point != "begin" or change != "steer":
            case.change(change)
        return value

    monkeypatch.setattr(DatabaseToolInvocationStore, point, intercept)
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await case.run()
    else:
        result = await case.run()
        assert not result.execution.handler_started and not result.execution.replayed
        assert result.exception is not None
        if change == "revoke":
            assert_membership_denial(result)
        elif change == "steer":
            assert "TASK_USER_CHANGE_REVIEW_REQUIRED" in str(result.exception)
        elif change == "permission":
            assert result.decision.outcome == "deny"
    case.search.assert_not_awaited()
    assert observed == [point]
    assert case.status() == []
    if change != "steer":
        monkeypatch.setattr(DatabaseToolInvocationStore, point, original)
        case.change("resume")
        assert (await case.run()).execution.handler_started
        case.search.assert_awaited_once()


@pytest.mark.parametrize("change", ["none", "permission", "revoke", "steer", "cancel", "timeout", "lease"])
@pytest.mark.parametrize("late", [False, True], ids=["lookup", "begin"])
async def test_replay_boundary(request_case, monkeypatch, change, late):
    case = request_case
    if late:
        # Pause the first request after its miss until an independent instance commits.
        waiting = asyncio.Event()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        lookup = case.store.lookup

        def pause(**kwargs):
            value = lookup(**kwargs)
            if not waiting.is_set():
                loop.call_soon_threadsafe(waiting.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result(5)
            return value

        monkeypatch.setattr(case.store, "lookup", pause)
        task = asyncio.create_task(case.run())
        await asyncio.wait_for(waiting.wait(), 5)
    try:
        assert (await case.run()).execution.handler_started
        if change == "lease":
            delay_delivery(case, monkeypatch)
        name = "begin" if late else "lookup"
        original = getattr(DatabaseToolInvocationStore, name)
        observed = []

        def intercept(store, **kwargs):
            if late and change == "steer":
                case.change(change)
            value = original(store, **kwargs)
            observed.append(value.get("outcome") if late else value["status"])
            if not late or change != "steer":
                case.change(change)
            return value

        monkeypatch.setattr(DatabaseToolInvocationStore, name, intercept)
    finally:
        if late:
            release.set()
    pending = task if late else case.run()
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        result = await pending
        if change == "revoke":
            assert_membership_denial(result)
        assert result.execution.replayed == (change == "none")
        assert (result.exception is None) == (change == "none")
    assert observed == ["replay" if late else "succeeded"]
    case.search.assert_awaited_once()
    assert case.status() == [("succeeded",)]


async def test_default_client(request_case):
    case = request_case
    result = await case.run(raw=True)
    assert result.execution.handler_started, repr(result.exception)
    assert (await case.run(raw=True)).execution.replayed
    case.search.assert_awaited_once()


async def test_two_tasks_share_small_manifest_pool(request_case, read_db, monkeypatch):
    client = LocalDBClient(request_case.dsn, min_size=1, max_size=2)
    client.pool.timeout = .55
    try:
        with managed_case(read_db, monkeypatch) as other:
            results = await asyncio.gather(request_case.run(resource_db=client),
                                           other.run(resource_db=client))
            assert all(r.execution.handler_started for r in results)
            assert request_case.status() == other.status() == [("succeeded",)]
            assert other.search.await_count == 2
    finally:
        client.close()


async def test_manifest_single_connection(request_case):
    case = request_case
    client = LocalDBClient(case.dsn, min_size=1, max_size=1)
    client.pool.timeout = 0.55
    try:
        result = await case.run(resource_db=client)
        assert result.execution.handler_started, repr(result.exception)
        case.search.assert_awaited_once()
    finally:
        client.close()


@pytest.mark.parametrize("change", ["revoke", "steer", "cancel", "timeout"])
async def test_default_client_blocked_on_stale_check(request_case, change):
    case = request_case
    with case.connect() as c:
        c.execute("SELECT id FROM tasks WHERE id=%s FOR UPDATE", (case.facts["task"],))
        task = asyncio.create_task(case.run(raw=True))
        async with asyncio.timeout(5):
            while not c.execute("""SELECT EXISTS (SELECT FROM pg_stat_activity
                WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid))
                AND query LIKE '%mark_stale_tool_invocation_uncertain%')""").fetchone()[0]:
                c.execute("SELECT pg_stat_clear_snapshot()")
                if task.done():
                    pytest.fail(repr(task.result()))
                await asyncio.sleep(0.01)
        if change == "steer":
            steer(c, case.facts, "停止检索")
        else:
            case.change(change)
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert result.exception and not result.execution.handler_started
    assert not case.status()
    case.search.assert_not_awaited()


async def test_cancelling_task_during_registration_rolls_back(request_case, monkeypatch):
    from threading import Event

    case = request_case
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = Event()
    begin = DatabaseToolInvocationStore.begin

    def hold(store, **kwargs):
        outcome = begin(store, **kwargs)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return outcome

    with monkeypatch.context() as patch:
        patch.setattr(DatabaseToolInvocationStore, "begin", hold)
        task = asyncio.create_task(case.run())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert case.status() == []
    case.search.assert_not_awaited()
    assert (await case.run()).execution.handler_started


async def test_started_request_is_not_retried_or_held_under_task_lock(request_case):
    case = request_case
    entered = asyncio.Event()

    async def pending(*args, **kwargs):
        with case.connect() as c:
            c.execute("SELECT id FROM tasks WHERE id=%s FOR UPDATE NOWAIT", (case.facts["task"],))
        entered.set()
        await asyncio.Event().wait()

    case.search.side_effect = pending
    task = asyncio.create_task(case.run())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert case.status() == [("running",)]
        assert (await case.run()).execution.status == "uncertain"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (await case.run()).execution.status == "uncertain"
    case.search.assert_awaited_once()


@pytest.mark.parametrize("change", ["none", "cancel", "task_cancel", "timeout", "later_revoke", "lease", "permission", "budget_handle", "narrow"])
async def test_cancel_during_commit(request_case, change):
    case = request_case
    dsn = case.facts["dsn"]
    with psycopg.connect(dsn) as c:
        c.execute("""
            CREATE FUNCTION pause_read_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_advisory_xact_lock(70139); RETURN NEW; END $$;
            CREATE CONSTRAINT TRIGGER pause_read AFTER INSERT ON tool_invocations
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION pause_read_commit();
        """)
    if change == "lease":
        set_lease(case, .65)
    try:
        with case.connect() as c:
            c.execute("SELECT pg_advisory_xact_lock(70139)")
            names = frozenset({"web_search", "file_search"}) if change in {"permission", "narrow"} else None
            task = asyncio.create_task(case.run(allowed=names))
            async with asyncio.timeout(5):
                while not c.execute("""SELECT EXISTS (SELECT FROM pg_stat_activity
                    WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)) AND query LIKE 'COMMIT%')""").fetchone()[0]:
                    c.execute("SELECT pg_stat_clear_snapshot()")
                    if task.done():
                        pytest.fail(repr(task.result()))
                    await asyncio.sleep(0.01)
            if change == "later_revoke":
                # The identity read already holds FOR SHARE through commit.
                # Prove the writer waits behind that exact admission.
                revoke = asyncio.create_task(asyncio.to_thread(case.change, "revoke"))
                async with asyncio.timeout(5):
                    while not c.execute("""SELECT EXISTS (SELECT FROM pg_stat_activity AS admission
                        JOIN pg_stat_activity AS writer ON admission.pid=ANY(pg_blocking_pids(writer.pid))
                        WHERE pg_backend_pid()=ANY(pg_blocking_pids(admission.pid)))""").fetchone()[0]:
                        c.execute("SELECT pg_stat_clear_snapshot()")
                        assert not revoke.done()
                        await asyncio.sleep(0.01)
            elif change == "lease":
                await asyncio.sleep(.7)
            elif change == "task_cancel":
                task.cancel()
                await asyncio.sleep(0)
            else:
                case.change(change)
        if change == "later_revoke":
            await revoke
        if change in {"cancel", "task_cancel"}:
            with pytest.raises(asyncio.CancelledError):
                await task
        elif change in {"permission", "budget_handle"}:
            assert not (await task).execution.handler_started
        elif change in {"timeout", "lease"}:
            assert isinstance((await task).exception, TimeoutError)
        else:
            assert (await task).execution.handler_started
    finally:
        with psycopg.connect(dsn) as c:
            c.execute("DROP FUNCTION pause_read_commit() CASCADE")
    if change not in {"none", "later_revoke", "narrow"}:
        case.search.assert_not_awaited()
        assert case.status() == []
        set_lease(case, 30)
        case.change("resume")
        assert (await case.run()).execution.handler_started
    assert case.status() == [("succeeded",)]
    case.search.assert_awaited_once()


@pytest.mark.parametrize("change", ["none", "revoke", "steer", "cancel", "timeout"])
async def test_managed_cache_requires_current_access(request_case, monkeypatch, change, tmp_path):
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    case = request_case
    cache = Mock()
    cache.get.return_value = "protected answer"
    stale = DatabaseToolInvocationStore.mark_stale

    def intercept(store, **kwargs):
        result = stale(store, **kwargs)
        case.change(change)
        return result

    monkeypatch.setattr(DatabaseToolInvocationStore, "mark_stale", intercept)
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await case.run(cache=cache)
    else:
        result = await case.run(cache=cache)
        assert result.execution.cached == (change == "none"), repr(result.exception)
        assert not result.execution.handler_started
    if change == "none":
        cache.get.assert_called_once()
        assert case.status() == [("succeeded",)]
    else:
        cache.get.assert_not_called()
        assert case.status() == []


@pytest.mark.parametrize("outcome", ["owner_changed", "commit_reply_lost", "completed"])
async def test_never_withdraw_without_ownership_and_commit_proof(request_case, monkeypatch, outcome):

    case = request_case
    transaction = ScopedDatabaseClient.transaction

    @contextmanager
    def commit(db):
        with transaction(db) as scoped:
            yield scoped
        if outcome == "commit_reply_lost":
            raise ConnectionError("uncertain commit")
        with psycopg.connect(case.facts["dsn"]) as c:
            if outcome == "owner_changed":
                c.execute("UPDATE tasks SET execution_token=%s WHERE id=%s", (uuid4(), case.facts["task"]))
            else:
                c.execute("UPDATE tool_invocations SET status='succeeded', completed_at=now() WHERE task_id=%s",
                          (case.facts["task"],))
        case.change("timeout")

    monkeypatch.setattr(ScopedDatabaseClient, "transaction", commit)
    result = await case.run()
    assert not result.execution.handler_started
    case.search.assert_not_awaited()
    assert case.status() == [("succeeded" if outcome == "completed" else "running",)]


@pytest.mark.parametrize("hit", [False, True])
async def test_revoke_while_revision_locked(request_case, hit):
    case = request_case
    if hit:
        assert (await case.run()).execution.handler_started
        case.search.reset_mock()
    with case.connect() as c:
        c.execute("SELECT root_task_id FROM agent_task_states WHERE root_task_id=%s FOR UPDATE",
                  (case.facts["task"],))
        task = asyncio.create_task(case.run())
        async with asyncio.timeout(5):
            while not c.execute("""SELECT EXISTS (SELECT FROM pg_stat_activity
                WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid))
                AND query LIKE '%check_agent_task_revision_gate%')""").fetchone()[0]:
                c.execute("SELECT pg_stat_clear_snapshot()")
                if task.done():
                    pytest.fail(repr(task.result()))
                await asyncio.sleep(0.01)
        case.change("revoke")
    result = await task
    assert not result.execution.replayed and not result.execution.handler_started
    assert_membership_denial(result)
    case.search.assert_not_awaited()
    assert case.status() == ([("succeeded",)] if hit else [])


@pytest.mark.parametrize("cached", [False, True], ids=["replay", "cache"])
@pytest.mark.parametrize("change", ["timeout", "cancel", "lease", "budget_handle", "permission"])
async def test_no_delivery_when_read_commit_expires(request_case, monkeypatch, cached, change, tmp_path):
    from core.config import get_settings

    case = request_case
    cache = None
    if cached:
        monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
        monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
        cache = Mock()
        cache.get.return_value = "protected answer"
    else:
        assert (await case.run()).execution.handler_started
        case.search.reset_mock()

    delay_delivery(case, monkeypatch, change)
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await case.run(cache=cache)
    else:
        result = await case.run(cache=cache)
        expected = PermissionError if change in {"budget_handle", "permission"} else TimeoutError
        assert isinstance(result.exception, expected)
        assert not result.execution.replayed and not result.execution.cached
    assert case.status() == [("succeeded",)]
    case.search.assert_not_awaited()


def delay_delivery(case, monkeypatch, change="lease"):
    if change == "lease":
        set_lease(case, .65)
    transaction = ScopedDatabaseClient.transaction

    @contextmanager
    def commit(db):
        with transaction(db) as scoped:
            yield scoped
        if change == "lease":
            import time
            time.sleep(.7)
        else:
            case.change(change)

    monkeypatch.setattr(ScopedDatabaseClient, "transaction", commit)


async def test_optional_rpc_failure_preserves_registration(request_case, monkeypatch):
    from core.config import get_settings

    case = request_case
    monkeypatch.setattr(get_settings(), "mcp_connectors_enabled", True)
    with case.connect() as c:
        assert not c.execute("""SELECT EXISTS (SELECT FROM pg_proc
            WHERE proname='api_get_org_mcp_connector_state')""").fetchone()[0]
    observed = []

    async def search(*args, **kwargs):
        observed.append(case.status())
        return SearchResponse(answer="one search")

    case.search.side_effect = search
    first, second = await case.run(), await case.run()
    assert observed == [[("running",)]]
    assert first.execution.handler_started and second.execution.replayed
    assert case.status() == [("succeeded",)]
    case.search.assert_awaited_once()


async def test_aborted_transaction_never_dispatches(request_case, monkeypatch):

    case = request_case
    transaction = ScopedDatabaseClient.transaction

    @contextmanager
    def swallow_sql_error(db):
        with transaction(db) as scoped:
            yield scoped
            # Simulate an adapter which catches an error outside query savepoints.
            with pytest.raises(psycopg.errors.DivisionByZero):
                scoped._cursor.execute("SELECT 1/0")

    with monkeypatch.context() as patch:
        patch.setattr(ScopedDatabaseClient, "transaction", swallow_sql_error)
        for _ in range(2):
            result = await case.run()
            assert result.exception and not result.execution.handler_started
            assert not case.status()
    case.search.assert_not_awaited()
    assert (await case.run()).execution.handler_started
    assert (await case.run()).execution.replayed
    case.search.assert_awaited_once()


def set_lease(case, seconds):
    with psycopg.connect(case.facts["dsn"]) as c:
        return c.execute("""UPDATE tasks SET lease_expires_at=clock_timestamp()+%s*interval '1 second'
            WHERE id=%s RETURNING lease_expires_at""", (seconds, case.facts["task"])).fetchone()[0]


@pytest.mark.parametrize("point,change", [
    (table, change) for table in ("tasks", "agent_task_states", "org_members")
    for change in ("expire", "valid")
] + [("org_members", change) for change in ("permission", "budget_handle", "cancel", "narrow")])
@pytest.mark.parametrize("hit", [False, True])
async def test_lease_wait(request_case, point, hit, change):
    expires = change == "expire"
    case = request_case
    if hit:
        assert (await case.run()).execution.handler_started
        case.search.reset_mock()
    expiry = set_lease(case, .65 if expires or point == "tasks" else 30)
    with psycopg.connect(case.facts["dsn"]) as c:
        sql = {"tasks": "SELECT id FROM tasks WHERE id=%s",
               "agent_task_states": "SELECT root_task_id FROM agent_task_states WHERE root_task_id=%s",
               "org_members": "SELECT user_id FROM org_members WHERE user_id=%s"}[point]
        c.execute(sql + " FOR UPDATE", (case.facts["user" if point == "org_members" else "task"],))
        names = frozenset({"web_search", "file_search"}) if change in {"permission", "narrow"} else None
        task = asyncio.create_task(case.run(allowed=names))
        async with asyncio.timeout(5):
            while not c.execute("""SELECT EXISTS (SELECT FROM pg_stat_activity
                WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))""").fetchone()[0]:
                if task.done():
                    pytest.fail(repr(task.result()))
                await asyncio.sleep(.01)
        if point == "org_members":
            c.execute("SELECT pg_stat_clear_snapshot()")
            query = c.execute("""SELECT query FROM pg_stat_activity
                WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid))""").fetchone()[0]
            assert "org_members" in query and "FOR SHARE" in query
            case.change(change)
        if not expires and point == "tasks":
            renewed = c.execute("SELECT renew_generation_lease(%s,%s,30)",
                                (case.facts["task"], case.facts["token"])).fetchone()[0]
            assert renewed["outcome"] == "renewed"
        if expires or point == "tasks":
            await asyncio.sleep(max(0, c.execute("SELECT extract(epoch FROM %s-clock_timestamp())::float",
                                               (expiry,)).fetchone()[0]) + .03)
    allowed = change in {"valid", "narrow"}
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert result.execution.handler_started == (not hit and allowed)
        assert result.execution.replayed == (hit and allowed)
        if change == "permission":
            assert result.decision.outcome == "deny"
    assert case.search.await_count == int(not hit and allowed)
    assert case.status() == ([("succeeded",)] if hit or allowed else [])


def test_lease_migration_roundtrip(request_case):
    case = request_case
    f = case.facts
    root = Path(__file__).parents[1] / "migrations"
    for migration, upgraded in [("rollback/393_agent_task_revision_lease_rollback.sql", False),
                                ("393_agent_task_revision_lease.sql", True)]:
        with psycopg.connect(f["dsn"]) as c:
            c.execute((root / migration).read_text())
        with case.connect() as c:
            result = c.execute("SELECT check_agent_task_revision_gate(%s,%s,%s,0)",
                               (f["task"], f["token"], f["task"])).fetchone()[0]
            assert result["outcome"] == "ready"
            assert ("lease_seconds_at_statement" in result) == upgraded


async def test_unbound_plan_id_cannot_dispatch_legacy_planner(request_case, monkeypatch):
    from core.config import get_settings
    for flag in ("chat_image_async_enabled", "ecom_image_planning_enabled", "skill_catalog_enabled"):
        monkeypatch.setattr(get_settings(), flag, True)
    dispatch = AsyncMock(return_value="ok")
    result = await request_case.run(sample=("plan_ecommerce_images", {"continue_plan_id": str(uuid4())}, dispatch))
    assert result.decision.reason == "feature_unavailable:ecom_workflow_bound"
    assert not result.execution.handler_started
    dispatch.assert_not_awaited()
    assert not request_case.status()


@pytest.mark.parametrize("name,args", [
    ("web_search", {"query": "x"}),
    ("social_crawler", {"platform": "xhs", "keywords": "x"}),
    ("file_search", {"path": "report.csv"}),
    ("plan_ecommerce_images", {"continue_plan_id": str(uuid4())}),
    ("list_personal_skills_for_edit", {}),
    ("get_personal_skill_for_edit", {"name": "example"}),
    ("prepare_skill_draft", {"name": "example", "description": "description", "body": "instructions"}),
])
@pytest.mark.parametrize("change", ["normal", "lease", "cancel", "timeout", "expired", "steer"])
async def test_task_dispatch(request_case, monkeypatch, name, args, change, tmp_path):
    from core.config import get_settings
    from services.file_executor import FileExecutor
    for flag in ("file_workspace_enabled", "crawler_enabled", "skill_catalog_enabled",
                 "chat_image_async_enabled", "skill_chat_creation_enabled", "ecom_image_planning_enabled"):
        monkeypatch.setattr(get_settings(), flag, True)
    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    org = request_case.org
    root = Path(FileExecutor(str(tmp_path), request_case.facts["user"], org).workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "report.csv").write_text("a,b")
    from services.task_execution import requirement_changes
    case = request_case
    gate = requirement_changes.gate
    dispatch = AsyncMock(return_value="ok")

    async def delayed(*a, **kw):
        deadline = await gate(*a, **kw)
        assert deadline is not None
        if change == "lease":
            # Expire the monotonic deadline only after real database admission.
            # A short database lease can expire during setup on a loaded runner.
            import time
            return min(deadline, time.monotonic() - 1)
        else:
            case.change(change)
        return deadline

    monkeypatch.setattr(requirement_changes, "gate", delayed)
    if change == "expired":
        set_lease(case, -1)
    elif change == "steer":
        case.change(change)
    # Match the chat engine's server-verified continuation context. A plan ID
    # in model arguments alone must never enable the retired planner.
    run = case.run(sample=(name, args, dispatch), ecom_workflow_bound=name == "plan_ecommerce_images")
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        result = await run
        assert dispatch.await_count == int(change == "normal"), str(result.exception)
    if change == "normal":
        assert result.execution.handler_started
        recorded = name in {"web_search", "file_search", "prepare_skill_draft", "list_personal_skills_for_edit",
                            "get_personal_skill_for_edit"}
        assert case.status() == ([("succeeded",)] if recorded else [])
    else:
        if change != "cancel":
            from services.tools.result_payload import encode_result
            expected = {"lease": "TASK_LEASE_EXPIRED", "timeout": "BUDGET_EXHAUSTED",
                        "expired": "TASK_SUBMISSION_BLOCKED", "steer": "TASK_USER_INPUT_CHANGED"}[change]
            if change in {"lease", "timeout"}:
                assert isinstance(result.exception, TimeoutError)
            assert result.execution.status == "not_started"
            assert result.error.kind == expected
            assert expected in result.model_content("chat") == result.model_content("tool_loop")
            assert expected not in result.display["text"]
            from services.handlers.chat.execution_engine import _build_replay_context
            from services.handlers.chat.tool_loop import apply_tool_results, build_running_step
            from services.handlers.tool_loop_context import ToolLoopContext
            from services.handlers.chat_tool_mixin import ws_manager
            call = tc(name, args, "original")
            display = result.display["text"]
            messages, blocks = [], [build_running_step(call)]
            apply_tool_results(tool_results=[(call, result, True, display)], messages=messages,
                               content_blocks=blocks, start_times={}, tool_context=ToolLoopContext())
            checkpoint = _build_replay_context(messages, blocks, 0)
            assert expected in checkpoint["messages"][0]["content"]
            assert checkpoint["content_blocks"][0]["output"] == display
            assert case.handlers[-1]._push_tool_step_update.await_args.kwargs["output"] == display
            # A stopped operation keeps the explanation in the private
            # checkpoint. The public summary must not leak it.
            from services.public_tool_steps import public_step
            step = public_step(checkpoint["content_blocks"][0])
            assert step["execution_status"] == "not_started"
            assert "output" not in step
            receipt = ws_manager.send_to_task_or_user.await_args.args[2]["payload"]
            assert receipt["success"] is False and receipt["summary"] == ""
            assert receipt["tool_name"] == name
            for text in (str(encode_result(result)), str(checkpoint), result.error.message, display):
                assert "PL/pgSQL" not in text and "identity_or_authorization_unavailable" not in text
                assert "TASK_REVISION_SCOPE_DENIED" not in text
        dispatch.assert_not_awaited()
        assert not case.status()


@pytest.mark.parametrize("change", ["lease", "cancel", "timeout"])
@pytest.mark.parametrize("point", ["mark_stale", "begin", "commit"])
async def test_actor_commit_window(request_case, monkeypatch, change, point):
    from core.config import get_settings
    for flag in ("skill_catalog_enabled", "skill_chat_creation_enabled"):
        monkeypatch.setattr(get_settings(), flag, True)
    case = request_case
    dispatch = AsyncMock(return_value="ok")
    sample = ("prepare_skill_draft", {"name": "example", "description": "description", "body": "instructions"}, dispatch)
    with monkeypatch.context() as patch:
        if point == "commit":
            delay_delivery(case, patch, change)
        else:
            original = getattr(DatabaseToolInvocationStore, point)

            def delayed(store, **kwargs):
                value = original(store, **kwargs)
                if change == "lease":
                    import time
                    time.sleep(.55)
                else:
                    case.change(change)
                return value

            if change == "lease":
                set_lease(case, .5)
            patch.setattr(DatabaseToolInvocationStore, point, delayed)
        if change == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await case.run(sample=sample)
        else:
            result = await case.run(sample=sample)
            if change == "lease" and point != "commit":
                # The shared revision RPC now observes an already expired lease.
                assert_membership_denial(result)
            else:
                assert isinstance(result.exception, TimeoutError)
    dispatch.assert_not_awaited()
    assert case.status() == []
    case.change("resume")
    set_lease(case, 30)
    await case.run(sample=sample)
    dispatch.assert_awaited_once()
    assert case.status() == [("succeeded",)]


async def test_sandbox_reservation_outlives_lease(read_db, monkeypatch, tmp_path):
    from core.config import get_settings
    from core.local_db import AsyncLocalDBClient
    from services.tools import ToolCall
    from services.task_execution.operation_store import TaskOperationStore
    monkeypatch.setattr(get_settings(), "sandbox_enabled", True)
    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    call = ToolCall("original", "code_execute", {"code": "print(42)", "description": "test"})
    with managed_case(read_db, monkeypatch, model_call=call) as case:
        f = case.facts
        db = AsyncLocalDBClient(case.dsn)
        await db.open()
        try:
            operations = TaskOperationStore(db, task_id=f["task"], execution_token=f["token"],
                                            turn_id=f["turn"], registry=build_capability_catalog())
            begin = operations.begin

            async def delayed(*args, **kwargs):
                write = await begin(*args, **kwargs)
                assert write.operation.status == "reserved"
                await asyncio.sleep(.65)
                return write

            monkeypatch.setattr(operations, "begin", delayed)
            set_lease(case, .5)
            dispatch = AsyncMock(return_value="ok")
            result = await case.run(sample=(call.name, dict(call.arguments), dispatch), operations=operations)
            assert isinstance(result.exception, TimeoutError), str(result.exception)
            dispatch.assert_not_awaited()
            assert case.status() == [("running",)]
            op, = case.handlers[-1]._actor_runtime.task_execution_state.operations
            assert op.status == "reserved"
            set_lease(case, 30)
            monkeypatch.setattr(operations, "begin", begin)
            recovery = await case.run(sample=(call.name, dict(call.arguments), dispatch), operations=operations)
            dispatch.assert_not_awaited()
            assert "RECONCILIATION_REQUIRED" in str(recovery.exception)
            restored, = case.handlers[-1]._actor_runtime.task_execution_state.operations
            assert restored.id == op.id
        finally:
            await db.close()


@pytest.mark.parametrize("expired", [False, True])
async def test_cache_delivery_deadline(request_case, monkeypatch, expired):
    from core.config import get_settings
    import time
    monkeypatch.setattr(get_settings(), "crawler_enabled", True)
    case = request_case
    dispatch = AsyncMock()
    sample = ("social_crawler", {"platform": "xhs", "keywords": "x"}, dispatch)

    def lookup(*args):
        if expired:
            # Admission must succeed first. Wait for the actual PostgreSQL
            # lease to expire inside the read, even under parallel suite load.
            remaining = expiry.timestamp() - time.time()
            assert 0 < remaining <= 3
            time.sleep(remaining + .05)
            assert time.time() >= expiry.timestamp()
        return "cached response"

    cache = Mock()
    cache.get.side_effect = lookup
    if expired:
        expiry = set_lease(case, 3)
    result = await case.run(sample=sample, cache=cache)
    cache.get.assert_called_once()
    assert result.execution.cached == (not expired)
    if expired:
        assert isinstance(result.exception, TimeoutError)
    dispatch.assert_not_awaited()
    assert not case.status()


async def test_search_lease_expires_between_verification_and_gate(request_case, monkeypatch, tmp_path):
    from core.config import get_settings
    from services.file_executor import FileExecutor
    from services.tools.file_calls import PreparedFileCall

    case = request_case
    monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    root = Path(FileExecutor(str(tmp_path), case.facts["user"], case.org).workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "report.csv").write_text("a,b")
    verify = PreparedFileCall.verify

    verified = []

    async def expire_after_verification(prepared):
        await verify(prepared)
        verified.append(prepared.name)
        # Managed search verifies the inventory before the locked admission gate.
        # Expire the real task lease in that window, without a timing race.
        set_lease(case, -1)

    monkeypatch.setattr(PreparedFileCall, "verify", expire_after_verification)
    dispatch = AsyncMock()
    result = await case.run(sample=("file_search", {"path": "report.csv"}, dispatch))
    assert verified == ["file_search"]
    assert_membership_denial(result)
    assert not result.execution.handler_started
    dispatch.assert_not_awaited()
    assert not case.status()


@pytest.mark.parametrize("point", [
    "normal", "lease", "expired_before_gate", "expired_after_identity", "timeout", "cancel", "identity", "sent",
])
async def test_reach_final_gate(request_case, monkeypatch, point):
    from core.config import get_settings
    from services.agent.agent_reach import access_budget, handler, write_adapters
    from services.task_execution import requirement_changes

    case = request_case
    for key, value in dict(agent_reach_enabled=True, social_ops_enabled=True, mcp_connectors_enabled=True,
                           agent_reach_write_actions="xiaohongshu:set_like,twitter:create_post",
                           agent_reach_platforms="xiaohongshu,twitter").items():
        monkeypatch.setattr(get_settings(), key, value)
    store, budget = Mock(), Mock()
    store.load.return_value = {"account_id": "example", "credential_version": 1}
    store.reserve.return_value = ("original", None)
    budget.reserve.return_value = "attempt"
    monkeypatch.setattr(handler, "Connections", Mock(return_value=store))
    monkeypatch.setattr(handler, "current_dispatch_call_id", lambda: "original")
    monkeypatch.setattr(access_budget, "AccessBudgetService", Mock(return_value=budget))
    monkeypatch.setattr(write_adapters, "xhs_origins", lambda settings: "{}")
    adapter = write_adapters.XHSAdapter('{"id":"http://127.0.0.1:18060"}',
        {"id": "id", "account_id": "example", "secret": {"service_token": "dummy"}})
    monkeypatch.setattr(write_adapters, "XHSAdapter", lambda *a: adapter)
    traffic = []

    async def call(method, path, body=None):
        traffic.append(method)
        if method == "GET":
            if point == "identity":
                case.change("timeout")
            return {"is_logged_in": True, "user_id": "example"}
        if point == "sent":
            raise TimeoutError
        return {"success": True}

    adapter.call = call
    original = requirement_changes.gate

    refusals = []

    async def delayed(executor):
        try:
            deadline = await original(executor)
        except psycopg.errors.InsufficientPrivilege as error:
            refusals.append(error.sqlstate)
            raise
        if point == "lease":
            # Advance only the dispatch clock after the real RPC grants a deadline.
            # The event loop and database keep their own clocks.
            import time
            from services.tools import execution
            assert deadline is not None and deadline > time.monotonic()
            monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: deadline))
        else:
            case.change(point)
        return deadline

    gate = AsyncMock(side_effect=delayed)
    monkeypatch.setattr(requirement_changes, "gate", gate)
    denied_by_db = point in {"expired_before_gate", "expired_after_identity"}
    if point == "lease" or denied_by_db:
        set_lease(case, 30)
        assert await original(case.executor) is not None
    if point == "expired_before_gate":
        def reserve(*args):
            set_lease(case, -1)
            return "attempt"
        budget.reserve.side_effect = reserve
    if point == "expired_after_identity":
        async def identify(binary, args, **kwargs):
            traffic.append(args[0])
            await asyncio.to_thread(set_lease, case, -1)
            return {"ok": True, "data": {"user": {"id": "example"}}}

        store.load.return_value["secret"] = {"auth_token": "fake", "ct0": "fake"}
        monkeypatch.setattr(handler, "ToolRunner", lambda *_: SimpleNamespace(run=identify))
        args = dict(task="post", platform="twitter", action="create_post", content="example")
    else:
        args = dict(task="like", platform="xiaohongshu", action="set_like", liked=True,
                    url="https://www.xiaohongshu.com/explore/abc?xsec_token=dummy")
    run = handler.execute_reach(case.executor, dict(args, connection_id=str(uuid4())))
    if point == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        result = await run
        assert gate.await_count == 1, result
        if point != "normal":
            from tests.test_tool_result_persistence_06 import envelope, restore
            from services.tools.result_payload import encode_result
            wrapped, binding = envelope(result)
            for view in (wrapped, restore(encode_result(wrapped), binding)):
                assert view.execution.status == "succeeded"
                assert view.outcome == ("uncertain" if point == "sent" else "not_dispatched")
                assert view.error.kind == ("TOOL_TIMEOUT" if point == "sent" else result.error_message)
                assert view.error.kind in view.model_content("tool_loop")
                assert "succeeded" not in view.model_content("tool_loop")
                if point == "sent":
                    assert "BUDGET_EXHAUSTED" not in str(view.model_content("chat"))
                    assert "不要重复" in view.display["text"]
    assert refusals == (["42501"] if denied_by_db else [])
    if point in {"normal", "sent"}:
        assert traffic == ["GET", "POST"]
        budget.release_not_sent.assert_not_called()
        budget.settle.assert_called_once()
        assert store.settle.call_args.args[1] == ("succeeded" if point == "normal" else "uncertain")
    else:
        code = "TASK_SUBMISSION_BLOCKED" if denied_by_db else {
            "lease": "TASK_LEASE_EXPIRED", "cancel": "TASK_CANCELLED",
        }.get(point, "BUDGET_EXHAUSTED")
        if point != "cancel":
            assert result.error_message == code
        store.settle.assert_called_once_with("original", "failed", {"stage": "not_dispatched", "code": code})
        if point in {"identity", "expired_after_identity"}:
            assert traffic == (["GET"] if point == "identity" else ["whoami"])
            budget.settle.assert_called_once()
            budget.release_not_sent.assert_not_called()
        else:
            assert not traffic
            budget.release_not_sent.assert_called_once_with("attempt")
            budget.settle.assert_not_called()


@pytest.fixture(params=[
    ("list_personal_skills_for_edit", {}),
    ("get_personal_skill_for_edit", {"name": "example"}),
    ("prepare_skill_draft", {"name": "example", "description": "description", "body": "private instructions"}),
])
def skill_sample(request, monkeypatch):
    from core.config import get_settings
    for flag in ("skill_catalog_enabled", "skill_chat_creation_enabled"):
        monkeypatch.setattr(get_settings(), flag, True)
    return (*request.param, AsyncMock(return_value="private result"))


@pytest.fixture
def skill_case(read_db, monkeypatch, skill_sample):
    from services.tools import ToolCall
    name, args, _ = skill_sample
    with managed_case(read_db, monkeypatch, model_call=ToolCall("original", name, args)) as case:
        yield case


@pytest.mark.parametrize("point", ["lookup", "execute", "replay"])
@pytest.mark.parametrize("change", ["none", "steer", "revoke", "permission", "feature", "lease"])
async def test_required_record_boundary(skill_case, monkeypatch, skill_sample, point, change):
    from core.config import get_settings
    case = skill_case
    dispatch = skill_sample[2]
    waiting, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    stale = case.store.mark_stale

    def pause(**kwargs):
        value = stale(**kwargs)
        if not waiting.is_set():
            loop.call_soon_threadsafe(waiting.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(5)
        return value

    if point == "replay":
        monkeypatch.setattr(case.store, "mark_stale", pause)
        task = asyncio.create_task(case.run(sample=skill_sample))
        await asyncio.wait_for(waiting.wait(), 5)
    try:
        if point != "execute":
            assert (await case.run(sample=skill_sample)).execution.handler_started
        method = "lookup" if point == "lookup" else "begin"
        original = getattr(DatabaseToolInvocationStore, method)
        seen = []

        def intercept(store, **kwargs):
            if change == "steer" and point != "lookup":
                case.change(change)  # begin takes the task lock
            row = original(store, **kwargs)
            seen.append(row.get("outcome", row.get("status")))
            if change == "feature":
                monkeypatch.setattr(get_settings(), "skill_chat_creation_enabled", False)
            elif change == "lease":
                import time
                time.sleep(.55)
            elif change != "steer" or point == "lookup":
                case.change(change)
            return row

        if change == "lease":
            set_lease(case, .5)
        monkeypatch.setattr(DatabaseToolInvocationStore, method, intercept)
    finally:
        release.set()
    result = await (task if point == "replay" else case.run(sample=skill_sample, recovery_only=point == "lookup"))
    assert seen == ["succeeded" if point == "lookup" else point]
    assert result.execution.replayed == (point != "execute" and change == "none")
    assert result.execution.handler_started == (point == "execute" and change == "none")
    if change != "none":
        assert result.exception is not None
        assert "private result" not in result.model_content("chat")
    recorded = point != "execute" or change == "none"
    assert dispatch.await_count == int(recorded)
    assert case.status() == ([("succeeded",)] if recorded else [])
    assert all(not getattr(h._actor_runtime, "task_read_arguments", None) for h in case.handlers)


async def test_required_recovery(request_case, skill_sample):
    case = request_case
    name, args, dispatch = skill_sample
    assert (await case.run(sample=skill_sample, recovery_only=True)).exception
    assert not case.status()
    assert (await case.run(sample=skill_sample)).execution.handler_started
    altered = (name, dict(args, name="changed"), dispatch)
    assert (await case.run(sample=altered, recovery_only=True)).exception
    case.change("revoke")
    assert (await case.run(sample=skill_sample, recovery_only=True)).exception
    case.change("resume")
    assert (await case.run(sample=skill_sample, recovery_only=True)).execution.replayed
    dispatch.assert_awaited_once()


async def test_required_record_scope_and_unknown_status(request_case, skill_sample, monkeypatch):
    from dataclasses import replace
    from services.task_execution.contracts import TaskError
    from services.task_execution.native_results import lifecycle_for
    from services.tools import ToolCall

    case = request_case
    name, args, dispatch = skill_sample
    assert (await case.run(sample=skill_sample)).execution.handler_started
    handler = case.handlers[-1]
    executor = handler._tool_executor
    runtime = executor.tool_runtime
    context = runtime.context("original")
    call = ToolCall("original", name, args)
    decision = runtime.policy.decide(name, context, args)
    user = str(uuid4())
    for other in (replace(context, actor_user_id=user, workspace_owner_id=user),
                  replace(context, conversation_id=str(uuid4())), replace(context, task_id=str(uuid4()))):
        lifecycle = lifecycle_for(handler, other, runtime.registry, name)
        with pytest.raises(TaskError, match="TASK_READ_ARGUMENT_SCOPE_DENIED"):
            await lifecycle.lookup(call, other, decision, executor=executor)
    lookup = case.store.lookup
    monkeypatch.setattr(case.store, "lookup", lambda **kw: dict(lookup(**kw), status="unknown"))
    result = await case.run(sample=skill_sample)
    assert "ACTOR_TOOL_INVOCATION_UNKNOWN" in str(result.exception)
    assert case.status() == [("succeeded",)]
    dispatch.assert_awaited_once()


async def test_required_record_queries(request_case, skill_sample, monkeypatch):
    from services.tools import runtime_context
    from services.task_execution import requirement_changes
    identity = Mock(wraps=runtime_context._check_identity)
    permissions = AsyncMock(wraps=runtime_context._read_permissions)
    gate = AsyncMock(wraps=requirement_changes.gate)
    monkeypatch.setattr(runtime_context, "_check_identity", identity)
    monkeypatch.setattr(runtime_context, "_read_permissions", permissions)
    monkeypatch.setattr(requirement_changes, "gate", gate)
    for hit in (False, True):
        result = await request_case.run(sample=skill_sample)
        assert result.execution.replayed == hit
        assert identity.call_count == permissions.await_count == 2
        gate.assert_awaited_once()
        assert gate.await_args.kwargs["transaction"] is not None
        for probe in (identity, permissions, gate):
            probe.reset_mock()


@pytest.mark.parametrize("point", ["lookup", "mark_stale"])
@pytest.mark.parametrize("change", ["revoke", "steer", "lease"])
async def test_required_record_miss_wait(skill_case, skill_sample, monkeypatch, point, change):
    case = skill_case
    original = getattr(case.store, point)
    observed = []

    def wait(**kwargs):
        row = original(**kwargs)
        observed.append(point)
        if change == "lease":
            set_lease(case, -1)
        else:
            case.change(change)
        return row

    monkeypatch.setattr(case.store, point, wait)
    result = await case.run(sample=skill_sample)
    assert observed == [point]
    assert result.exception and not result.execution.replayed
    skill_sample[2].assert_not_awaited()
    assert not case.status()


@pytest.mark.parametrize("version", [None, 1, 2])
def test_required_record_legacy_route(request_case, skill_sample, version):
    from services.handlers.chat.tool_lifecycle import ActorToolLifecycle
    from services.task_execution.native_results import lifecycle_for
    state = request_case.executor._task_execution_state
    old = state.model_copy(update={"image_binding_version": version}) if version else None
    handler = SimpleNamespace(_actor_runtime=SimpleNamespace(task_execution_state=old))
    lifecycle = lifecycle_for(handler, None, build_capability_catalog(), skill_sample[0])
    assert type(lifecycle) is ActorToolLifecycle


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['file_search','web_search'])
@pytest.mark.parametrize(('batch', 'point'), [
    (batch, point)
    for batch in ('patchsqn', 'patchqsn', 'patchqs1', 'patchqs0', 'patchqs2',
                  'patchsq0', 'patchsq1', 'patchsq2')
    for point in (('direct', 'after_save', 'after_save_stop', 'after_save_hidden',
                   'after_save_revoked', 'after_save_tamper', 'after_save_no_proof',
                   'after_save_replay', 'after_save_reserved', 'after_save_entered')
                  if batch in ('patchsqn', 'patchqsn', 'patchqs1') else ('direct', 'after_save'))
])
async def test_saved_revision_managed_read(read_db, monkeypatch, tmp_path, name, batch, point):
    from core.config import get_settings
    from services.file_executor import FileExecutor
    from tests.test_content_objects_postgres import exercise_transfer

    monkeypatch.setattr(get_settings(), 'file_workspace_root', str(tmp_path))
    monkeypatch.setattr(get_settings(), 'file_workspace_enabled', True)
    monkeypatch.setattr('services.handlers.chat_tool_mixin.ws_manager.send_to_task_or_user', AsyncMock())
    web = AsyncMock(return_value=SearchResponse(answer='合同检索完成'))
    if point == 'after_save_entered':
        web.side_effect = asyncio.CancelledError
    monkeypatch.setattr('services.agent.web_search.service.search_web', web)
    entries = FileExecutor.file_search_entries
    entered = []
    async def observe(executor, **kw):
        entered.append(kw['keyword'])
        if point == 'after_save_entered':
            raise asyncio.CancelledError
        return await entries(executor, **kw)
    monkeypatch.setattr(FileExecutor,'file_search_entries',observe)
    client = LocalDBClient(psycopg.conninfo.make_conninfo(read_db, user="everydayai"), min_size=1, max_size=4)
    results = []
    attempts = []

    async def execute(runtime, task, calls, *args, **kwargs):
        if calls:
            attempts.append(runtime)
        db = ScopedDatabaseClient(client, DatabaseScope(task['user'],None,DatabaseAccessKind.RUNTIME))
        h = ChatHarness(db,None)
        h._workspace_user_id = task['user']
        h._actor_enabled = True
        h._actor_runtime = runtime
        h._actor_turn_id = task['turn']
        h._actor_execution_token = task['token']
        h._actor_invocation_store = DatabaseToolInvocationStore(db)
        directory = Path(FileExecutor(str(tmp_path),task['user'],None).workspace_root)
        # Replaying a receipt must not change the signed file version.
        target = directory / '合同.xlsx'
        if not target.exists():
            target.write_text('local')
        if point == 'after_save_reserved' and calls and len(attempts) == 1:
            from services.tools.dispatcher import ToolDispatcher
            async def interrupted(*_):
                raise asyncio.CancelledError
            with monkeypatch.context() as m:
                m.setattr(ToolDispatcher, 'dispatch', interrupted)
                await h._execute_tool_calls(calls, *args, **kwargs)
                pytest.fail('interrupted dispatch returned')
        outcome = await h._execute_tool_calls(calls, *args, **kwargs)
        if point == 'after_save_replay' and calls:
            assert not outcome[0][2]
            if len(attempts) == 1:
                raise asyncio.CancelledError
            assert runtime.task_direct_results[calls[0]['id']].execution.replayed
        print('read-result', [repr(t[1].exception) for t in outcome])
        results.extend(outcome)
        return outcome

    def verify(task, expected, messages):
        with psycopg.connect(read_db) as c:
            rows=c.execute('SELECT tool_name, status, tool_call_id FROM tool_invocations WHERE task_id=%s',
                (task['task'],)).fetchall()
        print('read-proof',name,batch,point,entered,web.await_count,rows,str(messages[-1])[:300])
        if point in ('after_save_replay','after_save_reserved','after_save_entered'):
            assert len(attempts) == 2 and attempts[0] is not attempts[1]
        if point == 'after_save_entered':
            assert len(entered) + web.await_count == 1 and results[0][2]
            assert len(rows) == 1 and rows[0][1] in ('running','uncertain','in_progress')
            return
        if point in ('after_save_reserved','after_save_tamper','after_save_no_proof'):
            assert not entered and not web.await_count and results[0][2]
            if point == 'after_save_reserved':
                assert len(rows) == 1 and rows[0][1] in ('running','uncertain','in_progress')
            else:
                assert not rows
                assert 'ACTOR_RECOVERY_UNRECORDED_EFFECT' in str(results[0][1].exception)
            return
        assert entered==(['合同'] if expected and name=='file_search' else [])
        assert web.await_count==int(bool(expected) and name=='web_search')
        assert [(n,status) for n,status,_ in rows]==[(n,'succeeded') for n in expected]
        if expected:
            assert results[0][0]['id']==rows[0][2] and not results[0][2]
            assert any(m['tool_call_id']==rows[0][2] and '合同' in str(m['content']) for m in messages)

    try:
        await exercise_transfer(read_db,monkeypatch,batch+'/'+point,
            read_chain=SimpleNamespace(name=name,execute=execute,verify=verify))
    finally:
        client.close()


@pytest.mark.asyncio
async def test_metric_pool_owns_commit_and_rollback(read_db, monkeypatch):
    from psycopg_pool import AsyncConnectionPool
    from services import knowledge_config, knowledge_metrics
    from core.config import get_settings

    dsn = psycopg.conninfo.make_conninfo(read_db, user='everydayai')
    settings = get_settings().model_copy(update={'kb_metrics_enabled': True})
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    async with AsyncConnectionPool(dsn, min_size=1, max_size=1, open=False) as pool:
        monkeypatch.setattr(knowledge_config, '_pg_pool', pool)
        monkeypatch.setattr(knowledge_config, '_kb_available', True)
        async with pool.connection() as conn:
            await conn.execute("""CREATE TEMP TABLE knowledge_metrics(
                task_type text, model_id text, status text check (status <> 'invalid'),
                error_code text, cost_time_ms int, prompt_tokens int, completion_tokens int,
                prompt_category text, params jsonb, retried boolean, retry_from_model text,
                user_id uuid, org_id uuid, actor text default current_setting('app.actor_user_id',true))""")
        expected = []
        for scope in (None, DatabaseScope(str(uuid4()), str(uuid4()), DatabaseAccessKind.RUNTIME),
                      DatabaseScope(str(uuid4()), None, DatabaseAccessKind.RUNTIME)):
            for status in ('invalid', 'success'):
                await knowledge_metrics.record_metric(db_source=scope, task_type='chat',
                    model_id='offline', status=status)
            expected.append((scope.actor_user_id if scope else None,))
        settings.kb_metrics_enabled = False
        await knowledge_metrics.record_metric(task_type='chat', model_id='disabled', status='success')
        async with pool.connection() as conn:
            assert await (await conn.execute("SELECT actor FROM knowledge_metrics ORDER BY ctid")).fetchall() == expected


@pytest.mark.asyncio
async def test_sandbox_metric_producer_commits_and_recovers(read_db, monkeypatch):
    from loguru import logger
    from psycopg_pool import AsyncConnectionPool
    from services import knowledge_config
    from services.agent.sandbox_tool_mixin import SandboxToolMixin
    from core.config import get_settings

    migrations = Path(__file__).parents[1] / 'migrations'
    ddl = (migrations / '023_add_knowledge_base.sql').read_text()
    start = ddl.index('CREATE TABLE IF NOT EXISTS knowledge_metrics')
    with psycopg.connect(read_db) as admin:
        admin.execute(ddl[start:ddl.index(';', start)+1])
        admin.execute(next(line for line in (migrations / '039_multi_tenant_organizations.sql').read_text().splitlines()
                           if line.startswith('ALTER TABLE knowledge_metrics ADD COLUMN IF NOT EXISTS org_id')))
        admin.execute('GRANT INSERT ON knowledge_metrics TO everydayai')
    settings = get_settings().model_copy(update={'kb_metrics_enabled': True})
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    dsn = psycopg.conninfo.make_conninfo(read_db, user='everydayai')
    async with AsyncConnectionPool(dsn, min_size=1, max_size=1, open=False) as pool:
        monkeypatch.setattr(knowledge_config, '_pg_pool', pool)
        monkeypatch.setattr(knowledge_config, '_kb_available', True)
        for managed in (False, True):
            user = str(uuid4())
            producer = SandboxToolMixin()
            producer.user_id, producer.org_id = user, None
            producer.db = DatabaseScope(user, None, DatabaseAccessKind.RUNTIME) if managed else None
            logs = []
            sink = logger.add(logs.append, level='WARNING')
            try:
                for enabled, duration in ((True, 7), (False, 8), (True, 2**40), (True, 9)):
                    settings.kb_metrics_enabled = enabled
                    pending = asyncio.all_tasks()
                    producer._record_sandbox_metric('sum', 'print(3)', 'success', duration, 1)
                    job, = asyncio.all_tasks() - pending
                    await job
                assert sum('Knowledge metric record failed' in str(line) for line in logs) == 1
            finally:
                logger.remove(sink)
            with psycopg.connect(read_db) as observer:
                rows = observer.execute("""SELECT model_id,cost_time_ms FROM knowledge_metrics
                    WHERE user_id=%s ORDER BY cost_time_ms""", (user,)).fetchall()
                assert rows == [('python_sandbox', 7), ('python_sandbox', 9)]
