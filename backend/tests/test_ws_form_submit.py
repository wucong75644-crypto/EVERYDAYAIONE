"""Real form RPCs and WS handler. Only business IO and transport are simulated."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest

from api.routes import ws
from core.local_db import LocalDBClient
from services.scheduler import chat_task_manager
from services.scheduler.chat_form_receipts import ChatForm, find_form, InvalidForm
from tests.test_scheduled_task_draft_delete_integration import postgres_socket

SQL = Path(__file__).parents[1] / "migrations"


@pytest.fixture(scope="module", params=["text", "jsonb"])
def database(postgres_socket, request):
    dsn = psycopg.conninfo.make_conninfo(host=postgres_socket, dbname="postgres")
    with psycopg.connect(dsn, autocommit=True) as c:
        if request.param == "text":
            c.execute("CREATE ROLE everydayai LOGIN")
        c.execute(f"CREATE DATABASE forms_{request.param} OWNER everydayai")
    dsn = psycopg.conninfo.make_conninfo(dsn, dbname=f"forms_{request.param}")
    with psycopg.connect(dsn) as c:
        c.execute(f"""
            SET LOCAL ROLE everydayai;
            GRANT CREATE ON SCHEMA public TO everydayai;
            CREATE TABLE users (id uuid PRIMARY KEY,status text DEFAULT 'active');
            CREATE TABLE organizations (id uuid PRIMARY KEY,status text DEFAULT 'active');
            CREATE TABLE org_members (user_id uuid,org_id uuid,status text DEFAULT 'active');
            CREATE TABLE conversations (id uuid PRIMARY KEY,user_id uuid,org_id uuid,scope_type text DEFAULT 'user');
            CREATE TABLE messages (id uuid PRIMARY KEY,conversation_id uuid,org_id uuid,role text,content {request.param},
                created_at timestamptz DEFAULT now());
            CREATE TABLE change_sets (id uuid PRIMARY KEY,org_id uuid,created_by text,created_by_type text DEFAULT 'user',
                resource_type text DEFAULT 'scheduled_task',resource_id text,operation text,status text,
                revision int DEFAULT 1,recovery_of_id uuid,proposed_snapshot jsonb,policy_snapshot jsonb,
                idempotency_key text,UNIQUE(org_id,idempotency_key));
            GRANT SELECT,UPDATE ON ALL TABLES IN SCHEMA public TO everydayai;
        """)
        c.execute((SQL/"247_scheduled_task_nested_form_state_array_path.sql").read_text())
        c.execute((SQL/"250_chat_changeset_reference.sql").read_text())
        c.execute((SQL/"401_chat_form_jsonb.sql").read_text())
    db = LocalDBClient(psycopg.conninfo.make_conninfo(dsn, user="everydayai"))
    try:
        yield dsn, db
    finally:
        db.close()


@pytest.fixture
def case(database, monkeypatch):
    dsn, db = database
    user, org, conv, msg, change = [str(uuid4()) for _ in range(5)]
    form = dict(type="form", form_id="form-1", form_type="scheduled_task_create", fields=[
        dict(name="name", type="text"), dict(name="prompt", type="text"),
        dict(name="_submission_mode", type="hidden", default_value="proposal"),
    ])
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO users(id) VALUES(%s)", (user,))
        c.execute("INSERT INTO organizations(id) VALUES(%s)", (org,))
        c.execute("INSERT INTO org_members(user_id,org_id) VALUES(%s,%s)", (user,org))
        c.execute("INSERT INTO conversations(id,user_id,org_id) VALUES(%s,%s,%s)", (conv,user,org))
        c.execute("INSERT INTO messages VALUES(%s,%s,%s,'assistant',%s)",
                  (msg,conv,org,json.dumps([dict(type="form",form_id="outer",status="submitted",next_form=form)])))
    send = AsyncMock()
    submit = AsyncMock()
    monkeypatch.setattr(ws, "get_db", lambda: db)
    monkeypatch.setattr(ws.ws_manager, "send_to_connection", send)
    monkeypatch.setattr(chat_task_manager, "handle_form_submit", submit)
    args = dict(conn_id="conn", user_id=user, org_id=org, conversation_id=conv, message_id=msg,
                form_id="form-1", form_type="scheduled_task_create", form_data=dict(name="日报", prompt="报告"))
    key = f"chat-form:{conv}:{msg}:form-1"

    def insert(*_, **kwargs):
        with psycopg.connect(dsn) as c:
            c.execute("""INSERT INTO change_sets(id,org_id,created_by,operation,status,idempotency_key)
                         VALUES(%s,%s,%s,'create','awaiting_approval',%s)""", (change,org,user,key))
        return dict(success=True,status="submitted",change_set_id=change)

    def read():
        with psycopg.connect(dsn) as c:
            content, = c.execute("SELECT content FROM messages WHERE id=%s", (msg,)).fetchone()
        return find_form(content,"form-1")

    async def run(**updates):
        await ws._handle_form_submit(**{**args, **updates})
        conn, packet = send.await_args.args
        assert conn == "conn" and packet["type"] == "form_submit_result"
        return packet["payload"]

    return SimpleNamespace(**locals())


async def test_form_submit_success(case):
    case.submit.return_value = dict(success=True, message="已创建", next_form={"type":"form","form_id":"next"})
    result = await case.run()
    assert result["success"] and result["conversation_id"] == case.conv
    assert result["message_id"] == case.msg and result["form_id"] == "form-1"
    assert case.read()["next_form"]["form_id"] == "next"


async def test_form_submit_changeset_attaches_only_display_reference(case):
    case.submit.side_effect = case.insert
    await asyncio.gather(case.run(), case.run())
    case.submit.assert_awaited_once()
    assert case.submit.await_args.kwargs["idempotency_key"] == case.key
    values = case.submit.await_args.args[4]
    assert values["_origin_conversation_id"] == case.conv and values["_submission_mode"] == "proposal"
    assert case.read()["change_set_id"] == case.change
    assert any(args.args[1]["payload"].get("change_set_id") == case.change for args in case.send.await_args_list)
    assert (await case.run())["status"] == "submitted"
    case.submit.assert_awaited_once()


async def test_form_submit_no_org(case):
    response = await case.run(org_id=None)
    assert not response["success"] and "企业" in response["message"]
    case.submit.assert_not_awaited()


async def test_form_submit_exception(case):
    case.submit.side_effect = Exception("DB connection lost")
    result = await case.run()
    assert not result["success"] and "失败" in result["message"]
    assert case.read()["status"] == "submitting"
    assert (await case.run())["status"] == "submitting"
    case.submit.assert_awaited_once()


async def test_cancelled_creation_form_never_reaches_task_submission(case):
    assert (await case.run(action="cancel"))["status"] == "cancelled"
    assert (await case.run())["status"] == "cancelled"
    case.submit.assert_not_awaited()


async def test_definite_validation_failure_reopens_input(case):
    case.submit.return_value = dict(success=False, message="缺少名称")
    assert (await case.run())["status"] == "open"
    assert case.read()["error_message"] == "缺少名称"


async def test_attach_lost_reply_recovers_only_original_without_resubmitting(case, monkeypatch):
    case.submit.side_effect = case.insert
    attach = ChatForm.attach
    attempts = []

    def lose_once(self, tx, row):
        attempts.append(row["id"])
        if len(attempts) == 1:
            raise RuntimeError("interrupted")
        return attach(self, tx, row)

    monkeypatch.setattr(ChatForm, "attach", lose_once)
    assert (await case.run())["change_set_id"] == case.change
    assert case.read()["status"] == "submitted" and len(set(attempts)) == 1
    case.submit.assert_awaited_once()


@pytest.mark.parametrize("changes", [
    {"form_data":{"change_set_id":"fake"}}, {"form_data":{"task_id":"fake"}},
    {"form_data":{"_submission_mode":"apply_if_allowed"}}, {"form_type":"scheduled_task_update"},
    {"org_id":str(uuid4())}, {"user_id":str(uuid4())}, {"form_id":"old"},
])
async def test_no_untrusted_credentials_or_scope(case, changes):
    assert not (await case.run(**changes))["success"]
    assert case.read().get("status","open") == "open"
    case.submit.assert_not_awaited()


def test_duplicate_form_identity_is_ambiguous():
    form = dict(type="form",form_id="same")
    with pytest.raises(InvalidForm):
        find_form([dict(form,next_form=form)],"same")


@pytest.mark.parametrize("mode", ["proposal", "apply_if_allowed"])
async def test_update_binds_original_target_and_mode_with_editable_skills(case, mode):
    task = str(uuid4())
    form = dict(case.form, form_type="scheduled_task_update", fields=[
        dict(name="task_id", type="hidden", default_value=task),
        dict(name="_submission_mode", type="hidden", default_value=mode),
        dict(name="skills", type="hidden", default_value="[]"),
    ])
    with psycopg.connect(case.dsn) as c:
        c.execute("UPDATE messages SET content=%s WHERE id=%s", (json.dumps([form]), case.msg))
    values = {"task_id": str(uuid4())}
    await case.run(form_type="scheduled_task_update", form_data=values)
    case.submit.assert_not_awaited()
    case.submit.return_value = dict(success=False, message="validation")
    await case.run(form_type="scheduled_task_update", form_data={"skills": "[]"})
    case.submit.assert_awaited_once()
    assert case.submit.await_args.args[4] == dict(task_id=task, _submission_mode=mode,
                                                _origin_conversation_id=case.conv, skills="[]")


@pytest.mark.parametrize("mutation", [
    "UPDATE org_members SET status='inactive' WHERE user_id=%s",
    "UPDATE users SET status='inactive' WHERE id=%s",
    "UPDATE messages SET role='user' WHERE conversation_id IN (SELECT id FROM conversations WHERE user_id=%s)",
])
async def test_revoke_or_wrong_message_role_blocks_claim(case, mutation):
    with psycopg.connect(case.dsn) as c:
        c.execute(mutation, (case.user,))
    assert not (await case.run())["success"]
    case.submit.assert_not_awaited()


async def test_cannot_attach_foreign_change_under_colliding_key(case):
    case.insert()
    with psycopg.connect(case.dsn) as c:
        c.execute("UPDATE change_sets SET created_by=%s WHERE id=%s", (str(uuid4()), case.change))
    assert not (await case.run())["success"]
    assert not case.read().get("change_set_id")
    case.submit.assert_not_awaited()


@pytest.fixture
def replan(case, monkeypatch):
    from api.routes import scheduled_tasks as routes
    from services.scheduler.scheduled_task_workflow import stable_json_hash

    case.insert()
    snapshot = dict(name="日报", active=True, execution_policy={"old": True}, plan_snapshot={"old": True},
                    skill_revision_snapshot={"version": 1, "skills": [
                        {"candidate": {"skill_key": "report", "revision": 3}, "grant": "old"},
                    ]})
    with psycopg.connect(case.dsn) as c:
        c.execute("""UPDATE change_sets SET status='expired', proposed_snapshot=%s
                     WHERE id=%s""", (json.dumps(snapshot), case.change))
    ref = ChatForm(case.user, case.org, case.conv, case.msg, "form-1", "scheduled_task_create")
    ref.claim(case.db, "submit", {})
    key = f"chat-replan:{case.change}:1"
    params = dict(operation="create", definition=snapshot, idempotency_key=key,
                  conversation_id=case.conv, message_id=case.msg, form_id="form-1")
    new = str(uuid4())

    async def create(**kwargs):
        assert kwargs["submission_mode"] == "proposal"
        assert kwargs["idempotency_key"] == key
        assert kwargs["definition"] == dict(name="日报", active=True, status="active",
            origin_conversation_id=case.conv, skills=[{"skill_id": "report", "revision": 3}])
        request_hash = stable_json_hash(dict(operation="create", resource_id=None, mode="proposal",
                                              definition=kwargs["definition"]))
        policy = json.dumps(dict(submission=dict(mode="proposal", request_hash=request_hash)))
        with psycopg.connect(case.dsn) as c:
            c.execute("""INSERT INTO change_sets(id,org_id,created_by,operation,status,idempotency_key,policy_snapshot)
                         VALUES(%s,%s,%s,'create','resolving',%s,%s)""", (new,case.org,case.user,key,policy))
        raise RuntimeError("lost receipt")

    propose = AsyncMock(side_effect=create)
    monkeypatch.setattr(routes, "_propose_task_change", propose)

    async def run(**changes):
        request = routes.ScheduledTaskChangeRequest(**{**params, **changes})
        return await routes._chat_replan(request, case.db, None, case.user, case.org)

    return SimpleNamespace(**locals())


async def test_replan_lost_reply_and_same_revision_replay_only(replan):
    assert (await replan.run())["id"] == replan.new
    assert replan.case.read()["change_set_id"] == replan.new
    assert (await replan.run())["id"] == replan.new
    replan.propose.assert_awaited_once()


@pytest.mark.parametrize("changes", [
    {"task_id":"wrong"}, {"operation":"update"}, {"form_id":"outer"},
    {"submission_mode":"apply_if_allowed"},
    {"idempotency_key":"chat-form:legacy:hash"}, {"idempotency_key":"chat-replan:fake:1"},
])
async def test_replan_rejects_unbound_inputs(replan, changes):
    with pytest.raises(replan.routes.HTTPException) as error:
        await replan.run(**changes)
    assert error.value.status_code == 409
    replan.propose.assert_not_awaited()


async def test_replan_stale_revision_and_late_state_change(replan):
    with pytest.raises(replan.routes.HTTPException):
        await replan.run(idempotency_key=f"chat-replan:{replan.case.change}:2")
    with pytest.raises(replan.routes.HTTPException):
        await replan.run(definition={**replan.snapshot, "active": 1})
    replan.propose.assert_not_awaited()

    async def changed(**kwargs):
        with psycopg.connect(replan.case.dsn) as c:
            c.execute("UPDATE change_sets SET revision=2 WHERE id=%s", (replan.case.change,))
        await replan.create(**kwargs)

    replan.propose.side_effect = changed
    with pytest.raises(replan.routes.HTTPException):
        await replan.run()
    assert replan.case.read()["change_set_id"] == replan.case.change
    replan.propose.assert_awaited_once()


@pytest.mark.parametrize("key", ["chat-form:legacy:hash", "chat-replan:fake:1"])
async def test_no_chat_keys_without_chat_references(replan, key):
    payload = replan.routes.ScheduledTaskChangeRequest(operation="create", idempotency_key=key)
    with pytest.raises(replan.routes.HTTPException) as error:
        await replan.routes.propose_task_changeset(payload, replan.case.user,
            SimpleNamespace(org_id=replan.case.org), None, replan.case.db)
    assert error.value.status_code == 422
    replan.propose.assert_not_awaited()


async def get_single_message(case):
    from api.routes.message import get_message
    from core.org_scoped_db import OrgScopedDB
    from schemas.message import MessageResponse
    from services.message_service import MessageService

    service = MessageService(OrgScopedDB(case.db, case.org))
    service.conversation_service.get_conversation = AsyncMock()
    ctx = SimpleNamespace(user_id=case.user, org_id=case.org)
    response = await get_message(case.conv, case.msg, ctx, service)
    service.conversation_service.get_conversation.assert_awaited_once_with(case.conv, case.user, case.org)
    return MessageResponse.model_validate(response).model_dump(mode="json")["content"]


async def test_crash_gap_read_only_projection(case):
    ref = ChatForm(case.user, case.org, case.conv, case.msg, "form-1", "scheduled_task_create")
    ref.claim(case.db, "submit", {})
    before = case.read()
    assert before["status"] == "submitting"
    assert find_form(await get_single_message(case), "form-1") == before
    case.insert()
    after = find_form(await get_single_message(case), "form-1")
    assert after["status"] == "submitted" and after["change_set_id"] == case.change
    assert after.keys() - before.keys() == {"change_set_id", "result_message"}
    assert case.read() == before
    case.submit.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["member", "creator", "duplicate", "recovery"])
async def test_read_only_projection_requires_authority_and_unique_source(case, invalid):
    ref = ChatForm(case.user, case.org, case.conv, case.msg, "form-1", "scheduled_task_create")
    ref.claim(case.db, "submit", {})
    case.insert()
    before = case.read()
    with psycopg.connect(case.dsn) as c:
        if invalid == "member":
            c.execute("UPDATE org_members SET status='inactive' WHERE user_id=%s", (case.user,))
        elif invalid == "creator":
            c.execute("UPDATE change_sets SET created_by=%s WHERE id=%s", (str(uuid4()), case.change))
        elif invalid == "duplicate":
            c.execute("UPDATE messages SET content=%s WHERE id=%s", (json.dumps([before, before]), case.msg))
        else:
            c.execute("UPDATE change_sets SET recovery_of_id=%s WHERE id=%s", (str(uuid4()), case.change))
    content = await get_single_message(case)
    if invalid == "duplicate":
        assert content == [before, before]
    else:
        assert find_form(content, "form-1") == before


async def test_replan_from_unattached_source_requires_verified_snapshot(replan):
    case = replan.case
    node = dict(case.form, status="submitting")
    with psycopg.connect(case.dsn) as c:
        c.execute("UPDATE messages SET content=%s WHERE id=%s", (json.dumps([node]), case.msg))
    with pytest.raises(replan.routes.HTTPException):
        await replan.run(definition={"tampered": True})
    assert case.read() == node
    replan.propose.assert_not_awaited()
    assert (await replan.run())["id"] == replan.new
    assert case.read()["change_set_id"] == replan.new
